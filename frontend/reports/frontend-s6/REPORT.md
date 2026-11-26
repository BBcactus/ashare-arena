# 前端 S6：控件统一（P1-4 + 新建按钮 + window.confirm）

> 审计来源：`docs/plan/frontend-audit-2026-11-26.md` §3 P1-4 及相关项。本次只动 `frontend/`，
> 无业务逻辑 / 数据流 / 接口变更。
>
> 分支 `feat/frontend-s6-controls`，基于 `develop`（`238e70b` "feat(frontend): unify page headers and page spacing (#83)"）。
> 依赖的 S3（卡片间距）已在基线里，`npm run lint:card-spacing` 仍 PASS。

## 1. 分段控件（`components/ui/segmented-control.tsx`）

新增一个组件，两种渲染路径（`option.to` 给 `Link`，不给给 `button`）：

```ts
export interface SegmentedControlOption<T extends string> {
  value: T;
  label: ReactNode;
  to?: To;            // 有 to → 渲染 <Link>，否则 <button type="button">
}

export interface SegmentedControlProps<T extends string> {
  options: ReadonlyArray<SegmentedControlOption<T>>;
  value: T | null;
  onValueChange?: (value: T) => void;  // button 型用
  replace?: boolean;                   // Link 型用来替换历史栈
  className?: string;
}
```

- 容器：`flex max-w-full shrink-0 items-center gap-1 overflow-x-auto rounded-md bg-muted p-0.5`
- 选项：`shrink-0 whitespace-nowrap rounded px-2.5 py-1 text-xs text-muted-foreground transition-colors hover:text-foreground`，
  选中加 `bg-background text-foreground shadow-sm`
- 可访问性：`button` 带 `aria-pressed`，`Link` 带 `aria-current="page"`

**两处入场即修的问题**（截图手检发现并改掉，不是原方案）：

1. 6 个指数的分段控件在 375 宽下把「上证指数」折成「上证指/数」两行。选项改 `whitespace-nowrap shrink-0`，
   容器改 `overflow-x-auto max-w-full`：放不下就整条横向滚动，而不是折行——折行的分段控件看起来像坏掉的表格。
2. 容器从 `inline-flex` 改 `flex`：`inline-flex` 在 flex 父级里仍会按内容收缩到放不下，`overflow-x-auto` 不生效。

### 3 处替换清单

| 文件 | 改前 | 改后 |
|---|---|---|
| `src/pages/SectorsPage.tsx` | `KINDS.map` 手写 `<button className="rounded px-2.5 py-1 text-xs …">`，容器 `flex items-center gap-1 rounded-md bg-muted p-0.5` | `<SegmentedControl options={KINDS} value={kind} onValueChange={(next) => patch({ kind: next, board: null, page: null })} />`；`KINDS` 的键名从 `key` 统一成 `value`（与组件 option 对齐） |
| `src/components/market/sector-rank-list.tsx` | `SortSwitch` 内部手写 `<button className="rounded px-2 py-0.5 text-[11px] …">` | `SortSwitch` 对外签名不变（`{ value, onChange }`），内部改 `<SegmentedControl options={options} value={value} onValueChange={onChange} />` |
| `src/pages/IndexDetailPage.tsx` | `INDEX_ITEMS.map` 手写 `<Link className="rounded px-2 py-0.5 text-[11px] …">` | `<SegmentedControl options={INDEX_ITEMS.map((item) => ({ value: item.key, label: item.label, to: `/market/index/${item.key}` }))} value={meta.key} replace />` |

尺寸统一后 **3 处都是 `px-2.5 py-1 text-xs`**（原来分别是 `px-2.5 py-1 text-xs` / `px-2 py-0.5 text-[11px]` ×2）。
未纳入：`src/components/charts/DepthChart.tsx:126-147` 的盘口单位切换——它是 `rounded-md border px-2.5 py-1 text-xs`
+ `border-primary bg-primary text-primary-foreground` 的描边 toggle，语义是「单位/模式」而不是「一段 muted 凹槽里的互斥页签」，
硬合并会把两种视觉语言压成一种，反而丢信息。留给以后的 `ToggleGroup`（shadcn 有此组件，本次不引入新依赖）。

## 2. chip 收敛到 2 档

