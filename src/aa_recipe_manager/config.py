# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Per-user run configuration file discovery and loading.

Storage locations (``user_cache_dir``, ``temp_dir``, ``outputs_dir``,
``survey_cache_dir``) and cloud credentials (``storage_options``) are
environment-specific, so they belong in a per-user config file rather than the
portable recipe. This module discovers and loads that file; the ``run`` CLI
command merges it under any explicit flags.

The recipe stays shareable (no bucket paths baked in); each user keeps their own
git-ignored config with their buckets.

Discovery order (first found wins):
  1. an explicit path (``--config`` / the ``explicit`` argument)
  2. the ``AA_RECIPE_CONFIG`` environment variable
  3. ``<recipe_dir>/<recipe_stem>.config.yaml`` — the per-recipe config, so
     multiple recipes sharing a directory can each target different buckets
  4. ``./aa-recipe.config.yaml`` (current working directory; shared defaults)
  5. ``~/.config/aa-recipe/config.yaml``

Only one file is loaded (no merging across locations).

Value precedence when the ``run`` command applies the config:
    explicit CLI flag > config file > recipe default > built-in default.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILENAME = "aa-recipe.config.yaml"
ENV_VAR = "AA_RECIPE_CONFIG"

#: Keys accepted at the top level of the config file.
_KNOWN_KEYS = frozenset(
    {
        "user_cache_dir",
        "temp_dir",
        "outputs_dir",
        "survey_cache_dir",
        "storage_options",
        "inputs",
        "executor",
        "dask_scheduler",
        "dask_workers",
        "spec_dirs",
    }
)


@dataclass
class RunConfig:
    """Resolved contents of a per-user run configuration file.

    Every field is optional; an absent config yields an all-empty instance, so
    callers can unconditionally consult it and fall back to their own defaults.

    ``survey_cache_dir`` is the shared (curated) cache read tier — everyone
    reads it, only curated runs write it. The *write tier* is deliberately not
    a config key: writing to the survey tier is a per-run act selected with
    ``--cache-write-tier`` (and enforced by bucket IAM, not by this client).
    """

    user_cache_dir: str | None = None
    temp_dir: str | None = None
    outputs_dir: str | None = None
    survey_cache_dir: str | None = None
    storage_options: dict[str, Any] | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    #: Default executor backend and its local-cluster sizing (CLI flags win).
    executor: str | None = None
    dask_scheduler: str | None = None
    dask_workers: int | None = None
    #: Extra spec library folders searched for ops a recipe uses that are not
    #: built in. Relative folders are resolved against the config file's folder.
    spec_dirs: list[str] = field(default_factory=list)
    #: Path the config was loaded from, or ``None`` when no file was found.
    source: Path | None = None


def default_config_search_paths(
    cwd: str | os.PathLike[str] | None = None,
) -> list[Path]:
    """Conventional auto-discovery locations, in precedence order.

    ``cwd`` stands in for the working directory, as when a recipe's own
    folder should be searched the way running from that folder would.
    """
    return [
        (Path.cwd() if cwd is None else Path(cwd)) / CONFIG_FILENAME,
        Path.home() / ".config" / "aa-recipe" / "config.yaml",
    ]


def recipe_config_candidate(recipe_path: str | os.PathLike[str]) -> Path:
    """Per-recipe config path: ``<recipe_stem>.config.yaml`` beside the recipe.

    E.g. ``examples/hb1603_gcs.yaml`` -> ``examples/hb1603_gcs.config.yaml``.
    Recipe-relative (not cwd-relative), so it is found no matter where the
    command is run from.
    """
    recipe = Path(recipe_path)
    return recipe.with_name(f"{recipe.stem}.config.yaml")


