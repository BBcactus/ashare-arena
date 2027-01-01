---
title: 事件类型目录
aliases: [Event Catalog, 事件目录]
status: stable
updated: 2026-12-25
tags: [doc/spec, domain/shared, domain/events]
code_anchor: [backend/app/shared/events/domain/catalog.py, backend/app/shared/events/domain/authorization.py]
---

# 事件类型目录（Event Catalog）

> 当前工作树在 `EVENT_SEVERITY` 登记了 **67 类**事件。各表列出默认级别、内置生产路径、可用于过滤的主要 payload 字段和事实去重键。订阅匹配、预算、认领和消费时序见[事件订阅与消费全流程](event-subscription-flow.md)。

此前审计按当时的 58 类统计，随后迁移清除了 9 个旧类型的显式订阅；历史审计与现行注册表应按对应版本查阅。[目录清理迁移](../backend/alembic/versions/20261246_catclean01_event_catalog_cleanup.py)

> **渠道配置不走事件**：渠道应用凭据 / 绑定 / 身份（`channel_app` / `channel_binding` / `channel_identity`）的增删改一律走 REST（管理员 `/api/v1/admin/channels/*`、owner `/api/v1/me/channels/*`）+ 审计（`channel.*` 动作），**本目录不新增渠道配置类事件类型**。外部消息的入站 / 出站仍走既有 `feishu` 投递账本（见下「出站投递账本」），设计见 [channel-config-surface.md](design/channel-config-surface.md) §4.6。

## 如何读这份目录

- **登记与产生**。发布接口校验类型。下表有 3 类已登记、在仓库内未找到自动发布调用的行情事件，已逐行标出。通用 `POST /api/v1/events` 可显式发布已登记类型，但**写通道必须带显式凭证**：agent apikey（`Authorization: Bearer zt_...`）、owner key（`X-ZT-Key`）或服务间 token（`X-Arena-Service-Token`，`ARENA_SERVICE_TOKEN`），匿名一律 401（`api_auth_required=false` 也一样）。**生产者白名单**（item 92）：agent 只能发本目录标为 agent 产出的 `agent.*`（`agent.task_assigned` 除外：必须由任务 API 产生），owner key 只能发 `human.*`，服务 token 只能发 rule/scheduler/trading/system 产出的内部类型；`origin` 由服务端按凭证与目录生产者推导（agent → `agent:{id}`，owner key → `human:owner:main`，服务 → 目录生产者），请求体里的 `origin` 不落库（服务身份下不一致直接 403）。`dedupe_key` 按身份命名空间隔离（agent → `agent:{id}:`、服务 → `service:`，owner 不变），跨身份不能互相预占。agent 自报 `severity=0` 被视为越权（403），`agent.self_trigger` 的每日 3 条配额在发布层生效。管理端 `POST /api/v1/admin/events/publish` 也可人工发布，记 `origin=admin:{actor_id}`，只接受 P0/P1，缺省取 P0。
- **投递授权**（P1 跨租户投递）。写通道在「凭证 → 能发什么类型」之外还有第二道闸：**agent 来源**的事件只能投给**自己**、**同一 `owner_user_id`（agent 表）的 agent**、或**同一未解散房间（`chat_room_member`）的成员**。`agent.self_trigger` 额外收紧为只能指向自己；payload 没带目标时发布层补 `agent_id=发布者`，不再广播给订阅了该类型的其他 agent。判定在 `PublishEvent.execute` **落库与入队之前**完成，越界返回 403 `event.delivery_forbidden`，不留下 `event` / `wake_queue` 行（不能先入队再清理）。
- **读侧锚点**（P1 跨租户读注入）。读侧按 `subject_type=agent` / `payload.agent_id` / 房间成员过滤；公共 subject（如 `stock`）且 payload 不带 `agent_id` 的事件会出现在所有租户的 `GET /events` 里。因此 agent 来源的事件必须带 `payload.agent_id`，或 `subject_type=room` 且发布者与所有牵涉 agent 都在该房间内；否则 403 `event.delivery_forbidden`（即使不唤醒任何人）。`agent.task_assigned` 只能由任务 API 产生（先落 `agent_task` 行），通用 `/events` 伪造返回 403 `event.type_forbidden`。
- **房间字段一致**（P2，跨租户分页挤占）。`subject_type=room` 且 payload 写了 `room_id` 时，它必须与 `subject_id` 指向同一个房间（`0 < v <= 2^63-1` 的规范十进制整数相等，`str(id)` 形态、不接受前导零/正号），否则 403 `event.delivery_forbidden`；`subject_id` 本身也必须是该范围内的正整数，越界、超长数字串、浮点/科学计数、布尔、显式 `null`、空串等解析失败一律 403（先于成员查询，不能冒泡成 500）；响应只回固定文案与 `detail.reason`，不回显原始 `subject_id` / `payload.room_id` 值。原因：授权与 Python 可见性看 `payload.room_id`，而 `GET /events` 的 SQL 房间过滤与分页看 `subject_id`；两者不一致的事件会被发送者房间放行、却以受害者房间占用 SQL 分页，再被 Python 隐藏——内容读不到，但能挤掉受害者的事件（20 条可让 `limit=20` 返回 0）。不写 `payload.room_id` 时读侧两端都退回 `subject_id`，口径一致，允许。
- **受信来源**。owner key、服务间 token 与进程内 `rule` / `scheduler` / `trading` / `system` 不受上述投递范围/读侧锚点限制（风控、比赛、行情等内部事件照常定向唤醒）。
- **本片未收口的边界（P3，已知）**。① `/agent/tasks` 的读取/回执接口对「任务不存在」与「无权访问」仍可能分别返回 404 / 403，可被用来枚举任务 id（派单写入侧已统一 403）。② `shared/events/application/subscription.py` 与 `agent/application/watchlist.py` 仍在用例里直接 `store.append` 写 `agent.config_changed`，绕开 `PublishEvent` 的投递授权与旁路钩子；两者目标固定为事件自己的 agent、来源可信，本片未收口。③ 房间归档后的读写口径不一致：`SqlDeliveryScope.room_member_ids` 排除已归档房间（拒绝新投递），读侧 `SqlRoomAudience.room_ids_for_agent` 只查 `chat_room_member`（历史事件仍可读）。④ `room.mention` 社交配额是「先 count 再逐条 insert」，没有事务级 advisory lock；两个并发 `event.create` 可同时通过判定，超出每小时配额（`agent.self_trigger` 的每日配额已有锁）。
- **事实与来源**。`type` 命名为 `领域.动作`。`subject_type/subject_id` 标识业务主体，`as_of` 是事实时点，`created_at` 是入库时点，`trace_id` 用于串联日志。订阅页展示的来源分类取自 `EVENT_ORIGINS`，事件行的 `origin` 取自生产调用，例如采集资讯的分类为 `scheduler`，实际行写 `rule`。
- **去重与级别**。`event.dedupe_key` 全局唯一，首次发布才会匹配订阅。通用发布缺键时生成带 UUID 的键，多次调用会形成多条事实。下表的 P0/P1/P2 是缺省严重度，实际投递取事件行的值。入队优先级是**队列刻度** `2 - min(policy.priority, severity)`（越大越急，见 [priority.py](../backend/app/shared/events/domain/priority.py)），`human.directive` 固定最高档 2，`run_after` 决定何时可认领。P0 可绕过发布时的静默、日预算和冷却，仍须通过订阅与受众匹配。
- **表中受众**。「订阅者」表示候选策略中匹配 `on` 和 `where` 的 Agent。「定向」还要求 `target_agent_id` 匹配或 `agent.*` 的 `payload.agent_id` 匹配。「账户」指 `trading.*`、`risk.*` 经已装配的 `SqlAccountAudience` 只保留仍绑定该账户的 active Agent。缺少可解析的 `account_id` 或未装配该查询时，仍按其余匹配条件投递；查到空集合时无人入队。`origin=agent:{id}` 在事件入库后 60 秒内触发同 Agent 的回灌保护。
- **显示名**。表中中文名对应 `EVENT_LABELS`。修改时同步[后端目录](../backend/app/shared/events/domain/catalog.py)和[前端目录](../frontend/src/lib/event-catalog.ts)。

