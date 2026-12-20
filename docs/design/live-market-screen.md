---
title: 盘中全市场选股扫描设计（箱体突破优先）
aliases: [盘中选股扫描, live-market-screen, 盘中突破扫描, live screen, 箱体突破扫描]
status: draft
updated: 2026-12-10
tags: [doc/design, domain/analysis, domain/marketdata, domain/system, domain/shared]
code_anchor: [docs/collection-schedule.md, docs/pattern-screening.md, docs/event-catalog.md, backend/app/system/application/scheduler.py, backend/app/analysis/domain/screen_fields.py, backend/app/analysis/domain/indicators.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/shared/events/domain/catalog.py]
---

# 盘中全市场选股扫描设计（箱体突破优先）

> 输入：任务「设计：盘中全市场选股扫描（箱体突破优先）」。
> 本文只出**可执行设计**：扫什么、数据从哪来、结果怎么消费、多久扫一次、按什么顺序落地。**不改业务代码、不写迁移、不动采集链路**。
> 基线：`BBcactus/squirrelfish` @ `7e2ed4f7`（`develop` 同 head）。术语沿用[术语表](../glossary.md)、[架构](../architecture.md)、[采集调度表](../collection-schedule.md)、[形态筛选](../pattern-screening.md)、[事件目录](../event-catalog.md)。

## 0. 结论先行

1. **缺的不是「再写一个筛选器」，是「今日还没有日线」**。`screen_query` / `GET /analysis/patterns` 都只读已定格日线，今日 `kline_daily` 15:10 才落地、`as_of=15:30`；盘中查只能返回到上一交易日。所以本设计只补一条**盘中链路**：箱体从 `kline_daily` 现算最近 20 根已完成日线，今日价量走**一次全市场批量快照**，命中落一张小表并发事件。盘后 `screen_query` 一行不改。
2. **箱体现算，但只算 20 根。「物化行 + 补一天」是错口径**。`box_high_20(T-1)` 的窗口是 `T-21..T-2`，`max(box_high_20(T-1), high(T-1))` 实际得到 **21 根**的最高价（多带 `high(T-21)`），在「T-21 是区间最高」时会漏掉本该命中的票。所以扫描直接从 `kline_daily` 取 `T-20..T-1` 的 `high/low` 做一次 `GROUP BY code` 的 max/min（≈11 万窄行），与盘后 `box_high_20(T)` 同一定义；S1 用「重算值 == 物化值」做对拍门禁（§4.1 有推导与否决理由）。
3. **第一版只有一个形态：`box_breakout_20`（放量突破 20 日箱体上沿）**。条件：`price > 箱体上沿` + `量比 ≥ 1.5` + `箱体振幅 ≤ 25%` + `箱体振幅 ≥ 3%` + `成交额 ≥ 1000 万` + 非 ST。最小集写死在注册表里，第二个形态（回踩不破 / 首阴）只加一条 spec。
4. **条件注册另起 `analysis/domain/live_patterns.py`，不复用 `patterns._build_registry()`**。理由：patterns 的谓词吃「完整日线窗口 + 当日 bar」，盘中当日 bar 不存在；伪造半日 bar 会悄悄改掉 `volume_breakout` 的均量分母与「前高」口径，而那份口径是全站共用的（理由与备选见 §3.3）。箱体的**定义**仍以 `indicators.py` 为准，live 侧只复用它的 max/min（对拍防漂移）。
5. **数据路径：`ulist` 批量快照，100 只/批、56 批 ≈ 2.8s**，与 `sector-flow-live` 同一个上游、同一层 host 令牌桶。字段要 `f2/f3/f5/f6/f10/f12/f14/f18/f124`。**f5 可以一次批量带上**：`ULIST_FIELDS` 本来就含 f5（`eastmoney.py:115`，`get_quotes` 用它填 `Quote.volume`），`VALUATION_FIELDS` 已含 f10（`:129`，量比）。剩下的是 S0 实测确认（§7 S0 门禁）。
6. **结果两张出口：表 `screen_live_hit`（事实，盘中可查、可回放）+ 事件 `market.box_breakout`（P1，订阅者被动收到）**。dedupe 键 `screen:box_breakout_20:{day}:{code}`：同一天同一只只发一次事实。事件必须新增类型——`market.watch_hit` 是「观察条目命中」、定向给条目所属 agent，全市场广播复用它会让每个订阅者被迫建 5000 个 watch item（§5.3）。
7. **频率默认 180 秒、只在连续竞价 09:35–11:30 / 13:00–14:57 跑**；`collection.screen_live.interval_seconds`（数据源页可调，改完即生效，`CollectionSwitch.apply` 不重启）。阈值是全局 env（`SCREEN_LIVE_*`），个性化交给 agent 在订阅 `where` 里做——payload 带 `volume_ratio/break_pct/box_amp`，`where` 支持数值比较。
8. **分四片**：S0 可行性实测（0.5d，无生产代码）→ S1 数据+落库（1.5d）→ S2 扫描用例+事件+调度（1.5d）→ S3 REST+前端可见性（1d）。每片门禁见 §7；S0 不通过则整条方案不启动（含回退方案）。

---

## 1. 现状与漏检根因（证据）

