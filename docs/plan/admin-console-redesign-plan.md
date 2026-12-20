---
title: 管理后台重构分阶段任务清单与 Parity 矩阵
aliases: [admin-console-redesign-plan, admin-v2-plan, 后台重构任务清单]
status: living
updated: 2026-12-21
tags: [doc/plan, domain/admin, domain/frontend]
code_anchor: frontend/src/App.tsx
---


# 管理后台重构分阶段任务清单与 Parity 矩阵

> 配套：[设计](../design/admin-console-redesign.md) · [现状审计](admin-console-audit-2026-12-21.md) · [开源调研](../design/admin-console-redesign-research.md)。
> 基线 `origin/develop` @ `5d19755b`（2026-12-21）。**本文档只是计划；任何 `T*` 任务在 §0 条件满足前不得开始。**

## 0. 硬性等待条件与派发规则

### 0.1 等待条件

1. **items 578–584 全部合并进 `develop` 之后**，才能开始任何 `T0.*` 及以后任务。这些任务可能改动旧 admin（`pages/admin/*`、`components/admin/*`、`lib/admin-api.ts`、`App.tsx`），提前开工会在同一批文件上冲突，也可能基于过时审计。
2. S0 开工前，执行 worker 先 `git fetch && git rebase origin/develop`，重跑审计里的计数命令（`grep`/`wc`，见审计 §5），确认 `pages/admin` 行数与路由无变化；有变化先更新审计文档（单独 docs PR）再按计划执行。
3. 上一阶段合入门禁：S1 依赖 S0 全部合并；S2 依赖 S0（可按文件并行，见 §0.2）；S3 依赖 S0；S4 依赖 S1–S3 全完；S5 依赖 S4 通过。
4. 阶段切换前**不得**把 `/admin` 默认入口切到 v2、不得删除/改名旧路由、不得让旧页依赖 v2 代码。

### 0.2 派发与合并规则

- 一个任务 = 一个 worker = 一个分支（`feature/admin-v2-<task-id>`）+ 一个 PR 到 `develop`。不合并、不反复 @codex review（与 owner 口径一致）。
- 每个 PR 必须保证旧 `/admin` 可构建、可打开（`npm run typecheck && npm run build` 绿、旧路由未动）；同时 `npm test && npm run lint` 绿。
- **文件归属**避免并行冲突：
  - `admin-v2/routes.tsx`：S0 一次性写全 24 条路由元数据（含 `implemented: false`）；后续页面 PR **不重写**该文件（发现权限点/标签错时仅改那一行）。
  - `admin-v2/page-registry.ts`：S0 建好空映射；每个页面 PR 只加自己那一行（`"accounts": () => import("./pages/accounts/AccountsPage")`）。
  - `admin-v2/routes.tsx` 中该页 `implemented: true`：页面 PR 同一行改动。
  - `admin-v2/ui/*`：S0 定稿后只允许 **向后兼容的 props 追加**；在页面 PR 里改 `ui/` 必须在 PR 描述单列「共享组件变更」；能不改就不改（页面内组合优先）。
  - `admin-v2/api/query-keys.ts` / `invalidate.ts`：每页 PR 只追加自己的命名空间与失效条目，冲突按顺序 rebase 解决。
  - 并行安全组合：S1 各页互不共享文件，可并行；S2 中 Agent 详情三个任务（T2.6→T2.7→T2.8）串行，其余可并行；S3 可并行。
- 每页 PR 必须同步本文件 §2 进度表该行状态（`未开始 → 进行中 → 已合并(PR#)`）与 §3 对应 parity 行的「差异」列（如实现时与计划有出入）。
- 文档门禁：改 `docs/**` 后跑 `python scripts/check_docs.py`（0 error 0 warning），改 `docs/changelog.md` 后跑 `(cd backend && python -m scripts.check_changelog_monotonic)`（以 `origin/develop` 标题集合为基线，少段落先 rebase）。实现类 PR 的交付记录在 `docs/changelog.md` 顶部追加一段，不改历史。本调研只提交文档（审计/调研/设计/计划 + README 登记 + changelog 一段），不动业务代码。

### 0.3 「旧 admin 不受污染」的可执行检查（S0 建、每个 PR 跑）

- `npm test` 中的 `admin-v2/__tests__/isolation.test.ts`：扫描 `admin-v2/**` 的 import，禁止 `@/pages/admin`、`@/components/admin`、`@/components/market`、`@/components/layout`；反向扫描 `pages/admin/**`、`components/admin/**`、`pages/AgentMemoryTopicPage.tsx`，在 S5 前禁止出现 `admin-v2`。
- `admin-v2` 只允许新增 `frontend/src/admin-v2/**` 目录与允许清单共享文件（`App.tsx`、`lib/admin-api.ts` 追加导出、`docs/**`、`admin-v2` 页面上的 `*.test.ts`）；新增 CSS 必须限定 `.admin-v2-root`。
- 不新增 `package.json` 依赖（`git diff origin/develop -- frontend/package.json frontend/package-lock.json` 为空）。

## 1. 阶段与任务

### S0 — 基础壳与设计系统（前置：578–584 全部合并）

| ID | 范围 | 涉及文件（全部在 `frontend/src/admin-v2/` 除非注明） | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|---|
| **T0.1** 路由元数据与权限抄录 | 从 `backend` 所有 `require_admin("…")` 抄出权限点全集；定义 24 条路由元数据（组/标签/图标/权限/面包屑父级/`implemented:false`）、`v2Path()`、`page-registry.ts` 空表 | `routes.tsx`、`paths.ts`、`page-registry.ts`、`api/permissions.ts`、`__tests__/routes-contract.test.ts` | — | 测试：path 唯一、v2Path 还原；每个 `permission` 属于后端权限点集合（测试内置抄录快照，注明来源文件:行号）；19 个侧栏项归 6 组；无 `implemented` 项不进侧栏 | 不写页面；不改 `admin-nav.ts` |
| **T0.2** 壳 + 挂载点 | `AdminShell`（Sidebar 分组/折叠/localStorage、Topbar、面包屑、SkipToMain、主题切换、用户菜单、退出、ErrorBoundary+RouteErrorPage、移动端 Sheet 侧栏）；`App.tsx` 增加 `/admin-v2/*` 懒加载挂载（旧 `/admin/*` 原样） | `App.tsx`（仅加一组路由）、`shell/*`、`ui/` 需的最小原语（sidebar 等） | T0.1 | typecheck/build 绿；旧 `/admin` 打开与行为不变；`/admin-v2` 在未登录时被守卫拦截（T0.3 合并后）；1440/1280/1024/375 壳不破版；侧栏折叠状态刷新保留；`ErrorBoundary` 单页崩溃不白屏 | 不写业务页面；不做多布局/多标签页；不改 `components/layout/*` |
| **T0.3** 守卫 + 登录 + 错误页 | `RequireAdminV2`（复用 `adminMeQueryOptions`；401→登录页 `?next=` 保留 path+search；403→`/admin-v2/403`；5xx/断网→连接失败页；`must_change_password`→强制改密）；v2 `LoginPage`（显示密码、`adminErrorMessage`、429 `Retry-After` 倒计时、`?next=` 站内校验、改密后 `?changed=1`）；`ForbiddenPage`/`NotFound`/`RouteErrorPage`/`ConnectionError` 由 `StatePage` 统一 | `shell/RequireAdminV2.tsx`、`shell/ForcePasswordChange.tsx`、`pages/login/LoginPage.tsx`、`pages/errors/*`、`ui/state-page.tsx`、`__tests__/guard.test.ts` | T0.1、T0.2 | 渲染/语义测试：401 跳转带完整 `next`；403 进 403 页不跳登录且不渲染业务内容；非法 `next`（`//x`、`https://…`）被拒；改密流程同现状（新密码 ≥12）；登录错误文案走 `adminErrorMessage` | 不改后端认证；不引 Cookie 之外的新会话存储 |
| **T0.4** 设计系统 A：状态与信息呈现 | `ui/states.tsx`（v2 版 Empty/Error(带 request_id)/TableSkeleton/CardSkeleton/UpdatingNotice/InvalidFilterState）、`AsyncContent`、`StatusBadge`、`KpiCard`、`BarList`、`ProgressMeter`、`KeyValueList`、`LastUpdated`、`PageHeader`(v2)、`PageTabs`、`AuditTrail` | `ui/*`、`__tests__/ui-states.test.ts` | T0.2 | 组件级 SSR 渲染断言：六态文案/`role="alert"`/重试回调；`StatusBadge` 5 套 tone 映射（含 `running` 动画点）；`KpiCard` 带 `href` 时为链接；`LastUpdated` 过期徽标阈值；`PageHeader` 最多 1 主按钮由调用方遵守（测试只覆盖 props） | 不引图表库（ECharts 只给 spark 任务按需，默认不画）；不改用户端 `data-state.tsx` |
| **T0.5** 设计系统 B：数据与表单 | `DataTable`（列定义/排序(可选)/服务端分页/卡片降级/右固定操作列/内建四态）、`FilterBar`（含 `MultiSelectFacet`）、`DetailSheet`、`FormSheet`、`FormDialog`、`ConfirmDialog`（`requireText`/`requireReason`/`tone`/`error`/`isPending`）、`Field`、`CommandMenu`（⌘K）、`useUrlListState`、`useLiveQuery`、`useAdminMutation`、`api/query-keys.ts`、`api/invalidate.ts` | `ui/*`、`api/*`、`__tests__/ui-data-forms.test.ts`、`__tests__/hooks.test.ts`（可只测纯函数部分） | T0.4 | 测试：`DataTable` 四态矩阵；`ConfirmDialog` 条件未满足主按钮禁用、提交中禁用、错误保留；`FormSheet` dirty 关闭触发确认；`useUrlListState` 序列化/默认值不进 URL/变更重置 page=1；`useAdminMutation` 调用 invalidate 映射；`CommandMenu` 只列有权限项 | 不做拖拽列宽/列排序持久化；不做表格虚拟滚动；不新增依赖 |
| **T0.6** 测试脚手架与隔离门禁 | 抽取 SSR 渲染测试 helper（假 query 模块 + `@/` resolve hooks，参照 `lib/admin-dashboard-states.test.ts` 模式）；`isolation.test.ts`；`docs/design/admin-console-redesign.md` §9 DoD 模板可复制；PR 模板（可选） | `__tests__/helpers/*`、`__tests__/isolation.test.ts` | T0.1、T0.2 | `npm test` 含新测试且全绿；故意在 `pages/admin` 加 import `admin-v2` 的探针能让 isolation 测试失败（人工验证一次）；旧测试全部照常通过 | 不改旧测试；不动 `scripts/lint-*` |

