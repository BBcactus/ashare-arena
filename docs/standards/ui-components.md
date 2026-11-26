---
title: 组件与交互规范
aliases: [UI Components, 组件规范, 交互规范]
status: stable
updated: 2026-11-27
tags: [doc/reference, domain/frontend, doc/standards]
code_anchor: [frontend/src/components/ui, frontend/src/components/market/data-state.tsx, frontend/src/pages]
---

# 组件与交互规范

> 本页基于**真实盘点**，不是凭空规定。每一条都先给出「现在长什么样、几处、在哪」，再给「应该长什么样」。
> 盘点范围：`frontend/src/pages/**`、`frontend/src/components/**`（不含 `components/ui/` 本身）。

## 1. 可用的基础组件

`frontend/src/components/ui/` 有 **24 个** shadcn 组件，新代码只能从这里选：

```
alert  avatar  badge  button  card  command  copy-button  dialog
dropdown-menu  input  label  markdown  pagination  popover
scroll-area  separator  sheet  skeleton  table  tabs
textarea  tooltip
```

**Toast / Snackbar 已有**：`components/ui/sonner.tsx` 封装 sonner，`main.tsx:26` 已挂载 `<Toaster />`。当前 4 个使用文件（路径相对 `frontend/src/`，行号指反馈调用）：

| 文件 | 用途 |
|---|---|
| `components/agents/agent-connect-card.tsx:130` | 复制成功 |
| `components/agents/agent-connect-dialog.tsx:95` | 加入群聊成功 |
| `components/capital/deposit-dialog.tsx:78,82` | 已入账的幂等结果（`toast.info`）与新入账成功 |
| `components/chat/dm-view.tsx:101` | 会话切换成功；指令拒绝、执行失败和不支持的指令使用内联 `ErrorState` |

**反馈约定**：成功反馈 → sonner toast；错误反馈 → 内联 `ErrorState`（`components/market/data-state.tsx`，`role="alert"`、`text-destructive`，紧凑场景用 `inline`）。同一操作的同一结果只显示一种反馈，不同时弹 toast 和内联提示；失败分支不调用 `toast.error`。

**没有的，就是没有**（不要自己造，也不要从别处拷）：

| 缺什么 | 现状 | 替代 |
|---|---|---|
| **AlertDialog**（确认弹窗） | 只有静态 `alert.tsx`（一个横幅，不是弹窗） | `Dialog` + 两个按钮（见 §5） |
| 日期选择器 | 无 | 原生 `<input type="date">` 或 `Select` |
| 表单校验库 | 无（无 `react-hook-form` / `zod`） | 手写 `useState` + 内联错误 |

**判定**：先 `ls frontend/src/components/ui/`。想用的东西不在里面，就是**先补 ui 组件，再写页面**——不要在页面里裸写样式（违反根 `CLAUDE.md` 铁律 4）。

## 2. Button 的 variant 与 size

`frontend/src/components/ui/button.tsx:9-33`

| variant | 用途 |
|---|---|
| `default`（实心主色） | **主操作**：新建、提交、保存 |
| `destructive`（红） | **不可逆危险操作**：删除、强制下线、熔断 |
| `outline`（描边） | **次要操作**：筛选、重试、空态里的引导 |
| `secondary` | 中性强调（少用） |
| `ghost`（无底） | 图标按钮、行内操作 |
| `link` | 行内跳转 |

| size | 高度 | 用途 |
|---|---|---|
| `default` | `h-9` | 弹窗底部 |
| `sm` | `h-8`（`text-xs`） | **列表页工具栏** |
| `lg` | `h-10` | 落地页 |
| `icon` | `h-9 w-9` | **只有图标** |

**规范**：

1. **主操作一个页面只有一个**。同时出现「新建」和「导出」时，「新建」是 `default`，「导出」是 `outline`。
2. **`destructive` 只用于真正不可逆的操作**。归档 / 停用**不是**删除，用 `outline`。
3. `size="sm"` 用于所有列表页顶部工具栏，`default` 只用于弹窗底部。
4. `gap-2` 已在 `buttonVariants` 基类里（`[&_svg]:size-4`），**不要**再写 `mr-1`/`mr-2` 给图标留白。

