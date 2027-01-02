"""Blueprint: file download endpoint for exported Excel / Word files.

A5 起：路由支持 ?sid=<session_id> 查询参数。
  - 带 sid：先查该 session 的 workspace artifacts_dir，找不到再查默认 outputs/exports
  - 不带 sid：只查默认 outputs/exports（向后兼容旧链接）
"""
import hashlib
import logging
import os
import re
from pathlib import Path
from urllib.parse import unquote
from infrastructure.paths import content_data_path

from flask import Blueprint, send_file, abort, request, jsonify, Response
from .state import check_session_ownership, require_session_ownership

log = logging.getLogger(__name__)

bp = Blueprint("output", __name__)

_EXPORT_DIR = str(content_data_path("outputs", "exports"))


def remote_export_dir(sid: str) -> Path:
    """Token-only exports must never share a filename namespace with local files."""
    return Path(_EXPORT_DIR) / "remote" / hashlib.sha256(sid.encode("utf-8")).hexdigest()


def cloud_export_owner_dir(user_id: str) -> Path:
    """Per-user export directory (hash of the user id) used in cloud mode.

    Exports generated while no workspace is mounted land here instead of the
    process-wide shared ``outputs/exports`` directory.
    """
    digest = hashlib.sha256(str(user_id).encode("utf-8")).hexdigest()[:24]
    return content_data_path("outputs", "exports", digest)


def _unquote_path_filename(filename: str) -> str:
    """Decode percent-encoding once; browsers encode non-ASCII download names."""
    decoded = unquote(filename)
    if re.search(r'[\\/\x00]', decoded) and not re.search(r'[\\/\x00]', filename):
        # Encoded path separators ("..%2F") could still escape the directory.
        return ""
    return decoded


def _session_export_names(sess) -> set[str]:
    """Export link paths recorded on the caller's own session receipt."""
    names: set[str] = set()
    for item in getattr(sess, "recent_artifacts", []) or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if not url.startswith("/api/export/"):
            continue
        raw = url[len("/api/export/"):].split("?", 1)[0].strip("/")
        if raw:
            names.add(raw)
            names.add(unquote(raw))
    return names


def _resolve_filepath(filename: str, *, allow_default_dir: bool = True) -> str | None:
    """按优先级查找文件，返回存在的绝对路径或 None。

    查找顺序：
      1. session 的 workspace artifacts_dir（如有 sid 且已挂载）
      2. 默认 outputs/exports/（仅 allow_default_dir=True 时；云模式只有
         用户自己的导出子目录）
    """
    # 安全校验：禁止路径穿越
    if ".." in filename or re.search(r'[\\/\x00]', filename):
        return None

    # 1. Prefer the immutable Workspace identity embedded in new links. This
    # remains valid after the session switches to another Workspace.
    workspace_id = (request.args.get("workspace_id") or "").strip()
    if workspace_id:
        try:
            from data.workspace import workspace_manager
            root = workspace_manager.root_for_workspace(workspace_id)
            if root is not None:
                artifacts_dir = (root / "artifacts").resolve()
                resolved = (artifacts_dir / filename).resolve()
                resolved.relative_to(artifacts_dir)
                if resolved.is_file():
                    return str(resolved)
        except (OSError, ValueError):
            pass

    # 2. Legacy links: current session workspace artifacts_dir.
    sid = (request.args.get("sid") or "").strip()
    if sid:
        try:
            from data.workspace import workspace_manager
            runtime = workspace_manager.get(sid)
            if runtime is not None:
                artifacts_path = os.path.join(str(runtime.artifacts_dir), filename)
                # 二次校验：resolve 后必须在 artifacts_dir 内（防符号链接逃逸）
                try:
                    resolved = os.path.realpath(artifacts_path)
                    if resolved.startswith(str(runtime.artifacts_dir.resolve())):
                        if os.path.isfile(resolved):
                            return resolved
                except OSError as e:
                    log.debug("[output] resolve path failed for %s: %s", artifacts_path, e)
        except Exception as e:
            log.warning("[output] workspace lookup failed for sid=%s: %s", sid, e)

    # 3. 查默认 outputs/exports/
    if allow_default_dir:
        default_path = os.path.join(_EXPORT_DIR, filename)
        if os.path.isfile(default_path):
            return default_path

    return None


def _resolve_cloud_export(sid: str, user_id: str, filename: str) -> str | None:
    """Cloud-mode resolution: only files tied to the caller's own session/user."""
    candidates = [filename]
    decoded = _unquote_path_filename(filename)
    if decoded:
        candidates.append(decoded)
    try:
        from api.state import session_manager
        sess = session_manager.get(sid)
    except Exception as e:
        log.warning("[output] session lookup failed for sid=%s: %s", sid, e)
        sess = None

    # 1/2. The caller's own session workspace artifacts (workspace_id is gated
    # separately in download_export).
    for name in candidates:
        resolved = _resolve_filepath(name, allow_default_dir=False)
        if resolved is not None:
            return resolved

    # 3. Shared fallback directory: never served in cloud mode. Only the
    # caller's own per-user subdirectory, for names present on their receipt.
    if user_id and sess is not None:
        receipt_names = _session_export_names(sess)
        owner_dir = cloud_export_owner_dir(user_id).resolve(strict=False)
        for name in candidates:
            if name not in receipt_names:
                continue
            try:
                resolved = (owner_dir / name).resolve()
                resolved.relative_to(owner_dir)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                return str(resolved)
    return None


