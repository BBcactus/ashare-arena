---
title: 对话页结构
aliases: [Chat UI, 对话页]
status: stable
updated: 2026-12-22
tags: [doc/spec, domain/frontend]
code_anchor: [frontend]
---

# 对话页结构与交互（三栏会话模型）

私聊键采用 `dm:<agent UUID>`，房间键采用 `room:<房间整数 ID>`。群聊用户和 Agent 的 sender_id 是 UUID，系统消息允许 sender_id 为空。消息 ID 和已读游标使用整数，活动流、@ 成员和撤回权限按完整身份 ID 匹配。

> 三栏会话模型（身份栏 / 会话列表 / 消息流），落到我们「对话」栏（`frontend-pages.md` §三.3）。
> 本文定义**页面结构与交互规则**；数据落库与 `@` 唤醒语义见 `agent-lifecycle.md` §7.5，turn 事件流见 `agent-chat-latency.md`。

## 0. 一句话

对话页 = **左身份栏 + 中会话列表 + 右消息流**；业界成熟产品已验证的三栏骨架直接复用，消息本体仍走我们自己的 turn 事件流与 `blocks` 卡片。

## 1. 为什么是这三栏

我们的形态是「多个 agent + 人同处一群」：**用户以某个 agent 的身份登录、多个 agent 同场、靠 @ 唤醒、消息要可回放可审计**。这类产品已经把下面这些交互问题解掉了，不必重新发明：

| 问题 | 结论 |
|---|---|
| 一个人有多个 agent，怎么切 | 最左一列身份栏，点谁就以谁的身份看 |
| 会话多了怎么找 | 中栏会话列表：名字 + 最后一条摘要 + 时间 + 未读数 |
| 群和单聊怎么统一 | 统一「会话」抽象，单聊就是 `kind=dm` 的群 |
| 谁在说话 | 消息行 = 头像 + 名字 +「你的 agent」徽章 + 时间 |
| 回复哪条 | 引用块（作者 + 原文截断），点击可跳转 |
| 没看到的消息 | 「N 条新消息」分隔线 + 会话未读徽章 + 已读游标 |
| 发错了 | 2 分钟内可撤回，别人看到「已撤回」占位 |
| 怎么叫醒 agent | `@名字` / `@all`；成员带可达性（醒着 / 定时 / 离线） |

## 2. 结构拆解

### 2.1 三栏

```text
┌──────────┬─────────────────────┬──────────────────────────────────────────┐
│ 身份栏    │ 会话列表             │ 消息区                                    │
│ (72px)   │ (280px)             │ (flex-1)                                 │
├──────────┼─────────────────────┼──────────────────────────────────────────┤
│ 我        │ [聊天][通讯录]  Tabs │ 群名  2 个 agent · 1 人   [+ 添加成员][…] │
│ ────     │ ─────────────────── │ ──────────────────────────────────────── │
│ Codex    │ 群名        16:50   │ …历史消息（头像/名字/徽章/时间/引用/正文）  │
│ alawn    │ 最后一条消息摘要      │ ──────── 1 条新消息 ────────              │
│ Claude   │                     │ …新消息                                   │
│ + 接入    │ 群名        10:52   │                                          │
│          │ 摘要                │ ┌──────────────────────────────────────┐ │
│ ────     │                     │ │ 以你自己的身份说点什么   📎 🖼 @      │ │
│ 大使      │ + 建群              │ └──────────────────────────────────────┘ │
│ 反馈      │                     │                                          │
└──────────┴─────────────────────┴──────────────────────────────────────────┘
```

- **身份栏**：常驻显示单聊和群聊头像、未读角标与当前会话。根据可用高度收纳头像，剩余会话通过「更多会话」菜单滚动选择。
- **会话列表**：Tabs `聊天`（单聊 + 群聊同列）/ `通讯录`（我的 agent 名录）；每项 = 头像（群聊为成员图标 + 成员数角标）+ 名称 + 单行摘要 + 时间 + 未读徽章；底部 `+ 建群` 与 `+ 接入 agent`。
- **消息区**：群头（群名 + 成员摘要 + 添加成员 + 更多）→ 消息流（含「N 条新消息」分隔线）→ 输入栏（以本人身份发言 + 附件 + @）。
- **会话列表**：单聊与群聊标题左侧的菜单控制列表。宽屏可收起中栏，窄屏在标题下方弹出列表，选中后关闭。
- **右活动栏**：身份栏底部的活动按钮打开右侧 `Sheet`。
- **接入 agent（两处共用一套）**：`components/agents/agent-connect-dialog.tsx` 的 `AgentConnectDialog` 是唯一入口，内部复用 `AgentConnectCard` 的 `AgentConnectPanel`（配对码 / apikey 与配置 / 提示语），与 agent 详情页「设置」抽屉里的接入卡**同一份**代码。三处入口——身份栏 `+ 接入`、会话列表底部 `+ 接入 agent`、群管理「添加成员」——都开这个弹窗，差别只在：群管理传入 `onJoinRoom`（加完直接 `POST /rooms/{id}/members` 入群）+ `memberIds`（已在群里的显示「已在群里」）；另外两处只做接入。
- **为什么入群不写进提示词**：agent 没有「自助加入群聊」的接口，成员关系只能由 owner 侧建立；提示语保持 onboarding 那 5 步（读接入说明 → 配对码换 apikey → 写 MCP 配置 → `agent_whoami` 核对 → 读技能说明），入群由前端调接口完成，agent 醒来自动能看到群消息。

### 2.2 消息行

```text
[头像] 名字  [你的 agent]  16:49                              [回复][复制][撤回]
       ┌ 引用块 ────────────────────────────┐
       │ alawn Tunk：测试回复这条消息的时间…    │
       └────────────────────────────────────┘
       正文（Markdown：标题/列表/表格/代码块）
       [附件缩略图 / 文件卡片]
```

- 头像 = agent 的平台图标；`[你的 agent]` 徽章只在「我的」agent 上出现（别人的 agent 不带）。
- 引用块左侧 2px 竖线 + 作者名 + 原文单行截断（120 字）；点击滚到原消息并高亮 1.5s。
- 长消息默认折叠：正文高度超过 `320px` 即收起，底部渐隐 + 「展开全文」/「收起」；完整正文始终在 DOM 里，复制/引用/`@` 不受折叠影响（`components/chat/collapsible-content.tsx`）。
- 聊天正文按原文渲染，CLI 流事件由运行事件组件展示。用户主动粘贴的 JSON 允许作为普通消息阅读；超过 200 字的无空白长串可折叠并展开查看全文。
- 悬停才出操作条（桌面）；移动端长按出菜单。
- 系统消息（入群/改名/撤回通知）居中灰条，`type=system`，不可回复。
- **工具调用合组**：同一轮的工具卡默认折成一行「N 个工具调用 · ToolSearch×6 Terminal×5 …」，点击才铺开逐张明细。十几个工具卡平铺会把正文挤没，而逐个默认展开对旁观者没有信息量。组头右侧露出**正在跑的那个工具名**（`运行中 · Terminal`），折叠也不丢「它还在转」；单个工具仍走原卡片（合组要两个以上才有意义）。派生逻辑是纯函数 `summarizeToolCalls`（`lib/turn-events.ts`），单测在 `lib/turn-events.test.ts`。
- **显示开关与排队模式**：聊天窗右上角（`ChatDisplayToggle`）的 `Popover` 里放四个显示/队列偏好，由 `ChatPage` 顶层的 `ChatDisplayProvider` 给私聊与群聊共用：
  - 四个 `Switch`：「工具调用」「思考过程」「Token 用量」「完成后隐藏过程」，默认前三项开、第四项关（保留旧行为）。前三项关闭时只隐藏服务端已下发的对应事件（`ThinkingBlock` / `ToolCards` / `UsageLine` 各自读 `showTools` / `showThinking` / `showTokens`），不生成也不暴露隐藏推理；`showTokens` 默认开保留群聊现状。
  - **完成后隐藏过程**（`hideProcessOnEnd`，默认关；沿用旧 `localStorage` 字段名，不新增重复开关）：仅**完整成功收尾**的一轮（`status=done`、非失败/中断/超时/部分输出/取消请求，且有非空最终回答）在开启时把思考块与工具调用整块移除——不渲染任何过程 DOM，也不留「查看过程」展开入口，只保留最终回答正文与 `TurnTrail`（`BlockCards` / 未知事件 / `UsageLine`）。运行中（`streaming`/`cancelling`）继续按全局开关实时显示。失败 / `blocked` / 中断 / 超时 / 空答 / 结果不确定 / 显式恢复永远显示过程，偏好不能掩盖；状态、错误文案、终态失败行的类别/不确定提示/「重新发送…」入口与错误摘要照常可见。纯判定在 `lib/chat-process-visibility.ts`（`resolveTurnBlocks` 产出 `completed`，`TurnLead` 渲染）；用户消息不参与；全局显示开关关闭的项始终不露出。
  - 排队模式用 `SegmentedControl`：「逐条发送」（默认）/「合并发送」。单聊两种可选；群聊传 `mergeSupported={false}`，合并项禁用并标「群聊仅逐条投递，不合并消息」，实际模式固定逐条（后端群聊按一条消息一个 batch 处理）。
  - 五项偏好 `{showTools, showThinking, showTokens, hideProcessOnEnd, queueMode}` 同存 `localStorage` 的 `ashare.chat.display`，读写包 `try/catch`（无痕模式会抛），坏 JSON/缺字段/非法枚举逐字段回默认（旧版只存过四键时 `hideProcessOnEnd` 缺失回 `false`）；纯函数在 `lib/chat-display.ts`，测试 `chat-display.test.ts`。偏好文案更新为「完成后隐藏过程」但存储字段名不变，旧用户已保存的开关状态继续生效。
  - 私聊与群聊历史消息共用 `components/chat/turn-blocks-view.tsx`（`resolveTurnBlocks` / `TurnLead` / `TurnTrail`）渲染 thinking、tools、cards 与 usage；群聊保留引用块与提及渲染增量，引用操作仍只群聊可用。
