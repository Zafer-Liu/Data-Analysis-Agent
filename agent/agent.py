#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Business Analyst Agent — main entry point.

The heavy lifting is split across:
  prompts.py             — base system prompt and path setup
  tools/schemas.py       — AGENT_TOOLS (JSON schemas sent to the LLM)
  tools/business/data.py — DataToolsMixin  (schema / query / analysis / chart / clean)
  tools/business/export.py — ExportToolsMixin (Excel / Word / PPT)
"""
import json
import logging
import time
import ast
import copy
import os
import urllib.parse
from infrastructure.paths import content_data_path
import re
import uuid
from contextvars import ContextVar, copy_context
from functools import wraps
from typing import Iterator, List, Dict, Any, Optional, Tuple

from .prompts      import (
    PromptContext,
    SQL_REVIEW_RULES,
    build_temp_prompt_section,
    get_system_prompt,
   message_needs_chart_rules,
    message_needs_browser_rules,
    message_needs_ingest_rules,
   message_needs_diagram_rules,
    message_needs_hooks_rules,
    message_needs_knowledge,
    message_needs_workspace_rules,
    schema_has_unnamed_columns,
)
from .candidate_contract import (
    BOOLEAN_PLANNER_RULE, CANDIDATE_CHECK_PLANNER_RULES, CANDIDATE_CHECK_QUERY_NOTES,
    CANDIDATE_REVIEW_CHECKS, ELAPSED_CONTRACT_MODE, ELAPSED_PLANNER_PROMPT,
    ENTITY_AVERAGE_MODE, ENTITY_AVERAGE_PLANNER_RULE, FIXED_QUERY_CONTRACT_MODES,
    MAX_CONTRACT_REQUEST_CHARS, PARTITION_RANK_PLANNER_RULE, PLANNER_PROMPT, POPULATION_COVERAGE_CHECK,
    PRESENTATION_CONTRACT_MODE, PROJECTION_AUTHORITY_CHECK, REPAIR_PREFIX, TIME_PREDICATES_CHECK, VALUE_CONTRACT_MODES,
    candidate_execution_key, candidate_repair_prompt, parse_candidate_contract,
)
from .projection_contract_review import projection_request_evidence, qualify_projection_review, query_review_for_model
from .projection_roles import PROJECTION_ROLES_MODE, ProjectionRoleReview, requested_role, role_feedback
from .query_diagnostics import with_query_grain_argument, with_query_output_argument
from .activation   import ActivationContext, INTERNAL_ACTIONS
from .commands     import (
    CommandDef, CommandDispatcher, CommandLoader, CommandRegistry,
)
from dataclasses import replace
from .skills       import SkillDef, SkillExecutor, SkillLoader
from .tools.schemas import AGENT_TOOLS, get_tools_with_mcp
from .tools.business import DataToolsMixin, ExportToolsMixin
from .tools.exposure import (
    discover_tool_names_for_query, filter_tools_for_turn, limit_tools_for_turn,
)
from .tools.invocation import (
    ToolInvocationPolicy, ToolAuthorizationError, authorize_tool_invocation,
)
from .execution import ExecutionContext, ExecutionDeadlineExceeded, ExecutionStopped
from .teams.review import (
    QUALITY_REVIEW_INSTRUCTION, QualityReviewError, parse_quality_review,
    quality_review_blocks, collect_evidence_references,
)
from .tools.results import (
    make_tool_result, persist_large_tool_result, read_tool_result_artifact,
    read_evidence_claim, _load_evidence_claim, classify_tool_error,
    extract_tool_result_references, load_tool_result_artifact,
)
from .query_delivery import DELIVERY_TOOLS, QueryDelivery, requested_outputs
from .tools.parallel import should_parallelize_batch
from .tools.registry import BUILTIN_TOOL_REGISTRY, ToolSpec
from .tools.mcp_tables import MCPIntake
from .number_audit import (
    NUMBER_EVIDENCE_TOOLS,
    audit_report_numbers,
    collect_number_evidence,
    number_evidence_gaps,
)
from .tools.workspace import (
    WorkspaceBashService,
    WorkspaceTaskStore,
    WorkspaceTeamStore,
    WorkspaceToolService,
    structured_output,
)
from .tools.workspace.files import workspace_local_execution_allowed
from infrastructure.paths import is_cloud_managed_runtime
from .acquisition import AcquisitionRoute
from .web_intent import WEB_TOOLS, denied_web_tools, web_intent
from .tools.web import browse_webpage
from .tools.web_tables import WebTableIntake
from .tools.browser import (
    browser_search, browser_navigate, browser_click, browser_fill,
    browser_extract, browser_extract_tables, browser_screenshot,
    browser_close,
    browser_check_verification,
    browser_recheck,
)
from .tools.hooks_config import configure_hooks_from_agent
from .mcp_manager  import get_mcp_manager
from data.workspace import workspace_manager
from .compaction   import (
    adaptive_safety_margin,
    compaction_circuit_open, compaction_threshold,
    estimate_payload_tokens_with_anchor, record_compaction_result,
    record_payload_usage,
    should_compact_history, compact_history,
    should_trim_history, trim_oversized_tool_results,
)
from .retry        import (
    call_with_retry as _call_with_retry,
    is_bad_request as _is_bad_request,
    is_context_length_error as _is_context_length_error,
    is_retryable as _is_retryable,
    relax_tool_choice as _relax_tool_choice,
)
from .validate     import (
    normalize_ask_user_args as _normalize_ask_user_args,
    normalize_report_outline_args as _normalize_report_outline_args,
    validate_ask_user_args as _validate_ask_user_args,
    validate_tool_args as _validate_tool_args,
    validate_sql_structured as _validate_sql_structured,
    SQL_TOOLS as _SQL_TOOLS,
)
from .reasoning    import ThinkTagStreamParser, split_reasoning_tags
from .hooks.models import HookContext
from .token_metrics import build_prompt_breakdown, finalize_prompt_breakdown
from .instructions import load_instruction_section
from .model_call_audit import audit_model_call
from .memory import read_memory, render_memory_section
from .mcp_discovery import (
    build_mcp_catalog,
    mcp_catalog_version,
    search_mcp_catalog,
)
from .skill_discovery import (
    build_skill_catalog,
    search_skill_catalog,
)
from LLM.llm_config_manager import (
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_MAX_OUTPUT_TOKENS,
)
from LLM.prompt_cache import (
    PromptCachePolicy,
    apply_prompt_cache_policy,
    stable_prompt_cache_key,
)
from .workflow_stage import (
    completed_tool_names,
    filter_tools_for_stage,
    infer_workflow_stage,
)
from .stage_compaction import compact_completed_stage_results

log = logging.getLogger(__name__)

_CURRENT_EXECUTION = ContextVar("baa_current_execution", default=None)
_CURRENT_INVOCATION_POLICY = ContextVar("baa_current_invocation_policy", default=None)
_CURRENT_TURN_STATE = ContextVar("baa_current_turn_state", default=None)
_WORKSPACE_TOOLS = DELIVERY_TOOLS | frozenset(
    name for name in BUILTIN_TOOL_REGISTRY.names() if name.startswith("workspace_")
)


def _artifact_identity(item):
    return str(item.get("claim_id") or item.get("artifact_id") or "")


def _quality_review_decision(content, evidence=None):
    """Fail closed on malformed, contradictory, or ungrounded review JSON."""
    try:
        review = parse_quality_review(content, require_missing_evidence=True)
        if evidence is not None and review["decision"] == "pass":
            references = collect_evidence_references(evidence)
            granted = set(references["claim_ids"])
            granted.update(_artifact_identity(ref) for ref in references["artifact_refs"])
            granted.update(str(ref.get("uri") or "") for ref in references["artifact_refs"])
            cited = review["evidence"]
            if granted and (not cited or any(
                not any(reference and reference in citation for reference in granted)
                for citation in cited
            )):
                raise QualityReviewError("pass must cite the supplied evidence references")
        return review, "" if not quality_review_blocks(review, require_missing_evidence=True) else (
            "quality review " + review["decision"] + ": "
            + "; ".join(review["issues"] + review["missing_evidence"])
        )
    except QualityReviewError as exc:
        review = {"decision": "escalate", "issues": [], "evidence": [],
                  "missing_evidence": [str(exc)]}
        return review, str(exc)


def _execution_bound_turn(method):
    """Scope a streamed turn without changing its public call signature."""
    @wraps(method)
    def iterate(self, *args, **kwargs):
        context = getattr(self, "_execution_context", None)
        owns_context = context is None
        if context is None:
            context = ExecutionContext(request_id=uuid.uuid4().hex)
        execution_token = _CURRENT_EXECUTION.set((id(self), context))
        policy_token = _CURRENT_INVOCATION_POLICY.set((id(self), None))
        state_token = _CURRENT_TURN_STATE.set((id(self), {
            "grants": [], "number_evidence": [], "data_tools": set(),
            "parent_claim_ids": [],
        }))
        previous_semantics = self._semantic_context
        self._semantic_context = None
        events = None
        try:
            context.checkpoint()
            events = method(self, *args, **kwargs)
            for event in events:
                context.checkpoint()
                yield event
        except ExecutionDeadlineExceeded:
            yield {
                "type": "error", "code": "execution_timeout",
                "message": self._tt("本轮执行已超时。", "This turn exceeded its time limit."),
            }
            yield {"type": "done"}
        except ExecutionStopped as exc:
            yield {
                "type": "agent_activity", "status": "canceled",
                "message": self._tt("任务已停止。", "Task stopped."),
                "reason": str(exc),
            }
            yield {"type": "done", "canceled": True}
        finally:
            try:
                if events is not None:
                    events.close()
            finally:
                self._semantic_context = previous_semantics
                _CURRENT_TURN_STATE.reset(state_token)
                _CURRENT_INVOCATION_POLICY.reset(policy_token)
                _CURRENT_EXECUTION.reset(execution_token)
                if owns_context:
                    context.acknowledge_exit()
    return iterate


_PROPOSE_CMDS = (
    "ppt", "ppt_revise", "export", "excel_revise",
    "report", "report_revise",
)


def _as_bool_arg(value: Any) -> bool:
    """Coerce tool-call booleans without treating the string 'False' as true."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def _parse_delegated_tool_args(raw_args: Any) -> Dict[str, Any]:
    """Parse delegated tool-call arguments into a safe JSON-serializable dict."""
    if isinstance(raw_args, dict):
        parsed = raw_args
    else:
        text = str(raw_args or "{}").strip() or "{}"
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(text)
            except (ValueError, SyntaxError):
                parsed = {}
    return parsed if isinstance(parsed, dict) else {}


def _strip_delegated_tool_footer(content: str) -> str:
    text = str(content or "").strip()
    for marker in ("\n\n---\n工具使用：", "\n---\n工具使用："):
        if marker in text:
            return text.split(marker, 1)[0].strip()
    if text.startswith("---\n工具使用：") or text.startswith("工具使用："):
        return ""
    return text


def _delegated_result_invalid_reason(
    content: str,
    tool_events: list[dict] | None = None,
) -> str:
    body = _strip_delegated_tool_footer(content)
    if not body:
        return "delegated member produced no final Markdown result"
    if "成员工具调用已达到上限，未能生成完整最终总结" in body:
        return "delegated member exhausted tool rounds without a final result"
    if len(body) < 40 and tool_events:
        return "delegated member final result is too short to verify"
    lines=[line.strip() for line in body.splitlines() if line.strip()]
    last_line=lines[-1] if lines else ""
    if body.count("```") % 2:
        return "delegated member result has an unclosed code block"
    if last_line.startswith("|") and last_line.count("|") < 3:
        return "delegated member result appears truncated inside a Markdown table"
    return ""


def _quality_review_blocking_reason(content: str) -> str:
    return _quality_review_decision(content)[1]


def _normalize_chart_call_args(
    args: Dict[str, Any],
) -> Dict[str, Any]:
    """Make chart execution and UI metadata use the same non-empty values."""
    normalized = dict(args or {})
    chart_type = str(normalized.get("chart_type") or "Bar_Chart").strip()
    if not chart_type:
        chart_type = "Bar_Chart"
    title = str(normalized.get("title") or "").strip()
    if not title:
        title = f"数据可视化 · {chart_type.replace('_', ' ')}"
    normalized["chart_type"] = chart_type
    normalized["title"] = title[:120]
    return normalized


_REQUIRED_SUCCESSFUL_SKILL_TOOLS = {
    "ab-test-analysis": frozenset({"run_analysis"}),
    "regression": frozenset({"run_analysis"}),
}
# Skills active at turn start that never get a query-file delivery contract:
# non-bundled ("") Skills, output commands, workflows and web acquisition.
_NO_DELIVERY_SKILLS = frozenset({"", "export", "report", "ppt", "dashboard", "workflow", "web-table"})


def _missing_required_skill_tools(
    skill_name: str,
    successful_tools: set[str] | frozenset[str],
) -> tuple[str, ...]:
    """Return required Skill tools that have not completed successfully."""
    required = _REQUIRED_SUCCESSFUL_SKILL_TOOLS.get(
        str(skill_name or ""), frozenset(),
    )
    return tuple(sorted(required - set(successful_tools or ())))


def _missing_skill_response_contract(
    skill_name: str,
    content: str,
) -> tuple[str, ...]:
    """Validate deterministic final-answer obligations for selected Skills."""
    if str(skill_name or "") != "regression":
        return ()
    text = str(content or "").lower()
    requirements = {
        "相关方向（明确写出负相关/负线性）": (
            "负相关", "负线性", "negative correlation",
            "negative relationship",
        ),
        "显著性（说明显著或不显著，并给出 p 值口径）": (
            "显著", "p值", "p 值", "p-value", "p value",
        ),
        "非因果边界（明确相关不等于因果）": (
            "因果", "causal", "causality",
        ),
    }
    return tuple(
        label for label, tokens in requirements.items()
        if not any(token in text for token in tokens)
    )


def _skill_requires_text_only(
    skill_name: str,
    successful_tools: set[str] | frozenset[str],
) -> bool:
    """Stop ReAct tool use once a terminal analysis Skill has its result."""
    return (
        str(skill_name or "") == "regression"
        and not _missing_required_skill_tools(skill_name, successful_tools)
    )


def _remember_turn_tool_result_artifacts(
    allowed: list[dict],
    artifacts: list[dict] | tuple[dict, ...],
    *,
    session_id: str,
    limit: int = 20,
) -> None:
    """Authorize newly-created tool-result Artifacts for this turn only."""
    by_id = {
        _artifact_identity(item): dict(item)
        for item in allowed
        if isinstance(item, dict) and _artifact_identity(item)
    }
    for item in artifacts or ():
        if not isinstance(item, dict):
            continue
        artifact_id = _artifact_identity(item)
        valid_kind = (
            item.get("type") == "tool_result" and artifact_id.startswith("tr_")
            or item.get("type") == "evidence_claim" and artifact_id.startswith("ec_")
        )
        if not valid_kind or str(item.get("session_id") or "") != str(session_id or ""):
            continue
        by_id[artifact_id] = dict(item)
    # The historical 20-result recovery window remains intact. Claims have a
    # separate window so adding lineage never evicts those recovery grants.
    records = list(by_id.values())
    allowed[:] = [item for item in records if item.get("type") == "tool_result"][-max(1, int(limit)):]
    allowed.extend(item for item in records if item.get("type") == "evidence_claim")


def _scope_tool_result_reader(
    tools: list[dict],
    allowed_artifacts: list[dict],
) -> list[dict]:
    """Hide the Artifact reader until IDs exist, then enum-scope its input."""
    artifact_ids = list(dict.fromkeys(
        _artifact_identity(item)
        for item in allowed_artifacts
        if isinstance(item, dict)
        and _artifact_identity(item).startswith(("tr_", "ec_"))
    ))
    scoped: list[dict] = []
    for schema in tools:
        name = str(((schema.get("function") or {}).get("name") or ""))
        if name != "read_tool_result":
            scoped.append(schema)
            continue
        if not artifact_ids:
            continue
        clone = copy.deepcopy(schema)
        properties = (
            clone.setdefault("function", {})
            .setdefault("parameters", {})
            .setdefault("properties", {})
        )
        properties.setdefault("artifact_id", {})["enum"] = artifact_ids
        scoped.append(clone)
    return scoped


def _decode_tool_call_args(
    tool_name: str,
    raw_arguments: str,
) -> tuple[Dict[str, Any], str]:
    """Decode tool JSON without silently converting malformed calls to `{}`."""
    raw = raw_arguments or "{}"
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        return {}, (
            f"[ARG ERROR] '{tool_name}' arguments are invalid JSON: "
            f"{exc.msg if isinstance(exc, json.JSONDecodeError) else exc}"
        )
    if not isinstance(value, dict):
        return {}, f"[ARG ERROR] '{tool_name}' arguments must be a JSON object."
    return value, ""


# Tools whose tool-call the model sometimes emits as pseudo-XML text tags
# (e.g. MiniMax-M3 writing <display_diagram><parameter name="xml">...</parameter>).
# When finish_reason=='stop' but such tags appear in the text, parse them back
# into native tool calls so the dispatcher actually executes them.
_TEXT_FALLBACK_TOOL_NAMES = {"display_diagram", "edit_diagram", "append_diagram"}

_PARAM_TAG_RE = re.compile(
    r'<parameter\s+name\s*=\s*"([^"]+)"\s*>([\s\S]*?)</parameter>',
    re.IGNORECASE,
)
_TOOL_BLOCK_RE = re.compile(
    r'<(?P<name>[a-zA-Z_][a-zA-Z0-9_]*)\b[^>]*>(?P<body>[\s\S]*?)</(?P=name)>',
    re.IGNORECASE,
)


def _parse_text_fallback_tool_calls(content: str) -> list[tuple[str, Dict[str, Any]]]:
    """Extract pseudo-XML tool calls a model wrote into its text response.

    Returns a list of (tool_name, args). Only matches names in
    _TEXT_FALLBACK_TOOL_NAMES so stray XML in normal prose isn't misread.
    """
    calls: list[tuple[str, Dict[str, Any]]] = []
    if not content or "<" not in content:
        return calls
    for match in _TOOL_BLOCK_RE.finditer(content):
        name = match.group("name")
        if name not in _TEXT_FALLBACK_TOOL_NAMES:
            continue
        body = match.group("body")
        args: Dict[str, Any] = {}
        for pm in _PARAM_TAG_RE.finditer(body):
            args[pm.group(1)] = pm.group(2)
        if not args and body.lstrip().startswith("{"):
            try:
                parsed = json.loads(body)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                args = parsed
        if not args:
            continue
        calls.append((name, args))
    return calls


def _sanitize_rejected_tool_call_history(
    assistant_entry: Dict[str, Any],
    tool_call_id: str,
) -> bool:
    """Keep rejected tool-call history provider-valid for the correction turn.

    The malformed call is never executed. Its paired tool result contains the
    explicit ARG ERROR; only the protocol field is normalized so compatible
    providers do not reject the next request before the model can self-correct.
    """
    for call in assistant_entry.get("tool_calls") or []:
        if str(call.get("id") or "") != str(tool_call_id or ""):
            continue
        function = call.get("function")
        if not isinstance(function, dict):
            return False
        function["arguments"] = "{}"
        return True
    return False


_SENSITIVE_TOOL_ARG_KEYS = frozenset({
    "api_key",
    "authorization",
    "client_secret",
    "password",
    "refresh_token",
    "access_token",
    "secret",
})


def _tool_detail_value(value: Any, *, key: str = "") -> Any:
    normalized_key = str(key or "").strip().lower().replace("-", "_")
    if (
        normalized_key in _SENSITIVE_TOOL_ARG_KEYS
        or normalized_key.endswith("_api_key")
        or normalized_key.endswith("_password")
        or normalized_key.endswith("_secret")
    ):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(item_key): _tool_detail_value(item_value, key=str(item_key))
            for item_key, item_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_tool_detail_value(item) for item in value]
    if isinstance(value, str) and len(value) > 12_000:
        return value[:12_000] + "\n…[内容过长，已截断]"
    return value


_SQL_PURPOSE_OPS = {
    "查询": "query",
    "建表/写入": "create/write",
    "写入": "insert",
    "更新": "update",
    "删除": "delete",
    "聚合统计": "aggregate",
    "关联查询": "join",
    "筛选查询": "filter",
}


def _infer_sql_purpose(sql: str, fallback_label: str = "查询", lang: str = "zh") -> str:
    """Derive a short purpose label from a SQL string when the LLM did not fill `purpose`.

    Reuses the table-name extraction regex from data.py:_data_refs_for_sql so the
    fallback stays consistent with the data-source refs shown elsewhere.
    """
    sql_text = str(sql or "").strip()
    if not sql_text:
        return fallback_label
    tables: list[str] = []
    import re as _re
    for pattern in (
        r'(?i)\bfrom\s+"([^"]+)"',
        r'(?i)\bjoin\s+"([^"]+)"',
        r'(?i)\bfrom\s+([A-Za-z_][\w$]*)',
        r'(?i)\bjoin\s+([A-Za-z_][\w$]*)',
    ):
        tables.extend(_re.findall(pattern, sql_text))
    seen: set[str] = set()
    clean: list[str] = []
    for t in tables:
        if t.lower() in {"select", "where", "group", "order"}:
            continue
        if t not in seen:
            seen.add(t)
            clean.append(t)
    # Detect operation flavour (A6: distinguish writes from reads)
    lower = sql_text.lower()
    op = "查询"
    stripped = lower.lstrip(" (")
    if stripped.startswith("create") or stripped.startswith("merge"):
        op = "建表/写入"
    elif stripped.startswith("insert"):
        op = "写入"
    elif stripped.startswith("update"):
        op = "更新"
    elif stripped.startswith("delete") or stripped.startswith("drop") or stripped.startswith("truncate"):
        op = "删除"
    elif "group by" in lower:
        op = "聚合统计"
    elif "join" in lower:
        op = "关联查询"
    elif "where" in lower:
        op = "筛选查询"
    if lang == "en":
        op = _SQL_PURPOSE_OPS.get(op, op)
    if clean:
        return f"{op} {', '.join(clean[:3])}"
    return op


def _sql_validation_event(name: str, args: Dict[str, Any], allowed_roots, workspace_auth, dialect="duckdb") -> dict | None:
    """Build a validation badge payload for SQL_TOOLS, or None for non-SQL tools.

    Runs the structured SQL validator (without blocking) so tool_start can show
    passed/failed/degraded before dispatch. The blocking decision is still made
    by ``_validate_tool_args`` upstream.
    """
    if name not in _SQL_TOOLS:
        return None
    sql = str(args.get("sql") or "").strip()
    if not sql:
        return None
    roots = list(workspace_auth.allowed_roots) if workspace_auth is not None else allowed_roots
    result = _validate_sql_structured(
        sql, allowed_roots=roots, dialect=dialect, strict=True,
        allow_metadata=(name == "query_data"),
    )
    return {
        "status": result.status,
        "message": result.message,
        "used_heuristic": result.used_heuristic,
        "code": result.code,
    }


def _format_tool_detail(
    tool_name: str,
    args: Dict[str, Any],
    summary: str,
) -> str:
    """Build an expanded tool view that is richer than its collapsed label."""
    safe_args = _tool_detail_value(dict(args or {}))
    if not safe_args:
        return str(summary or tool_name)
    try:
        serialized = json.dumps(
            safe_args,
            ensure_ascii=False,
            indent=2,
            default=str,
        )
    except (TypeError, ValueError):
        serialized = str(safe_args)
    detail = (
        f"{summary}\n\n"
        f"工具：{tool_name}\n"
        f"完整参数：\n{serialized}"
    )
    if len(detail) > 30_000:
        detail = detail[:30_000] + "\n…[详情过长，已截断]"
    return detail


