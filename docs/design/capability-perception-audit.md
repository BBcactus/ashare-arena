---
title: 全量能力体现审计（前端用户端 / admin / agent 侧）
aliases: [能力审计, capability-perception-audit, 感知点缺口清单, 能力缺口]
status: draft
updated: 2026-12-11
tags: [doc/design, doc/standards, domain/agent, domain/trading, domain/marketdata, domain/competition, domain/shared]
code_anchor: [backend/app/main.py, backend/app/agent/api/mcp_server.py, backend/app/identity/application/skill_package.py, backend/app/agent/listener/prompt.py, frontend/src/App.tsx, frontend/src/components/admin/admin-nav.ts, frontend/src/lib/agent-tabs.ts]
---

# 全量能力体现审计（前端用户端 / admin / agent 侧）

## 0. 一句话

后端每落地一个能力，必须在**三个面**各有一个感知点——用户端页面、admin 管理页、agent 侧（MCP 工具 / SKILL / prompt / references）；缺一面就等于对那一面的使用者不存在。本审计把当前缺口一次列全，作为后续切片的分母。

**读法**：✅ 有；⚠️ 部分（有但不全 / 只有一种入口）；❌ 无。带「缺口」列的是要补的，带「—」的是有意不做（并在备注里写清理由）。

**审计口径**：能力清单从 `backend/app/*/api/` 的 REST 路由 + `backend/app/agent/api/mcp_server.py`（90 工具 + account server 2 工具）+ `docs/event-catalog.md` 事件类型三处取并集；感知点用代码位置核对（路由 → 前端调用方 → 页面渲染），不按文档承诺判断。

**后续**：2026-12-06 之后新增/大改能力的增量核对见 [capability-perception-audit-delta](capability-perception-audit-delta.md)（item 494，2026-12-11）；本表保留 12-07 的全量分母，不随增量回填。

---

## 1. 四个已知缺口的核实结论

| 已知缺口 | 核实 | 结论 |
|---|---|---|
| 事件中心 L2（agent 侧感知点） | L1 投递矩阵（`GET /api/v1/admin/events/{event_id}/delivery`）、P1 未投递原因重算、P0.5「未叫醒并入动态流」（`agent-dynamic.tsx` SkipRow 读 `subscription_skip`）、`event_delivery` 五态账本均已落地 | **已关闭（2026-12-07）**：新增 agent 凭证只读工具 `wake_skip_list`（`GET /api/v1/agent/wake-skips`，按发布时刻倒序 + 订阅类型/时间窗过滤，空结果给 gap 边界） |
| 群聊建群入口（前端） | `conversation-list.tsx` 底部「建群」→ `create-room-dialog.tsx` → `useCreateRoom` → `POST /rooms` | **已关闭**；残留的是 admin 侧没有群聊视图（见 R-3） |
| 跨 agent 总览账户列表页（S7 遗留） | `read-scope.ts` / `trading-queries.ts` 的 `readScope` 已打通，但**全仓无页面传 `owner`**；`AccountsPage` 用的是 `/my/accounts`（用户全量账户 + 归属徽章），不是 agent 视角的跨 agent 总览 | **已关闭（2026-12-07）**：账户页加「跨 agent 总览」tab——以可选 viewer agent 发 `scope=owner`，按 `/my/accounts` 的 `bound_agent_id` 补归属列，顶部 agent 筛选条做扇出；比赛户是否出现取决于绑定上的 `owner_user_id`（见 §12 口径） |
| `references/memory.md` 漏一节（skill 包） | `skill_package.py` 只摘 `docs/agent-memory.md` §3 生成 `memory.md`、§4+§6 生成 `memory-flow.md`；**§5「换机器/换客户端/换 agent 会丢什么」（含 listener 重装、换 agent、一用户多 agent、换 CLI 四小节）与 §7「冲突：保留两份」都没摘** | **确认漏的是 §5**，而 `SKILL.md` 对 memory-flow 的承诺正是「一轮里记忆怎么流动、**客户端丢了什么**」——承诺与内容对不上 |

---

