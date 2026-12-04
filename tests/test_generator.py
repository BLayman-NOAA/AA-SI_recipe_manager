# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Tests for the code generator and notebook backend."""

from __future__ import annotations

import ast
import datetime
import json
import math
import textwrap
from pathlib import Path

import nbformat
import pytest

import _stage9_helpers as helpers
import aa_recipe_manager
import aa_recipe_manager.api as public_api
from aa_recipe_manager.exceptions import OutputPathError, RecipeValidationError
from aa_recipe_manager.generator.backends.notebook import (
    NotebookBackend,
    _build_variable_name_map_from_dag,
    _literal,
)
from aa_recipe_manager.generator.backends.script import ScriptBackend
from aa_recipe_manager.generator.core import CodeGenerator, build_variable_name_map
from aa_recipe_manager.model.types import (
    DAGEdge,
    DAGNode,
    Dependency,
    InputDeclaration,
    Implementation,
    ParamDeclaration,
    PipelineDAG,
    PortDeclaration,
    Recipe,
    Spec,
    Step,
)
from aa_recipe_manager.parser.dag_builder import build_dag
from aa_recipe_manager.parser.yaml_reader import load_recipe
from aa_recipe_manager.registry.loader import load_builtin_registry
from aa_recipe_manager.registry.registry import Registry
from aa_recipe_manager.resolver.dependencies import resolve_dependencies


FOUR_STEP_RECIPE = """\
    recipe:
      name: simple_ek60_pipeline
      version: "1.0"
      schema_version: "1"
    inputs:
      raw_input_folder:
        type: path
        default: "__RAW_INPUT_FOLDER__"
      netcdf_output_folder:
        type: path
        default: "__NETCDF_OUTPUT_FOLDER__"
    steps:
      - id: query_ncei
        op: query_ncei_data
        params:
          file_time_start: "2016-07-25T20:58"
          file_time_end: "2016-07-25T21:45"
      - id: download_raw
        op: download_ncei_data
        inputs:
          results: ${query_ncei.ncei_results}
        params:
          output_dir: ${inputs.raw_input_folder}
      - id: setup_files
        op: initial_setup
        depends_on: [download_raw]
        params:
          raw_input_folder: ${inputs.raw_input_folder}
          netcdf_output_folder: ${inputs.netcdf_output_folder}
      - id: open_raw
        op: read_raw_files
        inputs:
          raw_file_paths: ${setup_files.raw_file_paths}
        params:
          netcdf_output_folder: ${inputs.netcdf_output_folder}
          sonar_model: "EK60"
    """


def _write_recipe(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "recipe.yaml"
    p.write_text(textwrap.dedent(content))
    return p


def _build_four_step_dag(tmp_path: Path):
    raw_dir = tmp_path / "raw_files"
    raw_dir.mkdir()
    recipe_text = FOUR_STEP_RECIPE.replace(
        "__RAW_INPUT_FOLDER__", raw_dir.as_posix()
    ).replace(
        "__NETCDF_OUTPUT_FOLDER__", (tmp_path / "netcdf").as_posix()
    )
    p = _write_recipe(tmp_path, recipe_text)
    recipe = load_recipe(p)
    reg = load_builtin_registry()
    return build_dag(recipe, reg)


def _generate_notebook(dag: PipelineDAG, tmp_path: Path) -> Path:
    out = tmp_path / "pipeline.ipynb"
    resolved_deps = resolve_dependencies(dag)
    backend = NotebookBackend()
    return backend.generate(dag, resolved_deps, out)


def _read_notebook(path: Path) -> nbformat.NotebookNode:
    with open(path) as fh:
        return nbformat.read(fh, as_version=4)


def _combined_code_sources(path: Path) -> str:
    nb = _read_notebook(path)
    return "\n".join(c.source for c in nb.cells if c.cell_type == "code")


class TestVariableNameMap:
    def test_unique_output_uses_output_name(self):
        """Steps with unique output names use just the output name."""
        spec_a = Spec(
            op="op_a",
            description="a",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        spec_b = Spec(
            op="op_b",
            description="b",
            outputs={"ds_MVBS": PortDeclaration(type="Dataset")},
        )
        recipe = Recipe(
            name="test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step_a", op="op_a"), Step(id="step_b", op="op_b")],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "step_a": DAGNode(step=recipe.steps[0], spec=spec_a),
                "step_b": DAGNode(step=recipe.steps[1], spec=spec_b),
            },
            edges=[],
            topological_order=["step_a", "step_b"],
        )
        name_map = build_variable_name_map(dag)
        assert name_map[("step_a", "ds_Sv")] == "ds_Sv"
        assert name_map[("step_b", "ds_MVBS")] == "ds_MVBS"

    def test_collision_uses_step_id_prefix(self):
        """Two steps with the same output name get step_id_ prefix."""
        spec = Spec(
            op="compute_sv",
            description="sv",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        recipe = Recipe(
            name="test",
            version="1.0",
            schema_version="1",
            steps=[
                Step(id="compute_baseline_sv", op="compute_sv"),
                Step(id="compute_calibrated_sv", op="compute_sv"),
            ],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "compute_baseline_sv": DAGNode(step=recipe.steps[0], spec=spec),
                "compute_calibrated_sv": DAGNode(step=recipe.steps[1], spec=spec),
            },
            edges=[],
            topological_order=["compute_baseline_sv", "compute_calibrated_sv"],
        )
        name_map = build_variable_name_map(dag)
        assert name_map[("compute_baseline_sv", "ds_Sv")] == "compute_baseline_sv_ds_Sv"
        assert name_map[("compute_calibrated_sv", "ds_Sv")] == "compute_calibrated_sv_ds_Sv"


