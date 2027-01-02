"""Blueprint: conversation (SSE streaming) and chart serving."""
import gzip
import json
import logging
import os
import re
import time
import uuid
from ast import literal_eval
from datetime import datetime, timezone
from functools import lru_cache
from queue import Empty, Full, Queue
from threading import Event, Thread

from flask import Blueprint, g, request, Response, jsonify

from .state import (
    session_manager, config_manager, chart_store, check_session_ownership,
    request_chart_owner, session_chart_owner,
)
from .local_access import is_local_execution_allowed, is_restricted_remote_request
from agent.activation import ActivationContext, INTERNAL_ACTIONS
from agent.agent import BusinessAgent
from agent.commands import CommandLoader, CommandType
from agent.execution import (
    TURN_LIMIT_ERROR_CODES,
    ExecutionCancelled, ExecutionDeadlineExceeded, ExecutionStopped,
    begin_request_execution, cancel_request_execution, finish_request_execution,
)
from agent.model_call_audit import audit_model_call
try:
    from agent.memory import (
        maybe_schedule_consolidation as _maybe_schedule_memory_consolidation,
        schedule_extraction as _schedule_memory_extraction,
    )
except ImportError:
    _maybe_schedule_memory_consolidation = None   # type: ignore[assignment]
    _schedule_memory_extraction = None            # type: ignore[assignment]
from agent.prompts import get_system_prompt
from agent.reasoning import split_reasoning_tags
from agent.retry import call_with_retry as _call_with_retry
from agent.skills import SkillLoader
from infrastructure.artifact_lifecycle import register_artifact

log = logging.getLogger(__name__)
bp = Blueprint("chat", __name__)

_STREAM_END = object()


def _feishu_delivery_enabled(session) -> bool:
    """Require both the session link and the application-level send switch."""
    if not (bool(getattr(session, "feishu_bot_enabled", False)) and getattr(session, "feishu_chat_id", "")):
        return False
    try:
        from data.feishu_bot_service import get_status

        connection = get_status()
        return bool(connection.enabled and connection.configured)
    except Exception:
        log.warning("[feishu] skip delivery because connection status is unavailable")
        return False


def _background_sse_relay(iterator):
    """Drain a chat generator even after the browser closes its response."""
    output: Queue = Queue(maxsize=128)
    downstream_closed = Event()

    def enqueue(item: object) -> bool:
        while not downstream_closed.is_set():
            try:
                output.put(item, timeout=0.25)
                return True
            except Full:
                continue
        return False

    def consume() -> None:
        try:
            for item in iterator:
                enqueue(item)
        except Exception:
            log.exception("[chat] background stream failed")
        finally:
            enqueue(_STREAM_END)

    producer = Thread(target=consume, name="web-chat-stream", daemon=True)
    producer.start()
    try:
        while True:
            try:
                item = output.get(timeout=1.0)
            except Empty:
                if not producer.is_alive():
                    break
                continue
            if item is _STREAM_END:
                break
            yield item
    finally:
        downstream_closed.set()


_PROMPT_SUGGESTION_DIRECTIVE = """You are a prompt suggestion engine.
Predict the single next message this user is most likely to type after reading the assistant's latest answer.
Return only the message text that should be prefilled in the chat input.
Do not explain, do not quote, do not use markdown, and do not mention that this is a suggestion.
Keep it short, concrete, and directly actionable."""


def format_feishu_ask_user(event: dict) -> str:
    """Render a Web-only choice card as a replyable Feishu text message."""
    question = str(event.get("question") or "请告诉我下一步希望继续处理什么。 ").strip()
    raw_options = event.get("options")
    if isinstance(raw_options, str):
        try:
            raw_options = json.loads(raw_options)
        except (TypeError, ValueError):
            try:
                raw_options = literal_eval(raw_options)
            except (ValueError, SyntaxError):
                raw_options = []
    options = [str(item).strip() for item in (raw_options or []) if str(item).strip()]
    if not options:
        return f"{question}\n\n请直接回复你的选择或补充具体需求。"
    numbered = "\n".join(f"{index}. {option}" for index, option in enumerate(options, start=1))
    return f"{question}\n\n请直接回复序号或选项文字：\n{numbered}"


def _visible_history_for_prompt_suggestion(
    history: list,
    max_messages: int = 80,
    max_chars: int = 9000,
    max_message_chars: int = 100_000,
) -> list[dict]:
    visible: list[dict] = []
    total = 0
    for msg in reversed(history or []):
        role = msg.get("role")
        content = str(msg.get("content") or "").strip()
        if role not in {"user", "assistant"} or not content or msg.get("tool_calls"):
            continue
        content = re.sub(r"\s+", " ", content)[:max_message_chars]
        total += len(content)
        visible.append({"role": role, "content": content})
        if len(visible) >= max_messages or total >= max_chars:
            break
    return list(reversed(visible))


def _sanitize_prompt_suggestion(text: str, max_len: int = 220) -> str:
    suggestion = str(text or "").strip()
    if not suggestion:
        return ""
    if re.search(r"(?is)<think(?:ing)?\b", suggestion) and not re.search(r"(?is)</think(?:ing)?\s*>", suggestion):
        return ""
    suggestion = re.sub(r"(?is)<think\b[^>]*>.*?</think\s*>", "", suggestion)
    suggestion = re.sub(r"(?is)<thinking\b[^>]*>.*?</thinking\s*>", "", suggestion)
    suggestion = re.sub(r"(?is)</?think(?:ing)?\b[^>]*>", "", suggestion)
    suggestion = re.sub(r"^```(?:\w+)?\s*", "", suggestion)
    suggestion = re.sub(r"\s*```$", "", suggestion)
    suggestion = suggestion.strip().strip("\"'“”‘’`")
    suggestion = re.sub(
        r"^(?:建议|用户下一步|下一条消息|next message|suggestion|user)\s*[:：]\s*",
        "",
        suggestion,
        flags=re.IGNORECASE,
    ).strip()
    suggestion = re.sub(r"^```(?:\w+)?\s*", "", suggestion)
    suggestion = re.sub(r"\s*```$", "", suggestion)
    suggestion = re.sub(r"^\s*[-*•]\s*", "", suggestion).strip()
    suggestion = re.sub(r"[ \t]+", " ", suggestion)
    suggestion = re.sub(r"\n{3,}", "\n\n", suggestion)
    if len(suggestion) > max_len:
        suggestion = suggestion[:max_len].rstrip("，,。.!！?？;；:：、 ")
    return suggestion


def _prompt_content_text(content) -> str:
    """Normalise OpenAI-compatible string and multipart final content."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        for key in ("text", "content", "value"):
            if key in content:
                return _prompt_content_text(content[key])
        return ""
    if isinstance(content, list):
        return "\n".join(
            part for part in (_prompt_content_text(item) for item in content) if part
        )
    return str(getattr(content, "text", "") or "")


def _final_prompt_suggestion_content(message) -> str:
    """Keep final answer, discard inline/separate provider reasoning fields."""
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
    text = _prompt_content_text(content).strip()
    visible, _reasoning = split_reasoning_tags(text)
    # Other reasoning models use <analysis> / <reasoning>, including an
    # unclosed tag when output stops at the token budget.
    visible = re.sub(
        r"<(?:analysis|reasoning)\b[^>]*>.*?(?:</(?:analysis|reasoning)>|$)", "", visible,
        flags=re.DOTALL | re.IGNORECASE,
    )
    return visible.strip()


def _prompt_suggestion_token_budget(config) -> int:
    """80% of the selected model's configured maximum completion length."""
    from LLM.llm_config_manager import auxiliary_token_limits

    _context_window, max_output_tokens = auxiliary_token_limits(config)
    return max_output_tokens


def _build_prompt_suggestion_messages(
    history: list,
    lang: str = "zh",
    *,
    max_context_tokens: int | None = None,
) -> list[dict]:
    # The history is text, so convert the model's token allowance with the
    # same conservative estimator used by the agent executor.
    max_chars = 9000 if not max_context_tokens else max(9000, int(max_context_tokens * 3.5))
    visible = _visible_history_for_prompt_suggestion(history, max_chars=max_chars)
    if len(visible) < 2:
        return []
    language_hint = (
        "Prefer Chinese unless the recent conversation is clearly in another language."
        if lang != "en" else
        "Prefer English unless the recent conversation is clearly in another language."
    )
    return [
        {"role": "system", "content": get_system_prompt()},
        *visible,
        {
            "role": "system",
            "content": f"{_PROMPT_SUGGESTION_DIRECTIVE}\n{language_hint}",
        },
    ]


def _fallback_prompt_suggestion(lang: str = "zh") -> str:
    return ""