### S1 — 高价值运维页（前置：S0 合并）

| ID | 范围 | 涉及文件 | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|---|
| **T1.1** 运行总览 | `/admin-v2`：聚合现有 6 接口（`useQueries`，单页统一 `AsyncContent` + 卡级降级）；KPI（健康/事件量/活跃 Agent/进行中比赛/待审批报名/未解除熔断/死信/失败任务/今日消耗）可点跳转；「需要关注」列表；`LastUpdated` 10s 轮询；侧栏徽标数据源 | `pages/overview/*`、`api/query-keys.ts`（追加）、`__tests__/overview.test.ts` | T0.* | parity 行 #1 全项；6 接口任一失败只该卡 `ErrorState` 其余正常；有旧数据时显示「非最新」；10s 刷新可见「更新于」；`viewer` 能看到总览但不显示无权限跳转（跳转目标按权限隐藏）；四视口截图 | 不新增接口；不引入事件流；不改 Dashboard 后端 |
| **T1.2** 风控与运维 | 5 卡：紧急停止/熔断列表(筛选)/初始配额编辑(默认占位 + 恢复默认视图)/自检/异常暂停规则；`ConfirmDialog requireReason`；锚点深链；15s 熔断轮询 | `pages/risk/*`、`__tests__/risk.test.ts` | T0.* | parity #12；所有输入有 `label`（aria 补齐）；配额 dirty 才可保存且显示「已修改未保存」；409/403 保留弹窗；`toast` 语义保持（对应旧 `admin-mutation-feedback` 断言迁到 v2 测试） | 不改风控规则/阈值语义；不新增熔断人工解除之外的动作 |
| **T1.3** 事件管理 | `/admin-v2/events?tab=events|dlq|subscriptions`：事件检索（搜索+2 可见筛选+「更多筛选」Popover：trace_id/dedupe_key/时间）、agent UUID 校验、详情 `DetailSheet`（摘要/投递明细/原始 JSON 分段）、重放 `ConfirmDialog`、死信重投/丢弃(`requireReason`)、订阅列表/跨 agent 反查/唤醒记录 Sheet、手动发事件 `FormSheet`+预览确认 | `pages/events/{EventsPage,EventsTab,DlqTab,SubscriptionsTab,EventDetailSheet}.tsx`、`__tests__/events.test.ts` | T0.* | parity #16；`event.invalid_filter` 仍触发 `InvalidFilterState`；UUID 非法保留旧数据且 `enabled=false`；状态/筛选进 URL；无 `aria` 缺失的输入/图标按钮；空态/错态/加载态齐全；四视口截图 | 不改事件回放/预算/合并语义；不新增事件类型；不开放订阅写操作 |
| **T1.4** 配置中心 | 分组 `?group=`、参数 `DataTable`、编辑 `FormSheet`（长文本/JSON 等宽）、历史 `DetailSheet`+`AuditTrail`、回滚 `ConfirmDialog`（写清目标值）、乐观锁 409 保留编辑、固定规则 `KeyValueList`、刷新中 `UpdatingNotice` | `pages/config/*`、`__tests__/config.test.ts` | T0.* | parity #11；409 保留输入并提示刷新；`editable=false` 行操作禁用 + 原因可读；「刷新失败，下面仍是上次的结果」保留等价文案；四视口截图 | 不改配置键名/分组枚举（除 v2 展示分组顺序，需与后端 group 枚举一致）；不做 JSON Schema 编辑器 |
| **T1.5** 数据健康 | 报告头（as_of/最近交易日/修复全部/重新检查）、摘要 3 数字带口径 hint、异常列表、表新鲜度 `DataTable`（`mobileLayout="cards"`）、采集缺口、归档账户、修复确认（dry_run 默认）与结果区、30s 轮询 | `pages/data-health/*`、`__tests__/data-health.test.ts` | T0.* | parity #14；report 错误 `ErrorState` 可重试（不再一行红字）；大数字有口径说明；表新鲜度四视口不破；修复运行中/结果可回看；`adminErrorMessage` 全覆盖 | 不改修复 kind/接口；不自动执行修复；不改后端巡检逻辑 |
| **T1.6** 数据接口 | 路由卡（复用 v2 重写 `SourceRoutingCard` 信息，不改用户端文件）、端点 `DataTable`（sticky 操作列、行可点 + 键盘 Enter/Space+`role`、健康 `Tooltip`）、筛选、刷新+30s 轮询、详情 `DetailSheet`（`?endpoint=` 同步）、编辑 `FormSheet`→diff 确认 `ConfirmDialog`→结果区、暂停/恢复/run 确认 | `pages/datasources/{DatasourcesPage,SourceRoutingCard,EndpointDetailSheet,EndpointEditSheet}.tsx`、`__tests__/datasources.test.ts` | T0.* | parity #13；4 串行 Dialog 收敛为 Sheet+确认+结果；行可键盘打开详情；无 `title` 唯一解释；四视口截图（含卡片降级） | 不改端点注册表/参数口径；不新增「探测即写库」；不改后端 probe |

### S2 — 运营与 Agent 页（前置：S0 合并；T2.6→T2.7→T2.8 串行）

