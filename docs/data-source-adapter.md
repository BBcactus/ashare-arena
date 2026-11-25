---
title: 数据源接入指南
aliases: [Data Source Adapter Guide, 接入自己的数据源, 换数据源]
status: living
updated: 2026-11-23
tags: [doc/guide, domain/marketdata]
code_anchor: [backend/app/marketdata/infrastructure/registry.py, backend/app/marketdata/infrastructure/template.py]
---

# 数据源接入指南（外部开发者版）

> 读者：想把行情/K 线/资讯换成自己数据源的人。目标是一次改配置就能换源，**不碰我们的业务代码**。
> 接口定义与返回模型看 `data-source-port.md`（设计文档）；本文只讲「怎么接、怎么验、哪里会错」。

## 一、为什么是 Port / Adapter / 注册表三层

```
用例（GetRanking / GetSprintPool …）
        │ 只认 Port（domain/ports.py 的 15 个 Protocol）
        ▼
适配器（你的类，实现需要的 Port）
        │ 由注册表按 settings 里的「源名」装配
        ▼
容器（container.py：建 client、注入依赖、拼降级链、管生命周期）
```

- **用例不认源**：`GetRanking(self.primary)` 只调用 `get_ranking_page`，不知道背后是东财还是你。
- **容器不认类**：容器只认 `settings.marketdata_source` 这类源名，类由注册表解析成 `module:Class`。
- **源自带怪癖**：东财要钉边缘 IP、带特定 `Referer`，这些属于东财适配器自己（`EastmoneyAdapter.__init__` 里装 `edge`），**别的源不受影响**。
- **有缺口就报缺口**：适配器失败抛 `DataUnavailable`，上层转成 `gap`；不许返回 0、空列表或 `None` 假装「没有数据」。

## 二、六步接入

### 第 1 步：复制模板

```bash
cp backend/app/marketdata/infrastructure/template.py backend/app/marketdata/infrastructure/my_source.py
```

`template.py` 实现了全部 15 个 Port 的方法，方法体统一 `raise NotImplementedError`。**只保留你真的能提供的方法**，其余删掉或继续抛——容器只要求主源覆盖 `PRIMARY_METHODS`（见第 4 步）。

### 第 2 步：填方法

```python
class MyAdapter:
    """示例：只做行情的源。"""

    DEFAULT_HEADERS = {"User-Agent": "my-source/1.0"}   # 可选；容器会用它建 client

    def __init__(self, client: httpx.AsyncClient, *, timeout: float = 10.0) -> None:
        self._client = client
        self._timeout = timeout

    async def get_quote(self, code: str) -> Quote:
        try:
            resp = await self._client.get(f"https://api.example.com/q/{code}", timeout=self._timeout)
            resp.raise_for_status()
            row = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DataUnavailable(f"我的源行情失败：{code}（{exc}）") from exc
        if not row:
            raise DataUnavailable(f"{code} 无行情")
        return Quote(
            code=code,
            name=row["name"],
            price=Decimal(row["price"]),
            change_pct=Decimal(row["change_pct"]),   # ratio：0.0123 表示 +1.23%
            prev_close=Decimal(row["prev_close"]),
            limit_up=None,
            limit_down=None,
            volume=int(row["volume"]),               # 股
            amount=Decimal(row["amount"]),           # 元
            as_of=parse_cn_time(row["ts"]),          # 带时区，北京时间
            ingested_at=now_utc(),
            source="my_source",
        )
```

构造函数约定（注册表按参数名自动注入，**不要读全局 settings**）：

| 参数 | 约定 |
|---|---|
| 第一个位置参数 | `httpx.AsyncClient`，由容器统一建、统一关 |
| `raw_store` / `cache` / `timeout` | 可选的**关键字**参数，名字对上就注入；对不上就不传 |

### 第 3 步：登记到注册表

两种方式，选一种：

```bash
# .env（; 分隔多个，可覆盖内置源）
MARKETDATA_SOURCE_PLUGINS=my_source=my_pkg.my_source:MyAdapter
# 或 JSON
MARKETDATA_SOURCE_PLUGINS={"my_source":"my_pkg.my_source:MyAdapter"}
```

内置源写在 `registry.py` 的 `SOURCE_FACTORIES`。同名源有两种能力（例如同花顺的「资讯」和「涨停原因」）用 `CAPABILITY_FACTORIES` 的 `(源名, 能力)` 区分，插件覆盖同名源时以插件为准。

### 第 4 步：配 settings

```bash
MARKETDATA_SOURCE=my_source              # 主源：行情/快照/排行/个股详情
MARKETDATA_FALLBACK_SOURCES=tencent,sina # 降级链，顺序即优先级
MARKETDATA_NEWS_SOURCES=cls,wscn,ths     # 资讯源，顺序即同题归并优先级
```

