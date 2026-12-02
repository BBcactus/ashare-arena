---
title: 批量/EOD/日历路径收编清单（P5：137 生产热修对账）
aliases: [marketdata-batch-path-reconcile, P5 收编清单, 137 热修对账, 批量路径收编, 日线混源收编]
status: draft
updated: 2026-12-02
tags: [domain/marketdata, doc/design]
code_anchor: [backend/app/marketdata/infrastructure/container.py, backend/app/marketdata/application/collect_daily_kline.py, backend/app/marketdata/application/sync_runner.py, backend/app/marketdata/domain/source_catalog.py, backend/app/marketdata/application/source_router.py, backend/app/marketdata/infrastructure/tencent.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/system/application/data_freshness.py]
---

# 批量/EOD/日历路径收编清单（P5 调研）

> 输入：137（172.16.84.137）生产在「东财 push2 / push2his / ulist 整族封禁」时做的 4 处热修，
> 以及该 agent 提交的 7 条 develop 建议。本文只做对账与收编计划，**未改代码、未迁移、未部署、未连 137**。
> 对账基线：develop `203f9dd0`（P1–P4b 已合并，路由开关 `SOURCE_ROUTING_MODE` 代码默认 `legacy`）。
> 相关设计：`docs/design/marketdata-multisource-architecture.md`（P1–P3）、
> `docs/design/marketdata-alt-source-feasibility.md`（P4 等价源实测）。

## 0. 结论先行

1. **11 条对账结果：4 条 develop 已覆盖、6 条需适配收编、1 条无等价源无法收编。**
   - 已覆盖：137 热修 4（etl_source 列）、建议 1（etl_source 转正）、建议 5（盘中半截 bar）、建议 7（速率纪律）。
   - 需适配：137 热修 1（指数备源）、热修 2（日历回退链）、热修 3（混源补库）、建议 2（日线回退）、建议 4（批量过源级熔断）、建议 6（freshness 投 wake）。
   - 无法收编：建议 3（个股日线 amount 缺口）——腾讯/新浪个股日线都不给成交额，develop 的口径只能是 `NULL` + gap。
2. **最大的落差不是 adapter 缺失，而是「批量路径没走能力路由」。** `run_sync` 除 `seal` / `index` / `kline` 外，把 pools、lhb、sector-flow、members、margin 等全部直连 `container.eastmoney`（`backend/app/marketdata/application/sync_runner.py:181-186` 及后续调用点）；P4 新增的等价源只有被 `Routed*Port` 选中才生效，批量路径选不到。
3. **日线能力是「有路由、没备源」。** P2 已把 `get_daily_kline` 映射到 `DAILY_KLINE`（`backend/app/marketdata/infrastructure/routed_ports.py`），但目录里只有东财声明 `DAILY_KLINE`，腾讯/新浪都没声明、也没实现 `DailyKlinePort`（区间语义）。所以 `daily_kline_port` 在 routed 模式下仍然只有东财一个候选，和 137 热修前一样。
4. **137 的热修脚本不要原件搬回。** `kline_repair2.py` 里的「新浪个股日线」在 develop 的 `SinaKlineAdapter` 上不存在（只有指数日线，`backend/app/marketdata/infrastructure/sina.py:140-177`）；直接搬会重演 round-1 的「空跑误报 fixed=2773」。应按 `DailyKlinePort` 契约重写，并先补能力声明。
5. **混源写入前必须先修一处 provenance 缺陷。** `CollectDailyKline` 用同一个 `buffer_source` 标记整批 2000 行（`backend/app/marketdata/application/collect_daily_kline.py:313, 317-319`）；一旦逐只切源，缓冲跨源时前面的行会被标成最后一颗票的源。这是建议 2 的前置修复，不是可选项。
6. **不建议为混源另造开关。** `ARENA_KLINE_ALLOW_MIXED` 与 develop 的现有开关语义重叠：混源是否生效应由 `SOURCE_ROUTED_CAPABILITIES` 是否包含 `daily_kline` 决定；provenance 已按行落 `source` 列（P3.1），不需要第二个布尔开关。

## 1. 范围与方法

- 只读：通读 develop 的容器装配、批量编排、日线用例、源目录、路由/健康、熔断/限速、快照/日历、新鲜度守卫；未启动服务、未连数据库、未连生产。
- 137 侧事实以派单背景为准（不拉 137 代码）；本文只把它当作「需求样本」，不当作实现参考。
- 分类口径：
  - **已覆盖**：develop 现网代码已经具备等价行为，收编只需删掉 137 侧补丁或改配置。
  - **需适配收编**：develop 有框架/端口/事件，但批量路径或能力声明没接上，需要一小片实现。
  - **无等价源无法收编**：数据本身在可用源上不存在，只能按 P3 落 gap / `NULL`，不能伪装成 0。

## 2. develop 批量/EOD/日历路径现状