| ID | 范围 | 涉及文件 | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|---|
| **T2.1** 账户管理 | 列表（筛选/搜索/分页进 URL）、新建 `FormDialog`（归属人可搜索选择、本金校验）、改名 `FormDialog`（pending/错误）、绑定/解绑 agent `FormDialog`（可搜索 agent）、归档/恢复、删除 `ConfirmDialog requireText`、规则编辑、交易明细抽屉（`DetailSheet` 内嵌五 tab：持仓/委托/成交/条件单/流水） | `pages/accounts/*`、`__tests__/accounts.test.ts` | T0.* | parity #2；rename 提交中禁用、失败留弹窗；比赛账户禁用原因可见；错误全部 `adminErrorMessage`；旧 toast 语义（如被断言）在 v2 测试里保留；四视口 | 不改冻结/资金语义；不新增账户类型；不改后端明细接口 |
| **T2.2** 本金池 | 列表+发放 `FormDialog`（amount>0、note 必填、默认「管理员发放」）、错误统一 | `pages/capital/*`、`__tests__/capital.test.ts` | T0.* | parity #3；表单校验与后端一致；四视口 | 不做回收/提现（后端无能力）；不改发放接口 |
| **T2.3** 比赛管理 | `/admin-v2/contests` + `/contests/:contestId`：左侧列表 `Link`、右侧详情；新建/编辑 `FormSheet`；推进/取消/结算/拒绝报名 `ConfirmDialog`（原因按现状必填）；提示词模板 `DetailSheet`；公告卡；报名名单 `DataTable mobileLayout="cards"`；30s 轮询 | `pages/contests/*`（页面、详情、公告卡、提示词模板组件、表单）、`__tests__/contests.test.ts` | T0.* | parity #4；刷新 `:contestId` 保留选中；列表错误走 `adminErrorMessage`；6 Dialog 全部收敛；切换赛事时重置未保存草稿（保留现状行为并测试）；四视口 | 不改状态机/赛制字段/结算逻辑；不改比赛提示词正文；不新增 `/contests/new` 路由语义以外的流程（新建仍走 FormSheet） |
| **T2.4** 排行榜 | 赛事选择（`OptionPicker`）、单场榜/跨场战绩 `DataTable`、空态不显示分页、`mobileLayout="cards"` | `pages/leaderboard/*`、`__tests__/leaderboard.test.ts` | T0.* | parity #5；错误 `adminErrorMessage`；9 列低优先级列在 `<lg` 隐藏或卡片展示；四视口 | 不改排行算法/口径；不新增导出 |
| **T2.5** 用户管理 | 列表 + 新建（一次性凭据 Dialog、密码 `type="password"`+显示切换）、重置密码（自动/自定义、∨ 吊销 agent 凭据）、解锁、停用/启用、删除（`requireText` + blocker 说明） | `pages/users/*`、`__tests__/users.test.ts` | T0.* | parity #6；错误在弹窗内或就近；一次性凭据不进 URL/缓存/日志；禁用原因可见；旧「已停用用户 u1，该用户不能再登录」语义保留；四视口 | 不改用户创建/删除边界与后端 blocker；不新增用户改名 |
| **T2.6** Agent 列表 + 详情壳 + 第一组 tab | 列表（存活/资产/盈亏、状态筛选、分页、搜索进 URL）、绑定账户/停用 `ConfirmDialog`；详情路由 `/agents/:agentId?tab=` + 6 组一级 Tab + 二级；**先迁**：概览、风控（权限边界 PATCH 含 toast 语义）、规则、凭据（吊销）、审计 | `pages/agents/{AgentsPage,AgentDetailPage,tabs/Overview, Mandate, Rules, ApiKeys, Audit}.tsx`、`__tests__/agents.test.ts` | T0.* | parity #7、#8 上述 tab；`?tab=mandate|rules|apikeys|audit|overview` 直达；旧 `?tab=channels` 等值在未合并 tab 前显示「该分区尚未迁移」而非死链（S2 完成前 v2 非默认入口）；四视口 | 不迁其余 tab（T2.7/T2.8）；不改 Agent 状态机；不改后端 PATCH 合同 |
| **T2.7** Agent 详情配置类 tab | 工具（Sheet→`DetailSheet`/开关）、渠道（绑定/解绑 `FormDialog`）、订阅（只读）、产出、承诺、自主活动 | `pages/agents/tabs/{Tools,Channels,Subscriptions,Outputs,Commitments,Autonomy}.tsx`、`__tests__/agents-config-tabs.test.ts` | T2.6 | 对应能力 parity；`?tab=tools|channels|subscriptions|outputs|commitments|autonomy` 生效；并入详情 6 组 Tab 的对应组；错误/空/加载一致 | 不改渠道绑定后端语义；不开放订阅写入 |
| **T2.8** Agent 详情资产/上下文类 tab | 运行账、成本（今日实测明细）、上下文（含 permission 权限态→`ForbiddenInline`）、记忆（链接到记忆主题页，共用页包装在 T3.5） | `pages/agents/tabs/{Runs,Cost,Context,Memory}.tsx`、`__tests__/agents-asset-tabs.test.ts` | T2.7 | 对应能力 parity；成本/运行账数字右对齐 `tabular-nums`；上下文无权限不再伪装空态；四视口 | 不改成本/上下文预算计算；不重写共用 `AgentMemoryTopicPage` |
| **T2.9** 策略管理 | `?tab=roles|playbooks`；角色/打法列表、新建/编辑 `FormSheet`（模板 JSON 等宽 + 解析错误定位）、删除 `ConfirmDialog`、裸错误全部 `adminErrorMessage` | `pages/strategy/*`、`__tests__/strategy.test.ts` | T0.* | parity #15；JSON 非法给出行/列（或至少原错误 + 等宽预览）；表单错误在 footer `role="alert"`；aria 补齐；四视口 | 不改打法/角色数据结构；不做 JSON 编辑器依赖 |
| **T2.10** 任务管理 | `?tab=tasks|runs`；调度任务 `DataTable`（run_now/pause/resume 按 canRun/canPause/busy，确认 Dialog，错误就近）、执行历史筛选+分页进 URL、15s/30s 轮询、`LastUpdated` | `pages/tasks/*`、`__tests__/tasks.test.ts` | T0.* | parity #19；旧语义文案（「已触发 sync_marketdata：已经开始跑一轮，原定计划不变」等）在 v2 测试保留；错误从页面级 banner 改为行/按钮就近 + `role="alert"`；aria 补齐；四视口 | 不改调度器/任务注册表；不新增任务 |
| **T2.11** Agent 任务 | 列表、搜索、状态分段、分页进 URL；页面标题更名「Agent 任务」（术语同步 `docs/glossary.md` + 审计/计划注记） | `pages/agent-tasks/*`、`__tests__/agent-tasks.test.ts`、`docs/glossary.md`（仅术语条） | T0.* | parity #20；搜索/分段/分页进 URL；四视口 | 不改后端派活模型；不新增详情页（后端无详情接口则不做） |

### S3 — 其余页面（前置：S0 合并，可并行 S1/S2）

| ID | 范围 | 涉及文件 | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|---|
| **T3.1** 通知通道 | 统计（KPI/`BarList` 按类型/级别/通道）+ 列表主次分明；收件人 UUID 校验（aria-invalid+role=alert）；时间范围；详情 `DetailSheet`；发送测试 `FormDialog`（校验、成功后失效列表）；刷新失败保留旧数据 | `pages/notifications/*`、`__tests__/notifications.test.ts` | T0.* | parity #17；统计口径在卡头注明（全局/筛选后，按后端实际）；四视口 | 不改通知通道发送逻辑；不新增通知类型 |
| **T3.2** 渠道连接 | Provider 卡（投递挂载/最近投递/绑定数/身份数）、三 tab（绑定/身份/投递，`?tab=`）、绑定表 `mobileLayout="cards"`、编辑凭据/解除身份映射 `ConfirmDialog`（写清影响）、「去配置」改 v2 内链 `/admin-v2/agents/:id?tab=channels` | `pages/channels/*`、`__tests__/channels.test.ts` | T0.* | parity #18；错误 `adminErrorMessage`；凭据只写不回读；9 列卡片降级；四视口 | 不改渠道加密/配对语义；不新增 provider |
| **T3.3** 审计日志 | 筛选（action 候选下拉 + 起止时间 + 分页进 URL）、行展开、trace `DetailSheet`（v2 重写，不 import 旧 `AdminAuditTraceSheet`）、导出 `ConfirmDialog`（格式/行数上限）+ 进行中 + 下载、`?action=` 直达、`audit:log:export` 权限 | `pages/audit/{AuditPage,AuditTraceSheet}.tsx`、`__tests__/audit.test.ts` | T0.* | parity #21；导出中按钮禁用；导出错误 `adminErrorMessage`；支持从其它页 `?action=` 预填；四视口 | 不改审计存储/导出后端；不做审计写接口 |
| **T3.4** 管理员账号 | 列表+搜索、行操作收 `⋯` 菜单（编辑主操作）、新建/编辑 `FormDialog`（最后超管/自己被锁禁用 + 原因）、重置密码一次性凭据、强制下线/删除 `ConfirmDialog`（删除 `requireText`）、错误在弹窗内 | `pages/admins/*`、`__tests__/admins.test.ts` | T0.* | parity #22；旧 toast/403 语义（「已创建管理员 newadmin」「已强制下线管理员 alice：2 个会话已下线」「重置密码失败（alice）：当前管理员没有这个操作的权限」）在 v2 测试保留；aria 补齐；四视口 | 不改 RBAC 模型/后端保护；不新增管理员角色 |
| **T3.5** 上下文会话页 + 记忆主题页包装 | `/admin-v2/agents/:agentId/context/:sessionKey` 迁 v2（939 行，6 分支收敛为 `AsyncContent`，权限不足→`ForbiddenInline`/403 语义）；`/admin-v2/agents/:agentId/memory/topic/:slug` 以 v2 壳包装渲染共用 `AgentMemoryTopicPage`（不改共用文件）；返回链指向 v2 Agent 详情 | `pages/agents/ContextSessionPage.tsx`、`pages/agents/MemoryTopicWrapper.tsx`、`__tests__/context-session.test.ts` | T0.*、T2.6（返回链与 tab 链接） | parity #9、#10；上下文各状态可区分；共用页在 v2 壳下正常渲染；四视口 | 不改共用页内部样式/逻辑；不改会话上下文计算 |

### S4 — 全量 Parity 与验收回归（前置：S1–S3 全完）

