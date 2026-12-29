#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared DuckDB / DataFrame helpers used by every data source.

These were originally module-level helpers in `data.connector`. They are
intentionally underscore-prefixed and not re-exported — concrete sources
import them directly.
"""
import datetime
import decimal
import logging
import re
from typing import List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

log = logging.getLogger(__name__)


# ── Identifier / column helpers ──────────────────────────────────────────────

def _clean_identifier(raw: str) -> str:
    """Turn an arbitrary string into a safe DuckDB/SQL identifier."""
    if isinstance(raw, (tuple, list)):
        raw = "_".join(str(x) for x in raw)
    s = str(raw).strip()
    s = re.sub(r"[^\w]+", "_", s, flags=re.UNICODE)
    s = s.strip("_")
    if s and s[0].isdigit():
        s = "_" + s
    return s or "col"


def _dedup_columns(cols: List[str]) -> List[str]:
    """Append _2, _3 … to duplicate column names."""
    seen: dict = {}
    used: set = set()
    reserved = set(cols)
    result = []
    for c in cols:
        if c not in seen:
            seen[c] = 1
            used.add(c)
            result.append(c)
        else:
            seen[c] += 1
            candidate = f"{c}_{seen[c]}"
            while candidate in used or candidate in reserved:
                seen[c] += 1
                candidate = f"{c}_{seen[c]}"
            used.add(candidate)
            result.append(candidate)
    return result


def _detect_header_row(rows: list, scan: int = 10) -> int:
    """Return the index of the most likely header row within the first `scan` rows.

    Strategy (conservative-first):
    1. Row 0 is the default — most sheets have headers at the top.
    2. Only look further if row 0 is "obviously bad": all cells are empty,
       all cells are numeric, or more than half the cells are empty.
    3. Among candidate rows, prefer the first one that has the most non-empty,
       non-numeric cells AND whose non-empty cell count is notably better
       than row 0 (require at least 2× improvement to avoid false positives).

    This avoids mis-detecting data rows as headers when the actual header is
    row 0 but contains short strings or numbers mixed with text.
    """
    if not rows:
        return 0

    def _score(row):
        non_empty = [str(c).strip() for c in row if str(c).strip()]
        text_cells = [
            c for c in non_empty
            if not c.replace(".", "").replace("-", "").replace("%", "").replace(",", "").isdigit()
        ]
        return len(text_cells), len(non_empty)

    text0, nonempty0 = _score(rows[0])
    total_cols = max(len(rows[0]), 1)

    # Row 0 is clearly good → use it immediately
    if nonempty0 >= total_cols * 0.5 and text0 >= 2:
        return 0

    # Row 0 is mostly empty or all-numeric → scan for better header
    best_idx, best_text = 0, text0
    for i, row in enumerate(rows[1:scan], start=1):
        text_i, nonempty_i = _score(row)
        # Require a clear improvement over row 0 to switch
        if text_i > best_text and text_i >= 2:
            best_text = text_i
            best_idx = i

    return best_idx


# ── DuckDB connection / registration ─────────────────────────────────────────

def _new_conn(database=":memory:", *, trusted_snapshot_paths=(), spill_directory=None) -> duckdb.DuckDBPyConnection:
    """Open a query connection; only trusted, exact snapshot paths may be read."""
    paths = sorted({str(path) for path in trusted_snapshot_paths})
    config = {
        "threads": "4",
        "autoinstall_known_extensions": "false",
        "autoload_known_extensions": "false",
    }
    # DuckDB locks temp_directory once external access is disabled. Configure
    # private spill storage first, then lock down the connection before use.
    if spill_directory is not None:
        config["temp_directory"] = str(spill_directory)
    elif not paths:
        config["enable_external_access"] = "false"
    conn = duckdb.connect(str(database), config=config)
    if paths or spill_directory is not None:
        try:
            if paths:
                conn.execute("SET allowed_paths = ?", [paths])
            conn.execute("SET enable_external_access = false")
        except BaseException:
            conn.close()
            raise
    return conn


def _is_missing(v) -> bool:
    if v is None or v is pd.NA or v is pd.NaT:
        return True
    if isinstance(v, (float, np.floating)):
        return bool(np.isnan(v))
    return False


def _sanitize_df(df: pd.DataFrame) -> pd.DataFrame:
    """
    修复 DuckDB 无法自动 cast 的列类型，避免 "Failed to cast value: DOUBLE -> TIMESTAMP" 等错误。

    主要场景：
    1. 保留 PyArrow / pandas 扩展类型（DECIMAL、可空整数/布尔、DATE 等），避免降级为 object/VARCHAR。
    2. object 列混合了 datetime / Timestamp / date 值，DuckDB 同样可能出错。
    """
    df = df.copy()
    for col in df.columns:
        s = df[col]
        dtype = s.dtype

        # ── 1. 保留 PyArrow / nullable / 分类 / 时区等扩展类型 ──────────────
        if isinstance(dtype, pd.api.extensions.ExtensionDtype):
            if (
                isinstance(dtype, (pd.ArrowDtype, pd.StringDtype, pd.CategoricalDtype, pd.DatetimeTZDtype))
                or pd.api.types.is_numeric_dtype(dtype)
                or pd.api.types.is_bool_dtype(dtype)
            ):
                continue
            if hasattr(dtype, "numpy_dtype"):
                if not s.isna().any():
                    try:
                        df[col] = s.astype(dtype.numpy_dtype)
                    except Exception:
                        df[col] = s.astype(object)
                else:
                    df[col] = s.astype(object)
            continue
        elif hasattr(dtype, "numpy_dtype"):
            if not s.isna().any():
                try:
                    df[col] = s.astype(dtype.numpy_dtype)
                    s = df[col]
                    dtype = s.dtype
                except Exception:
                    df[col] = s.astype(object)
                    continue
            else:
                df[col] = s.astype(object)
                continue

        # ── 2. object 列：处理含有 datetime / Timestamp / date 的列 ─────────
        if dtype == object:
            non_null = [v for v in s if not _is_missing(v)]
            if not non_null:
                continue
            has_dt = any(isinstance(v, (pd.Timestamp, datetime.datetime)) for v in non_null)
            has_date = any(
                isinstance(v, datetime.date) and not isinstance(v, datetime.datetime)
                for v in non_null
            )
            if has_dt:
                all_dt = all(isinstance(v, (pd.Timestamp, datetime.datetime, datetime.date)) for v in non_null)
                if all_dt:
                    try:
                        df[col] = pd.to_datetime(s, errors="coerce")
                    except Exception:
                        df[col] = pd.Series(
                            [
                                None if _is_missing(v) else (v.isoformat() if hasattr(v, "isoformat") else str(v))
                                for v in s
                            ],
                            index=s.index,
                            dtype=object,
                        )
                else:
                    def _to_str(v):
                        if _is_missing(v):
                            return None
                        if hasattr(v, "strftime"):
                            return v.strftime("%Y-%m-%d")
                        return str(v)
                    df[col] = pd.Series([_to_str(v) for v in s], index=s.index, dtype=object)
            elif has_date:
                all_date = all(
                    isinstance(v, datetime.date) and not isinstance(v, datetime.datetime)
                    for v in non_null
                )
                if all_date:
                    df[col] = pd.Series(
                        [None if _is_missing(v) else v for v in s],
                        index=s.index,
                        dtype=object,
                    )
                else:
                    def _to_date_str(v):
                        if _is_missing(v):
                            return None
                        if hasattr(v, "strftime"):
                            return v.strftime("%Y-%m-%d")
                        return str(v)
                    df[col] = pd.Series([_to_date_str(v) for v in s], index=s.index, dtype=object)
            continue

    return df


def _coerce_problem_columns(df: pd.DataFrame) -> pd.DataFrame:
    """将 object 列中非纯类型的字符串/混合列统一转为纯字符串，同时保留精确数值/布尔/日期/Decimal。

    DuckDB 在推断 schema 时，如果某列值形如 '11  002142  7.44'（数字+空格），
    会误判为 DOUBLE 并尝试 cast，导致 InvalidInputException。
    通过提前将字符串或混合类型的 object 列强制转为 str/None，让 DuckDB 将其识别为 VARCHAR。
    """
    df = df.copy()
    for col in df.columns:
        if df[col].dtype != object:
            continue
        values = list(df[col])
        non_null = [v for v in values if not _is_missing(v)]
        if not non_null:
            continue
        # 纯 datetime / date 列已在 _sanitize_df 处理
        if all(isinstance(v, (pd.Timestamp, datetime.datetime, datetime.date)) for v in non_null):
            continue
        # 纯 bool 列（必须在 int 前判断，因为 isinstance(True, int) is True）
        if all(isinstance(v, (bool, np.bool_)) for v in non_null):
            df[col] = pd.Series(
                [pd.NA if _is_missing(v) else bool(v) for v in values],
                index=df.index,
                dtype="boolean",
            )
            continue
        # 纯 Decimal 列
        if all(isinstance(v, decimal.Decimal) for v in non_null):
            if all(v.is_finite() for v in non_null):
                df[col] = pd.Series(
                    [None if _is_missing(v) else v for v in values],
                    index=df.index,
                    dtype=object,
                )
            else:
                df[col] = pd.Series(
                    [np.nan if _is_missing(v) else float(v) for v in values],
                    index=df.index,
                    dtype="float64",
                )
            continue
        # 纯数值列（int / float / Decimal 混合）
        if all(
            isinstance(v, (int, float, np.integer, np.floating, decimal.Decimal))
            and not isinstance(v, (bool, np.bool_))
            for v in non_null
        ):
            if all(isinstance(v, (int, np.integer)) for v in non_null) and all(
                -(2**63) <= int(v) < 2**63 for v in non_null
            ):
                df[col] = pd.Series(
                    [pd.NA if _is_missing(v) else int(v) for v in values],
                    index=df.index,
                    dtype="Int64",
                )
            else:
                df[col] = pd.Series(
                    [np.nan if _is_missing(v) else float(v) for v in values],
                    index=df.index,
                    dtype="float64",
                )
            continue
        # 其余 object 列（纯字符串含空格数字串、混合类型、dict/list 等）统一转为 str/None
        df[col] = pd.Series(
            [None if _is_missing(v) else str(v) for v in values],
            index=df.index,
            dtype=object,
        )
    return df


def numeric_column_names(df: pd.DataFrame) -> List[str]:
    """Return numeric column names including Arrow DECIMAL and object(Decimal) columns."""
    result: List[str] = []
    for col in df.columns:
        s = df[col]
        dtype = s.dtype
        if pd.api.types.is_bool_dtype(dtype):
            continue
        if pd.api.types.is_numeric_dtype(dtype):
            result.append(col)
            continue
        if dtype == object:
            non_null = [v for v in s if not _is_missing(v)]
            if non_null and all(
                isinstance(v, (decimal.Decimal, int, float, np.integer, np.floating))
                and not isinstance(v, (bool, np.bool_))
                for v in non_null
            ):
                result.append(col)
    return result


def to_float_series(series: pd.Series) -> pd.Series:
    """Convert numeric / Arrow DECIMAL / object(Decimal) series to float64 preserving nulls.

    Pandas 3.0's ``pd.to_numeric`` drops nulls inside ``decimal128[pyarrow]``
    and raises a length mismatch error.
    """
    dtype = series.dtype
    if isinstance(dtype, pd.ArrowDtype):
        try:
            import pyarrow as pa
            if pa.types.is_decimal(dtype.pyarrow_dtype):
                return series.astype("float64")
        except Exception:
            pass
    if dtype == object:
        vals = [
            np.nan if _is_missing(v) else float(v)
            if isinstance(v, (decimal.Decimal, int, float, np.integer, np.floating))
            and not isinstance(v, (bool, np.bool_))
            else np.nan
            for v in series
        ]
        return pd.Series(vals, index=series.index, dtype="float64", name=series.name)
    return pd.to_numeric(series, errors="coerce")


def promote_numeric_columns(
    df: pd.DataFrame, columns: Optional[List[str]] = None
) -> pd.DataFrame:
    """Promote text columns whose non-empty values are all numeric, preserving leading-zero IDs."""
    targets = list(columns) if columns is not None else list(df.columns)
    for col in targets:
        if col not in df.columns:
            continue
        if pd.api.types.is_numeric_dtype(df[col]) or pd.api.types.is_bool_dtype(df[col]):
            continue
        raw = df[col].dropna().astype(str).str.strip()
        non_empty = raw[raw.ne("")]
        if non_empty.empty:
            continue
        # Preserve leading-zero identifiers such as '00123' or '0105'.
        if non_empty.str.fullmatch(r"[+-]?0\d+").any():
            continue
        cleaned = non_empty.str.replace(r"^([+-]?0),(\d+)$", r"\1.\2", regex=True)
        grouped = cleaned.str.fullmatch(r"[+-]?[1-9]\d{0,2}(?:,\d{3})+(?:\.\d+)?")
        cleaned = cleaned.where(~grouped, cleaned.str.replace(",", "", regex=False))
        numbers = pd.to_numeric(cleaned, errors="coerce")
        if numbers.notna().all():
            df[col] = numbers.reindex(df.index)
    return df


def _register_frame(conn: duckdb.DuckDBPyConnection, view_name: str, frame: pd.DataFrame) -> None:
    try:
        import pyarrow as pa
    except ImportError:
        conn.register(view_name, frame)
        return
    arrow_table = pa.Table.from_pandas(frame, preserve_index=False)
    conn.register(view_name, arrow_table)


def _is_decimal_series(s: pd.Series) -> bool:
    if isinstance(s.dtype, pd.ArrowDtype):
        try:
            import pyarrow as pa
            if pa.types.is_decimal(s.dtype.pyarrow_dtype):
                return True
        except Exception:
            pass
    if s.dtype == object:
        non_null = [v for v in s if not _is_missing(v)]
        if non_null and all(isinstance(v, decimal.Decimal) for v in non_null):
            return True
    return False


def _register(conn: duckdb.DuckDBPyConnection, table: str, df: pd.DataFrame):
    """Zero-copy register a DataFrame as a DuckDB table (no INSERT at all)."""
    quoted = '"' + str(table).replace('"', '""') + '"'
    df = _sanitize_df(df)
    # 仅将非纯类型的 object 列转为 str/None，防止 DuckDB 把含空格的数字串
    # 误判为 DOUBLE 并尝试 cast，同时保留 DECIMAL/DATE/数值/布尔类型。
    df = _coerce_problem_columns(df)
    try:
        _register_frame(conn, "_tmp_reg_", df)
        conn.execute(f"CREATE OR REPLACE TABLE {quoted} AS SELECT * FROM _tmp_reg_")
    except Exception as exc:
        # 兜底：若仍然失败（如 >38 位 Decimal256 或其他 cast 问题），逐列探测并修复后重试。
        log.warning("[_register] table=%r cast failed (%s), probing columns for bad types…", table, exc)
        try:
            conn.unregister("_tmp_reg_")
        except Exception:
            pass
        df = df.copy()
        for col in df.columns:
            tmp_df = df[[col]].copy()
            try:
                _register_frame(conn, "_probe_", tmp_df)
                conn.execute('CREATE OR REPLACE TABLE "_probe_tbl_" AS SELECT * FROM _probe_')
                conn.execute('DROP TABLE IF EXISTS "_probe_tbl_"')
                conn.unregister("_probe_")
            except Exception:
                try:
                    conn.unregister("_probe_")
                except Exception:
                    pass
                repaired = False
                if _is_decimal_series(df[col]):
                    float_series = pd.Series(
                        [np.nan if _is_missing(v) else float(v) for v in df[col]],
                        index=df.index,
                        dtype="float64",
                    )
                    try:
                        _register_frame(conn, "_probe_", pd.DataFrame({col: float_series}))
                        conn.execute('CREATE OR REPLACE TABLE "_probe_tbl_" AS SELECT * FROM _probe_')
                        conn.execute('DROP TABLE IF EXISTS "_probe_tbl_"')
                        conn.unregister("_probe_")
                        df[col] = float_series
                        repaired = True
                        log.warning("[_register] decimal column %r dtype=%s unsupported by DuckDB, downgraded to DOUBLE", col, tmp_df[col].dtype)
                    except Exception:
                        try:
                            conn.unregister("_probe_")
                        except Exception:
                            pass
                if not repaired:
                    log.warning("[_register] column %r dtype=%s cannot cast, coercing to VARCHAR", col, df[col].dtype)
                    df[col] = pd.Series(
                        [None if _is_missing(v) else str(v) for v in df[col]],
                        index=df.index,
                        dtype=object,
                    )
        _register_frame(conn, "_tmp_reg_", df)
        conn.execute(f"CREATE OR REPLACE TABLE {quoted} AS SELECT * FROM _tmp_reg_")
    finally:
        try:
            conn.unregister("_tmp_reg_")
        except Exception:
            pass


# ── Write-SQL detection (A6: writes allowed, but only into memory) ────────────

# Fallback keyword heuristic when sqlglot is unavailable or fails to parse.
_WRITE_KEYWORD_RE = re.compile(
    r"\b(create|insert|update|delete|drop|alter|truncate|merge)\b",
    re.IGNORECASE,
)

_write_sql_cache: "dict[str, bool]" = {}


def is_write_sql(sql: str) -> bool:
    """True when *sql* mutates data (CREATE/INSERT/UPDATE/DELETE/DROP/…).

    Uses sqlglot's AST when available (SELECT/WITH → False, write nodes →
    True, PRAGMA/INSTALL/ATTACH/… → True conservatively: they are not
    read-only). Falls back to a keyword heuristic. Results are cached —
    the LLM tends to re-send identical statements across turns.
    """
    key = str(sql or "")
    if not key.strip():
        return False
    cached = _write_sql_cache.get(key)
    if cached is not None:
        return cached

    result = _detect_write_sql(key)
    # Bounded cache: never let a long session grow it without limit.
    if len(_write_sql_cache) >= 512:
        _write_sql_cache.clear()
    _write_sql_cache[key] = result
    return result


def _detect_write_sql(sql: str) -> bool:
    try:
        import sqlglot
        import sqlglot.expressions as exp
    except ImportError:
        return bool(_WRITE_KEYWORD_RE.search(sql))

    try:
        statements = sqlglot.parse(sql, dialect="duckdb")
    except Exception:
        # Unparseable → treat any write keyword as a write (conservative).
        return bool(_WRITE_KEYWORD_RE.search(sql))

    for stmt in statements:
        if stmt is None:
            continue
        if isinstance(stmt, exp.Query):
            continue  # read-only branch
        # Any other statement type — CREATE/INSERT/UPDATE/… as well as
        # PRAGMA/INSTALL/ATTACH/COPY/SET/Transaction — is mutating or
        # session-altering, so route through the shadow decision path.
        # (Validation blocks the dangerous ones before execution.)
        return True
    return False


def snapshot_tables_to_memory(conn: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    """Copy every base table of *conn* into a fresh ``:memory:`` connection.

    This is the "副 sheet" (secondary sheet): the caller keeps its on-disk
    connection untouched and redirects all subsequent reads/writes to the
    returned in-memory snapshot. Uses pandas round-trips (pyarrow is not a
    dependency); DECIMAL→float64 narrowing is acceptable for analysis work.
    """
    shadow = _new_conn()
    for table in _list_tables(conn):
        try:
            df = conn.execute(f'SELECT * FROM "{table}"').df()
        except Exception as exc:
            log.warning("[shadow] snapshot of table %r failed: %s", table, exc)
            continue
        if df is None or df.empty:
            # Preserve empty tables so DDL referencing them still binds.
            try:
                cols = conn.execute(f'DESCRIBE "{table}"').fetchall()
                shadow.execute(
                    f'CREATE TABLE "{table}" ('
                    + ", ".join(f'"{c[0]}" {c[1]}' for c in cols)
                    + ")"
                )
            except Exception as exc:
                log.warning("[shadow] empty-table DDL for %r failed: %s", table, exc)
            continue
        _register(shadow, table, df)
    return shadow


# ── DuckDB query / introspection ─────────────────────────────────────────────

def _table_schema_str(conn: duckdb.DuckDBPyConnection, table: str, row_count: int) -> str:
    desc_rows = conn.execute(f'DESCRIBE "{table}"').fetchall()
    col_names = [r[0] for r in desc_rows]

    # Detect columns with uninformative auto-generated names (col, col_2, …)
    _AUTO_PAT = re.compile(r'^col(_\d+)?$', re.IGNORECASE)
    has_auto_cols = any(_AUTO_PAT.match(c) for c in col_names)

    col_lines = [f"  {r[0]}  {r[1]}" for r in desc_rows]
    header = f"Table: {table}  ({row_count} rows)"

    # Always append 2 sample rows so the LLM can see actual values and
    # distinguish tables that share identical column names / types across
    # multiple data sources (e.g. monthly MON vs weekly week_5_4).
    # Auto-named columns (col, col_2 …) already had this; now universal.
    if row_count > 0:
        try:
            sample = conn.execute(f'SELECT * FROM "{table}" LIMIT 2').fetchall()
            if sample:
                col_lines.append("  -- sample data (first 2 rows) --")
                for row in sample:
                    row_str = "  | " + " | ".join(
                        str(v)[:30] if v is not None else "NULL" for v in row
                    )
                    col_lines.append(row_str)
        except Exception:
            pass

    return header + "\n" + "\n".join(col_lines)


def _preview_table_dict(conn: duckdb.DuckDBPyConnection, table: str,
                        display_name: str, max_rows: int) -> dict:
    """Fast preview fetch from a DuckDB connection — avoids pandas fillna/astype overhead."""
    # Escape embedded double quotes so a caller-supplied identifier can never
    # terminate the quoted table name and inject SQL.
    quoted = '"' + str(table).replace('"', '""') + '"'
    try:
        rel = conn.execute(f'SELECT * FROM {quoted} LIMIT {int(max_rows)}')
        cols = [d[0] for d in rel.description]
        rows_raw = rel.fetchall()
        total = conn.execute(f'SELECT COUNT(*) FROM {quoted}').fetchone()[0]
        rows = [["" if v is None else str(v) for v in row] for row in rows_raw]
        return {"name": display_name, "columns": cols, "rows": rows, "total_rows": total}
    except Exception as e:
        return {"name": display_name, "columns": [], "rows": [], "total_rows": 0, "error": str(e)}


def _query(conn: duckdb.DuckDBPyConnection, sql: str) -> Tuple[pd.DataFrame, str]:
    try:
        return conn.execute(sql).df(), ""
    except Exception as exc:
        return pd.DataFrame(), str(exc)


def _list_tables(conn: duckdb.DuckDBPyConnection) -> List[str]:
    """List every base table in a DuckDB connection — including analysis/derived
    tables created at runtime. Uses information_schema (DuckDB-native)."""
    try:
        rows = conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'main' AND table_type = 'BASE TABLE' "
            "ORDER BY table_name"
        ).fetchall()
        return [r[0] for r in rows]
    except Exception as exc:
        log.warning("[_list_tables] failed: %s", exc)
        return []
