# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: NOAA Fisheries
"""Invocation-mapping and output-extraction primitives.

This module implements the Phase 0 design decisions that govern how the
executor (Stage 6) and the code generator (Stage 3) translate a resolved
``DAGNode`` into a concrete callable invocation. Both paths share the same
semantics so behavior stays consistent.

Decisions implemented here:

* Decision 1 — runtime context shape (``dict[step_id][output_name]``).
* Decision 2 — dynamic ``import_callable`` and a single ``build_kwargs`` path
  that applies ``param_map`` to both input ports and params.
* Decision 3 — fan-in list collection when an input resolves to multiple
  ``${step.output}`` references in declaration order.
* Decision 4 — ``output_map`` extraction rules: ``__return__``, ``[N]``,
  ``['key']``, ``.attr``, bare identifiers, and the implicit single-output
  rule. Optional outputs whose extraction fails fall back to the spec
  default when the port is not ``required``.
"""

from __future__ import annotations

import importlib
import re
from typing import TYPE_CHECKING, Any

from aa_recipe_manager.executor.refs import (
    CheckpointRef,
    FoldedCheckpointRef,
    resolve_ref,
)

if TYPE_CHECKING:
    from aa_recipe_manager.executor.tiered import CheckpointStore
    from aa_recipe_manager.model.types import DAGNode


_EDGE_REF = re.compile(r"^\$\{(\w+)\.(\w+)\}$")
_INPUT_REF = re.compile(r"\$\{inputs\.(\w+)\}")

# The current-element token available inside a mapped (map_over) step.
_ITEM_TOKEN = "${_item}"


# ---------------------------------------------------------------------------
# Runtime context
# ---------------------------------------------------------------------------


class RuntimeContext:
    """Two-level mapping ``{step_id: {output_name: value}}`` of step outputs.

    Stores the outputs of each completed step so downstream steps can resolve
    ``${step.output}`` references. Sink and no-output steps still get an
    (empty) entry so they appear as "executed".

    ``store``, when given, lets a checkpointed-and-evicted entry (see
    :meth:`evict`) be transparently reloaded on read instead of raising.
    """

    def __init__(self, store: CheckpointStore | None = None) -> None:
        self._data: dict[str, dict[str, Any]] = {}
        self._store = store

    def record(self, step_id: str, outputs: dict[str, Any]) -> None:
        self._data[step_id] = dict(outputs)

    def evict(
        self, step_id: str, output_name: str, ref: CheckpointRef | FoldedCheckpointRef
    ) -> None:
        """Replace a recorded value with a lazy ref (frees the live object).

        ``step_id`` must already have been :meth:`record`-ed; only the one
        output slot is replaced in place.
        """
        self._data[step_id][output_name] = ref

    def has_step(self, step_id: str) -> bool:
        return step_id in self._data

    def has_output(self, step_id: str, output_name: str) -> bool:
        """Whether ``step_id`` recorded a value for ``output_name``.

        Unlike :meth:`get`, never resolves a lazy ref — cheap membership
        check used by eviction bookkeeping.
        """
        return output_name in self._data.get(step_id, {})

    def get(self, step_id: str, output_name: str) -> Any:
        if step_id not in self._data:
            raise KeyError(
                f"step {step_id!r} has not produced outputs yet"
            )
        outputs = self._data[step_id]
        if output_name not in outputs:
            raise KeyError(
                f"step {step_id!r} did not produce output {output_name!r}"
            )
        value = outputs[output_name]
        if isinstance(value, (CheckpointRef, FoldedCheckpointRef)):
            return resolve_ref(value, self._store)
        return value

    def step_outputs(self, step_id: str) -> dict[str, Any]:
        return {
            name: (
                resolve_ref(value, self._store)
                if isinstance(value, (CheckpointRef, FoldedCheckpointRef))
                else value
            )
            for name, value in self._data.get(step_id, {}).items()
        }

    def as_dict(self) -> dict[str, dict[str, Any]]:
        return {sid: self.step_outputs(sid) for sid in self._data}