| 数据点 | 批量入口 | 装配 / 端口 | 实际源 | 路由/熔断保护 | 证据 |
|---|---|---|---|---|---|
| 个股日线 `kline_daily` | `CollectDailyKline` | `daily_kline_port`：routed → `RoutedKlinePort`，legacy → `SourceTaggedPort(primary)` | 东财（唯一声明 `DAILY_KLINE`） | 端口在 routed 下存在，但只有 1 个候选；传输层熔断/限速生效 | `container.py:734-742`、`routed_ports.py`、`source_catalog.py:127-129` |
| 指数日线 `index_kline` | `SyncIndexKline` | `container.source_kline_port` | routed → `RoutedKlinePort`（`KLINE_INDEX`） | 走路由；东财/腾讯/新浪均有声明 | `sync_runner.py` index 分支、`container.py:548-559` |
| 三池（涨停/炸板/跌停） | `SyncPools` / `SyncSprintPool` | `run_sync` 直连 `SourceTaggedPort("eastmoney", container.eastmoney)` | 东财 | **不过能力路由**；传输层熔断/限速生效 | `sync_runner.py:181-186`、`sync.py` |
| 涨停原因 | `SyncZtReasons` | `SourceTaggedPort("ths", container.ths)` | 同花顺 | 直连，单源 | `sync_runner.py` reasons 分支 |
| 龙虎榜 | `SyncLhb` | 直连 eastmoney | 东财 | 无等价源（P4 实测） | `sync_runner.py` lhb 分支 |
| 板块日线 | `SyncSectorDaily` | 直连 eastmoney | 东财 | 不过路由 | 同上 |
| 板块资金流历史 | `SyncSectorFlowHistory` | 直连 eastmoney | 东财（`fflow/daykline`） | 不过路由；`SECTOR_FLOW` 有新浪部分等价 | 同上 |
| 板块成分 | `SyncSectorMembers` | 直连 eastmoney | 东财 | 不过路由；`SECTOR_MEMBERS` 有新浪/同花顺部分等价 | 同上 |
| 竞价 | 交互读路径 | `RoutedAuctionPort`（`AUCTION`） | 东财 / 新浪 | 走路由 | `routed_ports.py`、`container.py` |
| 分钟 | `SyncMinuteBars` / 读路径 | 写入用 `self.primary`（`get_minute`），读用 `kline_port` | 东财 | **批量分钟直连 primary** | `container.py:709-730` |
| 两融 | `SyncMarginTrade` | 直连 eastmoney | 东财 | 无等价源 | `sync_daily_tables.py` |
| 外盘 | `SyncOverseas` | 直连 eastmoney | 东财 | `OVERSEAS_KLINE` 有腾讯部分等价，但批量没接 | `sync_runner.py` overseas 分支 |
| 日历 | `DataScheduler._is_trading_day` / `CollectDailyKline._is_trading_day` | `EastmoneyCalendarAdapter(self.primary)` | 东财 | **单源**，不过路由 | `container.py:484`、`eastmoney.py:2104-2152` |
| 指数实时报价 | `GetIndexes` | `IndexQuoteCache(RoutedIndexQuotePort)` | routed → 东财（唯一声明 `INDEX_QUOTE`） | 路由只有 1 个候选；腾讯实现存在但未声明 | `container.py:688-692`、`source_catalog.py:104-108`、`tencent.py:295` |
| 个股实时行情 | 读路径 / 撮合 | `LockedFirstQuote(DbQuoteAdapter, RoutedQuotePort)` | 东财 / 腾讯 | 走路由 | `container.py`、`routed_ports.py` |

批量失败可见性：`run_sync` 结束调用 `_record_gaps`，对每个任务写/清 `market_data_gap`（`sync_runner.py:340-374`）；缺口记录本身不影响采集结果。

## 3. 137 的 4 处热修逐条对账

### H1. 腾讯 `s_` 指数备源（东财优先、缺的腾讯补）

**结论：需适配收编，且要拆成两半，不能整条照搬。**

- develop 已有能力：`TencentAdapter.get_index_quotes(secids)`（`tencent.py:295-338`）实现 6 个指数（上证/深成/创业板/沪深300/科创50/北证50，见 `tencent.py` 的 `INDEX_SYMBOLS`），不支持的 secid 抛 `SourceNotApplicable`（路由会跳过且不记失败），字段缺就 `None`，不填 0。
- 缺的第一步：腾讯的 `SourceSpec` 没声明 `INDEX_QUOTE`（`source_catalog.py:221-275`），所以 `RoutedIndexQuotePort` 的候选只有东财；即使东财挂了也不会切腾讯。`source_router.RouteSelector.order()` 只从 `catalog.source_order(capability)` 取源，代码能力存在但目录没声明就永远选不到。
- 缺的第二步：`INDEX_QUOTE` 是否在 `SOURCE_ROUTED_CAPABILITIES` 里。代码默认只放行 5 条（`backend/app/core/config.py:63-65`），不含 `index_quote`；未放行的能力在 routed 模式下退化为「目录最高优先级单源」，等价于没路由。
- **设计冲突**：137 的做法是「东财结果里缺哪个指数，用腾讯补哪个」，属于跨源逐字段拼装；develop 设计稿明确裁决「一次调用只认一个源，不做跨源逐字段拼装；部分等价只能整次调用降级并写 limitations」（`docs/design/marketdata-multisource-architecture.md:66-67`）。`get_indexes.py` 的读路径也遵守这条：`quotes.get(secid) is None` 时写 `live_missing`，不跨源补（`backend/app/marketdata/application/get_indexes.py`）。
- 收编建议：先声明腾讯 `INDEX_QUOTE`（`equivalence="partial"`，`limitations=("仅 6 个指数",)`），把 `index_quote` 加进路由放行清单，得到「整组切腾讯」；「缺哪个补哪个」若产品坚持要，必须单独决策，落成用例层显式的 merge（例如 `GetIndexes` 内二次取数），不能塞进 `SourceRouter`，否则会破坏单一来源与 provenance。
- 风险：腾讯只覆盖 6 个指数，切过去后其余指数会 `live_missing`，比东财单源更少；需要产品接受「部分可见」而不是「假装都有」。

