# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""The instance time span index and the span precheck.

The shape of dive_analysis.yaml, in miniature:

    seg  -> sv     (mapped, checkpointed; one hour of pings per file)
    plan            (the window list, from outside the chain)
         -> window (mapped; the builtin select_ping_time_range, allow_empty)
         -> count  (mapped, checkpointed)
         -> total  (collect)

A run records each ``sv`` instance's first and last ping in the span index. A
later run with new windows uses it to report the files every window misses as
empty without probing, opening or windowing their ``sv``. Anything doubtful
must run exactly as it would without the index, and a span must never outlive
the checkpoint it describes.
"""

from __future__ import annotations

import collections
import json
import shutil
from pathlib import Path

import fsspec
import numpy as np
import pandas as pd
import pytest
import xarray as xr

import aa_si_utils.utils as si_utils
from aa_recipe_manager import api
from aa_recipe_manager.executor.checkpoint import CheckpointManager
from aa_recipe_manager.executor.engine import runner
from aa_recipe_manager.executor.engine.tasks import precheck_inputs
from aa_recipe_manager.executor.spans import (
    SPAN_INDEX_DIR,
    dataset_coord_spans,
    drop_span_entries,
    drop_span_index,
    merge_span_index,
    read_span_index,
    span_index_location,
)
from aa_recipe_manager.executor.tiered import TieredCheckpointStore
from aa_recipe_manager.storage import StorageLocation

import _stage9_helpers as helpers

MOD = helpers.__name__
DEP = '{name: pytest, version: ">=7.0", source: pypi}'

#: Files 2 (all six pings) and 3 (three pings).
EARLY = [{"start": "2024-10-15T02:00:00", "end": "2024-10-15T03:00:20"}]
#: Files 4 (four pings) and 5 (six pings).
LATE = [{"start": "2024-10-15T04:00:15", "end": "2024-10-15T05:30:00"}]
#: Inside file 1's span, between two of its pings.
GAP = [{"start": "2024-10-15T01:00:01", "end": "2024-10-15T01:00:09"}]
#: What LATE counts once every file starts four hours later (see _shift_sv).
SHIFTED_LATE = [4, 6, None, None, None, None]


def _recipe(
    allow_empty: bool = True, fail_on: int | None = None, save_window: bool = False
) -> str:
    fail = "" if fail_on is None else f"\n      fail_on: {fail_on}"
    keep = "\n    checkpoint: always" if save_window else ""
    return f"""
recipe:
  name: span_index
  version: "1.0"
  description: windows over per-file Sv
  author: t
  schema_version: "1"
inputs:
  windows:
    type: list
steps:
  - id: seg
    op: custom
    custom_spec:
      description: files
      callable_path: {MOD}.hours
      outputs:
        items: {{type: list}}
      output_map: {{items: __return__}}
      dependency: {DEP}
  - id: plan
    op: custom
    checkpoint: always
    params:
      windows: ${{inputs.windows}}
    custom_spec:
      description: the window list
      callable_path: {MOD}.windows_of
      params:
        windows: {{type: list}}
      outputs:
        windows: {{type: list}}
      output_map: {{windows: __return__}}
      dependency: {DEP}
  - id: sv
    op: custom
    map_over: ${{seg.items}}
    checkpoint: always
    params:
      item: ${{_item}}
    custom_spec:
      description: per-file Sv
      callable_path: {MOD}.hourly_sv
      params:
        item: {{type: int}}
      outputs:
        ds_Sv: {{type: dataset}}
      output_map: {{ds_Sv: __return__}}
      dependency: {DEP}
  - id: window
    op: select_ping_time_range{keep}
    map_over: ${{seg.items}}
    inputs:
      ds_Sv: ${{sv.ds_Sv}}
    params:
      windows: ${{plan.windows}}
      allow_empty: {str(allow_empty).lower()}
  - id: count
    op: custom
    map_over: ${{seg.items}}
    checkpoint: always
    inputs:
      ds: ${{window.ds_Sv}}
    params:{fail or " {}"}
    custom_spec:
      description: pings in the window
      callable_path: {MOD}.ping_count
      inputs:
        ds: {{type: dataset}}
      params:
        fail_on: {{type: int, required: false}}
      outputs:
        n: {{type: int}}
      output_map: {{n: __return__}}
      dependency: {DEP}
  - id: total
    op: custom
    collect: ${{count.n}}
    inputs:
      values: ${{count.n}}
    custom_spec:
      description: fan in
      callable_path: {MOD}.sum_present
      inputs:
        values: {{type: int, many: true}}
      outputs:
        n: {{type: int}}
      output_map: {{n: __return__}}
      dependency: {DEP}
