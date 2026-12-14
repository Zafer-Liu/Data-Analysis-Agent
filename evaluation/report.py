# -*- coding: utf-8 -*-
"""Aggregate per-case records into a run summary and a Markdown report."""

from __future__ import annotations

from typing import Any


def build_summary(
    records: list[dict[str, Any]],
    *,
    run_id: str,
    benchmark: str,
    budget_exceeded: bool,
) -> dict[str, Any]:
    total = len(records)
    metrics: dict[str, dict[str, Any]] = {}
    by_subset: dict[str, dict[str, dict[str, Any]]] = {}
    status_counts: dict[str, int] = {}
    score_reasons: dict[str, int] = {}
    score_errors = 0
    unscored: dict[str, int] = {}
    groups: dict[str, dict] = {}
    total_tokens = 0
    total_cost = 0.0
    usage_records = 0
    priced_records = 0
    final_sql_counts: dict[str, int] = {}
    gate_retries = 0
    gate_retry_cases = 0
    knowledge: dict[str, dict[str, int]] = {}
    latencies: list[int] = []

    for record in records:
        case = record["case"]
        result = record["result"]
        score = record["score"]

        status = str(result.status)
        status_counts[status] = status_counts.get(status, 0) + 1
        termination_code = str(getattr(result, "termination_code", "") or "")
        if termination_code:
            # Product terminal event codes get their own bucket so they are never
            # conflated with transient API errors or genuine SQL failures.
            status_counts[f"term:{termination_code}"] = (
                status_counts.get(f"term:{termination_code}", 0) + 1
            )
        latencies.append(int(result.elapsed_ms or 0))
        retries = int(getattr(result, "final_answer_gate_retries", 0) or 0)
        gate_retries += retries
        gate_retry_cases += int(retries > 0)

        usage = getattr(result, "usage", None)
        if usage is not None:
            usage_records += 1
            total_tokens += usage.total_tokens
            if usage.cost_usd is not None:
                priced_records += 1
                total_cost += float(usage.cost_usd)

        detail = score.detail or {}
        final_sql_status = str(detail.get("final_sql_status") or "")
        if final_sql_status:
            final_sql_counts[final_sql_status] = (
                final_sql_counts.get(final_sql_status, 0) + 1
            )
        _add_knowledge(knowledge, detail.get("knowledge"))

        if score.metric == "score_error":
            score_errors += 1
            continue

        if score.metric == "unscored":
            reason = str(detail.get("reason") or "unknown")
            unscored[reason] = unscored.get(reason, 0) + 1
            continue

        _add_metric(metrics, score)
        if benchmark == "livesqlbench":
            for dimension in ("category", "difficulty", "db_id"):
                label = str(case.metadata.get(dimension) or "unknown")
                _add_metric(groups.setdefault(dimension, {}).setdefault(label, {}), score)
        subset = getattr(case, "subset", "default") or "default"
        _add_metric(by_subset.setdefault(subset, {}), score)
        if score.correct is False:
            reason = str((score.detail or {}).get("reason") or "wrong_answer")
            score_reasons[reason] = score_reasons.get(reason, 0) + 1

    failure_taxonomy = dict(status_counts)
    if score_errors:
        failure_taxonomy["score_error"] = score_errors
    failure_taxonomy.update(
        {f"score:{name}": count for name, count in score_reasons.items()}
    )

    finished_metrics = {
        name: _finish_bucket(bucket) for name, bucket in metrics.items()
    }
    # BIRD reports execution accuracy, LiveSQLBench per-instance success; either
    # names the primary score when present, whatever the first record carried.
    primary_metric = next(
        (name for name in ("ex", "success") if name in finished_metrics),
        next(iter(finished_metrics), ""),
    )
    primary_correct = (
        int(finished_metrics[primary_metric]["correct"]) if primary_metric else 0
    )
    cost_status = (
        "complete"
        if usage_records and priced_records == usage_records
        else "partial"
        if priced_records
        else "unavailable"
    )
    cost_usd = round(total_cost, 6) if priced_records else None

    return {
        "run_id": run_id,
        "benchmark": benchmark,
        "runs": total,
        "metrics": finished_metrics,
        "by_subset": {
            subset: {
                name: _finish_bucket(bucket) for name, bucket in buckets.items()
            }
            for subset, buckets in by_subset.items()
        },
        "usage": {
            "total_tokens": total_tokens,
            "cost_usd": cost_usd,
            "cost_status": cost_status,
            "priced_runs": priced_records,
            "runs_with_usage": usage_records,
        },
        "efficiency": {
            "metric": primary_metric or None,
            "tokens_per_correct": (
                round(total_tokens / primary_correct, 3)
                if primary_correct
                else None
            ),
            "cost_per_correct_usd": (
                round(total_cost / primary_correct, 6)
                if primary_correct and cost_status == "complete"
                else None
            ),
        },
        "final_sql_compliance": final_sql_counts,
        "final_answer_gate": {
            "retries": gate_retries,
            "cases_with_retries": gate_retry_cases,
        },
        **({
            "knowledge": knowledge,
            "unscored": unscored,
            "groups": {
                dimension: {
                    label: _finish_bucket(metrics["success"])
                    for label, metrics in labels.items() if "success" in metrics
                }
                for dimension, labels in groups.items()
            },
        } if benchmark == "livesqlbench" else {}),
        "latency_ms": {
            "p50": _percentile(latencies, 50),
            "p95": _percentile(latencies, 95),
        },
        "failure_taxonomy": failure_taxonomy,
        "budget_exceeded": bool(budget_exceeded),
    }


