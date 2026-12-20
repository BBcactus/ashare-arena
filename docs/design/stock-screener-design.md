---
title: 通用条件选股引擎设计（v1）
aliases: [选股引擎设计, stock-screener-design, 条件选股, screen engine]
status: draft
updated: 2026-12-21
tags: [doc/design, domain/analysis, domain/marketdata, domain/agent, domain/frontend]
code_anchor: [docs/design/stock-screener-gap-analysis.md, backend/app/analysis, backend/app/marketdata, backend/app/agent/api/mcp_server.py, frontend/src/pages/WatchlistPage.tsx]
---

# 通用条件选股引擎设计（v1）

> 输入：`通用条件选股 MCP 需求文档 v2`（本地）+ [选股缺口分析](stock-screener-gap-analysis.md)。
> 本文只产出**可执行设计**：建什么、按什么顺序、什么 schema、谁依赖谁。不改任何实现代码、迁移、前端。
> 基线：`develop` @ `9f958c33`（缺口分析合入后的 head）。术语沿用 [术语表](../glossary.md)、[数据字典](../data-model.md)、[架构](../architecture.md)。

## 0. 结论先行

1. **不是做一个「问财」，而是做一个「结构化选股引擎 + 一层由 agent 承担的自然语言入口」**。引擎只收结构化条件，任何自然语言都不进引擎；一句话选股由前端用户 → 已绑定 agent（LLM 解析）→ 结构化回调 → 前端查询四段组成。
2. **真正要先建的是「字段目录 + 横截面查询层」**，不是再堆几个工具。现有 `kline_daily + stock_flow + zt_pool + sector_* + lhb_*` 已能拼出全市场日频骨架；缺口是「5500 只 × 任意指标 × 条件/排序/分组」的参数化出口。
3. **P0 的数据底座只有三件事**：`securities` 存量行刷新、历史 ST 区间表、`fact_valuation`（PE/PB/量比/市值）日频落库。财务、复权、板块联查、龙虎榜 N 日聚合放入 P1；事件类、股东/两融、技术指标、筹码、保存模板、回测放入 P2。
4. **引擎放 `analysis`、底座放 `marketdata`、请求编排放 `agent`**；不新增第 10 个业务领域（理由见 §5.1）。同一查询引擎两层访问：**链路 A** 前端 → REST（`screen.query/explain/fields`），**链路 B** agent → MCP（同一引擎，agent 自主研究/决策直接筛股）。一句话请求走新事件 `human.screen_request`，结构化结果走新事件 `agent.screen_result` + 专用 `screen_request` 表，前端短轮询取结果；不复用 `human.directive` / `agent.reply` 的聊天口径（理由见 §6.7）。
5. 本设计把 v2 §4.3 的 `screen.ask` 删除；`screen.backtest`、`screen.save/list`、股东/机构、事件类等未进 P0/P1 的能力在 §3.9 明确标 P2/不做，不留下「看起来有、其实没有」的字段。

---

## 1. 术语与 owner 口径（先对齐再动手）

### 1.1 新增术语（落地 S1 时补进 `docs/glossary.md`）

| 术语 | 定义 | 不叫 |
|---|---|---|
| **选股引擎（screen engine）** | 只接受结构化条件的全市场横截面查询/解释组件；不解析自然语言、不给买卖建议 | 问财、选股器、NL 选股 |
| **选股字段（screen field）** | 引擎字段目录中的一项，含类型/单位/算子/参数形态/数据来源/阶段/可排序/可分组标记 | 指标（与 prometheus 指标冲突）、因子 |
| **选股条件（screen condition）** | `{field 或 expr, op, value}` 的三元组，AND/OR/NOT 组合成一棵 `where` 树 | 过滤项 |
| **选股请求（screen request）** | 前端用户「一句话 + 指定 agent」的一次异步请求，落 `screen_request` 表；不是引擎查询 | 选股任务、对话 |
| **结构化回调（structured callback）** | agent 把解析结果以 `agent.screen_result` 事件 + `screen_request.parsed` 回给平台/前端，内容是 DSL 而不是聊天正文 | agent 回复 |

### 1.2 owner 三条口径（本文所有设计的前提）

1. **引擎不做 NL 转换**。v2 §4.3 的 `screen.ask` 删除，引擎不引入任何解析器/词典/大模型调用。
2. **一句话选股是给前端用户用的，不是给 agent 的**。链路固定为：
   `前端用户输入一句话 → 选一个已绑定 agent → 发 human.screen_request 事件 → agent 用 LLM 转成「指标+参数」→ 结构化回调 → 前端拿结构化参数调选股接口 → 个股列表`。
3. **每个指标带不同参数形态**：阈值、N 日窗口、比较符、是否多选、区间、排名。字段目录必须把这些参数形态声明出来，前端弹窗按目录渲染，后端按目录校验。
4. **双访问层**：同一查询引擎同时暴露给前端（REST）和 agent（MCP）。agent 自己研究/交易时直接调 `screen_query`，不是只帮前端翻译（链路 B，见 §3A）。
5. **agent 引导落 skill**：工具 description 写自解释；「短语 → 条件」翻译表放 skill reference；system_prompt 只放不变角色描述，不放字段目录/动态策略。

---

## 2. 总体架构与依赖

```mermaid
flowchart LR
    subgraph FE[前端 /watchlist]
        A[一句话选股弹窗]
        B[指标选股条件区]
        C[结果表/动态分组]
    end
    subgraph AG[agent 域]
        D[human.screen_request 事件]
        E[screen_request 表]
        F[agent.screen_result 事件 + 回调]
        M[MCP: screen_result_submit]
        M2[MCP: screen_query / explain / fields]
    end
    subgraph AN[analysis 域]
        G[字段目录 screen_fields]
        H[DSL 解析/校验/求值]
        I[screen.query / explain / fields]
    end
    subgraph MD[marketdata 域]
        J[securities 刷新 + ST 历史]
        K[fact_valuation]
        L[fact_finance / fact_adj_factor]
        N[kline_daily / stock_flow / zt_pool / sector_* / lhb_*]
    end
    A -->|POST /screen/requests| D --> E
    E -->|wake_queue| M
    M -->|agent LLM 解析| F --> E
    A -->|轮询 GET /screen/requests/{id}| E
    B -->|GET /analysis/screen/fields| G
    A -->|POST /analysis/screen/query| I
    C --> I
    M2 -->|REST 转发| I
    I --> H --> G
    I -->|只读 table() 投影| N
    I --> K
    I --> L
    J --> N
```

### 2.1 谁依赖谁（硬约束）

| 依赖方 | 被依赖方 | 形态 | 说明 |
|---|---|---|---|
| `analysis` 引擎 | `marketdata` 表 | **只读** `table()` 投影 | 跨域只读不 import 对方 ORM（[backend/CLAUDE.md](../../backend/CLAUDE.md)） |
| `agent` 请求编排 | `analysis` 校验 | application 调用 | agent 提交解析结果前必须用引擎的同一份字段目录校验，不能自己写一套 |
| `agent` MCP 工具 | 后端 REST | HTTP | MCP 进程不直连数据库，权限收敛在后端一处 |
| 前端 | REST | HTTP | 不直连 MCP；agent 选择只用于发起请求 |
| `human.screen_request` | `shared/events` | 事件发布 | 需要先注册事件类型 + 默认订阅 |
| 所有字段 | 字段目录 | 单一来源 | 前端渲染、REST 校验、MCP 描述都读同一份 `FIELD_SPECS`，不允许三处各抄一份 |

**为什么引擎不新建领域**：它本质上是对 `marketdata` 事实的只读派生 + 横截面计算，和现有 `analysis` 的形态筛选、候选池、相对强度是同一类职责；新领域只会多一层跨域端口和迁移归属，换不来内聚。数据写入（估值/财务/复权）属于事实，必须留在 `marketdata`。

### 2.2 双访问层：前端 REST 与 agent MCP 共用同一查询引擎

同一份 `ScreenQuery` 用例、同一份 `FIELD_SPECS`、同一套 DSL 校验与求值，暴露两套访问：

| 访问层 | 调用方 | 入口 | 用途 | 契约 |
|---|---|---|---|---|
| **REST** | 前端页面（`/watchlist`） | `POST /api/v1/analysis/screen/query`、`/explain`、`GET /fields` | 一句话选股链路 A 的最后一步；指标选股条件区 | 浏览器 JWT，直接返回 `{fact,gap,evidence,as_of}` |
| **MCP** | agent（研究/交易决策） | `screen_query` / `screen_explain` / `screen_fields` | 链路 B：agent 自己筛股票，不经过前端、不经过 `screen_request` | apikey → MCP → 后端同一 REST 端点 |

**不是两套实现**：MCP 处理器只做「apikey 透传 + 参数转发」到 REST，REST 再调 `ScreenQuery` 用例；MCP 进程不直连数据库（与现有 90 个工具同一条纪律，权限收敛在后端一处）。这样：
- 前端与 agent 看到**同一份字段目录、同一份错误码、同一份 `data_version`**，不会出现「前端能筛、agent 筛不出来」；
- 新增字段只改 `FIELD_SPECS` + 数据源，两套访问自动同步；
- 工具描述写「先查 `screen_fields`」即可，不需要在 MCP 层复制字段清单。

> **为什么不让 MCP 直连数据库/直调引擎进程**：MCP 是独立进程、按请求带 apikey；直连会把鉴权、租户隔离、审计拆成两处。走 REST 是项目既有架构（[architecture](../architecture.md) §5），也保证链路 A/B 的结果可对账。

---

## 3. 最终字段目录（引擎注册表）

### 3.1 字段描述符（可执行的注册表契约）

字段目录的唯一事实来源是 `backend/app/analysis/domain/screen_fields.py` 的 `FIELD_SPECS`（S3 建）。每项的契约：

```json
{
  "name": "volume_ratio",
  "label": "量比",
  "category": "fund",
  "type": "number",
  "unit": "multiple",
  "ops": ["=", "!=", ">", ">=", "<", "<=", "between"],
  "params": {"window": null, "multiple": false, "enum": null},
  "source": {"kind": "column", "table": "fact_valuation", "column": "volume_ratio"},
  "phase": "P0",
  "queryable": true,
  "sortable": true,
  "groupable": false,
  "default_window": null,
  "max_window": null
}
```

约定：

- `type` ∈ `number | ratio | money | int | bool | enum | string | date | time`。
- `unit` ∈ `ratio | multiple | yuan | shares | days | count | time | none`；**ratio 一律小数**（`0.2 = 20%`），与 [standards/api-contract](../standards/api-contract.md) 一致；**multiple 是倍数**（量比 2.34、PE 18.5、拥挤度 1.8），前端不乘 100，避免把「2.34 倍」显示成「234%」。
- `ops` 必须是 `=` `!=` `>` `>=` `<` `<=` `in` `not_in` `between` `contains` 的子集；字段目录声明什么，DSL 就只放什么。
- `params` 三件事：`window`（N 日聚合，含默认/上限）、`multiple`（是否 `in/not_in` 多选）、`enum`（枚举值表）。
- `source.kind` ∈ `column | expr | derived`：`column` 直接读表；`expr` 是登记在引擎里的派生表达式（如 `ma(close,5)`）；`derived` 是读侧聚合（如 `sector_change_pct_max`）。
- 三个标记：`queryable`（能进 `where`）、`sortable`（能进 `order_by`）、`groupable`（能进 `group_by`，只给维度字段）。
- 字段一旦发布，**同名不改语义、不改单位**；要改就换新名（不做向后兼容，见 §5.9）。

### 3.2 行情与技术

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `close` | 收盘价 / 元 | 阈值、区间 | 已有 `kline_daily.close` | P0 | 1 | 1 | 0 |
| `open` | 开盘价 / 元 | 阈值、区间 | 已有 `kline_daily.open` | P0 | 1 | 1 | 0 |
| `high` | 最高价 / 元 | 阈值、区间 | 已有 `kline_daily.high` | P0 | 1 | 1 | 0 |
| `low` | 最低价 / 元 | 阈值、区间 | 已有 `kline_daily.low` | P0 | 1 | 1 | 0 |
| `prev_close` | 昨收 / 元 | 阈值、区间 | 读侧现算：该股 `trade_date` 前最后一根日线 `close` | P0 | 1 | 1 | 0 |
| `change_pct_1d` | 当日涨跌幅 / ratio | 阈值、区间 | 已有 `kline_daily.change_pct` | P0 | 1 | 1 | 0 |
| `change_pct_3d` | 3 日涨跌幅 / ratio | 阈值、区间 | 读侧现算 `close/close(t-3)-1` | P0 | 1 | 1 | 0 |
| `change_pct_5d` | 5 日涨跌幅 / ratio | 阈值、区间 | 读侧现算 `close/close(t-5)-1` | P0 | 1 | 1 | 0 |
| `volume` | 成交量 / 股 | 阈值、区间、N 日均量 | 已有 `kline_daily.volume` | P0 | 1 | 1 | 0 |
| `amount` | 成交额 / 元 | 阈值、区间、N 日均额 | 已有 `kline_daily.amount` | P0 | 1 | 1 | 0 |
| `turnover_rate` | 换手率 / ratio | 阈值、区间、N 日均值 | 读侧现算 `volume / securities.float_shares` | P0 | 1 | 1 | 0 |
| `amplitude` | 振幅 / ratio | 阈值 | 读侧现算 `(high-low)/prev_close` | P0 | 1 | 1 | 0 |
| `gap_pct` | 跳空幅度 / ratio | 阈值 | 读侧现算 `(open-prev_close)/prev_close` | P0 | 1 | 1 | 0 |
| `volume_ratio` | 量比 / multiple | 阈值、区间 | 新建 `fact_valuation.volume_ratio` | P0 | 1 | 1 | 0 |
| `change_pct_10d` | 10 日涨跌幅 / ratio | 阈值、区间 | 读侧现算 | P1 | 1 | 1 | 0 |
| `change_pct_20d` | 20 日涨跌幅 / ratio | 阈值、区间 | 读侧现算 | P1 | 1 | 1 | 0 |
| `ma5` / `ma10` / `ma20` / `ma60` | N 日均线 / 元 | 阈值、区间、交叉 | 读侧现算 `ma(close,N)` | P1 | 1 | 1 | 0 |
| `close_to_ma5_pct` | 收盘偏离 MA5 / ratio | 阈值 | 读侧现算 `close/ma5-1` | P1 | 1 | 1 | 0 |
| `high_60` / `low_60` | 60 日最高 / 最低 / 元 | 阈值、区间 | 读侧现算 `max/min(high\|low,60)` | P1 | 1 | 1 | 0 |
| `box_high_20` / `box_low_20` | 前 20 日箱体上沿 / 下沿 / 元 | 阈值、区间 | 读侧现算：前 20 根（**不含当日**）的最高 `high` / 最低 `low` | P1 | 1 | 1 | 0 |
| `box_amplitude_20` | 20 日箱体振幅 / ratio | 阈值 | 读侧现算 `(box_high_20-box_low_20)/box_low_20` | P1 | 1 | 1 | 0 |
| `box_position_20` | 20 日箱体位置 / 0–1 | 阈值、区间 | 读侧现算 `(close-box_low_20)/(box_high_20-box_low_20)` | P1 | 1 | 1 | 0 |
| `new_high_days` | 距最近 N 日新高天数 / 天 | 阈值、N 日窗 | 读侧现算 | P1 | 1 | 1 | 0 |
| `up_days` | 连续上涨天数 / 天 | 阈值 | 读侧现算 | P1 | 1 | 1 | 0 |
| `macd_dif` / `macd_dea` / `macd_hist` | MACD / 元 | 阈值、金叉死叉 | 读侧现算（P2 算法） | P2 | 1 | 1 | 0 |
| `kdj_k` / `kdj_d` / `kdj_j` | KDJ / 0–100 | 阈值、金叉死叉 | 读侧现算 | P2 | 1 | 1 | 0 |
| `rsi6` / `rsi12` / `rsi24` | RSI / 0–100 | 阈值 | 读侧现算 | P2 | 1 | 1 | 0 |
| `boll_upper` / `boll_mid` / `boll_lower` | BOLL 轨 / 元 | 阈值、突破 | 读侧现算 | P2 | 1 | 1 | 0 |
| `chip_profit_ratio` / `chip_concentration` | 筹码获利比例 / 集中度 | 阈值 | 无数据源，暂不建 | P2（不做） | 0 | 0 | 0 |
| `bid_ask_ratio` | 委比 | 阈值 | 全市场五档不可得 | P2（不做） | 0 | 0 | 0 |

> **为什么 `prev_close` 用「该股上一根日线」而不是「前一交易日」**：停牌股没有前一日 bar；用「该股自己上一根」才能算复牌首日的振幅/跳空。跨多个交易日时字段返回 null 并在 `missing` 标 `prev_close.suspended_gap`，不拿更早的收盘价冒充昨收。
>
> **P0 的窗口涨跌幅是不复权口径**：`change_pct_3d/5d` 用原价 `close` 计算，窗口内除权会跳空；P0 在 `missing` 标 `price.ex_right_unadjusted`，S7 后改用 `close_raw(t)×factor(t)/factor(t-N)`。P0 不假装已复权。
>
> **为什么量比要从估值表取而不是读侧 `volume/avg(volume,5)`**：量比的上游口径是「当日成交量 / 过去 5 日每分钟均量」（东财 `f10` 已按分钟口径算好），与「5 日均量」不是同一个东西；读侧现算会得到另一个数。P0 落库上游值；缺值时 null + `missing`，不用近似值冒充。