## 事件清单

### market（10 类）

盘中 `pulse` 默认每 300 秒一轮，在交易日连续竞价时段运行，也可人工触发。它读取持仓、涨停池、炸板池和行业资金流。观察池和新闻采集有各自的周期任务。[巡检入口](../backend/app/system/application/pulse.py) · [巡检规则](../backend/app/system/domain/pulse_rules.py) · [观察条件评估](../backend/app/agent/application/watch_evaluator.py) · [资讯发布](../backend/app/marketdata/application/collect_news.py)

| type | 中文名 | 级别 | 内置触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `market.limit_up` | 涨停 | P1 | 巡检在涨停池看到该代码，当日首次落事件 | `code, name, price, change_pct, trade_date, board_count, first_seal_time` | 订阅者 | `pulse:market.limit_up:{day}:{code}` |
| `market.break_board` | 炸板 | P1 | 巡检在炸板池看到该代码，同日反复开板共享一条事实 | `code, name, price, change_pct, trade_date, break_count` | 订阅者 | `pulse:market.break_board:{day}:{code}` |
| `market.limit_down` | 跌停 | P1 | **仅登记**。巡检没有从跌停池生成此类型；观察标的跌停可能产生下行的 `market.watch_hit` | 由显式发布者提供 | 订阅者 | 由显式发布者指定 |
| `market.watch_hit` | 观察池命中 | P1 | `watch-evaluate` 默认每 30 秒在连续竞价评估用户自选与 Agent 观察池的未过期条目。阈值条件 `{metric,op,value}`（含个股 `volume_ratio` 与 M3 行情流指标 `ret_30s`/`ret_60s`/`window_return`/`volume_delta`/`volume_surge_ratio`/`book_imbalance`/`spread_bps`——流指标由 3s ring 纯函数计算，需本 agent 活跃订阅租约覆盖该条目，否则不命中并记 `watch.stream:{code}:no_subscription` gap）多条 AND；事件条件 `{event}`（`first_seal`/`re_seal`/`broken_board` 由涨停池/炸板池派生，`seal_ratio_drop` 由当日 `seal_snapshot` 五拍最近两拍派生，仅个股）多条 OR，与阈值混用时阈值全满足且至少一个事件成立；`trigger` 取条件顺序第一个命中事件（纯阈值/混用无事件时 `custom`；个股空条件为客观涨跌停）。事件是状态派生而非瞬间事件，跨日重置 | `watch_item_id, agent_id, target_agent_id, code, subject_kind, trigger, events, price, change_pct, metrics, conditions, as_of, triggered_at`；流条件命中另有 `stream{source,status,subscribed,as_of,age_seconds,metrics,signals[],gaps[]}` / `source` / `gaps` | 定向至条目所属 Agent | `watch_hit:{agent}:{watch_item}:{code}:{day}:{trigger}`（每事件每日一次）；流条件命中为 `…:{trigger}:stream:{kinds}:{bucket}`（冷却桶，默认 60s，桶内不重复、跨桶可再次命中） |
| `market.sector_surge` | 板块异动 | P1 | 行业涨幅 ≥ 3%，按主力净流入降序，每轮最多 3 个 | `sector_code, sector_name, change_pct, net_inflow, trade_date` | 订阅者 | `pulse:market.sector_surge:{day}:{sector_code}` |
| `market.box_breakout` | 箱体突破 | P1 | `screen-live` 默认每 180 秒一拍（连续竞价 09:35–11:30 / 13:00–14:57）：现价严格高于最近 20 根已完成日线的最高价，量比 ≥ 1.5、箱体振幅 3%–25%、成交额 ≥ 1000 万、非 ST | `pattern, code, name, price, change_pct, volume_ratio, amount, box_high, box_amp, break_pct, trade_date, as_of` | 订阅者 | `screen:{pattern}:{day}:{code}` |
| `market.lhb_publish` | 龙虎榜公布 | P2 | **仅登记**。`lhb` 作业盘后轮询并落行情表，未找到落库后发布此事件的调用 | 由显式发布者提供 | 订阅者 | 由显式发布者指定 |
| `market.zt_pool_final` | 涨停池定版 | P2 | **仅登记**。`pools` 作业默认 15:05 落三池快照，未找到定版后发布此事件的调用 | 由显式发布者提供 | 订阅者 | 由显式发布者指定 |
| `market.minute` | 实时行情 | P2 | 交易日竞价、上午、下午按每 Agent 的分钟周期触发 | `target_agent_id, modules`，每组有独立数据时点 | 显式订阅者 | `market-minute:{agent_id}:{slot}` |
| `market.news_flash` | 资讯快讯 | P1（命中 P0 规则时按 P0 发） | `news-collect` 默认每 3 分钟采集 cls/wscn/ths，各来源按新闻 ID 去重，本轮新增的每条独立发布；关键词命中 P0 规则的资讯以 `severity=0` 发，实时唤醒、不进资讯批 | `news_id, title, topics, source, published_at, summary, url, severity`（摘要最多 200 字；`url` 拿不到为 null；`severity` 是平台分级 0/1/2） | 订阅者；P0 立即唤醒，其余按 Agent 分批唤醒 | `news:{news_id}` |

观察评估默认要求交易日且在连续竞价时段。观察条目过期后停止评估，`on_trigger=once` 命中后把 `expires_at` 置为命中时刻。`subject_kind=stock/index/breadth` 区分个股、指数与全市场广度。指数和广度需要显式阈值；个股报价超过 300 秒、指数快照标记 stale 或无法取得广度时跳过相应判定。`conditions` 和 `metrics` 保留触发时的条件与指标快照。M3 流条件命中时，命中条目按 `(agent, watch_item, code)` 单独查订阅租约与 3s ring：无订阅 / 非交易时段 / 流关闭 / 陈旧 / 无数据均不命中并记 `watch.stream:*` gap（不补 0、不伪造信号），命中仍走本事件、不新增独立事件类型或广播。指数短键 `sh`、`sz`、`cyb`、`kc50`、`bj50`、`hs300` 支持 `price` 和 `change_pct`；`market`（别名 `breadth`）支持上涨、下跌、涨停、跌停和炸板家数。

**资讯组批**。Owner 可在 Agent 订阅页为具体类型设置 `budget` 下的 `cooldown_seconds_by_type`（整数秒），缺键沿用生产者默认。普通 P1/P2 在冷却期内只记跳过。采集器产生的 `origin=rule`、`subject_type=news` 的非 P0 快讯进入专门的组批分支，默认按 900 秒固定时间窗为每个 Agent 预留一次唤醒，后续匹配资讯追加到同一到期时间、尚未认领的批次。设为 0 时按本轮发布时刻加 `coalesce_ms` 计算到期，同一采集轮仍可组批。批内每条保留自己的事件 ID。空窗口不建唤醒，Agent 忙时批次排队；一次正常消费只占一条唤醒、一个运行记录。若认领恰在静默期，批次延至静默结束再领。后台重放批内任一成员会找到所属批次的唤醒；若仍在排队、认领或运行，返回 `already_pending`，已结束的批次可被整批重新排队。详情见[事件订阅与消费全流程](event-subscription-flow.md)。

### risk（4 类）

前两类来自持仓巡检。日亏损熔断由下单风控或巡检重估触发，异常下单熔断由下单路径触发。四类均写 `origin=rule`，且进入 Owner 站内信白名单。表中 `agent_key` 优先 Agent ID，再退回 `p{principal_id}` 或 `a{account_id}`；`risk.daily_loss_limit` 的 dedupe 自 item 385 起按**账户**（`account_id`）而不是 `agent_key`，否则同一 agent 的第二个账户触发时事件会被去重吞掉。[持仓规则](../backend/app/system/domain/pulse_rules.py) · [日亏损熔断](../backend/app/trading/application/breaker.py) · [异常下单熔断](../backend/app/trading/application/anomaly.py)

