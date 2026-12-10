---
title: 路线图与缺口
aliases: [Roadmap, 路线图]
status: living
updated: 2026-12-10
tags: [doc/log, domain/planning]
code_anchor: []
---

# 路线图与梳理清单（Roadmap）

> 记录「已梳理」与「待梳理」的边界，避免遗漏。**当前阶段：主链路（行情 → 撮合 → 账务 → 风控 → 竞技 → agent 接入）已跑通，本地可运行；文档梳理基本完成（少量 rules 待补见 §四）。** 每落地一片就在本文件对应小节更新。

## 一、已梳理（wiki 已记录，✅）

| # | 文档 | 覆盖内容 |
|---|---|---|
| 1 | `CLAUDE.md`（根） | 项目目标 / 架构入口 / 铁律 6 条 / 文档索引 |
| 2 | `docs/architecture.md` | 9 领域四层 / 事件中枢 / Agent Bridge / 多租户 / 目录全貌 |
| 3 | `docs/glossary.md` | 术语表 8 类（交易/时段/agent/桥接/竞技/数据/技术/可观测） |
| 4 | `docs/time-semantics.md` | 交易日时间轴 / 双时间戳 / 三对齐 / 交易日历实现 / 可重放 |
| 5 | `docs/agent-cycle-and-arena.md` | 创建-订阅-唤醒循环 / 四循环 / reflect产出结构 / Role/Playbook/Plan / 四赛制 |
| 6 | `docs/agent-bridge.md` | 桥接接口 / 会话生命周期 / 容错契约 / pairing code |
| 7 | `docs/observability.md` | trace / log / metrics / audit 四支柱 |
| 8 | `docs/reuse-and-build.md` | 复用四档清单 + 数据源决策 |
| 9 | `docs/data-source-inventory.md` | 240+ 端点 / 表 schema / 算法 / 9 条坑 |
| 10 | `backend/CLAUDE.md` | 后端 rules：DDD 四层 / 命名 / 返回结构 / 时间 / 错误 / 风控 / 事件 / 可观测 / 技术栈 |
| 11 | `frontend/CLAUDE.md` | 前端 rules：组件统一 / 四类组件用法 / 数据获取 / 颜色 token / 响应式 / 交付 |
| 12 | `docs/trading-engine.md` | 撮合引擎：订单状态机 / 下单时序 / 五档吃单算法 / 账务规则 / 撤单+资金冻结解冻 / gap 码 |
| 13 | `docs/trading-rules-reference.md` | 真实 A 股交易规则基准（涨跌停精确计算 / 价格笼子 / 申报单位 / 费用口径 / 交收三态 / 临时停牌） |
| 14 | `docs/risk-control.md` | 风控引擎（三层 / Role mandate / 限额 / 熔断 / 四闸门 / 四道关） |
| 15 | `docs/account-ledger.md` | 账户资金模型（资金三态 / 四表 / T+1 / 对账不变量） |
| 16 | `docs/collection-schedule.md` | 采集调度表（常驻进程 / 交易日时间轴 / 锁与租约） |
| 17 | `docs/mcp-tools.md` | MCP 工具清单（交易6对齐券商柜台 / 行情6 / 分析5 / 唤醒3 / 字段级schema） |
| 18 | `docs/backtest-engine.md` | 回测引擎设计（draft：已实现基线边界 / 目标设计 / 防未来函数 / 未实现清单） |
| 19 | `docs/security.md` | 安全细则（认证/授权/风控/防自激/apikey 生命周期/注入防护/隔离） |
| 20 | `docs/notification.md` | 通知通道（三方向 / Push 唤醒通道 / 可靠性 / 优先级映射 / 通知模板） |
| 21 | `docs/testing.md` | 测试规范（金字塔 / 交易规则精确单测 / 回测对拍 / 数据质量） |
| 22 | `docs/frontend-pages.md` | 前端页面结构（5 栏 行情/自选/对话/大赛/我的 / 组件树 / 数据获取 / 图表封装） |
| 23 | `docs/deployment.md` | 部署运维（环境隔离 / 服务拓扑 / CI/CD / 备份 / 监控告警） |
| 24 | `docs/config-and-decoupling.md` | 高内聚低耦合 + 配置分离（耦合两条路 / 配置四分类 / 配置服务统一入口） |
| 25 | `docs/agent-listener.md` | 本地常驻监听进程（长连接+轮询兜底 / 本机无头唤起 / 权限分级 full·held / 限流隔离） |
| 26 | `docs/agent-onboarding.md` | 首次配置向导（边界配置5问 / 档位→mandate / 用户只定边界·agent自主决策） |
| 27 | `docs/contest-config.md` | 比赛赛制参数化（赛期/资金/约束/淘汰/奖励/token预算/记忆 7 组参数，管理员后台配） |
| 28 | `docs/data-model.md` | 全项目数据字典（证券行情/事件中枢/身份/agent状态/交易/比赛/横切 7 领域表+字段+关系） |
| 29 | `docs/event-catalog.md` | 事件类型目录（market/risk/trading/agent/schedule/system/contest/human 8 类 40+ 事件） |
| 30 | `docs/api-reference.md` | REST API 清单（前端调用，统一 /api/v1 + envelope + 错误码，与 MCP 并行） |
| 31 | `docs/data-source-port.md` | 数据源适配器接口（Port 抽象 / Quote·Kline·Snapshot·News / Adapter 清单 / 10 条硬约束） |

## 二、已聊但记录零散（⚠️ 需补强成系统）

| # | 主题 | 现状 | 补到哪 |
|---|---|---|---|
| A | **风控引擎细则** | ✅ 已补 → `docs/risk-control.md`（三层/mandate/限额/熔断/四闸门） | 完成 |
| B | **撮合 / 订单状态机** | ✅ 已补 → `docs/trading-engine.md`（时序图 + 五档吃单 + 账务 + gap 码） | 完成 |
| C | **账户 / 资金模型** | ✅ 已补 → `docs/account-ledger.md`（资金三态/四表/T+1/对账） | 完成 |
| D | **MCP 工具清单** | ✅ 已补 → `docs/mcp-tools.md`（23工具/交易6对齐柜台/统一返回） | 完成 |
| E | **采集任务调度表** | ✅ 已补 → `docs/collection-schedule.md`（进程/时间轴/锁与租约） | 完成 |
| F | **前端页面结构** | ✅ 已补 → `docs/frontend-pages.md`（8页/组件树/数据获取/图表封装） | 完成 |
| G | **回测引擎** | ✅ 已补 → `docs/backtest-engine.md`（**draft**：已实现基线边界 + 目标设计 + 未实现清单）；✅ 首个可跑基线（快照回放 + MA20 放量，item 178）→ `docs/backtest-baseline.md` | 文档完成；实现缺口：策略回测同链路 / 策略回测接五档与滑点 / 除权修正等（撮合侧贴板排队已有只读回放 `backtest_limit_queue.py`；见 backtest-engine §九、backtest-baseline §八） |
| H | **安全细则** | ✅ 已补 → `docs/security.md`（认证/授权/防自激/apikey/注入/隔离） | 完成 |
| I | **通知通道** | ✅ 已补 → `docs/notification.md`（三方向/通道/可靠性/优先级） | 完成 |
| K | **测试规范** | ✅ 已补 → `docs/testing.md`（金字塔/精确单测/对拍/数据质量） | 完成 |
| J | **部署 / 运维** | ✅ 已补 → `docs/deployment.md`（环境/拓扑/CI/CD/备份/监控） | 完成 |
| L | **高内聚低耦合 / 配置分离** | ✅ 已补 → `docs/config-and-decoupling.md`（耦合两条路/配置四分类/统一入口） | 完成 |
| M | **Agent Listener（本地监听）** | ✅ 已补 → `docs/agent-listener.md`（长连接+兜底/本机唤起/权限分级/限流隔离） | 完成 |

## 三、实现缺口（❌ 代码已承诺、尚未落地）

> 2026-11-22 盘点：对照 README/CLAUDE.md/docs 的承诺与 12 个 router / 23 页面 / 35 迁移 / 32 MCP 工具，agenda 腿通、watch 腿已接通（涨跌停 + 自定义阈值 + 指数/涨跌家数目标，`source=user` 自选已纳入评估）、collector 从未实现、后台 9 模块只做 3 个。以下是「文档说能、代码里没有」的断链，按建议落地优先级排序（#1 优先）。

