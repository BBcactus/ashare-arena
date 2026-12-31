---
title: 术语表
aliases: [Glossary, 术语]
status: stable
updated: 2026-12-24
tags: [doc/reference, domain/shared]
code_anchor: []
---

# 术语表（Glossary）

**用户、主体、Agent、资金账户** 各自使用服务端生成的 UUID。用户账号控制登录，principal 承载鉴权和资金归属，agent 承载执行身份，资金账户承载委托及账务。用户 JWT 的 sub 和 uid 分别标识 principal 和用户账号。

> 本项目所有代码、文档、prompt、数据库字段，一律以本表为准。**禁止自造同义词。** 新增术语必须先在这里登记，再写代码。

---

## 一、交易域（marketdata / trading / analysis）

| 术语 | 定义 | 禁止别名 |
|---|---|---|
| **涨停** | 当日涨幅触及涨停限制（主板±10% / 创业科创±20% / 北交±30%）；上市初期**无涨跌幅**的交易日（北交所首日、创业科创与主板注册制新股前 5 个交易日）没有涨停价，不算涨停，显示为「无涨跌幅」而不是 0 | 封板、板（仅在"封板"特指封单状态时用） |
| **涨停池** | 当日所有涨停股票集合，**15:05 后东财才给当日完整名单** | 涨停列表、涨停股池 |
| **炸板** | 曾触及涨停但收盘未封住 | 开板、破板 |
| **炸板池** | 当日所有曾涨停、收盘未封住的股票集合（带炸板次数/首次封板时间） | 炸板列表 |
| **跌停池** | 当日所有跌停股票集合（带连续跌停天数） | 跌停列表 |
| **强势股池** | 盘中涨幅 ≥7% 的股票集合，**只能实时抓、无法回查历史** | 强势池 |
| **连板** | 连续 N 个交易日涨停，N=连板数；首板=1，二板=2。字段：库列 `zt_pool.limit_days`、`candidates.board_count`、天梯 `max_days`；对外统一说 `board_count`。口径（停牌不打断、除权日按 `change_pct` 兜底、北交所涨停价向下取整/跌停价向上取整、上市初期无涨跌幅日不算涨停）见 `docs/data-model.md`「连板数口径」 | 连扳 |
| **天梯** | 按连板数分层排列的涨停梯队（最高板→首板） | 涨停梯队 |
| **首阴** | 涨停后第一个收阴线的交易日 | — |
| **形态筛选** | 按可组合的技术形态条件（站上均线 / 放量新高 / 首阴 / 回踩）筛全市场，返回代码/名称/板块/命中原因；REST `GET /analysis/patterns`，口径见 [pattern-screening](pattern-screening.md) | 选股器、技术选股 |
| **站上均线** | 当日收盘 ≥ N 日简单均线（含当日），相等算站上；N 默认 5/10/20 | 突破均线、上穿均线 |
| **放量新高** | 当日成交量 ≥ 前 N 日均量 × M（默认 N=5、M=2），且收盘 > 前 W 日最高收盘（默认 W=20）；量比等号命中，收盘持平不算新高 | 量价齐升、放量突破 |
| **回踩** | 涨停后 N 个交易日内，当日最低价 ≤ M 日均线且收盘 ≥ 该均线（触及但收盘不破） | 回抽、踩线 |
| **箱体突破** | 盘中扫描形态 `box_breakout_20`：现价**严格大于**最近 20 根**已完成**日线最高价（不含当日），且量比 ≥1.5、箱体振幅 3%–25%、成交额 ≥1000 万、非 ST；与「放量新高」不同（后者用收盘价与前 N 日均量，口径见 pattern-screening） | 平台突破、新高突破 |
| **箱体上沿（20 日）** | `box_high_20(T)=max(high[T-20..T-1])`，最近 20 个已完成交易日最高价；窗口不足 20 根不算 | 箱顶、压力位 |
| **箱体下沿（20 日）** | `box_low_20(T)=min(low[T-20..T-1])`，最近 20 个已完成交易日最低价 | 箱底、支撑位 |
| **箱体振幅** | `(box_high-box_low)/box_low`，比值（0.25 = 25%）；扫描阈值 0.03–0.25 | 箱体宽度 |
| **盘中扫描拍** | `screen-live` 任务的一次执行：取全市场快照 → 现算箱体 → 判形态 → 命中落 `screen_live_hit` → 发事件；默认 180 秒一拍，只连续竞价时段跑，间隔走 `collection.screen_live.interval_seconds` | 扫描轮次、tick 扫描 |
| **量比** | 当前成交量与过去 5 个交易日同时段均量之比（东财 `f10`，倍数）；快照缺该值时扫描跳过量比条件、记 gap，不放行 | 成交量比 |
| **打板** | 在涨停价排队买入的策略 | — |
| **贴板排队** | 涨停/跌停封板时按「封单量 + 区间成交量」推进的队列位置模型：委托排在当前封单量之后，每轮用累计成交量差分消耗前面的队列，排到队首才成交；开板即清空队列回到五档吃单。字段 `oms_order.queue_ahead`，口径见 [trading-engine](trading-engine.md) §5.1 | 排队撮合、封单队列、模拟队列 |
| **接力** | 买入连板股博次日溢价的策略 | — |
| **龙虎榜** | 每日披露的异动股票营业部买卖席位，**盘后当晚陆续公布**（通常 19:20 后才稳定） | 龙虎 |
| **龙虎榜席位** | 龙虎榜上单个营业部/机构专用/沪深股通通道的买卖金额，一张榜每侧最多 5 席；`seat_type` 分 `inst`/`north`/`normal`。有画像的席位带 `alias`（人工确认的游资名号，或 `source=auto:seat_name` 的展示别名）/ `grade`（S·A·B·观察池）/ `tags`（打法标签），**无画像为 `null`/`[]`**——没画像不等于「不是游资」，是没统计 | 席位、营业部 |
| **龙虎榜四净额** | 龙虎榜明细/派生的机构（`inst`）/北向（`north`）/活跃（游资，`S`·`A`·`B` 席位子集）/普通（`normal`，**含活跃**）净额，均为**前五席位口径**：跨买卖两榜按「完全相同行」去重后的 `seat.net` 之和，无该类席位为 `null`（不是 0）。**四列不可相加**（普通含活跃；极少数无席位行的记录上逐行净额和与记录净买额不等，差额即记录级净买额）。展示层与 `lhb_stock_stat` 的 inst/north/normal 同算法，见 [data-model](data-model.md) | 机构净额、北向净额、游资净额、普通净额 |
| **投资者分类行** | 东财「严重异常波动」榜（上榜原因含「严重异常期间」）不发行营业部席位、改发的投资者分类明细（自然人/中小投资者/其他自然人/机构投资者/沪股通投资者/深股通投资者），类别相互重叠（自然人 = 中小 + 其他自然人），**不是龙虎榜席位**，净额、营业部统计（`lhb_org`）、席位画像（`seat_stats`，含别名成员口径）与展示层 `seats_buy[]`/`seats_sell[]` 整行跳过；判据以 `seat_code=10000128629` 为准 | 分类行、伪席位 |
| **展示别名** | 从营业部全名机械派生的别名（券商简称 + 营业部地名，如「国信浙江互联网分」），只为让同一营业部的不同 `seat_code` 能归一；`lhb_seat_alias.source=auto:seat_name`、低 `confidence`，**不代表游资身份**，也不生成 `lhb_alias_profile`。人工确认的游资名号（章盟主/赵老哥…）仍是另一类 | 自动别名、机器别名 |
| **集合竞价** | 09:15–09:25（可撤单至 09:20，09:25 才定开盘价）与 14:57–15:00 | 竞价 |
| **连续竞价** | 09:30–11:30、13:00–14:57 | — |
| **板块水位** | 板块当下热度的横截面位置：`share`（成交额占同 kind 比）、`rank_pct`（当日 share 在同 kind 板块里的**横截面名次**，1=最高，不是「自身 60 日分位」）、`crowd`（share ÷ 前 5 个已收盘交易日 share 均值）、`share_delta`（当日 share − 上一已收盘交易日 share；缺前一日为 `None`，不补 0） | 板块热度、板块分位 |
| **盘中板块水位** | 交易日 09:30–15:00 由 `sector_flow_tick`（每 2 分钟全市场逐只快照）实时聚合的 share/crowd，`share` 分母 = 同 kind 全部板块成交额之和（与收盘同口径）；`crowd` 分母只用已收盘 `sector_daily` 的**前 5 个已收盘交易日**（不含当天）share 均值，历史不足给 null | 实时水位、盘中水位 |
| **相对强度 RS** | 个股窗口收益 − 基准窗口收益（**差值**，0.05 = 跑赢 5 个百分点），基准为所属一级行业等权或指定指数；配套 `rs_percentile`（同口径有效样本经验分位）与 `rank`（降序名次）。口径见 [relative-strength](relative-strength.md) | 强度值、超额收益、相对涨幅比（**不要**把 RS 当比值） |
| **情绪** | 由连板高度、涨停家数、炸板率等算出的市场投机温度，**代码算，不靠 agent 猜** | 情绪面 |
| **题材** | 涨停股的归因标签，**来自板块标签，涨停池本身没有"原因"** | 概念、板块（指代题材时统一叫"题材"） |
| **概念板块** | `sector_meta.kind='concept'` 的板块（华为概念/人形机器人/算力…），一个票可属 20–45 个；候选池打分里 `concept`/`concepts` 就是它。**与「行业板块」不是一回事**，禁止再写「题材」混指 | 概念、题材板块 |
| **行业板块** | 东财 hybk 行业（半导体/汽车零部/通用设备…），一只票只属一个；候选池 `sector`/`sector_zt` 是它 | 行业、sector |
| **龙头** | 板块/题材内连板高度最高、带动性最强的个股 | 龙一 |
| **候选池** | 每日涨停池按「龙头识别打分卡」8 维（概念/行业/封单/时间/高度/封板/换手/市值 + 资金流附加 ≤6 + 龙虎榜附加 ≤10）打分后的主板候选（`candidates` 表，按 `score` 降序）；**v5 起板块拆成概念 14 + 行业 8**，概念按占当日最强概念的比例分档、行业按绝对家数分档；**v6 起龙虎榜计分启用**：primary 记录的 `net_buy / accum_amount ≥ 5%` 且净买为正 → +10（净卖不扣分），当日榜 15:35 首评时未发布（0 分 + 理由注明）、20:30 落库后重评分纳入；派生数据，盘后可覆盖重算 | 龙头候选 |
| **龙头身份** | `judge_role` 的判定结果：真龙 / 空间板 / 卡位 / 跟风 / 补涨 / 伪龙头 / 观察；伪龙头 = 高位（≥3 板）但炸板≥2 或封单比<1.5%，总分 ×0.8 | 角色、role |
| **收盘废单** | A 股委托**当日有效**（券商 GFO 口径）：收盘后仍未成交的部分自动失效，状态 `expired`，日终作业 15:05 执行；与"撤单"（`cancelled`，人或 agent 主动）是两件事 | 过期单、失效单、日终撤单 |
| **未成交委托** | 状态为 `submitted` 或 `partial` 的委托（还有剩余股数在队列里等撮合） | 挂单、在途单、活动委托 |
| **账户维度** | 一笔资金/持仓/委托属于哪个**具体账户**（`account_id`）。一个 agent 可同时绑个人户与比赛户，仓位与日亏**按账户各自算不合并**；账户类工具都收可选 `account_id`，响应回显 `account_id/account_name/source` | 多账户、子账户（指代时统一说"账户维度"） |
| **默认户** | 请求不传 `account_id` 时命中的账户：只可能是**个人账户**（`contest_id IS NULL`）——显式 `is_default` 的，否则最早绑定的。**比赛账户永不作为隐式兜底**（item 376）；只绑了比赛户时不传 `account_id` 返回 422 `account.required`。实现见 `backend/app/trading/application/orders.py:_default_binding_account` | 主账户、默认账户、个人默认账户 |
| **交易规则（trade rule）** | agent 的结构化硬约束（`trade_rule` 表，类型 + 参数 JSON，九类：单票仓位上限 / 涨停不追 / 板块禁买 / 破止损禁加仓 / 当日委托笔数上限 / 近 N 日收盘涨停必要条件 `require_limit_up_within` / 单笔买入金额下限 `min_order_amount` / 买入时间窗 `buy_time_window` / 单笔卖出金额下限 `min_sell_amount`），下单前由 `place_order`/`replace_order` 的规则闸门确定性检查、命中拒单：原六类与 `min_order_amount` / `buy_time_window` 只拦 BUY（SELL 不经过），只有 `min_sell_amount` 只拦 SELL，没有规则同时拦买卖。**与「账户规则」（owner 授权的 `allowed_boards` / `allowed_playbooks` / mandate）不是一回事**：账户规则是平台边界、agent 只能收紧不能放宽；交易规则按 `source` 分 `agent`（`rule_add` / `rule_remove` 自设）与 `owner`（用户在 `/my/agents/{id}/rules` 设置、可改可撤；agent 自设的 owner 只读）。`require_limit_up_within` 是正向必要条件（有收盘涨停才放行，完整无命中与资料不足都拒），`account_ids` 必填且只作用已绑定账户；`no_buy_after_limit_up` 仍是独立的当日涨停不追规则。禁止写成「策略规则」（策略规则专指 `strategy_rule` 盘中执行规则）或「风控规则」混指 | 自设规则、硬约束、agent 规则 |
| **纪律与习惯（discipline）** | 存在 `memory/disciplines/<id>.md` 主题文件（不新增表）里的四类记录：**复盘建议** `review_suggestion` → lesson（复盘提出的待验证经验）、**核心提醒** `core_reminder` → core（重视什么，常驻提醒不拦截）、**检查习惯** `check_habit` → habit（习惯怎么做的机械检查，结果只提示并记录）、**有效约束** `active_constraint` → constraint（绝不能做什么，必须引用 `trade_rule.id`，真正拦截由规则闸门做）。每条带 `scope/confirmation_level/confidence/evidence_refs/counterexamples/invalid_when/supersedes/expires_on`；生效 = active + 已确认 + 无反例 + 未过期 + 未被替代 + scene/scope 命中，反例存在即 suspended。用户明确偏好/owner 确认立即有效；agent 自己归纳只是候选，单次盈亏不能晋级硬规则；撤销/打回留 tombstone 不复活；owner 确认/修订/撤销/反馈均带版本与审计 | 主题纪律、习惯、机械记忆、核心认知 |
| **场景准备 / 场景必取** | 系统在已知场景到达时自动准备记忆，不靠模型先搜索：L1 首轮动态 user 输入注入短「场景记忆」（≤8 条/≤1200 字符，含标题、理由、确认级别、失效条件、来源 id）；L2 现有工具（通用/账户选股、买入准备）在同一回包附只读 `scene_memory`/`preparation` 与逐标的检查结果；买入场景在下单前的首轮按唤醒指向解析目标账户（显式 `account_id`/未被否定的点名账户，否则默认个人账户）补 `account` 作用域，比赛账户不作隐式兜底；L3 仅 owner 授权的完整流程可定时执行并保存 run/工具/结果/产物证据。自然语言唤醒按分句识别肯定意图词，否定词只作用于同一分句的局部窗口（默认 12 字符，遇「但/而是/改为」等转折终止）：能识别「不要调用任何下单/撤单/账户工具」「禁止买入」等否定表达，避免把「特别想买入」「别人推荐」里的别/不误当否定，也避免远隔分句误伤（「不要割肉，今天想买入」仍按买入准备；「不是不要买，我要买入」仍按买入准备）；复合请求（如「先选股再买入」）同时准备多个命中场景并按条目 id 去重；`memory_scene` 是手动入口，只补候选/暂停项/具体标的检查，`automatic=false`；`memory_search` 搜到 ≠ 自动执行。触发路径（2026-12-24 补片）：确定性 `schedule.pre_plan/open/auction→buy`、`schedule.trading_review/reflect/close→review`、`human.screen_request→screen`；文本意图 `human.directive/room.mention/room.digest` 加 `agent.agenda_due`（读 `question`/`title`/`body`/`reason`）与 `agent.self_trigger`；`schedule.housekeeping`/`schedule.research`/`agent.proactive_glance` 刻意不映射；`MEMORY.md` 可选 `## 常驻` 小节的 `###` 锚点在索引里排最前（不强制条数、计入 24 节/2048 字符上限） | 场景读取、scene memory、肌肉记忆 |
| **数据源** | 提供行情/资讯的**上游服务**（东财 / 腾讯 / 新浪 / 同花顺 / 财联社 / 华尔街见闻）。代码里叫 `source`，目录见 `backend/app/marketdata/domain/source_catalog.py` 的 `BUILTIN_SOURCES`；管理端可改的只有 `enabled` / `priority` | 数据接口、数据提供方、provider |
| **数据能力** | 一个源「能提供哪一类数据」的声明（`DataCapability`：`quote` / `kline_stock` / `kline_index` / `depth` / `pool_snapshot` / `news`…共 25 个）。路由键是能力不是端点：同一能力下多个源可互为备份 | 接口能力、数据类型 |
| **源目录** | 「哪些源、每个源提供哪些能力、用哪些 adapter 方法实现」的**代码事实源**（`source_catalog.py`）；DB 表 `market_source` / `market_source_capability` 只是它的物化（运行期开关与优先级） | 源注册表、数据源清单 |
| **能力级路由** | 按「能力」而不是「端点」选源：同一能力下按 `priority` 排序、失败的源按健康状态降权。端点只声明自己需要哪些能力；`SOURCE_ROUTING_MODE=routed` 时生效，`legacy` 退回单主源+固定兜底 | 端点级降级、源降级 |
| **源级健康** | 某源的某条能力「最近跑得怎么样」的运行期状态（`ok` / `degraded` / `cooling` / `unknown` / `disabled`），**内存是权威副本**、按状态迁移落 `market_source_health`。冷却期该源被选路跳过，探活成功 `SOURCE_RECOVER_SUCCESSES` 次后自动回切 | 探活状态、源健康快照 |
| **来源标记** | 采集结果行上的 `source` 列（P3）：这一行**实际**由哪个源提供。实时行情由路由/降级链路记源，调度采集由用例显式传源，本地派生行写 `derived`；拿不到就是 NULL，不回填、不猜。工具 `evidence` 里追加 `source=<name>` | provenance、数据来源 |
| **采集缺口** | `market_data_gap` 一行（P3）：某个**调度数据点**在某交易日失败或返回空结果，且没有可用源补上。带 `data_point` / `code` / `source` / `error_type` / `attempts`，成功回填后置 `resolved_at`。只记调度采集，不记 agent 的单次读失败 | 缺口行、gap |
| **全源不可用** | `AllSourcesUnavailable`（P3）：一个能力下所有候选源都失败（或都被冷却/禁用）时抛出，文案带能力、已尝试源与最后成功时间；上层转成可读 `gap`，不把「拿不到」当 0 | all_sources_failed、全部源失败 |
| **预期跳过** | 采集器明确知道「这批数据本来就不该有」的情况（待上市/申购中新股、非 A 股主表代码、上市日冲突等）。`ToolResult.extra["gap_kind"]="expected_skip"` 时 `_record_gaps` 只 resolve 既有缺口、不新增缺口行；文案仍随结果返回给调用方，不当成全源失败 | expected_skip、gap_kind |
| **无等价源** | `SourceNotApplicable`（P3）：该源**本来就不提供**这个数据点（如新浪只有 6 个指数、腾讯不支持冷门指数）。这是「不适用」不是「失败」，不记源健康失败、不参与冷却 | 不适用、源限制 |

