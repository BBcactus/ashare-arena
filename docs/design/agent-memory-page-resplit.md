---
title: Agent 记忆页信息架构重构（立场/计划/议程拆出 + 记忆页拆分 + 月历放大）
aliases: [agent-memory-page-resplit, 记忆页重构, 记忆页拆分, 月历放大, 立场卡片, 活着的计划, 惦记的事, 记忆文件 tab, 图谱 tab]
status: draft
updated: 2026-12-06
tags: [domain/agent, domain/frontend, doc/design, doc/memory, doc/information-architecture]
code_anchor: [backend/app/agent/api/admin_agent_routes.py, backend/app/identity/api/user_routes.py, backend/app/agent/application/feed.py, backend/app/agent/application/memory_graph.py, backend/app/agent/application/memory_files.py, backend/app/agent/infrastructure/models.py, frontend/src/pages/AgentDetailPage.tsx, frontend/src/pages/CalendarPage.tsx, frontend/src/admin-v2/pages/agents/tabs/Memory.tsx, frontend/src/components/agents/agent-feed.tsx, frontend/src/components/agents/agent-memory-graph.tsx, frontend/src/components/agents/agent-dynamic.tsx, frontend/src/components/calendar/calendar-month.tsx, frontend/src/components/calendar/calendar-day-panel.tsx, frontend/src/lib/agent-tabs.ts, frontend/src/lib/memory-graph.ts, frontend/src/App.tsx]
---

# Agent 记忆页信息架构重构

## 0. 一句话与 owner 反馈

**一句话：把「记忆」从「当前状态 + 文件 + 图谱」的混合体，拆成纯知识资产（记忆文件 / 图谱）；立场、活着的计划、惦记的事作为「当前状态」卡片回到「动态」与「月历」，图谱详情从内嵌 tab 改成可深链的独立页面，同时把月历格子的收益显示放大到不截断。**

owner 2026-12-06 在 `/me/agents/30d68690-...`（awu-alpha）看到记忆页混入「立场」「活着的计划」「惦记的事」，提出五点（转述）：

1. 「立场」不是记忆，改到「月历」/「动态」；
2. 「活着的计划」「惦记的事」也不是记忆，改到「动态」+「月历」；
3. 这些内容新增卡片展示；
4. 「月历」放大一点，现在收益显示不全；
5. 记忆页改为「记忆文件独立 tab」+「图谱独立 tab」，「详情」不独立成 tab，改成点击跳转页面。

本文件只做现状盘点与落地方案，不改业务代码。

---

## 1. 现状盘点（file:line）

### 1.1 后端：两个「记忆」口径

**owner 侧（JWT）**

- `backend/app/identity/api/user_routes.py:506-515` `GET /my/agents/{agent_id}/memory` → `GetAgentMemory`。
- `backend/app/agent/application/feed.py:194-315` 的 payload 是五块混合：
  - `desk`（`feed.py:290-297`）：`thesis / watchlist / open_questions / constraints / last_review / updated_at`，来源 `desk` 表（`backend/app/agent/infrastructure/models.py:30-51`）。
  - `plans`（`feed.py:298-312`）：只取 `OPEN_PLAN_STATUSES`（未结束），带 `history`，来源 `plan` 表（`models.py:95-128`）。
  - `agenda`（`feed.py:280-287`）：`due` 在前、`pending` 其次、`done` 倒序收尾；每条带 `result_note_id` / `result` / `completed_at`，来源 `agenda_item` 表（`models.py:52-75`）。
  - `agenda_totals`（`feed.py:230-234`）：独立 `count(*)` 的 `open/closed`，因为列表被 `MEMORY_AGENDA_LIMIT` 截断。
  - `notes`（`feed.py:240`）：只有 `{count}`，来源 `note` 表（`models.py:76-94`）。
- 同一路由文件还有三个「纯记忆」接口：
  - `user_routes.py:518-531` `GET /memory/files` → `ListMemoryFiles`；
  - `user_routes.py:534-540` `GET /memory/file?path=` → `ReadMemoryFile`；
  - `user_routes.py:543-557` `GET /memory/graph?status=` → `GetMemoryGraph`。
- 图谱与文件同源：`backend/app/agent/application/memory_graph.py:61-70` 先从 `list_memory_files` 取 `agent_memory_file` 快照，再解析 frontmatter 与 `[[link]]`；`memory_files.py:47-70` 的列表/全文也读 `agent_memory_file`。**两者都是服务端快照，不是本地文件**。

