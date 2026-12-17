# -*- coding: utf-8 -*-
"""Run configuration for the evaluation harness."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# Phase 1 keeps this empty: hard-denying a tool through ``_authorize_tool``
# raises outside the run loop's per-tool try/except. Hook-based soft denial is
# the Phase 2 mechanism. Knowledge retrieval is neutralized by the adapter.
DEFAULT_DENY_TOOLS = ()

# How a benchmark's knowledge reaches the agent. ``off`` keeps retrieval out of
# the picture, as on BIRD; the other modes are LiveSQLBench's knowledge scopes.
LIVESQLBENCH_KNOWLEDGE_MODES = ("provided", "kb-gated", "kb-open", "kb-tool")
KNOWLEDGE_MODES = ("off", *LIVESQLBENCH_KNOWLEDGE_MODES)
TASK_CATEGORIES = ("all", "Query", "Management")
EMBED_MODES = ("hash", "auto", "local", "cloud")


@dataclass(frozen=True)
class ModelSpec:
    """Model endpoint used by the agent under test."""

    provider: str
    model: str
    api_key_env: str = ""
    base_url: str | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None
    enable_thinking: bool = False
    thinking_budget: int = 0
    proxy: str | None = None
    input_price_per_million: float | None = None
    output_price_per_million: float | None = None

    def __post_init__(self) -> None:
        if not self.provider or not self.model:
            raise ValueError("ModelSpec requires provider and model")
        if (
            self.input_price_per_million is None
        ) != (self.output_price_per_million is None):
            raise ValueError("input and output prices must be provided together")
        for price in (
            self.input_price_per_million,
            self.output_price_per_million,
        ):
            if price is not None and price < 0:
                raise ValueError("model prices must be >= 0 or None")


@dataclass(frozen=True)
class EvalConfig:
    """Configuration for one evaluation run."""

    benchmark: str
    output_dir: str
    split: str | None = None
    limit: int | None = None
    repeats: int = 1
    temperature: float | None = 0.0
    timeout_seconds: int = 300
    max_iterations: int = 30
    sql_mode: str = "native"
    lang: str = "en"
    deny_tools: tuple[str, ...] = DEFAULT_DENY_TOOLS
    model: ModelSpec | None = None
    max_total_tokens: int | None = None
    max_cost_usd: float | None = None
    retry_transient_errors: int = 1
    run_id: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    # Knowledge evaluation (LiveSQLBench); neutral for other benchmarks.
    knowledge_mode: str = "off"
    category: str = "all"
    allow_test_code: bool = False
    gt_file: str | None = None
    embed_mode: str | None = None
    # Non-scoring diagnostic: classify how predicted and gold result sets differ
    # (row count, column count, sort order, value types, JSON text vs structure).
    # Does not change the score; only writes a versioned diff_type in score.detail.
    diff_diagnosis: bool = False

    def __post_init__(self) -> None:
        if not self.benchmark:
            raise ValueError("benchmark is required")
        if not self.output_dir:
            raise ValueError("output_dir is required")
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be >= 1 or None")
        if self.repeats < 1:
            raise ValueError("repeats must be >= 1")
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ValueError("temperature must be in [0, 2] or None")
        if self.timeout_seconds < 1:
            raise ValueError("timeout_seconds must be >= 1")
        if self.max_iterations < 1:
            raise ValueError("max_iterations must be >= 1")
        if self.sql_mode not in {"product", "native"}:
            raise ValueError("sql_mode must be 'product' or 'native'")
        if self.metadata.get("reuse_sql_layout") is True and (self.benchmark != "bird" or self.sql_mode != "native"):
            raise ValueError("SQL layout reuse requires BIRD with native SQLite")
        if self.metadata.get("guide_query_finish") is True and (self.benchmark != "bird" or self.sql_mode != "native"):
            raise ValueError("--guide-query-finish requires BIRD with native SQLite")
        for option in ("review_numeric_output", "review_population_scope"):
            if self.metadata.get(option) is True and (
                self.benchmark != "bird" or self.metadata.get("sql_review_mode", "") not in ("", "projection_roles")
            ):
                raise ValueError(f"--{option.replace('_', '-')} requires BIRD with default SQL review or projection_roles")
        if self.metadata.get("review_latest_record") is True and (
            self.benchmark != "bird" or self.metadata.get("sql_review_mode", "") not in ("", "projection_roles")
        ):
            raise ValueError("--review-latest-record requires BIRD with default SQL review or projection_roles")
        if self.metadata.get("review_joint") is True and (
            self.benchmark != "bird" or self.sql_mode != "native"
            or self.metadata.get("sql_review_mode") != "projection_roles"
            or self.metadata.get("review_aggregate_grain") is not True
            or self.metadata.get("review_final_grain") is not True
        ):
            raise ValueError(
                "--review-joint requires BIRD native SQLite, projection_roles, "
                "--review-aggregate-grain and --review-final-grain"
            )
        if self.max_total_tokens is not None and self.max_total_tokens < 1:
            raise ValueError("max_total_tokens must be >= 1 or None")
        if self.max_cost_usd is not None and self.max_cost_usd < 0:
            raise ValueError("max_cost_usd must be >= 0 or None")
        if self.retry_transient_errors < 0:
            raise ValueError("retry_transient_errors must be >= 0")
        if self.knowledge_mode not in KNOWLEDGE_MODES:
            raise ValueError(f"knowledge_mode must be one of {KNOWLEDGE_MODES}")
        if self.benchmark == "livesqlbench" and self.knowledge_mode == "off":
            raise ValueError("LiveSQLBench requires an explicit knowledge mode")
        if self.category not in TASK_CATEGORIES:
            raise ValueError(f"category must be one of {TASK_CATEGORIES}")
        if self.embed_mode is not None and self.embed_mode not in EMBED_MODES:
            raise ValueError(f"embed_mode must be one of {EMBED_MODES} or None")

    def to_manifest(self) -> dict[str, Any]:
        model = None
        if self.model is not None:
            model = {
                "provider": self.model.provider,
                "model": self.model.model,
                "base_url": self.model.base_url,
                "context_window": self.model.context_window,
                "max_output_tokens": self.model.max_output_tokens,
                "enable_thinking": self.model.enable_thinking,
                "proxy": self.model.proxy,
                "input_price_per_million": self.model.input_price_per_million,
                "output_price_per_million": self.model.output_price_per_million,
            }
        return {
            "benchmark": self.benchmark,
            "split": self.split,
            "limit": self.limit,
            "repeats": self.repeats,
            "temperature": self.temperature,
            "timeout_seconds": self.timeout_seconds,
            "max_iterations": self.max_iterations,
            "sql_mode": self.sql_mode,
            "lang": self.lang,
            "deny_tools": list(self.deny_tools),
            "model": model,
            "max_total_tokens": self.max_total_tokens,
            "max_cost_usd": self.max_cost_usd,
            "retry_transient_errors": self.retry_transient_errors,
            "metadata": dict(self.metadata),
            "knowledge_mode": self.knowledge_mode,
            "category": self.category,
            "allow_test_code": self.allow_test_code,
            "gt_file": self.gt_file,
            "embed_mode": self.embed_mode,
            "diff_diagnosis": self.diff_diagnosis,
        }
