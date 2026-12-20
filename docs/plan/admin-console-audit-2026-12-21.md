---
title: 管理后台现状全量审计（2026-12-21）
aliases: [admin-console-audit-2026-12-21, 后台审计 2026-12-21]
status: living
updated: 2026-12-21
tags: [doc/plan, domain/admin, doc/audit]
code_anchor: frontend/src/App.tsx
---


# 管理后台现状全量审计（2026-12-21）

> 基线：`origin/develop` @ `5d19755b`（2026-12-21），worktree `admin-refactor-research-585`。
> 范围：`frontend/src/pages/admin/*`（36 文件）、`frontend/src/components/admin/*`（10 文件）、
> `frontend/src/components/layout/page-header.tsx`、`frontend/src/lib/admin-*.ts`、`frontend/src/App.tsx`、
> `frontend/src/package.json` 实际依赖。只看代码与静态计数，结论均给文件:行号。
> 本审计**只陈述事实和问题**；目标设计与任务拆分见 [admin-console-redesign](../design/admin-console-redesign.md)。

## 2026-12-21 578–584 合入后计数复测

> T0.1 开工前按计划 §0.1.2 复测。审计头部与正文保持基线 `5d19755b` 时点的快照不变，本节只追加 578–584 合入后的差异。

复测时点：`origin/develop` @ `00b47a1c`（items 578–584 全部合入后）；基线：本审计头部 `5d19755b`。

| 范围 | 复测（`00b47a1c`） | 基线（`5d19755b`） | 差值 |
|---|---|---|---|
| `frontend/src/pages/admin/*` | **36 文件 / 18827 行** | 36 文件 / 18535 行 | +0 文件 / +292 行 |
| `frontend/src/components/admin/*` | **13 文件 / 2499 行** | 10 文件 / 2088 行 | +3 文件 / +411 行 |
| `frontend/src/App.tsx` admin 路由块 | 审计 §1.2 的 25 行清单，未变化 | 同左 | 0 |

> 审计头部写的 `components/admin/*`（10 文件）是基线口径；复测为 13 文件，历史基线正文不重写。

逐文件差异（基线 `5d19755b` → 复测 `00b47a1c`）：

| 文件 | 基线行数 | 复测行数 | 变化 | 来源 |
|---|---:|---:|---:|---|
| `pages/admin/AdminDashboardPage.tsx` | 297 | 346 | +49 | #405（item 578） |
| `pages/admin/AdminConfigPage.tsx` | 611 | 717 | +106 | #405（item 578） |
| `pages/admin/AdminDatasourcesPage.tsx` | 1110 | 1251 | +141 | #405（item 578） |
| `pages/admin/AdminAgentCommitmentsTab.tsx` | 185 | 181 | -4 | #412（item 583） |
| `components/admin/admin-catalog-search.tsx` | —（新增） | 220 | +220 | #405（item 578） |
| `components/admin/datasource-toggle-dialog.tsx` | —（新增） | 122 | +122 | #405（item 578） |
| `components/admin/live-refresh.tsx` | —（新增） | 56 | +56 | #405（item 578） |
| `components/admin/admin-layout.tsx` | 154 | 163 | +9 | #405（item 578） |
| `components/admin/admin-nav.ts` | 228 | 232 | +4 | #405（item 578） |

其余 `pages/admin` 32 个文件、`components/admin` 8 个既有文件行数未变。差异全部来自 578–584 已合入改动（#405 item 578、#412 item 583；其余 578–584 提交未触达这两个目录），不是重构任务改动；路由数与 `App.tsx` admin 路由块无变化。

## 1. 事实基线

### 1.1 技术栈（`frontend/package.json` 实读）

- React 18.3 + TypeScript 5.6 + Vite 6.4 + Tailwind 3.4 + shadcn/ui（`components/ui/` 30 个原语）+ TanStack Query 5.59 + react-router 7.18 + zustand + cmdk 1.1 + echarts + lucide-react + sonner。
- **没有** TanStack Table、react-hook-form、zod、@radix-ui/react-alert-dialog、@radix-ui/react-collapsible。
- 测试 runner：`node --test "src/**/*.test.ts"`（Node ≥ 22.18 原生 type stripping）；已有 admin 相关测试 11 个（`lib/admin-*.test.ts`、`lib/agent-tools-admin-render.test.ts`）与 `lib/admin-mutation-feedback.test.ts` 的 4 页 toast/403 文案断言。

### 1.2 路由清单（`frontend/src/App.tsx:60-137`）

