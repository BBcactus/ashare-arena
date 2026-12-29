---
title: 竞价过程多帧采集（个股 09:15–09:25）调研与方案
aliases: [Auction Process Capture, 竞价过程采集, 竞价多帧, 匹配价, 未匹配量]
status: draft
updated: 2026-12-10
tags: [doc/design, domain/marketdata, domain/agent]
code_anchor: [backend/app/marketdata/application/collect_auction.py, backend/app/marketdata/application/collect_auction_process.py, backend/app/marketdata/infrastructure/auction_source.py, backend/app/marketdata/infrastructure/sina_auction.py, backend/app/marketdata/infrastructure/sina_auction_process.py, backend/app/marketdata/infrastructure/tencent.py, backend/app/marketdata/infrastructure/tencent_auction_process.py, backend/app/marketdata/infrastructure/models.py, backend/app/marketdata/domain/ports.py, backend/app/system/application/scheduler.py, backend/app/main.py, backend/app/agent/api/mcp_server.py]
---

# 竞价过程多帧采集（个股 09:15–09:25）调研与方案

> **本片只读**：未改任何代码、未建表、未提交。代码结论来自当前工作区 `BBcactus/cookiecutter`（基线 `origin/develop` = `ffaff024`，2026-12-09）的源码阅读；外部接口结论标注了「已实测」或「未验证」。
>
> 结论分三类：**事实**（代码/文档/实测可核对）、**建议**（附理由）、**待拍板**（产品取舍）。

---

## 0. 一页纸结论

| 问题 | 结论 |
|---|---|
| 现在能拿到什么 | 只有 `auction_daily` 一行/票/日：09:25–09:31 窗口抓一次的**最终竞价快照**（`auction_price/auction_volume/auction_amount`），`CollectAuction` 只在 09:25–09:31 跑 |
| 09:15–09:25 有没有采 | **没有**。`quote-snapshot` 只在连续竞价时段跑（`is_continuous_trading`），竞价窗口整段是采集盲区；`collection-schedule.md` 时间轴里 09:15–09:25 那行写的是「竞价采集（旧链路）」 |
| 哪个源最可能给过程 | **新浪 `hq.sinajs.cn`**（单请求 120 只、已有适配器、字段含买一/卖一价 + 五档 + 源时间戳）> 腾讯 `qt.gtimg.cn`（50 只/请求且 `get_depths` 串行）> 东财 `clist`（全市场最快 2.6s，但**没有五档**，`EastmoneyAdapter.get_depth` 直接抛 `DataUnavailable`） |
| 关键未验证点 | 三个源的「现价/量」在 09:15–09:25 到底是**当日虚拟匹配价/匹配量**，还是昨收/0/不复位。**判据是源时间戳**：竞价窗口内源时间戳必须变成当天 09:1x 并逐帧前进；停在`昨天 15:00`就说明该源这 5 分钟不更新 |
| 未匹配量能不能拿 | 交易所侧有「未成交量」口径，但三个免费网页接口**没有一个直接给这个字段**。可从 `bid1_price == ask1_price == match_price` 时量大的一侧推导；推不出就留 `NULL` + `gap`，**不估算** |
| 建议频率 | 全市场 **20 秒一帧**（≈30 帧/日，正好等于调度器 tick），不做 3 秒全市场；重点票（≤300 只）的 3 秒五档放 P2 |
| 存储 | 新表 `auction_frame`，PK `(code, trade_date, captured_at)`；全市场 ≈25–40MB/日，**保留 30 个交易日**滚动清理，长期只留「每股每日摘要」 |
| MCP | 新增 `auction_process_get(code, trade_date?, start_time?, end_time?, limit?)`，一次调用回一帧序列 + 摘要（首帧/末帧/峰值/09:20 跳变） |
| 明天要做的第一件事 | 跑 `probe_auction_process.py`（§6，脚本见附录 A）在 **2026-12-10（周四，交易日）09:15–09:26** 抓 10 只票的三个源，用返回的源时间戳回答「哪个源可用」，再定实现 |

---

## 1. 现状盘点（已确认的事实）

### 1.1 表：只有最终快照

`backend/app/marketdata/infrastructure/models.py:549` `AuctionDaily`（表 `auction_daily`）：

- PK `(code, trade_date)`，列 `auction_price / prev_close / change_pct / limit_up / is_limit / auction_volume / auction_amount / match_ratio / captured_at / ingested_at / source`
- 语义：**一天一行**，`captured_at` 是「哪一刻抓到的」，不是帧时间
- 索引 `ix_auction_daily_date_amount(trade_date, auction_amount) INCLUDE(code, auction_price)`

`backend/app/marketdata/domain/models.py:753` `AuctionTick` 是它的领域实体，字段与表一一对应。

对照 `quote_tick`（`models.py:184`，PK `(code, ts)`）与 `quote_book`（`models.py:198`，PK `(code, ts)`，`bid1..5_price/vol`、`ask1..5_price/vol`）——**平台已经有「按时间戳存多帧」的范式**，只是这两张表只在连续竞价时段写。

### 1.2 用例：硬窗口 09:25–09:31

`backend/app/marketdata/application/collect_auction.py:44-45`：

```python
AUCTION_WINDOW_START = time(9, 25)
AUCTION_WINDOW_END = time(9, 31)
```

- 窗口外（<09:25 或 ≥09:31 且当天已落库）返回 `skipped="outside_auction_window"`；窗口关后仍无数据 → `window_missed` + `market_data_gap(data_point="auction", error_type="all_sources_failed")`
- 幂等：`(code, trade_date)` upsert，值真变才更新
- 脏行：`price<=0` 丢弃并计 gap；量级可疑（`is_volume_unit_suspect`）则**量置 NULL 不猜**
- 涨跌停：`_apply_listing_limits` 用上市日重算（新股无涨跌幅 → `limit_up=None`）
- `_needs_another_round`：窗口内 `empty / fetch_failed / invalid_rows` 不记 done，20 秒后重试（`docs/collection-schedule.md:21`）

### 1.3 调度：怎么接

- `backend/app/main.py:828-841`：`_collect_auction()` → `scheduler.add_daily_job("auction-snapshot", time(9, 25, 5), _collect_auction)`
- `backend/app/system/application/scheduler.py:377-395`：
  - `add_daily_job(name, at, run, *, trading_day_only=True)` —— 每交易日在 `at` 之后跑一次
  - `add_interval_job(name, seconds, run, *, due: Callable[[datetime], bool] | None)` —— 常驻节律，`due` 是**时段闸门**（`_tick_intervals`，`scheduler.py:873-890`），`seconds` 是 monotonic 冷却
