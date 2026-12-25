---
title: 行情多源架构改造方案（P1 注册表 / P2 健康路由 / P3 失败可见性）
aliases: [marketdata-multisource-architecture, 行情多源架构, 源注册表, 能力级路由, 源健康, 自动漂移]
status: draft
updated: 2026-12-26
tags: [domain/marketdata, doc/design]
code_anchor: [backend/app/marketdata/infrastructure/registry.py, backend/app/marketdata/infrastructure/container.py, backend/app/marketdata/infrastructure/legacy_failover.py, backend/app/marketdata/application/sync_runner.py, backend/app/system/domain/datasource.py, backend/app/system/infrastructure/datasource_probe.py]
---

# 行情多源架构改造方案（设计稿，2026-12-02）

> 输入：`docs/design/marketdata-source-topology-survey.md`（已合 develop 的只读调研）。
> 本文只做设计，**未改任何 `.py`、未跑迁移、未动库、未重启后端**。落地由后续实现 worker 按第 8 节切片执行。
> 范围：P1 合一源注册表、P2 源级健康持久化 + 能力级路由、P3 失败可见性。P4（等价源扩充）不在本文，但第 7 节给出接口契约。

## 0. 结论先行

1. **路由的键必须是「能力」（capability），不是「端点」也不是「源」**。28 个采集端点里 22 个是东财单源，但读路径真正需要容灾的只有 4 条链路；按能力路由才能既覆盖这 4 条，又不把「东财没有等价源」的 9 个数据点伪装成可漂移。
2. **代码是「有哪些源、每个源能做什么」的事实来源；数据库只存运行期可调项（启用、优先级）和健康快照**。启动时把代码目录（catalog）物化到 `market_source` / `market_source_capability`，不再让 Alembic 迁移导入 `app` 代码，也不允许出现「DB 里有、代码里没有」的源。理由见 §4.1 决策 D1。
3. **P2 的路由器接在 Port 层，不改用例层**。`sync_runner.py` 的铁律「同步只用 `container.source_*`」保持不变；`Routed*Port` 替换的是 `container.py` 里 `source_quote_port` / `source_kline_port` / `source_snapshot_port` 的构造，读路径的 `LockedFirst*` 包装原样不动。
4. **健康状态内存权威、DB 持久化快照**。每次行情请求写库会把 3 秒轮询放大成写热点；只有状态迁移（ok→cooling、cooling→ok）立即落库，其余按周期 flush。
5. **P3 的 `source` 列只加不猜**。迁移只加可空列，历史行一律 `NULL`（含义：2026-12 之前未记录 provenance），需要回填的表用独立脚本、显式 `--table/--source`、分批执行，不在迁移里做全表 UPDATE。
6. **gap 表只记「调度数据点的全源失败」，不记每一次实时请求失败**。实时失败用 `market_source_health` + 事件表达；否则 3 秒轮询会把 `market_data_gap` 写成流水账。
7. **告警事件放 `system.*` 域，不放 `market.*`**。`market.*` 会被 agent 的 `market.*` 订阅吃掉并触发唤醒；源健康是平台/管理员视角，不应吵醒所有 agent。

## 1. 现状约束（来自调研，实施时不要重新假设）

| 事实 | 位置 | 对设计的影响 |
|---|---|---|
| 28 个端点、22 个 source=eastmoney | `backend/app/system/domain/datasource.py:216` 起 | 端点清单继续留在 system 域，只补 `capability` 字段 |
| 真正有备源的 4 条链路：实时行情、个股日线、指数日线、行业板块 | 调研 §0.3 | P3 只接这 4 条；其余能力只做健康可见性 |
| `PRIMARY_METHODS` 16 个方法只有东财全实现 | `backend/app/marketdata/infrastructure/registry.py:67-83` | P1 保留启动校验，P2 改为「按能力校验」，删掉「主源必须全会」 |
| `degradation` / `max_retries` / `timeout_ms` 未接采集链路 | 调研 §0.6 | P1 把 `degradation_options` 改为从 catalog 派生；P2 才让路由真正读它 |
| 大多数业务表无 `source` 列 | 调研 §0.6 / §6 | P3 列清单见 §6.1 |
| 失败语义统一为 `DataUnavailable` → 上层 gap | `backend/CLAUDE.md` §5 | 路由器只对 `DataUnavailable` 换源；参数错误不甩锅给源 |
| 同步必须用 `container.source_*`，不能用 `LockedFirst*` | `backend/app/marketdata/application/sync_runner.py:1-12` | 路由只替换 `source_*` 的实现，不碰读优先包装 |
| 熔断按 host、60s 冷却、阈值 3 | `backend/app/marketdata/infrastructure/circuit.py:16-17` | 与源健康是两层：熔断保护 host，健康决定选路 |
| 探活已存在但只返回、不落库 | `backend/app/system/infrastructure/datasource_probe.py:50-77` | P2 复用探活方法体，补落库与调度 |

## 2. 目标结构

```
调用方（sync_runner / 读用例 / market_feed）
        │
        ▼
  Routed*Port（按方法 → capability）
        │  RouteSelector（catalog + health + 熔断状态）
        ▼
  ┌───────────────┬───────────────┬───────────────┐
  │ eastmoney     │ tencent       │ sina / ths / cls / wscn │
  └───────────────┴───────────────┴───────────────┘
        │ 每次成功/失败
        ▼
  SourceHealthStore（内存权威）
        │ 状态迁移立即写 / 周期 flush
        ▼
  market_source_health ── ProbeSourceHealth（复用探活）── scheduler 周期任务
        │
        ▼
  market_data_gap（调度数据点全源失败）+ system.* 事件 + 管理后台
```

三条不变量：

1. **adapter 负责口径**：单位换算、`ratio`/百分数、字段缺失、代码格式全部留在 adapter（`docs/data-source-port.md`）。路由器不做任何字段合并或归一化。
2. **不把缺失当 0**：全源失败必须抛 `AllSourcesUnavailable(DataUnavailable)`，由用例转 `gap`；不允许返回 `[]` 或 `0` 冒充成功。
3. **一次调用只认一个源**：不做跨源逐字段拼装。P4 的「部分等价」只能整次调用降级，并在 `gap`/`evidence` 里声明限制。

## 3. 能力模型（P1 的第一块积木）

### 3.1 能力枚举放 shared kernel

新增 `backend/app/shared/kernel/data_capability.py`：

```python
class DataCapability(StrEnum):
    QUOTE = "quote"                      # get_quote / get_quotes
    INDEX_QUOTE = "index_quote"          # get_index_quotes（顶栏/行情页指数快照）
    DEPTH = "depth"                      # get_depth / get_depths
    KLINE_STOCK = "kline_stock"          # 个股日线
    KLINE_INDEX = "kline_index"          # 指数日线（有限根数）
    KLINE_INDEX_ALL = "kline_index_all"  # 指数全量日线（回补）
    DAILY_KLINE = "daily_kline"          # 个股区间日线（不复权原价）
    DAILY_SNAPSHOT = "daily_snapshot"    # 全市场收盘快照
    MINUTE = "minute"                    # 个股分钟线
    INDEX_MINUTE = "index_minute"        # 指数分钟线
    AUCTION = "auction"                  # 集合竞价快照
    POOL_SNAPSHOT = "pool_snapshot"      # 涨停/炸板/跌停/强势股池
    ZT_REASON = "zt_reason"              # 涨停原因
    LHB = "lhb"                          # 龙虎榜明细
    SECTOR_LIST = "sector_list"          # 板块列表/涨跌
    SECTOR_FLOW = "sector_flow"          # 板块资金流（历史/实时）
    SECTOR_MEMBERS = "sector_members"    # 板块成分
    STOCK_FLOW = "stock_flow"            # 个股资金流
    RANKING = "ranking"                  # 全市场排行
    SECURITY_MASTER = "security_master"  # 证券主数据 + 流通股本
    STOCK_EXTRAS = "stock_extras"        # 个股详情附加字段
    NEWS = "news"                        # 资讯（fan-out）
    OVERSEAS_KLINE = "overseas_kline"    # 外盘日线
    MARGIN = "margin"                    # 两融
    CALENDAR = "calendar"                # 交易日历
```