| # | 路径 | 组件 | 文件（行数） |
|---|---|---|---|
| 1 | `/admin/login` | `AdminLoginPage` | `pages/admin/AdminLoginPage.tsx`（115） |
| 2 | `/admin` | `AdminDashboardPage` | `AdminDashboardPage.tsx`（297） |
| 3 | `/admin/accounts` | `AdminAccountsPage` | `AdminAccountsPage.tsx`（526） |
| 4 | `/admin/capital` | `AdminCapitalPage` | `AdminCapitalPage.tsx`（241） |
| 5 | `/admin/contests` | `AdminContestsPage` | `AdminContestsPage.tsx`（1170） |
| 6 | `/admin/leaderboard` | `AdminLeaderboardPage` | `AdminLeaderboardPage.tsx`（221） |
| 7 | `/admin/users` | `AdminUsersPage` | `AdminUsersPage.tsx`（501） |
| 8 | `/admin/agents` | `AdminAgentsPage` | `AdminAgentsPage.tsx`（1304，含详情） |
| 9 | `/admin/agents/:agentId` | `AdminAgentDetailPage`（同文件） | 同上 L1057-1131 |
| 10 | `/admin/agents/:agentId/memory/topic/:slug` | `AgentMemoryTopicPage`（**与用户端共用**） | `pages/AgentMemoryTopicPage.tsx`（App.tsx:134 也在用户路由用） |
| 11 | `/admin/agents/:agentId/context/:sessionKey` | `AdminContextSessionPage` | `AdminContextSessionPage.tsx`（939） |
| 12 | `/admin/config` | `AdminConfigPage` | `AdminConfigPage.tsx`（611） |
| 13 | `/admin/risk` | `AdminRiskPage` | `AdminRiskPage.tsx`（636） |
| 14 | `/admin/datasources` | `AdminDatasourcesPage` | `AdminDatasourcesPage.tsx`（1110） |
| 15 | `/admin/data-health` | `AdminDataHealthPage` | `AdminDataHealthPage.tsx`（819） |
| 16 | `/admin/strategy` | `AdminStrategyPage` | `AdminStrategyPage.tsx`（1238） |
| 17 | `/admin/events` | `AdminEventsPage` | `AdminEventsPage.tsx`（1837） |
| 18 | `/admin/channels` | `AdminChannelsPage` | `AdminChannelsPage.tsx`（821） |
| 19 | `/admin/notifications` | `AdminNotificationsPage` | `AdminNotificationsPage.tsx`（688） |
| 20 | `/admin/tasks` | `AdminTasksPage` | `AdminTasksPage.tsx`（530） |
| 21 | `/admin/agent-tasks` | `AdminAgentTasksPage` | `AdminAgentTasksPage.tsx`（227） |
| 22 | `/admin/audit` | `AdminAuditPage` | `AdminAuditPage.tsx`（422）+ `AdminAuditTraceSheet.tsx`（249） |
| 23 | `/admin/admins` | `AdminAdminsPage` | `AdminAdminsPage.tsx`（646） |
| 24 | `/admin/403` | `AdminForbiddenPage` | `AdminForbiddenPage.tsx`（30） |
| 25 | `/admin/*` | `Navigate → /admin` | App.tsx:97 |

**与 `docs/admin-console.md` §二 的出入**（文档漂移，重构时一并校正）：

- §二 列了 `/admin/contests/new`、`/admin/contests/:id`，`App.tsx` 中**不存在**独立子路由；新建/详情都在 `AdminContestsPage`（1170 行）内部用组件 state 切换，选中赛事不进 URL。
- §二 未列 `/admin/strategy`、`/admin/notifications`、`/admin/agent-tasks`、`/admin/agents/:agentId/memory/topic/:slug`、`/admin/agents/:agentId/context/:sessionKey`。
- `/admin/403` 已注册（App.tsx:96）但正常路径不可达：`require-admin.tsx:145-150` 对 **401 和 403 一律** `Navigate /admin/login`，权限不足用户被送回登录页而不是 403。

### 1.3 导航与壳

- `components/admin/admin-nav.ts`：19 项，5 组（概览 1 / 运营 6 / 平台 5 / 观测 5 / 系统 2）。每项带 `slice`(A–G)、`description`、`plans` 历史规划文案字段，UI 只用 `label`/`icon`/`to`（`admin-layout.tsx:80-93`）。只有 `system` 组 `/admin/admins` 标了 `superAdminOnly: true`（admin-nav.ts:216）。**没有任何 permission 字段**，与路由表也是两处手写字符串。
- `components/admin/admin-layout.tsx`（154 行）：
  - 左侧 `aside` 固定 `w-56`，`hidden md:flex`（L80）；移动端水平滚动 `NavLink` 条（`md:hidden`）。
  - 权限过滤只看 `isSuperAdmin`（L19-28、L124）；其余管理员无论权限点都看到全部 19 项，点进去才由后端 403。
  - `header` `h-14`（L98）：只显示当前 `findAdminNav` 的 `label`（md 以上）或「管理后台」、角色 Badge、`display_name/username`、退出按钮。**无面包屑、无页面级操作槽、无全局搜索/命令面板（⌘K）、无主题切换、无「上次更新」、无跳过导航链接**。
  - 主区 `mx-auto w-full max-w-[1200px]`（L145）；`ErrorBoundary key={location.pathname}` 包 `Outlet`（L146-148）——单页崩溃不白屏这一点已具备。
  - 退出：`logout` mutation 成功 `queryClient.clear()` 后 `navigate("/admin/login")`（L68-76）。
- `components/admin/require-admin.tsx`（190 行）：
  - `adminMeQueryOptions`；`isLoading` → `LoadingState`；`401/403` → `/admin/login` 带 `state.from = location.pathname`（**丢 query string**，L150）；其他错误 →「后台连接失败」Card + Alert + 重试/重新登录。
  - `must_change_password` → 全屏 `ForcePasswordChange`（旧密码、新密码 ≥12、确认），成功 `queryClient.clear()` + 跳登录页 `state.changed`（L186 起）。
- `components/layout/page-header.tsx`（55 行）：`PageHeader({title, actions?, back?, badges?, description?})`，被 22 个 admin 文件引用 54 处；无面包屑、无 tabs 槽、无 sticky、无更新时间位。它同时是用户端组件，改动会波及用户端。

### 1.4 共享数据层与模式计数

