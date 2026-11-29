---
title: 前端格式与视觉一致性审计（2026-11-26）
aliases: [Frontend Audit 2026-11-26, 前端审计]
status: draft
updated: 2026-11-26
tags: [doc/plan, domain/ui, doc/frontend]
code_anchor: [frontend/src/pages, frontend/src/components, frontend/scripts, .claude/skills/arena-ui-design/scripts]
---

# 前端格式与视觉一致性审计（2026-11-26）

> 只读审计。不改源码、不提交、不开 PR。所有 文件:行号 均在本 worktree 实读确认（worktree 分支 `BBcactus/pleco`，HEAD `2061447`）。
> 盘点范围：`frontend/src/pages/**`（**48 个 tsx**：`pages/` 26 + `pages/admin/` 22）、`frontend/src/components/**`（**96 个 tsx**，不含 `components/ui/` 的 25 个）。
> 目的：把「前端很多地方格式不统一」「视觉效果很差」拆成可逐片交付、可门禁验证的清单。

## 一、门禁当前基线（2026-11-26 实跑，Node v24.14.0）

首次跑 typecheck 前 `frontend/node_modules` 是空的，已 `npm install`（345 包）。

| # | 命令 | 扫描量 | 当前违规 | 与仓库 baseline 差 | 关键文件:行号 |
|---|---|---|---|---|---|
| 1 | `node .claude/skills/arena-ui-design/scripts/check-copy.mjs` | 261 文件 | **2** | +0（baseline 2） | `frontend/src/pages/AccountDetailPage.tsx:261`（空态 30 字）、`frontend/src/pages/admin/AdminAccountsPage.tsx:304`（window.confirm） |
| 2 | `node .claude/skills/arena-ui-design/scripts/check-page.mjs` | **48 文件（只扫 `src/pages`）** | **5** | +0（baseline 5） | raw-html：`pages/admin/AdminContestsPage.tsx:601`、`pages/ArenaPage.tsx:214`、`pages/DragonTigerPage.tsx:83`、`pages/SectorsPage.tsx:96`；swallowed-array：`pages/SubscriptionsPage.tsx:17` |
| 3 | `node scripts/lint-ui-standards.mjs` | **55 个 `<Button size="icon">`** | **0** | 0 | 46/46 → 现在 55/55 都有 `aria-label` |
| 4 | `node scripts/lint-time-usage.mjs` | 全部 tsx | **0** | 0 | 只禁 `toLocale*` 与 `.slice(11,16)`/`.slice(0,10)+时间词`；`.slice(5)`（日期取 MM-DD）**不在规则内** |
| 5 | `npm run lint` | = #3 + #4 | 通过 | — | 仓库**没有 eslint 依赖与配置**，lint 就是这两个自研脚本 |
| 6 | `npm run typecheck` | tsc -b | 通过 | — | `npm install` 之后才能跑 |
| 7 | `npm test` | 198 用例 | 198 pass / 0 fail | — | `node --test src/**/*.test.ts` |

**结论：五项门禁全绿、零新增**。但门禁覆盖面很窄——见 §1.1，本报告 §3 里的 P0 问题**没有一条**能被现有门禁发现。

### 1.1 门禁盲区（审计发现的、脚本自己声明不查的）

`check-page.mjs:10-16` 的注释自认不查：375px 破版、分页 UI、组件目录、是否重复造轮子；并把扫描范围硬编码为 `src/pages`（`check-page.mjs:74`：`pagesDir = args.scanDir === DEFAULT_SCAN_DIR ? join(args.scanDir, "pages") : args.scanDir`）。

实测后果：

| 缺口 | 事实 | 影响 |
|---|---|---|
| 只扫 `pages/` | `components/**` 里有 **25 处裸 `<button>`/`<input>`**（15 个文件：`components/charts/DepthChart.tsx:133`、`components/chat/activity-panel.tsx:365,402`、`attachments.tsx:90`、`conversation-list.tsx:71`、`create-room-dialog.tsx:137`、`identity-rail.tsx:47,108`、`input-bar.tsx:206`、`room-composer.tsx:219`、`room-thread.tsx:85,133`、`layout/global-search.tsx:147,178`、`layout/index-ticker.tsx:15`、`market/capital-lhb-card.tsx:107,131`、`leaders-card.tsx:29,54`、`limit-up-board.tsx:32,133,144`、`sector-rank-list.tsx:50,110,155`） | 门禁报 4 处，真实 29 处（4+25） |
| swallowed-array 只认 `.data?.items \|\| fact \|\| roles` | 全仓 `?? []` **202 处**；其中 **25 个文件、40 处**所在文件连一个错误信号（isError/ErrorState/.error）都没有 | 门禁报 1 处，真实 40 处 |
| 不查 `window.confirm` 之外的空态文案 | 「空态文案不带句号」是 `ui-components.md:171` 的明文规定，`check-copy.mjs` 不查；实测带句号空态 **6 处**（`components/agents/agent-dynamic.tsx:180`、`agent-feed.tsx:159,202`、`agent-history.tsx:115`、`agent-overview.tsx:163,333`） | 规定无人守 |
| 不查「新建按钮必须有 `<Plus />` 且不写 className」 | `ui-components.md:368` 自己标 ⬜；实测 5 处无图标 + 8 处写了 className | 规定无人守 |
| 不查 EmptyState 复用 | `ui-components.md:371` 标 ⬜；实测手写空/错态 **39 处** | 规定无人守 |

