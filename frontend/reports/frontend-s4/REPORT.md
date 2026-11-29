# 前端 S4：页面骨架与标题统一

基线：`origin/develop`，提交 `2ef5c3a`。分支：`feat/frontend-s4-page-header`。范围只有 `frontend/`，不改 backend，不合并 develop。

## 页面数量与审计差异

当前 `App.tsx` 有 **45 个实际页面路由、44 个 Page.tsx 文件**（AdminAgentsPage.tsx 同时导出列表和详情）；13 页已有 h1，32 页补充标题。审计的 48 页/35 个无标题页与当前代码不一致，本片覆盖全部 45 个实际路由，未虚构三个页面凑数。`inventory.json` 是迁移前标题盘点；`verify-pages.mjs` 对 App.tsx 与组件导出做集合核对，逐页检查 PageHeader、禁止页面另写 h1。

## PageHeader API

文件：`src/components/layout/page-header.tsx`。

```tsx
<PageHeader
  title="标题"
  back={{ to: "/market", label: "返回行情" }}
  actions={<Button size="sm">操作</Button>}
/>
// back 单独传 true：navigate(-1)；省略 back：不显示返回按钮。
```

- `title: ReactNode`，组件唯一 h1 为 `text-base font-semibold`；图标标题保留 inline-flex 包装。
- `actions?: ReactNode`，右侧动作，窄屏可换行。
- `back?: true | { to: To; label?: string }`，复用 Button ghost 图标按钮；显式路由用 React Router Link，历史返回用 navigate(-1)，默认可访问名为「返回」。
- `badges?: ReactNode`，保留详情页状态/引擎/在线徽章，与标题同一行。
- `description?: ReactNode`，保留账户号、策略归属等原有第二行信息。
- 统一行结构 `flex flex-wrap items-center justify-between gap-2`，另加 `min-h-8` 防止有无按钮时标题高度跳动。标题字号 16px、字重 600，流式根容器 space-y-4（16px）。

## 全量页面清单

| # | 页面 | 标题 | 处理 |
|---|---|---|---|
| 1 | `AccountDetailPage` | 账户名（加载/错误：账户详情） | 替换已有 h1 |
| 2 | `AccountsPage` | 股票账户 | 替换已有 h1 |
| 3 | `AgentDetailPage` | Agent 名（加载/错误：Agent 详情） | 替换已有 h1 |
| 4 | `AgentsPage` | Agent 管理 | 替换已有 h1 |
| 5 | `ArenaPage` | 大赛 | 替换已有 h1 |
| 6 | `AuctionPage` | 集合竞价 | 补充标题 |
| 7 | `CalendarPage` | 日历 | 补充标题 |
| 8 | `CandidatesPage` | 候选池 | 补充标题 |
| 9 | `CapitalPage` | 我的本金 | 替换已有 h1 |
| 10 | `ChatPage` | 对话 | 补充标题 |
| 11 | `DragonTigerPage` | 龙虎榜 | 补充标题 |
| 12 | `IndexDetailPage` | 指数详情 | 补充标题 |
| 13 | `LimitUpPage` | 涨停全景 | 补充标题 |
| 14 | `LoginPage` | 登录 / 注册 | 补充标题 |
| 15 | `MarketPage` | 行情 | 补充标题 |
| 16 | `MePage` | 我的 | 补充标题 |
| 17 | `NewsPage` | 资讯 | 补充标题 |
| 18 | `NotificationsPage` | 通知 | 替换已有 h1 |
| 19 | `PlaybooksPage` | 我的打法 | 替换已有 h1 |
| 20 | `RecordsPage` | 战绩榜 | 替换已有 h1 |
| 21 | `RolesPage` | 我的角色 | 替换已有 h1 |
| 22 | `SectorsPage` | 板块资金 | 补充标题 |
| 23 | `StockDetailPage` | 个股详情 | 补充标题 |
| 24 | `StocksPage` | 个股 | 补充标题 |
| 25 | `SubscriptionsPage` | 订阅与唤醒 | 补充标题 |
| 26 | `WatchlistPage` | 自选 | 补充标题 |
| 27 | `AdminAccountsPage` | 账户管理 | 补充标题 |
| 28 | `AdminAdminsPage` | 管理员账号 | 补充标题 |
| 29 | `AdminAgentDetailPage` | Agent 名（加载/错误：Agent 详情） | 替换已有 h1 |
| 30 | `AdminAgentsPage` | Agent 管理 | 补充标题 |
| 31 | `AdminAuditPage` | 审计日志 | 补充标题 |
| 32 | `AdminConfigPage` | 配置中心 | 补充标题 |
| 33 | `AdminContestsPage` | 比赛管理 | 替换已有 h1 |
| 34 | `AdminContextSessionPage` | 上下文会话 | 补充标题 |
| 35 | `AdminDashboardPage` | 运行总览 | 替换已有 h1 |
| 36 | `AdminDataHealthPage` | 数据健康 | 补充标题 |
| 37 | `AdminDatasourcesPage` | 数据接口 | 补充标题 |
| 38 | `AdminEventsPage` | 事件管理 | 补充标题 |
| 39 | `AdminForbiddenPage` | 没有访问权限 | 补充标题 |
| 40 | `AdminLoginPage` | 管理后台 | 补充标题 |
| 41 | `AdminNotificationsPage` | 通知通道 | 补充标题 |
| 42 | `AdminRiskPage` | 风控与运维 | 补充标题 |
| 43 | `AdminStrategyPage` | 策略管理 | 补充标题 |
| 44 | `AdminTasksPage` | 任务管理 | 补充标题 |
| 45 | `AdminUsersPage` | 用户管理 | 补充标题 |