"""


def _run(tmp_path: Path, windows, text: str | None = None, **kwargs):
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(text or _recipe(), encoding="utf-8")
    options = dict(
        user_cache_dir=str(tmp_path / "cache"),
        outputs_dir=str(tmp_path / "out"),
        temp_dir=str(tmp_path / "tmp"),
    )
    options.update(kwargs)
    return api.execute(recipe, inputs={"windows": windows}, **options)


@pytest.fixture(autouse=True)
def counts(monkeypatch):
    """Calls of the window op and checkpoint loads, probes and saves, by name."""
    tally: collections.Counter = collections.Counter()
    helpers.SPAN_CALLS.clear()

    real_select = si_utils.select_ping_time_range

    def select(*args, **kwargs):
        tally["window"] += 1
        return real_select(*args, **kwargs)

    real_load = TieredCheckpointStore.load
    real_probe = CheckpointManager.has_checkpoint

    def load(self, step_id, **kwargs):
        tally[f"load {step_id}"] += 1
        return real_load(self, step_id, **kwargs)

    def probe(self, step_id, **kwargs):
        tally[f"probe {step_id}"] += 1
        return real_probe(self, step_id, **kwargs)

    real_save = TieredCheckpointStore.save

    def save(self, step_id, outputs, **kwargs):
        tally[f"save {step_id}"] += 1
        return real_save(self, step_id, outputs, **kwargs)

    monkeypatch.setattr(si_utils, "select_ping_time_range", select)
    monkeypatch.setattr(TieredCheckpointStore, "load", load)
    monkeypatch.setattr(TieredCheckpointStore, "save", save)
    monkeypatch.setattr(CheckpointManager, "has_checkpoint", probe)
    yield tally
    helpers.SPAN_CALLS.clear()


def _index_files(root: Path, step: str | None = None) -> list[Path]:
    files = sorted((root / SPAN_INDEX_DIR).rglob("*.json"))
    return [p for p in files if step is None or p.parent.name == step]


def _indexed(root: Path) -> dict:
    (path,) = _index_files(root, "sv")
    return json.loads(path.read_text())["spans"]


def _instance_metas(root: Path, step: str) -> dict[int, Path]:
    """The sidecar of each saved instance of a step, by instance index."""
    return {
        json.loads(path.read_text())["instance_index"]: path
        for path in (root / step).glob("*/meta.json")
    }


def _shift_sv(monkeypatch, hours: int) -> None:
    """Start every file's pings ``hours`` later, with no change to a hash."""
    real = helpers.hourly_sv
    monkeypatch.setattr(
        helpers, "hourly_sv", lambda item, pings=6: real(item + hours, pings)
    )


def _fail(*args, **kwargs):
    raise OSError("the span index is out of reach")


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------


def test_a_run_records_each_saved_instance_span(tmp_path):
    _run(tmp_path, EARLY)

    files = _index_files(tmp_path / "cache")
    assert {p.parent.name for p in files} == {"sv"}, "only Dataset outputs"
    entries = _indexed(tmp_path / "cache").values()
    spans = sorted(entry["ds_Sv"]["ping_time"] for entry in entries)
    assert len(spans) == 6
    assert spans[2] == ["2024-10-15T02:00:00", "2024-10-15T02:00:50"]


