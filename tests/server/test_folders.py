# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Listing the folders under the recipe roots."""

from __future__ import annotations

import pytest

from aa_recipe_manager.server.config import ServerConfig


@pytest.fixture
def roots(tmp_path):
    first = tmp_path / "recipes"
    (first / "HB1603" / "UC1").mkdir(parents=True)
    (first / "beta").mkdir()
    (first / "Alpha").mkdir()
    (first / ".git").mkdir()
    (first / "survey.yaml").write_text("x", encoding="utf-8")
    (first / ".hidden.yaml").write_text("x", encoding="utf-8")
    second = tmp_path / "more"
    second.mkdir()
    return [first.resolve(), second.resolve()]


@pytest.fixture
def config(tmp_path, roots):
    return ServerConfig(state_dir=tmp_path / "state", recipe_roots=roots, port=8765)


def test_no_path_lists_the_roots(client, roots):
    for query in ("", "?path=", "?path=%20"):
        response = client.get(f"/api/folders{query}")

        assert response.status_code == 200, response.text
        assert response.json() == {
            "path": None,
            "parent": None,
            "folders": [],
            "files": [],
            "roots": [root.as_posix() for root in roots],
        }


def test_a_root_lists_its_folders_and_files(client, roots):
    response = client.get("/api/folders", params={"path": roots[0].as_posix()})

    assert response.status_code == 200, response.text
    assert response.json() == {
        "path": roots[0].as_posix(),
        "parent": None,
        "folders": ["Alpha", "beta", "HB1603"],
        "files": ["survey.yaml"],
        "roots": [root.as_posix() for root in roots],
    }


def test_a_subfolder_names_its_parent(client, roots):
    folder = roots[0] / "HB1603" / "UC1"

    body = client.get("/api/folders", params={"path": str(folder)}).json()

    assert body["path"] == folder.as_posix()
    assert body["parent"] == (roots[0] / "HB1603").as_posix()
    assert body["folders"] == []
    assert body["files"] == []


def test_a_path_outside_the_roots_is_403(client, tmp_path, roots):
    for path in (tmp_path, roots[0] / ".." / "state"):
        response = client.get("/api/folders", params={"path": str(path)})

        assert response.status_code == 403
        assert response.json()["error"] == "PathNotAllowed"


def test_a_missing_folder_is_404(client, roots):
    response = client.get(
        "/api/folders", params={"path": (roots[0] / "nowhere").as_posix()}
    )

    assert response.status_code == 404


def test_a_file_or_a_relative_path_is_400(client, roots):
    file = client.get(
        "/api/folders", params={"path": (roots[0] / "survey.yaml").as_posix()}
    )
    relative = client.get("/api/folders", params={"path": "HB1603"})

    assert file.status_code == 400
    assert "is a file" in file.json()["message"]
    assert relative.status_code == 400
    assert "must be absolute" in relative.json()["message"]
