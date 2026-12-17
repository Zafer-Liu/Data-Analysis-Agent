"""Advisory reviews of actual, single-source answer candidates. No query or result cache."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .query_diagnostics import _MAX_SQL_CHARS, _parse_query_statement
from .sql_layout import matches_sql_layout


class SubmittedResultReview:
    """Bind a bounded, value-free observation to its routed read within one turn."""

    def __init__(self, source, inspect: Callable, feedback: Callable[[dict], str]):
        self.source = source
        self.dialect = getattr(source, 'query_dialect', 'duckdb')
        self._inspect = inspect
        self._feedback = feedback
        self._reads: deque[tuple[str, dict]] = deque(maxlen=64)

    def _accepts(self, source, sql: str) -> bool:
        return (source is self.source and self.dialect in ('sqlite', 'duckdb')
                and self.dialect == getattr(source, 'query_dialect', 'duckdb')
                and bool(sql) and len(sql) <= _MAX_SQL_CHARS)

    def observe(self, source, sql: str, frame) -> dict | None:
        if not self._accepts(source, sql):
            return None
        text = sql.strip().removesuffix(';').rstrip()
        finding = {}
        try:
            finding = self._inspect(text, frame, self.dialect) or {}
        finally:
            # Even an inconclusive re-read supersedes an earlier warning for this SQL.
            self._reads.append((text, finding.copy()))
        return finding or None

    def feedback(self, source, sql: str) -> tuple[str, str] | None:
        if not self._reads or not self._accepts(source, sql):
            return None
        text = sql.strip().removesuffix(';').rstrip()
        parsed = _parse_query_statement(text, self.dialect)
        if text.endswith(';') or not isinstance(parsed, exp.Select):
            return None
        try:
            for executed, finding in reversed(self._reads):
                if matches_sql_layout(executed, text, parsed, self.dialect, token_spacing=True):
                    prompt = self._feedback(finding)
                    return (finding['status'], prompt) if prompt else None
        except (ValueError, RecursionError, SqlglotError):
            return None
        return None