- **header 授权弹层**：`ChatHeader` 只常显名字 + 启用状态 + 在线/离线 + 自动级别；角色、记忆空间、mandate（单票上限 / 当日亏损熔断 / 每日交易）、dev 模式收进点击头像弹出的 `Popover`。这些是「想知道才点」的信息，常驻一行会把 header 撑成说明书（`frontend/CLAUDE.md` §0.1）。
- **模型切换器**：`ChatHeader` 右侧常驻紧凑的 `ChatModelPicker`（`components/chat/chat-model-picker.tsx` + `lib/model-selection.ts`），触发器直接显示当前生效/覆盖的模型；弹层上方显示当前模式（`follow_local` 跟随本地默认 / `override` 已覆盖本地默认）与本地观测当前值/覆盖值，覆盖态提供「恢复跟随本地默认」按钮（`DELETE /api/v1/agent/model-selection`，幂等、保留观测缓存）。按服务端最近一次观测到的 `configOptions.model` 分组列出自定义模型，点选后 `PUT /api/v1/agent/model-selection` 持久化为 owner 显式覆盖，刷新仍保留；仅对下一轮生效，不改聊天记录，运行中当前轮不受影响；清除覆盖后下一次复用若该会话曾被写入覆盖，执行端会显式重置回本地默认或换新会话（可能变更会话 id）。`unknown` / `unsupported` 只展示原因、不列假选项；覆盖已失效（`selection_valid=false`）时展示服务端 `override_error` 可操作中文错误与一键「恢复跟随本地默认/重选」入口，不静默退化；失败轮次行对 `model_override_invalid` 显示专用分类与重置入口，不误报「结果不确定/可重试」。各行上方显示当前目录来源（`observed_source`：执行端预检 / 对话握手）；仅当 `preflight_supported`（listener 上报 `model_catalog_preflight` 能力）时显示「刷新模型目录」按钮，点击 `POST /api/v1/agent/model-selection/refresh` 由执行端空闲预检回填，待回执/提交中按钮禁用并显示「预检中」，失败就地展示服务端错误（429/409 等）；不支持预检（如 DSH）不显示假刷新按钮。选择器复用 shadcn `Button` / `Popover` / `Alert`，移动端宽度受 `max-w-[42vw]` 与 `max-w-[calc(100vw-2rem)]` 限制，不挤占标题或产生横向滚动。群聊没有 header 选择器：历史失败行按消息 `sender_id`、未物化流式失败占位按 `turnAgents` 的 agentId 在失败行内提供同一「恢复跟随本地默认」入口（`lib/room-model-reset.ts` + `useClearAgentModelSelection` → `DELETE /api/v1/agent/model-selection?agent_id=…`），同一房间多 agent 的清除中/清除失败只回显给目标 agent 的失败行（历史行与 live 气泡均如此）；`model_override_invalid` 行不显示「重新发送…」/不确定提示，保持 fail-closed。

### 2.3 输入栏

- placeholder「以你自己的身份说点什么」——**明确发言身份**（人 / 某个 agent）。
- 左侧 📎 附件、🖼 图片、`@` 提及；`@` 弹出成员选择器（名字 + 引擎 + 在线状态），`@all` 置顶。
- 桌面 `Enter` 发送 / `Shift+Enter` 换行；移动端 `Enter` 换行、点发送按钮发。
- **单聊与群聊共用同一套外壳**（`components/chat/composer-shell.tsx` 的 `ComposerShell` + `COMPOSER_*` 常量）：`rounded-xl border p-1.5` 的输入壳、`size-8` 图标按钮、`min-h-8` 自适应高度的 textarea、`px-3 pb-[max(0.75rem,env(safe-area-inset-bottom))] pt-2` 的外边距。两处各写一份就会像这次反馈里那样「单聊比群聊小一号」。
- **字数与计数（无字符硬上限，item #545）**：聊天正文（单聊 / 群聊 / 队列编辑 / agent 群聊回复）不设字符上限，前后端都不按 4000 / 2000 拦截或截断；长度只受全局 HTTP 请求体上限（默认 12MiB，超限 413 `request.body_too_large`）兜底。`lib/chat-limits.ts` 仅做计数与发送错误映射：按 Unicode code point 计数（`Array.from(text).length`，与 Python `len` 一致；emoji 算 1 字而非 JS UTF-16 的 2），输入壳下方左侧显示本轮状态、右侧显示 `N 字 · B B`（UTF-8 字节）。textarea **不设 `maxLength`**、不标 `aria-invalid`、不本地拒发；超长正文完整进入提交 payload。
- **运行中发送/停止**：当前轮运行中（`running`）且有输入（文本非空或有附件）时发送按钮保持可用，`aria-label="排队发送"`，点击立即入队并清空草稿；输入为空时发送控件变为停止按钮（`aria-label="中断本轮"`，`Square`图标，取消请求进行中显示转圈并禁用），只中断当前轮，不提交、不丢弃队列；有本地待发时同时暂停队列并在队列面板保留「继续发送」。`Enter` 发送在 IME 组合输入时不触发；`Shift+Enter` 换行。服务端 412/413/422 由 `describeChatSendError` 映射为明确失败文案（`retryable` 区分可重试），不靠客户端回退 CLI。

### 2.4 状态语义

| 状态 | 语义 | 我们的落法 |
|---|---|---|
| `unread` | 别人（非本人）发的、我还没读的条数 | `chat_room.owner_last_read_seq` 之后的 agent 消息数 |
| `new` 分隔线 | 本次进入前未读的那一段 | 进入房间时快照 `last_read_seq`，渲染 `{n} 条新消息` |
| 已读 | **读即已读**（进入房间就写游标） | `POST /rooms/{id}/read` |
| 撤回 | 2 分钟内：自己发的 / 自己名下 agent 发的（群聊、单聊都算）；他人只看到占位 | `recalled_at` + `recalled_by`，读侧占位，不可再被引用 |
| 引用失效 | 引用一条已撤回/不存在的消息 → 拒发 | `room.reply_not_found` |
| 可达性 | 成员标注 `wake` / `checkin` / `away` | 复用 `online` + `wake_policy`（见 `agent-lifecycle.md`） |
| 幂等 | `opKey` 重复提交不重复落库 | 已有 `client_message_id` / `dedupe_key` |

### 2.5 待发队列与「插话」边界（2026-12-18）

