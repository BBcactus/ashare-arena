---
title: 组件与交互规范
aliases: [UI Components, 组件规范, 交互规范]
status: stable
updated: 2026-12-21
tags: [doc/reference, domain/frontend, doc/standards]
code_anchor: [frontend/src/components/ui, frontend/src/components/market/data-state.tsx, frontend/src/pages]
---

# 组件与交互规范

> 本页基于**真实盘点**，不是凭空规定。每一条都先给出「现在长什么样、几处、在哪」，再给「应该长什么样」。
> 盘点范围：`frontend/src/pages/**`、`frontend/src/components/**`（不含 `components/ui/` 本身）。

## 1. 可用的基础组件

`frontend/src/components/ui/` 有 **31 个**组件（`ls frontend/src/components/ui/*.tsx | grep -v '\.test\.tsx'`，2026-12-15 复核），新代码只能从这里选：

```
alert  avatar  badge  button  card  checkbox  command  copy-button
data-table  dialog  dropdown-menu  error-boundary  input  label
markdown  pagination  popover  scroll-area  search-input
segmented-control  select  separator  sheet  skeleton  sonner
structured-value  switch  table  tabs  textarea  tooltip
```

其中五个不是 shadcn 原件而是本地封装，别去找上游文档：`copy-button.tsx`（复制到剪贴板 + toast）、
`search-input.tsx`（带清除按钮的搜索框，S6 统一）、`segmented-control.tsx`（分段控件，S6 统一）、
`select.tsx` / `checkbox.tsx`（原生 `<select>` / `<input type="checkbox">` 的统一外观，W5 新增：
原生元素自己的标签、键盘和表单语义不动，少量固定选项的表单字段别再各页手写原生控件；
选项多、要搜索或分组时用 `Popover` + `Command` 搜索单选（v2 页面沿用各自 `OptionPicker`），不要混用两套）。

管理后台 v2（`frontend/src/admin-v2/ui/`）在基础组件上再加一层页面级封装（`DataTable`、`PageHeader`、`FilterBar`、`AsyncContent`/`StatePage`、`StatusBadge`、`ConfirmDialog`、`FormSheet`/`DetailSheet`）。其中 `AdminMarkdown` 包装共享 `components/ui/markdown.tsx`，把标题整体降一级（h1→h2、h2→h3、h3→h4）以保证页面唯一 h1，同时保留 GFM 表格与任务列表；v2 页面正文/详情统一用它。后台 v2 作用域类（`frontend/src/index.css`）只在 `.admin-v2` 子树内补齐对比度：`.admin-v2` / `.dark.admin-v2` 覆盖 `--destructive`/`--destructive-foreground`（浅色红 600+白字、深色 red-400+深色前景，避免通用 destructive 在白底 ≈3.76:1 或近黑底 ≈1.99:1）；`.admin-v2:not(.dark)` 另覆盖 `--muted-foreground`（42%，对白/muted ≥5.1）和 `.text-up`/`.text-down`（深红/深绿 ≥4.9）；`StatusBadge` 浅色状态字用 700 色、深色 400，均 ≥4.5。不作用于主应用与旧 `/admin`。

**Toast / Snackbar 已有**：`components/ui/sonner.tsx` 封装 sonner，`main.tsx:26` 已挂载 `<Toaster />`。当前 3 个使用文件（路径相对 `frontend/src/`，行号指反馈调用，2026-11-27 复核）：

| 文件 | 用途 |
|---|---|
| `components/agents/agent-connect-card.tsx:130` | 复制成功 |
| `components/agents/agent-connect-dialog.tsx:95` | 加入群聊成功 |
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

**「新建<对象>」按钮：10 处 / 9 个文件，已全部收敛（S6）**