| 事实 | 位置 | 对设计的含义 |
|---|---|---|
| `DataScheduler` 每 20s 扫任务表，采集并发上限 2；interval 间隔可被数据源页覆盖 | `backend/app/system/application/scheduler.py:313`、`:382`（`add_interval_job`）、`:524-527`（`_effective_interval`）；`backend/app/main.py:399-403` | 新扫描直接挂 interval job，频率不用另造一套配置 |
| `sector-flow-live` 每 2 分钟全市场 `clist` 分页（≈5570 只），只取 `f62/f6/f3/f2`，落 `sector_flow_tick` | `backend/app/marketdata/application/sector_flow_local.py:460`、`eastmoney.py:144`、`models.py:470` | 批量路径已验证；但**它不取 f5/f10**，所以扫描不能只读它（§4.4） |
| 竞价探活曾从全市场收窄到 1-2 只，因风控 | `a937c2f7` | 一切新增上游访问必须批量 + 限速 + 可关 |
| `box_*` 字段已物化 60 个交易日，日任务 15:32；窗口是 `bars[-n-1:-1]`（含 t-1、不含 t） | `backend/app/analysis/domain/indicators.py:15-16`、`:421-429`、`scheduler.py:1173` | 物化行不能直接用于盘中（差一根，§4.1）；但它的**定义**就是 live 侧的唯一口径，S1 用它对拍 |
| `screen_query` / `/analysis/patterns` 读 `kline_daily` 最大 `trade_date` | `backend/app/analysis/infrastructure/screen_repository.py:274-278`、`pattern_screen.py` | 盘中最大日期 = 上一交易日 → 今日突破必然漏检 |
| 任务页只执行/暂停/恢复，`schedule` 只读；频率在数据源页 | `docs/collection-schedule.md`、`backend/app/system/domain/datasource.py` | 要让频率可调，必须新增 `EndpointSpec`（现在 `sector-flow-live` **没有** spec，只有 env，所以它调不了——新扫描不要重复这个缺口） |
| `ulist` 整段可能 `Server disconnected`（2026-11 实测） | `eastmoney.py:437-451` | 批量要有分批重试与覆盖率 gap，不能「一批失败当全市场无突破」 |
| 东财 `f5` 是**手**，库内统一存**股** | `eastmoney.py:2172` 注释、多处 `volume_hands * 100` | 新适配器必须 ×100，否则量级差 100 倍 |

**根因一句话**：不是筛选条件不够，是「今日」这根 bar 在盘中根本不存在；而 agent 目前只能主动轮询工具，没有「被动收到突破」的通道。本设计同时补数据与通道。

---

## 2. 术语与口径（S2 落地时补进 `docs/glossary.md`）

| 术语 | 定义 | 不叫 |
|---|---|---|
| **箱体突破（box breakout）** | 当日现价严格高于「最近 20 根已完成日线（含昨日）的最高价」，且量比达到阈值 | 新高、创新高（那是 `close > 前 N 日最高收盘` 的另一种口径）、突破信号 |
| **箱体上沿（20 日）** | `max(high)` over `T-20..T-1`，与盘后 `box_high_20(T)` 同一定义 | 压力位、箱体高点 |
| **箱体下沿（20 日）** | `min(low)` over `T-20..T-1`，与 `box_low_20(T)` 同一定义 | 支撑位 |
| **箱体振幅（20 日）** | `(箱体上沿 − 箱体下沿) / 箱体下沿`，即 `box_amp_20` | 波动率 |
| **盘中扫描拍（scan tick）** | 一次「全市场批量快照 → 求值 → 落命中」的完整轮次，默认 180 秒一拍 | 扫描任务、轮询 |
| **量比（volume ratio）** | 东财 `f10`：当日累计成交量 ÷ 过去 5 日平均每分钟成交量 ÷ 当日已开盘分钟数；multiple，2.0 = 2 倍 | 放量倍数（`vol_mult` 是日线口径） |

> 口径纪律：「箱体突破」与已有的「放量新高」`volume_breakout`（`docs/pattern-screening.md`）**不是同义词**：后者的「前高」是前 N 日最高**收盘**、量是**日线均量**；前者用**最高价**与**盘中量比**。两个名字都要保留，不能互相替代。

---

## 3. 决策 1：扫描条件集

### 3.1 第一版最小条件集（`box_breakout_20`）

| # | 条件 | 字段 / 计算 | 默认值 | 理由 |
|---|---|---|---|---|
| C1 | 突破箱体上沿 | `price > box_high`，严格 `>` | — | `box_high` = 最近 20 根已完成日线的最高价，与盘后 `screen_query` 的 `box_high_20` **同口径**；严格 `>` 避免「等于上沿」的噪声 |
| C2 | 放量 | `volume_ratio ≥ 1.5`（`f10`） | 1.5 | 量比日内已按开盘时长归一，09:35 就能用；不用当日成交量除「5 日均量」，避免半天量当天量 |
| C3 | 箱体够窄 | `box_amp ≤ 0.25` | 0.25 | 排除宽幅震荡冒充箱体；`0.15` 是 `box_days` 的 `amp_cap` 默认（用于「连续几天都在箱体里」），不是「20 日振幅上限」，两个阈值不要混用 |
| C4 | 箱体有实体 | `box_amp ≥ 0.03` | 0.03 | 振幅 3% 以下的一字横盘，突破没有信息量 |
| C5 | 流动性 | `amount(f6) ≥ 1000 万` | 1e7 | 排除买不进的冷票；S0 按实际分布校准（早盘累计额天然偏小） |
| C6 | 非 ST | `securities.is_st = false` | 排除 | ST 涨跌幅 5% 且 mandate 常禁买；留配置 `SCREEN_LIVE_INCLUDE_ST` 可放开 |
| C7 | 价格有效 | `price` 非空且 `> 0` | — | 停牌 / 未开盘拿不到价，**不当 0**，计 gap |

不纳入第一版的：`up_from_low_N`（离箱底涨幅）、`drawdown_from_high_N`、`box_days_N`。

- `up_from_low`：突破成立时它几乎等于 `box_amp`，信息冗余；真要做「不追高」应改成 `price/箱底 ≤ X`，那是另一条产品口径，等有人真用再加。
- `box_days_N`：要按 `amp_cap` 逐票回溯连续窗口（`rolling_rule`），一次扫描 5500 票算不起，且它只描述「横盘多久」，不改变突破是否成立；v1 不做，P2 需要再离线算一份物化值。
- `drawdown_from_high`：日内高点信息要 `f15`，第一版快照不带，减少字段面。

### 3.2 阈值分布与「谁来做个性化」

