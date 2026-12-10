---
title: 数据源适配器接口
aliases: [Data Source Port, 数据源接口]
status: stable
updated: 2026-11-23
tags: [doc/spec, domain/marketdata]
code_anchor: [backend/app/marketdata]
---

# 数据源适配器接口（Port 定义）

> marketdata 领域的核心：「统一数据标准（Port）+ 数据源适配器（Adapter）可切换」。主源=东财公开接口，akshare 备用，未来接 level2。**Port 定义不好，换数据源要改所有下游**——本文是防跑偏的接口锚点。
>
> **想接自己的源**：看接入指南 `data-source-adapter.md`（六步、字段契约、降级链、验证方式）。本文只讲接口设计与硬约束。

## 一、Port 设计原则（五条）

1. **domain 定义 Port（抽象接口），infrastructure 实现 Adapter**。业务层只依赖 Port，不知道数据来自东财还是 akshare。
2. 所有返回统一 `{fact, gap, evidence, as_of}`；**缺数据写 gap，不当 0、不放行**（对齐 `risk-control.md`「拒单而不是事后解释」）。
3. 时间戳双戳：`as_of`（事实时点）+ `ingested_at`（入库时点），见 `time-semantics.md`。
4. 类型统一：价格 `Decimal(10,3)`、数量 `int`（股）、比例 `Decimal(5,4)` 且按 **ratio**（0.0123=+1.23%）、时间戳带时区。
5. **可重放**：原始响应先落盘（raw jsonl），再从 raw 解析入库，给定「2026-11-12 10:30」能从 raw 重建当时数据。

## 二、Port 接口定义（domain 层抽象）

`marketdata/domain/ports.py` 现有 **16 个** `@runtime_checkable Protocol`。用例只依赖这些接口，装配由注册表 + 容器完成（`infrastructure/registry.py` / `container.py`）。

> `MinutePort` 原先定义在 `application/sync_extras.py` 里（只有采集用例用它），2026-11-23 加个股分时图时上移到 `domain/ports.py`：`api` 层的路由也要经用例读它，按分层「端口住 domain」归位。签名一字未改（`get_minute_bars(code, *, klt=5, count=240) -> list[MinuteBar]`），`EastmoneyAdapter` 仍自动满足协议。

| Port | 方法 | 职责 |
|---|---|---|
| `QuotePort` | `get_quote` / `get_quotes` | 实时行情 |
| `ZtReasonPort` | `get_zt_reasons` | 涨停原因（同花顺涨停揭秘） |
| `StockProfilePort` | `get_stock_extras` | 个股详情（行业/概念/市值等） |
| `RankingPort` | `get_ranking_page` / `get_ranking` | 全市场排行 |
| `DepthPort` / `DepthBatchPort` | `get_depth` / `get_depths` | 五档盘口 |
| `KlinePort` | `get_kline_daily` / `get_index_kline` / `get_index_kline_all` | 个股/指数 K 线 |
| `MinutePort` | `get_minute_bars` | 个股分钟 K 线（分时图用 `klt=1`，落库 `klt=5`） |
| `MarketSnapshotPort` | 三池 / 强势股 / 龙虎榜 / 板块资金流 / 成分 / 历史 | 盘面快照 |
| `SyncRepository` | `upsert_*` / `replace_*` / `list_*` / `commit` | 采集落库 |
| `NewsPort` | `get_news` | 资讯读模型 |
| `NewsSourcePort` | `fetch_latest` | 资讯采集（写模型） |
| `NewsRepositoryPort` | `upsert_news` | 资讯落库 |
| `AuctionSourcePort` / `AuctionRepositoryPort` | `fetch_auction` / `upsert_auction` | 集合竞价（09:25 后一天一条快照） |
| `AuctionProcessSourcePort` | `fetch_auction_process` | 竞价**过程**（09:15–09:25 逐帧，主源新浪 / 备源腾讯，落 `auction_frame`） |
| `TradingCalendarPort` | `get_calendar` / `refresh` | 交易日历 |

> 每个 Port 一个职责、一个数据源类型；行情/日线/快照/资讯分开，不搞「一个大而全的 DataProvider」。
> 完整签名与每个方法的单位/口径见 `data-source-adapter.md` §三 与 `ports.py`。

