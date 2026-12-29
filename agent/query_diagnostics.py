"""Bounded observations of already-executed query results."""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from numbers import Real
from typing import Any


_MAX_COLUMNS = 16
_MAX_COLUMN_LABEL = 64
_KIND_NAMES = {
    "b": "boolean", "i": "integer", "u": "integer", "f": "number",
    "c": "complex", "M": "datetime", "m": "duration", "S": "bytes",
    "U": "text", "O": "object",
}


def _column_kind(dtype) -> str:
    import pandas as pd

    if pd.api.types.is_bool_dtype(dtype):
        return "boolean"
    if pd.api.types.is_integer_dtype(dtype):
        return "integer"
    if pd.api.types.is_float_dtype(dtype):
        return "number"
    if isinstance(dtype, pd.ArrowDtype):
        import pyarrow as pa

        pa_type = dtype.pyarrow_dtype
        if pa.types.is_decimal(pa_type):
            return "number"
        if pa.types.is_date(pa_type) or pa.types.is_timestamp(pa_type):
            return "datetime"
        if pa.types.is_duration(pa_type):
            return "duration"
        if pa.types.is_string(pa_type) or pa.types.is_large_string(pa_type):
            return "text"
        if pa.types.is_binary(pa_type) or pa.types.is_large_binary(pa_type) or pa.types.is_fixed_size_binary(pa_type):
            return "bytes"
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return "datetime"
    if dtype != object and pd.api.types.is_string_dtype(dtype):
        return "text"
    return _KIND_NAMES.get(getattr(dtype, "kind", None), "unknown")


def describe_query_result(frame: Any, *, source_preview_limited: bool | None) -> dict:
    """Describe a returned frame without recording cell values or claiming coverage."""
    labels = frame.columns
    columns = []
    for label, dtype in zip(labels[:_MAX_COLUMNS], frame.dtypes.iloc[:_MAX_COLUMNS]):
        name = str(label)
        columns.append({
            "name": name[:_MAX_COLUMN_LABEL],
            "name_truncated": len(name) > _MAX_COLUMN_LABEL,
            "kind": _column_kind(dtype),
        })
    return {
        "version": 1,
        "rows_returned": len(frame),
        "column_count": len(labels),
        "columns": columns,
        "columns_truncated": len(labels) > _MAX_COLUMNS,
        "empty": len(frame) == 0,
        "source_preview_limited": source_preview_limited,
        "coverage": "unknown",
    }


_MAX_KEY_COLUMNS = 4
_MAX_CHECK_ROWS = 10_000
_MAX_SQL_CHARS = 16_000
_MAX_ORDER_KEYS = 4
_MAX_ORDER_RESULT_COLUMNS = 128
_ORDINAL_ORDER_DIALECTS = {"sqlite", "duckdb", "postgres", "mysql", "trino"}


def _with_query_data_argument(tools: list[dict], name: str, schema: dict) -> list[dict]:
    """Expose an advisory argument without changing shared tool definitions."""
    result = []
    for tool in tools:
        if tool.get("function", {}).get("name") == "query_data":
            tool = deepcopy(tool)
            tool["function"]["parameters"]["properties"][name] = schema
        result.append(tool)
    return result


def with_query_grain_argument(tools: list[dict]) -> list[dict]:
    return _with_query_data_argument(tools, "result_grain", {
        "type": "object",
        "description": (
            "For an answer query only, declare a grain explicitly requested by the user. "
            "Omit for exploration, ambiguous grain or unknown output keys."
        ),
        "properties": {
            "kind": {"type": "string", "enum": ["one_row_per_entity", "count_entities"]},
            "key_columns": {
                "type": "array", "minItems": 1, "maxItems": _MAX_KEY_COLUMNS,
                "items": {"type": "string", "maxLength": _MAX_COLUMN_LABEL},
                "description": (
                    "For one_row_per_entity, exact output column names already requested "
                    "that identify one entity. Do not add an unrequested column for this check."
                ),
            },
        },
        "required": ["kind"],
        "additionalProperties": False,
    })


