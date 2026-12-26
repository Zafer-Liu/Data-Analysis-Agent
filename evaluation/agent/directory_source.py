# -*- coding: utf-8 -*-
"""Read-only DuckDB data source over an evaluation dataset directory.

DABstep-style benchmarks ship a folder of CSV/JSON context files plus
Markdown documentation.  This source materialises every file into one
in-memory DuckDB database so the agent can join across files with a single
SQL dialect, while the files on disk stay untouched.

Contract: mirror ``NativeSQLiteDataSource`` in ``datasources.py`` —
``execute_query`` returns ``(DataFrame, error_string)`` and the metadata
helpers never sample rows unless explicitly asked for a preview table.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

import duckdb
import pandas as pd

_CSV_SUFFIXES = frozenset({".csv"})
_JSON_SUFFIXES = frozenset({".json"})
_DOC_SUFFIXES = frozenset({".md", ".markdown", ".txt"})
_DOCS_TABLE = "docs"

# Statements that can never touch source files but are still convenient for
# an analyst.  Anything not parsed as one of these is rejected unless the
# conservative prefix fallback below recognizes it.
try:  # sqlglot is a product dependency; keep a graceful fallback.
    import sqlglot
    from sqlglot import exp as _exp
except Exception:  # pragma: no cover - exercised only without sqlglot
    sqlglot = None
    _exp = None


def _exp_types(*names: str) -> tuple:
    """Resolve sqlglot node classes without failing on version drift."""

    if _exp is None:
        return ()
    return tuple(
        getattr(_exp, name) for name in names if hasattr(_exp, name)
    )


_READ_STATEMENTS = _exp_types(
    "Query", "Describe", "Pragma", "Explain", "Show", "Summarize"
)
_WRITE_NODES = _exp_types(
    "Alter", "Attach", "Copy", "Create", "Delete", "Detach", "Drop",
    "Insert", "Merge", "Set", "Update", "Use",
)
_COMMAND_NODE = getattr(_exp, "Command", None) if _exp is not None else None

_READ_PREFIXES = frozenset(
    {"select", "with", "describe", "desc", "pragma", "show", "explain",
     "summarize"}
)


def sanitize_table_name(stem: str) -> str:
    """Turn a file stem into an identifier that is safe to quote in SQL."""

    name = re.sub(r"[^0-9A-Za-z_]+", "_", str(stem)).strip("_")
    if not name:
        name = "table"
    if name[0].isdigit():
        name = f"t_{name}"
    return name


def validate_read_only_sql(sql: str) -> str:
    """Return an error message for non-read statements, else an empty string."""

    text = str(sql or "").strip()
    if not text:
        return "empty SQL statement"

    if sqlglot is not None:
        try:
            statements = sqlglot.parse(
                text, read="duckdb", error_level=sqlglot.ErrorLevel.RAISE
            )
        except Exception:
            statements = None
        if statements:
            if len(statements) != 1:
                return "only one SQL statement is allowed"
            statement = statements[0]
            if isinstance(statement, _WRITE_NODES):
                return "write operations are not allowed"
            if isinstance(statement, _READ_STATEMENTS):
                for node in statement.walk():
                    if isinstance(node, _WRITE_NODES):
                        return "write operations are not allowed"
                return ""
            if _COMMAND_NODE is None or not isinstance(
                statement, _COMMAND_NODE
            ):
                return "only read-only queries are allowed"

    head = text.split(None, 1)[0].lower().rstrip(";")
    if head not in _READ_PREFIXES:
        return "only read-only queries are allowed"
    return ""


class DirectoryDataSource:
    """Read-only DuckDB source over every CSV/JSON file in a directory.

    CSV and JSON files become tables named after their file stems
    (sanitized, de-duplicated).  Markdown/text files are exposed through a
    ``docs(path TEXT, content TEXT)`` table whose ``path`` values are
    POSIX-style paths relative to the directory root.
    """

    query_dialect = "duckdb"

    def __init__(
        self, root: str, name: str = "", timeout: float = 30.0
    ) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(
                f"directory data source not found: {root}"
            )
        self.name = name or self.root.name or "directory"
        self.timeout = float(timeout)
        self.load_errors: dict[str, str] = {}
        self._table_names: list[str] = []
        self._conn = duckdb.connect(":memory:")
        try:
            self._load_data_tables()
            self._load_docs_table()
            self._harden()
        except BaseException:
            self._conn.close()
            raise

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _load_data_tables(self) -> None:
        used = {_DOCS_TABLE.casefold()}
        candidates = [
            path
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
            and path.suffix.lower() in (_CSV_SUFFIXES | _JSON_SUFFIXES)
        ]
        for path in candidates:
            table = self._unique_table_name(
                sanitize_table_name(path.stem), used
            )
            reader = (
                "read_csv_auto"
                if path.suffix.lower() in _CSV_SUFFIXES
                else "read_json_auto"
            )
            literal = path.as_posix().replace("'", "''")
            try:
                self._conn.execute(
                    f'CREATE TABLE "{table}" AS '
                    f"SELECT * FROM {reader}('{literal}')"
                )
            except Exception as exc:
                self.load_errors[path.as_posix()] = (
                    f"{type(exc).__name__}: {exc}"
                )
                continue
            used.add(table.casefold())
            self._table_names.append(table)

    def _load_docs_table(self) -> None:
        self._conn.execute(
            f'CREATE TABLE "{_DOCS_TABLE}" (path TEXT, content TEXT)'
        )
        rows: list[tuple[str, str]] = []
        for path in sorted(self.root.rglob("*")):
            if not path.is_file():
                continue
            if path.suffix.lower() not in _DOC_SUFFIXES:
                continue
            try:
                content = path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                self.load_errors[path.as_posix()] = (
                    f"{type(exc).__name__}: {exc}"
                )
                continue
            rows.append((path.relative_to(self.root).as_posix(), content))
        if rows:
            self._conn.executemany(
                f'INSERT INTO "{_DOCS_TABLE}" VALUES (?, ?)', rows
            )
        self._table_names.append(_DOCS_TABLE)

    @staticmethod
    def _unique_table_name(base: str, used: set[str]) -> str:
        if base.casefold() not in used:
            return base
        index = 2
        while f"{base}_{index}".casefold() in used:
            index += 1
        return f"{base}_{index}"

    def _harden(self) -> None:
        """Freeze the connection so SQL cannot reach the filesystem."""

        try:
            self._conn.execute("SET enable_external_access = false")
            self._conn.execute("SET lock_configuration = true")
        except Exception:
            # Older DuckDB builds may not support one of these settings.
            pass

    # ------------------------------------------------------------------
    # Query execution
    # ------------------------------------------------------------------

    def execute_query(self, sql: str):
        error = validate_read_only_sql(sql)
        if error:
            return pd.DataFrame(), f"SQL Error: {error} (read-only source)"

        timer = None
        if self.timeout > 0:
            timer = threading.Timer(self.timeout, self._interrupt)
            timer.daemon = True
            timer.start()
        try:
            cursor = self._conn.execute(sql)
            columns = [str(item[0]) for item in (cursor.description or ())]
            rows = cursor.fetchall()
            return pd.DataFrame.from_records(rows, columns=columns), ""
        except Exception as exc:
            return pd.DataFrame(), f"SQL Error: {exc}"
        finally:
            if timer is not None:
                timer.cancel()

    def _interrupt(self) -> None:
        try:
            self._conn.interrupt()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Metadata contract
    # ------------------------------------------------------------------

    def list_tables(self) -> list[str]:
        return list(self._table_names)

    def _columns(self, table_name: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = ? "
            "ORDER BY ordinal_position",
            [table_name],
        ).fetchall()
        return [str(row[0]) for row in rows]

    def _count(self, table_name: str) -> int:
        rows = self._conn.execute(
            f'SELECT COUNT(*) FROM "{table_name}"'
        ).fetchone()
        return int(rows[0]) if rows else 0

    def get_schema(self) -> str:
        parts: list[str] = []
        for table in self.list_tables():
            columns = self._columns(table)
            parts.append(
                f"Table: {table}\n"
                f"  Columns: {', '.join(columns)}\n"
                f"  Rows: {self._count(table)}"
            )
        return "\n\n".join(parts)

    def get_preview(self) -> list[dict]:
        return [
            {
                "name": table,
                "columns": self._columns(table),
                "total_rows": self._count(table),
            }
            for table in self.list_tables()
        ]

    def get_preview_table(self, table_name: str, max_rows: int = 100):
        if table_name not in self.list_tables():
            return {
                "name": table_name,
                "columns": [],
                "rows": [],
                "total_rows": 0,
                "error": "unknown_table",
            }
        limit = max(0, min(int(max_rows), 1000))
        frame, error = self.execute_query(
            f'SELECT * FROM "{table_name}" LIMIT {limit}'
        )
        if error:
            return {
                "name": table_name,
                "columns": [],
                "rows": [],
                "total_rows": 0,
                "error": error,
            }
        return {
            "name": table_name,
            "columns": [str(column) for column in frame.columns],
            "rows": frame.to_dict("records"),
            "total_rows": self._count(table_name),
        }

    def get_table_schema(self, table_name: str):
        if table_name not in self.list_tables():
            return {
                "name": table_name,
                "columns": [],
                "schema_available": False,
            }
        columns = self._columns(table_name)
        return {
            "name": table_name,
            "columns": columns,
            "schema_available": bool(columns),
        }

    def get_table_detail(self, table_name: str) -> str:
        schema = self.get_table_schema(table_name)
        if not schema["columns"]:
            return f"Table '{table_name}' not found."
        return (
            f"Table: {table_name}\n"
            f"Columns: {', '.join(schema['columns'])}\n"
            f"Rows: {self._count(table_name)}"
        )

    def get_capabilities(self) -> dict:
        return {
            "batch_reader": False,
            "immutable": True,
            "large": False,
            "requires_table_selection": False,
            "query_dialect": "duckdb",
        }

    @staticmethod
    def format_result(frame: pd.DataFrame) -> str:
        from data.sources.base import DataSource

        return DataSource.format_result(frame)

    def create_analysis_table(
        self, sql, table_name="analysis_data", _df=None
    ):
        raise NotImplementedError(
            "directory evaluation source is read-only"
        )

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