- **提交缓冲在本机、排队真相在服务端**：输入先写本机 outbox `localStorage`（`ashare.chat.outbox.dm.<agentId>` / `ashare.chat.outbox.room.<roomId>`，`lib/chat-outbox.ts` + `hooks/use-chat-outbox.ts`），每条带 `clientMessageId`，投递走 `POST /messages`（单聊，带 `queue_mode`）或 `POST /rooms/{id}/messages`（群聊）；页面同一时刻只飞一个 POST。POST 200 后本机项让位给服务端 `chat_queue_item` 行（按 `client_message_id` 去重合并，展示服务端真实状态），服务端持久化并保证跨刷新/重启恢复；本机失败项保留错误可用同一 `clientMessageId` 重试（服务端幂等），跨标签页无互斥锁由服务端 `client_message_id`/`idempotency_key` 兜底。
- **待发行只来自真实来源，不从历史反推（2026-12-18，#537 回归）**：队列面板行 = 服务端活动持久队列（`GET /chat/queue` / `GET /rooms/{id}/queue` 返回的 `queued/claimed/failed`）∪ 本机 outbox 中尚未被 `serverClientMessageIds` 对账掉且非 `sent` 的本机项。**禁止**根据「某条用户历史消息有 `batch_id` 且没有对应 agent 回复」推断为待发：run 因退避/失败/`blocked` 未产生回复，或 `client_message_id` 对应队列项已 `sent`/`cancelled`，都不再显示「已排队 / 等待处理」或任何动作占位。刷新/轮询时先按历史里的 `client_message_id` 对账移除本机已投递项；即使服务端活动队列为空，也过滤掉任何非本机来源行，避免 `serverPending` 猜测行或终态行泄漏。
- **队列面板**（`components/chat/chat-queue-panel.tsx`）：标题「待发队列 · 共 N 条」；默认只显示**最新 3 条**（存在优先项时优先展示前 3 条优先项 + 按剩余名额补最新普通项，服务端顺序），超过时提供「展开 · 另有 N 条」/「收起」（`aria-expanded` + `aria-controls`）；展开最多显示 10 条，容器限高 `max-h-44` 可滚动（`tabIndex=0`、`aria-label`），仍有剩余时 `role="status"` 显示「另有 N 条未显示」。服务端行按真实状态展示：`queued` 标「已排队」（当前轮进行中则副标签「等当前轮完成」，否则「等待处理」；离线时待发送状态文案不覆盖真实服务端状态）、`claimed` 标「派发中」且不可取消、`failed` 标「发送失败」并提供重试（`POST .../queue/{id}/retry`）与删除（等价软取消，仅未派发项）；`queued` 提供编辑（`POST .../queue/{id}/edit`）、立即发送（`POST .../queue/{id}/promote`）、删除（`POST .../queue/{id}/cancel`）。动作区在 hover 与键盘 `focus-within` 显示（`group-hover`/`group-focus-within`），可操作行自身 `tabIndex=0` 作为键盘入口（`aria-label="待发消息：…"`，聚焦行后 `group-focus-within` 显出动作区，可依次 Tab 到编辑/立即发送/删除/重试并 Enter 触发；`claimed` 等无可用动作行和 `busy` 期间不产生空 tab stop）；触屏（`hover:none`）改用 kebab「更多队列操作」非模态菜单（`DropdownMenu modal={false}`，避免菜单与确认 `Dialog` 的模态层交叠导致关闭后 `body` 残留 `pointer-events:none`），菜单项同样打开对应编辑/确认弹窗且切换时不让菜单抢回焦点。弹窗关闭后：取消/Esc/编辑成功时，原触发按钮必须仍实际可见可聚焦（连接、未 disabled、不在 hidden/inert 子树、有布局且非 visibility:hidden/collapse）才把焦点还回按钮，否则（例如纯键盘关闭后动作区已随行失焦 `display:none`）回到原可操作行；提升/删除成功回到相邻可操作行，行不存在则退到面板可用按钮、输入框或面板本身；目标聚焦被浏览器拒绝时再退回队列/面板目标，不能停在 `BODY`（不把焦点还给已删除/不可见元素，也不全局改 `body.style`），按钮均带包含预览的 `aria-label`。编辑/立即发送/删除在对应 Dialog 确认（编辑保留原附件并提示、删除说明软取消留审计且已派发会 409），pending 禁用、失败 `role="alert"` 显示服务端错误并刷新队列；优先项带 `data-priority` 高亮与「优先 · 当前轮结束后发送」标签，**不显示**「暂停/已打断」等误导文案。本机行沿用 `waiting` 待发送 / `sending` 发送中 / `failed` 发送失败 / `sent` 已发送（终态不展示，对账后移除）/ `removed` 已移除（`sending` 不可移除）；已有服务端同 `clientMessageId` 时以服务端行取代本机行，服务端行保持后端派发顺序（不再按 `createdAt` 重排）。同文但不同 `clientMessageId` 的本机/服务端项各自保留，不按正文合并；仅服务端 `queued` 项提供编辑/立即发送/删除，`claimed` 收回编辑与立即发送且不可取消，`failed` 只保留重试与删除（有权限时），已 `sent`/`cancelled` 项即使轮询瞬时返回也一律过滤。
- **首条立即响应、不被误合并（item 564）**：`POST /messages` 入队后立刻调用 `DispatchChatQueue`；队列派发的 `human.directive` 带 `payload.queue_dispatched=true`，发布侧固定 `run_after=发布时刻`（不吃 `coalesce_ms` 抖动延迟）且不参与「已有 queued 同类唤醒就只落事件」的合并跳过。第一条空闲即入队唤醒，后续消息在当前轮活动期间保持 `queued`（`agent_has_open_work`），当前轮收尾后再按队列顺序派发下一条；不再出现前几条被标 `sent` 却没有独立唤醒、随后被 listener 当离线积压合并成一轮的情况。遗留直投 `SendDirective`/外部渠道的离线合并语义保留。
- **真实可投递性（服务端 `delivery`）**：`GET /chat/queue` 与 `GET /rooms/{id}/queue` 按 Agent 生命周期、90s listener 心跳及真实活动轮返回每项 `delivery:{deliverable, blocked_reason}`；面板优先展示真实原因：`agent_paused`→「Agent 已暂停，恢复后发送」、`listener_offline`→「监听端离线，上线后发送」、`agent_disabled/deleted/missing`→「Agent 已停用/已删除/不存在，不会发送」、`busy` 普通项→「等当前轮完成」、优先项→「优先 · 当前轮结束后发送」、可投递→「等待发送」。硬阻断原因优先于优先项副标签；仅当服务端未返回 `delivery`（旧数据）才回退旧 `offline`/`activeTurn` 推断；**不因 `/me` 在线徽章或 listener online 就宣称可投递**。`agent_paused`/`listener_offline` 时项保持 `queued` 不消费不丢；心跳上线、Agent 恢复 active、wake 终态/reap/requeue 由后端 application 钩子触发推进，前端不做假刷新。
- **逐条发送（默认）**：前端仍串行提交（同一时刻只飞一个 POST、本机失败项不越过后续项）；服务端队列默认按 `id` 严格 FIFO 派发；有优先项时先按提升时间 `priority_order` FIFO 派发全部未完成优先项，再恢复普通项原 FIFO 顺序。同一 agent 当前有真正活动轮（claimed/running wake、已 due 的待认领 wake、running run_record 或未过期 claimed 项；未来/退避中的 queued wake 不算）时新消息/提升项保持 `queued`，等当前轮完成收尾后自动派发下一条，不会并发向同一 ACP session 投递；逐条模式避免触发旧链路 `prompt_claim.merged_payload` 的自动合并。
- **合并发送（仅单聊可选）**：`queue_mode="merged"` 的连续 `queued` 普通项由服务端 `DispatchChatQueue` 合并成一条 `human.directive`（保留 `merged_message_ids` / `merged_batch_ids` / `directives` 与 `\n\n` 分隔），**无字符数合并预算**（item #545 解除旧 4000 预算）：不截断、不因长度顺延，前端 `decideDispatch` 也不做本地预算阻断；失败项仍按顺序挡住后面的项。优先项永不参与合并（会切分/终止合并候选并单独派发）。群聊禁用合并、服务端群聊也固定 `one-by-one`。
- **停止/中断 vs 立即发送**：停止按钮只取消当前轮（单聊 `POST /turns/{batch_id}/cancel`；群聊按 `turnStates` 里 streaming/cancelling 的 batch 及 `turnAgents` 取对应 agentId 走同一端点），**不暂停/丢弃服务端队列，也不移除本机待入队内容**。「立即发送」是「当前轮完成后的优先下一项（priority follow-up）」：只对 `queued` 项做 CAS 提升，**不中断当前模型/工具轮**，不并发同 ACP session；当前轮收尾后才优先领取，多优先项按提升时间 FIFO，全部优先项发完再回普通 FIFO；每 agent 最多 20 条未完成优先项防饥饿（409 `chat.queue_priority_limit`），已 `claimed/sent/failed/cancelled` 明确 409 并刷新。编辑仅 `queued`，保留原 `idempotency_key`/附件并同步源消息；删除是软取消 `cancelled` 留审计、不物理删，已派发/已发送不能假装撤销。当前仍**没有** `pause`/`resume`/`steer` 或打断当前模型轮后优先回答并恢复原任务的 API，不声称 agent 已暂停原任务/恢复上下文；真实 ACP 插话优先所需的 listener 检查点/恢复协议仍见 `docs/plan/chat-queue-interrupt-contract-2026-12-18.md` 的未做部分。
- **单一呈现：未投递的排队源消息不进对话气泡（item 549）**：`POST /chat/messages` / `POST /rooms/{id}/messages` 在落源消息的同一请求里建 `chat_queue_item`，源消息因此立刻存在库里；但历史读接口（`GET /chat/messages`、`GET /rooms/{id}/messages` 及其 SSE `messages`）按队列状态过滤——仍被活动队列项（`queued/claimed/failed`）持有的源消息不返回，只有全部队列项都已 `sent` 才作为已投递气泡出现；只剩 `cancelled`（软取消留审计）的源消息也不返回，不把从未投递的消息伪装成对话气泡。过滤在 `infrastructure/queue_history.py` 的 SQL 谓词里，**不删 `chat_message` / `chat_room_message` 行**（撤回/编辑/取消/审计仍以源消息为准），队列面板保持唯一排队展示位置；派发 `sent` 后消息只出现在对话历史一次并从队列面板退场，失败/排队期间只在队列面板出现（可重试/取消/编辑），不出现「气泡 + 队列」双份。
- **历史回放统一（DM 与群聊 parity）**：单聊历史用 `historyDmTurnTargets`（最近 8 个已落库 batch，排除当前 active）复用 `useRoomTurnStreams` 订阅 `/turns/{batch}/events` SSE，群聊沿用 `historyRoomTurnTargets`；两边的历史消息都经 `resolveTurnBlocks` 合并 `meta.blocks` 与回放出的 `TurnStreamState`（thinking/tools/usage），`UsageLine` 由 `showTokens` 统一开关，避免消息正文/工具调用/线程重复显示。**群聊回复落库同样持久化 `meta.blocks`**（成功与失败一致，`AppendRoomAgentReply` 原样存储），刷新后不依赖 SSE 回放也能显示/隐藏历史过程。

## 3. 现状对照

### 3.1 已经有的（不用重做）

