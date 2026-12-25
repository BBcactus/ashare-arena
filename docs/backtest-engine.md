---
title: 回测引擎
aliases: [Backtest, 回测]
status: draft
updated: 2026-12-21
tags: [doc/spec, domain/strategy, domain/trading]
code_anchor: [backend/app/strategy/domain/backtest.py, backend/app/strategy/application/backtest.py, backend/scripts/backtest_baseline.py]
---

# 回测引擎

> **设计稿（status: draft）：本文大部分是目标设计，不是已实现能力。** 平台当前有**两条独立的只读回测脚本**：
> ① [backtest-baseline](backtest-baseline.md) 的策略快照回放器——策略返回 `BuyIntent`，固定 **T+1 开盘买、
> T+2 开盘卖**，不接实盘撮合 / 风控 / 账务，不读 Role / Playbook，没有五档撮合；
> ② `backend/scripts/backtest_limit_queue.py` 的贴板排队回放——复用实盘 `trading.domain.matching.plan_order_fills`
> 在 `quote_book` 五档快照上跑 `let_ratio` 三口径，不经过订单/风控/账务，不产生策略收益曲线。
> 两条都不是「与实盘同链路」的完整回测。
> 另有 **选股条件统计回测**（[screen-backtest](screen-backtest.md)，只读 REST/MCP）：条件 + 日期区间 → 逐日命中 →
> T+N 前向收益 + 按市场情绪分层，不模拟资金/仓位/撮合，也不属于本页这套引擎链路。
> 以及 **盘中回放与同链路日内回测**（[intraday-replay-backtest](intraday-replay-backtest.md)，item 636，只读 REST/MCP
> `intraday_replay`）：按已落库 3 秒 `quote_tick` + 五档 `quote_book` 事件时间帧推进，内存模拟现金/冻结/持仓/T+1，
> 直接复用 `trading.domain` 纯函数（`plan_order_fills`/`fee_delta`/`check_mandate`/`check_account_rules` 等），
> 镜像 `orders.py` 拒单闸门，输出逐日权益/平仓/费用滑点/拆分/覆盖与样本告警；不落库、不自动下单，
> 与模拟盘的差异逐条列在 [intraday-replay-backtest](intraday-replay-backtest.md) §4.1。
>
> 阅读顺序：先看 §零 的「已实现 vs 未实现」表；§一~§八 中标注 ❌ 的部分都是实现目标；
> §九 是必读的结果边界与统一缺口清单。**在 §九 的缺口清零前，不得对外宣称「回测与实盘同链路」
> 或「回测结果与实盘可比」。**

## 零、职责边界与现状

回测 = 用历史数据重放决策过程，验证策略。策略侧当前落地的是**最小闭环**：重建 T 日决策快照 →
策略选股 → 按固定开盘价结算 → 基础统计。平台级「同链路回测」尚未实现。

**三个「不是」（对现状的约束）：**

1. **不是「提供数据」**——数据归 `marketdata` 采集器（[collection-schedule](collection-schedule.md)），
   回测只**消费**历史数据，不负责采集/存储。
2. **不是「agent 自己写引擎」**——agent 写的是**策略**（`Strategy.select` 的决策逻辑），
   引擎与执行假设归平台。
3. **不是「同链路」**——策略回测是独立的简化回放器，**不复用** `trading` 的撮合/风控/账务
   （贴板排队回放只复用撮合计划函数 `plan_order_fills`，见 §三）；「同链路」是目标（§一·4），不是现状。

**已实现 vs 未实现（先看这张表）：**