def _add_knowledge(knowledge: dict[str, dict[str, int]], info: Any) -> None:
    """Fold one case's knowledge retrieval record into per-mode counters."""

    if not isinstance(info, dict) or not info.get("mode"):
        return
    bucket = knowledge.setdefault(
        str(info["mode"]),
        {
            "cases": 0,
            "gate_open": 0,
            "product_gate_open": 0,
            "cases_with_calls": 0,
            "cases_with_hits": 0,
            "blocked_calls": 0,
            "empty_calls": 0,
            "cases_with_needed_ids": 0,
            "needed_fully_retrieved": 0,
        },
    )
    bucket["cases"] += 1
    bucket["gate_open"] += int(bool(info.get("gate_open")))
    bucket["product_gate_open"] += int(bool(info.get("product_gate_open")))
    bucket["cases_with_calls"] += int(int(info.get("calls") or 0) > 0)
    bucket["cases_with_hits"] += int(bool(info.get("retrieved_ids")))
    bucket["blocked_calls"] += int(info.get("blocked_calls") or 0)
    bucket["empty_calls"] += int(info.get("empty_calls") or 0)
    coverage = info.get("coverage")
    if coverage is not None:
        bucket["cases_with_needed_ids"] += 1
        bucket["needed_fully_retrieved"] += int(float(coverage) >= 1.0)


def _add_metric(buckets: dict[str, dict[str, Any]], score) -> None:
    bucket = buckets.setdefault(score.metric, {"values": [], "correct": 0})
    bucket["values"].append(float(score.value))
    if score.correct:
        bucket["correct"] += 1


def _finish_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    values = bucket["values"]
    return {
        "mean": round(sum(values) / len(values), 6) if values else 0.0,
        "count": len(values),
        "correct": int(bucket["correct"]),
    }


