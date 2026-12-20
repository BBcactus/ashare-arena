---
title: 行情源拓扑调研（多源接入 / 故障转移 / 自动漂移输入）
aliases: [marketdata-source-topology, 行情源拓扑, 多源接入调研, 行情故障转移, 自动漂移]
status: draft
updated: 2026-12-02
tags: [domain/marketdata, doc/design, doc/research]
code_anchor: [backend/app/marketdata/infrastructure/registry.py, backend/app/marketdata/infrastructure/container.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/system/domain/datasource.py, backend/app/marketdata/application/sync_runner.py]
---

# 行情源拓扑调研（只读，2026-12-02）

> 目的：给「源注册表 + 健康检查 + 自动漂移」改造提供事实输入。全文只读调研，未改任何 `.py`、未跑迁移、未动库、未重启后端。
> 结论按「现状是什么 / 在哪一行 / 为什么」写；没有实测证据的地方明确标 **需实测**。

## 0. 结论先行

1. **这个项目没有用 akshare**。全仓 `akshare|tushare|baostock|efinance|adata|pywencai` 只命中 `backend/app/marketdata/domain/ports.py:3` 的一句注释；`backend/pyproject.toml:18-19` 只有 `httpx` / `pandas`。所谓「akshare 里东财接口的新浪/腾讯等价实现」在本仓不存在，实际形态是**自研 httpx Adapter 直连上游 URL + Port 能力矩阵**。
2. **采集侧主源是东财，而且是单点**。28 个采集端点里 22 个 source=eastmoney；同花顺只补「涨停原因」，资讯是财联社/华尔街见闻/同花顺，其余全部走东财（`backend/app/system/domain/datasource.py:216` 起）。
3. **真正有备源的只有 4 条链路**：实时行情（东财→腾讯）、个股日线（东财→腾讯）、指数日线（东财→腾讯→新浪）、行业板块（东财→新浪，且新浪无主力净流入）。其它数据点——竞价、涨停/炸板/跌停/强势股/封单、个股资金流、板块资金流历史、板块成分、龙虎榜、两融、外盘、分时——**没有备源**。
4. **失败处理已统一成一套语义**：adapter 内部重试 3 次 → 抛 `DataUnavailable`；上层用例转 `gap` / `missing`，不填 0；调度器把结果写 `task_run.result`；**不往业务表写 gap**（唯一的行级异常标记是 `quote_tick.etl_error`）。没有「把这次采集标成 gap 行」的通用表。
5. **可复用的雏形已经有三块**：源注册表（`registry.py` 的 `SOURCE_FACTORIES` / `CAPABILITY_FACTORIES`）、传输层熔断+限速（`circuit.py` / `ratelimit.py` / `transport.py`）、后台探活（`MarketDatasourceProber`）。缺的是：源级健康状态持久化、能力级漂移、数据行 provenance。
6. **三个结构性缺口**（这是改造方案最该先解决的）：
   - `PRIMARY_METHODS` 要求 16 个方法全实现才能当主源（`registry.py:67-83`），目前**只有东财满足**，所以 `marketdata_source` 实际上不可切换；
   - 后台端点表的 `degradation` / `max_retries` / `timeout_ms` **没有接到采集链路**，只用于展示与校验（`backend/app/marketdata` 下 grep 零命中）；真实降级链由 `MARKETDATA_FALLBACK_SOURCES` + 容器装配写死；
   - 多数业务表**没有 `source` 列**（`kline_daily` / `index_kline` / `quote_tick` / `quote_book` / `zt_pool` / `auction_daily` / `lhb_record` / `margin_trade_daily` / `pool_flow` / `overseas_kline` 都没有），一旦漂移到备源，事后无法知道某一行是谁产的。

## 1. 事实校准：源清单与「akshare」问题

### 1.1 代码里真实存在的上游源

| 源 | 适配器 | 直连域名 / 端点 | 代码位置 |
|---|---|---|---|
| 东财 push2 | `EastmoneyAdapter` | `https://push2.eastmoney.com/api/qt/{stock,ulist.np,clist}/get` | `backend/app/marketdata/infrastructure/eastmoney.py:364-367` |
| 东财 push2his | 同上 | `https://push2his.eastmoney.com/api/qt/{stock/kline,fflow/daykline}/get` | 同上 |
| 东财 push2ex | 同上 | `https://push2ex.eastmoney.com/getTopic{ZT,ZB,DT,QS}Pool` | 同上 |
| 东财 datacenter | 同上 | `https://datacenter-web.eastmoney.com/api/data/v1/get` | 同上 |
| 腾讯行情 | `TencentAdapter` | `https://qt.gtimg.cn/q=` | `tencent.py:26` |
| 腾讯日线 | 同上 | `https://web.ifzq.gtimg.cn/appstock/app/fqkline/get`；备 `https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get` | `tencent.py:31-34` |
| 新浪行业 | `SinaSectorAdapter` | `https://vip.stock.finance.sina.com.cn/q/view/newSinaHy.php?param=block` | `sina.py:26` |
| 新浪指数日线 | `SinaKlineAdapter` | `https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData` | `sina.py:27-29` |
| 同花顺涨停原因 | `ThsZtReasonAdapter` | `https://data.10jqka.com.cn/dataapi/limit_up/limit_up_pool` | `ths.py:20` |
| 财联社资讯 | `ClsNewsAdapter` | `https://www.cls.cn/v1/roll/get_roll_list` | `datasource.py:484`；`news_source.py` |
| 华尔街见闻 | `WscnNewsAdapter` | `https://api-one.wallstcn.com/apiv1/content/lives`（多域） | `datasource.py:569`；`news_source.py` |

