"""Blueprint: data source management — upload Excel/CSV, connect SQL DB."""
import json
import logging
import traceback
import uuid
import os
import re
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from flask import Blueprint, has_request_context, request, jsonify
from werkzeug.utils import secure_filename

from .local_access import is_local_execution_allowed, is_local_request_trusted, require_local_execution
from .state import (
    session_manager, datasource_config_manager, check_session_ownership, require_session_ownership,
    workspace_manager,
)
from data.connector import ExcelDataSource, CSVDataSource, SQLDataSource, GoogleSheetsDataSource, HTTPAPIDataSource
from data.sources.excel import excel_requires_job, parse_excel_job
from data.sources.csv import SMALL_CSV_BYTES
from data.sources.feishu_bitable import FeishuBitableDataSource
from data.sources.workspace_persistent import WorkspacePersistentSource
from data.feishu_bitable_service import (
    FeishuBitableError, list_bitable_tables, parse_bitable_reference, read_bitable_records,
)
from infrastructure.artifact_lifecycle import register_artifact
from infrastructure.db_safety import validate_database_connection_string
from infrastructure.paths import content_data_path
from infrastructure.public_web import validate_outbound_url

log = logging.getLogger(__name__)

bp = Blueprint("datasource", __name__)

# Source mode retains <project>/uploads; frozen/override mode uses user data.
_BASE_UPLOAD_DIR = content_data_path("uploads")
_BASE_WAREHOUSE_DIR = content_data_path("outputs", "DataWarehouse")
_BASE_SESSION_DIR = content_data_path("outputs", "Session")

_BASE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
_BASE_WAREHOUSE_DIR.mkdir(parents=True, exist_ok=True)
_BASE_SESSION_DIR.mkdir(parents=True, exist_ok=True)


def _is_cloud() -> bool:
    return bool(os.environ.get("RAILWAY_PROJECT_ID")) or os.environ.get("VERCEL") == "1"


def _scoped_dir(base: Path, user_id: str) -> Path:
    """Return a user-scoped subdirectory when in cloud mode."""
    import hashlib
    if _is_cloud() and user_id:
        uid_hash = hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:24]
        d = base / uid_hash
    else:
        d = base
    d.mkdir(parents=True, exist_ok=True)
    return d


def _resolve_user_id() -> str:
    """Return the current authenticated user ID in cloud mode, empty otherwise."""
    if not _is_cloud():
        return ""
    from .auth import current_user
    auth_user = current_user()
    return auth_user["id"] if auth_user else ""


# Global paths for backward compat (module-level usage)
UPLOAD_DIR = _BASE_UPLOAD_DIR
WAREHOUSE_SAVE_DIR = _BASE_WAREHOUSE_DIR
PARSED_EXCEL_DIR = _BASE_UPLOAD_DIR / ".parsed_excel"
PARSED_EXCEL_DIR.mkdir(parents=True, exist_ok=True)
ALLOWED_EXTS = {".xlsx", ".xls", ".csv", ".parquet", ".pdf"}
_finalize_lock = threading.RLock()


_EXECUTABLE_SIGNATURES = (
    b"\x7fELF",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"MZ",
)


def _allowed(filename: str) -> bool:
    return Path(filename).suffix.lower() in ALLOWED_EXTS


