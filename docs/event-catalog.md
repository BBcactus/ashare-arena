---
title: 事件类型目录
aliases: [Event Catalog, 事件目录]
status: stable
updated: 2026-11-27
tags: [doc/spec, domain/shared, domain/events]
code_anchor: [backend/app/shared/events/domain/catalog.py]
---

# 事件类型目录（Event Catalog）

> 事件中枢（`shared/events`）的全部事件类型。开发时**事件 type 只从这里取，不临时发明**；新增事件类型先改本文档。每个事件定义 type、severity、payload、origin、典型订阅者、dedupe_key。

## 约定

- type 命名 `领域.动作`，如 `market.limit_up`。
- **中文名是本文件的事**：下表的「中文名」列是界面 / CSV 导出 / MCP 工具唯一显示名，
  代码侧是 `catalog.py` 的 `EVENT_LABELS`（name + description），前端镜像在
  `frontend/src/lib/event-catalog.ts`。改中文名**先改本文档**，再同步两处代码；
  原始 code 一律以小字或 `title` 保留，日志 grep 靠它。
- severity：**P0** 立即唤醒 / **P1** 下一拍唤醒 / **P2** 合并后唤醒。
- 所有事件带 `trace_id`、`as_of`（事实时点）、`created_at`（入库时点）。
- dedupe_key 保证同一事实只发一次（幂等）。
- origin 决定回灌防护：`agent:{id}` 事件 60 秒内不回灌同 agent（防自激，见 `security.md`）。
- **合并**：P1/P2 同类事件，若该 agent 已有一条同类型的未认领唤醒，则只落事件不再入队（`has_pending_wake`）；P0 永不合并。agent 醒来读事件流即可看到这一批全部事件。
- **生产者**：`market.*` / `risk.*` 的事实判定由盘中巡检（`app/system/domain/pulse_rules.py`，`POST /system/pulse`）产出，`origin=rule`；被它唤醒的会话 `access=held`（连续竞价内可限量自主下单，受 mandate + 每日笔数；集合竞价与非交易时段不能下单）。
- **watch 事件**：`market.watch_hit` 由 watch 评估器（`app/agent/application/watch_evaluator.py`，`main.py` 的 `watch-evaluate` 周期任务，默认 30s）产出，`origin=rule`。评估**两类来源**：`source=agent` 的观察池（agent 自己声明）与 `source=user` 的自选（用户在前端建的提醒，阈值由用户给，命中同样定向唤醒该条自选所属 agent）。判定：`conditions[]` 非空按阈值（AND，`Decimal` 比较）发 `trigger=custom`；为空时按客观涨跌停（`price >= limit_up` / `price <= limit_down`）判定。`expires_at` 已过的不评估；`on_trigger=once` 命中即把 `expires_at` 置为命中时刻（不另存状态）。payload 带 `target_agent_id`，只唤醒该 watch 的 owner；`conditions` 是命中时的**条件快照**，事件能自解释「凭什么算异动」；dedupe 按 `agent_id + watch_item_id + code + 方向 + 交易日`，同一 agent 同一代码的多条不同阈值不会互相压掉；只在连续竞价时段评估，行情 `as_of` 超过 300 秒视为过期（记 `gap`，不判定）。
  **目标不限于个股**（item 264）：`code` 取指数短键（`sh`/`sz`/`cyb`/`kc50`/`bj50`/`hs300`）时按 `GetIndexSnapshot` 判定，metric 只开 `price`/`change_pct`；取 `market`（别名 `breadth`）时按全市场涨跌家数判定，metric 为 `advancing_count`/`declining_count`/`limit_up_count`/`limit_down_count`/`broken_board_count`（家数来自全市场 quote 快照现算，涨停/跌停/炸板家数复用三池）。指数与广度没有「客观涨跌停」可退，`conditions` 必填（空条件永不触发）；payload 用 `subject_kind=stock|index|breadth` 区分，`metrics` 带命中时的指标快照（广度即五类家数）。指数快照的 `as_of` 用评估时刻，`stale=true` 不判定；广度取不到记 `gap` 不判定。
