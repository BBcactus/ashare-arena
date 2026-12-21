---
title: 管理后台全量重构设计（admin-v2）
aliases: [admin-console-redesign, admin-v2, 管理后台重构设计]
status: draft
updated: 2026-12-21
tags: [doc/design, domain/admin, domain/frontend]
code_anchor: [frontend/src/admin-v2, frontend/src/lib/admin-api.ts]
---


# 管理后台全量重构设计（admin-v2）

> 状态：**draft（已调研、未开工）**。实现须等 items 578–584 收尾（见 [分阶段计划](../plan/admin-console-redesign-plan.md) §0）。
> 事实依据：[现状审计](../plan/admin-console-audit-2026-12-21.md)（文件:行号）、[开源调研](admin-console-redesign-research.md)（2026-12-21 实查）。
> 任务拆分与 parity 矩阵不在本篇，见 [admin-console-redesign-plan.md](../plan/admin-console-redesign-plan.md)。

## 1. 目标与非目标

**目标**：把 `/admin` 做成一套「运维工作台」：信息架构按运维任务组织，统一的壳与设计系统，每页有清晰任务主线，所有状态（加载/空/错/无权限/禁用/冲突）覆盖一致，并且能在不打断旧后台的前提下逐页替换。

**非目标**（明确不做）
- 不改后端接口/权限模型/表结构；不为了界面改业务语义与字段口径。
- 不引入新 npm 运行时依赖（`admin-v2` 只用已有的 `@/components/ui` 原语 + radix 包 + `cmdk` + `lucide-react` + `@tanstack/react-query` + `sonner`）；不升级 Tailwind/Vite/React。
- 不改用户端 5 栏界面与 `pages/*` 用户页面（`AgentMemoryTopicPage` 共用页保持原样）。
- 不做多布局切换、主题色自定义、多标签页（tab-bar）、i18n、AI 助手。
- 不新增产品能力（例如本金池回收、用户改名）——只重构既有能力与交互。

**决策记录（为什么这么做）**

| 决策 | 理由 |
|---|---|
| 独立目录 `frontend/src/admin-v2/` + 独立入口 `/admin-v2`，strangler 逐页迁移 | owner 硬约束：旧 `/admin` 在重构期间始终可用；新旧代码互不依赖，旧页面不被新样式/路由污染 |
| 零新依赖 | 现有 shadcn 原语 + radix（dialog/popover/tabs/separator/tooltip/slot/dropdown-menu/scroll-area/avatar）+ cmdk 已覆盖侧栏、命令面板、抽屉、确认框；新依赖会扩大供应链与样式体系 |
| 确认弹窗用 Dialog + `role="alertdialog"`，不引 `@radix-ui/react-alert-dialog` | 语义（焦点陷阱、Esc、遮罩、`aria-labelledby/describedby`）Dialog 已有；Radix AlertDialog 的差异主要是点遮罩不关闭，用 `onInteractOutside/onEscapeKeyDown` 阻止即可，零新包 |
| `ConfirmDialog` 的危险操作统一红色按钮 + 可选「输入对象名确认」+ 可选必填原因 | 保留 Admins/Users 删除的现状语义并推广到其它危险操作；文案写「保留什么、失去什么」 |
| v2 路由 `permission` 字段驱动侧栏/面包屑/守卫/按钮 | 解决现状 P0-2（19 项全展示）与导航-路由两处手写 |
| 不做 TanStack Table | 现有 95% 表格是服务端分页 + 简单搜索；自写 `DataTable`（排序/列显隐/分页/移动端卡片）约 250 行，比引表库 + 重写 19 页数据管道便宜；需要时再评估 |
| 表单不引 react-hook-form/zod | 单字段/小表单为主，统一 `Field` + `useFormState` + 提交时校验足够；服务端返回的业务文案直接展示 |
| 分组 6 组（总览/运营/Agent/平台/消息与事件/治理） | 见 §2；按「谁在用、处理什么」组织，而不是按 route 字母序 |

## 2. 目标信息架构

### 2.1 侧栏分组（19 项，与现状一一对应，无删减）

| 组（sidebar title） | 项 | v2 路由（同后缀） | 权限点（路由级） | 徽标（来自 overview，若无则无） |
|---|---|---|---|---|
| **总览** | 运行总览 | `/admin-v2` | 登录即可（`/admin/me` 成功） | 待关注总数（如 >0） |
| **运营** | 账户管理 | `/admin-v2/accounts` | `account:account:read`（无则隐藏） | — |
| | 本金池 | `/admin-v2/capital` | `account:account:read`（写 `account:account:write`） | — |
| | 比赛管理 | `/admin-v2/contests` | `contest:contest:read` | 待审批报名数 |
| | 排行榜 | `/admin-v2/leaderboard` | 登录即可（后端路由未挂 `require_admin`） | — |
| | 用户管理 | `/admin-v2/users` | `identity:user:read`（写 `identity:user:write`） | — |
| **Agent** | Agent 管理 | `/admin-v2/agents` | `agent:agent:read` | — |
| | 策略管理 | `/admin-v2/strategy` | 登录即可（后端路由未挂 `require_admin`） | — |
| | Agent 任务 | `/admin-v2/agent-tasks` | `agent:agent:read` | — |
| **平台** | 配置中心 | `/admin-v2/config` | `config:param:read` | — |
| | 风控与运维 | `/admin-v2/risk` | `risk:param:write`（熔断/急停写 `risk:killswitch:write`；无 `risk:*:read`） | 未解除熔断/紧急停止数 |
| | 数据接口 | `/admin-v2/datasources` | `datasource:endpoint:read` | — |
| | 数据健康 | `/admin-v2/data-health` | `config:param:read`（写/修复 `config:param:write`） | warn+fail 数 |
| | 任务管理 | `/admin-v2/tasks` | `task:job:read`（run `task:job:run` / pause `task:job:pause`） | 失败任务数 |
| **消息与事件** | 事件管理 | `/admin-v2/events` | `event:stream:read`（重放 `event:stream:replay` / 死信 `event:dlq:write`） | 死信数 |
| | 通知通道 | `/admin-v2/notifications` | `notification:notification:read`（写/测试 `notification:notification:write`） | — |
| | 渠道连接 | `/admin-v2/channels` | `notification:notification:read`（写 `notification:notification:write` / 平台凭据 `notification:*`） | — |
| **治理** | 审计日志 | `/admin-v2/audit` | `audit:log:read` | — |
| | 管理员账号 | `/admin-v2/admins` | `*`（`require_admin("*")`，仅 super_admin） | — |