| # | 缺口 | 现状（断在哪） | 落地点 |
|---|---|---|---|
| 1 | **watch 永不触发** | ✅ 已落地（2026-11-22）：`main.py` 新增 `watch-evaluate` 周期任务（默认 30s，`WATCH_EVAL_ENABLED` 可关），`app/agent/application/watch_evaluator.py` 评估 `source=agent` 观察池的涨跌停并投 `market.watch_hit`（P1，payload 带 `target_agent_id` 定向唤醒 owner，dedupe 每 agent/代码/方向/天一次）。✅ **自定义条件**（2026-11-22 收尾）：迁移 `20261126_watch01` 给 `watch_item` 加 `conditions jsonb` / `on_trigger` / `expires_at`，领域 `evaluate_watch` 按阈值（AND，`Decimal` 比较）判定并发 `trigger=custom`，`on_trigger=once` 首命中即把 `expires_at` 置为当次评估时刻（与事件同事务）；`watch_create` 三参数透传、非法值回 400。✅ **item 234**（2026-11-26）：`source=user` 自选纳入评估（用户提醒命中同样定向唤醒该条自选所属 agent），`market.watch_hit` payload 补 `conditions` 快照与 `triggered_at`、dedupe 加 `watch_item_id`（同代码多阈值不互相压）；`POST /watchlist` / MCP `watch_create` 未传 `expires_at` 默认 +30 天、过去时间回 422；前端自选表单暴露到期日（默认 30 天）、条件（涨跌幅 / 价格，AND）、`on_trigger`（只提醒一次），表格加「条件」「到期」列（过期高亮）。✅ **item 264**（2026-11-27）：watch 目标从个股扩到**指数**（`sh`/`sz`/`cyb`/`kc50`/`bj50`/`hs300`，走 `GetIndexSnapshot`，metric 开 `price`/`change_pct`）与**全市场涨跌家数**（`market`，metric 为上涨/下跌/涨停/跌停/炸板家数），复用 `market.watch_hit`（payload 加 `subject_kind`/`metrics`），指数与广度 `conditions` 必填；广度由 `GetMarketBreadth` 从 sector_live 全市场快照现算 + 三池计数（60s 进程内缓存，不开新上游）。**仍缺**：前端条件只暴露 `price` / `change_pct` 两个 metric（`limit_up` / `limit_down` 是「涨停价 vs 某数」的客观比较，用户无法预先知道涨停价，空条件即涨跌停提醒），且自选表单尚无指数 / 涨跌家数目标与对应 metric 选项（当前只能经 MCP `watch_create` / REST 创建）；per-agent 阈值配置未做 | 完成（前端表单待补） |
| 2 | **盘中快照无落库** | ✅ 已落地（2026-11-22）：新增 `quote-snapshot` 周期任务（默认 30s，`SNAPSHOT_ENABLED` 可关），`app/marketdata/application/collect_snapshot.py` 在连续竞价 + 交易日把「持仓 ∪ agent 观察池 ∪ 手工配置 ∪ 当日强势股」的快照写入 `quote_tick`（≤200 只）与 `quote_book`（≤50 只，腾讯批量五档），`ON CONFLICT (code, ts) DO NOTHING` 幂等；缺五档源只落 tick 并记 gap，不伪造五档。**边界**：不采全市场，范围与上限见 `collection-schedule.md` | 完成（保留期/分区待定） |
| 3 | **风控闸门无操作面** | ✅ 已落地（2026-11-22）：后台 `/admin/risk`（`pages/admin/AdminRiskPage.tsx`）——紧急停止开关（二次确认 + 原因）、熔断列表（生效中/已解除/全部，可人工解除并留备注）、异常暂停三阈值只读展示；后端新增 `trading/api/admin_risk_routes.py`（`GET /admin/risk/status`、`POST /admin/risk/kill-switch`、`POST /admin/risk/breakers/{id}/clear`）。`anomaly_pause` 落地为「异常下单行为熔断」（`domain/anomaly.py` + `application/anomaly.py`，复用 `risk_breaker` 表 `kind=anomaly_pause`，不新增迁移），触发单笔 > 20 万 / 每小时 ≥ 20 笔 / 当日 ≥ 100 笔，命中即拒本单 + 置位 + 投 `risk.anomaly_pause`(P0)，当日只拦买入，人工解除。**仍缺**：`anomaly_pause` 的「暂停事件唤醒」半边（需 events 中枢认 trading 的冻结状态，另一切片）；kill_switch 未做全局横幅与配置中心参数编辑 | 完成（唤醒半边待做） |
| 4 | **审计只写不读** | ✅ 已落地（2026-11-22）：`GET /api/v1/admin/audit`（`app/system/api/admin_audit_routes.py`）+ 后台 `/admin/audit` 页（`pages/admin/AdminAuditPage.tsx`）。`shared/audit/store.py` 增 `audit_where()`（`list_audit` 与新增 `list_audit_page` 共用同一条 where）与真分页 `list_audit_page`（`{total, items, page, page_size, total_pages}`，`page` 越界收敛，count 与数据页同条件）；过滤 `action`/`actor_type`/`actor_id`/`subject_type`/`subject_id`/`trace_id`/`result`/`since`/`until`，枚举值非法回 400 `audit.invalid_filter`；权限复用 `audit:log:read`（不新增权限点、不新增迁移）；前端表格 + 过滤（action / 起止时间 / actor_type / result）+ 分页 + 行内展开 `detail`。**仍缺**：trace 聚合视图、CSV/JSONL 导出、`audit_log` 无 IP/UA 列 | 完成（trace/导出下一片） |
| 5 | **news_get 恒空** | ✅ 已落地（2026-11-22）：新增 `news-collect` 周期任务（默认 20 分钟，`NEWS_ENABLED` 可关），`app/marketdata/application/collect_news.py` 去重后 `ON CONFLICT (id) DO NOTHING` 落 `news`，`news_get` 不再恒空。✅ **三源聚合**（2026-11-22）：`app/marketdata/infrastructure/news_source.py` 增 `ClsNewsAdapter`（财联社电报，题材 `subjects` 过滤栏目名）与 `WscnNewsAdapter`（华尔街见闻全球，sectors 常空是预期），与 `ThsNewsAdapter` 三源 `asyncio.gather` 并发拉取、单源失败记 `news:fetch_failed:<source>:<异常名>` 不拖垮其余；读路径同题归并（主源 cls>wscn>ths，key=`re.sub(r"\s+","",title)[:40]`）已下推 SQL（`search_news_dedup_page`，`count(distinct title_key)` + `distinct on` 取当页再 join 正文），不再全表物化；库内原始记录保留。**边界**：仍只取各源首页 ≤50 条、不做情感分析；`news` 表无保留期清理 | 完成（情感分析/保留期清理待做） |
| 6 | **竞价榜 / 资讯停在最后一次导入** | ✅ 已落地（2026-11-22）：`auction-snapshot` 每日任务（09:25:05，`AUCTION_ENABLED` 可关）在 09:25–09:31 窗口 + 交易日内跑一次，`app/marketdata/infrastructure/auction_source.py` 的 `EastmoneyAuctionAdapter` 滚东财全市场 clist，`collect_auction.py` 去重后 `ON CONFLICT (code, trade_date) DO UPDATE` 落 `auction_daily`；资讯侧见 #5（三源并发采集，任一源失败不影响其余）。**边界**：`match_ratio`（竞价额/昨日成交额）留空（历史额拿不到，查询时现算）；上游不稳定时整轮记 gap 不崩；**失败可见性（2026-12-02）**：窗口内瞬时失败只重试，窗口关后（≥09:31）当天仍无 `auction_daily` 行则 `task_run` 记 error + `market_data_gap` 写一行（`data_point=auction`、`all_sources_failed`）+ `system.data_gap` 事件，竞价不可回填只记缺口 | 完成（上游稳定性待观察；缺口行不会自动 resolve） |
| 7 | **四张表没有日更生产者** | ✅ 已落地（2026-11-23，item 115）：`market_intraday` / `pool_flow` / `margin_north_daily` / `overseas_kline` 此前只有 11-19 的一次性 bootstrap 写入、无任务续写。现分别挂到 `intraday-snapshot`（连续竞价每 3 分钟）/ `pool-flow`（16:15，聚合当日已落库的池子×成分×资金流）/ `margin`（16:25，东财 `RPTA_RZRQ_LSHJ`，逐行写默认最近 5 个交易日，窗口内自愈）/ `overseas`（16:20，9 条外盘指数 520 根），全部按主键幂等 + 非交易日不跑（调度器交易日守卫）+ 失败落 `task_run` error 且 `CancelledError` 继续抛。✅ **item 148 取舍**（2026-11-24）：`margin_north_daily` 瘦身改名 `margin_trade_daily`（删北向三列，迁移 `20261217_margin_trade_daily`）；`market_intraday` 加 90 天保留期 + 16:35 `intraday-purge`；`pool_flow` 保留（16:15 生产者 + `TABLE_SPECS` 检查在）。**仍缺**：`margin_trade_daily` 的 9 行 bootstrap 历史值单位是「亿元」，与现契约「元」不一致（读侧只取最新一行，暂不影响页面，做历史对比前要先归一）；`pool_flow` 无业务读路径（只有写/健康/重算入口），长期不接读侧需重新评估去留；`pool_flow` 历史行（≤11-19）口径无法追溯（源脚本已删除），`share_pct` 无读路径 | 完成（数据归一/pool_flow 读侧另议） |
| 8 | **历史权益序列补不出来** | ⚠️ 部分落地（2026-11-23，item 109 切片 2）：`account_equity_daily` 上线后每个交易日 15:40 写一行，日历的 `days[].pnl` 已有两种口径（含出入金 / 剔除出入金）。**断点**：表从上线那天才开始攒，之前的交易日在日历里仍是 `null` + `pnl.history_unavailable`（`day_start_equity` 每天被覆盖，历史权益不可回推，不编数）；日历把「当前有效绑定账户」当一组聚合，账户在区间中途解绑/新绑会让那几天的口径跳变 | 历史不补（口径上补不出来）；若要「账户维度」不受绑定变化影响，可在 `/calendar` 增加 `account_id` 过滤，另一片 |
| 9 | **当日 `kline_daily` 截面不齐** | 缺口（item 117 审计发现）：`kline-daily` 日任务 15:10 起跑、单班预算 900s（`KLINE_TASK_BUDGET_SECONDS`），全市场约 5900 只 × 0.9s ≈ 1.5 小时，一天只补得完约 1/6，跨日才续跑。后果：任何「当日全市场截面」都不能靠库——`/market/ranking` 因此**继续读上游**（DB-first 改造里唯一明确没做的接口）。修法二选一：把回补拆成多轮/多进程提高吞吐，或引入一份盘后一次性截面快照表；修完再谈排行读库。✅ **2026-11-24 复测**：当日截面已齐——`kline_daily` 最新日 5576 行 / `securities` 5927 只（缺的 351 只多为长期停牌），rank 读库的前提成立，`/market/ranking` 已按 item 172 切到 DB-first | 完成（当日截面） |
| 10 | **`sector_member` 只有 code/name/weight** | ✅ 已落地（2026-11-24，item 174）：成分关系表仍不加行情列，读路径把每周刷新一次（本周未成功时按交易日补跑）的 `sector_member` 与 `kline_daily` 按股 `LEFT JOIN LATERAL` 取**每只股票自己最后一根日线**，`/market/sector/{code}/members` 与 `/profile` 的 members 不再打上游。`turnover_pct` 用 item 172 已合入的 `domain/turnover.py::turnover_rate`（该股最后一根日线的 `volume ÷ securities.float_shares`），缺股本或当日无成交为 `null` 并计入 `turnover_missing_count`，不填 0。口径：原价不复权、`stale` 可能是停牌也可能是当日日线未采到（见 #9），无日线返回 `null` + `quote_missing`。实测最大板块 BK0596（2000 只）热查询 30ms / 冷 466ms；全库 98368 行成分行情命中率 99.65%（缺的 343 行主要是 B 股 900/200 开头） | 完成 |
| 11 | **`securities` 无流通股本 → 换手率算不出** | ✅ 已落地（2026-11-24，item 172）：迁移 `20261225_security_float_shares` 给 `securities` 加 `float_shares` / `float_shares_as_of`；15:15 的 `float-shares` 周更任务从东财 `clist` 的 `f21`÷`f2` 刷全市场股本（实测 5578 只有值、与库内交集 5577，当日日线 5575 只**全部**有分母；选股 S1 起改为**日更 15:06**，见 `docs/collection-schedule.md`）。**换手率不存列，读出时算**（`domain/turnover.py`，RATIO，缺一侧即 NULL）。`/market/ranking` 因此改为 DB-first（≥15:30 读库，盘中走实时，库空回源）。**仍缺**：约 350 只长期停牌股没有股本值（它们的日线通常也没有，排行里不出现）；`float_shares_as_of` 早于日线日时换手率会偏大，读侧只透出快照日不做校正 | 完成 |
| 12 | **held 每日笔数按 `audit_log` 现数，会随历史变贵** | 缺口（item 138 评估发现，未动迁移）：`shared/audit/store.py::count_held_orders` 的 where 是 `action='place_order' AND result='success' AND actor_id=:agent AND created_at>=:今日零点 AND detail['access'].astext='held'`，而 `audit_log` 只有 `(actor_type,actor_id)`、`(action,created_at)`、`created_at`、`trace` 那几个单列/双列索引——**没有 `(actor_id, created_at)` 复合索引，也没有 jsonb 表达式索引**，所以每次 held 下单会走 `(action,created_at)` 索引扫出全平台当日所有下单审计再逐行判 `detail`。一天几十笔的量无所谓，agent 数量上来会变成每条 held 下单一次 O(全平台当日委托数)。**建议**（任一即可，等有量再选）：① 加表达式索引 `ON audit_log ((detail->>'access'), actor_id, created_at) WHERE action='place_order' AND result='success'`（Postgres 11+ 支持表达式 + 部分索引，最贴现有查询）；② 给 `oms_order` 加 `access`/`session_id` 列并在 `(account_id, created_at)` 上数（改数据模型，但受 `ix_oms_order_*` 复用）；③ 单独一张 `agent_held_quota(agent_id, trade_date, used)` 日汇总表（幂等 +1，最省查询但多一处状态要维护）。**不要**在计数里加 `LIMIT`/缓存：额度是限权判定，读旧值等于放行超额单 | 观察，量上来再切（须带迁移 + 往返验证） |
| 13 | **owner 不能自己给本金池加钱** | ✅ 已落地（2026-11-24，item 153）：此前只有管理员 `AdminGrantCapital`，owner 要加钱无入口、无审计、无上限。现增 `POST /api/v1/my/capital/deposit`（模拟入账，只进池不自动分配；单次/每日上限走 `CAPITAL_DEPOSIT_MAX_PER_REQUEST` / `CAPITAL_DEPOSIT_DAILY_LIMIT`；`Idempotency-Key`/`request_id` 幂等；审计 `my.capital.deposit`），`/me` 概览加「本金池」卡、`/capital` 加钱按钮，少两跳。apikey 身份仍不能加钱。**已停用**（2026-11-27，item 281）：owner 定案不允许用户主动加钱——默认 100 万够用，亏完说明策略不行；端点改为 403 `capital.deposit_disabled`（配置 `CAPITAL_DEPOSIT_ENABLED` 可重开），前端加钱入口与弹窗已移除，以后加钱走 admin 申请流（未做） | 已停用（item 281） |
| 14 | **板块资金本地聚合的四个结构性缺口** | ⚠️ 部分覆盖（2026-11-24，item 170）：本地 Σ成分股已经能复现上游（11-19 对拍：industry 496/496 可比、2 个超 5%、中位相对误差 4e-8；concept 483 可比、2 个超 5%），但四件事结构性做不到：① **11-20..11-23 的全市场个股资金流补不回来**——`ulist.f62` 是「当日累计」，隔日归零，这几天只有三池+持仓 146/199 只（覆盖率 2.6%/3.6%），审计脚本 `backend/scripts/sector_flow_audit.py` 只报不编；② **sw1/sw2（31+124 个申万板块）没有成分股**，只能一直读上游；③ **70 个动态/风格板块**（昨日连板、东方财富热股、反转股、破发股…东财每天重算成分）不本地算，标 `sector_flow.dynamic_members`；④ **`sector_member` 没有历史快照**，对拍历史日期只能用「今天」的成分（11-19 那 4 个超 5% 的板块正是成分漂移，不是算法错）；⑤ 成分里的 B 股（900xxx/200xxx）与停牌股永远没有 A 股资金流，覆盖率分母只算当日有行情的成分股 | ①不补（口径上补不出来）；②③④按设计保留 gap；⑤已按「当日可交易成分」处理。若将来要给历史日期做严格对拍，需要给 `sector_member` 加按日快照（另一切片，会日增 ~97k 行） |
| 15 | **北交所涨停价取整口径与 `trading_rules` 不一致** | 缺口（item 175 对拍发现）：`shared/kernel/trading_rules.py::limit_prices` 统一用 `ROUND_HALF_UP` 到分，但真库 2026-09..11 全市场日线显示北交所实际是**向下取整**——12 个「收在涨停价」的交易日全部等于向下取整值、0 个等于四舍五入值（920489 9.65×1.3=12.545→12.54，920096 27.52×1.3=35.776→35.77），沪深创科则相反（836 个四舍五入 vs 0 个向下取整）。目前只影响「理论涨停价」展示/校验的边界值：向下取整价更严，买单不会因它被放行越界，所以下单链路暂不动；`domain/board_count.py` 的连板自证已按北交所向下取整实现。**待定**：是否给 `limit_prices` 加板块分支（要回归 trading 全部价格校验用例） | 未排期（无实际损失，等有北交所下单需求再切） |
| 16 | **`auction_daily.auction_volume` 两天历史行仍是「手」** | ✅ 已处理（2026-11-24，item 181 收尾）：owner 批准后，`scripts/fix_volume_unit.py` 补 `auction_daily` 分支（`--what kline\|auction\|all`），`--what all --apply` 把 `auction_daily` 2026-11-20（5523 行）+ 2026-11-24（5560 行）共 11083 行、`kline_daily` 7 个交易日 5701 行全部 ×100 归成股；复跑 dry-run `nothing to fix`。读侧兜底（`normalize_volume` / `volume_unit_fixed_bars`）已删。1994 年 3 行 ratio 0.001 不自动改，留人工 | 完成 |
| 17 | **盘口缺失/过期时订单静默挂着** | 缺口（item 207 排查副产物）：撮合每轮对拿不到或超过 10s 的盘口只在本轮 summary 里记 `book.missing` / `book.stale` 就跳过，订单本身仍是 `submitted`，agent 侧只看到「未成交」，看不出是「价格没到拦截线」还是「撮合根本没数据可用」。订单不废是对的（下一轮再看，见 `docs/trading-engine.md`），缺的是可见性 | 未排期：候选①在委托列表/详情返回「本轮跳过原因 + 最近一次撮合尝试时间」（要落列或从 `task_run.result` 反查）；②连续 N 轮因数据跳过时投一条通知/事件。收盘后另开一片 |
| 18 | **没有会话号的 run 在后台上下文页不可见** | 缺口（item 243 后续，PR #73 的 review 指出）：`context_session_id IS NULL` 的行（老 listener、**CLI 新开会话的首轮快照**——快照在 spawn 前上报，那时还没有会话号、按设计不回填、会话无关运行）默认不进会话列表，`__ungrouped__` 详情也已 404。这些行不是历史垃圾，但后台没有入口：只能 `GET /api/v1/admin/runs/{run_id}/context` 按 run 查，Prompt 审计 tab 虽然列着 `run_id` 却没有「看上下文」的链接 | 未排期：候选①Prompt 审计 tab 每轮加「看上下文」入口（接口已有，只缺 UI，最省事）；②会话列表把 NULL 行按 run 逐条展示（聚合桶的替代，要定分页口径）；③CLI 传输在拿到会话号后异步回填（要动「审计先于执行」的时序，风险最大） |
| 19 | **`oms_order_reject` 是一张死表（有表有端口，没有写入方也没有读取方）** | 缺口（2026-12-07 拒单集中视图切片发现）：`trading/infrastructure/models.py::OmsOrderReject`、`domain/ports.py` 的 `add_rejection`/`list_rejections`、`infrastructure/sql_repository.py` 的实现都在，但全仓 `add_rejection(` 除定义外**零调用**——下单被拒只投 `trading.order_rejected` 事件，不写这张表；`list_rejections` 也没有 REST/MCP 入口（只能按单账户在代码里调）。后果：想按账户/时间/拒因码稳定回查拒单没有持久化来源，用户端拒单视图只能读 `/my/activity`，而它依赖 `wake_queue`（agent 退订或 `severity_cap` 过滤掉 P1 就看不见）。**建议二选一**：① 在 `orders.py` 的 `DomainError` 分支同时 `add_rejection`（与事件同事务），再加用户端（按 owner 扇出）与 admin 的只读列表——能脱开唤醒队列；② 认定事件流是唯一事实来源，删表、删端口、删仓储方法，别留半套。选 ① 要补迁移回归与去重口径（同一 as_of 重试） | 未排期（二选一，需先定口径；当前视图已用事件流兜住用户端） |
| 20 | **账户/订单「锁前读、锁内整行写」残余（item 85 评审 P2/P3）** | ⚠️ 部分修复（2026-12-10，PR #288 第三轮补评审二轮 P2）：`get_order_for_update` 已加 `populate_existing`（撤单/日终废单/撮合/竞价结算/收口锁内必读库值）；日终废单、账户收口与**竞价结算**（`SettleOpenAuction`，同一会话跨 per-order commit，旧实现第二单抹掉并发入金 97989.98 vs 147989.98）的锁内账户读改 `get_account_for_update`；强制持有 ORM 旧实例的回归用例见 `tests/test_trading_order_atomicity_db.py`（4 条 `*_orm_instance_held` + 1 条竞价结算同会话跨单探针）。**仍缺**：① `binding.py` 改名/归档/恢复与 `admin_account_routes` 规则更新仍是锁前读后整行写（同类陈旧回写风险）；② `get_position(for_update=True)` 保持身份映射语义（`liquidation._cancel_open_orders` 同事务多张卖单依赖累计解冻，不能全局加 `populate_existing`）；「会话内首读」约定对**同一会话跨事务复用仓储的循环路径不成立**——`expire_open_orders` 卖单废单每单 commit，第二张卖单会读到旧持仓对象、`frozen_qty` 泄漏（评审二轮 P3-2 实测泄漏 100 股），未修；③ `get_account(for_update=True)` 不能加 `populate_existing`（`refund_archived_account` 依赖未提交的 `archived_at`），约定外的新调用方会读到旧值；④ `place_order`（position→advisory→account）与 `liquidation`（account→position）锁序相反，理论可死锁（存量，评审二轮已实测 40P01，基线同样复现）；⑤ protect 极端价格（`take_profit_price=1e100` 抛 `InvalidOperation` 变 500；`stop_loss_price=1e-100` 静默舍入为 0.00 变无止损）是存量问题；⑥ ~~基线漂移：全新库上 `oms_auction_settlement.id` 是 uuid 无默认值（迁移 20261279 与模型不一致），任何竞价结算写入直接 `NotNullViolation`，需单独修迁移~~（2026-12-10 已修：迁移 `20261283_auction_settlement_id` 把 id 对齐模型 bigint 自增，downgrade 可逆、已有行保留；`ix_oms_auction_settlement_status` 的列组合漂移（模型声明单列 `status`、迁移 20261279 实际建 `(trade_date, status)` 双列）也已由 PR #292 的模型对齐关闭——`alembic check` 漂移 11→9；剩余 9 条存量：`auction_price` 精度（迁移 12,3 vs 模型 PRICE 10,3）、`ix_oms_order_auction_pending` 的索引列、`fact_indicator_daily_*` 分区表差异等，另行排期） | 未排期（候选：① 把 `save_account`/`save_position` 改为只写变更列或统一「锁内重读」原语；② 卖单废单改列读；⑤ 给 protect 价格加下界与精度校验；⑥ ~~补一条对齐模型的迁移~~（已完成，见左列）） |
| 21 | **结算冻结快照不校验「赛末最后一个交易日」** | ⚠️ 部分覆盖（2026-12-10，item 87 + PR #291 评审 P3）：结算与冻结榜单只读 `leaderboard_snapshot` 里 `trade_date <= end_date` 的最后一条快照，赛后价格不再改写名次（P1-07 已修）；在册报名**全无**快照时以 `settlement.snapshot_missing` 失败。**仍缺**：competition 域不接交易日历，若 15:10 收盘作业恰好漏掉 `end_date` 前的最后一个交易日、但更早有快照，结算会按「最后可用快照日」发奖且不报错；同源形态（PR #291 评审 P3）：`final_date` 取全表快照的最大交易日，当只有已淘汰/已退赛行有该日快照、在册报名全停在更早日期时，结算照常成功、在册选手全部拿不到名次与奖金（回执 `gaps` 有 `agent:*.snapshot.stale`，但接口仍是 200）。修法：结算前按交易日历校验「end_date 前最后一个交易日是否已有快照」（引入 marketdata 只读 port），或让收盘作业在写满当日快照后落一条「结算就绪」标记 | 未排期（漏跑是低频；先靠 `task_run` 告警发现；stale 形态靠结算回执 gaps 排查） |
| 22 | **报名失败补偿只退报名费，不回滚已分配本金**（审计 P2-02） | 缺口（item 87 明确不动）：`JoinContest` 先建比赛账户并分配 `initial_capital`（幂等键 `contest:{id}:capital:{agent}`），再写 entry；entry 落库失败时补偿只把报名费退回本金池，已分配本金留在比赛账户里、没有 entry 引用它。重试报名会复用同一账户（分配幂等），但**永不重试**时这笔本金就一直停在「有 contest_id、无报名」的账户上，`diagnose_contest_accounts.py` 的现有口径（赛事结束/取消/缺失）也扫不到。修法：失败补偿里一并 `release_contest_account`（要小心与重试复用的竞态），或让诊断脚本增加「比赛账户无 entry」一类 | 未排期（P2；先靠人工/诊断脚本兜底） |
**其它已识别（未排期）**：后台 `/admin/{datasources,events,tasks,admins}` 仍占位（`config` 配置中心、`agents` 只读、`audit` 只读检索已做）；`analysis` 已落龙头候选池（切片 1，见 `changelog.md`），尚缺盘后定时打分与前端候选池页；`strategy` 已落 Role/Playbook 两张表 + 6 个 MCP 工具（切片 2，见 `changelog.md`），尚缺挂到 agent 的接线、风控按 `allowed_playbooks` 拒单、前端选择页与 Plan 状态机；**角色与打法都已改为用户私有 + private/public 可见性**（`role.user_id`/`role.visibility` 见迁移 `20261123_role_owner`，`playbook.user_id`/`playbook.visibility` 见 `20261124_playbook_owner`）：同一用户名下所有 agent 共用，他人 public 只读，`shared` 保留为与 `visibility` 同步的兼容列。