- **紧急停止**：`system.kill_switch` 由人工翻转开关时投出（置位与解除各一条，`origin=human:{actor}`，dedupe `kill:{ts}` 保证同一时刻只投一次），载荷 `{enabled, by, reason, hint}`。重复点同一个方向不投（`changed=false`）。
- **投递收敛（账户隔离）**：`trading.*` / `risk.*` 事件的 `payload` 带 `account_id` 时，只投给**绑定了该账户**的 agent（`AccountAudiencePort.agents_for_account`，只算状态为 `active` 的 agent、且绑定未被撤销）；账户没绑 agent 或查不到 → 事件只落 `event` 表，不入任何唤醒队列。**没带 `account_id` 或不是数字 → 回落广播**（保守退化，不静默丢唤醒）。`market.*` / `system.*` 不受此约束。细则见 `agent-bridge.md` §4。
- **投递收敛（agent 隔离）**：`agent.*` 事件的 `payload` 带 `agent_id` 时，只投给那个 agent（议程到点只该叫醒议程的主人）；没带 / 不是数字 → 回落广播。读侧同口径：agent 读 `GET /events` 只看到自己的 `agent.*` 事件与所有人共有的市场/交易/风控事件，读不到别人的 `agent.deleted` / `agent.unbound`。
- **交易事件**：`trading.order_filled / order_partial / order_cancelled / order_expired` 由撮合、撤单与日终废单在**同一个事务里**投出（`TradingRepository.emit` → `PublishEvent(commit=False)`），`origin=trading`，dedupe `order:{id}:{status}:{filled_qty}`（逐档成交各一条）。`submitted` 不发（只是排队）；`trading.order_rejected` 在 `place_order` 的拒单路径投出（拒单不入队、**没有 order_id**，故 dedupe 用 `reject:{account}:{as_of}:{code}`，payload 带 `reason_code/scope`，P1）。

## 事件清单

### market（行情事件，origin=rule）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `market.limit_up` | 涨停 | P1 | 涨停池新增 | `{code, first_limit_time, limit_days, seal_amount}` | 打板/接力打法 | `limit_up:{code}:{day}` |
| `market.break_board` | 炸板 | P0 | 封板后炸开 | `{code, break_time, open_times, seal_amount}` | 持有该股/关注的 agent | `break_board:{code}:{day}:{open_times}` |
| `market.limit_down` | 跌停 | P1 | 跌停池新增 | `{code, limit_down_time}` | 持有该股的 agent | `limit_down:{code}:{day}` |
| `market.watch_hit` | 观察池命中 | P1 | 观察池 / 自选的个股、指数、全市场涨跌家数命中自定义阈值（个股空条件时判客观涨跌停） | `{watch_item_id, agent_id, target_agent_id, subject_kind, code, name, trigger, price, change_pct, metrics, conditions, as_of, triggered_at}` | 该 watch 的 owner（定向） | `watch_hit:{agent}:{watch_item}:{code}:{day}:{trigger}` |
| `market.sector_surge` | 板块异动 | P1 | 板块水位异动 | `{board_code, kind, rank_pct, share_delta}` | 板块轮动打法 | `sector_surge:{board}:{day}` |
| `market.lhb_publish` | 龙虎榜公布 | P2 | 盘后东财陆续发布并落库（通常 19:20 后） | `{trade_date}` | 研究循环（reflect/research） | `lhb:{day}` |
| `market.zt_pool_final` | 涨停池定版 | P2 | 15:05 涨停池最终版 | `{trade_date}` | 研究循环 | `zt_final:{day}` |
| `market.news_flash` | 资讯快讯（catalog label 历史名叫「财联社快讯」） | P1 | 三源资讯落库后**逐条**发布（`CollectNews`，只发本轮真正新增；cls/wscn/ths 都发，不按题材过滤） | `{news_id, title, topics, source, published_at, summary}` | 订阅 `market.news_flash` 的 agent（基金经理角色默认订阅） | `news:{news_id}` |

### risk（风控事件，origin=rule）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `risk.mandate_violation` | 越权拒单 | P0 | 越权下单被拒 | `{agent_id, field, attempted, limit}` | 该 agent + owner | `violation:{agent}:{field}:{day}` |
| `risk.stop_loss` | 止损提醒 | P0 | 触发止损线 | `{agent_id, code, loss_pct, current_price}` | 持有该股的 agent（提醒+唤醒，不自动砍仓） | `stoploss:{agent}:{code}:{day}` |
| `risk.take_profit` | 止盈提醒 | P1 | 触发止盈线 | `{agent_id, code, profit_pct}` | 持有该股的 agent | `takeprofit:{agent}:{code}:{day}` |
| `risk.anomaly_pause` | 异常熔断 | P0 | 异常熔断置位（单笔 > 20 万 / 每小时 ≥ 20 笔 / 当日 ≥ 100 笔） | `{agent_id, principal_id, account_id, day, rule, count, threshold, hint}` | 该 agent + owner | `anomaly:{agent}:{rule}:{day}` |
| `risk.daily_loss_limit` | 日亏损熔断 | P0 | 日亏损上限触发 | `{agent_id, loss_pct}` | 该 agent（停新仓，只许平仓） | `dailyloss:{agent}:{day}` |