class _ElementContext:
    """Per-element view over a ``RuntimeContext`` for one mapped/swept instance.

    Implements the design.md §1.6 element-isolation rule: within-chain step
    outputs and the ``${_item}`` current element come from this element's own
    store, while upstream (non-chain) outputs read through to the parent
    ``RuntimeContext``. A reference to a chain member resolves to *this*
    element's output because the chain records each member into ``_store`` as
    it executes; a reference to an upstream step is absent from ``_store`` and
    falls through to the parent's full-list-free scalar value.
    """

    def __init__(self, parent: RuntimeContext, item: Any = None) -> None:
        self._parent = parent
        self._item = item
        self._store: dict[str, dict[str, Any]] = {}

    @property
    def current_item(self) -> Any:
        return self._item

    def record(self, step_id: str, outputs: dict[str, Any]) -> None:
        self._store[step_id] = dict(outputs)

    def has_step(self, step_id: str) -> bool:
        return step_id in self._store or self._parent.has_step(step_id)

    def get(self, step_id: str, output_name: str) -> Any:
        if step_id in self._store:
            outputs = self._store[step_id]
            if output_name not in outputs:
                raise KeyError(
                    f"step {step_id!r} did not produce output {output_name!r}"
                )
            return outputs[output_name]
        return self._parent.get(step_id, output_name)

    def step_outputs(self, step_id: str) -> dict[str, Any]:
        if step_id in self._store:
            return dict(self._store[step_id])
        return self._parent.step_outputs(step_id)

    def own_outputs(self, step_id: str) -> dict[str, Any] | None:
        """This element's own outputs for ``step_id``, without falling through.

        :meth:`step_outputs` reads the parent when the step is not a chain
        member, which is right for resolving references and wrong for disposal:
        deleting files named by a parent value would delete another instance's
        scratch, or an upstream step's.
        """
        outputs = self._store.get(step_id)
        return dict(outputs) if outputs is not None else None


# ---------------------------------------------------------------------------
# Callable import
# ---------------------------------------------------------------------------


def import_callable(callable_path: str) -> Any:
    """Resolve a dotted ``module.attr[.attr...]`` path to a Python callable.

    Walks the module/attribute chain so nested attributes such as
    ``pkg.module.Class.method`` are supported. Raises ``ImportError`` when
    the module cannot be imported and ``AttributeError`` when an attribute
    is missing.
    """
    if not callable_path or "." not in callable_path:
        raise ImportError(
            f"callable_path must be a dotted path, got {callable_path!r}"
        )
    module_name, _, remainder = callable_path.partition(".")
    obj: Any = importlib.import_module(module_name)
    parts = remainder.split(".")
    consumed = module_name
    for part in parts:
        if hasattr(obj, part):
            obj = getattr(obj, part)
            consumed = f"{consumed}.{part}"
            continue
        candidate = f"{consumed}.{part}"
        try:
            obj = importlib.import_module(candidate)
        except ImportError as exc:
            raise AttributeError(
                f"cannot resolve {part!r} on {consumed!r} while importing "
                f"{callable_path!r}"
            ) from exc
        consumed = candidate
    if not callable(obj):
        raise TypeError(
            f"object at {callable_path!r} is not callable"
        )
    return obj


# ---------------------------------------------------------------------------
# Value resolution
# ---------------------------------------------------------------------------


_SENTINEL_MISSING = object()


def _resolve_single_ref(
    raw: Any,
    runtime: RuntimeContext | _ElementContext,
    pipeline_inputs: dict[str, Any],
) -> Any:
    """Resolve a single value (not a fan-in list).

    Returns ``_SENTINEL_MISSING`` if a ``${inputs.x}`` reference cannot be
    satisfied; callers decide whether to skip the argument (optional) or
    raise. The ``${_item}`` token resolves to the current mapped element when
    ``runtime`` is an ``_ElementContext``.
    """
    if not isinstance(raw, str):
        return raw
    if raw.strip() == _ITEM_TOKEN:
        item = getattr(runtime, "current_item", _SENTINEL_MISSING)
        if item is _SENTINEL_MISSING:
            raise KeyError("${_item} referenced outside of a mapped step")
        return item
    m_edge = _EDGE_REF.match(raw)
    if m_edge:
        step_id, output_name = m_edge.group(1), m_edge.group(2)
        if step_id == "inputs":
            value = pipeline_inputs.get(output_name, _SENTINEL_MISSING)
            return value
        return runtime.get(step_id, output_name)
    m_input = _INPUT_REF.fullmatch(raw)
    if m_input:
        name = m_input.group(1)
        return pipeline_inputs.get(name, _SENTINEL_MISSING)
    if "${inputs." in raw:
        def _sub(match: re.Match) -> str:
            name = match.group(1)
            if name not in pipeline_inputs:
                return match.group(0)
            return str(pipeline_inputs[name])

        return _INPUT_REF.sub(_sub, raw)
    return raw


