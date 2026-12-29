---
title: 事件驱动底座：通知 / 飞书接入与多通道输出（设计）
aliases: [event-driven-channels, 飞书接入, 通知事件化, 多通道输出, 通道绑定, event_delivery, 多IM单选, 折叠卡片]
status: draft
updated: 2026-12-03
tags: [domain/events, domain/notification, domain/agent, doc/design]
code_anchor: [backend/app/shared/events/application/publish.py, backend/app/shared/events/domain/models.py, backend/app/shared/events/domain/ports.py, backend/app/shared/events/infrastructure/models.py, backend/app/agent/application/turns.py, backend/app/agent/application/chat.py, backend/app/agent/application/rooms.py, backend/app/agent/api/routes.py, backend/app/agent/api/rooms_routes.py, backend/app/notification/application/dispatch.py, backend/app/notification/infrastructure/templates.py, backend/app/notification/domain/models.py, backend/app/main.py]
---

# 事件驱动底座：通知 / 飞书接入与多通道输出（设计）

## 0. 一句话与结论

**输入侧把飞书消息变成一条 `human.directive`（新 origin，不是新事件类型、不是新链路）；输出侧把 agent 回复变成一条 `agent.reply` 事件；再用 `event_delivery` 做「一条事件 × 每个非 agent 消费者」的持久化投递账本。通知、飞书、webhook 都只是这张账本上的 `consumer_kind`，共用现有 `publish → match_subscription → enqueue → 消费` 链路。**

三条落地判断：

1. **输入**：飞书回调适配器只做「验签 / 身份映射 / 去重 / 调现有用例」，最终仍走 `SendDirective`（单聊）或 `SendRoomMessage`（群聊），由它们落 `chat_message` / `chat_room_message` 并发 `human.directive`；`origin=feishu:{open_id}`。不改事件类型、不新建 Feishu 专用队列。
2. **输出**：`AppendTurnEvents` 在物化回复的同一事务里补发 `agent.reply`（`wake_agents=False`，绝不唤醒别的 agent）；投递规划 hook 为这条事件写 `event_delivery` 行（控制台行直接写终态 `acked`；当前激活 IM 至多一行 `delivered`，多 IM 单选激活见 §2.5 / §4.6）；`DataScheduler` 上的 dispatcher 异步消费飞书 / webhook。
3. **通知**：现有 `dispatch_on_event` 同事务写站内信的逻辑保留；它额外写一条 `consumer_kind=notification` 的已消费行，并按用户绑定派生 `feishu` 待投递行。站内信同步、外部推送异步，互不拖累。

本片只出设计，不改代码；文中的表结构、接口、行号是下一片实现的落点。

---

## 1. 现状

### 1.1 输入侧：三种入口，origin 已经分叉

| 来源 | 入口（file:line） | 落库 | 产生事件 | origin | 权限 |
|---|---|---|---|---|---|
| 控制台单聊 | `backend/app/agent/api/routes.py:855` `POST /chat/messages` → `SendDirective` `backend/app/agent/application/chat.py:168` | `chat_message(user)`，meta `origin=human:{agent_id}`（`chat.py:225`） | `human.directive`，dedupe `directive:{message.id}`（`chat.py:241-257`） | `human:{agent_id}` | FULL |
| 控制台群聊 | `backend/app/agent/api/rooms_routes.py:326` `POST /rooms/{room_id}/messages` → `SendRoomMessage` `backend/app/agent/application/rooms.py:604` | `chat_room_message(user)` | 每个 `@` 命中者一条 `human.directive`，dedupe `room-directive:{message.id}:{agent_id}`（`rooms.py:702-730`） | `human:room` | FULL |
| 控制台群聊（digest） | 同上，未 `@` 任何成员且房间为 digest 模式 | `chat_room_message(user)` | `room.digest`（P2，定向），dedupe `room-digest:{room.id}:{agent_id}:{window}`（`rooms.py:757-832`） | `human:room` | FULL |
| 平台 / 调度 / 行情 / 风控 | 各领域直接调 `PublishEvent.execute`（`backend/app/shared/events/application/publish.py:223`） | — | 各业务事件 | `rule` / `scheduler` / `trading` / `risk_trigger` / `system` / `admin:{id}` | HELD |
| agent 回帖 | `AppendTurnEvents` `backend/app/agent/application/turns.py:144` → `AppendRoomAgentReply` `backend/app/agent/application/rooms.py:891` | `chat_room_message(agent)` | 有 `@` → 逐人 `room.mention`（P0）；无 `@` → 一条 `room.message`（P1，`wake_agents=False`）（`rooms.py:1016-1037`） | `agent:{agent_id}` | HELD |
| 飞书 | **无** | — | — | — | — |

关键事实：

- `origin` 是 `event` 表的自由文本列（`backend/app/shared/events/infrastructure/models.py:24-52`），新增 origin 不需要迁移；但权限由前缀决定：`backend/app/shared/events/domain/models.py:80-86` 只把 `human:` / `owner` / `chat:` 判为 FULL，其余一律 HELD。**`feishu:` 现在会被判 HELD**，这是输入侧设计必须处理的一处。
- 单聊与群聊复用同一个事件类型，仅靠 payload 里有没有 `room_id` 区分；`origin` 分别记录「哪个 owner / 房间」。
- 控制台单聊和群聊的 `chat_message` / `chat_room_message` 写入是**同步完成**的，事件是写完之后的副作用；前端读的是数据库（`routes.py:977` 的 `/chat/stream` 每秒轮询，`routes.py:1772` 的 turn 回放），不是事件流。

### 1.2 输出侧：回复只物化一处，单聊完全不产事件

`AppendTurnEvents.execute`（`backend/app/agent/application/turns.py:144`）在 `done` 时决定回复落哪：

- 群聊 batch：先调 `_append_room_reply`（`turns.py:208-210` / `:323-350`），由 `AppendRoomAgentReply` 写 `chat_room_message(agent)` 并产 `room.mention` / `room.message`；返回值里只有 room message（`turns.py:211-222`）。
- 单聊 batch：只调 `ensure_chat_message(role=AGENT, meta={batch_id, streaming:false, done:true, ...})`（`turns.py:241-247`），**不产任何事件**。
- 空正文不物化（`turns.py:198-203`）。

结论：**一条 agent 回复只有一个写目标**（房间或单聊），控制台是「写入目标」而不是「事件消费者」。要让飞书同时拿到同一份回复，缺的不是再写一次库，而是缺「回复事实」和「按消费者 fan-out 的投递账本」。

已有的 `room.message` / `room.mention` 是**社交事实**（房间里的其他 agent 要不要被唤醒），不是**输出事实**（owner 的哪些通道要收到）。两者语义不同，不能直接拿 `room.mention` 当飞书推送源：一条回复 `@` 三个人会产生三条 `room.mention`，外部通道会重复推三次。

### 1.3 消费者：agent 一条路 + 一个进程内通知旁路

`PublishEvent.execute`（`backend/app/shared/events/application/publish.py:223`）的实际顺序：

```
store.append(event)                      # :249  append-only 事实
_run_hooks(store, event)                 # :269  进程内旁路，同一事务
if not wake_agents: commit; return       # :271-277
match_subscription → wake_queue          # :299  唯一的持久化消费队列
```

