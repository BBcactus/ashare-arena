---
title: 我的 Agent（用户端）
status: stable
updated: 2026-12-15
tags: [doc/spec, domain/agent, domain/frontend]
code_anchor: []
---

# 我的 Agent（用户端）

> 个人用户区的「我的 Agent」：登录用户看自己名下的 agent、改它的边界、查它的历史。
> 与管理员后台的 agent 列表（`docs/admin-console.md`）同一套信息架构，但**数据范围严格限当前登录用户**。
> 术语以 `docs/glossary.md` 为准（agent / principal / mandate / 唤醒 / 运行账）。

## 1. 页面

| 路由 | 视图 | 说明 |
|---|---|---|
| `/me/agents` | 列表 | 一个 agent 一张卡：名称、状态、auto_level、引擎、在线点、绑定的股票账户与合计权益、最近活跃、状态切换。底部是后端分页条 |
| `/me/agents/:agentId` | 详情 | 头部（名称 / 状态 / 引擎 / listener 版本 / 角色 / 本金）→ 分区 Tab：**概览**（接入卡片 / 权限 / 股票账户 / 最近历史）/ **管理** / **事件** / **行动** / **日记** / **记忆** |

空态：列表没有任何 agent 时只给「还没有 agent」+ 新建按钮；详情找不到时给「找不到这个 agent（可能已经删了）」+ 回列表。两者都不报错。

## 2. 接口契约

接口都在 `backend/app/identity/api/user_routes.py`（`/my/*` 是用户 JWT 通道），
历史 / 事件 / 行动 / 日记 / 记忆的用例与适配器在 `backend/app/agent/`
（`domain/{history,feed}.py`、`application/{history,feed}.py`、`infrastructure/`）——`/my/agents` 这个名字属于 identity，
这些视图属于 agent 领域。

| 方法 | 路径 | 参数 | 返回 |
|---|---|---|---|
| GET | `/api/v1/my/agents` | `page`（≥1，默认 1）、`page_size`（1–200，默认 50） | `{items, count, pagination}` + 每项在线状态 |
| GET | `/api/v1/my/agents/{id}` | — | agent 基础字段 + `online/last_seen_at/...` + `history_summary{total, latest_at}` |
| PATCH | `/api/v1/my/agents/{id}` | 任意子集：`name` / `role` / mandate 五项 | 改后的 agent（`agent_payload`） |
| POST | `/api/v1/my/agents/{id}/status` | `{status: "active" \| "paused"}` | 改后的 agent（§7） |
| GET | `/api/v1/my/agents/{id}/history` | `page`、`page_size` | `{items, count, pagination}`，条目见 §3 |
| GET | `/api/v1/my/agents/{id}/events` | `page`、`page_size`、`category`（可选） | 事件条目（与历史里的 `kind=event` 同构） |
| GET | `/api/v1/my/agents/{id}/actions` | `page`、`page_size` | 每轮执行 + 唤醒源 + 该轮产出（§8） |
| GET | `/api/v1/my/agents/{id}/notes` | `page`、`page_size` | 日记（`note`）条目 |
| GET | `/api/v1/my/agents/{id}/memory` | — | 记忆快照（立场 / 活着的计划 / 待办议程 / 笔记数） |
| GET | `/api/v1/my/agents/{id}/memory/files` | — | 归属校验后的记忆文件元数据（path/sha256/size/version/updated_at/source），不返回正文；source=server，本地实时列表需 listener 后续上报 |
| GET | `/api/v1/my/agents/{id}/memory/file?path=MEMORY.md` | `path`（必填，相对路径） | 归属校验后的完整服务端快照：`path/content/sha256/size/version/updated_at/source=server`。支持 `SOUL.md`、`ROLE.md`、`AGENTS.md`、`MEMORY.md` 与嵌套 `memory/**/*.md`；不存在 404，非法路径 422，无归属先返回 404 |
| GET | `/api/v1/my/agents/{id}/memory/graph` | `status`（可选，`active`/`archived`/`outdated`/`superseded`） | 归属校验后的记忆图谱：`nodes`（slug/path/title/description/tags/status/updated/related/links/backlinks/degree）+ `edges` + `tags`（tag → slugs）+ `scanned/count/statuses/scope/index_path`。正文不随图谱返回，点开详情再走 `memory/file`；非法 `status` 422 |
| GET | `/api/v1/my/agents/{id}/tasks` | `box`（`received`/`sent`/`all`，默认 `received`）、`status`（可选）、`limit`（1–200，默认 50）、`offset`（≥0） | `{agent_id, box, count, items[]}`，条目与 MCP `task_list` 同构（含双方名字、depth、decline_reason、result） |
| GET | `/api/v1/my/activity` | `page`、`page_size`、`agent_id`（可选）、`category`（可选） | **跨 agent 活动流**：`{items, count, category, categories, agent_id, pagination}`，条目同 `GET /activity` 再带 `agent_id`/`agent_name`；`agent_id` 不在名下 → 404 `agent.not_owned`（防枚举） |

