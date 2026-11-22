---
title: 提案：agent_record 战绩归档
aliases: [Proposal Agent Record]
status: implemented
updated: 2026-11-22
tags: [doc/proposal, domain/competition]
code_anchor: [backend/app/competition]
---

# 提案：`agent_record` 战绩归档（单场一行，聚合查询期算）

> 状态：**已实现（单场 2026-11-24 / 聚合 2026-11-22）**。`agent_record` 表（迁移 `20261124_record01`）、
> `SettleContest` 同事务写入、无快照不写；跨场聚合查询与 `/records` 战绩榜见 §6。
> `docs/agent-cycle-and-arena.md` 只给了排序口径「胜率 → 爆仓率 → 收益」。
> 关联：`docs/contest-config.md` 结算节、`docs/competition/*`（代码）。

## 1. 现状

- **表**：`agent_record`（迁移 `20261124_record01`），`UNIQUE (contest_id, agent_id)` + `ix_agent_record_agent`。
- **写侧**：`SettleContest` 同事务写；无快照的报名**不写行**（不写 NULL、不写 0）；重复结算 `ON CONFLICT DO NOTHING`。
- **读侧（2026-11-22 补齐）**：聚合 + 逐场明细，端点 `GET /api/v1/agent-records`、`GET /api/v1/agent-records/{agent_id}`；
  前端 `/records`（`RecordsPage`）从 `/arena` 的「战绩榜」进入，点行展开逐场明细。详见 §6。
- **已知口径漂移**：迁移与 ORM 里 `return_pct` / `rank` / `win_rate` / `bust_rate` 均为 `NOT NULL`，
  而 §2.2 描述「无快照 = NULL」。写入侧用「不写行」规避了冲突，所以库里不会出现 NULL 行；
  聚合里的 `WHERE win_rate IS NOT NULL` 仍是防御性过滤——若将来放开列约束，退赛行会被排除在胜率分母外。
- 榜单仍是即时重算（`GetLeaderboard`）；`agent_record` 是不可变事实，账户被归档/清理后历史战绩仍在。

## 2. 口径（本提案要定的核心）

### 2.1 行的粒度

**一行 = 一场比赛里的一个 agent 的终态**，`UNIQUE (contest_id, agent_id)`。
**不存跨场聚合行**；跨场胜率/爆仓率在查询时用 `AVG` 算。理由：聚合行需要维护「何时重算」，
容易和数据打架；单场行是不可变事实，聚合随时可重算。

### 2.2 字段语义

沿用 `docs/data-model.md` 既有字段，不新增业务字段（仅补 `created_at` 作为实现必需）：

| 字段 | 语义 |
|---|---|
| `agent_id` / `contest_id` | 主键对，唯一 |
| `return_pct` | 该场**结算时**的收益率，直接取终榜 `return_pct`；无快照 = `NULL`，**不写 0** |
| `rank` | 终榜名次（1 起）；`withdrawn` 不参与排名 = `NULL`；无账户 = `NULL` |
| `win_rate` | **单场行只写 0 或 1**：`return_pct > 0` → `1.0000`，否则 `0.0000`；`NULL` 收益 → `NULL` |
| `bust_rate` | **单场行只写 0 或 1**：该场被 `ELIMINATED`（爆仓）= `1.0000`，否则 `0.0000` |

跨场聚合（后续做查询时）：

- 胜率 = `AVG(win_rate)`（只统计 `win_rate` 非 NULL 的记录）
- 爆仓率 = `AVG(bust_rate)`
- 排序：胜率降 → 爆仓率升 → 平均收益降

单场行存 0/1 而不是存百分比，是为了让「聚合 = 简单 AVG」，避免每写一条都要读历史重算。

### 2.3 写入时机

- 在 `SettleContest` 的**同一事务**里写：与 `settled_at`、事件一起 commit 或一起回滚。
- 只在**首次结算**写（`stored.settled_at is None` 分支）；重复结算直接短路，不写。
- `withdrawn` 的报名：**不写**记录（没参赛到底，不参与战绩）。
- 赛事被取消（`phase == cancelled`）：结算被拒，自然不写。
- 不做开关：结算即归档，避免多一个配置面。

### 2.4 幂等

- 表级 `UNIQUE (contest_id, agent_id)`；
- 写入用 `INSERT ... ON CONFLICT DO NOTHING` 防御（即使 `settled_at` 丢失重跑也不炸）。

## 3. 改动清单

1. `backend/app/competition/domain/models.py`：新增 `AgentRecord` 数据类（纯 dataclass，无框架）。
2. `backend/app/competition/domain/ports.py`：`ContestRepositoryPort` 增加
   `save_agent_records(contest_id, records) -> int`。
