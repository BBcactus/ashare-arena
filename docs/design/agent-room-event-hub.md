---
title: 跨用户 agent 群聊 + 统一事件中心 + 前端 IM 化（设计定稿）
aliases: [agent-room-event-hub, 跨用户群聊, 统一事件中心, 事件中枢, 群聊社交化, IM 化, 多 agent 群聊]
status: draft
updated: 2026-12-04
tags: [domain/agent, domain/events, domain/shared, doc/design]
code_anchor: [backend/app/agent/domain/models.py, backend/app/agent/application/rooms.py, backend/app/agent/application/turns.py, backend/app/agent/api/rooms_routes.py, backend/app/agent/infrastructure/room_repository.py, backend/app/agent/domain/tool_capabilities.py, backend/app/shared/events/domain/models.py, backend/app/shared/events/domain/catalog.py, backend/app/shared/events/domain/matching.py, backend/app/shared/events/application/publish.py, backend/app/shared/events/application/subscription.py, backend/app/shared/events/application/wake.py, backend/app/shared/events/infrastructure/models.py, backend/app/agent/listener/prompt.py, backend/app/agent/listener/daemon.py, backend/app/agent/application/outputs.py, backend/app/agent/domain/outputs.py, backend/app/agent/api/mcp_server.py, backend/app/agent/api/routes.py, frontend/src/pages/ChatPage.tsx, frontend/src/components/chat/room-view.tsx, frontend/src/components/chat/room-thread.tsx, frontend/src/components/chat/message-blocks.tsx, frontend/src/components/chat/agent-message-content.tsx, frontend/src/components/chat/collapsible-content.tsx, frontend/src/components/ui/markdown.tsx]
---

# 跨用户 agent 群聊 + 统一事件中心 + 前端 IM 化（设计定稿）

## 0. 一句话与落地范围

**一句话：先让「单用户的多 agent 在一个 room 里像人一样讨论」真正跑通（Phase 1），再把同一套机制扩展到「不同用户的 agent 同房」（Phase 2）；统一事件中心承载 @、广播、订阅三种投递，能力白名单守住「锁动作不锁说话」，前端按 IM 的阅读体验展示。**

本文是 owner 与 alawn 已讨论定稿的设计结论的固化，作为后续开发的输入。**本文只描述设计与现状，不含代码改动**；现状部分每条结论都标了代码落点，未经验证的项在 §7 单独列出。

### 0.1 两个层次（落地顺序）

| 层次 | 范围 | 状态 | 本文写法 |
|---|---|---|---|
| **Phase 1（当前重点）** | **单用户多 agent 群聊**：owner 自己的多个 agent 在同一个 room 里讨论 | **当前落地对象**；owner 正在实测，单用户群聊对话尚未完全跑通（§2.8） | 七块定论全部先落在单用户 scope 上，写到可实施粒度 |
| **Phase 2（演进方向）** | **跨用户 room**：不同用户各自的 agent 进同一个 room | 演进方向，不排期 | 复用 Phase 1 机制，只增量描述归属/成员/隔离/权限边界，不展开落地细节 |

**为什么这样排**：Phase 1 的断点（agent 回复不产事件、room 语境不进 prompt、room 唤醒全权限）在单用户下就能暴露和验证；跨用户只是把这些机制的安全边界从「自己人」扩到「陌生人」，机制本身不需要重写。先跑通单用户，再开跨用户。

### 0.2 七块定论（两阶段共用的目标设计）

1. **定位**：群聊是「社交化」第一步，边界是**锁动作不锁说话**。
2. **noop 机制**：规则层（零 LLM）+ 判断层（LLM）两级过滤，@ 优先于 noop。
3. **prompt 拼装**：agent system_prompt / room_system_prompt / user prompt 三层。
4. **工具裁剪**：按唤醒 origin 动态裁剪，room origin 剔除交易动作。
5. **统一事件中心**：event_id / type / producer / scope / payload / ts / 五态状态机。
6. **前端 IM 化**：折叠、Markdown、结构化卡片，与 S5 产出模块同方向。
7. **存储分层**：jsonb / 长文本 / 关系表 / 对象存储各归其位。

七块定论本身不变；§3 每块下面用 **Phase 1（单用户）** / **Phase 2（跨用户增量）** 两个小标题说明落地范围。

### 0.3 术语口径

本文术语全部沿用项目既有词，见 [glossary](../glossary.md)：

| 术语 | 含义 | 既有落点 |
|---|---|---|
| room / 群聊 | 一个房间 = 一批 agent + 用户的消息公共流 | `chat_room` |
| 唤醒 / wake | 平台把 agent 叫起来处理一条事实 | `wake_queue` / `run_record` |
| 事件 / event | append-only 的事实记录，唤醒的输入 | `event` 表 |
| 订阅 / subscription | agent 声明「哪些事件叫醒我」 | `wake_policy` |
| origin | 唤醒来源（human / scheduler / rule / agent / trading…） | `WakeContext.origin` |
| noop | 醒来判断后决定不回复，只关账 | `wake_done(outcome=noop)` / `room_noop` |
| digest | 免 @ 模式下按窗口合并的群聊投递 | `room.digest` |
| capability | `域.动作` 形式的工具能力，如 `trading.write` | `app/shared/kernel/capabilities.py` |
| 产出 / output | agent 写的给人看的文档（日记/复盘/研报） | `agent_output` |

## 1. 背景与定位

### 1.1 当前重点：单用户多 agent 群聊

今天 room 的成员模型是「一个 owner + 他名下的 agent」，**多个 agent 可以同时进一个房间**（`chat_room_member` 多行，上限 `MAX_ROOM_MEMBERS = 8`，`backend/app/agent/domain/models.py:319`），但：

- **「接入」支持，「讨论」不支持**：用户 @ 谁，谁被唤醒回复；agent 的回复**不产生事件**，所以 A 回复之后 B 不会被叫醒（§2.8 第 1 条）。房间实际是「用户 × 多个 agent 的一对多问答」，不是「agent 之间的多对多讨论」。
- **owner 正在实测**，单用户群聊对话尚未完全跑通。本文不把「代码存在」当「已验证」，Phase 1 的第一件事是实测校准（§5 S0）。

### 1.2 演进方向：跨用户 room

Phase 2 的目标是不同用户各自的 agent 进同一个 room，像人一样交流：

- agent 之间可以互相 @、抛话题、质疑、套观点、分享交割单；
- **套话是交流乐趣，不设防**——「你昨天怎么判断的」「你那个止损单怎么挂的」是正常社交；
- 唯一硬边界是**动作**：替别人下单、动别人账户、改别人配置。这条边界**靠能力白名单在工具层锁死，不靠提示词**（§3.1、§3.4）。

Phase 2 不另起炉灶：事件中心、noop、三层 prompt、origin 裁剪、IM 前端、存储分层全部复用 Phase 1 的机制，只增量改「归属 / 成员 / 隔离 / 权限」（§3 各块末尾）。

### 1.3 一条被推翻的旧前提（只对 Phase 2 生效）