@bp.get("/api/export/<path:filename>")
def download_export(filename: str):
    """Serve an exported file.

    查找顺序：session artifacts_dir（如有 ?sid=）→ outputs/exports/。
    Security: filename 经过路径穿越校验；artifacts_dir 路径 resolve 后必须在
    runtime.artifacts_dir 内。
    """
    sid = (request.args.get("sid") or "").strip()
    from infrastructure.paths import is_cloud_managed_runtime
    cloud = is_cloud_managed_runtime()
    owner_user_id = ""
    if cloud:
        if not sid:
            abort(403)
        allowed, owner_user_id = check_session_ownership(sid)
        if not allowed:
            abort(403)

        # A caller may only resolve the current Workspace or one explicitly
        # referenced by an artifact created in its own live session.
        requested_workspace = (request.args.get("workspace_id") or "").strip()
        if requested_workspace:
            from api.state import session_manager
            from data.workspace import workspace_manager

            sess = session_manager.get(sid)
            allowed_workspaces = {
                str(workspace_manager.workspace_id_for_session(sid) or ""),
                *{
                    str(item.get("workspace_id") or "")
                    for item in getattr(sess, "recent_artifacts", []) if isinstance(item, dict)
                },
            }
            if requested_workspace not in allowed_workspaces:
                abort(403)

    from .local_access import is_restricted_remote_request
    if cloud:
        filepath = _resolve_cloud_export(sid, owner_user_id, filename)
    elif is_restricted_remote_request():
        if not sid or not check_session_ownership(sid)[0] or request.args.get("workspace_id"):
            abort(403)
        root = remote_export_dir(sid)
        if Path(filename).name != filename or re.search(r'[\\/:\x00]', filename):
            abort(404)
        path = root / filename
        filepath = str(path) if path.resolve() == path and path.is_file() else None
    else:
        filepath = _resolve_filepath(filename)
    if filepath is None:
        # File expired, was cleaned, or the workspace/session no longer
        # resolves the artifact. Return a structured error so the front
        # end can surface "该文件已过期，请重新生成" instead of a bare 404
        # page the user can't act on.
        return jsonify({
            "error": "file_expired",
            "message": "该导出文件已过期或被清理，请重新生成。",
        }), 404

    response = send_file(filepath, as_attachment=True, download_name=filename)
    if cloud:
        response.headers["Cache-Control"] = "private, no-store"
    return response


@bp.get("/api/output/query/<sid>/<artifact_id>")
@require_session_ownership
def download_query_export(sid: str, artifact_id: str):
    """A live session receipt, not a path supplied by a download client, authorizes the file."""
    from io import BytesIO
    from pathlib import PurePosixPath
    from agent.query_delivery import read_export_receipt
    from agent.tools.workspace import WorkspaceToolService
    from .state import session_manager

    session = session_manager.get(sid)
    if session is None or not re.fullmatch(r'qe_[a-f0-9]{32}', artifact_id):
        abort(404)
    receipt = next((item for item in session.recent_artifacts
                    if isinstance(item, dict) and item.get('type') == 'file'
                    and item.get('artifact_id') == artifact_id and item.get('session_id') == sid
                    and item.get('url') == request.path), None)
    if not receipt:
        abort(404)
    try:
        content = read_export_receipt(WorkspaceToolService(sid), receipt)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        abort(404)
    response = send_file(BytesIO(content), as_attachment=True,
                         download_name=PurePosixPath(receipt['name']).name)
    response.headers['Cache-Control'] = 'private, no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@bp.get("/api/session/<sid>/tool-results/<artifact_id>")
@require_session_ownership
def read_tool_result(sid: str, artifact_id: str):
    """Read a B6 persisted result after validating it belongs to the session."""
    from api.state import session_manager
    from agent.tools.results import load_tool_result_artifact
    from data.workspace import workspace_manager

    sess = session_manager.get(sid)
    if sess is None:
        abort(404)
    allowed = any(
        item.get("artifact_id") == artifact_id
        for item in getattr(sess, "recent_artifacts", [])
    )
    if not allowed:
        abort(404)
    artifact = next(
        (item for item in getattr(sess, "recent_artifacts", [])
         if item.get("artifact_id") == artifact_id),
        {},
    )
    workspace_id = str(artifact.get("workspace_id") or "")
    runtime = workspace_manager.get_by_workspace(workspace_id) if workspace_id else workspace_manager.get(sid)
    workspace_root = workspace_manager.root_for_workspace(workspace_id) if workspace_id else None
    record = load_tool_result_artifact(
        artifact_id, runtime=runtime, workspace_root=workspace_root,
    )
    if record is None:
        abort(404)
    if request.args.get("format") == "json":
        return jsonify(record)
    return Response(
        str(record.get("data", "")),
        content_type=str(record.get("content_type") or "text/plain; charset=utf-8"),
        headers={
            "X-Artifact-Id": artifact_id,
            "X-Tool-Name": str(record.get("tool") or ""),
            "X-Content-SHA256": str(record.get("sha256") or ""),
        },
    )