| 能力 | 状态 | 证据 |
|---|---|---|
| T 日快照重建（≤ T 的日线 + 名称/上市位置 + 涨停池/情绪/板块装入快照） | ✅ 已实现 | `MarketReplay.load`（`backend/app/strategy/application/backtest.py`） |
| 防未来函数四道闸（SQL 上界 / 快照构造期 / 日期闸 / 策略签名） | ✅ 已实现 | `MarketSnapshot.__post_init__`、`MarketReplay._validate`、`Strategy.select(self, snapshot)`；见 [backtest-baseline](backtest-baseline.md) §三 |
| 策略协议 `select(snapshot) → BuyIntent`；注册表 1 条基线策略 | ✅ 已实现 | `Strategy` / `Ma20VolumeBreakout`（`backend/app/strategy/domain/backtest.py`）；`STRATEGIES = {"ma20_volume_breakout": Ma20VolumeBreakout}`（`backend/scripts/backtest_baseline.py`） |
| 执行：T+1 开盘买、T+2 开盘卖；T+1 开盘涨停/停牌跳过；费用按 `calc_fee` | ✅ 已实现 | `_execute`（`application/backtest.py`）、`simulate_trade`（`domain/backtest.py`） |
| 绩效：笔数 / 胜率 / 均值 / 中位数 / 复利累计 / 最大回撤 / 等权基准 | ✅ 已实现 | `BacktestReport.summary()`（`domain/backtest.py`） |
| 与实盘共用撮合 / 风控 / 账务（同链路） | ❌ 未实现 | 策略回测不 import `app/trading/*`；贴板排队回放只复用 `trading.domain.matching.plan_order_fills` / `domain.models`，不经过订单/风控/账务 |
| 策略回测接五档撮合、滑点、成交量占比 | ❌ 未实现 | 执行价只取 `kline_daily.open`（`_load_opens`），不读盘口 |
| 贴板排队 / 封单模型回放（撮合侧只读回测） | ✅ 已有脚本 | `backend/scripts/backtest_limit_queue.py`：读 `quote_book` 30 秒快照 + `quote_tick`，复用 `plan_order_fills` 跑 `let_ratio=0/0.5/1.0`；**不产生策略收益**，数据局限见 §三 |
| 输入 Role（mandate）+ Playbook（`sizing_pct` / `stop_loss_pct` / `take_profit_pct` / `entry_window` / `exit`） | ❌ 未实现 | `replay_strategy(data, strategy, *, notional)`；策略与回测模块不读这些字段 |
| 整手 / 板块白名单 / 可用资金 / mandate / 自设规则校验 | ❌ 未实现 | `simulate_trade` 用 `notional ÷ 买价` 得**小数股**；不调 `validate_buy_qty` / `check_mandate` / `evaluate_rules` |
| 年化 / 夏普 / 信息比率 / 盈亏比 / 爆仓率 / 样本内外 | ❌ 未实现 | `summary()` 无这些键（§五） |
| 复权价回测与除权修正 | ❌ 未实现 | `Bar` 是**不复权原价**；窗口内 `adj_close` / `hfq_close` 100% NULL（见 baseline §零） |
| 数据覆盖率 preflight | ❌ 未实现 | 缺失类只有 `zt_pool` / `emotion_daily` 逐日写 gap（量能异常另写独立 gap）；`sector_daily` / universe / 执行价缺失不记 gap |

**业界分层对照**（说明目标职责怎么分，不代表都已落地）：

| 业界层 | 目标落地 | 现状 |
|---|---|---|
| DataFeed | `marketdata` 采集落库 | ✅ `kline_daily` / `zt_pool` / `emotion_daily` / `sector_daily` 只读消费 |
| Engine | `trading-engine` 撮合 + `account-ledger` 账务 | ❌ 固定开盘价结算，不接实盘引擎 |
| Strategy | agent 的 `Plan` / `Playbook` | ⚠️ 只有 `Strategy.select` 协议 + 1 条基线策略；Plan/Playbook 未接 |
| Analyzer | 回测评估指标 | ⚠️ 基础统计已实现；年化/夏普/盈亏比/爆仓率未实现 |

## 一、核心原则

1. **防未来函数（已实现，生命线）**：任何时点只能看到 `<= as_of` 的数据。当前实现有四道闸：
   SQL 上界、`MarketSnapshot.__post_init__` 拒绝未来 bar、`MarketReplay._validate` 拒绝未来/非交易日、
   `Strategy.select` 只接快照（拿不到执行价）。测试钉在 `backend/tests/test_strategy_backtest.py`（29 条）。
2. **可重放（部分实现）**：给定信号日 T，能重建 T 日快照（日线 + 名称/上市位置 + 涨停池/情绪/板块）。
   但**不是**从 raw 全量重建「agent 当时看到的全部数据」：raw 镜像、逐时点盘口、竞价虚拟撮合都未接。
3. **诚实标注模拟边界（已实现）**：当前执行模型的简化逐条写在 §三 与 §九，不许把回测成交当真实成交。
4. **同链路（目标，❌ 未实现）**：落地时回测执行必须复用实盘的
   `check_price` / `calc_fee` / `lot_rule` / `check_mandate` / `evaluate_rules` 等前置约束，
   并补「回测 vs 实盘」对拍测试（[testing](testing.md) §四）。完成前，回测结果**不能**与实盘结果比较。

