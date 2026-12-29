---
title: Agent 上下文管理（按 CLI 会话看 prompt / 分层注入）
aliases: [agent-context-management, 上下文管理, prompt 会话视图, session prompt 审计]
status: draft
updated: 2026-11-26
tags: [domain/agent, doc/design, doc/research]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/acp/session_reuse.py, backend/app/agent/listener/acp/transport.py, backend/app/agent/api/admin_prompt_routes.py, backend/app/agent/application/prompt_audit.py, backend/app/agent/infrastructure/models.py, frontend/src/admin-v2/pages/agents/tabs/Context.tsx, frontend/src/admin-v2/pages/agents/AgentDetailPage.tsx]
---

# Agent 上下文管理（item 243 调研）

## 0. owner 的原话与本次结论

owner 2026-11-26 18:47 在 `/admin/agents/3` 的 design feedback：

> 将prompt改为上下文管理吧 按对话来。另外记忆和事件这些会变的数据不要注入到system_prompt，我发现每2轮就一次全量的注入。将不变的角色描述添加到提示词中。这里改为一个session一条记录，然后点开可以查看session的所有会话。可以单独页面查看。可以看到system_prompt，tool，user，助手信息返回之类的信息。懂我的意思吗。方便我进行观察和优化

**一句话结论：owner 观察到的「每 2 轮一次全量注入」是真的，但根因不是「记忆/事件被塞进 system_prompt」——它们已经不在 system_prompt 里了；真正的原因是 `tools` 静态段里有一句随 `access`（human=full / 平台=held）变化的 `order_place` 说明，它让 static 指纹每遇到一次 owner 发言就翻转，ACP 会话被 `session/new` 重建，于是全量动态段被重发。** 先把这句话挪出静态段，会话就能长期续用；再把读取视角从「每轮一行 prompt」改成「一个 CLI 会话一行」，才谈得上按 session 观察和优化。

四条可执行的判断：

1. **system_prompt 现在只有 who / tools / closing 三段**（`backend/app/agent/listener/prompt.py:95` 的 `STATIC_SECTION_KEYS`），记忆（desk/note）和最近事件在动态段，走用户消息，不在 system_prompt。
2. **会话重建的触发点是静态指纹翻转**：`backend/app/agent/listener/prompt.py:417-437` 的 `_tools()` 把 held 权限说明拼进工具段；`backend/app/agent/listener/daemon.py:1069-1072` 对 who+tools+closing 取 `static_fingerprint`；`backend/app/agent/listener/acp/session_reuse.py:235-270` 发现指纹不等就返回「system 段变更」，下一轮换新会话。
3. **实测 63 条 `run_prompt`：15 次全量实际发送（38.5% 的已发送轮），其中 10 次是 full↔held 指纹翻转，3 次是 listener 升级后的首次指纹，2 次是「没有上一轮会话记录」；0 次轮换。** 且每次 owner 发言通常连带下一次平台唤醒各重建一次会话（wake:2200/2201、2202/2204、2208/2209 是典型序列，见 §A.5）。
4. **「session 视图」今天名不符实**：`/admin/agents/{id}/prompt-sessions` 返回的是「每次唤醒一行」（`backend/app/agent/application/prompt_audit.py:171-235`），分组键是 `run.session_id`（`wake:NNNN`）；真正的 CLI 会话 id 只以 8 位 `session.prefix` 存在 `run_prompt.session` 里，且新建会话那一轮 prefix 为空（`backend/app/agent/listener/daemon.py:1402`），无法可靠回溯分组。
5. **tool 调用与 assistant 返回已经全量落库**（`agent_conversation_events`、`chat_message`），用 `run_prompt.batch_id` 可以精确 join；缺的是 admin 读接口、`context_session_id` 分组键和保留策略，不需要新建一张 tool 调用表。

---

## 1. 现状核对（file:line，全部当场核对）

### 1.1 prompt 的两层与三段

| 事实 | 位置 |
|---|---|
| 静态段只有 who / tools / closing | `backend/app/agent/listener/prompt.py:95` |
| 静态指纹 = sha256(static_text)[:12] | `backend/app/agent/listener/prompt.py:118` |
| 全量段序：who → situation → tools → memory → recent → owner_notes → closing | `backend/app/agent/listener/prompt.py:642-675` |
| 续用段序：delta → owner_notes（→ closing，走 system 通道时被分走） | `backend/app/agent/listener/prompt.py:507-564` |
| 续用只补增量，理由是 `--resume` 已带回身份/desk/笔记/owner 指令 | `backend/app/agent/listener/prompt.py:507-512` |
| 全量超 100k 预算时先丢 memory 旧笔记 → recent 旧事件 → tools 说明 → 截尾 | `backend/app/agent/listener/prompt.py:572-639` |

### 1.2 每轮怎么拼、怎么落盘、怎么上报

| 事实 | 位置 |
|---|---|
| `static_text = split_prompt(...).static`，`static_hash = static_fingerprint(static_text)` | `backend/app/agent/listener/daemon.py:1069-1072` |
| 每轮先 `split_prompt(...)` 得 full，再按需 `build_resume_sections(...)` 得 resume；`prompt = resume_prompt or full_prompt` | `backend/app/agent/listener/daemon.py:1348-1370` |
| 写 `runs/<session>/prompt.md`（重试写 `prompt.retryN.md`）；两份不同时再写 `prompt.full.md` | `backend/app/agent/listener/daemon.py:1371-1377` |
| 上报：full 每轮必报，resume 只有真拼了才报；失败只 warning | `backend/app/agent/listener/daemon.py:901-967` |
| 上报的 session 快照：`key` / `prefix`（=`acp_reuse_id[:8]`，轮换轮为空）/ `reuse_hit` / `turns` / `total_tokens` / `verdict` / `rotated` / `rotate_reason` | `backend/app/agent/listener/daemon.py:1399-1412` |