- **agent 消费者**：`wake_policy` 匹配 → `wake_queue` → listener claim → 本机 CLI 唤醒。这是唯一有持久化队列、有租约、有重试/死信的消费路径。
- **非 agent 消费者**：只有 `notification` 域注册的 `dispatch_on_event`（`backend/app/notification/application/dispatch.py:159`，注册在 `:183`）。它在发布事务内直接写 `notification` 行；白名单只有 7 类事件（`backend/app/notification/infrastructure/templates.py:27`）；写失败只 `warning`，没有重试队列（`dispatch.py:159-179` 用 `session.begin_nested()` 保护事件提交）。
- **没有** `event_delivery` 表或代码；它只存在于两份设计里：`docs/design/event-hub-layered-closed-loop.md` 的 P1 提案、`docs/design/agent-room-event-hub.md` §3.5 的五态回执。
- **没有**任何飞书 / Lark 代码；全仓库仅两处文档提及（`docs/design/agent-room-event-hub.md:502`、`docs/design/wake-cost-and-dynamic-prompt.md:320`）。

### 1.4 差距表

| 目标 | 现状 | 缺什么 |
|---|---|---|
| 飞书消息进入事件中心 | 无飞书代码 | 入站适配器 + 通道绑定 + 身份映射 + origin 权限 + 回调去重 |
| agent 回复「双推」 | 只物化一个目标；单聊不产事件 | `agent.reply` 事件 + `event_delivery` + dispatcher + 飞书 consumer |
| 非 agent 消费者可扩展 | 只有进程内通知 hook | 持久化投递账本 + consumer 注册表 + 重试/退避 |
| 通知可重试、可查失败原因 | 无重试，失败只记日志 | delivery 行 + attempts/last_error/external_ref |
| 「谁推给谁、为什么没推」可查 | 只有 `wake_queue` / `subscription_skip` | `event_delivery` 的 `consumer_kind/mode/gate/status` |
| 多通道失败隔离 | 控制台与飞书若串行会互相拖累 | 控制台同步物化、外部通道异步投递，各自记账 |

---

## 2. 底座架构：一切皆事件

### 2.1 一条链路

```
生产者                                   事件中枢（shared/events）                         消费者
─────────────────────────────────────────────────────────────────────────────────────────────────
控制台单聊 SendDirective ─┐
控制台群聊 SendRoomMessage ├─→ PublishEvent.execute ─→ event（append-only）
飞书入站适配器 ────────────┤        │
agent 回复 AppendTurnEvents ┘        ├─→ _run_hooks（同事务、只写 DB）
                                     │     ├─ notification：站内信 + notification 投递行
                                     │     └─ channel planner：按激活绑定写 event_delivery（至多一条 IM 行）
                                     │
                                     ├─→ match_subscription → wake_queue → agent listener（现有）
                                     │
                                     └─→ event_delivery（非 agent 消费者的持久化账本）
                                                ↑ claim / lease / retry
                                     DataScheduler 上的 delivery dispatcher
                                                ↓
                                     feishu handler / webhook handler（外部 I/O 只在这里）
```

这不是第二套总线：生产者仍然只调 `PublishEvent`，agent 消费者仍然只走 `wake_queue`，非 agent 消费者共用一个 `event_delivery`。飞书没有自己的队列、重试器或状态机。

### 2.2 角色与现有扩展点

| 角色 | 现有扩展点（file:line） | 本设计怎么用 |
|---|---|---|
| 生产者 | `NewEvent` / `PublishEvent.execute`（`publish.py:223`） | 飞书入站、agent 回复都复用，不新增 publish 入口 |
| 同步消费者 | `register_event_hook`（`publish.py:106-115`），在 `publish.py:269` 调用 | 站内信、投递规划（只写 DB，不做外部 I/O） |
| agent 消费者 | `wake_policy` / `wake_queue`（`publish.py:299` 起） | 不动；`agent.reply` 用 `wake_agents=False` 绕开 |
| 非 agent 消费者 | **新增** `event_delivery` + `register_delivery_handler` | feishu / webhook / 未来 email、sms |
| 调度 | `DataScheduler.add_interval_job`（`backend/app/main.py:339-344`），`app.state.scheduler`（`main.py:494`） | 加一个 `delivery-dispatch` interval job，复用冷却/防重入/task_run |
| 存储端口 | `EventStorePort`（`backend/app/shared/events/domain/ports.py:59`） | 加 `add_deliveries` / `claim_deliveries` / `finish_delivery` |
| 通知 | `dispatch_on_event`（`dispatch.py:159`） | 保留，补写 `notification` 行与 `feishu` 待投递行 |

### 2.3 事务边界（这条设计最重要的约束）

| 动作 | 在哪 | 为什么 |
|---|---|---|
| 事件 append、站内信、`event_delivery` 规划 | 发布事务内 | 事件与「该投给谁」必须同生共死；否则事件有了、投递丢了 |
| 控制台 `chat_message` / `chat_room_message` 物化 | 发布事务内（现有） | 控制台是同步体验，不能等 dispatcher |
| 飞书发送、webhook POST | 提交之后、dispatcher 内 | 外部 5xx / 超时不能占着数据库事务，也不能回滚事件 |
| 飞书回调验签、身份解析 | 入站请求内 | 只做校验和用例调用，不直接写 chat 表 |

因此：**hook 里绝不发 HTTP；dispatcher 里绝不改业务表**（只改 `event_delivery` 自己的状态）。

### 2.4 反模式（明确不做）

1. **不做「飞书 → agent」直连 webhook**：绕过事件中心就没有审计、重放、多消费者、预算与权限。
2. **不在飞书适配器里写 `chat_message` 或调 LLM**：适配器只做传输、验签、身份映射，业务仍走 `SendDirective` / `SendRoomMessage`。
3. **不新建消息总线 / 第二套重试队列**：复用 `event` + `event_delivery` + `DataScheduler`。
4. **不让外部 payload 指定 `agent_id` / `room_id`**：只从绑定表解析，防止越权把消息投给别人的 agent。
5. **不在事件 hook 里做外部 HTTP**：hook 只写 DB，失败只影响旁路 savepoint。
6. **不为飞书复制一套「通知」**：飞书只是 `notification` 与 `agent.reply` 的一个 consumer。

### 2.5 三条设计决策（owner 2026-12-03 拍板）

这三条先于实现细节，§4 的投递规划、绑定模型与展示都必须服从：

1. **多 IM 单选激活**：渠道可以配置多个（`feishu`，未来 `wecom` / `dingtalk`），但同一个 agent（或 room）**同一时刻只能开启一个出站 IM**，不允许同时开多个；开新 IM = 自动关闭旧的。选择飞书，就只在飞书对话。这是「单选激活」，不是「全 fan-out」。
2. **零 session 迁移**：记忆跟 agent 走（agent 工作目录 + 服务端存储），平台自己负责 session 的自动切换；**换 IM 只换收发通道**，人格 / 记忆 / 上下文连续，不存在「导入会话 / 迁移历史」这一步。这一点与其他产品「以 session 为主、多 IM 各自隔离」正相反——我们不需要 session 管理，因为记忆不跟 session 走。
3. **双推 = 控制台 + 当前开启的 IM**：一条回复同时到控制台和当前激活的 IM；控制台始终有，IM 至多一个。不是「绑了几个通道就推几份」。

---

## 3. 输入侧：飞书消息 → 事件

### 3.1 事件类型：复用 `human.directive`，新增 origin

**结论：同事件类型，新 origin。** 不新增 `feishu.message`。

理由：

- 语义相同：都是「一个人对某个 agent 说了一句话」，只是传输通道不同。飞书不是新业务动作。
- 复用现成的 P0 / 最高队列档（`publish.py:417` 对 `human.directive` 固定 `MAX_WAKE_PRIORITY`）、回灌保护、预算、静默、订阅匹配与审计。
- agent 不需要为飞书新增订阅；`wake_policy` 一条都不用改。
- `origin` 与 `type` 正交：`type` 回答「发生了什么」，`origin` 回答「从哪来、什么权限」。这正是现有 `origin` 列的用途。

