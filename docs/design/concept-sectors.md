---
title: 概念板块缺失与龙虎榜游资标签（item 348 调研）
aliases: [concept-sectors, 概念板块, 个股概念, 候选池板块, 游资标签, 龙虎榜标签]
status: draft
updated: 2026-12-02
tags: [doc/design, domain/marketdata, domain/analysis, domain/agent, domain/frontend]
code_anchor: [backend/app/marketdata/application/get_profile.py, backend/app/marketdata/application/lhb_alias.py, backend/scripts/lhb_alias_coverage.py, backend/app/marketdata/domain/ports.py, backend/app/marketdata/domain/models.py, backend/app/marketdata/infrastructure/sync_repository.py, backend/app/marketdata/application/sync.py, backend/app/marketdata/application/sync_extras.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/marketdata/infrastructure/container.py, backend/app/marketdata/application/lhb_view.py, backend/app/analysis/infrastructure/repository.py, backend/app/analysis/application/scoring.py, backend/app/analysis/domain/scoring.py, backend/app/analysis/infrastructure/wake_snapshot_repository.py, backend/app/agent/listener/prompt.py, backend/app/agent/api/mcp_server.py, backend/app/system/application/scheduler.py, frontend/src/pages/DragonTigerPage.tsx, frontend/src/components/market/stock-detail.tsx, frontend/src/lib/types.ts]
---

# 概念板块缺失与龙虎榜游资标签（item 348 调研）

## 0. 一句话结论

**三件事都不是「数据没有」，而是「数据有、契约没带出去」**：

- **个股详情**：概念板块数据齐全（`sector_member` 里概念 85,927 行、覆盖 5,661 只股票），但 `stock_get` / `/market/stock/{code}/profile` 只返回行业 `industry`，**没有概念板块列表**；唯一的概念线索是涨停股的 `zt_reason.tags`（仅当日涨停池里的 221 只）。
- **候选池**：仓储已经把 `stock_theme.themes`（f129 概念串）装进了候选行，但打分卡 `sector` 维度与 `judge_role` 只吃行业 `sector`，输出契约与 `candidates` 表也没有概念字段——**有数据、没参与打分**。
- **龙虎榜**：`grade` / `tags` 只存在于 `lhb_seat_stats` / `lhb_alias_profile`，只在「活跃席位」「资金画像」两个 tab 渲染；上榜个股表的「游资」列是**净买额**不是标签，个股详情席位只显示机构/北向徽章。并且 `lhb_seat_stats` 停在 **2026-11-19**，代码里**没有定时刷新任务**。

> 术语先对齐（建议补进 `docs/glossary.md`）：**行业板块** = `sector_meta.kind='industry'`；**概念板块** = `sector_meta.kind='concept'`；**题材** = 涨停归因标签（`zt_reason.tags` / `stock_theme.themes`），是「概念标签」的一种，但不等于板块归属。现在这三者在代码与前端文案里混用（候选池把行业字段标成「题材」）。

---

## 1. owner 三问直答

### 1.1 「个股详情现在能拿到什么？有没有把概念板块关联上一起返回？」

**没有概念板块列表。** 个股详情的完整字段如下（REST `/api/v1/market/stock/{code}/profile` 与 MCP `stock_get` 同一份）：

| 字段 | 内容 | 来源 | 有概念板块吗 |
|---|---|---|---|
| `quote` | 最新价、涨跌幅、昨收、成交量/额、换手、均价等 | 东财实时行情 | ❌ |
| `extras` | `turnover_rate / volume_ratio / pe_ttm / pb / float_cap / total_cap / main_net / industry` | `StockExtras`（`backend/app/marketdata/domain/models.py:138-163`） | ❌ 只有 `industry`（f100） |
| `traits` | `board`（主板/创业/科创/北交）、`is_st`、`industry` | `get_profile.py:55-58` | ❌ 只有 `industry` |
| `limit_up` | 当日涨停池信息（价格、首封、连板、封单、`sector`） | `GetZtPool` | ⚠️ `sector` 是**行业** |
| `lhb` | 龙虎榜记录 + 买卖五席（席位名、`seat_type`、净额、`alias`） | `GetLhbDetail` + `enrich_lhb_rows` | ❌ 席位没有 `grade`/`tags` |
| `zt_reason` | 涨停原因 + `tags[]` + 几天几板 | 同花顺涨停揭秘（`ZtReason`） | ⚠️ **有概念类标签，但只对涨停股** |
| `notes` | 数据可用性备注 | — | — |

代码位置：

- REST 路由 `backend/app/marketdata/api/routes.py:60-63`；MCP 工具 `backend/app/agent/api/mcp_server.py:1209-1231`，工具描述 `:1193-1208` 明确写返回 `fact.quote/extras/traits（board/is_st/industry）/limit_up/lhb/zt_reason`。
- 用例 `backend/app/marketdata/application/get_profile.py:33-66`，`fact` 组装在 `:46-64`；构造函数只注入 `quotes / extras / zt_pool / lhb_detail / reasons`，**没有注入任何板块归属读取**。
- 端口 `StockProfilePort` 只有 `get_stock_extras`（`backend/app/marketdata/domain/ports.py:61-64`）；行业归属只有 `industry_memberships()`（`ports.py:364-365`），**没有 concept 版**。