def _has_executable_signature(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        return False
    return any(head.startswith(sig) for sig in _EXECUTABLE_SIGNATURES)


def _friendly_conn_error(exc: Exception, service: str) -> str:
    """Translate a low-level connection exception into a user-readable message.

    `service` is a short label like 'Google Sheets' / '外部 API' / '数据库'.
    Falls back to the raw message when the error is not a known network case.
    """
    # Walk the exception cause chain so a wrapped error is still recognised.
    chain = []
    cur: BaseException | None = exc
    seen = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(cur)
        cur = cur.__cause__ or cur.__context__
    text = "  ".join(f"{type(c).__name__}: {c}" for c in chain).lower()

    # — SQL Server client prerequisites —
    if "no module named 'pyodbc'" in text or "no module named \"pyodbc\"" in text:
        return (
            "SQL Server 驱动未安装：请升级或重新运行本程序以安装 pyodbc，"
            "并在此电脑安装 Microsoft ODBC Driver 17 或 18 for SQL Server 后重试。"
        )
    if any(k in text for k in (
        "data source name not found", "no default driver specified",
        "can't open lib 'odbc driver", "cannot open lib 'odbc driver",
    )):
        return (
            "未找到 SQL Server ODBC 驱动：请安装 Microsoft ODBC Driver 17 或 18 for SQL Server，"
            "并在连接串中指定已安装的驱动名称。"
        )

    # — SQL Server reachability / instance discovery —
    if any(k in text for k in (
        "server is not found or not accessible", "named pipes provider",
        "tcp provider", "sql server does not exist", "error: 258", "10060",
        "08001", "08s01",
    )):
        return (
            "无法连接 SQL Server：请确认服务器地址/实例名和端口正确，SQL Server 已启用 TCP/IP，"
            "防火墙已放行端口（通常为 1433），且客户端网络可访问该服务器。"
        )

    # — Network unreachable / connection reset (proxy, GFW, offline) —
    if any(k in text for k in (
        "10054", "connection aborted", "connection reset", "connectionreseterror",
        "connection refused", "10061", "max retries", "failed to establish",
        "name or service not known", "getaddrinfo failed", "11001",
        "transporterror", "ssl", "handshake", "timed out", "timeout",
        "remotedisconnected", "connectionerror",
    )):
        return (
            f"无法连接「{service}」：网络请求被中断或超时。"
            f"请检查网络是否可正常访问目标服务"
            + ("（Google 服务在部分网络下需要代理）" if "google" in service.lower() else "")
            + "，确认代理 / VPN 已开启且 Python 进程已走代理后重试。"
        )
    # — Authentication / authorization —
    if any(k in text for k in (
        "401", "403", "unauthorized", "forbidden", "permission",
        "invalid_grant", "invalid_client", "authentication",
        "access_denied", "credential",
    )):
        return (
            f"{service} 认证失败：凭证无效或没有访问权限。"
            "请检查服务账号 / 密钥是否正确，以及该账号是否已被授权访问目标资源。"
        )
    # — Not found —
    if any(k in text for k in ("404", "not found", "does not exist")):
        return f"{service} 目标资源不存在：请检查 URL / ID / 表名是否正确。"

    # — Unknown — keep the raw message but keep it short —
    raw = str(exc).strip() or type(exc).__name__
    if len(raw) > 200:
        raw = raw[:200] + "…"
    return f"{service} 连接失败：{raw}"


def _encode_db_password(conn_str: str) -> str:
    """对连接字符串中的密码部分做 URL 编码，处理 @ # 等特殊字符。"""
    # 匹配 scheme://user:password@host 格式，密码可能含多个 @
    # 贪婪匹配密码部分（.+），确保最后一个 @ 才是 host 分隔符
    m = re.match(r'^([a-zA-Z][a-zA-Z0-9+\-.]*://[^:@/]+):(.+)@([^@].*)', conn_str)
    if not m:
        return conn_str
    prefix, password, rest = m.group(1), m.group(2), m.group(3)
    # 若密码已含 % 编码则跳过，避免二次编码
    if re.search(r'%[0-9A-Fa-f]{2}', password):
        return conn_str
    encoded = quote(password, safe='-._~!*')
    return f"{prefix}:{encoded}@{rest}"


def _safe_stem(name: str) -> str:
    """Turn an arbitrary warehouse name into a filesystem-safe stem."""
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return name or "data_warehouse"


def _warehouse_file(filename: str, user_id: str = "") -> Path | None:
    if filename != Path(filename).name or not filename.endswith(".json") or ":" in filename:
        return None
    path = _scoped_dir(_BASE_WAREHOUSE_DIR, user_id) / filename
    try:
        return _regular_restore_file(path)
    except (OSError, ValueError, RuntimeError):
        return None


def _regular_restore_file(path: Path) -> Path:
    """Reject indirect references even when their names are inside a trusted root."""
    if not path.is_absolute() or ".." in path.parts or path.resolve() != path:
        raise PermissionError("不允许从链接或目录外恢复数据源")
    if not path.is_file():
        raise FileNotFoundError("数据源文件不存在")
    if path.stat().st_nlink != 1:
        raise PermissionError("不允许从硬链接恢复数据源")
    return path


def _restore_file_path(value, *, sid: str = "", excel: bool = False) -> Path:
    """Only restore uploads or data files in this session's current mount."""
    path = Path(str(value or ""))
    suffixes = (".xls", ".xlsx") if excel else (".csv", ".csv.gz", ".parquet")
    if not path.name.lower().endswith(suffixes) or ":" in path.name:
        raise PermissionError("不支持恢复此类型的数据源")
    if path.parent != _BASE_UPLOAD_DIR:
        runtime = workspace_manager.get(sid) if sid else None
        if (
            not runtime or not path.is_relative_to(runtime.workdir)
            or any(part.startswith(".") for part in path.relative_to(runtime.workdir).parts)
            or not runtime.is_path_allowed(path)
        ):
            raise PermissionError("数据源不在上传目录或当前挂载的工作目录内")
    return _regular_restore_file(path)


def _serialize_source(entry: dict, active_ids: set[str]) -> dict | None:
    source = entry.get("source")
    source_id = str(entry.get("id") or "")
    base = {
        "name": getattr(source, "name", "未命名"),
        "active": source_id in active_ids,
    }

    dataset_handle = getattr(source, "handle", None)
    if dataset_handle is not None:
        manifest = dataset_handle.manifest
        return {**base, "kind": "dataset", "dataset_id": manifest["dataset_id"],
                "snapshot_id": manifest["snapshot_id"], "catalog_owner_id": manifest["owner_id"],
                "catalog_session_id": manifest["session_id"], "catalog_workspace_id": manifest.get("workspace_id", "")}
    cluster_config = getattr(source, "config", None)
    connection_id = str(getattr(source, "connection_id", "") or "")
    if connection_id and isinstance(cluster_config, dict) and cluster_config.get("kind") in {"trino", "hive", "spark_sql"}:
        scope = getattr(getattr(source, "store", None), "scope", ())
        return {**base, "kind": "cluster", "connection_id": connection_id,
                "catalog_owner_id": scope[0] if scope else "local-default"}
    if isinstance(source, CSVDataSource):
        return {**base, "kind": "csv", "file_path": getattr(source, "file_path", "")}
    if isinstance(source, ExcelDataSource):
        payload = {**base, "kind": "excel", "file_path": getattr(source, "file_path", "")}
        db_path = getattr(source, "_db_path", None)
        if db_path:
            payload["db_path"] = str(db_path)
        return payload
    if isinstance(source, SQLDataSource):
        try:
            conn = source._engine.url.render_as_string(hide_password=True)
        except Exception:
            conn = ""
        return {
            **base,
            "kind": "sql",
            "connection_string": conn,
            "analysis_tables": source.get_analysis_tables(),
        }
    if isinstance(source, GoogleSheetsDataSource):
        creds = getattr(source, "_creds_dict", None)
        spreadsheet = getattr(source, "_spreadsheet_ref", "")
        if not creds or not spreadsheet:
            return None
        return {**base, "kind": "gsheets", "creds_dict": creds, "spreadsheet": spreadsheet}
    if isinstance(source, HTTPAPIDataSource):
        return {
            **base,
            "kind": "http",
            "url": getattr(source, "_url", ""),
            "auth_type": getattr(source, "_auth_type", "none"),
            "auth_value": getattr(source, "_auth_value", ""),
        }
    if isinstance(source, FeishuBitableDataSource):
        app_token = str(getattr(source, "_feishu_app_token", "") or "")
        table_id = str(getattr(source, "_feishu_table_id", "") or "")
        if not app_token or not table_id:
            return None
        return {**base, "kind": "feishu", "app_token": app_token, "table_id": table_id}
    if isinstance(source, WorkspacePersistentSource):
        return {
            **base,
            "kind": "workspace_persistent",
            "db_path": str(getattr(source, "_db_path", "")),
        }
    return None


def _restore_source(info: dict, *, sid: str = "", user_id: str = ""):
    # Saved sessions also call this helper directly, outside the warehouse route.
    if not has_request_context() or not is_local_execution_allowed():
        raise PermissionError("数据源恢复仅允许在本机发起")
    kind = str(info.get("kind") or "")
    name = str(info.get("name") or "").strip()
    if kind == "dataset":
        from data.dataset_catalog import DatasetCatalog
        from data.sources.dataset import DatasetDataSource
        owner = user_id or "local-default"
        if str(info.get("catalog_owner_id") or "") != owner:
            raise PermissionError("Dataset snapshot belongs to another user")
        origin_session = str(info.get("catalog_session_id") or "")
        workspace = str(info.get("catalog_workspace_id") or "")
        if not origin_session or len(origin_session) > 160 or len(workspace) > 160:
            raise ValueError("Dataset snapshot scope is invalid")
        catalog = DatasetCatalog(owner_id=owner, session_id=origin_session, workspace_id=workspace)
        handle = catalog.get(str(info.get("dataset_id") or ""), snapshot_id=str(info.get("snapshot_id") or ""), verify=True)
        source = DatasetDataSource(handle, name=name)
        source._dataset_workspace_id = workspace
        return source
    if kind == "cluster":
        if not sid or str(info.get("catalog_owner_id") or "") != (user_id or "local-default"):
            raise PermissionError("Cluster source requires its owning session/user")
        from .cluster import create_session_source
        session = session_manager.get_or_create(sid)
        source = create_session_source(str(info.get("connection_id") or ""), {
            "owner_id": user_id or "local-default", "session_id": sid,
            "workspace_id": str(getattr(session, "workspace_id", "") or ""),
        })
        try:
            source.test_connection()
        except BaseException:
            source.close()
            raise
        return source
    if kind == "csv":
        path = _restore_file_path(info.get("file_path"), sid=sid)
        return CSVDataSource(str(path), name or path.name)
    if kind == "excel":
        path = _restore_file_path(info.get("file_path"), sid=sid, excel=True)
        if info.get("db_path"):
            db = Path(str(info["db_path"]))
            if db.parent != _BASE_UPLOAD_DIR / ".parsed_excel" or db.suffix != ".duckdb" or ":" in db.name:
                raise PermissionError("仅允许恢复应用解析生成的 Excel 数据库")
            try:
                db = _regular_restore_file(db)
            except FileNotFoundError:
                pass  # A stale cache can be rebuilt from the authorized workbook.
            else:
                # Snapshot sidecars carry paths of their own. Restore those via
                # the scoped dataset branch, or rebuild from the workbook here.
                if not Path(str(db) + ".dataset.json").exists():
                    return ExcelDataSource.from_database(str(path), name or path.name, str(db))
        return ExcelDataSource(str(path), name or path.name)
    if kind == "sql":
        conn = str(info.get("connection_string") or "")
        if not conn:
            raise ValueError("SQL 连接字符串为空")
        allow_local = (not _is_cloud()) and (is_local_execution_allowed() if has_request_context() else False)
        db_error = validate_database_connection_string(
            conn,
            allow_loopback=allow_local,
            allow_local_files=allow_local,
        )
        if db_error:
            raise ValueError(db_error)
        source = SQLDataSource(conn, name)
        tables = info.get("analysis_tables") or []
        if tables:
            source.set_analysis_tables([str(item) for item in tables])
        return source
    if kind == "gsheets":
        creds = info.get("creds_dict")
        spreadsheet = str(info.get("spreadsheet") or "")
        if not isinstance(creds, dict) or not spreadsheet:
            raise ValueError("Google Sheets 凭证或表格地址为空")
        return GoogleSheetsDataSource(creds, spreadsheet, name)
    if kind == "http":
        url = str(info.get("url") or "")
        if not url:
            raise ValueError("API URL 为空")
        allow_private = not _is_cloud()
        allow_loopback = allow_private and (is_local_request_trusted() if has_request_context() else False)
        try:
            validate_outbound_url(url, allow_private=allow_private, allow_loopback=allow_loopback)
        except ValueError as exc:
            raise ValueError(f"API URL 不允许访问: {exc}") from exc
        return HTTPAPIDataSource(
            url,
            str(info.get("auth_type") or "none"),
            str(info.get("auth_value") or ""),
            name,
            allow_private=allow_private,
            allow_loopback=allow_loopback,
        )
    if kind == "feishu":
        app_token = str(info.get("app_token") or "")
        table_id = str(info.get("table_id") or "")
        if not app_token or not table_id:
            raise ValueError("飞书多维表格 app_token 或 table_id 为空")
        result = read_bitable_records(bitable=app_token, table_id=table_id)
        source = FeishuBitableDataSource(result["records"], name or "飞书多维表格")
        source._feishu_app_token = app_token
        source._feishu_table_id = table_id
        return source
    if kind == "workspace_persistent":
        runtime = workspace_manager.get(sid) if sid else None
        db = Path(str(info.get("db_path") or ""))
        if not runtime or db != runtime.db_path or not db.is_relative_to(runtime.workdir):
            raise PermissionError("仅允许恢复当前会话已挂载的工作目录数据库")
        return WorkspacePersistentSource(
            str(_regular_restore_file(db)), name or "工作目录",
            db_lock=runtime.db_lock, workspace_id=runtime.workspace_id,
        )
    raise ValueError(f"不支持的数据源类型：{kind or 'unknown'}")


def _list_warehouses(user_id: str = "") -> list[dict]:
    warehouse_dir = _scoped_dir(_BASE_WAREHOUSE_DIR, user_id)
    files = sorted(
        (p for p in warehouse_dir.glob("*.json") if _warehouse_file(p.name, user_id) is not None),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    result = []
    for path in files:
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            sources = meta.get("sources") or []
            result.append({
                "filename": path.name,
                "name": meta.get("name") or path.stem,
                "saved_at": meta.get("saved_at") or "",
                "source_count": len(sources),
                "active_count": sum(1 for item in sources if item.get("active")),
                "source_names": [str(item.get("name") or "") for item in sources[:3]],
            })
        except Exception:
            continue
    return result


def _save_current_warehouse(sess, sid: str, name: str, *, autosaved: bool = False, user_id: str = "") -> dict:
    active_ids = set(sess._active_ids)
    sources = []
    skipped = []
    for entry in sess._sources:
        payload = _serialize_source(entry, active_ids)
        if payload is None:
            skipped.append(getattr(entry.get("source"), "name", "未命名"))
            continue
        sources.append(payload)
    if not sources:
        raise ValueError("当前数据源无法保存为数据仓库")

    saved_at = datetime.now().isoformat(timespec="seconds")
    payload = {
        "name": name,
        "saved_at": saved_at,
        "session_id": sid,
        "autosaved": autosaved,
        "sources": sources,
        "skipped_sources": skipped,
    }
    warehouse_dir = _scoped_dir(_BASE_WAREHOUSE_DIR, user_id)
    path = warehouse_dir / f"{_safe_stem(name)}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(
        "[warehouse] saved sid=%s name=%r file=%s sources=%d autosaved=%s",
        sid, name, path.name, len(sources), autosaved,
    )
    return {
        "filename": path.name,
        "name": name,
        "saved_at": saved_at,
        "source_count": len(sources),
        "skipped_sources": skipped,
        "autosaved": autosaved,
    }


def _autosave_uploaded_warehouse(sess, sid: str, source_names: list[str], user_id: str = "") -> dict | None:
    if not has_request_context() or not is_local_execution_allowed():
        # Remote uploads must not create local restore configurations.
        return None
    if not source_names:
        return None
    label = "、".join(source_names[:2])
    if len(source_names) > 2:
        label += f" 等{len(source_names)}个文件"
    name = f"上传数据_{label}_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    try:
        return _save_current_warehouse(sess, sid, name, autosaved=True, user_id=user_id)
    except Exception as exc:
        log.warning("[warehouse] auto-save uploaded sources failed sid=%s: %s", sid, exc)
        return None


@bp.post("/api/session/<sid>/upload")
@require_session_ownership
def upload_file(sid: str):
    """Upload one or more files; each is appended as a new data source."""
    files = request.files.getlist("file")
    if not files or all(not f.filename for f in files):
        return jsonify({"error": "未选择文件"}), 400

    user_id = _resolve_user_id()
    upload_dir = _scoped_dir(_BASE_UPLOAD_DIR, user_id)
    parsed_excel_dir = _scoped_dir(_BASE_UPLOAD_DIR, user_id) / ".parsed_excel"
    parsed_excel_dir.mkdir(parents=True, exist_ok=True)

    sess = session_manager.get_or_create(sid)
    added = []
    pending_jobs = []
    errors = []

    for f in files:
        if not f.filename or not _allowed(f.filename):
            errors.append(f"{f.filename}: 仅支持 .xlsx / .xls / .csv / .parquet / .pdf 文件")
            continue

        display_name = f.filename
        ext = Path(f.filename).suffix.lower()
        safe_stem = secure_filename(Path(f.filename).stem)
        safe_name = (safe_stem or f"upload_{uuid.uuid4().hex[:8]}") + ext
        save_path = upload_dir / f"{sid[:8]}_{uuid.uuid4().hex[:6]}_{safe_name}"
        f.save(str(save_path))
        if _is_cloud():
            log.info("[upload] temporary file saved sid=%s ext=%s bytes=%d", sid, ext, save_path.stat().st_size)
        else:
            log.info("[upload] saved → %s  (display: %s)", save_path, display_name)

        try:
            if _has_executable_signature(save_path):
                raise ValueError("不支持上传可执行或二进制共享库文件")
            large_dataset = ext == ".parquet" or (ext == ".csv" and save_path.stat().st_size > SMALL_CSV_BYTES)
            large_dataset = large_dataset or (ext == ".xlsx" and save_path.stat().st_size > 5 * 1024 * 1024)
            if large_dataset:
                from .datasets import plan_authorized_file, submit_import_plan
                plan = plan_authorized_file(sid, save_path, input_name=display_name)
                submitted = submit_import_plan(sid, plan["plan_id"], idempotency_key="upload:" + save_path.name)
                register_artifact(save_path, artifact_type="upload", session_id=sid)
                pending_jobs.append({"id": submitted["job_id"], "type": "dataset_import",
                                     "source_name": display_name, "status": submitted["status"],
                                     "operation_id": submitted["operation_id"]})
                continue
            if ext == ".xls" and save_path.stat().st_size > 5 * 1024 * 1024:
                raise ValueError("大型 .xls 文件请先转换为 CSV、Parquet 或 XLSX；不执行整文件内存回退")
            if ext == ".pdf":
                from data.sources.extracted import ExtractedTableDataSource
                from data.table_extract import (
                    MAX_PDF_BYTES, normalize_grids, parse_pdf_tables,
                )

                pdf_bytes = save_path.read_bytes()
                if len(pdf_bytes) > MAX_PDF_BYTES:
                    raise ValueError(
                        f"PDF 文件超过 {MAX_PDF_BYTES // (1024 * 1024)}MB 上限，请拆分后再上传")
                grids = parse_pdf_tables(pdf_bytes)
                if not grids:
                    raise ValueError(
                        "未在 PDF 中检测到表格（扫描件/图片型 PDF 不支持），请先转换为文本型 PDF")
                tables, _meta = normalize_grids(grids)
                if not tables:
                    raise ValueError("PDF 表格均少于 2 行/2 列，无可导入内容")
                source = ExtractedTableDataSource(f"PDF {display_name}", tables)
                schema = source.get_schema()
                source_id = sess.add_source(source)
                register_artifact(save_path, artifact_type="upload", session_id=sid)
                added.append({"source_id": source_id, "source_name": source.name,
                              "schema_preview": schema})
                continue
            if ext != ".csv" and excel_requires_job(str(save_path)):
                db_path = parsed_excel_dir / f"{sid[:8]}_{uuid.uuid4().hex}.duckdb"
                job_id = sess.job_runner.create(
                    lambda ctx, source_path=str(save_path), target=str(db_path), name=display_name:
                        parse_excel_job(ctx, source_path, target, name),
                    job_type="excel_parse",
                    label=display_name,
                )
                register_artifact(save_path, artifact_type="upload", session_id=sid)
                pending_jobs.append({
                    "id": job_id,
                    "type": "excel_parse",
                    "source_name": display_name,
                    "status": "queued",
                })
                continue

            source = CSVDataSource(str(save_path), display_name) if ext == ".csv" else ExcelDataSource(str(save_path), display_name)
            schema = source.get_schema()
            source_id = sess.add_source(source)
            register_artifact(save_path, artifact_type="upload", session_id=sid)
            added.append({"source_id": source_id, "source_name": display_name,
                          "schema_preview": schema})
        except Exception as exc:
            try:
                save_path.unlink(missing_ok=True)
            except OSError:
                pass
            if _is_cloud():
                log.error("[upload] FAILED sid=%s ext=%s error_type=%s", sid, ext, type(exc).__name__)
            else:
                log.error("[upload] FAILED %s: %s\n%s", f.filename, exc, traceback.format_exc())
            errors.append(f"{f.filename}: {exc}")

    if not added and not pending_jobs:
        return jsonify({"error": "; ".join(errors) or "文件解析失败"}), 400

    warehouse_autosave = (
        _autosave_uploaded_warehouse(sess, sid, [item["source_name"] for item in added], user_id=user_id)
        if added else None
    )
    payload = {
        "ok": True,
        "added": added,
        "pending_jobs": pending_jobs,
        "sources": sess.list_sources(),
        # convenience: first added file's info (backward-compat for old frontend)
        "source_name": added[0]["source_name"] if added else pending_jobs[0]["source_name"],
        "schema_preview": added[0]["schema_preview"] if added else "",
        "errors": errors,
        "warehouse_autosave": warehouse_autosave,
    }
    return jsonify(payload), (202 if pending_jobs else 200)


# ---------------------------------------------------------------------------
# Cloud-only: load bundled sample data (Railway / Vercel)
# ---------------------------------------------------------------------------
SAMPLE_DIR = Path(__file__).resolve().parents[1] / "deploy" / "samples"


@bp.post("/api/session/<sid>/load-sample")
@require_session_ownership
def load_sample_data(sid: str):
    """Load a bundled sample Excel file into the session (cloud-managed only)."""
    is_cloud = bool(os.environ.get("RAILWAY_PROJECT_ID")) or os.environ.get("VERCEL") == "1"
    if not is_cloud:
        return jsonify({"error": "示例数据仅在云端演示环境可用"}), 403

    sample_path = SAMPLE_DIR / "Sample-data.xlsx"
    if not sample_path.is_file():
        return jsonify({"error": "示例数据文件未找到"}), 404

    user_id = _resolve_user_id()
    upload_dir = _scoped_dir(_BASE_UPLOAD_DIR, user_id)
    parsed_excel_dir = _scoped_dir(_BASE_UPLOAD_DIR, user_id) / ".parsed_excel"
    parsed_excel_dir.mkdir(parents=True, exist_ok=True)

    sess = session_manager.get_or_create(sid)

    # Avoid duplicate loads within the same session
    for entry in sess._sources:
        src = entry.get("source")
        if src and getattr(src, "file_path", "") == str(sample_path):
            return jsonify({"ok": True, "added": [], "duplicate": True,
                            "sources": sess.list_sources()})

    display_name = "示例数据-10城数据包"
    save_path = upload_dir / f"{sid[:8]}_sample_{uuid.uuid4().hex[:6]}_Sample-data.xlsx"
    try:
        import shutil
        shutil.copy2(str(sample_path), str(save_path))
        register_artifact(save_path, artifact_type="upload", session_id=sid)
    except Exception as exc:
        log.error("[load-sample] copy failed: %s", exc)
        return jsonify({"error": f"复制示例文件失败: {exc}"}), 500

    try:
        if excel_requires_job(str(save_path)):
            db_path = parsed_excel_dir / f"{sid[:8]}_sample_{uuid.uuid4().hex}.duckdb"
            job_id = sess.job_runner.create(
                lambda ctx, source_path=str(save_path), target=str(db_path), name=display_name:
                    parse_excel_job(ctx, source_path, target, name),
                job_type="excel_parse",
                label=display_name,
            )
            return jsonify({"ok": True, "added": [], "pending_jobs": [{
                "id": job_id, "type": "excel_parse",
                "source_name": display_name, "status": "queued",
            }], "sources": sess.list_sources()}), 202

        source = ExcelDataSource(str(save_path), display_name)
        schema = source.get_schema()
        source_id = sess.add_source(source)
        added = [{"source_id": source_id, "source_name": display_name,
                  "schema_preview": schema}]
    except Exception as exc:
        log.error("[load-sample] parse failed: %s\n%s", exc, traceback.format_exc())
        return jsonify({"error": f"示例数据解析失败: {exc}"}), 500

    return jsonify({"ok": True, "added": added, "pending_jobs": [],
                    "sources": sess.list_sources()})


@bp.post("/api/session/<sid>/upload-jobs/<jid>/finalize")
@require_session_ownership
def finalize_upload_job(sid: str, jid: str):
    """Attach a completed Excel parse job to the session exactly once."""
    user_id = _resolve_user_id()
    parsed_excel_dir = _scoped_dir(_BASE_UPLOAD_DIR, user_id) / ".parsed_excel"
    parsed_excel_dir.mkdir(parents=True, exist_ok=True)

    sess = session_manager.get_or_create(sid)
    job = sess.job_runner.get_status(jid)
    if job is not None and job.get("type") == "dataset_import":
        if job.get("status") != "succeeded":
            return jsonify({"error": "数据集导入尚未完成", "status": job.get("status")}), 409
        result = job.get("result") or {}
        try:
            from .datasets import catalog_for_session
            from data.sources.dataset import DatasetDataSource
            handle = catalog_for_session(sid).get(result["dataset_id"], snapshot_id=result["snapshot_id"], verify=True)
            with _finalize_lock:
                existing = next((entry for entry in sess._sources
                                 if getattr(getattr(entry.get("source"), "handle", None), "snapshot_id", None) == handle.snapshot_id), None)
                if existing is None:
                    source = DatasetDataSource(handle)
                    existing = {"id": sess.add_source(source), "source": source}
            source = existing["source"]
            return jsonify({"ok": True, "added": [{"source_id": existing["id"], "source_name": source.name,
                                                   "schema_preview": source.get_schema()}],
                            "sources": sess.list_sources(), "source_name": source.name,
                            "schema_preview": source.get_schema(), "warehouse_autosave": None})
        except (ValueError, TypeError, KeyError, OSError) as exc:
            return jsonify({"error": str(exc), "code": "dataset_unavailable"}), 400
    if job is None or job.get("type") != "excel_parse":
        return jsonify({"error": "Excel 解析任务不存在"}), 404
    if job.get("status") != "succeeded":
        return jsonify({
            "error": "Excel 解析任务尚未完成",
            "status": job.get("status"),
        }), 409

    result = job.get("result") or {}
    try:
        db_path = Path(result["db_path"]).resolve()
        db_path.relative_to(parsed_excel_dir.resolve())
    except (KeyError, OSError, RuntimeError, ValueError):
        return jsonify({"error": "解析任务产物路径无效"}), 500
    if not db_path.is_file():
        return jsonify({"error": "解析任务产物已不存在"}), 410

    with _finalize_lock:
        existing = next(
            (entry for entry in sess._sources
             if getattr(entry.get("source"), "_excel_job_id", None) == jid),
            None,
        )
        if existing is None:
            try:
                source = ExcelDataSource.from_database(
                    result["file_path"], result["filename"], str(db_path)
                )
                source._excel_job_id = jid
                source_id = sess.add_source(source)
                existing = {"id": source_id, "source": source}
            except Exception as exc:
                log.error("[upload] finalize FAILED job=%s: %s\n%s", jid, exc, traceback.format_exc())
                return jsonify({"error": f"挂载解析结果失败：{exc}"}), 500

    source = existing["source"]
    schema = source.get_schema()
    added = [{
        "source_id": existing["id"],
        "source_name": source.name,
        "schema_preview": schema,
    }]
    warehouse_autosave = _autosave_uploaded_warehouse(sess, sid, [source.name], user_id=user_id)
    return jsonify({
        "ok": True,
        "added": added,
        "sources": sess.list_sources(),
        "source_name": source.name,
        "schema_preview": schema,
        "warehouse_autosave": warehouse_autosave,
    })


@bp.post("/api/session/<sid>/connect-db")
@require_session_ownership
def connect_db(sid: str):
    if not _is_cloud() and not is_local_execution_allowed():
        return jsonify({
            "error": "该操作仅允许在本机发起",
            "code": "local_request_required",
        }), 403
    d = request.json or {}
    conn_str     = (d.get("connection_string") or "").strip()
    display_name = (d.get("name") or "").strip()
    # Use saved config if field left blank
    if not conn_str:
        saved = datasource_config_manager.get("sql")
        conn_str = (saved or {}).get("connection_string", "")
    if not conn_str:
        return jsonify({"error": "连接字符串不能为空"}), 400
    conn_str = _encode_db_password(conn_str)
    allow_local = (not _is_cloud()) and is_local_execution_allowed()
    db_error = validate_database_connection_string(
        conn_str,
        allow_loopback=allow_local,
        allow_local_files=allow_local,
    )
    if db_error:
        return jsonify({"error": db_error}), 400
    try:
        source = SQLDataSource(conn_str, display_name)
        sess = session_manager.get_or_create(sid)
        source_id = sess.add_source(source)
        datasource_config_manager.save("sql", {
            "connection_string": conn_str, "name": display_name
        })
        schema = source.get_schema()
        log.info("[connect-db] OK  sid=%s  source=%s  source_id=%s  tables=%d",
                 sid, source.name, source_id,
                 schema.count("Table:"))
        return jsonify({"ok": True, "source_id": source_id,
                        "source_name": source.name,
                        "schema_preview": schema,
                        "sources": sess.list_sources()})
    except Exception as exc:
        log.error("[connect-db] FAILED  sid=%s: %s\n%s", sid, exc, traceback.format_exc())
        return jsonify({"error": _friendly_conn_error(exc, "数据库")}), 400


@bp.get("/api/session/<sid>/sources")
@require_session_ownership
def list_sources(sid: str):
    """Return the list of all connected data sources for this session."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"sources": []})
    return jsonify({"sources": sess.list_sources()})


@bp.get("/api/data-warehouses")
@require_local_execution
def list_data_warehouses():
    """List locally saved data warehouse snapshots."""
    return jsonify(_list_warehouses(user_id=_resolve_user_id()))


@bp.post("/api/session/<sid>/data-warehouse/save")
@require_local_execution
@require_session_ownership
def save_data_warehouse(sid: str):
    """Save the current session's connected data sources as a reusable warehouse."""
    sess = session_manager.get(sid)
    if not sess or not sess._sources:
        return jsonify({"error": "当前没有可保存的数据源"}), 400

    name = (request.json or {}).get("name", "").strip()
    if not name:
        name = datetime.now().strftime("数据仓库_%Y%m%d_%H%M%S")

    try:
        saved = _save_current_warehouse(sess, sid, name, user_id=_resolve_user_id())
    except ValueError:
        return jsonify({"error": "当前数据源无法保存为数据仓库"}), 400
    return jsonify({
        "ok": True,
        **saved,
    })


@bp.post("/api/session/<sid>/data-warehouse/load")
@require_local_execution
@require_session_ownership
def load_data_warehouse(sid: str):
    """Replace current session data sources with a saved warehouse snapshot."""
    filename = (request.json or {}).get("filename", "").strip()
    if not filename:
        return jsonify({"error": "未指定数据仓库文件"}), 400
    user_id = _resolve_user_id()
    path = _warehouse_file(filename, user_id=user_id)
    if path is None:
        return jsonify({"error": "数据仓库不存在"}), 404
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"error": f"读取失败: {exc}"}), 500

    sess = session_manager.get_or_create(sid)
    restored = []
    errors = []
    for info in data.get("sources") or []:
        try:
            source = _restore_source(info, sid=sid, user_id=user_id)
            restored.append((source, bool(info.get("active", True))))
        except Exception as exc:
            errors.append(f"{info.get('name') or info.get('kind')}: {exc}")

    if not restored:
        return jsonify({"error": "数据仓库中的数据源均恢复失败", "errors": errors}), 400

    sess.data_source = None
    installed = [(sess.add_source(source), active) for source, active in restored]
    sess._active_ids = [source_id for source_id, active in installed if active]
    sess._combined_schema_cache = None
    sess._invalidate_merged_source()
    log.info(
        "[warehouse] loaded sid=%s file=%s restored=%d errors=%d",
        sid, path.name, len(restored), len(errors),
    )
    return jsonify({
        "ok": True,
        "name": data.get("name") or path.stem,
        "sources": sess.list_sources(),
        "errors": errors,
    })