def test_spans_of_existing_checkpoints_are_learned_when_they_are_opened(tmp_path):
    """A cache built before the index gets one as runs read it."""
    _run(tmp_path, EARLY)
    for path in _index_files(tmp_path / "cache"):
        path.unlink()
    helpers.SPAN_CALLS.clear()

    _run(tmp_path, LATE)

    assert helpers.SPAN_CALLS.get("hourly_sv", 0) == 0
    assert len(_indexed(tmp_path / "cache")) == 6


# ---------------------------------------------------------------------------
# Using the index
# ---------------------------------------------------------------------------


def test_a_new_window_reads_only_the_files_it_touches(tmp_path, counts):
    _run(tmp_path, EARLY)
    counts.clear()
    helpers.SPAN_CALLS.clear()

    result = _run(tmp_path, LATE)

    assert counts["window"] == 2, "the op runs on files 4 and 5 only"
    assert counts["load sv"] == 2
    assert counts["probe sv"] == 1 + 2, "the planner's step probe, then files 4, 5"
    assert helpers.SPAN_CALLS.get("hourly_sv", 0) == 0
    assert result.outputs["total"]["n"] == 10
    assert result.outputs["count"]["n"] == [None, None, None, None, 4, 6]
    assert any("showed 4 of 6" in line for line in result.logs)


def test_outputs_match_a_run_without_the_index(tmp_path):
    _run(tmp_path, EARLY)
    with_index = _run(tmp_path, LATE)
    (tmp_path / "plain").mkdir()
    _run(tmp_path / "plain", EARLY, use_span_index=False)
    without = _run(tmp_path / "plain", LATE, use_span_index=False)

    assert with_index.outputs["total"] == without.outputs["total"]
    assert with_index.outputs["count"]["n"] == without.outputs["count"]["n"]


def test_the_first_run_windows_every_file(tmp_path, counts):
    """There are no spans yet; this is the run that records them."""
    _run(tmp_path, EARLY)
    assert counts["window"] == 6


def test_the_second_run_skips_the_files_the_first_recorded(tmp_path, counts):
    _run(tmp_path, EARLY)
    assert len(_indexed(tmp_path / "cache")) == 6
    counts.clear()

    _run(tmp_path, LATE)

    assert counts["window"] == 2


def test_a_window_between_two_pings_still_runs_the_op(tmp_path, counts):
    _run(tmp_path, EARLY)
    counts.clear()

    result = _run(tmp_path, GAP)

    assert counts["window"] == 1, "file 1's span holds the window, so it runs"
    assert result.outputs["total"]["n"] == 0


def test_without_allow_empty_nothing_is_prefiltered(tmp_path, counts):
    everything = [{"start": "2024-10-15T00:00:00", "end": "2024-10-15T06:00:00"}]
    _run(tmp_path, EARLY)
    counts.clear()

    result = _run(tmp_path, everything, text=_recipe(allow_empty=False))

    assert counts["window"] == 6
    assert result.outputs["total"]["n"] == 36


@pytest.mark.parametrize(
    "options",
    [{"force": True}, {"force_steps": ["window"]}],
    ids=["force", "force_step"],
)
def test_a_forced_run_does_not_prefilter(tmp_path, counts, options):
    _run(tmp_path, EARLY)
    counts.clear()

    result = _run(tmp_path, LATE, **options)

    assert counts["window"] == 6
    assert result.outputs["total"]["n"] == 10


def test_a_run_only_does_not_prefilter(tmp_path, counts):
    _run(tmp_path, EARLY)
    _run(tmp_path, LATE, targets=["seg", "plan", "sv"])
    counts.clear()

    result = _run(tmp_path, LATE, targets=["window"], only=True)

    assert counts["window"] == 6
    assert sum(v is None for v in result.outputs["window"]["ds_Sv"]) == 4


