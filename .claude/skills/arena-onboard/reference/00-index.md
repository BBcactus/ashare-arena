# arena-onboard · 参考索引

> 「现在该读哪份 / 跑哪条」的映射。正文在 `docs/`，这里只放判据与坑。

| 我现在要… | 先做 | 再读（唯一事实源） |
|---|---|---|
| 知道这台机器缺什么 | `python .claude/skills/arena-onboard/scripts/doctor.py` | 本文 §2 的 doctor→下一步对照 |
| 从零跑起来 | `README.md` 快速开始 → `\start-dev.ps1` | `docs/deploy-local.md` |
| 初始化数据 | 五步顺序（SKILL.md §3） | `docs/data-bootstrap.md` |
| 跑起来但没数据 | 看返回体 `gap` | `arena-data` 的 `reference/gaps.md` |
| 停服务/端口幽灵 | `taskkill /F /T /PID` | `reference/pitfalls.md` §1 |
| 换平台（mac/Linux/Docker） | 先看支持矩阵 | `docs/deploy-local.md`（未验证标注照实引用） |
| venv 在哪个 worktree | 主 checkout 的 `backend/.venv` | `reference/pitfalls.md` §4 |
| 起 listener（本地唤醒端） | — | `docs/agent-listener.md` |

## 一句话判据

- **顺序错会安静采空**：`alembic` → `index` → `float-shares` → `bootstrap_history`。
- **`codes_from` 才算数**：`"securities"` 才是真代码池，其它是估算。
- **8700 只有一个**：停服务用 `taskkill /F /T`，不要 `Stop-Process -Id`。
- **未验证就是未验证**：mac/Linux/Docker/原生 Windows 的步骤照文档标 ⬜，别口头升级成「支持」。
