---
title: 盘中回放与同链路日内回测
aliases: [Intraday Replay, 盘中回放, 日内回测, 同链路回测, 分时回测]
status: draft
updated: 2026-12-25
tags: [doc/reference, domain/analysis, domain/trading]
code_anchor: [backend/app/analysis/domain/intraday_replay.py, backend/app/analysis/application/run_intraday_replay.py, backend/app/analysis/infrastructure/intraday_replay_repository.py, backend/app/analysis/api/routes.py, backend/app/agent/api/mcp_server.py, backend/tests/test_intraday_replay.py]
---

# 盘中回放与同链路日内回测（analysis，只读）

> 回答一类日线回测回答不了的问题：**一套日内打法（打板排队、低吸、做 T、止损止盈）放在真实的
> 3 秒 tick + 五档盘口节奏里，能不能成交、成交价多少、费用滑点多少、什么时候被拒单、结果是否
> 只是样本不够的噪声。**
> 输入 = 已落库的 `quote_tick` + `quote_book`（缺 tick 的票-日回退 `kline_minute` 仅价格）+
> 日线前收/证券信息 + 策略（声明式参数 / 选股条件 / 打法模板）；输出 = 逐日权益、平仓明细、成交/拒单、
> 指标、按板块/时段/市场阶段拆分、缺失占比与样本告警。
>
> 接口：`POST /api/v1/analysis/intraday-replay`（公开只读）与 MCP 工具 `intraday_replay`。
> **只读**：只发 SELECT，不写任何表、不碰真实账户、不自动下单、不触发交易，不改撮合/风控/资金规则。
> 与 [screen-backtest](screen-backtest.md)（只做 T+N 横截面统计、不模拟资金撮合）和
> [backtest-engine](backtest-engine.md)（日线 T+1/T+2 固定策略、不读盘口）是三件事。

## 1. 定位与边界

| 能力 | 本项（intraday_replay） | screen_backtest | backtest_baseline |
|---|---|---|---|
| 成交时点 | 事件时间帧上按盘口撮合 | T+1 开盘 / T+N 收盘 | T+1 开盘 / T+2 开盘 |
| 盘口/五档 | 读 `quote_tick`/`quote_book`，五档加权价 + 滑点 | 不读 | 不读 |
| 资金/持仓/T+1 | 模拟（现金、冻结、持仓、T+1 可卖） | 不模拟（收益率统计） | 不模拟（固定 notional） |
| 拒单口径 | 镜像 `orders.py` 闸门（涨跌停/笼子/整手/资金/mandate） | 只排除涨停开盘等 | 跳过涨停 |
| 费用 | `calc_fee` / `fee_delta`（万 2.5 最低 5 + 卖印花 0.05% + 过户 0.001%） | 不扣 | 扣费用 |
| 贴板排队 | 复用 `plan_order_fills` + `QueueState` | 无 | 无 |

**明确不支持（已知缺口，见 §7）**：融资融券、盘前竞价撮合（09:15–09:25 只允许挂单不撮合）、
盘后固定价、撤单意图（除日终自动过期）、分红送转除权（用不复权日线前收）、真实盘口 downsampling
之外的盘中事件（如板块异动）、自动下单、跨日持仓的隔夜跳空风控脚本、龙虎榜/情绪表的盘内取值。

## 2. 数据源与粒度

- **tick 帧**：`quote_tick(code, ts, price, change_pct, volume, source, ingested_at)` 与
  `quote_book(code, ts, ask1..5_price/vol, bid1..5_price/vol)` 按 `(code, ts)` 合并为 `ReplayFrame`；
  `volume` 是累计成交量，供贴板排队推进用；`ts` 是事件时间（`as_of`），`ingested_at` 原样带入。
  时间窗为交易日 `[09:00, 15:10)`（东八区）。
