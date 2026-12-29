---
title: 选股回测与 T+N 前向收益
aliases: [Screen Backtest, 选股回测, 前向收益, 情绪分层回测]
status: stable
updated: 2026-12-21
tags: [doc/reference, domain/analysis]
code_anchor: [backend/app/analysis/domain/screen_backtest.py, backend/app/analysis/application/run_screen_backtest.py, backend/app/analysis/infrastructure/screen_backtest_repository.py, backend/app/analysis/api/routes.py, backend/app/agent/api/mcp_server.py, backend/tests/test_screen_backtest.py]
---

# 选股回测与 T+N 前向收益（analysis，只读）

> 回答 alpha 的一类问题：**一个选股条件（或条件组）在历史某段区间里，逐交易日命中多少只，
> 之后 T+3 / T+5 的收益怎样，在不同市场情绪下胜率是否不一样。**
> 输入 = 现有选股 DSL + `start_date`/`end_date` + 前瞻周期；输出 = 逐日命中与样本、汇总统计、
> T+N 前向收益指标、按当日市场情绪分层的胜率/平均/中位收益。
>
> 接口：`POST /api/v1/analysis/screen/backtest`（公开只读）与 MCP 工具 `screen_backtest`。
> **只读**：只发 SELECT，不写任何表、不下单、不触发交易，不新增迁移，不改采集。
> 与 [backtest-engine](backtest-engine.md) / [backtest-baseline](backtest-baseline.md) 的
> 固定策略快照回放是两件事：本页不模拟资金、仓位、撮合与费用，只做横截面统计回测。

## 1. 定位与边界

- **复用单日选股**：条件 DSL、字段目录、三值空值语义、排序与引擎版本（`data_version`）都来自
  `screen_query` 同一份实现（[design/stock-screener-design.md](design/stock-screener-design.md)）；
  不另造一套条件语法。
- **不逐日调 `screen_query`**：实测 `SqlScreenMarket.load()` 单日 1.8–3.1s，60 个信号日要 2–3 分钟；
  回测按块（20 个信号日）批量 SQL 取齐回看与前向窗口，算完即丢（§8）。
- **按日批量装载的字段**：P0 物理列 46 + P1 物化指标 30 + P1 截面排名 12 + 龙虎榜聚合 12 +
  板块聚合 6 + `limit_up_seal_60d` = **107 个**；`box_days_*` 的 `amp_cap` 覆写按信号日现算（§3）。
- **不是实盘预期**：收益是历史统计口径，不含滑点/手续费/整手/仓位约束，不能当实盘可成交收益。

## 2. 接口与请求

### 2.1 入口

| 入口 | 形状 |
|---|---|
| REST | `POST /api/v1/analysis/screen/backtest`，body 见 §2.2，返回 `{code,message,data:{fact,gap,evidence,as_of}}` |
| MCP | `screen_backtest`：`start_date`、`end_date` 必填，其余参数名同 body；只把非 `None` 的参数写进 POST body |

MCP 工具描述（`mcp_server.py`）与 `docs/mcp-tools.md` §三之九给出同一份参数、口径、返回与错误码；
错误走领域异常 → HTTP 422（超时 503）/ MCP `gap`。

### 2.2 请求字段

| 字段 | 类型 | 默认 | 约束 |
|---|---|---|---|
| `start_date` | `YYYY-MM-DD` | 必填 | 与 `end_date` 组成闭区间；`start_date <= end_date` |
| `end_date` | `YYYY-MM-DD` | 必填 | 自然日跨度 `(end - start).days <= 366`；区间内交易日（信号日）`<= 120` |
| `where` | DSL 节点 | 全市场 | 与 `screen_query.where` 同一套 DSL（`and`/`or`/`not` + `{field,op,value}` / `expr`）；缺省 = `{"and":[]}` 全命中 |
| `forward_days` | `int[]` | `[3,5]` | 1..5 个不同的整数，每个 ∈ `[2,20]`；去重升序。**不接受 N=1**（T+1 买入当日卖出违反 T+1 不可卖） |
| `include` | `str[]` | `[]` | 同 `screen_query.include`：样本明细额外带出的字段，不影响条件与统计 |
| `order_by` | `str \| {field,dir}[]` | `code` 升序 | 同 `screen_query.order_by`：只决定每日 `samples[]` / `sample_codes[]` 顺序，不影响统计 |
| `codes` | `str[]` | 不过滤 | 最多 500 只；`sh600519`/`600519.SH`/`600519` 归一化为 `600519`，去重排序；`[]` 等同不传 |
| `limit` | `int` | 20 | 返回的信号日数，∈ `[1,120]` |
| `offset` | `int` | 0 | ≥ 0，且 `offset + limit <= 6000` |
| `sample_limit` | `int` | 10 | 每日 `samples[]` 与 `sample_codes[]` 上限，∈ `[0,50]`（0 = 只要统计，不出样本明细） |