def test_an_unreadable_index_falls_back_to_reading(tmp_path, counts):
    _run(tmp_path, EARLY)
    for path in _index_files(tmp_path / "cache"):
        path.write_text("not json")
    counts.clear()

    result = _run(tmp_path, LATE)

    assert counts["window"] == 6
    assert result.outputs["total"]["n"] == 10


def test_a_missing_precheck_falls_back_to_reading(tmp_path, counts, monkeypatch):
    """An older aa_si_utils without the precheck runs as it always did."""
    _run(tmp_path, EARLY)
    monkeypatch.delattr(si_utils, "ping_time_selection_is_empty")
    counts.clear()

    result = _run(tmp_path, LATE)

    assert counts["window"] == 6
    assert result.outputs["total"]["n"] == 10
    assert any("is unavailable" in line for line in result.logs)


def test_a_failed_run_keeps_the_spans_it_learned(tmp_path):
    with pytest.raises(Exception, match="failing on file 2"):
        _run(tmp_path, EARLY, text=_recipe(fail_on=2))

    assert len(_indexed(tmp_path / "cache")) >= 1


def test_the_option_off_records_and_never_prefilters(tmp_path, counts):
    _run(tmp_path, EARLY, use_span_index=False)
    assert len(_indexed(tmp_path / "cache")) == 6
    counts.clear()

    result = _run(tmp_path, LATE, use_span_index=False)

    assert counts["window"] == 6
    assert result.outputs["total"]["n"] == 10


def test_a_step_with_no_dataset_output_gets_no_index_file(tmp_path):
    """count saves every instance, twice over, and none has a span."""
    _run(tmp_path, EARLY)
    _run(tmp_path, EARLY, force=True)

    files = _index_files(tmp_path / "cache")
    assert [p.parent.name for p in files] == ["sv"]


# ---------------------------------------------------------------------------
# A span never outlives its checkpoint
# ---------------------------------------------------------------------------


def test_a_forced_save_with_the_option_off_is_still_recorded(
    tmp_path, counts, monkeypatch
):
    """Otherwise the index goes on describing the pings the files held before."""
    _run(tmp_path, EARLY)
    _shift_sv(monkeypatch, 4)
    _run(tmp_path, EARLY, force_steps=["sv"], use_span_index=False)
    counts.clear()

    result = _run(tmp_path, LATE)

    assert result.outputs["count"]["n"] == SHIFTED_LATE
    assert counts["window"] == 2


def test_a_forced_save_whose_index_write_fails_leaves_no_span(
    tmp_path, counts, monkeypatch
):
    _run(tmp_path, EARLY)
    _shift_sv(monkeypatch, 4)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "merge_span_index", _fail)
        forced = _run(tmp_path, EARLY, force_steps=["sv"])
    assert any("was not written" in line for line in forced.logs)
    assert not _index_files(tmp_path / "cache")
    counts.clear()

    result = _run(tmp_path, LATE)
    (tmp_path / "plain").mkdir()
    without = _run(tmp_path / "plain", LATE, use_span_index=False)

    assert counts["window"] == 6 + 6, "every file is opened, in both runs"
    assert result.outputs["count"]["n"] == SHIFTED_LATE
    assert result.outputs["count"]["n"] == without.outputs["count"]["n"]


def test_a_forced_run_stops_when_the_index_cannot_be_deleted(tmp_path, monkeypatch):
    _run(tmp_path, EARLY)
    metas = _instance_metas(tmp_path / "cache", "sv").values()
    saved = {path: path.read_text() for path in metas}
    index = _indexed(tmp_path / "cache")
    helpers.SPAN_CALLS.clear()
    monkeypatch.setattr(runner, "drop_span_entries", _fail)

    with pytest.raises(Exception, match="span index of 'sv' could not be updated"):
        _run(tmp_path, EARLY, force_steps=["sv"])

    assert helpers.SPAN_CALLS.get("hourly_sv", 0) == 0
    assert {path: path.read_text() for path in saved} == saved
    assert _indexed(tmp_path / "cache") == index


