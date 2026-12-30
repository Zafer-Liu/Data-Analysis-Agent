"""Validation for user-supplied database connection strings."""
from __future__ import annotations

from pathlib import Path

from infrastructure.paths import (
    account_data_path,
    content_data_path,
    content_data_root,
    data_root,
    is_cloud_managed_runtime,
)
from infrastructure.public_web import validate_outbound_url

_ALLOWED_DRIVERS = frozenset({
    "mssql",
    "mssql+pyodbc",
    "mysql+pymysql",
    "postgres",
    "postgresql",
    "postgresql+psycopg2",
    "sqlite",
    "sqlite+pysqlite",
})

_ALLOWED_MSSQL_ODBC_DRIVERS = frozenset({
    "odbc driver 18 for sql server",
    "odbc driver 17 for sql server",
    "odbc driver 13.1 for sql server",
    "odbc driver 13 for sql server",
    "odbc driver 11 for sql server",
    "sql server",
    "sql server native client 11.0",
    "sql server native client 10.0",
    "freetds",
})

_ALLOWED_MSSQL_QUERY_KEYS = frozenset({
    "driver",
    "encrypt",
    "trustservercertificate",
    "timeout",
    "login_timeout",
    "connect_timeout",
    "query_timeout",
    "charset",
    "applicationintent",
    "multisubnetfailover",
    "mars_connection",
    "app",
    "application_name",
})

_ODBC_FORBIDDEN_CHARS = (";", "{", "}", "\r", "\n", "\x00")
_ODBC_DRIVER_FORBIDDEN_TOKENS = ("/", "\\", ":", "..", ";", "{", "}", "=", "'", '"', "\x00", "\r", "\n")

# Query parameters that drivers use to override the connection target or load
# an external data file/library.  Checking only ``url.host`` is not enough:
# psycopg2, PyMySQL and pyodbc all consume query/ODBC options when connecting.
_TARGET_OVERRIDE_KEYS = frozenset({
    "host",
    "hostaddr",
    "port",
    "unix_socket",
    "socket",
    "dsn",
    "odbc_connect",
    "passfile",
    "pgpassfile",
    "service",
    "service_name",
    "servicename",
    "servicefile",
    "server",
    "servername",
    "address",
    "addr",
    "instance",
    "driver",
    "driver_path",
    "filedsn",
    "savefile",
    "odbc_options",
    "setup",
    "trace",
    "tracefile",
    "trusted_connection",
    "integrated_security",
    "integrated security",
    "authentication",
    "uid",
    "pwd",
    "user",
    "password",
    "database",
    "initial catalog",
    "initial_catalog",
    "read_default_file",
    "read_default_group",
    "ssl_ca",
    "ssl_capath",
    "ssl_cert",
    "ssl_key",
    "sslrootcert",
    "sslcert",
    "sslkey",
    "sslcrl",
    "sslcrldir",
    "sslpassword",
    "local_infile",
    "load_data_local_infile",
    "init_command",
    "krbsrvname",
    "gsslib",
    "options",
})
_ATTACH_MARKERS = ("attachdbfilename", "attach_db", "databasefile")

_SENSITIVE_SQLITE_NAMES = frozenset({
    "auth.db",
    "auth.db-wal",
    "auth.db-shm",
    "secret_key",
})

# Application-managed data directories.  A user's own SQLite file in the
# project root or a custom folder stays usable; internal stores do not.
_SQLITE_PROTECTED_DIRNAMES = (
    "config",
    "uploads",
    "outputs",
    "business_canvas",
    "cluster",
    "datasets",
    "memory",
    "logs",
    "state",
    "tmp",
    "filehistory",
)


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _protected_sqlite_paths() -> list[Path]:
    paths: list[Path] = []
    for getter in (
        lambda: account_data_path("auth.db"),
        lambda: content_data_path("uploads", "knowledge", "knowledge.db"),
    ):
        try:
            paths.append(Path(getter()).resolve(strict=False))
        except Exception:
            continue
    return paths


def _protected_sqlite_dirs() -> list[Path]:
    roots: list[Path] = []
    for getter in (data_root, content_data_root):
        try:
            base = Path(getter()).resolve(strict=False)
        except Exception:
            continue
        for name in _SQLITE_PROTECTED_DIRNAMES:
            candidate = base / name
            if candidate not in roots:
                roots.append(candidate)
    return roots


def _sqlite_path_blocked(path: Path) -> bool:
    lowered = path.name.lower()
    if lowered in _SENSITIVE_SQLITE_NAMES or lowered.startswith("auth.db"):
        return True
    if any(part.lower() in {".zhixi", ".baa_cache"} for part in path.parts):
        return True
    for protected in _protected_sqlite_paths():
        if path == protected:
            return True
    for root in _protected_sqlite_dirs():
        if path == root or _is_relative_to(path, root):
            return True
    return False


