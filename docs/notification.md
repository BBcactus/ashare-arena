---
title: 通知通道
aliases: [Notification, 通知]
status: stable
updated: 2026-12-21
tags: [doc/spec, domain/system]
code_anchor: [backend/app/notification, backend/app/shared/events/application/publish.py, frontend/src/pages/NotificationsPage.tsx]
---

# 通知通道

一次止损可以同时产生两份记录。Agent 的唤醒记录使用 `wake_queue.agent_id`，用户的站内信使用 `notification.recipient_user_id`。事件发布时分别计算二者。用户把信标为已读，只会更新自己那份通知的 `read_at`。[事件订阅与消费全流程](event-subscription-flow.md)

## 一、事件的两个消费方向

```mermaid
flowchart TD
    E["PublishEvent 首次写入 event"] --> H["调用已注册的站内信钩子"]
    H --> T{"类型在通知白名单内？"}
    T -->|是| R{"可以找到 Agent 及其 Owner？"}
    R -->|是| I["写入 notification · channel=inbox"]
    I --> U["用户以自己的身份读取或标记已读"]
    T -->|否| P["继续按 wake_policy 为各 Agent 判定投递"]
    R -->|否| P
    I --> P
    P -->|入队| Q["wake_queue"]
    Q --> A["Listener 认领并执行，回报本轮结果"]
```

图中用户读取发生在事务提交之后。通知钩子在 Agent 策略匹配**之前**运行。即使没有一份策略匹配，已有收件人的白名单事件仍可产生站内信。反过来，普通市场事件可以唤醒订阅它的 Agent，Owner 的收件箱里不会因此出现行情消息。[发布用例](../backend/app/shared/events/application/publish.py) · [通知分发](../backend/app/notification/application/dispatch.py)

## 二、Agent 如何得知有唤醒

Listener 可以通过 `GET /api/v1/agent/events/stream` 接收 SSE 提示。服务端每 2 秒查询该 Agent 已到期的排队记录，最多取 5 条。当非空 ID 列表变化时发送这批唤醒的 ID、Agent ID、队列优先级和状态，空闲时约每 15 秒发心跳。连接断开后，队列仍可通过 `POST /api/v1/wakes/claim` 认领。读取事件事实则用 `GET /api/v1/events` 或 MCP 的 `event_list`。收到了 SSE、读到了原事件、成功认领是三个可分别验证的动作。[唤醒路由](../backend/app/shared/events/api/routes.py) · [认领与执行](agent-wake-flow.md)

## 三、交付与故障边界

事件使用 `dedupe_key` 去重。重复发布命中已有事件时会提前返回，通知钩子也只对首次写入运行。钩子用当前数据库会话的 SAVEPOINT 查收件人、渲染、写信。写信失败时回滚该保存点并记带异常的 warning，事件可以继续投递；如果发布所在的外层事务回滚，已写的站内信也随之撤销。通知表对非空键另有 `(recipient_user_id, dedupe_key)` 部分唯一索引，重复插入同一收件人的同一事实会被忽略。这里没有通知重试队列；定位写信失败可按日志中的事件 ID 查。[分发钩子](../backend/app/notification/application/dispatch.py) · [通知仓储](../backend/app/notification/infrastructure/repository.py)

## 四、严重度与通道

站内信继承事件的数值 `severity`（0、1、2 分别对应 P0、P1、P2）。未读统计按严重度分组；是否写信由第五节的类型与收件人决定。各级站内信均走 `inbox`，当前没有按时间窗合并 P2 站内信的步骤。

管理端列出 `inbox`、`webhook`、`email`、`sms` 四个通道。只有 `inbox.enabled=true`。其余通道的 `configured` 取决于对应配置键是否有值，启用状态仍为 false。Agent 唤醒 SSE 属于上一节的队列接口。[通道定义](../backend/app/notification/application/admin.py)

## 五、人侧通知（平台 → Owner）

`main.py` 导入 `dispatch` 时注册 `dispatch_on_event`。每次新事件只匹配以下具体类型，生产者和严重度见[事件目录](event-catalog.md)。