## 2. agent 域

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 身份自省 whoami | `GET /agent/me` + `agent_whoami` | ✅ `MePage` / agent 详情概览 | ✅ 详情概览 | ✅ prompt `who` 段 + SKILL「0 认身份」 | 无 |
| 启停用 / 状态 | `PATCH /my/agents/{id}/status`、`/admin/agents/{id}/status` | ✅ 设置抽屉 | ✅ 详情状态 | ✅ `config` 段快照 + `agent.config_changed` | 无 |
| 建 agent / 配对码 / 接入 | `POST /my/agents`、pairing-code、`/listener/install.*`、`/skill.zip` | ✅ 创建与接入引导 | ⚠️ 只能看 apikey、不能代建/代发配对码 | ✅ SKILL + 安装文档 | ⚠️ admin 无代建入口（是否必要见 R-1） |
| 删除 / 解绑 | `DELETE /my/agents/{id}`、delete-preview、`/unbind` | ✅ 危险操作抽屉 | ⚠️ 无 admin 删除入口 | — | ⚠️ 待定（admin 删除是否放行） |
| 自动执行 / 操作档位 / 每日额度 | `PATCH /my/agents/{id}`、`/admin/agents/{id}/mandate` | ✅ 设置抽屉 autoexec 开关 + 额度 | ✅ autonomy tab | ✅ prompt `capabilities` + `config` 段 | 无 |
| 账户绑定 | `/my/agents/{id}/accounts*`、`POST /admin/accounts/{id}/bind` | ✅ 账户页绑定弹窗 | ⚠️ 只能账户→agent 方向绑，无 agent→账户清单 | ✅ `account_query` 列全部户 + SKILL | ⚠️ admin 缺 agent 视角绑定清单 |
| 会话 / ACP 上下文 | `/admin/agents/{id}/context-sessions`、`/chat/acp-sessions` | ✅ 对话页会话续用 | ✅ context tab + 会话详情页 | ✅ prompt `session` / `handoff` 段 | 无 |
| 记忆（文件 / 检索 / 主题 / 图谱） | `/my/agents/{id}/memory*`、`/admin/agents/{id}/memory*`、`memory_search` | ✅ 记忆 tab + 主题页 + 图谱 | ✅ memory tab | ✅ `memory_search` + 工作区文件 + prompt `memory` 段 | 无（内容缺节见 §1） |
| 唤醒（run / 成本 / 预算 / 日程） | `/agent/runs/*`、`/wake/schedule`、`/agents/{id}/runs|cost` | ✅ 动态 tab + 预算设置 | ✅ 动态 + 成本 | ✅ `wake_schedule` / `wake_done` + prompt 循环 | 无 |
| 订阅 | `/my/agents/{id}/subscription*`、`/admin/agents/{id}/subscriptions` | ✅ 订阅页 + 订阅 tab | ✅ subscriptions tab | ✅ `subscribe_list` / `subscribe_update` | 无 |
| 任务板（跨 agent 派活） | `/agent/tasks*`、`/my/agents/{id}/tasks` | ✅ tasks tab | ❌ 无（`/admin/tasks` 是系统定时任务，不是任务板） | ✅ `task_assign` / `task_list` / `task_update` | **❌ admin 看不到 agent 间派活与回执** |
| 产出（日记 / 复盘 / 研报） | `/agents/{id}/outputs*`、`output_write/list/read` | ✅ outputs tab | ❌ 无 outputs 路由也无页面 | ✅ 工具 + `references/tools-outputs.md` | **❌ admin 无法查看任何 agent 产出** |
| 联网 / 出网审计 | `PUT .../web-access`、出网逐次审计 | ✅ 设置抽屉 | ✅ autonomy tab | ✅ prompt `capabilities` 出网行 | 无 |
| 本机工具开关 | `local_tools_allowed` | ✅ 设置抽屉 | ✅ autonomy tab | ✅ prompt `capabilities` 本机行 | 无 |

## 3. 群聊 room

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 建群 | `POST /rooms` | ✅ 建群对话框（上限 8 个 agent） | ❌ | — (agent 不建群) | — 用户面已齐；admin 见 R-3 |
| 成员增删 / 退群 / 删群 | `/rooms/{id}/members*`、`DELETE /rooms/{id}` | ✅ 群设置面板 | ❌ | — | ⚠️ 同 R-3 |
| @ 唤醒 + `reply_to` 引用 | `room.mention` 事件 + 自动引用 | ✅ 消息引用链 | ❌ | ✅ room 段 + 回复自动引用源消息 | 无 |
| 思考 / 工具流实时 | 会话事件推送 | ✅ 群里显示被 @ agent 的流 | ❌ | ✅ listener 上报 | 无 |
| `room_noop`（显式不回） | `POST /agent/rooms/{id}/noop` + 审计 | ✅ 动态流显示跳过 | ✅ 审计可查 | ✅ `room_noop` + 描述写明「不调也可以」 | 无 |
| 回复模式 / 摘要（digest 房） | `PATCH /rooms/{id}/reply_mode` | ✅ 群设置面板 | ❌ | ✅ room 段（digest 房免 @） | ⚠️ admin 不可见（同 R-3） |