## 三·五、执行链待实现（设计已出，未排期）

> 设计：[`design/execution-chain.md`](design/execution-chain.md)；现状：[`design/execution-chain-research.md`](design/execution-chain-research.md)。按「保命优先」排序，每片在 design 里有改动点/依赖/验收/风险四要素。

| 序 | 能力 | 现状 | 设计锚点 | 依赖 | 状态 |
|---|---|---|---|---|---|
| 1 | **原生止损/止盈 OCO** | 只有 `risk.stop_loss/take_profit` 提醒链；无服务端保护单 | design §5 | 无（PR-3） | 待实现（P0） |
| 2 | 条件单（价格/涨幅/封单/时刻 → 四种动作） | `order_place` 无 trigger 参数 | design §6 | S1 触发引擎 | 待实现（P1） |
| 3 | 改单 replace / 批量撤 cancel_all | 只有单笔 `order_cancel` | design §7 | 无；S1 后需处理保护 re-parent | 待实现（P1） |
| 4 | 委托状态机补全 + `order_triggered` 事件 | 五态已存在；触发无事件 | design §8 | S1 | 待实现（P1） |
| 5 | 拒因结构化回显 | 拒码只在 message/detail，MCP 丢 detail | design §9 | 无；`price_band` 可先落 | 待实现（P2） |
| 6 | breakers 完整枚举 + 解除路径 | 只有 kill_switch/daily_loss/anomaly_pause；`freeze_all` 是文档漂移 | design §10 | S1、S7 | 待实现（P2） |
| 7 | 自成交保护 | 代码零实现 | design §11 | S6 熔断枚举 | 待实现（P2） |

