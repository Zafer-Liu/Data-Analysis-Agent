# -*- coding: utf-8 -*-
"""DABstep adapter: load tasks and score free-text answers.

DABstep (Data Agent Benchmark for Multi-step Reasoning) ships each task as
a business question with optional guidelines, a short exact answer, and a
difficulty ``level`` (``easy`` / ``hard``).  Context data is a directory of
CSV/JSON files plus a ``manual.md``.

The adapter accepts local JSON/JSONL task files (or a directory containing
them) and can optionally pull the ``adyen/DABstep`` dataset through the
``datasets`` package.  Scoring parses the last ``ANSWER:`` line, normalizes
strings/numbers/lists, and compares against the gold value.
"""

from __future__ import annotations

import ast
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable

from ..types import DataSpec, EvalCase, GoldAnswer, Score

ANSWER_INSTRUCTION = "\n\nEnd your reply with a single line: ANSWER: <value>"
ANSWER_METRIC = "answer_accuracy"

_ANSWER_LINE = re.compile(
    r"^\s*[*_`#>~\-]*\s*ANSWER\s*[*_`]*\s*:\s*(.*?)\s*[*_`]*\s*$",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(
    r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?(?:[eE][+-]?\d+)?$"
)

_QUESTION_KEYS = ("question", "prompt")
_ANSWER_KEYS = ("answer", "gold", "gold_answer")
_TASK_ID_KEYS = ("task_id", "id", "question_id")
_DATA_DIR_KEYS = ("data_dir", "data_path", "directory", "path")
_JSON_SUFFIXES = frozenset({".json"})
_JSONL_SUFFIXES = frozenset({".jsonl", ".ndjson"})


def _first(record: dict, keys: Iterable[str]) -> Any:
    for key in keys:
        if key in record and record[key] is not None:
            return record[key]
    return None


def _level(record: dict) -> str:
    value = _first(record, ("level", "difficulty"))
    if value is None:
        return "unknown"
    return str(value).strip() or "unknown"


def _gold_kind(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "numeric"
    return "exact"


def _records_from_payload(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("tasks", "questions", "data", "rows"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
        return [payload]
    return []


def _parse_jsonl(text: str) -> list[Any]:
    records: list[Any] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _looks_like_task(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    has_question = any(key in item for key in _QUESTION_KEYS)
    has_answer = any(key in item for key in _ANSWER_KEYS)
    return has_question and has_answer


def _iter_task_records(path: Path) -> Iterable[dict]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    suffix = path.suffix.lower()
    if suffix in _JSONL_SUFFIXES:
        items = _parse_jsonl(text)
    else:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            items = _parse_jsonl(text)
        else:
            items = _records_from_payload(payload)
    for item in items:
        if _looks_like_task(item):
            yield item


def _strip_wrappers(text: str) -> str:
    value = str(text).strip()
    while len(value) >= 2 and value[0] == "`" and value[-1] == "`":
        value = value[1:-1].strip()
    if (
        len(value) >= 2
        and value[0] == value[-1]
        and value[0] in {"'", '"'}
    ):
        value = value[1:-1].strip()
    return value


def _extract_answer(final_answer: str) -> str | None:
    """Return the value of the last ``ANSWER:`` line, or ``None``."""

    found: str | None = None
    for line in str(final_answer or "").splitlines():
        match = _ANSWER_LINE.match(line)
        if match:
            found = match.group(1)
    if found is None:
        return None
    return _strip_wrappers(found)


def _parse_list(text: str) -> list[Any] | None:
    stripped = text.strip()
    if len(stripped) < 2:
        return None
    if not (
        (stripped[0] == "[" and stripped[-1] == "]")
        or (stripped[0] == "(" and stripped[-1] == ")")
    ):
        return None
    for loader in (ast.literal_eval, json.loads):
        try:
            value = loader(stripped)
        except Exception:
            continue
        if isinstance(value, (list, tuple)):
            return list(value)
    return None


def _parse_number(text: str) -> float | None:
    value = text.strip()
    if value[:1] in {"$", "€", "£", "¥"}:
        value = value[1:].strip()
    if not _NUMBER_RE.match(value):
        return None
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None


def _normalize_value(value: Any) -> Any:
    """Collapse a value to a comparable scalar/float/list representation."""

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, (list, tuple)):
        return [_normalize_value(item) for item in value]
    if value is None:
        return None
    text = _strip_wrappers(str(value))
    if not text:
        return ""
    parsed_list = _parse_list(text)
    if parsed_list is not None:
        return [_normalize_value(item) for item in parsed_list]
    number = _parse_number(text)
    if number is not None:
        return number
    return " ".join(text.split()).casefold()


def _split_text_list(text: str) -> list[str]:
    parts = re.split(r"\s*(?:,|;|\band\b)\s*", str(text))
    return [part for part in parts if part]


def _values_match(pred: Any, gold: Any, tolerance: float) -> bool:
    if isinstance(gold, list) and isinstance(pred, str):
        pred = [_normalize_value(part) for part in _split_text_list(pred)]
    elif isinstance(pred, list) and isinstance(gold, str):
        gold = [_normalize_value(part) for part in _split_text_list(gold)]
    if isinstance(gold, list):
        if not isinstance(pred, list) or len(pred) != len(gold):
            return False
        return all(
            _values_match(pred_item, gold_item, tolerance)
            for pred_item, gold_item in zip(pred, gold)
        )
    if isinstance(gold, float) and isinstance(pred, float):
        return math.isclose(
            pred, gold, rel_tol=tolerance, abs_tol=tolerance
        )
    return pred == gold


class DabstepAdapter:
    """DABstep loader and answer-accuracy scorer."""

    name = "dabstep"

    def __init__(
        self,
        tasks_path: str | None = None,
        data_root: str | None = None,
        *,
        hf_dataset: str = "adyen/DABstep",
        hf_config: str | None = None,
        hf_split: str = "dev",
        numeric_tolerance: float = 1e-6,
    ) -> None:
        self.tasks_path = Path(tasks_path) if tasks_path else None
        self.data_root = Path(data_root) if data_root else None
        self.hf_dataset = hf_dataset
        self.hf_config = hf_config
        self.hf_split = hf_split
        self.numeric_tolerance = float(numeric_tolerance)
        if self.tasks_path is not None and not self.tasks_path.exists():
            raise FileNotFoundError(
                f"DABstep tasks path not found: {self.tasks_path}"
            )
        self._records_cache: list[dict] | None = None

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def load_cases(
        self,
        *,
        split: str | None = None,
        limit: int | None = None,
    ) -> list[EvalCase]:
        if self.tasks_path is not None:
            records = list(self._local_records())
            if split and split not in {"all", "*"}:
                records = [
                    record
                    for record in records
                    if _level(record) == str(split)
                ]
        elif split in {"easy", "hard"}:
            records = [
                record
                for record in self._hf_records(split=self.hf_split)
                if _level(record) == split
            ]
        else:
            records = self._hf_records(split=split or self.hf_split)

        if limit is not None:
            records = records[: max(0, int(limit))]
        return [
            self._to_case(record, index)
            for index, record in enumerate(records)
        ]

    def _local_records(self) -> list[dict]:
        if self._records_cache is None:
            self._records_cache = list(self._read_local_records())
        return self._records_cache

    def _read_local_records(self) -> Iterable[dict]:
        path = self.tasks_path
        if path is None:
            return
        if path.is_file():
            files = [path]
        else:
            files = sorted(
                item
                for item in path.rglob("*")
                if item.is_file()
                and item.suffix.lower()
                in (_JSON_SUFFIXES | _JSONL_SUFFIXES)
            )
        for file in files:
            yield from _iter_task_records(file)

    def _hf_records(self, *, split: str | None) -> list[dict]:
        try:
            from datasets import load_dataset
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError(
                "loading adyen/DABstep requires the optional 'datasets' "
                "package; install it or pass tasks_path instead"
            ) from exc
        kwargs: dict[str, Any] = {"split": split or self.hf_split}
        if self.hf_config:
            kwargs["name"] = self.hf_config
        dataset = load_dataset(self.hf_dataset, **kwargs)
        return [dict(row) for row in dataset]

    def _to_case(self, record: dict, index: int) -> EvalCase:
        task_id = _first(record, _TASK_ID_KEYS)
        if task_id is None:
            task_id = f"task-{index}"

        question = str(_first(record, _QUESTION_KEYS) or "").strip()
        guidelines = record.get("guidelines")
        guidelines = "" if guidelines is None else str(guidelines).strip()
        if guidelines:
            question = f"{question}\n\nGuidelines:\n{guidelines}"

        answer = _first(record, _ANSWER_KEYS)
        level = _level(record)
        data_dir = self._task_dir(record, task_id)

        return EvalCase(
            case_id=f"dabstep-{task_id}",
            benchmark=self.name,
            question=question,
            data=DataSpec(kind="directory", path=data_dir),
            gold=GoldAnswer(kind=_gold_kind(answer), value=answer),
            answer_instruction=ANSWER_INSTRUCTION,
            subset=level,
            metadata={
                "task_id": task_id,
                "guidelines": guidelines,
                "level": level,
                "data_dir": data_dir,
            },
        )

    def _task_dir(self, record: dict, task_id: Any) -> str | None:
        explicit = _first(record, _DATA_DIR_KEYS)
        if explicit is not None:
            candidate = Path(str(explicit))
            if not candidate.is_absolute():
                base = self._task_base()
                if base is not None:
                    candidate = base / candidate
            return str(candidate)

        candidates: list[Path] = []
        if self.data_root is not None:
            candidates.append(self.data_root / str(task_id))
            candidates.append(self.data_root)
        if self.tasks_path is not None:
            base = self._task_base()
            if base is not None:
                candidates.append(base / str(task_id))
                candidates.append(base)
        for candidate in candidates:
            if candidate.is_dir():
                return str(candidate)
        if candidates:
            return str(candidates[0])
        return None

    def _task_base(self) -> Path | None:
        if self.tasks_path is None:
            return None
        if self.tasks_path.is_dir():
            return self.tasks_path
        return self.tasks_path.parent

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def score(self, case: EvalCase, result) -> Score:
        gold = case.gold.value if case.gold is not None else None
        raw = _extract_answer(getattr(result, "final_answer", "") or "")

        if case.gold is None or gold is None:
            return Score(
                case.case_id,
                ANSWER_METRIC,
                0.0,
                False,
                {
                    "reason": "no_gold",
                    "pred": raw,
                    "gold": gold,
                    "level": case.subset,
                },
            )
        if raw is None or not raw.strip():
            return Score(
                case.case_id,
                ANSWER_METRIC,
                0.0,
                False,
                {
                    "reason": "no_answer",
                    "pred": None,
                    "gold": gold,
                    "level": case.subset,
                },
            )

        correct = _values_match(
            _normalize_value(raw),
            _normalize_value(gold),
            self.numeric_tolerance,
        )
        return Score(
            case.case_id,
            ANSWER_METRIC,
            1.0 if correct else 0.0,
            correct,
            {"pred": raw, "gold": gold, "level": case.subset},
        )

    def manifest(self) -> dict:
        manifest = {
            "benchmark": self.name,
            "source": (
                "local" if self.tasks_path is not None else "huggingface"
            ),
            "tasks_path": (
                str(self.tasks_path) if self.tasks_path is not None else None
            ),
            "data_root": (
                str(self.data_root) if self.data_root is not None else None
            ),
            "hf_dataset": self.hf_dataset,
            "hf_config": self.hf_config,
            "hf_split": self.hf_split,
        }
        if self.tasks_path is not None:
            manifest["cases"] = len(self._local_records())
        else:
            manifest["cases"] = None
        return manifest