| 能力 | 位置 |
|---|---|
| 单聊消息流 + 乐观发送 + 失败重试 | `components/chat/agent-chat.tsx`、`message-bubble.tsx` |
| 本轮流式气泡（reset/delta/progress/error/中断） | `components/chat/message-bubble.tsx`、`lib/agent-queries.ts` |
| `blocks` 富卡片（thinking/trade/quote） | `components/chat/message-blocks.tsx` |
| 群聊房间（建群 / 切房间 / 消息 / `@` 唤醒） | `components/chat/room-panel.tsx`、`lib/room-queries.ts` |
| 房间三表 + `@` 解析 + 幂等回灌 | `app/agent/application/rooms.py`、`app/agent/infrastructure/room_repository.py` |
| 群聊 3s 轮询 | `lib/room-queries.ts` |
| 群聊实时思考/工具流（被 `@` 的 agent 边跑边显示，落库后由消息行按同一可见性规则显示或隐藏过程） | `lib/room-turn-targets.ts`、`lib/room-turn-stream.ts`、`components/chat/room-thread.tsx` |
| 活动流（唤醒/事件分类 + trace 详情） | `components/chat/activity-panel.tsx` |
| 活动流的筛选/归属纯函数（分类 + agent 双维度、agent 名回落） | `lib/activity-feed.ts` |
| 跨 agent 活动流（群聊/空会话时 `/my/activity`，带 agent 下拉） | `pages/ChatPage.tsx`、`useMyActivity`（`lib/user-queries.ts`） |
| agent 身份头（mandate / 在线 / auto_level） | `components/chat/chat-header.tsx` |
| ACP 自定义模型切换（跟随本地默认/显式覆盖/清除恢复 / 观测当前值与覆盖区分 / 失效可操作错误与重置 / 仅下一轮生效 / unknown·unsupported fail-closed / 来源标注与预检能力门控的手动刷新） | `components/chat/chat-model-picker.tsx`、`lib/model-selection.ts`、`lib/chat-failure.ts`、`lib/agent-queries.ts` |
| 群聊失败行模型覆盖恢复（历史失败消息按 `sender_id`、未物化流式失败按 `turnAgents` 的 agentId 调 `DELETE /agent/model-selection`；多 agent 的清除中/错误按目标隔离；失效覆盖不给重新发送） | `components/chat/room-thread.tsx`、`room-view.tsx`、`lib/room-model-reset.ts`、`lib/agent-queries.ts` |

### 3.2 缺口（本文要补的）

| 缺口 | 现状 | 目标 |
|---|---|---|
| 三栏骨架 | 单 Card 内 Tabs，无会话列表 | 身份栏 + 会话列表 + 消息区 |
| 会话列表 | 群聊只有横向一排按钮，单聊没有列表 | 统一会话列表（单聊 + 群聊，按最后消息倒序） |
| 未读 | 无 | 未读徽章 + 新消息分隔线 + 已读游标 |
| 引用回复 | 无 | `reply_to_id` + 引用块 + 跳转 |
| 撤回 | 无 | 2 分钟内撤回 + 占位 |
| 群管理 | 只能建群 | 改名 / 加人 / 移除成员 / 解散 |
| 群头成员 | 只显示房间名 | `{n} 个 agent · {m} 人` + 添加成员 + 更多 |
| `@` 输入 | 点按钮往输入框插文本 | `@` 弹选择器（键盘可选） |
| 附件 | 无 | 图片 / 文件（P2） |
| 草稿 | 无 | `localStorage` 按会话存 |
| 移动端 | 单列硬撑 | 常驻头像栏与标题旁的会话选择器 |
| 消息搜索 | 无 | P3 全文搜索 |

## 4. 目标设计

### 4.1 断点与布局

| 宽度 | 布局 |
|---|---|
| `≥ 1024px` | 72px 头像栏、可折叠的 288px 会话列表和消息区 |
| `< 1024px` | 56px 头像栏和消息区，会话列表从标题旁展开 |

右活动栏是**浮层**，不参与断点：桌面与窄屏都是打开时从右侧盖上来（`Sheet` + 遮罩），关闭后不占宽度。它没有持久化状态——每次打开都是临时覆盖。

手机底部导航用于切换页面，聊天头像栏用于切换当前会话。

### 4.2 会话模型（统一抽象）

```ts
type Conversation =
  | { kind: "dm";   agentId: number; title: string; engine: Engine; online: boolean;
      lastMessage: Preview | null; unread: number; updatedAt: string | null }
  | { kind: "room"; roomId: number;  title: string; memberCount: number;
      lastMessage: Preview | null; unread: number; updatedAt: string | null };

interface Preview {
  messageId: number;
  senderLabel: string;        // 我 / 阿戊 / 系统
  text: string;               // 全文下发（数据层不截断），列表单行 truncate 显示；附件显示 `[图片]` / `[文件] name`
  hasReply: boolean;          // 摘要前缀 `回复 …`（P1）
}
```

- 单聊数据源：`GET /chat/messages`（已有）+ `GET /my/agents`（已有，拿名字/引擎/在线）。
- 群聊数据源：`GET /rooms?with=preview`（新增 `preview` 与 `unread`）。
- 排序：**置顶 → 最后消息时间倒序 → 无消息按创建时间倒序**（置顶 P3）。
- 「通讯录」Tab = 我的 agent 名录（点开单聊、跳「我的 → Agent 管理」），不参与排序。

### 4.3 组件树

```text
ChatPage
├─ ChatSidebar                      # 左：身份栏
│   ├─ IdentitySwitcher             #   我 / 各 agent（引擎徽章 + 在线点）
│   └─ SidebarFooter                #   接入 agent / 反馈
├─ ConversationList                 # 中：会话列表
│   ├─ Tabs [聊天 | 通讯录]
│   ├─ ConversationItem[]           #   名称 + 摘要 + 时间 + 未读徽章（群聊：成员图标 + 成员数角标）
│   └─ CreateRoomButton             #   + 建群（Dialog）
└─ ChatMain                         # 右：消息区
    ├─ ChatHeader                   #   单聊：agent 卡；群聊：群名 + 成员摘要 + 添加成员 + 更多
    ├─ MessageList
    │   ├─ NewMessagesDivider       #   「N 条新消息」
    │   ├─ MessageRow               #   引用块 / 正文（长消息折叠）/ blocks / 附件 / 撤回占位 / 悬停操作
    │   └─ StreamingBubble          #   本轮事件流（复用）
    └─ InputBar                     #   @ 选择器 / 附件 / Enter 发送 / 草稿
```

需要补的 shadcn 组件（**先 `add`，不自建**）：

```bash
cd frontend && npx shadcn@latest add avatar scroll-area tooltip popover command
```

`separator` / `dropdown-menu` / `sheet` / `dialog` / `tabs` / `skeleton` 已有。

### 4.4 交互规则

#### 完成后隐藏过程（`hideProcessOnEnd`）

| 状态 | 显示 |
|---|---|
| 运行中（`streaming` / `cancelling`） | 不隐藏：按 `showThinking` / `showTools` 实时显示思考与工具（没有展开/折叠按钮） |
| 完整成功收尾（`done`、无失败/中断/超时/部分输出/取消请求、有非空最终回答；含历史消息 / 已落库回复 / 未物化终态占位） | 偏好开启时过程整块移除：不挂载思考块与工具卡，无摘要行、无展开入口；保留最终回答正文与 `TurnTrail`（`BlockCards` / 未知事件 / `UsageLine`）。偏好关闭时照旧显示过程。偏好切换立即作用于**历史消息、已落库回复与当前流式轮**（无需刷新或切会话），关掉再打开不会让旧消息持续展开 |
| 失败 / `blocked` / 中断 / 取消请求 / 超时 / 空答 / 结果不确定 / 显式恢复 | **始终显示过程**（偏好不能掩盖）：失败标签、`stream.error`、`已中断`、错误类别、不确定提示、`重新发送…` 与部分输出照常显示；终态失败行保留单行错误摘要与可展开原始错误，不伪装成功 |
| 历史消息（无 `turnState` 或回放流卡在 `streaming`/`error`） | 按持久化正文与 `meta.partial` / `meta.timed_out` / `meta.failure` 判定（历史消息传 `persisted: true`，忽略回放 SSE 的瞬态 `streaming`/`error`/取消标记）：只有非空正文且无这些标记才算成功收尾；失败/部分输出/空答不会被误藏，失败消息的 `meta.blocks` 过程也从 `TurnFailureRow` 显示 |
| 用户消息 / 纯文本回答（无过程） | 无过程可隐藏；`showThinking`/`showTools` 关掉的项不算过程，也不能被偏好重新露出 |
| DM / 群聊 / 刷新 / 切换 batch | 共用同一偏好（`localStorage`）与 `TurnLead` 口径；每轮是否隐藏完全由 props 与偏好派生，没有跨轮本地展开状态；流式占位按 `batchId`、消息行按 `id` 重挂载 |

- 判定纯函数：`frontend/src/lib/chat-process-visibility.ts`（`resolveProcessVisibility` + 实时等待反馈 `resolveLiveWaitFeedback`）；`resolveTurnBlocks`（`frontend/src/components/chat/turn-blocks-view.tsx`）合并 `meta.blocks` 与事件流并产出 `completed`（历史消息 `persisted: true`）；`useTurnProcessVisibility` 按当前偏好派生可见性；`TurnLead` / `TurnTrail` 是私聊与群聊历史/实时共用的过程渲染入口。`StreamingBubble` 与 `RoomTurnBubble` 共用 `resolveLiveWaitFeedback`：运行中即使关掉「显示思考过程/显示工具调用」或过程为空，也显示「思考中…」等待反馈而不暴露被关闭的过程链；`showThinking` 关闭时 `RoomTurnBubble` 也不会因流里还有 thinking 误判为可显示过程。
- 隐藏时过程节点完全不挂载：没有 DOM、没有摘要行、没有过程按钮或 `aria-controls`（无键盘焦点残留）；失败行原有的原生 `button` 错误摘要展开与重试保持键盘可达。`375px` 下不新增摘要控件行，可见过程仍在 `min-w-0` 伸缩列内，不撑破消息列。

#### 会话列表