**唯一已有的概念线索**：`zt_reason.tags`。2026-11-30 的 221 只涨停股中 220 只 tags 非空，样例：

```
603809 豪能股份  ["人形机器人", "关节减速器", "商业航天"]
301550 斯菱智驱  ["人形机器人", "拟收购银球科技", "汽车轴承"]
002774 快意电梯  ["电梯物联网", "旧梯更新", "海外电梯"]
688820 盛合晶微  ["先进封装"]
```

但这些标签**只覆盖当日涨停池**，非涨停股（包括持仓、自选、候选池之外的票）拿不到任何概念信息；且它是同花顺的「涨停原因」，不是东财概念板块归属。

> 结论：owner 问「有没有把概念板块关联上一起返回」——**没有**。agent 现在分析一只非涨停股，只能看到行业。

### 1.2 「候选池为什么也只拿行业板块分析？」

因为**数据加载了、打分没用、输出也没带**，三层都断在概念上：

1. **数据层已经加载**：`backend/app/analysis/infrastructure/repository.py:54-61` 按当日查 `StockTheme`，`:94` 把 `themes`（f129 概念串）放进候选行；`:73-78` 用 `stock.sector or theme.industry` 兜底行业。
2. **打分只用行业**：`backend/app/analysis/domain/scoring.py:281` `sector_hits = int(sector_n.get(sector, 0)) if sector else 0`，`:293` `dims["sector"] = score_sector(sector_hits)`；`sector_n` 在 `repository.py:72-78` **只按 `sector`（行业）统计**。`judge_role`（`:243-266`）也只用 `sector_n` 判「真龙/卡位/跟风/补涨」。概念 `themes` 不参与任何维度、不进 `reasons`。
3. **输出契约没有**：`CandidateSource`（`backend/app/analysis/application/scoring.py:26`）只有 `sector_counts`；`SqlCandidateRepository._payload`（`repository.py:154-174`）与 `candidates` 表都没有 `themes/concepts` 列。前端 `CandidatesPage.tsx:71` 甚至把 `sector` 维度的标签写成「题材」（`:338` 列头、`:368` 值），**名实不符**。

打分卡的板块权重是 22/100（`scoring.py:40-50`），阈值按「同板块当日涨停家数」：≥11 家 22 分、≥8 家 18、≥5 家 14、≥3 家 9、≥2 家 4（`:96-110`）。也就是说：**一只票如果行业里没有同伙、但概念里是主线，现在最多只拿 2 分**——这正是 owner 说的「只分析行业板块」。

### 1.3 「龙虎榜前端为什么没把游资标签显示出来？」

**标签数据在库里，也确实渲染了，但只在两个 tab；榜单行和个股席位没有。**

| 位置 | 现在显示什么 | 为什么没有标签 |
|---|---|---|
| 上榜个股表（`DragonTigerPage.tsx:149`） | 列头「游资」→ `active_net` **金额**（`:131` 移动端同） | 这一列语义是「游资净买额」，不是标签；行数据里没有 `grade/tags` |
| 上榜个股「买一/卖一」（`:135`、`:153`、`:196-199`） | `top_buy.alias ?? name` | 只带别名，不带评级/标签 |
| 活跃席位 tab（`SeatsTable`，`:214-246`） | `grade` 徽章 + `seat.tags.join(" · ")` | ✅ 有标签（来自 `/lhb/seats`） |
| 资金画像 tab（`ProfilesTable`，`:269-308`） | `alias / alias_type / grade / tags` | ✅ 有标签（来自 `/lhb/profiles`） |
| 个股详情席位（`stock-detail.tsx:251-287`） | 席位名 + `seat_type` 机构/北向徽章 + 净额 | ❌ 组件没渲染 `alias`，后端 payload 也没有 `grade/tags` |

后端事实：

- `LhbSeat.to_payload()`（`backend/app/marketdata/domain/models.py:471-482`）只输出 `name/side/buy/sell/net/seat_type/seat_code/total_buy_rio/rise_prob_3d`。
- `enrich_lhb_rows`（`backend/app/marketdata/application/lhb_view.py:50-92`）给每个席位补了 `alias`（`:80-86`），**没有补 `grade/tags`**。
- MCP `dragon_tiger_get`（`mcp_server.py:993-1040`）的描述与返回里也没有游资标签字段。
- 标签本体在 `lhb_seat_stats`（184 行，`grade` S/A/B/观察池，`tags` 如「高连板/高溢价/出货型」）与 `lhb_alias_profile`（93 行，别名维度 `tags` 如「大资金/净卖出/高胜率/打板」）。

**额外坏消息**：`lhb_seat_stats` 最新 `as_of_date = 2026-11-19`（比 11-30 陈旧 11 天），而代码里 `upsert_seat_stats`（`backend/app/marketdata/infrastructure/sync_repository.py:1410`）**没有任何调用方**，调度器里也没有对应 job。这意味着：

- 11-30 的 938 个上榜席位，只有 429 个（46%）能在 `lhb_seat_stats` 找到画像；332 个（35%）有别名。
- 「游资净买额」`active_net` 是按 `active_seat_codes()`（最新 as_of 的 S/A/B）算的，**口径本身就滞后**，金额是低估的。