def discover_config_path(
    explicit: str | os.PathLike[str] | None = None,
    recipe_path: str | os.PathLike[str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Locate a run-config file, or return ``None`` if none is found.

    An *explicit* path (or one named by ``AA_RECIPE_CONFIG``) that does not
    exist is an error — the user clearly intended a specific file. The
    per-recipe and conventional locations are simply skipped when absent.
    """
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise FileNotFoundError(f"Config file not found: {path}")
        return path

    env_value = os.environ.get(ENV_VAR)
    if env_value:
        path = Path(env_value)
        if not path.is_file():
            raise FileNotFoundError(
                f"{ENV_VAR} points to a missing config file: {path}"
            )
        return path

    if recipe_path is not None:
        candidate = recipe_config_candidate(recipe_path)
        if candidate.is_file():
            return candidate

    for candidate in default_config_search_paths(cwd):
        if candidate.is_file():
            return candidate
    return None


def resolve_spec_dirs(entries: list[str], folder: str | os.PathLike[str]) -> list[str]:
    """A config's ``spec_dirs`` with relative folders joined onto its folder.

    ``contrib:<name>`` entries and absolute folders are kept as written.
    """
    return [
        item if is_spec_dir_kept(item) else str(Path(folder) / item)
        for item in entries
    ]


def is_spec_dir_kept(entry: str) -> bool:
    """Whether a ``spec_dirs`` entry names its folder wherever the config is."""
    return entry.startswith("contrib:") or Path(entry).is_absolute()


def load_run_config(
    explicit: str | os.PathLike[str] | None = None,
    recipe_path: str | os.PathLike[str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
) -> RunConfig:
    """Discover and parse a run-config file into a :class:`RunConfig`.

    Returns an empty ``RunConfig`` when no file is found. Raises ``ValueError``
    for a malformed file (invalid YAML, non-mapping top level, unknown keys, or
    wrong value types) so mistakes surface loudly instead of being silently
    ignored.
    """
    path = discover_config_path(explicit, recipe_path=recipe_path, cwd=cwd)
    if path is None:
        return RunConfig()

    with open(path, encoding="utf-8") as handle:
        try:
            data = yaml.safe_load(handle)
        except yaml.YAMLError as exc:
            raise ValueError(f"Config file {path} is not valid YAML: {exc}") from exc

    if data is None:
        return RunConfig(source=path)
    if not isinstance(data, dict):
        raise ValueError(
            f"Config file {path} must contain a mapping at the top level, "
            f"got {type(data).__name__}."
        )

    unknown = set(data) - _KNOWN_KEYS
    if unknown:
        raise ValueError(
            f"Config file {path} has unknown key(s): {', '.join(sorted(unknown))}. "
            f"Allowed keys: {', '.join(sorted(_KNOWN_KEYS))}."
        )

    for str_key in (
        "user_cache_dir",
        "temp_dir",
        "outputs_dir",
        "survey_cache_dir",
        "executor",
        "dask_scheduler",
    ):
        if str_key in data and data[str_key] is not None and not isinstance(
            data[str_key], str
        ):
            raise ValueError(
                f"Config file {path}: '{str_key}' must be a string, got "
                f"{type(data[str_key]).__name__}."
            )
    if data.get("dask_workers") is not None and not isinstance(
        data["dask_workers"], int
    ):
        raise ValueError(
            f"Config file {path}: 'dask_workers' must be an integer, got "
            f"{type(data['dask_workers']).__name__}."
        )

    storage_options = data.get("storage_options")
    if storage_options is not None and not isinstance(storage_options, dict):
        raise ValueError(
            f"Config file {path}: 'storage_options' must be a mapping, got "
            f"{type(storage_options).__name__}."
        )

    inputs = data.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise ValueError(
            f"Config file {path}: 'inputs' must be a mapping, got "
            f"{type(inputs).__name__}."
        )

    spec_dirs = data.get("spec_dirs") or []
    if not isinstance(spec_dirs, list) or not all(
        isinstance(item, str) for item in spec_dirs
    ):
        raise ValueError(
            f"Config file {path}: 'spec_dirs' must be a list of folder paths."
        )
    spec_dirs = resolve_spec_dirs(spec_dirs, path.parent)

    return RunConfig(
        user_cache_dir=data.get("user_cache_dir"),
        temp_dir=data.get("temp_dir"),
        outputs_dir=data.get("outputs_dir"),
        survey_cache_dir=data.get("survey_cache_dir"),
        storage_options=storage_options,
        inputs=dict(inputs),
        executor=data.get("executor"),
        dask_scheduler=data.get("dask_scheduler"),
        dask_workers=data.get("dask_workers"),
        spec_dirs=spec_dirs,
        source=path,
    )
