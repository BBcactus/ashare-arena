---
title: 提案：agent_record 战绩归档
aliases: [Proposal Agent Record]
status: implemented
updated: 2026-11-21
tags: [doc/proposal, domain/competition]
code_anchor: [backend/app/competition]
---

# 提案：`agent_record` 战绩归档（单场一行，聚合查询期算）

> 状态：**已实现（2026-11-24）**。`agent_record` 表（迁移 `20261124_record01`）、
> `SettleContest` 同事务写入、无快照不写；跨场聚合查询仍未做。
> `docs/agent-cycle-and-arena.md` 只给了排序口径「胜率 → 爆仓率 → 收益」。
> 关联：`docs/contest-config.md` 结算节、`docs/competition/*`（代码）。

## 1. 现状

- 代码里**没有** `agent_record`：无 ORM 模型、无迁移、无仓储、无用例。
- 结算（`SettleContest`）只发奖、置 `status=finished`、写 `settled_at`、发事件，不留任何战绩。
- 榜单是即时重算的（`GetLeaderboard`），比赛结束后榜单还能靠账户快照重算——但账户一旦被归档/清理，
  历史战绩就没了。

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
2. `win_rate` 单场存 0/1、跨场 AVG——是否同意这个定义？
3. 是否需要同时归档最终 `equity`/`account_id`（文档字段里没有，报表可能想要）。
4. 跨场聚合是查询期算，还是后续加物化表（本提案不做）。