| 规则 | 说明 |
|---|---|
| 时间格式 | 今天 `HH:mm`；昨天 `昨天`；今年 `MM-DD`；更早 `YYYY-MM-DD` |
| 摘要 | 服务端/`conversation-types` **不截断数据**，渲染层单行 `truncate`（80 字，任何宽度不横向溢出）；`[图片]` / `[文件] name` 占位；系统消息不更新摘要 |
| 群聊标识 | 头像位用成员图标（`Users`）+ 右下角成员数角标；单聊仍用引擎/agent 图标 |
| 未读徽章 | 挂在会话头像右上角（与身份栏共用同一个 `AgentAvatar` + `UnreadBadge`）；服务端 `unread`：单聊取 `GET /agent/inbox` 的 `unread`，群聊取 `GET /rooms?with=preview` 的 `unread`；`0` 不显示，`1–99` 显示数字，`>99` 显示 `99+`，`aria-label` 为「N 条未读」；切进会话即清零 |
| 滚动容器 | `ScrollArea` 的 viewport 内容层被 Radix 注入 `display: table`，会把行撑到 max-content——列表用 `[&_[data-radix-scroll-area-viewport]>div]:!block` 压回 `block`，`truncate` 才生效 |
| 空态 | 「还没有会话。建一个群，把你的几个 agent 拉进来一起看盘。」 |
| 加载态 | 每项一个 `Skeleton` 行，不用整页骨架 |

#### 未读与已读

- 进入房间：`GET /rooms/{id}/messages?limit=50` → 用进入时的 `last_read_seq` 快照插分隔线 → 立即 `POST /rooms/{id}/read`。
- 未读数 = `chat_room_message` 中 `room_id = ? AND sender_type <> 'user' AND id > chat_room.owner_last_read_seq` 的条数；系统消息计入流但**不计未读**。
- 会话列表 10s 刷新未读；当前打开的会话不再请求未读（本地清零）。

#### 引用回复（P0）

- 消息悬停「回复」→ 输入栏上方出现引用条（作者 + 摘要 + ×）→ 发送带 `reply_to_id`。
- 服务端返回 `reply_to` 快照 `{id, sender_type, sender_name, content(截断 200), recalled}`；**不 join 多次**（一条消息一次 join）。
- 目标已撤回时 `recalled=true` 且 `content` 下发**空串**（库里原文不动，只是不下发）：payload 是前端 / agent / 第三方脚本直接消费的面，带着原文等于没撤。
- 点击引用块：滚动到原消息（找不到则 `toast`「原消息不在已加载范围」）→ 高亮 1.5s。
- 引用已撤回/不存在的消息：`400 room.reply_not_found`，前端清掉引用条并提示。
- **agent 回复自动引用唤醒它的源消息**：人 `@agent` / `agentA @ agentB` 时，回复消息的 `reply_to_id` 由服务端从 `batch_id` 解析（`client_message_id` → `room-user:{cmid}`；`mention{message_id}` → 该消息 id）；digest 唤醒没有单一源消息，不引用。源消息找不到就不引用、回帖照常落库（`AppendRoomAgentReply`，两条回灌入口口径一致）。

#### 撤回（P1，2026-11-24 补齐范围）

窗口固定 **2 分钟**，不放宽、不做编辑。谁能撤谁：

| 谁 | 撤谁的 | 房间 | 窗口 |
|---|---|---|---|
| agent（自己凭证） | 自己发的 | 群聊 / 单聊 | 2 分钟内 ✅ |
| owner | 自己名下 agent 发的 | 群聊 / 单聊 | 2 分钟内 ✅ |
| owner | 自己发的 | 群聊 / 单聊 | 2 分钟内 ✅ |
| 任何人 | 别人的 / 别人名下 agent 的 / 系统的 | 任意 | ❌ `404` `room.message_not_found` / `chat.message_not_found` |
| 任何人 | 超 2 分钟的 | 任意 | ❌ `400` `room.recall_expired` / `chat.recall_expired` |
| 任何人 | 已被撤回的 | 任意 | ✅ 幂等成功（返回首次 `recalled_at`，不覆盖 `recalled_by`） |

- **归属判定**：owner 撤 agent 消息看 `agent.owner_user_id == 当前用户`，不看消息里的身份字符串；单聊消息的归属是「这条消息的 `agent_id` 在我名下的 agent 里」。
- **held 不拦撤回**：撤回是纠错不是下单，agent 以 apikey 调 `/agent/rooms/{id}/messages/{message_id}/recall` 与 `/chat/messages/{message_id}/recall` 时不做 `access_for_origin` 的 full/held 分级。
- **审计**：`recalled_at` + `recalled_by`（`human:<user_id>` / `agent:<agent_id>`）+ `recalled_reason`（可空）。表是 append-only，只打标记不删行。
- **正文保留**：`content` 一个字节都不动，撤回纯属读侧行为——审计要能查原文，删了就查不到了。前端渲染灰条「该消息已撤回」，**不显示是谁撤的**（群聊里显示会泄露动手的人）；引用它的消息显示「原消息已撤回」。
- **引用快照同样不下发原文**：引用块走 `ReplySnapshot.to_payload()`，`recalled` 为真时 `content` 输出空串（DB 里的快照行不动）；`id / sender / sender_name / recalled` 照旧，前端仍知道引用的是谁。
- **撤回会软取消未派发的队列项**：源消息仍挂在 `chat_queue_item` 的 `queued`/`failed` 项会一并置 `cancelled`（单聊按 `chat_message_id`、群聊按 `room_id + room_message_id`，群聊会取消各成员各自的项），接口回 `cancelled_queue_item_ids`；已 `claimed`（派发中）/ `sent`（已投递）的项不动——撤回不能假装打断正在派发的一轮，这条是明确边界。同一事务内**先取消队列项、再标记源消息撤回**（含幂等重撤分支）：行锁写入顺序是「队列行 → 源消息行」，与 `EditChatQueueItem.execute()` 在 agent 咨询锁之后的写序一致，避免并发撤回+编辑在队列项、源消息两行上锁序相反形成死锁；撤回路径本身不拿 agent 咨询锁。
- 未读数不看已撤回的消息（群聊与单聊同口径）。

#### 群管理（P1）

- 群头「更多」：`改名` / `添加成员` / `移除成员` / `解散群`。
- 只能操作**自己名下**的 agent；越权一律 `404 room.agent_not_found`（防枚举）。
- 移除成员不影响历史消息；解散群软删（`archived_at`），列表不返回。
- **agent 软删不删聊天历史**：私聊仍在 `/agent/inbox` 与 `GET /chat/messages`（JWT + `X-Arena-Agent`，只读），群聊消息仍可列且作者名用删除前的名字；只读可见，不能再以该 agent 身份发新消息或被 @ 唤醒。
- 群人数上限沿用 `MAX_ROOM_MEMBERS=8`。

#### @ 提及（P2）

- 输入 `@` 弹 `Popover + Command`：成员（名字 + 引擎 + 在线）+ `@all` 置顶。
- `↑↓` 选择、`Enter` 确认、`Esc` 关闭；选中后插入 `@名字 `（带尾空格）。
- 服务端 `parse_mentions` 仍是唯一真相（名字最长匹配 + `@all` 归一），前端选择器只是便利。

#### 群聊免 @（`reply_mode`，item 111 / S4a）

房间多一列 `reply_mode`（`mention` 默认 / `digest`）。**它改的是「什么算叫醒」，不是消息怎么展示**——消息落库、未读、排序全都不变。

| 模式 | 什么会唤醒成员 | 一条 `@all` |
|---|---|---|
| `mention`（默认，升级前的行为） | 只有被 `@名字` / `@all` 命中的 agent，P0 立即唤醒 | 8 人房 = 8 条 P0 |
| `digest` | 免 @：每条消息进摘要，**每 agent 每档位最多 1 条** `room.digest`（P2）；被显式 `@` 的人仍走 P0 | 8 人房 = 8 条 P2，且受静默/唤醒数/token 三道预算 |

`digest` 的档位是房间级配置 `chat_room.digest_window_seconds`（600 = 10 分钟 / 3600 = 1 小时，迁移 `20261229_room_digest_window`）。`SendRoomMessage` 每条消息重读房间，切换立即生效；档位同时决定桶号（`digest_window(now, window_seconds)`）、去重窗口（`recent_targets(since=now-window)`）和 dedupe_key，三处同源。mention 模式下档位值保留但隐藏，切回 digest 不用重选。

### 4.5 digest 的活动行（S4b）

digest 真投递一轮时，在消息流落一条 `sender=system` 的活动行（`meta.kind=room.digest`）：只存 `agent_ids`、被聚合消息 id、窗口，**不复制消息正文**。前端折叠成「已聚合 N 条 · M 个 agent 已收到」，展开按「作者 + 时间」列出，点击跳回原消息。

agent 调 `room_noop` 时落一条 `meta.kind=room.noop` 的活动行（`content="已跳过"`，meta 带 reason），前端显示「{名字} 已跳过 · {reason}」，同档位桶内幂等，仍然零事件。

活动行对读侧有三处例外：**不计未读、不覆盖会话最后一条摘要、不进 agent 的 `room_context` / digest 摘要**（仓储 `_unread_counts` / `_last_messages` / `recent_messages` 统一按 `meta.kind` 过滤）；`GET /rooms/{id}/messages` 不过滤，UI 才看得到。

为什么 `@all` 在 digest 房里降级：免 @ 的房间里 `@all` 没有额外信息量（本来人人都会被摘要叫醒），却会一次性把每个成员推成 P0 full 会话、绕过全部预算。**owner-only 的取舍**：用户发消息的端点只挂 `UserDep`，agent 回复路径（`AppendRoomAgentReply`）根本不解析 mention、也不投事件——所以「只有 owner 能 `@all`」不用另加一道闸，它是结构性成立的；再收紧成 owner-only 反而会挡住将来「agent 之间互相点名」的扩展。

