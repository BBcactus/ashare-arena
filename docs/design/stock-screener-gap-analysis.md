---
title: 通用条件选股——现状盘点、同花顺指标对标与数据缺口
aliases: [选股缺口分析, stock-screener-gap-analysis, 选股数据底座盘点]
status: draft
updated: 2026-12-09
tags: [doc/design, domain/marketdata, domain/analysis, domain/agent]
code_anchor: [backend/app/marketdata/infrastructure/models.py, backend/app/marketdata/infrastructure/eastmoney.py, backend/app/analysis/domain/patterns.py, backend/app/analysis/infrastructure/pattern_repository.py, backend/app/agent/api/mcp_server.py]
---

# 通用条件选股——现状盘点、同花顺指标对标与数据缺口

> 只读调研：除本报告外未改任何代码/迁移/文档，未 commit/未推送。基线：`develop` 线 worktree `BBcactus/screen-research` @ `76a70086`（调研开始时工作区干净）。
> 输入：`通用条件选股 MCP 需求文档 v2`（本地）+ owner 的三条口径修正 + 本机同花顺 App 截图 5 张（6–10.png，OCR 读取）。
> 说明：截图 OCR 得到的是**分类目录与示例语句**，不是完整参数表；标 † 的指标为公开产品形态补充，**未联网实测**（v2 §1 已说明 iwencai 有 JS 壳/403 限制，本次同样未复核）。
> 本文目的：给「结构化选股引擎」定数据分母，不写实现方案。

## 0. 结论先行

1. **v2 §3.3「已具备」大体成立，但有三处口径要修正**：① 主力净流入不只在 `stock_get.extras`，`stock_flow` 表已按日全市场落库（`main_net/super_net/big_net/small_net` + 占比）；② `turnover_rate` 不在库里存列，是读出时 `volume ÷ securities.float_shares` 现算（`domain/turnover.py:29`）；③ `volume_ratio / pe_ttm / pb / float_cap / total_cap` **只有实时逐只值，没有入库、没有历史、没有批量**。
2. **真正卡住选股引擎的不是「事实表缺」而是「缺横截面批量查询层」**。`kline_daily + stock_flow + sector_* + zt/zb/dt_pool + lhb_*` 已经能拼出全市场日频骨架；但没有一个「给我 5500 只 × 任意指标」的接口。现有近似路径主要有三条：`ranking_get`（翻 28–56 页、仅 6 个字段）、`GET /analysis/patterns`（全市场装窗口，但 6 个硬编码条件、REST only）、盘中 `sector_flow_tick`（全市场 4 列、只留 5 天）。
3. **财务面整块是空的**：全仓没有 ROE / 营收/净利同比 / 毛利率 / 净利率 / 资产负债率 / 经营现金流 / 报告期 / 公告日，也没有任何财务表或采集器。PE/PB 只有实时逐只。
4. **技术面几乎没有实现**：全仓只有 `moving_average`（`analysis/domain/patterns.py:96`），MACD/KDJ/RSI/BOLL/筹码分布/经典 K 线形态**零实现**；`/analysis/patterns` 只有 6 个形态条件（`above_ma5/10/20`、`volume_breakout`、`first_yin`、`pullback_to_ma`）。
5. **维度表「有列但写路径不更新」**：`securities` 的 `name/market/board/is_st` 只在**首次 INSERT** 时写，已有代码行不再刷新（`sync_repository.py:4164-4213`，只更新 `float_shares`/`listed_date`）。`stock_get.traits.is_st` 走实时行情名称推导（`get_profile.py:74`），所以「当前 ST」可用、「历史 ST 区间」和「库内 is_st 可信」都不成立。
6. **复权是空列**：`kline_daily.adj_open/high/low/close` 与 `hfq_*` 列存在，但采集侧无写入路径；文档明确 `adj_close` 全库 NULL（`docs/data-model.md:778-779`）。没有 `adj_factor`，也没有分红送转日历——箱体/均线遇除权会失真。
7. **一句话选股的链路组件（事件 + 回调）当前不存在**：没有「human 选股」事件类型，也没有结构化结果回传通道；`human.directive` / `agent.reply` 是聊天口径。按修正后的口径，这属于**接口/事件层缺口**，不是数据缺口，但会先于数据缺口阻断端到端联调。
8. **优先级建议**：P0 = 横截面查询层 + `pe_ttm/pb/volume_ratio` 落库 + 维度表刷新/历史 ST；P1 = 财务事实表 + 通用派生表达式（N 日窗口/均线）+ 板块→个股联查 + 复权；P2 = 龙虎榜 20 日聚合、事件类（增减持/解禁/高送转/机构评级）、股东/机构/北向、个股两融。

---

## 1. 按 owner 修正后的口径（本报告的工作定义）

1. **引擎不做 NL 转换**。v2 §4.3 的 `screen.ask` 删除；引擎只收结构化条件。
2. **一句话选股服务于前端用户，不服务于 agent**：
   `前端用户输入一句话 → 选一个已绑定 agent → 发「human 选股」事件 → 该 agent 用 LLM 把话转成「指标 + 参数」→ 通过回调/事件回前端 → 前端拿结构化参数调选股接口 → 个股列表`。
   因此本项目要沉淀的是**指标字段目录 + 结构化查询接口**，不是解析器。