全局阈值必须**宽**（1.5 / 25% / 1000 万），否则不同风格的 agent 会被同一个严阈值卡死。个性化放在**订阅**上：事件 payload 带 `volume_ratio / break_pct / box_amp / amount`，agent 订阅时写 `where`（`{"field": "volume_ratio", "op": "gte", "value": 2.5}`），匹配在 `shared/events/domain/matching.py` 一处完成。阈值能不能进配置中心（`/admin/config`）：v1 不进——数据源页的可编辑参数是固定集合（`_INTERVAL_PARAMS`），塞阈值要么扩参数语义、要么另开配置页；env（`SCREEN_LIVE_*`）够用，P2 有真实需求再搬。

### 3.3 可扩展注册方式

**结论**：另起 `backend/app/analysis/domain/live_patterns.py`，与 `patterns.py` 平行；箱体算法与字段名复用 `indicators.py` / `screen_fields.py`。

```python
# backend/app/analysis/domain/live_patterns.py（草案，纯领域，零框架依赖）
@dataclass(frozen=True, slots=True)
class LiveMatch:
    metrics: dict[str, float]       # break_pct / volume_ratio / box_amp …
    reason: str                     # 一句话口径，进事件 payload 与审计

@dataclass(frozen=True, slots=True)
class LiveScreenRow:
    code: str; name: str; is_st: bool
    price: float; change_pct: float | None
    volume_ratio: float | None; volume: int | None; amount: float | None
    box_high: float; box_low: float | None; box_amp: float | None
    as_of: datetime                 # 上游 f124

@dataclass(frozen=True, slots=True)
class LiveThresholds:
    vol_ratio_min: float = 1.5
    box_amp_min: float = 0.03
    box_amp_max: float = 0.25
    amount_min: float = 1e7
    include_st: bool = False

@dataclass(frozen=True, slots=True)
class LivePatternSpec:
    name: str                       # "box_breakout_20"
    title: str                      # "箱体突破（20 日）"
    definition: str                 # 中文口径，直接进 payload/文档
    evaluate: Callable[[LiveScreenRow, LiveThresholds], LiveMatch | None]

LIVE_PATTERN_SPECS: Mapping[str, LivePatternSpec] = _build_live_registry()
```

新增形态 = 加一条 spec（`evaluate` 返回命中指标或 `None`），用例、存储、事件、REST 都不用改。

**为什么不复用 `patterns._build_registry()`**：

1. `patterns` 的谓词签名吃 `PatternContext(code, bars, as_of_trade_date, prev_trade_date, ...)`，`bars[0].trade_date` 必须是「已定格的当日」。盘中当日 bar 不存在；要复用就得伪造一根「半日 bar」，而 `volume_breakout` 的分母是「前 N 日日均量（不含当日）」、`close > 前 high_window 日最高收盘` —— 同一份 `CONDITION_SPECS` 同时服务 `/analysis/patterns`、`screen_query`、回测，**改语义就是全站口径漂移**（铁律 1/3）。
2. patterns 的返回值是「条件是否命中」，它的输入里没有「20 根已完成日线的最高价」这种**区间端点**概念（`box_high` 只在指标层出现）；这层差异属于 live 链路，不该塞进日线谓词。
3. 反向复用是安全的：箱体的**定义**以 `indicators.py` 为准（`window = bars[-n-1:-1]`，`max(high)/min(low)`，`selectors` 见 `:421-429`），live 侧用同一条 SQL 复现，S1 对拍；字段名沿用 `screen_fields.py` 的 `box_high_20 / box_low_20 / box_amp_20`。

**备选（否）**：给 `ConditionSpec` 加 `intraday: bool` 分支，盘中走另一套求值。两套语义挤进一个 dataclass，测试与文档都要分叉；否决。**备选（否）**：不建注册表、条件写死在用例里。第二个形态一定来，且 REST 需要按 `pattern` 名过滤；否决。

---

## 4. 决策 2：数据路径

### 4.1 箱体：从 `kline_daily` 现算最近 20 根已完成日线

盘后 `screen_query` 在 T 日看到的 `box_high_20(T)`，定义是「**最近 20 根已完成日线**的最高价」（`indicators.py:15-16`、`:421-425`：`window = bars[-n-1:-1]`，含 `t-1`、不含 `t`）：

```
box_high_20(T) = max(high[T-20 .. T-1])      # 20 根，最后一根是昨日
box_low_20(T)  = min(low [T-20 .. T-1])
box_amp_20(T)  = (box_high - box_low) / box_low
```

这个窗口在盘中**完全可得**（`T-1` 及更早的日线都已定格），所以直接算：

```sql
SELECT code, max(high) AS box_high, min(low) AS box_low, count(*) AS bars
FROM kline_daily
WHERE trade_date BETWEEN :t_minus_20 AND :t_minus_1   -- 日历上 T 前第 20 个到第 1 个交易日
GROUP BY code
HAVING count(*) = 20                                   -- 挡掉上市不足 20 根 / 长期停牌缺根
```

成本：20 个分区日 ≈ 11 万窄行扫一遍，返回 ≈5500 行；`kline_daily` 主存不复权原价（铁律），读 `high/low` 不需要任何复权换算。

**为什么不用「物化行 + 补一天」（这是最容易踩的坑）**：

- `box_high_20(T-1)` 是 T-1 收盘后物化的那一行，它的「今天」是 T-1、窗口因此是 `T-21..T-2`。所以
  `max(box_high_20(T-1), high(T-1))` = `max(high[T-21..T-1])` —— **21 根**，比 `box_high_20(T)` 多一根 `high(T-21)`。
- 后果不是「差一点点」：当 `T-21` 那根正好是这 21 根的最高价时，算出的上沿高于真实 20 日高 → **漏报**（价格已经突破真实箱体，却因陈旧高点不算命中）；低侧同理会把 `box_amp` 抬高，白白卡在 C3 之外。
- 想精确修掉这个偏差，需要 `high(T-21)` 以及「去掉一个最大值后的次大」——物化行里没有次大，只能回去读原始 bar。既然都要读，不如把 20 根一次读完（§4.1 的 SQL）。
- 附带收益：箱体不再依赖 `fact_indicator_daily` 的物化健康（漏跑 / 回填延迟都不影响扫描），也不再依赖 `data_version`。