### 3.3 资金

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `main_net` | 主力净流入 / 元 | 阈值、区间 | 已有 `stock_flow.main_net` | P0 | 1 | 1 | 0 |
| `super_net` | 超大单净额 / 元 | 阈值 | 已有 `stock_flow.super_net` | P0 | 1 | 1 | 0 |
| `big_net` | 大单净额 / 元 | 阈值 | 已有 `stock_flow.big_net`（**不叫 `large_net`**） | P0 | 1 | 1 | 0 |
| `small_net` | 小单净额 / 元 | 阈值 | 已有 `stock_flow.small_net` | P0 | 1 | 1 | 0 |
| `main_pct` | 主力净占比 / ratio | 阈值、区间 | 已有 `stock_flow.main_pct` | P0 | 1 | 1 | 0 |
| `super_pct` / `big_pct` / `small_pct` | 各档净占比 / ratio | 阈值 | 已有 `stock_flow.*_pct` | P0 | 1 | 1 | 0 |
| `main_net_3d` / `main_net_5d` / `main_net_10d` | N 日主力净流入 / 元 | 阈值、N 日窗 | 读侧现算 `sum(main_net,N)` | P1 | 1 | 1 | 0 |
| `net_inflow_days` | 连续净流入天数 / 天 | 阈值、N 日窗 | 读侧现算 | P1 | 1 | 1 | 0 |
| `mid_net` / `mid_pct` | 中单净额 / 占比 | 阈值 | 上游 ulist 无中单字段，未实测 | P2 | 0 | 0 | 0 |
| `north_net` | 北向净额 | 阈值 | 2024-08 起停发，**不做** | P2（不做） | 0 | 0 | 0 |
| `margin_balance` | 个股融资余额 | 阈值 | 现有 `margin_trade_daily` 只有市场级 | P2 | 0 | 0 | 0 |

> **为什么 `mid_net` 不硬造**：东财 `ulist` 的 `f62/f66/f72/f84` 是主力/超大/大/小四档，没有中单；用 `main - super - big - small` 反推中单不是守恒式（四档并非恒等于 0），会造出一个解释不了口径的字段。要做得先实测到源字段再立项。

### 3.4 估值与财务

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `pe_ttm` | 市盈率 TTM / 倍 | 阈值、区间 | 新建 `fact_valuation.pe_ttm` | P0 | 1 | 1 | 0 |
| `pb` | 市净率 / 倍 | 阈值、区间 | 新建 `fact_valuation.pb` | P0 | 1 | 1 | 0 |
| `total_cap` | 总市值 / 元 | 阈值、区间 | 新建 `fact_valuation.total_cap` | P0 | 1 | 1 | 0 |
| `float_cap` | 流通市值 / 元 | 阈值、区间 | 新建 `fact_valuation.float_cap` | P0 | 1 | 1 | 0 |
| `float_share` | 流通股本 / 股 | 阈值、区间 | 已有 `securities.float_shares` | P0 | 1 | 1 | 0 |
| `ps_ttm` | 市销率 TTM / 倍 | 阈值 | `fact_valuation.ps_ttm`，S6 起由财务回填 | P1 | 1 | 1 | 0 |
| `total_share` | 总股本 / 股 | 阈值 | `fact_finance.total_share` / 上游 F10 | P1 | 1 | 1 | 0 |
| `roe_ttm` | ROE TTM / ratio | 阈值 | 读侧按 4 个季度滚动算（`fact_finance.roe`） | P1 | 1 | 1 | 0 |
| `roe` | 报告期加权 ROE / ratio | 阈值 | 新建 `fact_finance.roe` | P1 | 1 | 1 | 0 |
| `revenue` | 营业收入 / 元 | 阈值、区间、同比 | 新建 `fact_finance.revenue` | P1 | 1 | 1 | 0 |
| `revenue_yoy` | 营收同比 / ratio | 阈值 | 新建 `fact_finance.revenue_yoy` | P1 | 1 | 1 | 0 |
| `net_profit` | 归母净利润 / 元 | 阈值、区间、同比 | 新建 `fact_finance.net_profit` | P1 | 1 | 1 | 0 |
| `profit_yoy` | 净利同比 / ratio | 阈值 | 新建 `fact_finance.profit_yoy` | P1 | 1 | 1 | 0 |
| `gross_margin` | 毛利率 / ratio | 阈值 | 新建 `fact_finance.gross_margin` | P1 | 1 | 1 | 0 |
| `net_margin` | 净利率 / ratio | 阈值 | 新建 `fact_finance.net_margin` | P1 | 1 | 1 | 0 |
| `debt_ratio` | 资产负债率 / ratio | 阈值 | 新建 `fact_finance.debt_ratio` | P1 | 1 | 1 | 0 |
| `ocf_ttm` | 经营现金流 TTM / 元 | 阈值 | 读侧由 4 季度滚算 | P1 | 1 | 1 | 0 |
| `eps` / `bps` | 每股收益 / 每股净资产 / 元 | 阈值 | 新建 `fact_finance.eps/bps` | P1 | 1 | 1 | 0 |
| `report_date` | 报告期 / 日期 | 区间 | 新建 `fact_finance.report_date` | P1 | 1 | 1 | 0 |
| `announce_date` | 公告日 / 日期 | 区间、时间窗 | 新建 `fact_finance.announce_date`（PIT 闸） | P1 | 1 | 1 | 0 |
| `pe_static` / `pe_forward` | 静态 / 动态市盈率 | 阈值 | 源未覆盖 | P2 | 0 | 0 | 0 |
| `dividend_yield` | 股息率 / ratio | 阈值 | 需分红数据，P2 随除权日历补 | P2 | 0 | 0 | 0 |
| `holder_count` | 股东户数 | 阈值、变化 | 无源 | P2 | 0 | 0 | 0 |
| `forecast_type` | 业绩预告类型 | 多选 | 无公告数据 | P2 | 0 | 0 | 0 |

> **为什么 `roe_ttm` 是读侧算、`roe` 是落库值**：上游财报给的是「报告期累计加权 ROE」（Q1/H1/Q3/FY），不是 TTM；TTM 必须按「最新 FY + 本期累计 − 去年同期累计」滚算，缺任一分量返回 null，不拿单季乘 4 冒充分母。字段名分开是为了让前端/agent 一眼看出口径，避免又一个同名不同口径事故。

### 3.5 龙虎榜

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `lhb_on_board` | 当日是否上榜 / bool | 布尔 | 已有 `lhb_record` | P1 | 1 | 1 | 1 |
| `lhb_net_amt` | 当日龙虎榜净买额 / 元 | 阈值、区间 | 已有 `lhb_record`（primary 记录聚合） | P1 | 1 | 1 | 0 |
| `lhb_buy_amt` / `lhb_sell_amt` | 当日买入 / 卖出额 / 元 | 阈值 | 已有 `lhb_record` | P1 | 1 | 1 | 0 |
| `lhb_inst_net` | 当日机构净额 / 元 | 阈值 | 已有 `lhb_stock_stat.inst_net_amt` | P1 | 1 | 1 | 0 |
| `lhb_north_net` | 当日北向净额 / 元 | 阈值 | 已有 `lhb_stock_stat.north_net_amt`（沪深股通席位口径） | P1 | 1 | 1 | 0 |
| `lhb_reason` | 上榜原因 / 枚举 | 多选、包含 | 已有 `lhb_record.reason` | P1 | 1 | 0 | 0 |
| `lhb_on_board_days_20` | 近 20 交易日上榜天数 / 天 | 阈值、N 日窗 | 读侧现算 | P1 | 1 | 1 | 0 |
| `lhb_net_amt_5d` / `lhb_net_amt_20d` | N 日累计净买额 / 元 | 阈值、N 日窗 | 读侧现算 | P1 | 1 | 1 | 0 |
| `lhb_inst_net_20d` | 20 日机构净额 / 元 | 阈值、N 日窗 | 读侧现算 | P1 | 1 | 1 | 0 |
| `lhb_top_buy_is_hot_money` | 买一是否游资席位 / bool | 布尔 | 读侧 join `lhb_stock_stat.top_buy_seat` + `lhb_seat_stats.grade` | P1 | 1 | 1 | 0 |
| `lhb_seat_grade` | 当日最强席位评级 / 枚举 | 多选、阈值 | 读侧 join `lhb_seat.alias` + `lhb_seat_stats.grade` | P1 | 1 | 1 | 1 |
| `lhb_seat_alias` | 席位别名 / 字符串 | 包含 | 已有 `lhb_seat_alias` | P2 | 1 | 0 | 0 |

> **聚合口径钉死**：窗口是「截至 `trade_date` 的 N 个交易日」（含当日）。先按 `(code, trade_date)` 去重成一行：`lhb_net_amt/buy/sell` 取 `lhb_record` 中 `is_primary=true` 的记录求和（同一票同日多条记录不丢、不重复）；`inst/north` 直接取 `lhb_stock_stat`（已是单日去重口径）。**某日全市场没有任何龙虎榜行 = 数据未采集，窗口标 gap；某日全市场有行但该票没有 = 该票当日 0**，两者不能混。
>
> **为什么不做 `lhb_on_board_days_20` 的物化表**：全市场每天上榜约 50–150 只，20 日窗口的原始行只有几千条，读侧一次 `GROUP BY code` 的成本远低于维护一张会漂移的派生表；等实测发现它是瓶颈再物化（P2 可选项）。

### 3.6 板块 / 行业 / 概念

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `board` | 上市板块 / 枚举 `main\|gem\|star\|bj` | 多选 | 已有：`trading_rules.board_of(code)`（代码前缀，稳定）；展示名由前端映射「主板/创业板/科创板/北交所」 | P0 | 1 | 0 | 1 |
| `industry` | 所属行业 / 枚举 | 多选 | 已有 `sector_member` + `sector_meta.kind='industry'`；主营行业选择复用 `relative_strength` 规则（所属 industry 板块中成分最多的那个） | P0 | 1 | 0 | 1 |
| `concept` | 所属概念 / 枚举 | 多选（任一命中） | 已有 `sector_member` + `sector_meta.kind='concept'` | P0 | 1 | 0 | 1 |
| `concept_count` | 概念数量 / 个 | 阈值、区间 | 读侧现算（`concept` 条数） | P0 | 1 | 1 | 0 |
| `in_dynamic_sector` | 是否属动态板块 / bool | 布尔 | 读侧现算（名称关键词，复用 `is_dynamic_board`） | P0 | 1 | 1 | 0 |
| `sector_change_pct_max` | 所属最强概念涨幅 / ratio | 阈值、区间 | 读侧 `sector_member_snapshot × sector_flow_daily` 取 max | P1 | 1 | 1 | 0 |
| `sector_main_net_max` | 所属最强概念主力净流入 / 元 | 阈值 | 同上 | P1 | 1 | 1 | 0 |
| `sector_zt_count_max` | 所属最强概念涨停家数 / 家 | 阈值 | 读侧 `zt_pool ∩ 成分` 现算 | P1 | 1 | 1 | 0 |
| `sector_crowd_max` | 所属最强概念拥挤度 / 倍数 | 阈值 | 已有 `sector_daily.crowd` | P1 | 1 | 1 | 0 |
| `sector_rank_pct_max` | 所属最强概念水位分位 / 0–1 | 阈值 | 已有 `sector_daily.rank_pct` | P1 | 1 | 1 | 0 |
| `sector_name` | 最强概念名称 / 字符串 | 包含 | 同上（展示用，不参与筛选） | P1 | 1 | 0 | 0 |
| `sector_count` | 所属板块总数 / 个 | 阈值 | 读侧现算 | P1 | 1 | 1 | 0 |
| `sector_change_rank_pct` | 所属板块涨幅全市场分位 / 0–1 | 排名 | 读侧现算 | P2 | 1 | 1 | 0 |
| `region` | 地域 / 枚举 | 多选 | 已有 `stock_theme.region` | P2 | 1 | 0 | 1 |

> **默认口径是概念**：`sector_*` 默认 `kind=concept`（问财示例都是「所属概念」）；要行业口径显式传 `sector_kind=industry`，不另造一套 `industry_*` 字段。**动态板块**（昨日涨停/高换手/连板这类每天重算的成分）默认参与，但字段返回 `dynamic=true` 标记，前端可过滤；`in_dynamic_sector` 用于「排除动态板块污染」。
>
> **历史归属用快照**：`trade_date` 回放时，成分取 `sector_member_snapshot` 中 `snapshot_date <= trade_date` 的最新一批，而不是当前 `sector_member`；没有快照的早期日期回落到当前名单并在 `missing` 标 `sector.membership_as_of_today`。这是防止「用今天的成分算历史概念涨幅」的未来函数。

### 3.7 属性 / 涨停 / 状态

| 字段 | 中文 / 单位 | 参数形态 | 来源 | P | Q | S | G |
|---|---|---|---|---|---|---|---|
| `name` | 股票简称 / 字符串 | 包含、不包含 | 已有 `securities.name`（S1 起存量行也刷新） | P0 | 1 | 0 | 0 |
| `is_st` | 是否 ST / bool | 布尔 | `dim_stock_status_history`（PIT）+ `securities.is_st` 兜底 | P0 | 1 | 1 | 1 |
| `list_days` | 上市天数 / 天 | 阈值、区间 | 读侧现算 `trade_date - securities.listed_date` | P0 | 1 | 1 | 0 |
| `is_suspended` | 是否停牌 / bool | 布尔 | 读侧现算：`trade_date` 无 `kline_daily` 行且 `securities.status='active'` | P0 | 1 | 1 | 1 |
| `is_limit_up` | 是否涨停 / bool | 布尔 | 优先 `zt_pool` 命中；否则按板块规则由 `change_pct` 判 | P0 | 1 | 1 | 1 |
| `is_limit_down` | 是否跌停 / bool | 布尔 | 优先 `dt_pool` 命中；否则按板块规则判 | P0 | 1 | 1 | 1 |
| `zt_stat` | 涨停统计（N 日 M 板）/ 字符串 | 包含 | 已有 `zt_pool.zt_stat` | P0 | 1 | 0 | 0 |
| `board_count` | 连板数 / 板 | 阈值、区间 | 已有 `zt_pool.limit_days` | P0 | 1 | 1 | 0 |
| `break_count` | 炸板次数 / 次 | 阈值 | 已有 `zb_pool.open_times` | P0 | 1 | 1 | 0 |
| `first_seal_time` | 首次封板时间 / 时刻 | 时间区、阈值 | 已有 `zt_pool.first_limit_time` | P0 | 1 | 1 | 0 |
| `last_seal_time` | 最后封板时间 / 时刻 | 时间区、阈值 | 已有 `zt_pool.last_limit_time` | P0 | 1 | 1 | 0 |
| `seal_amount` | 封单额 / 元 | 阈值 | 已有 `zt_pool.seal_amount` | P0 | 1 | 1 | 0 |
| `seal_ratio` | 封单比 / ratio | 阈值 | 已有 `zt_pool.seal_ratio` | P0 | 1 | 1 | 0 |
| `limit_up_days_20` | 近 20 交易日涨停次数 / 次 | 阈值、N 日窗 | 读侧现算：`zt_pool` 按 `code` 数 distinct `trade_date` | P1 | 1 | 1 | 0 |
| `status` | 证券状态 / 枚举 | 多选 | 已有 `securities.status`（active/delisted） | P1 | 1 | 0 | 1 |
| `listed_date` | 上市日 / 日期 | 区间 | 已有 `securities.listed_date` | P1 | 1 | 1 | 0 |
| `st_reason` | ST 原因 / 字符串 | 包含 | 无结构化来源 | P2 | 0 | 0 | 0 |
| `delist_date` | 退市日 / 日期 | 区间 | 无列，未建 | P2 | 0 | 0 | 0 |

> **`is_suspended` 是「推断」不是「事实」**：A 股没有全市场停牌状态源（[缺口分析](stock-screener-gap-analysis.md) A21）。实现用「当日无 bar + 非退市」推断，命中时 `missing` 标 `suspended.no_bar_today`，`expr` 里与 `is_limit_up=false` 同时出现时不能当「没涨停」。文档和前端文案必须写「疑似停牌」，不能写「停牌」。
>
> **ST 的 PIT 规则**：`trade_date` 落在 `dim_stock_status_history` 区间内用历史值；区间表没有覆盖该日（部署前历史、或未观测到）时回落 `securities.is_st`（当前值）并标 `st.history_unknown`。**不把当前 ST 状态套到全部历史**——这正是验收 §8.4 要抓的错。

### 3.8 派生表达式与算子（DSL 层，不是字段）

字段目录只声明「函数能作用在哪些字段上」；函数本身在 DSL：

