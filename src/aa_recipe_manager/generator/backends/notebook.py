# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Jupyter notebook code generation backend."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import nbformat

from aa_recipe_manager.executor.checkpoint import (
    CACHE_METADATA_DIR,
    DEFAULT_OUTPUT_ROOT,
    OTHER_DATA_DIR,
)
from aa_recipe_manager.generator.echodataflow.plan import iter_step_refs
from aa_recipe_manager.parallel import (
    MappedChain,
    expand_sweep,
    group_mapped_chains,
)
from aa_recipe_manager.resolver.params import parse_ref

if TYPE_CHECKING:
    from aa_recipe_manager.model.types import DAGNode, PipelineDAG
    from aa_recipe_manager.resolver.dependencies import ResolvedDependencies


_INPUT_REF = re.compile(r"\$\{inputs\.(\w+)\}")
_STEP_REF = re.compile(r"\$\{(\w+)\.(\w+)\}")
_DATETIME_CALL = re.compile(r"\bdatetime\.(?:date|datetime|time|timedelta)\(")


def _md_cell(source: str) -> nbformat.NotebookNode:
    return nbformat.v4.new_markdown_cell(source)


def _code_cell(source: str) -> nbformat.NotebookNode:
    return nbformat.v4.new_code_cell(source)


# ---------------------------------------------------------------------------
# Input value rendering
# ---------------------------------------------------------------------------

