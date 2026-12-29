"""Blueprint: save / load / delete persistent sessions."""
import json
import logging
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from threading import RLock
from uuid import uuid4

from flask import Blueprint, request, jsonify

from .state import session_manager, config_manager, require_session_ownership
from data.connector import ExcelDataSource, CSVDataSource
from data.session import DISCOVERED_TOOL_TTL_TURNS, MAX_ACTIVE_DISCOVERED_TOOLS
from agent.reasoning import split_reasoning_tags
from infrastructure.artifact_lifecycle import register_session_file, soft_delete_session_group
from infrastructure.paths import content_data_path

log = logging.getLogger(__name__)

bp = Blueprint("saved_sessions", __name__)

SAVE_DIR = content_data_path("outputs", "Session")

SAVE_DIR.mkdir(parents=True, exist_ok=True)
_SAVE_LOCK = RLock()


def _write_session(path: Path, payload: dict) -> None:
    """Publish only complete JSON; a failed write must leave the last copy intact."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _is_cloud() -> bool:
    return bool(os.environ.get("RAILWAY_PROJECT_ID")) or os.environ.get("VERCEL") == "1"


def _scoped_save_dir() -> Path:
    """Return user-scoped session save directory in cloud mode."""
    if not _is_cloud():
        return SAVE_DIR
    try:
        from api.auth import current_user
        auth_user = current_user()
        if auth_user:
            import hashlib
            uid_hash = hashlib.sha256(auth_user["id"].encode("utf-8")).hexdigest()[:24]
            d = SAVE_DIR / uid_hash
            d.mkdir(parents=True, exist_ok=True)
            return d
    except Exception:
        pass
    return SAVE_DIR


def _visible_msg_count(history: list) -> int:
    """Count only user + assistant-with-text messages (exclude tool calls/results).

    sess.history now contains tool call chains (role=assistant with tool_calls,
    role=tool), but the user-facing "条数" should reflect actual conversation
    exchanges, not internal tool round-trips.
    """
    return sum(
        1 for m in history
        if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        and isinstance(m.get("content"), str) and m["content"].strip()
        and not m.get("tool_calls")                # not an intermediate tool-call entry
    )


def _collect_chart_ids(history: list) -> list[str]:
    """Gather every chart_id referenced across the conversation history.

    Chart HTML itself is already written through to disk by _ChartStore
    (outputs/charts/<cid>.html), so it survives restarts on its own — we only
    need the id list (e.g. to keep sess.chart_ids in sync for export).
    """
    ids: list[str] = []
    for msg in history:
        if not isinstance(msg.get("chart_ids"), list):
            continue
        for cid in msg["chart_ids"]:
            if isinstance(cid, str) and cid not in ids:
                ids.append(cid)
    return ids


def _normalize_reasoning_history(history: list) -> list:
    """Migrate legacy assistant messages that stored ``<think>`` in content."""
    for msg in history:
        if msg.get("role") != "assistant" or not isinstance(msg.get("content"), str):
            continue
        visible, embedded = split_reasoning_tags(msg["content"])
        if embedded:
            msg["content"] = visible
            prior = (msg.get("reasoning") or "").strip()
            msg["reasoning"] = "\n\n".join(x for x in (prior, embedded) if x)
    return history


def _repair_message_chain(history: list) -> tuple[list, int]:
    """Discard incomplete tool exchanges, never the later conversation."""
    repaired = []
    index = 0
    while index < len(history):
        msg = history[index] if isinstance(history[index], dict) else {}
        calls = msg.get("tool_calls") or []
        if msg.get("role") == "assistant" and calls:
            pending = {str(call["id"]) for call in calls if isinstance(call, dict) and call.get("id")}
            complete_ids = len(pending) == len(calls)
            results = []
            cursor = index + 1
            while cursor < len(history) and history[cursor].get("role") == "tool":
                call_id = str(history[cursor].get("tool_call_id") or "")
                if call_id in pending:
                    pending.remove(call_id)
                    results.append(history[cursor])
                cursor += 1
            if complete_ids and not pending:
                repaired.append(msg)
                repaired.extend(results)
            index = cursor
        else:
            # A result without a preceding call is not valid model history.
            if msg.get("role") != "tool":
                repaired.append(msg)
            index += 1
    return repaired, len(history) - len(repaired)


def _turn_active(sess) -> bool:
    # A refreshed or second tab can be idle while the SSE producer is still
    # appending to this SID. Never replace its history under a running turn.
    runner = getattr(sess, "_job_runner", None)
    return runner is not None and any(
        job.get("type") == "conversation_analysis"
        for job in runner.list_jobs(active_only=True, top_level_only=True)
    )


def _prepare_history(data: dict) -> tuple[list, int]:
    history = data.get("history") if isinstance(data, dict) else None
    if not isinstance(history, list) or any(not isinstance(msg, dict) for msg in history):
        raise ValueError("对话消息格式无效")
    if any(not isinstance(data.get(key) or {}, dict)
           for key in ("data_source", "workspace", "recovery_state")):
        raise ValueError("对话恢复状态格式无效")
    # Some legacy tool results contain structured JSON rather than text.
    for msg in history:
        if msg.get("role") == "tool" and not isinstance(msg.get("content"), str):
            msg["content"] = json.dumps(msg.get("content"), ensure_ascii=False)
    history, dropped = _repair_message_chain(_normalize_reasoning_history(history))
    if not _visible_msg_count(history):
        raise ValueError("该存档没有可恢复的对话消息")
    return history, dropped


def _install_history(sess, history: list, data: dict) -> None:
    # Commit only after parsing and restoring dependencies. Keep the SID for
    # jobs, workspace and model; never turn the source file into a write target.
    with _SAVE_LOCK:
        sess.autosave_filename = ""
        sess.autosave_name = str(data.get("name") or "")
        sess.history = history


# ── helpers ────────────────────────────────────────────────────────────────

def _safe_stem(name: str) -> str:
    """Turn an arbitrary name into a filesystem-safe stem (keep CJK)."""
    name = re.sub(r'[\\/:*?"<>|]', "_", name).strip()
    return name or "session"


def _ds_info(sess) -> dict | None:
    """Serialize data source metadata for JSON storage."""
    ds = sess.data_source
    if ds is None:
        return None
    info: dict = {"display_name": ds.name, "ds_type": type(ds).__name__}
    if isinstance(ds, (ExcelDataSource, CSVDataSource)):
        info["file_path"] = ds.file_path
    # The compatibility property above exposes just the first active source.
    # Never include connection credentials or remote connectors in chat saves.
    from .auth import is_desktop_client, run_mode
    if is_desktop_client() and run_mode() == "local":
        from data.sources.dataset import DatasetDataSource
        from .datasource import _serialize_source
        files = []
        for entry in sess._active_entries():
            if isinstance(entry['source'], (ExcelDataSource, CSVDataSource, DatasetDataSource)):
                saved = _serialize_source(entry, {entry['id']})
                if saved:
                    files.append(saved)
        if files:
            info['active_files'] = files
    return info


def _workspace_info(sid: str) -> dict | None:
    from data.workspace import workspace_manager
    runtime = workspace_manager.get(sid)
    if runtime is None:
        return None
    return {
        "workdir": str(runtime.workdir),
        "permission": runtime.permission,
        "workspace_id": runtime.workspace_id,
    }


def _recovery_state(sess) -> dict:
    return {
        "recent_sql": list(getattr(sess, "recent_sql", []))[-5:],
        "recent_artifacts": list(getattr(sess, "recent_artifacts", []))[-20:],
        "active_sources": [
            item for item in sess.list_sources() if item.get("active")
        ],
        "turn_activations": list(getattr(sess, "turn_activations", []))[-100:],
        "discovered_tools": list(getattr(sess, "discovered_tools", []))[
            -MAX_ACTIVE_DISCOVERED_TOOLS:
        ],
        "discovered_tool_turns": list(
            getattr(sess, "discovered_tool_turns", [])
        )[-DISCOVERED_TOOL_TTL_TURNS:],
        "discovered_mcp_tools": list(
            getattr(sess, "discovered_mcp_tools", [])
        )[-10:],
        "mcp_tool_last_used": dict(
            getattr(sess, "mcp_tool_last_used", {}) or {}
        ),
        "mcp_catalog_version": str(
            getattr(sess, "mcp_catalog_version", "") or ""
        ),
        "compaction_state": dict(getattr(sess, "compaction_state", {}) or {}),
        "usage_breakdowns": list(getattr(sess, "usage_breakdowns", []))[-100:],
        "total_cached_input_tokens": int(
            getattr(sess, "total_cached_input_tokens", 0) or 0
        ),
        "total_cache_write_tokens": int(
            getattr(sess, "total_cache_write_tokens", 0) or 0
        ),
    }


def save_autosave(sess, name: str = "") -> dict:
    """Only replace a file bound to this live conversation, never a caller's target_file."""
    if _is_cloud():
        return {"ok": False, "reason": "browser_local_required", "local_only": True}
    with _SAVE_LOCK:
        if not sess or not _visible_msg_count(sess.history):
            return {"ok": False, "reason": "empty"}
        sid = sess.session_id
        save_dir = _scoped_save_dir()
        stem = f"autosave_{_safe_stem(sid)}"
        path = save_dir / (sess.autosave_filename or f"{stem}.json")
        # A SID may have been revived for job history only, or reused to load
        # another conversation. Do not truncate the previous branch on disk.
        if not sess.autosave_filename and path.exists():
            path = save_dir / f"{stem}_{uuid4().hex}.json"
        payload = _browser_snapshot_payload(sess, sid, name or sess.autosave_name, autosave=True)
        _write_session(path, payload)
        sess.autosave_filename = path.name
        register_session_file(path, session_id=sid, autosave=True)
        return {"ok": True, "saved_at": payload["saved_at"], "filename": path.name}


