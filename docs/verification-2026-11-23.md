---
title: 全链路验证清单 · 2026-11-23
aliases: [Verification 2026-11-23, 全链路验证]
status: living
updated: 2026-11-23
tags: [doc/checklist, domain/planning]
code_anchor: []
---

# 全链路验证清单 · 2026-11-23（周一）

> 目标：从「新建账户」到「盯盘」整条链路在真实交易时段跑通，逐项留证据，问题当场记录。
> 时间：09:00–16:00（集合竞价 09:15 开始，连续竞价 09:30–11:30 / 13:00–15:00）。
> 前置：后端 `8700`（`backend/run.py` 默认；**不是 8000**）与前端 `5173` 起好；`ALEMBIC` 单头；数据健康看板可访问。

---

## 0. 盘前（09:00–09:15）

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 0.1 | 服务健康 | `curl :8700/health`（**根路径**，不在 `/api/v1` 下；`/api/v1` 只挂业务路由）、前端可打开 | 200 / 页面正常 |
| 0.2 | 数据健康看板 | 打开 `/admin/data-health`（API：`/api/v1/admin/data-health`） | 23 张表新鲜度、ok/stale/dirty 分级正确 |
| 0.3 | 交易日历 | 看板「今天是否交易日」 | 2026-11-23 = 交易日 |
| 0.4 | 数据齐备 | 看板筛选 stale/dirty | 只剩已知的 `kline_daily`/`index_kline`/`auction_daily` 缺 11-20 |
| 0.5 | 账户就绪 | `/me` 看本金池 | 余额正确、可分配 |
| 0.6 | Agent 就绪 | `/me/agents` 看 agent 2/3/4 | 状态 active、角色/打法已绑 |

---

## 1. 集合竞价（09:15–09:25）

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 1.1 | 竞价快照采集 | 等 `auction-snapshot`（09:25:05） | `auction_daily` 出现 11-23 行 |
| 1.2 | 竞价数据可读 | `GET /api/v1/market/auction?code=600519` | 返回竞价价/量 |
| 1.3 | 指数快照 | `GET /api/v1/market/index-snapshot` | 上证指数有值 |
| 1.4 | 涨停池 | `GET /api/v1/market/limit-up-pool` | 数据非空 |

---

## 2. 连续竞价 · 交易主链路（09:30–11:30）

### 2.1 账户与资金

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.1.1 | 新建账户 | 后台或 `/me` 新建交易账户，初始 10 万 | 成功，本金池扣 10 万 |
| 2.1.2 | 分配超限 | 再分配 100 万 | 拒绝（单账户上限 / 池余额不足） |
| 2.1.3 | 账户数上限 | 开第 6 个账户 | 拒绝（最多 5 个） |
| 2.1.4 | 账户查询 | `account_query` MCP | 权益 = 现金 + 持仓市值 |

### 2.2 Agent 与角色

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.2.1 | 新建 agent | 创建时选角色 + 打法 | 下拉来自 `/strategy/roles`、`/strategy/playbooks` |
| 2.2.2 | 角色 mandate 生效 | 建一个 `max_position_pct=0.1` 的角色 | 委托超 10% 仓位被拒，拒单码 `risk.mandate.position` |
| 2.2.3 | 私有角色 | agent 建私有角色 | 别的 agent 看不到；分享后能看到但改不了 |
| 2.2.4 | 后台改 mandate | `/admin/agents/{id}/mandate` 改比例 | 立即生效 |

### 2.3 连接 Claude Code（listener）

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.3.1 | 启动 listener | 用 apikey 起 CLI | 心跳 30s 一次，`bridge_channel.last_seen_at` 更新 |
| 2.3.2 | MCP 工具可见 | 数工具数 | **63 个**（与 `SKILL.md` 一致） |
| 2.3.3 | 存活上报 | 看心跳 body | 带 `active_runs`，`capabilities` 含 `run_liveness` |

### 2.4 事件订阅与唤醒

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.4.1 | 订阅事件 | 订阅 `market.limit_up` | `wake_policy` 落行 |
| 2.4.2 | 事件触发 | 等涨停事件 | `wake_queue` 入队，listener 收到唤醒 |
| 2.4.3 | 唤醒完成 | CLI 回调 `wake.done` | `run_record` = ok，`wake_queue` = done |
| 2.4.4 | 超时重投 | 故意不回调 | 90s 后按 5s/30s/2min 退避重投，4 次后 dead |
| 2.4.5 | 后台订阅查看 | `/admin/events` → 订阅 tab | 通配订阅能筛出，孤儿数 0 |