def _literal(value: Any) -> str:
    """A value as Python source that evaluates to it.

    As ``repr``, except that NaN and infinity, at any depth of lists, tuples
    and dicts, are written as ``float('nan')``, ``float('inf')`` and
    ``float('-inf')``: their ``repr`` is a bare name.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return f"float({str(float(value))!r})"
    if type(value) is list:
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    if type(value) is tuple:
        items = ", ".join(_literal(item) for item in value)
        return f"({items},)" if len(value) == 1 else f"({items})"
    if type(value) is dict:
        items = ", ".join(
            f"{_literal(key)}: {_literal(item)}" for key, item in value.items()
        )
        return "{" + items + "}"
    return repr(value)


def _render_input_value(raw: Any, var_name_map: dict[tuple[str, str], str]) -> str:
    """Render a step input value as a Python expression string.

    Handles:
      - "${inputs.x}"       -> "x"
      - "${step_id.out}"    -> var_name_map[(step_id, out)]
      - list of refs        -> "[v1, v2, v3]"
      - plain literal       -> repr(value)
    """
    if isinstance(raw, list):
        items = [_render_single_ref(v, var_name_map) for v in raw]
        return "[" + ", ".join(items) + "]"
    return _render_single_ref(raw, var_name_map)


def _render_single_ref(raw: Any, var_name_map: dict[tuple[str, str], str]) -> str:
    if not isinstance(raw, str):
        return _literal(raw)
    if raw.strip() == "${_item}":
        return "_item"
    m_input = _INPUT_REF.fullmatch(raw)
    if m_input:
        return m_input.group(1)
    m_step = _STEP_REF.fullmatch(raw)
    if m_step:
        step_id, output_name = m_step.group(1), m_step.group(2)
        return var_name_map.get((step_id, output_name), f"{step_id}_{output_name}")
    return repr(raw)


def _render_param_value(raw: Any, var_name_map: dict[tuple[str, str], str]) -> str:
    """Render a param value, resolving ${inputs.x} and ${step.output} refs."""
    if not isinstance(raw, str):
        return _literal(raw)
    if raw.strip() == "${_item}":
        return "_item"
    # Full-match ${inputs.x}
    m = _INPUT_REF.fullmatch(raw)
    if m:
        return m.group(1)
    m_step = _STEP_REF.fullmatch(raw)
    if m_step:
        step_id, output_name = m_step.group(1), m_step.group(2)
        return var_name_map.get((step_id, output_name), f"{step_id}_{output_name}")
    # Partial interpolation: "some/${inputs.x}/path" -> f-string
    if "${inputs." in raw or "${" in raw:
        result = _INPUT_REF.sub(r"{\1}", raw)

        def _replace_step_ref(match: re.Match) -> str:
            key = (match.group(1), match.group(2))
            return "{" + var_name_map.get(key, f"{key[0]}_{key[1]}") + "}"

        result = _STEP_REF.sub(_replace_step_ref, result)
        return f'f"{result}"'
    return repr(raw)


# ---------------------------------------------------------------------------
# Output extraction rendering
# ---------------------------------------------------------------------------

def _render_extraction(rule: str, result_var: str = "_result") -> str:
    """Translate an output_map rule to a Python expression.

    Rules (from §3.5 of software_architecture.md):
      __return__    -> result_var (the return value itself)
      [N]           -> result_var[N]
      ['key']       -> result_var['key']
      .attr         -> result_var.attr
      name          -> result_var['name']
      [0]['key']    -> result_var[0]['key']   (chained)
    """
    if rule == "__return__":
        return result_var
    if rule.startswith("[") or rule.startswith("."):
        return f"{result_var}{rule}"
    # bare identifier
    return f"{result_var}['{rule}']"


# ---------------------------------------------------------------------------
# Cell builders
# ---------------------------------------------------------------------------

def _build_title_cell(dag: PipelineDAG) -> nbformat.NotebookNode:
    recipe = dag.recipe
    lines = [f"# {recipe.name}"]
    if recipe.description:
        lines.append("")
        lines.append(recipe.description)
    meta: list[str] = []
    if recipe.author:
        meta.append(f"**Author:** {recipe.author}")
    if recipe.version:
        meta.append(f"**Version:** {recipe.version}")
    if meta:
        lines.append("")
        lines.extend(meta)
    return _md_cell("\n".join(lines))


def _build_deps_cell(
    resolved_deps: ResolvedDependencies,
) -> nbformat.NotebookNode | None:
    if not resolved_deps.packages:
        return None
    lines = ["# Uncomment the lines below to install required packages."]
    for line in resolved_deps.to_requirements_txt().splitlines():
        lines.append(f"# %pip install {line}")
    return _code_cell("\n".join(lines))


def _build_callable_aliases(dag: PipelineDAG) -> dict[str, str]:
    """Assign stable callable aliases, qualifying only when basenames collide."""
    paths: list[str] = []
    basename_counts: dict[str, int] = {}

    for step_id in dag.topological_order:
        node = dag.nodes[step_id]
        if node.implementation is None:
            continue
        path = node.implementation.callable_path
        if path in paths:
            continue
        paths.append(path)
        basename = path.rsplit(".", 1)[-1]
        basename_counts[basename] = basename_counts.get(basename, 0) + 1

    aliases: dict[str, str] = {}
    for path in paths:
        basename = path.rsplit(".", 1)[-1]
        if basename_counts[basename] == 1:
            aliases[path] = basename
            continue
        aliases[path] = path.replace(".", "_")
    return aliases


def _collect_imports(
    dag: PipelineDAG,
    callable_aliases: dict[str, str],
    step_ids: set[str] | None = None,
) -> list[str]:
    """Collect unique import lines for the callables of ``step_ids``, or of every step."""
    seen: set[str] = set()
    imports: list[str] = []
    for step_id in dag.topological_order:
        if step_ids is not None and step_id not in step_ids:
            continue
        node = dag.nodes[step_id]
        if node.implementation is None:
            continue
        path = node.implementation.callable_path
        alias = callable_aliases[path]
        if "." in path:
            module, name = path.rsplit(".", 1)
            if alias == name:
                stmt = f"from {module} import {name}"
            else:
                stmt = f"from {module} import {name} as {alias}"
        else:
            stmt = f"import {path}"
        if stmt not in seen:
            seen.add(stmt)
            imports.append(stmt)
    return imports


def _build_imports_cell(
    dag: PipelineDAG,
    callable_aliases: dict[str, str],
    include_provenance: bool = True,
    include_tracker: bool = True,
) -> nbformat.NotebookNode:
    imports = _collect_imports(dag, callable_aliases)
    lines = imports + [""]
    if include_tracker:
        lines.append(
            "from aa_recipe_manager.tracker.pipeline_tracker import PipelineTracker"
        )
    if include_provenance:
        lines.append(
            "from aa_recipe_manager.provenance.recorder import ProvenanceRecorder"
        )
    return _code_cell("\n".join(lines))


def _build_tracker_init_cell(dag: PipelineDAG) -> nbformat.NotebookNode:
    import json as _json

    # The tracker needs the resolved recipe shape. For modular recipes, the
    # source YAML contains include directives rather than the flattened steps
    # emitted into the notebook.
    recipe_json = _json.dumps(
        _json.loads(dag.recipe.model_dump_json()), ensure_ascii=False
    )
    src = (
        "import json as _json\n"
        f"_recipe_dict = _json.loads({repr(recipe_json)})\n"
        "tracker = PipelineTracker(_recipe_dict)"
    )
    return _code_cell(src)


def _build_inputs_cell(
    dag: PipelineDAG,
    cache_aware: bool = False,
    given: dict[str, Any] | None = None,
) -> nbformat.NotebookNode:
    """The inputs cell: each input's given value, else its default.

    An input with neither is None, marked TODO when a run must be given it
    and optional when not.
    """
    from aa_recipe_manager.generator.core import input_values
    from aa_recipe_manager.validation import required_inputs

    recipe = dag.recipe
    if not recipe.inputs and not cache_aware:
        return _code_cell("# No pipeline inputs declared.")
    values = input_values(recipe, given)
    required = set(required_inputs(dag))
    lines: list[str] = []
    for name, decl in recipe.inputs.items():
        comment = f"  # {decl.type}" if decl.type else ""
        if values[name] is not None:
            lines.append(f"{name} = {_literal(values[name])}{comment}")
        elif name in required:
            lines.append(f"{name} = None  # TODO: set this value{comment}")
        else:
            lines.append(f"{name} = None  # optional{comment}")
    if cache_aware:
        lines.append(
            f'_recipe_manager_cache_dir = {DEFAULT_OUTPUT_ROOT!r}  # Generated step output cache'
        )
        lines.append("_recipe_manager_step_signatures = {}")
    return _code_cell("\n".join(lines))


def _indent_lines(lines: list[str], prefix: str = "    ") -> list[str]:
    """Indent every line, including each line of a multi-line entry."""
    return [
        f"{prefix}{line}" if line else ""
        for entry in lines
        for line in entry.split("\n")
    ]


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _build_step_markdown_source(
    step_id: str,
    node: DAGNode,
    source: str | None = None,
) -> str:
    heading_prefix = "###" if source else "##"
    title = f"{heading_prefix} Step: `{step_id}`"
    op_label = f"`{node.spec.op}`"
    if node.spec.op == "custom":
        op_label = f"{op_label} (custom / unregistered)"
    md_lines = [title, f"**Op:** {op_label}"]
    if node.spec.description:
        md_lines.append("")
        md_lines.append(node.spec.description.strip())
    if node.spec.params:
        md_lines.append("")
        md_lines.append("**Parameters:**")
        for pname, pdecl in node.spec.params.items():
            parts = [f"`{pname}`"]
            if pdecl.type:
                parts.append(pdecl.type)
            if pdecl.units:
                parts.append(f"({pdecl.units})")
            if pdecl.description:
                parts.append(f"- {pdecl.description}")
            md_lines.append("- " + " ".join(parts))
    return "\n".join(md_lines)


def _build_scalar_params(node: DAGNode) -> dict[str, Any]:
    return {
        k: v
        for k, v in node.resolved_params.items()
        if isinstance(v, (int, float, str, bool, type(None)))
        or (
            isinstance(v, list)
            and all(isinstance(i, (int, float, str, bool, type(None))) for i in v)
        )
    }


def _param_var_name(step_id: str, param_name: str) -> str:
    """Generate a scoped variable name for a step parameter."""
    return f"_{step_id}__{param_name}"


def _build_param_var_declarations(
    step_id: str,
    node: DAGNode,
    var_name_map: dict[tuple[str, str], str],
) -> tuple[dict[str, str], list[str]]:
    """Return (param_var_names, declaration_lines) for scalar params.

    Generates ``_{step_id}__{param_name} = value`` variables so that a
    parameter value only needs to be edited in one place and both
    ``tracker.step(params={...})`` and the function-call kwargs stay in sync.
    """
    scalar_params = _build_scalar_params(node)
    if not scalar_params:
        return {}, []
    param_var_names = {
        param_name: _param_var_name(step_id, param_name)
        for param_name in scalar_params
    }
    decl_lines = ["# --- Parameters ---"]
    for param_name, var_name in param_var_names.items():
        value_expr = _render_param_value(scalar_params[param_name], var_name_map)
        decl_lines.append(f"{var_name} = {value_expr}")
    decl_lines.append("")
    return param_var_names, decl_lines


def _wrap_tracker_step(
    step_id: str,
    node: DAGNode,
    body_lines: list[str] | None = None,
    param_var_names: dict[str, str] | None = None,
) -> list[str]:
    scalar_params = _build_scalar_params(node)
    if param_var_names and scalar_params:
        header = (
            f"with tracker.step({repr(step_id)}, "
            f"op={repr(node.spec.op)}, params={{"
        )
        param_items = [
            f"    {repr(k)}: {param_var_names[k]},"
            for k in scalar_params
            if k in param_var_names
        ]
        lines: list[str] = [header, *param_items, "}):"
        ]
    else:
        lines = [
            (
                f"with tracker.step({repr(step_id)}, "
                f"op={repr(node.spec.op)}, "
                f"params={_literal(scalar_params)}):"
            )
        ]
    return [*lines, *_indent_lines(body_lines or ["pass"])]


def _build_step_body_lines(
    step_id: str,
    node: DAGNode,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    param_var_names: dict[str, str] | None = None,
    extra_kwargs: list[tuple[str, str]] | None = None,
) -> list[str]:
    if node.implementation is None:
        return [f"# TODO: no implementation found for op '{node.spec.op}'"]

    impl = node.implementation
    callable_name = callable_aliases[impl.callable_path]
    step = node.step

    param_map = impl.param_map or {}
    kwargs: list[tuple[str, str]] = []

    for port_name, raw_value in step.inputs.items():
        callable_arg = param_map.get(port_name, port_name)
        value_expr = _render_input_value(raw_value, var_name_map)
        kwargs.append((callable_arg, value_expr))

    for param_name, raw_value in node.resolved_params.items():
        callable_arg = param_map.get(param_name, param_name)
        if param_var_names and param_name in param_var_names:
            value_expr = param_var_names[param_name]
        else:
            value_expr = _render_param_value(raw_value, var_name_map)
        kwargs.append((callable_arg, value_expr))

    resolved_keys = set(node.resolved_params.keys())
    for param_name, raw_value in step.params.items():
        if param_name not in resolved_keys:
            callable_arg = param_map.get(param_name, param_name)
            if param_var_names and param_name in param_var_names:
                value_expr = param_var_names[param_name]
            else:
                value_expr = _render_param_value(raw_value, var_name_map)
            kwargs.append((callable_arg, value_expr))

    # Collect auto-bind: mirror the executor (invocation.build_kwargs) — supply
    # the accumulated fan-in list to the collector's port named after the
    # collected output when the recipe does not wire it explicitly.
    if step.collect is not None:
        m_collect = _STEP_REF.fullmatch(step.collect)
        if m_collect and m_collect.group(1) != "inputs":
            s_id, out_name = m_collect.group(1), m_collect.group(2)
            if out_name in node.spec.inputs and out_name not in step.inputs:
                callable_arg = param_map.get(out_name, out_name)
                if callable_arg not in {k for k, _ in kwargs}:
                    kwargs.append(
                        (callable_arg, var_name_map.get((s_id, out_name), f"{s_id}_{out_name}"))
                    )

    # Swept params (rendered as _sweep['<param>'] inside a sweep loop) and any
    # other caller-supplied extra kwargs.
    if extra_kwargs:
        kwargs.extend(extra_kwargs)

    if len(kwargs) <= 2:
        args_str = ", ".join(f"{k}={v}" for k, v in kwargs)
        call_expr = f"{callable_name}({args_str})"
    else:
        inner = ",\n".join(f"    {k}={v}" for k, v in kwargs)
        call_expr = f"{callable_name}(\n{inner},\n)"

    output_map = impl.output_map or {}
    outputs = list(node.spec.outputs.keys())

    code_lines: list[str] = []

    if node.spec.sink or not outputs:
        code_lines.append(call_expr)
    elif len(outputs) == 1:
        out_name = outputs[0]
        var_name = var_name_map.get((step_id, out_name), out_name)
        rule = output_map.get(out_name, "__return__")
        if rule == "__return__":
            code_lines.append(f"{var_name} = {call_expr}")
        else:
            code_lines.append(f"_result = {call_expr}")
            expr = _render_extraction(rule)
            code_lines.append(f"{var_name} = {expr}")
    else:
        code_lines.append(f"_result = {call_expr}")
        for out_name in outputs:
            var_name = var_name_map.get((step_id, out_name), out_name)
            rule = output_map.get(out_name, out_name)
            expr = _render_extraction(rule)
            code_lines.append(f"{var_name} = {expr}")

    return code_lines


def _build_step_execution_lines(
    step_id: str,
    node: DAGNode,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    include_tracker: bool = True,
) -> list[str]:
    if node.implementation is None:
        return [f"# TODO: no implementation found for op '{node.spec.op}'"]

    param_var_names, decl_lines = _build_param_var_declarations(
        step_id, node, var_name_map
    )
    body_lines = _build_step_body_lines(
        step_id, node, var_name_map, callable_aliases, param_var_names=param_var_names
    )
    if not include_tracker:
        return decl_lines + body_lines
    return decl_lines + _wrap_tracker_step(
        step_id, node, body_lines, param_var_names=param_var_names
    )


def _collect_dependency_step_ids(node: DAGNode) -> list[str]:
    dependency_ids = set(node.step.depends_on or [])

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            match = _STEP_REF.fullmatch(value)
            if match:
                dependency_ids.add(match.group(1))
        elif isinstance(value, list):
            for item in value:
                _collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                _collect(item)

    for raw_value in node.step.inputs.values():
        _collect(raw_value)
    for raw_value in node.step.params.values():
        _collect(raw_value)
    return sorted(dependency_ids)


def _collect_referenced_input_names(node: DAGNode) -> list[str]:
    input_names: set[str] = set()

    def _collect(value: Any) -> None:
        if isinstance(value, str):
            input_names.update(_INPUT_REF.findall(value))
        elif isinstance(value, list):
            for item in value:
                _collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                _collect(item)

    for raw_value in node.step.inputs.values():
        _collect(raw_value)
    for raw_value in node.step.params.values():
        _collect(raw_value)

    return sorted(input_names)


def _render_dependency_signature_item(step_id: str) -> str:
    return (
        f"{repr(step_id)}: "
        f"_recipe_manager_step_signatures.get({repr(step_id)})"
    )


def _build_cache_aware_step_lines(
    step_id: str,
    node: DAGNode,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    include_tracker: bool = True,
) -> list[str]:
    param_var_names, decl_lines = _build_param_var_declarations(
        step_id, node, var_name_map
    )
    body_lines = _build_step_body_lines(
        step_id,
        node,
        var_name_map,
        callable_aliases,
        param_var_names=param_var_names,
    )
    outputs = list(node.spec.outputs.keys())
    if node.implementation is None or node.spec.sink or not outputs:
        if node.implementation is None:
            return [f"# TODO: no implementation found for op '{node.spec.op}'"]
        return _build_step_execution_lines(
            step_id,
            node,
            var_name_map,
            callable_aliases,
            include_tracker=include_tracker,
        )

    cache_targets = [
        (out_name, var_name_map.get((step_id, out_name), out_name))
        for out_name in outputs
    ]
    dependency_ids = _collect_dependency_step_ids(node)
    input_names = _collect_referenced_input_names(node)
    input_signature_items = ", ".join(
        f"{repr(name)}: {name}" for name in input_names
    )
    dependency_signature_items = ", ".join(
        _render_dependency_signature_item(name) for name in dependency_ids
    )
    static_signature = _json_safe(
        {
            "step_id": step_id,
            "op": node.spec.op,
            "implementation_key": node.implementation.key,
            "callable_path": node.implementation.callable_path,
            "step": node.step.model_dump(mode="json"),
            "resolved_params": node.resolved_params,
            "outputs": outputs,
            "output_map": node.implementation.output_map or {},
        }
    )

    code_lines = decl_lines + [
        "from pathlib import Path as _Path",
        "import pickle as _pickle",
        "import hashlib as _hashlib",
        "import json as _json",
        "_cache_dir = _Path(_recipe_manager_cache_dir)",
        "_cache_dir.mkdir(parents=True, exist_ok=True)",
        f"_cache_data_dir = _cache_dir / {OTHER_DATA_DIR!r}",
        f"_cache_meta_dir = _cache_dir / {CACHE_METADATA_DIR!r}",
        "_cache_data_dir.mkdir(parents=True, exist_ok=True)",
        "_cache_meta_dir.mkdir(parents=True, exist_ok=True)",
        f"_cache_meta_path = _cache_meta_dir / {repr(f'{step_id}__cache_meta.json')}",
        "_cache_meta = {}",
        "if _cache_meta_path.exists():",
        "    try:",
        "        with _cache_meta_path.open('r', encoding='utf-8') as _f:",
        "            _cache_meta = _json.load(_f)",
        "    except Exception:",
        "        _cache_meta = {}",
        f"_signature_payload = {_literal(static_signature)}",
        f"_signature_payload['inputs'] = {{{input_signature_items}}}",
        (
            f"_signature_payload['dependencies'] = "
            f"{{{dependency_signature_items}}}"
        ),
        (
            "_signature_text = _json.dumps("
            "_signature_payload, sort_keys=True, default=str)"
        ),
        (
            "_step_signature = _hashlib.sha256("
            "_signature_text.encode('utf-8')).hexdigest()"
        ),
    ]

    if len(cache_targets) == 1:
        out_name, var_name = cache_targets[0]
        cache_file = f"{step_id}_{out_name}.pkl"
        code_lines.append(f"_cache_path = _cache_data_dir / {repr(cache_file)}")
        code_lines.append(
            "if _cache_path.exists() "
            "and _cache_meta.get('signature') == _step_signature:"
        )
        code_lines.append("    with _cache_path.open('rb') as _f:")
        code_lines.append(f"        {var_name} = _pickle.load(_f)")
        if include_tracker:
            code_lines.extend(
                _indent_lines(
                    _wrap_tracker_step(
                        step_id,
                        node,
                        param_var_names=param_var_names,
                    ),
                    prefix="    ",
                )
            )
        code_lines.append(
            f"    _recipe_manager_step_signatures[{repr(step_id)}] = _step_signature"
        )
        code_lines.append(
            f"    print({repr(f'Loaded {step_id}.{out_name} from cache')})"
        )
        code_lines.append("else:")
        if include_tracker:
            code_lines.extend(
                _indent_lines(
                    _wrap_tracker_step(
                        step_id,
                        node,
                        body_lines,
                        param_var_names=param_var_names,
                    )
                )
            )
        else:
            code_lines.extend(_indent_lines(body_lines))
        code_lines.append("    with _cache_path.open('wb') as _f:")
        code_lines.append(f"        _pickle.dump({var_name}, _f)")
        code_lines.append(
            "    with _cache_meta_path.open('w', encoding='utf-8') as _f:"
        )
        code_lines.append(
            "        _json.dump({'signature': _step_signature}, _f, indent=2)"
        )
        code_lines.append(
            f"    _recipe_manager_step_signatures[{repr(step_id)}] = _step_signature"
        )
        return code_lines

    code_lines.append("_cache_paths = {")
    for out_name, _ in cache_targets:
        cache_file = f"{step_id}_{out_name}.pkl"
        code_lines.append(f"    {repr(out_name)}: _cache_data_dir / {repr(cache_file)},")
    code_lines.append("}")
    code_lines.append(
        "if all(_path.exists() for _path in _cache_paths.values()) "
        "and _cache_meta.get('signature') == _step_signature:"
    )
    for out_name, var_name in cache_targets:
        code_lines.append(
            f"    with _cache_paths[{repr(out_name)}].open('rb') as _f:"
        )
        code_lines.append(f"        {var_name} = _pickle.load(_f)")
    if include_tracker:
        code_lines.extend(
            _indent_lines(
                _wrap_tracker_step(
                    step_id,
                    node,
                    param_var_names=param_var_names,
                ),
                prefix="    ",
            )
        )
    code_lines.append(
        f"    _recipe_manager_step_signatures[{repr(step_id)}] = _step_signature"
    )
    code_lines.append(f"    print({repr(f'Loaded cached outputs for {step_id}')})")
    code_lines.append("else:")
    if include_tracker:
        code_lines.extend(
            _indent_lines(
                _wrap_tracker_step(
                    step_id,
                    node,
                    body_lines,
                    param_var_names=param_var_names,
                )
            )
        )
    else:
        code_lines.extend(_indent_lines(body_lines))
    for out_name, var_name in cache_targets:
        code_lines.append(
            f"    with _cache_paths[{repr(out_name)}].open('wb') as _f:"
        )
        code_lines.append(f"        _pickle.dump({var_name}, _f)")
    code_lines.append("    with _cache_meta_path.open('w', encoding='utf-8') as _f:")
    code_lines.append(
        "        _json.dump({'signature': _step_signature}, _f, indent=2)"
    )
    code_lines.append(
        f"    _recipe_manager_step_signatures[{repr(step_id)}] = _step_signature"
    )
    return code_lines


@dataclass
class ChainCode:
    """A fan-out chain's loop code, split so callers can show part of it."""

    accumulators: dict[str, list[str]]
    """Each member's ``name = []`` lines, written before the loop."""
    header: list[str]
    """The ``for`` lines."""
    indent: str
    """The indent of the loop body."""
    bodies: dict[str, list[str]]
    """Each member's unindented loop body, ending with its appends."""