## 二、`docs/plan/frontend-issues.md` 遗留项逐条核实

| 遗留项（原文） | 现在还在不在 | 在哪 | 修法 |
|---|---|---|---|
| ❌ `window.confirm` 残留 1 处 | **在** | `pages/admin/AdminAccountsPage.tsx:304`（删除账户按钮内 `window.confirm("删除后不可恢复；有交易记录的账户只能归档。")`） | 按 `ui-components.md:186-192` 换成 Dialog：标题「删除账户「<名>」？」+ 「此操作不可撤销」+ [取消 outline][删除 destructive]；顺手加进 `lint-ui-standards.mjs` |
| ❌ `<Plus />` 多余 className 5 处 | **在，且更多** | 全仓 13 处 `<Plus`，尺寸 3 种：`components/agent-create-dialog.tsx:291`、`agents/agent-connect-dialog.tsx:144`、`calendar/owner-entry-dialog.tsx:66`、`watchlist/add-watch-form.tsx:242,332`、`pages/admin/AdminContestsPage.tsx:223` 用 `mr-1 size-4`；`agents/agent-subscription-panel.tsx:381` 用 `size-3`；`capital/deposit-dialog.tsx:100`、`pages/CapitalPage.tsx:197` 用 `mr-1 size-3.5`；`chat/conversation-list.tsx:252` 用 `size-3.5`；`chat/identity-rail.tsx:149`、`pages/PlaybooksPage.tsx:196`、`pages/RolesPage.tsx:188` 用 `size-4` | `size-4` 与 `gap-2` 已在 `buttonVariants` 基类（`ui-components.md:62`），全部删掉 className；`size-3` / `size-3.5` 两处确认是否在非 Button 上下文，是就改用 `<Plus />` 默认 |
| 🟡 `?? []` 吞错（管理端尤多） | **在** | 全仓 202 处；**文件里完全没有错误信号**的 40 处：`pages/DragonTigerPage.tsx` 4、`components/strategy/create-dialogs.tsx` 3、`market/limit-up-board.tsx` 3、`chat/activity-panel.tsx` 3、`pages/LimitUpPage.tsx` 2、`market/theme-card.tsx` 2、`news-mini-card.tsx` 2、`leaders-card.tsx` 2、`capital-lhb-card.tsx` 2、`layout/global-search.tsx` 2、`pages/SubscriptionsPage.tsx` 1、`pages/IndexDetailPage.tsx` 1、`pages/AuctionPage.tsx` 1、`strategy/role-form.tsx` 1、`market/sector-water-card.tsx` 1、`seal-trend-card.tsx` 1、`pool-mini-card.tsx` 1、`overseas-card.tsx` 1、`emotion-trend.tsx` 1、`auction-card.tsx` 1、`layout/user-menu.tsx` 1、`layout/index-ticker.tsx` 1、`chat/room-thread.tsx` 1、`arena/contest-info.tsx` 1、`agents/agent-connect-dialog.tsx` 1。（管理端多数**有** `isError` 兜底，如 `AdminDashboardPage.tsx:143,161`；问题更多在 components 与行情页） | 每处补 `isLoading → TableSkeleton / isError → ErrorState+refetch / 空 → EmptyState`；「读不到」不要写成「没有」。反面范例 `pages/SubscriptionsPage.tsx:17`：查询失败时 `agents.length === 0` 走的是「还没有 agent」空态，用户以为账号下真没 agent |
| 🟡 分页 UI 各页自己算（缺 `lib/pagination.ts`） | **已过时**：`components/ui/pagination.tsx` 早已存在（113 行，`pageItems()` 省略号算法），8 处在用（`agents/agent-feed.tsx:110`、`agent-history.tsx:129`、`market/dragon-tiger-table.tsx:103`、`limit-up-pool-table.tsx:124`、`sector-flow-board.tsx:117`、`sector-rank-list.tsx:87`、`stock-table.tsx:249`、`pages/admin/AdminAgentsPage.tsx:718`）。**真实缺口**：`pages/admin/AdminContextTab.tsx:410-441` 手写「上一页 / 下一页」+「第 N 页 · 共 M 个会话」（游标分页 `next_cursor`），与 `ui-components.md:355`「不要自己写上一页/下一页」直接冲突；另有第三种口径 `components/agents/agent-dynamic.tsx:241`「加载更多（还有 N 条）」（标准允许，但同页不要再混） | 保留游标语义，把展示换成 `Pagination` 的形状（或给 Pagination 加 `cursor` 模式），文案与页码位对齐 |
| 🟡 裸 HTML/裸样式无 lint | **在** | pages 4 处被记录在 baseline；components 25 处**完全不在门禁** | 把 `check-page.mjs` 的 raw-html 规则扩到 `components/**`（新 baseline 一次性写入，之后零新增） |
| 🟡 组件目录与复用（`components/ui` 24 vs 25） | **口径三处不一致** | `docs/standards/ui-components.md:17` 写「**24 个**」，:19-24 只列了 **22 个**名字，实际 `ls` = **25 个**（多 `error-boundary.tsx` / `sonner.tsx` / `switch.tsx`） | 改文档为 25 并补三个名字；`sonner` 单独立条（见下一条，标准说没有 toast） |
| 🟡 375px 移动端破版（表格转卡片流） | **在** | 见 §3 P2-1：12+ 处 `min-w-[420px…1080px]` 固定表宽，无卡片流回退；移动端导航是汉堡 + 左抽屉（`components/layout/app-layout.tsx:146-160,171-183`），而 `docs/frontend-pages.md` §二 写的是「<768px 底部 tab bar（5 个，对话居中）」——**文档与实现二选一** | 先定口径（改文档 or 改实现），再做表格卡片流 |
| ⬜ 弹窗提交文案 ∈ {创建,保存,确认} | **0 违规**（`lint-ui-standards.mjs` 已守） | — | 保持 |
| ⬜ 图标按钮必须有 `aria-label` | **0 违规**（55/55） | — | 保持；`ui-components.md:286` 说 Tooltip 覆盖 8/46，实测仍是最弱的一环（规范要求必须包 Tooltip） |