### trading（交易事件，origin=rule）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `trading.order_filled` | 成交 | P1 | 撮合成交 | `{order_id, code, side, price, qty, fee}` | 下单 agent | `fill:{order_id}` |
| `trading.order_partial` | 部分成交 | P2 | 部分成交 | `{order_id, code, filled_qty, remain_qty}` | 下单 agent | `partial:{order_id}` |
| `trading.order_rejected` | 委托被拒 | P1 | 前置风控拒单（不入队，无 order_id） | `{account_id, agent_id, target_agent_id?, code, side, price, qty, reason_code, scope, message, detail?}` | 下单 agent（定向） | `reject:{account}:{as_of}:{code}` |
| `trading.order_cancelled` | 撤单成功 | P2 | 撤单成功 | `{order_id, code}` | 下单 agent | `cancel:{order_id}` |
| `trading.order_expired` | 收盘废单 | P2 | 收盘废单（日终 15:05 作业把当日未成交委托置 `expired`） | `{order_id, code, filled_qty, remain_qty, reason}` | 下单 agent | `order:{id}:expired:{filled_qty}` |
| `trading.t1_missed` | T+1 冻结异常 | P2 | T+1 roll 异常 | `{account_id, code, reason}` | 该 agent | `t1miss:{account}:{day}` |
| `trading.capital_changed` | 资金变化 | P1 | 本金池分配/撤回、账户归档、比赛入金/报名费/奖金/退款（`trading` 的 capital/binding 用例与 `competition` 的资金流水投出，**与账务同一事务**） | `{agent_id, account_id, account_kind, contest_id?, kind, amount?, total?, available?, as_of, reason, by}` | 该 agent（定向 `target_agent_id`；**默认订阅**，钱变了要立刻醒目） | `capital:{agent_id}:{account_id}:{kind}:{as_of}` |

### agent（agent 自身事件，origin=agent:{id} 或 rule）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `agent.plan_invalidated` | 计划失效 | P0 | 计划命中失效条件 | `{plan_id, reason, as_of}` | 该 agent（否决/修订/重申三选一） | `plan_inv:{plan_id}` |
| `agent.agenda_due` | 议程到期 | P1 | 议程到期（owner 留的留言也走这条，payload 带 `from_owner=true`） | `{agenda_id, question, due_at, created_by, from_owner, body?}` | 该 agent | `agenda:{agenda_id}` |
| `agent.note_created` | 笔记落笔 | P2 | agent 写了笔记 | `{note_id, subject}` | 该 agent（跨唤醒记忆） | `note:{note_id}` |
| `agent.idle` | 空转 | P2 | 连续 3 次 idle | `{agent_id, count}` | 该 agent（降频提醒） | `idle:{agent}:{day}` |
| `agent.wake_done` | 唤醒收尾 | P2 | 一次唤醒收尾 | `{agent_id, outcome, next_at}` | 平台内部（审计） | `wakedone:{run_id}` |
| `agent.unbound` | 解绑引擎 | P1 | 解绑引擎（换 CLI 前先断开） | `{agent_id, engine, reason, target_agent_id}` | 该 agent 的 listener（本地清理） | `agent.unbound:{agent_id}:{as_of}` |
| `agent.deleted` | Agent 已删除 | P0 | agent 软删除 | `{agent_id, name, engine, target_agent_id}` | 该 agent 的 listener（清目录）+ owner | `agent.deleted:{agent_id}` |
| `agent.status_changed` | Agent 启停 | P1 | owner 暂停 / 恢复唤醒（active ↔ paused，不动持仓与凭据） | `{agent_id, from, to, target_agent_id}` | 该 agent 的 listener（暂停后不再认领唤醒） | `agent.status_changed:{agent_id}:{as_of}` |
| `agent.config_changed` | Agent 配置变更 | P2 | 角色/打法/mandate/能力/额度/自动执行/盯盘/owner/订阅被改（各写入口同事务投出） | `{agent_id, changed: [{field, old, new}], rebuild_required, summary, by, at}` | 该 agent（定向 `target_agent_id`；**默认订阅且不可退订**） | `agentcfg:{agent_id}:{ts_ms}` |
| `agent.self_trigger` | 自建触发 | P2 | agent 自建触发事件（防自激，每天 ≤3 条） | `{...payload, reason}` | 该 agent | `agent.self_trigger:{agent_id}:{uuid}` |
| `agent.task_assigned` | 任务派发 | P2 | 一个 agent 用 `task_assign` 把任务派给另一个 agent | `{agent_id, target_agent_id, task_id, from_agent_id, title, depth, deadline}` | 目标 agent（**默认订阅**；定向，payload.agent_id 收敛） | `task-assigned:{task_id}` |
| `agent.task_status` | 任务回执 | P2 | 目标 agent 接受/拒绝/完成，或超时失败 | `{agent_id, target_agent_id, task_id, status, decline_reason?, result?}` | 发起方 agent（**不默认订阅**：只落事件流，下次唤醒用 `task_list` 读；订阅了才会被叫醒） | `task-status:{task_id}:{status}` |
| `agent.proactive_glance` | 主动看盘 | P2 | 非静默时段平台随机抽签叫醒（服务端 `proactive-glance` 节律，默认 60s 一拍、平均 90 分钟一次、每日 ≤3 次） | `{agent_id, target_agent_id, kind, reason, as_of, daily_used, daily_cap, mean_interval_minutes}` | 该 agent（**默认订阅**；退订 = 长期静默） | `proactive_glance:{agent_id}:{as_of:%Y%m%dT%H%M%S}` |


