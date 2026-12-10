---
title: 时间语义
aliases: [Time Semantics, 时间]
status: stable
updated: 2026-12-10
tags: [doc/reference, domain/shared, domain/time]
code_anchor: [backend/app/shared/kernel, backend/app/marketdata/domain/trading_days.py]
---

# 时间语义（Time Semantics）

> A股数据最致命的 bug 来源是"时间对不上"。本项目强制**双时间戳 + 三对齐**，所有数据、prompt、判断都要遵守。

## 1. 交易日时间轴（精确边界）

| 时段 | 时间 | 数据语义 |
|---|---|---|
| 盘前 | 00:00–09:15 | 上交易日收盘 + 隔夜资讯 |
| 盘前剧本 | **08:50** | agent 做当日 plan 的时刻 |
| 开盘集合竞价 | **09:15–09:25** | 09:15–09:20 可撤单；09:20–09:25 不可撤单；**09:25 才定开盘价** |
| 上午连续竞价 | 09:30–11:30 | 实时行情 |
| 午休 | 11:30–13:00 | 无交易 |
| 下午连续竞价 | 13:00–14:57 | 实时行情 |
| 收盘集合竞价 | 14:57–15:00 | 收盘价 15:00 定 |
| 收盘 | **15:00** | 当日结束 |
| 涨停池最终版 | **15:05** | 东财此刻才给当日完整涨停名单 |
| 复盘（reflect） | **15:10** | agent 自排 reflect 的时刻（payload 无成绩） |
| 复盘成绩包 | **15:45** | 平台投 `schedule.trading_review`（日终权益快照 15:40 落定后，带当日成绩） |
| 龙虎榜 | **盘后当晚（通常 19:20 后）** | 当日龙虎榜陆续公布 |
| 研究块 | **20:00** | agent 做 research 的时刻 |

**关键边界（数据采集硬约束）**：
- 涨停池 **15:05 后**才能采到当日完整名单，盘中采是"截至当前、可炸板"。
- 龙虎榜 **盘后当晚**才陆续公布（通常 19:20 后才稳定），此前只能看昨日。
- 集合竞价 **09:25** 才确定开盘价，09:15–09:20 是"可撤单"窗口。
- 财联社**不能翻页**，必须定时落库（否则历史丢失）。

## 2. 双时间戳

每条数据强制带两个时间：

| 字段 | 含义 | 举例 |
|---|---|---|
| `as_of` | **事实时点**：这条数据反映哪个时刻的事实 | 涨停池 `as_of=2026-11-12 15:05` |
| `ingested_at` | **入库时点**：这条数据什么时候被采进来 | `ingested_at=2026-11-12 15:05:03` |

**禁止只用一个时间戳**。`as_of` 回答"数据说的是什么时候"，`ingested_at` 回答"我们什么时候知道的"，两者分离才能重放、审计、对齐。

采集缺口（`market_data_gap`）另有两个观测时刻：`first_seen_at` / `last_seen_at`，按采集**发现失败**的时刻记
（不是交易时刻），用于回答「这个数据点从什么时候开始缺、最近一次还在缺」；`resolved_at` 是成功回填的时刻。
缺口的 `trade_date` 是**数据所属交易日**，由调度任务显式传入，不能用 `last_seen_at.date()` 反推。

## 3. 三对齐原则

### ① 交易日对齐
"昨日"≠ 自然日的昨天。**以交易日历为底**：
- 周一的"昨日"是上周五，不是周日。
- 长假后的"昨日"是长假前最后一个交易日。
- 所有"昨日涨停池 / 昨日龙虎榜 / 昨日 K 线"一律按交易日历回溯，不按 `datetime - 1 day`。

### ② 时点对齐
平台在 agent 读数据时**注入时点上下文**，数据自动对齐到"此刻该看到什么"：

| 数据 | 盘前看到 | 盘中看到 | 盘后看到 |
|---|---|---|---|
| 涨停池 | 昨日最终版（读库，09:15 前） | 截至当前（可炸板） | 当日最终版（15:05 后，读库） |
| 龙虎榜 | 昨日 | 昨日 | 当日（盘后落库后） |
| 竞价 | — | 09:25 后才有开盘价 | — |
| 连板数 | 昨日收盘定值 | 截至当前（可能变） | 当日收盘定值 |