| 函数 | 语义 | 返回 | 需要的 bar 数 | 阶段 |
|---|---|---|---|---|
| `ma(x,N)` | 含当日 N 根简单均值 | 数值 / null | N | P1 |
| `avg(x,N)` | 同 `ma`（保留 v2 名称，避免两套语义） | 数值 / null | N | P1 |
| `max(x,N)` / `min(x,N)` | N 根极值 | 数值 / null | N | P1 |
| `std(x,N)` | N 根**总体**标准差（ddof=0） | 数值 / null | N | P1 |
| `sum(x,N)` | N 根求和 | 数值 / null | N | P1 |
| `change(x,N)` | `x(t)/x(t-N)-1` | ratio / null | N+1 | P1 |
| `rank_pct(x)` | 当日全市场分位 0–1（null 不参与） | ratio / null | 1 | P1 |
| `rank_pct_in(x, industry)` | 按所属一级行业分组的分位 | ratio / null | 1 | P2 |
| `abs/round` 等 | 不开放 | — | — | 不做 |

算子：`=` `!=` `>` `>=` `<` `<=` `in` `not_in` `between` `contains`。`contains` 只对 `string`；`in/not_in` 只对 `enum`/`bool`/`int`；`between` 只对数值/日期/时刻。

> **为什么 `avg` 不另立语义**：v2 同时写了 `ma` 和 `avg`，但两者在选股语境下都是「N 根简单均值」。保留两个名字但映射同一实现，避免「ma 含当日、avg 不含当日」这种没人能记住的差异。真要加权均线以后另立 `wma`，不偷偷改 `avg`。

### 3.9 阶段划分与「为什么不更早做」

| 阶段 | 字段/能力 | 理由 |
|---|---|---|
| **P0** | 行情 OHLC/涨跌/量额/换手/振幅/跳空/量比；资金四档；PE/PB/市值/流通股本；板块/行业/概念/概念数/动态板块；ST/上市天数/停牌推断/涨跌停/涨停身份；`screen.query/explain/fields` 的阈值+区间+多选+包含；`change_pct_3d/5d` | 全部来自**已有表 + 两张新 P0 表**，不动上游财务/复权；覆盖问财最常用入口，且能立刻跑通一句话链路 |
| **P1** | 财务 16 项；复权因子/除权日历；通用 N 日表达式与均线/箱体；板块→个股联查 7 项；龙虎榜单日 + N 日聚合 13 项；`rank_pct` | 依赖**新采集器 + PIT 语义**，是「能筛但筛得不对」与「筛得对」的分界；财务/复权/板块/龙虎榜各自独立可并行 |
| **P2** | MACD/KDJ/RSI/BOLL/连涨/新高低（部分 P1）；筹码、委比、中单、北向、股东/机构、两融、事件（解禁/增减持/高送转/定增/评级/风险）、行业中性化、保存模板、回测 | 要么**无可靠数据源**（北向停发、筹码需逐笔、事件需公告），要么**成本/收益比低**（技术指标可后补），要么**依赖 P0/P1 稳定后再做**（保存/回测）。先不做，避免用假数据填目录 |

**不做/不作为引擎字段**：`stock.profile`（已有 `stock_get` 聚合）、`data.health`（已有管理端数据健康）、分钟级扫描（v2 非目标）、新闻情绪（资讯侧职责）、`screen.ask`（删除）。

---

## 3A. agent 引导：让 agent 会用选股 MCP 工具

> owner 追加口径：选股引擎不只服务前端，也服务 agent 自己的研究/交易决策。链路 B（agent 直接调 MCP）与链路 A（前端一句话）是同一引擎的两条访问路径，不能只做 A。

### 3A.1 两条链路

| 链路 | 谁发起 | 是否走事件 | 结果去哪 | 章节 |
|---|---|---|---|---|
| **A. 前端一句话选股** | 前端用户 | 是：`human.screen_request` → agent → `agent.screen_result` | 前端条件区 + 个股列表 | §6 |
| **B. agent 自主选股** | agent（研究/复盘/盘中决策） | 否 | agent 自己的 `note` / `plan` / `candidate` / 下单理由；不写 `screen_request` | 本节 |

链路 B 的典型流程：agent 被唤醒（或自己排的 `schedule.research`）→ 想验证「今天有没有放量突破的票」→ 先调 `screen_fields` 确认字段名与参数 → 组装 `screen_query` → 拿到 `items[]` → 写笔记/计划或直接进入交易决策。**不需要** `screen_request` 表、不需要 `human.screen_request`、不需要回调前端；它和前端链路共用同一份查询引擎与字段目录。

### 3A.2 工具 description / schema 必须自解释

工具描述本身就是 prompt（每轮随请求重发，见 [tool-descriptions](../tool-descriptions.md)）。`screen_*` 四个工具的描述要写到「agent 只看描述 + JSON Schema 就能构造出一次合法调用」：

| 工具 | 描述必须包含 | Schema 约束 |
|---|---|---|
| `screen_fields` | 「选股字段目录的唯一事实来源；先查它，不要猜字段名；`phase=P2` / `available=false` 不要用；返回每项的 `ops/params/unit`」 | `category?`、`phase?` 枚举 `P0/P1/P2` |
| `screen_query` | 「全市场结构化选股；先 `screen_fields` 拿字段名；`where` 支持 and/or/not、阈值/区间/多选/包含；字段对字段用 `expr` 当右值（`{"field":"close","op":">=","expr":"ma5"}`，`value` 为右值系数），`box_days_*` 可带 `amp_cap`；比例字段用小数（0.05=5%）；空值不命中、会在 `missing` 标出」 | `query` 对象；`op` 枚举；`limit` 1..200；`window` 1..250；`field` 为 string（不枚举，指向 `screen_fields`） |
| `screen_explain` | 「查为什么没筛出来：每条条件通过数、`near_miss`、可放宽建议」 | 同 `screen_query` |
| `screen_result_submit` | 「链路 A 专用：把一句话解析成结构化条件回传；不要用聊天正文回复；`status=rejected` 必须给 `unparsed`」 | `request_id`、`status` 枚举、`query?`、`conditions[]`、`unparsed[]`、`confidence?`、`note?` |

写法要求：

- **描述只放稳定信息**：调用顺序（先 `screen_fields` 再 `screen_query`）、单位、空值/错误语义、返回形状。**不放大段字段清单、不放弃用短语表**——它们会变，且让每轮工具描述变长。
- **Schema 里给枚举/边界**：`op` 的 enum、`limit` 的 min/max、`window` 的 min/max；`field` 保持 string 并在描述里指向 `screen_fields`（字段数会随 P1/P2 增长，枚举写死一定漂移）。
- **两个 worked example**：一个阈值（`volume_ratio >= 2`）、一个派生（`volume / avg(volume,20) >= 2.5`），让 agent 照猫画虎。
- 描述控制在七段模板的「功能 → 何时用 → 参数边界 → 返回形状 → 失败后动作」内，约 150–250 字；长表放 skill。

### 3A.3 「自然语言策略短语 → 指标条件」翻译表（放 skill）

这张表不要求 agent 死记，而是给它「先查字段、再按模式拼」的范例；每行都对应字段目录里的真实字段（错字段名在 S3 测试里会红）。

| 短语 | 阶段 | 结构化条件 | 口径/坑 |
|---|---|---|---|
| 量比大于2、涨幅小于5%、非ST、主板 | P0 | `volume_ratio >= 2` **且** `change_pct_1d < 0.05` **且** `is_st = false` **且** `board in ["main"]` | 最小可用示例；量比是 multiple，涨幅是 ratio |
| 放量突破箱体上沿 | P1 | `volume_ratio >= 2` **且** `close > box_high_20` | `box_high_20` 是**前 20 根不含当日**的最高价；量比是 multiple（2 = 2 倍），不是 20% |
| 缩量回踩 MA5 | P1 | `close_to_ma5_pct between [-0.02, 0.02]` **且** `volume <= avg(volume,5)*0.6` | 回踩用「收盘偏离 MA5」的 ratio；缩量是相对 5 日均量 |
| 主力共振 | P1 | `main_net_3d > 0` **且** `volume_ratio > 1.5` **且** `change_pct_1d between [0.01, 0.05]` **且** `sector_main_net_max > 0` | `main_net_3d` 是 P1；`sector_main_net_max` 默认概念口径 |
| 财务成长 | P1 | `pe_ttm > 0` **且** `pe_ttm < 30` **且** `roe_ttm > 0.15` **且** `revenue_yoy > 0.2` **且** `profit_yoy > 0.2` **且** `is_st = false` | **PE 为负（亏损）时不能过「PE<30」**，低估值必须显式加 `pe_ttm>0`；ratio 用小数 |
| 非 ST 主板次新 | P0 | `is_st = false` **且** `board in ["main"]` **且** `list_days >= 60` | `board` 是 `main/gem/star/bj`；次新用上市天数 |
| 近 20 日涨停过 | P1 | `limit_up_days_20 >= 1` | P1 字段；窗口按交易日 |
| 龙虎榜机构进场 | P1 | `lhb_inst_net_20d > 0` **且** `lhb_on_board_days_20 >= 1` | P1；多记录已按日去重 |
| 所属概念弱于 2% | P1 | `sector_change_pct_max < 0.02` | P1；默认概念，动态板块带 `dynamic=true` 标记 |
| 高送转 / 解禁 / 减持 / 北向持股 | P2 不做 | 暂无字段 | **不要猜**：链路 A 进 `unparsed`，链路 B 明确告诉用户「数据未接入」；P2 再立项 |
| 最近很猛的票 | — | 无法结构化 | 不猜；要求补充「窗口 + 指标 + 阈值」（如「近 5 日涨幅 > 10%」） |

使用纪律：

1. 先 `screen_fields`（一轮一次可复用），确认 `name/ops/params/unit/phase/available`。
2. 百分比一律 ratio 小数；量比/PE/拥挤度用 multiple。
3. 数值字段可能为负（PE、净利、增速）；写「低估值/正增长」时显式加 `>0`。
4. 条件不要超过 8 条；`limit` 默认 50，别一次拉 5000 只。
5. 空结果用 `screen_explain` 看 `near_miss`，按建议放宽一条再试，不要盲改单位。

### 3A.4 引导放哪里：skill / tool description / system_prompt

| 载体 | 放什么 | 不放什么 | 为什么 |
|---|---|---|---|
| **工具 description** | 每个工具的调用顺序、参数边界、单位、错误码、返回形状 | 字段全表、短语翻译大表 | 描述每轮重发；只放稳定且短的内容 |
| **skill reference `references/tools-screen.md`** | 本节的短语表、worked examples、自纠流程、字段族总览 | 具体字段的实时 `available`/最新 phase | skill 是构建期从 `docs/mcp-tools.md` 现切（`skill_package._TOOL_REF_PLAN`），可版本化、可整包更新；单份 ≤10KB |
| **`SKILL.md` 正文** | 一行路由（「选股 → `references/tools-screen.md`」） | 字段清单、长示例 | 正文每次加载都进上下文，必须瘦 |
| **system_prompt** | 只放**不变**的身份/角色描述 | 字段目录、短语表、动态策略 | system_prompt 会话首次注入、被缓存；字段/phase 会变，写进去就漂移；项目已有 [wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md) 与 [prompt-management](../prompt-management.md) 的分层结论 |
| **事件级 prompt** | `human.screen_request` 的固定指令（链路 A） | 通用选股知识 | 由 `agent/listener/prompt.py` 按事件类型动态插入，不是 system_prompt；只在该事件出现时生效 |
| **运行时数据** | `screen_fields` 的返回（字段/阶段/可用性） | —— | 唯一实时事实来源；skill 只教「怎么查、怎么拼」，不缓存字段表 |

**落地方式（S3）**：

1. `docs/mcp-tools.md` 新增 `## 三之八、选股（screen）` 一节：4 个工具的参数/返回/边界 + 本文 §3A.2 的写法要求 + §3A.3 的短语表（P0 行先上，P1 行随 S8/S9/S10 落地字段后追加）。
2. `backend/app/identity/application/skill_package.py` 的 `_TOOL_REF_PLAN` 增加 `("tools-screen.md", "选股工具", "字段目录、短语→条件、自纠；先 screen_fields", ("三之八、选股（screen）",))`，构建期自动切出 `references/tools-screen.md` 并进 `tools-index.md` 路由。
3. `backend/app/agent/api/SKILL.md` 正文只加一行路由（可选；`tools-index.md` 已能路由）。
4. 测试：`references/tools-screen.md` ≤ `REFERENCE_SIZE_BUDGET`；短语表里出现的字段名全部存在于 `FIELD_SPECS`；`SKILL.md`/system prompt 不含字段清单（grep 断言）。

> **为什么不用 system_prompt 放短语表**：system_prompt 是「不变的角色描述」，字段目录随 P0→P1→P2 增长、`available` 随采集变化；写死会造成两种事故——字段改名后 agent 一直用旧名（工具报 `screen.invalid_field`），或新字段上线但 agent 不知道（能力白做）。skill 是版本化文件，改一次全量 agent 下次同步；字段实时性交给 `screen_fields`，各司其职。

### 3A.5 agent 自纠流程（skill 里也写一份）

1. 短语 → `screen_fields` → 组装 `query` → `screen_query`。
2. 422（`screen.invalid_field` / `screen.invalid_op` / `screen.type_mismatch`）→ 按 `detail.expected` 改一次；仍失败：链路 A 回 `rejected` + `unparsed`，链路 B 把缺口写进 `gap`/笔记。
3. 空结果 → `screen_explain` 看 `per_condition` 与 `near_miss` → 只放宽一条；不要把 ratio 当百分数、不要把 `between` 写成两个字段。
4. 结果 → 链路 A 用 `screen_result_submit`；链路 B 写 `note`/`plan`/候选池，不写 `screen_request`。

### 3A.6 验收（按切片）

- **S3（P0）**：只看 `screen_query` 的 description + schema，能写出「量比≥2、涨幅<5%、非ST、主板」的合法调用（人工 review + 一条 golden 请求）。
- **S3（P0）**：`references/tools-screen.md` 至少含 §3A.3 中 `P0` 的两条短语（量比组合、非ST主板次新）；每条字段名都在 `FIELD_SPECS` 中（pytest 断言）；P1 短语行在 S8/S9/S10 落地对应字段后追加，追加时跑同一断言。
- **S3（P0）**：`SKILL.md` 与 system_prompt 不含字段清单/短语表（grep 测试）；链路 B 用 P0 短语「量比大于2、涨幅小于5%、非ST、主板」筛出结果并复算量比/涨幅。
- **S8（P1）**：追加箱体/均线/N 日资金短语后，链路 B 按「放量突破箱体上沿」筛出结果，随机抽 1 只复算 `volume_ratio`/`close > box_high_20` 成立。
- **S9/S10（P1）**：追加板块/龙虎榜短语后，链路 B 按「所属概念弱于2%」「龙虎榜机构进场」各跑一次，抽 1 只复算。
- **链路 A（S4/S5）**：同一句短语经 agent 回调后，`conditions[]` 与 §3A.3 的映射一致。

---

## 4. 数据底座设计（P0 + P1）

### 4.1 `fact_valuation`（P0，日频估值/量比/市值）

```sql
CREATE TABLE fact_valuation (
    code            text          NOT NULL,
    trade_date      date          NOT NULL,
    pe_ttm          numeric(12,4) NULL,   -- 倍；亏损可为负，不填 0
    pb              numeric(12,4) NULL,
    ps_ttm          numeric(12,4) NULL,   -- P1 起由 fact_finance 回填/现算
    volume_ratio    numeric(12,4) NULL,   -- 量比，multiple（2.0 = 2 倍）
    total_cap       numeric(18,2) NULL,   -- 元
    float_cap       numeric(18,2) NULL,   -- 元
    source          text          NOT NULL DEFAULT 'eastmoney',
    as_of           timestamptz   NOT NULL,
    ingested_at     timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (code, trade_date)
);
CREATE INDEX ix_fact_valuation_date
    ON fact_valuation (trade_date)
    INCLUDE (pe_ttm, pb, volume_ratio, total_cap, float_cap);
```

**为什么单独一张表、不塞 `kline_daily` / `stock_flow`**：估值来自东财 `ulist` 的另一条采集链路，只有「当前时点」值；`kline_daily` 是 OHLC 事实，`stock_flow` 是资金流事实，三者的采集时点/失败模式/回补能力都不同。混表会让「OHLC 有、估值没采到」变成整行缺，且未来财务回填 PE 时无法区分源值与派生值。

**采集器**：`SyncValuation`（`marketdata/application/sync_valuation.py`，S2 建）。