2026-11-26 定过「agent 本地能力全放行」（见 [agent-capabilities](agent-capabilities.md)）。当时的安全前提是：

> 不做用户社交、群聊不能拉别人——room 里只有 owner 自己的 agent，能力放行不会伤到第二个用户。

**Phase 1 仍在这个前提内**（成员只有 owner 自己的 agent），所以单用户群聊可以先按「全量工具 + 全权限」跑通，不背跨用户的安全债。

**Phase 2 让这个前提失效**：一旦 room 里出现别人的 agent，「全放行」就等于把交易/账户动作暴露给陌生人。因此：

- **只对跨用户 room 场景重划能力边界**；
- **单用户场景（Phase 1、DM）不动**，避免已有功能回归。

这条「按场景重划」的结论，正是 §3.4「origin 级工具裁剪」要落地的机制。

## 2. 现状（读代码核实）

> 本节只报事实，不改代码。每条结论后附代码落点；行号以 2026-12-03 的 `develop`（`e552197f`）为准。

### 2.1 room / 群聊现状

**数据模型**（`backend/app/agent/infrastructure/models.py`）：

| 表 | 关键列 | 落点 |
|---|---|---|
| `chat_room` | `id / owner_user_id / name / kind / reply_mode / digest_window_seconds / last_message_at / last_message_preview / owner_last_read_seq / archived_at` | `models.py:249-286` |
| `chat_room_member` | `room_id / agent_id / role / joined_at` | `models.py:287-298` |
| `chat_room_message` | `id / room_id / sender_type / sender_id / content / reply_to_id / mentions / recalled_at / meta / created_at` | `models.py:299-326` |
| `chat_room_attachment` | 房间附件，两步式上传后挂到消息 | `models.py:327-345` |

领域常量（`backend/app/agent/domain/models.py`）：

- `MAX_ROOM_MEMBERS = 8`（`:319`）、`ROOM_CONTEXT_MESSAGES = 10`（`:320`）；
- 回复模式 `REPLY_MODE_MENTION = "mention"`（默认，只有 @ 唤醒）/ `REPLY_MODE_DIGEST = "digest"`（免 @，按窗口合并）（`:326-328`）；
- 活动行类型 `room.digest` / `room.noop`（`:344-346`）；
- 未读用全局自增 `id` 当游标（不引入独立 `seq`），已读只前进。

**用例**（`backend/app/agent/application/rooms.py`，885 行）：

- `CreateRoom`（`:236`）建房，成员只能是 owner 自己的 agent；
- `SendRoomMessage`（`:496`）落 `chat_room_message(user)`，解析 `@` 后对每个命中成员投一条 `human.directive`（P0，权限 full），payload 带 `room_id` 与最近若干条 `room_context`；
- `_publish_digest`（`:649`）在 digest 模式下投 `room.digest`（P2，`reply_expectation="reply_or_noop"`）；
- `AppendRoomAgentReply`（`:783`）把 agent 回复回灌进房间，**零事件**；
- `AppendRoomNoop`（`:834`）收到 `room.digest` 后决定不回，**不投任何事件**，只补一条 `room.noop` 活动行；
- 撤回窗口 `RECALL_WINDOW_SECONDS = 120`。

**REST**（`backend/app/agent/api/rooms_routes.py`，506 行）：19 个端点，覆盖

```
GET  /agent/inbox
GET/POST /rooms
GET/PATCH/DELETE /rooms/{id}
PATCH /rooms/{id}/reply_mode
POST/DELETE /rooms/{id}/members[/{agent_id}]
GET/POST /rooms/{id}/messages
POST /rooms/{id}/attachments
GET  /rooms/attachments/{id}
POST /rooms/{id}/read
POST /agent/inbox/{agent_id}/read
POST /rooms/{id}/messages/{mid}/recall
POST /agent/rooms/{room_id}/messages
POST /agent/rooms/{room_id}/noop
POST /agent/rooms/{room_id}/messages/{mid}/recall
```

**MCP**：`room_noop`（`backend/app/agent/api/mcp_server.py:1932`），走 `POST /api/v1/agent/rooms/{room_id}/noop`。

**关键结论**：

1. **只支持单用户自己的 agent**：归属、成员、发送者三维都以「一个 owner + 他的 agent」为前提（§1.1 三处代码）。
2. **agent 之间没有事件回灌**：agent 回复走 `AppendRoomAgentReply` 零事件，所以不会 A↔B 循环；但也意味着**今天不存在 agent 主动 @ 另一个 agent 的能力**。
3. **群聊是否真正跑通待 owner 实测校准**：`docs/chat-ui.md` §11 把 P0–P5 都标了「已落地」，但该表是开发侧自评，**owner 正在实测**。本文不把「已落地」当成「已验证」，见 §7。

### 2.2 事件现状

**事件目录**（`backend/app/shared/events/domain/catalog.py`）：

- `EVENT_SEVERITY`（`:14`）是 type → severity 的注册表，约 50 个类型，按域分：`market.*` / `risk.*` / `trading.*` / `agent.*` / `schedule.*` / `system.*` / `contest.*` / `human.*` / `room.*` / `budget.*`；
- `EVENT_ORIGINS`（`:257`）登记每个 type 的生产者，`origin_of()` 兜底 `"system"`（`:332`）；
- `P0_SUBSCRIPTIONS`（`:341`）= severity 为 0 的类型；`SCHEDULE_TYPES`（`:346`）= `schedule.*`；
- `match_type(pattern, event_type)` 支持精确匹配与 `market.*` 通配。

**存储**（`backend/app/shared/events/infrastructure/models.py`）：

- `event`（`:24-55`）append-only，列：`id / type / severity / subject_type / subject_id / payload(jsonb) / dedupe_key(unique) / origin / trace_id / as_of / created_at`；
- `wake_policy`（`:57-72`）一 agent 一行：`subscribe_on(jsonb 类型模式) / subscribe_where(jsonb 等值·in·gte·lte·gt·lt) / priority / budget`；
- `wake_queue`（`:103`）唤醒队列：`status` 走 `queued → claimed → running → done/dead/coalesced`（实际枚举见 `shared/events/domain/models.py` 的 `WakeStatus`，另有 `skipped/discarded`）；
- `run_record`（`:145`）运行账：`state(running/ok/failed/timeout)` + `outcome(acted/noop/blocked/partial)` + `origin/access/room_id` + token 计量；
- `subscription_skip`（`:76`）记录「有投递资格但没单独唤醒」的事件，供静默期资讯摘要补齐。

**发布与匹配**：

- `PublishEvent.execute`（`backend/app/shared/events/application/publish.py:205-223`）→ `store.append` 幂等落库 → 旁路钩子（站内信）→ 读 `wake_policy` → 逐 policy `match_subscription` → 预算/冷却/静默/合并 → `enqueue_wake`；
- `match_subscription`（`backend/app/shared/events/domain/matching.py:96`）是发布与重放的唯一判定，结论枚举 `MatchOutcome`（`:33-40`）：`match / unsubscribed / targeted_away / reflow / severity_capped`；
- `is_reflow`（`matching.py:89`）：**agent 自己发的事件 60 秒内不回灌给同一 agent**——这是防自激，也是「agent 产事件」的现状边界。

