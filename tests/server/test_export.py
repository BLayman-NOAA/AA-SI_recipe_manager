# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Exporting a session's recipe as a notebook, script or echodataflow flow."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from aa_recipe_manager.server.config import ServerConfig

from .conftest import FIXTURES, HEADERS

FLOW_FILES = [
    "flows_client_flat.py",
    "flow_registry_entry.txt",
    "params.client_flat.yaml",
    "deploy.client_flat.yaml",
    "requirements.txt",
    "README.md",
]

_SWEEP = """\
recipe:
  name: swept
  version: "1.0"
  schema_version: "1"

steps:
  - id: scaled
    op: custom
    params:
      x: 1
    sweep:
      factor: [1, 2]
    custom_spec:
      description: Multiply by a factor.
      callable_path: _stage9_helpers.scale
      params:
        x: {type: int}
        factor: {type: int}
      outputs:
        out: {type: int}
      output_map: {out: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""


@pytest.fixture
def folder(tmp_path):
    folder = tmp_path / "recipes"
    folder.mkdir()
    shutil.copy(FIXTURES / "flat.yaml", folder / "flat.yaml")
    (folder / "swept.yaml").write_text(_SWEEP, encoding="utf-8")
    return folder.resolve()


@pytest.fixture
def config(tmp_path, folder):
    return ServerConfig(state_dir=tmp_path / "state", recipe_roots=[folder], port=8765)


def open_recipe(client, folder, name: str = "flat.yaml") -> str:
    path = (folder / name).as_posix()
    response = client.post("/api/sessions", json={"path": path}, headers=HEADERS)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def export(client, sid: str, **body):
    return client.post(f"/api/sessions/{sid}/export", json=body, headers=HEADERS)


@pytest.mark.parametrize(
    ("format", "name"),
    [("notebook", "client_flat.ipynb"), ("script", "client_flat.py")],
)
def test_a_notebook_or_script_is_written_beside_the_recipe(
    client, folder, format, name
):
    sid = open_recipe(client, folder)

    response = export(client, sid, format=format)

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    target = (folder / name).as_posix()
    assert result == {
        "format": format,
        "target": target,
        "written": [target],
        "existing": [],
        "unsaved": False,
    }
    assert (folder / name).is_file()


def test_an_echodataflow_flow_writes_its_folder(client, folder):
    sid = open_recipe(client, folder)

    response = export(client, sid, format="echodataflow", path="edf")

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["target"] == (folder / "edf").as_posix()
    assert result["written"] == [(folder / "edf" / n).as_posix() for n in FLOW_FILES]
    assert sorted(p.name for p in (folder / "edf").iterdir()) == sorted(FLOW_FILES)


def test_a_dry_run_writes_nothing(client, folder):
    sid = open_recipe(client, folder)
    (folder / "client_flat.py").write_text("mine", encoding="utf-8")
    before = sorted(folder.iterdir())

    response = export(client, sid, format="script", dry_run=True)

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    target = (folder / "client_flat.py").as_posix()
    assert result["target"] == target
    assert result["written"] == [target]
    assert result["existing"] == [target]
    assert sorted(folder.iterdir()) == before
    assert (folder / "client_flat.py").read_text(encoding="utf-8") == "mine"


def test_a_dry_run_echodataflow_lists_the_default_folder(client, folder):
    sid = open_recipe(client, folder)

    result = export(client, sid, format="echodataflow", dry_run=True).json()["result"]

    default = folder / "echodataflow_out" / "client_flat"
    assert result["target"] == default.as_posix()
    assert result["written"] == [(default / n).as_posix() for n in FLOW_FILES]
    assert not default.exists()


def test_an_unsaved_edit_is_exported(client, folder):
    sid = open_recipe(client, folder)
    edit = {"kind": "set_param", "step": "scaled", "name": "factor", "value": 4321}
    response = client.post(
        f"/api/sessions/{sid}/edits", json={"operations": [edit]}, headers=HEADERS
    )
    assert response.status_code == 200, response.text
    version = response.json()["session"]["version"]

    response = export(client, sid, format="script", path="edited.py")

    assert response.status_code == 200, response.text
    assert response.json()["result"]["unsaved"] is True
    assert "4321" in (folder / "edited.py").read_text(encoding="utf-8")
    assert "4321" not in (folder / "flat.yaml").read_text(encoding="utf-8")
    session = client.get(f"/api/sessions/{sid}").json()
    assert session["version"] == version
    assert session["dirty"] == ["flat.yaml"]


def test_a_path_outside_the_roots_is_403(client, folder, tmp_path):
    sid = open_recipe(client, folder)

    response = export(
        client, sid, format="script", path=(tmp_path / "out.py").as_posix()
    )

    assert response.status_code == 403
    assert not (tmp_path / "out.py").exists()


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    ("format", "path"),
    [("script", "gs://bucket/out.py"), ("echodataflow", "s3://bucket/flows")],
)
def test_a_remote_url_is_400(client, folder, format, path, dry_run):
    sid = open_recipe(client, folder)
    before = sorted(p.name for p in folder.rglob("*"))

    response = export(client, sid, format=format, path=path, dry_run=dry_run)

    assert response.status_code == 400
    assert response.json()["message"] == f"{path} is a remote URL; choose a local path."
    assert sorted(p.name for p in folder.rglob("*")) == before


def test_an_existing_target_is_409_then_overwritten(client, folder):
    sid = open_recipe(client, folder)
    (folder / "out.py").write_text("mine", encoding="utf-8")

    refused = export(client, sid, format="script", path="out.py")
    assert refused.status_code == 409
    assert refused.json()["details"]["paths"] == [(folder / "out.py").as_posix()]
    assert (folder / "out.py").read_text(encoding="utf-8") == "mine"

    replaced = export(client, sid, format="script", path="out.py", overwrite=True)
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["result"]["existing"] == [(folder / "out.py").as_posix()]
    assert (folder / "out.py").read_text(encoding="utf-8") != "mine"


def test_an_existing_sidecar_is_409(client, folder):
    sid = open_recipe(client, folder)
    (folder / "edf").mkdir()
    (folder / "edf" / "README.md").write_text("mine", encoding="utf-8")

    response = export(client, sid, format="echodataflow", path="edf")

    assert response.status_code == 409
    assert response.json()["details"]["paths"] == [
        (folder / "edf" / "README.md").as_posix()
    ]


def test_the_recipes_own_file_is_refused(client, folder):
    sid = open_recipe(client, folder)
    (folder / "flat.config.yaml").write_text("inputs: {}\n", encoding="utf-8")
    texts = {p: p.read_text(encoding="utf-8") for p in folder.glob("flat*.yaml")}

    recipe = export(client, sid, format="notebook", path="flat.yaml", overwrite=True)
    config = export(
        client, sid, format="script", path="flat.config.yaml", overwrite=True
    )
    wrong_suffix = export(client, sid, format="script", path="out.ipynb")

    for response in (recipe, config, wrong_suffix):
        assert response.status_code == 400
    assert "must end in .ipynb" in recipe.json()["message"]
    assert "must end in .py" in wrong_suffix.json()["message"]
    assert {p: p.read_text(encoding="utf-8") for p in texts} == texts
    assert not (folder / "out.ipynb").exists()


def test_the_run_config_in_use_is_refused(client, folder):
    """A chosen run config may have any name, even that of a script."""
    sid = open_recipe(client, folder)
    (folder / "settings.py").write_text("inputs: {}\n", encoding="utf-8")
    chosen = client.put(
        f"/api/sessions/{sid}/config-file", json={"path": "settings.py"},
        headers=HEADERS,
    )
    assert chosen.status_code == 200, chosen.text

    response = export(client, sid, format="script", path="settings.py", overwrite=True)

    assert response.status_code == 400
    assert response.json()["error"] == "WorkspaceError"
    assert (folder / "settings.py").read_text(encoding="utf-8") == "inputs: {}\n"


def test_a_file_where_the_flow_folder_goes_is_refused(client, folder):
    sid = open_recipe(client, folder)
    (folder / "taken").write_text("mine", encoding="utf-8")

    for dry_run in (True, False):
        response = export(
            client, sid, format="echodataflow", path="taken", dry_run=dry_run,
            overwrite=True,
        )
        assert response.status_code == 400
        assert response.json()["error"] == "OutputPathError"
        assert "is a file" in response.json()["message"]
    assert (folder / "taken").read_text(encoding="utf-8") == "mine"


def test_a_folder_where_the_file_goes_is_refused(client, folder):
    sid = open_recipe(client, folder)
    (folder / "taken.ipynb").mkdir()

    for dry_run in (True, False):
        response = export(
            client, sid, format="notebook", path="taken.ipynb", dry_run=dry_run,
            overwrite=True,
        )
        assert response.status_code == 400
        assert "is a folder" in response.json()["message"]


def _link(link, target) -> None:
    """Make a symlink, skipping the test where none can be made."""
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks cannot be created here: {exc}")


def test_a_linked_file_in_the_flow_folder_is_checked_where_it_leads(
    client, folder, tmp_path
):
    sid = open_recipe(client, folder)
    edf = folder / "edf"
    edf.mkdir()
    outside = tmp_path / "outside.md"
    outside.write_text("mine", encoding="utf-8")
    _link(edf / "README.md", outside)

    escaped = export(client, sid, format="echodataflow", path="edf", overwrite=True)
    assert escaped.status_code == 403
    assert outside.read_text(encoding="utf-8") == "mine"

    (edf / "README.md").unlink()
    _link(edf / "README.md", folder / "flat.yaml")
    own = export(client, sid, format="echodataflow", path="edf", overwrite=True)
    assert own.status_code == 400
    assert own.json()["error"] == "WorkspaceError"

    (edf / "README.md").unlink()
    _link(edf / "README.md", folder / "nowhere.md")
    dangling = export(client, sid, format="echodataflow", path="edf")
    assert dangling.status_code == 409
    assert dangling.json()["details"]["paths"] == [(edf / "README.md").as_posix()]
    assert not (folder / "nowhere.md").exists()


def test_a_path_under_a_file_is_refused_by_the_dry_run_too(client, folder):
    sid = open_recipe(client, folder)

    for dry_run in (True, False):
        response = export(
            client, sid, format="script", path="flat.yaml/out.py", dry_run=dry_run
        )
        assert response.status_code == 400
        assert response.json()["error"] == "OutputPathError"
        assert "'flat.yaml' is a file" in response.json()["message"]


def test_a_write_that_fails_is_400(client, folder, monkeypatch):
    from aa_recipe_manager import api

    def refuse(*args, **kwargs):
        raise PermissionError("Access is denied")

    sid = open_recipe(client, folder)
    monkeypatch.setattr(api, "generate", refuse)

    response = export(client, sid, format="script", path="out.py")

    assert response.status_code == 400
    assert response.json()["error"] == "WorkspaceError"
    assert "could not be written: Access is denied" in response.json()["message"]


@pytest.mark.parametrize("name", ["flow.py", "flow.ipynb", "flow.yaml", "flow.YML"])
def test_a_flow_folder_named_like_a_file_is_refused(client, folder, name):
    sid = open_recipe(client, folder)

    response = export(client, sid, format="echodataflow", path=name, dry_run=True)

    assert response.status_code == 400
    assert "echodataflow export is a folder" in response.json()["message"]


@pytest.mark.parametrize(
    ("format", "name", "tracker"),
    [
        ("notebook", "out.ipynb", False),
        ("notebook", "out.ipynb", True),
        ("script", "out.py", False),
        ("echodataflow", "out", False),
    ],
)
def test_the_cli_writes_what_the_client_exports(
    client, folder, tmp_path, monkeypatch, format, name, tracker
):
    """An unedited session exports what aa-recipe generate writes from its folder.

    A notebook leaves the tracker out unless asked, as ``--no-tracker`` does.
    """
    from click.testing import CliRunner

    from aa_recipe_manager.cli import main

    (folder / "flat.config.yaml").write_text("inputs:\n  factor: 7\n", encoding="utf-8")
    sid = open_recipe(client, folder)
    response = export(
        client, sid, format=format, path=f"client/{name}", include_tracker=tracker
    )
    assert response.status_code == 200, response.text
    monkeypatch.chdir(folder)

    cli = folder / "cli" / name
    args = ["generate", "flat.yaml", "--format", format, "-o", str(cli)]
    if format == "notebook" and not tracker:
        args.append("--no-tracker")
    result = CliRunner().invoke(main, args)

    assert result.exit_code == 0, result.output
    exported = Path(response.json()["result"]["target"])
    pairs = (
        [(exported, cli)]
        if format != "echodataflow"
        else [(f, cli / f.name) for f in exported.iterdir()]
    )
    assert len(pairs) in (1, 6)
    for mine, theirs in pairs:
        assert mine.read_bytes() == theirs.read_bytes(), mine.name
    if format == "script":
        assert "factor = 7  # int" in cli.read_text(encoding="utf-8")


def test_a_blank_path_is_the_default(client, folder):
    sid = open_recipe(client, folder)

    response = export(client, sid, format="script", path="  ", dry_run=True)

    assert response.status_code == 200, response.text
    assert response.json()["result"]["target"] == (folder / "client_flat.py").as_posix()


def test_a_sweep_exported_as_echodataflow_is_400(client, folder):
    sid = open_recipe(client, folder, "swept.yaml")

    dry = export(client, sid, format="echodataflow", dry_run=True)
    real = export(client, sid, format="echodataflow")

    for response in (dry, real):
        assert response.status_code == 400
        assert response.json()["error"] == "UnsupportedRecipeError"
        assert "sweep" in response.json()["message"]
    assert not (folder / "echodataflow_out").exists()


def test_an_invalid_recipe_is_422_on_a_dry_run(client, folder):
    text = (folder / "flat.yaml").read_text(encoding="utf-8")
    (folder / "broken.yaml").write_text(
        text.replace("${start.v}", "${nowhere.v}"), encoding="utf-8"
    )
    sid = open_recipe(client, folder, "broken.yaml")

    response = export(client, sid, format="notebook", dry_run=True)

    assert response.status_code == 422
    assert not (folder / "client_flat.ipynb").exists()


def test_an_unknown_format_is_422(client, folder):
    sid = open_recipe(client, folder)

    assert export(client, sid, format="pdf").status_code == 422


@pytest.mark.parametrize(
    ("format", "name"),
    [("notebook", "out.ipynb"), ("script", "out.py"), ("echodataflow", "out")],
)
def test_an_export_makes_the_folders_it_goes_in(client, folder, format, name):
    sid = open_recipe(client, folder)
    path = f"new/deeper/{name}"

    dry = export(client, sid, format=format, path=path, dry_run=True)
    assert dry.status_code == 200, dry.text
    assert not (folder / "new").exists()
    response = export(client, sid, format=format, path=path)

    assert response.status_code == 200, response.text
    written = response.json()["result"]["written"]
    assert len(written) in (1, 6)
    assert all(Path(file).is_file() for file in written)


def export_content(client, sid: str, **body):
    return client.post(
        f"/api/sessions/{sid}/export/content", json=body, headers=HEADERS
    )


@pytest.mark.parametrize(
    ("format", "name"),
    [("notebook", "client_flat.ipynb"), ("script", "client_flat.py")],
)
def test_content_is_the_file_an_export_writes(client, folder, format, name):
    sid = open_recipe(client, folder)
    before = sorted(folder.iterdir())

    response = export_content(client, sid, format=format)

    assert response.status_code == 200, response.text
    assert sorted(folder.iterdir()) == before
    body = response.json()
    assert body["format"] == format
    assert body["name"] == name
    assert [file["name"] for file in body["files"]] == [name]
    assert export(client, sid, format=format).status_code == 200
    written = (folder / name).read_text(encoding="utf-8")
    assert body["files"][0]["text"] == written


def test_content_of_a_flow_is_its_six_files(client, folder):
    sid = open_recipe(client, folder)

    response = export_content(client, sid, format="echodataflow")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "client_flat"
    assert [file["name"] for file in body["files"]] == FLOW_FILES
    assert not (folder / "echodataflow_out").exists()
    assert export(client, sid, format="echodataflow", path="edf").status_code == 200
    for file in body["files"]:
        written = (folder / "edf" / file["name"]).read_text(encoding="utf-8")
        assert file["text"] == written, file["name"]


def test_content_has_the_unsaved_edits(client, folder):
    sid = open_recipe(client, folder)
    edit = {"kind": "set_param", "step": "scaled", "name": "factor", "value": 4321}
    response = client.post(
        f"/api/sessions/{sid}/edits", json={"operations": [edit]}, headers=HEADERS
    )
    assert response.status_code == 200, response.text

    body = export_content(client, sid, format="script").json()

    assert "4321" in body["files"][0]["text"]


def test_content_of_a_sweep_as_echodataflow_is_400(client, folder):
    sid = open_recipe(client, folder, "swept.yaml")

    response = export_content(client, sid, format="echodataflow")

    assert response.status_code == 400
    assert response.json()["error"] == "UnsupportedRecipeError"


def test_content_needs_a_known_format_and_session(client, folder):
    sid = open_recipe(client, folder)

    assert export_content(client, sid, format="pdf").status_code == 422
    assert export_content(client, sid).status_code == 422
    missing = export_content(client, "20260101-000000-abcdef", format="script")
    assert missing.status_code == 404


@pytest.mark.parametrize("route", [export, export_content])
def test_a_notebook_leaves_the_tracker_out_unless_asked(client, folder, route):
    sid = open_recipe(client, folder)

    def text(**body) -> str:
        if route is export:
            body["overwrite"] = True
        response = route(client, sid, format="notebook", **body)
        assert response.status_code == 200, response.text
        if route is export_content:
            return response.json()["files"][0]["text"]
        path = Path(response.json()["result"]["target"])
        return path.read_text(encoding="utf-8")

    assert "PipelineTracker" not in text()
    assert "PipelineTracker" in text(include_tracker=True)


def test_a_script_keeps_the_tracker(client, folder):
    sid = open_recipe(client, folder)

    response = export_content(client, sid, format="script")

    assert response.status_code == 200, response.text
    assert "PipelineTracker" in response.json()["files"][0]["text"]