**漂移风险怎么控**：live 侧只复现「20 根 + max/min」一行聚合，真实风险是窗口差一根（已在上文钉死），而不是算法写错；S1 门禁用历史样本对拍「重算值 == 同一天物化 `box_high_20/box_low_20/box_amp_20`（误差 ≤ `numeric` 精度）」，把口径漂移变成会红的测试。

**备选（否）**：读 `fact_indicator_daily(T-1)` 的 `box_high_20 / box_low_20` 直接用。它**少一根 T-1**：昨日创了新高时，今日价格只要超过「前 20 日（不含昨日）」就算命中 → **误报**，且和盘后 `screen_query` 的数字对不上。否决。
**备选（否）**：`fact_indicator_daily(T-1)` + 昨日 `high/low` 合并（本文初稿写法）。21 根窗口、漏报，见上。否决。
**备选（否）**：把 `box_high_21` 之类的新指标加进 `indicators.py` 物化。要多存一列并多跑一次全量回填，为了 intraday 的一个中间量污染日线口径；等真有必要再说。

### 4.2 今日价量：一次全市场 `clist` 分页快照

| 项 | 取值 | 依据 |
|---|---|---|
| 上游 | `https://push2.eastmoney.com/api/qt/clist/get` | S1-fix（2026-12-11）从 `ulist.np/get` 切换：ulist 约 30% 批整段 `Server disconnected`（S0 3 拍 failed_batches 60/60、18/60、17/60，墙钟 35–41s）；clist 是 `sector-flow-live` 每 2 分钟的生产路径 |
| 筛选 | `fs=ALL_A_SHARE_FS`（沪深主板/创业/科创/北交），`fid=f12`、`po=0`、`ut=PUSH2_UT` | `eastmoney.py` 的 `ALL_A_SHARE_FS` / `PUSH2_UT`，与 sector flow 同口径 |
| 分页 | `pz=100` 硬上限（`RANKING_PAGE_SIZE=100`）；首页取 `total` 定页数，其余页 8 并发（`LIVE_SCREEN_PAGE_CONCURRENCY=8`）；无失败页时 total 必须与去重行数一致 | 全市场 5932 只 ≈ 60 页 |
| 字段 | `f2` 现价、`f3` 涨跌幅%、`f5` 成交量(手)、`f6` 成交额(元)、`f10` 量比、`f12` 代码、`f14` 名称、`f18` 昨收、`f124` 快照时间 | clist 同样返回 f18/f124（2026-12-11 实测 100/100 非空） |
| 规模 | ≈5570 只有价 / 60 页；3 拍实测 0.45–0.48s（并发 8） | 2026-12-11 生产同款 `PinnedNetworkBackend` 实测 |
| 单位 | `f5` 手 → **×100 存股**；`f6` 元；`f10` multiple | `parse_live_screen_row` |
| as_of | 逐页 `f124` → `timestamptz`；缺失才回落采集时刻，并记 gap | `parse_valuation_row` 同口径 |
| 重试 | 页级失败按 `retry_delays`（默认 5s/30s/2min）重试；一轮零成功提前收手；失败页数进 `failed_batches`，整批拿不到抛 `DataUnavailable` | `get_live_screen_quotes` |

**`f5`/`f10` 结论（S0 实测已确认）**：同一 clist 页里同时返回。2026-12-11 生产同款传输实测 100 只抽样（79 只有价）f5/f10 非空率均 100%，`f6/(f5×100×price)` 落在 0.965–1.020，手→股换算正确。**注意**：clist 与 ulist 一样会被「坏 CDN 边缘」断连，生产必须走 `PinnedNetworkBackend`（`container.py` 装配）；`scripts/probe_screen_live.py` 已在 2026-12-11 改为 `install_edge=True`（脚本跑默认 asyncio 循环，socket 补丁生效），裸 DNS 直连的断连不再被误判成端点不可用。

### 4.3 新适配器与用例形状（不动现有集合）

- `marketdata/domain/models.py`：新增 `LiveScreenQuote`（code/name/price/change_pct/prev_close/volume/amount/volume_ratio/as_of）与 `LiveScreenQuoteBatch`（rows/requested/failed_batches/empty_codes/as_of_stats）——**不改** `ValuationRow` / `FlowTick`。
- `marketdata/domain/ports.py`：`LiveScreenQuotePort.get_live_screen_quotes(codes) -> LiveScreenQuoteBatch`。
- `marketdata/infrastructure/eastmoney.py`：`get_live_screen_quotes(codes)`，走 `clist/get` 全市场分页（首页 `total` → 其余页 8 并发；页级失败进 `failed_batches`，整批拿不到抛 `DataUnavailable`），复用同一 `_get_json` → 同一 host 令牌桶、同一 `endpoint="clist/get/live-screen"` 打点。
- `marketdata/application/get_live_screen_quotes.py`：`GetLiveScreenQuotes`（薄封装，返回 batch，不平铺成 `ToolResult`——它是内部用例，不是 MCP 工具）。
- `analysis/application/scan_live_screen.py`：`ScanLiveScreen` 用例，依赖三个 port：
  - `LiveScreenHistoryPort.load(prev_trade_dates) -> LiveScreenHistory`（codes + `box_high/box_low/box_amp`，实现 `analysis/infrastructure/live_screen_store.py`：一条 `kline_daily` 的 `GROUP BY code` 聚合 + `securities` 补 `name/is_st`，跨域只读用 `table()` 投影，不 import 对端 ORM）；
  - `LiveScreenQuotePort`（analysis 侧 Protocol，签名与 marketdata 用例一致，装配时注入 `GetLiveScreenQuotes`）；
  - `LiveHitStore.upsert(...)` + `list_unpublished(trade_date, pattern)` + `mark_published(...)`。