`registry.py:44` 的内置源只有 6 个：`eastmoney / tencent / sina / ths / cls / wscn`；`tencent` 另有一个 `depth` 能力别名（`registry.py:56-61`）。插件源可经 `MARKETDATA_SOURCE_PLUGINS` 覆盖或新增（`registry.py:186-205`），这是现有「源注册表」最接近的形态。

### 1.2 为什么不能按「akshare 接口」回答

`backend/app/marketdata/domain/ports.py:1-10` 的设计目标就是「业务层不知道数据来自东财、腾讯还是 akshare」。实际实现没有任何 akshare 调用，所有字段编号（东财 `f2/f3/f12/...`）、GBK 解码（腾讯/新浪）、JSONP 拆包（新浪）都在 adapter 里手写。因此第 5 问的正确问法是：**东财直连接口对应哪些新浪/腾讯直连接口**，见第 6 节。

## 2. 源能力矩阵（代码事实）

| 能力（Port 方法） | 东财 | 腾讯 | 新浪行业 | 新浪 K 线 | 同花顺 |
|---|---|---|---|---|---|
| `get_quote` / `get_quotes` | ✅ `eastmoney.py:401/407` | ✅ `tencent.py:293/300` | ❌ | ❌ | ❌ |
| `get_kline_daily`（个股日线） | ✅ `eastmoney.py:1047` | ✅ `tencent.py:186`（无成交额） | ❌ | ❌ | ❌ |
| `get_index_kline` / `_all` | ✅ `eastmoney.py:991/1014` | ✅ `tencent.py:148/160`（约 640 根） | ❌ | ✅ `sina.py:151/157`（6 指数、1023 根、无成交额） | ❌ |
| `get_depth` / `get_depths` | ❌ 明确拒绝 `eastmoney.py:960` | ✅ `tencent.py:89/102` | ❌ | ❌ | ❌ |
| 三池 / 强势股 / 封单 | ✅ `eastmoney.py:1102-1123` | ❌ | ❌ | ❌ | ❌ |
| 排行 / 证券主数据 | ✅ `eastmoney.py:791/813/914` | ❌ | ❌ | ❌ | ❌ |
| 龙虎榜 / 席位 | ✅ `eastmoney.py:1230/1272` | ❌ | ❌ | ❌ | ❌ |
| 板块资金流 / 成分 / 历史 | ✅ `eastmoney.py:1429/1478/1537` | ❌ | ⚠️ 仅行业、仅当日、无主力净流入（`sina.py:53`） | ❌ | ❌ |
| 个股附加字段 | ✅ `eastmoney.py:478` | ❌ | ❌ | ❌ | ❌ |
| 两融 / 外盘 / 板块日线 | ✅ `eastmoney.py:1586/648` | ❌ | ❌ | ❌ | ❌ |
| 分时 / 指数分时 | ✅ `eastmoney.py:660/687` | ❌ | ❌ | ❌ | ❌ |
| 涨停原因 | ❌ | ❌ | ❌ | ❌ | ✅ `ths.py:76` |
| 交易日历（由指数日线倒推） | ✅ `eastmoney.py:2104-2142` | ✅ 可用（腾讯有沪深 300 日线） | ❌ | ✅ 可用（有 hs300） | ❌ |

结论：`PRIMARY_METHODS`（`registry.py:67-83`）列了 16 个方法，只有东财全部实现。把 `MARKETDATA_SOURCE=tencent` 会在启动时被 `require_methods` 拒绝（`registry.py:182-191`，容器调用点 `container.py:266-269`）。**「主源可换」目前只是配置项，不是可运行路径。**

## 3. 数据点逐项（取数位置 / 主备源 / 失败语义）

> 读写分离先说清楚：读接口用 `LockedFirst*`（盘后先读库、库空回源），写采集用 `source_*`（只连上游）。这条铁律在 `sync_runner.py:1-12` 和 `container.py:328-336`；2026-11-23 指数停在 11-20 就是同步误用读优先端口导致的自举。

### 3.1 个股日线 `kline_daily`

- 采集：`SyncKline` 走 `CollectDailyKline`（`container.py:504-515`）；日线区间端口 `EastmoneyAdapter.get_daily_kline`（`eastmoney.py:1047`，`fqt=0` 不复权主列，`klt=101`）。
- 主源：东财 `push2his/api/qt/stock/kline/get`；备源：腾讯 `get_kline_daily`（`tencent.py:186`）。链路在容器里是 `FallbackKlinePort(东财, 腾讯, 新浪)`（`container.py:333-336`），但新浪没有 `get_kline_daily`，`_try` 会跳过（`fallback.py:52-63`），所以**个股日线实际只有东财→腾讯两级**，且腾讯日线无成交额。
- 失败：`_fetch_kline` 空结果抛 `DataUnavailable`（`eastmoney.py:1076` 起）；`CollectDailyKline` 逐只捕获，记 `gaps`，不写 0（`collect_daily_kline.py:286-290`）；量级守卫在 `:208-213`。
- 读取：`GetKline`（`get_quote.py:114`）→ `LockedFirstKline(DbKlineAdapter, source_kline_port)`（`container.py:354-357`）。
- provenance：`KlineDaily` 无 `source` 列（`models.py:63-104`）。

### 3.2 指数 `index_kline` / 实时指数