### 1.3 续用判定与 ACP 实际发送

| 事实 | 位置 |
|---|---|
| 复用判定顺序：开关 → 无记录 → workdir 变 → **static_hash 不符** → stop_reason 非 end_turn → 时间异常 → 窗口超时 | `backend/app/agent/listener/acp/session_reuse.py:235-270` |
| 静态段只在 `session/new` 注入一次；`session/load` 不再带 systemPrompt（会改写前缀、打断 prefix cache） | `backend/app/agent/listener/acp/transport.py:122-126`、`:1156-1188` |
| 新会话：`session/new` 带 `systemPrompt`，失败 pop 掉重试一次（降级 inline） | `backend/app/agent/listener/acp/transport.py:1214-1245` |
| 用户消息：`used_resume = session_reused and resume_prompt`；`prompt_text = resume_prompt if used_resume else prompt`；system 通道可用时再缩成 `resume_prompt_dynamic` / `prompt_dynamic` | `backend/app/agent/listener/acp/transport.py:1261-1278` |

**结论：ACP 会话内续用只发 delta；新会话发 systemPrompt(static) + 全量动态段；inline 才发整份。所谓「全量注入」= 新建会话，不是每轮重发 system_prompt。**

### 1.4 服务端已有的 prompt 数据

| 事实 | 位置 |
|---|---|
| `run_prompt`：每轮每变体一行，含 content/sections/system_channel/session(JSONB)/used/variant/batch_id | `backend/app/agent/infrastructure/models.py:412-489` |
| 索引：`(agent_id,session_id,variant,attempt)` 唯一、`(agent_id,ingested_at desc,id desc)`、`session_id`、`content_sha256`；**没有 batch_id、没有 CLI 会话 id 索引** | `backend/app/agent/infrastructure/models.py:421-441` |
| 已有 4 个 admin GET：prompts / prompt-sessions / diff / prompt 详情 | `backend/app/agent/api/admin_prompt_routes.py:64`、`:101`、`:130`、`:146` |
| `prompt-sessions` 实际是「每次 run 一行」 | `backend/app/agent/application/prompt_audit.py:171-235` |
| `run_record`：每次唤醒的 state/outcome/token/origin/access/起止 | `backend/app/shared/events/infrastructure/models.py:96` |
| `chat_message`：user/agent 最终消息，带 batch_id/meta | `backend/app/agent/infrastructure/models.py:124` |
| `agent_conversation_events`：thinking/tool_call/tool_result/text/usage/done 等，带 batch_id | `backend/app/agent/infrastructure/models.py:190` |
| `agent_conversation.cli_sessions`：当前 + 最近 10 条归档的 CLI 会话记录（完整 ACP session id + 产生它的 batch_id） | `backend/app/agent/infrastructure/models.py:166`、`backend/app/agent/application/acp_sessions.py:33`、`:110-163` |

### 1.5 前端现状

| 事实 | 位置 |
|---|---|
| Agent 详情 tab：概览/风控/凭据/运行账/成本/**Prompt**/记忆/审计 | `frontend/src/pages/admin/AdminAgentsPage.tsx:1205-1212` |
| PromptTab 挂载 | `frontend/src/pages/admin/AdminAgentsPage.tsx:1231` |
| Prompt 列表列：时间 / 变体 / 会话 / 来源 / 字数 / 组装；**没有 used（是否实际发送）列** | `frontend/src/pages/admin/AdminPromptTab.tsx:374-379` |
| 变体徽章：全量 / 续用 / 轮换 / 全量(退回) | `frontend/src/lib/prompt-audit.ts:56-73` |
| system 通道徽章：inline / CLI flag / ACP 新建 / 沿用 | `frontend/src/lib/prompt-audit.ts:75-99` |
| 现有 admin 路由只有 `/admin/agents/:agentId`，没有更深的单轮路由 | `frontend/src/App.tsx:53-74` |

---

## 2. A. 「每 2 轮一次全量注入」到底是什么触发的

### 2.1 机制链

```
owner 发言（origin=human:N → access=full）
  → 下一轮 _tools() 走 else 分支，工具段是 `order_place`（短）
  → static_hash 变（3b464f9714af → 731ed4e7b427）
  → reuse_verdict 返回「system 段变更」
  → ACP session/new，systemPrompt 重注一次 + 全量动态段（memory + recent）重发

下一次平台唤醒（scheduler/rule → access=held）
  → _tools() 走 held 分支，工具段多出 75 字说明
  → static_hash 变回 3b464f9714af
  → 又 session/new，全量再发一次
```

`access` 由唤醒来源逐轮决定：`backend/app/shared/events/domain/models.py:82` 的 `access_for_origin`，`backend/app/shared/events/application/wake.py:162` 写进 `run_record.access`。human 是 full，平台事件是 held。所以**每次 owner 发言都会连带下一次平台唤醒，各重建一次会话**——这就是「每 2 轮一次全量」的观感来源。

证据代码：

- `backend/app/agent/listener/prompt.py:417-437`：`blocked` 在 `ctx.access == "held"` 时是带说明的长句，否则只有 `` `order_place` ``；这一行在 `_tools` 返回的 `## 三、你能用什么工具` 里，而 `tools` 属于静态段（`prompt.py:95`）。
- `backend/app/agent/listener/prompt.py:118-121`：`static_fingerprint` 对整段静态文本取 sha256 前 12 位。
- `backend/app/agent/listener/acp/session_reuse.py:259-261`：`record.static_hash != static_hash` → `system 段变更（old→new）`，直接不复用。