- `lib/admin-api.ts` 3896 行、362 个 `export`：`AdminApiError{status}`；`adminRequest` 统一 `credentials:"include"` + `X-Admin-Request: 1` + JSON（`lib/admin-api.ts:1-60` 附近）。
- `lib/admin-errors.ts`：`adminErrorMessage(cause)` 统一翻译 401/403/404/5xx/断网/坏 JSON，其余透传后端业务文案（全文 41 行）。
- `lib/admin-permissions.ts`：`hasAdminPermission(granted, needed)` 支持 `*`、精确、`xxx:*`。**只有 6 个 admin 文件使用**（Config、Datasources、Audit 导出、Contests 的公告/提示词卡、ContextTab/ContextSessionPage）；其余页面的按钮不做前端权限收敛。
- 全量计数（`pages/admin` + `components/admin`）：

| 模式 | 文件数/处数 | 备注 |
|---|---|---|
| 裸 HTML 表单/表格元素 `<(button\|input\|select\|table)` | 0 | 组件统一铁律守住了 |
| `PageHeader` | 22 / 54 | 仍有 `AdminDashboardPage`、`AdminDataHealthPage` 等只传 `title` |
| `useQuery` / `useMutation` | 92 / 70 | query key 一律 `["admin", ...]` 手写数组，无集中 key 工厂 |
| `ErrorState` / `EmptyState` / `TableSkeleton` / `Skeleton` | 97 / 104 / 31 / 60 | 另有 7 页用裸 `<p className="text-destructive">` 或 `error.message` |
| `DialogContent` / `SheetContent` | 116 / 25 | Dialog 承载了大量多字段编辑和表格（见问题表） |
| `toast` | 16 文件 / 47 处 | 成功 toast 文案由 `admin-mutation-feedback.test.ts` 锁住 4 页 |
| `role="alert"` / `aria-*` | 25 / 60 | 16 文件有 aria，Risk / Admins / Strategy / Tasks / Channels / DataHealth 等 0 |
| `refetchInterval` | 5 文件 / 13 处 | 全站只有 5 页有自动刷新 |
| `mobileLayout="cards"` | 10 文件 / 10 处 | 另有 Channels 绑定表、DataHealth 表、Leaderboard 表无移动端降级 |
| `SegmentedControl` | 10 / 23 | 用于状态筛选与分组切换（配置分组、账户类型、事件 Tab 旁等） |
| `adminErrorMessage` | 23 文件 / 109 处 | 仍有裸 `error.message`：Accounts:201、Leaderboard:79/L125、Contests 列表 error、DataHealth、Strategy:895/1019/996/1156、Channels |
| `OptionPicker` | 2 / 5 | Leaderboard 选赛事、Audit 部分筛选 |

## 2. 逐页审计

格式：**页面** ｜ 核心任务 ｜ 现状布局与操作流程 ｜ 状态/刷新/错误 ｜ 毒点（证据）。

### 2.1 认证壳

**登录 `/admin/login`**（`AdminLoginPage.tsx` 115 行）
- 任务：管理员账号密码登录；首次登录/改密后回显。
- 布局：`Card` 内 `PageHeader`（L47）+ 用户名/密码输入 + 主按钮「登录」（pending 显示「登录中…」）+ `state.changed` 提示 Alert；错误 `Alert` 用 `(mutation.error as Error).message`（L92）。成功后 `setQueryData(["admin","me"])` 并跳 `state.from`（仅允许 `startsWith("/admin")`）。
- 毒点：① 用 `adminErrorMessage` 之外的裸 message（L92），429 锁定/`Retry-After` 没有专门文案；② `PageHeader` 塞进 Card，标题层级与其它页不一致；③ 密码框无「显示/隐藏」；④ `state.from` 只校验前缀不校验存在性，跳回旧/死路由会落到 404 → `/admin`。

**强制改密**（`require-admin.tsx` L186-190 起）
- 旧密码、新密码 ≥12、确认；改密成功清缓存回登录页。无密码强度提示；错误展示在卡片内（需确认是否 role=alert）。

**403 `/admin/403`**（`AdminForbiddenPage.tsx` 30 行）
- 静态卡片。**不可达**：`require-admin.tsx:145-150` 把 403 也送去登录页。这正是「权限不足没有清晰页面、登录后再被踢回」的根因。

### 2.2 总览

**运行总览 `/admin`**（`AdminDashboardPage.tsx` 297 行）
- 任务：平台健康、进行中比赛、待处理项（报名审批/死信/熔断/失败任务/积压）、今日消耗。
- 布局：`PageHeader「运行总览」` + 多个 `Card`（KPI 指标卡、需要关注的任务、Agent 队列积压、最近事件、今日消耗较高 Agent）；错误用 `adminErrorMessage`，已有「刷新失败，下面仍是上次的结果」内联提示（L93）。
- 数据：6 个独立 query（health 30s、agents 15s、cost 30s、dead-letters 15s、events 15s、tasks 30s，L100-109），每块各自 loading/error。
- 毒点：① **没有页面级「上次更新时间」与手动刷新**，只有各卡各自的 `isFetching` 状态；② 6 块各写一套骨架/错误分支，一处接口挂整页就出现 6 种错落布局；③ KPI 卡没有跳转到对应运维页（死信→事件、失败任务→任务管理、熔断→风控），总览只读不导流；④ `PageHeader` 出现两次（加载/正常分支 L114、L138）。

### 2.3 运营