什么时候才该新增事件类型：飞书卡片回调、机器人命令、已读回执、消息编辑/撤回等**不是 human 指令**的交互。那时新增 `human.command` / `channel.receipt` 等类型，不把 `human.directive` 撑成万能类型。

单聊事件的字段落点（由现有 `SendDirective` 产生，适配器只补 metadata）：

| 字段 | 值 |
|---|---|
| `type` | `human.directive` |
| `severity` | P0（`catalog.py` 默认） |
| `subject_type` / `subject_id` | `agent` / 目标 agent UUID |
| `origin` | `feishu:{open_id}`（**新增**） |
| `dedupe_key` | `directive:{chat_message.id}`（现有） |
| `payload` | `target_agent_id` / `message_id` / `content` / `batch_id` / `client_message_id` / `attachments`（现有）+ `channel="feishu"` / `external={chat_id, message_id, open_id, chat_type, thread_id?}`（新增） |

群聊事件同理，`dedupe_key=room-directive:{message.id}:{agent_id}`，payload 带 `room_id` / `room_name` / `room_context` / `members`（`rooms.py:702-730`）。

实现边界：`SendDirective` 与 `SendRoomMessage` 各加两个**可选**参数：`origin`（默认 `None`，保持现有 `human:{agent_id}` / `human:room`；同时写进 `chat_message.meta.origin` 与事件 `origin`）和 `event_meta`（默认 `None`，合并进 payload 的 `channel` / `external` 键）；`SendRoomMessage` 另加 `target_agent_ids`。默认值保持现有行为，只有飞书适配器会显式传入。事件类型、dedupe 规则、其余 payload 键都不动，避免控制台与飞书出现两套口径。

### 3.2 入站链路（五步，全部在 `notification/api/channel_routes.py` 适配器内）

```
POST /api/v1/channels/feishu/events
  1. 验签 / 解密 / url_verification challenge
  2. 解析 im.message.receive_v1；丢 bot/自己/非文本
  3. 幂等：client_message_id = feishu:{message_id}
  4. 解析绑定：chat_id + open_id → channel_binding / channel_identity
  5. 调现有用例：
       p2p  → SendDirective(agent_id, content, client_message_id=..., origin="feishu:{open_id}")
       group→ SendRoomMessage(room_id, owner_user_id, user_id, content,
                              client_message_id=..., target_agent_ids=[...], origin=...)
  6. audit(channel.inbound) + commit
```

逐步说明：

1. **验签 / 解密**：飞书回调带 `X-Lark-Signature`、`X-Lark-Request-Timestamp`、`X-Lark-Request-Nonce`；用 app secret 校验，时间戳偏差超过 5 分钟拒绝。开启 Encrypt Key 时先解密 `encrypt` 字段。`type=url_verification` 直接回 `challenge`，不落库、不发事件。密钥全部走环境变量（`FEISHU_APP_ID` / `FEISHU_APP_SECRET` / `FEISHU_VERIFICATION_TOKEN` / `FEISHU_ENCRYPT_KEY`），不进数据库、不进日志。
2. **只处理 `im.message.receive_v1`**：`sender.sender_type=app` 或 `open_id` 等于本应用 bot 的消息直接丢弃，防止「agent 回复 → 飞书 → 再入站 → 再回复」的回环。Phase 1 只支持 `msg_type=text`；图片/文件/富文本记 `channel.attachment_unsupported` 审计后忽略（不静默丢，也不假装收到）。
3. **幂等**：把飞书 `message_id` 作为 `client_message_id=feishu:{message_id}` 传给现有用例。`SendDirective` 在 `chat.py:227-237` 已按 `client_message_id` 幂等；`SendRoomMessage` 同样按 `client_message_id` 幂等（`rooms.py:640-645`）。飞书回调重试（最多 3 次）不会产生第二条消息或第二个事件。**不要在适配器里再写一张去重表**：消息写入与事件发布在同一事务里，幂等点已经存在。
4. **绑定解析**：`channel_binding` 按 `(channel, external_type=chat, external_id=chat_id)` 找目标；`channel_identity` 按 `(channel, external_user_id=open_id)` 找平台用户。没有绑定 → 403 + 审计 `channel.inbound_rejected`，**绝不**把陌生人的消息归到 owner 名下。`owner_user_id` 取绑定行的 owner，`user_id` 取身份映射的平台用户；两者都必须存在。落库前再校验一次 `binding.owner_user_id == agent.owner_user_id`（或 room 的 owner），防止绑定被改后越权。
5. **调用现有用例**：适配器不直接 `publish`，也不直接写 `chat_message`。这样单聊/群聊的落库、幂等、`human.directive` 的 dedupe、`room.digest` 的分流、附件校验全部复用，不会出现「飞书消息的 batch_id 和控制台不一样」这种口径分叉。
6. **审计**：`shared/audit.record()` 记 `action=channel.inbound`，`actor_type=user`，`actor_id=user_id`，`subject_type=chat_message`，`detail={chat_id, external_message_id, agent_id/room_id, result}`。被拒绝的陌生消息记 `result=rejected`。

### 3.3 origin 与权限：`feishu:` 必须显式纳入 FULL 前缀

现状 `access_for_origin`（`backend/app/shared/events/domain/models.py:80-86`）：

```python
_FULL_ORIGIN_PREFIXES = ("human:", "owner", "chat:")
def access_for_origin(origin: str) -> AccessLevel:
    return AccessLevel.FULL if origin.strip().lower().startswith(_FULL_ORIGIN_PREFIXES) else AccessLevel.HELD
```

设计：

- Phase 1（单 owner、单租户）：把 `"feishu:"` 加入 `_FULL_ORIGIN_PREFIXES`。理由：飞书入站适配器在发布前已经完成验签、绑定命中、身份 `trusted=true` 三重校验；`origin` 是服务端写的，不是外部 payload 自带的。
- Phase 2（群里有多人）：区分 `feishu:owner:{open_id}`（FULL）与 `feishu:member:{open_id}`（HELD）。未映射/未信任的成员只能触发只读讨论，不能下单。
- **不变量**：只有 `notification/api/channel_routes.py` 能构造以 `feishu:` 开头的 origin。加一条单测/静态检查（grep `origin=f"feishu:` 只允许出现在该文件），防止别的生产者伪造 full 权限。
- 审计里保留 `origin` 原文；事件中心按 origin 前缀筛选「飞书来源」。

> 备选方案是写 `origin="human:feishu:{open_id}"`，零改动就能 FULL；但它把「飞书」藏进 human 前缀，事件中心无法一眼区分来源，且与 owner 说的「新 origin」不一致。不采用。

### 3.4 群聊 @ 的解析：用结构化 `target_agent_ids`，不靠字符串

控制台群聊按 `@名字` 解析（`SendRoomMessage` 的 `agent_names` 参数，`rooms.py:617-630`）。飞书的 `mentions` 是结构化的（`mentions[].id.open_id` + `name`），按名字匹配既不可靠也容易被重名骗。

设计：给 `SendRoomMessage` 加一个可选参数 `target_agent_ids: list[UUID] | None`。