## 3. 「新建」类主按钮

### 3.1 盘点结果

**「新建<对象>」工具栏按钮：10 处 / 8 个文件**

| # | 文件:行 | 文案 | 图标 | variant / size |
|---|---|---|---|---|
| 1 | `frontend/src/pages/admin/AdminAccountsPage.tsx:168` | 新建账户 | **无** | `default` / `sm` |
| 2 | `frontend/src/pages/admin/AdminAdminsPage.tsx:229` | 新建管理员 | **无** | `default` / `sm` |
| 3 | `frontend/src/pages/admin/AdminContestsPage.tsx:221` | 新建赛事 | `Plus mr-1 size-4` | `default` / `sm` |
| 4 | `frontend/src/pages/admin/AdminStrategyPage.tsx:877` | 新建角色 | **无** | `default` / `sm` |
| 5 | `frontend/src/pages/admin/AdminStrategyPage.tsx:1013` | 新建打法 | **无** | `default` / `sm` |
| 6 | `frontend/src/pages/admin/AdminUsersPage.tsx:158` | 新建用户 | **无** | `default` / `sm` |
| 7 | `frontend/src/pages/RolesPage.tsx:513` | 新建角色 | `Plus size-4` | `default` / `sm` |
| 8 | `frontend/src/pages/PlaybooksPage.tsx:393` | 新建打法 | `Plus size-4` | `default` / `sm` |
| 9 | `frontend/src/pages/CapitalPage.tsx:177` | 新建账户 | `Plus mr-1 size-3.5` | `default` / `sm` |
| 10 | `frontend/src/pages/CapitalPage.tsx:219`（**空态**） | 新建账户 | **无** | **`outline`** / `sm` |

**结论**：

- 文案**已经统一**成「新建<对象>」——这是好事，别改。
- **图标 5 处没有、5 处有**，且 `Plus` 的类名有 `mr-1 size-4` / `size-4` / `mr-1 size-3.5` **三种**写法。
- 空态那处用 `outline`（**正确**，空态引导是次要操作），其余 `default`（**正确**）。
- **`AdminStrategyPage` 一个文件里两个「新建」**，说明页签切换下应该复用同一个按钮组件。

### 3.2 规范

```
工具栏「新建」：<Button size="sm" onClick={openCreate}><Plus />新建<对象></Button>
                 ↑ variant 省略（= default）  ↑ 图标不写 className，基类已给 size-4 + gap-2
空态「新建」：  <Button size="sm" variant="outline" onClick={openCreate}>新建<对象></Button>
                 ↑ 空态不加图标（空态文案已经说明了对象）
```

| 维度 | 规定 |
|---|---|
| 文案 | `新建<对象>`，如「新建账户」「新建赛事」。**不写**「+新建账户」「添加账户」「创建账户」 |
| 图标 | 工具栏**必须**有 `<Plus />`，**不写 className** |
| 位置 | 列表页**右上角**（`flex justify-end` 或 `CardHeader` 右侧） |
| variant | 工具栏 `default`；空态 `outline` |
| size | 一律 `sm` |
| 弹窗提交 | 见 §6.3 |

**`Plus` 图标现状（8 处）**：`components/agent-create-dialog.tsx:282`、`components/chat/conversation-list.tsx:208`、`components/chat/identity-rail.tsx:156`、`components/watchlist/add-watch-form.tsx:124`、`pages/admin/AdminContestsPage.tsx:229`、`pages/CapitalPage.tsx:177`、`pages/PlaybooksPage.tsx:393`、`pages/RolesPage.tsx:513`。

### 3.3 迁移表