3. **每个指标带参数形态**：阈值、比较符、N 日窗口、区间、是否多选。前端弹窗的指标条件区按这个目录渲染。
4. **前端交互本次不改**：自选页「动态分组」tab、一句话输入框 + 右下角 agent 下拉 + 生成按钮、指标条件区——现状是**完全没有**（`frontend/src/pages/WatchlistPage.tsx` 只有普通自选列表，无分组/选股入口）。

---

## 2. 表 A：现状盘点（字段/数据 → 表/工具/接口 → 是否可用）

> 「是否可用」只描述**读侧现在能不能拿到**；`部分有` = 有数据但缺批量/缺历史/口径有坑；越靠后的备注就是复核位置。

| # | 字段 / 数据 | 落点（表 / 文件:行 / 工具） | 是否可用 | 备注 |
|---|---|---|---|---|
| A1 | 证券主数据：代码/名称/市场/细分板块/ST/上市日/状态/流通股本 | 表 `securities`；`models.py:39-65`；`GET /market/search`、`stock_get(q=)` | ✅ 有列 | `is_st/name/market/board` **仅 INSERT 时写**，存量行不刷新（`sync_repository.py:4164-4213`）；无 `delist_date / is_suspended / industry_code` |
| A2 | 日线 OHLCV + 成交额 + 涨跌幅 | 表 `kline_daily`；`models.py:68-108`；`kline_get`、`/market/kline` | ✅ 有 | 主存不复权原价；每日 ~5575 行（`docs/pattern-screening.md:165`） |
| A3 | 复权价 / 复权因子 | 表 `kline_daily.adj_*/hfq_*`；`models.py:96-104` | ❌ 空列 | 采集侧不写，`adj_close` 全库 NULL（`docs/data-model.md:778-779`）；无 `adj_factor`、无除权除息日历 |
| A4 | 换手率 turnover_rate | 派生：`marketdata/domain/turnover.py:29`；`db_ranking.py:200`、`sync_repository.py:3246` | ✅ 当日可算 | 口径 `volume(股) ÷ securities.float_shares(股)`，缺一侧为 NULL；历史日回放用的是**最新股本快照**，不是当日股本（`docs/data-model.md:56` 已自认偏差） |
| A5 | 量比 volume_ratio | 仅实时：`eastmoney.py:2259`（ulist `f10`）→ `stock_get.extras` | ⚠️ 部分有 | **不入库、无历史、无批量**；N 日量比需自算 `volume / avg(volume,N)`（`analysis/domain/patterns.py` 只对 6 个条件内部算过） |
| A6 | 市盈率 pe_ttm / 市净率 pb / 流通市值 / 总市值 | 仅实时：`eastmoney.py:2260-2263`（`f9/f23/f21/f20`）→ `stock_get.extras` | ⚠️ 部分有 | 同上：逐只、实时、无历史。全市场估值筛选**当前不可行** |
| A7 | 主力净流入 main_net / 超大/大/小单净额与占比 | 表 `stock_flow`；`models.py:692-708`；`GET` 无独立接口（只作为候选池/板块聚合的输入） | ✅ 有（日频全市场） | 每日 15:20 采全市场（`docs/collection-schedule.md:34`；`sync_runner.py:247-264` 以当日 `kline_daily` 全体代码为 universe）；**缺 mid_net**、无量比、无 N 日聚合字段 |
| A8 | ST 判定 | `securities.is_st`（不刷新）+ `stock_get.traits.is_st`（实时名称推导 `get_profile.py:74`）+ `shared/kernel/trading_rules.is_st` | ⚠️ 部分有 | 当前值可用；**无历史区间表**（全仓 grep 无 `dim_stock_status_history/status_history`）；库内列不可信 |
| A9 | 上市板块 main/gem/star/bj | `shared/kernel/trading_rules.board_of`（代码前缀）+ `securities.market`；`get_profile.py:73` | ✅ 有 | 代码前缀判定，稳定；`securities.market` 为中文口径（主板/创业板/科创板/北交所） |
| A10 | 概念归属 + 是否动态板块 | 表 `sector_member` + `sector_meta` + `sector_daily`；`db_stock_sectors.py`；`stock_get.concepts`；另有 `stock_theme.themes`（f129 概念串，日更） | ✅ 有 | 概念成分**周更**（`docs/collection-schedule.md:40`）；`dynamic` 是按名称关键词现算（`sector_flow_local.py:54-80,196`），不是落库标记 |
| A11 | 涨停身份：首封/末封/炸板次数/封单额/连板数/涨停统计 | 表 `zt_pool`（`models.py:185-218`）；`stock_get.limit_up`、`pool_get`、`limit_up_ladder_get` | ✅ 有 | 15:05 后为最终版；`limit_days` 即 `board_count`；`zt_stat` 为「N日M板」 |
| A12 | 涨停/炸板/跌停池 | 表 `zt_pool/zb_pool/dt_pool`；`pool_get(kind=zt\|dt\|broken)`、`emotion_get` | ✅ 有 | 每日 15:05；`zb_pool.open_times` 为炸板次数 |
| A13 | 龙虎榜：上榜原因/买卖额/净额/机构/席位/画像 | `lhb_record`（`models.py:533-565`）、`lhb_seat`、`lhb_stock_stat`（`:808`）、`lhb_seat_stats`、`lhb_alias_profile`；`dragon_tiger_get` 四视图 | ✅ 有 | 盘后 ~19:20 落库；机构/北向净额在派生表；多记录不可按 code 去重 |
| A14 | 板块行情/资金/涨停数 | `sector_daily`（`models.py:281-311`）、`sector_flow_daily`（`:314-335`）、`sector_flow_tick`（`:424-448`）；`sector_board_get`、`sector_flow_get`、`sector_pool_get`、`sector_water_get`、`sector_flow_history_get` | ✅ 有 | 板块级齐全；`sector_daily.zt_count` 原列恒 NULL，但读路径用 `zt_pool ∩ sector_member` 现算（`sync_repository.py:3005-3008,3016-3025`） |
| A15 | 分钟线 | 表 `kline_minute`（`models.py:642-659`）只覆盖三池∪持仓∪自选（≤800 只、60 天）；`minute_get` | ⚠️ 部分有 | **全市场分钟线不在容量内**（`docs/data-model.md:397`）；盘中读上游逐只 |
| A16 | 龙虎榜 20 日累计 / 上榜天数 | 原料有（`lhb_record` 按 `code+trade_date`），无聚合字段/接口 | ⚠️ 部分有 | `lhb_stock_stat` 是**单日**口径；`lhb_on_board_days_20` 需新查询 |
| A17 | 财务：ROE/营收/净利/毛利/净利率/负债率/现金流/报告期/公告日 | 无表、无采集器、无接口 | ❌ 缺 | 全仓 grep `roe/revenue_yoy/gross_margin/debt_ratio/report_date` 无业务实现 |
| A18 | 估值历史：pe_ttm/pb 时间序列 | 无 | ❌ 缺 | 只有逐只实时 |
| A19 | 股东/机构/北向持股 | 无 | ❌ 缺 | 无十大股东、基金持仓、北向持股比例；`margin` 只有市场级 |
| A20 | 个股两融（融资余额/买入额） | `margin_trade_daily`（`models.py:711`）只有市场级（`docs/data-model.md:588-595`） | ❌ 缺（个股） | 表在，但粒度是全市场，不是每只股票 |
| A21 | 除权除息 / 分红送转日历 | 无 | ❌ 缺 | 无事件表/公告数据；`analysis/domain/scoring.py:142` 的「高送转」只是概念板块风格词，不是事件数据 |
| A22 | 行业中性化 / 行业内排名 | 无；`relative_strength` 只给全市场 RS 分位（`docs/relative-strength.md:31-32`） | ❌ 缺 | 无 `rank_pct_in(x, industry)` |
| A23 | 竞价快照 | `auction_daily`（`models.py:504`）；`auction_get`、`/market/auction-board` | ✅ 有 | 09:25 一次全市场，不可回补 |
| A24 | 情绪 / 题材榜 / 涨停原因 / 封单时序 | `emotion_daily`、`market_intraday`、`theme_daily`、`stock_theme`、`zt_reason`、`seal_snapshot`；`emotion_get`、`zt_reasons_get`、`seal_snapshot_get` | ✅ 有 | 情绪与题材为派生/聚合表 |
| A25 | 指数 / 外盘 / 相对强度 / 候选池打分 | `index_kline`、`overseas_kline`、`relative_strength`、`candidates`；对应 MCP/工具 | ✅ 有 | 候选池是 8 维打分派生表，不是通用筛选 |
| A26 | 全市场横截面批量取任意字段 | 无通用接口 | ❌ 缺 | 详见 §3；这是选股引擎第一硬缺口 |

