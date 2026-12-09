---
title: 集合竞价调研与改造方案（真实规则 / 撮合器现状 / 差距）
aliases: [Auction Matching Research, 集合竞价调研, 开盘价撮合, 竞价下单]
status: draft
updated: 2026-12-09
tags: [doc/design, domain/trading, domain/marketdata, domain/agent]
code_anchor: [backend/app/trading/application/matching.py, backend/app/trading/application/orders.py, backend/app/trading/application/session_window.py, backend/app/trading/domain/matching.py, backend/app/shared/kernel/time.py, backend/app/marketdata/application/collect_auction.py, backend/app/agent/api/mcp_server.py, backend/app/agent/listener/prompt.py]
---

# 集合竞价调研与改造方案

> **本片只读**：未改任何代码、未提交、未跑迁移。所有代码结论来自当前工作区（分支 `BBcactus/murre`，2026-12-09）的源码阅读；所有外部规则标注了来源与口径。
>
> **结论分三类**：
> - **事实**：代码/规则原文可核对的；
> - **建议**：我认为应该怎么做，附理由；
> - **待拍板**：产品取舍，owner 不点头就不能进实现。
>
> 现状一句话：**撮合器只有连续竞价五档吃单，但它的时段闸门把 09:15–09:25 也算进「可撮合」；撤单没有任何时段闸门；09:25 没有一次性开盘价结算。** 所以 owner 要的 4 个时间窗，现状是 0/4 全部不符合（9:25–9:30 的「不撮合」除外，但那是碰巧，不是设计）。

---

## 0. 一页纸结论

| owner 目标 | 现状 | 差距 |
|---|---|---|
| 09:15–09:20 挂单允许 / 撤单允许 / 不撮合 | full 可挂、held 拒；撤单可；**matcher 会撮合** | ① held 被 `risk.held_auction_forbidden` 拦；② `_in_session` 含 `is_open_auction`，竞价窗口照常五档撮合；③ 没有竞价定价 |
| 09:20–09:25 挂单允许 / **撤单不允许** / 不撮合 | full 可挂、held 拒；**撤单可**；**matcher 会撮合** | ① 撤单无闸门，`cancel_order` 直接放行；② 同上会撮合；③ held 仍被拒 |
| 09:25 以开盘价撮合成交 | 没有 09:25 结算任务；09:15–09:25 期间已按盘口逐档成交；没有「开盘价」概念 | ① 无一次性集合竞价；② 无最大成交量/开盘价；③ 无 09:25 批量结算；④ 已成交价不是开盘价 |
| 09:25–09:30 挂单允许 / 撤单允许 / 不撮合，09:30 才撮合 | full 可挂、held 拒；撤单可；matcher 不跑（符合） | ① held 被拒；② 真实交易所这 5 分钟**不接受申报/撤单**，owner 口径是「券商暂存」语义，需拍板；③ 9:30 后连续撮合没有「竞价未成交单转入」的显式状态（订单本来就在队列里，行为等价） |

**建议方案（详见 §5）**：

1. **开盘价跟随真实市场**，不自算：`auction_daily.auction_price`（09:25 采集）优先，单票 `quote.price`（09:25–09:30 最新价=竞价结果）兜底，两者都拿不到就写 gap、不猜。
2. **新增 09:25 一次性结算用例** `SettleOpenAuction`：把 `submitted_at < 09:25:00` 且未撤的订单，按「买限价 ≥ 开盘价 / 卖限价 ≤ 开盘价」判可成交，统一以开盘价成交；未成交余量保持 open，09:30 转连续竞价。
3. **撮合循环只在连续竞价跑**：`_in_session` 去掉 `is_open_auction`；09:25–09:30 也不跑。
4. **撤单加时段闸门**：09:20–09:25（以及 14:57–15:00，若本片顺手做）拒撤，错误码 `order.auction_cancel_locked`；其余时段放行。
5. **下单加时段闸门**：owner 4 窗对 `full` 直接放行；`held` 是否参与竞价是产品取舍（§7-D2），默认建议先保持「held 只在连续竞价」，只放开 `full`。
6. **数据模型**：`oms_order.auction_pending` + `oms_trade.match_type` + 新表 `oms_auction_settlement`，用于幂等、审计、防重复结算（§5.8）。
7. **agent 侧**：改 MCP 服务器说明 + `order_place`/`order_cancel` 描述 + listener prompt；`market/session` 增加 `phase`/`can_place`/`can_cancel`；新增 `trading.auction_settled` 事件；`auction_get` 明确「竞价价=开盘价」。
8. **顺带修文档漂移**：`docs/trading-rules-reference.md:28` 写「沪市 14:57–15:00 连续竞价」是 2018-08-20 前的旧规则；`:212` 同错。另 2026-07-06 起沪深主板 ST 涨跌幅已由 5% 调到 10%，项目现行「ST 5%」口径也过时（§4.2）。

**需 owner 拍板 8 项**（§7）：9:25–9:30 采用交易所口径还是券商暂存口径；held 是否参与竞价；开盘价取真实市场还是平台内生；成交量上限与同价分配；撤单锁是否给 admin 强制撤单后门；收盘竞价是否本片做；ST 10% 与沪市收盘竞价文档是否同批修；科创/创业竞价单是否豁免 2% 价格笼子。

---

## 1. 调研范围与方法

- **代码**：`backend/app` 全量检索 `match` / `matching` / `撮合` / `成交` / `order` / `execution` / `trade` / `auction` / `竞价` / `open_price` / `开盘`；重点读了 `trading` 领域的 domain / application / infrastructure，以及 `marketdata` 的竞价采集、`agent` 的 MCP 与 prompt。
- **外部规则**：交易所规则页、交易所投教问答、2026 年修订新闻；区分「规则原文」「投教解释」「媒体口径」。
- **时点**：2026-12-09。当前有效规则以 **2026-07-06 起施行的沪深北 2026 年修订版**为准；旧版条文只用于说明历史变化。
- **未做**：没有连生产库、没有跑 pytest、没有抓实时行情验证 09:15–09:25 的盘口/最新价返回。所有「运行时行为」结论都标了「代码推断」或「未实测」。

---

## 2. 真实 A 股集合竞价规则（事实）

### 2.1 开盘集合竞价三段（沪深主板、创业板、科创板、北交所基本一致）

| 时段 | 挂单（申报） | 撤单 | 撮合 | 说明 |
|---|---|---|---|---|
| 09:15–09:20 | 允许 | **允许** | 不撮合 | 交易所实时揭示虚拟成交价/量（「开放式集合竞价」），但不是最终开盘价 |
| 09:20–09:25 | 允许 | **不允许** | 不撮合 | 交易所主机不接受撤单申报；撤单指令被拒，不是挂起 |
| 09:25 | — | — | **一次性集中撮合** | 产生开盘价；所有成交同一价格 |
| 09:25–09:30 | 交易所**不接受**竞价申报 | 交易所**不接受** | 不撮合 | 券商柜台可能接收并暂存，09:30 统一报送（见 §2.3） |

**事实依据**：
- 深交所《交易规则》接受竞价申报的时间为 9:15–9:25、9:30–11:30、13:00–15:00；2016 年修订明确「9:25 至 9:30 期间，交易主机不再接受竞价交易申报」，9:20–9:25、14:57–15:00 不接受撤单申报（深交所 2016 年修改通知、2019-06-26 投教问答）。
- 上交所 2026 年修订版同样规定 9:20–9:25 开盘集合竞价阶段、14:57–15:00 收盘集合竞价阶段**不接受撤单申报**；接受申报时间为 9:15–9:25、9:30–11:30、13:00–15:00。
- **别混淆**：上交所 2024-10-08 起把「**指定交易申报**」时间延长到 9:15–11:30，媒体称「加时 5 分钟」；那是新股民指定交易，不是竞价买卖申报。9:25–9:30 的竞价买卖申报并没有因此放开。

### 2.2 开盘价如何确定（集合竞价成交价三原则）

**共同三原则**（沪深一致）：

1. **可实现最大成交量**；
2. **高于该价格的买入申报与低于该价格的卖出申报全部成交**；
3. **与该价格相同的买方或卖方至少有一方全部成交**。

**多个价格同时满足时的 tie-break（沪深不同，事实）**：

| 交易所 | 第一次筛选 | 仍多个时 | 备注 |
|---|---|---|---|
| 上交所 | 取**未成交量最小**的申报价 | 取**中间价** | 集合竞价所有交易同一价格 |
| 深交所 | 取「该价格以上买入累计量 − 该价格以下卖出累计量」**差额最小**的价格 | 开盘集合竞价取**最接近前收盘价**；盘中/收盘集合竞价取**最接近最近成交价** | 《深交所交易规则》3.5.2 |

**同价边际分配**：
- 集合竞价是「一次性集中撮合」，所有成交同一价格；在成交价上，**至少一侧全部成交**，另一侧按**申报时间先后（时间优先）**分配，直到短边耗尽。
- 公开规则只写到「价格优先、时间优先」和上述三原则；交易所主机内部的逐笔分配细节不完全公开。模拟盘可以用「价格优先 → 时间优先 → 订单 id」做确定性排序，并在文档里标注这是模拟口径（**建议**）。

**其他事实**：
- 集合竞价**只接受限价申报**；市价申报只适用于连续竞价（沪深规则一致）。
- 申报价必须落在当日涨跌幅限制内；科创板/创业板开盘集合竞价同样受 20% 涨跌幅约束。
- 09:25 未成交的竞价申报**不作废**，自动进入 09:30 连续竞价；09:30 后可撤。
- 09:25–09:30 交易所不接受撤单；如果订单还在券商柜台暂存、尚未报送，券商是否允许撤这条暂存指令取决于券商，**不是交易所规则**（实操口径，需按券商确认）。

### 2.3 09:25–09:30 的真实处理（重点，和 owner 窗口 4 直接相关）

| 主体 | 是否接受新申报 | 是否接受撤单 | 订单去哪 |
|---|---|---|---|
| 交易所交易主机 | **不接受**（深交所规则原文；上交所同样把接受申报时间限定到 9:30 起） | **不接受** | — |
| 券商柜台 | 通常**接收并暂存**，09:30 统一报送 | 对「尚未报送」的暂存指令，部分券商允许撤；已报送的不能撤 | 09:30 开盘后按价格优先/时间优先参与连续竞价 |

