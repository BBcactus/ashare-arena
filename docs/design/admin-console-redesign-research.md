---
title: 开源管理后台调研（2026-12-21）
aliases: [admin-console-redesign-research, 开源后台调研]
status: living
updated: 2026-12-21
tags: [doc/design, domain/admin, doc/research]
code_anchor: [frontend/src/pages/admin, frontend/src/components/admin]
---


# 开源管理后台调研（2026-12-21）

> 查看日期：**2026-12-21**。数据来源：`gh api repos/<owner>/<repo>`（license、stars、pushed_at）、
> `gh api repos/<owner>/<repo>/commits/<branch>`（HEAD SHA）、`raw.githubusercontent.com` 读取 README / 目录树 / 关键源码。
> star/fork/pushed_at 均为当日快照；未在源码里核实到的特性一律不写。调研结论只用于 **设计模式与工程组织**，不作为引入依赖的依据。

## 1. 对照总表

| 项目 | 仓库 | License | ★ / fork（2026-12-21） | 最近 push | 查看的 HEAD | 栈 | 与本项目相关性 |
|---|---|---|---|---|---|---|---|
| shadcn-admin | https://github.com/satnaing/shadcn-admin | MIT | 17,398 / 2,594 | 2026-12-17 | `de00d9aecf83d50a2aba9770fdf25c4811b39281`（main） | React 19 + Vite + TanStack Router/Query/Table + shadcn(Tailwind v4) + cmdk + sonner + zustand + RHF + zod + recharts + axios | **最高**：同技术族（shadcn/ui + TanStack Query + cmdk + sonner） |
| Ant Design Pro | https://github.com/ant-design/ant-design-pro | MIT | 39,038 / 8,235 | 2026-12-17 | `e798bb69c027ceb07e40706f7e1a64625fde33a8`（master） | React 19 + Umi Max 4 + antd 6 + antd-style + Tailwind v4（v6） | 高：企业后台 IA、路由元数据 + access、布局设置模型 |
| Arco Design Pro Vue | https://github.com/arco-design/arco-design-pro-vue | MIT | 1,820 / 341 | **2024-05-08（不活跃）** | `27020819af653243b7b1a3e8e2481d6b3d798749`（main） | Vue 3 + Pinia + Arco Design Vue + Vite + TS | 中：模板页型目录（list/form/dashboard/exception）可作为页面类型清单 |
| Vben Admin | https://github.com/vbenjs/vue-vben-admin | MIT | 33,958 / 8,965 | 2026-12-18 | `07033477d41629836650cbd43d467a2cb44e57eb`（main） | Vue 3 + Vite monorepo，多 UI 套件（ant-design/element-plus/naive-ui/shadcn-ui） | 高：动态路由权限生成、布局/偏好体系、access 指令 |
| Refine | https://github.com/refinedev/refine | MIT | 36,157 / 3,312 | 2026-09-10 | `2352eb5b6539e2f39ad9aef652279ad1dcf2c467`（main） | Headless React meta-framework（多 UI、多路由适配） | 中高：资源/CRUD hooks、access control、useLive、devtools 思路 |
| Tabler | https://github.com/tabler/tabler | MIT | 42,285 / 4,463 | 2026-12-20 | `d204b5d918cb105dcc8d078d53c61a986f32e85e`（dev） | Bootstrap 5 UI kit（120+ 页面） | 低（技术栈不同），只借页面清单与空/错状态样板 |
| Tremor | https://github.com/tremorlabs/tremor | Apache-2.0 | 3,792 / 202 | 2025-10-10（放缓） | `ca4d588f47820ff3d514d37fa4ee08a4222dec11`（main） | React + Tailwind + Radix 复制粘贴组件（35+） | 中：KPI 卡 / BarList / SparkChart 信息呈现；不引依赖 |

> License 均为 MIT 或 Apache-2.0；不涉及 GPL/AGPL。**结论是「不引入其中任何一个大框架」**，只把模式用现有 shadcn/ui + Tailwind + Radix（已在 `frontend/package.json`）重写（见 [主设计](admin-console-redesign.md) §「不引入的清单」）。

---

## 2. 逐项目

### 2.1 shadcn-admin（satnaing/shadcn-admin）— 主要结构参照