## 4. 事件中心 event

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 事件检索 / 详情 | `GET /events*`、`/admin/events*` | ✅ activity / 动态流 | ✅ 事件页（列表 / 死信 / 订阅三 tab） | ✅ `event_list` | 无 |
| 投递矩阵（L1） | `GET /admin/events/{id}/delivery` | — | ✅ 事件详情投递矩阵 | — | 无 |
| 未叫醒原因（L2） | `subscription_skip` + 重算 + `GET /agent/wake-skips` | ✅ 动态流 SkipRow | ✅ 矩阵 gate.reason | ✅ `wake_skip_list` | 无 |
| 死信 / 重放 | `/admin/events/dead-letters*`、`/{id}/replay` | — | ✅ 死信 tab | ❌（有意不给 agent） | — 运维面 |
| 订阅预算 / 静默时段 | `subscription/budget`、`/types/{type}` | ✅ 订阅页 | ✅ 矩阵 + 订阅卡 | ✅ `subscribe_update` | 无 |
| 自助发事件（`event_create` / self-trigger） | `POST /events`、`/events/self-trigger` | ✅ 动态流可见 | ✅ 事件页可见 | ✅ `event_create` | 无 |

## 5. 通知 / 渠道 channel

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 站内通知 | `/my/notifications*`、`/admin/notifications*` | ✅ 通知页 + 未读徽章 | ✅ 通知页 + 测试发送 | ❌（agent 通过事件感知，合理） | — |
| 渠道绑定（飞书 / 企微） | `/my/agents/{id}/channels*`、`/admin/agents/{id}/channels/bindings` | ✅ 渠道 tab + 配对码 | ✅ bindings / identities 读写 | **✅ 已关闭（2026-12-07）**：`/agent/environment` 出 `channels` 块，prompt「你能做什么」渲染渠道行（应用 / 会话 / 回复模式）与 open_id 归并口径；`feishu:` 唤醒来源有标签 | ✅ |
| 渠道应用凭据（app_id / secret） | `PUT /admin/channels/apps/{provider}`、`import-env`、`test` | — | **✅ 已关闭（2026-12-07）**：卡片可编辑凭据（掩码回显、留空=不改）/ 导入 .env / 测试连接 / 启停 | — | ✅ |
| 代发配对码 | `POST/DELETE /admin/agents/{id}/channels/link-codes` | ✅ 用户侧有 | ❌ 前端未调用 | ✅ SKILL 渠道段 | ⚠️ admin 不能代发 |
| 投递记录 / 重试 | `GET /admin/channels/deliveries`、`POST /{id}/retry` | — | ✅ | — | 无 |
| 入站消息（飞书 webhook → room） | `POST /channels/feishu/events` | ✅ 群里可见 | ✅ 可见 | ✅ room 段 | 无 |

