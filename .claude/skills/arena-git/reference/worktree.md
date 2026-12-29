# worktree 并行开发

> 事实来源：`docs/deploy-local.md`「worktree」。本页写判断与坑。

## 为什么不用裸 `git stash`

**所有 worktree 共享同一个 stash 栈（`.git/refs/stash`）。** 并行会话里 `git stash` 会带走别人的
未提交改动，`git stash pop` 会把别人的改动弹到你的分支上，且没有冲突提示。

要暂存就带唯一标签，用 SHA 恢复：

```bash
git stash push -u -m "item196-$(date +%H%M%S)"
git stash list                       # 记下 stash@{n} 的 SHA
git stash apply <sha>                # 别用 pop，apply 不会删栈
```

## worktree 里缺 venv / .env

worktree 是干净目录，`backend/.venv` 与 `backend/.env` 都不存在（被 gitignore）。**不要重装依赖**，
直接用主 checkout 的：

```bash
# 自查主 checkout 在哪
git worktree list

# 跑 Python（arena 脚本会自动回退到主 checkout）
/d/projects/ashare-arena/backend/.venv/Scripts/python.exe -m pytest ...
```

依赖以 `backend/uv.lock` 为准：**不要**在 worktree 里跑 `uv sync --frozen` 另建一份 `.venv`；
主 checkout 的 venv 落后于 lock 时，在主 checkout 的 `backend/` 下执行 `uv sync --frozen` 对齐。
`verify.sh` 会 dry-run 对比当前 venv 与 lock，不一致直接 exit 2（worktree 共用主 checkout 的 venv 时
仅 `ashare-arena` editable 路径差异不算漂移）。

需要 `.env` 时从主 checkout 拷一份（gitignored，别提交）：

```bash
cp /d/projects/ashare-arena/backend/.env backend/.env
```

## 端口

- 后端固定 **8700**（`run.py` 硬编码），所有 worktree 共用一个服务。
- 沙箱/冒烟验证要独立端口，用 `python -m uvicorn app.main:app --port 8799 --no-server-header --no-proxy-headers`
  （后两个与 `run.py` 默认一致：不吐 `server` 头、不让 loopback 的 `X-Forwarded-*` 改写 scheme/client），别抢 8700。
- 停服务（Windows）：`taskkill /F /T /PID <pid>`。`run.py` 的 reloader 是双进程，
  `Stop-Process -Id` 只杀父会留孤儿 worker 占端口。

## 清理顺序

1. 提交并 push 分支。
2. 合并 PR 后删远程分支。
3. `git worktree remove <path>`（有未提交改动先确认）。
4. `git worktree prune` 清元数据。

## 判据

- 只在自己 worktree 目录里改文件，不 `cd` 到主仓库操作。
- 一个 worktree 一个任务；任务结束就删。