- **前收**：`kline_daily` 中该日之前最近一个交易日的 `close`（停牌自然回溯到最后一个成交日，**不设回溯窗口**——长停牌数月也取到最后成交日；按代码 `LATERAL (SELECT close … WHERE code = 请求代码 AND trade_date < 当日 ORDER BY trade_date DESC LIMIT 1)`，每个代码一次 `kline_daily` 主键 `(code, trade_date)` 反向索引扫描，代价与停牌时长无关）。
- **证券信息**：`securities`（name 供 ST/涨跌停档、`is_st`、`listed_date`）。涨停价由
  `shared.kernel.trading_rules.limit_prices(prev_close, code, name)` 计算，与实盘同源。
- **回退**：某票-日**完全没有 tick 帧**且 `minute_fallback=True` 时，用 `kline_minute`（5 分钟线）
  的 `close` 作价格帧（`source="kline_minute"`、`volume=None` 不喂贴板排队、**无盘口**）。
  无盘口意味着 `book.missing`、撮合不了——引擎不伪造五档，缺失显式记 gap。
- **粒度/来源标注**：`fact.input.granularity`、`sources`（帧 source 由 tick/book 原始 `source`
  拼成，如 `tencent+quote_book` / `quote_tick` / `quote_book` / `kline_minute`）、`symbols`、
  `frame_count`、`tick_count`、`book_count`；`data_quality` 给出 `with_frames/with_book/missing_*` 计数。
- **回放交易日历**：来自 `kline_daily` 的 distinct `trade_date`；区间内无交易日直接拒答
  `replay.no_trading_days`（422，不返回一份空结果冒充「没有收益」）。
- **不复权**：回放按原始价与原始前收计算涨跌停/收益；不复用前复权列（分钟/tick 无复权口径）。

## 3. 无未来函数（硬约束）

1. **事件时间与决策时间分离**：引擎按 `(ts, code)` 顺序消费帧；某时刻的决策上下文只包含
   `ts <= decision_time - decision_lag_seconds` 的帧（`decision_lag_seconds` 默认 0）。
2. **决策只看已到的帧**：`DecisionContext` 提供 `latest/ quotes（带 ts、traded_date、prev_close）/
   positions/cash/first_prices`，策略拿不到之后的帧；策略在 `on_time` 里只产生 `OrderIntent`
   （或显式信号），引擎随后才按**当前时刻已知**的盘口/报价执行闸门与撮合。
3. **日线前收**只取 `trade_date < 当日` 的最后收盘，绝不用当日收盘；`kind=screen` 的信号日 T
   是 action day（回放交易日）的**前一个交易日**（可早于 `start_date`，属已收盘的已知历史），
   T 日收盘后选股、T+1 盘中交易，不用当日收盘选当日。
4. **测试保证**：把未来帧变异后，过去时点的拒单/成交/权益逐字节不变
   （`tests/test_intraday_replay.py::test_no_lookahead_mutating_future_frames_does_not_change_past_orders`），
   决策上下文只含 `ts <= decision_time` 的帧。
5. **行情新鲜度**：盘口年龄 > `max_book_age_seconds`（默认 10s）不撮（`book_gap` → `book.stale` /
   `book.no_trade_date` / `book.not_today`）；报价年龄 > `max_quote_age_seconds`（默认 60s）拒绝新单
   （`quote.stale`，排队阶段除外，与 `orders.py` 一致）。

## 4. 撮合与拒单（与模拟盘同口径）

直接复用 `trading.domain` 纯函数，不复制公式：`plan_order_fills`/`QueueState`/`fee_delta`/`book_gap`、
`calc_fee`/`validate_buy_qty`/`validate_sell_qty`/`limit_prices`、`effective_band`/`check_price`、
`check_mandate`/`equity_snapshot`、`check_account_rules`、`order_window`。