### H2. 日历改挂回退链（`EastmoneyCalendarAdapter(primary)` → fallback）

**结论：需适配收编，改动很小。**

- 根因在装配：`self.calendar = EastmoneyCalendarAdapter(self.primary, cache=self.cache)`（`container.py:484`）。`EastmoneyCalendarAdapter.refresh()` 只调 `self._kline.get_index_kline("hs300", count=2000)`（`eastmoney.py:2131`），拿到的是东财适配器；东财指数日线被封 → `DataUnavailable` → 日历整链失败。
- 连锁：调度器 `_is_trading_day` 捕获异常后按「是交易日」处理（偏保守）；`CollectDailyKline._is_trading_day` 返回 False 后放弃当日快照，退回逐只取数——两者都不会崩，但会把「日历不可用」放大成「当日快照不可用 + 多个依赖日历的任务退化」。
- 收编方式：把 `container.py:484` 的构造挪到 `source_kline_port` 之后（`container.py:548-559`），注入 `self.source_kline_port`：
  - routed 模式 → `RoutedKlinePort`，`get_index_kline` 走 `KLINE_INDEX`，东财挂了自动切腾讯/新浪；
  - legacy 模式 → `LegacyKlineFailover(eastmoney, tencent, sina)`，与 P1 的行为一致。
- 注意：`EastmoneyCalendarAdapter` 只是历史命名，构造参数是 `KlinePort`，不需要为新类造同义能力；若担心误导，可后续改名 `IndexCalendarAdapter`（不在本片）。
- 验收：断东财（mock 或禁用）后 `calendar.get_calendar()` 仍返回交易日集合；`check_source_catalog` 绿；现有日历单测不回归。

### H3. `kline_repair2.py` 混源补库

**结论：需适配收编，但 develop 目前只能覆盖「腾讯」那一半，不能覆盖 137 的「新浪 4277 行」。**

- 137 round-2 实际落库 5576 行（sina 4277 + tencent 1299）。develop 的 `SinaKlineAdapter` 只有 `get_index_kline` / `get_index_kline_all`（`sina.py:140-177`），**没有个股日线**；137 的新浪个股日线来自他们脚本里另接的端点，develop 没有对应 adapter。腾讯侧有 `get_kline_daily(code, count=120, adjust="qfq")`（`tencent.py:187-201`），可以包成 `DailyKlinePort`。
- round-1 的「空跑误报 fixed=2773」根因也在这里：把 `SinaKlineAdapter` 当成有 `get_daily_kline` 用，实际没有；develop 的 `DailyKlinePort` 契约是 `get_daily_kline(code, beg, end)`（`backend/app/marketdata/domain/ports.py:147-153`），不是腾讯的 `count` 语义。
- 收编方式（依赖 S2，见第 4 节）：
  1. 先修 `buffer_source` 按行标记（见 §0.5）；
  2. 给腾讯加 `get_daily_kline(code, beg, end)`（复用 `_fetch_kline_rows` 向前翻页，`fq=""` 不复权，返回 `DailyBar`，`amount=None`）；
  3. 目录给腾讯声明 `DAILY_KLINE`（partial）；
  4. 补库脚本不再单独存在：用 `CollectDailyKline.execute(beg, end)` + 路由完成，`data_repair` 已复用同一条用例（`backend/app/system/application/data_repair.py:271-274`）。
- 新浪个股日线若要收编：属于 P4 式的「新等价源实测 + 目录声明 + adapter」，必须先做端点实测与口径核对，不能在 P5 里顺手加；否则会违反「复用现有能力声明、不新增同义能力」。在此之前，137 缺的东财日线只能靠腾讯覆盖（约 23% 的量级，12-01 当天 1299/5571）。

### H4. `etl_source` 列（`kline_daily` / `index_kline` ALTER）

**结论：develop 已覆盖（P3.1），只需改列名与迁移方式。**

