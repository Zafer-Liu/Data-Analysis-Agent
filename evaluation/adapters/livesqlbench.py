# -*- coding: utf-8 -*-
"""LiveSQLBench-Base-Lite-SQLite: load public tasks and score against separate GT."""

from __future__ import annotations

import csv
import json
import logging
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from ..config import LIVESQLBENCH_KNOWLEDGE_MODES, TASK_CATEGORIES
from ..kb_seed import SEEDED_MODES, SeededKnowledge, parse_children, seed_database, search_as_product
from ..scoring import diff_result_sets
from ..types import AgentResult, DataSpec, EvalCase, GoldAnswer, Score
from .livesqlbench_scoring import (
    DEFAULT_STATEMENT_TIMEOUT,
    DEFAULT_TEST_TIMEOUT,
    evaluate_instance,
    execute_queries,
    get_connection_for_phase,
)

BENCHMARK = "livesqlbench"
TASK_FILE = "livesqlbench_data_sqlite.jsonl"
DEV_DATABASES = ("alien", "crypto", "disaster", "insider", "news", "solar")
SPLITS = ("all", "dev", "heldout")
SUCCESS_METRIC = "success"
UNSCORED_METRIC = "unscored"
log = logging.getLogger(__name__)

_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_FINAL_SQL = re.compile(
    r"^[ \t]*FINAL_SQL:[ \t]*\n[ \t]*```sqlite[ \t]*\n(.*?)^[ \t]*```[ \t]*$",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_LEADING_COMMENTS = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*", re.DOTALL)
_INTROSPECTION = re.compile(r"\b(?:sqlite_(?:temp_)?master|sqlite_schema|information_schema)\b", re.I)

_ANSWER_CONTRACT = """LIVESQLBENCH TASK CONTRACT
Do not ask clarifying questions. The connected database is read-only; explore it with SELECT queries only.
Finish with one declaration in this format:
FINAL_SQL:
```sqlite
<complete answer SQL>;
```
For a read-only task, execute the single data-answer SELECT/CTE with query_data before declaring it. Preserve the requested columns and row order. For a task that changes data or schema or needs multiple statements, declare the required statements in execution order, separated by semicolons. Do not try to execute the mutations with tools. The evaluator runs your answer on a fresh copy of the same database; don't rely on changes made during exploration."""


def protocol_for(knowledge_mode: str) -> str:
    if knowledge_mode == "provided":
        knowledge = "Use the supplied schema, column meanings, and knowledge definitions to answer the User Task."
    else:
        knowledge = "Use get_schema/get_table_detail for column meanings and any retrieved business definitions for formulas."
        if knowledge_mode == "kb-tool":
            knowledge += " Use query_knowledge for focused follow-up lookups, including entries named under Depends on."
    return _ANSWER_CONTRACT + "\n" + knowledge


def classify_final_sql(
    answer: str, executions: Iterable[Any], *, declared: bool = False,
) -> tuple[list[str], str]:
    """Check the submission without using gold or falling back to exploration SQL."""

    blocks = _FINAL_SQL.findall((answer or "").replace("\r\n", "\n"))
    if len(blocks) != 1:
        return [], "format_error" if "FINAL_SQL:" in (answer or "").upper() else "missing"
    # The official post-processor splits on every semicolon. A semicolon within
    # a quoted string or trigger body has the same limitation here.
    statements = [
        part.strip() + ";" for part in blocks[0].split(";")
        if _LEADING_COMMENTS.sub("", part).strip()
    ]
    if not statements:
        return [], "format_error"
    if declared or len(statements) != 1:
        return statements, "declared"
    statement = statements[0].removesuffix(";").strip()
    head = _LEADING_COMMENTS.sub("", statement)
    if _INTROSPECTION.search(head) or re.match(r"PRAGMA\b", head, re.I):
        return statements, "schema_introspection"
    if not re.match(r"(?:SELECT|WITH)\b", head, re.I):
        return statements, "declared"
    ran = any(
        execution.ok and execution.sql.strip().removesuffix(";").strip() == statement
        for execution in executions
    )
    return statements, "executed" if ran else "unexecuted"


def _read_jsonl(path: Path) -> list[dict]:
    records = []
    with path.open(encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError(f"{path.name}:{line_number} must be a JSON object")
            records.append(row)
    return records


def _name(value: object, field: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"invalid LiveSQLBench {field}")
    return value


def _statements(value: Any, *, allow_blank_entries: bool = False) -> list[str]:
    # Unlike generated answers, official GT fields are already split into SQLs.
    if value is None or value == "":
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or any(
        not isinstance(sql, str) or (not allow_blank_entries and not sql.strip())
        for sql in value
    ):
        raise ValueError("expected a SQL or test-code string or a list of them")
    return value


def _index_tasks(path: Path) -> dict[str, dict]:
    out = {}
    seen = set()
    for row in _read_jsonl(path):
        identifier = _name(row.get("instance_id"), "instance_id")
        if identifier.casefold() in seen:
            raise ValueError(f"duplicate LiveSQLBench instance_id {identifier!r} in {path.name}")
        seen.add(identifier.casefold())
        out[identifier] = row
    return out


def _load_tasks(task_file: Path, gt_file: Path | None) -> list[dict]:
    public = _index_tasks(task_file)
    gt = _index_tasks(gt_file) if gt_file is not None else {}
    if set(gt) - set(public):
        raise ValueError("GT contains IDs absent from the SQLite task index; check the dataset version")
    tasks = []
    for identifier, row in public.items():
        private = gt.get(identifier, {})
        database = _name(row.get("selected_database"), "selected_database")
        if private.get("selected_database", database) != database:
            raise ValueError(f"{identifier}: GT database does not match the public task")
        category = row.get("category")
        if category not in TASK_CATEGORIES[1:]:
            raise ValueError(f"{identifier}: invalid task category")
        query = row.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError(f"{identifier}: missing public question")
        # Do not let GT or a previously generated field replace model-facing text.
        conditions = row.get("conditions") or {}
        if not isinstance(conditions, dict):
            raise ValueError(f"{identifier}: conditions must be an object")
        tasks.append({
            "instance_id": identifier,
            "database": database,
            "query": query.strip(),
            "category": category,
            "difficulty": str(row.get("difficulty_tier") or "unknown"),
            "preprocess_sql": _statements(row.get("preprocess_sql")),
            "cleanup": _statements(
                private.get("clean_up_sql") or private.get("clean_up_sqls")
                or row.get("clean_up_sql") or row.get("clean_up_sqls")
            ),
            "conditions": conditions,
            # The official loader preserves the solution list verbatim, including
            # explicit no-op entries. An absent field or empty list is still no GT.
            "sol_sql": _statements(private.get("sol_sql"), allow_blank_entries=True),
            "test_cases": _statements(private.get("test_cases")),
            "external_knowledge": private.get("external_knowledge"),
        })
    return tasks


@dataclass
class _Database:
    template: Path
    schema: str
    meanings: dict[str, str]
    knowledge: list[dict]

    def provided_question(self, query: str) -> str:
        visible = [
            {key: row[key] for key in ("id", "knowledge", "description", "definition") if key in row}
            for row in {row["knowledge"]: row for row in self.knowledge}.values()
        ]
        return (
            f"# Database Schema:\n{self.schema}\n\n"
            f"# Column Meanings:\n{json.dumps(self.meanings, indent=2)}\n\n"
            f"# External Knowledge:\n{json.dumps(visible, indent=2)}\n\n"
            f"# User Task:\n{query}"
        )

    def knowledge_ids(self, names: Iterable[str]) -> set[int]:
        by_name = {row["knowledge"].strip().casefold(): int(row["id"]) for row in self.knowledge}
        return {by_name[name.strip().casefold()] for name in names if name.strip().casefold() in by_name}

    def needed_ids(self, references) -> list[int]:
        if not isinstance(references, list):
            return []
        by_id = {int(row["id"]): row for row in self.knowledge}
        pending = []
        for item in references:
            if isinstance(item, dict):
                item = item.get("id", item.get("knowledge"))
            if type(item) is int or isinstance(item, str) and item.isdecimal():
                pending.append(int(item))
            elif isinstance(item, str):
                pending.extend(self.knowledge_ids([item]))
        needed = set()
        while pending:
            identifier = pending.pop()
            if identifier in needed or identifier not in by_id:
                continue
            needed.add(identifier)
            pending.extend(parse_children(by_id[identifier].get("children_knowledge")))
        return sorted(needed)


def _load_database(root: Path, name: str) -> _Database:
    def file(suffix: str) -> Path:
        path = (root / name / f"{name}_{suffix}").resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError(f"{name}: dataset sidecar points outside the data directory")
        return path

    meanings = json.loads(file("column_meaning_base.json").read_text(encoding="utf-8-sig"))
    knowledge = _read_jsonl(file("kb.jsonl"))
    for item in knowledge:
        if not isinstance(item.get("knowledge"), str) or not item["knowledge"].strip():
            raise ValueError(f"{name}: knowledge item has no name")
        item["id"] = int(item["id"])
    return _Database(
        template=file("template.sqlite"),
        schema=file("schema.txt").read_text(encoding="utf-8-sig"),
        meanings={key.casefold(): str(value) for key, value in meanings.items()},
        knowledge=knowledge,
    )


def _write_descriptions(db: _Database, name: str, target: Path) -> dict:
    """Use SQLite's real table/column names for the existing description loader."""

    with closing(sqlite3.connect(db.template.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT GLOB 'sqlite_*' ORDER BY name"
        ).fetchall()
        columns = {
            table: [col for col, in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))]
            for table, in tables
        }
    target.mkdir(parents=True, exist_ok=True)
    matched = set()
    for table, cols in columns.items():
        if not _NAME.fullmatch(table):
            continue
        with (target / f"{table}.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(["original_column_name", "column_description"])
            for column in cols:
                key = f"{name}|{table}|{column}".casefold()
                if key in db.meanings:
                    writer.writerow([column, db.meanings[key]])
                    matched.add(key)
    return {
        "tables": len(tables),
        "columns": sum(map(len, columns.values())),
        "described_columns": len(matched),
        "unmatched_column_meanings": sorted(db.meanings.keys() - matched),
        "knowledge_items": len(db.knowledge),
    }


class LiveSQLBenchAdapter:
    name = BENCHMARK

    def __init__(
        self, data_root: str | Path, *, work_dir: str | Path,
        gt_file: str | Path | None = None, knowledge_mode: str = "provided",
        category: str = "all", embed_mode: str = "hash", allow_test_code: bool = False,
        sql_only: bool = False, statement_timeout: float = DEFAULT_STATEMENT_TIMEOUT,
        test_timeout: float = DEFAULT_TEST_TIMEOUT, diff_diagnosis: bool = False,
    ) -> None:
        if knowledge_mode not in LIVESQLBENCH_KNOWLEDGE_MODES or category not in TASK_CATEGORIES:
            raise ValueError("invalid LiveSQLBench knowledge mode or category")
        if sql_only and (not gt_file or allow_test_code):
            raise ValueError("SQL-only selection requires GT and cannot allow external test code")
        if statement_timeout <= 0 or test_timeout <= 0:
            raise ValueError("LiveSQLBench timeouts must be positive")
        self.data_root = Path(data_root).resolve()
        self.task_file = self.data_root / TASK_FILE
        self.gt_file = Path(gt_file).resolve() if gt_file else None
        self.work_dir = Path(work_dir).resolve()
        if self.work_dir.is_relative_to(self.data_root):
            raise ValueError("keep LiveSQLBench output outside the dataset directory")
        self.knowledge_mode = knowledge_mode
        self.category = category
        self.embed_mode = embed_mode
        self.allow_test_code = allow_test_code
        self.sql_only = sql_only
        self.statement_timeout = statement_timeout
        self.test_timeout = test_timeout
        self.diff_diagnosis = diff_diagnosis
        self._tasks: list[dict] | None = None
        self._databases: dict[str, _Database] = {}
        self._prepared: dict[str, dict] = {}
        self._seeded: dict[str, SeededKnowledge] = {}
        self._cases: dict[str, EvalCase] = {}
        self._scratch: tempfile.TemporaryDirectory | None = None
        self._case_whitelist: set[str] | None = None

    def _scratch_path(self) -> Path:
        if self._scratch is None:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self._scratch = tempfile.TemporaryDirectory(prefix="livesqlbench-", dir=self.work_dir)
        return Path(self._scratch.name)

    def _selected_tasks(self, split: str | None, limit: int | None) -> list[dict]:
        split = split or "all"
        if split not in SPLITS or limit is not None and limit < 1:
            raise ValueError("use split all/dev/heldout and a positive limit")
        if self._tasks is None:
            self._tasks = _load_tasks(self.task_file, self.gt_file)
        tasks = [
            task for task in self._tasks
            if (self.category == "all" or self.category == task["category"])
            and (split == "all" or (task["database"] in DEV_DATABASES) == (split == "dev"))
            and (not self.sql_only or not task["test_cases"])
            and (self._case_whitelist is None or task["instance_id"] in self._case_whitelist)
        ]
        return tasks[:limit]

    def validate_model_run(self, *, split: str | None, limit: int | None) -> None:
        tasks = self._selected_tasks(split, limit)
        if not tasks:
            raise ValueError("no LiveSQLBench tasks match this selection")
        if self.gt_file and any(not task["sol_sql"] for task in tasks):
            raise ValueError("GT has missing solutions for the selected tasks")
        if not self.allow_test_code and any(task["test_cases"] for task in tasks):
            raise ValueError("selected tasks need external Python tests; use a trusted isolated environment with --allow-test-code, or select tasks without custom tests")

    def _database(self, db_id: str) -> _Database:
        if db_id not in self._databases:
            self._databases[db_id] = _load_database(self.data_root, db_id)
        return self._databases[db_id]

    def prepare(self) -> dict:
        """Generate and count column descriptions for the public set, without GT."""

        if self._tasks is None:
            self._tasks = _load_tasks(self.task_file, self.gt_file)
        for name in sorted({task["database"] for task in self._tasks}):
            if name not in self._prepared:
                self._prepared[name] = _write_descriptions(
                    self._database(name), name, self._scratch_path() / name / "database_description",
                )
        return dict(self._prepared)

    def _seed(self, db_id: str) -> SeededKnowledge:
        if db_id not in self._seeded:
            self._seeded[db_id] = seed_database(
                db_id, self._database(db_id).knowledge, embed_mode=self.embed_mode,
            )
        return self._seeded[db_id]

    def load_cases(self, *, split: str | None = None, limit: int | None = None) -> list[EvalCase]:
        tasks = self._selected_tasks(split, limit)
        self.prepare()
        cases = []
        for task in tasks:
            identifier = task["instance_id"]
            if identifier not in self._cases:
                self._cases[identifier] = self._make_case(task)
            cases.append(self._cases[identifier])
        return cases

    def _make_case(self, task: dict) -> EvalCase:
        db_id, identifier = task["database"], task["instance_id"]
        db = self._database(db_id)
        path = self._scratch_path() / db_id / f"case-{identifier}.sqlite"
        shutil.copyfile(db.template, path)
        if task["preprocess_sql"]:
            with closing(get_connection_for_phase(path, statement_timeout=self.statement_timeout)) as conn:
                _, error, timeout, message = execute_queries(
                    task["preprocess_sql"], path, conn, return_error=True,
                    statement_timeout=self.statement_timeout,
                )
                conn.commit()
            if error or timeout:
                raise ValueError(f"{identifier}: benchmark preprocessing failed: {message}")

        user_id = self._seed(db_id).user_id if self.knowledge_mode in SEEDED_MODES else None
        question = db.provided_question(task["query"]) if self.knowledge_mode == "provided" else task["query"]
        gold = GoldAnswer(
            kind="livesqlbench",
            value={key: task[key] for key in ("sol_sql", "test_cases", "conditions", "cleanup")},
        ) if task["sol_sql"] else None
        return EvalCase(
            case_id=identifier, benchmark=self.name, question=question,
            data=DataSpec(kind="sqlite", path=str(path)), gold=gold,
            subset=f"{task['category']}/{task['difficulty']}",
            metadata={
                "db_id": db_id, "category": task["category"], "difficulty": task["difficulty"],
                "knowledge_mode": self.knowledge_mode, "knowledge_user_id": user_id,
                "answer_contract": "declared" if task["category"] == "Management" else "auto",
                "knowledge_ids": db.needed_ids(task["external_knowledge"]),
            },
        )

    def score(self, case: EvalCase, result: AgentResult) -> Score:
        statements, compliance = classify_final_sql(
            result.final_answer, result.sql_executions,
            declared=case.metadata["answer_contract"] == "declared",
        )
        detail = {
            "final_sql_status": compliance,
            "db_id": case.metadata["db_id"],
            "knowledge": self._knowledge_detail(case, result),
        }
        return self._score_statements(case, statements, detail)

    def score_gold(self, case: EvalCase) -> Score:
        return self._score_statements(case, case.gold.value["sol_sql"] if case.gold else [], {"mode": "gold"})

    def _score_statements(self, case: EvalCase, statements: list[str], detail: dict) -> Score:
        if case.gold is None:
            return Score(case.case_id, UNSCORED_METRIC, 0.0, None, {**detail, "reason": "no_gold"})
        gold = case.gold.value
        if gold["test_cases"] and not self.allow_test_code:
            return Score(case.case_id, UNSCORED_METRIC, 0.0, None, {**detail, "reason": "test_code_disabled"})
        if not statements:
            reason = "format_error" if detail.get("final_sql_status") == "format_error" else "no_sql"
            return Score(case.case_id, SUCCESS_METRIC, 0.0, False, {**detail, "reason": reason})
        with tempfile.TemporaryDirectory(prefix="score-", dir=self._scratch_path()) as directory:
            copy = Path(directory) / "case.sqlite"
            shutil.copyfile(case.data.path, copy)
            verdict = evaluate_instance(
                statements, gold["sol_sql"], copy, gold["test_cases"], gold["conditions"],
                clean_up_sql=gold["cleanup"], allow_test_code=self.allow_test_code,
                statement_timeout=self.statement_timeout, test_timeout=self.test_timeout,
                scratch_parent=directory, diff_diagnosis=self.diff_diagnosis,
            )
        correct = verdict["status"] == "success"
        # A gold self-check should not reproduce the private reference SQL in its report.
        if detail.get("mode") != "gold":
            detail["pred_sql"] = "\n".join(statements)
        return Score(case.case_id, SUCCESS_METRIC, float(correct), correct, {**detail, **verdict})

    def _knowledge_detail(self, case: EvalCase, result: AgentResult) -> dict:
        if not result.knowledge:
            return {}
        calls = result.knowledge.get("calls") or []
        names = {
            name for call in calls for key in ("metrics", "notes") for name in call.get(key, [])
        }
        retrieved = self._database(case.metadata["db_id"]).knowledge_ids(names)
        needed = set(case.metadata["knowledge_ids"])
        return {
            "mode": self.knowledge_mode,
            "gate_open": result.knowledge.get("gate_open"),
            "product_gate_open": result.knowledge.get("product_gate_open"),
            "calls": len(calls),
            "preflight_calls": sum(call["source"] == "preflight" for call in calls),
            "tool_calls": sum(call["source"] == "tool" for call in calls),
            "blocked_calls": sum(bool(call.get("error")) for call in calls),
            "empty_calls": sum(bool(call.get("empty")) for call in calls),
            "retrieved_ids": sorted(retrieved),
            "needed_ids": sorted(needed),
            "coverage": len(retrieved & needed) / len(needed) if needed else None,
        }

    def retrieval_report(self, *, split: str | None = None, limit: int | None = None) -> dict:
        """Compare Top-5 lookup on the question's first 200 chars vs. the whole text."""

        rows = []
        for task in self._selected_tasks(split, limit):
            db_id = task["database"]
            db, seeded = self._database(db_id), self._seed(db_id)
            needed = set(db.needed_ids(task["external_knowledge"]))
            row = {"instance_id": task["instance_id"], "db_id": db_id, "category": task["category"], "needed_ids": sorted(needed)}
            for key, query in (("preflight", task["query"][:200]), ("full", task["query"])):
                found = search_as_product(seeded, query)
                ids = db.knowledge_ids(found["metrics"] + found["notes"])
                row[f"{key}_ids"] = sorted(ids)
                row[f"{key}_coverage"] = len(ids & needed) / len(needed) if needed else None
            rows.append(row)
        return {"benchmark": self.name, "split": split or "all", "category": self.category, "tasks": rows}

    def manifest(self) -> dict:
        tasks = self._selected_tasks("all", None)
        return {
            "benchmark": self.name, "data_root": str(self.data_root),
            "tasks": len(tasks), "tasks_with_gold": sum(bool(task["sol_sql"]) for task in tasks),
            "category": self.category, "knowledge_mode": self.knowledge_mode,
            "dev_databases": list(DEV_DATABASES), "prepare": dict(self._prepared),
            "embed_mode": self.embed_mode if self._seeded else None,
            "allow_test_code": self.allow_test_code,
            "sql_only": self.sql_only,
            "case_whitelist": sorted(self._case_whitelist) if self._case_whitelist else None,
            "statement_timeout_seconds": self.statement_timeout,
            "custom_instance_timeout_seconds": self.test_timeout,
            "prepare_errors_are_fatal": True,
        }

    def close(self) -> None:
        for seeded in self._seeded.values():
            try:
                seeded.close()
            except (OSError, ValueError) as exc:
                log.warning("LiveSQLBench synthetic knowledge cleanup failed: %s", exc)
        self._seeded.clear()
        if self._scratch is not None:
            self._scratch.cleanup()
            self._scratch = None
        self._prepared.clear()
        self._cases.clear()