---

## 2. 数据现状（只读实测，2026-11-30，库 `ashare_arena_uuid_v1`）

> 连接：`DATABASE_URL` 来自 `backend/.env`，脚本先 `SET default_transaction_read_only = on`，全程只 `SELECT`。

### 2.1 板块基础表

| 表 | 行数 | 覆盖 / 范围 | 备注 |
|---|---:|---|---|
| `sector_meta` | 1,213 | concept 562 / industry 496 / sw1 31 / sw2 124 | **板块名的唯一来源**；`sector_member.board_name` 是空列 |
| `sector_member` | 102,913 | 5,662 只股票 / 1,058 个板块 | concept 85,927 行覆盖 5,661 只；industry 16,986 行覆盖 5,662 只 |
| `sector_daily` | 166,513 | concept 72,862（2026-04-17..11-30，152 天）/ industry 72,416（04-27..11-30） | sw1/sw2 止于 11-19 |
| `sector_flow_daily` | 135,904 | 2026-05-06..11-30（142 天） | 板块资金流日频 |
| `sector_flow_tick` | 685,848 | 盘中每 2 分钟逐只快照 | 默认保留 20 天 |
| `sector_flow_recon` | 10 | 对拍留档 | — |

**已存在的「个股 ↔ 概念板块」映射就是 `sector_member`**（`board_code + code`），不需要新建表。`sector_member` 列：`board_code / code / board_name / weight / ingested_at`——注意 **`board_name` 全表 0 行非空**，取名字必须 join `sector_meta`（或 `sector_daily`），这是一个容易踩的坑（`wake_snapshot_repository.py:108` 也专门注释了）。

样例（`sector_member join sector_meta where kind='concept'`）：

```
002197 证通电子  45 个概念：2026中报扭亏, DeepSeek概念, PPP模式, 东数西算, 东方财富热股,
                          云计算, 互联网金融, 人工智能, 信创, 充电桩, 区块链, 华为概念,
                          国产软件, 垃圾分类, 彩票概念, 抖音概念(字节概念), 数字水印, 数字经济, ...
000001 平安银行  24 个概念：HS300_, MSCI中国, 互联网金融, 价值股, 低市净率, 低市盈率,
                          保险重仓, 区块链, 基金减仓, 大盘价值, 大盘股, 富时罗素, 广东自贸区,
                          机构重仓, 标准普尔, 深圳特区, 深成500, 深股通, ...
600519 贵州茅台  24 个概念：HS300_, MSCI中国, 白酒, 茅指数, 超级品牌, 央国企改革, ...
```

**概念数远多于行业数**：每只票平均 3 个行业、20–45 个概念（002197 是 45:3，000158 是 40:3）。这就是 owner 说的「个股能不能被炒起来多半因为概念」——行业太粗，概念才是主线载体。

### 2.2 `stock_theme`（东财 f129 个股题材串）

| 指标 | 值 |
|---|---|
| 行数 | 3,109 |
| 覆盖 | 1,340 只股票 / 31 个交易日 |
| 最新一天 | 2026-11-30，365 行，364 行 `themes` 非空 |
| `industry` 非空 | 1,287 / 3,109（**000001 / 600519 的 `industry` 都是 NULL**） |
| `themes` 内容 | 概念串，如 3D打印 / AIGC / DeepSeek / CPO |

采集范围只有**当日涨停∪炸板∪跌停∪强势∪自选持仓**（`backend/app/marketdata/application/sync_runner.py:118`），所以它覆盖的是「当日热股」，不是全市场。样例：

```
600519（11-30）themes = ["酿酒概念","西部大开发","电商概念","央国企改革","超级品牌","乡村振兴","白酒","味蕾经济"]
000001（11-23）themes = ["深圳特区","互联网金融","区块链","跨境支付","广东自贸区"]
```

**判断**：`stock_theme` 适合做「当日热股的题材标签」，**不能当全市场概念归属的唯一来源**（覆盖 1,340 / 5,928 只）；而且 `industry` 缺失率高，候选池拿它兜底行业经常拿不到（`repository.py:74-78`）。

### 2.3 概念数据从哪来、什么时候更新

| 数据 | 接口 | 落库 | 调度 |
|---|---|---|---|
| 概念/行业板块列表 + 当日资金流 | `clist/get`，`fs=m:90+t:2`（行业）/ `m:90+t:3`（概念），每页 100、最多 5 页 | `sector_daily` + `sector_meta` | `SyncSectorDaily` 15:25（`scheduler.py:896`），行业/概念各跑一遍（`sync.py:130-160`） |
| 板块成分股 | `clist/get`，`fs=b:BKxxxx`，每页硬上限 100 | `sector_member`（整板先删后插） | `SyncSectorMembers` 16:00 **周更**（`scheduler.py:901`，每个自然周成功一次即可），按 `list_sector_codes()` 遍历所有 BK 板块（`sync.py:372-476`） |
| 个股题材串 f129 + 题材榜 | `stock/get`（f57/f58/f100/f128/f129） | `stock_theme` / `theme_daily` | `SyncStockThemes` 15:21（`scheduler.py:895`），只采当日热股池（`sync_extras.py:196-246`） |
| 板块资金流历史 | `push2his` fflow/daykline | `sector_flow_daily` | 15:40 |

