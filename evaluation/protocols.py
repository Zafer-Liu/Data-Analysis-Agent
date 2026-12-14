# -*- coding: utf-8 -*-
"""The two seams of the evaluation harness."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from .types import AgentResult, EvalCase, Score

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .config import EvalConfig


class AgentUnderTest(Protocol):
    """A system that can answer one EvalCase in isolation."""

    def start(self, config: "EvalConfig") -> None:
        ...

    def run_case(self, case: EvalCase, run_index: int) -> AgentResult:
        ...

    def stop(self) -> None:
        ...


class BenchmarkAdapter(Protocol):
    """A benchmark's case loader and scorer."""

    name: str

    def load_cases(
        self,
        *,
        split: str | None = None,
        limit: int | None = None,
    ) -> list[EvalCase]:
        ...

    def score(self, case: EvalCase, result: AgentResult) -> Score:
        ...

    def manifest(self) -> dict:
        ...