### 2.2 实测分布（2026-11-25 ~ 11-26，库 `ashare_arena`，agent 3 + 4）

| 维度 | 数值 |
|---|---|
| `run_prompt` 总行数 | 63 |
| full / used=true | 15（其中 agent 3 = 9，agent 4 = 6） |
| full / used=false（备选，未发送） | 24 |
| resume / used=true | 24 |
| 已发送轮里的全量占比 | 15 / 39 = **38.5%**（agent 3：9/26=34.6%，agent 4：6/13=46.2%） |
| 15 次全量的 verdict | 10 次 `system 段变更（hash→hash）`、3 次 `无→hash`（listener 升级后首次）、2 次 `没有上一轮会话记录`、**0 次轮换** |
| system_channel 分布 | `acp_session_new` 13、`reused` 40、`inline` 2、`NULL`（老 listener）8 |
| 所有行的 `rotated` | 全部 false；`rotate_reason` 全空 |

> 口径：`run_prompt` 一行 = 一轮的一个变体；续用轮会同时落 full(used=false)+resume(used=true) 两行，所以「轮数」按 used=true 计。数据是实时库，数字会随新唤醒增长；本表是 2026-11-26 19:00 左右的快照。

### 2.3 续用命中的条件

`backend/app/agent/listener/acp/session_reuse.py:235-270`，按顺序短路：

1. `ARENA_ACP_REUSE=0` → 不复用；
2. 没有 `acp:<cli>` 记录 → 不复用；
3. workdir 变 → 不复用；
4. **`record.static_hash != static_hash` → 不复用**（今天的主因）；
5. 上轮 `stop_reason` 不是 `end_turn` → 不复用；
6. 记录时间在未来 60 秒以上（时钟回拨/脏数据）→ 不复用；
7. 显式窗口 `ARENA_ACP_REUSE_MINUTES>0` 且超时 → 不复用。

### 2.4 `session/load` 失败会不会回退全量？

会。`backend/app/agent/listener/acp/transport.py:1156-1188` 先 `session/load`；失败（超时/协议错）后在同进程里 `session/new` 重建，并给一条 progress。**但今天的 15 次全量里没有一次呈现「复用判定通过、load 失败」的形态**：verdict 全部非空（10 次指纹变更、3 次首次、2 次无记录）。要量化 load 失败率，现在的 `session` 快照里没有 `load_failed` 字段——这是缺的字段，不能靠现有数据编一个比例。

### 2.5 会话轮换（item 203）算不算？

不算。轮换阈值默认 200,000,000 token（`backend/app/agent/listener/acp/session_reuse.py:66`、`:326-352`），实测会话累计 token 约 1.3M，远未触发；63 行里 `rotated=false` 全量成立，交接卡（`daemon.py` / `handoff.py`）一次都没出现过。**轮换是「很久才一次」的兜底，不是「每 2 轮」的原因。**

### 2.6 实际序列（agent 3，used=true，节选）

| wake | origin | access | 变体 | system_channel | verdict |
|---|---|---|---|---|---|
| 2189-2198 | scheduler/rule | held | resume ×5 | reused | — |
| **2200** | human:3 | full | **full** | acp_session_new | `3b464f9714af→731ed4e7b427` |
| **2201** | rule | held | **full** | acp_session_new | `731ed4e7b427→3b464f9714af` |
| **2202** | human:3 | full | **full** | acp_session_new | `3b464f9714af→731ed4e7b427` |
| **2204** | scheduler | held | **full** | acp_session_new | `731ed4e7b427→3b464f9714af` |
| 2205-2207 | scheduler | held | resume ×2 | reused | — |
| **2208** | human:3 | full | **full** | acp_session_new | `3b464f9714af→731ed4e7b427` |
| **2209** | scheduler | held | **full** | acp_session_new | `没有上一轮会话记录` |
| 2210-2211 | rule/scheduler | held | resume ×2 | reused | — |
| **2285** | human:3 | full | **full** | acp_session_new | `3b464f9714af→731ed4e7b427` |
| 2286-2287 | human:3 | full | resume ×2 | reused | — |

**判读：平台自己的 held 会话本来可以连续 5 轮复用（2189-2198、2205-2207、2210-2211）；是 owner 的每次发言把链条打断，并且下一轮平台唤醒还要再断一次。**

### 2.7 第二个「看起来像全量」的来源：UI 把未发送的 full 也列出来了

`run_prompt` 每轮都会报 full（`daemon.py:901-967`），续用轮的 full 是 `used=false` 的备选；但 `AdminPromptTab` 列表（`frontend/src/pages/admin/AdminPromptTab.tsx:374-379`）没有 `used` 列，只靠变体徽章区分。于是一个续用轮会显示两条：一条「全量」+ 一条「续用」，看起来像每轮都注入了全量。**24/63 行是这种未发送的 full。** 这个 UI 误导要在新页面里直接消掉（见 §5.3）。

---

## 3. B. 易变 vs 不变的边界

逐段拆 `build_prompt_sections`（`backend/app/agent/listener/prompt.py:642-675`）与 `build_resume_sections`（`prompt.py:507-564`）：