`src/components/ui/badge.tsx` 新增两个尺寸常量（只锁 padding + 字号，形状/配色留给调用点，
所以 chip 可以是 `rounded-full`、`rounded`、`rounded-md`，可以是 `border`、`bg-muted`、`bg-primary/10`）：

```ts
/** 常态 chip：筛选标签、来源标、板块名。 */
export const chipClass = "px-2 py-0.5 text-[11px]";
/** 小号 chip：密集表格、图例、代码角标里的次级标记。 */
export const chipSmClass = "px-2 py-0.5 text-[10px]";
```

选档理由：原 8 种里 `px-2 py-0.5 text-[11px]` 出现 5 次最常用 → 常态；`px-2 py-0.5 text-[10px]` 出现 3 次 → 小号。
其余 6 种（`px-2.5 py-1 text-xs`、`px-2.5 py-1 text-[11px]`、`px-1.5 py-0.5 text-[10px]`、`px-2.5 py-0.5 text-[11px]`、
`px-2 py-0.5 text-xs`、`px-1 py-0.5`）都是这两档的偏移量，归并。横向 padding 统一到 `px-2`：`px-1` / `px-1.5` 的
chip 两侧字贴边，在表格里几乎贴着相邻数字。

### 12 处 chip 逐处清单

| 文件 | 改前 padding | 档位 |
|---|---|---|
| `src/components/chat/room-thread.tsx:136` | `rounded-full bg-muted px-2.5 py-1 text-[11px]` | `chipClass` |
| `src/components/chat/room-thread.tsx:201` | `rounded-full border border-dashed px-2.5 py-1 text-[11px]` | `chipClass` |
| `src/components/chat/room-thread.tsx:267` | `rounded-full bg-muted px-2.5 py-1 text-[11px]` | `chipClass` |
| `src/components/chat/room-thread.tsx:471` | `rounded-full bg-primary/10 px-2.5 py-1 text-[11px]` | `chipClass` |
| `src/components/chat/activity-panel.tsx:158` | `rounded px-1.5 py-0.5 text-[10px]` | `chipSmClass` |
| `src/components/chat/activity-panel.tsx:206` | `rounded-full border px-2 py-0.5 text-[11px]` | `chipClass` |
| `src/components/chat/activity-panel.tsx:371` | `rounded-full border px-2.5 py-0.5 text-[11px]` | `chipClass` |
| `src/components/market/sector-detail.tsx:44` | `rounded bg-muted px-1.5 py-0.5 text-[10px]` | `chipSmClass` |
| `src/components/layout/market-session.tsx:57` | `rounded-full px-2 py-0.5 text-[11px]` | `chipClass` |
| `src/components/agents/agent-record-sheet.tsx:366` | `rounded-full border px-2 py-0.5 text-[11px]` | `chipClass` |
| `src/components/agents/agent-dynamic.tsx:454` | `rounded-full border px-2 py-0.5 text-[10px]` | `chipSmClass` |
| `src/components/market/limit-up-board.tsx:138,150` | `rounded-full border px-2 py-0.5 text-[10px]` | `chipSmClass` |
| `src/components/arena/contest-info.tsx:46` | `rounded-md border px-2 py-0.5 text-xs` | `chipClass`（`text-xs` 与 `text-[11px]` 混用是同一个视觉层级，统一到 11px） |
| `src/components/market/index-bar.tsx:17` | `rounded bg-muted px-1 py-0.5 text-[10px]` | `chipSmClass` |

**没动的 5 处**（不是 chip，硬套会改语义）：`room-thread.tsx:66` 行内代码高亮、`auction-card.tsx:50` /
`capital-lhb-card.tsx:101` 是整行可点区域、`leaders-card.tsx:30` 是列表行按钮、
`add-watch-form.tsx:251` 是输入组容器。

## 3. 搜索框统一（`components/ui/search-input.tsx`）

```ts
export interface SearchInputProps extends React.ComponentProps<"input"> {
  onClear?: () => void;   // 给了才渲染右侧清空按钮
}
```

- 根：`relative w-44` + 传入的 `className`（宽度靠 tailwind-merge 覆盖：`ml-auto w-[260px]`、`w-full max-w-sm`）
- 放大镜：`pointer-events-none absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground`
- 输入：`h-8 pl-7 text-xs md:text-xs`（必须带 `md:text-xs`：`Input` 基类有 `md:text-sm`，只写 `text-xs` 在宽屏会被压回去）
- 有 `onClear` 时右侧 `absolute right-0.5 … size-7` 的 ghost icon 按钮，`aria-label="清空搜索"`