**会话策略（#362）**：Agent 设置抽屉的「会话复用」区可选重建时机——持续复用（默认，跨日只刷新时间/交易日/事实）、每日重建、空闲后重建；有效策略与最近一次换会话原因来自 `GET /agent/session-policy`，修改走 `PUT /agent/session-policy`（只影响下一轮，不打断当前轮，不清已存会话）。最近原因只存短文案与会话号前缀，不含私聊正文。

分页走全局内核 `app/shared/kernel/pagination.py`：`fact.pagination = {page, page_size, total, total_pages}`，
`total` 是 SQL 里 `count(*)` 的真值，越界页收敛到最后一页，前端不做假分页。

> 例外是 `/my/activity`：它按 agent 循环取现成的 per-agent 用例（不另写跨表查询），
> 每个 agent 最多取 `MAX_ACTIVITY_ITEMS=200` 条，所以 `pagination.total` 是**下界**——
> 页内顺序与页级正确，全局精确计数不保证；`truncated` 明确「本页不是全部」。
> 需要精确总数就得在 `EventStorePort` 上补跨表 count，那是另一件事。

## 3. 历史数据口径

只合并**已经持久化**的两张表（`UNION ALL` 在 SQL 里排序 + 分页，不在 Python 里切窗口）：

| 来源 | 取哪些行 | 一条长什么样 |
|---|---|---|
| `run_record` | `agent_id = <id>` 的每一轮执行 | `kind=run`：`title="执行 · <outcome>"`，`detail.duration_ms`、`state`、`outcome`、`origin`、`access`、`token_used`、`wake_id`、被哪条事件叫醒（`trigger` / `trigger_title`） |
| `event` | `subject_type='agent' AND subject_id=<id>`，**或**经 `wake_queue.agent_id=<id>` 投递给它的事件 | `kind=event`：`title` 是中文短标题（成交 / 拒单 / 日亏损熔断 / 比赛淘汰…），`detail.payload` 原文，`related` 是可点开的关联对象 |

条目字段：`kind / category / at / title / detail / event_id / trace_id / severity / event_type / subject / related`，
与 `GET /agent/activity` 的条目同构（前端可复用渲染），区别是这里**分页且只按时间倒序**。

## 4. 五个视角 → 现有对象（映射表）

owner 要的「管理 / 事件 / 行动 / 日记 / 记忆」，落到已有的表和用例上：