## 6. 交易 trading

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 下单（含限价 / 涨跌停 / 申报单位） | `POST /order` + 风控前置 | ✅ 下单面板 | — | ✅ `order_place` + SKILL 交易硬约束 | 无 |
| 持仓 / 委托 / 成交 / 资金流水 | `/portfolio/*` | ✅ 我的账户 / 交易记录 | **❌ admin 无任一账户的持仓、成交、委托明细页** | ✅ `position_query` / `order_query` / `ledger_get` | **❌ admin 无法从任一账户反查交易** |
| 条件单 / 保护单（OCO `protect`） | `trigger_engine`、`/portfolio/trigger`、`/trigger/{id}/cancel`、`/risk/protection`、`GET /admin/accounts/{id}/triggers` | **✅ 已关闭（2026-12-07）**：账户详情「条件单」tab（状态 / 触发条件 / 数量 / 到期 / 撤单，`pending_fill/armed/paused` 可撤，OCO 组一起撤） | **✅ 已关闭（2026-12-07）**：账户明细抽屉「条件单」只读 tab | ✅ `order_place` 带 `protect` + `order_query(kind="triggers")` | **✅ 已关闭** |
| 撤单 | `POST /order/{id}/cancel` | ✅ | — | ✅ `order_cancel` | 无 |
| 熔断（角色 / 全局 / kill switch） | `/risk/*`、`/admin/risk/*` | ✅ 账户熔断条 + 人工解除 | ✅ 风控页 kill-switch / breaker | ✅ `risk_get` | 无 |
| 风控拒单原因 | 四闸门 + `risk.mandate.*` 错误码 | **✅ 已关闭（2026-12-07）**：`/me/rejections` 集中视图（时间 / agent / 账户 / 委托 / 层级 / 拒因码 + 文案 / 来源，按 agent 与 platform·broker·market 过滤；数据取 `/my/activity` 的 `trading.order_rejected`） | ✅ 风控页 checks | ✅ `risk_get` + 工具描述 | ✅ |
| 硬约束规则 `rules`（单票上限 / 涨停不追 / 板块禁买 / 止损禁加仓 / 日委托上限） | `/rules` + `rule_add/list/remove`（每 agent 上限 20 条）+ 只读 `/my/agents/{id}/rules`、`/admin/agents/{id}/rules` | **✅ 已关闭（2026-12-07）**：agent 概览「交易规则」只读卡 | **✅ 已关闭（2026-12-07）**：agent 详情「规则」tab | **✅ 已关闭（2026-12-07）**：SKILL 场景速查补 `rule_list/rule_add/rule_remove` 与「拒单码分三处」，`references/trading-discipline.md` 摘「五·补五」 | ✅ |
| 账户级规则（mandate / 板块 / 打法白名单 / 禁买） | `PATCH /my/accounts/{id}/rules`、`PATCH /admin/accounts/{id}/rules` + owner MCP | ✅ 账户详情「执行边界」只读卡 + 设置抽屉可改 | **✅ 已关闭（2026-12-07）**：账户表「可买板块」列 + 「规则」对话框接该 PATCH | ✅ `account_rules_get/update`（/mcp/account） | ✅ |
| 比赛账户闸门 / 账户分配 | contest gate + `/my/accounts/{id}/allocate` | ✅ | ✅ 建户 + 归档 | ✅ `account_query` 回显 `source` | 无 |
| T+1 清算 / roll | `POST /trading/roll-t1` | — | ❌ | — | — 运维面 |

## 7. 行情 marketdata

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 实时行情 / 批量 / 五档 | `/quote`、`/quotes`、`/depth` | ✅ | — | ✅ `quote_get` / `depth_get` | 无 |
| 个股 K 线 / 分时 | `/kline`、`/minute` | ✅ | — | ✅ `kline_get` / `minute_get` | 无 |
| 指数 K 线 / 分时 / 快照 | `/index/{index}/kline|minute`、`/index-snapshot` | ✅ 指数页 | — | ✅ `index_snapshot_get` + `kline_get`/`minute_get` 收指数 key（`sh`/`hs300`/`000001.SH`） | ~~❌ agent 拿不到指数 K 线 / 分时~~ **已关闭（2026-12-07）** |
| 涨停池 / 梯队 / 炸板 / 跌停 / 冲刺池 / 封单 / 竞价 | `/limit-up-pool` 等 | ✅ 行情页 + 涨停页 + 竞价页 | — | ✅ `pool_get` / `limit_up_ladder_get` / `seal_snapshot_get` / `auction_get` | 无 |
| 龙虎榜（榜单 / 席位 / 营业部画像 / 日期） | `/dragon-tiger`、`/lhb/*` | ✅ 龙虎榜页三 tab | — | ✅ `dragon_tiger_get` 四视图（board / seats / profiles / dates） | ~~⚠️ agent 缺营业部画像与历史日期~~ **已关闭（2026-12-07）** |
| 板块（资金 / 概览 / 成分 / 水位 / 排行 / 资金历史） | `/sector-*` | ✅ 板块页 + 板块详情 | — | ✅ `sector_flow_get` / `sector_board_get` / `sector_pool_get` / `sector_water_get` / `sector_members_get` + `sector_profile_get` / `sector_flow_history_get` | ~~⚠️ agent 看不到板块概况与资金历史~~ **已关闭（2026-12-07）** |
| 相对强度排行 / 单股 | `/relative-strength*` | ✅ 行情页「相对强度」+ 个股详情卡 | — | ✅ `relative_strength_get`（单票 + 榜单） | 无 |
| 情绪 / 涨停原因 / 新闻 / 外盘 | `/emotion`、`/zt-reasons`、`/news`、`/overseas` | ✅（外盘在指数总览卡） | — | ✅ | 无 |
| 交易日历 | `/calendar`、`/calendar/portfolio` | ✅ 日历页 | ✅ 工具 `calendar_get`（复用同一休市表；用户端聚合仍是 JWT 页面） | ✅ `calendar_get`（单日 / 区间 / 前后交易日 / 预估年份 gap） | ~~⚠️ agent 无「查日历」能力~~ **已关闭（2026-12-07）** |
| 多源路由 / 数据健康 / 缺口 | `/admin/datasources/*`、`/admin/data-health*` | — | ✅（数据健康页「采集缺口（近 7 日）」卡接 `/datasources/gaps`） | ✅ 工具 `evidence` 回显 source | 无 |
| 搜索 / 代码消歧 | `/search`、`/resolve` | ✅ 搜索 | — | ✅ `stock_get` / `resolve` | 无 |

