# BIRD Mini-Dev 2026 · SQLite

**Data Analysis Agent + DeepSeek-V4.1-Flash** · 14 December 2026 · Self-reported, SQLite only

The agent delivered **472 SQL statements** for 500 questions. **395 matched** the reference result: **79.00% execution accuracy (EX)**. We counted all 28 unfinished runs as incorrect. The [predictions](sqlite-predictions.jsonl) include the 77 delivered queries that did not match, as well as the 395 that did. The remaining 28 entries have `sql: null`.

[Scoring manifest](scoring-manifest.json) · [Offline verifier](verify.py) · [Agent and adapter source](https://github.com/Zafer-Liu/Data-Analysis-Agent/tree/843a41c6e57fce42dfffb801e0ef895106872468) · [Benchmark overview](../README.md)

## Results

| Difficulty in the 2026 release | Questions | SQL delivered | Matches | EX |
| --- | ---: | ---: | ---: | ---: |
| Simple | 8 | 7 | 7 | 87.50% |
| Moderate | 32 | 29 | 23 | 71.88% |
| Challenging | 460 | 436 | 365 | 79.35% |
| **Total** | **500** | **472** | **395** | **79.00%** |

| Database | Questions | SQL delivered | Matches |
| --- | ---: | ---: | ---: |
| `california_schools` | 49 | 40 | 33 |
| `card_games` | 69 | 59 | 51 |
| `codebase_community` | 31 | 31 | 24 |
| `debit_card_specializing` | 14 | 13 | 11 |
| `european_football_2` | 31 | 30 | 27 |
| `financial` | 46 | 45 | 41 |
| `formula_1` | 55 | 52 | 43 |
| `student_club` | 37 | 37 | 31 |
| `superhero` | 50 | 48 | 36 |
| `thrombosis_prediction` | 86 | 85 | 72 |
| `toxicology` | 32 | 32 | 26 |

### Why the published score differs from the internal log

Our [internal scoring helper](../../evaluation/scoring.py) prioritizes `FINAL_SQL` but falls back to the last successful query when the declaration is missing. It can also score a declaration from a turn that ended in an error. That diagnostic produced **403/500 (80.60%)**. Eight of those matches came from failed turns: four had a declaration and four used the fallback. They are **not** credited in the published predictions.

For publication we applied a stricter delivery policy to the original records **after the run**. We retained the declared SQL from every normally completed turn with a verified execution, independent of correctness. Each retained statement matched a successful query from that turn. This check accepts equal SQLite tokens and syntax trees when the text differs. Among the 395 correct submissions, 270 matched the executed text after trimming outer whitespace and a trailing semicolon; the other 125 matched by tokens and syntax tree. We did not rewrite any prediction or substitute queries from later attempts.

The 28 nulls include 9 timeouts, 11 iteration-limit exits, 2 controller interruptions and 6 other service or runtime failures. All count against the same 500-question denominator.

## Method and limits

- **Dataset:** [BIRD Mini-Dev, 2026 revision](https://huggingface.co/datasets/birdsql/bird_mini_dev/tree/5b256b5a9c17478f06ed6912612e9a14d17065c8/data), `data/mini_dev_sqlite.jsonl`, all IDs 0–499, 11 databases. The manifest pins the exact task file and database hashes. We used the updated `toxicology` database rather than the copy in the older ZIP.
- **Model:** `deepseek-v4.1-flash-mb` via ModelBest. Temperature 0, context limit 128,000 tokens, output limit 8,192 tokens per call, no extended thinking. One attempt per question, up to 30 agent iterations, a 300-second turn budget and 30 seconds per SQL statement. Provider request retries and up to two in-turn final SQL repairs were allowed. This is not a single model call per question.
- **Inputs:** the public question and its evidence field, a [SQL output protocol](../../evaluation/adapters/bird.py), and access to a read-only native SQLite database. Schema descriptions, foreign keys and low-cardinality value samples were available to the agent. No external knowledge retrieval or reference answers were provided to the model.
- **Agent:** the [evaluation adapter](../../evaluation/agent/adapter.py) runs the project's [BusinessAgent](../../agent/agent.py) with its schema, table-detail, query and result-reading tools. The agent can inspect results, revise SQL and execute it again within the same turn. The final-answer check verifies execution, not agreement with the reference. The benchmark-specific scoring code does not select the most favorable query from the trace.
- **Run history:** the run resumed across four segments after service and controller interruptions. Scheduling changed from four workers to at most three with shared throttling; a parent-enforced hard deadline was added after a stall. Completed records were retained. Interrupted in-flight IDs were charged as failures, not dispatched again. The product source, model, data and scoring rules stayed fixed. No timeout reruns or later higher-budget experiments enter these results.
- **Development exposure:** Mini-Dev is public. We previously used 100 of these question IDs in development with earlier database fixtures and worked with the legacy dataset. This is not a hidden test. We report SQLite only; there is no MySQL, PostgreSQL or overall score. This was not a Harbor run.

The [official dataset card](https://huggingface.co/datasets/birdsql/bird_mini_dev/blob/5b256b5a9c17478f06ed6912612e9a14d17065c8/README.md) lists 61.00% for DeepSeek-V4.1-Flash with fixed prompts. Our agent uses multiple calls and live database tools. The 18.00 percentage point difference is descriptive, not a controlled estimate of the agent's contribution.

## Reproduce the score without a model

1. Obtain the pinned `data/mini_dev_sqlite.jsonl` from the dataset link above and the 11 matching SQLite databases from the [official SQLite fixtures](https://hub.docker.com/r/3036197201/bird-mini-dev-sqlite/tags). The 2026 tags follow `harbor-minidev1024-r1-<db_id>-<first 12 hex digits of the database SHA-256>-1e876b3a`. Place each file under `<db-root>/<db_id>/<db_id>.sqlite`. Use clean, offline copies with no active writers. No reference answers or databases are bundled here.
2. From the repository root, use Python 3.11+ with a recent SQLite (recorded: Python 3.13.15, SQLite 3.53.1). Set `BIRD_QUESTIONS` to the annotation file and `BIRD_DB_ROOT` to the database root. The verifier uses only the standard library and needs no API key, model, or network.

```powershell
python -I -B benchmarks/bird-mini-dev-2026-sqlite/verify.py --questions "$env:BIRD_QUESTIONS" --db-root "$env:BIRD_DB_ROOT"
```

3. Expected: `n=500`, `submitted=472`, `matches=395`, `ex_percent=79.0`. The verifier checks SHA-256 digests, IDs and database assignment, then executes each non-null prediction and its reference on separate read-only connections. It compares sets of result tuples, with no numeric tolerance. Row order and duplicate rows do not affect EX; column order matters. The verifier exits nonzero on file mismatches, execution errors or a discrepancy with the recorded totals or breakdowns.

The comparison follows the [official `calculate_ex` rule](https://github.com/bird-bench/mini_dev/blob/1c49a375e76c471e218564da3f4617513d33e371/evaluation/evaluation_ex.py). This repository supplies its own verification script, not a claim that the upstream evaluator or leaderboard maintainers have certified the result. The published files reproduce scoring, not deterministic regeneration of a hosted model's outputs.

**Prediction SHA-256:** `20dfefa412d9703fc006a4530108cc01931aa6648094d791bd7e3589ad31a827`
