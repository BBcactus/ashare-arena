---
title: 采集调度表
aliases: [Collection Schedule, 采集调度]
status: stable
updated: 2026-12-26
tags: [doc/spec, domain/marketdata, domain/system]
code_anchor: [backend/app/system, backend/app/marketdata]
---

# 采集任务调度表（Collection Schedule）

> marketdata 的「眼」。列出所有常驻进程的周期/单实例锁/租约/静默时段 + 各数据源按交易日时间轴的采集时刻。
> 设计参照早期实现的采集循环（3 秒采集、30 秒调度、watch 评估）、交易日历与 watchdog 组。

## 行情采集调度（system 域 · DataScheduler）

进程内常驻的 asyncio 调度器（`app/system/application/scheduler.py`），只在交易日触发，每 20 秒扫一次任务表，每个日任务当天最多跑一次（周更任务按自然周计，本周未成功时每天最多尝试 4 次，见下）。**「当天跑过」以 `task_run` 里当天 `status=ok` 且结果不需要续跑为准**：进程重启后先读 `task_run` 恢复已完成集合，只补「时点已过、但当天还没有成功记录」的任务；已成功的不再重跑。读不到 `task_run` 时本轮只跑周期任务，日任务暂停到读取恢复（不能把「读不到」当成「今天没跑」——那会退化成重启全量采集）。采集全部幂等，补跑安全。并发上限 2，避免把上游和数据打满。

> **例外（`Job.trading_day_only=False`）**：`overseas` 跟的是美/亚/欧的日历，A 股休市它照常收盘，所以非交易日也跑。2026-11-27（美股感恩节后**半日市**）收盘在北京 11-28 02:00，被 A 股日历拦到周一 16:20 才入库，整个周末「外盘」卡片停在 11-25（亚欧已是 11-27）。`event-delivery-purge`（04:14）与 `sector-snapshot-purge`（04:16）同样按自然日每天跑（投递账本 / 历史快照不依赖交易日历，假期也有过期行要清；保留天数按自然日回推）。两处清理单轮循环到无到期行为止、没有批数上限（P3-7）：首次上线前先估算待删量，低峰/手工预跑并观察 `task_run`，避免大清理跨开盘占用调度槽；`event_delivery` 清理后旧事件管理端 replay 不重建账本行（P3-8，见 `docs/data-model.md`），`sector_member_snapshot` 「整日」只看 batch 元数据、孤儿明细不清理（P3-9）。其余日任务（三池/日线/龙虎榜/两融/新鲜度守卫）仍只在 A 股交易日跑。

> 「当天最多跑一次」有两个例外，由 `_needs_another_round(fact)` 判定（`_run` 先把 `run_sync` 的 `{label: to_dict()}` 包装经 `_fact_of(result, job.name)` 解包再喂判据——旧版直接把包装 dict 传进去，顶层没有 `stopped`/`skipped`，lhb/sector-flow 的续跑形态全部不可见、首轮即记 done，C 片第 2 轮 G-0 修复；启动恢复 `_completed_in_history` 一直是解包口径，两边从此一致）、**不记 `_done`**，下一个 tick（20s 后）接着跑：`result.stopped == "budget"` 且本轮 `inserted > 0`（单轮预算用尽，还有 `pending` 没补完；板块资金流回填 `sector-flow` 部分板块失败也回此形态——下一轮只重取未落库板块），以及 `result.skipped in {"empty", "fetch_failed", "invalid_rows"}`（源站瞬时不可用，或本轮抓回来全是脏行/非法代码；`sector-flow` **首轮全失败**同样回 `skipped="fetch_failed"`——旧形态返回 `missing`→fact=None 判据不可见、当天直接记 done 不再重试，C 片第 2 轮补单#2，缺口行照记不受影响：`ToolResult` 允许 fact 与 gap 共存）。续跑都受各 job 自身时窗收口、不会 20s 死循环：`sector-flow` 15:40–17:00 每 5 分钟重试、过 17:00 关窗不再续（补单#2）；**窗口收尾轮的终态（第 3 轮评审 P2）**：过 `until` 的那一次自动尝试若仍处续跑态（skipped/stopped 未收口），`task_run` 按终态记 `error`（error 文案带最后一轮的 skipped/stopped，可定位）且不置 `_done`——整窗全失败时任务历史/健康页最后一条不再是「成功」，运维自动判据不再假绿；窗口内中间轮仍按原样记 ok（续跑不靠 error 驱动）。**人工补跑不受时窗限制**（第 3 轮评审 R5，实测语义 + 回归用例钉住）：`run_now` 只查并发/周更闸门、不查 `_window_closed`——上游当天 18 点恢复后仍可手动拉回，lhb（20:00 关窗）同形受益；日线补完 `stopped` 变 `None`；竞价窗口 09:25–09:31 一关就停止续跑——当天已有 `auction_daily` 行**且无未收口 partial 缺口行**时返回 `outside_auction_window`（非续跑态），仍无行则返回 `window_missed`（带 `failure`，调度器把该轮 `task_run` 记 `error` 并记 `_done`、不再重试，同时落竞价缺口）；已有行但仍有未收口 partial 行时同样按 `window_missed` + `failure` 末态点名，不把半页落库当采齐（C 路线评审 F3）。否则「报 ok 但空跑」和「15 分钟只补了 800 只」都会被当成「今天跑完了」。
>
> **逐场隔离的赛事作业同样要自己声明重试**（A2 返工 N1）：`contest-session-open` / `contest-session-close` / `contest-bust-scan` 把单场异常吞进回执 `failed` 后作业是**正常返回**的，而调度器不看 `failed`——不带标记就会照常记 `_done`、当天不再重试（15:10 收盘整批失败时，赛末冻结快照当天静默缺失、调度页还显示 ok；旧形态异常外溢反而每 tick 重试）。三条作业出口统一走 `mark_contest_job_failures`：`failed` 非空 → `skipped="fetch_failed"`（当日续排）；尝试过的场次全部失败 → 另带 `failure` 文案（该轮 `task_run` 记 error，调度页不再绿）。部分成功只重试、不带 `failure`——其余场次的事实已落库。续排受**当日重试预算**约束（A2 三轮评审 P3-i）：这三条作业注册时启用 `daily_retry_backoff`（2m → 10m → 30m → 1h → 2h 阶梯、每天至多 6 次含首跑，`system/domain/task.py` 的 `DAILY_RETRY_*`，gate 与 weekly 的 `_weekly_can_retry` 同形）——没有预算时一个确定性毒场会每 20 秒重放一批发往行情源的全量请求；预算用完当天不再续排，`_run` 记一条当日一次的 warning（「重试预算已用完…本轮仍有 N 场未收口」），次日预算重置，`_done` 全程不被误写（N1 的自愈语义保留）。计数在调度器进程内，重启当天重新起算。