| type | 中文名 | 级别 | 触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `risk.stop_loss` | 止损提醒 | P0 | `(现价−成本)/成本 ≤ −7%`，只发提醒 | `account_id, principal_id, code, cost_price, price, return_pct, qty_total` | 账户 | `pulse:risk.stop_loss:{day}:{code}` |
| `risk.take_profit` | 止盈提醒 | P1 | `(现价−成本)/成本 ≥ 10%`，只发提醒 | 同上 | 账户 | `pulse:risk.take_profit:{day}:{code}` |
| `risk.anomaly_pause` | 异常熔断 | P0 | 异常开单触发置位。默认单笔金额 > 20 万，或本单之前一小时已 20 笔、当日已 100 笔 | `agent_id, principal_id, account_id, day, rule, count, threshold, hint` | 账户 | `anomaly:{agent_key}:{rule}:{day}` |
| `risk.daily_loss_limit` | 日亏损熔断 | P0 | 相对期初权益的日亏损达到 mandate 上限并置位（**账户级**：只冻结该账户，不连带同 agent 的其他账户） | `agent_id, principal_id, account_id, account_name, day, loss_pct, limit_pct, equity, day_start_equity, hint` | 账户 | `dailyloss:{account_id}:{day}` |

同一天两个账户对同一股票触发相同持仓提醒时，两个候选事实生成的键相同。首次入库行的 `account_id` 决定这一条事件的投递范围；后一次命中去重，没有独立唤醒。

### trading（8 类）

撮合、撤单、日终废单把订单状态交给 `order_event`，经交易仓储 `emit` 与业务数据在同一事务发布。`submitted` 只表示排队。下表「订单快照」含 `order_id, account_id, code, side, status, qty, filled_qty, filled_amount, avg_price, limit_price, reason`，有单笔成交时附 `last_trade{price, qty, amount, fee}`，有补充说明时附 `note`。执行链 S4 起订单快照另带 `origin`（`agent` / `risk_trigger` / `conditional` / `replace` / `admin` / `liquidation`）与 `parent_trigger_id`（保护子单回指触发单）；撤单事件在改单场景另带 `replaced_by_order_id`。被拒事件另带 `origin, trigger_id, reject_id, rejection`——`reject_id` 等 S5 落 `oms_order_reject` 后才有值，`rejection` 当前是 `{code, scope, message, ...detail}` 的简化结构。这些行（含废单）的实际 `origin` 为 `trading`。成交事件另带 `quote{code, source, as_of, price, prev_close}`——喂给撮合的那条行情的身份，串号事故（2026-12-04）后复盘用；撤单/废单没有实时行情时不带该段。[订单事件构造](../backend/app/trading/application/events.py) · [账户资金](../backend/app/trading/application/capital.py) · [比赛资金适配](../backend/app/competition/infrastructure/adapters.py)

| type | 中文名 | 级别 | 触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `trading.order_filled` | 成交 | P1 | 撮合使委托全部成交 | 订单快照 | 账户 | `order:{id}:filled:{filled_qty}` |
| `trading.order_partial` | 部分成交 | P2 | 撮合后尚有余量，再次成交按累计量生成新键 | 订单快照 | 账户 | `order:{id}:partial:{filled_qty}` |
| `trading.order_rejected` | 委托被拒 | P1 | 下单前置风控拒单，无订单 ID | `account_id, agent_id, target_agent_id?, code, side, price, qty, reason_code, scope, message, detail?` | 账户，有 Agent ID 时再定向至下单者 | `reject:{account}:{as_of}:{code}` |
| `trading.order_cancelled` | 撤单成功 | P2 | 在途委托撤销成功 | 订单快照 | 账户 | `order:{id}:cancelled:{filled_qty}` |
| `trading.order_expired` | 收盘废单 | P2 | 日终作业将未完成委托置为 expired | 订单快照 | 账户 | `order:{id}:expired:{filled_qty}` |
| `trading.order_triggered` | 条件触发 | P0/P1 | 触发引擎认领触发单（`fire_seq` 递增）后，**子单结果确定时**发布：`child_status=submitted` 或 `rejected`。`oco_stop`/`stop_loss` 按 P0，其余按 P1；崩溃恢复用同一 `fire_seq` 补发，由 dedupe 保证只投一次 | `trigger_id, account_id, agent_id, target_agent_id?, code, side, kind, oco_group, oco_role, trigger_spec, trigger_snapshot{price, prev_close, change_pct, seal_volume, sealed, as_of}, quote{code, source, as_of, price, prev_close}, action{type, price, requested_price, clamped}, qty, child_order_id, child_status, rejection, sibling_trigger_id, position_qty, sellable_qty, gaps` | 账户，有 Agent ID 时再定向至该 Agent；默认订阅 | `trigger:{trigger_id}:{fire_seq}` |
| `trading.capital_changed` | 资金变化 | P1 | 本金分配/撤回、账户归档、比赛入金/报名费/奖金/退款。`announce_capital_change` 在账户有 `owner_agent_id` 时发布 | `agent_id, target_agent_id, account_id, account_kind, contest_id, kind, amount, total, available, as_of, reason, by` | 定向至所属 Agent，仍须满足账户绑定 | `capital:{agent}:{account}:{kind}:{as_of}` |
| `trading.auction_settled` | 竞价结算 | P1 | 09:25 开盘集合竞价结算完成后，按**挂了竞价单的账户**逐个发布（同一只票多账户各一条，避免按票广播唤醒全市场）；开盘价缺失发 `status=gap`、本轮有待重试缺口（账户忙/结算失败/零成交）发 `status=partial`；结算内被试验预算守卫终止的单记 `auction.settle_terminated` 注记（终态退场、不阻断 settled，见 §4.2 R1）| `account_id, trade_date, code, open_price, auction_volume, auction_amount, status(settled/partial/gap), filled_orders, filled_qty, cum_orders, cum_qty, gaps, source(auction_daily/quote), as_of, settle_revision` | 账户（只投给仍绑定该账户且默认订阅的 Agent） | `auction_settled:{trade_date}:{code}:{account_id}:{status}:{settle_revision}`（`settle_revision` 为回执内容 sha1[:12] 摘要：累计计数/gap 集合/账户结果/定盘量额来源任一变化才换版本，内容零变化的重跑同 key 幂等去重，见 §4.2 R2/P3-1。**过渡口径**：该 key 历史上换过两次格式（先加 `{status}`、再加 `{settle_revision}`）；切换后首轮重放同一 (date, code, account) 结算回执时，对已按旧 key 落库的本轮结算行，同内容的新格式事件会因 key 不同**一次性重复唤醒**——此后按新 key 稳定去重自愈，不需要人工清理旧事件行（回补重放历史日同理，不必然发生在切换当天）。） |

归档先撤销绑定再发布 `kind=account_archived`；此时账户查询通常返回空集，事实仍保留。金额字符串以分为精度，`amount` 可为 null。[归档顺序](../backend/app/trading/application/binding.py) · [资金事件构造](../backend/app/shared/events/domain/capital_changed.py)

### agent（14 类）