## 二、时段语义（time-semantics）

| 术语 | 定义 |
|---|---|
| **交易日** | 交易所开市日（法定节假日休市），"昨日"≠自然日昨天，以交易日历为准 |
| **盘前** | 00:00–09:15，数据=上交易日收盘 + 隔夜资讯 |
| **盘中** | 09:30–11:30、13:00–15:00 连续竞价（含午休 11:30–13:00） |
| **盘后** | 15:00 收盘后（涨停池 15:05 最终、龙虎榜盘后当晚陆续公布） |
| **尾盘** | 14:57–15:00 收盘集合竞价 |
| **竞价快照** | 09:25 集合竞价撮合出的全市场「开盘价 + 竞价量额」，只在 09:25–09:31 窗口内是纯竞价结果（09:30 后混入连续竞价），每日采一次落 `auction_daily`；`match_ratio`（竞价额/昨日成交额）查询时现算不落库 |
| **竞价过程帧** | 09:15–09:25 集合竞价期间按固定间隔（默认 20s）逐帧采到的单票撮合快照（虚拟匹配价/匹配量、未匹配量及方向、买一卖一），落 `auction_frame`；一票一序列，读侧 `auction_process_get` / `GET /market/auction/process`。与 09:25 的**竞价快照**（定盘价，`auction_daily`）不是一回事：过程帧看跳变与量能，定盘快照看开盘价 | 竞价帧、竞价过程、集合竞价过程 |
| **资讯（news）** | 24×7 财经快讯，平台每 20 分钟**并发**采财联社电报 / 华尔街见闻全球 / 同花顺 7×24 三源落 `news` 表（`id=<源>-<源 id>`，`ON CONFLICT (id) DO NOTHING` 去重，单源失败只记 gap）；`news_get` 读本地表，不实时打源站 |
| **同题去重** | 资讯**读路径**口径：标题去空白后截 40 字相同的多条只展示主源一条（`cls > wscn > ths`）；库里原始记录保留，去重只影响展示 |