**额外发现（不在遗留清单里，但属于同一类「格式不统一」）**：`ui-components.md:30` 断言「Toast/Snackbar 全仓 0 处」，但 `components/ui/sonner.tsx` 已存在、`main.tsx:6` 已挂 `<Toaster />`，且有 **4 处**在用：`components/agents/agent-connect-card.tsx:3`、`agents/agent-connect-dialog.tsx:16`、`capital/deposit-dialog.tsx:3`、`chat/dm-view.tsx:3`。于是同一次操作的成功反馈有两种形态（toast 弹出 vs 页面内联文字）。

## 三、格式 / 视觉不一致清单（按严重度）

### P0 —— 用户一眼可见、且遍布主要页面

**P0-1 「无数据」有 3 种字形：`-` / `—` / `--`**

| 证据 | 位置 |
|---|---|
| `—`（em dash）143 处 | 各页 `?? "—"` |
| `--`（两个 ASCII 连字符）2 处 | `components/chat/message-blocks.tsx:60`、`:65` |
| `-`（单个 ASCII 连字符）来自**所有格式化函数** | `frontend/src/lib/format.ts`：`formatPrice:21`、`formatRatioPct:31`、`formatPercent:43`、`formatAmount:51`、`formatSignedAmount:64`、`formatLots:76` |
| 同一张表内两种混用 | `pages/market/limit-up-pool-table.tsx:118` `stock.sector ?? "-"` 与相邻列 `formatRatioPct` 返回的 `-` |

截图式描述：涨停池表格里，板块列显示「-」（短横），涨幅列显示「-」（短横），而账户页的「—」是长破折号；`chat` 的气泡里又是「--」。三者在等宽字体下宽度明显不同，列与列之间看起来没对齐。
修法：定 `—` 为准，`format.ts` 六个函数返回 `"—"`，`message-blocks` 两处改 `—`，`limit-up-pool-table:118` 改 `"—"`。**顺带**：`pages/DragonTigerPage.tsx:53-64` 的 `SignedAmount` 用 `—` 表示「金额为 0」，而 `:42` 的 `num()` 又把 null 当 0 —— 0 与缺失被画成同一个符号，违反「缺数据不当 0」。

**P0-2 空态/加载态/错误态三件套：39 处手写，padding 4 档、字号 2 档**

