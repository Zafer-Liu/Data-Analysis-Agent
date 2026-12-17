"""Compare SQL source text, not normalized values or regenerated SQL."""
from __future__ import annotations

import re

from .query_diagnostics import _MAX_SQL_CHARS, _parse_query_statement


def matches_sql_layout(executed: str, submitted: str, parsed, dialect: str, *, token_spacing=False) -> bool:
    """Shared lexical check. This alone is not permission to skip execution."""
    if executed == submitted:
        return True
    # Projection review retains its legacy shortlist. Grain notices can precede
    # an executed copy with different spacing next to parentheses.
    separator = "" if token_spacing else " "
    if separator.join(executed.split()) != separator.join(submitted.split()):
        return False
    import sqlglot

    def tokens(text):
        return [(t.token_type, text[t.start:t.end + 1], t.comments) for t in sqlglot.tokenize(text, read=dialect)]

    return tokens(executed) == tokens(submitted) and _parse_query_statement(executed, dialect) == parsed


_SPACE = re.compile(r"[ \t\r\n\f]+")
# Deliberately narrow: unknown functions, clock/state-dependent reads, bound
# parameters, comments and compound statements require an actual execution.
# SQLite '?' placeholders are checked in the AST: a quoted question mark is data.
_UNSUPPORTED = re.compile(r"--|/\*|\*/|[;\x00$@:]|\b(?:sqlite_\w+|pragma\w*|information_schema)\b", re.I)
_PURE_FUNCTIONS = frozenset({
    "abs", "and", "avg", "case", "cast", "coalesce", "count", "denserank",
    "exists", "if", "length", "lower", "max", "min", "or", "rank", "replace", "round",
    "rownumber", "strposition", "substring", "sum", "trim", "upper",
})


def sqlite_layout_key(sql: str) -> str:
    """Cheap shortlist only; never rely on a whitespace-folded key for equality."""
    text = _SPACE.sub(" ", sql.strip(" \r\n\t\f").removesuffix(";").rstrip(" \r\n\t\f"))
    return text.replace("( ", "(").replace(" )", ")")


def sqlite_spacing_match(executed: str, submitted: str) -> bool:
    """Verify an existing ordinary whitespace hit, without widening the gate."""
    left, right = (s.strip(" \t\r\n\f").removesuffix(";").rstrip(" \t\r\n\f") for s in (executed, submitted))
    if left == right:
        return True
    if (max(len(left), len(right)) > _MAX_SQL_CHARS or _SPACE.sub(" ", left) != _SPACE.sub(" ", right)
            or any(marker in left or marker in right for marker in ("--", "/*", "*/", "\x00"))):
        return False
    import sqlglot
    from sqlglot import exp

    try:
        parsed = _parse_query_statement(right, "sqlite")
        return isinstance(parsed, exp.Query) and matches_sql_layout(left, right, parsed, "sqlite")
    except (ValueError, RecursionError, sqlglot.errors.SqlglotError):
        return False


def stable_sqlite_select(text: str):
    """Narrow syntax shared by layout binding and cross-read observations."""
    from sqlglot import exp

    if not text or len(text) > _MAX_SQL_CHARS or _UNSUPPORTED.search(text):
        return None
    parsed = _parse_query_statement(text, "sqlite")
    if not isinstance(parsed, exp.Select) or not parsed.args.get("from_"):
        return None
    if parsed.find(exp.Parameter, exp.Placeholder, exp.Command, exp.Into, exp.DML, exp.DDL):
        return None
    if any(n.key not in _PURE_FUNCTIONS for n in parsed.find_all(exp.Func)):
        return None
    return parsed


def sqlite_layout_match(executed: str, submitted: str) -> bool:
    """Only expand execution reuse to verified inner parenthesis spacing."""
    if not executed or not submitted or max(len(executed), len(submitted)) > _MAX_SQL_CHARS:
        return False
    if sqlite_layout_key(executed) != sqlite_layout_key(submitted):
        return False
    import sqlglot

    left, right = (s.strip(" \t\r\n\f").removesuffix(";").rstrip(" \t\r\n\f") for s in (executed, submitted))
    if _UNSUPPORTED.search(left):
        return False
    try:
        parsed = stable_sqlite_select(right)
        return parsed is not None and matches_sql_layout(left, right, parsed, "sqlite", token_spacing=True)
    except (ValueError, RecursionError, sqlglot.errors.SqlglotError):
        return False