- 传了 `target_agent_ids`：直接按 UUID 投 `human.directive`，不再解析正文。
- 没传：保持现有 `@名字` 解析，控制台行为不变。
- 适配器负责 `open_id → agent` 的映射：`@` 的是「某个用户的 agent」时，通过 `channel_identity` + `agent.owner_user_id` 找；`@` 的是群机器人时，通过绑定行找。映射不到就忽略该 mention 并记审计，不猜。
- `@all`：只有绑定 `metadata.allow_all_mention=true`（默认 false）才展开为房间全部 agent；飞书群里 `@all` 太容易误触，默认不放大面积唤醒。
- 群里没有 `@`：与 `SendRoomMessage` 的现有语义保持一致——消息落 `chat_room_message(user)`；房间是 digest 模式则产 `room.digest`（P2），否则不产唤醒事件，只作为后续 `room_context` 的前文。`metadata.require_mention=true` 是一个可选的收紧开关（默认 false）：开启后非 `@` 消息连落库都跳过，用于不想让飞书群聊灌进 room 的场景；默认关闭是为了不在控制台和飞书之间造出两套口径。

### 3.5 附件、线程、撤回

- 附件：Phase 1 只支持文本；图片/文件下载需要 tenant token，且要落 `AttachmentStore`，放到 Phase 2。Phase 1 遇到附件消息明确回一条 gap（等出站通道就绪后），不把「没收到」当「收到空文本」。
- 线程：飞书 `parent_id` / `root_id` 映射到 `chat_room_message.reply_to_id` 需要「外部 message_id → 内部 message_id」的反查。Phase 1 忽略线程，正文里保留引用文本；Phase 2 在 `channel_binding.metadata` 或消息表加 `external_ref` 再做。
- 撤回/编辑：Phase 1 不同步；事件中心里已发生的 `human.directive` 不回滚（append-only）。Phase 2 用新的 `channel.message_recalled` 事件表达，不改历史事件。

---

## 4. 输出侧：回复事件与投递账本（多 IM 单选激活）

### 4.1 新事件 `agent.reply`

| 字段 | 值 |
|---|---|
| `type` | `agent.reply`（新增，P2） |
| `subject_type` / `subject_id` | `agent` / 回复的 agent UUID |
| `origin` | `agent:{agent_id}` |
| `dedupe_key` | `reply:{agent_id}:{batch_id}`（一个 turn 只有一条回复事实） |
| `wake_agents` | `False`（硬闸：回复绝不唤醒别的 agent） |
| `payload` | `agent_id` / `agent_name?` / `batch_id` / `message_id` / `room_id?` / `room_name?` / `content` / `content_format="markdown"` / `mentions: []` / `reply_to?` / `truncated?` / `thinking_summary?` / `tool_summary?` |

要点：

- **为什么 P2**：它是「输出事实」，不是风险/告警；不该抢 P0/P1 的注意力，也不该触发任何预算档。
- **为什么 `wake_agents=False`**：回复是给人/外部通道看的，不是给别的 agent 的社交信号。房间里「谁该被唤醒」已经由 `room.mention` / `room.message` 表达；再让 `agent.reply` 走一遍订阅匹配，会让「A 回复了 owner，B 被叫醒」这种噪音出现。
- **为什么内容进 payload**：外部 consumer 不应该跨域读 `chat_message`；事件自带渲染后的正文，投递失败重试时也不需要回查业务表。超长正文截断到 16k 字符并标 `truncated=true`；飞书侧组装为折叠卡片，见 §4.9 与 §7 风险 5。
- **为什么带 `thinking_summary` / `tool_summary`**：飞书卡片要给「思考过程 / 工具调用」两个折叠面板（§4.9），而外部 consumer 不能回查 `conversation_event`。这两个字段是**截断摘要**（不是全文），`AppendTurnEvents` 在本 batch 的 `thinking` / `tool_call` / `tool_result` 事件上就地生成（`turns.py:46-48` 的 `MAX_THINKING_CHARS`、`:569-626` 的 `_collect_blocks` 已有同源数据），完整内容仍只留在控制台。
- **与 `room.message` / `room.mention` 的关系**：`room.*` 是**社交事实**（房间里谁被 `@`、要不要叫醒），`agent.reply` 是**输出事实**（owner 的哪些通道要收到）。一条群聊回复会同时产生 `room.*` 和 `agent.reply`，这是有意的：两者消费者不同、生命周期不同。外部通道只认 `agent.reply`，所以不会因为 `@` 了三个人就推三次。代价是每条群聊回复多一行事件；事件表是 append-only，这个成本可接受，后续若要合并，再让 `room.*` 从 `agent.reply` 派生。
- **单聊也必须产**：现在单聊回复完全不产事件（`turns.py:241-247`），这正是「控制台能看、飞书拿不到」的根因。

### 4.2 发布点：物化成功之后、同一事务

`AppendTurnEvents.execute`（`turns.py:144`）在写完 `chat_message` / `chat_room_message` 之后，用注入的 `PublishEvent` 发 `agent.reply`，`commit=False`：

```
# 伪代码，不改现有签名，只加一个 publish 调用
if self.events is not None:
    await self.events.execute(
        NewEvent(type="agent.reply", ..., payload={...}, dedupe_key=f"reply:{agent_id}:{batch_id}",
                 origin=f"agent:{agent_id}"),
        commit=False,
        wake_agents=False,
    )
```

- 路由层 `POST /turns/{batch_id}/events`（`backend/app/agent/api/routes.py:1668-1680`）本来就在外层 `session.commit()`，`commit=False` 让事件与消息同生共死：要么控制台和事件都有，要么都没有，不会出现「消息有了、投递账本没有」。
- `AppendTurnEvents` 的 `events` 参数已经是可选的（`turns.py:128-140`），旧调用方/单测不传就不产事件；生产路由必须传（现在群聊路径已经传了）。
- 空正文不物化（`turns.py:198-203`），自然也不发 `agent.reply`；「没说话」不是一条回复事实。

### 4.3 投递规划：一个 EventHook，把「该给谁」写进账本

不新增「投递规划器」子系统，复用 `register_event_hook`（`publish.py:106-115`）。新增 `notification/application/channels.py` 的 `PlanChannelDeliveries`，在 `main.py` import 时和 `dispatch.py` 一起注册。

对 `agent.reply`：

| 条件 | 写入的 delivery 行 |
|---|---|
| 单聊，agent 有 owner | `consumer_kind=user`, `consumer_id=owner_user_id`, `mode=targeted`, `status=acked`, `external_ref=chat_message.id`, `payload={message_id}`（内部通道，规划时即终态） |
| 群聊 | `consumer_kind=room`, `consumer_id=room_id`, `mode=targeted`, `status=acked`, `external_ref=chat_room_message.id` |
| 当前激活的出站绑定（`target_kind=agent` 或 `room`，`direction in (outbound, both)`，`enabled`；§4.6 单选激活保证同一 target 至多一条） | 该绑定的 `chat_id` **一行** `consumer_kind=feishu`, `consumer_id=chat_id`, `mode=targeted`, `status=delivered`, `payload={receive_id_type:"chat_id", title?, content, thinking_summary?, tool_summary?, format:"card"}` |
| 绑定存在但休眠（`enabled=false`，已切到别的 IM） | 不写行：休眠是显式状态，不是「漏推」 |
| 激活绑定但 `reply_mode=off`，或 `mention_only` 且 `payload.mentions` 为空 | 一行 `status=skipped`, `gate=binding_off` / `mention_only`（让「为什么没推」可查） |
| 没有任何绑定 | 不写 feishu 行；只有控制台行 |

规划时按 target 只取**当前激活**的出站绑定（`enabled=true` 且 direction 含出站），不遍历全部绑定——「开新 IM 自动关闭旧 IM」在应用层完成（§4.6），planner 看到的就是唯一一条；因此一条回复的 feishu 行至多一行。

对通知事件（在 `dispatch_on_event` 内部直接写，不经过 planner，因为它手里才有 `notification.id`）：