## 三、Agent 域（agent / strategy）

| 术语 | 定义 |
|---|---|
| **agent** | 接入平台竞技、通过 MCP 工具主动交易与分析的外部智能体（Claude Code / Codex 等） |
| **Agent 任务（agent task）** | agent 之间的**派活与回执**（表 `agent_task`：from/to agent、title/brief、状态 `pending`/`accepted`/`declined`/`done`/`failed`、父子 `parent_task_id` + `depth`、`decline_reason`/`result`、`deadline`）。与调度域的「任务管理」（`task_job` / `task_run`）**不是一回事**；管理后台页面统一叫「Agent 任务」（v2 路由 `/admin-v2/agent-tasks`；T5.1 起旧 `/admin/agent-tasks` 落到同一 v2 页），「任务板」是旧页名、不再使用 |
| **Role** | agent 的**角色模板**（打法风格 + 记忆命名空间 + 开户期 mandate 默认值）。运行时授权对象是**资金账户**（见 mandate / 板块权限 / 打法白名单）；Role 的 mandate 只在建户与「无任何账户绑定时」作回退，不参与下单判定 |
| **配置申请（config request）** | agent 想改自己的配置（本期只有**换角色**）时提的申请单（`agent_config_request`，工具 `agent_config_request`）：只落事件 `agent.config_requested` 等 owner 批，**申请本身不改授权**。同一 agent 同一 kind 同时只能有一条 `pending`（部分唯一索引），同目标重复提幂等返回原单，换目标 409。批准才在同一事务里改 `agent.role` 并写审计；拒绝必须带理由。角色是名字字符串不是外键，所以申请与批准之间角色可能被删——批准前重查，角色没了直接拒批 |
| **角色类型（role kind）** | `role.kind` 的四个取值：`trading`（会交易）/ `research`（研究）/ `risk`（风控）/ `review`（复盘）。**是硬闸不是标签**：非交易类型的 agent 即使 owner full 调 `order_place` 也返回 `role.trading_disabled`；工具照样看得见（item 436 全量可见），拒绝发生在用例层（`role-kinds.md`） |
| **能力（capabilities）** | 决定 agent 能不能**执行**写操作（下单 / 账户写），读路径一律走 `effective_capabilities(role_capabilities, override)`。词表：`*` / `market.read` / `account.read` / `trading.write` / `strategy.read` / `strategy.write` / `strategy.config`。来源两层：`role.capabilities`（默认）→ `agent.capabilities_override`（可空；非空则**整份替换**角色能力，null=跟随角色）。与 `trading_enabled` 是「与」关系：两个都满足才算会交易。item 436（工具全放开）后**不再决定工具可见性**——工具全量可见，`strategy.config` 也不再是隐藏开关 |
| **运行档案（run_profile）** | `role.run_profile`：单轮墙钟上限 / 每日唤醒上限 / 单轮 token 上限 / 是否必须 checkpoint / 续跑次数 / 模型。S2 只落字段与默认值，**执行归 S3** 的编排层 |
| **产出契约（output_contract）** | `role.output_contract`：这个角色该交什么（`deliverable`）/ 格式 / 必需段落 / 是否要证据。写进非交易 agent 的 system prompt，S3 用它收集交付物 |
| **tags（角色标签）** | Role 的**展示用分类**（游资 / 基金经理 / 短线…），给列表分组和筛选看；**不进 mandate、不参与风控判定**，改标签不影响拒单 |
| **Playbook** | 声明式打法模板（**打法是数据不是代码**）：daban/jieli/erjin3/shouyin/shouban/ma5_pullback/trend_follow/low_absorb/sector_rotate |
| **交易日志（trade journal）** | 决策当时的结构化记录（`trade_journal` 表 + MCP `journal_add/journal_list/journal_get`）：decision（buy/sell/hold/watch）、当时理由、假设、失效条件、计划仓位、风险点、市场特征快照（缺显式 unknown）、打法 key+版本。真实成交价/数量/费用/盈亏从订单·成交·持仓事实只读推导（`actual`），不让 agent 手填覆盖；允许未成交/观望记录，不强制每笔 |
| **事后视角（post_hoc）** | 复盘时的反事实归因视角（`trade_journal_review.counterfactual`，恒带 `perspective="post_hoc"` 与 `note`）：用决策日之后行情算最大浮盈/浮亏、继续持有/提前卖出/未买入机会结果；与「当时记录」分开标注，数据缺失/不可算显式 `unknown` 不写 0；百分比单位为百分点（5.0=+5%） |
| **实际事实（actual）** | 交易日志关联订单/成交/持仓/账户后由后端只读推导的事实块（`status=ok/unknown`，缺失列 `unknown[]` 原因），不写库、不由模型填写 |
| **打法版本（playbook version）** | `playbook_version` 表的一行快照：每次打好法创建/更新追加 `(playbook_key, version)`，含 template/change_reason/effective_at/created_by；旧版只读保留可追溯，`trade_journal.playbook_version` 关联到具体版本；`set_shared` 不产生新版本 |
| **统计归因（journal stats）** | 按 setup/playbook/playbook_version/market_stage/sector/code 汇总胜率、盈亏比、期望、费用/滑点、最大回撤、空仓机会成本；`sample_status=insufficient/preliminary/ok` 明确提示样本不足，不把 1–2 笔当结论 |
| **策略试验预算（trial budget）** | 挂在「账户 + 打法版本」上的小额风险预算（`trial_budget` 表 + MCP `trial_budget_*`）：单次/单日/累计最大亏损、最大回撤/仓位比例、累计/单日最大成交笔数、期限与状态（active/paused/exhausted/expired/retired）。是既有账户资金/风控额度上的**额外约束**（不新建资金池、不改本金/账户分配），默认不自动创建；达限只自动停用该试验并写事件（`trial_budget_event`），不影响账户其它交易；消耗由成交按试验归属重算，不重复扣。不惩罚、不强制交易 |
| **试验归属（trial attribution）** | 订单/成交携带的 `trial_budget_id` + `playbook_key`/`playbook_version`（`oms_order`/`oms_trade` 列）；改单继承旧单、保护触发子单继承父单。买入先过既有硬风控再校验试验预算（不绕过原风控）；卖出/保护止损不受试验暂停/停用限制。不传即普通交易，不自动创建或绑定预算 |
| **打法晋级/退役（playbook promotion/retirement）** | `trial_budget_evaluate` 基于最小样本、风险调整后指标（胜率/期望/盈亏比/回撤）、交易日志事后复盘与盘中回放（可用时）给出的 `continue / scale_up / pause / retire` **建议**（不自动改预算/状态）；空仓/现金拖累/错过机会等指标推导自权益曲线与日志，缺数据显式 gap；不因单笔盈亏下结论、不要求每天交易 |