def _mapped_chain_code_lines(
    chain: MappedChain,
    members: list[DAGNode],
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
) -> list[str]:
    """Render a mapped/swept chain as a ``for`` loop that accumulates outputs."""
    code = mapped_chain_code(
        chain, members, var_name_map, callable_aliases, guard_none=True
    )
    lines = [line for mid in code.accumulators for line in code.accumulators[mid]]
    lines.extend(code.header)
    body = [line for mid in code.bodies for line in code.bodies[mid]]
    lines.extend(_indent_lines(body, prefix=code.indent))
    return lines


def _skip_on_none(
    member: DAGNode,
    earlier: list[DAGNode],
    local_map: dict[tuple[str, str], str],
    body: list[str],
) -> list[str]:
    """A member's loop body, skipped when an input from the chain is None.

    As in the executor: the member is not called for that item and its
    outputs are None. A member that reads no earlier member is returned as
    it is.
    """
    inside = {node.step.id for node in earlier}
    guard: list[str] = []
    for ref in iter_step_refs(list(member.step.inputs.values())):
        var = local_map.get(ref)
        if ref[0] in inside and var is not None and var not in guard:
            guard.append(var)
    if not guard:
        return body
    outputs = [local_map[(member.step.id, out)] for out in member.spec.outputs]
    if member.spec.sink or not outputs:
        skipped = ["pass"]
    else:
        skipped = [f"{var} = None" for var in outputs]
    return [
        "if " + " or ".join(f"{var} is None" for var in guard) + ":",
        *_indent_lines(skipped),
        "else:",
        *_indent_lines(body),
    ]