**管理后台侧（Cookie）**

- `backend/app/agent/api/admin_agent_routes.py:1150-1243` `GET /admin/agents/{agent_id}/memory`，同样返回 `desk/agenda/notes/plans`，但字段比 owner 少：没有 `agenda_totals`、`agenda[].result`、`agenda[].completed_at`、`plans[].history`。这是已存在的前后端契约分叉，重构共享组件时要显式处理。
- `admin_agent_routes.py:1246-1265` 图谱、`1268-1279` 文件全文，与 owner 侧同源。

### 1.2 前端「记忆」tab 实际渲染

`frontend/src/pages/AgentDetailPage.tsx:299-301` 的 `memory` tab 直接渲染 `AgentMemory`（`frontend/src/components/agents/agent-feed.tsx:426-853`）。它从上到下是：

1. **记忆图谱卡片**（`agent-feed.tsx:504-549` 外壳 + `agent-memory-graph.tsx:103-370`）：
   - 内层 4 个 tab：`图谱 / 标签墙 / 列表 / 详情`（`agent-memory-graph.tsx:139-144`）；
   - 数据来自 `/memory/graph`（节点 + 边 + 标签）与 `/memory/file`（详情正文）；
   - 点任意主题卡片/行调用 `openTopic`，把内层 tab 切到 `detail`（`agent-memory-graph.tsx:127-130`）。
2. **立场卡片**（`agent-feed.tsx:504-549`）：`desk.thesis`（Markdown）、`watchlist` 徽章、`open_questions` 列表、更新时间、`last_review`、`判断 N 条`。
3. **「活着的计划」卡片**（`agent-feed.tsx:551-583`）：未结束 `plans` 列表，状态徽章、24h 内变更点、到期日。
4. **「惦记着的事」卡片**（`agent-feed.tsx:587-634`）：未结 `agenda` 列表 + 「标记完成」按钮；已收尾折叠在 `636-687`。
5. **记忆文件卡片**（`agent-feed.tsx:384-400` → `agent-memory-details.tsx:118-170`）：`/memory/files` 快照列表，按「工作区文件 / 主题记忆 · memory/」分组，点开走 `AgentRecordSheet` 预览 `/memory/file`。
6. **详情抽屉**（`agent-feed.tsx:725-850`）：计划/议程的完整字段，`AgentRecordSheet` 右侧抽屉。

**结论：当前「记忆」tab = 图谱 + 立场 + 计划 + 议程 + 记忆文件 + 详情抽屉，信息密度过高，且把「知识资产」与「当前状态」混在一起。**

### 1.3 前端「动态」tab

`frontend/src/components/agents/agent-dynamic.tsx:70-137`：

- 顶部是筛选按钮（`DYNAMIC_FILTERS`）与 `列表 / 月历` 视图切换（`agent-dynamic.tsx:84-127`）。
- `view === "list"` → `AgentDynamicList`（`:139-346`）：按日期分组的合流时间线，行类型 `run / skip / note`（`rowKey` `:348-353`），每行可展开、可开完整记录抽屉。
- `view === "calendar"` → 直接复用 `CalendarPage`（`:129-131`）。
- 动态 tab **目前没有**立场/计划/议程卡片；计划与议程只在月历的某一天里以条目形式出现。

### 1.4 月历视图

- 入口：`/calendar` 页与 agent 详情页 `?tab=dynamic&view=calendar` 共用 `CalendarPage`（`frontend/src/pages/CalendarPage.tsx:35-234`）。
- 布局：`CalendarPage.tsx:182` 在 `xl` 断点切成 `minmax(0,400px) + 1fr` 两栏；左栏月历、右栏当日详情。
- 月历格子：`frontend/src/components/calendar/calendar-month.tsx:46-56` 7 列、`gap-1`；格子是 `Button`，`min-h-14 sm:min-h-16`、`p-1.5`（`:79-83`）。
- 收益：`calendar-month.tsx:104-120`，`formatRatioPct(pnl)` 或 `¥${formatSignedAmount(pnl)}`，样式 `text-[10px]` + `truncate`。`formatRatioPct` 默认 2 位小数（`frontend/src/lib/format.ts:25-35`），`formatSignedAmount` 会压成万/亿（`:60-71`）。
- 当日详情：`frontend/src/components/calendar/calendar-day-panel.tsx:32-77` 按 `owner_agenda / plan / note / agenda / wake / memo` 分组（`calendar-entry-card.tsx:66-121`），每类一张卡，长文进弹窗（`calendar-entry-card.tsx:217-224`）。