- 装配：`backend/app/main.py`，与 `_poll_sector_flow` 同一形状；`if marketdata.get_live_screen_quotes is not None: scheduler.add_interval_job("screen-live", settings.screen_live_interval_seconds, _scan_live_screen)`（item 498 起**不再有 `settings.screen_live_enabled` env 门**：开关只在后台 `collection.screen_live.enabled`，默认开，与迁移前的 env True 等价；`settings` 里的间隔只是注册默认值，冷却与前拍间隔都走 `CollectionSwitch.job_interval`）。analysis 用例不直接打 HTTP（与 `screen_repository` 一致：analysis 只读事实），上游调用全部由 marketdata 用例承担。

### 4.4 不采用的数据路径（写清理由，避免以后重推）

| 方案 | 为什么不用 |
|---|---|
| 逐只 `stock/get` 扫 5935 只 | 东财风控（item 170 教训）；`GetQuotes` 一次上限 50 只，也不够 |
| 复用 `sector_flow_tick`（每 2 分钟已有全市场价+额） | 缺 f5/f10；价格最多旧 2 分钟；会把扫描节奏绑死在 `sector-flow-live` 上（它停扫描就盲）；且该表只留 5 天，做不了当日回看以外的事。**若**未来上游预算紧张，可作为「先读 tick 粗筛、只对候选补 f10」的优化项，不进 v1 |
| 给 `sector_flow_tick` 加 f5/f10 列 | 直接改现有采集链路（本任务禁区），且 tick 表是资金流口径，塞量比会让两个用途互相拖累 |
| 在 marketdata 另落一张全市场盘口表再让 analysis 只读库 | 每拍 5500 行 × 80 拍 ≈ 44 万行/天，与 `sector_flow_tick` 重复；收益只是「analysis 不碰上游」，代价是写放大与保留期管理 |
| 用 `GET /analysis/patterns` 盘中撒一个 `as_of=now` 参数 | 当日 `kline_daily` 不存在，参数怎么传都变不出数据 |

### 4.5 覆盖率与 gap 口径（缺数据不当 0）

| gap key | 触发 | 处置 |
|---|---|---|
| `screen_live.prev_bar_stale` | `kline_daily` 最大日期 ≠ 日历上一交易日（采集漏跑） | 整拍跳过（`ran=False`），不发事件 |
| `screen_live.history_short:N` | 最近 20 个交易日不足 20 根 bar（新股 / 长期停牌） | 该票跳过，计数进 task_run |
| `screen_live.quote_batch_failed:N` | 单批重试后仍失败 | 该批 100 只本轮缺席，计数 |
| `screen_live.coverage_low` | 覆盖率 < 50% | 命中照写（命中是真事实），gap 让任务页亮黄；**不**当成「全市场无突破」 |
| `screen_live.price_missing:N` | `f2` 为空/≤0（停牌） | 跳过 |
| `screen_live.volume_ratio_missing:N` | `f10` 为空 | 跳过 C2（不放行），计数 |
| `screen_live.stale_snapshot` | 多数批 `f124` 早于 `now - 2×interval` | 整拍跳过 |

---

## 5. 决策 3：结果消费

### 5.1 新表 `screen_live_hit`（事实出口，盘中可查/可回放）

```sql
CREATE TABLE screen_live_hit (
    trade_date      date        NOT NULL,
    pattern         text        NOT NULL,          -- 'box_breakout_20'
    code            text        NOT NULL,
    name            text        NOT NULL,
    price           numeric(10,3) NOT NULL,        -- 最近一拍的现价
    change_pct      numeric(7,4),                  -- ratio
    volume_ratio    numeric(7,4),                  -- f10，multiple
    volume          bigint,                        -- 股（f5 手 ×100）
    amount          numeric(18,2),                 -- 元
    box_high        numeric(10,3) NOT NULL,        -- 20 根已完成日线最高价
    box_low         numeric(10,3),
    box_amp         numeric(7,4),                  -- (box_high-box_low)/box_low
    break_pct       numeric(7,4),                  -- price/box_high - 1
    is_st           boolean     NOT NULL DEFAULT false,
    first_seen_at   timestamptz NOT NULL,          -- 当日首拍命中
    last_seen_at    timestamptz NOT NULL,          -- 最近一拍命中
    hit_count       integer     NOT NULL DEFAULT 1,
    max_break_pct   numeric(7,4),
    max_volume_ratio numeric(7,4),
    as_of           timestamptz NOT NULL,          -- 上游 f124
    ingested_at     timestamptz NOT NULL,
    event_published_at timestamptz,                -- 事件已投递；NULL = 待发（重试依据）
    PRIMARY KEY (trade_date, pattern, code)
);
CREATE INDEX ix_screen_live_hit_board
    ON screen_live_hit (trade_date, pattern, first_seen_at DESC);
```

- **写入**：`INSERT … ON CONFLICT (trade_date, pattern, code) DO UPDATE`，只更新 `last_seen_at/price/change_pct/volume_ratio/volume/amount/as_of/ingested_at`，`first_seen_at` 不动，`hit_count+1`，`max_*` 取大。
- **规模**：主键天然去重，一天最多 = 当日命中只数（S0 估 20–200），远小于 `sector_flow_tick`。
- **保留期**：`SCREEN_LIVE_HIT_RETENTION_DAYS=30`（≈30 个交易日、最多 3 万行内），日任务 16:38 清理，形状照 `marketdata/application/purge_sector_flow_ticks.py`。为什么不是 5 天：这条表要支撑「最近一个月突破过什么」的统计；为什么不是永久：它是盘中噪声快照，不是日频事实。
- **事件重试**：先落表、再发事件、发成功写 `event_published_at`；下一拍对 `event_published_at IS NULL` 的行补发。dedupe 键让补发不会产生第二条事实（at-least-once + 幂等）。

### 5.2 事件 `market.box_breakout`