@bp.delete("/api/data-warehouses/<filename>")
@require_local_execution
def delete_data_warehouse(filename: str):
    path = _warehouse_file(filename, user_id=_resolve_user_id())
    if path is None:
        return jsonify({"error": "数据仓库不存在"}), 404
    path.unlink()
    return jsonify({"ok": True})


@bp.post("/api/session/<sid>/sources/<source_id>/analysis-tables")
@require_session_ownership
def set_sql_analysis_tables(sid: str, source_id: str):
    """Persist the server-enforced analysis scope for one remote SQL source."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "session not found"}), 404
    entry = next((item for item in sess._sources if item["id"] == source_id), None)
    if not entry:
        return jsonify({"error": "data source not found"}), 404
    source = entry["source"]
    if not isinstance(source, SQLDataSource):
        return jsonify({"error": "only SQL data sources support table selection"}), 400
    tables = (request.json or {}).get("tables", [])
    if not isinstance(tables, list):
        return jsonify({"error": "tables must be a list"}), 400
    try:
        selected = source.set_analysis_tables(tables)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    sess._combined_schema_cache = None
    sess._invalidate_merged_source()
    return jsonify({"ok": True, "source_id": source_id, "tables": selected})


@bp.post("/api/session/<sid>/sources/<source_id>/toggle")
@require_session_ownership
def toggle_source(sid: str, source_id: str):
    """Toggle a data source active/inactive (multi-select)."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "session not found"}), 404
    new_state = sess.toggle_source(source_id)
    return jsonify({"ok": True, "active": new_state, "sources": sess.list_sources()})