| # | 文件:行 | 文案 | 图标 | variant / size |
|---|---|---|---|---|
| 1 | `pages/admin/AdminAccountsPage.tsx:165` | 新建账户 | `<Plus />` | `default` / `sm` |
| 2 | `pages/admin/AdminAdminsPage.tsx:233` | 新建管理员 | `<Plus />` | `default` / `sm` |
| 3 | `pages/admin/AdminContestsPage.tsx:219` | 新建赛事 | `<Plus />` | `default` / `sm` |
| 4 | `pages/admin/AdminStrategyPage.tsx:881` | 新建角色 | `<Plus />` | `default` / `sm` |
| 5 | `pages/admin/AdminStrategyPage.tsx:1005` | 新建打法 | `<Plus />` | `default` / `sm` |
| 6 | `pages/admin/AdminUsersPage.tsx:162` | 新建用户 | `<Plus />` | `default` / `sm` |
| 7 | `pages/RolesPage.tsx:194` | 新建角色 | `<Plus />` | `default` / `sm` |
| 8 | `pages/PlaybooksPage.tsx:199` | 新建打法 | `<Plus />` | `default` / `sm` |
| 9 | `pages/CapitalPage.tsx:180` | 新建账户 | `<Plus />` | `default` / `sm` |
| 10 | `components/agents/outputs-tab.tsx:188`（产出页签） | 新建产出 | `<Plus />` | `default` / `sm` |

另有 **3 处空态「新建」**：`pages/CapitalPage.tsx:238`、`pages/PlaybooksPage.tsx:218`、`pages/RolesPage.tsx:226`——都是 `outline` / `sm`、不带图标（空态引导是次要操作，正确）。

还有 **2 处表单内的「新建关联对象」**：`components/agents/agent-dialogs.tsx:180`（新建角色）、`:214`（新建打法），`variant="link"`，在编辑弹窗里就地开子弹窗。它们不是页头工具栏按钮，不套 §3.2 的默认样式。

**结论**：

- 文案统一「新建<对象>」，`Plus` 一律不写 `className`，尺寸由 Button 基类给——S6 已收敛，`lint-ui-standards.mjs` 的 `plus-icon-classname` 规则守着（0 违规）。
- **`AdminStrategyPage` 一个文件里两个「新建」**（角色 / 打法两个页签），目前各自复制一遍；真要动它再抽公共按钮，别为抽而抽。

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

**`<Plus />` 现状（18 处 / 16 个文件，2026-11-27 复核）**——含上表 10 处工具栏按钮；余下为「添加」类操作，同样不写 `className`：

`components/agent-create-dialog.tsx:291`、`components/agents/agent-connect-dialog.tsx:144`、`components/agents/agent-subscription-panel.tsx:376`、`components/calendar/owner-entry-dialog.tsx:66`、`components/chat/conversation-list.tsx:249`、`components/chat/identity-rail.tsx:149`、`components/watchlist/add-watch-form.tsx:242,332`、`components/agents/outputs-tab.tsx:188`、`pages/admin/AdminAccountsPage.tsx:176`、`pages/admin/AdminAdminsPage.tsx:234`、`pages/admin/AdminContestsPage.tsx:220`、`pages/admin/AdminStrategyPage.tsx:882,1006`、`pages/admin/AdminUsersPage.tsx:163`、`pages/CapitalPage.tsx:188`、`pages/PlaybooksPage.tsx:200`、`pages/RolesPage.tsx:202`。

### 3.3 迁移状态：已完成（S6）

上版本文档里的迁移表（5 处补 `<Plus />`、4 处去掉 `className`）在 S6 已全部执行，`lint-ui-standards.mjs` 现在会拦住回退。这里不再保留逐条迁移表——它只会过期。

## 4. 三件套：空态 / 加载态 / 错误态

### 4.1 唯一实现在 `components/market/data-state.tsx`

```tsx
export function TableSkeleton({ rows = 8 }: { rows?: number })
export function EmptyState({ message, action, actionLabel = "清除筛选", onClear, inline = false })
export function ErrorState({ message, onRetry, inline = false })
export function InvalidFilterState({ message, hint }: { message: string; hint?: string })
```

