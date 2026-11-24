---
name: arena-git
description: 在 ashare-arena 仓库做版本操作时使用：开分支、写 commit、开 PR、合并前检查、处理 worktree。触发词：提交、commit、PR、分支、merge、rebase、worktree、发布、合并。
---

# Git 与交付

## 什么时候用

- 开始一片新工作（开分支）
- 写完要提交 / 开 PR
- 合并前检查、rebase、处理冲突
- 用 worktree 并行开发

## 必读顺序（按需，不是全读）

1. `CONTRIBUTING.md` 的「分支与 commit 规范」「合并纪律」「PR 流程」三节
2. `.github/pull_request_template.md`（五段式）
3. `docs/changelog.md` 的 append-only 纪律（只往顶部加）
4. 细节见 `reference/00-index.md`

## 工作流

1. **开分支**：从 `develop` 切 `feature/<slug>` / `fix/<slug>`；本仓库并行开发常用
   `<GitHub 用户名>/<slug>`（如 `BBcactus/item-196`）。**不直接改 `develop` / `main`**。
2. **小步提交**：`type(scope): 中文描述`，`type ∈ feat/fix/chore/docs/refactor/test`，
   `scope` 用领域名（`trading` / `marketdata` / `agent` / …），跨域用 `docs` / `chore`。
3. **提交前**跑本片门禁（见下）。
4. **同步契约文档 + changelog**：改了事件 / MCP 工具 / 数据模型 / REST，同步对应 `docs/`；
   `docs/changelog.md` 只往顶部追加一段。
5. **开 PR 到 `develop`**，按模板填「改了什么 / 为什么 / 怎么验证 / 影响哪些域」。
6. **squash 合并**；`main` 只从 `develop` 合。
7. **合并后清理**：删 feature 分支；worktree 用完 `git worktree remove`。

## 门禁

```bash
# 提交前：路径卫生 + 密钥扫描 + changelog 单调
bash .claude/skills/arena-git/scripts/pre-commit.sh

# 分支名合法性
bash .claude/skills/arena-git/scripts/branch-name.sh

# 交付前全部门禁（见 arena-verify）
bash .claude/skills/arena-verify/scripts/verify.sh
```

- `git status` 干净、无 `.env` / 密钥 / `node_modules`
- PR 描述含**验证命令与原始输出**，别只写「跑过了」

## 常见错误

- **裸 `git stash` / `git stash pop`**：多 worktree **共享 stash 栈**，会拿到别的会话的改动。
  要暂存就 `git stash push -u -m "<唯一标签>"`，记下 SHA，用 `git stash apply <sha>` 恢复。
- **worktree 里 `cd` 到主仓库操作**：只在自己 worktree 目录里改。
- **worktree 缺 `backend/.venv` / `.env`**：用主 checkout 的（脚本自动回退，见 README §5）。
- 提交 `.env` / apikey / `node_modules` / `__pycache__`。
- changelog 写进 `roadmap.md` 或插到中间（它是 append-only）。
- 用 `--reload` 起后端 / 用 `Stop-Process -Id` 停（Windows 会留孤儿 worker 占 8700，用
  `taskkill /F /T /PID` 或 `start-dev.ps1`）。

## 自检

- [ ] 分支名说清做了什么（`branch-name.sh` 绿）
- [ ] commit 是原子的，一条一个功能
- [ ] 没有密钥 / `.env` / `node_modules`（`pre-commit.sh` 绿）
- [ ] changelog 只加了顶部一段，没吃旧段
- [ ] PR 描述五段齐全，贴了门禁原始输出
