"""Advisory checks for comparisons with a declared output measure's average.

The checker traces supported expressions and, for explicit retained-row
averages, checks where aggregation occurs relative to the filter. It never
issues SQL or infers business requirements from task text.
"""
from __future__ import annotations

from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope


_UNKNOWN = "unknown_metric_binding"
_MAX_SCOPES = 32
_MAX_DEPTH = 12
_OPERATORS = {
    exp.GT: ("above_average", "below_average"),
    exp.LT: ("below_average", "above_average"),
    exp.GTE: ("at_or_above_average", "at_or_below_average"),
    exp.LTE: ("at_or_below_average", "at_or_above_average"),
}
_BINARY_MEASURES = {exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Nullif}


def _name(value: str) -> str:
    # The caller limits this review to SQLite and DuckDB.
    return value.lower() if value.isascii() else value


def _unwrap(node):
    while isinstance(node, (exp.Alias, exp.Paren)):
        node = node.this
    return node


def _projected(scope: Scope, name: str):
    if not isinstance(scope.expression, exp.Select) or scope.outer_columns:
        return None
    items = scope.expression.expressions
    if any(item.is_star for item in items):
        return None
    matches = [item for item in items if _name(item.output_name) == _name(name)]
    return matches[0] if len(matches) == 1 else None


def _source(scope: Scope, column: exp.Column):
    if not isinstance(column.this, exp.Identifier) or column.db or column.catalog:
        return None
    sources = scope.selected_sources
    if not column.table:
        # Without catalogue metadata we cannot choose a join input, or tell if
        # a WHERE reference uses an output alias that shadows an input name.
        if len(sources) != 1:
            return None
        for item in scope.expression.expressions:
            if isinstance(item, exp.Alias) and _name(item.alias) == _name(column.name):
                value = _unwrap(item)
                if not isinstance(value, exp.Column) or _name(value.name) != _name(column.name):
                    return None
        return next(iter(sources.values()))[1]
    matches = [source for alias, (_, source) in sources.items() if _name(alias) == _name(column.table)]
    return matches[0] if len(matches) == 1 else None


def _measure_key(scope: Scope, node, depth: int = _MAX_DEPTH) -> tuple | None:
    """Describe supported expressions by data source rather than alias spelling."""
    if depth <= 0:
        return None
    node = _unwrap(node)
    if isinstance(node, exp.Column):
        source = _source(scope, node)
        if isinstance(source, Scope):
            return _measure_key(source, _projected(source, node.name), depth - 1)
        if (
            isinstance(source, exp.Table) and len(scope.selected_sources) == 1
            and all(isinstance(part, exp.Identifier) for part in source.parts)
        ):
            return ("column", tuple(_name(part.name) for part in source.parts), _name(node.name))
    if isinstance(node, exp.Literal):
        return ("literal", node.this, node.is_string)
    if isinstance(node, exp.Neg):
        child = _measure_key(scope, node.this, depth - 1)
        return ("neg", child) if child is not None else None
    if type(node) in _BINARY_MEASURES:
        left = _measure_key(scope, node.this, depth - 1)
        right = _measure_key(scope, node.expression, depth - 1)
        if left is not None and right is not None:
            return (node.key, left, right, node.args.get("typed"), node.args.get("safe"))
    return None


def _average_key(node, scope: Scope, by_expression: dict[int, Scope]) -> tuple | None:
    """Find a plain scalar AVG, inline or projected by a joined subquery/CTE."""
    node = _unwrap(node)
    if isinstance(node, exp.Subquery):
        source = by_expression.get(id(_unwrap(node.this)))
        if source is None or not isinstance(source.expression, exp.Select):
            return None
        items = source.expression.expressions
        average = _unwrap(items[0]) if len(items) == 1 else None
    elif isinstance(node, exp.Column):
        source = _source(scope, node)
        if not isinstance(source, Scope):
            return None
        average = _unwrap(_projected(source, node.name))
    else:
        return None
    for _ in range(_MAX_DEPTH):
        if not isinstance(source.expression, exp.Select) or any(
            source.expression.args.get(clause) is not None
            for clause in ("group", "having", "qualify", "limit", "offset")
        ):
            return None
        if isinstance(average, exp.Avg):
            return _measure_key(source, average.this)
        # SELECT scalar_alias FROM a single AVG CTE may forward the threshold.
        if not isinstance(average, exp.Column) or len(source.selected_sources) != 1 or source.expression.args.get("where"):
            return None
        next_source = _source(source, average)
        if not isinstance(next_source, Scope):
            return None
        average = _unwrap(_projected(next_source, average.name))
        source = next_source
    return None


