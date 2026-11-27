---
title: 276 调研 —— agent 功能「闭环」现状与缺口（记忆/议程/任务/产出）
aliases: [agent-loop-audit, 276]
status: draft
updated: 2026-11-27
tags: [agent, agenda, plan, memory, task, output, audit]
code_anchor: backend/app/agent/application/feed.py
---

# 276 调研：agent 功能「闭环」现状与缺口

> 只读调研，未改代码、未提交。证据来自主 checkout 真库（`postgresql+asyncpg://ashare_arena_app@127.0.0.1:5432/ashare_arena`，WSL PG16）与源码，行号以本次 HEAD `838d755` 为准。
> ⚠️ 行号是 276 快照；item 278 已改 `list_agenda`（done 倒排 + `count_agenda`）、`CLOSING_RULES`（agenda_done / output_write 两条）、`GetAgentMemory`（`agenda_totals`），按符号名 grep 而不是按行号定位。
> owner 在 `/me/agents/3` 的反馈：计划/议程没闭环、收尾数量几天不变、计划在记忆和事件里都有、惦记的事没回执、脏数据、多 agent 派发没测通、产出没闭环。

---

## A. 记忆 / 计划 / 议程闭环（最重要）

### A1 议程闭环：status 谁改、result 谁回填、为什么数量不变

**现状**
- 状态机：`pending → due → done`（或 `dropped`）。`due` 由 `AgendaDispatcher.execute` 在到点扫描时置位（`backend/app/agent/application/wake.py`，投 `agent.agenda_due` 后 `update_agenda(status=DUE)`）；**dispatcher 只到 `due`，从不动 `done`**（wake-muted 分支除外，那是直接置 done 不投事件）。
- `due → done` 只有一条业务入口 `CloseAgenda`（`backend/app/agent/application/workspace.py`），两个调用点：
  - agent 侧 MCP `agenda_done`（`backend/app/agent/api/mcp_server.py:1678`）→ `POST /api/v1/agenda/{id}/done`（`backend/app/agent/api/routes.py:419-427`），入参 `result_note_id`。
  - owner 侧 `POST /my/agents/{id}/agenda/{id}/done`（`backend/app/identity/api/user_routes.py:465`），入参 `result_claim`：现写一条 `note` 再 `CloseAgenda` 回填 `result_note_id`，已 done 幂等不重写。
- `result_claim` / `completed_at`：`agenda_item` 表**没有 `done_at/completed_at` 列**；`GetAgentMemory` 用结论 `note.created_at` 冒充 `completed_at`（`backend/app/agent/application/feed.py:212-235`），无结论则为 `None`。
- listener 轮末**没有自动回填**：`CLOSING_RULES`（`backend/app/agent/listener/prompt.py:64-81`）只要求 `wake_done(acted/noop/blocked)`；`wake_done` 只关 `run_record` 会话，**不碰 agenda**。agent 必须自己显式调 `agenda_done`。

**★「收尾的事数量几天不变」的根因 = 后端分页 bug（不是缓存、不是不触发）**
- `SqlAgentRepository.list_agenda`（`backend/app/agent/infrastructure/sql_repository.py:314-330`）是 `where(agent_id).order_by(AgendaRow.due_at).limit(limit)`——**只按 due_at 升序 + limit**，没有 offset、没有倒排、没有独立 count。
- `GetAgentMemory`（`backend/app/agent/application/feed.py:166`，`MEMORY_AGENDA_LIMIT=10` 在 :40）对 `DONE` 取 10 条（:197 的 `list_agenda(status=DONE, limit=10)`），前端「已收尾」计数 = `closedAgenda.length`（`frontend/src/components/agents/agent-feed.tsx:615`）。
- 实测 agent 3：`status=done ORDER BY due_at LIMIT 10` 取出的是 **id 2/4/14/11/3/19/7/13/10/15（due 11-20~11-23 最老的 10 条）**；due_at 更新的 done（id 85 due 12-20、129/130 due 11-28、122 due 11-27）**永远取不到**。→ 计数恒定 10、内容冻结，新收尾的进不来。这是「几天没变化」的直接原因。

**缺口**：后端分页语义错（done 应按收尾时间倒排且带总数），前端拿 `length` 当总数。

**改法（片）**
- **A1-1（1 行级，最高优）**：`list_agenda` 对 done 改按 `created_at`（或结论 note 时间）倒排 + 提供 `total`；`GetAgentMemory` 的 done 段用后端 total 计数，前端「已收尾」显示 total 而非 `length`。依赖：无。
- **A1-2**：`CLOSING_RULES` 增一条「本轮若有 `due` 议程被处理，先 `agenda_done` 再收尾」；或 `wake_done` 返回「未关议程 N 条」提示。依赖 A1-1（否则关了也看不到）。

### A2 计划闭环链条：证据 → 计划 → 执行结果