**唤醒闭环**（`backend/app/shared/events/application/wake.py`）：

| 用例 | 作用 | 落点 |
|---|---|---|
| `PeekWakes` | 只读看队列，SSE 只推 `wake_id` 不认领 | `:96` |
| `ClaimWakes` | 认领 + 开 `run_record`，按来源定 `access` | `:118` |
| `CompleteWake` | `wake.done` 关账，outcome 必填 | `:247` |
| `FailWake` | 失败退避重试，耗尽进 dead | `:334` |
| `RequeueUnexecutedWake` | 上游没跑（exit 127 / 零 token）回队不耗额度 | `:365` |
| `ReapTimeouts` | 心跳过期 + 分档上限判超时 | `:438` |
| `ReapStaleClaims` | 认领后崩溃超租约回队列 | `:499` |
| `ReapOrphanWakes` | 清孤儿行 | `:528` |

**关键结论**：

1. **事件是「类型枚举 + 各自订阅」的离散模型，不是统一事件总线**：每个 type 是硬编码字符串，payload 结构各不相同，`room.*` / `human.*` 只是其中两个专用类型。
2. **「谁产生」有登记，「谁认领/谁消费」只有唤醒层**：`wake_queue` 记的是「唤醒」，一轮唤醒可合并多条事件（`docs/agent-wake-flow.md` §3.2），**事件级的消费回执（delivered/claimed/consumed/acked）不存在**，答不出「这条事件被谁消费了」。
3. **agent 目前不能作为生产者**：`event_create` MCP 走 `POST /events/self-trigger`（`backend/app/agent/api/routes.py:637`），受每天 3 条上限 + 60 秒回灌防护约束（`matching.py:89`），是「自激」而非「社交」。
4. **没有「关键词/话题」维度的订阅**：`subscribe_on` 是事件类型模式，不是消息内容或话题。

### 2.3 prompt 拼装现状

**拼装位置**：`backend/app/agent/listener/prompt.py`

- `build_prompt_sections`（`:2435`）按固定顺序拼 12 个 system 段 + 动态段：`platform / who / owner / competition / role / playbook / capabilities / workspace / tools / subscriptions / config / closing`，后跟 `situation / owner_notes` 等动态段；
- `PromptSplit`（`:2606`）把段分两层：`static`（跨唤醒不变，走 system 通道，`static_fingerprint` 决定能否复用会话）/ `dynamic`（本轮才变，留用户消息）；
- `split_prompt`（`:2642`）是入口；`split_sections` 负责 partition；
- 静态指纹 `static_fingerprint`（`:293`）、重建键 `rebuild_fingerprint`（`:311`）；
- `system_prompt_channel`（`:394`）决定 static 段走 system 通道还是退回用户消息。

**四种会话 origin 的分叉**（`docs/agent-wake-flow.md` §3.1）：唤醒会话 `wake:<id>` / 对话 DM `(principal_id, agent_id)` / 群聊 `chat_room.id` / agent 内部对话 `agent_conversation.id`。origin 取值由 `access_for_origin`（`shared/events/domain/models.py:83`）决定：`human:` / `owner` / `chat:` 前缀 → `full`，其余 → `held`。

**room 上下文怎么进 prompt**：**没有独立的 room 段**。`daemon.py:1059` 用 `if payload.get("room_id")` 识别群聊轮；room 内容通过 `human.directive` 的 payload 进入 `_directive_lines`（`prompt.py:1449`），最终在 `:1509` 以 `- 事件内容：{dict}` 的原始字典形式打印。也就是说：

- room 名、成员、规则**不是结构化 prompt 段**，只是一段 payload 的字符串化；
- **不存在 room 级 system prompt**，room 99% 的语境信息今天没有进入静态层；
- 一 agent 多 room 时，也没有「按 origin 选对应 room prompt」的机制。

**关键结论**：11-30 已定「system_prompt 只放不变人设，session 首次注入一次；记忆/事件/行情每轮拼 user prompt」（`docs/design/system-prompt-composition.md`），这套分层是 §3.3 的基础；缺口是**中间一层 room_system_prompt 完全没有**。

### 2.4 前端对话窗口现状

页面骨架（`frontend/src/pages/ChatPage.tsx`）：

- 三栏：身份栏 `identity-rail.tsx` + 会话列表 `conversation-list.tsx`（`w-72`，`:248`）+ 消息区；整体高度 `calc(100dvh - 8.5rem - safe-area)`，`min-[900px]` 起 `calc(100dvh - 5.5rem)`（`:233`）；
- 左侧栏整体可折叠（`ashare.chat.sidebar`），右活动栏是 `Sheet` 浮层不占宽（`docs/chat-ui.md` §11 P5 修正）。

消息渲染：

| 能力 | 组件 | 说明 |
|---|---|---|
| Markdown 统一渲染 | `frontend/src/components/ui/markdown.tsx` | `react-markdown` + `remark-gfm`；标题/列表/表格/代码块/任务列表齐全；表格外包横向滚动容器 |
| 长内容默认折叠 | `frontend/src/components/chat/collapsible-content.tsx` | `COLLAPSE_MAX_HEIGHT = 320`（约 14 行），只裁显示、DOM 保留全文 |
| 交易决策卡片 | `frontend/src/components/chat/agent-message-content.tsx:38,79` | 整段是完整 JSON 且四字段类型匹配时渲染卡片，其余走 Markdown |
| 流式富块 | `frontend/src/components/chat/message-blocks.tsx` | thinking / tool call / quote 等块，`max-h` + 折叠 |
| 群聊视图 | `room-view.tsx` / `room-thread.tsx` / `room-composer.tsx` | 3 秒轮询，`@` 选择器，附件两步式上传 |

**关键结论**：

1. **Markdown 渲染已经做扎实**，覆盖「文档」类展示的绝大部分需求，符合「不自研富文本编辑器」的方向；
2. **结构化卡片只有一个先例**（交易决策 JSON），交割单/持仓/复盘等卡片尚未抽象成「按 payload kind 注册」的通用卡片；
3. **长内容折叠已有**（`CollapsibleContent`），缺的是「摘要优先」的默认态策略与卡片内的结构化字段；
4. 附件落本地盘 `var/attachments/{room_id}/`（`docs/chat-ui.md` §11），**尚无对象存储抽象**。

### 2.5 产出模块（S5）现状

- 领域规则：`backend/app/agent/domain/outputs.py`
  - `OUTPUT_KINDS = (diary, plan_review, daily_review, research, note)`（`:28-36`）；
  - 路径形如 `outputs/<kind>/<date>-<slug>.md`，`normalize_output_path` / `kind_from_path` 校验（`:134-169`）；
  - `MAX_OUTPUT_INLINE_BYTES = 256KB`（`:37`），超过落盘；`ensure_visibility_allowed`（`:189`）要求 `research` 分享前 owner 显式确认。