def test_a_forced_run_keeps_the_spans_of_other_files(tmp_path):
    """As for a survey step whose other files this run's query does not name."""
    cache = tmp_path / "cache"
    _run(tmp_path, EARLY)
    (path,) = _index_files(cache, "sv")
    data = json.loads(path.read_text())
    other = {"ds_Sv": {"ping_time": ["2016-08-14T00:00:00", "2016-08-14T01:00:00"]}}
    data["spans"]["another file"] = other
    path.write_text(json.dumps(data))
    before = _indexed(cache)

    _run(tmp_path, EARLY, force_steps=["sv"])

    after = _indexed(cache)
    assert after["another file"] == other
    assert after == before


def test_a_save_with_no_span_clears_the_one_recorded_before(
    tmp_path, counts, monkeypatch
):
    """File 0 is lost and comes back with no pings, so nothing can be said of it."""
    cache = tmp_path / "cache"
    _run(tmp_path, EARLY)
    shutil.rmtree(_instance_metas(cache, "sv")[0].parent)
    real = helpers.hourly_sv
    monkeypatch.setattr(helpers, "hourly_sv", lambda item, pings=6: real(item, 0))
    _run(tmp_path, EARLY, targets=["sv"])
    assert sorted(len(entry) for entry in _indexed(cache).values()) == [0] + [1] * 5
    counts.clear()

    result = _run(tmp_path, LATE)

    assert counts["window"] == 3, "files 4 and 5, and file 0 for want of a span"
    assert result.outputs["count"]["n"] == [None, None, None, None, 4, 6]


# ---------------------------------------------------------------------------
# A saved window
# ---------------------------------------------------------------------------


def test_a_saved_empty_window_is_not_saved_again(tmp_path, counts):
    """A later param changes, so count runs again and needs every window."""
    _run(tmp_path, EARLY, text=_recipe(save_window=True))
    counts.clear()

    result = _run(tmp_path, EARLY, text=_recipe(save_window=True, fail_on=99))

    assert counts["save window"] == 0
    assert counts["save count"] == 6
    assert result.outputs["total"]["n"] == 9


def test_an_empty_window_whose_sidecar_does_not_say_so_is_saved_once(
    tmp_path, counts
):
    """As for an entry saved before sidecars recorded which outputs are None."""
    _run(tmp_path, EARLY, text=_recipe(save_window=True))
    for path in _instance_metas(tmp_path / "cache", "window").values():
        meta = json.loads(path.read_text())
        meta["outputs"]["ds_Sv"].pop("null", None)
        path.write_text(json.dumps(meta))
    counts.clear()

    _run(tmp_path, EARLY, text=_recipe(save_window=True, fail_on=98))
    assert counts["save window"] == 4, "files 0, 1, 4 and 5"
    counts.clear()

    _run(tmp_path, EARLY, text=_recipe(save_window=True, fail_on=99))
    assert counts["save window"] == 0


def test_a_window_a_forced_run_saved_empty_stays_empty(tmp_path, counts, monkeypatch):
    text = _recipe(save_window=True)
    _run(tmp_path, EARLY, text=text)
    _shift_sv(monkeypatch, 4)
    _run(tmp_path, EARLY, text=text, force_steps=["sv"])
    counts.clear()

    result = _run(tmp_path, EARLY, text=_recipe(save_window=True, fail_on=99))

    assert counts["save window"] == 0
    assert result.outputs["count"]["n"] == [None] * 6


