# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Utilities for extracting and resolving ${...} references in recipe steps."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

    from aa_recipe_manager.model.types import Step

# Matches a full string that is a single step-output reference: ${step_id.output_name}
_EDGE_REF = re.compile(r"^\$\{(\w+)\.(\w+)\}$")

# Matches ${inputs.name} anywhere within a string
_INPUT_REF = re.compile(r"\$\{inputs\.(\w+)\}")

# The special current-element token available inside a mapped (map_over) step.
_ITEM_TOKEN = "${_item}"


def parse_ref(value: Any) -> tuple[str, str] | None:
    """Return (step_id, output_name) if value is a single ${step.output} ref, else None.

    ``${inputs.x}`` and the ``${_item}`` map token are not step-output
    references and yield ``None``. Used to resolve the ``map_over`` / ``collect``
    directives, which hold a single ``${step.output}`` string.
    """
    if not isinstance(value, str):
        return None
    match = _EDGE_REF.match(value)
    if match and match.group(1) != "inputs":
        return match.group(1), match.group(2)
    return None


def effective_inputs(
    declarations: Mapping[str, Any], passed: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """The value a run uses for each input: the one passed, else the default.

    Args:
        declarations: The recipe's input declarations, by name.
        passed: The values a run passes, as from a run config or ``--input``.

    Returns:
        Each declared default that is not None, then the passed values over
        them.
    """
    values = {
        name: declaration.default
        for name, declaration in declarations.items()
        if getattr(declaration, "default", None) is not None
    }
    values.update(passed or {})
    return values


def parse_input_ref(value: Any) -> str | None:
    """Return the input name if value is exactly one ``${inputs.name}``, else None."""
    if not isinstance(value, str):
        return None
    match = _INPUT_REF.fullmatch(value)
    return match.group(1) if match else None


def input_ref_names(value: Any) -> list[str]:
    """Return the names of every ``${inputs.name}`` inside a string, in order."""
    if not isinstance(value, str):
        return []
    return list(dict.fromkeys(_INPUT_REF.findall(value)))


def is_item_ref(value: Any) -> bool:
    """Return True if value is exactly the ``${_item}`` current-element token."""
    return isinstance(value, str) and value.strip() == _ITEM_TOKEN


def contains_item_ref(value: Any) -> bool:
    """Return True if the ``${_item}`` token appears anywhere in a nested value."""
    if isinstance(value, str):
        return _ITEM_TOKEN in value
    if isinstance(value, list):
        return any(contains_item_ref(item) for item in value)
    if isinstance(value, dict):
        return any(contains_item_ref(item) for item in value.values())
    return False


def extract_edge_refs(step: Step) -> list[tuple[str, str, str, str]]:
    """Return DAG edge tuples from a step's input and param wiring.

    Each tuple is (source_step_id, source_output, target_step_id, target_input).
    List-valued inputs/params (e.g. combine_masks.masks) produce one tuple per
    element. Param references are dependency edges too because generated code
    must run the producer step before rendering/passing that param value.
    """
    edges = []
    for input_name, value in step.inputs.items():
        for src_step, src_output in _iter_edge_refs(value):
            edges.append((src_step, src_output, step.id, input_name))
    for param_name, value in step.params.items():
        for src_step, src_output in _iter_edge_refs(value):
            edges.append((src_step, src_output, step.id, param_name))
    return edges


def _iter_edge_refs(value: Any) -> list[tuple[str, str]]:
    refs: list[tuple[str, str]] = []
    if isinstance(value, str):
        match = _EDGE_REF.match(value)
        if match and match.group(1) != "inputs":
            refs.append((match.group(1), match.group(2)))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_iter_edge_refs(item))
    elif isinstance(value, dict):
        for item in value.values():
            refs.extend(_iter_edge_refs(item))
    return refs


def extract_input_refs(params: dict[str, Any]) -> dict[str, str]:
    """Return {param_key: input_name} for each top-level ${inputs.x} value in params."""
    result = {}
    for key, value in params.items():
        if isinstance(value, str):
            m = _INPUT_REF.fullmatch(value)
            if m:
                result[key] = m.group(1)
    return result


def resolve_input_refs(
    params: dict[str, Any],
    input_values: dict[str, Any],
) -> dict[str, Any]:
    """Substitute ${inputs.x} placeholders in params with values from input_values.

    Handles both full-string references and partial interpolation
    (e.g. "${inputs.folder}/subdir"), and recurses into list- and dict-valued
    params (e.g. plot_window: [${inputs.min_depth}, ...]). References with no
    corresponding value in input_values are left as-is.
    """
    if not input_values:
        return dict(params)

    return {key: _resolve_value(value, input_values) for key, value in params.items()}


def _resolve_value(value: Any, input_values: dict[str, Any]) -> Any:
    """Substitute ${inputs.x} placeholders anywhere within a nested value."""
    if isinstance(value, list):
        return [_resolve_value(item, input_values) for item in value]
    if isinstance(value, dict):
        return {key: _resolve_value(item, input_values) for key, item in value.items()}
    if not isinstance(value, str) or "${inputs." not in value:
        return value

    full_match = _INPUT_REF.fullmatch(value)
    if full_match:
        input_value = input_values.get(full_match.group(1))
        return value if input_value is None else input_value

    def _replace(m: re.Match) -> str:
        sub = input_values.get(m.group(1))
        return str(sub) if sub is not None else m.group(0)

    return _INPUT_REF.sub(_replace, value)