def with_query_output_argument(tools: list[dict], *, check_metric_binding: bool = False) -> list[dict]:
    """Expose explicit output requirements on read-only answer queries."""
    schema = {
        "type": "object",
        "description": "For an answer SELECT only. Declare only explicit output requirements, not a draft or exploration.",
        "properties": {
            "columns": {
                "type": "object",
                "description": "The complete requested output column list. Omit if the list is open-ended.",
                "properties": {
                    "names": {
                        "type": "array", "minItems": 1, "maxItems": _MAX_COLUMNS,
                        "items": {"type": "string", "maxLength": _MAX_COLUMN_LABEL},
                    },
                    "ordered": {
                        "type": "boolean", "description": "True only if column order is explicitly required.",
                    },
                },
                "required": ["names"],
                "additionalProperties": False,
            },
            "order_by": {
                "type": "array", "minItems": 1, "maxItems": _MAX_ORDER_KEYS,
                "description": "Explicitly requested leading row sort keys and directions. Do not invent tie-breaks.",
                "items": {
                    "type": "object",
                    "properties": {
                        "column": {"type": "string", "maxLength": _MAX_COLUMN_LABEL},
                        "direction": {"type": "string", "enum": ["asc", "desc"]},
                    },
                    "required": ["column", "direction"],
                    "additionalProperties": False,
                },
            },
        },
        "additionalProperties": False,
    }
    if check_metric_binding:
        schema["properties"]["metric_filter"] = {
            "type": "object",
            "description": "For an explicit comparison to the average of the requested output measure.",
            "properties": {
                "column": {
                    "type": "string", "maxLength": _MAX_COLUMN_LABEL,
                    "description": "The unique output label of the measure requested by the user.",
                },
                "comparison": {
                    "type": "string", "enum": ["above_average", "below_average"],
                },
            },
            "required": ["column", "comparison"],
            "additionalProperties": False,
        }
    return _with_query_data_argument(tools, "result_contract", schema)


def _parse_query_statement(sql: str, dialect: str):
    if len(sql) > _MAX_SQL_CHARS:
        return None
    try:
        import sqlglot
    except ImportError:
        return None
    try:
        statements = sqlglot.parse(sql, read=dialect or None, error_level=sqlglot.ErrorLevel.RAISE)
    except (ValueError, RecursionError, sqlglot.errors.SqlglotError):
        return None
    return statements[0] if len(statements) == 1 else None


def _count_star_after_join(sql: str, dialect: str) -> str:
    """Recognize a narrow SQL pattern; absence does not validate the count."""
    select = _parse_query_statement(sql, dialect)
    if select is None:
        return "unknown_sql_shape"
    from sqlglot import exp

    if not isinstance(select, exp.Select):
        return "unknown_sql_shape"
    if select.args.get("joins"):
        for projection in select.expressions:
            node = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(node, exp.Count) and isinstance(node.this, exp.Star):
                return "count_star_after_join"
    return "pattern_not_detected"


def inspect_query_grain(frame: Any, sql: str, dialect: str, declared: object) -> dict | None:
    """Check a model-declared output grain, never the answer's semantic correctness."""
    if not isinstance(declared, dict) or declared.keys() - {"kind", "key_columns"}:
        return None
    kind = declared.get("kind")
    if kind == "count_entities":
        return {"kind": kind, "status": _count_star_after_join(sql, dialect)}
    if kind != "one_row_per_entity":
        return None
    keys = declared.get("key_columns")
    if not isinstance(keys, list) or not 1 <= len(keys) <= _MAX_KEY_COLUMNS:
        return None
    if not all(isinstance(key, str) and key.strip() and len(key) <= _MAX_COLUMN_LABEL for key in keys):
        return None
    if len(set(keys)) != len(keys):
        return None
    result = {"kind": kind, "status": "key_unavailable_or_ambiguous"}
    if any(sum(isinstance(label, str) and label == key for label in frame.columns) != 1 for key in keys):
        return result
    if len(frame) > _MAX_CHECK_ROWS:
        return {**result, "status": "row_budget_exceeded"}
    try:
        non_null_keys = frame.loc[:, keys].dropna()
        duplicates = int(non_null_keys.duplicated(keep=False).sum())
    except (TypeError, ValueError):
        return {**result, "status": "unsupported_key_type"}
    return {
        "kind": kind,
        "status": "checked_returned_rows",
        "null_key_rows": len(frame) - len(non_null_keys),
        "rows_with_repeated_keys": duplicates,
    }