def test_a_saved_window_with_pings_is_replaced_when_prefiltered(tmp_path, counts):
    """The index is edited to put every file outside the window."""
    cache = tmp_path / "cache"
    _run(tmp_path, EARLY, text=_recipe(save_window=True))
    (path,) = _index_files(cache, "sv")
    data = json.loads(path.read_text())
    for entry in data["spans"].values():
        entry["ds_Sv"]["ping_time"] = ["2024-10-16T00:00:00", "2024-10-16T00:00:50"]
    path.write_text(json.dumps(data))
    counts.clear()

    result = _run(tmp_path, EARLY, text=_recipe(save_window=True, fail_on=99))

    assert counts["save window"] == 2, "files 2 and 3 held pings"
    assert result.outputs["count"]["n"] == [None] * 6
    held = _instance_metas(cache, "window").values()
    assert all(json.loads(p.read_text())["outputs"]["ds_Sv"]["null"] for p in held)


# ---------------------------------------------------------------------------
# Tiers
# ---------------------------------------------------------------------------

SURVEY_ROOT = "memory://span/survey"
USER_ROOT = "memory://span/user"
CURATOR_ROOT = "memory://span/curator"


@pytest.fixture
def memory_fs():
    fs = fsspec.filesystem("memory")
    fs.store.clear()
    fs.pseudo_dirs[:] = [""]
    yield fs
    fs.store.clear()
    fs.pseudo_dirs[:] = [""]


def _snapshot(fs, prefix: str) -> dict[str, bytes]:
    return {path: fs.cat_file(path) for path in sorted(fs.find(prefix))}


def _tier_index(fs, tier: str) -> list[str]:
    return [p for p in fs.find(f"span/{tier}") if SPAN_INDEX_DIR in p]


def _curated_run(tmp_path, windows):
    return _run(
        tmp_path, windows,
        user_cache_dir=CURATOR_ROOT,
        survey_cache_dir=SURVEY_ROOT,
        cache_write_tier="survey",
    )


def test_a_user_run_never_writes_the_survey_tier(tmp_path, counts, memory_fs):
    _curated_run(tmp_path, EARLY)
    survey_index = _tier_index(memory_fs, "survey")
    assert len(survey_index) == 1, "a curated run publishes the index"
    before = _snapshot(memory_fs, "span/survey")
    counts.clear()

    result = _run(
        tmp_path, LATE, user_cache_dir=USER_ROOT, survey_cache_dir=SURVEY_ROOT
    )

    assert _snapshot(memory_fs, "span/survey") == before
    assert counts["window"] == 2, "the survey tier's index is used"
    assert result.outputs["total"]["n"] == 10


def test_a_user_run_records_no_spans_for_survey_checkpoints(tmp_path, memory_fs):
    """Files 4 and 5 are loaded from the survey tier, whose index has them."""
    _curated_run(tmp_path, EARLY)

    _run(tmp_path, LATE, user_cache_dir=USER_ROOT, survey_cache_dir=SURVEY_ROOT)

    assert not _tier_index(memory_fs, "user")


def test_a_user_checkpoint_does_not_take_a_survey_span(
    tmp_path, counts, memory_fs, monkeypatch
):
    """The user tier holds other pings than the survey tier, and no spans."""
    tiers = dict(user_cache_dir=USER_ROOT, survey_cache_dir=SURVEY_ROOT)
    with monkeypatch.context() as patch:
        _shift_sv(patch, 4)
        _run(tmp_path, EARLY, **tiers)
    for path in _tier_index(memory_fs, "user"):
        memory_fs.rm(path)
    _curated_run(tmp_path, EARLY)
    counts.clear()

    result = _run(tmp_path, LATE, **tiers)

    assert counts["window"] == 6
    assert result.outputs["count"]["n"] == SHIFTED_LATE


# ---------------------------------------------------------------------------
# Dask
# ---------------------------------------------------------------------------


def test_the_dask_executor_gives_the_same_result(tmp_path):
    pytest.importorskip("distributed")
    options = dict(executor="dask", executor_options={"n_workers": 2})
    _run(tmp_path, EARLY, **options)

    result = _run(tmp_path, LATE, **options)

    assert result.outputs["total"]["n"] == 10
    assert result.outputs["count"]["n"] == [None, None, None, None, 4, 6]
    assert any("showed 4 of 6" in line for line in result.logs)