- 调度器 tick 周期 = `settings.scheduler_interval_seconds`（`backend/app/core/config.py:164`，默认 **20.0 秒**）→ **interval 任务的物理最小粒度是 20 秒**，想做 3 秒必须另开 asyncio 循环，不能靠 `add_interval_job`
- 已有同类：`main.py:755` `add_interval_job("quote-snapshot", settings.snapshot_interval_seconds, ...)`（`config.py:202` 默认 30s，`snapshot_max_symbols=200`、`snapshot_book_max_symbols=50`）

### 1.4 时间语义：窗口内外的区别（`backend/app/shared/kernel/time.py`）

`market_phase()`（`time.py:112`）已经分好了四段：

| 时刻 | `MarketPhase` | 含义 |
|---|---|---|
| 09:15–09:20 | `CALL_AUCTION_OPEN` | 可申报、可撤单，虚拟匹配价随撤单乱跳 |
| 09:20–09:25 | `CALL_AUCTION_LOCKED` | 可申报、**不可撤单**，匹配价逐步收敛 |
| 09:25–09:30 | `AUCTION_SETTLED` | 开盘价已定，行情冻结 |
| 09:30 起 | `MORNING` | 连续竞价 |

`is_open_auction()`（`time.py:143`）= 09:15–09:25；`is_opening_auction_window()`（`time.py:151`）= 09:15–09:30（含冻结段，为「行情身份校验」加固而设）。**新采集的 `due` 闸门应当用 `is_open_auction()`，不要用 `is_continuous_trading()`。**

### 1.5 可复用链路清单

| 资产 | 位置 | 能直接复用吗 |
|---|---|---|
| 新浪竞价适配器 | `infrastructure/sina_auction.py:177` `SinaAuctionAdapter.fetch_auction(codes=None)` | **能**。已支持传窄代码表（探活用）、`BATCH_SIZE=120`、并发 6、GBK、`Referer`、raw 落盘；解析只取了前 10 个字段，**五档字段（10–29）就在同一行里，只是没解析** |
| 东财竞价适配器 | `infrastructure/auction_source.py:88` `EastmoneyAuctionAdapter` | **部分**。全市场 `clist` 60 页 / 2.6s 实测（`data-source-inventory.md:22`），字段 `FIELDS="f12,f14,f2,f3,f5,f6,f8,f15,f16,f17,f18"`（`auction_source.py:27`），**无五档** |
| 腾讯行情/五档 | `infrastructure/tencent.py:413 get_quotes` / `:103 get_depths` | **能，但有成本**。同一 `qt.gtimg.cn` 端点、50 只/请求；`get_depths` 是**串行**分批（`tencent.py:103-115`），全市场 5900 只要 118 次串行请求 ≈ 12–24s，做不了高频 |
| 东财单票行情 | `infrastructure/eastmoney.py:112 QUOTE_FIELDS`（f43/f44/f45/f46/f47/f48/f57/f58/f59/f60/f86/f169/f170） | **仅价格/量/额/源时间戳**，`f86` 是源时间戳；`get_depth`（`eastmoney.py:1157`）**明确抛 `DataUnavailable`「东财不返回五档盘口」** |
| 快照采集用例 | `application/collect_snapshot.py` | **参考结构，不直接复用**。它只在 `is_continuous_trading` 跑，且写 `quote_tick/quote_book`（见 §5.5 为什么不能复用表） |
| 端口 | `domain/ports.py:425 AuctionSourcePort`、`:432 AuctionRepositoryPort`、`:52 QuotePort`、`:138 DepthBatchPort` | 新增 `AuctionProcessSourcePort` / `AuctionProcessRepositoryPort`，与现有端口并列 |
| 源注册/切换 | `domain/source_catalog.py:149-155`（`DataCapability.AUCTION` → `fetch_auction`，`adapter=EASTMONEY_AUCTION`）、`infrastructure/container.py:550`、`routed_ports.py:195 RoutedAuctionPort` | 新能力按同一模式注册（`DataCapability` 里加 `AUCTION_PROCESS`，见 `shared/kernel/data_capability.py:16`） |
| MCP | `agent/api/mcp_server.py:1492 auction_get` → `GET /api/v1/market/auction`（`marketdata/api/routes.py:708`） | 新工具走同一层：MCP 工具薄壳 + REST 路由 + 用例读库 |

### 1.6 owner 看到的那块界面不是本仓库

「竞价过程 · 30 秒 29 帧 · 全市场聚合」（端口 59219）是外部龙头 dashboard：它的「帧」是**全市场聚合指标**（竞价涨停家数等），落的是外部库的 `auction_daily/auction_runs`（`docs/data-source-inventory.md:91` 记的是那个库的表）。本仓库没有这段代码，**不要**按它的表结构去对齐；本片要的是**个股维度**（一票一序列）。

---

## 2. 数据源能力矩阵

### 2.1 端点与字段（字段布局 2026-12-09 16:12 收盘后实测；「竞价窗口内可用性」列 2026-12-10 09:14–09:26 实测）

| 源 | 端点 | 单次上限 | 个股字段 | 五档 | 源时间戳 | 竞价窗口内可用性 |
|---|---|---|---|---|---|---|
| **新浪 hq** | `https://hq.sinajs.cn/list=sh600000,sz000001,...`（GBK，**必须带 `Referer: https://finance.sina.com.cn/`**） | 120 只/请求（传 150 只只回 120） | 名称/今开/昨收/现价/最高/最低/**竞买价(买一)**/**竞卖价(卖一)**/成交量(股)/成交额(元) | **有**，买一量/价…卖五量/价（下标 10–29） | **有**：下标 30 日期 + 31 时间（如 `2026-12-09,15:34:58`） | **可用（主源）**：窗口内源时间戳逐帧前进（09:17:54→09:24:54）；**现价(3)/成交量(8) 恒 0**，虚拟匹配价在 `6 == 7 == 买一价`、虚拟匹配量在 `10`（股） |
| **腾讯 qt** | `https://qt.gtimg.cn/q=sh600000,...`（GBK，`Referer: https://gu.qq.com/`） | 50 只/请求（适配器口径） | 现价/昨收/今开/量(手)/额(万)/最高/最低/涨跌幅 | **有**，`parts[9..28]` | **有**：`parts[30]` = `YYYYMMDDHHMMSS` | **可用（备源）**：源时间戳逐帧前进；**现价(3) 就是虚拟匹配价**（`9 == 19 == 3`），量在 `10`（手，×100 折股）；定盘后 `[5]` 今开 > 0、`[6]` 才是竞价成交量 |
| **东财 clist** | `https://push2.eastmoney.com/api/qt/clist/get`（`pz=100` 硬上限） | 100 只/页，60 页全市场 ≈2.6s | f2 现价 / f3 涨跌幅(%) / f5 量(手) / f6 额(元) / f17 今开 / f18 昨收 | **无** | 列表级 `f124`（估值接口有，竞价字段表里没取） | **淘汰**：2026-12-10 09:14–09:26 全程 `Server disconnected without sending a response`（本机不可达，`data-source-inventory.md:120` 同坑） |
| 东财 stock/get | `https://push2.eastmoney.com/api/qt/stock/get?secid=1.600000&fields=f43,f47,f86,...` | 1 只 | f43 现价 / f47 量 / f86 源时间戳 | **无**（`eastmoney.py:1157` 明确不支持） | 有（f86） | 未验证；本次 16:12 请求**无输出**（与 push2 被限流的记录一致） |
| 同花顺官方竞价 API | `dataapi/transaction/auction/*` | — | — | — | — | **付费**，免费路径全 404（`docs/design/marketdata-alt-source-feasibility.md` §1） |
| 雪球 | `realtime/auction.json` | — | — | — | — | 404；`pankou.json` 有五档（可行性文档 §1） |