**收益显示不全的根因**：`xl` 下月历固定 400px，7 列减去 gap 与 `p-1.5` 后每格约 50px；`-12.34%` 在 10px 字号下约 42px，金额模式 `+1.23万` 约 40px，遇到负号/千分位就溢出，而 `truncate` 直接省略。不是数据缺失，是列宽与字号不够。

### 1.5 立场 / 计划 / 议程 / 笔记当前出现在哪些 tab

| 数据 | 记忆 tab | 动态 tab | 月历 |
|---|---|---|---|
| 立场 `desk` | ✅ 卡片（`agent-feed.tsx:504-549`） | ❌ | ❌ |
| 计划 `plan` | ✅ 「活着的计划」卡片（`:551-583`） | ❌ | ✅ 作为当天条目（`calendar-entry-card.tsx:76-84`） |
| 议程 `agenda_item` | ✅ 「惦记着的事」+ 已收尾（`:587-687`） | ❌ | ✅ 作为当天条目（`calendar-entry-card.tsx:94-102`） |
| 笔记 `note` | 只显示条数（`:544`） | ✅ 时间线行（`agent-dynamic.tsx:702-742`） | ✅ 作为当天条目（`calendar-entry-card.tsx:85-93`） |
| 记忆文件 / 图谱 | ✅ | ❌ | ❌ |

### 1.6 agent 详情页 tab 清单与路由

- 顶层 tab 单一来源：`frontend/src/lib/agent-tabs.ts:9-18` → `概览 / 动态 / 订阅 / 工具 / 渠道 / 记忆 / 任务 / 产出`。
- tab / view / filter **全部进 URL search params**（`AgentDetailPage.tsx:103-144`）：`?tab=dynamic&view=calendar&filter=...`；旧 `?tab=events|actions|notes|calendar` 由 `legacyAgentTabRedirect` 重写到新位置（`agent-tabs.ts:48-67`）。
- 路由：`frontend/src/App.tsx:117` `/me/agents/:agentId` → `AgentDetailPage`；`:112` `/me/agents` 列表；`:120` `/me/accounts/:accountId` 是「列表 → 详情页」的现成范式。
- 管理后台：`frontend/src/pages/admin/AdminAgentsPage.tsx:1164-1175` 12 个 tab，`memory` 在 `:1173`；`AdminAgentMemoryTab`（`AdminAgentMemoryTab.tsx:35-49`）同样是「图谱 + 立场/议程/笔记/计划卡片」的混合体。

### 1.7 现成「列表 → 独立详情页」先例

- `/me/accounts` → `/me/accounts/:accountId`（`App.tsx:118-120`，`AccountDetailPage.tsx:217` 用 `PageHeader back={{ to: "/me/accounts", label: "返回账户列表" }}`）。
- `/arena` → `/arena/:contestId`（`App.tsx:105-106`）。
- `/market/stocks` → `/market/stock/:code`（`App.tsx:93-94`）。
- `PageHeader` 的 `back` 支持 `{ to, label }`（`frontend/src/components/layout/page-header.tsx:4-18`），独立页面直接复用，无需新组件。

**结论：项目里已有成熟的「列表点开跳独立页面 + 页头返回」范式，图谱详情按它做即可，不需要引入新依赖。**

---

## 2. 数据分类结论

### 2.1 三类数据

| 类别 | 回答的问题 | 数据 | 存储 | 变化特征 |
|---|---|---|---|---|
| **记忆（memory）** | 它现在**知道什么** | `memory/*.md` 主题文件、`SOUL.md / AGENTS.md / MEMORY.md` 工作区文件、由 frontmatter + `[[link]]` 解析出的图谱 | `agent_memory_file` | 上传/版本化，可跨天复用，有主题/标签/互引 |
| **当前状态（current state）** | 它现在**想做什么 / 还欠什么** | 立场 `desk`、活着的计划 `plan`、惦记的事 `agenda_item`（未结） | `desk` / `plan` / `agenda_item` | 随状态机变化，有明确的关闭/收尾动作 |
| **动态（timeline）** | 它**做过什么 / 发生过什么** | 唤醒 run、未叫醒 skip、笔记 `note`、已收尾议程、已执行/已失效计划 | `run_record` / `note` / `agenda_item` / `plan` | 时间序列，只追加 |

