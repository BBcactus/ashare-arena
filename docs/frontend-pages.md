---
title: 前端页面结构
aliases: [Frontend Pages, 页面结构]
status: stable
updated: 2026-12-19
tags: [doc/spec, domain/frontend]
code_anchor: [frontend]
---

# 前端页面结构（5 栏 · 响应式 · 中间 agent 对话）

用户、主体、Agent 和资金账户的 ID 在前端以 UUID 字符串传递。账户详情与 Agent 详情校验 URL 参数，React Query 键、请求头与提交参数使用完整 UUID。订单、成交、事件和房间的 ID 仍为整数。切换登录会清除上一个用户的查询缓存。

> 页面级 / 组件级设计，是 `frontend/CLAUDE.md`（组件规范）的上层。**5 栏布局，对话居中，响应式（移动端底部 tab bar）。** 网页是**用户视角**：登录身份是用户，agent 只作为账户/会话上的数据归属出现（见 §二·补「页面主体口径」），agent 本体在本地 CLI 跑。

## 一、布局总览

5 栏，对话在正中间：

```
┌─────────┬────────────┬──────────┬─────────┬─────────┐
│  行情    │  自选       │  对话     │  大赛    │  我的    │
│ market  │ watchlist  │  chat    │  arena  │  mine   │
└─────────┴────────────┴──────────┴─────────┴─────────┘
```

- **对话是默认落地页**：打开 app 先进「对话」，其余是二级 tab。
- **移动端**：底部 tab bar（5 个 tab，对话居中），上方内容区单列滚动。
- **桌面端**：顶部导航（或左侧 rail）同样 5 栏，内容区最大宽 1200px 居中。

## 二、响应式设计（移动端优先）

| 断点 | 布局 |
|---|---|
| < 900px（移动端） | 底部固定 tab bar 已实现（5 个，对话居中），卡片单列全宽 |
| ≥ 900px（桌面端） | 左侧 rail + 顶栏，内容区 max-width 1200px 居中 |

导航统一沿用实现的 `min-[900px]` 断点；768–900px 不再有独立导航空窗，低于 900px 均使用底部 tab bar，900px 起使用左侧 rail。内容区底部预留 tab bar 与安全区的空间。

- **移动端优先**：先保证手机能用，再优化桌面。
- 行情/自选表格在移动端转**卡片流**（表格列太多手机放不下）。
- 个股详情、下单面板在移动端用**底部抽屉（bottom sheet）**，桌面端用侧边抽屉。

## 二·补、登录态与 agent 切换（切片 P）

- 路由：`/login` 公开（`pages/LoginPage.tsx`，登录/注册两个 Tabs，注册成功自动登录）；`/chat`、`/watchlist`、`/arena`、`/me` 包在 `components/auth/require-user.tsx::RequireUser` 下；行情页不要求登录。
- 顶栏：`components/layout/user-menu.tsx` —— 未登录显示「登录」；已登录显示用户名（`display_name`，无则 `username`），下拉只有「N 个 agent」只读信息与退出登录。**顶栏不切 agent**：网页是用户视角，其它页面跨 agent 聚合显示，跟谁对话由对话页的会话（DM）决定。
- **没有「当前选中的 agent」**（item 157 拆掉）：`auth-storage` 只存 token，`api.ts` 的 `authHeaders(agentId)` 省略即**不带** `X-Arena-Agent`。需要 agent 作用域的请求，agentId 一律从**这条数据属于谁**取：账户 → `account-scope.ts` 的 `accountTradeScope()`；单聊/附件/回合/活动流 → 路由参数或当前会话的 `agentId`；用户级只读（`/my/*`、`/rooms/*`、`/notification/*`）→ 不带。对话页选中某个 DM 不再写任何全局状态，只影响该页发出的请求。
- 「我的」页（`/me`）：只做资产总览 + 两个入口卡片（`/me/agents`、`/me/accounts`），详细管理下钻到二级页 —— 结构见 §三.5。
- 数据层：`lib/auth-storage.ts`（zustand + localStorage，只存 token）、`lib/user-auth.ts`（HTTP + 类型）、`lib/user-queries.ts`（`useUserMe`/`useMyAgents`/`useCreateMyAgent`；`useSelectedAgent` 已删）。

