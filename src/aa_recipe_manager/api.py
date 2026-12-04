# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Python API: user-facing wrappers over core pipeline logic.

Each function accepts a recipe path (str or Path) or a pre-loaded Recipe/PipelineDAG
object, builds the necessary internal objects, and delegates to the appropriate
Layer 2/3 component. No business logic lives here.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aa_recipe_manager.exceptions import (
    AmbiguousImplementationError,
    ArtifactNotFound,  # noqa: F401  (re-exported)
    ArtifactTooLarge,  # noqa: F401  (re-exported)
    DependencyConflictError,
    DependencyVersionError,
    ImplementationNotFoundError,
    OutputPathError,
    RecipeParseError,
    RecipeValidationError,
    SpecNotFoundError,
    UnknownStepError,  # noqa: F401  (re-exported)
    UpstreamNotCachedError,  # noqa: F401  (re-exported)
)
from aa_recipe_manager.executor.checkpoint import (  # noqa: F401  (re-exported)
    DEFAULT_OUTPUT_ROOT,
    PROVENANCE_DIR,
)
from aa_recipe_manager.preview import (  # noqa: F401  (re-exported)
    PlanPreview,
    StepPreview,
    survey_hits_lost,
)
from aa_recipe_manager.storage import StorageLocation
from aa_recipe_manager.validation import (
    DryRunEngine,
    DryRunReport,
    explicitly_required,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from aa_recipe_manager.artifacts import (  # noqa: F401  (re-exported)
        ArtifactInfo,
        ArtifactJson,
        StepArtifacts,
    )
    from aa_recipe_manager.config import RunConfig
    from aa_recipe_manager.docs.site_data import SiteDataResult
    from aa_recipe_manager.events import CancelToken, EventSink
    from aa_recipe_manager.model.types import CheckpointMode, PipelineDAG, Recipe


#: Names re-exported from modules imported on first use.
_LAZY_EXPORTS = {
    "ArtifactInfo": "aa_recipe_manager.artifacts",
    "ArtifactJson": "aa_recipe_manager.artifacts",
    "StepArtifacts": "aa_recipe_manager.artifacts",
}


def __getattr__(name: str) -> Any:
    """Import a lazily re-exported name, such as ``ArtifactInfo``, on first use."""
    module = _LAZY_EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(module), name)


@dataclass
class EnvCreateResult:
    """Result of create_env()."""

    env_path: Path
    installed: list[str] = field(default_factory=list)
    skipped_local: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class OpDocsResult:
    """Result of export_op_docs()."""

    html: str
    output: Path | None = None
    counts: dict[str, int] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)
    stale_links: list[str] = field(default_factory=list)


def _apply_recipe_overrides(
    recipe: Recipe,
    *,
    implementation_override: str | None = None,
) -> Recipe:
    """Return a recipe copy with any requested call-site overrides applied."""
    if implementation_override is None:
        return recipe

    overridden_steps = [
        step.model_copy(update={"implementation_override": implementation_override})
        for step in recipe.steps
    ]
    return recipe.model_copy(update={"steps": overridden_steps})