def _build_team_context(sid: str, workspace_id: str = "", *, max_teams: int = 6, max_messages: int = 3) -> str:
    try:
        from agent.tools.workspace.teams import WorkspaceTeamStore

        store = WorkspaceTeamStore(sid, workspace_id=workspace_id)
        teams = store.list()
    except Exception as exc:
        log.debug("[teams] context unavailable sid=%s workspace=%s error=%s", sid, workspace_id, exc)
        return ""
    if not teams:
        return ""

    lines = [
        "Existing session analyst teams are available. Use team_status when details may be stale, "
        "agent_create to construct a member, agent_delegate to execute one, and team_delegate for parallel turns. "
        "send_message only delivers mailbox context; it does not execute a member.",
        "Delegated members have limited read-only tools for schema, data queries, knowledge search, "
        "and workspace file reading. They cannot mutate data or create nested teams.",
        "For a fresh user request, do not synthesize old member results as if they were new work. "
        "If prior team messages are from an earlier turn or may be stale, create/recreate the team "
        "or call team_delegate again for the required members before producing the final answer.",
        "Never invent a Dynamic Plan ID or describe a plan as created unless team_plan_create returned it. "
        "When the user asks to create or preview a plan without executing it, call team_plan_create before replying.",
    ]
    for team in teams[:max_teams]:
        name = str(team.get("name") or "")
        if not name:
            continue
        try:
            status = store.status(name)
        except Exception:
            status = team
        description = str(status.get("description") or "").strip()
        lines.append(
            f"- Team {name}: {len(status.get('members') or [])} members; "
            f"lead_unread={status.get('lead_unread_messages', 0)}; "
            f"description={description[:160] or 'none'}"
        )
        members = []
        for member in (status.get("members") or [])[:10]:
            last_message = str(member.get("last_message") or "").replace("\n", " ")[:90]
            members.append(
                f"{member.get('name', '')}"
                f"(role={member.get('role', '') or 'analyst'}, "
                f"status={member.get('status', 'idle')}, "
                f"unread={member.get('unread_messages', 0)}"
                f"{', last=' + last_message if last_message else ''})"
            )
        if members:
            lines.append("  Members: " + "; ".join(members))
        recent = status.get("recent_messages") or []
        for message in recent[-max_messages:]:
            body = str(message.get("message") or "").replace("\n", " ")[:140]
            if body:
                lines.append(
                    f"  Message {message.get('sender', '?')} -> {message.get('recipient', '?')}: {body}"
                )
    try:
        from agent.teams.dynamic_plans import DynamicTeamPlanStore

        dynamic_plans = DynamicTeamPlanStore(
            sid, workspace_id=workspace_id
        ).list()
        for plan in dynamic_plans[:8]:
            if plan.get("status") == "needs_review":
                task_ids = ", ".join(str(task.get("id")) for task in plan.get("tasks") or [])
                lines.append(
                    "  Dynamic Plan " + str(plan.get("id") or "")
                    + " requires revision: " + str(plan.get("review_summary") or "quality review blocked it")
                    + ". Select affected ids from [" + task_ids + "] and call team_delegate with team_name, review_plan_id and review_task_ids; downstream tasks are included automatically."
                )
            if plan.get("status") == "planned":
                lines.append(
                    "  Dynamic Plan " + str(plan.get("id") or "")
                    + " is planned but not running. When the user confirms execution, call team_delegate with team_name and plan_id only."
                )
            failed = [
                task for task in plan.get("tasks") or []
                if task.get("status") == "failed"
            ]
            if failed:
                lines.append(
                    "  Dynamic Plan "
                    f"{plan['id']} has retryable failed tasks: "
                    + ", ".join(str(task.get("id")) for task in failed)
                    + ". To retry, call team_delegate with team_name, "
                    "retry_plan_id and retry_task_ids; do not supply new prompts."
                )
    except Exception as exc:
        log.debug("[teams] dynamic plan context unavailable sid=%s error=%s", sid, exc)
    return "\n".join(lines)[:5000]


class ActivationRequestError(ValueError):
    def __init__(self, message: str, code: str = "invalid_activation") -> None:
        super().__init__(message)
        self.code = code


def _resolve_activation(sess, payload: dict, *, allow_session_skill: bool = False):
    """Resolve untrusted request names into server-owned typed definitions."""
    skill_name = str(payload.get("skill") or "").strip()
    command_name = str(payload.get("command") or "").strip().lstrip("/").lower()
    internal_action = str(payload.get("internal_action") or "").strip().lower()
    # Headless Feishu replies cannot carry the Web client's active-turn payload.
    # Permit one server-side continuation token there, and consume it exactly
    # once. Browser/desktop requests must always declare their own activation.
    if allow_session_skill:
        auto = getattr(sess, "auto_loaded_skill", "") or ""
        sess.auto_loaded_skill = ""
        if auto and not skill_name and not command_name and not internal_action:
            skill_name = auto

    # Compatibility window for S3: current confirmation cards still send
    # internal actions through `command`. S4 will emit `internal_action`.
    if command_name in INTERNAL_ACTIONS and not internal_action:
        internal_action, command_name = command_name, ""
    try:
        activation = ActivationContext(
            skill_name=skill_name,
            command_name=command_name,
            internal_action=internal_action,
        )
    except ValueError as exc:
        raise ActivationRequestError(
            "skill、command 和 internal_action 不能同时使用。",
            "activation_conflict",
        ) from exc

    if internal_action and internal_action not in INTERNAL_ACTIONS:
        raise ActivationRequestError("未知的内部操作。", "unknown_internal_action")

    from data.workspace import workspace_manager
    runtime = None if getattr(sess, "remote_only", False) else workspace_manager.get(sess.session_id)
    workspace_root = runtime.workdir if runtime else None
    skill_def = None
    command_def = None
    if skill_name:
        loader = SkillLoader(
            workspace_dir=(workspace_root / ".baa" / "skills") if workspace_root else None,
            user_id=str(getattr(sess, "owner_user_id", "") or ""),
        )
        skill_def = loader.load_all().get(skill_name)
        if skill_def is None:
            from agent.workflows.skills import get_session_workflow_skill
            skill_def = get_session_workflow_skill(sess.session_id, skill_name)
        if skill_def is None:
            raise ActivationRequestError(
                f"未知技能：{skill_name}", "unknown_skill",
            )
    elif command_name:
        loader = CommandLoader(
            workspace_dir=(workspace_root / ".baa" / "commands") if workspace_root else None,
            user_id=str(getattr(sess, "owner_user_id", "") or ""),
        )
        command_def = loader.load().get(command_name)
        if command_def is None:
            raise ActivationRequestError(
                f"未知斜杠命令：/{command_name}", "unknown_command",
            )
        if command_def.type is not CommandType.PROMPT:
            raise ActivationRequestError(
                f"/{command_def.name} 是 {command_def.type.value} 命令，不能提交给 Agent。",
                "command_not_agent_routable",
            )
        activation = ActivationContext(command_name=command_def.name)
    return activation, skill_def, command_def


def _resolve_data_context(sess, raw) -> dict | None:
    """Validate preview-selected remote SQL tables against active sources."""
    if not isinstance(raw, dict):
        return None
    requested = raw.get("tables")
    if not isinstance(requested, list):
        requested = [raw] if raw.get("table") else []
    requested = requested[:20]
    if not requested or not hasattr(sess, "_active_entries"):
        return None

    active = sess._active_entries()
    from data.sources.sql import SQLDataSource
    active_by_id = {entry.get("id"): (idx, entry.get("source"))
                    for idx, entry in enumerate(active, start=1)
                    if isinstance(entry.get("source"), SQLDataSource)}
    source_tables = {}
    all_names = []
    for source_id, (_, src) in active_by_id.items():
        try:
            source_tables[source_id] = src.list_catalog_tables()
            if not source_tables[source_id]:
                source_tables[source_id] = src.list_tables()
        except Exception:
            # Compatibility for lightweight/legacy SQL source implementations.
            try:
                source_tables[source_id] = src.list_tables()
            except Exception:
                source_tables[source_id] = []
        try:
            all_names.extend(source_tables[source_id])
        except Exception:
            pass
    collision = len(all_names) != len(set(all_names))

    valid_source_ids = {
        str(item.get("source_id") or "")
        for item in requested if isinstance(item, dict)
        and str(item.get("table") or "").strip()
           in source_tables.get(str(item.get("source_id") or ""), [])
    }
    cross_source = len(valid_source_ids) > 1

    resolved = []
    seen = set()
    for item in requested:
        if not isinstance(item, dict):
            continue
        source_id = str(item.get("source_id") or "")
        table = str(item.get("table") or "").strip()
        if (source_id, table) in seen or source_id not in active_by_id:
            continue
        idx, src = active_by_id[source_id]
        if table not in source_tables.get(source_id, []):
            continue
        seen.add((source_id, table))
        resolved.append({
            "source_id": source_id,
            "source_name": getattr(src, "name", "未命名"),
            "table": table,
            "query_table": f"src{idx}__{table}" if (collision or cross_source) else table,
        })
    return {"tables": resolved} if resolved else None


def _apply_sql_analysis_context(sess, data_context: dict | None) -> list[dict]:
    """Persist validated SQL scope and return active SQL sources still unscoped."""
    from data.sources.sql import SQLDataSource
    selected_by_source: dict[str, list[str]] = {}
    for item in (data_context or {}).get("tables", []):
        selected_by_source.setdefault(item["source_id"], []).append(item["table"])

    missing = []
    changed = False
    for entry in sess._active_entries() if hasattr(sess, "_active_entries") else []:
        src = entry.get("source")
        if not isinstance(src, SQLDataSource):
            continue
        if entry["id"] in selected_by_source:
            src.set_analysis_tables(selected_by_source[entry["id"]])
            changed = True
        if not src.get_analysis_tables():
            missing.append({"source_id": entry["id"], "source_name": getattr(src, "name", "SQL 数据库")})
    if changed:
        sess._combined_schema_cache = None
        if hasattr(sess, "_invalidate_merged_source"):
            sess._invalidate_merged_source()
    return missing