3. `backend/app/competition/infrastructure/models.py`：新增 `AgentRecordRow`，表 `agent_record`，
   列按 §2.2 + `created_at`，唯一键 `uq_agent_record_contest_agent`，索引 `agent_id`。
4. `backend/app/competition/application/contests.py`：`SettleContest` 在发奖后、写 `settled_at` 前，
   把终榜行映射成记录；无账户/无快照的 agent 跳过（不写 NULL 行）还是写 NULL 行待定（见 §5）。
5. 迁移：`backend/alembic/versions/2026xxxx_agent_record.py`，`down_revision` 指向当前 head。
6. 文档：`docs/data-model.md` 补字段语义；`docs/contest-config.md` 结算节补「写战绩」。

## 4. 验收与测试

- 结算一局 → `agent_record` 每个有效参赛 agent 一行，排名/收益与榜单一致；
- 重复结算 → 行数不变、值不变；
- 爆仓 agent → `bust_rate=1`、`return_pct` 为负；
- 无快照 agent → `return_pct`、`rank` 为 NULL，`win_rate` 为 NULL（不写 0）；
- `withdrawn` → 无记录；
- 结算抛异常 → 记录与 `settled_at` 一起回滚。

## 5. 待 owner 拍板

1. 无账户/无快照的报名者：写一行 NULL 记录，还是完全不写？（建议：不写，避免把「没数据」混进胜率分母。）
   —— **已按「不写」落地**（`SettleContest` 过滤 `return_pct is None`）。
2. `win_rate` 单场存 0/1、跨场 AVG——是否同意这个定义？—— **已按此落地**。
3. 是否需要同时归档最终 `equity`/`account_id`（文档字段里没有，报表可能想要）。—— 仍未做。
4. 跨场聚合是查询期算，还是后续加物化表（本提案不做）。—— **已按查询期算落地**（§6）。

## 6. 聚合查询（已实现，2026-11-22）

端点（用户侧公开只读，**无新权限点、无新迁移**）：

| 端点 | 返回 |
|---|---|
| `GET /api/v1/agent-records?limit=20&offset=0` | `{fact: {items, total, limit, offset, gaps}, ...}`；每行 `rank / agent_id / agent_name / role / contests / wins / busts / win_rate / bust_rate / avg_return_pct / best_rank` |
| `GET /api/v1/agent-records/{agent_id}?limit=200` | `{fact: {agent_id, agent_name, summary, items, total}}`；`items` 是逐场明细，按 `contest_id` 倒序 |

口径：

- **全部交给 PostgreSQL 聚合**：`AVG(win_rate)` / `AVG(bust_rate)` / `AVG(return_pct)` / `MIN(rank)`；
  Python 只把 `Decimal` 量化到 4 位（与列精度 `PCT` = `NUMERIC(5,4)` 一致）并字符串化。
- **`WHERE win_rate IS NOT NULL` 落在 SQL**（`SqlContestRepository.aggregate_agent_records`），
  不在 Python 过滤：分母必须和聚合在同一次扫描里算，否则 `AVG` 会被 NULL 行影响（SQL 的 `AVG` 本身忽略 NULL，
  但 `count(*) FILTER` 的分母与 `contests` 会不一致）。退赛/无账户的场次因此不进胜率分母。
- `wins = count(*) FILTER (WHERE win_rate = 1)`，`busts = count(*) FILTER (WHERE bust_rate = 1)`。
- **排序**：`AVG(win_rate) DESC → AVG(bust_rate) ASC → AVG(return_pct) DESC → agent_id ASC`。
  最后一项只为翻页稳定（否则同分页之间顺序漂移会重复/漏行）。
- 分页：`limit` 上限 200；`total` 用独立的 `count(DISTINCT agent_id)`，不是当页行数。
- agent 名走 `AgentDirectoryPort.get_many(ids)` 一次批量查（不 N+1）；查不到的 agent 记 gap
  `agent:{id}.missing`，名字回 `null`，不编造。
- 单 agent 无战绩：返回空列表 + 零值汇总，**不报错**；agent 不存在 → 404 `agent.not_found`。
- 单 agent 汇总另有一个仓储方法 `agent_record_summary(agent_id)`（详情端点用），避免为了一个 agent
  拉全站聚合再筛。它和 `aggregate_agent_records` 共用同一套列表达式与 NULL 过滤。
- 前端：`/records` 榜单表格列「名次 / Agent / 场次 / 胜率 / 爆仓率 / 平均收益 / 最好名次」；
  胜率、爆仓率按百分数显示（`0.6667 → 66.7%`），平均收益带正负号与红绿色。
  **点击行选择行内展开逐场明细**而不是跳 `AgentDetailPage`：后者是 `/me/agents/:agentId` 的用户私有页，
  拿的是「我的 agent」上下文，不适合当公开战绩榜的跳转目标。