所以 owner 的窗口 4「09:25–09:30 允许挂单、允许撤单、不撮合，等 09:30 才撮合」**是券商暂存语义，不是交易所语义**。模拟盘可以这样实现（平台扮演券商），但必须在文档和 agent 提示里说清楚，避免 agent 以为交易所接受申报（**待拍板 D1**）。

### 2.4 收盘集合竞价

| 交易所 | 时段 | 撤单 | 收盘价 |
|---|---|---|---|
| 深交所 | 14:57–15:00 | 不允许 | 收盘集合竞价产生（2006-07-01 起） |
| 上交所 | 14:57–15:00 | 不允许 | 收盘集合竞价产生（2018-08-20 起，上证发〔2018〕59 号） |
| 北交所 | 14:57–15:00 | 不允许 | 收盘集合竞价产生 |

- 上交所 2018-08-20 之前确实是「连续竞价到 15:00、收盘价=最后一笔成交价」；**现在不是**。`docs/trading-rules-reference.md:28` 与 `:212` 仍是旧口径，属于文档 bug（§4.2）。
- 收盘集合竞价的成交价原则与开盘集合竞价相同（最大成交量三原则 + 各自 tie-break），深市 tie-break 用「最接近最近成交价」。

### 2.5 科创板 / 创业板 / 北交所的特殊规则

| 项目 | 科创板（688） | 创业板（300/301） | 北交所 |
|---|---|---|---|
| 开盘集合竞价 | 09:15–09:25，同三段 | 同 | 09:15–09:25，同三段 |
| 涨跌幅 | 20% | 20% | 30% |
| 市价申报 | 仅连续竞价 | 仅连续竞价 | 仅连续竞价 |
| 收盘集合竞价 | 14:57–15:00 | 14:57–15:00 | 14:57–15:00 |
| 盘后固定价格 | 15:05–15:30（2019 起） | 15:05–15:30（2020-08-24 起） | 无（以规则为准） |