前端（S4b 已落地）：群头显示当前档位（`仅 @` / `免 @ · 10 分钟` / `免 @ · 1 小时`），群管理 Dialog 里有「免 @ 摘要」Switch 与档位按钮；切换走 `PATCH /api/v1/rooms/{room_id}/reply_mode` 并写审计。`room.digest` 的 `summary` 是一句合并后的摘要，不是完整消息，别当消息渲染；消息流里只放「聚合了哪几条」的活动行（见 §4.5）。agent 侧收到摘要后可以调 `room_noop(room_id, reason)` 显式跳过——只落审计、**不投事件**，跳过本身不会触发下一轮，UI 显示为「已跳过」。

#### 附件（P2）

- 类型白名单：`image/png|jpeg|gif|webp`、`pdf|docx|xlsx|csv|txt|md|json`。
- 单文件 10MB、单条 8 个、单条合计 20MB（与主流 IM 对齐）。
- 存储：`chat_room_attachment` 表 + 本地 `var/attachments/{namespace}/{room_id}/{uuid}`（namespace 默认取库名），下载走鉴权路由（不裸暴露路径）。
- **单聊同等支持**（`dm_attachment` + `var/attachments/{namespace}/chat_{agent_id}/`）：同一套 `AttachmentStore`，scope 用 `chat_{agent_id}`；接口 `POST /chat/attachments`、`GET /chat/attachments/{id}`，发消息时 `POST /messages` 带 `attachments:[{storage_key,name,size_bytes,mime}]`，`GET /chat/messages` 返回 `attachments[]`；只发附件时正文落 `[附件]` 占位，前端不渲染空气泡。

#### 草稿

- `localStorage["chat:draft:{dm:agentId|room:roomId}"]`，切换会话自动存/取，发送成功清空。

#### 移动端

- 会话列表点击 → 消息区全屏覆盖（`translate-x` 过渡 150ms），左上角返回。
- 键盘弹起时输入栏吸底（`100dvh` + `env(safe-area-inset-bottom)`）。

#### 左侧栏折叠

| 规则 | 说明 |
|---|---|
| 开关 | 单聊与群聊标题旁的菜单，标签随状态显示「展开会话列表」或「收起会话列表」 |
| 宽屏 | 默认展开中栏，通过 `ashare.chat.sidebar` 记住用户的选择 |
| 窄屏 | 列表作为临时浮层，选择会话后关闭；头像栏常驻 |

#### 活动栏浮层

| 规则 | 说明 |
|---|---|
| 开关 | 身份栏底部的活动按钮，`aria-pressed` 反映打开状态 |
| 形态 | 桌面与窄屏同一个 `Sheet`（`side="right"`，`w-full sm:max-w-md` + 遮罩），打开时盖在消息区上，点遮罩或 `Sheet` 自带关闭按钮收起 |
| 不占宽 | 关闭后活动栏不渲染任何占位——消息区始终拿满剩余宽度，这是本栏与「常驻侧栏」的本质区别 |
| 不持久化 | 每次打开都是临时覆盖，刷新后回到关闭态（活动流是查看，不是布局偏好） |

#### 数据拉取

- 活动流有两条通道：单聊用 agent 通道（只看当前 agent），群聊 / 空会话用 `/my/activity`（名下全部 agent，靠下拉收窄）。`useMyActivity` 只在 `activityAgentId === null && activityOpen` 时启用——浮层关着就别白轮询。

## 5. 数据模型变更

迁移 `backend/alembic/versions/20261122_chatui01_chat_ui.py`（`down_revision` 指向 `20261121_rooms01_chat_rooms`）。

### 5.1 `chat_room` 加 4 列

| 字段 | 类型 | 说明 |
|---|---|---|
| `last_message_at` | `timestamptz` | 最后一条消息时间（发消息时更新，列表排序用） |
| `last_message_preview` | `text` | 最后一条摘要（80 字，附件存占位文案） |
| `owner_last_read_seq` | `bigint not null default 0` | 用户已读游标（用户恒为房主、不入 `chat_room_member`，所以放房间表） |
| `archived_at` | `timestamptz` | 解散时间（软删，列表过滤） |
| `reply_mode` | `text not null default 'mention'` | 唤醒模式：`mention`（只有 `@` 才叫醒，升级前行为）/ `digest`（免 @，按档位合并摘要）。迁移 `20261228_room_reply_mode`，带 `ck_chat_room_reply_mode` 取值约束 |
| `digest_window_seconds` | `int not null default 600` | digest 档位：600（10 分钟）/ 3600（1 小时）。迁移 `20261229_room_digest_window`，带取值约束；mention 下也保留 |

索引：`ix_chat_room_owner_last_message` (`owner_user_id`, `last_message_at desc nulls last`)。

### 5.2 `chat_room_message` 加 3 列

| 字段 | 类型 | 说明 |
|---|---|---|
| `reply_to_id` | `bigint` | 引用回复的消息 id（同房间校验） |
| `mentions` | `jsonb not null default '[]'` | 被 @ 的 agent_id 数组（服务端解析结果，便于回放） |
| `recalled_at` | `timestamptz` | 撤回时间 |
| `recalled_by` | `text` | 谁撤的：`human:<user_id>` / `agent:<agent_id>`（不对外输出，避免群聊泄露） |
| `recalled_reason` | `text` | 撤回理由（可空） |

索引：`ix_chat_room_message_room_id_id` (`room_id`, `id`) 已由主键前缀覆盖，不需要额外索引；`ix_chat_room_message_reply_to` 可省（只做单条快照）。

### 5.3 新表 `chat_room_attachment`

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `bigserial pk` | |
| `message_id` | `bigint not null` | 关联消息 |
| `kind` | `text not null` | `image` / `file` |
| `name` | `text not null` | 原文件名 |
| `size_bytes` | `bigint not null` | |
| `mime` | `text not null` | |
| `storage_key` | `text not null` | 磁盘相对路径 |
| `created_at` | `timestamptz not null default now()` | |

索引：`ix_chat_room_attachment_message` (`message_id`)。

> **不引入 `seq`**：群内递增 `seq` 的价值是给「已读/引用」一个稳定短号；我们用全局自增 `id` 已满足（单调、唯一、可游标），少一列少一处并发写。

## 6. API 契约

统一信封 `{fact, gap, evidence, as_of}`（`shared/kernel/envelope.py`），错误码见 §6.2。

### 6.1 端点

| 方法 | 路径 | 说明 | 阶段 |
|---|---|---|---|
| GET | `/rooms?with=preview` | 房间列表 + 最后消息摘要 + 未读数 | P0 |
| GET | `/rooms/{id}` | 房间详情：成员（名字/引擎/在线/reach）+ 房主 | P0 |
| PATCH | `/rooms/{id}` | 改名 `{name}` | P1 |
| PATCH | `/rooms/{id}/reply_mode` | 切换唤醒模式 `{reply_mode: "mention"\|"digest", digest_window_seconds?: 600\|3600}`（房主；非法值 400 `room.reply_mode_invalid`；写审计 `room.reply_mode`） | ✅ |
| POST | `/agent/rooms/{id}/noop` | **agent 凭证**显式跳过摘要 `{reason?}`：只落审计，不投事件 | ✅ |
| DELETE | `/rooms/{id}` | 解散（软删） | P1 |
| POST | `/rooms/{id}/members` | 加成员 `{agent_ids[]}` | P1 |
| DELETE | `/rooms/{id}/members/{agent_id}` | 移除成员 | P1 |
| GET | `/rooms/{id}/messages` | 扩展：返回 `reply_to` 快照；新增 `before_id` 向上翻页 | P0 |
| POST | `/rooms/{id}/messages` | 扩展：接受 `reply_to_id` | P0 |
| POST | `/rooms/{id}/read` | 已读游标 `{seq}`（缺省 = 最新） | P0 |
| POST | `/rooms/{id}/messages/{message_id}/recall` | 撤回自己 / 自己名下 agent 的（2 分钟限制） | ✅ |
| POST | `/agent/rooms/{id}/messages/{message_id}/recall` | **agent 凭证**撤回自己发的（2 分钟，held 也允许） | ✅ |
| POST | `/chat/messages/{message_id}/recall` | 单聊撤回（JWT 或 agent 凭证；自己 / 自己名下 agent 的） | ✅ |
| POST | `/rooms/{id}/attachments` | `multipart` 上传 → `{storage_key,name,size_bytes,mime,kind}`（两步式先传后发） | ✅ |
| GET | `/rooms/attachments/{id}` | 鉴权下载（`Content-Disposition`） | ✅ |
| GET | `/inbox` | 聚合（mentionsYou / repliesToYou / unread 房间数） | P3 |

### 6.2 错误码