| 项 | 方案 |
|---|---|
| 源 | 东财 `ulist.np/get`，字段 `f9`(PE TTM) / `f23`(PB) / `f10`(量比) / `f20`(总市值) / `f21`(流通市值) / `f2`(现价, 仅校验) / `f12`(代码) / `f13`(市场) |
| 批量 | 每批 100 只（`secids=1.600000,0.000001,...`），全市场约 56 批；复用现有 `eastmoney.py` 的 ulist 批量与源限速，不新开一套 httpx |
| 频率 | 交易日 15:18（收盘后、15:20 `stock_flow` 前；避免与 15:15 全量 sweep 挤在同一分钟） |
| universe | 当日 `kline_daily` 的代码集；首次/库空时取 `securities.status='active'` |
| 幂等 | `INSERT ... ON CONFLICT (code, trade_date) DO UPDATE SET x = COALESCE(fact_valuation.x, excluded.x)`；同日重跑只补 NULL，已有非空值不覆盖（**顺序必须是旧值在前**，写成 `COALESCE(excluded.x, x)` 会用新值覆盖，与「只补 NULL」矛盾） |
| 失败 | 单批失败重试 3 次（5s/30s/2min）；仍失败写 `market_data_gap`（`data_point='valuation'`，`error_type='batch_failed'`），`ingested_at` 不更新，`gap` 报告「缺 N 只」 |
| 回填 | **只能从上线日向前攒**（ulist 只有当日值）。历史 PE/PB 在 S6 后用 `close × 总股本 ÷ TTM 净利` 重算（`source='derived_finance'`），算不出的留 NULL + gap，不伪造 |
| 数据健康 | 新 `TableSpec`：工作日 15:20 后最新 `trade_date` 应为当日；覆盖率 < 95% → `warn`，< 80% → `fail` |

> **为什么是 `ulist` 不是 `clist`**：`clist` 的 `f9/f23/f10` 在列表口径上不稳定（缺口分析 P0-2 也标注需实测），而 `stock_get.extras` 已验证 `ulist` 能拿到这些字段；批量 100 只/次是可接受的日频成本。**落地前先跑一次 56 批实测**（S2 第 0 步），字段为空则退回 `clist` 并记录实测结论。

### 4.2 `securities` 维度刷新（P0）

**现状**：`sync_security_master` 对已存在行只更新 `float_shares`、补 NULL `listed_date`（`backend/app/marketdata/infrastructure/sync_repository.py:4164-4213`，update 分支在 `:4191-4213`）；`name/market/board/is_st` 只在首次 INSERT 写，改名/ST/板块调整永远不生效。

**改法**（只改 update 分支，不新增表）：

1. 已存在行比较并更新 `name / name_pinyin / name_initials / market / board / is_st`；用 `UPDATE ... WHERE code=:code AND (col IS DISTINCT FROM :col OR ...)` 只写真正变化的行，批内 `executemany`。
2. `name` 变化时同步重算拼音（复用 `pinyin_of`），避免搜索索引失真。
3. 不覆盖 `status`、不覆盖已有非空 `listed_date`（保留 item 193 口径）。
4. `float_shares` 继续只在上游有值时写；**S1 顺手把该任务从周更改成日更**（15:05 全量 sweep 本来就每天跑池子，不新增上游请求），`float_shares_as_of` 随之每天准确——这修掉「历史回放用最新股本快照」的一阶偏差（文档保留二阶说明）。
5. 返回 `changed_name/changed_market/changed_board/changed_st/skipped` 计数进 `ToolResult.fact`，供审计与数据健康。

**频率**：

| 任务 | 时间 | universe | 目的 |
|---|---|---|---|
| `security-status` | 交易日 08:30 | 东财 `clist` 的 `fs=m:0+f:4,m:1+f:4`（风险警示板，约 100–200 只） | 开盘前把 `is_st` 翻正；ST 变更当天生效 |
| `security-master` | 交易日 15:05（与三池同刻，落地建议排 15:06 错峰） | 全市场 `clist` 分页（约 59 页 ×100） | 名称/市场/板块/ST/上市日/流通股本全量刷新；替代原周更 `float-shares` |

> **为什么只改 update 分支就够、但仍要两次调度**：只补写存量行不改调度，ST 变更仍只在每周一次的全量 sweep 才生效，盘中/盘前排除 ST 会漏。**v2 写的是两次全量 upsert，这里收窄为「08:30 ST-only + 15:05 全量」**：盘前只需要 ST 状态正确，名称/板块变更不需要在开盘前生效；代价从每天 2×59 次请求降到 1×59 + 一次小请求。若 owner 要求盘前名称也最新，改成两次全量即可，采集器不变。
>
> **ST-only 的安全规则**：请求失败或返回被截断时，**只把命中的票置 true，不批量把未命中的票置 false**；只有列表完整（`tc` 与返回条数一致）时，才对「库里已是 `is_st=true` 且本次未出现」的票置 false。否则一次上游失败会把全市场 ST 洗成非 ST，选股结果静默漏排——这是比漏更新更严重的错。
>
> **S1 第 0 步先实测** `clist` 的 `fs=m:0+f:4,m:1+f:4` 是否真能只返回风险警示板；不可用就退回全量 sweep，**不拿名字前缀猜全市场 ST**。

### 4.3 `dim_stock_status_history`（P0，历史 ST 区间）

```sql
CREATE TABLE dim_stock_status_history (
    code         text        NOT NULL,
    start_date   date        NOT NULL,
    end_date     date        NULL,      -- NULL = 仍在生效
    is_st        boolean     NOT NULL,
    name         text        NOT NULL,
    source       text        NOT NULL,  -- observed / bootstrap / manual
    observed_at  timestamptz NOT NULL,
    ingested_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (code, start_date),
    CHECK (end_date IS NULL OR end_date >= start_date)
);
-- 每只票最多一个开放区间：写入侧保证先关旧再开新
CREATE UNIQUE INDEX ux_status_history_open
    ON dim_stock_status_history (code) WHERE end_date IS NULL;
CREATE INDEX ix_status_history_code_range
    ON dim_stock_status_history (code, start_date, end_date);
```

**写入规则**（`SyncStockStatusHistory`，S1）：

- 每次 `security-status` / `security-master` 拿到 `(name, is_st)` 后，与当前开放区间比较；**名称或 ST 任一变化**：把旧区间 `end_date = 上一交易日`（交易日历回溯，不是 `-1 day`），插入新区间 `start_date = 本次 trade_date`。`is_st` 未变、仅改名也开新区间，因为 `name` 过滤也要 PIT 正确。
- 首次运行：对每只 active 票插入一条**从首次观测日**（部署日）开始的开放区间，`source='bootstrap'`；**不把当前 ST 状态回溯到上市日**。重复观测同一状态不新增行（`(code, start_date)` 幂等）。
- 历史区间补录：`backend/scripts/backfill_st_history.py --file <csv>`（`code,start_date,end_date,is_st,name,source`），默认 dry-run；用于人工从公告/交易所名录补关键区间，`source='manual'`。
- 查询：`LEFT JOIN ... ON h.code = d.code AND :trade_date BETWEEN h.start_date AND COALESCE(h.end_date, DATE '9999-12-31')`；无行时回落 `securities.is_st` + `missing=['st.history_unknown']`。
- **验收 §8.4 的落点**：测试直接插一条历史区间（例如某票 2026-08-01~2026-10-31 `is_st=true`），查 `trade_date=2026-09-15` 必须排除；这条不依赖真实历史数据源。

> **为什么有开放区间唯一索引**：点对点查询最怕同一票同一天命中两行，`is_st` 一个 true 一个 false；唯一开放索引 + 写入侧先关后开是最便宜的防重。不用 `EXCLUDE USING gist`，避免引入 `btree_gist` 扩展依赖。

### 4.4 `fact_finance`（P1，财务事实 + PIT）

```sql
CREATE TABLE fact_finance (
    code            text          NOT NULL,
    report_date     date          NOT NULL,   -- 报告期
    announce_date   date          NOT NULL,   -- 公告日（PIT 闸；无公告日不入库）
    report_type     text          NOT NULL,   -- Q1 / H1 / Q3 / FY
    roe             numeric(7,4)  NULL,       -- 报告期加权 ROE，ratio
    revenue         numeric(18,2) NULL,       -- 元
    revenue_yoy     numeric(9,4)  NULL,       -- ratio
    net_profit      numeric(18,2) NULL,       -- 归母净利润，元
    profit_yoy      numeric(9,4)  NULL,       -- ratio
    gross_margin    numeric(7,4)  NULL,
    net_margin      numeric(7,4)  NULL,
    debt_ratio      numeric(7,4)  NULL,
    ocf             numeric(18,2) NULL,       -- 报告期经营现金流，元
    eps             numeric(10,4) NULL,
    bps             numeric(10,4) NULL,
    total_share     bigint        NULL,       -- 股
    source          text          NOT NULL,
    as_of           timestamptz   NOT NULL,
    ingested_at     timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (code, report_date, announce_date)
);
CREATE INDEX ix_fact_finance_code_ann
    ON fact_finance (code, announce_date DESC, report_date DESC);
CREATE INDEX ix_fact_finance_report ON fact_finance (report_date);
```

**为什么 PK 带 `announce_date`**：同一报告期会有更正/重述，后发公告不能改历史回放的可见值。查询取 `announce_date <= trade_date` 中 `report_date DESC, announce_date DESC` 的第一条，得到「当时能看到的最新一版」。如果只用 `(code, report_date)` + 覆盖写，回测会拿到未来才更正的数字。

| 项 | 方案 |
|---|---|
| 主源 | 东财 datacenter `RPT_LICO_FN_CPD`（业绩报表，按 `REPORTDATE` 全市场、pageSize 500）。字段名以实测为准，预期含 `SECURITY_CODE / REPORTDATE / NOTICE_DATE / TOTAL_OPERATE_INCOME / PARENT_NETPROFIT / WEIGHTAVG_ROE / BASIC_EPS / YSTZ / SJLTZ / XSMLL / XSJLL / ZCFZL / MGJYXJJE` |
| 兜底 | 单票 F10 `RPT_F10_FINANCE_MAINFINADATA`（`columns=ALL&filter=(SECUCODE="600000.SH")`），补主源缺失的毛利率/净利率/负债率/每股经营现金流；8 并发 + 200ms 间隔 |
| 频率 | 报告季（1/4/7/8/10 月）每日 20:30 增量；非报告季每周三 20:30 刷新最近 4 个季度 |
| 幂等 | `(code, report_date, announce_date)` 冲突即更新数值列；不覆盖 `announce_date` 更晚的行 |
| 回填 | `backfill_finance --quarters 8`，按报告期逐季拉全市场；默认 dry-run，写前计数 |
| 校验 | 入库前 `revenue_yoy`/`profit_yoy` 若源给百分数先 ÷100；`report_type` 由 `report_date` 月份推导；缺 `NOTICE_DATE` 的行跳过并计数（不入库假公告日） |
| TTM 公式 | Q1: `FY_prev + Q1_cur - Q1_prev`；H1: `FY_prev + H1_cur - H1_prev`；Q3: `FY_prev + Q3_cur - Q3_prev`；FY: `FY_cur`。任一分量缺 → null |
| 数据健康 | 报告季结束后 45 天覆盖率 < 60% → `warn`；无任何行 → `fail` |

> **为什么先做 `RPT_LICO_FN_CPD` 而不是逐只 F10**：前者一次按报告期拉全市场（十几页），后者 5500 次请求/季；先全市场、再用 F10 补字段，是成本最低且可回填的组合。**S6 第 0 步是端点 spike**：把字段实测结果写进 `docs/data-source-inventory.md`，字段对不上就不进采集器，不用猜的字段名。

### 4.5 `fact_adj_factor` + `dim_corporate_action`（P1，复权）

```sql
CREATE TABLE fact_adj_factor (
    code            text           NOT NULL,
    effective_date  date           NOT NULL,  -- 因子生效日（首个可得 bar 或除权日）
    factor          numeric(20,10) NOT NULL,  -- 后复权累计因子 = hfq_close / close_raw
    close_raw       numeric(10,3)  NOT NULL,
    close_hfq       numeric(12,3)  NOT NULL,
    source          text           NOT NULL DEFAULT 'eastmoney',
    ingested_at     timestamptz    NOT NULL DEFAULT now(),
    PRIMARY KEY (code, effective_date),
    CHECK (factor > 0)
);

CREATE TABLE dim_corporate_action (
    code             text          NOT NULL,
    ex_date          date          NOT NULL,
    kind             text          NOT NULL,   -- dividend / split / rights / other
    cash_per_share   numeric(12,6) NULL,       -- 每股派现（元）
    share_ratio      numeric(12,6) NULL,       -- 每股送转（股）
    announce_date    date          NULL,
    source           text          NOT NULL,
    ingested_at      timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (code, ex_date, kind)
);
```

**为什么用「后复权累计因子」而不是直接写 `adj_close`**：前复权价每次分红送转都会把**全部历史**重算，今天写进 `adj_close` 的值明天就可能变成另一个数，不可审计；后复权序列只向前增长，历史不变。`fact_adj_factor` 存的是**阶梯函数**：`factor(t)` 取 `effective_date <= t` 的最近一行，只在「首个可得 bar」和「除权日」各写一行，不按 bar 存。引擎读侧按查询锚点算：
`qfq_close(t, anchor) = close_raw(t) × factor(t) ÷ factor(anchor)`。
这样 S7 只需回填一份稳定因子，`adj_close` 的 NULL 问题从「写一条会变的派生列」变成「读侧可复算」，也避免为每只票维护两套价格。

| 项 | 方案 |
|---|---|
| 因子源 | 东财 `kline/get` 同时取 `fqt=0`（不复权）与 `fqt=2`（后复权）的同一窗口，逐 bar `factor = hfq_close / close_raw`；两值 ≤ 0 的行跳过（退化行，如老票负前复权） |
| 日常增量 | 交易日 16:10，只对「当日发生除权」的票追加新因子行；无除权不写。首次回填时为每只票写一条 `effective_date=首个可得 bar` 的基线行 |
| 全量回填 | `backfill_adj_factor --years 10`：逐票两次请求（约 5500×2），8 并发，预计 20–40 分钟；默认 dry-run，写前备份 |
| 除权日历源 | 东财 datacenter `RPT_SHAREBONUS_DET`（分红送转），按 `EX_DIVIDEND_DATE` 落 `dim_corporate_action`；字段名 S7 spike 实测 |
| 频率 / 回补 | 交易日 16:15 增量；`backfill_adj_factor --years 10` 同时拉除权日历，回填窗口与因子一致；`(code, ex_date, kind)` 幂等 |
| 幂等 | 因子 `(code, effective_date)` 冲突更新；除权 `(code, ex_date, kind)` 冲突更新 |
| 校验 | 因子跳变日应能在 `dim_corporate_action` 找到同日 `ex_date`；同一 code 的 `effective_date` 必须递增、`factor` 序列在除权日只升不降（送转/派现），异常 → 数据健康 `warn` |
| 与 `kline_daily.adj_*` 的关系 | **不写 `adj_*`**（保留空列，不制造第二份会漂移的派生值）；`kline_get(adjust=qfq)` 现有链路不动，引擎自己的 `adj_close` 字段按上面的公式现算 |

> **新表统一带 `source / as_of / ingested_at`**（混源与回填写入可追）；旧表字段口径不改——`sector_flow_daily.source` 虽然已存在，但本次不改它的写入语义，避免顺手动到上游口径。

### 4.6 分区、索引与迁移拆分

**分区决策：全部不分区。** 本项目当前没有分区表（[data-model](../data-model.md) 用复合主键 + `trade_date` 索引承载时序大表），新表规模也远没到需要分区的量级：

| 表 | 预估规模 | 分区 | 依据 |
|---|---|---|---|
| `fact_valuation` | ~5500 行/日 ≈ 140 万行/年 | 不分区 | 单表 + `(trade_date)` INCLUDE 索引；按日清理/归档是 P2 才需要 |
| `dim_stock_status_history` | 万级（变更事件） | 不分区 | 事件级小表 |
| `fact_finance` | ~5500 × 4 季 ≈ 2.2 万行/年 | 不分区 | 季度小表 |
| `fact_adj_factor` | 5500 基线 + 除权事件（千级/年） | 不分区 | 阶梯函数，非日频 |
| `dim_corporate_action` | 千级/年 | 不分区 | 事件小表 |
| `screen_request` | 与用户点击量同阶 | 不分区 | 量小；按 `created_at` 归档/清理放 P2 |

> **为什么现在不分区**：分区会带来「跨分区查询、迁移、备份、`alembic` 支持」的额外复杂度；当前数据量下单表索引足够。等 `fact_valuation` 超过数千万行或出现按年归档需求再评估，不在 P0/P1 预支复杂度。

新表之外，P1 的板块/龙虎榜联查会碰现有表；缺的索引补在对应切片，不提前建：

| 表 | 索引 | 切片 | 为什么 |
|---|---|---|---|
| `sector_member` | `(code)` | S9 | 现在 PK 是 `(board_code, code)`，按股票反查板块要全表扫 |
| `sector_flow_daily` | `(trade_date)` | S9 | 按日取全市场板块资金流；PK 是 `(board_code, trade_date)` |
| `sector_daily` | `(trade_date)` | S9 | 按日取水位/分位 |
| `lhb_record` | `(code, trade_date)` | S10 | 现在 PK 是 `(trade_date, trade_id)`，按股票取窗口要扫 |
| `lhb_stock_stat` | 已有 `(trade_date, code)` PK 反查不足 | S10 | 若按 code 窗口查询则补 `(code, trade_date)` |
| `fact_finance` | 见 §4.4 | S6 | PIT 查询 |
| `fact_valuation` | 见 §4.1 | S2 | 全市场截面 |

