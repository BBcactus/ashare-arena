---
title: 能力体现 delta 审计（2026-12-06 → 2026-12-11）
aliases: [delta 能力审计, capability-perception-audit-delta, 新能力感知缺口]
status: draft
updated: 2026-12-11
tags: [doc/design, doc/standards, domain/agent, domain/trading, domain/marketdata, domain/analysis]
code_anchor: [backend/app/agent/api/mcp_server.py, backend/app/identity/application/skill_package.py, backend/app/agent/listener/prompt.py, frontend/src/App.tsx, frontend/src/components/admin/admin-nav.ts]
---

# 能力体现 delta 审计（2026-12-06 → 2026-12-11）

## 0. 一句话

12-06 全量审计（[capability-perception-audit](capability-perception-audit.md)）之后新落地的后端能力里，**选股、竞价、盘中实时三条线都只补齐了后端与 agent 侧，用户端/管理端停在旧口径**；其中 held 下单全放开后的权限文案已经是**事实错误**，优先级高于所有「缺个标识」类缺口。

## 1. 范围与口径

- **时间窗**：2026-12-06 审计之后合入 `develop` 的能力，按 `git log --since=2026-12-06` 逐条筛。只列**新能力或大改**；纯修 bug、并发/安全加固、测试、重构不计入。
- **三面**：前端用户端 / admin 管理页 / agent 侧（MCP docstring、SKILL、listener prompt、references）。判定标准同全量审计：**代码路径核对**，不按文档承诺判断。✅ 有；⚠️ 部分（有但不完整/只有一种入口）；❌ 无；— 有意不做。
- **已排除**：2026-12-07 已关闭的事件 L2（`wake_skip_list`）、`rules` 三面、渠道凭据 UI 不算 delta；竞价过程前端（item 492）与 skill 路由（item 493）已派，不重复列缺口。
- **不在范围**：日历页宽屏两栏等纯前端布局改动；事件生产者白名单、选股请求并发锁、LHB 重放时间戳等修复类提交。

## 2. 新能力三面现状

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 通用选股引擎（S8 指标层 / S9 板块聚合 / S10 龙虎榜聚合 / S11 条件编辑器） | ✅ `GET /analysis/screen/{fields,query,explain}` + DSL `expr`/`box_days`/`amp_cap` | ✅ `/watchlist` 四 tab（自选/问/手选/盘中突破），手选有字段目录与条件编辑器 | ⚠️ 数据健康页能看到 `screen-live` 采集任务，没有选股业务视图 | ✅ `tools-screen.md` 路由 + `screen_fields`/`screen_query`/`screen_explain` + prompt `human.screen_request` | ⚠️ admin 无选股请求/命中观测（P3，见 §4） |
| 一句话选股请求（S4 生命周期） | ✅ `POST/GET/retry /agent/screen/requests` + `human.screen_request` 定向唤醒 | ✅ 「问」tab 提交一句话、看 pending/parsed/rejected、失败可重试 | ❌ 无请求生命周期视图（`/admin/tasks` 是系统定时任务，不是这张表） | ✅ prompt 有处理段 + `screen_result_submit` 唯一回传通道 + `subscribe_list` 可见事件 | ❌ admin 看不到 pending/parsed/rejected（P3 可选） |
| 盘中箱体突破扫描（S1–S3 + 盘中突破 tab） | ✅ `screen-live` 180s 扫描 → `screen_live_hit` + `market.box_breakout`（P1，去重一天一只） | ✅ `/watchlist` 第四 tab「盘中突破」，30s 刷新，带 coverage | ✅ 数据健康页可见 `screen-live` 的 `task_run`/coverage，无命中明细 | ✅ 事件在 `available_types` 与 event-catalog；`trend_follow` 预设默认订阅；payload 带量比/突破幅度/箱体振幅 | — 命中明细与新增 MCP 工具均有意不做（§4） |
| 集合竞价撮合（S1+S2 窗口 + 09:25 结算） | ✅ 09:15–09:30 竞价窗口、09:25 开盘价一次性撮合、09:20–09:25 撤单锁；held 与 owner 同权挂单 | ⚠️ 顶栏 09:15–09:30 有「集合竞价」时段 chip；**下单面板无窗口/结算/撤单锁说明，委托行不显示 `auction_pending`** | ⚠️ 账户明细能看委托状态，但没有竞价窗口/竞价池标记 | ✅ SKILL 第 38 行、prompt 103–105/2432–2438、`trading.auction_settled` 唤醒文案 | ⚠️ 用户端缺竞价语义（P1） |
| 竞价过程帧采集与查询（S1–S5） | ✅ `auction_frame` 表 + 30 天保留 + `auction_process_get` | ❌ 无帧序列视图（item 492 已派） | — | ✅ item 493 已进 skill 路由 + `auction_process_get` gap 口径 | 已派，不重复 |
| RS 相对强度盘中实时（item 490） | ✅ 连续竞价内 `fact.realtime=true`、`as_of=报价时点`、items `stale` | ⚠️ 榜单/卡片只显示收益与分位，**无「盘中实时/截至收盘」标识**；前端类型未接收 `realtime`/`as_of`，榜单 item 未接收 `stale` | — | ⚠️ `docs/mcp-tools.md` 已写 `realtime`，但 MCP docstring 仍只列 `stale` | ⚠️ 用户端 P2；agent 描述 P3 |
| 板块榜盘中实时（be808ca5） | ✅ 当天行从 `sector_flow_tick` 现算，返回 `trade_date=今天`/`stale=false`/`data_source=sector_flow_tick`/`source=local`/`as_of` | ⚠️ 页面只显示 `trade_date`，**无「盘中实时」标识**；`SectorBoardFact` 类型没有 `data_source`/`source`/`as_of` | — | ⚠️ `sector_board_get` docstring 仍只写「stale=true 表示数据日不是今天」，未提实时来源 | ⚠️ 两端均 P3 |
| 板块水位 `sector_water_30` / `sector_daily` 五列 | ✅ 注册为选股字段（`sector_agg`，30 日窗）；五列落库属读侧优化 | ✅ 手选字段目录自动出现 | — | ✅ `screen_fields` 自动可见 | — 有意不做独立页/独立工具（§4） |
| held 下单全放开（item 478/480） | ✅ 去掉每日笔数上限与 `auto_level` 闸门，只留账户 mandate + `autoexec_enabled` | ❌ 仍写「下单权限：平台事件唤醒时不可下单」「仍受 L1/L2 档位与风控额度约束」「每日自主下单额度在 agent 设置中管理」 | ⚠️ 列表/详情仍以「自动档 L0/L1/L2」展示，未注明 item 480 起仅展示 | ✅ SKILL 第 38 行、prompt 2432/2861 已写「无每日笔数或授权档位限制」 | ❌ 用户端 P0/P1；admin P2 |
| 记忆文件删除传播（1e5b540a） | ✅ listener 轮末 DELETE 快照 + `memory_file_delete` + 归档语义 | — 记忆 tab 只读 | — admin 记忆 tab 只读 | ✅ `memory-flow.md` 摘 §4–§7 + `memory_file_delete` 工具 | — 有意不做用户/Admin 删除入口（§4） |