| ID | 范围 | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|
| **T4.1** Parity 矩阵逐行核对 + 缺口修复 | 逐行对照 §3 矩阵与旧页面（旧代码此时仍在仓库）：能力/字段/筛选/操作/权限/错误路径/文案；补齐漏项；把每个 v2 页面的渲染测试与旧 `lib/admin-mutation-feedback.test.ts` 等语义对应表写进 PR | S1–S3 | 矩阵每行 `状态=已核对`；逐行证据（测试名/文件:行）；无漏能力；旧测试断言在 v2 测试有等价覆盖或说明为何废弃（例如更名） | 不新增功能；不切默认入口 |
| **T4.2** 权限 / 可访问性 / 响应式 sweep + 文档定稿 | 用 super_admin + 至少 1 个低权限账号逐页走 1440/1280/1024/375；键盘 Tab/Esc/⌘K；axe 类人工检查（不新增依赖，用浏览器 a11y 检查器或人工清单）；更新 `docs/admin-console.md` §二/§六为 v2 约定（保留旧实现说明作为历史或移到 v1 注记），同步 `docs/README.md`、`docs/glossary.md`（Agent 任务）、`docs/standards/ui-components.md`（如需） | T4.1 | sweep 记录（每页：视口截图、键盘路线、403 账号验证、对比度抽查）；`check_docs.py` 0 error；未修项进 §4 缺口表 | 不 New feature；不切 `/admin` |

### S5 — 最终切换与清理（前置：S4 通过）

| ID | 范围 | 依赖 | 验收 | 明确不做 |
|---|---|---|---|---|
| **T5.1** 切换 PR（独立、可整体 revert） | `App.tsx` 把 `/admin/*`（含 `/admin/login`、`/admin/403`）指向 `AdminV2App` 路由表；旧 `pages/admin` 不再挂载但文件保留；共用记忆页 v2 包装改为 admin 路径命中；旧 URL 全量映射校验（书签/深链/`?tab=channels`/`?action=`） | S4 | 旧 URL 清单逐个打开落到 v2 对应页；旧 admin 冒烟无 404/白屏；typecheck/build/test/lint/check_docs 全绿；截图对比；PR 描述写明「revert 本 PR 即回退旧后台」 | 不在同一 PR 删旧代码 |
| **T5.2** 清理 PR（T5.1 合并稳定后单独提） | 删除 `pages/admin/*`（36 文件）、`components/admin/*`（10 文件）、仅旧页使用的 `lib/admin-contest-*`、旧测试（语义已迁 v2 的）、`admin-nav.ts`；更新 `docs/admin-console.md`（去旧实现约定）、`docs/architecture.md`/`frontend-pages.md` 如有引用；`check_docs.py` 通过 | T5.1 已合并且无回退 | 全仓 `grep -rn "pages/admin\|components/admin"` 无残余引用（除历史 docs）；门禁全绿；bundle 对比不增大 | 不改后端；不删共用 `AgentMemoryTopicPage`/`components/ui` |

## 2. 进度表（执行时由各 PR 更新）

| 任务 | 状态 | PR | 合并日期 |
|---|---|---|---|
| T0.1 路由元数据与权限抄录 | 已合并 | #413 | 2026-12-21 |
| T0.2 admin_v2 壳与挂载点 | 已合并 | #414 | 2026-12-21 |
| T0.3 守卫 + 登录 + 错误页 | 已合并 | #417 | 2026-12-21 |
| T0.4 设计系统 A：状态与信息呈现 | 已合并 | #416 | 2026-12-21 |
| T0.6 测试脚手架与隔离门禁 | 已合并 | #415 | 2026-12-21 |
| T0.5 设计系统 B：数据与表单 | 已合并 | #418 | 2026-12-21 |
| T1.1 运行总览 | 已合并 | #422 | 2026-12-21 |
| T1.2 风控与运维 | 已合并 | #419 | 2026-12-21 |
| T1.3 事件管理 | 已合并 | #423 | 2026-12-21 |
| T1.4 配置中心 | 已合并 | #420 | 2026-12-21 |
| T1.5 数据健康 | 已合并 | #424 | 2026-12-21 |
| T1.6 数据接口 | 已合并 | #421 | 2026-12-21 |
| T2.1 账户管理 | 已合并 | #430 | 2026-12-21 |
| T2.2 本金池 | 已合并 | #427 | 2026-12-21 |
| T2.5 用户管理 | 已合并 | #425 | 2026-12-21 |
| T2.6 Agent 列表 + 详情壳 + 第一组 tab | 已合并 | #433 | 2026-12-21 |
| T2.9 策略管理 | 已合并 | #428 | 2026-12-21 |
| T2.11 Agent 任务 | 已合并 | #426 | 2026-12-21 |
| T2.4 排行榜 | 已合并 | #429 | 2026-12-21 |
| T2.3 比赛管理 | 已合并 | #432 | 2026-12-21 |
| T2.10 任务管理 | 已合并 | #431 | 2026-12-21 |
| T3.3 审计日志 | 已合并 | #435 | 2026-12-21 |
| T3.4 管理员账号 | 已合并 | #434 | 2026-12-21 |
| T3.5 上下文会话页 + 记忆主题页包装 | 已合并 | #436 | 2026-12-21 |
| T2.7 Agent 详情配置类 tab | 已合并 | #438 | 2026-12-21 |
| T3.1 通知通道 | 已合并 | #437 | 2026-12-21 |
| T2.8 Agent 详情资产/上下文类 tab | 已合并 | #440 | 2026-12-21 |
| T3.2 渠道连接 | 已合并 | #439 | 2026-12-21 |
| T4.1 Parity 矩阵逐行核对 + 缺口修复 | 进行中（PR 待评审） | —（本 PR） | — |
| T5.1 … T5.2 | 未开始 | — | — |

## 3. Parity 矩阵（旧 → 新）

> 状态列在执行时更新：`未开始 / 进行中 / 已合并 / 已核对(S4)`。「差异」列 = 计划中的显式变化，除此之外必须逐项等价。
> T4.1 已逐行核对 24 行：状态均 `已核对`（S4）；逐行证据列给的是 v2 渲染/模型测试（`frontend/src/admin-v2/__tests__/`，同一测试文件内多项以 `:行号` 连写）；旧 `src/lib/admin-*.test.ts` 断言的等价对应见 PR 描述「旧测试语义对应表」。权限列已由 T0.1 从后端 `require_admin("…")` 抄录校正（快照见 `frontend/src/admin-v2/api/permissions.ts`，测试内置 33 条 `文件:行号`；路由级权限以 `frontend/src/admin-v2/routes.tsx` 为准，页内按钮级权限随各页 PR 补齐）。