原无 h1 页补充的 32 个标题（包含不同路由的同名标题）：

集合竞价、日历、候选池、对话、龙虎榜、指数详情、涨停全景、登录 / 注册、行情、我的、资讯、板块资金、个股详情、个股、订阅与唤醒、自选、账户管理、管理员账号、Agent 管理、审计日志、配置中心、上下文会话、数据健康、数据接口、事件管理、没有访问权限、管理后台、通知通道、风控与运维、策略管理、任务管理、用户管理。

命名来源：市场/五栏/日历/订阅按 docs/frontend-pages.md；管理页按现有 ADMIN_NAV 中文路由名。该文档未逐页命名的补充项为：集合竞价、候选池、指数详情、个股详情、个股、登录 / 注册、上下文会话、没有访问权限、管理后台；取现有路由用途或已有卡片名。「涨停全景」沿用当前 LimitUpPage 页头卡片名，文档只把市场模块称为「涨停池」，未规定该独立页标题，无须改文档。

CalendarPage 在 agent 详情页内嵌时（传 agentId）不再显示第二个一级标题；作为独立路由时正常显示。SubscriptionsPage 的历史跳转保持不变，仅在真正渲染加载/错误/空态时加标题。详情页加载/错误态也保留页头与返回入口。

## 固定高与特殊布局例外

- **ChatPage**：保留 `h-[calc(100dvh-7.5rem)] min-h-[520px]` 固定高 flex 根容器，使用 gap-4；PageHeader 占固定高中的一行，其余聊天区 flex-1、min-h-0，原边框与滚动保留在聊天区。没有改成卡片流。
- **DragonTigerPage**：外层已为 space-y-4，本片保持数据卡片 `min-h-[calc(100vh-120px)]` 及内部 flex/滚动结构。
- **LimitUpPage**：当前版本外层已为 space-y-4；保留分栏区 `min-h-[520px]`、梯队详情与数据滚动。
- **StocksPage**：外层 space-y-4；保留数据卡片 `min-[900px]:h-[calc(100vh-140px)]` 与内部滚动。
- LoginPage、AdminLoginPage、AdminForbiddenPage 保留居中认证/权限卡片布局（根容器亦带 space-y-4），标题替换在原卡片页头位置。页内表单、表格、内部卡片间距不参与根间距归一。

## 基线违规已修（协调者明确授权）

首次 `npm run lint:card-spacing` 在未改动的 `src/components/agents/outputs-tab.tsx` 原第 158、191 行失败。用 origin/develop 原文件与原 checker 独立重现相同 2 处违规，见 `card-spacing-baseline.txt`；全仓初次结果见 `card-spacing-initial.txt`。

协调者授权仅修复这两处：把 CardHeader 上的 space-y-3 移到内层 div，第二处同时移除被规则禁止的 pb-3 覆盖，使用共享 Header inset。没有修改产出 tab 业务逻辑和其他卡片内部。修后真实全仓扫描为 PASS：295 个 headers/contents、0 违规。

## 门禁原始输出

所有命令在 frontend/ 执行，最终代码已通过下列门禁；完整未删减输出附在同目录日志中（各文件末尾记录真实退出码）。没有减少现有测试。

| 门禁 | 结果 | 原始日志 |
|---|---|---|
| npm run typecheck | exit=0 | [typecheck.txt](typecheck.txt) |
| npm run lint（时间 + UI 标准） | exit=0，0 违规 | [lint.txt](lint.txt) |
| npm run build | exit=0 | [build.txt](build.txt) |
| npm test | exit=0，210/210 通过，0 skipped | [test.txt](test.txt) |
| npm run lint:card-spacing | exit=0，295 检查/0 违规 | [card-spacing.txt](card-spacing.txt) |
| node reports/frontend-s4/verify-pages.mjs | exit=0，45 路由覆盖 | [page-coverage.txt](page-coverage.txt) |
| scripts/check-page.mjs | 基线与 frontend/scripts/ 均不存在，条件项不执行 | [check-page.txt](check-page.txt) |