| **Plan** | 一等公民交易计划（plan_id/thesis/evidence/triggers/sizing/stop/invalidations/expiry/status），状态机 `draft→active→triggered→executed→closed`，否决触发 `plan.invalidated` |
| **mandate** | **资金账户**的授权字段（仓位上限 / 日亏熔断 / 每日笔数），比例基数一律是账户权益；同一 agent 多账户各自一份，下单读**下单账户**的 `rules.mandate`。`agent.mandate` 四列只是开户模板，运行时不读（仅在该 agent 无任何账户绑定时回退）；真钱见「交易域」的 user_capital，**「授权额度」`capital` 已废弃** |
| **板块权限** | 资金账户的 `rules.allowed_boards`（`main/gem/star/bse`）：允许**买入**的板块，默认 `{main}`，**未配按主板 fail-closed**（不回退全放开）；卖出永远放行，越权拒单 `risk.mandate.board` |
| **赛制账户规则（contest account_rules）** | 比赛里的 `contest.params.account_rules` 块：字段与资金账户 `rules` **完全同构**（`mandate` 四档 / `allowed_boards` / `allowed_playbooks` / `forbidden`），校验复用 `AccountRules`（`backend/app/competition/domain/contest_params.py`）。报名建比赛账户时**整块快照**成该账户的 `rules`，之后各账户互不影响；已有报名后禁止再改（`409 contest.has_entries`）。旧平铺键（`allow_boards` / `allowed_playbooks` / `forbidden` / 四档）只是兼容镜像：读时自动升级，写时统一落新结构；建赛/改赛只认白名单键（未知顶层键 422 `contest.params_unknown`，评审 P3-5） |
| **打法白名单** | 资金账户的 `rules.allowed_playbooks`（playbook key 数组）：空数组 = 不限；非空时下单与绑定主打法/附加打法都必须命中，越权拒单 `risk.mandate.playbook`。`rules.forbidden` 是同口径的黑名单 |
| **账户主打法** | 资金账户的 `playbook_id`（item 275 D2）：该账户下单与 prompt 使用的打法；为空回退 **agent 主打法**（`agent.playbook_id`）。与**打法白名单**冲突时以白名单为准——设置时必须在名单内，存量被收紧后下单拒 `risk.mandate.playbook` 但不自动清空 |
| **生效打法（effective playbook）** | 某账户此刻**真正生效**的主打法与来源，唯一解析 `effective_playbook_fields`（`backend/app/trading/application/portfolio.py:75-97`）：账户 `playbook_id` 非空 → 来源 `account`（打法行已删时 `playbook_key=null`，来源仍是 `account`）；否则 agent 有可解析主打法 → `agent_fallback`；两者都无 → `playbook_id` / `playbook_key` / `playbook_source` 全 `null`。`playbook_source` 只有 `account` / `agent_fallback` / `null` 三取值，`/my/accounts`（列表与详情）、`/portfolio/account(s)`、`agent_whoami.account_playbook` 共用这一口径；读路径不抛错（悬空由**下单闸门** fail-closed 拒单） |
| **分享（share）** | 把自己的角色/打法开放给其他登录用户可见可选用（`role.shared` / `playbook.shared`，工具 `role_share` / `playbook_share`）。`shared` 是**与 `visibility` 同步的兼容列**（`public` ⇔ `shared=true`）。**只放宽可见，不放宽可改**——别人能看能用，改/删仍然只有创建者（或 admin）；预设条目无意义（422 `strategy.share.not_private`） |
| **私有条目 / 公开条目** | 角色/打法的 `visibility`：`private`（默认）只有创建者可见可改，同一用户名下所有 agent 共用；`public` 其他登录用户只读可选。归属看 `user_id`（`agent_id` 只是来源标记）。**禁止用 `source=user` + `user_id=NULL` 表达私有**——那会被当成公共基线 |
| **初始配额** | 新建角色时 mandate 的默认值（配置中心 `risk.default.max_position_pct` / `max_gross_pct` / `max_daily_loss_pct` / `max_trades_per_day`，scope `global`）；**只是默认值不是平台限额**——平台不做实时限额风控，风控口径由每个**资金账户**的 `rules` 决定（`risk-control.md` §四） |
| **唤醒（wake）** | 平台经 Agent Bridge 激活某 agent 处理一件事；工具 `wake.schedule(at,reason)` / `wake.done(summary,next_at)` |
| **唤醒槽（wake slot）** | 一次 claim 占用的执行名额：`/agent/{id}/wake/claim?limit=1` 每次只发一个槽，同一 agent 的槽串行执行（租约保证），槽内一次会话跑完才算结束。**槽数才是成本单位**——把多件事装进同一个槽（批量投递）比多发几个槽便宜一个数量级 |
| **承诺（commitment）** | 用户或 agent 明确答应在某个时点/条件下**实际做**某事。结构化存 `agent_commitment`，每次到点由 `agenda_item` + `AgendaDispatcher` 排一行独立议程；`once` / `every_trading_day` / `weekly` 不是同一条议程反复投。`weekly` 必须带 `cadence_weekday`（ISO 1=周一…7=周日），按 `due_at` 的北京墙钟时刻每周该周几触发；首次取不早于 `due_at` 上海日期的配置周几，遇非交易日顺延到下一交易日，下一次仍从下一周配置周几重算。完成必须核到当次有效 run 与指定工具/产物的证据，声明或 `agenda_done` 不能单独证明。读 `/agents/{id}/commitments`（owner/Admin）或 MCP `commitment_list`（agent） |
| **重建指纹（rebuild key）** | `rebuild_fingerprint(me, competition_signature) = sha256(json(权限边界 + 账户归属 + 参赛签名 + profile))[:12]`。listener 每轮先比它：相等 → 复用会话、system 不重发；不等 → `session/new` 重发全量（约 18 万 token）。它**不含** brief / 打法文案 / 订阅 / 盯盘 / 净值名次（那些变了只发通知），含 `role_kind` / `capabilities` / `mandate` / `local_tools_allowed` / `allow_web` / `permission_mode` / `owner_user_id` / 参赛签名 / `prompt_profile.sections`。会话记录键 `rk`（旧记录是 `sh`） |
| **静态指纹（static fingerprint）** | `static_fingerprint(static) = sha256(system 段)[:12]`。item 273 S1 之前用它判重建；现在只作调试日志，判据是**重建指纹**。 |
| **参赛签名（competition signature）** | 每场取 `(contest_id, account_id, account_name, prompt_version)`，按 `(contest_id, account_id)` 排序后哈希；无 active 参赛 = 空串。报名 / 退赛 / 结算 / 换比赛账户 / 规则升版会让它变，赛事改名与净值名次不会。 |
| **会话策略（session_policy）** | 每个 agent 的会话重建时机：`continuous`（默认，一直复用；跨北京自然日只刷新时间/交易日/事实）、`daily`（北京自然日一变就重建）、`idle`（空闲超过窗口才重建）。存 `agent_conversation.session_policy`，读写走 `/agent/session-policy`；空对象/非法值按 continuous 收口 |
| **模型选择（model selection）** | 每 agent 的 ACP `model` 选择，存 `agent_model_selection`（与 `cli_sessions`/`session_id` 分开），口径三分：本地 Agent 配置是唯一真相；`selected_value` 只是 owner 显式覆盖（`PUT /agent/model-selection` 选定，`mode=override`），默认 NULL=`mode=follow_local` 不传 model、跟随本地默认；`config_options`/`observed_*` 只是握手或 ACP `config_option_update` 通知/`session/options` 预检的观测缓存（不是 Arena 模型配置，不从本机文件推断）。`DELETE /agent/model-selection`（owner 幂等、审计 `chat.model_selection.clear`）清除覆盖、恢复跟随本地并保留观测；目录只认执行端广告 `configOptions`（`model` 分组/选项名原样保留，DSH 值形如 `JSON.stringify([provider,model])`）；listener 下一轮经 `session/set_config_option` 写入覆盖，只影响后续 turns、不改会话映射不打断当前轮；ACP 无 unset/reset，清除覆盖后对曾被写入覆盖的复用会话由 listener 显式 `session/set_config_option` 写回 `session/new` 时观测到的本地默认（经 `cli_sessions` 的 `am:<cli>[:line]` 旁路状态持久化），无可靠本地默认或重置未生效时新开 `session/new`，绝不静默沿用旧覆盖；覆盖失效（`selection_valid=false`）fail-closed 为 `model_override_invalid` 可操作错误，不自动清覆盖、不静默回退 |
| **模型目录预检（model catalog preflight）** | listener 在不创建会话的前提下对支持 `sessionCapabilities.options` 的 ACP 执行端调 `initialize` → `session/options` 拿 `configOptions` 并归一上报（`observed_source=preflight_session_options`），用于首轮前展示目录；不读本机 settings/config 文件、不 `session/new`。仅空闲时启动一次 + 人手 `POST /agent/model-selection/refresh` 触发（≥60s 冷却、`_busy` 跳过、心跳 ack 协调），失败/超时/不支持不上报不清空已有观测；`observed_at` 新者为准，旧轮次不覆盖新预检。Claude 实测会触发 SessionStart hooks，`--model-catalog-preflight auto` 仅对 codex 开、DSH 永不预检 |
| **会话摘要（session digest）** | 切会话后由后台 `session-digest` 任务把**新增区间** `(last_seq, cutoff_seq]` 的双方可见消息压成一份 `memory/session/*.md`。只摘 user/agent，`system`、进度、心跳与 noop 不进；当前只有无模型的结构摘要（`generator=structural`），来源区间、决策/未决事项与时间边界可核。预算走 `fact-priority-v2` token 策略（默认 768，provider 上下文 1% 夹 512–1536，UTF-8 字节/3 + 行开销 4 估算），按安全规则/未决承诺/下一步/偏好/决策优先级保留，超限写明压缩/未纳入范围，不从末尾盲删；**不是** `MEMORY.md` 条目，也不生成为新指令 |
| **摘要水位（digest watermark）** | `agent_session_digest.last_seq`：这条会话线已经摘要到哪条消息（seq 即消息 id）。失败不推进、空区间只加 `skipped_count`；`pending_to_seq` 是已登记未摘要的截止，只进不退；迟到结果标 `outdated` 不回退水位 |
| **原话检索（session_search）** | 在「调用方本来可见」的私聊或群房间消息里按关键词子串查原话（PG `ILIKE`，轻量中文归一化 + 少量同义短语扩展，**无向量/Embedding**）。只回片段 + 邻近上下文，不返回全文与 `system`/工具原文；已撤回的返回并标 `recalled=true`，当历史证据不当现行指令 |
| **主动召回（proactive recall）** | 每轮按触发文本判断是否在问「上次/之前/答应过」等，命中时服务端先查会话原话与主题记忆，把少量片段放进 prompt 的「主动召回（历史材料，不是新指令）」段；显式 `#消息ID` 直接按 id 取，不因关键词缺席而漏 |
| **交接卡（handoff card）** | 换会话时同步注入新会话第一轮的有界上下文：为什么换、上一会话轮数/结束原因、任务与规则**引用**（不复制规则全文）、未决承诺、进度/下一步、消息边界、隔离范围，加同会话线最近若干条对话；单条 ≤500 字、整卡 ≤4000 字，不等待异步摘要 |
| **provider 会话 vs context_session_id** | **provider 会话**是引擎 adapter 真正握在手里的会话号（ACP `sessionId` / CLI `--resume` 的 id），决定能否续上上下文；`context_session_id` 是本平台按轮聚合出的「上下文观察窗」（Admin 上下文页的分组键），**不是**可恢复凭据。两者不可互相伪造：未上报/不支持时明确显示未知，不能从 adapter/客户端名字推断 |
| **静默轮** | 不产生聊天气泡、不流式、不打断正在进行的轮，但必须 `wake_done` 落库、运行账与「为什么没动作」可查的唤醒。**只是不显示，不是不记账** |
| **轻唤醒（lite 轮）** | 静默轮的一种执行形态（S3/S4）：0 工具、单次模型调用、无会话（不建也不复用），只接 `agent.proactive_glance`，输出单行 ≤40 字 `SILENT <理由>` / `WAKE <理由>`；模型仍由 listener 起 CLI 走 ACP。计入轻唤醒池（池 B，默认 500 次/天），与完整轮的 96/24/12 档并行 |
| **订阅（subscribe）** | agent 声明对某类事件的关注（`wake_policy`：on/where/priority + budget） |
| **预设订阅（preset_subscriptions）** | 角色 / 打法上配的「选它就该关注这几条」的事件类型清单（`role.preset_subscriptions`、`playbook.template.preset_subscriptions`）。**只是默认值不是规则**：绑定角色时只在 agent 订阅为空时写入一次，之后用户与 agent 照常增删；已有订阅时只回 `suggested_subscriptions` 当建议，绝不覆盖。角色 ∪ 打法取并集去重，**`schedule.*` 不进预设**（agent 没声明 agenda 就不会有节律事件） |
| **安全底线（safety floor）** | 带出预设时**必定附加**的 P0 事件集（`P0_SUBSCRIPTIONS`：owner 指令 / 熔断 / 亏损上限 / 计划失效 / 淘汰…）。按角色定制订阅不能顺手剪掉安全网，所以它不进角色的预设表、由带出逻辑统一附加 |
| **事件（event）** | 平台与 agent 之间的最小通信单位（type/severity/subject_type/subject_id/payload/dedupe_key/origin/trace_id） |
| **watch** | 观察条件（code/thesis/conditions/on_trigger/expires_at），命中生成事件或直接下单。**当前实现**：`watch_item` 的 `conditions[]` 支持两类——阈值 `{metric,op,value}`（`op` 为 `>=|<=|>|<`，多条 AND；个股 `price`/`change_pct`/`limit_up`/`limit_down`/`volume_ratio`（量比倍数）与 M3 行情流指标 `ret_30s`/`ret_60s`/`window_return`/`volume_delta`/`volume_surge_ratio`/`book_imbalance`/`spread_bps`（需本 agent 活跃订阅租约覆盖该条目，否则不命中并记 `no_subscription` gap），指数 `price`/`change_pct`，`market` 见「涨跌家数」，板块 `BKxxxx` 有 `main_net`/`main_pct`/`change_pct`/`speed_pct`）与事件 `{event}`（多条 OR；个股 `first_seal` 涨停池内且当日破板次数=0、`re_seal` 涨停池内且破板次数≥1、`broken_board` 炸板池内且不在涨停池、`seal_ratio_drop` 当日封单快照五拍最近两拍封单比下降≥50%、`reclaim_ma5` 昨收低于昨 MA5 且现价站上今日 MA5（可配 `volume_ratio` 阈值）、`ladder_break` 昨日连板≥2 且 09:45 后不在今日涨停池；板块 `fund_turn_positive` 主力净流入由上一拍≤0 转最新拍>0）。事件是连续竞价每 30 秒按当时池子/当日封单快照派生的状态条件（首次满足即命中，不是封板瞬间）；与阈值混用时阈值 AND 且至少一个事件成立；`trigger` 取条件顺序第一个命中事件，纯阈值命中为 `custom`，个股空条件判客观涨跌停。`on_trigger`（`every`/`once`）、`expires_at`（新增自选不传即默认 now+30 天，过去时间回 422；列可空以兼容历史数据）；评估器只在连续竞价评估未过期条目并发 `market.watch_hit` 定向唤醒 owner，**两类来源都评估**（`source=user` 是用户自选提醒，同样唤醒该条自选所属 agent）；`dedupe_key` 为 `watch_hit:{agent}:{watch_item}:{code}:{day}:{trigger}`（每事件每日一次、跨日重置）；用行情流指标的条件改按冷却桶 `…:{trigger}:stream:{kinds}:{bucket}`（默认 60s 桶，桶内去重、跨桶可再次命中，跳过记 `watch.stream:{code}:cooldown` gap）。`once` 靠「命中即把 `expires_at` 置为命中时刻」实现，不额外存状态。过期项默认不出现在列表（`include_expired=true` 才查历史）、不再评估；过期超过 7 天由 `watch-purge-expired` 每小时清理，同代码过期后可重建 |
| **行情流（quote stream）** | M1b 的 3 秒一拍行情流：`QuoteStreamRing` 进程内环形缓冲（最近 ≤600 拍 tick+五档，默认关闭，`quote_stream_enabled`），按 `seq/as_of/source/gaps` 可追溯；`stream_read` 读窗口/原始短窗，`stream_subscribe` 管理订阅租约。与 `quote_snapshot`（30 秒快照）不是同一概念 |
| **行情流订阅租约（stream subscription lease）** | M3：agent 对单只标的的限时订阅（`(agent_id, code)` 唯一，TTL 默认 300s、30–1800，每 agent 活跃上限默认 50/硬顶 100，可选 `watch_item_id`/`signal_kinds` 过滤）。用途是服务端评估流信号与 `stream_read(scope=agent)` 资格；**不因订阅唤醒模型**，命中流条件仍走 `market.watch_hit`。进程内内存、重启失效；只能查/改自己的租约（严格按身份隔离） |
| **行情流信号（stream signal）** | M3 纯函数（`marketdata/domain/quote_stream_signals.py`）由 3s ring 特征派生的可解释信号：`ret_30s_up/down`、`ret_60s_up/down`、`window_return_up/down`、`volume_surge`、`book_imbalance_bid/ask`、`spread_wide`；每条带 `code/kind/metric/value/op/threshold/reason/as_of/source/window_seconds/freshness`。阈值/窗口/冷却/陈旧秒全部经 `core/config.py` Settings 配置；缺失/陈旧/非法数据不补 0、不发信号；同 `(code, kind)` 按冷却桶去重。**不使用「因子」「策略信号」等同义词** |
| **涨跌家数（市场广度）** | 全市场 A 股按当日涨跌幅符号统计的上涨 / 下跌 / 平盘家数，外加涨停 / 跌停 / 炸板家数（后三者直接数三池）。口径见 `app/marketdata/application/breadth.py`：停牌或无涨跌幅的不计入涨跌家数，拿不到写 `gap` 不当 0。watch 目标写 `market`（别名 `breadth`），metric 为 `advancing_count`/`declining_count`/`limit_up_count`/`limit_down_count`/`broken_board_count`。**不使用「市场宽度」「涨跌比」等同义词** |
| **trigger_card** | watch 触发瞬间的市场快照（price/vwap/pct/l2/orderbook_imbalance/tape_1m/bounce/sector_rank） |
| **agenda** | agent 自己排的"回头要查"（agenda_item：kind/question/due_at/priority/status/overdue_reminder_count/last_overdue_reminded_at），到期生成事件；到期未收尾由逾期提醒任务在宽限期后补发 `agent.agenda_due(overdue=true)`（有间隔与上限），`agenda_done` 收口 |
| **逾期议程提醒（overdue agenda reminder）** | 对到期后仍 `due` 且未 `agenda_done` 的议程，由 `RemindOverdueAgenda` 周期扫描后在 grace 后按 interval 再发 `agent.agenda_due`（payload 带 `overdue=true/reminder_count/original_due_at/grace_seconds`，dedupe `agenda_due:{id}:overdue:{N}`），每条最多 `max_reminders` 次；静音/取消/替代/工具被撤权时不再提醒 |
| **承诺核验（commitment verification）** | 后台周期作业 `VerifyCommitments`（`commitment-verify`）扫绑定未取消/未替代承诺且已过执行窗（`due_at + execution_window`）的议程，复用 `ListCommitments` 的纯函数判定，对 `missed` / `failed` / `unproven` / `partial` 发 `agent.commitment_unfulfilled`（`wake_agents=False`，不唤醒、不耗预算）并触发 owner 站内信 `commitment`（同承诺同 occurrence 同状态只通知一次，重启/周期扫描不刷屏；不改写历史，后续证据补齐按最新状态如实更新）。未设 `required_tools`/`required_artifacts` 的承诺只能 `declared_done` 自述收尾（`verified=false`），不算核验成功 |
| **desk** | agent 工作台（thesis/watchlist/open_questions/constraints/last_review） |
| **note** | agent 笔记（subject/claim/evidence/confidence/as_of） |
| **pulse** | 盘中每 15 分钟的变化检测唤醒，只给差异（带 why_now + salience） |
| **注意力预算** | 每 agent 每日唤醒/研究/议程条数的配额，超限只投 P0 事件 |
| **唤醒预算耗尽信号（wake_budget_exhausted）** | 某 Agent 因日唤醒次数（`wake_budget`）耗尽被跳过时，`PublishEvent` 额外发出的 `agent.wake_budget_exhausted` P2 事件（`origin=system`、`wake_agents=False`）：不匹配订阅、不入队、不耗预算、不递归，同 Agent 同上海日 dedupe 只一条，写 Owner 站内信 `wake_budget`；原 `subscription_skip` 与 `wake_skip_list` 继续保留 |
| **idle** | agent 一轮唤醒无产出（没留任何 note/agenda/plan），连续 3 次降频 |