**下单闸门顺序**（镜像 `trading/application/orders.py`）：时段可挂 → 证券存在 → 报价/前收存在
（`quote.missing` / `quote.no_prev_close`）→ 价格（显式 `limit_price` 或最新价 ± `price_offset_bps`，
夹在涨跌停内）→ 报价过期/跨日（`quote.stale`）→ 数量（BUY：`equity × sizing_pct%` 向下按手取整，
资金不足逐手下调，不足 1 手 `risk.insufficient_cash` / `replay.qty_too_small`；SELL：默认可卖
`qty_available - frozen_qty`，超卖/T+1 未解禁 `risk.insufficient_position` 并计 `t1_blocks`；
`validate_*_qty` 失败 `risk.bad_qty`）→ 价格笼子（`risk.price_out_of_cage`，科创/创业 ±2%）→
BUY 账户规则 `check_account_rules`（默认只允许主板，与真实账户 fail-closed 一致）与 `check_mandate`
（单票 20% / 总仓 100% / 日亏 3% / 日笔数 5；未定价持仓 `risk.mandate.equity_unpriced`；权益 ≤0
`risk.mandate.equity_invalid`）→ `max_orders`（`replay.max_orders`）→ 入队冻结（BUY 冻
`amount + est_fee`，SELL 冻股数）。拒单记录全量 `rejection_counts` + 前 500 条明细。

**撮合**：只在 `order_window.can_match` 的连续竞价帧触发（竞价/午休/收盘集合竞价不撮）；调
`plan_order_fills`：五档吃单（限价是拦截线，成交价 = 各档加权均价，`benchmark` 为盘口最优价，
记 `slippage_bps`、`slippage_cost`）；贴板排队（买价 ≥ 涨停且卖盘空 / 卖价 ≤ 跌停且买盘空）：
首次贴板 `queue_ahead = 封单量` 不成交，按 `volume` 累计量推进 + `let_ratio` 让位比例消耗队列，
队列清空且成交量前进才以板价成交；封死不动记 `book.limit_up_queued` / `book.limit_down_queued`；
涨跌停外价格记 `book.limit_up` / `book.limit_down`；缺档位记 `book.empty_asks` / `book.empty_bids`。

**结算**：逐笔 `fee_delta`；BUY `cash -= amount + fee.total`，解冻差额
`frozen_target(filled) - frozen_target(filled + qty)`，持仓成本
`(旧成本×旧数量 + amount + fee.total) / 新数量`（4 位小数）；SELL `cash += amount - fee.total`，
扣 `qty_total/qty_available/frozen_qty`，清仓归零成本；全部成交 `FILLED`；日终（15:00）在途单
`EXPIRED` 并解冻。**T+1**：当日买入次日开盘前才解冻 `qty_available`。日终持仓按当日最后价盯市，
无价计入 `unpriced_codes` 不估值。

### 4.1 与模拟盘（真实链路）的口径差异

同源部分：撮合/费用/涨跌停/整手/笼子/mandate/账户规则/时段全部直接调用 `trading.domain` 与
`shared.kernel` 的同一份纯函数，`plan_order_fills` 的黄金值对照见
`tests/test_intraday_replay.py::test_engine_fills_match_plan_order_fills_directly`。差异逐条列明：