**建议排期**：保命最小集 PR-1/2/3/4 ≈ 7–8 人日；全量 9 片 ≈ 16–20 人日（design §13）。

## 三·六、已知 P3（未在本片处理）

> 2026-12-04 P7 片已处理原 1–3 项（derive_lhb 跨日折叠、竞价 code 归一、
> 混合日期批量 DELETE 覆盖），复审收尾片（同日报道）又把**派生表** `replace_lhb_derived`
> 的混合日期整删收窄到「只重写完整覆盖的目标日」，并把 `SyncLhb` fact 的 `market`
> 字段口径（营业部行数 → 0/1 标记）显式披露；同日的 P8 片把**raw 明细层** `replace_lhb`
> 收到同一口径（非目标日只按 `(trade_date, trade_id)` 精确替换），P8 复审修复片又给 raw 层
> 补了目标日守卫（批次不含目标日明细时不整日删、记 `no_target_rows`）与精确删除段的事务
> 身份断言。P9 片把同一守卫补到派生层（`SyncLhb` 无目标日明细时跳过派生重写），并给
> `is_primary` 条数异常与「席位行为 0」加可见性（warning + fact）、补顺带日 `ON CONFLICT`
> 真库用例。P9 复审修复片又把 `primary_anomalies` 的计数键改为归一 code（与
> `replace_lhb_derived` 去重键一致）、把两层目标日判据统一为 `target_day_details`，
> 并按实际行为校正顺带日 warning、fact 字段口径与「席位行为 0」的成因描述。
> P9 收口轮再校正 `landed` / `market` 字段口径、≥2 primary 的营业部/家数说法与两处
> 测试/warning 文案，并把 Protocol 声明缺口登记进第 5 项。
> P10 片把派生统计的键口径统一为 `normalize_code`（`stock_stats` / `market_stat` /
> `org_stats` 按归一 code 去重 primary 留第一条，家数/金额/营业部桶不按混写重复计；
> raw 层不做归一，东财适配器解析时已归一，正常链路 raw 也是 6 位），补齐
> `SyncRepository.replace_lhb_derived` 声明与 template stub，并补多日 × 真库组合矩阵用例。
> `SyncRepository` 仍缺 `pool_codes` / `replace_kline_minute` 等被用例层直接调用的方法，
> Protocol 尚未完备（既有问题，另行收口）。
> 删除口径与目标日守卫两层均已对称。
> P16 片把第 6 项（analysis → marketdata 跨域 ORM import）收敛为 `table()` 列投影，
> 并新增 analysis 包的导入卫生守卫。
> 证据见 `docs/changelog.md` 的 P7 / P7 复审收尾 / P8 / P8 复审修复 / P9 条目、
> `tests/test_lhb_sync_window.py`、`tests/test_upsert_dedupe_multirow.py`、
> `tests/test_lhb_replace_delete_scope.py`、`tests/test_lhb_derived_guard.py`。
> 以下为仍然成立的遗留项。