**账户管理 `/admin/accounts`**（`AdminAccountsPage.tsx` 526 行）
- 任务：开立模拟盘账户（归属人或比赛）、改名、绑定/解绑 agent、归档/恢复、删除、看权益与规则。
- 布局：4 个 query（`["admin","accounts"|"principals"|"agents"|"users"]`）+ 6 个 mutation；`SegmentedControl` 全部/个人/比赛/已归档 + `SearchInput`；`Table` `table-fixed min-w-[950px] mobileLayout="cards"`（L205）；行内 4 个 `ghost` 按钮 + `RowActions`（解绑/归档恢复/删除，仅本页与 Users 用）。
- 毒点：① 列表错误 `ErrorState message={accounts.error.message}`（L201）未走 `adminErrorMessage`；② `RenameButton`（L417-466）成功后 `setOpen(false)`，**无 `isPending` 禁用、无弹窗内错误**；③ `BindButton`（L468 起）列出全部 agent 的 `Button` 平铺，**无搜索、无分页**，agent 多时不可用；④ 新建弹窗归属人列表 `max-h-48` 滚动按钮堆（L305）无搜索；初始本金 `number` 默认 `"1000000"` 不校验空串/非法；⑤ 6 个 mutation 只在 `onSuccess` 关闭/失效，错误出口不统一；⑥ 比赛账户（`isContestAccount`）禁用规则/归档/删除，但禁用原因只出现在按钮 `disabled`，没有 `title`/行内说明。

**本金池 `/admin/capital`**（`AdminCapitalPage.tsx` 241 行）
- 任务：查看本金池与发放记录、给指定账户发放本金。
- 布局：1 query `["admin","capital"]`；发放 `Dialog`（`amount>0`、`note` 必填、默认「管理员发放」），错误用 `p.text-xs.text-destructive`；表格 `mobileLayout="cards"`。
- 毒点：① 错误提示字号 `text-xs` 与其它页 `text-sm` 不一致且**未走 `adminErrorMessage`**（文件内 0 处）；② 只覆盖发放，不提现/回收（若后端无此能力，应在设计中标为「能力不扩」）；③ 无发放后的账户权益回跳链接。

**比赛管理 `/admin/contests`**（`AdminContestsPage.tsx` 1170 行）
- 任务：新建/编辑/取消/结算比赛，按状态机推进（报名→…→结算），查看报名名单并审批/拒绝，维护公告与提示词模板。
- 布局：`PageHeader「比赛管理」` + 操作区（提示词模板 Dialog、新建比赛）；`grid lg:grid-cols-[240px_minmax(0,1fr)]`（L918 起）：左侧赛事列表 Card（整行 ghost 按钮、`aria-pressed`、名称 + 状态 Badge + 日期 + 人数），右侧详情 Card（名称/日期/奖金池/报名费 + 进入下一状态/编辑/取消/结算 + 三列 初始资金/赛期/奖金分配）→ `ContestPromptCard` → `AdminContestAnnouncementCard` → `EntriesCard` 报名名单（`Table mobileLayout="cards" min-w-[500px]`）。
- 状态与刷新：`refetchInterval: 30_000`（L815）；`isLoading` → `Skeleton h-40`；错误 `ErrorState` 裸 `list.error.message`；未选中/失效 → `EmptyState「所选赛事已不在列表中，重新选一场」`；推进失败 `advanceError` 用 `p role="alert"`。
- 毒点：① **选中赛事是组件 state 不进 URL**，刷新回到默认，不能深链到某场比赛；② 一个文件 1170 行混合列表 + 详情 + 6 个 Dialog（新建 L373、编辑 L636、拒绝报名 L782、取消 L1080、结算 L1134、提示词模板 L…）+ 公告 + 报名名单；③ 列表错误裸 message；④ 拒绝报名/取消/结算三个危险操作没有统一确认组件（详见 `ContestPromptPresetsDialog` 等各自实现）；⑤ 与 `docs/admin-console.md` §二 的 `/admin/contests/:id` 路由不一致。

**排行榜 `/admin/leaderboard`**（`AdminLeaderboardPage.tsx` 221 行）
- 任务：只读查看单场比赛榜与跨场战绩榜。
- 布局：`OptionPicker w-72` 选比赛；`LeaderboardCard` + `RecordsCard`（「已结算比赛聚合 · 胜率降序」）；9 列 `text-xs`。
- 毒点：① `ErrorState` 裸 `(board.error as Error).message`（L79、L125）；② 表格**无 `mobileLayout`**；③ 空态也渲染 `Pagination`（L182）；④ 9 列在 `text-xs` 下密集，无列优先级/隐藏低价值列。

**用户管理 `/admin/users`**（`AdminUsersPage.tsx` 501 行）
- 任务：用户列表与检索、新建用户（一次性凭据）、重置密码、解除登录锁定、停用/启用、删除。
- 布局：1 query + 4 mutation；`Table table-fixed min-w-[740px] mobileLayout="cards"`（L201）；新建/重置成功用「一次性凭据」Dialog 展示并复制；删除 Dialog 要求输入用户名，`deletable=false` 时禁用并显示 blocker。
- 毒点：① 新建/启用停用/删除错误渲染在**表格 Card 下方**（L250-264）而不是触发处或弹窗内，弹窗关掉才看到错误；② 新建用户密码 `Input`（L296-305）**没有 `type="password"`**（明文输入）；③ 与 Admins 页共享 `RowActions`，但 Users 无编辑入口（改名只能后端），保持现状不扩；④ `admin-mutation-feedback.test.ts` 锁住了「已停用用户 u1…」文案，重构不得破坏。

