# -*- coding: utf-8 -*-
"""Adapt the product's BusinessAgent to the evaluation harness."""

from __future__ import annotations

import time
from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from agent.agent import BusinessAgent
from agent.candidate_contract import FIXED_QUERY_CONTRACT_MODES
from agent.execution import (
    ExecutionCancelled,
    ExecutionDeadlineExceeded,
    TURN_LIMIT_ERROR_CODES,
    begin_request_execution,
    finish_request_execution,
)
from agent.projection_roles import PROJECTION_ROLES_MODE
from agent.prompts import message_needs_knowledge
from agent.sql_layout import sqlite_spacing_match
from agent.tools.invocation import ToolAuthorizationError, authorize_tool_invocation
from agent.tools.schemas import AGENT_TOOLS
from data.session import ChatSession
from LLM.llm_config_manager import get_config_manager, get_llm_client

from ..adapters.bird import BIRD_SYSTEM_PROTOCOL
from ..adapters.livesqlbench import (
    BENCHMARK as LIVESQLBENCH_BENCHMARK,
    classify_final_sql,
    protocol_for,
)
from ..config import EvalConfig, ModelSpec
from ..kb_seed import SEEDED_MODES, SYNTHETIC_USER_PREFIX
from ..scoring import extract_declared_final_sql, final_sql_execution_status
from ..trace import write_text_lf
from ..types import AgentResult, Artifact, EvalCase, ToolCall, Usage
from .client import InstrumentedClient
from .datasources import NativeSQLiteDataSource, RecordingDataSource
from .layout import LayoutReads


_WRITE_NODES = (
    exp.Alter,
    exp.Create,
    exp.Delete,
    exp.Drop,
    exp.Insert,
    exp.Merge,
    exp.Update,
)


@dataclass(frozen=True)
class ResolvedModel:
    provider: str
    model: str
    context_window: int | None
    max_output_tokens: int | None
    enable_thinking: bool
    thinking_budget: int
    supports_prompt_cache: bool | None
    prompt_cache_mode: str | None
    prompt_cache_retention: str
    cache_breakpoint_strategy: str
    input_price_per_million: float | None
    output_price_per_million: float | None
    spec: ModelSpec


def resolve_model_config(spec: ModelSpec | None) -> ResolvedModel:
    manager = get_config_manager()
    if spec is None:
        provider = manager.get_default_provider()
        if not provider:
            raise ValueError("no default LLM provider is configured")
        cfg = manager.get_config(provider)
        if cfg is None:
            raise ValueError(f"no configuration for provider {provider!r}")
        spec = ModelSpec(
            provider=provider,
            model=cfg.model or "",
            base_url=cfg.base_url,
        )
    else:
        cfg = manager.get_config(spec.provider)

    model = spec.model or str(getattr(cfg, "model", "") or "")
    if not model:
        raise ValueError(f"no model name for provider {spec.provider!r}")

    return ResolvedModel(
        provider=spec.provider,
        model=model,
        context_window=(
            spec.context_window
            if spec.context_window is not None
            else getattr(cfg, "context_window", None)
        ),
        max_output_tokens=(
            spec.max_output_tokens
            if spec.max_output_tokens is not None
            else getattr(cfg, "max_output_tokens", None)
        ),
        enable_thinking=bool(
            spec.enable_thinking or getattr(cfg, "enable_thinking", False)
        ),
        thinking_budget=int(
            spec.thinking_budget or getattr(cfg, "thinking_budget", 0) or 0
        ),
        supports_prompt_cache=getattr(cfg, "supports_prompt_cache", None),
        prompt_cache_mode=getattr(cfg, "prompt_cache_mode", None),
        prompt_cache_retention=(
            getattr(cfg, "prompt_cache_retention", "in_memory") or "in_memory"
        ),
        cache_breakpoint_strategy=(
            getattr(cfg, "cache_breakpoint_strategy", "stable_prefix")
            or "stable_prefix"
        ),
        input_price_per_million=(
            spec.input_price_per_million
            if spec.input_price_per_million is not None
            else getattr(cfg, "input_price_per_million", None)
        ),
        output_price_per_million=(
            spec.output_price_per_million
            if spec.output_price_per_million is not None
            else getattr(cfg, "output_price_per_million", None)
        ),
        spec=spec,
    )