| 项 | 值 |
|---|---|
| type | `market.box_breakout`（新类型，中文名「箱体突破」） |
| severity | **P1**（与 `market.limit_up` / `market.break_board` 同级） |
| origin | `scheduler` |
| subject | `subject_type="stock"`、`subject_id=code` |
| payload | `pattern, code, name, price, change_pct, volume_ratio, amount, box_high, box_amp, break_pct, trade_date, as_of` |
| dedupe_key | `screen:{pattern}:{day}:{code}`，如 `screen:box_breakout_20:2026-12-10:600000` |
| 唤醒 | 发给**订阅者**（不做 `target_agent_id` 定向）；不订就不收，事件仍落库可查 |
| 发布时机 | 每拍对「本轮新命中」发一次；同一 code 当日只一条 |

**为什么 P1 不是 P0**：P0 会绕过静默、日预算与冷却（`docs/event-catalog.md`），一天几十条突破会直接吃掉 agent 的唤醒预算并产生大量无效 wake；P1 走预算与冷却，订阅者还能用 `budget.max_severity` / 退订自己收窄。**为什么不是 P2**：P2 是最低队列优先级，「被动收到」是这条链路的核心价值，P2 在忙时会长期排队。**备选**：只落库不发事件、由 agent 轮询——否决，那等于把今天的问题换个地方。

事件量估算：S0 会给出「默认阈值下每拍命中数」。按 20 只/拍 × 80 拍/日上限 1600，但 dedupe 后**每日上限 = 当日命中只数**（20–200 量级），与 `market.limit_up` 同量级，不构成新的事件洪水。

### 5.3 为什么不复用已有类型

| 候选 | 否决理由 |
|---|---|
| `market.watch_hit` | 语义是「某条观察条目命中」，定向给条目所属 agent；全市场广播要么给每个 agent 造 5000 条 watch item，要么把 `watch_item_id` 语义掏空。新增同义类型是 bug，**偷用不同义类型**同样是 bug |
| `market.limit_up` / `break_board` | 涨停池事实，不是形态事实；混用会让订阅「涨停」的 agent 收到一堆没涨停的票 |
| `agent.screen_result` | 那是人类选股请求的**结构化回调**，有 `screen_request` 表与请求生命周期，方向相反（agent → 平台），不能当平台广播用 |

事件目录登记纪律：**S2 与 `catalog.py` 同提交**写进 `docs/event-catalog.md`（表加一行 + 中文名 + 前端 `frontend/src/lib/event-catalog.ts`）。本设计阶段**不**先写事件目录：`scripts/check_docs.py` 对「文档已登记、代码未注册」判 **error**（`check_contracts`），提前写会让门禁变红。

### 5.4 读路径（S3）

- REST：`GET /api/v1/analysis/screen/live?trade_date=&pattern=box_breakout_20&limit=200`，返回 `{trade_date, pattern, as_of, hits[], coverage{requested, history_short, failed_batches, price_missing}}`，走 `api_ok` 包封。默认 `trade_date=今日`（交易日）或最近一个扫描日。
- MCP：v1 不加 `screen_live_get` 工具；agent 已被事件唤醒，需要历史时 `screen_query` 能查昨日定格。**补充（item 579）**：盘中实时选股改由 `screen_query` 的 `live: true` 模式提供（同一份 `compute_indicators` + T-1 历史 Bar + 当日实时快照合成今日 Bar，支持 `vol_mult_20`/`box_high_20`/`box_low_20`/`box_amp_20`/`box_days_20`/`sector_change_pct` 等实时 P1 兼容字段，口径与 `fact.live` 见 `docs/mcp-tools.md` §三之八；不写 `kline_daily`/`fact_indicator_daily`/`screen_live_hit`）；`screen_live_get`（回查某交易日 `screen_live_hit` 历史命中）仍为缺口。
- 前端：选股页加「今日盘中突破」视图（shadcn Table + Badge，不写说明书式小字），列：代码/名称/现价/涨跌幅/量比/箱体上沿/突破幅度/首见时间/命中次数。

**S3 落地（2026-12-11）**：读用例 `GetLiveScreenHits`（`analysis/application/get_live_screen_hits.py`）+ `SqlLiveScreenStore.latest_hit_date/list_hits/scan_coverage` + `LiveScreenView/LiveScreenCoverage`（domain）+ 路由 `GET /analysis/screen/live`；前端 `LiveBreakoutTab`（`/watchlist` 第四 tab「盘中突破」）+ `lib/live-screen-queries.ts`。`coverage` 四字段取自 `task_run`（`task_name='screen-live'`）最近一次 `ok` 执行的 `result.coverage`，没采到给 `null` 不填 0。

**后续缺口（不实现）**：MCP `screen_live_get` —— 查「某交易日盘中谁突破过（`screen_live_hit` 事件快照）」。v1 不加：agent 已被 `market.box_breakout` 唤醒拿到清单，历史回查用 `screen_query` 的日线重算即可；盘中实时条件选股已由 `screen_query(live=true)` 覆盖（item 579），但它查的是「当前快照满足条件」而非 `screen_live_hit` 历史拍。等出现「agent 需要主动回查磁盘盘中历史命中」的真实需求再加，届时同步 `docs/mcp-tools.md` 工具总数门禁。

---

## 6. 决策 4：频率与节流

### 6.1 时段闸门

- 只在**连续竞价**跑：`is_continuous_trading(now)`（`shared/kernel/time.py:140`，09:30–11:30 / 13:00–14:57）+ 交易日历。
- 首拍 **09:35**，不是 09:30：开盘 5 分钟量比样本太少、集合竞价残量会让量比虚高；`SCREEN_LIVE_START="09:35"` 可调。备选「09:30 起跑 + 09:45 前阈值抬到 2.0」复杂度更高，v1 不做。
- 收盘前最后 3 分钟（14:57–15:00 收盘集合竞价）不跑：价格不再连续，突破无意义。
- 与 `sector-flow-live` 同相位重叠（两者都在连续竞价）时由适配器 host 令牌桶串行化；56 批 ≈2.8s，占空比 <2%，可接受。S2 观测项：同一 tick 内两个 job 并发时 `failed_batches` 是否上升。

### 6.2 间隔与配置项

