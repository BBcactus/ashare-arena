# Frontend S1 verification

统一 EmptyState / ErrorState：空态 py-10 text-sm、一句话和一个动作，错误标题 text-destructive、一个重试按钮。action 可替换默认刷新，onRetry 可重取查询，缺省则刷新当前页；inline 用于顶栏紧凑展示。替换审计列出的表格、板块、竞价、账户、管理端三态，并补齐多个查询的失败分支；板块资金流头尾两个请求的失败和重试一起处理。

## 门禁与证据

- typecheck.txt：npm --prefix frontend run typecheck，退出 0。
- tests.txt：npm --prefix frontend test，198/198 通过。
- lint.txt：npm --prefix frontend run lint，时间和 UI 均 0 违规。
- check-page.txt / check-copy.txt：原有 baseline 上新增 0。
- check-components.txt：扩目录原始输出；脚本原 baseline 只含 pages，因此含原有组件裸 HTML 和 ui 原语命中；components-delta.txt 对比 HEAD，新增裸 HTML 0。没有更改 baseline 或脚本。
- 五页人工替代验证：临时 Vite middleware 将 /api/* 返回 HTTP 503，进入竞价、龙虎榜、板块、涨停、指数详情页，抓取页面树并点击 main 内重试，再确认请求数增加。browser-results.txt、各页 snapshot/retry/style JSON 与 PNG 为原始证据，红色标题实测 rgb(239,68,68)，均存在重试按钮。临时 middleware 配置不随产品代码提交。
- 未对真实服务断网，没有验证后端恢复成功后的真实数据；本次证明失败可见和重试确实发请求。

## 保留的可空数组与理由

以下是剩余无独立错误分支的可空数组，逐处判断为 props、成功响应中的可选字段或父级负责状态，而非独立请求被吞错：

| 文件 | 表达式 | 理由 |
|---|---|---|
| components/agents/agent-connect-dialog.tsx | memberIds ?? [] | 调用方传入的成员 id 列表 |
| components/arena/contest-info.tsx | params.forbidden ?? [] | 成功赛事配置中可选禁买列表 |
| components/chat/room-thread.tsx | message.attachments ?? [] | 已有消息的可选附件 |
| components/market/limit-up-board.tsx | data?.ladder ?? []（两处） | 展示 props；MarketPage / LimitUpPage 在调用组件前检查请求错误 |
| components/market/limit-up-board.tsx | fact?.ladder ?? [] | useLadderSelection 返回 ladder 查询对象由消费者检查 |
| components/strategy/role-form.tsx | role.preset_subscriptions ?? [] | 已有角色的可选订阅配置 |

其余保留的 ?? [] 是在失败分支之后的正常空集合、成功 mutation 返回的可选 warnings、分组 Map 初始列表、可选 related/topics 等字段；没有以替换操作符掩盖错误。

## 限制

空态无业务动作的只读列表默认刷新；有明确新建/绑定/清除筛选动作的页面传入 action。管理端上下文 permission/ungrouped 仍作为正常不可用状态使用 EmptyState，HTTP 404 和真实查询错误使用 ErrorState；没有扩展权限模型。本片没有修改后端或 docs/changelog.md，未 merge。

## 改动文件

- frontend/src/components/agents/agent-connect-card.tsx
- frontend/src/components/agents/agent-dynamic.tsx
- frontend/src/components/agents/agent-history.tsx
- frontend/src/components/agents/agent-overview.tsx
- frontend/src/components/arena/contest-dispatch-card.tsx
- frontend/src/components/arena/leaderboard-table.tsx
- frontend/src/components/auth/require-user.tsx
- frontend/src/components/chat/activity-panel.tsx
- frontend/src/components/chat/conversation-list.tsx
- frontend/src/components/chat/create-room-dialog.tsx
- frontend/src/components/chat/room-thread.tsx
- frontend/src/components/layout/global-search.tsx
- frontend/src/components/layout/index-ticker.tsx
- frontend/src/components/layout/user-menu.tsx
- frontend/src/components/market/auction-card.tsx
- frontend/src/components/market/capital-lhb-card.tsx
- frontend/src/components/market/data-state.tsx
- frontend/src/components/market/emotion-trend.tsx
- frontend/src/components/market/index-bar.tsx
- frontend/src/components/market/leaders-card.tsx
- frontend/src/components/market/limit-up-board.tsx
- frontend/src/components/market/news-mini-card.tsx
- frontend/src/components/market/overseas-card.tsx
- frontend/src/components/market/pool-mini-card.tsx
- frontend/src/components/market/seal-trend-card.tsx
- frontend/src/components/market/sector-rank-list.tsx
- frontend/src/components/market/sector-water-card.tsx
- frontend/src/components/market/theme-card.tsx
- frontend/src/components/portfolio/orders-table.tsx
- frontend/src/components/portfolio/positions-table.tsx
- frontend/src/components/portfolio/trades-table.tsx
- frontend/src/components/strategy/create-dialogs.tsx
- frontend/src/components/strategy/playbook-multi-select.tsx
- frontend/src/components/strategy/role-form.tsx
- frontend/src/components/watchlist/watch-table.tsx
- frontend/src/lib/queries.ts
- frontend/src/pages/AccountDetailPage.tsx
- frontend/src/pages/AgentsPage.tsx
- frontend/src/pages/ArenaPage.tsx
- frontend/src/pages/AuctionPage.tsx
- frontend/src/pages/CapitalPage.tsx
- frontend/src/pages/DragonTigerPage.tsx
- frontend/src/pages/IndexDetailPage.tsx
- frontend/src/pages/LimitUpPage.tsx
- frontend/src/pages/MarketPage.tsx
- frontend/src/pages/NewsPage.tsx
- frontend/src/pages/PlaybooksPage.tsx
- frontend/src/pages/RecordsPage.tsx
- frontend/src/pages/RolesPage.tsx
- frontend/src/pages/SectorsPage.tsx
- frontend/src/pages/SubscriptionsPage.tsx
- frontend/src/pages/admin/AdminAdminsPage.tsx
- frontend/src/pages/admin/AdminAgentMemoryTab.tsx
- frontend/src/pages/admin/AdminAgentsPage.tsx
- frontend/src/pages/admin/AdminAuditPage.tsx
- frontend/src/pages/admin/AdminConfigPage.tsx
- frontend/src/pages/admin/AdminContestsPage.tsx
- frontend/src/pages/admin/AdminContextSessionPage.tsx
- frontend/src/pages/admin/AdminContextTab.tsx
- frontend/src/pages/admin/AdminDashboardPage.tsx
- frontend/src/pages/admin/AdminDatasourcesPage.tsx
- frontend/src/pages/admin/AdminEventsPage.tsx
- frontend/src/pages/admin/AdminPromptTab.tsx
- frontend/src/pages/admin/AdminStrategyPage.tsx
- frontend/src/pages/admin/AdminUsersPage.tsx