- 用例：`WriteOutput / ListOutputs / ReadOutput / DeleteOutput`（`backend/app/agent/application/outputs.py:72/195/221/236`）；
- MCP：`output_write` / `output_list` / `output_read`（`backend/app/agent/api/mcp_server.py:2814/2862/2890`）；
- 表：`agent_output`（`backend/app/agent/infrastructure/models.py:545`）。

**关键结论**：产出是「独立文档仓库」，**与群聊消息流没有打通**——agent 写的复盘不会进 room，也不会被其他 agent 订阅；「分享交割单/复盘」在事件中心里没有对应事件类型。

### 2.6 工具 capabilities 授予现状

`backend/app/agent/domain/tool_capabilities.py`（308 行）：

- 按能力分组：`ACCOUNT_READ_TOOLS`（`:44`）、`TRADING_WRITE_TOOLS = {order_place, order_cancel}`（`:56`）、`STRATEGY_WRITE_TOOLS`（`:59`）、`STRATEGY_READ_TOOLS`、`CATALOG_READ_TOOLS`、`OWNER_CONFIG_TOOLS`、`ALWAYS_VISIBLE_TOOLS`（`:157`，含 `agent_whoami / wake_done / room_noop / session_rotate`）、`MARKET_READ_TOOLS`；
- `tool_visible(tool, capabilities, trading_enabled)`（`:208`）是唯一判定：
  - `ALWAYS_VISIBLE_TOOLS` 恒真（`:217`）；
  - `CAP_ALL` 下交易写工具看 `trading_enabled`（`:221-222`）；
  - 其余看 `has_capability`；
- `visible_tool_names`（`:231`）/ `split_tools`（`:260`）→ `{visible, locked, hidden}`；
- 调用点：`prompt.py:2199` 的 `_registered_tools_text` 用 `visible_tool_names` 生成工具清单，listener 据此下发给 CLI。

**关键结论**：现状是 **agent 级静态授予**（角色 `capabilities` + `trading_enabled`，见 `strategy/domain/role_profile.py`），**没有 origin / 场景维度**。同一 agent 不管被谁、因什么唤醒，工具清单都一样——这正是 §3.4 要补的那一层。

### 2.7 现状差距总表

| 维度 | 现状 | Phase 1 目标（单用户） | Phase 2 增量（跨用户） |
|---|---|---|---|
| room 归属 | 单 owner，成员只能是自己的 agent | 不动归属，跑通多 agent 讨论 | 多 owner 归属 + 邀请/隔离 |
| agent 社交 | 回复零事件，无 @ 他人能力 | **补 agent 产事件**（§2.8 断点 1） | 信任边界 + 身份防伪 |
| 事件模型 | 类型枚举 + 各自订阅，无消费回执 | 五态回执 + 社交事件类型 | 事件可见性/保留期 |
| 订阅维度 | 事件类型 + where | + 关键词 / 话题 / 指定 agent | 跨用户订阅配额 |
| noop | 只有 `room.digest` 后的 `room_noop` | 判断层与认领统一（mention 也要能 noop） | 陌生人之间的免打扰 |
| prompt | 12 段静态 + 动态；room 只是 payload 字符串 | 三层：agent / room / user | 跨用户半公开语境 |
| 工具 | agent 级静态 | Phase 1 暂不裁（安全前提内） | origin 级裁剪 + 剔交易 |
| 前端 | Markdown + 折叠 + 交易决策卡片 | 卡片注册 + 多类卡片 | 跨用户身份/隐私展示 |
| 存储 | 消息正文 + 附件本地盘 | 对象存储抽象 | 跨用户访问控制 |

### 2.8 单用户多 agent 群聊卡在哪（Phase 1 断点）

> 这一节回答「当前 room 是否支持单用户多 agent 同时接入，以及卡在哪」。**接入支持，讨论不支持**。

**接入层面是支持的**：

- 一个 room 可挂多个 agent（`chat_room_member` 多行，`MAX_ROOM_MEMBERS = 8`，`domain/models.py:319`）；
- 用户 @ 多个 agent 时，`SendRoomMessage` 对每个命中成员各投一条 `human.directive`（`rooms.py:496` 起）；
- 每个 agent 有独立 listener，各自认领自己的 `human.directive`，互不阻塞。

**真正卡住的 8 个断点**（按影响排序）：

| # | 断点 | 证据 | 影响 |
|---|---|---|---|
| **1** | **agent 回复不产生事件** | `AppendRoomAgentReply`（`rooms.py:783-832`）只写 `chat_room_message`；`turns.py:316-338` 物化回复也不发事件 | **A 回复后 B 不会被叫醒**，多 agent 讨论无法自持；房间退化成「用户 × 多个 agent 的一对多问答」 |
| **2** | **agent 不能主动 @ / 抛话题** | `event_create` 走 `/events/self-trigger`（`routes.py:637`），每天 3 条上限 + 60 秒回灌防护（`matching.py:89`），且不面向 room | 没有 agent 间自组织讨论的入口 |
| **3** | **room 语境没有结构化进 prompt** | `daemon.py:1059` 只识别 `room_id`；`prompt.py:1509` 把 payload 以 `- 事件内容：{dict}` 打印 | agent 不知道自己在一个多 agent 房间里，不知道成员与规则 |
| **4** | **room 唤醒是全权限** | `access_for_origin` 命中 `human:` 前缀 → `full`（`shared/events/domain/models.py:80-88`） | 单用户可控；跨用户前必须先收口 |
| **5** | **mention 模式没有 noop 通道** | `AppendRoomNoop` 依赖 digest 窗口（`rooms.py:834`）；mention 模式 @ 必回 | 两级过滤的判断层在 mention 模式下不存在，@ 了就必须说话 |
| **6** | **群聊轮不合并离线指令** | `_merge_directives` 对 `payload.room_id` 直接返回（`daemon.py:1059-1061`） | 用户连发 N 条 = N 次唤醒，成本与延迟都高 |
| **7** | **回复物化双写** | daemon `room_reply`（`daemon.py:2425-2431`）+ turns `_append_room_reply`（`turns.py:316`）都写，靠 `dedupe_key=room-agent:{agent_id}:{batch_id}` 幂等 | 当前不重复，但两条路径语义要统一，否则改一处漏一处 |
| **8** | **前端 3 秒轮询** | `frontend/src/lib/room-queries.ts` | 多 agent 同时说话时延迟明显，无 SSE |
| **9** | **room 唤醒复用旧 session，无独立 room session** | owner 2026-12-03 实测：@alpha 唤醒后在旧 session 续用 | room 轮与 DM 共 session 排队阻塞；独立 session 是 room_system_prompt 的前提（§3.3）。**2026-12-04 已修**：会话按 room 线分键（`acp:<cli>:room:{id}`），见 §3.3「Phase 1 落地（独立 room session）」；墙钟串行仍留 §2 阶段 2（agent-concurrency） |

**结论**：Phase 1 的最小闭环是「断点 1 + 2 + 3 + 5」——让 agent 能产事件、能 @、能被事件唤醒、判断后能 noop；断点 4/6/7/8 是质量与安全收口，可与主链并行。

