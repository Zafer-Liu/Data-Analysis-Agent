---
name: sql
description: 使用 SQL 安全查询当前已选择的数据表（query 数据查询）
icon: 🗄️
tags: [mode-business, mode-ml, mode-empirical, data-preparation]
allowedTools: [get_schema, get_table_detail, query_data, export_query_result, verify_deliverables]
---
# SQL 查询

先读取已授权分析表的 schema，确认真实表名与字段名，再编写只读 SQL。优先聚合并限制返回行数，不猜测字段；SQL 数据源只能查询用户已选择的分析表。解释查询口径并总结结果。

## Tool routing

1. Use `get_schema` before writing SQL to confirm real table and field names.
2. Use `get_table_detail` when a specific table needs deeper metadata.
3. Use `query_data` for read-only SQL. Prefer aggregate queries and explicit `LIMIT` for previews.
4. Keep SQL read-only. Only when this request explicitly asks for a file, use
   `export_query_result` on the final query's `qr_` reference and check the
   delivery receipt. Never use a preview limit for a full export. Do not write
   mutating SQL, export whole source tables via the Excel workflow, or run cleanup tools.

## Result contract

- Before writing SQL, identify the requested output columns, order and row grain,
  concept-to-table.column mapping and join path. Plan filters, aggregation,
  ordering/tie-breakers and limit/offset; check whether joins amplify counted rows.
- Once a successful query returns the requested shape, do not rewrite it merely
  for presentation. Execute any later modification before using it as the answer.
- When the question asks for distinct/unique/different entities, use
  `COUNT(DISTINCT ...)` or `SELECT DISTINCT`; do not count rows instead.
- Return only the columns the question asks for; do not add helper columns.
- Do not add `ROUND`, `CAST(... AS TEXT)`, `printf`, `%` or other display
  formatting unless the question explicitly asks for a rounded/formatted value;
  return the raw computed value. Unit conversion is calculation, not display
  formatting: preserve the requested percentage/ratio distinction and scale.
- If the question asks for IDs, return the id column; if it asks for names or
  titles, return those rather than IDs.
- Do not include join/group keys in the SELECT list unless the question asks
  for them; they belong in GROUP BY/joins.
- For a single line of text, normalize newlines (`REPLACE(text, CHAR(10), ' ')` in
  SQLite, `replace(text, chr(10), ' ')` in DuckDB).
- If a query returns no rows, inspect value domains before concluding there is no data.

## Implementation reference

- Schema/query tool entries: `agent/tools/business/data.py::_tool_get_schema`, `agent/tools/business/data.py::_tool_get_table_detail`, `agent/tools/business/data.py::_tool_query_data`
- SQL validation: `agent/validate.py`
