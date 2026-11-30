---
title: 数据源接入指南
aliases: [Data Source Adapter Guide, 接入自己的数据源, 换数据源]
status: living
updated: 2026-11-30
tags: [doc/guide, domain/marketdata]
code_anchor: [backend/app/marketdata/infrastructure/registry.py, backend/app/marketdata/infrastructure/template.py, backend/app/marketdata/infrastructure/circuit.py, backend/app/marketdata/infrastructure/ratelimit.py, backend/app/marketdata/infrastructure/index_quotes.py, backend/app/marketdata/infrastructure/transport.py]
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

## 四之一、上游缓存与熔断（2026-11-30 东财封禁事故的整改）

> 事故：指数卡上线后 10:46 起东财对服务器 IP 反爬封禁，`push2his` 的 `kline/get`、
> `stock/get` 全被 reset。根因不是「请求太多」，而是**失败后还在放大请求**：顶栏快照
> 按指数逐只拉 `kline/get count=2`，每次失败再 ×3 重试，前端 10s 轮询一拍重来一遍；
> 腾讯兜底 host 对该出口返回 501，等于每拍白打。单浏览器实测 60 秒打 162 次上游。

四层防线，各自职责不重叠：

| 层 | 文件 | 作用 | 可调项 |
|---|---|---|---|
| 数量 | `infrastructure/index_quotes.py` | 指数实时报价**进程级** 10s 缓存；一次刷新按整张指数目录（`index_catalog.all_indexes()`）补齐，键是单个 secid | `DEFAULT_QUOTE_TTL=10`、`DEFAULT_GRACE_SECONDS=120` |
| 批量 | 用例只调一次 | `GetIndexSnapshot` / `ListIndexes` 都只取一次批量 `ulist`，不逐指数拉 K 线 | — |
| 速率 | `infrastructure/ratelimit.py` | **事前**限速：按 host 令牌桶，同一 host 所有调用方共用一份配额（见下「上游限速」） | `MARKET_UPSTREAM_RATE_LIMIT=8`、`MARKET_UPSTREAM_RATE_BURST=16`、`MARKET_UPSTREAM_RATE_MAX_WAIT=2` |
| 止血 | `infrastructure/circuit.py` | 按 **host** 计连续失败，≥N 次冷却 T 秒，冷却期内一个字节都不发（`SourceCoolingDown`），期满只放一个探针 | `MARKETDATA_CIRCUIT_FAILURES=3`、`MARKETDATA_CIRCUIT_COOLDOWN=60` |

要点：

- **缓存是应用层的，不是适配器层的**。适配器的 `get_index_quotes` 自带 10s 缓存，但缓存键
  是 secids 集合：顶栏要 6 个、行情页要 14 个 → 两个键 → 10 秒内两次上游。`IndexQuoteCache`
  按单 secid 存，并带 `prefetch` 全集补齐，所以「上游次数只跟时间有关，跟调用方数量无关」。
  容器因此注入 `EastmoneyAdapter.fetch_index_quotes`（**不读**适配器缓存，10s 策略只有一层主人）。
- **刷新失败不清空**：`grace_seconds` 内继续返回旧报价（顶栏显示几十秒前的点位，比退回上一
  交易日收盘更接近事实，`as_of` 会如实带出来），超期才退回日线。
- **熔断在传输层**（`CircuitBreakerTransport`）：所有适配器共用一个 client，也就共用一份
  「哪个 host 正在冷却」的计数；`push2`（`ulist` 还活着）与 `push2his`（`kline/get` 被 reset）
  是两个边缘，**按 host 计数不互相连坐**。日志标记：`event=upstream.cooling_down source=eastmoney
  host=… failures=N`、`event=upstream.recovered`、debug 的 `event=upstream.suppressed`。
- **冷却期不再重试**：`EastmoneyAdapter._get_json` 识别 `SourceCoolingDown` 立即 `break`
  （`SourceCoolingDown` 继承 `httpx.ConnectError`，其余适配器与 fallback 链的
  `except httpx.HTTPError` 照旧降级，不必逐个改捕获）。
- **5xx 都算源不可用**（含 501）：只挡 502/503/504 会把腾讯 `web.ifzq.gtimg.cn` 的 501 当成
  「边缘活着」，白打每一拍。