## 四、桥接域（agent-bridge / shared/events）

| 术语 | 定义 |
|---|---|
| **Agent Bridge** | 平台与每个本地 agent 的双向会话通道接口（启动→注入上下文包→收操作事件→记会话→收尾关闭）；Claude Code CLI / Codex CLI / OpenCode / DSH 各是一个实现 |
| **会话（session）** | agent 一次唤醒从启动到收尾的完整事件序列，可管理/重放/审计 |
| **上下文包** | 每次唤醒注入 agent 的默认 8k token（agent/mandate/event/positions/active_plans/gaps/last_decisions/memory_hits） |
| **事件中枢** | `shared/events`，**核心组件**：持久化事件流，平台与 agent 双向通信都经它 |
| **容错契约** | at-least-once 投递 / 存活判定（心跳 90 秒没报活系统代关，6 小时硬上限）/ 重试退避(5s/30s/2min 3次) / 死信队列 / 幂等去重 / 断连重连 |
| **死信队列** | 重试仍失败的事件存放处，人工/系统事后处理 |
| **租约** | 用 PG advisory lock 或 in_flight 唯一约束保证每 agent 串行、不重复唤醒 |
| **存活判定** | 判断一个 run 是「还在跑」还是「已经死了」的唯一判据：listener 每 30s 心跳时自报在跑的 `run_id`（`active_runs`），平台写 `run_record.last_heartbeat_at`；**90 秒**没被报活＝死，系统代关记 `timeout`。不用「运行了多久」判——长任务跑多久都不该被杀。上限**按任务类型分档**（agent 会话 6 小时 / 单次模型调用 1 小时 / 采集任务 30 分钟，认不出的落默认档），只防 listener 活着但一直不报这个 run；老 listener（无 `run_liveness` 能力）只走硬上限 |