放 `shared/kernel` 而不是 `marketdata/domain`：`system` 域的端点配置也要引用同一套能力名，而 `system → marketdata` 的 domain import 会形成跨域硬依赖；能力名是两侧共享的契约，放共享内核符合 `docs/architecture.md` 的定位。

### 3.2 端点 → 能力映射（28 个端点全量）

| 端点 id | 主能力 | 额外能力 | 说明 |
|---|---|---|---|
| `auction` | `AUCTION` | — | 09:25–09:31 |
| `seal` | `QUOTE` | — | 池子并集的封单额来自批量行情 |
| `pools` | `POOL_SNAPSHOT` | — | zt/zb/dt 三池 |
| `sprint-pool` | `POOL_SNAPSHOT` | — | 强势股池 |
| `reasons` | `ZT_REASON` | — | 同花顺 |
| `emotion` | `POOL_SNAPSHOT` | `QUOTE` | 派生：池子 + 行情 |
| `minute` | `MINUTE` | — | 5 分钟线 |
| `float_shares` | `SECURITY_MASTER` | — | clist f26/f21 |
| `flows` | `STOCK_FLOW` | — | 个股资金流 |
| `themes` | `SECTOR_MEMBERS` | `STOCK_FLOW` | 主题由成分 + 资金流派生 |
| `sector` | `SECTOR_LIST` | — | 行业板块 |
| `index` | `KLINE_INDEX_ALL` | `KLINE_INDEX` | 指数日线回补 |
| `sector_flow` | `SECTOR_FLOW` | — | 有新浪兜底 |
| `members` | `SECTOR_MEMBERS` | — | 板块成分 |
| `pool_flow` | —（本地派生） | — | 不连上游；provenance 记 `derived` |
| `overseas` | `OVERSEAS_KLINE` | — | 外盘 |
| `margin` | `MARGIN` | — | 两融 |
| `lhb` | `LHB` | — | 龙虎榜 |
| `seat-stats` | —（本地派生） | — | 由 `lhb_seat` 聚合 |
| `quote_snapshot` | `QUOTE` | `DEPTH` | 复合端点：tick 与五档各自路由 |
| `news` | `NEWS` | — | fan-out，不选单一源 |
| `market_intraday` | `POOL_SNAPSHOT` | — | 三池家数 |
| `quote` | `QUOTE` | — | 读路径 |
| `depth` | `DEPTH` | — | 读路径，东财明确不支持 |
| `kline` | `KLINE_STOCK` | `KLINE_INDEX`, `KLINE_INDEX_ALL` | 读路径按方法分能力 |
| `sina_kline` | `KLINE_INDEX` | `KLINE_INDEX_ALL` | 仅 6 个指数 |
| `sina_sector` | `SECTOR_LIST` | `SECTOR_FLOW` | 无主力净流入 |
| `wscn_news` | `NEWS` | — | fan-out 成员 |

> `EndpointSpec` 新增两个字段：`capability: DataCapability`、`extra_capabilities: tuple[DataCapability, ...] = ()`。原来的 `degradation` / `degradation_options` 不再手写，改为由能力反查（见 §4.3）。

### 3.3 路由模式

`SourceCapabilitySpec.mode` 三选一，避免用一套「故障转移」硬套所有能力：

| mode | 语义 | 现有能力 |
|---|---|---|
| `failover` | 按顺序试，首个成功即返回（默认） | quote、kline_*、sector_flow |
| `fanout` | 并发拉所有健康源，按源合并；单源失败不影响其它源 | news |
| `composite` | 一个端点拆成多个能力，各自独立路由 | quote_snapshot（QUOTE + DEPTH） |

## 4. P1：合一源注册表

### 4.1 数据模型：代码目录 + DB 物化

**决策 D1：代码目录是事实来源，DB 是可编辑的运行期投影。**
- 理由一：adapter 类只能存在于代码；把 `adapter_ref` 放 DB 会让「代码里有类、DB 里没有行」变成静默缺源。
- 理由二：Alembic 迁移不应 import `app.*`（历史迁移要能在任意版本重放），seed 若写在迁移里就得复制一份源清单，必然漂移。
- 理由三：仓库已有「启动 seed」范式（`backend/app/marketdata/infrastructure/lhb_seed.py`），可幂等重跑。

新增 `backend/app/marketdata/domain/source_catalog.py`（纯 domain，零框架）：

```python
@dataclass(frozen=True, slots=True)
class SourceCapabilitySpec:
    capability: DataCapability
    methods: tuple[str, ...]                  # adapter 必须实现的方法
    mode: Literal["failover", "fanout", "composite"] = "failover"
    equivalence: Literal["exact", "partial", "derived"] = "exact"
    limitations: tuple[str, ...] = ()         # 写进 evidence/gap 的人话
    min_rows: int | None = None               # 结果行数下限（仅防截断）
    allow_empty: bool = False                 # 池子/新闻类可为空
    probe_tier: Literal["critical", "standard", "slow"] = "standard"
    probe_method: str | None = None           # 复用探活方法名，None = 取 methods[0]

@dataclass(frozen=True, slots=True)
class SourceSpec:
    name: str
    label: str
    adapter: str                              # "app.marketdata.infrastructure.tencent:TencentAdapter"
    capabilities: tuple[SourceCapabilitySpec, ...]
```

`backend/app/marketdata/domain/source_catalog.py` 同时放内置目录 `BUILTIN_SOURCES`（6 个源）。端口插件（`MARKETDATA_SOURCE_PLUGINS`）仍按 `name=module:Class` 覆盖内置 adapter；插件必须自己声明能力，未声明即不参与路由。

**DB 表（P1 迁移创建，启动 seed 物化）**：

```sql
CREATE TABLE market_source (
    name        TEXT PRIMARY KEY,
    label       TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    priority    SMALLINT NOT NULL DEFAULT 100,   -- 源级兜底顺序
    notes       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE market_source_capability (
    source       TEXT NOT NULL REFERENCES market_source(name) ON DELETE CASCADE,
    capability   TEXT NOT NULL,
    enabled      BOOLEAN NOT NULL DEFAULT TRUE,
    priority     SMALLINT NOT NULL DEFAULT 100,  -- 数值小者优先
    equivalence  TEXT NOT NULL DEFAULT 'exact'
                 CHECK (equivalence IN ('exact', 'partial', 'derived')),
    limitations  TEXT[] NOT NULL DEFAULT '{}',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, capability)
);
CREATE INDEX ix_msc_cap_priority
    ON market_source_capability (capability, priority)
    WHERE enabled;
```

`market_source_capability` **不存** `methods` / `min_rows` / `mode`：这些由代码目录决定，DB 改了也不会生效，避免第二事实源。

**启动 seed**：新增 `backend/app/marketdata/infrastructure/source_catalog_seed.py`：

```python
async def seed_source_catalog(session) -> dict[str, int]:
    # 1) 代码目录有、DB 没有 → INSERT（priority 取目录默认）
    # 2) DB 有、代码目录没有 → enabled=false + notes 追加 "catalog 已移除"，不删（保留健康历史）
    # 3) 两边都有 → 只刷新 label；enabled/priority/limitations 保留管理员改过的值
```

在 `backend/app/main.py` 的 lifespan 中，与 `seed_lhb_reference` 同位置调用；表不存在/库未启动只记日志，不拖垮启动。

**一致性门禁**：新增 `backend/scripts/check_source_catalog.py`，CI 与本地都可跑：
- 每个 `EndpointSpec.source` 必须存在于 `BUILTIN_SOURCES`；
- 每个端点的 `capability`/`extra_capabilities` 必须在该源声明的能力里；
- 每个 `SourceCapabilitySpec.methods` 必须能被对应 adapter `hasattr`；
- 每个能力至少有一个源可选。
`check_docs.py` 之外单独跑，因为它需要 import 应用代码；建议挂进 `backend/scripts/check_*` 现有 CI 步骤。

