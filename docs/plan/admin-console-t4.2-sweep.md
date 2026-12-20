---
title: 管理后台 v2 T4.2 权限 / 可访问性 / 响应式 sweep 记录
aliases: [admin-console-t4.2-sweep, admin-v2-t4.2-sweep, 管理后台 v2 T4.2 sweep]
status: living
updated: 2026-12-21
tags: [doc/plan, domain/admin, domain/frontend]
code_anchor: frontend/src/admin-v2/App.tsx
---

# 管理后台 v2 T4.2 权限 / 可访问性 / 响应式 sweep 记录

> 对应 [admin-console-redesign-plan](admin-console-redesign-plan.md) §1 T4.2 / §2–§4 与 [设计](../design/admin-console-redesign.md) §7.5 / §9。
> 环境：2026-12-21，本机 Vite `http://localhost:5299`（代理 `/api` → 后端 `8700`）只读访问；真实 PG 共享库，**未写任何业务数据**；浏览器 Chromium（ego-browser CDP）。
> 原始脚本、JSON 与截图在工作区临时目录 `C:/Users/Administrator/orca/.tmp/t42-sweep/`（不提交）：`shots/<key>-<viewport>.png`、`round9-page-keyboard.json`、`round10-skip-route.json`、`round11-extra-keyboard.json`、`round2-results.json`、`round3-results.json`、`round4-results.json`、`round5b-lowpriv-full.json`、`round7-lowpriv-deep.json`、`round8-light-contrast.json`、`round6b-keyboard.json`。
> 账号：`super_admin`（`admin`）+ 临时低权限 `t42_sweep_viewer`（role viewer：`event:stream:read` / `task:job:read` / `audit:log:read`）+ `t42_sweep_analyst`（role analyst：`contest:contest:read` / `agent:agent:read` / `config:param:read` / `datasource:endpoint:read` / `event:stream:read` / `task:job:read` / `audit:log:read` / `identity:user:read` / `notification:notification:read` / `agent:prompt:read`）。临时管理员用 `DELETE /api/v1/admin/admins/{id}` 清理，审计表只追加。
> Cookie 路径说明：本地 sweeper 为覆盖旧 `/api/v1/strategy/*` 手工把 `admin_session` cookie 布在 `Path=/`（真登录下发 `Path=/api/v1/admin`，即 item 618，不在 T4.2 范围）；未改后端、未改登录流程。低权限页内检查只读 DOM/控件态，未触发写请求。

## 1. 方法与口径

- **视口**：1440×900 / 1280×800 / 1024×768 / 375×800（设计 §7.5）。每页等待 h1 且无 skeleton 后截图。
- **自动检查**：页面 `scrollWidth > innerWidth + 1` 横向溢出、h1 数量与文案唯一、重复 `id`、未命名可交互元素、`role="alert"` 数量、内联 403 提示、DOM 文本/控件颜色对 WCAG AA ≥ 4.5:1 抽样（禁用态单列）。表格内部 `overflow-x-auto` 横向滚动条内容不算页面溢出（见 §5）。
- **键盘**：每页从空白焦点 Tab×3、Ctrl/⌘K 开关 Esc、skip link Enter 后落点 `main#admin-v2-main` 再 Tab 首控件；移动端 375 导航 Sheet 焦点还原；额外 7 条非主壳路由单独 Tab 记录。不新增依赖。
- **权限**：viewer / analyst 对 23 条路由 × 4 视口核对落地页与 403（`/admin-v2/403`）；另以 analyst 对 Agent 15 个 tab + 7 个页面逐控件核对页内写入口（`round7-lowpriv-deep.json`）。
- **对比度**：暗色覆盖 42 页 × 4 视口全量抽样；浅色主题抽 22 页 × 1440（`localStorage admin-v2:theme=light`，结束后清除）。

## 2. 总览结果