### 返回类型是契约本身（2026-11-23 事故）

`QuotePort.get_quotes(codes) -> dict[str, Quote]`：**必须返回以股票代码为键的 dict，不是 list**。盘后 `LockedFirstQuote` 把库读结果原样透出，`DbQuoteAdapter` 当时返回 list，下游 `MarketDataMarketAdapter.quotes` 的 `raw.items()` 直接 `AttributeError`，`GET /portfolio/account` 与 `/portfolio/position` 在 15:30 之后必然 500。

`backend/tests/test_adapter_conformance.py` 现在把这条钉住：遍历 `infrastructure` 里所有声明了 `get_quotes` 的类，断言**签名返回 `dict[str, Quote]`**、**同一输入都返回 dict 且键是规范化后的代码**。新增适配器不用记得补测试，扫描会带上它。

同类口径：`MarketSnapshotPort.get_sprint_pool(trade_date=None)` 收下交易日但源站实现忽略它（上游只回当日那份），历史日期由库读实现负责；`SyncRepository.upsert_sprint_pool` 是强势股池定格落库口，与三池的 `upsert_pools` 分开（没有连板/封板字段）。

## 三、返回数据模型（字段定义）

### Quote（实时行情）
```
code          str           6 位纯数字代码
name          str           证券名
price         Decimal(10,3) 现价（元）
change_pct    Decimal(5,4)  涨跌幅，ratio（0.0123 = +1.23%）
prev_close    Decimal(10,3) 昨收（涨跌停价依据）
limit_up      Decimal(10,3) 涨停价，可为 None
limit_down    Decimal(10,3) 跌停价，可为 None
volume        int           成交量（股）
amount        Decimal(18,2) 成交额（元）
open/high/low Decimal(10,3) 可选
as_of         datetime      行情时点（带时区）
ingested_at   datetime      采集时点
source        str           真实来源（eastmoney/tencent/…）
```

### Depth（五档盘口）
```
code          str
bids          tuple[{price, qty}]  买一→买五，qty 单位「股」
asks          tuple[{price, qty}]  卖一→卖五
ts            datetime            盘口快照时间（撮合用它算年龄）
ingested_at   datetime
source        str
```
> 来源：腾讯 `qt.gtimg.cn`（手×100 转股）首选，新浪 `hq.sinajs.cn`（股）兜底。**东财 `push2 stock/get` 不返回五档，不接东财**。

### Kline（K 线）
```
code          str
trade_date    date          交易日（YYYY-MM-DD）
open/high/low/close  Decimal(10,3)
volume        int           成交量（股）
amount        Decimal(18,2) 可为 None
as_of / ingested_at / source
hfq_open/high/low/close     后复权派生列（可空）
```
> `adjust` 参数：`qfq` 前复权 / `none` 不复权。日线主存不复权原价，见 `trading-rules-reference.md`。

### MinuteBar（分时）
```
bar_time      datetime      带 +08:00 的 K 线结束时刻（09:31 这根覆盖 09:30:00–09:31:00）
open/high/low/close  Decimal(10,3)
volume        int           成交量（股，东财原始单位是手，解析时 ×100）
amount        Decimal(18,2) 可为 None
klt           int           1=分时 5=5 分钟（落库口径）
source / ingested_at
```
> 分时接口的 `klt=1` 是**上游固定**回 1 分钟线；`kline_minute` 表主存 `klt=5`，所以历史日读库返回的 `fact.klt` 是 5——如实透出，不硬改成 1 骗下游。
> 东财分钟线接口没有 `end` 参数，只能拿「最近 count 根」，历史日补取只能覆盖近几个交易日（见 `get_minute.py` 的回退逻辑）。

### ZtStock（涨停池）
```
code          str
name          str
first_limit_time  datetime  首封时间
last_limit_time   datetime  最后封板时间
break_count   int           炸板次数
seal_amount   Decimal(18,2) 封单额
turnover_pct  Decimal(5,4)  换手率
limit_days    int           连板数
```
> 采集时点语义（`time-semantics.md`）：盘前=昨日最终，盘中=截至当前可炸板，15:05 后=当日最终。