- 全历史采集：`SyncIndexKline`（`sync.py:161`）→ `source_kline_port`（`container.py:336`，`FallbackKlinePort` 东财→腾讯→新浪）。东财分页 `get_index_kline_all`（`eastmoney.py:1014`）；腾讯 `fqkline`（`tencent.py:160`）；新浪 `getKLineData`（`sina.py:157`）。
- 历史不完整判定：`FallbackKlinePort.get_index_kline_all` 少于 100 根视为该源不可用继续下一源（`fallback.py:75-90`），这是为「腾讯北证 50 只回 1 根」写的（`docs/data-source-inventory.md:125`）。
- 实时顶栏：`IndexQuoteCache(eastmoney.fetch_index_quotes, prefetch=全指数目录)`（`container.py:464-466`），10s 进程级 TTL（`index_quotes.py:35`）；`fetch_index_quotes` 直取上游不吃适配器缓存（`eastmoney.py:439-449`）。`index_quote_source` 固定腾讯（`container.py:292`），只在 `list_indexes` 不可用时兜底（`market_feed.py:71-77`）。
- 读取：`GetIndexKline`（`get_quote.py:147`），国内读 `index_kline`、外盘读 `overseas_kline`；周期非 1d 返回 gap。
- provenance：`IndexKline` 无 `source` 列（`models.py:105-124`）。

### 3.3 五档 `quote_book` / `get_depth`

- 唯一源：腾讯 `qt.gtimg.cn/q=`，`TencentAdapter.get_depth`（`tencent.py:89`）与批量 `get_depths`（`tencent.py:102`，单请求 ≤50 只，与批量行情共用响应）。
- 东财明确不提供：`EastmoneyAdapter.get_depth` 直接抛「东财不返回五档」（`eastmoney.py:960`）。
- 采集：盘中快照 `CollectQuoteSnapshot._collect_books`（`collect_snapshot.py:220`），`depth_batch_port=None` 时只落 tick 并记 `snapshot:depth_source_unavailable`（`collect_snapshot.py:224-229`）。
- 读取：`GetDepth`（`get_quote.py:95`）→ `depth_port`（`container.py:275-289`）。
- **无备源**：`datasource.py` 的 depth 端点 note 明写「新浪适配器只覆盖指数 K 线，五档降级链只有腾讯，缺口记 roadmap」（`datasource.py:527-529` 附近）；`tencent.py:5` 注释「新浪 `hq.sinajs.cn` 可作兜底（后续补）」**未实现**。文档 `docs/data-source-port.md:86` 与 `docs/trading-engine.md:310` 声称新浪兜底，属**文档漂移**。
- provenance：`QuoteBook` / `QuoteTick` 无 `source` 列；`QuoteTick` 有 `etl_error`（`models.py:141`）。

### 3.4 竞价 `auction_daily`

- 采集：`CollectAuctionSnapshot`（`collect_auction.py:83`）→ `EastmoneyAuctionAdapter.fetch_auction`（`auction_source.py:98/104`），上游 `push2/api/qt/clist/get`（`auction_source.py:24`），全市场一次翻页。
- 无备源：容器把 `auction_source` 写死 `EastmoneyAuctionAdapter`（`container.py:314`），**不读 `MARKETDATA_SOURCE`**；`datasource.py` auction 端点也没有 `degradation_opts`。
- 失败：单页失败跳过继续（宁可少几只，`auction_source.py:104-122`）；全部无有效数据 → `DataUnavailable`；采集用例捕获 `Exception` 记 `auction:fetch_failed:<类型>`，且窗口外直接 `skipped("outside_auction_window")`（`collect_auction.py:87-96`）。空值入库 NULL、量有 `volume_unit_gap`（`collect_auction.py:112-121`）。
- 重试：`_fetch_page` 内部 3 次，`UpstreamBlocked` 不重试（`auction_source.py:138-157`）；调度层通过 `RETRYABLE_SKIPS` 在 09:25–09:31 每 20s 重试（`scheduler.py:67-80`）。
- provenance：`AuctionDaily` 无 `source` 列（`models.py:433-459`）。

### 3.5 涨停 / 炸板 / 跌停 / 强势股 / 封单

- 采集：`SyncPools`（`sync.py:53`）、`SyncSprintPool`（`sync.py:97`）、`SyncSealSnapshot`（`sync_extras.py:305`），走 `container.source_snapshot_port = primary`（`container.py:334/431-434`）→ `EastmoneyAdapter.get_zt_pool/get_zb_pool/get_dt_pool/get_sprint_pool`（`eastmoney.py:1102/1109/1116/1123`），上游 `push2ex/getTopic{ZT,ZB,DT,QS}Pool`。
- 主源：东财；**无备源**（同花顺只提供涨停原因，不提供池子；`datasource.py:216` 三池端点没有 degradation）。
- 失败：首页 `data=None` → `DataUnavailable`「可能非交易日或超 15 日回溯」；分页不完整也抛（`_fetch_pool_items`，`eastmoney.py:1134` 起）；`SyncPools` 把异常转 `gaps`、空池转 gap「非交易日或数据未就绪」（`sync.py:71-81`）；`SyncSprintPool` 空 → missing（`sync.py:114-117`）。
- 封单：`SyncSealSnapshot` 复用 `GetZtPool` 结果（`sync_extras.py:305`），时点 10:00/11:00/13:30/14:30/15:00（`scheduler.py` Job 注册处）。
- provenance：`ZtPool/ZbPool/DtPool` 继承 `_PoolColumns`，**无 `source` 列**（`models.py:180-225`）；`SprintPool` 有 `source`（`models.py:245`）；`SealSnapshot` 有 `source`（`models.py:563`）。

### 3.6 个股资金流 `stock_flow` / 盘中 `flow_tick`