def mapped_chain_code(
    chain: MappedChain,
    members: list[DAGNode],
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    guard_none: bool = False,
) -> ChainCode:
    """The pieces of a mapped/swept chain's ``for`` loop.

    Each member output gets a list accumulator (the name a downstream
    ``collect`` step reads); inside the loop, references to a chain member
    resolve to that iteration's local value, and ``${_item}`` becomes the loop
    variable. Swept params render as ``_sweep['<param>']``. With
    ``guard_none`` a member is skipped where an input from the chain is None.
    """
    accumulators: dict[str, list[str]] = {}
    accum: dict[tuple[str, str], str] = {}
    for member in members:
        mid = member.step.id
        accumulators[mid] = []
        for out in member.spec.outputs:
            av = var_name_map.get((mid, out), f"{mid}_{out}")
            accum[(mid, out)] = av
            accumulators[mid].append(f"{av} = []")

    # Within the loop, a chain member's output is a per-iteration local, not the
    # accumulated list a collector reads.
    local_map = dict(var_name_map)
    for (mid, out), av in accum.items():
        local_map[(mid, out)] = f"_iter_{av}"

    swept_member = next((m for m in members if m.is_swept), None)

    header_lines: list[str] = []
    indent = ""
    if chain.source_ref is not None:
        parsed = parse_ref(chain.source_ref)
        source_var = (
            var_name_map.get(parsed, f"{parsed[0]}_{parsed[1]}")
            if parsed is not None
            else "None"
        )
        header_lines.append(f"for _item in {source_var}:")
        indent = "    "
    if swept_member is not None and swept_member.sweep_declaration is not None:
        combos = expand_sweep(swept_member.sweep_declaration)
        header_lines.append(f"{indent}for _sweep in {_literal(combos)}:")
        indent += "    "

    bodies: dict[str, list[str]] = {}
    for index, member in enumerate(members):
        mid = member.step.id
        extra: list[tuple[str, str]] | None = None
        if member.is_swept and member.sweep_declaration is not None:
            pmap = (member.implementation.param_map or {}) if member.implementation else {}
            extra = [
                (pmap.get(p, p), f"_sweep[{p!r}]")
                for p in member.sweep_declaration.param_lists
            ]
        body = _build_step_body_lines(
            mid, member, local_map, callable_aliases, extra_kwargs=extra
        )
        if guard_none:
            body = _skip_on_none(member, members[:index], local_map, body)
        for out in member.spec.outputs:
            body.append(f"{accum[(mid, out)]}.append({local_map[(mid, out)]})")
        bodies[mid] = body

    return ChainCode(accumulators, header_lines, indent, bodies)


