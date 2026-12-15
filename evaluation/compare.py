# -*- coding: utf-8 -*-
"""Compare two evaluation runs case by case and by aggregate metrics."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


def load_run(run_dir: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    run = Path(run_dir)
    summary: dict[str, Any] = {}
    summary_path = run / "summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    records: list[dict[str, Any]] = []
    cases_path = run / "cases.jsonl"
    if cases_path.exists():
        records = [
            json.loads(line)
            for line in cases_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return summary, records


def _value(record: dict[str, Any]) -> float:
    return float((record.get("score") or {}).get("value") or 0.0)


def _reason(record: dict[str, Any]) -> str:
    score = record.get("score") or {}
    detail = score.get("detail") or {}
    if score.get("correct") is False:
        return str(detail.get("reason") or "wrong_answer")
    return "correct"


def _gold_text(case: dict[str, Any]) -> str:
    """The reference SQL as text, for BIRD (string) and LiveSQLBench (dict) gold."""

    value = (case.get("gold") or {}).get("value")
    if isinstance(value, dict):
        return "\n".join(str(item) for item in value.get("sol_sql") or [])
    return str(value or "")


def _group_mean(
    records: dict[str, dict[str, Any]], group_key: str
) -> dict[str, dict[str, float]]:
    groups: dict[str, list[float]] = defaultdict(list)
    for record in records.values():
        case = record.get("case") or {}
        if group_key == "db":
            group = str((case.get("metadata") or {}).get("db_id") or "unknown")
        else:
            group = str(case.get("subset") or "default")
        groups[group].append(_value(record))
    return {
        group: {
            "mean": round(sum(values) / len(values), 6),
            "n": len(values),
        }
        for group, values in sorted(groups.items())
    }


def _tool_errors(records: dict[str, dict[str, Any]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for record in records.values():
        for call in (record.get("result") or {}).get("tool_calls", []):
            if call.get("ok", True):
                continue
            label = f"{call.get('name')}: {str(call.get('error') or '')[:100]}"
            counts[label] += 1
    return dict(counts.most_common(30))


def _reasons(records: dict[str, dict[str, Any]]) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for record in records.values():
        counts[_reason(record)] += 1
    return dict(counts.most_common())


def _paired_delta_ci95(
    before: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    case_ids: list[str],
    *,
    iterations: int = 5_000,
    seed: int = 20_261_209,
) -> dict[str, Any]:
    """Percentile bootstrap over paired per-case score differences."""

    differences = [
        _value(after[case_id]) - _value(before[case_id]) for case_id in case_ids
    ]
    if not differences:
        return {
            "lower": None,
            "upper": None,
            "method": "paired_percentile_bootstrap",
            "iterations": 0,
            "seed": seed,
        }
    rng = random.Random(seed)
    count = len(differences)
    means = []
    for _ in range(iterations):
        means.append(
            sum(differences[rng.randrange(count)] for _ in range(count)) / count
        )
    means.sort()
    return {
        "lower": round(means[round(0.025 * (iterations - 1))], 6),
        "upper": round(means[round(0.975 * (iterations - 1))], 6),
        "method": "paired_percentile_bootstrap",
        "iterations": iterations,
        "seed": seed,
    }


def compare_runs(
    before_dir: str | Path,
    after_dir: str | Path,
    output_dir: str | Path | None = None,
) -> dict[str, Any]:
    before_summary, before_records = load_run(before_dir)
    after_summary, after_records = load_run(after_dir)
    before = {
        record["case"]["case_id"]: record
        for record in before_records
        if (record.get("case") or {}).get("case_id")
    }
    after = {
        record["case"]["case_id"]: record
        for record in after_records
        if (record.get("case") or {}).get("case_id")
    }
    both = sorted(set(before) & set(after))
    common = [
        case_id for case_id in both
        if all(
            (runs[case_id].get("score") or {}).get("metric") != "unscored"
            for runs in (before, after)
        )
    ]
    before_common = {case_id: before[case_id] for case_id in common}
    after_common = {case_id: after[case_id] for case_id in common}

    before_ex = (
        sum(_value(record) for record in before_common.values()) / len(common)
        if common
        else 0.0
    )
    after_ex = (
        sum(_value(record) for record in after_common.values()) / len(common)
        if common
        else 0.0
    )
    flips_up = [
        case_id for case_id in common
        if _value(before_common[case_id]) == 0 and _value(after_common[case_id]) == 1
    ]
    flips_down = [
        case_id for case_id in common
        if _value(before_common[case_id]) == 1 and _value(after_common[case_id]) == 0
    ]

    case_details = []
    for case_id in common:
        before_record = before_common[case_id]
        after_record = after_common[case_id]
        before_value = _value(before_record)
        after_value = _value(after_record)
        if before_value == 1 and after_value == 1:
            continue
        case = after_record.get("case") or before_record.get("case") or {}
        before_detail = (before_record.get("score") or {}).get("detail") or {}
        after_detail = (after_record.get("score") or {}).get("detail") or {}
        case_details.append(
            {
                "case_id": case_id,
                "subset": case.get("subset"),
                "db_id": (case.get("metadata") or {}).get("db_id"),
                "before": before_value,
                "after": after_value,
                "before_reason": _reason(before_record),
                "after_reason": _reason(after_record),
                "gold_sql": _gold_text(case),
                "before_pred": str(before_detail.get("pred_sql") or ""),
                "after_pred": str(after_detail.get("pred_sql") or ""),
            }
        )

    result = {
        "before": str(before_dir),
        "after": str(after_dir),
        "common_cases": len(common),
        "unscored_pairs": len(both) - len(common),
        "before_only": sorted(set(before) - set(after)),
        "after_only": sorted(set(after) - set(before)),
        "before_ex": round(before_ex, 6),
        "after_ex": round(after_ex, 6),
        "delta": round(after_ex - before_ex, 6),
        "delta_ci95": _paired_delta_ci95(before_common, after_common, common),
        "flips_up": flips_up,
        "flips_down": flips_down,
        "case_details": case_details,
        "by_subset": _join_groups(
            _group_mean(before_common, "subset"),
            _group_mean(after_common, "subset"),
        ),
        "by_db": _join_groups(
            _group_mean(before_common, "db"),
            _group_mean(after_common, "db"),
        ),
        "failure_reasons": {
            "before": _reasons(before_common),
            "after": _reasons(after_common),
        },
        "tool_errors": {
            "before": _tool_errors(before_common),
            "after": _tool_errors(after_common),
        },
        "usage": {
            "before": before_summary.get("usage") or {},
            "after": after_summary.get("usage") or {},
        },
        "efficiency": {
            "before": before_summary.get("efficiency") or {},
            "after": after_summary.get("efficiency") or {},
        },
        "latency": {
            "before": before_summary.get("latency_ms") or {},
            "after": after_summary.get("latency_ms") or {},
        },
    }

    target = Path(output_dir) if output_dir else Path(after_dir) / "comparison"
    target.mkdir(parents=True, exist_ok=True)
    (target / "comparison.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (target / "comparison.md").write_text(
        render_markdown(result) + "\n", encoding="utf-8", newline="\n"
    )
    result["output_dir"] = str(target)
    return result


def _join_groups(
    before: dict[str, dict[str, float]],
    after: dict[str, dict[str, float]],
) -> dict[str, dict[str, float]]:
    groups = sorted(set(before) | set(after))
    result: dict[str, dict[str, float]] = {}
    for group in groups:
        before_mean = float((before.get(group) or {}).get("mean") or 0.0)
        after_mean = float((after.get(group) or {}).get("mean") or 0.0)
        result[group] = {
            "before": round(before_mean, 6),
            "after": round(after_mean, 6),
            "delta": round(after_mean - before_mean, 6),
            "n": int((after.get(group) or before.get(group) or {}).get("n") or 0),
        }
    return result


def _table(title: str, rows: dict[str, dict[str, float]]) -> list[str]:
    lines = [
        f"## {title}",
        "",
        "| Group | Before | After | Delta | N |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for group, values in rows.items():
        lines.append(
            f"| {group} | {values['before']:.4f} | {values['after']:.4f} | "
            f"{values['delta']:+.4f} | {values['n']} |"
        )
    lines.append("")
    return lines


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        "# Before / After Comparison",
        "",
        f"- Before: `{result['before']}`",
        f"- After: `{result['after']}`",
        f"- Scored pairs: {result['common_cases']}; unscored pairs excluded: {result.get('unscored_pairs', 0)}",
        f"- Score (BIRD: EX, LiveSQLBench: success rate): "
        f"**{result['before_ex']:.4f} -> {result['after_ex']:.4f} "
        f"({result['delta']:+.4f})**",
        f"- Paired delta 95% CI: [{result['delta_ci95']['lower']}, "
        f"{result['delta_ci95']['upper']}] "
        f"({result['delta_ci95']['method']}, "
        f"{result['delta_ci95']['iterations']} resamples)",
        f"- Flips up: {len(result['flips_up'])} {result['flips_up']}",
        f"- Flips down: {len(result['flips_down'])} {result['flips_down']}",
        "",
    ]
    lines += _table("By difficulty", result["by_subset"])
    lines += _table("By database", result["by_db"])

    lines += ["## Failure reasons", ""]
    for label in ("before", "after"):
        lines.append(f"- **{label}**: {result['failure_reasons'][label]}")
    lines.append("")

    lines += ["## Tool errors", ""]
    for label in ("before", "after"):
        lines.append(f"- **{label}**: {result['tool_errors'][label]}")
    lines.append("")

    details = result.get("case_details") or []
    if details:
        lines += ["## Case details", ""]
        for item in details[:40]:
            lines.append(
                f"### {item['case_id']} ({item['subset']}, {item['db_id']}) "
                f"{item['before']:.0f} -> {item['after']:.0f}"
            )
            lines.append(
                f"- Reasons: `{item['before_reason']}` -> "
                f"`{item['after_reason']}`"
            )
            lines.append(f"- Gold: `{item['gold_sql'][:600]}`")
            lines.append(f"- Before: `{item['before_pred'][:600]}`")
            lines.append(f"- After: `{item['after_pred'][:600]}`")
            lines.append("")
        if len(details) > 40:
            lines.append(
                f"- ... {len(details) - 40} more cases in comparison.json"
            )
            lines.append("")

    lines += ["## Usage and latency", ""]
    for label in ("before", "after"):
        usage = result["usage"].get(label) or {}
        latency = result["latency"].get(label) or {}
        efficiency = result["efficiency"].get(label) or {}
        lines.append(
            f"- **{label}**: tokens={usage.get('total_tokens', 0)}, "
            f"cost={usage.get('cost_usd')}, "
            f"tokens/correct={efficiency.get('tokens_per_correct')}, "
            f"cost/correct={efficiency.get('cost_per_correct_usd')}, "
            f"p50={latency.get('p50', 0)}ms, p95={latency.get('p95', 0)}ms"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evaluation.compare")
    parser.add_argument("--before", required=True)
    parser.add_argument("--after", required=True)
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    result = compare_runs(args.before, args.after, args.output)
    print(
        json.dumps(
            {
                "common_cases": result["common_cases"],
                "before_ex": result["before_ex"],
                "after_ex": result["after_ex"],
                "delta": result["delta"],
                "flips_up": len(result["flips_up"]),
                "flips_down": len(result["flips_down"]),
                "output_dir": result["output_dir"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