| owner 的说法 | 现有对象 | 能不能给 | 落在哪 |
|---|---|---|---|
| **管理** | `agent.name` / `agent.role` / `mandate`（本金、单票、总仓、日亏、每日笔数）/ `agent.status` | 能（`PATCH` 已有；`status` 本次补 active↔paused） | `PATCH /my/agents/{id}`、`POST /my/agents/{id}/status` |
| **事件** | `event`（下单成交 / 拒单 / 风控熔断 / 比赛状态 / owner 指令 / 启停用） | 能，可按 `category` 过滤 | `GET /my/agents/{id}/events` |
| **行动** | `run_record`（一轮执行：唤醒源、耗时、结果、token）+ 该轮时间窗内落库的 `note` / `plan` / `agenda_item` | 能到这个粒度；**工具调用明细拿不到**（见 §5） | `GET /my/agents/{id}/actions` |
| **日记** | `note`（`subject / claim / evidence / confidence / as_of`） | 能，时间倒序分页 | `GET /my/agents/{id}/notes` |
| **记忆** | `desk`（立场 + 看板 + 未解问题 + 约束 + 上次复盘）+ 活着的 `plan` + `agenda_item`（待办在前、最近收尾的在后，带结论摘要）+ 笔记计数 | 能（快照，不是列表） | `GET /my/agents/{id}/memory` |

**没有独立的 memory / review 表**，别去造：`memory_namespace` 只是一个命名空间标识串，
「记忆」的实体就是 desk + plan + agenda + note；「复盘」是 `agenda_item.kind='review'` 加 `desk.last_review`。

## 5. 拿不到（不伪造）

| 想要的口径 | 现状 | 建议 |
|---|---|---|
| agent 每一轮的工具调用明细（调了哪个 MCP 工具、参数、返回） | 只在 listener 本地日志与 `agent_conversation_events` 的 progress 里，**未按 agent 归档**；`run_record` 没有工具字段 | 需要时给 `conversation_event` 加 agent 维度索引并暴露 `GET /my/agents/{id}/turns` |
| 逐笔成交 / 流水 | 在 `trading` 领域（交割单、资金流水），**与 agent 无直接外键**，只能经绑定的账户反查 | 以账户维度展示（详情页已链到 `/me/accounts/{id}`），不要在这里造一份 |
| 当前持仓 | 是**状态**不是历史，走 `/my/agents/{id}/accounts`（每项带 `market_value` / `equity`） | — |
| 参与的比赛 | `contest_entry.agent_id` 有，但没有「按 agent 查比赛」的读接口 | 需要时补 `GET /my/agents/{id}/contests` |
| 独立的历史时间线里混入笔记 / 计划 / 议程 | 它们是**独立生命周期**，且 `run_record → chat 轮` 没有稳定的关联键 | 已按 owner 要的五个视角拆成独立接口；`history` 只留运行账 + 事件，避免同一条内容出现两次 |

## 6. 权限语义（第一优先级）

- 过滤在 SQL 层：`owner_user_id = <当前 user.id>`（列表 / 分页计数）与 `owner_user_id = ? AND id = ?`（详情 / 各视图前置校验）。
- **别人的 agent 一律 404 `agent.not_owned`**，不是 403 —— 403 等于告诉对方「这个 id 存在」。
  写操作也一样：`SetMyAgentStatus` 在用例里先按 owner 取，取不到就 404，没有「按 id 直接写」的入口。
- 未登录 401 `auth.missing_token`（`require_user` 在解 JWT 前就拒）。
- 前端不做权限判断，只负责展示；可见范围永远由后端算。

## 7. 管理：改名 / 改边界 / 暂停唤醒