def _valid_output_name(name: object) -> bool:
    return isinstance(name, str) and bool(name.strip()) and len(name) <= _MAX_COLUMN_LABEL


def _review_columns(labels, expected: list[str], *, ordered: bool) -> dict:
    if len(labels) != len(expected):
        status = "column_count_mismatch"
    else:
        actual = [label if isinstance(label, str) else None for label in labels]
        if Counter(actual) != Counter(expected):
            status = "column_names_mismatch"
        elif ordered and actual != expected:
            status = "column_order_mismatch"
        else:
            return {"status": "matched"}
    return {
        "status": status,
        "expected_count": len(expected),
        "actual_count": len(labels),
        "actual_columns": [str(label)[:_MAX_COLUMN_LABEL] for label in labels[:_MAX_COLUMNS]],
    }


def _resolve_order_label(expression, labels: list[str | None], projections: list, dialect: str) -> str | None:
    """Resolve a simple sort key to a unique output label, or abstain."""
    from sqlglot import exp

    if (
        isinstance(expression, exp.Literal) and dialect in _ORDINAL_ORDER_DIALECTS
        and len(expression.this) <= 4 and expression.is_int
    ):
        index = int(expression.this) - 1
        if 0 <= index < len(labels):
            label = labels[index]
            return label if isinstance(label, str) and labels.count(label) == 1 else None
        return None
    if not isinstance(expression, exp.Column) or expression.is_star:
        return None

    if not (expression.table or expression.db or expression.catalog):
        name = expression.name
        # SQLite and DuckDB fold ASCII identifier case, including quoted identifiers.
        fold_case = dialect in {"sqlite", "duckdb"} and name.isascii()
        matches = [label for label in labels if isinstance(label, str) and (
            label == name or (fold_case and label.isascii() and label.lower() == name.lower())
        )]
        if matches:
            return matches[0] if len(matches) == 1 else None

    # A qualified source column can match an explicitly projected alias. Star expansion
    # or a differently qualified expression does not prove such a correspondence.
    if len(projections) == len(labels) and not any(item.is_star for item in projections):
        matches = []
        for label, projection in zip(labels, projections):
            value = projection.this if isinstance(projection, exp.Alias) else projection
            if value == expression and isinstance(label, str) and labels.count(label) == 1:
                matches.append(label)
        if len(matches) == 1:
            return matches[0]
    return None


def _observed_tie_rows(frame: Any, statement, names: list[str]) -> int:
    """Count repeated returned sort tuples, not hypothesized ties after rounding."""
    if not 2 <= len(frame) <= _MAX_CHECK_ROWS:
        return 0
    if any(statement.args.get(key) is not None for key in ("limit", "offset")):
        return 0  # Trailing keys can affect page or top-N membership.
    distinct = statement.args.get("distinct")
    if distinct is not None and distinct.args.get("on"):
        return 0  # DISTINCT ON may use ordering to choose rows.
    try:
        return int(frame.loc[:, names].duplicated(keep=False).sum())
    except (TypeError, ValueError):
        return 0