| 文件:行 | 现在 | 应改成 |
|---|---|---|
| `pages/admin/AdminAccountsPage.tsx:168-170` | `<Button size="sm" onClick={...}>新建账户</Button>` | 加 `<Plus />` |
| `pages/admin/AdminAdminsPage.tsx:235-237` | 无图标 | 加 `<Plus />` |
| `pages/admin/AdminStrategyPage.tsx:882-884` | 无图标 | 加 `<Plus />` |
| `pages/admin/AdminStrategyPage.tsx:1018-1020` | 无图标 | 加 `<Plus />`（并抽公共组件） |
| `pages/admin/AdminUsersPage.tsx:158-160` | 无图标 | 加 `<Plus />` |
| `pages/admin/AdminContestsPage.tsx:229` | `<Plus className="mr-1 size-4" />` | `<Plus />` |
| `pages/RolesPage.tsx:513` | `<Plus className="size-4" />` | `<Plus />` |
| `pages/PlaybooksPage.tsx:393` | `<Plus className="size-4" />` | `<Plus />` |
| `pages/CapitalPage.tsx:177` | `<Plus className="mr-1 size-3.5" />` | `<Plus />` |

## 4. 三件套：空态 / 加载态 / 错误态

### 4.1 唯一实现在 `components/market/data-state.tsx`

```tsx
export function TableSkeleton({ rows = 8 }: { rows?: number })
export function EmptyState({ message }: { message: string })
export function ErrorState({ message, onRetry }: { message?: string; onRetry?: () => void })
```

- `TableSkeleton` → `<div aria-label="加载中">` + 1 行 `h-9` + N 行 `h-8`
- `EmptyState` → `py-10 text-center text-sm text-muted-foreground`，`message || "暂无数据"`
- `ErrorState` → 同上 + `variant="outline" size="sm"` 的「重试」按钮

**已被 11 个文件使用**：`components/layout/notification-bell.tsx`、`components/market/{dragon-tiger-table,limit-up-pool-table,sector-flow-board,stock-detail,stock-table}.tsx`、`pages/admin/AdminNotificationsPage.tsx`、`pages/CandidatesPage.tsx`、`pages/StockDetailPage.tsx` 等。

**`Skeleton` 本身在 68 个 tsx 里出现**——大部分是页面自己拼的骨架，没走 `TableSkeleton`。

### 4.2 现状问题

| 问题 | 现状 | 数量 |
|---|---|---|
| 空态文案不统一 | 「暂无比赛。」「还没有 agent」「没有符合条件的 agent」「这组条件下没有记录」「暂无数据」「还没有笔记。」 | **28 处** |
| 空态实现不统一 | 有的用 `EmptyState`，有的写 `<p className="py-6 text-center text-sm text-muted-foreground">` | 混用 |
| 错误态不统一 | 有的用 `ErrorState`，有的写内联 `<Alert>`，有的只 `return null` | 混用 |
| 加载态 | 有的 `TableSkeleton`，有的 `<Skeleton className="h-64 w-full" />`，有的干脆不显示 | 混用 |

### 4.3 规范

**必须用 `data-state.tsx` 三件套**，顺序固定：

```tsx
if (query.isLoading) return <TableSkeleton rows={8} />;
if (query.isError) return <ErrorState message={(query.error as Error).message} onRetry={() => query.refetch()} />;
if (!query.data?.items.length) return <EmptyState message="还没有<对象>" />;
```

**空态文案模板**（三选一，按场景）：

| 场景 | 文案 | 例 |
|---|---|---|
| 一条都没有 | `还没有<对象>` | 「还没有账户」 |
| 有但被筛掉 | `没有符合条件的<对象>` | 「没有符合条件的 agent」 |
| 需要说明原因 | 显示后端 `gap` 字段 | `pages/IndexDetailPage.tsx:141` `history.data?.gap ?? "暂无该指数日线"` |

**禁止**：