| 维度 | 回放引擎 | 模拟盘（真实链路） | 原因 / 影响 |
|---|---|---|---|
| 侧效应 | 内存态，不落库、不写审计、不写 `oms_*`、不发事件/通知 | 写订单/成交/账本/持仓并落审计与事件 | 本项只读、不自动下单 |
| 结算实现 | 引擎 `_settle` 逐行镜像 `settle_fills`（含 `fee_delta`、望远镜解冻、4 位成本价、按比例摊销买入费） | `settle_fills` 操作 ORM 实体与仓储 | 领域层不能 import infrastructure，因此同口径镜像并由黄金值测试锁定；协议不一致时以 `settle_fills` 为准 |
| 撮合节拍 | 每个决策时点一次：先用**上一时点已应用**的帧盘口撮合，再应用本时点帧，再决策；t 时点下的单最早在下一时点成交 | Matcher 每 3 秒扫一次队列；下单入队后由扫描撮合 | 回放无墙钟等待，用「下一决策时点 = 下一帧/下一次 on_time」表示下一可用撮合时点；比真实慢一拍时不会用信号同刻盘口成交 |
| 概率成交 | `fill_probability=None`（确定性的纯队列推进） | 默认 `match_fill_probability_enabled=True` 时贴板可叠加 bernoulli 抽样 | 回放要求同输入结果逐字节一致；概率抽样可由后续版本按 `order_key+book.ts` 稳定抽样开启 |
| 贴板 let_ratio / queue_enabled | 由请求 `config.let_ratio` / `queue_enabled` 控制，默认 0.0 / true | 全局 `settings.match_limit_up_let_ratio=0.0` / `match_queue_enabled=True` | 默认一致；回放允许按参数扫描 |
| 撤单 | 不支持盘中撤单，仅日终 15:00 过期解冻 | 支持 `CancelOrder` | 已知缺口（§7） |
| 集合竞价 | 不模拟竞价撮合；竞价时段只挂不撮（`order_window` 同口径） | 真实链路同规则由 matcher 处理 | 已知缺口（§7） |
| `orders_today` | 当日所有已受理委托（含未成/过期） | `count_orders_since(当日 0 点)` 同口径 | 一致 |
| 滑点口径 | 逐笔 `slippage_bps` 用原始成交价相对 `book.mid`；`slippage_bps_avg` 按量加权，`slippage_cost=Σ(成交价−mid)×qty×方向` | `MatchPlan.slippage` 用 2 位小数均价相对 `book.mid`，且滑点不入库（`NON_SKIP_GAPS` 忽略） | 引擎逐笔更细，与 `MatchPlan.slippage` 只差分位舍入（单测样例 12.5063 vs 15.0075 bps） |
| 复权 | 不复权，前收取 `kline_daily.close` | 实盘同样按原价 | 除权日跳空会直接计入收益 |
| 买入缺省数量 | `equity × sizing_pct%` 按委托价（含 `price_offset_bps` 上浮）算手数，再按可用资金逐手下调 | 真实下单由 agent 显式给 `qty`，资金/整手同闸门 | 上浮报价时回放股数相应减少 |
| 同日已卖不追买 | 自动规则把当日已卖出的代码并入占用（`sold_today`），当天不再买回 | 真实链路无此规则（agent 自主决定） | 防止止损成交后同刻自动回补造成重复单 |

## 5. 策略接口（三种输入，同一引擎）

- **`kind=declarative`**：`params` 自动规则（`sizing_pct`、`stop_loss_pct`、`take_profit_pct`、
  `entry_start/entry_end/exit_time`、`trigger=none|pullback|breakout` + `trigger_pct`、
  `price_offset_bps`、`max_positions`、`auto_rules`），或显式 `signals[]`（≤200 条；给了 signals
  则 `synthetic=true`、不跑自动规则，适合固定 fixture 验证，不伪造长期绩效）。`codes` 为扫描池。
- **`kind=screen`**：`screen:{where, order_by, limit, codes}` 复用 `screen_backtest` 的条件 DSL
  （`parse_backtest_request` + `evaluate` + `sort_items`），每个信号日 T 收盘后筛出命中，在
  **下一交易日**盘中按 `params` 交易；信号日缺数据按 `screen.*` 报错不跳过；无命中共
  `screen.no_candidates`。
- **`kind=playbook`**：`playbook_key`（`playbook` 表 active 最新版本）或内联 `template`；
  映射 `sizing_pct`/`stop_loss_pct`(取绝对值)/`take_profit_pct`/`entry_window`/`exit`/`trigger`/
  `trigger_pct`/`price_offset_bps`/`max_positions`；`mode` 忽略，其余无法解释的键记
  `unsupported_template_keys` 并告警 `playbook.unsupported_template_keys`；显式 `params` 覆盖模板值。
  **边界**：从 `playbook` 表按 `table()` 投影只读 `key/template/status/version`，不 import
  strategy 域 ORM；当前只读 `playbook` 表**当前 active 的最新 version**（migration 后
  `playbook` 当前版本仍在，`playbook_version` 历史表由 item 634 维护）；按指定版本/历史版本
  回放（接入 `playbook_version`）留作后续。字段/版本模型若变化，只需在
  `application/run_intraday_replay.py` 的映射处适配，领域引擎不硬耦合。