- `TableSkeleton` → `role="status" aria-live="polite" aria-busy="true"` + 1 行 `h-9` + N 行 `h-8`，读屏会念一次「加载中」
- `EmptyState` → `flex flex-col gap-3 py-10 text-sm text-muted-foreground`，`message || "暂无数据"`；**不传回调就没有按钮**——无数据不是刷新按钮的理由。有筛选且用户能脱困时传 `onClear`（文案默认「清除筛选」），要别的动作传 `action`（按钮/Link），`action={false}` 表示明确不要任何动作；`inline` 用于表格行内（`flex-row items-center py-0`）
- `ErrorState` → 同上 + `role="alert"` + `text-destructive`；**只有传了 `onRetry` 才渲染「重试」**，没有真实重试入口就不造按钮
- `InvalidFilterState` → 参数不合法、请求根本没发时的占位（红字 + 灰色提示），语义是「筛选条件不合法，优待补全」，不是「没有数据」；输入框自己带 `role="alert"` 的可见提示

**使用面（2026-11-27 复核）**：三件套被 **78 个文件**引用（`EmptyState` 65、`ErrorState` 57、`TableSkeleton` 13，有重叠）。

**`Skeleton` 本身在 65 个 tsx 里出现**——大部分是页面自己拼的骨架，没走 `TableSkeleton`。这不算违规（形状各异），但表格列表页应当用 `TableSkeleton`。

**已知例外**：`pages/admin/AdminContextSessionPage.tsx:108` 与 `pages/admin/AdminContextTab.tsx:94` 各有一个本地 `EmptyCard`（吃 `{title, hint}` 结构体，按状态给不同文案）。它们没走 `EmptyState`，是 S8 之前的遗留；要统一得先把这两个文件的空态状态机并起来，不在门禁范围（`lint-ui-standards.mjs` 只认 `EmptyCard` 这个组件名，不展开看实现）。

### 4.2 现状问题

| 问题 | 现状 | 数量 |
|---|---|---|
| 空态实现不统一 | 手写裸 `<p>/<div className="…text-muted-foreground…">` 的空态 | **15 处**（`lint-ui-standards.mjs` 的 `inline-empty-state`，已进 baseline） |
| 空态文案不统一 | 「暂无比赛」「还没有 agent」「没有符合条件的 agent」「这组条件下没有记录」「暂无数据」「还没有笔记」 | 混用 |
| 空态文案带句号 | 「正文为空。」「还没有事件。」「今天还没有记录。」 | **22 处**（`check-copy.mjs` 的 `empty-copy-period`，已进 baseline） |
| 错误态不统一 | 有的用 `ErrorState`，有的写内联 `<Alert>`，有的只 `return null` | 混用 |
| 加载态 | 有的 `TableSkeleton`，有的 `<Skeleton className="h-64 w-full" />`，有的干脆不显示 | 混用 |

手写空态存量清单（15 处，S8 只入 baseline 不改代码）：`components/agents/agent-feed.tsx` 2、`components/agents/agent-overview.tsx` 1、`pages/AccountsPage.tsx` 1、`pages/CapitalPage.tsx` 1、`pages/NewsPage.tsx` 1、`pages/admin/AdminAccountsPage.tsx` 3、`pages/admin/AdminDataHealthPage.tsx` 2、`pages/admin/AdminEventsPage.tsx` 2、`pages/admin/AdminPromptTab.tsx` 1、`pages/admin/AdminRiskPage.tsx` 1。

### 4.3 规范

**必须用 `data-state.tsx` 三件套**，顺序固定（`lib/list-state.ts` 的 `listStateKind` 把同样的优先级写成了纯函数，可单测）：

```tsx
if (invalidFilter) return <InvalidFilterState message="筛选条件不合法，已暂停加载" hint="补全或清空后会自动继续" />;
if (query.isPending && !rows.length) return <TableSkeleton rows={8} />;
if (query.isError && !rows.length) return <ErrorState message={(query.error as Error).message} onRetry={() => query.refetch()} />;
if (!rows.length) return <EmptyState message={hasFilters ? "没有符合条件的<对象>" : "还没有<对象>"} onClear={hasFilters ? clearFilters : undefined} />;
// 有旧数据但刷新失败：表格照常显示，上面加一条 inline ErrorState（真实 refetch），不把过期数据伪装成最新
{query.isError ? <ErrorState inline message={`刷新失败，下面仍是上次的结果：${message}`} onRetry={() => query.refetch()} /> : null}
```