顶层**未知键直接报错**（`screen.backtest.unknown_key`）：`trade_date`、`group_by`、`page`、
`page_size` 等 `screen_query` 的参数不属于回测请求。请求常量在 `domain/screen_backtest.py` 顶部，
和本表一一对应。可选 `sector_kind`（`concept`/`industry`，默认 `concept`）、`sector_name`（锁定板块）
用于 `sector_*` 字段或锁定板块聚合范围（与 `screen_query` 同口径；历史日按当日及之前最近成分快照）。

## 3. 字段支持范围

`query_fields = 条件用到的字段 ∪ include ∪ order_by 字段`。每个字段的 `source_kind` 决定能否回测：

| source_kind | 数量 | 说明 | 回测 |
|---|---|---|---|
| `column` | 46 | P0 物理列（`kline_daily` / `fact_valuation` / `stock_flow` / `sector_member` / `securities` / `zt_pool` / `zb_pool` / `dt_pool`，含 `code`） | ✅ |
| `materialized` | 30 | P1 物化指标（`fact_indicator_daily`：`ma*`/`ema*`/`vol_*`/`change_pct_*d`/`up_from_low*`/`drawdown_from_high*`/`box_*`） | ✅ |
| `cross_section` | 12 | P1 截面排名（`rank_*` / `pct_rank_*`，6 个 base：`volume_ratio`/`vol_mult_20`/`change_pct_1d`/`turnover_rate`/`box_amp_20`/`float_cap`） | ✅（按日现算） |
| `lhb_agg` | 12 | `lhb_*` 龙虎榜聚合（T 日及之前已收盘交易日口径） | ✅ 按信号日批量装载 |
| `sector_agg` | 6 | `sector_*` 板块聚合（默认当日涨幅最高命中板块，可 `sector_kind/name` 锁定） | ✅ 按信号日批量装载 |
| `limit_up_history` | 1 | `limit_up_seal_60d`（T 日之前最近 60 个已结束交易日三态） | ✅ 按信号日批量评估 |

- 支持字段名清单：`SUPPORTED_FIELD_NAMES`（107）；不支持清单：`UNSUPPORTED_FIELD_NAMES`（0），
  请求里 `fact.fields_scope` 也原样列出。字段名、算子、单位以 `screen_fields` 为准
  （`ratio` 一律小数：`0.1` = 10%；`change_pct_1d` 是小数比例不是百分数）。
- `amp_cap` 覆写（`box_days_*` 非默认振幅上限）按信号日现算：装载回看窗口按 `max(window)+1` 扩展，
  行内生成 `override_key(field, amp_cap)`，与 `screen_query` 同一口径。
- 字段源表按需加载：`fact_indicator_daily` 只在用到物化字段或依赖它的截面排名
  （`vol_mult_20`/`box_amp_20`）时才查，且只取用到的那几列（`indicator_columns`）。
- `codes` 过滤时截面排名**只在池内**计算（池内第 1 名不是全市场第 1 名）；要全市场口径的
  `rank_*` 不要传 `codes`。每日 universe、排名与条件命中都只在这批池内股票上做。

## 4. 逐日执行口径（无未来函数）

对区间内每个 `kline_daily` 交易日历上的信号日 T（闭区间）：