### 2.2 本次实测的原始响应（收盘后，只能证明**字段布局与单位**）

新浪（`sh600000`，截断）：

```
浦发银行,10.320,10.270,10.320,10.340,10.120,10.310,10.320,46473748,477143022.000,
2200,10.310,146140,10.300,5000,10.290,5200,10.280,87100,10.270,
321201,10.320,444200,10.330,390800,10.340,686000,10.350,349200,10.360,
2026-12-09,15:34:58,00,...
```

下标对应：`0` 名称 `1` 今开 `2` 昨收 `3` 现价 `4` 高 `5` 低 `6` 竞买价(=买一价) `7` 竞卖价(=卖一价) `8` 量(股) `9` 额(元) `10/11` 买一量/买一价 `12/13` 买二量/价 … `20/21` 卖一量/卖一价 … `30` 日期 `31` 时间 `32` 状态。**注意 `8` 已经是股，不要再 ×100**（`sina_auction.py:148` 有注释）。

腾讯（`sh600000`，`~` 分隔，截断）：

```
1~浦发银行~600000~10.32~10.27~10.32~464737~248012~216725~10.31~22~10.30~1461~...~
3212~10.33~...~20261209161244~0.05~0.49~10.34~10.12~10.32/464737/477143022~...
```

`[3]` 现价 `[4]` 昨收 `[5]` 今开 `[6]` 量(手) `[9]` 买一价 `[10]` 买一量(手) `[19]` 卖一价 `[20]` 卖一量(手) `[30]` 源时间戳 `[32]` 涨跌额 `[33]` 涨跌幅(%) `[37]` 量 `[38]` 额(万)。

> 单位坑（`docs/design/marketdata-alt-source-feasibility.md` §0.1 已有登记）：新浪 = 股/元，腾讯 = 手/万，东财三池 = 价×1000。竞价过程表统一按**股 / 元**入库。

### 2.3 竞价窗口内的语义：三个未验证点（必须实测，不能推断）

这是整份方案的关键，`docs/design/auction-matching-research.md` 附录 B #1/#2 已经登记过，本次仍未验证：

1. **现价是不是当日虚拟匹配价？** 三种可能：①等于虚拟匹配价并逐帧变化；②停在昨收直到 09:25 才跳一次；③返回 `0`/`"-"`。
2. **量是当帧还是累计？** 若是累计竞价成交量，09:20 前可能**下降**（撤单），09:20 后单调不减——这本身就是一个可用信号；若每帧独立，则不会。
3. **买一/卖一是不是当日竞价盘口？** 09:15–09:25 的「买一/卖一」如果等于虚拟匹配价，则量大的一侧≈未匹配量；如果还是昨收盘口，则该源只能拿价格、拿不到盘口。

**判据（硬）**：源时间戳。竞价窗口内请求，若源时间戳（新浪 `[31]` / 腾讯 `[30]` / 东财 `f86`）变成当天 `09:1x` 且逐帧前进 → 该源在竞价窗口是活的；若仍是**上一交易日 15:00** 附近 → 该端点在竞价窗口不更新，直接淘汰。这个判据不依赖任何行情知识，明天一定能跑出结论。

---

## 3. 「匹配价 vs 开盘价」与「未匹配量」的口径

### 3.1 术语（建议进 `docs/glossary.md`）

| 术语 | 定义 | 落库字段 |
|---|---|---|
| **竞价过程帧** `auction_frame` | 09:15–09:25 内某一时刻个股的虚拟匹配状态（匹配价/匹配量/买一卖一），一票一帧一行 | 新表 `auction_frame` |
| **匹配价**（虚拟匹配价/参考价） | 09:25 之前按当前委托簿算出的**理论成交价**，随申报/撤单变化，**不是开盘价** | `match_price` |
| **开盘价** | 09:25:00 按最大成交量原则一次性撮合产生的价格，之后冻结（`trading-rules-reference.md:22-35`） | 仍以 `auction_daily.auction_price` 为准，**不写进帧表** |
| **匹配量** | 到该帧为止虚拟撮合能成交的量（是否累计待 §2.3 #2 验证） | `match_volume` |
| **未匹配量** | 匹配价上未能成交的那一侧剩余量（买多或卖多） | `unmatched_volume` + `unmatched_side` |

**为什么必须区分**：09:15–09:20 的匹配价可以因为撤单而剧烈跳动（`trading-rules-reference.md:22`：可撤单），把它当开盘价会让 agent 在 09:16 就对一个「会消失的价格」下单；09:20–09:25 才不可撤（同文件 :23），匹配价才逐步可信；09:25 才定盘。表里字段叫 `match_price` 而不是 `open_price`，并且查询结果必须带 `is_final=false` 之类的语义（见 §5.4）。

### 3.2 未匹配量：能推就推，推不出就 gap

- 免费接口**没有**「未匹配量」字段（已核对三种响应布局）。
- 可推导路径：集合竞价期间若 `bid1_price == ask1_price == match_price`，则量大的那一侧就是**未匹配量**，另一侧为 0；若两侧都等于匹配价且量都非零（部分源会把匹配量分摊到两侧），则不可推。
- **建议**：采集时先按上式推导，成功写 `unmatched_volume` + `unmatched_side ∈ {bid, ask}`；推不出写 `NULL`，并在读接口 `gap` 里说明「源端未提供未匹配量，且盘口不满足推导条件」。**不许用 (匹配量 − 某值) 之类的估算**，那会把错误洗成事实（与 `collect_auction.py` 对量级可疑「置 NULL 不猜」同一口径）。