**Agent 管理 `/admin/agents` 与 `/admin/agents/:agentId`**（`AdminAgentsPage.tsx` 1304 行）
- 任务：列表（存活口径 `last_seen_at` 90s、总资产/今日盈亏）、绑定/停用、详情：概览、风控边界、工具、订阅、产出、规则、渠道、承诺、凭据（API key 吊销）、运行账、成本、上下文、记忆、自主活动、审计。
- 布局：列表 `CardTitle` 计数 + `SegmentedControl` 状态 + `Pagination` + `Table mobileLayout="cards" min-w-[900px]"`（L368）；绑定 Dialog（L248）、停用 Dialog（L1011）。详情 `PageHeader「Agent 详情」`（L1074/L1082）+ **15 个 `TabsTrigger`**（L1117-1131，`TabsList h-auto flex-wrap`）；子 query `["admin","agent",agentId, ...]`。
- 毒点：① 1304 行单文件容纳列表、详情、15 个 Tab 装配和 3 个 Dialog；② 15 个 Tab 平铺无分组（概览/风控/工具/订阅/产出/规则/渠道/承诺/凭据/运行账/成本/上下文/记忆/自主活动/审计），认知负荷高，且 Channel 页跳转 `/admin/agents/{id}?tab=channels`（ChannelsPage）依赖 tab 进 URL 的约定，需核实现有实现后延续；③ 权限边界 PATCH toast「已保存 {name} 的权限边界，下一次判断按新值生效」、吊销 toast「已吊销 API key #{id}，使用它的请求会立即失败」被测试锁住；④ 子 Tab 组件 10 个文件（AgentAutonomyTab 267 / ChannelsTab 269 / CommitmentsTab 185 / MemoryTab 241 / OutputsTab 231 / RulesTab 103 / SubscriptionsTab 161 / ToolsTab 169 / PromptTab 808 / ContextTab 473）各自组织，Sheet/Dialog/EmptyState 形态不一致（例：ToolsTab 用 Sheet，ChannelsTab 用 Dialog「新增绑定 · {providerLabel}」，AutonomyTab 用 Sheet）。

**Agent 记忆主题 `/admin/agents/:agentId/memory/topic/:slug`**（`pages/AgentMemoryTopicPage.tsx`，**与用户端共用**）
- 共用组件挂在 `/admin` 壳下渲染；`docs/admin-console.md` 未记录。重构时不能直接改该文件（会波及用户端），需在 v2 外壳下包一层或明确保留为共用页（见主设计「共用组件」）。

**上下文会话 `/admin/agents/:agentId/context/:sessionKey`**（`AdminContextSessionPage.tsx` 939 行）
- 任务：查看某会话的上下文组成/预算/裁切。
- 布局：6 个 `PageHeader` 分支（加载/错误/无权限/空/有数据等）；back 指 `/admin/agents`；权限不足用 `EmptyCard contextEmptyState("permission")` 而非 403；`aria` 7 处。
- 毒点：① 939 行 + 6 个 header 分支，加载/错误/空态各人写各的；② 权限不足显示为空态卡（「看起来像没数据」），应统一为无权限态。

### 2.4 平台

**配置中心 `/admin/config`**（`AdminConfigPage.tsx` 611 行）
- 任务：按分组查看/编辑可热更新的配置参数，查看历史与回滚；只读固定规则。
- 布局：`SegmentedControl` 分组（含「全部」）+ 刷新按钮；Card「可调参数」+ 数量；`Table mobileLayout="cards" table-fixed min-w-[850px]`（L282）列：参数 / 当前值（右对齐 `tabular-nums`）/ 类型 Badge / 说明 / 最近更新（`TableTime` + `updated_by`）/ 操作（编辑 disabled `!editable` + title `readonly_reason`；历史）；`Card「固定规则（只读）」grid sm:grid-cols-2`（L365）；Dialog 编辑 L388 / 历史 L493 / 回滚 L573。
- 状态：两态错误——无数据整页 `ErrorState`，有数据 inline「刷新失败，下面仍是上次的结果：…」；`isFetching` → `UpdatingNotice`；空态「没有符合条件的配置」；409 乐观锁冲突保留编辑。
- 毒点：① 分组切换不进 URL；② 「固定规则（只读）」的 grid 与可编辑表格是两套呈现，同页两种信息密度；③ 长文本/JSON 参数用 Dialog 编辑，空间不足；④ `说明` 列文字长度不受控。

**风控与运维 `/admin/risk`**（`AdminRiskPage.tsx` 636 行）
- 任务：紧急停止（kill switch）置位/解除、熔断列表（daily_loss / anomaly_pause）排查与人工解除、初始配额编辑、自检 6 探针、异常暂停规则只读。
- 布局：5 个 Card：紧急停止（L214）、熔断列表（L246）、初始配额（L355）、自检（L426）、异常暂停规则（L468）；配额编辑 grid + `type="number" placeholder="默认 ${field.fallback}"`（L396），`dirtyQuota` 才可保存，错误 `p role="alert"`（L416）；置位/解除 Dialog（L492，`maxLength=200`，placeholder「解除依据」/「事故说明」，错误 `role=alert` L510）；解除熔断 Dialog（L535，placeholder「核查结论」，错误 L553）；成功 toast 多条。
- 毒点：① **`aria-*` 0 处**，输入框只有 placeholder 没有 label；② 紧急停止卡与熔断列表同屏但操作层级不同，没有区隔；③ 无跳转到「审计按 action 过滤」的入口；④ 配额编辑器没有「恢复默认」的视图区分（占位符是唯一线索）。

