# -*- coding: utf-8 -*-
"""Judge interfaces for open-ended benchmark answers.

Exact-match scoring works for SQL benchmarks such as BIRD, but benchmarks
such as InsightBench ask an agent for a free-form report of insights. A judge
maps ``(goal, report, gold_insights)`` to a 0-1 :class:`JudgeResult`.

Two implementations are provided:

* :class:`DeterministicKeywordJudge` - offline and reproducible. It scores
  keyword coverage of the gold insights and is intended for tests, fixtures
  and smoke runs. It is not a calibrated replacement for an LLM judge.
* :class:`LLMJudge` - a thin, SDK-free adapter over an OpenAI-compatible
  chat client. The client is injected by the caller, so the harness keeps
  no hard dependency on any provider package.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Protocol


_STOPWORDS = frozenset(
    """
    a about above after again against all also am an and any are as at be
    because been before being below between both but by can could did do does
    doing down during each few for from further had has have having he her
    here hers herself him himself his how i if in into is it its itself just
    me more most my myself no nor not of off on once only or other our ours
    ourselves out over own same she should so some such than that the their
    theirs them themselves then there these they this those through to too
    under until up very was we were what when where which while who whom why
    will with would you your yours yourself yourselves
    """.split()
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_NON_WORD_RE = re.compile(r"[^a-z0-9]+")
_JSON_FENCE_RE = re.compile(r"^```[A-Za-z0-9_-]*\s*")
_SCORE_KEYS = ("score", "value", "overall_score", "overall")


@dataclass(frozen=True)
class JudgeResult:
    """One judge verdict for one report.

    ``value`` is always a 0-1 score. ``detail`` is free-form and must stay
    JSON-serializable because the runner writes it into the JSONL trace.
    """

    value: float
    detail: dict[str, Any] = field(default_factory=dict)


class Judge(Protocol):
    """Score a free-form report against a goal and gold insights."""

    name: str

    def score(
        self,
        goal: str,
        report: str,
        gold_insights: list[str],
        **kwargs: Any,
    ) -> JudgeResult:
        ...


def _clean_insights(values: Any) -> list[str]:
    """Normalize a gold-insight payload into unique, non-empty strings."""

    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    cleaned: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text:
            cleaned.append(text)
    return list(dict.fromkeys(cleaned))


def _normalize_text(text: str) -> str:
    return _NON_WORD_RE.sub(" ", str(text or "").casefold()).strip()


def _keywords(
    text: str,
    *,
    min_length: int,
    stopwords: frozenset[str],
) -> set[str]:
    tokens = _TOKEN_RE.findall(str(text or "").casefold())
    return {
        token
        for token in tokens
        if (len(token) >= min_length or token.isdigit())
        and token not in stopwords
    }


class DeterministicKeywordJudge:
    """Offline judge based on gold-insight keyword coverage.

    Each gold insight is reduced to content keywords (stopwords and short
    tokens removed). An insight counts as *matched* when its normalized text
    appears verbatim in the report or when at least ``match_threshold`` of its
    keywords appear in the report.

    The score combines two deterministic signals:

    * ``recall`` - the fraction of gold insights that were matched.
    * ``precision`` - the mean keyword coverage of the matched insights, a
      completeness proxy for how fully each found insight was represented.

    The final value is their harmonic mean (F1). Both signals are reported in
    ``detail`` so a failure can be inspected without re-running the judge.
    """

    name = "deterministic_keyword"

    def __init__(
        self,
        *,
        match_threshold: float = 0.6,
        min_keyword_length: int = 3,
        stopwords: frozenset[str] | set[str] | None = None,
    ) -> None:
        if not 0.0 < match_threshold <= 1.0:
            raise ValueError("match_threshold must be in (0, 1]")
        if min_keyword_length < 1:
            raise ValueError("min_keyword_length must be >= 1")
        self.match_threshold = float(match_threshold)
        self.min_keyword_length = int(min_keyword_length)
        self.stopwords = (
            frozenset(stopwords) if stopwords is not None else _STOPWORDS
        )

    def score(
        self,
        goal: str,
        report: str,
        gold_insights: list[str],
        **kwargs: Any,
    ) -> JudgeResult:
        gold = _clean_insights(gold_insights)
        base = {
            "judge": self.name,
            "recall": 0.0,
            "precision": 0.0,
            "matched": [],
            "missing": [],
            "match_threshold": self.match_threshold,
        }
        if not gold:
            base["reason"] = "no_gold_insights"
            return JudgeResult(0.0, base)

        report_text = str(report or "")
        report_norm = _normalize_text(report_text)
        if not report_norm:
            base["missing"] = list(gold)
            base["reason"] = "empty_report"
            return JudgeResult(0.0, base)

        report_tokens = set(_TOKEN_RE.findall(report_norm))
        matched: list[str] = []
        missing: list[str] = []
        coverages: list[float] = []

        for insight in gold:
            normalized = _normalize_text(insight)
            keywords = _keywords(
                insight,
                min_length=self.min_keyword_length,
                stopwords=self.stopwords,
            )
            if keywords:
                coverage = len(keywords & report_tokens) / len(keywords)
            else:
                coverage = 1.0 if normalized and normalized in report_norm else 0.0

            exact = bool(normalized) and normalized in report_norm
            if exact or coverage >= self.match_threshold:
                matched.append(insight)
                coverages.append(1.0 if exact else coverage)
            else:
                missing.append(insight)

        recall = len(matched) / len(gold)
        precision = sum(coverages) / len(coverages) if coverages else 0.0
        if recall > 0.0 and precision > 0.0:
            value = 2.0 * recall * precision / (recall + precision)
        else:
            value = 0.0

        return JudgeResult(
            min(1.0, max(0.0, value)),
            {
                "judge": self.name,
                "recall": round(recall, 4),
                "precision": round(precision, 4),
                "matched": matched,
                "missing": missing,
                "match_threshold": self.match_threshold,
            },
        )


_LLM_SYSTEM_PROMPT = (
    "You are an exacting evaluator of data-analysis reports. Compare the "
    "REPORT against the GOAL and the REFERENCE INSIGHTS derived from the "
    "dataset. Judge substance, not wording: a report supports an insight when "
    "it states the same finding, even with different phrasing. Do not credit "
    "generic advice, restated questions, or claims without evidence. Return "
    "JSON only, with exactly these keys: "
    '{"score": <number from 0 to 1>, "matched_insights": [<reference insight '
    'strings that the report supports>], "missing_insights": [<reference '
    'insight strings that the report misses>], "reason": <short string>}. '
)


class LLMJudge:
    """Judge backed by an injected OpenAI-compatible chat client.

    The client is duck-typed (``client.chat.completions.create``); no SDK is
    imported here. This keeps the harness dependency-free and lets callers use
    any compatible endpoint. The class is not exercised by the offline test
    suite, which only uses the deterministic judge.
    """

    name = "llm_judge"

    def __init__(
        self,
        client: Any,
        model: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = 1024,
        json_mode: bool = True,
        max_report_chars: int = 16000,
        system_prompt: str | None = None,
    ) -> None:
        if client is None:
            raise ValueError(
                "LLMJudge requires an OpenAI-compatible client"
            )
        self.client = client
        self.model = str(model or "").strip()
        if not self.model:
            raise ValueError("LLMJudge requires a model name")
        self.temperature = float(temperature)
        self.max_tokens = max_tokens
        self.json_mode = bool(json_mode)
        self.max_report_chars = int(max_report_chars)
        self.system_prompt = system_prompt or _LLM_SYSTEM_PROMPT

    def build_messages(
        self,
        goal: str,
        report: str,
        gold_insights: list[str],
    ) -> list[dict[str, str]]:
        gold = _clean_insights(gold_insights)
        numbered = "\n".join(
            f"{index}. {insight}"
            for index, insight in enumerate(gold, start=1)
        )
        report_text = str(report or "")
        if self.max_report_chars > 0 and len(report_text) > self.max_report_chars:
            report_text = (
                report_text[: self.max_report_chars]
                + "\n[report truncated by the evaluation harness]"
            )
        user_prompt = (
            f"GOAL:\n{str(goal or '').strip()}\n\n"
            f"REFERENCE INSIGHTS ({len(gold)}):\n{numbered}\n\n"
            f"REPORT UNDER EVALUATION:\n<<<\n{report_text}\n>>>\n\n"
            "Return the JSON object now."
        )
        return [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": user_prompt},
        ]

    def score(
        self,
        goal: str,
        report: str,
        gold_insights: list[str],
        **kwargs: Any,
    ) -> JudgeResult:
        gold = _clean_insights(gold_insights)
        if not gold:
            return JudgeResult(
                0.0,
                {
                    "judge": self.name,
                    "model": self.model,
                    "matched": [],
                    "missing": [],
                    "reason": "no_gold_insights",
                },
            )

        request: dict[str, Any] = {
            "model": self.model,
            "messages": self.build_messages(goal, report, gold),
            "temperature": self.temperature,
        }
        if self.max_tokens:
            request["max_tokens"] = int(self.max_tokens)
        if self.json_mode:
            request["response_format"] = {"type": "json_object"}

        try:
            response = self.client.chat.completions.create(**request)
        except TypeError as exc:
            # Some OpenAI-compatible servers reject response_format. Retry
            # once without it, but never swallow an unrelated TypeError.
            if not self.json_mode or "response_format" not in str(exc):
                raise
            request.pop("response_format", None)
            response = self.client.chat.completions.create(**request)

        payload = _extract_json_object(_response_text(response))
        value, score_key = _coerce_score(payload)
        return JudgeResult(
            value,
            {
                "judge": self.name,
                "model": self.model,
                "score_key": score_key,
                "matched": _string_list(payload.get("matched_insights")),
                "missing": _string_list(payload.get("missing_insights")),
                "reason": str(payload.get("reason") or ""),
                "raw": payload,
            },
        )


def _response_text(response: Any) -> str:
    """Extract message text from an OpenAI-style response object or dict."""

    choices: Any
    if isinstance(response, dict):
        choices = response.get("choices") or []
    else:
        choices = getattr(response, "choices", None) or []
    if not choices:
        raise ValueError("judge response has no choices")

    choice = choices[0]
    if isinstance(choice, dict):
        message = choice.get("message") or {}
        content = (
            message.get("content")
            if isinstance(message, dict)
            else getattr(message, "content", None)
        )
    else:
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None)

    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict):
                parts.append(str(block.get("text") or ""))
            else:
                parts.append(str(getattr(block, "text", block)))
        content = "".join(parts)
    return str(content or "")


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = str(text or "").strip()
    if cleaned.startswith("```"):
        cleaned = _JSON_FENCE_RE.sub("", cleaned)
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3]
        cleaned = cleaned.strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end < start:
        raise ValueError("judge response did not contain a JSON object")
    try:
        payload = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise ValueError(f"judge response is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("judge response JSON is not an object")
    return payload


def _coerce_score(payload: dict[str, Any]) -> tuple[float, str]:
    """Read a 0-1 score from common judge response keys."""

    for key in _SCORE_KEYS:
        if key not in payload:
            continue
        try:
            value = float(payload[key])
        except (TypeError, ValueError):
            continue
        if math.isnan(value):
            continue
        if 1.0 < value <= 100.0:
            value /= 100.0
        return min(1.0, max(0.0, value)), key
    raise ValueError(
        "judge response JSON has no numeric score "
        f"(expected one of {', '.join(_SCORE_KEYS)})"
    )


def _string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value)]