- ❌ 空态文案带句号（「暂无比赛。」→「暂无比赛」）。**全仓 1 处**：`pages/admin/AdminDashboardPage.tsx:309`
- ❌ `data ?? []` 把错误变成空态
- ❌ 错误只 `console.error` 不显示
- ❌ 加载态什么都不渲染（白屏分不清「加载中」和「挂了」）

## 5. 确认弹窗（危险操作）

**现状**：

- **没有 AlertDialog 组件**（`components/ui/` 只有静态 `alert.tsx`）
- **全仓仅 1 处 `window.confirm`**：`frontend/src/pages/admin/AdminAccountsPage.tsx:304`
- 其它删除/危险操作**直接执行**，没有二次确认

**规范**：

```
危险操作（删除 / 强制下线 / 熔断 / 清空）
  → <Dialog> + 标题「删除<对象>？」+ 说明「此操作不可撤销」
  → DialogFooter: [取消 outline] [删除 destructive]
次要操作（归档 / 停用）
  → 直接执行，不做确认
```

- **禁止 `window.confirm`**（不可样式化、阻塞渲染、移动端丑）
- 危险按钮文案**必须是动词**（「删除」），不是「确定」
- 弹窗里必须写清**具体对象名**（「删除账户「张三」？」），不能只说「确定删除吗」

## 6. 弹窗（Dialog）与抽屉（Sheet）

### 6.1 选用

| 用 Dialog | 用 Sheet |
|---|---|
| 表单（新建/编辑） | 详情（只读长内容） |
| 确认 | 筛选面板 |
| 短内容、需要焦点 | 侧边滑出的记录详情（如 `components/agents/agent-record-sheet.tsx`） |

**现状**：`Dialog` 被 24 个文件引用，`Sheet` 被 9 个引用。**都合理**，但同一类内容要用同一种。

### 6.2 结构

```tsx
<Dialog open={open} onOpenChange={setOpen}>
  <DialogContent>
    <DialogHeader>
      <DialogTitle>新建<对象></DialogTitle>
      <DialogDescription>一句话说明这是什么</DialogDescription>   {/* 可选但要写 */}
    </DialogHeader>
    {/* 表单 */}
    <DialogFooter>
      <Button variant="outline" onClick={() => setOpen(false)}>取消</Button>
      <Button disabled={mutation.isPending} onClick={() => mutation.mutate()}>
        {mutation.isPending ? "提交中…" : "创建"}
      </Button>
    </DialogFooter>
  </DialogContent>
</Dialog>
```

**规范**：

1. **`DialogTitle` 与触发按钮文案一致**（「新建账户」→ 标题「新建账户」）。现状**已经一致**（`AdminAccountsPage.tsx:327`、`AdminAdminsPage.tsx:382`、`AdminContestsPage.tsx:235`、`AdminStrategyPage.tsx:1110,1202`、`AdminUsersPage.tsx:285`、`CapitalPage.tsx:362`、`PlaybooksPage.tsx:546`、`RolesPage.tsx:687`、`components/agent-create-dialog.tsx:289`）。
2. 提交按钮在**右**，取消在**左**。
3. 提交中要 `disabled` + 改文案（「提交中…」），防重复提交。

### 6.3 弹窗提交按钮文案

**现状：20 处，4 种文案**

| 文案 | 处数 | 语义 |
|---|---|---|
| 「保存」 | **10** | 编辑已有对象 |
| 「创建」 | **7** | 新建对象 |
| 「确认」 | **2** | 确认类弹窗 |
| 「新建」 | **1** | ← **不一致**：`pages/admin/AdminAccountsPage.tsx:392` |

**规范**：

| 弹窗类型 | 文案 |
|---|---|
| 新建 | **创建** |
| 编辑 | **保存** |
| 确认 | **确认** |
| ❌ 禁止 | 「新建」（与触发按钮重复，且语义错——它是提交不是打开） |

**迁移**：✅ item 106 已完成——`pages/admin/AdminAccountsPage.tsx` 的「新建」→「创建」（补齐 pending 态「创建中…」）。
item 106 复核时 DialogFooter 已长到 20+ 处，新增的都是「创建 / 保存 / 确认」，口径没再漂。