### 3 处统一清单

| 文件 | 改前 | 改后 |
|---|---|---|
| `src/pages/SectorsPage.tsx:108-119` | 手写 `relative` + `Search` 图标 + `Input className="h-8 pl-7 text-xs"`，宽 `w-[260px]` | `<SearchInput className="ml-auto w-[260px]" … />`（宽度保留） |
| `src/pages/admin/AdminAgentsPage.tsx:1301-1316` | 手写 `relative` + `Search` 图标 + `Input className="h-8 w-44 pl-7"` | `<SearchInput … />`（默认宽度就是 `w-44`）；顺手把 `placeholder="名称 / 角色"` 配了 `aria-label="搜索 agent 名称或角色"` |
| `src/pages/NewsPage.tsx:347-368` | 手写 `relative max-w-sm` + `size-4` 图标 + `Input h-8 pl-8 pr-8 text-sm` + 手写清空按钮 | `<SearchInput className="w-full max-w-sm" … onClear={() => setSearch("")} />`；`lucide` 导入随之从 `{ ChevronLeft, ChevronRight, Search, X }` 缩到 `{ ChevronLeft, ChevronRight }` |

### 审计里「13 处搜索框」是误判，实际只改了 3 处

审计把 `h-8 w-44`（10 处）与 `h-7 w-36 text-xs`（3 处）全部记为「搜索框」。逐处读下来：

- `h-8 w-44` 的 10 处**全是筛选/日期输入**：`AdminAuditPage.tsx:147/154/162`（动作文本 + 两个 `datetime-local`）、
  `AdminEventsPage.tsx:227/234/241/249`（trace_id、dedupe_key、两个 `datetime-local`）、
  `AdminNotificationsPage.tsx:251/259`（两个 `datetime-local`）、`AdminTasksPage.tsx:345`（任务名）。
- `h-7 w-36 text-xs` 的 3 处**全是 `<Input type="date">`**（`CandidatesPage.tsx:273`、`LimitUpPage.tsx:268`、`NewsPage.tsx:422`），
  旁边配 `size-7` 的 icon 按钮。

把它们塞进 `SearchInput` 会在日期选择器前面长出一个放大镜——**组件统一不等于把不同的控件按同一个名字合并**。
所以这一项的范围从「13 处」缩到「3 个真搜索框」，剩余 10 个筛选/日期输入维持现状，等有 `FilterBar` 那类组件时再一起收。
这是本次与审计条目的一处**有意偏差**，写在这里免得下个会话以为漏做。

## 4. 「新建」按钮

统一形状 = `<Button size="sm"><Plus />新建<对象></Button>`（`docs/standards/ui-components.md` §3）：
`Plus` **一律不写 `className`**，图标尺寸由 `Button` 基类的 `[&_svg]:size-4` 给，图标与文字间距由 `gap-2` 给。

### 4.1 补 `<Plus />`（5 处）

| 文件 | 按钮 |
|---|---|
| `src/pages/admin/AdminAccountsPage.tsx:170` | 新建账户 |
| `src/pages/admin/AdminAdminsPage.tsx:232` | 新建管理员 |
| `src/pages/admin/AdminUsersPage.tsx:161` | 新建用户 |
| `src/pages/admin/AdminStrategyPage.tsx:880` | 新建角色 |
| `src/pages/admin/AdminStrategyPage.tsx:1003` | 新建打法 |

这 4 个文件原来都没有 `lucide-react` 导入，各补了一行 `import { Plus } from "lucide-react";`。

### 4.2 去掉 `<Plus className>`（已合规 1 处 + 修正 5 处 + 顺带 7 处）

「新建」类（5 处，原有图标但写了 `mr-1 size-4` / `size-3.5` / `size-4`）：

| 文件 | 改前 |
|---|---|
| `src/pages/admin/AdminContestsPage.tsx:220` | `<Plus className="mr-1 size-4" />` |
| `src/pages/CapitalPage.tsx:188` | `<Plus className="mr-1 size-3.5" />` |
| `src/pages/PlaybooksPage.tsx:200` | `<Plus className="size-4" />` |
| `src/pages/RolesPage.tsx:202` | `<Plus className="size-4" />` |
| `src/components/agent-create-dialog.tsx:291` | `<Plus className="mr-1 size-4" />` |
| `src/components/agents/agent-connect-dialog.tsx:144` | `<Plus className="mr-1 size-4" />`（同一规则，非「新建 X」文案） |