核实到的事实：
- `package.json`：react ^19.2.5、@tanstack/react-query ^5.99.0、@tanstack/react-router ^1.168.22、@tanstack/react-table ^8.21.3、cmdk 1.1.1、sonner、zustand、react-hook-form、zod、recharts、axios、tailwindcss ^4.2.2、vite ^8.1.6。
- 布局目录 `src/components/layout/`：`app-sidebar.tsx`、`app-title.tsx`、`authenticated-layout.tsx`、`header.tsx`、`main.tsx`、`nav-group.tsx`、`nav-user.tsx`、`team-switcher.tsx`、`top-nav.tsx`；导航数据在 `src/data/sidebar-data.ts`：`navGroups[{ title, items: [{ title, url, icon, badge?, items? }] }]`（分组 + 可折叠子项 + 徽标计数）。
- `authenticated-layout.tsx`：`SidebarProvider`（cookie 保存 `sidebar_state`）、`SearchProvider`/`LayoutProvider`，`SkipToMain` 链接，`SidebarInset` 加 `@container/content`。`header.tsx`：`sticky top-0 h-16`，滚动后加阴影/`backdrop-blur`。
- `search-provider.tsx` + `command-menu.tsx`：`⌘K` / `Ctrl+K` 打开 `CommandDialog`，`CommandGroup` 按 navGroup 分组列出页面（navigate 到 `url`），还有主题切换等命令。
- 数据表格 `src/components/data-table/`：`toolbar.tsx` 的 `DataTableToolbar({ table, searchPlaceholder, searchKey, filters: [{ columnId, title, options }] })` → 搜索 `Input` 绑列筛选、`DataTableFacetedFilter`（Popover + Button + Command 多选 + Badge 计数 + 清除）、`DataTableViewOptions`（列显示）、`isFiltered` 时「清除」；另有 `bulk-actions`、`column-header`（排序）、`pagination`。
- 主题：`theme-switch.tsx`、`config-drawer.tsx`（主题/布局抽屉）。
- 路由样例（README/tree 核实）：auth 组（sign-in、sign-in-2、sign-up、forgot-password、otp）、errors 组（401/403/404/500/503）、authenticated 组（apps、chats、help-center、settings/{account,appearance,display,notifications}、tasks、users、errors/$error）。

可借鉴：
1. `navGroups` 数据结构 + **分组标题** + 可选分组内子项 + 徽标（用于待处理数下沉到侧栏）。
2. `⌘K` 命令菜单按导航分组列出页面，并附主题/实用命令——v2 零新依赖（`cmdk` 已在 package.json）。
3. `DataTableToolbar` 的「搜索 + 分面筛选（多选 + 计数）+ 列显示 + 清除」模式；v2 用 TanStack Table 还是自写排序/分页需权衡（见下「不适合照搬」）。
4. `sticky header` + `SidebarInset` 的容器查询、`SkipToMain` 可访问性链接。
5. 路由按职能分区（auth / errors / authenticated / settings）的组织方式。

不适合照搬：
- TanStack Router 文件路由（本项目是 react-router 7 集中路由 `App.tsx`，不动路由库）。
- 新版 Tailwind v4（本项目 Tailwind 3.4，`tailwind.config` 体系；不升级）。
- 它没有 RBAC/权限点模型与 request-id 错误规范（只是 starter 样板），权限与守卫需自建。
- 其数据是 msw/mock；v2 接真实 `admin-api.ts`。

### 2.2 Ant Design Pro（ant-design/ant-design-pro）

核实到的事实：
- README：v6 基于 React 19 + Umi Max 4 + antd 6，Tailwind v4 + antd-style；模板覆盖 Welcome、Dashboard(Analysis/Monitor/Workplace)、Form(Basic/Step/Advanced)、List(Search:Articles/Projects/Applications; Table/Basic/Card-List)、Profile(Basic/Advanced)、Result(Success/Fail)、Exception(403/404/500)、Account(Center/Settings)、User(Login/Register/Register Result)、AI Assistant。
- `config/routes.ts`：Umi 路由对象 `{ path, component, routes, redirect, name, icon, access, wrappers }`；`/admin` 路由带 `access: 'canAdmin'`。
- `src/access.ts`：`access(initialState: { currentUser? }) => ({ canAdmin: currentUser && currentUser.access === 'admin' })`；`src/app.tsx` 的 `getInitialState` 拉 `currentUser`，未登录 `history.replace(loginPath?redirect=...)`（保留 redirect）。
- `config/defaultSettings.ts`：`navTheme 'light'`、`colorPrimary '#1677ff'`、`layout 'mix'`、`contentWidth 'Fluid'`、`fixedHeader false`、`fixSiderbar true`。
- `components/RightContent/{AvatarDropdown,LangDropdown,VersionDropdown}`、`ErrorBoundary`、`OfflineBanner`。