## 二、数据重放（当前实现）

| 数据 | 当前来源 | 当前口径 |
|---|---|---|
| 日线 bars | `kline_daily`（**不复权原价**） | 每票取严格 ≤ T 的最后 `--history`（默认 30）根 |
| 交易日历 | `index_kline` 的 distinct `trade_date` | 非交易日 / 晚于行情最后一天直接报错 |
| 证券名称 / ST | `securities` **当前快照** | 用于 ST 判定与涨停价；**不是 as-of 历史状态**（已知偏差，§九） |
| 上市位置 | `securities.listed_date`（为空用日线首日兜底） | 只装上市头 5 个交易日的票（无涨跌幅判定用） |
| 涨停池 | `zt_pool` | T 日 15:05 后最终口径；缺数据写 `gaps` |
| 情绪 | `emotion_daily` | T 日收盘后计算；缺数据写 `gaps` |
| 板块 | `sector_daily`（`kind='industry'`） | 按成交额份额取前 10；**缺失不写 gap**（已知缺口，§九） |
| 执行价 | `kline_daily.open`，单独存 `ReplayData.opens` | **不进快照**，策略返回后才查 |

目标设计（❌ 未实现）：raw 盘口/五档逐时点重放、集合竞价虚拟撮合、按入库时点重放板块/资讯
（未来函数清单见 §七）。

## 三、撮合 / 风控 / 账务重放

**现状（✅ 已实现，策略侧只有这一条链路）：**

- 信号在 T 日收盘产生；**T+1 开盘价买入、T+2 开盘价卖出**，持有期固定，不读 `exit` 规则。
- 买不进就**跳过**（记入 `skips`，不计入统计）：T+1/T+2 无行情（停牌）、成交价非正、
  T+1 开盘价达到涨停价（按 T 收盘算涨停价，一字板/开盘涨停买不进）、
  窗口末端没有 T+1/T+2 交易日无法结算（`窗口末端无 T+1/T+2 交易日，无法结算`）。
- 每笔按名义本金 `notional`（默认 10 万元）÷ 买入价得到股数——**允许小数股，不校验整手**
  （`simulate_trade`，`domain/backtest.py`）。
- 只扣费用：`calc_fee`（佣金万 2.5 最低 5 元 + 卖出印花税 0.05% + 过户费双边 0.001%）。
- **不校验**：板块白名单、可用资金、mandate（单票/总仓/日损/笔数）、agent 自设规则
  （`no_buy_after_limit_up` / `forbid_board_buy` / `stop_loss` / `max_orders_per_day` /
  `min_order_amount` / `buy_time_window` / `min_sell_amount` 等；回测重放不套交易规则闸门）。
- **不经过**：`trading` 的 `place_order` / matcher / 风控 / 账务；不建账户、不落表、不记审计。
- **不模拟**：五档逐档吃单、滑点、成交量占比、涨停排队/封单、跌停卖不出（T+2 跌停仍按开盘价卖）、
  T+2 停牌延后卖出（整笔剔除）。

**另一条可运行链路（撮合侧只读回放）：** `backend/scripts/backtest_limit_queue.py` 从 `quote_book`
挑「五档贴板」连续快照段，用实盘 `trading.domain.matching.plan_order_fills`（撮合计划）+
`QueueState` 按 `let_ratio=0/0.5/1.0` 三口径推进队列（`quote_tick.volume` 差分推断区间成交），
输出成交率与耗时。它**共用**撮合计划函数，但**不经过**订单状态机 / 风控 / 账务，也不产生策略
收益曲线；数据局限按脚本 docstring：30 秒快照（队列精度到快照级）、只覆盖 `quote_book` 采集
范围内的票、成交价直接取封板价（无滑点/盘口深度）、累计成交量缺失时整段跳过。

**目标设计（❌ 未实现）：**

- 撮合用历史五档快照逐档吃单，与实盘 matcher 同逻辑（[trading-engine](trading-engine.md)）。
- 涨跌停精确计算、价格笼子、申报单位、T+1、费用全佣口径、整手，全部按
  [trading-rules-reference](trading-rules-reference.md) 执行，**不在回测里放宽**。