def _build_agent(
    sess, *, workspace_id: str | None = None, source_snapshot=None,
    hook_engine=None, hook_context=None, user_id: str = "",
    local_execution_allowed: bool = False,
) -> BusinessAgent:
    provider = sess.model_provider or config_manager.get_default_provider()
    if not provider:
        raise ValueError("未配置任何 LLM 模型，请先在「模型设置」中添加模型。")
    if not sess.model_provider:
        # Persist the resolved default so usage accounting and saved sessions
        # refer to the same stable catalog id used for the actual request.
        sess.model_provider = provider
    from LLM.llm_config_manager import get_llm_client
    client = get_llm_client(provider)
    cfg = config_manager.get_config(provider)
    # Use cached schema when available; recompute only after data source changes
    # (cache is invalidated by add_source / remove_source / toggle_source / data_source setter).
    if source_snapshot is not None:
        combined_schema = source_snapshot.combined_schema
    elif hasattr(sess, "get_combined_schema"):
        if not getattr(sess, "_combined_schema_cache", None):
            sess._combined_schema_cache = sess.get_combined_schema()
        combined_schema = sess._combined_schema_cache
    else:
        combined_schema = None
    active_sources = (
        list(source_snapshot.sources) if source_snapshot is not None else
        ([e["source"] for e in sess._active_entries()]
         if hasattr(sess, "_active_entries") else [])
    )
    if not active_sources and sess.data_source:
        active_sources = [sess.data_source]

    # 若有数据源但 schema 仍为空，尝试实时获取一次。
    # 若获取后仍为空（SQL 数据源连接断开、文件丢失等），报错提示用户重新连接，
    # 而不是让 LLM 无声地空转后输出空回复。
    if active_sources and not combined_schema:
        if source_snapshot is None:
            try:
                combined_schema = sess.get_combined_schema()
                sess._combined_schema_cache = combined_schema
            except Exception as exc:
                log.warning("[chat] schema fetch failed  sid=%s  error=%s", sess.session_id, exc)
                combined_schema = None
        if not combined_schema:
            src_names = "、".join(getattr(s, "name", "未知数据源") for s in active_sources)
            raise ValueError(
                f"数据源「{src_names}」的连接已断开（可能由服务重启引起），"
                "请在侧边栏重新连接数据源后再试。"
            )

    # Build (or reuse cached) MergedDataSource when ≥2 sources are active.
    # This enables cross-source JOIN / UNION in the agent.
    merged_source = (
        source_snapshot.merged_source if source_snapshot is not None else
        (sess.get_merged_source() if hasattr(sess, "get_merged_source") else None)
    )

    src_names = [getattr(s, "name", "?") for s in active_sources]
    log.debug("[chat] build_agent  provider=%s  model=%s  active_sources=%s  merged=%s",
              provider, cfg.model, src_names, merged_source is not None)

    provider_defaults = config_manager.DEFAULT_CONFIGS.get(provider, {})
    supports_prompt_cache = getattr(cfg, "supports_prompt_cache", None)
    if supports_prompt_cache is None:
        supports_prompt_cache = provider_defaults.get(
            "supports_prompt_cache", False
        )
    prompt_cache_mode = getattr(cfg, "prompt_cache_mode", None)
    if not prompt_cache_mode:
        prompt_cache_mode = provider_defaults.get("prompt_cache_mode", "none")

    # Restored chart IDs are untrusted, including for report exports on workers
    # that have no Flask request context. Use only the server's session owner.
    chart_owner = None if local_execution_allowed else session_chart_owner(sess)
    chart_ids = [cid for cid in getattr(sess, "chart_ids", [])
                 if chart_store.can_read(cid, chart_owner)]
    agent = BusinessAgent(
        client=client, model=cfg.model,
        data_source=(source_snapshot.primary if source_snapshot is not None else sess.data_source),
        combined_schema=combined_schema,
        all_sources=active_sources,
        merged_source=merged_source,
        enable_thinking=cfg.enable_thinking,
        thinking_budget=cfg.thinking_budget,
        chart_store=chart_store,
        session_chart_ids=chart_ids,
        color_scheme=getattr(sess, "ppt_color_scheme", "mckinsey"),
        session_id=sess.session_id,
        workspace_id=workspace_id,
        user_id=user_id,
        local_execution_allowed=local_execution_allowed,
        job_runner=sess.job_runner,
        context_window=getattr(cfg, "context_window", None),
        max_output_tokens=getattr(cfg, "max_output_tokens", None),
        hook_engine=hook_engine,
        hook_context=hook_context,
        compaction_state=getattr(sess, "compaction_state", None),
        provider=provider,
        usage_recorder=sess.record_usage,
        mcp_discovery_recorder=sess.record_discovered_mcp_tools,
        supports_prompt_cache=supports_prompt_cache,
        prompt_cache_mode=prompt_cache_mode,
        prompt_cache_retention=(
            getattr(cfg, "prompt_cache_retention", None)
            or provider_defaults.get("prompt_cache_retention", "in_memory")
        ),
        cache_breakpoint_strategy=(
            getattr(cfg, "cache_breakpoint_strategy", None)
            or provider_defaults.get(
                "cache_breakpoint_strategy", "stable_prefix"
            )
        ),
    )
    from Function.Knowledge.ontology_store import source_descriptors
    entries = (source_snapshot.entries if source_snapshot is not None
               else sess._active_entries() if hasattr(sess, "_active_entries") else [])
    agent._remote_only = bool(getattr(sess, "remote_only", False))
    agent._ontology_sources = source_descriptors(entries, sess.session_id)
    from infrastructure.optimization_config import load_optimization_config
    optimization = load_optimization_config()
    agent._approved_role_model_policy = optimization.get("tier_mapping")
    agent._model_routing_gate = optimization.get("gate")
    return agent


# ── Session lifecycle ──────────────────────────────────────────────────────

@bp.post("/api/session/new")
def new_session():
    owner_user_id = ""
    if bool(os.environ.get("RAILWAY_PROJECT_ID")) or os.environ.get("VERCEL") == "1":
        from .auth import current_user
        auth_user = current_user()
        if auth_user:
            owner_user_id = auth_user["id"]
    sess = session_manager.create(owner_user_id=owner_user_id)
    if is_restricted_remote_request():
        sess.remote_only = True
        return jsonify({"session_id": sess.session_id})
    if owner_user_id:
        from data import session_owner_store
        session_owner_store.claim(sess.session_id, owner_user_id)
    try:
        from agent.hooks.models import HookContext
        from data.hooks_store import load_engine

        load_engine().run_hooks(
            "session_start",
            HookContext(event_name="session_start", session_id=sess.session_id),
        )
    except Exception as exc:
        log.debug("[hooks] session_start skipped sid=%s error=%s", sess.session_id, exc)
    # Governance: trigger the 24h consolidation check on every new session.
    # workspace_id is not yet known here, so only user-level records are in
    # scope; workspace-level consolidation continues to fire at turn-end.
    if _maybe_schedule_memory_consolidation is not None and bool(
        (request.get_json(silent=True) or {}).get("memory_enabled", True)
    ):
        try:
            _start_user_id = owner_user_id or str(
                request.headers.get("X-BAA-User-ID") or "local-default"
            ).strip()[:200]
            _maybe_schedule_memory_consolidation(
                provider=config_manager.get_default_provider() or "",
                session_id=sess.session_id,
                user_id=_start_user_id,
                workspace_id="",
            )
        except Exception as exc:
            log.debug("[memory] session_start consolidation skipped sid=%s: %s", sess.session_id, exc)
    log.info("[session] created  sid=%s", sess.session_id)
    return jsonify({"session_id": sess.session_id})


@bp.get("/api/session/<sid>/ping")
def ping_session(sid: str):
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get(sid)
    if not sess:
        log.debug("[session] ping  sid=%s  alive=False", sid)
        return jsonify({"alive": False}), 404
    from api.saved_sessions import _visible_msg_count
    cnt = _visible_msg_count(sess.history)
    log.debug("[session] ping  sid=%s  alive=True  msg_count=%d", sid, cnt)
    return jsonify({"alive": True, "msg_count": cnt})


@bp.get("/api/session/<sid>/load-current")
def load_current_session(sid: str):
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get(sid)
    if not sess:
        log.warning("[session] load-current  sid=%s  not found", sid)
        return jsonify({"error": "session not found"}), 404
    from api.saved_sessions import _visible_msg_count
    cnt = _visible_msg_count(sess.history)
    log.info("[session] load-current  sid=%s  msg_count=%d", sid, cnt)
    return jsonify({
        "history":      sess.history,
        "total_input":  sess.total_input_tokens,
        "total_output": sess.total_output_tokens,
        "total_cached_input": getattr(sess, "total_cached_input_tokens", 0),
        "total_cache_write": getattr(sess, "total_cache_write_tokens", 0),
        "usage_breakdowns": list(getattr(sess, "usage_breakdowns", []))[-100:],
        "msg_count":    cnt,
    })


@bp.get("/api/session/<sid>/token-metrics")
def get_token_metrics(sid: str):
    """Return bounded per-call Token diagnostics without prompt contents."""
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get(sid)
    if not sess:
        return jsonify({"error": "session not found"}), 404
    breakdowns = list(getattr(sess, "usage_breakdowns", []) or [])[-100:]
    actual_prompt = sum(
        int(item.get("actual_prompt_tokens") or 0)
        for item in breakdowns if isinstance(item, dict)
    )
    estimated_prompt = sum(
        int(item.get("payload_tokens_est") or 0)
        for item in breakdowns if isinstance(item, dict)
    )
    estimation_error_pct = (
        round(abs(estimated_prompt - actual_prompt) / actual_prompt * 100, 2)
        if actual_prompt else None
    )
    total_input = int(getattr(sess, "total_input_tokens", 0) or 0)
    total_cached = int(getattr(sess, "total_cached_input_tokens", 0) or 0)
    return jsonify({
        "ok": True,
        "calls_retained": len(breakdowns),
        "retention_limit": 100,
        "total_input_tokens": total_input,
        "total_output_tokens": int(getattr(sess, "total_output_tokens", 0) or 0),
        "total_cached_input_tokens": total_cached,
        "total_cache_write_tokens": int(
            getattr(sess, "total_cache_write_tokens", 0) or 0
        ),
        "cache_hit_ratio": (
            round(total_cached / total_input, 4) if total_input else 0.0
        ),
        "estimated_prompt_tokens_retained": estimated_prompt,
        "actual_prompt_tokens_retained": actual_prompt,
        "estimation_error_pct": estimation_error_pct,
        "breakdowns": breakdowns,
    })