def _unpack_query_items(query) -> tuple[list[tuple[str, str]], set[str]]:
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    duplicates: set[str] = set()
    for raw_key, raw_value in (query or {}).items():
        key = str(raw_key or "").strip().lower()
        if isinstance(raw_value, (list, tuple)):
            if len(raw_value) > 1 or key in seen:
                duplicates.add(key)
            values = raw_value
        else:
            if key in seen:
                duplicates.add(key)
            values = (raw_value,)
        seen.add(key)
        for item in values:
            items.append((key, str(item or "").strip()))
    return items, duplicates


def validate_database_connection_string(
    conn_str: str,
    *,
    allow_loopback: bool | None = None,
    allow_local_files: bool | None = None,
) -> str | None:
    """Return a user-facing error for unsafe connection strings, else ``None``."""
    raw = str(conn_str or "").strip()
    if not raw:
        return "连接字符串不能为空"
    try:
        from sqlalchemy.engine import make_url

        url = make_url(raw)
    except Exception:
        return "连接字符串格式无效"
    driver = str(url.drivername or "").lower()
    if driver not in _ALLOWED_DRIVERS:
        return f"不支持的数据库驱动: {driver or 'unknown'}"

    is_mssql = driver in {"mssql", "mssql+pyodbc"}
    query_items, duplicate_keys = _unpack_query_items(url.query)

    if is_mssql:
        for field_value in (url.host, url.database, url.username, url.password):
            text_value = str(field_value or "")
            if any(ch in text_value for ch in _ODBC_FORBIDDEN_CHARS):
                return "SQL Server 连接字符串包含不允许的 ODBC 分隔符或控制字符"
        if duplicate_keys:
            return "SQL Server 连接字符串不允许重复查询参数"

    for key, value in query_items:
        if any(ch in key or ch in value for ch in ("\x00", "\r", "\n")):
            return "连接字符串查询参数包含非法控制字符"
        lowered_value = value.lower()
        if is_mssql:
            if any(ch in key or ch in value for ch in _ODBC_FORBIDDEN_CHARS):
                return "SQL Server 连接字符串查询参数包含不允许的 ODBC 分隔符或控制字符"
            if key not in _ALLOWED_MSSQL_QUERY_KEYS:
                return f"SQL Server 连接字符串不允许使用查询参数 {key}"
            if key == "driver":
                if (
                    not value
                    or any(tok in value for tok in _ODBC_DRIVER_FORBIDDEN_TOKENS)
                    or lowered_value not in _ALLOWED_MSSQL_ODBC_DRIVERS
                ):
                    return (
                        "不支持的 SQL Server ODBC 驱动名称，请使用系统已安装的官方驱动"
                        "（如 ODBC Driver 17/18 for SQL Server）"
                    )
        elif key in _TARGET_OVERRIDE_KEYS:
            return f"连接字符串不允许通过查询参数 {key} 覆盖连接目标"
        if any(marker in key or marker in lowered_value for marker in _ATTACH_MARKERS):
            return "连接字符串不允许使用 AttachDbFilename 等本地文件附加参数"
    lowered_raw = raw.lower()
    for marker in _ATTACH_MARKERS:
        if marker in lowered_raw:
            return "连接字符串不允许使用 AttachDbFilename 等本地文件附加参数"

    cloud = is_cloud_managed_runtime()
    if driver.startswith("sqlite"):
        database = str(url.database or "").strip()
        if not database or database == ":memory:":
            return None
        decoded_query = dict(query_items)
        if (database.lower().startswith("file:")
                or decoded_query.get("uri", "").lower() in {"1", "true", "yes"}):
            return "不支持 SQLite URI 文件连接"
        if cloud:
            return "云端模式不支持连接服务器本地 SQLite 文件"
        if allow_local_files is False:
            return "当前请求不允许连接服务器本地 SQLite 文件"
        candidate = Path(database).expanduser()
        if not candidate.is_absolute():
            candidate = Path.cwd() / candidate
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            return "SQLite 文件路径无效"
        if _sqlite_path_blocked(resolved):
            return "不允许连接应用自身的数据库或配置路径"
        return None

    host = str(url.host or "").strip()
    host_only = host.split("\\", 1)[0].split(",", 1)[0]
    if not host_only:
        return "连接字符串缺少主机地址"
    port = url.port or 443
    bracketed = f"[{host_only}]" if ":" in host_only and not host_only.startswith("[") else host_only
    try:
        validate_outbound_url(
            f"https://{bracketed}:{port}/",
            allow_private=not cloud,
            allow_loopback=allow_loopback,
        )
    except ValueError as exc:
        return f"数据库主机不允许访问: {exc}"
    return None