@bp.delete("/api/session/<sid>/sources/<source_id>")
@require_session_ownership
def remove_source(sid: str, source_id: str):
    """Remove one data source from the session."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "session not found"}), 404
    sess.remove_source(source_id)
    return jsonify({"ok": True, "sources": sess.list_sources()})


@bp.get("/api/session/<sid>/preview")
@require_session_ownership
def preview_data(sid: str):
    """Return table metadata for all active sources. No row data — fast."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "no data source"}), 404
    active = sess._active_entries() if hasattr(sess, "_active_entries") else []
    if not active and sess.data_source:
        active = [{"source": sess.data_source}]
    if not active:
        return jsonify({"error": "no data source"}), 404
    # Merge tables from all active sources; tag each with source_id + source_name
    all_tables = []
    requires_table_selection = False
    for entry in active:
        src = entry["source"]
        selectable = isinstance(src, SQLDataSource)
        selected_names = set(src.get_analysis_tables()) if selectable else set()
        requires_table_selection = requires_table_selection or selectable
        for tbl in src.get_preview():
            tbl["source_id"]   = entry["id"]
            tbl["source_name"] = getattr(src, "name", "")
            # Selecting an analysis scope only makes sense for remote SQL
            # catalogs, which may expose thousands of very large tables.
            # Uploaded/local files are already a deliberate bounded selection.
            tbl["selectable_for_analysis"] = selectable
            tbl["selected_for_analysis"] = (
                selectable and tbl.get("name") in selected_names
            )
            all_tables.append(tbl)
    primary = active[0]["source"]
    return jsonify({
        "source_name": getattr(primary, "name", ""),
        "tables": all_tables,
        "requires_table_selection": requires_table_selection,
    })