- **腾讯日线主备双 host**：`TENCENT_KLINE_HOSTS = (web.ifzq.gtimg.cn, proxy.finance.qq.com/ifzqgtimg)`
  主失败自动切备并粘住 `TENCENT_HOST_STICKY=600s`，到期再回头探主。

实测（假上游回放，一台浏览器顶栏 + 行情页各 10s 一拍，60 秒）：

| 场景 | 改前 | 改后 |
|---|---|---|
| 上游正常 | 24 次/分（`ulist` 6 + `kline/get` 18） | **6 次/分**（`ulist` 6） |
| 上游全 reset（封禁现场） | **162 次/分**（kline 108 + ulist 18 + 腾讯 36） | **3 次/60 秒**（3 次失败后熔断，其余 11 拍被拦，一个字节未发） |

多进程部署前注意：缓存是进程内的（`TTLCache` / `IndexQuoteCache`），熔断计数也是进程内的；
多 worker 时上游次数会按 worker 数线性放大，届时要换 Redis 或让单一采集进程供数
（见 `docs/architecture.md` 的部署前提）。

### 上游限速（事前掐住扇出）

熔断是**事后**止损——要等同一 host 连挂 3 次才冷却；但封禁前那一轮扇出本身就已经在
「越试越像攻击」了。补的是事前那一段：`infrastructure/ratelimit.py` 按 **host** 维护
令牌桶，挂在 HTTP 出口的唯一咽喉 `transport.build_client` 上，所以**所有调用方共享一份
配额**——REST 轮询、定时采集、agent 工具都走同一个 client，不存在绕过限速的路径。

| 配置 | 默认 | 说明 |
|---|---|---|
| `MARKET_UPSTREAM_RATE_LIMIT` | `8.0` | 单进程单 host 的稳态速率（req/s）。事故现场 162 次/60 秒 ≈ 2.7 req/s 就被反爬，8 给正常合批留约 3 倍余量；设 `0` 关闭限速（本地调试/压测） |
| `MARKET_UPSTREAM_RATE_BURST` | `16` | 桶容量：冷启动/并发批次一次放完，之后匀速补 |
| `MARKET_UPSTREAM_RATE_MAX_WAIT` | `2.0` | 排队上限（秒）。远小于 `HTTP_TIMEOUT=10`，排不上就尽快降级，不把请求叠起来 |

要点：

- **按 host 分桶，不全局串行**：东财（`push2` / `push2his`）的桶满了只拖慢东财，
  腾讯 / 新浪 / 同花顺各自一个桶，与熔断的 host 口径一致。
- **预留式排队**：`TokenBucket.reserve()` 预支一个令牌并返回「还要等多久」，并发 N 个
  请求拿到 now、now+1/rate、now+2/rate… 互不相同的时点，各睡各的那一拍，醒来不重试。
  重试式（取不到就 `sleep(wait)` 再试）在并发下会惊群：只有一个能拿到令牌，其余重算出
  更小的等待，而 `monotonic + 1e-10` 在浮点精度下不前进 → 空转活锁。
- **排队超上限即降级**：抛 `UpstreamRateLimited`（`UpstreamBlocked` →
  `httpx.ConnectError`），适配器现有的 `except httpx.HTTPError` 转 `DataUnavailable`、
  fallback 链照旧；带重试的适配器（东财 / 同花顺 / 竞价 / 全市场快照）识别后直接 `break`，
  不再退避重试。日志 `event=upstream.rate_limited source=… host=… waited=…s queue=…`
  （被延后但最终发出记 debug，排队超上限记 warning）。
- **熔断在外、限速在内**（`build_client` 的组合顺序）：冷却期 `before_call` 直接短路，
  根本不进限速器、**不消耗令牌**；限速超时是「我们主动没发」，`CircuitBreakerTransport`
  也不记账——否则高负载会自己把熔断器打开，形成「限速 → 失败 → 熔断 → 更久不可用」。
- **剩余风险**：桶在进程内，多 worker 部署时实际上游速率 = `RATE_LIMIT × worker 数`；
  横向扩容前要换 Redis 令牌桶或让单一采集进程供数（与缓存/熔断同一条待办）。