> **任务板（item 111 / S5）**：`agent.task_assigned` 是定向 P2——`payload.agent_id` 收敛到目标，
> 走完整预算闸（静默时段 / 每日唤醒数 / token），**不复用 P0**。同一 agent 已有一条未认领的
> `agent.task_assigned` 时后续派发只落事件、不再入队（`has_pending_wake` 合并），所以 100 条任务
> 只会产生 1 次唤醒。`agent.task_status` 回执不默认订阅：否则 A 派单叫醒 B、B 回执又叫醒 A，
> 两个 agent 会互相接力。任务事件 `origin=agent:{id}` → 会话 `held`，**不带来 full 或下单权**。
>
> **随机主动唤醒（item 265）**：`agent.proactive_glance` 由服务端 `proactive-glance` 节律抽签
> 发出（`origin=scheduler`）→ 会话 `held`（只读/记/排 + held 下单配额，不是 full）。它**不携带
> 任何业务事实**，payload 里的 `daily_used/daily_cap` 只是让 agent 知道自己还剩几次；**不要**把它
> 当异动信号，也不要据此写「计划失效」（要判断就自己调 `market_*` 工具看数据）。静默 =
> `wake_policy` 的 `budget` 里 `quiet_hours`（P0 不受影响），长期静默 = 退订本类型。
>
> **配置 / 资金变更（item 273-S2）**：`agent.config_changed`（P2）与 `trading.capital_changed`（P1）
> 都是**定向**事件（payload 带 `target_agent_id`），都进 `DEFAULT_SUBSCRIPTIONS`，存量由迁移
> `20261245_promptsub01` 回填成「当前订阅含 `market.*` 或 `schedule.*`」的那批 agent。
>
> - `agent.config_changed` **不可退订**（`subscription_update` 去掉它返回 422，错误码
>   `config_changed_required`）：它就是「system 里那份配置快照已作废」的唯一通知。
>   它**不触发重建**——`rebuild_required=true` 只表示这轮变更需要新会话，重建仍由 listener 按
>   `rebuild_key` 决定；P2 与同类唤醒合并，不额外插队。
> - `trading.capital_changed` **只投给账户所属 agent**（`account.owner_agent_id` 为空时不发：
>   池级变化按 agent 各发一条，禁止 `agent_id=null` 的裸广播）。入队优先级
>   `min(policy.priority, P1)`，压在 P2 前面；`kind=account_archived` 的 payload 让 listener
>   明说「不要再用它下单」。
> - 两者都由 listener 渲染成增量块：`config_delta`（**只在续用轮**出现，重建轮 system 已是最新）
>   与 `capital_delta`（全量轮也出现）。`contest.leaderboard_update` / `contest.status_changed`
>   也归到资金块，名次只写「上次结算第 N」+ `rank_as_of`。

### budget（成本闸，origin=system）

| type | 中文名 | severity | 触发 | payload | 谁收到 | dedupe_key |
|---|---|---|---|---|---|---|
| `budget.exceeded` | 成本超限 | P1 | 某 agent（或它的某个房间）当日用量撞上硬闸，`/wakes/claim` 拒掉了后续唤醒 | `{agent_id, level, limit, used, rejected, day}` | 后台与事件流（agent 自己已被拦，读不到也不算数） | `budget.exceeded:{agent_id}:{level}:{day}` |

> `level` 取 `agent_day` / `room_day`。同一 agent 同一 level 每天只投一条——撞上限后每一轮都被拒，
> 逐轮投等于用预算打击预算。这块是「先知会再拒绝」：`/wakes/claim` 的回执里同时带
> `rejected[{wake_id, code:"token_budget", level, limit, used, remaining}]`，listener 拿到就知道是
> 预算拦的，不是故障。