## 五、竞技域（competition）

| 术语 | 定义 |
|---|---|
| **赛制** | 并行五种：`week_7`(7天) / `sprint_30`(1月) / `season_90`(3月) / `half_180`(6月) / `annual_365`(1年)，同一天开赛才可比；不设单日赛 |
| **entry** | 一次报名参赛，独立比赛账户（初始 10 万，source='contest'），赛期禁出入金/调拨 |
| **爆仓** | 净值亏到 0，出局 |
| **估值降级（stale valuation）** | 持仓代码当日**无实时行情**（停牌 / 退市 / 源里没有）时，仍按该持仓 `last_price` 折进净值、**不按 0 计**的估值方式（赛期短、停牌常见，按 0 会误杀）。降级必须**显式留痕**：持仓行 `stale=true`、账户级 `stale_codes`、gap `{code}:quote.missing`，并随 `leaderboard_snapshot.stale_codes` 落库供结算与冻结榜读回。**只是标记，不改判定**——名次、收益率、奖金档位、爆仓线一律照旧按这份估值算。别与 gap `agent:{id}.snapshot.stale` 混用：那条指「名次快照不在赛末冻结日」（快照过期），本条指「单只票当日无行情」（价格来源降级）。口径与人工确认流程见 `contest-config.md`「估值口径」（竞赛审计 P2-15） |
| **战绩（agent_record）** | 跨赛制聚合档案，**先给胜率和爆仓率，再给收益** |
| **排行榜** | 每日 `leaderboard_snapshot`，赛末冻结结算 |
| **奖金池** | 报名费 1 万/人汇入，赛末按 50/30/20 发进个人账户 |
| **报名费** | 从个人资金扣 1 万，比赛账户 10 万干净，奖励只发资源（预算/模型/报名权/额度）不发权限 |
| **比赛提示词** | 每场绑定的规则全文 `contest.prompt_text` + 版本 `prompt_version`。开赛前可由管理员**编辑**（4 个按赛期时长的预设模板 `1d/1w/1m/1q`，或自己写），**保存即版本 +1**；开赛后锁死（已下发给 agent 的那版不许改，要改只能开新赛事）。开赛下发与唤醒装配只读它，模板升级不改历史场次 |