| 触发事件 | 站内信 `kind` | 用户看到的内容 |
|---|---|---|
| `risk.stop_loss`、`risk.take_profit`、`risk.daily_loss_limit` | `risk_alert` | 个股触线或账户日亏损触线。**item 385**：`risk.daily_loss_limit` 标题带账户（`[风控] <agent> · <账户名>（<account_id 前 8 位>…） 触发 日亏损熔断（risk.daily_loss_limit）`），亏损显示为负号（`-100.00%`，此前印成 `+100.00%`）；正文「处置」给自助解除入口（默认文案兜底，不依赖 payload 是否带 `hint`） |
| `risk.anomaly_pause` | `anomaly` | 异常下单规则、影响及处理提示 |
| `contest.eliminated` | `bust` | 参赛 Agent 的出局原因与权益（若载荷提供） |
| `contest.finished` | `contest` | 可解析到单个 Agent 时生成赛况通知 |
| `system.listener_lost` | `listener` | 模板含最后心跳、影响与处理提示。当前失联巡检直接写事件表，详见下文 |
| `system.data_gap`（`payload.scope="freshness"`） | `system_alert` | 日终新鲜度 fail 汇总（P5.6）：交易日、告警数 / fail 数、涉及表与任务、首条失败、处置入口；warn 只进看板不发信，同一交易日只发一条 |
| `agent.commitment_unfulfilled` | `commitment` | 承诺后台核验（item 622）：绑定承诺的议程过了执行窗（`due_at + execution_window`）仍判定 `missed` / `failed` / `unproven` / `partial` 时由 `VerifyCommitments` 发出的 owner 提醒（`origin=scheduler`、`wake_agents=False`，不唤醒 Agent、不耗唤醒预算、不因静默时段丢失）。标题 `[承诺核验] <agent_name> 承诺未核验通过：<title>`，正文列承诺 id、原定与截止时间、当前状态与原因、自称/声明，并说明后续证据补齐以 `commitment_list` / 承诺页最新状态为准（不改写历史）。按「承诺 + occurrence + 状态」去重，周期扫描/重启不刷屏 |
| `agent.wake_budget_exhausted` | `wake_budget` | 某 Agent 当日唤醒次数已达上限时的一次性观测信号（`PublishEvent` 发出，`wake_agents=False`，同一 Agent 每上海日一条）；标题 `[唤醒预算] <agent_name> 今日唤醒次数已用尽`，正文列日期 / 今日已唤醒 / 上限 / 今日因 `wake_budget` 跳过条数与摘要。原事件的 `subscription_skip(reason='wake_budget')` 与 `wake_skip_list` 不变，信号本身不再入队或耗预算 |

**收件人解析顺序**如下，找到 Agent 后只取其 `owner_user_id`。

1. 先取有效的 `payload.agent_id`。
2. 若主体为 `agent`，再取 `subject_id`。
3. 若有 `payload.account_id`，先查 `capital_account.owner_agent_id`，再查有效绑定中的一条（默认绑定优先）。
4. 任一环节最终无法确定 Agent 或其 Owner 时，跳过该站内信。

`system.data_gap` 的 `scope=freshness` 汇总事件**没有** agent/account 语义，因此不走上面的
解析链：收件人是全部 `status="active"` 的 `user_account`（平台 owner；管理端在后台通知页
能看全站），由 `notify_operators` 逐个写入，`dedupe_key` 直接复用 `freshness:{trade_date}`
做按收件人幂等。缺口记录器的单缺口事件（没有 `scope`）仍然只落缺口表与事件表，不发信。

**失联巡检的实际路径。** 定时作业 `listener-watch` 调用 `WatchListeners`，检测到失联时直接调用 `SqlEventStore.append` 并提交，按“Agent + 最后心跳”去重。巡检结果中的 `alerted` 统计本轮新写的事件数。这一路径跳过 `PublishEvent` 的通知钩子及唤醒分发，因此仅有失联事件和日志，Owner 收件箱中不会自动增加对应站内信。[巡检用例](../backend/app/identity/application/listener_watch.py) · [调度装配](../backend/app/main.py)