**迁移拆分**（每片一个迁移，id ≤32 字符；落地时以当时 `alembic heads` 为 `down_revision`，不并行抢同一 head）：

| 切片 | 建议 revision id | 长度 | 内容 |
|---|---|---|---|
| S1 | `20261278_sec_refresh01` | 20 | `dim_stock_status_history` + `securities` 刷新无需改列 |
| S2 | `20261279_fact_valuation` | 24 | `fact_valuation` + 2 个索引 |
| S4 | `20261280_screen_request` | 24 | `screen_request` + 3 个索引 |
| S6 | `20261281_finance_fact` | 21 | `fact_finance` + 2 个索引 |
| S7 | `20261282_adj_factor` | 21 | `fact_adj_factor` + `dim_corporate_action` |
| S9/S10 | `20261283_screen_join_idx` | 27 | 板块/龙虎榜联查索引 |
| P2 | `20261284_screen_saved` | 22 | 保存模板（若做） |

> `alembic_version.version_num` 是 `varchar(32)`，id 超 32 会 `value too long`（[changelog](../changelog.md) 有过一次 34 字符事故）。上表长度已按 32 留余量；落地时不得改历史迁移，只追加。

### 4.7 采集调度汇总

| 任务 | 时间（交易日） | 表 | 频率 | 回补 |
|---|---|---|---|---|
| `security-status` | 08:30 | `securities.is_st` / `dim_stock_status_history` | 日 | 无（从上线日观测） |
| `security-master` | 15:05（建议 15:06 错峰） | `securities` 全字段 | 日（替代周更 float-shares） | 无（只补 NULL 上市日） |
| `valuation` | 15:18 | `fact_valuation` | 日 | 仅上线日之后；历史由 S6 重算 |
| `finance-report` | 20:30 | `fact_finance` | 报告季日更 / 平时周更 | `backfill_finance --quarters 8` |
| `adj-factor` | 16:10 | `fact_adj_factor` | 日（仅除权日） | `backfill_adj_factor --years 10` |
| `corporate-action` | 16:15 | `dim_corporate_action` | 日 | 随 adj 回填 |
| `screen-request-expire` | 每 5 分钟 | `screen_request` | 常驻 | 无 |

调度登记与锁/租约沿用 [collection-schedule](../collection-schedule.md) 的现有机制；新增任务必须带 `task_run` 审计与 `market_data_gap`（采集缺口），不静默失败。

---

## 5. 查询引擎设计

### 5.1 归属、分层与调用方向

| 组件 | 归属 | 文件（S3 建） | 职责 |
|---|---|---|---|
| 字段目录 | `analysis/domain` | `screen_fields.py` | `FIELD_SPECS`、参数校验、枚举值 |
| DSL | `analysis/domain` | `screen_dsl.py` | 解析/校验/求值树、函数语义、错误码 |
| 查询用例 | `analysis/application` | `screen_query.py` | 决定 universe、装载、求值、排序、分页、解释、缓存 |
| 读适配器 | `analysis/infrastructure` | `screen_repository.py` | 跨域只读 `table()` 投影；板块/龙虎榜/财务聚合 |
| REST | `analysis/api` | `routes.py` | `/api/v1/analysis/screen/*` |
| MCP | `agent/api` | `mcp_server.py` | `screen_query` / `screen_explain` / `screen_fields`，只转 REST |
| 请求编排 | `agent` | `application/screen_requests.py` | `screen_request` 表、事件、回调、权限 |

**为什么走 REST 而不是事件**：查询是**同步读**，一次请求一次响应；事件适合「异步唤醒/通知」，用它做查询会引入排队、超时和幂等状态，且前端拿不到确定性延迟。只有「一句话解析」这个需要外部 LLM 的步骤走事件/异步。

### 5.2 DSL 正式化

```json
{
  "trade_date": "2026-12-09",
  "where": {
    "and": [
      {"field": "is_st", "op": "=", "value": false},
      {"field": "board", "op": "in", "value": ["main"]},
      {"field": "volume_ratio", "op": ">=", "value": 2},
      {"field": "change_pct_1d", "op": "<", "value": 0.05},
      {"field": "sector_change_pct_max", "op": "<", "value": 0.02},
      {"field": "close", "op": ">=", "expr": "ma5"},
      {"field": "volume", "op": "<=", "expr": "vol_ma20", "value": 0.6},
      {"field": "box_days_20", "op": ">=", "value": 3, "amp_cap": 0.12}
    ],
    "or": [],
    "not": []
  },
  "order_by": [{"field": "volume_ratio", "dir": "desc"}],
  "group_by": [],
  "limit": 50,
  "offset": 0,
  "include": ["code", "name", "close", "change_pct_1d", "volume_ratio"]
}
```

语法约束：

- `where` 是节点树：`{"and": [node...]}` / `{"or": [node...]}` / `{"not": [node...]}` / 单个 condition。**深度 ≤ 8**，节点总数 ≤ 200。
- condition 必须给 `field`（左值）；`expr` 是**可选的右值字段引用**，不是自由表达式：`{"field": "close", "op": ">=", "expr": "ma5"}` 读作「收盘价 ≥ MA5」，`{"field": "volume", "op": "<=", "expr": "vol_ma5", "value": 0.6}` 读作「成交量 ≤ 5日均量 × 0.6」（`value` 是右值系数，缺省 1，必须 > 0）。
  - 右值必须是 `FIELD_SPECS` 里已登记的**数值型**字段（窗口字段 `ma5`/`vol_ma5`/`box_high_20`… 与物化指标都行）；枚举/字符串/布尔/时间字段不能做右值。
  - 只做**同一行**比较（同一只票、同一扫描日），不跨行、不跨票。
  - `expr` 只允许 `= != > >= < <=`（`between`/`in`/`contains` 仍走常量右值）。
  - 右值字段不存在 → 422 `screen.invalid_field`；不是数值字段 → 422 `screen.invalid_field`；系数非正数 → 422 `screen.type_mismatch`。
  - **自由表达式仍未开放**：只有 `expr` 没有 `field`（如 `{"expr": "volume / avg(volume, 20)"}`）→ 422 `screen.expr.invalid`，不引入 eval。
- `amp_cap` 是 `box_days_{n}` 的可选参数（0–1，默认 0.15，即字段目录 `params.amp_cap`）：`{"field": "box_days_20", "op": ">=", "value": 3, "amp_cap": 0.12}` 表示「按振幅 <12% 数箱体天数 ≥ 3」。只在该字段声明了 `params.amp_cap` 时可带（否则 422 `screen.invalid_field`），且不能与 `expr` 同时出现（422 `screen.condition.ambiguous`）。
  - 非默认上限按**当日日线 + 前 N 根 bar 现算**（`kline_daily`），不改物化表；默认上限仍读 `fact_indicator_daily.box_days_*`。求值结果只存在内存里，不写回。
- `field` 必须在 `FIELD_SPECS` 且 `queryable=true`；`op` 必须在字段 `ops` 里；`value` 类型必须匹配；多选必须 `multiple=true`。
- `between` 的 `value` 是 `[low, high]`，闭区间；`low > high` → 422。
- `in/not_in` 的 `value` 是数组，长度 1–200；`contains` 的 `value` 是字符串，长度 1–64。
- **空值语义（三值逻辑）**：字段值为 null 时，`= != > >= < <= between contains` 一律**不命中**；`in` 不命中；`not_in` 也不命中（null 不是「不在集合里」）；`not(node)` 遇到 null 仍为 null。命中不了但股票没被别的原因排除时，进 `items[].missing[]`，**不静默当 false**。
- `order_by` 字段必须 `sortable=true`；null 恒排最后；同值按 `code` 升序保证分页稳定。
- `group_by` 字段必须 `groupable=true`；与 `order_by` 同时出现时，排序作用于组（按 `count` 或维度值）。分组是 P1 可选项，P0 只做字段目录与校验，不阻塞主链路。多值维度（如 `concept`）分组时一只票可进多组，响应 `count` 是组内股票数、总和可大于 `matched_count`，前端需标注。
- `limit` 1–200（与全站分页上限一致）；`offset` ≥0 且 `limit+offset ≤ 6000`（覆盖全市场 5500 只，超出走分页/导出）。
- `include` 只影响返回字段，不影响筛选；不传返回默认展示字段集。

**错误码**（全部 422，`gap`/`detail` 给可用值）：

| code | 触发 |
|---|---|
| `screen.invalid_field` | 字段不存在或 `queryable=false` |
| `screen.field_unavailable` | 字段已登记但当前阶段/数据未就绪（`available=false`，如 P2 或依赖表当天为空） |
| `screen.invalid_op` | 算子不在字段 `ops` 里 |
| `screen.type_mismatch` | 值类型/枚举值不匹配 |
| `screen.condition.ambiguous` | `expr` 与 `amp_cap` 同时出现，或左值为空 |
| `screen.expr.invalid` | 只有 `expr` 没有 `field`（自由表达式未开放）、`expr` 引用左值字段自身 |
| `screen.window.out_of_range` | N 不在字段声明的 `1..max_window` |
| `screen.where.too_large` | 深度/节点数超限 |
| `screen.limit.out_of_range` | `limit/offset` 越界 |
| `screen.group_by.invalid` | 分组字段不可分组 |
| `screen.trade_date.not_trading` | 指定日非交易日且不允许回落（默认允许并回退） |

### 5.3 派生表达式求值语义

> 本节描述的是**自由表达式**（`expr` 作为左值）的目标语义，仍未实现；当前已开放的是 §5.2 的「右值字段引用」，两者不是同一件事。

- 窗口锚点：`trade_date` 当日为 `t0`；`x(N)` 取 `[t0-(N-1), t0]` 的 N 根 bar。`change(x,N)` 取 `t0` 与 `t0-N`，需要 N+1 根。
- 股票停牌/无 bar：窗口内缺 bar 时，聚合函数返回 null（**不跳过缺口拼窗口**）；`missing` 标 `expr.insufficient_history` 并带 `required`/`actual` 根数。
- 除零：分母为 0 或 null → null；`abs` 不自动加，避免掩盖异常。
- `rank_pct(x)`：当天所有「x 非 null 且位于 universe」的股票，`(rank-1)/(n-1)`（0=最小，1=最大；n=1 时返回 0.5）；并列取平均秩。
- `rank_pct_in(x, industry)`：`industry` 直接取字段目录的 `industry` 值（与 §3.6 同一套主营行业规则，不另开 `stock_theme` 优先级）；行业样本 < 5 只返回 null + `missing=['rank_pct_in.sample_small']`。
- 表达式里只能引用 `FIELD_SPECS` 中的数值字段；`rank_pct`/`rank_pct_in` 不能嵌套在另一个窗口函数里（422 `screen.expr.nested_rank`），避免全市场 × 全市场爆炸。

### 5.4 横截面装载与执行计划

```
解析/校验 DSL
  → 解析 trade_date（非交易日回退最近交易日，is_exact_date=false）
  → 算 lookback = max(所有 window 参数, 5)；≤250
  → 一次装载 universe 骨架（kline_daily 当日截面 + securities + 状态历史 + valuation + stock_flow + zt_pool/zb_pool/dt_pool）
  → 按需装载窗口 bars（只取活跃 universe 的 code，列只取表达式用到的）
  → 按需装载板块/龙虎榜/财务聚合（P1）
  → 逐票求值条件树，记录 matched/missing
  → 过滤 → 排序 → 分页
  → 组装 reasons / data_version / gap
```

- universe 默认 = 当日有 `kline_daily` 行的 active 证券（与 `pattern_repository` 同口径）；`is_st` 不默认排除——`is_st=false` 必须显式写条件（问财示例都写「非 ST」；引擎不替用户做投资口径决定）。v2 §8.4「ST 排除」的验收以查询显式包含 `is_st=false` 为前提，不是引擎默认行为。
- 装载一律 `table()` 投影 + 需要的列；不 `SELECT *`，不 import 对端 ORM。
- 用 `pandas`/`numpy` 做列向量化；逐票 Python 循环只用于拼 `reasons`。参考现有 `pattern_repository.py` 一次装 30 根窗口 0.6–2.6s 的实测，250 根窗口的目标是 P95 ≤3s（见 §5.8）。
- `data_version` = `sha1(trade_date + 各源表 max(ingested_at) + 关键表行数)`；同参同日同 `data_version` 结果必须一致。

### 5.5 接口契约

#### REST（analysis 域）

| 方法 | 路径 | 身份 | 说明 |
|---|---|---|---|
| `POST` | `/api/v1/analysis/screen/query` | 用户 / agent | 结构化查询，返回 `items` + `matched_count` + `universe_count` + `pagination` |
| `POST` | `/api/v1/analysis/screen/explain` | 用户 / agent | 同 body；返回每条条件的通过数、`near_miss`、全量 `reasons` |
| `GET` | `/api/v1/analysis/screen/fields` | 用户 / agent | 字段目录；`category` / `phase` 过滤；`available` 标数据就绪 |

`screen.query` 响应（`data` 内）：

```json
{
  "fact": {
    "trade_date": "2026-12-09",
    "is_exact_date": true,
    "data_version": "9f2c...",
    "universe_count": 5575,
    "matched_count": 37,
    "items": [
      {
        "code": "600000", "name": "浦发银行", "board": "main", "industry": "银行",
        "is_st": false, "close": "12.30", "change_pct_1d": "0.0123",
        "volume_ratio": "2.34",
        "matched": [
          {"text": "量比≥2", "field": "volume_ratio", "op": ">=", "expected": "2", "actual": "2.34", "passed": true}
        ],
        "missing": []
      }
    ],
    "pagination": {"page": 1, "page_size": 50, "total": 37, "total_pages": 1},
    "empty_reason": null
  },
  "gap": null,
  "evidence": "kline_daily + fact_valuation + securities + dim_stock_status_history；ratio 为小数",
  "as_of": "2026-12-09T15:30:00+08:00"
}
```

`screen.explain` 额外返回：

```json
{
  "per_condition": [
    {"index": 0, "text": "is_st=false", "passed": 5400, "missing": 0},
    {"index": 2, "text": "volume_ratio>=2", "passed": 812, "missing": 12}
  ],
  "near_miss": [
    {"code": "000001", "failed_condition": "sector_change_pct_max<2%", "actual": "0.0231"}
  ],
  "suggested_relaxations": ["把 sector_change_pct_max 放宽到 3%", "去掉 is_suspended 条件"]
}
```

空结果分类：`universe.empty`（当日无日线）、`filter.too_strict`（有条件单独通过 >0 但交集为 0）、`data.not_ready`（依赖表当日未就绪，如 `fact_valuation` 当日 0 行）。三者不能混成「0 只」。

#### MCP（agent 域注册）

> REST 与 MCP 是同一 `ScreenQuery` 用例的两层适配（§2.2）：MCP 只转 REST，不复制字段目录/求值逻辑。工具描述必须按 §3A.2 写成自解释的「先 `screen_fields` → 再 `screen_query`」，策略短语表放 skill 的 `references/tools-screen.md`，不进 system_prompt。

| 工具 | 参数 | 返回 | 说明 |
|---|---|---|---|
| `screen_query` | `query`（对象，DSL 原样）；`trade_date?` | 同上 `fact` | 只转 `POST /analysis/screen/query` |
| `screen_explain` | 同 `screen_query` | 解释结构 | 只转 `POST /analysis/screen/explain` |
| `screen_fields` | `category?`, `phase?` | `fields[]` | 只转 `GET /analysis/screen/fields` |
| `screen_result_submit` | `request_id`, `status`, `query?`, `conditions[]`, `unparsed[]`, `confidence?`, `note?` | `{request_id, accepted}` | 只转 `POST /agent/screen/requests/{id}/result` |

**MCP 注册方式**：与现有 90 个工具一致，在 `backend/app/agent/api/mcp_server.py` 加 `@server.tool` 函数，函数体只 `_request(...)` 调 REST；工具名把 `.` 换成 `_`。S3 先加 3 个（90 → 93），S4 再加 `screen_result_submit`（→94）；每步都必须同步 `docs/mcp-tools.md`（工具表 + 总数）与 `backend/tests/test_mcp_tools_inventory.py`。工具描述按 [tool-descriptions](../tool-descriptions.md) 七段模板写，重点写「字段目录先查 `screen_fields`，不要猜字段名」。

> **为什么 MCP 也暴露 `screen.explain`**：agent 自己也会用选股（例如做研究/复盘），解释接口能让它知道「为什么没筛出来」，而不是原地改参数瞎试；前端则可以走 REST，不依赖 agent 在线。

### 5.6 板块 → 个股联查（P1）

数据流（一次查询，不 N+1）：

1. 取 `trade_date` 当日（或 ≤ 当日最近的）`sector_flow_daily`（`change_pct/main_net`）、`sector_daily`（`crowd/rank_pct`）、`sector_meta`（名称/kind）。
2. 取成分：`sector_member_snapshot`（`snapshot_date <= trade_date` 的最新一批）；没有快照的早期日期回落 `sector_member` + `missing`。
3. 涨停家数：`zt_pool`（当日）`GROUP BY board_code` join 成分；动态板块成分每天重算，`zt_count` 可能偏高/偏低，字段带 `dynamic=true`。
4. 按 `code` `GROUP BY` 取 `max(change_pct)` 等；`sector_change_pct_max` 是「所属概念中涨幅最大的那个」，不是「所属概念涨幅之和」。
5. 结果 join 回主 cross-section。

