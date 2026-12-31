---
title: Agent 话语→动作闭环设计
aliases: [agent-closed-loop, 话语动作闭环, 未结动作, 承诺闭环]
status: living
updated: 2026-12-29
tags: [domain/agent, doc/design, doc/memory]
code_anchor: [backend/app/agent/domain/verbal_commitment.py, backend/app/agent/application/utterance_actions.py, backend/app/agent/application/context_delivery.py, backend/app/agent/listener/prompt.py, backend/app/agent/application/prompt_snapshot.py, backend/app/shared/events/api/routes.py, backend/app/agent/api/mcp_server.py]
---

# Agent 话语→动作闭环（2026-12-29）

解决「说过/写过但记不住、光说不做」：平台不再假设模型自觉调用工具，而是自动抽取话语→形成未结动作→每轮固定注入→收尾校验→可回写闭环。

## 四层机制

1. **话语抽取（`agent/domain/verbal_commitment.py`）**：规则（无 LLM）从回复抽取四类条目：`promise`（承诺未来动作）、`trigger`（如果…就…）、`decision`（判断/预期，默认次日 15:10 复核）、`self_directive`（以后/每次…）。平台不改变回复文本，只落账。
2. **动作台账（`agent_utterance_action` / `agent/application/utterance_actions.py`）**：`append_turn_events` 在回复落库后幂等写入 open 条目；承诺若本轮已调用 `commitment_add/promise_add/wake_schedule/agenda_add` 则直接 converted。
3. **每轮固定注入 + 收尾校验（`prompt.py` / `prompt_snapshot.py` / `shared/events/api/routes.py`）**：prompt 动态尾部无条件注入「未结动作与承诺」段（最多 12 条，承诺优先 + 活跃承诺 5 条），不进静态段所以不破 session 前缀缓存。`wake_done` 收尾时对未登记/未关闭的承诺草稿返回 `409 wake.unclosed_promises`（`blocked/failed` 除外）；agent 可为每条传 `promise_resolutions=[{id,action,note}]` 或在回复中调 `promise_add` 关闭。
4. **会话增量投递（`agent_context_delivery` / `agent/application/context_delivery.py`）**：同一 provider session 复用时，`memory_index` 与 `scene_memory` 按内容 hash 记账，只发一次；版本变化/新会话才重发，减少重复上下文。

## 新工具 / API

- MCP `promise_add(title, due_at, promise_id?, expected_tools?, expected_artifacts?, cadence?, cadence_weekday?, source_message_id?)` → `POST /api/v1/promises`（CreateCommitment + 关联关闭草稿）
- MCP `action_resolve(action_id, status, note?)` → `POST /api/v1/actions/resolve`
- MCP `action_metrics_get()` → `GET /api/v1/actions`（未结动作、承诺 active/overdue、解决率/闭环率）
- `wake_done(..., promise_resolutions=[{id, action, note, commitment_id?}])`

## 指标

`action_metrics`：`total_actions`、`by_kind`、`by_status`、`open`、`open_promises`、`resolution_rate`、`commitments_total/active/overdue`、`closed_loop_rate`。后续可加 `agent_utterance_action` 与 `agent_commitment` 每日趋势看板。