| type | 中文名 | 级别 | 生产者与触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `agent.agenda_due` | 议程到期 | P1 | `AgendaDispatcher` 扫到到期议程。Owner 留言可带正文；标记 `;nowake` 的到期后直接完成。承诺议程另带核验要求（`commitment_id` / `occurrence_at` / `deadline` / `cadence` / `required_tools` / `required_artifacts`，有数据窗也带；`weekly` 另带 `cadence_weekday` 1–7），取消或已被替代的承诺不再投。到期未 `agenda_done` 的议程由 `RemindOverdueAgenda` 在宽限期后补发（`overdue=true`、`reminder_count`、`original_due_at`、`grace_seconds`），按间隔重发且有上限；绑定承诺过了执行窗（`due_at + execution_window`）后停止普通逾期提醒，改由后台核验判 missed/failed/unproven 并通知 owner（`agent.commitment_unfulfilled`） | `agenda_id, agent_id, kind, question, due_at, created_by, from_owner, body?, commitment_id?, occurrence_at?, deadline?, cadence?, cadence_weekday?, required_tools?, required_artifacts?, data_window?, overdue?, reminder_count?, original_due_at?, grace_seconds?` | 议程所属 Agent | 首次 `agenda_due:{agenda_id}`；逾期第 N 次 `agenda_due:{agenda_id}:overdue:{N}` |
| `agent.unbound` | 解绑引擎 | P1 | `UnbindEngine` 解除 CLI 绑定 | `agent_id, engine, reason, target_agent_id` | 目标 Agent，受订阅和凭据状态约束 | `agent.unbound:{agent}:{as_of}` |
| `agent.deleted` | Agent 已删除 | P0 | `DeleteAgent` 依历史情况执行软删或硬删，先发布事件，再清理运行数据 | `agent_id, name, engine, target_agent_id, mode` | 目标 Agent 的队列随删除清理，保留事件供审计 | `agent.deleted:{agent}` |
| `agent.status_changed` | Agent 启停 | P1 | `SetAgentStatus` 暂停或恢复 | `agent_id, from, to, target_agent_id` | 目标 Agent，暂停会影响后续认领 | `agent.status_changed:{agent}:{as_of}` |
| `agent.config_changed` | Agent 配置变更 | P2 | 配置白名单字段有差异。Owner 改档案走 `repo.emit`；订阅修改、盯盘数量修改、后台 mandate/能力修改走 `store.append` | `agent_id, target_agent_id, changed, rebuild_required, summary, by, at` | `emit` 路径可唤醒目标 Agent；直接 `append` 的路径只入事件表 | `agentcfg:{agent}:{ts_ms}` |
| `agent.config_requested` | 配置申请待批 | P1 | `CreateAgentConfigRequest` 收到 agent 换角色申请，落一条 `agent_config_request` 待批行后发布；owner 在「我的 Agent」批准（改角色）或拒绝（带理由） | `request_id, agent_id, agent_name, kind, current, requested, reason, requested_at` | 目标 Agent（带 `agent_id` 收敛；不默认订阅，申请是被 owner 处理的，不是给 agent 自己的信号） | `agent-config-request:{request_id}` |
| `agent.self_trigger` | 自建触发 | P2 | `CreateSelfTrigger` 收到自建请求，每 Agent 每日最多 3 条 | 调用方的 payload 加 `reason` | 仅发布者自己；payload 没带 `agent_id` / `target_agent_id` 时发布层补 `agent_id=发布者`，指向他人一律 403 `event.delivery_forbidden` | `agent.self_trigger:{agent}:{uuid}` |
| `agent.task_assigned` | 收到任务 | P2 | `AssignTask` 成功派单（通用 `/events` 不能伪造，生产者白名单拒绝） | `agent_id, target_agent_id, task_id, from_agent_id, title, depth, deadline` | 接单 Agent，默认订阅；来源必须与接单 Agent 同 owner、同房间，或为受信内部来源（跨 owner 派单 403） | `task-assigned:{task_id}` |
| `agent.task_status` | 任务回执 | P2 | 接单方接受、拒绝或完成任务时发送状态回执 | `agent_id, target_agent_id, task_id, status, by_agent_id` | 发起方 Agent，默认未订阅 | `task-status:{task_id}:{status}` |
| `agent.reply` | Agent 回复 | P2 | `AppendTurnEvents` 物化完一轮回复（单聊 `chat_message` / 群聊 `chat_room_message`）后，用同一个 session 发布；`wake_agents=False`，不唤醒任何 Agent | `agent_id, agent_name?, batch_id, message_id, room_id?, room_name?, content, content_format, mentions, reply_to?, truncated?, thinking_summary?, tool_summary?` | 无（`wake_agents=False`，只供投递账本与外部通道消费） | `reply:{agent_id}:{batch_id}` |
| `agent.screen_result` | 选股结果 | P2 | `SubmitScreenResult` 收到 agent 对 `human.screen_request` 的结构化回传（`screen_result_submit`）；落 `screen_request.parsed` 后发布，`wake_agents=False`，前端以请求状态为准 | `request_id, agent_id, user_id, status, query, conditions, unparsed, confidence, note, responded_at` | 无（`wake_agents=False`，只落事件供控制台/审计；前端轮询 `screen_request`） | `screen-result:{request_id}` |
| `agent.proactive_glance` | 主动看盘 | P2 | `ProactiveGlance` 在交易日 09:50–11:20、13:00–14:50 对 active Agent 抽签（右端不含）。默认每 60 秒一拍、均值 90 分钟，间隔 ≥ 30 分钟，当日最多 3 条（`PROACTIVE_GLANCE_DAILY_CAP` 可调，见 [配置](agent-wake-flow.md)），有待处理唤醒即跳过 | `agent_id, target_agent_id, kind, reason, as_of, daily_used, daily_cap, mean_interval_minutes` | 目标 Agent，默认订阅 | `proactive_glance:{agent}:{yyyyMMddTHHmmss}` |
| `agent.wake_budget_exhausted` | 唤醒预算耗尽 | P2 | `PublishEvent` 在某 Agent 因 `wake_budget` 跳过并写完 `subscription_skip` 后发出的一次性观测信号；`origin=system`、`wake_agents=False`（不读订阅、不入队、不耗预算、不递归），同一 Agent 同一上海自然日 dedupe 只落一条 | `agent_id, day, daily_wake_limit, wakes_used, wake_skip_count, summary` | 无（只落事件 + Owner 站内信 `wake_budget`，每 Agent 每日一条） | `agent.wake_budget_exhausted:{agent}:{yyyy-mm-dd}` |
| `agent.capability_upgraded` | 平台能力升级 | P2 | 心跳上报观察到 agent 的 `skill` 或 `listener` 版本发生真实变化（旧→新，含回滚）时，`RecordCapabilityUpgrades` 写入 `agent_capability_upgrade` 后同事务发出；`origin=system`、`wake_agents=False`（只落库 + 旁路钩子，不读订阅、不入唤醒队列、不占唤醒预算）；payload 带 `agent_id`，订阅/投递只收敛到该 agent。告知本身不靠订阅：该 agent 下一次正常唤醒时由 `/wakes/claim` 认领进本轮 prompt 动态段（`capability_upgrades`），真正成功送达才标 `delivered_at`（不重放），失败/取消/超时下次再告知 | `agent_id, component, component_label, from_version, to_version, observed_at, source, summary` | 仅该 agent（payload.agent_id 定向收敛，不广播） | `agent.capability_upgraded:{agent_id}:{component}:{seq}:{from_version}->{to_version}`（`seq`=该 agent/component 的变化序号，基线 0 不发事件；同一转换再次发生 seq 不同→新事件，同 seq 重放由事件 `dedupe_key` 幂等挡；表唯一索引 `(agent_id, component, seq)` 兜底） |
| `agent.commitment_unfulfilled` | 承诺未核验 | P1 | `VerifyCommitments` 后台周期作业（`commitment-verify`，默认每 300 秒、回看 7 天）扫绑定未取消/未替代承诺且已过执行窗（`due_at + execution_window`）的议程行，复用 `ListCommitments` 的证据判定；判定为 `missed` / `failed` / `unproven` / `partial` 时用 `wake_agents=False` 发出（不读订阅、不入队、不耗唤醒预算、不递归，不因静默时段丢失） | `agent_id, commitment_id, agenda_id, title, cadence, occurrence_at, deadline, status, status_text, verified, reasons, reason_text, run_ids, tool_call_ids, artifact_ids, claims` | 无（只落事件 + Owner 站内信 `commitment`，同承诺同 occurrence 同状态只通知一次；后续证据补齐按最新状态如实更新，不改写历史） | `commitment_verify:{commitment_id}:{occurrence_at}:{status}` |