| 时点 | 任务 | 落库表 |
|---|---|---|
| 04:10 | `agent-context-cleanup` 清理 30 天前的 `run_prompt` 正文与 `tool_result` 大字段（保留期 `AGENT_CONTEXT_RETENTION_DAYS`；`AGENT_CONTEXT_CLEANUP_DRY_RUN` 默认开，只统计不改数；只清大字段**不删行**，重跑幂等） | `run_prompt` / `agent_conversation_events` |
| 04:12 | `auction-frame-purge` 删竞价过程帧旧行（保留期 `AUCTION_FRAME_RETENTION_DAYS`，默认 30 **自然日**；只删 `trade_date < 今天 − N 天`、边界日保留，重跑幂等） | `auction_frame` |
| 04:14（**含非交易日**） | `event-delivery-purge` 删投递账本终态旧行（保留期 `EVENT_DELIVERY_RETENTION_DAYS`，默认 30；只删 `updated_at < now − N 天` 的 `acked` / `consumed` / `skipped` 与重试耗尽 `failed`（`next_attempt_at IS NULL`），在途与可重试行保留；`ctid` 定向批删，默认 1000 行/批、上限 10000，每批单独提交，重跑幂等） | `event_delivery` |
| 04:16（**含非交易日**） | `sector-snapshot-purge` 删板块成分历史快照整日旧批次（保留期 `SECTOR_MEMBER_SNAPSHOT_RETENTION_DAYS`，默认 180 ≈ 26 个周更快照；只删 `snapshot_date < 今天 − N 天`，明细 + batch 元数据同事务，默认 1 个日期/批、上限 50，每批单独提交，边界日保留，重跑幂等） | `sector_member_snapshot` / `sector_member_snapshot_batch` |
| 04:18 | `quote-detail-retention` 清理过期的 `quote_tick` / `quote_book` 日分区（按上海交易日历保留最近 `QUOTE_DETAIL_RETENTION_DAYS` 默认 5 个交易日，cutoff 当天及之后保留；早于 cutoff 的交易日分区执行 `DROP TABLE <分区>` 不做大 DELETE，早于 cutoff 的非交易日分区跳过，当前/未到期分区永不删；`QUOTE_DETAIL_RETENTION_ENABLED` 默认 false、`QUOTE_DETAIL_RETENTION_DRY_RUN` 默认 true → 默认关闭且只列候选；非交易日整天跳过；重跑幂等） | `quote_tick` / `quote_book` 分区（`quote_tick_YYYYMMDD` / `quote_book_YYYYMMDD`） |
| 08:30 | `security-status` 盘前 ST 刷新（东财风险警示板 `fs=m:0+f:4,m:1+f:4`，约 1–2 页；命中置 `is_st=true`，完整列表才清 false；写入 ST 历史区间） | `securities` / `dim_stock_status_history` |
| 09:05（**含非交易日**） | `contest-phase-advance` 赛期推进（competition，Orca 跟踪项 109）：全部未结算赛事（无「最新 200 场」截窗）顺向推进最多一步 `applying→running`（到 `start_date`）/ `running→settling`（过 `end_date`）；开赛复用 `TransitionContest`，每场一个 SAVEPOINT（单场失败只回滚该场并记 `skipped`），发 `contest.status_changed` 并给已报名者下发一条 `contest.announced`（dedupe 与手动开赛同一键）；空白提示词 / 整期已过 / 提前开赛的赛事跳过并记 `skipped`（原因分开写），结算仍需管理员手工触发。**首次启用的存量补齐**：第一轮会把所有「已到赛期仍未推进」的赛事一次性开赛，事件量 ≈ 待推进场数（`status_changed`）+ Σ各场报名数（`announced`，逐条进 `wake_queue` 唤醒）；上线前先 `SELECT count(*) FROM contest WHERE status = 'applying' AND settled_at IS NULL AND start_date <= CURRENT_DATE` 估算，量级大时先手工处置/错峰，避免唤醒风暴 | `contest` / `event` / `wake_policy` |
| 09:15 | `contest-session-open` 盘前赛事事件源：昨日名次/收益 + 今日日程，覆盖全部未结算赛事（无 200 场截窗），回执带 `running_total` / `unsettled_total` 对账；**逐场故障隔离**（A2 评审 F3）——单场取数/写库抛错只进回执 `failed`（`[{contest_id, error}]`）并回滚本场半成品写与计数，不再带走其余场次、不再让异常逃出作业；`failed` 非空时回执带 `skipped=fetch_failed`，当天由调度器续排（N1） | `event` / `wake_queue` / `leaderboard_snapshot`（读） |
| 09:15 | `t1-roll` T+1 解锁（交易日 09:15 起首次，`oms_roll` 按 (账户, 交易日) 幂等；`qty_available = qty_total − 当日买入数量`，必须在 09:25 竞价结算之前完成，否则 09:30 首次 roll 会把竞价买入误判成 `t1.missed` 整账户跳过） | `oms_roll` / `oms_position` |
| 10:00 / 11:00 / 13:30 / 14:30 / 15:00 | `seal` 封单快照 | `seal_snapshot` |
| 15:05 | `pools` 涨停/炸板/跌停池 | `zt_pool` / `zb_pool` / `dt_pool` |
| 15:06 | `sprint-pool` 强势股池定格 | `sprint_pool` |
| 15:06 | `reasons` 涨停原因（同花顺） | `zt_reason` |
| 15:06 | `float-shares` 证券主数据 + 流通股本（每日全量；`clist` 的 `f26` 上市日、`f21`÷`f2` 股本；新代码拿到上市日才 INSERT，已有行刷新 name/market/board/is_st、只补 NULL 上市日 + 刷股本；写入 ST 历史区间） | `securities` / `dim_stock_status_history` |
| 15:07 | `emotion` 盘面情绪日表 | `emotion_daily` |
| 15:10 | `minute` 5 分钟线（池子并集） | `kline_minute` |
| 15:10 | `kline-daily` 个股日线回补（收盘后当日截面走 `clist` 批量快照，历史缺口逐只只补缺，见下节） | `kline_daily` |
| 15:10 | `contest-session-close` 盘后赛事事件源：**先过收盘闸门**（A2 四轮评审 F-A5）——`trade_date_of(now)` 非交易日直接终局跳过 `skipped=non_trading_day`，时点早于收盘口径 `REFLECT_AT`(15:10) 返回可重试跳过 `skipped=before_reflect_window`（入 `RETRYABLE_SKIPS`，当天 15:10 的轮照常跑）；闸门拒绝发生在任何取数/发事件/写行之前，因为 `leaderboard_snapshot` 首写即定格（`ON CONFLICT DO NOTHING`），盘中或休市写一次就把那份状态永久固化成名次与结算事实源；跳过回执不落快照行、不改赛事状态。今日名次/收益 + 名次变化 + 对手调仓，落当日 `leaderboard_snapshot`（与结算 tie-break 同规则）；覆盖全部未结算赛事，**净值与身份每场各一次批量取**（`snapshots_bulk` / `get_many`，与榜单同一原语，批次按赛事切），回执带对账字段与 `failed`（A2 评审 F3 逐场隔离：单场抛错回滚本场半成品写与计数、不带走其余场次）；`failed` 非空带 `skipped=fetch_failed` 当天续排、整批失败另带 `failure` 记 error 行（N1） | `leaderboard_snapshot` / `event` / `wake_queue` |
| 15:18 | `valuation-daily` 日频估值/量比/市值（全市场 `ulist` 56 批，universe=当日 `kline_daily`；覆盖率 <95% 记 `insufficient_rows` 缺口、<80% 记 `all_sources_failed`） | `fact_valuation` |
| 15:20 / 15:21 | `flows` 个股资金流（**全市场**：当日 `kline_daily` 全体代码）/ `themes` 题材标签 | `stock_flow` / `stock_theme` / `theme_daily` |
| 15:25 | `sector` 板块榜 | `sector_daily` |
| 15:30 | `index` 指数日线（6 条，增量 upsert） | `index_kline` |
| 15:35 | `contest-bust-scan` 爆仓巡检：全部未结算赛事中 `phase == running` 的都扫（无 200 场截窗），按榜单同口径标出局并发 `contest.eliminated`（净值每场一次 `snapshots_bulk`，与榜单同一原语），回执带 `scanned_contests` / `unsettled_total` / `settled_skips` / `failed`（A2 评审 F2：读到处理之间被结算的场整场跳过、淘汰写改成「状态仍是 active 才写」的条件更新；F3：单场异常回滚本场写并进 `failed`，不外溢；N1：`failed` 非空带 `skipped=fetch_failed` 当天续排、整批失败另带 `failure` 记 error 行） | `contest_entry` / `event` |
| 15:35 | `candidate-score` 龙头候选池打分（analysis，读涨停池/情绪/资金流/题材，覆盖写） | `candidates` |
| 15:40 | `sector-flow` 板块资金流历史（首轮全失败回 `skipped="fetch_failed"` 续跑态，15:40–17:00 每 5 分钟重试、过 17:00 关窗，C 片补单#2） | `sector_flow_daily` |
| 15:45 | `sector-flow-recon` 本地板块资金 vs 上游影子对拍（只读三张表 + 写摘要）；开关走 `collection.sector_flow_recon.enabled`（默认开），时点走 `collection.sector_flow_recon.at`（`at_min=15:40`，不能早于上游落库） | `sector_flow_recon` |
| 16:00（**每周一次，本周未成功时补跑**） | `members` 板块成分股 | `sector_member` |
| 17:00–20:00（每 5 分钟） | `lhb` 龙虎榜 + 席位 + 派生统计（当天**完整**落库即停：三报表均翻页取尽、且无未收口 partial 缺口；任一报表没取尽时 fact `skipped="fetch_failed"` 续跑并在 `market_data_gap` 记 `(data_point="lhb", code="partial")`，补齐后收口——C 路线评审 F1，旧版只取第一页且「任一行即已落库」会把半张榜当完整）；该缺口行第 6 轮评审 P3 起**列表读侧**（`EastmoneyAdapter.get_dragon_tiger` 未取尽）也可开——读侧只记不 resolve，收口仍归本窗口的完整批次，判据口径不变；第 7 轮 P3a/§3 起读侧与采集侧同键（`source=''`，身份在 `detail.served_from`）且 `reopen=False`，已收口的行只留痕不重开；读侧可见性由 open 缺口行承载，TTL 缓存命中不重复点名） | `lhb_record` / `lhb_seat` / `lhb_org` / `lhb_*_stat` |
| 20:30 | `candidate-rescore` 候选池龙虎榜重评分（analysis）：**已发布判据 = 存在 primary 行且无未收口 `lhb` partial 缺口行**（与评分侧一致，任意行不算；C 路线评审 F1 后 partial 日不判已发布）。当日已发布才覆盖重算；并**补扫最近 3 个已发布 LHB 交易日**（`LHB_BACKFILL_WINDOW_DAYS`，窗口只数已发布日——有 primary 行且无未收口 partial 缺口，不含当天）——该日已发布、且候选 `scored_at` 早于该日 primary 的 `max(ingested_at)`（= 15:35 首评时榜单还没纳入）才覆盖重算，已纳入过的（fresh）不动；晚到日（如 2026-12-01 的榜 12-02 12:46 才落库）由次日晚间任务自动补分，**今天未发布不挡补扫**。**补扫用该交易日 15:35 计划首评时点的 as-of 概念成分快照**（`LHB_BACKFILL_ANCHOR_TIME`；`sector_member_snapshot` 里 `as_of <= combine_cn(交易日, 15:35)` 的最近一份完整快照；完整性 = 同 kind 下 batch 行 `expected_boards` 一致且板块数 = 该值），以 `concept_as_of` 传给 `RefreshCandidates`——禁止用当前成分倒填历史日（否则跨成分周更会把概念维静默改写）。**稳定锚点：锚点固定为交易日的 15:35，不随候选写库时刻（`scored_at`）漂移，重复补扫幂等**（旧锚点用候选写库时刻，第二次补扫会选到「首评 → 第一次补扫」间新归档的周更快照、再次改写历史日概念维）；`scored_at_before` 只作报告字段、不再参与快照选择，但仍参与新鲜度判据 `scored_at_before >= published_at`。**已登记边界**：首评因停机实际晚于 16:00 的周更快照时，该日仍按 15:35 近似选快照（会选到更早的一份）。**锚点时点与配置需手工同步**：若通过管理端修改 `candidate-score` 时点，需同步调整 `LHB_BACKFILL_ANCHOR_TIME`（当前无自动联动）。逐日 outcome（任务结果的 `days[]`，必带 `scope/outcome/reason/scored_at_before/scored_at_after/lhb_published_at`，重算日另带 `scored/saved`）：`refreshed/landed`（今天已发布重算）、`refreshed/stale`（补扫日晚到重算）、`skipped/unpublished`（无 primary 行，不重写）、`skipped/fresh`（已纳入过）、`skipped/never_scored`（该日从未评分：**保持跳过**——无首评基线，补建等于新建历史候选行（含非概念维的整体口径），避免无基线补建；补建走 data_repair/人工另行处理）、`skipped/no_snapshot`（无该交易日 15:35 计划首评时点前的完整成分快照，不拿当前成分倒填）、`gap/gap`（数据未就绪一行未写，日志点名 gap 文案，不进 `refreshed`）、`error/error`（该日异常按日隔离，`error` 字段带类型与消息，其余日继续、整体 `partial=true`，不阻塞其余日子、不触发整任务 20s 重试）；**全盘失败可见性**：本轮至少尝试一个日、且所有尝试日（`refreshed`/`gap`/`error`）都是 `error` 时，结果加顶层 `failure`——调度器据此把 task_run 记 error 并置 `_done`（不 20s 重跑），混合成功/失败只记 `partial`。更晚到（超出窗口）走人工 `scripts.backfill_candidates_ratio`——**默认当前成分；需要保持原概念维时传 `--concept-as-of <snapshot_date>`**（脚本逐目标日校验快照 `as_of` 不晚于该日 15:35 计划首评时点，未来快照直接拒绝；`system.data_repair` 的 candidates 重算无此参数，仅适合重建派生值） | `candidates` |
| 龙虎榜混合日期输入（2026-12-04 P7 / 复审收尾 / P8 / P8 复审 / P9 / P9 复审 / P10） | 明细的 `trade_date` 决定归属，**只有本批完整覆盖的目标日整日先删后插**。raw 明细层 `replace_lhb`：目标日要求本批确实含该日明细，否则跳过整日删并记 `no_target_rows` warning（正常生产不可达的契约守卫）；非目标日按 `(trade_date, trade_id)` 精确替换——**item 82 起记录段纯 upsert**（业务列相同零更新：同内容重放不推进 `ingested_at`，它是 `lhb_primary_published_at` 的发布时刻，被重放推后会让已纳入的历史日再次判 stale；业务列**不含来源标记 `source`**——仅换源但内容相同不推进、既有行 source 保持首次写入值，内容真的变化时 source 随整行刷新），**席位段只删本批没有的 `(side, rank)`**（本批存在的席位同样走条件 upsert；本批某键一条席位都没有时按原语义清空该键既有席位），并记 warning **按日期点名条数**。席位差量 DELETE 的两组 tuple IN 按「绑定槽 + tuple 数量」动态分组（PR #303 评审 P1：固定 `_CHUNK=1000` 在 1000×8 席位时撞参数上限、1000×10 时撞 PG 解析栈）。派生层 `replace_lhb_derived`：只重写目标日，非目标日整体跳过（**不写不删**，既有派生行原样保留）；**本批没有目标日明细时 `SyncLhb` 也跳过派生重写**（与 raw 层同一 `no_target_rows` 守卫，保留目标日既有派生行，两层判据共用 `target_day_details`），由用例层另记 warning **按日期点名、不计数**。`derive_lhb_by_day` 按日分组保证目标日统计不吸收其它日净额/席位（不再预置目标日空组）；**P10 起 `SyncLhb` 只对目标日明细派生**（`derive_lhb(target_details, target)`），顺带日不进入派生计算、其脏 code 不影响本批（`derive_lhb_by_day` 当前无生产调用方，保留为逐日派生入口，每行落在自己的交易日）；records/seats 去重后分块写，删除段与写入段都带事务身份断言。P9 起派生前按**归一 code** 校验目标日明细的 `is_primary` 条数（0 / ≥2 记 warning 点名 `code×条数` + fact `primary_anomalies`）；**P10 起派生统计的键口径统一为归一 code**（`stock_stats` / `market_stat` / `org_stats` 按归一 code 折叠、多条 primary 走共享确定性选择器 `select_primary_trade_id`（|净额| 降序 + trade_id 升序 tie-break，C 路线评审 F4，派生/评分/展示三处同一判据），家数 / 金额 / 营业部桶不按混写重复计），**raw 层不做归一**（按 `LhbDetail.code` 原样写；东财适配器解析时已归一，正常采集链路 raw 也是 6 位，混写只可能来自非东财导入 / 回放 / 未来适配器）。本批明细非空而**未写入任何席位行**时 warning 按日期点名条数 + fact `seats_empty`（只报事实、不归因；仅可见性，不升级 gap） | 目标日统计不被其它日拉高、非目标日既有明细与派生行不被静默删除、多日批次不因单条语句参数过多失败；代价是顺带日期当日未被本批覆盖的行会留残（raw 行与派生行都不会被本批刷新，等各自交易日完整同步，raw warning 可见） |
| 16:15 | `pool-flow` 池内资金流（读同日已落库的池子/成分/资金流聚合，不打上游） | `pool_flow` |
| 16:20（**含非交易日**） | `overseas` 外盘指数日线（10 条，按 `(secid, us_date)` 幂等） | `overseas_kline` |
| 04:20 | `gap-purge` 清理已解决且超过保留期的采集缺口（`MARKETDATA_GAP_RETENTION_DAYS`，默认 30；只删 `resolved_at IS NOT NULL` 且超期行，未解决缺口永不自动删） | `market_data_gap` |
| 04:25（**含非交易日**） | `attachment-orphan-cleanup` 删除上传后超过 `ATTACHMENT_ORPHAN_RETENTION_HOURS`（默认 24）仍未挂到消息的附件文件（按文件 mtime + `chat_room_attachment`/`dm_attachment` 引用集合判定；按 `ATTACHMENT_ORPHAN_CLEANUP_BATCH_SIZE`（默认 200）分批取锁/复查/删除/提交；`ATTACHMENT_ORPHAN_CLEANUP_DRY_RUN` 默认开，只统计并写审计；重跑幂等） | `var/attachments`（文件，无表） |
| 16:25 | `margin` 两融余额（东财 datacenter 最近 5 个交易日逐行 upsert，T+1 发布；排在 16:30 新鲜度守卫之前，守卫同时按 16:25 截止检查该任务是否跑过） | `margin_trade_daily` |
| 16:30 | `data-freshness` 盘后数据新鲜度守卫（只读体检，不写行情表） | 结论进 `task_run.result` + warning 日志 |
| 16:35 | `intraday-purge` 清理 90 天前的盘中情绪快照（保留期 `MARKET_INTRADAY_RETENTION_DAYS`，默认 90；重跑幂等） | `market_intraday` |
| 16:36 | `sector-flow-tick-purge` 清理 20 天前的盘中逐只资金流快照（保留期 `SECTOR_FLOW_TICK_RETENTION_DAYS`，默认 20；重跑幂等） | `sector_flow_tick` |
| 16:38 | `screen-live-purge` 清理 30 天前的盘中箱体突破命中（保留期 `SCREEN_LIVE_HIT_RETENTION_DAYS`，默认 30；按 `trade_date` 精确删除超期行，重跑幂等） | `screen_live_hit` |
| 交易日每分钟窗口结束 | `market-minute` 按 Agent 订阅间隔生成，覆盖 09:15–09:25、09:30–11:30、13:00–15:00，按选中的模块共享采集 | `event` / `wake_queue` |
| 竞价过程 09:15–09:25（交易日，每 `collection.auction_process.interval_seconds` 默认 20s，限 10–300s） | `auction-process` 竞价**逐帧**采集（S2–S3）：闸门放在 `due` 里（`is_open_auction` + 交易日），窗口外连 DB session 都不开。**开关在后台「数据接口」页**（`collection.auction_process.enabled`，默认关 = 先 shadow 观察）：任务**无条件注册**，跑不跑由配置在运行时决定，页面打开/暂停即时生效，不需要改 env、不需要重启（item 497 起；此前是 `AUCTION_PROCESS_ENABLED` env 门 + 关掉不注册）。读侧见 `auction_process_get` / `GET /market/auction/process`，与 09:25 定盘快照 `auction_daily`（`auction_get`）分工 | `auction_frame` |
| 连续竞价每 3 分钟 | `intraday-snapshot` 盘中情绪快照（三池家数，周期任务，非交易日/午休不落库） | `market_intraday` |
| 连续竞价每 2 分钟 | `sector-flow-live` 盘中板块资金快照（全市场 `ulist` 56 批 → 逐只快照落库 + 内存聚合）；开关走 `collection.sector_flow_live.enabled`（默认开），间隔走 `collection.sector_flow_live.interval_seconds`（默认 120，30–3600） | `sector_flow_tick`（一拍约 5570 行，一天约 67 万行） |
| 连续竞价 09:35 后每 3 分钟（09:35–11:30 / 13:00–14:57） | `screen-live` 盘中箱体突破扫描：全市场 `clist` 分页取快照 → 20 根已完成日线现算箱体 → 命中 upsert `screen_live_hit` 并只对新命中发 `market.box_breakout`；开关走 `collection.screen_live.enabled`（默认开），间隔走 `collection.screen_live.interval_seconds`（默认 180，60–600），阈值走 `SCREEN_LIVE_*` env | `screen_live_hit` / `event` |