- **2026 年修订的盘后固定价格扩围**：媒体口径称 15:05–15:30 扩至全部 A 股 + 沪深 ETF，2026-07-06 起施行；但上交所发布通知第二条明确「此前暂未实施的部分内容继续暂缓实施（详见附件 3）」，盘后固定价格是否仍在暂缓清单**未能从网页正文确认**。本报告只把它列为「待核实的外部变化」，不影响集合竞价主链路。
- **2026 年修订的 ST 涨跌幅**：沪深主板 ST/*ST 由 5% 调到 10%，2026-07-06 起实施（媒体口径，规则正文未取到）。项目现行 `ST 5%` 口径大概率已过时（§4.2，**待拍板 D7**）。
- 科创板/创业板连续竞价有 2% 价格笼子；**集合竞价不受这个笼子约束**，只受涨跌幅约束。这一点对下单前置校验有影响（§3.9、§7-D8）。

### 2.6 不可撤时段的撤单表现

- 09:20–09:25、14:57–15:00，交易所主机**直接拒绝**撤单申报：指令不生效，不排队、不挂起。券商侧通常显示「废单/已拒绝」。
- 09:25 后，未成交竞价单继续有效；09:30 起可以撤。
- 交易所对「虚假申报」有监管规则（频繁撤单可能被认定为异常交易），但这是合规层面，不是撮合引擎的时段闸门；模拟盘不需要实现。

### 2.7 规则口径 vs owner 4 窗

| owner 窗口 | 交易所口径 | 券商暂存口径 | 结论 |
|---|---|---|---|
| 09:15–09:20 可挂可撤不撮合 | 一致 | 一致 | 无冲突 |
| 09:20–09:25 可挂不可撤不撮合 | 一致 | 一致 | 无冲突 |
| 09:25 开盘价撮合 | 一致 | 一致 | 无冲突 |
| 09:25–09:30 可挂可撤不撮合 | **冲突**：交易所不接受申报/撤单 | 一致（券商暂存） | **待拍板 D1** |

---

## 3. 现有实现盘点（代码事实）

### 3.1 撮合相关文件定位

| 文件 | 角色 |
|---|---|
| `backend/app/trading/domain/matching.py` | **纯函数撮合核心**：五档吃单 `plan_fills`、贴板排队 `plan_seal_queue`、入口 `plan_order_fills`、盘口年龄 `book_gap`。零框架依赖、无时钟。 |
| `backend/app/trading/application/matching.py` | **撮合用例/循环**：`OrderMatcher`（`class` 在 `:104`），3 秒一轮，取行情/盘口、判时段、锁账户、调纯函数、写四张表。 |
| `backend/app/trading/application/orders.py` | **下单/撤单用例**：`place_order`（`:454`）、`cancel_order`（`:996`）、日终废单 `expire_open_orders`（`:1198`）。 |
| `backend/app/trading/application/session_window.py` | **held 时段闸门**：`held_order_blocked_reason`（`:40`）、`ensure_held_window`（`:71`）。 |
| `backend/app/trading/domain/models.py` | 订单状态机 `OrderStatus`（`:36`）。 |
| `backend/app/trading/infrastructure/market_adapter.py` | 行情/盘口适配：`quote()`（`:35`）、`book()`（`:133`），实时源 + 身份护栏。 |
| `backend/app/shared/kernel/time.py` | 时段常量与 `MarketPhase`（`:18`、`:36`）、`market_phase`（`:116`）、`is_open_auction`（`:143`）、`is_opening_auction_window`（`:151`）。 |
| `backend/app/marketdata/application/collect_auction.py` | 09:25 竞价快照采集 `CollectAuction`（`:83`），只采行情，不碰订单。 |
| `backend/app/main.py` | 调度：`auction-snapshot` 09:25:05（`:827-828`）、`order-expiry` 15:05（`:842`）。 |
| `backend/app/agent/api/mcp_server.py` | MCP 工具描述/错误码文案（`:137-143`、`:200-203`、`:513-527`、`:569-579`、`:1490-1501`）。 |
| `backend/app/agent/listener/prompt.py` | 唤醒提示词里的交易时段/held 权限（`:103`、`:2391-2397`、`:2820-2821`）。 |

**撮合器定位结论**：`OrderMatcher`（`backend/app/trading/application/matching.py:104`）+ `trading/domain/matching.py` 的纯函数。没有独立的「撮合引擎进程」；它就是交易领域里的一个后台循环，和下单用例共享 `TradingRepository`。

### 3.2 撮合模型：连续竞价五档吃单，不是集合竞价

- `plan_fills`（`backend/app/trading/domain/matching.py`）按盘口档位**逐档吃单**：买单吃卖档中 `price <= limit_price` 的档，卖单吃买档中 `price >= limit_price` 的档；每档校验 `in_limit_band`（只在涨跌停区间内成交）。
- 贴板（买侧全在涨停价/卖侧全在跌停价）时走 `plan_seal_queue`：按封单量 + 当日累计成交量差分推进队列，价格固定板价，不硬撮。
- 成交价一律是**盘口档位价**（或板价），不是统一价；`MatchPlan` 的 `avg_price` 是加权均价。
- **全文没有 auction / 集合竞价 / 开盘价 / 最大成交量**这些概念；`docs/trading-engine.md:476` 也明确写了「集合竞价暂未实现，本引擎只做连续竞价五档撮合」。

### 3.3 订单生命周期

`OrderStatus`（`backend/app/trading/domain/models.py:36-50`）：

```
submitted ──成交──> partial ──成交──> filled
    │                  │
    ├──撤单──> cancelled
    └──日终──> expired
```

- **没有 `rejected`**：风控拒单发生在前置，拒单不入队（`backend/CLAUDE.md` §6）。
- 下单 = 入队，不是成交；`place_order` 成功只代表订单进了 `oms_order`，成交由 `OrderMatcher` 异步产生。
- 委托当日有效；`expire_open_orders` 在 15:00 后把 `submitted/partial` 置 `expired`，15:05 调度执行（`backend/app/main.py:837-842`）。
- **撤单当前随时允许**：`cancel_order` 只校验归属/状态（`:996-1046`），**没有任何时间闸门**。`session_window.py:13` 的注释还明确写了「撤单不在这个闸门里：任何 origin、任何时段都能撤」。这是现状，也是 owner 4 窗里最直接的 bug。

### 3.4 09:15–09:30 当前行为（逐项）

| 时刻/动作 | 现状 | 代码依据 |
|---|---|---|
| 09:15–09:25 matcher 是否跑 | **跑**，`_in_session` 返回 `is_continuous_trading(now) or is_open_auction(now)` | `backend/app/trading/application/matching.py:346-353` |
| 09:15–09:25 下单（full） | 允许（无时段闸门），但要过行情新鲜度/盘口/价格笼子 | `backend/app/trading/application/orders.py:578-628` |
| 09:15–09:25 下单（held） | **拒**，`risk.held_auction_forbidden` | `backend/app/trading/application/session_window.py:52-59`、`orders.py:553-555` |
| 09:15–09:25 撤单 | **允许**（无闸门） | `backend/app/trading/application/orders.py:996-1046` |
| 09:15–09:25 成交价 | 若盘口是今日且≤10s，按五档档位价逐档成交；否则 `book.not_today`/`book.stale`/`quote.book_skew` 跳过 | `matching.py:367-403` |
| 09:25 是否有一次性撮合 | **没有**；没有开盘价、没有结算任务 | `backend/app/main.py:814-828` 只有行情采集 |
| 09:25–09:30 matcher 是否跑 | **不跑**（`AUCTION_SETTLED` 不在 `_in_session`） | `matching.py:353` |
| 09:25–09:30 下单（full） | 允许（无时段闸门） | `orders.py` 无时段判断 |
| 09:25–09:30 下单（held） | **拒**，`risk.held_session_forbidden`（非连续竞价） | `session_window.py:60-67` |
| 09:25–09:30 撤单 | 允许 | `orders.py:996-1046` |
| 09:30 后 | matcher 恢复连续撮合；09:25 前下的未成交单继续在队列里 | `matching.py:346-353` |

**关键结论**：
- 现状不是「09:15–09:25 完全不撮合」，而是**设计上允许撮合，实际是否成交取决于数据**（盘口是不是今天、年龄是否≤10s）。这比「明确不撮合」更危险：行为随数据源变化，不可审计。
- 09:25 没有任何「开盘价」概念；如果 09:15–09:25 期间盘口可用，订单已经按盘口价成交了，9:25 不会有第二次定价。
- 09:25–09:30 的「不撮合」是碰巧符合 owner 窗口 4，不是显式规则；一旦有人把 `AUCTION_SETTLED` 加进 `_in_session` 就会破。

### 3.5 撮合的时间驱动方式

- `OrderMatcher` 是一个**后台循环**：`_loop` 每 `settings.matcher_interval_seconds`（默认 3.0s，`backend/app/core/config.py:131-135`）调一次 `_run_once`。
- `_run_once`（`matching.py:289-344`）：判时段 → `_roll_t1` → 先跑触发引擎 → `repo.list_open_orders(limit=matcher_batch_size=50)` → `split_stale_orders` 剔除隔夜单 → 逐单 `_apply`。
- 成交发生在 `_apply` → `_settle`（`matching.py:529-652`）：同一事务写 `oms_trade` + `oms_ledger`×2 + `capital_account` + `oms_position` + `oms_order`。
- 下单本身**不触发撮合**；下单只是入队。所以「09:25 一次性撮合」不能靠订单事件驱动，必须加一个定时/一次性任务。

### 3.6 与撮合相关的限制/权限在哪一层

`place_order` 的前置闸门顺序（`backend/app/trading/application/orders.py:454-700`）：

1. 幂等键 / 保护单可用性；
2. 角色闸门（BUY，`role.trading_disabled`）；
3. 比赛账户闸门；
4. 全局 `kill_switch`（`:542`）；
5. held 自动执行开关（`:546-552`）；
6. **held 时段闸门**（`:553-555`，`ensure_held_window`）；
7. `auto_level`（L0/L1/L2 确认）；
8. 数量/价格合法性；
9. 证券存在；
10. 持仓/T+1 可卖；
11. **行情新鲜度**（`:578-595`）：`quote.trade_date == today`、`age <= risk_quote_max_age_seconds`（默认 60s，`config.py:150`）；
12. **涨跌停 + 价格笼子**（`:597-628`，`check_price`）；
13. **资金/持仓冻结**（按限价 + 预估费）；
14. 账户规则（板块权限/打法黑白名单，`:656-683`）；
15. held 每日自主笔数；
16. mandate / 异常 / 熔断；
17. 入队 + 冻结 + OCO + 审计。

**层级结论**：时段/权限在 **application 层**（`session_window.py` + `orders.py`）；domain 层只有价格/撮合纯函数；API/MCP 只做参数与错误映射。新增「竞价撤单锁」应该放在 application 层（`orders.cancel_order` 顶部），不要放到 API 层，否则 REST/MCP 两条入口会各写一套。

### 3.7 agent 侧现在怎么描述「下单/撤单/竞价」

| 位置 | 现状文案（要点） |
|---|---|
| `backend/app/agent/api/mcp_server.py:137-143` | 「被平台事件唤醒时权限是 held……连续竞价可下；**集合竞价（09:15–09:25 / 14:57–15:00）与非交易时段不能下单；撤单任何时候都可以**」 |
| `backend/app/agent/api/mcp_server.py:200-203` | `risk.held_session_forbidden` / `risk.held_auction_forbidden` 的解释：集合竞价价格未定，held 不自主下单 |
| `backend/app/agent/api/mcp_server.py:513-527` | `order_place` 描述：「held 在连续竞价可下……**集合竞价与非交易时段拒**」 |
| `backend/app/agent/api/mcp_server.py:569-579` | `order_cancel` 描述：没有提到任何时段限制 |
| `backend/app/agent/api/mcp_server.py:1490-1501` | `auction_get`：只读竞价快照，09:25–09:31 采集窗口，返回竞价价/量/额/涨跌幅/是否涨停；**不与订单联动** |
| `backend/app/agent/listener/prompt.py:103` | 「09:15–09:25 与 14:57–15:00 集合竞价，09:30–11:30 与 13:00–14:57 连续竞价；**其余时间不能下单**」 |
| `backend/app/agent/listener/prompt.py:2391-2397` | held 授权段：「连续竞价里可以……**集合竞价与非交易时段不要下单——价格未定或盘已收**」 |
| `backend/app/agent/listener/prompt.py:2820-2821` | held 摘要：「连续竞价可自主下单……**集合竞价与非交易时段会被拒；撤单不受限**」 |
| `backend/app/marketdata/application/market_session.py:37-51` | `GET /api/v1/market/session` 只返回 `now_text/session_label/is_trading_day/holiday`，**没有 phase code、can_place、can_cancel** |

**结论**：agent 侧现在被明确告知「集合竞价不能下单、撤单随时可以」。这两条都要改，否则即使后端放开，agent 也不会在竞价窗口下单；反过来，即使后端加了撤单锁，agent 仍会以为可以撤，反复撞 `order.auction_cancel_locked`。

### 3.8 竞价数据链路（可复用，不是撮合）

- `CollectAuction`（`backend/app/marketdata/application/collect_auction.py:83`）：09:25–09:31 窗口，东财 `clist` 全市场快照，写 `auction_daily(code, trade_date, auction_price, auction_volume, auction_amount, ...)`；09:30 后窗口关闭，不再回填。
- `EastmoneyAuctionAdapter`（`backend/app/marketdata/infrastructure/auction_source.py`）：09:25 后至 09:30 前，`clist` 的 `f2` 最新价就是开盘价，`f5` 量（手×100 存股）、`f6` 额就是竞价撮合量额。
- `auction_daily` 是**现成的开盘价来源**；09:25 结算可以直接读它，不必自己算。
- 调度：`backend/app/main.py:827-828` `auction-snapshot` 每日 09:25:05；`CollectAuction` 窗口 09:25–09:31。

### 3.9 下单链路在竞价时段的隐性拦截（容易漏）

即使把 matcher 的时段改对，**09:15–09:25 下单仍可能被以下前置检查拦住**，这些不在 `session_window` 里，属于「允许竞价下单」必须一起处理的：

1. **`quote.price <= 0`**：`MarketDataMarketAdapter.quote()`（`backend/app/trading/infrastructure/market_adapter.py:44-45`）在最新价为 0 时抛 `DataUnavailable`。09:15–09:25 如果源返回 0（未开盘），`place_order` 会在行情新鲜度之前就失败。**是否返回 0 未实测**，需用真实源在 09:15–09:25 抓一次确认。
2. **行情不是今天 / 超过 60s**：`orders.py:585-595` 要求 `quote.trade_date == today` 且 `age <= 60s`。竞价窗口行情更新频率低，可能超过 60s；需要竞价专用口径（例如允许 `as_of` 落在 09:15–09:25 的集合竞价快照，或用昨收 + 涨跌停做定价基准）。
3. **科创/创业价格笼子**：`check_price` → `effective_band`（`backend/app/trading/domain/price_band.py:115-124`）对 `Board.GEM`/`Board.STAR` 用买一/卖一/最新价/昨收算 ±2% 笼子。**集合竞价不受 2% 笼子约束，只受涨跌幅约束**；竞价单如果按连续竞价笼子校验，会把合法的 +3% 买单拒掉。需要按 `MarketPhase` 分支：`CALL_AUCTION_OPEN`/`CALL_AUCTION_LOCKED` 只校验涨跌停，不校验 cage。
4. **盘口缺失**：`place_order` 对 `book` 的 `DataUnavailable` 是容忍的（`book_gap`），`check_price` 会用 `quote.price`/`prev_close` 兜底；但如果 `quote.price <= 0`，连兜底都没有。
5. **触发引擎**：`TriggerEngine._session_open`（`backend/app/trading/application/trigger_engine.py:243-250`）只用 `is_continuous_trading`，09:15–09:25 不评估保护/条件单。竞价期间如果价格穿过止损线，保护单不会触发。**建议 v1 保持「保护单不参与竞价」**，9:30 后再评估；但这要写进文档，避免 owner 以为保护单在竞价有效。

---

## 4. 差距分析

### 4.1 owner 4 时间窗逐条差距

| # | 时间窗 | owner 目标 | 挂单现状 | 撤单现状 | 撮合现状 | 缺口 |
|---|---|---|---|---|---|---|
| 1 | 09:15–09:20 | 允许 / 允许 / 不撮合 | full 允许；held 拒 | 允许 | **会撮合**（`_in_session` 含 `is_open_auction`） | ① held 拒；② 撮合应关；③ 无竞价排队/开盘价 |
| 2 | 09:20–09:25 | 允许 / **不允许** / 不撮合 | full 允许；held 拒 | **允许**（无闸门） | **会撮合** | ① 撤单未拒；② 撮合应关；③ held 拒；④ 无锁定期概念 |
| 3 | 09:25 | — / — / **以开盘价撮合成交** | — | — | 无 09:25 任务；此前已按盘口逐档成交 | ① 无一次性集合竞价；② 无最大成交量/开盘价；③ 无 09:25 批量结算；④ 已成交价不是开盘价 |
| 4 | 09:25–09:30 | 允许 / 允许 / 不撮合，9:30 才撮合 | full 允许；held 拒 | 允许 | 不跑（符合） | ① held 拒；② 真实交易所不接受申报/撤单，owner 口径是券商暂存（D1）；③ 9:30 后没有「竞价未成交单转入」的显式标记（行为等价，但不可审计） |

**逐条判定**：
- 窗口 1：**0.3/1**（撤单对，挂单只对 full，撮合错）。
- 窗口 2：**0/1**（撤单错，撮合错；只有 full 挂单对）。
- 窗口 3：**0/1**（没有 09:25 结算）。
- 窗口 4：**0.5/1**（不撮合对；held 拒、9:25–9:30 申报口径需拍板）。

### 4.2 4 窗之外的缺口

1. **收盘集合竞价完全没实现**：14:57–15:00 matcher 不跑（`_in_session` 不含 `CLOSING_AUCTION`），15:05 直接废单。owner 本次没要求，但 agent 在 14:57 后下的单会挂到 15:05 废掉，没有收盘价成交。建议单独切片，不要和开盘竞价混做（D6）。
2. **文档漂移（已确认）**：
   - `docs/trading-rules-reference.md:28`：「深市 14:57–15:00 收盘集合竞价，**沪市（60/688）连续竞价到 15:00**」——2018-08-20 起已错。
   - `docs/trading-rules-reference.md:212`：「收盘集合竞价 未区分沪深；深市 14:57–15:00 集合竞价，沪市连续」——同错。
   - `docs/trading-rules-reference.md:25`：「09:25–09:30 静默期，只接受申报不撮合」——交易所主机实际不接受申报；「接受申报」是券商柜台行为。
   - `docs/trading-rules-reference.md:33`：「集合竞价……取离昨收最近者」——这是深交所的**第二层** tie-break；上交所是「未成交量最小 → 中间价」，深交所是「差额最小 → 最接近前收/最近成交」。表述不完整。
   - `docs/trading-rules-reference.md:63` / `CLAUDE.md`：「ST/*ST ±5%」——2026-07-06 起沪深主板 ST 已调到 10%（媒体口径，规则正文待复核）。这是**全项目涨跌停口径**，不只竞价，影响很大（D7）。
3. **测试断言与目标冲突**：
   - `backend/tests/test_held_session_orders.py:78` `test_held_blocked_in_call_auction`：9:20 / 14:58 一律拒，且不消耗额度。若放开 held 竞价，这条要改。
   - `backend/tests/test_held_session_orders.py:132`：注释「撤单在任何时段（含集合竞价、收盘后）都不被拦——held 下的单也能撤」。加撤单锁后要改成「09:20–09:25 / 14:57–15:00 拒」。
   - `backend/tests/test_market_session.py` / `test_mcp_order_contract.py`：如果 `market/session` 增加字段、错误码增加，需要同步。
4. **`matcher_force_session` 会绕过新规则**：`matching.py:347-348` 在 `matcher_force_session=True` 时直接返回 True，不判时段。开发/测试环境如果开着这个开关，09:15–09:25 仍会撮合。改造时必须让 force 只绕过「交易日/连续竞价」，**不能绕过「竞价窗口不撮合」**（D 级实现细节，不需要 owner 拍板，但必须写进方案）。
5. **没有开盘价事件**：现有 `trading.order_filled` 只带订单快照和 `quote`，agent 无法从事件里直接知道「今天这只票开盘价多少」。需要 `trading.auction_settled` 或在成交事件里带 `match_type=open_auction` + `open_price`。

### 4.3 根因

1. **时段模型只有「连续竞价/非连续」二元**：`_in_session` 用 `is_continuous_trading or is_open_auction` 把竞价窗口粗暴并入可撮合时段；没有「竞价阶段」这个一等公民。
2. **没有 09:25 的一次性结算用例**：撮合只有「3 秒轮询连续吃单」一种驱动方式，没有「到点批量定价」的第二种驱动。
3. **撤单没有时段概念**：`cancel_order` 只关心订单状态，不关心市场时钟；`session_window.py` 也只管 held 下单，不管撤单。
4. **订单没有「竞价待结算」标记**：一个 09:20 下的单和一个 09:26 下的单在 `oms_order` 里没有区别，9:25 结算无法区分谁该参与、谁该等 9:30。
5. **agent 提示词把「竞价不能下单」写死**：后端放开后，agent 仍然不会用。

---

## 5. 改造方案（蓝图，本次不实现）

### 5.1 设计原则

1. **开盘价跟随真实市场，不自算**：平台订单量相对真实市场可忽略；用真实开盘价成交最接近真实环境，也不会让少数 agent 的订单操纵开盘价。平台内生竞价只作为「真实行情缺失时的降级」，且必须标 `is_auction_approx=true`（沿用 `docs/trading-engine.md:476` 的口径）。
2. **不把「拿不到」当「0」**：开盘价拿不到就写 gap、跳过该票，订单保持 open 等 9:30 连续竞价；不拿昨收/首笔连续价冒充开盘价。
3. **一次性结算必须幂等**：同一 `(trade_date, code)` 重复跑不能重复成交；崩溃恢复靠唯一键 + 订单级 `match_type` 唯一索引。
4. **时段规则只写一处**：domain 层纯函数 `order_window(now)` 返回 `can_place/can_cancel/can_match`，REST/MCP/matcher/settlement 都调它，禁止四处各写 `if 9:20 ...`。
5. **可审计**：每笔竞价成交带 `match_type=open_auction` + `auction_settlement_id`；每次结算落 `oms_auction_settlement` + `task_run` + 事件。

### 5.2 竞价阶段状态机

复用现有 `MarketPhase`（`backend/app/shared/kernel/time.py:36-47`），新增一个**纯函数视图**（建议放 `backend/app/trading/domain/session.py`，零框架依赖）：

| `MarketPhase` | 时段 | `can_place`（full） | `can_place`（held） | `can_cancel` | `can_match` | 说明 |
|---|---|---|---|---|---|---|
| `PRE_MARKET` | <09:15 | 是（沿用现状） | 否 | 是 | 否 | 盘前单标 `auction_pending=true`，参与 9:25 竞价（券商语义）；held 仍不放开 |
| `CALL_AUCTION_OPEN` | 09:15–09:20 | 是 | **D2** | 是 | 否 | 可挂可撤 |
| `CALL_AUCTION_LOCKED` | 09:20–09:25 | 是 | **D2** | **否** | 否 | 可挂不可撤 |
| `AUCTION_SETTLED` | 09:25–09:30 | 是 | **D2** | 是 | 否 | 等 9:30；9:25 结算在此阶段开始时执行一次 |
| `MORNING` / `AFTERNOON` | 09:30–11:30 / 13:00–14:57 | 是 | 是（autoexec + mandate + 笔数） | 是 | 是 | 现状不变 |
| `CLOSING_AUCTION` | 14:57–15:00 | 是（沿用现状） | 否 | **否**（若本片做，D6） | 否 | 收盘竞价本片可不做撮合，但撤单锁可以先加 |
| `LUNCH_BREAK` / `CLOSED` | 11:30–13:00 / ≥15:00 | 是（沿用现状） | 否 | 是 | 否 | 现状不变 |

**函数签名（建议）**：

```python
@dataclass(frozen=True, slots=True)
class OrderWindow:
    phase: MarketPhase
    can_place: bool
    can_place_held: bool
    can_cancel: bool
    can_match: bool
    blocked_code: str | None      # 给撤单/下单的错误码
    blocked_message: str | None

def order_window(now: datetime) -> OrderWindow: ...
```

`session_window.py` 改为调 `order_window(now).can_place_held`；`orders.cancel_order` 调 `order_window(now).can_cancel`；`OrderMatcher._in_session` 调 `order_window(now).can_match`。**这样 4 窗的规则只存在一个函数里**。

**`matcher_force_session` 的处理**：force 只绕过「非交易日/非连续竞价」的判断，不绕过竞价窗口的 `can_match=False`。即：

```python
if self._settings.matcher_force_session:
    return order_window(now).phase not in (CALL_AUCTION_OPEN, CALL_AUCTION_LOCKED, AUCTION_SETTLED)
```

否则开发环境会继续在竞价窗口撮合，测试断言也会失真。

### 5.3 撤单时段闸门

在 `orders.cancel_order` 顶部、终态检查之后加：

```python
window = order_window(now)
if not window.can_cancel:
    raise Forbidden(
        "09:20–09:25 集合竞价锁定期不可撤单；9:25 后按开盘价成交",
        code="order.auction_cancel_locked",
        detail={"phase": window.phase.value, "as_of": now.isoformat()},
    )
```

位置理由：
- 放在终态检查之后：已成交/已废单仍返回原来的具体错误，已撤单仍幂等返回，不会因为时段锁把「状态错误」误报成「时段错误」。
- 放在账户锁之前：锁定期的撤单请求不抢账户锁，不阻塞结算。
- **所有 origin 一律拦**：owner 的 4 窗没给 held/agent/admin 例外。是否给 admin「强制撤单」后门见 **D5**；如果给，建议单独参数 `force=True` + `audit.record(result="success", detail={"force": true})`，默认关闭。

**收盘竞价锁**：如果本片顺手做，`CLOSING_AUCTION` 也返回 `can_cancel=False`，错误码 `order.closing_auction_cancel_locked`；如果不做，先保持现状，但要在文档里写「收盘竞价未实现」。

**REST/MCP 错误映射**：`backend/app/trading/api/routes.py` 和 `backend/app/agent/api/mcp_server.py:196-210` 的错误码表加 `order.auction_cancel_locked`，文案「09:20–09:25 集合竞价不可撤单，9:25 后按开盘价成交；未成交单 9:30 可撤」。

### 5.4 下单时段闸门

- `full`（owner 指令）：现状本来就没有时段闸门，**4 窗全部直接放行**；不需要新增拦截。
- `held`（平台唤醒）：现状 `ensure_held_window` 在 09:15–09:30 一律拒。是否放开是 **D2**：
  - **建议 v1 不放开 held**：竞价成交价未知，held 的「限量自主」授权是围绕连续竞价设计的；放开等于让 agent 在不知道成交价的情况下自主下单，风险姿态变化大。owner 4 窗的「挂单允许」可以理解为 `full` + 用户手动/owner 指令；held 仍只在连续竞价。
  - 如果 owner 要放开：把 `order_window.can_place_held` 在 `CALL_AUCTION_OPEN`/`CALL_AUCTION_LOCKED`/`AUCTION_SETTLED` 设为 True，并在 prompt 里明确「竞价单以开盘价成交，9:20–9:25 不能撤单；限价必须是你愿意接受的最差价」。mandate、每日笔数、autoexec 仍照常校验。
- **盘前单（<09:15）**：`full` 现在可以下；建议把这些单也标 `auction_pending=true`，让它们参与 9:25 竞价（券商语义）。held 盘前仍拒（现状）。
- **行情/价格笼子适配**（§3.9）：
  - `place_order` 的行情新鲜度：在 `CALL_AUCTION_OPEN`/`CALL_AUCTION_LOCKED` 允许 `quote.as_of` 落在 09:15–09:25 的集合竞价快照，或把 `risk_quote_max_age_seconds` 在竞价窗口临时放宽（建议单独配置 `auction_quote_max_age_seconds`，默认 120s，而不是全局放宽）。
  - `quote.price <= 0`：在竞价窗口允许用 `prev_close` 作为定价基准，但 `place_order` 仍需要 `prev_close > 0`；如果源返回 0 且没有 `prev_close`，拒单并给 `quote.no_prev_close`，不猜。
  - `check_price`：在 `CALL_AUCTION_OPEN`/`CALL_AUCTION_LOCKED` **跳过 2% 价格笼子**，只校验涨跌停；连续竞价保持现状。理由：交易所集合竞价不受连续竞价 cage 约束。

### 5.5 开盘价如何取（事实 + 建议）

**优先级（建议）**：

1. **`auction_daily.auction_price`**（`(code, trade_date)`）——09:25 采集的权威快照；校验 `auction_price > 0` 且落在 `[limit_down, limit_up]`。
2. **单票实时 `quote.price`**（09:25–09:30）——`auction_source.py` 明确此时最新价=开盘价；校验 `quote.trade_date == today`、`quote.as_of` 在 09:25–09:30、`quote.price > 0`、在涨跌停内；走 `QuoteIdentityGuard` 防串号。
3. **两者都拿不到**：写 `auction.price_missing` gap，跳过该票结算；该票的 `auction_pending` 订单清标记，保持 open，9:30 转连续竞价。**不拿昨收/首笔连续价冒充开盘价**。

**不建议**：用平台自身订单算开盘价（内生竞价）。原因：
- agent 数量少，订单簿薄，最大成交量价位可能是任意一个限价，开盘价会被单笔大单操纵；
- 与真实市场脱节，agent 基于真实竞价数据做的分析会失真；
- 需要额外实现沪深两套 tie-break，维护成本高。
- 只有在「真实行情完全不可用」的降级场景才考虑内生竞价，并标 `is_auction_approx=true`。

**竞价参考价（可选）**：09:15–09:25 交易所揭示虚拟成交价/量（开放式集合竞价）。如果东财/腾讯源能拿到，可以给 agent 一个 `auction_get` 的 `indicative_price` 字段，但**不能当开盘价**，也不能用它成交。**未验证**数据源是否提供。

### 5.6 09:25 开盘价撮合算法

#### 5.6.1 跟随真实市场（推荐，主路径）

对每个有 `auction_pending` 订单的票：

```
open_price = resolve_open_price(code, trade_date)   # §5.5
if open_price is None: skip(code, gap="auction.price_missing")

eligible = []
for order in open_orders(code) where order.auction_pending
                  and order.submitted_at < 09:25:00
                  and order.status in (submitted, partial):
    if order.side == BUY and order.price >= open_price: eligible.append(order)
    if order.side == SELL and order.price <= open_price: eligible.append(order)

# 价格优先 -> 时间优先 -> id，确定性排序
eligible.sort(key=lambda o: (
    -o.price if o.side == BUY else o.price,   # 买高价先，卖低价先
    o.submitted_at,
    o.id,
))

remaining = auction_volume   # 见 D4；None = 不设上限
for order in eligible:
    qty = order.remaining_qty
    if remaining is not None:
        qty = min(qty, remaining)
        remaining -= qty
    if qty > 0:
        fill(order, price=open_price, qty=qty, match_type="open_auction")
```

**成交价统一为 `open_price`**；买单限价高于开盘价的部分不退价差（成交价就是开盘价，比限价更优），冻结资金按实际成交价结算，差额解冻——现有 `_settle` 的账务逻辑已经支持「按实际成交价而不是限价记账」，复用它即可。

**成交量上限（D4）**：
- `auction_volume` 是真实竞价总成交量（股）。平台订单相对它很小，默认可以**不设上限**（全部可成交单全成），这样最接近「真实市场里你的小单能成交」。
- 如果要防止「平台单量超过真实竞价量」的失真，可以设 `auction_participation_rate`（默认 1.0）+ 按买卖两侧分别扣减；超出的部分留到 9:30 连续竞价。
- `auction_volume` 缺失时：不设上限，但记 `auction.volume_missing` gap。

**同价边际分配（D4）**：价格优先 → 时间优先（`submitted_at`）→ `id`。这是确定性、可审计的模拟口径；真实交易所的边际分配细节不完全公开，不必追求逐笔一致。

#### 5.6.2 内生竞价（降级/可选，不推荐做主路径）

如果 owner 选择「平台自己算开盘价」，用最大成交量原则：

```
candidates = sorted({o.price for o in orders} ∪ {prev_close})
best = []
for p in candidates:
    demand = sum(o.remaining_qty for o in buys if o.price >= p)
    supply = sum(o.remaining_qty for o in sells if o.price <= p)
    vol = min(demand, supply)
    best.append((vol, p, demand, supply))
max_vol = max(v for v, *_ in best)
ties = [x for x in best if x[0] == max_vol]
# 上交所 tie-break
p = min(ties, key=lambda x: abs(x[2] - x[3]))          # 未成交量最小
if still tie: p = 中间价
# 深交所 tie-break
p = min(ties, key=lambda x: abs(x[2] - x[3]))          # 差额最小
if still tie: p = min(ties, key=lambda x: abs(x[1] - prev_close))  # 开盘取最接近前收
```

然后所有成交按 `p` 定价；买单限价 ≥ p、卖单限价 ≤ p 的全部可成交；p 价位按时间优先分配。**必须标 `is_auction_approx=true`**，并在 `auction_get`/事件里说明「这是平台内生价，不是真实开盘价」。

> 建议：**不要在主路径实现内生竞价**。如果 owner 只是想在行情缺失时有兜底，可以只实现「用昨收/涨跌停中值近似」并标 gap，不值得为降级路径维护两套 tie-break。

### 5.7 09:25 结算流程（应用层用例）

建议新增 `backend/app/trading/application/auction.py`：

```python
class SettleOpenAuction:
    def __init__(self, repo_scope, market, auction_repo, calendar, settings, clock): ...

    async def execute(self, now: datetime | None = None) -> ToolResult:
        now = now or now_cn()
        trade_date = trade_date_of(now)
        # 1. 交易日校验；非交易日直接 skipped
        # 2. 时间校验：09:25 <= now < 09:35（允许迟到重跑，但不晚于 09:35）
        # 3. 幂等：oms_auction_settlement(trade_date, code) 已 settled 的跳过
        # 4. 取所有 auction_pending 的 open orders，按 code 分组
        # 5. 逐 code：resolve_open_price -> eligible -> price-time -> settle
        # 6. 每单：try_lock_account -> get_order_for_update -> 复检 status/auction_pending
        #    -> settle_order_fills(...) -> order.auction_pending=False
        # 7. 落 oms_auction_settlement 行 + 发 trading.auction_settled 事件
        # 8. 返回 {fact, gap, evidence, as_of}
```

**关键顺序**：

1. **先取价，再取单**：取价失败的票直接跳过，不要把订单锁住等行情。
2. **逐单事务**：每笔订单的成交/账务在独立事务里提交，一笔失败不影响其他票；失败写 gap，订单保持 pending（或清 pending 转连续），不整体回滚。
3. **复检**：拿到账户锁后重新读订单，确认还是 `submitted/partial`、`auction_pending=True`、`submitted_at < cutoff`；期间被撤单/被连续撮合（理论上不会，因为 matcher 竞价窗口不跑）就跳过。
4. **清 pending**：无论成交、部分成交、无价跳过，最终都把 `auction_pending=False`；否则 9:30 后永远不撮。
5. **事件**：`trading.auction_settled` 每票一条（或每批一条 + 明细），payload 带 `trade_date, code, open_price, auction_volume, auction_amount, filled_orders, filled_qty, gaps, source, as_of`；订阅 `trading.*` 的 agent 会被唤醒（沿用事件中枢的订阅规则）。
6. **审计**：`audit.record(actor_type="system", action="auction_settle", subject_type="auction", subject_id=f"{trade_date}:{code}", result="success|rejected|failed", detail={...})`。

**截止时间**：`cutoff = now.replace(hour=9, minute=25, second=0, microsecond=0)`；`submitted_at < cutoff` 参与竞价。09:25:00.000 整下的单**不参与**（竞价已结束），保持 `auction_pending=False`，9:30 连续竞价。这个边界要写测试。

**迟到重跑**：允许 `09:25 <= now < 09:35` 重跑（进程重启/任务失败），用 `auction_daily` 的 09:25 快照；`now >= 09:30` 时**不要**先用 matcher 连续撮合这些 pending 单，靠 `auction_pending` 标记挡住（§5.9）。

### 5.8 数据模型与迁移

**建议新增**（需要迁移）：

1. `oms_order.auction_pending BOOLEAN NOT NULL DEFAULT false`
   - 含义：这笔单还没完成 09:25 竞价结算，`OrderMatcher` 必须跳过。
   - 置 true：`place_order` 时 `trade_date` 是交易日且 `now.time() < 09:25`（含盘前单）。
   - 置 false：09:25 结算完成（成交/部分/无价跳过）后；或 09:30 兜底清理。
   - 索引：可选 `(auction_pending, status)` 部分索引，`WHERE auction_pending`；订单量不大，先不加也行。

2. `oms_trade.match_type TEXT NOT NULL DEFAULT 'continuous'`
   - 取值：`continuous` / `open_auction` /（未来）`closing_auction`。
   - 部分唯一索引：`CREATE UNIQUE INDEX ux_oms_trade_open_auction ON oms_trade(order_id) WHERE match_type = 'open_auction';`
   - 作用：同一订单最多一笔竞价成交，防重复结算；连续竞价可以多笔，不受影响。
   - 查询/事件里带上，agent 能区分「开盘价成交」和「盘中成交」。

3. 新表 `oms_auction_settlement`
   ```sql
   CREATE TABLE oms_auction_settlement (
     id            BIGSERIAL PRIMARY KEY,
     trade_date    DATE NOT NULL,
     code          TEXT NOT NULL,
     open_price    NUMERIC(10,3) NULL,
     auction_volume BIGINT NULL,
     auction_amount NUMERIC(18,2) NULL,
     status        TEXT NOT NULL,          -- settled / skipped / partial / failed
     source        TEXT NULL,              -- auction_daily / quote / none
     filled_orders INTEGER NOT NULL DEFAULT 0,
     filled_qty    BIGINT NOT NULL DEFAULT 0,
     gaps          JSONB NOT NULL DEFAULT '[]',
     settled_at    TIMESTAMPTZ NOT NULL,
     UNIQUE (trade_date, code)
   );
   ```
   - 幂等键：`(trade_date, code)`；重复跑先 `SELECT ... FOR UPDATE`，`status=settled` 直接返回。
   - 审计/复盘：每票开盘价、成交量、成交单数、gap 都能查。
   - 如果 owner 不想加新表（**D3**），退化为 `task_run` 成功记录 + `oms_order.auction_pending` + `oms_trade` 唯一索引；代价是「某票取价失败」无法按票重试，只能整任务重跑。

**不需要改的**：
- `oms_order.status` 不加 `auction` 状态：竞价单在 9:25 前仍是 `submitted`，9:25 后成交/部分/未成交；加状态会污染现有状态机、影响 `expire_open_orders`/撤单/前端。用 `auction_pending` 布尔标记更轻。
- `oms_position` / `oms_ledger` / `capital_account` 结构不变：复用 `_settle` 的账务逻辑。
- `oms_order.est_fee` / `filled_amount` 不变：竞价成交按开盘价重算费用，差额解冻。

**迁移顺序**：
1. 加 `auction_pending`（nullable → 回填 false → NOT NULL DEFAULT false）；
2. 加 `match_type`（同上）；
3. 建部分唯一索引（`CONCURRENTLY`，若表大）；
4. 建 `oms_auction_settlement`。
5. 历史数据：所有老订单 `auction_pending=false`、所有老成交 `match_type='continuous'`。

### 5.9 调度与故障恢复

**调度**：
- `backend/app/main.py` 新增 `scheduler.add_daily_job("open-auction-settle", time(9, 25, 10), _settle_open_auction)`。
- 时间选择：`auction-snapshot` 在 09:25:05 跑，全市场约 5500 只分批抓，可能 10–60s；09:25:10 时 `auction_daily` 可能只落了一部分。因此：
  - 结算用例**逐票**取价：`auction_daily` 有就用，没有就 live quote（09:25–09:30 最新价=开盘价），两者都没有写 gap。
  - 如果希望减少 live quote 调用，可以改到 09:25:30；但 agent 越早知道开盘价越好，建议 09:25:10 + 单票兜底。
- 重试：任务失败（异常/部分票取价失败）时，调度器按 `task_run` 记录在 09:25:30、09:29:30 再跑；`oms_auction_settlement` 的 `(trade_date, code)` 唯一键保证已结算的票不重复。

**故障恢复**：
- 09:25–09:30 进程重启：调度器启动时会补跑「当天已过时点、task_run 无成功记录」的日任务（现有调度器行为）；`auction_pending` 订单还在，结算可以迟到执行。
- 09:30 之后才恢复：允许 `SettleOpenAuction` 在 09:30–09:35 用 `auction_daily` 补跑；**matcher 在 09:30 时必须先跳过 `auction_pending` 订单**，否则会先按连续盘口撮掉，竞价资格就丢了。
- 兜底：`OrderMatcher._run_once` 在 09:30 后如果发现 `auction_pending` 仍为 true 的订单，且该 `(trade_date, code)` 没有 `oms_auction_settlement` 成功记录，则：
  - 记 `auction.settlement_missed` gap/日志；
  - 把这些订单 `auction_pending=False`，让它们进入连续竞价（fail-open，避免永久卡单）；
  - 不补做竞价成交（避免在 09:30 后用 09:25 的价格凭空成交）。
- 这个兜底是「宁可不做竞价，也不无限卡单」；建议同时发一条 P1 告警事件/日志，提醒运维。

**与 `matcher_force_session` 的关系**：force 只绕过交易日/连续竞价，不绕过 `auction_pending` 跳过；否则开发环境又会出现竞价成交。

### 5.10 账务与风控

- **复用 `_settle`**：建议把 `OrderMatcher._settle` 抽成模块级 `settle_order_fills(repo, *, order, account, position, fills, quote, now, ...)`，连续撮合和竞价结算共用。避免两套账务逻辑漂移。
- **成交价**：竞价成交 `price=open_price`；买单冻结按限价，成交按开盘价，差额退回 `available_cash`；卖单按开盘价入账。现有逻辑支持「成交价 ≤ 买单限价 / ≥ 卖单限价」。
- **费用**：`calc_fee(side, amount)` 按开盘价成交额重算；`est_fee` 与实收差额按现有撤单/成交解冻逻辑处理。
- **T+1**：竞价买入 `qty_total += qty`、`qty_available` 不增；`_settle` 现有逻辑即可。
- **风控**：
  - `kill_switch` 只拦新下单，不拦已有订单成交（连续撮合现在也不拦）；竞价结算同样不拦，否则 kill_switch 会让已有订单在 9:25 不成交、9:30 又成交，行为不一致。
  - 角色/比赛/板块/ST/mandate 等前置闸门在 `place_order` 已经过；竞价结算不再重复。
  - **保护单/条件单**：`TriggerEngine` 竞价窗口不评估（现状）；竞价成交后如果触发保护卖单，9:30 后由触发引擎评估。**建议 v1 明确「竞价成交不触发保护单的即时评估」，写进 `docs/risk-control.md`**，避免 owner 以为保护单在 9:25 自动止损。
  - **撤单锁与风控冲突**：09:20–09:25 不能撤，意味着 agent 看到坏消息也跑不掉。这是真实规则，必须接受；但要在 prompt 里提前警告「9:20 前决定要不要撤」。D5 的 admin 强制撤单后门是唯一的例外通道。

### 5.11 agent 侧改造

#### 5.11.1 MCP 服务器说明与工具描述

| 文件:行 | 改什么 |
|---|---|
| `backend/app/agent/api/mcp_server.py:137-143` | 把「集合竞价不能下单；撤单任何时候都可以」改为：<br>「09:15–09:20 可挂可撤；09:20–09:25 可挂**不可撤**；09:25 以开盘价一次性撮合；09:25–09:30 可挂可撤但不撮合（平台暂存，9:30 统一参与连续竞价）；14:57–15:00 收盘竞价暂不撮合、不可撤。held 是否可参与竞价见 owner 配置。」 |
| `:200-203` | 加 `order.auction_cancel_locked`、`order.closing_auction_cancel_locked` 的错误码解释；`risk.held_auction_forbidden` 如果 D2 放开则删/改文案。 |
| `:513-527` `order_place` | 描述改为「集合竞价可下；09:25 前下的单参与 9:25 开盘价撮合，9:25–09:30 下的单 9:30 参与连续竞价；竞价成交价=开盘价，不是你的限价；9:20–9:25 不能撤」。 |
| `:569-579` `order_cancel` | 加「09:20–09:25 与 14:57–15:00 不可撤，返回 `order.auction_cancel_locked`」。 |
| `:1490-1501` `auction_get` | 明确「09:25–09:31 采集的竞价价就是开盘价；09:25 后查它看开盘价和竞价量额；不要把它当实时价」。可加 `open_price` 别名。 |

#### 5.11.2 listener prompt

| 文件:行 | 改什么 |
|---|---|
| `backend/app/agent/listener/prompt.py:103` | 交易时段段落改为 5 段（09:15–09:20 / 09:20–09:25 / 09:25 / 09:25–09:30 / 09:30–11:30、13:00–14:57），并写明「9:20–9:25 不能撤单」。 |
| `:2391-2397` | held 授权段：如果 D2 放开 held，写「09:15–09:30 也可下竞价单，成交价=开盘价，9:20–9:25 不能撤；限价必须是你愿意接受的最差价」；如果不放开，保留「held 只在连续竞价」，并加一句「竞价单请用 owner 指令」。 |
| `:2820-2821` | 同 D2 口径；把「撤单不受限」改成「09:20–09:25 / 14:57–15:00 不可撤，其余可撤」。 |
| 新增 | 在唤醒上下文里加「今日开盘价/竞价量额」字段（来自 `auction_daily` 或 `auction_get`），让被 9:25 事件唤醒的 agent 不用再查一次。 |

#### 5.11.3 `market/session` 响应

`backend/app/marketdata/application/market_session.py:37-51` 增加：

```json
{
  "phase": "call_auction_locked",
  "can_place": true,
  "can_cancel": false,
  "can_match": false,
  "auction_cutoff": "2026-12-09T09:25:00+08:00",
  "next_phase_at": "2026-12-09T09:25:00+08:00",
  "session_label": "集合竞价（不可撤）",
  ...
}
```

同步 `docs/api-reference.md` 与 `docs/standards/` 的字段表。前端顶栏/agent 语境可以直接用 `phase`/`can_cancel`，不再靠 `session_label` 字符串匹配。

#### 5.11.4 事件

新增 `trading.auction_settled`（`docs/event-catalog.md` trading 表第 8 类）：

| 字段 | 值 |
|---|---|
| type | `trading.auction_settled` |
| 级别 | P1（开盘价是当日交易的核心事实） |
| 触发 | 每票 09:25 结算完成（或跳过） |
| payload | `trade_date, code, open_price, auction_volume, auction_amount, status, filled_orders, filled_qty, gaps, source, as_of` |
| 唤醒候选 | 有该票持仓/挂单/订阅的账户；默认不全局广播 |
| dedupe_key | `auction_settled:{trade_date}:{code}` |

另外，`trading.order_filled`/`order_partial` 的订单快照加 `match_type`（`open_auction`/`continuous`）和 `open_price`（竞价成交时），agent 能一眼看出「这笔是开盘价成交」。

### 5.12 涉及文件清单

| 文件 | 改动 | 必要性 |
|---|---|---|
| `backend/app/shared/kernel/time.py` | 可加 `is_auction_cancel_locked(now)`、`is_auction_place_window(now)`；现有常量已够用 | 可选 |
| `backend/app/trading/domain/session.py`（新） | `OrderWindow` + `order_window(now)` 纯函数 | **必须** |
| `backend/app/trading/domain/matching.py` | 主路径不需要改；若做内生竞价，加 `plan_auction_fills` 纯函数 | 可选（D3） |
| `backend/app/trading/domain/models.py` | `Order` dataclass 加 `auction_pending` 字段（若 domain 模型镜像 ORM） | **必须** |
| `backend/app/trading/application/auction.py`（新） | `SettleOpenAuction` 用例 + 开盘价解析 | **必须** |
| `backend/app/trading/application/matching.py` | `_in_session` 去掉 `is_open_auction`；`_apply` 跳过 `auction_pending`；抽 `settle_order_fills` | **必须** |
| `backend/app/trading/application/orders.py` | `place_order` 设置 `auction_pending`；`cancel_order` 加撤单锁；竞价行情/笼子分支 | **必须** |
| `backend/app/trading/application/session_window.py` | 改为调 `order_window`；D2 决定 held 竞价口径 | **必须** |
| `backend/app/trading/infrastructure/models.py` | `OmsOrder.auction_pending`、`OmsTrade.match_type`、`OmsAuctionSettlement` | **必须** |
| `backend/app/trading/infrastructure/sql_repository.py` | `list_auction_pending_orders`、`upsert_auction_settlement`、`get_auction_settlement` | **必须** |
| `backend/app/trading/api/routes.py` | 错误码映射（`order.auction_cancel_locked`） | 必须 |
| `backend/app/main.py` | `open-auction-settle` 日任务（09:25:10） | **必须** |
| `backend/app/core/config.py` | `auction_settle_enabled`、`auction_quote_max_age_seconds`、`auction_participation_rate` | **必须** |
| `backend/app/agent/api/mcp_server.py` | 服务器说明、`order_place`/`order_cancel`/`auction_get` 描述、错误码表 | **必须** |
| `backend/app/agent/listener/prompt.py` | 交易时段/held 授权/撤单限制文案 | **必须** |
| `backend/app/marketdata/application/market_session.py` | `phase`/`can_place`/`can_cancel`/`can_match` | 建议 |
| `backend/app/marketdata/api/routes.py` | session 响应文档/字段 | 建议 |
| `backend/alembic/versions/xxxx_auction_matching.py` | 迁移 | **必须** |
| `docs/trading-engine.md` §13 | 从「集合竞价暂未实现」改为「跟随真实开盘价 + 09:25 结算」 | **必须** |
| `docs/trading-rules-reference.md` | 修沪市收盘竞价、9:25–9:30 申报口径、沪深 tie-break、ST 10%（D7） | **必须** |
| `docs/time-semantics.md` | 09:25 结算/9:25–9:30 暂存语义 | 建议 |
| `docs/data-model.md` | 新表/新列 | **必须** |
| `docs/event-catalog.md` | `trading.auction_settled` | **必须** |
| `docs/mcp-tools.md` | 工具描述变化（check_docs 校验） | **必须** |
| `docs/api-reference.md` | `market/session` 新字段 | 必须 |
| `docs/risk-control.md` | 撤单锁例外、保护单不参与竞价 | **必须** |
| `docs/glossary.md` | 「竞价锁定期」「竞价结算」「开盘价成交」术语 | 建议 |
| `docs/changelog.md` | 交付记录（append-only） | **必须** |
| `docs/roadmap.md` | 关闭「集合竞价未实现」缺口 | 建议 |
| `backend/tests/test_held_session_orders.py` | 改 9:20 拒撤、held 竞价口径 | **必须** |
| `backend/tests/test_trading_matching.py` | 加竞价不撮合断言 | **必须** |
| `backend/tests/test_trading_auction.py`（新） | 开盘价/资格/幂等/撤单锁/边界 | **必须** |
| `backend/tests/test_market_session.py` | 新字段 | 建议 |
| `backend/tests/test_mcp_order_contract.py` | 错误码/描述 | 建议 |

### 5.13 测试计划

**纯函数/单元**：
1. `order_window`：09:14:59 / 09:15:00 / 09:19:59 / 09:20:00 / 09:24:59 / 09:25:00 / 09:29:59 / 09:30:00 / 14:57 / 15:00 的 `can_place/can_cancel/can_match` 全表。
2. 开盘价资格：买限价 = 开盘价 / +0.01 / −0.01；卖限价对称；全部成交价 = 开盘价。
3. 价格优先 + 时间优先排序；同价不同 `submitted_at` 的顺序；确定性 `id` tie-break。
4. 成交量上限：`auction_volume` 足够/不足/缺失三种；不足时先到先得、剩余留到连续。
5. 内生竞价（若做）：最大成交量、上交所「未成交量最小→中间价」、深交所「差额最小→最接近前收」。

**应用/集成（测试库）**：
6. `SettleOpenAuction`：
   - 09:25:00 前下的单参与；09:25:00 整下的单不参与；
   - 已撤单不参与；已成交单不重复；
   - `auction_daily` 有价 → 用它；无价 → live quote；都无 → gap + 清 pending；
   - 重复跑两次：第二次不产生新成交（幂等）；
   - 部分成交后剩余 `auction_pending=False`，9:30 matcher 能继续撮。
7. `OrderMatcher`：
   - 09:15–09:25 `_run_once` 成交 0 笔；
   - 09:25–09:30 成交 0 笔；
   - 09:30 恢复；`auction_pending=True` 的单在 09:30 前不撮；
   - `matcher_force_session=True` 也不能在 09:15–09:25 撮合。
8. 撤单：
   - 09:19:59 可撤；09:20:00 拒（`order.auction_cancel_locked`）；09:24:59 拒；09:25:00 可撤；
   - 已成交/已废单仍返回原错误；已撤单仍幂等；
   - 撤单锁不抢账户锁（并发测试可选）。
9. 账务：竞价买入后 `qty_available` 不增（T+1）；冻结差额退回；费用按开盘价；成交写四张表。
10. held：D2 两种口径各一组；拒单不消耗每日额度。

**契约/接口**：
11. `GET /api/v1/market/session` 新字段；MCP `market.session`（若有）同步。
12. `order_cancel`/`order_place` 的错误码与 description；`docs/mcp-tools.md` 的 `check_docs.py` 通过。
13. 事件 `trading.auction_settled` 的 payload/dedupe。

### 5.14 落地顺序（建议）

1. **S1：时段模型 + 撤单锁 + matcher 不撮合竞价**（不改数据模型，先把 4 窗的「不撮合/不可撤」做对；09:25 结算先不做，订单 9:30 连续撮合）。这一片可以独立发布，风险最低。
2. **S2：`auction_pending` + `oms_trade.match_type` + `SettleOpenAuction`**（迁移 + 结算 + 事件 + 测试）。
3. **S3：agent 侧文案 + `market/session` 字段 + `auction_get` 语义**。
4. **S4（可选）：收盘集合竞价 / 内生竞价降级 / 竞价参考价**。

每片都要跑：`pytest -m "not env_data"`（测试库）、`ruff`、`mypy`、`python scripts/check_docs.py`、`(cd backend && python -m scripts.check_changelog_monotonic)`。

---

## 6. 风险与未验证点

| # | 风险/未验证 | 影响 | 缓解 |
|---|---|---|---|
| R1 | **09:15–09:25 真实行情可能 `price<=0` 或不是今天** | `place_order` 在行情新鲜度/`quote()` 处直接拒，竞价下单根本到不了 matcher | 用真实源在 09:15–09:25 抓 `quote.price/trade_date/as_of`；竞价窗口允许 `prev_close`/竞价快照作为定价基准；加 `auction_quote_max_age_seconds` |
| R2 | **09:25 `auction_daily` 可能还没落全** | 结算读不到价，订单被跳过 | 单票 live quote 兜底；09:25:30 重试；`auction.price_missing` gap |
| R3 | **09:25–09:30 交易所不接受申报，owner 窗口 4 是券商语义** | 与真实规则不一致，agent 可能误解 | D1 拍板；文档/prompt 明确写「平台暂存，9:30 统一参与连续竞价」；不宣称「交易所接受」 |
| R4 | **平台订单量/竞价成交量上限** | 全成 vs 按真实量部分成交，影响回测/比赛公平 | D4 拍板；默认不设上限 + 记 `auction.volume_missing`；可配 `auction_participation_rate` |
| R5 | **同价边际分配** | 真实交易所细节不公开，模拟口径可能与真实不同 | 用确定性「价格优先→时间优先→id」；文档标注模拟口径；不宣称逐笔一致 |
| R6 | **撤单锁与风控「随时可撤」冲突** | 9:20–9:25 坏消息跑不掉，agent 可能反复撞错误码 | prompt 提前警告「9:20 前决定」；D5 决定是否给 admin 强制撤单后门；错误码文案说清「9:25 后按开盘价成交」 |
| R7 | **held 参与竞价的风险姿态** | 平台唤醒的 agent 在未知开盘价下自主下单，可能超出 owner 预期 | D2 默认不放开；若放开，限价必须可接受最差价 + mandate/笔数照常 |
| R8 | **保护单/条件单竞价不触发** | 竞价期间价格穿过止损线，保护单不动，9:30 才评估 | 文档写清；owner 若要求竞价保护，需单独设计（不建议 v1） |
| R9 | **`matcher_force_session` 绕过规则** | 开发/测试环境竞价仍撮合，测试失真 | force 也不绕过 `can_match=False`；加测试 |
| R10 | **结算重复/崩溃** | 同一订单两次竞价成交，账务重复 | `(trade_date, code)` 唯一 + `oms_trade(order_id) WHERE match_type='open_auction'` 唯一 + 订单复检 |
| R11 | **收盘竞价未实现** | 14:57–15:00 下单 15:05 废单，没有收盘价成交 | D6 单独切片；文档写明 |
| R12 | **文档漂移（沪市收盘竞价、ST 5%）** | 全项目规则口径错误，影响涨跌停/撮合 | D7 同批修；`trading-rules-reference` + `trading_rules.py` + `CLAUDE.md` 一起改 |
| R13 | **科创/创业竞价单被 2% 笼子误拒** | 合法竞价单下不进去 | `check_price` 按 phase 分支，竞价只校验涨跌停；加测试 |
| R14 | **竞价结算与连续撮合的时序** | 09:30 matcher 先跑，pending 单被连续撮合，丢失竞价资格 | matcher 跳过 `auction_pending`；09:30 兜底清标记 + 告警；结算任务 09:25:10 + 重试 |
| R15 | **事件风暴** | 每票一条 `auction_settled`，5500 票可能太吵 | 只对有平台挂单/持仓的票发；或每批一条 + 明细文件；默认不全局广播 |

---

## 7. 需 owner 拍板

| # | 决策 | 选项 | 我的建议 |
|---|---|---|---|
| **D1** | 09:25–09:30 采用哪套口径？ | A. 交易所口径：不接受申报/撤单，平台直接拒；B. 券商暂存口径：平台接收、暂存、9:30 统一参与连续竞价（owner 4 窗原文）；C. 混合：接受挂单但不接受撤单 | **B**（按 owner 4 窗），但文档/prompt 明确写「这是平台暂存，不是交易所接受」；如果 owner 要更真实，选 A |
| **D2** | held（平台唤醒）是否参与竞价？ | A. 不参与，held 仍只在连续竞价；B. 参与 09:15–09:30，受 mandate/笔数/autoexec 约束；C. 只参与 09:15–09:20（可撤窗口） | **A（v1）**：竞价成交价未知，held 的「限量自主」授权应保守；owner 4 窗的「挂单允许」先由 `full`/owner 指令满足。若 owner 要 B，prompt 必须写清风险 |
| **D3** | 开盘价来源？ | A. 真实市场（`auction_daily` → live quote），平台跟随；B. 平台内生最大成交量；C. A 为主，B 仅行情缺失时降级并标 `is_auction_approx` | **A**；C 只在 owner 明确要求「行情缺失也要撮合」时做 |
| **D4** | 成交量上限与同价分配？ | A. 不设上限，可成交单全成；B. 按真实 `auction_volume` × 参与率封顶，先到先得；C. B + 同价按比例分配 | **A（默认）** + 可配 B；同价用时间优先（确定性、可审计），不做按比例 |
| **D5** | 09:20–09:25 撤单锁是否给 admin 强制撤单后门？ | A. 不给，所有 origin 一律拒；B. 给 admin/risk 一个 `force=True`，落审计 | **A（v1）**；如果运维需要事故处置，B 必须带审计 + 只在 admin 控制台暴露 |
| **D6** | 收盘集合竞价是否本片做？ | A. 不做，只做开盘竞价；B. 同片做收盘竞价（14:57–15:00 一次性撮合 + 不可撤） | **A**：本片已经够大；收盘竞价单独切片，先加撤单锁（低成本） |
| **D7** | 文档漂移（沪市收盘竞价、ST 10%）是否同批修？ | A. 同批修 `trading-rules-reference.md` + `trading_rules.py` + `CLAUDE.md`；B. 只修竞价相关，ST 另开 | **A 的沪市收盘竞价部分同批修**（与竞价直接相关）；**ST 10% 单独确认**（影响全项目涨跌停，需 owner 明确是否按 2026 新规） |
| **D8** | 科创/创业竞价单是否豁免 2% 价格笼子？ | A. 豁免，竞价只校验涨跌停；B. 保持现状，竞价也校验笼子 | **A**：交易所集合竞价不受连续竞价 cage 约束；加测试 |

---

## 8. 改造方案一页纸摘要

**目标**：让平台在 09:15–09:30 支持「竞价挂单 + 9:25 开盘价成交」，同时不破坏连续竞价和现有账务。

**四句话方案**：

1. **时段只写一处**：新增 `trading/domain/session.py` 的 `order_window(now)`，返回 `can_place/can_place_held/can_cancel/can_match`；`session_window`、`cancel_order`、`OrderMatcher._in_session` 全部改调它。09:15–09:20 可挂可撤不撮合；09:20–09:25 可挂不可撤不撮合；09:25–09:30 可挂可撤不撮合；09:30+ 连续。
2. **9:25 一次性结算**：新增 `SettleOpenAuction` 用例，09:25:10 调度；开盘价 `auction_daily.auction_price` 优先、单票 live quote 兜底、都无则 gap 跳过；09:25 前下的单按「买限价≥开盘价 / 卖限价≤开盘价」判可成交，统一以开盘价成交；未成交余量保持 open，9:30 转连续竞价。
3. **撮合器只做连续竞价**：`_in_session` 去掉 `is_open_auction`；`matcher_force_session` 也不绕过竞价窗口；`auction_pending` 订单在 09:30 前一律跳过。
4. **可审计、可重跑**：`oms_order.auction_pending` + `oms_trade.match_type` + `oms_auction_settlement(trade_date, code)` 唯一键 + `oms_trade(order_id) WHERE match_type='open_auction'` 唯一索引；重复跑不重复成交；每票发 `trading.auction_settled`。

**必须改的文件（最小集）**：
`backend/app/trading/domain/session.py`（新）、`backend/app/trading/application/auction.py`（新）、`backend/app/trading/application/matching.py`、`backend/app/trading/application/orders.py`、`backend/app/trading/application/session_window.py`、`backend/app/trading/infrastructure/models.py`、`backend/app/trading/infrastructure/sql_repository.py`、`backend/app/main.py`、`backend/app/core/config.py`、`backend/app/agent/api/mcp_server.py`、`backend/app/agent/listener/prompt.py`、迁移文件。

**四个时间窗的验收标准**：

| 窗口 | 验收 |
|---|---|
| 09:15–09:20 | 下单成功入队（full；held 按 D2）；撤单成功；`pytest` 断言 matcher 成交 0 笔 |
| 09:20–09:25 | 下单成功；撤单返回 `order.auction_cancel_locked`；matcher 成交 0 笔 |
| 09:25 | 有 `auction_daily`/quote 的票，09:25 前下的可成交单全部以开盘价成交；未成交余量 open；`oms_trade.match_type='open_auction'`；重复跑不重复成交 |
| 09:25–09:30 | 下单成功、撤单成功、matcher 成交 0 笔；9:30 后 pending 单进入连续撮合 |

**不做什么（明确边界）**：
- 不用平台订单算开盘价（除非 D3 选 C 的降级）；
- 不做收盘集合竞价的撮合（D6 单独切片；撤单锁可先加）；
- 不改订单状态机（不加 `auction` 状态）；
- 不让保护单/条件单在竞价窗口触发（v1）；
- 不把「拿不到开盘价」当 0，不用昨收/首笔连续价冒充。

**风险最大的一条**：09:15–09:25 的真实行情如果返回 `price<=0` 或不是今天，竞价下单会在 `place_order` 的行情新鲜度处被拒——实现前必须先用真实源在竞价窗口抓一次数据确认（R1），否则后端改完 agent 仍然下不进单。

---

## 附录 A：外部来源

| 来源 | 用途 | 类型 |
|---|---|---|
| [深交所：9:25–9:30 委托是否被交易主机接收（2019-06-26）](https://www.szse.cn/investor/index/update/t20190626_568129.html) | 9:25–9:30 不接受申报；券商柜台暂存 | 交易所投教问答 |
| [深交所：关于修改《深圳证券交易所交易规则》的通知](https://www.szse.cn/aboutus/trends/news/t20160930_518722.html) | 2016 年修订：接受申报时间 9:15–9:25、9:30–11:30、13:00–15:00；9:20–9:25、14:57–15:00 不接受撤单 | 交易所规则通知 |
| [深交所：集合竞价成交价确定原则（2020-01-02）](https://big5.szse.cn/site/cht/investor.szse.cn/knowledge/stock/deal/t20200102_573001.html) | 深市三原则 + 差额最小 + 最接近前收/最近成交 | 交易所投教问答 |
| [上交所：集合竞价成交价确定原则（2020-01-02）](https://investor.sse.org.cn/knowledge/t20200102_573001.html) | 沪市三原则 + 未成交量最小 + 中间价 | 交易所投教问答 |
| [上交所：《交易规则（2026 年修订）》发布通知（上证发〔2026〕41 号）](https://big5.sse.com.cn/lawandrules/sselawsrules2025/trade/universal/c/c_20260424_10816492.shtml) | 2026-07-06 施行；9:20–9:25、14:57–15:00 不接受撤单；部分内容暂缓实施 | 交易所规则通知 |
| [上交所：收盘交易机制调整 2018-08-20 实施](https://www.cs.com.cn/xwzx/01/2018/08/07/detail_201808075854092.html) | 沪市 14:57–15:00 收盘集合竞价 | 权威媒体（规则已失效，历史依据） |
| [深交所：2006 年交易规则 2006-07-01 施行](https://www.szse.cn/disclosure/notice/t20060515_499577.html) | 深市 14:57–15:00 收盘集合竞价 | 交易所规则通知 |
| [上交所：延长指定交易申报时间（2024-10-08）](https://www.thepaper.cn/newsDetail_forward_28959647) | 澄清「加时 5 分钟」只针对指定交易，不是竞价买卖申报 | 权威媒体 |
| [央视/央广：A 股交易规则三大修订 2026-07-06 落地](https://www.cnr.cn/newscenter/native/gd/20260706/t20260706_527692860.shtml) | 盘后固定价格扩围、沪市 ETF 尾盘集合竞价、主板 ST 10% | 媒体口径（规则正文待复核） |
| [上交所：主板 ST 股涨跌幅由 5% 调至 10%](https://jrj.sh.gov.cn/ZXYW178/20260702/a8fb63ac6e9e49f9a47a4024a98fd7fb.html) | ST 10% 的政策依据 | 媒体口径（规则正文待复核） |

> 标注「媒体口径」的两条（盘后固定价格扩围、ST 10%）没有取到规则正文附件；实现前应下载 2026 版《交易规则》附件 1/3 逐条核对，不能只凭新闻改全项目涨跌停。

## 附录 B：本次未验证的点

1. 09:15–09:25 东财/腾讯 `get_quote` 返回的 `price/trade_date/as_of` 实际值（是否 0、是否今天、更新频率）。
2. 09:15–09:25 五档源 `get_depth` 返回的是今日竞价盘口还是昨日收盘盘口。
3. `auction_daily` 在 09:25:10 时的落库完整率（采集 5500 只的耗时）。
4. 2026 版上交所规则附件中「接受申报时间」的原文（网页只有通知，正文在 docx 附件）。
5. 盘后固定价格扩围是否仍在暂缓实施清单。
6. 各券商对 9:25–9:30 暂存委托的撤单行为（平台不模拟券商差异，D1 只选一种口径）。