| 形态 | 实例 |
|---|---|
| `py-3 text-[11px]`（错误，muted 色、无重试） | `pages/SectorsPage.tsx:139`、`:151` |
| `py-8 text-xs` | `components/market/sector-rank-list.tsx:41`、`pages/AuctionPage.tsx:216` |
| `py-8 text-sm` | `components/arena/leaderboard-table.tsx:28`、`portfolio/orders-table.tsx:53`、`positions-table.tsx:31`、`trades-table.tsx:15`、`pages/AccountDetailPage.tsx:261`、`pages/admin/AdminStrategyPage.tsx:900,1036` |
| `py-8 text-sm text-destructive`（错误，红的） | `pages/admin/AdminAdminsPage.tsx:242`、`pages/admin/AdminUsersPage.tsx:171` |
| `py-10 text-sm` | `components/auth/require-user.tsx:44`、`watchlist/watch-table.tsx:223`、`pages/admin/AdminAgentsPage.tsx:1355` |
| `py-10 text-xs` | `pages/DragonTigerPage.tsx:114,194,249`、`pages/SectorsPage.tsx:194` |
| `flex flex-col items-center gap-1 py-10 text-center` | `pages/admin/AdminContextSessionPage.tsx:117`、`AdminContextTab.tsx:103`、`AdminPromptTab.tsx:138` |
| 唯一实现 | `components/market/data-state.tsx`：`EmptyState` = `py-10 text-sm`、`ErrorState` = 同款 + 重试按钮 |

截图式描述：从板块页点到拍卖页，同一个「没有数据」的文字块，上下留白从 24px 变成 32px 再变成 40px，字号在 11/12/14px 之间跳；错误信息在管理端是红的、在行情页是灰的，灰的那几个还没有「重试」。
修法：`ui-components.md:153-159` 已经规定三件套顺序，按它执行；`ErrorState` 统一 `text-destructive` 的标题行 + 重试按钮，`EmptyState` 统一 `py-10 text-sm`。

**P0-3 卡片体系有两套，`CardHeader` 有 20 种拼法**

| 事实 | 数据 |
|---|---|
| 第一套：`components/market/dashboard-card.tsx` | `DashboardCardHeader` 固定 `px-4 pb-2 pt-4`，`DashboardCardBody` 固定 `p-3 pt-0`，高度 `min-[900px]:h-[220px…560px]` 内滚。只被 `pages/MarketPage.tsx` 与 `components/market/*` 10 个卡片组件用（auction / capital-lhb / emotion-trend / leaders / news-mini / pool-mini / seal-trend / sector-water / theme / weather-grid） |
| 第二套：裸 `Card` + 手调 padding | `pages/SectorsPage.tsx:127` `space-y-0 pb-2 pt-4`、`:171` `px-2 pb-3 pt-1`、`:184` `p-3` —— **同一个页面里三张卡片三种内边距** |
| `CardHeader className` 20 种 | `pb-2`(36)、`pb-3`(13)、`flex flex-row items-center justify-between space-y-0 pb-2`(12)、`flex flex-row items-center justify-between space-y-0`(11)、`flex-row items-center justify-between space-y-0`(4)、`flex-row items-center justify-between space-y-0 pb-2`(4)、`flex flex-row items-center justify-between gap-2 pb-3`(4)、`flex flex-row flex-wrap items-start justify-between gap-3 space-y-0`(4)、`flex-row items-center justify-between space-y-0 pb-3`(3)、`space-y-1`(2)、`space-y-0 pb-2 pt-4`(2)、`flex-row items-center justify-between gap-2 pb-3`(2)… 其余各 1 |
| `CardContent className=` 手改 | **121 处** |

截图式描述：同屏两张卡「板块资金」和「板块榜」，标题左边距都是 16px，但内容左边距一个是 16px、一个是 8px，表格第一列比标题缩进少了一半；标题与内容的间距在 A 卡是 8px、B 卡是 4px。`flex flex-row` 与 `flex-row` 两种写法在视觉上等价，但 `pb-2`/`pb-3` 差 4px，所以「标题 + 右上角小字」这一行在不同卡片里高低差 4px。
修法：先定 3 种合法写法（纯标题 / 标题+右侧动作 / 带说明的两行），在 `components/ui/card.tsx` 里给 `CardHeader` 加 `CardHeaderRow`（或直接保留 `DashboardCardHeader` 作为唯一实现），把 20 种收敛；`CardContent` 的 `px-2` 一律改回 `px-4`，需要贴边的表格用内部负 margin。

**P0-4 页面标题：48 页里只有 13 页有 `<h1>`，字号 4 档**