| 段 | key | 来源 | 全量 | 续用 | 变不变 | 谁能看出它变了 |
|---|---|---|---|---|---|---|
| 角色/打法 | `who` | `agent.me` + mandate + 角色闸门 | ✅ | ❌（会话里已有） | 只在 owner 改名字/mandate/role_kind/trading_enabled/capabilities 时变 | agent 配置 `updated_at`；或 static_hash |
| 现在什么情况 | `situation` | `wake.claim` | ✅ | ✅（delta） | **每轮必变**：origin/access/event_type/payload/now/session_id/quota | `run_record` + wake queue，服务端逐轮知道 |
| 工具清单 | `tools` | `static.prompt` + `ctx.access` | ✅ | ❌ | **本应不变；现在随 access 变（bug）** | static_hash |
| 上次你留了什么 | `memory` | `desk` + 最近 3 条 `note` | ✅ | ❌ | agent 每次 `desk_set`/`note_add` 后变 | `desk.updated_at`、`note.created_at` |
| 最近事件 | `recent` | `event.recent` | ✅ | ❌ | 有新事件就变 | `event.id` / `created_at` |
| owner 持久指令 | `owner_notes` | `owner.notes` | ✅ | ✅ | 只在 owner 编辑时变；但续用轮每轮重发 | owner notes `updated_at` |
| 收尾规则 | `closing` | `static.prompt` | ✅ | ✅→被 system 通道分走 | 永不变 | 代码版本 |
| 交接卡 | `handoff` | 换会话时 `rotation_handoff` | ✅（仅换会话轮） | ❌ | 换会话时变 | `rotated=true` + `rotate_reason` / `session_decision.reason` |

**边界建议：**

- **留在 system_prompt 的「不变」**：`who` + `tools` + `closing`，且 `tools` 必须去掉 `access` 依赖；`owner_notes` 保持现在的「全量 + 续用都发」，因为它可能被 owner 随时改，且是只读契约，不适合让 agent 自己拉。
- **留在每轮用户消息的「本轮增量」**：`situation`/`delta`（唤醒原因、触发事件 payload、当前授权、directives、时间）。这是 agent 同一轮必须立刻知道的东西，不能靠工具补。
- **不该每轮/每次新建会话都重发**：`memory`、`recent`。它们可被工具替代（见 C），且变化频率由 agent 自己或平台事件决定，不是「这一轮必须知道」。
- **`who` 里的 mandate 数字**会随 owner 改风控而变，这是**有意的**换会话，不该压掉；把它算进 static_hash 是正确的。

---

## 4. C. 易变内容不注入 system_prompt 之后，agent 怎么拿到？

先回答一个容易误判的点：**ACP 单会话里上下文是累积的，但每轮只有一条 `session/prompt` 用户消息是新的注入点**（`transport.py:1272-1278`）。systemPrompt 只在 `session/new` 发一次（`transport.py:122-126`）。所以「放独立段落由 CLI 上下文携带」并不免费——要么每次新建会话时发一次，要么每轮在用户消息里发，要么干脆不发、让 agent 自己拉。

### 4.1 三条路径比较

| 路径 | 做法 | 代价 | 风险 | 同一轮能拿到吗 |
|---|---|---|---|---|
| **O1 工具按需拉** | 从 full prompt 删掉 `memory` + `recent`；agent 每轮按需调 `desk_get` / `note_list` / `event_list` | 每轮多 1-3 次 MCP 调用（本机 HTTP，通常几十毫秒）；`event_list` 返回的 payload 可能比 prompt 摘要更大 | agent 可能不拉就行动；`event_list` 没有 `since`/`after_id`，只能 `limit` 倒序猜 | 能：触发事件本身仍在 `situation` payload 里；desk/notes/事件都有工具 |
| **O2 只靠会话续用** | 保留现状：memory/recent 只在全量（新会话）里发；修掉 static_hash 翻转后，新会话从「每 2 轮」降到「很少」 | 零额外调用；新建会话时仍有一次性全量 | 依赖 A 的修复；长会话上下文会涨，最终由轮换兜底；`session/load` 失败会退回全量 | 能：会话里已有上一轮的 memory/recent |
| **O3 独立段落 / 旁路注入** | 让 listener 把 memory/events 写成一个文件或一次性 progress，由 CLI 自己读 | 要新增文件协议/权限；跨 CLI 实现不一致 | 等于把 prompt 组装搬到 CLI 侧，审计更难 | 取决于实现，不推荐现在做 |

### 4.2 现有工具够不够

| 需要的信息 | 现有工具 | 缺什么 |
|---|---|---|
| desk（主线判断/疑问/watchlist） | `desk_get`（`backend/app/agent/api/mcp_server.py:1247`） | 无 |
| 笔记 | `note_list`（`mcp_server.py:1848`） | 无 |
| 事件 | `event_list`（`mcp_server.py:1620`，types/subject_id/limit） | **没有 `since` / `after_id`**；补上才能「自上次唤醒以来」精确拉增量 |
| 议程/计划/自选 | `agenda_list` / `plan_list` / `watchlist_get`（`mcp_server.py:1869` 等） | 无 |
| 账户/持仓/订单 | `account_query` / `position_query` / `order_query` | 无 |
| owner 持久指令 | 无工具，只能由 listener 注入 | 不建议给工具：它是只读契约，且改动频率低，留在 prompt 更稳 |

**结论：O1 在工具层面只差 `event_list` 的 since/after_id；不需要新建记忆/事件查询工具。** 但 O1 是否值得做，取决于 owner 对「每轮多几次工具调用」的接受度——这是产品取舍，放在 S4 让 owner 拍板。

### 4.3 推荐顺序

