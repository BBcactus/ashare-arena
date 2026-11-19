# 前端规范（frontend/CLAUDE.md）

> 在 `frontend/` 目录下开发时，本规范优先级高于根 CLAUDE.md。**组件统一是本规范的灵魂：所有 UI 用 shadcn/ui，禁止裸写样式。**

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

- `react-router-dom`，路由集中在 `App.tsx`。
- 5 栏路由：`/market`(行情) / `/watchlist`(自选) / `/chat`(对话·默认) / `/arena`(大赛) / `/me`(我的)；子路由用嵌套（行情个股详情用抽屉、我的嵌套持仓/日历/任务等入口）。
- 新页面命名 kebab-case，如 `/order-detail`。

## 7. 技术栈约定

React 18 + TS + Vite + Tailwind CSS + shadcn/ui + ECharts + zustand + TanStack Query + react-router-dom + lucide-react + clsx/tailwind-merge/cva。

- 图标用 **lucide-react**，禁止混用其他图标库。
- 样式合并用 `cn()`（`lib/utils.ts`，clsx + tailwind-merge）。
- 端口 5173，代理 `/api` → 8700（`vite.config.ts`）。
- typecheck / build 前先看 `package.json` scripts，Windows 下 build 若报 `TMP/TEMP` 问题指到 `frontend/.tmp`。

## 8. 交付标准

- 跑通 `npm run typecheck`（或 `tsc --noEmit`）与 `npm run build`。
- 新增/改动组件必须在手机宽度下不破版。
- 说"已落地"前先在浏览器跑一遍。