- `PATCH /my/agents/{id}`（已有）：`name`、`role`、mandate 五项，**局部更新**（只改传了的字段）。改完 agent 下次唤醒读到新边界，不用重启。
- `POST /my/agents/{id}/status`（本次新增）：只允许 `active ↔ paused`。
  - **`paused` 的语义是「不再被唤醒」**：`POST /wakes/claim` 与 SSE `GET /agent/events/stream` 两侧都按 `agent.status` 过滤，
    事件留在 `wake_queue` 里不丢，恢复后照常补送（at-least-once 不破）。
  - 暂停**不动**账号、持仓、凭据、记忆、笔记、计划、历史、比赛报名——暂停的是「醒来的权利」。
  - 传 `disabled` 直接 `InvalidArgument`：`disabled` 是 `DELETE /my/agents/{id}` 的终态（吊销凭据 + 清 engine），
    那是不可逆的删除，不是「停」。用户端不提供从这个入口进入 `disabled` 的路径。
  - **已停用的 agent 不能被 owner 改回任何状态**：目标 `active` 一律 409 `agent.status_terminal`（与管理员通道
    `agent/application/admin_agent_ops.py::UpdateAgentStatus` 同一个错误码）。否则「停用」只挡到 owner 点「恢复」为止，
    同一把旧 key 立刻复活；停用是终态，恢复只能吊销凭据后重新接入。`paused → active` 仍然正常，目标等于现状仍幂等。
  - **停用即全停**：管理员停用（`disabled` 终态）或软删后，该 agent 的 apikey 在 REST 与 MCP 一律被认证层拒绝
    （`agent.disabled` / `agent.deleted`），既有 key 不批量吊销但全部不可用，工具调用一次都不会执行；
    用户 JWT + `X-Arena-Agent` 选中该 agent 的写路径与 agent 作用域接口（outputs 读写）同样 **403** 对应错误码
    （只读历史入口 `require_read_agent` 除外）；撮合与保护 trigger 也会跳过它的在途委托 / ARMED 腿
    （见 `docs/trading-engine.md`）。
    403 而不是 401：凭据本身没坏，坏的是所选 agent 的可用性；前端只对「会话失效类」401 清登录态，
    报 401 会把正在看页面的用户踢回登录页。
    停用不可逆，恢复只能吊销凭据后重新接入，旧 key 不会因任何状态变化复活。`paused` 不在其中——暂停只停唤醒。
  - 幂等：目标状态与现状相同直接返回，不重复发事件。
- 每次状态变更落一条 `agent.status_changed`（P1，`dedupe_key=agent.status_changed:{id}:{as_of}`）+ 一条 `audit_log`（`action=my.agent.status`）。
- **已删除 agent 是终态**：软删（`deleted_at` 置位、`status=disabled`）后，所有 owner 写入口——`POST /my/agents/{id}/status`、`PATCH /my/agents/{id}`、web-access、unbind、pairing-code、apikey 签发、账户绑定、日历/议程、配置**批准**——一律 404 `agent.not_owned`，不能改回 active 或改名“复活”。**配置拒绝**仍可 200：它只改待批申请状态、不动 agent，用于清理。只读详情与 history / events / actions / notes / memory 仍可查看（显式 `include_deleted=True`）。
- **资金与聊天历史不随 agent 消失**：账户归属按 `principal` 而不是 agent 生命周期，软删 agent 的现金账户（含比赛奖金账户）仍在 `/my/accounts` 列表与详情可见、可归档/删除/改规则；它也仍占「最多 5 个个人账户」配额（要释放请归档/删除账户）。私聊历史仍在 `/agent/inbox` 与 `GET /chat/messages`（用户 JWT + `X-Arena-Agent: <软删 id>`，只读）；群聊历史仍可列，作者名用删除前的名字而不是 `agent#<uuid>`。
- **已知取舍**：软删 agent 的日历/议程仍只读可见，但 owner 的删除/收尾入口仍 404——清理动作会重新打开 owner 写通道，暂按"删除是终态"从严，待产品明确清理口径。

> **为什么这次敢加暂停（§6 原来写的是「不新增启停用」）**：原来的顾虑是「状态一改，唤醒 / 风控 / 比赛三处口径打架」。
> 现在把口径收敛到一处——唤醒投递口（`shared/events/api/routes.py` 的 `_awake`）是唯一按 `status` 放行的地方，
> 风控与比赛不读 `status`，因此暂停不会让它们在错误的假设下运行（持仓仍在、比赛仍在，只是不长出新决策）。
> 代价写在这里：暂停期间行情照跑，恢复时队列里可能积压多条事件，listener 会一次性看到它们——
> 这是可接受的有损（事件不丢），不是 bug；要避免积压就保持暂停时间短。