1. **universe**：`securities.status = 'active'` 且（若传 `codes`）在池内的证券；停牌票也在 universe 里。
2. **行构造**：与 `screen_query` 同一份 `_build_row`——日线只取 `trade_date <= T` 的最近 6 根
   （`T-5..T`）；`close` 取当日 bar 收盘，停牌当日取最后一根 bar 收盘、当日价格类字段为 null；
   `change_pct_3d/5d` = `close / bars[idx-span].close - 1`；`turnover_rate`/`amplitude`/`gap_pct`
   由当日 bar 算；估值/资金流/涨停池/炸板池/跌停池/ST 历史区间/行业概念按 T 日取值；
   物化指标按 T 日 `fact_indicator_daily` 行；截面排名按当日 universe 行现算。
3. **未来函数闸**：T 日行构造、条件求值、情绪计数全部只用 ≤T 的数据；前向价格只在命中之后才去读，
   且只用 `T+1..T+max(forward_days)`（§5）。
4. **条件求值**：三值逻辑同 `screen_query`——字段为 `null`（停牌/当日无数据/该表当日没采）时任何
   算子都不命中（含 `not_in` 与 `not`）。`summary.missing_by_field` 统计各条件字段为 `null`
   的股票数（按信号日累加）；样本明细不重复列 `missing`——样本只含命中，命中行的条件字段必然非空，
   每条含 `code/name/board/is_st/close` + `include` 字段 + `forward`。
5. **每日可用性校验**：用到的字段按其源表检查当日是否有数据——
   - 整张表不存在，或当日全市场都没有行（如当日 `fact_valuation` 未采）→ `screen.field_unavailable`
     （detail 带 `trade_date`/`field`/`table`），不跳过该日冒充「没命中」；
   - 用到物化指标/`fact_indicator_daily` 依赖的截面排名，而当日物化未跑 → `indicator.not_ready`；
   - 当日部分股票有行、部分没有（部分覆盖）时，缺的股票该字段为 null 不命中，计入 `missing_by_field`
     ——与 `screen_query` 单日行为一致。
6. **排序与分页**：每日命中先按 `sort_items`（`order_by` 空值恒最后、同值 `code` 升序）排序；
   `days[]` 按 `offset`/`limit` 切信号日页（无命中的信号日也保留一条，`matched_count=0`）；
   每日只输出前 `sample_limit` 条 `samples` / `sample_codes`，超出时 `samples_truncated=true`。
   **分页与截断只影响 `days[]` 明细，`summary` 统计始终覆盖全区间全部命中**。
7. **只读**：整条链路只执行 SELECT，不开写事务、不写审计、不落表。

`summary.empty_reason`（区间整体无命中时）：

| 值 | 含义 |
|---|---|
| `universe.empty` | 全区间 `universe_evaluated_rows == 0`（如 `codes` 没有任何 active 证券） |
| `null` | 有命中 |
| `data.not_ready` | 没有任何条件叶子节点出现过非空值（条件字段全空） |
| `filter.too_strict` | 有数据但条件没命中任何股票 |

## 5. 前向收益口径（固定）

信号在 **T 日收盘后**（15:30 口径，15:05 涨停池最终版）：

- **入场**：T+1 开盘价（`open`）；**出场**：T+N 收盘价（`close`）。
- **T+1 / T+N 对齐**：按 `kline_daily` distinct `trade_date` 组成的交易日历做偏移，T+N = T 之后
  第 N 个交易日（周末/节假日顺延，自然日不算）。中间停牌不跳过——只要求 T+1 与 T+N 当日有日线；
  T+1 停牌买不进记 `entry_no_bar`，T+N 停牌卖不出记 `exit_no_bar`（不会顺延到复牌日）。
- **价格基准（复权）**：两端都有非空且 >0 的 `adj_open`（T+1）与 `adj_close`（T+N）→ 两端都用复权，
  `basis="adj"`；否则**两端统一**用不复权 `open`（T+1）/`close`（T+N），`basis="raw"`；
  绝不允许一端复权一端不复权。`price_basis{adj,raw}` 是 valid 样本的基准计数。
  库内 `adj_open/adj_close` 存在整段为 NULL 的窗口（本机 2026-12-21 只读探测：2026-11-07 及之前
  有值、2026-11-23 起全 NULL；`hfq_*` 到 2026-11-20），这些日期自然落到 `raw`，看 `price_basis` 就知道。