### 4.2 接口

**domain 端口**（`backend/app/marketdata/domain/ports.py` 追加）：

```python
class SourceCatalogPort(Protocol):
    def sources(self) -> list[SourceView]: ...
    def capabilities_of(self, source: str) -> list[CapabilityView]: ...
    def source_order(self, capability: DataCapability) -> list[str]: ...
    def endpoint_options(self, capability: DataCapability) -> list[str]: ...
```

`SourceView` / `CapabilityView` 是只读 DTO（name/label/enabled/priority/equivalence/limitations/health），不暴露 ORM。

**registry 接口变化**（`backend/app/marketdata/infrastructure/registry.py`）：

| 现状 | 目标 |
|---|---|
| `SOURCE_FACTORIES` 字典 | 删除；由 `BUILTIN_SOURCES` + 插件覆盖生成 |
| `CAPABILITY_FACTORIES` 字典 | 删除；同一源的「不同用途换类」写成两条 `SourceSpec`（`ths`+`news`、`sina`+`kline`、`tencent`+`depth` 按现有语义拆），`adapter_spec(name, capability)` 负责选类 |
| `PRIMARY_METHODS` / `QUOTE_METHODS` / `KLINE_METHODS` / `NEWS_METHODS` / `DEPTH_METHODS` | 删除；`methods` 从能力声明读取。`require_methods` 保留为校验工具 |
| `supports(obj, method)` | 保留（运行时校验），但不再作为「源是否支持能力」的事实来源 |
| `build(name, ctx, capability, plugins)` | 保留签名；能力未知时列出可用能力 |

新增：

```python
def validate_adapter(source: str, adapter: object) -> None:
    """启动时逐能力校验 methods 是否存在；缺方法直接 ValueError，带源名与能力名。"""

def sources_for(capability: DataCapability) -> list[str]:
    """代码目录内声明了该能力的源，按目录 priority 排序。"""
```

**管理后台 API**（`backend/app/system/api/admin_datasource_routes.py`）：
- `GET /api/v1/admin/datasources/sources`：源 × 能力矩阵 + 物化优先级 + 健康摘要（P2 起有值）。
- `PATCH /api/v1/admin/datasources/sources/{source}`：`{enabled, notes}`。
- `PATCH /api/v1/admin/datasources/sources/{source}/capabilities/{capability}`：`{enabled, priority}`。
- `GET /api/v1/admin/datasources` 的每一项增加 `capability`、`routing`（该能力下的有序源列表），`source` 字段保留（前端兼容）。
- **路由顺序约定**：静态路径必须声明在 `PUT /{endpoint_id}` 之前；虽然当前没有 `GET /{endpoint_id}`，后续新增动态 GET 时不要再把 `/sources` 放到后面。

写操作沿用 `require_admin(WRITE_PERMISSION)` + `X-Admin-Request` + `audit_log`；修改优先级/启用写审计，action 命名 `datasource.source_update` / `datasource.route_update`。

### 4.3 从现有三处收敛的迁移步骤

1. **代码目录落地**（新增 `shared/kernel/data_capability.py`、`marketdata/domain/source_catalog.py`）。
   6 个源的能力声明按 §3.2 逐条写；以下是易错点：
   - `eastmoney` 有 `get_depth` 方法但**明确抛 `DataUnavailable`**（`eastmoney.py:960-964`），目录里**不得**声明 `DEPTH`；
   - `tencent` 的 `get_index_kline_all` 对北证 50 只回 1 根，必须声明 `min_rows=100`；
   - `sina` 只覆盖 `sh/sz/cyb/kc50/bj50/hs300` 六个指数，`limitations=("仅 6 个指数", "无成交额")`；
   - `sina` 板块 `limitations=("无主力净流入", "无涨停家数", "无概念板块")`；
   - `ths` 资讯与涨停原因是两个适配器（`news_source.py:ThsNewsAdapter` / `ths.py:ThsZtReasonAdapter`），目录里按能力分别指向；
   - `cls`/`wscn` 只声明 `NEWS`，`mode="fanout"`；
   - `tencent` 无 `get_index_quotes`（现有 `index_quotes()` 返回形状不同），P3 补一个 `get_index_quotes(secids) -> dict[str, IndexQuote]` 并声明 `INDEX_QUOTE`。
2. **registry 改读目录**：`adapter_spec` 按 `(name, capability)` 解析；插件覆盖逻辑保持「同名源插件优先」。此时容器行为不变，仍是 `marketdata_source` 单主源；`require_methods(PRIMARY_METHODS)` 暂时保留（P2 删除）。
3. **端点表改引用能力**：`backend/app/system/domain/datasource.py`
   - `EndpointSpec` 加 `capability` / `extra_capabilities`；
   - 28 个 `_daily`/`EndpointSpec` 调用逐条填能力（表见 §3.2）；
   - `degradation` / `degradation_options` 从 dataclass 删除；`validate_degradation` 移到 application 层，允许集合来自 `SourceCatalogPort.endpoint_options(capability)`；
   - `SOURCE_LABELS` 保留（展示用），权威 label 以 catalog 为准。
4. **application 层组装**：`backend/app/system/application/datasources.py` 的 `build_item` 增加 `capability` / `routing`；`UpdateDatasource` 校验 degradation 时改用注入的 `SourceCatalogPort`，不再读静态元组。
5. **测试更新**：`backend/tests/test_datasource_registry.py` 改为断言目录一致性；新增 `backend/tests/marketdata/test_source_catalog.py`（见 §4.5）。

### 4.4 P1 迁移与回滚

| 项 | 内容 |
|---|---|
| 迁移 | `alembic revision -m "market_source_catalog"`（revision id 由生成器决定，晚于 `20261258`），只 `create_table` × 2，不写数据 |
| 数据 | 启动 seed 物化；首次部署时 6 源全部 `enabled=true`，优先级取目录默认（eastmoney=10、tencent=20、sina=30、ths=40、cls=10、wscn=20，按能力各自生效） |
| 回滚（代码） | revert 本切片；容器回到 `SOURCE_FACTORIES` 旧实现 |
| 回滚（DB） | `downgrade` 只 drop 两张新表；不涉及业务数据 |
| 风险点 | 若 seed 在迁移前启动，表不存在 → lifespan 吞异常并告警；管理页 `GET /sources` 返回 503 而不是空列表 |

### 4.5 P1 验收标准

- [ ] `python -m scripts.check_source_catalog` 0 error；`python scripts/check_docs.py` 0 error 0 warning。
- [ ] 全仓 grep 不再有 `SOURCE_FACTORIES` / `CAPABILITY_FACTORIES` / `PRIMARY_METHODS` 引用。
- [ ] `GET /api/v1/admin/datasources` 的 28 项都带 `capability` 与 `routing`；`degradation` 选项与 catalog 一致。
- [ ] 启动时故意把 `tencent` 的 `get_kline_daily` 改名 → 启动失败且错误信息包含 `tencent` / `KLINE_STOCK` / 缺失方法名。
- [ ] `seed_source_catalog` 连跑两次，第二次 0 行插入；管理员把某能力 `priority` 改后再跑 seed，值不被覆盖。
- [ ] 现有采集/读路径测试全绿（本阶段行为不变）。

## 5. P2：源级健康持久化 + 能力级路由

### 5.1 健康表

```sql
CREATE TABLE market_source_health (
    source                 TEXT NOT NULL,
    capability             TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'unknown'
                           CHECK (status IN ('ok', 'degraded', 'cooling', 'unknown', 'disabled')),
    consecutive_failures   INTEGER NOT NULL DEFAULT 0,
    consecutive_successes  INTEGER NOT NULL DEFAULT 0,
    latency_ms_ewma        INTEGER,
    last_ok_at             TIMESTAMPTZ,
    last_error_at          TIMESTAMPTZ,
    last_error_kind        TEXT,
    cooldown_until         TIMESTAMPTZ,
    last_probe_at          TIMESTAMPTZ,
    last_switch_at         TIMESTAMPTZ,
    switches_24h           INTEGER NOT NULL DEFAULT 0,
    detail                 JSONB,
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source, capability),
    FOREIGN KEY (source, capability)
        REFERENCES market_source_capability (source, capability) ON DELETE CASCADE
);
CREATE INDEX ix_msh_status ON market_source_health (status, cooldown_until);
```