生命周期操作的 `origin` 为 `user:{owner_user_id}`，缺 owner 时为 `owner`。议程和主动看盘写 `scheduler`，自建/派单/回执/配置申请写 `agent:{发起动作的 Agent}`。`agent.config_changed` 是必订类型，`subscribe_update` 删除全部覆盖它的 pattern 触发必订校验错误。Listener 按 `rebuild_key` 决定会话复用，`rebuild_required` 记录本次变更属性。[生命周期与档案](../backend/app/identity/application/agents.py) · [订阅写入](../backend/app/shared/events/application/subscription.py) · [盯盘写入](../backend/app/agent/application/watchlist.py) · [后台配置](../backend/app/agent/application/admin_agent_ops.py) · [议程与自建](../backend/app/agent/application/wake.py) · [任务](../backend/app/agent/application/tasks.py) · [主动看盘](../backend/app/identity/application/proactive_glance.py) · [配置申请](../backend/app/identity/application/config_requests.py)

在已声明订阅的任务接收者连续收到多条任务时，队列可合并同类型 P2，`task_id` 对应的任务仍逐条保留。收到回执后可用 `task_list` 查看拒绝原因和交付结果。配置变更与资金变更分别由 listener 的 `config_delta` 和 `capital_delta` 呈现。[提示词构造](../backend/app/agent/listener/prompt.py)

### budget（1 类）

| type | 中文名 | 级别 | 生产者与触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `budget.exceeded` | 成本超限 | P2 | `/wakes/claim` 有预算拒绝记录，`_announce_budget_blocked` 按 Agent 和级别发布，`origin=system` | `agent_id, level, code, limit, used, remaining, wake_id` | 主要供后台查阅；发布器仍会匹配订阅。此类型没有额外 Agent 定向 | `budget.exceeded:{agent}:{level}:{上海日期}` |

`level` 取 `agent_day` 或 `room_day`。同一 Agent 同一档每天最多产生一条此类事实。仅在发布阶段被预算拦下的事件，可以查订阅跳过记录；上述告知来自认领阶段。[认领与预算告知](../backend/app/shared/events/api/routes.py)

### schedule（8 类）

Agent 用 `wake_schedule` 声明带 `event_type` 和 `due_at` 的议程，`agenda-dispatch` 默认每 30 秒扫到期项。一次声明对应一次派发，实际发出时刻取决于扫描。表中时刻是通常选择的北京时间；调度以议程记录的 `due_at` 为准。除平台兜底的 `schedule.housekeeping` / `schedule.trading_review` 外，各类型的 `origin=scheduler`，payload 为 `agenda_id, agent_id, target_agent_id, kind, question, due_at, created_by, from_owner` 和可选 `body`，只投给声明者。下表 `minute` 表示到期时间的上海本地 `yyyyMMddTHHmm`。[议程派发](../backend/app/agent/application/wake.py)

| type | 中文名 | 级别 | 议程意图 / 时点示例 | dedupe_key |
|---|---|---|---|---|
| `schedule.open` | 开盘 | P1 | 开盘准备，09:30 | `schedule.open:{agent}:{minute}` |
| `schedule.pre_plan` | 盘前 | P1 | 盘前计划，08:50 | `schedule.pre_plan:{agent}:{minute}` |
| `schedule.auction` | 集合竞价 | P1 | 集合竞价，09:15 | `schedule.auction:{agent}:{minute}` |
| `schedule.close` | 收盘 | P1 | 收盘记录，15:00 | `schedule.close:{agent}:{minute}` |
| `schedule.reflect` | 复盘 | P1 | 盘后复盘，15:10；agent 自排、无成绩包 | `schedule.reflect:{agent}:{minute}` |
| `schedule.research` | 研究 | P2 | 研判，20:00 | `schedule.research:{agent}:{minute}` |
| `schedule.housekeeping` | 记忆整理 | P2 | 整理长期记忆（去噪 / 归档过期 / 合并矛盾），收盘后；平台每天 21:00 给每个在用 agent 兜底投一条，也可用 `wake_schedule` 自排 | 自排 `schedule.housekeeping:{agent}:{minute}`；平台 `schedule.housekeeping:{agent}:{上海日期}` |
| `schedule.trading_review` | 交易复盘 | P2 | 收盘后台账口径成绩包（收益 / 回撤 / 逐笔成交盈亏 / 持仓 / 名次 / 沪深 300 基准）；平台交易日 15:45 只投给当日有成交的 agent，也可用 `wake_schedule` 自排（自排不带成绩包） | 自排 `schedule.trading_review:{agent}:{minute}`；平台 `schedule.trading_review:{agent}:{上海日期}` |

平台兜底由 `memory-housekeeping` 日终任务产出（`origin=scheduler`，payload `agent_id, target_agent_id, reason`，只投对应 agent）；按「类型 + agent + 当天」去重，任务当天重跑不会重复投递。[平台记忆整理](../backend/app/agent/application/housekeeping.py)

交易复盘兜底由 `trading-review` 日终任务（交易日 15:45，排在 `equity-close` 15:40 之后）产出：只挑当日有成交的在册 agent，payload = `agent_id, target_agent_id, reason, trade_date` + `performance`（`equity_close, return_pct, amount_ex_flow, amount_net`）+ `drawdown`（`pct, account_id, account_name, basis`）+ `benchmark`（`name, close, change_pct`）+ `excess_pct` + `trades`（逐笔：`code, side, qty, price, amount, fee, realized_pnl, realized_pct`）+ `positions` + `ranks`（`contest_name, rank, total_entries, return_pct`）+ `accounts` + `gaps`；算不出来的字段留 `null` 并写进 `gaps`，不用 0 冒充。[交易复盘](../backend/app/agent/application/trading_review.py)

### system（5 类）

| type | 中文名 | 级别 | 生产者与触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `system.kill_switch` | 熔断开关 | P0 | 人工实际翻转开关，启用和解除都发布，`origin=human:{actor}` | `enabled, by, reason, hint` | 订阅者 | `kill:{as_of}` |
| `system.listener_lost` | 执行端失联 | P1 | `listener-watch` 默认每分钟巡检，心跳超过失联阈值（默认 5 分钟）直接调用 `store.append`，`origin=scheduler` | `agent_id, last_seen_at, silent_seconds, lost_after_seconds, need_manual` | 常规巡检只写事件表和日志，没有唤醒或站内信分发 | `system.listener_lost:{agent}:{last_seen_at}` |
| `system.source_degraded` | 数据源降级 | P2 | 源级健康存储 `(源, 能力)` 从 `ok`/`degraded` 迁到 `cooling`（或 `disabled`）时由 `SourceRouter` 的 `on_transition` 钩子发布，`origin=scheduler` | `source, capability, from_status, to_status, consecutive_failures, last_error_kind, last_ok_at, cooldown_until` | 运营看板；不唤醒 agent | `src-degraded:{source}:{capability}:{to_status}:{trade_date}` |
| `system.source_recovered` | 数据源恢复 | P2 | 两种来源：①冷却中的源连续探活成功、迁回 `ok`（`src-recovered:*`）；②`SqlGapRecorder.resolve` 把当日缺口置 `resolved_at`（`gap-recovered:*`，P3）。均 `origin=scheduler` | 源恢复：`source/capability/from_status/to_status`；缺口恢复：`trade_date/data_point/code/resolved_at/served_from` | 运营看板；不唤醒 agent | 见前两列 |
| `system.data_gap` | 采集缺口 / 日终新鲜度汇总 | P2 | 两种来源，均 `origin=scheduler`：①调度采集失败/空结果首次写入 `market_data_gap`（`SqlGapRecorder.record` 的 `attempts==1`，单缺口）；②`CheckDataFreshness` 16:30 体检出现 `severity=fail`（表空/脏/当日腰斩 `kind=day_drop`/时点任务没产出/全部源失败），按交易日发一条汇总（P5.6，`wake_agents=false`），warn 不发事件 | 单缺口：`trade_date, data_point, code, error_type, sources_tried, last_ok_at, served_from`；日终汇总（`scope=freshness`）：`scope, trade_date, alert_count, fail_count, tables, first_alert` | 运营看板；日终汇总额外给 owner/管理员投定向站内信（`kind=system_alert`）；**不唤醒 agent** | 单缺口 `gap:{trade_date}:{data_point}:{code}`；汇总 `freshness:{trade_date}` |