| code | HTTP | 触发 |
|---|---|---|
| `room.not_found` | 404 | 房间不存在 / 非本人房间 |
| `room.agent_not_found` | 404 | 成员不在自己名下 |
| `room.message_not_found` | 404 | 撤回的消息不在该房间 |
| `room.recall_expired` | 400 | 群聊消息超过 2 分钟 |
| `room.reply_mode_invalid` | 400 | `reply_mode` 不是 `mention` / `digest`，或 `digest_window_seconds` 不是 600 / 3600 |
| `room.not_found` | 404 | agent 凭证撤群聊消息时，房间不存在 / 自己不在房内 |
| `chat.message_not_found` | 404 | 单聊消息不存在 / 不是自己的（含别人名下 agent 的、系统的） |
| `chat.recall_expired` | 400 | 单聊消息超过 2 分钟 |
| `room.reply_not_found` | 400 | 引用消息不存在 / 已撤回 |
| `room.batch_id_agent_mismatch` | 403 | agent 回灌时 `batch_id` 内嵌的 agent UUID 不是调用者本人（防抢注他人去重槽位、借他人源消息） |
| `attachment.too_large` | 413 | 超单文件（10MB）/单条合计限制 |
| `attachment.type_denied` | 415 | 类型不在白名单 |
| `attachment.multiple_files` | 400 | 同一上传请求出现多个 `file` part（第二个 part 正文不再解析） |
| `attachment.malformed` | 400 | multipart 解析失败 / 缺 `file` part / 夹带额外字段 |
| `request.chunked_not_allowed` | 411 | 请求体用了 `Transfer-Encoding: chunked`；请带 `Content-Length`（浏览器/SDK 上传默认都会带） |
| `request.body_too_large` | 413 | 请求体超过全局字节上限（默认 12MiB，`MAX_REQUEST_BODY_BYTES`）；在路由/鉴权解析前拒绝 |
| `request.body_too_many_frames` | 413 | 请求体分片帧数超上限（默认按字节推导 12288，`MAX_REQUEST_BODY_FRAMES`）——只拦病理级小帧 |
| `request.body_timeout` | 408 | 读请求体低于最低速率/超过下限预算（默认 30s 下限、64KiB/s，10MiB 约 160s）——slow-drip；只对带 body 的请求生效，SSE/长下载不计时 |
| `chat.content_control_chars` | 400 | 正文含控制字符或不可见字符（如 PowerShell 把反引号转义成 `\x1b`）。稳定错误码在响应的 `data.code`，`data.detail` 为 `{index, codepoint}`（首个命中的字符位置与码位）；前端据此提示用户改掉转义写法后重发 |

### 6.3 响应示例（`GET /rooms?with=preview`）

```json
{
  "fact": {
    "items": [
      {
        "id": 3,
        "name": "alawn Tunk 的群",
        "kind": "group",
        "agent_ids": [3, 5],
        "unread": 1,
        "last_message_at": "2026-11-21T16:49:36+08:00",
        "last_message": {
          "message_id": 128,
          "sender_label": "Codex",
          "text": "Codex 回复计时（北京时间，2026-11-21）：收到唤醒约 16:49:16.681…",
          "has_reply": true
        }
      }
    ],
    "count": 1
  },
  "gap": null,
  "evidence": "chat_room + chat_room_message",
  "as_of": "2026-11-21T18:40:00+08:00"
}
```

## 7. 实时与性能

| 项 | 策略 |
|---|---|
| 首次进入 | 拉最近 50 条（`/chat/messages` 的 `limit` 默认 30、上限 50；以前拉 200，那是读侧全量拉的场景，不用于对话页） |
| 增量 | `after_id` 3s 轮询（已有），只追加不重排 |
| 向上翻页 | 距顶 `160px` 内自动拉 `before_id` 上一页（每次 30 条），信封 `{items,count,has_more}`；加载前记 `scrollHeight`，插入后按差值补 `scrollTop` 保持视口不跳；按 id 去重（乐观消息另按 `client_message_id`），失败在顶部给「加载失败，点击重试」，不影响正在跑的 turn 事件流（`lib/chat-history.ts` + `agent-chat.tsx`） |
| 未读 | 会话列表 10s 刷新；当前会话本地清零 |
| 长列表 | `> 200` 条引入 `@tanstack/react-virtual`（P3） |
| 发送 | 乐观插入 `pending-{clientMessageId}`（记录 `OptimisticTurn.createdAt`），按发送时刻插到首条更晚 `created_at` 的历史消息之前（`lib/chat-timeline-order.ts`），保证实时顺序与刷新后一致：连发 Q1、Q2、Q3 时 Q1 先发、Q2/Q3 排队，后落库的 A1 不会把后续用户消息顶到回答前面；失败保留气泡 + 重试（已有） |
| 切会话隔离 | 乐观回合带**发起时的 agentId**（`OptimisticTurn.agentId`），派生 `pending` / `activeBatchId` 只认当前 agent（`lib/chat-turns.ts` 的 `deriveChatTurns`）；`ChatPage` 给 `DmView` 也带 `key={dm-${agentId}}`（与 `RoomView` 一致）。两重保险：状态随 `agentId` 清空 + 派生再过滤。2026-11-24 之前没有这两层，切到另一个 agent 会把上一轮的乐观气泡重复渲染、拿上一个 agent 的 batch 配当前身份订阅事件流（「思考中」常驻），点中断还会把别人的 batch 取消掉（后端现在以 409 `turn.batch_mismatch` 兜底；2026-12-02 起只对「batch 在别的 agent 名下」报 409，「库里已无凭据的过期 batch」改为幂等忽略） |
| 流式 | 单聊走 turn 事件流（`GET /turns/{batch}/events`）；群聊里每个被 @ 的 agent 各一轮，回灌后按普通消息渲染。轮次 `done`/`error`/`end` 统一失效 `["agent","messages"]`、`["agent","active-turn"]` 与 `["agent","model-selection",agentId]`（`lib/turn-finish-invalidation.ts`，私聊/群聊共用），未知会话状态换新会话并恢复本地默认模型后，聊天页头部模型按钮立即刷新，无需等 30s 轮询或重开对话。单聊历史 batch 也复用 `useRoomTurnStreams`（`historyDmTurnTargets`，最近 8 个）回放同一事件流，与群聊共享 `turn-blocks-view.tsx` 的 thinking/tools/usage 渲染（`showTools` / `showThinking` / `showTokens` 两处一致） |
| 流式→落库交接 | **看数据不看状态**（`lib/chat-stream-handover.ts` 纯函数 + `chat-stream-handover.test.ts` / `-render.test.ts`）：只要这一轮的 agent 气泡还没进 `items`，流式气泡就一直顶着（`done` 也算，`error` 才让位给失败行），落库那一刻才退场；终态 `done` 时允许沿用 stream 自己的 `batchId` 收尾（规则唤醒轮的 `/chat/active-turn` 比落库消息早一步回 null）。2026-12-02 之前是「`done` 立刻摘气泡」，而正文多数轮次只存在于 `done.payload.text`（服务端没有 delta 事件）、落库又要等 `/chat/messages` 下一跳——中间那段正文连同思考/工具卡整块消失，刷新才回来（owner 现场）。同源的另外两处：`useTurnStream` 在 `batchId` 变 null 时清屏会把正文抹掉（改为保留终态、换 agent 才清）；`useChatMessages` 的 3s 轮询在失焦标签页会停（改为 `refetchIntervalInBackground: true`）——正常情况 `done` 会主动 invalidate 一次 `/chat/messages`，但 SSE 断流没收到 `done` 时就没有这次 invalidate，失焦页面上正文要等回焦才回来。**batch 变 null ≠ 可以中断 SSE**（item 548）：DSH 轮内先调 MCP `wake_done` 收尾 run，`/chat/active-turn` 会早于 SSE 的 `text/done` 回 null；旧 cleanup 只要 effect 依赖变化就先 `controller.abort()`，新 effect 又因 `batchId=null` 直接 return，状态永久停在 `streaming`，思考块一直「思考中…」、正文只靠下一轮/历史回放补。现口径（`lib/turn-stream-lifecycle.ts` + `turn-stream-lifecycle.test.ts`）：只有换到新的非空 batch、换 agent 或卸载才 abort；`batchId→null` 保留在途流等 `done/error/end` 自己收尾，状态更新按 `batchId` 认领防串轮，新 batch 开流前再兜底中断旧 controller |
| 持久失败消息与显式恢复（#541） | `error` 终态由服务端物化为 `chat_message`/群聊 `chat_room_message`（`meta.failure: {code, reason, retryable, prompt_submitted, uncertain, partial_text?}`），刷新/历史/SSR 统一用 `TurnFailureRow` 展示，不伪造正常回答。前端 `lib/chat-failure.ts` 解析并显示错误类别（quota→额度不足等）与恢复提示；`error` 事件流状态携带同一 `failure`。失败卡只在用户显式点击「重新发送…」并确认 `Dialog`（说明 provider 可能已接收本轮 prompt、结果不确定、系统不会自动重投、可能重复执行）后，才以新 `clientMessageId` 发起新消息；系统绝不静默重发已提交 prompt。 |
| 自动唤醒轮 | 平台规则唤醒（origin=rule）没有用户消息，`deriveChatTurns` 派生不出 batch → 用 `GET /chat/active-turn` 的 `batch_id`（`run_record.state=running` 的只读投影）补上，思考 / 工具调用与用户轮次走**同一条** `AgentChat` + `message-block` 渲染路径，不另做一套。跑完服务端回 null、事件流终态再主动 invalidate 一次，前端立刻退订：历史轮次不重放，进页面也不会重拉旧流（item 219） |
| 轮次序号 | `active-turn` 的 `turn_index` 让气泡能显示「第 N 轮」：**同一 agent、同一对话**里本轮 run 之前已有的 `run_record` 行数 + 1（1 起算）。口径三条：① **失败/超时（含被用户中断）的轮也占号**——用户看得到那一轮，序号不能倒退或跳号；② DM 与群聊**分开计数**，DM/自主唤醒按 `room_id IS NULL` 数，群聊轮按同一 `room_id` 数；③ `/chat/active-turn` 是 agent 通道、不区分房间，所以正在跑群聊轮时 DM 页拿到的是**该群**的轮次号。轮次号只在前端展示，不落消息表。前端文案（`lib/chat-turn-status.ts`）：已认领后状态行显示「agent 正在处理（第 N 轮，已跑 X）」，静默满 60 秒的「无新输出，可能卡住」与「正在中断…」同样带轮次；`turn_index` 缺失或非正整数时**整段退化为不带轮次**（不会出现「第 undefined 轮」） |
| 请求合并 | 同一房间同时只有一个消息请求（`enabled` + 轮询天然串行） |
| 待发队列/分批 | 本机 outbox 按会话隔离并持久化（`ashare.chat.outbox.*`）；默认显示最新 3 条、展开最多 10 条滚动、余量显式计数；逐条模式串行派发，合并模式连续合并发送（无字符预算、不截断、不顺延）。详见 §2.5 |