- **涨跌停判定**：用 `shared/kernel/trading_rules.limit_prices`（主板 10%、创业/科创 20%、
  北交 30%、ST 5%；新股无涨跌幅期按 `listed_date` 推算上市后交易日序号自动放开）：
  - 入场：`open(T+1) >= 涨停价(T+1)` → `entry_limit_up`（一字/涨停开盘买不进）；
  - 出场：`close(T+N) <= 跌停价(T+N)` → `exit_limit_down`（跌停收盘卖不出）；
  - 判涨停/跌停用的昨收 = **严格早于该日**的最后一根日线 `close`（停牌日无 bar 不参与），
    即 T 日收盘或更早（入场用 T 日收盘，出场用 T+N 之前最后一根）；不复权原价。
    跨除权除息日时原始昨收与交易所参考价可能不同，临界涨跌停判定是已知近似（§10）。
- **状态全集**（`fact.forward.unexecutable` 有中文解释）：

| status | 含义 | 归类 |
|---|---|---|
| `ok` | 正常算出收益 | valid |
| `pending` | 日历还没走到 T+1 或 T+N（区间末端/数据末端） | pending |
| `entry_no_bar` | T+1 无日线（停牌/未上市/无数据） | excluded |
| `entry_limit_up` | T+1 开盘价 ≥ 涨停价 | excluded |
| `exit_no_bar` | T+N 无日线 | excluded |
| `exit_limit_down` | T+N 收盘价 ≤ 跌停价 | excluded |
| `price_missing` | 开/收盘价或判涨跌停所需前收盘缺失或非正 | excluded |

- **恒等式**：`samples = valid + pending + excluded`；`excluded_by_reason` 列出 5 个 excluded 状态的计数；
  缺数据/停牌/涨跌停**绝不当 0 收益**。
- **收益与指标**：`return = exit_price / entry_price - 1`（小数，`0.05` = +5%，保留 6 位）；
  `win_rate = count(return > 0) / valid`（`return = 0` 不算胜）；`avg_return = mean(valid)`；
  `median_return = median(valid)`；`valid = 0` 时 `win_rate`/`avg_return`/`median_return` 都是 `null`。
- **费用/滑点/整手/仓位不模拟**；入场 T+1 开源价、出场 T+N 收盘价，N ≥ 2 保证卖出日至少是买入次日，
  符合 T+1 可卖约束，但仍是价格统计不是成交撮合。

## 6. 市场情绪分层

**不用 `emotion_daily.sentiment`**：本机只读探测（2026-12-21，52 行 2026-10-08..12-18）发现它与
涨停/炸板池计数明显对不上（如 2026-11-25 `zt_count=51` 标「冰点」、11-26 `zt_count=66` 标「高潮」、
10-08~10-15 三池还没数据就已写「冰点」、残留当前五档之外的「发酵」标签）。分层直接由
**当日池计数确定性复算**，阈值固定如下（代码常量 `SENTIMENT_RULE`，输出里也回显）：

- 输入：T 日全市场 `zt_pool` distinct `code` 数 `zt_count`、`zb_pool` distinct `code` 数 `zb_count`
  （**整块全市场查，不受 `codes` 影响**）；`dt_count` = T 日 `dt_pool` distinct `code` 数，只作透明指标不参与分桶。
- 规则（按顺序短路，整数精确比较，无浮点误差）：

| 优先级 | 条件 | 桶 |
|---|---|---|
| 1 | `zt_count < 40` | 冰点 |
| 2 | `zt_count >= 90` | 高潮 |
| 3 | 40 ≤ `zt_count` < 90 且 `zb_count / (zt_count + zb_count) >= 0.40` | 退潮 |
| 4 | 40 ≤ `zt_count` < 90 且 `zb_count / (zt_count + zb_count) < 0.30` | 修复 |
| 5 | 40 ≤ `zt_count` < 90 且 `0.30 <= zb_rate < 0.40` | 震荡 |
| — | 池数据没覆盖 T 日 | unknown |