结论：**概念板块的列表、当日水位/资金流每日更新；板块成分与证券主数据是周更（本周成功一次后不再跑）。** 唯一没接上的是「个股详情」和「候选池打分」的消费端。

### 2.4 「概念」与「行业」在现有数据里是混着的吗？

不是混在一起，`kind` 是显式字段，区分得很清楚：

- `sector_meta.kind`：`industry` / `concept` / `sw1` / `sw2`。
- `sector_daily.kind` 同样区分；但**同一张表里两种 kind 都有**，查的时候必须带 `kind`。
- `sector_flow_daily` 也有 `kind`。
- `sector_member` **没有 kind 列**，必须 join `sector_meta` 才知道是行业还是概念——这是实现 S1 时要注意的。
- `zt_pool` / `zb_pool` / `dt_pool` 的 `sector` 字段是**行业**（东财 hybk），不是概念（`backend/app/marketdata/infrastructure/models.py:180-198`）。
- `stock_theme.industry` 是 f100 行业，`themes` 是 f129 概念串。

但**消费端有混用**：

1. 唤醒快照 `_sectors`（`backend/app/analysis/infrastructure/wake_snapshot_repository.py:359-426`）按持仓/自选统计 `sector_member` 出现次数，**没有 kind 过滤**，取 Top 3；docstring 写「所属行业」，实际会把概念和动态板块一起算进来。用最新候选池 187 只票模拟，Top 3 是：

   ```
   昨日高振幅（BK1633, concept, 172 只）
   最近多板（BK1638, concept, 131 只）
   昨日涨停_含一字（BK1050, concept, 128 只）
   ```

   全是**动态/宽基概念**，不是炒作主线——因为一只票挂 20–45 个概念、只挂 3 个行业，按 `count(*)` 排序必然被宽口径概念占满。这会让唤醒 prompt 的「关注板块」变成噪声。

2. 板块类 MCP 工具（`sector_flow_get` / `sector_board_get` / `sector_members_get`）的 `kind` **默认 industry**，agent 不显式传 `concept` 就只看到行业（`mcp_server.py:1046-1047`、`:1323-1329`、`:1365-1366`）。

3. 候选池前端把行业标成「题材」（已在上文）。

4. 动态板块判定已经有现成函数：`backend/app/marketdata/application/sector_flow_local.py:53` `DYNAMIC_BOARD_KEYWORDS`、`:195` `is_dynamic_board(name)`（昨日/连板/涨停/热股/最近多板/大盘/小盘/融资融券/成份股/重仓…）。**做概念主线打分时必须先过滤这批**，否则「昨日涨停」会成为所有热股的共同概念。

### 2.5 龙虎榜数据

| 表 | 行数 | 最新 | 备注 |
|---|---:|---|---|
| `lhb_record` | 93,044 | 11-30 | 原始榜单 |
| `lhb_seat` | 929,392 | 11-30（938 行） | 席位明细，`seat_code` 全非空 |
| `lhb_stock_stat` | 78,939 | 11-30（79 行） | 个股派生 |
| `lhb_market_stat` | 1,244 | — | 全市场资金面 |
| `lhb_seat_stats` | 184 | **2026-11-19** | 席位画像：S 3 / A 16 / B 38 / 观察池 127；tags 非空 102 |
| `lhb_alias_profile` | 93 | — | youzi 90 / north 1 / inst 1 / hot 1；tags 非空 87 |
| `lhb_seat_alias` | 286 | — | 席位→别名（章盟主/作手新一/成都系/量化打板…） |
| `lhb_alias_seat` | 287 | — | 别名↔席位多对多 |

**标签词表不是「一线游资」**，而是行为标签：

- `lhb_seat_stats.tags`：高连板 48 / 高溢价 46 / 出货型 39 / 单票型 2。
- `lhb_alias_profile.tags`：大资金 45 / 净卖出 37 / 高胜率 36 / 打板 24 / 趋势 17 / 首板 8 / 次日强 6 / 次新 6 / 低位 5 / 做T 4 / 量化 3 / 短线 3 …
- 别名样例：章盟主（6 席位，大资金/江苏路/趋势）、作手新一（2 席位，打板/短线/龙头/高胜率）、成都系（7 席位，打板/首板/高胜率）、量化打板（10 席位，二板/打板/量化/首板/高胜率）、呼家楼（8 席位，grade D，净卖出）、T王（9 席位，做T）。

**数据新鲜度是这条链上最大的问题**：`upsert_seat_stats` 有实现（`sync_repository.py:1410`），但全仓库没有调用方；调度器 `scheduler.py` 也没有 seat-stats job。别名/画像表同样只有读路径（`seat_alias_map` `:1629`、`alias_profiles` `:1643`），没有维护入口。11-19 之后新增的席位不会进画像。

---

## 3. 缺口清单