@bp.get("/api/session/<sid>/preview-table")
@require_session_ownership
def preview_table(sid: str):
    """Return row data for a single table. Requires source_id when multi-source."""
    from flask import request as _req
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "no data source"}), 404
    table_name = _req.args.get("table", "")
    source_id  = _req.args.get("source_id", "")
    if not table_name:
        return jsonify({"error": "missing table parameter"}), 400

    # Find the right source: by source_id if provided, else first active, else any
    target_src = None
    if source_id and hasattr(sess, "_sources"):
        for entry in sess._sources:
            if entry["id"] == source_id:
                target_src = entry["source"]
                break
    if target_src is None:
        target_src = sess.data_source   # backward-compat fallback
    if target_src is None:
        return jsonify({"error": "no data source"}), 404

    data = target_src.get_preview_table(table_name, max_rows=100)
    return jsonify(data)


@bp.delete("/api/session/<sid>/datasource")
@require_session_ownership
def disconnect_source(sid: str):
    """Disconnect ALL data sources (clear entire list)."""
    sess = session_manager.get_or_create(sid)
    sess.data_source = None   # setter clears _sources list
    return jsonify({"ok": True})


@bp.post("/api/session/<sid>/connect-gsheets")
@require_session_ownership
def connect_gsheets(sid: str):
    import json as _json
    d = request.json or {}
    creds_raw = d.get("creds_json", "")
    spreadsheet = (d.get("spreadsheet") or "").strip()
    display_name = (d.get("name") or "").strip()

    # Use saved creds if field left blank
    if not creds_raw:
        saved = datasource_config_manager.get("gsheets")
        creds_raw = (saved or {}).get("creds_json", "")
    if not spreadsheet:
        saved = datasource_config_manager.get("gsheets")
        spreadsheet = (saved or {}).get("spreadsheet", "")

    if not creds_raw:
        return jsonify({"error": "服务账号 JSON 不能为空"}), 400
    if not spreadsheet:
        return jsonify({"error": "电子表格 URL 或 ID 不能为空"}), 400

    try:
        creds_dict = _json.loads(creds_raw) if isinstance(creds_raw, str) else creds_raw
    except Exception:
        return jsonify({"error": "服务账号 JSON 格式无效"}), 400

    try:
        source = GoogleSheetsDataSource(creds_dict, spreadsheet, display_name)
        sess = session_manager.get_or_create(sid)
        source_id = sess.add_source(source)
        datasource_config_manager.save("gsheets", {
            "creds_json": creds_raw if isinstance(creds_raw, str) else _json.dumps(creds_raw),
            "spreadsheet": spreadsheet, "name": display_name
        })
        return jsonify({"ok": True, "source_id": source_id,
                        "source_name": source.name,
                        "schema_preview": source.get_schema(),
                        "sources": sess.list_sources()})
    except Exception as exc:
        log.error("[connect-gsheets] FAILED: %s\n%s", exc, traceback.format_exc())
        return jsonify({"error": _friendly_conn_error(exc, "Google Sheets")}), 400


