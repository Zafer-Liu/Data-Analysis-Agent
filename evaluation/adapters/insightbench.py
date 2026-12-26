# -*- coding: utf-8 -*-
"""InsightBench adapter: business-analysis cases scored by a judge.

InsightBench ships one JSON record per dataset plus a CSV of the underlying
business data. Each record carries the analysis goal, the curated ground-truth
insights and (optionally) a rich ``insight_list``. This adapter maps one record
to one :class:`EvalCase` and delegates report scoring to an injected
:class:`~evaluation.judges.Judge`.

Local sources are fully offline and are what the tests use:

* a JSONL file whose lines are InsightBench records (``csv_path`` may point at
  a CSV next to the JSONL file);
* a directory of InsightBench JSON records, including a cloned
  ``insight-bench`` repository (``json/*.json`` or ``data/notebooks/*.json``
  with CSVs under ``data/notebooks/csvs``).

The Hugging Face dataset ``ServiceNow/insight_bench`` is supported optionally
through the ``datasets`` package. The Hugging Face repository stores only the
JSON records (plus notebooks), not the CSV files, so the adapter downloads a
missing CSV from the benchmark's GitHub repository into a local cache. That
path is never touched by the test suite.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from ..judges import Judge
from ..types import AgentResult, DataSpec, EvalCase, GoldAnswer, Score


HF_REPO_ID = "ServiceNow/insight_bench"
_GITHUB_RAW = (
    "https://raw.githubusercontent.com/ServiceNow/insight-bench/main"
)

_ANSWER_INSTRUCTION = (
    "\n\nAnalyze the attached CSV dataset and write a final report. Start "
    "with the key insights the goal asks for, as a numbered list; for each "
    "insight, state the evidence found in the data. End with concrete, "
    "actionable steps the business should take. Do not ask clarifying "
    "questions."
)

_METRIC = "insight_score"


class InsightBenchAdapter:
    """Load InsightBench cases and score agent reports with a judge."""

    name = "insightbench"

    def __init__(
        self,
        data_root: str | None = None,
        judge: Judge | None = None,
        *,
        use_hf: bool = False,
        repo_id: str = HF_REPO_ID,
        cache_dir: str | None = None,
    ) -> None:
        if not use_hf and data_root is None:
            raise ValueError(
                "InsightBenchAdapter requires data_root unless use_hf=True"
            )
        self.data_root = Path(data_root) if data_root else None
        self.judge = judge
        self.use_hf = bool(use_hf)
        self.repo_id = str(repo_id or HF_REPO_ID)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._local_cache: list[tuple[dict[str, Any], Path]] | None = None
        self._hf_cache: list[dict[str, Any]] | None = None

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def load_cases(
        self,
        *,
        split: str | None = None,
        limit: int | None = None,
    ) -> list[EvalCase]:
        """Load cases, optionally filtering by domain and truncating.

        ``split`` selects a domain (``subset``) case-insensitively. The
        synthetic names ``all``, ``train`` and ``default`` mean "no filter",
        because InsightBench has no official train/test split.
        """

        entries = (
            self._hf_entries() if self.use_hf else self._local_entries()
        )
        cases = [self._to_case(record, base) for record, base in entries]

        if split is not None and split.strip().casefold() not in {
            "all",
            "train",
            "default",
        }:
            wanted = split.strip().casefold()
            cases = [
                case for case in cases
                if case.subset.strip().casefold() == wanted
            ]
        if limit is not None:
            cases = cases[: max(0, int(limit))]
        return cases

    def _local_entries(self) -> list[tuple[dict[str, Any], Path]]:
        if self._local_cache is not None:
            return self._local_cache
        root = self.data_root
        if root is None:
            raise ValueError("data_root is not configured")
        if root.is_file():
            entries = [
                (record, root.parent)
                for record in self._read_file(root)
            ]
        elif root.is_dir():
            entries = []
            for path in sorted(self._json_dir(root).glob("*.json")):
                for record in self._read_file(path):
                    entries.append((record, path.parent))
        else:
            raise FileNotFoundError(f"InsightBench source not found: {root}")
        if not entries:
            raise ValueError(
                f"no InsightBench records found under {root}"
            )
        self._local_cache = entries
        return entries

    @staticmethod
    def _json_dir(root: Path) -> Path:
        for candidate in (
            root / "json",
            root / "data" / "notebooks",
            root,
        ):
            if candidate.is_dir() and any(candidate.glob("*.json")):
                return candidate
        raise ValueError(
            f"no InsightBench JSON records found under {root}; expected "
            "json/*.json, data/notebooks/*.json or *.json"
        )

    @staticmethod
    def _read_file(path: Path) -> list[dict[str, Any]]:
        text = path.read_text(encoding="utf-8")
        if path.suffix.casefold() == ".jsonl":
            records = [
                json.loads(line)
                for line in text.splitlines()
                if line.strip()
            ]
        else:
            payload = json.loads(text)
            records = payload if isinstance(payload, list) else [payload]
        result: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                raise ValueError(
                    f"InsightBench record in {path} is not a JSON object"
                )
            result.append(record)
        return result

    def _hf_entries(self) -> list[tuple[dict[str, Any], None]]:
        if self._hf_cache is None:
            try:
                from datasets import load_dataset
            except ImportError as exc:  # pragma: no cover - optional path
                raise ImportError(
                    "Hugging Face loading requires the optional 'datasets' "
                    "package; install it or use a local data_root"
                ) from exc
            try:
                dataset = load_dataset(
                    self.repo_id, "json", split="train"
                )
            except Exception as exc:  # pragma: no cover - network path
                raise RuntimeError(
                    f"failed to load {self.repo_id!r} through datasets: {exc}"
                ) from exc
            self._hf_cache = [dict(row) for row in dataset]
        return [(record, None) for record in self._hf_cache]

    # ------------------------------------------------------------------
    # Mapping
    # ------------------------------------------------------------------

    def _to_case(
        self,
        record: dict[str, Any],
        base_dir: Path | None,
    ) -> EvalCase:
        metadata = record.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}

        goal = _first_value(
            record.get("goal"),
            record.get("question"),
            metadata.get("goal"),
            metadata.get("question"),
        )
        if not goal:
            raise ValueError(
                f"InsightBench record {self._record_label(record)!r} "
                "has no goal/question"
            )

        csv_field = self._csv_field(record)
        if not csv_field:
            raise ValueError(
                f"InsightBench record {self._record_label(record)!r} "
                "has no CSV path"
            )

        insights, insight_list = self._insights(record)
        dataset_id = _first_value(
            record.get("dataset_id"),
            record.get("case_id"),
            record.get("id"),
            record.get("name"),
        )
        dataset_id = str(dataset_id or Path(csv_field).stem)
        domain = self._domain(record)

        if self.use_hf:
            csv_path = self._hf_csv_path(record, csv_field)
            source = f"hf:{self.repo_id}"
        else:
            if base_dir is None:
                raise ValueError("local InsightBench record has no base dir")
            csv_path = self._local_csv_path(record, base_dir, csv_field)
            source = str(base_dir)

        questions: list[str] = []
        for item in insight_list:
            if isinstance(item, dict):
                question = str(item.get("question") or "").strip()
                if question:
                    questions.append(question)

        return EvalCase(
            case_id=f"insightbench-{dataset_id}",
            benchmark=self.name,
            question=str(goal).strip(),
            data=DataSpec(kind="csv", path=csv_path),
            gold=GoldAnswer(kind="insights", value=insights),
            answer_instruction=_ANSWER_INSTRUCTION,
            subset=domain,
            metadata={
                "dataset_id": dataset_id,
                "category": metadata.get("category"),
                "role": metadata.get("role"),
                "header": metadata.get("header"),
                "dataset_description": metadata.get("dataset_description"),
                "summary": record.get("summary"),
                "num_insights": len(insights),
                "insight_questions": questions,
                "csv_source": csv_field,
                "source": source,
            },
        )

    @staticmethod
    def _csv_field(record: dict[str, Any]) -> str:
        value = _first_value(
            record.get("dataset_csv_path"),
            record.get("user_dataset_csv_path"),
            record.get("csv_path"),
            record.get("csv"),
            record.get("data_path"),
        )
        return str(value or "").strip()

    @staticmethod
    def _record_label(record: dict[str, Any]) -> str:
        return str(
            _first_value(
                record.get("case_id"),
                record.get("dataset_id"),
                record.get("id"),
                record.get("name"),
                record.get("dataset_csv_path"),
                record.get("csv_path"),
                "<unknown>",
            )
        )

    def _insights(
        self, record: dict[str, Any]
    ) -> tuple[list[str], list[Any]]:
        insight_list = record.get("insight_list") or []
        if not isinstance(insight_list, list):
            insight_list = []
        explicit = _first_value(
            record.get("insights") or None,
            record.get("gold_insights") or None,
            record.get("ground_truth_insights") or None,
        )
        if explicit is not None:
            items = explicit if isinstance(explicit, (list, tuple)) else [explicit]
        else:
            items = insight_list

        insights: list[str] = []
        for item in items:
            if isinstance(item, dict):
                item = item.get("insight") or item.get("text") or ""
            text = str(item or "").strip()
            if text:
                insights.append(text)
        return list(dict.fromkeys(insights)), insight_list

    @staticmethod
    def _domain(record: dict[str, Any]) -> str:
        metadata = record.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        value = _first_value(
            record.get("domain"),
            record.get("category"),
            metadata.get("category"),
            metadata.get("domain"),
        )
        return str(value).strip() if value else "default"

    # ------------------------------------------------------------------
    # CSV resolution
    # ------------------------------------------------------------------

    def _local_csv_path(
        self,
        record: dict[str, Any],
        base_dir: Path,
        csv_field: str,
    ) -> str:
        raw_path = Path(csv_field)
        if raw_path.is_absolute() and raw_path.is_file():
            return str(raw_path.resolve())

        candidates: list[Path] = []
        seen: set[str] = set()

        def add(path: Path | None) -> None:
            if path is None:
                return
            key = str(path)
            if key not in seen:
                seen.add(key)
                candidates.append(path)

        add(base_dir / raw_path)
        add(base_dir / raw_path.name)

        anchors: list[Path] = [base_dir]
        if self.data_root is not None:
            anchors.append(self.data_root)
        anchors.extend(list(base_dir.parents)[:3])
        for anchor in anchors:
            add(anchor / raw_path)
            add(anchor / raw_path.name)
            add(anchor / "csvs" / raw_path.name)
            add(anchor / "notebooks" / "csvs" / raw_path.name)
            add(anchor / "data" / "notebooks" / "csvs" / raw_path.name)

        for candidate in candidates:
            if candidate.is_file():
                return str(candidate.resolve())

        tried = ", ".join(str(path) for path in candidates[:6])
        raise FileNotFoundError(
            f"CSV for InsightBench record {self._record_label(record)!r} "
            f"not found; tried: {tried}"
        )

    def _hf_csv_path(
        self,
        record: dict[str, Any],
        csv_field: str,
    ) -> str:
        # A local clone can satisfy the CSV lookup even when records come
        # from Hugging Face.
        if self.data_root is not None:
            try:
                return self._local_csv_path(
                    record, self.data_root, csv_field
                )
            except FileNotFoundError:
                pass

        raw_path = Path(csv_field)
        cache_root = self.cache_dir or (
            Path.home() / ".cache" / "insightbench"
        )
        target = cache_root / "csvs" / raw_path.name
        if target.is_file():
            return str(target)

        url = f"{_GITHUB_RAW}/{raw_path.as_posix()}"
        try:
            import urllib.request

            with urllib.request.urlopen(url, timeout=120) as response:
                data = response.read()
        except Exception as exc:  # pragma: no cover - network path
            raise RuntimeError(
                f"could not download InsightBench CSV {url}: {exc}"
            ) from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)

    # ------------------------------------------------------------------
    # Scoring and manifest
    # ------------------------------------------------------------------

    def score(self, case: EvalCase, result: AgentResult) -> Score:
        judge_name = getattr(self.judge, "name", None) or ""
        gold: list[str] = []
        if case.gold is not None and case.gold.kind == "insights":
            raw = case.gold.value
            items = [raw] if isinstance(raw, str) else (raw or [])
            gold = [
                str(item).strip()
                for item in items
                if str(item).strip()
            ]

        report = str(result.final_answer or "").strip()
        if not report:
            return Score(
                case.case_id,
                _METRIC,
                0.0,
                None,
                {
                    "judge": judge_name,
                    "matched": [],
                    "missing": gold,
                    "reason": "empty_report",
                    "status": result.status,
                },
            )
        if not gold:
            return Score(
                case.case_id,
                _METRIC,
                0.0,
                None,
                {
                    "judge": judge_name,
                    "matched": [],
                    "missing": [],
                    "reason": "no_gold_insights",
                    "status": result.status,
                },
            )
        if self.judge is None:
            raise ValueError(
                "InsightBenchAdapter requires an injected judge to score "
                "a non-empty report"
            )

        verdict = self.judge.score(
            goal=case.question,
            report=report,
            gold_insights=gold,
            case=case,
            result=result,
        )
        value = float(verdict.value)
        if math.isnan(value):
            value = 0.0
        value = min(1.0, max(0.0, value))

        detail = dict(verdict.detail or {})
        detail["judge"] = judge_name or type(self.judge).__name__
        detail.setdefault("matched", [])
        detail.setdefault("missing", [])
        detail["status"] = result.status
        return Score(case.case_id, _METRIC, value, None, detail)

    def manifest(self) -> dict[str, Any]:
        if self.use_hf:
            return {
                "benchmark": self.name,
                "backend": "huggingface",
                "repo_id": self.repo_id,
                "cases": None,
                "judge": getattr(self.judge, "name", None),
            }
        entries = self._local_entries()
        domains = sorted({self._domain(record) for record, _ in entries})
        return {
            "benchmark": self.name,
            "backend": "local",
            "source": str(self.data_root),
            "cases": len(entries),
            "domains": domains,
            "judge": getattr(self.judge, "name", None),
        }


def _first_value(*values: Any) -> Any:
    """Return the first value that is neither None nor an empty string."""

    for value in values:
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None