### 2.2 边界判定

1. **「记忆」是知识资产，不是当前快照。** 判据：能否脱离「此刻」被未来复用、是否有主题/标签/互引、是否由文件承载。`memory/*.md` 与图谱符合；`desk/plan/agenda` 不符合——它们是「现在要做什么」，关掉就没了。
2. **「当前状态」是可关闭的意图。** `desk` 是当前立场与观察面，`plan` 是未走完的计划状态机，`agenda_item` 是未结的惦记；三者都有「更新/收尾」动作，属于动态页的状态区，不属于记忆。
3. **「笔记」是判断留痕，归动态时间线。** `note` 已经有 `subject/claim/evidence/confidence/as_of`，`agent-dynamic.tsx` 已把它混入按时间倒序的流水；记忆页不应再单独展示「判断 N 条」。
4. **已收尾/已失效的是历史。** `done` 议程、`executed/closed/dropped` 计划不再进「当前状态」卡，只在动态时间线或月历的历史条目里出现；这与 `feed.py:197-199` 的既有口径一致。
5. **服务端快照口径不变。** 记忆文件与图谱都读 `agent_memory_file`，不是 listener 本机文件；本次拆分不改变数据来源，只改展示位置。

### 2.3 术语对齐（建议补进 `docs/glossary.md`）

- **记忆（memory）**：agent 以 `memory/*.md` 承载、可被图谱索引的知识资产；`desk/plan/agenda` 不是记忆。
- **当前状态（current state）**：立场 + 未结计划 + 未结议程的当前快照，随状态机关闭。
- **动态（timeline）**：唤醒、未叫醒、笔记、已收尾事项的时间序列。

> 现有 `GetAgentMemory` 的 docstring 写「它现在『记得』什么——不是历史，是当前快照」（`feed.py:195`），本次重构后应改为「当前状态快照」，避免继续把状态叫成记忆。

---

## 3. 五点诉求落地方案

### 3.1 目标信息架构

```
/me/agents/:agentId
├─ 概览
├─ 动态
│  ├─ 当前状态：立场 / 活着的计划 / 惦记的事      ← 新增卡片
│  └─ 列表时间线 | 月历（月历上方同样有当前状态摘要）
├─ 订阅
├─ 工具
├─ 渠道
├─ 记忆
│  ├─ 记忆文件（快照列表 + 预览）
│  └─ 图谱（图谱 / 标签墙 / 列表；点主题 → 独立详情页）
├─ 任务
└─ 产出
```

顶层 tab 仍保持 8 个（`agent-tabs.ts:9-18` 不动），「记忆文件 / 图谱」作为记忆 tab 的**内层两个 tab**。理由：顶层已经 8 个，再加两个会挤；owner 的原话也可以理解为「记忆页里不要再混卡片，分成文件和图谱两屏」。如果 owner 坚持把它们升为顶层 tab，改动只是把内层 tab 提到 `AGENT_TABS`，成本更低，但不是推荐项。

### 3.2 记忆页：记忆文件 tab + 图谱 tab（诉求 5 前半）

**新增 `frontend/src/components/agents/agent-memory-tab.tsx`**：

- 内层 `Tabs` 两项：
  - `files`（记忆文件）：直接渲染现有 `MemoryFilesCard`（`agent-memory-details.tsx:118-170`）+ `AgentRecordSheet` 预览（`agent-feed.tsx:384-400` 的 `AgentMemoryFiles` 可整体搬过来）。
  - `graph`（图谱）：渲染改造后的 `AgentMemoryGraphPanel`。
- 默认 tab 建议 `files`（先看文件清单）还是 `graph`（先看关系）？推荐 `files`：文件是「有什么」的事实，图谱是「怎么连」的派生；先事实后关系。URL 用 `?tab=memory&view=files|graph` 记录，刷新可恢复。
- 记忆 tab 不再渲染 `desk/plans/agenda` 与「判断 N 条」。

**改造 `agent-memory-graph.tsx`**：