**数据接口 `/admin/datasources`**（`AdminDatasourcesPage.tsx` 1110 行）+ `source-routing-card.tsx`（321 行）
- 任务：数据源路由总览、采集端点列表（35 个 `EndpointSpec`）与健康、编辑可调参数、暂停/恢复、手动 run、查看最近一次结果。
- 布局：首块 `SourceRoutingCard`；`PageHeader` 3 分支（错误 L334 / 加载 L341 / 主 L388）；数据源筛选一排 Button + 计数；运行中 Badge；刷新同时 refetch endpoints + scheduler；`Card「采集端点」` + 健康 Badge；`Table` 右侧 sticky 操作列、行 `tabIndex=0` + Enter/Space 打开详情（L…）；4 个 Dialog：详情 L673 / 编辑 L848 / 确认修改 L1048 / 结果 L1088。
- 状态：2 个 query 各 30s `refetchInterval`（L207、L212）；`can()` L194-197。
- 毒点：① **编辑→确认→结果 串行 4 个 Dialog**，没有步骤感；② 行内点击靠手写 `tabIndex/onKeyDown`，缺完整 `role="button"`/`aria-label`；③ `adminErrorMessage` 0 处；④ 1110 行单文件；⑤ `title="…"` 原生提示代替 Tooltip（健康列 `title=baseline`）。

**数据健康 `/admin/data-health`**（`AdminDataHealthPage.tsx` 819 行）
- 任务：表新鲜度（26 张表）、异常清单、采集缺口近 7 日、完整性基线、修复（`repair kind sync/kline/recompute/manual/none`，`dry_run` 默认）、归档账户。
- 布局：`PageHeader` 仅 title；Card「检查结果」头：`as_of` + 最近交易日 + 「修复全部 N」(Wrench) + 「重新检查」；摘要 3 个大数字 ok/warn/fail；Card「异常」（空态「没有发现异常」）；Card「表新鲜度」`Table`（**无 `mobileLayout`**）；Card「采集缺口 · 近 7 日」L735；归档账户 Dialog L647。
- 毒点：① `report.isError` 只在页头下 `p.text-sm.text-destructive` 显示原始 message，无重试按钮、无 `adminErrorMessage`；② 3 个大数字没有口径/单位说明（ok/warn/fail 各指什么表口径）；③ 修复是后台长任务，没有运行中/结果留存视图（仅 toast/当前报告）；④ 表新鲜度 Table 无移动端降级。

**策略管理 `/admin/strategy`**（`AdminStrategyPage.tsx` 1238 行）
- 任务：角色（roles）与打法（playbooks）的增删改查、模板 JSON 编辑。
- 布局：`Tabs` 角色/打法（L874-875）；roles/playbooks/单个 playbook query（L276-290）；Card 角色 L881 / 打法 L1005；5 个 Dialog（新建角色 L1088、编辑角色 L1119、删除角色 L1150、新建打法 L1178、编辑打法 L1212）。
- 毒点：① 大量裸错误：`roles.error.message`（L895）、`playbooks.error.message`（L1019）、`removeRole.error.message`（L996/L1156）、模板 JSON parse `template 不是合法 JSON：${(error as Error).message}`（L526）、表单错误 `(createRole.error as Error).message` 等（L581-586）；② **`aria-*` 0 处**；③ 1238 行 + 5 个多字段 Dialog；④ JSON 模板在 `textarea` 中无等宽字体/格式校验/保存前确认。

### 2.5 观测

**事件管理 `/admin/events`**（`AdminEventsPage.tsx` 1837 行）
- 任务：事件检索与详情、投递明细、重放、死信队列（重投/丢弃需 reason）、订阅只读列表与跨 agent 反查、唤醒记录、手动发事件（仅 P0/P1）。
- 布局：`PageHeader「事件管理」` + `Tabs` 事件/死信/订阅（L155-157）+ 右侧「手动发事件」；事件筛选：TypeFilter、SeverityFilter、agent UUID `Input w-80`（非法时 `aria-invalid` + `role="alert"` 校验文案，`enabled=false` 保留 `placeholderData`）、trace_id、dedupe_key、`datetime-local` 起止、清除筛选；`InvalidFilterState`；loading `Skeleton h-40`；error `ErrorState adminErrorMessage`；空态 `EmptyState`；详情 Sheet（`SheetTitle` L1304，空态「这条事件没有投递明细」）；重放 Dialog L689；DLQ 重投 Dialog L936、丢弃 Dialog L973；订阅 Card L1144 + 订阅 Sheet（唤醒记录空态「还没有唤醒记录」L1344）；手动发事件 Dialog L1524/L1619。`adminErrorMessage` 14 处、`aria` 10 处。
- 毒点：① 1837 行单文件 = 3 个 Tab + 5 Dialog + 1 Sheet + 手动发事件表单；② 首屏筛选控件 6+ 个平铺，无「高级筛选」收拢；③ 事件详情与投递明细在一张 Sheet，投递错误堆叠时很长；④ 手动发事件是危险写操作，和只读检索同页，仅靠 Tabs 右侧按钮区分。