| 项 | 值 |
|---|---|
| 默认间隔 | **180 秒**（为什么不是 120：多一倍上游请求、和 `sector-flow-live` 同频抢令牌桶；为什么不是 300：突破晚 5 分钟才通知，对日内交易太慢） |
| 允许范围 | 60–600 秒（数据源页校验） |
| 配置项 | `collection.screen_live.interval_seconds` / `collection.screen_live.enabled` / `collection.screen_live.timeout / retries / degradation` |
| 生效方式 | 新增 `EndpointSpec(id="screen_live", schedule=SCHEDULE_INTERVAL, job_names=("screen-live",), probe="quotes", interval_seconds=180, min=60, max=600)`；`CollectionSwitch.apply` 热更新，**不重启** |

> 任务描述里的 `collection.screen-live.interval_seconds` 按代码约定落成 **`collection.screen_live.interval_seconds`**：端点 id 一律 snake_case（`quote_snapshot`、`market_intraday`），`config_key` 原样拼 id（`system/domain/datasource.py:141`）。kebab 只用于 job 名（`screen-live`）。

**顺带的缺口**：`sector-flow-live` 至今没有 `EndpointSpec`，所以它的间隔只能在 env 里改。本设计的 spec 是照着「应有的样子」写的；是否回填 `sector-flow-live` 的 spec 另开一张 issue，不在本切片里做（避免顺手改采集链路的可见性）。

### 6.3 阈值配置（env，不进数据源页）

> 开关与间隔不在这里：`screen_live_enabled` 已在 item 498 删除，跑不跑看后台 `collection.screen_live.enabled`（注册表默认开），间隔看 `collection.screen_live.interval_seconds`。下面的 `screen_live_interval_seconds` 只是注册默认值。

```python
# backend/app/core/config.py（S2）
screen_live_interval_seconds: float = 180.0
screen_live_start: str = "09:35"
screen_live_vol_ratio_min: float = 1.5
screen_live_box_amp_min: float = 0.03
screen_live_box_amp_max: float = 0.25
screen_live_amount_min: float = 1e7
screen_live_include_st: bool = False
screen_live_hit_retention_days: int = 30
```

理由见 §3.2：数据源页的可编辑参数是固定集合，阈值不是「采集参数」；另开配置面要新建 UI，v1 不值得。

### 6.4 单批节流与失败处置

- 批大小 100，**串行**（不并发打同一 host）；重试 5s/30s，连续 3 批失败提前收手，余下批次记 `failed_codes`。
- 整拍「一批都没拿到」→ `DataUnavailable` → 用例返回 `ran=False, skipped="data_unavailable"`，**不写表、不发事件**（不制造「今天没突破」的假象）。
- 用例每拍返回 `ScanOutcome.to_dict()`（`ran/skipped/hits/coverage/as_of/gaps`），进 `task_run`，任务页直接可见（`_needs_another_round` 认 `skipped`，不把空拍当失败）。

---

## 7. 决策 5：分片计划与验收门禁

### S0 可行性 spike（0.5d，无生产代码）

做四件事：① 用 `f2,f3,f5,f6,f10,f12,f14,f18,f124` 打一个 100 只的批，确认 f5/f10 同时返回；② 打全市场 56 批 × 连续 3 拍，量总耗时与失败批数；③ 用默认阈值跑一遍求值（本地脚本直接读 `kline_daily` 聚合 20 根 + 上述快照），记录每拍命中数与 `box_amp` 分布；④ 抽查 20 只 × 3 个历史日，把「脚本重算的箱体」与「同一天物化的 `box_high_20 / box_low_20 / box_amp_20`」对拍。

| 门禁 | 通过标准 | 不通过怎么办 |
|---|---|---|
| f5 可取 | 100 只批里 `f5` 非空率 ≥ 95%，且 `f6 / (f5×100×price)` 落在 0.9–1.3（≈VWAP/现价） | 退化为 C1+C3+C4+C5 条件，量能只展示不判定；或换 `f6` 近似并明确标 gap |
| f10 可取 | `f10` 非空率 ≥ 95% | 同上：去掉 C2，事件 payload 不含 `volume_ratio` |
| 批量可跑 | 56 批墙钟 ≤ 10s；连续 3 拍 `failed_batches = 0`；无 429/断连 | 扩间隔到 300s、或把批大小降到 50；仍不行则整条方案搁置并回来改设计 |
| 命中量级 | 默认阈值下每拍 1–200 只（记录分布） | >200：先抬阈值/加 ST 与流动性的排除；<1：阈值偏严，放宽后重测 |
| 箱体对拍 | 抽查 20 只 × 3 日，与物化 `box_*` 全等（差 ≤ 存储精度） | **先停下来查窗口**（差一根就别往下做）；确认后按 §4.1 口径修 SQL 再测 |
| 聚合成本 | 全市场 `kline_daily` 20 日 `GROUP BY` ≤ 300ms | 预热/加 `(trade_date, code)` 覆盖索引评估，或降频到 300s |

> 环境提醒：本设计所在的 Orca 工作区到 `push2.eastmoney.com` 的连接会被断开（`curl: (56) schannel`、`httpx RemoteProtocolError`），S0 必须在**有外网的开发机、交易时段**执行；spike 脚本一次性使用，结果（耗时/失败数/命中分布）贴回本文 S0 表下方，脚本不合并。

### S1 数据底座 + 落库（1.5d）

产物：marketdata 的新 port/adapter/用例（`LiveScreenQuote`、`get_live_screen_quotes`、`GetLiveScreenQuotes`）；analysis 的 `SqlLiveScreenStore`（20 日聚合历史 + 命中 upsert + 未发布查询）；`screen_live_hit` 迁移；`docs/data-model.md` 补表。