- develop 迁移 `backend/alembic/versions/20261261_market_data_provenance.py` 已给 17 张表加可空 `source` 列，包含 `kline_daily`、`index_kline`；模型 `backend/app/marketdata/infrastructure/models.py:77`、`:114` 有 `source` 字段。
- 写入已透传：`upsert_kline_daily(..., source=...)`（`sync_repository.py:860+`）和 `upsert_index_kline(..., source=...)`（`sync_repository.py:376-429`）；`CollectDailyKline` 传 `source=buffer_source`（`collect_daily_kline.py:317-319`）。
- 差异：develop 列名是 `source`，137 是 `etl_source`。137 回流时不要执行它自己的幂等 ALTER，改为删列/改名 + 跑 alembic；下游 SQL 按 `source` 读。
- 遗留问题（不是本热修）：`kline_daily` 的 upsert 是 `ON CONFLICT DO NOTHING`，`index_kline` 是 `DO UPDATE`（含 `source`）。两条链路对「后到的更好来源」处理不一致，详见 §7。

## 4. 137 的 7 条建议逐条对账

### S1. `etl_source` 转正（alembic 加列，值域 eastmoney/tencent/sina）

**结论：已覆盖（P3.1）。**

- 列、迁移、写入、gap 记录都在；见 H4 证据。
- 值域不需要 DB enum：`source` 是 `TEXT` 可空，历史行 `NULL` 表示「未记录」，与「东财」区分（设计稿 P3 口径）。137 若建了 `etl_source` 的约束/默认值，回流时删掉，避免与 `NULL` 语义冲突。
- 回填脚本已存在：`backend/scripts/backfill_source_provenance.py`（显式 `--table/--source`、分批），不要用迁移做全表 UPDATE。

### S2. `daily_kline_port` 换 `FallbackDailyKlinePort` + `ARENA_KLINE_ALLOW_MIXED`

**结论：需适配收编；不需要 `FallbackDailyKlinePort` 新类，也不需要 `ARENA_KLINE_ALLOW_MIXED` 新开关。**

- 为什么不需要新类：develop 已有 `RoutedKlinePort.get_daily_kline → DAILY_KLINE`（`routed_ports.py`）；`RouteSelector` 就是 fallback 链，且带健康/优先级/回切滞回。再造一个 `FallbackDailyKlinePort` 会形成第二套选源逻辑，与 P2 冲突。
- 真正缺的三件事：
  1. **备源实现**：腾讯没有 `get_daily_kline(beg, end)`；新浪没有个股日线。腾讯可以加（复用 `_fetch_kline_rows`），新浪不行（端点不在 develop）。
  2. **目录声明**：腾讯没声明 `DAILY_KLINE`（`source_catalog.py:221-275`）。
  3. **路由放行**：`daily_kline` 不在 `source_routed_capabilities`（代码默认 5 条，生产 11 条按背景也未见 `daily_kline`；需在 137 env 上核实）。未放行时 `RouteSelector.order()` 只返回目录最高优先级单源（`source_router.py:99-101`），声明了也不会切换。
- 为什么不需要 `ARENA_KLINE_ALLOW_MIXED`：混源的风险是 provenance 与口径，不是「要不要允许」：
  - provenance 已按行落 `source`（P3.1）；
  - 口径必须统一为**不复权原价**（`DailyKlinePort` docstring，`ports.py:147-149`），腾讯侧必须 `adjust="none"`（现有 `get_kline_daily` 默认 `qfq`，直接用会写坏主列）；
  - `adj_*` / `hfq_*` 派生列保持 `NULL`，由后续统一复权任务生成，不做跨源补算。
  - 是否启用混源 = 是否把 `daily_kline` 加进 `SOURCE_ROUTED_CAPABILITIES`，一个开关足够。
- 前置修复（P0）：`CollectDailyKline` 的 `buffer_source` 是整批一个值（`collect_daily_kline.py:313, 317-319`），混源后会错标。修法二选一：
  - 缓冲按 source 分组，切源时先 flush；
  - 或 `upsert_kline_daily` 改为按 `DailyBar.source` 逐行取值（仓储已能收 `source`，但当前是整批参数）。
  推荐前者：改动局限在用例，仓储契约不变。
- 另一个坑：`kline_daily` 是 `DO NOTHING`。腾讯先写入的 `amount=NULL` 行，后续东财恢复也不会更新（除非 `repair_zero=True`，而它只认「零值」占位，历史回补不走快照）。要么接受这些行永久缺 amount，要么给补库加一条「显式 upgrade」路径（`ON CONFLICT DO UPDATE SET amount=excluded.amount WHERE kline_daily.amount IS NULL`），二者必须选一个，不能默认「以后会补上」。

### S3. `amount` 缺口（腾讯/新浪个股日线都不给成交额）

**结论：无等价源，无法收编；只能接受 `NULL` 或另做派生。**