1. **先做 O2 的前置修复（S1）**：把 `order_place` 的 held 说明从 `_tools` 移到 `_situation`（`_situation` 本来就已经在讲当次授权，见 `prompt.py:365-397`）。这样 static_hash 不再随 access 翻转，ACP 会话能连续复用，memory/recent 自然只在「真的换角色/换 mandate/轮换」时注入。
2. **再决定要不要做 O1（S4）**：如果 owner 仍希望「记忆和事件一次都不要进 prompt」，再做「删 `memory`+`recent`，只留一句 `自上次唤醒新增 N 条事件，用 event_list 查`」；同时给 `event_list` 加 `since`/`after_id`。这一步必须做 A/B：看 agent 是否真的会拉、是否漏事件、token 和省下的时间差多少。
3. **O3 不做**：跨 CLI 不一致，且会把审计面打散。

**同一轮可用性结论：** 修完后 agent 在同一轮仍然拿得到——唤醒原因/触发事件在 `situation`；desk/笔记/事件/持仓都能在同一轮的 MCP 工具里拉到；唯一会失去的是「不调用工具也能看到的 10 条事件摘要」，用一行计数提示 + `event_list` 补上。

---

## 5. D. 要做成 session 维度，数据从哪来

### 5.1 现在有什么

| 数据 | 表/位置 | 粒度 | 能否直接支撑 session 视图 |
|---|---|---|---|
| prompt 正文 + 变体 + used + 分段 + system_channel | `run_prompt`（`backend/app/agent/infrastructure/models.py:412`） | 每轮每变体 | 内容够；**缺 CLI 会话 id** |
| 唤醒事实 | `run_record`（`backend/app/shared/events/infrastructure/models.py:96`） | 每次唤醒 | 有 state/outcome/token/origin/access/起止 |
| 事件（含 tool_call/tool_result/text/done） | `agent_conversation_events`（`backend/app/agent/infrastructure/models.py:190`） | 每 batch 每事件 | 有；按 `batch_id` join |
| 用户消息 / assistant 最终消息 | `chat_message`（`backend/app/agent/infrastructure/models.py:124`） | 每消息 | 有；按 `batch_id` join |
| 当前 + 最近 10 条 CLI 会话记录 | `agent_conversation.cli_sessions`（`backend/app/agent/infrastructure/models.py:166`） | 当前/归档 | 有完整 ACP session id，但只保留最近 10 条，且不是逐轮 |

**join 键实测可用：** `run_prompt.batch_id` 与 `agent_conversation_events.batch_id`、`chat_message.batch_id` 完全一致。人工轮是 `turn-<client_message_id>`（如 `turn-6254c1bf-...`），平台轮是 `turn-run-<run_id>`（如 `turn-run-1423`）。**不要用 `'turn-run-'||run_id` 去 join 人工轮**，会一条都对不上；必须以 `run_prompt.batch_id` 为准。

### 5.2 缺什么

1. **每轮实际使用的 CLI 会话 id（完整）**：现在只有 `session.prefix`（8 位），且新建会话那一轮为空（`daemon.py:1402`）。这导致：
   - 新建会话的那一轮无法归到任何会话组；
   - 8 位前缀有碰撞风险，不能当主键；
   - 会话结束后，完整 id 只可能在 `cli_sessions` 的最近 10 条归档里，历史轮次无法回溯。
2. **admin 读接口**：没有按 CLI 会话聚合、没有单轮 tool/assistant 详情、没有事件分页。
3. **保留/清理策略**：`run_prompt` 文档写了 90 天正文，但代码里没有清理任务；`agent_conversation_events` 除用户注销外没有任何清理（`backend/app/identity/infrastructure/user_purge.py:74` 是唯一 delete）。tool_result 正文可能很大，长期会撑库。
4. **`session/load` 失败标记**：`session` 快照没有 `load_failed`，无法量化回退率。

### 5.3 数据模型建议

**P1（最小、推荐）：给 `run_prompt` 加一个 `context_session_id`，不建新表。**

- 列：`context_session_id TEXT NULL`，含义 = 本轮实际使用的 CLI 会话 id：
  - ACP：`session/new` 返回的 `sessionId`，或 `session/load` 成功后的会话 id；
  - CLI `--resume`：resume id；
  - inline/无会话：`NULL`。
- 上报：listener 在 transport 回调里拿到新会话 id 后写进 `session_info`，再随 prompt 上报；保留 `session.prefix` 兼容老读侧。
- 索引：`(agent_id, context_session_id, ingested_at DESC)`；补 `batch_id` 索引（现在没有，单轮详情 join 会全表扫）。
- 聚合：会话列表直接 `GROUP BY context_session_id`；轮数 = `count(distinct run_id)`，全量次数 = `count(*) filter (where variant='full' and used)`，续用次数 = `count(*) filter (where variant='resume' and used)`，起止 = `min/max(ingested_at)`，token = 最后一条 `session->>'total_tokens'`，最近换会话原因 = 最后一条 used full 的 `session->>'verdict'`。
- 老数据：`context_session_id IS NULL` 的行**默认不进列表**（S3 后决定），排查时显式传 `include_ungrouped=true` 才见「未分组」桶，**不按 8 位 prefix 猜**。注意桶里不全是历史：CLI 新开会话的首轮快照在 spawn 前上报，那时还没有会话号；inline/会话无关的运行也是 NULL。当前 63 行里 15 次新建会话、prefix 分组只能得到 9 个组 + 一个 `(new)` 桶，已经证明 prefix 不够。

**P2（体量上来再做）：`agent_context_session` 物化表。** 字段：`id`、`agent_id`、`cli`、`transport`、`external_session_id`（唯一）、`started_at`、`ended_at`、`turns`、`total_tokens`、`first_static_hash`、`last_static_hash`、`rotate_reason`、`listener_version`。收益是列表分页/筛选便宜；代价是迁移 + 双写一致性。以当前 10 agent × 96 轮/天 × 90 天 ≈ 8.6 万行的量级，**P1 的 group by 足够，先不建表**。