| 字号 | 页面 |
|---|---|
| `text-2xl` | `pages/admin/AdminDashboardPage.tsx:87` |
| `text-xl` | `pages/admin/AdminAgentsPage.tsx:1191`、`:1195` |
| `text-lg` | `pages/ArenaPage.tsx:192`、`pages/NotificationsPage.tsx:51`、`pages/RecordsPage.tsx:63` |
| `text-base` | `pages/AccountsPage.tsx:47`、`CapitalPage.tsx:185`、`PlaybooksPage.tsx:194`、`RolesPage.tsx:179`、`AgentsPage.tsx:204`、`AgentDetailPage.tsx:197`、`AccountDetailPage.tsx:139`、`admin/AdminContestsPage.tsx:573` |
| 无标题 | 其余 35 页（`pages/AuctionPage.tsx:91`、`StocksPage.tsx:69`、`WatchlistPage.tsx:108`、`DragonTigerPage.tsx`、`LimitUpPage.tsx:185`、`pages/admin/AdminUsersPage.tsx:147`、`AdminAuditPage.tsx:141`、`AdminDataHealthPage.tsx:351`、`AdminDatasourcesPage.tsx:367`、`AdminTasksPage.tsx:214`…） |
| 返回行写法 | `flex items-center justify-between gap-2`（AccountsPage:34、AgentsPage:190、PlaybooksPage:193、RolesPage:178、NotificationsPage:50）vs `flex flex-wrap items-center justify-between gap-2`（AccountDetailPage:124、AgentDetailPage:182、ArenaPage:191、RecordsPage:62、AdminAccountsPage:155、AdminConfigPage:196、AdminEventsPage:129）vs `gap-3`（AdminDashboardPage:86） |
| 根容器间距 | `space-y-4`（多数）、`space-y-3`（`CalendarPage.tsx:52`、`IndexDetailPage.tsx:62`、`SectorsPage.tsx:87`）、`space-y-5`（`AdminDashboardPage.tsx:85`）、`space-y-4 text-sm`（`AdminAgentsPage.tsx:559`、`AdminAgentMemoryTab.tsx:33`）、固定高 flex（`DragonTigerPage.tsx:117`、`LimitUpPage.tsx:78`、`ChatPage.tsx:193`） |

截图式描述：从「我的」进「本金」有标题，进「自选」没标题；同样是一级页，标题在「运行总览」是 24px，「Agent 管理」是 16px。换页时视觉重心每次都在不同高度。
修法：新增 `components/layout/page-header.tsx`（`<h1 className="text-base font-semibold">` + 可选右侧动作 + 可选返回按钮），48 页统一套；根容器统一 `space-y-4`（固定高滚动型页面在文档里单独列为例外）。

### P1 —— 一致性明显受损，但不影响数据正确性

**P1-1 涨跌色没全走 token**（`frontend/CLAUDE.md` §4 要求走 `text-up`/`text-down`；`index.css:78-90` 已定义）

| 位置 | 现在 | 应改 |
|---|---|---|
| `pages/AccountDetailPage.tsx:185,186` | `text-[#e64545]` / `text-[#0aa869]` | `text-up` / `text-down` |
| `pages/MePage.tsx:54,55` | 同上 | 同上 |
| `pages/AgentsPage.tsx:119` | `bg-[#0aa869]` | `bg-down` |
| `components/market/emotion-summary.tsx:13-17` | `bg-[#e64545] text-white`、`bg-[#e64545]/15 text-[#e64545]`、`bg-[#0aa869]/15 text-[#0aa869]`、`bg-[#0aa869] text-white` | `bg-up text-white` / `bg-up/15 text-up` … |
| `components/market/weather-grid.tsx:11,13` | `border-l-[#e64545] text-up` / `border-l-[#0aa869] text-down` | `border-l-up` / `border-l-down`（同上理由） |
| 图表口径 | `components/charts/chart-theme.ts:6,7`、`market/emotion-trend.tsx:34,36` | 保留（echarts 吃不了 class），但要在 `chart-theme.ts` 注释里说明是唯一允许的 hex 出处 |

另有 **33 处**绕过 `changeClass()` 手写三元（`value > 0 ? "text-up" : "text-down"`），散在 `market/capital-lhb-card.tsx:123`、`chat/message-blocks.tsx:404,479,480`、`portfolio/orders-table.tsx:94`、`trades-table.tsx:42`、`DragonTigerPage.tsx:60`、`AuctionPage.tsx:124`、`CandidatesPage.tsx:152`、`admin/AdminAgentsPage.tsx:106,513`、`AdminDataHealthPage.tsx:73,181,201`、`AdminRiskPage.tsx:60`、`AdminStrategyPage.tsx:243` 等。**且语义不一致**：`changeClass` 对 0 返回 `text-muted-foreground`（灰），手写三元对 0 返回 `text-down`（绿）—— 0 涨幅一会儿灰一会儿绿。

**P1-2 状态色没有语义层**：警告/进行中用了 4 个不同色阶 —— `text-amber-600`(19)、`text-amber-500`(`calendar/calendar-entry-card.tsx:95`)、`bg-amber-500/15 text-amber-600`(`agents/agent-dynamic.tsx:375`)、`bg-amber-50 text-amber-900 dark:…`(`chat/message-bubble.tsx:144`)；成功色同时有 `text-emerald-600`、`text-emerald-700`、`text-down`（`AdminDataHealthPage.tsx:181`）。

**P1-3 数字/比例格式化有 4 套实现，`num` 类是死代码**