### 2.1 MCP / REST 面（与选股直接相关的部分）

- **MCP 共 90 工具**（`backend/tests/test_mcp_tools_inventory.py:44`），行情类可用工具：`quote_get`、`kline_get`、`minute_get`、`pool_get`、`limit_up_ladder_get`、`dragon_tiger_get`、`sector_flow_get`、`sector_water_get`、`emotion_get`、`auction_get`、`stock_get`、`ranking_get`、`index_snapshot_get`、`sector_board_get`、`sector_pool_get`、`zt_reasons_get`、`sector_members_get`、`seal_snapshot_get`、`relative_strength_get`、`sector_profile_get`、`sector_flow_history_get`、`calendar_get`。
- **不存在 `screen.*` 任何工具**；`screen.query / screen.fields / screen.explain / screen.backtest / screen.save / stock.profile / data.health` 全部未落地。
- **最接近选股的 REST 只有两条**：`GET /api/v1/market/ranking`（`routes.py:485`）与 `GET /api/v1/analysis/patterns`（`analysis/api/routes.py:86`，**无对应 MCP 工具**）。
- **批量行情上限 50 只/次**（`get_quote.py:30,75`；`routes.py:75-78` 注明「一次最多 50 只」）——不是全市场接口。

---

## 3. 专项：「全市场横截面批量接口」现状核实

结论：**不存在「一次拉全市场某字段」的通用接口**。现有 5 条近似路径，各自的能力边界如下：