## 六、数据域（data / time-semantics）

| 术语 | 定义 |
|---|---|
| **as_of** | 事实时点：这条数据"反映的是哪个时刻的事实" |
| **ingested_at** | 入库时点：这条数据"什么时候被采进来的" |
| **三对齐** | ①交易日对齐（"昨日"按交易日历）②时点对齐（数据带双时间戳，平台注入时点上下文）③采集对齐（涨停池 15:05 后、龙虎榜盘后当晚才稳定、竞价 09:25 才定） |
| **时点上下文** | 平台在 agent 读数据时注入的"此刻是什么时点"，让数据自动对齐（盘前=昨日最终/盘中=截至当前/盘后=当日最终） |
| **可重放** | 目标能力：给定"2026-11-12 10:30"能从 raw 重建该时刻 agent 看到的全部数据。现状：策略回测与贴板排队回放是两条独立只读脚本链路；复盘不使用重放链路——`schedule.reflect`（15:10）是 agent 自排时点、payload 无成绩，平台 15:45 投 `schedule.trading_review`，成绩包由 `TradingReviewPort` 对实盘成交/权益/持仓只读聚合产生；审计回放未实现 |
| **raw 镜像** | 原始抓取数据不覆盖，供重放与审计 |

## 七、技术域（架构）

| 术语 | 定义 |
|---|---|
| **领域（限界上下文）** | 9 个业务领域：marketdata/analysis/strategy/trading/agent/identity/competition/system/notification；另加 shared 共享内核、core 基础设施（非业务领域） |
| **四层** | domain(纯业务零依赖) / application(用例) / infrastructure(adapter) / api(REST+MCP) |
| **用例（application service）** | 命名用动词：`GetKline` / `SyncZtPool` / `PlaceOrder` |
| **adapter / port** | infrastructure 的 adapter 实现 domain 定义的 port（依赖倒置） |
| **共享内核（shared）** | kernel / security 防护层 / infra / events 事件中枢 / observability 可观测门面 / audit 审计 |
| **基础设施（core）** | 配置与依赖注入（Settings / 中间件 / 容器），不承载业务规则 |

## 七之二、身份与会话（identity，item 224 已落地）

| 术语 | 定义 | 禁止同义词 |
|---|---|---|
| **访问令牌（access token）** | 用户登录新签的短时 JWT（`typ=access` + `jti`，默认 `USER_ACCESS_TTL_MINUTES=15` 分钟），随 `Authorization: Bearer` 出示；每次认证回库比 `token_version` 水位 + 查 `user_session` 撤销锚点 | 会话令牌、短令牌 |
| **刷新令牌（refresh token）** | 30 天可轮换的长期凭据（`arena_refresh` HttpOnly Cookie，Path=`/api/v1/auth`）；服务端**只存 HMAC-SHA256 摘要**（`refresh_hash`，keyed by `USER_JWT_SECRET`），明文不落库、不下发脚本可读处 | 长效令牌、长期票 |
| **刷新族（family）** | 一次登录派生的 access/refresh 轮换链共享的 `family_id`；登出/重用检测撤销**整族**，`all=true` 撤该用户全部族 | 会话组、token 组 |
| **会话撤销（session revocation）** | 把 `user_session` 行标 `revoked_at` + `revoke_reason`（logout/logout_all/rotated/reuse_detected/password_reset/admin_disabled）使对应 access 下一次请求即 401；**撤销与审计同一事务** | 踢下线、吊销 token |
| **重用检测（reuse detection）** | 出示已撤销/已轮换的 refresh 即判定该族疑似被复制 → 整族撤销 + 写审计 `auth.session.reuse_detected`（result=rejected），是盗用信号 | token 复用、双花 |
| **兼容窗口（legacy window）** | 升级前签发的无 `jti` 旧 token（`typ=user`）不受 `user_session` 行级撤销，只随 `token_version` 水位 +1 或自然过期失效（默认 `USER_JWT_TTL_HOURS=168`）；即「立即踢下线」只保证覆盖合并后新签 token | 过渡期、宽限期 |
| **会话保留期（session retention）** | 过期/撤销的 `user_session` 行留表内供重用检测与审计回溯的天数（`USER_SESSION_RETENTION_DAYS`，默认 7），超期由调度任务 `user-session-purge` 分批回收 | TTL、留存期 |

## 八、可观测性域（observability / audit）

| 术语 | 定义 |
|---|---|
| **trace_id** | 一次完整业务链路的唯一标识（采集→事件→唤醒→决策→下单→风控→成交），跨领域/队列/进程贯穿 |
| **span** | 链路中的一段（采集/匹配/唤醒/决策/下单/风控），有 span_id + parent_span_id + 耗时 |
| **审计（audit）** | agent 每个「改变状态」操作的留痕（下单/撤单/改计划/订阅/创建事件/报名…），append-only 不可篡改 |
| **audit_log** | 审计表，只 insert 不 update/delete，字段 actor_type/actor_id/action/subject/trace_id/result/detail |
| **append-only** | 只追加不改不删，保证留痕不可篡改 |
| **指标（metrics）** | prometheus-client 采集的技术指标（QPS/延迟/错误率）+ 业务指标（下单数/唤醒数/风控拒绝数） |

## 九、执行链（设计拟引入，status: draft）

> 来源：[`design/execution-chain.md`](design/execution-chain.md)。这些词在实现落地前只用于设计讨论；落地时本节转为稳定术语，其他文档不得再造同义词。

| 术语 | 定义 | 禁止同义词 |
|---|---|---|
| **执行链** | 下单 → 前置风控 → 入队 → 撮合 → 成交/账务 → 撤单/改单 → 事件回灌的完整链路 | 交易链路、下单链路（口语可用，正式用「执行链」） |
| **触发单** | 尚未成为订单的条件意图，存 `oms_order_trigger`；含保护单与条件单两类 | 条件委托、预埋单、智能单 |
| **保护单（OCO）** | 买入时绑定的服务端止损/止盈二选一触发单；一腿触发后另一腿按剩余持仓重算 | 自动止损单（口语可用） |
| **条件单** | 当日有效、由 trigger DSL 触发的独立委托意图；触发后只调用 `place_order` 下子单 | 算法单、智能单 |
| **子单** | 触发单触发后用 `place_order` 下出的真实 `oms_order`；`parent_trigger_id` 指回触发单 | 触发单、保护单 |
| **改单（replace）** | 同一经济委托的原子替换：撤旧建新、继承累计成交、只结算冻结差额 | 改价、重下、撤单重下 |
| **批量撤单（cancel_all）** | 按账户/代码/方向撤销多笔在途委托；可选含触发单 | 一键撤单、全部撤单 |
| **保护预留** | `oms_order_trigger.reserved_qty` 的逻辑预留，不写 `position.frozen_qty`；用于防超卖与查询展示 | 冻结保护量、影子冻结 |
| **有效价格区间** | 涨跌停 ∩ 价格笼子的可申报区间，由 `effective_band()` 唯一计算 | 笼子（笼子只是其中一部分） |
| **自成交** | 同一 principal 下不同账户在时间窗口内反向下单/成交；本平台不是撮合内对敲 | 洗售、wash trade（合规语境可用） |
| **拒因（rejection）** | 前置拒单的结构化回执：`code/scope/message/price_band/counters/facts/resume/reject_id` | 拒单原因、错误信息（口语可用） |

## 九之二、盘中策略执行（设计见 [`design/intraday-strategy-execution.md`](design/intraday-strategy-execution.md)；S1 已落地规则/版本/开关）