def _conjuncts(node):
    # An average comparison on just one branch of OR is not a required filter.
    stack = [node]
    while stack:
        node = _unwrap(stack.pop())
        if isinstance(node, exp.And):
            stack.extend((node.expression, node.this))
        else:
            yield node


def _projection_chain(scope: Scope, projection, *, stop_at_outer_join: bool = True):
    """Visit outer WHERE and the query defining a forwarded output measure."""
    seen = set()
    while id(scope) not in seen and len(seen) < _MAX_DEPTH:
        seen.add(id(scope))
        if stop_at_outer_join and any(join.args.get("side") for join in (scope.expression.args.get("joins") or ())):
            return  # This narrow check does not trace through outer joins.
        yield scope, projection
        column = _unwrap(projection)
        if not isinstance(column, exp.Column):
            return
        source = _source(scope, column)
        if not isinstance(source, Scope):
            return
        projection = _projected(source, column.name)
        if projection is None:
            return
        scope = source


def _contains_absolute_difference(node, depth: int = _MAX_DEPTH, *, inside_abs: bool = False) -> bool:
    if depth <= 0:
        return False
    node = _unwrap(node)
    if inside_abs and isinstance(node, exp.Sub):
        return True
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Div)):
        return (
            _contains_absolute_difference(node.this, depth - 1, inside_abs=inside_abs)
            or _contains_absolute_difference(node.expression, depth - 1, inside_abs=inside_abs)
        )
    if isinstance(node, (exp.Abs, exp.Cast, exp.Round, exp.Neg, exp.Avg, exp.Sum)):
        return _contains_absolute_difference(
            node.this, depth - 1, inside_abs=inside_abs or isinstance(node, exp.Abs),
        )
    return False


def count_projected_absolute_differences(statement: exp.Select) -> int:
    """Observe sign-discarding arithmetic in supported projections without inferring intent."""
    try:
        if any(item.args.get("recursive") for item in statement.find_all(exp.With)):
            return 0
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return 0
        root = scopes[-1]
        return sum(
            any(_contains_absolute_difference(node) for _, node in _projection_chain(root, projection))
            for projection in statement.expressions
        )
    except (SqlglotError, RecursionError):
        return 0


def _alias_path(node) -> tuple[str, ...]:
    return tuple(_name(column.table) for column in _unwrap(node).find_all(exp.Column, bfs=False))


def _aggregates_rows(scope: Scope) -> bool:
    return any(
        not isinstance(aggregate.find_ancestor(exp.AggFunc, exp.Window), exp.Window)
        for aggregate in scope.find_all(exp.AggFunc)
    )


def _feeds_joined_rows(scope: Scope) -> bool:
    """Look through simple row forwarding until a join or an upstream reduction."""
    seen = set()
    while id(scope) not in seen and len(seen) < _MAX_DEPTH:
        seen.add(id(scope))
        if scope.expression.args.get("joins"):
            return True
        if len(scope.selected_sources) != 1:
            return False
        child = next(iter(scope.selected_sources.values()))[1]
        if not isinstance(child, Scope) or not isinstance(child.expression, exp.Select):
            return False
        if any(child.expression.args.get(key) for key in ("group", "distinct", "having", "qualify", "limit", "offset")):
            return False
        if _aggregates_rows(child):
            return False
        scope = child
    return False


def review_entity_average_inputs(statement: exp.Select, positions: list[int]) -> str:
    """Observe AVG input patterns, not whether joins preserve an entity key."""
    unknown = "unknown_entity_average"
    try:
        if any(node.args.get("recursive") for node in statement.find_all(exp.With)):
            return unknown
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return unknown
        found = set()
        root = scopes[-1]
        for position in positions:
            projection = statement.expressions[position]
            status = unknown
            for scope, expression in _projection_chain(root, projection, stop_at_outer_join=False):
                node = _unwrap(expression)
                for _ in range(_MAX_DEPTH):
                    if not isinstance(node, (exp.Round, exp.Cast, exp.Filter)):
                        break
                    node = _unwrap(node.this)
                if not isinstance(node, exp.Avg):
                    continue
                if isinstance(_unwrap(node.this), exp.Distinct):
                    status = "entity_average_distinct_values"
                elif _feeds_joined_rows(scope):
                    status = "entity_average_join_input"
                else:
                    status = "entity_average_pattern_not_detected"
                break
            found.add(status)
        for status in ("entity_average_distinct_values", "entity_average_join_input", unknown):
            if status in found:
                return status
        return "entity_average_pattern_not_detected"
    except (SqlglotError, IndexError, RecursionError):
        return unknown