| 路径 | 覆盖 | 字段 | 限制 | 证据 |
|---|---|---|---|---|
| `ranking_get` / `GET /market/ranking` | 全市场当日截面（~5575） | code/name/price/change_pct/volume/amount/turnover_rate | 只能按 4 个字段排序；REST `page_size ≤100`、MCP `≤200`，翻完要 28–56 次；**不含量比/PE/PB/资金** | `db_ranking.py:66-92`；`get_ranking.py:12-14`；`mcp_server.py:1668-1674` |
| `GET /analysis/patterns` | 全市场当日 + 窗口（一次装进内存） | 派生：`change_pct/volume_ratio(自算)/amount/close/hit_count` + 6 条件命中 | **6 个硬编码条件**、无 DSL、REST only、无 MCP 工具；一次 0.6–2.6s | `pattern_repository.py:96-116`；`patterns.py:104-227`；`pattern-screening.md:31` |
| `sector_flow_tick`（盘中） | 全市场（盘中周期拍，~5570 行/拍） | price / change_pct / amount / main_net | 只落 4 列；**保留 5 天**；盘中口径（非收盘定格） | `models.py:424-448`；`docs/collection-schedule.md:53` |
| `stock_flow`（日频） | 全市场当日 | main_net/main_pct/super/big/small(±pct) | 只落 8 列；无独立读接口（只被板块/候选池聚合消费） | `models.py:692-708`；`sync_runner.py:247-264` |
| `auction_daily`（09:25） | 全市场 | 竞价价/量/额/昨收/涨跌幅 | 一天一次、不可回补、只此 1 个时点 | `docs/collection-schedule.md:237-254` |

**判断**：把「全市场 × 某字段」做成一次查询在技术上已经可行（`kline_daily` 有 `trade_date` 索引且 INCLUDE 了 close/change_pct/amount/volume，`models.py:79-87`；`patterns` 已证明一次装全市场窗口只需秒级），缺的是**参数化的查询接口 + 事实表字段**，不是数据库能力。

---

## 4. 表 B：同花顺「问财/选股」指标对标

参数形态简写：`阈值` = 单值与比较符（`= != > >= < <=`）；`区间` = `between/两个比较符`；`N日` = 窗口函数（`avg/sum/count/max/min/change/新高`）；`多选` = `in/not_in`；`包含` = 字符串 `contains`；`排名` = 全市场/行业内分位。

### 4.1 行情指标（截图 7.png 直接列出）

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 行情 | 股价（现价/收盘/开盘/最高/最低/昨收） | 阈值、区间 | ✅ 已有 | `kline_daily` OHLC；`quote_get` 实时 |
| 行情 | 涨跌幅 | 阈值、区间 | ✅ 已有 | `kline_daily.change_pct`（ratio） |
| 行情 | 振幅 | 阈值 | ✅ 可算（无字段） | `(high-low)/prev_close` 可自算，无现成接口 |
| 行情 | 换手率 | 阈值、区间、N日均值 | ✅ 已有 | `turnover.py:29`；「换手率 < 5日均换手率」需窗口聚合 |
| 行情 | 量比 | 阈值、区间（截图示例 `>0.5 且 <5`） | ⚠️ 部分有 | 实时逐只 `f10`；无库/无批量 |
| 行情 | 成交量 | 阈值、N日均量 | ✅ 已有 | `kline_daily.volume` |
| 行情 | 成交额 | 阈值、N日区间日均（截图示例「3天日均成交额>3亿」） | ✅ 已有 | `kline_daily.amount`；N 日均值需聚合 |
| 行情 | 委比 | 阈值 | ❌ 缺 | `quote_book` 只覆盖 ≤50 只 tick，且无现成委比计算/接口 |
| 行情 | 大单 | 阈值 | ⚠️ 部分有 | `stock_flow.big_net/big_pct` 有；逐笔大单明细无 |
| 行情 | 主力资金 | 阈值、区间、N日 | ✅ 已有（当日） | `stock_flow.main_net/main_pct`；N 日需聚合 |
| 行情 | 涨跌停 | 布尔、N日内次数（截图示例「近20交易日涨停次数>=1」） | ✅ 已有 | `kline_daily` 算涨停价 + `zt_pool` 事实；N 日计数需聚合 |
| 技术 | 均线 MA（5/10/20/60/120/250） | 阈值、交叉、多选 | ⚠️ 部分有 | 仅 `above_ma5/10/20` 三个条件（`patterns.py:104`）；无通用 `ma(x,n)` |
| 技术 | MACD（DIF/DEA/柱） | 阈值、金叉/死叉 | ❌ 缺 | 全仓无实现 |
| 技术 | KDJ（K/D/J） | 阈值、金叉/死叉 | ❌ 缺 | 全仓无实现 |
| 技术 | RSI（6/12/24） | 阈值（超买/超卖） | ❌ 缺 | 全仓无实现 |
| 技术 | BOLL（上/中/下轨） | 阈值、突破 | ❌ 缺 | 全仓无实现 |
| 技术 | 经典 K 线形态 | 多选（形态名） | ⚠️ 部分有 | 只有 `first_yin`（首阴）、`pullback_to_ma`（回踩）两个 | 
| 技术 | N 日新高/新低 | 阈值（W 日） | ⚠️ 部分有 | `volume_breakout` 内含「前 W 日最高收盘」判断；无独立字段 |
| 技术 | 连涨/连跌天数 | 阈值 | ❌ 缺 | 可算，无实现 |
| 技术 | 箱体/振幅（N 日） | 阈值、N日 | ⚠️ 部分有 | 可算，无字段/接口（v2 §5 `box_amplitude_20/box_position_20` 未落地） |
| 技术 | 筹码分布（获利比例/集中度/平均成本） | 阈值 | ❌ 缺 | 无筹码数据、无算法 |
| 技术 | 牛熊线 | 阈值 | ❌ 缺 | 无实现 |
| 技术 | 阶段表现 / 跑赢大盘 | N日、阈值、排名 | ⚠️ 部分有 | `relative_strength_get` 给窗口 1–250 的 RS / `rs_percentile` / `rank`；不是通用「跑赢大盘」条件 |