状态语义：

| status | 含义 | 路由行为 |
|---|---|---|
| `ok` | 最近探活/调用成功，连续成功 ≥ 1 | 候选，按 priority |
| `degraded` | 失败计数 1–2，未到冷却阈值 | 候选但排在 `ok` 之后 |
| `cooling` | 连续失败 ≥ 阈值，`cooldown_until` 未到 | **排除**；到期后由探活转 half-open |
| `unknown` | 进程刚启动 / 健康行过期（`updated_at` 早于 TTL） | 候选，排在 `ok` 后 |
| `disabled` | DB 里该源或该能力被禁用 | 排除 |

`status` 的写入口只有两处：`SourceHealthStore`（内存）与 `SqlSourceHealthRepository.flush()`；探活和路由都调用同一个 store，禁止绕过。

### 5.2 探活循环（复用 `MarketDatasourceProber`）

新增 `backend/app/marketdata/application/source_health.py`：

```python
class ProbeSourceHealth:
    def __init__(self, catalog: SourceCatalogPort, prober: SourceProbePort,
                 health: SourceHealthStorePort, clock=now_utc): ...

    async def execute(self) -> dict:
        # 1) 只探「DB 启用 且 代码目录声明」的 (source, capability)
        # 2) 按 probe_tier 分频：critical 每 tick；standard 每 5 tick 轮一轮；
        #    slow 每 15 tick 轮一轮（tick = SOURCE_PROBE_INTERVAL_SECONDS）
        # 3) 并发上限 SOURCE_PROBE_CONCURRENCY，单次超时 SOURCE_PROBE_TIMEOUT_MS
        # 4) ok → record_success；失败 → record_failure(kind)
        # 5) flush 健康快照；返回 {probed, ok, failed, skipped, as_of}
```

- `SourceProbePort` 定义在 `backend/app/marketdata/domain/ports.py`，签名 `probe(source, capability, timeout_ms) -> ProbeOutcome`。
- 实现放 `backend/app/marketdata/infrastructure/probe.py`：把 `backend/app/system/infrastructure/datasource_probe.py` 的 `_probe_*` 方法体迁过来，按**能力**命名（`_probe_quote` / `_probe_kline_stock` / `_probe_kline_index_all` …），复用 `PROBE_CODES`。
- 旧 `MarketDatasourceProber` 保留一个薄的兼容包装（按 `EndpointSpec.probe` 映射到能力），管理后台单端点探活继续可用；P2 后半段把 `ProbeDatasource.execute` 改为直接调新 prober，并**落健康行**（现在 `persisted: false`，改造后 `persisted: true`）。
- 探活不得写业务表、不得推进任何游标（沿用现状）。
- 调度注册（`backend/app/main.py`，与 `data-freshness` 同一区域）：

```python
scheduler.add_interval_job(
    "source-health", settings.source_probe_interval_seconds, _probe_source_health
)
```

- 探活本身不逐源写 `task_run`；整个 tick 的结果由调度器的任务历史记一行，`detail` 里带失败的 `source/capability` 列表，避免一天几百行。
- 冷却期内的源仍要探活（探活是 half-open 探针），成功一次记为 `consecutive_successes=1`，达到 `SOURCE_RECOVER_SUCCESSES` 才转 `ok`。

### 5.3 路由器

新增 `backend/app/marketdata/application/source_router.py`（纯用例，不知道 httpx）：

```python
class RouteSelector:
    def order(self, capability: DataCapability) -> list[SourceHandle]:
        # 过滤：catalog 有该能力、DB enabled、health != cooling/disabled、
        #       且 adapter 声明了本次方法（按能力声明）
        # 排序：(status_rank, priority, latency_ms_ewma, -last_ok_at)
        # status_rank: ok=0, unknown=1, degraded=2

class SourceRouter:
    async def call(self, capability, method, *args, **kwargs):
        handles = self._selector.order(capability)
        if not handles:
            raise AllSourcesUnavailable(capability, attempts=[])
        errors = []
        for h in handles:
            if not self._selector.sticky_ok(h):   # 最小驻留/回切判定
                continue
            started = self._clock()
            try:
                with source_scope(h.name):
                    result = await getattr(h.port, method)(*args, **kwargs)
                self._validate(capability, h, result)
                self._health.record_success(h.name, capability, elapsed_ms)
                self._maybe_switch_back(...)
                return result
            except SourceNotApplicable as exc:
                errors.append(...)           # 不算失败，不冷却
            except DataUnavailable as exc:
                self._health.record_failure(h.name, capability, kind(exc))
                self._record_transition_event(...)
                errors.append(...)
        self._recorder.record_all_failed(capability, method, errors)
        raise AllSourcesUnavailable(capability, attempts=errors)
```

关键规则：

1. **只对 `DataUnavailable`（含其子类）换源**。`InvalidArgument` / `DomainError` / 编程错误直接抛，不能因为参数写错把源打成冷却。
2. **`SourceNotApplicable` 是「这个源本来就不覆盖这个标的」**（新浪不支持的指数、腾讯不支持的 period），跳过且不增加失败计数。它继承 `DataUnavailable`，但路由器先捕获。
3. **空结果/截断按能力判定**：`allow_empty=False` 时空列表算失败；`min_rows=100` 时少于阈值算 `insufficient_rows`。池子/龙虎榜/新闻 `allow_empty=True`（当天没有跌停是合法事实）。
4. **回切有滞回**：`SOURCE_MIN_DWELL_SECONDS`（默认 300s）内不因主源恢复立刻切回；连续成功 `SOURCE_RECOVER_SUCCESSES`（默认 2）次才置 `ok`；一天内 `switches_24h` 超过 10 次时告警并暂停回切（防抖动）。
5. **不在路由器里重试**：adapter 内部已有 3 次重试（`transport.py` / 各 adapter），路由器只在源之间切换。候选数 ≤ 3，最坏 3 次上游调用。
6. **顺序缓存 5 秒**：`RouteSelector.order` 结果缓存，健康迁移或管理端改优先级时失效，避免每次请求都查 DB。
7. **候选源端口按需构建**：`container.py` 为目录中每个启用源构建 adapter（共用 client，headers 按源），而不是只构建主源 + fallback。

### 5.4 与熔断、限速的关系

| 层 | 粒度 | 作用 | 谁读它 |
|---|---|---|---|
| `CircuitBreakerTransport`（现有） | host | 3 次失败 → 60s 冷却，冷却期不发请求 | adapter 抛 `SourceCoolingDown` |
| `HostRateLimiter`（现有） | host | 8/s + burst 16，超 2s 排队抛 `UpstreamRateLimited` | adapter 抛异常 |
| `market_source_health`（新增） | source × capability | 选路与可见性，冷却默认 60s、恢复需连续成功 | `RouteSelector` |

- `SourceCoolingDown` / `UpstreamBlocked` / `UpstreamRateLimited` 都算源失败（`last_error_kind` 分别为 `circuit_open` / `blocked` / `rate_limited`），但**不重复触发**：transport 熔断打开期间，router 直接跳过该源（health 已是 cooling/degraded），不再发请求。
- 探活请求与业务请求共用同一个 client 和熔断器；探活成功会 `record_success`，从而让 transport 的 half-open 探针也转正常。不要在探活里另建 client，否则两套冷却状态会打架。
- 限速是 host 级：东财的 push2 / push2his / push2ex / datacenter 是不同 host，各自限速；健康是源级，一个 host 被限流不应把整个东财能力全判死。实现约定：`record_failure(kind="rate_limited")` 只把该能力置 `degraded` 且不触发冷却（因为换源可能更慢），连续 3 次才冷却。

### 5.5 容器接线（`backend/app/marketdata/infrastructure/container.py`）

替换点（行号按当前文件）：

