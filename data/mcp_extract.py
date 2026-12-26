"""Convert bounded, untrusted MCP responses to the same grids as public table reads."""
from __future__ import annotations

import csv
import io
import json
import re

from .table_extract import MAX_TABLES_PER_SOURCE, MAX_TOTAL_CELLS, parse_html_tables


_SEPARATOR = re.compile(r':?-{3,}:?')
_METADATA = {'meta', 'metadata', 'pagination', 'nextcursor', 'next_cursor', 'next_page', 'next_page_token',
             'nextPageToken', 'has_more', 'hasMore', 'total', 'page', 'total_pages', 'count', 'status', 'success'}


def _row(record, prefix='', depth=0):
    flat = {}
    for name, value in record.items():
        key = prefix + str(name)
        if isinstance(value, dict) and depth < 4:
            flat.update(_row(value, key + '.', depth + 1))
        else:
            flat[key] = json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
    return flat


def _records(records):
    values = [_row(item) for item in records]
    keys = list(dict.fromkeys(key for item in values for key in item))
    if len(keys) > 512 or len(keys) * len(values) > MAX_TOTAL_CELLS:
        raise ValueError('MCP 记录过宽或过大，请在数据源侧缩小范围')
    return [keys, *[[item.get(key) for key in keys] for item in values]]


def _json_grids(value, name='data', depth=0):
    if depth > 5 or not value:
        return
    if isinstance(value, list):
        if all(isinstance(row, dict) for row in value):
            yield {'name': name, 'rows': _records(value)}
        elif all(isinstance(row, list) for row in value) and all(isinstance(v, str) for v in value[0]):
            yield {'name': name, 'rows': value}
        return
    if not isinstance(value, dict):
        return
    headers = value.get('columns') or value.get('headers')
    rows = value.get('rows')
    if isinstance(headers, list) and isinstance(rows, list) and rows and all(isinstance(r, list) for r in rows):
        if not all(isinstance(h, str) for h in headers) or any(len(row) != len(headers) for row in rows):
            raise ValueError('MCP 列定义和行宽不一致')
        yield {'name': name, 'rows': [headers, *rows]}
        return
    found = False
    for key, child in value.items():
        if key in _METADATA:
            continue
        if isinstance(child, (list, dict)):
            for grid in _json_grids(child, str(key), depth + 1):
                found = True
                yield grid
    if not found:
        fields = {k: v for k, v in value.items() if k not in _METADATA and not isinstance(v, (list, dict))}
        if name in {'rates', 'prices', 'series'} and fields and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) for x in fields.values()
        ):
            yield {'name': name, 'rows': [['key', 'value'], *[[k, v] for k, v in fields.items()]]}
        elif len(fields) >= 2 and not set(fields) <= {'url', 'title', 'link', 'snippet', 'description', 'text', 'content'}:
            yield {'name': name, 'rows': _records([fields])}


def _cells(line):
    return [cell.strip().replace(r'\|', '|') for cell in re.split(r'(?<!\\)\|', line.strip().strip('|'))]


def text_grids(text):
    text = text.strip().lstrip(chr(0xFEFF))
    if re.search(r'<table(?:\s|>)', text, re.I):
        return parse_html_tables(text)
    lines = text.splitlines()
    result = []
    for i in range(1, len(lines) - 1):
        if '|' not in lines[i] or not all(_SEPARATOR.fullmatch(c) for c in _cells(lines[i])):
            continue
        header = _cells(lines[i-1])
        if len(header) != len(_cells(lines[i])) or len(header) < 2:
            continue
        rows = [header]
        for j in range(i + 1, len(lines)):
            if '|' not in lines[j] or len(_cells(lines[j])) != len(header):
                break
            rows.append(_cells(lines[j]))
        if len(rows) > 1:
            result.append({'name': f't{len(result)+1}', 'rows': rows})
        if len(result) >= MAX_TABLES_PER_SOURCE:
            break
    if result or len(lines) < 2:
        return result
    for sep in (',', '\t', ';'):
        if sep not in lines[0]:
            continue
        try:
            rows = list(csv.reader(io.StringIO(text), delimiter=sep, strict=True))
        except csv.Error:
            continue
        if (len(rows) > 1 and len(rows[0]) >= 2 and all(rows[0]) and
                all(len(row) == len(rows[0]) for row in rows) and all(len(k) <= 100 for k in rows[0])):
            return [{'name': 'data', 'rows': rows}]
    return []


def extract_grids(value):
    if isinstance(value, str):
        return text_grids(value)
    if isinstance(value, dict):
        for key in ('markdown', 'html', 'csv', 'text', 'content'):
            body = value.get(key)
            if isinstance(body, str):
                grids = text_grids(body)
                if grids:
                    return grids
    return list(_json_grids(value))[:MAX_TABLES_PER_SOURCE]


def merge_pages(pages):
    """Join like-shaped pages. Only eliminate overlap between pages, not within one."""
    tables, seen = {}, {}
    for page in pages:
        grids = extract_grids(page)
        if not grids:
            if len(pages) > 1:
                raise ValueError('分页结果缺少可核对的表格')
            continue
        for grid in grids:
            name, rows = grid['name'], grid['rows']
            if len(rows) < 2:
                continue
            output = tables.setdefault(name, [rows[0]])
            if output[0] != rows[0]:
                raise ValueError('分页表头不同，无法可靠合并')
            previous = seen.setdefault(name, set())
            current = set()
            for row in rows[1:]:
                key = json.dumps(row, ensure_ascii=False, sort_keys=True)
                if key not in previous:
                    output.append(row)
                current.add(key)
            previous.update(current)
    return [{'name': name, 'rows': rows} for name, rows in tables.items()]


def quoted_grid(text, evidence):
    """The model can highlight source spans, never provide computed or invented values."""
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 30:
        raise ValueError('每次需提交 1 至 30 行带原文的摘录')
    header, rows, seen = [], [], set()
    for item in evidence:
        if not isinstance(item, dict):
            raise ValueError('缺少原文与字段')
        quote, values = item.get('quote'), item.get('values')
        if not isinstance(quote, str) or not 1 <= len(quote) <= 500 or quote not in text or quote in seen:
            raise ValueError('引文不是当前来源中的独立连续原文')
        if not isinstance(values, dict) or not 1 <= len(values) <= 12 or 'source_quote' in values:
            raise ValueError('需要 1 至 12 个原文字段')
        header = header or list(values)
        if set(values) != set(header) or any(not re.fullmatch(r'[\w .-]{1,60}', key) for key in header):
            raise ValueError('各行的原文字段必须一致')
        for value in values.values():
            if not isinstance(value, str) or not value.strip() or value not in quote:
                raise ValueError('字段值必须是对应引文的原样摘录')
            if re.search(r'\d', value) and not re.search(r'(?<![\d.,+-])' + re.escape(value) + r'(?!\d|[.,]\d)', quote):
                raise ValueError('不能截取数字的一部分')
        rows.append([*(values[k] for k in header), quote])
        seen.add(quote)
    return [{'name': 'excerpts', 'rows': [[*header, 'source_quote'], *rows]}]
