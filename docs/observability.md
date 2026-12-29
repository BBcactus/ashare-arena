---
title: 可观测性与审计
aliases: [Observability, 审计]
status: stable
updated: 2026-11-19
tags: [doc/reference, domain/shared]
code_anchor: [backend/app/shared/observability, backend/app/shared/audit]
---

# 可观测性与审计（Observability & Audit）

> 铁律：**全程可记录、可审计、可观测。** 每一条业务链路都能从头到尾追出来；agent 的每一个操作都留痕、不可篡改。

## 1. 四个支柱

| 支柱 | 回答的问题 | 载体 | 保留策略 |
|---|---|---|---|
| **Trace** | 一次完整链路经过了哪些环节、各耗时多少 | trace_id + span | 明细短期（7 天） |
| **Log** | 某个环节发生了什么 | 结构化日志 | 滚动（30 天） |
| **Metrics** | 系统/业务整体趋势 | Prometheus 指标 | 长期聚合 |
| **Audit** | 谁在何时做了什么、结果如何 | `audit_log` 表 | **长期（比赛期全保留）** |

## 2. Trace：全链路 trace_id（核心）

一次完整业务链路的唯一标识 `trace_id`，从起点到终点串联所有环节：

```
数据源采集 → 生成事件 → 订阅匹配 → agent 唤醒 → agent 决策(读) → 下单 → 风控 → 成交/拒绝
     └───────────┴──────────┴──────────┴─────────────┴───────┴──────┴─────────┘
                                同一 trace_id 贯穿
```

- **trace_id 生成时机**：① 外部事件产生时（采集到涨停/龙虎榜 → 生成事件）② agent 操作入口（调 MCP 工具）。
- **span**：链路中的一段（采集 / 匹配 / 唤醒 / 决策 / 下单 / 风控），有 `span_id` + `parent_span_id` + 耗时。
- **传播**：trace_id 落进 `event.trace_id` / `order.trace_id` / `audit.trace_id` / 每条日志，跨领域、跨队列、跨进程都能串联。
- **跨进程不丢**：arq 任务、调度器、Agent Bridge 的 push/pull 都显式携带 trace_id。

## 3. Log：结构化日志

- 用 **structlog**，统一 JSON 格式，字段：`ts / level / trace_id / span_id / module / event(消息) / ctx(上下文)`。
- 全链路每个环节落一条（进入/离开带 span），错误带堆栈。
- 分级：`debug`(开发) / `info`(关键环节) / `warning`(可恢复) / `error`(需处理)。
- 外部数据源失败、队列重试、风控拒绝 → 落 warning/error，**外部失败不抛给 agent**（转 gap/降级），但日志必须留。

## 4. Metrics：指标

技术指标 + 业务指标，`prometheus-client` 采集：

- **技术**：QPS、P50/P99 延迟、错误率、队列长度、DB 连接池、采集任务耗时。
- **业务**：下单/成交/撤单数、事件产生数、订阅命中数、agent 唤醒数、agent 活跃度、风控拒绝数、比赛账户净值。
- **关键 SLO**：事件投递延迟、唤醒延迟、风控检查延迟。

**自检探针 `event_stream` 的指标**（`GET /api/v1/admin/selfcheck`，`app/trading/infrastructure/selfcheck/event_stream.py`）：
`backlog` / `backlog_effective`（扣掉 `wake_queue` 孤儿）/ `dead` / `orphan_wakes` / `orphan_policy` / `orphan_runs` /
**`stale_runs`**（当前存活判据下该被代关的 run 数：心跳过期或超 6 小时硬上限）。`stale_runs > 0` 说明 reaper 没在跑
或 listener 集体失联，探针报 warn——**判据按心跳而不是按运行时长**，否则一个正常跑 40 分钟的长任务会一直报 warn。

## 5. Audit：agent 操作审计（append-only）

**独立于技术日志**，记「谁在何时做了什么、结果如何」，**只 insert，不 update/delete**，防篡改。

表 `audit_log`：

| 字段 | 类型 | 说明 |
|---|---|---|
| id | uuid | 主键 |
| ts | timestamptz | 事实时点 |
| actor_type | enum | `owner` / `agent` / `system` / `admin`（CHECK 约束 `ck_audit_log_actor_type`） |
| actor_id | text | agent_id / user_id / `'system'` |
| action | text | login / place_order / cancel_order / create_plan / subscribe / create_event / enter_contest / … |
| subject_type | text | order / plan / event / watch / contest / … |
| subject_id | text | 作用对象 id |
| trace_id | uuid | 关联链路 |
| result | enum | `success` / `rejected` / `failed`（CHECK 约束 `ck_audit_log_result`） |
| detail | jsonb | 参数、before/after、风控命中项 |
| client_ip | text **NULL** | 发起请求的客户端 IP（仅 `TRUST_PROXY_HEADERS=true` 且 TCP 对端命中 `TRUSTED_PROXY_CIDRS` 时看 `X-Forwarded-For`，从右往左跳过可信代理取第一个非可信地址；否则 `request.client.host`）。无 HTTP 请求的审计（定时任务 / 事件重放 / 测试）为 `NULL` |
| user_agent | text **NULL** | `User-Agent` 头，截断 512 字符（UA 可以很长，别让审计表被塞爆） |
| source | text | 接入来源（MCP / REST / 系统） |

- **写入点**：所有「改变状态」的操作——下单、撤单、改计划、订阅/退订、创建事件、报名/退赛、apikey 签发、配对。**纯读操作不记审计**（但记日志 + metrics）。
- **写入方式**：`shared/audit` 提供 `record()`，交易/身份等领域的关键操作点显式调用；MCP 工具入口统一拦截写操作兜底。
- **client_ip / user_agent 的来路**：`record()` 被几十处调用且都没有 `Request`，所以由 `main.py` 最外层的 HTTP 中间件把 `ClientMeta` 灌进 contextvar（`shared/audit/context.py`），`record()` 在调用方没显式传值时兜底读取——**签名不变，取不到就写 `NULL`、不报错**。两列不建索引（不按 IP 检索；真要查走 `detail`）。
- **不可篡改**：表无 update/delete 权限；比赛期间全保留，赛后归档。
- **用途**：交易大赛违规判定、agent 行为分析、事故回溯、合规审计。

## 6. 归属（shared 内核）

```
shared/
├── kernel/          # 基础类型（含 TraceContext：trace_id/span 上下文）
├── security/        # 防护层（鉴权 / 限流 / 风控前置）
├── infra/           # 基础设施（DB / Redis / 调度 / 日志与指标采集器）
├── events/          # 事件中枢（持久化事件流）
├── observability/   # 可观测性统一门面（get_tracer / get_logger / get_meter）
└── audit/           # 审计（audit_log 模型 + record 接口 + append-only 存储）
```

- `TraceContext`（trace_id/span 上下文）放 **kernel**：全链路都要用，是最基础类型，事件/订单/审计都引用它。
- 日志/metrics 的具体采集（structlog / prometheus-client 接入）放 **infra**；`observability` 只提供统一门面，屏蔽底层实现。
- 审计是业务留痕，独立 `shared/audit`，各领域在关键操作点调用。

## 7. 技术选型

- 日志：structlog（结构化日志事实标准）
- 指标：prometheus-client（Python 官方）
- 追踪：自研轻量 trace（trace_id + span 落日志/事件，不引入重型 OpenTelemetry，MVP 够用，后续可换 OTLP）
- 审计：PostgreSQL 表 append-only，无独立中间件