def sync_autosave_after_rewind(sess) -> None:
    """Replace stale future autosave content after conversation time travel."""
    if _is_cloud():
        return
    if not sess.history:
        if sess.autosave_filename:
            (_scoped_save_dir() / sess.autosave_filename).unlink(missing_ok=True)
        return
    save_autosave(sess)


def _restore_files(sess, info: dict | None) -> int:
    """Restore active local files in the same order used by srcN__ table names."""
    from .auth import is_desktop_client, run_mode
    files = (info or {}).get('active_files')
    if not (is_desktop_client() and run_mode() == 'local' and isinstance(files, list) and files):
        sess.data_source = _restore_ds(info)
        return 0

    from .datasource import _restore_source
    missing = 0
    for item in files:
        if not isinstance(item, dict) or item.get('kind') not in ('csv', 'excel', 'dataset'):
            continue
        try:
            source = _restore_source(item, sid=sess.session_id)
        except Exception as exc:
            missing += 1
            log.warning('[session] saved file unavailable: %s', type(exc).__name__)
            continue
        sess.add_source(source)
    return missing


def _restore_ds(info: dict):
    """Re-instantiate a data source from saved metadata.

    Returns None when the source cannot be genuinely restored — the original
    file is missing, construction fails, or the rebuilt source has no usable
    table. The caller maps None → ds_lost so the frontend never shows a
    misleading "connected" state for a source that is not actually usable.
    """
    if not info:
        return None
    fp = info.get("file_path", "")
    if not fp or not Path(fp).exists():
        return None
    display = info.get("display_name", Path(fp).name)
    ext = Path(fp).suffix.lower()
    try:
        if info.get("ds_type") == "CSVDataSource" or ext == ".csv":
            ds = CSVDataSource(fp, display)
        else:
            ds = ExcelDataSource(fp, display)
    except Exception:
        return None
    # Verify the rebuilt source actually has at least one queryable table —
    # a file can exist on disk yet be empty/corrupt.
    try:
        if not ds.list_tables():
            return None
    except Exception:
        return None
    return ds


