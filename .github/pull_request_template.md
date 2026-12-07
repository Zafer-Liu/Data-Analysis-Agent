## 变更说明 / Summary

<!-- 请简述本次 PR 解决的问题或新增的功能 / Briefly describe what this PR changes and why. -->

## Commit & PR 标题规范（Semantic Release 自动发版）

> 本仓库已启用 **Semantic Release**：代码合并或推送到 `main` 后，将根据 Commit 信息（Squash Merge 时为 **PR 标题**）自动计算版本号、更新 `CHANGELOG.md`、同步前后端与 README 版本号并构建发布桌面安装包。**请勿在 PR 中手动修改版本号或 `CHANGELOG.md`。**

| 前缀 / 标识 | 触发效果 |
|---|---|
| `fix:` / `perf:` / `revert:` | 自动发 **Patch** 版（`x.y.Z`） |
| `feat:` | 自动发 **Minor** 版（`x.Y.0`） |
| `feat!:` 或正文含 `BREAKING CHANGE:` | 自动发 **Major** 版（`X.0.0`） |
| `chore:` / `docs:` / `ci:` / `refactor:` / `style:` / `test:` / `build:` | **不触发发版** |

示例：`feat(dashboard): add cross-filter drilldown`、`fix(chart): prevent label clipping`、`docs(readme): update setup steps`。

## 自检清单 / Checklist

- [ ] PR 标题与 Commit 信息符合上述 Conventional Commits 规范（推送/合并到 `main` 即生效）
- [ ] 未手动修改版本号或 `CHANGELOG.md`（交由 Semantic Release 自动同步）
- [ ] 已在本地通过质量与边界检查（`python scripts/check_public_boundary.py`、`pnpm run format:check`、`pnpm run lint`、`python scripts/check_tool_contracts.py`）
- [ ] 未包含本地密钥、数据库、上传/输出文件或私有文档