> 权限点名以 `backend` 现有 `require_admin("…")` 为准。**T0.1 已从后端路由逐条抄出 33 条**（31 个具体码 + `notification:*` + `*`），快照在 `admin-v2/api/permissions.ts`（每条注明 `backend/...:行号`），`__tests__/routes-contract.test.ts` 校验路由权限均属于该集合。上表路由级权限已按 T0.1 校正；页内按钮级权限随各页 PR 补齐。
> 徽标轮询复用 `GET /admin/overview`（10s），不新增接口；无权限取不到的计数不显示，不显示 0 假装。

导航形态对齐开源调研（[research](admin-console-redesign-research.md) §4）：`routes.tsx` 元数据 → 派生侧栏（分组 + 图标 + 徽标 + 权限过滤）、面包屑、命令面板、`document.title`。

### 2.2 运维逻辑（跨页动线）

```
运行总览 ─┬─ 待审批报名 → 比赛管理?contest=<id>
          ├─ 未解除熔断 → 风控与运维#circuit-breakers
          ├─ 死信/积压   → 事件管理?tab=dlq
          ├─ 失败任务    → 任务管理?tab=runs&task=<slug>
          └─ 数据异常    → 数据健康?section=anomalies
事件管理 ── 订阅/投递 → Agent 管理 /admin-v2/agents/:id?tab=channels
渠道连接 ── 会话绑定「去配置」 → /admin-v2/agents/:id?tab=channels（v2 内链，不硬编码旧路径）
配置中心/风控/任务/管理员 ── 行操作「查看审计」 → /admin-v2/audit?action=<点>
数据健康 ── 修复后「查看审计」 → /admin-v2/audit?action=data_health:*
```

- 所有跨页跳转由 `admin-v2/routes.tsx` 的 `v2Path(name, params, query)` 生成，禁止散落字符串路径。
- **可深链的状态进 URL search params**：筛选、分页?（分页 `page` 进 URL）、当前 Tab、选中对象。旧页 Contests 选中赛事进 `/admin-v2/contests/:contestId`（列表在左、详情在右，窄屏详情整页）；Config 分组进 `?group=`；Agents tab 进 `?tab=`；Events tab 进 `?tab=`；Datasources 详情进 `?endpoint=<id>`（或 Sheet 打开时同步 URL）。刷新/返回/分享都保留。
- 每个列表页的筛选对象有统一序列化：`useUrlListState({ page, keyword, filters… })`，内部 `useSearchParams`；变更任何筛选 **重置 `page=1`**；请求 query key 用规范化后的对象，旧参数返回不会覆盖新筛选。

### 2.3 路由清单（v2）

与旧路由 1:1（仅前缀 `/admin-v2`），另外把旧页内部 state 的对象显式成路由：

| v2 路由 | 页面 | 备注 |
|---|---|---|
| `/admin-v2/login` | `LoginPage` | 同 `/admin/auth/login`；`?next=` 回跳 |
| `/admin-v2` | `OverviewPage` | |
| `/admin-v2/accounts` | `AccountsPage` | 明细抽屉保留（账号持仓/委托/成交/条件单/流水） |
| `/admin-v2/capital` | `CapitalPage` | |
| `/admin-v2/contests`、`/admin-v2/contests/:contestId` | `ContestsPage` | 选中赛事进 URL |
| `/admin-v2/leaderboard` | `LeaderboardPage` | |
| `/admin-v2/users` | `UsersPage` | |
| `/admin-v2/agents`、`/admin-v2/agents/:agentId` | `AgentsPage`、`AgentDetailPage` | 详情 `?tab=` 15 个 tab 分组见 §5.4 |
| `/admin-v2/agents/:agentId/context/:sessionKey` | `ContextSessionPage` | |
| `/admin-v2/agents/:agentId/memory/topic/:slug` | `AgentMemoryTopicPage` 的 v2 包装 | **共用页**，v2 只包壳不改共用文件（见 §7.4） |
| `/admin-v2/config` | `ConfigPage` | `?group=` |
| `/admin-v2/risk` | `RiskPage` | 锚点 `#kill-switch` `#circuit-breakers` `#quotas` `#selftest` `#anomaly` |
| `/admin-v2/datasources` | `DatasourcesPage` | 端点详情抽屉 URL 同步 |
| `/admin-v2/data-health` | `DataHealthPage` | |
| `/admin-v2/strategy` | `StrategyPage` | `?tab=roles|playbooks` |
| `/admin-v2/events` | `EventsPage` | `?tab=events|dlq|subscriptions` |
| `/admin-v2/channels` | `ChannelsPage` | `?tab=bindings|identities|deliveries` |
| `/admin-v2/notifications` | `NotificationsPage` | |
| `/admin-v2/tasks` | `TasksPage` | `?tab=tasks|runs` |
| `/admin-v2/agent-tasks` | `AgentTasksPage` | |
| `/admin-v2/audit` | `AuditPage` | `?action=&from=&to=&page=` |
| `/admin-v2/admins` | `AdminsPage` | |
| `/admin-v2/403` | `ForbiddenPage` | 权限不足专用，**不再跳登录** |
| `/admin-v2/*` | 未知 → 404 页或 `Navigate` 总览 | 旧 `Navigate /admin` 保留语义即可 |

> T0.1 的 `routes.tsx` 建 24 条路由元数据（上表除 `/admin-v2/*` 兜底外的 24 条）；`/admin-v2/contests/:contestId` 作为 `contests` 的 `detailPath` 承载（`v2Path("contests", { contestId })`），不单列元数据；`/admin-v2/*` 由壳路由兜底，不进元数据。

**旧→新映射**：由 `admin-v2/routes.tsx` 单表声明；最终切换时 `App.tsx` 把 `/admin/*` 指向 v2 路由表（前缀替换），旧 `/admin/...` URL 结构不变（除 `/admin/contests/:id`、`contests/new` 这类旧文档有而代码没有的，保持旧行为：无独立路由）。