def build_openai_client(model: ResolvedModel):
    if model.spec.api_key_env:
        import os

        from openai import OpenAI, Timeout

        api_key = os.environ.get(model.spec.api_key_env, "")
        if api_key:
            kwargs = {
                "api_key": api_key,
                "base_url": model.spec.base_url,
                "max_retries": 0,
                "timeout": Timeout(600.0, connect=15.0),
            }
            if model.spec.proxy:
                import httpx

                kwargs["http_client"] = httpx.Client(
                    proxy=model.spec.proxy,
                    timeout=httpx.Timeout(600.0, connect=15.0),
                )
            return OpenAI(**kwargs)
    return get_llm_client(model.provider)


def build_source(data, *, timeout: float, restrict_to_case: bool = False):
    if data.kind == "sqlite":
        if not data.path:
            raise ValueError("sqlite data source requires a path")
        return NativeSQLiteDataSource(data.path, timeout=timeout, restrict_to_case=restrict_to_case)
    raise NotImplementedError(
        f"data source kind {data.kind!r} is not implemented in Phase 1"
    )


def validate_read_only_sqlite(sql: str) -> None:
    try:
        statements = sqlglot.parse(
            sql, read="sqlite", error_level=sqlglot.ErrorLevel.RAISE
        )
    except sqlglot.errors.SqlglotError as exc:
        raise ValueError("Could not verify the read-only SQLite query") from exc
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Expected one read-only SELECT, CTE or set query")
    for node in statements[0].walk():
        if isinstance(node, _WRITE_NODES):
            raise ValueError("Write operations are forbidden in read-only SQL")


_CASE_TOOLS = frozenset({
    "get_schema", "get_table_detail", "query_data", "query_knowledge", "read_tool_result",
})


def livesqlbench_tools(tools: list[dict], mode: str) -> list[dict]:
    scoped = [schema for schema in tools if schema["function"]["name"] in _CASE_TOOLS]
    if mode == "provided":
        return [schema for schema in scoped if schema["function"]["name"] != "query_knowledge"]
    if mode == "kb-tool" and not any(schema["function"]["name"] == "query_knowledge" for schema in scoped):
        # The shipped workflow-stage filter can hide the KB tool even when the
        # preflight gate is open. Only the diagnostic kb-tool mode restores it.
        scoped.append(deepcopy(next(schema for schema in AGENT_TOOLS if schema["function"]["name"] == "query_knowledge")))
    return scoped