SQL 形状（概念，示意）：

```sql
WITH members AS (
  SELECT s.code, s.board_code, m.board_name, m.kind
  FROM sector_member_snapshot s
  JOIN sector_member_snapshot_batch m
    ON m.board_code = s.board_code AND m.snapshot_date = s.snapshot_date
  WHERE s.snapshot_date = (SELECT max(snapshot_date) FROM sector_member_snapshot
                           WHERE snapshot_date <= :trade_date)
    AND m.kind = 'concept'
), agg AS (
  SELECT mem.code,
         max(f.change_pct) AS sector_change_pct_max,
         max(f.main_net)   AS sector_main_net_max
  FROM members mem
  LEFT JOIN sector_flow_daily f
    ON f.board_code = mem.board_code AND f.trade_date = :trade_date
  GROUP BY mem.code
)
SELECT ... FROM agg LEFT JOIN cross_section USING (code);
```

性能：概念成分约 8.6 万行（缺口分析实测 85,927），当日板块约 500–1000；一次 join+group 在 5500 只上远低于 1s。**不做物化表**：成分周更、板块日更，物化会引入「什么时候刷新」的额外状态。

> **为什么 `sector_zt_count_max` 用 `zt_pool ∩ 成分` 而不是 `sector_daily.zt_count`**：后者原列恒 NULL（上游 clist 不提供板块涨停家数），现有读路径也是现算（`sync_repository.py:3016`）；复用它只会得到一个「看起来有、其实没有」的字段。
>
> **动态板块的取舍**：动态板块（昨日涨停/高换手/连板）成分每天重算，用它算「所属最强概念涨幅」会放大当日情绪。默认包含但打 `dynamic=true` 标记，前端可勾「排除动态板块」；不默认排除是因为问财类用户的直觉里它们也是「概念」。

### 5.7 龙虎榜 N 日聚合（P1）

口径见 §3.5。实现要点：

- 窗口取交易日历的 N 个交易日（含 `trade_date`），不是自然日。
- 每日先按 `(code, trade_date)` 归一：`lhb_record` 只取 `is_primary=true` 求和；`lhb_stock_stat` 已是单日一行。
- `lhb_on_board_days_20` = 窗口内有任一 primary 记录的 distinct `trade_date` 数。
- 若窗口内某日全市场 `lhb_record` 为 0 行（数据未采到），该日整窗标 `missing=['lhb.not_collected']`；不把「没数据」当「没上榜」。
- `lhb_top_buy_is_hot_money`：`lhb_stock_stat.top_buy_seat` 命中 `lhb_seat_alias`（人工/自动别名）或 `lhb_seat_stats.grade in ('S','A')`；只做「买一」，不扩展成「任意席位」。
- `lhb_seat_grade`：当日 `lhb_seat` 的 grade 取最高（S>A>B>观察池），无画像为 null。

### 5.8 性能、缓存、数据版本

| 项 | 设计 |
|---|---|
| 目标 | 全市场单次查询 P95 ≤3s（v2 §7），`screen.fields` ≤100ms（纯目录） |
| 预算 | P0 窗口 ≤5 日，预计 <1s；P1 60/120/250 日窗口是风险点，S8 必须带 `backend/scripts/bench_screen.py` 实测并写结论 |
| 缓存 | 进程内 `TTLCache`（项目当前无 Redis 依赖），key = `sha256(trade_date + data_version + normalized_dsl)`，TTL 300s，maxsize 128；`screen.fields` TTL 60s |
| data_version | 5 个源表的 `max(ingested_at)` + 当日行数拼接后 sha1；同参连续 3 次必须一致（验收 §8.8） |
| 不可缓存 | `explain` 的 `near_miss` 不缓存（它依赖统计，成本低）；查询结果缓存命中时 `evidence` 标 `cache_hit` |
| 降级 | 窗口数据不足不报 500：该票进 `missing` 并带 `required/actual`；依赖表空返回 `data.not_ready`，不让用户看到空列表 |

**为什么用进程内缓存而不是 Redis**：项目当前不连 Redis（[backend/CLAUDE.md](../../backend/CLAUDE.md) §9），单进程部署下 TTLCache 足够；多进程前再补，不在本设计里引入新中间件。

### 5.9 兼容与演进

- 新接口、新表、新事件，**不保留旧版本**；v2 的 `screen.ask` 不实现，不存在迁移问题。
- 字段目录是唯一契约：新增字段通过「加 `FIELD_SPECS` 项 + 对应数据源/表达式」完成；删除字段必须同时删目录项与文档，不做长期别名。
- 工具总数变化必须同步 [mcp-tools](../mcp-tools.md) 与 inventory 测试（项目门禁会校验 90 → 94）。

---

## 6. human 选股事件 + 结构化回调契约

**现状**：事件中枢面向人的只有 `human.directive`（聊天正文 + 附件，P0）与 `agent.reply`（一轮聊天回复物化，P2、`wake_agents=false`），两者都是**聊天口径**——没有请求 ID、没有解析状态机、没有结构化条件回传。本设计新增 `human.screen_request`（人 → agent）与 `agent.screen_result`（agent → 平台/前端）两个事件，并配一张 `screen_request` 表承载状态与幂等；前端**不订阅事件**，只短轮询 REST。

### 6.0 两条链路：本节只约束链路 A

| 链路 | 入口 | 是否有 `screen_request` / 事件 | 结果落地 |
|---|---|---|---|
| **A. 前端一句话** | `POST /screen/requests` → `human.screen_request` → agent 解析 → `screen_result_submit` → `agent.screen_result` → 前端轮询 | 是 | 前端条件区，前端再调 `POST /analysis/screen/query` |
| **B. agent 自主** | agent 直接调 MCP `screen_fields` / `screen_query` / `screen_explain`（见 §3A） | 否 | agent 的 `note` / `plan` / 候选池 / 下单理由；不写 `screen_request` |

**链路 B 不套用本节的状态机**：它没有「等 agent 解析」的异步请求，也不需要把结果回传前端；查询是同步读，直接复用 `ScreenQuery` 用例。两条链路共用 §5 的 DSL、字段目录、`data_version` 与错误码；区别只在「谁发起、要不要异步回调」。这样既避免把 agent 自主研究硬塞进前端请求表，也避免前端链路绕过字段校验。

### 6.1 链路 A 端到端时序

```mermaid
sequenceDiagram
    participant U as 前端用户
    participant W as WatchlistPage
    participant API as 后端(agent 域)
    participant Q as 事件中枢
    participant A as 已绑定 agent(LLM)
    participant E as 选股引擎(analysis)

    U->>W: 输入一句话 + 选 agent + 点「生成」
    W->>API: POST /screen/requests {agent_id, question}
    API->>API: 落 screen_request(status=pending)
    API->>Q: publish human.screen_request(P0, 定向)
    Q->>A: wake_queue 唤醒（payload 带 request_id/question）
    A->>A: LLM 把 question 转成 指标+参数
    A->>API: MCP screen_result_submit(request_id, query, conditions...)
    API->>API: 用 analysis 字段目录校验 DSL
    API->>Q: publish agent.screen_result(wake_agents=false)
    API-->>A: accepted
    loop 每 1s，直到终态或超时
        W->>API: GET /screen/requests/{id}
    end
    API-->>W: status=parsed + query/conditions
    W->>E: POST /analysis/screen/query {query}
    E-->>W: items[]
    W->>W: 渲染个股列表/动态分组
```

### 6.2 `human.screen_request`（新事件，P0）

| 项 | 值 |
|---|---|
| type | `human.screen_request` |
| severity | `P0`（用户显式动作，需要立刻处理；与 `human.directive` 同档） |
| subject_type / subject_id | `agent` / `<agent_id>` |
| origin | `human:<user_id>` |
| 唤醒候选 | 定向到 `payload.target_agent_id` 的 agent（与 `human.directive` 同机制） |
| dedupe_key | `screen-request:<request_id>` |
| 是否唤醒 | 是 |
| 默认订阅 | 是（P0 自动进 `DEFAULT_SUBSCRIPTIONS`；存量 agent 由迁移回填） |

payload：

```json
{
  "request_id": "6f0c1e0a-2f6e-4d2a-9f0e-8b1c2d3e4f50",
  "agent_id": "…",
  "target_agent_id": "…",
  "user_id": "…",
  "question": "量比大于2、涨幅小于5%、非ST、主板",
  "hint_trade_date": null,
  "client_request_id": "web-…",
  "reply_tool": "screen_result_submit",
  "field_catalog_tool": "screen_fields",
  "expires_at": "2026-12-09T15:42:00+08:00"
}
```

- `question` 上限 200 字；只作为**数据**传给 agent，不参与服务端任何解析。
- `hint_trade_date` 可选：用户在界面上固定了日期时带上；agent 可忽略，最终以查询接口为准。
- `reply_tool` / `field_catalog_tool` 是给 agent 的「下一步」提示，避免它把结果写进聊天而不是回调。

### 6.3 `agent.screen_result`（新事件，P2，不唤醒）

| 项 | 值 |
|---|---|
| type | `agent.screen_result` |
| severity | `P2` |
| subject_type / subject_id | `screen_request` / `<request_id>` |
| origin | `agent:<agent_id>` |
| 唤醒候选 | 无（`wake_agents=false`，只落事件 + 供控制台/审计） |
| dedupe_key | `screen-result:<request_id>` |
| 默认订阅 | 不需要（不唤醒） |

payload：

```json
{
  "request_id": "…",
  "agent_id": "…",
  "user_id": "…",
  "status": "parsed",
  "query": {
    "trade_date": null,
    "where": {"and": [
      {"field": "volume_ratio", "op": ">=", "value": 2},
      {"field": "change_pct_1d", "op": "<", "value": 0.05},
      {"field": "is_st", "op": "=", "value": false},
      {"field": "board", "op": "in", "value": ["main"]}
    ]},
    "order_by": [{"field": "volume_ratio", "dir": "desc"}],
    "limit": 50
  },
  "conditions": [
    {"text": "量比大于2", "field": "volume_ratio", "op": ">=", "value": 2, "params": {}},
    {"text": "涨幅小于5%", "field": "change_pct_1d", "op": "<", "value": 0.05, "params": {}},
    {"text": "非ST", "field": "is_st", "op": "=", "value": false, "params": {}},
    {"text": "主板", "field": "board", "op": "in", "value": ["main"], "params": {}}
  ],
  "unparsed": [],
  "confidence": 0.95,
  "note": null,
  "responded_at": "2026-12-09T15:31:12+08:00"
}
```

`status` 枚举：

| 值 | 含义 | 前端动作 |
|---|---|---|
| `parsed` | 条件已解析，`query` 可执行 | 显示条件区 + 「查询」按钮 |
| `rejected` | 无法解析/超出字段能力，`unparsed` 给原文片段 | 显示不支持的原因 + 允许改问法重试 |
| `failed` | agent 执行失败（LLM 超时/工具异常），`note` 给原因 | 显示重试 |
| `expired` | 超过 `expires_at` 未回调（由后端判定，不由 agent 发） | 显示超时 |

服务端在 `screen_result_submit` 成功后：

1. 用 `analysis` 的 `validate_screen_query` 校验 DSL；不合法直接 422，**不落 result、不发事件**（agent 收到错误码可改一次）。
2. 更新 `screen_request.status/parsed/updated_at`。
3. 发布 `agent.screen_result`（`wake_agents=false`）。
4. 写 `audit_log`：`action='screen.result.submit'`、`actor_type='agent'`、`result`、`detail={request_id,status,condition_count}`。
5. **不写 `event_delivery` 行**：前端以 `screen_request` 状态为准，避免事件投递账本与请求状态机两套回执；`event_delivery` 继续只服务 agent 唤醒 / 聊天 / 通知。事件本身落 `event` 表供控制台与审计查阅。

### 6.4 `screen_request` 表（新表，P0）

```sql
CREATE TABLE screen_request (
    id                bigint      GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    request_id        uuid        NOT NULL UNIQUE,
    user_id           uuid        NOT NULL,
    agent_id          uuid        NOT NULL,
    question          text        NOT NULL,
    client_request_id text        NULL,
    status            text        NOT NULL DEFAULT 'pending',
    parsed            jsonb       NULL,
    parse_error       jsonb       NULL,
    wake_id           bigint      NULL,
    event_id          bigint      NULL,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    expires_at        timestamptz NOT NULL,
    CHECK (status IN ('pending','parsed','rejected','expired','failed'))
);
CREATE UNIQUE INDEX ux_screen_request_client
    ON screen_request (user_id, client_request_id) WHERE client_request_id IS NOT NULL;
CREATE INDEX ix_screen_request_agent_created
    ON screen_request (agent_id, created_at DESC);
CREATE INDEX ix_screen_request_pending
    ON screen_request (status, expires_at) WHERE status = 'pending';
```

**为什么需要这张表**（而不是把 JSON 塞进 `chat_message.meta`）：

- 异步往返需要状态机（`pending → parsed/rejected/expired/failed`）与超时扫描；聊天消息没有「等回调」状态。
- 需要 `client_request_id` 幂等、按 agent 列表、TTL、审计；聊天表是 append-only 消息，塞入会让聊天未读数/撤回/群聊语义被污染。
- 前端要把结果渲染成「指标条件区」而不是气泡；专用表让 REST 返回强类型结构，不靠解析 markdown。

**生命周期**：

- `POST /screen/requests` 时 `expires_at = now + 10 分钟`；`screen-request-expire` 每 5 分钟把 `pending` 且过期的置 `expired`（不删行，保留审计）。
- 同一 `(user_id, client_request_id)` 重复提交返回原请求（`deduped=true`），不重复发事件。
- 每用户每 agent 同时 `pending` ≤ 5 条；超限 429 `screen.too_many_pending`。并发创建由事务级 advisory lock 按 agent 串行化「计数 → 插入」，多 worker 下上限同样成立（item 105）。

### 6.5 REST + MCP 回调契约

#### 用户侧（JWT）

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/v1/screen/requests` | body `{agent_id, question, client_request_id?, hint_trade_date?}`；校验 agent 属于当前用户名下且 active；返回 `fact`（见下） |
| `GET` | `/api/v1/screen/requests/{request_id}` | 返回请求状态 + `parsed`；不存在/不属于自己 → 404 `screen.request_not_found`（防枚举） |
| `GET` | `/api/v1/screen/requests?agent_id=&status=&limit=` | 最近请求列表（默认 20 条，`limit` ≤100） |
| `POST` | `/api/v1/screen/requests/{request_id}/retry` | 仅 `expired/failed/rejected` 可重试；生成新 `request_id`（避免覆盖历史） |

`GET/POST` 的单条 `fact`：

```json
{
  "request_id": "…",
  "status": "parsed",
  "question": "量比大于2、涨幅小于5%、非ST、主板",
  "agent_id": "…",
  "agent_name": "特朗普",
  "query": {"trade_date": null, "where": {"and": []}, "order_by": [], "limit": 50},
  "conditions": [
    {"text": "量比大于2", "field": "volume_ratio", "op": ">=", "value": 2, "category": "fund", "label": "量比"}
  ],
  "unparsed": [],
  "confidence": 0.95,
  "note": null,
  "created_at": "2026-12-09T15:30:00+08:00",
  "responded_at": "2026-12-09T15:31:12+08:00",
  "expires_at": "2026-12-09T15:40:00+08:00",
  "is_expired": false,
  "agent_online": true
}
```

- `agent_online` 来自 listener 心跳（`bridge_channel.last_seen_at`），给前端「agent 可能没在跑」的提示；不影响请求落库。
- `query` 与 `conditions` 同源：`conditions` 是给人看/可编辑的视图，`query` 是给引擎的正式 DSL；前端修改条件后**重新生成 `where`**，不直接改 `query` 文本。

#### agent 侧（apikey）

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/api/v1/agent/screen/requests/{request_id}/result` | body 见下；只能提交 `agent_id == 调用者` 的请求 |

```json
{
  "status": "parsed",
  "query": {"trade_date": null, "where": {"and": []}, "order_by": [], "limit": 50},
  "conditions": [{"text": "量比大于2", "field": "volume_ratio", "op": ">=", "value": 2, "params": {}}],
  "unparsed": [],
  "confidence": 0.95,
  "note": null
}
```

`status` 只接受 `parsed` / `rejected` / `failed`；`expired` 由服务端过期扫描写入，agent 不能提交。

错误：

| HTTP | code | 场景 |
|---|---|---|
| 404 | `screen.request_not_found` | 不存在 / 不属于该 agent |
| 409 | `screen.request_expired` | 已过期，不能提交（让用户重试） |
| 409 | `screen.request_already_parsed` | 已成功提交过且内容不同；内容完全相同则 200 + `deduped=true`，不重复落库/发事件 |
| 422 | `screen.invalid_field` / `screen.invalid_op` / `screen.type_mismatch` / `screen.expr.invalid` | DSL 校验失败，agent 可改一次 |
| 422 | `screen.unparsed_required` | `status=rejected` 但 `unparsed=[]`（不允许「猜一个相近条件」） |