def test_a_forced_save_under_dask_is_recorded(tmp_path, monkeypatch):
    pytest.importorskip("distributed")
    options = dict(executor="dask", executor_options={"n_workers": 2})
    _run(tmp_path, EARLY, **options)
    _shift_sv(monkeypatch, 4)
    _run(tmp_path, EARLY, force_steps=["sv"], **options)

    result = _run(tmp_path, LATE, **options)

    assert result.outputs["count"]["n"] == SHIFTED_LATE
    assert any("showed 4 of 6" in line for line in result.logs)


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------


def test_dataset_coord_spans_takes_increasing_time_dimensions_only():
    times = pd.date_range("2024-10-15", periods=3, freq="10s")
    ds = xr.Dataset(
        {"Sv": (("ping_time", "range"), np.zeros((3, 2)))},
        coords={"ping_time": times, "range": [1.0, 2.0]},
    )
    reversed_ds = ds.isel(ping_time=[2, 1, 0])
    empty = ds.isel(ping_time=slice(0, 0))

    assert dataset_coord_spans({"ds": ds, "n": 3}) == {
        "ds": {"ping_time": ["2024-10-15T00:00:00", "2024-10-15T00:00:20"]}
    }
    assert dataset_coord_spans({"ds": reversed_ds}) is None
    assert dataset_coord_spans({"ds": empty}) is None
    assert dataset_coord_spans({"ds": None}) is None
    assert dataset_coord_spans({"ds": ds["Sv"]}) is None, "a DataArray"


def test_the_index_merges_and_ignores_another_hash(tmp_path):
    root = StorageLocation.parse(str(tmp_path))
    span = {"ds": {"ping_time": ["a", "b"]}}

    assert merge_span_index(root, "sv", "h1", {"i1": span}) == 1
    assert merge_span_index(root, "sv", "h1", {"i1": span}) == 0
    assert merge_span_index(root, "sv", "h1", {"i2": span}) == 1
    assert merge_span_index(root, "sv", "h1", {"i3": None}) == 0

    assert set(read_span_index(root, "sv", "h1")) == {"i1", "i2"}
    assert merge_span_index(root, "sv", "h1", {"i2": None}) == 1
    assert merge_span_index(root, "sv", "h1", {"i2": None}) == 0
    assert read_span_index(root, "sv", "h1") == {"i1": span, "i2": {}}
    location = span_index_location(root, "sv", "h1")
    data = json.loads(Path(location.url).read_text())
    data["step_hash"] = "other"
    Path(location.url).write_text(json.dumps(data))
    assert read_span_index(root, "sv", "h1") == {}


def test_dropping_the_index_removes_one_hash_and_tolerates_none(tmp_path):
    root = StorageLocation.parse(str(tmp_path))
    span = {"ds": {"ping_time": ["a", "b"]}}
    merge_span_index(root, "sv", "h1", {"i1": span})
    merge_span_index(root, "sv", "other", {"i1": span})

    drop_span_index(root, "sv", "h1")
    drop_span_index(root, "sv", "h1")

    assert read_span_index(root, "sv", "h1") == {}
    assert read_span_index(root, "sv", "other") == {"i1": span}


def test_dropping_entries_keeps_the_others(tmp_path):
    root = StorageLocation.parse(str(tmp_path))
    span = {"ds": {"ping_time": ["a", "b"]}}
    merge_span_index(root, "sv", "h1", {"i1": span, "i2": span, "i3": span})

    assert drop_span_entries(root, "sv", "h1", {"i1", "i2", "absent"}) == 2
    assert read_span_index(root, "sv", "h1") == {"i3": span}
    assert drop_span_entries(root, "sv", "h1", {"absent"}) == 0