参数非法（如 UUID 输入只打了一半）时必须：**不发请求**（query `enabled: false`）、**不显示「没有数据」**、输入框旁给可见提示并 `aria-describedby` 关联；清空或改对后自动恢复。

**空态文案模板**（三选一，按场景）：

| 场景 | 文案 | 例 |
|---|---|---|
| 一条都没有 | `还没有<对象>` | 「还没有账户」 |
| 有但被筛掉 | `没有符合条件的<对象>` | 「没有符合条件的 agent」 |
| 需要说明原因 | 显示后端 `gap` 字段 | `pages/IndexDetailPage.tsx:141` `history.data?.gap ?? "暂无该指数日线"` |

**禁止**：

- ❌ 空态文案带句号（「暂无比赛。」→「暂无比赛」）。当前存量 **22 处**，集中在 `components/agents/**`（agent-feed / agent-overview / agent-dynamic / agent-connect-card / agent-connect-dialog）与 `pages/admin/AdminContextSessionPage.tsx`；规则 `empty-copy-period` 已上，改完一处 baseline 就少一条。
- ❌ 手写空态：`rows.length === 0 ? <p className="…text-muted-foreground">…</p> : …`。当前存量 **15 处**，规则 `inline-empty-state` 已上。
- ❌ `data ?? []` 把错误变成空态
- ❌ 错误只 `console.error` 不显示
- ❌ 加载态什么都不渲染（白屏分不清「加载中」和「挂了」）
- ❌ 无回调的假按钮：`onClick={() => window.location.reload()}`、`onRetry={undefined}` 却渲染「重试」、把网络/参数错误说成「暂无数据」
- ❌ mutation 错误（提交/撤单/改单）伪造 `refetch` 重试——用户重新点原按钮才是重试，错误用 `role="alert"` 呈现即可

## 5. 确认弹窗（危险操作）

**现状**：

- **没有 AlertDialog 组件**（`components/ui/` 只有静态 `alert.tsx`）
- **全仓 0 处 `window.confirm`**（S7 清掉了最后一处 `pages/admin/AdminAccountsPage.tsx`；`lint-ui-standards.mjs` 的 `no-window-confirm` 规则守着，回退即红）
- 其它删除/危险操作走 `Dialog` + `destructive` 按钮，标题写对象名（`pages/admin/AdminAccountsPage.tsx:409`「删除账户」、`AdminUsersPage.tsx:444`「删除」、`PlaybooksPage.tsx:383`「删除」等）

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

**现状**：`Dialog` 被 30 个文件引用，`Sheet` 被 11 个引用（2026-11-27 复核）。**都合理**，但同一类内容要用同一种。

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

1. **`DialogTitle` 与触发按钮文案一致**（「新建账户」→ 标题「新建账户」）。现状**已一致**：`AdminAccountsPage.tsx:330`、`AdminAdminsPage.tsx:377`、`AdminContestsPage.tsx:226`、`AdminStrategyPage.tsx:1087,1177`、`AdminUsersPage.tsx:286`、`CapitalPage.tsx:386`、`PlaybooksPage.tsx:199`（编辑 → `:346`）、`RolesPage.tsx:335`、`components/agent-create-dialog.tsx:298`、`components/strategy/create-dialogs.tsx:111,186`。
2. 提交按钮在**右**，取消在**左**；取消用 `<DialogClose asChild>` 包 `Button`（或同一个 `setOpen(false)`），Esc / 右上关闭 / 取消三条路等价。提交中禁用取消可以，但不要为「防误关」常态禁用——用户必须能退出。
3. 提交中要 `disabled` + 改文案（「提交中…」），防重复提交。
4. 长内容不写死高度：`DialogContent` 与 `SheetContent` 基础类默认 `max-h-[85dvh] overflow-y-auto`（W5），超长表单/详情在弹层内部滚动；确有页面级更小上限时按单页 `className` 覆盖，不改共用底座。
5. 确认弹窗只用于**不可逆或高影响**动作，标题/描述写清对象与后果；普通保存、筛选、查看不加确认。危险动作的失败结果留在弹窗内（`role="alert"`），不要关掉弹窗吞掉错误。