---

## 4. 方案设计

### 4.1 表结构（建议 `auction_frame`）

按 `docs/data-model.md:17-24` 的约定：时序大表用业务复合主键、不加 `id`；价格 `Decimal(10,3)`；数量 `int`（股）；比例 `Decimal(7,4)`；双时间戳。

```sql
CREATE TABLE auction_frame (
    code              text            NOT NULL,
    trade_date        date            NOT NULL,
    captured_at       timestamptz     NOT NULL,  -- 本地抓取时刻，截断到秒；PK 用
    source_ts         timestamptz     NULL,      -- 源端时间戳（新浪[31]/腾讯[30]/东财 f86），拿不到 NULL
    match_price       numeric(10,3)   NULL,      -- 虚拟匹配价；09:25 前≠开盘价
    match_volume      bigint          NULL,      -- 股
    match_amount      numeric(18,2)   NULL,      -- 元
    unmatched_volume  bigint          NULL,      -- 股；推不出写 NULL，不写 0
    unmatched_side    text            NULL,      -- 'bid' | 'ask'
    bid1_price        numeric(10,3)   NULL,
    bid1_volume       bigint          NULL,
    ask1_price        numeric(10,3)   NULL,
    ask1_volume       bigint          NULL,
    prev_close        numeric(10,3)   NULL,
    change_pct        numeric(7,4)    NULL,      -- 比例：+9.99% → 0.0999
    source            text            NULL,
    ingested_at       timestamptz     NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date, captured_at)
);

CREATE INDEX ix_auction_frame_date_time ON auction_frame (trade_date, captured_at);
```

五档（买二至买五/卖二至卖五）**不进主表**：全市场 × 30 帧 × 20 列会让日均行宽翻倍（§4.5）。需要时开附表 `auction_frame_book`（PK 同主表 + `code, trade_date, captured_at`，`bid2..5/ask2..5`）**只写重点票**，作为 P2。

### 4.2 采集调度

| 项 | 建议 | 理由 |
|---|---|---|
| 时段闸门 | `is_open_auction(now)`（09:15–09:25）**且** `calendar.is_trading_day(today)` | 已有 kernel 函数；不要用 `is_continuous_trading`（会漏整段） |
| 注册方式 | `scheduler.add_interval_job("auction-process", settings.auction_process_interval_seconds, run, due=_auction_due)` | `due` 每 tick 判一次时段（`scheduler.py:873-890`）；非竞价时段零成本 |
| 频率 | **20 秒/帧**（默认），可配 `AUCTION_PROCESS_INTERVAL_SECONDS`；不建议 3 秒全市场 | ①调度器 tick 就是 20s，再密要另开循环；②配 30s 不会得到 30s——`_tick_intervals` 按 monotonic 冷却判 `last + seconds < now`，30s 在 20s tick 下实际变成 **40s**，所以要么 20s、要么 60s；③一轮全市场本身要 2.6s（东财）/3–5s（新浪 50 批并发 6），3s 周期跑不完会自激堆积；④600s / 20s = 30 帧，画趋势够用；⑤`quote_book` 既有口径就是 30s |
| 源选择 | 主源**新浪**（五档 + 源时间戳 + 已有适配器），备源**腾讯**，东财 clist 只作价格兜底 | 五档只有新浪/腾讯有；东财 `get_depth` 不支持 |
| 单帧范围 | 全市场 `securities.status='active'`（≈5900 只，新浪约 45–50 个请求、并发 6） | 与 `SinaAuctionAdapter.fetch_auction()` 现有行为一致 |
| 超时/预算 | 单帧预算 15s；超时帧丢弃并记 gap，不阻塞下一帧 | 避免慢帧拖垮整个窗口 |
| 并发 | 沿用适配器 `MAX_CONCURRENCY=6`；`Semaphore` 已在适配器内 | 上游限流保护 |
| 幂等 | PK `(code, trade_date, captured_at)` + `ON CONFLICT DO UPDATE … WHERE IS DISTINCT FROM` | 补跑/重试不重复插 |
| 时间戳 | `captured_at` = 本地请求时刻**截断到秒**；`source_ts` = 源端时间 | 源时间戳可能滞后/不前进，不能冒充事实时点；两者都留才能事后判断源是否"活的" |
| 09:25 收尾 | 09:25:00–09:25:05 最后一帧后停；09:25:05 由现有 `auction-snapshot` 写 `auction_daily` | 开盘价仍以 `auction_daily` 为准，帧表只留过程 |
| gap | **整帧失败**才写 `market_data_gap(data_point="auction_process")`；单票缺帧不写 gap | 单票缺帧会一天上千行噪音；覆盖率在查询时算（§5.3） |
| 配置 | `AUCTION_PROCESS_ENABLED`（默认 false，先 shadow 观察一周）、`AUCTION_PROCESS_INTERVAL_SECONDS=20`、`AUCTION_PROCESS_MAX_SYMBOLS=0`（0=全市场，可限流调试） | 与 `auction_enabled` 同风格（`config.py:221`） |

**为什么不做 3 秒全市场**：3 秒是交易所的揭示节奏，但本平台一轮全市场要 2.6–5 秒；硬上 3 秒只会堆积请求、触发限流（`push2` 已经在限流），且 09:15–09:20 的价格本身由可撤单驱动、噪声大，3 秒只会多存噪声。**若 owner 要「看得见的跳动」**，正确做法是 P2 对重点票（自选 + 持仓 + 竞价涨停候选 ≤300 只）单开一个 3 秒 asyncio 循环，写 `auction_frame_book`，而不是全市场加密。

### 4.3 两种频率的取舍（建议 + 备选）

| 方案 | 帧数/日 | 请求量 | 存储 | 适用 |
|---|---|---|---|---|
| **A. 全市场 20s（推荐）** | 30 | 50 次/帧 × 30 = 1500 次 | ≈25–40MB/日 | 复盘「哪些票在 09:20 前后跳变」、给 agent 全市场扫描 |
| B. 全市场 60s | 10 | 500 次 | ≈10MB/日 | 只做趋势，省资源；漏掉 09:20 边界细节 |
| C. 全市场 3s | 200 | 10000 次 | ~250MB/日 | **不建议**：跑不完 + 限流 + 噪声 |

### 4.4 采集用例边界（与现有链路的关系）