## 3. 布局壳（AdminShell）

```
┌───────────────┬──────────────────────────────────────────────────────────────┐
│ Sidebar w-60  │ Topbar h-14 sticky top-0 z-30 backdrop-blur border-b         │
│ (md+ 展开/折叠)│  ☰ | 运营 › 比赛管理 › 春季赛      [⌘K 搜索…] [☾] [角色 · 用户 ▾] │
│ 分组标题 11px  ├──────────────────────────────────────────────────────────────┤
│ 项 h-9 图标+字 │ <main class="mx-auto w-full max-w-[1440px] px-6 py-6">       │
│ 徽标数         │   PageHeader（h1 + 一句话用途 + badges + LastUpdated + 操作）   │
│               │   PageTabs / FilterBar / 内容（DataTable / 卡片区）             │
│ 底部：返回交易台│ </main>                                                      │
└───────────────┴──────────────────────────────────────────────────────────────┘
```

- **断点**（Tailwind 默认口径）：`lg ≥1024` 侧栏展开 `w-60`（240px），可折叠到 `w-14` 只显图标（`localStorage["admin-v2:sidebar"]`，非 cookie，应用无 SSR）；`md 768–1023` 侧栏默认折叠为图标列，可点开为浮层；`<768` 侧栏收进 `Sheet`（左滑抽屉），顶栏左为菜单按钮。**桌面 1280 优先**，1024 可用，375 不破版。
- **Topbar**：左 =（移动端菜单按钮）+ 面包屑（组名 › 页名 › 对象名，最后一项为当前页不可点；对象名由页面通过 `useBreadcrumbTail` 设置）；右 = `⌘K` 搜索按钮（显示快捷键提示，`Ctrl+K`/`⌘K` 均可）、主题切换（light/dark，`localStorage["admin-v2:theme"]`，写 `document.documentElement.classList.toggle("dark")`——与现有 `darkMode: 'class'` 一致）、用户下拉（显示名、`@username`、角色 Badge、修改密码、退出登录）。
- **滚动**：Topbar `sticky`；滚动后加 `border-b` + 轻阴影，不改变高度（避免布局跳动）。Sidebar 独立滚动。
- **主区**：`max-w-[1440px] px-6 py-6`（`<md` `px-4 py-4`），区块间距 `space-y-6`；两栏网格 `gap-4/6`；不出现横向页面滚动（宽表在 Card 内 `overflow-x-auto`，`<md` 走卡片降级）。
- **SkipToMain**：首个可聚焦链接「跳到主要内容」，指向 `#admin-v2-main`。
- **页面级 ErrorBoundary**：`AdminShell` 内 `<ErrorBoundary resetKeys={[location.pathname, location.search]}>` 包 `Outlet`；fallback 为 `RouteErrorPage`（标题「这个页面出错了」+ 错误摘要 + 「重试」=`window.location.reload` + 「回运行总览」），不显示堆栈/内部路径；侧栏/顶栏仍可点，单页异常不白屏。开发期 `console.error` 保留。
- **登录页 `/admin-v2/login`**：独立无壳居中卡（最大 `w-[400px]`），`h1`「管理后台」，用户名/密码/显示密码切换/登录按钮（pending 禁用）；失败 `Alert role="alert"` 用 `adminErrorMessage`；429 显示「尝试次数过多，请在 N 秒后重试」（解析 `Retry-After`，倒计时结束允许再提交）；`?next=` 只接受以 `/admin-v2` 或 `/admin` 开头且不以 `//` 开头的站内路径，否则回 `/admin-v2`；改密完成回登录页提示 `?changed=1`。
- **403/404/500(路由错误)/断网**：统一 `StatePage`（图标 + 标题 + 一句原因 + 主操作）。403 显示「当前管理员没有访问这个页面的权限」+ 所需权限点（若有）+「回运行总览」+「重新登录为其它账号」；**不显示任何业务数据**。

## 4. 视觉与组件体系

### 4.1 设计 token（复用现有，不新增全局 CSS 变量）

- 颜色：`background/foreground/card/popover/muted/muted-foreground/border/input/ring/primary/destructive`（`src/index.css` 已有）；admin 中性色，**不用行情涨跌色**。状态色只收进 `StatusBadge` 一个组件（绿=成功/正常、琥珀=警告/暂停/偏差、红=危险/失败、蓝=进行中/信息、灰=停用/归档/未知），不在页面里散写颜色类。
- 字体：系统字体栈；`tabular-nums` 用于所有数字（金额、计数、时间、百分比）；金额右对齐；时间统一走 `lib/time.ts` 的格式化助手（`docs/standards/time.md`），列表列宽固定、不换行。
- 圆角/边框：沿用现有 `Card`（`rounded-lg border`）；**禁止页面自造卡片**（不用 `<div className="rounded border">`）。
- 间距节奏：**4/8px**。页面 `space-y-6`；Card header `p-5 pb-0` / content `p-5 pt-4`；表格 cell `px-3 py-2.5`，表头 `h-9 text-xs text-muted-foreground`；筛选栏 `gap-2`；表单字段 `space-y-1.5`，字段之间 `space-y-4`；按钮组 `gap-2`。
- 字号层级（上限 4 级）：页面标题 `text-xl font-semibold tracking-tight`；区块标题 `text-sm font-semibold`；正文/表格 `text-sm`；元信息/表头 `text-xs text-muted-foreground`。大数字 KPI `text-2xl font-semibold tabular-nums`。**删掉** `text-[10px]` 类碎片字号。
- 文案纪律（`frontend/CLAUDE.md` §0）：不加说明性小字；`PageHeader` 的 `purpose` 只写「这页管什么/口径是什么」一句；不写「下面是…列表」；空态一句话 + 一个按钮；危险确认写清失去什么。
- 禁用：`disabled` 的按钮必须能解释原因（`Tooltip` 或行内 `text-xs text-muted-foreground`），不用裸 `title`。

### 4.2 组件清单（`frontend/src/admin-v2/ui/`，页面只准用这些 + `@/components/ui` 原语）