可借鉴：
1. **路由元数据表**：`name/icon/access` 挂在路由对象上，导航由路由表派生（而非 `admin-nav.ts` 手写一份）。v2 用一张 `admin-routes.tsx` 元数据表同时派生出路由、侧栏分组、面包屑、命令菜单、文档标题。
2. `access` 按权限码声明（本项目的 `permission` 点）→ 导航过滤 + 路由守卫 + 按钮 `can()` 三处同源。
3. **布局偏好**（固定 header、内容宽度）作为少量可选项即可，不学 mix/top/left 多布局切换（本项目的管理员入口只有后台一种用途，保持单一壳更稳）。
4. `OfflineBanner`：断网/后端不可达的顶部条提示，比每页各自报错更先一步。

不适合照搬：
- Umi Max / antd / antd-style 全家桶（与 shadcn/ui 铁律冲突）。
- mock/ai assistant 模板等面向演示的功能。
- 「多布局切换 + 主题市场」属于演示型功能，本项目管理台不需要。

### 2.3 Arco Design Pro Vue（arco-design/arco-design-pro-vue）

核实到的事实：
- 2024-05-08 后无提交（**不活跃**）；实际代码目录 `arco-design-pro-vite/src`，Vue 3 + Pinia + Arco Design Vue + TS。
- `router/{app-menus,constants.ts,guard,routes,typings.d.ts}`：菜单由路由表生成，`guard` 做登录/权限拦截；`layout/{default-layout.vue,page-layout.vue}`、`components/{breadcrumb,chart,footer,global-setting,menu,message-box,navbar,tab-bar}`。
- `views/` 目录：dashboard、exception、form、list、login、not-found、profile、redirect、result、user、visualization；16+ 模板；dark theme、主题色、柔性布局配置。

可借鉴：
1. **页面类型清单**：list / form / detail / dashboard / result / exception / profile 作为 v2 页面分类与文档模板（本项目运维页基本是「列表 + 详情抽屉 + 少量表单」）。
2. `breadcrumb` + `tab-bar`（多标签页）思路：v2 取「面包屑」不取「多标签页」（多标签页在浏览器已有标签时收益低、状态同步复杂）。
3. `message-box` 统一确认框（业务确认走一个组件）。

不适合照搬：
- Vue/Arco、多布局 skin 设置、已停维护的代码基线。

### 2.4 Vben Admin（vbenjs/vue-vben-admin）

核实到的事实：
- monorepo：`apps/web-antd`、`web-ele`、`web-naive`、`backend-mock`；`packages/@core`、`effects/{access,common-ui,hooks,layouts,plugins,request}`、`preferences`；5.0 与旧版不兼容。
- `effects/access`：`accessible.ts` 的 `generateAccessible(mode, options)` → `generateRoutesByBackend / generateRoutesByFrontend` 动态给 `root.children` 加路由（`meta.noBasicLayout` 例外）；`access-control.vue`、`use-access.ts`、`v-access` 指令；README 标明「内置动态路由权限生成」。
- `layouts`：`authentication/basic/iframe/route-cached/widgets/hooks`；`views/_core/{about, authentication/{login,code-login,qrcode-login,register,forget-password}, fallback/{coming-soon,forbidden,internal-error,not-found,offline}, profile/{index,base-setting,password-setting,security-setting,notification-setting}}`。

可借鉴：
1. **权限生成路由**：同一份路由元数据（`meta.permission`）→ 过滤后的导航树 + 守卫；「权限不足」与「路由不存在」分开呈现（forbidden vs not-found 两套 fallback 页）。直接对应本项目 `/admin/403` 不可达的 P0-1。
2. `fallback` 标准页清单：forbidden / not-found / internal-error / offline——v2 都要有（内部错误 = 页面级 ErrorBoundary 的 fallback）。
3. 偏好设置只保留必要项（侧栏折叠、主题），不做多布局。

不适合照搬：
- Vue/多 UI 套件切换、动态后端下发菜单（本项目管理员权限点是后端固定集合 + `/admin/me` 返回，前端静态元数据足够，避免每次都靠接口生成路由导致首屏瀑布）。
- 多套皮肤/多布局的配置复杂度。

### 2.5 Refine（refinedev/refine）