- 新用例 `CollectAuctionProcess`（动词命名），**不改** `CollectAuction`。两者并存：09:25:05 的 `auction-snapshot` 继续负责「最终快照 + 窗口缺口可见性」，新用例只负责过程。
- `auction_frame` **不被 matcher / 风控读取**。撮合仍只认 `quote_book`（`quote_snapshot_repository`），原因：09:15–09:25 的真实撮合规则是集合竞价（最大成交量），不是五档逐档吃单（`docs/design/auction-matching-research.md` §0），把竞价帧喂给现有 matcher 会制造「看起来像成交、其实规则不对」的错误。→ **本片只读数据，不动撮合**；撮合改造是另一份设计（见该文）。
- 复用 `RawStore` 落原始响应（`sina_auction.py` 已这么干），便于事后复现解析。

### 4.5 存储与保留

按行宽估算（全市场 5900 只、30 帧/日 = 177,000 行/日）：

| 项 | 估算 |
|---|---|
| 元组 | ≈140B（16 列、含 4 个 NULL 位图） |
| heap | ≈25MB/日 |
| PK 索引 `(code, trade_date, captured_at)` | ≈9MB/日 |
| 次级索引 `(trade_date, captured_at)` | ≈6MB/日 |
| 合计 | **≈40MB/日 ≈ 10GB/年**（250 交易日） |
| 保留 30 个交易日 | **≈1.2GB 峰值** |

**建议**：

1. **明细保留 30 个交易日**（滚动清理，挂在 04:10 清理任务旁边，参考 `agent-context-cleanup` 的写法：只删行、按 `trade_date < today - 30` 幂等）。
2. **长期只留摘要**：`auction_frame_daily`（一票一日一行：首帧/末帧/最高/最低匹配价、09:20 前后跳变幅度、帧数、峰值匹配量、是否曾触及涨停价）**永久保留**。这满足 agent「回看半年前某票竞价习惯」的需求，而不背 10GB/年。
3. 摘要放 P2；P1 先用 30 天明细 + 查询时现算。
4. **不**把五档全市场落库：那样日均 ≈80–100MB，年度 20GB+，收益（买二至买五）在竞价阶段几乎为零——竞价阶段真正有用的是买一/卖一与未匹配量。

### 4.6 MCP 工具

**推荐**：新增 `auction_process_get`（理由：语义是「一票一序列」，与 `auction_get` 的「全市场日快照 + 分页」是两种查询；混在一个工具里会让 `auction_get` 的出参出现两套形状，违反 `docs/standards/api-contract.md` 的「一个工具一种信封」）。

```text
auction_process_get(
    code: str,                 # 必填，单票
    trade_date: str | None,    # 默认今天（交易日）；非交易日回最近一个交易日
    start_time: str | None,    # "09:15" 默认
    end_time: str | None,      # "09:25" 默认
    limit: int = 200,          # 帧上限，1–600
)
```

出参（统一四段 `fact/gap/evidence/as_of`）：

```json
{
  "fact": {
    "code": "600000", "name": "浦发银行", "trade_date": "2026-12-10",
    "frame_count": 30, "expected_frames": 30,
    "frames": [
      {"t": "09:15:03", "match_price": 10.32, "match_volume": 120000,
       "match_amount": 1238400.0, "unmatched_volume": 30000, "unmatched_side": "bid",
       "bid1": [10.31, 2200], "ask1": [10.32, 3212],
       "prev_close": 10.27, "change_pct": 0.0049}
    ],
    "summary": {
      "first_price": 10.32, "last_price": 10.41, "high": 10.45, "low": 10.12,
      "jump_at_0920": {"before": 10.32, "after": 10.41, "delta_pct": 0.0087},
      "peak_volume": 980000, "touched_limit_up": false
    }
  },
  "gap": "未匹配量源端不可得（12/30 帧）；09:15–09:20 可撤单期价格波动不代表真实意愿",
  "evidence": "新浪 hq 20s 帧；trade_date=2026-12-10；开盘价见 auction_get",
  "as_of": "2026-12-10T09:25:00+08:00"
}
```

设计要点：

- **一票一序列**，不返回全市场（全市场过程用「先 `auction_get` 排序筛票，再逐票取过程」两步，避免一次回 17 万帧）。
- **agent 一句话可达**：owner 说「600000 今天竞价过程」→ agent 只需一次 `auction_process_get(code="600000")`，摘要直接给结论（首帧/末帧/峰值/09:20 跳变），细节在 `frames`。
- `expected_frames` 由时段长度 ÷ **采集间隔**算出（item 498 起取后台 `collection.auction_process.interval_seconds`，未配过才回退 env `AUCTION_PROCESS_INTERVAL_SECONDS`；与采集侧同一份值，改配置即时生效），`frame_count < expected_frames` 时 `gap` 里给「缺 X 帧」，让 agent 知道数据完整度，而不是把缺帧当「没有变化」。
- `summary.jump_at_0920` 是最有分析价值的一项：09:20 撤单窗口关闭前后的价格跳变 = 撤单诱多/真实抢筹的分界。
- `frames` 里的 `t` 用 `captured_at` 的北京时间 `HH:MM:SS`，不要给 UTC ISO（`docs/standards/time.md` 口径）。
- **不改** `auction_get` 的语义：它仍是「09:25 定盘快照」，`docs/mcp-tools.md:108` 的描述不动，新增工具在 §三「行情类」表末尾追加一行。

**备选（按成本从低到高）**：

| 方案 | 改动 | 代价 |
|---|---|---|
| B. 扩 `auction_get(code=…, with_process=true)` | 不加工具、不动工具总数与技能包 | 出参出现分支形状；agent 要记住 `with_process`；`auction_get` 描述已经很长 |
| C. 只落库 + 前端图，暂不给 MCP | 最快见到效果 | agent 看不到，违背「数字归工具、判断归 agent」的初衷 |

新增工具的注册成本（漏一处就红）：`docs/mcp-tools.md` 工具表编号 + §八总数、`backend/tests/test_mcp_tools_inventory.py` 的 `EXPECTED_TOOL_COUNT`/`NEW_TOOLS`、`backend/app/agent/domain/tool_capabilities.py` 能力归属、`backend/app/shared/audit/actions.py`（只读工具不记审计，但 inventory 测试会校验清单）。**工具数从 85 → 86，`docs/agent-listener.md`、`docs/role-kinds.md`、`skill_package.py` docstring 里的「85 个工具」要一起改。**

### 4.7 前端（P2，不在本片）

竞价过程折线（匹配价 vs 时间，09:20 画竖线）+ 匹配量柱，挂在个股详情/涨停池详情。按 `docs/frontend-pages.md` 与 `frontend/CLAUDE.md`，只用 shadcn/ui，禁止裸写样式。

