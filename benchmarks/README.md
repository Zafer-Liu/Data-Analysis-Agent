# Data Analysis Agent · SQL evaluation

[中文摘要](#zh) · [BIRD report, predictions and verification](bird-mini-dev-2026-sqlite/README.md) · [Evaluation harness](../evaluation/)

## BIRD Mini-Dev 2026

On 14 December 2026, the project's `BusinessAgent` achieved **79.0% execution accuracy (395/500)** on the public SQLite questions using `deepseek-v4.1-flash` via ModelBest. This self-reported result covers SQL question answering on this dataset only. It is not an official ranking.

![BIRD Mini-Dev 2026 SQLite: 79.0% with the agent vs. 61.0% with fixed prompts, a gap of 18 percentage points.](./assets/bird-sqlite-ex.svg)

| DeepSeek-V4.1-Flash setup | Correct / questions | Execution accuracy |
| --- | ---: | ---: |
| [Data Analysis Agent](bird-mini-dev-2026-sqlite/README.md#results) · schema inspection, SQL execution and review | **395 / 500** | **79.0%** |
| [BIRD dataset card](https://huggingface.co/datasets/birdsql/bird_mini_dev/blob/5b256b5a9c17478f06ed6912612e9a14d17065c8/README.md) · fixed prompts | 305 / 500 | 61.0% |

The two results differ by **18 percentage points**. The agent had access to SQL tools and a different inference budget, so the comparison cannot isolate the effect of those tools. We calculated the baseline count from the published 61.0% over 500 questions rather than rerunning the baseline.

The [breakdown by database and difficulty](bird-mini-dev-2026-sqlite/README.md#results) shows that the agent reached at least 70% on **10 of 11 databases** and at least 80% on **5 of 11**. It answered **365 of 460** questions labeled *Challenging* correctly (79.35%).

### Method and limitations

The agent can inspect the database schema, read table details, execute read-only SQL and review results. For the SQLite split we used the public question and evidence, temperature 0, at most 30 agent iterations and a 300-second turn budget. The agent produced 472 completed submissions. Of those, 395 matched the reference and 77 did not. All other tasks (19 errors and 9 timeouts) count as failures.

The internal diagnostic was 403/500 (80.6%). It credited eight SQL matches from failed turns, including four that fell back to an exploratory query. For the public score we excluded **all** unsuccessful turns from credit, without removing them from the denominator. The [submission report](bird-mini-dev-2026-sqlite/README.md) explains the selection policy, discloses prior development use and includes the full prediction file with nulls for the 28 undelivered answers.

We recorded at least 66.29 million tokens, 5,304 model calls and 3,320 SQL executions. Eleven interrupted cases have incomplete usage records. Median recorded latency was 22.69 s; p95 was 88.56 s. A later experiment let selected timeouts use more time and additional instructions. It is excluded from both first-run scores.

We previously used 100 of these questions and the [archived 2025 dataset](https://huggingface.co/datasets/birdsql/bird_mini_dev/tree/main/archive) during development. This was not a blind test. The 2026 revision changed some questions and annotations, so scores from the two releases are not directly comparable.

<a id="zh"></a>

## 中文摘要

本报告仅评测智析 Agent 在 BIRD Mini-Dev 2026 SQLite 上的数据库问答表现，不代表通用数据分析准确率或官方排名。

![智析 Agent 执行准确率为 79.0%，比 BIRD 官方数据卡的固定提示基线 61.0% 高 18 个百分点。](./assets/bird-sqlite-ex-zh.svg)

[按数据库和难度统计](bird-mini-dev-2026-sqlite/README.md#results)，11 个数据库中有 **10 个**的执行准确率达到 70%，其中 **5 个**达到 80%。在标注为 Challenging 的 460 道题中，智析 Agent 答对了 **365 道（79.35%）**。

- **BIRD Mini-Dev 2026 SQLite：395/500（79.0%）**。每题一次，472 题正常交付，77 题提交结果不匹配，28 题运行未正常结束。内部原始 EX 为 403/500（80.6%），其中 8 题运行报错但 SQL 获分，公开结果将其全部计错。首轮后针对超时题的额外尝试不计入成绩。
- [官方数据卡](https://huggingface.co/datasets/birdsql/bird_mini_dev/blob/5b256b5a9c17478f06ed6912612e9a14d17065c8/README.md)公布的 DeepSeek-V4.1-Flash 固定提示成绩为 61.0%。图中的 305 题由该比例和 500 题总数换算，并非项目重跑的结果。两种方案使用的工具和推理预算不同，不能将 18 个百分点的分差全部归因于 Agent。项目曾用其中 100 道题做开发，不是盲测，也没有三方言综合排名。
- [BIRD 完整报告与核分步骤](bird-mini-dev-2026-sqlite/README.md)提供 500 项预测、11 个库的文件摘要和离线验证脚本。未交付的预测为 `null`。不含原始对话、数据库、参考答案或凭据。