> **item 243 S5（2026-11-26）**：新增 `agent-context-cleanup`（04:10，排在采集与盘中之前）。它沿用
> `add_daily_job`，**只在交易日跑**——长假期间不跑不影响结果，下一个交易日补跑即可（扫描谓词按
> `ingested_at/created_at < cutoff`，不依赖「昨天」）。它只清大字段、不删行：`run_prompt` 正文置空
> 但保留元数据；`agent_conversation_events` 的 `tool_result.payload.content` 截到 8KB（按 UTF-8 字节，
> 不切半个汉字）并写 `truncated/purged_at/purged_chars`。`AGENT_CONTEXT_CLEANUP_DRY_RUN` 默认 `true`，
> 首次部署只统计并把计数写进审计 `system.agent_context.cleanup`；确认无误后在 `.env` 关掉。单批
> `AGENT_CONTEXT_CLEANUP_BATCH_SIZE`（默认 500），每批独立事务，重跑命中 0 行。语义详见
> `docs/prompt-management.md` §5.3。

> **item 115（2026-11-23）**：上表 `pool-flow` / `overseas` / `margin` / `intraday-snapshot` 是这次补上来的日更生产者。> 此前这四张表只有 11-19 的一次性 bootstrap 写入，没有任何任务续写，于是「表存在、数据停在 11-19」。四张表的
> 新鲜度与可修性同时接进了「数据健康」看板：`pool_flow` 走 `pool-flow` 重算（可按日指定），`overseas_kline` 走
> `overseas` 重拉，`market_intraday` 仍登记为不可回补（上游不提供历史）；`margin_trade_daily` 的日更入口
> 默认只写最近 5 个交易日（5 是本项目的默认窗口，不是上游上限：上游可按 `pageSize` / `pageNumber` 翻页取更早），
> 现有调度不翻页，窗口外需手动用 `SyncMarginTrade(days=…)` 回补，见 `docs/data-bootstrap.md`；
> `margin` 每轮写最近 5 个交易日，窗口内漏采靠下一轮自愈，窗口外则要显式回补。
>
> **为什么 `margin` 放 16:25 而不是与 `data-freshness` 同点 16:30**：后者是只读守卫，会读 `margin_trade_daily` 判新鲜度。
> 让 `margin` 先写完、守卫再读，守卫的结论反映一次已完成的写入；若同点触发，两者执行顺序由调度器堆序决定（不确定），
> 守卫可能在 `margin` 落库前就判它滞后。16:25 与 16:20 的 `overseas` 错开 5 分钟，单次 HTTP 足够跑完。
>
> **item 148（2026-11-24）**：`margin_north_daily` 已瘦身改名为 `margin_trade_daily`（删北向三列，见 `docs/data-model.md`）；
> `market_intraday` 加 90 天保留期，每天 16:35（`data-freshness` 之后）由 `intraday-purge` 清理，
> 按 `trade_date < 今天 − 90 天` 删、边界日保留，删除条数进 `task_run.result.deleted`。`pool-flow`（16:15）的
> 生产者与 `TABLE_SPECS` 新鲜度检查保留不动。
>
> **item 170（2026-11-24）**：`flows` 的 universe 从「三池 ∪ 持仓」（11-23 实测 199 只）改成**当日 `kline_daily` 全体代码**
> （实测 5570 只，56 批 × 100，2.8s），否则板块聚合只有 3.5% 的成分股有资金流；盘中另有 `sector-flow-live` 每 2 分钟
> 抓一次全市场 `f62`（累计主力净额）+ `f6`（成交额）+ `f3`（涨跌）+ `f2`（最新价），只放内存，收盘 15:45 用 `sector-flow-recon` 与上游 `sector_flow_daily`
> 逐板块对拍并留 5 天记录。三个新任务（`sector-flow-live` / `sector-flow-recon` / `pulse`）的开关与间隔在后台
> 「数据接口」页（`collection.<id>.enabled` 默认开 / `interval_seconds`，item 499 起不再走 env 门）：
> `sector-flow-live` 默认 120s（限 30–3600）、`pulse` 默认 300s（限 60–3600）、`sector-flow-recon` 是 daily 任务
> （15:45，`at_min=15:40`）。此前是 `SECTOR_LIVE_ENABLED` / `PULSE_ENABLED` env 门，现已删除；页面改开关即时生效，
> 不需要改 env、不需要重启。它们各占自己的 interval job 名，互不抢占。
>
> **item 270（2026-11-27）**：`sector-flow-live` 抓到的逐只值不再只放内存——每次采集（约 5570 只）批量写
> `sector_flow_tick`（主键 `(captured_at, code)`，同一拍重跑幂等），盘中板块水位 `/market/sector-water` 与
> MCP `sector_water_get` 只从这张表聚合（`source=local`，`as_of` = 那一拍时点），**读路径不打上游**；
> 当天 15:25 `sector_daily` 落库后立刻切回收盘定格值。写入失败不抛穿调度器，只记 `sector_flow.tick_not_persisted`
> gap（资金流读路径不受影响）。保留 20 天（`SECTOR_FLOW_TICK_RETENTION_DAYS`），16:36 `sector-flow-tick-purge` 清理。
>
> **item 172（2026-11-24）**：新增 `float-shares`（15:15，`securities.float_shares`）：`/market/ranking` 的换手率需要一个
> 分母「流通股本」，此前 `securities` 没有这一列，排行只能整表打上游。**为什么是 15:15**：排行读库的定格时点是 15:30
> （`KLINE_READY`），股本必须比定格早到，否则会出现「日线有了、分母还没有」的空窗；15:15 与 15:10 的日线回补、15:20 的
> 资金流各错开 5 分钟。任务是**只 UPDATE 不 INSERT**：股本列不构成主数据，缺的代码进 `gap` 等人工补 `securities`，
> 免得插进 `market/board/listed_date` 全空的半成品行让日线采集误判。跑一次约 56 秒（60 页 × 0.9s 节流）。
>
> **item 193（2026-11-24）**：同一任务现在也写证券主数据——`clist` 同时取 `f14`/`f26`/`f100`，新代码**拿到真实上市日才 INSERT**，
> 已有行只在 `listed_date IS NULL` 时补、非空一律不覆盖（上游不一致只 warning）；股本列仍只在上游有值时刷。
> 上面 item 172 的「只 UPDATE 不 INSERT」只描述当时的范围，现行口径以本条为准。CLI 也可用 `--what securities`（同一任务，跑一次）。
>
> **2026-12-02（静态数据低频刷新）**：`float-shares`（证券主数据 + 流通股本）与 `members`（板块成分）
> 从「每交易日全量」改成 **`Job.weekly`：每个自然周成功一次即可**。本周尚无成功记录时，每个交易日
> `at` 之后都可补跑（周一失败、进程周一不在、周中首次部署都能在本周内补上）；成功后本周不再跑。
> 部分板块失败/覆盖不足时不写完成标记，按当天第 N 次尝试取 `WEEKLY_BACKOFF_SECONDS` 的对应档位冷却后本周内重试。
> 理由是这两张都是变化很慢的静态数据，每天全量拉 60 页 / 1000+ 板块既无必要，也把一次上游抖动放大成
> 当天的失败面。时点不变（15:15 / 16:00），`pool-flow` 其余交易日继续用已有成分聚合；手动 CLI
> （`--what float-shares` / `--what members`）与后台「立即采集」不受 weekly 节律限制。数据健康的
> `securities` / `sector_member` 相应放宽到 10 个交易日滞后（周更本身跨 5 个交易日 + 5 个交易日重试余量；见「盘后数据新鲜度守卫」）。
> 周内重试按 30m→1h→2h→4h 退避、每天最多 4 次；总失败（`fact=None`+gap）与部分失败一样不写本周完成标记。
> 重启恢复同口径：`_ensure_week_history` 读本周全部 `task_run` 的 ok 结果，**本周内存在一次完整成功**才算完成（先成功后手动 partial 不会把它盖回去）。
> **后台手动与自动尝试共用同一本账**：后台「立即采集」（`run_now`）与自动 tick 走同一条 `_run`，
> 成功同样写本周完成标记；失败同样记进当天的尝试次数、占用退避与 4 次上限（重启后
> `attempt_times_since` 不按 trigger 过滤，手动与自动的行同构）。即**后台手动重试会消耗当天的
> 自动重试额度**；手动触发是否被每日上限拒绝由 `WEEKLY_MANUAL_BYPASS_CAP` 决定（默认 `true` =
> 人工覆盖，当天打满 4 次仍可立即重跑；`false` = 与自动 gate 对齐，当天已达上限时手动触发返回
> 409 `system.weekly_daily_cap`，不再空跑一次耗尽上游）。
> **CLI 不在该账本内**：`scripts/sync_marketdata.py` 直接调用 `run_sync`，不经过调度器、也不写
> `task_run`，所以 CLI 成功既不写本周完成标记，失败也不占当天的尝试次数与退避档位。
>
> **选股 S1（2026-12-09，本片覆盖上面的周更结论）**：`float-shares` 从「每周一次」改回**每交易日 15:06**
> （原 15:15 → 15:06，避开 15:05 三池），并新增 **08:30 的 `security-status`**：盘前只取东财风险警示板
> （`fs=m:0+f:4,m:1+f:4`，约 1–2 页）把新戴帽的票 `is_st` 翻正；15:06 全量刷新名称/市场/板块/ST/上市日/股本。
> 两次观测都写 `dim_stock_status_history`（名称或 ST 任一变化先关旧区间再开新；同一观测日原地纠正）。
> **08:30 的安全规则**：返回列表不完整（上游 `total` 与条数不一致）时只置 true、不清 false，
> 只有完整列表才把「库里 ST、本次没出现」清回非 ST——否则一次上游抖动会把全市场 ST 静默洗掉。
> 为什么改回日更：`float_shares_as_of` 每天准确才能修掉「历史回放用最新股本快照」的一阶偏差，
> 且 15:05 全量 sweep 本来就每天跑池子，不新增上游请求；`members`（16:00）仍保持周更。
> `securities` / `dim_stock_status_history` 的数据健康滞后仍按 10 个交易日（15:06 每天刷 `ingested_at`，
> 10 个交易日没刷新说明任务停了）。