| # | 旧页面（文件:行数） | 核心能力（旧） | v2 页面 · 路由 | 权限点 | 计划差异（显式，不改业务语义） | 状态 | 逐行证据（测试名 · `frontend/src/admin-v2/__tests__/*.test.ts:行`） | 任务 |
|---|---|---|---|---|---|---|---|---|
| 1 | 运行总览 `AdminDashboardPage.tsx`(297) | 健康、事件量、活跃 Agent、进行中比赛、风控告警/待审批/失败任务/积压/今日消耗；6 query 轮询 | `OverviewPage` · `/admin-v2` | 登录即可（各来源/KPI 按自身接口权限裁剪：`agent:agent:read`/`contest:contest:read`/`risk:param:write`/`config:param:read`/`event:stream:read`/`task:job:read`；无权限不请求、不渲染跳转） | 单页聚合外壳 + 卡级降级；`useQueries` 聚合 9 个现有只读来源（原 6 query + 待审批报名/风控/数据健康），不新增后端接口；KPI 可点导流（按权限隐藏）；「需要关注」+ 三张明细卡；`LastUpdated` 10s（慢接口 `data-health` 实测 14.5s 单列 60s）；侧栏徽标复用同组来源不伪造 0；取消重复 PageHeader ；T4.1 补深链：需要关注「异常」→ `/admin-v2/data-health#anomalies`（异常卡 `#anomalies`）、待审批报名 → `/admin-v2/contests/:contestId`、竞价过程帧 → `/admin-v2/datasources?endpoint=auction_process` | 已核对 | `总览 SSR：全量来源渲染 9 个 KPI、需要关注与三张明细卡，链接按权限给出` overview.test.ts:260；`任一来源失败只影响自己绑定的卡片` :336；`有旧数据…标非最新` :424；`慢来源加载标加载中` :451；`轮询 10s/慢 dataHealth 60s` :503；`viewer 权限裁剪` :530/:550；`侧栏徽标不造假 0` :719；`路由与注册表` :763 | T1.1（已合并，PR #422） |
| 2 | 账户管理 `AdminAccountsPage.tsx`(526) | 列表(全部/个人/比赛/已归档)+搜索；新建；改名；绑定/解绑 agent；归档/恢复；删除；规则；交易/持仓明细抽屉（五 tab） | `AccountsPage` · `/admin-v2/accounts` | 读 `account:account:read`（写按后端） | 筛选/分页进 URL；绑定 agent 可搜索；改名提交态+弹窗内错误；删除 `requireText`；禁用原因可见；错误统一 | 已核对 | `账户纯逻辑：筛选/分页/锁规则/校验` accounts.test.ts:569/:592/:609/:631/:664/:670/:702/:768；`账户页 SSR：列表列与操作列` :812；`筛选搜索走 URL` :872；`分页进 URL` :906；`只读隐藏写入口` :934；`加载/错误/重试` :944；`规则/归档/删除禁用原因` :984/:1016；`新建` :1040/:1074/:1087/:1125；`改名` :1158/:1206；`绑定/解绑` :1239/:1298/:1335/:1382；`归档/恢复` :1416/:1456/:1472；`删除 requireText` :1525/:1564；`规则抽屉` :1598/:1649/:1688；`交易明细五 tab` :1864/:1910/:1942/:1960/:1991 | T2.1（已合并，PR #430） |
| 3 | 本金池 `AdminCapitalPage.tsx`(241) | 列表；发放(amount/note，默认备注) | `CapitalPage` · `/admin-v2/capital` | 读 `account:account:read`（写 `account:account:write`；后端无独立 `capital:*`） | 错误走 `adminErrorMessage`；不新增回收；`?q=` 同步 URL 全量本地筛选；金额 `tabular-nums` 不换行、`<md` 卡片降级；发放 `FormDialog`（金额按分量化后 >0、备注 trim 必填 ≤200 字、默认「管理员发放」）；刷新失败保留旧数据 + 「非最新」；无写权限隐藏发放按钮 | 已核对 | `本金池发放默认备注/金额格式` capital.test.ts:308；`表单校验` :373；`列表金额/过滤` :417；`错误文案` :457；`发放弹窗字段/服务端错误/提交中/关闭` :482/:522/:558/:576/:594；`写权限/只读隐藏发放` :602/:647；`筛选 URL` :676；`骨架/错误/空态` :693；`刷新保留旧数据` :735；`不轮询/聚焦刷新` :764；`mutation 参数/toast/失效` :781 | T2.2（已合并，PR #427） |
| 4 | 比赛管理 `AdminContestsPage.tsx`(1170) | 列表+详情同页；新建/编辑；推进下一状态；取消；结算；报名审批/拒绝；公告；提示词模板；报名名单；资金/赛期/奖金 | `ContestsPage`+`:contestId` · `/admin-v2/contests` | 读 `contest:contest:read`（写 `contest:contest:write`；结算 `contest:settle:write`） | 选中赛事进路由；6 Dialog → `FormSheet`/`ConfirmDialog`/`DetailSheet`；切换赛事重置草稿保留；错误统一；非法/失效 `:contestId` 显示「所选赛事已不在列表中」不回落首项；取消原因保留选填（`ConfirmDialog showReason`）；推送公告用 `FormDialog` | 已核对 | `赛制草稿与默认值` contests.test.ts:326/:338/:378；`报名费/提示词闸门` :420/:444/:481；`默认选中与 :contestId 直达` :536/:591；`失效选中不回落` :616；`加载/错误/403/空态` :631/:652/:675；`轮询失败保留旧数据` :703；`只读/无结算权限/已取消` :733/:766/:779；`公告/新建/编辑/模板` :795/:824/:875/:920；`旧 6 Dialog 收敛` :948 | T2.3（已合并，PR #432） |
| 5 | 排行榜 `AdminLeaderboardPage.tsx`(221) | 选赛事；单场榜；跨场战绩 | `LeaderboardPage` · `/admin-v2/leaderboard` | 登录即可（后端排行榜/跨场战绩路由未挂 `require_admin`） | 空态不渲染分页（`DataTable` 空态不渲染分页）；`mobileLayout="cards"`（`<md` 卡片展示全部列）；错误统一 `adminErrorMessage`+`request_id`+重试（不渲染裸 `error.message`）；低优先级列在 `<1280` 隐藏（`hidden xl:table-cell`：单场榜 持仓/今日交易，跨场 场次/爆仓/爆仓率/最好名次）；跨场分页进 URL `?page=`；Agent 链接改 `v2Path("agent-detail")`；详情不可见字段时保留名次+agent 两列简表 | 已核对 | `纯逻辑：赛事分组/解析/空态/名次` leaderboard.test.ts:342；`主视图：单场 7 列 + 跨场 9 列 + 卡片降级` :435；`详情不可见降级简表` :572；`空态不渲染分页` :615；`错误统一翻译` :648；`赛事列表错误/加载` :687/:722；`分页进 URL` :750；`StaleBadge` :774 | T2.4（已合并，PR #429） |
| 6 | 用户管理 `AdminUsersPage.tsx`(501) | 列表；新建(一次性凭据)；重置密码(自动/自定义、吊销 agent 凭据)；解锁；停用/启用；删除(输用户名、blocker) | `UsersPage` · `/admin-v2/users` | 读 `identity:user:read`（写 `identity:user:write`） | 新建密码 `type=password`+显示切换；错误入弹窗/就近；一次性凭据只存内存；行操作收 `⋯` 菜单；筛选/分页进 URL（`?q=&status=&page=`）；无写权限只读提示（已实现，PR #425） | 已核对 | `用户 model：状态/筛选/分页` users.test.ts:246；`旧 toast/删除 blocker/停用` :322/:354；`列表/权限/删除原因` :396；`URL 状态` :445；`只读原因` :510；`骨架/错误/刷新保留/空态` :527；`新建密码显隐` :601；`重置密码自动/自定义/吊销` :658；`删除 requireText` :688；`一次性凭据` :717 | T2.5（已合并，PR #425） |
| 7 | Agent 列表 `AdminAgentsPage.tsx`(1304 上半) | 列表(存活/总资产/今日盈亏)、状态筛选、分页、绑定账户、停用 | `AgentsPage` · `/admin-v2/agents` | 读 `agent:agent:read`（写 `agent:agent:write`） | 搜索/筛选/分页进 URL；绑定账户可搜索 | 已核对 | `列表：存活/状态/资产/盈亏/待处理/在赛 + 详情链接` agents.test.ts:1266；`只读看不到操作列` :1314；`q/status/page 进 URL` :1328/:1347；`骨架/错误/刷新保留` :1356；`绑定角色/打法 + toast/失效` :1392；`停用确认框` :1442；`toast 走 adminErrorMessage` :1177 | T2.6（已合并，PR #433） |
| 8 | Agent 详情 `AdminAgentsPage.tsx`(1057-1131)+10 tab 文件 | 15 tab：概览/风控/工具/订阅/产出/规则/渠道/承诺/凭据/运行账/成本/上下文/记忆/自主活动/审计；权限边界 PATCH；能力 override；apikey 吊销；订阅只读；渠道绑定/解绑；prompt 详情/diff；记忆 | `AgentDetailPage` · `/admin-v2/agents/:agentId?tab=` | 路由读 `agent:agent:read`（prompt 用 `agent:prompt:read`；写操作按各接口 `require_admin`） | 15 tab 分 6 组；`?tab=` 旧值兼容；Sheet/Dialog 统一；toast 语义保留（权限边界/吊销 key 等）；T2.7：6 个配置 tab 并入配置（工具/自主活动）/资产（订阅/产出/承诺）/消息（渠道）3 组，`?tab=` 六个值直达且已迁（未迁只剩 `runs/cost/context/memory`，`prompts` 别名→`context`）；工具目录 `DetailSheet`（lg）+ 交易开关（`updateAdminAgentCapabilities`/`planTradingOverride`/`canTrade`）；渠道新增绑定 `FormDialog` + 解绑 `ConfirmDialog`（仅 UI 迁移，不改后端绑定语义；未配置 provider「去配置」指向 `/admin-v2/channels`（T4.1 修正））；订阅只读不提供写入口；产出列表（类型筛选/搜索/截断提示）+ 详情（`Markdown` + 下载 MD + 复制全文，gap 空态）；承诺卡 + 到期实例表；自主活动开关 + 时间线（分类筛选/分页/gaps，`setAdminAgentAutonomySwitch`）；失效改走 v2 `adminInvalidationKeys`（`tools`/`channels`/`autonomy` 前缀与 `agents.create/update/deleteChannelBinding` 命名空间）；T2.8：`runs/cost/context/memory` 四个 leaf 迁入「凭据与账单」组（全部 15 tab 已迁，未迁 0；`prompts` 别名→`context` 直达）；运行账列表 + 行点 `AgentRecordSheet`（运行信息/失败原因/用量明细）；成本（4 KPI + 今日实测明细 `TokenBreakdown` + 限额 + 按日用量表，数字右对齐 `tabular-nums`）；上下文（无 `agent:prompt:read` 或 API 403 → `ForbiddenInline`，不再伪装空态；CLI 会话游标分页/只看新会话/探针空态 + 提示词注入分页/快照/命令/结果）；记忆（摘要健康卡重试 mutation + 记忆网络图打开主题跳 `v2Path("memory-topic")` + 当前立场/待回答/最近判断/未结束计划 + `AgentRecordSheet`）；失效走 v2 `adminInvalidationKeys`（`agents.retrySessionDigest` → memory tab） | 已核对 | `15 tab 6 组全部已迁` agents.test.ts:758/:837/:909；`详情壳：6 组 + 概览` :1542；`?tab=mandate/rules/apikeys/audit` :1579/:1749/:1800/:1850；`runs/cost/context/memory` :1605；`prompts→context` :1654；`未知 tab 回落` :1668；`非法 agentId` :1680；`骨架/错误` :1693；`权限边界保存` :1886；`概览空绑定` :1953；`ApiKeys 失败就地` :1996；`工具 tab + 交易开关 + 恢复跟随/非交易只读` agents-config-tabs.test.ts:799/:998/:1029/:1048/:1085；`渠道 tab + 去配置 v2` :1114/:1142/:1176；`订阅只读` :1231/:1265；`产出 + 详情` :1317/:1345/:1390；`承诺` :1458/:1496；`自主活动 + mutation` :1537/:1569/:1603；`资产/上下文 tab` agents-asset-tabs.test.ts:781/:841/:871/:934/:966/:993/:1034/:1046/:1080/:1132/:1184/:1246/:1296 | T2.6（已合并，PR #433）→T2.7（已合并，PR #438）→T2.8（已合并，PR #440） |
| 9 | 上下文会话 `AdminContextSessionPage.tsx`(939) | 会话上下文组成/预算/裁切；返回 Agent | `ContextSessionPage` · `/admin-v2/agents/:agentId/context/:sessionKey` | `agent:prompt:read` | 6 分支收敛 `AsyncContent`；权限不足（无 `agent:prompt:read` 或 API 403）→ `ForbiddenInline`；404 保留「没有这个会话」+ 请求 ID + 重试；返回链 `/admin-v2/agents/:agentId?tab=context`；会话内两轮 diff 面板迁入本页（isolation 禁 import 旧 admin） | 已核对 | `上下文会话：正常渲染 + v2 返回链` context-session.test.ts:558；`刷新保留` :583；`无权限 ForbiddenInline` :592/:626；`骨架` :608；`404 原文案/重试` :636；`无详情空态` :647；`?turn= 深链` :656；`非法 agentId` :687；`轮次 diff 面板` :699 | T3.5（已合并，PR #436） |
| 10 | 记忆主题 `pages/AgentMemoryTopicPage.tsx`（与用户端共用） | 记忆主题详情 | `MemoryTopicWrapper` · `/admin-v2/agents/:agentId/memory/topic/:slug` | `agent:agent:read` | v2 壳 + 返回 v2 Agent `/admin-v2/agents/:id?tab=memory`；合法 agent 不重复 `PageHeader`（单一 h1），非法 agent 不进共用页；**不改共用文件**；已知差异：共用页内部返回/主题互引链接仍拼旧 `/admin/agents/:id?tab=memory&view=graph`（取数正常），切换 PR T5.1 收口 | 已核对 | `记忆主题：v2 壳包装共用页（返回链 + 单一 h1 + 正文与互引）` context-session.test.ts:725；`主题不存在走共用页空态` :752；`非法 agentId 不进共用页` :762 | T3.5（已合并，PR #436） |
| 11 | 配置中心 `AdminConfigPage.tsx`(611) | 分组；参数表；编辑；历史；回滚；乐观锁 409；固定规则只读；刷新失败保留旧值 | `ConfigPage` · `/admin-v2/config?group=` | 读 `config:param:read`（写 `config:param:write`；回滚 `config:param:rollback`） | 分组/关键词进 URL（`?group=&q=`）；编辑 `FormSheet`（409 保留草稿，后端乐观锁字段为 `old_value`，无 `expected_updated_at`）；历史 `DetailSheet`+`AuditTrail`；回滚确认写目标值；只读行禁用+可见原因 ；T4.1 核对：旧 `?focus=` 定位高亮「已定位」不迁（`?q=` 筛选 + `?group=` 分组替代）；旧 10s 实时刷新由聚焦刷新 + 手动刷新替代（设计 §5.2：Config 不轮询） | 已核对 | `config-model 展示口径` config.test.ts:228/:270/:308；`409 保留草稿` :330；`?group= 分组/权限/只读行禁用原因` :385/:434；`?q= 搜索空态 + 清除` :445/:459；`骨架/错误` :470；`刷新保留 + UpdatingNotice` :508；`编辑 FormSheet` :545/:568；`历史 + 回滚` :618/:667/:725/:760/:771 | T1.4（已合并，PR #420） |
| 12 | 风控与运维 `AdminRiskPage.tsx`(636) | 紧急停止置位/解除(原因)；熔断列表/解除(原因)；初始配额编辑(默认值)；自检；异常暂停规则只读 | `RiskPage` · `/admin-v2/risk` | 读 `risk:param:write`（后端无独立 `risk:*:read`；熔断/急停写 `risk:killswitch:write`） | label/aria 补齐；确认统一 `ConfirmDialog requireReason`（保留 200 字上限，弹窗打开/解除提交中暂停 15s 轮询）；五卡锚点深链（`#kill-switch`/`#circuit-breakers`/`#quotas`/`#selftest`/`#anomaly`）；输入限长保留；配额 dirty 才可保存+「已修改未保存」+放弃修改 | 已核对 | `默认配额/回显/dirty/载荷` risk.test.ts:275/:292/:317/:347/:365；`自检摘要与熔断文案` :418；`五卡锚点 + 全数据` :507；`急停置位态` :605；`加载/错误/空熔断` :624/:634/:652；`熔断筛选` :663；`配额 dirty/保存中/错误` :682/:707/:727；`自检卡` :761；`急停未知/异常空值` :834；`确认框需原因/200 字/提交中/错误留框` :851/:878/:901/:921；`15s 轮询` :964；`旧风控 toast 语义` :984；`mutation 载荷与失效` :1013/:1032 | T1.2（已合并，PR #419） |
| 13 | 数据接口 `AdminDatasourcesPage.tsx`(1110)+`source-routing-card.tsx`(321) | 路由卡；端点列表/筛选/健康；详情；编辑参数；暂停/恢复；run；结果；30s 刷新；行打开详情 | `DatasourcesPage` · `/admin-v2/datasources` | 读 `datasource:endpoint:read`（写 `datasource:endpoint:write`；run `datasource:task:run`） | 4 串行 Dialog → Sheet+diff 确认+结果区；行键盘可达；`?endpoint=`；Tooltip 替 `title`（已实现，PR #421） ；T4.1 核对：旧 10s 实时刷新改 30s `useLiveQuery`（弹窗打开暂停）；旧 `?focus=` 高亮定位改 `?endpoint=` 详情 Sheet；端点开关确认框（文案/请求体/403 文案/进行中/错误留框）已补 v2 测试 | 已核对 | `纯逻辑：缺失值不当 0 / 降级链 / payload / 草稿校验` datasources.test.ts:487/:506/:526/:538/:559/:597；`页面全量：标题/表/操作/健康 Tooltip` :619；`?endpoint= 详情 Sheet` :657/:672/:930；`?q=&source= 筛选空态` :678；`只读隐藏写操作` :703；`骨架/首载错误/轮询失败保留` :715/:739/:767；`行键盘可达 + 卡片降级` :786；`SourceRoutingCard` :810/:843/:863；`编辑 Sheet 无改动禁存` :892/:922；`T4.1 开关：planDatasourceToggle 文案/请求体 + 403 文案 + 确认框接线/进行中/错误留框` :988/:1026/:1047 | T1.6（已合并，PR #421） |
| 14 | 数据健康 `AdminDataHealthPage.tsx`(819) | 报告头(重检/修复全部)；摘要；异常；26 表新鲜度；采集缺口 7 日；归档账户；巡检 | `DataHealthPage` · `/admin-v2/data-health` | 读 `config:param:read`（写/修复 `config:param:write`；无 `data_health:*` 权限点） | 报告/缺口错误 `ErrorState` 可重试（`adminErrorMessage` + request_id，不再一行红字）；30s 轮询（弹窗打开暂停，超 2× 间隔提示可能过期）；大数字口径 hint；表卡片降级（`<md`），`<1280` 隐藏说明/日期列/最近交易日并右固定修复列、禁用原因可见；修复先 dry_run 计划→确认 apply，运行中禁关、结果区留存可回看；归档先预览后确认（拒绝时禁用确认并说明）；`adminErrorMessage` 全覆盖 ；T4.1：异常卡加 `id="anomalies"` 承接总览深链 | 已核对 | `model 摘要口径/排序/可修性/状态色/轮询` data-health.test.ts:530/:552/:585/:616/:656；`页面全量渲染 + #anomalies 锚点` :688；`30s 轮询` :812；`只读可看可刷新` :830；`骨架` :848；`错误 ErrorState + 重试` :873/:897；`刷新保留旧数据` :949；`空报告空态` :969；`修复 dry_run 运行态` :989；`SourceGaps 空态/轮询暂停/错误` :1009/:1026；`修复结果留存/空态` :1109/:1137；`归档预览与拒绝原因` :1151 | T1.5（已合并，PR #424） |
| 15 | 策略管理 `AdminStrategyPage.tsx`(1239) | 角色/打法两 tab；角色列表（名称/标签/mandate/允许打法/禁用项/风格·周期/来源/状态）；新建/编辑（mandate 四字段、允许打法多选、禁用项/标签、5 段 brief、状态/来源）；删除确认；打法列表（key/名称/版本/说明/来源/状态）；新建/编辑模板 JSON；保存 warnings 提示 | `StrategyPage` · `/admin-v2/strategy?tab=roles\|playbooks` | 登录即可（后端策略管理路由未挂 `require_admin`） | `?tab=roles\|playbooks`；角色/打法列表、新建/编辑 `FormSheet`（template JSON 等宽 + 语法错定位到第 N 行第 M 列与等宽片段）；删除 `ConfirmDialog`；错误统一 `adminErrorMessage` + request_id；表单错误 footer `role="alert"`；字段 `aria-invalid`/`aria-describedby`、分组 `aria-pressed`、行操作 `aria-label`、h1 唯一；空态/gap 不当 0；刷新失败保留旧数据（非最新） | 已核对 | `strategy-model 百分比/mandate/brief/payload/校验/dirty/文案` strategy.test.ts:248/:292/:394/:435/:491/:589；`query key 与失效` :610；`默认 roles / playbooks / 未知 tab 回落 / 空态` :644/:687/:722；`骨架/首载错误/刷新保留` :778/:844；`FormSheet 错误 role=alert` :874；`角色表单/字段错误` :897/:958/:991；`打法表单/JSON 定位` :1033/:1062/:1089/:1127 | T2.9（已合并，PR #428） |
| 16 | 事件管理 `AdminEventsPage.tsx`(1837) | 事件检索(多筛选/UUID 校验/保留旧数据)；详情+投递明细；重放；死信重投/丢弃(reason)；订阅/跨 agent 反查/唤醒记录；手动发事件(P0/P1) | `EventsPage` → `EventsTab`/`DlqTab`/`SubscriptionsTab` · `/admin-v2/events?tab=` | 读 `event:stream:read`（重放 `event:stream:replay`；死信 `event:dlq:write`） | 更多筛选收拢；详情分段；手动发事件预览确认；tabs 进 URL；错误统一；搜索框绑定 `trace_id`（后端无 keyword/q），「更多筛选」收纳 dedupe_key/Agent UUID/起止时间，类型与级别作为可见筛选；`event.invalid_filter` 走 `InvalidFilterState` | 已核对 | `buildEventsRequest/invalid_filter 判定` events.test.ts:376/:407/:420/:431；`事件页：搜索/可见/更多筛选 + 非法 UUID 保留旧数据` :446/:505；`invalid_filter → InvalidFilterState` :531；`加载/错误/空态` :563；`未知 tab 回落` :623；`死信重投/丢弃需原因` :633；`订阅列表/反查/孤儿提示` :662/:702；`订阅/事件详情 Sheet` :740/:769/:813；`手动发事件` :871/:893 | T1.3（已合并，PR #423） |
| 17 | 通知通道 `AdminNotificationsPage.tsx`(688) | 统计(通知/类型/级别/通道)；收件人筛选+校验；时间范围；列表；详情；发送测试 | `NotificationsPage` · `/admin-v2/notifications` | 读 `notification:notification:read`（写/测试 `notification:notification:write`） | 统计与列表主次；BarList（类型/级别/通道）；发送测试后失效列表；口径注明（后端 stats 仅按 `since`/`until` → 时间范围 + 全部收件人/类型/级别/通道，KPI 与分组卡头写明）；1024 隐藏 ID/通道并压缩列宽、375 卡片降级 ；空态文案由旧「暂无通知」调整为「还没有通知」/「这组条件下没有通知」（区分全部为空与筛选为空） | 已核对 | `notifications-model：请求/口径/筛选文案/测试通知` notifications.test.ts:260/:339；`统计口径卡头/通道状态/列表/权限` :433/:509；`收件人 UUID/时间倒挂校验` :522/:548；`空态区分全部/筛选` :568；`骨架/首载错误/刷新保留/刷新中` :592；`筛选 URL + 分页` :660；`统计加载/错误/空分组` :681；`通道卡空态` :739；`详情 Sheet` :770；`发送测试对话框` :817 | T3.1（已合并，PR #437） |
| 18 | 渠道连接 `AdminChannelsPage.tsx`(821) | Provider 卡(挂载/最近投递/计数)；绑定/身份/投递三 tab；分页；编辑凭据；解绑身份；去配置 | `ChannelsPage` · `/admin-v2/channels?tab=` | 读 `notification:notification:read`（写 `notification:notification:write`；平台应用凭据 `notification:*`） | 内链改 v2（`/admin-v2/agents/:id?tab=channels`）；9 列表卡片降级；错误统一 `adminErrorMessage`；编辑凭据 `FormSheet` 只写不回读、留空不改；解除身份 `ConfirmDialog` 写清影响；权限不足收敛展示 + 可见原因；30s 轮询（弹窗打开 paused）+ `LastUpdated`；状态条只有挂载/最近投递/绑定数/身份数（缺数据「-」，不展示后端 `gap` 内部说明）；`?tab=` + 投递 `?provider=&status=&page=` | 已核对 | `channels-model：tab/标签/选项/校验/占位/禁用原因/toast` channels.test.ts:600–845；`路由与注册表` :845；`共享 key 与失效映射` :859；`默认 bindings：状态条/Provider/9 列/去配置内链` :913；`分页 URL` :1002；`identities/deliveries tab` :1027/:1069；`投递筛选 URL/空态` :1121/:1169；`骨架/首载错误/刷新保留` :1199/:1210/:1258/:1277；`空态` :1291；`只读与权限矩阵` :1318/:1348/:1373/:1393/:1421；`mutation/toast/失效/错误内联` :1449/:1550/:1588/:1656/:1704；`adminErrorMessage 403` :1729 | T3.2（已合并，PR #439） |
| 19 | 任务管理 `AdminTasksPage.tsx`(530) | 调度任务列表/run_now/pause/resume/确认；执行历史筛选分页；15s/30s 轮询 | `TasksPage` · `/admin-v2/tasks?tab=` | 读 `task:job:read`（立即运行 `task:job:run`；暂停/恢复 `task:job:pause`） | `?tab=tasks\|runs`；旧语义文案保留（run/pause/resume toast、失败前缀、toggle reason）；错误改行/按钮就近 + `role="alert"`；执行历史 `?task=&page=` 进 URL（支持总览深链 `?tab=runs&task=<slug>`）；15s/30s 轮询 + `LastUpdated`；按 `canRun/canPause/busy` 禁用/隐藏写按钮并给原因；1024 列压缩 + 结果列限宽（`max-w-[200px] xl:max-w-[320px]`）、375 卡片降级 | 已核对 | `旧语义文案逐字保留` tasks.test.ts:563；`时间/耗时/结果摘要` :608；`权限禁用/URL schema` :652；`确认框错误留框/pending` :814；`Tooltip 截断` :887；`任务页标题/tabs/状态列` :904；`只读/仅 run/仅 pause` :973；`busy 禁用` :1010；`四态矩阵` :1032；`执行历史深链 ?tab=runs&task=` :1097；`历史只读/不存在/空态` :1157；`错误就近 role=alert` :1227/:1283；`轮询 15s/30s + 弹窗暂停` :1360；`LastUpdated 过期` :1393 | T2.10（已合并，PR #431） |
| 20 | 任务板 `AdminAgentTasksPage.tsx`(227) | 派活列表；搜索；状态分段；分页 | `AgentTasksPage` · `/admin-v2/agent-tasks` | 读 `agent:agent:read`（后端无 `agent:task:*` 权限点） | 更名「Agent 任务」（术语表同步）；搜索/状态分段/分页进 URL（`?q=&status=&page=`）；后端无任务详情接口 → 只做列表 parity、不新增详情页；不轮询（聚焦刷新 + 手动刷新）；长文本列限宽（1024 五列不横向溢出） | 已核对 | `路由 implemented/更名 Agent 任务/权限` agent-tasks.test.ts:316；`页面标题/五列/徽标/a11y` :333；`?status/?q/?page 进 URL 与查询 key` :397/:425；`空态区分无筛选/有筛选` :453；`骨架/错误/刷新保留` :486/:521；`纯逻辑：状态解析/标签/徽标/回执/空态/文案/URL` :177–:273 | T2.11（已合并，PR #426） |
| 21 | 审计日志 `AdminAuditPage.tsx`(422)+`AdminAuditTraceSheet.tsx`(249) | 检索(action/起止)；行展开；trace 抽屉；导出 csv/jsonl(5 万上限)；分页 | `AuditPage` · `/admin-v2/audit?action=&from=&to=&page=` | `audit:log:read` / `audit:log:export` | 更多筛选（来源/结果）；action 候选 datalist + 起止时间 + 分页进 URL；`?action=` 直达预填；行展开保留（`DataTable` 追加 `expandedKeys`/`renderExpandedRow`）；导出 `ConfirmDialog` 选格式/条数/5 万上限 + 提交中禁用 + 错误 `adminErrorMessage`，`audit:log:export` 才显示入口；trace 用 `DetailSheet` v2 重写（合并时间线/摘要/截断）；对象列限宽 `max-w-[13rem] break-all`（1280 不溢出，1024 表格容器内横向滚动）；不轮询（聚焦刷新 + 手动刷新） | 已核对 | `buildAuditRequest/候选/非法筛选` audit.test.ts:272/:312/:331/:340；`?action= 直达 + 全筛选 URL` :378；`无导出权限隐藏` :462；`骨架/错误/空态` :479；`invalid_filter` :556；`刷新保留` :589；`行详情/展开` :617/:639；`导出对话框 5 万上限/pending/错误` :671；`TraceSheet 时间线/加载/错误/空 trace` :750/:809；`源码约束（不 import 旧页/不轮询/走 v2 弹层）` :892 | T3.3（已合并，PR #435） |
| 22 | 管理员账号 `AdminAdminsPage.tsx`(646) | 列表搜索；新建；编辑(角色/锁定)；重置密码(一次性)；强制下线；删除(输用户名、最后超管保护) | `AdminsPage` · `/admin-v2/admins` | `*`（`require_admin("*")`，仅 super_admin） | 行操作收 `⋯`；错误入弹窗；禁用原因行内可见（等价 Tooltip）+ title/aria-label；aria 补齐 | 已核对 | `admins-model：口径/禁用原因/表单校验/旧 toast 与 403 语义逐字保留` admins.test.ts:275/:346/:410/:563；`列表/我标记/行操作与禁用原因` :625；`最后超管删除禁用` :702；`URL 状态/空态` :746；`骨架/错误/刷新保留` :811；`新建密码显隐` :882/:950；`编辑锁定` :972；`重置密码/强制下线 ConfirmDialog` :1049；`删除 requireText` :1106；`一次性凭据` :1147 | T3.4（已合并，PR #434） |
| 23 | 403 `AdminForbiddenPage.tsx`(30) | 无权限页（现状不可达） | `ForbiddenPage` · `/admin-v2/403` | — | 权限不足或 `/admin/me` 403 真实可达（壳外路由）；`StatePage` 显示所需权限点；不跳登录、不渲染业务数据 | 已核对 | `StatePage 族：403 显示所需权限点不渲染业务` guard.test.ts:671；`404/连接失败/统一出口` :729；`登录/403 路由启用 + 注册 loader` :954；`隔离约束` :978 | T0.3（已合并，PR #417） |
| 24 | 登录/强制改密 `AdminLoginPage.tsx`(115)+`require-admin.tsx` | 登录；首登强制改密；登录失效回跳 | `LoginPage`/`ForcePasswordChange` · `/admin-v2/login` | — | 显示密码切换；429 `Retry-After`/envelope 倒计时并禁用提交；`next` 仅站内白名单并保留完整 path+search；错误走 `adminErrorMessage`；改密 ≥12 位后清缓存回登录页 `?changed=1` | 已核对 | `safeAdminNext/next 回跳/错误 status/守卫矩阵` guard.test.ts:238/:272/:292/:301/:421；`validatePasswordChange 12 位` :443；`429 倒计时/Retry-After/AdminLoginError` :464/:488/:503/:518；`loginAdminV2 请求/429/401/非 JSON` :537/:564/:623；`LoginPage ?changed=1 + 显隐` :775；`ForcePasswordChange 整屏` :808；`RequireAdminV2 骨架/放行/改密/403/401/5xx` :861/:868/:926 | T0.3（已合并，PR #417） |