def _review_order_by(labels, statement, dialect: str, expected: list[dict], *, tie_frame=None) -> dict:
    if statement is None:
        return {"status": "unknown_sql_shape"}
    from sqlglot import exp

    if not isinstance(statement, (exp.Select, exp.SetOperation)):
        return {"status": "unknown_sql_shape"}
    order = statement.args.get("order")
    if order is None:
        return {"status": "missing_order_by"}
    if len(order.expressions) < len(expected):
        return {"status": "missing_sort_keys", "actual_key_count": len(order.expressions)}
    if len(labels) > _MAX_ORDER_RESULT_COLUMNS:
        return {"status": "unknown_sort_key"}
    labels = [label if isinstance(label, str) else None for label in labels]
    projections = statement.expressions if isinstance(statement, exp.Select) else []
    for position, (item, requirement) in enumerate(zip(order.expressions, expected), 1):
        if not isinstance(item, exp.Ordered):
            return {"status": "unknown_sort_key", "position": position}
        label = _resolve_order_label(item.this, labels, projections, dialect)
        if label is None:
            return {"status": "unknown_sort_key", "position": position}
        direction = "desc" if item.args.get("desc") is True else "asc"
        if label != requirement["column"] or direction != requirement["direction"]:
            return {
                "status": "sort_key_mismatch", "position": position,
                "actual_column": label[:_MAX_COLUMN_LABEL], "actual_direction": direction,
            }
    if (
        tie_frame is not None and dialect in {"sqlite", "duckdb"}
        and isinstance(statement, exp.Select) and len(order.expressions) > len(expected)
    ):
        tied = _observed_tie_rows(tie_frame, statement, [entry["column"] for entry in expected])
        if tied:
            return {"status": "extra_tie_break_observed", "tie_rows": tied}
    return {"status": "matched"}


def _review_metric_filter(labels, statement, dialect: str, spec: dict) -> dict:
    if statement is None or dialect not in {"sqlite", "duckdb"}:
        return {"status": "unknown_metric_binding"}
    from sqlglot import exp

    if (
        not isinstance(statement, exp.Select) or len(labels) != len(statement.expressions)
        or len(labels) > _MAX_ORDER_RESULT_COLUMNS or any(item.is_star for item in statement.expressions)
    ):
        return {"status": "unknown_metric_binding"}
    matches = [index for index, label in enumerate(labels) if isinstance(label, str) and label == spec["column"]]
    if len(matches) != 1:
        return {"status": "unknown_metric_binding"}
    retained_position = None
    if "retained_average" in spec:
        averages = [
            index for index, label in enumerate(labels)
            if isinstance(label, str) and label == spec["retained_average"]
        ]
        if len(averages) != 1:
            return {"status": "unknown_average_population"}
        retained_position = averages[0]

    from .metric_binding import review_average_filter

    status = review_average_filter(
        statement, matches[0], spec["comparison"], retained_average_position=retained_position,
    )
    return {"status": status}


def _review_elapsed_time(frame: Any, column: str) -> dict:
    """Check the sign of a declared elapsed measure on the returned numeric rows."""
    if len(frame) > _MAX_CHECK_ROWS:
        return {"status": "row_budget_exceeded"}
    unknown = {"status": "unknown_elapsed_time"}
    if len(frame.columns) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    matches = [index for index, label in enumerate(frame.columns) if isinstance(label, str) and label == column]
    if len(matches) != 1:
        return unknown
    import pandas as pd

    values = frame.iloc[:, matches[0]]
    is_num = (
        getattr(values.dtype, "kind", None) in ("i", "u", "f")
        or (pd.api.types.is_numeric_dtype(values.dtype) and not pd.api.types.is_bool_dtype(values.dtype))
    )
    if not is_num:
        return unknown
    from data.sources._utils import to_float_series
    values = to_float_series(values.dropna()).dropna()
    if values.empty:
        return unknown
    negative = int(values.lt(0).sum())
    return {
        "status": "negative_elapsed_time" if negative else "checked_elapsed_time",
        "values_checked": len(values),
        "negative_rows": negative,
    }