- `zb_rate` 输出保留 4 位小数；分母 `zt_count + zb_count > 0` 恒成立（`zt_count >= 40`）。
- **覆盖判定**：`zt_pool` 与 `zb_pool` 表都在，且 T 日同时落在两表 `[min(trade_date), max(trade_date)]`
  内才认为覆盖；覆盖范围内某日无行按 0 只计（这两张池在覆盖期内每个交易日都有数据）。
  `dt_count` 仅在 `dt_pool` 存在且 T 日在其 `[min,max]` 内取当日计数，否则 `null`。
- **未覆盖 → `unknown`**：`sentiment_metrics` 的四个值全为 `null`（不把缺数据当 0、不猜）。
  历史很早、或池表还没开始采集的日期会落这里；输出 `sentiment.day_counts` 里能一眼看到。
- 参考分布（本机只读实测 2026-10-16..12-18 共 46 个交易日，2026-12-21）：冰点 7 / 退潮 7 /
  震荡 15 / 修复 10 / 高潮 7；同日 `emotion_daily.sentiment` 是另一套不可靠标签。
- 分层统计：`summary.by_forward.<N>.by_sentiment.<桶>` 与整体同结构（`samples/valid/pending/excluded/
  excluded_by_reason/win_rate/avg_return/median_return/price_basis`）；情绪桶取**信号日 T** 的桶。

## 7. 输出结构（`fact`）

```text
fact:
  range: {start_date, end_date, first_signal_date, last_signal_date, signal_days,
          universe_evaluated_rows, code_filter[归一化后的 codes 或 null]}
  query: {conditions[{index,field,op,value,text}], include[], order_by[[field,dir]...],
          used_fields[], query_fields[]}
  forward: {periods[], signal_timing, entry, exit, trading_calendar, price_basis,
            unexecutable{5 个 excluded 状态: 中文解释}, statistics（口径说明字符串）}
  sentiment: {rule, source, buckets[6], day_counts{bucket:n}, days_with_hits{bucket:n}}
  summary:
    signal_days_total, signal_days_with_hits, matched_total,
    missing_by_field{field: 条件字段为 null 的股票数（按信号日累加）},
    empty_reason,
    by_forward: {"3": {samples, valid, pending, excluded, excluded_by_reason{5},
                        win_rate, avg_return, median_return,
                        price_basis{adj, raw},
                        by_sentiment: {冰点|退潮|震荡|修复|高潮|unknown: {同上}}}, ...}
  days: [ {trade_date, sentiment, sentiment_metrics{zt_count,zb_count,dt_count,zb_rate},
           universe_count, matched_count, sample_codes[], samples_truncated,
           samples: [ {code, name, board, is_st, close, <include 字段...>,
                       forward: {"3": {status, return, basis, entry_date, exit_date}, ...}} ]} ]
  pagination: {page, page_size, total, total_pages}     # total = 信号日数；按信号日分页
  limits: {max_calendar_span_days, max_signal_days, max_matched_samples, min_forward_days,
           max_forward_days, max_forward_periods, max_codes, max_limit, max_offset_span,
           max_sample_limit, timeout_seconds}
  fields_scope: {supported_count:107, unsupported_count:0, supported_source_kinds[],
                 unsupported_fields[19]}
```

四段：`fact` 如上；`gap` 恒 `null`（失败直接报错误码，不返回半截结果）；`evidence` 说明数据源与口径；
`as_of` = 最后一个用于结算的数据日（最后一个信号日顺延 `max(forward_days)` 个交易日，不足取日历末日）
的 15:30（`combine_cn(day, KLINE_READY)`，**不用当前时刻冒充**）。收益/胜率/回撤口径均为小数，
保留 6 位；`days[].samples[].forward.<N>` 里的 `return` 在非 `ok` 状态时为 `null`。

## 8. 性能与实现分层