| 门禁 | 通过标准 |
|---|---|
| 单测 | 20 根窗口聚合（含 `HAVING count=20` 丢弃新股）、`f5×100` 单位、upsert 幂等（同日同票二次写入不增行、`hit_count` 递增）、缺 `f10` 不放行 C2 |
| 对拍 | 「SQL 重算」==「同日物化 `box_high_20/box_low_20/box_amp_20`」（最近 20 个交易日 × 抽样 50 只全等） |
| 真实链路 | 交易时段手动跑一次全市场，`screen_live_hit` 行数 = 命中数；同日再跑一次行数不变、`last_seen_at` 前移 |
| 门禁 | `pytest -m "not env_data"` 绿；`python scripts/check_docs.py` 0 error 0 warning；迁移 `upgrade head` + `downgrade -1` 可逆 |

### S2 扫描用例 + 事件 + 调度（1.5d）

产物：`live_patterns.py` 注册表 + `ScanLiveScreen` 用例；`market.box_breakout` 进 `catalog.py` 三张映射 + `docs/event-catalog.md` + 前端事件中文名；`EndpointSpec(screen_live)`；`main.py` interval 装配 + `settings`；`SCREEN_LIVE_HIT_RETENTION_DAYS` 清理任务；`docs/glossary.md` 补术语、`docs/collection-schedule.md` 补一行、`docs/changelog.md` 追加。

| 门禁 | 通过标准 |
|---|---|
| 幂等 | 同一天连跑两拍：第二拍 `PublishEvent` 返回 `created=False`，无第二条唤醒 |
| 补发 | 人为让事件发布失败（mock），下一拍对 `event_published_at IS NULL` 补发成功，仍只有一条事实 |
| 订阅 | 新建 agent 订阅 `market.box_breakout` 且 `where {"volume_ratio": {"op":"gte","value":2}}`，命中 1 条、不命中不唤醒 |
| 调度 | 任务页看到 `screen-live` 的 `task_run`；数据源页改间隔 → 下一拍按新间隔（不重启） |
| 时段 | 11:31 / 15:01 / 非交易日：`ran=False`，不打上游（用假时钟单测） |
| 失败 | 全批失败时 `skipped=data_unavailable`，表与事件都无新增 |
| 门禁 | `check_docs.py` 0/0（事件登记双向对齐）；`check_changelog_monotonic` 绿；`pytest` 绿 |

### S3 可见性（1d）

产物：`GET /api/v1/analysis/screen/live` + `docs/api-reference.md`；选股页「今日盘中突破」视图；`docs/pattern-screening.md` 补「盘中 vs 盘后口径」一节；roadmap 记「MCP `screen_live_get`」为缺口。

| 门禁 | 通过标准 |
|---|---|
| 契约 | 参数名/单位/时间与 `docs/standards/api-contract.md` 一致；`as_of` 是上游 `f124` 不是 `now()` |
| 前端 | `npm run build` + typecheck 绿；375px 不破版；空态/加载态有，但不写说明书式文案 |
| 真 UI | 主 checkout venv 铸 JWT 注入 localStorage，盘中截图（命中 ≥1 只） |
| 门禁 | `check_docs.py` 0/0 |

---

## 8. 契约同步清单（每片各自提交内完成）

| 改了什么 | 同步 |
|---|---|
| 新表 `screen_live_hit` | `docs/data-model.md` + 迁移（S1 同 PR） |
| 新事件 `market.box_breakout` | `backend/app/shared/events/domain/catalog.py` 三张映射 + `docs/event-catalog.md` + `frontend/src/lib/event-catalog.ts`（S2 同 PR） |
| 新术语「箱体突破 / 箱体上沿 / 箱体振幅 / 量比」 | `docs/glossary.md`（S2） |
| 新调度拍 | `docs/collection-schedule.md`（S2） |
| 新 REST | `docs/api-reference.md` + `docs/standards/api-contract.md`（S3） |
| 交付记录 | `docs/changelog.md` 顶部追加（S1/S2/S3 各一段） |

---

## 9. 风险与未决

1. **东财批量快照整段断连**：ulist 已实测约 30% 批 `Server disconnected`，S1-fix 改用 clist 分页（2026-12-11）；clist 同样依赖「钉边缘」——生产走 `PinnedNetworkBackend`，裸 DNS / 探针直连会整段失败。页级失败进 `failed_batches`，整批拿不到才抛 `DataUnavailable`，由用例记 gap。
2. **量比在早盘不稳**：09:35 起跑 + 1.5 阈值；S0 记录 09:35/10:00/13:30 三段的命中分布，阈值可能按时段微调（v1 不做分段阈值）。
3. **箱体振幅阈值与真实分布**：0.25 是先验值，S0 用命中样本校准；改阈值不改代码（env）。
4. **事件量与唤醒预算**：同一只票每天只发一次，量级应接近 `market.limit_up`；S2 上线后第一周看 `task_run` 命中数与 agent 唤醒数，超预期就把默认 severity 降至 P2（需 owner 决策，改一行映射）。
5. **ST / 新股 / 北交所**：ST 默认排除，新股因 20 日窗口不足自然排除，北交所在 `ulist` 里同样返回 f2/f5/f6/f10（S0 抽查 920 开头代码确认）。
6. **与 `sector-flow-live` 抢上游**：同相位重叠由令牌桶串行，S2 观测 `failed_batches`；若明显上升，把间隔改 240s 或错开首拍。
7. **`kline_daily` 历史缺行**：昨日及前 19 根是扫描唯一的历史依赖；若上一交易日那根缺失（采集漏跑），`prev_bar_stale` 整拍跳过（不猜）。`kline-daily` 15:10 收盘后采集，次日盘中正常可读。

## 10. 明确不做

- 不做「扫描即下单」、不做买卖建议、不做仓位建议——数字归工具，判断归 agent，执行归风控。
- 不改 `screen_query` / `/analysis/patterns` / `sector-flow-live` / `kline-daily` 的任何口径或调度。
- 不做扫描结果的历史回放重算（表里有的就是当时事实，重算会引入未来函数）。
- 不做分段阈值、不做多形态并行（第二形态来了加 spec，不加分支）。
- 不新增 MCP 工具（v1）：agent 的入口是「被事件唤醒 + `screen_query` 查历史」。
- 不做盘中「自动重扫已命中票的失败重试队列」——每拍天然重扫全市场。