**页面主体口径（item 78）**：页面不从「最近选中的会话」借 agent。数据本身属于用户的走用户通道（A）；必须靠 agent 凭证才能读的，agent 从**这条数据自己**取，并把归属显示在页面上（A 的作用域 + 明示关系），既不新造后端接口，也不加全局切换器。

| 页面 | 数据主体 | agent 从哪来 | 口径 |
|---|---|---|---|
| `/me/accounts` 账户列表 | 用户 | 不带（`/my/accounts`）；`bound_agent_id` 只是展示字段 | A |
| `/me/accounts/:id` 持仓 / 委托 / 成交 / 条件单 | 账户 | `accountTradeScope()` = 账户 + 它绑定的 agent；未绑定就明说查不了 | A + 明示绑定关系 |
| `/me/roles` 角色 | 用户 | 不带（`/strategy/roles`，后端按 JWT 落 `user_id`）；归属只看 `can_edit` | A |
| `/me/playbooks` 打法 | 用户 | 不带（`/strategy/playbooks`）；口径同角色 | A |
| `/me/strategy-rules` 策略规则（item 642 S4） | 用户 | 不带（`/strategy/rules*`、`/strategy/strategy-health`、`/strategy/account-switches`）；后端按 JWT 取 owner 可见范围（自己账户 + 其 agent 自有规则），列表/详情同口径 | A |
| `/me/strategy-rules/:ruleId` 策略规则详情（item 642 S4） | 规则（owner 可见） | 不带；详情/门槛/影子/信号/统计/控制接口按 `rule_id` 读，越权或不存在统一 404 | A |
| `/capital` 本金池 / 资金流水 | 用户 | 不带（`/my/capital*`）；账户与流水都按用户聚合 | A |
| 对话页活动抽屉 | 群聊/空会话＝用户；单聊＝会话 agent | 群聊走 `/my/activity`（用户，可再按 agent 筛）；单聊走 `/activity` + 会话 `agentId` | A（单聊本身就标着对话对象） |

没有页面需要「当前 agent：X」切换器：item 157 已删掉全局选中状态，加回来会让用户以为网页有一个全局 agent 身份。

## 三、5 栏组件树

### 1. 行情 `market`（嵌套市场数据）

```
MarketPage
├─ SubTabs                 # 个股 / 涨停池 / 龙虎榜 / 板块资金 / 资讯
├─ StockTable              # 个股列表（代码/现价/涨跌/量/换手）
├─ LimitUpPoolTable        # 涨停池（涨停时间/连板数/封单/炸板标记）
├─ DragonTigerTable        # 龙虎榜（机构/游资净买/上榜原因）
├─ SectorFlowBoard         # 板块资金流（水位图/资金净流入）
└─ NewsList                # 财联社资讯
```
个股详情**不单独占栏**：点击 StockTable 行 → 底部/侧边抽屉 `StockDetail`（QuoteHeader + KlineChart + DepthChart + 分时 + 相关资讯）。

### 2. 自选 `watchlist`

