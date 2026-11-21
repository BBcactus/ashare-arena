---
title: 提案：比赛账户硬隔离
aliases: [Proposal Contest Isolation]
status: implemented
updated: 2026-11-21
tags: [doc/proposal, domain/competition, domain/trading]
code_anchor: [backend/app/competition]
---

# 提案：比赛账户硬隔离（已实现）

> 状态：**已实现（2026-11-24）**。
> 目标文档：`docs/contest-config.md` §1/§5、`docs/account-ledger.md` §1、`docs/data-model.md` capital_account。
> 迁移：`backend/alembic/versions/20261124_isolation01_contest_account.py`。

## 1. 问题

旧实现 `TradingAccountAdapter.ensure_account` 对同一 `principal_id` **复用个人账户**：

- 比赛资金与个人资金同池，报名费/盈亏/出入金互相污染；
- 多个 agent 共用一个 principal 时抢同一账户；
- `withdrawable_cash` 被写成初始资金，比赛账户可提现。

## 2. 方案（采用）

`capital_account` 增加归属列：

| 列 | 说明 |
|---|---|
| `contest_id` | 非空 = 比赛账户；空 = 个人账户 |
| `owner_agent_id` | 比赛账户归属 agent |

- 基数：**一场比赛 × 一个 agent = 一个比赛账户**；部分唯一索引
  `uq_capital_account_contest_agent (contest_id, owner_agent_id) WHERE contest_id IS NOT NULL` 兜底。
- 建户：`ensure_account(principal_id, initial_capital, agent_id, contest_id)`
  先按 `(contest_id, agent_id)` 查，无则新建 `source="contest"`、`withdrawable_cash=0`。
- 绑定：比赛账户自动绑给该 agent 并**设为默认**（清除旧默认），否则 `resolve_account`
  仍会落到个人账户；一个账户至多一个 active 绑定，因此不能多 agent 共用。
- 个人口径：`get_account_by_principal` 只取 `contest_id IS NULL` 的未归档账户，
  个人充值/汇总/默认下单不会误落比赛资金。
- 可提现：`Account.sync_withdrawable()` 统一写 `withdrawable_cash`，
  比赛账户恒 `0`；下单/撮合路径不再各自算。
- 赛后：`SettleContest` 发奖后归档每个比赛账户（`ArchiveAccount`：撤绑定 + `archived_at`），
  退出下单解析与账户汇总，流水/持仓/榜单仍可读。
- 奖金：进**个人账户**（`ensure_personal_account`，无则建零余额个人账户）。
  原先进比赛账户，账户一归档钱就拿不到了，与「赛后按 prize_split 打进个人账户」冲突。
- 历史数据：**不迁移**。既有 `contest_entry.account_id` 指向的共享/个人账户 grandfather，
  新报名只走隔离路径；旧比赛结算仍按旧账户发奖，不做回填（避免把个人资金误判成比赛资金）。

## 3. 代码地图

| 位置 | 改动 |
|---|---|
| `backend/app/trading/domain/models.py` | `Account.contest_id/owner_agent_id`、`is_contest`、`sync_withdrawable()` |
| `backend/app/trading/domain/ports.py` | `get_contest_account`、`get_account_by_principal` 口径 |
| `backend/app/trading/infrastructure/models.py` | 两列 + 部分唯一索引 + 索引 |
| `backend/app/trading/infrastructure/sql_repository.py` | 映射/建户/`get_contest_account`/个人口径过滤 |
| `backend/app/trading/application/orders.py`、`matching.py` | 4 处改 `sync_withdrawable()` |
| `backend/app/competition/infrastructure/adapters.py` | 新建比赛账户、默认绑定、`ensure_personal_account`、`archive_account` |
| `backend/app/competition/application/contests.py` | Join 传 `contest_id`；Settle 奖金入个人账户 + 归档比赛账户 |
| `backend/tests/test_contest_account_isolation.py` | 10 例：独立建户/复用/多 agent/默认降级/个人口径/可提现/奖金账户/归档 |

## 4. 未做 / 已知偏差

1. **报名费仍从比赛账户扣**（`JoinContest` 先建户再 charge）。文档口径是「从个人资金扣」，
   现状等价于参赛者初始资金少 `entry_fee`。切换需先解决「个人账户没钱的 agent 报不了名」，
   属资金通道（`security.md` 两条白名单）的一部分，本片不动。
2. 旧 `contest_entry.account_id` 不回填，排行榜仍能读；新赛制下不会再产生共享账户。
3. 赛期禁止出入金只靠约定（无 transfer API），没有额外的运行时拦截。
4. 归档账户的持仓不强制平仓（爆仓巡检同样只标记不砍仓，见 `proposal-bust-scan.md`）。