def _load_dag(
    recipe: str | Path | Recipe,
    *,
    input_values: dict[str, Any] | None = None,
    implementation_override: str | None = None,
    check_versions: bool = False,
    base_dir: str | Path | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> PipelineDAG:
    """Build a PipelineDAG from a recipe path or Recipe object.

    Ops the recipe uses that are not built in are looked up in the spec
    libraries: the folders in ``spec_dirs``, then the contrib sets shipped with
    the package (see :func:`registry.loader.load_registry`).
    """
    from aa_recipe_manager.model.types import Recipe as RecipeModel
    from aa_recipe_manager.parser.dag_builder import build_dag
    from aa_recipe_manager.parser.yaml_reader import load_recipe
    from aa_recipe_manager.registry.loader import load_registry, recipe_ops

    if isinstance(recipe, (str, Path)):
        loaded = load_recipe(recipe)
    elif isinstance(recipe, RecipeModel):
        loaded = recipe
    else:
        raise TypeError(
            f"recipe must be a path (str or Path) or a Recipe object, got {type(recipe)!r}"
        )

    loaded = _apply_recipe_overrides(
        loaded,
        implementation_override=implementation_override,
    )

    registry = load_registry(recipe_ops(loaded), spec_dirs)
    return build_dag(
        loaded,
        registry,
        input_values=input_values,
        check_versions=check_versions,
        base_dir=base_dir,
    )


def load(recipe_path: str | Path) -> PipelineDAG:
    """Parse a recipe file and build a validated PipelineDAG.

    Raises RecipeParseError or RecipeValidationError on failure.
    """
    return _load_dag(recipe_path, check_versions=False)


def generate(
    recipe: str | Path | Recipe,
    *,
    output: str | Path | None = None,
    output_format: str = "notebook",
    overwrite: bool = False,
    include_provenance: bool = True,
    include_tracker: bool = True,
    implementation_override: str | None = None,
    cache_aware: bool = False,
    inputs: dict[str, Any] | None = None,
    spec_dirs: Sequence[str | Path] = (),
    base_dir: str | Path | None = None,
) -> Path:
    """Generate a Jupyter notebook, Python script or echodataflow flow from a recipe.

    Parameters
    ----------
    recipe:
        Recipe file path or pre-loaded Recipe object.
    output:
        Output path. Defaults to <recipe_name>.ipynb next to the recipe file
        (or under ``base_dir``, else the current directory, when a Recipe
        object is passed). For ``"echodataflow"`` it is a folder, defaulting
        to ``echodataflow_out/<flow key>`` in the same place. See
        :func:`generate_targets`.
    output_format:
        "notebook" (default), "script", or "echodataflow". The last writes a
        Prefect flow module for echodataflow with its registry entry, YAML
        config fragments and requirements, and returns the module's path.
    overwrite:
        Overwrite the output files if they already exist. Without it, any
        file the call would write that exists raises ``FileExistsError``
        before anything is written.
    include_provenance:
        Include a provenance cell in the generated output.
    include_tracker:
        Include tracker setup, step wrappers, and recipe save cell in the
        generated output.
    implementation_override:
        Force a specific implementation key for all steps.
    cache_aware:
        Emit cache-aware step cells that check for existing outputs.
    inputs:
        Pipeline-level input values. They build the DAG, so params and
        relative paths are checked with them, and they are the values the
        output starts from: the notebook or script inputs cell holds each
        given value, else the declared default (a TODO when neither exists),
        and step params that refer to an input use its variable, so editing
        the inputs cell takes effect. For echodataflow they become the flow
        parameters' defaults and the values in ``params.<flow>.yaml``; a
        required input given a value becomes a parameter with that default.
    spec_dirs:
        Extra spec library folders, as for :func:`execute`.
    base_dir:
        Directory that relative local paths in the recipe are checked under
        (default: the working directory), and where a Recipe object's
        default output goes.

    Returns the path to the written output file. Raises
    :class:`OutputPathError` for an output path of the wrong kind, as
    :func:`generate_targets` describes.
    """
    from aa_recipe_manager.generator.core import CodeGenerator
    from aa_recipe_manager.registry.loader import load_registry, recipe_ops

    recipe_path = Path(recipe) if isinstance(recipe, (str, Path)) else None
    dag = _load_dag(
        recipe,
        input_values=inputs,
        implementation_override=implementation_override,
        check_versions=False,
        base_dir=base_dir,
        spec_dirs=spec_dirs,
    )

    name = dag.recipe.name
    output = _generate_output(name, recipe_path, output, output_format, base_dir)
    files = _output_files(name, output, output_format)
    _check_output_path(output, files, output_format)
    existing = [file for file in files if file.exists()]
    if existing and not overwrite:
        listed = ", ".join(str(target) for target in existing)
        raise FileExistsError(
            f"Output already exists: {listed}. Pass overwrite=True to overwrite."
        )

    options: dict[str, Any] = {
        "include_provenance": include_provenance,
        "include_tracker": include_tracker,
        "cache_aware": cache_aware,
    }
    if recipe_path is not None:
        options["recipe_path"] = str(recipe_path)
    if implementation_override is not None:
        options["implementation_override"] = implementation_override
    if inputs:
        options["input_values"] = dict(inputs)

    registry = load_registry(recipe_ops(dag.recipe), spec_dirs)
    gen = CodeGenerator(registry)
    return gen.generate(dag, output, backend=output_format, options=options)


#: The formats :func:`generate` writes, with the suffix of each one's file. An
#: echodataflow flow is a folder, so it has none.
GENERATE_FORMATS: dict[str, str | None] = {
    "notebook": ".ipynb",
    "script": ".py",
    "echodataflow": None,
}


def generate_output(
    recipe: str | Path | Recipe,
    *,
    output: str | Path | None = None,
    output_format: str = "notebook",
    base_dir: str | Path | None = None,
) -> Path:
    """The path a :func:`generate` call with these arguments writes to.

    The notebook or script, or the folder for echodataflow. Nothing is
    written and no DAG is built; only the recipe's name is read.

    Args:
        recipe: Recipe file path or pre-loaded Recipe object.
        output: The output path, as for :func:`generate`.
        output_format: One of :data:`GENERATE_FORMATS`.
        base_dir: As for :func:`generate`; where a Recipe object's default
            output goes.

    Raises:
        ValueError: ``output_format`` is not a known format.
        RecipeParseError: The recipe file does not parse.
    """
    name, recipe_path = _name_and_path(recipe)
    return _generate_output(name, recipe_path, output, output_format, base_dir)


def generate_targets(
    recipe: str | Path | Recipe,
    *,
    output: str | Path | None = None,
    output_format: str = "notebook",
    base_dir: str | Path | None = None,
) -> list[Path]:
    """The files a :func:`generate` call with these arguments writes.

    Nothing is written and no DAG is built; only the recipe's name is read.
    The arguments are those of :func:`generate_output`.

    Returns:
        The main file first: the notebook or script, or for echodataflow the
        flow module followed by its five sidecar files.

    Raises:
        ValueError: ``output_format`` is not a known format.
        OutputPathError: The path names the wrong kind of thing: an
            echodataflow folder named like a file or that is a file, a path
            under a file, or a folder where a file goes. :func:`generate`
            refuses the same.
        RecipeParseError: The recipe file does not parse.
    """
    name, recipe_path = _name_and_path(recipe)
    folder = _generate_output(name, recipe_path, output, output_format, base_dir)
    files = _output_files(name, folder, output_format)
    _check_output_path(folder, files, output_format)
    return files


#: Suffixes an echodataflow output folder may not have, as they name files.
_FILE_SUFFIXES = (".py", ".ipynb", ".yaml", ".yml")


def _check_output_path(output: Path, files: list[Path], output_format: str) -> None:
    """Refuse an output path that names the wrong kind of thing.

    Args:
        output: The notebook or script, or the echodataflow folder.
        files: The files written there.
        output_format: One of :data:`GENERATE_FORMATS`.

    Raises:
        OutputPathError: An echodataflow folder is named like a file or is
            a file, the output would go under a file, or a file to write is
            a folder.
    """
    if output_format == "echodataflow":
        if output.suffix.lower() in _FILE_SUFFIXES:
            raise OutputPathError(
                f"An echodataflow export is a folder, not a file: {output}"
            )
        if output.exists() and not output.is_dir():
            raise OutputPathError(
                f"'{output.name}' is a file; an echodataflow export needs a folder."
            )
    above = next((parent for parent in output.parents if parent.exists()), None)
    if above is not None and not above.is_dir():
        raise OutputPathError(
            f"'{above.name}' is a file, so the output cannot go under it: {output}"
        )
    folders = [file for file in files if file.is_dir()]
    if folders:
        raise OutputPathError(f"'{folders[0]}' is a folder; a file goes there.")


def _name_and_path(recipe: str | Path | Recipe) -> tuple[str, Path | None]:
    """A recipe's name, and its file when it is given as a path."""
    from aa_recipe_manager.parser.yaml_reader import load_recipe

    if isinstance(recipe, (str, Path)):
        return load_recipe(recipe).name, Path(recipe)
    return recipe.name, None


def _generate_output(
    name: str,
    recipe_path: Path | None,
    output: str | Path | None,
    output_format: str,
    base_dir: str | Path | None,
) -> Path:
    """The file, or echodataflow folder, :func:`generate` writes for ``name``."""
    from aa_recipe_manager.generator.echodataflow.sidecars import flow_slug

    if output_format not in GENERATE_FORMATS:
        raise ValueError(
            f"Unknown output format {output_format!r}. Available: "
            + ", ".join(GENERATE_FORMATS)
        )
    if output is not None:
        return Path(output)
    if recipe_path is not None:
        folder = recipe_path.parent
    else:
        folder = Path(base_dir) if base_dir is not None else Path(".")
    if output_format == "echodataflow":
        return folder / "echodataflow_out" / flow_slug(name)
    return folder / f"{name}{GENERATE_FORMATS[output_format]}"


def _output_files(name: str, output: Path, output_format: str) -> list[Path]:
    """The files written at ``output``, the main one first."""
    from aa_recipe_manager.generator.echodataflow.sidecars import (
        flow_slug,
        module_name,
        sidecar_names,
    )

    if output_format != "echodataflow":
        return [output]
    slug = flow_slug(name)
    return [output / module_name(slug), *(output / n for n in sidecar_names(slug))]


def dry_run(
    recipe: str | Path | Recipe,
    *,
    inputs: dict[str, Any] | None = None,
    visualize: bool = False,
    check_versions: bool = True,
    base_dir: str | Path | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> DryRunReport:
    """Validate a recipe and return a structured DryRunReport.

    No files are written and no pipeline steps are executed. All package-level
    errors are caught and returned as errors inside the DryRunReport; this
    function never raises. Relative local path params are checked under
    ``base_dir`` when given, else under the working directory. ``spec_dirs``
    names extra spec library folders, as for :func:`execute`.
    """
    try:
        dag = _load_dag(
            recipe,
            input_values=inputs,
            check_versions=check_versions,
            base_dir=base_dir,
            spec_dirs=spec_dirs,
        )
    except (
        RecipeParseError,
        RecipeValidationError,
        SpecNotFoundError,
        ImplementationNotFoundError,
        AmbiguousImplementationError,
        DependencyVersionError,
        FileNotFoundError,
        TypeError,
        # A spec folder whose op is already registered, among others.
        ValueError,
    ) as exc:
        recipe_label = str(recipe) if isinstance(recipe, (str, Path)) else "Recipe"
        declared = {} if isinstance(recipe, (str, Path)) else recipe.inputs
        report = DryRunReport(
            is_valid=False,
            errors=[str(exc)],
            recipe_label=f"Recipe: {recipe_label}",
            required_inputs=[
                name for name, decl in declared.items() if explicitly_required(decl)
            ],
        )
        return report

    engine = DryRunEngine()
    return engine.run(dag, inputs=inputs, visualize=visualize, check_versions=check_versions)


def _warn_dependency_conflicts(resolved: Any) -> None:
    """Warn that an exported manifest omits packages that could not reconcile."""
    if not resolved.has_conflicts:
        return
    import warnings

    joined = "; ".join(resolved.conflict_messages)
    warnings.warn(
        f"Exported dependencies are incomplete: {joined} The manifest lists one "
        "build per package, so it does not describe a working environment.",
        stacklevel=3,
    )


def export_dependencies(
    recipe: str | Path | Recipe,
    *,
    format: str = "text",
    output: str | Path | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> Path | str:
    """Resolve and export all implementation dependencies for a recipe.

    Parameters
    ----------
    recipe:
        Recipe file path or pre-loaded Recipe object.
    format:
        One of "text", "requirements", "conda", or "pyproject".
    output:
        If provided, write the result to this file path and return the Path.
        Otherwise return the result as a string.
    spec_dirs:
        Extra spec library folders, as for :func:`execute`.
    """
    from aa_recipe_manager.resolver.dependencies import resolve_dependencies

    dag = _load_dag(recipe, check_versions=False, spec_dirs=spec_dirs)
    resolved = resolve_dependencies(dag)

    # Inspecting a recipe whose dependencies do not reconcile is exactly when
    # this command is useful, so report the conflicts rather than refusing. The
    # machine formats have nowhere to put them and would otherwise be trusted
    # as a complete answer, so those warn instead.
    if format == "requirements":
        _warn_dependency_conflicts(resolved)
        content = resolved.to_requirements_txt()
    elif format == "conda":
        _warn_dependency_conflicts(resolved)
        content = resolved.to_conda_env_yml()
    elif format == "pyproject":
        _warn_dependency_conflicts(resolved)
        content = resolved.to_pyproject_snippet()
    else:
        lines = [f"Dependencies for recipe '{dag.recipe.name}':"]
        if not resolved.packages:
            lines.append("  (none)")
        else:
            for dep in resolved.packages.values():
                spec = dep.merged_specifier or ""
                src = f"  [{dep.source}]" if dep.source != "pypi" else ""
                steps = ", ".join(dep.requiring_steps)
                lines.append(f"  {dep.name}{spec}{src}  (used by: {steps})")
        if resolved.has_conflicts:
            lines.append("")
            lines.append("CONFLICTS (no single environment satisfies this recipe):")
            lines.extend(f"  - {message}" for message in resolved.conflict_messages)
        content = "\n".join(lines)

    if output is not None:
        output = Path(output)
        output.write_text(content, encoding="utf-8")
        return output

    return content


def recipe_graph(
    recipe: str | Path | Recipe,
    *,
    title: str | None = None,
    ops_base: str = "ops/",
    hashes: dict[str, str] | None = None,
    allow_unknown_ops: bool = False,
    source: str | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> dict[str, Any]:
    """Build the flow diagram document for a recipe file or Recipe.

    Args:
        recipe: Recipe path or a loaded Recipe. Includes are flattened, and
            each include becomes an entry of the document's ``includes``.
        title: Title for the document. Defaults to the recipe's name.
        ops_base: URL prefix for op reference pages.
        hashes: Step hashes by step id, attached to the step nodes.
        allow_unknown_ops: Draw a step whose op is not registered without
            ports instead of raising, so the rest of the recipe can be shown.
        source: File name of the root recipe when ``recipe`` is a Recipe, so
            root steps and inputs are labelled with it (``document``,
            ``declared_in``) as they are for a path. Defaults to the recipe's
            name. Ignored for a path.
        spec_dirs: Extra spec library folders, as for :func:`execute`.

    Returns:
        The graph document (schema 2), JSON serializable.

    Raises:
        RecipeParseError: The file is not a valid recipe.
        SpecNotFoundError: An op is unknown and ``allow_unknown_ops`` is false.
        FileNotFoundError: A folder in ``spec_dirs`` does not exist.
    """
    from aa_recipe_manager.graph import build_recipe_graph
    from aa_recipe_manager.parser.yaml_reader import load_recipe
    from aa_recipe_manager.registry.loader import load_registry, recipe_ops

    if isinstance(recipe, (str, Path)):
        path = Path(recipe)
        loaded = load_recipe(path)
        slug, source = path.stem, path.name
    elif source is not None:
        loaded = recipe
        slug = Path(source).stem
    else:
        loaded = recipe
        slug = source = loaded.name
    return build_recipe_graph(
        loaded,
        load_registry(recipe_ops(loaded), spec_dirs),
        slug=slug,
        title=title or loaded.name,
        source=source,
        ops_base=ops_base,
        hashes=hashes,
        allow_unknown_ops=allow_unknown_ops,
    )


def op_catalog(*, resolve_sources: bool = False) -> dict[str, Any]:
    """Return the op registry as the document the site's ``ops.json`` holds.

    The specs' developer notes are left out; only the docs site shows them.

    Args:
        resolve_sources: Import each implementation's package to attach a
            source link, signature, and docstring. Slow, so off by default.

    Returns:
        The op payload: ``schema``, ``counts``, ``categories`` and ``ops``.
    """
    from aa_recipe_manager.docs.payload import build_payload

    return build_payload(resolve_sources=resolve_sources, include_notes=False)


def run_config(
    recipe_path: str | Path | None = None,
    explicit: str | Path | None = None,
    cwd: str | Path | None = None,
) -> RunConfig:
    """Discover the run configuration the CLI would use for a recipe.

    Args:
        recipe_path: Recipe whose ``<stem>.config.yaml`` is looked for.
        explicit: A config file named outright, as ``--config`` does.
        cwd: Folder searched for ``aa-recipe.config.yaml`` in place of the
            working directory, as if the CLI were run from it.

    Returns:
        The parsed RunConfig, empty when no file is found.

    Raises:
        FileNotFoundError: The explicit file, or the one ``AA_RECIPE_CONFIG``
            names, does not exist.
        ValueError: The config file is malformed.
    """
    from aa_recipe_manager.config import load_run_config

    return load_run_config(explicit, recipe_path=recipe_path, cwd=cwd)


def resolve_spec_dir(spec_dir: str | Path) -> Path:
    """Return the folder a ``spec_dirs`` entry names.

    Args:
        spec_dir: A folder path, or ``contrib:<name>`` for a spec set shipped
            with the package.

    Raises:
        FileNotFoundError: The folder does not exist.
    """
    from aa_recipe_manager.registry.loader import resolve_spec_dir as _resolve

    return _resolve(spec_dir)


def check_spec_libraries(recipe: Recipe, spec_dirs: Sequence[str | Path]) -> None:
    """Load the spec libraries for the ops a recipe uses, as a run would.

    Args:
        recipe: The recipe, flattened.
        spec_dirs: Extra spec library folders, as for :func:`execute`.

    Raises:
        FileNotFoundError: A folder does not exist.
        ValueError: Two library files define a needed op, a needed spec is
            invalid, or a library file is not valid YAML.
    """
    from aa_recipe_manager.registry.loader import load_registry, recipe_ops

    load_registry(recipe_ops(recipe), spec_dirs)


def export_schema() -> dict[str, Any]:
    """Return the JSON Schema for the Recipe model."""
    from aa_recipe_manager.model.types import Recipe

    return Recipe.model_json_schema()


def export_op_docs(
    output: str | Path | None = None,
    *,
    resolve_sources: bool = True,
    registry_files: Sequence[str | Path] = (),
) -> OpDocsResult:
    """Generate the single-file HTML reference for the op registry.

    Args:
        output: Path to write the page to. When None the HTML is only
            returned.
        resolve_sources: Import each implementation's package to attach a
            source link, signature, and docstring. Importing the scientific
            packages is slow, so pass False for a fast, import-free page.
        registry_files: Extra spec YAML files to document alongside the
            built-in registry.

    Returns:
        An OpDocsResult carrying the HTML, the written path, and a summary of
        how many ops and source links the page ended up with.
    """
    from aa_recipe_manager.docs.html import render_html
    from aa_recipe_manager.docs.payload import (
        build_payload,
        stale_link_ops,
        unresolved_ops,
    )
    from aa_recipe_manager.registry.loader import (
        load_builtin_registry,
        load_registry_file,
    )

    registry = load_builtin_registry()
    for path in registry_files:
        load_registry_file(path, registry)

    payload = build_payload(registry, resolve_sources=resolve_sources)
    html = render_html(payload)

    written: Path | None = None
    if output is not None:
        written = Path(output)
        written.write_text(html, encoding="utf-8")

    return OpDocsResult(
        html=html,
        output=written,
        counts=payload["counts"],
        unresolved=unresolved_ops(payload),
        stale_links=stale_link_ops(payload),
    )


def export_site_data(
    manifest: str | Path = "docs/site_recipes.yaml",
    out_dir: str | Path = "docs/data",
    *,
    resolve_sources: bool = True,
) -> SiteDataResult:
    """Write the documentation site's data files.

    Args:
        manifest: The site's recipe manifest.
        out_dir: Folder to write the op payload, recipe graphs and tab
            partials into.
        resolve_sources: Import each implementation's package to link its
            source on GitHub.

    Returns:
        A SiteDataResult listing what was written and any unresolved links.
    """
    from aa_recipe_manager.docs.site_data import build_site_data

    return build_site_data(manifest, out_dir, resolve_sources=resolve_sources)


def check_site_data(
    manifest: str | Path = "docs/site_recipes.yaml",
    out_dir: str | Path = "docs/data",
) -> list[str]:
    """List differences between committed site data and a fresh build."""
    from aa_recipe_manager.docs.site_data import check_site_data as _check

    return _check(manifest, out_dir)


def create_env(
    recipe: str | Path | Recipe,
    env_path: str | Path,
    *,
    python: str | Path | None = None,
    inputs: dict[str, Any] | None = None,
    local_overrides: dict[str, str] | None = None,
) -> EnvCreateResult:
    """Create a virtual environment with dependencies declared by a recipe.

    Parameters
    ----------
    recipe:
        Recipe file path or pre-loaded Recipe object.
    env_path:
        Filesystem path for the new virtual environment.
    python:
        Python executable used to create the environment. Defaults to the
        currently running interpreter.
    inputs:
        Optional pipeline-level input values used to resolve path references
        during DAG construction.
    local_overrides:
        Map of package name to local filesystem path. Named packages are
        installed as editable installs from the given path instead of PyPI.
        Applies to both PyPI-sourced and local-sourced dependencies.
    """
    import subprocess

    from aa_recipe_manager.resolver.dependencies import resolve_dependencies

    dag = _load_dag(recipe, input_values=inputs, check_versions=False)
    resolved = resolve_dependencies(dag)
    if resolved.has_conflicts:
        raise DependencyConflictError(resolved.conflict_messages)

    env_path = Path(env_path)
    local_overrides = local_overrides or {}
    result = EnvCreateResult(env_path=env_path)

    python_exe = str(python) if python is not None else sys.executable
    subprocess.run(
        [python_exe, "-m", "venv", str(env_path)],
        check=True,
    )

    if sys.platform == "win32":
        python_in_env = env_path / "Scripts" / "python.exe"
    else:
        python_in_env = env_path / "bin" / "python"

    regular_pkgs: list[str] = []
    local_pkgs: list[str] = []

    for dep in resolved.packages.values():
        if dep.name in local_overrides:
            local_pkgs.append(local_overrides[dep.name])
        elif dep.source == "local":
            if dep.url:
                local_pkgs.append(dep.url)
            else:
                result.skipped_local.append(dep.name)
        elif dep.source == "git":
            url = dep.url or dep.name
            regular_pkgs.append(f"git+{url}")
        else:
            spec = dep.merged_specifier or ""
            regular_pkgs.append(f"{dep.name}{spec}" if spec else dep.name)

    # Generated notebooks/scripts import aa_recipe_manager itself (for
    # PipelineTracker, ProvenanceRecorder, etc.), and notebooks need
    # ipykernel/ipywidgets to run interactively. env create otherwise only
    # installs the per-step dependencies declared by the recipe, so add these
    # runtime essentials here.
    self_spec = _self_install_spec(local_overrides)
    if self_spec is not None:
        kind, value = self_spec
        if kind == "editable":
            local_pkgs.append(value)
        else:
            regular_pkgs.append(value)
    regular_pkgs.extend(["ipykernel", "ipywidgets"])

    # Install all local (editable) packages in one pip call so pip can resolve
    # their interdependencies (e.g. aa-si-ml depends on aa-si-visualization).
    if local_pkgs:
        editable_args: list[str] = []
        for pkg_path in local_pkgs:
            editable_args += ["-e", pkg_path]
        subprocess.run(
            [str(python_in_env), "-m", "pip", "install"] + editable_args,
            check=True,
        )
        result.installed.extend(f"-e {p}" for p in local_pkgs)

    if regular_pkgs:
        subprocess.run(
            [str(python_in_env), "-m", "pip", "install"] + regular_pkgs,
            check=True,
        )
        result.installed.extend(regular_pkgs)

    return result


def _self_install_spec(
    local_overrides: dict[str, str],
) -> tuple[str, str] | None:
    """Return how to install aa-recipe-manager into the new venv.

    Returns ``("editable", path)`` to install from a local source tree, or
    ``("pypi", "aa-recipe-manager==<version>")`` to install from PyPI. Returns
    ``None`` if the user already supplied an override for this package.
    """
    if "aa-recipe-manager" in local_overrides:
        # Caller is handling the install themselves via --local-pkg.
        return None

    import aa_recipe_manager as _self_pkg

    pkg_dir = Path(_self_pkg.__file__).resolve().parent
    # Walk up looking for a pyproject.toml that belongs to aa-recipe-manager.
    for candidate in (pkg_dir.parent, pkg_dir.parent.parent):
        pyproject = candidate / "pyproject.toml"
        if pyproject.is_file():
            try:
                text = pyproject.read_text(encoding="utf-8")
            except OSError:
                continue
            if 'name = "aa-recipe-manager"' in text:
                return ("editable", str(candidate))

    # Fall back to a versioned PyPI install.
    try:
        from importlib.metadata import version as _pkg_version

        return ("pypi", f"aa-recipe-manager=={_pkg_version('aa-recipe-manager')}")
    except Exception:
        return ("pypi", "aa-recipe-manager")


def create_env_from_provenance(
    provenance_path: str | Path,
    env_path: str | Path,
    *,
    python: str | Path | None = None,
    local_overrides: dict[str, str] | None = None,
) -> EnvCreateResult:
    """Create a virtual environment from a saved provenance YAML file.

    Reads the ``resolved_dependencies`` section of a provenance file produced
    by a previous recipe run and installs each package at its recorded (pinned)
    version. This reproduces the exact library environment of that run without
    requiring the original recipe file.

    Parameters
    ----------
    provenance_path:
        Path to a ``provenance.yaml`` file previously written by
        ``aa-recipe-manager run`` or a generated notebook.
    env_path:
        Filesystem path for the new virtual environment.
    python:
        Python executable used to create the environment. Defaults to the
        currently running interpreter. A warning is emitted when the
        interpreter's version does not match ``python_version_number`` recorded
        in the provenance file.
    local_overrides:
        Map of package name to local filesystem path. Named packages are
        installed as editable installs from the given path instead of PyPI.
    """
    import subprocess
    import warnings

    provenance_path = Path(provenance_path)
    env_path = Path(env_path)
    local_overrides = local_overrides or {}

    # Parse the provenance YAML.
    try:
        from ruamel.yaml import YAML as _YAML

        _yaml = _YAML()
        raw: dict[str, Any] = _yaml.load(provenance_path)
    except Exception as exc:
        raise ValueError(
            f"Could not parse provenance file {provenance_path}: {exc}"
        ) from exc

    recorded_version: str | None = raw.get("python_version_number")
    resolved_deps: dict[str, str] = raw.get("resolved_dependencies") or {}

    # Warn if the Python version doesn't match.
    if recorded_version is not None:
        import platform as _platform

        current_version = _platform.python_version()
        if python is None and current_version != recorded_version:
            warnings.warn(
                f"Current Python {current_version} does not match the recorded "
                f"version {recorded_version}. Pass python= to specify the "
                "correct interpreter.",
                UserWarning,
                stacklevel=2,
            )

    result = EnvCreateResult(env_path=env_path)
    python_exe = str(python) if python is not None else sys.executable
    subprocess.run(
        [python_exe, "-m", "venv", str(env_path)],
        check=True,
    )

    if sys.platform == "win32":
        python_in_env = env_path / "Scripts" / "python.exe"
    else:
        python_in_env = env_path / "bin" / "python"

    regular_pkgs: list[str] = []
    local_pkgs: list[str] = []

    for pkg_name, pkg_info in resolved_deps.items():
        if pkg_name in local_overrides:
            local_pkgs.append(local_overrides[pkg_name])
            continue

        # Support both the new rich format {installed_version, source, url}
        # and the old flat string format for backward compatibility.
        if isinstance(pkg_info, dict):
            source = pkg_info.get("source", "pypi")
            url = pkg_info.get("url")
            installed_version = pkg_info.get("installed_version", "")
        else:
            # Legacy flat string: just a version string.
            source = "pypi"
            url = None
            installed_version = str(pkg_info) if pkg_info else ""

        if source == "git":
            install_url = url or pkg_name
            regular_pkgs.append(f"git+{install_url}")
        elif source == "local":
            # Local packages without an override path are skipped; the user
            # must supply --local-pkg.
            result.skipped_local.append(pkg_name)
            warnings.warn(
                f"Package {pkg_name!r} is a local dependency and cannot be "
                "installed from PyPI or a git URL. Re-run with "
                f"--local-pkg {pkg_name}=/path/to/{pkg_name}.",
                UserWarning,
                stacklevel=2,
            )
        else:
            spec = (
                f"{pkg_name}=={installed_version}"
                if installed_version and installed_version != "unknown"
                else pkg_name
            )
            regular_pkgs.append(spec)

    # Also install aa-recipe-manager itself and notebook runtime essentials.
    self_spec = _self_install_spec(local_overrides)
    if self_spec is not None:
        kind, value = self_spec
        if kind == "editable":
            local_pkgs.append(value)
        else:
            regular_pkgs.append(value)
    regular_pkgs.extend(["ipykernel", "ipywidgets"])

    if local_pkgs:
        editable_args: list[str] = []
        for pkg_path in local_pkgs:
            editable_args += ["-e", pkg_path]
        subprocess.run(
            [str(python_in_env), "-m", "pip", "install"] + editable_args,
            check=True,
        )
        result.installed.extend(f"-e {p}" for p in local_pkgs)

    # Install PyPI packages individually so that a package not found on PyPI
    # (e.g. a local/private package without a --local-pkg override) does not
    # abort the entire install and leave PyPI packages like echopype uninstalled.
    for spec in regular_pkgs:
        pkg_result = subprocess.run(
            [str(python_in_env), "-m", "pip", "install", spec],
            capture_output=True,
        )
        if pkg_result.returncode == 0:
            result.installed.append(spec)
        else:
            # Strip the version pin and treat as a local package that needs a
            # --local-pkg override. This is the typical case for packages like
            # aa-si-utils that are not published to PyPI.
            pkg_name = spec.split("==")[0]
            result.skipped_local.append(pkg_name)
            warnings.warn(
                f"Could not install {spec!r} from PyPI \u2014 it may be a local "
                "package. Re-run with --local-pkg "
                f"{pkg_name}=/path/to/{pkg_name} to install it.",
                UserWarning,
                stacklevel=2,
            )

    return result


def execute(
    recipe: str | Path | Recipe,
    *,
    inputs: dict[str, Any] | None = None,
    executor: str = "sequential",
    user_cache_dir: str | Path | None = None,
    implementation_override: str | None = None,
    force: bool = False,
    no_checkpoints: bool = False,
    skip_sinks: bool = False,
    regenerate: str = "auto",
    outputs_dir: str | Path | None = None,
    temp_dir: str | Path | None = None,
    log_destination: str = "file",
    checkpoint_mode: CheckpointMode | str | None = None,
    checkpoint_steps: list[str] | None = None,
    checkpoint_format: str | None = None,
    storage_options: dict[str, Any] | None = None,
    survey_cache_dir: str | Path | None = None,
    cache_write_tier: str = "user",
    save_provenance: str | Path | None = None,
    progress: Any = None,
    executor_options: dict[str, Any] | None = None,
    keep_temp: bool = False,
    targets: Sequence[str] | None = None,
    only: bool = False,
    force_steps: Sequence[str] = (),
    pin_targets: bool = True,
    events: EventSink | None = None,
    cancel: CancelToken | None = None,
    spec_dirs: Sequence[str | Path] = (),
    use_span_index: bool = True,
) -> Any:
    """Execute a recipe's pipeline directly in the current process.

    Parameters
    ----------
    recipe:
        Recipe file path or pre-loaded Recipe object.
    inputs:
        Pipeline-level input values, used both for DAG resolution and as
        runtime values for ``${inputs.x}`` references.
    executor:
        Executor backend name: ``"sequential"`` (default, in-process),
        ``"dask"`` (distributed; requires the ``dask`` extra), or ``"prefect"``
        (requires the ``prefect`` extra). When left ``"sequential"`` the
        recipe's ``execution.executor`` field is used if set.
    executor_options:
        Backend constructor options, e.g. ``{"scheduler": "processes",
        "n_workers": 4}`` for Dask. Ignored by the sequential backend.
    user_cache_dir:
        Directory used for step-output checkpoints. When ``None`` no checkpoint
        files are written; explicit checkpoint options require a non-None
        ``user_cache_dir``.
    implementation_override:
        Force a single implementation key for every step.
    force:
        Re-run every step even if a valid checkpoint exists.
    no_checkpoints:
        Skip both checkpoint reads and writes for this run.
    skip_sinks:
        Skip steps marked ``sink: true`` in their spec.
    regenerate:
        Artifact-regeneration mode. ``"auto"`` (default) honors each step's
        ``regenerate`` attribute (``if-missing`` / ``always`` / ``never``);
        ``"off"`` ignores those attributes and regenerates nothing; ``"sinks"``
        forces every sink step to re-run (cheap — upstream loads from cache);
        ``"all"`` forces every artifact-emitting step, including data steps
        (which recompute, since the artifact is a side effect of running). Use
        this when a cache was reused without its on-disk artifacts so the
        plots/logs are regenerated locally.
    outputs_dir:
        Directory for user-facing outputs (images under ``outputs_dir/images``
        and logs under ``outputs_dir/logs/standard_out.txt``). When ``None``
        it defaults to a sibling of ``user_cache_dir`` named ``outputs`` (e.g.
        ``recipe_cache`` -> ``outputs``). May be a local path or an fsspec URL
        (``gs://...``).
    temp_dir:
        Run-scoped scratch directory (``exe_temp``) for per-step intermediate
        stores. When ``None`` it follows the cache: a sibling of ``user_cache_dir``
        named ``exe_temp`` under the same scheme. May be a local path or an
        fsspec URL; remote scratch requires zarr intermediates (NetCDF cannot
        be written to object storage).
    log_destination:
        Where per-step stdout/stderr is sent. ``"file"`` (default) writes only
        to ``standard_out.txt``; ``"console"`` returns the captured text for
        display without writing a file; ``"both"`` writes the file and returns
        the text. The captured text is available on ``result.console_log``.
    checkpoint_mode:
        Override the recipe's ``execution.checkpoint_mode``. One of
        ``"explicit"`` (default; only steps marked ``checkpoint: always``),
        ``"eager"`` (save every step), ``"terminal"`` (only leaf steps), or
        ``"none"``. Cannot be combined with ``no_checkpoints``.
    checkpoint_steps:
        Ad-hoc list of step ids to checkpoint regardless of mode. Useful
        for pinning resume points without editing the recipe.
    checkpoint_format:
        Serialization format for checkpoint files. One of ``"zarr"`` (default),
        ``"netcdf"``, or ``"pickle"``. Overrides the recipe's
        ``execution.checkpoint_format`` setting when provided. ``"netcdf"`` is
        rejected for a remote (``gs://``) ``user_cache_dir``.
    storage_options:
        fsspec storage options applied to every remote (URL) storage location
        (cache, exe_temp, outputs) and to remote *data input* paths: ops read
        the dict from the execution context to access ``gs://`` input folders
        and files, and remote-input cache fingerprinting authenticates with it.
        For Google Cloud Storage these are usually left ``None`` so gcsfs picks
        up Application Default Credentials.
    survey_cache_dir:
        Root of the shared (curated) survey cache tier. When set, cache reads
        probe ``[user, survey]`` in order (the user tier is ``user_cache_dir``);
        writes still go only to the user tier unless ``cache_write_tier`` says
        otherwise. Requires ``user_cache_dir``.
    cache_write_tier:
        ``"user"`` (default) or ``"survey"``. ``"survey"`` marks this a
        *curated* run: it reads and writes only the survey tier (side-effect
        markers still go to the user tier) and rejects pickle-format
        artifacts. Access control is enforced by bucket IAM, not this client.
    save_provenance:
        If provided, write the captured provenance as YAML at this path. When
        ``user_cache_dir`` is set and this is None, a default sidecar named
        ``provenance.yaml`` is written under ``user_cache_dir/other``.
    targets:
        Step ids to run to. Only the targets and their ancestors are planned;
        every other step is ``untargeted`` (neither run, loaded nor pruned).
        A cached target loads rather than recomputes; use ``force_steps`` to
        recompute it.
    only:
        Run the targets alone, loading their parents from the cache. Raises
        :class:`UpstreamNotCachedError` naming the parents that are not
        cached. Mapped parents are checked per instance as the run reaches
        them. Requires ``targets``.
    force_steps:
        Step ids that recompute even when cached. Their descendants that the
        run needs recompute too, since a cached descendant holds a result
        computed from the old value. No hash changes.
    pin_targets:
        Checkpoint the targets in the write tier whatever the checkpoint mode,
        so the next run can start from them. Targets with ``checkpoint:
        never`` and runs without checkpoints save nothing and log a warning.
        Pinning never changes a hash.
    events:
        An :class:`~aa_recipe_manager.events.EventSink` that receives the
        run's events (``run_started``, ``plan``, step events, captured
        ``log`` text and ``run_finished``), in ``seq`` order. See
        :mod:`aa_recipe_manager.events`. ``progress`` keeps working
        alongside it.
    cancel:
        A :class:`~aa_recipe_manager.events.CancelToken`. Once set, the run
        starts nothing new: it is checked between units and between the
        instances of a mapped step, and the tasks already running are allowed
        to finish. Checkpoints written before the stop stay valid. The run
        then returns normally with ``status == "cancelled"`` on the result
        and in the manifest, holding the outputs that finished; the CLI exits
        with code 2.
    spec_dirs:
        Extra spec library folders, searched for ops the recipe uses that are
        not built in, before the contrib sets shipped under
        ``registry/contrib``. Only the specs the recipe needs are loaded, and
        a library never replaces a built in op, so built in step hashes are
        unchanged.
    use_span_index:
        Use the span index, the recorded first and last time of each saved
        per-item Dataset, to skip a mapped step that declares a span precheck,
        such as a ``select_ping_time_range`` window, without reading its input
        when the window misses that item. Every save is recorded in the index
        either way, so False only stops the skipping. No hash changes either
        way.

    Returns the :class:`ExecutionResult`.
    """
    from aa_recipe_manager.executor import resolve_executor

    if only and not targets:
        raise ValueError("only=True needs at least one target")
    if no_checkpoints and (checkpoint_mode or checkpoint_steps):
        raise ValueError(
            "no_checkpoints=True cannot be combined with checkpoint_mode or "
            "checkpoint_steps; pick one."
        )
    if no_checkpoints and (survey_cache_dir or cache_write_tier != "user"):
        raise ValueError(
            "no_checkpoints=True cannot be combined with survey_cache_dir or "
            "cache_write_tier; the tiered cache requires checkpointing."
        )
    if user_cache_dir is None and not no_checkpoints and (
        checkpoint_steps
        or (checkpoint_mode is not None and checkpoint_mode != "none")
    ):
        raise ValueError(
            "checkpoint_mode / checkpoint_steps require user_cache_dir; pass an "
            "user_cache_dir or set no_checkpoints=True."
        )

    dag = _load_dag(
        recipe,
        input_values=inputs,
        implementation_override=implementation_override,
        check_versions=False,
        spec_dirs=spec_dirs,
    )

    # Recipe-declared executor is the lowest-priority default; the explicit
    # ``executor`` argument (from CLI / API) wins when it is non-default.
    effective_executor = executor
    if executor == "sequential" and dag.recipe.execution is not None:
        effective_executor = dag.recipe.execution.executor or "sequential"
    impl = resolve_executor(effective_executor, **(executor_options or {}))

    result = impl.execute(
        dag,
        inputs=inputs,
        user_cache_dir=user_cache_dir,
        force=force,
        no_checkpoints=no_checkpoints,
        skip_sinks=skip_sinks,
        regenerate=regenerate,
        outputs_dir=outputs_dir,
        temp_dir=temp_dir,
        log_destination=log_destination,
        checkpoint_mode=checkpoint_mode,
        checkpoint_steps=checkpoint_steps,
        checkpoint_format=checkpoint_format,
        storage_options=storage_options,
        survey_cache_dir=survey_cache_dir,
        cache_write_tier=cache_write_tier,
        progress=progress,
        keep_temp=keep_temp,
        targets=list(targets or ()),
        only=only,
        force_steps=list(force_steps),
        pin_targets=pin_targets,
        events=events,
        recipe_path=recipe if isinstance(recipe, (str, Path)) else None,
        cancel=cancel,
        use_span_index=use_span_index,
    )

    sidecar_loc: StorageLocation | None = None
    if save_provenance is not None:
        sidecar_loc = StorageLocation.parse(save_provenance, storage_options)
    elif result.outputs_dir is not None:
        sidecar_loc = (
            StorageLocation.parse(result.outputs_dir, storage_options)
            / PROVENANCE_DIR
            / "provenance.yaml"
        )
    if sidecar_loc is not None and result.provenance is not None:
        sidecar_loc.parent.mkdir()
        _write_provenance_sidecar(result.provenance, sidecar_loc)

    return result


def execute_batch(
    recipe: str | Path | Recipe,
    input_sets: list[Any],
    *,
    executor: str = "sequential",
    executor_options: dict[str, Any] | None = None,
    user_cache_dir: str | Path | None = None,
    outputs_dir: str | Path | None = None,
    implementation_override: str | None = None,
    storage_options: dict[str, Any] | None = None,
    progress: Any = None,
    **execute_kwargs: Any,
) -> Any:
    """Run a recipe once per input set (UC-6), sharing one checkpoint cache.

    ``input_sets`` is a list of :class:`~aa_recipe_manager.executor.batch.
    InputSet` (build them with ``input_sets_from_folder`` / ``_from_csv`` /
    ``_from_lists``). The DAG is resolved once; each set runs against the shared
    ``user_cache_dir`` cache with its own ``outputs_dir/<label>/`` tree, so work
    common to several sets is computed once. Returns a ``BatchResult``.
    """
    from aa_recipe_manager.executor import BatchExecutor, resolve_executor

    def _dag_factory(set_inputs: dict[str, Any]):
        # Rebuild per set: ``${inputs.x}`` params are baked into each step's
        # cache fingerprint at build time, so each set must build its own DAG
        # for its input-dependent steps to address distinct cache entries.
        return _load_dag(
            recipe,
            input_values=set_inputs or None,
            implementation_override=implementation_override,
            check_versions=False,
        )

    impl = resolve_executor(executor, **(executor_options or {}))
    return BatchExecutor(impl).execute_batch(
        _dag_factory,
        input_sets,
        user_cache_dir=user_cache_dir,
        outputs_dir=outputs_dir,
        storage_options=storage_options,
        progress=progress,
        **execute_kwargs,
    )


def _write_provenance_sidecar(provenance: Any, loc: StorageLocation) -> None:
    """Serialize a Provenance object to YAML at a local or remote location."""
    from aa_recipe_manager.provenance.recorder import to_yaml

    loc.write_text(to_yaml(provenance))


def clean(
    recipe: str | Path | Recipe,
    user_cache_dir: str | Path,
    *,
    inputs: dict[str, Any] | None = None,
    mode: str = "intermediate",
    dry_run: bool = False,
    storage_options: dict[str, Any] | None = None,
) -> list[StorageLocation]:
    """Remove checkpoint files for a recipe under ``user_cache_dir``.

    ``user_cache_dir`` may be a local path or an fsspec URL (``gs://...``). Modes are
    ``"intermediate"`` (default), ``"all"``, and ``"stale"``. When ``dry_run`` is
    true the locations that would be deleted are returned without being removed.
    ``storage_options`` authenticates remote cache access and remote-input
    fingerprinting, mirroring :func:`execute`. ``"stale"`` keeps an entry
    saved under the earlier pipeline input hash rule, which still serves its
    step.
    """
    from aa_recipe_manager.executor import (
        CheckpointManager,
        compute_step_fingerprints,
    )

    if mode not in {"intermediate", "all", "stale"}:
        raise ValueError(
            f"clean mode must be 'intermediate', 'all', or 'stale'; got {mode!r}"
        )
    dag = _load_dag(recipe, input_values=inputs, check_versions=False)
    fingerprints = compute_step_fingerprints(
        dag, inputs or {}, storage_options=storage_options
    )
    manager = CheckpointManager(
        user_cache_dir, fingerprints.hashes, storage_options=storage_options
    )
    return manager.clean(
        dag,
        mode=mode,  # type: ignore[arg-type]
        dry_run=dry_run,
        legacy_hashes=fingerprints.legacy_hashes,
    )


def explain_cache(
    recipe: str | Path | Recipe,
    *,
    inputs: dict[str, Any] | None = None,
    user_cache_dir: str | Path,
    survey_cache_dir: str | Path | None = None,
    storage_options: dict[str, Any] | None = None,
) -> Any:
    """Explain, per step, why the recipe would hit or miss the cache tiers.

    Recomputes the recipe's current step fingerprints, probes the user (and
    optional survey) cache roots for each hash, and — for misses — locates the
    nearest stored entry with the same step id and reports exactly which
    fingerprint field(s) diverged (a param value, an input checksum, the
    cache epoch, an upstream change, ...).

    Returns a :class:`aa_recipe_manager.explain.CacheExplanation` with a
    ``format_text()`` human rendering and a ``to_dict()`` JSON form.
    """
    from aa_recipe_manager.explain import explain_cache as _explain

    dag = _load_dag(recipe, input_values=inputs, check_versions=False)
    return _explain(
        dag,
        inputs=inputs,
        user_cache_dir=user_cache_dir,
        survey_cache_dir=survey_cache_dir,
        storage_options=storage_options,
    )


def plan_preview(
    recipe: str | Path | Recipe,
    *,
    inputs: dict[str, Any] | None = None,
    targets: Sequence[str] | None = None,
    only: bool = False,
    force_steps: Sequence[str] = (),
    force: bool = False,
    regenerate: str = "auto",
    user_cache_dir: str | Path | None = None,
    survey_cache_dir: str | Path | None = None,
    outputs_dir: str | Path | None = None,
    checkpoint_mode: CheckpointMode | str | None = None,
    checkpoint_steps: Sequence[str] | None = None,
    pin_targets: bool = True,
    storage_options: dict[str, Any] | None = None,
    fingerprint_cache: dict[tuple[str, str], Any] | None = None,
    instance_probe_limit: int = 32,
    base_dir: str | Path | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> PlanPreview:
    """Predict, per step, what :func:`execute` with these arguments would do.

    Computes the step hashes, asks each cache tier which steps it holds, and
    plans the run as :func:`execute` would, for the user write tier. What is
    read: the checkpoint sidecars (``meta.json``) of every step, one listing
    of a fanned out step's cache directory per tier when it has more than
    ``instance_probe_limit`` instances, and the cached ``map_over`` source of
    a fanned out step when that source is a JSON list. Nothing is written.
    Remote tiers are probed from 8 threads at once.

    Args:
        recipe: Recipe file path or pre-loaded Recipe object.
        inputs: Pipeline input values.
        targets: Steps to run to (see :func:`execute`).
        only: Run the targets alone. Raises :class:`UpstreamNotCachedError`
            when a step other than a target would compute, including any
            instance of a mapped or swept step (see
            :func:`aa_recipe_manager.preview.plan_preview`).
        force_steps: Steps that recompute even when cached.
        force: Recompute every step.
        regenerate: Artifact regeneration mode.
        user_cache_dir: The user cache tier root. Without it every step is
            predicted to compute.
        survey_cache_dir: The survey cache tier root.
        outputs_dir: The outputs directory, for artifact presence checks.
        checkpoint_mode: Checkpoint mode override.
        checkpoint_steps: Extra steps to checkpoint.
        pin_targets: Checkpoint the targets, as a run does by default.
        storage_options: fsspec options for remote tiers and inputs.
        fingerprint_cache: A dict kept between calls that holds file and
            folder fingerprints, so remote folders are listed once.
        instance_probe_limit: Above this many instances a fanned out step is
            counted from a directory listing instead of probed per instance.
        base_dir: Directory that relative local paths in the recipe are
            checked and fingerprinted under (default: the working directory),
            as for a run started there. The hashes do not depend on which.
        spec_dirs: Extra spec library folders, as for
            :func:`execute`.

    Returns:
        A :class:`PlanPreview` with one :class:`StepPreview` per step, in
        topological order.
    """
    from aa_recipe_manager.preview import plan_preview as _plan_preview

    if only and not targets:
        raise ValueError("only=True needs at least one target")
    dag = _load_dag(
        recipe,
        input_values=inputs,
        check_versions=False,
        base_dir=base_dir,
        spec_dirs=spec_dirs,
    )
    return _plan_preview(
        dag,
        inputs=inputs,
        targets=targets,
        only=only,
        force_steps=force_steps,
        force=force,
        regenerate=regenerate,
        user_cache_dir=user_cache_dir,
        survey_cache_dir=survey_cache_dir,
        outputs_dir=outputs_dir,
        checkpoint_mode=checkpoint_mode,
        checkpoint_steps=checkpoint_steps,
        pin_targets=pin_targets,
        storage_options=storage_options,
        fingerprint_cache=fingerprint_cache,
        instance_probe_limit=instance_probe_limit,
        base_dir=base_dir,
    )


@dataclass
class StepHash:
    """A step's cache identity under a recipe's current parameters.

    ``step_hash`` addresses the step's cache entry. A fanned out step (mapped
    or swept) has no entry of its own: each instance is stored under a hash
    derived from this one, and its sidecar records this step's ``payload`` as
    ``fingerprint_payload``, which is how its instances are found.
    """

    step_id: str
    step_hash: str
    fanned_out: bool
    payload: dict[str, Any]
    #: The step's hash under the earlier pipeline input rule, when it differs.
    #: An entry saved before the rule changed sits there and is still read.
    legacy_hash: str | None = None


def step_hashes(
    recipe: str | Path | Recipe,
    *,
    inputs: dict[str, Any] | None = None,
    storage_options: dict[str, Any] | None = None,
    fingerprint_cache: dict[tuple[str, str], Any] | None = None,
    base_dir: str | Path | None = None,
    spec_dirs: Sequence[str | Path] = (),
) -> dict[str, StepHash]:
    """Compute every step's cache identity without running anything.

    The same fingerprints a run computes, so a step's ``step_hash`` names the
    checkpoint a run with these parameters writes or reuses. Inputs that are
    files are fingerprinted, which reads them (or their remote metadata).
    ``fingerprint_cache`` is a dict the caller keeps between calls; it holds
    those file and folder fingerprints by path so they are read once.
    Relative local paths are checked and read under ``base_dir`` (default: the
    working directory), as for a run started there; the hashes do not depend
    on which. ``spec_dirs`` names extra spec library folders, as for :func:`execute`.

    Returns a mapping of step id to :class:`StepHash`, in topological order.
    """
    from aa_recipe_manager.executor.checkpoint import compute_step_fingerprints

    dag = _load_dag(
        recipe,
        input_values=inputs,
        check_versions=False,
        base_dir=base_dir,
        spec_dirs=spec_dirs,
    )
    fingerprints = compute_step_fingerprints(
        dag,
        inputs or {},
        storage_options=storage_options,
        path_fingerprint_cache=fingerprint_cache,
        base_dir=base_dir,
    )
    found: dict[str, StepHash] = {}
    for step_id in dag.topological_order:
        node = dag.nodes[step_id]
        found[step_id] = StepHash(
            step_id=step_id,
            step_hash=fingerprints.hashes[step_id],
            fanned_out=node.is_mapped or node.is_swept,
            payload=fingerprints.payloads[step_id],
            legacy_hash=fingerprints.legacy_hashes.get(step_id),
        )
    return found


def step_artifacts(
    recipe: str | Path | Recipe,
    step_id: str,
    *,
    inputs: dict[str, Any] | None = None,
    user_cache_dir: str | Path | None = None,
    survey_cache_dir: str | Path | None = None,
    storage_options: dict[str, Any] | None = None,
    fingerprint_cache: dict[tuple[str, str], Any] | None = None,
    base_dir: str | Path | None = None,
    instance_probe_limit: int = 32,
    spec_dirs: Sequence[str | Path] = (),
) -> StepArtifacts:
    """Where a step's checkpointed outputs are, per tier, without running anything.

    The entry the recipe's current parameters hash to, in the first tier that
    holds it; for a mapped or swept step one record per instance whose
    sidecar a tier holds, in fan out order. Only sidecars are read (and the
    cached ``map_over`` source of a fanned out step); nothing is written.

    Args:
        recipe: Recipe file path or pre-loaded Recipe object.
        step_id: The step to look up.
        inputs: Pipeline input values.
        user_cache_dir: The user cache tier root. Without it nothing is held,
            as for :func:`plan_preview`; the CLI defaults it as a run does.
        survey_cache_dir: The survey cache tier root.
        storage_options: fsspec options for remote tiers and inputs.
        fingerprint_cache: A dict kept between calls that holds file and
            folder fingerprints, so remote folders are listed once.
        base_dir: Directory that relative local paths in the recipe are
            checked and fingerprinted under (default: the working directory).
        instance_probe_limit: Above this many instances, which are held is
            read from one listing per tier instead of a probe per instance.
        spec_dirs: Extra spec library folders, as for :func:`execute`.

    Returns:
        A :class:`StepArtifacts` with one :class:`ArtifactInfo` per output of
        each entry found.

    Raises:
        UnknownStepError: ``step_id`` is not a step of the recipe.
    """
    from aa_recipe_manager.artifacts import step_artifacts as _step_artifacts

    dag = _load_dag(
        recipe,
        input_values=inputs,
        check_versions=False,
        base_dir=base_dir,
        spec_dirs=spec_dirs,
    )
    return _step_artifacts(
        dag,
        step_id,
        inputs=inputs,
        user_cache_dir=user_cache_dir,
        survey_cache_dir=survey_cache_dir,
        storage_options=storage_options,
        fingerprint_cache=fingerprint_cache,
        base_dir=base_dir,
        instance_probe_limit=instance_probe_limit,
    )


def artifact_json(
    recipe: str | Path | Recipe,
    step_id: str,
    output: str,
    *,
    inputs: dict[str, Any] | None = None,
    user_cache_dir: str | Path | None = None,
    survey_cache_dir: str | Path | None = None,
    storage_options: dict[str, Any] | None = None,
    fingerprint_cache: dict[tuple[str, str], Any] | None = None,
    base_dir: str | Path | None = None,
    max_bytes: int = 1 << 20,
    spec_dirs: Sequence[str | Path] = (),
) -> ArtifactJson:
    """Read back one json output of a plain step at its current hash.

    The output is looked up as :func:`step_artifacts` finds it, in the first
    tier that holds the step, and parsed. At most ``max_bytes + 1`` bytes are
    read, local or remote.

    Args:
        recipe: Recipe file path or pre-loaded Recipe object.
        step_id: The step.
        output: The output to read.
        inputs: Pipeline input values.
        user_cache_dir: The user cache tier root. Without it nothing is held.
        survey_cache_dir: The survey cache tier root.
        storage_options: fsspec options for remote tiers and inputs.
        fingerprint_cache: A dict kept between calls that holds file and
            folder fingerprints, so remote folders are listed once.
        base_dir: Directory that relative local paths in the recipe are
            checked and fingerprinted under (default: the working directory).
        max_bytes: Largest artifact read.
        spec_dirs: Extra spec library folders, as for :func:`execute`.

    Returns:
        An :class:`ArtifactJson` with the parsed value in ``data``.

    Raises:
        UnknownStepError: ``step_id`` is not a step of the recipe.
        ArtifactNotFound: The step has no such output, or none is saved.
        ArtifactTooLarge: The artifact is larger than ``max_bytes``.
        ValueError: The step is mapped or swept, or the output is not json.
    """
    from aa_recipe_manager.artifacts import artifact_json as _artifact_json

    dag = _load_dag(
        recipe,
        input_values=inputs,
        check_versions=False,
        base_dir=base_dir,
        spec_dirs=spec_dirs,
    )
    return _artifact_json(
        dag,
        step_id,
        output,
        inputs=inputs,
        user_cache_dir=user_cache_dir,
        survey_cache_dir=survey_cache_dir,
        storage_options=storage_options,
        fingerprint_cache=fingerprint_cache,
        base_dir=base_dir,
        max_bytes=max_bytes,
    )


def fingerprint_differences(
    stored: dict[str, Any], current: dict[str, Any]
) -> list[dict[str, Any]]:
    """Name the fields in which two fingerprint payloads differ.

    The comparison ``explain-cache`` makes for a miss: ``stored`` is a cache
    entry's ``fingerprint_payload`` and ``current`` a recomputed one. Each
    difference is ``{"path", "stored", "current"}`` with a dotted path such as
    ``fingerprint.params.factor``.
    """
    from aa_recipe_manager.explain import _diff_payload

    return [diff.to_dict() for diff in _diff_payload(stored, current)]
