# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""A session finds ops in the spec libraries its run config names."""

from __future__ import annotations

import pytest

from aa_recipe_manager.server.config import ServerConfig

from .conftest import HEADERS, start, wait_for

ENDED = {"completed", "failed", "cancelled", "interrupted"}

_ADD_SPEC = """\
op: tst_add
description: Add two numbers.
category: processing
params:
  a: {type: int, required: true}
  b: {type: int, required: true}
outputs:
  total: {type: int}
implementations:
  - key: default
    callable_path: _stage9_helpers.add
    default: true
    dependency: {name: pytest, version: ">=7.0", source: pypi}
    output_map: {total: __return__}
"""

_RECIPE = """\
recipe:
  name: library_recipe
  version: "1.0"
  schema_version: "1"

steps:
  - id: add
    op: tst_add
    params:
      a: 2
      b: 3
"""


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "recipes"
    (folder / "specs").mkdir(parents=True)
    (folder / "specs" / "tst_add.yaml").write_text(_ADD_SPEC, encoding="utf-8")
    (folder / "library.yaml").write_text(_RECIPE, encoding="utf-8")
    return folder


@pytest.fixture
def config(tmp_path, folder):
    return ServerConfig(
        state_dir=tmp_path / "state", recipe_roots=[folder], port=8765
    )


def open_library(client, folder, spec_dirs: str) -> dict:
    """Write the recipe's run config with ``spec_dirs`` and open the recipe."""
    (folder / "library.config.yaml").write_text(
        f"user_cache_dir: cache\nspec_dirs: {spec_dirs}\n", encoding="utf-8"
    )
    path = (folder / "library.yaml").as_posix()
    response = client.post("/api/sessions", json={"path": path}, headers=HEADERS)
    assert response.status_code == 201, response.text
    return response.json()


def step_node(session: dict) -> dict:
    return next(n for n in session["graph"]["nodes"] if n["id"] == "add")


def test_a_library_op_opens_previews_and_runs(run_client, folder):
    session = open_library(run_client, folder, "[specs]")
    sid = session["id"]

    assert session["validation"]["valid"], session["validation"]
    node = step_node(session)
    assert node["description"] == "Add two numbers."
    assert [o["name"] for o in node["outputs"]] == ["total"]
    assert node["hash"] is not None

    preview = run_client.get(f"/api/sessions/{sid}/preview")
    assert preview.status_code == 200, preview.text
    assert [s["planned"] for s in preview.json()["steps"]] == ["compute"]

    run = wait_for(
        run_client, start(run_client, sid, mode="to", targets=["add"])["id"], ENDED
    )
    assert run["status"] == "completed", run

    found = run_client.get(f"/api/sessions/{sid}/steps/add/artifacts")
    assert found.status_code == 200, found.text
    assert found.json()["held_by"] == ["user"]
    read = run_client.get(f"/api/sessions/{sid}/steps/add/artifacts/total/json")
    assert read.status_code == 200, read.text
    assert read.json()["data"] == 5


def test_without_spec_dirs_the_op_is_unknown(client, folder):
    session = open_library(client, folder, "[]")

    assert not session["validation"]["valid"]
    messages = [p["message"] for p in session["validation"]["problems"]]
    assert any("tst_add" in message for message in messages)
    assert step_node(session)["outputs"] == []


def test_a_missing_spec_folder_is_a_run_config_error(client, folder):
    session = open_library(client, folder, "[specs, absent]")

    assert not session["validation"]["valid"]
    messages = [p["message"] for p in session["validation"]["problems"]]
    assert any(m.startswith("Run config: Spec folder not found") for m in messages)
    assert session["run_config"]["error"].startswith("Spec folder not found")
    assert step_node(session)["description"] == "Add two numbers."