def review_partition_rank_window(statement: exp.Select, position: int) -> str:
    """Inspect a supported rank projection; do not infer the intended tie policy."""
    unknown = "unknown_partition_rank"
    try:
        if any(node.args.get("recursive") for node in statement.find_all(exp.With)):
            return unknown
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return unknown
        for _, expression in _projection_chain(scopes[-1], statement.expressions[position], stop_at_outer_join=False):
            window = _unwrap(expression)
            if not isinstance(window, exp.Window) or not isinstance(window.this, (exp.Rank, exp.DenseRank, exp.RowNumber)):
                continue
            if window.args.get("alias"):
                return unknown
            if not window.args.get("partition_by"):
                return "rank_partition_missing"
            if not window.args.get("order"):
                return "rank_window_order_missing"
            return "partitioned_rank_observed"
    except (SqlglotError, IndexError, RecursionError):
        return unknown
    return unknown


def _review_retained_average(root, projection, summary_position, qualifying_scope, expected) -> str:
    """Trace the average's input back to the qualifying WHERE or its upstream input."""
    unknown = "unknown_average_population"
    summary_path = list(_projection_chain(root, root.expression.expressions[summary_position]))
    if not summary_path:
        return unknown
    summary_scope, expression = summary_path[-1]
    average = _unwrap(expression)
    if isinstance(average, exp.Window):
        if (
            any(average.args.get(key) for key in ("spec", "order", "alias"))
            or any(summary_scope.expression.args.get(key) for key in ("group", "having"))
            or _aggregates_rows(summary_scope)
        ):
            return unknown
        average = average.this
    if not isinstance(average, exp.Avg) or _measure_key(summary_scope, average.this) != expected:
        return unknown

    display_inputs = [scope for scope, _ in _projection_chain(root, projection)]
    before_filter = display_inputs[display_inputs.index(qualifying_scope) + 1:]
    for scope, _ in _projection_chain(summary_scope, average.this):
        if scope in before_filter:
            return "average_population_differs"
        clauses = scope.expression.args
        # An independently restricted or reshaped input may change the population.
        if clauses.get("joins") or clauses.get("sample") or any(
            node.args.get("sample") for node, _ in scope.selected_sources.values()
        ):
            return unknown
        if scope is not summary_scope and (
            any(clauses.get(key) for key in ("group", "having", "qualify", "distinct", "limit", "offset"))
            or _aggregates_rows(scope)
        ):
            return unknown
        if scope is qualifying_scope:
            return "retained_average_matched"
        if clauses.get("where"):
            return unknown
    return unknown


def review_average_filter(statement, position: int, comparison: str, *, retained_average_position: int | None = None) -> str:
    """Check a WHERE conjunction and, when declared, an average of retained rows."""
    if not isinstance(statement, exp.Select) or any(
        item.args.get("recursive") for item in statement.find_all(exp.With)
    ):
        return _UNKNOWN
    try:
        scopes = traverse_scope(statement)
        if not scopes or len(scopes) > _MAX_SCOPES or scopes[-1].expression is not statement:
            return _UNKNOWN
        root = scopes[-1]
        projection = statement.expressions[position]
        expected = _measure_key(root, projection)
        if expected is None:
            return _UNKNOWN
        by_expression = {id(scope.expression): scope for scope in scopes}
        findings = set()
        qualifying_scopes: set[Scope] = set()
        for scope, local_projection in _projection_chain(root, projection):
            where = scope.expression.args.get("where")
            if where is None:
                continue
            for predicate in _conjuncts(where.this):
                directions = _OPERATORS.get(type(predicate))
                if not directions:
                    continue
                for direction, value, threshold in (
                    (directions[0], predicate.this, predicate.expression),
                    (directions[1], predicate.expression, predicate.this),
                ):
                    avg = _average_key(threshold, scope, by_expression)
                    if avg is None:
                        continue
                    actual = _measure_key(scope, value)
                    if actual is None:
                        continue
                    if actual == expected and avg == expected:
                        # The same measure definition on a different joined alias
                        # does not necessarily refer to the same displayed row.
                        if len(scope.selected_sources) > 1 and _alias_path(value) != _alias_path(local_projection):
                            findings.add("filter_row_binding_differs")
                        elif direction == comparison:
                            if retained_average_position is None:
                                return "matched"
                            qualifying_scopes.add(scope)
                        else:
                            findings.add("comparison_direction_differs")
                    elif actual == expected:
                        findings.add("average_measure_differs")
                    elif avg == expected:
                        findings.add("filter_measure_differs")
                    else:
                        findings.add("both_measures_differ")
        if qualifying_scopes:
            if len(qualifying_scopes) != 1:
                return "unknown_average_population"
            return _review_retained_average(root, projection, retained_average_position, next(iter(qualifying_scopes)), expected)
        return next(iter(findings)) if len(findings) == 1 else _UNKNOWN
    except (SqlglotError, IndexError, RecursionError):
        return _UNKNOWN