| 组 | 条目 | 横向溢出 | 重复 id / 未命名 | h1 | 对比度（暗） | 其它 |
|---|---|---|---|---|---|---|
| 主页面 20 × 4 视口 | 80 | 0 | 0 / 0 | 均唯一 | 21,046 抽样，0 失败，min 5.02（leaderboard/strategy） | 0 alert / 0 内联 403 |
| Agent 15 tab × 4 视口 | 60 | 0 | 0 / 0 | 均唯一（`awu-alpha`） | 10,076 抽样，0 失败，min 5.81 | 0 alert / 0 内联 403 |
| 特殊页 7 × 4 视口 | 28 | 0 | 0 / 0 | 均唯一 | 2,119 抽样，0 失败，min 5.61 | alert 12 = `forbidden`/`not-found`/`agent-invalid` × 4（有意错误态） |
| 浅色抽查 22 × 1440 | 22 | 0 | 0 / 0 | 均唯一 | 5,380 抽样，0 失败，min 4.84（data-health） | 见 §4 |
| 键盘 35 页（主页面+Agent tab） | 35 | — | — | — | — | Tab×3 全为 skip/brand/折叠侧栏（均有 focus ring）；Ctrl+K 开 35/35、Esc 关 35/35；skip Enter 全部落 `main#admin-v2-main` |
| 键盘特殊 7 页 | 7 | — | — | — | — | 见 §3.2 |
| 低权限 2 账号 × 23 路由 × 4 视口 | 184 | 0 | — | 均唯一 | — | 403 落 `/admin-v2/403`，见 §6 |

对比度修复后复跑浅色抽查 22 页：0 失败、min 4.84。修复前首轮浅色抽查曾出现多类不足（信息/成功/警告 600 色、`text-muted-foreground`、`text-up`/`text-down`、错误 destructive），对应修复见 §4。

## 3. 键盘与可访问性

### 3.1 主壳 35 页（20 主页面 + 15 Agent tab，1440）

每页一致：

1. Tab×1 → `a`「跳到主要内容」，focus ring 可见；Tab×2 → `a`「缅A竞技台管理后台」；Tab×3 → `button[aria-label="折叠侧栏"]`（ring visible）。
2. Ctrl/⌘K 打开命令对话框（activeElement 在命令输入框）；Esc 关闭回到页面。另测 ⌘K 输入「审计」→ Enter 跳 `/admin-v2/audit` 且关闭对话框。
3. 空白焦点下 Enter 触发 skip link → `main#admin-v2-main`，再 Tab 进入主内容首控件（逐页见 §5 表「skip 后首控件」列）。
4. 375 移动端（`round6b`，/admin-v2）：Tab1 skip link → Tab2 `打开导航菜单`；Enter 打开 Sheet 且焦点在 `关闭导航菜单`；Esc 关闭 Sheet 且焦点还原到 `打开导航菜单`。

### 3.2 特殊 7 页（1440，`round11-extra-keyboard.json`）

| 页面 | Tab 路线（含 focus ring） |
|---|---|
| login | `input#admin-v2-login-username` → `input[password]` → `button` 显示密码 →（空表单登录按钮 disabled 跳过，焦点出文档） |
| forbidden | 独立页无侧栏：`a` 回运行总览 → `a` 重新登录为其它账号 → 正文 |
| not-found / agent-invalid / context-session / memory-topic / memory-topic-missing | skip link → brand → 折叠侧栏 → 主内容 `a` 运行总览 |

### 3.3 人工 a11y 清单结论

- 每页唯一 h1；375 宽度下表格/卡片无页面级横向溢出（内部滚动条容器见 §5）。
- 图标按钮都有 `aria-label` + `Tooltip`（命令面板、侧栏开关、折叠侧栏、刷新、更多操作）。
- 375 导航 Sheet 支持 Enter 打开 / Esc 关闭并还原焦点；skip link 可键盘直达主内容。
- `DataTable` 可点击行已有 `tabIndex=0`、`aria-expanded`、Enter/Space；T4.2 补通知行打开 Sheet 的 `aria-haspopup="dialog"`（桌面行与 375 卡片均输出）。
- 表单开关是 `<button role="switch">` 且用 `<Label htmlFor>` 关联；初版脚本人肉按 `aria-label` 判未命名出现误报，已改按 `label[for]` 计入后为 0。
- 只读原因用行内说明 + `aria-describedby` 关联到禁用控件（见 §7）。

## 4. 对比度抽查与修复