- 腾讯 `parse_kline_row` 明确 `amount=None  # 腾讯日线不返回成交额：缺数据不当 0`（`tencent.py:269`）；新浪没有个股日线。
- develop 口径不允许把缺失当 0（`backend/CLAUDE.md` §3、设计稿 §0 第 2 条）。写 `NULL` + `market_data_gap` 是正确行为。
- 但有一个**必须适配**的次生问题：`CollectDailyKline._zero_placeholder` 把 `amount is None` 也当作「零值占位」（`collect_daily_kline.py` 快照分支），混源后历史腾讯行不会走快照修复，只有当日快照会反复尝试；如果未来把「amount 为空」纳入补齐判据，会造成每天重试同一批票。建议判据按源区分：东财行才算「应为非空」，腾讯行 `amount=NULL` 是正常状态。
- 「分钟线聚合回推 amount」不是等价替代：分钟成交额与日线官方成交额口径不同（集合竞价、盘后固定价格交易、大宗是否计入），且分钟源（新浪）本身也不保证 amount。若要做，应作为独立的派生指标（例如 `amount_est`）并标注口径，不能写进 `kline_daily.amount`。

### S4. 批量任务过源级熔断（现只护交互路径）

**结论：部分已覆盖、部分需适配；「批量直连白烧 988 次」在 develop 不会原样发生，但「批量不走源级路由」是真的。**

- 已覆盖的部分：熔断和限速都在**传输层**，所有适配器共用一个 `httpx.AsyncClient`（`container.py:431-437`、`transport.build_client`），批量直连也经过 `CircuitBreakerTransport` + `RateLimitTransport`。同一 host 连续失败 3 次冷却 60s（`circuit.py:16-17`），冷却期根本不发请求；限速按 host 8/s、burst 16、排队上限 2s（`ratelimit.py:52-58`）。东财 `_get_json` 遇到 `UpstreamBlocked` 会立即停止重试，不再放大（`eastmoney.py:1655-1667`）。
- 未覆盖的部分：
  1. 批量路径绕过 `SourceRouter`，不会切到腾讯/新浪等备源（`sync_runner.py:181-186` 直接拿 `container.eastmoney`）；
  2. 批量失败不写 `market_source_health`，因为 `SourceTaggedPort` 只记 provenance、不记健康（`provenance.py`）。结果是交互路径的路由器学不到「东财刚被封过」，只能靠探活（60s 一次，critical 能力每 tick）。
- 收编方式：不要给 `run_sync` 加一个全局 `try/except`，而是按能力逐条换端口：
  - 有 ≥2 个目录源的：pools/sprint → `POOL_SNAPSHOT`、sector-flow → `SECTOR_FLOW`、members → `SECTOR_MEMBERS`、minute → `MINUTE`、overseas → `OVERSEAS_KLINE`、sector → `SECTOR_LIST`；
  - 无等价源的：lhb、margin、flows、themes、float-shares、securities 继续直连东财，但用一层「健康记账包装」（`SourceTaggedPort` + `record_success/record_failure`）把失败喂给 `market_source_health`，让交互路径的路由器能提前避让；这层不新增能力类型，只是把已有的 `(source, capability)` 健康写进去。
- 验收：断开东财后跑一轮 `run_sync`，有备源的任务成功且 `source` 列是备源名；无备源的任务写 `market_data_gap`，同时健康表出现对应 `(eastmoney, capability)` 冷却行。

### S5. 盘中半截 bar 不进定格表（仓储层判未收盘跳过）

**结论：已覆盖，但位置在用例层不在仓储层。**

- `CollectDailyKline` 已跳过：`if bar.trade_date == as_of.date() and cn_now.time() < MARKET_CLOSE: skipped += 1; continue`（`collect_daily_kline.py:304-307`）；未来日期的 bar 也跳过。
- 当日快照只在 `end == 今天 and now >= MARKET_CLOSE and 是交易日` 时才走（`collect_daily_kline.py:175-180`），半截快照不会进来。
- 为什么不在仓储层加：`upsert_kline_daily` 也被补库/回填脚本使用，仓储层加「未收盘」判断需要注入时钟与交易日历，会把纯持久化职责变成业务判断，违反 `infrastructure` 只实现 port 的分层。当前全仓没有绕过 `CollectDailyKline` 直接写 `kline_daily` 的脚本（`grep upsert_kline_daily` 只命中用例本身），所以用例层守卫足够。
- 若未来新增直写脚本，必须在脚本内复用 `CollectDailyKline` 或显式传 `as_of`，不得裸调仓储。

### S6. freshness 超阈值投 wake（不只写日志）

**结论：需适配收编；事件中枢和缺口事件已有，缺的是「新鲜度判定 → 发事件 → 定向唤醒」这一段。**

- 现状：`CheckDataFreshness.execute()` 产出 `alerts` 后只 `logger.warning`（`backend/app/system/application/data_freshness.py:137-151`），结果写 `task_run`；16:30 由 `main.py:385-391` 调度，不发布事件、不投 wake。
- 已有的底座：
  - `system.data_gap`：`SqlGapRecorder.record` 在 `attempts==1` 时发事件，`system.source_recovered` 在 resolve 时发（`docs/event-catalog.md:120-123`）；
  - 所有 `system.*` 事件目录口径都是「运营看板；不唤醒 agent」；
  - `PublishEvent` 有通知钩子 + `wake_policy`，事件可定向 owner（`docs/notification.md`）。
