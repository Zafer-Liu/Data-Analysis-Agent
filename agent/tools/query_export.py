"""Bounded, turn-local query snapshots. Never reconstruct a table from chat text."""
from __future__ import annotations

from collections import OrderedDict
import csv
import datetime as dt
import io
import json
import math
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from numbers import Integral, Real

import numpy as np
import pandas as pd

from .workspace.files import MAX_WRITE_BYTES

_MAX_FRAMES = 32
_MAX_CACHE_BYTES = 192 << 20
_MAX_SNAPSHOT_BYTES = 64 << 20
_MAX_CELLS = 3_000_000
_MAX_TRACKED_REFS = 256
_MAX_RECENT = 6
_MAX_EXCEL_CELLS = 250_000
_MAX_DECIMALS = 15


@dataclass(frozen=True)
class _Snapshot:
    source: object
    frame: object
    size: int
    sql: str = ''


class QueryResults:
    """Owned by one run, not by the Agent, a tool artifact, or the session history.

    Frames live in a bounded in-memory LRU. Metadata for SQL-backed refs is kept
    separately so later exploratory queries never invalidate an earlier result
    permanently: a cold ref is materialized again from its own SELECT on demand.
    """

    def __init__(self):
        self._frames: OrderedDict[str, _Snapshot] = OrderedDict()
        self._meta: OrderedDict[str, tuple[object, str]] = OrderedDict()
        self._cache_bytes = 0
        self.seq = 0
        self.latest_ref = ''

    def _drop_frame(self, ref: str) -> None:
        old = self._frames.pop(ref, None)
        if old is not None:
            self._cache_bytes -= old.size

    def _track_meta(self, ref: str, source, sql: str) -> None:
        if not sql:
            return
        self._meta.pop(ref, None)
        self._meta[ref] = (source, sql)
        while len(self._meta) > _MAX_TRACKED_REFS:
            old_ref = next(iter(self._meta))
            self._meta.pop(old_ref, None)
            self._drop_frame(old_ref)

    def _store_frame(self, ref: str, source, frame, size: int, sql: str) -> None:
        self._drop_frame(ref)
        self._frames[ref] = _Snapshot(source, frame.copy(deep=True), size, sql)
        self._cache_bytes += size
        while len(self._frames) > _MAX_FRAMES or (
                len(self._frames) > 1 and self._cache_bytes > _MAX_CACHE_BYTES):
            old_ref = next(iter(self._frames))
            self._drop_frame(old_ref)

    def remember(self, source, frame, sql: str = '') -> dict:
        rows, width = frame.shape
        if (not width or any(frame.attrs.get(key) for key in ('truncated', 'partial', 'preview_only'))
                or frame.attrs.get('complete') is False):
            return {'export_unavailable': 'Incomplete query data; execute a complete read first.'}
        names = [str(c) for c in frame.columns]
        if len(set(names)) != width or any(not col.strip() for col in names):
            return {'export_unavailable': 'Give every output column a distinct non-empty SQL alias.'}
        size = int(frame.memory_usage(index=True, deep=True).sum() + frame.columns.memory_usage(deep=True))
        clean_sql = str(sql or '').strip()
        can_rerun = bool(clean_sql) and re.match(r'(?i)^(?:select|with)\b', clean_sql) is not None
        if (rows + 1) * width > _MAX_CELLS or size > _MAX_SNAPSHOT_BYTES:
            if can_rerun:
                # Too large to keep a copy in memory, but the exact SELECT can be
                # executed again when export_query_result consumes the ref.
                ref = 'qr_' + uuid.uuid4().hex
                self._track_meta(ref, source, clean_sql)
                self.seq += 1
                self.latest_ref = ref
                return {'result_ref': ref, 'rows': rows, 'columns': width, 'snapshot': 'on_demand'}
            if (rows + 1) * width > _MAX_CELLS:
                return {'export_unavailable': 'Too many cells for a snapshot. Narrow the query explicitly.'}
            return {'export_unavailable': 'Result exceeds the in-memory snapshot budget. Narrow the query explicitly.'}
        ref = 'qr_' + uuid.uuid4().hex
        if can_rerun:
            self._track_meta(ref, source, clean_sql)
        self._store_frame(ref, source, frame, size, clean_sql)
        self.seq += 1
        self.latest_ref = ref
        return {'result_ref': ref, 'rows': rows, 'columns': width}

    def recent(self) -> list[dict]:
        return [{'result_ref': key, 'rows': len(v.frame), 'columns': len(v.frame.columns)}
                for key, v in list(self._frames.items())[-_MAX_RECENT:]]

    def get(self, ref, active_sources, rerun=None):
        if not isinstance(ref, str):
            raise ValueError('Unknown or expired result_ref. Use a current successful query_data result.')
        active = [src for src in (active_sources or ()) if src is not None]
        snapshot = self._frames.get(ref)
        if snapshot is not None:
            if not any(src is snapshot.source for src in active):
                raise ValueError('Unknown or expired result_ref. Use a current successful query_data result.')
            self._frames.move_to_end(ref)
            return snapshot.frame
        meta = self._meta.get(ref)
        if meta is None or not meta[1] or rerun is None or not any(src is meta[0] for src in active):
            raise ValueError('Unknown or expired result_ref. Use a current successful query_data result.')
        source, sql = meta
        self._meta.move_to_end(ref)
        try:
            frame, error = rerun(source, sql)
        except Exception as exc:
            raise ValueError(f'Earlier query could not be re-run for export ({type(exc).__name__}). Re-run query_data to refresh result_ref.') from exc
        if error or frame is None:
            raise ValueError(f'Earlier query failed on re-run for export ({str(error)[:200]}). Re-run query_data to refresh result_ref.')
        return frame