- 配置：`SCHEDULER_ENABLED`（默认 true）、`SCHEDULER_INTERVAL_SECONDS`（默认 20）、`SCHEDULER_FORCE_SESSION`（默认 false；只允许 `/admin/datasources` 的「立即采集」跳过 daily 时点，**不影响启动补跑与自动调度**。2026-11-23 前的旧语义会把它当成「启动即跑全部」，重启一次打出上千次上游请求，已移除）、`WEEKLY_MANUAL_BYPASS_CAP`（默认 true；周更任务手动触发的每日上限语义见上）。
- **后台可调参数**（`collection.*` 配置项，页面 `/admin/datasources`）：`collection.<端点>.enabled` 关掉某端点后 tick / 周期循环按任务名跳过它；`collection.<端点>.interval_seconds` 覆盖周期任务间隔（冷却按新值算，`status()` 也按新值回显）。env var 仍是总闸——env 关掉的任务不会注册，页面再打开也不会有任务跑（**例外：`auction-process`（item 497）、`screen-live`（item 498）、`pulse` / `sector-flow-live` / `sector-flow-recon`（item 499）已解耦**——它们都无条件注册，开关只在后台 `collection.<id>.enabled`（`auction_process` 默认关 = 先 shadow；`screen_live` / `pulse` / `sector_flow_live` / `sector_flow_recon` 默认开，迁前 env 就是 True），改配置即时生效、不用重启；`auction-process` 的读侧 `expected_frames` 也跟随后台间隔算，不再按 env 的 20s）。时点默认值是代码事实（交易所规则 + 文档铁律），但后台页面可通过 `collection.<端点>.at` 在铁律窗口（`at_min`/`at_max`）内调整；数据健康守卫按生效时点判定，不会误报。
- 状态：`GET /api/v1/system/schedule`（任务表、今日已跑、在跑）；手动补跑 `POST /api/v1/system/schedule/run`。两条路由都挂 `OwnerOrServiceDep`（`require_owner_or_service`）：只接受 owner key（`X-ZT-Key`）或服务间 token（`X-Arena-Service-Token`）；agent apikey / 用户 JWT 403，缺凭证 401（dev 环境仅在显式 `DEV_ANONYMOUS_FALLBACK=true` 时保留无凭证兜底）。
  启动时 `_ensure_week_history` 完成之前，周更任务在该接口里报 `weekly_history_ready=false`、
  `weekly_attempts=null`、`next_run=null`（页面显示「—」而不是拿空账本算出一个错误时点）；
  恢复完成后恢复正常。