- 采集：`SyncStockFlows`（`sync_extras.py:131`）→ `EastmoneyAdapter.get_stock_flows`（`eastmoney.py:525`），上游 `push2/api/qt/ulist.np/get`，100 只/批；盘中 `get_market_flow_ticks`（`eastmoney.py:562`）。
- 主源：东财；**无备源**（datasource flows 端点无 degradation）。
- 失败语义（值得复用）：`get_stock_flows` 单批断连只 `failures += 1` 继续下一批，**全部失败才抛**（`eastmoney.py:525-560`）；`get_market_flow_ticks` 按「拍」失败，空拍抛 `DataUnavailable` 让上层记 stale 而不是写空快照（`eastmoney.py:562-610`）。`SyncStockFlows` 全空 → missing，部分缺失写 gaps（`sync_extras.py:150-183`）。
- provenance：`StockFlow` 无 `source` 列（`models.py:617-634`）。

### 3.7 板块：日线 / 资金流 / 历史 / 成分 / 池内资金流

- 板块日线：`SyncSectorDaily`（`sync.py:129`）→ `get_sector_flow`（`eastmoney.py:1429`，`clist/get`）；行业可降级新浪 `SinaSectorAdapter.get_sector_flow`（`sina.py:53`，仅行业、仅当日、无主力净流入），装配在 `container.py:381` 的 `LocalSectorFlowAdapter`。
- 板块资金流历史：`SyncSectorFlowHistory`（`sync.py:262`）→ `get_sector_flow_history`（`eastmoney.py:1537`），**必须走 `fflow/daykline/get`**（板块 `kline/get` 的 f62 恒 0）；无备源。
- 板块成分：`SyncSectorMembers`（`sync.py:372`）→ `get_sector_members`（`eastmoney.py:1478`，`clist/get`）；无备源。
- 池内资金流：`SyncPoolFlow`（`sync_daily_tables.py:270`）是纯派生（读已落库的池子/个股资金流/板块资金流/成分），不打上游。
- 失败：单板块失败记 gap 继续，全空 missing（`sync.py:144-152`、`:351`、`:375` 附近）。
- provenance：`SectorFlowDaily` 有 `source`（`models.py:323`）；`SectorDaily` / `SectorMember` / `PoolFlow` 无 `source`。

### 3.8 龙虎榜 `lhb_record` / `lhb_seat` / `lhb_seat_stats`

- 采集：`SyncLhb`（`sync.py:202`）→ `get_dragon_tiger`（`eastmoney.py:1230`）/`get_lhb_detail`（`eastmoney.py:1272`），上游 datacenter 三张报表（`RPT_DAILYBILLBOARD_DETAILSNEW` + 买卖席位）。
- 主源：东财；**无备源**。
- 失败：`result=None` → `DataUnavailable`「尚未公布或无数据」；`SyncLhb` 空 → missing（`sync.py:227-230`）；调度器把空转 `skipped="empty"`，17:00–20:00 每 5 分钟继续轮询（`scheduler.py:60-62/642-653`），当天落库即停。这是「调度层重试」最典型的实现。
- provenance：`LhbRecord` / `LhbSeat` 无 `source` 列（`models.py:461-518`）；`lhb_seat_alias` 等派生表有 `source`。

### 3.9 外盘 `overseas_kline`

- 采集：`SyncOverseasKline`（`sync_extras.py:411`）→ `EastmoneyAdapter.get_overseas_kline`（`eastmoney.py:648`），`kline/get` + `fqt=0`；涨跌幅由用例用 close 自算（上游 f58 无方向）。
- 主源：东财；**无备源**。失败逐条记 gaps，全空 missing（`sync_extras.py:423-447`）。
- 读取：`GetOverseas` 只读库，不打上游。
- provenance：`OverseasKline` 无 `source` 列（`models.py:678-699`）。

### 3.10 分时 `kline_minute` / 实时分时

- 采集：`SyncMinuteBars`（`sync_extras.py:238`）→ `EastmoneyAdapter.get_minute_bars(klt=5)`（`eastmoney.py:660`），`kline/get`，`fqt=1`，并发闸 `Semaphore(4)`（`eastmoney.py:132/395`）。
- 实时读取：`GetMinuteBars`（`get_minute.py:42/57`）→ primary（东财）`klt=1/5`；历史先读 `kline_minute`，库空回退实时。**分时没有备源**：`get_minute.py:95` 只捕获异常返回空 evidence，`kline_port` 仅用于取昨收。
- 指数分时：`GetIndexMinuteBars`（`get_index_minute.py`）同样走 primary，`klt=1` 上游只回最近一个交易日（`eastmoney.py:687` docstring）。
- 失败：`_from_port` 捕获 `DataUnavailable` 与所有异常 → 空 + evidence，不抛穿 agent（`get_minute.py:95`）；同步侧逐只失败跳过，全失败 missing（`sync_extras.py:258-290`）。
- provenance：`KlineMinute` 有 `source`（`models.py:583`）。

### 3.11 两融 `margin_trade_daily`（附加）

- 采集：`SyncMarginTrade`（`sync_daily_tables.py:184`）→ `get_margin_trades`（`eastmoney.py:1586`），datacenter `RPTA_RZRQ_LSHJ` 最近 5 个交易日逐行 upsert；T+1 发布。
- 无备源；失败 missing，北向/额度/标的数记结构性 gaps（`sync_daily_tables.py:211-247`）。
- provenance：无 `source` 列（`models.py:635-651`）。

### 3.12 资讯 `news`（附加，非行情）