### 6.3 弹窗提交按钮文案

**现状：`DialogFooter` 里的单行动作文案 28 处，11 种**

| 文案 | 处数 | 语义 |
|---|---|---|
| 「保存」 | **8** | 编辑已有对象 |
| 「创建」 | **6** | 新建对象 |
| 「删除」 | **5** | 危险操作（动词，正确） |
| 「确认」 | **2** | 确认类弹窗 |
| 「解除」/「重置」/「停用」/「发布」/「确认发布」/「确认入账」/「归档该账户」 | 各 **1** | 各自指代具体动作（动词，正确） |
| 「新建」 | **0** | ✅ 已清零（item 106 的最后一处在 `AdminAccountsPage`） |

**规范**：

| 弹窗类型 | 文案 |
|---|---|
| 新建 | **创建** |
| 编辑 | **保存** |
| 确认 | **确认** |
| ❌ 禁止 | 「新建」（与触发按钮重复，且语义错——它是提交不是打开） |

**迁移**：✅ item 106 已完成——`pages/admin/AdminAccountsPage.tsx` 的「新建」→「创建」（补齐 pending 态「创建中…」）。
item 106 复核时 DialogFooter 已长到 20+ 处，新增的都是「创建 / 保存 / 确认」，口径没再漂。
S8 起由 `lint-ui-standards.mjs` 的 `dialog-submit-label` 规则守：`DialogFooter` 区块里单独一行写「新建/添加/新增」直接报错。

## 7. 图标按钮（`size="icon"`）

### 7.1 盘点结果

**51 处 `<Button size="icon">`，分布 29 个业务文件**（另有 `components/ui/search-input.tsx` 内部 1 处，`grep -c 'size="icon"'` 全 `src` 得到 54，差值来自非 `Button` 元素；统计口径见 `lint-ui-standards.mjs` 的输出）：

| 文件 | 数量 |
|---|---|
| `components/chat/identity-rail.tsx` | 4 |
| `components/chat/room-composer.tsx` | 4 |
| `pages/admin/AdminDatasourcesPage.tsx` | 4 |
| `components/chat/room-view.tsx` | 3 |
| `pages/admin/AdminAgentsPage.tsx` | 3 |
| `components/chat/attachments.tsx`、`components/chat/input-bar.tsx`、`components/layout/app-layout.tsx`、`components/layout/page-header.tsx`、`components/market/stock-detail.tsx`、`pages/CalendarPage.tsx`、`pages/ChatPage.tsx`、`pages/LimitUpPage.tsx`、`pages/NewsPage.tsx` | 各 2 |
| 其余 15 个文件各 1（`chat/chat-display`、`chat/chat-header`、`chat/conversation-list`、`chat/dm-view`、`layout/global-search`、`layout/notification-bell`、`notification/notification-row`、`portfolio/order-panel`、`strategy/playbook-multi-select`、`watchlist/add-watch-form`、`watchlist/watch-table`、`AgentDetailPage`、`AgentsPage`、`admin/AdminContextSessionPage`、`admin/AdminPromptTab`） | 15 |

**无障碍覆盖**（2026-11-27 复核）：

| 状态 | 数量 | 占比 |
|---|---|---|
| 有 `aria-label`（写在 `<Button>` 本体） | **52/52** | 100%（`lint-ui-standards.mjs` 0 违规） |
| 有 `Tooltip` 包裹 | 19 | 37%（`<Tooltip>` 18 处 / 11 个文件） |