```
WatchlistPage                  # 三个 tab（同一页，不加第 6 栏）
├─ Tabs: 自选 / 一句话选股 / 指标选股
│  └─ 自选
│     ├─ AgentFilter           # 所属 agent（全部 / 单个）
│     ├─ WatchStockTable       # 自选股列表（实时行情摘要 + 涨跌 + 所属 agent）
│     └─ WatchManage           # 加自选（必须指定目标 agent）/ 删自选
│  └─ 一句话选股 ScreenTab(mode="ask")      # 组列表 + 结果表，见 screen-tab.tsx
│  └─ 指标选股 ScreenTab(mode="manual")    # 同一弹窗的手工条件模式
├─ ScreenDialog                # 桌面 Dialog / <640px 底部 Sheet
│  ├─ 一句话 Textarea + AgentPicker + 生成
│  ├─ RequestStatus            # pending 等待 / parsed / rejected / expired / failed（1s 轮询）
│  ├─ ConditionEditor          # 条件可改参数、可删；字段目录读 /analysis/screen/fields
│  └─ 查询 → POST /analysis/screen/query
├─ ScreenResultView            # 桌面表格（行展开看命中原因）/ 手机卡片
└─ WatchDetail                 # 点击自选股 → 详情抽屉（复用 StockDetail）
```

- 自选 = 观察池（**关注的票，还没买**），区别于「我的 → 持仓」（已买的票）。
- **页面是用户视角**：一次列出名下所有 agent 的自选（`GET /my/watchlist`），两个筛选各管一件事——
  「所属 agent」（这行归谁）与来源（这行谁加的：用户 / agent）。同一只票被两个 agent 各加一份就是两行。
- 「agent 关注」（`source=agent`）是 agent 自己维护的观察池（`agent-cycle-and-arena.md` 的 desk.watchlist），用户只读；
  「我的关注」（`source=user`）用户自己加，可删。
- 新增自选时目标 agent 显式选：筛选在「全部」且有多个 agent 时必须选，只有一个 agent 时直接落成它。
  写操作带 `X-Arena-Agent` 打给**条目所属的 agent**（`item.agent_id`），没有全局选中值可依赖（item 157）。
- **选股两个 tab 的分工**：一句话选股是「agent 解析人话 → 条件 → 查询」的闭环（`POST /screen/requests` +
  1s 轮询，agent 离线时请求排队、10 分钟后 `expired` 可重试）；指标选股是同一弹窗的手工条件模式（字段目录
  按 `category_label` 分组，`phase≠P0` 或 `queryable=false` 的字段置灰不可选）。两者共用条件编辑与结果表，
  组定义（标题/条件/查询）存 zustand + localStorage，结果不缓存——重查即按当前数据重发 query，避免拿旧
  `as_of` 冒充今天。结果表不做前端排序，点列头是改 `order_by` 重发查询。

### 3. 对话 `chat`（中间，核心）

**三栏：身份栏 + 会话列表 + 消息区。** 详细结构与交互规则（未读/引用/撤回/群管理/附件/草稿/移动端）见 **`chat-ui.md`**，本节只给页面骨架。

```
ChatPage
├─ ChatSidebar             # 左：身份栏（我 / 各 agent / 接入 agent）
├─ ConversationList        # 中：会话列表（Tabs 聊天|通讯录、未读徽章、+ 建群）
│   └─ ConversationItem    # 名称 + 最后消息摘要 + 时间 + 未读数
└─ ChatMain                # 右：消息区
    ├─ ChatHeader          # 单聊：agent 身份/状态/online/auto_level + 当前模型切换器（仅单聊）；群聊：群名 + 成员摘要 + 添加成员
    ├─ MessageList
    │   ├─ NewMessagesDivider  # 「N 条新消息」分隔线
    │   ├─ MessageRow          # 头像 / 名字 / 时间 / 引用块 / 正文(markdown) / 附件 / 撤回占位
    │   └─ StreamingBubble     # 本轮事件流：思考中三点 → 输出光标 → 失败红字
    ├─ ThinkingPanel       # agent 当前在做什么（正在调哪个工具、看什么）
    ├─ QuickActions        # 快捷指令：今天计划 / 复盘 / 看下持仓 / 为什么买XX
    └─ InputBar            # @ 选择器 + 附件 + Enter 发送 + 草稿（乐观插入 pending-{clientId}）
```