主源必须实现 `PRIMARY_METHODS` 的 16 个方法（行情 2 + K 线 2 + 排行 2 + 个股详情 1 + 三池 4 + 龙虎榜 2 + 板块 3）。缺一个启动就报错并列出缺什么——这是故意的：宁可启动失败，也不要在某个请求上才炸。

⚠️ 主源能力不够时（例如腾讯没有涨停池），可以把它放进 `MARKETDATA_FALLBACK_SOURCES` 当备源，而不是当主源。

### 第 5 步：跑 conformance 测试

```bash
cd backend
pytest tests/test_datasource_registry.py tests/test_adapter_conformance.py -q
```

### 第 6 步：起服务验端点

```bash
cd backend && python run.py
curl http://127.0.0.1:8700/api/v1/market/quote/600000
curl http://127.0.0.1:8700/api/v1/market/zt-pool
curl http://127.0.0.1:8700/api/v1/market/kline/600000
```

返回应是统一四段 `{fact, gap, evidence, as_of}`；缺数据落在 `gap`，不是 0。

## 三、15 个 Port 的字段契约

单位与口径是换源最容易错的地方。下表以 `backend/app/marketdata/domain/ports.py` 为准，完整方法签名读代码。

| Port | 方法（入参 → 返回） | 单位 / 口径陷阱 |
|---|---|---|
| `QuotePort` | `get_quote(code) → Quote`<br>`get_quotes(codes) → dict[code, Quote]` | 价格元、量**股**、额元；`change_pct` 是 **ratio** |
| `ZtReasonPort` | `get_zt_reasons(trade_date) → list[ZtReason]` | `reason` 原样存整串，`tags` 是拆分结果；不改涨停池口径 |
| `StockProfilePort` | `get_stock_extras(code) → StockExtras` | 行业/概念/市值；拿不到写空字段，不抛 0 |
| `RankingPort` | `get_ranking_page(sort=, direction=, page=, page_size=) → RankingPage`<br>`get_ranking(sort=, direction=, count=) → list[RankingItem]` | 排序字段名用我们约定的枚举，不把上游字段名透传 |
| `DepthPort` / `DepthBatchPort` | `get_depth(code) → Depth`<br>`get_depths(codes) → dict` | `qty` **股**；`ts` 是盘口时刻（撮合按它算年龄）；东财不提供五档。源按 `marketdata_depth_source`（环境变量 `MARKETDATA_DEPTH_SOURCE`，默认 `tencent`）选，默认行为不变 |
| `KlinePort` | `get_kline_daily(code, count, adjust, period)`<br>`get_index_kline(index, count, adjust, period)`<br>`get_index_kline_all(index, adjust)` | `adjust`：`qfq` 前复权 / `none` 不复权；日线主存**不复权原价**，`hfq_*` 只是派生列 |
| `MarketSnapshotPort` | 涨停/炸板/跌停/强势池、龙虎榜、板块资金流/成分/历史（9 个方法） | 池子按 `trade_date`；15:05 后才是当日最终；龙虎榜盘后当晚陆续发布 |
| `SyncRepository` | 11 个 `upsert_*` / `replace_*` / `list_*` / `commit` | 仓储能力；含 `ingested_at` 关键字，返回写入行数 |
| `NewsPort` | `get_news(topic, since) → list[News]` | 读模型（带 `ingested_at`）；`since` 是带时区的时间 |
| `NewsSourcePort` | `fetch_latest(limit=50) → list[NewsItem]` | 写模型（无 `ingested_at`）；`id` 必须 `<源>-<源 id>` 且稳定 |
| `NewsRepositoryPort` | `upsert_news(items, ingested_at=) → int` | 按 `id` 幂等 |
| `AuctionSourcePort` | `fetch_auction() → list[AuctionTick]` | `change_pct` 也是 ratio；09:25 后才有意义 |
| `AuctionRepositoryPort` | `upsert_auction(rows, trade_date=, captured_at=, ingested_at=) → int` | 按 `(trade_date, code)` 幂等 |
| `TradingCalendarPort` | `get_calendar() → TradingCalendar`<br>`refresh() → TradingCalendar` | 交易日从指数日线倒推，不用自然日 |

### 三条写死的口径

1. **`return_pct` / `change_pct` 是 ratio，不是 percent**：`0.0123` 表示 +1.23%。见 `glossary.md`。写成 `1.23` 会让涨跌幅、涨停判断、情绪指标全线放大 100 倍。
2. **时点**：所有 `as_of` / `ts` / `published_at` 必须带时区（北京时间 `+08:00`）；`as_of` 是**事实时点**，`ingested_at` 是**采集时点**，禁止拿 `now()` 冒充 `as_of`。端点声明里的 `at_min` / `at_max` 是硬边界，`at_editable=False`（如涨停池 15:05 定格）一个 `at` 表达不了，别用「现在」硬套。
3. **复权**：K 线必须按 `adjust` 参数返回对应口径；日线主存不复权原价（`docs/trading-rules-reference.md`）。混用前复权价当涨停/跌停基准会算错板。