- 去掉内层 `detail` tab（`:143`、`:292-367`），保留 `图谱 / 标签墙 / 列表` 三种视图；三种视图用同一排 `Button` 切换（与动态页的 `列表/月历` 视觉一致），不再用 `Tabs` 承载详情。
- `AgentMemoryGraphPanel` 增加 `onOpenTopic: (slug: string) => void` 与 `topicHref?: (slug: string) => string` 二选一（推荐 `onOpenTopic`，由页面决定跳转）。点主题卡片/行、点反向链接/出边都调用它。
- 选择高亮（`activeSlug`）在独立页场景下不再需要；如果保留，用 `?topic=` 回显，避免退化成页内状态。
- 状态筛选（全部/现行/归档/过时）与图例保持不变。

### 3.3 图谱详情：从内嵌 tab 改成独立页面（诉求 5 后半）

**新增路由**（`frontend/src/App.tsx`）：

```tsx
<Route path="/me/agents/:agentId/memory/topic/:slug" element={<AgentMemoryTopicPage />} />
```

管理后台对应加 `admin/agents/:agentId/memory/topic/:slug`（如果管理后台也采用同样的详情页；见 §4 的管理后台范围）。

**新增 `frontend/src/pages/AgentMemoryTopicPage.tsx`**（owner 与管理后台共用，鉴权客户端通过 props 注入）：

- 数据：
  1. `client.loadGraph(agentId)`（**不带 status 过滤**）拿到全量节点，`nodeBySlug(graph, slug)` 解析出 `path`；
  2. `client.loadFile(agentId, node.path)` 取正文；
  3. 找不到节点时给出 `EmptyState`（「主题不存在或已被归档」+ 返回记忆页）。
- 渲染：
  - `PageHeader`：标题 = `node.title`，`back={{ to: backTo, label: "返回记忆" }}`，badges = 状态徽章 + 标签；
  - 元信息行：`path`、`更新 {formatRecordTime(node.updated)}`、互引数；
  - `Card` + `Markdown` 渲染 `file.content`；
  - 「引用了它 / 它引用了」两组按钮，点击跳到同 agent 的另一个 topic 页面（`navigate(\`.../memory/topic/${slug}\`)`）；
  - 错误/加载态复用 `ErrorState` / `Skeleton`。
- 返回状态：
  - 从图谱页进入时，URL 带 `?view=graph|tags|list&status=active|archived|outdated`；页面把这两个值原样拼进 `backTo`，返回后视图与筛选不丢。
  - 直接刷新详情 URL 也能独立工作（graph 全量拉取，不依赖上一页缓存）。
- 为什么用独立路由而不是 `?topic=`：项目已有 `/me/accounts/:accountId`、`/arena/:contestId` 先例；独立路由能分享、能刷新、能返回，符合 owner「跳转页面」的原话。`?topic=` 只作为不想加路由时的备选，不作为推荐。

### 3.4 立场 / 计划 / 议程：新增卡片，放到动态 + 月历（诉求 1/2/3）

**新增 `frontend/src/components/agents/agent-state-cards.tsx`**，从 `agent-feed.tsx` 抽取三张卡与两个详情抽屉：

- `AgentCurrentStateCards({ agentId, compact = false, onOpenList? })`
  - 数据仍用 `useAgentMemory(agentId)`（`frontend/src/lib/user-queries.ts:193-198`），接口不变。
  - 三张卡：
    - `DeskCard`：立场正文（Markdown）、`watchlist` 徽章、`open_questions` 列表、更新时间、`last_review`；「查看完整立场」开 `AgentRecordSheet`（沿用 `agent-feed.tsx:504-549` 的内容）。
    - `PlansCard`：「活着的计划」，状态徽章、24h 变更点、到期日；点行开计划详情（沿用 `agent-feed.tsx:743-807` 的 `PlanDetailFields` + 状态变化）。
    - `AgendaCard`：「惦记着的事」，未结在前、已收尾折叠；「标记完成」沿用 `useCloseAgentAgenda`（`agent-feed.tsx:489-500`、`:689-723` 的 Dialog 可整体搬）。
  - `compact` 模式：每类只显示前 3 条、隐藏长正文，给月历上方用；`onOpenList` 提供「查看全部」跳到动态列表。
  - 全空时只渲染一个 `EmptyState`（「agent 还没有写下立场或计划」），不摆三张空卡。