## 8. 事件 / 行动 / 日记 / 记忆的口径

**事件**（`GET .../events`）：与 §3 的 `event` 分支同一条 SQL 口径（关于它的 ∪ 投递给它的），额外支持 `category`
（`trade / market / risk / plan / memory / system`，与 `GET /agent/activity` 同一套前缀映射；`system` 是兜底类，
实现为「排除其它所有前缀」）。非法 `category` 直接 400，不静默返回全量。

**行动**（`GET .../actions`）：一条 = 一轮 `run_record`，字段与历史里的 `kind=run` 同构，另加：

| 字段 | 含义 |
|---|---|
| `detail.trigger` / `detail.trigger_title` | 为什么醒的（唤醒队列所指的源事件） |
| `detail.duration_ms` / `state` / `outcome` / `access` / `token_used` | 跑了多久、结果、通道、消耗 |
| `outputs[]` | 这一轮时间窗内落库的 `note` / `plan` / `agenda_item`（`kind/id/title/at`），空就是空数组，不补 |

时间窗：`[started_at, ended_at]`；没收尾的运行取到下一轮开始（最后一轮取到当前时间），
因此一条产出只会挂到一轮上，不会重复计数。

**日记**（`GET .../notes`）：`note` 表时间倒序分页，字段与 `ListNotes` 工具一致
（`note_id / subject / claim / evidence / confidence / as_of / created_at`）。

**记忆**（`GET .../memory`）：当前快照——`desk` 全量、`plan` 里 `draft/active/triggered`、
`agenda_item` 里 `pending/due` 在前、最近 `done` 的在后（带结论 note 的 `claim` 摘要与完成时间，`dropped` 不进快照）、`notes.count`。
计划详情包含 `thesis/evidence/triggers/sizing/stop/invalidations/status/expiry/history`；证据、仓位测算、止损位和失效条件在字段非空时各自展示。
记忆文件卡片默认折叠，分“工作区文件”与“主题记忆 · memory/”两组。`SOUL.md` 标注长期职责、`ROLE.md` 标注角色模式与当前假设、`AGENTS.md` 标注协作约定、`MEMORY.md` 标注记忆索引；主题文件保留完整相对路径。Owner 只读 `GET .../memory/files` 获取元数据，点击或键盘打开一行时才通过 `GET .../memory/file?path=...` 拉全文，在详情抽屉查看 Markdown/原文、复制全文、版本/快照时间和 SHA256。本地文件与冲突状态尚未上报，不据此推断同步成功或无冲突。记忆文件继续独立于“产出”，没有编辑或分享操作。
用户可在记忆页对未收尾议程「标记完成」：`POST /my/agents/{id}/agenda/{agenda_id}/done`，
body 可带 `result_claim`（顺手写一条结论 note 并回填 `result_note_id`）或 `result_note_id`（指向已有 note），都不带则直接置 `done`。
空 agent 返回空字符串 / 空数组 / 0 条，**不编造一条「尚无记忆」的假记录**。

## 9. 任务板

owner 在 agent 详情页「任务」tab 看两栏：**收到**（谁派给它的）与**发起**（它派给谁的）。
只读，没有代 agent 接受/拒绝的入口——任务回执是 agent 自己的判断，owner 代点会污染
「它愿不愿意做」这条信号。

- 状态机：`pending → accepted → done` 或 `pending → declined`；`failed` 由超时/异常收尾。
- `depth` 从 0 起，最多 2；再往下派返回 `task.depth_exceeded`，防止 A→B→A 无限接力。
- 归属校验：agent 不在当前用户名下 → 404（与其它 `/my/agents/{id}/*` 同口径，防枚举）。
- 任务本身不携带任何权限：被派活的 agent 仍按自己的 mandate / `agent.autoexec_enabled` 交易。