- 收编方式（推荐二选一）：
  1. **复用 `system.data_gap`**：给该类型配一条只针对 owner/管理员的 wake 策略，`CheckDataFreshness` 在 `alert_count>0` 且存在 `severity=="fail"` 时发一条汇总事件（`dedupe_key = freshness:{trade_date}`），payload 带 `alert_count/tables/first_alert`。优点：不新增事件类型；缺点：payload 语义从「单缺口」变成「汇总」，需要改 event-catalog 说明。
  2. **新增 `system.data_stale`**：语义更干净（「表/时点超过阈值」≠「某个数据点采集失败」），但要同步 `docs/event-catalog.md`、`check_docs.py` 的事件扫描（代码里必须是字面量 `NewEvent(type="system.data_stale", ...)`）、通知模板、唤醒策略。
  推荐 1 先落地（改动小、可回滚），等告警噪音被验证后再拆类型。
- 关键约束：不能让 `system.*` 唤醒所有 agent。现有目录明确「不唤醒 agent」是刻意的（设计稿 D7：`market.*` 会被 agent 订阅吃掉）。收编时要新建**定向** wake 策略（owner 或管理员角色），而不是把现有策略改成全局。
- 阈值与去重：按「交易日 × 表/数据点」每天最多一条；`severity` 沿用 `fail/warn`；`fail` 才唤醒，`warn` 只进看板。

### S7. 速率纪律（per-host 令牌桶 + 批量 secids 合并 + 退避）

**结论：已覆盖（P3 整改 item 327），只需做一次「新 adapter 不得绕开共享 client」的审计。**

- per-host 令牌桶：`HostRateLimiter` 按 host 分桶，rate=8/s、burst=16、max_wait=2s（`ratelimit.py:52-58`），所有调用方共用；冷却期在限速器外层，不消耗令牌（`ratelimit.py` 模块 docstring、`transport.py:32-66`）。
- 批量合并：东财 `get_quotes` 每批 100 个 secid（`eastmoney.py:533, 577`）；腾讯 `get_depths` 每批 ~50 只（`tencent.py:113-127`）、K 线单页 ~640 根并向前翻页（`tencent.py:203-225`）。
- 退避：东财 `_get_json` 3 次重试，指数退避 0.3/0.6s，遇到 `UpstreamBlocked` 立即放弃（`eastmoney.py:1642-1667`）；腾讯 K 线主机失败自动切备并粘滞 600s（`tencent.py:30-36, 213-232`）。
- 审计结论：marketdata 内没有适配器自建 `httpx.AsyncClient`，唯一入口是 `transport.build_client`（全仓 grep 仅 agent listener / shared llm 自建，与本域无关）。后续新增 adapter 必须走容器注入的 client，这是 code review 检查项，不需要新代码。
- 剩余小缺口：`ProbeSourceHealth` 并发 3（`source_health.py`）没有单独信号量限流，但它跑在共享 client 上，仍受限速/熔断保护；批量调度器的 `asyncio.Semaphore(2)` 限制的是任务数，不是请求数，已足够。

## 5. 收编清单（有序实施计划）

> 顺序按「依赖 → 风险」排；每一片都可独立合并、独立回滚。P5 只做文档，下列切片由后续实现 worker 执行。