- **动态列表视图**：`agent-dynamic.tsx:129-134` 在 `AgentDynamicList` 上方渲染 `<AgentCurrentStateCards agentId={agentId} />`。
- **动态月历视图**：`agent-dynamic.tsx:129-131` 在 `<CalendarPage agentId={agentId} />` 上方渲染 `<AgentCurrentStateCards agentId={agentId} compact onOpenList={() => onViewChange("list")} />`。这样「立场/计划/议程」在月历视图也常驻可见，不依赖某一天是否有条目；某一天的 `plan/agenda` 条目仍由 `CalendarDayPanel` 负责（`calendar-day-panel.tsx:32-77`），两者不重复：上方是「当前未结」，下方是「这一天发生了什么」。
- **记忆 tab**：删除 `agent-feed.tsx:504-687` 的立场/计划/议程卡片与「判断 N 条」，记忆 tab 只留 §3.2 的文件/图谱。

**关于笔记**：owner 没有要求把笔记移出记忆，但笔记本来就在动态时间线（`agent-dynamic.tsx:702-742`），记忆页只显示条数没有信息量。本次删掉记忆页的「判断 N 条」，笔记继续只在动态出现；顶部筛选已有「全部/人工指令/…」但没有「笔记」档，如果 owner 需要，可后续在 `DYNAMIC_FILTERS` 加一档 `note`，不属于本次五点。

### 3.5 月历放大与收益显示（诉求 4）

**根因**：`CalendarPage.tsx:182` 在 `xl` 下把月历固定为 400px，`calendar-month.tsx:104-120` 的收益又是 `text-[10px] + truncate`；7 列后每格约 50px，`-12.34%` / `+1.23万` 都会溢出被省略。

**改法（只动样式与断点，不动数据）**：

1. `CalendarPage.tsx:182` 的栅格从
   `xl:grid-cols-[minmax(0,400px)_minmax(0,1fr)]`
   改为
   `lg:grid-cols-[minmax(0,560px)_minmax(0,1fr)] 2xl:grid-cols-[minmax(0,640px)_minmax(0,1fr)]`。
   - `lg` 起两栏，日历 560px：每格约 76px，`-12.34%`（约 42px）与 `+1.23万`（约 40px）都能放下；
   - `2xl` 再放大到 640px，每格约 87px；
   - `<lg` 仍单栏全宽，手机不破版。
2. `calendar-month.tsx:79-83` 的格子高度从 `min-h-14 sm:min-h-16` 提到 `min-h-16 sm:min-h-20`，给「日期 + 收益 + 圆点」三行留够垂直空间。
3. `calendar-month.tsx:106-120` 的收益样式：
   - `text-[10px]` → `text-[10px] sm:text-[11px] leading-tight`；
   - 保留 `tabular-nums`；
   - `truncate` 保留作兜底，但把 `title` 已有完整值，鼠标悬停仍可看全；
   - 金额模式继续用 `formatSignedAmount`（已压万/亿），不新造格式化函数。
4. 如果 owner 仍觉得不够大，再加一个「放大」按钮：`Dialog` + `max-w-5xl` 内复用 `CalendarMonth`，不改数据结构；本次先做列宽与字号，避免过度设计。
5. 顶部 `/calendar` 页与 agent 详情页共用 `CalendarPage`，一处改动两处受益。

**验收口径**：在 1280 / 1440 / 1920 宽度下，`-12.34%` 与 `+1.23万` 完整显示、无省略号；375 宽度无横向滚动；当日详情（`CalendarDayPanel` 的两种收益口径）保持完整。

---

## 4. 后端是否要动

### 4.1 结论：本次纯前端拆分，后端接口不改

五点诉求都可以在现有接口上完成：

- 记忆文件 → `/memory/files` + `/memory/file`；
- 图谱 → `/memory/graph` + `/memory/file`；
- 当前状态 → `/memory`（`desk/plans/agenda`）；
- 月历 → `/calendar` 与 `/calendar/portfolio`（已有）。

不改接口的理由：

1. 唯一消费者是我们自己的前端，没有外部兼容压力；
2. 拆接口会牵动 owner + admin 两套路由、`docs/api-reference.md`、测试与 `check_docs`，收益只是命名更干净；
3. 语义边界可以先用前端命名（`useAgentState` / `AgentState`）落地，后端等下一次契约变更再一起改。

### 4.2 建议的后续（不阻塞本次）

