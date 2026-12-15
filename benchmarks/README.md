# Data Analysis Agent · SQL evaluation

[中文摘要](#zh) · [BIRD report, predictions and verification](bird-mini-dev-2026-sqlite/README.md) · [Evaluation harness](../evaluation/)

These are **self-reported development benchmarks** for database questions. They measure the project's `BusinessAgent` using `deepseek-v4.1-flash-mb` via ModelBest, not chart quality, general analysis accuracy or a hidden test. No result here is an official rank.

| Benchmark | Evaluation date | Correct / tasks | Metric |
| --- | --- | ---: | --- |
| [BIRD Mini-Dev 2026 · SQLite](bird-mini-dev-2026-sqlite/README.md) | 2026-12-14 | **395 / 500** | 79.0% EX, unfinished turns scored zero |
| [LiveSQLBench Base-Lite · SQLite](#livesqlbench) | 2026-12-09 | **68 / 178** | 38.2% success, SQL-only Query subset |

## BIRD Mini-Dev 2026

The agent can inspect the database schema, read table details, execute read-only SQL and review results. For the SQLite split we used the public question and evidence, temperature 0, at most 30 agent iterations and a 300-second turn budget. The agent produced 472 completed submissions. Of those, 395 matched the reference and 77 did not. All other tasks (19 errors and 9 timeouts) count as failures.

The internal diagnostic was 403/500 (80.6%). It credited eight SQL matches from failed turns, including four that fell back to an exploratory query. For the public score we excluded **all** unsuccessful turns from credit, without removing them from the denominator. The [submission report](bird-mini-dev-2026-sqlite/README.md) explains the selection policy, discloses prior development use and includes the full prediction file with nulls for the 28 undelivered answers.

We recorded at least 66.29 million tokens, 5,304 model calls and 3,320 SQL executions. Eleven interrupted cases have incomplete usage records. Median recorded latency was 22.69 s; p95 was 88.56 s. A later experiment let selected timeouts use more time and additional instructions. It is excluded from both first-run scores.

**Legacy results.** On the [archived 2025 release](https://huggingface.co/datasets/birdsql/bird_mini_dev/tree/main/archive), an earlier baseline scored 328/500 (65.6%; 328/498 when excluding two reference execution errors). A separate 100-question check scored 67/100 for that baseline. A subsequent legacy run scored 326/500 (65.2%). We used the legacy questions for development; the 2026 release changed the annotations and some questions. Do not interpret the difference between releases as an optimization gain.

<a id="livesqlbench"></a>

## LiveSQLBench Base-Lite

The [official SQLite suite](https://huggingface.co/datasets/birdsql/livesqlbench-base-lite-sqlite) has 180 query and 90 management tasks. We evaluated the **178 query tasks** that do not require custom Python tests. We excluded two queries that require those tests and all 90 management tasks. There is no full-suite result. The `provided` setting gives the agent the public schema, column meanings and business definitions; it does not evaluate the product's own knowledge retrieval.

| Difficulty | Correct / tasks | Success |
| --- | ---: | ---: |
| Simple | 20 / 42 | 47.62% |
| Moderate | 32 / 89 | 35.96% |
| Challenging | 16 / 47 | 34.04% |

The agent executed a final statement on 166 tasks. The [local Soft EX implementation](../evaluation/adapters/livesqlbench_scoring.py) rejected 98 of those results. The 12 missing final statements, including 10 service errors, remained in the denominator. The development split scored 28/59 and the held-out split 40/119. No private reference SQL, test bodies, inputs or traces are distributed here.

On a later **24-question development sample**, an optional presentation and output-review configuration scored 13/24 versus 11/24 for the default configuration. Both changes involved ordering, with no regressions in this sample (two-sided paired exact test, p = 0.50). These are exploratory results from a sample stratified by past outcomes. They do not replace the 178-question score.

<a id="zh"></a>

## 中文摘要

本报告评测的是项目的数据库问答链路。两个基准的任务类型和评分方式不同，不合并计算总体正确率。

- **BIRD Mini-Dev 2026 SQLite：395/500（79.0%）**。每题一次，472 题正常交付，77 题提交结果不匹配，28 题运行未正常结束。内部原始 EX 为 403/500（80.6%），其中 8 题运行报错但 SQL 获分，公开结果将其全部计错。首轮后针对超时题的额外尝试不计入成绩。
- [官方数据卡](https://huggingface.co/datasets/birdsql/bird_mini_dev/blob/5b256b5a9c17478f06ed6912612e9a14d17065c8/README.md)中 DeepSeek-V4.1-Flash 固定提示的 SQLite 成绩为 61.0%。项目使用多轮工具和实时数据库，推理预算不同，18.0 个百分点的分差不能归因于单一改动。项目曾用其中 100 道题做开发，不是盲测，也没有三方言综合排名。
- **LiveSQLBench Base-Lite SQLite：68/178（38.2%）**。只测不依赖自定义 Python 测试的纯 SQL 查询，直接提供公开知识；不含管理题。后续 24 题开发配对净多答对 2 题，均涉及顺序差异，未替换 178 题成绩。
- [BIRD 完整报告与核分步骤](bird-mini-dev-2026-sqlite/README.md)提供 500 项预测、11 个库的文件摘要和离线验证脚本。未交付的预测为 `null`。不含原始对话、数据库、参考答案或凭据。