### 关键原始结果摘录

**typecheck**

```text
$ npm run typecheck

> ashare-arena-web@0.1.0 typecheck
> tsc -b


exit=0
```

**lint**

```text
$ npm run lint

> ashare-arena-web@0.1.0 lint
> node scripts/lint-time-usage.mjs && node scripts/lint-ui-standards.mjs


时间出口 lint：0 处违规 （口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）

UI 标准 lint：52 个图标按钮 / 0 处违规 （口径 docs/standards/ui-components.md §6.3 §7）

exit=0
```

**card-spacing**

```text
$ npm run lint:card-spacing

> ashare-arena-web@0.1.0 lint:card-spacing
> node scripts/lint-card-spacing.mjs

Card spacing: PASS (295 headers/contents checked; 0 violations)

exit=0
```

**test**

```text
✔ 合组摘要：空轮次返回零值（调用方据此不渲染） (0.0737ms)
ℹ tests 210
ℹ suites 0
ℹ pass 210
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 555.9357

exit=0
```

**build**

```text
$ npm run build

> ashare-arena-web@0.1.0 build
> tsc -b && vite build

vite v5.4.21 building for production...
transforming...
✓ 2792 modules transformed.
rendering chunks...
computing gzip size...
dist/index.html                     0.41 kB │ gzip:   0.30 kB
dist/assets/index-COH-VIwM.css     59.27 kB │ gzip:  11.55 kB
dist/assets/index-DnCbNy9-.js   2,476.22 kB │ gzip: 763.66 kB
✓ built in 8.42s

(!) Some chunks are larger than 500 kB after minification. Consider:
- Using dynamic import() to code-split the application
- Use build.rollupOptions.output.manualChunks to improve chunking: https://rollupjs.org/configuration-options/#output-manualchunks
- Adjust chunk size limit for this warning via build.chunkSizeWarningLimit.

exit=0
```

**page-coverage**

```text
$ node reports/frontend-s4/verify-pages.mjs
Page headers: PASS (45 routes; 13 replaced + 32 added; no separate page h1)

exit=0
```

## 375 / 768 / 1440 响应式检查

通过 Orca 内置浏览器打开实际 Vite 页面（127.0.0.1:5188），检查 MarketPage（行情）、StocksPage（列表）、AdminUsersPage（后台），各 375/768/1440 × 900，共九张截图。市场和个股列表使用开发环境已有只读 API；后台仅在浏览器内 mock `/admin/me` 的身份响应以进入实际 AdminLayout，用户列表 API 仍为真实 401 错误态。此检查验证布局，不表示后台认证/用户 CRUD 已测通。未登录、未写后端数据。

九组 DOM 量测均为 h1 16px / 600、space-y-4、下方 margin-top 16px、页面无横向溢出；逐张已目检截图。返回入口与内容左边缘对齐：StocksPage 的返回按钮 x=16，标题相对偏移 40px。后台 375px 上方保留原有横向导航，标题 y=140；其余样本 y=76；未修改跨应用外壳导航。

| 页面 | 375 | 768 | 1440 |
|---|---|---|---|
| 市场页 | [截图](market-375.png) | [截图](market-768.png) | [截图](market-1440.png) |
| 个股列表 | [截图](stocks-375.png) | [截图](stocks-768.png) | [截图](stocks-1440.png) |
| 用户管理 | [截图](admin-375.png) | [截图](admin-768.png) | [截图](admin-1440.png) |

[九图总览](contact-sheet.png)。每张截图对应 `*-viewport.json` 与 `*-metrics.json` 原始浏览器输出。

返回手检：个股详情页点击历史返回回到 `/market/stocks`（back-history-result.json）；个股列表点击指定路由返回到 `/market`（back-link-result.json）。两次原始操作输出均附在报告目录。

## 剩余风险

- 构建保留已有大 chunk 警告（>500kB），本片不拆包。
- 本片覆盖所有路由的代码结构；真实浏览器覆盖三页九档。后台只检验身份 mock 下的列表错误态，其余页面完整数据/权限组合未逐一回归。
- 标题新增会占用一行；数据密集页保留原有固定/最小高度，部分页面整体高度随标题增加。聊天页从原有固定高度内分配页头空间。
- 超长动态账户/Agent 名由可换行容器承载，未逐一测所有极端文案。认证/权限页保留原有居中视觉；管理后台窄屏导航高度保留。
- 审计计数48与当前实际45不一致，本片以当前路由为全量边界；将来新增页面仍须使用 PageHeader。

交付为 base develop 的独立 PR，不 merge。PR 链接见本次交付消息。