> 选股数据底座（`fact_valuation` 日更、ST 历史、LHB 聚合、板块聚合）不单列：它们只经选股字段目录暴露，三面状态随「通用选股引擎」一行。

## 3. 缺口清单（按补齐顺序）

### P0 — 用户被教错权限模型（必须改文案）

1. **held 唤醒「不可下单」已经过时**
   - `frontend/src/components/chat/chat-header.tsx:80`：`下单权限：平台事件唤醒时不可下单`。
   - `frontend/src/lib/autoexec.ts:7-8`：`平台可在唤醒中按其打法下单（仍受 L1/L2 档位与风控额度约束）`；`frontend/src/lib/autoexec.test.ts:19` 还把这个错误口径写成断言。
   - 理由：item 478 起 held 与 owner 同权挂单，item 480 起不再有 L1/L2 闸门；真实闸门是 `kill_switch → autoexec_enabled → 交易时段 → 账户 mandate`。用户按旧文案会以为「平台永远不会自动买」，与开关行为相反。

### P1 — 指到不存在的设置 / 竞价语义缺失

2. **「每日自主额度」是已删概念**
   - `frontend/src/components/agents/agent-overview.tsx:266`：`每日自主下单额度在 agent 设置中管理`。
   - `frontend/src/components/agents/agent-settings-sheet.tsx:54`：SheetDescription 仍列「每日自主额度」，但正文只剩 autoexec/ACP/web。
   - 理由：item 480 已删每日笔数；用户会去设置里找一个不存在的输入框。

3. **用户端没有任何竞价撮合语义**
   - `frontend/src/components/portfolio/order-panel.tsx` 只有「限价拦截，按盘口成交」的 Hint，没有 09:15–09:30 可挂、09:20–09:25 撤单锁、09:25 按开盘价一次性撮合。
   - `frontend/src/lib/types.ts` 的 `OrderItem` 未收 `auction_pending`，虽然后端 `Order.to_payload()` 已返回；委托列表因此无法标「待 09:25 竞价结算」。
   - 理由：09:16 手动挂单的用户会以为在连续竞价排队，实际要等 09:25 定价，且 09:20 后撤不掉；下单面板与委托行至少要有窗口提示与竞价态标识。

### P2 — 退役档位仍在展示 / 实时标识没接到 UI

4. **用户端 `auto_level` 仍按「半自动/全自动」解释**
   - `frontend/src/components/chat/chat-header.tsx:22-25,57,108`（`LEVEL_HINT` + 徽章）。
   - `frontend/src/pages/AgentsPage.tsx:36-39,113`（列表自带的 `AUTO_LEVEL_LABEL`）。
   - 理由：`auto_level` 字段仍返回但已不参与下单（`docs/mcp-tools.md` #62 明写「仅展示」）；「L2 全自动」会让人以为存在授权等级。改成中性展示或直接去掉。