- 三源：财联社 / 华尔街见闻 / 同花顺，顺序由 `MARKETDATA_NEWS_SOURCES` 决定（`config.py:38`，容器 `container.py:301-312`）。
- 每个适配器自带 3 次重试（`news_source.py:130-144`），华尔街见闻多域时每域只试一次（`news_source.py:390`）；单源失败隔离。
- provenance：`News.source` 有值（`models.py:423`）。

## 4. 采集失败处理现状（分层）

### 4.1 传输层：熔断 + 限速（已有，按 host）

- 共享一个 `httpx.AsyncClient`：`RateLimitTransport` 在内、`CircuitBreakerTransport` 在外（`transport.py:58-63`）。
- 熔断：按 host，默认 3 次失败 / 60s 冷却（`circuit.py:33-34`），429 与所有 5xx 都算失败（`circuit.py:39`）；冷却期 `before_call` 抛 `SourceCoolingDown`（继承 `httpx.ConnectError`，`circuit.py:56`），half-open 只放一个探针（`circuit.py:100-118`）。`UpstreamBlocked`（主动拦截）不计失败、不重试（`circuit.py:42`）。
- 限速：按 host 令牌桶 8/s、burst 16、排队上限 2s（`config.py:52-54`；`ratelimit.py`）；排不上抛 `UpstreamRateLimited`。
- 效果（docs 实测）：上游全 reset 时从 162 次/分降到 3 次/60s（`docs/data-source-adapter.md:223`）。

### 4.2 适配器层：重试 3 次，指数退避

- 东财 `_get_json`（`eastmoney.py:1637-1673`）：3 次；`0.3*2^(n-1)` 退避；429 立即 `DataUnavailable(code="rate_limited")`；`UpstreamBlocked` 直接 break；HTTP/JSON 错误继续重试；最终 `DataUnavailable("东财接口不可用: <endpoint>（<last_error>）")`。
- 同花顺 `_get`（`ths.py:110-130`）：3 次、0.6s 线性退避、`UpstreamBlocked` 不重试。
- 竞价 `_fetch_page`（`auction_source.py:138-157`）：同上。
- 资讯 `_fetch_json`（`news_source.py:130-144`）：3 次。
- 腾讯 `_fetch_text`（`tencent.py:134-145`）：**没有应用层重试**，只有 httpx transport 的 `retries=1`（仅连接错误，`transport.py:36`）和日线主备双 host（`tencent.py:201-231`）。
- 新浪两个 adapter：**没有重试**，`httpx.HTTPError` 直接 `DataUnavailable`（`sina.py:157-177`、`sina.py:69-88`）。

### 4.3 组合层：降级链

- `FallbackQuotePort`：主源 `DataUnavailable` 或批量结果为空 → 切备源（`fallback.py:16-38`）。
- `FallbackKlinePort`：按顺序试，首个成功接手；某源没有该方法就跳过；全失败抛 `DataUnavailable`（`fallback.py:41-90`）。
- 装配：`quote_ports=[primary]+fallback 中支持 get_quote 的源`（新浪不支持，所以实际是东财→腾讯）；`kline_ports=[primary]+支持 get_index_kline 的源`（实际东财→腾讯→新浪）（`container.py:318-336`）。
- 注意：降级链只看 `DataUnavailable`，**不捕获其它异常**；`get_quote` 的空结果也不触发降级（只有 `get_quotes` 空结果触发，`fallback.py:30-38`）。

### 4.4 用例层：转 gap / missing，不填 0

- 读行情：`GetQuote`/`GetQuotes`/`GetDepth`/`GetKline` 捕获 `DataUnavailable` → `missing(...)`，空值也 missing（`get_quote.py:26-195`）。
- 同步：每个 `Sync*` 捕获 `DataUnavailable`/`InvalidArgument`，返回 `{fact, gap, as_of}`；全空才 `missing`。例：`sync.py:53-95`（池子）、`sync.py:202-260`（LHB）、`sync_extras.py:131-183`（资金流）、`sync_daily_tables.py:184-247`（两融）。
- `collect_*`（盘中）：不走 ToolResult，返回 dict + `gaps` 列表；`CollectQuoteSnapshot` 对行情/五档分别记 `snapshot:quote_batch_failed` / `snapshot:depth_batch_failed` / `quote_stale` / `book_missing`（`collect_snapshot.py:187-260`）。

### 4.5 调度层：task_run + 可重试跳过

- 每次任务 `_record_start` / `_record_end` 落 `task_run`（`scheduler.py:312-360`；表 `system/infrastructure/models.py:19-39`），`result` 是 JSONB，存 `{fact,gap,as_of}`。
- `_needs_another_round`（`scheduler.py:67-80`）：预算型 `stopped=budget` 且 `inserted>0` 续跑；`skipped ∈ RETRYABLE_SKIPS`（竞价窗口）续跑。
- 龙虎榜 17:00–20:00 每 5 分钟轮询，空列表记 `skipped="empty"`，不算失败；20:00 仍无 → 数据健康亮异常（`scheduler.py:60-62/642-653`）。
- 进程重启后从 `task_run` 恢复「今天已成功跑过」的任务，读不到就暂停自动补跑（`scheduler.py:382-395`）。

### 4.6 gap 落在哪：只在 `task_run.result`，不在业务表

- 业务表里没有通用 `gap` 列；唯一行级异常标记是 `quote_tick.etl_error`（`models.py:141`，写入 `quote_snapshot_repository.py:45`）。
- 其余「缺」用 NULL 表达（如竞价空值、日线早期无成交额），并在 `ingested_at` 上体现采集时间。
- 因此**事后无法按表统计「今天哪些行是 gap」**，只能查 `task_run.result->'gap'`。