| 层 | 文件 | 职责 |
|---|---|---|
| domain | `backend/app/analysis/domain/screen_backtest.py` | 纯函数：请求校验（复用 `screen_dsl.parse`）、字段支持集/所需表/指标列、前向收益对齐与状态、情绪分桶、胜率/均值/中位统计、常量；零框架依赖 |
| application | `backend/app/analysis/application/run_screen_backtest.py` | `RunScreenBacktest`：解析请求 → 取交易日历 → 按 20 个信号日分块调端口 → 逐日求值/统计/分页 → 四段返回；`asyncio.timeout` 墙钟保护 |
| infrastructure | `backend/app/analysis/infrastructure/screen_backtest_repository.py` | `SqlScreenBacktestMarket(SqlScreenMarket)`：交易日历（distinct `kline_daily.trade_date`，进程实例内缓存）；每块一次 SQL 取齐回看 5 日 + 前向窗口的日线（含 `adj_open/adj_close`）、按日分组估值/资金流/物化指标、全市场池计数、ST 区间、行业/概念；复用父类 `_build_row` 与 `compute_cross_ranks`，无逐日逐股 N+1 |
| api | `backend/app/analysis/api/routes.py` | `POST /api/v1/analysis/screen/backtest`（公开只读）→ `RunScreenBacktest(SqlScreenBacktestMarket(session)).execute(query)` |
| agent | `backend/app/agent/api/mcp_server.py` | MCP 工具 `screen_backtest`（只转 REST，不直连数据库） |

- 分块大小 `SIGNAL_CHUNK_DAYS = 20`；每块日线窗口 = 块首信号日回看 5 个交易日 .. 块尾信号日顺延
  `max(forward_days)` 个交易日；块内按日切 6 根窗口调父类 `_build_row`，块算完即释放。
- 只查用到的东西：`fact_indicator_daily` 仅当需要指标时查且只选 `indicator_columns`；
  截面排名仅当用到 `rank_*`/`pct_rank_*` 时算；`fact_valuation`/`stock_flow` 仅当 query fields 用到。
- 整次查询上限 180s（`DEFAULT_TIMEOUT_SECONDS`，`asyncio.timeout`），超时抛 `ScreenBacktestTimeout`
  → HTTP 503 `screen.backtest.timeout`。
- 本机只读参考（2026-12-21 开发库，只读事务）：2026-12-09..12-11 3 个信号日 1.8s；
  20 个交易日约 10s；48 个交易日约 22.6s（120 日上限在 180s 保护内）。耗时随数据量、信号日数、
  是否用 P1 指标变化，不代表线上 SLA。

## 9. 限额与错误码

| 常量 | 值 | 超限错误码（HTTP 422） |
|---|---|---|
| 自然日跨度 | ≤ 366 | `screen.backtest.range_too_wide`（detail 带 `max_calendar_span_days`/`requested_calendar_days`） |
| 信号日数 | ≤ 120 | `screen.backtest.range_too_wide`（detail 带 `max_signal_days`/`signal_days`） |
| 命中样本总数 | ≤ 20000 | `screen.backtest.too_many_samples` |
| `forward_days` | 1..5 个，2..20 | `screen.backtest.invalid_forward_days` |
| `codes` | ≤ 500 | `screen.backtest.invalid_codes` |
| `limit` | 1..120 | `screen.backtest.limit_out_of_range` |
| `offset` | ≥0 且 offset+limit ≤ 6000 | `screen.backtest.offset_out_of_range` |
| `sample_limit` | 0..50 | `screen.backtest.sample_limit_out_of_range` |
| 墙钟超时 | 180s | `screen.backtest.timeout`（HTTP 503） |

> 注：`start_date > end_date`、日期格式非法报 `screen.backtest.date_range_invalid`；
> 时间跨度或交易日数超限均为 `screen.backtest.range_too_wide`（detail 说明是哪条边界）。

其他错误码：

