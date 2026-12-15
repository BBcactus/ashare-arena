# 前端规范（frontend/CLAUDE.md）

> 在 `frontend/` 目录下开发时，本规范优先级高于根 CLAUDE.md。**组件统一是本规范的灵魂：所有 UI 用 shadcn/ui，禁止裸写样式。** 但组件选型之前，先过 §0 的设计原则。

## 0. 设计原则（先于组件选型）

这两条是判断标准，不是口号。写页面时先满足它们，再谈用了哪些 shadcn 组件。

### 0.1 让布局自己解释，不加多余的辅助标签与说明

信息层级靠**位置、对齐、字号、留白、颜色**表达，不靠文字标注。读者扫一眼结构就该知道哪是主、哪是次、哪能点。

**只有这几种情况允许加说明文字：**

| 允许 | 例子 |
|---|---|
| 不写会误读数据含义 | 「截至 15:05」「单位：万元」「T+1，今天买的明天才能卖」 |
| 不写会做错动作 | 「有交易记录，只能归档」 |
| 数值口径反直觉 | 「涨跌停按昨收 round 到分」 |

**禁止清单：**

- `CardDescription` 复述 `CardTitle`（「涨停池 / 这里显示涨停池」）。
- 控件旁边再加一行字解释它干什么（「点这里可以切换账户」——按钮上有图标有文字就够）。
- 空态写产品说明书（「本系统是一个 AI 模拟盘竞技场，你可以……」）。
- 两个字段的语义差用括号注解（「已绑权益（合计）」）。
- 区块顶上一段灰字介绍这个区块（「下面是它绑定的股票账户列表」）。

**替代手段，按优先级：** 改排版（左右分栏 / 表格列头 / 对齐）→ 去掉重复标签只留值 → 用图标 + tooltip → 加默认值或占位示例 → 实在不行才写一句说明。

```tsx
// ✗ 标题和说明互相复述，还占两行
<CardHeader>
  <CardTitle>绑定的股票账户</CardTitle>
  <CardDescription>下面是这个 agent 绑定的股票账户列表</CardDescription>
</CardHeader>

// ✓ 一列是对齐的值，列头已经解释了
<CardHeader><CardTitle>绑定的股票账户</CardTitle></CardHeader>
<CardContent>
  {rows.map((r) => (
    <div key={r.account_id} className="flex items-center justify-between">
      <span>{r.name}</span>
      <span className="tabular-nums">¥{formatAmount(r.equity)}</span>
    </div>
  ))}
</CardContent>
```

### 0.2 少写说明书，把预算花在 UI 和交互上

时间和代码量花在**交互**上，不是花在**解释**上。用户不读文档，用户点按钮。

- 能靠**默认值**免掉的选择，就不给选择（第一个绑定自动成为默认账户，所以不用问「设不设默认」）。
- 能**就地编辑**的，不跳页、不开弹窗（改名直接改，别做「编辑资料」页）。
- 能靠**即时反馈**说清的，不写提示语（徽章、涨跌色、骨架屏 > 一段「数据加载中，请稍候」）。
- **空态只说下一步**，一句话 + 一个按钮；不解释产品理念、不列举全部功能。
- 引导做成**一次性、可关闭**的 onboarding，不摊在每一屏当常驻文案。
- 交互不安全时才加确认（删除、解绑、下单），确认框里写清「保留什么、失去什么」，而不是写「确定要删除吗」。

**加说明之前先问一句：这段字能不能换成一次点击、一个默认值、或一次更清楚的排版？** 能，就别写字。

**文档同理**：设计文档里少写「用户应该怎样操作」的说明书式段落，多写「这个交互为什么这样设计、牺牲了什么」。前者会过期，后者是判断依据。

### 0.3 交付前自检

把页面截屏，**脑内遮住所有辅助小字**，问三件事：

1. 还看得懂这是什么、数字属于谁吗？——看不懂是布局问题，不是说明不够。
2. 主操作第一眼能找到吗？——找不到就调层级，别加箭头和提示。
3. 有没有哪段字删掉之后，信息量一点没少？——有就删。

## 1. 组件统一铁律

- **只用 shadcn/ui 组件**（`components/ui/` 下），禁止裸写 `<button>`、`<input>`、`<table>`、`<div className="card">` 等。
- 需要新组件时：**先查 shadcn/ui 有没有**，有就用；没有才自建，且必须进 `components/ui/` 统一管理，命名遵循 shadcn 风格。
- 禁止在业务组件里写内联样式或自定义 class 复刻已有组件的行为。

## 2. 四类核心组件标准用法

### Button（按钮）
- variant：`default`(主) / `secondary`(次) / `outline`(描边) / `ghost`(幽灵) / `destructive`(危险) / `link`(链接)。
- size：`default` / `sm` / `lg` / `icon`。
- **禁止自定义颜色**，除非用主题 token（见 §4）。
- 危险操作（卖出/撤单/删除）用 `destructive`，主操作（买入/确认）用 `default`。