### 4.7 窗口/轮询型重试（不是 adapter 重试）

| 数据点 | 重试方式 | 证据 |
|---|---|---|
| 竞价 | 09:25–09:31 窗口内每 20s 重跑，窗口外 `skipped` 收敛 | `collect_auction.py:87`；`scheduler.py:67-80` |
| 龙虎榜 | 17:00–20:00 每 300s 轮询，落库即停 | `scheduler.py:60-62/642-653` |
| 日线回补 | 预算型续跑（`stopped=budget` + `inserted>0`） | `scheduler.py:67-80` |
| 盘中快照 | 30s 固定间隔（下限 10s） | `datasource.py` quote_snapshot 端点 |

## 5. 单位现状（% vs ratio）

### 5.1 全库约定

- 所有 `*_pct` 业务列一律 **ratio**（`0.0123 = +1.23%`），价格元、数量股、金额元；`docs/data-source-port.md:5`、`docs/data-source-adapter.md:131-152`、`models.py:1-6`。
- 比例列类型 `RATIO` = `Decimal(5,4)`（`models.py` 顶部常量），所以最多 4 位小数；东财换算两套：
  - `_ratio`：÷100、4 位、**缺值当 0**（龙虎榜等可缺字段），`eastmoney.py:183-188`；
  - `_percent_to_ratio`：÷100、6 位、**缺值 None**（盘中逐只快照），`eastmoney.py:191-196`。
  这两套口径并存，是单位层面唯一需要标注的不一致点；两者都输出 ratio，不会出现 12.34 这种百分数入库。

### 5.2 各源换算

| 源 | 涨跌幅 | 成交量 | 成交额 | 证据 |
|---|---|---|---|---|
| 东财 | `f3/100` 等显式 ÷100 | 手 ×100 → 股 | 元 | `eastmoney.py:1712/1757/1813/1899/1958-2064` |
| 腾讯 | `/100` | `int * 100`，**68 开头（科创）原生是股不再乘** | 元 | `tencent.py:267/289/356/365` |
| 腾讯五档 | — | `qty * 100` → 股 | — | `tencent.py:404-408` |
| 新浪行业 | `/100` | 股（不乘） | 元 | `sina.py:124-126` |
| 新浪指数 | — | 股（不乘） | 无（NULL） | `sina.py:175-205` |
| 同花顺原因 | 无涨跌幅字段 | — | — | `ths.py:parse_zt_reason` |
| 竞价 | `/100` | 手 ×100 → 股 | 元 | `auction_source.py:76/84` |

### 5.3 历史踩坑（已修，供漂移方案参考）

| 事故 | 根因 | 修法 | 证据 |
|---|---|---|---|
| 竞价量小 100 倍 | 适配器漏乘 100，按手入库 | `auction_volume=int(volume*100)` | `auction_source.py:84`；`docs/changelog.md` item 181 |
| 两融余额大 1e8 | 旧 importer 写亿元，新生产者写元 | 一次性 ×1e8 迁移脚本 | `backend/scripts/fix_margin_history_units.py:1-15` |
| 情绪溢价率大 100 倍 | 旧引擎写百分数（-3.4 被读成 -340%） | 2026-11-23 前百分数 → ratio 归一 | `backend/scripts/normalize_pct_columns.py:1-15` |
| 盘口数量大 100 倍 | 腾讯是手、新浪是股 | 统一转股 | `docs/data-source-adapter.md:339` |

**结论**：单位总体统一为 ratio/股/元；漂移改造必须保留每个 adapter 的「源原生单位 → 标准单位」换算边界，不能把换算下沉到通用层，否则腾讯科创 68 和东财手/股的口径差会再次出错。

## 6. 东财 ↔ 新浪/腾讯等价接口矩阵

> 说明：本仓没有 akshare，下表左列是**本仓实际调用的东财端点**；右列是「本仓已实现 / 公开已知 / 需实测」的替代。

### 6.1 本仓已实现且有备源的

| 数据点 | 东财端点 | 腾讯 | 新浪 | 覆盖差异 |
|---|---|---|---|---|
| 实时行情 | `push2/api/qt/ulist.np/get`（`eastmoney.py:407`） | `qt.gtimg.cn/q=`（`tencent.py:293/300`） | 未实现（`hq.sinajs.cn` 只在注释里，`tencent.py:5`） | 腾讯单请求 ≤50 只；科创 f6 单位是股 |
| 个股日线 | `push2his/api/qt/stock/kline/get`（`eastmoney.py:1047`） | `web.ifzq.gtimg.cn/appstock/app/fqkline/get`（`tencent.py:186`） | 未实现 | 腾讯无成交额，最多约 640 根，只日线 |
| 指数日线 | `push2his/.../kline/get`（`eastmoney.py:991/1014`） | 同上（`tencent.py:148/160`） | `CN_MarketDataService.getKLineData`（`sina.py:151/157`） | 新浪仅 6 指数、1023 根、无成交额；腾讯北证 50 只回 1 根 |
| 行业板块 | `push2/api/qt/clist/get`（`eastmoney.py:1429`） | 未实现 | `newSinaHy.php?param=block`（`sina.py:53`） | 新浪仅行业、仅当日、无主力净流入/涨停家数/概念 |

### 6.2 代码里没有等价实现、需实测的

