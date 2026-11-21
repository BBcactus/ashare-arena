---
title: 提案：奖金派发幂等落账
aliases: [Proposal Prize Payout]
status: implemented
updated: 2026-11-21
tags: [doc/proposal, domain/competition]
code_anchor: [backend/app/competition]
---

# 提案：奖金派发的幂等落账（prize_payout 的最小替代）

> 状态：**案 A 已实现（2026-11-24）**，案 B 不做。实现见 `TradingAccountAdapter._move`、
> `oms_ledger.dedupe_key`（迁移 `20261124_payout01`）；§5 的奖金归属问题仍未拍板。
> 关联：`docs/contest-config.md` 结算节、`docs/account-ledger.md`、`docs/data-model.md`（`prize_payout` 规划表）。

## 1. 现状与问题

`SettleContest`（`backend/app/competition/application/contests.py`）发奖靠
`TradingAccountPort.credit(account_id, amount, note=...)`，而 `TradingAccountAdapter.credit`
（`backend/app/competition/infrastructure/adapters.py`）是**独立事务**：

1. 打开 trading 会话 → 改 `capital_account.cash` → commit；
2. 回到 competition 会话 → 写 `settled_at` → commit。

两次 commit 之间进程崩溃，重跑结算（`settled_at` 还是 NULL）就会**二次发奖**。
`oms_ledger` 目前根本没有被 `credit/charge` 写入，也没有去重键，事后无法核对。

## 2. 两个方案

### 案 A（推荐，保守）：给流水加去重键，`credit/charge` 幂等

- `oms_ledger` 增加 `dedupe_key TEXT NULL`，并建**部分唯一索引**：
  `UNIQUE (dedupe_key) WHERE dedupe_key IS NOT NULL`（Postgres 部分索引；SQLite 测试用假仓储，不涉及）。
- `TradingAccountPort.credit/charge` 增加关键字参数 `dedupe_key: str | None = None`。
- Adapter 内改为**单一事务**：
  1. `SELECT ... FOR UPDATE` 锁账户行；
  2. 先 `INSERT INTO oms_ledger(..., dedupe_key)`；
  3. 若唯一冲突 → 说明这笔已落过账，直接返回 `True`，**不再加钱**；
  4. 否则更新 `cash`（charge 还要校验 `available_cash`）并 commit。
- 结算调用改成：
  - 奖金：`dedupe_key=f"contest:{contest_id}:prize:{agent_id}"`
  - 报名费：`dedupe_key=f"contest:{contest_id}:entry:{agent_id}"`
  - 退款：`dedupe_key=f"contest:{contest_id}:entry:refund:{agent_id}"`

这样即使 `settled_at` 丢失、结算被重放，钱也只会到账一次；每笔进出都有 `oms_ledger` 可审计。

**行为变化**：`charge/credit` 从此会写流水。`oms_ledger.type` 现有取值只有 `buy/sell/fee`，
需要新增 `contest_entry` / `contest_prize` / `contest_refund` 三个值，并同步
`docs/account-ledger.md` 与 `docs/data-model.md`。

### 案 B（不推荐）：建 `prize_payout` 明细表

按 `docs/data-model.md` 的规划建表，记 intent + `paid_at`，发奖后回写。
问题是：`paid_at` 回写和 `credit` 仍是两次提交，崩溃窗口只是变窄、没有消失，
还得再配一个对账 job 才能收敛。成本更高、收益更低，本片不做。

## 3. 明确不做

- 不改「奖金进个人账户还是比赛账户」的口径冲突（`docs/contest-config.md` 两处矛盾，见 §5）。
- 不做 `withdrawable_cash=0` 硬隔离、不做账户归档（`freeze_memory`/`merge_after`）。
- 不做退赛/赛事取消的退款流程（另有提案位）。

## 4. 验收与测试

- 单测（假仓储）：同 `dedupe_key` 调两次 `credit` → 现金只加一次，`credited` 只记一次。
- 集成测（真仓储 + 临时库）：重复调用 `SettleContest` 第二次短路
  （`already_settled=True`），`oms_ledger` 仅一行 prize。
- 模拟「`settled_at` 丢失后重跑」：手动把 `settled_at` 置 NULL 再 settle →
  账户余额不变、流水不新增。
- 迁移：`alembic upgrade head` 可重复执行；回滚只删列与索引。

## 5. 待 owner 拍板

1. 奖金最终进**个人账户**还是**比赛账户**（文档两处写法冲突）。
2. `oms_ledger.type` 是否接受新增三个枚举值（还是并进 `fee`/`transfer`）。
3. 是否需要 `prize_payout` 表用于后台报表（若要，业务口径另议，本提案只解决钱不重复）。

**建议实施顺序**：本提案 → `agent_record` → 爆仓巡检（后两者不依赖本提案，但结算链路越早幂等越好）。