- 风控四道关（下单前置 → 撮合复检 → 盘中监控 → 熔断置位）与 [risk-control](risk-control.md) 的限额/熔断生效。
- 账务复式记账、T+1 roll、对账不变量照走（[account-ledger](account-ledger.md)）。

## 四、回测模式

**现状（✅ 已实现）：**

- 输入 = 历史信号区间 + **策略实例**（`--strategy`，注册表只有 `ma20_volume_breakout`）+ 名义本金；
- 输出 = 逐笔成交 + 每日组合收益 + 汇总统计 + `skips` / `gaps`；
- **不读** Role（mandate）与 Playbook，**不读** `sizing_pct` / `stop_loss_pct` / `take_profit_pct` /
  `entry_window` / `exit`——这些字段只存在于角色/打法模板与 AI 提示词，回测执行路径一处未读。

**目标设计（❌ 未实现）：**

- 回测输入 = Role（mandate 授权）+ Playbook（打法参数）+ 历史数据区间；
- 任意 Playbook（[agent-cycle-and-arena](agent-cycle-and-arena.md) 的 8 打法）都可回测，
  重放「Plan 触发 → 下单 → 撮合 → 风控 → 账务」整条链路；
- 打法是数据不是代码，引擎不关心具体打法。

## 五、评估指标

**已实现（`BacktestReport.summary()` 的实际键）：**

| 指标 | 当前口径 |
|---|---|
| 笔数 / 胜率 | 胜率按**扣费后**单笔净收益 > 0 计 |
| 平均 / 中位数净收益 | 单笔 = 卖出开盘价 ÷ 买入开盘价 − 1，扣 `calc_fee` |
| 累计收益 | 当日各笔**等权平均**为组合日收益，逐日复利 |
| 最大回撤 | 组合净值峰到谷，负数 |
| 等权基准 | 全市场当日 T+1 开 → T+2 开等权平均，**未扣费**；包含策略买不进的一字板票，但剔除 T+2 无开盘价（停牌/退市）的票——基准侧也有幸存者偏差 |
| 日均超额 | 策略**每笔**净收益均值 − 基准**每日**收益均值（量纲不同，仅作参考） |
| `skips` / `gaps` | 跳过原因计数 / 数据缺口说明 |

**未实现（❌）：** 年化收益、夏普/信息比率、盈亏比（profit factor）、爆仓率、样本内外分段、
同日配对超额。当前报告里找不到这些数字，任何引用它们的结论都不成立。

## 六、防过拟合

- **已实现**：基线策略参数是公开常识值，不在样本上调参；报告的 `params` 原样记录策略参数。
- **未实现（❌）**：样本内外划分、walk-forward（滚动前推）、多策略并行与组合层归因、
  比赛期 agent 记忆冻结（`v2-blueprint.md` §6.9）。

## 七、未来函数清单（★ 规则，当前实现只覆盖日线部分）

以下每个「当日数据」都有严格时点，回测里用错 = 未来函数，直接导致回测失真：

| 数据 | 错误用法（未来函数） | 正确用法 |
|---|---|---|
| 涨停池 | 用当日 15:05 版回测盘中 10:00 的决策 | 盘前/盘中用**昨日最终版**，15:05 后才用当日版 |
| 龙虎榜 | 用当日版回测盘中决策 | 当日版落库前用**昨日版** |
| 竞价数据 | 用 09:25 后的确定价回测 09:20 的决策 | 09:20 只能看到**可撤单的虚拟撮合**，09:25 才确定 |
| 收盘价 | 用当日收盘价回测盘中决策 | 盘中只能用**截至当时的最新成交** |
| 财务/公告 | 用公告日后的数据回测公告前 | 严格按公告发布时间 as_of |

> 铁律：**回测代码里每读一个数据，都要过一遍「这个数据在这个 as_of 能拿到吗」**。拿不到就是未来函数，回测结果作废。

当前基线策略只消费 ≤ T 的日线与当前名称/上市位置（名称/ST 的历史 as-of 缺口见 §九）；
`zt_pool` / `emotion_daily` / `sector_daily` 虽按 T 日最终口径装入快照，基线策略并不读取。

## 八、与复盘 / 审计共用链路

- **目标（❌ 未实现）**：回测（历史区间）、复盘（今日重放）、审计（`audit_log` 回放 agent 每次决策）
  共用同一条重放链路。