| 现状 | P2 目标 |
|---|---|
| `require_methods(self.primary, PRIMARY_METHODS)`（266-269） | 删除；改为 `validate_adapter` 逐能力校验所有启用源 |
| `quote_ports = [primary] + fallback…`（318-322） | `RoutedQuotePort(router)`；候选来自 `source_order(QUOTE)` |
| `kline_ports = [primary] + fallback…`（323-329） | `RoutedKlinePort(router)`；方法 → 能力映射见 §3.2 |
| `source_snapshot_port = primary`（334） | `RoutedSnapshotPort(router)`；单一源时行为不变，但健康/来源可见 |
| `source_quote_port = _fold_quote(quote_ports)`（335） | `RoutedQuotePort` |
| `source_kline_port = FallbackKlinePort(*kline_ports)`（336） | `RoutedKlinePort` |
| `daily_kline_port = primary if supports get_daily_kline`（约 500 行） | `RoutedKlinePort` 的 `get_daily_kline` → `DAILY_KLINE` |
| `daily_snapshot_source` 仅当 `marketdata_source=="eastmoney"`（507-510） | 按能力 `DAILY_SNAPSHOT` 取候选，不再看主源名 |
| `index_quote_source = tencent`（292）与 `IndexQuoteCache(eastmoney.fetch_index_quotes)`（463-470） | P3 接到 `INDEX_QUOTE` 路由；P2 先保持现状但登记为已知旁路 |
| `auction_source = EastmoneyAuctionAdapter`（314） | `RoutedAuctionPort` → `AUCTION` |
| `get_news` 三源并发 | `FanoutNewsPort` 从 `source_order(NEWS)` 取健康源，失败的源记 health，不阻断其它源 |
| `sector_live` / `get_sector_flow(snapshot_port, fallback=self.sina, local=...)` | `source_sector_flow_port = RoutedSectorFlowPort(router)`；`fallback=self.sina` 删除 |

`FallbackQuotePort` / `FallbackKlinePort`（`backend/app/marketdata/infrastructure/legacy_failover.py`）：
- P2 保留类与单测，容器不再使用；
- P3.4 把 `get_index_kline_all >= 100` 的规则搬进 `SourceCapabilitySpec.min_rows` 后删除文件；
- 删除前在 `docs/roadmap.md` 缺口表记一行，避免下个会话以为还有第二套降级逻辑。

### 5.6 P2 迁移与回滚

| 项 | 内容 |
|---|---|
| 迁移 | `alembic revision -m "market_source_health"`，create table + index；空表启动，首轮探活填充 |
| 配置开关 | `SOURCE_ROUTING_MODE=routed|legacy`（默认 `routed`；`legacy` 时容器走旧 `Fallback*` 装配，健康表照常写） |
| 回滚（代码） | 设 `legacy` 重启即可，无需降级 DB |
| 回滚（DB） | drop `market_source_health`；不影响业务表 |
| 部署顺序 | 先 P1 至少运行一个发布周期（seed 稳定）→ 再 P2；P2 首日只观察探活，不改选路（`SOURCE_ROUTED_CAPABILITIES` 默认只含 4 条链路） |

### 5.7 P2 验收标准

- [ ] 关闭 eastmoney 的 QUOTE 能力（管理端 `enabled=false` 或模拟 3 次 `DataUnavailable`）→ 60s 内 `market_source_health` 变 `cooling`，下一次 `get_quote` 走腾讯，返回行 `source='tencent'`。
- [ ] 恢复 eastmoney → 连续 2 次探活成功后状态回 `ok`；在 `SOURCE_MIN_DWELL_SECONDS` 内不切回，之后自动切回；事件 `system.source_degraded` / `system.source_recovered` 各一条（dedupe 生效）。
- [ ] 东财返回 5xx 3 次 → transport 熔断打开，router 不再对东财发请求（用 mock 计数）；60s 后 half-open 探活恢复。
- [ ] 新浪对不支持的指数抛 `SourceNotApplicable` → 不记为失败、不冷却；最终全源失败时抛 `AllSourcesUnavailable`，用例返回 `gap`。
- [ ] `SOURCE_ROUTING_MODE=legacy` 时，4 条链路行为与改造前逐字节一致（对拍测试）。
- [ ] 请求路径除状态迁移外不写 DB：一轮 1000 次 `get_quote` 只产生 ≤2 次 health 写（transition）+ 1 次 flush。
- [ ] `check_docs.py` 0/0；`docs/data-model.md` 已登记 `market_source` / `market_source_capability` / `market_source_health`。

## 6. P3：失败可见性

### 6.1 `source` 列迁移

**原则**：只加可空列，不改自然键、不改唯一约束；历史值不做自动回填（`NULL` = 该行写入时尚未记录 provenance，截至 2026-12）。

| 表 | 现状 | 是否加 `source` | 回填策略 |
|---|---|---|---|
| `kline_daily` | 无 | 加 | 可选脚本按 `trade_date` 分批写 `eastmoney`（日线主源） |
| `index_kline` | 无 | 加 | 同上；若历史上跑过腾讯/新浪，保持 `NULL` |
| `quote_tick` | 无（仅 `etl_error`） | 加 | 不回填（表大、混合源） |
| `quote_book` | 无 | 加 | 不回填（腾讯） |
| `zt_pool` / `zb_pool` / `dt_pool` | 无 | 加 | 可选脚本写 `eastmoney` |
| `auction_daily` | 无 | 加 | 可选脚本写 `eastmoney` |
| `sector_daily` / `sector_member` | 无 | 加 | 可选脚本写 `eastmoney` |
| `stock_flow` | 无 | 加 | 可选脚本写 `eastmoney` |
| `lhb_record` / `lhb_seat` | 无 | 加 | 可选脚本写 `eastmoney` |
| `margin_trade_daily` | 无 | 加 | 可选脚本写 `eastmoney` |
| `pool_flow` | 无 | 加 | 新行写 `derived`；不回填 |
| `overseas_kline` | 无 | 加 | 可选脚本写 `eastmoney` |
| `emotion_daily` | 无 | 加 | 新行写 `derived`；不回填 |
| `sprint_pool` / `zt_reason` / `sector_flow_daily` / `news` / `seal_snapshot` / `kline_minute` / `stock_theme` / LHB 派生三表 | 已有 | 不加 | 已有值保持；新写入按 §6.1.1 统一 |

**6.1.1 写入机制（决策 D2：contextvar + 显式覆盖）**

新增 `backend/app/marketdata/infrastructure/provenance.py`：

```python
_current: ContextVar[str | None] = ContextVar("marketdata_source", default=None)

@contextmanager
def source_scope(name: str): ...        # Routed*Port 在每次 adapter 调用外层进入

def current_source() -> str | None: ...
```

- 仓储写方法统一加 `source: str | None = None` 参数；`None` 时取 `current_source()`，仍为 `None` 就写 `NULL`。
- 派生表/本地计算显式传 `"derived"`（pool_flow、emotion、theme、seat-stats）。
- 批量跨源拼装的场景禁止依赖 contextvar，必须显式传值；实现 PR 里在两处以上源混写的地方加注释。
- upsert 时 `set_` 只在新 `source` 非空时覆盖，避免把已有的更精确来源刷成 `NULL`。
- 读接口不要求返回 `source`；`evidence` 字符串追加 `source=<name>`（如 `行情源：tencent`），由用例在拿到结果后从 `current_source()` 读。

显式覆盖的仓储方法（按现有签名逐个加参数）：`upsert_pools`、`upsert_sprint_pool`、`upsert_index_kline`、`upsert_sector_daily`、`replace_sector_members`、`replace_lhb`、`upsert_kline_daily`、`upsert_stock_flows`、`upsert_margin_trade`、`replace_pool_flow`、`upsert_emotion`、`replace_kline_minute`、`upsert_zt_reasons`、`upsert_sector_flow`、`upsert_stock_themes`、`replace_theme_daily`、`replace_seal_snapshot`、`upsert_market_intraday`（均在 `backend/app/marketdata/infrastructure/sync_repository.py`）。

