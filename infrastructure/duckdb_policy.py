"""Access checks for SQL that should operate on registered DuckDB data only."""

_EXTERNAL_FUNCTIONS = frozenset({
    "glob", "getenv", "query", "query_table", "which_secret", "current_setting",
})
_EXTERNAL_PREFIXES = ("read_", "duckdb_", "pragma_", "http_", "sqlite_", "postgres_", "mysql_")
_FILE_SUFFIXES = (".csv", ".tsv", ".parquet", ".json", ".jsonl", ".ndjson", ".xlsx", ".xls", ".txt")
_EXTERNAL_NODES = frozenset({
    "Attach", "Command", "Commit", "Copy", "Detach", "Execute", "Export", "Import", "Install", "LoadData",
    "Pragma", "ReadBlob", "ReadCSV", "ReadJSON", "ReadParquet", "ReadText", "Rollback", "Set", "Transaction", "Use",
})
_WRITE_NODES = frozenset({"Alter", "Create", "Delete", "Drop", "Insert", "Into", "Merge", "TruncateTable", "Update"})


def check_duckdb_table_access(tree, exp, *, read_only=False) -> None:
    """Reject external SQL operations; trusted loaders run outside this policy."""
    for node in tree.walk():
        kind = type(node).__name__
        if kind in _EXTERNAL_NODES:
            raise ValueError("External or administrative DuckDB operations are forbidden")
        if read_only and kind in _WRITE_NODES:
            raise ValueError("Write operations are forbidden in read-only SQL")
        if isinstance(node, exp.Table):
            identifier = node.this
            if not isinstance(identifier, exp.Identifier) or identifier.args.get("is_string"):
                raise ValueError("External or computed table sources are forbidden; query a registered table instead")
            name = node.name.casefold()
            # SQLGlot can normalize DuckDB file operands to quoted identifiers.
            if identifier.args.get("quoted") and ("/" in name or "\\" in name or name.endswith(_FILE_SUFFIXES)):
                raise ValueError("Direct file queries are forbidden; import the file first")
        if isinstance(node, exp.Func):
            label = node.name if isinstance(node, exp.Anonymous) else node.sql_name()
            name = label.casefold()
            if name in _EXTERNAL_FUNCTIONS or name.startswith(_EXTERNAL_PREFIXES) or name.endswith("_scan"):
                raise ValueError("External or administrative DuckDB functions are forbidden")
            if read_only and name in {"nextval", "setval"}:
                raise ValueError("Sequence changes are forbidden in read-only SQL")


def validate_read_only_duckdb_query(sql: str) -> None:
    import sqlglot
    from sqlglot import exp

    try:
        statements = sqlglot.parse(sql, read="duckdb", error_level=sqlglot.ErrorLevel.RAISE)
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError("Could not verify the read-only DuckDB query") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Expected one read-only SELECT, CTE or set query")
    check_duckdb_table_access(statements[0], exp, read_only=True)