def _review_boolean_columns(frame: Any, columns: list[str], dialect: str) -> dict:
    """Distinguish native booleans and SQL 0/1 flags from quoted boolean text."""
    unknown = {"status": "unknown_boolean_encoding"}
    if dialect not in {"sqlite", "duckdb"} or len(frame.columns) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    if len(frame) > _MAX_CHECK_ROWS:
        return {"status": "row_budget_exceeded"}
    unresolved = False
    checked = 0
    text_values = 0
    for column in columns:
        matches = [i for i, label in enumerate(frame.columns) if isinstance(label, str) and label == column]
        if len(matches) != 1:
            unresolved = True
            continue
        import pandas as pd

        values = frame.iloc[:, matches[0]].dropna()
        if values.empty:
            unresolved = True
        elif pd.api.types.is_bool_dtype(values.dtype):
            checked += len(values)
        else:
            for value in values:
                if isinstance(value, str) and value.strip().casefold() in {"true", "false"}:
                    text_values += 1
                    checked += 1
                elif isinstance(value, (Real, Decimal)) and not isinstance(value, bool) and value in (0, 1):
                    checked += 1
                else:
                    unresolved = True
    if text_values:
        return {"status": "boolean_as_text", "values_checked": checked, "text_values": text_values}
    if not unresolved and checked:
        return {"status": "boolean_encoding_checked", "values_checked": checked, "text_values": 0}
    return unknown


def _review_identifiers(labels, statement, dialect: str, spec: dict) -> dict:
    """Detect trimming of declared identifier outputs, not join operands or payloads."""
    unknown = {"status": "unknown_identifier_expression"}
    if statement is None or dialect not in {"sqlite", "duckdb"}:
        return unknown
    from sqlglot import exp

    if not isinstance(statement, exp.Select) or len(labels) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    projections = statement.expressions
    if len(labels) != len(projections) or any(item.is_star for item in projections):
        return unknown

    unresolved = False
    for role, names in spec.items():
        for name in names:
            positions = [i for i, label in enumerate(labels) if isinstance(label, str) and label == name]
            if len(positions) != 1:
                unresolved = True
                continue
            expr = projections[positions[0]]
            while isinstance(expr, (exp.Alias, exp.Paren)):
                expr = expr.this
            if role == "object_keys":
                is_keyed_aggregate = isinstance(expr, exp.JSONObjectAgg) or (
                    isinstance(expr, exp.Anonymous) and expr.name.casefold() == "json_group_object"
                )
                if not is_keyed_aggregate or len(expr.expressions) != 2:
                    unresolved = True
                    continue
                expr = expr.expressions[0]
                while isinstance(expr, exp.Paren):
                    expr = expr.this
            if isinstance(expr, exp.Trim):
                return {"status": "identifier_trimmed"}
            if not isinstance(expr, exp.Column):
                unresolved = True
    return unknown if unresolved else {"status": "pattern_not_detected"}


def _validate_identifiers(declared: object) -> dict | None:
    if not isinstance(declared, dict) or not declared or declared.keys() - {"values", "object_keys"}:
        return None
    spec = {}
    seen = set()
    for role, names in declared.items():
        if not isinstance(names, list) or not 1 <= len(names) <= _MAX_KEY_COLUMNS:
            return None
        for name in names:
            if not _valid_output_name(name) or name.casefold() in seen:
                return None
            seen.add(name.casefold())
        spec[role] = list(names)
    return spec


def _review_entity_averages(labels, statement, dialect: str, names: list[str]) -> dict:
    unknown = {"status": "unknown_entity_average"}
    if statement is None or dialect not in {"sqlite", "duckdb"} or len(labels) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    from sqlglot import exp

    if not isinstance(statement, exp.Select) or len(statement.expressions) != len(labels):
        return unknown
    if any(projection.is_star for projection in statement.expressions):
        return unknown
    positions = []
    for name in names:
        matches = [index for index, label in enumerate(labels) if isinstance(label, str) and label == name]
        if len(matches) != 1:
            return unknown
        positions.append(matches[0])
    from .metric_binding import review_entity_average_inputs

    return {"status": review_entity_average_inputs(statement, positions)}