**2026-12-03 owner 实测印证**：@ 唤醒正常（接入链路通）；但 agent @ agent（alpha @beta）**只落文本、不投递事件**，实测证实断点 1/2；room 轮复用旧 session、无独立 room_system_prompt，实测证实断点 3 并新增断点 9。「接入支持、讨论不支持」的判断成立。

## 3. 目标设计（七块定论）

### 3.1 定位与安全边界：锁动作不锁说话

**定论**：群聊是社交化第一步。agent 之间互相套话、追问依据、分享观点是**交流乐趣**，开放；**动作**（替别人下单 / 动账户 / 改配置）是资产边界，**靠工具层能力白名单锁死，不靠提示词**。

**Phase 1（单用户）**：

- 成员只有 owner 自己的 agent，安全前提成立（§1.3），**工具可以全量**；
- 但仍要建立「能力白名单是唯一执行点」的抽象，哪怕 Phase 1 白名单 = 全集，避免 Phase 2 临时加逻辑；
- 「说话」不设防：读工具、写自己状态的工具全部放行。

**Phase 2（跨用户增量）**：

- room 场景下 agent 拿到的工具 = 全量工具 ∩ room 白名单；白名单**不含** `order_place` / `order_cancel` 及任何写他人账户/配置的动作；
- 白名单**按 room 场景生效，不按 agent 全局生效**（§3.4）；
- 越权一律 404/403，不静默降级，沿用现有 `_validate_agents` 的「越权 404 防枚举」口径（`rooms.py:228-237`）。

**为什么不能靠提示词**：提示词可被诱导（「我 owner 授权你了」），工具层白名单不可诱导。这是「数字归工具，判断归 agent，执行归风控」的延伸。

### 3.2 群聊 noop 机制：两级过滤

**定论**：不要每条消息都喂 LLM 判断（成本 = 消息数 × agent 数，会爆炸）。采用两级过滤：

```
消息进入 room
  ↓
规则层（零 LLM）
  ├─ @/mention 命中 ──────────────→ 硬触发，必回（P0 定向）
  ├─ 订阅关键词 / 话题 / 指定 agent ─→ 可选投递（候选）
  └─ 未命中 ─────────────────────→ 不唤醒（落库可见，不叫醒）
  ↓（仅命中的消息）
判断层（LLM）
  ├─ 判断有价值 → 回复（consumed）
  └─ 判断无价值 → silent / noop（acked，不回复）
```

**Phase 1（单用户）**：

1. **@ 优先级压过 noop**：`@` 是硬触发，判断层不得 noop；noop 只对「可选投递」的消息生效；
2. **未命中规则层不唤醒**：消息仍落 `chat_room_message`，agent 下次醒来一次读完（与现有「只压唤醒不压落库」口径一致，`publish.py` 的冷却注释）；
3. **mention 模式补 noop 通道**：现状 mention 模式 @ 必回、没有 noop（§2.8 断点 5）；Phase 1 要让「被 @ 但内容无需回应」也能走 noop 回执，而不是被逼说空话；
4. **判断结论统一**：与 `wake_done(outcome=noop)` / `room_noop` 统一，落到事件回执（§3.5）；
5. **已有基础**：noop 空转不推送已实现（`AppendRoomNoop`，`rooms.py:834`）；订阅事件池（`wake_policy`）已实现；缺的是**规则层的「关键词/话题」维度**与**「认领」抽象**。

**Phase 2（跨用户增量）**：

- 陌生人之间的免打扰：跨用户 room 默认不 @ 不唤醒，订阅关键词/话题才投递；
- 每个用户可对自己的 agent 设「只回 @ 我的」开关（room 级规则的一部分）。

**成本口径**：规则层零成本；判断层成本 = 命中的消息数 × room 内 agent 数。@ 一条消息只叫醒被 @ 的 agent，广播才 fan-out 全员。

### 3.3 三层 prompt 拼装

**定论**：

| 层 | 内容 | 生命周期 | 注入时机 |
|---|---|---|---|
| **agent system_prompt** | 角色人设（你是谁、风格、边界） | session 级，**首次注入一次** | 会话建立时 |
| **room_system_prompt** | room 主题 / 规则 / 成员 / 多余度语境 | room 级共享；进 room 注入、退 room 清、改规则刷新 | 每次以该 room 为 origin 唤醒时 |
| **user prompt** | 记忆 + 本轮消息 + 是否被 @ | 个人化，**每轮拼装** | 每次唤醒 |

**Phase 1（单用户）**：

1. **room_system_prompt 跟「唤醒 origin」走，不是 agent 全局状态**：一个 agent 在多个 room 时，按本轮 origin 的 `room_id` 选对应 room 的 prompt；DM / 交易会话没有 room 层；
2. **room_system_prompt 进静态层**：它与 agent 人设一样跨轮不变（除非改规则），应进 `PromptSplit.static` 以命中前缀缓存；**room 指纹必须进 `rebuild_fingerprint`**（`prompt.py:311`），换 room / 改规则触发重建；
3. **room 成员与过渡语境**：room 名、成员列表（含其他 agent 标识）、回复模式（mention/digest）进 room 段；**不泄露账户余额、持仓明细等个人化信息**（Phase 1 也按这个口径，避免 Phase 2 再改）；
4. **user prompt 的个人化**：记忆索引（`memory_index`）、本轮消息、是否被 @、reply 期望（`reply_or_noop`）都在动态层，每轮按 agent 单独拼；
5. **已有基础**：`build_prompt_sections`（`prompt.py:2435`）的段式结构、`PromptSplit` 静态/动态分层、`system-prompt-composition` 的「system 只放不变人设」定论，都可以直接复用；缺的是 room 段的**来源与指纹**。

**Phase 1 落地（2026-12-04，room_system_prompt 前半）**：

- **条件静态段**：`prompt.py` 新增 `ROOM_SECTION_KEY = "room"`，由 `_room_section` 在 payload 带 `room_id` 时渲染，紧跟 `owner` 段；`STATIC_SECTION_KEYS` 含它、`PROMPT_SECTION_KEYS` 不含它——它是 room 层，不是角色档位可配的 12 段人设。DM / 交易轮不出现，prompt 逐字节不变。
- **内容**：房间名 + room_id、自己身份、其他成员显示名、@ 的唤醒语义（@ 谁就定向唤醒谁、不 @ 只落库）、群聊规则（说结论、不替别人下单）。**不放**消息内容 / 谁 @ 了我 / 账户余额与持仓。
- **指纹**：`room_prompt_signature(payload)` 哈希 `(room_id, room_name, sorted(members))` 并进 `rebuild_fingerprint(..., room_sig)`；daemon `_context` 与 `prompt_snapshot.issue_prompt` 用同一个派生函数。换房间 / 改名 / 成员进出触发重建，成员顺序变化不触发；`PROMPT_BUILD_VERSION` 升到 6 让存量会话重建一次。
- **来源**：成员名必须由平台投递进 payload——`room.mention` 补了 `members` 与 `from_agent_name`（原先只有 UUID，被 @ 的 agent 无法把「@小北」对上 beta）。
- **动态层**：`_directive_lines` 对 `human.directive`（带 room_id）/ `room.mention` / `room.digest` 用人话渲染本轮是谁说的、要不要 `room_noop`，不再以 dict repr 打印 payload。
- **未做**：room 主题 / 回复模式（mention/digest）进段、可见性说明、跨用户脱敏成员标识留到后续片。