### DragonTiger（龙虎榜）
```
code          str
name          str
net_buy       Decimal(18,2) 净买入
buy_inst      list[str]     买入机构专用席位名称（lhb_seat.seat_type=inst，按名去重、名次序）
sell_inst     list[str]     卖出机构专用席位名称；空数组=该侧五席无机构专用，不是未采集
reason        str           上榜原因
```
> 当日龙虎榜盘后当晚才陆续发布（通常 19:20 后才稳定），之前=昨日。实时列表接口不带席位，`buy_inst`/`sell_inst` 为空；
> 采集落 `lhb_seat` 后读库路径才有值。完整买卖五席（含游资/北向）走 `get_lhb_detail`。

### SectorFlow（板块资金流）
```
sector_code   str
sector_name   str
net_inflow    Decimal(18,2) 主力净流入（缺资金流为 None，不是 0）
amount        Decimal(18,2) 板块成交额
up_count      int|None      上涨家数（东财 f104；未采集为 None，不是 0）
down_count    int|None      下跌家数（东财 f105；未采集为 None，不是 0）
level         dict          水位（share/rankPct/crowd/shareDelta 分位）
                             + limit_up_count/limit_down_count 恒为 None：
                               上游 clist/get 没有板块涨停/跌停家数（item 139）
```

### News（资讯）
```
id            str           去重 id（<源>-<源 id>，如 cls-8888 / wscn-4321 / ths-1）
source        str           来源（cls 财联社电报 / wscn 华尔街见闻全球 / ths 同花顺 7×24）
title         str
content       str
topics        dict          {"sectors":[{"name"}], "stocks":[{"code","name"}], "level"}（三源同形状）
published_at  datetime      源站发布时间（不是采集时刻）
```

## 四、Adapter 实现清单

| Adapter | 数据源 | 角色 | 状态 |
|---|---|---|---|
| `EastmoneyAdapter` | 东财公开接口（240+ 端点） | 默认主源（行情/K 线/三池/龙虎榜/板块/排行/个股详情） | 已接入 |
| `EastmoneyCalendarAdapter` | 由主源指数日线倒推 | 交易日历 | 已接入 |
| `TencentAdapter` | 腾讯 `qt.gtimg.cn` | 五档盘口（固定）+ 行情/K 线降级 | 已接入 |
| `SinaSectorAdapter` | 新浪行业板块 | 板块资金流降级 | 已接入 |
| `SinaKlineAdapter` | 新浪指数日线 | 指数 K 线降级（补北证 50 等） | 已接入 |
| `ThsZtReasonAdapter` | 同花顺涨停揭秘 | 涨停原因 | 已接入 |
| `ClsNewsAdapter` | 财联社电报 `roll/get_roll_list`（本地 sign，errno 异常不重试） | 资讯主源（题材最全） | 已接入 |
| `WscnNewsAdapter` | 华尔街见闻全球 `content/lives` | 资讯补充（海外/宏观） | 已接入 |
| `ThsNewsAdapter` | 同花顺 7×24 `tapp/news/push/stock` | 资讯补充（国内公司） | 已接入 |
| `EastmoneyAuctionAdapter` | 东财集合竞价 | 竞价快照 | 已接入 |
| `ThsPoolAdapter` | 同花顺 `dataapi/limit_up/*`（JSON） | 三池（涨停/炸板/跌停）备源；成交额/行业/连跌天数本地补 | 已接入（P4b，目录声明，默认不路由） |
| `SinaSectorMemberAdapter` | 新浪 `Market_Center.getHQNodeData`（JSON） | 行业板块成分备源（只有行业，无概念） | 已接入（P4b，同上） |
| `ThsSectorMemberAdapter` | 同花顺 `q.10jqka.com.cn/thshy\|gn/detail/code/{code}/`（**GBK HTML**） | 概念板块成分备源（行业亦可） | 已接入（P4b，同上） |
| `FallbackQuotePort` / `FallbackKlinePort` | 组合器 | 整调用级降级（不拼字段） | 已接入 |
| `TemplateAdapter` | — | 接入模板（全 Port 桩） | 已提供 |
| `AkshareAdapter` | akshare | 备用（交叉验证） | 待接入 |
| `Level2Adapter` | level2 行情 | 未来（高频/逐笔） | 规划 |