### 4.2 基本面 / 财务 / 估值（截图 6.png 直接列出）

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 估值 | 市盈率（TTM/静态/动态） | 阈值、区间 | ⚠️ 部分有 | 实时 `stock_get.extras.pe_ttm`（f9）；无历史/无批量 |
| 估值 | 市净率 | 阈值、区间 | ⚠️ 部分有 | 实时 `pb`（f23）；同上 |
| 估值 | 市销率 / 市现率 † | 阈值 | ❌ 缺 | 无字段无采集 |
| 估值 | 股息率 | 阈值 | ❌ 缺 | 需分红数据，缺 |
| 估值 | 总市值 / 流通市值 | 阈值、区间 | ⚠️ 部分有 | 实时 `total_cap/float_cap`（f20/f21）；`securities.float_shares × close` 可自算流通市值（日频、全市场），总市值不可 |
| 估值 | 总股本 / 流通股本 | 阈值 | ⚠️ 部分有 | 只有 `securities.float_shares`（流通股本，周更）；总股本缺 |
| 财务 | 净利润 | 阈值、区间、同比 | ❌ 缺 | 无财务表 |
| 财务 | 营业收入 | 阈值、区间、同比 | ❌ 缺 | 同上 |
| 财务 | 营收增长率 / 净利润增长率 | 阈值 | ❌ 缺 | 同上 |
| 财务 | 毛利率 / 净利率 | 阈值 | ❌ 缺 | 同上 |
| 财务 | 净资产收益率 ROE | 阈值 | ❌ 缺 | 同上（截图 HOT） |
| 财务 | 总资产收益率 ROA † | 阈值 | ❌ 缺 | 同上 |
| 财务 | 资产负债率 | 阈值 | ❌ 缺 | 同上 |
| 财务 | 每股收益 / 每股净资产 / 每股现金流 | 阈值 | ❌ 缺 | 同上 |
| 财务 | 股东户数 | 阈值、变化 | ❌ 缺 | 同上 |
| 财务 | 报告期 / 公告日 | 阈值、时间窗 | ❌ 缺 | 同上（回测防未来函数必需） |
| 财务 | 业绩预告（预增/预亏）† | 多选、阈值 | ❌ 缺 | 无公告数据 |

### 4.3 资金面

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 资金 | 主力净流入（当日） | 阈值、区间 | ✅ 已有 | `stock_flow.main_net` 全市场日频 |
| 资金 | 超大单/大单/小单净额与占比 | 阈值 | ✅ 已有 | `stock_flow.super_*/big_*/small_*` |
| 资金 | 中单净额 | 阈值 | ❌ 缺 | `stock_flow` 无 `mid_*`（东财 ulist 只取 4 档） |
| 资金 | 主力净占比 | 阈值 | ✅ 已有 | `stock_flow.main_pct` |
| 资金 | 近 3/5/10 日主力净流入 | N日、阈值 | ⚠️ 部分有 | 原料齐（按日 `stock_flow`），无聚合字段/接口 |
| 资金 | 北向资金 / 北向持股 | 阈值、N日 | ❌ 缺 | 北向净买入 2024-08 起停发（`docs/data-model.md:596-598` 明确删列）；持股比例从未有 |
| 资金 | 融资余额 / 融资买入额（个股） | 阈值 | ❌ 缺 | 只有市场级 `margin_trade_daily` |
| 资金 | 连续 N 日资金净流入 | N日、阈值 | ⚠️ 部分有 | 可算，无实现 |

### 4.4 龙虎榜

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 龙虎榜 | 是否上榜 / 上榜次数 / 上榜天数 | 布尔、N日、阈值 | ⚠️ 部分有 | `dragon_tiger_get(view=board)` 当日；N 日聚合无接口 |
| 龙虎榜 | 净买额 / 买入额 / 卖出额 | 阈值、区间 | ✅ 已有 | `lhb_record.net_buy/buy_amt/sell_amt` |
| 龙虎榜 | 机构净额 | 阈值 | ✅ 已有 | `lhb_stock_stat.inst_net_amt`（单日） |
| 龙虎榜 | 北向净额 | 阈值 | ✅ 已有（单日） | `lhb_stock_stat.north_net_amt`（沪深股通席位口径；北交所无席位） |
| 龙虎榜 | 游资/知名席位 | 多选、阈值 | ✅ 已有 | `lhb_seat.alias/grade`、`lhb_seat_stats`、`lhb_alias_profile` |
| 龙虎榜 | 席位画像/胜率 | 排名、阈值 | ✅ 已有 | `lhb_seat_stats.ret1_mean/win1/...`；90 日窗口 |
| 龙虎榜 | 上榜原因 | 多选 | ✅ 已有 | `lhb_record.reason` |