class EvalBusinessAgent(BusinessAgent):
    """Product Agent with evaluation-only limits and a native SQLite policy."""

    _deny_tools: frozenset[str] = frozenset()
    _sql_mode: str = "product"
    _require_final_sql: bool = False
    _reuse_sql_layout: bool = False
    _knowledge_mode: str = "off"  # BIRD, or one of the LiveSQLBench modes.
    # Which FINAL_SQL contract the quality gate enforces: bird | auto | declared.
    _answer_contract: str = "bird"
    MAX_ITERATIONS = 30
    MAX_RUN_SECONDS = 300
    FINAL_ANSWER_GATE_RETRIES = 2

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.knowledge_calls: list[dict[str, Any]] = []

    def _final_answer_quality_prompt(self, content: str) -> str:
        """Require an execution-backed FINAL_SQL, never gold-guided."""

        if not self._require_final_sql:
            return ""
        if getattr(self, "_answer_contract", "bird") == "bird":
            return EvalBusinessAgent._bird_quality_prompt(self, content)
        statements, compliance = classify_final_sql(content, getattr(self.data_source, "executions", []))
        if (
            compliance == "executed" and len(statements) == 1
            and getattr(self, "_sql_review_mode", "") in FIXED_QUERY_CONTRACT_MODES
        ):
            return self._candidate_contract_feedback(statements[0])
        if compliance in ("executed", "declared"):
            return ""
        if compliance in ("missing", "format_error"):
            return (
                "[QUALITY GATE] The mandatory FINAL_SQL declaration is missing. "
                "End your final answer with FINAL_SQL: followed by one ```sqlite "
                "block holding the complete answer: the single data-answer "
                "SELECT/WITH you executed for a read-only question, or every "
                "statement of the task in execution order when the task changes "
                "data or structure. Do not use sqlite_master, PRAGMA or "
                "information_schema as the answer."
            )
        reason = {
            "schema_introspection": (
                "FINAL_SQL is a schema-introspection query, not a data answer."
            ),
            "unexecuted": (
                "FINAL_SQL does not match any successful query_data execution."
            ),
        }.get(compliance, f"FINAL_SQL execution status is {compliance}.")
        return (
            "[QUALITY GATE] FINAL_SQL execution check failed. "
            + reason
            + " Call query_data with the exact data-answer SELECT/CTE you intend "
            "to submit, compare its returned columns, order and row grain with "
            "the task, and return that unchanged SQL in FINAL_SQL. If you "
            "modify the SQL after its successful execution, execute it again "
            "before submitting."
        )

    def _layout_source(self):
        if (self._sql_mode == "native" and self._answer_contract == "bird"
                and len(self._all_sources) == 1 and self._all_sources[0] is self.data_source
                and isinstance(self.data_source, RecordingDataSource)):
            return self.data_source
        return None

    def _tool_query_data_with_refs(self, sql, *, observe_result=None, **kwargs):
        # Native SQLite is synchronous. Capture only this turn's actual query_data
        # reads, never a probe from another tool or a prepopulated execution log.
        source = self._layout_source() if self._reuse_sql_layout else None
        if source is None or observe_result is None:
            return super()._tool_query_data_with_refs(sql, observe_result=observe_result, **kwargs)
        state = self._turn_state()
        reads = state.get("sql_layout_reads")
        if reads is None or reads.source is not source:
            reads = state["sql_layout_reads"] = LayoutReads(source)
        stamp = reads.snapshot(source)
        index = len(source.executions)

        def capture(shape):
            owner, numbers = state.get("finish_reports", (None, ()))
            protected = numbers if owner is source and getattr(self, "_guide_query_finish", False) else ()
            if reads.record(stamp, index, protected=protected):
                shape["execution_number"] = index + 1
            observe_result(shape)

        result = super()._tool_query_data_with_refs(sql, observe_result=capture, **kwargs)
        if len(source.executions) != index + 1 or not source.executions[index].ok:
            state.pop("sql_layout_reads", None)
        return result

    def _bird_quality_prompt(self, content: str) -> str:
        executions = getattr(self.data_source, "executions", [])
        status = final_sql_execution_status(content, executions)
        if getattr(self, "_reuse_sql_layout", False):
            state = self._turn_state()
            reads = state.get("sql_layout_reads")
            decision = {"status": "unverified"}
            if status in {"executed", "unexecuted"}:
                # The legacy key folds whitespace inside quoted data too. Even
                # a legacy hit needs independent evidence when this mode is on.
                binding = reads.bind(self._layout_source(), content) if reads is not None else None
                if binding is None:
                    status = "unexecuted"
                else:
                    content, number = binding
                    decision = {"status": "reused" if status == "unexecuted" else "executed",
                                "execution_number": number}
                    status = final_sql_execution_status(content, executions)
            state["sql_layout_binding"] = (content, decision)
        if status == "executed":
            if BusinessAgent._reviews_submitted_sql(self) and content.upper().count("FINAL_SQL:") == 1:
                return self._submitted_sql_feedback(extract_declared_final_sql(content))
            return ""
        reason = {
            "missing": "The mandatory FINAL_SQL declaration is missing.",
            "schema_introspection": (
                "FINAL_SQL is a schema-introspection query, not a data answer."
            ),
            "unexecuted": (
                "FINAL_SQL does not match any successful query_data execution."
            ),
        }.get(status, f"FINAL_SQL execution status is {status}.")
        return (
            "[QUALITY GATE] FINAL_SQL execution check failed. "
            + reason
            + " Call query_data with the exact data-answer SELECT/CTE you intend "
            "to submit. Compare its returned columns, order and row grain with "
            "your query contract; repair and re-execute if needed. Then return "
            "the final answer with that unchanged SQL in FINAL_SQL. If you "
            "modify the SQL after its successful execution, execute it again "
            "before submitting. Do not use sqlite_master, PRAGMA or "
            "information_schema as the final answer."
        )

    # -- knowledge scope -----------------------------------------------------
    # The product decides knowledge relevance once per turn in ``run()``:
    #   relevant = message_needs_knowledge(user_message) or
    #              self._prepare_ontology_knowledge(user_message)
    # and, when relevant, runs one automatic retrieval and then hides
    # query_knowledge unless ``_knowledge_followup_required``. The three hooks
    # below sit exactly on those seams, so no product code changes.

    def _prepare_ontology_knowledge(self, question: str) -> bool:
        relevant = super()._prepare_ontology_knowledge(question)
        # Opening the gate for every question is what separates kb-open and
        # kb-tool from kb-gated; the product's own flow then runs unchanged.
        return relevant or self._knowledge_mode in ("kb-open", "kb-tool")

    @property
    def _knowledge_followup_required(self) -> bool:
        return self._knowledge_mode == "kb-tool" or super()._knowledge_followup_required

    def _tool_query_knowledge_results(self, question, definition_ref=None):
        gate_open = bool(getattr(self, "_knowledge_allowed_this_turn", False))
        results = super()._tool_query_knowledge_results(
            question, definition_ref=definition_ref
        )
        self._record_knowledge_call(question, gate_open, results)
        return results

    def _tool_query_knowledge_with_refs(self, *args, **kwargs):
        if self._knowledge_mode not in SEEDED_MODES:
            # Neutralize the knowledge preflight without hard-denying the tool.
            return "", []
        return super()._tool_query_knowledge_with_refs(*args, **kwargs)

    def _record_knowledge_call(self, question, gate_open: bool, results) -> None:
        """Remember what one lookup returned, by the names the model sees."""

        if not isinstance(results, dict):
            return
        preflight_question = getattr(self, "_ontology_preflight_question", None)
        definition = results.get("definition")
        definition = definition if isinstance(definition, dict) else {}
        self.knowledge_calls.append(
            {
                "question": str(question or "")[:200],
                "source": (
                    "preflight"
                    if gate_open and not self.knowledge_calls and question == preflight_question
                    else "tool"
                ),
                "gate_open": gate_open,
                "metrics": [
                    str(row.get("name") or "")
                    for row in results.get("metrics") or []
                    if isinstance(row, dict)
                ],
                "notes": [
                    str(row.get("topic") or "")
                    for row in results.get("notes") or []
                    if isinstance(row, dict)
                ],
                "rules": [
                    str(row.get("rule_id") or "")
                    for row in results.get("rules") or []
                    if isinstance(row, dict)
                ],
                "definition": str(definition.get("path") or ""),
                "error": str(results.get("error") or ""),
                "empty": not results.get("error") and not any(results.values()),
            }
        )

    def _authorize_tool(self, name, args=None, *, policy=None):
        outside_case = self._answer_contract != "bird" and name not in _CASE_TOOLS
        if outside_case or name in self._deny_tools:
            raise ToolAuthorizationError(
                name, "eval_denied", "tool disabled by evaluation config"
            )
        if name == "query_data" and self._sql_mode == "native":
            sql = str((args or {}).get("sql") or "")
            try:
                validate_read_only_sqlite(sql)
            except ValueError:
                # The native source is opened with mode=ro, so a dialect parse
                # miss can safely surface to the model as a SQL execution error
                # instead of killing the whole run.
                pass
            policy = replace(
                policy or self._invocation_policy(), read_only=False
            )
            return authorize_tool_invocation(name, args, policy=policy)
        return super()._authorize_tool(name, args, policy=policy)