| 组件 | 职责与关键 API | 规则 |
|---|---|---|
| `AdminShell` | 侧栏 + 顶栏 + 主区 + SkipToMain + ErrorBoundary + CommandMenu + 全局 toast `Toaster` | 全站唯一壳 |
| `PageHeader` (v2) | `{ title, purpose?, badges?, actions?, tabs? }`，内置 `LastUpdated` 插槽 | **最多 1 个主按钮**（`default`），其余 `outline/ghost` 放 Secondary 菜单；标题与 `document.title` 同源 |
| `PageTabs` | URL 驱动的 Tabs（`value` 来自 `?tab=`，变更 `setSearchParams`） | 不保留组件 state 的 tab |
| `FilterBar` | 左侧：`SearchInput` + 2–3 个可见 Facet（`MultiSelectFacet` / `OptionPicker` / 时间范围）；「更多筛选」Popover 收纳其余；右侧：`重置`（有筛选才显示）+ 刷新按钮 | 筛选值全部进 URL；任何变更重置 `page=1`；下方不另起一行说明 |
| `DataTable<T>` | 列定义 `{ id, header, cell, align?, sortable?, hideOnMobile? }`；props：`columns, rows, rowKey, isLoading, error, isEmpty, empty, page, total, onPageChange, onRowClick?, mobileLayout?: "cards" \| "scroll", toolbar?` | 表头淡色；数字列右对齐 `tabular-nums`；行操作列固定在右（`sticky right-0`）且每行**最多 1 个可见主操作 + `⋯` 菜单**；`<md` 默认卡片降级；空/错/加载态由 `DataTable` 内建（不再每页手拼） |
| `StatusBadge` | `tone: neutral\|info\|success\|warning\|danger\|running`（`running` 带旋转点） + `children` | **所有状态徽标只用它**；页面不写 `bg-amber-100`；未知值显示原文 + `neutral` |
| `KpiCard` | `{ label, value, unit?, hint?, tone?, delta?, spark?, href? }` | 总览/健康/投递统计；`hint` 只写口径（如「近 7 日」「含已归档」）；有 `href` 时整卡可点导流 |
| `BarList` | `{ items: { label, value, href?, tone? }[] }` 横向条 + 值 | 代替「按类型/按级别」表格，用于 Top N；>8 项折叠「查看全部」 |
| `ProgressMeter` | `{ value, max, label }` | 完整性基线（85% 标线） |
| `KeyValueList` | `{ items: { label, value, mono? }[] }` 两列对齐 | 详情摘要、配置固定规则；不写「字段：值」堆叠 |
| `DetailSheet` | 基于 `Sheet`：`{ open, onOpenChange, title, description?, width?: "md"\|"lg", footer?, children }`；内部 `DetailSheet.Body/Section` | 轻量详情/单对象查看；「复杂编辑不进 Dialog」的落点 |
| `FormSheet` | 基于 `Sheet` 的编辑容器：`{ title, submitLabel, isPending, error?, onSubmit, onCancel, dirty }`；内部 `Field` | **≥3 字段的编辑/创建一律用它**；`dirty` 时关窗二次确认；`error` 固定在底部 footer 上方 `role="alert"` |
| `FormDialog` | 同 `FormSheet` 语义但 `Dialog`，只用于 ≤2 字段的单步表单 | 不塞表格 |
| `ConfirmDialog` | `{ open, onOpenChange, title, impact, confirmLabel, tone?: "danger"\|"default", requireText?, requireReason?, reasonLabel?, isPending, error?, onConfirm }` | 危险操作统一红色按钮；`impact` 写清「保留什么/失去什么」；`requireText` 用于删除账户/用户/管理员/丢弃死信；`requireReason` 用于取消赛事/解除熔断/清退类（原现状必填的保持必填）；提交中禁用；`error`（如 409/403）保留弹窗并显示 |
| `Field` | `{ label, htmlFor, required?, hint?, error?, children }`；自动 `aria-invalid`/`aria-describedby`，`error` 渲染 `p role="alert" text-xs text-destructive` | 标签 + 输入 + 帮助/错误三段；错误在字段下方、弹窗底部汇总一份 |
| `StateView` | `EmptyState / ErrorState / TableSkeleton / CardSkeleton / UpdatingNotice / InvalidFilterState` 的 v2 版（**复制到 v2，不改用户端 `components/market/data-state.tsx`**）；`ErrorState` 支持 `requestId?` | 有 `request_id` 时显示「请求 ID：…」（便于查日志） |
| `AsyncContent` | `{ query, empty?, skeleton?, children, staleWhileRefresh? }`：统一 加载→骨架 / 无数据错误→`ErrorState`（重试）/ 有旧数据错误→inline `UpdatingNotice`+旧数据 / 空→`EmptyState` / 403→`ForbiddenInline` | 页面不再各写四态分支 |
| `LastUpdated` | `{ dataUpdatedAt, isFetching, onRefresh, intervalMs? }`：显示「更新于 HH:mm:ss」+ 过期徽标（超过 2× 间隔变 warning）+ 刷新按钮（`aria-label="刷新"`） | 所有实时页放 `PageHeader` 右侧；「更新于」用 `time` 元素 + `dateTime` |
| `useLiveQuery` | `useQuery({ ...opts, refetchInterval })` + 统一 `refetchOnWindowFocus: true` + 返回 `{ lastUpdatedAt, isStale }` | 实时页必须用；间隔表见 §5.2 |
| `AuditTrail` | `{ entries: { at, actor, action, summary, href? }[] }` 垂直时间线 | 详情页「最近变更」、事件/配置历史共用 |
| `CommandMenu` | `⌘K`：分组（页面跳转/当前页操作/全局动作如切换主题）；`cmdk` 已装；输入匹配标题、分组、权限点中文标签；选中 `navigate` | 只列当前管理员有权限的项 |
| `useUrlListState` | `{ page, setPage, keyword, setKeyword, filters, setFilter, reset }` 全部落 `useSearchParams`（默认值不写进 URL） | 列表页统一；切换时重置 `page=1` |
| `useAdminMutation` | 包 `useMutation`：`mutationFn` + `successToast` + `invalidates: (vars|result) => QueryKey[]` + `onConflict?`（409 保留输入并提示） | 禁止在 `onSuccess` 里手写 `invalidateQueries` 列表散落（统一在 `invalidate.ts` 映射） |

