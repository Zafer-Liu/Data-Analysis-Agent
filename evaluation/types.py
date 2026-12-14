# -*- coding: utf-8 -*-
"""Benchmark-agnostic evaluation data contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


DataKind = Literal["sqlite", "sql", "csv", "excel", "directory"]
# ``livesqlbench`` gold carries the solution statements together with the test
# cases, preprocess / clean-up statements and comparison conditions.
GoldKind = Literal[
    "sql", "exact", "numeric", "list", "insights", "freeform", "livesqlbench"
]
RunStatus = Literal["ok", "timeout", "error", "cancelled", "empty"]


@dataclass(frozen=True)
class DataSpec:
    """How a benchmark case supplies its data to the agent."""

    kind: DataKind
    path: str | None = None
    connection_string: str | None = None
    tables: tuple[str, ...] = ()
    mount_dir: str | None = None


@dataclass(frozen=True)
class GoldAnswer:
    """Reference answer or reference query for one case."""

    kind: GoldKind
    value: Any
    db_path: str | None = None


@dataclass(frozen=True)
class EvalCase:
    """One benchmark question, independent of the benchmark framework."""

    case_id: str
    benchmark: str
    question: str
    data: DataSpec
    gold: GoldAnswer | None = None
    answer_instruction: str = ""
    subset: str = "default"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCall:
    """One tool invocation observed in the agent event stream."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    ok: bool = True
    error: str = ""
    summary: str = ""
    elapsed_ms: int = 0
    parallel: bool = False


@dataclass
class SqlExecution:
    """One SQL statement actually handed to DataSource.execute_query."""

    sql: str
    source_name: str = ""
    ok: bool = True
    error: str = ""
    rows: int | None = None
    elapsed_ms: int = 0


@dataclass
class Usage:
    """Token and cost accounting for one case run."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_tokens: int = 0
    model_calls: int = 0
    cost_usd: float | None = None

    @property
    def total_tokens(self) -> int:
        return int(self.prompt_tokens) + int(self.completion_tokens)


@dataclass
class Artifact:
    """A chart, spreadsheet, report, deck, or dashboard produced by a run."""

    kind: str
    path: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentResult:
    """Everything one agent run produced, including its execution trace."""

    case_id: str
    run_index: int
    final_answer: str
    status: RunStatus
    tool_calls: list[ToolCall] = field(default_factory=list)
    sql_executions: list[SqlExecution] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    elapsed_ms: int = 0
    error: str = ""
    final_answer_gate_retries: int = 0
    trace_path: str = ""
    # Product termination event code, if the agent emitted one (e.g.
    # execution_timeout, iteration_limit, tool_error_limit). Empty when the
    # turn completed normally or the agent predates these codes.
    termination_code: str = ""
    # Product result-shape observations from tool_audit.recovery.query_result_shape.
    # Contains only summary counts (rows, columns, coverage), never cell values.
    result_shapes: list[dict[str, Any]] = field(default_factory=list)
    # Whether the product emitted its single candidate-contract repair event.
    output_contract_repair: bool = False
    # Bounded projection-review status/count summaries; never column names or SQL.
    output_projection_reviews: list[dict[str, Any]] = field(default_factory=list)
    # What the agent's knowledge retrieval did on this case (gate decision and
    # the entries each lookup returned). Empty when knowledge is not evaluated.
    knowledge: dict[str, Any] = field(default_factory=dict)


@dataclass
class Score:
    """One benchmark metric for one case run."""

    case_id: str
    metric: str
    value: float
    correct: bool | None
    detail: dict[str, Any] = field(default_factory=dict)