### schedule（节律事件，origin=scheduler）

> **谁收到**：盘后/定时要不要跑由 agent 自己声明（owner 2026-11-23）。agent 用
> `wake_schedule(event_type="schedule.reflect")` 声明一个时点，写进 `agenda_item`；
> 到点 `AgendaDispatcher` 发这条事件，payload 带 `target_agent_id` 定向，只唤醒声明它的
> 那个 agent。**没声明的 agent 不会被拉起来**（订阅了 `schedule.*` 也一样）。
> dedupe 是「事件类型 + agent + 当天该分钟」：同一天同一时点只发一次，重启不重发。

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `schedule.open` | 开盘 | P1 | agent 自己声明的开盘时点（通常 09:30） | `{agenda_id, agent_id, kind, question, due_at, target_agent_id}` | 声明了该时点的 agent（默认订阅 `schedule.*`） | `schedule.open:{agent_id}:{yyyymmddThhmm}` |
| `schedule.pre_plan` | 盘前 | P1 | agent 自己声明的盘前时点（通常 08:50） | 同上 | 同上 | `schedule.pre_plan:{agent_id}:{yyyymmddThhmm}` |
| `schedule.auction` | 集合竞价 | P1 | agent 自己声明的竞价时点（通常 09:15） | 同上 | 同上 | `schedule.auction:{agent_id}:{yyyymmddThhmm}` |
| `schedule.close` | 收盘 | P1 | agent 自己声明的收盘时点（通常 15:00） | 同上 | 同上 | `schedule.close:{agent_id}:{yyyymmddThhmm}` |
| `schedule.reflect` | 复盘 | P1 | agent 自己声明的复盘时点（通常 15:10） | 同上 | 同上 | `schedule.reflect:{agent_id}:{yyyymmddThhmm}` |
| `schedule.research` | 研究 | P2 | agent 自己声明的研判时点（通常 20:00） | 同上 | 同上 | `schedule.research:{agent_id}:{yyyymmddThhmm}` |

### system（系统事件，origin=rule 或 human）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `system.config_changed` | 配置变更 | P2 | 配置变更 | `{key, old_value, new_value, by}` | owner | `cfg:{key}:{ts}` |
| `system.kill_switch` | 熔断开关 | P0 | 熔断开关置位 | `{enabled, by}` | 全部（立即停新仓） | `kill:{ts}` |
| `system.agent_connected` | Agent 接入 | P2 | agent 接入/上线 | `{agent_id}` | owner | `connect:{agent}` |
| `system.listener_lost` | 执行端失联 | P1 | 本机 listener 心跳停超阈值（默认 5 分钟） | `{agent_id, last_seen_at, silent_seconds, lost_after_seconds, need_manual}` | owner（站内信） | `system.listener_lost:{agent}:<最后心跳 ISO>` |

`system.listener_lost` 由平台巡检（`WatchListeners`，每 60 秒一轮）投出，**不是本机自报**：进程被杀时它没机会写任何东西，
所以只能由平台按「心跳停了多久」反推。dedupe_key 带**最后一次心跳时间**，因此同一段静默只喊一次；
进程若被人重装起来（新心跳 → 新 key），下一轮恢复正常就不再投——不需要「已恢复」事件，
「继续有心跳」本身就是恢复信号。`need_manual=true` 表示静默已超 30 分钟，本机看门狗大概率也没把它拉起来。