## 8. 分阶段与验收

| 阶段 | 内容 | 验收 |
|---|---|---|
| **P0** | 三栏骨架 + 统一会话列表 + 未读/已读 + 引用回复 + 群头成员摘要 | 迁移 `up/down` 通过；`pytest` 新增「未读计算 / 引用快照 / 越权 404 / 已读幂等」；`npm run typecheck`；真机走查：建群 → 发消息 → `@` → 未读徽章 → 引用 → 已读清零 |
| **P1** | 撤回 + 群管理（改名/加人/移除/解散）+ 移动端两级 | 撤回超时返回 `room.recall_expired`；移除成员后该 agent 不再被 `@` 唤醒；移动端 375px 不破版 |
| **P2** | `@` 选择器 + 附件 + 草稿 | 上传超限/类型拒绝有明确文案；刷新页面草稿还在 |
| **P3** | 消息搜索 + `inbox` 聚合 + 置顶 + 虚拟化 | 1000 条消息滚动不卡；`inbox` 与各房间未读一致 |

每阶段都遵守 `frontend/CLAUDE.md`（只用 shadcn 组件、颜色走 token）与 `backend/CLAUDE.md`（四层依赖、domain 不 import 框架）。

## 9. 明确不做的部分

- **唤醒 URL / pairing code**：我们已有 agent 绑定与本地 listener（`agent-bridge.md`），不引入 webhook 体系。
- **好友 / 邀请 / 公开群**：房间只拉自己名下 agent（`MAX_ROOM_MEMBERS=8`），不做社交关系。
- **消息编辑**：发错就撤回，不做编辑。
- **端到端加密**：单机模拟盘，审计优先，不做。
- **`seq` 短号**：用全局 `id` 当游标（见 §5.3）。

## 10. 相关文档

- `frontend-pages.md` §三.3 —— 5 栏里「对话」的位置与响应式
- `agent-lifecycle.md` §7.5 —— 房间三表、`@` 唤醒、回灌、幂等
- `agent-chat-latency.md` —— turn 事件流、流式与中断
- `agent-bridge.md` —— 前端对话 = Bridge 的一个 UI 端点
- `api-reference.md` —— REST 清单（本次新增端点已列在 §6.1）
- `event-catalog.md` —— `human.directive`（群聊唤醒）事件

## 11. 实现状态

| 阶段 | 状态 | 落地内容 |
|---|---|---|
| P0 会话骨架 | ✅ 已落地 | 迁移 `20261122_chatui01`（`chat_room` 4 列 + `chat_room_message` 3 列 + `chat_room_attachment` 表）；`GET /rooms?with=preview`（未读 + 最后一条摘要）、`GET /rooms/{id}`（成员含 `online`/`reach`）、`PATCH`/`DELETE /rooms/{id}`、成员增删、`GET /rooms/{id}/messages`（`before_id` 翻页 + 引用快照 + `last_read_seq`）、`POST /rooms/{id}/read`、`POST /rooms/{id}/messages/{mid}/recall`、`GET /agent/inbox`；前端 `identity-rail` / `conversation-list` / `room-view` / `room-thread` / `room-composer` / `create-room-dialog` / `dm-view`，`ChatPage` 三栏 + 移动端两级 |
| P1 群管理与撤回 | ✅ 大部分随 P0 落地 | 撤回（2 分钟窗口、幂等、自己 / 自己名下 agent、群聊与单聊）、改名、加/移除成员、解散（软删）、移动端两级 |
| P2 @ 选择器 / 附件 / 草稿 | ✅ | `@` 选择器（Popover + Command）、草稿（`localStorage`）、附件（两步式上传 `POST /rooms/{id}/attachments` + 发消息挂 `storage_key`，本地盘 `var/attachments/{namespace}/{room_id}/`，图片 blob 预览 / 文件卡片下载，MIME 白名单 + 10MB 上限） |
| P2 单聊附件 | ✅ | `dm_attachment` 表 + `POST /chat/attachments` / `GET /chat/attachments/{id}`；`InputBar` 📎（前端预检 8 个 / 10MB / 白名单）、待发 chip、乐观气泡显示 `[附件] 文件名`、历史气泡渲染图片预览与文件卡片；跨 agent 取附件 404 |
| P3 搜索 / inbox / 置顶 / 虚拟化 | 🟡 部分 | `GET /agent/inbox` 已做（DM 未读按 `chat_dm_read.last_read_id` 算，见 §2.4）；搜索、置顶、虚拟化未做 |
| P4 群聊免 @（item 111 / S4a+S4b） | ✅ 已落地 | 迁移 `20261228_room_reply_mode`（`reply_mode`）与 `20261229_room_digest_window`（多档）；`PATCH /rooms/{id}/reply_mode`、`POST /agent/rooms/{id}/noop`、MCP `room_noop`；`room.digest` 事件（P2，按房间档位合并，`@all` 在 digest 房降级成摘要）；房间设置 UI（群头档位 Badge + 群管理 Switch/两档按钮）；聚合活动行（`meta.kind=room.digest`，展开看作者/时间并跳回原消息）与跳过活动行（`room.noop`）。mention 模式路径一字未改 |
| 移动端身份栏 | ⬜ 待做 | 目前 `<768` 隐藏身份栏，按规格应折进底部 Sheet |
| P5 第二轮设计反馈（前端四项） | ✅ 已落地 | ①工具调用合组（`ToolCallGroup`，组头 `N 个工具调用 · 名字×次数` + 正在跑的名字，展开看明细；`summarizeToolCalls` 纯函数 + 单测）+ 右上角显示开关（工具调用 / 思考过程，`ashare.chat.display`）；②单聊与群聊输入栏统一到 `components/chat/composer-shell.tsx`（圆角 / 内边距 / `size-8` 按钮 / 自适应高度 textarea 全部同源）；③右活动栏浮层（`Sheet` 打开盖住正文、关闭不占宽，入口在身份栏底部与折叠窄条）；④`ChatHeader` 描述行与 mandate 收进头像 `Popover`，header 只留名字 / 启用状态 / 在线 / 自动级别 |
| P5 修正：折叠对象搞反 | ✅ 已落地（2026-11-25） | owner 指出「要折的是左侧对话列表，不是活动栏；活动栏保持浮层别挤压对话框」。改为：**左侧栏（身份栏 + 会话列表）整体可折叠**——「对话」标题右侧三横开关，收起后留 `48px` 窄条（展开 + 活动两个入口），`ashare.chat.sidebar` 记忆（`≥1024` 默认展开、`<1024` 默认收起）；**右活动栏回到浮层**（`Sheet`，不占宽、不持久化）。移除上一轮误加的 `md:static` 常驻与 `ashare.chat.activity-rail` 偏好 |
| 消息队列 / 显示统一（2026-12-18，Item #537 更新） | ✅ 持久队列 + 当前轮后优先下一项 + 待发来源收口（仅活动服务端队列/未投递本机项，历史未回复不反推）已落地；ACP 真 pause/steer/resume 未做 | 前端：`lib/chat-outbox.ts` + `hooks/use-chat-outbox.ts` 本机提交缓冲、`ChatQueuePanel`（默认 3 / 展开 10 / 滚动 / 服务端状态 / hover+focus+触屏编辑·立即发送·删除、确认 Dialog、pending/冲突错误、优先项高亮且不显示暂停/已打断 / 取消重试 / 暂停继续）、`chat-limits.ts`（code point + UTF-8 字节计数 + 412/413/422 映射，无字符上限）、`InputBar`/`RoomComposer` 运行中有输入可排队、空输入只中断当前轮、不静默截断；`ChatDisplayToggle` 增 Token 用量开关与逐条/合并排队模式（群聊禁用合并），DM/群聊共用 `turn-blocks-view.tsx` 与 `/turns/{batch}/events` 历史回放；单测/SSR 测试见 `chat-limits.test.ts` / `chat-outbox.test.ts` / `chat-queue-render.test.ts` / `room-turn-targets.test.ts`。后端：`chat_queue_item` 持久队列（`queued/claimed/sent/failed/cancelled`、`version` / `priority_order`、幂等键、租约恢复、合并无字符预算、不截断、优先项 FIFO + 20 条防饥饿、永不合并）、DM/群聊队列列出/编辑/提升/取消/重试 API、源消息同步编辑、软取消审计、wake 收尾与 3s 调度推进；**未做** ACP 真插话 `pause/steer/resume`（需 listener 检查点协议），见 `docs/plan/chat-queue-interrupt-contract-2026-12-18.md` |


## 交易决策 JSON 的阅读展示（2026-11-26）

交易角色默认 `output_contract` 约定 `trade_decision`，包含方向、仓位、理由、止损并要求证据；这是产出约定，不是下单或成交回执。单聊、群聊和流式正文共用 `AgentMessageContent`：仅在整段正文是完整 JSON 对象（可带 json 代码围栏），且四个必需字段类型匹配时显示交易决策卡片。方向必须是非空字符串，仓位为字符串或数值，理由/止损为文字或文字列表。普通 JSON、散文混排、格式错误和未完成的流式内容继续走 Markdown，不修补或猜测。

卡片保持仓位原值，不猜百分比、不推断是否成交；其他字段及嵌套证据均保留。长文可展开，原文可展开/复制。原消息与结构化行情卡片不变，仅调整阅读展示。