**现状**
- 字段齐全：`plan` 表有 `thesis/evidence/triggers/sizing/stop/invalidations/status`；`agenda_item` 有 `question/result_note_id/status`；`note` 有 `claim/evidence`。
- 状态机支持 `draft→active→triggered→executed`（`backend/app/agent/domain/models.py` PLAN_TRANSITIONS），但实测 agent 3 的 12 条计划：**draft=1、invalidated=7、expired=4，没有一条 active/triggered/executed**——「执行结果」从没回填到 plan。
- 前端 plan 详情（`frontend/src/components/agents/agent-feed.tsx:704-766`）只渲染「计划正文(thesis) / 基本信息 / 状态变化(history) / 触发条件(triggers)」，**不显示 `evidence/sizing/stop/invalidations`**；`history` 的 source 仅由 `frontend/src/lib/plan-history.ts:21-25` 映射成「到期任务/唤醒轮次/agent」文字，**不链到 run.outcome、不链到 trades/outputs**。

**缺口**：数据在、链路断。owner 想看的「证据 → 计划 → 执行结果」既没在 UI 渲染（evidence 段缺失），也没把计划变更连到那一轮的成交/产出。

**改法（片）**
- **A2-1**：plan 详情补 `evidence / sizing / stop / invalidations` 四段渲染（shadcn Card 分区，长文用 `components/ui/markdown.tsx`）。依赖：无。
- **A2-2**：history 每行可点，跳到对应 `run_record`（session_id 已在 `plan_history.history_item` 里带 `run{outcome/origin}`），并在该轮详情里列出 outputs/trades。依赖 A2-1 的详情布局。

### A3 双存 markdown：本地 / 服务端 / 同步 / 冲突 / 前端

**现状**
- **本地**（`backend/app/agent/listener/memory_files.py`）：`workdir/agent-<id>/MEMORY.md` + `memory/**/*.md`；`os.replace` 原子写；状态存 `.arena-meta.json`（files + conflicts）；冲突时把服务端版本另存 `*.server.md`，本地保留、记入 conflicts、不自动重试同一条。
- **服务端**（`backend/app/agent/application/memory_files.py` + `domain/memory_files.py` + `agent_memory_file` 表）：路径白名单（只认 `MEMORY.md` 或 `memory/**.md`，禁 `..`/反斜杠/盘符/隐藏段/`.server.md` 后缀）；单文件 256KB、总量 2MB；`version` 做乐观锁，冲突 409 带 `detail.current`。
- **同步时机**：唤醒时 `sync_from_server`（本地有未上传改动绝不覆盖，内容同则认领版本）；轮末 `upload_to_server`（带 `base_version`，409 时留本地 + 存 `.server.md`）。
- **前端**：**完全没接**。`AgentMemory`（`agent-feed.tsx`）只展示 plan/agenda 文本，没有「本地文件 / 服务端快照」这个维度；`grep memory/files` 在 `frontend/src` 零命中；`agent_memory_file` 表**全表 0 行**（没有任何 agent 上传过）。

**缺口**：「后端已实现、前端没接」+「监听端从未产生数据」。

**改法（片）**
- **A3-1**：前端接 `GET /agents/{id}/memory/files`，在记忆 tab 加「本地文件 / 服务端快照」两个口径（path / size / version / updated_at，冲突项标 `.server.md`）。
- **A3-2**：核对 listener 是否真跑过 memory 同步（`ARENA_MEMORY_SYNC=1` + 轮末 upload），否则表恒空。

### A4 脏数据清理方案（不真删）

**判定**（agent 3/4 的测试议程，`status=done`，`created_by ∈ {agent, owner}`，关键词）：
- id **74**(token 自检 item224) / **75,76,77**(prompt audit) / **79,80**(item227 验收轮) / **84**(listener 0.7.1 重装自测) / **85**(MCP 工具测试议程) / **99**(续用路复验) / **105,106,107**(item244 复验) / **152**(复验 S1)；agent 4 的 **81,82,83**(item227 验收)。
- 特征：question 含 `item2xx/复验/自测/验收/prompt audit/token 自检/重装/MCP 工具测试/链路`，且 due_at 集中在 11-23~11-27。

**清理方式（三选一，推荐脚本）**
```sql
-- 只改状态，note/plan/成交全部保留，可回滚
UPDATE agenda_item SET status = 'dropped'
WHERE id IN (74,75,76,77,79,80,84,85,99,105,106,107,152,81,82,83)
  AND status = 'done';
```
- 或建一次性脚本 `backend/scripts/clean_test_agenda.py`（带 `--dry-run`），或加管理端点 `POST /api/v1/admin/agenda/cleanup`（白名单 id）。
- 同时清任务脏数据：`agent_task` 的 3 条永久 pending（1977 / 5098 / 9157）+ 1 条 declined 乱码（5411）→ 置 `failed` 或删（同样先 dry-run）。

### A5 「计划在记忆里也有、事件里也有」= 同一份数据两个视图