- 现有 `notify_owner` 写完 `notification` 行后，补一行 `consumer_kind=notification`, `consumer_id=recipient_user_id`, `status=acked`（内部通道，`consumed_at=acked_at=now`）, `external_ref=notification.id`。
- 如果该用户有 `external_type=user` 的通知绑定（`notify=true`），再写一行 `consumer_kind=feishu`, `consumer_id=open_id`, `status=delivered`, `payload={title, body}`（内容用 `templates.render` 预渲染，见 §4.8）。

`PlanChannelDeliveries` 只处理 `agent.reply`，并显式忽略 `room.message` / `room.mention`（避免一条群回复因为 `@` 了多个人而重复推飞书）。两个 hook 的注册顺序因此不敏感：planner 不依赖通知行，通知也不依赖 planner。

写入用 `store.add_deliveries(items)`，SQL `INSERT ... ON CONFLICT (event_id, consumer_kind, consumer_id, mode) DO NOTHING`，重放/重复 hook 不会产生重复行。DM 的 owner 通过 `AgentContact` 只读投影解析（`backend/app/notification/domain/ports.py` 的 `agent_contact`）；解析不到 owner（平台公共 agent）就不写 `user` 行，只留 room / feishu。

### 4.4 `event_delivery` 表

在 `docs/design/event-hub-layered-closed-loop.md` 的 P1 提案上扩展（字段口径与该文的五态一致，新增的是队列/重试/外部引用所需字段）：

```sql
CREATE TABLE event_delivery (
    id              bigserial PRIMARY KEY,
    event_id        bigint NOT NULL REFERENCES event(id),
    consumer_kind   text NOT NULL,       -- agent | user | room | notification | feishu | webhook
    consumer_id     text NOT NULL,       -- 语义见 §5.2
    mode            text NOT NULL,       -- subscription | targeted | broadcast | replay | manual
    pattern         text,                -- 订阅命中的 pattern（agent 路径用）
    gate            text,                -- 未投递/跳过的闸门：binding_off / mention_only / duplicate
    status          text NOT NULL,       -- delivered | claimed | consumed | acked | skipped | failed
    outcome         text,                -- acted | noop | blocked | partial | expired
    payload         jsonb NOT NULL DEFAULT '{}',  -- 消费侧已渲染内容（标题/正文/格式）
    attempts        int NOT NULL DEFAULT 0,
    max_attempts    int NOT NULL DEFAULT 5,
    next_attempt_at timestamptz,
    lease_until     timestamptz,
    external_ref    text,                -- 飞书 message_id / notification.id / webhook 响应 id
    last_error      text,
    delivered_at    timestamptz NOT NULL DEFAULT now(),
    claimed_at      timestamptz,
    consumed_at     timestamptz,
    acked_at        timestamptz,
    wake_id         bigint,
    run_id          bigint,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (event_id, consumer_kind, consumer_id, mode)
);
CREATE INDEX ix_event_delivery_due ON event_delivery (status, next_attempt_at);
CREATE INDEX ix_event_delivery_event ON event_delivery (event_id);
CREATE INDEX ix_event_delivery_kind ON event_delivery (consumer_kind, status);
```

与 `event-hub-layered-closed-loop.md` 提案的差异：唯一键加 `mode`（允许同一条事件既走 `targeted` 又有一条手动 `replay` 行）；`payload` / `attempts` / `next_attempt_at` / `lease_until` / `external_ref` / `last_error` 是为「可异步消费、可重试、可对账」新增的列，不改变原提案的五态语义。

为什么这些字段：

- `payload`：consumer 拿到的就是最终要发的内容；重试不重新渲染，handler 不依赖 `templates` 或 agent 域。
- `external_ref`：飞书 `message_id`、站内信 `notification.id` 落库，事件中心能点回外部系统；也是「到底发没发」的唯一硬证据。
- `attempts` / `next_attempt_at` / `lease_until` / `last_error`：显式退避与租约，避免进程崩了之后一行永远 `claimed`。
- `wake_id` / `run_id`：与 `wake_queue` / `run_record` 对账；agent 路径不双写时留空。
- `UNIQUE` 带 `mode`：允许同一条事件在 `targeted` 之外再有一条 `replay` 手动重投；`subscription` 与 `targeted` 同时命中也不会互相吞掉。

状态机：

```
delivered ──claim──> claimed ──ok──> consumed ──ack──> acked
     │                    │
     │                    └──err──> failed ──retry(attempts<max)──> claimed
     │
     └──gate──> skipped

failed + attempts>=max + next_attempt_at IS NULL = 终态（outcome=expired）
```

- 五态主线仍是 `produced(event) → delivered → claimed → consumed → acked`；`skipped` / `failed` 是旁路，不是第六、第七态。
- `consumed` 表示副作用已发生（消息已发/站内信已写），`acked` 表示拿到了外部系统的确认号（`external_ref`）。内部通道（控制台 `user`/`room`、站内信 `notification`）在规划时就已经完成，直接写终态 `acked`（`consumed_at=acked_at=now`），不需要 dispatcher；外部通道（`feishu`/`webhook`）走 `delivered → claimed → consumed → acked`。
- `outcome` 复用 `WakeOutcome` 的口径（`acted/noop/blocked/partial/expired`），见 `backend/app/shared/events/domain/models.py`，不新造第二套词。

### 4.5 dispatcher：挂在现有 `DataScheduler` 上

新增 `shared/events/application/delivery.py`：

- `DispatchDeliveries.execute(limit=50)`：一个 tick 内认领并处理一批。
- 认领 SQL（Postgres）：

```sql
SELECT * FROM event_delivery
WHERE status IN ('delivered', 'failed')
  AND (next_attempt_at IS NULL OR next_attempt_at <= now())
  AND (lease_until IS NULL OR lease_until < now())
ORDER BY id
LIMIT :n
FOR UPDATE SKIP LOCKED;
```

认领后置 `status=claimed, lease_until=now()+60s, attempts=attempts+1`，提交后再做外部 I/O；成功置 `consumed`，拿到外部 id 后置 `acked`；失败置 `failed`，按 `5s / 30s / 2min / 10min / 30min` 设 `next_attempt_at`，`attempts>=max_attempts` 时置空并记 `outcome=expired`。

handler 注册表与 hook 同构：

```python
DeliveryHandler = Callable[[DeliveryItem], Awaitable[DeliveryResult]]
register_delivery_handler("feishu", send_feishu_message)
register_delivery_handler("webhook", post_webhook)
```

`notification/infrastructure/feishu.py` 在 import 时注册 `feishu`；`main.py` 已经 import `app.notification.application.dispatch`（`main.py:112`），把 channels 模块也挂上即可，不引入循环依赖（notification → shared 是允许方向）。

调度落点：在 `backend/app/main.py:339-344` 的 interval job 区加：

```python
async def _dispatch_deliveries() -> int:
    async with session_scope() as session:
        return await DispatchDeliveries(SqlEventStore(session)).execute()

scheduler.add_interval_job(
    "delivery-dispatch",
    settings.delivery_dispatch_interval_seconds,  # 默认 3.0
    _dispatch_deliveries,
)
```

复用 `DataScheduler` 已有的冷却、防重入、`task_run` 留痕与异常兜底（`main.py:293` 构造，`:494` 挂到 `app.state`），不新起线程/进程。单进程下 DB 租约已经能防并发重复；未来多进程部署时 `FOR UPDATE SKIP LOCKED` 仍然成立。

### 4.6 绑定模型：agent ↔ 飞书账号/群（多 IM 单选激活）

