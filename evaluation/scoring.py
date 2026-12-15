# -*- coding: utf-8 -*-
"""Benchmark-agnostic scoring primitives.

These are deliberately small and dependency-free so benchmark adapters can
share one definition of "the SQL the agent actually produced" and one
row-set comparison for execution-accuracy scoring.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable

from .types import AgentResult


_FINAL_SQL_FENCED = re.compile(
    r"FINAL_SQL:\s*```(?:sql)?\s*(.*?)```", re.IGNORECASE | re.DOTALL
)
_FINAL_SQL_BARE = re.compile(r"FINAL_SQL:\s*(.+)", re.IGNORECASE | re.DOTALL)


def extract_declared_final_sql(answer: str) -> str:
    """Return only the explicitly declared FINAL_SQL, without trace fallback."""

    match = _FINAL_SQL_FENCED.search(answer or "")
    if match:
        return _clean_sql_text(match.group(1))

    match = _FINAL_SQL_BARE.search(answer or "")
    if match:
        return _clean_sql_text(match.group(1))
    return ""


def extract_final_sql(result: AgentResult) -> str:
    """Return the SQL a benchmark should score.

    Priority is fixed and contains no oracle:

    1. an explicit ``FINAL_SQL:`` block in the final answer;
    2. the last successful SELECT/CTE actually executed by the agent;
    3. empty string.
    """

    declared = extract_declared_final_sql(result.final_answer or "")
    if declared:
        return declared

    for execution in reversed(result.sql_executions):
        sql = _clean_sql_text(execution.sql)
        if execution.ok and sql.lower().startswith(("select", "with")):
            return sql
    return ""


def sql_execution_key(sql: str) -> str:
    """Normalize insignificant formatting for execution-identity checks."""

    return re.sub(r"\s+", " ", _clean_sql_text(sql)).strip().rstrip(";")


def sql_was_executed(sql: str, executions: Iterable[Any]) -> bool:
    """Whether exactly this SQL (apart from formatting) executed successfully."""

    key = sql_execution_key(sql)
    return bool(key) and any(
        bool(getattr(execution, "ok", False))
        and sql_execution_key(str(getattr(execution, "sql", ""))) == key
        for execution in executions
    )


def final_sql_execution_status(answer: str, executions: Iterable[Any]) -> str:
    """Describe declared-FINAL_SQL compliance without consulting gold SQL."""

    declared = extract_declared_final_sql(answer)
    if not declared:
        return "missing"
    if re.search(r"\b(?:sqlite_(?:temp_)?master|pragma|information_schema)\b", declared, re.IGNORECASE):
        return "schema_introspection"
    if not sql_was_executed(declared, executions):
        return "unexecuted"
    return "executed"


def _clean_sql_text(raw: str) -> str:
    """Strip markdown wrappers and trailing audit annotations from SQL."""

    text = str(raw or "").strip()

    # The agent's numeric-provenance gate may append a warning after the SQL,
    # e.g. "--- Numeric provenance check: ...". It is not SQL.
    lower = text.lower()
    for marker in ("numeric provenance check", "⚠️ numeric provenance"):
        index = lower.find(marker)
        if index != -1:
            text = text[:index].rstrip()
            lower = text.lower()

    # Cut a trailing markdown separator line or inline separator.
    text = re.split(r"\n\s*---\s*(?:\n|$)", text, maxsplit=1)[0].strip()
    text = re.split(r"\s---(?:\s|$)", text, maxsplit=1)[0].strip()

    if text.startswith("```"):
        text = text[3:].strip()
        if text.lower().startswith("sql"):
            text = text[3:].strip()
        if text.endswith("```"):
            text = text[:-3].strip()
    if len(text) >= 2 and text[0] == "`" and text[-1] == "`":
        text = text[1:-1].strip()
    return text


def same_rows(
    predicted: Iterable[Iterable[Any]],
    gold: Iterable[Iterable[Any]],
) -> bool:
    """Compare result sets the way BIRD's official EX does.

    Row order and duplicate rows are ignored; column order matters.
    """

    predicted_set = {_normalize_row(row) for row in predicted}
    gold_set = {_normalize_row(row) for row in gold}
    return predicted_set == gold_set


# ---------------------------------------------------------------------------
# Non-scoring diff diagnosis (opt-in, versioned)
# ---------------------------------------------------------------------------

DIFF_DIAGNOSIS_VERSION = 1


def diff_result_sets(
    predicted: Iterable[Iterable[Any]],
    gold: Iterable[Iterable[Any]],
) -> dict[str, Any]:
    """Classify how two result sets differ, without changing any score.

    Returns a dict with ``version`` and ``diff_type``. The caller stores it in
    ``score.detail.diff_diagnosis`` only when ``EvalConfig.diff_diagnosis`` is
    enabled. The score itself is always computed by the original ``same_rows``.

    No gold values, SQL, or prompt text are included in the output.
    """

    pred = [_normalize_row(row) for row in predicted]
    ref = [_normalize_row(row) for row in gold]

    result: dict[str, Any] = {"version": DIFF_DIAGNOSIS_VERSION}

    if len(pred) == len(ref) and pred == ref:
        result["diff_type"] = "identical"
        return result

    pred_cols = len(pred[0]) if pred else 0
    ref_cols = len(ref[0]) if ref else 0
    result["pred_rows"] = len(pred)
    result["gold_rows"] = len(ref)
    result["pred_cols"] = pred_cols
    result["gold_cols"] = ref_cols

    if pred_cols != ref_cols:
        result["diff_type"] = "column_count"
        return result

    if len(pred) != len(ref):
        result["diff_type"] = "row_count"
        return result

    # Same shape: check sort order
    if pred != ref and sorted(pred, key=str) == sorted(ref, key=str):
        result["diff_type"] = "sort_order"
        return result

    # Same shape, different content: check value types
    pred_types = {type(cell).__name__ for row in pred for cell in row}
    ref_types = {type(cell).__name__ for row in ref for cell in row}
    if pred_types != ref_types:
        result["diff_type"] = "value_type"
        result["pred_types"] = sorted(pred_types)
        result["gold_types"] = sorted(ref_types)
        return result

    # Check if JSON text columns differ but parse to equivalent structures
    json_text_diff = False
    for p_row, r_row in zip(pred, ref):
        for p_cell, r_cell in zip(p_row, r_row):
            if isinstance(p_cell, str) and isinstance(r_cell, str) and p_cell != r_cell:
                try:
                    import json as _json
                    p_parsed = _json.loads(p_cell)
                    r_parsed = _json.loads(r_cell)
                    if p_parsed == r_parsed:
                        json_text_diff = True
                except (ValueError, TypeError):
                    pass
    if json_text_diff:
        result["diff_type"] = "json_text_equivalent"
        return result

    result["diff_type"] = "value_mismatch"
    return result


def _normalize_row(row: Iterable[Any]) -> tuple[Any, ...]:
    return tuple(_normalize_cell(cell) for cell in row)


def _normalize_cell(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, float):
        if value != value:  # NaN
            return "<nan>"
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    try:
        hash(value)
    except TypeError:
        return str(value)
    return value