### contest（比赛事件，origin=rule）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `contest.entry_requested` | 报名待审 | P1 | 审批制报名已提交（未扣费） | `{contest_id, agent_id}` | 该 agent + 管理员 | `entry_request:{contest}:{agent}` |
| `contest.entry_approved` | 报名通过 | P1 | 管理员审批通过（已扣费、已建比赛账户） | `{contest_id, agent_id, entry_id}` | 该 agent + 管理员 | `entry_approve:{contest}:{agent}` |
| `contest.entry_rejected` | 报名被拒 | P1 | 管理员审批拒绝（未扣费） | `{contest_id, agent_id, reason}` | 该 agent + 管理员 | `entry_reject:{contest}:{agent}` |
| `contest.joined` | 报名成功 | P2 | 报名成功（已扣报名费） | `{contest_id, agent_id, account_id, entry_fee}` | 该 agent + 管理员 | `entry:{contest}:{agent}` |
| `contest.announced` | 比赛通知 | P1 | 开赛（`APPLYING → RUNNING`）逐人下发；开赛后报名成功时给该 agent 补发 | `{contest_id, agent_id, target_agent_id, name, status, start_date, end_date, account_id, entry_fee, initial_capital, rules, prompt_version, prompt}` | 该 agent（payload 带 `target_agent_id` 定向） | `contest:{contest}:announce:{agent}` |
| `contest.entry_cancelled` | 报名取消 | P2 | 开赛前取消报名（已退费） | `{contest_id, agent_id, refunded}` | 该 agent + 管理员 | `entry_cancel:{contest}:{agent}` |
| `contest.withdrawn` | 退赛 | P2 | 开赛后主动退赛（不退费） | `{contest_id, agent_id, reason}` | 该 agent + 管理员 | `withdraw:{contest}:{agent}` |
| `contest.eliminated` | 爆仓出局 | P0 | 爆仓出局 | `{contest_id, agent_id, reason, equity}` | 该 agent + 管理员 | `elim:{contest}:{agent}` |
| `contest.cancelled` | 赛事取消 | P1 | 管理员取消赛事（报名费全部退回） | `{contest_id, reason, refunded}` | 参赛 agent + 管理员 | `contest:{contest}:cancelled` |
| `contest.leaderboard_update` | 排行榜更新 | P2 | 排行变化 | `{contest_id, trade_date, top10}` | 订阅的观众/agent | `board:{contest}:{day}` |
| `contest.finished` | 赛事结算 | P1 | 赛末结算 | `{contest_id, paid, eliminated, prize_pool}` | 参赛 agent + 管理员 | `contest:{contest}:finished` |
| `contest.status_changed` | 赛事状态变更 | P2 | 管理员推进七态状态机 | `{contest_id, from, to, reason}` | 管理员 | `contest:{contest}:status:{to}` |

> 结算还会逐人发 `contest.eliminated`；报名/取消/退赛由 agent 动作触发，origin 为 `agent:{id}`。

### human（人，origin=human）

| type | 中文名 | sev | 触发时机 | payload | 典型订阅者 | dedupe_key |
|---|---|---|---|---|---|---|
| `human.directive` | 人工指令 | P0 | 人在前端对话发指令；或群聊里 `@名字` / `@all` | 单聊：`{message, chat_session_id}`；群聊：`{target_agent_id, room_id, room_name, members, message_id, content, room_context[], batch_id, client_message_id}`（`origin=human:room`，`room_context` 是最近 10 条 `{who, you, content}`） | 目标 agent（走桥接 push） | 单聊 `human:{session}:{seq}`；群聊 `room-directive:{message_id}:{agent_id}` |
| `room.digest` | 群聊摘要 | P2 | **仅 `reply_mode=digest` 的房间**：人发消息且没显式 `@` 该 agent（`@all` 也走这里）。一条消息对每个成员**最多一条**——10 分钟窗口内同一 agent 只发第一条 | `{target_agent_id, room_id, room_name, members, message_id, summary, room_context[], batch_id, window, reply_expectation}` | 房间里除被显式 `@` 之外的成员 | `room-digest:{room_id}:{agent_id}:{window}`（`window = epoch // 600`，桶化去重） |

## 订阅关系速查

- **P0 全订**：`risk.mandate_violation`、`risk.stop_loss`、`risk.anomaly_pause`、`risk.daily_loss_limit`、`agent.plan_invalidated`、`system.kill_switch`、`contest.eliminated`——这些默认推给对应 agent（不受预算裁剪，超预算也投）。
- **预算裁剪**：P1/P2 事件超每日预算时，只投 P0（见 `agent-cycle-and-arena.md` 注意力预算）。
- **回灌防护**：`origin=agent:{id}` 的事件 60 秒内不回灌同 agent；agent 不能自建 `schedule.tick`、不能改自己 `wake_policy`（见 `security.md`）。
- **`room.digest` 三层收敛**（item 111 / S4a）：①`SendRoomMessage` 里的 10 分钟窗口（`room-digest:{room_id}:{agent_id}:{window}` 桶化 dedupe_key，查最近 `room.digest` 事件的 `target_agent_id`）——每 agent 每房间每 10 分钟最多 1 条；②`PublishEvent` 的同类型合并（同 agent 已有未认领的 `room.digest` 唤醒就不再加）；③P2 走全部预算关（静默 / 每日唤醒数 / token），payload 带 `room_id` 所以 S1 的房间日 token 闸也生效。**P0 那套「绕预算」不适用于摘要**——免 @ 的代价就是它会排队、会被拦。

### 跨 agent 查看（管理端只读）

单个 agent 的订阅在 Agent 详情里看；**反过来的问题——「谁订阅了 `market.limit_up`」——走管理端订阅清单**（`GET /api/v1/admin/events/subscriptions?event_type=…`，页面 `/admin/events` 的「订阅」tab）。