class _Output(io.BytesIO):
    def write(self, data):
        if self.tell() + len(data) > MAX_WRITE_BYTES:
            raise ValueError('Export exceeds 20 MiB. Narrow the result explicitly; no rows were omitted.')
        return super().write(data)


def _scalar(value):
    if not pd.api.types.is_scalar(value):
        raise ValueError('Nested columns are not supported. Project scalar fields in SQL.')
    if value is None or pd.isna(value):
        return None
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        if not math.isfinite(value):
            raise ValueError('Non-finite number. Handle infinities explicitly in SQL.')
        return float(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError('Non-finite number. Handle infinities explicitly in SQL.')
        return value
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, (str, dt.timedelta, uuid.UUID)):
        return str(value)
    raise ValueError('Unsupported cell type. Convert binary or custom columns explicitly in SQL.')


_NUMBER_TEXT = re.compile(r'[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?')


def _csv_text(value):
    # Quoting alone does not stop spreadsheets from executing formula-like text.
    # A plain signed number such as SQL-formatted "-0.50" is data, not a formula.
    if (isinstance(value, str) and value.lstrip(' \t\r\n\ufeff').startswith(('=', '+', '-', '@'))
            and not _NUMBER_TEXT.fullmatch(value)):
        return "'" + value
    return value


def _is_decimal_series(series) -> bool:
    if isinstance(series.dtype, pd.ArrowDtype):
        import pyarrow as pa
        return bool(pa.types.is_decimal(series.dtype.pyarrow_dtype))
    if series.dtype == object:
        non_null = [v for v in series if v is not None and v is not pd.NA and v is not pd.NaT and not (isinstance(v, float) and math.isnan(v))]
        return bool(non_null) and all(isinstance(v, Decimal) for v in non_null)
    return False


def decimal_places(frame, decimals=None, column_decimals=None) -> dict[int, int]:
    """Map the optional decimal arguments onto numeric result columns by position.

    ``decimals`` fixes every non-integer numeric column (IDs and counts stay integers);
    ``column_decimals`` maps exact result column names to places and takes precedence.
    """
    def places(value, field):
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_DECIMALS:
            raise ValueError(f'{field} values must be integers from 0 to {_MAX_DECIMALS}')
        return value

    names = [str(c) for c in frame.columns]
    kinds = [frame.iloc[:, j].dtype for j in range(len(names))]
    is_dec = [_is_decimal_series(frame.iloc[:, j]) for j in range(len(names))]
    numeric = [
        (pd.api.types.is_numeric_dtype(k) and not pd.api.types.is_bool_dtype(k)) or is_dec[j]
        for j, k in enumerate(kinds)
    ]
    out = {}
    if decimals is not None:
        value = places(decimals, 'decimals')
        out = {
            j: value for j, k in enumerate(kinds)
            if numeric[j] and (pd.api.types.is_float_dtype(k) or is_dec[j])
        }
    if column_decimals is not None:
        if not isinstance(column_decimals, dict) or not column_decimals:
            raise ValueError('column_decimals must be a non-empty object mapping result column names to integers')
        for key, value in column_decimals.items():
            if key not in names:
                raise ValueError('Unknown column_decimals column ' + json.dumps(key, ensure_ascii=False)
                                 + '. Result columns: ' + json.dumps(names[:50], ensure_ascii=False))
            j = names.index(key)
            if not numeric[j]:
                raise ValueError('column_decimals applies to numeric columns only. For row-specific '
                                 "precision, format the values as text in SQL, e.g. printf('%.5f', x).")
            out[j] = places(value, 'column_decimals')
    return out


def _fixed(value, places: int) -> str:
    text = f'{value:.{places}f}'
    return text[1:] if text.startswith('-') and not text.strip('-0.') else text  # no "-0.00"