顺带（同一条 `<Plus className>` 规则，一起清了 7 处）：
`src/components/agents/agent-subscription-panel.tsx:376`（`size-3`）、`src/components/calendar/owner-entry-dialog.tsx:66`、
`src/components/capital/deposit-dialog.tsx:100`、`src/components/chat/conversation-list.tsx:249`、
`src/components/chat/identity-rail.tsx:149`、`src/components/watchlist/add-watch-form.tsx:242,332`。

已合规、未改：`src/components/agents/outputs-tab.tsx:188` `<Plus />新建产出`（本次的标准样板）。

### 4.3 明确**不**加图标的地方（规范要求）

- 空态按钮：`CapitalPage.tsx:238`、`RolesPage.tsx:226`、`PlaybooksPage.tsx:218`、`outputs-tab.tsx:206`——
  `ui-components.md` §3.2 规定空态「新建」用 `variant="outline"` 且**不加图标**，空态还有一个动作引导的上下文，图标会跟主按钮抢层级。
- 行内链接按钮：`src/components/agents/agent-dialogs.tsx:181`、`:216`（`variant="link" className="h-auto px-0"`）——
  它们是句子里的「新建角色」，不是工具栏命令，加图标会把一句话拆成两行。

## 5. `window.confirm` → Dialog（1 处）

`src/pages/admin/AdminAccountsPage.tsx`：

- 加 `const [removeTarget, setRemoveTarget] = useState<AdminAccount | null>(null);`
- 「删除」按钮不再弹原生框：`onClick={() => { remove.reset(); setRemoveTarget(account); }}`（`remove.reset()` 清掉上一轮的报错）
- 页尾新增 Dialog（复用 `components/ui/dialog.tsx`，没引 `alert-dialog.tsx`）：
  - `DialogTitle`「删除账户」
  - `DialogDescription`「「张三的模拟盘」删除后不可恢复；有交易记录的账户只能归档。」——写清**失去什么、还剩什么路径**，
    而不是「确定要删除吗」（那句等于没问）
  - `remove.isError` 时在 footer 上方显示 `text-destructive` 的错误文本（原生框给不了这个反馈）
  - Footer：`取消`（outline）× `确认删除`（destructive）；确认只调 `remove.mutate(removeTarget.account_id)`
- `remove` 的 `onSuccess` 改成 `{ setRemoveTarget(null); void refresh(); }`——**成功才关框**，失败留在框里看报错

实测（mock 掉管理端接口后在 1440 / 375 各跑一遍，见 §7）：弹窗正常弹出、Esc 关闭、小屏下 footer 自动竖排。

## 6. 门禁脚本新增两条规则

`frontend/scripts/lint-ui-standards.mjs`（零依赖，`npm run lint` 的第二段）：

| 规则 | 触发 | hint |
|---|---|---|
| `plus-icon-classname` | `<Plus className=…>`（`<Plus` 后一字符须是 `\s` / `>` / `/`，排除 `<PlusCircle>`） | `<Plus />` 不写 className：尺寸与间距由 Button 基类（`gap-2` + `[&_svg]:size-4`）统一给 |
| `no-window-confirm` | 文件里出现 `window.confirm` | 禁 window.confirm：用 `components/ui/dialog.tsx` 包确认弹窗，写清保留什么、失去什么 |

解析沿用已有的 `openTagEnd()`（跳 `{}` 表达式与引号），所以 `<Plus onClick={() => …} />` 不会被正则截断误报——
这正是 2026-11-23 审计踩过的坑。计数行也加了一列：`52 个图标按钮 / 19 个 Plus 图标 / 0 处违规`。

## 7. 门禁原始输出