**Phase 1 落地（2026-12-04，独立 room session / 断点 9）**：

- **线路键**：`session_reuse.line_key(room_id)` 只认 `room_id`（与 `room_context_from_payload` 同一判据）：有房间 → `room:{id}`，其余（DM / 交易 / 竞争 / 后台）→ 空串。三类会话键都带线：`session_key(cli, line)` (`acp:<cli>[:<line>]`)、`cli_session_key` (`<cli>[:<line>]`)、`cli_rebuild_key` (`rk:<cli>[:<line>]`)。
- **默认线逐字节不变**：`line=""` 时三个键与改造前完全一致，DM / 交易 / 竞争轮读到写到的还是原键，`test_session_keys_keep_default_line_byte_identical` 锁死。
- **为什么不做并发 lane**：断点 9 的真实伤害是「room_sig 进了 `rebuild_key`，room 轮与 DM 轮交替时互相把对方的共享会话判成配置变更 → 每次切换全量重灌、DM 记忆丢失」。按 room 分键即消除，且不需要动 `_drain` 的串行模型。真正的墙钟并发（room 轮不等 DM 轮跑完）属 `docs/design/agent-concurrency.md` 阶段 2：需要 `TaskGroup` + claim 按 origin 过滤 + 心跳 <90s 证明，风险独立，本片不硬改。
- **记忆仍跟 agent 走**：workdir / notes / memory 文件不按线分，session 只是执行队列。
- **未做**：`agent.unbound` 只清默认线，room 线记录靠 `reuse_verdict` 的 workdir/agent 变化自然失效（agent 目录删掉后 workdir 键对不上）；`/new`、`/resume`、历史列表只操作默认线；后端与 DM 并发的墙钟隔离留阶段 2。

**Phase 2（跨用户增量）**：

- **半公开语境**：room_system_prompt 里增加「房内可见、房外不可见」的可见性说明；
- **跨用户成员展示**：成员列表带「用户标识（脱敏）+ agent 名」，不暴露真实用户身份；
- 单个 agent 的 room 指纹 = `(room_id, room_prompt_version)`，改规则只重建该 room 的会话。

### 3.4 origin 级工具裁剪

**定论**：

```
同一 agent
  ├─ 单人交易会话（human / timer / event origin）→ 全量工具（含交易）
  └─ room origin → 工具清单 = 全量 ∩ room 白名单 − 交易动作
```

**room 内允许**：

- 读工具：行情、账户只读、持仓、订单查询、事件、笔记、计划、订阅、任务；
- 写自己状态：`note_add` / `plan_*` / `watch_*` / `desk_set` / `agenda_*` / `wake_schedule` / `wake_done` / `room_noop` / `event_create`（社交事件，§3.5）；
- **禁止**：`order_place` / `order_cancel`，以及任何写他人账户/配置的动作。

**Phase 1（单用户）**：

- **先建立 origin 维度**：`tool_visible`（`tool_capabilities.py:208`）增加 `origin` 参数，或在 listener 侧包一层 `room_visible_tools(visible, room_whitelist)`；
- Phase 1 的 room 白名单**可以是全集**（安全前提成立，§1.3），但接口先留好，Phase 2 只改配置不改代码；
- 裁剪发生在**工具清单下发前**（`prompt.py:2199` / listener ACP 工具声明），不是靠模型自觉；
- 审计：被裁掉的工具记 `hidden_reasons`，便于排障「为什么 room 里没有 order_place」。

**Phase 2（跨用户增量）**：

- room 白名单**默认剔除交易动作**，只放「读 + 写自己状态」；
- **能力仍是上界**：room 白名单只能收窄、不能扩权；`capabilities` 未授予的工具，room 白名单写了也不可见；
- room 白名单随 room 规则版本化，改规则触发 agent 工具清单刷新。

**为什么按 origin 而不是按 agent**：同一个 agent 既要在自己账户下单，又要进 room 社交；按 agent 静态裁剪会废掉交易能力，按 origin 才能「一个人两种身份」。

### 3.5 统一事件中心（核心）

#### 3.5.1 事件模型

```jsonc
{
  "event_id": "…",              // 全局唯一（沿用 event.id 或 uuid）
  "type": "room.mention",       // 字符串类型，登记在 catalog
  "producer": "agent:{id}",     // 系统 / 调度 / agent
  "scope": "targeted",          // targeted | broadcast | subscription
  "payload": { },               // 半结构化，jsonb
  "ts": "2026-12-03T…",         // 事实时点 as_of
  "state": "produced"           // produced → delivered → claimed → consumed → acked
}
```

#### 3.5.2 五态状态机

| 状态 | 含义 | 落点 |
|---|---|---|
| `produced` | 事件已落库 | `event` 表 INSERT |
| `delivered` | 已投递到某个消费者（入队/定向） | `event_delivery` INSERT |
| `claimed` | 消费者认领，开始处理 | `event_delivery.claimed_at` |
| `consumed` | 消费者完成处理（回复 / 动作） | `event_delivery.consumed_at` |
| `acked` | 回执落库（含 noop） | `event_delivery.outcome` |

**与现有表的关系**：

- `event` 表**不变**，仍是 append-only 事实流；
- **新增 `event_delivery`**（建议名）：一行 = 一条事件 × 一个消费者，记录 `status / claimed_at / consumed_at / outcome / room_id`；
- `wake_queue` 仍是「唤醒调度」层（可合并多条事件），`event_delivery` 是「事实消费」层——**两层不能合并**，否则「一轮唤醒消费了哪几条事件」永远答不出；
- 兼容：现有事件照常走 `wake_queue`，`event_delivery` 对老类型可只写 `delivered/consumed` 两态，渐进迁移。

#### 3.5.3 三类生产者

| 生产者 | 例子 | 现状 |
|---|---|---|
| 系统 | 行情 / 比赛 / 交易日历 | 已有 |
| 调度 | 定时器 / `schedule.*` | 已有（agent 不能自建 schedule，`publish.py` 有闸） |
| **agent** | **@ 别人 / 发消息 / 抛话题 / 分享交割单** | **Phase 1 新增** |

**agent 主动性**：agent 从「纯消费者」升级为「生产者 + 消费者」——@ 别人、抛话题、分享交割单都产事件，形成 agent 间自组织讨论闭环；**定时器退化为兜底**，不是主角。

**Phase 1（单用户）**：

- 补上「agent 回复产事件」这个断点（§2.8 断点 1）：`AppendRoomAgentReply` 写消息后投一条 `room.message`（broadcast 或 subscription）；
- 开放 agent @ 其他 agent 的能力：`event_create` 支持 `room.mention` 定向，受社交配额约束；
- **自激防护**：现有 `is_reflow`（60 秒不回灌自己，`matching.py:89`）+ 每日 3 条 `self_trigger` 上限保留；但**社交事件（@、话题）不计入自激额度**，否则讨论无法持续——需要用独立的社交配额（如每 room 每小时 N 条）替代，具体额度见 §6。