1. **快照派生类「按日整删」的覆盖口径（`replace_pool_flow` / `rebuild_theme_daily`）**：P9 调查结论——**保持现状**；原描述需修正两处（`replace_theme_daily` 不在生产路径；`replace_pool_flow` 的覆盖收缩只来自成分快照）。
   - `replace_pool_flow`：唯一调用方 `SyncPoolFlow.execute`（16:15），行由同日已落库的三池 × **当前** `sector_member` 快照 × 同日板块/个股资金流聚合，单次调用只写 `trade_date` 一天。批次**可能**不覆盖整日，但两种成因都不丢「当前口径下仍有效」的行：① 板块成分调整后重算历史日，旧成分下的板块行不再生成——整日 DELETE 掉它们正是预期（旧口径已失效；改成按本批 code 精确删会让这些陈旧行永久留在同日）；② 某类池子当天无成分（未采集 / 确实没有）时该 kind 无行——但 `upsert_pools` 只增不删、`pool_codes` 读的当日池行不会凭空收缩，且整批为空时 `SyncPoolFlow` 提前返回 missing、不发 DELETE，不存在「先删后补不回」的路径。结论：保持整日 DELETE；代价是若未来出现会收缩当日池行的写入方，要重新评估。
   - `replace_theme_daily`：**不在生产路径**（只有测试调用）。`SyncStockThemes.execute` 走的是 `rebuild_theme_daily`——同一事务里 `DELETE ... WHERE trade_date` + `INSERT ... SELECT` 从当日 `stock_theme ∩ zt_pool` 整日重算；批次按构造覆盖整日（= 当日本地两张表的全部交集行），且两源表都只 upsert、不回退，重算只会看到同一份或更全的当日数据，不会删掉「用其它数据算出」的行。结论：保持现状；`replace_theme_daily` 列为 dead code 清理候选（本片不删）。
   - **LHB 已从本项移出**：raw 明细层 `replace_lhb`（`lhb_record` / `lhb_seat`）只整日替换本批完整覆盖的目标日，顺带日只按 `(trade_date, trade_id)` 精确删再 upsert；派生层 `replace_lhb_derived` 只重写目标日，顺带日**整体跳过、不写不删**（既有派生行原样保留）；无目标日明细时两层都跳过并记 `no_target_rows`（判据共用 `target_day_details`）。**显式代价**：顺带日期当日**未被本批覆盖**的 raw 行不会被删、派生行也不会被重写，若上游已在该日下榜某条记录或订正统计，它会一直是过期数据、直到该交易日被完整同步刷新（raw 层 warning 按日期点名条数）。触发前提是输入混入非目标交易日——正常生产链路不会发生（东财适配器按 `TRADE_DATE` 单日取数、每条明细按请求日盖章），属上游异常 / 重试混源 / 未来调用方的防护。口径与守卫见 changelog P8 / P8 复审修复 / P9 与 `docs/collection-schedule.md` 的「龙虎榜混合日期输入」行。
