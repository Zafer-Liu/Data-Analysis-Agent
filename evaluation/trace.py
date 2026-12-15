# -*- coding: utf-8 -*-
"""Persist per-case records, traces, manifest and summary."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, is_dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .report import build_summary, render_markdown
from .types import Usage


_UNSAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def jsonable(value: Any) -> Any:
    """Convert dataclasses and common runtime types into JSON-safe values."""

    if is_dataclass(value) and not isinstance(value, type):
        return {key: jsonable(item) for key, item in asdict(value).items()}
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [jsonable(item) for item in sorted(value, key=str)]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def write_text_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def append_jsonl_lf(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


class TraceRecorder:
    """Owns the run directory and all durable evaluation output."""

    def __init__(self, config) -> None:
        self.config = config
        self.run_dir = Path(config.output_dir)
        self.run_id = config.run_id or self.run_dir.name or config.benchmark
        self.cases_path = self.run_dir / "cases.jsonl"
        self.traces_dir = self.run_dir / "traces"
        self.artifacts_dir = self.run_dir / "artifacts"
        self.records: list[dict[str, Any]] = []
        self._budget_exceeded = False
        self._started_at = datetime.now(timezone.utc).isoformat()
        self._prepare()

    def _prepare(self) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        write_text_lf(self.cases_path, "")

    def write_manifest(self, adapter, config) -> None:
        try:
            adapter_manifest = adapter.manifest()
        except Exception as exc:  # pragma: no cover - defensive
            adapter_manifest = {"error": f"{type(exc).__name__}: {exc}"}
        payload = {
            "run_id": self.run_id,
            "started_at": self._started_at,
            "adapter": adapter_manifest,
            "config": config.to_manifest(),
        }
        write_text_lf(
            self.run_dir / "manifest.json",
            json.dumps(jsonable(payload), ensure_ascii=False, indent=2) + "\n",
        )

    def write(self, case, result, score) -> None:
        # LiveSQLBench solutions and test bodies are distributed separately.
        # Keep them in the scorer, not in the reusable result traces.
        trace_case = replace(case, gold=None) if getattr(case.gold, "kind", None) == "livesqlbench" else case
        record = {"case": trace_case, "result": result, "score": score}
        append_jsonl_lf(self.cases_path, jsonable(record))

        trace_path = self.traces_dir / (
            f"{_safe_name(case.case_id)}__r{int(result.run_index)}.jsonl"
        )
        append_jsonl_lf(trace_path, jsonable(record))

        self.records.append(record)
        if self._over_budget():
            self._budget_exceeded = True

    def budget_exceeded(self) -> bool:
        return self._budget_exceeded or self._over_budget()

    def mark_budget_exceeded(self) -> None:
        self._budget_exceeded = True

    def _over_budget(self) -> bool:
        total_tokens = 0
        total_cost = 0.0
        for record in self.records:
            usage = getattr(record["result"], "usage", None) or Usage()
            total_tokens += usage.total_tokens
            total_cost += float(usage.cost_usd or 0.0)
        if (
            self.config.max_total_tokens is not None
            and total_tokens >= self.config.max_total_tokens
        ):
            return True
        if (
            self.config.max_cost_usd is not None
            and total_cost >= self.config.max_cost_usd
        ):
            return True
        return False

    def finish(self) -> dict[str, Any]:
        summary = build_summary(
            self.records,
            run_id=self.run_id,
            benchmark=self.config.benchmark,
            budget_exceeded=self._budget_exceeded,
        )
        write_text_lf(
            self.run_dir / "summary.json",
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        )
        write_text_lf(self.run_dir / "report.md", render_markdown(summary) + "\n")
        return summary


def _safe_name(value: str) -> str:
    return _UNSAFE_NAME.sub("_", str(value)).strip("_") or "case"