---

## 5. 验证方案（明天 09:15–09:25 必做）

### 5.1 为什么必须实测

`docs/design/auction-matching-research.md` 附录 B #1/#2 登记了「09:15–09:25 源返回什么」未验证；`docs/design/marketdata-alt-source-feasibility.md` 也写明新浪「09:25 语义未实盘验证」。收盘后无法验证（所有源都停在上一个成交时刻），只能等竞价窗口。

### 5.2 探针设计（脚本见附录 A，需落 `backend/scripts/probe_auction_process.py`）

- **样本**：10 只，覆盖四个板块 + 三种状态：`600000`（沪主板）、`000001`（深主板）、`300750`（创业板）、`688981`（科创板）、`830799`（北交所）、`002594`、`601318`、`603259`、`000651`、`300059`；再从前一日 `zt_pool` 取 2 只竞价涨停候选（若脚本能读库）。
- **三个源同帧抓**：新浪（单请求 10 只）、腾讯（单请求 10 只）、东财 `stock/get`（逐票，10 次）。
- **频率**：09:14:50 起每 3 秒一次，到 09:26:00 停（≈220 帧/源），远高于生产建议的 20s——**探针的目的不是采生产数据，是把源的行为看清楚**。
- **落盘**：`backend/data/raw/auction_probe/20261210/<HHMMSS>_<source>.txt` 原文 + 同目录 `frames.jsonl` 解析结果。
- **每帧记**：本地时刻、源时间戳、现价、量、额、买一价/量、卖一价/量、原始行。

### 5.3 判定清单（探针跑完按表勾）

| # | 问题 | 判据 | 若无 → 决策 |
|---|---|---|---|
| V1 | 源在竞价窗口是否更新 | 源时间戳 09:15 后变成当天并逐帧前进 | 该源淘汰，换下一个 |
| V2 | 现价是否虚拟匹配价 | 09:15–09:20 有变化、09:20–09:25 单调收敛、09:25:00 后冻结 | 只当「昨收」处理 → 该源不能做过程 |
| V3 | 量是累计还是每帧 | 09:15–09:20 是否出现下降；09:20 后是否单调不减 | 记进字段注释，二者都可存，但 `match_volume` 语义要写清 |
| V4 | 买一/卖一是否竞价盘口 | 竞价窗口内 `bid1_price/ask1_price` 是否围绕匹配价、且量非零 | 无盘口 → 未匹配量只能 NULL |
| V5 | 未匹配量能否推导 | `bid1_price == ask1_price == match_price` 的帧占比 | 占比 <50% → 放弃字段，只留 `gap` |
| V6 | 09:25 定盘对齐 | 探针最后一帧 vs 09:25:05 `auction_daily.auction_price` | 不一致 → 帧表不写「开盘价」含义，只写过程 |
| V7 | 单位 | 新浪股/元、腾讯手/万，与 `amount ≈ Σ价×量` 对拍 | 单位不对 → 按 §2.2 换算后再入库 |

**通过标准**：至少一个源同时满足 V1+V2，且 V7 对拍通过。满足后再进 P1 实现。

#### 5.3.1 实测结论（2026-12-10 09:14–09:26，`scripts/probe_auction_process.py`）

样本 10 只（含 600000/000001/300750/688981/830799），每 3 秒一帧；原始帧在
`backend/data/raw/auction_probe/20261210/`（未入库），`report.csv` 是同目录的解析结果。

| # | 结论 | 证据（600000 为主，另注 000001/688981） |
|---|---|---|
| V1 | **新浪 ✅ / 腾讯 ✅** | 新浪源时间戳 09:17:54→09:21:57→09:23:57→09:24:54 逐帧前进；腾讯 `parts[30]` 同步前进（09:17:54→09:21:54→09:23:54→09:24:57）。830799（北交所）两源都不前进，属个股问题不是源问题 |
| V2 | **新浪 ✅ / 腾讯 ✅（有波动，非严格单调）** | 新浪虚拟匹配价 10.23→10.22→10.36→10.35→10.34（09:25:00 定盘 10.34 后冻结）；腾讯现价同序列。判据里的「单调收敛」实测不成立——价格有来回，**只保证 09:25 后冻结且等于开盘价** |
| V3 | **累计量，单调不减** | 新浪买一量 37600→100000→541000→748700（股）；腾讯 376→1000→5410→7267（手），×100 后与新浪一致。窗口内两源 `[6]/[8]`（全天量）恒 0，定盘后才变成竞价成交量 |
| V4 | **是竞价盘口，但只在定盘前** | 窗口内 `bid1_price == ask1_price == 匹配价` 且两侧量相等（600000 09:22：10.22/100000 对 10.22/100000）；09:25 定盘后回到真实盘口（新浪买一 10.32/卖一 10.34，688981 09:25:02 起买一 131.000/卖一 131.200） |
| V5 | **推不出未匹配量 ❌** | 两侧量恒相等（`bid1_vol == ask1_vol`），没有「量大一侧」可推；`unmatched_volume/unmatched_side` 一律留 NULL + gap，不估算 |
| V6 | **两源开盘价一致，`auction_daily` 对拍留到 S3** | 09:25 定盘后两源 open 都是 10.34（000001 12.05）且与最后一帧匹配价一致；与 09:25:05 `auction_daily.auction_price` 的逐票对拍需要真实落库数据，S2 只有源、没有采集链路，留 S3 验收 |
| V7 | **新浪 ✅（股/元）/ 腾讯 ✅（手/万，需 ×100）** | 新浪 748700 股 × 10.34 = 7,741,558 元 = `amount` 字段（精确）；腾讯 7487 手 ×100 = 748700 股，与新浪一致；腾讯 `amount` 字段为空不落。688981 例外：新浪 34667 股 vs 腾讯 347 手 = 34700 股，**手粒度四舍五入差 33 股**（<50 股，可接受） |
| 东财 | **淘汰** | 09:14–09:26 全程 `Server disconnected without sending a response`，本机不可达 |

**结论**：新浪（主源，逐帧真值、股/元）+ 腾讯（备源，手取整）都满足 V1+V2+V7，**不需要 Plan B**。
两条实现约束由 V3/V4 推出：① `match_volume` 取「买一量」（窗口内就是虚拟匹配量，累计口径）；
② 定盘后必须改走现价/成交量（此时 6/7 已回到真实盘口，继续用会把买一当匹配价）。

### 5.4 具体步骤（Windows）