### 4.5 板块 / 行业 / 概念 / 地区

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 板块 | 所属行业 / 概念 / 地区 | 多选（in/not_in） | ✅ 已有 | `sector_member`（概念/行业）+ `stock_theme.industry/region/themes`（日更） |
| 板块 | 板块涨幅 | 阈值 | ✅ 已有（板块级） | `sector_flow_daily.change_pct` |
| 板块 | 板块主力净流入 | 阈值 | ✅ 已有（板块级） | `sector_flow_daily.main_net` |
| 板块 | 板块涨停家数 | 阈值 | ✅ 已有（板块级） | 读路径 `zt_pool ∩ sector_member` 现算（`sync_repository.py:3016`） |
| 板块 | 所属板块最强涨幅/资金/涨停数（**个股×板块联查**） | 阈值、N日 | ⚠️ 部分有 | 原料齐（`sector_member × sector_flow_daily`），**无接口**；v2 `sector_change_pct_max` 未落地 |
| 板块 | 板块强度 / 排名 | 排名、阈值 | ✅ 已有 | `sector_daily.rank_pct/share/crowd`；`sector_board_get(sort=share\|change\|zt)` |
| 板块 | 动态板块（昨日涨停/高换手/连板） | 布尔 | ✅ 已有（现算） | `is_dynamic_board` 关键词判定（`sector_flow_local.py:54-80`）；`stock_get.concepts[].dynamic` |
| 板块 | 概念数量 | 阈值 | ⚠️ 部分有 | `stock_get.concept_count` 单只；全市场无 |
| 板块 | 板块成分/权重 | 多选 | ✅ 已有 | `sector_member`（`weight` 暂空） |

### 4.6 事件 / 特色（截图 8.png 直接列出）

| 分类 | 指标 | 参数形态 | 项目现状 | 证据 / 备注 |
|---|---|---|---|---|
| 事件 | 增减持 | 多选、N日 | ❌ 缺 | 无公告/股东数据 |
| 事件 | 国家队持股 † | 布尔、阈值 | ❌ 缺 | 无十大股东/机构持仓 |
| 事件 | 解禁 | 时间窗、阈值 | ❌ 缺 | 无解禁日历 |
| 事件 | 高送转 | 布尔、N日 | ❌ 缺 | 无事件/公告表；`analysis/domain/scoring.py:142` 的「高送转」只是概念板块风格词，不是可筛事件 |
| 事件 | 定向增发 | 布尔、N日 | ❌ 缺 | 无公告数据 |
| 事件 | 机构评级 | 多选、阈值 | ❌ 缺 | 无研报/评级数据 |
| 事件 | 市场关注度 / 活跃度 | 排名、阈值 | ❌ 缺 | 无热度/关注度数据 |
| 事件 | 风险（立案/处罚/退市风险） | 布尔、多选 | ❌ 缺 | 只有新闻 `severity` 关键词提示（`news_severity.py`），非结构化事件 |
| 事件 | 模拟赛高手选股 | —（产品活动） | — | 同花顺自有活动，不是数据指标，不建议对标 |
| 属性 | 市场板块（主板/创业板/科创板/北交所） | 多选 | ✅ 已有 | `board_of` / `securities.market` |
| 属性 | ST / *ST | 布尔、包含 | ⚠️ 部分有 | 当前值可用；历史区间缺 |
| 属性 | 次新 / 上市天数 | 阈值、N日 | ⚠️ 部分有 | `securities.listed_date` 可算 `list_days`；但存量行上市日只补 NULL、不更新（对已入库正确） |
| 属性 | 停牌 | 布尔 | ❌ 缺 | 无 `is_suspended`；只能用「当日无 bar」推断（`get_snapshot.py:580` 明确「可能是停牌，也可能是日线尚未采到，不能据此断停牌」） |
| 属性 | 退市 | 布尔 | ⚠️ 部分有 | `securities.status` 有 active/delisted，但无刷新任务 |
| 属性 | 名称包含/不包含 | 包含（截图示例「股票简称不包含 st / *st」） | ⚠️ 部分有 | `securities.name` 有；但存量行不刷新 |
| 属性 | 股价/市值区间 | 区间 | ⚠️ 部分有 | 股价可；市值见 4.2 |

---

## 5. 表 C：数据缺口清单（按优先级）

> 层级口径：**维度表**、**事实表**、**采集器**、**接口**、**查询引擎**（新增一层能表达「有表达但没执行」）。