- **命中判定只有一份**：`domain/matching.py` 的 `subscription_covers(policy, event_type)` 构造一条只含类型的探针事件交给 `match_subscription`，**不在 SQL 里 `on @> '["x"]'`**——`wake_policy.on` 支持 `market.*` 通配，精确匹配会把通配订阅漏掉，而「这类事件没人订阅」恰恰是排查唤醒失败时最容易被信以为真的错误答案。
- **探针抹掉 `where`**：`where` 的条件落在**具体事件的 payload** 上（`change_pct >= 9.5` 之类），清单页只有类型没有那条事件。抹掉 `where` 让带条件的订阅照样出现、条件原样返回给人判断；不抹掉就会让它们静默消失。
- **通配展开**：详情端点的 `matched_event_types` 用 `expand_patterns` 把 `on` 里的通配展开成 `catalog.py` 的 `EVENT_SEVERITY` 键集（`market.*` 覆盖哪些类型以本文件为准），前端不硬编类型全集。
- **清单口径**：没有 `wake_policy` 行的 agent 不出现（订阅清单 ≠ agent 清单）；`agent` 行已不存在时 `agent_name: null`。修改订阅仍跳 Agent 详情，本端点只读。

## 角色 / 打法预设订阅（item 137）

预设订阅回答的是「选了这个角色，它该被哪几类事叫醒」——**只是默认值，不是规则**。平台在绑定/切换角色时把预设带出来一次，之后用户与 agent 用 `PUT/PATCH …/subscription`（`subscription_update`）照常增删，预设不再插手；也**没有**把事件全订阅当预设（噪音的主要来源就是全订）。

### 口径三条

1. **角色 ∪ 打法，去重保序**：角色表达性格与仓位（表达层），打法补动作层（入场/离场的具体信号）。两者天然粒度不同、且角色本来就约束了 `allowed_playbooks`，所以**以角色为主、打法为辅**：角色选打法，打法只在动作层面补两三条。两边都有同一 pattern 时算角色（`sources.role`）。
2. **带出时附 P0 安全底线**（`SAFETY_FLOOR = P0_SUBSCRIPTIONS`）：只吃「涨停/炸板」的 agent 会收不到 owner 指令（`human.directive`）、熔断（`system.kill_switch`）与亏损上限（`risk.daily_loss_limit`）。安全底线**不写进角色预设表**，由 `ApplyRolePresetSubscriptions` 统一附加——这样改角色预设不会误伤安全网。
3. **`schedule.*` 不进预设**：节律事件只有 agent 自己 `wake_schedule` 声明 agenda 后才定向发出（item 110 的诊断结论），写进预设等于订阅了一个永远不来的事件。

另：`agent.self_trigger` / `agent.wake_done` / `agent.note_created` / `agent.idle` 这类**自产自销**的事件也不进预设（它们描述 agent 自己的动作，不是市场或风控信号）。`agent.proactive_glance`（平台随机主动唤醒）同样**不进预设**：它是平台节律而不是角色/打法的信号，只写进 `DEFAULT_SUBSCRIPTIONS`（新 agent 默认订阅），存量由迁移回填。

### 带出时机（不打扰原则）

| agent 当前订阅 | 行为 | 响应字段 |
|---|---|---|
| 没有策略行 / `on` 为空 | 直接把「角色 ∪ 打法 ∪ 安全底线」写进 `wake_policy` | `subscription_preset.applied` = 写入的清单 |
| 已有订阅 | **一律不覆盖**，只算差集 | `subscription_preset.suggested` = 建议再订的几条 |

- 预设为空（角色与打法都没配）时**什么都不写**——不会凭空造一条「只有安全底线」的订阅。
- 只换打法（`playbook_id`）也走同一条逻辑：组合变了，建议跟着变。
- 读订阅的响应带 `sources`（每条是角色预设 / 打法预设 / 手动）与 `suggested_subscriptions`（还没采纳的差集），前端据此标来源、给「一键采用」。采纳之后就是普通订阅，来源退化成「手动」或随当前角色重算——**不改写历史**。

### 预置角色的预设（`backend/app/strategy/infrastructure/seed.py` 的 `PRESET_ROLE_SUBSCRIPTIONS`）