**6.1.2 回填脚本**

新增 `backend/scripts/backfill_source_provenance.py`：
- 参数：`--table <name> --source <name> --from YYYY-MM-DD --to YYYY-MM-DD [--dry-run] [--batch 5000]`；
- 表名白名单来自上面的清单，禁止任意表；
- 按主键/日期分批 `UPDATE ... WHERE source IS NULL`，每批独立事务；
- `--dry-run` 只打印行数；默认不允许一次跑全表；
- 不在 Alembic 迁移里执行。

### 6.2 `market_data_gap` 表

```sql
CREATE TABLE market_data_gap (
    id             BIGSERIAL PRIMARY KEY,
    trade_date     DATE NOT NULL,
    data_point     TEXT NOT NULL,          -- 端点 id 或能力名
    code           TEXT NOT NULL DEFAULT '',  -- '' = 全市场/无个股粒度
    source         TEXT NOT NULL DEFAULT '',  -- '' = 全源失败；否则为最后尝试的源
    error_type     TEXT NOT NULL,          -- timeout/http_5xx/rate_limited/blocked/empty/
                                           -- insufficient_rows/parse_error/all_sources_failed
    attempts       INTEGER NOT NULL DEFAULT 1,
    first_seen_at  TIMESTAMPTZ NOT NULL,
    last_seen_at   TIMESTAMPTZ NOT NULL,
    resolved_at    TIMESTAMPTZ,
    detail         JSONB,
    trace_id       TEXT,
    CONSTRAINT uq_market_data_gap
        UNIQUE (trade_date, data_point, code, source)
);
CREATE INDEX ix_market_data_gap_open
    ON market_data_gap (trade_date, data_point)
    WHERE resolved_at IS NULL;
```

- `code` / `source` 用 `''` 而不是 `NULL`，避免 PG 唯一约束里 `NULL` 不参与判重的坑（也不依赖 PG15 的 `NULLS NOT DISTINCT`）。
- 写入用 `INSERT ... ON CONFLICT (trade_date, data_point, code, source) DO UPDATE SET attempts = attempts + 1, last_seen_at = excluded.last_seen_at, detail = excluded.detail`。
- `detail` 建议字段：`{sources_tried:[{source,error_kind,latency_ms}], last_ok_at, served_from, endpoint_id, method}`。
- **只记调度数据点**：`sync_runner` 调用的采集用例失败时写；实时读请求失败只更新健康 + 事件，不写 gap（决策 D3）。唯一例外：`(data_point=lhb, code=partial)` 的日级完整性标记自第 6 轮评审 P3 起也可由列表读侧（`EastmoneyAdapter.get_dragon_tiger` 未取尽）写入——它不是「读请求失败」的记账，而是「当天榜单本地不完整」的跨进程可见性信号。
- 成功回填：同一 `(trade_date, data_point, code)` 的未解决行在采集成功后置 `resolved_at`；按天粒度，不按每次请求。
- `record` 的**重开语义**（第 7 轮评审 §3）：冲突更新默认 `reopen=True`——已收口行重置 `resolved_at=NULL` 并 +attempts（采集侧「resolve 后又采到 partial」必须重开，否则半页数据盖回「已完整」假象）；读侧写入传 `reopen=False`——证据只说明上游当时可用性、不代表本库不完整，已收口行 DO UPDATE 挂 `WHERE resolved_at IS NULL` 不生效，仅更新 error_type/last_seen_at/detail 留痕，不重开、不 +attempts、不发事件（读侧从不 resolve，重开将无人收口）。
- 保留期：`MARKETDATA_GAP_RETENTION_DAYS=30`，在 `app/main.py` 挂 `add_daily_job("gap-purge", time(4, 20), ...)`（凌晨，避开采集）。

**写入入口**：新增 domain 端口 `GapRecorderPort`（`record` / `resolve`），实现 `SqlGapRecorder` 放 `backend/app/marketdata/infrastructure/gap_recorder.py`，内部用独立 `session_scope()`；写失败只记 warning，不把采集失败升级成请求失败。

### 6.3 四条链路运行时漂移接线

| 链路 | 现在 | 改造后 | 要补的能力约束 |
|---|---|---|---|
| 实时行情 | `FallbackQuotePort(primary, tencent)`，启动期写死 | `RoutedQuotePort` → `QUOTE`，候选 eastmoney(10) / tencent(20) | `allow_empty=False`；空结果算失败 |
| 个股日线 | `FallbackKlinePort(eastmoney, tencent)` | `RoutedKlinePort.get_kline_daily` → `KLINE_STOCK` | 校验返回非空；`adjust`/`period` 由 adapter 自己保证或抛 `SourceNotApplicable` |
| 指数日线 | `FallbackKlinePort(eastmoney, tencent, sina)`，`get_index_kline_all < 100` 视为不可用 | `RoutedKlinePort` → `KLINE_INDEX` / `KLINE_INDEX_ALL`；`min_rows=100` 写在 tencent/sina 的能力声明里 | 新浪仅 6 个指数 → `SourceNotApplicable`；新浪无成交额 → 字段 `None` 不填 0 |
| 行业板块 | `get_sector_flow(snapshot_port, fallback=self.sina, local=sector_live)` | `RoutedSectorFlowPort` → `SECTOR_FLOW`（历史/列表）；本地实时快照保留东财 | 新浪限制写进 `limitations`，缺的字段由用例转 gap，`evidence` 带 `source=sina` |

顺带修正的旁路（P3.4，与上面四条同批，避免留第二套）：`backend/app/marketdata/infrastructure/container.py:292` 的 `index_quote_source = tencent` 与 `:463-470` 的 `IndexQuoteCache(eastmoney.fetch_index_quotes)` 各自绕过路由。改造后：
- `TencentAdapter` 新增 `get_index_quotes(secids) -> dict[str, IndexQuote]`（把现有 `index_quotes()` 的返回按 secid 建映射，保持字段一致）；
- `container` 构建 `RoutedIndexQuotePort`（`INDEX_QUOTE`），`IndexQuoteCache` 与 `market_feed` 共用同一个 routed 端口；
- `market_feed.py:76-77` 的 `hasattr(market.index_quote_source, "index_quotes")` 分支删除，统一走 `get_index_quotes`。

### 6.4 失败语义与告警

**异常**：新增 `AllSourcesUnavailable(DataUnavailable)`（带 `capability`、`attempts`、`last_ok_at`）与 `SourceNotApplicable(DataUnavailable)`。`AllSourcesUnavailable` 的 `str` 必须是可直接给 agent 的人话，例如：
`行情源全部不可用：quote（eastmoney cooling 至 10:31、tencent 超时）；最后成功 10:28:12；以下为库内最后值，可能 stale`。

**事件**（P2 起）：

| type | severity | 触发 | payload | dedupe_key |
|---|---|---|---|---|
| `system.source_degraded` | P2 | 健康迁移 ok/degraded → cooling（或 disabled） | `source, capability, from_status, to_status, consecutive_failures, last_error_kind, last_ok_at, cooldown_until, affected_endpoints` | `src-degraded:{source}:{capability}:{to_status}:{trade_date}` |
| `system.source_recovered` | P3 | cooling/degraded → ok | `source, capability, from_status, latency_ms, last_ok_at` | `src-recovered:{source}:{capability}:{trade_date}` |
| `system.data_gap` | P2 | 调度数据点全源失败（gap 行首次创建） | `trade_date, data_point, code, error_type, sources_tried, last_ok_at, served_from` | `gap:{trade_date}:{data_point}:{code}` |

