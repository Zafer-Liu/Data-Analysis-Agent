# -*- coding: utf-8 -*-
"""Command-line entry point for the evaluation harness."""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from pathlib import Path

from agent.candidate_contract import CANDIDATE_REVIEW_CHECKS, FIXED_QUERY_CONTRACT_MODES
from agent.projection_roles import PROJECTION_ROLES_MODE

from .config import EMBED_MODES, LIVESQLBENCH_KNOWLEDGE_MODES, TASK_CATEGORIES, EvalConfig, ModelSpec
from .trace import write_text_lf


def _live_args(parser, *, require_gt=False, allow_tests=False):
    parser.add_argument("--gt-file", required=require_gt, help="private ground-truth JSONL")
    parser.add_argument("--category", default="all", choices=TASK_CATEGORIES)
    if allow_tests:
        parser.add_argument(
            "--allow-test-code", action="store_true",
            help="execute trusted GT Python tests; use a separate environment with no secrets or network",
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evaluation.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run = subparsers.add_parser("run", help="run a benchmark against the agent")
    run.add_argument("--benchmark", default="bird", choices=("bird", "livesqlbench"))
    run.add_argument("--data-root", required=True)
    run.add_argument("--db-root", default=None)
    run.add_argument("--split", default=None)
    run.add_argument("--limit", type=int, default=None)
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--retry-transient-errors", type=int, default=1, metavar="N", help="extra attempts for transient errors (default: 1; use 0 for paired runs)")
    run.add_argument("--provider", default=None)
    run.add_argument("--model", default=None)
    run.add_argument("--base-url", default=None)
    run.add_argument("--api-key-env", default="")
    run.add_argument("--proxy", default=None)
    run.add_argument("--context-window", type=int, default=None)
    run.add_argument("--max-output-tokens", type=int, default=None)
    run.add_argument("--input-price-per-million", type=float, default=None)
    run.add_argument("--output-price-per-million", type=float, default=None)
    run.add_argument("--output", required=True)
    run.add_argument("--temperature", type=float, default=0.0)
    run.add_argument("--timeout", type=int, default=300)
    run.add_argument("--max-iterations", type=int, default=30)
    run.add_argument("--sql-mode", default="native", choices=("native", "product"))
    run.add_argument("--max-total-tokens", type=int, default=None)
    run.add_argument("--max-cost-usd", type=float, default=None)
    run.add_argument("--knowledge-mode", default="provided", choices=LIVESQLBENCH_KNOWLEDGE_MODES)
    _live_args(run, allow_tests=True)
    run.add_argument("--sql-only", action="store_true", help="select LiveSQLBench cases without custom Python tests")
    run.add_argument("--diff-diagnosis", action="store_true", help="classify how predicted and gold result sets differ (does not change scores)")
    run.add_argument("--case-ids", default=None, help="comma-separated case ID whitelist (LiveSQLBench only)")
    run.add_argument(
        "--sql-review-mode", default="",
        choices=("", "entity_grain", "aggregation_scope", "time_role", "output_contract", "metric_binding",
                 *sorted(FIXED_QUERY_CONTRACT_MODES), PROJECTION_ROLES_MODE),
        help="opt-in product SQL review: projection_roles for BIRD, other modes for LiveSQLBench",
    )
    run.add_argument("--review-aggregate-grain", action="store_true",
                     help="opt in to entity-grain planning and query feedback (BIRD; may combine with projection_roles)")
    run.add_argument("--review-final-grain", action="store_true",
                     help="recheck a previously flagged submitted query once (requires --review-aggregate-grain)")
    run.add_argument("--review-population-scope", action="store_true",
                     help="check declared population, zero groups and aggregate units at submission (BIRD, opt-in)")
    run.add_argument("--review-numeric-output", action="store_true",
                     help="check explicit decimal precision and numeric result types on submission (BIRD, opt-in)")
    run.add_argument("--review-latest-record", action="store_true",
                     help="check per-entity as-of and latest-record filter ordering (BIRD, opt-in)")
    run.add_argument("--review-joint", action="store_true",
                     help="combine supported projection and grain conflicts in one existing repair (BIRD native SQLite)")
    run.add_argument("--reuse-sql-layout", action="store_true",
                     help="bind whitespace-only FINAL_SQL changes to an earlier verified read (BIRD native SQLite)")
    run.add_argument("--guide-query-finish", action="store_true",
                     help="remind the agent about earlier reads and remaining turns (BIRD native SQLite)")
    run.add_argument("--candidate-review-check", default="", choices=("", *sorted(CANDIDATE_REVIEW_CHECKS)), help="optional review check for a LiveSQLBench dev fixed-contract experiment")
    run.add_argument("--embed-mode", default="hash", choices=EMBED_MODES)

    gold = subparsers.add_parser("gold-check", help="score LiveSQLBench solutions as predictions (no model)")
    retrieval = subparsers.add_parser("retrieval-check", help="prepare LiveSQLBench and measure KB retrieval (no LLM)")
    for command in (gold, retrieval):
        command.add_argument("--data-root", required=True)
        command.add_argument("--split", default="all", choices=("all", "dev", "heldout"))
        command.add_argument("--limit", type=int)
        command.add_argument("--output", required=True)
    _live_args(gold, require_gt=True, allow_tests=True)
    _live_args(retrieval)
    retrieval.add_argument("--embed-mode", default="hash", choices=EMBED_MODES)
    return parser


def _fresh_output(path: str) -> None:
    target = Path(path)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("LiveSQLBench requires a new or empty output directory")


def _load_local_env() -> None:
    """Load simple local KEY=VALUE settings without executing the file."""

    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if (
            not separator or not key
            or not (key[0].isalpha() or key[0] == "_")
            or not all(char.isalnum() or char == "_" for char in key)
            or key in os.environ
        ):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value


def _model_spec(args) -> ModelSpec | None:
    if not args.provider:
        return None
    name = args.model
    if not name:
        from LLM.llm_config_manager import get_config_manager

        name = getattr(get_config_manager().get_config(args.provider), "model", None)
    if not name:
        raise ValueError(f"no model name for provider {args.provider!r}; pass --model")
    return ModelSpec(
        provider=args.provider, model=name, base_url=args.base_url,
        api_key_env=args.api_key_env, proxy=args.proxy,
        context_window=args.context_window, max_output_tokens=args.max_output_tokens,
        input_price_per_million=args.input_price_per_million,
        output_price_per_million=args.output_price_per_million,
    )


def _live_adapter(args, **kwargs):
    from .adapters.livesqlbench import LiveSQLBenchAdapter

    return LiveSQLBenchAdapter(
        args.data_root, work_dir=args.output, gt_file=args.gt_file, category=args.category, **kwargs,
    )


def _run(args) -> int:
    from .adapters.bird import BirdAdapter
    from .runner import EvalRunner

    _load_local_env()
    live = args.benchmark == "livesqlbench"
    split = args.split or ("dev" if live else None)
    if args.reuse_sql_layout and (live or args.sql_mode != "native"):
        raise ValueError("--reuse-sql-layout requires BIRD with --sql-mode native")
    if args.guide_query_finish and (live or args.sql_mode != "native"):
        raise ValueError("--guide-query-finish requires BIRD with --sql-mode native")
    if args.review_final_grain and not args.review_aggregate_grain:
        raise ValueError("--review-final-grain requires --review-aggregate-grain")
    if args.review_population_scope and live:
        raise ValueError("--review-population-scope requires BIRD")
    if args.review_numeric_output and live:
        raise ValueError("--review-numeric-output requires BIRD")
    if args.review_latest_record and live:
        raise ValueError("--review-latest-record requires BIRD")
    if args.candidate_review_check and (
        not live or split != "dev" or args.sql_review_mode not in FIXED_QUERY_CONTRACT_MODES
    ):
        raise ValueError(
            "--candidate-review-check requires LiveSQLBench dev with a fixed SQL contract mode"
        )
    if live:
        if args.review_aggregate_grain:
            raise ValueError("--review-aggregate-grain requires BIRD")
        if args.sql_review_mode == PROJECTION_ROLES_MODE:
            raise ValueError("--sql-review-mode projection_roles requires BIRD")
        if args.db_root is not None:
            raise ValueError("LiveSQLBench templates are read from --data-root, not --db-root")
        adapter = _live_adapter(
            args, knowledge_mode=args.knowledge_mode, embed_mode=args.embed_mode,
            allow_test_code=args.allow_test_code, sql_only=args.sql_only,
            diff_diagnosis=args.diff_diagnosis,
        )
        adapter.validate_model_run(split=split, limit=args.limit)
        if args.case_ids:
            adapter._case_whitelist = {s.strip() for s in args.case_ids.split(",") if s.strip()}
    else:
        if args.sql_only or args.case_ids:
            raise ValueError("--sql-only and --case-ids apply only to LiveSQLBench")
        if args.sql_review_mode not in ("", PROJECTION_ROLES_MODE):
            raise ValueError("BIRD only supports --sql-review-mode projection_roles")
        adapter = BirdAdapter(args.data_root, args.db_root, diff_diagnosis=args.diff_diagnosis)
    metadata = {}
    if args.sql_review_mode:
        metadata["sql_review_mode"] = args.sql_review_mode
    if args.review_aggregate_grain:
        metadata["review_aggregate_grain"] = True
    if args.review_final_grain:
        metadata["review_final_grain"] = True
    if args.review_latest_record:
        metadata["review_latest_record"] = True
    if args.review_numeric_output:
        metadata["review_numeric_output"] = True
    if args.review_population_scope:
        metadata["review_population_scope"] = True
    if args.review_joint:
        metadata["review_joint"] = True
    if args.reuse_sql_layout:
        metadata["reuse_sql_layout"] = True
    if args.guide_query_finish:
        metadata["guide_query_finish"] = True
    if args.candidate_review_check:
        metadata["candidate_review_check"] = args.candidate_review_check
    config = EvalConfig(
        benchmark=args.benchmark, output_dir=args.output, split=split, limit=args.limit,
        repeats=args.repeats, temperature=args.temperature, timeout_seconds=args.timeout,
        max_iterations=args.max_iterations, sql_mode=args.sql_mode, model=_model_spec(args),
        retry_transient_errors=args.retry_transient_errors,
        max_total_tokens=args.max_total_tokens, max_cost_usd=args.max_cost_usd,
        knowledge_mode=args.knowledge_mode if live else "off",
        category=args.category if live else "all", allow_test_code=args.allow_test_code if live else False,
        gt_file=args.gt_file if live else None, embed_mode=args.embed_mode if live else None,
        diff_diagnosis=args.diff_diagnosis,
        metadata=metadata,
    )
    from .agent.adapter import DataAnalysisAgent

    count = 0

    def progress(case, result, score) -> None:
        nonlocal count
        count += 1
        value = score.metric if score.correct is None else f"{score.metric}={score.value:g}"
        print(f"[eval {count}] {case.case_id} status={result.status} {value}", flush=True)

    try:
        summary = EvalRunner(adapter, DataAnalysisAgent(config), config, progress=progress).run()
    finally:
        if live:
            adapter.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _report(output, filename, payload):
    write_text_lf(Path(output) / filename, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _gold_check(args) -> int:
    adapter = _live_adapter(args, allow_test_code=args.allow_test_code)
    try:
        rows = []
        for case in adapter.load_cases(split=args.split, limit=args.limit):
            score = adapter.score_gold(case)
            rows.append({
                "case_id": case.case_id, "db_id": case.metadata["db_id"], "subset": case.subset,
                "passed": score.correct, "reason": score.detail["reason"],
                "error_message": score.detail.get("error_message"),
            })
        passed = sum(row["passed"] is True for row in rows)
        unscored = sum(row["passed"] is None for row in rows)
        totals = {"tasks": len(rows), "passed": passed, "unscored": unscored}
        totals["by_reason"] = dict(Counter(row["reason"] for row in rows))
        _report(args.output, "gold-check.json", {
            **totals, "split": args.split, "manifest": adapter.manifest(),
            "failures_or_unscored": [row for row in rows if row["passed"] is not True],
        })
        print(json.dumps(totals, ensure_ascii=False, indent=2))
        return 0 if rows and passed == len(rows) else 1
    finally:
        adapter.close()


def _retrieval_check(args) -> int:
    adapter = _live_adapter(args, knowledge_mode="kb-open", embed_mode=args.embed_mode)
    try:
        prepared = adapter.prepare()
        report = adapter.retrieval_report(split=args.split, limit=args.limit)
        report.update({"embed_mode": args.embed_mode, "prepare": prepared})
        _report(args.output, "retrieval-check.json", report)
        rows = report["tasks"]
        print(json.dumps({
            "databases_prepared": len(prepared), "tasks": len(rows),
            "preflight_with_hits": sum(bool(row["preflight_ids"]) for row in rows),
            "full_question_with_hits": sum(bool(row["full_ids"]) for row in rows),
        }, indent=2))
        return 0 if rows else 1
    finally:
        adapter.close()


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # Product embeddings read mode once on import; never write product config.
    live = args.command != "run" or args.benchmark == "livesqlbench"
    previous_mode = os.environ.get("BAA_EMBED_MODE")
    embed_mode = getattr(args, "embed_mode", None) if live else None
    try:
        if live:
            _fresh_output(args.output)
        if embed_mode:
            os.environ["BAA_EMBED_MODE"] = embed_mode
        if args.command == "run":
            return _run(args)
        if args.command == "gold-check":
            return _gold_check(args)
        return _retrieval_check(args)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    finally:
        if embed_mode:
            if previous_mode is None:
                os.environ.pop("BAA_EMBED_MODE", None)
            else:
                os.environ["BAA_EMBED_MODE"] = previous_mode


if __name__ == "__main__":
    raise SystemExit(main())
