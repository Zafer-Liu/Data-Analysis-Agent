"""Turn-scoped execution evidence for the optional native BIRD declaration gate."""
from __future__ import annotations

from collections import deque
import re

from sqlglot.errors import SqlglotError

from agent.query_diagnostics import _MAX_SQL_CHARS
from agent.query_finish import ordered_page_family
from agent.sql_layout import sqlite_layout_key, sqlite_layout_match, sqlite_spacing_match, stable_sqlite_select
from ..scoring import extract_declared_final_sql, final_sql_execution_status
from .datasources import NativeSQLiteDataSource, RecordingDataSource


_MARKER = re.compile(r"^[ \t]*FINAL_SQL:[ \t\r\n]*", re.I | re.M)


def _body_start(answer: str, sql: str) -> int | None:
    """Require exactly one terminal declaration. Never replace SQL in prose."""
    if not sql or answer.upper().count("FINAL_SQL:") != 1:
        return None
    marker = _MARKER.search(answer)
    if marker is None:
        return None
    tail = answer[marker.end():].rstrip()
    if tail == sql:
        return marker.end()
    if tail == f"`{sql}`":
        return marker.end() + 1
    fence = re.fullmatch(r"```(?:sql)?\s+(.*?)\s*```", tail, re.I | re.S)
    if fence and fence[1] == sql and "```" not in sql:
        return marker.end() + fence.start(1)
    return None


class LayoutReads:
    """Only reads made by this turn's query tool. Do not retain data rows."""

    def __init__(self, source: RecordingDataSource):
        self.source = source
        self._reads = deque(maxlen=64)

    def snapshot(self, source):
        if (source is not self.source or not isinstance(source, RecordingDataSource)
                or not isinstance(source._inner, NativeSQLiteDataSource) or source.query_dialect != "sqlite"):
            return None
        return source.layout_snapshot()

    def _evict_page(self, snapshot, protected: tuple[int, ...], incoming: str) -> None:
        """Prefer an old page to a referenced report. The 64-entry cap is unchanged."""
        saved, index, read, sql, rows = self._reads[0]
        if (index + 1 not in protected or snapshot != saved or not rows or rows <= 1
                or not read.ok or read.sql != sql or read.rows != rows):
            return
        # No reinstatement, reordering or new snapshot for the retained entry.
        # Unsupported statements and ordinary non-page reads keep FIFO eviction.
        try:
            family = ordered_page_family(incoming, 'sqlite')
            if family is None or stable_sqlite_select(sql.strip().removesuffix(';')) is None:
                return
            for pos, (stamp, idx, _, text, _) in enumerate(self._reads):
                if idx + 1 not in protected and stamp == snapshot and ordered_page_family(text, 'sqlite') == family:
                    del self._reads[pos]
                    return
        except (ValueError, RecursionError, TypeError, SqlglotError):
            return

    def record(self, snapshot, index: int, *, protected: tuple[int, ...] = ()) -> bool:
        """Attach the pre-read version to exactly one recorded routed execution."""
        logs = self.source.executions
        if snapshot is None or len(logs) != index + 1 or not logs[index].ok:
            self._reads.clear()
            return False
        read = logs[index]
        if protected and len(self._reads) == self._reads.maxlen:
            self._evict_page(snapshot, protected[:2], read.sql)
        self._reads.append((snapshot, index, read, read.sql, read.rows))
        return True

    def bind(self, source, answer: str) -> tuple[str, int] | None:
        """Return the execution-backed answer and its one-based audit position."""
        sql = extract_declared_final_sql(answer)
        start = _body_start(answer, sql)
        if start is None or not self._reads:
            return None
        stamp = self.snapshot(source)
        if stamp is None:
            return None
        key = sqlite_layout_key(sql) if len(sql) <= _MAX_SQL_CHARS else None
        eligible = []
        for saved, index, read, original_sql, original_rows in reversed(self._reads):
            if (saved != stamp or index >= len(source.executions) or source.executions[index] is not read
                    or not read.ok or read.source_name != source.name
                    or read.sql != original_sql or read.rows != original_rows):
                continue
            # Keep already-accepted formatting untouched. Verify token spans so
            # collapsing literal or identifier spaces can never supply a hit.
            if sqlite_spacing_match(read.sql, sql) and final_sql_execution_status(answer, [read]) == "executed":
                return answer, index + 1
            if key is not None and len(read.sql) <= _MAX_SQL_CHARS and sqlite_layout_key(read.sql) == key:
                eligible.append((index, read))
        for index, read in eligible:
            if not sqlite_layout_match(read.sql, sql):
                continue
            if not read.rows:
                return None
            # Reuse the executed spelling, not a generated AST or a different
            # query. Keep BIRD's one-line contract without editing literal data.
            original = read.sql.strip().removesuffix(";").rstrip()
            one_line = re.sub(r"[\r\n]+[ \t]*", " ", original)
            if one_line != original and not sqlite_layout_match(original, one_line):
                return None
            rebound = answer[:start] + one_line + answer[start + len(sql):]
            if (extract_declared_final_sql(rebound) == one_line
                    and final_sql_execution_status(rebound, [read]) == "executed"):
                return rebound, index + 1
        return None