**通知通道 `/admin/notifications`**（`AdminNotificationsPage.tsx` 688 行）
- 任务：通知投递统计（按类型/级别/通道）、通知列表检索、详情、发送测试通知。
- 布局：`PageHeader`；收件人 UUID 筛选（`aria-invalid` + `role="alert"` L215-227）；起止时间 `aria-label`（L287/L295）；Card 通知 L308 / 按类型 L328 / 按级别 L348 / 通道 L369 / 列表 L397；`list.isError` 且有数据时 inline「刷新失败，下面仍是上次的结果：…」L457；详情 Sheet L553；发送测试 Dialog L624（收件人校验）；`Pagination` L527。`adminErrorMessage` 5、`aria` 10。
- 毒点：① 3 张统计卡 + 通道卡 + 列表卡同屏无主次；② 发送测试通知成功后与列表刷新关系弱（需核实是否 invalidate）；③ 列表筛选与统计卡不联动（统计是全局还是筛选后，界面没说）。

**任务管理 `/admin/tasks`**（`AdminTasksPage.tsx` 530 行）
- 任务：调度任务列表（daily/interval/matcher），立即运行、暂停、恢复；`task_run` 执行历史分页与按任务名筛选。
- 布局：`Tabs` 任务/执行历史（L228-229）；tasks 15s、history 30s（L161、L168）；Card「调度任务」L248（`run_now`/`pause`/`resume` 按 `canRun||running||busy`、`canPause||busy` 禁用）；Card「执行历史」L354 + 任务名 Input + `Pagination` L482；确认 Dialog L506；错误 `adminErrorMessage`，操作失败 `setError` 页面级（L182-183、L204）。
- 毒点：① 错误是页面级 banner，不定位到行/按钮；② 行内操作按钮多（运行/暂停/恢复/历史）；③ **`aria` 0 处**；④ 与 Dashboard 的「失败任务」无互链。

**任务板 `/admin/agent-tasks`**（`AdminAgentTasksPage.tsx` 227 行）
- 任务：agent 之间的派活与回执列表。
- 布局：`PageHeader「任务板」` + description「agent 之间的派活与回执，按创建时间倒序。」；`CardTitle「派活 {total} 条」`；搜索 form `aria-label="搜索任务"` placeholder「标题或简报」；`SegmentedControl` 状态；`Pagination`；`adminErrorMessage`。
- 毒点：① 「任务板」与「任务管理」命名相近、侧栏相邻，语义混淆；② 无详情入口（只有列表行展开/无详情，需核实）；③ 只读，无运维动作。
- T2.11 注记（2026-12-21）：已核实后端 `backend/app/agent/api/admin_agent_routes.py:1890-1923` 只有列表接口 `GET /agent-tasks`、**无任务详情路由**；v2 页更名「Agent 任务」（术语表已登记并区分「任务管理」），`/admin-v2/agent-tasks` 只做列表 parity（搜索 / 状态分段 / 分页进 URL，不轮询），不新增详情页。

**审计日志 `/admin/audit`**（`AdminAuditPage.tsx` 422 行 + `AdminAuditTraceSheet.tsx` 249 行）
- 任务：只读审计检索、行展开 detail、trace 链路抽屉、导出 CSV/JSONL（5 万行硬上限）。
- 布局：query `["admin","audit",query]` L118；`PageHeader` L150；筛选 action 精确匹配 `aria-label`（L156）、起止时间（L163、L171）；导出按钮权限 `me.data.permissions.includes("*") || includes("audit:log:export")`（L98-99），导出错误 `setExportError(adminErrorMessage)` L130；Card L217；`ErrorState` L232；inline 刷新失败 L244；行展开 detail；`AdminAuditTraceSheet`（L373）；`Pagination` L355。`adminErrorMessage` 与 `aria` 已有。
- 毒点：① 界面只暴露 action 精确 + 起止时间 3 个筛选，运维常见的「某个管理员/某个结果」要手输 action 全名；② 导出无确认/无进行中进度（5 万行可能慢）；③ 审计是本项目铁律（全程可追踪），但其它页（风控、配置、任务）没有直达「已过滤审计」链接。

### 2.6 系统

**管理员账号 `/admin/admins`**（`AdminAdminsPage.tsx` 646 行）
- 任务：仅 super_admin：管理员列表与检索、新建、编辑（角色/显示名/锁定）、重置密码（一次性临时密码）、强制下线、删除。
- 布局：`PageHeader` L228；Card「管理员」+ 搜索（placeholder「用户名 / 显示名 / 角色」）；`Table`；行操作 编辑/重置密码/强制下线/删除（`disabled=self||locked||remove.isPending` 等 L316-341）；错误：重置密码失败（{username}）L366-367、强制下线失败 L371-372、删除失败 L376-377 **均渲染在表格下方** `p role="alert"`；4 个 Dialog：新建 L386、编辑 L466（`lockedChoice`/`lastSuperLocked` 禁用但无原因说明）、一次性密码 L570、删除 L602（须输入用户名，错误 L622）。`adminErrorMessage` 8、`aria` 0。
- 毒点：① 4 个行内操作挤在右侧，删除/重置/强制下线危险操作与编辑同级；② 失败错误出现在表格下方，和触发行脱离；③ 禁用原因（不能降级最后一个超管/不能操作自己）看不到；④ `aria` 0；⑤ `admin-mutation-feedback.test.ts` 锁住「已创建管理员 newadmin」「已强制下线管理员 alice：2 个会话已下线」与 403 前缀「重置密码失败（alice）：当前管理员没有这个操作的权限」。

## 3. 横向问题清单（按严重度）