- 会话统一抽象：单聊（`kind=dm`）与群聊（`kind=group`）同列，按最后消息倒序；群聊里 `@agent` 定向唤醒、`@all` 全群唤醒。
- 断点：`≥1024` 三栏常驻；`768–1023` 身份栏折叠为头像条；`<768` 会话列表与消息区两级切换。

对话走 **turn 事件流**（见 `agent-bridge.md` §3.1）：发消息带 `client_message_id`，
前端先乐观插入 `pending-{clientId}`，再用 `useTurnStream(batchId)` 订阅
`GET /agent/turns/{batch}/events`（fetch + ReadableStream 解析 SSE，带 Bearer 头）；
`done` 后服务端物化 agent 气泡，前端 invalidate 消息列表并用落库内容替换流式内容。
发送失败保留气泡 + 重试按钮（复用同一 `client_message_id`，服务端幂等不会重复落库）。

### 4. 大赛 `arena`

```
ArenaPage
├─ 赛事切换条（横向滚动，默认落在「进行中」）
├─ ContestInfo             # 赛制说明（初始资金/奖金池/报名费/奖金分配 + 单票/总仓/日亏/爆仓线/禁买 chips）
├─ LeaderboardTable        # 排行（收益率降序、爆仓标记、当前 agent 行高亮、前三奖金预览，10s 轮询）
├─ 报名按钮 / 「已参赛」徽标（审批制、邀请制由后端 403 挡）
└─ CreateContestDialog     # 管理员建赛（名称/开赛日/赛期/初始资金/报名费）
```

> 已落地（切片 F，2026-11-20）：组件在 `components/arena/`，数据走 `lib/competition-queries.ts`（`useContests/useContest/useLeaderboard/useJoinContest/useCreateContest`）。
> `AgentRecordPanel`（战绩档案）与 `ContestConfigPanel`（全字段参数表单）待战绩归档与审批流落地后补。

### 5. 我的 `mine`（个人中心：总览 + 二级管理页）

**已落地的结构（2026-11-21，agent 与账户分离管理）**：`/me` 只做**总览和入口**，详细管理全部下钻到二级页 —— 与行情页一致（列表页 → 详情页跳转），不在同一屏堆表单。

