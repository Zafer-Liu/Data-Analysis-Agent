# -*- coding: utf-8 -*-
"""Data sources used by the evaluation harness."""

from __future__ import annotations

import csv
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import pandas as pd

from ..types import SqlExecution


class RecordingDataSource:
    """Duck-typed DataSource proxy that records the SQL actually executed."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.executions: list[SqlExecution] = []

    def execute_query(self, sql: str):
        started = time.monotonic()
        frame, error = self._inner.execute_query(sql)
        self.executions.append(
            SqlExecution(
                sql=str(sql),
                source_name=str(getattr(self._inner, "name", "") or ""),
                ok=not bool(error),
                error=str(error or ""),
                rows=None if error else int(len(frame)),
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        )
        return frame, error

    def execute_query_batches(self, sql: str, **kwargs):
        started = time.monotonic()
        self.executions.append(
            SqlExecution(
                sql=str(sql),
                source_name=str(getattr(self._inner, "name", "") or ""),
                ok=True,
                error="",
                rows=None,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
        )
        return self._inner.execute_query_batches(sql, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _one_line(value: Any) -> str:
    return " ".join(str(value or "").split())


def _python_value(value: Any) -> Any:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return item()
        except Exception:
            return value
    return value


class NativeSQLiteDataSource:
    """Read-only native sqlite3 source used for BIRD execution accuracy.

    The product's SQLDataSource caches remote tables into DuckDB. That is the
    right product behavior, but it changes SQL dialect. BIRD scoring must run
    on the original SQLite database, so this source deliberately bypasses the
    DuckDB cache and opens the database with ``mode=ro``.

    Column descriptions and value domains are loaded from an optional
    ``database_description/*.csv`` directory next to the database. Low-
    cardinality columns without an explicit value description get a small
    distinct-value sample. Both are prompt-facing schema grounding, not data
    mutation.
    """

    query_dialect = "sqlite"

    def __init__(
        self, db_path: str, name: str = "", timeout: float = 30.0, *,
        restrict_to_case: bool = False,
    ) -> None:
        self.db_path = str(db_path)
        self.name = name or Path(db_path).stem
        self.timeout = float(timeout)
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        self._conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        self._restricted_to_case = restrict_to_case
        if restrict_to_case:
            from ..adapters.livesqlbench_scoring import restrict_sqlite_files

            try:
                restrict_sqlite_files(self._conn, read_only=True)
            except BaseException:
                self._conn.close()
                raise
        self._schema_cache: str | None = None
        # Reuse table_info metadata; a component of a composite PK is not unique.
        self.single_column_primary_keys: set[tuple[str, str]] = set()
        self.single_column_foreign_keys: set[tuple[str, str, str, str]] = set()
        self._detail_cache: dict[str, str] = {}
        self._descriptions = self._load_descriptions()

    def layout_snapshot(self) -> tuple | None:
        """Local proof for one guarded read-only connection, never a result-cache key."""
        if not self._restricted_to_case or self.query_dialect != "sqlite":
            return None
        try:
            if self._conn.in_transaction:
                return None
            # mode=ro alone doesn't exclude commits from a different connection
            # (including WAL commits), or replacement of the file on disk.
            stat = Path(self.db_path).stat()
            version, = self._conn.execute("PRAGMA main.data_version").fetchone()
            return (self._conn, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, version)
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return None

    def _run_with_timeout(self, fn):
        deadline = time.monotonic() + self.timeout
        self._conn.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0,
            100_000,
        )
        try:
            return fn()
        finally:
            self._conn.set_progress_handler(None, 100_000)

    def execute_query(self, sql: str):
        try:
            frame = self._run_with_timeout(
                lambda: pd.read_sql_query(sql, self._conn)
            )
            return frame, ""
        except Exception as exc:
            return pd.DataFrame(), f"SQL Error: {exc}"

    def list_tables(self):
        names: list[str] = []
        for query in (
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'",
            "SELECT name FROM sqlite_temp_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'",
        ):
            try:
                names.extend(str(row[0]) for row in self._conn.execute(query))
            except sqlite3.Error:
                continue
        return sorted(dict.fromkeys(names))

    # ------------------------------------------------------------------
    # Descriptions, value domains, and schema rendering
    # ------------------------------------------------------------------

    def _load_descriptions(self) -> dict[str, dict[str, dict[str, str]]]:
        directory = Path(self.db_path).parent / "database_description"
        if not directory.is_dir():
            return {}
        descriptions: dict[str, dict[str, dict[str, str]]] = {}
        for path in sorted(directory.glob("*.csv")):
            table = path.stem.casefold()
            columns: dict[str, dict[str, str]] = {}
            try:
                with path.open(
                    "r", encoding="utf-8-sig", errors="replace", newline=""
                ) as handle:
                    reader = csv.DictReader(handle)
                    for row in reader:
                        column = str(
                            row.get("original_column_name")
                            or row.get("column_name")
                            or ""
                        ).strip()
                        if not column:
                            continue
                        description = str(
                            row.get("column_description") or ""
                        ).strip()
                        if description.casefold() == column.casefold():
                            description = ""
                        columns[column.casefold()] = {
                            "description": _one_line(description),
                            "values": _one_line(row.get("value_description")),
                            "format": _one_line(row.get("data_format")),
                        }
            except Exception:
                continue
            descriptions[table] = columns
        return descriptions

    def _low_cardinality_values(
        self,
        table: str,
        column: str,
        total_rows: int,
        *,
        max_distinct: int = 12,
        sample_rows: int = 2_000,
    ) -> str:
        if total_rows <= 0:
            return ""
        sample = (
            f'SELECT "{column}" FROM "{table}" '
            f'WHERE "{column}" IS NOT NULL LIMIT {int(sample_rows)}'
        )
        try:
            distinct = self._conn.execute(
                f'SELECT COUNT(DISTINCT "{column}") FROM ({sample})'
            ).fetchone()[0]
            if distinct is None or int(distinct) > max_distinct:
                return ""
            values = [
                _one_line(row[0])
                for row in self._conn.execute(
                    f'SELECT DISTINCT "{column}" FROM ({sample}) '
                    f"ORDER BY 1 LIMIT {max_distinct}"
                )
            ]
            return ", ".join(value for value in values if value)
        except Exception:
            return ""

    def _foreign_keys(self, table: str) -> list[str]:
        try:
            rows = self._conn.execute(
                f'PRAGMA foreign_key_list("{table}")'
            ).fetchall()
        except sqlite3.Error:
            return []
        # PRAGMA emits one row per component, not one per foreign key. Keep
        # genuine single-column relationships separate from prompt-facing text.
        composite = {row[0] for row in rows if row[1] != 0}
        self.single_column_foreign_keys.update(
            (table, row[3], row[2], row[4]) for row in rows
            if row[0] not in composite and row[2] and row[3] and row[4]
        )
        return [
            f"{table}.{row[3]} -> {row[2]}.{row[4]}"
            for row in rows
            if row[2] and row[3] and row[4]
        ]

    def _table_schema_lines(self, table: str) -> str:
        if table in self._detail_cache:
            return self._detail_cache[table]
        info = self._conn.execute(f'PRAGMA table_info("{table}")').fetchall()
        columns = [row[1] for row in info]
        pk = [row[1] for row in info if row[5]]
        if len(pk) == 1:
            self.single_column_primary_keys.add((table, pk[0]))
        total_rows = self._conn.execute(
            f'SELECT COUNT(*) FROM "{table}"'
        ).fetchone()[0]
        descriptions = self._descriptions.get(table.casefold(), {})
        lines = [f"Table: {table}", "  Columns:"]
        sampled_columns = 0
        for column in columns:
            description = descriptions.get(str(column).casefold(), {})
            line = f"    {column}"
            data_format = str(description.get("format") or "")
            if data_format:
                line += f" ({data_format})"
            text = str(description.get("description") or "")
            if text:
                line += f": {text}"
            values = str(description.get("values") or "")
            if not values and sampled_columns < 10:
                values = self._low_cardinality_values(
                    table, str(column), int(total_rows)
                )
                if values:
                    sampled_columns += 1
            if values:
                line += f" [values: {values}]"
            lines.append(line)
        relationships = self._foreign_keys(table)
        if relationships:
            lines.append("  Relationships: " + "; ".join(relationships))
        lines.append(f"  Rows: {total_rows}")
        result = "\n".join(lines)
        self._detail_cache[table] = result
        return result

    def get_schema(self) -> str:
        if self._schema_cache is None:
            self._schema_cache = "\n\n".join(
                self._table_schema_lines(table) for table in self.list_tables()
            )
        return self._schema_cache

    def get_preview(self):
        preview = []
        for table in self.list_tables():
            columns = [
                row[1]
                for row in self._conn.execute(f'PRAGMA table_info("{table}")')
            ]
            total_rows = self._conn.execute(
                f'SELECT COUNT(*) FROM "{table}"'
            ).fetchone()[0]
            preview.append(
                {"name": table, "columns": columns, "total_rows": total_rows}
            )
        return preview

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
        frame = pd.read_sql_query(
            f'SELECT * FROM "{table_name}" LIMIT {limit}', self._conn
        )
        total_rows = self._conn.execute(
            f'SELECT COUNT(*) FROM "{table_name}"'
        ).fetchone()[0]
        return {
            "name": table_name,
            "columns": list(frame.columns),
            "rows": frame.to_dict("records"),
            "total_rows": total_rows,
        }

    def get_table_schema(self, table_name: str):
        columns = [
            row[1]
            for row in self._conn.execute(f'PRAGMA table_info("{table_name}")')
        ]
        return {
            "name": table_name,
            "columns": columns,
            "schema_available": bool(columns),
        }

    def get_table_detail(self, table_name: str) -> str:
        if table_name not in self.list_tables():
            return f"Table '{table_name}' not found."
        return self._table_schema_lines(table_name)

    def get_capabilities(self) -> dict:
        return {
            "batch_reader": False,
            "immutable": True,
            "large": False,
            "requires_table_selection": False,
            "query_dialect": "sqlite",
        }

    @staticmethod
    def format_result(frame: pd.DataFrame) -> str:
        from data.sources.base import DataSource

        return DataSource.format_result(frame)

    def create_analysis_table(self, sql, table_name="analysis_data", _df=None):
        name = re.sub(r"[^\w]+", "_", str(table_name or "analysis_data")).strip("_")
        name = name or "analysis_data"
        try:
            self._conn.execute(f'DROP TABLE IF EXISTS temp."{name}"')
            if _df is not None:
                frame = pd.DataFrame(_df).copy()
                columns = [str(column) for column in frame.columns]
                if columns:
                    self._conn.execute(
                        f'CREATE TEMP TABLE "{name}" ('
                        + ", ".join(f'"{column}"' for column in columns)
                        + ")"
                    )
                    placeholders = ", ".join("?" for _ in columns)
                    rows = [
                        tuple(_python_value(value) for value in row)
                        for row in frame.itertuples(index=False, name=None)
                    ]
                    self._conn.executemany(
                        f'INSERT INTO "{name}" VALUES ({placeholders})', rows
                    )
                else:
                    self._conn.execute(f'CREATE TEMP TABLE "{name}" (x INTEGER)')
            else:
                self._conn.execute(f'CREATE TEMP TABLE "{name}" AS {sql}')
            total_rows = self._conn.execute(
                f'SELECT COUNT(*) FROM "{name}"'
            ).fetchone()[0]
            self._schema_cache = None
            self._detail_cache.clear()
            return f"Analysis table '{name}' created with {total_rows} rows."
        except Exception as exc:
            return f"Error building analysis table: {exc}"

    def delete_analysis_tables(self, table_names, **kwargs) -> str:
        names = [table_names] if isinstance(table_names, str) else list(table_names or [])
        removed = []
        for raw_name in names:
            name = re.sub(r"[^\w]+", "_", str(raw_name or "")).strip("_")
            if not name:
                continue
            try:
                self._conn.execute(f'DROP TABLE IF EXISTS temp."{name}"')
                removed.append(name)
            except Exception:
                continue
        self._schema_cache = None
        self._detail_cache.clear()
        return "Deleted analysis tables: " + (", ".join(removed) or "(none)")

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass
