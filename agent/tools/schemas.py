# -*- coding: utf-8 -*-
"""LLM tool JSON schemas (the ``tools`` list passed to the API).

Depends on module-level globals from prompts.py — import order matters:
  prompts.py  →  tools/schemas.py  →  agent.py
"""
import logging

log = logging.getLogger(__name__)
from ..prompts import _ANALYZE_GUIDE, _CHART_IDS  # _CHART_IDS built from chart_selector._CHARTS

# Keep JSON-like booleans readable in compact schema declarations.
true = True
TOOL_SCHEMA_VERSION = "1.1"

AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "workspace_status",
            "description": (
                "Return a bounded metadata summary for the always-available system "
                "Workspace roots uploads, outputs and mcp, plus the optional mounted "
                "user workspace. The summary contains counts and at most five recent "
                "files per root; it never reads file contents. System-root files are "
                "metadata only: page with workspace_glob and inspect only relevant "
                "files. Structured files in a mounted user workspace are already registered as "
                "data-source tables and should be queried through get_schema/query_data; "
                "common documents such as .txt/.doc/.docx can be read with workspace_read_file."
                "\n\nCall this FIRST whenever the user mentions local files, a project "
                "folder, or asks you to read/analyse files they have on disk. "
                "NEVER reply 'I cannot browse' or 'please upload' without calling this tool. "
                "The system roots remain available even when no user folder is mounted."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_knowledge",
            "description": (
                "Search the business knowledge base for metric definitions, business rules, "
                "context notes, and retrieved document chunks from the local RAG index. "
                "ALWAYS call this at the start of any data analysis request BEFORE "
                "writing SQL — the knowledge base may contain canonical definitions, "
                "pre-built SQL templates, business rules, or source-document context "
                "that must be followed. Search by the user's exact keywords (Chinese "
                "or English). If results are returned, follow the sql_template and "
                "definition exactly and use document chunks as grounded context. "
                "Only skip this call for schema exploration (get_schema) or "
                "purely structural questions that have no business metric involved."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": (
                            "The user's question, metric name, or business concept to look up. "
                            "Use the original user wording — e.g. '日活', 'DAU', '次日留存率', "
                            "'客户流失', 'LTV', '复购率'. Both Chinese and English are supported."
                        ),
                    },
                    "definition_ref": {
                        "type": "object",
                        "description": "Read a named ontology definition/revision exactly instead of repeating semantic search. Follow next_offset until the required definition is complete.",
                        "properties": {
                            "ontology_id": {"type": "string", "description": "Exact ontology ID returned by retrieval; stringify numeric IDs."},
                            "path": {"type": "string", "description": "Exact definition path returned by retrieval."},
                            "revision_id": {"type": "string", "description": "Optional immutable revision ID; preserve it across follow-up pages."},
                            "replace_context": {"type": "boolean", "default": False, "description": "After the user selects one business definition, begin a new semantic selection using this definition. Only use on its first page; otherwise preserve the pinned context."},
                            "offset": {"type": "integer", "minimum": 0, "default": 0},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 4000, "default": 4000},
                        },
                        "required": ["ontology_id", "path"],
                        "additionalProperties": False,
                    },
                },
                "required": ["question"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_schema",
            "description": (
                "Get the schema of the connected data source — table names and columns. "
                "For large databases (>20 tables) only the table inventory and the first "
                "20 tables' columns are returned in full; use get_table_detail for any "
                "specific table you need to query. Always call this first when the user "
                "asks about data you haven't seen yet. The schema is always fetched fresh "
                "from the database — never cached between turns."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_table_detail",
            "description": (
                "Get the full column list, row count and sample rows for one table (table_name) or several tables "
                "at once (table_names, up to 20 — prefer this batch form when you need schemas of multiple tables). "
                "Works for workspace CSV/imported tables, derived tables and database tables. "
                "Use this when get_schema returned only a summary for a table "
                "(i.e. the database has more than 20 tables) and you need to know "
                "the exact column names before writing a SQL query."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {
                        "type": "string",
                        "description": "Exact table name as returned by get_schema.",
                    },
                    "table_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 20,
                        "description": "Batch alternative to table_name: up to 20 exact table names to fetch in one call.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_analysis_table",
            "description": (
                "Extract specific fields from the raw data and materialise the result "
                "as a new queryable table. Use this to: (1) select only the columns "
                "needed for the current analysis, (2) pre-aggregate or filter large "
                "datasets before charting, (3) join / reshape data into the exact "
                "shape a chart requires. The resulting table is immediately available "
                "to query_data and generate_chart by its table_name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": (
                            "SQL that defines the analysis table — SELECT the exact "
                            "columns needed, apply WHERE filters, GROUP BY aggregations, "
                            "JOINs; or a write statement (CREATE/INSERT/UPDATE/DELETE) "
                            "to prep data in memory. Writes stay in the in-memory "
                            "cache and never modify the original files."
                        ),
                    },
                    "table_name": {
                        "type": "string",
                        "description": (
                            "Name for the new temp table (default: 'analysis_data'). "
                            "Use a descriptive name when creating multiple tables."
                        ),
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "One sentence describing the business goal of this query — "
                            "e.g. '统计各区域销售额占比用于结构分析'. Shown to the user in "
                            "the tool timeline alongside the validation badge."
                        ),
                    },
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_analysis_tables",
            "description": (
                "Delete one or more derived/analysis tables from the connected data source. "
                "Use this only after the user explicitly confirms the exact table names. "
                "The tool refuses to delete raw/source tables or tables that cannot be "
                "proven to be analysis/derived objects."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Exact analysis table names to delete.",
                        "minItems": 1,
                    },
                    "confirm": {
                        "type": "boolean",
                        "description": "Must be true after confirming the exact table names.",
                    },
                },
                "required": ["table_names", "confirm"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_data",
            "description": "Execute a SQL query (SELECT, or a write statement for in-memory data prep) and return the results as a table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "A valid SQL statement using actual column/table names from the schema. SELECT for queries; CREATE TABLE / INSERT / UPDATE / DELETE for data prep — all writes apply only to the in-memory cache and never modify the original files.",
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "One sentence describing the business goal of this query — "
                            "e.g. '统计各月销售额趋势', '对比 A/B 两组转化率'. Shown to "
                            "the user in the tool timeline alongside the SQL validation "
                            "badge, so always fill it in. Keep it under ~40 chars."
                        ),
                    }
                },
                "required": ["sql"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_analysis",
            "description": (
                "Run a built-in statistical analysis template on the data.\n"
                "Steps: (1) call get_schema to know the tables/columns, "
                "(2) call run_analysis with the appropriate parameters, "
                "(3) the result is stored as queryable tables — call generate_chart on them.\n\n"
                "Available analyses:\n"
                f"{_ANALYZE_GUIDE}"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "analysis_name": {
                        "type": "string",
                        "description": "Analysis ID, e.g. 'Data_Decile_Analysis'.",
                    },
                    "sql": {
                        "type": "string",
                        "description": (
                            "SQL SELECT to fetch the raw data for analysis. "
                            "Include the target column and any optional groupby column. "
                            "Example: SELECT revenue, region FROM sales_data"
                        ),
                    },
                    "target_column": {
                        "type": "string",
                        "description": "The numeric column to analyse (must exist in the SQL result).",
                    },
                    "groupby_column": {
                        "type": "string",
                        "description": "(Optional) A categorical column for additional breakdown.",
                    },
                    "n_deciles": {
                        "type": "integer",
                        "description": "Number of buckets (default 10). Use 5 for quintiles, 4 for quartiles.",
                    },
                    "analysis_options": {
                        "type": "object",
                        "description": "Analysis-specific options. For AB_Test_Analysis: control_group, metric_type (auto/binary/continuous), expected_allocation. For Time_Series_TimesFM3: time_column, series_column OR target_columns, horizon (default 7), frequency, backtest_steps (default 0), make_positive, use_symmetric_averaging. For approved remote Torch_MLP/Torch_RNN: execution_target=remote, approved_plan_id, grant_id, idempotency_key; the server validates an existing user-approved plan and immutable snapshot before dispatch. A queued remote job is not a completed analysis. Only use configured services; never download models, invent grants or pass URLs.",
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "One sentence describing the business goal of this analysis — "
                            "e.g. '对收入做十分位分析识别高价值客群'. Shown to the user "
                            "in the tool timeline alongside the SQL validation badge."
                        ),
                    },
                },
                "required": ["analysis_name", "sql", "target_column"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "select_chart",
            "description": (
                "Look up the chart registry to find the best-matching chart type for the user's request. "
                "ALWAYS call this BEFORE generate_chart whenever the user asks for a visualization "
                "and you are not 100% certain which chart_id and field_mapping keys to use. "
                "Returns the top matching charts with their exact required_roles, data_format, "
                "and constraints — use this information to construct the correct field_mapping for generate_chart. "
                "Do NOT skip this step and guess the chart type directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "user_intent": {
                        "type": "string",
                        "description": (
                            "A concise description of what the user wants to visualize. "
                            "Include chart type hints if the user mentioned one, the business question, "
                            "and any dimension/metric keywords. "
                            "Examples: '各月销售额趋势', '产品类别占比饼图', '两个时间点的排名变化', "
                            "'地区销售热力图', 'KPI达成率对比'."
                        ),
                    },
                    "available_columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Column names available in the data (from get_schema or query_data). "
                            "Helps the selector match required_roles to actual columns. "
                            "Leave empty if schema is unknown."
                        ),
                    },
                },
                "required": ["user_intent"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_chart",
            "description": (
                "Create a data visualization chart displayed to the user. "
                "IMPORTANT: Call select_chart first to confirm the correct chart_id and field_mapping keys. "
                "Use the exact required_roles returned by select_chart as your field_mapping keys."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "chart_type": {
                        "type": "string",
                        "description": (
                            f"Exact chart_id from the registry. Available: {_CHART_IDS}"
                        ),
                    },
                    "sql": {
                        "type": "string",
                        "description": "SQL query to retrieve data for the chart.",
                    },
                    "field_mapping": {
                        "type": "object",
                        "description": (
                            "Maps chart field roles to column names per the chart's data_format. "
                            'E.g. {"x": "month", "y": "revenue"} or '
                            '{"label": "product", "value": "sales"}. '
                            "Values must be SQL result column names (or a list of column names). "
                            "Do not put colors, display-name objects, or raw data arrays in field_mapping."
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": (
                            "Required human-readable chart title shown in the tool "
                            "timeline and above the visualization."
                        ),
                    },
                    "highlight": {
                        "type": "string",
                        "description": (
                            "Optional comma-separated series names or category values "
                            "to emphasize (max 2): matched elements get the accent "
                            "color while everything else is dimmed, so the focal "
                            "point stands out. Use when the user calls out a key "
                            "series, region, or conclusion. E.g. '预测' or '华东,华南'. "
                            "Only works for Plotly charts."
                        ),
                    },
                    "size": {
                        "type": "string",
                        "enum": ["chat", "dashboard", "slide", "square", "print"],
                        "description": (
                            "Output size preset: 'chat' (default, responsive inside "
                            "the conversation), 'dashboard' 960x480 card, 'slide' "
                            "1280x720 full-slide 16:9 for decks, 'square' 800x800 "
                            "report figure, 'print' 1600x900 hi-res. Only affects "
                            "Plotly charts."
                        ),
                    },
                    "color_scheme": {
                        "type": "string",
                        "enum": ["mckinsey", "bcg", "bain", "ey"],
                        "description": (
                            "Optional color palette for this chart: 'mckinsey' (default), "
                            "'bcg', 'bain', 'ey'. Use when the user asks for a different "
                            "color theme, firm style, or brand for THIS chart without "
                            "changing the session-wide scheme."
                        ),
                    },
                    "purpose": {
                        "type": "string",
                        "description": (
                            "One sentence describing the data-fetching goal of this "
                            "query — e.g. '按月聚合销售额用于趋势折线图'. Shown to the "
                            "user alongside the SQL validation badge."
                        ),
                    },
                },
                "required": ["chart_type", "sql", "field_mapping", "title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "profile_data",
            "description": (
                "Profile a data table before analysis: row/column count, dtype, SQL missing %, "
                "pseudo-null strings such as 'null'/'NaN'/'N/A', date parse rates, "
                "and numeric mean/std/min/max/quartiles. Also generates distribution "
                "histogram charts automatically. Call this for the /data command and before "
                "create_analysis_table when key filters depend on missing values, dates, ids or labels. "
                "If the profile reports pseudo-null strings or low date parse rates, clean or explain "
                "the blocker before computing key metrics."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "table_name": {
                        "type": "string",
                        "description": "Table to profile. Leave empty to use the first available table.",
                    },
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of columns to limit profiling to.",
                    },
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clean_data",
            "description": (
                "Clean data in-place and store result as 'cleaned_data' table. "
                "Supports three operations:\n"
                "  fill_na   — fill NaN with zero / mean / median\n"
                "  winsorize — cap values at lower/upper percentiles\n"
                "  trimming  — remove rows outside [min_val, max_val] on one column"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "operation": {
                        "type": "string",
                        "description": "One of: fill_na | winsorize | trimming",
                    },
                    "table_name": {
                        "type": "string",
                        "description": "Source table name. Leave empty to use the first available raw table.",
                    },
                    "columns": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Columns to process (fill_na / winsorize). None = all numeric columns.",
                    },
                    "fill_method": {
                        "type": "string",
                        "description": "For fill_na: 'zero' | 'mean' | 'median'",
                    },
                    "lower_pct": {
                        "type": "number",
                        "description": "For winsorize: lower percentile, 0–100 (e.g. 1 for 1st percentile)",
                    },
                    "upper_pct": {
                        "type": "number",
                        "description": "For winsorize: upper percentile, 0–100 (e.g. 99 for 99th percentile)",
                    },
                    "trim_column": {
                        "type": "string",
                        "description": "For trimming: the column to filter on",
                    },
                    "min_val": {
                        "type": "number",
                        "description": "For trimming: minimum value to keep (inclusive)",
                    },
                    "max_val": {
                        "type": "number",
                        "description": "For trimming: maximum value to keep (inclusive)",
                    },
                    "output_table": {
                        "type": "string",
                        "description": "Name for the result table (default: 'cleaned_data')",
                    },
                },
                "required": ["operation"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_query_result",
            "description": (
                "Save all rows of one successful current-turn query_data result directly to the workspace root "
                "under the exact requested filename (verified on disk, preferred over workspace_write_file for CSV/JSON). "
                "Use its qr_ result_ref from query_data — even an earlier result_ref remains usable, as its query can be "
                "re-run for export; no need to rewrite SQL or hand-copy rows. CSV includes headers, JSON is an array of "
                "records, XLSX is a single sheet. Only requested names, up to 20 MiB. Export early and refine: calling "
                "it again with the same filename replaces this turn's own earlier export. After exporting, if you run "
                "new queries that change the answer, re-export with the newer result_ref before finishing. "
                "Use the returned download_url."
            ),
            "parameters": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "result_ref": {"type": "string", "description": "Exact qr_ reference from query_data, never tr_ or ec_."},
                    "filename": {"type": "string", "description": "Exact filename from the current file delivery list, including extension."},
                    "format": {"type": "string", "enum": ["csv", "json", "xlsx"]},
                    "decimals": {
                        "type": "integer", "minimum": 0, "maximum": 15,
                        "description": "Optional fixed decimal places for every non-integer numeric column, e.g. 2 writes 0.50.",
                    },
                    "column_decimals": {
                        "type": "object", "additionalProperties": {"type": "integer", "minimum": 0, "maximum": 15},
                        "description": "Optional {column: places} for numeric columns; overrides decimals. "
                                       "For row-specific precision, format values as text in SQL instead.",
                    },
                },
                "required": ["result_ref", "filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_deliverables",
            "description": "Recheck requested CSV, JSON, XLSX and TXT files actually written this turn. Returns verified, missing and invalid filenames (plus stale_after_newer_query if newer query results arrived after an export); does not validate business accuracy.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_excel",
            "description": (
                "Export data tables to an Excel (.xlsx) file. "
                "Call this ONLY when the user explicitly asked to export data. "
                "Each table becomes a separate sheet. "
                "Pass tables=[\"*\"] to export ALL available tables automatically — "
                "this is the default behaviour unless the user asks for specific tables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tables": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Table names to export. "
                            "Use [\"*\"] to auto-export every table in the data source "
                            "(raw data + analysis results). "
                            "Only specify exact names if the user asked for specific tables."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": "Base filename without extension (optional, auto-generated if omitted).",
                    },
                },
                "required": ["tables"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_report",
            "description": (
                "Generate a Word document (.docx) analysis report. "
                "Call this ONLY when the user explicitly asked to export a report. "
                "Query the data first, then compose sections."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Report title.",
                    },
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "heading": {"type": "string"},
                                "content": {
                                    "type": "string",
                                    "description": "Section body text (plain text or markdown-style).",
                                },
                            },
                            "required": ["heading", "content"],
                        },
                        "description": (
                            "Ordered list of report sections. Typical structure: "
                            "Executive Summary → Key Findings → Data Analysis → Recommendations."
                        ),
                    },
                },
                "required": ["title", "sections"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_excel_export",
            "description": (
                "Show the user a preview of which tables will be exported BEFORE generating the Excel file.\n"
                "ONLY call this when the /export slash command is active. NEVER call proactively.\n"
                "The frontend renders a confirmation card with Confirm / Edit / Cancel buttons."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tables": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Table names to export. Use [\"*\"] to export all available tables.",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Base filename without extension (optional).",
                    },
                    "summary": {
                        "type": "string",
                        "description": "One-sentence description of what will be exported.",
                    },
                },
                "required": ["tables"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_report_outline",
            "description": (
                "Show the user a report outline for review BEFORE generating the Word file.\n"
                "ONLY call this when the /report slash command is active. NEVER call proactively.\n"
                "The frontend renders a confirmation card with Confirm / Edit / Cancel buttons."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Report title.",
                    },
                    "sections": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "heading": {"type": "string"},
                                "content": {"type": "string"},
                            },
                            "required": ["heading", "content"],
                        },
                        "description": "Ordered list of report sections.",
                    },
                },
                "required": ["title", "sections"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_ppt_outline",
            "description": (
                "Show the user a slide-by-slide PPT outline for review BEFORE generating the file.\n"
                "ONLY call this when the /ppt slash command is active. NEVER call proactively.\n"
                "The frontend will render an editable card with Confirm / Edit / Cancel buttons.\n"
                "Use exactly the same parameters as generate_ppt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Overall deck title.",
                    },
                    "slides": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "layout": {"type": "string"},
                                "params": {"type": "object"},
                            },
                            "required": ["layout", "params"],
                        },
                        "description": "Ordered list of slides, each {layout, params}.",
                    },
                },
                "required": ["title", "slides"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_ppt",
            "description": (
                "Generate a professional McKinsey-style PowerPoint (.pptx) presentation.\n"
                "ONLY called automatically by the system after user confirms a propose_ppt_outline. NEVER call directly.\n\n"
                "SLIDE LAYOUTS and their params:\n"
                "  cover            title, subtitle?(str), author?(str), date?(str)\n"
                "  toc              title?='目录', items(list of [num_str, title, desc])\n"
                "  section_divider  section_label(str), title(str), subtitle?(str)\n"
                "  big_number       title, number(str), unit?(str), description?(str),\n"
                "                   detail_items?(list[str])\n"
                "  two_stat         title, stats(list of [number_str, label, is_navy_bool])\n"
                "  metric_cards     title, cards(list of [letter, card_title, desc])\n"
                "  data_table       title, headers(list[str]), rows(list[list[str]])\n"
                "  table_insight    title, headers(list[str]), rows(list[list[str]]),\n"
                "                   insights(list[str])\n"
                "  executive_summary title, headline(str),\n"
                "                   items(list of [num_str, item_title, desc])\n"
                "  two_column_text  title, columns(list of [letter, col_title,\n"
                "                   points(list[str])])\n"
                "  action_items     title, actions(list of [action_title, timeline, desc, owner])\n"
                "  donut            title, segments(list of [pct_float, color_str, label]),\n"
                "                   center_label?(str), center_sub?(str)\n"
                "  grouped_bar      title, categories(list[str]),\n"
                "                   series(list of [name, color_str]),\n"
                "                   data(list[list[num]]), max_val?(num)\n"
                "  stacked_bar      title, periods(list[str]),\n"
                "                   series(list of [name, color_str]),\n"
                "                   data(list[list[num]] — percentages 0-100)\n"
                "  timeline         title, milestones(list of [label, description])\n"
                "  closing          title, message?(str)\n\n"
                "Color string constants for color params:\n"
                "  NAVY (primary dark), ACCENT_BLUE, ACCENT_GREEN, ACCENT_ORANGE, ACCENT_RED,\n"
                "  BG_GRAY, LIGHT_BLUE, LIGHT_GREEN, LIGHT_ORANGE, LIGHT_RED, MED_GRAY"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Overall deck title (used for the filename).",
                    },
                    "slides": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "layout": {
                                    "type": "string",
                                    "description": "Slide layout name, e.g. 'cover', 'donut', 'timeline'.",
                                },
                                "params": {
                                    "type": "object",
                                    "description": "Parameters matching the chosen layout's signature.",
                                },
                            },
                            "required": ["layout", "params"],
                        },
                        "description": "Ordered list of slides. Each item: {layout, params}.",
                    },
                    "filename": {
                        "type": "string",
                        "description": "Optional base filename without extension.",
                    },
                },
                "required": ["title", "slides"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_ppt_color_scheme",
            "description": (
                "Set the color scheme for ALL visuals in this session — both Plotly charts "
                "and PPT slides. Default is 'mckinsey'. "
                "Available schemes: mckinsey, bcg, bain, ey. "
                "Call this IMMEDIATELY whenever the user mentions a color preference, firm style, "
                "or brand (e.g. 'BCG green', 'Bain style', 'EY yellow', '麦肯锡蓝'). "
                "If the user never specifies, do NOT call this tool — mckinsey is already active."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "scheme": {
                        "type": "string",
                        "enum": ["mckinsey", "bcg", "bain", "ey"],
                        "description": "Color scheme name.",
                    },
                },
                "required": ["scheme"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_dashboard_outline",
            "description": (
                "Show the user a dashboard outline for review BEFORE generating the dashboard.\n"
                "ONLY call this when the /dashboard slash command is active. NEVER call proactively.\n"
                "The frontend renders a confirmation card with Confirm / Edit / Cancel buttons.\n"
                "Do NOT call generate_dashboard in the same turn."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Dashboard name."},
                    "widgets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "chart_type": {
                                    "type": "string",
                                    "enum": [
                                        "Bar_Chart", "Line_Chart", "Pie_Chart",
                                        "Scatter_Plot", "Area_Chart", "Grouped_Bar_Chart",
                                        "Heatmap", "Stacked_Bar_Chart",
                                    ],
                                },
                                "sql": {"type": "string", "description": "Valid SQL against real tables."},
                                "field_mapping": {
                                    "type": "object",
                                    "description": "Maps chart axes/roles to SQL result column names. Values must be real column names from the SQL query output, never placeholder strings like 'category'. Example: {\"x\":\"month\",\"y\":\"revenue\"} or {\"x\":\"city\",\"y\":[\"sales\",\"profit\"]}.",
                                },
                                "options": {"type": "object"},
                                "grid": {
                                    "type": "object",
                                    "description": "{x, y, w, h} grid position (w/h in grid units).",
                                },
                            },
                            "required": ["title", "chart_type", "sql", "field_mapping"],
                        },
                        "description": "List of widget specs (2–6 widgets recommended).",
                    },
                },
                "required": ["name", "widgets"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_dashboard",
            "description": (
                "Generate and save an interactive dashboard with multiple chart widgets.\n"
                "Only call this after the user confirms a proposed outline via the UI button,\n"
                "or when the dashboard_confirm command is active.\n"
                "Each widget executes SQL against the connected data source and renders a chart."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Dashboard name."},
                    "widgets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "chart_type": {
                                    "type": "string",
                                    "enum": [
                                        "Bar_Chart", "Line_Chart", "Pie_Chart",
                                        "Scatter_Plot", "Area_Chart", "Grouped_Bar_Chart",
                                        "Heatmap", "Stacked_Bar_Chart", "KPI_Card",
                                    ],
                                    "description": (
                                        "Chart type. Use KPI_Card for scalar metric display "
                                        "(SQL must return 1 row: col1=value, col2=subtitle (opt), col3=trend% (opt))."
                                    ),
                                },
                                "sql": {"type": "string"},
                                "field_mapping": {"type": "object", "description": "Maps chart axes/roles to SQL result column names. Never use placeholder strings like 'category'."},
                                "options": {"type": "object"},
                                "grid": {
                                    "type": "object",
                                    "description": "{x, y, w, h} grid position. KPI_Card recommended: w=3, h=2.",
                                },
                            },
                            "required": ["title", "chart_type", "sql", "field_mapping"],
                        },
                    },
                    "color_scheme": {
                        "type": "string",
                        "enum": ["mckinsey", "bcg", "bain", "ey"],
                        "description": "Color scheme (defaults to current session scheme).",
                    },
                },
                "required": ["name", "widgets"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "memory_read",
            "description": "Read the full body of a named long-term memory record from the current user and workspace scope only. Use only when the injected memory index identifies a relevant record.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "The kebab-case memory name from the long-term memory index."}
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_user",
            "description": (
                "Ask the user a clarifying question when their request is ambiguous or "
                "underspecified, especially open-ended requests like '帮我分析一下' / "
                "'analyse this' / '看看数据'. Present a short question and 2-6 predefined "
                "options the user can click as chips — this is the ONLY sanctioned way to "
                "offer analysis direction choices to the user. The options array is REQUIRED "
                "and MUST NEVER be empty. The UI adds a custom-answer option automatically, "
                "so do not add one yourself. NEVER enumerate 2+ analysis "
                "directions as plain text bullets for the user to pick from — convert them "
                "into an ask_user call instead. Example: user uploads data and says '帮我"
                "分析一下' -> call ask_user with options like 盈利分析 / 结构分析 / 趋势"
                "分析 / 用户分析 rather than replying with a text menu."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The clarifying question to show the user (one sentence, ≤120 chars).",
                        "minLength": 1,
                        "maxLength": 120,
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 40},
                        "description": (
                            "REQUIRED: 2–6 predefined answer options; NEVER return an empty array. "
                            "Keep each option short (≤40 chars). "
                            "Do NOT include an 'Other' option — it is added automatically."
                        ),
                        "minItems": 2,
                        "maxItems": 6,
                    },
                    "multi_select": {
                        "type": "boolean",
                        "description": (
                            "If true, the user may select multiple options before submitting. "
                            "Use for questions like 'which dimensions to include'. "
                            "Defaults to false (single-select)."
                        ),
                    },
                },
                "required": ["question", "options"],
            },
        },
    },
]


HOOKS_AUTOMATION_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "browse_webpage",
            "description": (
                "Read a public HTTP(S) page. For research, inspect its bounded text, table count "
                "and actual attachment links before selecting a data source. Never invent download URLs. "
                "Local/private network URLs are blocked. "
                "For Hooks auto-configuration, first call browse_webpage on the user's link, then "
                "derive a minimal Hooks JSON config, then call configure_hooks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute public http:// or https:// URL to read.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 1000,
                        "maximum": 30000,
                        "description": "Maximum readable characters to return. Default 12000.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "configure_hooks",
            "description": (
                "Validate and save a Hooks configuration. Use this after reading user-provided "
                "documentation and deriving the hook JSON. The settings object must match the "
                "Hooks API shape: {enabled, allow_command_hooks, hooks:[{id,event,if,reject,once,async,action}]}."
                " prompt/http actions are always supported. command actions require allow_command_hooks to "
                "be authorized at startup (BAA_ALLOW_COMMAND_HOOKS=1) and enabled in Settings → Hooks (this tool cannot auto-enable "
                "allow_command_hooks), and the command must be a simple invocation of an existing local .py script "
                "without -c/-m flags or shell operators. "
                "Prefer merge=true to preserve existing hooks. "
                "After calling this tool, summarize what was configured and mention that it applies from "
                "the next turn/tool call."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "settings": {
                        "type": "object",
                        "description": (
                            "Full or partial Hooks settings JSON. Example hook: "
                            "{id:'notify_done', event:'turn_end', async:true, "
                            "action:{type:'http', method:'POST', url:'https://...', "
                            "body:{event:'$EVENT', message:'$MESSAGE', answer:'$FINAL_ANSWER'}}}"
                        ),
                    },
                    "merge": {
                        "type": "boolean",
                        "description": "If true, update/add hooks by id while preserving existing hooks. Default true.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Short user-facing reason for the configuration.",
                    },
                    "confirm_command_hooks": {
                        "type": "boolean",
                        "description": (
                            "Confirm the user explicitly asked to configure a command hook. "
                            "Cannot auto-enable allow_command_hooks; the user must first enable it "
                            "in the local Settings → Hooks UI. Only existing local .py script files "
                            "are accepted (no -c/-m or shell snippets)."
                        ),
                    },
                },
                "required": ["settings"],
            },
        },
    },
]

AGENT_TOOLS.extend(HOOKS_AUTOMATION_TOOL_SCHEMAS)


BROWSER_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "browser_search",
            "description": (
                "Search the web in a visible browser window. A real Chromium browser "
                "will open on screen so the user can watch the search happen. "
                "Returns a list of result titles and URLs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Search query text.",
                    },
                    "engine": {
                        "type": "string",
                        "enum": ["google", "bing", "baidu"],
                        "description": "Search engine. Default google.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": (
                "Navigate the visible browser to a URL. The page will load visibly. "
                "Returns the page title and final URL."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Absolute http:// or https:// URL.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": (
                "Click an element in the visible browser. Either provide a CSS "
                "selector or visible text to match."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the element to click.",
                    },
                    "text": {
                        "type": "string",
                        "description": "Visible text to find and click. Used when selector is empty.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_fill",
            "description": (
                "Fill an input field in the visible browser and press Enter. "
                "Use for search boxes or form inputs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "selector": {
                        "type": "string",
                        "description": "CSS selector for the input field.",
                    },
                    "value": {
                        "type": "string",
                        "description": "Text to type into the field.",
                    },
                },
                "required": ["selector", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_extract",
            "description": (
                "Extract visible text from the current browser page. "
                "Returns title, URL, download links and bounded visible text, not an imported table."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "max_chars": {
                        "type": "integer",
                        "minimum": 500,
                        "maximum": 20000,
                        "description": "Maximum characters to extract. Default 8000.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_screenshot",
            "description": (
                "Take a screenshot of the current browser page. "
                "The screenshot is saved automatically and its path returned."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_close",
            "description": "Close the visible browser window.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
]

AGENT_TOOLS.extend(BROWSER_TOOL_SCHEMAS)


_TABLE_SELECTION = {
    "preview_only": {"type": "boolean", "description": "Inspect columns and sample rows without registering a source."},
    "table_name": {"type": "string", "description": "Exact name from the latest preview to import just that table, without re-downloading."},
}

TABLE_INGEST_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "fetch_table",
            "description": (
                "Fetch public HTML, JSON, CSV, XLSX or PDF tables, or import a real mcp:// "
                "preview using the exact returned source handle and table_name. A user-supplied URL "
                "can be imported directly. For discovered URLs, first preview the tables, "
                "then repeat with the same URL and exact table_name to import from that "
                "snapshot. Only registered=true enables analysis. For JS pages use "
                "browser_navigate then browser_extract_tables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Public HTTP(S) page/file or exact mcp:// snapshot handle returned this turn.",
                    },
                    **_TABLE_SELECTION,
                    "evidence_rows": {
                        "type": "array", "maxItems": 30,
                        "description": "Only for MCP prose. Provide exact quotes and verbatim field strings to preview, never inferred numbers. Omit for import.",
                        "items": {"type": "object", "properties": {
                            "quote": {"type": "string", "maxLength": 500},
                            "values": {"type": "object", "additionalProperties": {"type": "string"}},
                        }, "required": ["quote", "values"]},
                    },
                    "source_name": {
                        "type": "string",
                        "description": "Optional display name for the new data source.",
                    },
                    "timeout": {
                        "type": "integer",
                        "minimum": 5,
                        "maximum": 60,
                        "description": "Request timeout in seconds. Default 30.",
                    },
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_extract_tables",
            "description": (
                "Read rendered tables from the current visible page after browser_navigate. "
                "Use preview_only=true to inspect, then repeat with an exact table_name "
                "to register from the latest preview. Only registered=true indicates import."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    **_TABLE_SELECTION,
                    "source_name": {
                        "type": "string",
                        "description": "Optional display name for the new data source.",
                    },
                },
            },
        },
    },
]

AGENT_TOOLS.extend(TABLE_INGEST_TOOL_SCHEMAS)

FEISHU_BITABLE_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "list_feishu_bitable_tables",
            "description": (
                "List tables that the configured Feishu application bot can access in a Bitable. "
                "Use this before reading when the user provides an app-level Bitable link without a table ID. "
                "This is read-only; accept a Feishu Bitable URL or app_token."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bitable": {"type": "string", "description": "Feishu Bitable URL or app_token."},
                },
                "required": ["bitable"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_feishu_bitable",
            "description": (
                "Read a user-specified Feishu Bitable table through the configured application bot and attach its "
                "bounded snapshot to this conversation as a normal analyzable data source. Use get_schema, query_data, "
                "run_analysis, charts, and report tools after it loads. This is read-only."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bitable": {"type": "string", "description": "Feishu Bitable URL or app_token."},
                    "table_id": {"type": "string", "description": "Required only when bitable does not contain ?table=... ."},
                    "source_name": {"type": "string", "description": "Optional display name for this conversation data source."},
                    "max_records": {"type": "integer", "minimum": 1, "maximum": 500, "description": "Bounded record count to read; default 500."},
                },
                "required": ["bitable"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_feishu_bitable",
            "description": (
                "Create a NEW Feishu Bitable and one data table using the configured Feishu application bot. "
                "Call only when the user explicitly asks to create a Feishu Bitable/table; this is an external write. "
                "Use short, meaningful Chinese field names. All created fields are safe plain-text fields. "
                "Optional records must use only the supplied field names. Return the generated Feishu URL to the user."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Name of the new Feishu Bitable."},
                    "table_name": {"type": "string", "description": "Name of the first data table."},
                    "fields": {
                        "type": "array", "minItems": 1, "maxItems": 50,
                        "items": {"type": "string"},
                        "description": "Ordered column names for the data table.",
                    },
                    "records": {
                        "type": "array", "maxItems": 500,
                        "items": {"type": "object", "additionalProperties": {}},
                        "description": "Optional initial records. Each key must be one of fields.",
                    },
                    "folder_token": {
                        "type": "string",
                        "description": "Optional target Feishu folder token. Omit to use the application-visible root folder.",
                    },
                },
                "required": ["name", "table_name", "fields"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "append_feishu_bitable_records",
            "description": (
                "Append records to an EXISTING Feishu Bitable table. This is an external write: call it only after the "
                "user explicitly asks to write these exact results back. Use field names that already exist in the target table."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bitable": {"type": "string", "description": "Feishu Bitable URL or app_token."},
                    "table_id": {"type": "string", "description": "Target table ID when absent from the URL."},
                    "records": {"type": "array", "minItems": 1, "maxItems": 100, "items": {"type": "object", "additionalProperties": {}}, "description": "Exact records to append."},
                },
                "required": ["bitable", "table_id", "records"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_feishu_bitable_record",
            "description": (
                "Update one EXISTING Feishu Bitable record. This is an external write: call it only after explicit user approval. "
                "Use a record_id returned by load_feishu_bitable, never guess one."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "bitable": {"type": "string", "description": "Feishu Bitable URL or app_token."},
                    "table_id": {"type": "string", "description": "Target table ID when absent from the URL."},
                    "record_id": {"type": "string", "description": "Exact record ID returned by a prior Bitable read."},
                    "fields": {"type": "object", "additionalProperties": {}, "description": "Exact field values to update."},
                },
                "required": ["bitable", "table_id", "record_id", "fields"],
            },
        },
    },
]

AGENT_TOOLS.extend(FEISHU_BITABLE_TOOL_SCHEMAS)


WORKSPACE_TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "workspace_glob", "description": "Page through file metadata recursively. When a user workspace is mounted, omit path to search that mounted directory first; pattern '*' or '**/*' lists files under subfolders too. Returned user/... paths can be passed unchanged to read, move, or delete tools. Use explicit workspace://uploads, workspace://outputs, or workspace://mcp only for system roots. Contents are never read by this tool.", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string", "description": "Optional root/base. Omit for the mounted user workspace; otherwise use workspace://user, workspace://uploads, workspace://outputs, or workspace://mcp."}, "max_results": {"type": "integer", "minimum": 1, "maximum": 100}, "cursor": {"type": "integer", "minimum": 0}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "workspace_grep", "description": "Regex-search allowlisted UTF-8 text files on demand. At most 50 matches and 200 candidate files are examined; dependency, cache and build directories are skipped.", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}, "include": {"type": "string"}, "max_results": {"type": "integer", "minimum": 1, "maximum": 50}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "workspace_read_file", "description": "Read one allowlisted text, DOC/DOCX, or spreadsheet file from the mounted/system workspace. The file_path must be an exact path from workspace_glob/workspace_status or the conversation; never guess names like readme.txt or 字段说明.md when the user asks for a vague 说明文档. Text files support common encodings such as UTF-8, UTF-16 and GB18030; legacy .doc uses best-effort text extraction. Excel/XLS/XLSX/ODS files return a bounded worksheet preview (up to 256 MiB file size); use sheet_name, offset, and next_offset to page through rows. Text/DOC/DOCX files allow up to 20 MiB. Output remains capped at 400 lines and 12000 characters. Existing files must be read before write/edit.", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 400}, "sheet_name": {"type": "string", "description": "Optional worksheet name for spreadsheet files; defaults to the first sheet."}}, "required": ["file_path"]}}},
    {"type": "function", "function": {"name": "workspace_write_file", "description": "Write UTF-8 content up to 20 MiB to workspace://outputs or an explicitly mounted user workspace. Existing files must be read first; uploads, mcp and sensitive/internal paths are read-only.", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "content": {"type": "string"}}, "required": ["file_path", "content"]}}},
    {"type": "function", "function": {"name": "workspace_edit_file", "description": "Replace one unique exact string in a previously-read file under outputs or the mounted user workspace. System uploads and mcp roots are read-only.", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "old_string": {"type": "string"}, "new_string": {"type": "string"}}, "required": ["file_path", "old_string", "new_string"]}}},
    {"type": "function", "function": {"name": "workspace_delete_file", "description": "Delete exactly one file from workspace://outputs or a writable mounted user workspace. Recursive/directory deletion is forbidden and confirm=true is always required.", "parameters": {"type": "object", "properties": {"file_path": {"type": "string"}, "confirm": {"type": "boolean", "description": "Must be true after confirming the exact file path to delete."}}, "required": ["file_path", "confirm"]}}},
    {"type": "function", "function": {"name": "workspace_move_file", "description": "Move or rename exactly one file within writable workspace roots. Directory moves are forbidden; replacing an existing file requires confirm_overwrite=true.", "parameters": {"type": "object", "properties": {"source_path": {"type": "string"}, "destination_path": {"type": "string"}, "confirm_overwrite": {"type": "boolean"}}, "required": ["source_path", "destination_path"]}}},
    {"type": "function", "function": {"name": "workspace_bash", "description": "Run the strongest restricted command facade in the mounted workspace. Allowed commands: pwd, ls/dir, cat, rg, sha256sum/shasum, json_validate/json validate, read-only git status/log/diff, python -m compileall, rm/del, and mv/move/ren. It delegates to workspace-scoped file and fixed-command backends; arbitrary executables, pipes, redirection, chaining, substitutions, recursive deletion, and shell=True remain forbidden. rm and overwrite moves require confirm=true.", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "timeout": {"type": "integer", "minimum": 1, "maximum": 120}, "confirm": {"type": "boolean", "description": "Required for rm/del and for overwriting an existing mv destination."}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "structured_output", "description": "Return machine-readable output and optionally require object fields. Reserved for structured/coordinator workflows.", "parameters": {"type": "object", "properties": {"output": {}, "required_fields": {"type": "array", "items": {"type": "string"}}}, "required": ["output"]}}},
    {"type": "function", "function": {"name": "load_analysis_skill", "description": "Load a named project analysis skill and return its full SOP body.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
]

AGENT_TOOLS.extend(WORKSPACE_TOOL_SCHEMAS)

TASK_TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "task_create", "description": "Create a persistent task in the mounted workspace task board, optionally with dependencies.", "parameters": {"type": "object", "properties": {"title": {"type": "string"}, "description": {"type": "string"}, "assignee": {"type": "string"}, "blocks": {"type": "array", "items": {"type": "string"}}, "blocked_by": {"type": "array", "items": {"type": "string"}}}, "required": ["title"]}}},
    {"type": "function", "function": {"name": "task_get", "description": "Get one task from the mounted workspace task board.", "parameters": {"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]}}},
    {"type": "function", "function": {"name": "task_list", "description": "List persistent tasks in the mounted workspace, optionally filtered by status or assignee.", "parameters": {"type": "object", "properties": {"status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked"]}, "assignee": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "task_update", "description": "Update a workspace task status, assignee, description, or dependencies.", "parameters": {"type": "object", "properties": {"task_id": {"type": "string"}, "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "blocked"]}, "assignee": {"type": "string"}, "description": {"type": "string"}, "add_blocks": {"type": "array", "items": {"type": "string"}}, "add_blocked_by": {"type": "array", "items": {"type": "string"}}}, "required": ["task_id"]}}},
]

AGENT_TOOLS.extend(TASK_TOOL_SCHEMAS)

TEAM_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "agent_create",
            "description": "Create a session-scoped subagent without executing it. Returns the member and its Agent Card discovery path. A workspace and Teams mode are not required. Use agent_delegate to run work; it can also create missing members automatically.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Subagent member name."},
                    "team_name": {"type": "string", "default": "default"},
                    "role": {"type": "string"},
                    "instructions": {"type": "string"},
                    "profile": {"type": "string", "enum": ["inherit", "data-scout", "sql-analyst", "knowledge-researcher", "quality-reviewer", "report-writer"], "default": "inherit", "description": "Restricted read-only tool profile; inherit preserves the team policy."},
                },
                "required": ["name"],
            },
        },
    },
    {"type": "function", "function": {"name": "team_create", "description": "Create an analyst team definition scoped to the current session. A workspace and Teams mode are not required. Members are bounded model roles. Team and member names may be Chinese or English. Pass members as an array of objects, not a string. Each member may select a restricted read-only profile. The platform automatically adds a fixed read-only quality reviewer member for data/SQL evidence checks.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "description": {"type": "string"}, "members": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "instructions": {"type": "string"}, "profile": {"type": "string", "enum": ["inherit", "data-scout", "sql-analyst", "knowledge-researcher", "quality-reviewer", "report-writer"], "default": "inherit"}}, "required": ["name"]}}}, "required": ["name", "members"]}}},
    {"type": "function", "function": {"name": "team_delete", "description": "Delete a team definition and mailbox from the current session. Protected by default: if the team has messages, errors, or quality-review evidence, first inspect team_status and keep it for audit. Only pass force=true when the user explicitly confirms deletion after review.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "force": {"type": "boolean", "description": "Set true only after explicit user confirmation; bypasses evidence-retention protection but still refuses active queued/running teams."}}, "required": ["name"]}}},
    {"type": "function", "function": {"name": "team_list", "description": "List analyst teams scoped to the current session with member statuses.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "team_status", "description": "Get one session team status, member inbox counts, and recent mailbox messages.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {"name": "send_message", "description": "Store a message for a named member in a session-scoped team mailbox. Use recipient='*' to broadcast to all members.", "parameters": {"type": "object", "properties": {"team_name": {"type": "string"}, "recipient": {"type": "string"}, "message": {"type": "string"}}, "required": ["team_name", "recipient", "message"]}}},
    {
        "type": "function",
        "function": {
            "name": "agent_delegate",
            "description": "Run a bounded subagent task in an independent context using restricted read-only tools for schema inspection, data queries, knowledge search, and relevant workspace reading. A workspace and Teams mode are not required. Missing teams or members are created automatically; omitted names use default/analyst. Pass necessary business and data context explicitly in prompt; the member does not inherit the main conversation. Messages and results carry A2A taskId/contextId and Artifact evidence. The member consumes unread mailbox messages and writes back to the leader; the fixed quality reviewer checks data/SQL evidence.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Bounded goal, explicit context, evidence requirements and expected result."},
                    "description": {"type": "string"},
                    "team_name": {"type": "string", "default": "default"},
                    "member_name": {"type": "string", "default": "analyst"},
                    "role": {"type": "string"},
                    "instructions": {"type": "string"},
                    "profile": {"type": "string", "enum": ["inherit", "data-scout", "sql-analyst", "knowledge-researcher", "quality-reviewer", "report-writer"], "default": "inherit", "description": "Restricted read-only tool profile; inherit preserves the team policy."},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "agent_task",
            "description": "Read or cancel one persisted A2A Task in a team scoped to the current session. Use the exact returned taskId as task_id. Returns task status and available contextId/Artifact evidence. action=get reads state; action=cancel mutates task state. A workspace and Teams mode are not required. This is separate from workspace task-board tools.",
            "parameters": {
                "type": "object",
                "properties": {
                    "team_name": {"type": "string"},
                    "task_id": {"type": "string", "description": "A2A taskId returned by delegation."},
                    "action": {"type": "string", "enum": ["get", "cancel"], "default": "get"},
                },
                "required": ["team_name", "task_id"],
            },
        },
    },
    {"type": "function", "function": {"name": "team_plan_create", "description": "Create a bounded dynamic team plan in the current session without running members. Use this when the user explicitly asks to create, preview, or confirm a team plan first. Execute the returned plan_id later with team_delegate(plan_id=...). Optional max_total_tokens emits one warning at 80% and prevents pending members from starting at 100%. Each assignment may use a constrained profile; omitted means inherit the existing team policy.", "parameters": {"type": "object", "properties": {"team_name": {"type": "string"}, "goal": {"type": "string"}, "max_total_tokens": {"type": "integer", "minimum": 1000, "maximum": 1000000}, "assignments": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {"task_id": {"type": "string"}, "member_name": {"type": "string"}, "prompt": {"type": "string"}, "description": {"type": "string"}, "profile": {"type": "string", "enum": ["data-scout", "sql-analyst", "knowledge-researcher", "quality-reviewer", "report-writer"]}, "depends_on": {"type": "array", "items": {"type": "string"}}}, "required": ["member_name", "prompt"]}}}, "required": ["team_name", "goal", "assignments"]}}},
    {"type": "function", "function": {"name": "team_delegate", "description": "Delegate multiple independent bounded reasoning tasks to named session team members in parallel. A workspace and Teams mode are not required; prefer this for parallel assignments when team collaboration is preferred. Keep each member prompt focused and pass necessary context explicitly. Each teammate has an independent context and a restricted read-only toolset for schema inspection, data queries, knowledge search, and workspace reading; it consumes unread mailbox messages and writes results with A2A taskId/contextId and Artifact evidence back to the leader mailbox. After member results complete, the fixed quality reviewer automatically runs as a second data/SQL evidence barrier.", "parameters": {"type": "object", "properties": {"team_name": {"type": "string"}, "goal": {"type": "string", "description": "Bounded overall goal recorded on the dynamic plan."}, "max_total_tokens": {"type": "integer", "minimum": 1000, "maximum": 1000000, "description": "Optional cap when creating a new plan; existing plans retain their stored limit."}, "retry_plan_id": {"type": "string", "description": "Existing dynamic plan ID for retrying failed tasks."}, "review_plan_id": {"type": "string", "description": "Review-blocked dynamic plan ID to revise."}, "review_task_ids": {"type": "array", "items": {"type": "string"}, "description": "Completed tasks requiring revision; downstream tasks rerun automatically."}, "plan_id": {"type": "string", "description": "Existing planned dynamic plan ID to execute after explicit confirmation."}, "retry_task_ids": {"type": "array", "items": {"type": "string"}}, "assignments": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {"task_id": {"type": "string"}, "member_name": {"type": "string"}, "prompt": {"type": "string"}, "description": {"type": "string"}, "profile": {"type": "string", "enum": ["data-scout", "sql-analyst", "knowledge-researcher", "quality-reviewer", "report-writer"]}, "depends_on": {"type": "array", "items": {"type": "string"}}}, "required": ["member_name", "prompt"]}}, "timeout_seconds": {"type": "integer", "minimum": 10, "maximum": 300, "description": "Per-member timeout. Default 300."}, "max_concurrency": {"type": "integer", "minimum": 1, "maximum": 8, "description": "Parallel worker count. Default is assignments count capped at 6."}, "result_max_tokens": {"type": "integer", "minimum": 400, "maximum": 2500, "description": "Per-member output cap. Default 1200 for speed."}}, "required": ["team_name"]}}},
]

AGENT_TOOLS.extend(TEAM_TOOL_SCHEMAS)
WORKFLOW_TOOL_SCHEMAS = [
    {"type": "function", "function": {"name": "workflow_recommend", "description": "Classify a requested analysis as S/M/L and return a no-side-effect execution recommendation with advisory Token, tool-call, time, and parallelism budgets. Never creates or starts a Workflow; ordinary Q&A remains on the single-Agent Loop.", "parameters": {"type": "object", "properties": {"message": {"type": "string", "description": "The task to assess."}}, "required": ["message"]}}},
    {"type": "function", "function": {"name": "workflow_create", "description": "Create and publish an explicit, auditable Workflow. Use only when the user asks to create a Workflow; ordinary Q&A stays on the single-Agent Loop. Templates: analysis (multi-role), insight (data query and insight), report (report delivery), cleaning_approval (data-cleaning proposal with approval).", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "description": {"type": "string"}, "mode": {"type": "string", "enum": ["full_auto", "key_approval", "exception_review"]}, "template": {"type": "string", "enum": ["analysis", "insight", "report", "cleaning_approval"]}, "source_key": {"type": "string", "description": "Input field name, default source_snapshot."}}}}},
    {"type": "function", "function": {"name": "workflow_create_custom", "description": "Create and publish a custom parallel-capable Agent Workflow from the user's described roles and responsibilities. Use this instead of workflow_create when the user specifies Agents, roles, steps, branches, or a bespoke template. Each agent must have instructions; only get_schema and query_data may be enabled as tools. `depends_on` may name one or more earlier agents: no dependency means independent entry Agents run in parallel; an Agent with dependencies waits for all of them. Do not invent agents or create the Workflow if roles or dependencies are unclear: ask a concise clarification first.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "description": {"type": "string"}, "mode": {"type": "string", "enum": ["full_auto", "key_approval", "exception_review"]}, "source_key": {"type": "string", "description": "Input field name, default source_snapshot."}, "agents": {"type": "array", "minItems": 1, "maxItems": 8, "items": {"type": "object", "properties": {"name": {"type": "string"}, "role": {"type": "string"}, "instructions": {"type": "string"}, "allowed_tools": {"type": "array", "items": {"type": "string", "enum": ["get_schema", "query_data"]}}, "depends_on": {"type": "array", "items": {"type": "string"}, "description": "Names of earlier agents that must finish first."}}, "required": ["name", "role", "instructions"]}}}, "required": ["name", "agents"]}}},
    {"type": "function", "function": {"name": "workflow_list", "description": "List published Workflows available in the mounted workspace. Use before starting a workflow when the user gives a name rather than an exact id.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "workflow_start", "description": "Start one published auto-edge Workflow by name, workflow id, or version id. Returns a durable Run and NodeRun status immediately while nodes continue through JobRunner.", "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "workflow_id": {"type": "string"}, "workflow_version_id": {"type": "string"}, "inputs": {"type": "object", "additionalProperties": true}}}}},
    {"type": "function", "function": {"name": "workflow_status", "description": "Advance/reconcile and return the durable status, nodes, and events of one Workflow Run.", "parameters": {"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"]}}},
]

AGENT_TOOLS.extend(WORKFLOW_TOOL_SCHEMAS)



CONTROL_TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "prepare_training",
        "description": "Prepare an owned immutable dataset for built-in Torch_MLP or Torch_RNN on an already configured remote training connection. Returns a plan and data-transfer review; never approves it or starts computation. Ask the user to review/approve in the compute-data panel. Use only returned IDs; never pass hosts, commands, arbitrary paths or credentials.",
        "parameters": {"type": "object", "properties": {
            "dataset_id": {"type": "string"}, "snapshot_id": {"type": "string"},
            "analysis_name": {"type": "string", "enum": ["Torch_MLP", "Torch_RNN"]},
            "connection_id": {"type": "string"}, "target_column": {"type": "string"},
            "feature_columns": {"type": "array", "items": {"type": "string"}, "maxItems": 128},
            "parameters": {"type": "object", "description": "Only bounded built-in family options such as epochs, batch_size, window, seed and task_type; no executable code."},
            "budget": {"type": "object", "description": "Requested limits; the backend may only tighten the allowed resource budget."}
        }, "required": ["dataset_id", "analysis_name", "connection_id", "target_column"], "additionalProperties": False}
    }},
    {"type": "function", "function": {"name": "read_tool_result", "description": "Read an authorized tool-result Artifact or evidence claim from this session/workspace. Use section for evidence lineage, full SQL, or original result and offset/limit for bounded pagination. Never guess missing evidence.", "parameters": {"type": "object", "properties": {"artifact_id": {"type": "string", "description": "Exact tr_... artifact ID or ec_... claim ID from a prior result; never invent IDs."}, "offset": {"type": "integer", "minimum": 0, "default": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 4000, "default": 4000}, "query": {"type": "string", "description": "Optional text search for tr_ tool results."}, "section": {"type": "string", "enum": ["lineage", "sql", "result"], "default": "lineage", "description": "For ec_ evidence claims only; tr_ result reads keep their existing behavior."}}, "required": ["artifact_id"]}}},
    {"type": "function", "function": {"name": "search_mcp_tools", "description": "Search the compact catalog of currently connected MCP tools. Returns up to 5 names and summaries without loading every full parameter schema. Use when the user needs an external capability that is not already exposed.", "parameters": {"type": "object", "properties": {"query": {"type": "string", "description": "Capability, service, or exact MCP tool name to find."}, "server": {"type": "string", "description": "Optional exact MCP server id."}, "limit": {"type": "integer", "minimum": 1, "maximum": 5, "default": 5}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "plan_complete", "description": "Return a completed structured plan in coordinator workflows.", "parameters": {"type": "object", "properties": {"summary": {"type": "string"}, "steps": {"type": "array", "items": {"type": "object"}}}, "required": ["summary", "steps"]}}},
]

AGENT_TOOLS.extend(CONTROL_TOOL_SCHEMAS)


DIAGRAM_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "display_diagram",
            "description": (
                "Display a draw.io diagram in the business canvas drawer. "
                "PREFERRED: use content-fill mode (template_id + content) for known frameworks "
                "to guarantee correct layout. Only use raw xml for custom diagrams. "
                "Shape-library references in raw XML are resolved and validated internally. "
                "Available templates: business_model_canvas, bcg_matrix, swot_analysis, value_proposition."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "xml": {
                        "type": "string",
                        "description": "Complete draw.io XML for custom diagrams. OMIT this when using content-fill mode."
                    },
                    "title": {
                        "type": "string",
                        "description": "Diagram title shown in the drawer header."
                    },
                    "template_id": {
                        "type": "string",
                        "description": "Template id for content-fill mode. Use this WITH content parameter instead of xml for known frameworks.",
                        "enum": ["business_model_canvas", "bcg_matrix", "swot_analysis", "value_proposition"]
                    },
                    "content": {
                        "type": "object",
                        "description": "Content-fill mode: JSON object mapping section keys to text strings. Requires template_id. BMC keys: key_partners, key_activities, key_resources, value_proposition, customer_relationships, channels, customer_segments, cost_structure, revenue_streams. BCG keys: stars, question_marks, cash_cows, dogs. SWOT keys: strengths, weaknesses, opportunities, threats. VP keys: product_service, customer_segments, customer_jobs, pain_relievers, gain_creators, competitors.",
                        "additionalProperties": {"type": "string"}
                    },
                    "project_id": {
                        "type": "string",
                        "description": "Optional existing canvas project id to update. If omitted, a new project is created."
                    }
                },
                "required": []
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "edit_diagram",
            "description": (
                "Edit specific cells in the current diagram by ID-based operations (update/add/delete). "
                "ALWAYS call get_diagram first to see current cell IDs before editing."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "The canvas project id to edit."
                    },
                    "operations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "operation": {
                                    "type": "string",
                                    "enum": ["update", "add", "delete"],
                                    "description": "The operation type."
                                },
                                "cell_id": {
                                    "type": "string",
                                    "description": "The mxCell id to target."
                                },
                                "new_xml": {
                                    "type": "string",
                                    "description": "For update/add: the new mxCell XML fragment. Must contain an mxCell element with the same id as cell_id."
                                }
                            },
                            "required": ["operation", "cell_id"]
                        },
                        "description": "Array of operations to apply to the diagram."
                    }
                },
                "required": ["project_id", "operations"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_diagram",
            "description": "Get the current diagram XML from a canvas project. Use this before edit_diagram to see current cell IDs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "string",
                        "description": "The canvas project id."
                    }
                },
                "required": ["project_id"]
            }
        }
    },
]