| 数据点 | 东财端点 | 候选替代 | 状态 |
|---|---|---|---|
| 涨停/炸板/跌停/强势股池 | `push2ex/getTopic{ZT,ZB,DT,QS}Pool` | 同花顺涨停揭秘只给原因与部分字段（`ths.py`），不给完整池；新浪/腾讯公开端点是否存在需实测 | **需实测** |
| 封单快照 | 复用 `getTopicZTPool` | 腾讯五档可推算封单（买一量×价），但口径与东财「封单额」不同 | **需实测 + 口径对齐** |
| 个股资金流 | `push2/api/qt/ulist.np/get`（f62/f184…） | 腾讯/新浪公开接口是否有主力净流入需实测；东财 f62 是当日累计、隔日归零 | **需实测** |
| 板块资金流历史 | `push2his/api/qt/stock/fflow/daykline/get` | 新浪只有当日行业快照，无历史；腾讯未发现等价 | **需实测** |
| 板块成分 | `push2/api/qt/clist/get`（fs=b:BKxxxx） | 新浪行业有成分但只有行业、无概念；东财概念重叠口径需保留 | **需实测** |
| 龙虎榜 | `datacenter-web/api/data/v1/get` 三报表 | 交易所官网有原始披露；新浪/腾讯是否有稳定 JSON 需实测 | **需实测** |
| 两融 | `datacenter RPTA_RZRQ_LSHJ` | 交易所官网/沪深两融每日文件；需实测解析成本 | **需实测** |
| 外盘指数 | `push2his kline/get`（secid=100.NASDAQ 等） | 腾讯 `qt.gtimg.cn` 有外盘报价，但日线历史接口未在本仓实现 | **需实测** |
| 分时/指数分时 | `push2his stock/kline/get klt=1/5` | 东财 `trends2/get`（本仓未接，`docs/data-source-inventory.md:35`）；腾讯分时接口未在本仓实现 | **需实测** |
| 集合竞价 | `push2/api/qt/clist/get` | 腾讯 `qt.gtimg.cn` 09:25 后含竞价成交，但全市场快照需自行聚合 | **需实测 + 聚合成本** |
| 交易日历 | 由 `hs300` 指数日线倒推 | 腾讯/新浪的 hs300 日线都可用，已天然可替代 | 可用（`eastmoney.py:2130-2142`） |

### 6.3 结论

- **能立刻双源的只有行情/K 线/行业板块**；池子、资金流、LHB、两融、外盘、竞价这些「东财口径强绑定」的数据点，短期没有零成本备源，改造重点应是「失败可见 + 自动重试 + 人工/规则切源」，而不是假装能无缝漂移。
- 若要接新浪五档，最小实现是 `hq.sinajs.cn/list=sh600000`（GBK，需 Referer），字段是「卖五…卖一/买一…买五」共 20 档量价；本仓只差一个 `get_depth` 实现。**需实测**确认限流与字段稳定性。

## 7. 现有可复用的「健康检查 / 重试 / 降级」雏形

| 能力 | 现状 | 位置 | 可直接复用的部分 |
|---|---|---|---|
| 源注册表 | `SOURCE_FACTORIES` + `CAPABILITY_FACTORIES` + `MARKETDATA_SOURCE_PLUGINS` | `registry.py:44-61/186-205` | 源名 → 类；能力 → 类；未知源明确报错 |
| 能力声明 | `PRIMARY_METHODS` / `QUOTE_METHODS` / `KLINE_METHODS` / `NEWS_METHODS` / `DEPTH_METHODS` | `registry.py:67-88` | `supports()` 动态判定；可扩展成「按数据点声明能力」 |
| 降级链 | `FallbackQuotePort` / `FallbackKlinePort` + 容器按能力挑源 | `fallback.py`；`container.py:318-336` | 顺序试、首个成功接手、全失败抛 |
| 熔断 | 按 host、3 次/60s、half-open 单探针 | `circuit.py:33-144` | 可直接给新源复用，不需要改 adapter |
| 限速 | 按 host 令牌桶、排队上限 | `ratelimit.py`；`config.py:52-54` | 同上 |
| 探活 | `MarketDatasourceProber.probe`，按端点调一次适配器，返回延迟/ok/错误样例，**不落库** | `datasource_probe.py:50-77`；`admin_datasource_routes.py:115` | 现成的「健康检查」入口；缺持久化与定时化 |
| 端点注册表 | 28 个 `EndpointSpec`（时点/间隔/超时/重试/降级/探针） | `datasource.py:216-573` | 现成的「源→端点→任务」元数据；缺运行时消费 |
| 任务健康 | `task_run`（running/ok/error + result JSONB + 耗时） | `system/infrastructure/models.py:19-39`；`scheduler.py:529-570` | 现成的采集结果历史；缺「源级聚合」 |
| 数据健康 | 表级新鲜度/覆盖率 + 修复闭环 | `system/application/data_health.py:90`；`data_repair.py:127/383` | 现成的「缺数据 → 重跑哪个 what」映射 |
| 缓存 | `IndexQuoteCache` 10s single-flight；`TTLCache` 进程内 | `index_quotes.py:35`；`shared/infra/cache.py` | 可给健康检查结果做短缓存，避免探活打爆上游 |

## 8. 缺口与改造输入（供下一步方案）

### 8.1 源注册表：三套「源」定义在漂移

1. **容器运行时**：`settings.marketdata_source` / `marketdata_depth_source` / `marketdata_news_sources` / `marketdata_fallback_sources`（`config.py:36-41`），真正决定取数。
2. **后台端点表**：`system/domain/datasource.py:216` 的 28 个 `EndpointSpec`，决定「数据接口」页展示、探活、手动采集、时点/间隔。
3. **适配器能力**：`registry.py` 的 `SOURCE_FACTORIES` / `CAPABILITY_FACTORIES` / `*_METHODS`。