**板块代码映射表**（`infrastructure/sector_code_map.py` + `sector_code_map.json`，P4b）：东财 `BKxxxx` 与同花顺 `881xxx`/`885xxx`、雪球 `BKxxxx`、新浪 `new_*` 是四套**互不兼容**的命名空间，且雪球与东财**同码不同义**（东财 `BK0475=银行Ⅱ`，雪球 `BK0475=白酒概念`）。映射表按**名称**对齐、只读、离线可断言；`conflicts` 里的代码只留档**不进 candidates**（禁止按代码直连）。数据由 `scripts/export_sector_code_map.py` 生成，`--check` 检测名称漂移。

- **切换 = 改 settings 里的源名**（`MARKETDATA_SOURCE` / `MARKETDATA_FALLBACK_SOURCES` / `MARKETDATA_NEWS_SOURCES`），业务层零改动；源名 → 类由 `infrastructure/registry.py` 解析，外部源用 `MARKETDATA_SOURCE_PLUGINS=name=module:Class` 登记。
- 同一 Port 可同时跑主源 + 备用做**对拍**（数据一致性校验，见 `testing.md`）。
- **`sync_runner` 在 app 层（2026-11-23）**：`run_sync()` / `_universe()` 原来只在 `backend/scripts/sync_marketdata.py` 里，API 不能 import `scripts`，所以搬到了 `backend/app/marketdata/application/sync_runner.py`，**脚本与 API 共用同一份采集编排**（脚本从 app 层 import，只剩参数解析）。搬家用的是原样复制，行为逐字节不变——`python -m scripts.sync_marketdata --help` 与搬家前一致。后台「数据健康 → 修复」就是调它（`system/application/data_repair.py`），不要为修数据再写第二套编排。

## 五、数据源硬约束（防跑偏，逐条记住）

1. **缺数据写 gap 不当 0**：拿不到行情/昨收返回 gap，不放行下单。
2. **东财不返回五档**：盘口只走腾讯/新浪，东财用于现价/日线。
3. **财联社不能翻页**：只能增量抓取，必须定时落库（`collection-schedule.md`）。
4. **涨停池 15:05 后才最终**：东财此刻才给当日完整名单，15:05 前是「截至当前」。
5. **龙虎榜盘后当晚才公布**：20:00 仍没有才算缺失。
6. **集合竞价 09:25 才确定**：09:15-09:25 竞价静默，开盘价 09:25 才产生。
7. **接口 UTF-8 非 gbk**：东财接口编码是 UTF-8（旧项目踩过的坑）。
8. **软限流需缓存**：个股 20s、板块 60s 缓存，429 指数退避。
9. **交易日历以 index_kline 最大日期为准**：法定节假日/调休靠指数日线倒推，不靠自然日。
10. **原始响应先落盘再入库**：raw jsonl 是重放/审计的唯一来源，丢了不可重建。
11. **同花顺是原始价、量是股**：`latest` 不 ×1000（东财三池才 ×1000），`order_volume` 是股（东财是手）；逐源归一，别 100/1000 倍误差。
12. **板块代码禁止直连**：东财 `BKxxxx` 必须经 `sector_code_map` 映射到新浪 `new_*` / 同花顺 `881xxx`·`30xxxx`，同码在不同源是不同板块。

## 六、与其它文档的关系

| 主题 | 文档 |
|---|---|
| **接入自己的数据源（六步 / 字段契约 / 降级链 / 验证）** | `data-source-adapter.md` |
| 各数据源 240+ 端点领域分组、表结构、算法、坑 | `data-source-inventory.md` |
| 采集调度（collector 3s / 竞价静默 / 租约） | `collection-schedule.md` |
| 时间语义（as_of / ingested_at / 三对齐） | `time-semantics.md` |
| 数据字典（表结构） | `data-model.md` |
| 撮合用的五档盘口 | `trading-engine.md` §七 |