@pytest.mark.parametrize(
    ("name", "text", "reason"),
    [
        ("tst_add_again.yaml", _ADD_SPEC, "more than one spec library"),
        ("tst_add.yaml", "op: tst_add\noutputs: 3\n", "Invalid spec"),
        ("broken.yaml", "op: [unclosed\n", "is not valid YAML"),
    ],
)
def test_a_library_that_does_not_load_is_a_run_config_error(
    client, folder, name, text, reason
):
    (folder / "specs" / name).write_text(text, encoding="utf-8")

    session = open_library(client, folder, "[specs]")

    assert reason in session["run_config"]["error"]
    assert not session["validation"]["valid"]
    assert step_node(session)["outputs"] == []
    sid = session["id"]
    assert client.get(f"/api/sessions/{sid}").status_code == 200
    fixed = client.put(
        f"/api/sessions/{sid}/config", json={"executor": "dask"}, headers=HEADERS
    )
    assert fixed.status_code == 200, fixed.text


def test_a_session_that_fails_to_open_leaves_no_folder(client, folder, monkeypatch):
    from aa_recipe_manager.server import sessions

    def broken(self):
        raise RuntimeError("no document")

    monkeypatch.setattr(sessions.Session, "document", broken)
    path = (folder / "library.yaml").as_posix()

    with pytest.raises(RuntimeError, match="no document"):
        client.post("/api/sessions", json={"path": path}, headers=HEADERS)

    state = folder.parent / "state" / "sessions"
    assert not state.exists() or list(state.iterdir()) == []


def test_a_sync_rereads_a_run_config_fixed_on_disk(client, folder):
    session = open_library(client, folder, "[../nope]")
    sid = session["id"]
    assert session["run_config"]["error"].startswith("Spec folder not found")
    (folder / "library.config.yaml").write_text(
        "user_cache_dir: cache\nspec_dirs: [specs]\n", encoding="utf-8"
    )

    response = client.post(f"/api/sessions/{sid}/sync", headers=HEADERS)

    assert response.status_code == 200, response.text
    synced = response.json()["session"]
    assert synced["run_config"]["error"] is None
    assert synced["validation"]["valid"], synced["validation"]
    assert step_node(synced)["description"] == "Add two numbers."
    assert synced["version"] == session["version"] + 1
    again = client.post(f"/api/sessions/{sid}/sync", headers=HEADERS).json()
    assert again["session"]["version"] == synced["version"]


def test_choosing_the_config_in_use_again_rereads_it(client, folder):
    (folder / "chosen.yaml").write_text("spec_dirs: [../nope]\n", encoding="utf-8")
    sid = open_library(client, folder, "[]")["id"]
    body = {"path": (folder / "chosen.yaml").as_posix()}
    chosen = client.put(f"/api/sessions/{sid}/config-file", json=body, headers=HEADERS)
    assert chosen.json()["run_config"]["error"].startswith("Spec folder not found")
    (folder / "chosen.yaml").write_text("spec_dirs: [specs]\n", encoding="utf-8")

    again = client.put(f"/api/sessions/{sid}/config-file", json=body, headers=HEADERS)

    assert again.status_code == 200, again.text
    assert again.json()["run_config"]["error"] is None
    assert again.json()["validation"]["valid"]


def test_a_config_change_to_spec_dirs_takes_effect(client, folder):
    sid = open_library(client, folder, "[]")["id"]
    (folder / "library.config.yaml").write_text(
        "spec_dirs: [specs]\n", encoding="utf-8"
    )

    response = client.put(f"/api/sessions/{sid}/config", json={}, headers=HEADERS)

    assert response.status_code == 200, response.text
    assert response.json()["validation"]["valid"]


def test_a_new_run_config_lists_a_library_ops_required_input(client, folder):
    (folder / "aa-recipe.config.yaml").write_text(
        "spec_dirs: [specs]\n", encoding="utf-8"
    )
    (folder / "library.yaml").write_text(
        _RECIPE.replace("a: 2", "a: ${inputs.a}")
        + "inputs:\n  a: {type: int}\n",
        encoding="utf-8",
    )
    path = (folder / "library.yaml").as_posix()
    sid = client.post("/api/sessions", json={"path": path}, headers=HEADERS).json()[
        "id"
    ]

    response = client.post(
        f"/api/sessions/{sid}/config-file", json={}, headers=HEADERS
    )

    assert response.status_code == 201, response.text
    text = (folder / "library.config.yaml").read_text(encoding="utf-8")
    assert "  a: null" in text