- 手动 CLI 仍保留：`python -m scripts.sync_marketdata --what pools,lhb,...`（同一套用例，见 `run_sync`）。

### 板块资金流的「已回填」判定：基准是目标交易日，不是本地最大日期

`sector-flow`（`SyncSectorFlowHistory`）对每个板块只拉最近 `days=90` 天的历史，靠「本地最新日 ≥ 目标交易日就跳过」避免每次重启重拉 90 天。**跳过基准必须是目标交易日**（`trade_date` 参数，缺省取当天，非交易日回退到最近交易日）：

- 旧实现拿 `max(list_sector_flow_latest().values())`（本地各板块最新日的最大值）当基准。一旦全库停在同一个旧日期（如 11-20），它就把「11-20」当成「已经是最新」，1050 个板块全部跳过，任务每天记 `ok` + `rows: 0`，库永远停在 11-20（2026-11-23 事故：上游当天数据已就绪，页面却停在 11-20）。
- 现在只跳过 `latest >= target` 的板块；`fact.trade_date` 回显本次目标交易日，`evidence` 写「已回填到目标交易日 X」而不是「最新交易日」。

### 盘后数据新鲜度守卫（`data-freshness`，16:30）

收盘采集（最晚 `lhb` 20:00 收尾）跑完后，任务会拿数据健康看板的判定逻辑（`app/system/application/data_health.py` + `domain/data_health.py`）体检全部 23 张表 **以及 09:20 基准 / 09:25 竞价 / 16:25 两融三个时点任务**（`report.schedule`）：业务日期列的最新值落后最近交易日、最新一天行数低于基线、空表，或时点任务到点没产出（含「任务成功但表当天 0 行」），都会折成告警写进 `task_run.result`（`{ok, alert_count, summary, alerts[]}`，每条带 `kind=table|schedule`），同时逐条打 `warning` 日志。

- **为什么需要它**：看板是「人打开才看」的页面。任务每日记 `ok`、库里却没进新数据时，只有主动跑一遍新鲜度检查才会把问题顶到日志和任务页（2026-11-23 板块资金流停在 11-20 就是这样暴露的）。
- **口径不做白名单**：`pool_flow` / `market_intraday` / `margin_trade_daily` / `securities` 也照查——`securities` 与 `sector_member` 现在是**每周一次（本周未成功时补跑）**，新鲜度按 10 个交易日宽限（`allowed_lag_days=10`：周更成功后本周不再写，本身跨 5 个交易日，另留 5 个交易日给周内重试/调休），一周内停在周一/上周五不误报。
- 复用而非另造：判定（`trading_lag` / `classify_status`）与文案（`freshness_message`）都在 `system/domain/data_health.py`，守卫只负责「什么时候跑、怎么留痕」。
- **当日腰斩告警（`kind=day_drop`，2026-12-04 加）**：`kline_daily` 当日入库条数 < 前一交易日的
  `kline_daily_drop_ratio`（默认 0.9，配置项在 `app/core/config.py`）即判 **fail** 并进
  `system.data_gap`（`scope=freshness`）→ `notify_operators` 站内信。12-03 全市场缺 0 行那次，
  表状态只是 `stale`（warn，不通知），所以「整天没采到」在告警面上等于没发生。判定只在
  16:00（`DAY_DROP_AFTER`，`kline-daily` 15:10 之后）或次日跑，避免盘中拿半天的行数误报；
  前一交易日 0 行时跳过（没有可比基线）。

### 铁律：同步用例只连上游，不读本库

`run_sync` / `DataScheduler` 里的每个 `Sync*` 用例（`sync.py`、`sync_extras.py`）的取数端口必须是**源站端口**（`container.source_*`：`source_kline_port` / `source_snapshot_port` / `source_quote_port` / `source_emotion`），**不允许**传 `LockedFirstKline` / `LockedFirstSnapshot` / `LockedFirstQuote` 这类「盘后读库优先」的包装。

理由（2026-11-23 事故）：`SyncIndexKline(container.kline_port)` 的「同步」变成了「从本库 `index_kline` 读旧 K 线 → 再 upsert 写回本库」。库永远学不到新交易日，任务一直 `ok` 但 `result.end` 停在三天前，指数盘后一直显示旧点位。凡是「把读优先包装交给写库用例」都会自举：读到的就是自己要写的那份数据。

盘后读库优先只属于**读接口**（`Get*` 用例），因为它们要的是「当前能拿到的最新事实」，不是「把上游数据搬进库」。

**唯一例外：`pool-flow`（`app/marketdata/application/sync_daily_tables.py` 的 `SyncPoolFlow`）。**
它的定位是「聚合表」，不是「采集表」——输入是同一交易日本库已落库的四张表（三池 15:05 / 个股资金流 15:20 /
板块资金流 15:40 / 板块成分（周更，16:00 时点）），输出是板块 × 池子的净流入汇总。重新打一遍上游要 590 个板块 × 90 天，
还会把不同时点拉到的事实混进同一天。它不违反上面那条铁律的本意：铁律禁止的是「用读优先包装把要写的数据读回来」
（自举），而 `pool-flow` 写的是**另一张**表，且有明确的同交易日依赖顺序。

### 日线回补：当日批量快照 + 历史缺口逐只续跑（`kline-daily`）

`kline-daily` 分两条路径，瓶颈不同、治不同：

- **当日截面（收盘后）**：一次 `clist` 拉全市场（`EastmoneyDailySnapshotAdapter`，约 60 页 / 11 秒），
  只补库里没有、或 `volume/amount/close = 0` 的坏占位行；已有正常行一根都不碰。
  批量快照只在「目标日 = 今天 且 北京时间 ≥ 15:00 且 日历确认是交易日」时启用——
  盘中、历史回补、节假日手动跑一律退回逐只，绝不拿「最新快照」冒充某个交易日的收盘价。
- **历史缺口（逐只）**：节流 0.9s/只，只对「最新日线落在 `[beg, end)`」的票；
  更早的（停牌 / 退市 / 上游缺失）记 `stale_kline:N` 写进 `fact.gaps`，不再每天重试。
  旧实现把 358 只永久停牌股排在最前面，每轮先白拉它们再遍历已齐的票，
  `inserted=0` 也要烧满 15 分钟预算，永远不收敛——这是 item 118 的根因。

| 机制 | 取值 / 行为 | 理由 |
|---|---|---|
| 当日快照 | 收盘后一次 `clist`（`f2/f17/f15/f16/f5/f6/f3`），`volume` 手→股、`change_pct` 百分数→比例 | 逐只 5900 请求 × 0.9s ≈ 93 分钟；批量约 11 秒，且只打一遍上游 |
| 快照写库 | `upsert_kline_daily(repair_zero=True)`：`ON CONFLICT DO UPDATE ... WHERE volume=0 OR amount IS NULL OR amount=0 OR close=0` | 只修「缺数据当 0」的占位行；历史正常行可能是别处校对过的，不能顺手覆盖 |
| 缺口 | 快照只返回当日有成交的票；停牌/无成交不写 0，逐只路径也拿不到时记 `stale_kline` gap | 缺数据不当 0（`docs/data-bootstrap.md`） |
| 单次预算 | 逐只路径仍受 `KLINE_TASK_BUDGET_SECONDS = 15 * 60` 约束 | 批量路径正常几十秒跑完，预算只兜底「快照也不可用、退回逐只」的坏情况 |
| 续跑 | 进度就是 `kline_daily` 已落库的行：第二轮 `latest_dates` 已到 end 的票不再逐只取；快照幂等且只有约 60 个请求 | 不需要进度表；重启后重跑代价可忽略，不会整轮重来 |
| 盘中保护 | 目标日 = 今天且未收盘时跳过当日 bar；批量快照也不启用 | 半截 K 线写进去就永久错了 |
| 异常 | 用例异常 → `task_run` `status='error'`；快照失败/单页失败降级逐只并写 gap | 不把任务打挂，也不把「没拿全」当「全齐了」 |
| 进程重启/关闭 | 调度器捕 `asyncio.CancelledError` 记 `error` 后重新抛出 | `except Exception` 兜不住 `CancelledError` |
| 启动清理 | `abandon_running(finished_at=now, older_than=0)` 把上个进程的 `running` 行收成 `error` | 进程被 kill -9 / 断电等无法收尾的情况，重启后有人清理 |


## 盘中行情快照采集（interval · quote_tick / quote_book）