2. **check-layering 的 4 条基线违规（非本片引入）**：`python .claude/skills/arena-backend/scripts/check-layering.py` 报 4 条 `baseline.txt` 存量——`identity/application/skill_package.py` → `strategy.infrastructure.seed`、`strategy/application/backtest.py` → `marketdata.infrastructure.models`、`system/application/data_repair.py` → `analysis.infrastructure.repository`、`system/application/scheduler.py` → `marketdata.infrastructure.container`；本次另报 4 条 NEW（agent/identity 的 prompt 组合根），对应文件同样不在本片 diff 里。影响：application 层跨域 import 对端 infrastructure，违反四层单向依赖，边界会随时间变模糊。未修原因：均非本片引入；按 `.claude/skills/README.md` 的基线约定，清掉一条要在 PR 里说明理由，留给后续重构。
3. **竞价归一键隐含「跨市场 code 唯一」前提（P3，复审收尾片有意不改）**：`CollectAuction.execute` 的去重键与 `upsert_auction` 都用 `normalize_code` 归一后的 code（如 `600000`）。归一会剥掉交易所前缀/后缀，隐含「归一后的裸 6 位码在全市场唯一」的前提——A 股代码目前确实唯一（沪 60/68、深 00/30、京 4/8/920 不重叠），但如果将来出现跨市场同号或非 A 股标的混入 `auction_daily`，裸码去重会把不同标的误并成一条。未修原因：当前两个竞价适配器（东财 `parse_auction_row`、新浪 `parse_auction_line`）都只产出 A 股 6 位码，正常链路不触发；把去重键改成「归一 code + 交易所」要连带动 `auction_daily` 主键与读路径，收益低于风险，先登记口径。
4. **测试直调私有方法（P3，复审收尾片有意不改）**：`tests/test_collect_auction.py::test_apply_listing_limits_skips_invalid_code_directly` 直接调 `CollectAuction._apply_listing_limits`（私有方法）覆盖非法 code 分支——因为该分支经适配器路径不可达（适配器已过滤脏 code），公开入口测不到。未修原因：这是覆盖防御分支的唯一手段，把它改成公开入口需要人造一个会吐脏 code 的适配器（更重且仍非真实链路）；私有方法重命名会红这条测试，是「有意为之」的可测性取舍，不是缺陷。
5. **LHB raw/派生层的剩余口径前提（P8 复审登记，P9 收口大部分，P9 复审补剩余）**：
   - ~~目标日守卫只收窄 raw 层~~（P9 已修）：`SyncLhb.execute` 在本批不含目标日明细时跳过 `replace_lhb_derived`，保留目标日既有派生行并记 `no_target_rows` warning（与 raw 层同一原因串、点名目标日）；单日与「目标日有行」的多日路径行为不变。两层判据共用 domain 的 `target_day_details`（P9 复审修复），`derive_lhb_by_day` 不再预置目标日空组。用例：`tests/test_lhb_sync_window.py::test_all_stray_batch_skips_derived_rewrite_and_keeps_target_derived`、`tests/test_lhb_derived_guard.py`（真库，含行为等价锁）。
   - ~~`ON CONFLICT DO UPDATE` 的真实冲突语义没有真库用例~~（P9 补强）：`tests/test_lhb_replace_delete_scope.py::test_stray_segment_on_conflict_updates_existing_same_pk_row` 绕过「先精确删」直接调写入段 `_write_lhb_rows`，预置同主键旧行后断言被更新且只有一行。正常路径（单线程先删后写）仍无法确定性构造冲突，并发冲突本身仍无自动化用例。
   - ~~`is_primary` 恰好一条的前提~~（P9 加可见性，前提本身不变）：`SyncLhb` 派生前用 `lhb_stats.primary_count_anomalies` 按**归一 code**统计目标日明细的 primary 数（P9 复审修复；`sh600000` / `600000` 记为同一票，与 `replace_lhb_derived` 去重键一致），0 / ≥2 记 warning 点名 `code×条数`，fact 新增 `primary_anomalies`；P10 起三个派生函数在派生层统一按归一 code 去重 primary（留第一条），0 条仍无该票统计，≥2 条 / 混写不再重复计家数/金额，也不会把同一票两行送进仓储被静默吞掉（见下条）。
   - **未写入席位行按「无席位」处理**（P9 加可见性；升级 gap/error 仍待产品口径）：明细非空且席位行数 0 时 warning 按日期点名明细条数，fact 新增 `seats_empty` 0/1 标记；warning 只报「本批未写入任何席位行」这一事实，不归因于报表为空（席位缺名被丢弃、`TRADE_ID` 归属不上同样会造成 0 行）。**没有**升级成 gap/error——是否升级要产品定口径（与第 1 项同类的「缺数据算不算缺口」问题）。
   - **`ports.py` 的删除口径是注释式契约**：维持现状（加参数方案 c 已在 P8 否掉），签名表达不了「目标日整日删 / 顺带日精确替换」，接受此限制。
   - ~~`SyncRepository` Protocol 缺 `replace_lhb_derived` 声明~~（P10 已修）：`ports.py` 的 `SyncRepository` 补 `replace_lhb_derived` 声明（签名与 `SqlSyncRepository` 一致），`template.py` 补同款 `_todo` stub；契约测试 `tests/test_datasource_registry.py::test_sync_repository_declares_replace_lhb_derived_and_template_stubs_it` 锁 Protocol 方法面、`isinstance` 与 stub 行为，`test_sync_repository_replace_lhb_derived_signatures_stay_in_sync` 锁三方签名（参数名 / `KEYWORD_ONLY` / 默认值）。
   - **顺带日残留语义（P9 复审登记，本次不改）**：派生层对顺带日不写不删、raw 层只精确替换本批出现的主键；顺带日当日未被本批覆盖的行会留残，等该交易日完整同步才刷新。是否要「按日声明覆盖度 / 主动清理残行」是口径决定（涉及扩大删除面），本次不动。
   - **原始 code 归一口径（P9 复审 P2 只改了计数；P10 收口派生层）**：`primary_count_anomalies` 按 `normalize_code` 计数；**P10 起派生统计统一按归一 code 建键**（`stock_stats` / `market_stat` / `org_stats` 按归一 code 去重 primary 留第一条，家数 / 金额 / 营业部桶一致），**raw 层 `lhb_record` / `lhb_seat` 仍写 `detail.code` 原值**（东财适配器解析时已归一，正常链路 raw 也是 6 位；混写只来自非东财导入 / 回放 / 未来适配器）。是否在 raw 入口统一归一仍是后续口径决定，本片不改。
   - ~~`org_stats` 卖出桶累加 `seat.buy`~~（P11 已修 + 重算入口）：`lhb_stats.py` 的 `org_stats` 旧实现对 sell 侧席位累加 `seat.buy` 而非 `seat.sell`——卖出桶装的是卖侧行的**买列金额**：该列为 0 时表现为 `sell_amt=0`，非 0 时是错误非零值（开发库 sell-only 桶 67 个：33 个为 0、34 个错误非零，最大 ¥200,425,363.11；反例 2026-12-01 `000530`/机构专用 旧值 1,094,391.00；2026-11-19 起的既有口径 bug，P10 登记）。P11 改为 sell 桶累加 `seat.sell`（buy 桶与 `net_amt = buy_amt - sell_amt` 公式不变），用例 `tests/test_lhb_stats.py::TestOrgStatsSellBucket` 先红后绿；确认过 `lhb_org` 全仓无读取方（无 API/MCP/前端消费），修复不破坏任何现查询。历史派生行用 `backend/scripts/backfill_lhb_derived.py` 重算：按交易日从 `lhb_record` + `lhb_seat` 重建明细（复用读库链路 `DbSnapshotAdapter.get_lhb_detail`，`is_primary`/席位 side/金额均从列还原、**数值等价**——金额按 `numeric(18,2)` 标度读回，`top_net[].net_buy` 等 jsonb 字面量可能 `x.0`→`x.00`，按数值比较）→ `derive_lhb` → `replace_lhb_derived` 整日重写三张派生表，默认 dry-run（逐日打印将写行数与库内计数差）、`--apply` 才写库（会刷新该日派生行 `ingested_at`，预期行为）；record 有行而席位缺失的日期跳过并 warning，候选日全跳过、或窗口内**任一日失败**（部分成功也红）时退出码非 0（P11 复审 P2-1）。开发库 2026-11-30~12-04 已重算（`lhb_org` 431 行不变、`sell_amt` 非零行 256→386）。已知限制：同 code ≥2 条 primary 的异常日，重建批「留第一条」的顺序可能与原始采集批不同（正常链路每票恰好一条 primary，不受影响）。
   - ~~**席位 net 买卖榜直接相加的既有双计**~~（P12 已修 + 判据 + 真库重算）：旧实现 `stock_stats` / `market_stat` 把同一 primary 明细 `seats_buy + seats_sell` 的 `seat.net` 直接求和，同一席位两侧同现、且两榜行买卖两列同值（东财「重复行」形态）时该席位 `net` 被计两次；「互补行」（买榜行 sell=0、卖榜行 buy=0）相加恰为正确合并值。P12 抽出共享 helper `_seat_type_net`（`lhb_stats.py`）：跨买卖两榜按「完全相同行」（`seat_name + seat_code + buy + sell + net`）去重后求和；`org_stats` 口径不动（P11 已定）。判据（开发库 2026-11-30~12-04，primary 明细）：完全重复席位 **425 个**（inst 168 / normal 156 / north 101），双计毛差（重复行 |net| 合计）**¥10,181,892,094.10**，影响 `lhb_stock_stat` **186/393 行**（inst/north 桶 151 行）。规则由数据判定：去重后 Σnet 与逐席位手工重建在 north 210 / normal 389 条 primary 记录上 **0 差异**、169 条良构记录上 R0/R1/R2 三口径全等；R2（买榜取买、卖榜取卖，即 `buy_inst - sell_inst`）被否——它丢掉只在单榜出现的席位行上的对侧金额（5 日 north ¥76,001,090.71、normal ¥1,014,005,508.68、inst ¥373,476,142.72），如 2026-12-04 `002026` 山东威达 `sell_inst=230,933,544.50` 而该票席位真实净额 −30,508,181.39。真库重算（`backfill_lhb_derived --since 2026-11-30 --until 2026-12-04 --apply`，二次 `--apply` 幂等）：`inst_net_amt` 变 110 行、`north_net_amt` 100 行、`normal_net_amt` 93 行；`lhb_market_stat.inst_net_amt` 5 日全部更新，2026-12-01 `capital_state` 机构主导→分歧（其余日档位不变）；候选源（`analysis/infrastructure/repository.py:109-112`）163 条有 lhb 块的涨停票中 65 条变化（`LHB_BONUS_ENABLED=False`，候选分不变，仅数据口径修正）。数字溯源：P11 条目留存的「278 对 / 160 行 / ¥7,437,164,986.81」在当前库上按同判据**不可复现**（同判据实测 425 / 186 / ¥10.18B；另试过「按席位身份去重 367 对」「非零 net」等变体也对不上），本条目以实测为准。遗留：REST 龙虎榜明细页（`lhb_view.py`）仍用自己的展示口径（inst 取 `buy_inst - sell_inst`、north 直接把两榜 `net` 相加），**P13 已修，见下条**。
   - ~~**REST 龙虎榜明细页四净额与派生表不一致**~~（P13 已修 + 判据 + 真库重算）：展示层 `lhb_view.enrich_lhb_rows` 旧口径——inst = `buy_inst - sell_inst`（`buy_inst`/`sell_inst` 是适配器按买榜 inst.buy / 卖榜 inst.sell 求和，**不是** docstring 写的「官方统计」；相减丢掉单榜席位行对侧金额）、north/active 把买榜 + 卖榜 `seat.net` 直接相加（完全重复行双计）、normal 用残差（`净买额 − 前三项`）。真库 5 个交易日（2026-11-30~12-04）393 条 primary：inst **135 票**、north **100 票**、normal **321 票**与派生表不同（normal |差| 合计 **¥20,153,988,780.51**，最大 2026-11-30 `600183` 生益科技 旧 −501,737,813.89 vs 新 44,755,578.59）。**normal 定口径（用数据选）**：残差差额 393/393 可分解为「不可归因金额（实测是没有任何席位行的记录，差额即记录级净买额，不是没进前五的金额）+ inst R2 对侧 + north 双计 − active 扣除」，其中不可归因金额只有 4/393 条非零、合计 ¥34,062,992.80（**过滤前口径，含分类行**；按 P13 剔除分类行后为 3 条 / ¥29,020,063.80——第 4 条 300044 的 +¥5,042,929.00 是分类行伪影，剔除后归零），残差其余部分全是口径缺陷（逐票 |分量| 合计：active 扣除 ¥14.95B、north 双计 ¥5.73B、inst R2 对侧 ¥3.24B），没有额外信息量——选**直接求和**（normal = 全部 normal 席位去重净额和，含活跃，393/393 与 `lhb_stock_stat.normal_net_amt` 一致）。改法：`_seat_type_net` 抽成公开 `seat_type_net(buy, sell, seat_type=None, active=None)`（原去重 / None / 全 None→None 语义不变），`stock_stats` / `market_stat` / `lhb_view` 共用；`lhb_view` 的 payload dict 先还原成 domain `LhbSeat` 再聚合，无对应席位输出 null（不写 0）。验证：`tests/test_lhb_view.py` 新建 8 例，换回 a23bb810 旧实现 **11 红**（重复行翻倍、R2、残差、None、300044 分类行），新实现 61 passed / 1 skipped；复审修复轮再加 4 例（F1 判据 3 例 + F3 买一/集中度断言），对 round-1 名称枚举实现 **6 红**；改后走真实容器（`/market/lhb/detail` 同一链路）5 日 393 条 primary 与 `lhb_stock_stat` **0 项不一致**、active 独立重算 0 项不一致。
   - **严重异常波动榜的投资者分类行（P12 登记、P13 部分处理、P14 收口派生与展示数组）**：上榜原因「严重异常期间…」的榜单东财不发行营业部席位，而是 深股通投资者 / 其他自然人 / 中小投资者 / 自然人 / 机构投资者 五类投资者分类行，且 自然人 = 中小投资者 + 其他自然人（2026-11-30 `300044` *ST赛为：−5,042,929.00 = 150,575,405.06 + (−155,618,334.06)），类别相互重叠，席位级求和口径对它本来就不成立。P13 在 `seat_type_net` 里整行跳过，判据以**稳定标识 `seat_code=10000128629`** 为准（该记录 10 行全部同码、全库唯一一例；普通榜真实席位即使同名、只要 code 是正常营业部代码就不剔），名称枚举只在 code 缺失时兜底（P13 复审 F1）——该记录 north 0.00 / normal −5,042,929.00 改为 NULL。P13 复审 F3 把 `stock_stats.top_buy_seat` / `concentration` 与展示层 `top_buy`/`top_sell` 也纳入同一判据：该记录这两列同样变 NULL（真实容器链路与派生表 393/393 primary 一致、top 不再取到分类行）。真库重算（`backfill_lhb_derived --since 2026-11-30 --until 2026-11-30 --apply`，备份先行）：第一轮业务列变 north/normal 两格，复审轮再变 `top_buy_seat`（自然人→NULL）与 `concentration`（1.0000→NULL）两格，其余行/列不变。**P14 收口**：`lhb_org` 聚合（org 是营业部维度，分类行不是营业部）与展示层 `seats_buy[]` / `seats_sell[]` 都按同一判据整行剔除分类行——2026-11-30 重算后 `(300044, 深股通投资者)` 0/0 桶消失（`lhb_org` 81→80 行），页面与 agent 遍历席位数组不再看到分类行；席位画像统计（`seat_stats`，含 `min_buy=0` 的别名成员口径）同样整行跳过，不再可能把五类分类行按 `seat_code` 拼成一行伪营业部（修复轮收口；现库 `lhb_seat_stats` / `lhb_alias_profile` 本就没有该 code，修复不改既有已落库行）。**item 60 已删** `inst_gap` / `seat_check` 两列（自证、全仓无读取方，见第 8 项）。残余风险：判据依赖 `seat_code=10000128629` 这个上游取值——东财若给分类行换了新 code（名称不变也会漏：有 code 时只认 code），剔除即失效；名称枚举只在 code 缺失时兜底，救不了有新 code 的行。**item 60 起由数据健康看板的投资者分类行巡检兜底**：回看最近 20 个 LHB 交易日、逐条核对窗口内「严重异常」榜记录的席位行，看不到已知分类 code 即 `warn`（见 `docs/admin-console.md` §3.5a、`backend/app/system/domain/data_health.py`）——能发现换码，但换码后的剔除仍要人工更新常量（`backend/app/shared/kernel/lhb.py`）并重算派生。彻底处理需要按上榜原因识别这类榜单并单独呈现投资者分类，属产品口径，另行收口。**数据健康巡检的残余风险（item 60 评审补记）**：巡检按 `reason LIKE '%严重异常%'` 圈定榜单——若上游把原因文案从「严重异常」换了词（席位 code 同时换/不换都会），巡检会看不到该记录、既不报也不误报（静默盲区）；`reason` 为 NULL 的记录同理，已在 `tests/test_admin_data_health.py` 的 `null_reason_record_is_invisible_and_quiet` 锁住当前语义。
   - ~~多日 × 真库组合补测~~（P10 已补）：`tests/test_lhb_derived_guard.py` 新增「目标日 + 顺带日混合（含重复键）」「全顺带日组合」「空批」真库用例，`tests/test_lhb_replace_delete_scope.py` 新增「混合 + 重复键」与「>1000 行跨块重复键」真库用例；假 repo 版仍保留在 `tests/test_lhb_sync_window.py`。
