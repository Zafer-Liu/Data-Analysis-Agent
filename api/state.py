"""Shared singletons — import from here, never instantiate elsewhere."""
import json
import logging
import os
import re
from pathlib import Path

log = logging.getLogger(__name__)

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from data.session import SessionManager
from LLM.llm_config_manager import get_config_manager
from LLM.mcp_config_manager import get_mcp_config_manager
from data.datasource_config_manager import get_datasource_config_manager
from data.workspace import workspace_manager
from infrastructure.paths import content_data_path, is_cloud_managed_runtime


_REMOTE_CHART_OWNER = "local:remote-token"


def session_chart_owner(sess) -> str:
    if not is_cloud_managed_runtime() and getattr(sess, "remote_only", False):
        return _REMOTE_CHART_OWNER
    return str(getattr(sess, "owner_user_id", "") or "")


def request_chart_owner() -> str | None:
    """None is privileged local access. Missing hosted identity is never privileged."""
    from .local_access import is_restricted_remote_request
    if is_cloud_managed_runtime():
        from .auth import current_user
        return str((current_user() or {}).get("id") or "")
    return _REMOTE_CHART_OWNER if is_restricted_remote_request() else None


class _ChartStore:
    """Write-through chart store — persists HTML to disk so charts survive restarts.

    Each chart is owned by the account that generated it.  In hosted mode the
    per-chart owner sidecar is what authorizes HTTP reads of ``/api/chart``;
    charts without an owner record are not served to hosted clients.
    """

    def __init__(self, store_dir: Path):
        self._dir = store_dir
        self._dir.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _valid_id(cid: object) -> bool:
        # Chat uses uuid.hex and dashboard uses str(uuid). Never join a path
        # supplied by a URL or restored conversation without validation.
        return isinstance(cid, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", cid) is not None

    def path_for(self, cid: str) -> Path:
        if not self._valid_id(cid):
            raise KeyError(cid)
        return self._dir / f"{cid}.html"

    def save_chart(self, cid: str, html: str, owner_uid: str) -> None:
        path = self.path_for(cid)
        uid = str(owner_uid or "").strip()
        if is_cloud_managed_runtime() and not uid:
            raise PermissionError("cloud chart owner is required")
        # IDs are generated once. Never relabel an existing chart or publish
        # hosted HTML if writing the durable owner failed.
        with path.open("x", encoding="utf-8") as output:
            if uid:
                with (self._dir / f"{cid}.owner").open("x", encoding="utf-8") as owner:
                    owner.write(uid)
            output.write(html)

    def __setitem__(self, cid: str, html: str):
        self.save_chart(cid, html, request_chart_owner() or "")

    def __getitem__(self, cid: str) -> str:
        path = self.path_for(cid)
        if not path.is_file() or path.is_symlink():
            raise KeyError(cid)
        return path.read_text(encoding="utf-8")

    def __contains__(self, cid: object) -> bool:
        return self._valid_id(cid) and self.path_for(cid).is_file() and not self.path_for(cid).is_symlink()

    def get(self, cid: str, default=None):
        try:
            return self[cid]
        except (KeyError, OSError, UnicodeError):
            return default

    def owner_of(self, cid: str) -> str:
        if not self._valid_id(cid):
            return ""
        path = self._dir / f"{cid}.owner"
        try:
            return "" if path.is_symlink() else path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            return ""

    def can_read(self, cid: str, owner_uid: str | None) -> bool:
        if not self._valid_id(cid):
            return False
        if owner_uid is None:
            return not is_cloud_managed_runtime()
        return bool(owner_uid) and self.owner_of(cid) == owner_uid

    # ── spec 边车：{cid}.spec.json 记录可复现的生成参数 ────────────────────
    # 与 HTML 同目录同前缀。PNG 导出从这里取默认尺寸，图表迭代/审计从这里
    # 读 chart_type/sql/field_mapping/options，不必重新推断。

    def save_spec(self, cid: str, spec: dict) -> None:
        if cid not in self:
            raise KeyError(cid)
        (self._dir / f"{cid}.spec.json").write_text(
            json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def get_spec(self, cid: str) -> dict | None:
        p = self._dir / f"{cid}.spec.json"
        if not self._valid_id(cid) or p.is_symlink() or not p.is_file():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None


def _resolve_writable_dir(preferred: Path) -> Path:
    """Return *preferred* if writable, otherwise fall back to /tmp equivalent.

    Vercel Serverless (and similar read-only runtimes) mount the deploy
    directory as read-only.  /tmp is the only writable location there.
    """
    try:
        preferred.mkdir(parents=True, exist_ok=True)
        # Quick write-test so we don't silently fail later
        test = preferred / ".write_test"
        test.write_text("ok")
        test.unlink()
        return preferred
    except OSError as e:
        log.warning("[state] chart store dir %s not writable, using fallback: %s", preferred, e)
        fallback = Path("/tmp") / "baa" / preferred.name
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


_CHARTS_DIR = _resolve_writable_dir(content_data_path("outputs", "charts"))

session_manager: SessionManager = SessionManager()
config_manager = get_config_manager()
mcp_config_manager = get_mcp_config_manager()
datasource_config_manager = get_datasource_config_manager()
chart_store: _ChartStore = _ChartStore(_CHARTS_DIR)

# workspace_manager 已从 data.workspace 导入（模块级单例），直接可用


def check_session_ownership(sid: str) -> tuple[bool, str]:
    """Verify the authenticated user owns *sid*.  Returns (allowed, user_id).

    Local token-only clients can use only their server-created live sessions.
    Direct local clients cannot attach host resources to those sessions.
    In cloud mode the session's owner_user_id must match the Flask session uid.
    A session that is not in memory (evicted or on another worker) is checked
    against the durable ownership ledger; an unknown session is denied rather
    than trusted, because persisted sid-keyed data may still exist on disk.

    Callers that already have the ChatSession object should compare
    ``sess.owner_user_id`` directly rather than going through this helper.
    """
    is_cloud = bool(os.environ.get("RAILWAY_PROJECT_ID")) or os.environ.get("VERCEL") == "1"
    if not is_cloud:
        from .local_access import is_restricted_remote_request

        restricted = is_restricted_remote_request()
        sess = session_manager.get(sid)
        if restricted:
            # Missing or expired IDs must not be resurrected via get_or_create:
            # the workspace binding and other sid-keyed data may outlive them.
            return bool(sess and getattr(sess, "remote_only", False)
                        and not workspace_manager.workspace_id_for_session(sid)), ""
        return not getattr(sess, "remote_only", False), ""

    from .auth import current_user
    auth_user = current_user()
    if not auth_user:
        return False, ""
    user_id = auth_user["id"]

    from data import session_owner_store

    sess = session_manager.get(sid)
    if sess is None:
        recorded = session_owner_store.owner_of(sid)
        if not recorded:
            # Unknown session: deny rather than trust (persisted sid-keyed
            # data may exist on disk even when the session is not in memory).
            return False, user_id
        return recorded == user_id, user_id
    owner = str(getattr(sess, "owner_user_id", "") or "")
    if not owner:
        # A reloaded session object may have lost its in-memory owner; the
        # ledger is authoritative. Only a session the ledger has never seen
        # is adopted (legacy sessions created before isolation was added).
        recorded = session_owner_store.owner_of(sid)
        if recorded:
            if recorded != user_id:
                return False, user_id
            sess.owner_user_id = recorded
            return True, user_id
        sess.owner_user_id = user_id
        session_owner_store.claim(sid, user_id)
        return True, user_id
    if owner != user_id:
        return False, user_id
    session_owner_store.claim(sid, owner)
    return True, user_id


def require_session_ownership(f):
    """Decorator: require that the authenticated user owns the session in *sid*.

    The decorated function MUST have ``sid`` as its first argument.
    Returns a 403 JSON error when ownership fails.

    Usage::

        @bp.post("/api/session/<sid>/something")
        @require_session_ownership
        def something(sid: str):
            ...
    """
    from functools import wraps
    from flask import jsonify

    @wraps(f)
    def wrapper(sid: str, *args, **kwargs):
        allowed, user_id = check_session_ownership(sid)
        if not allowed:
            return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
        return f(sid, *args, **kwargs)
    return wrapper


def require_local_runtime_config(f):
    """Reject user-controlled platform configuration in managed cloud."""
    from functools import wraps
    from flask import jsonify
    from infrastructure.paths import is_cloud_managed_runtime

    @wraps(f)
    def wrapper(*args, **kwargs):
        if is_cloud_managed_runtime():
            return jsonify({
                "error": "云端运行配置由部署环境统一管理",
                "code": "cloud_config_read_only",
            }), 403
        return f(*args, **kwargs)

    return wrapper