**上面那张「缺 9 处」的表是假阳性，已作废。** 根因：审计用 `/<Button[^>]*>/` 抓开标签，
属性里有 `onClick={() => …}` 时正则会在 `=>` 的 `>` 处提前截断，于是后面明明写着的
`aria-label` 落在截断之外，被判成缺失。当时真正的情况是：41 处标签本来就在按钮上，
另外 5 处（`AccountDetailPage` / `AccountsPage` / `AgentDetailPage` / `AgentsPage` /
`CapitalPage` 的返回按钮）写在 `asChild` 的子 `<Link>` 上——运行时有效，静态查不到。
item 106 把这 5 处上移到 `<Button>`（Slot 透传，渲染不变），之后新增的图标按钮也都写在按钮本体上，
现在 52/52 都能机器校验。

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
| **非图标触发器必须可聚焦** | 徽标等非按钮元素做触发器时给 `tabIndex={0}` + `role="button"`，并支持点击/Enter/Space/Esc（Enter/Space 要 `preventDefault` 防滚动）；首次 tap/click 打开、再次关闭；只靠 hover 会让键盘与触屏用户拿不到明细。新代码适用，存量 `Hint` 触发器待补 |
| `TooltipContent` **必须限宽断行** | 加 `max-w-[min(90vw,28rem)] whitespace-normal`；超长代码串再包 `break-all`，防止浮层超出视口 |

**本规范由什么保证**：✅ `frontend/scripts/lint-ui-standards.mjs`（零依赖，`npm run lint` 与 CI 都跑）：
`<Button size="icon">` 缺 `aria-label` 直接报错并退出码 1；`asChild` 时也要求写在 `<Button>` 上，
写在子节点算违规（宁可静态查不到就等于没有）。存量债走 `frontend/scripts/baseline-ui-standards.txt`，
只拦新增（`--write-baseline` 收敛基线，`--no-baseline` 看全量）。

## 8. 表单校验提示

**现状**：`text-destructive` 出现 **173 处**（2026-11-27 复核），写法各异。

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
| 列对齐 | 表头跟随列语义：文本列（名称、说明、标签、状态、标识、操作）th 与 td 同为左对齐；数值列（金额、价格、数量、比例）th 与 td 同时 text-right，保持同轴。混合文案按列用途确定，不因文字含数字自动右对齐；确需居中（名次等）显式 text-center。禁止全局 `!important` 强制表头居中，也禁止全局强制 td 右对齐 |
| 数字列 | `text-right tabular-nums`（等宽，小数点对齐） |
| 统一外观 | 公共 Table 提供淡色表头、40px 表头高度、12px 单元格留白、行悬停；Badge 全局不拆字。业务页只配置列宽与列语义 |
| 管理列表窄屏 | `Table mobileLayout="cards"` + `TableCell label="字段"`：小于 640px 隐藏列头，正文转双列记录卡片；首列身份和末列操作通栏 |
| 身份 / 时间 / 操作 | 后台复用 `components/admin/table-presentation.tsx` 的 TableIdentity、TableTime、RowActions；TooltipProvider 由根 `src/main.tsx` 统一提供、`delayDuration=200`；两套榜单在 SSR/独立测试中自带同值 Provider（`leaderboard-stale-render.test.ts` 约束），页面不要再逐层新建 |
| 涨跌列 | `changeClass(value)`（`frontend/src/lib/format.ts`），红涨绿跌 |
| 宽表横滚 | 内容宽于容器时在**容器内**横滚（`Table` 内层滚动），不裁列、不制造页面级横溢；溢出时滚动容器可聚焦（`role="group"` + `aria-label="表格内容可横向滚动"`），左右边缘用渐隐提示还有内容，滚到两端各自隐藏 |
| 可点击行 | 整行点击且行内无主按钮时 `tabIndex=0`，Enter/Space 与点击同义，`:focus-visible` 有可见背景（不靠 `hover` 才看得见） |
| 行打开浮层 | 可点击行打开详情 `Sheet`/`Dialog` 时声明 `aria-haspopup="dialog"`（v2 用 `DataTable` 的 `getRowAriaHasPopup`）；可展开区域同时带 `aria-expanded`，键盘 Enter/Space 与点击同义 |
| 图表可访问性 | 交互图表外层 `role="img"` + 一句数据摘要（`lib/chart-summary.ts` 的 `klineSummary` / `depthSummary`），摘要写区间与关键数值；图表内的单位切换等控件保留自己的 `role`/`aria-label`，视觉与计算不变 |
| 行内操作 | 图标按钮 + `aria-label` + `Tooltip`，最多 **3 个**，多的进 `DropdownMenu` |
| 分页 | 用 `components/ui/pagination.tsx` 的 `Pagination`（页码，`:92`）或 `CursorPagination`（游标，`:25`），**不要自己写「上一页/下一页」**；游标只显示总数和前后翻页，不显示页码，游标栈由业务组件维护 |