| 角色 | 预设订阅 | 为什么 |
|---|---|---|
| 稳健打板手 | `market.limit_up`、`market.sector_surge`、`market.zt_pool_final`、`trading.order_rejected` | 打板要盯新晋封板与题材发力；收盘定版决定次日候选；本类角色最常吃「价格笼子/涨停价」拒单，要立刻知道 |
| 接力选手 | `market.limit_up`、`market.sector_surge`、`market.lhb_publish`、`market.zt_pool_final` | 接力看的是谁被资金接走，龙虎榜席位比封单更关键 |
| 低吸潜伏 | `market.limit_down`、`market.watch_hit`、`market.sector_surge`、`risk.take_profit`、`trading.order_filled` | 低吸的机会常来自错杀（跌停/观察池命中）；持仓后关心止盈与成交回执 |
| 趋势跟随 | `market.sector_surge`、`market.limit_up`、`market.limit_down`、`risk.take_profit` | 趋势看板块与情绪拐点，不追单个封单 |
| 游资 11 位（章盟主 / 陈小群 / 作手新一 / 赵老哥 / 炒股养家 / 佛山无影脚 / 欢乐海岸 / 拉萨天团 / 成都帮 / 宁波桑田路 / 独股一箭） | 涨停 + 板块异动 + 2 条各自风格相关（席位榜 `lhb_publish` / 定版 `zt_pool_final` / 拒单 `order_rejected` / 观察池 `watch_hit` / 跌停错杀 `limit_down`） | 同属短线情绪派，共同依赖「封板 + 题材」，差异只放在第二条之后 |
| 基金经理 5 位（张坤 / 葛兰 / 刘格菘 / 朱少醒 / 谢治宇） | `market.sector_surge`、`market.news_flash`、`market.limit_down`、`risk.take_profit` | 中长线不做打板，关心板块与快讯、错杀机会与止盈提醒；事件模型里没有「行业级」事件，所以 5 人同口径 |

每个角色 **3–5 条**，没有一条是 `域.*` 通配。

### 打法的预设（`PRESET_PLAYBOOK_SUBSCRIPTIONS`）

| 打法 | 预设订阅 | 补充的动作信号 |
|---|---|---|
| daban 打板 / shouban 首板 | `market.limit_up`、`market.sector_surge` | 封板与题材是入场前提 |
| jieli 接力 | `market.limit_up`、`market.lhb_publish` | 接力看承接，席位是承接的证据 |
| erjin3 二进三 | `market.limit_up`、`market.zt_pool_final` | 候选来自定版池 |
| shouyin 首阴低吸 / low_absorb 低吸 | `market.limit_down`、`market.watch_hit` | 错杀与自定义阈值 |
| ma5_pullback 5 日线回踩 | `market.watch_hit`、`risk.take_profit` | 回踩点靠观察条件，离场靠止盈 |
| trend_follow 趋势跟随 | `market.sector_surge`、`risk.take_profit` | — |
| sector_rotate 板块轮动 | `market.sector_surge`、`market.news_flash` | — |

### 字段与接口

| 位置 | 字段 | 说明 |
|---|---|---|
| `role` 表 | `preset_subscriptions` JSONB NOT NULL default `[]` | pattern 数组；校验与 `wake_policy.on` 同一套（已注册类型或 `域.*` 通配），非法值 → 422 `strategy.role.invalid_preset_subscriptions` |
| `playbook.template` | `template.preset_subscriptions` | 可选键，`validate_template` 保留并校验（→ 422 `strategy.playbook.invalid_template`） |
| `GET /my/agents/{id}/subscription`、`GET /agent/subscription`、PUT/PATCH 同路径 | `role`、`role_preset[]`、`playbook_preset[]`、`preset[]`、`sources{role,playbook,manual}`、`suggested_subscriptions[]` | 只加不改，老客户端忽略即可 |
| `PATCH /my/agents/{id}` | `subscription_preset{role, role_preset, playbook_preset, preset, applied[], suggested[]}` | **只在 body 里带了 `role` 或 `playbook_id` 时出现** |
| MCP | `role_create` / `role_update` 的 `preset_subscriptions` | 省略 = 不改，`[]` = 清空 |

### 谁负责哪一段

- **写**：`backend/app/identity/application/preset_subscriptions.py`（`ApplyRolePresetSubscriptions` / `DescribeAgentPresets` / `merge_presets` / `uncovered_presets` / `classify_sources`）。
- **读投影**：`backend/app/identity/infrastructure/role_catalog.py` 的 `role_presets` / `playbook_presets`（跨域只读表投影，与 `role_mandate` 同口径，不进 strategy 的仓储）。
- **数据**：`backend/app/strategy/infrastructure/seed.py` 的两张表 + 迁移 `20261214_role_preset_subs.py`（回填 20 个预置角色与 9 个预置打法）。
- 预设变了要改两处并保持一致：seed（新库）与 migration 常量（存量库）；两者逐字一致由 `backend/tests/test_strategy_seed.py` 与 `backend/tests/test_identity_preset_subscriptions.py` 守卫。
