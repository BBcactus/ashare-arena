---
name: arena-verify
description: 在 ashare-arena 交付前跑门禁、CI 红了、线上 500、不确定该跑什么时使用。触发词：门禁、verify、CI、构建失败、测试失败、pytest、ruff、typecheck、build、smoke、健康检查。
---

# 交付门禁

## 什么时候用

- 说「改完了 / 已落地」之前
- CI 红了要复现
- 线上 500 要在本地打同一个接口
- 不确定改了这块该跑哪些命令

## 必读顺序

1. `CONTRIBUTING.md` 的「门禁」一节（**唯一事实来源**）
2. `.github/workflows/ci.yml`（后端 job / 前端 job 各自的真实命令）
3. `docs/testing.md`（什么时候该补哪类测试）
4. 矩阵与逐条命令见 `reference/00-index.md`、`reference/gates.md`

## 工作流

```bash
# 1. 按改动自动选门禁（默认 base=origin/develop）
bash .claude/skills/arena-verify/scripts/verify.sh

# 2. 指定 base 或全量
bash .claude/skills/arena-verify/scripts/verify.sh --base origin/main
bash .claude/skills/arena-verify/scripts/verify.sh --all

# 3. 服务级冒烟（探测已在跑的服务；--start 自己拉 8799）
python .claude/skills/arena-verify/scripts/smoke.py
python .claude/skills/arena-verify/scripts/smoke.py --start
```

- 全部门禁**在 `backend/` 目录跑**（`ruff check app tests` / `ruff check scripts`、`pytest tests -q`、`alembic ...` 都相对
  `backend/`）；`check_docs.py` / `check_holidays.py` 在仓库根的 `scripts/` 下，命令是
  `python ../scripts/check_docs.py`。
- Python 用**主 checkout 的** `backend/.venv`（worktree 里没有）。脚本自动回退，也可
  `ARENA_PYTHON=/path/to/python bash ...` 指定。
- 前端缺 `node_modules` 时脚本会先 `npm ci`（慢，但和 CI 一致）。

## 门禁矩阵（改什么跑什么）

| 改动 | 后端 | 迁移 | 前端 | 文档 |
|---|---|---|---|---|
| `backend/app/**` | ruff + pytest | – | – | – |
| `backend/alembic/**` | ruff + pytest | upgrade head + 单头 + roundtrip | – | – |
| `frontend/**` | – | – | tsc + lint + build | – |
| `docs/**` `*.md` | – | – | – | check_docs + check_holidays |
| 混合 | 全跑 | 全跑 | 全跑 | 全跑 |

## 常见错误

- **只跑 `pytest` 不跑 `ruff`**：CI 会红在 lint 上。
- **迁移不查单头**：两个 head 时 `alembic upgrade head` 直接报错；先 `alembic heads`。
- **用错 Python**：worktree 里没 venv，`python` 落到系统 3.13 会缺依赖。
- **拿 8700 起测试服务**：会杀掉正在用的开发服务，用 `smoke.py --start` 的 8799。
- **改了 `docs/` 不跑 `check_docs.py`**：frontmatter / 死链 error 会阻塞合并。
- **测试失败就去改断言**：先看是不是共享真库残留（别的 worktree 写了脏数据），见 `reference/troubleshooting.md`。

## 自检

- [ ] `verify.sh` 退出码 0，且贴了原始输出
- [ ] 改了迁移 → 单头 + `alembic upgrade head` 通过
- [ ] 改了文档 → `check_docs.py` 0 error 0 warning
- [ ] 交付前跑过 `smoke.py`（服务能起、关键只读接口 200）