| 优先级 | 缺口 | 缺的层 | 影响 | 建议 |
|---|---|---|---|---|
| **P0-1** | 全市场横截面参数化查询（任意字段 × 条件 × 排序 × 分页，一次返回 ~5500） | 查询引擎 + 接口 | 没有它，任何指标都只能逐只/翻页拼，选股引擎不成立；v2 目标「单次 ≤3s」无从谈起 | 在 `analysis` 或新 `screening` 域做「装截面 + 谓词 + 分页」；参考 `pattern_repository.py:96-116` 的全市场装窗口实现，把 6 个硬编码条件扩成字段目录 + 通用算子 |
| **P0-2** | `pe_ttm / pb / volume_ratio / total_cap` 落库（日频、全市场） | 事实表 + 采集器 | 估值/量比类指标全不可筛；这三项恰好是问财最常用入口 | 现有 `float-shares` 任务已用全市场 `clist`（`sync_securities.py`）；同一次请求追加 `f9/f23/f10/f20`（字段可用性需实测确认），落一张日频估值表；注意 `f9/f23` 只有当日值，历史需从上线日开始攒 |
| **P0-3** | 维度表刷新：`securities.name/market/board/is_st` 对存量行不更新 | 维度表 + 采集器 | ST 变更、改名、板块调整在库里永远停留在首次入库值；「排除 ST」会漏排 | 在 `sync_security_master` 的 update 分支补 `name/market/board/is_st`（现只更新 `float_shares/listed_date`，`sync_repository.py:4191-4213`）；ST 需 08:30 + 15:05 两次（v2 §3.1） |
| **P0-4** | 历史 ST 区间表 `dim_stock_status_history` | 维度表 | 回放历史日会用错 ST，验收标准 §8.4 直接失败 | 新建 `(code, start_date, end_date, is_st, name)`；全仓现无此表（grep `status_history` 零命中） |
| **P1-1** | 财务事实表 `fact_finance`（ROE/营收/净利/毛利/净利率/负债率/OCF/报告期/公告日） | 事实表 + 采集器 | 财务成长类、PE+ROE 组合验收（§8.1）不可做 | 需新增东财 datacenter 财务端点适配器；按 `报告期 + 公告日` 双时间戳存，回测按 `announce_date` 防未来函数 |
| **P1-2** | 通用派生表达式（`ma/avg/max/min/std/sum/change(...,N)`、`rank_pct`、`rank_pct_in(industry)`） | 查询引擎 | 均线、N 日涨幅、N 日均量、全市场分位等全部缺表达 | 与 P0-1 同一片：字段目录里区分「原始字段/派生字段」，派生在查询层统一算；`rank_pct` 的现成参照是 `relative_strength` 的 `rs_percentile` 算法 |
| **P1-3** | 板块 → 个股联查字段（所属最强概念涨幅/资金/涨停数、概念数量） | 查询引擎（原料已有） | v2 示例「所属概念涨幅<2%」不可表达 | 用 `sector_member × sector_flow_daily` 在查询层做 `max/any` 聚合；原料齐，只缺字段 |
| **P1-4** | 复权：`adj_close/adj_factor` 回填 + 分红送转日历 | 事实表 + 采集器 | 均线/箱体遇除权误判；回测收益失真 | 先补 `adj_*` 写入（现列存在但全 NULL），再补除权除息事件表；`adj_factor` 优先于「源侧前复权」 |
| **P1-5** | 龙虎榜 N 日聚合字段（`lhb_on_board_days_20`、20 日净买额） | 查询引擎（原料已有） | 验收 §8.3「近20日龙虎榜净买额>0」不可直接表达 | 基于 `lhb_record(code, trade_date)` 聚合；注意多记录不可简单按 code 去重（`models.py:536-539`） |
| **P1-6** | 「human 选股」事件 + 结构化回调通道 | 接口 / 事件 | 前端一句话选股链路端到端不通 | 事件中枢现只有 `human.directive`（聊天正文）与 `agent.reply`（消息），无结构化参数回传；需要新事件类型（或 `human.directive` 的 payload 契约）+ 前端可读的回执/查询 |
| **P2-1** | 股东/机构持仓/北向持股比例 | 事实表 + 采集器 | 国家队持股、机构持仓、北向类指标全缺 | 东财/交易所股东与持仓端点，按季度/日频；注意北向净买入 2024-08 起停发 |
| **P2-2** | 个股两融（融资余额/融资买入额） | 事实表 + 采集器 | 「融资余额」类指标只能给市场级 | 现有 `margin` 走 `RPTA_RZRQ_LSHJ` 市场表；个股两融需另一个端点 |
| **P2-3** | 事件类数据（增减持/解禁/高送转/定增/机构评级/风险） | 事实表 + 采集器 | 截图里「特色指标」整组不可用 | 公告/研报数据源；建议先做「解禁 + 增减持」两项（与选股相关性最高） |
| **P2-4** | 筹码分布 / 牛熊线 / 经典 K 线形态库 | 查询引擎 + 算法 | 技术面特色指标缺 | 筹码分布需要逐笔或成本分布估算，成本最高；建议最后做 |
| **P2-5** | 全市场分钟线 / 委比 | 事实表 + 采集器 | 只影响分钟级形态，与日频选股非同一优先级 | v2 非目标已排除分钟级实时扫描，建议明确不做 |
| **P2-6** | 行业中性化 / 行业内排名 | 查询引擎 + 维度 | `rank_pct_in(x, industry)` 缺 | 依赖 `sector_member` 行业分类与 P0-1 查询层；可用现有 `sector_member` 的申万/东财行业 |

---

## 6. 对 v2 §3.3 的逐项核对结论（压缩版）