### 2.5 委托与撤单

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.5.1 | 买入委托 | `order_place` 买 600519 | 订单落库 `pending`，撮合后 `filled` |
| 2.5.2 | 资金冻结 | 查账户 | `frozen_cash` 增加 |
| 2.5.3 | 持仓更新 | `position_query` | 数量、成本价正确 |
| 2.5.4 | 撤单 | `order_cancel` | 状态 `cancelled`，资金解冻 |
| 2.5.5 | 风控拒单 | 超额 / 超仓 / 超次数 | 拒单码正确、审计留痕 |
| 2.5.6 | 卖出 | 卖出一部分 | T+1 规则生效（当天买入不可卖） |
| 2.5.7 | 流水 | `trade_query` / `ledger_get` | 与持仓、现金对得上 |

### 2.6 盯盘

| # | 验证项 | 步骤 | 预期 |
|---|---|---|---|
| 2.6.1 | 自选股 | 加自选 | 列表出现 |
| 2.6.2 | 实时报价 | 等 `quote-snapshot` | `quote_book` 有 11-23 数据 |
| 2.6.3 | 分时/K线 | `/index/sh`、个股 K 线 | 图正常、最新价 = 实时 |
| 2.6.4 | 盘前计划 | `plan_create` | 状态 draft → active |
| 2.6.5 | 资讯 | `news_get` | 有今日资讯 |
| 2.6.6 | 情绪/涨停梯队 | `emotion_get` / `limit_up_ladder_get` | 数据非空 |

---

## 3. 午间（11:30–13:00）

| # | 验证项 | 预期 |
|---|---|---|
| 3.1 | 上午数据核对 | `kline_minute`、`quote_book` 有上午数据 |
| 3.2 | 账户对账 | 现金 + 持仓市值 = 权益，无漂移 |
| 3.3 | 审计无异常 | `audit_log` 无 `failed` 突增 |

---

## 4. 下午（13:00–15:00）

| # | 验证项 | 预期 |
|---|---|---|
| 4.1 | 重复 2.5 委托/撤单 | 连续多笔无状态错乱 |
| 4.2 | 并发 | 同一 agent 并发下单不出重复单 |
| 4.3 | 断线重连 | kill listener 再起，心跳恢复、不重复消费唤醒 |

---

## 5. 收盘（15:00–16:00）

| # | 验证项 | 预期 |
|---|---|---|
| 5.1 | 日终结算 | 15:05 `order-expiry` 清未成交 |
| 5.2 | 比赛排名 | `contest_leaderboard` 正确 |
| 5.3 | 爆仓扫描 | 15:35 `contest-bust-scan` 正常 |
| 5.4 | 候选打分 | 15:35 `candidate-score` 落 `candidates` |
| 5.5 | 战绩归档 | `agent_record` 有今日行 |
| 5.6 | 跨场战绩榜 | `/records` 数字对得上 |
| 5.7 | 数据健康看板复看 | 今日数据 ok、无 dirty |

---

## 6. 已知问题（盘前已发现，验证时重点看是否影响）

| # | 问题 | 影响 | 状态 |
|---|---|---|---|
| 6.1 | `kline_daily`/`index_kline`/`auction_daily` 缺 **11-20** 整日 | 历史回看缺一天；今日实时不受影响 | 待补（按 `docs/data-bootstrap.md` 重新采集该日） |
| 6.2 | `sector_daily` 11-20 仅 996 行（正常 1205） | 板块资金流 11-20 不完整 | 待补 |
| 6.3 | `zt_pool` 28 / `stock_flow` 144 / `emotion_daily` 1 行落在 **11-21 周六** | 脏数据，污染统计 | 待清 |
| 6.4 | `principal` 60 个孤儿（smoke 测试 + 重复「测试」系列） | 列表噪音 | 待清 |
| 6.5 | `capital_account` id=1 挂着 99.78 万但 principal 1 不存在 | 孤儿账户 | 待清 |
| 6.6 | 探活仍硬指东财（item 69 遗留） | 换源后探活失败 | 待修 |
| 6.7 | `DeleteRole` 404 vs `DeletePlaybook` 403 | 口径不一致 | 待修 |

> **0.2 的口径修正**：本清单初稿写「83 张表」是错的——83 是当时 `public` schema 下的
> **表总数**（含 `alembic_version`、账户/权限/事件等业务表），不是健康看板检查的表数。
> 看板只核 `app/system/domain/data_health.py` 的 `TABLE_SPECS`：**19 张按 `trade_date`
> 对齐 + 4 张按 `ingested_at` 对齐 = 23 张**。以代码为准（这份清单是人的记录，代码是契约）。

---

## 记录模板

每个验证项记：

```
[编号] 时间 HH:MM
操作：
预期：
实际：
结论：PASS / FAIL / BLOCKED
问题：（FAIL 时必填，附错误信息/截图/接口返回）
```