两张表，放 `notification` 域（它是现有的「通道」域，且有 `agent_contact` 只读投影，见 `backend/app/notification/domain/ports.py`）。不新建 `channel` 领域，也不放 `identity`（`identity` 管认证/配额，不管聊天路由）。

**`channel_binding`**（会话级）

| 字段 | 说明 |
|---|---|
| `id` | PK |
| `owner_user_id` | 谁配置的、以谁的权限发消息 |
| `channel` | `feishu`（未来 `wecom` 等） |
| `external_type` | `chat`（群/单聊会话）或 `user`（按 open_id 直发） |
| `external_id` | `chat_id` 或 `open_id` |
| `external_name` | 群名/备注，仅展示 |
| `target_kind` | `agent` / `room` / `user` |
| `target_id` | agent UUID / room id / user UUID（文本存，不建跨域 FK） |
| `direction` | `inbound` / `outbound` / `both` |
| `reply_mode` | `mirror`（全部回复）/ `mention_only`（仅带 `@` 的回复）/ `off` |
| `notify` | 是否把站内信也推到这个会话（通知用） |
| `enabled` | 总开关 |
| `metadata` | `{require_mention, allow_all_mention, bot_open_id, ...}` |
| `UNIQUE` | `(channel, external_type, external_id, target_kind, target_id)` |

**`channel_identity`**（人级）

| 字段 | 说明 |
|---|---|
| `channel` | `feishu` |
| `external_user_id` | `open_id` |
| `user_id` | 平台 `user_account.id` |
| `display_name` | 展示名 |
| `trusted` | 是否允许以 FULL 权限发指令（Phase 1 只有 owner 为 true） |
| `UNIQUE` | `(channel, external_user_id)` |

示例：

- 单聊：`binding(chat_id=oc_xxx, target_kind=agent, target_id=<agent_uuid>, direction=both, reply_mode=mirror)`
- 群聊：`binding(chat_id=oc_yyy, target_kind=room, target_id=12, direction=both, reply_mode=mirror, metadata={require_mention:true})`
- 通知：`binding(external_type=user, external_id=ou_xxx, target_kind=user, target_id=<user_uuid>, direction=outbound, notify=true)`
- 身份：`identity(open_id=ou_xxx, user_id=<user_uuid>, trusted=true)`

**单选激活（owner 2026-12-03 拍板，§2.5 决策 1）**

- 多 IM 可以**配置**（`channel` 枚举未来扩 `wecom` / `dingtalk`），但**同一时刻一个 target（agent 或 room）至多一条 `enabled` 的出站绑定**（`direction in (outbound, both)`）。这是「单选激活」，不是「全 fan-out」。
- **开启新 IM = 自动关闭旧 IM**：应用层在同一事务里按「先关旧 → 再开新」执行，中间不出现两条同时 `enabled`；切换成功后旧通道休眠（不进不出站），不需要迁移 session（§2.5 决策 2）。
- 唯一/部分索引兜底（并发切换时应用层「先查再写」会漏，必须靠库约束）：

  ```sql
  CREATE UNIQUE INDEX ux_channel_binding_active_outbound
      ON channel_binding (target_kind, target_id)
      WHERE enabled AND direction IN ('outbound', 'both');
  ```

  并发切换撞唯一键时应用层重试「关旧 → 开新」，不把错误吞掉。`target_kind=user` 的通知绑定（`direction=outbound`）同样受约束：一个用户同一时刻只启用一个通知通道。
- **入站同样休眠**：绑定 `enabled=false` 后，该通道的消息**不落库、不产 `human.directive`、不唤醒 agent**；旧 IM 里的人再发消息走 403 + `channel.inbound_rejected` 审计，而不是被悄悄转到新通道。切 IM 只换收发通道，人格 / 记忆 / 上下文连续。

约束与边界：

- 绑定只能用**自己拥有的** agent/room（`owner_user_id` 校验）；管理员可以代配，落审计。
- 一个飞书群只能绑一个 room（unique 约束），避免「同一条消息投两个房间」。
- 解绑只置 `enabled=false`，不物理删除；历史 delivery 行里的 `consumer_id` 仍可追溯。
- 绑定变更审计：`action=channel.bind/unbind/update`，`actor_type=user|admin`，`detail={channel, external_id, target_kind, target_id, before, after}`。
- 飞书应用凭据是**平台级**（一个 app），绑定是**用户级**；不给每个用户配独立 app，避免租户 token 管理爆炸。

### 4.7 双推语义：控制台 1 行 + 激活 IM 至多 1 行

- **一条回复 = 一个 `agent.reply` 事件 = 控制台 1 行 + 当前激活 IM 至多 1 行**（owner 2026-12-03 拍板，§2.5 决策 3）。控制台行在发布事务内直接写终态 `acked`（`consumed_at=acked_at=now`）；飞书行 `delivered`，由 dispatcher 异步发送后 `acked`。**不是「每个绑定一行」**：一个 target 同时只开一个出站 IM（§4.6 单选激活），绑了几个通道也不会推几份。
- **切 IM = 激活另一条绑定、旧的自动休眠**：旧绑定 `enabled=false` 后不再出站（planner 不为它写 delivery 行），也不再入站（消息不落库、不产事件、不唤醒）。换的只是收发通道，记忆与上下文不迁移（§2.5 决策 2）。
- **控制台不因飞书失败而失败**：飞书 5xx / token 过期只影响自己的 delivery 行；控制台消息已经落库。反过来，控制台物化失败会回滚整个事务，飞书行也不会存在（不会出现「飞书收到、控制台没有」）。
- **不保证跨通道顺序**：控制台同步、飞书异步；飞书内部按 delivery `id` 顺序发送，避免同一会话乱序（handler 可按 `consumer_id` 串行化，Phase 2 再做）。
- **内容快照**：双推的是同一条回复的同一份文本；Phase 1 不同步后续编辑/撤回。撤回是控制台动作，飞书侧保留原消息（或 Phase 2 发撤回事件）。
- **`reply_mode`**：`mirror` 推所有回复；`mention_only` 只在 `payload.mentions` 非空时推；`off` 不推。群聊默认 `mirror`（owner 想看 agent 在群里说了什么），如果嫌吵可改 `mention_only`。
- **无激活绑定**：只落控制台，不推飞书；事件中心仍能看到 `agent.reply` 与 `user`/`room` 行。
- **失败兜底**：终态 `failed` 可在事件中心手动重试；Phase 2 可发 `system.channel_delivery_failed`（P1）让 owner 的站内信知道「飞书那条没发出去」，形成「通知本身也是事件」的闭环。

### 4.8 通知接入路径

现有链路（不改）：

```
event → dispatch_on_event (dispatch.py:159)
      → notify_owner (dispatch.py:64)
      → templates.NOTIFY_EVENT_TYPES (templates.py:27) + render (templates.py:293)
      → notification 行（站内信）
```

扩展（同一 hook 内，仍然只写 DB）：

1. 写完站内信后，写 `event_delivery(consumer_kind=notification, consumer_id=recipient_user_id, status=acked, external_ref=notification.id)`。
2. 查该用户的 `channel_binding(external_type=user, target_kind=user, notify=true, enabled=true)`；单选激活保证同一用户至多一个启用的通知绑定（§4.6），命中就为它的 `open_id` 写一行 `event_delivery(consumer_kind=feishu, status=delivered, payload={title, body})`。
3. dispatcher 的 feishu handler 把 `payload.title/body` 拼成一条文本消息发出；失败重试与回复镜像共用同一套退避。
4. `notify_operators`（`dispatch.py:110`，`system.data_gap` + `scope=freshness`）对每个 active user 同样写 `notification` 行；飞书只在有绑定时派生，避免给所有运营者群发。