| v2 声称 | 核实 | 修正 |
|---|---|---|
| `quote_get`：price/change_pct/volume/amount/high/low/open/limit_up/limit_down | ✅ 真 | 无 turnover_rate/volume_ratio |
| `kline_get`：OHLCV，qfq/hfq/none | ✅ 真 | `qfq/hfq` 读的是 `adj_*/hfq_*`，**但 `adj_close` 文档明确全库 NULL（`docs/data-model.md:778`）、`hfq_*` 也没有写入路径**，实际只有 `none` 有值 |
| `stock_get.extras`：turnover_rate/volume_ratio/pe_ttm/pb/float_cap/total_cap/main_net | ✅ 真（逐只实时） | 全部来自东财 `ulist`（`eastmoney.py:2252-2264`），**不入库**；`main_net` 另有 `stock_flow` 全市场日频，v2 低估了 |
| `stock_get.traits`：board/is_st/industry | ✅ 真 | `is_st` 是名称推导、`board` 是代码前缀；`industry` 来自实时 `extras.f100`，缺了就回落涨停池板块名 |
| `stock_get.concepts`：board_code/board_name/kind/dynamic | ✅ 真 | `board_name` 来自 `sector_meta`（`sector_member.board_name` 全空）；`dynamic` 是关键词现算 |
| `stock_get.limit_up`：first/last_seal_time/break_count/seal_amount/board_count/zt_stat | ✅ 真 | 字段名是 `first_limit_time/last_limit_time`，`limit_days` 即连板数 |
| `dragon_tiger_get`：原因/买卖额/净额/机构/北向/席位/画像 | ✅ 真 | 北向只有沪深股通席位口径；北交所无席位 |
| `sector_board_get / sector_flow_get`：change_pct/main_net/zt_count/up/down/crowd | ✅ 真 | `change_pct/main_net` 来自 `sector_flow_daily`，`crowd` 来自 `sector_daily`，`zt_count` 现算 |
| `pool_get / emotion_get`：三池全量、连板高度、炸板率 | ✅ 真 | `sprint` 只支持当日 |
| `minute_get`：分时 | ✅ 真（逐只/上游） | 本地 `kline_minute` 只覆盖 ≤800 只重点股 |
| **缺失**：财务明细 | ✅ 属实 | 且比 v2 说的更严重：**连 PE/PB 历史都没有** |
| **缺失**：历史 ST 状态 | ✅ 属实 | 另外「当前值」也不刷新 |
| **缺失**：除权除息事件 | ✅ 属实 | 并且 `adj_*` 是空列，不是「有 adj_factor 只是缺日历」 |
| **缺失**：股东/机构持仓 | ✅ 属实 | 北向持股比例、十大股东、基金持仓都没有 |
| **缺失**：行业内中性化 | ✅ 属实 | 但 `relative_strength` 有全市场分位，可复用算法 |
| **缺失**：全市场横截面批量接口 | ✅ 属实 | 见 §3；数据库与全市场装窗口能力已有，缺参数化接口 |

---

## 7. 证据索引（可 grep 复核）

- 证券主数据表：`backend/app/marketdata/infrastructure/models.py:39-65`
- 存量行不刷新：`backend/app/marketdata/infrastructure/sync_repository.py:4135,4164-4213`
- 日线：`models.py:68-108`；复权空列证据：`docs/data-model.md:778-779`
- 换手率纯函数：`backend/app/marketdata/domain/turnover.py:29`；读侧用法：`db_ranking.py:200`、`sync_repository.py:3246`
- 个股附加字段实时来源：`backend/app/marketdata/infrastructure/eastmoney.py:488-507,2252-2264`
- `StockExtras` 字段：`backend/app/marketdata/domain/models.py:139-164`
- `stock_get` 聚合：`backend/app/marketdata/application/get_profile.py:49,69-83,90-117`
- 个股资金流表：`models.py:692-708`；全市场采集：`backend/app/marketdata/application/sync_runner.py:247-264`；调度 15:20：`docs/collection-schedule.md:34`
- 板块表：`models.py:281-311`（`sector_daily`）、`:314-335`（`sector_flow_daily`）、`:338-348`（`sector_member`）、`:424-448`（`sector_flow_tick`）
- 板块涨停数现算：`sync_repository.py:2989,3005-3008,3016-3025`
- 三池：`models.py:185-234`；涨停原因：`:262-278`
- 龙虎榜：`models.py:533-565`（record）、`:567-592`（seat）、`:808`（stock_stat）
- 分钟线：`models.py:642-659`；容量说明：`docs/data-model.md:397`
- 两融市场级：`models.py:711`；`docs/data-model.md:588-610`
- 形态筛选条件注册：`backend/app/analysis/domain/patterns.py:104-227`；全市场装窗口：`backend/app/analysis/infrastructure/pattern_repository.py:96-116`；路由：`backend/app/analysis/api/routes.py:86`
- 排行：`backend/app/marketdata/application/get_ranking.py:12-14`；`db_ranking.py:41-92`；REST `backend/app/marketdata/api/routes.py:485`；MCP `backend/app/agent/api/mcp_server.py:1668-1674`
- 批量行情上限：`backend/app/marketdata/application/get_quote.py:30,75`
- MCP 工具总数：`backend/tests/test_mcp_tools_inventory.py:44`
- 动态板块判定：`backend/app/marketdata/application/sector_flow_local.py:54-80,196`
- 相对强度分位：`docs/relative-strength.md:31-32`
- 无财务/无历史 ST：全仓 grep `roe|revenue_yoy|gross_margin|debt_ratio|report_date|announce_date`、`status_history|dim_stock` 均无业务实现

---

## 8. 限制与未验证

1. **截图只读到了目录与示例**：6–10.png 的 OCR 有少量识别噪声（如「大单」「特色匕」），指标全集按公开产品形态补齐，标 † 的未经实测；同花顺版本迭代快，落地前应以对方当前页面为准。
2. **未连库实测行数**：本文行数/覆盖率引自 `docs/`（如 5575 只、5570 只），未在本机连库 `SELECT count(*)` 复核。
3. **未评估性能**：P0-1 的「≤3s」是 v2 目标，本文未做基准；`pattern-screening.md:163-184` 的全市场实测（0.6–2.6s，装 30 根窗口 2.84s）只能作参考。
4. **未评估采集成本**：P0-2 若新增全市场日频 `clist` 取估值字段，需与现有 15:15 `float-shares` 合并请求，避免重复打上游；本文未核算。
5. **一句话选股的事件契约未设计**：只指出缺「human 选股」事件与结构化回调，具体 payload / 权限 / 超时未展开（属于后续设计片）。