## 7. 图标按钮（`size="icon"`）

### 7.1 盘点结果

**42 个 `<Button size="icon">`，分布 21 个文件**（另有 2 处非 `Button` 元素也用 `size="icon"`，`grep -c 'size="icon"'` 得到 44）：

| 文件 | 数量 |
|---|---|
| `components/chat/identity-rail.tsx` | 4 |
| `components/chat/room-composer.tsx` | 4 |
| `pages/admin/AdminDatasourcesPage.tsx` | 4 |
| `pages/NewsPage.tsx` | 3 |
| `components/chat/room-view.tsx` | 3 |
| `pages/admin/AdminAgentsPage.tsx` | 3 |
| `pages/AgentsPage.tsx` | 2 |
| `pages/LimitUpPage.tsx` | 2 |
| `components/chat/attachments.tsx` | 2 |
| `components/chat/input-bar.tsx` | 2 |
| `components/layout/app-layout.tsx` | 2 |
| `components/market/stock-detail.tsx` | 2 |
| 其余 9 个文件各 1（`AccountDetailPage` / `AccountsPage` / `AgentDetailPage` / `CapitalPage` / `chat/dm-view` / `layout/notification-bell` / `notification/notification-row` / `portfolio/order-panel` / `watchlist/watch-table`） | 9 |

**无障碍覆盖**（item 106 复测：46 个 `<Button size="icon">`）：

| 状态 | 数量 | 占比 |
|---|---|---|
| 有 `aria-label`（写在 `<Button>` 本体） | **46** | 100% |
| 有 `Tooltip` 包裹 | 8 | 17% |

**上面那张「缺 9 处」的表是假阳性，已作废。** 根因：审计用 `/<Button[^>]*>/` 抓开标签，
属性里有 `onClick={() => …}` 时正则会在 `=>` 的 `>` 处提前截断，于是后面明明写着的
`aria-label` 落在截断之外，被判成缺失。真正的情况是：41 处标签本来就在按钮上，
另外 5 处（`AccountDetailPage` / `AccountsPage` / `AgentDetailPage` / `AgentsPage` /
`CapitalPage` 的返回按钮）写在 `asChild` 的子 `<Link>` 上——运行时有效，静态查不到。
item 106 把这 5 处上移到 `<Button>`（Slot 透传，渲染不变），现在 46/46 都能机器校验。

教训：**审计脚本的正则要按 JSX 实际语法写**（花括号嵌套 + 引号），别用 `[^>]*`；
否则统计出的「违规数」本身不可信，修起来是白工。

### 7.2 规范

```tsx
<Tooltip>
  <TooltipTrigger asChild>
    <Button size="icon" variant="ghost" aria-label="刷新">
      <RefreshCw />
    </Button>
  </TooltipTrigger>
  <TooltipContent>刷新</TooltipContent>
</Tooltip>
```

| 规则 | 说明 |
|---|---|
| **必须** `aria-label` | 屏幕阅读器唯一的信息来源 |
| **必须** `Tooltip` | 视觉用户看不出图标含义 |
| `aria-label` 与 `TooltipContent` **文案一致** | 不一致 = 两套说法 |
| 行内表格操作用 `variant="ghost"` | 有底会太吵 |
| 图标**不写** `className` 控制尺寸 | 基类 `[&_svg]:size-4` 已给 |

**本规范由什么保证**：✅ `frontend/scripts/lint-ui-standards.mjs`（零依赖，`npm run lint` 与 CI 都跑）：
`<Button size="icon">` 缺 `aria-label` 直接报错并退出码 1；`asChild` 时也要求写在 `<Button>` 上，
写在子节点算违规（宁可静态查不到就等于没有）。

## 8. 表单校验提示

**现状**：`text-destructive` 出现 **136 处**，写法各异。

**规范**：

