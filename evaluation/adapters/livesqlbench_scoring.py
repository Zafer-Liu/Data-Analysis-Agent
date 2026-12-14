# -*- coding: utf-8 -*-
"""LiveSQLBench-Base-Lite-SQLite scoring. Reference scripts are not imported.

Only public SQL and submitted SQL run in the parent. If explicitly enabled,
custom GT tests run in a separate interpreter, with the prediction and all its
tests sharing one SQLite connection. This is process isolation, not a sandbox.
"""

from __future__ import annotations

import functools
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

DEFAULT_STATEMENT_TIMEOUT = 30.0
DEFAULT_TEST_TIMEOUT = 180.0
MAX_ROWS = 10_000
_RUNNER = Path(__file__).resolve().with_name("livesqlbench_test_runner.py")
_ROUND = re.compile(r"ROUND\s*\(", re.IGNORECASE)


def restrict_sqlite_files(conn: sqlite3.Connection, *, read_only=False) -> None:
    """Keep SQL inside this connection's database rather than trusting its text."""

    conn.execute("PRAGMA trusted_schema=OFF")

    def authorize(action, arg1, arg2, _db, _source):
        if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in {
            "load_extension", "readfile", "writefile", "fts3_tokenizer",
        }:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            # Schema introspection accepts a table argument. Other setters are
            # not needed here, except database-local management settings.
            allowed = {"table_info", "table_xinfo", "index_list", "index_info", "index_xinfo", "foreign_key_list"}
            if not read_only:
                allowed |= {"foreign_keys", "defer_foreign_keys", "recursive_triggers"}
            if arg2 is not None and (arg1 or "").lower() not in allowed:
                return sqlite3.SQLITE_DENY
        elif read_only and action not in {
            sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
            sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE,
        }:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorize)


def get_connection_for_phase(db_path, *, statement_timeout=DEFAULT_STATEMENT_TIMEOUT):
    uri = Path(db_path).resolve().as_uri() + "?mode=rw"
    conn = sqlite3.connect(uri, uri=True, timeout=statement_timeout)
    try:
        restrict_sqlite_files(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def perform_query(query, db_path, conn=None, query_timeout=30, *, statement_timeout=DEFAULT_STATEMENT_TIMEOUT):
    """Compatibility helper for GT tests: return (rows, connection)."""

    seconds = min(float(query_timeout), statement_timeout)
    own_connection = conn is None
    if own_connection:
        conn = get_connection_for_phase(db_path, statement_timeout=seconds)
    deadline = time.monotonic() + seconds
    conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 10_000)
    try:
        try:
            with closing(conn.execute(query)) as cursor:
                rows = cursor.fetchmany(MAX_ROWS) if cursor.description else []
            if not query.lstrip().lower().startswith(("select", "with")):
                conn.commit()
            return rows, conn
        finally:
            conn.set_progress_handler(None, 0)
    except BaseException:
        if own_connection:
            conn.close()
        else:
            conn.rollback()
        raise


def execute_queries(queries, db_path, conn, logger=None, section_title="", return_error=False, *, statement_timeout=DEFAULT_STATEMENT_TIMEOUT):
    """Execute in order and retain the last result, as in the official scorer."""

    del logger, section_title
    rows, execution_error, timeout, message = [], False, False, ""
    for index, sql in enumerate([queries] if isinstance(queries, str) else queries, 1):
        try:
            rows, _ = perform_query(sql, db_path, conn=conn, statement_timeout=statement_timeout)
        except sqlite3.Error as exc:
            timeout = getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY}
            execution_error = not timeout
            message = f"Statement {index}: {exc}"
            break
    result = (rows, execution_error, timeout)
    return (*result, message) if return_error else result


def remove_comments(sql_list):
    return [
        re.sub(r"\n\s*\n+", "\n", re.sub(r"--[^\r\n]*(?=\r|\n)", "", re.sub(r"/\*.*?\*/", "", sql, flags=re.S))).strip()
        for sql in sql_list
    ]


def remove_distinct(sql_list):
    # The reference matches a literal space-delimited token, not COUNT(DISTINCT x).
    return [" ".join(word for word in sql.split(" ") if word.lower() != "distinct") for sql in sql_list]