| # | 问题 | 证据 | 影响 | 归类 |
|---|---|---|---|---|
| P0-1 | 403 与 401 同路跳登录页，`/admin/403` 不可达；权限不足用户被登出 | `require-admin.tsx:145-150`、`App.tsx:96` | 无权限者丢失上下文、被误认为掉线；与 owner 安全要求「无权限 403 且不泄露数据」冲突 | 守卫/安全 |
| P0-2 | 头部导航/按钮不做权限收敛，19 项全展示，点入后才 403 | `admin-layout.tsx:19-28,124`；`hasAdminPermission` 仅 6 文件用 | 低权限账号看到大量不可用入口；观感「拼凑」 | 权限/RBAC 前端 |
| P0-3 | 登录跳转只保留 `location.pathname`，丢 query string（如 `/admin/agents/x?tab=channels`） | `require-admin.tsx:150` | 重新登录后上下文丢失 | 守卫/状态 |
| P1-1 | 错误处理 4 套并存：`ErrorState`+`adminErrorMessage`（23 文件）/ 裸 `error.message`（7 文件）/ 页面级 `setError`（Tasks）/ 表格下方 `p role=alert`（Users、Admins） | §1.4 计数、§2 各页 | 同一类 403/404/断网在不同页文案与位置不同；错误离触发点远 | 状态/交互 |
| P1-2 | 无统一「上次更新时间/生效态」；`refetchInterval` 仅 5 文件 13 处 | §1.4 | 实时运维数据看不出新旧，用户反复手刷 | 交互/一致性 |
| P1-3 | 多字段编辑/列表塞进 Dialog（Events 5 Dialog、Datasources 串行 4 Dialog、Strategy 5 个多字段 Dialog、Contests 6 Dialog） | §2 各页 | 小屏溢出、丢失上下文、标题层级乱 | 交互/信息架构 |
| P1-4 | 选中对象/分组/Tab 不进 URL 或只进部分：Contests 选中赛事（state）、Config 分组（state）；Agents 详情 Tab 进 `?tab` 但 Channels 硬编码跳 `/admin/agents/{id}?tab=channels` | `AdminContestsPage.tsx`、`AdminConfigPage.tsx:226`、`AdminChannelsPage.tsx` | 不能深链、刷新回默认、迁移时改路由会断 | 导航/状态 |
| P2-1 | 巨型单文件：Events 1837 / Agents 1304 / Strategy 1238 / Contests 1170 / Datasources 1110 / ContextSession 939 / Channels 821 / DataHealth 819 / PromptTab 808 | `wc -l` | 难维护、多人并行冲突、职责混合 | 工程结构 |
| P2-2 | 无全局命令面板/快捷搜索，19 项侧栏纯平铺无分组折叠 | `admin-layout.tsx:80-93` | 运维（事件→任务→审计→风控）之间跳转慢 | 导航 |
| P2-3 | PageHeader 仅 title（Half the pages），无面包屑/操作槽/更新时间；Login 把 PageHeader 塞进 Card | `page-header.tsx:7-55` | 页面没有统一「这是什么 / 现在状态 / 下一步」节奏 | 壳/层级 |
| P2-4 | 术语/交互不统一：「任务板」vs「任务管理」；Tab 内 Sheet 与 Dialog 混用（ToolsTab Sheet、ChannelsTab Dialog、AutonomyTab Sheet）；`text-xs`（Capital/Risk/Leaderboard）与 `text-sm` 错误字号并用；「运行中」用 Badge、「pending」用 disabled 等混搭 | §2 各页 | 观感拼凑、用户要重新学每页 | UI 一致性 |
| P2-5 | 可访问性覆盖极不均衡：aria 0 处文件：Risk、Strategy、Admins、Tasks、Channels、DataHealth 等；Datasources 行手写 `tabIndex` 无 role | §1.4 计数 | 键盘/读屏不可用；违反 standards/ui-components 既有口径 | 可访问性 |
| P3-1 | 特殊值/禁用原因只靠 `title` / placeholder（Risk 配额默认值、Config `readonly_reason`、Admins 禁用）；Leaderboard/Channels/DataHealth 表无 `mobileLayout` | §2 各页 | 触屏/移动端溢出，禁用不解 | 响应式/反馈 |
| P3-2 | 旧 `admin-console.md` 路由清单与代码不一致（缺 5 路由、多 2 路由）；Agent 共用页 `AgentMemoryTopicPage` 未记录 | §1.2 | 文档漂移 | 文档 |

## 4. 已有且必须保留的好资产

- `lib/admin-errors.ts` 的 `adminErrorMessage` 口径、`lib/admin-permissions.ts`、`lib/admin-api.ts` 的 401/403 语义与 `X-Admin-Request` 头。
- `lib/admin-mutation-feedback.test.ts` 锁定的成功/403 toast 文案（4 页）——重构后这些语义必须等价保留（可从新组件发同样文案，测试改为针对 v2 路径但断言语义不变）。
- `components/market/data-state.tsx` 的 `TableSkeleton/EmptyState/ErrorState/UpdatingNotice/InvalidFilterState`——v2 复用或复制到 v2 命名空间，不改用户端文件。
- `components/ui/*` 30 个 shadcn 原语（不重建）。
- `ErrorBoundary key=pathname` 包 Outlet 的单页隔离思路（`admin-layout.tsx:146-148`）。
- 移动端 `mobileLayout="cards"` 表格降级模式（保留并补全缺的 3 张表）。

## 5. 方法说明

- 计数来自 2026-12-21 对 worktree 的 `grep`/`wc`/`sed` 实读；未修改任何文件，未启动服务，未在浏览器中截图（本次为静态审计）。
- 未核实项已在各页标「需核实」，在实施前需由执行 worker 用运行时确认（特别是 Sheet/Dialog 并存的意图、`?tab=` 是否已进 URL、发送测试是否 invalidate）。