@bp.post("/api/session/<sid>/connect-feishu")
@require_session_ownership
def connect_feishu(sid: str):
    d = request.json or {}
    bitable = (d.get("bitable") or "").strip()
    table_id = (d.get("table") or "").strip()
    display_name = (d.get("name") or "").strip()

    # Fall back to saved config for blank link
    if not bitable:
        saved = datasource_config_manager.get("feishu") or {}
        bitable = saved.get("bitable", "")
        table_id = table_id or saved.get("table", "")
    if not bitable:
        return jsonify({"error": "飞书多维表格链接或 app_token 不能为空"}), 400

    try:
        app_token, resolved_table = parse_bitable_reference(bitable, table_id)
        if not resolved_table:
            tables = list_bitable_tables(bitable=bitable)["tables"]
            if len(tables) == 1:
                resolved_table = tables[0]["table_id"]
            else:
                return jsonify({"ok": False, "need_table": True,
                                "app_token": app_token, "tables": tables}), 200
        result = read_bitable_records(bitable=bitable, table_id=resolved_table)
        source = FeishuBitableDataSource(result["records"], display_name or "飞书多维表格")
        source._feishu_app_token = app_token
        source._feishu_table_id = resolved_table
        sess = session_manager.get_or_create(sid)
        source_id = sess.add_source(source)
        datasource_config_manager.save("feishu", {
            "bitable": bitable, "table": resolved_table, "name": display_name
        })
        return jsonify({"ok": True, "source_id": source_id,
                        "source_name": source.name,
                        "schema_preview": source.get_schema(),
                        "sources": sess.list_sources()})
    except FeishuBitableError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        log.error("[connect-feishu] FAILED: %s\n%s", exc, traceback.format_exc())
        return jsonify({"error": _friendly_conn_error(exc, "飞书多维表格")}), 400