class BusinessAgent(DataToolsMixin, ExportToolsMixin):
    MAX_ITERATIONS = 120
    MAX_RUN_SECONDS = 1800
    # Optional extension point for benchmark/app-specific final-answer gates.
    FINAL_ANSWER_GATE_RETRIES = 0
    # Workflow nodes may opt into 200 calls. Keep the executor ceiling aligned
    # with the graph contract: 50 rounds × 4 calls per round.
    DELEGATED_MAX_TOOL_ROUNDS = 50
    # Team collaboration is intentionally bounded below the Workflow-node
    # ceiling so one member cannot monopolize a turn, while still allowing
    # substantive investigation and review.
    TEAM_MEMBER_MAX_TOOL_CALLS = 100
    DELEGATED_TIMEOUT_SECONDS = 600

    # Approximate chars-per-token ratio for fast estimation (conservative)
    _CHARS_PER_TOKEN = 3.5
    # Reserve headroom for the response + tools list (default for large windows)
    _CONTEXT_RESERVE = DEFAULT_MAX_OUTPUT_TOKENS

    def _context_reserve(self) -> int:
        """Headroom reserved for the response + tools list.

        The default reserves the market-standard maximum output budget. For a
        model configured with a smaller output cap, reserve only that cap.
        Invalid small-window combinations are bounded to 45% of the window.
        """
        window = self._get_context_window()
        requested = max(
            1_000,
            int(getattr(self, "_max_output_tokens", self._CONTEXT_RESERVE)),
        )
        return min(requested, max(1_000, int(window * 0.45)))

    def _final_answer_quality_prompt(self, content: str) -> str:
        """Only an opt-in, unambiguous SQL answer can receive a final hint."""
        if not self._reviews_submitted_sql():
            return ""
        # A narrative can include example queries. Never infer its answer from
        # the last query or pick one of several code blocks.
        sql = content.strip()
        fence = re.fullmatch(r"```(?:sql|sqlite|duckdb)\s+(.+?)\s*```", sql, re.I | re.S)
        if fence:
            sql = fence[1]
        return self._submitted_sql_feedback(sql) if re.match(r"(?:SELECT|WITH)\b", sql, re.I) else ""

    def _reviews_submitted_sql(self) -> bool:
        return (getattr(self, "_sql_review_mode", "") == PROJECTION_ROLES_MODE
                or getattr(self, "_review_final_grain", False)
                or getattr(self, "_review_latest_record", False)
                or getattr(self, "_result_checks_active", False))

    @property
    def _result_checks_active(self) -> bool:
        return getattr(self, "_review_numeric_output", False) or getattr(self, "_review_population_scope", False)

    def _prepare_result_reviews(self, request: str) -> None:
        if len(self._all_sources) != 1:
            return
        source = self._all_sources[0]
        if getattr(source, "query_dialect", "duckdb") not in {"sqlite", "duckdb"}:
            return
        from functools import partial
        from .submitted_result import SubmittedResultReview

        reviews = {}
        if getattr(self, "_review_numeric_output", False):
            from .numeric_output import inspect_numeric_output, numeric_feedback, numeric_request

            numeric = numeric_request(request)
            if numeric is not None:
                reviews["numeric_output"] = SubmittedResultReview(
                    source, partial(inspect_numeric_output, numeric), numeric_feedback,
                )
        if getattr(self, "_review_population_scope", False):
            from .population_scope import inspect_population_scope, population_feedback, population_request

            coverage = population_request(
                request, self._combined_schema or self._schema_cache,
                foreign_keys=getattr(source, "single_column_foreign_keys", ()),
                single_keys=getattr(source, "single_column_primary_keys", ()),
            )
            if coverage is not None:
                reviews["population_scope"] = SubmittedResultReview(
                    source, partial(inspect_population_scope, coverage), population_feedback,
                )
        if reviews:
            self._turn_state()["result_reviews"] = reviews

    def _submitted_sql_feedback(self, sql: str) -> str:
        """One optional repair after mandatory execution checks, never two retries."""
        prompt = self._projection_and_grain_feedback(sql) or self._latest_record_feedback(sql)
        state = self._turn_state()
        reviews = state.get("result_reviews")
        if prompt or not reviews or state.get("candidate_contract_repair_used") or len(self._all_sources) != 1:
            return prompt
        for name, review in reviews.items():
            try:
                finding = review.feedback(self._all_sources[0], sql)
            except Exception as exc:
                log.debug("[agent] optional %s review skipped: %s", name, type(exc).__name__)
                continue
            if finding:
                state["final_result_status"], prompt = finding
                return prompt
        return ""

    def _latest_record_feedback(self, sql: str) -> str:
        prompt = ""
        if not getattr(self, "_review_latest_record", False):
            return prompt
        state = self._turn_state()
        review = state.get("latest_record")
        if review is None or state.get("candidate_contract_repair_used") or len(self._all_sources) != 1:
            return ""
        try:
            from .latest_record import latest_record_feedback

            status = review.review(self._all_sources[0], sql)
            if status:
                prompt = latest_record_feedback(status)
                state["final_latest_status"] = status
        except Exception as exc:
            log.debug("[agent] optional latest-record review skipped: %s", type(exc).__name__)
        return prompt

    def _projection_and_grain_feedback(self, sql: str) -> str:
        prompt = ""
        if getattr(self, "_sql_review_mode", "") == PROJECTION_ROLES_MODE:
            prompt = self._projection_role_feedback(sql)
            if prompt and not getattr(self, "_review_joint", False):
                return prompt
        state = self._turn_state()
        review = state.get("final_grain")
        if (not getattr(self, "_review_final_grain", False) or review is None
                or state.get("candidate_contract_repair_used") or len(self._all_sources) != 1):
            return prompt
        try:
            from .aggregate_grain import final_grain_feedback

            status = review.unresolved(self._all_sources[0], sql, state.get("aggregate_grain_hints", {}),
                                       joint=bool(prompt))
            if status:
                role = state["final_projection_review"]["status"] if prompt else None
                combined = final_grain_feedback(status, role=role)
                state["final_grain_status"] = status
                return combined
        except Exception as exc:
            log.debug("[agent] optional final grain review skipped: %s", type(exc).__name__)
        return prompt

    def _prepare_latest_record(self, request: str) -> str:
        if len(self._all_sources) != 1:
            return ""
        source = self._all_sources[0]
        if getattr(source, "query_dialect", "duckdb") not in {"sqlite", "duckdb"}:
            return ""
        try:
            from .latest_record import LatestRecordReview, latest_record_intent

            intent = latest_record_intent(request)
            if not intent:
                return ""
            review = LatestRecordReview(source, request, intent)
            if intent != "qualified_first":
                self._turn_state()["latest_record"] = review
            return review.guidance()
        except Exception as exc:
            log.debug("[agent] optional latest-record planning skipped: %s", type(exc).__name__)
            return ""

    def _prepare_aggregate_grain(self, request: str) -> str:
        """Use the active schema only; planning must not query a source or a model."""
        if len(self._all_sources) != 1:
            return ""
        source = self._all_sources[0]
        if getattr(source, "query_dialect", "duckdb") not in {"duckdb", "sqlite"}:
            return ""
        try:
            from .aggregate_grain import FinalGrainReview, plan_aggregate_grain

            plan = plan_aggregate_grain(
                request, self._combined_schema or self._schema_cache,
                single_keys=getattr(source, "single_column_primary_keys", ()),
            )
        except Exception as exc:
            log.debug("[agent] optional grain plan skipped: %s", type(exc).__name__)
            return ""
        if plan is None:
            return ""
        state = self._turn_state()
        state["aggregate_grain"] = (source, plan)
        if getattr(self, "_review_final_grain", False):
            joint = getattr(self, "_review_joint", False) and "projection_roles" in state
            state["final_grain"] = FinalGrainReview(source, plan, joint=joint)
        return plan.guidance()

    def _aggregate_grain_feedback(self, observation: dict) -> dict | None:
        """Deduplicate reminders, not audit observations or query results."""
        from .aggregate_grain import GRAIN_HINTS

        status = observation.get("status")
        seen = self._turn_state().setdefault("aggregate_grain_hints", {})
        if status not in GRAIN_HINTS or status in seen:
            return None
        # Keep the exact finding that entered the model response, not a flag for
        # every other statement that later receives this same audit status.
        seen[status] = observation
        return {"grain_review": observation, "guidance": GRAIN_HINTS[status]}

    def _prepare_projection_roles(self, request: str) -> None:
        if len(self._all_sources) != 1:
            return
        role = requested_role(request)
        if role:
            self._turn_state()["projection_roles"] = ProjectionRoleReview(self._all_sources[0], role)

    def _projection_role_feedback(self, sql: str) -> str:
        """Call only with the actual submitted candidate, after any mandatory checks."""
        state = self._turn_state()
        review = state.get("projection_roles")
        if review is None:
            return ""
        try:
            status = review.review(sql)
        except Exception as exc:
            log.debug("[agent] optional projection review skipped: %s", type(exc).__name__)
            return ""
        if not status:
            return ""
        state["final_projection_review"] = {"status": status}
        return "" if state.get("candidate_contract_repair_used") else role_feedback(status)

    def __init__(
        self,
        client,
        model: str,
        data_source=None,
        combined_schema: Optional[str] = None,
        all_sources: Optional[List] = None,
        merged_source=None,
        enable_thinking: bool = False,
        thinking_budget: int = 8000,
        chart_store: Optional[dict] = None,
        session_chart_ids: Optional[List[str]] = None,
        color_scheme: str = "mckinsey",
        session_id: str = "",
        workspace_id: Optional[str] = None,
        user_id: str = "",
        job_runner=None,
        context_window: Optional[int] = None,
        max_output_tokens: Optional[int] = None,
        hook_engine=None,
        hook_context: Optional[HookContext] = None,
        compaction_state: Optional[Dict[str, Any]] = None,
        provider: str = "",
        usage_recorder=None,
        mcp_discovery_recorder=None,
        supports_prompt_cache: bool = False,
        prompt_cache_mode: str = "none",
        prompt_cache_retention: str = "in_memory",
        cache_breakpoint_strategy: str = "stable_prefix",
        sql_review_mode: str = "",
        candidate_review_check: str = "",
        review_aggregate_grain: bool = False,
        review_final_grain: bool = False,
        review_joint: bool = False,
        review_latest_record: bool = False,
        guide_query_finish: bool = False,
        review_numeric_output: bool = False,
        review_population_scope: bool = False,
        local_execution_allowed: bool = False,
    ):
        self._local_execution_allowed = workspace_local_execution_allowed(local_execution_allowed)
        self._guide_query_finish = guide_query_finish
        self._review_numeric_output = review_numeric_output
        self._review_population_scope = review_population_scope
        if self._result_checks_active and sql_review_mode not in ("", PROJECTION_ROLES_MODE):
            raise ValueError("Numeric output and population reviews require default mode or projection_roles")
        if review_latest_record and sql_review_mode not in ("", PROJECTION_ROLES_MODE):
            raise ValueError("Latest-record review is independent or paired with projection_roles")
        self._review_latest_record = review_latest_record
        if review_joint and (not review_final_grain or sql_review_mode != PROJECTION_ROLES_MODE):
            raise ValueError("Joint review requires projection_roles and final grain review")
        self._review_joint = review_joint
        if sql_review_mode and sql_review_mode != PROJECTION_ROLES_MODE and sql_review_mode not in SQL_REVIEW_RULES:
            raise ValueError("Unknown SQL review mode")
        if review_final_grain and not review_aggregate_grain:
            raise ValueError("Final grain review requires aggregate grain review")
        if sql_review_mode == PROJECTION_ROLES_MODE or review_final_grain or review_latest_record or self._result_checks_active:
            # A plain product SQL answer may get one review; existing adapters
            # keep their own total gate budget, including execution checks.
            self.FINAL_ANSWER_GATE_RETRIES = max(1, self.FINAL_ANSWER_GATE_RETRIES)
        self._review_final_grain = review_final_grain
        if candidate_review_check and (
            candidate_review_check not in CANDIDATE_REVIEW_CHECKS or sql_review_mode not in FIXED_QUERY_CONTRACT_MODES
        ):
            raise ValueError("A known candidate review check requires a fixed SQL contract mode")
        self.client = client
        self.model = model
        if review_aggregate_grain and sql_review_mode not in ("", PROJECTION_ROLES_MODE):
            raise ValueError("Aggregate grain review is independent or paired with projection_roles")
        self._review_aggregate_grain = review_aggregate_grain
        self._sql_review_mode = sql_review_mode
        self._candidate_review_check = candidate_review_check
        self._semantic_context = None
        self.data_source = data_source
        # All active DataSource objects — used by _route_query for multi-source routing
        self._all_sources: List = all_sources if all_sources else ([data_source] if data_source else [])
        # MergedDataSource — single DuckDB connection covering all active sources.
        # When present, cross-source SQL (containing src{N}__ prefixes) is routed here.
        self._merged_source = merged_source
        # Pre-computed merged schema (multi-source); takes priority over single-source schema
        self._combined_schema: Optional[str] = combined_schema
        self.enable_thinking = enable_thinking
        self.thinking_budget = thinking_budget
        # User-configured context window (from the model config). When set, it
        # overrides the model-name heuristic so the compaction trigger and the
        # frontend context bar use the exact same number.
        self._configured_context_window: Optional[int] = (
            context_window if context_window and context_window > 0 else None
        )
        self._schema_cache: Optional[str] = None
        self._chart_store: dict = chart_store if chart_store is not None else {}
        self._session_chart_ids: List[str] = session_chart_ids if session_chart_ids is not None else []
        self.ppt_color_scheme: str = color_scheme
        self._session_id: str = session_id
        # Freeze a mount only for a locally authorized turn. A session ID or
        # a supplied workspace ID never grants access to a previous binding.
        self._workspace_id = ""
        if self._local_execution_allowed:
            self._workspace_id = (
                str(workspace_manager.workspace_id_for_session(session_id) or "")
                if workspace_id is None else str(workspace_id or "")
            )
        self._user_id: str = str(user_id or "").strip()[:200]
        self._knowledge_allowed_this_turn: bool = False
        self._job_runner = job_runner
        self._active_job_id: str = ""
        self._job_start_ts: float = 0.0
        # Cap for a single LLM response. Defaults to the common 384K output;
        # caller should pass cfg.max_output_tokens so it matches the model's limit.
        self._max_output_tokens: int = (
            max_output_tokens
            if max_output_tokens and max_output_tokens > 0
            else DEFAULT_MAX_OUTPUT_TOKENS
        )
        self._mcp_manager = get_mcp_manager()
        self._hook_engine = hook_engine
        self._hook_context = hook_context or HookContext(event_name="")
        self._compaction_state = compaction_state if compaction_state is not None else {
            "consecutive_failures": 0,
            "last_failure_type": "",
            "circuit_open": False,
        }
        self._provider = str(provider or "")
        self._usage_recorder = usage_recorder
        self._mcp_discovery_recorder = mcp_discovery_recorder
        self._prompt_cache_policy = PromptCachePolicy(
            enabled=bool(supports_prompt_cache),
            mode=str(prompt_cache_mode or "none"),
            retention=str(prompt_cache_retention or "in_memory"),
            breakpoint_strategy=str(
                cache_breakpoint_strategy or "stable_prefix"
            ),
        )

    def _turn_state(self) -> dict:
        current = _CURRENT_TURN_STATE.get()
        return current[1] if current is not None and current[0] == id(self) else {}

    def _current_execution(self):
        current = _CURRENT_EXECUTION.get()
        return current[1] if current is not None and current[0] == id(self) else getattr(self, "_execution_context", None)

    def _execution_checkpoint(self):
        context = self._current_execution()
        return context.checkpoint() if context is not None else None

    def _invocation_policy(self) -> ToolInvocationPolicy:
        current = _CURRENT_INVOCATION_POLICY.get()
        if current is not None and current[0] == id(self) and current[1] is not None:
            return current[1]
        configured = getattr(self, "_tool_invocation_policy", None)
        if configured is not None:
            return configured
        return self._build_invocation_policy()

    def _denied_workspace_tools(self) -> frozenset[str]:
        if getattr(self, "_local_execution_allowed", False):
            return frozenset()
        if is_cloud_managed_runtime() and getattr(self, "_user_id", ""):
            # Hosted file tools resolve only the account's scoped system roots.
            return frozenset({"workspace_bash"})
        return _WORKSPACE_TOOLS

    def _workspace_files(self) -> WorkspaceToolService:
        return WorkspaceToolService(
            self._session_id, workspace_id=self._workspace_id,
            local_execution_allowed=self._local_execution_allowed,
        )

    def _build_invocation_policy(
        self, *, activation=None, trusted_skill="", skill_allowed_tools=None,
        user_message="", discovered_tools=(), teams_enabled=False, allowed_mcp_tools=(),
        mcp_specs=None, blocked_tools=frozenset(),
    ) -> ToolInvocationPolicy:
        # User-message discovery is server interpretation of this request. A
        # previously discovered capability or a model argument cannot confirm it.
        requested = discover_tool_names_for_query(user_message)
        activation = activation or ActivationContext()
        trusted_activation = ActivationContext(
            command_name=activation.command_name, internal_action=activation.internal_action,
        )
        parent = getattr(self, "_tool_invocation_policy", None)
        denied_workspace = self._denied_workspace_tools()
        has_data = bool(getattr(self, "_all_sources", ()) or getattr(self, "data_source", None))
        # Query and chart tools also require a runtime. A session data engine
        # is sufficient for those, but never authorizes workspace access.
        has_runtime = (
            has_data or getattr(self, "_job_runner", None) is not None
            or "workspace_status" not in denied_workspace
        )
        explicit = frozenset(requested) | frozenset(getattr(self, "_explicit_request_tools", ()))
        return ToolInvocationPolicy(
            activation=trusted_activation, trusted_skill=trusted_skill,
            skill_allowed_tools=(frozenset(skill_allowed_tools) if skill_allowed_tools is not None else None),
            discovered_tools=((frozenset(discovered_tools or ()) - WEB_TOOLS) | requested) - denied_workspace,
            denied_tools=denied_web_tools(user_message) | blocked_tools | denied_workspace,
            has_data_source=has_data,
            has_workspace=self._workspace_runtime() is not None,
            has_runtime=has_runtime, teams_enabled=teams_enabled,
            allowed_mcp_tools=frozenset(allowed_mcp_tools or ()),
            mcp_specs=mcp_specs if mcp_specs is not None else getattr(self, "_mcp_tool_specs", None),
            explicit_request_tools=explicit - denied_workspace,
            workflow_approved_tools=frozenset(getattr(self, "_workflow_approved_tools", ())) - denied_workspace,
            parent=parent,
        )

    def _authorize_tool(self, name, args=None, *, policy=None):
        self._execution_checkpoint()
        # Delegates and workflows can supply a policy instead of building one.
        # Neither their grants nor a model argument can override this boundary.
        if str(name or "").strip() in self._denied_workspace_tools():
            raise ToolAuthorizationError(name, "local_request_required", "workspace tools require local execution")
        return authorize_tool_invocation(name, args, policy=policy or self._invocation_policy())

    def _checked_model_create(self, *args, **kwargs):
        self._execution_checkpoint()
        response = self.client.chat.completions.create(*args, **kwargs)
        try:
            self._execution_checkpoint()
        except BaseException:
            close = getattr(response, "close", None)
            if callable(close):
                close()
            raise
        return response

    def _prepare_candidate_contract(self, request_text: str):
        """Extract only the explicit requirements before any candidate SQL is generated."""
        request_text = request_text.strip()
        if not request_text or len(request_text) > MAX_CONTRACT_REQUEST_CHARS:
            return None, False
        audit = self._new_model_audit("query_contract", billing_scope="user")
        actor_id = audit.application_call_id
        started = time.monotonic()
        response = None
        auth_failed = False
        mode = getattr(self, "_sql_review_mode", "")
        review_values = mode in VALUE_CONTRACT_MODES
        review_entity_averages = mode == ENTITY_AVERAGE_MODE
        review_elapsed_horizon = mode == ELAPSED_CONTRACT_MODE
        review_presentation = mode == PRESENTATION_CONTRACT_MODE
        planner_prompt = ELAPSED_PLANNER_PROMPT if review_elapsed_horizon else PLANNER_PROMPT
        if review_values:
            planner_prompt += BOOLEAN_PLANNER_RULE
        if review_entity_averages:
            planner_prompt += ENTITY_AVERAGE_PLANNER_RULE
        if review_presentation:
            planner_prompt += PARTITION_RANK_PLANNER_RULE
        review_check = getattr(self, "_candidate_review_check", "")
        planner_prompt += CANDIDATE_CHECK_PLANNER_RULES.get(review_check, "")
        audit.attempt()
        try:
            response = self._checked_model_create(
                model=self.model,
                messages=[
                    {"role": "system", "content": planner_prompt},
                    {"role": "user", "content": request_text},
                ],
                stream=False, max_tokens=640, temperature=0.0, timeout=20.0,
            )
            audit.succeed(response)
        except ExecutionStopped:
            audit.cancel()
            raise
        except Exception as exc:
            audit.fail(exc)
            auth_failed = getattr(exc, "status_code", None) in (401, 403)
            log.warning("[query-contract] planner unavailable: %s", type(exc).__name__)

        metrics = finalize_prompt_breakdown({}, getattr(response, "usage", None))
        status = "succeeded" if response is not None else "failed"
        yield {
            "type": "usage", "usage_event_id": f"session-llm-{uuid.uuid4().hex}",
            "prompt_tokens": metrics["actual_prompt_tokens"],
            "completion_tokens": metrics["actual_completion_tokens"],
            "total_tokens": metrics["actual_total_tokens"],
            "cached_input_tokens": metrics["cached_input_tokens"],
            "cache_write_tokens": metrics["cache_write_tokens"],
            "usage_available": metrics["usage_available"],
            "usage_source": metrics["usage_source"],
            "usage_latency_ms": int(round((time.monotonic() - started) * 1000)),
            "model_call_id": actor_id, "attempt": 1, "status": status,
            "context_window": self._get_context_window(),
            "model_calls": [{
                "model_call_id": actor_id, "attempt": 1, "model": self.model,
                "provider": self._provider, "status": status,
                "input_tokens": metrics["actual_prompt_tokens"],
                "output_tokens": metrics["actual_completion_tokens"],
                "cached_input_tokens": metrics["cached_input_tokens"],
                "usage_available": metrics["usage_available"],
                "usage_source": metrics["usage_source"],
            }],
        }
        if auth_failed:
            yield {
                "type": "error", "code": "model_authentication",
                "message": self._tt("模型服务认证失败。", "Model authentication failed."),
            }
            return None, True
        choices = getattr(response, "choices", None)
        if not choices or getattr(choices[0], "finish_reason", None) != "stop":
            return None, False
        content = getattr(getattr(choices[0], "message", None), "content", "")
        visible, _reasoning = split_reasoning_tags(content if isinstance(content, str) else "")
        return parse_candidate_contract(
            visible, allow_boolean_columns=review_values, allow_entity_averages=review_entity_averages,
            allow_elapsed_horizon=review_elapsed_horizon, allow_partition_rank=review_presentation,
            review_check=review_check,
        ), False

    def _candidate_check_note(self, task: str) -> str | None:
        """Bind pre-query evidence to this turn's single source without fetching more data."""
        check = getattr(self, "_candidate_review_check", "")
        if check == POPULATION_COVERAGE_CHECK and len(self._all_sources) == 1:
            from .coverage_review import requested_population

            evidence = requested_population(task, self._combined_schema)
            if evidence is not None:
                self._turn_state()["population_evidence"] = (self._all_sources[0], evidence)
        if check == TIME_PREDICATES_CHECK and len(self._all_sources) == 1:
            from .time_predicate_review import time_predicate_evidence

            timing = time_predicate_evidence(task, self._combined_schema or self._schema_cache)
            if timing is not None:
                self._turn_state()["time_evidence"] = (self._all_sources[0], timing)
                return timing.guidance()
        return CANDIDATE_CHECK_QUERY_NOTES.get(check)

    def _qualified_candidate_review(self, review: dict) -> dict:
        """Use the same count evidence for query feedback and the submitted candidate."""
        return qualify_projection_review(
            review, evidence=self._turn_state().get("projection_evidence"),
            protect_unknown=getattr(self, "_candidate_review_check", "") == PROJECTION_AUTHORITY_CHECK,
        )

    def _record_candidate_review(self, shape: dict) -> None:
        """Keep the executed observation for final audit, but expose only qualified feedback."""
        review = shape.get("output_review")
        if not review:
            return
        shape["output_review"] = self._qualified_candidate_review(review)
        key = shape.get("reviewed_statement_key")
        if key:
            reviews = self._turn_state().setdefault("candidate_reviews", {})
            reviews.pop(key, None)
            reviews[key] = review
            if len(reviews) > 32:
                reviews.pop(next(iter(reviews)))

    def _candidate_contract_feedback(self, sql: str) -> str:
        """Review the exact submitted SQL if its prior execution used a fixed contract."""
        state = self._turn_state()
        if state.get("candidate_contract_repair_used"):
            return ""
        review = state.get("candidate_reviews", {}).get(candidate_execution_key(sql))
        if review is None:
            return ""
        qualified = self._qualified_candidate_review(review)
        if qualified is not review:
            columns = qualified["columns"]
            state["final_projection_review"] = {
                key: columns[key] for key in ("status", "expected_count", "actual_count")
            }
        return candidate_repair_prompt(qualified)

    def _checkpoint_client(self):
        # Compaction has its own retry loop; intercept every actual attempt.
        from types import SimpleNamespace
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._checked_model_create)))

    def _read_controlled_result(self, args, *, allowed_artifacts=None):
        grants = self._turn_state().get("grants", []) if allowed_artifacts is None else allowed_artifacts
        common = dict(
            allowed_artifacts=grants, session_id=self._session_id,
            workspace_id=self._workspace_id, runtime=self._workspace_runtime(),
            workspace_root=workspace_manager.root_for_workspace(self._workspace_id) if self._workspace_id else None,
            offset=args.get("offset", 0), limit=min(4000, int(args.get("limit", 4000))),
        )
        identity = str(args.get("artifact_id") or "")
        if identity.startswith("ec_"):
            result = read_evidence_claim(identity, section=args.get("section", "lineage"), **common)
            self._grant_claim_result_artifact(identity)
            return result
        return read_tool_result_artifact(identity, query=args.get("query", ""), **common)

    def _grant_tool_result_artifact(self, artifact) -> None:
        if not isinstance(artifact, dict):
            return
        if artifact.get("type") != "tool_result":
            return
        artifact_id = str(artifact.get("artifact_id") or "")
        if not artifact_id.startswith("tr_"):
            return
        grants = self._turn_state().get("grants", [])
        _remember_turn_tool_result_artifacts(
            grants, [artifact], session_id=self._session_id
        )

    def _grant_claim_result_artifact(self, claim_id: str) -> None:
        """Authorize the tool result referenced by an evidence claim.

        The claim record carries the full result artifact (session, workspace,
        digest and uri); a minimal id-only grant is rejected by the artifact
        reader's workspace check. The model naturally pages an ``ec_`` claim,
        then reads the ``tr_`` result it references.
        """
        try:
            record = _load_evidence_claim(
                claim_id,
                runtime=self._workspace_runtime(),
                workspace_root=(
                    workspace_manager.root_for_workspace(self._workspace_id)
                    if self._workspace_id else None
                ),
            )
        except Exception:
            return
        self._grant_tool_result_artifact(
            (record or {}).get("result_artifact") or {}
        )

    def _collect_persisted_number_evidence(self, messages: list[dict], *, limit: int = 20) -> list[str]:
        """Recover full stored tool-result text for trimmed historical tool messages.

        Prevents the numeric provenance gate from rejecting legitimate earlier
        metrics solely because context trimming shortened their inline preview.
        Enforces strict session/workspace scope matching.
        """
        runtime = self._workspace_runtime()
        workspace_root = (
            workspace_manager.root_for_workspace(self._workspace_id)
            if self._workspace_id else None
        )
        expected_workspace = str(self._workspace_id or "")
        expected_session = str(self._session_id or "")
        seen: set[str] = set()
        recovered: list[str] = []
        for message in messages:
            if len(recovered) >= limit:
                break
            if not isinstance(message, dict) or message.get("role") != "tool":
                continue
            content = str(message.get("content") or "")
            if "[result truncated for " not in content:
                continue
            for ref in extract_tool_result_references(content):
                if len(recovered) >= limit:
                    break
                if not ref.startswith("artifact://tool-result/tr_"):
                    continue
                artifact_id = ref.rsplit("/", 1)[-1]
                if artifact_id in seen:
                    continue
                seen.add(artifact_id)
                record = load_tool_result_artifact(
                    artifact_id,
                    runtime=runtime,
                    workspace_root=workspace_root,
                )
                if not record:
                    continue
                if str(record.get("workspace_id") or "") != expected_workspace:
                    continue
                if expected_session and str(record.get("session_id") or "") != expected_session:
                    continue
                data = record.get("data")
                if data is not None and str(data).strip():
                    recovered.append(str(data))
        return recovered

    def _make_execution_tool_result(self, name, raw, **kwargs):
        self._execution_checkpoint()
        parents = kwargs.pop("parent_claim_ids", None)
        if parents is None:
            parents = self._turn_state().get("parent_claim_ids", [])
        if isinstance(raw, dict):
            if raw.get("ok") is False or raw.get("status") in {"needs_review", "partial_failed", "failed", "canceled"}:
                kwargs.setdefault("ok", False)
                kwargs.setdefault("error", str(raw.get("error") or raw.get("status") or "tool_error"))
            if name in {"agent_delegate", "team_delegate"}:
                references = collect_evidence_references(raw)
                grants = self._turn_state().get("grants", [])
                child_ids = set(references["claim_ids"])
                child_grants = [item for item in grants if _artifact_identity(item) in child_ids]
                kwargs["artifacts"] = [*kwargs.get("artifacts", []), *child_grants]
                parents = list(dict.fromkeys([*parents, *[item["claim_id"] for item in child_grants]]))
        envelope = make_tool_result(
            name, raw, semantic_context=self._semantic_context,
            execution_context=self._current_execution(), parent_claim_ids=parents,
            **kwargs,
        )
        self._execution_checkpoint()
        state = self._turn_state()
        if state:
            _remember_turn_tool_result_artifacts(
                state["grants"], envelope.artifacts, session_id=self._session_id,
                limit=max(20, len(state["grants"]) + len(envelope.artifacts)),
            )
            preview = isinstance(raw, dict) and raw.get("preview_only")
            if envelope.ok and name in NUMBER_EVIDENCE_TOOLS and not preview:
                state["data_tools"].add(name)
                state["number_evidence"].append(raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str))
        return envelope

    def _accept_delegated_evidence(self, result):
        """Keep actual child tool data out of the displayed member summary."""
        self._execution_checkpoint()
        state = self._turn_state()
        if state:
            state["number_evidence"].extend(result.get("_number_evidence") or [])
            state["data_tools"].update(result.get("_data_tools") or [])
            child_artifacts = result.get("evidence", {}).get("artifacts", [])
            _remember_turn_tool_result_artifacts(
                state["grants"], child_artifacts, session_id=self._session_id,
                limit=max(20, len(state["grants"]) + len(child_artifacts)),
            )
        return result.get("evidence") or {}

    def _run_execution_worker(self, context, fn, *args):
        execution_token = _CURRENT_EXECUTION.set((id(self), context))
        inherited = self._turn_state()
        state_token = _CURRENT_TURN_STATE.set((id(self), {
            **inherited, "grants": list(inherited.get("grants", [])),
            "number_evidence": [], "data_tools": set(),
        }))
        previous_semantics = self._semantic_context
        self._semantic_context = copy.deepcopy(previous_semantics)
        try:
            context.checkpoint()
            result = fn(*args)
            if isinstance(result, dict) and result.get("result_committed") is True:
                if context.cancellation_requested:
                    result = {**result, "cancel_requested": True}
            else:
                context.checkpoint()
            return result
        finally:
            self._semantic_context = previous_semantics
            _CURRENT_TURN_STATE.reset(state_token)
            _CURRENT_EXECUTION.reset(execution_token)
            context.acknowledge_exit()

    def _submit_execution_worker(self, executor, fn, *args, execution_context=None):
        parent = execution_context or self._current_execution()
        context = parent.child() if parent is not None else ExecutionContext()
        copied = copy_context()
        try:
            future = executor.submit(copied.run, self._run_execution_worker, context, fn, *args)
        except BaseException:
            context.acknowledge_exit()
            raise
        # Also closes a queued/canceled future whose body never started. A
        # running body acknowledges only from its actual finally block.
        future.add_done_callback(lambda completed: context.acknowledge_exit())
        return future

    def _new_model_audit(self, purpose: str, billing_scope: str = "platform", *, model=None):
        audit = audit_model_call(
            user_id=self._user_id,
            session_id=self._session_id,
            source="web",
            purpose=purpose,
            billing_scope=billing_scope,
            provider=self._provider,
            model=model or self.model,
        )
        audit.application_call_id = audit.request_id or uuid.uuid4().hex
        return audit

    def _apply_prompt_cache(
        self,
        call_kwargs: Dict[str, Any],
        *,
        workflow_stage: str,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> tuple[Dict[str, Any], Dict[str, Any]]:
        exposed_tools = list(tools or [])
        cache_key = stable_prompt_cache_key(
            provider=getattr(self, "_provider", ""),
            model=call_kwargs.get("model") or self.model,
            workflow_stage=workflow_stage,
            tools=exposed_tools,
        )
        return apply_prompt_cache_policy(
            call_kwargs,
            policy=getattr(
                self,
                "_prompt_cache_policy",
                PromptCachePolicy(),
            ),
            cache_key=cache_key,
            user_id=getattr(self, "_user_id", ""),
            workspace_id=getattr(self, "_workspace_id", ""),
        )

    def _hook_tool_context(
        self,
        event_name: str,
        tool_name: str,
        args: Dict[str, Any],
        *,
        ok: Optional[bool] = None,
        error: str = "",
        elapsed_seconds: Optional[float] = None,
    ) -> HookContext:
        return self._hook_context.child(
            event_name=event_name,
            tool_name=tool_name,
            tool_args=dict(args or {}),
            tool_ok=ok,
            tool_error=error or "",
            elapsed_seconds=elapsed_seconds,
        )

    def _drain_hook_prompt_messages(self) -> list[str]:
        if not self._hook_engine:
            return []
        return self._hook_engine.drain_prompt_messages()

    def _hook_prompt_system_message(self, prompts: list[str]) -> Dict[str, str] | None:
        cleaned = [str(item).strip() for item in prompts if str(item or "").strip()]
        if not cleaned:
            return None
        return {
            "role": "system",
            "content": "[Hook Prompt]\n" + "\n\n".join(cleaned)[:8000],
        }

    def _tool_register_extracted_source(self, tables, source_name: str, source_url: str, fetched_at: str) -> dict:
        """Publish only selected tables and refresh the very next tool round."""
        from api.state import session_manager
        from data.sources.extracted import ExtractedTableDataSource

        self._execution_checkpoint()
        session = session_manager.get(self._session_id)
        if session is None:
            raise RuntimeError("当前会话已失效，请刷新页面后重试")
        source = ExtractedTableDataSource(str(source_name).strip() or source_url, tables,
                                          source_url=source_url, fetched_at=fetched_at)
        source_id = session.add_source(source)
        try:
            schema = session.get_combined_schema()
            merged = session.get_merged_source()
        except Exception:
            session.remove_source(source_id)
            raise
        self.data_source = source
        self._all_sources = [*self._all_sources, source]
        self._combined_schema = self._schema_cache = schema
        self._schema_cache_question = None
        self._merged_source = merged
        return {"source_id": source_id, "source_name": source.name, "schema": schema}

    def _handle_browser_verification(self, name, args, tool_result):
        """If browser tool hit a verification page, notify user and wait."""
        try:
            data = json.loads(tool_result) if isinstance(tool_result, str) else {}
        except (json.JSONDecodeError, TypeError):
            return None
        if not data.get("verification_needed"):
            return None
        yield {"type": "agent_activity",
               "message": "\u26a0\ufe0f \u68c0\u6d4b\u5230\u4eba\u673a\u9a8c\u8bc1\uff0c\u8bf7\u5728\u5f39\u51fa\u7684\u6d4f\u89c8\u5668\u7a97\u53e3\u4e2d\u624b\u52a8\u5b8c\u6210\u9a8c\u8bc1\uff08\u6700\u591a\u7b49\u5f85 60 \u79d2\uff09"}
        wait_result = browser_check_verification()
        try:
            wait_data = json.loads(wait_result) if isinstance(wait_result, str) else {}
        except (json.JSONDecodeError, TypeError):
            wait_data = {}
        if not wait_data.get("resolved"):
            yield {"type": "agent_activity",
                   "message": "\u9a8c\u8bc1\u7b49\u5f85\u8d85\u65f6\uff0c\u8bf7\u7a0d\u540e\u91cd\u8bd5\u6216\u6362\u7528\u5176\u4ed6\u641c\u7d22\u5f15\u64ce"}
            return tool_result
        yield {"type": "agent_activity", "message": "\u9a8c\u8bc1\u901a\u8fc7\uff0c\u6b63\u5728\u63d0\u53d6\u7ed3\u679c\u2026"}
        return browser_recheck(tool_name=name, **args)

    def _run_post_tool_hooks(self, tool_name: str, args: Dict[str, Any], envelope) -> tuple[list[dict], list[str]]:
        if not self._hook_engine:
            return [], []
        ctx = self._hook_tool_context(
            "post_tool_use",
            tool_name,
            args,
            ok=bool(envelope.ok),
            error=str(envelope.error or ""),
            elapsed_seconds=envelope.debug.get("elapsed_seconds"),
        )
        notifications = [item.to_event() for item in self._hook_engine.run_hooks("post_tool_use", ctx)]
        prompts = self._drain_hook_prompt_messages()
        return notifications, prompts

    def _run_hook_event(self, event_name: str, **updates: Any) -> tuple[list[dict], list[str]]:
        if not self._hook_engine:
            return [], []
        ctx = self._hook_context.child(event_name=event_name, **updates)
        notifications = [item.to_event() for item in self._hook_engine.run_hooks(event_name, ctx)]
        prompts = self._drain_hook_prompt_messages()
        return notifications, prompts

    def _run_delegated_llm(
        self, *, member: dict, prompt: str, inbox_context: str = "",
        timeout_seconds: int = 300, max_tokens: int = 1600,
        max_tool_calls: int | None = None,
        allowed_tools: frozenset[str] | set[str] | None = None,
        allow_write_tools: bool = False, execution_context=None,
        invocation_policy: ToolInvocationPolicy | None = None,
        quality_review: bool = False, parent_claim_ids=None,
    ) -> dict:
        """Hold a child attempt until all blocking model/tool work really exits."""
        from agent.teams.profiles import DELEGATED_READ_TOOLS
        from agent.teams.model_policy import resolve_profile_model

        profile = member.get("profile") or {}
        capabilities = (set(DELEGATED_READ_TOOLS) | {"read_tool_result"}) - self._denied_workspace_tools()
        if allow_write_tools:
            capabilities.add("clean_data")
        if allowed_tools is not None:
            capabilities.intersection_update(allowed_tools)
        if profile.get("allowed_tools") is not None:
            capabilities.intersection_update(profile["allowed_tools"])
        quality_review = bool(quality_review or member.get("role") in {"quality_reviewer", "verifier"}
                              or profile.get("key") == "quality-reviewer"
                              or "You are an independent verifier." in prompt)
        json_only = quality_review or bool(member.get("_structured_output_only")) or "raw valid JSON only" in prompt
        if quality_review:
            prompt = QUALITY_REVIEW_INSTRUCTION + "\n\n" + prompt
        inherited_state = self._turn_state()
        parent = execution_context or member.get("_execution_context") or self._current_execution()
        timeout = max(0, min(self.DELEGATED_TIMEOUT_SECONDS, float(timeout_seconds)))
        context = parent.child(timeout_seconds=timeout) if parent is not None else ExecutionContext(timeout_seconds=timeout)
        current_policy = _CURRENT_INVOCATION_POLICY.get()
        parent_policy = invocation_policy or (
            self._invocation_policy() if current_policy and current_policy[0] == id(self) and current_policy[1] is not None else (
                getattr(self, "_tool_invocation_policy", None) or self._build_invocation_policy(discovered_tools=capabilities)
            )
        )
        policy = parent_policy.child(allowed_tools=frozenset(capabilities), read_only=not allow_write_tools)
        execution_token = _CURRENT_EXECUTION.set((id(self), context))
        policy_token = _CURRENT_INVOCATION_POLICY.set((id(self), policy))
        state = {
            **inherited_state, "grants": list(inherited_state.get("grants", [])),
            "number_evidence": [], "data_tools": set(),
            "parent_claim_ids": list(parent_claim_ids or []),
        }
        state_token = _CURRENT_TURN_STATE.set((id(self), state))
        previous_semantics = self._semantic_context
        self._semantic_context = copy.deepcopy(previous_semantics)
        receipt_usage = {}
        try:
            context.checkpoint()
            routing = resolve_profile_model(
                profile, inherited_model=self.model, inherited_provider=getattr(self, "_provider", ""),
                tier_mapping=getattr(self, "_approved_role_model_policy", None),
                gate=getattr(self, "_model_routing_gate", None),
            )
            result = self._run_delegated_llm_body(
                member=member, prompt=prompt, inbox_context=inbox_context, timeout_seconds=timeout_seconds,
                max_tokens=max_tokens, max_tool_calls=max_tool_calls,
                allowed_tools=frozenset(capabilities), allow_write_tools=allow_write_tools,
                model=routing["model"], quality_review=quality_review, json_only=json_only,
            )
            receipt_usage = result.get("usage") or {}
            result["model_routing"] = routing
            result["_number_evidence"] = state["number_evidence"]
            result["_data_tools"] = sorted(state["data_tools"])
            result["evidence"] = {
                **collect_evidence_references(result.get("tool_events", [])),
                "artifacts": [dict(item) for item in state["grants"]
                              if item not in inherited_state.get("grants", [])],
            }
            if quality_review:
                decision, blocking = _quality_review_decision(result["content"], state["grants"])
                result.update(quality_review=decision, status="needs_review" if blocking else "completed", error=blocking)
                result["content"] = json.dumps(decision, ensure_ascii=False)
            context.checkpoint()
            return result
        except BaseException as exc:
            receipt_usage = getattr(exc, "delegated_usage", None) or receipt_usage
            raise
        finally:
            try:
                if receipt_usage.get("model_calls") and getattr(self, "_session_id", ""):
                    from data.cost_recording import record_model_calls
                    record_model_calls(receipt_usage["model_calls"], session_id=self._session_id,
                                       workspace_id=getattr(self, "_workspace_id", ""),
                                       scope_type="session", scope_id=self._session_id)
            except Exception:
                log.exception("[cost-events] delegated attempt recording failed")
            self._semantic_context = previous_semantics
            _CURRENT_TURN_STATE.reset(state_token)
            _CURRENT_INVOCATION_POLICY.reset(policy_token)
            _CURRENT_EXECUTION.reset(execution_token)
            context.acknowledge_exit()

    def _run_delegated_llm_body(
        self,
        *,
        member: dict,
        prompt: str,
        inbox_context: str = "",
        timeout_seconds: int = 300,
        max_tokens: int = 1600,
        max_tool_calls: int | None = None,
        allowed_tools: frozenset[str] | set[str] | None = None,
        allow_write_tools: bool = False,
        model: str = "", quality_review: bool = False, json_only: bool = False,
    ) -> dict:
        def _visible_text(text: str) -> str:
            visible, _reasoning = split_reasoning_tags(str(text or ""))
            return visible.strip()

        def _with_tool_footer(text: str) -> str:
            content = _visible_text(text)
            if used_tools and not json_only:
                content = f"{content}\n\n---\n工具使用：{', '.join(used_tools)}".strip()
            return content

        profile = member.get("profile") or {}
        profile_tools = profile.get("allowed_tools")
        if profile_tools is not None:
            allowed_tools = set(profile_tools) if allowed_tools is None else set(allowed_tools).intersection(profile_tools)
        if profile.get("max_tool_calls") is not None:
            profile_limit = int(profile["max_tool_calls"])
            max_tool_calls = profile_limit if max_tool_calls is None else min(max_tool_calls, profile_limit)
        if profile.get("max_output_tokens") is not None:
            max_tokens = min(max_tokens, int(profile["max_output_tokens"]))
        # Workflow nodes retain their configured completion window. Team
        # profiles can only narrow tools and budgets inherited from the caller.
        output_tokens = max(1, min(int(max_tokens or 1600), self._max_output_tokens))
        delegated_tools = self._delegated_tool_schemas(
            allowed_tools=allowed_tools, allow_write_tools=allow_write_tools,
        ) if max_tool_calls != 0 else []
        delegated_allowed_tools = frozenset(allowed_tools)
        delegated_tools = _scope_tool_result_reader(delegated_tools, self._turn_state()["grants"])
        deadline = time.monotonic() + max(10, min(
            self.DELEGATED_TIMEOUT_SECONDS, int(timeout_seconds or self.DELEGATED_TIMEOUT_SECONDS),
        ))
        task_id = str(member.get("_a2a_task_id") or "")
        task_store = WorkspaceTeamStore(self._session_id, workspace_id=self._workspace_id) if task_id else None

        def _checkpoint() -> float:
            context_remaining = self._execution_checkpoint()
            if task_store is not None:
                if member.get("_a2a_plan_id"):
                    from agent.teams.dynamic_plans import DynamicTeamPlanStore
                    plan = DynamicTeamPlanStore(self._session_id, workspace_id=self._workspace_id).get(member["_a2a_plan_id"])
                    if plan["status"] == "canceled":
                        task_store.cancel_task(str(member["_a2a_team_name"]), task_id)
                task = task_store.get_task(str(member["_a2a_team_name"]), task_id)
                from agent.teams.a2a import task_state
                if task_state(task) != "working":
                    self._current_execution().cancel("Delegated task stopped: " + task_state(task))
                    self._execution_checkpoint()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ExecutionDeadlineExceeded("Delegated task deadline exceeded")
            return min(remaining, context_remaining) if context_remaining is not None else remaining

        def _model_call(call_kwargs: dict, audit):
            attempt = 0
            def request():
                nonlocal attempt
                remaining = _checkpoint()
                attempt += 1
                record = {
                    "model_call_id": getattr(audit, "application_call_id", "") or audit.request_id, "attempt": attempt,
                    "model": model, "provider": str(getattr(self, "_provider", "") or ""),
                    "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
                    "usage_available": False, "usage_source": "unavailable", "status": "failed",
                }
                usage_summary["model_calls"].append(record)
                try:
                    try:
                        response = self._checked_model_create(**call_kwargs, timeout=remaining)
                    except TypeError as exc:
                        if "timeout" not in str(exc):
                            raise
                        _checkpoint()
                        response = self._checked_model_create(**call_kwargs)
                    _checkpoint()
                    record["status"] = "succeeded"
                    return response
                except ExecutionStopped:
                    record["status"] = "canceled"
                    raise
            try:
                response = _call_with_retry(request, on_attempt=audit.attempt)
                _checkpoint()
                return response
            except BaseException as exc:
                exc.delegated_usage = copy.deepcopy(usage_summary)
                raise

        messages = [
            {
                "role": "system",
                "content": (
                    "You are a bounded delegated analyst working as one member of a team. "
                    "You may use the provided read-only tools to inspect schemas, query data, "
                    "read relevant workspace files (including bounded Excel worksheet previews), "
                    "and search business knowledge. When workspace spreadsheets are registered "
                    "as data-source tables, prefer get_schema/query_data for quantitative work; "
                    "use workspace_read_file for direct sheet inspection or fallback. "
                    + (
                        "You may perform the explicitly approved data-cleaning write only through clean_data; never overwrite a source table. "
                        if allow_write_tools else "Do not modify data. "
                    )
                    + "Do not create teams or ask the user questions. "
                    f"Role: {member.get('role', 'analyst')}. "
                    f"Instructions: {member.get('instructions', '')}\n"
                    + (QUALITY_REVIEW_INSTRUCTION if quality_review else "Return raw valid JSON only. " if json_only else "Return concise Markdown. Focus on the requested subtask only. ")
                    + "Do not restate all input data; provide concrete findings, risks, "
                    "and recommendations that the Leader can synthesize."
                ),
            },
            {"role": "user", "content": prompt + inbox_context},
        ]
        used_tools: list[str] = []
        tool_events: list[dict] = []
        last_content = ""
        empty_response_retry_used = False
        usage_summary = {
            "model": model, "provider": str(getattr(self, "_provider", "") or ""),
            "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
            "usage_available": False, "usage_source": "unavailable", "tool_calls": 0,
            "model_calls": [],
        }
        usage_complete, usage_calls = True, 0

        def _capture_usage(response_obj) -> None:
            nonlocal usage_complete, usage_calls
            metrics = finalize_prompt_breakdown({}, getattr(response_obj, "usage", None))
            if usage_summary["model_calls"]:
                usage_summary["model_calls"][-1].update(
                    input_tokens=metrics["actual_prompt_tokens"], output_tokens=metrics["actual_completion_tokens"],
                    cached_input_tokens=metrics["cached_input_tokens"], usage_available=metrics["usage_available"],
                    usage_source=metrics["usage_source"], measurement_mode=metrics["measurement_mode"],
                )
            usage_complete = usage_complete and metrics["usage_available"]
            usage_calls += 1
            usage_summary["model"] = str(getattr(response_obj, "model", "") or model)
            usage_summary["usage_available"] = usage_complete
            usage_summary["usage_source"] = metrics["usage_source"] if usage_complete else "unavailable"
            for target, source in (("input_tokens", "actual_prompt_tokens"),
                                   ("output_tokens", "actual_completion_tokens"),
                                   ("cached_input_tokens", "cached_input_tokens")):
                value = metrics.get(source)
                if not usage_complete or value is None or (usage_calls > 1 and usage_summary[target] is None):
                    usage_summary[target] = None
                else:
                    usage_summary[target] = (usage_summary[target] or 0) + int(value)

        for _delegated_iteration in range(self.DELEGATED_MAX_TOOL_ROUNDS):
            kwargs = {
                "model": model,
                "messages": messages,
                "stream": False,
                "temperature": 0.1,
                "max_tokens": output_tokens,
            }
            if delegated_tools:
                kwargs["tools"] = delegated_tools
                kwargs["tool_choice"] = "auto"
            kwargs, cache_metadata = self._apply_prompt_cache(
                kwargs,
                workflow_stage="team_delegate",
                tools=delegated_tools,
            )
            delegated_breakdown = build_prompt_breakdown(
                messages,
                delegated_tools,
                current_user_message=prompt + inbox_context,
                model=model,
                provider=getattr(self, "_provider", ""),
                iteration=_delegated_iteration + 1,
                activation_kind="team_delegate",
                chars_per_token=self._CHARS_PER_TOKEN,
            )
            delegated_breakdown.update({
                "prompt_cache_enabled": cache_metadata["enabled"],
                "prompt_cache_mode": cache_metadata["mode"],
                "prompt_cache_key": cache_metadata["cache_key"],
                "prompt_cache_retention": cache_metadata["retention"],
                "prompt_cache_scope_isolated": cache_metadata["scope_isolated"],
            })
            delegated_audit = self._new_model_audit("team_delegate", model=model)
            try:
                response = _model_call(kwargs, delegated_audit)
            except Exception as exc:
                delegated_audit.fail(exc)
                raise
            delegated_usage = getattr(response, "usage", None)
            delegated_audit.succeed(delegated_usage) if delegated_usage is not None else delegated_audit.missing_usage()
            _capture_usage(response)
            usage_recorder = getattr(self, "_usage_recorder", None)
            if usage_recorder is not None:
                finalized = finalize_prompt_breakdown(
                    delegated_breakdown, delegated_usage,
                )
                usage_recorder(
                    finalized["actual_prompt_tokens"],
                    finalized["actual_completion_tokens"],
                    breakdown=finalized,
                    cached_input_tokens=finalized["cached_input_tokens"],
                    cache_write_tokens=finalized["cache_write_tokens"],
                    update_last_prompt=False,
                )
            _checkpoint()
            msg = response.choices[0].message
            last_content = getattr(msg, "content", None) or ""
            tool_calls = list(getattr(msg, "tool_calls", None) or [])
            if not tool_calls:
                candidate = _with_tool_footer(last_content)
                if not candidate and not empty_response_retry_used:
                    empty_response_retry_used = True
                    messages.append({
                        "role": "user",
                        "content": (
                            "上一条响应没有可交付正文。不要调用工具；请仅基于已提供材料，"
                            "立即输出该节点要求的最终 Markdown 内容。"
                        ),
                    })
                    continue
                if used_tools and not json_only and _delegated_result_invalid_reason(candidate, tool_events):
                    break
                usage_summary["tool_calls"] = len(used_tools)
                return {"content": candidate, "tool_events": tool_events, "usage": usage_summary}
            runnable_calls = tool_calls[:4]
            if max_tool_calls is not None:
                remaining = max(0, int(max_tool_calls) - len(used_tools))
                if remaining <= 0:
                    break
                runnable_calls = runnable_calls[:remaining]
            assistant_msg = {"role": "assistant", "content": last_content, "tool_calls": []}
            parsed_calls = []
            for index, call in enumerate(runnable_calls):
                fn = getattr(call, "function", None)
                tool_name = str(getattr(fn, "name", "") or "")
                raw_args = getattr(fn, "arguments", "{}") or "{}"
                tool_args, decode_error = _decode_tool_call_args(tool_name, raw_args)
                safe_args = json.dumps(tool_args, ensure_ascii=False)
                call_id = str(getattr(call, "id", "") or f"delegate_call_{index}")
                assistant_msg["tool_calls"].append({
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": safe_args},
                })
                parsed_calls.append((call_id, tool_name, tool_args, decode_error))
            messages.append(assistant_msg)
            for call_id, tool_name, tool_args, decode_error in parsed_calls:
                _checkpoint()
                started = time.perf_counter()
                created_at = time.strftime("%Y-%m-%dT%H:%M:%S")
                error, hook_events, hook_prompts = "", [], []
                try:
                    self._authorize_tool(tool_name, tool_args)
                    if decode_error:
                        raise ValueError(decode_error)
                    authorization = self._workspace_path_authorization()
                    validation = _validate_tool_args(
                        tool_name, tool_args,
                        allowed_roots=self._sql_fallback_roots(),
                        workspace_authorization=authorization,
                    )
                    if validation:
                        raise ValueError(validation)
                    hook_events, hook_prompts = self._run_hook_event(
                        "tool_call", tool_name=tool_name, tool_args=dict(tool_args),
                    )
                    if self._hook_engine:
                        rejected = self._hook_engine.run_pre_tool_hooks(self._hook_tool_context("pre_tool_use", tool_name, tool_args))
                        hook_events.extend(item.to_event() for item in self._hook_engine.drain_notifications())
                        hook_prompts.extend(self._drain_hook_prompt_messages())
                        if rejected:
                            raise ToolAuthorizationError(tool_name, "hook_rejected", str(rejected.reason or "Tool rejected by hook"))
                    tool_text = self._execute_delegated_tool(
                        tool_name, tool_args, allowed_tools=delegated_allowed_tools,
                        allow_write_tools=allow_write_tools,
                    )
                except ExecutionStopped:
                    raise
                except Exception as exc:
                    tool_text = f"ERROR: {exc}"
                    error = getattr(exc, "code", "argument_error" if isinstance(exc, ValueError) else "tool_error")
                _checkpoint()
                elapsed = max(0.0, time.perf_counter() - started)
                persisted = []
                if not error and not classify_tool_error(tool_text, tool_name) and self._session_id:
                    _, artifact, _ = persist_large_tool_result(
                        self._session_id, tool_name, tool_text, runtime=self._workspace_runtime(), force=True,
                    )
                    if artifact is not None:
                        persisted.append(artifact)
                _checkpoint()
                envelope = self._make_execution_tool_result(
                    tool_name, tool_text, ok=False if error else None, error=error, artifacts=persisted,
                    session_id=self._session_id, runtime=self._workspace_runtime(), args=tool_args,
                    debug={"elapsed_seconds": round(elapsed, 3)},
                )
                notifications, prompts = self._run_post_tool_hooks(tool_name, tool_args, envelope)
                hook_events.extend(notifications)
                hook_prompts.extend(prompts)
                used_tools.append(tool_name)
                tool_events.append({
                    "tool": tool_name, "args": tool_args,
                    "result": envelope.to_model_text()[:2000],
                    "status": "ok" if envelope.ok else "error", "ok": envelope.ok,
                    "error": envelope.error, "elapsed_seconds": round(elapsed, 3), "created_at": created_at,
                    "envelope": envelope.to_dict(), "artifacts": envelope.artifacts,
                    "evidence": collect_evidence_references(envelope.to_dict()), "hook_events": hook_events,
                })
                messages.append({"role": "tool", "tool_call_id": call_id, "content": envelope.to_model_text()})
                hook_message = self._hook_prompt_system_message(hook_prompts)
                if hook_message:
                    messages.append(hook_message)
                delegated_tools = _scope_tool_result_reader(self._delegated_tool_schemas(
                    allowed_tools=delegated_allowed_tools, allow_write_tools=allow_write_tools,
                ), self._turn_state()["grants"])
                _checkpoint()
            if max_tool_calls is not None and len(used_tools) >= int(max_tool_calls):
                break
        final_content = ""
        if used_tools:
            final_messages = messages + [{
                "role": "user",
                "content": (
                    (QUALITY_REVIEW_INSTRUCTION + "\n" if quality_review else "Return raw valid JSON only.\n" if json_only else "")
                    + "工具轮数已经用完。不要再调用任何工具，不要输出 <think>。"
                    "请只基于上面的工具结果，直接输出该成员给 Leader 的最终 Markdown 结论："
                    "包括关键发现、数据依据、风险/限制、可执行建议。"
                    "如果数据不足，请明确说明不足，而不是继续请求查询。"
                ),
            }]
            final_kwargs = {
                "model": model,
                "messages": final_messages,
                "stream": False,
                "temperature": 0.1,
                "max_tokens": output_tokens,
            }
            final_kwargs, _final_cache_metadata = self._apply_prompt_cache(
                final_kwargs,
                workflow_stage="team_delegate_final",
                tools=[],
            )
            final_audit = self._new_model_audit("team_delegate_final", model=model)
            response = None
            _checkpoint()
            try:
                response = _model_call(final_kwargs, final_audit)
            except ExecutionStopped:
                raise
            except Exception as exc:
                final_audit.fail(exc)
                log.warning("[team] delegated final synthesis failed: %s", exc)
            if response is not None:
                final_usage = getattr(response, "usage", None)
                final_audit.succeed(final_usage) if final_usage is not None else final_audit.missing_usage()
                _capture_usage(response)
                usage_recorder = getattr(self, "_usage_recorder", None)
                if usage_recorder is not None:
                    breakdown = finalize_prompt_breakdown(build_prompt_breakdown(
                        final_messages, [], current_user_message=prompt + inbox_context,
                        model=model, provider=getattr(self, "_provider", ""),
                        activation_kind="team_delegate_final", chars_per_token=self._CHARS_PER_TOKEN,
                    ), final_usage)
                    usage_recorder(
                        breakdown["actual_prompt_tokens"], breakdown["actual_completion_tokens"],
                        breakdown=breakdown, cached_input_tokens=breakdown["cached_input_tokens"],
                        cache_write_tokens=breakdown["cache_write_tokens"], update_last_prompt=False,
                    )
                final_content = _visible_text(getattr(response.choices[0].message, "content", "") or "")
            _checkpoint()
        if not final_content:
            final_content = (
                "成员工具调用已达到上限，未能生成完整最终总结。"
                "请 Leader 根据下方工具调用流程中的结果进行汇总。"
            )
        usage_summary["tool_calls"] = len(used_tools)
        return {"content": _with_tool_footer(final_content), "tool_events": tool_events, "usage": usage_summary}

    @staticmethod
    def _quality_reviewer_execution_member(member):
        """The server review assignment includes bounded evidence replay."""
        member = dict(member)
        profile = dict(member.get("profile") or {})
        if profile.get("allowed_tools"):
            profile["allowed_tools"] = list(dict.fromkeys([*profile["allowed_tools"], "read_tool_result"]))
        member["profile"] = profile
        return member

    def _begin_member_execution(self, store, team, member, **kwargs):
        self._execution_checkpoint()
        return store.begin_member_turn(
            team, member, execution_context=self._current_execution(), **kwargs,
        )

    def _complete_member_execution(self, store, team, member, content, *, turn=None, **kwargs):
        if kwargs.get("ok", True):
            self._execution_checkpoint()
        turn = turn or {}
        return store.complete_member_turn(
            team, member, content,
            execution_context=turn.get("_execution_context"), attempt_id=turn.get("_execution_attempt_id", ""),
            **kwargs,
        )

    def _delegate_member_task(self, args: dict):
        """Run a constructed session agent through the same bounded executor."""
        from agent.teams.a2a import task_state

        self._authorize_tool("agent_delegate", args)
        team_name = str(args.get("team_name") or "default")
        member_name = str(args.get("member_name") or "analyst")
        prompt = str(args.get("prompt") or "").strip()
        if not prompt or len(prompt) > 20_000:
            raise ValueError("agent_delegate requires a prompt of 1-20000 characters")
        store = WorkspaceTeamStore(self._session_id, workspace_id=self._workspace_id)
        constructed = store.create_agent(
            member_name, team_name=team_name, role=str(args.get("role") or "analyst"),
            instructions=str(args.get("instructions") or ""), profile=str(args.get("profile") or "inherit"),
        )
        team_name, member_name = constructed["team"], constructed["member"]["name"]
        if not constructed["reused"]:
            yield {"type": "team_event", "event": "agent_created", "team": team_name, "member": member_name}
        # A single call is persisted before execution, just like HTTP SendMessage.
        from agent.teams.a2a import text_message
        task, _created = store.submit_task(team_name, member_name, text_message(prompt))
        turn = self._begin_member_execution(store, team_name, member_name, task_id=task["id"])
        inbox = turn.get("inbox", [])
        inbox_context = "\n\n[Unread team mailbox]\n" + "\n".join(
            f"- From {message.get('sender', '')}: {message.get('message', '')}" for message in inbox
        ) if inbox else ""
        hook_events, _prompts = self._run_hook_event(
            "subagent_start", tool_name="agent_delegate", tool_args=dict(args), message=prompt[:1000],
        )
        yield from hook_events
        yield {
            "type": "team_event", "event": "member_started", "team": team_name,
            "member": member_name, "description": args.get("description", ""), "task": task,
        }
        tool_events, evidence = [], {}
        try:
            delegated = self._run_delegated_llm(
                member=turn["member"], prompt=prompt, inbox_context=inbox_context,
                timeout_seconds=self.DELEGATED_TIMEOUT_SECONDS, max_tokens=2000,
                max_tool_calls=self.TEAM_MEMBER_MAX_TOOL_CALLS,
                execution_context=turn.get("_execution_context"),
            )
            evidence = self._accept_delegated_evidence(delegated)
            content = str(delegated.get("content") or "")
            tool_events = delegated.get("tool_events", [])
            error = _delegated_result_invalid_reason(content, tool_events)
            completion = self._complete_member_execution(
                store, team_name, member_name, content, ok=not error, turn=turn, evidence=evidence,
                tool_events=tool_events, task_id=task["id"],
            )
        except ExecutionDeadlineExceeded as exc:
            # Only abort the parent turn if the parent context itself expired or
            # was canceled. A child-only timeout degrades to a failed tool result
            # so the parent LLM can synthesize its answer cleanly.
            self._execution_checkpoint()
            error = f"delegated_timeout: 子任务超过 {self.DELEGATED_TIMEOUT_SECONDS}s 超时，已返回主流程降级处理 ({exc})"
            content = ""
            log.warning("[team] delegated task timed out (parent alive): member=%s err=%s", member_name, exc)
            completion = self._complete_member_execution(
                store, team_name, member_name, error, ok=False, turn=turn, evidence=evidence, tool_events=tool_events, task_id=task["id"],
            )
        except ExecutionStopped:
            self._complete_member_execution(store, team_name, member_name, "Execution stopped", ok=False, turn=turn, task_id=task["id"])
            raise
        except Exception as exc:
            error = str(exc)
            content = ""
            completion = self._complete_member_execution(
                store, team_name, member_name, error, ok=False, turn=turn, evidence=evidence, tool_events=tool_events, task_id=task["id"],
            )
        state = task_state(completion["task"])
        yield {
            "type": "team_event", "event": "member_idle" if state == "completed" else "member_failed",
            "team": team_name, "member": member_name, "message": completion.get("message", {}),
            "task": completion["task"],
        }
        review_result = None
        if state == "completed" and member_name != "质量复核员":
            reviewer = store.ensure_quality_reviewer(team_name)
            reviewer_name = reviewer["name"]
            review_prompt = QUALITY_REVIEW_INSTRUCTION + "\n\n" + json.dumps({
                "prompt": prompt, "member": member_name, "result": content,
                "evidence": evidence,
                "read_instruction": "Read supplied ec_/tr_ references with read_tool_result; use lineage/sql/result sections and page incomplete material. Final member prose is not independent data evidence.",
            }, ensure_ascii=False)
            review_turn = None
            try:
                store.send_message(
                    team_name, reviewer_name, review_prompt, sender="leader", read=True,
                    queue=False, message_type="quality_review_assignment",
                )
                review_turn = self._begin_member_execution(store, team_name, reviewer_name)
                yield {"type": "team_event", "event": "quality_review_started", "team": team_name, "member": reviewer_name}
                review = self._run_delegated_llm(
                    member=self._quality_reviewer_execution_member(review_turn["member"]), prompt=review_prompt,
                    timeout_seconds=self.DELEGATED_TIMEOUT_SECONDS, max_tokens=1800,
                    max_tool_calls=self.TEAM_MEMBER_MAX_TOOL_CALLS,
                    execution_context=review_turn.get("_execution_context"), quality_review=True,
                )
                review_content = str(review.get("content") or "")
                review_events = review.get("tool_events", [])
                review_evidence = self._accept_delegated_evidence(review)
                decision, blocking = _quality_review_decision(review_content, evidence)
                review_completion = self._complete_member_execution(
                    store, team_name, reviewer_name, review_content, ok=not blocking,
                    turn=review_turn, evidence=review_evidence, quality_review=decision,
                    tool_events=review_events, task_id=review_turn["task"]["id"],
                )
                review_result = {
                    "member": reviewer_name, "status": "needs_review" if blocking else "idle",
                    "blocking_review": bool(blocking), "error": blocking, "result": review_content,
                    "task": review_completion["task"], "decision": decision, "evidence": review_evidence,
                }
                yield {
                    "type": "team_event", "event": "quality_review_completed", "team": team_name,
                    "member": reviewer_name, "message": review_completion.get("message", {}),
                }
            except ExecutionDeadlineExceeded as exc:
                self._execution_checkpoint()
                log.warning("[team] quality review timed out (parent alive): member=%s err=%s", reviewer_name, exc)
                if review_turn is not None:
                    self._complete_member_execution(
                        store, team_name, reviewer_name, f"delegated_timeout: {exc}", ok=False, turn=review_turn, task_id=review_turn["task"]["id"],
                    )
                review_result = {"member": reviewer_name, "status": "failed", "blocking_review": True, "error": f"delegated_timeout: {exc}"}
            except ExecutionStopped:
                if review_turn is not None:
                    self._complete_member_execution(store, team_name, reviewer_name, "Execution stopped", ok=False, turn=review_turn, task_id=review_turn["task"]["id"])
                raise
            except Exception as exc:
                if review_turn is not None:
                    self._complete_member_execution(
                        store, team_name, reviewer_name, str(exc), ok=False, turn=review_turn, task_id=review_turn["task"]["id"],
                    )
                review_result = {"member": reviewer_name, "status": "failed", "blocking_review": True, "error": str(exc)}
        result = {
            "team": team_name, "member": member_name,
            "status": "needs_review" if review_result and review_result.get("blocking_review") else state,
            "error": error, "result": content if state == "completed" else "",
            "consumed_messages": len(inbox), "tool_count": len(tool_events),
            "quality_review": review_result, "evidence": evidence, "delivered_to": "leader", "task": completion["task"],
        }
        hook_events, _prompts = self._run_hook_event(
            "subagent_stop", tool_name="agent_delegate", tool_args=dict(args), message=str(result)[:1000],
        )
        yield from hook_events
        return result

    def _delegated_tool_schemas(
        self,
        *,
        allowed_tools: frozenset[str] | set[str] | None = None,
        allow_write_tools: bool = False,
    ) -> list[dict]:
        from agent.teams.profiles import DELEGATED_READ_TOOLS

        allowed = (set(DELEGATED_READ_TOOLS) | {"read_tool_result"}) - self._denied_workspace_tools()
        if allow_write_tools:
            allowed.add("clean_data")
        schemas = [
            schema for schema in AGENT_TOOLS
            if ((schema.get("function") or {}).get("name") or "") in allowed
        ]
        if not self._knowledge_allowed_this_turn:
            schemas = [
                schema for schema in schemas
                if ((schema.get("function") or {}).get("name") or "")
                != "query_knowledge"
            ]
        if allowed_tools is not None:
            schemas = [
                schema for schema in schemas
                if ((schema.get("function") or {}).get("name") or "")
                in allowed_tools
            ]
        return schemas

    def _execute_delegated_tool(
        self,
        name: str,
        args: dict,
        *,
        allowed_tools: frozenset[str] | set[str] | None = None,
        allow_write_tools: bool = False,
    ) -> str:
        from agent.teams.profiles import DELEGATED_READ_TOOLS

        ceiling = set(DELEGATED_READ_TOOLS) | {"read_tool_result"}
        if allow_write_tools:
            ceiling.add("clean_data")
        if allowed_tools is not None:
            ceiling.intersection_update(allowed_tools)
        policy = self._invocation_policy().child(allowed_tools=frozenset(ceiling), read_only=not allow_write_tools)
        try:
            self._authorize_tool(name, args, policy=policy)
        except ToolAuthorizationError as exc:
            return f"ERROR: Unauthorized {'read-only ' if not allow_write_tools else ''}delegated tool [{name}]: {exc}"
        authorization = self._workspace_path_authorization()
        validation = _validate_tool_args(
            name, args, allowed_roots=self._sql_fallback_roots(),
            workspace_authorization=authorization,
        )
        if validation:
            raise ValueError(validation)
        try:
            if name == "read_tool_result":
                return self._read_controlled_result(args)
            if name == "workspace_status":
                return self._tool_workspace_status()
            if name.startswith("workspace_"):
                ws_tools = self._workspace_files()
                if name == "workspace_glob":
                    return json.dumps(ws_tools.glob(
                        args.get("pattern", "**/*"),
                        args.get("path", ""),
                        args.get("max_results", 20),
                        args.get("cursor", 0),
                    ), ensure_ascii=False)
                if name == "workspace_grep":
                    return json.dumps(ws_tools.grep(
                        args.get("pattern", ""),
                        args.get("path", "."),
                        args.get("include", "*"),
                        args.get("max_results", 20),
                    ), ensure_ascii=False)
                if name == "workspace_read_file":
                    return json.dumps(ws_tools.read_file(
                        args.get("file_path", ""),
                        args.get("offset", 0),
                        args.get("limit", 120),
                        args.get("sheet_name", ""),
                    ), ensure_ascii=False)
            if name == "get_schema":
                return self._tool_get_schema()
            if name == "get_table_detail":
                return self._tool_get_table_detail(args.get("table_name", ""), table_names=args.get("table_names"))
            if name == "query_data":
                sql = str(args.get("sql") or "")
                # A grant for clean_data never permits writes through query_data.
                # Read-only delegates were already checked by tool authorization.
                if allow_write_tools:
                    from infrastructure.duckdb_policy import validate_read_only_duckdb_query
                    validate_read_only_duckdb_query(sql)
                return self._tool_query_data(sql)
            if name == "query_knowledge":
                if not self._knowledge_allowed_this_turn:
                    return "Knowledge lookup is not allowed for this request."
                return self._tool_query_knowledge(args.get("question", ""), definition_ref=args.get("definition_ref"))
            if name == "memory_read":
                return read_memory(
                    args.get("name", ""), user_id=self._user_id,
                    workspace_id=self._workspace_id,
                )
            if name == "select_chart":
                return self._tool_select_chart(
                    args.get("user_intent", ""),
                    args.get("available_columns", []),
                )
            if name == "profile_data":
                return json.dumps(self._tool_profile_data(
                    args.get("table_name", ""),
                    args.get("columns"),
                ), ensure_ascii=False)
            if name == "clean_data":
                if not allow_write_tools:
                    return "Unauthorized delegated write tool: clean_data"
                return self._tool_clean_data(
                    operation=args.get("operation", ""),
                    table_name=args.get("table_name", ""),
                    columns=args.get("columns"),
                    fill_method=args.get("fill_method", "mean"),
                    lower_pct=float(args.get("lower_pct", 1)),
                    upper_pct=float(args.get("upper_pct", 99)),
                    trim_column=args.get("trim_column", ""),
                    min_val=args.get("min_val"),
                    max_val=args.get("max_val"),
                    # A Workflow approval authorizes a derived result only.
                    # Do not let a model-supplied parameter replace a source
                    # table (or choose a different persistent destination).
                    output_table="cleaned_data",
                )
            return f"ERROR: Unsupported delegated tool: {name}"
        except ExecutionStopped:
            raise
        except Exception as exc:
            return f"ERROR: Delegated tool error [{name}]: {exc}"

    def _tt(self, zh: str, en: str) -> str:
        """Pick a user-facing string in the UI language (A7 i18n)."""
        return en if getattr(self, "_ui_lang", "zh") == "en" else zh

    def _workspace_runtime(self):
        """Resolve only the runtime frozen for this Agent turn (C5)."""
        workspace_id = getattr(self, "_workspace_id", "")
        if not workspace_id or not getattr(self, "_local_execution_allowed", False):
            return None
        return workspace_manager.get_by_workspace(workspace_id)

    def _workspace_path_authorization(self):
        """Return the SQL sandbox capability for this Agent's fixed Workspace."""
        if not getattr(self, "_local_execution_allowed", False):
            return None
        return workspace_manager.path_authorization(self._workspace_id)

    def _sql_fallback_roots(self):
        # None opts into the legacy local uploads/Information defaults. Only
        # an authorized, unmounted local turn may use those defaults.
        return None if getattr(self, "_local_execution_allowed", False) and not self._workspace_id else []

    def _run_as_job(self, fn, job_type: str, label: str = ""):
        """Submit ``fn(ctx)`` and bridge its persisted events into Agent output.

        B2-B4 call this helper after their payload/module-level worker functions
        are introduced. Keeping the bridge here preserves the current
        tool-call -> result -> continued reasoning flow without letting workers
        touch the LLM client or SSE generator.
        """
        if self._job_runner is None:
            raise RuntimeError("JobRunner is not available for this session")
        import threading

        parent = self._current_execution()
        context = parent.child() if parent is not None else ExecutionContext()
        copied = copy_context()
        entered = threading.Event()

        def worker(job_context):
            entered.set()
            def execute():
                # Preserve the worker's existing cooperative Job cancellation.
                job_context.check_canceled()
                result = fn(job_context)
                if not (isinstance(result, dict) and result.get("result_committed") is True):
                    job_context.check_canceled()
                return result
            return copied.run(self._run_execution_worker, context, execute)

        try:
            jid = self._job_runner.create(worker, job_type=job_type, label=label)
        except BaseException:
            context.acknowledge_exit()
            raise
        # A queued Job may be canceled before its worker wrapper starts. A
        # running wrapper owns its child until the real worker finally returns.
        self._job_runner.add_terminal_listener(
            jid, lambda _job: context.acknowledge_exit() if not entered.is_set() else None,
        )
        self._active_job_id = jid
        self._job_start_ts = time.monotonic()
        try:
            for event in self._job_runner.iter_events(jid):
                self._execution_checkpoint()
                yield event
            self._execution_checkpoint()
            job = self._job_runner.get_status(jid)
            if job is None:
                raise RuntimeError(f"job disappeared: {jid}")
            return job
        finally:
            if not context.exit_acknowledged:
                context.cancel("Job event bridge closed")
            current = self._job_runner.get_status(jid)
            if current is not None:
                from data.jobs_store import _TERMINAL
                if current["status"] not in _TERMINAL:
                    self._job_runner.cancel(jid)
            self._active_job_id = ""
            self._job_start_ts = 0.0
            # Reset the wall-clock guard after a job finishes so that
            # long-running analyses (e.g. decision trees) do not trip the
            # idle-loop timeout on the very next iteration.
            _reset_run_start = getattr(self, "_reset_run_start", None)
            if _reset_run_start:
                _reset_run_start()

    # ── Context helpers ───────────────────────────────────────────────────────

    @staticmethod
    def _estimate_tokens(text: str) -> int:
        return max(1, int(len(text) / BusinessAgent._CHARS_PER_TOKEN))

    def _estimate_messages_tokens(self, messages: List[Dict]) -> int:
        total = 0
        for m in messages:
            content = m.get("content") or ""
            if isinstance(content, list):
                content = " ".join(str(c) for c in content)
            total += self._estimate_tokens(str(content))
            # tool_calls entries add overhead
            if m.get("tool_calls"):
                total += self._estimate_tokens(json.dumps(m["tool_calls"]))
        return total

    def _hard_prune(
        self, system_msgs: List[Dict], history: List[Dict], extra_msgs: List[Dict], context_window: int
    ) -> List[Dict]:
        """Hard truncation safety net: drop oldest messages until tokens fit.

        Two protections beyond a naive pop(0):
          1. A compaction summary message (tagged ``_compaction_summary``) is
             never dropped — it IS the compressed earlier context.
          2. After pruning, the surviving head is never an orphan ``role: tool``
             message; OpenAI requires every tool message to follow the
             assistant message that holds its tool_calls.
        """
        budget = context_window - self._context_reserve()
        fixed_tokens = self._estimate_messages_tokens(system_msgs + extra_msgs)
        available = budget - fixed_tokens

        pruned = list(history)
        before = len(pruned)

        # Pin a leading compaction-summary message so it survives pruning.
        pinned: List[Dict] = []
        if pruned and pruned[0].get("_compaction_summary"):
            pinned = [pruned.pop(0)]

        def _fits() -> bool:
            return self._estimate_messages_tokens(pinned + pruned) <= available

        while pruned and not _fits():
            pruned.pop(0)
            # Don't leave the head as an orphan tool message.
            while pruned and pruned[0].get("role") == "tool":
                pruned.pop(0)

        result = pinned + pruned
        if len(result) < before:
            log.info(
                "[context] hard-pruned %d→%d turns (budget=%d tokens)",
                before, len(result), available,
            )
        return result

    def _get_context_window(self) -> int:
        """Context window for the current model.

        Priority:
          1. User-configured value (cfg.context_window, set in 「模型设置」).
             This is the recommended path — it matches the frontend context bar
             exactly and requires no inference from the model name.
          2. Market-standard 1M fallback.

        Recommendation: always fill in the context window field when adding a
        custom model, so compaction triggers at the correct threshold.
        """
        if self._configured_context_window:
            return self._configured_context_window
        return DEFAULT_CONTEXT_WINDOW

    def _adaptive_thinking_budget(self, remaining_tokens: int) -> int:
        """Scale thinking budget so it never exceeds ~40% of what's left."""
        cap = int(remaining_tokens * 0.4)
        return max(1000, min(self.thinking_budget, cap))

    def set_data_source(self, source):
        self.data_source = source
        self._schema_cache = None

    def _tool_workspace_status(self) -> str:
        """Return a bounded summary of system roots and optional user workdir."""
        try:
            runtime = self._workspace_runtime()
            result = {
                "system_workspace": self._workspace_files().system_status(),
                "user_workspace": {"mounted": runtime is not None},
                "usage": (
                    "When a user workspace is mounted, omit path (or use workspace://user) to search it first. "
                    "Use explicit path uploads, outputs, or mcp only when the user refers to those roots; "
                    "then use workspace_grep or workspace_read_file only for relevant files."
                ),
            }
            if runtime is not None:
                files = runtime.list_data_files(max_files=5)
                result["user_workspace"] = {
                    "mounted": True,
                    "uri": "workspace://user",
                    "workdir": str(runtime.workdir),
                    "artifacts_dir": str(runtime.artifacts_dir),
                    "recent_data_files": files,
                    "recent_files_truncated": len(files) >= 5,
                    "data_source_state": "mounted files are already registered as tables",
                }
            return json.dumps(result, ensure_ascii=False)
        except Exception as e:
            log.warning("[agent] workspace_status failed: %s", e)
            return f"Unable to check workspace status: {e}"

    def _get_skill_def(self, name: str) -> SkillDef | None:
        runtime = self._workspace_runtime()
        loader = SkillLoader(
            workspace_dir=(runtime.workdir / ".baa" / "skills") if runtime else None,
            user_id=getattr(self, "_user_id", ""),
        )
        skill = loader.load_all().get(name)
        if skill is not None:
            return skill
        from agent.workflows.skills import get_session_workflow_skill
        return get_session_workflow_skill(self._session_id, name)

    # ── Agent loop ────────────────────────────────────────────────────────────

    @_execution_bound_turn
    def run(
        self,
        user_message: str,
        history: List[Dict],
        command: str = "",
        activation: ActivationContext | None = None,
        active_skill: SkillDef | None = None,
        active_command: CommandDef | None = None,
        last_reasoning: str = "",
        last_prompt_tokens: int = 0,
        ppt_title: str = "",
        ppt_slides: Optional[List] = None,
        excel_tables: Optional[List] = None,
        excel_filename: str = "",
        report_title: str = "",
        report_sections: Optional[List] = None,
        dashboard_name: str = "",
        dashboard_widgets: Optional[List] = None,
        temp_prompt: str = "",
        data_context: Optional[Dict] = None,
        recovery_context: str = "",
        team_context: str = "",
        teams_enabled: bool = False,
        auto_match_skill: bool = True,
        memory_enabled: bool = True,
        discovered_tools: list[str] | tuple[str, ...] | frozenset[str] | set[str] | None = None,
        discovered_mcp_tools: list[str] | tuple[str, ...] | None = None,
        mcp_catalog_version_seen: str = "",
        tool_result_artifacts: list[dict] | None = None,
        lang: str = "zh",
        sql_contract_request: str | None = None,
        query_finish_deadline: float | None = None,
    ) -> Iterator[Dict]:
        """
        Yields event dicts consumed by the Flask SSE stream:
          {"type": "tool_start",    "tool": str, "display": str}
          {"type": "text_delta",    "content": str}
          {"type": "reasoning_delta","content": str}
          {"type": "chart_html",    "html": str}
          {"type": "text",          "content": str}
          {"type": "ppt_outline",   "title": str, "slides": list, "markdown": str}
          {"type": "excel_outline", "tables": list, "filename": str, "markdown": str}
          {"type": "report_outline","title": str, "sections": list, "markdown": str}
          {"type": "dashboard_outline","name": str, "widgets": list, "markdown": str}
          {"type": "usage",         ...}
          {"type": "reasoning",     "content": str}
          {"type": "done"}
          {"type": "error",         "message": str}
        """
        if activation is None:
            legacy = (command or "").strip()
            activation = ActivationContext(
                internal_action=legacy if legacy in INTERNAL_ACTIONS else "",
                command_name=legacy if legacy and legacy not in INTERNAL_ACTIONS else "",
            )
        if active_skill is not None and active_skill.name != activation.skill_name:
            raise ValueError("active Skill does not match activation context")
        if active_command is not None and active_command.name != activation.command_name:
            raise ValueError("active Command does not match activation context")

        command_name = activation.command_name
        action_name = activation.internal_action
        # UI language for user-facing timeline labels / activity messages.
        self._ui_lang = "en" if str(lang or "zh").lower() == "en" else "zh"
        self._turn_state()["question"] = user_message
        # Existing guarded business-flow branches use one policy token. It is
        # derived from typed activation rather than accepting a mixed namespace.
        command = command_name or action_name
        log.info(
            "[run] activation=%s:%r  message_chars=%d  model=%s  auto_match_skill=%s",
            activation.kind, activation.name or "(none)", len(user_message), self.model,
            auto_match_skill,
        )

        _CURRENT_INVOCATION_POLICY.set((id(self), self._build_invocation_policy(
            activation=activation, user_message=user_message,
            discovered_tools=discovered_tools, teams_enabled=teams_enabled,
        )))

        # Explicit Workflow creation is deterministic. Letting the model choose
        # tools here can turn a requested definition into an ad-hoc analysis.
        if activation.kind == "none":
            from agent.tools.workflow import (
                execute_workflow_tool,
                parse_workflow_create_request,
            )

            workflow_args = parse_workflow_create_request(user_message)
            if workflow_args is not None:
                tool_name = "workflow_create"
                started = time.monotonic()
                yield {
                    "type": "tool_start",
                    "tool": tool_name,
                    "display": f"{self._tt('创建 Workflow', 'Create Workflow')}: {workflow_args['name']}",
                }
                try:
                    self._authorize_tool(tool_name, workflow_args)
                    tool_result = execute_workflow_tool(
                        tool_name, self._session_id, workflow_args,
                    )
                    self._execution_checkpoint()
                    envelope = self._make_execution_tool_result(
                        tool_name,
                        tool_result,
                        debug={
                            "elapsed_seconds": round(time.monotonic() - started, 3),
                            "args_preview": workflow_args,
                        },
                        session_id=self._session_id,
                        runtime=self._workspace_runtime(),
                        args=workflow_args,
                    )
                    yield {
                        "type": "tool_audit",
                        "tool": tool_name,
                        "ok": envelope.ok,
                        "error": envelope.error,
                        "summary": envelope.summary,
                        "content": str(envelope.data),
                        "sources": envelope.sources,
                        "artifacts": envelope.artifacts,
                        "elapsed_seconds": envelope.debug.get("elapsed_seconds"),
                        "args_preview": envelope.debug.get("args_preview", {}),
                        "recovery": {},
                    }
                    workflow = tool_result["workflow"]
                    version = tool_result["version"]
                    routing_advice = tool_result.get("routing_advice") or {}
                    recommendation = routing_advice.get("recommendation") or {}
                    budget = recommendation.get("budget") or {}
                    yield {
                        "type": "text",
                        "content": (
                            f"已创建并发布 Workflow「{workflow['name']}」。\n\n"
                            f"运行模式：`{workflow['mode']}`  \n"
                            f"版本：`v{version['version_number']}`  \n"
                            f"建议复杂度：`{routing_advice.get('complexity', 'L')}`"
                            f"（{recommendation.get('execution', 'explicit_workflow')}；"
                            f"建议总 Token 上限 {budget.get('max_total_tokens', '-')}，未自动应用）\n\n"
                            "可在「团队 → Workflow」中查看 DAG，或继续说“启动刚创建的 workflow”。"
                        ),
                    }
                except Exception as exc:
                    yield {
                        "type": "error",
                        "message": f"Workflow 创建失败: {exc}",
                    }
                yield {"type": "tool_end", "tool": tool_name}
                yield {"type": "done"}
                return

        # ── Confirm fast-paths: bypass LLM entirely ───────────────────────────
        if command == "ppt_confirm":
            slides = ppt_slides or []
            yield {"type": "tool_start", "tool": "generate_ppt",
                   "display": f"{self._tt('生成 PPT', 'Generate PPT')}: {ppt_title} ({len(slides)} {self._tt('张', 'slides')})..."}
            try:
                self._authorize_tool("generate_ppt", {"title": ppt_title, "slides": slides})
                result = yield from self._tool_generate_ppt_with_jobs(
                    title=ppt_title, slides=slides, filename="",
                )
            except Exception as exc:
                yield {"type": "error", "message": f"PPT 生成失败: {exc}"}
                yield {"type": "done"}
                return
            yield {"type": "text", "content": result}
            yield {"type": "done"}
            return

        if command == "excel_confirm":
            tables = excel_tables or ["*"]
            yield {"type": "tool_start", "tool": "export_excel",
                   "display": f"{self._tt('导出 Excel', 'Export Excel')} → {', '.join(tables)[:50]}..."}
            try:
                self._authorize_tool("export_excel", {"tables": tables, "filename": excel_filename})
                result = yield from self._tool_export_excel_with_jobs(
                    tables=tables, filename=excel_filename,
                )
            except Exception as exc:
                yield {"type": "error", "message": f"Excel 导出失败: {exc}"}
                yield {"type": "done"}
                return
            yield {"type": "text", "content": result}
            yield {"type": "done"}
            return

        if command == "report_confirm":
            sections = report_sections or []
            yield {"type": "tool_start", "tool": "export_report",
                   "display": f"{self._tt('生成报告', 'Generate report')}: {report_title} ({len(sections)} {self._tt('个章节', 'sections')})..."}
            try:
                self._authorize_tool("export_report", {"title": report_title, "sections": sections})
                result = yield from self._tool_export_report_with_jobs(
                    title=report_title, sections=sections,
                )
            except Exception as exc:
                yield {"type": "error", "message": f"报告生成失败: {exc}"}
                yield {"type": "done"}
                return
            yield {"type": "text", "content": result}
            yield {"type": "done"}
            return

        if command == "dashboard_confirm":
            widgets = dashboard_widgets or []
            yield {"type": "tool_start", "tool": "generate_dashboard",
                   "display": f"{self._tt('生成看板', 'Generate dashboard')}: {dashboard_name} ({len(widgets)} {self._tt('个组件', 'widgets')})..."}
            try:
                self._authorize_tool("generate_dashboard", {"name": dashboard_name, "widgets": widgets})
                result = yield from self._tool_generate_dashboard_with_jobs(
                    name=dashboard_name, widgets=widgets
                )
            except Exception as exc:
                yield {"type": "error", "message": f"看板生成失败: {exc}"}
                yield {"type": "done"}
                return
            yield {"type": "text", "content": result}
            yield {"type": "done"}
            return


        # ── Data-source connectivity check ────────────────────────────────────
        # If the agent was built with data sources but no usable schema, it means
        # the connection is broken (e.g. server restart wiped in-memory state).
        # Fail fast with a clear message instead of letting the LLM silently
        # exhaust its turns and return an empty reply.
        _has_sources = bool(self._all_sources or self.data_source)
        _has_schema  = bool(
            getattr(self, "_combined_schema", None)
            or getattr(self, "_schema_cache", None)
        )
        if _has_sources and not _has_schema:
            # One last attempt: try to get the schema right now.
            try:
                self._authorize_tool("get_schema", {})
                _live_schema = self._tool_get_schema()
            except Exception:
                _live_schema = ""
            if not _live_schema or _live_schema == "No data source connected.":
                src_names = "、".join(
                    getattr(s, "name", "未知数据源") for s in self._all_sources
                ) if self._all_sources else "已连接数据源"
                yield {
                    "type": "error",
                    "message": (
                        f"数据源「{src_names}」的连接已断开（可能由服务重启引起），"
                        "请在侧边栏重新连接数据源后再试。"
                    ),
                }
                yield {"type": "done"}
                return

        _activation_prompt = ""
        skill_activation = None
        trusted_skill_name = ""
        if command_name:
            command_def = active_command
            if command_def is None:
                command_def = CommandLoader(user_id=getattr(self, "_user_id", "")).load().get(command_name)
            if command_def is None:
                raise ValueError(f"unknown slash command: {command_name}")
            command_dispatch = CommandDispatcher(
                CommandRegistry((command_def,)),
            ).prepare_agent_turn(command_def.name, user_message)
            command_prompt = command_dispatch.prompt
            if command_prompt:
                _activation_prompt = (
                    f"[ACTIVE COMMAND: /{command_def.name}]\n{command_prompt}"
                )
        elif activation.skill_name:
            skill = active_skill or self._get_skill_def(activation.skill_name)
            if skill is None:
                raise ValueError(f"unknown analysis skill: {activation.skill_name}")
            skill_activation = SkillExecutor().activate(skill, user_message)
            # Only project-bundled Skills may unlock their audited proposal
            # tool. A workspace/user Skill with the same name cannot inherit it.
            if skill.source == "builtin":
                trusted_skill_name = skill.name
                if skill.name in {"export", "report", "ppt", "dashboard"}:
                    command = skill.name
            elif skill.source == "workflow":
                trusted_skill_name = "workflow"
            _activation_prompt = (
                f"[ACTIVE ANALYSIS SKILL: {skill.name}]\n"
                f"{skill_activation.prompt}"
            )
        _requested_tools = (
            set(skill_activation.requested_tools) if skill_activation else set()
        )
        _denied_workspace = self._denied_workspace_tools()
        _workspace_available = self._workspace_runtime() is not None
        _CURRENT_INVOCATION_POLICY.set((id(self), self._build_invocation_policy(
            activation=activation, trusted_skill=trusted_skill_name,
            skill_allowed_tools=skill_activation.requested_tools if skill_activation else None,
            user_message=user_message, discovered_tools=discovered_tools, teams_enabled=teams_enabled,
        )))
        _web = WebTableIntake(web_intent(user_message))
        _route = AcquisitionRoute(
            user_message, _web, has_sources=_has_sources,
            inspect_workspace=(not skill_activation and _workspace_available
                               and message_needs_workspace_rules(user_message)),
            enabled=not command and (not skill_activation or trusted_skill_name == "web-table"),
        )
        _ontology_relevant = self._prepare_ontology_knowledge(user_message)
        _knowledge_relevant = (
            message_needs_knowledge(user_message) or _ontology_relevant or _web.intent == "data"
        ) and (not skill_activation or "query_knowledge" in _requested_tools)
        self._knowledge_allowed_this_turn = _knowledge_relevant
        _kb_checked_this_turn = False
        _preflight_knowledge_msg: List[Dict] = []
        if _knowledge_relevant:
            _kb_checked_this_turn = True
            kb_question = user_message[:200]
            yield {
                "type": "tool_start",
                "tool": "query_knowledge",
                "display": f"{self._tt('查询知识库', 'Search knowledge base')}: {kb_question[:40]}",
                "detail": f"查询知识库: {kb_question}",
            }
            self._authorize_tool("query_knowledge", {"question": kb_question})
            kb_result, kb_refs = self._tool_query_knowledge_with_refs(kb_question)
            self._execution_checkpoint()
            yield {"type": "tool_end", "tool": "query_knowledge"}
            if kb_refs:
                yield {
                    "type": "knowledge_refs",
                    "refs": kb_refs,
                    "query": kb_question,
                }
            if (
                kb_result
                and kb_result != "No relevant knowledge found."
                and not kb_result.startswith("Knowledge base unavailable:")
            ):
                _preflight_knowledge_msg = [{
                    "role": "system",
                    "content": (
                        "[RETRIEVED BUSINESS KNOWLEDGE — TOP MATCHES]\n"
                        f"{kb_result}\n"
                        "[END RETRIEVED BUSINESS KNOWLEDGE]\n"
                        "Use only relevant entries above; do not infer omitted "
                        "knowledge or contradict canonical metric definitions."
                    ),
                }]
        _output_tool_names = {
            "propose_ppt_outline", "generate_ppt",
            "propose_report_outline", "export_report",
            "propose_excel_export", "export_excel",
            "propose_dashboard_outline", "generate_dashboard",
        }
        _prompt_context = PromptContext(
            has_data_source=_has_sources,
            source_count=len(self._all_sources),
            has_workspace=_workspace_available,
            needs_workspace="workspace_status" not in _denied_workspace and (
                bool(_requested_tools.intersection({
                    "workspace_status", "workspace_glob", "workspace_grep",
                    "workspace_read_file",
                }))
                or message_needs_workspace_rules(
                    user_message, has_workspace=_workspace_available,
                )
            ),
            teams_enabled=teams_enabled,
            activation_kind=activation.kind,
            activation_name=activation.name,
            needs_chart=(
                bool(_requested_tools.intersection({"select_chart", "generate_chart"}))
                or message_needs_chart_rules(user_message)
            ),
            needs_output=(
                bool(_requested_tools.intersection(_output_tool_names))
                or command in _PROPOSE_CMDS
            ),
            needs_hooks=(
                bool(_requested_tools.intersection({"browse_webpage", "configure_hooks"}))
                or message_needs_hooks_rules(user_message)
            ),
            needs_browser=(
                _web.intent != "offline" and (
                    bool(_requested_tools.intersection({
                        "browser_search", "browser_navigate", "browser_click",
                        "browser_fill", "browser_extract", "browser_screenshot",
                    }))
                    or message_needs_browser_rules(user_message)
                )
            ),
            needs_ingest=(
                _web.intent not in {"offline", "read"} and (
                    bool(_requested_tools.intersection({"fetch_table", "browser_extract_tables"}))
                    or message_needs_ingest_rules(user_message)
                )
            ),
            # This adds capability guidance only; no knowledge content is read.
            has_knowledge=True,
            has_unnamed_columns=schema_has_unnamed_columns(
                self._combined_schema or self._schema_cache or ""
            ),
            needs_diagram=(
                bool(_requested_tools.intersection({"display_diagram", "edit_diagram"}))
                or message_needs_diagram_rules(
                    user_message,
                    has_canvas_skill=trusted_skill_name in {
                        "business-model-canvas", "bcg-matrix", "swot-analysis",
                        "value-proposition",
                    },
                )
            ),
        )
        # RAG: build skill keyword index, retrieve top-N matching user query
        if not activation.skill_name and auto_match_skill:
            try:
                _ws_runtime = self._workspace_runtime()
                _all_skills = list(SkillLoader(
                    workspace_dir=(_ws_runtime.workdir / ".baa" / "skills")
                    if _ws_runtime else None,
                    user_id=getattr(self, "_user_id", ""),
                ).load_all().values())
                from agent.workflows.skills import session_workflow_skills
                _workflow_skills = session_workflow_skills(self._session_id)
                _all_skills.extend(
                    skill for name, skill in _workflow_skills.items()
                    if not any(existing.name == name for existing in _all_skills)
                )
                _sk_catalog = build_skill_catalog(
                    [sk.to_public_dict() for sk in _all_skills]
                )
                _matched = search_skill_catalog(
                    _sk_catalog, user_message, limit=5,
                )
                if _matched:
                    log.info(
                        "[skill_discovery] matched candidates=%s",
                        [
                            {
                                "name": item.get("name"),
                                "hybrid": item.get("hybrid_score"),
                                "vector": item.get("vector_score"),
                                "name_score": item.get("name_score"),
                            }
                            for item in _matched
                        ],
                    )
                    _catalog_lines = [
                        f"- {item['name']}: {item['description']}"
                        for item in _matched
                    ]
                    _prompt_context = replace(
                        _prompt_context, skill_catalog="\n".join(_catalog_lines)
                    )
                    yield {"type": "skill_matched", "skills": [
                        {"name": item["name"], "description": item["description"]}
                        for item in _matched
                    ]}
            except Exception as exc:
                log.warning("[skill_discovery] automatic matching failed: %s", exc)
        system = get_system_prompt(_prompt_context)
        # Only the live request can create a delivery contract. Instructions,
        # previous messages, tool output and the discovery cache are not grants.
        _delivery = None
        _delivery_keep = frozenset()
        _targets = requested_outputs(user_message) if not command and _has_sources and self._session_id else ()
        # Analysis Skills may narrow tools, but not drop the files this request asked for.
        # Output, workflow, web and non-bundled Skills keep their own delivery paths.
        if _targets and (not skill_activation or trusted_skill_name not in _NO_DELIVERY_SKILLS):
            _keep = DELIVERY_TOOLS | (frozenset({'workspace_write_file'}) & discover_tool_names_for_query(user_message))
            _ceiling = frozenset(skill_activation.requested_tools) if skill_activation else frozenset()
            _policy = self._build_invocation_policy(
                activation=activation, trusted_skill=trusted_skill_name, skill_allowed_tools=_ceiling | _keep,
                user_message=user_message, discovered_tools=discovered_tools, teams_enabled=teams_enabled,
            ) if _ceiling else None
            try:
                self._authorize_tool('verify_deliverables', policy=_policy)
                if any(not item.lower().endswith('.txt') for item in _targets):
                    self._authorize_tool('export_query_result', policy=_policy)
            except ToolAuthorizationError:
                pass
            else:
                _delivery = QueryDelivery(
                    _targets, self._session_id, self._workspace_id,
                    local_execution_allowed=self._local_execution_allowed,
                )
                _delivery_keep = _keep
                system += '\n\n' + _delivery.prompt()
        _sql_review_mode = getattr(self, "_sql_review_mode", "") if _has_sources else ""
        _uses_fixed_query_contract = _sql_review_mode in FIXED_QUERY_CONTRACT_MODES
        _check_metric_binding = _uses_fixed_query_contract or _sql_review_mode == "metric_binding"
        task = user_message if sql_contract_request is None else sql_contract_request
        if _sql_review_mode == PROJECTION_ROLES_MODE and not command:
            self._prepare_projection_roles(task)
        if _has_sources and not command and getattr(self, "_result_checks_active", False):
            try:
                self._prepare_result_reviews(task)
            except Exception as exc:
                log.debug("[agent] optional result planning skipped: %s", type(exc).__name__)
        if _has_sources and not command and getattr(self, "_review_latest_record", False):
            _latest_guidance = self._prepare_latest_record(task)
            if _latest_guidance:
                system += "\n\n" + _latest_guidance
        if _has_sources and not command and getattr(self, "_review_aggregate_grain", False):
            _grain_guidance = self._prepare_aggregate_grain(task)
            if _grain_guidance:
                system += "\n\n" + _grain_guidance
        if _sql_review_mode and _sql_review_mode != PROJECTION_ROLES_MODE:
            system += "\n\n" + SQL_REVIEW_RULES[_sql_review_mode]
        _fixed_query_contract = None
        if _uses_fixed_query_contract and not command:
            self._turn_state()["projection_evidence"] = projection_request_evidence(task)
            _candidate_note = self._candidate_check_note(task)
            if _candidate_note:
                system += "\n\n" + _candidate_note
            _fixed_query_contract, _contract_auth_failed = yield from self._prepare_candidate_contract(task)
            if _contract_auth_failed:
                yield {"type": "done"}
                return
            if _fixed_query_contract:
                system += "\n\n[FIXED QUERY CONTRACT]\n" + json.dumps(_fixed_query_contract, ensure_ascii=False)
        if _activation_prompt:
            system += f"\n\n{_activation_prompt}"
        _instruction_section = load_instruction_section(
            workspace_id=self._workspace_id, user_id=self._user_id,
        )
        _memory_section = (
            render_memory_section(
                workspace_id=self._workspace_id, user_id=self._user_id,
            )
            if memory_enabled else ""
        )
        system += _instruction_section
        system += _memory_section
        # Per-session temporary instruction (user-set, this conversation only).
        if temp_prompt:
            system += build_temp_prompt_section(temp_prompt)
        if recovery_context:
            system += (
                "\n\n[RECOVERED ACTIVE CONTEXT]\n"
                + recovery_context[:6000]
                + "\n[END RECOVERED ACTIVE CONTEXT]"
            )
        if team_context:
            system += (
                "\n\n[CURRENT TEAMS CONTEXT]\n"
                + team_context[:5000]
                + "\n[END CURRENT TEAMS CONTEXT]"
            )
        if data_context:
            selected_tables = data_context.get("tables") or []
            table_lines = "\n".join(
                f"- data source '{item.get('source_name', '')}', table "
                f"'{item.get('table', '')}', SQL identifier "
                f"\"{item.get('query_table', item.get('table', ''))}\""
                for item in selected_tables
            )
            system += (
                "\n\n[CURRENT DATA PREVIEW CONTEXT]\n"
                "The user explicitly selected these tables in Data Preview:\n"
                f"{table_lines}\n"
                "Prefer these tables for ambiguous analysis requests and join them when the request "
                "requires combined fields. Use the exact SQL identifiers listed above. "
                "If the user's request clearly names another table or requires other tables, follow "
                "the request instead. Never claim the preview sample is the full dataset.\n"
                "[END CURRENT DATA PREVIEW CONTEXT]"
            )

        prior_reasoning_msg: List[Dict] = []
        if last_reasoning:
            # Truncate reasoning to a reasonable cap but keep it meaningful
            summary = last_reasoning[:2000]
            prior_reasoning_msg = [{
                "role": "system",
                "content": (
                    f"[Prior turn reasoning summary]\n{summary}\n"
                    "[End of prior reasoning — use this context to inform your analysis "
                    "but do not repeat or reference it explicitly to the user.]"
                ),
            }]

        if self._ui_lang == "en":
            system += (
                "\n[UI LANGUAGE]\nThe user's interface language is English. "
                "Default to English for all user-visible output — final answers, "
                "chart titles, table names you invent, and tool `purpose` "
                "arguments — even if a message is written in another language. "
                "Exception: if the user explicitly asks for a different language "
                "(e.g. \"用中文回答\"), follow that request for the reply."
            )
        _system_msg = {"role": "system", "content": system}
        _user_msg = {"role": "user", "content": user_message}
        _ctx_window = self._get_context_window()
        _turn_safety_margin = adaptive_safety_margin(self._compaction_state)

        # ── Rule-based trim before fixed-reserve compaction ──────────────────
        # Before considering semantic compaction, do a cheap pass that truncates
        # oversized tool result messages (large query outputs etc.).  This alone
        # is often enough to bring the context back under the compaction threshold.
        if should_trim_history(
            history=history,
            last_prompt_tokens=last_prompt_tokens,
            context_window=_ctx_window,
            chars_per_token=self._CHARS_PER_TOKEN,
            output_reserve=self._context_reserve(),
            safety_margin=_turn_safety_margin,
        ):
            history, _n_trimmed = trim_oversized_tool_results(history)
            if _n_trimmed:
                log.info("[trim] rule-based trim: shortened %d tool result(s)", _n_trimmed)

        # ── Semantic compaction (with frontend animation) ─────────────────────
        # Trigger口径与前端上下文条一致：使用上一轮真实 usage，并为模型
        # 输出和 P95 单轮增长保留固定空间。
        _needs_compact = should_compact_history(
            history=history,
            last_prompt_tokens=last_prompt_tokens,
            context_window=_ctx_window,
            chars_per_token=self._CHARS_PER_TOKEN,
            output_reserve=self._context_reserve(),
            safety_margin=_turn_safety_margin,
        ) and not compaction_circuit_open(self._compaction_state)
        if _needs_compact:
            # Report the larger of the two trigger signals for an honest %.
            from .compaction import _estimate_history_tokens
            _est = _estimate_history_tokens(history, self._CHARS_PER_TOKEN)
            _used = max(last_prompt_tokens or 0, _est)
            _pct = int(_used / _ctx_window * 100) if _ctx_window else 0
            hook_events, _hook_prompts = self._run_hook_event(
                "pre_compact",
                message=user_message,
                extra={"used_tokens": _used, "context_window": _ctx_window, "percent": _pct},
            )
            for hook_event in hook_events:
                yield hook_event
            yield {
                "type": "tool_start",
                "tool": "compaction",
                "display": self._tt("压缩对话历史…", "Compacting history…"),
                "detail": f"上下文使用已达 {_pct}%，正在语义压缩以节省上下文空间",
            }
            _working_history, _compacted = compact_history(
                history=history,
                client=self._checkpoint_client(),
                model=self.model,
                audit_factory=lambda: self._new_model_audit("compaction"),
            )
            record_compaction_result(
                self._compaction_state,
                success=_compacted,
                error_type="" if _compacted else "auto_compaction_failed",
            )
            yield {"type": "tool_end", "tool": "compaction"}
            yield {"type": "agent_activity", "message": self._tt("正在思考下一步…", "Thinking…")}
            hook_events, _hook_prompts = self._run_hook_event(
                "post_compact",
                message=user_message,
                extra={"compacted": _compacted, "used_tokens": _used, "context_window": _ctx_window},
            )
            for hook_event in hook_events:
                yield hook_event
            log.info(
                "[compaction] trigger≈%d/%d tokens (%d%%) compacted=%s",
                _used, _ctx_window, _pct, _compacted,
            )
            # Push an immediate estimate so the frontend context bar reflects
            # the shrink right away — the precise value arrives later via the
            # real 'usage' event once this turn's LLM call returns.
            if _compacted:
                # Persist the compacted prior history. Without this event the
                # next user turn would summarize the same raw history again.
                yield {
                    "type": "history_compacted",
                    "history": _working_history,
                    "reason": "auto_threshold",
                }
                _est_after = _estimate_history_tokens(
                    _working_history, self._CHARS_PER_TOKEN
                ) + self._estimate_messages_tokens(
                    [_system_msg] + prior_reasoning_msg
                    + _preflight_knowledge_msg + [_user_msg]
                )
                yield {
                    "type": "context_estimate",
                    "prompt_tokens": _est_after,
                    "context_window": _ctx_window,
                    "estimated": True,
                }
        else:
            _working_history = history

        # ── Hard truncation safety net ────────────────────────────────────────
        _pruned_history = self._hard_prune(
            system_msgs=[_system_msg],
            history=_working_history,
            extra_msgs=prior_reasoning_msg + _preflight_knowledge_msg + [_user_msg],
            context_window=_ctx_window,
        )

        messages: List[Dict] = [
            _system_msg,
            *_pruned_history,
            *prior_reasoning_msg,
            *_preflight_knowledge_msg,
            _user_msg,
        ]
        # Track where this turn's new messages start (after system + history + user)
        _turn_start_idx = len(messages)
        _archived_turn_messages: List[Dict[str, Any]] = []
        _emergency_compaction_used = False
        _skip_auto_compact_once = False
        _allowed_tool_result_artifacts = self._turn_state()["grants"]
        _remember_turn_tool_result_artifacts(
            _allowed_tool_result_artifacts, tool_result_artifacts or [], session_id=self._session_id,
        )

        _grants = {}
        _all_mcp_schemas = []
        if _route.use_mcp:
            try:
                _grants = self._mcp_manager.acquisition_grants()
                _parent_policy = getattr(self, '_tool_invocation_policy', None)
                if _parent_policy is not None:
                    _grants = {k: v for k, v in _grants.items() if k in _parent_policy.allowed_mcp_tools}
                _all_mcp_schemas = [schema for schema in self._mcp_manager.get_all_openai_schemas()
                                    if schema['function']['name'] in _grants]
            except Exception as exc:
                log.warning('[mcp-discovery] catalog unavailable: %s', type(exc).__name__)
                _grants = {}
        _mcp_catalog = build_mcp_catalog(_all_mcp_schemas, keyword_overrides={
            name: grant.keywords for name, grant in _grants.items()
        })
        _route.bind(_mcp_catalog, _grants)
        _mcp_intake = MCPIntake(_web, self._mcp_manager, self._execution_checkpoint,
                                request=user_message, grants=_route.grants)
        _mcp_catalog_version = mcp_catalog_version(_mcp_catalog)
        _pre_discovered_mcp = search_mcp_catalog(_mcp_catalog, user_message, limit=5)
        # Previous turns can break ties, never expand the current request's scope.
        _turn_discovered_mcp = []
        if str(mcp_catalog_version_seen or '') == _mcp_catalog_version:
            _recent = set(discovered_mcp_tools or ())
            _pre_discovered_mcp.sort(key=lambda item: item['name'] in _recent)
        for item in _pre_discovered_mcp:
            name = item["name"]
            if name in _turn_discovered_mcp:
                _turn_discovered_mcp.remove(name)
            _turn_discovered_mcp.append(name)
        _turn_discovered_mcp = _turn_discovered_mcp[-10:]
        _mcp_recorder = getattr(self, "_mcp_discovery_recorder", None)
        if _mcp_recorder is not None:
            _mcp_recorder(
                [item["name"] for item in _pre_discovered_mcp],
                _mcp_catalog_version,
            )

        pending_charts: List[Dict[str, str]] = []
        _successful_tool_names: set[str] = set()
        _last_missing_response_contract: tuple[str, ...] = ()
        _force_text_only = False
        _consecutive_errors = 0
        _last_failed_signature = ""
        _repeat_failures = 0
        _skill_tool_gate_retries = 0
        _skill_contract_retries = 0
        _unavailable_tool_names: set[str] = set()
        _ask_user_repair_attempted = False
        _acquisition_retry_used = False
        _acquisition_retry_tool = None
        _run_start = time.monotonic()
        _MAX_RUN_SECONDS = self.MAX_RUN_SECONDS
        # Local to this generator: a continuation, delegated turn or later request
        # must never inherit earlier read pointers or the reminder budget.
        _finish_guide = None
        if (_delivery is None and getattr(self, "_guide_query_finish", False) and not command and not skill_activation
                and not _prompt_context.needs_chart and not _prompt_context.needs_output
                and not teams_enabled and len(self._all_sources) == 1 and self._all_sources[0] is self.data_source
                and getattr(self.data_source, "query_dialect", "duckdb") in {"sqlite", "duckdb"}):
            from .query_finish import QueryFinishGuide

            _finish_guide = QueryFinishGuide(self.data_source, self._session_id, self._workspace_id, task)
        _MAX_CONSECUTIVE_ERRORS = 3
        _MAX_REPEAT_FAILURES = 5
        _MAX_JOB_SECONDS = 1800          # wall-clock cap for a single job execution (prevents hung tools)
        _job_start_ts = 0.0

        def _reset_run_start():
            nonlocal _run_start
            _run_start = time.monotonic()
        self._reset_run_start = _reset_run_start

        try:
            _mcp_mgr = getattr(self, "_mcp_manager", None)
            _mcp_configured = bool(_mcp_mgr and _mcp_mgr.get_all_status())
        except Exception:
            _mcp_configured = False
        _mcp_in_user_query = bool(re.search(r"(?<![a-zA-Z])mcp(?![a-zA-Z])", str(user_message or ""), re.I))
        _denied_tool_counts: dict[str, int] = {}
        _last_unavailable_skill: str | None = None

        def _note_tool_failure(name: str, args, *, runtime_fault: bool = False) -> str:
            """Track repeated identical failures separately from transient SQL/skill errors.

            Argument-validation and policy denials never kill a turn on their own; only
            true infrastructure/runtime faults use _consecutive_errors, while identical
            calls failing repeatedly trip _repeat_failures (anti-loop guard).
            """
            nonlocal _consecutive_errors, _last_failed_signature, _repeat_failures
            try:
                signature = json.dumps([str(name), args], sort_keys=True, default=str)[:2000]
            except Exception:
                signature = f"{name}:{str(args)[:2000]}"
            _repeat_failures = _repeat_failures + 1 if signature == _last_failed_signature else 1
            _last_failed_signature = signature
            _consecutive_errors = (_consecutive_errors + 1) if runtime_fault else 0
            if _repeat_failures >= 3:
                return (
                    "\n\n[REPEATED FAILURE] Do NOT repeat this exact tool call unchanged. "
                    "Change the SQL or parameters, inspect available schemas first, or switch tools."
                )
            return ""

        _PROPOSE_FLOW_CMDS = ("ppt", "ppt_revise", "export", "excel_revise",
                              "report", "report_revise")

        _force_propose = False
        _force_propose_retries = 0
        _MAX_FORCE_PROPOSE_RETRIES = 3
        # Numeric provenance gate: one repair round for unsupported numbers,
        # then disclose whatever still fails verification.
        _number_gate_retries = 0
        _MAX_NUMBER_GATE_RETRIES = 1
        _final_answer_gate_retries = 0
        self._final_answer_gate_retry_count = 0
        for _iteration in range(self.MAX_ITERATIONS):
            self._execution_checkpoint()
            # ── Hard exit guards ──────────────────────────────────────────────
            # _run_start is reset after every job completes (see _run_job), so
            # MAX_RUN_SECONDS effectively caps the *idle* time between productive
            # work (LLM calls + light tool calls).  Long-running jobs (e.g. decision
            # tree training on 500k rows) will not trip this guard because the timer
            # restarts when the job finishes.
            if time.monotonic() - _run_start > _MAX_RUN_SECONDS:
                log.warning("[run] idle time limit reached (%.0fs)", _MAX_RUN_SECONDS)
                yield {
                    "type": "error", "code": "execution_timeout",
                    "message": self._tt(
                        "分析超时，已终止。请尝试缩小问题范围后重试。",
                        "Analysis timed out. Try narrowing the scope and retrying.",
                    ),
                }
                yield {"type": "done"}
                return
            if _consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                log.warning("[run] %d consecutive tool errors, aborting", _consecutive_errors)
                yield {
                    "type": "error", "code": "tool_error_limit",
                    "message": self._tt(
                        "连续工具调用失败，已终止。请检查数据源连接或简化查询。",
                        "Analysis stopped after repeated tool failures. Check the data source or simplify the query.",
                    ),
                }
                yield {"type": "done"}
                return
            if _repeat_failures >= _MAX_REPEAT_FAILURES:
                log.warning("[run] %d identical failing tool calls, aborting loop", _repeat_failures)
                yield {
                    "type": "error", "code": "tool_error_limit",
                    "message": self._tt(
                        "同一调用以相同参数连续失败多次，已终止。请更换查询方式或检查可用表与工具。",
                        "The identical tool call failed repeatedly with the same arguments. Change the query or check available tables and tools.",
                    ),
                }
                yield {"type": "done"}
                return

            if _force_propose:
                if command in ("ppt", "ppt_revise"):
                    nudge = (
                        "All data has been gathered in the tool results above. "
                        "Call propose_ppt_outline with a COMPLETE slides array (8–15 slides). "
                        "CRITICAL: use ONLY real numbers, labels, and values extracted from "
                        "the tool results in this conversation — do NOT fabricate or invent data. "
                        "Include: cover, toc, section_divider slides, at least 2 chart slides "
                        "(grouped_bar / donut / stacked_bar / timeline using the actual queried values), "
                        "and a closing slide. "
                        "Colors must be one of: NAVY, ACCENT_BLUE, ACCENT_GREEN, ACCENT_ORANGE, ACCENT_RED. "
                        "Output ONLY the tool call — no surrounding text."
                    )
                elif command in ("export", "excel_revise"):
                    nudge = (
                        "Call propose_excel_export now with the tables list and an optional filename. "
                        "Output ONLY the tool call — no surrounding text."
                    )
                elif command == "dashboard":
                    nudge = (
                        "Proceed to the next phase of the dashboard workflow NOW. "
                        "If you have NOT called ask_user yet, call ask_user ONCE with a multi-select "
                        "question about which metrics the user wants. "
                        "If the user has ALREADY answered ask_user, call propose_dashboard_outline "
                        "with 2-6 widgets using ONLY real table/column names from the data above. "
                        "Output ONLY the tool call — no surrounding text."
                    )
                else:
                    nudge = (
                        "Compose the report outline from the conversation above and call "
                        "propose_report_outline with 4-6 concise sections. "
                        "Each section body must stay under 120 Chinese characters. "
                        "Submit an outline, not the full report text. "
                        "Output ONLY the tool call — no surrounding text."
                    )
                messages.append({"role": "user", "content": nudge})
                _force_propose = False
                _max_tokens = self._max_output_tokens
            else:
                _max_tokens = self._max_output_tokens

            _mcp_intake.flow.advance()
            _route.exhausted = _mcp_intake.exhausted
            _selected_mcp = _route.select(_turn_discovered_mcp, _mcp_intake.failed, _mcp_intake.live(_route.grants))
            _blocked = _route.blocked()
            _skill_ceiling = skill_activation.requested_tools if skill_activation else None
            # Only the bundled web-table Skill declares a dynamic read-only MCP binding.
            if (trusted_skill_name == 'web-table' and _skill_ceiling and 'search_mcp_tools' in _skill_ceiling
                    and 'mcp-read' in skill.tags):
                _skill_ceiling = _skill_ceiling | frozenset(_selected_mcp)
            if _skill_ceiling and _delivery_keep:
                # A Skill loaded mid-turn must not hide this request's own delivery tools.
                _skill_ceiling = frozenset(_skill_ceiling) | _delivery_keep
            _CURRENT_INVOCATION_POLICY.set((id(self), self._build_invocation_policy(
                activation=activation, trusted_skill=trusted_skill_name, skill_allowed_tools=_skill_ceiling,
                user_message=user_message, discovered_tools=discovered_tools,
                teams_enabled=teams_enabled, allowed_mcp_tools=_selected_mcp, blocked_tools=_blocked,
                mcp_specs={name: ToolSpec(name, 'read', default_exposed=False) for name in _selected_mcp},
            )))
            _available_tools = filter_tools_for_turn(
                get_tools_with_mcp(self._mcp_manager, selected_mcp_tools=_selected_mcp) if _selected_mcp else AGENT_TOOLS,
                activation=activation, skill_allowed_tools=_skill_ceiling,
                trusted_skill=trusted_skill_name, user_message=user_message,
                discovered_tools=discovered_tools, has_data_source=_has_sources,
                has_workspace=_workspace_available, teams_enabled=teams_enabled,
                include_mcp=bool(_selected_mcp), allowed_mcp_tools=frozenset(_selected_mcp),
                preserve_tools=_delivery_keep,
            )
            _hidden_tools = _denied_workspace if _delivery is not None else _denied_workspace | DELIVERY_TOOLS
            if _hidden_tools:
                _available_tools = [t for t in _available_tools if t['function']['name'] not in _hidden_tools]
            if trusted_skill_name != _last_unavailable_skill:
                _unavailable_tool_names.clear()
                _denied_tool_counts.clear()
                _last_unavailable_skill = trusted_skill_name
            if _unavailable_tool_names:
                _available_tools = [
                    s for s in _available_tools
                    if ((s.get('function') or {}).get('name') or '') not in _unavailable_tool_names
                ]
            if not _mcp_configured and not _mcp_in_user_query:
                _available_tools = [
                    s for s in _available_tools
                    if ((s.get('function') or {}).get('name') or '') != 'search_mcp_tools'
                ]
            _available_tools = _route.prepare(
                _available_tools, _blocked, remaining_calls=_mcp_intake.remaining_calls,
                batch=_mcp_intake.region_mode != 'separate',
            )
            if (_kb_checked_this_turn or not _knowledge_relevant) and not getattr(self, "_knowledge_followup_required", False):
                _available_tools = [
                    schema for schema in _available_tools
                    if ((schema.get("function") or {}).get("name") or "")
                    != "query_knowledge"
                ]
            if not auto_match_skill:
                _available_tools = [
                    schema for schema in _available_tools
                    if ((schema.get("function") or {}).get("name") or "")
                    != "load_analysis_skill"
                ]
            _stage_context = infer_workflow_stage(
                activation=activation,
                user_message=user_message,
                has_data_source=_has_sources,
                needs_chart=_prompt_context.needs_chart,
                needs_output=_prompt_context.needs_output,
                completed_tools=completed_tool_names(
                    messages[_turn_start_idx:]
                ),
            )
            _available_tools = filter_tools_for_stage(
                _available_tools, _stage_context,
            )
            _available_tools = _scope_tool_result_reader(
                _available_tools, _allowed_tool_result_artifacts,
            )
            if _sql_review_mode == "entity_grain":
                _available_tools = with_query_grain_argument(_available_tools)
            elif _sql_review_mode in ("output_contract", "metric_binding"):
                _available_tools = with_query_output_argument(
                    _available_tools, check_metric_binding=_sql_review_mode == "metric_binding",
                )
            _explicit_team_plan_create = (
                "计划" in user_message
                and any(word in user_message for word in ("创建", "新建", "先建", "预览"))
                and any(word in user_message for word in ("暂不执行", "不要执行", "不执行", "先不要执行"))
                and "team_plan_create" not in _successful_tool_names
            )
            if _explicit_team_plan_create:
                _force_text_only = False
                if not any(
                    ((schema.get("function") or {}).get("name") or "") == "team_plan_create"
                    for schema in _available_tools
                ):
                    plan_schema = next(
                        (schema for schema in AGENT_TOOLS
                         if ((schema.get("function") or {}).get("name") or "") == "team_plan_create"),
                        None,
                    )
                    if plan_schema is not None:
                        _available_tools.append(plan_schema)
            if _delivery is not None and _delivery.pending():
                # Explicit file deliverables take precedence over a Skill's text-only rule.
                _force_text_only = False
            elif _skill_requires_text_only(
                trusted_skill_name, _successful_tool_names,
            ) and not _explicit_team_plan_create:
                _force_text_only = True
            if _force_text_only:
                _available_tools = []
            else:
                _available_tools = limit_tools_for_turn(
                    _available_tools,
                    user_message=user_message,
                    recent_discovered_tools=list(discovered_tools or ()),
                    command=command,
                    trusted_skill=trusted_skill_name,
                    required_tools=(
                        {"team_plan_create"} if _explicit_team_plan_create else
                        _delivery_keep if _delivery is not None else set()
                    ),
                )
            messages, _stage_archive_stats = compact_completed_stage_results(
                messages,
                stage=_stage_context.stage,
                turn_start_idx=_turn_start_idx,
            )
            _visible_tool_names = [
                ((schema.get("function") or {}).get("name") or "")
                for schema in _available_tools
            ]
            log.info(
                "[tools] visible stage=%s trusted_skill=%s command=%s tools=%s",
                _stage_context.stage,
                trusted_skill_name or "-",
                command or "-",
                _visible_tool_names,
            )
            log.debug(
                "[workflow-stage] stage=%s tools=%d archived=%d saved_chars=%d",
                _stage_context.stage,
                len(_available_tools),
                _stage_archive_stats["archived"],
                _stage_archive_stats["saved_chars"],
            )

            # Phase 0B: measure the real payload directly against the model's
            # context window instead of unconditionally shrinking every tool
            # result to a fixed 16k pool. Single-query size is already capped
            # by DataSource.format_result (rows/cols/colwidth) and per-tool
            # artifact persistence policies.
            _payload_tokens, _payload_signature, _used_usage_anchor = (
                estimate_payload_tokens_with_anchor(
                    messages,
                    _available_tools,
                    self._compaction_state,
                    chars_per_token=self._CHARS_PER_TOKEN,
                )
            )
            _turn_safety_margin = adaptive_safety_margin(self._compaction_state)
            _auto_threshold = compaction_threshold(
                _ctx_window,
                output_reserve=self._context_reserve(),
                safety_margin=_turn_safety_margin,
            )
            if _payload_tokens >= _auto_threshold and len(messages[1:]) >= 4:
                _trimmed_tail, _n_trimmed_react = trim_oversized_tool_results(
                    messages[1:], protect_recent_tools=6,
                )
                if _n_trimmed_react:
                    messages = [messages[0], *_trimmed_tail]
                    log.info(
                        "[trim] react-loop trim: shortened %d older tool result(s)",
                        _n_trimmed_react,
                    )
                    _payload_tokens, _payload_signature, _used_usage_anchor = (
                        estimate_payload_tokens_with_anchor(
                            messages,
                            _available_tools,
                            self._compaction_state,
                            chars_per_token=self._CHARS_PER_TOKEN,
                        )
                    )
            _skip_auto_for_this_call = _skip_auto_compact_once
            _skip_auto_compact_once = False
            if (
                _payload_tokens >= _auto_threshold
                and len(messages[1:]) >= 4
                and not _skip_auto_for_this_call
                and not compaction_circuit_open(self._compaction_state)
            ):
                yield {
                    "type": "tool_start",
                    "tool": "compaction",
                    "display": self._tt("压缩本轮上下文…", "Compacting context…"),
                    "detail": (
                        f"本轮 ReAct Payload 约 {_payload_tokens:,} Token，"
                        "已接近模型上下文上限"
                    ),
                }
                _candidate_history, _did_compact = compact_history(
                    history=messages[1:],
                    client=self._checkpoint_client(),
                    model=self.model,
                    audit_factory=lambda: self._new_model_audit("compaction"),
                )
                record_compaction_result(
                    self._compaction_state,
                    success=_did_compact,
                    error_type="" if _did_compact else "react_compaction_failed",
                )
                yield {"type": "tool_end", "tool": "compaction"}
                if _did_compact:
                    _archived_turn_messages.extend(
                        message for message in messages[_turn_start_idx:]
                        if message.get("role") in {"assistant", "tool"}
                    )
                    messages = [messages[0], *_candidate_history]
                    _turn_start_idx = len(messages)
                    (
                        _payload_tokens,
                        _payload_signature,
                        _used_usage_anchor,
                    ) = estimate_payload_tokens_with_anchor(
                        messages, _available_tools, self._compaction_state,
                        chars_per_token=self._CHARS_PER_TOKEN,
                    )
                    yield {
                        "type": "context_estimate",
                        "prompt_tokens": _payload_tokens,
                        "context_window": _ctx_window,
                        "estimated": True,
                    }
                elif compaction_circuit_open(self._compaction_state):
                    yield {
                        "type": "agent_activity",
                        "message": "自动压缩连续失败，已暂停摘要并启用规则裁剪。",
                    }
            elif (
                _payload_tokens >= _auto_threshold
                and len(messages[1:]) >= 4
                and compaction_circuit_open(self._compaction_state)
            ):
                _trimmed_tail, _n_trimmed_fb = trim_oversized_tool_results(
                    messages[1:], protect_recent_tools=2,
                )
                if _n_trimmed_fb:
                    messages = [messages[0], *_trimmed_tail]
                    log.info(
                        "[trim] circuit-open fallback trim: shortened %d older tool result(s)",
                        _n_trimmed_fb,
                    )
                    _payload_tokens, _payload_signature, _used_usage_anchor = (
                        estimate_payload_tokens_with_anchor(
                            messages, _available_tools, self._compaction_state,
                            chars_per_token=self._CHARS_PER_TOKEN,
                        )
                    )

            # Keep the countdown out of model history, compaction and later requests.
            # Do not append a competing instruction to a gate repair or a hook.
            _request_messages = messages
            _finish_audit = None
            if _finish_guide is not None and (
                len(self._all_sources) != 1 or self._all_sources[0] is not _finish_guide.source
                or self.data_source is not _finish_guide.source
            ):
                self._turn_state().pop("finish_reports", None)
                _finish_guide = None
            if (_finish_guide is not None and messages[-1].get("role") == "tool"
                    and "query_data" in _visible_tool_names and _payload_tokens < _auto_threshold):
                deadline = _run_start + _MAX_RUN_SECONDS
                for cap in (query_finish_deadline, getattr(self._current_execution(), "deadline", None)):
                    if cap is not None:
                        deadline = min(deadline, cap)
                hint = _finish_guide.hint(
                    rounds=self.MAX_ITERATIONS - _iteration, seconds=deadline - time.monotonic(),
                    grants=_allowed_tool_result_artifacts, can_read="read_tool_result" in _visible_tool_names,
                )
                if hint:
                    _with_hint = [*messages, {"role": "user", "content": hint[0]}]
                    estimate = estimate_payload_tokens_with_anchor(
                        _with_hint, _available_tools, self._compaction_state, chars_per_token=self._CHARS_PER_TOKEN,
                    )
                    if estimate[0] < _auto_threshold:
                        _request_messages, _finish_audit = _with_hint, hint[1]
                        _payload_tokens, _payload_signature, _used_usage_anchor = estimate
                        # Only references actually included in the outgoing request
                        # can affect eviction. This never grants execution evidence.
                        self._turn_state()["finish_reports"] = (_finish_guide.source, _finish_guide.report_numbers)

            if (_delivery is not None and _delivery.pending() and messages[-1].get('role') == 'tool'
                    and 'export_query_result' in _visible_tool_names and _payload_tokens < _auto_threshold):
                rounds = self.MAX_ITERATIONS - _iteration
                deadline = _run_start + _MAX_RUN_SECONDS
                for cap in (query_finish_deadline, getattr(self._current_execution(), 'deadline', None)):
                    if cap is not None:
                        deadline = min(deadline, cap)
                _left = deadline - time.monotonic()
                # Budget used, by rounds or wall clock, whichever runs out first.
                _used = max(_iteration / self.MAX_ITERATIONS, 1 - _left / max(1.0, deadline - _run_start))
                _stage = ('final' if rounds <= 4 or _left <= 45 else 'late' if _used >= 0.6
                          else 'early' if _used >= 1 / 3 and _delivery.results.recent() else '')
                if rounds > 1 and _stage and _stage not in _delivery.reminded:
                    reminder = _delivery.reminder(rounds, _stage)
                    if reminder:
                        pending = [*_request_messages, {'role': 'user', 'content': reminder}]
                        estimate = estimate_payload_tokens_with_anchor(
                            pending, _available_tools, self._compaction_state, chars_per_token=self._CHARS_PER_TOKEN,
                        )
                        if estimate[0] < _auto_threshold:
                            _request_messages = pending
                            _payload_tokens, _payload_signature, _used_usage_anchor = estimate
                            _delivery.reminded.add(_stage)

            call_kwargs: Dict[str, Any] = dict(
                model=self.model,
                messages=_request_messages,
                temperature=0.1,
                max_tokens=_max_tokens,
            )
            if _available_tools:
                call_kwargs["tools"] = _available_tools
                call_kwargs["tool_choice"] = "auto"
                if _explicit_team_plan_create and any(
                    ((schema.get("function") or {}).get("name") or "") == "team_plan_create"
                    for schema in _available_tools
                ):
                    call_kwargs["tool_choice"] = {
                        "type": "function",
                        "function": {"name": "team_plan_create"},
                    }
                elif _route.next_local() and _route.next_local() in _visible_tool_names:
                    call_kwargs["tool_choice"] = {"type": "function", "function": {"name": _route.next_local()}}
                elif _acquisition_retry_tool and _acquisition_retry_tool in _visible_tool_names:
                    call_kwargs['tool_choice'] = {'type': 'function', 'function': {'name': _acquisition_retry_tool}}
                elif _route.needs_input() and 'ask_user' in _visible_tool_names:
                    call_kwargs['tool_choice'] = {'type': 'function', 'function': {'name': 'ask_user'}}
                elif (
                    _iteration == 0 and _route.active and _web.intent == "data" and not _has_sources
                    and not teams_enabled and not _preflight_knowledge_msg
                    and not _route.mcp_available and "browser_search" in _visible_tool_names
                ):
                    call_kwargs["tool_choice"] = {"type": "function", "function": {"name": "browser_search"}}
                elif (
                    trusted_skill_name == "regression"
                    and "query_data" in _successful_tool_names
                    and "run_analysis" not in _successful_tool_names
                    and any(
                        ((schema.get("function") or {}).get("name") or "")
                        == "run_analysis"
                        for schema in _available_tools
                    )
                ):
                    call_kwargs["tool_choice"] = {
                        "type": "function",
                        "function": {"name": "run_analysis"},
                    }
            _prompt_breakdown = build_prompt_breakdown(
                _request_messages,
                _available_tools,
                current_user_message=user_message,
                model=self.model,
                provider=self._provider,
                iteration=_iteration + 1,
                activation_kind=activation.kind,
                activation_name=activation.name,
                workflow_stage=_stage_context.stage,
                project_instruction_chars=len(_instruction_section),
                memory_chars=len(_memory_section),
                chars_per_token=self._CHARS_PER_TOKEN,
            )
            _prompt_breakdown["stage_archived_results"] = int(
                _stage_archive_stats["archived"]
            )
            _prompt_breakdown["stage_saved_chars"] = int(
                _stage_archive_stats["saved_chars"]
            )
            log.debug(
                "[tokens] iteration=%d payload≈%d system≈%d tools≈%d history≈%d",
                _iteration + 1,
                _prompt_breakdown["payload_tokens_est"],
                _prompt_breakdown["system_tokens_est"],
                _prompt_breakdown["tool_schema_tokens_est"],
                _prompt_breakdown["history_tokens_est"],
            )
            log.debug("[tools] exposed=%d command=%r has_data=%s",
                      len(_available_tools), command or "(none)", _has_sources)

            if self.enable_thinking and self.model.startswith("claude"):
                _ctx = self._get_context_window()
                _used = self._estimate_messages_tokens(_request_messages)
                _remaining = max(4000, _ctx - _used)
                _budget = self._adaptive_thinking_budget(_remaining)
                call_kwargs["temperature"] = 1
                extra_body = dict(call_kwargs.get("extra_body") or {})
                extra_body["thinking"] = {
                    "type": "enabled",
                    "budget_tokens": _budget,
                }
                call_kwargs["extra_body"] = extra_body
                log.debug("[thinking] budget=%d (remaining≈%d tokens)", _budget, _remaining)

            call_kwargs, _cache_metadata = self._apply_prompt_cache(
                call_kwargs,
                workflow_stage=_stage_context.stage,
                tools=_available_tools,
            )
            _prompt_breakdown.update({
                "prompt_cache_enabled": _cache_metadata["enabled"],
                "prompt_cache_mode": _cache_metadata["mode"],
                "prompt_cache_key": _cache_metadata["cache_key"],
                "prompt_cache_retention": _cache_metadata["retention"],
                "prompt_cache_scope_isolated": _cache_metadata["scope_isolated"],
            })

            # Reserve one tool decision and one final answer. Buffer only drafts
            # that might be discarded; a false refusal must not reach the UI.
            _acquisition_retry_tool = None
            _check_acquisition = None
            if (not _acquisition_retry_used and _iteration + 2 < self.MAX_ITERATIONS
                    and not self._knowledge_followup_required and not _consecutive_errors
                    and call_kwargs.get('tool_choice') == 'auto'):
                _check_acquisition = _route.recovery_candidate(_visible_tool_names, _successful_tool_names)
                if _check_acquisition:
                    try:
                        self._authorize_tool(_check_acquisition, {})
                    except ToolAuthorizationError:
                        _check_acquisition = None

            # ── Streaming path ────────────────────────────────────────────────
            call_kwargs["stream"] = True
            call_kwargs["stream_options"] = {"include_usage": True}
            _t0 = time.monotonic()
            yield {"type": "agent_activity", "message": self._tt("正在分析…", "Analyzing…")}
            _model_audit = self._new_model_audit("chat", billing_scope="user")
            _native_model_calls = []
            def _native_request():
                self._execution_checkpoint()
                record = {
                    "model_call_id": getattr(_model_audit, "application_call_id", "") or _model_audit.request_id, "attempt": len(_native_model_calls) + 1,
                    "model": self.model, "provider": str(getattr(self, "_provider", "") or ""),
                    "input_tokens": None, "output_tokens": None, "cached_input_tokens": None,
                    "usage_available": False, "usage_source": "unavailable", "status": "failed",
                }
                _native_model_calls.append(record)
                try:
                    if getattr(self, "_forced_tool_choice_rejected_by", None) == self.model:
                        _relax_tool_choice(call_kwargs)
                    try:
                        response = self._checked_model_create(**call_kwargs)
                    except ExecutionStopped:
                        raise
                    except Exception as exc:
                        # Some providers reject any forced tool_choice with HTTP 400.
                        # Ask for the tool instead, and stop forcing for this model.
                        if not _is_bad_request(exc) or not _relax_tool_choice(call_kwargs):
                            raise
                        log.warning("[llm] forced tool_choice rejected; retrying with tool_choice=auto")
                        response = self._checked_model_create(**call_kwargs)
                        self._forced_tool_choice_rejected_by = self.model
                    record["status"] = "succeeded"
                    return response
                except ExecutionStopped:
                    record["status"] = "canceled"
                    raise
            try:
                stream = _call_with_retry(_native_request, on_attempt=_model_audit.attempt)
            except Exception as exc:
                _model_audit.fail(exc)
                self._execution_checkpoint()
                log.error("[llm] API call failed after retries: %s", exc)
                if _is_context_length_error(exc) and not _emergency_compaction_used:
                    _emergency_compaction_used = True
                    yield {
                        "type": "tool_start",
                        "tool": "compaction",
                        "display": self._tt("上下文超限，正在紧急压缩…", "Context limit reached, compacting…"),
                        "detail": "模型拒绝了过长请求；压缩后将只重试一次。",
                    }
                    _candidate_history, _did_compact = compact_history(
                        history=messages[1:],
                        client=self._checkpoint_client(),
                        model=self.model,
                        audit_factory=lambda: self._new_model_audit("compaction"),
                    )
                    record_compaction_result(
                        self._compaction_state,
                        success=_did_compact,
                        error_type="" if _did_compact else "emergency_compaction_failed",
                    )
                    yield {"type": "tool_end", "tool": "compaction"}
                    if _did_compact:
                        _archived_turn_messages.extend(
                            message for message in messages[_turn_start_idx:]
                            if message.get("role") in {"assistant", "tool"}
                        )
                        messages = [messages[0], *_candidate_history]
                        _turn_start_idx = len(messages)
                        _skip_auto_compact_once = True
                        yield {
                            "type": "agent_activity",
                            "message": "紧急压缩完成，正在重试原请求…",
                        }
                        continue
                retryable, _ = _is_retryable(exc)
                if retryable:
                    yield {"type": "error", "message": f"LLM 服务暂时不可用，请稍后重试: {exc}", "model_calls": _native_model_calls}
                else:
                    yield {"type": "error", "message": f"LLM 调用失败: {exc}", "model_calls": _native_model_calls}
                yield {"type": "done"}
                return

            tc_acc: Dict[int, Dict[str, str]] = {}
            content_parts: List[str] = []
            reasoning_parts: List[str] = []
            think_parser = ThinkTagStreamParser()
            usage_data = None
            finish_reason = None

            try:
                for chunk in stream:
                    self._execution_checkpoint()
                    if getattr(chunk, "usage", None):
                        usage_data = chunk.usage
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason:
                        finish_reason = choice.finish_reason
                    delta = choice.delta

                    if delta.content:
                        visible_delta, tagged_reasoning = think_parser.feed(delta.content)
                        if visible_delta:
                            content_parts.append(visible_delta)
                            if command not in _PROPOSE_CMDS and not _check_acquisition and _delivery is None:
                                yield {"type": "text_delta", "content": visible_delta}
                        if tagged_reasoning:
                            reasoning_parts.append(tagged_reasoning)
                            yield {"type": "reasoning_delta", "content": tagged_reasoning}

                    rc = getattr(delta, "reasoning_content", None)
                    if rc:
                        reasoning_parts.append(rc)
                        yield {"type": "reasoning_delta", "content": rc}

                    if delta.tool_calls:
                        for tcd in delta.tool_calls:
                            idx = tcd.index
                            if idx not in tc_acc:
                                tc_acc[idx] = {"id": "", "name": "", "args": ""}
                            if tcd.id:
                                tc_acc[idx]["id"] = tcd.id
                            if tcd.function:
                                if tcd.function.name:
                                    tc_acc[idx]["name"] += tcd.function.name
                                if tcd.function.arguments:
                                    tc_acc[idx]["args"] += tcd.function.arguments
            except BaseException as exc:
                _model_audit.cancel() if isinstance(exc, (GeneratorExit, ExecutionStopped)) else _model_audit.fail(exc)
                if _native_model_calls:
                    _native_model_calls[-1]["status"] = "canceled" if isinstance(exc, (GeneratorExit, ExecutionStopped)) else "failed"
                raise

            if usage_data:
                _model_audit.succeed(usage_data)
            else:
                _model_audit.missing_usage()

            visible_tail, reasoning_tail = think_parser.finish()
            if visible_tail:
                content_parts.append(visible_tail)
                if command not in _PROPOSE_CMDS and not _check_acquisition and _delivery is None:
                    yield {"type": "text_delta", "content": visible_tail}
            if reasoning_tail:
                reasoning_parts.append(reasoning_tail)
                yield {"type": "reasoning_delta", "content": reasoning_tail}

            full_content = "".join(content_parts).strip()
            has_tool_calls = bool(tc_acc) and finish_reason == "tool_calls"
            reasoning_content = "".join(reasoning_parts) or None

            _elapsed = time.monotonic() - _t0
            _prompt_breakdown = finalize_prompt_breakdown(_prompt_breakdown, usage_data)
            if _native_model_calls:
                _native_model_calls[-1].update(
                    input_tokens=_prompt_breakdown["actual_prompt_tokens"],
                    output_tokens=_prompt_breakdown["actual_completion_tokens"],
                    cached_input_tokens=_prompt_breakdown["cached_input_tokens"],
                    usage_available=_prompt_breakdown["usage_available"],
                    usage_source=_prompt_breakdown["usage_source"],
                    measurement_mode=_prompt_breakdown["measurement_mode"],
                )
            if _prompt_breakdown["usage_available"]:
                prompt_tokens = _prompt_breakdown["actual_prompt_tokens"]
                completion_tokens = _prompt_breakdown["actual_completion_tokens"]
                record_payload_usage(self._compaction_state, _payload_signature,
                                     prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
                self._compaction_state["last_usage"] = {
                    "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                    "estimated_payload_tokens": int(_payload_tokens),
                    "used_incremental_anchor": bool(_used_usage_anchor),
                    "safety_margin": int(_turn_safety_margin), "recorded_at": time.time(),
                    "usage_available": True, "usage_source": _prompt_breakdown["usage_source"],
                }
            yield {
                "type": "usage", "usage_event_id": f"session-llm-{uuid.uuid4().hex}",
                **({"query_finish_hint": _finish_audit} if _finish_audit else {}),
                "usage_latency_ms": int(round(_elapsed * 1000)),
                "prompt_tokens": _prompt_breakdown["actual_prompt_tokens"],
                "completion_tokens": _prompt_breakdown["actual_completion_tokens"],
                "total_tokens": _prompt_breakdown["actual_total_tokens"],
                "cached_input_tokens": _prompt_breakdown["cached_input_tokens"],
                "cache_write_tokens": _prompt_breakdown["cache_write_tokens"],
                "usage_available": _prompt_breakdown["usage_available"],
                "usage_source": _prompt_breakdown["usage_source"],
                "prompt_breakdown": _prompt_breakdown, "model_call_id": getattr(_model_audit, "application_call_id", "") or _model_audit.request_id,
                "model_calls": _native_model_calls, "attempt": len(_native_model_calls), "status": "succeeded",
                "context_window": _ctx_window,
            }

            class _F:
                def __init__(self, name, arguments):
                    self.name = name
                    self.arguments = arguments

            class _TC:
                def __init__(self, id_, name, arguments):
                    self.id = id_
                    self.function = _F(name, arguments)

            tc_objects = [
                _TC(v["id"], v["name"], v["args"])
                for _, v in sorted(tc_acc.items())
            ]

            # Recover provider pseudo-calls into the normal dispatcher. All
            # paths share authorization, validation, hooks and result envelopes.
            if not tc_acc:
                recovered = _parse_text_fallback_tool_calls(full_content)
                if recovered:
                    tc_objects = [
                        _TC(f"fallback_{uuid.uuid4().hex}", name, json.dumps(args, ensure_ascii=False))
                        for name, args in recovered
                    ]
                    has_tool_calls = True
                    for fallback_name in _TEXT_FALLBACK_TOOL_NAMES:
                        full_content = re.sub(
                            rf"<{fallback_name}\b[^>]*>[\s\S]*?</{fallback_name}>", "",
                            full_content, flags=re.IGNORECASE,
                        ).strip()

            if _check_acquisition and full_content:
                if (not has_tool_calls and not tc_acc and finish_reason == 'stop'
                        and _route.false_denial(full_content, _check_acquisition, _mcp_intake.live(_route.grants))):
                    # No invented user message or arguments. The next iteration
                    # reselects live grants and runs normal authorization/hooks.
                    _acquisition_retry_used = True
                    _acquisition_retry_tool = _check_acquisition
                    yield {'type': 'agent_activity', 'message': self._tt(
                        '正在用已授权的数据工具复核取数能力…', 'Rechecking the available public data tool…',
                    )}
                    continue
                if _delivery is None:
                    yield {'type': 'text_delta', 'content': full_content}

            # ── Dispatch tool calls ───────────────────────────────────────────
            if has_tool_calls:
                asst_entry: Dict[str, Any] = {
                    "role": "assistant",
                    "content": full_content,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in tc_objects
                    ],
                }
                if reasoning_content:
                    asst_entry["reasoning_content"] = reasoning_content
                messages.append(asst_entry)

                _outline_proposed = False
                _ask_user_issued = False

                _parsed_tools = []
                _hook_prompt_backlog: list[str] = []
                for tc in tc_objects:
                    name = tc.function.name
                    args, _decode_error = _decode_tool_call_args(
                        name, tc.function.arguments,
                    )
                    if _decode_error:
                        log.warning(
                            "[tool] %s: invalid JSON args=%r",
                            name, tc.function.arguments,
                        )
                        if name == "propose_report_outline":
                            _decode_error += (
                                "\nRetry with 4-6 concise section objects. "
                                "Keep each section content under 120 Chinese "
                                "characters and output only the tool call."
                            )
                        _sanitize_rejected_tool_call_history(
                            asst_entry, tc.id,
                        )
                        _decode_hint = _note_tool_failure(name, {"_decode": _decode_error[:300]}, runtime_fault=False)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": _decode_error + _decode_hint,
                        })
                        yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                        yield {
                            "type": "agent_activity",
                            "message": "工具参数格式错误，正在修正…",
                        }
                        continue
                    if name == "generate_chart":
                        args = _normalize_chart_call_args(args)
                    elif name == "ask_user":
                        args = _normalize_ask_user_args(args)
                    elif name in ("propose_report_outline", "export_report"):
                        args = _normalize_report_outline_args(args)

                    try:
                        self._authorize_tool(name, args)
                    except ToolAuthorizationError as exc:
                        envelope = self._make_execution_tool_result(
                            name, str(exc), ok=False, error=exc.code,
                            session_id=self._session_id, runtime=self._workspace_runtime(), args=args,
                        )
                        yield {"type": "tool_audit", "tool": name, "call_id": tc.id, "ok": False,
                               "error": exc.code, "summary": str(exc), "content": str(exc),
                               "sources": [], "artifacts": [], "elapsed_seconds": 0.0}
                        _auth_note = (
                            f"\n[TOOL BLOCKED] '{name}' is not permitted in this mode ({exc.code}). "
                            "Use other visible tools to complete the task directly."
                        )
                        _repeat_hint = _note_tool_failure(name, args, runtime_fault=False)
                        if exc.code != "invalid_arguments":
                            _unavailable_tool_names.add(name)
                        messages.append({"role": "tool", "tool_call_id": tc.id,
                                         "content": envelope.to_model_text() + _auth_note + _repeat_hint})
                        continue

                    # Pre-dispatch validation: catch obviously bad args early
                    # A4：把 workspace 的 allowed_roots 传入，让 SQL 路径白名单生效
                    _ws_runtime = self._workspace_runtime()
                    _workspace_auth = self._workspace_path_authorization()
                    # A fixed but unavailable Workspace must fail closed instead
                    # of silently falling back to global uploads/Information.
                    _allowed_roots = self._sql_fallback_roots()
                    # Structured SQL validation for the UI badge (passed/failed/degraded).
                    # Computed before the blocking _validate_tool_args so both paths can surface it.
                    _sql_dialect = self._query_dialect_for_sql(str(args.get("sql") or "")) if name in _SQL_TOOLS else "duckdb"
                    _sql_validation = _sql_validation_event(name, args, _allowed_roots, _workspace_auth, _sql_dialect)
                    _sql_purpose = None
                    if name in _SQL_TOOLS and args.get("sql"):
                        _sql_purpose = (args.get("purpose") or "").strip() or _infer_sql_purpose(
                            args.get("sql", ""), lang=self._ui_lang,
                        )
                    _val_err = _validate_tool_args(
                        name,
                        args,
                        allowed_roots=_allowed_roots,
                        workspace_authorization=_workspace_auth,
                        sql_dialect=_sql_dialect,
                    )
                    if _val_err:
                        _ask_user_error = (
                            _validate_ask_user_args(args)
                            if name == "ask_user" else None
                        )
                        _ask_question = str(args.get("question") or "").strip()
                        if _ask_user_error and _ask_question:
                            _ask_error_code = _ask_user_error[0]
                            _ask_option_count = len(args.get("options", []))
                            if not _ask_user_repair_attempted:
                                _ask_user_repair_attempted = True
                                log.warning(
                                    "[ask-user] invalid options code=%s count=%d retry=1",
                                    _ask_error_code,
                                    _ask_option_count,
                                )
                                messages.append({
                                    "role": "tool",
                                    "tool_call_id": tc.id,
                                    "content": (
                                        f"[ASK_USER_RETRY {_ask_error_code}] options 无效。"
                                        "请立即重新调用 ask_user，保留原问题并提供 "
                                        "2-6 个与问题直接相关的简短选项。"
                                        "不要调用其他工具，不要输出普通文本。"
                                    ),
                                })
                                yield {
                                    "type": "agent_activity",
                                    "message": self._tt("正在完善可选项…", "Refining choices…"),
                                }
                                continue

                            log.warning(
                                "[ask-user] invalid options code=%s count=%d retry=2 fallback=free-text",
                                _ask_error_code,
                                _ask_option_count,
                            )
                            yield {
                                "type": "tool_start",
                                "tool": name,
                                "call_id": tc.id,
                                "display": self._tt("向用户提问", "Ask user"),
                            }
                            yield {
                                "type": "ask_user",
                                "question": _ask_question,
                                "options": [],
                                "multi_select": False,
                                "free_text_only": True,
                            }
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": (
                                    "选项二次校验失败，已降级为自由输入问题并等待用户回答。"
                                    "请不要输出任何文字。"
                                ),
                            })
                            yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                            _ask_user_issued = True
                            continue

                        log.warning("[tool] %s: arg validation failed: %s", name, _val_err)
                        # Surface the blocked SQL on the timeline so the user sees it
                        # instead of silently injecting a synthetic tool result.
                        _fail_display = _sql_purpose or name
                        yield {
                            "type": "tool_start",
                            "tool": name,
                            "call_id": tc.id,
                            "display": _fail_display[:60] + ("…" if len(_fail_display) > 60 else ""),
                            "detail": _val_err if name in _SQL_TOOLS else _format_tool_detail(name, args, name),
                            "validation": {**_sql_validation, "status": "failed"} if _sql_validation else None,
                            "purpose": _sql_purpose,
                        }
                        yield {
                            "type": "tool_audit",
                            "tool": name,
                            "call_id": tc.id,
                            "ok": False,
                            "error": "arg_validation",
                            "summary": _val_err,
                            "content": _val_err,
                            "sources": [],
                            "artifacts": [],
                            "elapsed_seconds": 0.0,
                            "args_preview": {k: str(v)[:80] for k, v in args.items() if k != "slides"},
                            "validation": {"status": "failed", "message": _val_err, "used_heuristic": False} if _sql_validation else None,
                        }
                        # Inject as a synthetic tool result so the model can self-correct
                        _val_hint = _note_tool_failure(name, args, runtime_fault=False)
                        if name == "query_data":
                            _val_hint = "\nHint: send one SELECT/WITH statement (DESCRIBE/SHOW TABLES also work on query_data) and verify table names with get_table_detail." + _val_hint
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": f"[ARG ERROR] {_val_err}" + _val_hint,
                        })
                        yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                        yield {"type": "agent_activity", "message": self._tt("正在思考下一步…", "Thinking…")}
                        continue
                    _tt = self._tt  # A7: bilingual timeline labels
                    display_map = {
                        "query_knowledge":       f"{_tt('查询知识库', 'Search knowledge base')}: {args.get('question', '')}",
                        "get_schema":            _tt("读取数据结构", "Read schema"),
                        "get_table_detail":      f"{_tt('查看表结构', 'Inspect table')}: {args.get('table_name') or (str(len(args.get('table_names') or [])) + ' tables' if args.get('table_names') else '?')}",
                        "create_analysis_table": (
                            f"{_tt('建表', 'Create table')} → {args.get('table_name', 'analysis_data')}"
                            + (f"：{args.get('purpose')}" if args.get("purpose") else "")
                        ),
                        "select_chart":          f"{_tt('查询图表注册表', 'Match chart type')}: {args.get('user_intent', '?')[:40]}",
                        "query_data":            f"{_tt('执行查询', 'Query')}: {_sql_purpose or _tt('查询数据', 'query data')}",
                        "run_analysis":          (
                            f"{_tt('运行分析', 'Run analysis')}: {args.get('analysis_name', '?')} · {_tt('目标列', 'target')}: {args.get('target_column', '?')}"
                            + (f"：{args.get('purpose')}" if args.get("purpose") else "")
                        ),
                        "generate_chart":        (
                            f"{_tt('生成图表', 'Generate chart')}: {args.get('title')} "
                            f"({args.get('chart_type')})"
                        ),
                        "profile_data":          f"{_tt('分析数据概况', 'Profile data')}: {args.get('table_name', _tt('自动检测', 'auto'))}",
                        "clean_data":            f"{_tt('数据清洗', 'Clean data')} [{args.get('operation', '?')}]: {args.get('table_name', _tt('自动检测', 'auto'))}",
                        "export_query_result":   f"{_tt('导出查询结果', 'Export query result')} → {args.get('filename', '?')}",
                        "verify_deliverables":   _tt('核对交付文件', 'Verify output files'),
                        "export_excel":          f"{_tt('导出 Excel', 'Export Excel')} → {', '.join(args.get('tables', []))}",
                        "export_report":         f"{_tt('生成 Word 报告', 'Generate Word report')}: {args.get('title', '?')}",
                        "propose_excel_export":  f"{_tt('预览 Excel 导出', 'Preview Excel export')}: {', '.join(args.get('tables', ['*']))}",
                        "propose_report_outline": f"{_tt('生成报告大纲', 'Report outline')}: {args.get('title', '?')} ({len(args.get('sections', []))} {_tt('章节', 'sections')})",
                        "propose_ppt_outline":   f"{_tt('生成 PPT 大纲', 'PPT outline')}: {args.get('title', '?')} ({len(args.get('slides', []))} {_tt('张', 'slides')})",
                        "generate_ppt":          f"{_tt('生成 PPT', 'Generate PPT')}: {args.get('title', '?')} ({len(args.get('slides', []))} {_tt('张', 'slides')})",
                        "set_ppt_color_scheme":  f"{_tt('切换配色方案', 'Switch color scheme')} → {args.get('scheme', '?')}",
                        "propose_dashboard_outline": f"{_tt('生成看板大纲', 'Dashboard outline')}: {args.get('name', '?')} ({len(args.get('widgets', []))})",
                        "generate_dashboard":    f"{_tt('生成看板', 'Generate dashboard')}: {args.get('name', '?')} ({len(args.get('widgets', []))} {_tt('个组件', 'widgets')})",
                        "ask_user":              f"{_tt('向用户提问', 'Ask user')}: {args.get('question', '?')[:40]}",
                        "workspace_glob":        f"{_tt('查找工作目录文件', 'Glob workspace')}: {args.get('pattern', '**/*')}",
                        "workspace_grep":        f"{_tt('搜索工作目录内容', 'Grep workspace')}: {args.get('pattern', '')[:40]}",
                        "workspace_read_file":   f"{_tt('读取工作目录文件', 'Read file')}: {args.get('file_path', '?')}",
                        "workspace_write_file":  f"{_tt('写入工作目录文件', 'Write file')}: {args.get('file_path', '?')}",
                        "workspace_edit_file":   f"{_tt('编辑工作目录文件', 'Edit file')}: {args.get('file_path', '?')}",
                        "workspace_delete_file": f"{_tt('删除工作目录文件', 'Delete file')}: {args.get('file_path', '?')}",
                        "workspace_move_file":   f"{_tt('移动工作目录文件', 'Move file')}: {args.get('source_path', '?')} → {args.get('destination_path', '?')}",
                        "workspace_bash":        f"{_tt('执行受限工作目录命令', 'Run sandboxed command')}: {args.get('command', '')[:80]}",
                       "browse_webpage":        f"{_tt('浏览网页', 'Browse page')}: {args.get('url', '')[:70]}",
                        "browser_search":        f"{_tt('浏览器搜索', 'Browser search')}: {args.get('query', '')[:50]}",
                        "browser_navigate":      f"{_tt('打开网页', 'Navigate')}: {args.get('url', '')[:70]}",
                        "browser_click":         f"{_tt('点击', 'Click')}: {args.get('text', '') or args.get('selector', '?')[:50]}",
                        "browser_fill":          f"{_tt('输入', 'Fill')} {args.get('value', '')[:30]} -> {args.get('selector', '?')[:40]}",
                        "browser_extract":       _tt("提取网页内容", "Extract page content"),
                        "browser_extract_tables": _tt("提取网页表格", "Extract page tables"),
                        "fetch_table":           f"{_tt('抓取网页表格', 'Fetch web tables')}: {args.get('url', '')[:70]}",
                        "browser_screenshot":     _tt("网页截图", "Screenshot"),
                        "browser_close":         _tt("关闭浏览器", "Close browser"),
                       "configure_hooks":       _tt("配置 Hooks 自动化", "Configure Hooks"),
                        "read_tool_result":      f"{_tt('读取工具结果', 'Read tool result')}: {args.get('artifact_id', '?')}",
                        "structured_output":     _tt("校验结构化输出", "Validate structured output"),
                        "load_analysis_skill":  f"{_tt('加载分析技能', 'Load skill')}: {args.get('name', '?')}",
                        "task_create":          f"{_tt('创建工作区任务', 'Create task')}: {args.get('title', '?')}",
                        "task_get":             f"{_tt('查看工作区任务', 'Get task')}: {args.get('task_id', '?')}",
                        "task_list":            _tt("列出工作区任务", "List tasks"),
                        "task_update":          f"{_tt('更新工作区任务', 'Update task')}: {args.get('task_id', '?')}",
                        "team_create":          f"{_tt('创建分析团队', 'Create team')}: {args.get('name', '?')}",
                        "team_delete":          f"{_tt('删除分析团队', 'Delete team')}: {args.get('name', '?')}",
                        "team_list":            _tt("列出分析团队", "List teams"),
                        "team_status":          f"{_tt('查看分析团队状态', 'Team status')}: {args.get('name', '?')}",
                        "send_message":         f"{_tt('发送团队消息', 'Send message')}: {args.get('recipient', '?')}",
                        "agent_create":         f"{_tt('构建子 Agent', 'Create agent')}: {args.get('name', '?')}",
                        "agent_task":           f"{_tt('查看或取消子任务', 'Inspect/cancel agent task')}: {args.get('task_id', '?')}",
                        "agent_delegate":       f"{_tt('委派分析任务', 'Delegate task')}: {args.get('description', '')[:40]}",
                        "plan_complete":        _tt("提交结构化计划", "Submit plan"),
                        "display_diagram":      f"{_tt('生成图表画布', 'Create diagram')}: {args.get('title', _tt('分析框架', 'framework'))}",
                        "edit_diagram":         f"{_tt('编辑图表画布', 'Edit diagram')}: {args.get('project_id', '?')}",
                        "get_diagram":          _tt("获取当前图表", "Get diagram"),
                    }
                    full_display = display_map.get(name, name)
                    if name.startswith('mcp__'):
                        full_display = f"{_tt('查询 MCP', 'Query MCP')}: {' / '.join(name.split('__', 2)[1:])}"
                    elif name == 'fetch_table' and str(args.get('url', '')).startswith('mcp://'):
                        importing = args.get('table_name') and not args.get('preview_only') and not args.get('evidence_rows')
                        full_display = (_tt('导入 MCP 表格', 'Import MCP table') if importing
                                        else _tt('预览 MCP 表格', 'Preview MCP table'))
                    expanded_detail = _format_tool_detail(
                        name, args, full_display,
                    )
                    if self._hook_engine:
                        hook_events, hook_prompts = self._run_hook_event(
                            "tool_call",
                            tool_name=name,
                            tool_args=dict(args or {}),
                        )
                        for hook_event in hook_events:
                            yield hook_event
                        _hook_prompt_backlog.extend(hook_prompts)
                        rejected = self._hook_engine.run_pre_tool_hooks(
                            self._hook_tool_context("pre_tool_use", name, args)
                        )
                        for notification in self._hook_engine.drain_notifications():
                            yield notification.to_event()
                        _hook_prompt_backlog.extend(self._drain_hook_prompt_messages())
                        if rejected:
                            reason = str(rejected.reason or "tool call rejected by hook")
                            log.warning("[hooks] rejected tool=%s hook=%s reason=%s", name, rejected.hook_id, reason)
                            _tool_t0 = time.monotonic()
                            yield {
                                "type": "tool_start",
                                "tool": name,
                                "call_id": tc.id,
                                "display": f"{self._tt('Hook 拦截', 'Hook blocked')}: {name}",
                                "detail": reason,
                                "validation": _sql_validation,
                                "purpose": _sql_purpose,
                            }
                            envelope = self._make_execution_tool_result(
                                name,
                                f"ERROR: Tool call rejected by hook {rejected.hook_id}: {reason}",
                                ok=False,
                                error=f"hook_rejected:{rejected.hook_id}",
                                debug={
                                    "elapsed_seconds": round(time.monotonic() - _tool_t0, 3),
                                    "args_preview": {k: str(v)[:80] for k, v in args.items() if k != "slides"},
                                    "hook_id": rejected.hook_id,
                                },
                                session_id=self._session_id,
                                runtime=self._workspace_runtime(),
                                args=args,
                            )
                            yield {
                                "type": "tool_audit",
                                "tool": name,
                                "call_id": tc.id,
                                "ok": False,
                                "error": envelope.error,
                                "summary": envelope.summary,
                                "content": str(envelope.data),
                                "sources": envelope.sources,
                                "artifacts": envelope.artifacts,
                                "elapsed_seconds": envelope.debug.get("elapsed_seconds"),
                                "args_preview": envelope.debug.get("args_preview", {}),
                                "validation": _sql_validation,
                            }
                            messages.append({
                                "role": "tool",
                                "tool_call_id": tc.id,
                                "content": envelope.to_model_text() + _note_tool_failure(name, args, runtime_fault=False),
                            })
                            yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                            yield {"type": "agent_activity", "message": self._tt("正在思考下一步…", "Thinking…")}
                            continue
                    yield {
                        "type": "tool_start",
                        "tool": name,
                        "call_id": tc.id,
                        "display": full_display[:60] + ("…" if len(full_display) > 60 else ""),
                        "detail": expanded_detail,
                        "validation": _sql_validation,
                        "purpose": _sql_purpose,
                    }
                    _parsed_tools.append((tc, name, args))
                    _route.record(name)

                # A different tool can change the data, task or semantic scope.
                if _finish_guide is not None and any(
                    name not in {"get_schema", "get_table_detail", "query_data", "read_tool_result"}
                    for _tc, name, _args in _parsed_tools
                ):
                    self._turn_state().pop("finish_reports", None)
                    _finish_guide = None

                # A knowledge lookup can select this context's immutable
                # semantic definition snapshot. Apply that transition in order.
                if should_parallelize_batch(_parsed_tools) and not any(
                    name == "query_knowledge" for _tc, name, _args in _parsed_tools
                ):
                    from concurrent.futures import ThreadPoolExecutor, as_completed

                    def _run_parallel_tool(item):
                        tc, name, args = item
                        self._authorize_tool(name, args)
                        t0 = time.monotonic()
                        sources: list[dict] = []
                        artifacts: list[dict] = []
                        if name == "query_knowledge":
                            raw, refs = self._tool_query_knowledge_with_refs(
                                question=args.get("question", ""), definition_ref=args.get("definition_ref"),
                            )
                            sources = refs
                            events = [{
                                "type": "knowledge_refs",
                                "call_id": tc.id,
                                "refs": refs,
                                "query": args.get("question", ""),
                            }]
                        elif name == "get_table_detail":
                            raw = self._tool_get_table_detail(
                                table_name=args.get("table_name", ""),
                                table_names=args.get("table_names"),
                            )
                            events = []
                        elif name == "select_chart":
                            raw = self._tool_select_chart(
                                user_intent=args.get("user_intent", ""),
                                available_columns=args.get("available_columns", []),
                            )
                            events = []
                            events = []
                        else:
                            raw = f"Unknown parallel tool: {name}"
                            events = []
                        envelope = self._make_execution_tool_result(
                            name,
                            raw,
                            sources=sources,
                            artifacts=artifacts,
                            debug={
                                "elapsed_seconds": round(time.monotonic() - t0, 3),
                                "args_preview": {
                                    k: str(v)[:80] for k, v in args.items()
                                    if k != "slides"
                                },
                                "parallel": True,
                            },
                            session_id=self._session_id,
                            runtime=_ws_runtime,
                            args=args,
                        )
                        return tc, name, envelope, events

                    # IO-bound parallel tool calls (LLM/MCP/knowledge lookups spend
                    # most time waiting on network). 4 → 8: GIL released during IO,
                    # no DuckDB writes here, so higher concurrency is pure win.
                    with ThreadPoolExecutor(max_workers=min(8, len(_parsed_tools))) as ex:
                        futures = [self._submit_execution_worker(ex, _run_parallel_tool, item) for item in _parsed_tools]
                        parallel_results = [f.result() for f in as_completed(futures)]

                    result_by_id = {tc.id: (tc, name, env, events)
                                    for tc, name, env, events in parallel_results}
                    for tc, name, _args in _parsed_tools:
                        _tc, _name, envelope, events = result_by_id[tc.id]
                        _remember_turn_tool_result_artifacts(
                            _allowed_tool_result_artifacts,
                            envelope.artifacts,
                            session_id=self._session_id,
                            limit=max(20, len(_allowed_tool_result_artifacts) + len(envelope.artifacts)),
                        )
                        for event in events:
                            yield event
                        yield {
                            "type": "tool_audit",
                            "tool": name,
                            "call_id": tc.id,
                            "ok": envelope.ok,
                            "error": envelope.error,
                            "summary": envelope.summary,
                            "content": str(envelope.data),
                            "sources": envelope.sources,
                            "artifacts": envelope.artifacts,
                            "elapsed_seconds": envelope.debug.get("elapsed_seconds"),
                            "args_preview": envelope.debug.get("args_preview", {}),
                            "mcp_summary_contract": envelope.debug.get("mcp_summary_contract"),
                            "parallel": True,
                            "validation": None,
                        }
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": envelope.to_model_text(),
                        })
                        hook_events, hook_prompts = self._run_post_tool_hooks(name, _args, envelope)
                        for hook_event in hook_events:
                            yield hook_event
                        _hook_prompt_backlog.extend(hook_prompts)
                        yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                        yield {"type": "agent_activity", "message": self._tt("正在思考下一步…", "Thinking…")}
                    hook_msg = self._hook_prompt_system_message(_hook_prompt_backlog)
                    if hook_msg:
                        messages.append(hook_msg)
                    continue

                # Only calls that passed the per-call authorization and hooks can
                # participate. Recheck the actual union before sending it to MCP.
                _shared_reads = _mcp_intake.plan(_parsed_tools, _route.grants, self._hook_engine)
                for _call_index, (tc, name, args) in enumerate(_parsed_tools):
                    _shared_read = _shared_reads.get(_call_index)
                    if _shared_read is not None:
                        args = _shared_read.args
                    self._authorize_tool(name, args)
                    _args_preview = {k: str(v)[:80] for k, v in args.items() if k != "slides"}
                    if name.startswith('mcp__'):
                        _args_preview = {k: '[omitted]' for k in args}
                    log.info("[tool] %s  args=%s", name, _args_preview)
                    _tool_t0 = time.monotonic()
                    tool_sources: list[dict] = []
                    tool_artifacts: list[dict] = []
                    query_result_shape: dict = {}
                    _captured_reads = []  # never attach DataFrames to messages, recovery or audit

                    # Mark KB as checked if the model explicitly called it
                    if name == "query_knowledge":
                        _kb_checked_this_turn = True

                    try:
                        if name in WEB_TOOLS and name not in {"fetch_table", "browser_extract_tables"}:
                            _web.before(name, args)
                        if name == "select_chart":
                            tool_result = self._tool_select_chart(
                                user_intent=args.get("user_intent", ""),
                                available_columns=args.get("available_columns", []),
                            )
                        elif name == "query_knowledge":
                            tool_result, kb_refs = self._tool_query_knowledge_with_refs(
                                question=args.get("question", ""), definition_ref=args.get("definition_ref"),
                            )
                            tool_sources = kb_refs
                            yield {
                                "type": "knowledge_refs",
                                "call_id": tc.id,
                                "refs": kb_refs,
                                "query": args.get("question", ""),
                            }
                        elif name == "memory_read":
                            tool_result = read_memory(
                                args.get("name", ""), user_id=self._user_id,
                                workspace_id=self._workspace_id,
                            )
                        elif name == "prepare_training":
                            tool_result = self._tool_prepare_training(args)
                        elif name == "get_schema":
                            tool_result = self._tool_get_schema()
                        elif name == "workspace_status":
                            tool_result = self._tool_workspace_status()
                        elif name == "get_table_detail":
                            tool_result = self._tool_get_table_detail(
                                table_name=args.get("table_name", ""),
                                table_names=args.get("table_names"),
                            )
                        elif name == "create_analysis_table":
                            tool_result, tool_sources = yield from self._tool_create_analysis_table_with_jobs(
                                sql=args.get("sql", ""),
                                table_name=args.get("table_name", "analysis_data"),
                            )
                            yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources}
                        elif name == "delete_analysis_tables":
                            tool_result = self._tool_delete_analysis_tables(
                                table_names=args.get("table_names", []),
                                confirm=_as_bool_arg(args.get("confirm", False)),
                            )
                        elif name == "query_data":
                            tool_result, tool_sources = yield from self._tool_query_data_with_jobs(
                                args.get("sql", ""), observe_result=query_result_shape.update,
                                result_grain=(
                                    args.get("result_grain") if _sql_review_mode == "entity_grain" else None
                                ),
                                result_contract=(
                                    _fixed_query_contract if _uses_fixed_query_contract
                                    else args.get("result_contract")
                                    if _sql_review_mode in ("output_contract", "metric_binding") else None
                                ),
                                check_metric_binding=_check_metric_binding,
                                **({'capture_read': _captured_reads.append} if _delivery is not None
                                   and 'export_query_result' in _visible_tool_names else {}),
                            )
                            yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources}
                        elif name in ('export_query_result', 'verify_deliverables'):
                            if _delivery is None or name not in _visible_tool_names:
                                raise ValueError('No authorized file request in this turn')
                            if name == 'verify_deliverables':
                                if args:
                                    raise ValueError('verify_deliverables accepts no path or other arguments')
                                tool_result = _delivery.verify()
                                _stale_exports = _delivery.stale_exports()
                                if _stale_exports:
                                    tool_result['stale_after_newer_query'] = _stale_exports
                                    if _delivery.latest_ref:
                                        tool_result['latest_result_ref'] = _delivery.latest_ref
                            else:
                                def _rerun_for_export(_src, _sql):
                                    if not re.match(r'(?i)^\s*(?:select|with)\b', str(_sql or '')):
                                        raise ValueError('Only read-only SELECT queries can be re-run for export.')
                                    _rsrc, _rframe, _rerr = self._execute_routed_query(_sql)
                                    return _rframe, _rerr
                                tool_result = _delivery.export(
                                    args, [*(self._all_sources or [self.data_source]), self._merged_source],
                                    self._execution_checkpoint, rerun=_rerun_for_export,
                                )
                                tool_artifacts.append(_delivery.receipts[tool_result['filename']])
                        elif name == "run_analysis":
                            tool_result, tool_sources = yield from self._tool_run_analysis_with_refs(
                                analysis_name=args.get("analysis_name", ""),
                                sql=args.get("sql", ""),
                                target_column=args.get("target_column", ""),
                                groupby_column=args.get("groupby_column", ""),
                                n_deciles=int(args.get("n_deciles", 10)),
                                analysis_options=args.get("analysis_options", {}),
                            )
                            tool_artifacts.extend(self._analysis_result_artifacts)
                            yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources}
                        elif name == "generate_chart":
                            chart, tool_sources = yield from self._tool_generate_chart_with_refs(
                                chart_type=args.get("chart_type", "Bar_Chart"),
                                sql=args.get("sql", ""),
                                field_mapping=args.get("field_mapping", {}),
                                title=args.get("title", ""),
                                highlight=args.get("highlight", ""),
                                size=args.get("size", ""),
                                color_scheme=args.get("color_scheme", ""),
                            )
                            if "html" in chart:
                                # spec 边车：记录可复现的完整生成参数。chat.py 落盘
                                # {cid}.spec.json，供 PNG 导出取默认尺寸、图表迭代
                                # 与审计复现使用
                                chart_spec = {
                                    "chart_type": str(args.get("chart_type") or ""),
                                    "sql": str(args.get("sql") or ""),
                                    "field_mapping": args.get("field_mapping") or {},
                                    "title": str(args.get("title") or ""),
                                    "highlight": str(args.get("highlight") or ""),
                                    "size": str(args.get("size") or "chat"),
                                    "color_scheme": str(chart.get("color_scheme") or "mckinsey"),
                                    "rows": chart.get("rows"),
                                }
                                pending_charts.append({
                                    "html": chart["html"],
                                    "title": args["title"],
                                    "chart_type": args["chart_type"],
                                    "spec": chart_spec,
                                })
                                yield {
                                    "type": "chart_placeholder",
                                    "index": len(pending_charts) - 1,
                                }
                                tool_result = (
                                    f"Chart generated: {args['title']} "
                                    f"({args['chart_type']}). "
                                    "It is displayed to the user."
                                )
                                # QC 警告回传：LLM 可据此自我修正（top-N 聚合、
                                # 过滤 NULL、重命名重复系列）并重新 generate_chart
                                if chart.get("warnings"):
                                    tool_result += " QC warnings (fix with a new "
                                    "generate_chart call if meaningful): " + "; ".join(
                                        str(w) for w in chart["warnings"]
                                    )
                                tool_artifacts = [{
                                    "type": "chart",
                                    "name": args["title"],
                                    "chart_type": args["chart_type"],
                                }]
                                yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources}
                            else:
                                tool_result = f"Chart failed: {chart.get('error', 'unknown')}"
                        elif name == "profile_data":
                            result = yield from self._tool_profile_data_with_jobs(
                                table_name=args.get("table_name", ""),
                                columns=args.get("columns", []),
                            )
                            for html in result.get("charts", []):
                                pending_charts.append({
                                    "html": html,
                                    "title": f"数据概况分布图 {len(pending_charts) + 1}",
                                    "chart_type": "profile",
                                    "spec": {
                                        "chart_type": "profile",
                                        "table_name": str(args.get("table_name") or ""),
                                        "columns": args.get("columns") or [],
                                    },
                                })
                                yield {
                                    "type": "chart_placeholder",
                                    "index": len(pending_charts) - 1,
                                }
                            tool_result = result.get("text", "数据概况生成失败。")
                            tool_sources = result.get("sources", [])
                        elif name == "clean_data":
                            tool_result = yield from self._tool_clean_data_with_jobs(
                                operation=args.get("operation", ""),
                                table_name=args.get("table_name", ""),
                                columns=args.get("columns"),
                                fill_method=args.get("fill_method", "mean"),
                                lower_pct=float(args.get("lower_pct", 1)),
                                upper_pct=float(args.get("upper_pct", 99)),
                                trim_column=args.get("trim_column", ""),
                                min_val=args.get("min_val"),
                                max_val=args.get("max_val"),
                                output_table=args.get("output_table", "cleaned_data"),
                            )
                        elif name == "export_excel":
                            tool_result = yield from self._tool_export_excel_with_jobs(
                                tables=args.get("tables", []),
                                filename=args.get("filename", ""),
                            )
                        elif name == "export_report":
                            tool_result = yield from self._tool_export_report_with_jobs(
                                title=args.get("title", "分析报告"),
                                sections=args.get("sections", []),
                            )
                        elif name == "propose_excel_export":
                            result = self._tool_propose_excel_export(
                                tables=args.get("tables", ["*"]),
                                filename=args.get("filename", ""),
                                summary=args.get("summary", ""),
                            )
                            yield {
                                "type": "excel_outline",
                                "tables": result["tables"],
                                "filename": result["filename"],
                                "markdown": result["markdown"],
                            }
                            tool_result = "导出计划已展示给用户，等待其通过按钮确认或修改。请不要输出任何文字。"
                            _outline_proposed = True
                        elif name == "propose_report_outline":
                            result = self._tool_propose_report_outline(
                                title=args.get("title", "分析报告"),
                                sections=args.get("sections", []),
                            )
                            yield {
                                "type": "report_outline",
                                "title": result["title"],
                                "sections": result["sections"],
                                "markdown": result["markdown"],
                            }
                            tool_result = "报告大纲已展示给用户，等待其通过按钮确认或修改。请不要输出任何文字。"
                            _outline_proposed = True
                        elif name == "set_ppt_color_scheme":
                            tool_result = self._tool_set_ppt_color_scheme(
                                scheme=args.get("scheme", "mckinsey"),
                            )
                            yield {
                                "type": "ppt_scheme",
                                "scheme": self.ppt_color_scheme,
                            }
                        elif name == "propose_ppt_outline":
                            _ppt_slides = args.get("slides", [])
                            if not _ppt_slides:
                                tool_result = (
                                    "ERROR: slides array is empty. You MUST provide a "
                                    "slides array with 8-15 slide objects. Re-read the "
                                    "query results above and call propose_ppt_outline "
                                    "again with a complete slides list."
                                )
                            else:
                                result = self._tool_propose_ppt_outline(
                                    title=args.get("title", "演示文稿"),
                                    slides=_ppt_slides,
                                )
                                yield {
                                    "type": "ppt_outline",
                                    "title": result["title"],
                                    "slides": result["slides"],
                                    "markdown": result["markdown"],
                                }
                                tool_result = "大纲已展示给用户，等待其通过按钮确认或修改。"
                                _outline_proposed = True
                        elif name == "generate_ppt":
                            tool_result = yield from self._tool_generate_ppt_with_jobs(
                                title=args.get("title", "Presentation"),
                                slides=args.get("slides", []),
                                filename=args.get("filename", ""),
                            )
                        elif name == "propose_dashboard_outline":
                            _dash_widgets = args.get("widgets", [])
                            if not _dash_widgets:
                                tool_result = (
                                    "ERROR: widgets array is empty. You MUST provide a "
                                    "widgets array with at least 1 widget object. Re-read "
                                    "the data schema and call propose_dashboard_outline "
                                    "again with a complete widgets list."
                                )
                            elif not (getattr(self, "_all_sources", None) or self.data_source):
                                result = self._tool_propose_dashboard_outline(
                                    name=args.get("name", "数据看板"),
                                    widgets=_dash_widgets,
                                )
                                yield {
                                    "type": "dashboard_outline",
                                    "name": result["name"],
                                    "widgets": result["widgets"],
                                    "markdown": result["markdown"],
                                }
                                tool_result = "看板大纲已展示给用户，等待其通过按钮确认或修改。请不要输出任何文字。"
                                _outline_proposed = True
                            else:
                                # Validate every widget SQL before showing outline
                                _sql_errors = []
                                for _w in _dash_widgets:
                                    _wsql = _w.get("sql", "").strip()
                                    if not _wsql:
                                        _sql_errors.append(
                                            f"Widget '{_w.get('title', '?')}' has empty SQL."
                                        )
                                        continue
                                    _guard_error = _validate_tool_args(
                                        "query_data",
                                        {"sql": _wsql},
                                        allowed_roots=self._sql_fallback_roots(),
                                        workspace_authorization=self._workspace_path_authorization(),
                                    )
                                    if _guard_error:
                                        _sql_errors.append(
                                            f"Widget '{_w.get('title', '?')}': {_guard_error}"
                                        )
                                        continue
                                    # Wrap in a subquery with LIMIT 1 to keep validation cheap
                                    _test_sql = (
                                        f"SELECT * FROM ({_wsql}) AS __val__ LIMIT 1"
                                    )
                                    try:
                                        _rsrc, _df, _err = self._execute_routed_query(_test_sql)
                                    except Exception as _exc:
                                        _err = str(_exc)
                                    if _err:
                                        _sql_errors.append(
                                            f"Widget '{_w.get('title', '?')}': {_err}"
                                        )
                                if _sql_errors:
                                    _real_schema = self._tool_get_schema() if hasattr(self, "_tool_get_schema") else ""
                                    tool_result = (
                                        "ERROR: The following widget SQL queries are invalid — "
                                        "they reference tables or columns that do NOT exist in "
                                        "the actual data source. You MUST fix them and call "
                                        "propose_dashboard_outline again.\n\n"
                                        "FAILED QUERIES:\n"
                                        + "\n".join(f"  - {e}" for e in _sql_errors)
                                        + (f"\n\nREAL SCHEMA:\n{_real_schema}" if _real_schema else "")
                                    )
                                else:
                                    result = self._tool_propose_dashboard_outline(
                                        name=args.get("name", "数据看板"),
                                        widgets=_dash_widgets,
                                    )
                                    yield {
                                        "type": "dashboard_outline",
                                        "name": result["name"],
                                        "widgets": result["widgets"],
                                        "markdown": result["markdown"],
                                    }
                                    tool_result = "看板大纲已展示给用户，等待其通过按钮确认或修改。请不要输出任何文字。"
                                    _outline_proposed = True
                        elif name == "generate_dashboard":
                            tool_result = yield from self._tool_generate_dashboard_with_jobs(
                                name=args.get("name", "数据看板"),
                                widgets=args.get("widgets", []),
                                color_scheme=args.get("color_scheme", ""),
                            )
                        elif name == "ask_user":
                            yield {
                                "type": "ask_user",
                                "question": args.get("question", ""),
                                "options": args.get("options", []),
                                "multi_select": _as_bool_arg(args.get("multi_select", False)),
                            }
                            if command == "dashboard":
                                tool_result = (
                                    "问题已展示给用户，等待用户回答后继续。请不要输出任何文字。\n"
                                    "[NEXT STEP] 当用户回答后，立即调用 propose_dashboard_outline "
                                    "生成看板大纲。不要再调用 ask_user。"
                                )
                            else:
                                tool_result = (
                                    "问题已展示给用户，等待用户回答后继续。请不要输出任何文字。"
                                )
                            _ask_user_issued = True
                        elif name == "browse_webpage":
                            tool_result = browse_webpage(
                                args.get("url", ""), max_chars=int(args.get("max_chars", 12000) or 12000),
                                research=_web.intent in {"data", "read", "import"},
                            )
                        elif name == "browser_search":
                            tool_result = browser_search(
                                args.get("query", ""),
                                engine=args.get("engine", "google"),
                            )
                        elif name == "browser_navigate":
                            tool_result = browser_navigate(args.get("url", ""))
                        elif name == "browser_click":
                            tool_result = browser_click(
                                args.get("selector", ""),
                                text=args.get("text", ""),
                            )
                        elif name == "browser_fill":
                            tool_result = browser_fill(
                                args.get("selector", ""),
                                args.get("value", ""),
                            )
                        elif name == "browser_extract":
                            tool_result = browser_extract(
                                max_chars=int(args.get("max_chars", 8000) or 8000),
                            )
                        elif name in {"fetch_table", "browser_extract_tables"}:
                            tool_result = _web.execute(
                                name, args, extract_browser=browser_extract_tables,
                                register=self._tool_register_extracted_source,
                            )
                            if tool_result.get("registered"):
                                _has_sources = True
                                tool_sources = [{
                                    "type": "MCP 数据表" if tool_result["source_url"].startswith('mcp://') else "网页原表",
                                    "title": tool_result["source_name"], "source": tool_result["source_url"],
                                    **({} if tool_result["source_url"].startswith('mcp://') else {"url": tool_result["source_url"]}),
                                    "source_id": tool_result["source_id"], "fetched_at": tool_result["fetched_at"],
                                    "snippet": ", ".join(tool_result["table_names"]),
                                }]
                                yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources,
                                       "registered_source_id": tool_result["source_id"]}
                        elif name == "browser_screenshot":
                            _ss_dir = content_data_path("outputs", "browser_screenshots")
                            os.makedirs(_ss_dir, exist_ok=True)
                            _ss_path = os.path.join(
                                _ss_dir, f"browser_{int(time.time())}.png")
                            tool_result = browser_screenshot(_ss_path)
                        elif name == "browser_close":
                            tool_result = browser_close()
                        elif name == "configure_hooks":
                            if not getattr(self, "_local_execution_allowed", False):
                                raise ValueError("远程会话禁止修改本机 Hooks 配置（请在本机界面操作，或由管理员显式开启 BAA_ALLOW_REMOTE_EXEC=1）。")
                            tool_result = configure_hooks_from_agent(
                                args.get("settings"),
                                merge=_as_bool_arg(args.get("merge", True)),
                                reason=args.get("reason", ""),
                                confirm_command_hooks=_as_bool_arg(
                                    args.get("confirm_command_hooks", False)
                                ),
                                local_execution_allowed=self._local_execution_allowed,
                            )
                        elif name == "create_feishu_bitable":
                            from data.feishu_bitable_service import create_bitable

                            bitable = create_bitable(
                                name=args.get("name", ""),
                                table_name=args.get("table_name", "数据表"),
                                fields=args.get("fields", []),
                                records=args.get("records", []),
                                folder_token=args.get("folder_token", ""),
                            )
                            tool_result = json.dumps({
                                "ok": True,
                                "message": "飞书多维表格已创建。请把 url 作为可点击链接交付给用户。",
                                **bitable,
                            }, ensure_ascii=False)
                        elif name == "list_feishu_bitable_tables":
                            from data.feishu_bitable_service import list_bitable_tables

                            result = list_bitable_tables(bitable=args.get("bitable", ""))
                            tool_result = json.dumps({"ok": True, **result}, ensure_ascii=False)
                        elif name == "load_feishu_bitable":
                            from api.state import session_manager
                            from data.feishu_bitable_service import read_bitable_records
                            from data.sources.feishu_bitable import FeishuBitableDataSource

                            result = read_bitable_records(
                                bitable=args.get("bitable", ""),
                                table_id=args.get("table_id", ""),
                                max_records=args.get("max_records") or 500,
                            )
                            source_name = str(args.get("source_name") or "").strip()
                            source_name = source_name or f"飞书多维表格 {result['table_id']}"
                            source = FeishuBitableDataSource(
                                result["records"], source_name, result["table_id"],
                            )
                            session = session_manager.get(self._session_id)
                            if session is None:
                                raise RuntimeError("当前会话已失效，请刷新页面后重试")
                            source_id = session.add_source(source)
                            # This turn began before the Bitable was loaded, so
                            # refresh the agent's source view as well.  The next
                            # tool round can immediately use normal SQL/analysis
                            # tools; later turns rebuild from the session source.
                            self.data_source = source
                            self._all_sources = [*self._all_sources, source]
                            self._combined_schema = session.get_combined_schema()
                            self._schema_cache = self._combined_schema
                            self._schema_cache_question = None
                            self._merged_source = session.get_merged_source()
                            _has_sources = True
                            tool_result = json.dumps({
                                "ok": True,
                                "message": "飞书多维表格已作为 SQL 数据源接入当前对话；现在可直接查询、分析、制图或生成报告。",
                                "source_id": source_id,
                                "source_name": source_name,
                                "schema": self._combined_schema,
                                **{key: value for key, value in result.items() if key != "records"},
                            }, ensure_ascii=False)
                        elif name == "append_feishu_bitable_records":
                            from data.feishu_bitable_service import append_bitable_records

                            result = append_bitable_records(
                                bitable=args.get("bitable", ""),
                                table_id=args.get("table_id", ""),
                                records=args.get("records", []),
                            )
                            tool_result = json.dumps({
                                "ok": True,
                                "message": "分析结果已追加写入飞书多维表格。请把 url 作为可点击链接交付给用户。",
                                **result,
                            }, ensure_ascii=False)
                        elif name == "update_feishu_bitable_record":
                            from data.feishu_bitable_service import update_bitable_record

                            result = update_bitable_record(
                                bitable=args.get("bitable", ""),
                                table_id=args.get("table_id", ""),
                                record_id=args.get("record_id", ""),
                                fields=args.get("fields", {}),
                            )
                            tool_result = json.dumps({
                                "ok": True,
                                "message": "飞书多维表格记录已更新。请把 url 作为可点击链接交付给用户。",
                                **result,
                            }, ensure_ascii=False)
                        elif name == "read_tool_result":
                            tool_result = self._read_controlled_result(
                                args, allowed_artifacts=_allowed_tool_result_artifacts,
                            )
                        elif name == "search_mcp_tools":
                            _still_live = _mcp_intake.live(_route.grants)
                            matches = search_mcp_catalog(
                                [entry for entry in _mcp_catalog if entry['name'] not in _mcp_intake.failed
                                 and _still_live.get(entry['name']) == _route.grants.get(entry['name'])],
                                args.get("query", ""),
                                server=args.get("server", ""),
                                limit=args.get("limit", 5),
                            )
                            for item in matches:
                                discovered_name = item["name"]
                                if discovered_name in _turn_discovered_mcp:
                                    _turn_discovered_mcp.remove(discovered_name)
                                _turn_discovered_mcp.append(discovered_name)
                            _turn_discovered_mcp[:] = _turn_discovered_mcp[-10:]
                            recorder = getattr(self, "_mcp_discovery_recorder", None)
                            if recorder is not None:
                                recorder(
                                    [item["name"] for item in matches],
                                    _mcp_catalog_version,
                                )
                            tool_result = {
                                "query": args.get("query", ""),
                                "catalog_version": _mcp_catalog_version,
                                "matches": matches,
                                "hint": (
                                    "Matched tools will be available on the next model step."
                                    if matches else
                                    "No connected MCP tool matched this query."
                                ),
                            }
                        elif name == "workspace_bash":
                            tool_result = WorkspaceBashService(
                                self._session_id, workspace_id=self._workspace_id,
                                local_execution_allowed=self._local_execution_allowed,
                            ).execute(
                                args.get("command", ""), args.get("timeout", 30),
                                confirm=_as_bool_arg(args.get("confirm", False)),
                            )
                        elif name.startswith("workspace_"):
                            ws_tools = self._workspace_files()
                            if name == "workspace_glob":
                                tool_result = ws_tools.glob(
                                    args.get("pattern", "**/*"), args.get("path", ""),
                                    args.get("max_results", 20), args.get("cursor", 0),
                                )
                            elif name == "workspace_grep":
                                tool_result = ws_tools.grep(
                                    args.get("pattern", ""), args.get("path", "."),
                                    args.get("include", "*"), args.get("max_results", 20),
                                )
                            elif name == "workspace_read_file":
                                tool_result = ws_tools.read_file(
                                    args.get("file_path", ""),
                                    args.get("offset", 0),
                                    args.get("limit", 200),
                                    args.get("sheet_name", ""),
                                )
                            elif name == "workspace_write_file":
                                tool_result = ws_tools.write_file(args.get("file_path", ""), args.get("content", ""))
                            elif name == "workspace_edit_file":
                                tool_result = ws_tools.edit_file(
                                    args.get("file_path", ""), args.get("old_string", ""), args.get("new_string", "")
                                )
                            elif name == "workspace_delete_file":
                                tool_result = ws_tools.delete_file(
                                    args.get("file_path", ""), confirm=_as_bool_arg(args.get("confirm", False))
                                )
                            elif name == "workspace_move_file":
                                tool_result = ws_tools.move_file(
                                    args.get("source_path", ""), args.get("destination_path", ""),
                                    confirm_overwrite=_as_bool_arg(args.get("confirm_overwrite", False)),
                                )
                            else:
                                tool_result = "Unknown workspace tool"
                        elif name in {"workflow_recommend", "workflow_create", "workflow_create_custom", "workflow_list", "workflow_start", "workflow_status"}:
                            from agent.tools.workflow import execute_workflow_tool
                            tool_result = execute_workflow_tool(
                                name, self._session_id, args,
                            )
                        elif name == "structured_output":
                            tool_result = structured_output(args.get("output"), args.get("required_fields"))
                        elif name == "load_analysis_skill":
                            skill = self._get_skill_def(args.get("name", ""))
                            if skill:
                                loaded_activation = SkillExecutor().activate(skill, user_message)
                                skill_activation = loaded_activation
                                tool_result = (
                                    f"[SKILL LOADED: {skill.name}]\n\n"
                                    f"{loaded_activation.prompt}\n\n"
                                    f"[NEXT STEP] Follow the skill instructions above for the current user request. "
                                    f"Do NOT call load_analysis_skill again."
                                )
                                yield {"type": "skill_activated", "name": skill.name}
                                if skill.source == "builtin":
                                    trusted_skill_name = skill.name
                                    if not command and skill.name in {"export", "report", "ppt", "dashboard"}:
                                        command = skill.name
                                elif skill.source == "workflow":
                                    trusted_skill_name = "workflow"
                                log.info(
                                    "[skills] dynamic activation name=%s source=%s requested_tools=%s trusted=%s command=%s",
                                    skill.name,
                                    skill.source,
                                    sorted(loaded_activation.requested_tools),
                                    trusted_skill_name or "-",
                                    command or "-",
                                )
                            else:
                                tool_result = "ERROR: unknown analysis skill. Check available skills in the system prompt."
                        elif name.startswith("task_"):
                            task_store = WorkspaceTaskStore(
                                self._session_id, workspace_id=self._workspace_id,
                            )
                            if name == "task_create":
                                tool_result = task_store.create(
                                    args.get("title", ""), args.get("description", ""), args.get("assignee", ""),
                                    args.get("blocks"), args.get("blocked_by"),
                                )
                            elif name == "task_get":
                                tool_result = task_store.get(args.get("task_id", ""))
                            elif name == "task_list":
                                tool_result = task_store.list(args.get("status", ""), args.get("assignee", ""))
                            elif name == "task_update":
                                tool_result = task_store.update(
                                    args.get("task_id", ""), status=args.get("status"),
                                    assignee=args.get("assignee"), description=args.get("description"),
                                    add_blocks=args.get("add_blocks"), add_blocked_by=args.get("add_blocked_by"),
                                )
                        elif name in {
                            "team_create", "team_delete", "team_list", "team_status",
                            "send_message", "agent_create", "agent_task", "agent_delegate", "team_plan_create", "team_delegate",
                        }:
                            team_store = WorkspaceTeamStore(
                                self._session_id, workspace_id=self._workspace_id,
                            )
                            if name == "agent_create":
                                team_name = str(args.get("team_name") or "default")
                                tool_result = team_store.create_agent(
                                    args.get("name", ""), team_name=team_name,
                                    role=str(args.get("role") or "analyst"),
                                    instructions=str(args.get("instructions") or ""),
                                    profile=str(args.get("profile") or "inherit"),
                                )
                                team_name, member_name = tool_result["team"], tool_result["member"]["name"]
                                rpc_path = "/api/session/{}/teams/{}/agents/{}/a2a".format(*(
                                    urllib.parse.quote(value, safe="") for value in (self._session_id, team_name, member_name)
                                ))
                                tool_result["protocol"] = "a2a/1.0"
                                tool_result["rpc_path"] = rpc_path
                                tool_result["discovery_path"] = rpc_path.removesuffix("/a2a") + "/.well-known/agent-card.json"
                                yield {
                                    "type": "team_event", "event": "agent_created", "team": team_name,
                                    "member": member_name, "reused": tool_result["reused"],
                                }
                            elif name == "agent_task":
                                action = str(args.get("action") or "get")
                                if action not in {"get", "cancel"}:
                                    raise ValueError("agent_task action must be get or cancel")
                                operation = team_store.cancel_task if action == "cancel" else team_store.get_task
                                tool_result = operation(args.get("team_name", ""), args.get("task_id", ""))
                                yield {"type": "team_event", "event": "task_" + action, "team": args.get("team_name", ""), "task": tool_result}
                            elif name == "team_create":
                                tool_result = team_store.create(
                                    args.get("name", ""), args.get("description", ""), args.get("members", [])
                                )
                                yield {
                                    "type": "team_event",
                                    "event": "team_created",
                                    "team": tool_result.get("name", args.get("name", "")),
                                    "scope": getattr(team_store, "scope", ""),
                                    "team_status": tool_result,
                                }
                            elif name == "team_delete":
                                tool_result = team_store.delete(
                                    args.get("name", ""),
                                    require_inactive=True,
                                    force=_as_bool_arg(args.get("force")),
                                )
                                yield {
                                    "type": "team_event",
                                    "event": "team_deleted",
                                    "team": tool_result.get("deleted", args.get("name", "")),
                                    "scope": getattr(team_store, "scope", ""),
                                }
                            elif name == "team_list":
                                tool_result = team_store.list()
                                yield {
                                    "type": "team_event",
                                    "event": "teams_listed",
                                    "scope": getattr(team_store, "scope", ""),
                                    "count": len(tool_result),
                                }
                            elif name == "team_status":
                                tool_result = team_store.status(args.get("name", ""))
                                yield {
                                    "type": "team_event",
                                    "event": "team_status",
                                    "team": tool_result.get("name", args.get("name", "")),
                                    "scope": getattr(team_store, "scope", ""),
                                    "team_status": tool_result,
                                }
                            elif name == "send_message":
                                tool_result = team_store.send_message(
                                    args.get("team_name", ""), args.get("recipient", ""), args.get("message", "")
                                )
                                yield {
                                    "type": "team_event",
                                    "event": "message_sent",
                                    "team": args.get("team_name", ""),
                                    "recipient": args.get("recipient", ""),
                                    "scope": getattr(team_store, "scope", ""),
                                    "sent": tool_result.get("sent", 0),
                                    "messages": tool_result.get("messages", []),
                                }
                            elif name == "team_plan_create":
                                from agent.teams.dynamic_plans import DynamicTeamPlanStore

                                team_name = str(args.get("team_name", "")).strip()
                                assignments = args.get("assignments") or []
                                if not team_name or not isinstance(assignments, list):
                                    raise ValueError("team_plan_create requires team_name and assignments")
                                dynamic_plan_store = DynamicTeamPlanStore(
                                    self._session_id, workspace_id=self._workspace_id,
                                )
                                dynamic_plan = dynamic_plan_store.create(
                                    team_name, str(args.get("goal") or "团队动态协作")[:4000],
                                    assignments, created_by="lead", status="planned",
                                    max_total_tokens=args.get("max_total_tokens"),
                                )
                                tool_result = {
                                    "plan": dynamic_plan,
                                    "execution_instruction": "After user confirmation, call team_delegate with this plan_id.",
                                }
                                yield {
                                    "type": "team_event", "event": "dynamic_plan_created",
                                    "team": team_name, "plan": dynamic_plan, "parallel": False,
                                }
                            elif name == "team_delegate":
                                from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed

                                team_name = str(args.get("team_name", "")).strip()
                                assignments = args.get("assignments", [])
                                if isinstance(assignments, str):
                                    try:
                                        assignments = json.loads(assignments)
                                    except json.JSONDecodeError:
                                        try:
                                            assignments = ast.literal_eval(assignments)
                                        except (ValueError, SyntaxError):
                                            assignments = []
                                if not isinstance(assignments, list):
                                    assignments = []
                                assignments = [
                                    item for item in assignments[:8]
                                    if isinstance(item, dict)
                                    and str(item.get("member_name", "")).strip()
                                    and str(item.get("prompt", "")).strip()
                                ]
                                timeout_seconds = max(
                                    10,
                                    min(
                                        self.DELEGATED_TIMEOUT_SECONDS,
                                        int(
                                            args.get(
                                                "timeout_seconds",
                                                self.DELEGATED_TIMEOUT_SECONDS,
                                            )
                                            or self.DELEGATED_TIMEOUT_SECONDS
                                        ),
                                    ),
                                )
                                result_max_tokens = max(
                                    400,
                                    min(2500, int(args.get("result_max_tokens", 1200) or 1200)),
                                )
                                max_workers = max(
                                    1,
                                    min(
                                        int(args.get("max_concurrency", len(assignments) or 1) or 1),
                                        len(assignments) or 1,
                                        6,
                                    ),
                                )
                                if not team_name:
                                    raise ValueError("team_delegate requires team_name")

                                # Session history can be restored after a service restart
                                # while its old team/plan state is gone.  Validate the team
                                # before creating or retrying a dynamic plan so we return an
                                # actionable recovery instruction instead of leaving an orphan
                                # plan behind.
                                try:
                                    team_store.get(team_name)
                                except Exception as exc:
                                    raise ValueError(
                                        f"team not found: {team_name}. The restored conversation "
                                        "references stale team state; call team_create to recreate "
                                        "the team before calling team_delegate."
                                    ) from exc

                                from agent.teams.dynamic_plans import DynamicTeamPlanStore
                                dynamic_plan_store = DynamicTeamPlanStore(
                                    self._session_id, workspace_id=self._workspace_id,
                                )
                                retry_plan_id = str(args.get("retry_plan_id") or "").strip()
                                review_plan_id = str(args.get("review_plan_id") or "").strip()
                                plan_id = str(args.get("plan_id") or "").strip()
                                if retry_plan_id:
                                    retry_ids = args.get("retry_task_ids") or []
                                    if isinstance(retry_ids, str):
                                        retry_ids = [retry_ids]
                                    dynamic_plan, selected_task_ids = dynamic_plan_store.prepare_retry(
                                        retry_plan_id, retry_ids,
                                    )
                                    if dynamic_plan["team_name"] != team_name:
                                        raise ValueError("retry plan belongs to a different team")
                                    dynamic_tasks = [
                                        task for task in dynamic_plan["tasks"]
                                        if task["id"] in set(selected_task_ids)
                                    ]
                                    assignments = [{
                                        "task_id": task["id"],
                                        "member_name": task["member_name"],
                                        "prompt": task["prompt"],
                                        "description": task["title"],
                                        "profile": task.get("profile", {}).get("key", "inherit"),
                                    } for task in dynamic_tasks]
                                elif review_plan_id:
                                    review_ids = args.get("review_task_ids") or []
                                    if isinstance(review_ids, str): review_ids = [review_ids]
                                    planned_plan = dynamic_plan_store.get(review_plan_id)
                                    if planned_plan["team_name"] != team_name:
                                        raise ValueError("review plan belongs to a different team")
                                    dynamic_plan, selected_task_ids = dynamic_plan_store.prepare_review_retry(review_plan_id, review_ids)
                                    dynamic_tasks = [task for task in dynamic_plan["tasks"] if task["id"] in set(selected_task_ids)]
                                    assignments = [{
                                        "task_id": task["id"], "member_name": task["member_name"], "prompt": task["prompt"],
                                        "description": task["title"], "depends_on": task.get("depends_on") or [],
                                        "profile": task.get("profile", {}).get("key", "inherit"),
                                    } for task in dynamic_tasks]
                                elif plan_id:
                                    planned_plan = dynamic_plan_store.get(plan_id)
                                    if planned_plan["team_name"] != team_name:
                                        raise ValueError("planned dynamic plan belongs to a different team")
                                    dynamic_plan = dynamic_plan_store.start(plan_id)
                                    dynamic_tasks = list(dynamic_plan["tasks"])
                                    assignments = [{
                                        "task_id": task["id"],
                                        "member_name": task["member_name"],
                                        "prompt": task["prompt"],
                                        "description": task["title"],
                                        "depends_on": task.get("depends_on") or [],
                                        "profile": task.get("profile", {}).get("key", "inherit"),
                                    } for task in dynamic_tasks]
                                else:
                                    if not assignments:
                                        raise ValueError("team_delegate requires non-empty assignments")
                                    dynamic_goal = str(args.get("goal") or "团队动态协作")[:4000]
                                    dynamic_plan = dynamic_plan_store.create(
                                        team_name, dynamic_goal, assignments, created_by="lead",
                                        max_total_tokens=args.get("max_total_tokens"),
                                    )
                                    dynamic_tasks = list(dynamic_plan["tasks"])

                                max_workers = max(
                                    1, min(
                                        int(args.get("max_concurrency", len(assignments) or 1) or 1),
                                        len(assignments) or 1, 6,
                                    ),
                                )
                                dynamic_task_jobs = {task["id"]: "" for task in dynamic_tasks}
                                yield {
                                    "type": "team_event",
                                    "event": "dynamic_plan_created",
                                    "team": team_name,
                                    "plan": dynamic_plan,
                                }

                                hook_events, _hook_prompts = self._run_hook_event(
                                    "subagent_start",
                                    tool_name=name,
                                    tool_args=dict(args or {}),
                                    message=f"{len(assignments)} parallel teammate tasks",
                                )
                                for hook_event in hook_events:
                                    yield hook_event

                                quality_reviewer = team_store.ensure_quality_reviewer(team_name)
                                reviewer_name = str(quality_reviewer.get("name") or "质量复核员")
                                prepared = []
                                results = []
                                for assignment_index, assignment in enumerate(assignments):
                                    member_name = str(assignment.get("member_name", "")).strip()
                                    try:
                                        assignment_prompt = str(assignment.get("prompt", ""))[:12_000]
                                        assignment_note = (
                                            f"任务：{str(assignment.get('description', '')).strip()}\n\n"
                                            if str(assignment.get("description", "")).strip()
                                            else "任务：团队并行分析\n\n"
                                        ) + assignment_prompt
                                        member = team_store.member(team_name, member_name)
                                        prepared.append({
                                            "task_id": str(assignment.get("task_id") or dynamic_tasks[assignment_index]["id"]),
                                            "depends_on": [str(dep) for dep in (assignment.get("depends_on") or [])],
                                            "member_name": member_name,
                                            "member": member,
                                            "prompt": assignment_prompt,
                                            "description": str(assignment.get("description", ""))[:500],
                                            "profile": dict(dynamic_tasks[assignment_index].get("profile") or {}),
                                            "inbox_context": "",
                                            "consumed_messages": 0,
                                        })
                                    except Exception as exc:
                                        error_text = str(exc)
                                        results.append({
                                            "member": member_name,
                                            "status": "failed",
                                            "error": error_text,
                                            "result": "",
                                        })
                                        yield {
                                            "type": "team_event",
                                            "event": "member_failed",
                                            "team": team_name,
                                            "member": member_name,
                                            "message": {"message": error_text, "message_type": "error"},
                                            "parallel": True,
                                        }

                                def _run_prepared_delegate(item: dict) -> tuple[dict, dict]:
                                    description = str(item.get("description") or "")
                                    task_max_tokens = 2500 if any(marker in description for marker in ("报告", "可视化", "report", "visual")) else result_max_tokens
                                    profile = item.get("profile") or {}
                                    profile_output_limit = profile.get("max_output_tokens")
                                    if profile_output_limit is not None:
                                        task_max_tokens = min(task_max_tokens, int(profile_output_limit))
                                    profile_tool_limit = profile.get("max_tool_calls")
                                    task_max_tool_calls = self.TEAM_MEMBER_MAX_TOOL_CALLS
                                    if profile_tool_limit is not None:
                                        task_max_tool_calls = min(task_max_tool_calls, int(profile_tool_limit))
                                    profile_tools = profile.get("allowed_tools")
                                    delegated = self._run_delegated_llm(
                                        member=item["member"],
                                        prompt=item["prompt"] + "\n\n交付必须完整结束；如表格过长，请压缩行数并给出完整结论，不能在表格或句子中截断。",
                                        inbox_context=item["inbox_context"],
                                        timeout_seconds=timeout_seconds,
                                        max_tokens=task_max_tokens,
                                        max_tool_calls=task_max_tool_calls,
                                        allowed_tools=frozenset(profile_tools) if profile_tools is not None else None,
                                        execution_context=item.get("execution_context"),
                                        parent_claim_ids=item.get("parent_claim_ids"),
                                    )
                                    return item, delegated

                                remaining = list(prepared)
                                selected_task_ids = {task["id"] for task in dynamic_tasks}
                                succeeded_task_ids = {
                                    task["id"] for task in dynamic_plan["tasks"]
                                    if task["id"] not in selected_task_ids and task.get("status") == "completed"
                                }
                                failed_task_ids = set()
                                dependency_results = {
                                    task["id"]: str(task.get("result_summary") or "")
                                    for task in dynamic_plan["tasks"] if task["id"] in succeeded_task_ids
                                }
                                executor = ThreadPoolExecutor(max_workers=max_workers)
                                try:
                                    while remaining:
                                        self._execution_checkpoint()
                                        if dynamic_plan_store.get(dynamic_plan["id"])["status"] == "canceled":
                                            break
                                        budget_state = dynamic_plan_store.check_token_budget(
                                            dynamic_plan["id"],
                                        )
                                        if budget_state.get("warning_new"):
                                            yield {
                                                "type": "team_event",
                                                "event": "dynamic_plan_token_budget_warning",
                                                "team": team_name,
                                                "plan_id": dynamic_plan["id"],
                                                "used_tokens": budget_state["used_tokens"],
                                                "max_total_tokens": budget_state["max_total_tokens"],
                                                "usage_ratio": budget_state["usage_ratio"],
                                            }
                                        if budget_state.get("exhausted"):
                                            dynamic_plan, canceled_task_ids = (
                                                dynamic_plan_store.cancel_pending_for_token_budget(
                                                    dynamic_plan["id"],
                                                )
                                            )
                                            if canceled_task_ids:
                                                remaining = [
                                                    item for item in remaining
                                                    if item["task_id"] not in set(canceled_task_ids)
                                                ]
                                                yield {
                                                    "type": "team_event",
                                                    "event": "dynamic_plan_token_budget_exceeded",
                                                    "team": team_name,
                                                    "plan": dynamic_plan,
                                                    "canceled_task_ids": canceled_task_ids,
                                                    "used_tokens": budget_state["used_tokens"],
                                                    "max_total_tokens": budget_state["max_total_tokens"],
                                                }
                                                break
                                        blocked = [
                                            item for item in remaining
                                            if set(item["depends_on"]) & failed_task_ids
                                        ]
                                        for item in blocked:
                                            remaining.remove(item)
                                            reason = (
                                                "前置任务失败，当前任务未派发："
                                                + ", ".join(
                                                    dep for dep in item["depends_on"]
                                                    if dep in failed_task_ids
                                                )
                                            )
                                            completion = self._complete_member_execution(team_store,
                                                team_name, item["member_name"], reason, ok=False, task_id=""
                                            )
                                            results.append({
                                                "task_id": item["task_id"],
                                                "member": item["member_name"],
                                                "status": "failed",
                                                "error": reason,
                                                "result": "",
                                                "consumed_messages": item["consumed_messages"],
                                            })
                                            yield {
                                                "type": "team_event",
                                                "event": "member_blocked",
                                                "team": team_name,
                                                "member": item["member_name"],
                                                "message": completion.get("message", {}),
                                                "parallel": False,
                                            }
                                            failed_task_ids.add(item["task_id"])

                                        ready = []
                                        ready_members = set()
                                        for item in remaining:
                                            if (set(item["depends_on"]).issubset(succeeded_task_ids)
                                                    and item["member_name"] not in ready_members):
                                                ready.append(item)
                                                ready_members.add(item["member_name"])
                                        if not ready:
                                            if remaining:
                                                for item in list(remaining):
                                                    remaining.remove(item)
                                                    reason = "前置任务未满足，当前任务未派发。"
                                                    completion = self._complete_member_execution(team_store,
                                                        team_name, item["member_name"], reason, ok=False, task_id=""
                                                    )
                                                    results.append({
                                                        "task_id": item["task_id"],
                                                        "member": item["member_name"],
                                                        "status": "failed",
                                                        "error": reason,
                                                        "result": "",
                                                        "consumed_messages": item["consumed_messages"],
                                                    })
                                                    failed_task_ids.add(item["task_id"])
                                                    yield {
                                                        "type": "team_event",
                                                        "event": "member_blocked",
                                                        "team": team_name,
                                                        "member": item["member_name"],
                                                        "message": completion.get("message", {}),
                                                        "parallel": False,
                                                    }
                                            break

                                        future_to_item = {}
                                        # Launch only available workers so queued futures do
                                        # not spend their execution deadline waiting for a slot.
                                        for item in ready[:max_workers]:
                                            remaining.remove(item)
                                            from agent.teams.a2a import text_message
                                            submitted_task = None
                                            try:
                                                submitted_task, _created = team_store.submit_task(
                                                    team_name, item["member_name"], text_message(item["prompt"]),
                                                )
                                                turn_info = self._begin_member_execution(
                                                    team_store, team_name, item["member_name"], task_id=submitted_task["id"],
                                                    timeout_seconds=timeout_seconds,
                                                )
                                            except Exception as exc:
                                                if submitted_task is not None:
                                                    self._complete_member_execution(team_store,
                                                        team_name, item["member_name"], str(exc), ok=False,
                                                        task_id=submitted_task["id"],
                                                    )
                                                failed_task_ids.add(item["task_id"])
                                                dynamic_plan_store.task(dynamic_plan["id"], item["task_id"], "failed", error=str(exc))
                                                results.append({"task_id": item["task_id"], "member": item["member_name"], "status": "failed", "error": str(exc), "result": ""})
                                                yield {"type": "team_event", "event": "member_failed", "team": team_name, "member": item["member_name"], "error": str(exc)}
                                                continue
                                            assignment_message = {"message": item["prompt"], "a2a": submitted_task["history"][0], "task_id": submitted_task["id"]}
                                            item["member"] = {**turn_info["member"], "_a2a_plan_id": dynamic_plan["id"]}
                                            item["turn_info"] = turn_info
                                            item["execution_context"] = turn_info.get("_execution_context")
                                            item["a2a_task_id"] = turn_info["task"]["id"]
                                            inbox = turn_info.get("inbox", [])
                                            item["consumed_messages"] = len(inbox)
                                            item["inbox_context"] = "\n\n[Unread team mailbox]\n" + "\n".join(
                                                f"- From {message.get('sender', '')}: {message.get('message', '')}"
                                                for message in inbox
                                            ) if inbox else ""
                                            if item["depends_on"]:
                                                dependency_refs = collect_evidence_references([
                                                    result.get("evidence", {}) for result in results
                                                    if result.get("task_id") in item["depends_on"]
                                                ])
                                                item["parent_claim_ids"] = dependency_refs["claim_ids"]
                                                item["inbox_context"] += "\n[Controlled dependency evidence]\n" + json.dumps(dependency_refs, ensure_ascii=False)
                                                item["inbox_context"] += "\n\n[Completed dependency results]\n" + "\n".join(
                                                    f"Task {dep}: {dependency_results.get(dep, '')[:4000]}"
                                                    for dep in item["depends_on"]
                                                )
                                            yield {
                                                "type": "team_event",
                                                "event": "member_started",
                                                "team": team_name,
                                                "member": item["member_name"],
                                                "description": item["description"],
                                                "message": assignment_message,
                                                "parallel": len(ready) > 1,
                                            }
                                            task_job_id = (
                                                self._job_runner.begin_tracked(
                                                    "team_dynamic_task",
                                                    f"{team_name} · {item['description']}",
                                                )
                                                if self._job_runner is not None else ""
                                            )
                                            dynamic_task_jobs[item["task_id"]] = task_job_id
                                            dynamic_plan_store.task(
                                                dynamic_plan["id"], item["task_id"], "running",
                                                job_id=task_job_id, a2a_task_id=item["a2a_task_id"],
                                                a2a_context_id=turn_info["task"]["contextId"],
                                            )
                                            future_to_item[
                                                self._submit_execution_worker(executor, _run_prepared_delegate, item, execution_context=item.get("execution_context"))
                                            ] = item
                                        try:
                                            completed_iter = as_completed(
                                                future_to_item, timeout=timeout_seconds + 5,
                                            )
                                            for future in completed_iter:
                                                item = future_to_item[future]
                                                member_name = item["member_name"]
                                                task_id = item["task_id"]
                                                try:
                                                    _item, delegated = future.result()
                                                    evidence = self._accept_delegated_evidence(delegated)
                                                    item["evidence"] = evidence
                                                    content = str(delegated.get("content", ""))
                                                    tool_events = delegated.get("tool_events", [])
                                                    task_usage = delegated.get("usage", {})
                                                except Exception as exc:
                                                    content = str(exc)
                                                    tool_events = []
                                                    task_usage = getattr(exc, "delegated_usage", {})
                                                    completion = self._complete_member_execution(team_store,
                                                        team_name, member_name, content, ok=False,
                                                        tool_events=tool_events, task_id=item["a2a_task_id"],
                                                        turn=item.get("turn_info"), evidence=item.get("evidence"),
                                                    )
                                                    results.append({
                                                        "task_id": task_id, "member": member_name,
                                                        "status": "failed", "error": content,
                                                        "result": "", "consumed_messages": item["consumed_messages"],
                                                    })
                                                    dynamic_plan_store.task(
                                                        dynamic_plan["id"], task_id, "failed",
                                                        error=content, tool_events=tool_events,
                                                        usage=task_usage,
                                                    )
                                                    failed_task_ids.add(task_id)
                                                    yield {
                                                        "type": "team_event", "event": "member_failed",
                                                        "team": team_name, "member": member_name,
                                                        "message": completion.get("message", {}), "parallel": True,
                                                    }
                                                    continue
                                                invalid_reason = _delegated_result_invalid_reason(
                                                    content, tool_events,
                                                )
                                                if invalid_reason:
                                                    completion = self._complete_member_execution(team_store,
                                                        team_name, member_name, content, ok=False,
                                                        tool_events=tool_events, task_id=item["a2a_task_id"],
                                                        turn=item.get("turn_info"), evidence=item.get("evidence"),
                                                    )
                                                    results.append({
                                                        "task_id": task_id, "member": member_name,
                                                        "status": "failed", "error": invalid_reason,
                                                        "result": content, "tool_count": len(tool_events),
                                                        "evidence": item.get("evidence", {}),
                                                        "_dynamic_tool_events": tool_events,
                                                        "_dynamic_usage": task_usage,
                                                        "consumed_messages": item["consumed_messages"],
                                                    })
                                                    dynamic_plan_store.task(
                                                        dynamic_plan["id"], task_id, "failed",
                                                        result=content, error=invalid_reason,
                                                        tool_events=tool_events, usage=task_usage,
                                                    )
                                                    failed_task_ids.add(task_id)
                                                    yield {
                                                        "type": "team_event", "event": "member_failed",
                                                        "team": team_name, "member": member_name,
                                                        "message": completion.get("message", {}), "parallel": True,
                                                    }
                                                    continue
                                                completion = self._complete_member_execution(team_store,
                                                    team_name, member_name, content, ok=True,
                                                    tool_events=tool_events, task_id=item["a2a_task_id"],
                                                        turn=item.get("turn_info"), evidence=item.get("evidence"),
                                                )
                                                from agent.teams.a2a import task_state
                                                if task_state(completion["task"]) != "completed":
                                                    dynamic_plan_store.task(dynamic_plan["id"], task_id, "canceled", usage=task_usage)
                                                    failed_task_ids.add(task_id)
                                                    results.append({"task_id": task_id, "member": member_name, "status": "canceled", "task": completion["task"]})
                                                    continue
                                                results.append({
                                                    "task_id": task_id, "member": member_name,
                                                    "a2a_task_id": completion["task"]["id"],
                                                    "context_id": completion["task"]["contextId"],
                                                    "status": "idle", "error": "", "result": content,
                                                    "tool_count": len(tool_events),
                                                    "evidence": item.get("evidence", {}),
                                                    "_dynamic_tool_events": tool_events,
                                                    "_dynamic_usage": task_usage,
                                                    "consumed_messages": item["consumed_messages"],
                                                })
                                                dynamic_plan_store.task(
                                                    dynamic_plan["id"], task_id, "completed",
                                                    result=content, tool_events=tool_events,
                                                    usage=task_usage,
                                                )
                                                succeeded_task_ids.add(task_id)
                                                dependency_results[task_id] = content
                                                yield {
                                                    "type": "team_event", "event": "member_idle",
                                                    "team": team_name, "member": member_name,
                                                    "message": completion.get("message", {}), "parallel": True,
                                                }
                                        except TimeoutError:
                                            for future, item in future_to_item.items():
                                                if future.done():
                                                    continue
                                                context = item.get("execution_context")
                                                if context is not None:
                                                    context.cancel("Delegated member timed out")
                                                future.cancel()
                                                reason = f"团队成员执行超过 {timeout_seconds} 秒未完成，已停止等待。"
                                                completion = self._complete_member_execution(team_store,
                                                    team_name, item["member_name"], reason, ok=False,
                                                    task_id=item["a2a_task_id"], turn=item.get("turn_info"),
                                                )
                                                results.append({
                                                    "task_id": item["task_id"],
                                                    "member": item["member_name"],
                                                    "status": "failed", "error": reason, "result": "",
                                                    "consumed_messages": item["consumed_messages"],
                                                })
                                                dynamic_plan_store.task(
                                                    dynamic_plan["id"], item["task_id"], "failed",
                                                    error=reason,
                                                )
                                                failed_task_ids.add(item["task_id"])
                                                yield {
                                                    "type": "team_event", "event": "member_failed",
                                                    "team": team_name, "member": item["member_name"],
                                                    "message": completion.get("message", {}), "parallel": True,
                                                }
                                finally:
                                    for pending_item in prepared:
                                        context = pending_item.get("execution_context")
                                        if context is not None and not context.exit_acknowledged:
                                            context.cancel("Team executor closed")
                                            self._complete_member_execution(
                                                team_store, team_name, pending_item["member_name"],
                                                "Team executor closed", ok=False, turn=pending_item.get("turn_info"),
                                                task_id=pending_item.get("a2a_task_id", ""),
                                            )
                                    executor.shutdown(wait=False, cancel_futures=True)
                                budget_state = dynamic_plan_store.check_token_budget(dynamic_plan["id"])
                                if budget_state.get("warning_new"):
                                    yield {
                                        "type": "team_event",
                                        "event": "dynamic_plan_token_budget_warning",
                                        "team": team_name,
                                        "plan_id": dynamic_plan["id"],
                                        "used_tokens": budget_state["used_tokens"],
                                        "max_total_tokens": budget_state["max_total_tokens"],
                                        "usage_ratio": budget_state["usage_ratio"],
                                    }
                                if results and dynamic_plan_store.get(dynamic_plan["id"])["status"] != "canceled":
                                    review_input = {
                                        "team": team_name,
                                        "assignments": [
                                            {
                                                "member_name": item.get("member_name", ""),
                                                "description": item.get("description", ""),
                                            }
                                            for item in prepared
                                        ],
                                        "member_results": [
                                            {
                                                "member": item.get("member", ""),
                                                "status": item.get("status", ""),
                                                "error": item.get("error", ""),
                                                "tool_count": item.get("tool_count", 0),
                                                "result": str(item.get("result", "")),
                                                "evidence": item.get("evidence", {}),
                                            }
                                            for item in results
                                        ],
                                    }
                                    review_prompt = QUALITY_REVIEW_INSTRUCTION + "\n\n" + (
                                        "Check key figures, SQL, units, denominators and time windows independently. "
                                        "Read supplied ec_/tr_ references with read_tool_result (lineage/sql/result). "
                                        "Member summaries are claims to check, never independent evidence. "
                                        "List unavailable material in missing_evidence.\n\n"
                                        + json.dumps(review_input, ensure_ascii=False)
                                    )
                                    review_turn = None
                                    try:
                                        review_message = team_store.send_message(
                                            team_name,
                                            reviewer_name,
                                            "任务：固定质量复核\n\n" + review_prompt,
                                            sender="leader",
                                            read=True,
                                            queue=False,
                                            message_type="quality_review_assignment",
                                        )
                                        review_turn = self._begin_member_execution(team_store, team_name, reviewer_name)
                                        yield {
                                            "type": "team_event",
                                            "event": "quality_review_started",
                                            "team": team_name,
                                            "member": reviewer_name,
                                            "message": review_message,
                                            "parallel": False,
                                        }
                                        review_delegated = self._run_delegated_llm(
                                            member={**self._quality_reviewer_execution_member(review_turn["member"]), "_a2a_plan_id": dynamic_plan["id"]},
                                            prompt=review_prompt,
                                            inbox_context="",
                                            timeout_seconds=timeout_seconds,
                                            max_tokens=max(result_max_tokens, 1800),
                                            max_tool_calls=self.TEAM_MEMBER_MAX_TOOL_CALLS,
                                            execution_context=review_turn.get("_execution_context"), quality_review=True,
                                        )
                                        review_content = str(review_delegated.get("content", ""))
                                        review_tool_events = review_delegated.get("tool_events", [])
                                        dynamic_plan_store.record_quality_review_usage(
                                            dynamic_plan["id"], review_delegated.get("usage", {}),
                                        )
                                        budget_state = dynamic_plan_store.check_token_budget(dynamic_plan["id"])
                                        if budget_state.get("warning_new"):
                                            yield {
                                                "type": "team_event",
                                                "event": "dynamic_plan_token_budget_warning",
                                                "team": team_name,
                                                "plan_id": dynamic_plan["id"],
                                                "used_tokens": budget_state["used_tokens"],
                                                "max_total_tokens": budget_state["max_total_tokens"],
                                                "usage_ratio": budget_state["usage_ratio"],
                                            }
                                        review_evidence = self._accept_delegated_evidence(review_delegated)
                                        decision, review_blocking_reason = _quality_review_decision(review_content, review_input)
                                        review_completion = self._complete_member_execution(team_store,
                                            team_name,
                                            reviewer_name,
                                            review_content,
                                            ok=not review_blocking_reason, turn=review_turn,
                                            evidence=review_evidence, quality_review=decision,
                                            tool_events=review_tool_events,
                                            task_id=review_turn["task"]["id"],
                                        )
                                        results.append({
                                            "member": reviewer_name,
                                            "role": "quality_reviewer",
                                            "status": "needs_review" if review_blocking_reason else "idle",
                                            "error": review_blocking_reason,
                                            "result": review_content,
                                            "tool_count": len(review_tool_events),
                                            "quality_review": True,
                                            "blocking_review": bool(review_blocking_reason),
                                            "decision": decision, "evidence": review_evidence,
                                        })
                                        yield {
                                            "type": "team_event",
                                            "event": "quality_review_completed",
                                            "team": team_name,
                                            "member": reviewer_name,
                                            "message": review_completion.get("message", {}),
                                            "parallel": False,
                                        }
                                    except Exception as exc:
                                        review_error = str(exc)
                                        try:
                                            review_completion = self._complete_member_execution(team_store,
                                                team_name,
                                                reviewer_name,
                                                review_error,
                                                ok=False, turn=review_turn,
                                                task_id=(review_turn or {}).get("task", {}).get("id", ""),
                                            )
                                        except Exception:
                                            review_completion = {"message": {"message": review_error}}
                                        results.append({
                                            "member": reviewer_name,
                                            "role": "quality_reviewer",
                                            "status": "failed",
                                            "error": review_error,
                                            "result": "",
                                            "quality_review": True, "blocking_review": True,
                                        })
                                        yield {
                                            "type": "team_event",
                                            "event": "quality_review_failed",
                                            "team": team_name,
                                            "member": reviewer_name,
                                            "message": review_completion.get("message", {}),
                                            "parallel": False,
                                        }

                                delegated_results = [item for item in results if not item.get("quality_review")]
                                results_by_task = {item.get("task_id"): item for item in delegated_results if item.get("task_id")}
                                canceled_plan = dynamic_plan_store.get(dynamic_plan["id"])["status"] == "canceled"
                                for dynamic_task in dynamic_tasks:
                                    task_job_id = dynamic_task_jobs.get(dynamic_task["id"], "")
                                    if canceled_plan:
                                        if task_job_id and self._job_runner is not None:
                                            self._job_runner.cancel_tracked(task_job_id)
                                        continue
                                    stored_task = next(
                                        task for task in dynamic_plan_store.get(dynamic_plan["id"])["tasks"]
                                        if task["id"] == dynamic_task["id"]
                                    )
                                    if stored_task.get("status") == "canceled":
                                        continue
                                    matched = results_by_task.get(dynamic_task["id"], {})
                                    task_succeeded = matched.get("status") == "idle"
                                    task_artifacts = []
                                    if task_succeeded and task_job_id:
                                        task_artifacts = [{
                                            "artifact_id": f"team_{dynamic_plan['id']}_{dynamic_task['id']}_{task_job_id[-8:]}",
                                            "type": "team_task_result",
                                            "name": f"{dynamic_task['title']} 交付摘要",
                                            "uri": f"artifact://team-plan/{dynamic_plan['id']}/{dynamic_task['id']}/{task_job_id}",
                                            "task_id": dynamic_task["id"],
                                            "job_id": task_job_id,
                                            "summary": str(matched.get("result") or "")[:2000],
                                        }]
                                    dynamic_plan_store.task(
                                        dynamic_plan["id"], dynamic_task["id"],
                                        "completed" if task_succeeded else "failed",
                                        result=str(matched.get("result") or ""),
                                        error=str(matched.get("error") or ""),
                                        tool_events=matched.get("_dynamic_tool_events"),
                                        job_id=task_job_id,
                                        artifacts=task_artifacts,
                                    )
                                    if task_succeeded and task_job_id and self._job_runner is not None:
                                        self._job_runner.append_tracked_event(task_job_id, {
                                            "type": "artifact_created",
                                            "job_id": task_job_id,
                                            "artifact": task_artifacts[0],
                                        })

                                    if task_job_id and self._job_runner is not None:
                                        if task_succeeded:
                                            self._job_runner.succeed_tracked(task_job_id, {
                                                "plan_id": dynamic_plan["id"],
                                                "task_id": dynamic_task["id"],
                                                "member": dynamic_task["member_name"],
                                                "result_summary": str(matched.get("result") or "")[:500],
                                            })
                                        else:
                                            self._job_runner.fail_tracked(
                                                task_job_id, str(matched.get("error") or "task failed")
                                            )
                                for delegated_result in delegated_results:
                                    delegated_result.pop("_dynamic_tool_events", None)
                                    delegated_result.pop("_dynamic_usage", None)
                                review_blocked = any(
                                    item.get("quality_review") and item.get("blocking_review")
                                    for item in results
                                )
                                review_summary = next((
                                    str(item.get("error") or "") for item in results
                                    if item.get("quality_review") and item.get("blocking_review")
                                ), "")
                                dynamic_plan = dynamic_plan_store.finalize(
                                    dynamic_plan["id"], review_blocked=review_blocked,
                                    review_summary=review_summary,
                                )
                                yield {
                                    "type": "team_event",
                                    "event": "dynamic_plan_completed",
                                    "team": team_name,
                                    "plan": dynamic_plan,
                                }

                                failed = [item for item in results if item.get("status") in {"failed", "canceled"}]
                                blocking_reviews = [
                                    item for item in results
                                    if item.get("status") == "needs_review"
                                    or item.get("blocking_review")
                                ]
                                if dynamic_plan["status"] == "canceled":
                                    team_status = "canceled"
                                elif failed:
                                    team_status = "partial_failed"
                                elif blocking_reviews:
                                    team_status = "needs_review"
                                else:
                                    team_status = "completed"
                                tool_result = {
                                    "team": team_name,
                                    "status": team_status,
                                    "parallel": True,
                                    "assignment_count": len(assignments),
                                    "completed_count": len([
                                        item for item in results
                                        if item.get("status") == "idle"
                                    ]),
                                    "failed_count": len(failed),
                                    "needs_review_count": len(blocking_reviews),
                                    "results": results,
                                    "delivered_to": "leader",
                                    "dynamic_plan_id": dynamic_plan["id"],
                                }
                                hook_events, _hook_prompts = self._run_hook_event(
                                    "subagent_stop",
                                    tool_name=name,
                                    tool_args=dict(args or {}),
                                    message=str(tool_result)[:1000],
                                )
                                for hook_event in hook_events:
                                    yield hook_event
                            elif name == "agent_delegate":
                                tool_result = yield from self._delegate_member_task(args)
                        elif name == "plan_complete":
                            tool_result = {
                                "summary": args.get("summary", ""),
                                "steps": args.get("steps", []),
                            }
                        elif name == "display_diagram":
                            from agent.tools.business.diagram import handle_display_diagram
                            result = handle_display_diagram(
                                args, session_id=self._session_id,
                                color_scheme=self.ppt_color_scheme,
                            )
                            tool_result = result
                            if result.get("ok"):
                                yield {
                                    "type": "canvas_event",
                                    "canvas_action": "diagram_update",
                                    "xml": result.get("xml", ""),
                                    "project_id": (result.get("project") or {}).get("id", ""),
                                }
                        elif name == "edit_diagram":
                            from agent.tools.business.diagram import handle_edit_diagram
                            result = handle_edit_diagram(
                                args, session_id=self._session_id,
                                color_scheme=self.ppt_color_scheme,
                            )
                            tool_result = result
                            if result.get("ok"):
                                yield {
                                    "type": "canvas_event",
                                    "canvas_action": "diagram_update",
                                    "xml": result.get("xml", ""),
                                    "project_id": args.get("project_id", ""),
                                }
                        elif name == "get_diagram":
                            from agent.tools.business.diagram import handle_get_diagram
                            tool_result = handle_get_diagram(args, session_id=self._session_id)
                        elif name.startswith("mcp__"):
                            tool_result, tool_sources = _mcp_intake.call(
                                _route.grants[name], args, shared=_shared_read, solo=len(_parsed_tools) == 1,
                            )
                            if tool_result.get('retry_with_new_query'):
                                _route.attempted.discard(name)
                            if _mcp_intake.last_pages and self._session_id:
                                _, original, _ = persist_large_tool_result(
                                    self._session_id, name, _mcp_intake.last_pages,
                                    runtime=self._workspace_runtime(), force=True, deduplicate=True,
                                )
                                if original:
                                    tool_artifacts.append(original)
                                    tool_result['evidence_id'] = original['artifact_id']
                            if tool_sources:
                                yield {"type": "data_refs", "tool": name, "call_id": tc.id, "refs": tool_sources}
                            recorder = getattr(self, "_mcp_discovery_recorder", None)
                            if recorder is not None and not tool_result.get('reused') and tool_result.get('network_calls') != 0:
                                recorder([name], _mcp_catalog_version, used=True)
                        else:
                            tool_result = f"Unknown tool: {name}"

                    except ExecutionStopped:
                        raise
                    except Exception as exc:
                        tool_result = f"工具执行错误 [{name}]: {exc}"
                        log.error("[tool] %s FAILED (%.2fs): %s", name, time.monotonic() - _tool_t0, exc)
                        # A restored conversation can retain references to a team or
                        # dynamic-plan file that is no longer available after restart.
                        # This is a recoverable state mismatch, not a failed analysis or
                        # data connection.  Give the model a chance to recreate the team
                        # instead of aborting the turn after three stale references.
                        _recoverable_team_state = (
                            name == "team_delegate"
                            and (
                                "dynamic plan not found:" in str(exc)
                                or "team not found:" in str(exc)
                            )
                        )
                        if _recoverable_team_state:
                            _consecutive_errors = 0
                            _last_failed_signature = ""
                            _repeat_failures = 0
                        else:
                            _is_infra = isinstance(exc, (OSError, MemoryError, ConnectionError))
                            tool_result += _note_tool_failure(name, args, runtime_fault=_is_infra)
                    else:
                        _consecutive_errors = 0
                        if isinstance(tool_result, str) and classify_tool_error(tool_result, name):
                            tool_result += _note_tool_failure(name, args, runtime_fault=False)
                        elif not isinstance(tool_result, dict) or tool_result.get('ok', True):
                            _last_failed_signature = ""
                            _repeat_failures = 0
                        _result_preview = str(tool_result)[:120].replace("\n", " ")
                        log.info("[tool] %s OK  %.2fs  result=%r", name, time.monotonic() - _tool_t0, _result_preview)

                    if name.startswith("browser_") and name not in ("browser_close", "browser_screenshot"):
                        _vr = yield from self._handle_browser_verification(name, args, tool_result)
                        if _vr is not None:
                            tool_result = _vr
                    if name in {"browser_search", "browse_webpage", "browser_navigate", "browser_extract"}:
                        tool_result = _web.observe(name, tool_result)

                    envelope = self._make_execution_tool_result(
                        name,
                        tool_result,
                        sources=tool_sources,
                        artifacts=tool_artifacts,
                        debug={
                            "elapsed_seconds": round(time.monotonic() - _tool_t0, 3),
                            "args_preview": _args_preview,
                        },
                        session_id=self._session_id,
                        runtime=self._workspace_runtime(),
                        args=args,
                    )
                    _remember_turn_tool_result_artifacts(
                        _allowed_tool_result_artifacts,
                        envelope.artifacts,
                        session_id=self._session_id,
                        limit=max(20, len(_allowed_tool_result_artifacts) + len(envelope.artifacts)),
                    )
                    # SQL execution errors (column/table not found, syntax, engine
                    # errors) are real errors even when the AST security check
                    # passed — show the badge as a red error, labeled by cause.
                    _audit_validation = _sql_validation
                    if _audit_validation and not envelope.ok:
                        _exec_err = classify_tool_error(tool_result, name)
                        if _exec_err.startswith("sql_") or _exec_err in {"field_not_found", "table_not_found"}:
                            _audit_validation = {
                                "status": "failed",
                                "label": "syntax_error" if _exec_err == "sql_syntax_error" else "run_failed",
                                "message": str(tool_result)[:200],
                                "used_heuristic": False,
                            }
                    recovery: dict[str, Any] = {
                        "sql": str(args.get("sql", ""))[:4000]
                        if name in {"query_data", "create_analysis_table"} else "",
                    }
                    query_diagnostics = None
                    _finish_bound = query_result_shape.pop("_finish_bound", False)
                    if _finish_guide is not None and name == "query_data" and envelope.ok:
                        if not _finish_bound:
                            # Includes writes, rewrites and missing observations.
                            _finish_guide = None
                        else:
                            try:
                                _finish_guide.observe(args["sql"], query_result_shape, envelope.artifacts)
                            except Exception as exc:
                                log.debug("[agent] optional query reminder skipped: %s", type(exc).__name__)
                                _finish_guide = None
                        if _finish_guide is None:
                            self._turn_state().pop("finish_reports", None)
                    if query_result_shape and envelope.ok:
                        query_result_shape["artifact_preview_limited"] = envelope.data != tool_result
                        if _uses_fixed_query_contract:
                            query_result_shape["query_contract_origin"] = "frozen" if _fixed_query_contract else "unknown"
                            self._record_candidate_review(query_result_shape)
                        recovery["query_result_shape"] = query_result_shape
                        grain_review = query_result_shape.get("grain_review")
                        output_review = query_review_for_model(query_result_shape)
                        if grain_review and grain_review.get("kind") == "aggregate_input":
                            query_diagnostics = self._aggregate_grain_feedback(grain_review)
                        elif _sql_review_mode == "entity_grain" and grain_review:
                            query_diagnostics = {
                                "rows_returned": query_result_shape["rows_returned"],
                                "coverage": query_result_shape["coverage"],
                                "grain_review": grain_review,
                            }
                        elif output_review and (_sql_review_mode == "output_contract" or _check_metric_binding):
                            query_diagnostics = {"output_review": output_review}
                    if _delivery is not None and envelope.ok:
                        if name == 'query_data' and _captured_reads:
                            try:
                                export_info = _delivery.results.remember(
                                    *_captured_reads[0], sql=str(args.get('sql') or ''))
                                if export_info.get('result_ref'):
                                    _delivery.note_query_result(export_info['result_ref'], _captured_reads[0][1])
                            except Exception as exc:
                                log.warning('[delivery] Cannot snapshot query result: %s', type(exc).__name__)
                                export_info = {'export_unavailable': 'A complete snapshot was not available.'}
                            query_diagnostics = {**(query_diagnostics or {}), **export_info}
                            _delivery_used = max(
                                _iteration / max(1, self.MAX_ITERATIONS),
                                min(1.0, max(0.0, (time.monotonic() - _run_start) / max(1.0, _MAX_RUN_SECONDS))),
                            )
                            _delivery_diag = _delivery.diagnostics(budget_used=_delivery_used)
                            if _delivery_diag:
                                query_diagnostics['file_delivery'] = _delivery_diag
                        elif name in ('workspace_write_file', 'workspace_edit_file') and isinstance(tool_result, dict):
                            _delivery.note_text_write(tool_result)
                    _captured_reads.clear()
                    yield {
                        "type": "tool_audit",
                        "tool": name,
                        "call_id": tc.id,
                        "ok": envelope.ok,
                        "error": envelope.error,
                        "summary": envelope.summary,
                        "content": str(envelope.data),
                        "sources": envelope.sources,
                        "artifacts": envelope.artifacts,
                        "elapsed_seconds": envelope.debug.get("elapsed_seconds"),
                        "args_preview": envelope.debug.get("args_preview", {}),
                        "validation": _audit_validation,
                        "mcp_summary_contract": envelope.debug.get("mcp_summary_contract"),
                        "recovery": recovery,
                    }
                    if envelope.ok and not (isinstance(tool_result, dict) and tool_result.get("preview_only")):
                        _successful_tool_names.add(name)
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": (
                            envelope.to_model_text(query_diagnostics=query_diagnostics)
                            if query_diagnostics else envelope.to_model_text()
                        ),
                    })
                    hook_events, hook_prompts = self._run_post_tool_hooks(name, args, envelope)
                    for hook_event in hook_events:
                        yield hook_event
                    _hook_prompt_backlog.extend(hook_prompts)
                    yield {"type": "tool_end", "tool": name, "call_id": tc.id}
                    if not _outline_proposed and not _ask_user_issued:
                        yield {"type": "agent_activity", "message": self._tt("正在思考下一步…", "Thinking…")}

                hook_msg = self._hook_prompt_system_message(_hook_prompt_backlog)
                if hook_msg:
                    messages.append(hook_msg)

                if _outline_proposed or _ask_user_issued:
                    for chart_item in pending_charts:
                        yield {"type": "chart_html", **chart_item}
                    pending_charts.clear()
                    yield {"type": "done"}
                    return

            # ── Final text response ───────────────────────────────────────────
            else:
                # Deliverables first: a draft answer is never evidence of delivery,
                # and unfinished files must not be abandoned early by prose gates.
                if _delivery is not None:
                    delivery_status = _delivery.verify()
                    if not delivery_status['complete']:
                        _wall_left = _MAX_RUN_SECONDS - (time.monotonic() - _run_start)
                        if _iteration + 1 < self.MAX_ITERATIONS and _wall_left > 15:
                            if _delivery.nudges < 5:
                                _delivery.nudges += 1
                                _delivery.retried = True
                                _nudge_payload = dict(delivery_status)
                                _stale = _delivery.stale_exports()
                                if _stale:
                                    _nudge_payload['stale_after_newer_query'] = _stale
                                messages.append({
                                    'role': 'user', 'content': '[FILE DELIVERY CHECK] '
                                    + json.dumps(_nudge_payload, ensure_ascii=False) + '\n'
                                    + _delivery.reminder(self.MAX_ITERATIONS - _iteration - 1),
                                })
                            # Nudge budget left OR reminders exhausted: never publish an unverified
                            # draft and never kill the session early while rounds remain.
                            yield {'type': 'agent_activity', 'message': self._tt(
                                '正在核对并补齐交付文件…', 'Checking outstanding deliverables…',
                            )}
                            continue
                        _incomplete = delivery_status['missing'] + delivery_status['invalid']
                        yield {'type': 'error', 'code': 'delivery_incomplete', 'message': self._tt(
                            '文件未交付或校验失败：', 'Missing or invalid deliverables: ',
                        ) + ', '.join(_incomplete)}
                        yield {'type': 'done'}
                        return

                _missing_skill_tools = _missing_required_skill_tools(
                    trusted_skill_name, _successful_tool_names,
                )
                if _missing_skill_tools and _skill_tool_gate_retries < 2 and _iteration + 1 < self.MAX_ITERATIONS:
                    _skill_tool_gate_retries += 1
                    messages.extend([
                        {"role": "assistant", "content": full_content},
                        {
                            "role": "user",
                            "content": (
                                "[QUALITY GATE] The activated Skill prefers successful tool(s): "
                                f"{', '.join(_missing_skill_tools)}. Call the tool once now if it helps answer "
                                "the question, or save any requested files first. If the tool is unavailable "
                                "or not needed for the requested files, proceed with what you have."
                            ),
                        },
                    ])
                    yield {
                        "type": "agent_activity",
                        "message": "正在完成 Skill 必需分析步骤…",
                    }
                    continue

                _missing_response_contract = _missing_skill_response_contract(
                    trusted_skill_name, full_content,
                )
                _last_missing_response_contract = _missing_response_contract
                if _missing_response_contract and _skill_contract_retries < 2 and _iteration + 1 < self.MAX_ITERATIONS:
                    _skill_contract_retries += 1
                    _force_text_only = False
                    messages.extend([
                        {"role": "assistant", "content": full_content},
                        {
                            "role": "user",
                            "content": (
                                "[QUALITY GATE] If requested files still need saving or updating, call the tools "
                                "to save them first. Then make sure the final answer states all of the following "
                                "using ONLY existing tool results:\n- "
                                + "\n- ".join(_missing_response_contract)
                                + "\nState the direction, significance, and that correlation does not imply "
                                "causation."
                            ),
                        },
                    ])
                    yield {
                        "type": "agent_activity",
                        "message": "正在补全统计结论与非因果说明…",
                    }
                    continue

                if command in _PROPOSE_FLOW_CMDS:
                    _force_propose_retries += 1
                    if _force_propose_retries > _MAX_FORCE_PROPOSE_RETRIES:
                        log.warning(
                            "[run] force_propose exhausted retries (%d), ending turn",
                            _force_propose_retries,
                        )
                    else:
                        messages.append({"role": "assistant", "content": full_content})
                        _force_propose = True
                        continue

                # Dashboard skill: if the LLM stops without proposing or
                # asking user, nudge it to proceed to the next phase.
                if command == "dashboard" and not _outline_proposed:
                    _force_propose_retries += 1
                    if _force_propose_retries > _MAX_FORCE_PROPOSE_RETRIES:
                        log.warning(
                            "[run] dashboard nudge exhausted retries (%d), ending turn",
                            _force_propose_retries,
                        )
                    else:
                        messages.append({"role": "assistant", "content": full_content})
                        _force_propose = True
                        continue

                # Mandatory execution checks take priority over all optional repairs.
                _final_answer_prompt = self._final_answer_quality_prompt(full_content)
                # A protocol adapter may bind this candidate to a verified read.
                # Use the same spelling for retries, provenance and delivery.
                _binding = self._turn_state().pop("sql_layout_binding", None)
                if _binding is not None:
                    full_content, _layout_audit = _binding
                    yield {"type": "sql_layout_review", **_layout_audit}
                _projection_review = self._turn_state().pop("final_projection_review", None)
                _grain_status = self._turn_state().pop("final_grain_status", None)
                _latest_status = self._turn_state().pop("final_latest_status", None)
                _result_status = self._turn_state().pop("final_result_status", None)
                _review_status = _grain_status or _latest_status or _result_status
                if _projection_review is not None:
                    yield {"type": "output_projection_review", **_projection_review}
                _contract_repair = (
                    (_uses_fixed_query_contract or _sql_review_mode == PROJECTION_ROLES_MODE or bool(_review_status))
                    and _final_answer_prompt.startswith(REPAIR_PREFIX)
                )
                # Reserve one iteration for re-execution and another for submission.
                _late_optional = (
                    (_sql_review_mode == PROJECTION_ROLES_MODE or bool(_review_status)) and _contract_repair
                    and _iteration + 2 >= self.MAX_ITERATIONS
                )
                if (
                    _final_answer_prompt and not _late_optional
                    and _final_answer_gate_retries < self.FINAL_ANSWER_GATE_RETRIES
                ):
                    _final_answer_gate_retries += 1
                    self._final_answer_gate_retry_count = _final_answer_gate_retries
                    if _contract_repair:
                        self._turn_state()["candidate_contract_repair_used"] = True
                        event = {"type": "output_contract_repair"}
                        if _review_status:
                            event["status"] = _review_status
                        yield event
                    messages.extend([
                        {"role": "assistant", "content": full_content},
                        {"role": "user", "content": _final_answer_prompt},
                    ])
                    yield {
                        "type": "agent_activity",
                        "message": self._tt(
                            "正在核对最终答案契约…",
                            "Verifying final answer contract…",
                        ),
                    }
                    continue

                # ── Numeric provenance gate ───────────────────────────────────
                # Data-derived numbers in the final answer must trace back to
                # tool results from this conversation (or to user/SQL-argument
                # context). Unsupported values get one repair round; anything
                # still unsupported afterwards is disclosed in a footnote.
                if (_successful_tool_names | self._turn_state().get("data_tools", set())) & NUMBER_EVIDENCE_TOOLS:
                    _ev_texts, _ctx_texts = collect_number_evidence(messages)
                    _all_number_evidence = [
                        *_ev_texts,
                        *self._collect_persisted_number_evidence(messages),
                        *self._turn_state().get("number_evidence", []),
                    ]
                    _unsupported_keys, _unsupported_total = audit_report_numbers(
                        full_content, _all_number_evidence, _ctx_texts,
                    )
                    _number_gaps = number_evidence_gaps(full_content, _all_number_evidence, _ctx_texts)
                    if _unsupported_keys:
                        if _number_gate_retries < _MAX_NUMBER_GATE_RETRIES:
                            _number_gate_retries += 1
                            messages.extend([
                                {"role": "assistant", "content": full_content},
                                {
                                    "role": "user",
                                    "content": (
                                        "[QUALITY GATE] Numeric provenance check "
                                        f"failed for {_unsupported_total} value(s): "
                                        + ", ".join(_unsupported_keys)
                                        + ". Each listed number appears in your "
                                        "draft but not in any tool result of this "
                                        "conversation. Fix the final answer now: "
                                        "query the missing metric properly, or "
                                        "replace each unsupported number with the "
                                        "exact value from the tool results, or "
                                        "remove the claim. Never keep a number "
                                        "that no tool result supports."
                                        + (" Missing evidence: " + json.dumps(_number_gaps, ensure_ascii=False) if _number_gaps else "")
                                    ),
                                },
                            ])
                            yield {
                                "type": "agent_activity",
                                "message": self._tt(
                                    "正在核对数字溯源…",
                                    "Verifying numeric provenance…",
                                ),
                            }
                            continue
                        log.warning(
                            "[run] numeric provenance gate: %d unsupported "
                            "value(s) remain after retry: %s",
                            _unsupported_total,
                            ", ".join(_unsupported_keys),
                        )
                        full_content += (
                            "\n\n---\n⚠️ "
                            + self._tt(
                                "数字溯源校验：以下数字未在本会话查询结果中找到直接出处，"
                                "请注意核对：",
                                "Numeric provenance check: the following values "
                                "were not found in this session's tool results; "
                                "verify before use: ",
                            )
                            + ", ".join(_unsupported_keys)
                            + "."
                        )
                        if _number_gaps:
                            full_content += self._tt(
                                " 百分比缺口：缺少带单位的比率来源或同单位分子、分母（",
                                " Percentage evidence missing: a rate with declared units or same-unit numerator/denominator (",
                            ) + ", ".join(gap["value"] for gap in _number_gaps) + ")."

                for chart_item in pending_charts:
                    yield {"type": "chart_html", **chart_item}

                if _delivery is not None:
                    full_content = _delivery.links(full_content)
                    yield {'type': 'text_delta', 'content': full_content}
                yield {"type": "text", "content": full_content}
                log.info("[run] finished normally  model=%s", self.model)

                # Emit tool messages so chat.py can store them in history.
                # Only include messages that belong to THIS turn (after _turn_start_idx).
                # Strip system-injected content that must not re-enter the prompt.
                _ALLOWED_ROLES = {"assistant", "tool"}
                _turn_msgs = [
                    *_archived_turn_messages,
                    *(m for m in messages[_turn_start_idx:]
                      if m.get("role") in _ALLOWED_ROLES),
                ]
                if _turn_msgs:
                    yield {"type": "tool_history", "messages": _turn_msgs}

                yield {"type": "done"}
                return

        _missing_skill_tools = _missing_required_skill_tools(
            trusted_skill_name, _successful_tool_names,
        )
        if _missing_skill_tools:
            log.warning(
                "[run] required Skill tools never succeeded: %s",
                ", ".join(_missing_skill_tools),
            )
            yield {
                "type": "error",
                "code": "iteration_limit",
                "message": (
                    "分析未完成：必需工具未成功执行（"
                    + "、".join(_missing_skill_tools)
                    + "）。"
                ),
            }
            yield {"type": "done"}
            return
        if _last_missing_response_contract:
            log.warning(
                "[run] Skill final-answer contract never satisfied: %s",
                "; ".join(_last_missing_response_contract),
            )
            yield {
                "type": "error",
                "code": "iteration_limit",
                "message": (
                    "分析已执行，但最终结论仍缺少："
                    + "、".join(_last_missing_response_contract)
                    + "。"
                ),
            }
            yield {"type": "done"}
            return
        log.warning("[run] max iterations reached  model=%s", self.model)
        yield {
            "type": "error", "code": "iteration_limit",
            "message": self._tt(
                "已达到最大分析轮数，本次分析未完成。请缩小问题范围后重试。",
                "Analysis did not finish within the iteration limit. Try narrowing the scope.",
            ),
        }
        yield {"type": "done"}