class TestIncludedRecipeNotebookRendering:
    def test_included_steps_are_bracketed_and_annotated(self, tmp_path):
        child = tmp_path / "child.yaml"
        child.write_text(textwrap.dedent("""\
            recipe:
              name: child
              version: "1.0"
              schema_version: "1"
            steps:
              - id: preprocess
                op: op_a
            """))
        parent = _write_recipe(tmp_path, """\
            recipe:
              name: parent
              version: "1.0"
              schema_version: "1"
            steps:
              - include: child.yaml
              - id: analyze
                op: op_b
                inputs:
                  x: ${preprocess.y}
            """)
        registry = Registry()
        registry.register_spec(
            Spec(
                op="op_a",
                description="Step A",
                outputs={"y": PortDeclaration(type="Dataset")},
            )
        )
        registry.register_spec(
            Spec(
                op="op_b",
                description="Step B",
                inputs={"x": PortDeclaration(type="Dataset")},
            )
        )

        dag = build_dag(load_recipe(parent), registry)
        notebook_path = _generate_notebook(dag, tmp_path)
        markdown_sources = [
            cell.source
            for cell in _read_notebook(notebook_path).cells
            if cell.cell_type == "markdown"
        ]

        assert any("## Included: child.yaml" in source for source in markdown_sources)
        assert any("Steps: preprocess" in source for source in markdown_sources)
        assert any(
            "### Step: `preprocess`" in source
            for source in markdown_sources
        )
        assert any(
            "*End of included section: child.yaml*" in source
            for source in markdown_sources
        )

    def test_parent_step_between_includes_renders_before_next_include(self, tmp_path):
        spec_a = Spec(
            op="op_a",
            description="Step A",
            outputs={"y": PortDeclaration(type="Dataset")},
        )
        spec_b = Spec(
            op="op_b",
            description="Step B",
            inputs={"x": PortDeclaration(type="Dataset")},
            outputs={"z": PortDeclaration(type="Dataset")},
        )
        spec_c = Spec(
            op="op_c",
            description="Step C",
            inputs={"x": PortDeclaration(type="Dataset")},
        )
        steps = [
            Step(id="preprocess", op="op_a"),
            Step(id="overlay", op="op_b", inputs={"x": "${preprocess.y}"}),
            Step(id="plot_clean", op="op_c", inputs={"x": "${preprocess.y}"}),
            Step(id="plot_overlay", op="op_c", inputs={"x": "${overlay.z}"}),
        ]
        recipe = Recipe(
            name="parent",
            version="1.0",
            schema_version="1",
            steps=steps,
            include_blocks=[
                {"source": "processing.yaml", "step_ids": ["preprocess"]},
                {"source": "visualization.yaml", "step_ids": ["plot_clean", "plot_overlay"]},
            ],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "preprocess": DAGNode(step=steps[0], spec=spec_a),
                "overlay": DAGNode(step=steps[1], spec=spec_b),
                "plot_clean": DAGNode(step=steps[2], spec=spec_c),
                "plot_overlay": DAGNode(step=steps[3], spec=spec_c),
            },
            edges=[
                DAGEdge(
                    source_step_id="preprocess",
                    source_output="y",
                    target_step_id="overlay",
                    target_input="x",
                ),
                DAGEdge(
                    source_step_id="preprocess",
                    source_output="y",
                    target_step_id="plot_clean",
                    target_input="x",
                ),
                DAGEdge(
                    source_step_id="overlay",
                    source_output="z",
                    target_step_id="plot_overlay",
                    target_input="x",
                ),
            ],
            topological_order=[
                "preprocess",
                "plot_clean",
                "overlay",
                "plot_overlay",
            ],
        )

        notebook_path = _generate_notebook(dag, tmp_path)
        markdown_sources = [
            cell.source
            for cell in _read_notebook(notebook_path).cells
            if cell.cell_type == "markdown"
        ]
        overlay_index = next(
            index
            for index, source in enumerate(markdown_sources)
            if "## Step: `overlay`" in source
        )
        visualization_index = next(
            index
            for index, source in enumerate(markdown_sources)
            if "## Included: visualization.yaml" in source
        )
        plot_clean_index = next(
            index
            for index, source in enumerate(markdown_sources)
            if "### Step: `plot_clean`" in source
        )

        assert overlay_index < visualization_index < plot_clean_index

        def test_tracker_init_uses_flattened_recipe_for_includes(self, tmp_path):
                child = tmp_path / "child.yaml"
                child.write_text(textwrap.dedent("""\
                        recipe:
                            name: child
                            version: "1.0"
                            schema_version: "1"
                        steps:
                            - id: preprocess
                                op: op_a
                        """))
                parent = _write_recipe(tmp_path, """\
                        recipe:
                            name: parent
                            version: "1.0"
                            schema_version: "1"
                        steps:
                            - include: child.yaml
                        """)
                registry = Registry()
                registry.register_spec(Spec(op="op_a", outputs={"y": PortDeclaration()}))

                dag = build_dag(load_recipe(parent), registry)
                out = tmp_path / "pipeline.ipynb"
                NotebookBackend().generate(
                        dag,
                        resolve_dependencies(dag),
                        out,
                        options={"recipe_path": str(parent)},
                )

                code_sources = _combined_code_sources(out)
                assert "preprocess" in code_sources
                assert "_Path(" not in code_sources


