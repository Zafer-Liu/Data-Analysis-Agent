"""Observe row offsets in duration-labeled SQL outputs after successful execution."""
from __future__ import annotations

from collections.abc import Sequence
import re

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .metric_binding import _name, _source, _unwrap
from .query_diagnostics import _parse_query_statement


_MAX_SCOPES = 32
_MAX_PROJECTIONS = 128
_MAX_VALUE_DEPTH = 12
_MAX_REPORTED_COLUMNS = 8
_DURATION_LABEL = re.compile(
    r"(?:[a-z][a-z0-9]*_)*(?:change|delta|difference|return)"
    r"_[1-9][0-9]{0,5}_?(?:s|seconds?|min|minutes?|h|hrs?|hours?|d|days?|weeks?)(?:_pct)?",
    re.ASCII | re.IGNORECASE,
)
_OFFSET_LITERAL = re.compile(r"[0-9]{1,18}")
_UNARY_VALUES = (exp.Abs, exp.Avg, exp.Cast, exp.Max, exp.Min, exp.Neg, exp.Round, exp.Sum)
_BINARY_VALUES = (exp.Add, exp.Sub, exp.Mul, exp.Div)
_RowOffset = tuple[str, int]
_Projections = dict[str, _RowOffset | None]


def _value_offset(scope: Scope, node: exp.Expr, inputs: _Projections, depth: int) -> _RowOffset | None:
    if depth <= 0:
        return None
    node = _unwrap(node)
    if isinstance(node, exp.Column):
        if inputs and isinstance(_source(scope, node), Scope):
            return inputs.get(_name(node.name))
    elif isinstance(node, exp.Window) and isinstance(node.this, (exp.Lag, exp.Lead)):
        offset = node.this.args.get("offset")
        if offset is None:
            return node.this.key, 1
        if isinstance(offset, exp.Literal) and not offset.is_string and _OFFSET_LITERAL.fullmatch(offset.this):
            rows = int(offset.this)
            if rows > 0:
                return node.this.key, rows
    elif isinstance(node, _UNARY_VALUES):
        return _value_offset(scope, node.this, inputs, depth - 1)
    elif isinstance(node, _BINARY_VALUES):
        return (
            _value_offset(scope, node.this, inputs, depth - 1)
            or _value_offset(scope, node.expression, inputs, depth - 1)
        )
    return None


def _projected_offsets(scope: Scope, prior: dict[Scope, _Projections]) -> _Projections | None:
    select = scope.expression
    if not isinstance(select, exp.Select) or scope.outer_columns or len(select.expressions) > _MAX_PROJECTIONS:
        return None

    # A plain star can only forward the known names of a single projected input.
    source_name = ""
    inherited = None
    sources = scope.selected_sources
    if len(sources) == 1 and not select.args.get("joins") and not scope.pivots:
        source_name, (reference, source) = next(iter(sources.items()))
        if isinstance(source, Scope) and not reference.alias_column_names:
            inherited = prior.get(source)
    inputs = inherited or {}
    outputs: _Projections = {}
    for item in select.expressions:
        if item.is_star:
            star = item.this if isinstance(item, exp.Column) else item
            if inherited is None or not isinstance(star, exp.Star) or any(star.args.values()):
                return None
            if isinstance(item, exp.Column) and (
                item.db or item.catalog or _name(item.table) != _name(source_name)
            ):
                return None
            if outputs.keys() & inputs.keys() or len(outputs) + len(inputs) > _MAX_PROJECTIONS:
                return None
            outputs.update(inputs)
            continue
        if not isinstance(item, (exp.Alias, exp.Column)):
            return None
        name = _name(item.output_name)
        if not name or name in outputs or len(outputs) >= _MAX_PROJECTIONS:
            return None
        outputs[name] = _value_offset(scope, item, inputs, _MAX_VALUE_DEPTH)
    return outputs


def review_observation_horizon(sql: str, dialect: str, labels: Sequence[object]) -> dict | None:
    """Give syntax evidence for explicit output labels with a time quantity.

    Each reported column names one contributing LAG or LEAD row offset. The
    label and SQL alone cannot establish the task's duration, the sampling
    cadence, or whether a timestamp constraint already proves the interval.
    """
    if dialect not in {"sqlite", "duckdb"} or len(labels) > _MAX_PROJECTIONS:
        return None
    candidates = [
        (index, label) for index, label in enumerate(labels)
        if isinstance(label, str) and len(label) <= 64 and _DURATION_LABEL.fullmatch(label)
    ]
    if not candidates or len({_name(label) for _, label in candidates}) != len(candidates):
        return None

    statement = _parse_query_statement(sql, dialect)
    if not isinstance(statement, exp.Select) or len(statement.expressions) != len(labels):
        return None
    if any(item.is_star for item in statement.expressions):
        return None
    try:
        if any(item.args.get("recursive") for item in statement.find_all(exp.With)):
            return None
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return None
        by_scope: dict[Scope, _Projections] = {}
        for scope in scopes:
            offsets = _projected_offsets(scope, by_scope)
            if offsets is not None:
                by_scope[scope] = offsets
        outputs = by_scope.get(scopes[-1], {})
    except (SqlglotError, RecursionError):
        return None

    observations = []
    for index, label in candidates:
        offset = outputs.get(_name(label))
        if offset is not None and statement.expressions[index].output_name == label:
            function, rows = offset
            observations.append({"column": label, "function": function, "offset_rows": rows})
    if not observations:
        return None
    return {
        "status": "row_offset_in_duration_labeled_output",
        "columns": observations[:_MAX_REPORTED_COLUMNS],
        "matched_columns": len(observations),
    }