def _list_files() -> list[dict]:
    # Include both manual saves and autosave files; autosaves are flagged is_autosave=True
    save_dir = _scoped_save_dir()
    files = sorted(save_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    result = []
    for f in files:
        try:
            meta = json.loads(f.read_text(encoding="utf-8"))
            is_autosave = bool(meta.get("autosave")) or f.stem.startswith("autosave_")
            result.append({
                "filename":    f.name,
                "name":        meta.get("name", f.stem),
                "saved_at":    meta.get("saved_at", ""),
                "msg_count":   _visible_msg_count(meta.get("history", [])),
                "ds_name":     (meta.get("data_source") or {}).get("display_name", ""),
                "is_autosave": is_autosave,
                "session_id":  meta.get("session_id", ""),
            })
        except Exception:
            continue
    return result


def _session_file(filename: str) -> Path:
    """Resolve a saved-session filename inside the scoped SAVE_DIR."""
    return _scoped_save_dir() / Path(filename).name


# ── API endpoints ──────────────────────────────────────────────────────────

@bp.get("/api/saved-sessions")
def list_sessions():
    if _is_cloud():
        return jsonify([])
    files = _list_files()
    # The packaged WebView usually starts on a different loopback port, so
    # localStorage may not contain the previous SID. This is only a hint for
    # an explicit restore prompt, never permission to load a conversation.
    if "recovery_sid" in request.args:
        from .auth import is_desktop_client, run_mode
        if is_desktop_client() and run_mode() == "local":
            prior_sid = request.args["recovery_sid"]
            candidate = max(
                (item for item in files if item["is_autosave"] and item["msg_count"]),
                key=lambda item: (bool(prior_sid and item["session_id"] == prior_sid),
                                  str(item["saved_at"])),
                default=None,
            )
            if candidate:
                candidate["offer_restore"] = True
    return jsonify(files)


def _browser_snapshot_payload(sess, sid: str, name: str = "", *, autosave: bool = False) -> dict:
    saved_at = datetime.now().isoformat(timespec="seconds")
    data_source = _ds_info(sess)
    if _is_cloud() and data_source:
        # Do not persist an internal transient server path into IndexedDB.
        data_source = {
            "display_name": data_source.get("display_name", ""),
            "ds_type": data_source.get("ds_type", ""),
        }
    return {
        "name": name.strip() or (f"自动保存_{saved_at.replace('T', ' ')}" if autosave else datetime.now().strftime("对话_%Y%m%d_%H%M%S")),
        "saved_at": saved_at,
        "autosave": autosave,
        "session_id": sid,
        "model_provider": sess.model_provider,
        "history": sess.history,
        "total_input_tokens": sess.total_input_tokens,
        "total_output_tokens": sess.total_output_tokens,
        "data_source": data_source,
        "workspace": None if _is_cloud() else _workspace_info(sid),
        "recovery_state": _recovery_state(sess),
    }


def _restore_discovered_tool_state(sess, recovery: dict) -> None:
    """Restore the three-turn discovery window with legacy-list fallback."""
    legacy = [
        str(item) for item in recovery.get("discovered_tools", [])
        if str(item or "").strip()
    ][-MAX_ACTIVE_DISCOVERED_TOOLS:]
    raw_turns = recovery.get("discovered_tool_turns", [])
    turns = [
        [str(name) for name in turn if str(name or "").strip()]
        for turn in raw_turns[-DISCOVERED_TOOL_TTL_TURNS:]
        if isinstance(turn, list)
    ]
    sess.discovered_tool_turns = turns or ([legacy] if legacy else [])
    active: list[str] = []
    for turn in sess.discovered_tool_turns:
        for name in turn:
            if name in active:
                active.remove(name)
            active.append(name)
    sess.discovered_tools = active[-MAX_ACTIVE_DISCOVERED_TOOLS:]


@bp.post("/api/session/<sid>/snapshot")
@require_session_ownership
def snapshot_session(sid: str):
    """Return a no-store snapshot for browser-local persistence."""
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "会话不存在"}), 404
    if not _visible_msg_count(sess.history):
        return jsonify({"error": "对话为空，无需保存"}), 400
    body = request.get_json(silent=True) or {}
    payload = _browser_snapshot_payload(
        sess, sid, str(body.get("name") or ""), autosave=bool(body.get("autosave")),
    )
    response = jsonify({"ok": True, "payload": payload})
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/session/<sid>/restore-local")
@require_session_ownership
def restore_local_session(sid: str):
    """Restore a browser-owned conversation into server memory only."""
    if request.content_length and request.content_length > 20 * 1024 * 1024:
        return jsonify({"error": "本地对话快照过大，无法恢复"}), 413
    body = request.get_json(silent=True) or {}
    payload = body.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("history"), list):
        return jsonify({"error": "本地对话快照格式无效"}), 400
    if len(payload["history"]) > 5000:
        return jsonify({"error": "本地对话消息数量超过恢复上限"}), 400
    try:
        history, dropped_msgs = _prepare_history(payload)
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "本地对话消息格式无效或没有可恢复的消息"}), 400
    recovery = payload.get("recovery_state") or {}

    def _safe_token_count(value) -> int:
        try:
            return min(2_000_000_000, max(0, int(value or 0)))
        except (TypeError, ValueError):
            return 0

    sess = session_manager.get_or_create(sid)
    if _turn_active(sess):
        return jsonify({"error": "当前回合仍在执行，请稍后再恢复对话。"}), 409
    if _is_cloud():
        from .auth import current_user
        auth_user = current_user()
        if not auth_user:
            return jsonify({"error": "请先登录"}), 401
        from data import session_owner_store
        session_owner_store.claim_session(sess, auth_user["id"])

    sess.close_sources()
    try:
        from data.workspace import workspace_manager
        workspace_manager.unmount(sid)
    except Exception:
        log.debug("[session] local restore workspace unmount skipped sid=%s", sid)

    sess.total_input_tokens = _safe_token_count(payload.get("total_input_tokens"))
    sess.total_output_tokens = _safe_token_count(payload.get("total_output_tokens"))
    sess.last_prompt_tokens = 0
    sess.chart_ids = _collect_chart_ids(history)
    sess.last_reasoning = next(
        (m.get("reasoning", "") for m in reversed(history)
         if isinstance(m, dict) and m.get("role") == "assistant" and m.get("reasoning")),
        "",
    )
    sess.usage_breakdowns = [
        item for item in recovery.get("usage_breakdowns", []) if isinstance(item, dict)
    ][-100:]
    sess.total_cached_input_tokens = _safe_token_count(recovery.get("total_cached_input_tokens"))
    sess.total_cache_write_tokens = _safe_token_count(recovery.get("total_cache_write_tokens"))
    sess.recent_sql = [str(item)[:4000] for item in recovery.get("recent_sql", [])][-5:]
    sess.recent_artifacts = []
    sess.turn_activations = []
    _restore_discovered_tool_state(sess, recovery)
    sess.discovered_mcp_tools = [
        str(item) for item in recovery.get("discovered_mcp_tools", [])
        if str(item).startswith("mcp__")
    ][-10:]
    sess.mcp_tool_last_used = {}
    sess.mcp_catalog_version = ""
    sess.compaction_state = {
        "consecutive_failures": 0,
        "last_failure_type": "",
        "circuit_open": False,
        "last_attempt_at": 0.0,
        "last_success_at": 0.0,
    }
    if not body.get("keep_provider"):
        sess.model_provider = str(payload.get("model_provider") or "")

    _install_history(sess, history, payload)
    log.info(
        "[session] restored browser-local snapshot sid=%s msg_count=%d repaired=%d",
        sid, _visible_msg_count(sess.history), dropped_msgs,
    )
    response = jsonify({
        "ok": True,
        "name": str(payload.get("name") or ""),
        "history": sess.history,
        "model_provider": sess.model_provider,
        "saved_provider": str(payload.get("model_provider") or ""),
        "total_input": sess.total_input_tokens,
        "total_output": sess.total_output_tokens,
        "ds_connected": False,
        "ds_name": str((payload.get("data_source") or {}).get("display_name") or ""),
        "ds_lost": bool(payload.get("data_source")),
        "workspace_restored": False,
        "workspace_lost": False,
        "workspace_identity_mismatch": False,
    })
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/api/session/<sid>/autosave")
@require_session_ownership
def autosave_session(sid: str):
    """Compatibility endpoint for clients that request a post-turn save."""
    body = request.get_json(silent=True) or {}
    return jsonify(save_autosave(session_manager.get(sid), str(body.get("name") or "").strip()))