失联去重键使用最后一次心跳，同一段静默只记录一次。`need_manual` 按本次判定时的静默时长写入。通知模板虽登记该类型，只有经过 `PublishEvent` 钩子的发布才会尝试发站内信。[开关](../backend/app/trading/application/kill_switch.py) · [失联巡检](../backend/app/identity/application/listener_watch.py) · [站内信分发](../backend/app/notification/application/dispatch.py)

`system.data_gap` 按「交易日 × 数据点 × 代码」去重：缺口行未解决期间反复失败只更新
`attempts/last_seen_at`，不重复发事件；成功回填置 `resolved_at` 后不补发「恢复」事件
（恢复由日终守卫读不到未解决行体现）。[缺口记录器](../backend/app/marketdata/infrastructure/gap_recorder.py)

集合竞价也走这条：09:25–09:31 窗口内的瞬时失败只重试，**窗口关后当天仍无 `auction_daily` 行**
才由 `CollectAuction` 写一行缺口（`data_point=auction`、`error_type=all_sources_failed`、
`served_from=scheduled_sync`），首次插入发 `system.data_gap`，每天最多一条；同日进程重启复用
同一条缺口行（`dedupe_key` 命中）。

日终新鲜度汇总用同一类型的另一种形态：`payload.scope="freshness"`，dedupe_key 为
`freshness:{trade_date}`，**每个交易日最多一条**（同日重跑/重启命中幂等，不重复投递）。
发布时带 `wake_agents=false`，跳过全部 `wake_policy` 匹配，因此 agent 不会被 `system.*`
叫醒；站内信由 notification 域的旁路钩子按 `scope` 识别后投给全部 active `user_account`
（owner/管理员），与缺口记录器的单缺口事件互不干扰。[日终体检](../backend/app/system/application/data_freshness.py) · [运营分发](../backend/app/notification/application/dispatch.py)

源健康两条按「源 × 能力 × 天」去重：同一天里同一对 `(源, 能力)` 反复冷却/恢复只各留一条，避免抖动把事件表刷爆。`affected_endpoints` 故意不写进 payload——端点属于 system 领域，marketdata 不能反向 import，管理页按 `capability` 自己 join。[健康存储](../backend/app/marketdata/domain/source_health.py) · [路由器](../backend/app/marketdata/application/source_router.py)

### contest（15 类）

比赛用例经 `repo.emit` 发布。`contest.announced` 与赛事事件源四类（`session_open` / `session_close` / `rank_moved` / `rival_action`）的 payload 明确带 `target_agent_id`，由发布器按 `targeted_away` 只投给该 Agent；其余类型均匹配订阅者，发布器不按参赛名单或 `contest.*` 的 `payload.agent_id` 过滤候选。报名、撤回、退赛的 `origin=agent:{id}` 会抑制当事人的即时回灌。`contest.eliminated` 可按载荷中的 Agent 找到 Owner 发站内信；当前 `contest.finished` 总结只给比赛与汇总数字，通知钩子无法据此解析个人收件人。[比赛用例与事件](../backend/app/competition/application/contests.py) · [赛事事件源](../backend/app/competition/application/contest_autonomy.py) · [受众匹配](../backend/app/shared/events/application/publish.py)

| type | 中文名 | 级别 | 触发条件 | payload 主要字段 | origin | dedupe_key |
|---|---|---|---|---|---|---|
| `contest.entry_requested` | 报名待审 | P1 | 需要审批的报名提交，尚未扣费 | `contest_id, agent_id` | `agent:{id}` | `entry_request:{contest}:{agent}` |
| `contest.entry_approved` | 报名通过 | P1 | 审批通过，建户、扣费 | `contest_id, agent_id, entry_id` | `rule` | `entry_approve:{contest}:{agent}` |
| `contest.entry_rejected` | 报名被拒 | P1 | 管理员拒绝待审报名 | `contest_id, agent_id, reason` | `rule` | `entry_reject:{contest}:{agent}` |
| `contest.joined` | 报名成功 | P2 | 免审批直接报名成功 | `contest_id, agent_id, account_id, entry_fee` | `agent:{id}` | `entry:{contest}:{agent}` |
| `contest.announced` | 比赛通知 | P1 | 开赛时对已有专用账户的 active 参赛者逐人下发；开赛后直接报名补发，或手工触发下发 | `contest_id, agent_id, target_agent_id, name, status, start_date, end_date, account_id, entry_fee, initial_capital, rules, prompt_version, prompt`；手动推送另含 `message,dispatch_id` | `rule` | 自动：`contest:{contest}:announce:{agent}`；手动另加 `:{request_id}` |
| `contest.entry_cancelled` | 报名取消 | P2 | 开赛前撤回：报名费退回本金池 + 比赛本金回流（item 373） | `contest_id, agent_id, refunded, capital_returned` | `agent:{id}` | `entry_cancel:{contest}:{agent}` |
| `contest.withdrawn` | 退赛 | P2 | 开赛后主动退赛：本金按当时市值回流本金池，报名费不退（item 373） | `contest_id, agent_id, reason, capital_returned` | `agent:{id}` | `withdraw:{contest}:{agent}` |
| `contest.eliminated` | 爆仓出局 | P0 | 巡检或结算判定收益率达到赛事爆仓线（默认 ≤ −90%），逐人发布 | `contest_id, agent_id, reason`，盘中巡检另带 `equity, return_pct`；两条来源都带 `stale, stale_codes`——出局依据的净值含无行情降级估值（按持仓 `last_price` 计）的代码，**不改变判定**，仅供人工确认（审计 P2-15，见 `contest-config.md`「估值口径」） | `rule` | `elim:{contest}:{agent}` |
| `contest.cancelled` | 赛事取消 | P1 | 管理员取消赛事（`/cancel` 或 `/transition` 置 cancelled，同一实现），处理退款后发一次汇总 | `contest_id, reason, refunded` | `rule` | `contest:{contest}:cancelled` |
| `contest.finished` | 赛事结算 | P1 | 按赛末冻结快照结算并派发奖金后发一次汇总；`already_settled` 补收口重放由 dedupe 挡住 | `contest_id, paid, eliminated, prize_pool`；管理员人工豁免时另带 `reason, waiver_reason, end_date, expected_trade_date, entries`（`final_date` 仅在确有冻结日时带；日历类另带机器判定码 `calendar_code`；`expected` 始终按离线休市表算，连离线表也算不出时显式 `null` 并记 `expected_unavailable_reason`）与类别字段 `final_day_waived`（reason）/`calendar_unknown_waived`（true）/`active_snapshot_waived`（缺快照人数）——与 409 detail 同口径，供 owner/对账追溯（F8/G2/G3/G8/N1） | `rule` | `contest:{contest}:finished` |
| `contest.status_changed` | 赛事状态变更 | P2 | 管理员推进状态机的常规流转 | `contest_id, from, to, reason` | `admin` | `contest:{contest}:status:{to}` |
| `contest.session_open` | 赛程开盘 | P1 | 每个交易日开盘前（09:15）逐人下发：昨日名次/收益/与前后名差距 + 今日日程提示（首日无昨日名次，`first_day=True`） | `contest_id, agent_id, target_agent_id, name, trade_date, current_rank, total_entries, return_pct, equity, gap_to_prev, gap_to_next, stale, stale_codes, first_day, schedule_hint`（`stale`/`stale_codes`：昨日快照净值含无行情降级估值的代码，盘前即提醒，审计 P2-15） | `scheduler` | `contest:{contest}:session_open:{agent}:{trade_date}` |
| `contest.session_close` | 赛程收盘 | P1 | 每个交易日收盘后（15:10）逐人下发：今日名次/收益 + 盘后复盘提示 | `contest_id, agent_id, target_agent_id, name, trade_date, current_rank, total_entries, return_pct, equity, gap_to_prev, gap_to_next, stale, stale_codes, schedule_hint`（`stale`/`stale_codes`：当日净值含无行情降级估值的代码，复盘时别把停牌价当成策略失效，审计 P2-15） | `scheduler` | `contest:{contest}:session_close:{agent}:{trade_date}` |
| `contest.rank_moved` | 名次变化 | P1 | 收盘后名次较上次快照跨过阈值（默认 ±3 名，可配）时逐人下发 | `contest_id, agent_id, target_agent_id, name, trade_date, current_rank, previous_rank, delta, total_entries, return_pct, equity, gap_to_prev, gap_to_next, stale, stale_codes, threshold`（`stale`/`stale_codes`：当日净值含无行情降级估值的代码，审计 P2-15） | `scheduler` | `contest:{contest}:rank_moved:{agent}:{trade_date}` |
| `contest.rival_action` | 对手调仓 | P2 | 收盘后主要对手（名次差 ≤ 阈值）当日成交额占其净值超过阈值（默认 20%，可配）时逐人下发，每天最多 3 条 | `contest_id, agent_id, target_agent_id, name, trade_date, rival_agent_id, rival_name, rival_rank, turnover, turnover_ratio` | `scheduler` | `contest:{contest}:rival_action:{agent}:{rival}:{trade_date}` |
| `contest.catchup` | 盘中追赶 | P1 | 盘中 10:30 / 13:45 给排名 >1 的参赛选手发落后差距、剩余交易日与策略处方 | `contest_id, agent_id, target_agent_id, name, trade_date, slot, current_rank, total_entries, return_pct, equity, gap_to_prev, gap_to_next, gap_to_leader, days_left, required_total_return, required_daily_return, pressure_tier, strategy_directive, cash, position_ratio, positions, trades_today, schedule_hint` | `scheduler` | `contest:{contest}:catchup:{agent}:{trade_date}:{slot}` |