def _review_elapsed_horizon(statement, dialect: str) -> dict:
    if statement is None or dialect not in {"sqlite", "duckdb"}:
        return {"status": "unknown_elapsed_horizon"}
    from sqlglot import exp

    if not isinstance(statement, exp.Query):
        return {"status": "unknown_elapsed_horizon"}
    count = sum(isinstance(window.this, (exp.Lag, exp.Lead)) for window in statement.find_all(exp.Window))
    return {
        "status": "row_offset_window_observed" if count else "row_offset_window_not_detected",
        "row_offset_windows": count,
    }


def _review_partition_rank(labels, statement, dialect: str, name: str, columns: dict | None) -> dict:
    unknown = {"status": "unknown_partition_rank"}
    if len(labels) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    matches = [i for i, label in enumerate(labels) if isinstance(label, str) and label == name]
    if not matches and columns:
        other_columns = [label for label in columns["names"] if label != name]
        if len(other_columns) == len(labels) and Counter(other_columns) == Counter(labels):
            return {"status": "rank_column_missing"}
    if len(matches) != 1 or statement is None or dialect not in {"sqlite", "duckdb"}:
        return unknown
    from sqlglot import exp

    if not isinstance(statement, exp.Select) or len(labels) != len(statement.expressions):
        return unknown
    if any(projection.is_star for projection in statement.expressions):
        return unknown
    from .metric_binding import review_partition_rank_window

    return {"status": review_partition_rank_window(statement, matches[0])}


def _review_population_coverage(labels, statement, dialect: str, name: str) -> dict:
    if len(labels) > _MAX_ORDER_RESULT_COLUMNS or sum(
        isinstance(label, str) and label == name for label in labels
    ) != 1:
        return {"status": "population_key_unresolved"}
    if statement is None or dialect not in {"sqlite", "duckdb"}:
        return {"status": "unknown_population_review"}
    from .coverage_review import review_population_join

    status = review_population_join(statement, dialect, name)
    return {"status": status or "population_join_risk_not_detected"}


def _review_metric_scope(labels, statement, dialect: str, spec: dict) -> dict:
    unknown = {"status": "unknown_metric_scope"}
    if statement is None or dialect not in {"sqlite", "duckdb"} or len(labels) > _MAX_ORDER_RESULT_COLUMNS:
        return unknown
    from sqlglot import exp

    if not isinstance(statement, exp.Select) or len(statement.expressions) != len(labels):
        return unknown
    positions = []
    for name in (spec["average"], *spec["counts"]):
        matches = [i for i, label in enumerate(labels) if isinstance(label, str) and label == name]
        if len(matches) != 1:
            return unknown
        positions.append(matches[0])
    from .metric_scope_review import review_conditional_count_input

    outcomes = [review_conditional_count_input(statement, positions[0], pos) for pos in positions[1:]]
    shared = outcomes.count("shared_metric_input_observed")
    checked = len(outcomes) - outcomes.count("unknown_metric_scope")
    if shared:
        return {"status": "shared_metric_input_observed", "shared_counts": shared, "checked_counts": checked}
    if checked != len(outcomes):
        return unknown
    return {"status": "shared_metric_input_not_detected", "shared_counts": 0, "checked_counts": checked}