```powershell
# 前一晚：确认明天是交易日（2026-12-10 周四，本地日历无假期）
cd backend
.\.venv\Scripts\activate
python -c "import httpx, sys; print(sys.version, httpx.__version__)"  # 环境自检（探针不 import 业务模块）

# 09:10 前启动（脚本只读，不写库）
python scripts\probe_auction_process.py --until 09:26 --interval 3 --out data\raw\auction_probe\20261210

# 09:26 后看结论
python scripts\probe_auction_process.py --report data\raw\auction_probe\20261210
```

产出三张表：`source_timeline`（每源每帧的源时间戳，看是否前进）、`price_series`（现价序列）、`book_series`（买一卖一价量）。**这三张表就是 `docs/design/auction-matching-research.md` 附录 B #1/#2 的销账证据。**

### 5.5 若三个源都不可用（Plan B）

- 东财 `clist` 只给价格/量 → 退化为「全市场 20s 匹配价序列」，没有五档、没有未匹配量（字段留 NULL）。
- 若连价格都不更新 → **不做过程采集**，改为「09:20 与 09:25 各抓一次快照」（两次 `auction_daily` 风格），把 owner 的「多抓几次」降级为「两个时点」。
- 任何情况下都**不伪造**：拿不到写 `gap`，不写 0（`backend/CLAUDE.md` §3 铁律）。

---

## 6. 落地顺序（切片）

| 片 | 内容 | 依赖 | 验收 |
|---|---|---|---|
| **S0（明天）** | 跑探针，填 §5.3 表，结论回填本文 | 交易日 09:15–09:25 | V1/V2/V7 有确定答案 |
| **S1** | 迁移 `auction_frame` + ORM + 仓储 upsert/search + 单元测试（幂等/脏行/单位） | S0 | 迁移可升降级；`pytest -m "not env_data"` 绿 |
| **S2 ✅** | `AuctionProcessSourcePort` + `SinaAuctionProcessAdapter` + `TencentAuctionProcessAdapter` + `DataCapability.AUCTION_PROCESS` 注册（能力级优先序 新浪 10 → 腾讯 20） | S1 | 回放 `tests/fixtures/auction_probe_20261210/` 的 10 帧（不联网），见 `tests/test_auction_process_source.py` |
| **S3 ✅** | `CollectAuctionProcess` 用例（闸门/预算/gap/幂等）+ `main.py` 注册 interval job + 配置项（默认关闭） | S2 | 非交易日/窗口外 skipped；窗口内随 `SCHEDULER_*` 开关可控。落点：`application/collect_auction_process.py` + `main.py`（`auction-process`，`due=is_open_auction and is_trading_day`）+ `config.auction_process_enabled/…_interval_seconds/…_max_symbols`；用例测 `tests/test_collect_auction_process.py`（内存仓储模拟 S1 upsert 语义），⚠️ 09:25:00 起 `is_open_auction` 为假 → 定盘瞬间那一帧不采（`auction_daily` 09:25:05 兜住开盘价） |
| **S4 ✅** | 保留策略（30 天清理）+ `market_data_gap` 数据点登记 + 管理端数据健康可见 | S3 | 清理幂等；gap 在 `GET /admin/datasources/gaps?data_point=auction_process` 能看到。落点：`application/purge_auction_frames.py` + `main.py`（`auction-frame-purge` 04:12）+ `config.auction_frame_retention_days`；gap 侧**无需登记数据点**（`market_data_gap` 是通用表，S3 已写，管理端 `?data_point=` 直接过滤；前端无硬编码枚举） |
| **S5** | REST `GET /api/v1/market/auction/process` + MCP `auction_process_get` + 四处注册表 + 文档同步（`mcp-tools.md`/`data-model.md`/`glossary.md`/`collection-schedule.md`/`changelog.md`） | S3 | `python scripts/check_docs.py` 0 error；工具数 86 一致 |
| **S6（P2）** | 重点票 3 秒五档（`auction_frame_book`）+ `auction_frame_daily` 摘要 + 前端折线 | S5 | 由产品拍板 |

> 每片单独 PR 回 `develop`；S1 之前不改任何现有用例，`auction_daily` 链路完全不动。

---

## 7. 风险与待拍板

| # | 事项 | 影响 | 建议 |
|---|---|---|---|
| R1 | 三个源竞价窗口都不更新 | 方案退化为 Plan B（§5.5） | 先跑 S0 再投入 |
| R2 | 新浪限流/封 IP（120 只 × 50 批、20s 一轮 = 1500 请求/日） | 采集缺口 | 并发 6 已有；失败整帧记 gap；主备切换 |
| R3 | `push2` 本机经常整体不可达（`data-source-inventory.md:120`） | 东财只作兜底 | 不作为主源 |
| R4 | 存储增长 | 10GB/年 | 30 天明细 + 摘要长期（§4.5） |
| R5 | 误把竞价帧喂给 matcher | 规则错误成交 | 表隔离 + 文档写明；matcher 只读 `quote_book` |
| R6 | 「未匹配量」永远拿不到 | 字段长期 NULL | 接受；`gap` 明示；不估算 |
| **待拍板 1** | 全市场 20s 够不够 | 决定 S3 频率与成本 | 建议先 20s，观察一周再决定是否对重点票加 3s |
| **待拍板 2** | 是否发事件（如 `market.auction_jump`：09:20 前后跳变 >2% 唤醒订阅者） | 会新增事件类型与唤醒量 | 建议 P2，先只做查询工具 |
| **待拍板 3** | 明细保留 30 天 vs 120 天 | 存储 1.2GB vs 5GB | 建议 30 天 + 摘要 |

---

## 附录 A：探针脚本（建议落 `backend/scripts/probe_auction_process.py`，本片未创建）