class DataAnalysisAgent:
    """AgentUnderTest implementation backed by the real BusinessAgent."""

    def __init__(self, config: EvalConfig) -> None:
        self.config = config

    def start(self, config: EvalConfig) -> None:
        self.config = config

    @property
    def _reuse_sql_layout(self) -> bool:
        return self.config.metadata.get("reuse_sql_layout") is True

    def stop(self) -> None:
        pass

    def run_case(self, case: EvalCase, run_index: int) -> AgentResult:
        started = time.monotonic()
        with closing(RecordingDataSource(build_source(
            case.data, timeout=min(30.0, self.config.timeout_seconds),
            restrict_to_case=(self.config.benchmark == LIVESQLBENCH_BENCHMARK or self._reuse_sql_layout
                              or self.config.metadata.get("review_joint") is True),
        ))) as source:
            return self._run_case(case, run_index, source, started)

    def _run_case(self, case, run_index, source, started) -> AgentResult:
        model = resolve_model_config(self.config.model)
        benchmark = self.config.benchmark
        is_livesqlbench = benchmark == LIVESQLBENCH_BENCHMARK
        knowledge_mode = self.config.knowledge_mode if is_livesqlbench else "off"
        if is_livesqlbench:
            answer_contract = str(
                (case.metadata or {}).get("answer_contract") or "auto"
            )
            protocol = protocol_for(knowledge_mode)
        else:
            answer_contract = "bird"
            protocol = BIRD_SYSTEM_PROTOCOL if benchmark == "bird" else ""
        user_id = "evaluation"
        if is_livesqlbench and case.metadata.get("knowledge_mode") != knowledge_mode:
            raise ValueError("LiveSQLBench case and run knowledge modes differ")
        if knowledge_mode in SEEDED_MODES:
            user_id = str(case.metadata.get("knowledge_user_id") or "")
            if not user_id.startswith(SYNTHETIC_USER_PREFIX):
                raise ValueError("LiveSQLBench KB mode requires an evaluation-owned knowledge store")
        session = ChatSession()
        session.model_provider = model.provider
        session.add_source(source)

        client = InstrumentedClient(
            build_openai_client(model), temperature=self.config.temperature,
            filter_tools=(lambda tools: livesqlbench_tools(tools, knowledge_mode)) if is_livesqlbench else None,
        )
        agent = EvalBusinessAgent(
            client=client,
            model=model.model,
            data_source=source,
            combined_schema=session.get_combined_schema(),
            all_sources=[source],
            merged_source=None,
            enable_thinking=model.enable_thinking,
            thinking_budget=model.thinking_budget,
            chart_store={},
            session_chart_ids=[],
            session_id=session.session_id,
            workspace_id="",
            user_id=user_id,
            job_runner=None,
            context_window=model.context_window,
            max_output_tokens=model.max_output_tokens,
            provider=model.provider,
            usage_recorder=session.record_usage,
            supports_prompt_cache=model.supports_prompt_cache,
            prompt_cache_mode=model.prompt_cache_mode,
            prompt_cache_retention=model.prompt_cache_retention,
            cache_breakpoint_strategy=model.cache_breakpoint_strategy,
            sql_review_mode=str(self.config.metadata.get("sql_review_mode") or ""),
            candidate_review_check=str(self.config.metadata.get("candidate_review_check") or ""),
            review_aggregate_grain=benchmark == "bird" and self.config.metadata.get("review_aggregate_grain") is True,
            review_final_grain=benchmark == "bird" and self.config.metadata.get("review_final_grain") is True,
            review_joint=benchmark == "bird" and self.config.metadata.get("review_joint") is True,
            review_latest_record=benchmark == "bird" and self.config.metadata.get("review_latest_record") is True,
            review_numeric_output=benchmark == "bird" and self.config.metadata.get("review_numeric_output") is True,
            review_population_scope=benchmark == "bird" and self.config.metadata.get("review_population_scope") is True,
            guide_query_finish=benchmark == "bird" and self.config.metadata.get("guide_query_finish") is True,
        )
        agent._deny_tools = frozenset(self.config.deny_tools)
        agent._sql_mode = self.config.sql_mode
        agent._reuse_sql_layout = self._reuse_sql_layout
        agent._require_final_sql = benchmark == "bird" or (is_livesqlbench and answer_contract == "auto")
        agent._knowledge_mode = knowledge_mode
        agent._answer_contract = answer_contract
        agent._schema_question = case.question
        agent.MAX_ITERATIONS = self.config.max_iterations
        agent.MAX_RUN_SECONDS = self.config.timeout_seconds

        execution = begin_request_execution(
            session.session_id, timeout_seconds=self.config.timeout_seconds,
            cancellation_check=lambda: False,  # evaluation never cancels; user cancel is done.canceled
        )
        events: list[dict[str, Any]] = []
        text_parts: list[str] = []
        delta_parts: list[str] = []
        usage = Usage()
        status = "ok"
        error = ""
        termination_code = ""
        sql_contract_request = None
        if self.config.metadata.get("sql_review_mode") == PROJECTION_ROLES_MODE or (
            benchmark == "bird" and (self.config.metadata.get("review_aggregate_grain") is True
                                     or self.config.metadata.get("review_latest_record") is True
                                     or self.config.metadata.get("review_numeric_output") is True
                                     or self.config.metadata.get("review_population_scope") is True
                                     or self.config.metadata.get("guide_query_finish") is True)
        ):
            # Only the original question describes the requested outputs and grain.
            # The appended evidence and output protocol still go to the generator.
            sql_contract_request = case.question.partition("\n\nExternal knowledge:")[0] if benchmark == "bird" else ""
        elif self.config.metadata.get("sql_review_mode") in FIXED_QUERY_CONTRACT_MODES:
            marker = "\n\n# User Task:\n"
            # Only the public task text is eligible for independent contract planning.
            # An unexpected prompt shape disables the contract instead of leaking schema.
            sql_contract_request = (
                case.question.rsplit(marker, 1)[1] if marker in case.question else ""
            )
        try:
            for event in agent.run(
                user_message=case.question + case.answer_instruction,
                history=[],
                lang=self.config.lang,
                memory_enabled=False,
                auto_match_skill=False,
                teams_enabled=False,
                data_context=None,
                temp_prompt=protocol,
                sql_contract_request=sql_contract_request,
                **({"query_finish_deadline": started + self.config.timeout_seconds}
                   if self.config.metadata.get("guide_query_finish") is True else {}),
            ):
                events.append(event)
                etype = event.get("type")
                if etype == "text":
                    text_parts.append(str(event.get("content") or ""))
                elif etype == "text_delta":
                    delta_parts.append(str(event.get("content") or ""))
                elif etype == "usage":
                    usage.prompt_tokens += int(event.get("prompt_tokens") or 0)
                    usage.completion_tokens += int(
                        event.get("completion_tokens") or 0
                    )
                    usage.cached_input_tokens += int(
                        event.get("cached_input_tokens") or 0
                    )
                    usage.cache_write_tokens += int(
                        event.get("cache_write_tokens") or 0
                    )
                    usage.model_calls += 1
                elif etype == "ask_user":
                    status = "empty"
                    error = "agent asked a clarifying question"
                    break
                elif etype == "error":
                    status = "error"
                    error = str(event.get("message") or "")
                    code = str(event.get("code") or "")
                    if code in TURN_LIMIT_ERROR_CODES:
                        termination_code = code
                        # execution_timeout is a product limit, not a harness timeout.
                        # Keep status="error" so the runner's retry logic sees the code.
                        if code == "execution_timeout":
                            status = "timeout"
                elif etype == "done":
                    if event.get("canceled") and status == "ok":
                        status = "cancelled"
                    break
        except ExecutionDeadlineExceeded:
            status, error = "timeout", "evaluation deadline exceeded"
        except ExecutionCancelled:
            status, error = "cancelled", "cancelled"
        except Exception as exc:
            status, error = "error", f"{type(exc).__name__}: {exc}"
        finally:
            finish_request_execution(session.session_id, execution)
            session.close_sources()

        if usage.model_calls == 0 and (session.total_input_tokens or session.total_output_tokens):
            usage.prompt_tokens = session.total_input_tokens
            usage.completion_tokens = session.total_output_tokens
        if usage.model_calls == 0:
            usage.model_calls = len(client.calls)

        if (
            model.input_price_per_million is not None
            and model.output_price_per_million is not None
        ):
            usage.cost_usd = (
                usage.prompt_tokens / 1_000_000
                * float(model.input_price_per_million or 0.0)
                + usage.completion_tokens / 1_000_000
                * float(model.output_price_per_million or 0.0)
            )

        answer = "".join(text_parts).strip() or "".join(delta_parts).strip()
        if status == "ok" and not answer:
            status = "empty"
        if status == "ok" and self._reuse_sql_layout:
            # An exhausted gate can still emit text. A loose-key collision must
            # never turn that text into a successful, verified delivery.
            last = next((e for e in reversed(events) if e.get("type") == "sql_layout_review"), None)
            if not last or last.get("status") not in {"executed", "reused"}:
                status, error = "error", "FINAL_SQL lacks verified execution evidence"

        knowledge: dict[str, Any] = {}
        if knowledge_mode in SEEDED_MODES:
            knowledge = {
                "mode": knowledge_mode,
                "gate_open": bool(agent._knowledge_allowed_this_turn),
                "product_gate_open": message_needs_knowledge(case.question),
                "calls": list(agent.knowledge_calls),
            }

        return AgentResult(
            case_id=case.case_id,
            run_index=run_index,
            final_answer=answer,
            status=status,
            tool_calls=collect_tool_calls(events),
            sql_executions=list(source.executions),
            artifacts=collect_artifacts(
                events, self.config.output_dir, case.case_id
            ),
            usage=usage,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            error=error,
            final_answer_gate_retries=int(
                getattr(agent, "_final_answer_gate_retry_count", 0) or 0
            ),
            termination_code=termination_code,
            result_shapes=collect_result_shapes(events, answer, source.executions, bird=benchmark == "bird"),
            output_contract_repair=any(
                event.get("type") == "output_contract_repair" for event in events
            ),
            output_projection_reviews=collect_projection_reviews(events),
            knowledge=knowledge,
        )


