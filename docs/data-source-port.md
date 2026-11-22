---
title: 数据源适配器接口
aliases: [Data Source Port, 数据源接口]
status: stable
updated: 2026-11-19
tags: [doc/spec, domain/marketdata]
code_anchor: [backend/app/marketdata]
---

# 数据源适配器接口（Port 定义）

> marketdata 领域的核心：「统一数据标准（Port）+ 数据源适配器（Adapter）可切换」。主源=龙头战法东财公开接口，akshare 备用，未来接 level2。**Port 定义不好，换数据源要改所有下游**——本文是防跑偏的接口锚点。

## 一、Port 设计原则（五条）

1. **domain 定义 Port（抽象接口），infrastructure 实现 Adapter**。业务层只依赖 Port，不知道数据来自东财还是 akshare。
2. 所有返回统一 `{fact, gap, evidence, as_of}`；**缺数据写 gap，不当 0、不放行**（对齐 `risk-control.md`「拒单而不是事后解释」）。
3. 时间戳双戳：`as_of`（事实时点）+ `ingested_at`（入库时点），见 `time-semantics.md`。
4. 类型统一：价格 `Decimal(10,3)`、数量 `int`（股）、比例 `Decimal(5,4)`、时间戳带时区 UTC。
5. **可重放**：原始响应先落盘（raw jsonl），再从 raw 解析入库，给定「2026-11-12 10:30」能从 raw 重建当时数据。

## 二、Port 接口定义（domain 层抽象）

```python
# marketdata/domain/ports.py（示意，非最终代码）

class QuotePort(Protocol):
    async def get_quote(self, code: str) -> Quote: ...
    async def get_depth(self, code: str) -> Depth: ...       # 五档盘口

class KlinePort(Protocol):
    async def get_kline_daily(self, code: str, count: int) -> list[Kline]: ...
    async def get_index_kline(self, index: str, count: int) -> list[Kline]: ...

class MarketSnapshotPort(Protocol):
    async def get_zt_pool(self, date: str) -> list[ZtStock]: ...       # 涨停池
    async def get_dragon_tiger(self, date: str) -> list[DragonTiger]: ...  # 龙虎榜
    async def get_sector_flow(self) -> list[SectorFlow]: ...           # 板块资金流

class NewsPort(Protocol):
    async def get_news(self, topic: str | None, since: str) -> list[News]: ...
```

> 每个 Port 一个职责、一个数据源类型；行情/日线/快照/资讯分开，不搞「一个大而全的 DataProvider」。

## 三、返回数据模型（字段定义）

### Quote（实时行情）
```
code          str           6 位代码
name          str           证券名
price         Decimal(10,3) 现价
change_pct    Decimal(5,4)  涨跌幅
prev_close    Decimal(10,3) 昨收（涨跌停价依据）
limit_up      Decimal(10,3) 涨停价
limit_down    Decimal(10,3) 跌停价
volume        int           成交量（股）
amount        Decimal(18,2) 成交额（元）
as_of         datetime      行情时点
```

### Depth（五档盘口）
```
code          str
bids          list[{price, qty}]  买一→买五，qty 单位已换算为「股」
asks          list[{price, qty}]  卖一→卖五
ts            datetime            盘口快照时间（撮合用它算年龄）
```
> 来源：腾讯 `qt.gtimg.cn`（手×100 转股）首选，新浪 `hq.sinajs.cn`（股）兜底。**东财 `push2 stock/get` 不返回五档，不接东财**。

### Kline（K 线）
```
code          str
trade_date    date          交易日（YYYY-MM-DD）
open/high/low/close  Decimal(10,3)
volume        int           成交量（股）
amount        Decimal(18,2)
```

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
buy_inst      list[str]     买入机构席位
sell_inst     list[str]     卖出机构席位
reason        str           上榜原因
```
> 16:00 后才有当日龙虎榜，盘前/盘中=昨日。

### SectorFlow（板块资金流）
```
sector_code   str
sector_name   str
net_inflow    Decimal(18,2) 主力净流入
level         str           板块水位（share/rankPct/crowd/shareDelta 分位）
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
| `EastmoneyAdapter` | 东财公开接口（迁移自龙头战法 240+ 端点） | 主源 | 迁移中 |
| `ClsNewsAdapter` | 财联社电报 `roll/get_roll_list`（本地 sign，errno 异常不重试） | 资讯主源（题材最全） | 已接入 |
| `WscnNewsAdapter` | 华尔街见闻全球 `content/lives` | 资讯补充（海外/宏观） | 已接入 |
| `ThsNewsAdapter` | 同花顺 7×24 `tapp/news/push/stock` | 资讯补充（国内公司） | 已接入 |
| `AkshareAdapter` | akshare | 备用（交叉验证） | 待接入 |
| `Level2Adapter` | level2 行情 | 未来（高频/逐笔） | 规划 |

- 切换 = 换 Adapter 实现 + 改配置，**业务层零改动**。
- 同一 Port 可同时跑主源 + 备用做**对拍**（数据一致性校验，见 `testing.md`）。

## 五、数据源硬约束（防跑偏，逐条记住）

1. **缺数据写 gap 不当 0**：拿不到行情/昨收返回 gap，不放行下单。
2. **东财不返回五档**：盘口只走腾讯/新浪，东财用于现价/日线。
3. **财联社不能翻页**：只能增量抓取，必须定时落库（`collection-schedule.md`）。
4. **涨停池 15:05 后才最终**：东财此刻才给当日完整名单，15:05 前是「截至当前」。
5. **龙虎榜 16:00 后公布**：当日龙虎榜 16:00 前拿不到。
6. **集合竞价 09:25 才确定**：09:15-09:25 竞价静默，开盘价 09:25 才产生。
7. **接口 UTF-8 非 gbk**：东财接口编码是 UTF-8（旧项目踩过的坑）。
8. **软限流需缓存**：个股 20s、板块 60s 缓存，429 指数退避。
9. **交易日历以 index_kline 最大日期为准**：法定节假日/调休靠指数日线倒推，不靠自然日。
10. **原始响应先落盘再入库**：raw jsonl 是重放/审计的唯一来源，丢了不可重建。

## 六、与其它文档的关系

| 主题 | 文档 |
|---|---|
| 各数据源 240+ 端点领域分组、表结构、算法、坑 | `data-source-inventory.md` |
| 采集调度（collector 3s / 竞价静默 / 租约） | `collection-schedule.md` |
| 时间语义（as_of / ingested_at / 三对齐） | `time-semantics.md` |
| 数据字典（表结构） | `data-model.md` |
| 撮合用的五档盘口 | `trading-engine.md` §七 |