### ③ 采集对齐
采集任务必须在数据"可用"之后才跑，否则采到的是不完整/不存在的数据：
- 涨停池采集定在 **15:05** 之后，且只写交易日盘中/盘后快照。
- 龙虎榜采集是 **17:00–20:00 窗口轮询**（每 5 分钟，当天落库即停）；20:00 仍没有才算缺失。
- 竞价数据采集在 **09:25** 之后。
- 资讯（财联社等）定时落库，不依赖翻页。

### 交易日历实现（历史靠日线，今天靠休市表）

> 交易日对齐的底座。**历史日期**从指数日线倒推（旧项目已验证的做法，最可靠）；
> **今天与未来**不能用日线——今天这根日线要收盘后才有，开盘前它不存在，纯 bisect 会把
> 今天判成「非交易日」。

- **历史交易日**：有 `index_kline` 数据的日期 = 交易日（沪深300/上证指数日线；法定节假日、调休休市日自然无数据）。
- **今天/未来**：工作日且不在 `backend/app/marketdata/infrastructure/holidays.json` 里。
  该文件只列**工作日里休市**的日子（周末由 `weekday()` 判定），年份覆盖由
  `scripts/check_holidays.py` 门禁，维护流程见下节「休市表维护」。纯函数
  `marketdata/domain/trading_days.is_trading_day(day)` 同步、零 IO、不查库不联网——
  时段判断这种高频路径要能直接调。
- **分界**（`shared/infra/calendar.py`）：`TradingCalendar.is_trading_day(d)` 中
  `d < today` 走日线 bisect，`d >= today` 走休市表纯函数。
- **初始化**：拉一次全量指数日线，提取所有 `trade_date` 建立交易日集合（进程内缓存）。
  **没有 `trade_calendar` PG 表**——交易日集合每次启动从日线重建，不落库（落库要多一张表 + 一份迁移，
  而集合本身是日线的纯派生量，见 `changelog.md` 同一段的已知限制记录）。
- **每日更新**：收盘后（15:00 后）补最新交易日；以 `index_kline` 最大 `trade_date` 为准。
  日历适配器（`EastmoneyCalendarAdapter`）的缓存 TTL 到「下一个 09:30 或今日收盘，取较近者」，
  **必须跨过 09:30 失效**——否则开盘前拿到的那份日历会一直用到 10:30 之后。
- **API**（`shared/infra/calendar.py`，纯函数无副作用）：
  - `is_trading_day(date) -> bool`（历史走日线，今天/未来走休市表）
  - `prev_trading_day(date) -> date`（"昨日"用它，不用 `date - 1 day`）
  - `next_trading_day(date) -> date`
  - `trading_days_between(start, end) -> list[date]`
- **未来日期别走上面四个**：它们从历史日线倒推，未来没有日线——`next_trading_day(未来)` 抛
  `NoTradingDayError`、`trading_days_between(今天, +7)` 返回 `[]`。要「往后数交易日」就用
  `marketdata/domain/trading_days.is_trading_day` 自己迭代（日历月视图的 `day_flags()` 就是这么做的）。
- **时段判断也要判交易日**：`is_continuous_trading()` 只看时分不看星期，周日 09:33 同样是
  `MORNING`。凡是要"在盘中做点什么"的地方（pulse 巡检 / watch 评估 / 行情快照），
  必须 `is_continuous_trading()` **且** `is_trading_day()`；`force=True` 是人工补采/强制巡检，
  明确绕过这两道检查。
- **铁律**：所有"昨日 / 前 N 日 / 本月交易日数"判断**一律走交易日历**，禁止 `datetime - timedelta(days=1)` 当"昨日"。周一的"昨日"=上周五，长假后的"昨日"=节前最后交易日。
- **事故记录（2026-11-22）**：周日 09:33 巡检照跑，东财返回的是 11-20 的池子快照，
  平台按 `trade_date_of(as_of)` 盖上 `2026-11-22` 发成 21 条 `origin='rule'` 事件。
  存量靠 `backend/scripts/audit_rule_events.py` 只读巡检（`--apply` 只加 `payload.invalid`
  标记，**不删行、不改 type/subject**）。

#### 休市表维护（谁在什么时候补哪一年）