| # | 缺口 | 影响 | 证据 |
|---|---|---|---|
| G1 | 个股详情不返回概念板块 | agent 分析非涨停股只有行业；owner 问题 1 | `get_profile.py:46-64`、`ports.py:61-64` |
| G2 | 候选池打分与输出不含概念 | 主线里的票拿不到板块分；owner 问题 2 | `analysis/domain/scoring.py:281-293`、`repository.py:72-78,154-174` |
| G3 | 唤醒「关注板块」不分 kind、被动态板块占满 | 唤醒 prompt 的板块信息是噪声 | `wake_snapshot_repository.py:359-426` |
| G4 | 龙虎榜席位 payload 无 `grade/tags` | 榜单行、个股席位无法显示游资标签；owner 问题 3 | `models.py:471-482`、`lhb_view.py:50-92` |
| G5 | 席位统计/别名画像无刷新任务 | `lhb_seat_stats` 停在 11-19，`active_net` 口径滞后 | `sync_repository.py:1410`（无调用方）、`scheduler.py` 无 job |
| G6 | 「概念板块 / 行业板块 / 题材」术语未入 glossary 且前端混用 | 后端字段叫 `sector`、前端叫「题材」、owner 叫「概念板块」，同名不同物 | `glossary.md:46` 只有「题材」；`CandidatesPage.tsx:71` |

---

## 4. 分片方案（3–5 片）

### S1（P0，最快见效）个股详情返回概念板块

**目标**：`stock_get` / `/market/stock/{code}/profile` 的 `fact` 增加 `concepts[]`（并可把行业一并结构化），agent 分析任何一只票都能看到它挂的概念。

**建议返回形状**：

```json
"concepts": [
  {"board_code": "BK1184", "board_name": "人形机器人", "kind": "concept", "dynamic": false},
  {"board_code": "BK1050", "board_name": "昨日涨停_含一字", "kind": "concept", "dynamic": true}
],
"concept_count": 45,
"industry": "计算机设备"
```

- 数据源：`sector_member join sector_meta where code=:code and kind='concept'`；`dynamic` 用 `is_dynamic_board(board_name)`（`sector_flow_local.py:195`）标记，默认**排序把非动态放前面**，不直接删——agent 需要知道「这只票是不是昨日涨停」。
- 排序建议：非动态优先，再按 `sector_daily` 最新 `amount` 降序（概念热度），最后按名字；45 条对 payload 可接受，必要时前端折叠。
- `industry` 继续走现有 `extras.industry`，但把 `ZtStock.sector` 作为兜底（`stock_theme.industry` 经常为 NULL，不要依赖它做行业）。

> **已落地（item 349，2026-11-30）**：端口 `StockSectorPort.stock_boards`（`backend/app/marketdata/domain/ports.py`）→
> `SqlSyncRepository.stock_boards`（join `sector_meta` + `sector_daily` 最新 `amount`）→
> `GetStockProfile` 组装 `concepts`/`concept_count`；`industry` 增加 `zt_pool.sector` 兜底。
> 实现细节与验证见 `docs/changelog.md`；前端 chips 另派。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `backend/app/marketdata/domain/ports.py` | 新增 `StockSectorPort`（`stock_boards(code, kind=None)`）或扩发现有的 market repo 端口 |
| `backend/app/marketdata/infrastructure/sync_repository.py` | 新增只读方法 `stock_boards(code)`，join `sector_meta` 取 name/kind |
| `backend/app/marketdata/application/get_profile.py` | 构造注入该 port；`fact` 增加 `concepts` / `concept_count` |
| `backend/app/marketdata/infrastructure/container.py:484-491` | 装配新 port（传 `market_repo_scope`） |
| `backend/app/agent/api/mcp_server.py:1193-1208` | 工具描述补概念字段与「非涨停股也有概念」 |
| `frontend/src/lib/types.ts` | `StockDetail` / profile 类型补 `concepts` |
| `frontend/src/components/market/stock-detail.tsx` | 在「所属行业」旁加概念 chips（复用 shadcn `Badge`，别新写样式） |

**风险**：① 45 条概念里宽基/动态板块占多数，不标注 `dynamic` 会误导；② `sector_member.board_name` 为空，必须 join `sector_meta`；③ 别把「概念板块」和「题材」混成一个字段。

**验证**：`curl /api/v1/market/stock/002197/profile | jq '.fact.concepts|length'` → 45；`600519` → 24 且包含「白酒」；MCP `stock_get(code="000001")` 返回概念；前端个股详情可见；`pytest backend/tests -k profile`。

---

### S2（P0）候选池打分加入概念维度

**目标**：候选池的「板块强度」不再只看行业；概念主线里的票能拿到高分，`candidates` 输出带 `concepts`。

**推荐做法（改动最小、不动 100 分权重）**：把 `dims["sector"]` 的输入从「行业涨停家数」改成：

```
sector_hits = max(industry_hits, max(concept_hits for concept in row.themes if not dynamic))
```

即「行业或概念里最强的同伙数」，阈值表不变（22/18/14/9/4），`judge_role` 同样用这个值。这样：

- 不重新分配 22 分，分数分布变化可控；
- 概念主线被行业拆散时（比如「人形机器人」横跨机械/电子/汽车），票仍能拿满分；
- `ENGINE_VERSION` 升 `v4`（`scoring.py:25`），历史行可按版本区分。

**备选**：把 `sector` 22 拆成 `industry 10 + concept 12`，语义更清楚，但会改变所有票的分数与角色分布，需要和 owner 确认。