def mapped_member_code(
    chain: MappedChain,
    members: list[DAGNode],
    index: int,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
) -> list[str]:
    """One member of a ``map_over`` chain as its own loop over the items.

    The member's outputs are collected in lists, one entry per item, and an
    earlier member's output is read from its list at the same index. Where
    that output is None the member is skipped and its own outputs are None.

    Args:
        chain: A chain with a ``map_over`` source and no sweep.
        members: The chain's nodes, in order.
        index: The member to render.
        var_name_map: Variable names of step outputs.
        callable_aliases: Names the op callables are imported as.

    Returns:
        The cell's lines.
    """
    member = members[index]
    mid = member.step.id
    local_map = dict(var_name_map)
    for earlier in members[:index]:
        for out in earlier.spec.outputs:
            key = (earlier.step.id, out)
            local_map[key] = f"{var_name_map.get(key, f'{key[0]}_{key[1]}')}[_i]"
    lines: list[str] = []
    appends: list[str] = []
    for out in member.spec.outputs:
        name = var_name_map.get((mid, out), f"{mid}_{out}")
        local_map[(mid, out)] = f"_iter_{name}"
        lines.append(f"{name} = []")
        appends.append(f"{name}.append(_iter_{name})")
    body = _build_step_body_lines(mid, member, local_map, callable_aliases)
    body = _skip_on_none(member, members[:index], local_map, body) + appends
    parsed = parse_ref(chain.source_ref) if chain.source_ref else None
    source = (
        var_name_map.get(parsed, f"{parsed[0]}_{parsed[1]}") if parsed else "None"
    )
    if any("[_i]" in line for line in body):
        lines.append(f"for _i, _item in enumerate({source}):")
    else:
        lines.append(f"for _item in {source}:")
    lines.extend(_indent_lines(body, prefix="    "))
    return lines


