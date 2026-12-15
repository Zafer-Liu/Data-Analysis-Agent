# -*- coding: utf-8 -*-
"""Run a benchmark adapter against an agent under test, one case at a time."""

from __future__ import annotations

from typing import Callable

from .config import EvalConfig
from .protocols import AgentUnderTest, BenchmarkAdapter
from .trace import TraceRecorder
from .types import AgentResult, EvalCase, Score


ProgressCallback = Callable[[EvalCase, AgentResult, Score], None]


class EvalRunner:
    """Benchmark-agnostic loop with per-case failure isolation and budgets."""

    def __init__(
        self,
        adapter: BenchmarkAdapter,
        agent: AgentUnderTest,
        config: EvalConfig,
        *,
        recorder: TraceRecorder | None = None,
        progress: ProgressCallback | None = None,
    ) -> None:
        self.adapter = adapter
        self.agent = agent
        self.config = config
        self.recorder = recorder or TraceRecorder(config)
        self.progress = progress

    def run(self) -> dict:
        cases = self._load_cases()
        self._validate_cases(cases)
        self.recorder.write_manifest(self.adapter, self.config)

        self.agent.start(self.config)
        try:
            for case in cases:
                for run_index in range(self.config.repeats):
                    if self.recorder.budget_exceeded():
                        self.recorder.mark_budget_exceeded()
                        return self.recorder.finish()

                    result = self._run_one(case, run_index)
                    score = self._score_one(case, result)
                    self.recorder.write(case, result, score)

                    if self.progress is not None:
                        self.progress(case, result, score)

                    if self.recorder.budget_exceeded():
                        self.recorder.mark_budget_exceeded()
                        return self.recorder.finish()
        finally:
            self.agent.stop()
        return self.recorder.finish()

    def _load_cases(self) -> list[EvalCase]:
        return list(
            self.adapter.load_cases(
                split=self.config.split, limit=self.config.limit
            )
        )

    def _validate_cases(self, cases: list[EvalCase]) -> None:
        if not cases:
            raise ValueError("benchmark adapter returned no cases")
        seen: set[str] = set()
        for case in cases:
            if not case.case_id:
                raise ValueError("EvalCase.case_id is required")
            if not case.question:
                raise ValueError(f"EvalCase {case.case_id!r} has an empty question")
            if case.case_id in seen:
                raise ValueError(f"duplicate case_id: {case.case_id!r}")
            seen.add(case.case_id)

    def _run_one(self, case: EvalCase, run_index: int) -> AgentResult:
        attempts = 1 + max(
            0, int(getattr(self.config, "retry_transient_errors", 0))
        )
        last_result: AgentResult | None = None
        for attempt in range(attempts):
            try:
                result = self.agent.run_case(case, run_index)
                if not isinstance(result, AgentResult):
                    raise TypeError("agent.run_case must return AgentResult")
            except Exception as exc:
                result = AgentResult(
                    case_id=case.case_id,
                    run_index=run_index,
                    final_answer="",
                    status="error",
                    error=f"{type(exc).__name__}: {exc}",
                )
            last_result = result
            if result.termination_code:
                # Product terminal event: never retry, never treat as transient.
                return result
            if (
                result.status != "error"
                or attempt + 1 >= attempts
                or not _is_transient_error(result.error)
            ):
                return result
        return last_result  # type: ignore[return-value]

    def _score_one(self, case: EvalCase, result: AgentResult) -> Score:
        try:
            return self.adapter.score(case, result)
        except Exception as exc:
            return Score(
                case_id=case.case_id,
                metric="score_error",
                value=0.0,
                correct=False,
                detail={
                    "reason": "scorer_error",
                    "error": f"{type(exc).__name__}: {exc}",
                },
            )


_TRANSIENT_ERROR_MARKERS = (
    "apierror",
    "api error",
    "connection",
    "timeout",
    "timed out",
    "failed to resolve",
    "dns",
    "temporarily",
    "rate limit",
    "502",
    "503",
    "504",
    "服务器内部错误",
    "service unavailable",
)


def _is_transient_error(error: str) -> bool:
    text = str(error or "").casefold()
    # Terminal turn-limit codes are never transient: they represent the product
    # intentionally stopping (timeout, iteration limit, consecutive tool errors).
    # Retrying them would waste tokens and change the measured behavior.
    if any(code in text for code in ("execution_timeout", "iteration_limit", "tool_error_limit")):
        return False
    return any(marker in text for marker in _TRANSIENT_ERROR_MARKERS)