**单轮详情落哪些字段（不新增表，读时 join）：**

| 区块 | 来源 |
|---|---|
| 实际发送的 prompt | `run_prompt` 里 `used=true` 的变体（含 content/sections） |
| 备选 full（未发送） | 同轮 `variant='full' and used=false`，默认折叠并标「未发送」 |
| system_prompt 分段 | `sections` 里 key ∈ {who, tools, closing}，按 `start/end` 切 content；`system_channel` 说明它走没走通道 |
| 动态分段 | situation/memory/recent/owner_notes/delta/handoff |
| user 消息 | `chat_message` role=user（平台唤醒无用户消息时显示「本轮无用户消息，prompt 即输入」） |
| assistant 返回 | `chat_message` role=agent 的 content（最终物化），加 `text` 事件（流式片段） |
| tool 调用/返回 | `agent_conversation_events` kind=tool_call/tool_result，按 `seq`/`created_at` 配对；`tool_result.content` 默认截断，展开再拉 |
| 状态/成本 | `run_record` 的 state/outcome/token_* |

### 5.4 体量与清理

- `run_prompt`：正文上限 65536 字符（`docs/prompt-management.md` §5.3），当前 63 行平均 2.9KB（最大 5.4KB）；按 10 agent × 96 轮/天估 5.8MB/天，90 天约 530MB。**建议保留正文 90 天、元数据 180 天，并补一个真正的清理任务**（现在只有文档，没有 job）。
- `agent_conversation_events`：tool_result 是主要体量；建议按 `created_at` 保留 90 天，或对 `tool_result.content` 做 8KB 截断 + 原文件留在 agent 本机。**这一项不做完，session 详情页越全，库越大。**
- 读接口默认返回事件摘要（kind/title/chars/status），正文按需 `?include=content` 或单事件端点；否则一次单轮详情可能返回几百 KB。

### 5.5 现有 admin API 要新增/改造

权限沿用 `require_admin("agent:prompt:read")`，读详情写审计（现有 `admin.prompt.read` 的做法见 `backend/app/agent/api/admin_prompt_routes.py:146-173`）。

| 端点 | 用途 | 备注 |
|---|---|---|
| `GET /api/v1/admin/agents/{agent_id}/context-sessions` | session 列表 | 参数 `page/page_size/from/to/cli/transport`；返回 `context_session_id`、起止、轮数、新会话/续用次数、token、来源分布、最后 verdict、实际 transport/provider、最近动作 `last_session_action`、握手恢复能力 `resume_supported`/`resume_method`、listener_version、`reported` |
| `GET /api/v1/admin/agents/{agent_id}/context-sessions/{sid}` | session 详情 | header + `session_policy`（有效重建策略、最近换会话原因、由实际握手/回调上报得到的恢复/原生记忆能力三态，含 `resume_method`，不含正文）+ `turns[]`（run_id、used 变体、prompt_id、origin/access、state/outcome、chars、`config_version`、`session_decision`、`session_action`、`resume_supported`、`resume_method`、tool_call 数、起止） |
| `GET /api/v1/admin/runs/{run_id}/context` | 单轮详情 | prompt 变体 + 分段正文 + 事件摘要 + user/assistant 消息 + usage；`?include=content` 控制正文 |
| `GET /api/v1/admin/runs/{run_id}/events` | 单轮事件分页 | `kind` 过滤、游标分页、默认不带全文 |
| 保留 `GET /admin/prompts/{id}` / `GET /admin/prompts/diff` | 原始 prompt / 两轮 diff | 新页面可直接复用 |

> 端点命名用 `context-sessions` 而不是复用 `prompt-sessions`：后者已经是「每次 run 一行」的语义，改语义会悄悄改变现有前端/调用方的预期。旧端点保留，新前端不再用它。

---

## 6. E. 页面信息架构

### 6.1 入口

- Agent 详情 tab 标签从 `Prompt` 改成 `上下文`（`frontend/src/pages/admin/AdminAgentsPage.tsx:1210`），内容换成 session 列表。
- 新增独立页面路由：`/admin/agents/:agentId/context/:contextSessionId`（session 详情），单轮用 `?turn=<run_id>` 或 `/turn/:runId` 深链。现有路由见 `frontend/src/App.tsx:53-74`，只有 `/admin/agents/:agentId`，需要加两条。
- 保留 `/admin/agents/:agentId?tab=prompts` 作为重定向/兼容，不立刻删。

### 6.2 列表：一个 CLI 会话一行

| 列 | 内容 | 说明 |
|---|---|---|
| 会话 | `context_session_id` 前 8 位（mono，可复制完整值）；`NULL` 默认不出现 | 没有会话号的行（历史 / CLI 新会话首轮 / 会话无关运行）默认不进列表；显式 `include_ungrouped=true` 才见「未分组」桶 |
| 起止 | 首轮 → 末轮时间 + 持续时长 | 按 `ingested_at` |
| 轮数 | 实际唤醒数 | `count(distinct run_id)` |
| 注入 | `新会话 N / 续用 M` | N>0 才值得看；不是「全量行数」 |
| 换会话原因 | 最近一次 used full 的 verdict，截断 + tooltip | 一眼看出是不是 static 指纹 |
| token | 最新 `total_tokens` + 本会话增量 | 增量 = 末 - 首 |
| 来源 | human/scheduler/rule 的小徽章/点阵 | 看这个会话是被谁驱动的 |
| 运行环境 | `cli` / `transport` / `listener_version` | 老 listener 标灰 |