def collect_tool_calls(events: list[dict[str, Any]]) -> list[ToolCall]:
    calls: list[ToolCall] = []
    for event in events:
        if event.get("type") != "tool_audit":
            continue
        calls.append(
            ToolCall(
                name=str(event.get("tool") or ""),
                arguments=dict(event.get("args_preview") or {}),
                ok=bool(event.get("ok", True)),
                error=str(event.get("error") or ""),
                summary=str(event.get("summary") or ""),
                elapsed_ms=int(
                    round(float(event.get("elapsed_seconds") or 0) * 1000)
                ),
                parallel=bool(event.get("parallel")),
            )
        )
    return calls


def _output_review_summary(review: Any) -> dict[str, Any] | None:
    """Keep only review statuses and counts, never SQL or output labels."""

    if not isinstance(review, dict):
        return None
    summary: dict[str, Any] = {}
    status_only = ("time_window", "elapsed_filter", "latest_record", "numeric_output", "population_scope")
    for section in (
        "columns", "order_by", "metric_filter", "boolean_columns", "arithmetic", "identifiers",
        "elapsed_time", "entity_averages", "elapsed_horizon", "partition_rank", "population_review",
        "metric_scope", "observation_horizon", *status_only,
    ):
        item = review.get(section)
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if section in status_only and not isinstance(status, str):
            continue
        entry = {"status": str(status or "")}
        summary[section] = entry
        if section in status_only:
            continue
        for key in (
            "expected_count", "actual_count", "actual_key_count", "position",
            "values_checked", "text_values", "absolute_columns", "negative_rows", "row_offset_windows", "tie_rows",
            "shared_counts", "checked_counts", "matched_columns",
        ):
            value = item.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                entry[key] = value
    return summary or None