**改动文件**：

| 文件 | 改动 |
|---|---|
| `backend/app/analysis/infrastructure/repository.py:72-78` | 增加 `concept_counts`：按 `theme.themes` 统计，过滤 `is_dynamic_board` + 宽基黑名单（HS300/MSCI/富时罗素/标准普尔/深成500/深股通/沪股通/融资融券/基金重仓/机构重仓） |
| `backend/app/analysis/application/scoring.py:26-32` | `CandidateSource` 增加 `concept_counts` |
| `backend/app/analysis/domain/scoring.py:269-340` | `score_row` 取 `max(industry, concept)`；`reasons` 区分「行业涨停 N 家」/「概念 X 涨停 N 家」；`ENGINE_VERSION="v4"` |
| `backend/app/analysis/infrastructure/models.py` + alembic | `candidates` 增 `concepts jsonb`（可选，若只想 API 派生可不落库） |
| `backend/app/analysis/infrastructure/repository.py:154-174` | `_payload` 输出 `concepts` |
| `frontend/src/pages/CandidatesPage.tsx:71,338,368` | 「题材」列改为「概念」并显示概念 chips；行业单独一列 |

**风险**：① 分数/角色变化会影响历史对比和前端排序，需要 owner 接受一次口径切换；② 概念名单里动态板块/宽基必须过滤，否则「昨日涨停」让所有票都满分；③ `stock_theme` 只覆盖热股，当日候选池 187/187 都有 themes（实测），但更早日期可能缺，缺时回退行业；④ 若用 `sector_member` 而非 `themes`，要处理 45 个概念里大量宽基。

**验证**：用 2026-11-30 重算，对比新旧 top20 与角色变化；抽查一只「行业分散、概念集中」的票（如人形机器人链）分数是否上升；`pytest backend/tests -k scoring`；前端候选池显示概念。

**落地记录（2026-11-30，v5）**：没有按上面的「推荐做法」走。owner 明确「炒的是信息」，要求**概念权重高于行业**，且不接受 `max(行业, 概念)` 这种让行业独大的写法；备选方案（10+12）也不够，最终定为 **概念 14 + 行业 8**。另外实测发现「按绝对家数设阈值」不可行：

| 交易日 | 涨停池 | 候选池 | 当日最强概念涨停家数 |
|---|---|---|---|
| 2026-11-13 | 37 | 35 | 11 |
| 2026-11-19 | 23 | 22 | 9 |
| 2026-11-20 | 28 | 25 | 7 |
| 2026-11-26 | 66 | 63 | 22 |
| 2026-11-27 | 420 | 316 | 130 |
| 2026-11-30 | 226 | 187 | 69 |

最强概念的家数在 7–130 之间浮动（20 倍），任何一组绝对阈值都会在清淡日把全场打成低分。所以概念侧改成**占当日最强概念的比例**阶梯（≥0.90/0.70/0.50/0.30/0.12 → 14/11/8/5/2），行业侧保持绝对阶梯（≥11/8/5/3/2 家 → 8/6/4/2/1）。`judge_role` 的入参不是概念家数本身（会全员补涨），而是「概念档位折算的行业等效家数」与行业家数取 max（14→11、11→8、8→5、5→3、2→2），这样七档角色的含义与阈值都不变。

归属用 `sector_member`（不是 `stock_theme.themes`，后者只覆盖热股），除动态板块与宽基/资金/事件类黑名单外，还加了「成分 > 900 只即选股标签」的过滤——否则「专精特新」（1253 只）和「央国企改革」（1451 只）会长期霸占「当日最强概念」，把真实题材压下去。

11-30 实测（187 只）：板块分均值 13.65→14.44、中位数 14→16；总分均值 57.56→58.32；观察 58→22、跟风 90→114、补涨 29→41（其余档位不变）。行业 22 家但概念弱的票按预期降分（中南文化 74→60），行业只有 1–2 家但落在主线的票按预期升分（深圳华强 59→70，排名 83→19；新疆火炬 57→69，99→24）。


---

### S3（P1）唤醒 prompt 的「关注板块」分层

**目标**：唤醒时看到的板块不再被动态概念占满，而是「我的持仓/自选里，行业暴露 + 概念主线」各几条。

**做法**：

- `_sectors`（`wake_snapshot_repository.py:359-426`）在 SQL 里 join `sector_meta`，按 kind 分开统计；各取 Top 2（`MAX_SECTORS` 从 3 调到 4 或保持 3 但配比 2+1）。
- 过滤 `is_dynamic_board`（否则 Top 全是昨日涨停/最近多板）。
- `SectorMove`（`wake_snapshot.py`）增加 `kind`；prompt `_quote_snapshot_lines`（`prompt.py:1525-1618`）渲染成 `- 行业：半导体 +3.2%；概念：存储芯片 +5.1%`（每类最多 2 条）。
- `_capabilities`（`prompt.py:783-810`）那句「板块」补成「行业/概念板块」，让 agent 知道可以主动查概念。

**改动文件**：`wake_snapshot_repository.py`、`backend/app/analysis/domain/wake_snapshot.py`、`backend/app/analysis/application/wake_snapshot.py`、`backend/app/agent/listener/prompt.py`。