核实到的事实：
- headless React meta-framework，内置 auth / access control / routing / networking / state / i18n；适配 antd/MUI/Mantine/Chakra/Tailwind 及 Next/Remix/RN 等平台。
- `packages/`：core、react-router、nextjs-router、remix-router、antd、mui、mantine、chakra-ui、react-table、react-hook-form、devtools、inferencer、kbar、cli。
- core hooks：`useTable`、`useForm`、`useList`、`useOne`、`useSelect`、`useMany`、`useLive`、`useMenu`、`useBreadcrumb`、`useCan`/accessControl、`useAuth`、`useAuditLog`、`useNotification`、`useInvalidate`、`useLoadingOvertime`、`useMeta`、`useResourceParams`；`react-router` 包含 `document-title-handler`、`unsaved-changes-notifier`、`navigate-to-resource`。

可借鉴：
1. **资源（resource）概念**：每个实体一份 `name / list / detail / create / edit / meta`，由它派生：路由、面包屑、菜单、query key、`invalidate` 粒度 → v2 的 `admin-resources.ts`（路由 + 权限 + query key 前缀 + 标签）。
2. `useLive` 思想：实时订阅/轮询的**独立机制**（本项目用 TanStack Query `refetchInterval` + `refetchOnWindowFocus` + 可选事件流），页面只需声明「这个资源是实时的」。
3. `document-title-handler`（每页 `document.title`）、`unsaved-changes-notifier`（未保存离开保护）、`useLoadingOvertime`（加载超时提示）→ 直接进 v2 的可靠性验收清单。
4. `useAuditLog`：写操作后关联审计入口。

不适合照搬：
- Refine 框架本身（会改变整个数据层写法、与现有 `admin-api.ts` 362 个函数和自定义 query key 冲突；而且它的 `useTable` 绑定各自 UI 库）。
- inferencer 等代码生成器不引入。

### 2.6 Tabler（tabler/tabler）

核实到的事实：
- Bootstrap 5 HTML dashboard UI kit，120+ demo 页面（dashboard-crm/crypto、datatables、datagrid、forms、empty、error-404/500/maintenance、inbox、invoice、billing、activity、tracker 等）；7000+ 图标；dark mode、RTL；布局变体 vertical/horizontal/fluid/boxed/condensed/folded。

可借鉴（仅信息架构与密度）：
1. **页面类型与状态样板**：空态页、404/500/maintenance、datagrid（带筛选栏/列显示/分页三件套）、活动时间线、账单/发票列表——v2 的「事件时间线」「审计时间线」「空态/错误态」可以按这个密度做。
2. 侧栏分组带小标题 + 图标 15–16px 的紧凑密度——v2 侧栏 `w-60`、文字 13/14px、组间 8px 节奏的参考。
3. 不引入 Bootstrap、不引入 Tabler 图标集（本项目统一 lucide-react）。

### 2.7 Tremor（tremorlabs/tremor）

核实到的事实：
- Apache-2.0，Copy&Paste React 组件（Tailwind + Radix，35+，可访问）。组件清单：Accordion、AreaChart、BarChart、BarList、Button、Calendar、Callout、Card、CategoryBar、Checkbox、ComboChart、DatePicker、Dialog、Divider、DonutChart、Drawer、DropdownMenu、Input、Label、LineChart、Popover、ProgressBar、ProgressCircle、RadioGroup、Select、Slider、SparkChart、Switch、TabNavigation、Table、Tabs、Textarea、Toast、Toggle、Tooltip、Tracker。
- 2025-10 后 push 放缓。

可借鉴：
1. **KPI 信息呈现**：`Card` + 标题 + 大数字 + `Badge` 涨跌/状态 + `SparkChart` 小趋势 + 底部一句口径（适用于运行总览、数据健康摘要、投递统计）。
2. `BarList`（名称 + 横向条 + 数值，用于「事件量按类型」「失败任务 Top」「今日消耗较高 Agent」）；本项目用 shadcn 原语 + Tailwind 即可实现等价组件（`AdminBarList`），ECharts 只在需要坐标轴/时间序列时用（已有 `components/charts/`）。
3. `ProgressBar`（完整性基线 85%）、`Callout`（inline 告警）——用现有 `Alert`/`Badge` 实现。

不适合照搬：
- 不装 `@tremor/react` 包（Apache-2.0 本身兼容，但会新增 Tailwind 插件/样式耦合，与现有 shadcn token 两套）。
- 其图表封装替换现有 ECharts 封装（`components/charts/` 已有统一封装）。

---

## 3. 横向模式对比