def collect_projection_reviews(events: list[dict[str, Any]], *, limit: int = 32) -> list[dict[str, Any]]:
    """Collect bounded projection-review summaries without internal column lists."""

    reviews: list[dict[str, Any]] = []
    for event in events:
        if event.get("type") != "output_projection_review":
            continue
        review = {"status": str(event.get("status") or "")[:100]}
        for key in ("expected_count", "actual_count"):
            value = event.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                review[key] = value
        reviews.append(review)
        if len(reviews) >= limit:
            break
    return reviews


def collect_result_shapes(
    events: list[dict[str, Any]], answer: str = "", executions: list[Any] | None = None,
    *, bird: bool = False,
) -> list[dict[str, Any]]:
    """Extract result-shape summaries and whether each one is the final SQL."""

    executions = list(executions or [])
    bindings = [e for e in events if e.get("type") == "sql_layout_review"] if bird else []
    reused = {e["execution_number"] for e in bindings if e.get("status") == "reused"}
    if bird:
        declared = extract_declared_final_sql(answer)
        final_statements = [declared] if declared and answer.upper().count("FINAL_SQL:") == 1 else []
    else:
        final_statements, _ = classify_final_sql(answer, executions)
    final_sql = {
        statement.strip().removesuffix(";").strip() for statement in final_statements
    }
    successful = iter(execution for execution in executions if execution.ok)
    shapes: list[dict[str, Any]] = []
    for event in events:
        # A usage event records a completed model call after the preceding read.
        # Its position is not a claim that the preceding query was selected.
        hint = event.get("query_finish_hint") if bird and event.get("type") == "usage" else None
        if shapes and isinstance(hint, dict) and hint.get("reason") in (
            "budget", "last", "pages", "page_burst", "prepare", "groups", "format",
        ):
            hints = shapes[-1].setdefault("finish_hints_after", [])
            if len(hints) < 3:
                hints.append({"reason": hint["reason"], **{
                    k: hint[k] for k in ("rounds_left", "seconds_left", "references")
                    if type(hint.get(k)) is int and hint[k] >= 0
                }})
        if event.get("type") != "tool_audit":
            continue
        recovery = event.get("recovery") or {}
        shape = recovery.get("query_result_shape")
        if not isinstance(shape, dict):
            continue
        execution = next(successful, None)
        number = shape.get("execution_number")
        if bindings:
            # A reused intermediate candidate may later be fixed. Mark only the
            # execution bound to the delivered declaration as final.
            matches = bool(final_sql and number and number == bindings[-1].get("execution_number"))
        elif bird:
            matches = bool(execution and final_sql and sqlite_spacing_match(execution.sql, declared))
        else:
            matches = bool(execution and execution.sql.strip().removesuffix(";").strip() in final_sql)
        shapes.append({
            "tool": str(event.get("tool") or ""),
            "version": int(shape.get("version") or 1),
            "rows_returned": shape.get("rows_returned"),
            "coverage": shape.get("coverage"),
            "grain_review": shape.get("grain_review"),
            "output_review": _output_review_summary(shape.get("output_review")),
            "output_contract_status": (
                shape.get("output_contract_status")
                if shape.get("output_contract_status") in {"declared", "not_declared", "invalid"}
                else None
            ),
            "query_contract_origin": (
                shape.get("query_contract_origin")
                if shape.get("query_contract_origin") in {"frozen", "unknown"}
                else None
            ),
            "matches_final_sql": matches,
            **({"layout_reused": True} if number in reused else {}),
            "artifact_preview_limited": shape.get("artifact_preview_limited"),
        })
    return shapes


def collect_artifacts(
    events: list[dict[str, Any]], output_dir: str, case_id: str
) -> list[Artifact]:
    artifacts: list[Artifact] = []
    chart_index = 0
    artifact_dir = Path(output_dir) / "artifacts" / _safe_name(case_id)
    for event in events:
        if event.get("type") == "chart_html":
            chart_index += 1
            artifact_dir.mkdir(parents=True, exist_ok=True)
            path = artifact_dir / f"chart_{chart_index}.html"
            write_text_lf(path, str(event.get("html") or ""))
            artifacts.append(Artifact(kind="chart", path=str(path)))
        elif event.get("type") == "tool_audit":
            for item in event.get("artifacts") or []:
                if not isinstance(item, dict):
                    continue
                artifacts.append(
                    Artifact(
                        kind=str(item.get("kind") or "artifact"),
                        path=str(
                            item.get("path")
                            or item.get("artifact_id")
                            or ""
                        ),
                        metadata=dict(item),
                    )
                )
    return artifacts


def _safe_name(value: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value)).strip("_") or "case"