## 四之二、指数报价字段映射（f17 vs f46）

东财有两套报价接口，**字段编号不通用**，最容易踩的是「开盘价」：

| 接口 | 用途 | 开盘价 | 说明 |
|---|---|---|---|
| `push2/api/qt/stock/get` | 个股快照 | **f46** | `parse_quote` 用 `f46` |
| `push2/api/qt/ulist.np/get` | 批量指数报价 | **f17** | `parse_index_quote` 用 `f17`（`INDEX_QUOTE_FIELDS` 只取到 `f17`） |

`ulist` 里对**指数**给 `f46` 会返回 `"-"`（`f17` 才是开盘价）。2026-11-30 现场
实测 14 个中国指数：`f17` 全部落在当日 `[f16, f17]` 区间内（如 sh `open=3600.54`
∈ `[3592.51, 3671.34]`），`f46` 全为 `"-"`。所以**不要**把个股的 `f46` 套到指数上。

`ulist` 指数报价字段（`INDEX_QUOTE_FIELDS`）：

| 字段 | 含义 |
|---|---|
| `f2` | 现价 |
| `f3` | 涨跌幅（%，原始值，解析时 ÷100 转 ratio） |
| `f4` | 涨跌额 |
| `f6` | 成交额 |
| `f12` / `f13` | 代码 / 市场（`1.` 沪 `0.` 深 `2.` 中证） |
| `f14` | 名称 |
| `f15` / `f16` | 当日最高 / 最低 |
| `f17` | **开盘价** |
| `f18` | 昨收 |
| `f124` | 报价时间戳（epoch 秒） |

**开盘价合理性校验**（`parse_index_quote`）：`open` 必须落在当日 `[low, high]` 内，
越界视为上游串字段/停牌脏值 → 置 `None` 并记 `WARNING`（`指数 … 开盘价越界，置 None`），
**宁可缺口也不拿错误数字冒充开盘价**。

**容易混用的坑**（2026-11-30 现场）：`/market/indexes` 一度给出 `sh open=3482.38`
（低于当日 `low=3592.51`），根因不在字段编号——是 `ListIndexes._apply_quote` 叠加实时
报价时只换了 `price/high/low` 却漏了 `item["open"]`，把**上一交易日**的 open 混进今日
OHLC。修复后 `_apply_quote` 一并更新 `open`（`quote.open` 为 `None` 时置 `None`），
`/market/indexes`、`/market/index-snapshot`、`market_feed`、唤醒 prompt 行情流四路
拿到同一个正确 open。

## 五、怎么验证

```bash
cd backend
pytest tests/test_datasource_registry.py -q   # 注册表 / 模板 / 默认装配
pytest tests/test_adapter_conformance.py -q   # 类型、空结果、异常收敛
pytest tests/test_upstream_guard.py -q        # 合批缓存 / 源级熔断 / 腾讯主备 host
pytest tests/test_upstream_ratelimit.py -q    # 按 host 令牌桶 / 排队超上限 / 并发速率 / 与熔断组合
pytest tests/test_index_open_price.py -q       # 指数开盘价 f17 映射 / 越界置 None / 两接口一致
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
| 日志刷 `event=upstream.cooling_down source=…` | 该 host 被判死（连续失败 ≥ `MARKETDATA_CIRCUIT_FAILURES`），冷却期内不发请求、直接降级；先看是不是被封 IP，别急着调阈值 |
| 某个源「突然没有报错也没有数据」 | 多半在冷却期里走缓存/日线；`event=upstream.recovered` 出现即恢复，接口照常返回 `gap` |

## 七、相关文档

| 主题 | 文档 |
|---|---|
| Port 设计原则、返回模型、Adapter 清单、硬约束 | `data-source-port.md` |
| 各数据源端点清单与坑 | `data-source-inventory.md` |
| 时间语义（as_of / ingested_at / 三对齐） | `time-semantics.md` |
| 采集调度（涨停池 15:05、龙虎榜 17:00–20:00 窗口轮询、竞价 09:25） | `collection-schedule.md` |
| 交易规则基准（涨跌停/复权/费用） | `trading-rules-reference.md` |
| 术语（ratio、池子、时点） | `glossary.md` |