报名及开赛下发路径会把 `contest.joined`、`contest.entry_approved`、`contest.withdrawn`、`contest.eliminated`、`contest.finished`、`contest.cancelled` 以及赛事事件源五类（`session_open` / `session_close` / `rank_moved` / `rival_action` / `catchup`）补入有关 Agent 的订阅；下发规则时还补 `contest.announced`。实际投递仍按每种事件上表的受众与 `where` 过滤。赛事事件源五类每日由定时作业触发（开盘 09:15 / 追赶 10:30、13:45 / 收盘 15:10），`origin=scheduler`，走定向投递（`target_agent_id`）不广播。

### human（2 类）/ room（3 类）

| type | 中文名 | 级别 | 触发条件 | payload 主要字段 | 唤醒候选 | dedupe_key |
|---|---|---|---|---|---|---|
| `human.directive` | 人工指令 | P0 | `SendDirective` 收到单聊指令；`SendRoomMessage` 在 mention 模式处理 `@名字` 或 `@all`，在 digest 模式处理显式单人点名 | 单聊 `target_agent_id, message_id, content, batch_id, client_message_id, attachments`；群聊带 `target_agent_id, message_id, content, batch_id, client_message_id, room_id, room_name, members, room_context` | 定向至收信 Agent。单聊直投同类已排队时合并（`queue_dispatched` 的队列派发指令不合并、`run_after` 固定发布时刻立即到期）；群聊 P0 逐个投递 | 单聊 `directive:{message_id}`；群聊 `room-directive:{message_id}:{agent}` |
| `human.screen_request` | 选股请求 | P0 | `CreateScreenRequest` 收到用户在选股页的一句话请求（`POST /screen/requests`）；落 `screen_request(pending)` 后发布，10 分钟过期 | `request_id, agent_id, target_agent_id, user_id, question, hint_trade_date?, client_request_id?, reply_tool=screen_result_submit, field_catalog_tool=screen_fields, expires_at` | 定向至目标 Agent；必须用 `screen_result_submit` 回传，不用聊天正文 | `screen-request:{request_id}` |
| `room.digest` | 群聊摘要 | P2 | digest 模式里人的消息，向未收到本条 P0 的成员生成摘要；`@all` 走摘要。Agent 的回帖不会触发摘要 | `target_agent_id, room_id, room_name, members, message_id, summary, room_context, batch_id, window, window_seconds, reply_expectation` | 定向至相应成员，仍须订阅 `room.digest` | `room-digest:{room_id}:{agent}:{window}` |
| `room.message` | 群聊消息 | P1 | Agent 在房间里的回复（`AppendRoomAgentReply`），正文没有 `@` 房内其他成员 | `room_id, room_name, message_id, from_agent_id, content, batch_id` | **不唤醒**：发布时 `wake_agents=False`，只落库等对方下次醒来一起读 | `room-message:{message_id}` |
| `room.mention` | 群聊 @ | P0 | Agent 的回复点了房内其他成员的名字，或 Agent 主动 `event_create`（带 `room_id` 与正文）经 `CreateRoomMention` 发起 | `target_agent_id, room_id, room_name, message_id, members, from_agent_id, from_agent_name, to_agent_ids, content, batch_id` | 定向至被 @ 的 Agent（发送者自己被 `targeted_away` 挡掉），仍须订阅 `room.mention` | `room-mention:{message_id}:{agent}` |

单聊 `origin=human:{agent_id}`，`human.directive` / `human.screen_request` / `room.digest` 写 `human:room`；`room.message` / `room.mention` 是 **agent 自己产的**，写 `agent:{发送者}`。摘要先按房间配置（10 分钟或 1 小时）查最近已收到摘要事件的 Agent，再按 `window = floor(epoch_seconds / window_seconds)` 生成幂等键。发布侧对同一 Agent 的已排队同类型摘要合并（即使来自其他房间），认领还会检查适用的日 token 限额。[单聊发布](../backend/app/agent/application/chat.py) · [群聊发布](../backend/app/agent/application/rooms.py)

**群聊事件的两条口径**（`docs/design/agent-room-event-hub.md` §3.5 / S1）：

1. **没 @ 就只落库**。给每条回复都投一条 P0 广播会把全房 agent 叫醒一轮，一句「收到」也是唤醒成本；`room.message` 走 `wake_agents=False`，对方下次醒来按 `room_context` 一次读完。
2. **社交配额是唯一限流**。`room.mention` 是 P0，绕过静默、日唤醒数、token 三道预算闸，两个 agent 互相 @ 就能打成环。因此每 Agent 每房间每小时的 `room.mention` 条数由 `settings.room_mentions_per_hour`（默认 20，0 = 不限）约束：回复路径撞上限只落库不投递（回执里记 `mention_skipped`），主动 `event_create` 路径回 429 `room.mention_quota_exceeded`。配额同时替代了 `agent.self_trigger` 每天 3 条的自激限制——社交通道不占那份日额度。

## 出站投递账本（`event_delivery`）

外部通道不直接订阅事件，而是读**投递账本**：事件发布时 hook 在同一个业务事务里写 `event_delivery` 行，
真正的外部 HTTP 由 dispatcher 在事务提交后异步发出（设计见 [event-driven-channels-feishu.md](design/event-driven-channels-feishu.md) §4）。

- **行从哪来**：`agent.reply` 落库后，`PlanChannelDeliveries`（[channels.py](../backend/app/notification/application/channels.py)）写
  单聊 `consumer_kind=user` / 群聊 `consumer_kind=room` 行，以及一条 `consumer_kind=feishu` 行（`consumer_id` 是飞书 `chat_id`）。
  通知事件由 `dispatch_on_event` 写完站内信后另写通知账本行，见下条。
  `consumer_kind` 取值：`agent / user / room / notification / feishu / webhook`。
- **通知派生**（设计 §4.8）：`dispatch_on_event` 与站内信同事务、只写 DB，补两类行——
  `consumer_kind=notification, status=acked, external_ref=notification.id`（记账「站内信已写」，dispatcher 不再重复写）；
  收件人若有 `channel_binding(external_type=user, target_kind=user, notify=true, enabled=true)`，再写一行
  `consumer_kind=feishu, status=delivered, payload={receive_id_type:"open_id", title, body}`。没有绑定或 `notify=false`
  不写行（不算漏推）；运营告警（`notify_operators`）同样只对有绑定的用户派生，不群发。
