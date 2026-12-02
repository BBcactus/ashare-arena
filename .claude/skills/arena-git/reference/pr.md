# PR 与合并

> 模板：`.github/pull_request_template.md`。本页只写「怎么填才不是走过场」。

## 五段怎么填

| 段 | 写什么 | 反例 |
|---|---|---|
| 改了什么 | 一句话结论 + 关键文件 | 「优化代码」 |
| 为什么 | 现象 / 根因 / 取舍 | 「需求要求」而不说是什么需求 |
| 怎么验证 | **贴门禁原始输出**（命令 + 结果） | 「跑过了」「应该没问题」 |
| 影响哪些域 | `backend/app/` 九领域勾选 + 连锁影响 | 空着 |
| 截图 | 改前端才需要；375px + 1440px | 只贴桌面 |

## 合并前自检

- [ ] CI 全绿（backend：ruff / listener 版本 / alembic 单头 / roundtrip / pytest / check_docs / check_holidays；frontend：tsc / lint / build）
- [ ] 至少一个 approve
- [ ] 改了 `backend/app/agent/listener/**/*.py` 已 bump `listener/__init__.py` 的 `__version__`（纯注释/docstring 不需要）
- [ ] `docs/changelog.md` 只增不减（`python -m scripts.check_changelog_monotonic`）
- [ ] 改了契约文档（事件 / MCP / 数据模型 / REST）已同步

## 合并

- 用 **squash** 合并到 `develop`，保持一条一个功能。
- `main` 只从 `develop` 合，不在 `main` 上直接提交。
- 合并后删 feature 分支；worktree 用 `git worktree remove <path>`。

## 合并纪律（changelog 事故）

真实事故 `e0223bb`：feature 分支基于旧分支点，带旧版 changelog 合回 `develop` 时 git 判「无冲突」，
直接取 feature 侧版本，`develop` 上两整段被覆盖。

1. **先同步再合并**：合并前 `git merge origin/develop` 到 feature 分支。
2. **冲突两侧都留**：按时间升序重排，不许「取一个版本」。
3. **合并后核对**：`python -m scripts.check_changelog_monotonic origin/develop HEAD`。