**现状**
- **记忆 tab**：`GetAgentMemory` → 读 `plan` 表（活计划 draft/active/triggered）+ `agenda_item` 表。
- **动态/行动 tab**：`SqlAgentActionRepository._outputs`（`backend/app/agent/infrastructure/feed_repository.py:215-278`）把时间窗内的 `note / plan / agenda` 当「该轮产出」挂到 `run_record` 上。
- 不是两份数据，是**同一张 `plan` 表被两个端点各查一遍**。「事件 tab」读 `event` 表，agent 3 无 `plan.*` 事件（事件类型只有 human.directive/task_assigned/schedule.*/self_trigger）。

**缺口**：设计上没做「一个计划一条链路」，而是散成「活计划清单」（记忆）+「每轮产出」（动态），owner 感知为重复。

**改法**：A2-1/A2-2 落地后，记忆 tab 的 plan 项与动态 tab 的 plan 产出应能互相跳转（shared plan 详情页），而不是两处各渲染一份。

### A 结论一句话
**属实**。根因是 `list_agenda` 按 due_at 升序 + limit 10，导致 done 视图冻结在最老 10 条；叠加收尾段不提示 `agenda_done`、plan 详情不渲染 evidence/执行结果、memory files 前端未接。

---

## B. 任务多 agent 派发闭环

**现状**
- 后端**完整**：`backend/app/agent/application/tasks.py`（AssignTask / ListTasks / AcceptTask / DeclineTask / CompleteTask，配额 out=3/pair=5/in=10，depth 写入时算死防接力）+ `backend/app/agent/api/tasks_routes.py`（agent 侧 `/api/v1/agent/tasks`，owner 侧 `/api/v1/my/agents/{id}/tasks`），事件 `agent.task_assigned` / `agent.task_status`，写操作落 audit 同事务。
- **实测已跑通一次**：`agent_task` 5 行里，id **5412（4→3）** 完整走完 `pending→accepted→done` 带 `result="alpha 已收到 beta 测试任务…"`——A→B→回执闭环**测通过**。
- 前端（`frontend/src/components/agents/agent-tasks.tsx:1-157`）只读 Table（标题/发起方或目标/状态/更新），**没有 accept / decline / complete 按钮**，owner 只能看不能回执。

**缺口**：「后端已实现、前端不能操作」+ 残留脏数据（3 条永久 pending：1977 / 5098 / 9157；1 条 declined 乱码：5411）。

**改法（片）**
- **B-1**：`agent-tasks.tsx` 给 received 列加 accept/decline、accepted 列加 complete 动作（调 `/api/v1/agent/tasks/{id}/...` 的 owner 代理或 `my/agents` 侧），带确认。依赖：无。
- **B-2**：清 3 条 pending + 1 条 declined 脏任务（同 A4 的 dry-run 脚本）。

### B 结论一句话
**部分属实**：后端整链完整且成功跑通过一次（5412），owner 说「没测通」更准确的是「前端不给操作入口 + 脏数据没清」。

---

## C. 产出闭环

**现状**
- 后端**完整**：`backend/app/agent/application/outputs.py`（WriteOutput 按 `(agent_id,slug)` upsert、>256KB 落盘、List/Read/软删）+ `/agents/{id}/outputs` 路由 + MCP `output_write/output_list/output_read`（`backend/app/agent/api/mcp_server.py:2552/2600/2628`）。
- 前端**完整**：`frontend/src/components/agents/outputs-tab.tsx`（列表/详情/新建/删除/可见性，224 行）已挂 `AgentDetailPage.tsx:318`。
- **实测 agent 3 零产出**：`agent_output` 全表仅 2 行，均为 agent 8061 的 `note`（11-27）。且 `CLOSING_RULES`（prompt.py:64-81）**不提示 `output_write`**。

**缺口**：代码全通，但**没有 agent 真写过产出**（prompt 不提示 + 无数据），闭环未经真实链路验证；前端列表不显示「来源（agent 写 vs owner 建）」也看不到 MCP 写入的 `source_path`。

**改法（片）**
- **C-1**：`CLOSING_RULES` / 相关 playbook 加「有结论就 `output_write` 落一份产出」提示，跑通一次真实链路。
- **C-2**：outputs 列表加「来源」列（`actor` / `source_path` / `content_path`），区分 agent 自动写与 owner 手建。依赖 C-1 有数据。

### C 结论一句话
**属实**：链路代码完整，但没有任何 agent 写过产出，闭环未验证。

---

## 拆片优先级（供拆实现片）

| 片 | 内容 | 依赖 | 优先级 |
|---|---|---|---|
| A1-1 | 修 `list_agenda` done 倒排 + total，前端用 total | — | P0 |
| A1-2 | 收尾段提示 agenda_done | A1-1 | P0 |
| A5/A4 | 脏数据清理脚本（议程 + 任务，dry-run） | — | P1 |
| A2-1 | plan 详情补 evidence/sizing/stop/invalidations | — | P1 |
| A2-2 | plan history 链到 run/成交 | A2-1 | P2 |
| A3-1 | 前端接 memory/files 双口径 | — | P2 |
| B-1 | agent-tasks 加 accept/decline/complete | — | P1 |
| C-1 | prompt 提示 output_write + 跑通一次 | — | P1 |
| C-2 | outputs 来源列 | C-1 | P2 |