```tsx
<div className="space-y-1.5">
  <Label htmlFor="name">名称</Label>
  <Input id="name" aria-invalid={!!error} aria-describedby={error ? "name-error" : undefined} />
  {error ? <p id="name-error" className="text-xs text-destructive">{error}</p> : null}
</div>
```

| 规则 | 说明 |
|---|---|
| 错误文案在**输入框下方** | 用内联 `ErrorState`（紧凑场景用 `inline`），不要弹错误 toast、不要只变红框 |
| 用 `text-xs text-destructive` | 统一字号与颜色 |
| 必须 `aria-invalid` + `aria-describedby` | 无障碍 |
| **提交失败的错误**放弹窗底部，不是字段下方 | 后端错误没有字段归属，用内联 `ErrorState` |

**现状问题**：大部分表单没有 `aria-invalid`/`aria-describedby`，只有视觉红字。

## 9. 表格

| 维度 | 规范 |
|---|---|
| 空态 | `EmptyState`，**不渲染 `<thead>` + 空 `<tbody>`** |
| 加载态 | `TableSkeleton`，**不渲染空表格** |
| 数字列 | `text-right tabular-nums`（等宽，小数点对齐） |
| 涨跌列 | `changeClass(value)`（`frontend/src/lib/format.ts`），红涨绿跌 |
| 行内操作 | 图标按钮 + `aria-label` + `Tooltip`，最多 **3 个**，多的进 `DropdownMenu` |
| 分页 | 用 `components/ui/pagination.tsx` 的 `Pagination`（页码）或 `CursorPagination`（游标），**不要自己写「上一页/下一页」**；游标只显示总数和前后翻页，不显示页码，游标栈由业务组件维护 |

**现状**：`components/ui/table.tsx` 与 `components/ui/pagination.tsx` 都有，但**并非所有列表页都用 pagination**（部分用「加载更多」）。两者都允许，同一页面只选一种。

## 10. 本规范由什么保证

**能机器查的只有两条，但这两条已经真的在 CI 里跑**（`npm run lint` → `frontend/scripts/lint-ui-standards.mjs`，
零依赖、不需要 eslint；item 106 落地）。为什么不用 ESLint：本仓库没有 eslint 依赖与配置，
装 `eslint` + `eslint-plugin-jsx-a11y` 是新增前端依赖，得先过「要新增依赖先问」这一关；
对这两条结构检查，一个 120 行的 Node 脚本扫描到的范围和插件一样，还不用维护 ignore 清单。

| 规范 | 现状 | 应该写成什么 |
|---|---|---|
| 「新建」按钮有 `<Plus />` 且不写 className | ⬜ 5 处缺失、3 种写法 | ESLint：`<Button>` 子元素含「新建」时必须含 `<Plus />`；`<Plus className=...>` 报错 |
| 弹窗提交文案 ∈ {创建, 保存, 确认} | ✅ 0 违规（`lint-ui-standards.mjs` 扫 DialogFooter） | 同上 |
| 图标按钮必须有 `aria-label` | ✅ 0 违规（46/46，`lint-ui-standards.mjs`） | 自写脚本代替 `eslint-plugin-jsx-a11y`（本仓库不装 eslint，见下） |
| 空态用 `EmptyState` | ⬜ 28 处自写 | 扫描脚本：`pages/**` 里出现 `py-10 text-center text-sm text-muted-foreground` 就报错 |
| 禁 `window.confirm` | ⬜ 1 处 | ESLint `no-alert` |
| 空态文案不带句号 | ⬜ 1 处 | 扫描脚本 |
| 三件套齐全 | ⬜ | 代码评审清单（[frontend-integration-checklist](frontend-integration-checklist.md)） |

⬜ 的由后续切片实现。「空态用 `EmptyState`」「禁 `window.confirm`」「空态文案不带句号」三条同样是
结构检查，可以直接加进 `lint-ui-standards.mjs`（不需要新依赖）；`<Plus />` 那条要先定「图标尺寸谁说了算」，
现在 5 处各写各的 `className`，定完再上规则。
