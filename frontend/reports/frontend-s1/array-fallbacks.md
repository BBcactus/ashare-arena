# Remaining array fallbacks

所有保留位置的复核索引；这不是删除 ?? [] 的机械规则。可选业务字段不产生查询失败，查询结果必须先显示对应 ErrorState。

| 位置 | 表达式 | 判断 |
|---|---|---|
| frontend/src/components/agent-create-dialog.tsx:153 | const roles = rolesQuery.data?.fact.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agent-create-dialog.tsx:154 | const playbooks = playbooksQuery.data?.fact.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-connect-card.tsx:402 | const missing = data.missing_capabilities ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-connect-dialog.tsx:87 | const joined = memberIds ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/agents/agent-dialogs.tsx:73 | agent.additional_playbook_ids ?? [], | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-dialogs.tsx:111 | const roleOptions = (roles.data?.fact?.items ?? []).map((item) => ({ | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-dialogs.tsx:116 | const playbookChoices = (playbooks.data?.fact?.items ?? []).flatMap((item) => | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-dialogs.tsx:291 | setAdditionalIds(agent.additional_playbook_ids ?? []); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-feed.tsx:122 | const items: AgentHistoryItem[] = query.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-feed.tsx:191 | const items: AgentActionItem[] = query.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-feed.tsx:277 | const items: AgentNoteItem[] = query.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-history.tsx:94 | const items = query.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-overview.tsx:207 | const accounts = bindings?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-subscription-panel.tsx:198 | for (const item of subscription.data?.available_types ?? []) { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-subscription-panel.tsx:199 | const list = map.get(item.group) ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/agents/agent-subscription-panel.tsx:235 | const suggested = (subscription.data?.suggested_subscriptions ?? []).filter( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-subscription-panel.tsx:239 | (subscription.data?.available_types ?? []).map((item) => [item.type, item]), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-tasks.tsx:127 | items={received.data?.items ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/agents/agent-tasks.tsx:146 | items={sent.data?.items ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/arena/contest-info.tsx:114 | value={(params.forbidden ?? []).join("、") &#124;&#124; "-"} | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/acp-session-picker.tsx:42 | const items = sessions.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/activity-panel.tsx:146 | const chain = trace.data?.chain ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/activity-panel.tsx:199 | {(item.related ?? []).length > 0 ? ( | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/activity-panel.tsx:203 | {(item.related ?? []).map((related) => ( | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/agent-chat.tsx:240 | `[附件] ${(turn.attachments ?? []).map((item) => item.name).join("、")}` | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/message-bubble.tsx:161 | isUser &#124;&#124; recalled ? [] : (blocks ?? []) | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/message-bubble.tsx:163 | const files = recalled ? [] : (attachments ?? []); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/room-thread.tsx:358 | items={message.attachments ?? []} | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/room-view.tsx:149 | const members = detail.data?.members ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/room-view.tsx:158 | const items = messages.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/room-view.tsx:518 | {agents.filter((a) => !(room?.agent_ids ?? []).includes(a.agent_id)).length === 0 ? ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/room-view.tsx:522 | .filter((a) => !(room?.agent_ids ?? []).includes(a.agent_id)) | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/chat/room-view.tsx:564 | memberIds={room?.agent_ids ?? []} | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/chat/room-view.tsx:567 | agents.find((agent) => !(room?.agent_ids ?? []).includes(agent.agent_id)) | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/layout/global-search.tsx:54 | const stocks = (fact?.stocks ?? []).slice(0, 8); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/layout/global-search.tsx:55 | const sectors = (fact?.sectors ?? []).slice(0, 5); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/layout/index-ticker.tsx:13 | const indexes = query.data?.fact?.indexes ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/layout/user-menu.tsx:33 | const agents = myAgents.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/auction-card.tsx:25 | const rows = (fact?.rows ?? fact?.items ?? []).slice(0, 10); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/capital-lhb-card.tsx:41 | const emotion = history.data?.fact?.emotion ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/capital-lhb-card.tsx:45 | const rows = [...(lhbFact?.stocks ?? [])] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/emotion-trend.tsx:18 | const points = data?.fact?.emotion ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/leaders-card.tsx:19 | const top = (gainers.data?.fact?.items ?? []).slice(0, 6); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/leaders-card.tsx:20 | const heavy = (amount.data?.fact?.items ?? []).slice(0, 4); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/limit-up-board.tsx:86 | () => ((data?.ladder ?? []) as unknown as LadderLevelItem[]).flatMap((level) => level.stocks), | 展示 props / 父层持有查询状态（详见 REPORT） |
| frontend/src/components/market/limit-up-board.tsx:107 | const ladder = (data?.ladder ?? []) as unknown as LadderLevelItem[]; | 展示 props / 父层持有查询状态（详见 REPORT） |
| frontend/src/components/market/limit-up-board.tsx:269 | const levels = useMemo(() => fact?.ladder ?? [], [fact]); | 展示 props / 父层持有查询状态（详见 REPORT） |
| frontend/src/components/market/news-mini-card.tsx:26 | const items = news.data?.fact?.news ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/news-mini-card.tsx:62 | {(item.topics?.sectors ?? []).slice(0, 2).map((sector) => ( | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/market/overseas-card.tsx:12 | const rows = query.data?.fact?.overseas ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/pool-mini-card.tsx:28 | const rows = fact?.stocks ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/seal-trend-card.tsx:18 | const slots = fact?.slots ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/sector-water-card.tsx:19 | const boards = fact?.boards ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/stock-detail.tsx:393 | const bars = klineQuery.data?.fact?.bars ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/stock-detail.tsx:394 | const minuteBars = minuteQuery.data?.fact?.bars ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/stock-detail.tsx:397 | const tradingDays = minuteDatesQuery.data?.fact?.dates ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/stock-table.tsx:88 | const searchItems = (searchQuery.data?.fact?.stocks ?? []).map((row) => ({ | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/stock-table.tsx:184 | const items = result?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/theme-card.tsx:18 | const themes = data?.fact?.themes ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/market/theme-card.tsx:24 | const list = grouped.get(row.trade_date) ?? [] | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/strategy/create-dialogs.tsx:71 | const playbookItems = (playbooks.data?.fact?.items ?? []).map((item) => ({ | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/components/strategy/create-dialogs.tsx:122 | return result.fact.warnings ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/strategy/create-dialogs.tsx:197 | return result.fact.warnings ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/strategy/role-form.tsx:131 | preset_subscriptions: (role.preset_subscriptions ?? []).join(", "), | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/components/watchlist/add-watch-form.tsx:92 | const stockMatches = search.data?.fact?.stocks ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountDetailPage.tsx:43 | * 查不到要如实显示错误，不能用 `?? []` 吞成空表——「读不到」显示成「没有」， | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountDetailPage.tsx:84 | const agents = agentsQuery.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountDetailPage.tsx:277 | positions={positions.data?.fact ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountDetailPage.tsx:289 | <OrdersTable orders={orders.data?.fact ?? []} scope={scope} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountDetailPage.tsx:299 | <TradesTable trades={trades.data?.fact ?? []} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountsPage.tsx:24 | const items = accountsQuery.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AccountsPage.tsx:26 | (agentsQuery.data?.items ?? []).find((a) => a.agent_id === agentId)?.name ?? | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AgentDetailPage.tsx:156 | (playbooks.data?.fact?.items ?? []).flatMap((item) => | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AgentDetailPage.tsx:261 | {(agent.additional_playbook_ids ?? []) | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AgentsPage.tsx:174 | const agents = agentsQuery.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AgentsPage.tsx:176 | const accounts = accountsQuery.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AgentsPage.tsx:182 | const list = map.get(account.bound_agent_id) ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/AgentsPage.tsx:248 | accounts={byAgent.get(agent.agent_id) ?? []} | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/ArenaPage.tsx:53 | () => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ArenaPage.tsx:62 | const list = contests.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ArenaPage.tsx:81 | const rows = fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ArenaPage.tsx:86 | (fact?.items ?? []).map((row) => [row.agent_id, row.agent_name]) | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/AuctionPage.tsx:90 | const rows = fact?.items ?? [] | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/CalendarPage.tsx:37 | const allAgents = agents.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/CalendarPage.tsx:44 | const days = calendar.data?.days ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/CandidatesPage.tsx:244 | const items = useMemo(() => fact?.items ?? [], [fact]); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/CapitalPage.tsx:87 | const accounts = (accountsQuery.data?.items ?? []).filter( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/CapitalPage.tsx:356 | {(transfersQuery.data?.items ?? []).map((item) => ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ChatPage.tsx:115 | const agents = useMemo(() => myAgents.data?.items ?? [], [myAgents.data]); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ChatPage.tsx:145 | rooms: roomsQuery.data?.items ?? [], | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ChatPage.tsx:146 | inbox: inboxQuery.data?.items ?? [], | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ChatPage.tsx:332 | items={myActivity.data?.items ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/ChatPage.tsx:353 | items={activity.data?.fact?.items ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/DragonTigerPage.tsx:192 | const seats = rows?.fact?.seats ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/DragonTigerPage.tsx:247 | const rows = data?.fact?.profiles ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/DragonTigerPage.tsx:313 | const list = [...(fact?.stocks ?? [])]; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/DragonTigerPage.tsx:357 | <DatesBar dates={dates.data?.fact?.dates ?? []} active={activeDate} onPick={setDate} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/IndexDetailPage.tsx:41 | const bars = history.data?.fact?.bars ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/LimitUpPage.tsx:74 | const rows = data?.stocks ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/LimitUpPage.tsx:147 | const dates = datesQuery.data?.fact?.dates ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/MePage.tsx:156 | const roleItems = roles.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/MePage.tsx:157 | const playbookItems = playbooks.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/MePage.tsx:161 | const calendarDays = calendar.data?.days ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/NewsPage.tsx:120 | const stocks = item.topics?.stocks ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/NewsPage.tsx:121 | const sectors = item.topics?.sectors ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/NewsPage.tsx:283 | const items = fact?.news ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/NewsPage.tsx:284 | const topics = statsFact?.by_topic ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/NewsPage.tsx:286 | const byDay = statsFact?.by_day ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/NotificationsPage.tsx:39 | const items: NotificationItem[] = list.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/PlaybooksPage.tsx:94 | const items = playbooks.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/PlaybooksPage.tsx:352 | return result.fact.warnings ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/RecordsPage.tsx:42 | () => new Map((contests.data?.items ?? []).map((c) => [c.id, c.name])), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/RecordsPage.tsx:47 | const rows = fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/RolesPage.tsx:110 | const items = roles.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/RolesPage.tsx:111 | const playbookItems = (playbooks.data?.fact?.items ?? []).map((item) => ({ | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/RolesPage.tsx:126 | setWarnings(result.fact?.warnings ?? []); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/RolesPage.tsx:138 | setWarnings(result.fact?.warnings ?? []); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/RolesPage.tsx:333 | return result.fact.warnings ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/RolesPage.tsx:370 | return result.fact.warnings ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/RolesPage.tsx:475 | value={(role.preset_subscriptions ?? []).join(" / ") &#124;&#124; null} | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/SectorsPage.tsx:60 | const rows = fact?.boards ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/SubscriptionsPage.tsx:18 | const agents = agentsQuery.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/WatchlistPage.tsx:50 | () => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/WatchlistPage.tsx:54 | const items = watch.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/WatchlistPage.tsx:61 | for (const quote of quotesQuery.data?.fact?.items ?? []) { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/WatchlistPage.tsx:67 | const missing = quotesQuery.data?.fact?.missing ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAccountsPage.tsx:91 | for (const user of users.data?.items ?? []) { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAccountsPage.tsx:94 | for (const agent of agents.data?.items ?? []) { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAccountsPage.tsx:145 | const items = (accounts.data?.items ?? []).filter((account) => { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAccountsPage.tsx:252 | agents={agents.data?.items ?? []} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAccountsPage.tsx:334 | {(principals.data?.items ?? []).map((principal) => ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAdminsPage.tsx:88 | const roles = admins.data?.roles ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAdminsPage.tsx:89 | const items = admins.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:157 | const roleItems = roles.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:158 | const playbookItems = playbooks.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:195 | groups.set(key, [...(groups.get(key) ?? []), option]); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:672 | const items = runs.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:888 | const items = audit.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:1055 | const items = keys.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAgentsPage.tsx:1291 | const items = agents.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminAuditPage.tsx:133 | const items = audit.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminConfigPage.tsx:191 | const items = config.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminConfigPage.tsx:192 | const groups = ["", ...(config.data?.groups ?? [])]; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminConfigPage.tsx:193 | const hardcoded = config.data?.hardcoded ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContestsPage.tsx:88 | forbidden: (params.forbidden ?? []).join(", "), | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminContestsPage.tsx:409 | const items = query.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContestsPage.tsx:542 | const items = list.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextSessionPage.tsx:209 | () => buildPromptBlocks(prompt.content ?? "", toPromptSections(prompt.sections ?? [])), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextSessionPage.tsx:311 | <SectionTable sections={prompt.sections ?? []} totalChars={prompt.content_chars} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextSessionPage.tsx:469 | {JSON.stringify(events.data?.items ?? [], null, 2)} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextSessionPage.tsx:506 | const staticList = staticFrom ? staticSections(staticFrom.sections ?? []) : []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextSessionPage.tsx:753 | const turns = session.data?.turns ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminContextTab.tsx:163 | const items = list.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:77 | const agentRows = agents.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:81 | const billed = (costs.data?.items ?? []).reduce((total, item) => total + item.total_tokens, 0); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:82 | const unmeasured = (costs.data?.items ?? []).reduce((total, item) => total + item.unmeasured_runs, 0); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:83 | const failingTasks = (tasks.data?.items ?? []).filter((task) => task.last?.state === "error"); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:117 | )) : <div className="flex items-center gap-2 py-2 text-sm"><Badge variant="secondary">正常</Badge><span className="text-muted-foreground">没有最近执行失败的任务 · {(tasks.data?.items ?? []).filter((task) => task.running).length} 个正在运行</span></div>} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:146 | {events.isLoading ? <LoadingRows /> : events.isError ? <p className="text-sm text-destructive">事件流暂不可用</p> : (events.data?.items ?? []).map((event) => ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:164 | {costs.isLoading ? <LoadingRows /> : costs.isError ? <p className="text-sm text-destructive">成本数据暂不可用</p> : (costs.data?.items ?? []).filter((item) => item.total_tokens > 0).slice(0, 6).map((item) => ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDashboardPage.tsx:172 | {!costs.isLoading && !costs.isError && !(costs.data?.items ?? []).some((item) => item.total_tokens > 0) ? <p className="py-2 text-sm text-muted-foreground">今日暂无记账用量</p> : null} | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDataHealthPage.tsx:267 | const tables = sortTables(data?.tables ?? []); | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDataHealthPage.tsx:268 | const anomalies = data?.anomalies ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDataHealthPage.tsx:591 | <OutcomeList outcomes={dialog?.result ?? dialog?.plan ?? []} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDataHealthPage.tsx:592 | <SkippedList items={dialog?.skipped ?? []} /> | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:126 | const chain = (item.effective.degradation ?? []) as string[]; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:165 | degradation: [...((item.effective.degradation ?? []) as string[])], | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:307 | const items = endpoints.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:310 | const sources = endpoints.data?.sources ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:311 | const running = scheduler.data?.scheduler?.running ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminDatasourcesPage.tsx:358 | const options = editing.limits.degradation?.options ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminEventsPage.tsx:203 | const items = events.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminEventsPage.tsx:556 | const items = deadLetters.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminEventsPage.tsx:808 | const items = subscriptions.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminEventsPage.tsx:1074 | const bucket = map.get(item.group) ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminEventsPage.tsx:1410 | const bucket = map.get(item.group) ?? []; | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminNotificationsPage.tsx:183 | const rows = list.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminPromptTab.tsx:214 | const items = list.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminPromptTab.tsx:514 | () => buildPromptBlocks(detail.content ?? "", detail.sections ?? []), | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminPromptTab.tsx:589 | {(detail.sections ?? []).map((section: AdminPromptSection) => { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminPromptTab.tsx:739 | {(diff.sections ?? []).map((section) => ( | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminRiskPage.tsx:159 | const entries = config.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminRiskPage.tsx:188 | const breakers = data?.breakers ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminStrategyPage.tsx:281 | const roleItems = roles.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminStrategyPage.tsx:282 | const playbookItems = playbooks.data?.fact?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminStrategyPage.tsx:337 | setNotice((data.fact?.warnings ?? []).join("；")); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminStrategyPage.tsx:359 | setNotice((data.fact?.warnings ?? []).join("；")); | 可选业务字段 / 成功结果 / 本地分组初值 |
| frontend/src/pages/admin/AdminTasksPage.tsx:204 | const items = tasks.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminTasksPage.tsx:205 | const rows = history.data?.items ?? []; | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
| frontend/src/pages/admin/AdminUsersPage.tsx:138 | const items = (users.data?.items ?? []).filter((user) => { | 查询错误在渲染分支处理；空集合只供正常显示或派生计算 |
