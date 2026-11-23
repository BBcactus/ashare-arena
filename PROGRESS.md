# item 103 进度（单位 / 字段语义 breaking 清理）

> 迁移断流恢复用。每完成一条追加一行，**先写再跑门禁**。
> 分支 `BBcactus/units103`，起点 `40a92e2`。**不提交、不推送。**
> 解释器：`/d/projects/ashare-arena/backend/.venv/Scripts/python.exe`（worktree 无 `.venv`）。
> 真库：`postgresql+asyncpg://ashare_arena_app:...@127.0.0.1:5432/ashare_arena`（`backend/.env`）。

## 逐条状态

| 审计 | 内容 | 状态 |
|---|---|---|
| `B3`/`B4`/`C2` | `candidates.turnover` / `seal_pct` 百分数 → `RATIO` | ✅ 列类型 + 迁移 `20261211_candidates_ratio` + 回填 `scripts/backfill_candidates_ratio.py` + 出口 `_pct_to_ratio` + `ENGINE_VERSION=v3` |
| `C5` | `/market/search` 的 `indexes[]`/`overseas[]` `change_pct` 百分数 → ratio | ✅ `search.py` 出口 `round(v/100,4)`；前端 5 处 `formatPercent(...*100)` → `formatRatioPct` |
| `C1` | `emotion_daily.premium_avg` 历史百分数 | ✅ `normalize_premium_ratio`（阈值 0.30）+ `scripts/normalize_pct_columns.py` |
| `C3` | `SectorFlow.level` 两条产线键名分叉 | ✅ `eastmoney.py` 走 `_ratio(f184)`；`db_snapshot.py` 的 `level` 键 `main_pct` → `net_inflow_pct`（**本片新发现：DB 路径下该字段恒缺失，页面永远显示「-」**） |
| `C7` | 历史导入器百分数 | ❌ 不可修：脚本只剩 `.pyc`，无源可改 |
| `D1` | 时间出口 `+08:00` | ✅ 已被前一片（`40a92e2`）改完 93 处，本片只做回归 |

## 测试与门禁

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **1715 passed, 1 warning in 27.94s** |
| `ruff check app tests`（CI 口径） | **All checks passed!** |
| `alembic heads` | **单头** `20261211_candidates_ratio (head)` |
| 迁移往返 | **OK**（独立 schema `mig_gate`：`upgrade head` → `downgrade -2` → `upgrade head`；共享库 `alembic current` 被并行 worktree 的分叉 revision `20261123_role_owner` 卡住，app 角色无 `CREATE DATABASE` 权限，故走独立 schema） |
| `check_docs.py` | **0 error / 0 warning** |
| `tsc -b` | 通过（无输出） |
| `npm run build` | 通过（**2720 modules**, 9.45s） |
| `npm run lint`（time-usage） | **0 error / 11 warn**（11 条是 spec 明确不修的存量） |
| 真库值域 | **全 OK**：candidates `seal_pct='0.0419'`/`turnover='0.0092'`/`engine_version='v3'`；search `stocks[600017].change_pct='0.0075'`；sector-flow `level.net_inflow_pct` **50/50 非空**；emotion `premium_avg='0.0769'`；index-snapshot `indexes[].change_pct` 0.0015/0.0193/0.0308 |

## 新增防回归断言

`backend/tests/test_serialization_contract.py`：

- `test_market_sector_flow_level_emits_net_inflow_pct` —— `level` 必须有 `net_inflow_pct` 且 `abs(v) <= 1`
- `test_market_search_change_pct_is_ratio` —— `stocks[]`/`sectors[]` 的 `change_pct` 是 ratio
- `test_index_snapshot_change_pct_is_ratio` —— `indexes[]`/`overseas[]` 的 `change_pct` 是 ratio（裸 number）

`backend/tests/test_query_param_contract.py`：ratio 值域门禁里 candidates 的豁免清空，新增 `/market/index-snapshot` 端点。

## 文档

- `docs/standards/api-contract.md` —— §3.11 字段表、§4 已修清单、§5.1.1 同名不同单位、§5.2 例外表（**只剩 `total_pnl_pct` 一条**）、§5.4 判定方式、§10.1/§10.2/§10.3、§11 门禁表
- `docs/consistency-audit-2026-11-23.md` —— B3/B4/C1/C2/C3/C5 置 ✅、C7 置「不可修」，新增 **§13 item 103 门禁实录**
- `docs/data-model.md` —— `candidates` 的 `seal_pct`/`turnover` 列类型与单位口径（`numeric(7,4)` RATIO）
- `docs/data-audit-2026-11-23.md` —— 新增 **§五 单位口径变更** 对照表（原文保留，避免改写现场记录）
- `docs/changelog.md` —— 追加本片条目

## 未做 / 边界

- 未提交、未推送、未开 PR。
- 不改撮合与采集核心算法（只动序列化出口与单位换算）。
- 未修（spec 明确排除）：分页 57 端点 4 套风格、20 处按钮文案、9 个 aria-label、11 条 `lint-time-usage` warn。
- 遗留：`/api/v1/my/overview` 的 `total_pnl_pct` 仍是百分数原值（不在审计 C 类清单里，未排期），已在 `api-contract.md` §5.2 登记。