def validate_query_output_contract(
    declared: object, *, check_metric_binding: bool = False, review_check: str = "",
) -> dict | None:
    """Copy a bounded, valid output contract without inspecting SQL or data."""
    allowed = {"columns", "order_by"}
    if check_metric_binding:
        allowed.update((
            "metric_filter", "elapsed_time", "identifiers", "boolean_columns", "entity_averages",
            "elapsed_horizon", "partition_rank",
        ))
        if review_check == "population_coverage":
            allowed.add("population_key")
        if review_check == "metric_scope":
            allowed.add("metric_scope")
    if not isinstance(declared, dict) or not declared or declared.keys() - allowed:
        return None
    result = {}
    if "columns" in declared:
        spec = declared["columns"]
        if not isinstance(spec, dict) or spec.keys() - {"names", "ordered"}:
            return None
        names, ordered = spec.get("names"), spec.get("ordered", False)
        if (
            not isinstance(names, list) or not 1 <= len(names) <= _MAX_COLUMNS
            or not all(_valid_output_name(name) for name in names) or not isinstance(ordered, bool)
        ):
            return None
        result["columns"] = {"names": list(names), "ordered": ordered}
    keys = None
    if "order_by" in declared:
        keys = declared["order_by"]
        if not isinstance(keys, list) or not 1 <= len(keys) <= _MAX_ORDER_KEYS or not all(
            isinstance(key, dict) and key.keys() == {"column", "direction"}
            and _valid_output_name(key["column"]) and key["direction"] in ("asc", "desc")
            for key in keys
        ):
            return None
    metric = None
    if "metric_filter" in declared:
        metric = declared["metric_filter"]
        if (
            not isinstance(metric, dict) or metric.keys() - {"column", "comparison", "retained_average"}
            or not _valid_output_name(metric.get("column"))
            or metric.get("comparison") not in ("above_average", "below_average")
        ):
            return None
        if "retained_average" in metric:
            average = metric["retained_average"]
            if not _valid_output_name(average) or average.casefold() == metric["column"].casefold():
                return None
    if keys is not None:
        result["order_by"] = [dict(key) for key in keys]
    if metric is not None:
        result["metric_filter"] = dict(metric)
    if "elapsed_time" in declared:
        elapsed = declared["elapsed_time"]
        if not isinstance(elapsed, dict) or elapsed.keys() != {"column"} or not _valid_output_name(elapsed["column"]):
            return None
        result["elapsed_time"] = dict(elapsed)
    if "identifiers" in declared:
        identifiers = _validate_identifiers(declared["identifiers"])
        if identifiers is None:
            return None
        result["identifiers"] = identifiers
    for key in ("boolean_columns", "entity_averages"):
        if key not in declared:
            continue
        names = declared[key]
        if (
            not isinstance(names, list) or not 1 <= len(names) <= _MAX_KEY_COLUMNS
            or not all(_valid_output_name(name) for name in names)
            or len({name.casefold() for name in names}) != len(names)
        ):
            return None
        result[key] = list(names)
    if "elapsed_horizon" in declared:
        if declared["elapsed_horizon"] is not True:
            return None
        result["elapsed_horizon"] = True
    if "partition_rank" in declared:
        rank = declared["partition_rank"]
        if not _valid_output_name(rank):
            return None
        if "columns" in result:
            columns = result["columns"]
            names = columns["names"]
            rank = next((name for name in names if name.casefold() == rank.casefold()), rank)
            if rank not in names:
                if columns["ordered"] or len(names) >= _MAX_COLUMNS:
                    return None  # Do not infer where to put an ordered or over-budget column.
                names.append(rank)
        result["partition_rank"] = rank
    if "population_key" in declared:
        name = declared["population_key"]
        if not _valid_output_name(name):
            return None
        result["population_key"] = name
    if "metric_scope" in declared:
        scope = declared["metric_scope"]
        if not isinstance(scope, dict) or scope.keys() != {"average", "counts"}:
            return None
        average, counts = scope["average"], scope["counts"]
        if (
            not _valid_output_name(average) or not isinstance(counts, list) or not 1 <= len(counts) <= 2
            or not all(_valid_output_name(name) for name in counts)
            or len({name.casefold() for name in (average, *counts)}) != 1 + len(counts)
        ):
            return None
        result["metric_scope"] = {"average": average, "counts": list(counts)}
    return result


