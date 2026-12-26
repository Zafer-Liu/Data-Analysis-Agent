# -*- coding: utf-8 -*-
"""Test doubles for the evaluation harness: no network, no LLM."""

from __future__ import annotations

from .types import (
    AgentResult,
    DataSpec,
    EvalCase,
    GoldAnswer,
    Score,
    Usage,
)


def make_case(
    case_id: str,
    *,
    answer: str = "42",
    subset: str = "default",
) -> EvalCase:
    return EvalCase(
        case_id=case_id,
        benchmark="fake",
        question=f"Question for {case_id}?",
        data=DataSpec(kind="sqlite", path=":memory:"),
        gold=GoldAnswer(kind="exact", value=answer),
        subset=subset,
    )


class FakeAgent:
    """A deterministic AgentUnderTest that can simulate failures."""

    def __init__(
        self,
        answers: dict[str, str] | None = None,
        *,
        raise_for: set[str] | tuple[str, ...] = (),
        fail_once: set[str] | tuple[str, ...] = (),
        status_for: dict[str, str] | None = None,
        usage: Usage | None = None,
    ) -> None:
        self.answers = dict(answers or {})
        self.raise_for = set(raise_for)
        self.fail_once = set(fail_once)
        self.status_for = dict(status_for or {})
        self.usage = usage or Usage(prompt_tokens=1, completion_tokens=1)
        self.started = 0
        self.stopped = 0
        self.calls: list[tuple[str, int]] = []
        self.contexts: list[dict] = []
        self.concurrency_violations = 0
        self._active_context: str | None = None

    def start(self, config) -> None:
        self.started += 1

    def run_case(self, case: EvalCase, run_index: int) -> AgentResult:
        self.calls.append((case.case_id, run_index))
        if self._active_context is not None:
            self.concurrency_violations += 1
            raise AssertionError("run_case called while another case is active")

        context_id = f"{case.case_id}:{run_index}"
        self._active_context = context_id
        try:
            self.contexts.append(
                {
                    "context_id": context_id,
                    "case": case.case_id,
                    "run_index": run_index,
                    "history": [],
                }
            )
            if case.case_id in self.fail_once:
                self.fail_once.remove(case.case_id)
                raise RuntimeError("APIError: transient DNS failure")
            if case.case_id in self.raise_for:
                raise RuntimeError(f"boom:{case.case_id}")
            status = self.status_for.get(case.case_id, "ok")
            answer = str(self.answers.get(case.case_id, ""))
            return AgentResult(
                case_id=case.case_id,
                run_index=run_index,
                final_answer=answer,
                status=status,
                usage=Usage(
                    prompt_tokens=self.usage.prompt_tokens,
                    completion_tokens=self.usage.completion_tokens,
                    cached_input_tokens=self.usage.cached_input_tokens,
                    cache_write_tokens=self.usage.cache_write_tokens,
                    model_calls=self.usage.model_calls,
                    cost_usd=self.usage.cost_usd,
                ),
                elapsed_ms=1,
            )
        finally:
            self._active_context = None

    def stop(self) -> None:
        self.stopped += 1


class FakeAdapter:
    """A deterministic BenchmarkAdapter over in-memory cases."""

    name = "fake"

    def __init__(self, cases, *, fail_score_for=()) -> None:
        self.cases = list(cases)
        self.fail_score_for = set(fail_score_for)
        self.score_calls: list[str] = []

    def load_cases(self, *, split=None, limit=None) -> list[EvalCase]:
        cases = list(self.cases)
        return cases[:limit] if limit is not None else cases

    def score(self, case: EvalCase, result: AgentResult) -> Score:
        self.score_calls.append(case.case_id)
        if case.case_id in self.fail_score_for:
            raise RuntimeError(f"scorer boom:{case.case_id}")
        expected = None if case.gold is None else str(case.gold.value)
        ok = result.final_answer == expected
        return Score(
            case_id=case.case_id,
            metric="ex",
            value=1.0 if ok else 0.0,
            correct=ok,
        )

    def manifest(self) -> dict:
        return {"benchmark": self.name, "cases": len(self.cases)}