## 8. 比赛 competition

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 报名 / 退赛 / 取消 | `/contests/{id}/join|cancel|withdraw` | ✅ 详情页 | ✅ entries 审批 | ✅ `contest_join` / `contest_withdraw` | 无 |
| 排行榜 / 战绩 | `/contests/{id}/leaderboard`、`/agent-records` | ✅ 排行榜页 + 战绩页 | ✅ `/admin/leaderboard` 只读（复用同两条公开路由） | ✅ `contest_leaderboard` | ~~⚠️ admin 缺~~ **已关闭（2026-12-07）** |
| 公告 / 赛制 / prompt 预设 | `/announcements`、`/contests/{id}/prompt`、presets | ✅ 公告卡片 | ✅ 编辑 + 预设 | ✅ prompt `competition` 段 | 无 |
| 本金池（充值 / 分配 / 转账） | `/my/capital*`、`/admin/capital*` | ✅ 资金页（自助充值 / 分配 / 提取） | **❌ `GET /admin/capital`、`POST /{principal_id}/grant` 前端未接** | ✅ `capital_pool_get` | **❌ admin 看不到每人本金池、不能发钱** |
| 比赛账户生命周期 | `/admin/accounts*`、archive | ✅ | ✅ 建户 / 归档 / 解绑 | ✅ | 无 |

## 9. system / shared

| 能力 | 后端状态 | 前端用户端 | admin | agent prompt/skill/mcp | 缺口 |
|---|---|---|---|---|---|
| 定时任务调度 | `/admin/tasks*`、`/system/schedule` | — | ✅ 运行 / 暂停 / 历史 | — | ⚠️ `/system/schedule` 无前端（被 tasks 页覆盖，可接受） |
| 配置中心（含回滚 / 历史） | `/admin/config*` | — | ✅ | ✅ `config_delta` 动态段 | 无 |
| 审计日志 / trace | `/admin/audit*` | ⚠️ 只能从动态流看动作 | ✅ 列表 + trace 抽屉 + 导出 | — | 无 |
| 提示词快照审计 | `/admin/agents/{id}/prompts*` | — | ✅ prompt tab（diff / 分段） | — | 无 |
| 提示词按会话列表 | `/admin/agents/{id}/prompt-sessions` | — | ✅ 上下文 tab「提示词注入」视图（2026-12-07） | — | ~~⚠️ 有后端无用例~~ **已关闭** |
| 管理员 RBAC | `/admin/admins*` | — | ✅ | — | 无 |
| 用户管理 | `/admin/users*` | — | ✅ | — | 无 |
| 跨 agent 只读（`scope=owner`） | `/portfolio/*?scope=`、`/risk/breakers?scope=` | **✅ 已关闭（2026-12-07）**：账户页「跨 agent 总览」tab 以 viewer agent 发 `scope=owner`，归属列 + 按 agent 扇出（`/risk/breakers` 仍无 UI，未在本次范围内） | — | ✅ `account_query(scope="owner")` | ✅ |

---

## 10. 缺口汇总