5. **admin 同样展示退役档位**
   - `frontend/src/pages/admin/AdminAgentsPage.tsx:403`（列表 `agent.auto_level`）、`:476`（详情「自动档」）。
   - 理由：admin 会按「自动档」判断 agent 权限，实际权限只在账户 mandate + autoexec；要么标「仅展示」，要么从概览移除。

6. **RS 实时字段没进用户端类型与页面**
   - `frontend/src/lib/types.ts` 的 `RelativeStrengthFact` / `RelativeStrengthRankingFact` 无 `realtime`/`as_of`，`RelativeStrengthRankingItem` 注释还写「没有 trade_date/stale」而 item 实际已有 `stale`。
   - `frontend/src/pages/RelativeStrengthPage.tsx` 与 `frontend/src/components/market/relative-strength-card.tsx` 都不显示「盘中实时 / 截至收盘」。
   - 理由：item 490 的价值就是让使用者分清「今天的实时截面」与「上一交易日收盘」，字段不接 UI 等于只做了一半；`stale` 未接还会把停牌股的 rank 展示得和正常股一样。

### P3 — 实时口径的最后一公里 / admin 可选观测

7. **板块榜实时标识**：`frontend/src/lib/types.ts` 的 `SectorBoardFact` 补 `data_source`/`source`/`as_of`，`frontend/src/pages/SectorsPage.tsx` 在 `data_source=sector_flow_tick` 时显示「盘中实时」。现在只能靠 `trade_date=今天` 猜。

8. **agent 侧实时口径**：`backend/app/agent/api/mcp_server.py` 的 `relative_strength_get` 描述补 `realtime/as_of`，`sector_board_get` 描述补 `data_source/source/as_of`。`docs/mcp-tools.md` 已写，但 MCP docstring 才是 agent 实际读到的 prompt。

9. **admin 一句话选股请求观测（可选）**：可复用 `/admin/agent-tasks` 的只读形态，列出 pending/parsed/rejected 与失败原因。属用户与 agent 的私域内容，异常已有 audit 与事件兜底，没有运营动作前不必做。

## 4. 有意不做（写清理由）

| 项 | 理由 |
|---|---|
| 竞价过程帧前端 | item 492 已派；在补，不重复列缺口 |
| 记忆文件删除的用户端/admin 入口 | 记忆归 agent 工作区，owner/admin 只读查看；删除传播是 listener 的本地语义（`docs/agent-memory.md` §4），不是平台管理动作 |
| `sector_water_30` 独立页面/独立 MCP 工具 | 它是选股字段（`sector_agg`），受众是条件编辑器与 `screen_fields`；单独做图会把这个「对次日板块涨跌负 IC、均值回归」的字段包装成择时信号（`docs/design/sector-water-bowl.md` 明确不要当追涨信号） |
| admin 盘中突破命中明细 | admin 需要的是采集健康，数据健康页已显示 `screen-live` 的 `task_run`/coverage；逐条命中与用户端「盘中突破」tab 重复，且没有治理动作 |
| 盘中扫描新增 MCP 工具 | 设计明确 v1 不加：agent 已被 `market.box_breakout` 唤醒，历史定格用 `screen_query`；加工具要同步总数门禁，等真实需求再开 |
| admin 委托行加 `auction_pending` 列 | admin 看委托状态即可；竞价池是 broker 撮合细节，09:25 自动结算，不是运营语义 |

## 5. 统计与后续

- **明确缺口（❌/事实错误，需补）3 项**：held 权限文案（P0）、每日自主额度残留（P1）、竞价用户端语义（P1）。
- **部分缺口（⚠️，一面有入口但不完整）6 项**：用户端 `auto_level` 解释、admin 退役档位、RS 用户端实时标识、板块榜用户端实时标识、RS agent 描述、板块榜 agent 描述。另有 1 项 admin 一句话选股观测标为可选（P3），不算必须补。
- **有意不做 5 项**（§4 除竞价帧前端外）；另有 2 项已派/已落：竞价帧前端 item 492、竞价 skill 路由 item 493。
- **建议下一刀**：先做 P0+P1（三处文案 + 竞价提示），都是前端文案/类型小改，能立刻消除「教错权限模型」；P2 的 RS 实时标识与 item 490 同域，适合一起验收；P3 的实时标识与 agent 描述可并进同一片。

## 6. 未验证与边界

- 本审计是静态代码核对，没有在浏览器里逐页点过；P1 的竞价提示位置、P2 的 RS 标识放在页头还是表格角标，动手时按 `docs/standards/` 的组件与文案规范再定。
- 「用户端」只核了 `frontend/src` 的页面与组件，没核移动端 375px 下的实际破版；竞价提示与实时角标都要按 `frontend/CLAUDE.md` §0 的「不加说明书式小字」处理，优先用 badge/角标而不是整段说明。
- 「admin」只核了 `/admin` 路由下的页面与 `admin-api.ts`，没核后端是否已经把 `screen_request` 暴露给 admin；当前 `backend/app/admin` 无相关路由。
- 时间窗以 `git log` 的提交时间为准；12-06 当天合并但审计文档未覆盖的提交可能落在边界上，后续补片前先 grep 路由与工具名。