| 切片 | 内容 | 依赖 | 主要风险 | 验收 |
|---|---|---|---|---|
| **P5.1 正确性前置** | ① `CollectDailyKline` 缓冲按 source 分组/切源先 flush，修 `buffer_source` 错标（`collect_daily_kline.py:313-319`）；② `_zero_placeholder` 按源区分（腾讯行 `amount=NULL` 不算坏行）；③ 给 `CollectDailyKline` 加单测：同一次回补跨两个源，断言每行 `source` 正确 | 无 | 改动在核心用例；单测需 mock 源与仓储 | 单测覆盖「同批跨源」；现有日线用例不回归 |
| **P5.2 日历回退** | `container.py:484` 挪到 `source_kline_port` 之后，注入 `RoutedKlinePort`（routed）/ `LegacyKlineFailover`（legacy）；补一条「东财挂、日历仍可用」的单测 | P5.1 可并行 | 构造顺序、循环依赖（当前无环） | 断东财 mock 后 `get_calendar()` 正常；`check_source_catalog` 绿 |
| **P5.3 指数备源** | 给腾讯声明 `INDEX_QUOTE`（partial，6 指数）；把 `index_quote` 加进 `SOURCE_ROUTED_CAPABILITIES`；确认 137 env 是否已放行；`get_indexes` 的 `live_missing` 文案补「备源覆盖范围」 | 无（与 P5.2 并行） | 切腾讯后指数覆盖从 N 降到 6，产品是否接受「部分可见」；「缺哪个补哪个」需单独决策 | 关掉东财后 `/indexes` 仍返回 6 个指数且标 `source=tencent`，其余 `live_missing` 不伪造 |
| **P5.4 日线混源** | ① 腾讯加 `get_daily_kline(code, beg, end)`（翻页、`adjust="none"`、`DailyBar`、`amount=None`）；② 目录给腾讯声明 `DAILY_KLINE`（partial，limitations：无成交额/单页 640/不复权）；③ `daily_kline` 加入路由放行清单（先影子观察 24h）；④ 明确 `kline_daily` 的 `DO NOTHING` 升级策略（接受 NULL 或补 `amount IS NULL` 的 DO UPDATE） | P5.1（必须先修 provenance） | 混源口径（复权）、amount 永久 NULL、东财恢复后旧行不升级 | 断开东财后回补一段日期，行数 >0、`source` 正确、`amount IS NULL` 且无 0；东财恢复后不重复写 |
| **P5.5 批量按能力换端口** | `run_sync` 逐条替换：pools/sprint→`source_snapshot_port`（`POOL_SNAPSHOT`）、sector-flow→`SECTOR_FLOW`、members→`SECTOR_MEMBERS`、minute→`MINUTE`、overseas→`OVERSEAS_KLINE`、sector→`SECTOR_LIST`；无等价源的 lhb/margin/flows/themes/float-shares 保留直连但加健康记账包装 | P5.4 的端口装配经验；P2 健康路由已在生产 routed | 部分等价（ths 无 sprint、sina 板块仅行业）会改变表内容；需要逐能力比对行数 | 每个能力有备源时，断东财仍产出；无备源时 `market_data_gap` + 健康表冷却行 |
| **P5.6 freshness 唤醒** | `CheckDataFreshness` 在 `alert_count>0` 且 `severity=="fail"` 时发事件（优先复用 `system.data_gap` 汇总，`dedupe_key=freshness:{trade_date}`）；新增只针对 owner/管理员的 wake 策略；`warn` 只进看板 | 事件中枢/通知已就绪；需确认 owner 解析 | 告警噪音、误唤醒、事件目录漂移 | 单测：有 fail → 发 1 条事件且 dedupe 生效；无 fail → 不发；`check_docs` 绿 |
| **P5.7 137 回流** | 删 `tencent_index_quotes.py`（由 P5.3 覆盖）、删 calendar 热修（由 P5.2 覆盖）、删 `kline_repair2.py`（由 P5.4 覆盖）、`etl_source` → `source` 并跑 alembic、清掉 137 侧手工 ALTER；切 env 后按 §5 验收 | P5.1–P5.6 在 develop 合并并发布 | 137 与 develop 漂移、列名/下游 SQL、环境变量未同步 | 137 上跑一轮完整 EOD，与 develop 对账行数/来源；`etl_source` 不再被任何代码引用 |

依赖图：

```
P5.1 ──> P5.4 ──> P5.5 ──> P5.7
P5.2 ──────────────────────┘
P5.3 ──────────────────────┘
P5.6（独立，可与 P5.4 并行）
```

## 6. 不做 / 无法收编的部分

| 项 | 为什么不做 | 替代 |
|---|---|---|
| 用腾讯/新浪补个股日线 `amount` | 两个源都不返回成交额；分钟聚合口径不等价（竞价/盘后/大宗） | `amount=NULL` + gap；若产品要估值/成交额指标，另建派生指标并标注口径 |
| 新增「新浪个股日线」能力 | develop 的 `SinaKlineAdapter` 只有指数日线；137 的端点未进 P4 实测，直接接会重演 round-1 空跑 | 作为 P4c 候选：先实测端点/口径/限频，再按现有 `DAILY_KLINE` 能力声明，不新增同义能力 |
| 「东财缺哪个指数，腾讯补哪个」 | 违反设计稿「一次调用只认一个源，不跨源逐字段拼装」；会破坏 provenance 与健康语义 | 整组切腾讯（P5.3）；若必须补缺，在 `GetIndexes` 用例层显式 merge 并标 `partial` |
| 给批量任务加全局熔断开关 | 传输层熔断已覆盖所有请求；再加一层会与 `SourceCircuitBreaker` 重复，且无法按能力选备源 | 按能力换 Routed 端口 + 健康记账（P5.5） |
| 在仓储层加「未收盘」判断 | 仓储是纯持久化；加时钟/日历会把业务判断下沉，违反分层 | 用例层守卫已覆盖（S5）；直写脚本必须复用用例 |
| 把 137 的 `kline_repair2.py` 原样搬回 | 依赖 develop 不存在的源能力；硬编码日期/代码；无 provenance | 用 `CollectDailyKline` + 路由 + `data_repair` 统一入口（H3） |

## 7. 剩余风险