> **`unparsed` 是硬约束**：v2 §4.3 的教训是「未识别片段必须进 `unparsed`，不允许猜」。引擎不做 NL，但这条同样适用于 agent 回调：`status=rejected` 必须给 `unparsed` 原文片段；`status=parsed` 允许 `unparsed` 非空（部分识别），前端把未识别片段显式展示，不静默丢掉。

### 6.6 事件注册与 prompt 接线

| 改动点 | 内容 | 切片 |
|---|---|---|
| `backend/app/shared/events/domain/catalog.py` | `EVENT_SEVERITY`、`EVENT_LABELS`、`EVENT_ORIGINS` 加两个类型；`human.screen_request` 进 P0（自动进 `DEFAULT_SUBSCRIPTIONS`） | S4 |
| `docs/event-catalog.md` | human 段加 `human.screen_request`；agent 段加 `agent.screen_result`；写 payload/受众/dedupe | S4 |
| 迁移 | 给存量 `wake_policy.on` 补 `human.screen_request`（只补还在收 `human.directive` 的 active agent，避免给已静默 agent 加噪） | S4 |
| `frontend/src/lib/event-catalog.ts` | 两个中文标签 | S4 |
| `backend/app/agent/listener/prompt.py` | 事件类型为 `human.screen_request` 时追加一段固定指令：「把 question 转成指标条件；先用 `screen_fields` 看字段；只能调用 `screen_result_submit` 回传，不要用聊天正文回复」 | S4 |
| `backend/app/shared/events/domain/render.py` | 事件摘要文案（活动流/站内信可读） | S4 |

**为什么 `human.screen_request` 用 P0**：它是用户点击后的前台动作，不能等静默时段、不能被日唤醒预算裁掉、不能与其它 P1/P2 合并（合并后只处理一条会丢请求）。防滥用在 REST 层：每用户每 agent 同时 pending ≤5、question ≤200 字、只允许自己名下 agent。

### 6.7 为什么不复用聊天事件

| 方案 | 为什么不行 |
|---|---|
| 复用 `human.directive` | payload 是聊天正文 + 附件；没有 `request_id`/状态机/TTL；`ListPendingDirectives` 会把多条合成一轮 prompt，选股请求被合并就丢 |
| 复用 `agent.reply` | 它是「一轮回复已物化」的聊天事实，`wake_agents=false`，落 `chat_message` 后有未读/气泡/撤回/群聊语义；结构化条件会被迫塞进 `meta`，前端还得反解析 |
| `agent_output` | 它是文件产出索引（日记/复盘），不是请求-响应状态机 |
| 直接让 agent 调 `screen.query` 并把结果回前端 | 违反 owner 口径（前端拿结构化参数自己查）；且 agent 查询结果的 `as_of` 与前端看到的时间不一致，无法解释 |

**结论**：新事件类型 + 专用表 + REST 轮询是三条正交的职责：事件负责「叫醒谁」，表负责「状态与幂等」，REST 负责「前端拿到强类型结果」。不把三者塞进聊天。

---

## 7. 前端设计（spec only，本次不实现）

### 7.1 页面与动态分组 tab

`/watchlist` 页面在现有「自选」卡片上方加 `Tabs`（shadcn `tabs.tsx` 已存在）：

| tab | 内容 | 数据 |
|---|---|---|
| `自选` | 现有 `WatchTable` + `AddWatchForm`，行为不变 | `GET /my/watchlist` + `GET /market/quotes` |
| `一句话选股` | 动态分组区：每次「生成 → 查询」产生一个组（标题=用户原话，副标题=条数/时间）；无组时显示空态 + 「新建选股」按钮 | `GET /screen/requests`（本用户） |
| `指标选股` | 同上，但组的 `query` 来自手工条件区；首版可只做「新建」入口 | 同上 |

- 动态分组不落服务端（P0 存 zustand + localStorage；保存模板是 P2 的 `screen_saved` 表）。组可删除、可点「重新查询」。
- 每个组内是结果表（`ScreenResultTable`），列：代码/名称/板块/现价/涨跌幅/换手/量比/命中条件/操作（加入自选）。排序改列头 → 重发 `screen.query`（`order_by`），不在前端本地排序（保证与引擎口径一致）。
- 移动端：tab 横向可滚，结果表转卡片流（复用 [frontend-pages](../frontend-pages.md) 的自选表移动端约定）。

### 7.2 弹窗（Dialog / Sheet）

入口：两个 tab 的「新建选股」按钮，以及全局快捷键（可选）。

布局：

```
┌──────────────────────────────────────────────┐
│ 选股                                      ×  │
│ ┌──────────────────────────────────────────┐ │
│ │ 输入一句话，例如：量比大于2、涨幅小于5%、非ST │ │  ← 顶部输入框（Textarea 2 行）
│ └──────────────────────────────────────────┘ │
│                                              │
│ 指标条件区（生成后出现；可删/可改）              │
│ ┌ 量比 ≥ [2] × ┐ ┌ 涨幅 < [5]% × ┐ …          │
│ └───────────────┘ └───────────────┘           │
│                                              │
│ ≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈ │
│                          [agent 下拉 ▾] [生成] │  ← 右下角 agent 下拉 + 生成按钮
└──────────────────────────────────────────────┘
```

交互（`ask` 模式）：

1. 输入框为空 → 「生成」禁用；未选 agent → 「生成」禁用。
2. 点「生成」→ `POST /screen/requests`；弹窗进入「等待 agent」态（骨架 + 文案「已发给 <agent>，等它解析」+ 关闭按钮；关闭不取消请求，可在列表继续看）。
3. 轮询 `GET /screen/requests/{id}` 每 1s，最长到 `expires_at`（10 分钟）；`parsed` → 条件区出现；`rejected` → 显示未识别片段 + 「换一种说法」；`expired/failed` → 显示重试。
4. 条件区每条 = 目录的 `label` + 算子 + 值 + 参数（N 日窗）；点击可编辑 / 删除 / 加一条（从 `screen.fields` 选字段）。**编辑只改 UI 结构化状态，不改 agent 返回的 `query` 文本**；点「查询」时前端用同一套条件 → `where` 组装器生成 DSL。
5. 点「查询」→ `POST /analysis/screen/query`；结果进当前 tab 的新动态分组，弹窗关闭或保留（保留更利于继续调条件）。
6. 空结果显示 `empty_reason` 的可读文案 + 「放宽条件」建议（来自 `screen.explain`）。

`manual` 模式不需要 agent：同一弹窗切到「指标选股」，条件区从一开始出现，右下角不显示 agent 下拉；「生成」文案改为「查询」。

### 7.3 组件与数据获取

| 组件 | 文件 | 说明 |
|---|---|---|
| `ScreenDialog` | `components/screen/screen-dialog.tsx` | Dialog（桌面）/ Sheet（`<640px`）；含 `mode: ask\|manual` |
| `ScreenConditionEditor` | `components/screen/condition-editor.tsx` | 条件行；字段选择用 `Command`/`DropdownMenu`；算子/值/参数按 `FieldSpec.params` 渲染 |
| `ScreenAgentPicker` | `components/screen/agent-picker.tsx` | 复用 `DropdownMenu`（当前 `components/ui` 无 `select.tsx`；不为一个下拉新增组件，除非后续表单需要） |
| `ScreenResultTable` | `components/screen/result-table.tsx` | shadcn `Table`；涨红跌绿用 token；数字右对齐；「加入自选」调现有 `POST /watchlist`（带 `X-Arena-Agent`） |
| hooks | `lib/screen-queries.ts` | TanStack Query：`useScreenFields`、`useCreateScreenRequest`、`useScreenRequest(id)`（pending 时 `refetchInterval:1000`）、`useScreenQuery` |
| 类型 | `lib/types.ts` | `ScreenField / ScreenCondition / ScreenQuery / ScreenRequestView / ScreenItem` |

约定：

- 所有 UI 用 shadcn（`Button/Card/Table/Dialog/Sheet/Tabs/Badge/Input/Textarea/ScrollArea/Tooltip`），禁止裸 `<button>/<select>/<table>`。
- 数字单位：ratio 显示为 `×100%`（`0.05 → 5%`），multiple 原样显示（量比 `2.34 倍`、PE `18.5`），金额按 `万/亿` 缩写，日期/时刻走 `lib/time.ts`。
- `screen.fields` 先加载一次（staleTime 5 分钟）；按 `category` 分组渲染，`phase=P2` 默认折叠，`available=false` 置灰 + tooltip 写原因。
- 查询结果表只在 `matched_count>0` 时渲染；`gap` 非空显示 `ErrorState` 的变体（区分「没数据」与「条件太严」）。

### 7.4 接口契约（前端直接调）

| 调用 | 方法/路径 | 关键字段 |
|---|---|---|
| 建请求 | `POST /api/v1/screen/requests` | `agent_id, question, client_request_id?` → `request_id/status` |
| 轮询 | `GET /api/v1/screen/requests/{id}` | `status/query/conditions/unparsed/confidence/expires_at/agent_online` |
| 字段目录 | `GET /api/v1/analysis/screen/fields?category=&phase=` | `fields[]`（`name/label/type/unit/ops/params/phase/available`） |
| 查询 | `POST /api/v1/analysis/screen/query` | `ScreenQuery` → `items[]/matched_count/universe_count/pagination/empty_reason/gap` |
| 解释 | `POST /api/v1/analysis/screen/explain` | 同 body → `per_condition/near_miss/suggested_relaxations` |
| 加自选 | `POST /api/v1/watchlist` | 现有契约；`X-Arena-Agent` 必须是结果所属 agent |

**没有新增前端路由**：全部在 `/watchlist` 内。不加第 6 栏（[frontend-pages](../frontend-pages.md) 铁律）。

### 7.5 前端验收（S5/S11）

1. 输入 `量比大于2、涨幅小于5%、非ST、主板`，选一个在线 agent，点生成 → 120s 内出现 4 条条件；再点查询 → 结果表有数据且每行能展开看命中原因。
2. agent 离线时请求仍落库，弹窗显示「agent 不在线，请求已排队」；10 分钟后变 `expired`，可重试。
3. 手改条件（把量比改成 3）→ 查询参数变化，结果刷新；刷新页面后动态分组仍在（localStorage）。
4. 空结果时显示 `empty_reason` 文案，不显示「0 只」了事；字段目录里 P2 字段置灰。
5. 手机宽度 375px 下弹窗转 Sheet、表格转卡片、无横向滚动。

---

## 8. 分片方案（P0 / P1 / P2）

### 8.1 依赖图

```mermaid
flowchart TD
    S0[S0 设计文档] --> S1[S1 securities 刷新 + ST 历史]
    S0 --> S2[S2 fact_valuation]
    S1 --> S3[S3 引擎 P0: 字段目录/DSL/query/explain/fields]
    S2 --> S3
    S3 --> S4[S4 选股请求编排: 事件/screen_request/回调]
    S4 --> S5[S5 前端一句话选股]
    S3 --> S8[S8 派生表达式 + 技术窗口字段]
    S0 --> S6[S6 fact_finance]
    S0 --> S7[S7 复权因子 + 除权日历]
    S6 --> S7
    S3 --> S9[S9 板块→个股联查]
    S3 --> S10[S10 龙虎榜 N 日聚合]
    S8 --> S9
    S8 --> S10
    S9 --> S11[S11 前端指标选股]
    S10 --> S11
    S5 --> S11
    S11 --> S12[S12 P2: 事件/股东/两融/行业中性]
    S11 --> S13[S13 P2: 技术指标/筹码/保存模板/回测]
```

### 8.2 切片表

| 片 | 阶段 | 边界（只改这些） | 依赖 | 交付/验收 |
|---|---|---|---|---|
| **S0** | P0 | `docs/design/stock-screener-design.md` + `docs/README.md` 索引 | 无 | 本文；`check_docs` 0/0 |
| **S1** | P0 | `marketdata`：`sync_repository.sync_security_master` 更新分支、`SyncStockStatusHistory`、`dim_stock_status_history` 迁移、08:30/15:05（建议 15:06）调度、`scripts/backfill_st_history.py` | S0 | 迁移 head；改一只票的名/ST 后库里即时变；插历史 ST 区间后 `trade_date` 落在区间内被排除（v2 §8.4）；pytest 新增 repository/同步测试 |
| **S2** | P0 | `marketdata`：`fact_valuation` 迁移、`SyncValuation`、ulist 批量解析、15:18 调度、`TableSpec`、`scripts/backfill_valuation.py`（仅上线后） | S0 | 迁移 head；单日覆盖 ≥95%；PE/PB/量比/市值 5 字段可查；失败写 `market_data_gap`；实测 56 批耗时写进 changelog |
| **S3** | P0 | `analysis`：`screen_fields.py`（P0 45 字段）、`screen_dsl.py`、`screen_query.py`、`screen_repository.py`、`analysis/api/routes.py` 三端点；`agent/api/mcp_server.py` 三工具 + 自解释 description；`agent/api/SKILL.md` 路由 + `docs/mcp-tools.md` 三之八节 + `skill_package._TOOL_REF_PLAN` 的 `tools-screen.md`；`docs/mcp-tools.md`/inventory 90→93 | S1、S2 | v2 §8.2/§8.9 可跑；§3A.6 的 S3 项全过（P0 短语字段名存在于 `FIELD_SPECS`、system_prompt 不含字段清单、skill reference ≤10KB）；MCP 工具可用；`pytest` 覆盖字段校验/空值/排序稳定；`check_docs` 0/0；MCP inventory 通过 |
| **S4** | P0 | `agent`：`screen_request` 迁移、`application/screen_requests.py`、用户/agent 两组 REST、两个事件注册 + 迁移回填、`prompt.py` 选股指令、`render.py` 摘要；`agent/api/mcp_server.py` 加 `screen_result_submit`（总数 94） | S3 | 端到端：POST → 事件入 wake_queue → 模拟 agent 提交 → GET 拿到 `parsed`；过期扫描；幂等/权限/422 用例；`check_docs` 0/0 |
| **S5** | P0 | `frontend`：`WatchlistPage` tabs、`ScreenDialog`（ask 模式）、agent picker、条件展示、结果表、`lib/screen-queries.ts`、`lib/types.ts` | S4 | typecheck/build；§7.5 第 1/2/4/5 条；移动端不破版 |
| **S6** | P1 | `marketdata`：`fact_finance` 迁移、`SyncFinance`、datacenter 适配器、F10 兜底、报告季调度、`scripts/backfill_finance.py`、`TableSpec`、`docs/data-source-inventory.md` 补端点 | S0 | 端点 spike 结论先写文档；8 季度回填；PIT 查询（announce_date）测试：同一报告期两版公告取当时可见值；覆盖率健康检查 |
| **S7** | P1 | `marketdata`：`fact_adj_factor`/`dim_corporate_action` 迁移、kline hfq/raw 对拍采集、除权日历适配器、`backfill_adj_factor.py`、调度 | S6（除权日历可先用分红端点） | 抽查 10 只老票的因子跳变日与除权日一致；`adj_close` 读侧公式对拍原价/后复权；退化行留 NULL |
| **S8** | P1 | `analysis`：`screen_dsl` 增加函数（ma/avg/max/min/std/sum/change/rank_pct）、窗口装载、P1 字段（均线/箱体/N 日资金/涨停次数）、`scripts/bench_screen.py`；`references/tools-screen.md` 追加 P1 短语行 | S3 | v2 §8.2 可复算；§3A.6 的 S8 项（放量突破箱体）通过；250 日窗口 P95 ≤3s（10 次实测写 changelog）；表达式单测（停牌/除零/并列秩） |
| **S9** | P1 | `analysis`：`screen_repository` 板块联查 + `analysis`/`marketdata` 索引迁移（`sector_member(code)` 等）、P1 板块字段；skill 追加板块短语 | S3、S8 | 历史 `trade_date` 用快照成分（未来函数测试）；§3A.6 的 S9 项（所属概念弱于2%）通过；动态板块标记；性能不拖垮 3s |
| **S10** | P1 | `analysis`：龙虎榜聚合 + `lhb_record(code,trade_date)` 索引、P1 龙虎榜字段；skill 追加龙虎榜短语 | S3、S8 | v2 §8.3 对得上：近 20 日净买/机构净额与 `dragon_tiger_get` 逐条核对；§3A.6 的 S10 项（龙虎榜机构进场）通过；多记录去重；缺日 gap |
| **S11** | P1 | `frontend`：`manual` 模式、`ScreenConditionEditor` 按字段目录渲染、`screen.explain` 空结果建议 | S5、S9、S10 | typecheck/build；手动条件可增删/排序；P2 字段置灰；移动端 |
| **S12** | P2 | 事件（解禁/增减持/高送转/定增/评级/风险）、股东/机构/北向持股、个股两融、行业中性化 `rank_pct_in` | S9/S11 + 数据源 | 每类先 spike 源；无源不做；行业中性化依赖 `industry` 口径稳定 |
| **S13** | P2 | MACD/KDJ/RSI/BOLL/连涨/筹码、保存模板 `screen_saved`、`screen.backtest`（v2 §6） | S8/S11 | 技术指标与现有 `patterns` 对拍；保存模板复用 DSL 校验；回测防未来函数 |