| 问题 | 证据 |
|---|---|
| `.num` 类**在 `index.css` 与 `tailwind.config.js` 里都没有定义**（grep 无命中） | 使用者以为它给等宽数字：`components/ui/pagination.tsx:54`、`layout/global-search.tsx:163`、`DragonTigerPage.tsx:60,96,97`、`layout/market-clock.tsx:17`（这处同时写了 `tabular-nums`，所以只有它真生效） |
| 比例手动 `(x*100).toFixed(n)`，没走 `formatRatioPct` | `agents/agent-overview.tsx:262,268,274`、`agents/agent-settings-sheet.tsx:107,115,123`、`chat/chat-header.tsx:67,71`、`admin/AdminAgentMemoryTab.tsx:16`、`admin/AdminAgentsPage.tsx:775,866`、`market/sector-water-card.tsx:39`、`portfolio/positions-table.tsx:100`、`market/emotion-summary.tsx:66` → 同一个 ratio 显示成「30%」「+30.00%」「+30.0%」三种 |
| 金额短格式复制了两份 + 一份变体 | `admin/AdminAgentsPage.tsx:753-754` 与 `admin/AdminDashboardPage.tsx:22-23`（`>=1e8 亿 / >=1e4 万`），`market/capital-lhb-card.tsx:20` 又写「万亿」 |
| `text-right` 组合 20+ 种 | `text-right`(140 处，无等宽) vs `text-right tabular-nums`(45) vs `text-right text-xs tabular-nums`(7) vs `num text-right`(7，无效) vs `hidden text-right tabular-nums sm:table-cell`(6) … 详见 `ui-components.md:352` 的规定「数字列 `text-right tabular-nums`」 |

**P1-4 同一种分段控件写了 4 份，内边距与字号都不同**

| 位置 | 写法 | 尺寸 |
|---|---|---|
| `pages/SectorsPage.tsx:94-107` | 裸 `<button>` | `px-2.5 py-1 text-xs` |
| `components/market/sector-rank-list.tsx:108-120` | 裸 `<button>` | `px-2 py-0.5 text-[11px]` |
| `pages/IndexDetailPage.tsx:69-84` | `<Link>` | `px-2 py-0.5 text-[11px]`（IndexDetailPage 与 SectorsPage 都从同一个「返回行情」按钮邻居位置出现，尺寸差一档） |
| 容器 | 三处都是 `flex items-center gap-1 rounded-md bg-muted p-0.5` | 只有 `sector-rank-list` 多了 `shrink-0` |

chip 类（筛选标签）的 padding 共 **8 种**：`px-2 py-0.5 text-[11px]`(5)、`px-2 py-0.5 text-[10px]`(3)、`px-2.5 py-1 text-xs`(2)、`px-2.5 py-1 text-[11px]`(2)、`px-1.5 py-0.5 text-[10px]`(2)、`px-2.5 py-0.5 text-[11px]`(1)、`px-2 py-0.5 text-xs`(1)、`px-1 py-0.5`(2)。

搜索框 3 种形状：`h-8 w-44`（管理端 10 处）、`h-7 w-36 text-xs`（`pages/CandidatesPage.tsx:277`、`LimitUpPage.tsx:211`、`NewsPage.tsx:428`）、`h-8 w-[260px]`（`pages/SectorsPage.tsx:109-119`）。

**P1-5 微字号 4 档混用**：`text-[9px]` 3、`text-[10px]` 188、`text-[11px]` 271、`text-[12px]` 2。密集处：`agents/agent-settings-sheet.tsx` 11px×19、`agent-dynamic.tsx` 11px×17、`agent-feed.tsx` 10px×7 + 11px×16、`admin/AdminEventsPage.tsx` 10px×12、`chat/message-blocks.tsx` 10px×10 + 11px×10。

**P1-6 反馈形态两套（toast vs 内联）**：见 §二 末尾。

### P2 —— 细节与小面积