- 事件走 `EventStorePort.append`，`origin="scheduler"`，`subject_type="datasource"`，`subject_id=<source 或 data_point>`。
- **不放 `market.*`**：避免被 agent 的 `market.*` 订阅命中而触发唤醒（调研 §0 与 `backend/app/shared/events/domain/catalog.py` 的订阅语义）。
- 管理后台：`GET /api/v1/admin/datasources/health` 增加 `source_health` 数组（source、capability、status、last_ok_at、cooldown_until、switches_24h）；`GET /api/v1/admin/datasources/gaps` 返回当日未解决 gap（可按 `data_point` 过滤）。
- `GetDataHealth`（`backend/app/system/application/data_health.py`）的日终报告追加一段 `source_gaps`：按 `table("market_data_gap")` 只读投影统计当日未解决行数，注入 `CheckDataFreshness` 的告警清单（跨域只读用 `table()`，不 import marketdata ORM）。
- 前端最小改动（可选，不阻塞后端）：数据接口页的状态列从「端点」扩成「能力 × 源」；本方案只保证 API 可用，页面另开切片。

### 6.5 P3 迁移与回滚

| 项 | 内容 |
|---|---|
| 迁移 A | `alembic revision -m "market_data_provenance"`：17 张表 `ADD COLUMN source TEXT`（nullable）；PG 加可空列是元数据操作，不重写表 |
| 迁移 B | `alembic revision -m "market_data_gap"`：create table + index |
| 数据 | 不回填；需要时跑 `scripts/backfill_source_provenance.py`，先 `--dry-run` |
| 回滚（代码） | 关闭 `MARKETDATA_PROVENANCE_ENABLED=false`：仓储忽略 `source` 参数，插值不写列（列保留） |
| 回滚（DB） | 不推荐 downgrade（`DROP COLUMN` 会丢 provenance）；若必须，先 `pg_dump` 相关表；gap 表可安全 drop |
| 部署顺序 | P2 稳定 ≥ 24h 后再上 P3；先部署迁移（加列）+ 代码（写空列），再逐步接 provenance（同一次发布可完成，但读路径不受影响） |

### 6.6 P3 验收标准

- [ ] 17 张表新行（同步 + 实时写库路径）`source` 非空且值属于已知源；派生表为 `derived`；历史行为 `NULL`。
- [ ] 人为让 `KLINE_INDEX_ALL` 的 eastmoney/tencent/sina 全失败 → `market_data_gap` 出现 `data_point='index'`、`source=''`、`error_type='all_sources_failed'`、`resolved_at IS NULL`；`system.data_gap` 只发一次；工具返回 `gap` 且文案含「全部源不可用、最后成功时间」。
- [ ] 恢复后下一次成功采集把该行 `resolved_at` 置值，并发出 `system.source_recovered`。
- [ ] 实时行情切到腾讯时，`quote_tick.source` 写 `tencent`；切回东财后写 `eastmoney`。
- [ ] 新浪兜底指数日线：超出 6 个指数 → 抛出可读 gap，不误记为「新浪失败」；`amount` 字段为 `None` 而不是 0。
- [ ] `evidence` 中出现 `source=<name>`；agent 侧不需要新增工具即可看到来源。
- [ ] gap 表保留任务跑完只删 30 天前已解决行；未解决行不删。
- [ ] `python scripts/check_docs.py` 0 error 0 warning；`docs/data-model.md` / `docs/event-catalog.md` / `docs/api-reference.md` / `docs/glossary.md` 已同步。

## 7. 与 P4（等价源接入）的接口契约

P4 只做「新增源/新增等价能力」，**不修改 P1–P3 的框架**。新源接入必须交齐以下 6 件：

1. **Adapter**：`backend/app/marketdata/infrastructure/<source>.py`，类名 `XxxAdapter`，实现对应能力的方法签名；单位换算、代码格式、字段缺失处理全部在 adapter 内完成（`docs/data-source-port.md`）。
2. **目录声明**：在 `marketdata/domain/source_catalog.py` 加一条 `SourceSpec`，每个能力声明 `methods`、`mode`、`equivalence`（`exact` / `partial` / `derived`）、`limitations`、`min_rows`、`allow_empty`、`probe_tier`。
   - `partial` 必须写明缺哪些字段/标的有覆盖范围；路由器不会做逐字段合并，缺字段只能由用例转 gap。
   - `derived` 表示该源的数据是推算值（例如由本地已落库表聚合），默认不参与实时链路，只在显式配置时启用。
3. **能力名**：只能使用 `backend/app/shared/kernel/data_capability.py` 里已有的枚举。需要新增能力时，P4 必须先改枚举 + `docs/glossary.md` + 本文 §3.2 映射表，再提交 adapter；不允许 adapter 私造字符串。
4. **探活**：在 `backend/app/marketdata/infrastructure/probe.py` 增加该能力的 `_probe_*`（或声明 `probe_method` 复用）；探活只发一次最小请求，不落业务表、不推进游标。
5. **契约测试**：`backend/tests/marketdata/test_source_contract.py` 按目录自动参数化每个 `(source, capability)`：断言方法存在、返回类型符合端口协议、录制夹具能解析、`partial` 限制字段确实为 `None`/gap。CI 不访问外网。
6. **默认关闭上线**：seed 后该源 `enabled=false`、priority 30；shadow 期只探活（`probe-only`），连续 24h `ok` 后再打开对应能力。P4 不新增迁移（目录 seed 自动物化），也不改 `container.py` 的装配逻辑。

P4 的验收口径：**把其它源全部禁用，仅保留新源，声明过的能力仍能在真实链路跑通**；未声明的能力必须返回 `SourceNotApplicable`，不能静默返回空。

## 8. 实施顺序与改动点

> 每个切片单独可交付、可回滚；切片内先写测试再接线。`F` 列是该切片涉及的主要文件。

| 切片 | 内容 | F | 依赖 | 验收 |
|---|---|---|---|---|
| P1.1 | `DataCapability` 枚举 + 单测（唯一性、字符串稳定） | `shared/kernel/data_capability.py` | — | 枚举值与 §3.2 一致；`test_data_capability.py` |
| P1.2 | `SourceSpec` / `SourceCapabilitySpec` / `BUILTIN_SOURCES`（6 源 × 能力） | `marketdata/domain/source_catalog.py` | P1.1 | 目录测试：每个 adapter 方法存在（import 校验） |
| P1.3 | `registry.py` 改读目录，删除三个字典与 `PRIMARY_METHODS`；保留 `require_methods` 供校验 | `marketdata/infrastructure/registry.py`、`tests/test_datasource_registry.py` | P1.2 | 容器仍按 `marketdata_source` 启动；旧测试语义迁移 |
| P1.4 | `EndpointSpec` 加 `capability`，28 个端点填映射；`validate_degradation` 移到 application | `system/domain/datasource.py`、`system/application/datasources.py` | P1.2 | 管理列表 28 项 capability/routing 正确 |
| P1.5 | 迁移建 `market_source` / `market_source_capability`；启动 seed；`check_source_catalog.py` | `alembic/versions/*`、`marketdata/infrastructure/source_catalog_seed.py`、`backend/scripts/check_source_catalog.py`、`main.py` | P1.4 | seed 幂等；门禁脚本 0 error |
| P1.6 | 管理 API `GET /sources`、`PATCH` 源/能力；文档同步（data-model/glossary/api-reference） | `system/api/admin_datasource_routes.py`、`docs/*` | P1.5 | API 返回矩阵；审计落库 |
| P2.1 | 迁移建 `market_source_health`；`SourceHealthStorePort` + 内存实现 + SQL flush/load | `alembic/versions/*`、`marketdata/domain/ports.py`、`marketdata/infrastructure/source_health.py` | P1.5 | 状态迁移写库、周期 flush 有测试 |
| P2.2 | 探活迁移到能力维度；`ProbeSourceHealth` 用例；调度任务 `source-health` | `marketdata/infrastructure/probe.py`、`marketdata/application/source_health.py`、`main.py`、`system/infrastructure/datasource_probe.py` | P2.1 | 手工 kill 源 → 60s 内 cooling；管理探活 `persisted=true` |
| P2.3 | `RouteSelector` + `SourceRouter` + `Routed*Port`（quote/kline/snapshot/sector_flow/auction/news） | `marketdata/application/source_router.py`、`marketdata/infrastructure/routed_ports.py` | P2.2 | 单测：排序/粘滞/回切/NotApplicable/全失败 |
| P2.4 | 容器接线替换；删 `PRIMARY_METHODS` 启动闸；`SOURCE_ROUTING_MODE` 开关 | `marketdata/infrastructure/container.py`、`core/config.py` | P2.3 | 4 条链路漂移演练通过；legacy 对拍一致 |
| P2.5 | 健康事件 + 管理后台 health/gaps 字段 + 日志 | `shared/events/domain/catalog.py`、`system/api/admin_datasource_routes.py`、`system/application/datasources.py` | P2.4 | 事件 dedupe；health API 有数据 |
| P3.1 | 迁移加 17 个 `source` 列；仓储写参数 + provenance 模块 | `alembic/versions/*`、`marketdata/infrastructure/provenance.py`、`sync_repository.py` | P2.4 | 新写入非空；旧行 NULL |
| P3.2 | 采集用例/实时写库传源；派生表写 `derived`；`evidence` 加 source | `marketdata/application/sync*.py`、`marketdata/infrastructure/*.py` | P3.1 | 抽查各表 source 分布正确 |
| P3.3 | 迁移建 `market_data_gap`；`GapRecorder`；`AllSourcesUnavailable` 文案；保留任务 | `alembic/versions/*`、`marketdata/infrastructure/gap_recorder.py`、`main.py` | P3.2 | 全失败产生 gap + 事件；恢复 resolved |
| P3.4 | 四条链路收尾：删 `Fallback*`、补 `INDEX_QUOTE` 路由、新浪/腾讯限制校验 | `container.py`、`fallback.py`、`tencent.py`、`market_feed.py` | P3.2 | 4 条链路逐条演练；无第二套降级 |
| P3.5 | 管理端 gap 查询 + `GetDataHealth` 注入 gap 统计 + 文档/CHANGELOG | `system/application/data_health.py`、`data_freshness.py`、`docs/*` | P3.3 | 日终告警含 gap；docs 0/0 |