- **现状**：策略回测有自己的快照构造（§二）；盘后复盘走两条独立路径——① 平台 15:45 定时任务
  （日终权益快照 15:40 落定后）投递 `schedule.trading_review`，成绩包由 `TradingReviewPort`
  对实盘成交/权益/持仓只读聚合产生；② `schedule.reflect`（15:10）只是 agent 自排的复盘时点，
  payload 无成绩。两者都**不经过**回测重放链路；`audit_log` 回放未实现。

## 九、结果边界与统一缺口清单（必读）

### 9.1 回测结果不代表实盘可成交收益

当前**策略回测**不校验任何账户级/规则级约束，因此它给出的收益不是「实盘能拿到的收益」：

- **不校验整手**（科创板 200 股起、主板 100 股整数倍）、**板块白名单**（实盘默认只允许主板）、
  **可用资金**、**mandate**（单票 20%、总仓 60%（角色开户模板）/ 100%（账户默认）、每日 5 笔（账户默认；角色开户模板默认 8 笔））、
  **agent 自设规则**——回测可以买创业板/科创板/北交所（实盘默认账户 `allowed_boards={main}` 直接拒单）、
  可以按小数股下单（实盘整手校验直接拒单）；单票/总仓/每日笔数是否超限取决于账户权益与名义本金，
  回测不判断。
- **成交假设乐观**：按开盘价全额成交，无滑点、无成交量占比、无五档排队；T+1 开盘涨停的票直接跳过
  （不模拟开板后成交）。卖出永远假设 T+2 开盘可成交：T+2 停牌会把整笔从统计中剔除（相当于假设没买过），
  T+2 跌停也照开盘价卖出——两者都会低估尾部风险。
- **价格不复权**：除权除息日会出现假跌破/假突破，分红送转被当成亏损；`adj_*` / `hfq_*` 当前不可用。
- **涨跌停与费用口径不随历史日期变化**：创业板恒 20%（2020-08-24 前实际为 10%）、
  沪深主板 ST 恒 10%（2026-07-06 前为 5%）、印花税恒 0.05%（2023-08-28 前为 0.1%）、
  过户费恒 0.001%（2022-04-29 前为 0.002%）——回测 2020 年以前的窗口时这些规则都是错的
  （见 [trading-rules-reference](trading-rules-reference.md) §2 / §6）。
- **名称 / ST 用当前快照回放历史**：2026 年才戴帽的票会被当作 ST 剔除，当时是 ST、现在摘帽的票
  会按正常票参与（名称 lookahead）。

结论：当前**策略回测**只能证明「管道连通」和「在同一执行假设下做相对比较」；**不能当作实盘收益预期，
也不能与实盘成交对齐**。

### 9.2 统一缺口清单（与 [backtest-baseline](backtest-baseline.md) §八 是同一份，不维护两套）

1. 策略回测接五档撮合、滑点、成交量占比（撮合侧贴板排队/封单已有只读回放 `backtest_limit_queue.py`，但策略回测未消费其结果）；
2. 除权修正（等 `adj_*` 列回补完整后接上复权价）；
3. 组合层：仓位 / 资金曲线 / 多策略并行 / 样本外分段；
4. 回测与实盘同链路的对拍：规则是同一份 `shared/kernel` 代码 + 黄金值单测，不是两套实现对拍；撮合侧只有 `backtest_limit_queue.py` 的排队模型只读回放，没有「回测 vs 实盘成交」对拍；
5. 接入 MCP 工具与前端页面（当前只有脚本）；
6. Role（mandate）+ Playbook（`sizing_pct` / `stop_loss_pct` / `take_profit_pct` / `entry_window` / `exit`）
   作为回测输入，任意 Playbook 可回测；
7. 整手 / 板块白名单 / 可用资金 / mandate / 自设规则校验；
8. 年化 / 夏普 / 盈亏比 / 爆仓率 / 样本内外指标；
9. 数据覆盖率 preflight；`sector_daily` / universe / 执行价缺失也写 gap；
10. 历史 as-of 证券主数据（名称 / ST / 上市状态）与按日期生效的涨跌停、费用规则。
11. 量能异常检测盲区：基线取前 5 个交易日 VWAP 中位数，连续 ≥4 天同向异常会污染基线导致当天漏检（审计 P2-5）；当前未修，长窗口回测需另加长基线/横截面校验。