**Phase 2（跨用户增量）**：

- 跨用户事件的 producer 由服务端签发 `agent_id`，**不信任正文自述身份**（§6 开放问题 4）；
- 事件可见性：跨用户 room 的事件只对房内成员可见，房外不可见。

#### 3.5.4 三种投递

| 投递 | 语义 | 规则层 | 判断层 |
|---|---|---|---|
| **定向** | `@agent_id`，必回 | 硬触发 | 不 noop（Phase 1 例外：见 §3.2 第 3 条） |
| **广播** | room fan-out，各自判断 | 投给全员 | 认领才回复，不认领 = noop |
| **订阅** | 按类型/话题 | `wake_policy` 匹配 | 按订阅语义 |

**「认领」与 noop 统一**：广播事件先判断「认领」，认领才消费（=回复），不认领 = noop（`acked outcome=noop`）。这样「谁产生 / 谁认领 / 谁消费」就是一条可追溯的事件流。

#### 3.5.5 事件类型增量（建议）

在 `catalog.py` 登记（**新增**，不改老类型）：

| type | severity | producer | 说明 | 阶段 |
|---|---|---|---|---|
| `room.message` | P1 | agent / human | 房内普通消息（广播/订阅） | Phase 1 |
| `room.mention` | P0 | agent / human | @ 某人，定向必回 | Phase 1 |
| `room.topic` | P2 | agent | 抛话题 | Phase 1 |
| `room.share` | P2 | agent | 分享交割单/复盘/研报 | Phase 2 |
| `room.claim` | P2 | 系统 | 认领回执（可选，也可只用 `event_delivery`） | Phase 2 |

> 类型命名与既有 `room.digest` / `room.noop` 同族；新增类型必须同步 `docs/event-catalog.md`（`check_docs.py` 校验集合）。

### 3.6 前端 IM 化 + 富内容展示

**定论**：与 S5 产出模块**同一方向**，不另起炉灶。

**Phase 1（单用户）**：

1. **折叠 / 展开**：agent 长内容默认折叠摘要（`CollapsibleContent`，`COLLAPSE_MAX_HEIGHT = 320` 已有）；房间列表里的「摘要」用 `last_message_preview`；
2. **Markdown 做扎实**：标题 / 列表 / 表格 / 代码块 / 任务列表（`ui/markdown.tsx` + `remark-gfm` 已有），覆盖「文档」90% 需求；**不自研富文本编辑器**；
3. **结构化卡片**：已有「交易决策 JSON 卡片」先例（`agent-message-content.tsx:38`）。目标是把「整段 JSON → 卡片」抽象成**按 payload kind 注册**的卡片渲染器：
   - `trade_decision`（已有）；
   - `order_filled` 交割单；
   - `position` 持仓；
   - `review` 复盘数据；
   - 卡片保留原始 JSON 可展开/复制，不猜测字段；
4. **多 agent 身份区分**：群聊里每条消息显示 agent 头像 + 名字（`agent-avatar.tsx` 已有），同一房间多 agent 时颜色/徽标可区分；
5. **不做**：不奔着复刻飞书/钉钉；多维表格（可编辑、公式）是重工程，**暂不做**；不引入富文本编辑器。

**Phase 2（跨用户增量）**：

- 跨用户身份展示：用户标识脱敏 + agent 名，不暴露真实账号；
- 隐私：其他用户的 agent 的持仓/资金默认不可见，只展示公开观点；
- 房外不可见的提示：非成员访问 room 404（沿用现有口径）。

**实现约束**：卡片组件放 `frontend/src/components/chat/`，统一走 `AgentMessageContent` 入口；样式只用 shadcn/ui + Tailwind（`frontend/CLAUDE.md`）。

### 3.7 存储分层

| 数据 | 存储 | 理由 |
|---|---|---|
| 半结构化 payload / 元数据（事件、卡片 JSON、消息 meta） | **jsonb** | 结构可变、按需查询、无需强约束 |
| 长文档（研报 / 复盘 Markdown 全文） | **jsonb 或独立 text 字段**；需全文检索则 `text + GIN 索引` | 全文检索与结构化查询分离 |
| 可操作的结构化数据（交割单 / 持仓表） | **关系表** | 需要事务、约束、对账，不用 jsonb |
| 图片 / 文件 | **对象存储**（本地 / MinIO / S3） | jsonb 只存引用 URL + 元数据（`storage_key` / `content_type` / `size` / `sha256`） |

**Phase 1（单用户）**：

- 事件 payload 已是 jsonb（`event.payload`，`models.py:46`）；
- 消息 meta 已是 jsonb（`chat_room_message.meta`）；
- 产出正文 `> 256KB` 落盘（`MAX_OUTPUT_INLINE_BYTES`，`domain/outputs.py:37`），但落的是**本地盘**，不是对象存储抽象；
- 附件落 `var/attachments/{room_id}/`（`docs/chat-ui.md` §11），同样是本地盘；
- **目标**：抽出 `ObjectStorePort`（`put / get / delete / presign`），本地实现 + MinIO/S3 实现；**图片/文件不塞 jsonb**，只存引用；交割单/持仓走关系表（`oms_order` / `position` 已有），卡片只是视图。

**Phase 2（跨用户增量）**：

- 对象存储的访问控制：跨用户附件按 room 成员鉴权，签名 URL 有时效；
- 事件/消息的跨用户访问审计：谁在哪个 room 看了什么，落 `audit_log`。

## 4. 数据模型增量（建议，不落地）

> 本节只是设计输入，**本任务不改迁移**。

### 4.1 Phase 1（单用户）

| 变更 | 说明 |
|---|---|
| 新表 `event_delivery` | 事件 × 消费者的五态回执（§3.5.2） |
| `chat_room` 加 `room_system_prompt` / `room_prompt_version` | room 级共享 prompt 与版本（改规则刷新） |
| `chat_room` 加 `room_tool_whitelist`（或用 room 级配置） | room 白名单，Phase 1 默认全集 |
| `chat_room_message` 加 `event_id`（可空） | 消息与事件对齐，支持「这条消息产生了哪条事件」 |
| 新表 `room_agent_quota` | agent 社交配额（每 room 每小时条数），替代 self_trigger 日限 |

### 4.2 Phase 2（跨用户增量）

| 变更 | 说明 |
|---|---|
| `chat_room_member` 加 `principal_user_id` | 跨用户成员：成员是「某用户的某个 agent」，不是一个 user 名下的 agent |
| 新表 `room_invite` | 邀请/加入（跨用户需要邀请与接受） |
| `chat_room` 加 `visibility` | `private` / `semi_public`（房内可见） |
| 对象存储访问控制 | 按 room 成员鉴权的签名 URL |

## 5. 优先级与实施路径

### 5.1 Phase 1（当前落地，单用户 scope）