1. **接口语义化**：新增 `GET /my/agents/{id}/state` 与 `GET /admin/agents/{id}/state`，返回现有 `desk/plans/agenda/agenda_totals/notes`；`/memory` 保留为兼容别名，一个版本后删除。同步 `docs/api-reference.md`。
2. **管理后台契约对齐**：`admin_agent_routes.py:1150-1243` 补齐 `agenda_totals`、`agenda[].result`、`agenda[].completed_at`、`plans[].history`，让 owner 与 admin 共用同一套卡片组件；否则 admin 只能降级展示。
3. **管理后台信息架构**：`AdminAgentMemoryTab.tsx:35-49` 同样拆成「记忆文件 / 图谱」，把 `DeskMemoryCards`（`:51-154`）迁到管理后台「概览」tab 或新的「当前状态」区。admin 没有「动态」tab，迁移目标建议是「概览」，不新增 tab。
4. **文档**：`docs/glossary.md` 补「记忆 / 当前状态 / 动态」三条；`docs/agent-memory.md` 若描述页面结构，同步更新；`docs/changelog.md` 追加交付记录。

> 如果 owner 希望这次就连后端一起拆，建议单独一个切片做 4.2.1 + 4.2.2，不塞进前端重构，避免一次改动同时动契约与布局。

---

## 5. 文件级改动清单

### 前端（owner）

| 文件 | 动作 | 说明 |
|---|---|---|
| `frontend/src/components/agents/agent-state-cards.tsx` | 新增 | 立场 / 活着的计划 / 惦记的事三张卡 + 详情抽屉 + 完成议程对话框，从 `agent-feed.tsx` 抽取 |
| `frontend/src/components/agents/agent-memory-tab.tsx` | 新增 | 记忆文件 / 图谱两个内层 tab |
| `frontend/src/pages/AgentMemoryTopicPage.tsx` | 新增 | 图谱主题独立详情页（owner / admin 共用，`client` + `backTo` 注入） |
| `frontend/src/components/agents/agent-memory-graph.tsx` | 改 | 去掉 `detail` tab；新增 `onOpenTopic`；图谱/标签墙/列表改视图切换 |
| `frontend/src/components/agents/agent-feed.tsx` | 改 | 删除 `AgentMemory` 混合组件中的立场/计划/议程/判断数；`AgentMemoryFiles` 可迁到 memory tab |
| `frontend/src/components/agents/agent-dynamic.tsx` | 改 | 列表视图顶部渲染 `AgentCurrentStateCards`；月历视图顶部渲染 `compact` 版 |
| `frontend/src/pages/CalendarPage.tsx` | 改 | 栅格断点 400px → 560/640px |
| `frontend/src/components/calendar/calendar-month.tsx` | 改 | 格子高度、收益字号与断点 |
| `frontend/src/App.tsx` | 改 | 新增 `/me/agents/:agentId/memory/topic/:slug` 路由 |
| `frontend/src/lib/agent-tabs.ts` | 改 | 如需给记忆内层 `view=files|graph` 做白名单，加常量与解析函数 |
| `frontend/src/lib/user-queries.ts` | 可选 | `useAgentMemory` 重命名为 `useAgentState`（保留旧名别名），语义对齐 |
| `frontend/src/lib/user-auth.ts` | 可选 | `AgentMemory` 类型重命名为 `AgentState`（保留 `export type AgentMemory = AgentState`） |

### 管理后台（可选，phase 2）

| 文件 | 动作 | 说明 |
|---|---|---|
| `frontend/src/pages/admin/AdminAgentMemoryTab.tsx` | 改 | 拆文件/图谱；`DeskMemoryCards` 迁出 |
| `frontend/src/pages/admin/AdminAgentsPage.tsx` | 改 | 概览 tab 渲染当前状态卡；详情路由 |
| `backend/app/agent/api/admin_agent_routes.py` | 改 | 补齐 payload 字段（4.2.2） |

### 文档

| 文件 | 动作 |
|---|---|
| `docs/glossary.md` | 补「记忆 / 当前状态 / 动态」 |
| `docs/api-reference.md` | 若做 4.2.1，补 `/state` 路由 |
| `docs/agent-memory.md` | 若描述页面结构，同步记忆页拆分 |
| `docs/changelog.md` | 追加交付记录（append-only） |

---

## 6. 分片建议与依赖