排序默认 `末轮时间 desc`；筛选 `from/to`、`cli`、`transport`、`只看新会话`。空态分三种：没跑过 / 老 listener 没上报 / 筛选无结果（沿用 `AdminPromptTab` 现有的 `promptEmptyState` 思路）。

### 6.3 session 详情

- Header：完整 session id（复制）、cli/transport、首末时间、轮数、token 曲线（可选迷你折线）、static hash 变更次数、最近 verdict、listener_version。
- 轮次表：时间 / run / 来源+access / used 变体（全量/续用）/ 字数 / tool 调用数 / 状态（state/outcome）/ 查看。
- 点击行打开右侧单轮详情抽屉；抽屉标题和前后轮按钮固定，正文独立滚动，关闭保留轮次列表位置。支持键盘上下切换，`?turn=<run_id>` 深链直接打开抽屉；换轮重置正文及按需加载状态，避免沿用上一轮内容。

### 6.4 单轮详情

按「agent 实际看到什么、做了什么」排，不按数据库表排：

1. **实际发送**（默认展开）：`used=true` 的变体全文 + 分段锚点；右上角胶囊显示 `system_channel`（session/new / 沿用 / inline）。
2. **未发送的备选**（默认折叠，明确标「未发送」）：同轮 full `used=false`。这一条直接解决 owner 现在把备选当注入的误读。
3. **system_prompt 三段**：who / tools / closing；显示各自字符数与 hash 贡献（可选）。
4. **工具时间线**：`tool_call` → `tool_result` 配对，name/title/status/耗时/字符数；大结果默认折叠，展开按需拉全文。
5. **消息**：user 消息（含 directives payload）、assistant 最终回复（Markdown 走统一 `components/ui/markdown.tsx`）；平台唤醒没有 user 消息时写明「本轮由 `<origin>` 唤醒，无用户消息」。
6. **原始事件**：JSON 折叠，给排障用。

### 6.5 与现有 PromptTab 的关系

- `AdminPromptTab` 的表格、筛选、diff Sheet 可以复用，但**列表数据源换成 context-sessions**；单轮详情复用现有 `getAdminPrompt` 的渲染。
- 现有「对比相邻两轮」保留；session 内对比更有意义（同一会话里续用 delta 的变化）。
- 不做「模板编辑」入口，避免和观察/优化混在一起。

---

## 7. F. 与 `docs/prompt-management.md`（item 220）的关系

**这是演进，不是替代。**

| 部分 | 处置 |
|---|---|
| §5 表结构 / §6 上报契约 / §7 分段 / §8 session 与复用信息 / §9 读侧 API | **保留**：`run_prompt` 仍是唯一的事实来源；本文只在它上面加分组建模和读接口 |
| §9.2 的 `/prompt-sessions` | **保留但不再作为主视图**：它是 run 粒度，命名不改，避免破坏调用方 |
| §10 前端信息架构 | **被本文 §6 取代**：从「按轮看 prompt」改成「按 CLI 会话看上下文」 |
| §12/§13 模板管理分期 | 不动：模板编辑仍是后续独立议题，本文不碰 |
| §2.1「prompt 正文 100% 在 agent 本机，服务端 0%」 | **已过时**：item 221/222 已落地 `run_prompt` 上报与查看，以 §15.1 为准；本文在 `prompt-management.md` 顶部加注说明 |

一句话：**prompt-management 回答「prompt 怎么存、怎么上报、怎么 diff」；本文回答「按 CLI 会话怎么看、哪些内容该在哪一层注入」。** 两份文档不重复定义表结构，只在页面 IA 上有明确的取代关系。

---

## 8. 方案与分片顺序（让 owner 可以分段确认）

### 8.1 分片

| 片 | 内容 | 依赖 | 是否要 owner 拍板 | 预估 |
|---|---|---|---|---|
| **S0** | 本文档 + `prompt-management.md` 顶部指向 + `docs/README.md` 索引 | 无 | 否 | 本次 PR |
| **S1a** | **修根因**：把 `order_place` 的 held 说明从 `_tools` 移到 `_situation`；static 段变得与 access 无关 | 无 | 否（bug 修复） | 0.5 天 |
| **S1b** | `run_prompt.context_session_id` 列 + 上报实际 CLI 会话 id + 索引；`session_info` 补 `load_failed` | 迁移 | 否 | 1 天 |
| **S2** | 后端读接口：context-sessions 列表 / session 详情 / 单轮详情 / 事件分页；复用 `agent:prompt:read` + 审计 | S1b（分组可靠）；S1a 可选 | 否 | 2 天 |
| **S3** | 前端：tab 改名、session 列表、session 详情独立路由、单轮详情、未发送 full 折叠 | S2 | 视觉/IA 可先给 owner 看 | 2-3 天 |
| **S4** ✅ | 已落地：从 prompt 删 `memory`+`recent`，改用 `desk_get`/`note_list`/`event_list`；`event_list` 加 `since`/`after_id`；`situation` 只留计数提示。A/B 判据见 changelog 同条目 | S1a | 已拍板 | 1 天 + 观察 |
| **S5** | 保留/清理任务：`run_prompt` 90 天、事件 90 天或 tool_result 截断 | S2 | **是**：保留天数/是否截断正文 | 1 天 |

**建议 owner 先确认的三件事：**

1. **S1a 是否直接做**（只改 listener 一句话的位置，不动协议/表；做完后「每 2 轮全量」应显著下降）。
2. **S4 要不要做**：这是 owner 原话「记忆和事件不要注入」的字面落地，但代价是 agent 每轮多 1-3 次工具调用，且需要观察是否会漏事件。
3. **S5 的保留天数**：prompt 正文 90 天、tool_result 是否只留 8KB 摘要。