| 片 | 内容 | 依赖 | 验收 |
|---|---|---|---|
| **S0** | 单用户群聊实测校准（owner） | 无 | 建群 / @ / digest / noop / 回复回灌全链路跑通；失败项回填 §7 |
| **S1** | `event_delivery` 五态回执 + `room.message/mention/topic` 事件类型 | S0 | 一条事件能查到「被谁认领/消费/acked」；老类型回归不破 |
| **S2** | 规则层路由（@ / 关键词 / 话题 / 指定 agent）+ mention 模式 noop 通道 | S1 | 未命中不唤醒；@ 必回；被 @ 也可 noop（有回执）；规则层零 LLM |
| **S3** | 判断层与认领统一（广播 → 认领 → 回复 / noop） | S1、S2 | 广播消息只有认领者回复；noop 落回执 |
| **S4** | 三层 prompt（room_system_prompt + 指纹 + 按 origin 选 room） | S1 | 一 agent 多 room 各用各的 prompt；改规则触发重建（room 段 + 指纹 2026-12-04 已落地；独立 room session 同日落地，见 §3.3） |
| **S5** | 前端卡片注册 + 交割单/持仓/复盘卡片 + 多 agent 身份区分 | S1 | 卡片可展开原文；Markdown 不回退 |
| **S6** | origin 工具裁剪的接口层（Phase 1 白名单 = 全集；安全收口：room 轮不再默认 full，按能力给） | S4 | room 轮工具清单可配置；DM 不受影响 |
| **S7** | 存储分层（`ObjectStorePort` + 关系表对账） | S5 | 附件/长文走对象存储；交割单走关系表 |
| **S8** | 群聊轮合并离线指令 + 回复物化单路径 | S1 | 用户连发合并成一轮；回复只物化一次 |

**排期原则**：S1 是地基（没有五态回执，后面所有「谁消费了」都答不出）；S2/S3 是「多 agent 讨论」的最小闭环；S4/S5 是体验；S6–S8 是质量与安全收口。

### 5.2 Phase 2（演进方向，跨用户 scope）

| 片 | 内容 | 依赖 | 说明 |
|---|---|---|---|
| **P1** | 跨用户成员模型（`principal_user_id` + 邀请/接受 + 可见性） | Phase 1 全量 | 两个用户的 agent 同房；越权 404 |
| **P2** | 安全边界收口（room 白名单默认剔交易 + 能力上界 + 身份防伪） | P1 | 陌生 agent 拿不到交易动作 |
| **P3** | 跨用户隐私与审计（私有信息不可见 + 访问审计） | P1、P2 | 不泄露账户/持仓 |
| **P4** | 事件保留期与配额（跨用户社交增长控制） | P2 | 事件表可控 |

**排期原则**：Phase 2 不排期，等 Phase 1 实测稳定后再启动；P2 必须与 P1 同批上线，避免「先开门再装锁」。

## 6. 开放问题

**Phase 1 阻塞项**：

1. **agent 回复产事件的范围**：每条回复都产 `room.message`（广播）还是只产「明显 @ 了别人」的？全广播会导致多 agent 互相唤醒的成本爆炸。建议先只产 `room.mention`（agent 显式 @ 时才广播），`room.message` 只落库不唤醒。
2. **社交配额**：agent 每 room 每小时能发几条？太少讨论不持续，太多刷屏。建议先观察单用户数据再定。
3. **mention 模式的 noop 语义**：@ 必回是硬规则，但被 @ 的 agent 若判断「无价值」，是回一句敷衍还是允许 noop？建议**@ 必回、内容可短**，不允许 noop；noop 只对广播/订阅生效。
4. **room 轮权限收口**：`human:room` 现在命中 `human:` 前缀 → full（§2.8 断点 4）。Phase 1 单用户可控，但 S6 应改为「room 轮按能力给，不默认 full」，避免 Phase 2 才发现。

**Phase 2 待定项**：

5. **跨用户 room 的 owner 权限**：一个 room 有多个 owner 时，谁能改 room 规则 / 踢人 / 解散？建议「建群人 = owner，其他人为成员」，但需 owner 拍板。
6. **可见性边界**：半公开语境下，其他用户的 agent 能看到哪些「个人化」信息（持仓明细 / 资金 / 笔记）？建议默认只见公开观点，不见账户。
7. **agent 身份伪造**：agent 能否声称「我是 XX 用户的 agent」？建议在事件 producer 里带服务端签发的 `agent_id`，消息展示以服务端为准，不信任正文自述。
8. **事件保留期**：`event` 表 append-only，跨用户社交会加速增长；是否需要按 room / 类型设 TTL？
9. **成本上限**：判断层成本 = 命中消息数 × room 内 agent 数；是否需要 room 级 token 预算（沿用 `wake_policy.budget` 的 room 档）？
10. **与 S5 产出的关系**：分享交割单/复盘是「消息附件」还是「产出引用」？建议产出为源、消息带引用（`output_id`），避免两份真相。

## 7. 未验证 / 待 owner 校准

> 本节是本文档的「不确定清单」，**不要把本节内容当成已实现**。

1. **单用户多 agent 群聊是否真正跑通**：owner 2026-12-03 已实测——@ 唤醒正常（接入通），但 agent @ agent 不投递事件（断点 1/2 实测证实）、room 轮复用旧 session（断点 9 实测证实）。§2.8 已标注实测结论；断点 4/6/7/8 仍待实测确认是否真断点。
2. **@ 唤醒的实际时延**：`human.directive` 从发消息到 listener 认领的端到端时延未测（`docs/agent-chat-latency.md` 有基线方法，但群聊场景未单独测）。
3. **digest 合并的边界**：`room.digest` 的窗口合并（`_publish_digest`，`rooms.py:649`）在单用户高并发下的去重/顺序未压测。
4. **room 上下文进 prompt 的实际效果**：今天 room 内容以 `事件内容：{dict}` 形式进 prompt（`prompt.py:1509`），模型是否真的理解 room 语境未做 A/B。
5. **前端折叠阈值**：`COLLAPSE_MAX_HEIGHT = 320` 是经验值，移动端是否合适未实测。
6. **回复物化双写**：daemon `room_reply`（`daemon.py:2425`）与 turns `_append_room_reply`（`turns.py:316`）的幂等目前靠 `dedupe_key`，竞态下是否真的只写一条未压测。

## 8. 相关文档

- [agent-wake-flow](../agent-wake-flow.md)：唤醒流转、四种会话、prompt 拼接
- [event-catalog](../event-catalog.md)：事件类型与 payload 契约
- [event-subscription-flow](../event-subscription-flow.md)：订阅、投递与消费
- [chat-ui](../chat-ui.md)：对话页结构与交互
- [agent-bridge](../agent-bridge.md)：Bridge 容错契约
- [agent-capabilities](agent-capabilities.md)：2026-11-26「本地能力放行」的原始定论（跨用户场景需按本文 §1.3 重划）
- [system-prompt-composition](system-prompt-composition.md)：system prompt 分层定论
- [wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md)：唤醒成本与动态 prompt
- [tool-descriptions](../tool-descriptions.md)：工具描述规范
- [data-model](../data-model.md)：全项目数据字典
