# -*- coding: utf-8 -*-
"""BIRD Mini-Dev adapter: load questions and score execution accuracy."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

from ..scoring import (
    diff_result_sets,
    extract_final_sql,
    final_sql_execution_status,
    same_rows,
    sql_was_executed,
)
from ..types import DataSpec, EvalCase, GoldAnswer, Score


BIRD_ANSWER_INSTRUCTION = (
    "\n\nUse the connected SQLite database to answer and do not ask clarifying "
    "questions. Follow the FINAL_SQL output contract and end with exactly one "
    "line: FINAL_SQL: <the single SQL query that directly answers the question>."
)


BIRD_SYSTEM_PROTOCOL = (
    "EVALUATION OUTPUT CONTRACT — FINAL_SQL:\n"
    "Return one data-answer SELECT/CTE in FINAL_SQL, never a sqlite_master, "
    "PRAGMA or information_schema query. The SELECT list must contain exactly "
    "the requested columns in the requested order; helper expressions belong in "
    "WHERE/GROUP BY/ORDER BY unless their values are requested. Return an id "
    "only when the question explicitly asks for an ID; when it asks for names "
    "or titles, return those instead. When first/given and last/family names "
    "are requested, return separate columns in the requested order instead of "
    "concatenating them. Do not add display formatting or an "
    "unrequested LIMIT. For percentage/percent questions, compute on the 0-100 "
    "scale by multiplying the ratio by 100; ratio/fraction questions stay on "
    "the 0-1 scale. Execute the exact FINAL_SQL after its latest modification. "
    "Once a successful query returns the requested columns, order and row "
    "grain, finalize that executed SQL instead of rewriting it for presentation."
)


class BirdAdapter:
    """BIRD Mini-Dev (SQLite) loader and execution-accuracy scorer."""

    name = "bird"

    def __init__(
        self,
        data_root: str,
        db_root: str | None = None,
        *,
        timeout: float = 30.0,
        diff_diagnosis: bool = False,
    ) -> None:
        self.data_root = Path(data_root)
        self.db_root = (
            Path(db_root) if db_root else self.data_root / "dev_databases"
        )
        self.timeout = float(timeout)
        self._diff_diagnosis = diff_diagnosis
        self._records_cache: list[dict] | None = None

    def load_cases(
        self,
        *,
        split: str | None = None,
        limit: int | None = None,
    ) -> list[EvalCase]:
        records = list(self._records())
        if split == "stratified":
            records = _stratified_records(records, limit)
            limit = None
        elif split in {"simple", "moderate", "challenging"}:
            records = [
                record for record in records
                if record.get("difficulty") == split
            ]
        if limit is not None:
            records = records[:limit]
        return [self._to_case(record) for record in records]

    def _records(self) -> list[dict]:
        if self._records_cache is None:
            text = self.data_root.read_text(encoding="utf-8")
            if self.data_root.suffix.lower() == ".json":
                payload = json.loads(text)
                if isinstance(payload, dict):
                    payload = (
                        payload.get("data")
                        or payload.get("records")
                        or payload.get("rows")
                        or []
                    )
                self._records_cache = [dict(record) for record in payload]
            else:
                self._records_cache = [
                    json.loads(line)
                    for line in text.splitlines()
                    if line.strip()
                ]
        return self._records_cache

    def _to_case(self, record: dict) -> EvalCase:
        db_id = str(record["db_id"])
        db_path = self.db_root / db_id / f"{db_id}.sqlite"
        evidence = str(record.get("evidence") or "").strip()
        question = str(record["question"]).strip()
        if evidence:
            question = f"{question}\n\nExternal knowledge: {evidence}"
        instruction = BIRD_ANSWER_INSTRUCTION
        return EvalCase(
            case_id=f"bird-{record['question_id']}",
            benchmark=self.name,
            question=question,
            data=DataSpec(kind="sqlite", path=str(db_path)),
            gold=GoldAnswer(
                kind="sql",
                value=str(record["SQL"]),
                db_path=str(db_path),
            ),
            answer_instruction=instruction,
            subset=str(record.get("difficulty") or "unknown"),
            metadata={
                "question_id": record.get("question_id"),
                "db_id": db_id,
                "evidence": evidence,
                "difficulty": record.get("difficulty"),
            },
        )

    def score(self, case: EvalCase, result) -> Score:
        pred_sql = extract_final_sql(result)
        trace_detail = {
            "final_sql_status": final_sql_execution_status(
                result.final_answer, result.sql_executions
            ),
            "selected_sql_executed": sql_was_executed(
                pred_sql, result.sql_executions
            ),
        }
        if not pred_sql:
            return Score(
                case.case_id,
                "ex",
                0.0,
                False,
                {
                    **trace_detail,
                    "reason": "no_sql",
                    "sql_executions": len(result.sql_executions),
                },
            )
        db_path = case.gold.db_path if case.gold else None
        if not db_path:
            return Score(
                case.case_id,
                "ex",
                0.0,
                False,
                {**trace_detail, "reason": "no_db_path"},
            )

        pred_rows, pred_error = self._execute(db_path, pred_sql)
        gold_rows, gold_error = self._execute(db_path, str(case.gold.value))

        if pred_error:
            return Score(
                case.case_id,
                "ex",
                0.0,
                False,
                {
                    **trace_detail,
                    "reason": "pred_error",
                    "error": pred_error,
                    "pred_sql": pred_sql,
                },
            )
        if gold_error:
            return Score(
                case.case_id,
                "ex",
                0.0,
                False,
                {**trace_detail, "reason": "gold_error", "error": gold_error},
            )

        correct = same_rows(pred_rows, gold_rows)
        detail = {
            **trace_detail,
            "pred_sql": pred_sql,
            "pred_rows": len(pred_rows),
            "gold_rows": len(gold_rows),
            "db_id": (case.metadata or {}).get("db_id"),
        }
        # Non-scoring diff diagnosis: opt-in via EvalConfig.diff_diagnosis.
        # Never changes the score; only adds a versioned classification.
        if not correct and getattr(self, "_diff_diagnosis", False):
            detail["diff_diagnosis"] = diff_result_sets(pred_rows, gold_rows)
        return Score(
            case.case_id,
            "ex",
            1.0 if correct else 0.0,
            correct,
            detail,
        )

    def _execute(self, db_path: str, sql: str) -> tuple[list[tuple], str]:
        try:
            uri = Path(db_path).resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
        except Exception as exc:
            return [], f"connect error: {exc}"
        deadline = time.monotonic() + self.timeout
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 100_000
        )
        try:
            return list(conn.execute(sql).fetchall()), ""
        except Exception as exc:
            return [], f"SQL Error: {exc}"
        finally:
            conn.close()

    def manifest(self) -> dict:
        return {
            "benchmark": self.name,
            "data_root": str(self.data_root),
            "db_root": str(self.db_root),
            "cases": len(self._records()),
        }


def _stratified_records(
    records: list[dict], limit: int | None
) -> list[dict]:
    """Select a deterministic, difficulty-balanced slice of BIRD records."""

    if not limit or limit <= 0:
        return records
    groups: dict[str, list[dict]] = {
        "simple": [],
        "moderate": [],
        "challenging": [],
    }
    others: list[dict] = []
    for record in records:
        difficulty = str(record.get("difficulty") or "")
        if difficulty in groups:
            groups[difficulty].append(record)
        else:
            others.append(record)

    order = ["simple", "moderate", "challenging"]
    base, remainder = divmod(limit, len(order))
    quotas = {name: base for name in order}
    for index in range(remainder):
        quotas[order[index % len(order)]] += 1

    selected: list[dict] = []
    for name in order:
        selected.extend(_round_robin_by_db(groups[name], quotas[name]))
    selected_ids = {id(record) for record in selected}

    if len(selected) < limit:
        for record in [*others, *records]:
            if id(record) in selected_ids:
                continue
            selected.append(record)
            selected_ids.add(id(record))
            if len(selected) >= limit:
                break

    return [record for record in records if id(record) in selected_ids]


def _round_robin_by_db(records: list[dict], quota: int) -> list[dict]:
    """Pick up to ``quota`` records while spreading across database ids."""

    if quota <= 0:
        return []
    buckets: dict[str, list[dict]] = {}
    for record in records:
        db_id = str(record.get("db_id") or "unknown")
        buckets.setdefault(db_id, []).append(record)

    selected: list[dict] = []
    order = sorted(buckets)
    while len(selected) < quota:
        progressed = False
        for db_id in order:
            bucket = buckets[db_id]
            if bucket and len(selected) < quota:
                selected.append(bucket.pop(0))
                progressed = True
        if not progressed:
            break
    return selected
