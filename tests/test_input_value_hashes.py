# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""A step's hash follows the input values it uses, not where they were set.

Also the way back to entries saved under the earlier rule, which recorded
only the values a run passed.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from aa_recipe_manager import api
from aa_recipe_manager.executor import checkpoint
from aa_recipe_manager.executor.checkpoint import entry_dir_parts

import _stage9_helpers as helpers

FIXTURES = Path(__file__).parent / "fixtures" / "client_recipes"
FLAT = FIXTURES / "flat.yaml"

MAPPED = """\
recipe:
  name: mapped_with_input
  version: "1.0"
  schema_version: "1"

inputs:
  factor:
    type: int
    default: {default}

steps:
  - id: seg
    op: custom
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.make_list
      outputs:
        items: {{type: list}}
      output_map: {{items: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}

  - id: proc
    op: custom
    map_over: ${{seg.items}}
    inputs:
      x: ${{_item}}
    params:
      factor: ${{inputs.factor}}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.scale
      inputs:
        x: {{type: int}}
      params:
        factor: {{type: int, default: 2}}
      outputs:
        out: {{type: int}}
      output_map: {{out: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}

  - id: merge
    op: custom
    collect: ${{proc.out}}
    inputs:
      values: ${{proc.out}}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.collect_sum
      inputs:
        values: {{type: int, many: true}}
      outputs:
        total: {{type: int}}
      output_map: {{total: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}
"""

WIRED = """\
recipe:
  name: wired_input
  version: "1.0"
  schema_version: "1"

inputs:
  start:
    type: int
    default: {default}

steps:
  - id: bump
    op: custom
    inputs:
      x: ${{inputs.start}}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.inc
      inputs:
        x: {{type: int}}
      outputs:
        out: {{type: int}}
      output_map: {{out: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}
"""

FOLDER = """recipe:
  name: folder_input
  version: "1.0"
  schema_version: "1"

inputs:
  folder:
    type: path
    default: ./data
    fingerprint_mode: size

steps:
  - id: count
    op: custom
    params:
      folder: ${inputs.folder}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.count_entries
      params:
        folder: {type: path}
      outputs:
        n: {type: int}
      output_map: {n: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""


def _hashes(recipe, **inputs):
    found = api.step_hashes(recipe, inputs=inputs or None)
    return {step: found[step].step_hash for step in found}


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def earlier_rule(monkeypatch):
    """Hash as the earlier rule did while the fixture's context is entered."""
    current = checkpoint._step_fingerprint

    def earlier(*args, **kwargs):
        kwargs["legacy"] = True
        return current(*args, **kwargs)

    class Switch:
        def __enter__(self):
            monkeypatch.setattr(checkpoint, "_step_fingerprint", earlier)

        def __exit__(self, *exc):
            monkeypatch.setattr(checkpoint, "_step_fingerprint", current)

    return Switch()


def _run(recipe, cache, tmp_path, **kwargs):
    return api.execute(
        recipe,
        user_cache_dir=cache,
        outputs_dir=tmp_path / "outputs",
        checkpoint_mode="eager",
        **kwargs,
    )


def _entries(cache):
    return sorted(p.parent.as_posix() for p in Path(cache).glob("*/*/meta.json"))


def _meta(cache, step, step_hash):
    path = Path(cache) / step / entry_dir_parts(step, step_hash)[1] / "meta.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _folder_recipe(tmp_path, spec_param="{type: path}", param="${inputs.folder}"):
    """FOLDER with its default set to ``tmp_path/data``, which holds one file.

    Returns:
        The recipe path and the folder.
    """
    data = tmp_path / "data"
    data.mkdir()
    (data / "a.txt").write_text("a", encoding="utf-8")
    text = FOLDER.replace("./data", data.as_posix())
    text = text.replace("folder: {type: path}", f"folder: {spec_param}")
    text = text.replace("folder: ${inputs.folder}", f"folder: {param}")
    return _write(tmp_path, "folder.yaml", text), data


def _flat_with_default(tmp_path, factor):
    text = FLAT.read_text(encoding="utf-8").replace("default: 3", f"default: {factor}")
    return _write(tmp_path, f"flat_{factor}.yaml", text)


def test_a_passed_value_hashes_as_the_same_default():
    assert _hashes(FLAT, factor=3) == _hashes(FLAT)


def test_a_different_value_changes_only_the_steps_that_use_it():
    default, passed = _hashes(FLAT), _hashes(FLAT, factor=5)
    assert passed["start"] == default["start"]
    assert passed["bump"] == default["bump"]
    assert passed["scaled"] != default["scaled"]