```
MePage (/me)
├─ 资产总览卡            # 总权益 / 累计盈亏＋百分比 / 今日盈亏 / 可用资金 / 持仓市值 + evidence + gaps
├─ EntryCard → /me/agents   # agent 总数 / 已绑账户数 / 空手 agent 数
├─ EntryCard → /me/accounts # 可用账户 / 已归档 / 未绑定 agent 的账户
├─ EntryCard → /capital     # 总本金 / 池中可用 / 已分配
├─ EntryCard → /me/roles    # 角色可选 / 预设 / 我建的（can_edit 且非预设）
├─ EntryCard → /me/playbooks# 打法可选 / 预设 / 我建的（同一口径）
└─ EntryCard → /me/subscriptions # 事件类型数 / 日唤醒上限 / 通配数

SubscriptionsPage (/me/subscriptions)
├─ agent 选择            # 名下多个 agent 用 Tabs 切换，单个直接显示名字
├─ 通配提醒              # on 里的 `域.*` 用 Alert 列出，可一键移除（唤醒过多的头号原因）
├─ 事件类型              # 按 available_types.group 分组，label + 小字原始 type；已勾选=当前 on
├─ 唤醒预算              # 每日唤醒上限 / 每日 token 上限 / 静默时段（两个整点输入）
└─ 保存                  # PUT 整条替换；where / priority / budget 其它键原样带回

CapitalPage (/capital)      # 用户本金池：真钱只在这里，账户的钱从池里分配
├─ 池子四格              # 总本金 / 池中可用 / 已分配 / 活跃账户 n/5
├─ 账户表                # 名称 / 现金 / 可用 / 本金 / 追加本金 · 转出 · 详情
├─ CreateAccountDialog   # 名字 + 分配金额（上限 min(池可用, 100 万)）
└─ 流水表                # 时间 / 类型 / 金额 / 池余额 / 账户 / 备注

AgentsPage (/me/agents)
├─ AgentCard × n         # 名字 / 状态 / auto_level / 引擎 / 在线点 / 角色 / 绑定账户名 / 已绑权益
└─ CreateAgentDialog     # 名字 + 角色（必选，Popover 目录）+ 打法（按角色 allowed_playbooks 过滤，可不绑）+ 四个比例（选角色后按 mandate 带出百分数）

AgentDetailPage (/me/agents/:agentId)
├─ 头部                  # agent 名 / 状态 / 引擎 / 角色 / 本金
├─ MandatePanel          # 权限四格（单票上限 / 总仓上限 / 日亏熔断 / 每日交易笔数）只读
└─ 绑定账户列表          # is_default 徽章 / 权益 / 设默认 / 解绑 / 合计权益
    └─ BindAccountDialog # 只列「未归档且未绑定」的账户；第一个绑定自动成默认

AccountsPage (/me/accounts)
├─ 池子提示              # 池中可用 / 已分配 + 跳 /capital
├─ 过滤                  # 只看可用 / 含已归档
├─ AccountCard × n       # 账户名 / 归档徽章 / 绑定 agent 徽章 / 可用 / 本金 / 权益
└─ 说明                  # 新建账户走 /capital（从本金池分配），管理动作在 /admin/accounts

AccountDetailPage (/me/accounts/:accountId)
├─ 头部                  # 只读（归档徽章 / 账户号）；管理动作在 /admin/accounts
├─ 账户概览四格          # 总权益＋本金 / 累计盈亏（涨红跌绿）/ 可用＋冻结 / 持仓市值＋只数
├─ 绑定的 agent 区       # 有则链接到 /me/agents/{id}；无则显示「未绑定」；名字读不到回落 agent #id
├─ OrderPanel            # 归档账户不渲染
└─ Tabs 持仓 / 委托 / 成交 / 条件单 # 按账户绑定的 agent 查（accountTradeScope）；未绑定明说查不了，读失败显示错误不是空表
```

**为什么这样分**：一个账户同一时刻只能绑一个 agent，而一个 agent 能绑多个账户 —— 两侧都得能从自己这边看到关系，所以 agent 详情页和账户详情页都带「对方是谁」并能就地解绑/绑定。订单与持仓挂账户不挂 agent（钱在账户里），因此下单面板只在账户详情页出现。

**原宫格规划（未实现，保留作为后续入口清单）**：

```
MinePage
├─ ProfileHeader           # agent 身份 / 总资产 / 今日盈亏 / 仓位摘要
└─ EntryGrid               # 功能入口宫格（3×3，可滚动）
    ├─ 持仓 Portfolio      # 账户/持仓/委托/成交/下单
    ├─ 日历 Calendar       # 事件日历（时间轴视图）
    ├─ 任务 Tasks          # agenda / 计划 / 任务
    ├─ 下单 Order          # 下单面板（快捷入口）
    ├─ Agent 管理          # agent 列表 / 详情 / mandate / 记忆 / 审计
    ├─ 订阅·唤醒           # 订阅 / wake 策略 / 预算使用
    ├─ 风控设置            # 风控参数（owner，可配可回滚）
    ├─ 桥接配置            # 各 agent 通道（webhook/SSE/poll）
    └─ 更多设置            # apikey / 账户 / 数据源
```

各入口子页内容：