为什么不让通知也走 dispatcher 写站内信：站内信必须与事件同事务（刷新页面立刻能看到），外部推送必须异步（不能占事务）。这个拆分是刻意的；`notification` 行在账本里记为 `acked`，只是把「已经写过」记下来，不是让 dispatcher 再写一遍。

通知的输入面仍然只有 7 类白名单事件（`templates.py:27`）。飞书接入不扩大白名单；「agent 回复」不是通知，走 `agent.reply` 的独立路径。后续若要「比赛结果/风控」也推飞书，加的是白名单或新的通知模板，不是新的飞书链路。

### 4.9 飞书出站展示：interactive card + 折叠面板（档 2）

owner 2026-12-03 拍板：飞书侧用**档 2 折叠卡片**——最终回复始终展开，思考过程与工具调用各收进一个默认收起的折叠面板。

- **卡片结构**（`interactive` card）：
  - 主体：最终回复正文，`lark_md` 渲染，始终展开；
  - 折叠面板 1「思考过程」：默认收起，放截断摘要；
  - 折叠面板 2「工具调用」：默认收起，放截断摘要（工具名 × 次数 + 状态，或按时间线一行一个）。
- **为什么必须是 card**：飞书 `text` / `post` 消息没有折叠能力——思考与工具调用要么全铺（几千 token、刷屏），要么全丢（丢信息）。只有 `interactive` 的 `fold`（可折叠面板）能同时做到「默认收起 + 需要时可展开」。
- **摘要从哪来**：`AppendTurnEvents` 在本 batch 的 `thinking` / `tool_call` / `tool_result` 事件上已经有同源数据（`turns.py:46-48` 的 `MAX_THINKING_CHARS`、`:569-626` 的 `_collect_blocks`）；`agent.reply.payload` 带 `thinking_summary`（截断到约 500 字，保留首尾）与 `tool_summary`（`[{name, status, count?}]` 或渲染好的一行摘要）。**完整内容仍只在控制台**（`meta.blocks` 的 thinking 全文与工具卡），卡片上写一句「完整内容见控制台」。
- **容量**：飞书卡片单个文本元素有大小上限，几千 token 的思考与几 KB 的工具 JSON 装不进卡片。折叠面板只放摘要，不为了塞进卡片而二次调用 LLM 摘要（增加延迟与不确定性）。
- **delivery payload 口径**：`event_delivery.payload` 用 `format="card"` + `card={title?, content, thinking_summary?, tool_summary?}`；`feishu` handler 负责组装飞书 card JSON，事件中心展示同一份结构化内容。
- **失败与降级**：卡片发送失败走 §4.5 的退避重试；若卡片结构被飞书拒绝（schema 校验），handler 降级为 `post` / `text` 只发最终回复（省略两个折叠面板），并在 `last_error` 与 `channel.outbound` 审计里留痕，不整条丢弃。

---

## 5. 可观测：五态 + consumer_kind 扩展

### 5.1 五态映射（与 `docs/design/event-hub-layered-closed-loop.md` 对齐）

| 状态 | 谁写 | 含义 |
|---|---|---|
| `produced` | `store.append`（`publish.py:249`） | 事件已落 `event` 表（不在 delivery 行里，事件本身就是 produced） |
| `delivered` | 投递规划 hook | 已确定「这条事件要给这个消费者」，delivery 行已插入 |
| `claimed` | dispatcher | 某个 worker 拿到租约，正在处理 |
| `consumed` | handler（外部通道） | 副作用已发生（飞书已发 / webhook 已 POST） |
| `acked` | handler / 投递规划（内部通道） | 拿到外部确认（`external_ref`）或内部消息已落库，可以终态 |

旁路：`skipped`（有消费者但被 gate 拦：绑定关闭、`reply_mode=off`、`mention_only` 不满足）、`failed`（handler 异常；`attempts<max` 时 `next_attempt_at` 非空，可重试；否则终态 `expired`）。

与已有设计的关系：`event-hub-layered-closed-loop.md` 把 `wake_queue` 叫调度层、`event_delivery` 叫事实消费层，本设计沿用；agent 路径 Phase 1 以 `wake_queue` 为准、不双写 delivery 行，避免「一条唤醒两个账本对不上」。Phase 2（item 425）把 `wake_queue` 镜像成 `consumer_kind=agent` 的行：入队即写 `delivered`（`payload={wake_id}`），认领/收尾同步推进 `claimed → acked`，合并时只改 `wake_id` 指向根唤醒。落地口径见 `docs/data-model.md` §event_delivery 与 `infrastructure/wake_delivery.py`。

### 5.2 `consumer_kind` 扩展

| `consumer_kind` | `consumer_id` | 消费者 | Phase |
|---|---|---|---|
| `agent` | agent UUID | 唤醒（`wake_queue`）→ 镜像成 delivery 行 | Phase 2 |
| `user` | user UUID | 控制台单聊收件人（`chat_message` 已物化） | S1 |
| `room` | room id | 控制台房间（`chat_room_message` 已物化） | S1 |
| `notification` | recipient user UUID | 站内信（`notification` 行） | S1 |
| `feishu` | `chat_id` 或 `open_id` | 飞书群/单聊（`payload.receive_id_type` 区分 `chat_id` / `open_id`） | S2/S3 |
| `webhook` | 端点 id | 通用出站（未来） | S5 |
| `email` / `sms` | 地址/号码 | 现有 `Channel` 枚举留位（`notification/domain/models.py`） | 未来 |

`mode` 取值沿用已有设计：`subscription`（订阅匹配，agent 用）、`targeted`（定向）、`broadcast`（广播）、`replay`（手动重放）、`manual`（人工补发）。`pattern` 只对 `subscription` 有意义；`gate` 记录被拦原因，事件中心直接展示，解决「为什么没推」。

### 5.3 事件中心投递矩阵

事件详情页在现有「唤醒流水 / 订阅跳过」之外，增加「投递矩阵」：

| 消费者 | kind | mode | status | gate | attempts | external_ref | last_error |
|---|---|---|---|---|---|---|---|
| owner（控制台） | user | targeted | acked | — | 0 | chat_message:123 | — |
| 飞书群「A 股讨论」 | feishu | targeted | acked | — | 1 | om_xxx | — |
| 飞书单聊（另一条事件） | feishu | targeted | failed | — | 5 | — | 403 tenant token expired |

- 前两行是同一条事件的投递（控制台 + 当前激活的群）；第三行是另一条事件在 agent 切换到单聊激活后的失败样例——同一 target 不会同时有群和单聊两条激活行（§4.6 单选激活）。
- L1 总事件中心（admin）：所有 kind；L2 agent 事件中心（owner）：`agent` + 该 owner 的 `user`/`feishu` 行。分层口径引用 `event-hub-layered-closed-loop.md`，不重复展开。
- 「为什么没推」= `status=skipped` + `gate`；「推了但没成功」= `status=failed` + `last_error` + `attempts`。
- 手动重试：`POST /api/v1/admin/events/deliveries/{id}/retry` 把 `failed` 的 `next_attempt_at` 置 `now()`、`attempts` 归零（或新增一条 `mode=replay` 行），落审计。

### 5.4 指标、日志、审计

- 指标（prometheus-client，遵循 `docs/observability.md`）：
  - `event_delivery_pending{kind}`：`delivered+failed` 且到期的行数；
  - `event_delivery_lag_seconds{kind}`：`now - delivered_at` 的分位数；
  - `event_delivery_failed_total{kind,reason}`；
  - `event_delivery_retry_total{kind}`；
  - `feishu_send_seconds` / `feishu_send_errors_total{code}`。