**不变量**：页面里不出现 `Dialog`/`Sheet`/`Table`/`Badge` 的直接样式拼装；页面不写 `bg-`/`text-[#` 色值；页面不写 `max-w-*` 容器（由 `AdminShell` 决定）；不出现 `title="…"` 当唯一解释（用 `Tooltip` 或可见文本）。

## 5. 交互与数据一致性

### 5.1 页面六态契约（每页交付必须逐项过）

| 态 | 表现 | 规则 |
|---|---|---|
| 加载（首屏） | 骨架保持最终布局（表 = `TableSkeleton rows=8`；卡 = `CardSkeleton`；详情 = 字段骨架） | 不整页 spinner、不跳布局；`PageHeader` 标题立即显示 |
| 刷新中 | 保留旧数据 + `LastUpdated` 的 `isFetching` 旋转 + 顶部 `UpdatingNotice`（仅表内细条） | 不清空、不闪回骨架 |
| 空 | `EmptyState`：一句原因 + 下一步按钮（若有） | 区分「真没有」「筛选后排空」（后者带「清除筛选」） |
| 错 | 无数据：`ErrorState`（`adminErrorMessage` + request_id + 重试按钮）；有旧数据：inline 横幅 + 旧数据继续可见标「非最新」 | 不把失败画成 0/空 |
| 无权限 | 整页 403 `StatePage`；区块级 `ForbiddenInline`（一句「没有 X 权限」）；按钮级隐藏或 disabled + 原因 | 403 **不登出、不跳登录**；API 返回 403 时页面进入 403 态而不是 toast 后留空白 |
| 禁用/冲突 | 提交中按钮禁用 + 文案「保存中…」；409 保留输入并就地说明「已被他人修改，请刷新后重试」+「查看最新」 | 禁止重复提交；表单 dirty 时关窗/路由离开需 `ConfirmDialog`（`beforeunload` 兜底） |

**所有 `catch` 出口统一 `adminErrorMessage`**；禁止在页面渲染裸 `error.message`；后端业务文案（「用户名已存在」）原样展示。

### 5.2 数据获取、query key 与刷新

- **query key 工厂**（`admin-v2/api/query-keys.ts`）：
  ```ts
  const ROOT = "admin-v2";
  export const qk = {
    overview: () => [ROOT, "overview"] as const,
    accounts: { list: (f: AccountsFilter) => [ROOT, "accounts", "list", f] as const, ... },
    agents: { list: (f) => [ROOT, "agents", "list", f] as const, detail: (id) => [ROOT, "agents", "detail", id] as const,
              tab: (id, tab, p?) => [ROOT, "agents", "detail", id, tab, p ?? null] as const },
    // 每 resource 一个命名空间；filter 对象先规范化（去空、排序键）
  };
  ```
  `adminMe` 复用 `lib/admin-api.ts` 的 `adminMeQueryOptions`（同一登录态，不重复请求）。
- **失效映射**（`admin-v2/api/invalidate.ts`，集中一张表，测试断言每个 mutation 都有条目）：
  - 账户类 mutation → `accounts.*` + `agents.detail(id)`（绑/解绑）+ `overview`(延迟/下一次轮询即可，不强制)
  - 赛事类 → `contests.*` + `leaderboard.*` + `accounts.list`（规则/账户状态衍生）
  - Agent 配置/权限/凭据 → `agents.detail(id)` 对应 tab + `agents.list` + `audit.*`
  - 配置/风控/数据源/任务/管理员 → 对应 resource + `audit.*` + `overview`
  - 事件重放/DLQ → `events.*` + `dlq` + `subscriptions` + `audit.*`
- **刷新策略**：

| 页面 | 间隔（保持/校正现状） | 机制 |
|---|---|---|
| 运行总览 | 10s（`overview` 单一聚合 query 替代现状 6 个） | `refetchInterval` + `useLiveQuery`；`LastUpdated` |
| 数据接口 / 路由卡 | 30s（现状 30s） | 同上 |
| 任务管理 | 15s / 历史 30s（现状同） | 同上 |
| 比赛管理 | 30s（现状同） | 同上 |
| 数据健康、风控熔断、通知、事件死信 | 15–30s（新增，均走已有接口） | 同上 |
| 其它（账户/用户/审计/配置/策略/管理员） | 不做轮询；聚焦刷新 `refetchOnWindowFocus: true` + 手动刷新 | 变更后失效立即取新 |

- **轮询不打断编辑**：表单打开时暂停轮询（`refetchInterval: open ? false : interval`），避免编辑中的默认值被覆盖。
- **`placeholderData`**：筛选变化时**不**保留旧筛选的结果（防「旧参数回写新页面」）；仅同筛选的下一页可保留并显示 `UpdatingNotice`。
- **`LastUpdated`** 用 `dataUpdatedAt`；超过 2× 间隔显示「数据可能已过期」warning 徽标。
- **不引入 WebSocket/SSE** 给 v2 运维页（现状后端无 admin 实时流；轮询足够，事件驱动非必须；如未来有再替换 `useLiveQuery` 内部实现）。

### 5.3 表单、确认与危险操作

- 字段顺序：主字段 → 关联字段 → 危险/高级（渐进展开，用 `Accordion`/`<details>` 等价块或「高级选项」按钮，不默认铺开）。
- 校验时机：失焦 + 提交；提交失败保留输入；错误在字段下 + footer 汇总；`aria-invalid` + `aria-describedby`；密码类字段 `type="password"` + 显示切换 + `autoComplete` 正确（`new-password`/`current-password`），**修掉现状 Users 新建密码明文输入（`AdminUsersPage.tsx:296-305`）**。
- 一次性凭据（用户新建/重置密码、管理员重置密码）：仅在 `FormDialog`/结果 `Dialog` 内展示 + 复制按钮 + 明确「关闭后不再显示」；用组件 `useState` 持有，不进 URL、不进 query cache、不写日志；关闭即清空。
- **确认分级**：
  - 不可逆删除（账户/用户/管理员/丢弃死信）：`ConfirmDialog tone="danger" requireText`（输入对象名）+ `impact` 写清失去什么与保留什么；
  - 有副作用但可恢复（停用/归档/归档账户恢复/暂停任务/置位紧急停止）：`ConfirmDialog tone="danger" requireReason`（原因必填，与原 Risk 现状一致）；
  - 轻量且可撤销（编辑规则、改名、绑定）：不需要确认，直接提交 + 成功 toast + 失效刷新。