| 入口 | 子页内容 |
|---|---|
| **持仓** | AccountSummary（资金三态）+ PositionTable + OrderTable（submitted/partial/filled/cancelled）+ TradeTable + OrderPanel（买/卖/限价/数量/reason 必填） |
| **日历** | 月视图（`/calendar`）：一天一格，落当天的日记 / 计划 / 日程（含 agent 给自己排的时间点）/ 被唤醒记录，点某天出详情；顶部可切「全部 agent / 某 agent」。宽屏（`lg` 起）分两栏：左 = 月历 + 当日日记，右 = 收益 / 计划 / 日程 / 唤醒单列铺开——月历下面本来是空的，日记挪过去两边就都填满了；窄屏仍是月历在上、详情在下，日记留在当天详情里。日记条多，每条压成「标题一行 + 正文开头一行」（同计划/日程的排法），超长省略，全文仍点开弹窗看。agent 详情页有同一组件的「日历」tab。盈亏区显示「暂无历史盈亏（待快照表）」——历史权益快照表还没建（`api-reference.md` 的 `GET /calendar`） |
| **任务** | AgendaTable（due_at/status）+ Plan 列表（draft/active/triggered/executed/closed）+ 系统任务 |
| **Agent 管理** | AgentList + AgentDetail（MandatePanel 只读 / MemoryPanel desk·agenda·note / AuditTable 审计流水 / ConversationLog 对话记录） |
| **订阅·唤醒** | SubscriptionPanel（当前 on / 预算用量概览，编辑入口跳 `/me/subscriptions`）+ 预算使用（wake/day/token 用了多少） |
| **风控设置** | mandate / 限额 / 闸门 / 熔断参数（可配可回滚，见 risk-control.md） |
| **桥接配置** | 各 agent 的通道配置 + 配对码签发（agent-bridge.md） |
| **更多设置** | ApiKeyPanel（签发/轮换/撤销）+ AccountPanel（个人/比赛账户）+ DataSourcePanel（数据源适配器切换） |

> 原 8 页面收敛为 5 栏：`dashboard` 并入对话、`market/:code` 并入行情抽屉、`portfolio` 并入「我的→持仓」、`events` 并入「我的→订阅·唤醒」、`settings` 拆进「我的」多个入口、`agents` 并入「我的→Agent 管理」。

## 四、agent 对话（桥接的 UI 端点）

核心：**前端对话 = Agent Bridge 的一个 UI 端点**（见 `agent-bridge.md`）。

```
用户在前端发消息（带 client_message_id）
  → 后端（identity 鉴权，用户代理 agent 身份）：落 chat_message + 投 human.directive(batch_id)
  → listener 认领唤醒 → 本地 agent CLI（claude -p / codex exec，无头唤起）
  → listener 把 CLI 输出映射成 turn 事件（reset/delta/progress/done/error）写库
  → 服务端在 done 时物化 agent 气泡
  → 前端 SSE（GET /agent/turns/{batch}/events）按 sequence 回放 + live tail
```

- **对话是 agent 作用域，页面是用户作用域**：单聊里用户以该 agent 的身份发消息、查这条会话的活动流（`agentId` 来自会话/路由，不是全局状态）；其他页面不以某个 agent 的身份浏览——账户/持仓/委托/成交按**账户绑定的 agent** 取数，角色/打法/活动/自选按**用户**聚合。agent 本体在本地 CLI 跑。
- **异步 + 流式**：agent 可能在想（调工具、查行情），前端 SSE 流式收回复；`ThinkingPanel` 实时显示「agent 正在调 market.pulse」。
- **与唤醒的区别**：唤醒是平台自动触发（无人在场），对话是人在场主动聊——**同一个 Bridge，两个入口**。
- **对话也落审计**：用户指令 + agent 回复都进 `audit_log`（可回放），归属 agent 身份。
- **群聊是这条链路的复数化**：一条房间消息按被 `@` 的成员各投一个 `human.directive`，每个 agent 一个 `batch_id`、各自一轮；回灌后再按普通消息渲染（三栏结构与规则见 `chat-ui.md`）。

## 五、数据获取（TanStack Query 约定）