与 `pulse` / `watch-evaluate` 同一套 `DataScheduler.add_interval_job` 机制，任务名 `quote-snapshot`，默认 30 秒一次（`SNAPSHOT_INTERVAL_SECONDS`，`SNAPSHOT_ENABLED` 可关）。

| 项 | 取值 | 理由 |
|---|---|---|
| 运行时段 | 连续竞价（09:30–11:30 / 13:00–14:57）且交易日 | 与 `PulseEngine` / `watch-evaluator` 同口径，用 `shared.kernel.time.is_continuous_trading` + 交易日历；interval 任务本身不判交易日，由用例判 |
| 标的范围 | 持仓 ∪ **有在途委托（`submitted`/`partial`）** ∪ agent 观察池 ∪ `SNAPSHOT_SYMBOLS` 手工配置 ∪ 当日强势股池，去重后按「持仓 → 在途委托 → 观察 → 配置 → 强势股」优先排序 | 全市场 5000+ 只每 30 秒落库 ≈ 240 万 tick/天、60 万 book/天；只采「有敞口或有判断」的标的，数据才有消费方。在途委托单列一档是因为贴板排队要靠封单量变化推进（`docs/trading-engine.md` §5.1）——挂了不在池子里的板，不采就永远排不到 |
| tick 上限 | `SNAPSHOT_MAX_SYMBOLS=200` | 200 × 30s × 4h ≈ 9.6 万行/天，与 `quote_tick` 的「高频事实流」定位相符 |
| 五档上限 | `SNAPSHOT_BOOK_MAX_SYMBOLS=50`，取排序后的前 50 只 | 腾讯批量接口一轮 ~50 只；book 一行 20 列，必须比 tick 更省 |
| 五档数据源 | 腾讯 `qt.gtimg.cn` 批量响应（`TencentAdapter.get_depths`） | 东财不返回五档；五档与现价共用同一份响应，不多打上游 |
| 时间戳 | tick 的 `ts = quote.as_of`；book 的 `ts = depth.ts` | 禁止用采集时刻冒充行情时点；行情 `as_of` 超 300s 记 `quote_stale` 不落库 |
| 幂等 | `ON CONFLICT (code, ts) DO NOTHING`（两表复合主键） | 进程重启/补跑/同秒多轮不会重复插，也不覆盖已有事实 |
| 缺数据 | 缺行情记 `quote_missing`；缺五档 / 五档源整体失败只落 tick，记 `depth_batch_failed` / `depth_source_unavailable`；腾讯 0.00/0 占位档截断后写 NULL | 缺档不写 0、不伪造五档（缺数据不当 0） |
| 截断审计 | 因上限未采的标的记 `snapshot:dropped:N` | 「为什么没采某只」可追 |

> **容量口径唯一来源（C 路线评审 F8；范围限 collector，补单#5）**：本节数字——全市场
> 理论值 ≈240 万 tick/天、60 万 book/天（5000+ 只 × 30s × 4h），配置上限 tick
> 200 × 30s × 4h ≈ 9.6 万行/天、book 50 只 ≈ 2.4 万行/天——即 30s 快照 collector 的
> `quote_tick`/`quote_book` 日增量在 `docs/data-model.md`「约定」、
> `backend/app/marketdata/domain/snapshot.py` 模块 docstring 与本表三处共用的口径。
> **9.6 万是 collector-only，不是整表上限**：另一写入方 3s quote_stream
> （`QUOTE_STREAM_ENABLED` 默认关，`QUOTE_STREAM_MAX_SYMBOLS` 默认 50、硬顶 100）
> 开启时最多另计 100 × (4h/3s) ≈ 48 万行/天。改 collector 算法或数字只改这里，其余两处
> 只引用、不另立数字（历史上 data-model 曾写「每天 500 万行」与另两处矛盾，已按本口径统一）。

- 旧链路（`v2/collector.py`）的 3 秒全量采集与 `collector_lease` 单实例锁**没有**迁移过来：当前是单进程 `DataScheduler`，无多实例竞争；若将来多实例部署，需补 `pg_try_advisory_lock('quote-snapshot')`。
- 旧约定「09:25–09:31:30 竞价静默让位」在本项目由竞价采集任务（见下节）承接：snapshot 从 09:30 连续竞价起采，竞价任务只在 09:25–09:31 的 5 分钟窗口内跑一次，两者不抢同一份上游（snapshot 走腾讯五档 + 东财快照，竞价走东财全市场 clist）。
- **分区与保留期（M1a，2026-12-24）**：两表已改为 PostgreSQL RANGE 分区表，分区键 `ts`、按上海自然日切（子分区 `quote_tick_YYYYMMDD` / `quote_book_YYYYMMDD`，无 DEFAULT 分区）。`SqlQuoteSnapshotRepository` 插入前按本批 `ts` 调 `ensure_quote_partitions` 幂等建缺失分区（`pg_advisory_xact_lock` 串行化，并发安全）；现有主键 `(code, ts)`、`ON CONFLICT (code, ts) DO NOTHING` 与 `ts` 范围查询不变且可裁剪单日分区。每日 04:18 `quote-detail-retention` 到期 `DROP TABLE` 过期分区（保留最近 5 个交易日）；**默认关闭且默认 dry-run**（`QUOTE_DETAIL_RETENTION_ENABLED=false`、`QUOTE_DETAIL_RETENTION_DRY_RUN=true`），未显式开启不删任何数据，迁移本身不删旧数据，详见 `docs/data-model.md` §quote_tick 与 `docs/deployment.md` §6。

### 3 秒行情流采集（独立节拍 · `quote_stream_*` · 默认关）

> 设计来源：`docs/design/agent-realtime-market-stream-research.md` §4、§6.2 M1。**本项只做服务端采集 + 进程内 ring + 复用现有两表落库**；摘要 / `stream_read` / 订阅租约 / 信号事件留给 M2/M3。

| 项 | 取值 | 理由 |
|---|---|---|
| 开关 | `QUOTE_STREAM_ENABLED`，**默认 false** | 关闭时 `main.py` 不建 runner、不注册任何采集，零上游请求；无目标/非时段同样不请求 |
| 节拍 | 每 **3 秒**一拍，独立 `QuoteStreamRunner`（不是 `DataScheduler`：调度器默认 20s tick 看不见 3s 任务） | 固定网格对齐；上一拍未回**不叠加**，错过的槽位记 `upstream_slow` 且下一拍 `seq` 跳号，不排队补发 |
| 运行时段 | 连续竞价 09:30–11:30 / 13:00–14:57 且交易日 | 复用 `is_continuous_trading` + 交易日历；非时段/非交易日直接 skip、零请求 |
| 目标范围 | 「持仓 ∪ 在途委托 ∪ 观察池 ∪ 活跃强势股」并集（复用 `CompositeSnapshotScope` 四个 helper），可注入 scope | 不造订阅 API；M3 再接订阅租约。排序后默认上限 `QUOTE_STREAM_MAX_SYMBOLS=50`，硬顶 100；空目标不发请求；scope 读取有独立超时 `QUOTE_STREAM_SCOPE_TIMEOUT_SECONDS`（默认 0.5s），慢源/超时→本拍跳过 `scope_unavailable`、记 `target_failed:timeout` gap 并打 warning，不拖死 3s 节拍 |
| 上游 | `TencentAdapter.get_quote_stream(codes)`：一次 `qt.gtimg.cn` 批量请求同时解析 tick + 五档，50 只分块；>50 只时采集层并发按块请求，每块独立 `wait_for` 超时与失败隔离 | 不新增行情源；走容器共享 `httpx` client，自动共用 `HostRateLimiter`（8 QPS / burst 16 / max_wait 2s）与熔断器，与 `quote-snapshot` / `watch-evaluate` / `sector-flow-live` 共享令牌桶。`QUOTE_STREAM_TIMEOUT_SECONDS`（默认 2s）是**单个 ≤50 只分块请求**的超时：既通过容器 registry 注入 `TencentAdapter.stream_timeout` 作为 HTTP 请求 timeout，也作为该块采集层 `asyncio.wait_for` 预算（两者同值但都真实生效）；某块超时/失败只记该块 gap，已成功分块的 tick/五档不丢 |
| raw 留档 | `QUOTE_STREAM_RAW_ENABLED` 默认 **false** | 3s 拍 × 每日约 4,700 拍 × 15–30KB ≈ 70–180MB/交易日，默认不逐拍把完整响应追加到 `data/raw/tencent/*.jsonl`（仅显式开启时写）；已有 30s 快照的 raw 行为不变 |
| 失败语义 | 超时/断连/非 200/429/限流/熔断 → 该块记 `upstream_failed`（多块时 detail 带起止范围 `:chunk:start..end`，如 `timeout:chunk:1..50` / `timeout:chunk:51..100`，同类型两块失败保留 2 条 gap 不被去重），不编造；坏行记 `malformed_line`/`malformed_ts`，缺 tick 记 `quote_missing`，缺失行情 `quote_stale`（默认 >60s），缺五档/单边空记 `book_missing`（`no_depth`/`bids_empty`/`asks_empty`） | 0 价/0 量档截断，单边空保留另一侧（不补 0）；`(code, as_of)` 完全相同视为重复，不重复计变化/不重复入 ring；上游慢导致整拍错槽由 `QuoteStreamRunner` 记 `upstream_slow`/dropped_beats |
| 帧与 seq | 帧含 `seq`（每交易日单调递增，watermark 存 `QUOTE_STREAM_SEQ_FILE` 默认 `data/quote_stream_seq.json`）、`trade_date`、`ts`、`as_of`、`source`、`ticks[]`、`books[]`、`gaps[]` | 跨日重置；进程重启从文件续号，首次无水位/跨日新文件记 `seq_reset`；水位读写默认 0.5s 超时（与 scope 预算同值），超时/写失败记 `seq_persist_failed`，不伪装连续；每只代码的 `as_of` 用上游 `parts[30]`，不拿批次时间冒充 |
| 进程内 ring | 每 symbol 默认 **600 拍**（30 分钟，`QUOTE_STREAM_RING_CAPACITY` 可配 1–600）；内层紧凑二进制编码 286B/拍（tick 9 个 Decimal 按 ×1e6 int64 + 五档价/量 int64 + UTC 微秒时间），`tracemalloc` 实测 50 只×600 拍约 **9.5MiB**（payload 8.18MiB）、100 只约 **18.9MiB**（payload 16.37MiB），`app.state.quote_stream_ring` 供 M2 读 | 有界 `OrderedDict[str, deque(maxlen=capacity)]`；读取时按需解码回 `RingEntry`/`StreamTick`/`StreamBook`；按 `(code, as_of)` 幂等，跨日清空，符号上限（100）LRU；`append_frame` 先局部预编码全部条目，成功后才原子更新 trade_date/last_seq/LRU/source 映射/duplicates，编码失败 ring 状态不变并由用例记 `ring_append_failed` gap；不新增表、不新增列 |
| 落库 | 每拍批量写现有 `quote_tick` / `quote_book`（`SqlQuoteSnapshotRepository`，`ON CONFLICT (code, ts) DO NOTHING`，每次写入在 SAVEPOINT 内）；单表写失败/超时记 `db_write_failed` 且不虚报写入行数，另一表仍继续，下一拍不受影响 | 不新增表/列；复用 M1a `ensure_quote_partitions` 写前按本批 `ts` 上海日期自动建缺失日分区；SAVEPOINT 保证失败不污染共享 `AsyncSession` 事务（外层事务仍可提交已成功表）；写预算 `QUOTE_STREAM_DB_TIMEOUT_SECONDS` 默认 0.5s |
| 边界 | 采集/落库/ring 路径不 `PublishEvent`、不 `enqueue_wake`、不调模型、不新增 SSE/WS/前端；不改 30s `quote-snapshot` 与撮合/风控/账务 | 逐拍不推 agent；M2 从 ring 读/做摘要；每拍 scope 加载（含外部活跃强势股源）受 0.5s 预算约束，慢源降级为跳过并记录，不会阻塞唯一 runner |