| 切片 | 内容 | 依赖 | 可独立交付 |
|---|---|---|---|
| **C（先做，快速见效）** | 月历列宽/字号 + 动态月历上方 `compact` 当前状态卡 | 无（卡片可先内联，后续抽组件） | ✅ |
| **A（核心）** | 抽取 `AgentCurrentStateCards`；动态列表顶部渲染；记忆 tab 删除三张卡与判断数 | 无 | ✅ |
| **B（记忆页拆分）** | 记忆 tab 拆文件/图谱；去掉图谱详情 tab；新增 topic 独立页与路由 | 依赖 A（记忆 tab 已腾空） | ✅ |
| **D（文档 + 管理后台）** | glossary / api-reference / changelog；admin 对齐 | 依赖 A/B | 可拆 |

推荐顺序：**C → A → B → D**。C 是 owner 最直观的「月历放大」，A 解决「混在一起」，B 解决「详情 tab」，D 收尾。

每个切片都要能单独跑门禁、单独提交；不要一次改完再验证。

---

## 7. 门禁与验收标准

### 7.1 门禁命令

```bash
cd frontend && npm run typecheck && npm run lint && npm test && npm run build
cd backend && python -m pytest && python -m ruff check .
cd .. && python scripts/check_docs.py
cd backend && python -m scripts.check_changelog_monotonic
```

### 7.2 验收清单（逐条对应五点）

1. **立场**：记忆 tab 不再出现立场卡片；动态列表与月历上方出现立场卡；`thesis/watchlist/open_questions/last_review/updated_at` 与现状一致。
2. **活着的计划 / 惦记的事**：记忆 tab 不再出现；动态列表与月历上方出现两张卡；未结在前、已收尾可折叠；「标记完成」仍能写结论并刷新。
3. **新增卡片**：三张卡有加载态、错误态、全空态；手机宽度不破版；不出现说明书式小字。
4. **月历放大**：1280/1440/1920 下收益完整；375 无横向滚动；当日详情两种收益口径仍在。
5. **记忆页拆分**：记忆 tab 只有「记忆文件 / 图谱」两个内层 tab；图谱只有「图谱 / 标签墙 / 列表」三种视图；点主题跳到 `/me/agents/:id/memory/topic/:slug`；刷新可恢复；返回后视图与筛选不丢。
6. **无回归**：动态时间线、筛选、月历、产出、任务等现有 tab 行为不变；旧 `?tab=notes|calendar` 重定向仍生效（`agent-tabs.ts:48-67`）。
7. **一致性**：只使用 `components/ui` 下的 shadcn 组件；颜色走 token；不新增依赖；中文文案与术语表一致。

### 7.3 手工验收路径

- `/me/agents/{id}?tab=memory&view=files` → 切图谱 → 点一个主题 → 详情页 → 浏览器返回 → 回到图谱原视图/筛选。
- `/me/agents/{id}?tab=dynamic` → 看到三张当前状态卡 → 切月历 → 卡片仍在（compact）→ 选一天看当日计划/议程。
- 1440 宽度看月历收益；375 宽度看是否横向滚动。
- 管理后台（若做 phase 2）`/admin/agents/{id}?tab=memory` 同样检查。

---

## 8. 风险与未决

1. **owner 的「改到月历」是二选一还是都要？** 本方案按「动态列表 + 月历上方摘要」都做；如果 owner 只要动态，月历上方可以去掉，成本更小。**建议 owner 确认一次。**
2. **记忆 tab 内层 tab vs 顶层 tab**：本方案是内层两个 tab（保持顶层 8 个）；如果 owner 要顶层独立，改成 `AGENT_TABS` 两项即可，不阻塞。
3. **管理后台是否同步**：本方案 owner 优先，admin 放 phase 2；如果要求一次对齐，需要先补 admin payload（4.2.2），否则卡片字段会缺。
4. **笔记的归属**：本次只删记忆页的「判断 N 条」，笔记继续在动态时间线；如果 owner 想把笔记也做成独立入口，需要另开需求。
5. **路由冲突**：`/me/agents/:agentId` 与 `/me/agents/:agentId/memory/topic/:slug` 是父子关系，React Router v6 会按具体度匹配；需确认 `AgentDetailPage` 不会作为父级 layout 吞掉子路由（当前是平级 `Route`，新增平级路由即可）。
6. **图谱状态筛选与详情返回**：详情页拉全量 graph 解析 slug，返回时靠 query 还原视图/筛选；如果用户直接分享带筛选的详情 URL，需接受「详情页本身不筛」的口径。
7. **`agent-feed.tsx` 中的 `AgentEvents/AgentActions/AgentNotes` 可能已是死代码**（只有 hooks 被动态页使用）；重构时顺手确认，若无人引用则一并删除，减少后续误改。
