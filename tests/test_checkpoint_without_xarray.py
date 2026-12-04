# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""A recipe whose outputs are all JSON runs and caches without xarray."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from aa_recipe_manager import api

FIXTURES = Path(__file__).parent / "fixtures" / "client_recipes"


@pytest.mark.parametrize(
    "recipe, last, value",
    [("flat.yaml", "scaled", {"out": 24}), ("mapped.yaml", "merge", {"total": 126})],
)
def test_a_json_only_recipe_saves_and_hits_without_xarray(
    tmp_path, monkeypatch, recipe, last, value
):
    monkeypatch.setitem(sys.modules, "xarray", None)
    with pytest.raises(ImportError):
        import xarray  # noqa: F401

    def run():
        return api.execute(
            FIXTURES / recipe,
            user_cache_dir=tmp_path / "cache",
            outputs_dir=tmp_path / "outputs",
            checkpoint_mode="eager",
        )

    first = run()
    assert last in first.executed_steps
    assert list((tmp_path / "cache" / last).glob("*/meta.json"))

    second = run()
    assert second.executed_steps == []
    assert dict(second.outputs[last]) == value