- **自动规则细节**：入场窗口 `[entry_start, entry_end]` 内、候选池未持有且无在途买单（含当日
  已卖出的票，见 §4.1）时按 `max_positions` 限额入场；退出仅在 `sellable_qty > 0`（T+1 解锁后）
  时检查，顺序为止损 → 止盈 → `exit_time` 时间退出；止损卖单用最新价作限价，需要用
  `price_offset_bps` 下浮到买一才保证成交（否则会按限价拦截 `book.no_fill_in_limit`，与实盘同口径）。

## 6. 结果、指标与告警

- **逐日 `daily[]`**：`trade_date/regime/start_equity/end_equity/return_pct/cash/position_value/
  exposure_ratio/unpriced_codes/fills/buys/sells/orders_submitted/orders_filled/orders_expired/
  rejections/fees/realized_pnl/frames/codes_with_frames/codes_with_book`。
- **平仓 `closed_trades[]`**：`code/board/qty/entry_ts/exit_ts/entry_price/exit_price/entry_amount/
  exit_amount/pnl/return_pct/fees/holding_minutes/entry_reason/exit_reason/entry_session/entry_regime`
  （费用按买卖比例分摊计入每笔盈亏；`entry_price` 是**含买入费用的成本价**、4 位小数，
  `entry_amount = entry_price × qty`）。`fills[]`、`orders[]`、`rejections[]`、`gaps[]` 同样给摘要。
- **`summary`**：`total_return`、`max_drawdown`（日终权益序列含初始峰值）、`win_rate`（`pnl>0`）、
  `profit_loss_ratio`（`gross_profit/gross_loss`，无亏损或**无盈利单**都返回 null 不编造）、`expectancy`、
  `avg_return`、`fees_total`、`slippage_cost`、`slippage_bps_avg`（逐笔相对 `book.mid` 的原始价
  加权 bps，口径差异见 §4.1）、`turnover_ratio`（成交额/平均日权益）、`avg_exposure`、
  `flat_days`/`flat_day_ratio`、`fill_rate`、`rejections`/`rejection_counts`、`t1_blocks`（T+1 未解禁
  的卖单拒单数）、`missing_data_ratio`、`warnings[]`、`conclusion_allowed`/`conclusion_note`。
- **拆分 `metrics_by`**：`by_board`（主板/创业/科创/北交）、`by_session`（`open_0930_1000/am_1000_1130/
  pm_1300_1430/late_1430_1500`，按建仓成交时段）、`by_market_phase`（`config.market_regimes` 标签；
  未给时 `available=false, gap="market_phase_unavailable"`，不猜）。每组样本 <10 笔标
  `insufficient_sample=true` + `warning`，`min_samples=10`。
- **样本/覆盖围栏**（`warnings` + `conclusion_allowed`）：`synthetic_input`、`sample_insufficient`
  （有平仓但 <30 笔）、`no_trades`（一笔都没平，此时不再叠加 sample_insufficient）、
  `coverage_low`（缺帧/无盘口 >50%）、`coverage_partial`（>20%）、`history_short`（<5 个交易日）、
  `no_losses`（有盈无亏时盈亏比 null）、`open_positions_unvalued`、`market_phase_unavailable`、
  `playbook.unsupported_template_keys`、`screen.no_candidates`。`conclusion_allowed` 需同时满足
  非合成、平仓 ≥30 笔、覆盖缺失 ≤50%、交易日 ≥2 且无上述阻断告警；`conclusion_note` 写明原因——
  **不得把 1–2 笔或合成数据当结论**。
- **确定性**：`input.data_fingerprint` = 帧/盘口/参数/配置摘要的 sha256 前 16 位；相同输入重复
  运行结果逐字节一致。没有随机数（贴板 `fill_probability` 用 `order_key + book.ts` 的稳定抽样）。
- **可追溯**：`input` 回显 `source/snapshot_id/data_fingerprint/granularity/sources/ingested_at_range、
  config.engine_version="intraday-replay/1"`、`schema_version=1`；`as_of` = 所用数据最大
  `ingested_at`（无则末交易日 15:30），不是 `now()`。