def test_a_value_written_as_the_default_keeps_the_hash(tmp_path):
    tried = _write(tmp_path, "tried.yaml", MAPPED.format(default=2))
    saved = _write(tmp_path, "saved.yaml", MAPPED.format(default=7))
    assert _hashes(tried, factor=7) == _hashes(saved)


def test_an_input_the_wiring_references_counts_by_value(tmp_path):
    two = _write(tmp_path, "two.yaml", WIRED.format(default=2))
    five = _write(tmp_path, "five.yaml", WIRED.format(default=5))
    assert _hashes(two) != _hashes(five)
    assert _hashes(two, start=5) == _hashes(five)


def test_a_fingerprinted_folder_counts_wherever_it_is_named(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.txt").write_text("a", encoding="utf-8")
    recipe = _write(tmp_path, "folder.yaml", FOLDER)

    def hashes(**inputs):
        found = api.step_hashes(recipe, inputs=inputs or None, base_dir=tmp_path)
        return {step: found[step].step_hash for step in found}

    declared = hashes()
    assert hashes(folder="./data") == declared
    (tmp_path / "data" / "b.txt").write_text("bb", encoding="utf-8")
    assert hashes() != declared


def test_legacy_hashes_only_where_the_rules_differ():
    assert all(h.legacy_hash is None for h in api.step_hashes(FLAT).values())
    passed = api.step_hashes(FLAT, inputs={"factor": 5})
    assert passed["start"].legacy_hash is None
    assert passed["bump"].legacy_hash is None
    assert passed["scaled"].legacy_hash not in (None, passed["scaled"].step_hash)


def test_a_plain_entry_saved_under_the_earlier_rule_is_used(tmp_path, earlier_rule):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    saved = _entries(cache)
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    assert not (cache / "scaled" / entry_dir_parts("scaled", now.step_hash)[1]).exists()

    found = api.step_artifacts(
        FLAT, "scaled", inputs={"factor": 5}, user_cache_dir=cache
    )
    assert (found.held_by, found.found) == (["user"], 1)
    assert found.step_hash == now.legacy_hash

    preview = api.plan_preview(FLAT, inputs={"factor": 5}, user_cache_dir=cache)
    assert preview.step("scaled").held_by == ["user"]
    api.explain_cache(FLAT, inputs={"factor": 5}, user_cache_dir=cache)
    # Looking writes nothing.
    assert _entries(cache) == saved

    result = _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    assert result.outputs["scaled"]["out"] == 40
    assert "scaled" not in result.executed_steps
    # The run records the entry at its current hash, as an alias.
    alias = _meta(cache, "scaled", now.step_hash)
    assert alias["step_hash"] == now.step_hash
    assert alias["earlier_hash"] == now.legacy_hash
    assert Path(alias["outputs"]["out"]["path"]).is_absolute()
    assert len(_entries(cache)) == len(saved) + 1


def test_instances_saved_under_the_earlier_rule_are_used(tmp_path, earlier_rule):
    recipe = _write(tmp_path, "mapped.yaml", MAPPED.format(default=2))
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path, inputs={"factor": 5})
    saved = _entries(cache)

    found = api.step_artifacts(
        recipe, "proc", inputs={"factor": 5}, user_cache_dir=cache
    )
    assert (found.instances, found.found, found.held_by) == (3, 3, ["user"])

    preview = api.plan_preview(recipe, inputs={"factor": 5}, user_cache_dir=cache)
    assert preview.step("proc").instances_held == {"user": 3}

    result = _run(recipe, cache, tmp_path, inputs={"factor": 5})
    assert result.outputs["merge"]["total"] == 300
    assert result.executed_steps == []
    # merge, and the three proc instances the run did not need, get aliases.
    assert result.migrated == {"merge": 1, "proc": 3}
    assert len(_entries(cache)) == len(saved) + 4


def test_a_survey_entry_saved_under_the_earlier_rule_is_used(tmp_path, earlier_rule):
    survey, user = tmp_path / "survey", tmp_path / "user"
    with earlier_rule:
        _run(
            FLAT, user, tmp_path, inputs={"factor": 5},
            survey_cache_dir=survey, cache_write_tier="survey",
        )
    preview = api.plan_preview(
        FLAT, inputs={"factor": 5}, user_cache_dir=user, survey_cache_dir=survey
    )
    assert preview.step("scaled").held_by == ["survey"]

    _run(FLAT, user, tmp_path, inputs={"factor": 5}, survey_cache_dir=survey)
    # The alias goes to the run's write tier and points into the survey tier.
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    alias = _meta(user, "scaled", now.step_hash)
    assert Path(alias["outputs"]["out"]["path"]).is_relative_to(survey)