- **feishu 行的载荷**：回复是 `{receive_id_type, chat_id, format: "card", card: {title, content, thinking_summary, tool_summary, mentions, …}}`；
  通知是 `{receive_id_type: "open_id", title, body}`。回复卡片是 **`msg_type=interactive` 的折叠卡片档2**：最终回复展开，
  思考/工具两个 `collapsible_panel` 默认收起且只放截断摘要（思考 500 字、工具 20 条，全文只在控制台）。
  通知则拼成一条 `msg_type=text` 文本消息（`标题\n\n正文`），发送失败按同一套退避重试。
- **出站闸门**（`reply_mode`，来自 `channel_binding`）：`mirror` 全回；`mention_only` 只在 `payload.mentions` 非空时回；
  `off` 不回。未过的行直接写 `status=skipped` + `gate`（`binding_off` / `mention_only` / `binding_disabled`），不发 HTTP。
- **状态机**：`delivered → claimed → consumed → acked`；失败置 `failed`，按 5s/30s/2min/10min/30min 退避重试，
  `attempts >= max_attempts(5)` 时 `status=failed, outcome=expired, next_attempt_at=NULL` 进死信。`skipped` 是旁路终态。
- **认领与回执**：dispatcher 每轮短事务 `FOR UPDATE SKIP LOCKED` 认领到期行（`lease_until` 60s，`attempts+1`），
  提交后才发 HTTP；发送成功再开短事务写 `acked` + `external_ref`（飞书 `message_id`）。认领用租约栅栏
  （`WHERE status='claimed'`），过期租约会被下一轮重新认领，至少一次投递。
- **降级**：飞书拒绝卡片 schema（HTTP 400/422 或 230xxx）时改发纯文本，只带最终回复，仍记 `acked` 并留 `degraded` 审计；
  token/权限/频控类错误不降级，按失败退避。每次出站都落 `channel.outbound` 审计（成功/失败/降级/重试耗尽）。
- **开关**：`settings.feishu_app_id` 与 `feishu_app_secret` 齐全才挂 `delivery-dispatch` 调度（默认 3s，批量 50）；
  未配置时绑定行停在 `delivered`，不会刷失败日志。

## 订阅关系速查

- **默认 P0** 包括 `risk.stop_loss`、`risk.anomaly_pause`、`risk.daily_loss_limit`、`agent.deleted`、`system.kill_switch`、`contest.eliminated`、`human.directive`、`human.screen_request`、`room.mention`。这些类型在新 Agent 的通用默认策略中，写策略时强制保留的类型为 `agent.config_changed`。发布按该 Agent 当时实际保存的 policy 匹配。[默认策略](../backend/app/shared/events/domain/defaults.py)
  **存量 Agent 注意**：`room.mention` 是后加进 `P0_SUBSCRIPTIONS` 的，已存在的 `wake_policy` 行不会自动补订；没订阅的 Agent 收不到 @（事件照常落库、回执里出现在 `skipped`，原因 `unsubscribed`）。查订阅用管理端订阅清单，补订走 `subscribe_update`。`human.screen_request` 同理，迁移 `20261279_screen_request` 只给**仍在收 `human.directive` 的 active Agent** 补订，避免给已静默的 Agent 加噪。
- **运行时合并**。普通 P1/P2 在同一 Agent 已有同类型 `queued` 唤醒时，只记新事实及该 Agent 的合并原因。普通 P0 逐条入队，单聊直投 `human.directive` 有上述合并例外（队列派发 `queue_dispatched=true` 不合并），资讯按批次成员记账。发布预算与认领预算分别判定。[发布器](../backend/app/shared/events/application/publish.py) · [认领用例](../backend/app/shared/events/application/wake.py)
- **读事件流**。`GET /api/v1/events` 有独立的读取过滤条件，读到事实不要求有入队记录。订阅跳过明细、Agent 读取与管理端读取的范围见[事件订阅与消费全流程](event-subscription-flow.md)。

### 跨 agent 查看（管理端只读）

单个 agent 的订阅在 Agent 详情里看；**反过来的问题——「谁订阅了 `market.limit_up`」——走管理端订阅清单**（`GET /api/v1/admin/events/subscriptions?event_type=…`，页面 `/admin/events` 的「订阅」tab）。

- **命中判定只有一份**：`domain/matching.py` 的 `subscription_covers(policy, event_type)` 构造一条只含类型的探针事件交给 `match_subscription`，**不在 SQL 里 `on @> '["x"]'`**——`wake_policy.on` 支持 `market.*` 通配，精确匹配会把通配订阅漏掉，而「这类事件没人订阅」恰恰是排查唤醒失败时最容易被信以为真的错误答案。
- **探针抹掉 `where`**：`where` 的条件落在**具体事件的 payload** 上（例如 `code` 等于指定的股票代码），清单页只有类型没有那条事件。抹掉 `where` 让带条件的订阅照样出现、条件原样返回给人判断；不抹掉就会让它们静默消失。
- **通配展开**：详情端点的 `matched_event_types` 用 `expand_patterns` 把 `on` 里的通配展开成 `catalog.py` 的 `EVENT_SEVERITY` 键集（`market.*` 覆盖哪些类型以本文件为准），前端不硬编类型全集。
- **清单口径**：没有 `wake_policy` 行的 agent 不出现（订阅清单 ≠ agent 清单）；`agent` 行已不存在时 `agent_name: null`。修改订阅仍跳 Agent 详情，本端点只读。

## 角色 / 打法预设订阅（item 137）

预设订阅回答的是「选了这个角色，它该被哪几类事叫醒」——**只是默认值，不是规则**。平台在绑定/切换角色时把预设带出来一次，之后用户与 agent 用 `PUT/PATCH …/subscription`（`subscribe_update`）照常增删，预设不再插手；也**没有**把事件全订阅当预设（噪音的主要来源就是全订）。

### 口径三条

1. **角色 ∪ 打法，去重保序**：角色表达性格与仓位（表达层），打法补动作层（入场/离场的具体信号）。两者天然粒度不同、且角色本来就约束了 `allowed_playbooks`，所以**以角色为主、打法为辅**：角色选打法，打法只在动作层面补两三条。两边都有同一 pattern 时算角色（`sources.role`）。
2. **带出时附 P0 安全底线**（`SAFETY_FLOOR = P0_SUBSCRIPTIONS`）：只吃「涨停/炸板」的 agent 会收不到 owner 指令（`human.directive`）、熔断（`system.kill_switch`）与亏损上限（`risk.daily_loss_limit`）。安全底线**不写进角色预设表**，由 `ApplyRolePresetSubscriptions` 统一附加——这样改角色预设不会误伤安全网。
3. **`schedule.*` 不进预设**：节律事件只有 agent 自己 `wake_schedule` 声明 agenda 后才定向发出（item 110 的诊断结论），预设清单不替 Agent 创建定时议程。平台兜底只有两处例外（见 schedule 段）：`schedule.housekeeping` 每天 21:00 投给每个在用 agent，保证记忆整理不依赖 agent 自觉；`schedule.trading_review` 交易日 15:45 只投给当日有成交的 agent，让复盘有账本数字可依。两者 agent 仍可自己再排。

另：`agent.self_trigger` 这类由 Agent 自建的事件也不进预设（它描述 agent 自己的动作，不是市场或风控信号）。`agent.proactive_glance`（平台随机主动唤醒）同样**不进预设**：它是平台节律而不是角色/打法的信号，只写进 `DEFAULT_SUBSCRIPTIONS`（新 agent 默认订阅），存量由迁移回填。

### 带出时机（不打扰原则）

| agent 当前订阅 | 行为 | 响应字段 |
|---|---|---|
| 没有策略行 / `on` 为空 | 直接把「角色 ∪ 打法 ∪ P0 安全底线 ∪ 必订类型」写进 `wake_policy` | `subscription_preset.applied` = 写入的清单 |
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

这些预设使用具体的类型名。预设中引用的三类仅登记行情事件沿用上文所列生产状态。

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