- 409 冲突：表单不关闭、输入保留，footer 显示冲突说明 + 「重新加载最新值」按钮（点了才覆盖表单）；乐观锁字段（配置 `expected_updated_at`）原样支持。
- 操作按钮 pending 文案：`保存中…`/`提交中…`/`删除中…`；`isPending` 禁用。

### 5.4 重点页面交互决策（只记录与现状不同的）

- **运行总览**：1 个聚合 query（仍调现有 6 个接口，用 `useQueries` 合并在一个 `AsyncContent` 下按卡降级，避免相互拖垮——卡片独立 error 可重试）；KPI 可点跳到对应页；「需要关注」用 `BarList`/行列表，每行一个直达链接。
- **比赛管理**：左右分栏保留，左侧列表项 = `Link` 到 `/admin-v2/contests/:contestId`（可刷新/分享）；详情内 6 个 Dialog 收敛为：新建/编辑 → `FormSheet`；取消/结算/拒绝报名 → `ConfirmDialog`；提示词模板 → `DetailSheet`（只读/编辑）；公告卡保留在详情主列。
- **Agent 详情 15 个 tab 分组**：`PageTabs` 一级 6 组（概览｜配置：风控·工具·规则·自主活动｜资产：订阅·产出·承诺｜消息：渠道｜凭据与账单：凭据·运行账·成本·上下文·记忆｜审计），组内二级 Tab 或同页分段；`?tab=<leaf>` 保持旧值兼容（`?tab=channels` 等直达仍有效）。具体分组在 Agent 页迁移任务中定稿并写进 parity 表。
- **配置中心**：分组进 `?group=`；编辑 → `FormSheet`（长值/JSON 用 textarea，等宽字体）；历史 → `DetailSheet` 底部时间线 `AuditTrail` + 回滚走 `ConfirmDialog`（写清回滚到哪个值）。
- **风控**：紧急停止/解除 → `ConfirmDialog requireReason`；解除熔断 → `ConfirmDialog requireReason`（placeholder「核查结论」）；配额编辑 → 就地网格 + 「保存」+ dirty 提示 + 每项显示「默认值/当前值」；卡头锚点可深链。
- **数据接口**：编辑参数 → `FormSheet`（不再串行 4 Dialog）；提交由 `ConfirmDialog` 汇总变更 diff（参数名：旧值 → 新值）确认；结果在 Sheet 内结果区展示（成功/失败 + request_id + 审计链接）；详情 Sheet 与 URL `?endpoint=` 同步。
- **事件管理**：`PageTabs` 事件/死信/订阅；首屏只放搜索 + 2 个筛选，「更多筛选」Popover 收纳 trace_id/dedupe_key/时间；事件详情 `DetailSheet` 内用分段（摘要/投递明细/原始 JSON）避免超长；死信丢弃 `requireReason`（保留必填）；手动发事件独立按钮 → `FormSheet` + 发布前确认（预览 JSON）。
- **审计日志**：筛选补到 action（带候选下拉）+ 起止时间 + 分页进 URL；行展开保留；trace → `DetailSheet`；导出走确认（行数/格式/上限 5 万）并显示进行中；其它页「查看审计」带 `?action=` 直达。
- **管理员/用户**：行操作收进 `⋯` 菜单（编辑为主操作，重置密码/强制下线/删除进菜单，删除 `destructive`）；错误出现在触发弹窗内，不再表格下方；禁用原因用 `Tooltip`/说明。

## 6. 安全与权限（服务端为唯一强制边界）

1. **同一登录态**：Cookie `admin_session`（`Path=/api/v1`，httpOnly；item 618 从 `/api/v1/admin` 放宽以覆盖 `/api/v1/strategy/*`）由现有 `/api/v1/admin/auth/*` 签发，`/admin` 与 `/admin-v2` 共用；`RequireAdminV2` 复用 `adminMeQueryOptions`，不新造认证。
2. **路由守卫**：
   - `401` → `Navigate /admin-v2/login?next=<encodeURIComponent(pathname + search)>`（**保留 query**）；
   - `403`（`/admin/me` 被拒）→ 403 页；已登录但当前路由 `permission` 不在 `principal.permissions` → 403 页（带所需权限点），**不跳登录**；
   - 其它错误（5xx/断网）→ 连接失败 `StatePage` + 重试/重新登录；
   - `must_change_password` → 强制改密（同现状语义：新密码 ≥12，成功清缓存回登录页）。
3. 前端权限只做**呈现收敛**（隐藏无权限导航/按钮、打开无权限路由显示 403）；后端每个端点仍自行 `require_admin`。页面不因前端 403 而假设数据安全，也不因前端隐藏而省略后端校验。
4. **敏感数据**：API key 只显示掩码；一次性凭据/临时密码只在当次弹窗内存；不 `console.log` 请求体/响应；不进 URL / localStorage / query key；导出文件走浏览器下载，不落第三方。
5. 无 `dangerouslySetInnerHTML`；Markdown 仍走 `components/ui/markdown`；用户可控文本由 React 转义。
6. `X-Admin-Request: 1`、`credentials: "include"` 保持；CSRF 依赖现有 SameSite=Strict。
7. 所有写操作由后端记审计（现状已具备）；v2 在成功 toast 的「查看审计」与详情页 `AuditTrail` 里暴露入口，不新增写审计的客户端逻辑。

## 7. 工程分层

### 7.1 目录（`frontend/src/admin-v2/`）