- **P2-1 375px**：`min-w-[…]` 固定表宽 12 处，无卡片流回退 —— `DragonTigerPage.tsx:118`(1080px)、`market/limit-up-pool-table.tsx:61`(960px)、`market/dragon-tiger-table.tsx:55`(880px)、`pages/AuctionPage.tsx:221`(720px)、`pages/CandidatesPage.tsx:334`(640px)、`pages/LimitUpPage.tsx:79`(640px)、`market/stock-table.tsx:126,194`(560/720)、`market/sector-flow-board.tsx:64`(520px)、`market/sector-detail.tsx:95`(420px)。响应式 class 极稀：48 个 page 文件里 **20 个连一个 `sm:|md:|lg:` 都没有**，中位数 1；最高 `NewsPage` 7、`MarketPage` 6、`ChatPage` 4。移动端导航见 §二 最后一条。
- **P2-2 加载骨架 15 种高度**：`h-40`(27)、`h-16`(13)、`h-64`(11)、`h-24`(11)、`h-32`(7)、`h-8`(4)、`h-20`(4)、`h-10`(4)、`h-9`(3)、`h-72`(3)、`h-56`(3)、`h-14`(3)、`mt-4 h-64`(2)、`h-[320px] sm:h-[360px]`(2)、`h-48`(2)、`h-36`(2)，都是「一大块灰」，没走 `TableSkeleton` 的行节奏（`ui-components.md:140` 已指出「Skeleton 在 68 个 tsx 里出现」）。
- **P2-3 空态文案两套前缀 + 6 处带句号**：`还没有<X>`（12 种）vs `暂无<X>`（8 种，`暂无分时数据`/`暂无五档数据`/`暂无 K 线数据`/`暂无指数数据`/`暂无个股行情`…）；带句号 6 处见 §1.1。
- **P2-4 表头 sticky 底色两套**：`sticky top-0 z-10 bg-card`(4) vs `sticky top-0 bg-background`(1)；其余表没有 sticky。
- **P2-5 文档口径漂移（`ui-components.md` 自己已过期）**：`24 个`(实 25)、`Plus 8 处`(实 13)、`空态 28 处`(实 39)、`Toast 0 处`(实 4 处使用)、`admin/AdminDashboardPage.tsx:309 空态带句号`(该文件现在只有 176 行，无此行；`暂无事件`/`今日暂无记账用量` 分别在 `:151`、`:169` 且不带句号)、`pages/CapitalPage.tsx:177` / `RolesPage.tsx:513` / `PlaybooksPage.tsx:393` 等行号全部漂移（实为 `:197` / `:189` / `:196`）。
- **P2-6 `?? []` 在管理端的真实形态**：多数管理页**有** `isError` 兜底（`AdminDashboardPage.tsx:143,161`、`AdminDataHealthPage.tsx` 等），但 `AdminDashboardPage.tsx:74-80` 的 8 处缓存回落没有；`pages/RolesPage.tsx` 7 处、`AdminDatasourcesPage.tsx` 6 处属同一形态。

## 四、分片修复计划

依赖顺序：S1 → S2 → S3 → S4 → S5 → S6 → S7 → S8 → S9。S2 与 S1 文件重叠少可并行；S5 只改 className，可与 S3 并行。

