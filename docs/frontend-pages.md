# 前端页面结构（5 栏 · 响应式 · 中间 agent 对话）

> 页面级 / 组件级设计，是 `frontend/CLAUDE.md`（组件规范）的上层。**5 栏布局，对话居中，响应式（移动端底部 tab bar）。** 用户以 agent 身份视角登录，前端是「给人看的页面」，agent 本体在本地 CLI 跑。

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
| < 768px（手机） | 底部 tab bar（5 个，对话居中），卡片单列全宽 |
| 768–1024px（平板） | 底部 tab bar 或左侧 rail |
| > 1024px（桌面） | 顶部导航 + 内容区 max-width 1200px 居中 |

- **移动端优先**：先保证手机能用，再优化桌面。
- 行情/自选表格在移动端转**卡片流**（表格列太多手机放不下）。
- 个股详情、下单面板在移动端用**底部抽屉（bottom sheet）**，桌面端用侧边抽屉。

## 二·补、登录态与 agent 切换（切片 P）

- 路由：`/login` 公开（`pages/LoginPage.tsx`，登录/注册两个 Tabs，注册成功自动登录）；`/chat`、`/watchlist`、`/arena`、`/me` 包在 `components/auth/require-user.tsx::RequireUser` 下；行情页不要求登录。
- 顶栏：`components/layout/agent-switcher.tsx` —— 未登录显示「登录」；已登录显示当前 agent 名，下拉可切换 agent（切换即改 `X-Arena-Agent` 并清缓存）、进「管理我的 agent」、退出登录。
- 「我的」页顶部：`components/agents/my-agents-card.tsx` —— 账号下的 agent 卡片网格（当前项高亮），`CreateAgentDialog` 调 `POST /my/agents`，卡片显示单票/日亏熔断/日均笔数等 mandate 摘要。
- 数据层：`lib/auth-storage.ts`（zustand + localStorage）、`lib/user-auth.ts`（HTTP + 类型）、`lib/user-queries.ts`（`useUserMe`/`useMyAgents`/`useSelectedAgent`/`useCreateMyAgent`）。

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
WatchlistPage
├─ WatchGroupTabs          # 自选分组（agent 关注 / 我的关注）
├─ WatchStockTable         # 自选股列表（实时行情摘要 + 涨跌）
├─ WatchDetail             # 点击自选股 → 详情抽屉（复用 StockDetail）
└─ WatchManage             # 加自选 / 删自选 / 建分组
```

- 自选 = 观察池（**关注的票，还没买**），区别于「我的 → 持仓」（已买的票）。
- 「agent 关注」分组显示 agent 的 watchlist（`agent-cycle-and-arena.md` 的 desk.watchlist），用户只读；「我的关注」用户自己加。

### 3. 对话 `chat`（中间，核心）

```
ChatPage
├─ ChatHeader              # 当前对话 agent（身份/状态/online/auto_level）
├─ AgentChat               # 对话流（服务端历史 + 乐观消息 + 本轮流式气泡）
│   ├─ MessageBubble       # user / agent(markdown) / system 三态
│   └─ StreamingBubble     # 本轮事件流：思考中三点 → 输出光标 → 失败红字
├─ ThinkingPanel           # agent 当前在做什么（正在调哪个工具、看什么）
├─ QuickActions            # 快捷指令：今天计划 / 复盘 / 看下持仓 / 为什么买XX
└─ InputBar                # 输入框 + 发送（乐观插入 pending-{clientId}）
```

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

### 5. 我的 `mine`（个人中心，宫格入口嵌套）

顶部账户概览 + 功能入口宫格：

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
| **日历** | 事件中枢的时间轴视图：计划 / 任务 / 盈亏 / 交易日 / 节假日 / agent 创建的唤醒事件，全部落成事件按时间轴摆（`agent-cycle-and-arena.md` 的「日历升格」） |
| **任务** | AgendaTable（due_at/status）+ Plan 列表（draft/active/triggered/executed/closed）+ 系统任务 |
| **Agent 管理** | AgentList + AgentDetail（MandatePanel 只读 / MemoryPanel desk·agenda·note / AuditTable 审计流水 / ConversationLog 对话记录） |
| **订阅·唤醒** | SubscriptionPanel（wake_policy 只读）+ 预算使用（wake/day/token 用了多少） |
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

- **用户代理 agent 身份**：用户登录后以某个 agent 的身份对话，看到的是该 agent 的账户/持仓/决策/记忆。前端是「给人看的」，agent 本体在本地 CLI 跑。
- **异步 + 流式**：agent 可能在想（调工具、查行情），前端 SSE 流式收回复；`ThinkingPanel` 实时显示「agent 正在调 market.pulse」。
- **与唤醒的区别**：唤醒是平台自动触发（无人在场），对话是人在场主动聊——**同一个 Bridge，两个入口**。
- **对话也落审计**：用户指令 + agent 回复都进 `audit_log`（可回放），归属 agent 身份。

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
| 分时 | `<IntradayChart>` | line + 均价线，红涨绿跌 |
| 五档 | `<DepthChart>` | 双向 bar，买红卖绿 |
| 水位 | `<SectorHeatmap>` | 板块热力，水位分位色阶 |

> 图表统一封装在 `src/components/charts/`，页面只调封装组件，不直接写 option。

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
6. **agent 的 mandate/wake_policy 只读**，owner 在「我的→风控设置」里改，对话面板不给改入口。
7. **对话走桥接**，不另做一套聊天后端——前端对话就是 `agent-bridge.md` 的一个 UI 端点。
