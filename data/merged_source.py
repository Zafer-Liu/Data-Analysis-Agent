#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MergedDataSource — 多数据源虚拟合并层。

当多个活跃数据源存在同名表（列名相同、表名相同）时，单一数据源无法
支持跨源 JOIN / UNION。本模块在一个新的 DuckDB 连接中，将所有活跃数
据源的表以 ``src{N}__<tablename>`` 的带前缀格式注册，使得 LLM 可以写出
跨源 SQL，且所有执行都在同一个 DuckDB 引擎内完成。

使用方式
--------
由 ``data/session.py`` 的 ``ChatSession.get_merged_source()`` 按需创建
并缓存；``agent/tools_data.py`` 中的 ``_route_query`` 检测到 SQL 含
``src{N}__`` 前缀时自动切换到该对象执行。

生命周期
--------
- 每次数据源列表变化（add / remove / toggle）都应调用 ``invalidate()``，
  下次查询时会重建合并连接。
- 单数据源时永远不需要此对象（``session.py`` 保证不创建）。
"""
import logging
import re
import threading
import tempfile
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from infrastructure.duckdb_policy import check_duckdb_table_access
from .sources._utils import (
    _new_conn,
    _table_schema_str,
    _query,
    _register,
)
from .sources.base import DataSource

log = logging.getLogger(__name__)


class MergedDataSource(DataSource):
    """虚拟合并数据源：将 N 个 DataSource 的表以 src{N}__ 前缀注册到同一
    个 DuckDB 连接，支持跨源 JOIN / UNION。

    Parameters
    ----------
    sources : list of DataSource
        已激活的数据源列表，顺序决定前缀编号（1-based）。
    """

    def __init__(self, sources: List[DataSource]):
        if len(sources) < 2:
            raise ValueError("MergedDataSource 至少需要 2 个数据源")

        from .dataset_manifest import validate_manifest

        self.name = "merged"
        self._sources = sources
        snapshot_paths = set()
        for source in sources:
            handle = getattr(source, "handle", None)
            if handle is not None:
                root = Path(handle.root).resolve(strict=True)
                manifest = validate_manifest(handle.manifest, root=root, verify_files=False)
                snapshot_paths.update(root / entry["relative_path"] for entry in manifest["files"]
                                      if entry["format"] == "parquet")
        self._spill_directory = tempfile.TemporaryDirectory(prefix="baa-merged-")
        self._conn = _new_conn(trusted_snapshot_paths=snapshot_paths, spill_directory=self._spill_directory.name)
        self._lock = threading.RLock()
        self._registered: set[str] = set()
        self._conn.execute("SET memory_limit='512MiB'")
        self._conn.execute("SET threads=2")
        self._spill_limit_enforced = False
        try:
            self._conn.execute("SET max_temp_directory_size='8GiB'")
            self._spill_limit_enforced = True
        except Exception:
            log.info("[MergedDS] temporary storage limit is unavailable in this engine")

        # 已注册的带前缀表名 → (src_index, bare_table_name)
        self._prefix_map: Dict[str, Tuple[int, str]] = {}
        # 大小写不敏感查找：casefold 表名 → 规范化带前缀表名
        self._prefix_lookup: Dict[str, str] = {}
        # 分析/派生表（写入合并连接）
        self._analysis_tables: List[str] = []

        self._build()

    # ── 内部构建 ──────────────────────────────────────────────────────────────

    def _build(self) -> None:
        """Index metadata only. Materialize only tables a query actually uses."""
        self.refresh_catalog()

    def _drop_registered_object(self, name: str) -> None:
        quoted = '"' + str(name).replace('"', '""') + '"'
        for stmt in (f"DROP VIEW IF EXISTS {quoted}", f"DROP TABLE IF EXISTS {quoted}"):
            try:
                self._conn.execute(stmt)
            except Exception:
                pass

    def refresh_catalog(self) -> None:
        """Synchronize the prefixed table index with current tables on each source."""
        with self._lock:
            new_map: Dict[str, Tuple[int, str]] = {}
            new_lookup: Dict[str, str] = {}
            for index, source in enumerate(self._sources, 1):
                try:
                    tables = source.list_tables()
                except Exception as exc:
                    log.warning("[MergedDS] source catalog unavailable: %s", type(exc).__name__)
                    tables = []
                for table in tables:
                    prefixed = f"src{index}__{table}"
                    new_map[prefixed] = (index, table)
                    new_lookup[prefixed.casefold()] = prefixed
            for old_prefixed in list(self._registered):
                if old_prefixed not in new_map:
                    self._registered.discard(old_prefixed)
                    self._drop_registered_object(old_prefixed)
            self._prefix_map = new_map
            self._prefix_lookup = new_lookup

    def invalidate_source_table(self, source, table_name: str) -> None:
        """Drop a cached copy of one source table so the next query re-materializes it."""
        with self._lock:
            index = next((i for i, s in enumerate(self._sources, 1) if s is source), None)
            if index is not None:
                target_folded = f"src{index}__{table_name}".casefold()
                for reg in list(self._registered):
                    if reg.casefold() == target_folded:
                        self._registered.discard(reg)
                        self._drop_registered_object(reg)
            self.refresh_catalog()

    def _prepare_query(self, sql: str) -> None:
        import sqlglot
        from sqlglot import expressions as exp

        statements = sqlglot.parse(sql, read="duckdb", error_level=sqlglot.ErrorLevel.RAISE)
        if len(statements) != 1 or statements[0] is None:
            raise ValueError("Expected a single SQL statement")
        parsed = statements[0]
        check_duckdb_table_access(parsed, exp)
        cte_names = {cte.alias_or_name.casefold() for cte in parsed.find_all(exp.CTE)}
        refreshed = False
        for table in parsed.find_all(exp.Table):
            if not table.db and not table.catalog and table.name.casefold() in cte_names:
                continue
            folded = table.name.casefold()
            if folded not in self._prefix_lookup and not refreshed and re.match(r"(?i)^src\d+__", table.name):
                self.refresh_catalog()
                refreshed = True
            canonical = self._prefix_lookup.get(folded)
            if canonical is None or canonical in self._registered:
                continue
            index, bare = self._prefix_map[canonical]
            source = self._sources[index - 1]
            handle = getattr(source, "handle", None)
            if handle is not None:
                if not self._spill_limit_enforced:
                    raise ValueError("A supported DuckDB engine with bounded spill storage is required for dataset joins")
                root = Path(handle.root).resolve(strict=True)
                files = handle.manifest.get("files", [])
                paths = []
                for item in files:
                    if item.get("table") and item["table"] != bare:
                        continue
                    relative = item.get("relative_path")
                    if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
                        raise ValueError("Invalid immutable dataset file")
                    candidate = root / relative
                    if candidate.is_symlink() or not candidate.resolve(strict=True).is_relative_to(root) or not candidate.is_file():
                        raise ValueError("Dataset file is unavailable or changed")
                    if candidate.suffix.lower() != ".parquet":
                        raise ValueError("Merged datasets require immutable Parquet snapshots")
                    paths.append(str(candidate))
                if not paths:
                    raise ValueError("Dataset has no committed Parquet files for this table")
                self._conn.read_parquet(paths).create_view(canonical, replace=True)
            else:
                loaded = getattr(source, "_loaded", None)
                if loaded is not None and bare not in loaded and bare not in getattr(source, "_cache_tables", set()):
                    raise ValueError("Materialize a bounded remote query as a dataset before a cross-source JOIN")
                capabilities = source.get_capabilities() if callable(getattr(source, "get_capabilities", None)) else {}
                if capabilities.get("native_query") or capabilities.get("cluster"):
                    raise ValueError("Materialize a bounded cluster result before a cross-source JOIN")
                quoted = '"' + bare.replace('"', '""') + '"'
                frame, error = source.execute_query(f"SELECT * FROM {quoted}")
                if error:
                    raise ValueError(error)
                if len(frame) > 100_000 or int(frame.memory_usage(index=True, deep=True).sum()) > 64 * 1024 * 1024:
                    raise ValueError("budget_exceeded: create an immutable dataset before merging large sources")
                _register(self._conn, canonical, frame)
            self._registered.add(canonical)

    def get_capabilities(self) -> dict:
        return {"batch_reader": True, "large": True, "immutable": False,
                "query_dialect": "duckdb", "bounded_result": True}

    # ── DataSource interface ──────────────────────────────────────────────────

    @property
    def analysis_table_names(self) -> tuple[str, ...]:
        """Only unprefixed tables created on this connection, not source views."""
        with self._lock:
            return tuple(self._analysis_tables)

    def get_analysis_schema(self, table_name: Optional[str] = None) -> str:
        """Read derived metadata without replacing the session's original source schemas."""
        parts = []
        with self._lock:
            for name in self._analysis_tables:
                if table_name is not None and name.casefold() != table_name.casefold():
                    continue
                try:
                    rows = self._conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                    parts.append(_table_schema_str(self._conn, name, rows))
                except Exception as exc:
                    log.warning("[MergedDS] analysis schema unavailable: %s", type(exc).__name__)
        return "\n\n".join(parts)

    def get_schema(self) -> str:
        """返回合并连接中所有带前缀表的 schema，按数据源分组展示。"""
        self.refresh_catalog()
        parts: List[str] = []

        # 按数据源分组
        src_sections: Dict[int, List[str]] = {i: [] for i in range(1, len(self._sources) + 1)}
        for prefixed, (idx, _) in self._prefix_map.items():
            src_sections[idx].append(prefixed)

        for idx, src in enumerate(self._sources, start=1):
            table_parts: List[str] = []
            for prefixed in sorted(src_sections.get(idx, [])):
                try:
                    _index, bare = self._prefix_map[prefixed]
                    metadata = src.get_table_schema(bare)
                    columns = metadata.get("columns") or []
                    table_parts.append(f"Table: {prefixed}\n  " + ", ".join(str(column) for column in columns))
                except Exception:
                    table_parts.append(f"Table: {prefixed}  (metadata unavailable)")
            if table_parts:
                header = (
                    f"=== 数据源 {idx}: {getattr(src, 'name', '未命名')} ===\n"
                    f"  [NOTE: use prefix src{idx}__ for all table names, "
                    f"e.g. SELECT * FROM \"src{idx}__<table_name>\"]"
                )
                parts.append(header + "\n" + "\n\n".join(table_parts))

        derived = self.get_analysis_schema()
        if derived:
            parts.append(derived)

        return "\n\n".join(parts) if parts else "No tables in merged source."

    def execute_query(self, sql: str) -> Tuple[pd.DataFrame, str]:
        """在合并连接上执行 SQL。SQL 中的表名应使用 src{N}__ 前缀。"""
        try:
            import pyarrow as pa
            batches, count, size = [], 0, 0
            for batch in self.execute_query_batches(sql):
                count += batch.num_rows
                size += batch.nbytes
                if count > 100_000 or size > 64 * 1024 * 1024:
                    return pd.DataFrame(), "budget_exceeded: aggregate or materialize the merged result"
                batches.append(batch)
            if batches:
                return pa.Table.from_batches(batches).to_pandas(types_mapper=pd.ArrowDtype), ""
            return pd.DataFrame(), ""
        except Exception as exc:
            return pd.DataFrame(), str(exc)

    def execute_query_batches(self, sql: str, *, budget=None, cancel=None):
        from infrastructure.resource_budget import query_memory_settings
        with self._lock:
            self._prepare_query(sql)
            # The spill directory may be memory-backed; keep buffer and spill inside available memory.
            memory_limit, temp_limit = query_memory_settings(512 << 20, 8 << 30)
            self._conn.execute(f"SET memory_limit='{memory_limit}B'")
            if self._spill_limit_enforced:
                self._conn.execute(f"SET max_temp_directory_size='{temp_limit}B'")
            reader = self._conn.execute(sql).fetch_record_batch(rows_per_batch=4096)
            try:
                for batch in reader:
                    if cancel is not None and cancel():
                        self._conn.interrupt()
                        raise RuntimeError("Query canceled")
                    yield batch
            finally:
                reader.close()

    def create_analysis_table(self, sql: str, table_name: str = "analysis_data",
                              _df=None) -> str:
        """在合并连接中创建派生/分析表，供后续查询使用。"""
        if not isinstance(table_name, str) or not table_name.strip() or '"' in table_name:
            return 'Error building analysis table: expected an unquoted table name'
        if re.match(r'^src\d+__', table_name, re.IGNORECASE):
            return 'Error building analysis table: srcN__ prefixes are reserved for input tables'
        with self._lock:
            if _df is not None:
                _register(self._conn, table_name, _df)
                rows = len(_df)
            else:
                try:
                    self._prepare_query(sql)
                    self._conn.execute(
                        f'CREATE OR REPLACE TABLE "{table_name}" AS ({sql})'
                    )
                    rows = self._conn.execute(
                        f'SELECT COUNT(*) FROM "{table_name}"'
                    ).fetchone()[0]
                except Exception as exc:
                    return f"Error building analysis table: {exc}"

            # DuckDB resolves quoted names case-insensitively, including replacements.
            if not any(name.casefold() == table_name.casefold() for name in self._analysis_tables):
                self._analysis_tables.append(table_name)
            return _table_schema_str(self._conn, table_name, rows)

    def list_tables(self) -> List[str]:
        """返回合并连接中所有可查询的表名（含前缀 + 分析表）。"""
        self.refresh_catalog()
        return list(self._prefix_map.keys()) + list(self._analysis_tables)

    def get_preview(self) -> List[dict]:
        self.refresh_catalog()
        result = []
        for prefixed, (index, bare) in sorted(self._prefix_map.items()):
            try:
                metadata = self._sources[index - 1].get_table_schema(bare)
                result.append({"name": prefixed, "columns": metadata.get("columns") or [], "total_rows": None})
            except Exception:
                result.append({"name": prefixed, "columns": [], "total_rows": None})
        return result

    def get_preview_table(self, table_name: str, max_rows: int = 100) -> dict:
        from .sources._utils import _preview_table_dict
        with self._lock:
            self.refresh_catalog()
            canonical = self._prefix_lookup.get(table_name.casefold())
            if canonical is None:
                canonical = next(
                    (name for name in self._analysis_tables if name.casefold() == table_name.casefold()),
                    None,
                )
            if canonical is None:
                return {"name": table_name, "columns": [], "rows": [], "error": "Table is unavailable"}
            quoted = '"' + canonical.replace('"', '""') + '"'
            self._prepare_query(f"SELECT * FROM {quoted} LIMIT 0")
            return _preview_table_dict(self._conn, canonical, table_name, min(100, max(1, max_rows)))

    # ── 辅助方法 ──────────────────────────────────────────────────────────────

    def has_table(self, prefixed_name: str) -> bool:
        """判断合并连接中是否存在某个带前缀的表。"""
        self.refresh_catalog()
        folded = prefixed_name.casefold()
        return folded in self._prefix_lookup or any(
            name.casefold() == folded for name in self._analysis_tables
        )

    def src_count(self) -> int:
        return len(self._sources)

    def invalidate(self) -> None:
        """关闭合并连接（数据源变化时调用），下次使用时由 session 重建。"""
        try:
            self._conn.close()
        finally:
            self._spill_directory.cleanup()
        log.info("[MergedDS] invalidated")

    close = invalidate