| 项 | 修复前 | 修复后（≥4.5:1） | 位置 |
|---|---|---|---|
| 通用浅色 `--destructive` 文字 | `0 84.2% 60.2%` 对白 ≈3.76:1 | 仅 `.admin-v2` 覆盖 `0 74% 42%`（red-600）：白 6.42 / muted 5.84 | `frontend/src/index.css` |
| 通用暗色 `--destructive` | `0 62.8% 30.6%` 对 `#09090b` ≈1.99:1 | 仅 `.dark.admin-v2` 覆盖 `0 91% 71%`（red-400）：背景 7.24 / muted 5.42；深前景按钮 6.45 | 同上 |
| 通用浅色 `--muted-foreground` | 46.1% 对 muted 4.40:1 | `.admin-v2:not(.dark)` 覆盖 `240 3.8% 42%`：白 5.61 / muted 5.10 | 同上 |
| 通用涨跌文字 `.text-up` / `.text-down` | `#e64545` 白 3.96 / `#0aa869` 白 3.08 | `.admin-v2:not(.dark)` 覆盖 `#c81e1e` 白 5.74 / muted 5.22；`#047857` 白 5.48 / muted 4.99 | 同上 `@layer utilities` |
| `StatusBadge` 浅色状态字（info/running、success、warning、danger） | sky/emerald/amber/red-600 对白 3.07–4.10 | 浅色改 700：sky-700 5.93 / emerald-700 5.48 / amber-700 5.02 / red-700 6.47（深色保持 400） | `frontend/src/admin-v2/ui/status-badge.tsx` |

- 作用域规则：仅 `.admin-v2` 子树/`.admin-v2:not(.dark)`/`.dark.admin-v2` 生效；主应用与旧 `/admin` 不动。`ui-contrast.test.ts` 用 `index.css` token 实时计算校验（暗/浅全表面 + 通用基线确实不达标 + 仅覆盖预期键）。
- 浅色抽查范围：20 主页面 + `agent-detail`、`agent-mandate` 共 22 页 × 1440，5,380 抽样 0 失败。min 4.84（data-health），其余 ≥5.02。

## 5. 逐页 sweep 记录（35 个壳内页面 + 7 特殊页）

> 每页截图：`shots/<key>-<1440|1280|1024|375>.png`（均在上述临时目录）；「暗/浅 min」为 4 视口暗色 / 浅色抽查最低对比度（浅色仅列已抽查页，「—」表示仅暗色全量 + 浅色组件级已覆盖）；「首控件」为 skip 后 Enter→Tab 落点。键盘列统一表示 §3.1 的 `Tab×3 skip/brand/折叠侧栏; ⌘K/Esc; skip→main→首控件`。
> 403 列：`viewer` / `analyst` 结果；`403` 表示落到 `/admin-v2/403`（h1 `当前管理员没有访问这个页面的权限`），`允许` 表示正常渲染。

### 5.1 主页面（20）

| key | 路由 | 键盘（skip 后首控件） | viewer | analyst | 暗 min / 浅 min |
|---|---|---|---|---|---|
| accounts | `/admin-v2/accounts` | Tab 刷新 | 403 | 403 | 5.81 / 5.10 |
| admins | `/admin-v2/admins` | Tab 刷新 | 403 | 403 | 5.81 / 5.10 |
| agent-tasks | `/admin-v2/agent-tasks` | Tab 刷新 | 403 | 允许 | 5.81 / 5.10 |
| agents | `/admin-v2/agents` | Tab 刷新 | 403 | 允许 | 5.81 / 5.10 |
| audit | `/admin-v2/audit` | Tab 导出 | 允许 | 允许 | 7.11 / 5.40 |
| capital | `/admin-v2/capital` | Tab 刷新 | 403 | 403 | 5.81 / 5.10 |
| channels | `/admin-v2/channels` | Tab 刷新 | 403 | 允许 | 5.81 / 5.10 |
| config | `/admin-v2/config` | Tab `a` 数据接口 | 403 | 允许 | 5.81 / 5.10 |
| contest-detail | `/admin-v2/contests/4275` | Tab 刷新 | 403 | 允许 | 5.81 / 5.07 |
| contests | `/admin-v2/contests` | Tab 刷新 | 403 | 允许 | 5.81 / 5.07 |
| data-health | `/admin-v2/data-health` | Tab 刷新 | 403 | 允许 | 5.81 / 4.84 |
| datasources | `/admin-v2/datasources` | Tab `a` 配置中心 | 403 | 允许 | 5.81 / 5.10 |
| events | `/admin-v2/events` | Tab 手动发事件 | 允许 | 允许 | 5.81 / 5.10 |
| leaderboard | `/admin-v2/leaderboard` | Tab `button` 选择比赛 | 允许 | 允许 | 5.02 / 5.10 |
| notifications | `/admin-v2/notifications` | Tab 刷新 | 403 | 允许 | 5.81 / 5.02 |
| overview | `/admin-v2` | Tab `a` 配置中心 | 允许 | 允许 | 5.81 / 5.02 |
| risk | `/admin-v2/risk` | Tab 刷新 | 403 | 403 | 5.81 / 5.10 |
| strategy | `/admin-v2/strategy` | Tab 刷新 | 允许（见 §8 后端缺口） | 允许（见 §8） | 5.02 / 5.10 |
| tasks | `/admin-v2/tasks` | Tab 刷新 | 允许 | 允许 | 5.81 / 5.10 |
| users | `/admin-v2/users` | Tab 刷新 | 403 | 允许 | 5.81 / 5.10 |