**现状**：`components/ui/table.tsx` 与 `components/ui/pagination.tsx` 都有，但**并非所有列表页都用 pagination**（部分用「加载更多」）。两者都允许，同一页面只选一种。S7 加的 `CursorPagination` 已覆盖游标分页的列表；`AdminContextTab` 一类自拼页码的页面还没换，记在 `docs/plan/frontend-issues.md`。

## 10. 本规范由什么保证

四条零依赖 Node 脚本，都真的在跑（`npm run lint` = `lint-time-usage.mjs` + `lint-ui-standards.mjs`；
另外两条由 CI / 交付前手跑）：

| 脚本 | 规则 | 存量 | 拦新增 |
|---|---|---|---|
| `frontend/scripts/lint-ui-standards.mjs` | `icon-button-aria-label` | 0 | ✅ |
| 同上 | `plus-icon-classname`（`<Plus className>`） | 0 | ✅ |
| 同上 | `dialog-submit-label`（`DialogFooter` 里「新建/添加/新增」） | 0 | ✅ |
| 同上 | `no-window-confirm` | 0 | ✅ |
| 同上 | `hex-color-token`（散落 `#e64545` / `#0aa869`） | 0 | ✅ |
| 同上 | `inline-empty-state`（手写空态） | 15 | ✅ `frontend/scripts/baseline-ui-standards.txt` |
| `.claude/skills/arena-ui-design/scripts/check-copy.mjs` | `empty-copy-long` / `empty-copy-instructional` / `empty-copy-period` / `card-description-restates` / `window-confirm` | 27 | ✅ `baseline-copy.txt` |
| `.claude/skills/arena-ui-design/scripts/check-page.mjs` | `raw-html`（pages + components，跳过 `components/ui/`）/ `swallowed-array` | 27 / 0 | ✅ `baseline-page.txt` |
| `frontend/scripts/lint-time-usage.mjs` | 时间出口（见 `docs/standards/time.md`） | 0 | ✅ |
| `frontend/scripts/lint-card-spacing.mjs` | 卡片间距 | — | `npm run lint:card-spacing` 手动 |

**baseline 怎么用**：三个 baseline 都是「文件::规则::细节」，不含行号（行号天天漂，进了 baseline 就天天误报）。
脚本只对**不在 baseline 里**的命中返回 1；修完存量跑 `--write-baseline` 让基线收敛，stale 条目会提示。
`--no-baseline` 看全量。往 baseline 里加什么都没修的新条目，等于关掉那条规则——评审时必须拒绝。

**为什么不用 ESLint**：本仓库没有 eslint 依赖与配置，装 `eslint` + `eslint-plugin-jsx-a11y` 是新增前端依赖，
得先过「要新增依赖先问」这一关；上面这些检查都是结构匹配，一百多行的 Node 脚本扫到的范围和插件一样，
还不用维护 ignore 清单。

**还用脚本查不了、只能靠评审的**：「主操作一个页面只有一个」（语义判断）、三件套是否齐全（要看请求分支）、
`aria-label` 与 `TooltipContent` 文案一致（跨属性比对）、移动端破版（S9 用 375px 实机过一遍）。
清单在 [frontend-integration-checklist](frontend-integration-checklist.md)。