6. ~~**analysis 仓储跨域 import marketdata ORM（item 49 审计登记）**~~（P16 已修）：原违规定位是 `backend/app/analysis/infrastructure/repository.py:13-21` 直接 import 对端 7 个 ORM 模型（`EmotionDaily` / `LhbStockStat` / `SectorMember` / `SectorMeta` / `StockFlow` / `StockTheme` / `ZtPool`），同包 `pattern_repository.py:20` 还 import 了 `KlineDaily` / `Security` / `ZtPool`——均违反「跨域只读用 `table()` 列投影、不 import 对方 ORM」的分层约定，marketdata 模型迁移/导入关系会耦合进 analysis 上下文。改法：两个适配器都改为 analysis 侧 `table()` + 最小列投影（列名写死、49 列逐列显式声明类型对齐对端模型），查询结果直接映射到既有 `CandidateSource` / `PatternUniverse` 类型，对外行为零变化（真库 5 个交易日旧/新实现逐字段对拍 0 差异、打分输出全等）；新增导入卫生守卫 `backend/tests/test_analysis_import_hygiene.py`，静态 import 与 `importlib.import_module` / `__import__` 动态目标指向 `app.marketdata.infrastructure.*` 即红（把对端 import 加回去会变红）。
7. ~~**LHB 计分未实现（item 49 审计登记，未修）**~~（P17 已落地 2026-12-08）：`score_lhb` 从关闭桩改为真实规则——信号取 `lhb_record` 的 **primary** 记录（`net_buy` / `accum_amount` **同窗**，多日榜两量同为区间累计；不用 `lhb_stock_stat` 四净额，`active_net_amt` 实测 387/387 恒 NULL 且语义上是 `normal` 的子集，相加即双计），`net_buy > 0 且 net_buy/accum_amount ≥ 5%` → `+10`（满分上限、不做线性），净卖不扣分（`LHB_BONUS_MIN=-8` 保留未启用）。`LHB_BONUS_ENABLED=True`、`DIM_MAX["lhb"]=10`、`ENGINE_VERSION` v5→v6；`accum_amount` 缺失/≤0（adapter `_dec(...) or Decimal(0)` 会把缺额写成 0）按 gap 计 0 并出说明。装配走 analysis 侧新增的 `lhb_record` `table()` 投影（P16 风格，7 列含 `ORDER BY trade_id` 用的 `trade_id` 与 item 60 起给理由窗口标注补的 `reason`，不 import 对端 ORM，导入卫生守卫仍绿；LHB 晚到补扫再补 `ingested_at` 共 8 列，作 primary 发布的新鲜度基线）。**三态语义**：未发布（15:35 首评必为此态）→ 0 分 + 「龙虎榜未发布（截至评分时点），LHB 修正未纳入」；已发布未上榜 → 真 0 无说明；已上榜 → 比值说明。调度加 `candidate-rescore`（20:30，P17 当时为 `lhb_landed` 为真才覆盖重算，否则跳过并留日志，保留 15:35 结果；`LHB_BONUS_ENABLED=False` 紧急止血时同样跳过；2026-12-09 起改为「存在 primary 行」判据 + 补扫窗口，见本条 ⓑ/ⓒ 已修标记）；`GET /analysis/candidates` 新增 `fact.scored_at`（该日 `max(ingested_at)`，**写库时刻**），`as_of` 保持**事实快照时点**（15:05）——写库时刻不能冒充 as_of（历史重算会漂移到重算日），两者分开表达。前端 `DIM_MAX.lhb` 0→10、`DIM_ORDER` 补 lhb、文案补「龙虎榜 20:30 后纳入」。影响面（开发库只读重放，2026-12-01/02/03/04/07 五个交易日，289 行候选）：**57 行 +10**、候选集合不变、top10 换入 1–3 只/日（5 日共 11）、top20 换入 3–4 只/日、全体位次平均移动 3.3–9.7 位、最大 41 位。**遗留**：① 参考实现的公式（夹取形状 / 是否线性 / 惩罚）不在本仓库、**未核**，本片按「命中 +10、不扣分」定稿；② 多日榜窗口口径已选「同窗累计」，若改为单日记录优先，命中面会显著下降（未做产品确认）；③ 20:30 晚到尾部（6 天样本 1 天晚到次日）只能靠次日手动重算或后续加兜底任务；④ 历史候选**默认不回填**（库里仅 2026-11-30~12-07 有 LHB；存量行保留原分——2026-12-01 是 v3、其余 v5，见修复轮记录）；⑤ 5% 阈值的区分度只有 6 天样本（候选池内 primary 102 条 ratio 中位数 5.92%；全量 387 条为 0.75%，两者别混用），待更长历史复算。候选工具文档与 MCP 描述已改为「启用、+10、20:30 后纳入」（P17）。**已知限制（P17 修复轮 1 逐条登记，均不在本片修）**：ⓐ 采集侧 `_lhb_rows` 只取 `pageSize=500` 第一页、不读上游 `total`/不翻页，「已发布」判据假设当日**一次整日落库**——上游分次发布或单日明细 >500 行时，缺的票会按「未上榜」记无声真 0（当前每日明细最多 ~104 行、其中 primary ≤90（2026-11-30~12-07 只读实测），距 500 行上限尚远，未触发）；ⓑ `lhb_landed`（任意一行即真）与评分侧 published（存在 primary 行）口径不一致：若某日只剩非 primary 行，20:30 会「landed=True 却按未发布态重写」并记成功任务，只有逐行 reasons 能看出来（**2026-12-09 已修**：20:30 与补扫统一「存在 primary 行」判据，只有非 primary 行的日子按未发布跳过并留日志，不再重写记假成功；补扫窗口同样只取有 primary 行的已发布日，非 primary 日不占窗口位，见 changelog「LHB 晚到兜底」）；ⓒ 20:30 只有一次机会：skip（`lhb_not_landed`）被调度器记为当日完成、进程重启也不再试，20:30 后落库/晚到次日（2026-12-01 实测 12-02 12:46）当日永久无 LHB 分，手动重算路径为 `python -m scripts.backfill_candidates_ratio --apply --from <日> --to <日>`（逐日走 `RefreshCandidates` 覆盖写；管理端 data_repair 的 candidates 重算只作用于健康检查判为缺行的日，选不中「行齐全但 LHB 晚到」的日子）（**2026-12-09 已修**：20:30 改为补扫窗口——每次运行补扫最近 3 个**已发布**（有 primary 行）的 LHB 交易日，晚到日由次日晚间任务自动补分；补扫按该交易日 **15:35 计划首评时点的 as-of 概念成分快照**重算（`LHB_BACKFILL_ANCHOR_TIME`：**稳定锚点**，锚点固定为交易日的 15:35、不随补扫写库时刻（`scored_at`）漂移，重复补扫幂等——旧锚点会让第二次补扫选到期间新归档的周更快照、再次改写历史日概念维；首评因停机实际晚于 16:00 周更快照的边界按 15:35 近似，属已登记边界），无快照（`no_snapshot`）或从未评分（`never_scored`）跳过、不用当前成分倒填（成分快照从 2026-12-07 起才按周归档，此前的历史日与「快照观测晚于当日 15:35」的日子都会 no_snapshot 跳过、仍走人工；`never_scored` **保持跳过**：无首评基线，补建等于新建历史候选行（含非概念维的整体口径），避免无基线补建，补建走 data_repair/人工另行处理）；人工路径（`scripts.backfill_candidates_ratio` / `system.data_repair`）**默认当前成分；需要保持原概念维时传 `--concept-as-of <snapshot_date>`**（脚本逐目标日校验快照 `as_of` 不晚于该日 15:35 计划首评时点；`data_repair` 无此参数）；单日异常按日隔离（`error` 条目 + 整体 `partial`），不让一个历史日拖住其余日子；超出窗口的仍走人工，见 changelog「LHB 晚到兜底」）；ⓓ `scored_at=None` 的回退分支生产不可达（`candidates.ingested_at` NOT NULL + server_default），仅为端口可空性的序列化健壮性保留；ⓔ 同日 15:35 首评与 20:30 重评分在「进程白天停机、重启后同一 tick 并发补跑」时可能对同一 trade_date 竞争 delete+insert（READ COMMITTED 下后提交者可能撞 PK → 一次 error task_run，20s 重试自愈，终态正确）；ⓕ 多日榜「区间累计」的天数实测 1/2/3 不等（同是「连续三个交易日内」原因，`accum_amount` 有的只覆盖 2 天），阈值比较混合了不同长度窗口的比值（同一条记录内自洽）；且多日累计净买会盖住「当日净卖」（600130@2026-12-02：日榜 −0.84% vs 连续榜 +8.41%，primary 取后者 → 加分），若产品改「只认单日记录」，命中 57→28；ⓖ 「未发布」理由是评分时点快照，晚到日不会被自动重评（与 ⓒ 同源；2026-12-09 起窗口内的晚到日会被 20:30 补扫重评——补扫按交易日 15:35 计划首评时点的 as-of 成分快照重建、无快照跳过 `no_snapshot`，事后读 reasons 需对照行内 `scored_at`）；ⓗ `LHB_BONUS_ENABLED=False` 只是**紧急止血**：关掉后 20:30 重评分跳过、新打分 LHB 恒 0，但 `ENGINE_VERSION` 仍是 v6、前端 `DIM_MAX.lhb` 仍是 10、MCP 文案仍说「启用 +10」，排行榜展示与真实口径不符；且开关当日被 skip 的日再回开也不会自动补算（同 ⓒ）。真回滚须整片 revert（本片 diff 含 `ENGINE_VERSION`/前端刻度/MCP 文案），不能只翻开关。**2026-12-09 修复轮 2 补登两条 residual**：ⓘ 快照路径的板块名/kind 来源与首评路径不同——补扫按快照重建概念维时，`is_scoring_concept` 关键词判定与 `board_name` 取 `sector_member_snapshot_batch` 的**周更归档值**，而首评走 `sector_meta` 的**日更值**；若板块在「周更快照 → 15:35 首评」之间被改名/改 kind，同一成员集下概念集合仍可能不同（真实数据当前 0/567 漂移：12-07 batch 与当前 `sector_meta` 的 name/kind 全一致，未触发；彻底处理需把 name/kind 一并归档进快照，另行立项）；ⓙ **F5 残余**：`replace_lhb` 的顺带日路径是「按主键精确 DELETE + INSERT」，同内容重放仍会把该日 `ingested_at` 推进（只有 `ON CONFLICT` 更新路径做了「业务列相同零更新」）。影响：窗口内已重算过的历史日会被再次判 stale、多一次整行重算（幂等方向、不写坏分；F9 稳定锚点后不再引发概念维漂移）。跟踪 **item 82**，修法建议单独立项（改动会触碰 P8/P9/P10 已锁的删除口径）。
8. ~~**`seat_check` / `inst_gap` 全仓无读取方、判别力有限（item 49 审计登记）**~~（item 60 已修，2026-12-09）：删除两列（迁移 `20261277_lhb_drop_selfcheck`；downgrade 只重加 nullable 列、数据不回填），派生写入（`lhb_stats.stock_stats`）、`sync_repository` 插入列、ORM/领域模型与 `to_payload` 同步移除；删除前全仓复查（backend / frontend / docs / MCP / 测试）确认 REST / MCP / 前端 / 定时审计都不读。原判断保留：两列是自证——只抓 `lhb_seat` inst 买侧与 `lhb_record.buy_inst` 被**单边**改动（6 例篡改实测只命中 2 例），卖侧 / 普通 / 北向 / 两侧一致漂移全盲；差额为 NULL 时 `seat_check` 仍写 `ok`。独立校验仍待需求明确：优先跨表不变量 + 定期重派生对账（`net_buy = buy_amt − sell_amt`、`net_buy = Σ去重席位 net`），可选第二数据源对拍或原始报文留存重解析；`buy_amt ≠ Σ前五席 buy` 属口径设计，不能当不变量。