def _build_mapped_member_cells(
    chain: MappedChain,
    step_id: str,
    dag: PipelineDAG,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    sources_by_step: dict[str, str],
) -> list[nbformat.NotebookNode]:
    """Markdown and a loop code cell for one member of a ``map_over`` chain."""
    members = [dag.nodes[mid] for mid in chain.member_ids]
    index = chain.member_ids.index(step_id)
    md = _build_step_markdown_source(
        step_id, members[index], source=sources_by_step.get(step_id)
    )
    md += "\n\n*Runs once per `map_over` item, in a loop over them.*"
    code = mapped_member_code(chain, members, index, var_name_map, callable_aliases)
    return [_md_cell(md), _code_cell("\n".join(code))]


def _build_mapped_chain_cells(
    chain: MappedChain,
    dag: PipelineDAG,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    sources_by_step: dict[str, str],
) -> list[nbformat.NotebookNode]:
    """Markdown (per member) + one ``for``-loop code cell for a fan-out chain."""
    members = [dag.nodes[mid] for mid in chain.member_ids]
    kind = "map_over" if chain.source_ref is not None else "sweep"
    cells: list[nbformat.NotebookNode] = []
    for member in members:
        mid = member.step.id
        md = _build_step_markdown_source(
            mid, member, source=sources_by_step.get(mid)
        )
        md += f"\n\n*Runs once per `{kind}` instance (fan-out loop).*"
        cells.append(_md_cell(md))
    code = _mapped_chain_code_lines(chain, members, var_name_map, callable_aliases)
    cells.append(_code_cell("\n".join(code)))
    return cells


