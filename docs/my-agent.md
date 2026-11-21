---
title: 我的 Agent（用户端）
status: stable
updated: 2026-11-22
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
| `/me/agents` | 列表 | 一个 agent 一张卡：名称、状态、auto_level、引擎、在线点、绑定的股票账户与合计权益、最近活跃。底部是后端分页条 |
| `/me/agents/:agentId` | 详情 | 头部（名称 / 状态 / 引擎 / listener 版本 / 角色 / 本金）→ 接入卡片 → 权限（mandate 四项）→ 绑定的股票账户 → **历史记录**（时间线 + 分页） |

空态：列表没有任何 agent 时只给「还没有 agent」+ 新建按钮；详情找不到时给「找不到这个 agent（可能已经删了）」+ 回列表。两者都不报错。

## 2. 接口契约

三个 GET 都在 `backend/app/identity/api/user_routes.py`（`/my/*` 是用户 JWT 通道），
历史聚合的用例与适配器在 `backend/app/agent/`（`domain/history.py`、`application/history.py`、
`infrastructure/history_repository.py`）——`/my/agents` 这个名字属于 identity，历史属于 agent 领域。

| 方法 | 路径 | 参数 | 返回 |
|---|---|---|---|
| GET | `/api/v1/my/agents` | `page`（≥1，默认 1）、`page_size`（1–200，默认 50） | `{items, count, pagination}` + 每项在线状态 |
| GET | `/api/v1/my/agents/{id}` | — | agent 基础字段 + `online/last_seen_at/...` + `history_summary{total, latest_at}` |
| GET | `/api/v1/my/agents/{id}/history` | `page`、`page_size` | `{items, count, pagination}`，条目见 §3 |

分页走全局内核 `app/shared/kernel/pagination.py`：`fact.pagination = {page, page_size, total, total_pages}`，
`total` 是 SQL 里 `count(*)` 的真值，越界页收敛到最后一页，前端不做假分页。

## 3. 历史数据口径

只合并**已经持久化**的两张表（`UNION ALL` 在 SQL 里排序 + 分页，不在 Python 里切窗口）：

| 来源 | 取哪些行 | 一条长什么样 |
|---|---|---|
| `run_record` | `agent_id = <id>` 的每一轮执行 | `kind=run`：`title="执行 · <outcome>"`，`detail.duration_ms`、`state`、`outcome`、`origin`、`access`、`token_used`、`wake_id`、被哪条事件叫醒（`trigger` / `trigger_title`） |
| `event` | `subject_type='agent' AND subject_id=<id>`，**或**经 `wake_queue.agent_id=<id>` 投递给它的事件 | `kind=event`：`title` 是中文短标题（成交 / 拒单 / 日亏损熔断 / 比赛淘汰…），`detail.payload` 原文，`related` 是可点开的关联对象 |

条目字段：`kind / category / at / title / detail / event_id / trace_id / severity / event_type / subject / related`，
与 `GET /agent/activity` 的条目同构（前端可复用渲染），区别是这里**分页且只按时间倒序**。

## 4. 拿不到（不伪造）

| 想要的口径 | 现状 | 建议 |
|---|---|---|
| agent 每一轮的工具调用明细（调了哪个 MCP 工具、参数、返回） | 只在 listener 本地日志与 `agent_conversation_events` 的 progress 里，**未按 agent 归档** | 需要时给 `conversation_event` 加 agent 维度索引并暴露 `GET /my/agents/{id}/turns` |
| 逐笔成交 / 流水 | 在 `trading` 领域（交割单、资金流水），**与 agent 无直接外键**，只能经绑定的账户反查 | 以账户维度展示（详情页已链到 `/me/accounts/{id}`），不要在这里造一份 |
| 当前持仓 | 是**状态**不是历史，走 `/my/agents/{id}/accounts`（每项带 `market_value` / `equity`） | — |
| 参与的比赛 | `contest_entry.agent_id` 有，但没有「按 agent 查比赛」的读接口 | 需要时补 `GET /my/agents/{id}/contests` |
| 笔记 / 计划 / 议程 | 有，但它们是**独立生命周期**，走 `GET /agent/activity` | 历史时间线不混入，避免同一条内容出现两次 |

## 5. 权限语义（第一优先级）

- 过滤在 SQL 层：`owner_user_id = <当前 user.id>`（列表 / 分页计数）与 `owner_user_id = ? AND id = ?`（详情 / 历史前置校验）。
- **别人的 agent 一律 404 `agent.not_owned`**，不是 403 —— 403 等于告诉对方「这个 id 存在」。
- 未登录 401 `auth.missing_token`（`require_user` 在解 JWT 前就拒）。
- 前端不做权限判断，只负责展示；可见范围永远由后端算。

## 6. 写操作

本次只复用已有的 `PATCH /my/agents/{id}`（改名 / 角色 / mandate 边界）与 `POST /my/agents/{id}/unbind`、
`DELETE /my/agents/{id}`（软删）。**没有新增**「启停用」之类会改变 agent 运行状态的写接口：
状态流转归 `system` / `competition` 领域管，用户端擅自改会让唤醒、风控、比赛三处口径打架。