> P4 并行时只允许新增 adapter + 目录条目，不修改 P1–P3 文件；若需要新能力，先走契约变更（§7.3）。

## 9. 风险清单

| # | 风险 | 触发条件 | 缓解 |
|---|---|---|---|
| R1 | 代码目录与 DB 漂移 | 手工改 DB / 代码删源未重启 | 启动 seed 双向对账；`check_source_catalog.py` 进门禁；DB 未知行禁用不删除 |
| R2 | 路由放大失败 | 主源慢超时 + 备源也慢，单请求 3 次上游 | 候选 ≤3；adapter 内已有 3 次重试，router 不重试；熔断打开的源直接跳过 |
| R3 | 源抖动（反复切换） | 主源间歇恢复 | 恢复需连续成功 2 次；最小驻留 300s；`switches_24h>10` 告警并暂停回切 |
| R4 | 健康写放大 | 每个行情请求都写库 | 内存权威 + 仅状态迁移立即写 + 15s flush；压测验收（P2.7） |
| R5 | 熔断与健康双重冷却打架 | 同一 host 多能力 | 熔断按 host、健康按 source×capability；`circuit_open` 不重复加冷却；探活共用 client |
| R6 | 误把空结果当成功 | 备源返回 `[]` | 能力级 `allow_empty` / `min_rows`；池子允许空、K 线不允许 |
| R7 | `source` 写错/混源 | 批量跨源拼装 | contextvar + 显式参数；派生表写 `derived`；PR 检查混写点 |
| R8 | 大表加列锁表 | `quote_tick` 亿级 | PG 可空列元数据操作；禁止迁移内 UPDATE；回填脚本分批 |
| R9 | gap 表膨胀 | 实时请求也写 gap | 只记调度数据点；唯一键 upsert；30 天保留 |
| R10 | 多进程健康不一致 | 未来多 worker | DB 快照 + `updated_at` 后写优先；探活/调度单实例；多进程前补分布式租约 |
| R11 | 跨域耦合 | system 引用 marketdata 内部 | 能力枚举放 `shared/kernel`；管理端通过 `SourceCatalogPort` 注入；marketdata 不 import system |
| R12 | 测试/mock 失效 | 容器装配改变 | `SOURCE_ROUTING_MODE=legacy`；单测注入 fake catalog/health，不连网 |
| R13 | P4 部分等价被当成等价 | 新源缺字段 | `equivalence=partial` + `limitations` 强制声明；契约测试断言缺字段为 gap |
| R14 | 环境变量与 DB 优先级冲突 | `MARKETDATA_FALLBACK_SOURCES` 仍在 | P1 起 env 只作首次 seed 的默认值；P2 后文档标注 deprecated，DB 优先 |

## 10. 不在本方案范围

- P4 的等价源寻找与接入（另一个 worker）；本方案只冻结接口。
- 跨源字段级合并、投票、均值、回放校准。
- Redis / 分布式锁 / 多进程健康共享（当前单进程，见 `backend/CLAUDE.md` §9）。
- 历史数据重采与 provenance 回填之外的数据修复。
- 前端数据接口页改版（只保证 API 与最小字段可用）。
- 供应商计费/配额管理（限速仍在 `ratelimit.py`，不做账号级预算）。

## 11. 新增配置项（`backend/app/core/config.py`）

| 配置 | 默认 | 说明 |
|---|---|---|
| `SOURCE_ROUTING_MODE` | `"routed"` | `legacy` 回退旧装配，用于灰度与回滚 |
| `SOURCE_ROUTED_CAPABILITIES` | `"quote,kline_stock,kline_index,kline_index_all,sector_flow"` | 首批接线范围；P4 再扩 |
| `SOURCE_PROBE_ENABLED` | `True` | 关掉只保留人工探活 |
| `SOURCE_PROBE_INTERVAL_SECONDS` | `60.0` | 探活 tick |
| `SOURCE_PROBE_TIMEOUT_MS` | `5000` | 单次探活超时 |
| `SOURCE_PROBE_CONCURRENCY` | `3` | 探活并发 |
| `SOURCE_FAILURE_THRESHOLD` | `3` | 连续失败转 cooling |
| `SOURCE_COOLDOWN_SECONDS` | `60.0` | 冷却时长 |
| `SOURCE_RECOVER_SUCCESSES` | `2` | 连续成功转 ok |
| `SOURCE_MIN_DWELL_SECONDS` | `300.0` | 最小驻留，防抖动 |
| `SOURCE_HEALTH_FLUSH_SECONDS` | `15.0` | 健康快照落库周期 |
| `SOURCE_HEALTH_TTL_SECONDS` | `900.0` | 超时未更新视为 `unknown` |
| `MARKETDATA_PROVENANCE_ENABLED` | `True` | 关掉则仓储不写 `source` |
| `MARKETDATA_GAP_RETENTION_DAYS` | `30` | gap 保留期 |
| `MARKETDATA_FALLBACK_SOURCES` | 保留 | P1 起仅作首次 seed 默认；P2 标记 deprecated |

## 12. 文档同步清单（各切片交付时一起改）

| 改动 | 同步文档 |
|---|---|
| 新表 `market_source` / `market_source_capability` / `market_source_health` / `market_data_gap` | `docs/data-model.md`（check_docs 对未登记表只 warning，但门禁要求 0 warning） |
| 新事件 `system.source_degraded` / `system.source_recovered` / `system.data_gap` | `docs/event-catalog.md`（否则 `check_docs.py` 报 error） |
| 管理 API `/sources` / `/gaps` / 新增字段 | `docs/api-reference.md`、`docs/standards/api-contract.md` |
| 新术语：源、能力、源健康、能力级路由、来源标记、缺口行 | `docs/glossary.md` |
| 采集失败与 stale 口径 | `docs/collection-schedule.md`、`docs/time-semantics.md`（stale 定义） |
| 实施落地记录 | `docs/changelog.md`（每个切片顶部追加，append-only） |

## 13. 一句话验收

> 断掉东财：实时行情/个股日线/指数日线/行业板块在 60 秒内自动走备源；库里每一行知道是谁产的；断掉所有源：工具返回可读 gap、管理后台亮红、事件只发一次；恢复后自动切回且不抖动。