## 三·七、渠道配置面已知边界（P3，S5 登记）

1. **配对码失败限流是进程内的**（`notification/application/channel_identities.py` 的 `_PAIRING_FAILURES`）：Redis 未接，多 worker 部署时每个进程各自计数，同一 open_id 的实际失败上限会被放大到 `5 × worker 数`。单进程（当前默认部署）不受影响。修法是接 Redis 计数（与 token 缓存同一批工作），不是把阈值调小。
2. **配对成功回执是尽力而为**：`FeishuClient.send_text` 失败只记 warning，不影响配对结果（码已消费、绑定已建）；用户下一次发消息能看到 agent 回复。若要求「必须回执」，需要在 `channel_routes` 加重试/死信，本片不做。

## 四、尚未梳理（❌ 文档缺口）

（暂无 —— A~M 已全部梳理完成）

## 五、前后端 rules 待补

**backend/CLAUDE.md**（已覆盖 DDD/命名/返回/时间/错误/风控/事件/可观测）待补：
- 数据源适配器模板（新增一个数据源的完整步骤）
- MCP 工具编写模板（含 `{fact,gap,evidence,as_of}` 完整示例）
- 测试规范 → 已落 `docs/testing.md`，backend/CLAUDE.md 加一句指向

**frontend/CLAUDE.md**（已覆盖组件统一/四类组件/数据获取/颜色/响应式/交付）待补：
- 页面结构约定 → 已落 `docs/frontend-pages.md` §二（5 栏 + 组件树）
- 数据获取细化 → 已落 `docs/frontend-pages.md` §三（queryKey/乐观更新/三态）
- 图表统一 → 已落 `docs/frontend-pages.md` §四（KlineChart/IntradayChart/DepthChart/SectorHeatmap）

## 六、梳理顺序建议

按依赖优先级（上游先定，下游才能写）：

1. **trading 域核心**：风控引擎（A）→ 撮合/订单状态机（B ✅ 已完成）→ 账户/资金模型（C）
2. **agent 的「手」**：MCP 工具清单（D）
3. **marketdata 的「眼」**：采集任务调度表（E）
4. **agent 的「脑」**：回测引擎（G）——依赖 A/B/C 定完
5. **横切**：安全细则（H）/ 通知通道（I）/ 测试规范（K）
6. **外围**：前端页面结构（F）/ 部署运维（J）

> 2026-11-22 起，历史「✅ 已落地」记录迁至 `docs/changelog.md`，本文件只留路线图、缺口与切片计划。完整文档索引以 `docs/README.md` 为准。