- 日志：structlog 统一字段；入站 `trace_id=feishu:{message_id}`，出站沿用事件 `trace_id`；每条日志带 `delivery_id` / `event_id` / `consumer_kind` / `consumer_id`。
- 审计（append-only）：
  - `channel.bind` / `channel.unbind` / `channel.update`（绑定变更）；
  - `channel.inbound`（成功/拒绝，含 chat_id、external_message_id）；
  - `channel.outbound`（成功/失败，含 delivery_id、external_ref）；
  - `event.delivery_retry`（人工重试）。
  - 纯读（看投递矩阵）不记审计。

---

## 6. 落地切片

| 切片 | 内容 | 验收 |
|---|---|---|
| **S1 账本 + 回复事件** | 迁移 `event_delivery`；`EventStorePort.add_deliveries`；`PlanChannelDeliveries`（只写 `user`/`room` 行）+ `dispatch_on_event` 补 `notification` 行；`agent.reply` 事件；单测 | 单聊/群聊回复各产生 1 条 `agent.reply` + 对应控制台 `acked` 行；控制台行为不变；事件详情能看到投递矩阵 |
| **S2 飞书入站** | `channel_binding` / `channel_identity` 迁移；验签/解密/challenge；`POST /api/v1/channels/feishu/events`；`origin=feishu:`；`@` 结构化映射；审计 | 飞书单聊文本 → `chat_message` + `human.directive`（origin=feishu）→ agent 被唤醒；重复回调不产生第二条；未绑定 403 |
| **S3 飞书出站** | `FeishuClient`（tenant token 缓存/重试）；`feishu` handler（折叠卡片，§4.9）；`delivery-dispatch` interval job；回复镜像；`external_ref` | 单聊回复在飞书以卡片出现一次（思考/工具两个折叠面板默认收起）；飞书挂掉时控制台不受影响；失败行在事件中心可见并可重试 |
| **S4 通知 → 飞书** | `notify_owner` 补 `notification` 行 + 用户绑定派生 `feishu` 行；通知模板复用 | `risk.stop_loss` → 站内信 + 飞书单聊；标题/正文与模板一致；无绑定只发站内信 |
| **S5 可观测/运营** | 投递矩阵 API/UI；手动重试；指标；`system.channel_delivery_failed`（可选）；文档同步 `event-catalog` / `data-model` / `api-reference` / `changelog` | 管理端能按 kind/status 过滤；重试成功；指标有数；`check_docs.py` 0 error 0 warning |

切片顺序的理由：S1 先把「回复是事件、投递有账本」立住，不改任何外部行为；S2 只做输入，验证 origin/权限/幂等；S3 才做输出（此时账本已可信）；S4 复用 S3 的 dispatcher；S5 收口可观测。每片都能独立回滚。

---

## 7. 剩余风险与开放问题

1. **at-least-once 重复推送**：dispatcher 在「发送成功、ack 前崩溃」时会重发。缓解：飞书 IM 发送接口若支持 `uuid` 幂等键（1 小时内去重），用 `delivery:{id}` 派生；否则接受极小概率重复并在 `external_ref` 留证。不要用「先查飞书再发」做去重，成本和延迟都不可控。
2. **`access_for_origin` 放宽的风险**：把 `feishu:` 纳入 FULL 等于给一条新路径 full 权限。必须保证只有入站适配器能构造该 origin，并加静态检查 + 审计；Phase 2 群里多人时立刻切到 `feishu:owner:` / `feishu:member:`。
3. **飞书群里的非平台用户**：Phase 1 只接受 `channel_identity` 映射过的发送者；未映射的人说话会被拒绝/忽略，产品上要说明「这个群目前只服务已绑定用户」。跨用户群聊是 Phase 2，和 `agent-room-event-hub.md` 的 Phase 2 一起做。
4. **群聊回复双事件（`room.*` + `agent.reply`）**：事件量增加、事件中心同一条回复出现两行。这是「社交事实 vs 输出事实」的刻意拆分；若噪音不可接受，后续让 `room.*` 由 `agent.reply` 派生，或把 `room.message` 降为内部事件。
5. **长回复 / 卡片容量**：飞书消息与卡片元素都有长度上限。Phase 1 已用 interactive card（§4.9）：最终回复走 `lark_md`，保留 Markdown 结构，不再降级为纯文本；**思考 / 工具调用装不进卡片**，`fold` 折叠面板只放截断摘要，完整内容留在控制台并在卡片上注明。最终回复超长时按段落拆成多张卡片（保持顺序），`external_ref` 存第一条并记 `parts` 数。
6. **公网回调与密钥**：飞书 webhook 需要公网 HTTPS；本地开发用隧道。签名密钥只进环境变量；日志脱敏；回调限流（按 chat + 全局）防重放/打爆。
7. **单进程 dispatcher**：当前部署是单进程，DB 租约足够；多进程时 `FOR UPDATE SKIP LOCKED` 仍正确，但需要监控 `claimed` 超租约的行（复用 `ReapStaleClaims` 的思路）。
8. **通知派生量**：`notify_operators` 给所有 active user 写行 + 飞书行，用户多时行数增长。Phase 1 只对 `notify=true` 的绑定派生飞书；站内信行保持现状。
9. **飞书应用权限/审核**：需要 `im:message`（收）、`im:message:send_as_bot`（发）等权限，企业自建应用审核周期不确定；上线前先用测试企业验证 token 刷新与回调重试。
10. **绑定 UI 归属**：Phase 1 先做 owner API + 管理端只读列表；用户端「我的 Agent → 连接飞书」页面放 S5，避免一开始就做完整 OAuth。
11. **编辑/撤回不同步**：控制台撤回后飞书仍保留原消息。Phase 1 明确不支持；Phase 2 用 `channel.message_recalled` 事件 + 飞书撤回 API，不修改历史 `agent.reply`。
12. **事件内容膨胀**：`agent.reply.payload.content` 复制了一份回复正文。按 16k 截断 + `truncated` 标记；若后续事件表压力大，改成 `message_id` 引用 + consumer 回查（但那会引入跨域读，需重新评估）。
13. **回复事务依赖事件表**：`agent.reply` 与回复物化同事务，事件写入故障会回滚整条回复。这是为「控制台与账本要么都有、要么都没有」付的代价；事件 append 是同库单行插入，正常不会失败，但上线前要压测/演练 event 表写满、唯一键冲突等场景。若不可接受，改成「先提交回复 + outbox 表补偿」，代价是短暂不一致。
14. **群聊镜像噪音**：多 agent 房间里每条回复都镜像到飞书，owner 可能觉得吵。默认 `mirror` 是为了满足「双推」诉求；提供 `mention_only` / `off` 两个降噪档，并在绑定 UI 上默认展示开关，而不是替用户做静默决定。

---

## 8. 参考

- [事件中心分层与联动闭环展示](event-hub-layered-closed-loop.md)：六张表、五态缺口、`event_delivery` P1 提案、L1/L2 分层。
- [跨用户 agent 群聊 + 统一事件中心](agent-room-event-hub.md)：§3.5 五态回执、三类生产者、三种投递；§3.6 通道契约。
- [通知通道](../notification.md)：四通道、白名单、站内信现状。
- [事件目录](../event-catalog.md)：现有事件类型、severity、origin 口径。
- [架构设计](../architecture.md)：9 领域与四层依赖。
- [可观测性与审计](../observability.md)：trace / 指标 / audit 字段。
- [唤醒成本与动态 prompt](wake-cost-and-dynamic-prompt.md) §4.8：飞书/企微的早期判断（本设计把它落到事件驱动底座上）。