@bp.get("/api/session/<sid>/autosave")
@require_session_ownership
def get_autosave(sid: str):
    """Check whether an autosave exists for this session."""
    if _is_cloud():
        return jsonify({"exists": False, "local_only": True})
    save_dir = _scoped_save_dir()
    sess = session_manager.get(sid)
    filename = sess.autosave_filename if sess else ""
    path = save_dir / (filename or f"autosave_{_safe_stem(sid)}.json")
    if not path.exists():
        return jsonify({"exists": False})
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        return jsonify({
            "exists":    True,
            "saved_at":  meta.get("saved_at", ""),
            "msg_count": _visible_msg_count(meta.get("history", [])),
            "filename":  path.name,
        })
    except Exception:
        return jsonify({"exists": False})


@bp.post("/api/session/<sid>/save")
@require_session_ownership
def save_session(sid: str):
    if _is_cloud():
        return jsonify({"error": "网页版对话仅保存在当前浏览器，请刷新页面后重试", "local_only": True}), 409
    sess = session_manager.get(sid)
    if not sess:
        log.warning("[session] save  sid=%s  error=session not found", sid)
        return jsonify({"error": "会话不存在"}), 404
    if not _visible_msg_count(sess.history):
        return jsonify({"error": "对话为空，无需保存"}), 400

    name = (request.json or {}).get("name", "").strip()
    if not name:
        name = datetime.now().strftime("对话_%Y%m%d_%H%M%S")

    payload = {
        "name":               name,
        "saved_at":           datetime.now().isoformat(timespec="seconds"),
        "session_id":         sid,
        "model_provider":     sess.model_provider,
        "history":            sess.history,
        "total_input_tokens": sess.total_input_tokens,
        "total_output_tokens":sess.total_output_tokens,
        "data_source":        _ds_info(sess),
        "workspace":          _workspace_info(sid),
        "recovery_state":     _recovery_state(sess),
    }

    stem = _safe_stem(name)
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    save_dir = _scoped_save_dir()
    path = save_dir / f"{stem}_{ts}.json"
    with _SAVE_LOCK:
        if path.exists():
            path = save_dir / f"{stem}_{ts}_{uuid4().hex}.json"
        _write_session(path, payload)
    register_session_file(path, session_id=sid, autosave=False)

    log.info("[session] saved  sid=%s  name=%r  file=%s  msg_count=%d",
             sid, name, path.name, _visible_msg_count(sess.history))
    return jsonify({"ok": True, "filename": path.name, "name": name})