**风险**：prompt 是动态段，不进前缀缓存，改动不影响缓存命中；但会改变唤醒文本的 golden 测试。token 增量约 20–40 字。

**验证**：构造一个持仓含 002197 的 agent，`GetWakeQuoteSnapshot` 输出应同时有行业与概念；`pytest backend/tests -k wake_snapshot or prompt`。

---

### S4（P0，改动小、直接回答 owner 问题 3）龙虎榜席位带 `grade/tags`

**目标**：上榜个股的席位、个股详情的席位都能看到「这是谁（alias）+ 什么级别（S/A/B）+ 什么打法（打板/高胜率/出货型）」。

**做法**：

- `enrich_lhb_rows`（`lhb_view.py:50-92`）在补 `alias` 的同时，批量查 `lhb_seat_stats` 最新 as_of 的 `grade/tags`（一次 `IN (seat_codes)`），给每个 seat payload 加 `grade`、`tags`。
- `LhbSeat.to_payload()` 可以加可选字段，或在 enrich 层往 dict 里塞（注意 domain 不依赖基础设施，别在 domain 查库）。
- `dragon_tiger_get` 描述（`mcp_server.py:993-1040`）补「seats[].grade/tags」。
- 前端 `types.ts:482-493` `LhbSeatRow` 加 `grade/tags`；`stock-detail.tsx:263-281` 渲染 alias + grade 徽章 + 第一个 tag；`DragonTigerPage.tsx:153` 的买一/卖一可补 grade。
- **不要**把「榜单一行的游资净额」改成标签列——两个信息都保留，标签放买一/卖一或席位展开里。

**风险**：① 46% 的席位没有画像，未知时显示「—」而不是「非游资」；② `lhb_seat_stats` 滞后（见 S5），标签可能过期；③ 每次请求多一次席位数量的 `IN` 查询（938 个 code 也可接受，注意分块）。

**验证**：`/api/v1/market/lhb/detail` 返回的 `seats_buy[0].grade/tags` 非空（对 11-30 的 429 个可匹配席位）；前端个股详情可见「章盟主 · A · 打板」这类组合；`pytest backend/tests -k lhb`。

**落地（2026-11-30，后端已合）**：`enrich_lhb_rows` 加 `profiles` 入参，`SqlSyncRepository.seat_grade_tags` 按 `max(as_of_date)` + 分块 `IN` 一次取全；`_decorate_lhb` 用同一份画像推活跃席位，一次请求对 `lhb_seat_stats` 只发一条 SELECT；`dragon_tiger_get` 描述与 `docs/api-reference.md` 已同步；用例 `backend/tests/test_lhb_seat_tags.py`（含 SQL 计数）。前端 `types.ts` / `stock-detail.tsx` / `DragonTigerPage.tsx` 的标签渲染另派，未在此片。

---

### S5（P1，S4 的可信度前提）席位统计与别名画像的刷新链路

**目标**：`lhb_seat_stats` / `lhb_alias_profile` 每天更新，游资标签不是 11-19 的化石。

**做法**：

- 在 `backend/app/marketdata/application/lhb_stats.py` 增加 `seat_stats(details, window_days=90)`：按 `lhb_seat` 聚合每席位 90 天 `n_buy/n_sell/net_sum/ret1_mean/ret3_mean/win1/lianban_hit/inst_cooccur/hhi/score`，按分位给 `grade`，按规则打 `tags`（高连板/高溢价/出货型）。
- 调度：LHB 采集窗口结束后（`scheduler.py:904` 的 `lhb` 最后一次轮询之后，约 19:30–20:00）跑一次 `seat-stats` job；或独立 `Job("seat-stats", time(19, 40), ...)`，仅交易日。
- 别名/画像：`lhb_seat_alias` / `lhb_alias_seat` 目前是人工维护，新增一个 `refresh_alias_profiles` 从别名表聚合到 `lhb_alias_profile`（`sync_repository.py` 已有 `alias_profiles` 读方法，需补写方法）。
- 写库用已有的 `upsert_seat_stats`（`sync_repository.py:1410`）；注意 `(seat_code, as_of_date)` 冲突更新。

**改动文件**：`lhb_stats.py`、`scheduler.py`、`sync_repository.py`、可能的 `scripts/` 一次性回填脚本、`docs/data-model.md`（若加列）。

**风险**：① 90 天窗口对 929k 席位聚合需要索引（`lhb_seat(trade_date)` / `(seat_code)`）；② `grade/tags` 的分位阈值是口径决策，需要 owner 确认（S/A/B 占比、tag 规则）；③ 别名表是知识资产，不能自动生成，只能人工维护 + 聚合。

> 2026-12-02 补充：③ 的「不能自动生成」指**游资身份**（alias→章盟主/赵老哥这类名号）不能造。展示别名可以机械派生：`scripts/lhb_alias_coverage.py` 按近 90 天活跃度取头部未映射席位，用 `derive_seat_alias()` 从营业部全名剥出「券商简称 + 地名」，以 `source=auto:seat_name` / `confidence=0.3` 写入 `lhb_seat_alias` + `lhb_alias_seat`，带「待人工确认」note，且**不写** `lhb_alias_profile`。当前 top100 活跃席位的 60 个缺口已按此补进 `lhb_seed.json`（version 2）。