def _build_step_cells(
    step_id: str,
    node: DAGNode,
    var_name_map: dict[tuple[str, str], str],
    callable_aliases: dict[str, str],
    cache_aware: bool = False,
    include_tracker: bool = True,
    source: str | None = None,
) -> list[nbformat.NotebookNode]:
    cells: list[nbformat.NotebookNode] = []

    cells.append(_md_cell(_build_step_markdown_source(step_id, node, source=source)))

    if cache_aware:
        code_lines = _build_cache_aware_step_lines(
            step_id,
            node,
            var_name_map,
            callable_aliases,
            include_tracker=include_tracker,
        )
    else:
        code_lines = _build_step_execution_lines(
            step_id,
            node,
            var_name_map,
            callable_aliases,
            include_tracker=include_tracker,
        )

    cells.append(_code_cell("\n".join(code_lines)))
    return cells


def _build_save_recipe_cell(
    output_name: str = "pipeline_modified.yaml",
) -> nbformat.NotebookNode:
    return _code_cell(f"tracker.save_recipe({repr(output_name)})")


def _build_provenance_cell(
    dag: PipelineDAG,
    provenance_output_dir: str = "outputs/provenance",
) -> nbformat.NotebookNode:
    dep_names = []
    for step_id in dag.topological_order:
        node = dag.nodes[step_id]
        if node.implementation and node.implementation.dependency:
            name = node.implementation.dependency.name
            if name not in dep_names:
                dep_names.append(name)

    lines = [
        "# Capture the runtime environment and save provenance to YAML.",
        "import io as _prov_io",
        "from pathlib import Path as _ProvPath",
        "from ruamel.yaml import YAML as _ProvYAML",
        f"_provenance = ProvenanceRecorder.capture_environment({repr(dep_names)})",
        f"_provenance_dir = _ProvPath({repr(provenance_output_dir)})",
        "_provenance_dir.mkdir(parents=True, exist_ok=True)",
        "_prov_yaml = _ProvYAML()",
        "_prov_yaml.default_flow_style = False",
        "_prov_stream = _prov_io.StringIO()",
        "_prov_yaml.dump(_provenance, _prov_stream)",
        "(_provenance_dir / 'provenance.yaml').write_text(_prov_stream.getvalue(), encoding='utf-8')",
        'print("Python:", _provenance["python_version_number"])',
        'print("Timestamp:", _provenance["timestamp"])',
        'if "installed_packages" in _provenance:',
        '    for pkg, ver in _provenance["installed_packages"].items():',
        '        print(f"  {pkg}: {ver}")',
        'print(f"Provenance saved to: {_provenance_dir / \'provenance.yaml\'}")',
    ]
    return _code_cell("\n".join(lines))


def _build_include_header_cell(
    source: str,
    step_ids: list[str],
) -> nbformat.NotebookNode:
    summary = ", ".join(step_ids) if step_ids else "no steps"
    return _md_cell(f"## Included: {source}\n\nSteps: {summary}")


def _build_include_footer_cell(source: str) -> nbformat.NotebookNode:
    return _md_cell(f"*End of included section: {source}*")


def _build_include_render_maps(
    dag: PipelineDAG,
    step_order: list[str],
) -> tuple[
    dict[str, list[tuple[str, list[str]]]],
    dict[str, list[str]],
    dict[str, str],
]:
    starts: dict[str, list[tuple[str, list[str]]]] = {}
    ends: dict[str, list[str]] = {}
    sources_by_step: dict[str, str] = {}
    step_positions = {step_id: index for index, step_id in enumerate(step_order)}

    for block in dag.recipe.include_blocks:
        ordered_ids = [
            step_id for step_id in block.step_ids if step_id in step_positions
        ]
        if not ordered_ids:
            continue
        ordered_ids.sort(key=lambda step_id: step_positions[step_id])
        starts.setdefault(ordered_ids[0], []).append((block.source, ordered_ids))
        ends.setdefault(ordered_ids[-1], []).append(block.source)
        for step_id in ordered_ids:
            sources_by_step[step_id] = block.source

    return starts, ends, sources_by_step


def _build_notebook_step_order(dag: PipelineDAG) -> list[str]:
    """Return a dependency-safe render order that prefers recipe step order.

    The DAG topological order is valid for execution, but equally valid sorts can
    interleave independent parent steps with included sections. For notebooks,
    the recipe-authored order is easier to read when it already satisfies all
    dependency edges.
    """
    recipe_order = [step.id for step in dag.recipe.steps if step.id in dag.nodes]
    topo_set = set(dag.topological_order)
    if set(recipe_order) != topo_set:
        return dag.topological_order

    positions = {step_id: index for index, step_id in enumerate(recipe_order)}
    for edge in dag.edges:
        source_pos = positions.get(edge.source_step_id)
        target_pos = positions.get(edge.target_step_id)
        if source_pos is None or target_pos is None:
            continue
        if source_pos >= target_pos:
            return dag.topological_order

    return recipe_order


# ---------------------------------------------------------------------------
# NotebookBackend
# ---------------------------------------------------------------------------

class NotebookBackend:
    """Generates a Jupyter notebook (.ipynb) from a validated PipelineDAG."""

    def generate(
        self,
        dag: PipelineDAG,
        resolved_deps: ResolvedDependencies,
        output_path: Path,
        options: dict[str, Any] | None = None,
    ) -> Path:
        """Write a .ipynb file to output_path and return the path.

        Cell ids are numbered rather than random, so the same recipe and
        options write the same file.
        """
        nb = nbformat.v4.new_notebook()
        nb.cells = _build_notebook_cells(dag, resolved_deps, options)
        for index, cell in enumerate(nb.cells):
            cell["id"] = f"cell-{index}"
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with open(output_path, "w", encoding="utf-8") as fh:
            nbformat.write(nb, fh)
        return output_path