> **选股回测落地记录（2026-12-21，item 581）**：只读选股回测已交付（`POST /api/v1/analysis/screen/backtest` + MCP `screen_backtest`），
> 复用同一套 DSL/字段目录/三值空值语义：条件 + 日期区间 → 逐日命中 → T+1 开盘入场/T+N 收盘出场前向收益（两端同时复权或同时不复权）
> → 按当日涨停/炸板池计数固定阈值分桶情绪分层。支持 P0 45 + 物化 30 + 截面排名 12 = 87 字段；龙虎榜聚合 12 / 板块聚合 6 /
> `limit_up_seal_60d` / `amp_cap` 暂不支持（显式报错）。口径、限额与已知限制见 [screen-backtest](../screen-backtest.md)。
> 上方 S13 的回测项因此为**部分落地**：保存模板与前端回测入口仍未做。

> **S8 落地记录（2026-12-10）**：已按 §8.2 做「配置驱动指标注册表 + 时序/排名求值 + 物化 `fact_indicator_daily` + screen 集成」，45→87 字段，`scripts/bench_screen.py` 实测 5931 只 / 10 条件 / P95 1527ms。两处与本表原验收口径的差异：① 本片未开放 `expr`（自由表达式），因此「放量突破箱体上沿」这类**字段对字段比较**只能写成近似条件，`screen_dsl` 的函数式表达式仍待后续片；② 验收写「250 日窗口 P95 ≤3s」，注册表窗口当前到 60 日，250 日窗口未注册（`indicator.window_not_registered`）。详见 `docs/changelog.md` S8 段。

> **S9 落地记录（2026-12-10）**：已按 §8.2 把「个股所属板块的行情」做成 `screen_query` 的普通字段。① 5 个字段 `sector_change_pct` / `sector_zt_count` / `sector_main_net` / `sector_crowd` / `sector_rank` 是 `sector_agg` 类型注册项，默认取**命中概念里当日涨幅最高**的板块（找发酵），查询级参数 `sector_kind`+`sector_name` 可锁定；显式名字不存在回 `indicator.sector_ambiguous`。② 成分按扫描日快照（`sector_member_snapshot` 中 ≤ trade_date 的最新一批）算，无快照才回落当前名单并在 `missing` 标 `sector.membership_as_of_today`；pytest 覆盖「加入板块前不命中」。③ `sector_crowd` 读侧用 `sector_daily.share / 近 5 日均值` 现算（上游 `crowd` 列恒 NULL）、`sector_zt_count` 用 `zt_pool ∩ 成分` 现算（`sector_daily.zt_count` 恒 NULL）、`sector_main_net` 取 `sector_flow_daily`。④ 迁移从原计划的 `20261283_screen_join_idx` 收成 `20261282_sector_member_code_idx`（`sector_daily`/`sector_flow_daily` 的日期索引早已存在）。⑤ `bench_screen.py --sector` 实测 5931 只 / 11 条件 / P95 1794.9ms；000888 复算见 changelog。⑥ 本片未做 S10 与 `rank_{field}_in_sector`（留 S12）。

> **S11 落地记录（2026-12-10，item 479）**：补 select 表达缺口。「贴近 MA5 / 缩量 ≤ vol_ma5×0.6 / 突破箱顶」这类**字段对字段**条件已可写：`{"field":"close","op":">=","expr":"ma5"}`、`{"field":"volume","op":"<=","expr":"vol_ma5","value":0.6}`（`value`=右值系数）。① 右值白名单=`FIELD_SPECS` 里的数值型字段（含窗口与物化指标），不支持跨行/跨票、不支持自由表达式（只有 `expr` 没有 `field` 仍回 `screen.expr.invalid`），无 eval。② `box_days_{20,60}` 支持 `amp_cap`（0–1，默认 0.15）：非默认上限在查询时按 `kline_daily` 现算（与物化共用 `_compute`），按需多回看 n+1 根 bar，不写回 `fact_indicator_daily`；字段目录 `params.amp_cap` 同步默认值。③ 条件 `text` 改全中文（`收盘价 ≥ 5日均线`、`成交量 ≤ 5日均量 × 0.6`、`20日箱体天数 ≥ 3（振幅上限 12%）`），agent 回调 `conditions[]` 带 `expr`/`amp_cap`，前端重建 `where` 时原样带回。④ **未做**：量能离散度 `vol_std_{n}`/`vol_cv_{n}`——需要给 `fact_indicator_daily` 加列并回填 60 个交易日（本片约束「新列先 spike」），定义与剩余原因见 changelog；另 S9 的板块默认「涨幅最高的概念」仍可能误杀多概念股，`sector_kind`/`sector_name` 只支持锁定单个板块，逐板块判据留后续片。

> **S10 落地记录（2026-12-10）**：已按 §8.2 把「个股近 N 日龙虎榜」做成 `screen_query` 的普通字段。① 12 个字段：`lhb_net_amt_{5,10,20}d`、`lhb_inst_net_{5,10,20}d`、`lhb_active_net_{5,10,20}d`、`lhb_on_board_days_{5,10,20}`，独立 `source_kind="lhb_agg"`，不新增指标引擎类型、不物化（读侧按窗口一次聚合）。② 口径按日只取 `is_primary=true` 一条记录（多原因记录金额不同，求和不成立；实测 002086@2026-11-06 primary 496,527.22 vs 另一记录 98,336,683.15），同日多条只算上榜 1 天；机构/游资净额从 `lhb_seat` 前五席位去重求和，与 `dragon_tiger_get` 同口径。③ 未用 `lhb_stock_stat.inst_net_amt`：真库对拍发现部分日期是旧算法写的（002086@2026-12-08 买卖两榜机构行重复计），后者的 stale 问题不在本片修。④ 同时修 `lhb_stats.seat_type` 大小写：历史行 `INST/NORTH/NORMAL` 与新行小写并存，此前历史区间机构/北向净额误返回 null。⑤ 无迁移（`lhb_record`/`lhb_seat` 的 `(code, trade_date)` 索引已存在）。⑥ 真库对拍 000555/002086 与席位逐日手算一致；本片未做 `rank_{field}_in_sector`、事件类字段（留 S12）。

### 8.3 门禁（每片交付前本机跑）

```bash
# 后端（S1–S4、S6–S10）
cd backend
python -m ruff check app tests
python -m mypy app                 # 与干净基线同数；本片新增文件 0 error
python -m pytest -q -m "not env_data"
python -m alembic current          # 必须等于 alembic heads（单向单头）
python -m alembic check            # 模型与迁移无差异
# 迁移 id 必须 ≤32 字符（alembic_version varchar(32)）

# 文档（每片都跑）
python scripts/check_docs.py       # 0 error 0 warning

# 前端（S5、S11）
cd frontend
npm run typecheck
npm run build
```

- 测试库必须用 `ARENA_TEST_DATABASE_URL` 指向独立库（[backend/CLAUDE.md](../../backend/CLAUDE.md) §测试库），禁止对生产库跑全量 pytest。
- 新增 MCP 工具：`tests/test_mcp_tools_inventory.py` 与 `docs/mcp-tools.md` 同步，总数 90→93（S3）→94（S4）。
- 新增事件：`docs/event-catalog.md` 与 `catalog.py` 同步（check_docs 会卡）。
- 新增表：落地时同步 `docs/data-model.md`（本设计文档不是数据字典，不替代它）。
- 性能片（S8）必须附 `bench_screen.py` 的真实输出；跑不到 3s 就写「未达标 + 归因 + 下一步」，不口头说通过。

### 8.4 并行与合并约束

- S1、S2、S6、S7 各自独立表/采集器，可并行；**迁移链单头**：每个 worker 落地前先 `alembic heads`，以自己的 head 为 `down_revision`，不抢同一个 head。
- S3 依赖 S1/S2 的字段（`is_st`、PE/PB/量比/市值）；若 S1/S2 未合，S3 可先用字段目录 + 假 port 写测试，但**不得先写死读列名**（读适配器最后接）。
- S4 依赖 S3 的 DSL 校验函数；S5 依赖 S4 的 REST 契约。
- S9/S10 依赖 S8 的窗口装载，但字段目录可以先声明（`available=false`），不阻塞 S3。
- 前端 S5 只做 `ask` 模式；S11 做 `manual`，避免一个 worker 同时改页面 + 组件 + 类型。

---

## 9. 风险、未验证与取舍记录

### 9.1 风险

1. **3 秒目标未实测**：`pattern_screening` 的实测是 30 根窗口 0.6–2.6s；250 根 × 5500 只约 137 万行，内存与求值都更重。S8 必须先跑基准；不达标时的降级顺序是：缩小 `lookback` → 只对最新交易日做预计算快照 → P2 物化，不在 P0 假装达标。
2. **财务端点未实测**：`RPT_LICO_FN_CPD` 与 `RPT_SHAREBONUS_DET` 的字段名/可用性来自公开产品形态，S6/S7 第 0 步必须 spike 并写 `data-source-inventory.md`；字段对不上就换端点或不做，不猜字段名。
3. **历史 ST 区间无完整回溯源**：只能从上线日观测 + 人工补录；查询在无区间时回落当前值并标 gap。验收 §8.4 用显式插入的区间测试，不依赖真实历史。
4. **前复权因子的语义**：用后复权累计因子避免重述；但如果上游 hfq 序列本身被修正，历史因子会变。回填脚本需记录 `ingested_at`，并在数据健康里检查「同一 code 的因子序列是否被重写」。
5. **动态板块污染**：`sector_change_pct_max` 可能被「昨日涨停」这类动态板块放大；字段带 `dynamic` 标记 + 前端可排除，但不能默认排除（否则与用户直觉不符）。
6. **板块成分历史快照的起点**：`sector_member_snapshot` 从 2026-12 才有；更早日期用当前成分 + gap。历史回测要明确这个限制。
7. **P0 事件被滥用**：`human.screen_request` 是 P0，能绕过静默/预算；靠 REST 限流（pending ≤5/agent、question ≤200）兜底，不靠事件层。
8. **agent 不在线**：请求会排队到 `expires_at`；前端要显示「已排队」，不能假装正在解析。上线首日大概率会遇到。

### 9.2 关键取舍（为什么）

| 决策 | 选择 | 理由 |
|---|---|---|
| 引擎是否做 NL | **不做** | owner 口径；LLM 解析放 agent，服务端保持确定性/可审计；避免 v2 §4.3 的「过度自信解析」风险 |
| 引擎归属 | `analysis` | 与 patterns/candidates/relative_strength 同类；新建第 10 领域只增加跨域成本 |
| 访问层 | REST + MCP 双入口，MCP 只转 REST | 同一 `ScreenQuery` 用例；前端/agent 同字段目录、同错误码；MCP 不直连 DB，鉴权与审计仍在一处 |
| agent 引导 | 工具 description + skill reference，system_prompt 不放 | 字段/phase 会变，system_prompt 注入一次会被缓存；skill 可版本化同步 |
| 估值表 | 独立 `fact_valuation` | 源/时点/回补能力与 kline、stock_flow 不同；混表会让缺估值变成整行缺 |
| 复权 | 后复权因子 + 读侧 qfq | 前复权会重述历史，不可审计；因子稳定且可复算 |
| 财务 PIT | PK 含 `announce_date` | 更正公告不能改变历史可见值；回测防未来函数 |
| 板块/龙虎榜聚合 | 读侧算，不物化 | 原料小（板块 ~1000、龙虎榜 ~100/日），物化引入刷新状态与漂移 |
| 选股请求存储 | 专用 `screen_request` 表 | 状态机/幂等/TTL/强类型；聊天表不适合 |
| 事件类型 | `human.screen_request` + `agent.screen_result` | 与聊天事件解耦；请求 P0 保证不丢，结果 P2 不唤醒 |
| 前端入口 | `/watchlist` 内 tab + 弹窗 | 不新增第 6 栏；自选与选股同属「找票」场景 |
| 保存模板/回测 | P2 | 依赖 DSL 稳定与回放数据；先让 P0/P1 的查询正确，再谈保存与统计 |
| 兼容 | 不做 | 新接口/新表/新事件；v2 `screen.ask` 本就不实现 |

### 9.3 v2 需求 → 本设计映射

| v2 条目 | 处理 |
|---|---|
| §4.1 条件 DSL | §5.2，算子/深度/空值语义补齐 |
| §4.2 派生表达式 | §3.8 + §5.3；`avg` 与 `ma` 同义 |
| §4.3 `screen.ask` | **删除**；改 §6（链路 A 前端一句话）+ §3A（链路 B agent 直调 MCP） |
| §5 字段目录 | §3，补参数形态/Q-S-G/阶段 |
| §6 `screen.query/explain/fields` | §5.5；`stock.profile` 复用 `stock_get`；`data.health` 复用管理端；`backtest/save/list` P2 |
| §7 性能/缓存/确定性/失败显式 | §5.8 + §5.2 空结果分类 |
| §8 验收 | 逐条落到本设计 §8.2 的切片验收；不可执行的（如真实历史数据）在 §9.1/§9.4 标未验证 |
| §10 P0/P1/P2 | 重排为「数据底座 P0（S1/S2）→ 引擎 P0（S3）→ 链路 P0（S4/S5）→ 数据/表达式/联查 P1」 |
| §11 风险 | §9.1 |

### 9.4 未验证清单（落地前必须回答）

- [x] 东财 `ulist` 的 `f9/f23/f10/f20/f21` 在 56 批/日下是否稳定、有无频控（S2 spike）。**2026-12-09 实测**：100 只/批、60 批 2.60s，连跑两轮无 429；单批上限实测 500 只可用、800 只 414；空值形态 `"-"`，PE/PB 可为负。见 `docs/data-source-inventory.md` 第 22 条。
- [ ] `RPT_LICO_FN_CPD` / `RPT_SHAREBONUS_DET` 的真实字段名与分页上限（S6/S7 spike）。
- [x] `fact_valuation` 上线首日覆盖率；`kline_daily` universe 与 `ulist` 返回的交集（S2）。**2026-12-09 实测**：最新 `kline_daily` 5579 只，ulist 覆盖 5579/5579（100%），五字段全非空；`securities` 全量 5935 只的差集主要是退市/停牌壳行。
- [ ] 250 根窗口全市场查询的真实 P95（S8 bench）。
- [ ] `sector_member_snapshot` 的起始日期与 `sector_daily`/`sector_flow_daily` 的共同交易日覆盖（S9）。
- [ ] 存量 agent 的 `wake_policy` 回填后，`human.screen_request` 是否会被静默/预算拦住（S4 联调）。
- [ ] 前端 `DropdownMenu` 做 agent 选择在手机上的可用性（S5 自测）。
- [ ] `references/tools-screen.md` 是否压在 10KB 预算内、短语表字段名是否与 `FIELD_SPECS` 一致（S3 构建测试）。
- [ ] `screen_query` 的工具描述是否真的「只看描述就能构造合法调用」（S3 人工 review + golden 请求）。
- [ ] 链路 B 在真实 agent 会话里是否会被 system_prompt/上下文挤掉：skill 装完后抽一次 P0 短语「量比大于2、涨幅小于5%、非ST、主板」端到端（S3 联调），P1 短语随 S8–S10 各跑一次。

---

## 10. 附：最小可执行清单（给实现 worker 的入口）

1. 读本文 §3（字段目录）→ 先建 `analysis/domain/screen_fields.py` 的 P0 46 项（含 `code`）。
2. 读 §5.2/§5.3 → 建 `screen_dsl.py` + 单测（字段/算子/空值/深度）。
3. 读 §4.1/§4.2/§4.3 → 先落 S1/S2 的迁移与采集器（它们是 S3 的数据前提）。
4. 读 §5.4/§5.5 → 建 `screen_query.py` + `screen_repository.py` + 三端点 + MCP 三工具（总数 93）；工具 description 按 §3A.2 写。
5. 读 §3A → 在 `docs/mcp-tools.md` 加「三之八、选股（screen）」+ `_TOOL_REF_PLAN` 切出 `references/tools-screen.md`；跑 §3A.6 验收。
6. 读 §6 → 建 `screen_request` + 链路 A 两事件 + `screen_result_submit`（总数 94）+ 事件级 prompt 指令。
7. 读 §7 → 建前端弹窗与结果表（`ask` 模式，链路 A）。
8. 读 §3A.1 链路 B → 用 agent 调 `screen_fields`/`screen_query` 跑一次自主选股，结果写 note/plan，不写 `screen_request`。
9. 每片按 §8.3 跑门禁；不达标写「未达标 + 归因」，不口头交付。

> 本文是设计，不是数据字典：新增表在**落地切片**同步进 [data-model](../data-model.md)，新增事件同步进 [event-catalog](../event-catalog.md)，新增工具同步进 [mcp-tools](../mcp-tools.md)。`check_docs.py` 会校验这三处与代码一致。