def _unwrap_round(sql: str) -> str:
    while match := _ROUND.search(sql):
        depth = 1
        first_end = None
        for index in range(match.end(), len(sql)):
            char = sql[index]
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    sql = sql[:match.start()] + sql[match.end():first_end or index].strip() + sql[index + 1:]
                    break
            elif char == "," and depth == 1 and first_end is None:
                first_end = index
        else:
            break
    return sql


def remove_round(sql_list):
    return [_unwrap_round(sql) for sql in sql_list]


def preprocess_results(results, decimal_places=2):
    quantizer = Decimal(1).scaleb(-decimal_places)

    def rounded(value):
        if isinstance(value, Decimal):
            return value.quantize(quantizer, rounding=ROUND_HALF_UP)
        if isinstance(value, float):
            return round(value, decimal_places)
        if isinstance(value, (tuple, list)):
            return type(value)(rounded(item) for item in value)
        if isinstance(value, dict):
            return {key: rounded(item) for key, item in value.items()}
        return value

    def cell(value):
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        value = rounded(value)
        return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else value

    return [tuple(cell(value) for value in row) for row in results]


def _compare_rows(pred, gold, conditions):
    if not pred or not gold:
        return False
    pred, gold = preprocess_results(pred), preprocess_results(gold)
    return pred == gold if (conditions or {}).get("order") else set(pred) == set(gold)


def ex_base(pred_sqls, sol_sqls, db_path, conn, conditions=None, *, statement_timeout=DEFAULT_STATEMENT_TIMEOUT):
    pred, pred_err, pred_timeout = execute_queries(pred_sqls, db_path, conn, statement_timeout=statement_timeout)
    gold, gold_err, gold_timeout = execute_queries(sol_sqls, db_path, conn, statement_timeout=statement_timeout)
    return int(not any((pred_err, pred_timeout, gold_err, gold_timeout)) and _compare_rows(pred, gold, conditions))


def check_sql_function_usage(sqls, required_keywords):
    combined = " ".join(sqls).lower()
    return int(bool(sqls) and all(word.lower() in combined for word in required_keywords))


def _custom_test(test_code, conn, pred_sqls, sol_sqls, db_path, rows, timeout):
    # Keep the reference's globals/locals layout and exception-only verdict.
    helpers = {
        "perform_query_on_sqlite_databases": functools.partial(perform_query, statement_timeout=timeout),
        "execute_queries": functools.partial(execute_queries, statement_timeout=timeout),
        "ex_base": functools.partial(ex_base, statement_timeout=timeout),
        "check_sql_function_usage": check_sql_function_usage,
        "remove_distinct": remove_distinct,
        "remove_comments": remove_comments,
        "remove_round": remove_round,
        "preprocess_results": preprocess_results,
        "pred_query_result": rows,
        "date": date,
    }
    local_vars = {"conn": conn, "pred_sqls": pred_sqls, "sol_sqls": sol_sqls, "db_path": db_path}
    try:
        exec(  # noqa: S102 - called only in the opt-in trusted test worker
            "import datetime\nfrom datetime import date\n" + test_code
            + "\ntest_case(pred_sqls, sol_sqls, db_path, conn)",
            helpers, local_vars,
        )
    except Exception as exc:
        return {"passed": False, "error_type": type(exc).__name__, "error_message": str(exc)[:500]}
    return {"passed": True}


def _verdict(reason, *, error="", tests=(), total_test_cases=1, diff=None):
    result = {
        "status": "success" if reason == "correct" else "failed",
        "reason": reason,
        "error_message": error[:1000],
        "total_test_cases": total_test_cases,
        "passed_test_cases": sum(test["passed"] for test in tests),
        "tests": list(tests),
    }
    if diff is not None:
        result["diff_diagnosis"] = diff
    return result