def _is_number(value) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def validate_text_file(content: bytes, kind: str) -> None:
    """Also check files created by the ordinary, authorized text writer."""
    if not content or len(content) > MAX_WRITE_BYTES:
        raise ValueError('Empty or oversized file')
    text = content.decode('utf-8-sig')
    if not text.strip() or '\x00' in text:
        raise ValueError('Not a non-empty UTF-8 text file')
    if kind == 'json':
        def reject_constant(_):
            raise ValueError('Invalid JSON number')
        json.loads(text, parse_constant=reject_constant)
    elif kind == 'csv':
        reader = csv.reader(io.StringIO(text, newline=''), strict=True)
        try:
            header = next(reader, [])
            if (not header or any(not s.strip() for s in header) or len(header) != len(set(header))
                    or any(len(row) != len(header) for row in reader)):
                raise ValueError('CSV requires a header and matching row widths')
        except csv.Error as exc:
            raise ValueError('Invalid CSV or field exceeds the CSV reader limit') from exc
    elif kind != 'txt':
        raise ValueError('Unsupported text file format')


def render_query_result(frame, kind: str, checkpoint, decimals: dict[int, int] | None = None) -> tuple[bytes, int]:
    """Serialize exactly the returned rows, not the display slice or the DataFrame index.

    ``decimals`` maps column positions to fixed decimal places (see ``decimal_places``).
    """
    out = _Output()
    headers = [str(c) for c in frame.columns]
    escaped = 0
    decimals = decimals or {}

    def rows():
        for index, values in enumerate(frame.itertuples(index=False, name=None)):
            if index % 1024 == 0:
                checkpoint()
            yield [_scalar(v) for v in values]

    if kind == 'csv':
        buffer = io.StringIO(newline='')
        # Minimal quoting, as pandas.to_csv writes it; quotes never change parsed values.
        writer = csv.writer(buffer, lineterminator='\n', quoting=csv.QUOTE_MINIMAL)

        def write_row(row, fixed=True):
            nonlocal escaped
            safe = [_csv_text(v) for v in row]
            escaped += sum(a != b for a, b in zip(row, safe))
            if fixed:
                for j, places in decimals.items():
                    if _is_number(safe[j]):
                        safe[j] = _fixed(safe[j], places)
            writer.writerow(safe)
            out.write(buffer.getvalue().encode('utf-8'))
            buffer.seek(0)
            buffer.truncate()

        write_row(headers, fixed=False)
        for row in rows():
            write_row(row)
    elif kind == 'json':
        out.write(b'[')
        for i, row in enumerate(rows()):
            if i:
                out.write(b',\n')
            for j in range(len(row)):
                val = row[j]
                if isinstance(val, (float, Decimal)):
                    fv = float(val)
                    if not math.isfinite(fv):
                        raise ValueError('Non-finite number. Handle infinities explicitly in SQL.')
                    if j in decimals:
                        places = decimals[j]
                        # JSON numbers carry no trailing zeros; round the value itself (no -0.0).
                        row[j] = int(round(val)) if places == 0 else float(round(val, places)) + 0.0
                    elif isinstance(val, Decimal):
                        row[j] = fv
            record = json.dumps(dict(zip(headers, row)), ensure_ascii=False, allow_nan=False)
            out.write(record.encode('utf-8'))
        out.write(b']\n')
    elif kind == 'xlsx':
        from openpyxl import Workbook, load_workbook
        if (len(frame) + 1) * len(headers) > _MAX_EXCEL_CELLS or len(headers) > 16384:
            raise ValueError('Excel export exceeds the cell or column limit. Use CSV or JSON instead.')
        book = Workbook()
        sheet = book.active
        sheet.title = 'Result'

        def write_cells(index, row, fixed=True):
            for j, value in enumerate(row, 1):
                places = decimals.get(j - 1) if fixed and _is_number(value) else None
                if places is not None:
                    if isinstance(value, Decimal):
                        value = int(round(value)) if places == 0 else float(round(value, places)) + 0.0
                    else:
                        value = round(value, places) + (0.0 if isinstance(value, float) else 0)
                if isinstance(value, int) and abs(value) >= 10**15:
                    value = str(value)  # preserve long IDs against Excel numeric rounding
                if isinstance(value, str) and len(value.encode('utf-16-le')) > 65534:
                    raise ValueError('A cell exceeds the Excel text limit. Use CSV or JSON instead.')
                if isinstance(value, str) and any(ord(c) < 32 and c not in '\r\n\t' for c in value):
                    raise ValueError('A cell contains unsupported Excel control characters.')
                cell = sheet.cell(index, j, value)
                if isinstance(value, str):
                    cell.data_type = 's'  # including formulas and Excel error literals
                elif places is not None:
                    cell.number_format = '0.' + '0' * places if places else '0'

        write_cells(1, headers, fixed=False)
        for i, row in enumerate(rows(), 2):
            write_cells(i, row)
        book.save(out)
        book.close()
        out.seek(0)
        # Only open our own fresh workbook, never an arbitrary file at a user path.
        check = load_workbook(out, read_only=True, keep_links=False)
        try:
            if (check.active.max_row, check.active.max_column) != (len(frame) + 1, len(headers)):
                raise ValueError('Workbook dimensions do not match the query result')
        finally:
            check.close()
    else:
        raise ValueError('Expected csv, json or xlsx')
    content = out.getvalue()
    if kind != 'xlsx':
        validate_text_file(content, kind)
    checkpoint()
    return content, escaped
