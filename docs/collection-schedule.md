---
title: 采集调度表
aliases: [Collection Schedule, 采集调度]
status: stable
updated: 2026-11-22
tags: [doc/spec, domain/marketdata, domain/system]
code_anchor: [backend/app/system, backend/app/marketdata]
---

# 采集任务调度表（Collection Schedule）

> marketdata 的「眼」。列出所有常驻进程的周期/单实例锁/租约/静默时段 + 各数据源按交易日时间轴的采集时刻。
> 迁移自龙头战法 `v2/collector.py`（3 秒采集）、`v2/sched.py`（30 秒调度）、`v2/evaluator.py`（watch 评估）、`v2/market_clock.py`（交易日历）、`settings.py` watchdog 组。

## 行情采集调度（system 域 · DataScheduler）

进程内常驻的 asyncio 调度器（`app/system/application/scheduler.py`），只在交易日触发，每 20 秒扫一次任务表，每个任务当天最多跑一次；进程在时点之后重启会补跑当天错过的任务（采集全部幂等，补跑安全）。并发上限 2，避免把上游和数据打满。

| 时点 | 任务 | 落库表 |
|---|---|---|
| 10:00 / 11:00 / 14:30 / 15:00 | `seal` 封单快照 | `seal_snapshot` |
| 15:05 | `pools` 涨停/炸板/跌停池 | `zt_pool` / `zb_pool` / `dt_pool` |
| 15:06 | `reasons` 涨停原因（同花顺） | `zt_reason` |
| 15:07 | `emotion` 盘面情绪日表 | `emotion_daily` |
| 15:10 | `minute` 5 分钟线（池子并集） | `kline_minute` |
| 15:20 / 15:21 | `flows` 个股资金流 / `themes` 题材标签 | `stock_flow` / `stock_theme` / `theme_daily` |
| 15:25 | `sector` 板块榜 | `sector_daily` |
| 15:30 | `index` 指数日线（6 条，增量 upsert） | `index_kline` |
| 15:40 | `sector-flow` 板块资金流历史 | `sector_flow_daily` |
| 16:00 | `members` 板块成分股 | `sector_member` |
| 18:00 | `lhb` 龙虎榜 + 席位 + 派生统计 | `lhb_record` / `lhb_seat` / `lhb_org` / `lhb_*_stat` |

- 配置：`SCHEDULER_ENABLED`（默认 true）、`SCHEDULER_INTERVAL_SECONDS`（默认 20）、`SCHEDULER_FORCE_SESSION`（dev 演示：启动即跑全部任务，仍按交易日每天一次）。
- 状态：`GET /api/v1/system/schedule`（任务表、今日已跑、在跑）；手动补跑 `POST /api/v1/system/schedule/run`。
- 手动 CLI 仍保留：`python -m scripts.sync_marketdata --what pools,lhb,...`（同一套用例，见 `run_sync`）。

## 盘中行情快照采集（interval · quote_tick / quote_book）

与 `pulse` / `watch-evaluate` 同一套 `DataScheduler.add_interval_job` 机制，任务名 `quote-snapshot`，默认 30 秒一次（`SNAPSHOT_INTERVAL_SECONDS`，`SNAPSHOT_ENABLED` 可关）。

| 项 | 取值 | 理由 |
|---|---|---|
| 运行时段 | 连续竞价（09:30–11:30 / 13:00–14:57）且交易日 | 与 `PulseEngine` / `watch-evaluator` 同口径，用 `shared.kernel.time.is_continuous_trading` + 交易日历；interval 任务本身不判交易日，由用例判 |
| 标的范围 | 持仓 ∪ agent 观察池 ∪ `SNAPSHOT_SYMBOLS` 手工配置 ∪ 当日强势股池，去重后按「持仓 → 观察 → 配置 → 强势股」优先排序 | 全市场 5000+ 只每 30 秒落库 ≈ 240 万 tick/天、60 万 book/天；只采「有敞口或有判断」的标的，数据才有消费方 |
| tick 上限 | `SNAPSHOT_MAX_SYMBOLS=200` | 200 × 30s × 4h ≈ 9.6 万行/天，与 `quote_tick` 的「高频事实流」定位相符 |
| 五档上限 | `SNAPSHOT_BOOK_MAX_SYMBOLS=50`，取排序后的前 50 只 | 腾讯批量接口一轮 ~50 只；book 一行 20 列，必须比 tick 更省 |
| 五档数据源 | 腾讯 `qt.gtimg.cn` 批量响应（`TencentAdapter.get_depths`） | 东财不返回五档；五档与现价共用同一份响应，不多打上游 |
| 时间戳 | tick 的 `ts = quote.as_of`；book 的 `ts = depth.ts` | 禁止用采集时刻冒充行情时点；行情 `as_of` 超 300s 记 `quote_stale` 不落库 |
| 幂等 | `ON CONFLICT (code, ts) DO NOTHING`（两表复合主键） | 进程重启/补跑/同秒多轮不会重复插，也不覆盖已有事实 |
| 缺数据 | 缺行情记 `quote_missing`；缺五档 / 五档源整体失败只落 tick，记 `depth_batch_failed` / `depth_source_unavailable`；腾讯 0.00/0 占位档截断后写 NULL | 缺档不写 0、不伪造五档（缺数据不当 0） |
| 截断审计 | 因上限未采的标的记 `snapshot:dropped:N` | 「为什么没采某只」可追 |