例如，持仓触发止损时可由账户找到 Owner；赛事结算产生的常规 `contest.finished` 以赛事为主体，只带赛事 ID、人数和奖池，走到收件人解析会跳过。被淘汰者另有带 `agent_id` 的 `contest.eliminated`，可给对应 Owner 写信。[收件人解析](../backend/app/notification/application/dispatch.py) · [账户反查](../backend/app/notification/infrastructure/repository.py) · [结算发布点](../backend/app/competition/application/contests.py)

用户以登录会话读取自己的收件箱，入口为顶栏铃铛和 `/notifications`。下表路径均相对 `/api/v1`。[用户路由](../backend/app/notification/api/routes.py) · [通知中心](../frontend/src/pages/NotificationsPage.tsx)

| 用户接口 | 结果 |
|---|---|
| `GET /my/notifications` | 按 ID 倒序分页，可筛未读和 `kind` |
| `GET /my/notifications/unread-count` | 未读总数及按严重度分组的数量 |
| `POST /my/notifications/{id}/read` | 标记自己的一条为已读；重复调用保留原 `read_at`，查不到或非本人均返回 404 |
| `POST /my/notifications/read-all` | 标记本人所有通知为已读，返回实际更新数 |

### 5.1 管理端

后台 `/admin/notifications` 使用管理身份。以下查询要求 `notification:notification:read`，发送测试消息要求 `notification:notification:write`。[管理路由](../backend/app/notification/api/admin_routes.py)

| 管理接口（相对 `/api/v1`） | 用途 |
|---|---|
| `GET /admin/notifications` | 全站分页检索，按收件人、类型、严重度、已读状态、通道、时间范围过滤 |
| `GET /admin/notifications/stats` | 总数、未读数以及按类型、严重度和通道分组的计数 |
| `GET /admin/notifications/channels` | 返回第四节四个通道的启用和配置状态 |
| `POST /admin/notifications/test` | 直接写 `kind=test` 的站内信；收件人省略时按管理员用户名反查用户账号，找不到返回 422；操作记入 `notification.test.send` 审计 |

测试信只验证通知表写入和用户侧读取。要核对某次业务分发，需用原事件的 `event_id` 关联站内信，并按白名单和 Owner 解析顺序检查。

## 六、通知模板

### 6.1 Agent 唤醒提示

Listener 在认领后把唤醒事件放入本轮会话的上下文。用户在收件箱里看到的标题与正文由下一节的通知模板生成。[Listener 提示词组装](../backend/app/agent/listener/prompt.py)

### 6.2 站内信文案与数据

后端 `render(kind, payload)` 生成 `title` 与 `body`。风控模板显示规则和触发值，爆仓模板显示权益和原因，赛况模板识别结算，异常和失联模板给出处理提示，唤醒预算模板显示 `day` / `wakes_used` / `daily_wake_limit` / `wake_skip_count` 与 `summary`（告知 Agent 已被限流、可查 `wake_skip_list`），承诺核验模板显示承诺标题/id、原定与截止时间、状态与原因，并注明「仅自称完成不算核验通过、后续证据补齐以最新状态为准」，测试信会显式说明用途。分发时还在 `payload` 中保存 `agent_id`、`agent_name`、`event_type`、`event_id`、`event_severity` 和 `severity_label`。这些字段可用于把用户看到的通知与来源事实对应起来。[模板实现](../backend/app/notification/infrastructure/templates.py)

## 七、排查缺字段或缺信

- 信已到达但字段显示「暂无」时，对照事件载荷。模板保留未知值，不把缺少的数值补成 0。未识别的模板类型会保留原始 JSON，并写入 `_unrendered=true`。
- 有事件而无信时，依次检查类型白名单、归属和 Owner、发布时的通知分发异常、接收用户筛选条件。Agent 的订阅开关、冷却和唤醒预算作用于另一条路径。
- 有信而 Agent 没有执行时，沿该 Agent 的订阅投递记录和唤醒状态继续查。[Agent 唤醒流程](agent-wake-flow.md)