### 空结果约定

| 场景 | 返回 |
|---|---|
| 源正常、确实没有数据 | `[]` / `{}`（列表/字典接口），不返回 `None` |
| 单只标的没有数据 | 抛 `DataUnavailable`（上层转 gap） |
| 该能力未实现 | 方法不存在，或抛 `NotImplementedError`（上层按 gap） |
| 网络/解析失败 | 抛 `DataUnavailable`，**不要裸抛 `httpx` 异常** |

## 四、降级链怎么配

```bash
MARKETDATA_FALLBACK_SOURCES=tencent,sina
```

- 顺序即优先级；主源相同名字自动跳过。
- 源不支持该能力（例如新浪没有 `get_quote`）**不会导致启动失败**，只是不参与那条链。
- K 线链会按 `(源名, "kline")` 换类：`sina` → `SinaKlineAdapter`。
- 行情链只有 1 个源时不套 `FallbackQuotePort`，直接返回该源。

后台数据源治理（`/admin` 数据源页）的 `ENDPOINTS` 里，`degradation_options` **只能填注册表里真实存在的源**（`tests/test_datasource_registry.py` 守着）。新增端点/源时：

1. 在 `backend/app/system/domain/datasource.py` 的 `ENDPOINTS` 登记；
2. 在 `backend/app/system/infrastructure/datasource_probe.py` 加 `_probe_<key>`（缺了探活会报「端点 X 没有探活实现」）；
3. 跑注册表测试，确认 source / degradation_options 都能解析。

## 五、怎么验证

```bash
cd backend
pytest tests/test_datasource_registry.py -q   # 注册表 / 模板 / 默认装配
pytest tests/test_adapter_conformance.py -q   # 类型、空结果、异常收敛
ruff check app tests
```

`test_adapter_conformance.py` 会检查：

- 适配器的方法名与 Port 必填参数一致（不能悄悄改名）；
- Port 方法都是 `async def`；
- 空结果是 `[]` / `{}` 而不是 `None`；
- 网络失败抛 `DataUnavailable`（用 `httpx.MockTransport` 模拟，不需要外网）。

起服务后验三个端点，并与换源前的输出对比字段结构：

```bash
curl -s http://127.0.0.1:8700/api/v1/market/quote/600000
curl -s http://127.0.0.1:8700/api/v1/market/zt-pool
curl -s http://127.0.0.1:8700/api/v1/market/kline/600000
```

## 六、常见错误

| 现象 | 原因 / 修法 |
|---|---|
| 启动报 `未知数据源 'xxx'，可用：[...]` | 源名拼错或没登记；对照 `SOURCE_FACTORIES` 和 `MARKETDATA_SOURCE_PLUGINS` |
| 启动报 `数据源 'xxx' 未实现：get_zt_pool, ...` | 主源能力不够；补齐方法，或把它放到 `MARKETDATA_FALLBACK_SOURCES` |
| 启动报 `无法导入数据源模块` / `模块里没有` | `module:Class` 写错；注意是 Python 模块路径，不是文件路径 |
| 数值大 100 倍 | `change_pct` 写成了 percent；应为 ratio |
| 涨停/龙虎榜日期错一天 | 用了 `datetime - 1 day`；走 `TradingCalendarPort` |
| 代码查不到 | 上游要 `sh600000`，我们统一 6 位纯数字 `600000`；在适配器内转换 |
| 时间差 8 小时 | 用了 naive UTC；统一带时区，展示/存储用北京时间语义 |
| 资讯重复入库 | `NewsItem.id` 不稳定；必须是 `<源>-<源 id>`，按 id 幂等 |
| 盘口数量大 100 倍 | 腾讯是「手」、新浪是「股」；统一换算成**股** |
| 适配器把 `httpx.ConnectError` 直接抛给上层 | 在适配器内捕获并转 `DataUnavailable`，同时保留原始错误文本 |

## 七、相关文档

| 主题 | 文档 |
|---|---|
| Port 设计原则、返回模型、Adapter 清单、硬约束 | `data-source-port.md` |
| 各数据源端点清单与坑 | `data-source-inventory.md` |
| 时间语义（as_of / ingested_at / 三对齐） | `time-semantics.md` |
| 采集调度（涨停池 15:05、龙虎榜 17:00–20:00 窗口轮询、竞价 09:25） | `collection-schedule.md` |
| 交易规则基准（涨跌停/复权/费用） | `trading-rules-reference.md` |
| 术语（ratio、池子、时点） | `glossary.md` |