| 维度 | shadcn-admin | Ant Design Pro | Vben | Arco Pro Vue | Refine | 对 v2 的取舍 |
|---|---|---|---|---|---|---|
| 侧栏 | `navGroups{title, items[{title,url,icon,badge,items}]}` + cookie 折叠 | 路由表 `name/icon/access` 生成 | 路由 `meta` + 动态生成 | 路由表生成菜单 | resource + `useMenu` | **路由元数据表派生导航**（Ant/Vben 思路）+ shadcn `Sidebar` 形态（导航数据见 `sidebar-data` 等价物） |
| 顶栏 | `sticky h-16` + 滚动阴影 + 主题/用户 | 右侧 Avatar/Lang/Version | 偏好/用户 | navbar + tab-bar | — | `sticky` 顶栏（面包屑 + 页面标题 + 更新于 + 用户菜单）；**不做多标签页** |
| 搜索 | `⌘K` CommandDialog 按分组 | — | — | — | — | **做** `⌘K` 命令面板（cmdk 已装），匹配页面 + 动作 |
| 面包屑 | — | 有 | 有 | 有 | `useBreadcrumb` | **做**：由路由元数据生成（组名 › 页名 › 详情对象） |
| 数据表格 | TanStack Table + toolbar(搜索/分面/列显示) | ProTable | vxe-table | a-table | `useTable` | **自写轻量 DataTable**：排序/分页/列显隐/空错三态；不引 TanStack Table（现有表 95% 是服务端分页 + 少量本地排序） |
| 表单 | RHF + zod | ProForm | vben-form | a-form | RHF 适配 | **不引 RHF/zod**；统一 `Field` 组件 + 页面级 `useForm` 状态（现有 70 个 mutation 都是简单字段） |
| 权限 | 无 | `access` + `access.ts` | 动态路由 + `v-access` | `guard` + 菜单 | accessControlProvider | **路由元数据 `permission` + `can()`**；403 页与 401 分离 |
| 数据层 | TanStack Query + axios | Umi request | axios + pinia | axios | React Query 适配 | 沿用 TanStack Query + `admin-api.ts`；加 query key 工厂 + 统一 `invalidate` |
| 实时 | — | — | — | — | `useLive` | `refetchInterval` 声明式 + `useLastUpdated` + 聚焦刷新 |
| 错误边界 | 有 error 路由 | `ErrorBoundary` | fallback/internal-error | exception 页 | — | 页面级 `ErrorBoundary`（已有）+ `500` 内部错误 fallback |
| 主题 | 主题切换 + 配置抽屉 | 主题色/布局设置 | 偏好 | dark + 主题色 | — | **亮/暗切换**（现有 `darkMode: 'class'` 已配），不做主题色自定义 |

## 4. 结论：借鉴什么、不引什么

**借鉴（7 条）**
1. 路由元数据单一事实来源（Ant Design Pro `routes.ts` + Vben `meta`）→ 派生侧栏、面包屑、命令菜单、`document.title`、权限过滤。
2. `⌘K` 命令面板按组列页面 + 动作（shadcn-admin）。
3. 侧栏分组 + 徽标（shadcn-admin `navGroups`），徽标数值来自 `/admin/overview` 等已有接口。
4. 表格工具栏三件套（搜索 / 筛选 / 清除）+ 列显示（shadcn-admin `DataTableToolbar`）。
5. 资源 = 路由 + 权限 + query key 前缀 + 标签（Refine resource）→ 一个 `admin-resources.ts` 统一 `invalidate` 粒度。
6. 标准 fallback 页：403 / 404 / 500(内部错误) / offline（Vben fallback 清单 + Ant Pro `OfflineBanner`）。
7. KPI 卡 / BarList / ProgressBar 的信息呈现（Tremor）——用现有 shadcn 原语实现，不引包。

**不引入（记录理由，避免以后再议）**
- Ant Design / antd / Umi Max / antd-style：与项目铁律「前端只用 shadcn/ui」冲突，体积与视觉体系都换掉不划算（不是 ROI 论述，是边界）。
- Vue 系（Arco Pro Vue / Vben）：栈不同，只做模式参考；Arco Pro Vue 已停更。
- Refine 框架：会替换数据层写法，与 362 个 `admin-api.ts` 函数和既有测试冲突；且其 `useTable` 绑 UI 库。
- Bootstrap / Tabler CSS / Tabler 图标 / @tremor/react：与现有 Tailwind + shadcn + lucide 形成第二套体系。
- TanStack Table / react-hook-form / zod / @radix-ui/react-alert-dialog：v2 **零新增 npm 运行时依赖**；`ConfirmDialog` 用现有 `Dialog` + `role="alertdialog"` 实现（详见主设计）。