@bp.post("/api/session/<sid>/connect-api")
@require_session_ownership
def connect_api(sid: str):
    d = request.json or {}
    requested_url = (d.get("url") or "").strip()
    auth_type = (d.get("auth_type") or "none").strip()
    auth_value = (d.get("auth_value") or "").strip()
    display_name = (d.get("name") or "").strip()

    # Fall back to saved config for blank fields. Saved credentials are only
    # reused for the saved endpoint, never for a URL supplied by the request.
    saved = datasource_config_manager.get("api") or {}
    saved_url = str(saved.get("url", "") or "").strip()
    using_saved_url = not requested_url
    url = requested_url or saved_url
    if not url:
        return jsonify({"error": "API URL 不能为空"}), 400
    same_endpoint = using_saved_url or url.strip().rstrip("/") == saved_url.strip().rstrip("/")
    if not auth_type or auth_type == "none":
        auth_type = saved.get("auth_type", "none") if same_endpoint else "none"
    if not auth_value and same_endpoint:
        auth_value = saved.get("auth_value", "")
    if auth_type not in ("none", "bearer", "api_key"):
        return jsonify({"error": "认证方式无效，支持: none / bearer / api_key"}), 400
    allow_private = not _is_cloud()
    allow_loopback = allow_private and is_local_request_trusted()
    try:
        validate_outbound_url(url, allow_private=allow_private, allow_loopback=allow_loopback)
    except ValueError as exc:
        return jsonify({"error": f"API URL 不允许访问: {exc}"}), 400

    try:
        source = HTTPAPIDataSource(
            url,
            auth_type,
            auth_value,
            display_name,
            allow_private=allow_private,
            allow_loopback=allow_loopback,
        )
        sess = session_manager.get_or_create(sid)
        source_id = sess.add_source(source)
        datasource_config_manager.save("api", {
            "url": url, "auth_type": auth_type,
            "auth_value": auth_value, "name": display_name
        })
        return jsonify({"ok": True, "source_id": source_id,
                        "source_name": source.name,
                        "schema_preview": source.get_schema(),
                        "sources": sess.list_sources()})
    except Exception as exc:
        log.error("[connect-api] FAILED: %s\n%s", exc, traceback.format_exc())
        return jsonify({"error": _friendly_conn_error(exc, "外部 API")}), 400


@bp.get("/api/datasource-configs")
def list_datasource_configs():
    return jsonify(datasource_config_manager.list_public())


@bp.delete("/api/datasource-configs/<ds_type>")
def delete_datasource_config(ds_type: str):
    datasource_config_manager.delete(ds_type)
    return jsonify({"ok": True})