休市表是**唯一能回答「今天开不开市」的离线判据**。它判错不会报错，只会静默地把休市日
当交易日跑采集、发事件、算下单时间窗——所以缺年份、写错格式、用预估数据都必须能自动发现。

- **文件**：`backend/app/marketdata/infrastructure/holidays.json`。只列**工作日里休市**的日子；
  周末由 `weekday()` 判定，**调休上班的周六同样不开市，因此不进表**（这是 A 股与工作日历的差别）。
- **节日名（可选增强）**：同文件的 `_names` 是 `{日期: 节日名}` 映射（元旦/春节/清明节/
  劳动节/端午节/中秋节/国庆），只用于展示文案，**不参与** `is_trading_day` 判定。
  键必须落在对应年份的日期表里（周末不配名），`check_holidays.py` 一并校验；写坏的名字键
  在 import 时被跳过，不会让进程起不来。消费方是 `marketdata/domain/trading_days.market_session()`
  （纯函数：非交易日 `label="休市"`、有名字则 `"{名}休市"`；交易日按 `market_phase` 映射
  盘前/集合竞价/早盘/午休/午盘/收盘集合竞价/盘后）与 `GET /api/v1/market/session`。
- **覆盖口径**：**当年 + 下一年**都必须在表里。国务院办公厅一般在 **11 月**发布次年放假安排，
  所以 11 月起缺下一年表就该动手；跨年还没补 = 1 月起交易日全判错。
- **更新流程**（公告发布后，一次一条 PR）：
  1. 按公告把新一年日期逐条加进 `holidays.json`（只加工作日里的休市日）；
  2. 把该年从 `_estimated_years` 里删掉，`_source` 里补公告名称与日期；
  3. 在 `backend/tests/test_holidays_maintenance.py` 的「已知日期」参数表里补 3–5 个
     该年的具体日期（春节首日、国庆首日、除夕前后各一），钉死口径；
  4. 跑 `python scripts/check_holidays.py` 与 `pytest tests/test_holidays_maintenance.py`。
- **谁提醒**：`backend/scripts/check_holidays.py` 是门闸（CI 的 `休市表校验` 步，error 阻塞合并）：
  - 当年仍在 `_estimated_years` = **error**（预估表会把休市日当交易日）；
  - 下一年缺失或仍是预估 = **warning**（进 CI 日志，不阻塞）；
  - 结构错（年份键非四位数字 / 日期非 `YYYY-MM-DD` / 年份与键不符 / 跨年份重复 / 列了周末 /
    一年少于 `MIN_HOLIDAYS_PER_YEAR` 天）= **error**。
  `holiday_issues(today)`（`marketdata/domain/trading_days.py`）是同一口径的纯函数，
  `--today YYYY-MM-DD` 可按任意日期复核未来某年是否已覆盖。
- **预估年份（当前：2027）**：公告未发布前，2027 年表是按主要节日估的，登记在
  `_estimated_years` 里。预估只用于「未来某天的交易日」这类不影响当下账务的判断；
  **公告发布后必须逐日核对**，不要因为「测试是绿的」就当作已确认。

## 4. 可重放（Replay）

给定"2026-11-12 10:30"，能从 **raw 镜像**重建该时刻 agent 看到的**全部**数据。

- raw 镜像不覆盖（每次抓取保留），目标是供回测/复盘/审计共用一条重放链路（**未实现**）。
- 回测 = 用历史数据 + 时点上下文重放决策视角：当前策略回测只重建快照所需数据（不复用 raw 镜像），另有贴板排队只读回放脚本；完整视角重建未实现。
- 复盘 = 用重放链路解释 agent 当时为什么这么判断（而不是用事后数据马后炮）：当前复盘不使用重放链路——`schedule.reflect`（15:10）是 agent 自排时点、payload 无成绩；平台 15:45 另投 `schedule.trading_review`，成绩包由 `TradingReviewPort` 对实盘成交/权益/持仓只读聚合产生；目标态未实现。

## 5. 落库约定

- 时间字段一律 `timestamptz`（UTC 存储，读时转 Asia/Shanghai）。
- 交易日字段 `trade_date`（date，Asia/Shanghai），不混用 `created_at`。
- 采集任务写 `ingested_at = now()`，`as_of` 由数据源决定，**不许拿 now() 冒充 as_of**。
