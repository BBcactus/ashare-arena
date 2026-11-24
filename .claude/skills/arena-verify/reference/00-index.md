# arena-verify · 参考索引

> 门禁的**唯一事实来源**是 `CONTRIBUTING.md` 的「门禁」节和 `.github/workflows/ci.yml`。
> 本目录只做「怎么选、怎么读失败」的映射，命令逐字对齐 CI，不另立一套。

| 我现在要做 | 先读 | 再读 |
|---|---|---|
| 交付前跑门禁 | `.github/workflows/ci.yml` | [gates](gates.md) |
| CI 红了复现 | `CONTRIBUTING.md`「门禁」 | [gates](gates.md) → [troubleshooting](troubleshooting.md) |
| 线上 500 | `docs/observability.md`（trace / 日志） | [troubleshooting](troubleshooting.md) |
| 不知道改这块要跑什么 | [gates](gates.md) 的矩阵 | — |
| 测试失败是不是我的锅 | `docs/testing.md` | [troubleshooting](troubleshooting.md) |

## 一句话判据

- **全部门禁在 `backend/` 目录跑**（`alembic.ini` / `pytest.ini` / `pyproject.toml` 都在那）。
- **Python 用主 checkout 的 `backend/.venv`**（worktree 里没有），脚本自动回退。
- **先 ruff 后 pytest**：lint 失败最快暴露。
- **迁移必须单头**，改迁移还要跑 `alembic_roundtrip_smoke`。
- **文档改动也要过 `check_docs.py`**（0 error 0 warning 才合并）。
- **测试红了先查共享真库残留**，别急着改断言。