@bp.get("/api/session/<sid>/cost-events")
def get_cost_events(sid: str):
    """Return this session's bounded, numeric-only cost audit trail."""
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    try:
        limit = max(1, min(int(request.args.get("limit", "100")), 500))
    except ValueError:
        return jsonify({"error": "limit must be an integer", "code": "invalid_request"}), 400
    try:
        trend_days = max(1, min(int(request.args.get("trend_days", "90")), 90))
    except ValueError:
        return jsonify({"error": "trend_days must be an integer", "code": "invalid_request"}), 400
    from data.cost_event_store import get_cost_event_store
    store = get_cost_event_store()
    from agent.context_optimization import recommend_context_optimization
    from infrastructure.optimization_config import load_optimization_config
    session = session_manager.get(sid)
    breakdowns = list(getattr(session, "usage_breakdowns", None) or [])
    latest_breakdown = breakdowns[-1] if breakdowns else {}
    return jsonify({
        "ok": True,
        "context_advice": recommend_context_optimization(latest_breakdown, gate=load_optimization_config().get("gate")),
        "unavailable_usage_calls": getattr(session, "unavailable_usage_calls", 0),
        "summary": store.summary(session_id=sid),
        "cache_trends": store.cache_trends(session_id=sid, days=trend_days),
        "events": store.list_events(session_id=sid, limit=limit),
    })


@bp.post("/api/session/<sid>/clear")
def clear_history(sid: str):
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get_or_create(sid)
    old_count = len(sess.history)
    sess.clear_history()
    log.info("[session] clear  sid=%s  cleared=%d entries", sid, old_count)
    return jsonify({"ok": True})


# ── Chart serving ──────────────────────────────────────────────────────────

def _chart_read_allowed(chart_id: str) -> bool:
    return chart_store.can_read(chart_id, request_chart_owner())


# Sandboxed frames have an opaque origin. Some WebViews block even the
# application's own static scripts there. Inline only our fixed public assets,
# never a URL or file name supplied by chart data. Keep stored charts small.
_CHART_SCRIPTS = ("vendor/plotly.min.js", "vendor/echarts.min.js", "vendor/d3.v7.min.js")


@lru_cache(maxsize=4)
def _chart_script(asset: str) -> bytes:
    from infrastructure.paths import resource_path
    if asset not in _CHART_SCRIPTS and asset != "js/chart-frame.js":
        raise ValueError("Unknown chart asset")
    script = resource_path("static", asset).read_bytes()
    if re.search(br"</script", script, re.I):
        raise ValueError("Unsafe inline chart asset")
    return script


def _sandbox_chart_document(html: str) -> bytes:
    frame = b'<script data-chart-frame>' + _chart_script("js/chart-frame.js") + b'\n</script>'
    doc = html.encode("utf-8")
    for asset in _CHART_SCRIPTS:
        for quote in ("'", '"'):
            tag = f"<script src={quote}/static/{asset}{quote}></script>".encode()
            if tag in doc:
                doc = doc.replace(tag, b"<script>" + _chart_script(asset) + b"\n</script>", 1)
    body, end, suffix = doc.rpartition(b"</body>")
    return body + frame + end + suffix if end else doc + frame


@bp.get("/api/chart/<chart_id>")
def serve_chart(chart_id: str):
    if not _chart_read_allowed(chart_id):
        return "Chart not found", 404
    html = chart_store.get(chart_id)
    if not html:
        log.warning("[chart] not found  chart_id=%s", chart_id)
        return "Chart not found", 404
    document = _sandbox_chart_document(html)
    response = Response(mimetype="text/html")
    response.vary.add("Accept-Encoding")
    if request.accept_encodings["gzip"] > 0:
        document = gzip.compress(document, compresslevel=1)
        response.headers["Content-Encoding"] = "gzip"
    response.set_data(document)
    return response


def _charts_theme():
    """导入 charts.theme，路径未引导时兜底补 sys.path。

    正常流程 agent.prompts 已把 Function/Charts_generation 放进 sys.path；
    兜底分支服务"重启后直接导出存量图表"的冷启动场景。
    """
    try:
        from charts import theme
        return theme
    except ImportError:
        import sys as _sys
        from infrastructure.paths import resource_root
        _p = str(resource_root()) + os.sep + os.path.join("Function", "Charts_generation")
        if _p not in _sys.path:
            _sys.path.insert(0, _p)
        from charts import theme
        return theme


def _spec_png_size(chart_id: str):
    """从 spec 边车读尺寸预设（无 spec / 非预设取值返回 None）。"""
    try:
        theme = _charts_theme()
        preset = theme.SIZE_PRESETS.get(
            str((chart_store.get_spec(chart_id) or {}).get("size") or "").strip().lower()
        )
        return preset or None
    except Exception:
        return None


@bp.get("/api/chart/<chart_id>/png")
def export_chart_png(chart_id: str):
    """服务端 PNG 导出：按存储 HTML 里的 plotly figure 静态渲染（WYSIWYG）。

    尺寸优先级：?w/&h= 显式参数 > spec 边车里的 size 预设 > 默认 1280x720；
    ?scale=1-3 控制倍率（默认 2）；?download=1 以附件下载。
    kaleido 未安装返回 501（可选依赖）；echarts/d3 图表返回 415。
    """
    if not _chart_read_allowed(chart_id):
        return jsonify({"error": "Chart not found", "code": "not_found"}), 404
    html = chart_store.get(chart_id)
    if not html:
        log.warning("[chart] png export not found  chart_id=%s", chart_id)
        return jsonify({"error": "Chart not found", "code": "not_found"}), 404

    width = request.args.get("w", type=int) or 0
    height = request.args.get("h", type=int) or 0
    if not width or not height:
        preset = _spec_png_size(chart_id)
        if preset:
            width = width or preset["width"]
            height = height or preset["height"]
    width = width or 1280
    height = height or 720
    scale = min(max(request.args.get("scale", 2, type=int) or 2, 1), 3)

    try:
        theme = _charts_theme()
        png = theme.render_png_bytes(html, width=width, height=height, scale=scale)
    except ImportError as exc:
        return jsonify({"error": str(exc), "code": "kaleido_missing"}), 501
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "unsupported"}), 415
    except Exception as exc:
        log.warning("[chart] png export failed  chart_id=%s  error=%s", chart_id, exc)
        return jsonify({"error": f"PNG export failed: {exc}", "code": "render_error"}), 500

    disposition = "attachment" if request.args.get("download") else "inline"
    resp = Response(png, mimetype="image/png")
    resp.headers["Content-Disposition"] = f'{disposition}; filename="chart-{chart_id[:8]}.png"'
    return resp


# ── Stop ───────────────────────────────────────────────────────────────────

@bp.post("/api/session/<sid>/stop")
def stop_session(sid: str):
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get(sid)
    body = request.get_json(silent=True)
    request_id = str(body.get("request_id") or body.get("requestId") or "") if isinstance(body, dict) else ""
    context = cancel_request_execution(sid, request_id=request_id)
    if sess and context is not None:
        sess.cancel_requested = True  # UI compatibility; execution uses the captured token.
        job_id = str(getattr(context, "job_id", "") or "")
        runner = getattr(sess, "job_runner", None)
        if runner is not None and job_id:
            # cancel marks a running tracked Job canceling; cancel_tracked would
            # acknowledge it and release the workspace before its body exits.
            runner.cancel(job_id)
        try:
            from agent.hooks.models import HookContext
            from data.hooks_store import load_engine

            load_engine(local_execution_allowed=is_local_execution_allowed()).run_hooks(
                "stop",
                HookContext(event_name="stop", session_id=sid, message="stop requested"),
            )
        except Exception as exc:
            log.debug("[hooks] stop skipped sid=%s error=%s", sid, exc)
        log.info("[session] stop requested  sid=%s", sid)
    return jsonify({"ok": True, "stopping": context is not None,
                    "request_id": context.request_id if context is not None else request_id})


# ── Prompt suggestion ───────────────────────────────────────────────────────

@bp.post("/api/session/<sid>/prompt-suggestion")
def prompt_suggestion(sid: str):
    log.debug("[prompt-suggestion] called sid=%s", sid)
    allowed, _uid = check_session_ownership(sid)
    if not allowed:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    sess = session_manager.get(sid)
    if not sess:
        log.warning("[prompt-suggestion] session not found sid=%s", sid)
        return jsonify({"ok": False, "suggestion": ""}), 404

    provider = sess.model_provider or config_manager.get_default_provider()
    cfg = config_manager.get_config(provider) if provider else None
    if not provider or cfg is None:
        log.warning("[prompt-suggestion] no provider/config sid=%s provider=%s", sid, provider)
        return jsonify({"ok": False, "suggestion": ""})

    from LLM.llm_config_manager import auxiliary_token_limits
    context_budget, output_budget = auxiliary_token_limits(cfg)
    lang = str((request.json or {}).get("lang") or "zh").lower()
    messages = _build_prompt_suggestion_messages(
        sess.history, lang=lang, max_context_tokens=context_budget,
    )
    if not messages:
        log.info("[prompt-suggestion] history too short sid=%s history_len=%d", sid, len(sess.history or []))
        return jsonify({"ok": False, "suggestion": ""})

    log.debug("[prompt-suggestion] calling LLM sid=%s provider=%s model=%s msg_count=%d",
              sid, provider, cfg.model, len(messages))
    try:
        from LLM.llm_config_manager import get_llm_client
        client = get_llm_client(provider)
        budget = _prompt_suggestion_token_budget(cfg)
        audit = audit_model_call(
            user_id=_uid or "", session_id=sid, source="web",
            purpose="prompt_suggestion", billing_scope="platform",
            provider=provider, model=cfg.model,
        )
        response = _call_with_retry(
            client.chat.completions.create,
            on_attempt=audit.attempt,
            model=cfg.model,
            messages=messages,
            temperature=0.25,
            max_tokens=budget,
        )
        audit.succeed(response)
        message = response.choices[0].message if response.choices else None
        raw = _final_prompt_suggestion_content(message) if message is not None else ""
        log.debug(
            "[prompt-suggestion] response sid=%s context_budget=%d output_budget=%d chars=%d has_final=%s",
            sid, context_budget, output_budget, len(raw), bool(raw),
        )
        suggestion = _sanitize_prompt_suggestion(raw)
        log.debug("[prompt-suggestion] sanitized sid=%s chars=%d", sid, len(suggestion or ""))
    except Exception as exc:
        if "audit" in locals():
            audit.fail(exc)
        log.warning("[prompt-suggestion] LLM call failed sid=%s error=%s", sid, exc)
        return jsonify({"ok": False, "suggestion": ""})

    log.info("[prompt-suggestion] result sid=%s ok=%s chars=%d", sid, bool(suggestion), len(suggestion or ""))
    return jsonify({"ok": bool(suggestion), "suggestion": suggestion})