```
admin-v2/
  App.tsx                 # exports AdminV2App（仅 v2 内部被 App.tsx 动态 import 一处挂载）
  routes.tsx              # ADMIN_ROUTES 元数据（唯一事实源：path/name/group/icon/permission/badge/detailPath/parent/implemented）
  page-registry.ts        # 路由名 → 页面动态 import 表（T0.1 空表；每页 PR 加一行）
  paths.ts                # v2Path(name, params?, query?) / v2PathParamNames
  shell/                  # AdminShell / AdminSidebar / AdminTopbar / Breadcrumbs / CommandMenu / UserMenu /
                          # RequireAdminV2 / ForcePasswordChange / ThemeToggle
  ui/                     # §4.2 组件；不含业务语义
  api/
    query-keys.ts  invalidate.ts  use-admin-mutation.ts  use-live-query.ts  use-url-list-state.ts
    permissions.ts        # can(principal, permission) 薄封装，复用 @/lib/admin-permissions
    (数据函数复用 @/lib/admin-api；新端点只允许在 @/lib/admin-api 追加导出)
  pages/
    login/ overview/ accounts/ capital/ contests/ leaderboard/ users/
    agents/ (AgentsPage, AgentDetailPage, tabs/*)
    config/ risk/ datasources/ data-health/ strategy/ events/ channels/
    notifications/ tasks/ agent-tasks/ audit/ admins/ errors/
  __tests__/              # 渲染/元数据/契约测试（.ts，node --test）
```

**隔离规则（可脚本校验）**
- `admin-v2/**` 只能 import：`@/components/ui/*`、`@/lib/*`（不得 import `@/pages/admin/*`、`@/components/admin/*`、`@/components/market/*`、`@/components/layout/*`）。
- `pages/admin/**`、`components/admin/**`、`pages/AgentMemoryTopicPage.tsx` **不得在中间阶段 import `admin-v2/**`**（唯一例外：最终切换 PR 在 `App.tsx` 挂载，以及 `pages/AgentMemoryTopicPage.tsx` 的 v2 包装在切换 PR 里加，且必须显式 `isAdminV2` 分流）。
- `admin-v2` 不新增全局 CSS 文件；若必须，选择器全部限定在 `.admin-v2-root` 下（计划里不预期需要）。
- 现有共享文件改动允许清单：`App.tsx`（挂 `/admin-v2/*`）、`lib/admin-api.ts`（只追加导出）、`docs/*`。其它共享文件只读。

### 7.2 路由元数据 schema（`routes.tsx`）

```ts
export interface AdminRouteMeta {
  name: AdminRouteName;              // 唯一 key，v2Path 用它
  path: string;                      // 相对 /admin-v2；overview 为空串 `/admin-v2`
  detailPath?: string;               // 同页详情路径模板（如 contests 的 `contests/:contestId`），计入唯一性与 v2Path
  group: AdminGroupId;               // overview|operations|agents|platform|messaging|governance
  label: string;                     // 侧栏/面包屑/命令面板用
  icon?: LucideIcon;                 // 仅侧栏项
  permission?: string;               // 路由级权限点；缺省=登录即可
  badge?: "pendingEntries" | "breakers" | "dataHealth" | "failedTasks" | "dlq";
  element: () => Promise<AdminPageModule>; // 经 page-registry 的 loadAdminPage(name) 懒加载
  hidden?: boolean;                  // 不进侧栏（详情、子页、错误页）
  parent?: AdminRouteName;           // 面包屑父级（详情页挂列表页）
  live?: number;                     // 期望轮询间隔 ms（供 LastUpdated 判过期）
  implemented: boolean;              // T0.1 全 false；页面 PR 只把本行改为 true
}
```

派生：`ADMIN_PLANNED_NAV_GROUPS`（规划 19 侧栏项按 6 组，不按 `implemented` 过滤，供设计与测试对照）、`ADMIN_NAV_GROUPS`（运行期侧栏：只含 `implemented && !hidden && icon`；T0.1 为空）、`adminNavGroupsFor(principal)`（再按 `can()` 过滤权限）、`ADMIN_BREADCRUMBS[name]`（沿 `parent` 上溯）、`ADMIN_COMMANDS`（只含已实现非 hidden）、`findAdminRouteByName`。`page-registry.ts` 未注册时 `loadAdminPage` 抛 `admin-v2 页面尚未注册：<name>`。**测试**（`__tests__/routes-contract.test.ts`）：24 条元数据；24 条 path + 1 条 `detailPath` 唯一；`v2Path` 还原每个 path/detailPath（含参数编码、query、缺参报错）；每个 `permission` ∈ 后端权限点快照（33 条，注 `文件:行号`）；19 个规划侧栏项归 6 组（1/5/3/5/3/2）；无 `implemented` 项不进 `ADMIN_NAV_GROUPS`/`ADMIN_COMMANDS`。

### 7.3 旧 `/admin` 切换与清理（最后一个独立 PR）

1. 全量 parity 验收通过后，改 `App.tsx`：`/admin/*` 指向 `AdminV2App` 的路由（前缀 `/admin` 实例化同一路由表）；旧 `pages/admin/*`、`components/admin/*` 不再挂载但仍保留在仓库一个版本周期（可 revert）。
2. 切后校验：旧 URL（含书签 `/admin/contests`、`/admin/agents/:id?tab=channels`、`/admin/login`）全部落到 v2 对应页；`/admin/403` 可达。
3. 独立清理 PR：删旧目录、`lib/admin-contest-*` 等仅旧页用的模块、旧导航、旧测试（对应断言迁到 v2 测试保留语义），删 `admin-console.md` §六的旧实现约定并改写为 v2；`check_docs.py` 无 error。
4. 回退：切换 PR 单独 revert 即可恢复旧 admin；清理 PR 在切换稳定后另行合并。

### 7.4 共用组件边界

- `components/ui/*`：原语，v2 直接复用，不改。
- `components/layout/page-header.tsx`、`components/market/data-state.tsx`、`components/layout/global-search.tsx`：用户端共用，**v2 不复用**（避免为 admin 改用户端组件），在 `admin-v2/ui/` 重新实现 v2 版本。
- `pages/AgentMemoryTopicPage.tsx`：与用户端共用。v2 在 `/admin-v2/agents/:agentId/memory/topic/:slug` 先以**独立路由包壳**（v2 顶栏 + `PageHeader` + 返回 Agent 详情 + 渲染该共用组件）承接；该页自身内部样式不在 v2 迁移任务里重写（记为已知差异）；切换 PR 时 `App.tsx` 用户路由不动，admin 命中同一组件。

### 7.5 测试与浏览器验证