def test_a_survey_write_run_records_its_alias_in_the_survey_tier(
    tmp_path, earlier_rule
):
    survey, user = tmp_path / "survey", tmp_path / "user"
    tiers = {"survey_cache_dir": survey, "cache_write_tier": "survey"}
    with earlier_rule:
        _run(FLAT, user, tmp_path, inputs={"factor": 5}, **tiers)
    result = _run(FLAT, user, tmp_path, inputs={"factor": 5}, **tiers)
    assert result.migrated == {"scaled": 1}
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    assert _meta(survey, "scaled", now.step_hash)["earlier_hash"] == now.legacy_hash
    assert not list(user.glob("scaled/*/meta.json"))


def test_new_work_is_saved_under_the_current_hash(tmp_path):
    cache = tmp_path / "cache"
    _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    key = entry_dir_parts("scaled", now.step_hash)[1]
    assert (cache / "scaled" / key / "meta.json").exists()


OPTIONAL = """\
recipe:
  name: optional_wired_input
  version: "1.0"
  schema_version: "1"

inputs:
  k:
    type: int
    default: {default}

steps:
  - id: start
    op: custom
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.const7
      outputs:
        v: {{type: int}}
      output_map: {{v: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}

  - id: plus
    op: custom
    inputs:
      x: ${{start.v}}
      k: ${{inputs.k}}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.addk
      inputs:
        x: {{type: int}}
        k: {{type: int, required: false}}
      outputs:
        out: {{type: int}}
      output_map: {{out: __return__}}
      dependency: {{name: pytest, version: ">=7.0", source: pypi}}
"""