def _score_copy(db_path, pred_sqls, sol_sqls, conditions, clean_up_sql, statement_timeout, *, test_cases=(), diff_diagnosis=False):
    """Run all phases on one disposable connection. Only the worker passes test code."""

    total = len(test_cases) or 1
    with closing(get_connection_for_phase(db_path, statement_timeout=statement_timeout)) as conn:
        run = functools.partial(execute_queries, db_path=db_path, conn=conn, return_error=True, statement_timeout=statement_timeout)
        try:
            rows, error, timeout, message = run(pred_sqls)
            if error or timeout:
                return _verdict("timeout" if timeout else "execution_error", error=message, total_test_cases=total)
            if test_cases:
                tests = [
                    {"index": index, **_custom_test(code, conn, pred_sqls, sol_sqls, db_path, rows, statement_timeout)}
                    for index, code in enumerate(test_cases, 1)
                ]
                failed = next((test for test in tests if not test["passed"]), None)
                return _verdict(
                    "assertion_error" if failed else "correct",
                    error=failed.get("error_message", "") if failed else "",
                    tests=tests, total_test_cases=total,
                )
            pred, pred_err, pred_timeout, pred_msg = run(remove_round(remove_distinct(remove_comments(pred_sqls))))
            gold, gold_err, gold_timeout, gold_msg = run(remove_round(remove_distinct(remove_comments(sol_sqls))))
            if gold_err or gold_timeout:
                return _verdict("gold_error", error=gold_msg)
            if pred_err or pred_timeout:
                return _verdict("timeout" if pred_timeout else "execution_error", error=pred_msg)
            passed = _compare_rows(pred, gold, conditions)
            diff = None
            if not passed and diff_diagnosis:
                from ..scoring import diff_result_sets
                diff = diff_result_sets(pred, gold)
            return _verdict("correct" if passed else "wrong_answer", tests=[{"index": 1, "passed": passed}], diff=diff)
        finally:
            # The reference does not count cleanup failures; the copy is discarded.
            if clean_up_sql:
                run(clean_up_sql)


def evaluate_instance(
    pred_sqls, sol_sqls, db_path, test_cases, conditions=None, *, clean_up_sql=(),
    allow_test_code=False, statement_timeout=DEFAULT_STATEMENT_TIMEOUT,
    test_timeout=DEFAULT_TEST_TIMEOUT, scratch_parent=None, diff_diagnosis=False,
):
    """Grade a writable, preprocessed case copy. Never execute Python by default."""

    if not pred_sqls or not sol_sqls:
        raise ValueError("prediction and solution must be non-empty")
    job = {
        "db_path": str(Path(db_path).resolve()),
        "pred_sqls": pred_sqls,
        "sol_sqls": sol_sqls,
        "conditions": conditions,
        "clean_up_sql": list(clean_up_sql),
        "statement_timeout": statement_timeout,
        "diff_diagnosis": diff_diagnosis,
    }
    if not test_cases:
        return _score_copy(**job)
    if not allow_test_code:
        return _verdict("test_code_disabled", total_test_cases=len(test_cases))
    job["test_cases"] = test_cases
    # Child gets no credentials, working tree path via cwd, or inherited config.
    # Neither the environment allowlist nor Python isolation is an OS sandbox.
    keys = ("SYSTEMROOT", "WINDIR") if os.name == "nt" else ("LANG", "LC_ALL")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    with tempfile.TemporaryDirectory(prefix="worker-", dir=scratch_parent) as directory:
        scratch = Path(directory).resolve()
        job_file = scratch / "job.json"
        result_file = scratch / "result.json"
        job_file.write_text(json.dumps(job), encoding="utf-8", newline="\n")
        try:
            completed = subprocess.run(
                [sys.executable, "-I", "-S", "-B", str(_RUNNER), str(job_file), str(result_file)],
                cwd=scratch, env={**env, "TMP": str(scratch), "TEMP": str(scratch), "TMPDIR": str(scratch)},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=test_timeout, check=False,
            )
            if completed.returncode == 0:
                return json.loads(result_file.read_text(encoding="utf-8"))
            error = f"Trusted test worker exited with code {completed.returncode}"
        except subprocess.TimeoutExpired:
            return _verdict("test_timeout", total_test_cases=len(test_cases))
        except (OSError, ValueError) as exc:
            error = str(exc)
        return _verdict("test_worker_error", error=error, total_test_cases=len(test_cases))