def inspect_query_output_contract(
    frame: Any, sql: str | None, dialect: str, declared: object, *, check_metric_binding: bool = False,
    review_arithmetic: bool = False, review_order_ties: bool = False, review_check: str = "",
    population_evidence=None, time_evidence=None,
) -> dict | None:
    """Check declared outputs and optional SQL or returned-row observations."""
    check_population = (
        check_metric_binding and review_check == "population_coverage" and population_evidence is not None
    )
    check_time = (
        check_metric_binding and review_check == "time_predicates" and time_evidence is not None
        and dialect in {"sqlite", "duckdb"}
    )
    contract = validate_query_output_contract(
        declared, check_metric_binding=check_metric_binding, review_check=review_check,
    )
    if contract is None:
        if not (check_population or check_time) or declared is not None:
            return None
        contract = {}
        review_arithmetic = False
    result = {}
    if "columns" in contract:
        spec = contract["columns"]
        result["columns"] = _review_columns(frame.columns, spec["names"], ordered=spec["ordered"])
    review_arithmetic = review_arithmetic and check_metric_binding and dialect in {"sqlite", "duckdb"}
    ast_sections = {
        "order_by", "metric_filter", "identifiers", "entity_averages", "elapsed_horizon", "partition_rank",
        "population_key", "metric_scope",
    }
    check_profile = (
        check_metric_binding and review_check == "projection_authority" and dialect in {"sqlite", "duckdb"}
        and "columns" in contract and len(frame) == 1
        and len(frame.columns) < len(contract["columns"]["names"])
    )
    if review_arithmetic or check_population or check_time or check_profile or contract.keys() & ast_sections:
        statement = _parse_query_statement(sql, dialect) if sql is not None else None
        if check_time and statement is not None:
            from .time_predicate_review import review_time_predicates

            result.update(review_time_predicates(statement, dialect, time_evidence))
        if check_profile and statement is not None:
            from .projection_contract_review import is_scalar_profile

            if is_scalar_profile(statement, frame.columns, contract["columns"]["names"]):
                result["columns"]["scalar_profile"] = True
        if review_arithmetic and statement is not None:
            from sqlglot import exp

            if isinstance(statement, exp.Select) and len(statement.expressions) <= _MAX_ORDER_RESULT_COLUMNS:
                from .metric_binding import count_projected_absolute_differences

                count = count_projected_absolute_differences(statement)
                if count:
                    result["arithmetic"] = {"status": "absolute_difference_observed", "absolute_columns": count}
        if "order_by" in contract:
            result["order_by"] = _review_order_by(
                frame.columns, statement, dialect, contract["order_by"],
                tie_frame=frame if check_metric_binding and review_order_ties else None,
            )
        if "metric_filter" in contract:
            result["metric_filter"] = _review_metric_filter(frame.columns, statement, dialect, contract["metric_filter"])
        if "identifiers" in contract:
            result["identifiers"] = _review_identifiers(frame.columns, statement, dialect, contract["identifiers"])
        if "entity_averages" in contract:
            result["entity_averages"] = _review_entity_averages(frame.columns, statement, dialect, contract["entity_averages"])
        if "elapsed_horizon" in contract:
            result["elapsed_horizon"] = _review_elapsed_horizon(statement, dialect)
        if "partition_rank" in contract:
            result["partition_rank"] = _review_partition_rank(
                frame.columns, statement, dialect, contract["partition_rank"], contract.get("columns"),
            )
        if check_population:
            from .coverage_review import review_population_shortfall

            shortfall = review_population_shortfall(statement, dialect, frame, population_evidence)
            if shortfall is not None:
                result["population_review"] = shortfall
        if "population_key" in contract and "population_review" not in result:
            result["population_review"] = _review_population_coverage(
                frame.columns, statement, dialect, contract["population_key"],
            )
        if "metric_scope" in contract:
            result["metric_scope"] = _review_metric_scope(frame.columns, statement, dialect, contract["metric_scope"])
    if "elapsed_time" in contract:
        result["elapsed_time"] = _review_elapsed_time(frame, contract["elapsed_time"]["column"])
    if "boolean_columns" in contract:
        result["boolean_columns"] = _review_boolean_columns(frame, contract["boolean_columns"], dialect)
    return result or None