NO_DEFAULT = """\
recipe:
  name: no_default_input
  version: "1.0"
  schema_version: "1"

inputs:
  factor:
    type: int

steps:
  - id: start
    op: custom
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.const7
      outputs:
        v: {type: int}
      output_map: {v: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}

  - id: scaled
    op: custom
    inputs:
      x: ${start.v}
    params:
      factor: ${inputs.factor}
    custom_spec:
      description: A test step.
      callable_path: _stage9_helpers.scale
      inputs:
        x: {type: int}
      params:
        factor: {type: int}
      outputs:
        out: {type: int}
      output_map: {out: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""


def test_wiring_gets_the_default_and_a_saved_value_keeps_hash_and_result(tmp_path):
    tried = _write(tmp_path, "tried.yaml", OPTIONAL.format(default=4))
    saved = _write(tmp_path, "saved.yaml", OPTIONAL.format(default=9))
    cache = tmp_path / "cache"

    first = _run(tried, cache, tmp_path)
    assert first.outputs["plus"]["out"] == 11
    passed = _run(tried, tmp_path / "other", tmp_path, inputs={"k": 4})
    assert passed.outputs["plus"]["out"] == 11
    assert _hashes(tried) == _hashes(tried, k=4)
    # No entry saved under the earlier rule computed what the wiring now gets.
    assert api.step_hashes(tried)["plus"].legacy_hash is None

    session = _run(tried, cache, tmp_path, inputs={"k": 9})
    assert session.outputs["plus"]["out"] == 16
    entries = _entries(cache)
    assert _hashes(saved) == _hashes(tried, k=9)
    after = _run(saved, cache, tmp_path)
    assert after.outputs["plus"]["out"] == 16
    assert "plus" not in after.executed_steps
    assert _entries(cache) == entries


def test_a_dag_built_without_the_inputs_hashes_the_values_run(tmp_path):
    from aa_recipe_manager.executor.sequential import SequentialExecutor

    recipe = _write(tmp_path, "nodefault.yaml", NO_DEFAULT)
    dag = api._load_dag(recipe)
    cache = tmp_path / "cache"
    results = [
        SequentialExecutor().execute(
            dag,
            inputs={"factor": factor},
            user_cache_dir=cache,
            outputs_dir=tmp_path / "outputs",
            checkpoint_mode="eager",
        )
        for factor in (5, 7)
    ]
    assert [r.outputs["scaled"]["out"] for r in results] == [35, 49]
    assert len(list(cache.glob("scaled/*/meta.json"))) == 2


def test_a_cold_fan_out_probes_no_more_with_an_explicit_input(tmp_path, monkeypatch):
    recipe = _write(tmp_path, "mapped.yaml", MAPPED.format(default=2))
    reads: list[str] = []
    original = checkpoint.CheckpointManager._read_meta

    def counting(self, step_id, step_hash=None):
        reads.append(step_id)
        return original(self, step_id, step_hash)

    monkeypatch.setattr(checkpoint.CheckpointManager, "_read_meta", counting)
    _run(recipe, tmp_path / "default", tmp_path)
    by_default = list(reads)
    reads.clear()
    _run(recipe, tmp_path / "explicit", tmp_path, inputs={"factor": 5})
    assert reads.count("proc") == by_default.count("proc")
    # Beyond that, the plain step after the fan out is looked up once at each
    # address, and the fan out source once for instances to record.
    assert len(reads) <= len(by_default) + 3


def test_explain_reports_an_earlier_rule_hit(tmp_path, earlier_rule):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    report = api.explain_cache(FLAT, inputs={"factor": 5}, user_cache_dir=cache)
    steps = {step.step_id: step for step in report.steps}
    assert (steps["scaled"].status, steps["scaled"].earlier_rule) == ("hit", True)
    assert (steps["start"].status, steps["start"].earlier_rule) == ("hit", False)
    assert "earlier hash rule" in report.format_text()


def test_clean_stale_keeps_an_entry_the_earlier_rule_serves(tmp_path, earlier_rule):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    removed = api.clean(FLAT, cache, inputs={"factor": 5}, mode="stale", dry_run=True)
    assert removed == []
    removed = api.clean(FLAT, cache, inputs={"factor": 6}, mode="stale", dry_run=True)
    assert [loc.parent.name for loc in removed] == ["scaled"]

    # Once a run records the alias, the value can move into the recipe: no
    # earlier hash is computed then, and the alias keeps the entry it uses.
    _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    saved = _flat_with_default(tmp_path, 5)
    assert api.clean(saved, cache, mode="stale", dry_run=True) == []


def _user_alias_of_a_survey_entry(tmp_path, earlier_rule):
    """A user root whose ``scaled`` alias records an entry in the survey root.

    Returns:
        The user root, and its folder at the entry's address, which holds
        only the alias note.
    """
    survey, user = tmp_path / "survey", tmp_path / "user"
    with earlier_rule:
        _run(
            FLAT, user, tmp_path, inputs={"factor": 5},
            survey_cache_dir=survey, cache_write_tier="survey",
        )
    _run(FLAT, user, tmp_path, inputs={"factor": 5}, survey_cache_dir=survey)
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    note = user / "scaled" / entry_dir_parts("scaled", now.legacy_hash)[1]
    assert [path.name for path in note.iterdir()] == ["aliased.json"]
    return user, note


def test_clean_all_removes_a_folder_that_holds_only_an_alias_note(
    tmp_path, earlier_rule
):
    user, note = _user_alias_of_a_survey_entry(tmp_path, earlier_rule)
    removed = api.clean(FLAT, user, inputs={"factor": 5}, mode="all")
    assert note.name in [loc.name for loc in removed]
    assert not (user / "scaled").exists()


def test_clean_stale_removes_an_alias_note_once_its_alias_goes(
    tmp_path, earlier_rule
):
    user, note = _user_alias_of_a_survey_entry(tmp_path, earlier_rule)
    # The alias is current, so the note it left stays.
    assert api.clean(FLAT, user, inputs={"factor": 5}, mode="stale") == []
    assert note.exists()

    # With another value the alias is stale, and its note goes with it.
    removed = api.clean(FLAT, user, inputs={"factor": 6}, mode="stale")
    assert len(removed) == 2
    assert not (user / "scaled").exists()


def test_a_run_reports_the_entries_the_earlier_rule_served(tmp_path, earlier_rule):
    recipe = _write(tmp_path, "mapped.yaml", MAPPED.format(default=2))
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path, inputs={"factor": 5})
    # Recomputing the collector reads every instance of the fan out.
    result = _run(
        recipe, cache, tmp_path, inputs={"factor": 5}, force_steps=["merge"]
    )
    served = {"proc": 3}
    assert {
        step: record.earlier_rule
        for step, record in result.step_dispositions.items()
        if record.earlier_rule
    } == served
    assert result.migrated == served
    notes = [line for line in result.logs if line.startswith("earlier hash rule")]
    assert len(notes) == 2
    assert "1 step(s) read" in notes[0] and "proc (3 instances)" in notes[0]
    assert "1 step(s) recorded under the current hash" in notes[1]
    manifest = json.loads(Path(result.manifest_file).read_text(encoding="utf-8"))
    assert manifest["earlier_rule"] == served
    assert manifest["migrated"] == served
    assert manifest["steps"]["proc"]["earlier_rule"] == 3
    assert "earlier_rule" not in manifest["steps"]["merge"]


def test_after_the_alias_run_a_saved_value_holds_every_step(tmp_path, earlier_rule):
    for name, recipe_of in (
        ("flat", lambda factor: _flat_with_default(tmp_path, factor)),
        (
            "mapped",
            lambda factor: _write(
                tmp_path, f"mapped_{factor}.yaml", MAPPED.format(default=factor)
            ),
        ),
    ):
        cache = tmp_path / name
        tried, saved = recipe_of(2), recipe_of(5)
        with earlier_rule:
            _run(tried, cache, tmp_path, inputs={"factor": 5})
        _run(tried, cache, tmp_path, inputs={"factor": 5})

        # The value moved into the recipe: nothing is passed, nothing is
        # looked up under the earlier rule, and every step is still held.
        assert all(h.legacy_hash is None for h in api.step_hashes(saved).values())
        preview = api.plan_preview(saved, user_cache_dir=cache)
        for step in preview.steps:
            if step.fanned_out:
                assert step.instances_held == {"user": 3}, step.step_id
            else:
                assert step.held_by == ["user"], step.step_id
        assert _run(saved, cache, tmp_path).executed_steps == []


def test_a_default_folder_is_tracked_from_the_first_run(tmp_path, earlier_rule):
    recipe, data = _folder_recipe(tmp_path)
    assert api.step_hashes(recipe)["count"].legacy_hash is None
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path)

    # The earlier rule never listed a default folder, so its entry may come
    # from other contents than the current hash records, and is not used.
    again = _run(recipe, cache, tmp_path)
    assert "count" in again.executed_steps
    assert again.outputs["count"]["n"] == 1
    assert again.migrated == {}

    (data / "b.txt").write_text("b", encoding="utf-8")
    changed = _run(recipe, cache, tmp_path)
    assert "count" in changed.executed_steps
    assert changed.outputs["count"]["n"] == 2


def test_a_default_folder_the_op_fingerprints_too_keeps_its_earlier_entry(
    tmp_path, earlier_rule
):
    recipe, data = _folder_recipe(
        tmp_path, spec_param="{type: path, fingerprint_mode: size}"
    )
    assert api.step_hashes(recipe)["count"].legacy_hash is not None
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path)

    # The param put the folder's listing in the earlier hash as well.
    again = _run(recipe, cache, tmp_path)
    assert "count" not in again.executed_steps
    assert again.migrated == {"count": 1}

    (data / "b.txt").write_text("b", encoding="utf-8")
    changed = _run(recipe, cache, tmp_path)
    assert "count" in changed.executed_steps
    assert changed.outputs["count"]["n"] == 2


def test_a_default_folder_the_op_lists_another_way_has_no_earlier_hash(tmp_path):
    recipe, _ = _folder_recipe(
        tmp_path, spec_param="{type: path, fingerprint_mode: names}"
    )
    assert api.step_hashes(recipe)["count"].legacy_hash is None


def test_a_folder_under_the_default_folder_has_no_earlier_hash(tmp_path):
    recipe, data = _folder_recipe(
        tmp_path,
        spec_param="{type: path, fingerprint_mode: size}",
        param="${inputs.folder}/sub",
    )
    (data / "sub").mkdir()
    assert api.step_hashes(recipe)["count"].legacy_hash is None


def test_a_step_after_an_unlisted_default_folder_has_no_earlier_hash(tmp_path):
    recipe, _ = _folder_recipe(tmp_path)
    text = recipe.read_text(encoding="utf-8") + (
        "\n"
        "  - id: more\n"
        "    op: custom\n"
        "    inputs:\n"
        "      x: ${count.n}\n"
        "    custom_spec:\n"
        "      description: A test step.\n"
        "      callable_path: _stage9_helpers.inc\n"
        "      inputs:\n"
        "        x: {type: int}\n"
        "      outputs:\n"
        "        out: {type: int}\n"
        "      output_map: {out: __return__}\n"
        '      dependency: {name: pytest, version: ">=7.0", source: pypi}\n'
    )
    hashes = api.step_hashes(_write(tmp_path, "two.yaml", text))
    assert hashes["count"].legacy_hash is None
    assert hashes["more"].legacy_hash is None


def test_a_forced_rerun_replaces_an_alias_recorded_for_an_unlisted_folder(
    tmp_path, earlier_rule, monkeypatch
):
    """The cache of a run made while such a folder's earlier entry was adopted."""
    recipe, data = _folder_recipe(tmp_path)
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path)
    (data / "b.txt").write_text("b", encoding="utf-8")
    with monkeypatch.context() as patch:
        patch.setattr(checkpoint, "_default_folder_unseen", lambda *args: False)
        adopted = _run(recipe, cache, tmp_path)
    assert adopted.migrated == {"count": 1}
    now = api.step_hashes(recipe)["count"].step_hash
    assert "earlier_hash" in _meta(cache, "count", now)

    # The alias stays readable at the current address, with the count of the
    # folder as the earlier run found it.
    assert _run(recipe, cache, tmp_path).outputs["count"]["n"] == 1

    forced = _run(recipe, cache, tmp_path, force_steps=["count"])
    assert forced.outputs["count"]["n"] == 2
    assert "earlier_hash" not in _meta(cache, "count", now)
    again = _run(recipe, cache, tmp_path)
    assert "count" not in again.executed_steps
    assert again.outputs["count"]["n"] == 2


