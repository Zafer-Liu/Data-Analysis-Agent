#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLDataSource — SQLAlchemy connector with on-demand DuckDB caching.

Design
------
- On connect: only schema metadata is fetched (no data pulled).
- On first query of a table: the full table is loaded into DuckDB once,
  then all subsequent queries against that table run entirely in DuckDB
  (fast, no round-trips to the remote DB).
- Analysis/derived tables (create_analysis_table) also live in DuckDB.
- The remote DB is only contacted again when a table has not yet been cached.

This gives the best of both worlds:
  • Large databases: only tables actually queried are loaded (lazy).
  • Repeated queries: zero remote round-trips after first load.
  • Full SQL power of DuckDB (window functions, JSON, etc.) on remote data.
"""
import logging
import os
import re
import threading
from typing import List, Optional, Set, Tuple

import duckdb
import pandas as pd

from ._utils import (
    _new_conn, _preview_table_dict, _query, _register, _table_schema_str,
    is_write_sql,
)
from .base import DataSource

log = logging.getLogger(__name__)

# Maximum rows to pull from a remote table into DuckDB in one shot.
# Tables larger than this are flagged as "large" and queries against them are
# routed directly to the remote DB (no full-table pull).
# Override via env var: BAA_LAZY_LOAD_LIMIT=200000
_LAZY_LOAD_ROW_LIMIT = int(os.getenv("BAA_LAZY_LOAD_LIMIT", "500000"))


class SQLDataSource(DataSource):
    """Connect to any SQLAlchemy-supported database with on-demand DuckDB caching."""

    def __init__(self, connection_string: str, display_name: str = ""):
        from sqlalchemy import create_engine, text, inspect as sa_inspect

        # SQL Server connections otherwise use the ODBC driver's long default
        # login timeout.  Keep the UI responsive when the host/port is wrong.
        # `timeout` is a pyodbc-specific connect argument, so never pass it to
        # the other SQLAlchemy dialects.
        is_sql_server = connection_string.lower().startswith("mssql")
        engine_options = {"pool_pre_ping": True}
        if is_sql_server:
            engine_options["connect_args"] = {"timeout": 10}
        self._engine = create_engine(connection_string, **engine_options)
        with self._engine.connect() as conn:
            conn.execute(text("SELECT 1"))

        if display_name:
            self.name = display_name
        else:
            try:
                url = self._engine.url
                self.name = f"{url.host}/{url.database or ''}"
            except Exception:
                self.name = "SQL Database"

        self._inspect = sa_inspect(self._engine)

        # Single DuckDB connection for ALL cached data (source tables + analysis tables)
        self._duck: duckdb.DuckDBPyConnection = _new_conn()
        # DuckDB connections are not safe for concurrent use across Flask
        # worker threads (PRAGMA threads=4 only parallelises within a single
        # query). Serialize every access to self._duck with this lock so that
        # a frontend preview request and an agent query on the same session
        # can't corrupt each other.
        self._duck_lock = threading.RLock()
        # Tables already loaded into DuckDB from the remote DB
        self._loaded: Set[str] = set()
        # Tables that exceeded _LAZY_LOAD_ROW_LIMIT — queries are routed to remote DB
        self._large_tables: Set[str] = set()
        # Analysis/derived tables created by create_analysis_table
        self._cache_tables: Set[str] = set()
        # Remote SQL catalogs are potentially huge.  A newly connected source
        # exposes metadata to the preview UI, but exposes no source table to the
        # agent until the user explicitly selects an analysis scope.
        self._analysis_tables: Set[str] = set()

    def close(self) -> None:
        """Release the DuckDB cache and the SQLAlchemy engine connection pool.

        SQLDataSource is the only source backed by a remote engine pool, so
        without this the remote DB connections leak until process GC. Called
        by session._close_data_source_object() on session teardown.
        """
        with self._duck_lock:
            try:
                if self._duck is not None:
                    self._duck.close()
                    self._duck = None
            except Exception:
                log.debug("[SQLDataSource] duck close error", exc_info=True)
        try:
            if getattr(self, "_engine", None) is not None:
                self._engine.dispose()
                self._engine = None
        except Exception:
            log.debug("[SQLDataSource] engine dispose error", exc_info=True)

    # ── Schema helpers ────────────────────────────────────────────────────────

    def _all_table_names(self) -> List[str]:
        """Return all tables + views from the source DB, no artificial cap."""
        try:
            self._inspect.clear_cache()
        except Exception:
            pass
        try:
            tables = self._inspect.get_table_names()
        except Exception:
            tables = []
        try:
            views = self._inspect.get_view_names()
        except Exception:
            views = []
        seen = set(tables)
        return tables + [v for v in views if v not in seen]

    def _quote(self, name: str) -> str:
        """Dialect-aware SQL identifier quoting for the remote DB."""
        try:
            dialect = self._engine.dialect.name
        except Exception:
            dialect = ""
        return f"`{name}`" if dialect in ("mysql", "mariadb") else f'"{name}"'

    def list_catalog_tables(self) -> List[str]:
        """Full remote catalog for preview/selection validation only."""
        return self._all_table_names()

    def get_analysis_tables(self) -> List[str]:
        """Remote tables currently authorized for agent analysis."""
        catalog = self._all_table_names()
        allowed = getattr(self, "_analysis_tables", set())
        return [name for name in catalog if name in allowed]

    def set_analysis_tables(self, table_names: List[str]) -> List[str]:
        """Replace the agent-visible SQL table scope after strict validation."""
        catalog = self._all_table_names()
        catalog_set = set(catalog)
        requested = list(dict.fromkeys(str(name).strip() for name in table_names if str(name).strip()))
        unknown = [name for name in requested if name not in catalog_set]
        if unknown:
            raise ValueError(f"数据库中不存在这些表：{', '.join(unknown)}")
        if len(requested) > 20:
            raise ValueError("一次最多选择 20 张 SQL 分析表")
        self._analysis_tables = set(requested)
        return [name for name in catalog if name in self._analysis_tables]

    def _assert_analysis_scope(self, sql: str) -> List[str]:
        referenced = self._tables_in_sql(sql)
        allowed = set(getattr(self, "_analysis_tables", set()))
        denied = [name for name in referenced if name not in allowed]
        if denied:
            raise PermissionError(
                f"SQL 表未加入当前分析范围：{', '.join(denied)}。请先在数据预览中选择分析表。"
            )
        if not allowed and self._all_table_names():
            raise PermissionError("尚未选择 SQL 分析表，请先在数据预览中选择一张或多张表。")
        return referenced

    def _remote_schema_with_sample(self, table: str) -> str:
        """Return metadata plus at most two remote rows, without COUNT/full pull."""
        cols = self._inspect.get_columns(table)
        lines = [f"  {c['name']}  {c['type']}" for c in cols]
        try:
            from sqlalchemy import MetaData, Table, select
            remote = Table(table, MetaData(), autoload_with=self._engine)
            with self._engine.connect() as conn:
                df = pd.read_sql(select(remote).limit(2), conn)
            if not df.empty:
                lines.append("  -- sample data (first 2 rows) --")
                for row in df.itertuples(index=False, name=None):
                    lines.append("  | " + " | ".join(
                        str(value).replace("\n", " ")[:30] if value is not None else "NULL"
                        for value in row
                    ))
        except Exception as exc:
            log.warning("[SQLDataSource] sample fetch failed for %r: %s", table, exc)
        return f"Table: {table}\n" + "\n".join(lines)

    # ── On-demand table loading ───────────────────────────────────────────────

    def _ensure_loaded(self, table_name: str) -> bool:
        """Load `table_name` from remote DB into DuckDB if not already cached.

        Row-count gate: if the table has more than _LAZY_LOAD_ROW_LIMIT rows it
        is flagged as a "large table" and NOT pulled into DuckDB.  Queries
        against large tables are routed to the remote DB in execute_query().

        Returns True if the table is available in DuckDB after this call,
        False if it is a large table (remote-only) or if loading failed.
        """
        if table_name in self._loaded or table_name in self._cache_tables:
            return True
        if table_name in self._large_tables:
            return False  # already decided: remote-only

        q = self._quote(table_name)
        # Do not run an unbounded COUNT or download a whole unknown table just
        # to decide whether it fits the local cache. A bounded attempt either
        # returns the complete small table or marks this source table remote-only.
        log.info("[SQLDataSource] bounded cache admission for %r", table_name)
        try:
            df = self._read_remote_bounded(f"SELECT * FROM {q}", row_limit=_LAZY_LOAD_ROW_LIMIT)
            # Register directly without _sanitize_df — SQL types are already correct
            # and _sanitize_df's float→datetime heuristic is for Excel files only.
            # The shared "_tmp_sql_" view name makes concurrent loads of different
            # tables race — hold the lock across register→execute→unregister so
            # table A's data can't be picked up by table B's CREATE.
            with self._duck_lock:
                self._duck.register("_tmp_sql_", df)
                self._duck.execute(
                    f'CREATE OR REPLACE TABLE "{table_name}" AS SELECT * FROM _tmp_sql_'
                )
                self._duck.unregister("_tmp_sql_")
                self._loaded.add(table_name)
            log.info("[SQLDataSource] loaded %r → %d rows into DuckDB", table_name, len(df))
            return True
        except Exception as exc:
            self._large_tables.add(table_name)
            log.warning("[SQLDataSource] cache admission rejected %r: %s", table_name, exc)
            return False

    def _read_remote_bounded(self, sql: str, *, row_limit: int = 100_000, byte_limit: int = 64 * 1024 * 1024):
        """Bound the retained result; streaming also depends on the DB driver."""
        from sqlalchemy import text
        import time

        frames, rows, size = [], 0, 0
        started = time.monotonic()
        with self._engine.connect() as connection:
            streamed = connection.execution_options(stream_results=True, max_row_buffer=1024)
            result = streamed.execute(text(sql))
            try:
                columns = list(result.keys())
                while True:
                    cancel = getattr(self, "_query_cancel_check", None)
                    if callable(cancel) and cancel():
                        raise RuntimeError("query_canceled")
                    if time.monotonic() - started > 300:
                        raise ValueError("budget_exceeded: remote query runtime")
                    batch = result.fetchmany(min(1024, max(1, row_limit - rows + 1)))
                    if not batch:
                        break
                    frame = pd.DataFrame.from_records(batch, columns=columns)
                    rows += len(frame)
                    size += int(frame.memory_usage(index=True, deep=True).sum())
                    if rows > row_limit or size > byte_limit:
                        raise ValueError("budget_exceeded: remote result must be filtered or aggregated before download")
                    frames.append(frame)
            finally:
                result.close()
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=columns)

    def get_capabilities(self) -> dict:
        return {"batch_reader": False, "large": True, "immutable": False,
                "requires_table_selection": True, "query_dialect": "duckdb",
                "native_cancel": False, "bounded_result": True}

    def _tables_in_sql(self, sql: str) -> List[str]:
        """Extract table names referenced in a SQL string via sqlglot AST.

        Falls back to the old substring-match heuristic when sqlglot is not
        installed or fails to parse, so existing behaviour is preserved.
        """
        known = set(self._all_table_names())
        if not known:
            return []

        # ── sqlglot AST path ───────────────────────────────────────────────────
        try:
            import sqlglot
            import sqlglot.expressions as exp

            parsed = sqlglot.parse(sql, dialect="duckdb", error_level=sqlglot.ErrorLevel.WARN)
            found: Set[str] = set()
            for stmt in parsed:
                if stmt is None:
                    continue
                for tbl_node in stmt.find_all(exp.Table):
                    tbl_name = tbl_node.name
                    if tbl_name:
                        found.add(tbl_name)
                        found.add(tbl_name.lower())
                        found.add(tbl_name.upper())

            result = [t for t in known if t in found or t.lower() in found or t.upper() in found]
            if result:
                return result
            # If AST found nothing (e.g. all CTEs), fall through to heuristic
        except Exception as exc:
            log.debug("[SQLDataSource] sqlglot table extraction failed (%s), using heuristic", exc)

        # ── Fallback: substring match on known table names ─────────────────────
        sql_upper = sql.upper()
        return [t for t in known if t.upper() in sql_upper]

    def _ensure_sql_tables_loaded(self, sql: str) -> None:
        """Load any tables mentioned in `sql` that aren't in DuckDB yet."""
        for table in self._tables_in_sql(sql):
            if table not in self._loaded and table not in self._cache_tables:
                self._ensure_loaded(table)

    # ── DataSource interface ──────────────────────────────────────────────────

    def get_schema(self) -> str:
        all_tables = self.get_analysis_tables()
        n = len(all_tables)
        MAX_FULL = 20
        parts: List[str] = []

        if n > MAX_FULL:
            loaded_note = f" ({len(self._loaded)} 张已缓存到 DuckDB)" if self._loaded else ""
            parts.append(
                f"[Database schema — {n} tables total{loaded_note}. "
                f"Full column details shown for first {MAX_FULL} tables. "
                f"Use get_table_detail(table_name) for any other table.]\n"
                f"All tables: {', '.join(all_tables)}"
            )
            detail_tables = all_tables[:MAX_FULL]
        else:
            detail_tables = all_tables

        for table in detail_tables:
            cached = " [已缓存]" if table in self._loaded else ""
            try:
                detail = self._remote_schema_with_sample(table)
                if cached:
                    detail = detail.replace(f"Table: {table}", f"Table: {table}{cached}", 1)
                parts.append(detail)
            except Exception:
                parts.append(f"Table: {table}{cached}  (schema unavailable)")

        # Analysis cache tables always shown in full
        for t in sorted(self._cache_tables):
            try:
                with self._duck_lock:
                    rows = self._duck.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    schema = _table_schema_str(self._duck, t, rows)
                parts.append(schema)
            except Exception:
                parts.append(f"Table: {t}  (analysis cache)")

        return "\n\n".join(parts) if parts else ""

    def get_table_detail(self, table_name: str) -> str:
        """Full column list + row count for a single table."""
        if table_name not in set(self.get_analysis_tables()) and table_name not in self._cache_tables:
            return f"Error: SQL 表 {table_name} 未加入当前分析范围。"
        try:
            self._inspect.clear_cache()
        except Exception:
            pass

        # If already in DuckDB, get row count from there (fast)
        row_hint = ""
        if table_name in self._loaded:
            try:
                with self._duck_lock:
                    total = self._duck.execute(
                        f'SELECT COUNT(*) FROM "{table_name}"'
                    ).fetchone()[0]
                row_hint = f"  ({total:,} rows — cached in DuckDB)"
            except Exception:
                pass
        else:
            try:
                from sqlalchemy import text as _text
                q = self._quote(table_name)
                with self._engine.connect() as _c:
                    total = _c.execute(_text(f"SELECT COUNT(*) FROM {q}")).scalar()
                row_hint = f"  ({total:,} rows)"
            except Exception:
                pass

        try:
            detail = self._remote_schema_with_sample(table_name)
            return detail.replace(f"Table: {table_name}", f"Table: {table_name}{row_hint}", 1)
        except Exception as exc:
            return f"Table: {table_name}  — error: {exc}"

    def execute_query(self, sql: str) -> Tuple[pd.DataFrame, str]:
        """Execute SQL — automatically loads referenced tables into DuckDB first.

        Large-table routing: if any table referenced in `sql` was flagged as
        too big to pull into DuckDB, the query is sent to the remote DB instead.
        The result is then registered as a temporary view in DuckDB so that
        subsequent analysis tables can JOIN against it.

        A6: write SQL never touches the remote DB — it executes only against
        the local in-memory DuckDB cache (副 sheet semantics).

        Unlike ExcelDataSource / WorkspacePersistentSource, SQLDataSource does
        NOT build a separate shadow snapshot.  Those sources protect an on-disk
        *original* (the .duckdb file) by copying it into a throwaway :memory:
        connection and redirecting writes there.  SQLDataSource has no on-disk
        original to protect — the remote DB is read-only by construction (the
        "write never falls back to remote" rule below) and self._duck is already
        a session-scoped :memory: cache.  So write SQL mutates the cache in
        place: an UPDATE on a cached source table changes what subsequent reads
        see.  This is intended as ephemeral analytical transformation, and each
        session gets its own _new_conn() so there is no cross-session leakage.

        Note: queries on a SQLDataSource always run on the request thread —
        they never go through the Workspace-only background query path. A remote
        engine can't be cheaply probed for row estimates, so large reads may
        block without a progress UI.
        """
        # Identify which known tables this SQL references
        try:
            referenced = self._assert_analysis_scope(sql)
        except PermissionError as exc:
            return pd.DataFrame(), str(exc)

        writing = is_write_sql(sql)

        # Separate large tables (remote-only) from small ones (pull into DuckDB)
        large_refs = [t for t in referenced if t in self._large_tables]
        for t in referenced:
            if t not in self._large_tables and t not in self._loaded and t not in self._cache_tables:
                self._ensure_loaded(t)

        # Cache admission can discover a table is large during this very call.
        large_refs = [t for t in referenced if t in self._large_tables]
        # If any large table is involved, run the whole query on the remote DB
        if large_refs:
            if writing:
                return pd.DataFrame(), (
                    "写操作不能在远程大表上执行（大表未缓存到本地）。"
                    "请先用 query_data 把需要的子集拉成本地分析表"
                    "（CREATE TABLE ... AS SELECT ... WHERE ...），再对副本执行写操作。"
                )
            log.info(
                "[SQLDataSource] large table(s) %s in query — routing to remote DB",
                large_refs,
            )
            try:
                df = self._read_remote_bounded(sql)
                # Register result as a temporary view so downstream analysis can use it.
                # The shared view name "_large_query_result_" needs the lock to avoid
                # two concurrent large-table queries clobbering each other's result.
                _view_name = "_large_query_result_"
                with self._duck_lock:
                    self._duck.register(_view_name, df)
                return df, ""
            except Exception as exc:
                return pd.DataFrame(), str(exc)

        # All referenced tables are in DuckDB — run locally. A6: writes stay
        # here and never fall back to the remote engine.
        with self._duck_lock:
            df, err = _query(self._duck, sql)
        if not err:
            return df, ""
        if writing:
            return df, err

        # DuckDB failed — fall back to remote DB for safety (reads only)
        log.warning("[SQLDataSource] DuckDB query failed (%s), trying remote DB", err)
        try:
            return self._read_remote_bounded(sql), ""
        except Exception as exc:
            return pd.DataFrame(), str(exc)

    def create_analysis_table(self, sql: str, table_name: str = "analysis_data",
                              _df=None) -> str:
        """Create a derived/analysis table in DuckDB."""
        if _df is not None:
            with self._duck_lock:
                _register(self._duck, table_name, _df)
                schema_str = _table_schema_str(self._duck, table_name, len(_df))
            rows = len(_df)
        else:
            # Ensure source tables in this SQL are loaded first
            try:
                self._assert_analysis_scope(sql)
            except PermissionError as exc:
                return f"Error building analysis table: {exc}"
            self._ensure_sql_tables_loaded(sql)
            try:
                with self._duck_lock:
                    self._duck.execute(
                        f'CREATE OR REPLACE TABLE "{table_name}" AS ({sql})'
                    )
                    rows = self._duck.execute(
                        f'SELECT COUNT(*) FROM "{table_name}"'
                    ).fetchone()[0]
                    schema_str = _table_schema_str(self._duck, table_name, rows)
            except Exception as exc:
                return f"Error building analysis table: {exc}"

        self._cache_tables.add(table_name)
        return schema_str

    def list_tables(self) -> List[str]:
        """Agent-visible selected source tables + analysis cache tables."""
        tables = self.get_analysis_tables()
        for t in sorted(self._cache_tables):
            if t not in tables:
                tables.append(t)
        return tables

    def get_preview(self) -> List[dict]:
        result = []

        # Analysis cache tables (DuckDB)
        for t in sorted(self._cache_tables):
            try:
                with self._duck_lock:
                    cols  = [r[0] for r in self._duck.execute(f'DESCRIBE "{t}"').fetchall()]
                    total = self._duck.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                result.append({"name": f"[分析表] {t}", "columns": cols, "total_rows": total})
            except Exception:
                continue

        # Source tables — metadata only.  Opening the preview must stay cheap:
        # do not run COUNT(*) for every remote table and do not pull row data.
        for t in self._all_table_names():
            if t in self._loaded:
                try:
                    with self._duck_lock:
                        cols  = [r[0] for r in self._duck.execute(f'DESCRIBE "{t}"').fetchall()]
                        total = self._duck.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    result.append({"name": t, "columns": cols, "total_rows": total})
                except Exception:
                    result.append({"name": t, "columns": [], "total_rows": None})
            else:
                try:
                    cols = [c["name"] for c in self._inspect.get_columns(t)]
                    result.append({"name": t, "columns": cols, "total_rows": None})
                except Exception:
                    result.append({"name": t, "columns": [], "total_rows": None})

        return result

    def get_table_schema(self, table_name: str) -> dict:
        """Inspect only the requested table without caching stale remote columns."""
        try:
            if table_name.startswith("[分析表] "):
                real_name = table_name[len("[分析表] "):]
                with self._duck_lock:
                    rows = self._duck.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = ? ORDER BY ordinal_position", [real_name],
                    ).fetchall()
                columns = [str(row[0]) for row in rows]
            else:
                from sqlalchemy import inspect
                columns = [str(column["name"]) for column in inspect(self._engine).get_columns(table_name)]
            return {"name": table_name, "columns": columns, "schema_available": bool(columns)}
        except Exception as exc:
            return {"name": table_name, "columns": [], "schema_available": False, "error": str(exc)}

    def get_preview_table(self, table_name: str, max_rows: int = 100) -> dict:
        # Analysis cache
        if table_name.startswith("[分析表] "):
            real = table_name[len("[分析表] "):]
            if real not in self._cache_tables:
                return {'name': table_name, 'columns': [], 'rows': [], 'total_rows': 0, 'error': 'unknown_table'}
            with self._duck_lock:
                return _preview_table_dict(self._duck, real, table_name, max_rows)

        # Source-table preview is always a bounded remote query.  In particular,
        # it must not call _ensure_loaded(): asking to see 100 rows should never
        # download a complete remote table into DuckDB as a side effect.
        try:
            from sqlalchemy import MetaData, Table, select
            remote_table = Table(table_name, MetaData(), autoload_with=self._engine)
            stmt = select(remote_table).limit(max_rows)
            with self._engine.connect() as conn:
                df = pd.read_sql(stmt, conn)
        except Exception as exc:
            return {"name": table_name, "columns": [], "rows": [], "total_rows": None,
                    "error": str(exc)}

        rows = [["" if v is None else str(v) for v in row] for row in df.itertuples(index=False)]
        return {"name": table_name, "columns": list(df.columns),
                "rows": rows, "total_rows": None}

    # ── Cache inspection ──────────────────────────────────────────────────────

    def cache_status(self) -> dict:
        """Return info about what's currently cached in DuckDB."""
        return {
            "loaded_tables": sorted(self._loaded),
            "large_tables": sorted(self._large_tables),
            "analysis_tables": sorted(self._cache_tables),
            "total_cached": len(self._loaded) + len(self._cache_tables),
            "row_limit": _LAZY_LOAD_ROW_LIMIT,
        }