```tsx
<Button variant="destructive" size="sm">卖出</Button>
<Button variant="outline">查看详情</Button>
```

### Card（卡片）
- 组合：`Card` / `CardHeader` / `CardTitle` / `CardDescription` / `CardContent` / `CardFooter`。
- 信息卡片用 `Card`，禁止 `<div>` 包个边框冒充卡片。

```tsx
<Card>
  <CardHeader>
    <CardTitle>涨停池</CardTitle>
    <CardDescription>截至 15:05</CardDescription>
  </CardHeader>
  <CardContent>…</CardContent>
</Card>
```

### Table（表格）
- 简单表格：shadcn `Table` / `TableHeader` / `TableBody` / `TableRow` / `TableHead` / `TableCell`。
- 复杂数据表格（排序/分页/筛选）：**TanStack Table** + shadcn Table 样式。
- 数字右对齐、涨红跌绿（见 §4），**禁止裸写 `<table>`**。

### Markdown（markdown 渲染）
- **统一用 `react-markdown`** + 一份统一样式（`components/ui/markdown.tsx`）。
- agent 的 note/复盘/研究产出，一律经这个组件渲染，**禁止多处各自写 markdown 渲染**。
- 样式：代码块、表格、引用、列表统一主题 token。

## 3. 数据获取

- **TanStack Query** 管服务端状态（`useQuery` / `useMutation`），禁止在组件里手写 `fetch` + `useEffect`。
- **zustand** 管客户端状态（侧边栏折叠、主题、临时筛选），不放服务端数据。

## 4. 颜色与主题（token 化，禁止硬编码）

| token | 值 | 用途 |
|---|---|---|
| 涨（红） | `#e64545` | 上涨、买入、盈利、涨停 |
| 跌（绿） | `#0aa869` | 下跌、卖出、亏损、炸板 |

- **禁止硬编码其他红绿色值**，一律用 token；语义色之外的颜色用 CSS 变量（HSL，定义在 `src/index.css` 的 `:root`）。
- 暗色模式用 `class` 切换（`darkMode: 'class'`），`@media (prefers-color-scheme: dark)` 做默认。
- 组件里引用 token 用 Tailwind 类（如 `text-[#e64545]` 或自定义 `text-up`/`text-down` 工具类），不写死 hex 散落各处。

## 5. 布局与响应式

- **5 栏布局**：`行情 / 自选 / 对话 / 大赛 / 我的`（见 docs/frontend-pages.md），对话居中为默认落地页。
- **桌面**：5 栏导航；**移动端**：底部 tab bar 优先（16px 侧边距、无横向滚动）。
- 图表用 ECharts，统一封装在 `components/charts/`，不在业务组件里裸写 option。

## 6. 路由

- `react-router`，路由集中在 `App.tsx`。
- 5 栏路由：`/market`(行情) / `/watchlist`(自选) / `/chat`(对话·默认) / `/arena`(大赛) / `/me`(我的)；子路由用嵌套（行情个股详情用抽屉、我的嵌套持仓/日历/任务等入口）。
- 新页面命名 kebab-case，如 `/order-detail`。

## 7. 技术栈约定

React 18 + TS + Vite + Tailwind CSS + shadcn/ui + ECharts + zustand + TanStack Query + react-router + lucide-react + clsx/tailwind-merge/cva。

- **运行/构建 Node `^20.19.0 || >=22.12.0`**：写进 `package.json` 的 `engines.node`，来自 `@vitejs/plugin-react` 5.2.0 的 engines（比 react-router 7 的 `>=20`、Vite 6 的 `^18 || ^20 || >=22` 都严，取严）。
- **`npm test` 要 Node ≥22.18**：测试用 `node --test` 直接跑 `.ts`，需要原生 type stripping（22.18 起默认开启）与 glob；Node 20.19 能构建但跑不了测试（`Could not find 'src/**/*.test.ts'`）。CI 因此用 Node 22（`.github/workflows/ci.yml`），本地按 `frontend/.nvmrc` 切（写的是 `22`）；两边口径见 `docs/testing.md`。
- 路由直接依赖 `react-router`（v7 起 `react-router-dom` 只是 re-export 薄壳，已移除）。
- **build target**：`vite.config.ts` 未显式设置，Vite 6.4.6 默认仍是 `modules`（es2020 / Edge88 / Firefox78 / Chrome87 / Safari14），与 vite 5 相同；`baseline-widely-available` 是 Vite 7 的默认值，本次不涉及。

- 图标用 **lucide-react**，禁止混用其他图标库。
- 样式合并用 `cn()`（`lib/utils.ts`，clsx + tailwind-merge）。
- 端口 5173，代理 `/api` → 8700（`vite.config.ts`）。
- typecheck / build 前先看 `package.json` scripts，Windows 下 build 若报 `TMP/TEMP` 问题指到 `frontend/.tmp`。

## 8. 交付标准

- 跑通 `npm run typecheck`（或 `tsc --noEmit`）与 `npm run build`。
- 新增/改动组件必须在手机宽度下不破版。
- 说"已落地"前先在浏览器跑一遍。