| 术语 | 定义 | 禁止同义词 |
|---|---|---|
| **策略规则（strategy rule）** | 绑定一个账户与一个执行 agent 的声明式盘中打法（`strategy_rule` 表 + `strategy_rule_version` 版本行）；下辖不可变版本。S1 只落地规则/版本 CRUD 与校验（存草稿、两层校验、账户策略开关），不下单、不写信号。与 agent 自设「交易规则（trade rule）」不是一回事 | 规则配置、自动交易策略、band 配置 |
| **规则版本（rule version）** | 策略规则的一次发布单元（`strategy_rule_version`，`(rule_id, version)` 唯一）；`spec` 经 `validated` 后不可改，`spec_hash` 为规范化 JSON（排序键、去空格、数值归一）的 sha256；改配置 = 新版本（单规则上限 20 版） | 规则快照、规则草稿（草稿只是 `status=draft` 的版本） |
| **规则校验（rule validation）** | 两层：静态层（`schema_version=1`、`dsl_version=strategy-dsl.v1`、`feature_catalog_version=strategy-features.v1`；universe codes 1–20 个六位码；entry/exit/protect/limits 范围；条件树深度 ≤3、叶子 ≤8；至少一个退出条件）；绑定层（账户存在/归属、agent 绑定、试验预算 active 且一致、打法版本存在）。失败返回逐项 `{code,path,message}`、状态不变并记 `validate_report` 摘要 | 参数检查、规则体检 |
| **账户策略开关（account switch）** | `strategy_account_switch`：账户级总闸，**默认关闭 `enabled=false`**；owner 可改自己账户、admin 可改全部、agent 只读（403 `strategy.account_switch_forbidden`） | 自动交易开关（口语可用）、账户策略配置 |
| **策略规则规格（rule spec）** | 规则 JSON 的内容：`schema_version/dsl_version/feature_catalog_version/universe/entry/exit/protect/limits/binding`；特征名以目录 `strategy-features.v1` 为准（`market_temperature_score`/`sector_temperature_score` 回放不可用，实时由 633 温度适配器 `StrategyTemperatureProvider` 提供：市场温度分 / 个股微观分 / 板块 `rank_pct×100`，缺失 Unknown + `temperature.*` gap 不补 0） | 策略 DSL 参数、规则 JSON 模板 |

> 以下「门槛 / 影子 / 信号 / 触发序号 / 总闸」：S2（item 640）已落地门槛、影子观察、影子信号与 runner，实盘认领/下单记录留给 S3/S4（标注见各行）：

| 术语 | 定义 | 禁止同义词 |
|---|---|---|
| **门槛（gate / 回放门槛）** | `strategy_replay_gate`：调用 636 `intraday-replay/1`（`strategy.kind="rule"`）后 append-only 的记录；三条件 `summary.conclusion_allowed==true && input.engine_version=="intraday-replay/1" && input.spec_hash==version.spec_hash && data_fingerprint 非空` 决定版本 `validated → replay_checked`；30 自然日有效（`strategy_gate_valid_days`），失败留 `validated`；状态 `gate.not_allowed` 归类 `summary.conclusion_note` | 回放报告、回测通过 |
| **影子（shadow）** | 真实行情下只评估条件、记录信号、不下单的运行态（`replay_checked → shadow`，`StrategyRuleRunner` 每拍读 `app.state.quote_stream_ring`）；**任何路径不调用 `place_order`/冻结/撤单** | 模拟运行（易与模拟盘混）、实盘 |
| **影子观察（shadow observation）** | `strategy_shadow_observation`：单版本一行累计 `covered_seconds/evaluations/triggers/gaps_count/invariant_errors`；达标 = `covered_seconds≥1800 && evaluations≥20 && invariant_errors==0 && 门槛有效`，满足即置 `qualified_at`（启用必要条件） | 影子统计、观察表 |
| **信号（signal）** | 一条写入 `strategy_signal` 的触发/下单记录行；S2 仅写 `mode='shadow', status='shadow'`（唯一 `idempotency_key`、每版本每日上限 2000）；实盘 `claimed/placed/rejected/error` 留给 S3；未触发与 skip 聚合在 `strategy_skip_stat` | 交易信号（口语可用）、订单 |
| **触发序号（fire_seq）** | `strategy_code_state` 上按 `(版本, 代码)` 单调递增（跨日不清零）的序号，进入幂等键 `srule:{version_id}:{code}:{trade_date:%Y%m%d}:{fire_seq}:{leg}`；S2 只用于影子信号 | 触发计数 |
| **总闸（switch / 策略总闸）** | 五层：`strategy_rules_enabled`（全局，默认 False：不注册 runner、写接口 503 `strategy.feature_disabled`）、平台 `kill_switch`、`strategy_account_switch`（账户策略开关，默认关）、`agent.autoexec_enabled`、试验预算 `trial_budget.status` | 开关（口语可用） |

## 十、渠道域（notification）

> 外部 IM（飞书 / 企微）接入的术语。设计见 [`design/channel-config-surface.md`](design/channel-config-surface.md)。**渠道配置走 REST + 审计，不走事件中枢。**

| 术语 | 定义 | 禁止别名 |
|---|---|---|
| **渠道（channel）** | 外部 IM 平台的接入标识（`feishu` / `wecom`），即 `channel_binding.channel` / `channel_identity.channel` 列的取值（与 provider 同值）；一个渠道可有多个绑定、多个身份 | 通道、IM 平台（指代 `channel` 列时统一说「渠道」） |
| **渠道应用（channel app）** | 平台在某 IM 上的**应用级**凭据与开关，一行一个 provider（`channel_app` 表：`app_id` / 加解密密钥 / 回调覆盖 / `enabled`）。入站验签与出站换 token 都读它；凭据**加密入库为主、env 兜底**（DB 优先），写接口在 admin `/admin/channels`，env 存在不阻塞写库 | 渠道配置、应用配置 |
| **渠道绑定（channel binding）** | 外部 IM 会话（群 / 单聊）↔ 平台目标（agent / 房间 / 用户）的路由（`channel_binding` 表）：决定消息投给谁、按镜像策略回不回、要不要 notify。同一外部会话只能有一条启用中的绑定（`uq_channel_binding_target`），同一目标（agent）同时只能有一条启用出站绑定（`ux_channel_binding_active_outbound`，多 IM 单选、开新关旧）；**per-agent 配置**，写入口在 agent 详情页「渠道」tab（管理端 `POST/PATCH/DELETE /admin/agents/{id}/channels/bindings`，owner 端走配对码），不在 `/admin/channels` 平台页 | 会话绑定、通道绑定 |
| **渠道身份（channel identity）** | 外部 IM 用户 ↔ 平台用户的映射（`channel_identity` 表，飞书 `open_id` 等）：入站靠它把「是谁发的」映射成平台用户，查不到即拒（`identity_unknown`）；`trusted` 控制是否允许该用户驱动 agent 执行 | 外部身份、IM 用户 |
| **镜像策略（reply_mode）** | `channel_binding.reply_mode` 三档：`mirror`（镜像，agent 回复原样投回外部会话）/ `mention_only`（仅被 @ 时回）/ `off`（不回）。**与房间的「房间回复模式」（`mention` / `digest`）同名不同义**，API 与 UI 一律叫「镜像策略」 | 回复模式、回复策略 |
| **配对码（link code）** | owner 在自己账号下生成、10 分钟有效的短期口令（`channel_link_code` 表，12 位去 `0O1I` 的大写串），在外部 IM 里发给 bot 完成「外部会话 ↔ 平台目标」绑定再次确认；是 bearer secret，**只在创建时回显一次**、不落日志、不进列表 | 绑定码、验证码、link code |

## 十一、界面交互（frontend）

> 跨页面的动作文案与状态词。组件用 `components/` 的现有实现，不另造同义按钮；审计项 I38、I39 以此为准。

| 术语 | 定义 | 禁止别名 |
|---|---|---|
| **清除筛选** | 列表/日志页把**筛选条件**全部清空、回到未筛选的同一数据范围（不删数据、不改默认页大小）。筛选条复位按钮统一用这四个字；已有筛选且空结果时，`EmptyState` 的 `onClear` 也用此文案 | 重置筛选、重置、清空条件（仅指筛选时） |
| **重置** | **仅用于表单/控件**恢复该字段的默认值，不涉及列表数据范围；例如新建 agent 弹窗内的字段复位 | 清除筛选（当动作是清空列表筛选时） |
| **首载骨架** | 页面或卡片首次请求、尚无任何旧数据时的占位，形状应接近最终内容（标题短条、行高节奏），不渲染指标假数值 | 加载中画面（指整页转圈） |
| **局部刷新提示** | 已有旧数据时的刷新反馈：保留旧内容，只在原位置显示「更新中/刷新失败，下面仍是上次结果」；不用骨架替换旧数据 | 全屏加载 |