@bp.post("/api/session/<sid>/load")
@require_session_ownership
def load_session(sid: str):
    if _is_cloud():
        return jsonify({"error": "网页版对话应从当前浏览器恢复", "local_only": True}), 409
    from .local_access import is_local_execution_allowed

    if not is_local_execution_allowed():
        return jsonify({
            "error": "该操作仅允许在本机发起",
            "code": "local_request_required",
        }), 403
    filename = (request.json or {}).get("filename", "").strip()
    if not filename:
        return jsonify({"error": "未指定文件名"}), 400

    path = _session_file(filename)
    if not path.exists() or path.suffix != ".json":
        return jsonify({"error": "文件不存在"}), 404

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return jsonify({"error": f"读取失败: {exc}"}), 500

    try:
        history, dropped_msgs = _prepare_history(data)
    except (ValueError, TypeError, AttributeError):
        return jsonify({"error": "存档格式无效或没有可恢复的消息"}), 400
    sess = session_manager.get_or_create(sid)
    if _turn_active(sess):
        return jsonify({"error": "当前回合仍在执行，请稍后再恢复对话。"}), 409
    if dropped_msgs:
        log.warning("[session] load repaired dangling tool calls  sid=%s  dropped=%d",
                    sid, dropped_msgs)
    # Oversized restored histories get the cheap rule-based trim now; the
    # per-turn semantic compaction pipeline handles the rest on first use.
    from agent.compaction import _estimate_history_tokens, trim_oversized_tool_results
    if _estimate_history_tokens(history) > 60_000:
        history, trimmed = trim_oversized_tool_results(history)
        if trimmed:
            log.info("[session] load trimmed %d oversized tool results  sid=%s",
                     trimmed, sid)
    # Stale-restore hint: surfaced via build_recovery_context on the next turn.
    saved_at = str(data.get("saved_at") or "")
    sess.restored_saved_at = ""
    try:
        if saved_at:
            saved_time = datetime.fromisoformat(saved_at)
            if (datetime.now(saved_time.tzinfo) - saved_time).total_seconds() > 86_400:
                sess.restored_saved_at = saved_at
    except ValueError:
        pass
    keep_provider = (request.json or {}).get("keep_provider", False)
    if not keep_provider:
        sess.model_provider = data.get("model_provider", "")
    sess.total_input_tokens   = data.get("total_input_tokens", 0)
    sess.total_output_tokens  = data.get("total_output_tokens", 0)
    sess.last_prompt_tokens   = 0
    sess.last_reasoning = next(
        (m.get("reasoning", "") for m in reversed(history)
         if m.get("role") == "assistant" and m.get("reasoning")),
        "",
    )

    sess.chart_ids = _collect_chart_ids(history)

    recovery = data.get("recovery_state") or {}
    sess.usage_breakdowns = [
        item for item in recovery.get("usage_breakdowns", []) if isinstance(item, dict)
    ][-100:]
    sess.total_cached_input_tokens = int(
        recovery.get("total_cached_input_tokens") or 0
    )
    sess.total_cache_write_tokens = int(
        recovery.get("total_cache_write_tokens") or 0
    )
    sess.recent_sql = [str(item)[:4000] for item in recovery.get("recent_sql", [])][-5:]
    sess.recent_artifacts = []
    for artifact in recovery.get("recent_artifacts", [])[-20:]:
        if not isinstance(artifact, dict):
            continue
        item = dict(artifact)
        if item.get("artifact_id"):
            item["url"] = f"/api/session/{sid}/tool-results/{item['artifact_id']}"
        sess.recent_artifacts.append(item)
    sess.turn_activations = [
        dict(item) for item in recovery.get("turn_activations", [])[-100:]
        if isinstance(item, dict)
    ]
    _restore_discovered_tool_state(sess, recovery)
    sess.discovered_mcp_tools = [
        str(item) for item in recovery.get("discovered_mcp_tools", [])
        if str(item).startswith("mcp__")
    ][-10:]
    sess.mcp_tool_last_used = {
        str(name): float(value or 0)
        for name, value in dict(recovery.get("mcp_tool_last_used") or {}).items()
        if str(name) in sess.discovered_mcp_tools
    }
    sess.mcp_catalog_version = str(recovery.get("mcp_catalog_version") or "")
    sess.compaction_state = dict(recovery.get("compaction_state") or {
        "consecutive_failures": 0,
        "last_failure_type": "",
        "circuit_open": False,
        "last_attempt_at": 0.0,
        "last_success_at": 0.0,
    })

    # Restore the workspace first. Its persistent DuckDB and cache contain the
    # active tables and B6 result artifacts referenced by the saved session.
    from data.workspace import workspace_manager
    workspace_info = data.get("workspace") or {}
    workspace_restored = False
    workspace_lost = False
    workspace_identity_mismatch = False
    sess.data_source = None
    sess.workspace_id = ""
    if workspace_info.get("workdir"):
        ok, _message, runtime = workspace_manager.mount(
            sid,
            str(workspace_info.get("workdir")),
            permission=str(workspace_info.get("permission") or "read_only"),
            remember=True,
        )
        if ok and runtime is not None:
            saved_workspace_id = str(workspace_info.get("workspace_id") or "")
            saved_session_id = str(data.get("session_id") or "")
            # Before C0 workspace_id was simply session_id (also a UUID), so
            # that exact legacy value is a compatibility hint, not identity.
            is_legacy_identity = bool(
                saved_workspace_id and saved_workspace_id == saved_session_id
            )
            if (
                saved_workspace_id
                and not is_legacy_identity
                and saved_workspace_id != runtime.workspace_id
            ):
                workspace_manager.unmount(sid)
                workspace_lost = True
                workspace_identity_mismatch = True
            else:
                sess.workspace_id = runtime.workspace_id
                from api.workspace import _register_workdir_files
                reg = _register_workdir_files(sid, runtime)
                workspace_restored = not bool(reg.get("errors")) or bool(reg.get("reused"))
        else:
            workspace_lost = True

    ds_info = data.get("data_source")
    missing_files = 0 if workspace_restored else _restore_files(sess, ds_info)
    ds = sess.data_source

    _install_history(sess, history, data)
    ds_status = "connected" if ds else ("lost" if ds_info or workspace_lost else "none")
    log.info("[session] loaded  sid=%s  file=%s  name=%r  msg_count=%d  ds=%s  "
             "in_tokens=%d  out_tokens=%d",
             sid, filename, data.get("name", ""), _visible_msg_count(sess.history),
             ds_status, sess.total_input_tokens, sess.total_output_tokens)

    return jsonify({
        "ok":              True,
        "name":            data.get("name", ""),
        "history":         sess.history,
        "model_provider":  sess.model_provider,   # 实际生效的模型（keep_provider 时为原值）
        "saved_provider":  data.get("model_provider", ""),  # 存档中记录的模型（仅供参考）
        "total_input":     sess.total_input_tokens,
        "total_output":    sess.total_output_tokens,
        "ds_connected":    ds is not None,
        "ds_name":         ds.name if ds else (ds_info or {}).get("display_name", ""),
        "ds_lost":         ds is None and ds_info is not None,
        "missing_files":   missing_files,
        "workspace_restored": workspace_restored,
        "workspace_lost": workspace_lost,
        "workspace_identity_mismatch": workspace_identity_mismatch,
    })