## 4. 已知缺口 / 待核实（执行前或执行中处理）

| 项 | 说明 | 处理任务 |
|---|---|---|
| 后端权限点全集 | 已由 T0.1 抄录：`frontend/src/admin-v2/api/permissions.ts` 快照 33 项（31 个具体码 + `notification:*` + `*`），`routes-contract.test.ts` 内置 `文件:行号`；路由级权限以 `routes.tsx` 为准 | T0.1（已完成） |
| Agent 详情 `?tab=` 是否已进 URL | 已核实（T2.6/T2.7/T2.8）：`AgentDetailPage` 用 `?tab=` 驱动 6 组一级 Tab 与二级叶 tab，旧值集合 15 个全支持（`overview/mandate/tools/subscriptions/outputs/rules/channels/commitments/apikeys/runs/cost/context/memory/autonomy/audit`，`prompts` 别名→`context`；未知值回落 `overview`）；T2.6+T2.7+T2.8 已迁 15 个（全部），未迁占位机制保留但当前无未迁 leaf | T2.6 / T2.7 / T2.8（已完成） |
| Context session 权限点 | 已核实（T3.5）：`backend/app/agent/api/admin_context_routes.py` 用 `require_admin("agent:prompt:read")`；前端按 `canReadPrompts` 无权限显示 `ForbiddenInline permission="agent:prompt:read"`，API 403 同样走 `ForbiddenInline` | T3.5（已完成，PR #436） |
| 通知统计卡口径 | 已核实（T3.1）：`backend/app/notification/api/admin_routes.py` 的 `GET /admin/notifications/stats` 只接受 `since`/`until`，不按 recipient/kind/severity/read/channel 过滤 → 统计口径为「按所选时间范围、全部收件人/类型/级别/通道」，KPI 与三张分组卡头均注明 | T3.1（已完成） |
| Agent 任务是否有详情接口 | 已核实（T2.11）：`backend/app/agent/api/admin_agent_routes.py` 只有 `GET /agent-tasks` 列表路由、无任务详情接口 → 只做列表 parity，不新增详情页（无行点击/操作列） | T2.11（已完成） |
| `AgentMemoryTopicPage` 在 v2 壳内导航 | 已核实（T3.5）：共用组件按 `location.pathname.startsWith("/admin")` 判管理端（`/admin-v2` 也命中，走 admin client 正常取数），内部返回与主题互引链接用 `base = /admin/agents/:id` 拼旧路由。按约束不改共用文件：包装页提供 v2 返回链并保证单一 h1；旧链接差异记入 parity #10，由切换 PR 让其仅渲染内容部分或改路由 | T3.5（已核实，PR #436）/ T5.1 收口 |
| 浏览器截图/走查工具 | 仓库无 Playwright/Puppeteer；沿用主 checkout 本地浏览器或 CDP 脚本；不新增前端依赖 | S0 起每个页面任务 |
| `docs/admin-console.md` 陈旧项 | §二 路由清单缺 5 多 2（已记在审计 §1.2） | T4.2 定稿；T5.2 清理 |
| 578–584 对旧 admin 的改动 | 未知；S0 前 rebase 重跑审计计数 | §0.1 第 2 条 |
| 旧 `?focus=` 定位高亮 | 旧 Config/Datasources 支持 `?focus=<key>` 定位高亮（`已定位`、`bg-accent/60`）；v2 按设计 §4.2 不迁 focus 参数，改由页内 `?q=`/`?group=` 搜索与 `?endpoint=` 详情 Sheet 定位；总览深链同步改为 `?endpoint=auction_process`（T4.1 修正） | T4.1（已核对，设计取舍）；如需兼容另开 |
| 旧全局目录检索（CommandMenu） | 旧 `admin-catalog.ts` 让命令面板直达配置项/数据源端点（`/admin/config?q=…&focus=…`、`/admin/datasources?focus=auction_process`）；v2 命令面板按设计只列页面跳转 + 当前页操作 + 全局动作，配置/端点改由页内搜索 | T4.1（已核对，设计取舍） |
| Config/Datasources 轮询节奏 | 旧两页共用 `components/admin/live-refresh.tsx:4` 10s 固定轮询；v2 Config 不轮询（聚焦刷新 + 手动刷新），Datasources 走 `useLiveQuery`（设计 §5.2：30s 上限、弹窗打开暂停） | T4.1（已核对，设计取舍） |
| 旧通知行 `aria-haspopup="dialog"` | 旧 `admin-notifications-states.test.ts:174` 断言列表行带 `aria-haspopup="dialog"`；v2 `ui/data-table.tsx` 行已有 `tabIndex`/`aria-expanded`/`onKeyDown`，通用 `DataTable` 未提供 `aria-haspopup` prop | T4.2（a11y 统一扫） |
| 旧整页 500「服务暂时不可用」 | 旧 `admin-dashboard-states.test.ts:151` 任一来源 500 即整页 ErrorState；v2 改为来源级失败隔离（每个来源只让其绑定卡报 `ErrorState` + `部分来源不可用`，失败 KPI 不写 0，`adminErrorMessage` 译 500→`服务暂时不可用，请稍后重试`） | T4.1（已核对，设计改进） |
| 旧 DatasourceToggleConfirm「重试」按钮 | 旧失败态主按钮文案切「重试」；v2 `ui/confirm-dialog.tsx` 统一保留主按钮文案（`确认启用`/`确认暂停`）仍可重点重试，错误以 `role="alert"` 留在框内不关闭 | T4.1（已核对，统一组件差异） |