**688 五档量单位核实（2026-12-24 收盘后小样本对拍）**：腾讯五档量对所有代码（含 688）均按 `×100` 换算为股——`sh688002` 腾讯 ask1 raw 29 ↔ 新浪 2905 股、`sh688012` 腾讯 bid1 raw 24 ↔ 新浪 2414 股，`sh600000`/`sh688981` 总量亦与新浪/成交额一致。故保留 `parse_depth` 的 `×100`，不特判 200 股/手；M0 看到的 raw=1 表示 100 股。**风险**：仅收盘后单次小样本，尚未在连续竞价长窗口复验；若后续连续竞价对拍发现偏离再看。收盘后五档可能只剩单边，按 `bids_empty`/`asks_empty` gap 处理。

## 资讯周期采集（interval · news）

任务名 `news-collect`，`DataScheduler.add_interval_job`，默认每 **3 分钟**一次（`NEWS_INTERVAL_SECONDS=180`，`NEWS_ENABLED` 可关）。落库后逐条发 `market.news_flash`（item 271，唤醒冷却 `NEWS_WAKE_COOLDOWN_SECONDS=900`）。源：**财联社电报 + 华尔街见闻全球 + 同花顺 7×24，三源并发**（`app/marketdata/infrastructure/news_source.py` 的 `ClsNewsAdapter` / `WscnNewsAdapter` / `ThsNewsAdapter`）。

为什么从单源改成三源：单一源都有盲区——同花顺 7×24 是国内公司新闻但缺快讯级的 A 股题材；财联社 A 股最快、`subjects` 带题材标签，但只有网页端签名接口（`md5(sha1(...))`，算法一换就 `errno=10012`）；华尔街见闻补隔夜外盘与全球宏观，但没有 A 股题材（`sectors` 常为空是预期，不伪造）。三者的失败模式也不同（签名换算法 / 限流 / 改 JSON 字段），**并发拉取 + 单源隔离**后，任一源挂掉都不影响另外两源落库。

| 项 | 取值 | 理由 |
|---|---|---|
| 采集频率 | 3 分钟（`NEWS_INTERVAL_SECONDS=180`） | 三源都不翻页、每页约 50 条 ≈ 覆盖约 2 小时；**20 分钟太长**——owner 2026-11-27 实损：12:30 的国家队稳市消息到下一轮才可能被看到，agent 踏空（item 271 从 1200 降到 180）。去重靠主键、事件靠 `dedupe_key`，频率提高不会重复推送 |
| 事件发布 | 每轮把**真正新写入**的资讯逐条发 `market.news_flash`（`{news_id, title, topics, source, published_at, summary}`，`dedupe_key=news:{id}`） | 只落库不发事件 = 订阅了 `market.news_flash` 的 agent 永远收不到资讯（此前就是这样）。三源都发、不按题材过滤：只有 cls 带 A 股题材，wscn 是宏观主源，按题材筛会剪掉宏观消息 |
| 资讯汇总 | `NEWS_WAKE_COOLDOWN_SECONDS=900`（15 分钟） | 每个订阅者在一个窗口中共用一条延迟唤醒，到期即可以数组领取该窗所有新闻。入队与认领可受静默及预算限制。无新闻时不创建批次。 |
| 并发方式 | `CollectNews` 用 `asyncio.gather` 同时拉三源 | 串行只会把最慢一源的延迟叠加三倍；三源互不依赖，没有先后顺序 |
| 是否只在交易时段 | **否，24×7 全天采** | 资讯的决策价值恰恰在盘前（隔夜公告/宏观）、午休、盘后（业绩/监管）；只采盘中会丢掉「开盘前发生了什么」。三请求成本仍极低，靠主键去重不重复堆 |
| 各源职责 | `cls`：A 股电报 + 题材（`subjects`，过滤栏目名）与个股（`stock_list`）；`wscn`：海外/宏观/大宗（`related_themes`/`tags`，常空）；`ths`：国内公司新闻（`tags`/`stock`） | 互补而不是互为备份：同一事件谁先报谁落库，展示层再按主源归并 |
| 单页上限 | `NEWS_PAGE_SIZE=50` | 与源站默认页大小一致（财联社 `rn` 上限就是 50）；不做多页翻页，多翻易被限流 |
| 时间戳 | `published_at = 源站时间戳`（cls `ctime` / wscn `display_time` / ths `ctime`）；`ingested_at = 采集时刻` | 双时间戳：`published_at` 是新闻事实时点，`ingested_at` 是落库时点，两者不可混用 |
| 幂等 | `ON CONFLICT (id) DO NOTHING`（`id = {cls|wscn|ths}-{源 id}`） | 源前缀让三源共存不冲突；同一轮重复 id 先去重，跨轮同一条新闻不会二次写 |
| 失败隔离 | 单源异常记 `news:fetch_failed:<source>:<异常名>`，其余源照常落库（`ran=True`） | 三源全失败才 `skipped=fetch_failed`；只有部分成功不算整轮失败，缺的源下一轮自动补 |
| 脏数据 | 单条缺 id / 缺时间戳 / 字段类型不对 → 跳过该条，不弃整页 | 上游偶发半条脏数据不应让整页白白丢掉（沿用 `ThsNewsAdapter` 口径） |
| 财联社签名 | `sign = md5(sha1(按 key 升序拼的 query).encode()).hexdigest()`；`errno` 非 `"0"/"None"` 直接抛 `DataUnavailable`，**不重试** | 签名是网页端公开算法不是密钥，可本地现算；但算法换了重试也没用，直接放弃该源当 gap |
| 同题去重 | **读路径**做：`re.sub(r"\s+","",title)[:40]` 归并，主源 `cls > wscn > ths`，同 key 只留主源那条 | 同一事件三家都报时不刷屏；库里保留各源原始记录（去重是展示口径，原始数据留着方便调） |
| 归并与分页 | SQL 内做：`count(distinct title_key)` 出总数，`distinct on (title_key)` 按主源优先级取当页 id 再 join 回正文；指定 `source` 时不归并 | 先截断再归并会让最新一天被跨源重复占满，看不到前几天的资讯；整表拉到内存再归并会让首页 `/market/news` 每次 0.7–1.4s |

- 落 `news` 表；`news_get`（MCP）→ `GET /api/v1/market/news` 读本地表，本任务保证「没手动跑导入脚本时也不空」。
- 同题去重只做在展示层（读路径 `search_news_dedup_page`，`GetNews.merge_same_title` 留作等价性 oracle），不改表结构、不加 `alsoFrom` 字段：多源重复本身就是「这条重要」的信号，落库保留，将来要换口径（比如按重要度/来源数加权）不用回填数据。

## 集合竞价每日采集（daily · auction_daily）

任务名 `auction-snapshot`，`DataScheduler.add_daily_job`，**每交易日 09:25:05** 跑一次（`AUCTION_ENABLED` 可关）。源：东财全市场行情 `push2.eastmoney.com/api/qt/clist/get`（`app/marketdata/infrastructure/auction_source.py` 的 `EastmoneyAuctionAdapter`），按 `f6`（成交额）降序滚页取全市场。

| 项 | 取值 | 理由 |
|---|---|---|
| 采集窗口 | **09:25–09:31 且交易日**（`CollectAuction` 内判 `AUCTION_WINDOW_START/END`） | 09:25 集合竞价撮合出开盘价；09:30 开盘后价格混入连续竞价，窗口只有 5 分钟，过了就采不到「真竞价」，故用窗口硬门 |
| 是否只在交易日 | 是（`TradingCalendar.get_calendar().is_trading_day`） | 非交易日无竞价；日历不可用时记 `auction:calendar_unavailable` 并按交易日处理（与 snapshot 同口径） |
| 落库列 | `auction_price` / `auction_volume` / `auction_amount` / `prev_close` / `change_pct` / `limit_up` / `is_limit` / `captured_at` | 复用现有 `auction_daily` 表；`change_pct` 存比例（f3 百分数 /100），涨停价复用 `shared.kernel.trading_rules.limit_prices` |
| `match_ratio` | 落 `NULL` | 竞价额/昨日成交额需历史成交额，当日拿不到；按内部研究口径「查询时现算不落库」，本表不伪造 |
| 时间戳 | `captured_at = 采集时刻`（不是 `now()` 冒充行情时点）；`ingested_at = 采集时刻` | 双时间戳，`captured_at` 明示这是哪一刻抓到的竞价结果 |
| 幂等 | `ON CONFLICT (code, trade_date) DO UPDATE ... WHERE auction_price/auction_amount IS DISTINCT FROM excluded` | 补跑同一天不重复插；值真变了才更新，值没变不动（不写无意义新版本） |