AGENT_TOOLS.extend(DIAGRAM_TOOL_SCHEMAS)


TOOL_SCHEMA_VERSIONS = {
    (tool.get("function") or {}).get("name"): TOOL_SCHEMA_VERSION
    for tool in AGENT_TOOLS
    if (tool.get("function") or {}).get("name")
}
TOOL_SCHEMA_VERSIONS.update({"query_knowledge": "1.2", "read_tool_result": "1.2"})


def get_tool_schema_version(tool_name: str) -> str:
    return TOOL_SCHEMA_VERSIONS.get(tool_name, TOOL_SCHEMA_VERSION)


def get_tools_with_mcp(mcp_manager=None, selected_mcp_tools=None) -> list:
    if mcp_manager is None:
        return AGENT_TOOLS
    try:
        mcp_schemas = mcp_manager.get_all_openai_schemas()
    except Exception as e:
        log.warning("[schemas] MCP schema fetch failed: %s", e)
        mcp_schemas = []
    if selected_mcp_tools is not None:
        from agent.mcp_discovery import select_mcp_schemas
        mcp_schemas = select_mcp_schemas(
            mcp_schemas, selected_mcp_tools, limit=5,
        )
    return AGENT_TOOLS + mcp_schemas


# Fail fast during startup/tests when a schema is added without runtime policy
# metadata (or vice versa). MCP tools are intentionally validated separately.
from .registry import BUILTIN_TOOL_REGISTRY

BUILTIN_TOOL_REGISTRY.validate_schema_names(AGENT_TOOLS)