- **单元/渲染测试**（`node --test "src/**/*.test.ts"`，沿用现状 `registerHooks` + `renderToStaticMarkup` + 假 query 模块）：
  1. 路由元数据契约：权限点存在性、唯一性、侧栏 19 项、面包屑、`v2Path`。
  2. 守卫语义：401 带 `next`（含 search）；403 进 403 页不跳登录；`must_change_password` 拦截；`next` 非法值（`//evil`、外站）被拒。
  3. 六态渲染矩阵：`AsyncContent`/`DataTable` 在 loading/error(含 request_id)/empty/403/stale-refresh 下的关键文案与 `role="alert"`；`adminErrorMessage` 的 401/403/404/5xx/断网。
  4. 权限过滤：`viewer`/`analyst`/`operator`/`super_admin` 四种权限集合下侧栏可见项与按钮 `disabled/隐藏`。
  5. 危险操作：ConfirmDialog `requireText`/`requireReason` 未满足时主按钮禁用；提交中禁用；错误保留弹窗。
  6. URL 状态：`useUrlListState` 序列化/反序列化/变更重置 `page=1`；非法/旧参数不污染请求 key。
  7. 失效映射：每个 mutation 的 invalidates 非空且覆盖声明的 resource 前缀。
  8. 页面级 parity 冒烟：每迁完一页加一个该页关键文案/按钮/筛选/空错态的渲染断言（对应 `admin-mutation-feedback.test.ts` 的语义词迁到 v2 测试，原文案不改）。
  9. 隔离门禁：脚本（测试或 `scripts` 下 node 脚本）扫描 import 图，断言 v2 未 import 禁入目录；`App.tsx` 在切换前只挂 `/admin-v2`（T5.1 起双挂 `/admin-v2/*` 与 `/admin/*`，共用记忆页仅允许前缀常量命中）。
- **门禁**：`npm run typecheck`、`npm test`、`npm run build`、`npm run lint`（含 `lint-ui-standards`/`lint-time-usage`/`lint:card-spacing`）；文档改动 `python scripts/check_docs.py`；后端不改则不需迁移/对账门禁。
- **浏览器验收**（每个页面 PR 必做，截图随 PR 描述或 `docs/verification/` 附件）：
  - 环境：主 checkout 的 8700 后端 + `npm run dev`（worktree 无 `node_modules`，用主 checkout 的 `frontend/node_modules` 或主 checkout 启动）；用真实管理员（至少 super_admin + 一个低权限角色如 viewer/analyst）经 `/admin-v2/login` 登录（httpOnly Cookie，**凭据不写进仓库/命令日志**）。
  - 视口：**1440×900、1280×800、1024×768、375×800** 各一张；检查无横向页面滚动、侧栏折叠、表格卡片降级、长文本截断。
  - 每页走一遍：加载（模拟慢网/断网 DevTools）→ 空（筛选到无结果）→ 错（停后端/改走 403 账号）→ 成功；危险操作弹确认并 cancel 一次再 confirm；键盘 Tab 顺序 + Esc 关弹窗 + `⌘K` 打开/选择。
  - 仓库当前无 Playwright/Puppeteer 依赖；不为此新增前端依赖；截图可用本地浏览器/CDP 脚本（参照记忆中的无密码 UI 验收方式，admin 需先真实登录拿 Cookie）。若执行 worker 环境有 CDP 能力，则同脚本内设置视口。

## 8. 阶段总览（详见计划文档）

| 阶段 | 内容 | 前置 |
|---|---|---|
| S0 | 路由元数据/权限点抄录 + 壳（侧栏/顶栏/面包屑/⌘K/守卫/403/404/登录）+ 设计系统组件 + 测试脚手架 | **items 578–584 全部合并** |
| S1 | 高价值运维页：运行总览、风控与运维、事件管理、配置中心、数据健康、数据接口 | S0 合并 + 578–584 |
| S2 | 运营与 Agent 页：账户、本金池、比赛、排行榜、用户、Agent 列表+详情 tabs、策略、任务管理、Agent 任务 | S1 或 S0 后按页并行（文件不重叠） |
| S3 | 其余：通知通道、渠道连接、审计日志、管理员账号、共用记忆页包装 | S0 |
| S4 | 全量 parity 回归（矩阵逐行勾选）+ 视觉/权限/可访问性验收 | S1–S3 全完 |
| S5 | 最终切换 PR（`/admin` → v2）+ 稳定后清理 PR | S4 通过 |

每阶段拆到单 worker 可直接做的任务单元见 [admin-console-redesign-plan.md](../plan/admin-console-redesign-plan.md)。

## 9. 通用验收（每个页面迁移 PR 的 DoD）

1. 只改 `admin-v2/**`（+ 允许清单内共享文件）；`git diff --stat` 无旧页面文件改动；旧 `/admin` 在同一提交下 `typecheck`/`build` 通过。
2. 页面只用 `admin-v2/ui` + `@/components/ui`；无自造按钮/卡片/徽标/确认框/状态色；`lint` 过。
3. 六态全覆盖（加载/刷新/空/错/403/禁用/409）；错误走 `adminErrorMessage`；有 request_id 则显示。
4. parity：对应矩阵行内「能力/字段/筛选/操作/权限差异/错误路径」每一项都有对应实现或明确标注的等价交互（对照表见计划文档 §3）。
5. 权限：路由 `permission` 正确；无权限账号看 403 页、看不到导航/按钮；低权限按钮隐藏或禁用有原因。
6. URL：Tab/分组/选中对象/筛选/分页可按刷新保留（列表筛选至少保留 keyword + 状态类 facet + 分页；复杂临时弹窗可不同步）。
7. 可访问性：标题层级 `h1` 唯一；图标按钮有 `aria-label`；表单 `label` 关联；弹窗 `aria-labelledby`（Radix 自带）；错误 `role="alert"`；键盘可完成主任务。
8. 测试：该页新增渲染/契约断言通过；`npm run typecheck && npm test && npm run build && npm run lint` 全绿。
9. 浏览器截图（四视口）+ 关键交互走查记录写进 PR 描述。
10. `docs/admin-console.md` §六 v2 约定与迁移状态表（或计划文档 §2 进度表）在同一 PR 更新。