**验证**：跑完后 `as_of_date = 当日`，S/A/B 数量与旧版同量级；抽查章盟主/作手新一/呼家楼的 grade/tags；`active_net` 的席位覆盖率从 46% 提升。

---

### 优先级与「最快生效」

| 顺序 | 片 | 为什么这个顺序 | 成本 | 风险 |
|---|---|---|---|---|
| 1 | **S1 个股详情概念** | 只读现有 `sector_member`，不改采集、不改打分；agent 下一次 `stock_get` 就能看到概念 | 小（1 后端用例 + 1 前端组件） | 低 |
| 2 | **S2 候选池概念打分** | owner 明确点名；数据已在 row 里，只需打分 + 输出 | 中（口径切换 + 前端列） | 中（分数/角色变化） |
| 3 | **S4 龙虎榜席位标签** | 纯展示层，数据已在库；直接回答 owner 问题 3 | 小 | 低 |
| 4 | **S3 唤醒板块分层** | 便宜，但影响所有 agent 的 prompt；放 S1/S2 之后 | 小 | 低 |
| 5 | **S5 席位统计刷新** | 数据工程量大、口径需 owner 定；不做 S5，S4 的标签只能算「历史快照」 | 中 | 中 |

**如果只做一片：做 S1。** 它用最小的改动让「分析能看到概念板块」在个股维度生效，且不触碰打分与历史数据。**如果做两片：S1 + S2**，覆盖 owner 的前两个问题。

---

## 5. 需要 owner 决策的点

1. **概念口径三选一**：
   - (a) `sector_member` 全量概念 + 过滤动态/宽基（推荐：覆盖 5,661 只，按周刷新）；
   - (b) `stock_theme.themes` f129（更贴「炒作题材」，但只覆盖当日热股 365 只 / 累计 1,340 只）；
   - (c) 两者合并去重（字段多、口径复杂，不建议第一版）。
2. **候选池权重**：
   - (a) `sector_hits = max(行业, 概念)`，不改 22 分权重（推荐：改动小、可回滚）；
   - (b) 22 拆成行业 10 + 概念 12（语义清楚，但分数分布与角色全变）；
   - (c) 概念做独立加分（会突破 100 分，不推荐）。
3. **游资标签展示哪几类**：`alias`（章盟主）、`grade`（S/A/B）、行为 `tags`（打板/高胜率/出货型）——三类都显示，还是榜单只显示 grade、详情再展开 tags？
4. **是否给 `sector_member` 加按日快照**：现在只有「今天」的成分，回看历史日期只能用今天的归属（`docs/roadmap.md:87` 已记为缺口，日增约 97k 行）。这会影响「复盘某天的概念归属」，但不属于本 item 的最小闭环。

---

## 6. 复现与验证记录

只读查询（`backend/.env` 的 `DATABASE_URL`，`SET default_transaction_read_only = on`）：

```sql
-- 板块规模
select kind, count(*) from sector_meta group by 1 order by 1;
select count(*) from sector_member;                                  -- 102,913
select count(distinct code) from sector_member;                      -- 5,662
select s.kind, count(*), count(distinct m.code)
  from sector_member m join sector_meta s using(board_code) group by 1;

-- 个股概念样例
select m.board_code, s.board_name, s.kind
  from sector_member m join sector_meta s using(board_code)
 where m.code = '002197' and s.kind = 'concept' order by s.board_name;  -- 45 行
select m.board_code, s.board_name, s.kind
  from sector_member m join sector_meta s using(board_code)
 where m.code = '600519' and s.kind = 'concept';                        -- 24 行

-- 空列陷阱
select count(*) from sector_member where board_name is not null and board_name <> '';  -- 0

-- 席位统计新鲜度
select as_of_date, count(*),
       count(*) filter (where grade in ('S','A','B')),
       count(*) filter (where jsonb_array_length(tags) > 0)
  from lhb_seat_stats group by 1 order by 1 desc;   -- 只有 2026-11-19 / 184 / 57 / 102
```

代码走读清单：

- 个股详情：`get_profile.py:33-66`、`ports.py:61-64`、`models.py:138-163`、`container.py:484-491`、`mcp_server.py:1193-1231`。
- 候选池：`analysis/infrastructure/repository.py:33-111,154-174`、`analysis/application/scoring.py:26-80`、`analysis/domain/scoring.py:25,40-50,96-110,243-266,269-340`。
- 唤醒：`wake_snapshot_repository.py:45,359-426`、`analysis/domain/wake_snapshot.py`、`prompt.py:783-810,1525-1618`。
- 龙虎榜：`lhb_view.py:6,50-92`、`models.py:458-482`、`container.py:512-523`、`sync_repository.py:1410,1573-1641`、`scheduler.py:904`。
- 采集：`eastmoney.py:1478-1535`、`sync.py:130-160,372-476`、`sync_extras.py:196-246`、`scheduler.py:880-916`。
- 前端：`DragonTigerPage.tsx:38,131-153,196-199,214-246,269-308`、`stock-detail.tsx:244,251-287,364,568`、`types.ts:482-493,525-538`、`CandidatesPage.tsx:71,338,368`。