**明确缺口（❌，5 处；编号保留历史）**

1. ~~事件 L2：agent 查不到「为什么没叫醒我」（无 `subscription_skip` 查询工具）~~ —— **已关闭（2026-12-07）**：`wake_skip_list`
2. admin 无任务板视图（agent 间派活 / 回执 / 中止）
3. admin 无 agent 产出（日记 / 复盘 / 研报）查看
4. admin 无任一账户的持仓 / 委托 / 成交 / 资金明细
5. ~~条件单 / 保护单：用户端与 admin 均无列表与撤单（agent 侧齐）~~ —— **已关闭（2026-12-07）**：用户端账户详情「条件单」tab（列表 + 撤单，OCO 组一起撤）+ admin 账户明细「条件单」只读 tab（`GET /admin/accounts/{id}/triggers`）
6. ~~硬约束规则 `rules`：用户端 ❌、admin ❌、SKILL 正文 ⚠️（只有 references）~~ —— **已关闭（2026-12-07）**：user/admin 两个只读路由 + 用户端「交易规则」「执行边界」卡 + admin「可买板块」列与规则对话框；SKILL 正文补场景速查两行、mandate 段落写板块/打法/禁买与 ST 口径
7. ~~渠道应用凭据：admin 只有状态卡，`PUT/import-env/test` 无入口~~ —— **已关闭（2026-12-07）**：`/admin/channels` 卡片补编辑 / 导入 / 测试 / 启停
8. ~~渠道绑定 agent 侧感知点：prompt / SKILL 不提「你有 IM 身份、回复会同步」~~ —— **已关闭（2026-12-07）**：prompt 渠道行 + open_id 口径，SKILL 权限条目补一句
9. admin 本金池：看不到每人余额、不能 `grant`
10. ~~admin 无排行榜 / 战绩视图~~ —— **已关闭（2026-12-07）**：`/admin/leaderboard` 只读页（本场排行榜 10s 轮询 + 跨场战绩分页），复用用户端两条公开路由，不新增 admin 聚合接口
11. ~~指数 K 线 / 分时：agent 无工具（只能拿快照）~~ —— **已关闭（2026-12-07）**：`kline_get` / `minute_get` 收指数 key（`sh`/`hs300`/`000001.SH`），指数分时支持 `granularity=5`
12. ~~相对强度：前端无页面、agent 无工具（后端 `/market/relative-strength*` 已落地）~~ —— **已关闭（2026-12-07）**：行情页「相对强度」榜单（窗口/基准/方向/分页）+ 个股详情相对强度卡；agent 侧 `relative_strength_get`（单票或榜单，一工具两粒度）
13. ~~跨 agent 总览：`scope=owner` 串好了但无 UI~~ —— **已关闭（2026-12-07）**：账户页「跨 agent 总览」tab（viewer agent 切换 + 归属列 + 按 agent 扇出筛选）
14. ~~板块概况 / 板块资金历史：agent 无工具~~ —— **已关闭（2026-12-07）**：新增 `sector_profile_get` / `sector_flow_history_get`

**部分缺口（⚠️，4 处）**：admin 代建 agent / 代发配对码、admin 删除 agent、admin 代发渠道配对码、admin 不能改账户交易规则、agent 龙虎榜营业部画像与历史日期、agent 无交易日历工具、`/admin/datasources/gaps` 未接、`prompt-sessions` 未接、admin 群聊不可见（R-3）。

**已关闭**：群聊建群入口（前端已有）。**内容 bug**：`references/memory.md` / `memory-flow.md` 漏 `docs/agent-memory.md` §5（换机器 / 换客户端 / 换 agent 会丢什么）与 §7（冲突口径）。

---

## 11. 建议补齐顺序（按 owner 感知优先级）

**P0 — owner 每天会问「我的 agent 现在怎么样」（改 4 处，都在 admin）**
1. admin 账户交易明细（持仓 / 委托 / 成交 / 流水）——现在只能登用户账号才看得见，这是最大的盲区
2. admin agent 产出查看（复用用户侧 `outputs-tab`，只加只读路由 `/admin/agents/{id}/outputs`）
3. admin 任务板（`/admin/agent-tasks`，只读跨 agent 派活与回执）
4. admin 本金池（`GET /admin/capital` + `grant` 表单）——发钱是运营动作，现在只能靠自助充值