- 旧链路（`v2/collector.py`）的 3 秒全量采集与 `collector_lease` 单实例锁**没有**迁移过来：当前是单进程 `DataScheduler`，无多实例竞争；若将来多实例部署，需补 `pg_try_advisory_lock('quote-snapshot')`。
- 旧约定「09:25–09:31:30 竞价静默让位」在本项目没有对应实现（也没有竞价采集任务）；snapshot 从 09:30 连续竞价起采。将来接入竞价采集时，需在此处加静默窗。
- 落库目前无保留期清理：`quote_tick` 按 200 只/30s 估算约 3500 万行/年，后续需要按日分区或定期删除（记 `roadmap.md` §三 #2 剩余项）。

## 一、常驻进程清单

| 进程 | 周期 | 单实例锁 | 租约心跳 | 职责 |
|---|---|---|---|---|
| collector | 30 秒（默认，可配） | 无（单进程 interval 任务 `quote-snapshot`） | — | 采「持仓/观察池/配置/强势股」并集：≤200 只 tick + ≤50 只五档，落 `quote_tick` / `quote_book` |
| matcher | 3 秒 | 无（扫 `oms_order` 表） | — | 撮合委托队列 |
| sched | 30 秒 | `pg_try_advisory_lock('v2:sched')` 单实例 | — | agenda 到期→事件→唤醒 |
| evaluator | 3–30 秒 | `collector_lease(name='watch')` | 同 collector | watch 条件评估（已落地：`main.py` 的 `watch-evaluate` 周期任务，默认 30s，只判 `source=agent` 观察池的涨跌停并投 `market.watch_hit`） |
| watchdog | 30 秒 | — | — | 风控监控（当日亏损/止损止盈） |

## 二、交易日采集调度表（按时间轴）

| 时刻 | 数据 | 采集器/方式 | 说明 |
|---|---|---|---|
| 09:15–09:25 | 集合竞价 | 竞价采集（旧链路） | 09:25 开盘价确定 |
| 09:25:00–09:31:30 | **竞价静默** | collector 让位不采 | `--force` 也不绕过 |
| 09:30–11:30 / 13:00–15:00 | 五档盘口 + 现价 | collector（`quote-snapshot`，≤200 只 tick / ≤50 只五档） | 每 30 秒（旧链路为 3 秒，见上节边界） |
| 盘中 | 财联社资讯 | 定时落库 | 不能翻页，必须定时抓 |
| 15:05 后 | 涨停池（最终版） | 东财 | 15:05 才给当日完整名单 |
| 16:00 后 | 龙虎榜 | 东财/交易所 | 16:00 后公布 |
| 每日 | 日线回补 | 东财 | 每日一次 |
| 每日 | 交易日历 | market_clock | 以 index_kline 最大日期为准 |

## 三、单实例锁与租约（防多进程打架）

- 每个常驻进程启动时抢 `pg_try_advisory_lock`，**拿不到就退出（不排队）**，保证单实例。
- collector 用 `collector_lease(name, owner, heartbeat_at)`：owner 不是本进程且心跳 <90s → `skipped:lease`（退让给活着的实例）。

## 四、采集节流与冷却

- collector 进程内全局 3 秒节流（`_LAST_REQUEST_AT`），防打爆数据源。
- 429/空 diff → 冷却 10/30/90 秒指数增长。
- 先 raw 后 PG：整条响应落 `data/raw/quotes/<day>/<HHMMSS>.jsonl`，再 upsert；缺数据不当 0（写 etl_error）。

## 五、防跑偏铁律

1. **竞价静默 09:25–09:31:30 不可绕过**，让位给竞价采集。
2. **涨停池 15:05 前不是最终版**：盘前/盘中用昨日最终，盘后用当日（15:05 后）。
3. **龙虎榜 16:00 后才公布**，之前拿不到当日龙虎榜。
4. **财联社不能翻页**，必须定时落库。
5. **交易日历以 index_kline 最大日期为准**，不是自然日。
6. **单实例锁拿不到就退出，不排队**。
7. **采集是快照不是成交保证**：`ts` 连盘口一起存，触发和执行之间有时间差。