| 错误码 | 触发 |
|---|---|
| `screen.backtest.unknown_key` | 顶层出现 §2.2 以外的键 |
| `screen.backtest.field_unsupported` | query field 的 `source_kind` 不在 `column/materialized/cross_section`（detail 列字段名） |
| `screen.backtest.no_trading_days` | 区间内没有任何交易日（或日历为空） |
| `screen.backtest.day_unavailable` | 装载层某信号日没返回数据（数据缺口） |
| `screen.field_unavailable` | 某信号日用到字段的源表整表/全日无数据（detail `trade_date`/`field`/`table`） |
| `indicator.not_ready` | 某信号日用到物化指标或依赖 `fact_indicator_daily` 的截面排名，当日物化没跑 |
| `screen.invalid_field` / `invalid_op` / `type_mismatch` / `condition.ambiguous` / `expr.invalid` / `where.too_large` | DSL 校验失败（复用 `screen_dsl`，detail 说明字段/算子/节点数） |

## 10. 已知限制与风险

- **生存者偏差**：universe 取当前 `securities.status='active'`，已退市/非 active 证券不会出现在历史日；
  历史回测天然偏向活下来的股票。
- **行业/概念是当前名单**：`sector_member ⋈ sector_meta` 取当前成分（与单日 `screen_query` 同口径），
  不是按信号日快照回溯；行业/概念成分变动会影响相关条件与板块字段。
- **复权列覆盖**：`adj_open`/`adj_close` 有整段 NULL 窗口（见 §5），这些日期用 `raw`；
  两端一有 adj 一没有时按 raw（不混用）。真实库近期 `adj_*` 停更后全部落 raw。
  另外 `screen_fields` 的复权口径仍与仓库数据字典一致（`adj_*` 前复权、`hfq_*` 后复权，只读原样使用）。
- **涨跌停判定的昨收**用严格早于该日的最后一根不复权 `close`；除权除息日交易所参考价是除权参考价，
  临界涨跌停可能误判（新股无涨跌幅期按 `listed_date` 推算，`listed_date` 缺失时按有涨跌幅处理）。
- **停牌不跳过**：入场/出场日停牌直接 `entry_no_bar`/`exit_no_bar`，不找下一个可交易日；
  中间停牌不影响结算（只要求两端当日有 bar）。退市/长期停牌后无数据同样落 `entry_no_bar`/`exit_no_bar`。
- **部分覆盖的源表**：当日只有部分股票有估值/资金流时，缺的股票该字段 null 不命中，计入
  `missing_by_field`（不报错，与单日 `screen_query` 一致）；整日无行才报 `screen.field_unavailable`。
- **池覆盖区间内缺失日按 0**：`zt_pool`/`zb_pool` 在 `[min,max]` 内正常每个交易日都有行；若某日
  缺行会被当作 0 只（影响情绪分桶）。区间外一律 `unknown`，不猜。
- **`codes` 池内排名**：截面排名只在池内算，不是全市场名次。
- **不是成交回测**：不模拟手续费、印花税、滑点、整手、资金/仓位、风控与 T+1 锁定（N ≥ 2 仅保证
  出场日不早于买入次日）；不能当实盘可成交收益或对齐依据。
- **数据必须先采齐**：区间内用到 `fact_valuation`/`stock_flow`/`fact_indicator_daily` 等表但当日未采，
  按 §4 第 5 条直接报错，不会静默跳过。

## 11. 测试

- 单测：`backend/tests/test_screen_backtest.py`（固定合成 fixture，不连真实库）：请求校验/边界、
  `forward_days` 2..20 与 N=1 拒绝、字段支持/不支持、情绪分桶边界与 unknown、交易日历对齐
  （周末/节假日/停牌）、涨跌停/新股无涨跌幅/北交 30%/创业板 20%、adj 与 raw 两端一致不混用、
  pending/price_missing、无未来函数（T 日行不含 >T 数据）、空结果/分页/sample_limit（统计不受截断）、
  `codes` 池、只读不写表、超时映射 503。
- MCP 清单/描述与鉴权公开路由：`backend/tests/test_mcp_tools_inventory.py`（总数 109、
  `screen_backtest` → `POST /api/v1/analysis/screen/backtest`、七段式描述自解释）、
  `backend/tests/test_route_auth_guard.py`（登记公开只读理由）、`test_skill_package.py`（技能参考切片与预算）。
- 门禁（本机）：`ruff check`、`mypy`、`pytest` 目标集、`python scripts/check_docs.py`（0 error 0 warning）、
  `cd backend && python -m scripts.check_changelog_monotonic`。