- **摘要返回**：MCP/REST 返回给模型的 `fact` 中 `closed_trades/fills/orders/rejections` 各只给前 20 条
  + `*_total` + `truncated`，`gaps` 只给计数 + 前 20 条事件，不返回巨量逐笔 JSON。

## 7. 已知缺口与后续

- **竞价阶段**：09:15–09:25 只允许挂单（`order_window`），不模拟集合竞价撮合与竞价成交价。
- **撤单**：策略无法在盘中主动撤单（只有日终自动过期）；`on_time` 返回撤单意图待后续扩展。
- **复权**：不复权，除权除息日的跳空会直接计入收益（长区间回测需注意）。
- **分钟回退无盘口**：`kline_minute` 仅价格，不能撮合成交；只覆盖近 60 天部分股票池。
- **市场阶段标签**：需调用方在 `config.market_regimes` 给出，尚未自动接 `emotion_daily` 或 item 633
  的市场温度/特征快照；item 633 合入后可在 application 层加适配（不改变领域引擎接口）。
- **日笔数限制**：`orders_today` 含所有已受理委托（与真实 `check_mandate` 同口径），不区分撤单/成交。
- **滑点 bps 与 `MatchPlan.slippage` 的分位舍入差**：见 §4.1，不超过 1 个最小价位量级。
- **概率成交**：回放固定不抽样（确定性），与真实默认开启的贴板 `fill_probability` 存在口径差。
- **打法版本化回放**：`kind=playbook` 只读 `playbook` 表当前 active 的最新 version；按指定/历史版本
  （item 634 的 `playbook_version` 表）回放留作后续，可在 application 适配层扩展。
- **风险提示**：回放结论受样本、覆盖与数据采集范围（M1b 默认关闭、仅 3 秒采集范围票）限制，
  结果仅作研究参考，不构成交易建议。

## 8. 实现与测试

- 领域引擎：`backend/app/analysis/domain/intraday_replay.py`（纯领域，时间注入、无 IO、无框架依赖）。
- 用例：`backend/app/analysis/application/run_intraday_replay.py`（端口 `IntradayReplayMarketPort`、
  超时 `replay.timeout`、规模上限 `replay.too_large`、screen/playbook 适配、摘要裁剪）。
- 基础设施：`backend/app/analysis/infrastructure/intraday_replay_repository.py`（`SqlIntradayReplayMarket`，
  `table()` 投影只读，不 import 其它域 ORM）。
- 接口：`backend/app/analysis/api/routes.py`（`POST /api/v1/analysis/intraday-replay`，公开只读白名单）
  与 `backend/app/agent/api/mcp_server.py`（`intraday_replay`，只转 REST 不直连数据库）。
- 测试：
  - `backend/tests/test_intraday_replay.py`（领域）：确定性/指纹、无未来函数、盘口成交与滑点、
    费用 `fee_delta`、资金缩手、T+1、收盘过期解冻、涨停贴板排队、`book.missing`/`book.stale`/
    `quote.stale`/`quote.missing`/`price_out_of_cage`、板块与 mandate/max_orders 拒单、覆盖与样本告警、
    拆分与 `market_phase_unavailable`、参数上限与 playbook 模板映射、与 `plan_order_fills` 直调对照。
  - `backend/tests/test_intraday_replay_service.py`（应用契约，fake 端口）：declarative 端到端、
    screen 候选 T→T+1 映射与 `screen.no_candidates`、playbook 读取/未支持键/缺失 `NotFound`、
    `replay.too_large`、`replay.no_trading_days`、超时 `replay.timeout`、compact 截断、`as_of` 来源。
  - `backend/tests/test_intraday_replay_db.py`（隔离 schema 真库集成）：`SqlIntradayReplayMarket`
    表投影（tick+book 合并、盘口排序过滤、前收回溯（含长停牌 75 天）、分钟线回退、playbook 最新 active 版本）与
    `RunIntradayReplay` → SQL 适配器 → 引擎端到端（部分成交、限价拦截、过期、费用）。