| 片 | 范围 | 主要文件 | 门禁（交付前必跑） | 建议模型 | 依赖 |
|---|---|---|---|---|---|
| **S1 三态与错误兜底** | 40 处 `?? []` 补 `isError`；39 处手写空/错态换 `EmptyState`/`ErrorState`；`DragonTigerPage` 补错误分支；`SubscriptionsPage:17` 修「失败显示成空」 | `components/market/data-state.tsx`（可能扩 props）、上述 25 个文件 | `check-page.mjs`（扩到 components 后看新增为 0）、`npm run typecheck`、手点 5 个行情页断网重试 | **codex**（要判断 404 / 空 / 错三种语义，且跨 25 文件） | — |
| **S2 占位符与数字格式** | `format.ts` 6 个函数返回 `—`；`message-blocks.tsx:60,65`；`limit-up-pool-table.tsx:118`；`SignedAmount` 不再用 `—` 表示 0；删 `num` 死类；比例统一走 `formatRatioPct`；抽 `formatAmountShort`；`text-right tabular-nums` 统一 | `frontend/src/lib/format.ts`、`lib/format.test.ts`、10 个调用点、7 个 `.num` 使用者 | `npm test`（198 用例会抓 format 回归）、`npm run typecheck`、`lint-ui-standards` | **haiku**（单模式批量替换；`format.ts` 语义那 1 处让 codex 复核） | — |
| **S3 卡片与间距体系** | `CardHeader` 20 种 → 3 种；`CardContent` 121 处手改收敛；决定 `DashboardCard` 是推广还是收编；同页三套内边距（`SectorsPage`）改齐 | `components/ui/card.tsx`、`components/market/dashboard-card.tsx`、`components/market/*`、`pages/SectorsPage.tsx`、`LimitUpPage.tsx`、`AuctionPage.tsx`、`pages/admin/*` | 新增 `scripts/lint-card-spacing.mjs`（或先人眼过 3 个页面截图）、`npm run typecheck` | **codex** | S2（同文件冲突） |
| **S4 页面骨架与标题** | 新增 `PageHeader`；48 页套用；根容器 `space-y-4` 统一；返回行 `flex flex-wrap … gap-2` 统一 | `components/layout/page-header.tsx`（新）、48 个 page 文件 | `npm run typecheck`、`lint-ui-standards`、375/768/1440 三档手看 | **codex** | S3（同文件） |
| **S5 颜色 token** | 3 处 hex → `text-up/text-down/bg-down`；`emotion-summary`/`weather-grid` 改 token；33 处手写三元 → `changeClass`；警告色收敛成 `--warn` 语义 class（或统一 `amber-600`） | `pages/AccountDetailPage.tsx`、`MePage.tsx`、`AgentsPage.tsx`、`components/market/emotion-summary.tsx`、`weather-grid.tsx`、`index.css`、33 个三元点 | `scripts/lint-ui-standards.mjs`（建议加「`.tsx` 里出现 `#e64545`/`#0aa869` 报错」）、`npm run typecheck` | **haiku** | 可并行 |
| **S6 控件统一** | 分段控件抽 `components/ui/segmented-control.tsx`，4 处替换；chip padding 收敛到 2 种；搜索框统一 `h-8 w-44`（宽的那处留 `w-[260px]` 但走同一 `SearchInput`）；「新建」按钮补 `<Plus />` 且去 className（5+8 处）；`window.confirm` → Dialog | 新建 1 个 ui 组件；`SectorsPage.tsx`、`IndexDetailPage.tsx`、`market/sector-rank-list.tsx`、`admin/AdminAccountsPage.tsx`（含 Dialog）、`RolesPage.tsx`、`PlaybooksPage.tsx`、`CapitalPage.tsx`、`AdminContestsPage.tsx`、13 处 `<Plus>` | `lint-ui-standards.mjs`（**先加两条规则**：`<Plus className=` 报错、`window.confirm` 报错）、`check-copy.mjs` | **codex**（要新造 ui 组件 + 改 Dialog，判断成本高） | S3 |
| **S7 分页与反馈口径** | `AdminContextTab` 手写上一页/下一页 → `Pagination`；定 toast vs 内联（建议：成功反馈统一 toast，错误统一内联 `ErrorState`）并改 4 处 toast 或统一文档 | `pages/admin/AdminContextTab.tsx`、`components/ui/pagination.tsx`、`main.tsx`、4 个 toast 使用文件、`ui-components.md` §1 | `npm run typecheck`、`npm test` | **codex** | S6 |
| **S8 门禁补强 + 文档同步** | 把 S1–S7 定下的口径写进脚本：`check-page` 扫 `components/**`、EmptyState 复用、空态句号、`<Plus className`、`window.confirm`、hex 涨跌色；`ui-components.md` 口径改对（25 个组件 / Plus 13 处 / 空态 39 处 / toast 4 处 / 行号全部重算） | `.claude/skills/arena-ui-design/scripts/*`、`frontend/scripts/lint-ui-standards.mjs`、`docs/standards/ui-components.md`、`docs/plan/frontend-issues.md` | 全套（§一 六条）+ `python scripts/check_docs.py` | **codex** | S1–S7 |
| **S9 375px** | 先定移动端导航口径（底部 tab bar 实现 or 改 `docs/frontend-pages.md` §二）；表格卡片流：优先 `stock-table`、`limit-up-pool-table`、`dragon-tiger-table`、`AuctionPage` 四处 | `components/layout/app-layout.tsx`、`market/stock-table.tsx`、`limit-up-pool-table.tsx`、`dragon-tiger-table.tsx`、`pages/AuctionPage.tsx`、`docs/frontend-pages.md` | 无自动门禁 → 需新增截图/宽度检查或人工 375px 清单；`npm run typecheck` | **codex** | S4（骨架定稿后） |

**为什么这样分**：S1/S5/S6 各自独立成片，因为它们的判据是二值（有没有 `isError`、有没有 hex、有没有 className），适合 haiku 批量改 + 脚本守；S3/S4/S7 需要先做设计决策（哪套卡片、标题长什么样、toast 还是内联），一次决策会改几十个文件，交 codex。S8 必须最后做——脚本规则要等口径定稿，否则写死的是错的（`ui-components.md` 就是因为口径没同步才积累出 §P2-5 那批漂移）。

## 五、复现命令

```bash
cd frontend && npm install        # 首次，node_modules 为空时 typecheck 跑不了
cd ..        # 脚本默认扫 <repo>/frontend/src，必须在仓库根跑
node .claude/skills/arena-ui-design/scripts/check-copy.mjs
node .claude/skills/arena-ui-design/scripts/check-page.mjs
cd frontend
node scripts/lint-ui-standards.mjs
node scripts/lint-time-usage.mjs
npm run lint && npm run typecheck && npm test
```

统计口径（本报告里的数字都是这样来的）：

```bash
grep -rc '?? \[\]' src --include=*.tsx                      # 202 处
grep -rhoE '"(还没有|暂无|没有符合)[^"]*。"' src | wc -l     # 6 处带句号
grep -rcE '<(button|input|select|textarea|table)\b' src/components --include=*.tsx | grep -v components/ui  # 25 处
grep -rn 'bg-muted p-0.5' src --include=*.tsx                # 分段控件 3 份
```