def test_dropping_every_entry_deletes_the_file(tmp_path):
    root = StorageLocation.parse(str(tmp_path))
    merge_span_index(root, "sv", "h1", {"i1": {"ds": {"t": ["a", "b"]}}})

    assert drop_span_entries(root, "sv", "h1", {"i1"}) == 1
    assert not Path(span_index_location(root, "sv", "h1").url).exists()
    assert drop_span_entries(root, "sv", "h1", {"i1"}) == 0


def test_dropping_entries_from_an_unreadable_file_raises(tmp_path):
    root = StorageLocation.parse(str(tmp_path))
    Path(span_index_location(root, "sv", "h1").url).mkdir(parents=True)

    with pytest.raises(OSError):
        drop_span_entries(root, "sv", "h1", {"i1"})


def test_an_in_chain_param_disqualifies_the_precheck(tmp_path):
    text = _recipe().replace(
        "      windows: ${plan.windows}\n",
        "      windows: ${plan.windows}\n      dim: ${sv.ds_Sv}\n",
    )
    recipe = tmp_path / "recipe.yaml"
    recipe.write_text(text, encoding="utf-8")
    dag = api.load(recipe)
    members = [s for s in dag.topological_order if dag.nodes[s].step.map_over]

    assert "window" in precheck_inputs(members, api.load(_write(tmp_path)))
    assert "window" not in precheck_inputs(members, dag)


def _write(tmp_path: Path) -> Path:
    path = tmp_path / "plain.yaml"
    path.write_text(_recipe(), encoding="utf-8")
    return path


def test_the_precheck_is_not_part_of_the_step_hash(tmp_path):
    from aa_recipe_manager.executor.checkpoint import compute_step_fingerprints

    dag = api.load(_write(tmp_path))
    impl = dag.nodes["window"].implementation
    assert impl.span_precheck is not None

    with_check = compute_step_fingerprints(dag, {"windows": EARLY}).hashes
    dag.nodes["window"].implementation = impl.model_copy(
        update={"span_precheck": None}
    )
    without = compute_step_fingerprints(dag, {"windows": EARLY}).hashes

    assert with_check == without


def test_the_builtin_precheck_names_a_real_port_and_function():
    from aa_recipe_manager.executor.invocation import import_callable
    from aa_recipe_manager.registry.loader import load_builtin_registry

    registry = load_builtin_registry()
    spec = registry.get_spec("select_ping_time_range")
    impl = registry.get_implementation("select_ping_time_range")
    assert impl.span_precheck.input in spec.inputs
    assert callable(import_callable(impl.span_precheck.callable_path))


def test_clean_all_removes_the_index(tmp_path):
    _run(tmp_path, EARLY)
    assert _index_files(tmp_path / "cache")

    api.clean(_write(tmp_path), user_cache_dir=str(tmp_path / "cache"), mode="all")

    assert not (tmp_path / "cache" / SPAN_INDEX_DIR).exists()


@pytest.mark.parametrize(
    "flag, windowed", [("--span-index", 2), ("--no-span-index", 6)]
)
def test_the_cli_flag(tmp_path, cli_runner, counts, flag, windowed):
    from aa_recipe_manager.cli import main

    recipe = _write(tmp_path)
    config = tmp_path / "run.config.yaml"
    for windows in (EARLY, LATE):
        counts.clear()
        config.write_text("inputs:\n  windows: " + json.dumps(windows) + "\n")
        result = cli_runner.invoke(
            main,
            [
                "run", str(recipe), "--config", str(config),
                "--user-cache-dir", str(tmp_path / "cache"),
                "--outputs-dir", str(tmp_path / "out"),
                "--temp-dir", str(tmp_path / "tmp"),
                flag,
            ],
        )
        assert result.exit_code == 0, result.output
    assert len(_indexed(tmp_path / "cache")) == 6, "recorded either way"
    assert counts["window"] == windowed
