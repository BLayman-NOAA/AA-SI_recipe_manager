# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Folders under the recipe roots, for choosing where a file is written."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request

from aa_recipe_manager.server.errors import PathNotAllowed
from aa_recipe_manager.server.models import FolderListing
from aa_recipe_manager.server.routers import ERROR_RESPONSES

router = APIRouter(prefix="/folders", tags=["Folders"], responses=ERROR_RESPONSES)


@router.get("", response_model=FolderListing)
def list_folder(request: Request, path: str | None = None):
    """What a folder under a recipe root holds; no path lists the roots.

    Read only. A path outside the roots is 403 and a missing one 404.
    """
    roots = [Path(root).resolve() for root in request.app.state.config.recipe_roots]
    return folder_listing(roots, path)


def folder_listing(roots: list[Path], path: str | None) -> dict[str, Any]:
    """List a folder under one of the roots, or the roots themselves.

    Args:
        roots: The recipe roots, resolved.
        path: An absolute folder path; None or blank lists the roots.

    Returns:
        ``path``, ``parent``, ``folders``, ``files`` and ``roots``, as
        :class:`FolderListing` describes.

    Raises:
        ValueError: The path is relative, or names a file.
        PathNotAllowed: The folder is not under a root, or cannot be read.
        FileNotFoundError: The folder does not exist.
    """
    listing: dict[str, Any] = {
        "path": None,
        "parent": None,
        "folders": [],
        "files": [],
        "roots": [root.as_posix() for root in roots],
    }
    if path is None or not path.strip():
        return listing
    target = Path(path.strip()).expanduser()
    if not target.is_absolute():
        raise ValueError(f"A folder path must be absolute: {path}")
    target = target.resolve()
    if not any(target.is_relative_to(root) for root in roots):
        raise PathNotAllowed(f"{path} is not under a recipe root.")
    if not target.exists():
        raise FileNotFoundError(f"Folder not found: {path}")
    if not target.is_dir():
        raise ValueError(f"{path} is a file, not a folder.")
    try:
        entries = [e for e in target.iterdir() if not e.name.startswith(".")]
    except PermissionError as exc:
        raise PathNotAllowed(f"{path} cannot be read.") from exc
    folders = [entry.name for entry in entries if entry.is_dir()]
    files = [entry.name for entry in entries if not entry.is_dir()]
    listing.update(
        path=target.as_posix(),
        parent=None if target in roots else target.parent.as_posix(),
        folders=sorted(folders, key=_name_order),
        files=sorted(files, key=_name_order),
    )
    return listing


def _name_order(name: str) -> tuple[str, str]:
    """Sort names ignoring case, then by case."""
    return name.casefold(), name
