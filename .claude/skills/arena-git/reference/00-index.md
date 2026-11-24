# arena-git · 参考索引

> 本目录只放「怎么判断、怎么检查」；规则正文在 `docs/` 与 `CONTRIBUTING.md`，**不复制**。
> 冲突时以 `CONTRIBUTING.md` 为准。

| 我现在要做 | 先读 | 再读 |
|---|---|---|
| 开分支 / 定名字 | `CONTRIBUTING.md`「分支与 commit 规范」 | [branching](branching.md) |
| 写 commit message | `CONTRIBUTING.md`「分支与 commit 规范」 | [commit](commit.md) |
| 开 PR / 填模板 | `.github/pull_request_template.md` | [pr](pr.md) |
| 合并前检查 | `CONTRIBUTING.md`「合并纪律」「PR 流程」 | [pr](pr.md) → `arena-verify` |
| 多 worktree 并行 | `docs/deploy-local.md` | [worktree](worktree.md) |
| 改 changelog | `CONTRIBUTING.md`「合并纪律」 | `docs/changelog.md`（append-only） |

## 一句话判据

- **分支**：从 `develop` 切，名字能让人一眼看出做了什么。
- **commit**：原子、中文、`type(scope): 描述`。
- **PR**：五段式（改了什么 / 为什么 / 怎么验证 / 影响哪些域），验证贴原始输出。
- **合并**：squash 进 `develop`；`main` 只从 `develop` 合。
- **worktree**：只在自己目录里改；venv/`.env` 用主 checkout 的；**绝不裸 `git stash`**。