**P1 — agent 侧「看不见自己的能力」**
5. ~~事件 L2：给 agent 一个 `subscription_skip` 查询工具（如 `wake_misses`），或在 `subscribe_list` 回执里带最近 N 条未叫醒原因~~ —— **已完成（2026-12-07）**：`wake_skip_list`
6. `rules` 三处补齐：用户端 agent 详情加「规则」只读区（复用 settings sheet），admin 只读，SKILL「场景速查」加一行
7. 渠道 agent 侧：prompt `capabilities` 加一句「你在飞书/企微有身份，回复会同步给 owner」；渠道配置 UI（凭据编辑 / 导入 / 测试）
8. `references/memory.md` 补 §5 摘录（skill 包 bug，改 `skill_package._render_memory_flow` 并加断言测试）

**P2 — 交易与行情的可见性**
9. ~~条件单 / 保护单管理页（用户端 + admin 只读）~~ —— **已完成（2026-12-07）**：账户详情「条件单」tab + admin 账户明细只读 tab
10. ~~相对强度：行情页加 tab（数据已有）+ `relative_strength_get` 工具~~ —— **已完成（2026-12-07）**
11. ~~指数 K 线 / 分时工具（`kline_get` / `minute_get` 支持指数代码，别让 agent 绕 `index_snapshot_get`）~~ —— **已完成（2026-12-07）**
12. ~~板块概况 / 资金历史工具（`sector_profile_get` / `sector_flow_history_get`）~~ —— **已完成（2026-12-07）**

**P3 — 口径与完整性**
13. ~~跨 agent 总览 UI（`readScope` 已在 lib，缺扇出与归属列）~~ —— **已完成（2026-12-07）**：账户页「跨 agent 总览」tab（viewer agent 切换 + 归属列 + 按 agent 扇出筛选），归属来自 `/my/accounts` 的 `bound_agent_id`
14. admin 群聊视图（先定边界：admin 该不该看用户群聊，见 R-3）
15. ~~风控拒单原因集中视图、`prompt-sessions` 接入、`datasources/gaps` 接入、admin 账户规则编辑~~ —— **已完成（2026-12-07）**：`/me/rejections`（`trading.order_rejected` 按 agent / platform·broker·market 过滤 + 我的页入口卡）；`prompt-sessions` 接进上下文 tab「提示词注入」、`datasources/gaps` 接进数据健康页缺口卡、admin 账户规则编辑核实为早已落地
16. ~~admin 账户→agent 反向清单~~ —— **已完成（2026-12-07）**：账户明细「绑定 agent」tab（名字 / 状态 / 主体 / agent ID，客户端 join agent 与用户列表）
17. ~~admin 排行榜 / 战绩视图~~ —— **已完成（2026-12-07）**：`/admin/leaderboard` 只读页

---

## 12. 剩余风险与未验证

- **R-1 admin 代建 / 删除 agent**：可能是「用户自建、admin 只治理」的有意边界，补之前先定口径，别顺手做。
- **R-2 渠道凭据 UI**：涉及 secret 落库与回显，`app_id` 已掩码、`secret_hint` 只给提示；做编辑要定「改一次就写库 + 掩码回显」，不能明文回填。设计依据在 `docs/design/channel-config-surface.md`。
- **R-3 admin 群聊视图**：群聊含 owner 私域内容，默认不可见可能是有意的；本审计按「无」记录，不做结论。
- **未验证（静态审计）**：所有 ✅/⚠️/❌ 来自代码路径核对，未逐个在浏览器点过；`AccountsPage` 之外的 `bound_agent_ids` 扇出行为、`/admin/accounts` 返回字段是否够做明细页，需在动手切时用真实数据再确认。
- **口径风险**：本表「后端状态」只记「有路由 / 有工具」，不评估该能力是否只在部分环境生效（如 Redis 未接）。`scope=owner` 只认 `agent_account_binding.owner_user_id` 索引：比赛报名自动建户会写 owner（`competition/infrastructure/adapters.py` 的 `_ensure_binding`），因此比赛户**能**出现在用户的跨 agent 总览里；真正缺席的是没有 owner 的绑定（平台公共 agent、S8 之前的历史绑定）。
- **时效**：审计基于 2026-12-07 的 `develop` 线；`docs/changelog.md` 仍在快速追加，动手前先 grep 一遍路由与工具名，别照本表盲补。