```python
"""竞价过程探针（只读，不写库、不下单）。

用途：在 09:15–09:25 用真实源抓同一批票，回答 docs/design/auction-process-capture.md §5.3 的 V1–V7。
用法：
    python scripts/probe_auction_process.py --until 09:26 --interval 3 --out data/raw/auction_probe/20261210
    python scripts/probe_auction_process.py --report data/raw/auction_probe/20261210
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import time
from datetime import datetime
from pathlib import Path

import httpx

CODES = ["600000", "000001", "300750", "688981", "830799",
         "002594", "601318", "603259", "000651", "300059"]

SINA = "https://hq.sinajs.cn/list="
TENCENT = "https://qt.gtimg.cn/q="
EM = "https://push2.eastmoney.com/api/qt/stock/get"


def sina_symbol(code: str) -> str:
    return ("sh" if code[0] in "56" else "bj" if code[0] in "489" else "sz") + code


def em_secid(code: str) -> str:
    return ("1." if code[0] in "56" else "0." if code[0] in "03" else "0.") + code


def parse_sina(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        if "=\"" not in line:
            continue
        body = line.split('="', 1)[1].rstrip('";')
        p = body.split(",")
        if len(p) < 32:
            continue
        out.append({
            "source": "sina", "code": p[0], "name": p[0],
            "price": p[3], "prev_close": p[2], "open": p[1],
            "volume": p[8], "amount": p[9],
            "bid1_price": p[11], "bid1_vol": p[10],
            "ask1_price": p[21], "ask1_vol": p[20],
            "src_date": p[30], "src_time": p[31], "status": p[32],
        })
    return out


def parse_tencent(text: str) -> list[dict]:
    out = []
    for line in text.split(";"):
        if '="' not in line:
            continue
        p = line.split('="', 1)[1].rstrip('";\n').split("~")
        if len(p) < 40:
            continue
        out.append({
            "source": "tencent", "code": p[2], "name": p[1],
            "price": p[3], "prev_close": p[4], "open": p[5],
            "volume": p[6], "amount": p[38],
            "bid1_price": p[9], "bid1_vol": p[10],
            "ask1_price": p[19], "ask1_vol": p[20],
            "src_ts": p[30],
        })
    return out


async def fetch_sina(client: httpx.AsyncClient) -> list[dict]:
    url = SINA + ",".join(sina_symbol(c) for c in CODES)
    r = await client.get(url, headers={"Referer": "https://finance.sina.com.cn/"})
    return parse_sina(r.content.decode("gbk", "replace"))


async def fetch_tencent(client: httpx.AsyncClient) -> list[dict]:
    url = TENCENT + ",".join(sina_symbol(c) for c in CODES)
    r = await client.get(url, headers={"Referer": "https://gu.qq.com/"})
    return parse_tencent(r.content.decode("gbk", "replace"))


async def fetch_em(client: httpx.AsyncClient) -> list[dict]:
    out = []
    for code in CODES:
        try:
            r = await client.get(
                EM,
                params={"secid": em_secid(code),
                        "fields": "f43,f44,f45,f46,f47,f48,f57,f58,f60,f86,f169,f170"},
                headers={"Referer": "https://quote.eastmoney.com/"},
            )
            d = (r.json() or {}).get("data") or {}
            if d:
                out.append({"source": "eastmoney", "code": code,
                            "price": d.get("f43"), "volume": d.get("f47"),
                            "amount": d.get("f48"), "src_ts": d.get("f86")})
        except Exception as exc:  # 单票失败不影响整帧
            out.append({"source": "eastmoney", "code": code, "error": str(exc)})
    return out


async def run(until: str, interval: float, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = (out_dir / "frames.jsonl").open("a", encoding="utf-8")
    async with httpx.AsyncClient(timeout=5.0) as client:
        while datetime.now().strftime("%H:%M") <= until:
            now = datetime.now()
            if not ("09:14" <= now.strftime("%H:%M") <= until):
                await asyncio.sleep(1)
                continue
            stamp = now.strftime("%H%M%S")
            for name, fn in (("sina", fetch_sina), ("tencent", fetch_tencent), ("em", fetch_em)):
                try:
                    rows = await fn(client)
                except Exception as exc:
                    rows = [{"source": name, "error": str(exc)}]
                (out_dir / f"{stamp}_{name}.json").write_text(
                    json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
                for row in rows:
                    row["captured_at"] = now.isoformat(timespec="milliseconds")
                    frames.write(json.dumps(row, ensure_ascii=False) + "\n")
            frames.flush()
            await asyncio.sleep(max(0.0, interval - (time.time() % interval)))
    frames.close()


def report(out_dir: Path) -> None:
    rows = [json.loads(x) for x in (out_dir / "frames.jsonl").read_text(encoding="utf-8").splitlines()]
    keys = sorted({k for r in rows for k in r})
    with (out_dir / "report.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} 行 → {out_dir / 'report.csv'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", default="09:26")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--out", type=Path, default=Path("data/raw/auction_probe"))
    ap.add_argument("--report", type=Path)
    a = ap.parse_args()
    if a.report:
        report(a.report)
    else:
        asyncio.run(run(a.until, a.interval, a.out))
```

> 脚本刻意不 import 仓库模块（除路径外零依赖），避免探针被业务代码的开关/缓存干扰；`parse_sina/parse_tencent` 与适配器同口径，跑完可直接把 `price/volume/bid1/ask1` 与 `sina_auction.py`、`tencent.py` 的解析结果对拍。

## 附录 B：关键代码锚点

| 主题 | 位置 |
|---|---|
| 竞价快照表 | `backend/app/marketdata/infrastructure/models.py:549` |
| 竞价快照实体 | `backend/app/marketdata/domain/models.py:753` |
| 竞价窗口常量 | `backend/app/marketdata/application/collect_auction.py:44-45` |
| 窗口外/缺数据处置 | `collect_auction.py:110-130`、`:315-325` |
| 东财竞价源 | `backend/app/marketdata/infrastructure/auction_source.py:26-29`、`:58`、`:88` |
| 新浪竞价源 | `backend/app/marketdata/infrastructure/sina_auction.py:63-66`、`:110-160`、`:177` |
| 腾讯行情/五档 | `backend/app/marketdata/infrastructure/tencent.py:103`、`:413` |
| 东财五档不支持 | `backend/app/marketdata/infrastructure/eastmoney.py:1157` |
| 交易时段 | `backend/app/shared/kernel/time.py:112-160` |
| 调度器 API | `backend/app/system/application/scheduler.py:377-395`、`:873-890` |
| 采集注册 | `backend/app/main.py:755`、`:828-841` |
| 端口 | `backend/app/marketdata/domain/ports.py:52`、`:138`、`:425`、`:432` |
| MCP 竞价工具 | `backend/app/agent/api/mcp_server.py:1492` |
| REST 竞价 | `backend/app/marketdata/api/routes.py:687`、`:708` |
| 源能力注册 | `backend/app/marketdata/domain/source_catalog.py:149-155` |
| 盘中快照（对比范式） | `backend/app/marketdata/application/collect_snapshot.py`、`models.py:184/198` |
| 交易日历 | `backend/app/marketdata/infrastructure/holidays.json`（2026-12-10 非假期） |
| 相关文档 | `docs/collection-schedule.md:250-267`、`docs/data-model.md:381-398`、`docs/data-source-inventory.md:41/118/120/122`、`docs/design/auction-matching-research.md` 附录 B、`docs/design/marketdata-alt-source-feasibility.md` §1 |