@bp.post("/api/saved-sessions/<filename>/rename")
@bp.patch("/api/saved-sessions/<filename>")
def rename_session(filename: str):
    """Rename a saved conversation by updating its display name in metadata."""
    if _is_cloud():
        return jsonify({"error": "网页版对话应在当前浏览器中重命名", "local_only": True}), 409
    path = _session_file(filename)
    if not path.exists() or path.suffix != ".json":
        return jsonify({"error": "文件不存在"}), 404

    name = (request.json or {}).get("name", "").strip()
    if not name:
        return jsonify({"error": "名称不能为空"}), 400

    try:
        with _SAVE_LOCK:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["name"] = name
            data["renamed_at"] = datetime.now().isoformat(timespec="seconds")
            _write_session(path, data)
            sess = session_manager.get(data.get("session_id", ""))
            if sess and sess.autosave_filename == path.name:
                sess.autosave_name = name
    except Exception as exc:
        return jsonify({"error": f"重命名失败: {exc}"}), 500

    log.info("[session] renamed  file=%s  name=%r", path.name, name)
    return jsonify({"ok": True, "filename": path.name, "name": name})


@bp.delete("/api/saved-sessions/<filename>")
def delete_session(filename: str):
    if _is_cloud():
        return jsonify({"error": "网页版对话应从当前浏览器删除", "local_only": True}), 409
    path = _session_file(filename)
    if not path.exists() or path.suffix != ".json":
        return jsonify({"error": "文件不存在"}), 404
    try:
        cleanup = soft_delete_session_group(_scoped_save_dir(), path.name)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, **cleanup})