# ── Chat SSE ───────────────────────────────────────────────────────────────

@bp.post("/api/session/<sid>/chat")
def chat_stream(sid: str):
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({
            "error": "请求正文必须是 JSON 对象",
            "code": "invalid_request_body",
        }), 400
    raw_message = d.get("message")
    if raw_message is not None and not isinstance(raw_message, str):
        return jsonify({
            "error": "消息必须是字符串",
            "code": "invalid_message_type",
        }), 400
    message = (raw_message or "").strip()
    if not message:
        return jsonify({"error": "消息不能为空"}), 400

    is_internal_feishu = bool(getattr(g, "feishu_inbound", False))
    # Check before session creation, model changes or acquiring a workspace lease.
    if not is_internal_feishu and not check_session_ownership(sid)[0]:
        return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
    local_execution_allowed = is_local_execution_allowed()
    sess = session_manager.get_or_create(sid)
    user_id = str(
        request.headers.get("X-BAA-User-ID")
        or d.get("user_id")
        or "local-default"
    ).strip()[:200]
    req_model_id = str(d.get("model_id") or "").strip()
    if req_model_id and config_manager.get_config(req_model_id):
        from infrastructure.paths import is_cloud_managed_runtime

        if not is_cloud_managed_runtime() or config_manager.is_hosted_provider(req_model_id):
            sess.model_provider = req_model_id
    selected_provider = sess.model_provider or config_manager.get_default_provider()
    hosted_model = config_manager.get_hosted_model(selected_provider or "")
    # Cloud / desktop modes: use authenticated user and enforce token quota
    from .auth import is_desktop_client, run_mode as _run_mode
    mode = _run_mode()
    desktop_autosave = (mode == "local" and is_desktop_client() and not is_internal_feishu
                        and local_execution_allowed)
    if mode in ("cloud", "desktop"):
        from .auth import current_user
        from data.auth_store import check_quota, get_bonus_balance
        auth_user = current_user()
        if not auth_user and not is_internal_feishu:
            return jsonify({"error": "请先登录", "needs_auth": True}), 401
        user_id = (
            str(getattr(sess, "owner_user_id", "") or "feishu-bot")
            if is_internal_feishu else auth_user["id"]
        )
        # Ownership check: refuse access when another user owns this session
        owner = getattr(sess, "owner_user_id", "")
        if owner and owner != user_id:
            log.warning("[security] session ownership mismatch sid=%s owner=%s requester=%s",
                       sid, owner, user_id)
            return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
        if not owner:
            from data import session_owner_store
            recorded = session_owner_store.owner_of(sid)
            if recorded and recorded != user_id:
                log.warning("[security] session ownership mismatch sid=%s owner=%s requester=%s",
                            sid, recorded, user_id)
                return jsonify({"error": "无权访问此会话", "code": "forbidden"}), 403
            session_owner_store.claim_session(sess, recorded or user_id)
        # Railway owns the authoritative quota ledger.  Desktop-hosted model
        # calls are checked and charged by the cloud LLM gateway instead of
        # consulting the desktop's local SQLite copy.
        if hosted_model and mode == "cloud":
            if (
                hosted_model.get("requires_paid_balance")
                and get_bonus_balance(user_id) <= 0
            ):
                return jsonify({
                    "error": "该模型需要可用额度，请先获取或购买额度。",
                    "code": "paid_quota_required",
                }), 402
            quota = check_quota(user_id)
            if not hosted_model.get("requires_paid_balance") and quota["exceeded"]:
                quota["model"] = {
                    "id": hosted_model["id"],
                    "display_name": hosted_model["display_name"],
                    "public_model_name": hosted_model.get("public_model_name", ""),
                    "tier": hosted_model["tier"],
                }
                return jsonify({
                    "error": "今日赠送额度已用尽。可以改用自己的模型，或在额度重置后继续使用。",
                    "code": "quota_exceeded",
                    "quota": quota,
                }), 403
    try:
        activation, active_skill, active_command = _resolve_activation(
            sess,
            d,
            allow_session_skill=is_internal_feishu,
        )
    except ActivationRequestError as exc:
        return jsonify({"error": str(exc), "code": exc.code}), 400
    # Every user turn advances the three-turn built-in discovery TTL. Explicit
    # commands/Skills use their audited declarations instead of language
    # discovery, so they record an empty discovery turn.
    discovery_message = message if activation.kind == "none" else ""
    added_tools = sess.record_discovered_tools(discovery_message)
    if added_tools:
        log.info("[tools] discovered sid=%s tools=%s", sid, added_tools)
    _command_usage_before = (
        sess.total_input_tokens,
        sess.total_output_tokens,
        sess.total_cached_input_tokens,
    )
    data_context = _resolve_data_context(sess, d.get("data_context"))
    missing_sql_scope = _apply_sql_analysis_context(sess, data_context)
    if missing_sql_scope:
        return jsonify({
            "error": "请先在数据预览中为 SQL 数据库选择一张或多张分析表。",
            "code": "sql_table_selection_required",
            "sources": missing_sql_scope,
        }), 400
    from filehistory import FileHistoryError, for_session as file_history_for_session
    file_history = file_history_for_session(sid)
    file_history_snapshot_id = ""
    if file_history is not None:
        try:
            snapshot = file_history.begin_snapshot(message, sess.capture_rewind_state())
            file_history_snapshot_id = str(snapshot.get("id") or "")
        except FileHistoryError as exc:
            return jsonify({"error": str(exc), "code": "file_history_unavailable"}), 500
    conversation_job_id = sess.job_runner.begin_tracked(
        "conversation_analysis", label=message[:96],
    )
    conversation_job = sess.job_runner.get_status(conversation_job_id) or {}
    fixed_workspace_id = str(conversation_job.get("workspace_id") or "") if local_execution_allowed else ""
    from data.workspace import workspace_manager
    fixed_workspace_runtime = (
        workspace_manager.get_by_workspace(fixed_workspace_id)
        if fixed_workspace_id else None
    )
    try:
        source_snapshot = sess.acquire_data_source_snapshot()
    except Exception as exc:
        sess.job_runner.fail_tracked(
            conversation_job_id, f"Data source snapshot failed: {exc}",
        )
        if file_history is not None and file_history_snapshot_id:
            try:
                file_history.finalize_snapshot(file_history_snapshot_id, "failed")
            except FileHistoryError:
                log.exception("[filehistory] snapshot finalize failed sid=%s", sid)
        return jsonify({"error": f"无法固定当前数据源：{exc}"}), 500
    request_id = str(d.get("request_id") or d.get("requestId") or uuid.uuid4().hex)[:200]
    try:
        execution_context = begin_request_execution(
            sid, request_id=request_id,
            timeout_seconds=1800,
            cancellation_check=lambda: (sess.job_runner.get_status(conversation_job_id) or {}).get("status") in {"canceling", "canceled"},
        )
    except ExecutionStopped:
        source_snapshot.release()
        sess.job_runner.fail_tracked(conversation_job_id, "Another conversation request is still executing.")
        if file_history is not None and file_history_snapshot_id:
            file_history.finalize_snapshot(file_history_snapshot_id, "failed")
        return jsonify({"error": "当前回合仍在退出，请稍后重试。", "code": "execution_in_progress",
                        "requestId": request_id}), 409
    execution_context.job_id = conversation_job_id
    execution_context.add_exit_callback(source_snapshot.release)
    sess.cancel_requested = False
    conversation_outcome = None

    def _settle_conversation(kind: str, payload=None) -> None:
        nonlocal conversation_outcome
        if conversation_outcome is not None:
            return
        conversation_outcome = kind
        # Tracked Job APIs release workspace leases. Invoke them only after the
        # request body and all delegated executors have actually exited.
        def settle() -> None:
            if kind == "canceled" or execution_context.cancellation_requested:
                sess.job_runner.cancel_tracked(conversation_job_id)
            elif execution_context.deadline is not None and execution_context.deadline <= time.monotonic():
                sess.job_runner.fail_tracked(conversation_job_id, "Execution deadline exceeded")
            elif kind == "failed":
                sess.job_runner.fail_tracked(conversation_job_id, str(payload or "Conversation failed."))
            else:
                sess.job_runner.succeed_tracked(conversation_job_id, payload)
        execution_context.add_exit_callback(settle)

    try:
        sess.record_activation(activation, message, conversation_job_id)
        sess.job_runner.append_tracked_event(conversation_job_id, {
            "type": "conversation_activation",
            "job_id": conversation_job_id,
            "activation": activation.to_record(),
        })
    except Exception:
        log.exception("[chat] activation setup failed sid=%s", sid)
        _settle_conversation("failed", "Conversation activation setup failed.")
        finish_request_execution(sid, execution_context)
        if file_history is not None and file_history_snapshot_id:
            try:
                file_history.finalize_snapshot(file_history_snapshot_id, "failed")
            except FileHistoryError:
                log.exception("[filehistory] snapshot finalize failed sid=%s", sid)
        return jsonify({"error": "会话初始化失败。", "code": "execution_setup_failed",
                        "requestId": execution_context.request_id}), 500

    from api.saved_sessions import _visible_msg_count
    _turn_start = time.monotonic()
    log.info("[chat] turn start  sid=%s  activation=%s:%r  history=%d msgs  msg=%.80r",
             sid, activation.kind, activation.name or "(none)",
             _visible_msg_count(sess.history), message)

    def _sse(obj) -> str:
        from agent.events import serialize_event
        return f"data: {json.dumps(serialize_event(obj), ensure_ascii=False)}\n\n"

    def generate_events():
        # Yield immediately so Flask flushes response headers before any blocking
        # setup work (agent build, hook loading, schema snapshot). Without this,
        # the frontend `await fetch()` blocks until the first real event arrives,
        # keeping the typing-dots invisible for the entire setup phase.
        yield _sse({"type": "agent_activity", "message": "", "request_id": execution_context.request_id})
        execution_context.checkpoint()

        runner = sess.job_runner
        command_metric_recorded = False

        def _record_prompt_command_metric(outcome: str, error_code: str = "") -> None:
            nonlocal command_metric_recorded
            if command_metric_recorded or active_command is None:
                return
            command_metric_recorded = True
            sess.record_command_metric(
                command=active_command.name,
                command_type=active_command.type.value,
                outcome=outcome,
                duration_ms=int((time.monotonic() - _turn_start) * 1000),
                error_code=error_code,
                input_tokens=max(0, sess.total_input_tokens - _command_usage_before[0]),
                output_tokens=max(0, sess.total_output_tokens - _command_usage_before[1]),
                cached_input_tokens=max(
                    0,
                    sess.total_cached_input_tokens - _command_usage_before[2],
                ),
            )
        try:
            from agent.hooks.models import HookContext
            from data.hooks_store import load_engine

            hook_engine = load_engine(local_execution_allowed=local_execution_allowed)
            hook_context = HookContext(
                event_name="turn_start",
                session_id=sid,
                turn_id=conversation_job_id,
                workspace_id=fixed_workspace_id,
                workspace_name=(
                    fixed_workspace_runtime.to_dict().get("name", "")
                    if fixed_workspace_runtime is not None else ""
                ),
                workspace_path=(
                    fixed_workspace_runtime.to_dict().get("path", "")
                    if fixed_workspace_runtime is not None else ""
                ),
                message=message,
                model_provider=sess.model_provider or config_manager.get_default_provider() or "",
            )
        except Exception as exc:
            log.warning("[hooks] disabled for turn sid=%s error=%s", sid, exc)
            hook_engine = None
            hook_context = None

        try:
            agent = _build_agent(
                sess, workspace_id=fixed_workspace_id,
                source_snapshot=source_snapshot,
                hook_engine=hook_engine,
                hook_context=hook_context,
                user_id=user_id,
                local_execution_allowed=local_execution_allowed,
            )
            agent._execution_context = execution_context
            execution_context.checkpoint()
        except ExecutionStopped:
            raise
        except Exception as exc:
            log.error("[chat] build_agent failed  sid=%s  error=%s", sid, exc)
            public_message = (
                "模型服务暂时不可用，请稍后重试。"
                if hosted_model else str(exc)
            )
            _settle_conversation("failed", public_message)
            _record_prompt_command_metric("error", "agent_build_failed")
            yield _sse({"type": "error", "message": public_message})
            yield _sse({"type": "done"})
            return

        collected: list[str] = []
        collected_reasoning: list[str] = []
        turn_chart_ids: list[str] = []
        completed_normally = False
        tool_calls_in_turn: list[str] = []
        step_count = 0
        pending_steps: dict[str, list[dict]] = {}
        artifact_signatures: set[str] = set()
        stream_error = ""

        def _append_parent_artifact(artifact: dict) -> None:
            if not isinstance(artifact, dict) or not artifact:
                return
            signature = json.dumps(artifact, ensure_ascii=False, sort_keys=True, default=str)
            if signature in artifact_signatures:
                return
            artifact_signatures.add(signature)
            runner.append_tracked_event(conversation_job_id, {
                "type": "artifact_created", "job_id": conversation_job_id,
                "artifact": artifact,
            })

        def _collect_downloads(content: str) -> None:
            for name, url in re.findall(r"\[([^\]]+)\]\((/api/(?:export|output)/[^)]+)\)", content or ""):
                _append_parent_artifact({
                    "type": "file", "name": name.replace("📥", "").strip(), "url": url,
                })

        def _append_tool_result_summary(event: dict) -> None:
            tool = str(event.get("tool") or "").strip()
            if not tool:
                return
            if event.get("artifacts"):
                return
            result_tools = {
                "query_data", "create_analysis_table", "delete_analysis_tables",
                "run_analysis", "profile_data", "clean_data",
                "export_excel", "export_report", "generate_ppt", "generate_dashboard",
                "export_query_result", "verify_deliverables",
                "workspace_read_file", "workspace_write_file", "workspace_edit_file",
                "workspace_delete_file", "workspace_move_file", "workspace_bash",
                "task_create", "task_update", "team_create",
                "team_delete", "team_list", "team_status", "send_message", "agent_delegate",
                "workflow_create", "workflow_list", "workflow_start", "workflow_status",
            }
            if tool not in result_tools:
                return
            content = str(event.get("content") or "").strip()
            summary = str(event.get("summary") or "").strip()
            error = str(event.get("error") or "").strip()
            label = {
                "query_data": "query_data 查询结果",
                "create_analysis_table": "创建分析表结果",
                "delete_analysis_tables": "删除分析表结果",
                "run_analysis": "分析计算结果",
                "profile_data": "数据概况结果",
                "clean_data": "数据清洗结果",
                "export_excel": "Excel 导出结果",
                "export_query_result": "查询结果导出",
                "verify_deliverables": "交付文件核对",
                "export_report": "报告生成结果",
                "generate_ppt": "PPT 生成结果",
                "generate_dashboard": "看板生成结果",
            }.get(tool, f"{tool} 结果")
            if error:
                label = f"{label}（失败）"
            _append_parent_artifact({
                "type": "tool_result_summary",
                "tool": tool,
                "name": label,
                "summary": summary or content[:500],
                "ok": bool(event.get("ok", True)),
            })

        def _start_step(event: dict) -> None:
            nonlocal step_count
            step_count += 1
            tool = str(event.get("tool") or "unknown")
            step = {
                "step_id": f"step-{step_count}", "tool": tool,
                "display": event.get("display") or tool,
                "started_monotonic": time.monotonic(),
            }
            pending_steps.setdefault(tool, []).append(step)
            runner.append_tracked_event(conversation_job_id, {
                "type": "conversation_step_started", "job_id": conversation_job_id,
                "step_id": step["step_id"], "tool": tool,
                "display": step["display"], "step_number": step_count,
            })
            runner.update_tracked(
                conversation_job_id, min(95, step_count * 4),
                f"已执行 {step_count} 个步骤",
            )

        def _finish_step(tool: str, ok: bool = True, error: str = "", elapsed=None) -> None:
            queue = pending_steps.get(tool) or []
            if not queue:
                return
            step = queue.pop(0)
            duration = elapsed
            if duration is None:
                duration = time.monotonic() - step["started_monotonic"]
            runner.append_tracked_event(conversation_job_id, {
                "type": "conversation_step_finished", "job_id": conversation_job_id,
                "step_id": step["step_id"], "tool": tool,
                "display": step["display"], "step_number": int(step["step_id"].split("-")[-1]),
                "status": "succeeded" if ok else "failed",
                "elapsed_seconds": round(float(duration or 0), 3), "error": error or "",
            })

        # Every data-backed conversation exposes the same readable schema
        # snapshot without forcing the model to call get_schema each turn.
        schema_text = str(source_snapshot.combined_schema or "")
        if schema_text:
            from agent.tools.results import persist_large_tool_result
            _preview, schema_artifact, _budget = persist_large_tool_result(
                sid, "get_schema", schema_text,
                runtime=fixed_workspace_runtime, threshold=1, deduplicate=True,
            )
            if schema_artifact:
                schema_artifact["name"] = "get_schema 数据结构"
                sess.record_tool_audit({"recovery": {}, "artifacts": [schema_artifact]})
                _append_parent_artifact(schema_artifact)

        ppt_title       = d.get("ppt_title", "")
        ppt_slides      = d.get("ppt_slides") or []
        excel_tables    = d.get("excel_tables") or []
        excel_filename  = d.get("excel_filename", "")
        report_title    = d.get("report_title", "")
        report_sections = d.get("report_sections") or []
        dashboard_name    = d.get("dashboard_name", "")
        dashboard_widgets = d.get("dashboard_widgets") or []

        # Per-session temporary instruction — only injected when enabled.
        active_temp_prompt = (
            getattr(sess, "temp_prompt", "")
            if getattr(sess, "temp_prompt_enabled", False) else ""
        )
        if hook_engine and hook_context:
            for notification in hook_engine.run_hooks("user_prompt_submit", hook_context):
                yield _sse(notification.to_event())
            for notification in hook_engine.run_hooks("turn_start", hook_context):
                yield _sse(notification.to_event())
            hook_prompts = hook_engine.drain_prompt_messages()
            if hook_prompts:
                hook_prompt_text = "[Hook Prompt]\n" + "\n\n".join(hook_prompts)
                active_temp_prompt = (
                    f"{active_temp_prompt}\n\n{hook_prompt_text}"
                    if active_temp_prompt else hook_prompt_text
                )
        workspace_status = (
            {"mounted": True, **fixed_workspace_runtime.to_dict()}
            if fixed_workspace_runtime is not None else {"mounted": False}
        )
        recovery_context = sess.build_recovery_context(workspace_status)
        teams_enabled = bool(d.get("teams_enabled"))
        auto_match_skill = d.get("auto_match_skill", True)
        memory_enabled = d.get("memory_enabled", True)
        team_context = _build_team_context(sid, fixed_workspace_id)

        conversation_scope = runner.conversation_scope(conversation_job_id)
        conversation_scope.__enter__()
        ui_lang = "en" if str(d.get("lang") or "zh").lower() == "en" else "zh"
        feishu_followup_skill = ""
        try:
            for event in agent.run(
                message, list(sess.history), activation=activation, lang=ui_lang,
                active_skill=active_skill, active_command=active_command,
                last_reasoning=getattr(sess, "last_reasoning", ""),
                last_prompt_tokens=getattr(sess, "last_prompt_tokens", 0),
                ppt_title=ppt_title, ppt_slides=ppt_slides,
                excel_tables=excel_tables, excel_filename=excel_filename,
                report_title=report_title, report_sections=report_sections,
                dashboard_name=dashboard_name, dashboard_widgets=dashboard_widgets,
                temp_prompt=active_temp_prompt,
                data_context=data_context,
                recovery_context=recovery_context,
                team_context=team_context,
                teams_enabled=teams_enabled,
                auto_match_skill=auto_match_skill,
                memory_enabled=memory_enabled,
                discovered_tools=list(getattr(sess, "discovered_tools", []) or []),
                discovered_mcp_tools=list(
                    getattr(sess, "discovered_mcp_tools", []) or []
                ),
                mcp_catalog_version_seen=str(
                    getattr(sess, "mcp_catalog_version", "") or ""
                ),
                tool_result_artifacts=list(
                    getattr(sess, "recent_artifacts", []) or []
                ),
            ):
                if event.get("model_calls"):
                    try:
                        from data.cost_recording import record_model_calls
                        record_model_calls(event["model_calls"], session_id=sid,
                                           workspace_id=fixed_workspace_id, scope_type="session", scope_id=sid)
                    except Exception:
                        log.exception("[cost-events] failed to record model attempts sid=%s", sid)
                execution_context.checkpoint()
                etype = event.get("type")
                if etype == "tool_start":
                    _start_step(event)
                elif etype == "tool_audit":
                    sess.record_tool_audit(event)
                    _finish_step(
                        str(event.get("tool") or "unknown"), bool(event.get("ok", True)),
                        str(event.get("error") or ""), event.get("elapsed_seconds"),
                    )
                    for artifact in event.get("artifacts") or []:
                        _append_parent_artifact(artifact)
                    _append_tool_result_summary(event)
                    _collect_downloads(str(event.get("content") or ""))
                    # Recovery metadata is server-only; do not expose full SQL
                    # or future internal context fields through browser SSE.
                    event = {key: value for key, value in event.items() if key != "recovery"}
                elif etype == "tool_end":
                    _finish_step(str(event.get("tool") or "unknown"))
                elif etype == "artifact_created" and event.get("artifact"):
                    _append_parent_artifact(event["artifact"])
                elif etype == "skill_activated":
                    if is_internal_feishu:
                        feishu_followup_skill = str(event.get("name") or "").strip()
                elif etype == "error":
                    raw_stream_error = str(
                        event.get("message") or "Conversation failed"
                    )
                    turn_limit = (str(event.get("code") or "") in TURN_LIMIT_ERROR_CODES
                                  or event.get("code") == "delivery_incomplete")
                    if hosted_model and not turn_limit:
                        log.warning(
                            "[hosted-models] upstream stream failed sid=%s provider=%s",
                            sid,
                            hosted_model["id"],
                        )
                        event = {
                            "type": "error",
                            "message": "模型服务暂时不可用，请稍后重试。",
                            "code": "hosted_model_error",
                        }
                    stream_error = str(event.get("message") or raw_stream_error)
                    if turn_limit:
                        # Keep the existing conversation history notice, not an unfinished draft.
                        collected[:] = [stream_error]
                elif etype == "ask_user" and is_internal_feishu:
                    # The Web client renders a selectable card for this event.
                    # Feishu has no such card in this integration, so turn it
                    # into an ordinary replyable message instead of ending the
                    # mobile turn with an empty bot message.
                    sess.auto_loaded_skill = feishu_followup_skill
                    event = {
                        "type": "text",
                        "content": format_feishu_ask_user(event),
                    }
                    etype = "text"
                elif etype == "hook_event":
                    runner.append_tracked_event(conversation_job_id, {
                        "type": "hook_event",
                        "job_id": conversation_job_id,
                        "hook_id": event.get("hook_id", ""),
                        "event": event.get("event", ""),
                        "ok": bool(event.get("ok", True)),
                        "output": str(event.get("output") or "")[:500],
                    })

                # Provider/fallback safety net. BusinessAgent normally separates
                # <think> during streaming, but never let an embedded block leak
                # into the final answer if a compatibility path returns it whole.
                if etype == "text":
                    visible_text, embedded_reasoning = split_reasoning_tags(
                        event.get("content", "")
                    )
                    if embedded_reasoning:
                        collected_reasoning.append(embedded_reasoning)
                        yield _sse({"type": "reasoning", "content": embedded_reasoning})
                    event = {**event, "content": visible_text}

                if etype == "chart_html":
                    cid = uuid.uuid4().hex
                    chart_store.save_chart(cid, event["html"], session_chart_owner(sess))
                    register_artifact(
                        chart_store.path_for(cid),
                        artifact_type="chart", session_id=sid, artifact_id=f"chart:{cid}",
                    )
                    # spec 边车：可复现生成参数与 HTML 同落盘。失败绝不影响出图。
                    spec = event.get("spec")
                    if isinstance(spec, dict):
                        try:
                            spec = {**spec, "session_id": sid}
                            spec.setdefault(
                                "created_at",
                                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            )
                            chart_store.save_spec(cid, spec)
                        except Exception as exc:
                            log.debug("[chat] chart spec sidecar skipped  cid=%s  err=%s", cid, exc)
                    if not hasattr(sess, "chart_ids"):
                        sess.chart_ids = []
                    sess.chart_ids.append(cid)
                    turn_chart_ids.append(cid)
                    chart_title = str(
                        event.get("title")
                        or event.get("chart_type")
                        or f"图表 {len(turn_chart_ids)}"
                    ).strip()
                    chart_type = str(event.get("chart_type") or "").strip()
                    log.info("[chat] chart generated  sid=%s  chart_id=%s", sid, cid)
                    yield _sse({
                        "type": "chart_ref",
                        "chart_id": cid,
                        "title": chart_title,
                        "chart_type": chart_type,
                    })
                    _append_parent_artifact({
                        "type": "chart", "name": chart_title,
                        "chart_type": chart_type,
                        "url": f"/api/chart/{cid}", "chart_id": cid,
                    })
                elif etype == "chart_placeholder":
                    pass
                elif etype == "ppt_scheme":
                    sess.ppt_color_scheme = event.get("scheme", "mckinsey")
                elif etype == "usage":
                    measured_usage = event.get("prompt_tokens") is not None and event.get("completion_tokens") is not None
                    if isinstance(event.get("prompt_breakdown"), dict):
                        measured_usage = measured_usage and event["prompt_breakdown"].get("usage_available", True) is not False
                    sess.record_usage(
                        event.get("prompt_tokens"),
                        event.get("completion_tokens"),
                        breakdown=event.get("prompt_breakdown"),
                        cached_input_tokens=event.get("cached_input_tokens", 0),
                        cache_write_tokens=event.get("cache_write_tokens", 0),
                    )
                    # Only platform-hosted models consume the daily gifted
                    # quota. User-provided API keys remain outside this wallet.
                    effective_provider = (
                        sess.model_provider or config_manager.get_default_provider() or ""
                    )
                    usage_hosted_model = config_manager.get_hosted_model(
                        effective_provider
                    )
                    if mode == "cloud" and usage_hosted_model and measured_usage:
                        from data.auth_store import record_usage_event
                        record_usage_event(
                            user_id,
                            prompt_tokens=event.get("prompt_tokens", 0),
                            completion_tokens=event.get("completion_tokens", 0),
                            cached_input_tokens=event.get("cached_input_tokens", 0),
                            cache_write_tokens=event.get("cache_write_tokens", 0),
                            model=str(event.get("model") or ""),
                            model_id=usage_hosted_model["id"],
                            tier=usage_hosted_model["tier"],
                            quota_source=usage_hosted_model["quota_source"],
                            multiplier=usage_hosted_model["quota_multiplier"],
                            input_multiplier=usage_hosted_model["input_multiplier"],
                            output_multiplier=usage_hosted_model["output_multiplier"],
                            cache_read_multiplier=usage_hosted_model[
                                "cache_read_multiplier"
                            ],
                            cache_write_multiplier=usage_hosted_model[
                                "cache_write_multiplier"
                            ],
                            session_id=sid,
                            model_call_id=str(event.get("model_call_id") or ""),
                        )
                    # Keep the long-lived accounting ledger numeric-only.  A
                    # recorder failure must never interrupt the chat stream;
                    # Session counters above remain the real-time fallback.
                    try:
                        from data.cost_event_store import get_cost_event_store
                        breakdown = event.get("prompt_breakdown")
                        breakdown = breakdown if isinstance(breakdown, dict) else {}
                        if not event.get("model_calls"):
                            get_cost_event_store().record(
                                event_id=str(event.get("usage_event_id") or uuid.uuid4().hex),
                            occurred_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            scope_type="session",
                            scope_id=sid,
                            workspace_id=fixed_workspace_id,
                            session_id=sid,
                            provider=str(breakdown.get("provider") or sess.model_provider or ""),
                            model=str(breakdown.get("model") or sess.model or ""),
                            input_tokens=event.get("prompt_tokens") if measured_usage else None,
                            output_tokens=event.get("completion_tokens") if measured_usage else None,
                            cached_input_tokens=event.get("cached_input_tokens") if measured_usage else None,
                            cache_write_tokens=event.get("cache_write_tokens") if measured_usage else None,
                            latency_ms=event.get("usage_latency_ms"),
                            attribution=breakdown,
                            status=str(event.get("status") or "succeeded"),
                            usage_source=str(breakdown.get("usage_source") or "provider_reported") if measured_usage else "unavailable",
                            measurement_mode=str(breakdown.get("measurement_mode") or "actual_model"),
                            model_call_id=str(event.get("model_call_id") or event.get("usage_event_id") or ""),
                            attempt=max(1, int(event.get("attempt") or 1)),
                            retry_of_event_id=str(event.get("retry_of_event_id") or ""),
                        )
                    except Exception:
                        log.exception("[cost-events] failed to record session usage sid=%s", sid)
                    cfg = config_manager.get_config(effective_provider)
                    enriched = {
                        **event,
                        "max_output_tokens": cfg.max_output_tokens if cfg else None,
                        "session_total_input":  sess.total_input_tokens,
                        "session_total_output": sess.total_output_tokens,
                        "usage_available": measured_usage,
                        "unavailable_usage_calls": getattr(sess, "unavailable_usage_calls", 0),
                    }
                    if usage_hosted_model:
                        # Upstream model IDs are deployment secrets. Usage SSE
                        # contains only the public label and stable catalog ID.
                        enriched["model"] = (
                            usage_hosted_model.get("public_model_name")
                            or usage_hosted_model["display_name"]
                        )
                        enriched["model_id"] = usage_hosted_model["id"]
                    if not enriched.get("context_window"):
                        enriched["context_window"] = cfg.context_window if cfg else None
                    yield _sse(enriched)
                elif etype == "history_compacted":
                    compacted_history = event.get("history")
                    if isinstance(compacted_history, list):
                        sess.history = compacted_history
                    # Internal state mutation; the browser only needs the
                    # surrounding compaction activity events.
                else:
                    yield _sse(event)

                if etype == "text":
                    collected.append(event.get("content", ""))
                elif etype in {"reasoning", "reasoning_delta"}:
                    collected_reasoning.append(event.get("content", ""))
                elif etype == "tool_history":
                    msgs = event.get("messages", [])
                    sess.add_tool_messages(msgs)
                    names = [m.get("tool_calls", [{}])[0].get("function", {}).get("name", "")
                             for m in msgs if m.get("role") == "assistant" and m.get("tool_calls")]
                    tool_calls_in_turn.extend(n for n in names if n)
                elif etype == "tool_start":
                    pass  # already logged by agent.py

            for tool, queue in list(pending_steps.items()):
                while queue:
                    _finish_step(tool, ok=not bool(stream_error), error=stream_error)
            execution_context.checkpoint()
            completed_normally = True
            final_answer = "".join(collected).strip()
            if not final_answer:
                # Never post a title-only response to Feishu (or retain an
                # empty assistant turn) when a provider/tool produced no text.
                # Details remain in server logs; the user gets an actionable,
                # non-sensitive recovery message.
                final_answer = (
                    "本次处理未生成可发送的正文。请直接重试一次；"
                    "若仍未收到结果，请在网页对话查看任务状态后再继续。"
                )
                log.warning(
                    "[chat] empty final answer sid=%s internal_feishu=%s stream_error=%s",
                    sid, is_internal_feishu, bool(stream_error),
                )
            sess.add_user(message)
            sess.add_assistant(
                final_answer,
                reasoning="".join(collected_reasoning),
                chart_ids=turn_chart_ids,
            )
            if desktop_autosave:
                # The relay keeps running after a WebView disconnect. Commit
                # only a complete turn, before optional delivery and hooks.
                from api.saved_sessions import save_autosave
                try:
                    saved = save_autosave(sess)
                except Exception:
                    log.exception("[session] desktop autosave failed sid=%s", sid)
                    saved = {"ok": False}
                yield _sse({"type": "autosave", **saved})
            if is_internal_feishu:
                # Web-originated turns already arrive in the browser through
                # this request's SSE.  Only mobile/desktop Feishu turns need
                # the incremental session bridge below.
                sess.record_feishu_inbound_event("user", message)
                sess.record_feishu_inbound_event("assistant", final_answer)
            if _feishu_delivery_enabled(sess):
                yield _sse({"type": "feishu_sync", "status": "sending"})
                try:
                    from data.feishu_bot_service import send_conversation_turn, send_markdown

                    if is_internal_feishu:
                        send_markdown(
                            "**🤖 智析 Agent**\n" + final_answer,
                            receive_id=sess.feishu_chat_id,
                            receive_id_type="chat_id",
                        )
                    else:
                        send_conversation_turn(
                            chat_id=sess.feishu_chat_id,
                            user_message=message,
                            assistant_message=final_answer,
                        )
                    yield _sse({"type": "feishu_sync", "status": "sent"})
                except Exception as exc:
                    # A collaboration-side delivery failure must never turn a
                    # completed Web analysis into a failed conversation.
                    log.warning("[feishu] conversation sync failed sid=%s: %s", sid, exc)
                    yield _sse({"type": "feishu_sync", "status": "failed"})
            if hook_engine and hook_context:
                end_context = hook_context.child(
                    event_name="turn_end",
                    final_answer=final_answer,
                    elapsed_seconds=time.monotonic() - _turn_start,
                )
                for notification in hook_engine.run_hooks("turn_end", end_context):
                    yield _sse(notification.to_event())
            _collect_downloads(final_answer)
            execution_context.checkpoint()
            if stream_error:
                _settle_conversation("failed", stream_error)
            else:
                _settle_conversation("succeeded", {
                    "answer": final_answer,
                    "step_count": step_count,
                    "chart_ids": turn_chart_ids,
                    "activation": activation.to_record(),
                })
                if not execution_context.cancellation_requested:
                    try:
                        if memory_enabled and _schedule_memory_extraction is not None:
                            _schedule_memory_extraction(
                                provider=sess.model_provider
                                or config_manager.get_default_provider()
                                or "",
                                session_id=sid,
                                user_id=user_id,
                                workspace_id=fixed_workspace_id,
                                user_message=message,
                                assistant_message=final_answer,
                                runner=runner,
                            )
                        # Governance piggybacks on turn end: the 24h lock-file
                        # gate makes this a cheap stat() on most turns.
                        if memory_enabled and _maybe_schedule_memory_consolidation is not None:
                            _maybe_schedule_memory_consolidation(
                                provider=sess.model_provider
                                or config_manager.get_default_provider()
                                or "",
                            session_id=sid,
                            user_id=user_id,
                            workspace_id=fixed_workspace_id,
                        )
                    except Exception as exc:
                        log.warning(
                            "[memory] extraction scheduling failed sid=%s: %s",
                            sid, exc,
                        )

            elapsed = time.monotonic() - _turn_start
            reply_preview = "".join(collected)[:120].replace("\n", " ")
            log.info(
                "[chat] turn done  sid=%s  elapsed=%.2fs  tools=%s  charts=%d  "
                "total_in=%d  total_out=%d  reply=%.120r",
                sid, elapsed, tool_calls_in_turn or "none",
                len(turn_chart_ids), sess.total_input_tokens, sess.total_output_tokens,
                reply_preview,
            )

        except ExecutionCancelled:
            _settle_conversation("canceled")
            yield _sse({"type": "stopped", "request_id": execution_context.request_id})
        except ExecutionDeadlineExceeded as exc:
            _settle_conversation("failed", str(exc))
            yield _sse({"type": "error", "code": "execution_timeout", "message": "本轮执行已超时。"})
        except Exception as exc:
            log.exception("[chat] unhandled agent error  sid=%s", sid)
            public_message = (
                "模型服务暂时不可用，请稍后重试。"
                if hosted_model else f"内部错误：{exc}"
            )
            _settle_conversation("failed", public_message)
            if hook_engine and hook_context:
                hook_error = (
                    "模型服务暂时不可用，请稍后重试。"
                    if hosted_model else str(exc)
                )
                error_context = hook_context.child(event_name="error", error=hook_error)
                for notification in hook_engine.run_hooks("error", error_context):
                    yield _sse(notification.to_event())
            yield _sse({"type": "error", "message": public_message})

        finally:
            conversation_scope.__exit__(None, None, None)
            if execution_context.cancellation_requested:
                _settle_conversation("canceled")
            elif not completed_normally:
                _settle_conversation("failed", "Conversation stream ended before completion.")

            def record_metric_after_exit() -> None:
                current = runner.get_status(conversation_job_id) or {}
                status = str(current.get("status") or "")
                _record_prompt_command_metric(
                    "success" if status == "succeeded" else "error",
                    "" if status == "succeeded" else (status or "stream_incomplete"),
                )
            execution_context.add_exit_callback(record_metric_after_exit)
            yield _sse({"type": "done"})

    stream_started = Event()

    def generate():
        # Cover setup failures and early stream exits as well as the main loop.
        stream_started.set()
        try:
            yield from generate_events()
        except ExecutionCancelled:
            _settle_conversation("canceled")
            yield _sse({"type": "stopped", "request_id": execution_context.request_id})
            yield _sse({"type": "done"})
        except ExecutionDeadlineExceeded as exc:
            _settle_conversation("failed", str(exc))
            yield _sse({"type": "error", "code": "execution_timeout", "message": "本轮执行已超时。"})
            yield _sse({"type": "done"})
        except Exception:
            log.exception("[chat] stream setup failed sid=%s", sid)
            _settle_conversation("failed", "Conversation setup failed.")
            yield _sse({"type": "error", "message": "会话执行失败，请稍后重试。"})
            yield _sse({"type": "done"})
        finally:
            if conversation_outcome is None:
                _settle_conversation("canceled" if execution_context.cancellation_requested else "failed")
            if file_history is not None and file_history_snapshot_id:
                def finalize_history() -> None:
                    current = sess.job_runner.get_status(conversation_job_id) or {}
                    try:
                        file_history.finalize_snapshot(file_history_snapshot_id, str(current.get("status") or "interrupted"))
                    except FileHistoryError:
                        log.exception("[filehistory] snapshot finalize failed sid=%s", sid)
                execution_context.add_exit_callback(finalize_history)
            finish_request_execution(sid, execution_context)

    response = Response(
        _background_sse_relay(generate()),
        mimetype="text/event-stream",
        headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache",
                 "X-Request-ID": execution_context.request_id},
    )

    def close_unstarted_stream() -> None:
        if not stream_started.is_set():
            execution_context.cancel("Response closed before execution started")
            _settle_conversation("canceled")
            if file_history is not None and file_history_snapshot_id:
                try:
                    file_history.finalize_snapshot(file_history_snapshot_id, "canceled")
                except FileHistoryError:
                    log.exception("[filehistory] snapshot finalize failed sid=%s", sid)
            finish_request_execution(sid, execution_context)
    response.call_on_close(close_unstarted_stream)
    return response