def _resolve_value(
    raw: Any,
    runtime: RuntimeContext | _ElementContext,
    pipeline_inputs: dict[str, Any],
) -> Any:
    """Resolve an input/param value, expanding fan-in lists element-wise."""
    if isinstance(raw, list):
        resolved = []
        for item in raw:
            value = _resolve_single_ref(item, runtime, pipeline_inputs)
            # List params are positional (e.g. plot_window is
            # [min_depth, max_depth, ping_min, ping_max]), so a reference with
            # no pipeline value keeps its slot as None instead of dropping out
            # or leaking the sentinel; the callable then defaults that slot.
            resolved.append(None if value is _SENTINEL_MISSING else value)
        return resolved
    return _resolve_single_ref(raw, runtime, pipeline_inputs)


# ---------------------------------------------------------------------------
# Kwarg construction
# ---------------------------------------------------------------------------


def build_kwargs(
    node: DAGNode,
    runtime: RuntimeContext | _ElementContext,
    pipeline_inputs: dict[str, Any] | None = None,
    param_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge resolved inputs and params into the callable's keyword arguments.

    The implementation's ``param_map`` is applied to both input port names
    and param names so the recipe-facing names can differ from the
    callable's actual argument names. ``pipeline_inputs`` holds the value
    each recipe input resolves to, the declared default when a run passed
    none (see ``RunContext.input_values``). Pipeline-level ``${inputs.x}``
    references that have no value there are skipped so the callable's own
    default is preserved.

    ``param_overrides`` carries a swept instance's per-invocation param values
    (one combination from ``sweep.param_lists``); they take priority over the
    step's static params and then flow through ``param_map`` like any param.
    """
    if node.implementation is None:
        raise ValueError(
            f"node for step {node.step.id!r} has no implementation; "
            "cannot build kwargs"
        )
    pipeline_inputs = pipeline_inputs or {}
    param_map = node.implementation.param_map or {}
    kwargs: dict[str, Any] = {}

    for port_name, raw_value in node.step.inputs.items():
        callable_arg = param_map.get(port_name, port_name)
        value = _resolve_value(raw_value, runtime, pipeline_inputs)
        if value is _SENTINEL_MISSING:
            port_decl = node.spec.inputs.get(port_name)
            if port_decl is not None and not port_decl.required:
                continue
            raise KeyError(
                f"step {node.step.id!r} input {port_name!r} needs {raw_value}, "
                "which has no value: set it in the run config's inputs or with --input"
            )
        kwargs[callable_arg] = value

    kwargs.update(param_kwargs(node, runtime, pipeline_inputs, param_overrides))

    # Collect auto-bind: ``collect: ${S.out}`` supplies the accumulated fan-in
    # list to the collector's input port named ``out`` when the recipe does not
    # wire it explicitly (the mapped step's folded list lives in the runtime
    # under ``S.out``). Recipes may instead wire ``${S.out}`` into any input
    # directly, in which case the normal input loop above already handled it.
    collect = node.step.collect
    if collect is not None:
        m_collect = _EDGE_REF.match(collect)
        if m_collect and m_collect.group(1) != "inputs":
            s_id, out_name = m_collect.group(1), m_collect.group(2)
            if out_name in node.spec.inputs and out_name not in node.step.inputs:
                callable_arg = param_map.get(out_name, out_name)
                if callable_arg not in kwargs:
                    kwargs[callable_arg] = runtime.get(s_id, out_name)

    return kwargs


def param_kwargs(
    node: DAGNode,
    runtime: RuntimeContext | _ElementContext,
    pipeline_inputs: dict[str, Any] | None = None,
    param_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a step's params, without its inputs, to the callable's kwargs.

    The params half of :func:`build_kwargs`, with the same precedence and
    ``param_map`` renaming.
    """
    pipeline_inputs = pipeline_inputs or {}
    param_map = node.implementation.param_map or {}
    kwargs: dict[str, Any] = {}
    # resolved_params takes priority; step.params fills in any unreplaced keys;
    # sweep overrides win over both.
    merged_params = {
        **{k: v for k, v in node.step.params.items() if k not in node.resolved_params},
        **node.resolved_params,
        **(param_overrides or {}),
    }
    for param_name, raw_value in merged_params.items():
        callable_arg = param_map.get(param_name, param_name)
        value = _resolve_value(raw_value, runtime, pipeline_inputs)
        if value is _SENTINEL_MISSING:
            param_decl = node.spec.params.get(param_name)
            if param_decl is not None and not param_decl.required:
                continue
            raise KeyError(
                f"step {node.step.id!r} param {param_name!r} needs {raw_value}, "
                "which has no value: set it in the run config's inputs or with --input"
            )
        kwargs[callable_arg] = value
    return kwargs


# ---------------------------------------------------------------------------
# Output extraction
# ---------------------------------------------------------------------------


_INDEX_RE = re.compile(r"^\[(-?\d+)\]")
_KEY_RE = re.compile(r"^\[(['\"])(.+?)\1\]")
_ATTR_RE = re.compile(r"^\.(\w+)")
_IDENT_RE = re.compile(r"^(\w+)$")


def _apply_extraction(value: Any, rule: str) -> Any:
    """Apply a single ``output_map`` rule chain to ``value``.

    Supports chained suffixes such as ``[0]['key']`` and ``.attr.sub``.
    """
    if rule == "__return__":
        return value
    if _IDENT_RE.match(rule):
        if not isinstance(value, dict):
            raise TypeError(
                f"expected dict for bare-key extraction rule {rule!r}, "
                f"got {type(value).__name__}"
            )
        return value[rule]
    current = value
    remaining = rule
    while remaining:
        m_idx = _INDEX_RE.match(remaining)
        if m_idx:
            current = current[int(m_idx.group(1))]
            remaining = remaining[m_idx.end():]
            continue
        m_key = _KEY_RE.match(remaining)
        if m_key:
            current = current[m_key.group(2)]
            remaining = remaining[m_key.end():]
            continue
        m_attr = _ATTR_RE.match(remaining)
        if m_attr:
            current = getattr(current, m_attr.group(1))
            remaining = remaining[m_attr.end():]
            continue
        raise ValueError(f"unrecognized output_map rule fragment: {remaining!r}")
    return current


def extract_outputs(node: DAGNode, return_value: Any) -> dict[str, Any]:
    """Map a callable's return value onto the spec's declared output ports.

    Implements the implicit single-output rule (when the spec has exactly one
    output and no ``output_map`` entry, the entire return value is used) and
    the optional-output fallback (extraction failures for non-required ports
    fall back to the port's default or ``None``).
    """
    if node.implementation is None:
        raise ValueError(
            f"node for step {node.step.id!r} has no implementation"
        )
    spec_outputs = node.spec.outputs
    if not spec_outputs:
        return {}

    output_map = node.implementation.output_map or {}
    extracted: dict[str, Any] = {}
    output_names = list(spec_outputs.keys())
    single_output = len(output_names) == 1

    for out_name in output_names:
        port_decl = spec_outputs[out_name]
        if out_name in output_map:
            rule = output_map[out_name]
        elif single_output:
            rule = "__return__"
        else:
            rule = out_name
        try:
            extracted[out_name] = _apply_extraction(return_value, rule)
        except (KeyError, IndexError, AttributeError, TypeError):
            if port_decl.required:
                raise
            extracted[out_name] = port_decl.default
    return extracted