def _percentile(values: list[int], percent: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = int(round((percent / 100.0) * (len(ordered) - 1)))
    return ordered[index]


def render_markdown(summary: dict[str, Any]) -> str:
    lines = [
        f"# Evaluation Run: {summary['run_id']}",
        "",
        f"- Benchmark: `{summary['benchmark']}`",
        f"- Runs: {summary['runs']}",
        f"- Budget exceeded: {summary['budget_exceeded']}",
        "",
    ]

    metrics = summary.get("metrics") or {}
    if metrics:
        lines += [
            "## Metrics",
            "",
            "| Metric | Mean | Count | Correct |",
            "| --- | ---: | ---: | ---: |",
        ]
        for name, bucket in metrics.items():
            lines.append(
                f"| {name} | {bucket['mean']:.4f} | {bucket['count']} | "
                f"{bucket['correct']} |"
            )
        lines.append("")

    by_subset = summary.get("by_subset") or {}
    if by_subset:
        lines += ["## By subset", ""]
        for subset, buckets in by_subset.items():
            parts = ", ".join(
                f"{name}={bucket['mean']:.4f} (n={bucket['count']})"
                for name, bucket in buckets.items()
            )
            lines.append(f"- `{subset}`: {parts}")
        lines.append("")

    unscored = summary.get("unscored") or {}
    if unscored:
        lines += ["## Unscored (not counted in the score)", ""]
        lines += [f"- `{reason}`: {count}" for reason, count in sorted(unscored.items())]
        lines.append("")

    for dimension, labels in (summary.get("groups") or {}).items():
        if labels:
            lines += [f"## By {dimension}", ""]
            lines += [
                f"- `{name}`: {bucket['correct']}/{bucket['count']} ({bucket['mean']:.1%})"
                for name, bucket in sorted(labels.items())
            ]
            lines.append("")

    usage = summary.get("usage") or {}
    latency = summary.get("latency_ms") or {}
    efficiency = summary.get("efficiency") or {}
    cost_usd = usage.get("cost_usd")
    cost_text = (
        "unavailable"
        if cost_usd is None
        else f"{float(cost_usd):.6f} ({usage.get('cost_status', 'unknown')})"
    )
    lines += [
        "## Usage",
        "",
        f"- Total tokens: {usage.get('total_tokens', 0)}",
        f"- Estimated cost (USD): {cost_text}",
        f"- Tokens per correct ({efficiency.get('metric')}): "
        f"{efficiency.get('tokens_per_correct')}",
        f"- Cost per correct (USD): {efficiency.get('cost_per_correct_usd')}",
        f"- Latency p50 / p95 (ms): {latency.get('p50', 0)} / "
        f"{latency.get('p95', 0)}",
        "",
    ]

    compliance = summary.get("final_sql_compliance") or {}
    if compliance:
        lines += ["## FINAL_SQL execution compliance", ""]
        for name, count in sorted(compliance.items()):
            lines.append(f"- `{name}`: {count}")
        gate = summary.get("final_answer_gate") or {}
        lines.append(
            f"- Quality-gate retries: {gate.get('retries', 0)} across "
            f"{gate.get('cases_with_retries', 0)} cases"
        )
        lines.append("")

    knowledge = summary.get("knowledge") or {}
    if knowledge:
        lines += ["## Knowledge retrieval", ""]
        for mode, counts in knowledge.items():
            lines.append(
                f"- `{mode}`: effective gate open {counts['gate_open']}/{counts['cases']} "
                f"(product rule: {counts['product_gate_open']}); "
                f"lookup made {counts['cases_with_calls']}, entry retrieved "
                f"{counts['cases_with_hits']}; lookups refused "
                f"{counts['blocked_calls']}, returned nothing "
                f"{counts['empty_calls']}; needed ids known for "
                f"{counts['cases_with_needed_ids']}, all retrieved for "
                f"{counts['needed_fully_retrieved']}"
            )
        lines.append("")

    taxonomy = summary.get("failure_taxonomy") or {}
    lines += ["## Failure taxonomy", ""]
    if taxonomy:
        for name, count in taxonomy.items():
            lines.append(f"- `{name}`: {count}")
    else:
        lines.append("- (none)")
    lines.append("")
    return "\n".join(lines)