```
## npm run typecheck
> ashare-arena-web@0.1.0 typecheck
> tsc -b
EXIT=0

## npm run lint
> ashare-arena-web@0.1.0 lint
> node scripts/lint-time-usage.mjs && node scripts/lint-ui-standards.mjs

时间出口 lint：0 处违规 （口径 docs/standards/time.md §4.2；时间出口是 src/lib/time.ts，别处不许另算时区）

UI 标准 lint：52 个图标按钮 / 19 个 Plus 图标 / 0 处违规（口径 docs/standards/ui-components.md §3 §6.3 §7 §10）
EXIT=0

## npm run lint:card-spacing
> ashare-arena-web@0.1.0 lint:card-spacing
> node scripts/lint-card-spacing.mjs

Card spacing: PASS (295 headers/contents checked; 0 violations)
EXIT=0

## npm test
ℹ tests 210
ℹ suites 0
ℹ pass 210
ℹ fail 0
ℹ cancelled 0
ℹ skipped 0
ℹ todo 0
ℹ duration_ms 603.2644

## npm run build
✓ 2794 modules transformed.
dist/index.html                    0.41 kB │ gzip:   0.30 kB
dist/assets/index-VtmTkMRF.css    59.32 kB │ gzip:  11.56 kB
dist/assets/index-b-h8XFlY.js  2,476.13 kB │ gzip: 763.79 kB
✓ built in 8.67s
EXIT=0
（chunk > 500 kB 的警告是既有问题，本次未引入代码分割，与 S6 无关）
```

分支新增规则单独跑：`node scripts/lint-ui-standards.mjs` → `0 处违规`，`EXIT=0`（已含在 `npm run lint` 里）。

## 8. 视觉手检（375 / 1440）

本机 `node_modules` 原本不存在，先 `npm install`；截图用 `npx playwright screenshot --channel=msedge`
打在本 worktree 自己起的 dev server（4181）上——**注意 5173 端口跑的是主 checkout `D:\projects\ashare-arena`，
不是这个 worktree**，第一轮截图截到了别人的代码，差点把「不是我的改动」当成回归。

| 页面 | 375 | 1440 | 结论 |
|---|---|---|---|
| `/market/sectors` | `sectors-375.png` | `sectors-1440.png` | 行业/概念 与 占比/涨幅/涨停 两组分段控件尺寸一致；搜索框带放大镜、h-8、右侧对齐；无横向溢出 |
| `/market/index/sh` | `index-375.png` | `index-1440.png` | 6 个指数分段控件与上面同一尺寸；375 下横向滚动不折行；页面本身无横向滚动条 |
| `/market/news` | `news-375.png` | `news-1440.png` | 搜索框与另两页同形；日期选择器仍是 `h-7 w-36`（本次有意不动） |
| `/admin/accounts` | `admin-375-page.png` / `-dialog.png` | `admin-1440-page.png` / `-dialog.png` | 管理端要登录、本地库没有可用的开发管理员，于是用 `check-dialog.mjs` 把 `/api/v1/admin/**` mock 掉渲染：删除弹窗正常、Esc 可关、375 下 footer 竖排且不破版 |

截图与 mock 脚本在 `frontend/reports/frontend-s6/`（`*.png`、`check-dialog.mjs`）。

## 9. 剩余风险 / 未做

1. **`h-8 w-44` 的 10 处筛选输入、`h-7 w-36` 的 3 处日期输入没统一**（审计误判，见 §3）。要统一得先有
   `FilterBar` / `DateRangePicker` 这类组件，硬套 `SearchInput` 会加错图标。留给后续切片。
2. **`DepthChart` 的单位切换**仍是手写描边 toggle，没有 `ToggleGroup`。它是另一种控件族，合并需要先决定
   「单位切换」和「页签切换」要不要共用一套视觉。
3. **`SearchInput` 没有防抖**：`AdminAgentsPage` / `NewsPage` 的 `onChange` 直接 `setState`，与改前一致。
   真要做的话应在调用方加 `useDeferredValue`，而不是塞进组件——组件不该替业务决定请求节奏。
4. **`chipClass` / `chipSmClass` 放在 `badge.tsx`**：它们不是 `Badge` 的变体，只是同类的尺寸常量。
   放这里是因为 chip 的语义邻居就是 `Badge`；如果以后 chip 长出真正的变体（颜色×尺寸矩阵），应升级成
   `cva` 的 `chipVariants` 并搬家到 `components/ui/chip.tsx`。
5. **lint 的两条新规则是文本级检查**：`<Plus\n  className=…>` 能抓到（`openTagEnd` 跨行），但通过变量
   （`const icon = <Plus className={x} />`）绕过的写法仍会漏。够用，不追求完备。
6. **管理端只 mock 手检**，没有在真实登录态下走一遍删除流程（本地无开发管理员账号，也不想为此往共享库里写测试数据）。