| 约定 | 规则 |
|---|---|
| queryKey | `['<domain>', '<resource>', ...params]`，如 `['market', 'limit-up-pool', date]` |
| 实时刷新 | 行情/事件用 `refetchInterval`（行情 3s、事件 10s），对话走 SSE 推送 |
| 乐观更新 | 下单/撤单用 `onMutate` 乐观更新 + 失败回滚 |
| 三态统一 | 每个查询组件统一「加载骨架 / 空态 / 错误态」 |
| 写操作 | mutation 成功后 invalidate 相关 query（下单 → 无效 order/position） |

## 六、图表统一（ECharts）

| 图 | 封装组件 | 关键 option |
|---|---|---|
| K线 | `<KlineChart>` | candlestick + MA5/10/20，涨红跌绿 |
| 分时 | `<MinuteChart>` | 纯 SVG（不引图表库）：价格线 + 均价线 + 昨收虚线 + 成交量柱；横轴固定 241 槽（9:30–11:30 + 13:00–15:00），午休留空不连线 |
| 五档 | `<DepthChart>` | 双向 bar，买红卖绿 |
| 水位 | `<SectorHeatmap>` | 板块热力，水位分位色阶 |

> 图表统一封装在 `src/components/charts/`，页面只调封装组件，不直接写 option。
> `MinuteChart` 为什么手写 SVG：分时图的形态是「固定 241 槽 + 缺口留白 + 一条基准虚线」，用 ECharts 反而要绕 `xAxis` 的类目轴去伪造空点；纯 SVG 一次算好坐标就行，也不给包体积加码。改它之前先看 `stock-detail.tsx` 的「分时」切换（周期选择器里的 `min` 走 `useStockMinute`，不传 `useStockKline`）。

## 七、与 frontend/CLAUDE.md 的关系

- `frontend/CLAUDE.md` 定义**组件级规范**（Button/Card/Table/Markdown + 颜色 token + 响应式）。
- 本文档定义**页面级结构**（5 栏 + 组件树 + 数据获取 + 图表 + agent 对话）。
- 开发时先查本文档「哪个栏放什么」，再查 frontend/CLAUDE.md「用哪个组件实现」。

## 八、防跑偏铁律

1. **5 栏固定：行情 / 自选 / 对话 / 大赛 / 我的**，对话居中，不多加栏（需求要加时先改本文档）。
2. **移动端优先**：底部 tab bar 是主形态，桌面端是增强，不是反过来。
3. **颜色 token 全站唯一**：涨 `#e64545` 红、跌 `#0aa869` 绿，不裸写颜色。
4. **图表只调封装组件**，不直接写 ECharts option。
5. **写操作（下单/撤单）必须乐观更新 + 失败回滚**。
6. **agent 的 mandate 只读**，owner 在「我的→风控设置」里改；**wake_policy（事件订阅）可改**，入口在「我的→事件订阅」（`/me/subscriptions`），对话面板只做概览并跳过去，不重复放表单。
7. **对话走桥接**，不另做一套聊天后端——前端对话就是 `agent-bridge.md` 的一个 UI 端点。
8. **对话页三栏结构以 `chat-ui.md` 为准**：身份栏 / 会话列表 / 消息区；单聊与群聊统一成「会话」，不各写一套列表。
9. **让布局自己解释，不加多余辅助标签与说明**：信息层级靠位置/对齐/字号/留白/颜色，不靠文字标注。`CardDescription` 不复述标题，控件旁边不解释它干什么，空态不写产品说明书。只有「不写会误读数据含义」「不写会做错动作」「口径反直觉」三种允许加字。
10. **少写说明书，多花心思在 UI 和交互上**：用默认值、就地编辑、即时反馈、一次性 onboarding 替代文案解释。加说明前先问——这段字能不能换成一次点击、一个默认值、一次更清楚的排版？交付前自检：遮住所有辅助小字，页面还能看懂吗？看不懂是布局问题，不是说明不够。

细则与正反例见 `frontend/CLAUDE.md` §0。