- 落 `auction_daily` 表；`GET /api/v1/market/auction-board` 读它。全市场 ~5400 只，单次滚页约 15–25 秒；单页失败仍 `continue` 不整轮失败，**但不再当采齐**（C 路线评审 F3）：适配器返回 `(ticks, failed_pages, truncated)` 完整性元数据，`failed_pages>0` 或 `truncated` 时本轮按 partial 处理——fact 的 `gaps` 带 `auction:pages_failed:n` / `auction:truncated`、`market_data_gap` 记 `(data_point="auction", code="partial")` 行、返回 `skipped="fetch_failed"` 让调度器窗口内续跑补齐；补齐后收口（resolve）partial 行。旧版「失败页静默跳过 + 当天已有行即 `outside_auction_window`」把半页数据当完整落库，已修。
- **失败可见性**（2026-12-02）：窗口内单次失败（`fetch_failed` / `empty`）仍按 20 秒重试、不打 ok 也不报缺口；**窗口关后（≥09:31）当天 `auction_daily` 仍无行**时才算末次失败：`skipped="window_missed"`、结果带 `failure` 文案，调度器据此把该 `task_run` 记 `error` 并不再重试；同时向 `market_data_gap` 写一行（`data_point="auction"`、`error_type=all_sources_failed`、`source=''`、`detail.reason="auction_window_missed"`），`SqlGapRecorder` 首次插入时发 `system.data_gap`（每天最多一条，agent 可订阅）。源未配置（`auction_source=None`）同样按确定性失败处理，`detail.reason="source_unavailable"`。
- **脏行可见性**（2026-12-04）：本轮抓回的行全部价格 ≤0 或代码非法时，返回 `skipped="invalid_rows"` 并在 `gaps` 里带 `auction:invalid_rows:<n>`（部分非法时合法行照常落库，gap 仍记被跳过的条数），不再静默 `written=0`；该跳过原因属可重试态，窗口内 20 秒后再试一轮。`_apply_listing_limits` 对非法代码逐行跳过 + warning，不再让整批抛 `InvalidArgument`。全批无有效行时 `fetched` 仍记真实抓回条数（区分「上游没给行」与「给了但全脏」）。
- **去重顺序与 code 口径**（2026-12-04 P7）：先按 `normalize_code` 归一 + 校验价格/代码合法，再按归一 code 去重——同一 code 先脏行后合法行时合法行照样落库；用例层与仓储层 `upsert_auction` 用同一个归一 code 键，混合格式（`600000` / `sh600000`）只保留第一条，不同股票不会被误并。
- **为什么不能回填**：09:30 之后 `push2` 返回的是连续竞价价，`auction_price` 语义已变，所以只能记缺口、不补抓；缺口行保持未解决（管理端与日终守卫只看当日，不影响历史）。

## 一、常驻进程清单

| 进程 | 周期 | 单实例锁 | 租约心跳 | 职责 |
|---|---|---|---|---|
| collector | 30 秒（默认，可配） | 无（单进程 interval 任务 `quote-snapshot`） | — | 采「持仓/在途委托/观察池/配置/强势股」并集：≤200 只 tick + ≤50 只五档，落 `quote_tick` / `quote_book` |
| quote-stream | 3 秒（独立 `QuoteStreamRunner`，`QUOTE_STREAM_ENABLED` 默认关） | 无（单进程内存 ring，重启清空） | — | 连续竞价内对「持仓∪在途委托∪观察∪强势股」并集（≤50 默认/100 硬顶）一次批量取 tick+五档，写 `quote_tick`/`quote_book` + 600 拍/只 ring |
| news | 3 分钟（默认，可配） | 无（同一调度器 interval 任务 `news-collect`） | — | 三源快讯（财联社/华尔街见闻/同花顺），24×7 全天采，去重落 `news` 并发 `market.news_flash` |
| auction | 每交易日 09:25:05 | 无（同一调度器 daily 任务 `auction-snapshot`） | — | 东财全市场竞价快照，09:25–09:31 窗口内跑一次，落 `auction_daily` |
| matcher | 3 秒 | 无（扫 `oms_order` 表） | — | 撮合委托队列 |
| sched | 30 秒 | `pg_try_advisory_lock('v2:sched')` 单实例 | — | agenda 到期→事件→唤醒 |
| evaluator | 3–30 秒 | `collector_lease(name='watch')` | 同 collector | watch 条件评估（`main.py` 的 `watch-evaluate` 周期任务，默认 30s，连续竞价内评估 `source=agent` 与 `source=user` 未过期条目：阈值 `{metric,op,value}`、事件 `{event}`（涨停池/炸板池/当日封单快照派生）及客观涨跌停，命中投 `market.watch_hit`；每事件每日一次 dedupe，跨日重置。另有 `watch-purge-expired` 每小时清理过期超过 7 天的条目；列表默认隐藏过期项） |
| glance | 60 秒（默认，可配） | 无（同一调度器 interval 任务 `proactive-glance`） | — | 非静默时段随机主动唤醒：连续竞价内每人每分钟 p≈1.1% 抽签，投 `agent.proactive_glance`（P2，日上限默认 3（`PROACTIVE_GLANCE_DAILY_CAP`）、最小间隔 30min、有未收尾唤醒就跳过） |
| watchdog | 30 秒 | — | — | 风控监控（当日亏损/止损止盈） |

## 二、交易日采集调度表（按时间轴）

| 时刻 | 数据 | 采集器/方式 | 说明 |
|---|---|---|---|
| 09:15–09:25 | 集合竞价 | 竞价采集（旧链路） | 09:25 开盘价确定 |
| 09:25:05 | 竞价快照 | `auction-snapshot`（daily，东财 clist 全市场） | 09:25–09:31 窗口内跑一次，落 `auction_daily`；09:30 后混入连续竞价就采不到真竞价 |
| 09:30–11:30 / 13:00–15:00 | 五档盘口 + 现价 | collector（`quote-snapshot`，≤200 只 tick / ≤50 只五档） | 每 30 秒（旧链路为 3 秒，见上节边界） |
| 09:30–11:30 / 13:00–14:57 | 3 秒行情流（tick + 五档） | `quote-stream`（独立 3s 节拍，默认关，≤50 默认/100 硬顶） | 写现有两表 + 进程内 600 拍 ring；与 30s 快照共用腾讯 host 令牌桶；非时段/无目标不请求 |
| 24×7（每 3 分钟） | 资讯 | `news-collect`（三源 7×24） | 全天采，盘前/盘后公告同样影响决策；不翻页必须定时抓 |
| 15:05 后 | 涨停池（最终版） | 东财 | 15:05 才给当日完整名单 |
| 盘后当晚 | 龙虎榜 | 东财/交易所 | 陆续发布，通常 19:20 后才稳定 |
| 16:15 | 池内资金流 | 本库同日四张表聚合（`pool-flow`） | 依赖 15:05 三池 + 15:20 个股资金流 + 15:40 板块资金流 + 成分（周更，16:00 时点；其他交易日沿用最近一次） |
| 16:20（含非交易日） | 外盘 10 条指数日线 | 东财 push2his（`overseas`） | 日线日期是当地交易日 `us_date`，A 股收盘后即可取最近一根已收盘日线；跟的是美/亚/欧日历，非交易日也要跑（见上节 `trading_day_only=False`） |
| 16:25 | 两融余额 | 东财 datacenter `RPTA_RZRQ_LSHJ`（`margin`） | **T+1 发布**：取到的最新一行是上一交易日（16:25 实测可用，lag=1）；逐行写默认最近 5 个交易日（自愈窗口，不是上游上限），补到旧日期时一并 resolve 那天的缺口；窗口外回补用 `--margin-days N`（1–30，上游 `pageSize` 上限 30，见 `docs/data-bootstrap.md`）；排在 16:30 新鲜度守卫前，北向净买入 2024-08 起停发 |
| 每日 | 日线回补 | 东财 | 每日一次 |
| 每日 | 交易日历 | market_clock | 以 index_kline 最大日期为准 |

## 三、单实例锁与租约（防多进程打架）

- 每个常驻进程启动时抢 `pg_try_advisory_lock`，**拿不到就退出（不排队）**，保证单实例。
- collector 用 `collector_lease(name, owner, heartbeat_at)`：owner 不是本进程且心跳 <90s → `skipped:lease`（退让给活着的实例）。

## 四、采集节流与冷却

- collector 进程内全局 3 秒节流（`_LAST_REQUEST_AT`），防打爆数据源。
- 429/空 diff → 冷却 10/30/90 秒指数增长。
- 先 raw 后 PG：整条响应落 `data/raw/quotes/<day>/<HHMMSS>.jsonl`，再 upsert；缺数据不当 0（写 etl_error）。

## 五、防跑偏铁律

1. **竞价静默 09:25–09:31:30 不可绕过**，让位给竞价采集。
2. **涨停池 15:05 前不是最终版**：盘前/盘中用昨日最终，盘后用当日（15:05 后）。
3. **龙虎榜盘后当晚才陆续发布**（通常 19:20 后才稳定），20:00 仍没有才算缺失。
4. **财联社不能翻页**，必须定时落库。
5. **交易日历以 index_kline 最大日期为准**，不是自然日。
6. **单实例锁拿不到就退出，不排队**。
7. **采集是快照不是成交保证**：`ts` 连盘口一起存，触发和执行之间有时间差。