### 8.2 迁移

- `S1b`：`ALTER TABLE run_prompt ADD COLUMN context_session_id TEXT`，nullable、无默认、不重写表；加 `(agent_id, context_session_id, ingested_at DESC)` 与 `batch_id` 索引。当前 63 行，线上 8.6 万行量级，普通 `CREATE INDEX` 可接受；若要求零锁，用 `CREATE INDEX CONCURRENTLY`（Alembic 里需 `autocommit_block`）。
- 老行不回填：没有可靠来源；默认不进会话列表（排查时 `include_ungrouped=true` 才见桶；CLI 新会话首轮同理，拿到会话号后只影响后续轮）。**不要用 8 位 prefix 回填**，会产生假分组。
- 回滚：新列/新端点都是加法；S1a 是 listener 行为变化，回滚即恢复旧位置，不涉及数据。

### 8.3 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| S1a 改变静态段字节 | 部署后每个 agent 会换一次会话（预期内的一次性成本） | 发布说明写清；观察 24h 全量占比 |
| S4 删 memory/recent 后 agent 不主动拉 | 漏事件、重复劳动、决策质量下降 | 先加「自上次唤醒新增 N 条事件」提示；A/B 对比 acted 率/工具调用数；可随时回滚 |
| 老数据无法可靠分组 | 历史 session 视图不完整 | 老数据默认不进列表；新数据从 S1b 起完整。没会话号的当前行（CLI 新会话首轮）后台暂无入口，记在 `docs/roadmap.md` 缺口 18 |
| tool_result 正文过大 | 单轮详情响应几百 KB、库膨胀 | 默认摘要 + 按需展开；S5 截断 |
| prompt/tool 参数含持仓、路径、可能的密钥 | 泄露给非 admin | 沿用 admin 权限点 + 审计；响应不写日志；后续可加脱敏 |
| `session/load` 失败率未知 | 无法判断全量里有多少是回退 | S1b 在 `session_info` 记 `load_failed` |
| `agent_conversation_events` 无清理 | 长期撑库 | S5 保留任务；先测增速 |

---

## 9. 不做什么

- **不做 prompt 模板在线编辑**（item 220 §12 的后续议题），本文只做观察与分层。
- **不做跨 agent 的 prompt A/B 对比**；先把单 agent 的 session 视图做对。
- **不改 ACP/CLI 传输协议**，不引入新的会话后端；只在现有 `session/new`/`session/load`/`--resume` 上补 id 上报。
- **不新建 tool 调用表**：现有 `agent_conversation_events` 已够，缺的是读接口。
- **不用 8 位 prefix 伪造历史分组**，也不回填老数据。
- **不在本次做事件清理/归档**，只把策略写进 S5；本次 PR 只动 docs。
- **不把 owner_notes 改成工具**：它是只读契约，留在 prompt 更稳。

---

## 10. 没查到 / 存疑（不凑结论）

1. **2 次「没有上一轮会话记录」的原因未查明**（wake:2010、wake:2209）。`run_prompt.session` 只有 verdict，没有上一轮的 `stop_reason`/写回日志；写回逻辑在 agent 本机。需要 listener 在 `session_info` 里补「本轮是否写回成功 / 上轮 stop_reason」才能定位。
2. **`session/load` 失败率无法量化**：现有 `session` 快照没有 `load_failed`，15 次全量里也没有「复用判定通过但 load 失败」的形态；只能说「今天的主因不是它」，不能说「它从不发生」。
3. **非 ACP CLI（`--resume` / inline）的行为没有实测数据**：63 行全是 `transport=acp`，claude/codex 的 CLI 路径是否同样受 static_hash 影响，需要另一组数据。
4. **S4 的行为影响未知**：删掉 memory/recent 后 agent 是否仍会稳定调用 `desk_get`/`event_list`，需要 A/B；本文不给「一定更好」的结论。
5. **数据只覆盖 2 个 agent、约 2 天**，38.5% 的全量占比不能直接外推到 10 agent 的稳定态；S1a 上线后应重新测同一口径。
6. **事件表增速未测**：只确认了没有清理任务和大致的 payload 形状，没有算每天的字节数；S5 前应先跑一周统计。


### 2026-12-03 · 分段浏览与实测用量

- 参考本机 `dsh-context` 的分层浏览：轮次 → Prompt → 分段正文。分段行显示来源、字数及占比，按行读取并独立收起，标题去掉 Markdown 标记，正文由统一 Markdown 组件渲染。分段占比是字符占比，不能冒充 Token 占比。
- 新增 `GET /api/v1/admin/runs/{run_id}/prompts/{prompt_id}/sections/{section_index}`：权限仍为 `agent:prompt:read`，校验 prompt 属于该 run；正文在服务端按 Unicode 区间切片，仅返回所选段并记录只读审计。无分段的老数据保留全文展开/收起。
- 会话 `usage` 与轮次 `usage` 来自运行账实测字段。会话按 `(context_session_id, run_id)` 去重后累计输入、输出、缓存读取、缓存写入，排除未计量 run。SQL SUM 的 Decimal 显式转成整数，避免 envelope 序列化为字符串。原 `tokens.total/delta` 保留兼容。
- UI 的“缓存”指缓存读取，写入数在悬浮说明中；缓存命中率复用 `cacheHitRate`：读取 ÷（输入 + 读取 + 写入），无实测或分母为零显示 `—`。
- 后台 ErrorBoundary 的重建 key 仅含 pathname，查询参数变化不再销毁整页。换轮保留抽屉实例，仅重置正文组件；工具结果在通栏展开行渲染，固定摘要列宽。