class TestNotebookGeneration:
    def test_generates_valid_ipynb_json(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        assert out.exists()
        with open(out) as fh:
            parsed = json.load(fh)
        assert "cells" in parsed
        assert "nbformat" in parsed

    def test_notebook_has_cells(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        assert len(nb.cells) > 0

    def test_first_cell_is_markdown_with_recipe_name(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        first = nb.cells[0]
        assert first.cell_type == "markdown"
        assert "simple_ek60_pipeline" in first.source

    def test_contains_imports_cell(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        combined = "\n".join(code_sources)
        assert "PipelineTracker" in combined
        assert "ProvenanceRecorder" in combined

    def test_contains_tracker_init_cell(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        combined = "\n".join(code_sources)
        assert "PipelineTracker" in combined

    def test_include_tracker_false_omits_tracker_cells_and_wrappers(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = tmp_path / "no_tracker.ipynb"
        NotebookBackend().generate(
            dag,
            resolve_dependencies(dag),
            out,
            options={"include_tracker": False},
        )
        code_sources = _combined_code_sources(out)
        assert "PipelineTracker" not in code_sources
        assert "tracker =" not in code_sources
        assert "tracker.step(" not in code_sources
        assert "save_recipe" not in code_sources
        assert "query_ncei_data(" in code_sources

    def test_include_tracker_false_with_cache_aware_omits_tracker_wrappers(
        self,
        tmp_path,
    ):
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="test",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        impl = Implementation(
            op="compute_sv",
            key="key",
            callable_path="packaging.version.Version",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        recipe = Recipe(
            name="test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step1", op="compute_sv", params={"version": "1.0"})],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "step1": DAGNode(
                    step=recipe.steps[0],
                    spec=spec,
                    implementation=impl,
                )
            },
            edges=[],
            topological_order=["step1"],
        )
        out = tmp_path / "cache_aware_no_tracker.ipynb"
        NotebookBackend().generate(
            dag,
            resolve_dependencies(dag),
            out,
            options={"cache_aware": True, "include_tracker": False},
        )
        code_sources = _combined_code_sources(out)
        assert "_recipe_manager_cache_dir = 'recipe_cache'" in code_sources
        assert "with tracker.step(" not in code_sources
        assert "ds_Sv = Version(version='1.0')" in code_sources

    def test_contains_inputs_cell(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        combined = "\n".join(code_sources)
        assert "raw_input_folder" in combined
        assert "netcdf_output_folder" in combined

    def test_all_steps_appear_in_notebook(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        all_sources = "\n".join(c.source for c in nb.cells)
        for step_id in ["query_ncei", "download_raw", "setup_files", "open_raw"]:
            assert step_id in all_sources

        def test_step_reference_params_render_as_variables(self, tmp_path):
                recipe_text = """\
                        recipe:
                            name: param_ref_notebook
                            version: "1.0"
                            schema_version: "1"
                        inputs:
                            raw_file_names:
                                type: list
                                default: []
                        steps:
                            - id: query_ncei
                                op: query_ncei_data
                                params:
                                    file_time_start: "2016-07-25T20:58"
                                    file_time_end: "2016-07-25T21:45"
                            - id: download_raw
                                op: download_ncei_data
                                inputs:
                                    results: ${query_ncei.ncei_results}
                                params:
                                    output_dir: "./raw_file_inputs"
                            - id: setup_files
                                op: initial_setup
                                params:
                                    raw_input_folder: ${download_raw.download_dir}
                                    netcdf_output_folder: "./NetCDF-files"
                                    raw_file_names: ${inputs.raw_file_names}
                """
                recipe = load_recipe(_write_recipe(tmp_path, recipe_text))
                dag = build_dag(recipe, load_builtin_registry(), check_versions=False)
                out = _generate_notebook(dag, tmp_path)
                combined = _combined_code_sources(out)

                assert combined.index("with tracker.step('download_raw'") < combined.index("with tracker.step('setup_files'")
                assert "_setup_files__raw_input_folder = download_dir" in combined
                assert "_setup_files__raw_input_folder = '${download_raw.download_dir}'" not in combined
                assert "_setup_files__raw_file_names = []" in combined
                assert "_setup_files__raw_file_names = '[]'" not in combined

    def test_save_recipe_cell_present(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        combined = "\n".join(code_sources)
        assert "save_recipe" in combined

    def test_provenance_cell_present(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        combined = "\n".join(code_sources)
        assert "ProvenanceRecorder" in combined
        # Cell must save YAML, not just print.
        assert "provenance.yaml" in combined
        assert "write_text" in combined

    def test_provenance_cell_saves_to_outputs_dir(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        combined = _combined_code_sources(out)
        assert "outputs/provenance" in combined

    def test_provenance_cell_custom_output_dir(self, tmp_path):
        from aa_recipe_manager.generator.backends.notebook import NotebookBackend
        from aa_recipe_manager.resolver.dependencies import resolve_dependencies

        dag = _build_four_step_dag(tmp_path)
        out = tmp_path / "custom_prov.ipynb"
        NotebookBackend().generate(
            dag,
            resolve_dependencies(dag),
            out,
            options={"provenance_output_dir": "my_run/provenance"},
        )
        combined = _combined_code_sources(out)
        assert "my_run/provenance" in combined

    def test_public_api_can_omit_tracker(self, tmp_path):
        raw_dir = tmp_path / "raw_files"
        raw_dir.mkdir()
        recipe_text = FOUR_STEP_RECIPE.replace(
            "__RAW_INPUT_FOLDER__", raw_dir.as_posix()
        ).replace(
            "__NETCDF_OUTPUT_FOLDER__", (tmp_path / "netcdf").as_posix()
        )
        recipe_path = _write_recipe(tmp_path, recipe_text)
        out = tmp_path / "api_no_tracker.ipynb"
        public_api.generate(recipe_path, output=out, include_tracker=False)
        assert "PipelineTracker" not in _combined_code_sources(out)

    def test_all_code_cells_are_syntactically_valid(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        for i, cell in enumerate(nb.cells):
            if cell.cell_type == "code":
                try:
                    ast.parse(cell.source)
                except SyntaxError as exc:
                    pytest.fail(
                        f"Code cell {i} has invalid syntax:\n{cell.source}\n\nError: {exc}"
                    )

    def test_tracker_step_calls_present_when_impl_exists(self, tmp_path):
        """Steps with implementations emit tracker.step() context manager calls."""
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="test",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        impl = Implementation(
            op="compute_sv", key="key",
            callable_path="packaging.version.Version",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        recipe = Recipe(
            name="test", version="1.0", schema_version="1",
            steps=[Step(id="step1", op="compute_sv")],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={"step1": DAGNode(step=recipe.steps[0], spec=spec, implementation=impl)},
            edges=[],
            topological_order=["step1"],
        )
        out = tmp_path / "impl_test.ipynb"
        resolved_deps = resolve_dependencies(dag)
        backend = NotebookBackend()
        backend.generate(dag, resolved_deps, out)
        nb = _read_notebook(out)
        code_sources = [c.source for c in nb.cells if c.cell_type == "code"]
        step_cells = [s for s in code_sources if "tracker.step(" in s]
        assert len(step_cells) == 1

    def test_cache_aware_generation_wraps_implemented_steps(self, tmp_path):
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="test",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        impl = Implementation(
            op="compute_sv",
            key="key",
            callable_path="packaging.version.Version",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        recipe = Recipe(
            name="test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step1", op="compute_sv", params={"version": "1.0"})],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={"step1": DAGNode(step=recipe.steps[0], spec=spec, implementation=impl)},
            edges=[],
            topological_order=["step1"],
        )
        out = tmp_path / "cache_aware.ipynb"
        resolved_deps = resolve_dependencies(dag)
        backend = NotebookBackend()
        backend.generate(dag, resolved_deps, out, options={"cache_aware": True})
        nb = _read_notebook(out)
        code_sources = "\n".join(c.source for c in nb.cells if c.cell_type == "code")
        assert "_recipe_manager_cache_dir = 'recipe_cache'" in code_sources
        assert '_cache_dir = _Path(_recipe_manager_cache_dir)' in code_sources
        assert '_cache_meta_dir = _cache_dir / ' in code_sources
        assert 'step1_ds_Sv.pkl' in code_sources
        assert '_step_signature = _hashlib.sha256(' in code_sources
        assert code_sources.count("with tracker.step(") == 2

    def test_cache_aware_generation_does_not_override_output_dir_input(self, tmp_path):
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="test",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        impl = Implementation(
            op="compute_sv",
            key="key",
            callable_path="packaging.version.Version",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        recipe = Recipe(
            name="test",
            version="1.0",
            schema_version="1",
            inputs={
                "output_dir": InputDeclaration(type="path", default="/tmp/user-output")
            },
            steps=[Step(id="step1", op="compute_sv", params={"version": "1.0"})],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={"step1": DAGNode(step=recipe.steps[0], spec=spec, implementation=impl)},
            edges=[],
            topological_order=["step1"],
        )
        out = tmp_path / "cache_input_collision.ipynb"
        NotebookBackend().generate(
            dag,
            resolve_dependencies(dag),
            out,
            options={"cache_aware": True},
        )
        nb = _read_notebook(out)
        code_sources = "\n".join(c.source for c in nb.cells if c.cell_type == "code")
        assert "output_dir = '/tmp/user-output'" in code_sources
        assert 'output_dir = "outputs"' not in code_sources
        assert "_recipe_manager_cache_dir = 'recipe_cache'" in code_sources

    def test_cache_aware_script_invalidates_stale_cache_and_tracks_cache_hits(
        self,
        tmp_path,
        monkeypatch,
    ):
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="test",
            outputs={"version_obj": PortDeclaration(type="str")},
        )
        impl = Implementation(
            op="compute_sv",
            key="key",
            callable_path="packaging.version.Version",
            dependency=dep,
            output_map={"version_obj": "__return__"},
        )
        backend = ScriptBackend()

        recipe_v1 = Recipe(
            name="cache_test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step1", op="compute_sv", params={"version": "1.0"})],
        )
        dag_v1 = PipelineDAG(
            recipe=recipe_v1,
            nodes={
                "step1": DAGNode(
                    step=recipe_v1.steps[0],
                    spec=spec,
                    implementation=impl,
                    resolved_params={"version": "1.0"},
                )
            },
            edges=[],
            topological_order=["step1"],
        )
        script_v1 = tmp_path / "run_v1.py"
        backend.generate(
            dag_v1,
            resolve_dependencies(dag_v1),
            script_v1,
            options={"cache_aware": True, "include_provenance": False},
        )

        monkeypatch.chdir(tmp_path)

        ns_v1 = {"__name__": "__main__"}
        exec(compile(script_v1.read_text(encoding="utf-8"), str(script_v1), "exec"), ns_v1)
        assert str(ns_v1["version_obj"]) == "1.0"

        ns_v1_cached = {"__name__": "__main__"}
        exec(
            compile(script_v1.read_text(encoding="utf-8"), str(script_v1), "exec"),
            ns_v1_cached,
        )
        assert str(ns_v1_cached["version_obj"]) == "1.0"
        saved_recipe = (tmp_path / "pipeline_modified.yaml").read_text(encoding="utf-8")
        assert "- id: step1" in saved_recipe

        recipe_v2 = Recipe(
            name="cache_test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step1", op="compute_sv", params={"version": "2.0"})],
        )
        dag_v2 = PipelineDAG(
            recipe=recipe_v2,
            nodes={
                "step1": DAGNode(
                    step=recipe_v2.steps[0],
                    spec=spec,
                    implementation=impl,
                    resolved_params={"version": "2.0"},
                )
            },
            edges=[],
            topological_order=["step1"],
        )
        script_v2 = tmp_path / "run_v2.py"
        backend.generate(
            dag_v2,
            resolve_dependencies(dag_v2),
            script_v2,
            options={"cache_aware": True, "include_provenance": False},
        )

        ns_v2 = {"__name__": "__main__"}
        exec(compile(script_v2.read_text(encoding="utf-8"), str(script_v2), "exec"), ns_v2)
        assert str(ns_v2["version_obj"]) == "2.0"

    def test_todo_cell_when_no_implementation(self, tmp_path):
        """Steps without implementations emit a # TODO comment cell."""
        spec = Spec(op="compute_sv", description="test")
        recipe = Recipe(
            name="test", version="1.0", schema_version="1",
            steps=[Step(id="step1", op="compute_sv")],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={"step1": DAGNode(step=recipe.steps[0], spec=spec)},
            edges=[],
            topological_order=["step1"],
        )
        out = tmp_path / "todo_test.ipynb"
        resolved_deps = resolve_dependencies(dag)
        backend = NotebookBackend()
        backend.generate(dag, resolved_deps, out)
        nb = _read_notebook(out)
        code_sources = "\n".join(c.source for c in nb.cells if c.cell_type == "code")
        assert "# TODO: no implementation found" in code_sources

    def test_step_markdown_cells_present(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = _generate_notebook(dag, tmp_path)
        nb = _read_notebook(out)
        md_sources = [c.source for c in nb.cells if c.cell_type == "markdown"]
        combined = "\n".join(md_sources)
        assert "query_ncei" in combined


class TestVariableNameCollision:
    def test_collision_variables_in_generated_code(self, tmp_path):
        """Two steps that both produce ds_Sv should get prefixed variable names."""
        dep = Dependency(name="echopype", version=">=0.9", source="pypi")
        spec = Spec(
            op="compute_sv",
            description="Compute Sv",
            outputs={"ds_Sv": PortDeclaration(type="Dataset")},
        )
        impl_a = Implementation(
            op="compute_sv",
            key="impl_a",
            callable_path="echopype.calibrate.compute_Sv",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        impl_b = Implementation(
            op="compute_sv",
            key="impl_b",
            callable_path="echopype.calibrate.compute_Sv",
            dependency=dep,
            output_map={"ds_Sv": "__return__"},
        )
        recipe = Recipe(
            name="collision_test",
            version="1.0",
            schema_version="1",
            steps=[
                Step(id="compute_baseline_sv", op="compute_sv"),
                Step(id="compute_calibrated_sv", op="compute_sv"),
            ],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "compute_baseline_sv": DAGNode(
                    step=recipe.steps[0],
                    spec=spec,
                    implementation=impl_a,
                ),
                "compute_calibrated_sv": DAGNode(
                    step=recipe.steps[1],
                    spec=spec,
                    implementation=impl_b,
                ),
            },
            edges=[],
            topological_order=["compute_baseline_sv", "compute_calibrated_sv"],
        )
        out = tmp_path / "collision.ipynb"
        resolved_deps = resolve_dependencies(dag)
        backend = NotebookBackend()
        backend.generate(dag, resolved_deps, out)
        nb = _read_notebook(out)
        code_sources = "\n".join(c.source for c in nb.cells if c.cell_type == "code")
        assert "compute_baseline_sv_ds_Sv" in code_sources
        assert "compute_calibrated_sv_ds_Sv" in code_sources

    def test_callable_name_collision_uses_import_aliases(self, tmp_path):
        dep = Dependency(name="pytest", version=">=7.0", source="pypi")
        spec_a = Spec(op="op_a", description="a")
        spec_b = Spec(op="op_b", description="b")
        impl_a = Implementation(
            op="op_a",
            key="impl_a",
            callable_path="pkg_a.run",
            dependency=dep,
        )
        impl_b = Implementation(
            op="op_b",
            key="impl_b",
            callable_path="pkg_b.run",
            dependency=dep,
        )
        recipe = Recipe(
            name="callable_collision_test",
            version="1.0",
            schema_version="1",
            steps=[
                Step(id="step_a", op="op_a"),
                Step(id="step_b", op="op_b"),
            ],
        )
        dag = PipelineDAG(
            recipe=recipe,
            nodes={
                "step_a": DAGNode(step=recipe.steps[0], spec=spec_a, implementation=impl_a),
                "step_b": DAGNode(step=recipe.steps[1], spec=spec_b, implementation=impl_b),
            },
            edges=[],
            topological_order=["step_a", "step_b"],
        )

        out = tmp_path / "callable_collision.ipynb"
        NotebookBackend().generate(dag, resolve_dependencies(dag), out)
        nb = _read_notebook(out)
        code_sources = "\n".join(c.source for c in nb.cells if c.cell_type == "code")
        assert "from pkg_a import run as pkg_a_run" in code_sources
        assert "from pkg_b import run as pkg_b_run" in code_sources
        assert "pkg_a_run()" in code_sources
        assert "pkg_b_run()" in code_sources


class TestPublicApiGenerate:
    def test_generate_returns_path(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        out = tmp_path / "via_api.ipynb"
        result = aa_recipe_manager.generate(dag, out)
        assert result == out
        assert out.exists()

    def test_generate_unknown_backend_raises(self, tmp_path):
        dag = _build_four_step_dag(tmp_path)
        with pytest.raises(ValueError, match="Unknown backend"):
            aa_recipe_manager.generate(dag, tmp_path / "out.txt", backend="nonexistent")

    def test_api_generate_defaults_output_next_to_recipe(self, tmp_path):
        recipe_path = _write_recipe(
            tmp_path,
            FOUR_STEP_RECIPE.replace(
                "__RAW_INPUT_FOLDER__", (tmp_path / "raw_files").as_posix()
            ).replace(
                "__NETCDF_OUTPUT_FOLDER__", (tmp_path / "netcdf").as_posix()
            ),
        )
        (tmp_path / "raw_files").mkdir(exist_ok=True)

        result = public_api.generate(recipe_path)

        assert result == recipe_path.with_name("simple_ek60_pipeline.ipynb")
        assert result.exists()

    def test_api_generate_implementation_override_is_applied(self, tmp_path, monkeypatch):
        dep = Dependency(name="packaging", version=">=21.0", source="pypi")
        spec = Spec(
            op="op_a",
            description="test",
            outputs={"out": PortDeclaration(type="str")},
        )
        impl_a = Implementation(
            op="op_a",
            key="impl_a",
            callable_path="pkg_a.run",
            dependency=dep,
            default=True,
            output_map={"out": "__return__"},
        )
        impl_b = Implementation(
            op="op_a",
            key="impl_b",
            callable_path="pkg_b.run",
            dependency=dep,
            output_map={"out": "__return__"},
        )
        recipe = Recipe(
            name="override_test",
            version="1.0",
            schema_version="1",
            steps=[Step(id="step1", op="op_a")],
        )
        reg = Registry()
        reg.register_spec(spec)
        reg.register_implementation(impl_a)
        reg.register_implementation(impl_b)

        monkeypatch.setattr(
            "aa_recipe_manager.registry.loader.load_builtin_registry",
            lambda: reg,
        )

        out = tmp_path / "override.py"
        result = public_api.generate(
            recipe,
            output=out,
            output_format="script",
            implementation_override="impl_b",
        )

        assert result == out
        content = out.read_text(encoding="utf-8")
        assert "from pkg_b import run" in content
        assert "from pkg_a import run" not in content

    def test_api_generate_script_output_is_valid_python(self, tmp_path):
        raw_dir = tmp_path / "raw_files"
        raw_dir.mkdir()
        recipe_path = _write_recipe(
            tmp_path,
            FOUR_STEP_RECIPE.replace(
                "__RAW_INPUT_FOLDER__", raw_dir.as_posix()
            ).replace(
                "__NETCDF_OUTPUT_FOLDER__", (tmp_path / "netcdf").as_posix()
            ),
        )
        out = tmp_path / "pipeline.py"

        result = public_api.generate(recipe_path, output=out, output_format="script")

        assert result == out
        ast.parse(out.read_text(encoding="utf-8"))


def _relative_path_recipe() -> Recipe:
    """A one step recipe whose path param is the relative folder ``data``."""
    return helpers.recipe([
        helpers.step(
            "count", "count_entries",
            params={"folder": "data"},
            param_decls={"folder": ParamDeclaration(type="path")},
            out_ports={"n": helpers.INT},
            output_map={"n": "__return__"},
        )
    ])


class TestGenerateBaseDir:
    def test_a_relative_path_is_checked_under_base_dir(self, tmp_path, monkeypatch):
        folder = tmp_path / "recipes"
        (folder / "data").mkdir(parents=True)
        monkeypatch.chdir(tmp_path)

        result = public_api.generate(
            _relative_path_recipe(), output_format="script", base_dir=folder
        )

        assert result == folder / "stage9_pipeline.py"
        assert result.exists()

    def test_without_base_dir_the_path_check_fails(self, tmp_path, monkeypatch):
        (tmp_path / "recipes" / "data").mkdir(parents=True)
        monkeypatch.chdir(tmp_path)

        with pytest.raises(RecipeValidationError, match="does not exist: data"):
            public_api.generate(_relative_path_recipe(), output_format="script")

        assert list(tmp_path.glob("*.py")) == []


_INPUTS_RECIPE = """\
recipe: {name: with_inputs, version: "1.0", schema_version: "1"}
inputs:
  a: {type: int}
  b: {type: int, default: 2}
  tag: {type: str, default: run}
  top: {type: float, required: false}
steps:
  - id: total
    op: custom
    params:
      a: ${inputs.a}
      b: ${inputs.b}
      label: "${inputs.tag}_${inputs.b}"
      listed: ["${inputs.b}"]
      window: [0, "${inputs.top}", ["${inputs.b}", "x_${inputs.b}"]]
    custom_spec:
      description: Add two numbers.
      callable_path: _stage9_helpers.add
      params:
        a: {type: int}
        b: {type: int}
        label: {type: str}
        listed: {type: list}
        window: {type: list}
      outputs: {out: {type: int}}
      output_map: {out: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""


_WINDOWS_RECIPE = """\
recipe: {name: with_windows, version: "1.0", schema_version: "1"}
inputs:
  start: {type: str, default: "14:54"}
  end: {type: str, default: "15:06"}
steps:
  - id: plan
    op: custom
    params:
      windows:
        - {start: "${inputs.start}", end: "${inputs.end}", note: "to ${inputs.end}"}
    custom_spec:
      description: Pass the windows on.
      callable_path: _stage9_helpers.windows_of
      params:
        windows: {type: list}
      outputs: {planned: {type: list}}
      output_map: {planned: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
  - id: whole
    op: custom
    params:
      value: {first: "${inputs.start}", nested: {last: "${inputs.end}"}}
    custom_spec:
      description: Pass the window on.
      callable_path: _stage9_helpers.record
      params:
        value: {type: dict}
      outputs: {span: {type: dict}}
      output_map: {span: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""

_NONFINITE_RECIPE = """\
recipe: {name: with_nan, version: "1.0", schema_version: "1"}
inputs:
  gain: {type: float, default: .nan}
  levels: {type: list, default: [1.5, .inf]}
  day: {type: str, default: 2024-11-06}
steps:
  - id: keep
    op: custom
    params:
      value:
        fill: .nan
        limits: [.inf, -.inf, 1.5]
        since: 2024-11-07
        gain: ${inputs.gain}
        levels: ${inputs.levels}
        day: ${inputs.day}
    custom_spec:
      description: Keep a value.
      callable_path: _stage9_helpers.record
      params:
        value: {type: dict}
      outputs: {kept: {type: dict}}
      output_map: {kept: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
  - id: scaled
    op: custom
    params:
      x: 2.0
      factor: -.inf
    custom_spec:
      description: Multiply by a factor.
      callable_path: _stage9_helpers.scale
      params:
        x: {type: float}
        factor: {type: float}
      outputs: {floor: {type: float}}
      output_map: {floor: __return__}
      dependency: {name: pytest, version: ">=7.0", source: pypi}
"""


class TestGenerateInputValues:
    def test_input_references_inside_a_dict_are_the_input_names(self, tmp_path):
        recipe_path = _write_recipe(tmp_path, _WINDOWS_RECIPE)
        out = tmp_path / "out.py"
        public_api.generate(
            recipe_path,
            output=out,
            output_format="script",
            include_tracker=False,
            include_provenance=False,
        )
        text = out.read_text(encoding="utf-8")

        assert (
            "windows=[{'start': start, 'end': end, 'note': 'to 15:06'}]" in text
        )
        assert "value={'first': start, 'nested': {'last': end}}" in text
        namespace: dict = {}
        exec(text.replace("end = '15:06'", "end = '16:00'"), namespace)
        assert namespace["planned"] == [
            {"start": "14:54", "end": "16:00", "note": "to 15:06"}
        ]
        assert namespace["span"] == {"first": "14:54", "nested": {"last": "16:00"}}

    @pytest.mark.parametrize("cache_aware", [False, True])
    def test_nan_infinity_and_dates_are_written_so_they_evaluate(
        self, tmp_path, monkeypatch, cache_aware
    ):
        recipe_path = _write_recipe(tmp_path, _NONFINITE_RECIPE)
        out = tmp_path / "out.py"
        public_api.generate(
            recipe_path,
            output=out,
            output_format="script",
            include_tracker=False,
            include_provenance=False,
            cache_aware=cache_aware,
        )
        text = out.read_text(encoding="utf-8")

        assert "\n\n\nimport datetime\nfrom _stage9_helpers import record\n" in text
        assert "gain = float('nan')  # float\n" in text
        assert "levels = [1.5, float('inf')]  # list\n" in text
        assert "day = datetime.date(2024, 11, 6)  # str\n" in text
        assert "_scaled__factor = float('-inf')\n" in text
        monkeypatch.chdir(tmp_path)
        namespace: dict = {}
        exec(text, namespace)
        kept = namespace["kept"]
        assert math.isnan(kept["fill"]) and math.isnan(kept["gain"])
        assert kept["limits"] == [math.inf, -math.inf, 1.5]
        assert kept["levels"] == [1.5, math.inf]
        assert namespace["floor"] == -math.inf
        assert kept["since"] == datetime.date(2024, 11, 7)
        assert kept["day"] == datetime.date(2024, 11, 6)

    @pytest.mark.parametrize(
        "value",
        [3, 1.5, -0.0, "a'b", None, True, [1, [2.5, "x"]], (), (1,), (1, [2]),
         {"a": [1, {"b": None}], "c": {}}, {1: (2,)}, datetime.date(2024, 11, 6)],
    )
    def test_a_finite_value_is_written_as_its_repr(self, value):
        assert _literal(value) == repr(value)

    def test_nan_and_infinity_are_written_as_float_calls_at_any_depth(self):
        value = {"a": [float("nan"), (float("inf"),)], "b": float("-inf")}

        text = _literal(value)

        assert text == "{'a': [float('nan'), (float('inf'),)], 'b': float('-inf')}"
        assert repr(eval(text)) == repr(value)

    def test_datetime_is_imported_only_where_a_value_needs_it(self, tmp_path):
        recipe_path = _write_recipe(tmp_path, _INPUTS_RECIPE)
        out = tmp_path / "out.ipynb"

        public_api.generate(recipe_path, output=out, inputs={"a": 40})

        assert "datetime" not in _combined_code_sources(out)

    def test_the_inputs_cell_holds_the_values_and_steps_refer_to_it(self, tmp_path):
        recipe_path = _write_recipe(tmp_path, _INPUTS_RECIPE)
        out = tmp_path / "out.py"

        public_api.generate(
            recipe_path, output=out, output_format="script", inputs={"a": 40}
        )

        text = out.read_text(encoding="utf-8")
        assert "a = 40  # int\nb = 2  # int\ntag = 'run'  # str" in text
        assert "_total__a = a\n" in text
        assert "_total__b = b\n" in text
        assert '_total__label = f"{tag}_{b}"\n' in text
        assert "_total__listed = [b]\n" in text
        assert "window=[0, top, [b, 'x_2']]," in text

    def test_an_input_without_a_value_is_a_todo_or_optional(self, tmp_path):
        recipe_path = _write_recipe(tmp_path, _INPUTS_RECIPE)
        out = tmp_path / "out.py"

        public_api.generate(recipe_path, output=out, output_format="script")

        text = out.read_text(encoding="utf-8")
        assert "a = None  # TODO: set this value  # int" in text
        assert "top = None  # optional  # float" in text

    def test_editing_the_inputs_cell_takes_effect(self, tmp_path):
        text = _INPUTS_RECIPE
        for line in (
            '      label: "${inputs.tag}_${inputs.b}"\n',
            '      listed: ["${inputs.b}"]\n',
            '      window: [0, "${inputs.top}", ["${inputs.b}", "x_${inputs.b}"]]\n',
            "        label: {type: str}\n",
            "        listed: {type: list}\n",
            "        window: {type: list}\n",
        ):
            text = text.replace(line, "")
        recipe_path = _write_recipe(tmp_path, text)
        out = tmp_path / "out.py"
        public_api.generate(
            recipe_path,
            output=out,
            output_format="script",
            inputs={"a": 40},
            include_tracker=False,
            include_provenance=False,
        )
        text = out.read_text(encoding="utf-8")
        namespace: dict = {}

        exec(text.replace("a = 40  # int", "a = 10  # int"), namespace)

        assert namespace["out"] == 12

    def test_a_recipe_object_defaults_under_base_dir(self, tmp_path):
        recipe = _relative_path_recipe()

        notebook = public_api.generate_targets(recipe, base_dir=tmp_path)
        script = public_api.generate_targets(
            recipe, output_format="script", base_dir=tmp_path
        )
        nowhere = public_api.generate_targets(recipe)

        assert notebook == [tmp_path / "stage9_pipeline.ipynb"]
        assert script == [tmp_path / "stage9_pipeline.py"]
        assert nowhere == [Path("stage9_pipeline.ipynb")]

    def test_a_recipe_file_defaults_beside_it(self, tmp_path):
        recipe_path = _write_recipe(tmp_path, FOUR_STEP_RECIPE)
        elsewhere = tmp_path / "elsewhere"

        found = public_api.generate_targets(
            recipe_path, output_format="script", base_dir=elsewhere
        )

        assert found == [tmp_path / "simple_ek60_pipeline.py"]

    def test_an_output_is_the_one_target(self, tmp_path):
        out = tmp_path / "named.ipynb"

        found = public_api.generate_targets(_relative_path_recipe(), output=out)

        assert found == [out]
        assert not out.exists()

    def test_the_target_is_the_file_written(self, tmp_path):
        (tmp_path / "data").mkdir()
        recipe = _relative_path_recipe()

        targets = public_api.generate_targets(recipe, base_dir=tmp_path)
        written = public_api.generate(recipe, base_dir=tmp_path)

        assert targets == [written]
        assert sorted(tmp_path.glob("*.ipynb")) == targets

    def test_the_output_is_the_file_or_the_flow_folder(self, tmp_path):
        recipe = _relative_path_recipe()

        script = public_api.generate_output(
            recipe, output_format="script", base_dir=tmp_path
        )
        flow = public_api.generate_output(
            recipe, output_format="echodataflow", base_dir=tmp_path
        )

        assert script == tmp_path / "stage9_pipeline.py"
        assert flow == tmp_path / "echodataflow_out" / "stage9_pipeline"
        assert public_api.generate_targets(
            recipe, output_format="echodataflow", base_dir=tmp_path
        )[0].parent == flow

    @pytest.mark.parametrize(
        ("output_format", "name", "message"),
        [
            ("echodataflow", "flow.py", "echodataflow export is a folder"),
            ("echodataflow", "taken", "'taken' is a file"),
            ("script", "taken/out.py", "'taken' is a file, so the output"),
            ("notebook", "room.ipynb", "is a folder; a file goes there"),
        ],
    )
    def test_an_output_path_of_the_wrong_kind_is_refused(
        self, tmp_path, output_format, name, message
    ):
        (tmp_path / "taken").write_text("mine", encoding="utf-8")
        (tmp_path / "room.ipynb").mkdir()
        recipe = _relative_path_recipe()
        (tmp_path / "data").mkdir()

        with pytest.raises(OutputPathError, match=message):
            public_api.generate_targets(
                recipe, output=tmp_path / name, output_format=output_format
            )
        with pytest.raises(OutputPathError, match=message):
            public_api.generate(
                recipe,
                output=tmp_path / name,
                output_format=output_format,
                base_dir=tmp_path,
                overwrite=True,
            )
        assert (tmp_path / "taken").read_text(encoding="utf-8") == "mine"
        assert not (tmp_path / "flow.py").exists()

    def test_an_unknown_format_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="Unknown output format"):
            public_api.generate_targets(_relative_path_recipe(), output_format="pdf")

    @pytest.mark.parametrize(
        ("output_format", "name"),
        [("notebook", "out.ipynb"), ("script", "out.py"), ("echodataflow", "flow")],
    )
    def test_missing_folders_above_the_output_are_made(
        self, tmp_path, output_format, name
    ):
        (tmp_path / "data").mkdir()
        recipe = _relative_path_recipe()
        output = tmp_path / "new" / "deeper" / name

        public_api.generate(
            recipe, output=output, output_format=output_format, base_dir=tmp_path
        )

        targets = public_api.generate_targets(
            recipe, output=output, output_format=output_format
        )
        assert len(targets) in (1, 6)
        assert all(target.is_file() for target in targets)