def test_an_alias_to_a_deleted_entry_is_a_miss(tmp_path, earlier_rule):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    shutil.rmtree(cache / "scaled" / entry_dir_parts("scaled", now.legacy_hash)[1])

    result = _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    assert "scaled" in result.executed_steps
    assert result.outputs["scaled"]["out"] == 40
    assert "earlier_hash" not in _meta(cache, "scaled", now.step_hash)


def test_an_earlier_entry_without_its_artifacts_is_recomputed_at_the_current_hash(
    tmp_path, earlier_rule
):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    earlier = _meta(cache, "scaled", now.legacy_hash)
    entry = cache / "scaled" / entry_dir_parts("scaled", now.legacy_hash)[1]
    shutil.rmtree(entry / earlier["run_id"])

    result = _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    assert "scaled" in result.executed_steps
    assert result.outputs["scaled"]["out"] == 40
    assert result.migrated == {}
    fresh = _meta(cache, "scaled", now.step_hash)
    assert fresh["step_hash"] == now.step_hash
    assert "earlier_hash" not in fresh
    assert _meta(cache, "scaled", now.legacy_hash) == earlier

    again = _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    assert "scaled" not in again.executed_steps


def test_a_failed_run_reports_the_entries_it_recorded(
    tmp_path, earlier_rule, monkeypatch
):
    recipe = _write(tmp_path, "mapped.yaml", MAPPED.format(default=2))
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(recipe, cache, tmp_path, inputs={"factor": 5})

    def fail(values):
        raise RuntimeError("no total today")

    monkeypatch.setattr(helpers, "collect_sum", fail)
    with pytest.raises(Exception, match="no total today"):
        _run(recipe, cache, tmp_path, inputs={"factor": 5}, force_steps=["merge"])

    manifest = tmp_path / "outputs" / "manifest.json"
    recorded = json.loads(manifest.read_text(encoding="utf-8"))
    assert recorded["status"] == "failed"
    assert recorded["migrated"] == {"proc": 3}


def test_a_forced_run_saves_under_the_current_hash(tmp_path, earlier_rule):
    cache = tmp_path / "cache"
    with earlier_rule:
        _run(FLAT, cache, tmp_path, inputs={"factor": 5})
    _run(FLAT, cache, tmp_path, inputs={"factor": 5}, force=True)
    now = api.step_hashes(FLAT, inputs={"factor": 5})["scaled"]
    key = entry_dir_parts("scaled", now.step_hash)[1]
    assert (cache / "scaled" / key / "meta.json").exists()


def test_the_earlier_rule_pass_fingerprints_a_path_once(tmp_path, monkeypatch):
    # A str param, so the missing folder does not fail validation.
    text = FOLDER.replace("folder: {type: path}", "folder: {type: str}")
    dag = api._load_dag(_write(tmp_path, "folder.yaml", text))
    calls: list[str] = []
    original = checkpoint._path_fingerprint

    def counting(value, *args, **kwargs):
        calls.append(str(value))
        return original(value, *args, **kwargs)

    monkeypatch.setattr(checkpoint, "_path_fingerprint", counting)
    checkpoint.compute_step_fingerprints(
        dag, {"folder": "./missing"}, base_dir=tmp_path
    )
    assert calls == ["./missing"]
