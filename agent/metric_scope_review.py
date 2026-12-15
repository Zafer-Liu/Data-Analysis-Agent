"""Observe a shared row input for an average and a conditional count.

The caller supplies positions for the requested metric roles. This check does
not decide whether sharing is correct, or validate formulas, units, thresholds,
row populations or weights. It neither runs SQL nor edits the candidate.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope

from .metric_binding import _MAX_DEPTH, _MAX_SCOPES, _conjuncts, _name, _projected, _projection_chain, _source, _unwrap


_UNKNOWN = "unknown_metric_scope"
_SHARED = "shared_metric_input_observed"
_NOT_DETECTED = "shared_metric_input_not_detected"
_THRESHOLD_COMPARISONS = (exp.GT, exp.GTE, exp.LT, exp.LTE)
_MAX_CONJUNCTS = 8


def _aggregate_projection(root: Scope, projection: exp.Expr):
    for scope, expression in _projection_chain(root, projection):
        # In a self-join, two occurrences of the same CTE are separate inputs.
        if len(scope.selected_sources) != 1:
            return None
        node = _unwrap(expression)
        if not isinstance(node, exp.Column):
            return scope, _unwrap(node.this) if isinstance(node, exp.Round) else node
    return None


def _is_number(node, value: str | None = None) -> bool:
    node = _unwrap(node)
    return isinstance(node, exp.Literal) and node.is_number and (value is None or node.this == value)


def _count_condition(node):
    if isinstance(node, exp.Filter):
        count, where = _unwrap(node.this), node.expression
        if isinstance(count, exp.Count) and isinstance(count.this, exp.Star) and isinstance(where, exp.Where):
            return where.this
        return None
    if not isinstance(node, exp.Sum):
        return None
    case = _unwrap(node.this)
    if not isinstance(case, exp.Case) or case.this is not None or not _is_number(case.args.get("default"), "0"):
        return None
    branches = case.args.get("ifs") or ()
    if len(branches) == 1 and isinstance(branches[0], exp.If) and _is_number(branches[0].args.get("true"), "1"):
        return branches[0].this
    return None


def _threshold_columns(condition) -> list[exp.Column] | None:
    columns = []
    for predicate in _conjuncts(condition):
        if len(columns) >= _MAX_CONJUNCTS or not isinstance(predicate, _THRESHOLD_COMPARISONS):
            return None
        left, right = _unwrap(predicate.this), _unwrap(predicate.expression)
        for column, literal in ((left, right), (right, left)):
            if isinstance(literal, exp.Neg):
                literal = literal.this
            if isinstance(column, exp.Column) and _is_number(literal):
                columns.append(column)
                break
        else:
            return None
    return columns or None


def _row_input(scope: Scope, operand: exp.Column) -> tuple[str, int, str] | None:
    """Follow direct aliases, stopping at a uniquely named computed slot."""
    for _ in range(_MAX_DEPTH):
        if len(scope.selected_sources) != 1:
            return None
        source = _source(scope, operand)
        if isinstance(source, exp.Table):
            return "table_column", id(scope), _name(operand.name)
        if not isinstance(source, Scope):
            return None
        projection = _projected(source, operand.name)
        if projection is None:
            return None
        value = _unwrap(projection)
        if not isinstance(value, exp.Column) or len(source.selected_sources) != 1:
            return "projection", id(source), _name(operand.name)
        scope, operand = source, value
    return None


def review_conditional_count_input(statement: exp.Select, average_position: int, count_position: int) -> str:
    """Look for reuse of an AVG operand in a necessary count comparison.

    SQLite/DuckDB callers must first match both positions to distinct returned
    labels in a declared metric-role pair. Supports direct column operands in
    the same aggregate SELECT, with simple projections forwarding columns.
    Counts must be SUM(CASE ... THEN 1 ELSE 0 END) or COUNT(*) FILTER, with a
    conjunction of column-to-number inequalities. Other forms stay unknown.
    """
    if not isinstance(statement, exp.Select):
        return _UNKNOWN
    projections = statement.expressions
    if (
        any(type(pos) is not int or not 0 <= pos < len(projections) for pos in (average_position, count_position))
        or average_position == count_position
        or any(projection.is_star for projection in projections)
    ):
        return _UNKNOWN
    try:
        if any(with_clause.args.get("recursive") for with_clause in statement.find_all(exp.With)):
            return _UNKNOWN
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return _UNKNOWN
        average = _aggregate_projection(scopes[-1], projections[average_position])
        count = _aggregate_projection(scopes[-1], projections[count_position])
        if average is None or count is None or average[0] is not count[0] or not isinstance(average[1], exp.Avg):
            return _UNKNOWN
        operand = _unwrap(average[1].this)
        columns = _threshold_columns(_count_condition(count[1]))
        if not isinstance(operand, exp.Column) or columns is None:
            return _UNKNOWN
        scope = average[0]
        average_input = _row_input(scope, operand)
        count_inputs = [_row_input(scope, column) for column in columns]
        if average_input is None or None in count_inputs:
            return _UNKNOWN
        return _SHARED if average_input in count_inputs else _NOT_DETECTED
    except (SqlglotError, RecursionError):
        return _UNKNOWN