1. **混源 provenance 错标（P0）**：`buffer_source` 整批一个值。P5.1 修完前不要打开 `daily_kline` 路由。
2. **`kline_daily` 的 `DO NOTHING` 会把「先到的差源」永久锁定**：腾讯先写、东财后到不会更新，`amount` 永久 NULL；`index_kline` 却是 `DO UPDATE`。两条链路策略不一致，需要在 P5.4 明确选择「接受」或「有条件的 upgrade」，并写进 `docs/data-model.md` 的字段说明。**P5.4 已决**：选择「有条件的 upgrade」——`DO UPDATE SET amount=excluded.amount WHERE kline_daily.amount IS NULL AND excluded.amount IS NOT NULL`，只补成交额、不碰其它列；口径见 `docs/data-model.md` 的 `kline_daily.amount`。
3. **复权口径**：腾讯 `get_kline_daily` 默认 `adjust="qfq"`；混源必须显式 `none`，否则主列（不复权原价）被污染，后续 `adj_*`/`hfq_*` 派生全部错。建议在 adapter 方法与单测里把「DailyKlinePort 必须不复权」写成断言。
4. **部分等价的 visible 降级**：切到腾讯指数报价后只有 6 个指数；ths 三池无 sprint；sina 板块成分只有行业。产品需要接受「少而真」而不是「多而假」；否则会退化成 137 那种跨源拼装。
5. **批量健康记账的写放大**：如果每个批量请求都写健康表，会把 3 秒轮询放大成写热点。必须复用 `InMemorySourceHealthStore` + 15s flush（`source_health_flush_seconds`），不要在 adapter 里逐请求落库。
6. **事件/通知契约**：S6 若新增事件类型，必须同步 `docs/event-catalog.md` 与 `check_docs.py`；否则文档门禁红。若复用 `system.data_gap`，要改 payload 说明与通知模板，避免「单缺口」和「汇总」两种语义混在一张表里。
7. **137 回流顺序**：先合并 develop 的 P5.1–P5.6，再切 137；不要在生产上边跑边改脚本。`etl_source` 改名涉及下游 SQL/看板，需先 grep 全仓与 137 的 cron/视图。

## 8. 决策记录

- **D1（沿用 P2）**：一次调用只认一个源，不做跨源逐字段拼装；部分等价只整次降级并写 limitations（`marketdata-multisource-architecture.md:66-67`）。
- **D2（本片）**：批量同步必须走 `container.source_*`，不得为了「快」直接拿 `container.eastmoney`；无等价源的数据点保留直连，但必须记健康/缺口（`sync_runner.py:1-12` 的既有铁律，本片把它扩展到失败可见性）。
- **D3（本片）**：不为混源新增能力类型或布尔开关。能力仍是 `DAILY_KLINE`/`INDEX_QUOTE`/`KLINE_INDEX`；开关仍是 `SOURCE_ROUTING_MODE` + `SOURCE_ROUTED_CAPABILITIES`。
- **D4（本片）**：provenance 以行为单位，不以批为单位。修 `buffer_source` 是混源的前置条件。
- **D5（本片）**：缺失额度不派生。`amount` 缺失就 `NULL`；任何回推都必须是独立指标（`*_est`）并标口径。

## 9. 与 137 的差异清单（回流时逐项核对）

| 137 现状 | develop 对应 | 动作 |
|---|---|---|
| `etl_source` 列（手工 ALTER，幂等） | `source` 列（迁移 `20261261`） | 删手工列/改名，跑 `alembic upgrade head`；下游改读 `source` |
| `tencent_index_quotes.py` 合并东财+腾讯 | `TencentAdapter.get_index_quotes` + 目录声明（P5.3） | 删脚本；切 `index_quote` 路由；补缺语义单独决策 |
| calendar 挂 `FallbackKlinePort` | `EastmoneyCalendarAdapter(source_kline_port)`（P5.2） | 删热修；容器注入 |
| `kline_repair2.py` 混源补库 | `CollectDailyKline` + `DAILY_KLINE` 路由（P5.4） | 删脚本；用 `data_repair` / `sync_marketdata --what kline` |
| 批量直连 `self.primary` | `run_sync` 按能力换端口（P5.5） | 逐能力替换；无等价源加健康记账 |
| freshness 只写日志 | `CheckDataFreshness` + 事件/唤醒（P5.6） | 加事件与定向策略 |
| 速率纪律靠脚本内 sleep | 传输层令牌桶 + 熔断（已覆盖） | 删脚本内自造限速；确认走共享 client |

## 附：术语

- **批量路径**：由 `system` 调度器 / `sync_marketdata` / `data_repair` 触发的 EOD 采集，区别于 agent 的交互式读。
- **EOD**：收盘后（15:00 之后）的定格数据采集。
- **能力（capability）**：`DataCapability` 枚举，路由与健康的最小单位；不是端点、不是源。
- **等价源**：在某个能力上能返回同口径数据的另一个源；部分等价必须在目录里写 `equivalence="partial"` + `limitations`。
- **provenance**：每行数据的来源标记，落 `source` 列；批量跨源时以行为单位，不以批为单位。
- **定格表**：收盘后写入、当日不再变化的表（`kline_daily`、`index_kline`、三池等）；盘中半截 bar 不属于定格数据。