def _build_notebook_cells(
    dag: PipelineDAG,
    resolved_deps: ResolvedDependencies,
    options: dict[str, Any] | None = None,
) -> list[nbformat.NotebookNode]:
    opts = options or {}
    save_recipe_output: str = opts.get("save_recipe_output", "pipeline_modified.yaml")
    include_provenance: bool = opts.get("include_provenance", True)
    include_tracker: bool = opts.get("include_tracker", True)
    cache_aware: bool = opts.get("cache_aware", False)
    provenance_output_dir: str = opts.get("provenance_output_dir", "outputs/provenance")

    dag = _refer_to_inputs(dag)
    var_name_map = _build_variable_name_map_from_dag(dag)
    callable_aliases = _build_callable_aliases(dag)
    step_order = _build_notebook_step_order(dag)
    include_starts, include_ends, sources_by_step = _build_include_render_maps(
        dag, step_order
    )
    # A map_over chain renders a cell per member, each its own loop over the
    # items. A chain with a sweep renders as one loop cell at its first
    # member; later members are covered there and skipped.
    chains = group_mapped_chains(dag)
    swept = [c for c in chains if any(dag.nodes[m].is_swept for m in c.member_ids)]
    chain_of_member = {
        mid: c for c in chains if c not in swept for mid in c.member_ids
    }
    chain_by_first = {c.member_ids[0]: c for c in swept}
    chain_followers = {mid for c in swept for mid in c.member_ids[1:]}
    cells: list[nbformat.NotebookNode] = []

    cells.append(_build_title_cell(dag))

    deps_cell = _build_deps_cell(resolved_deps)
    if deps_cell is not None:
        cells.append(deps_cell)

    imports_cell = _build_imports_cell(
        dag,
        callable_aliases,
        include_provenance=include_provenance,
        include_tracker=include_tracker,
    )
    cells.append(imports_cell)
    if include_tracker:
        cells.append(_build_tracker_init_cell(dag))
    cells.append(
        _build_inputs_cell(dag, cache_aware=cache_aware, given=opts.get("input_values"))
    )

    for step_id in step_order:
        for source, step_ids in include_starts.get(step_id, []):
            cells.append(_build_include_header_cell(source, step_ids))
        if step_id in chain_followers:
            # Rendered as part of the chain's first member above.
            for source in reversed(include_ends.get(step_id, [])):
                cells.append(_build_include_footer_cell(source))
            continue
        if step_id in chain_of_member:
            cells.extend(
                _build_mapped_member_cells(
                    chain_of_member[step_id],
                    step_id,
                    dag,
                    var_name_map,
                    callable_aliases,
                    sources_by_step,
                )
            )
        elif step_id in chain_by_first:
            cells.extend(
                _build_mapped_chain_cells(
                    chain_by_first[step_id],
                    dag,
                    var_name_map,
                    callable_aliases,
                    sources_by_step,
                )
            )
        else:
            cells.extend(
                _build_step_cells(
                    step_id,
                    dag.nodes[step_id],
                    var_name_map,
                    callable_aliases,
                    cache_aware=cache_aware,
                    include_tracker=include_tracker,
                    source=sources_by_step.get(step_id),
                )
            )
        for source in reversed(include_ends.get(step_id, [])):
            cells.append(_build_include_footer_cell(source))

    if include_tracker:
        cells.append(_build_save_recipe_cell(save_recipe_output))
    if include_provenance:
        cells.append(_build_provenance_cell(dag, provenance_output_dir))
    code = (cell.source for cell in cells if cell.cell_type == "code")
    if any(_DATETIME_CALL.search(source) for source in code):
        imports_cell.source = "import datetime\n" + imports_cell.source
    return cells


class _InputName(str):
    """An input's name inside a param list, written as the input's variable."""

    def __repr__(self) -> str:
        return str(self)


def _refer_to_inputs(dag: PipelineDAG) -> PipelineDAG:
    """A copy of the DAG whose params naming recipe inputs keep the names.

    A param written as ``${inputs.x}``, or a text holding such references,
    then renders as the input's variable (or an f-string), as does a list
    item or dict value, at any depth, that is a whole reference; so editing
    the inputs cell takes effect. A text an f-string cannot hold as written
    (quotes, braces, backslashes, line breaks) keeps its resolved value, as
    does a list item or dict value with a reference inside other text.
    """
    declared = set(dag.recipe.inputs)
    nodes = {}
    for step_id, node in dag.nodes.items():
        params = dict(node.resolved_params)
        for name, raw in node.step.params.items():
            if isinstance(raw, (list, dict)):
                params[name] = _list_with_input_names(raw, params[name], declared)
                continue
            refs = _INPUT_REF.findall(raw) if isinstance(raw, str) else []
            rest = _INPUT_REF.sub("", raw) if refs else ""
            if refs and set(refs) <= declared and not set(rest) & set("\"{}\\\n"):
                params[name] = raw
        nodes[step_id] = node.model_copy(update={"resolved_params": params})
    return dag.model_copy(update={"nodes": nodes})


def _list_with_input_names(raw: Any, resolved: Any, declared: set[str]) -> Any:
    """``resolved`` with each whole input reference in a list or dict named."""
    if isinstance(raw, list) and isinstance(resolved, list):
        if len(raw) == len(resolved):
            return [
                _list_with_input_names(item, value, declared)
                for item, value in zip(raw, resolved)
            ]
        return resolved
    if isinstance(raw, dict) and isinstance(resolved, dict):
        if list(raw) == list(resolved):
            return {
                key: _list_with_input_names(raw[key], value, declared)
                for key, value in resolved.items()
            }
        return resolved
    match = _INPUT_REF.fullmatch(raw) if isinstance(raw, str) else None
    if match and match.group(1) in declared:
        return _InputName(match.group(1))
    return resolved


def _build_variable_name_map_from_dag(
    dag: PipelineDAG,
) -> dict[tuple[str, str], str]:
    """Thin shim — delegates to core module to avoid circular import."""
    from aa_recipe_manager.generator.core import build_variable_name_map

    return build_variable_name_map(dag)