这三套没有单一事实源：端点表写了 `degradation=("tencent","sina")`（`datasource.py:366/538`），但采集链路实际用的是 `MARKETDATA_FALLBACK_SOURCES`（`config.py:39`）；后台改 `degradation` 只写配置表并做校验（`datasource.py:662/747-763`），`backend/app/marketdata` 下没有任何读取。**改造第一件事应是让端点表与容器装配共用同一份源能力声明。**

### 8.2 健康检查：有探针，没有状态

- `MarketDatasourceProber` 只在管理员点「探活」时跑一次，结果不落库（`admin_datasource_routes.py:115`；`datasource_probe.py:50`）。
- `GetDatasourceHealth` 读的是 `task_run` 最近结果（`datasource.py` / `datasources.py:499`），是**任务级**而不是**源级**：同一个东财 host 挂了，22 个端点会各自报错，但看不到「东财这个源整体不可用」。
- 熔断器状态在进程内（`circuit.py`），重启即丢，也没有暴露成指标/接口。
- 缺：`source_health`（source, capability, status, latency_p95, error_rate, last_ok_at, cooldown_until）持久化 + 定时探活 + 与熔断器共享状态。

### 8.3 漂移：没有「按数据点选源」的运行时机制

- 现在的漂移是**编译期/启动期**写死的：容器启动时按 `support` 挑一次，之后不会变（`container.py:318-336`）。
- `FallbackQuotePort` / `FallbackKlinePort` 是**请求级**漂移，只覆盖 4 条链路；池子/资金流/LHB/两融/外盘/竞价/分时没有 port 组合，失败直接 gap。
- 没有「源健康分 / 优先级 / 冷却后回切 / 半开探测」的通用调度；熔断只按 host 拦截，不改变「用哪个源」。
- 缺：能力级 `SourceRouter`（capability → 有序源列表 + 健康权重），以及「漂移到备源后写哪张表、怎么标记」的契约。

### 8.4 数据 provenance：多数表无 `source`

有 `source` 列的表：`sprint_pool`（`models.py:247`）、`zt_reason`（`:266`）、`sector_flow_daily`（`:323`）、`news`（`:423`）、`seal_snapshot`（`:563`）、`kline_minute`（`:583`）、`stock_theme`（`:599`）、LHB 别名派生表（`:800/816/858`）。
没有 `source` 列的表：`kline_daily`、`index_kline`、`quote_tick`、`quote_book`、`zt_pool/zb_pool/dt_pool`、`auction_daily`、`sector_daily`、`sector_member`、`stock_flow`、`lhb_record/lhb_seat`、`margin_trade_daily`、`pool_flow`、`overseas_kline`、`emotion_daily`。
→ 一旦漂移到腾讯/新浪，**无法知道某一行是谁产的**，也无法做「同一天两源对拍」。改造若要支持漂移，至少要先给这些表加 `source`（或统一的 `ingested_source` 旁路表）。

### 8.5 失败可见性：gap 不落业务表

- `task_run.result` 有 gap，但它是 JSONB、按任务聚合，不能按股票/交易日查；`quote_tick.etl_error` 是唯一行级标记。
- 对「某只票今天没有日线」这种问题，只能靠 `data_health` 的覆盖率表反推，不能直接查「gap 行」。
- 改造若要做「漂移后对账」，需要一张 `collect_gap`（或 `source_attempt`）表：`trade_date, data_point, code, source, error_type, attempt, first_seen, last_seen`。

### 8.6 单位：换算边界要留在 adapter

- 见第 5 节：ratio/股/元已统一，但东财 `_ratio`（缺值 0）与 `_percent_to_ratio`（缺值 None）并存；腾讯 68 开头量单位特殊；新浪无成交额。漂移时如果换源，**必须逐字段核对单位**，不能假设「同一个 Port 方法返回同一单位」——现有 `FallbackKlinePort` 就把「东财有成交额、腾讯没有、新浪也没有」直接混在一条链里（`fallback.py:49-90`），下游 `amount=None` 是预期行为。

## 9. 证据复核命令

```bash
# 1) 确认没有 akshare
grep -rn "akshare\|tushare\|baostock\|efinance\|adata\|pywencai" backend --include=*.py --include=*.toml

# 2) 源注册表与能力
sed -n '40,95p' backend/app/marketdata/infrastructure/registry.py

# 3) 容器装配（主源/备源/读写分离）
sed -n '230,360p' backend/app/marketdata/infrastructure/container.py

# 4) 端点表（28 个）
sed -n '216,575p' backend/app/system/domain/datasource.py

# 5) 东财失败处理
sed -n '1637,1675p' backend/app/marketdata/infrastructure/eastmoney.py

# 6) 熔断/限速/降级
sed -n '33,145p' backend/app/marketdata/infrastructure/circuit.py
sed -n '16,90p' backend/app/marketdata/infrastructure/fallback.py

# 7) provenance 列
grep -n "source:" backend/app/marketdata/infrastructure/models.py

# 8) 单位换算
grep -n "_ratio\|_percent_to_ratio\|\* 100\|\* HUNDRED\|/ 100\|/ Decimal(100)" \
  backend/app/marketdata/infrastructure/{eastmoney,tencent,sina,auction_source}.py
```

## 10. 一句话给下一步

**现状不是「多源已接、只缺漂移」，而是「一条东财主链 + 四条局部降级 + 一套现成的注册表/熔断/探活底座」。** 改造应先把「端点表、容器配置、适配器能力」合成单一源注册表，再补源级健康持久化与能力级路由；在没有等价源的池子/资金流/LHB/两融/外盘/竞价上，先把失败可见性和调度重试做扎实，再谈自动漂移。