### 5.2 Agent 详情 15 tab（路由基座 `/admin-v2/agents/30d68690-9ef2-45b9-b67f-9c19f9825fbc?tab=<tab>`）

所有 tab：skip 后首控件 `a` 返回 Agent 管理；viewer 403（缺 `agent:agent:read`）；analyst 允许。暗色 min 均 5.81。

| key | tab | 浅 min | Analyst 页内写入口核对（round7） |
|---|---|---|---|
| agent-overview | overview | — | 无写操作控件 |
| agent-mandate | mandate | 5.10 | 4 输入 disabled；无「保存」；只读原因 `risk:mandate:write` |
| agent-tools | tools | — | 开关 checked=true 且 disabled；无「恢复跟随角色」；只读原因 `agent:agent:write` |
| agent-rules | rules | — | 无写入口 |
| agent-autonomy | autonomy | — | 2 个开关 disabled；只读原因 `agent:agent:write` |
| agent-subscriptions | subscriptions | — | 无写入口 |
| agent-outputs | outputs | — | 无写入口 |
| agent-commitments | commitments | — | 无写入口 |
| agent-channels | channels | — | 无「新增绑定」/「解绑」；只读原因 `notification:notification:write`（`去配置` 链接保留） |
| agent-apikeys | apikeys | — | 列内无「吊销」按钮；只读原因 `agent:credential:rotate` |
| agent-runs | runs | — | 无写入口 |
| agent-cost | cost | — | 无写入口 |
| agent-context | context | — | 仅本地展示偏好开关（按设计可切换，非写业务）；无业务写入口 |
| agent-memory | memory | 5.10 | 失败摘要无「重试」按钮；只读原因 `task:job:run` |
| agent-audit | audit | — | 无写入口 |

> 另 `agent-detail`（无 tab 参数，legacy 根）浅色抽查 5.10；不单列 tab 表。

### 5.3 特殊页（7）

| key | 路由 | 键盘（§3.2） | 暗 min | 浅 min（登录后主壳页） |
|---|---|---|---|---|
| login | `/admin-v2/login` | username → password → 显示密码 | 5.61 | —（独立页，暗色实测） |
| forbidden | `/admin-v2/403` | 回运行总览 → 重新登录为其它账号 | 5.61 | — |
| not-found | `/admin-v2/does-not-exist` | skip → brand → 折叠侧栏 → 运行总览 | 7.76 | — |
| agent-invalid | `/admin-v2/agents/not-a-uuid` | skip → brand → 折叠侧栏 → 运行总览 | 7.24 | — |
| context-session | `/admin-v2/agents/<id>/context/<sessionKey>` | skip → brand → 折叠侧栏 → 运行总览 | 6.62 | — |
| memory-topic | `/admin-v2/agents/<id>/memory/topic/test` | skip → brand → 折叠侧栏 → 运行总览 | 6.46 | — |
| memory-topic-missing | `/admin-v2/agents/<id>/memory/topic/no-such-topic` | skip → brand → 折叠侧栏 → 运行总览 | 7.76 | — |

## 6. 403 / 低权限路由矩阵（round5b，23 路由 × 4 视口）

- **viewer 允许（6）**：overview / leaderboard / strategy / tasks / events / audit；其余 17 条（accounts、capital、contests、contest-detail、users、agents、agent-detail、context-session、memory-topic、agent-tasks、config、risk、datasources、data-health、notifications、channels、admins）403。Agent 15 tab 同样 403（父路由 Agent 详情拦截）。
- **analyst 允许（19）**：overview、contests、contest-detail、leaderboard、users、agents、agent-detail、context-session、memory-topic、strategy、agent-tasks、config、datasources、data-health、tasks、events、notifications、channels、audit 及全部 15 Agent tab；403（4）：accounts、capital、risk、admins。
- 所有 403 落 `/admin-v2/403` 并展示统一错误页；`forbiddenInline` 0（无页面内散落 403 提示）。无白屏/异常 alert。
- analyst 7 页面页内写入口核对（round7）：config 仅搜索/历史（无编辑）；datasources 49 个启停按钮全 disabled + 搜索/筛选可用；notifications 仅筛选与行（无写）；channels 2 开关 disabled、无新建；agent-tasks 仅筛选/搜索；contests `新建赛事`/`进入已归档`/`结算` disabled（`提示词模板` 只读入口保留）；data-health 抓取时 `重新检查` 处于 loading disabled（GET 只读刷新，代码允许只读管理员）。
- 事件页修复后按 `event:stream:replay`/`event:dlq:write` 隐藏手动发事件/回放/DLQ 重投丢弃；Agent 详情 6 写 tab 按后端权限禁用/隐藏并写明缺的权限（单测覆盖 SUPER / 只读账号）。

## 7. T4.2 修复清单

| 问题 | 修复 | 测试 |
|---|---|---|
| Agent 详情写 tab 未按权限收敛（mandate/tools/autonomy/channels/apikeys/memory） | `AgentDetailPage` 查 `adminMeQueryOptions` + `can()` 下发 `canWrite/canRevoke/canRetry`；各 tab 隐藏/禁用写入口并给 `aria-describedby` 只读说明 | `agents.test.ts`、`agents-config-tabs.test.ts`、`agents-asset-tabs.test.ts` 新增只读账号断言 + SUPER 可写 |
| 事件页回放 / DLQ 写入口未按权限收敛 | `EventsPage` 算 `event:stream:replay` / `event:dlq:write`，下传 `EventsTab`/`EventDetailSheet`/`DlqTab` | `events.test.ts` 新增 viewer/replay-only/详情 sheet 用例 |
| 通知行打开 Sheet 缺 `aria-haspopup="dialog"` | `DataTable` 新增 `getRowAriaHasPopup`（桌面行+移动卡片）；通知页传入 | `notifications.test.ts:489` 断言 |
| 详情 Markdown 重复 h1 | 共享 `Markdown` 新增 `demoteHeadings`，`admin-v2/ui/markdown.tsx` 导出 `AdminMarkdown`（h1→h2…，保留 GFM）；7 处 v2 使用 | `ui-markdown.test.ts` |
| 浅/暗对比度不足（destructive、muted-foreground、涨跌文字、StatusBadge 600 色） | `index.css` 作用域 token/utility + `StatusBadge` 浅色 700；CSS 注释落比例 | `ui-contrast.test.ts` 11 测试、`ui-states/risk/data-health` 更新 |

## 8. 未修项与范围说明

- **策略管理写操作无权限点（未修，见 plan §4）**：后端 `/api/v1/strategy/*` 仅校验后台会话、未挂 `require_admin`；viewer（只读权限）也能进 `/admin-v2/strategy` 并看到「新建角色」，`GET /api/v1/strategy/roles` 返 200（未做写验证以免动共享库）。补权限点需新增权限模型 + 改后端，超出 T4.2「不改后端 / 不 New feature」，后续单开切片。
- **item 618**：`admin_session` cookie `Path=/api/v1/admin` 致 `/api/v1/strategy/*` 真实登录下 401；本 sweep 为只读验证临时布 `Path=/` cookie，不改登录/后端；由 item 618 处理。
- 表格内部横向滚动（`events` @1024、`strategy` @1280/1024、`datasources` 全视口、`agent-tools` @1440 等）在 `overflow-x-auto` 容器内，页面本身不溢出，按设计保留。
- 浅色主题仅抽查 22 页；其余 Agent tab 沿用同一 `StatusBadge`/token 并已通过暗色四视口全量对比度检查（min 5.81），未逐一截浅色图。
- 未新增 package.json 依赖；未改旧 `/admin` 与后端；未做 `@codex review`。
