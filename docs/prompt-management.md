---
title: Prompt 管理（组装 / 上报 / 审计 / 模板）
aliases: [prompt-management, prompt 审计, prompt 快照, 唤醒 prompt 查看]
status: draft
updated: 2026-11-29
tags: [domain/agent, doc/design]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/agent/listener/daemon.py, backend/app/agent/api/routes.py, backend/app/shared/events/api/routes.py, backend/app/agent/api/admin_agent_routes.py, backend/app/agent/api/admin_context_routes.py, backend/app/agent/application/context_audit.py, frontend/src/admin-v2/pages/agents/AgentDetailPage.tsx, frontend/src/admin-v2/pages/agents/tabs/Context.tsx, frontend/src/admin-v2/pages/agents/ContextSessionPage.tsx, frontend/src/lib/context-audit.ts]
---

# Prompt 管理

## 当前签发流程（listener 1.2.0）

1. Listener 通过 `X-Arena-Prompt-Snapshot: 1` 认领唤醒。服务端在同一事务内记录 run、事件批次、合并后的 owner 指令和可用行情。
2. Listener 同步 UUID 工作区，然后用 agent key 请求 `POST /api/v1/agent/runs/{run_id}/prompt`。请求可带本机 owner 笔记、事件游标和会话恢复信息。服务端校验归属和运行状态，按当前角色、可见 MCP 注册工具及已同步的记忆版本生成 system、full 和 resume。对同一活动 run 重试会得到同一份正文和快照 ID。
3. CLI 或 ACP 根据握手结果选择内联或独立 system 通道。旧会话加载失败时使用当前快照的 full。角色或可见工具变化会触发会话重建。
4. 服务端将生成记录写入 `run_prompt`。Listener 向同一路径下的 `/delivery` 回报快照 ID、attempt、所用变体、通道和执行结果。收尾后仍可补报投递结果。关闭 run 时清除原始签发数据，审计副本沿用正文脱敏、截断及保留策略。

发布时先应用 `20261251_run_prompt_snapshot` 并升级服务端，再升级 listener。旧版 listener 在过渡期沿用原有认领及正文上报接口。若回滚数据库，同一唤醒多次认领后可能已有相同 session、variant 和 attempt 的审计记录，需要先归档并消除重复键才能恢复旧唯一索引。以下章节记录早期设计和历次演进。

> **2026-11-26 演进（item 243）**：本文的存储/上报/分段/diff（§5–§9）仍是底座；读侧页面 IA 从「按轮看 prompt」升级为「按 CLI 会话看上下文」，见 [`design/agent-context-management.md`](design/agent-context-management.md)。两份文档的关系与取代范围写在新文档 §7。另：§2.1 的「服务端 0%」是 item 220 当时的现状，item 221/222 已落地上报与查看，以 §15.1 为准。

## 1. 一句话

**每轮实际发给 agent 的 prompt 必须成为平台数据，而不是 agent 本机的一个文件。**
先做到「看得见、分得清、能对比」（只读审计），再谈「可编辑模板」——后者一次改错会同时改变所有 agent 的行为。

现在 prompt 是一段拼好就走的字符串：写完落到 agent 本机 `runs/<session>/prompt.md`，服务端库里没有正文、没有分段、
没有「这轮为什么用全量 / 为什么续用」。owner 想确认「它到底收到了什么」，只能登上那台机器翻文件。

本文是**设计与调研**（item 220），不含实现。代码落地按 §13 的分阶段清单派。

## 2. 现状核对（以代码为准，不信旧描述）

### 2.1 谁生成、落到哪

| 事实 | 位置 |
|---|---|
| 两个拼装函数：全量 `build_prompt`、续用 `build_resume_prompt` | `backend/app/agent/listener/prompt.py:321`、`backend/app/agent/listener/prompt.py:283` |
| 调用与落盘：每轮先拼两份，写 `prompt.md`（重试时 `prompt.retry{n}.md`），**只有两份不同时**才额外写 `prompt.full.md` | `backend/app/agent/listener/daemon.py:1120-1140` |
| 落盘目录 `<workdir>/agent-<id>/runs/<session>/`（`session` 里的 `:` 换成 `-`） | `backend/app/agent/listener/daemon.py:861-862` |
| prompt 的输入事实：`WakeContext`（agent 名/mandate/会话号/origin/access/事件类型与 payload/角色闸门；item 480 起无每日自主额度） | `backend/app/agent/listener/prompt.py:70-90` |
| 唤醒来源与授权由平台给：`POST /wakes/claim` 返回 `origin/access/session_id/run_id/event_payload/run_limits` | `backend/app/shared/events/api/routes.py:423` |
| 服务端只知道「这一轮跑过」：`run_record`（agent/session/state/outcome/token/origin/access/时间） | `backend/app/shared/events/infrastructure/models.py:94` |
| 换会话（轮换 / 每日或空闲策略 / 配置硬变化 / 恢复失败）会在本轮 prompt 后面**再挂一段交接卡**（`## 交接卡（上一会话已切换，你是接手的新会话）`），它**不由 `build_prompt` 生成** | `backend/app/agent/listener/handoff.py`、`backend/app/agent/listener/daemon.py` |

**结论：prompt 正文 100% 在 agent 本机，服务端 0%。** 这不是「快照过期」，是根本没有。

### 2.2 与旧文档 / 任务描述不一致的七处（本文顺带纠正）

1. **`docs/agent-wake-flow.md` §4.1 与 `docs/agent-memory.md` §3 的行号已漂**：写的 `prompt.py:187`（`build_prompt`）与 `prompt.py:156`（`build_resume_prompt`），
   实际是 `:321` 与 `:283`。本 PR 一并改掉；结构描述（四段 + 两段可选 + 收尾、授权块嵌在第二段）与代码一致，不用改。
2. **「skill 摘要」不在 prompt 里**。第三段（`## 三、你能用什么工具`）是静态工具清单（`prompt.py:238`）；
   skill 是 CLI 自己的技能包，由 listener 同步到 `~/.claude/skills/ashare-arena/`（`backend/app/agent/listener/daemon.py:399-405`），
   CLI 自己读，**不经过 prompt.md**。所以「这段来自 skill 摘要」这句话不成立，分段视图里也不能有这么一段。
3. **「两份都落盘」只在续用时成立**。未命中续用时 `resume_prompt` 是空串，`full_prompt != prompt` 为假，只写一份。
   上报侧要按「实际写了几份」来算，不能默认每轮两条。
4. **续用命中的 `prompt.md` 未必是实际发出去的那份**。ACP transport 在 `session/load` 失败时会**退回全量 prompt**
   （`daemon.py` 里 `full_prompt` 备着的注释就写着这个用途）。所以「本轮用了 resume」是**意图**，不是既成事实。
   设计上必须留一个「实际发送」的字段，别让审计页把意图当结果。
5. **admin 用的是 Cookie 会话 + `require_admin(权限点)`，不是 user JWT**（`backend/app/agent/api/admin_agent_routes.py:60-64`、
   `backend/app/identity/api/admin_deps.py:40`）。user JWT（`UserDep`/`require_user`）是**客户端**身份，owner 侧
   `/api/v1/my/agents/{id}/...` 才用它（如 `backend/app/agent/api/tasks_routes.py:234`）。本设计的读侧按这两套分别给：
   管理端走权限点，owner 走「我的 agent」归属校验。
6. **术语 `prompt_version` / `prompt_text` 已被占用**：`contest` 用它存「参赛通知」的提示词快照（`docs/data-model.md` 比赛节）。
   本设计的「唤醒 prompt 模板」必须另起名字（`wake_prompt_template`），否则两件事会混成一个词。
7. **`docs/agent-wake-flow.md` §4.1 的段落表少了「交接卡」**。item 203 / #362 之后，任何换会话轮的全量 prompt 末尾会多一段
   `## 交接卡（上一会话已切换，你是接手的新会话）`，由 `daemon.py` 在 `build_prompt` 之外追加
   （`backend/app/agent/listener/daemon.py:1125`），来源是 `GET /chat/messages` 的最近 8 条（`ARENA_ACP_HANDOFF_TURNS`）。
   本 PR 在 §4.1 补一句说明并指向 [agent-listener](agent-listener.md)。

### 2.3 已有、可复用的东西

- **事件入库与幂等范式**：`agent_conversation_events` 的 `source_event_id` 唯一索引 + at-least-once + dedupe_key
  （`docs/event-catalog.md`、`docs/agent-bridge.md`）——上报侧照它的形状做幂等，不新造一套。
- **listener 版本与能力协商**：心跳已自报 `version` + `capabilities`（`backend/app/agent/listener/client.py:176-201`、
  `backend/app/agent/listener/__init__.py:19-38`），服务端据此提示「listener 太旧缺什么」（`backend/app/agent/api/listener_routes.py:100`）。
  「能不能上报 prompt」就该是一条能力位，不是一个版本号字符串比较。
- **admin 前端壳已经存在**：`/admin` 下 18 个页面、`ADMIN_NAV` 分组导航、`RequireAdmin` 守卫、`admin-api.ts`（Cookie + `X-Admin-Request`）。
  Agent 详情页已有 tab（概览/风控/凭据/运行账/成本/记忆/审计，`frontend/src/pages/admin/AdminAgentsPage.tsx:1156-1162`），
  本次加一个 tab，不新建页面壳。
- **会话记录**：`agent_conversation.cli_sessions` 里 `acp:<cli>` 存 listener 写回的紧凑记录
  （`s/d/t/r/n/u/c/ra/rr`），`acp:<cli>:history` 环形 10 条（`backend/app/agent/application/acp_sessions.py:1-20`、`HISTORY_LIMIT=10`）。
- **轮换链路已经通了**（item 203）：`rotate_verdict` 判「agent 请求 / 累计 token 到阈值」，命中后归档旧会话、
  清键、按新会话走，并把交接卡挂到全量 prompt 末尾（`backend/app/agent/listener/daemon.py`、
  `backend/app/agent/listener/handoff.py`）。agent 侧还有 `session_rotate` 工具主动请求，
  落点是 `POST /api/v1/agent/session/rotate`（`backend/app/agent/api/routes.py`），审计 `chat.session_rotate`；
  请求按当前会话线 + `request_id` 幂等，listener 成功后 `rotate/consume` 消费，重启不重播。
  所以「是否轮换 / 为什么轮换」这些事实本轮只要**上报**，不需要新建机制。

## 3. 需求拆成可验收的六件事

| # | 需求 | 验收口径 |
|---|---|---|
| R1 | 每轮 prompt 正文进库 | 任意一轮 woke 后，管理端能看到与 agent 本机 `runs/<session>/prompt.md` **逐字一致**的正文 |
| R2 | 按轮次列出 | 列表能按 agent / 时间 / origin / 变体过滤，显示 run、session、origin、access、字数、是否续用 |
| R3 | 分段说明 | 详情能列出每段的标题、来源、字数、所在区间；全量与续用的段集合不同，一眼能分 |
| R4 | 首次 vs 续用 | 有「新会话 / 续用」标记 + 复用判定原因（`reuse_verdict` 原文）+ 省下多少字 |
| R5 | session 信息 | transport（cli/acp/native）、cli 名、listener 版本、session 前缀、是否轮换及轮换原因、是否被 agent 主动请求轮换 |
| R6 | 两轮 diff | 任选两轮，按段给出增删改与字数差，并给出正文 unified diff |

不做的（本轮明确排除）：模板编辑、prompt 下发、按 prompt 内容反查交易决策、把 prompt 当聊天记录渲染。

## 4. 术语（落地前先进 `docs/glossary.md`）

| 术语 | 定义 | 禁止叫法 |
|---|---|---|
| **唤醒 prompt** | 平台为一次唤醒拼给 agent 的完整文本，本轮不再二次加工 | 提示词、system prompt、上下文包（「上下文包」是 Bridge 启动注入的另一物） |
| **prompt 段（section）** | 唤醒 prompt 里一个连续区块（标题 + 正文） | 章节、模块、part |
| **prompt 变体** | `full`（全量：按角色档位选段）与 `resume`（续用增量） | 完整版 / 精简版、长 prompt / 短 prompt |
| **prompt 快照** | 上报入库的那一条记录（含正文、分段、会话事实） | 存档、dump |
| **唤醒 prompt 模板** | 服务端可下发的段落骨架（P3 才存在），占位符引用各段文本 | 提示词模板、prompt 版本（与比赛的 `prompt_version` 冲突） |

## 5. 数据模型

### 5.1 为什么是新表，而不是 `run_record` 加列

| 方案 | 好处 | 否决理由 |
|---|---|---|
| `run_record` 加 `prompt`/`prompt_full` 两列 | 少一张表、少一次 join | ①每轮 2 份、单行可能几十 KB，会把一张**被预算闸/历史页/后台高频扫**的表撑胖（`run_record` 已有 3 个索引、`admin_agent_routes.py:617` 分页直读）；②「Gb 级文本 + 行级更新」会拖慢 `last_heartbeat_at` 心跳写；③保留期不同（run 账永久，prompt 正文 90 天），同表无法只清正文 |
| 塞进 `agent_conversation_events` 当一种 `kind` | 复用事件流 | ①那张表是**对话流**，会经 turn 通道推给前端气泡；②事件有 `source_event_id` 唯一约束的语义是「一次唤醒一条」，prompt 是派生物不是领域事件；③正文几十 KB 会让流式回放变重 |
| 新建 `run_prompt` | 生命周期、索引、保留期各自独立；读侧按需 join | — |

归属：放 **agent 领域**（`backend/app/agent/infrastructure/models.py`），因为它是 agent 运行时的产物、由 agent 侧接口写入；
`run_record` 在 `shared.events`，**不建跨域外键**，只存 `run_id` 值 + 索引（与仓内既有风格一致：全仓没有任何指向 `run_record` 的外键）。

### 5.2 建表语句（迁移草案，`20261234_prompt01_run_prompt`，`down_revision="20261233_runfail01"`）

```sql
CREATE TABLE run_prompt (
    id                bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    agent_id          bigint      NOT NULL,
    run_id            bigint      NULL,                    -- 值引用 run_record.id，不建外键
    session_id        text        NOT NULL,                -- wake:<id>
    batch_id          text        NOT NULL DEFAULT '',     -- item 218 的 turn-run batch，落地后才能填
    variant           text        NOT NULL,                -- full | resume
    attempt           smallint    NOT NULL DEFAULT 0,      -- 0=首次尝试，重试递增（对应 prompt.retry{n}.md）
    used              boolean     NOT NULL DEFAULT false,  -- 拼装时选中的那份
    fallback          boolean     NOT NULL DEFAULT false,  -- 事后被 transport 退回全量（P1.5 写回）
    rotated           boolean     NOT NULL DEFAULT false,  -- 本轮是否因轮换而新开会话（item 203）
    transport         text        NOT NULL DEFAULT '',     -- cli | acp | native
    cli               text        NOT NULL DEFAULT '',
    listener_version  text        NOT NULL DEFAULT '',
    origin            text        NOT NULL DEFAULT '',
    access            text        NOT NULL DEFAULT 'held',
    trigger_event_id  bigint      NULL,
    content           text        NOT NULL,                -- 正文；超上限时截断并置 truncated
    content_chars     integer     NOT NULL,                -- 服务端按 content 重算，不信客户端
    content_sha256    char(64)    NOT NULL,                -- 服务端按 content 重算
    truncated         boolean     NOT NULL DEFAULT false,
    sections          jsonb       NOT NULL DEFAULT '[]'::jsonb,  -- [{key,title,source,start,end,truncated}]
    session           jsonb       NOT NULL DEFAULT '{}'::jsonb,  -- 复用判定/前缀/轮数/吞吐
    reported_at       timestamptz NOT NULL,                -- listener 侧生成时间
    ingested_at       timestamptz NOT NULL DEFAULT now()
);

-- 幂等键：同一次唤醒、同一变体、同一尝试，重复上报只留一条
CREATE UNIQUE INDEX uq_run_prompt_turn ON run_prompt (agent_id, session_id, variant, attempt);
-- 列表：按 agent 翻页，时间倒序（后台主查询）
CREATE INDEX ix_run_prompt_agent_time ON run_prompt (agent_id, ingested_at DESC, id DESC);
CREATE INDEX ix_run_prompt_session   ON run_prompt (session_id);
-- 去重 / 反查「同样的正文出现过几次」
CREATE INDEX ix_run_prompt_sha       ON run_prompt (content_sha256);
```

字段取舍：

- **`sections` 用 JSONB，不另建 `run_prompt_section` 表**。分段只随快照整体读写，从不按段查询；
  JSONB 一期够用，也免了「正文与分段两处漂移」。若将来要做「按段统计字数趋势」，再从这个 JSONB 侧建视图，不重开表。
- **分段只存区间 `start/end`，不存文本**：正文就一份，详情接口按区间切片返回。存两份文本必然漂移。
- **`batch_id` 现在就留列**：item 218 会引入 `turn-run-{run.id}`，留空列比二期再加迁移便宜。
- **不存 owner notes 的文件路径**：路径是 agent 本机的信息，进库只增加泄露面，没有排查价值。

### 5.3 体积与保留期

实测（本机、最小上下文）：全量 1589 字、续用 517 字；真实 desk/笔记/事件满配约 3.6KB（`build_resume_prompt` 的注释即以 3.6KB 记）。
按每轮 2 份、平均 5KB 估：

| 规模 | 每日 | 每月 | 90 天 |
|---|---|---|---|
| 10 agent × 96 轮/天 | ≈ 5.8 MB | ≈ 175 MB | ≈ 530 MB |

保留策略（调度任务 `agent-context-cleanup`，item 243 S5 已落地，每日 04:10）：

| 数据 | 保留 | 到期动作 |
|---|---|---|
| `run_prompt` 正文 `content` + `sections[].start/end` 的有效性 | **30 天**（`AGENT_CONTEXT_RETENTION_DAYS`） | 置 `content=''`、`truncated=true`；`sections` 只留 `key/title/source`；清理时间写 `session.purged_at`（不新加列） |
| `agent_conversation_events` 的 `tool_result.payload.content` | **30 天**（同一保留期） | 按 UTF-8 字节截到 **8KB**（`AGENT_CONTEXT_TOOL_RESULT_MAX_BYTES`），payload 里写 `truncated=true` + `purged_at` + `purged_chars`；事件行与 `call_id/status/bytes` 等元数据原样 |
| 行（元数据：谁、哪轮、哪变体、多少字、复用判定） | 不在本片范围 | **不删行**（行级删除另拍板，设计稿 §9 明确本次不做） |
| 单条上限 | 65536 字符 | 超限截断，`truncated=true`，越界的段从 `sections` 里去掉并在详情页标注「被截断」 |

**为什么是 30 天而不是 90 天**：owner 在 S5 拍板。页面从「按轮看 prompt」升级成「按 CLI 会话看上下文」
之后，正文只是排查窗口（「上周那轮为什么这么干」），长期资产是元数据——token/verdict/复用判定/字数/sha
全部永久保留，统计与回看不受清理影响。库存量按 30 天算只有上表 90 天列的三分之一。

**释放语义（只清大字段，绝不删行）**：
`run_prompt` 清 `content` 与 `sections` 的有效区间，保留 `content_chars/content_sha256/sections[].key/title/source/session` 里除 `purged_at` 外的全部字段；
读侧 `_prompt_brief` 把 `session.purged_at` 提成顶层 `purged_at`，前端据此显示「正文已清理」而不是「正文为空」。
`tool_result` 选**截断**而不是置空：`agent_conversation_events` 是 SSE 回放的唯一来源，置空后连
「调了什么工具、返回了什么形状、报错头是什么」都看不到；前 8KB 足够保留常见行情/订单 JSON 与错误摘要，
完整内容仍在本机 listener 日志里。`chat_message`（owner 对话）**不在清理范围**。

**dry-run 默认开**：`AGENT_CONTEXT_CLEANUP_DRY_RUN=true`（默认），只统计命中行数、写日志与审计，
不改任何数据。首次部署后先看审计里的 `tables.*.hit` 再关：`.env` 里写 `AGENT_CONTEXT_CLEANUP_DRY_RUN=false`。
单批上限 `AGENT_CONTEXT_CLEANUP_BATCH_SIZE`（默认 500）：每批一次事务提交，游标按 id 前移；
扫描谓词本身排除「已清干净」的行，所以重跑命中 0 行。每次运行落一条审计
`system.agent_context.cleanup`（detail = 保留期/cutoff/dry_run/各表 scanned·hit·processed·batches·skipped_batches）。


**不按 prompt 内容做「合规删除」**：它是审计对象，删正文只按时间，不按内容（否则审计可被选择性抹掉）。

## 6. 上报路径

### 6.1 时序（插在「拼好」与「拉起 CLI」之间）

```
claim → 拉四件套(desk/notes/events/agent.me) → 拼 full(+resume)
      → 写本机 prompt.md / prompt.full.md
      → 【新】POST /api/v1/agent/prompts（1~2 条，best-effort）
      → spawn CLI → ... → wake_done
```

**为什么在 spawn 之前**：失败/超时的轮次同样要能被审计，而 `wake_done` 只在成功收尾时才有。放在前面也保证
「prompt 已在库」早于任何不可逆动作（下单）。

**为什么不在 `wake_done` 里顺带上报**：一是超时/崩溃的轮次会丢；二是收尾已经在处理 token 与 outcome，
再塞几十 KB 正文会让那条高频接口变重；三是审计对象与账务对象该分开。

### 6.2 接口契约

`POST /api/v1/agent/prompts`（agent key 鉴权，同 `/agent/heartbeat`）

```json
{
  "run_id": 1234,
  "session_id": "wake:1234",
  "batch_id": "",
  "variant": "resume",
  "attempt": 0,
  "used": true,
  "transport": "acp",
  "cli": "claude",
  "listener_version": "0.7.0",
  "origin": "rule:limit_up",
  "access": "held",
  "trigger_event_id": 98765,
  "content": "## 新的一轮唤醒…",
  "sections": [
    {"key": "delta", "title": "新的一轮唤醒", "source": "wake.claim", "start": 0, "end": 412, "truncated": false},
    {"key": "owner_notes", "title": "owner 的持久指令", "source": "owner.notes", "start": 414, "end": 447, "truncated": false},
    {"key": "closing", "title": "收尾（必须）", "source": "static.prompt", "start": 449, "end": 660, "truncated": false}
  ],
  "session": {
    "reuse_hit": true,
    "verdict": "续用：距上轮结束 4 分钟（上限 30）",
    "key": "acp:claude",
    "prefix": "9f3c1a2b",
    "turns": 18,
    "total_tokens": 124003,
    "workdir_changed": false,
    "rotated": false,
    "rotate_reason": "",
    "rotate_requested_at": null
  },
  "reported_at": "2026-11-25T09:40:12+08:00"
}
```

服务端行为：

1. **自己算 `sha256` 与 `content_chars`**，忽略客户端同名值（少一处可漂移的口径）。客户端也没必要传。
2. `variant ∈ {full, resume}`、`attempt ≥ 0`、`session_id` 非空；其余字段缺省即空串/`held`——**老 listener 的请求形状不必完美**。
3. `sections` 区间校验：必须有序、不重叠、`0 ≤ start < end ≤ len(content)`。不合法就**丢弃 sections 但保留正文**，
   响应里 `sections_ok=false`（listener 记一条 warning）。理由：宁可少分段，也别丢整条审计。
4. `INSERT ... ON CONFLICT (agent_id, session_id, variant, attempt) DO NOTHING`；响应 `{created: true|false, id}`。
5. 返回统一信封；body 落库前过一遍**密钥擦洗**（见 §11）。

响应示例：`{code:0, data:{id: 88213, created: true, sections_ok: true, truncated: false}}`

### 6.3 失败策略（硬约束）

> **上报失败只记日志，绝不阻断本轮。**

- listener 侧：`try/except` 全包，超时 3s（独立 `aiohttp` 请求，不进 SSE 长连接的 client 超时体系），
  失败重试 **1 次**（间隔 1s），仍失败就 `logger.warning("prompt 上报失败 run=%s variant=%s err=%s")` 继续 spawn。
- **不做本地队列重放**（P1）。理由：prompt.md 仍在本机，丢了是「这轮看不到」而不是「交易错了」；
  引入 outbox 会把「审计」升级成「必须送达」，成本和风险不匹配。若日后确需补齐，复用 outbox 的形状（本地 SQLite + 服务端幂等），
  不动服务端契约。
- 服务端侧：该接口**不参与风控、不写 `audit_log`**（它本身就是审计数据），失败返回 4xx/5xx 对 listener 无副作用。
- 明确不做：把上报结果塞进 `run_record.failure_reason` 或让上报失败影响 `wake.done`。

### 6.4 频率

每轮最多 2 条（`full` 与 `resume` 各一，且 resume 只在真的拼了才报）+ 极少数 fallback 回写（P1.5）。
**不做流式/逐帧上报**：prompt 在一轮内是不变量，重复上报只会制造重复行（幂等键会挡住，但白费带宽）。

### 6.5 老 listener 兼容

`__version__ = "0.6.0"` 这一代没有上报能力。服务端必须容忍三种状态，并让页面把它们区分开：

| 状态 | 服务端能判断 | 页面表现 |
|---|---|---|
| 该轮没有 prompt 行，且 agent 心跳 capability 无 `prompt_audit` | 老 listener | 轮次行标「未上报（listener 旧）」 |
| 该轮没有 prompt 行，但 capability 有 `prompt_audit` | 新 listener 但上报失败/丢弃 | 标「上报失败」，并在 `GET /admin/agents/{id}/runs` 的结果里体现缺口 |
| 有 prompt 行但 `sections=[]` | 分段被拒/老 listener 只传正文 | 标「无分段」，正文照常可读 |

新增能力位 `prompt_audit`（`backend/app/agent/listener/__init__.py` 的 `CAPABILITIES`），不改版本号比较逻辑。

## 7. 分段结构化（`build_prompt` 返回什么）

### 7.1 改造点

现在 `build_prompt` 直接返回字符串（`prompt.py:321`），段落文本在 `parts` 列表里已经天然分开，只是**边界没被保留**。
改造**不改变正文一个字节**，只把边界带出来：

```python
@dataclass(frozen=True, slots=True)
class PromptSection:
    key: str        # who / role / playbook / situation / tools / owner_notes / closing（续用：delta；轮换：handoff）
    title: str      # 与正文里的 ## 标题一致
    source: str     # agent.me / playbook / wake.claim / static.prompt / owner.notes / session.handoff
    text: str

def build_prompt_sections(ctx, *, owner_notes="", event_delta=None, memory_index="") -> list[PromptSection]: ...
def build_prompt(...) -> str:            # 保留，内部 = render(build_prompt_sections(...))
def build_resume_sections(ctx, *, owner_notes="", event_delta=None, memory_index="") -> list[PromptSection]: ...
def build_resume_prompt(...) -> str:     # 保留
def resolve_prompt_profile(raw) -> dict  # 角色档位 → {sections, max_chars, playbooks}，必留段强制放回
def split_prompt(ctx, ...) -> PromptSplit  # full / static / dynamic / sections，static 参与指纹
def render(sections: list[PromptSection]) -> str:   # "\n\n".join(text) + "\n"
```

- **兼容策略：旧函数签名一条不动。** `daemon.py`、测试、`--once` 自检都还在调 `build_prompt(...) -> str`；
  新增 `*_sections` 由 `daemon.py` 改用，`build_prompt` 变薄壳。老 listener 不上报 → 服务端看到的只是「没有行」，不是「格式不对」。
- **正文字节不变是硬要求**：改造前后同一 `WakeContext` 拼出的字符串必须逐字相同（加一条对比测试），
  否则「历史快照 vs 现在的 prompt」没法比对，也让 `--resume` 的上下文缓存白费。
- 段来源枚举写进代码常量（如 `SECTION_SOURCES`），页面按它显示中文名，**不靠前端猜**。

### 7.2 段的实际清单（与 `docs/agent-wake-flow.md` §4.1 对齐）

> **item 273 S1 起口径变了**：system 段 = 下面 12 段全部（`PROMPT_SECTION_KEYS`，
> `STATIC_SECTION_KEYS == frozenset(PROMPT_SECTION_KEYS) | {"room"}`——`room` 是群聊轮的
> 条件静态段，见 §15.6 room_system_prompt 注记），判据从「静态文本哈希」换成
> `rebuild_key`（见 §15.6）。「必稳 / 半稳」二分只在 S1 之前的历史记录里有效。

| # | key | 标题 | source | 全量 | 续用 | 备注 |
|---|---|---|---|---|---|---|
| 1 | `platform` | `## 平台：A股模拟盘竞技场` | `static.prompt` | ✓ | — | 常量 `PLATFORM_SECTION`：虚拟资金、3 秒撮合、交易时段、受 mandate 约束、数据以工具为准 |
| 2 | `who` | `## 你是谁` | `agent.me` | ✓ | — | 只有身份句 + 权限口径 + `WORK_PRINCIPLES`（goal-first / 独立调查可逆工作 / 证据与不确定性 / 少阻断式提问 / 硬闸不越权，2026-12-18 起 ≤4 条）；brief / mandate / 授权不在这里。非交易角色走 `_who_non_trader` |
| 3 | `owner` | `## 你的 owner 与账户` | `agent.environment` | 有则 ✓ | — | **条件段**：没 owner 快照就整段消失；只给 display_name 与本金池，实时数字指向 `account_query` |
| 4 | `competition` | `## 比赛` | `contest.snapshot` | 有则 ✓ | — | **条件段**：没 active 参赛整段消失；规则读 `contest.prompt_text`（版本化快照，标题降级嵌入）；>8 场截断给 `contest_list` 指针；账户映射异常记 gap |
| 5 | `role` | `**角色设定**` | `agent.me` | 有则 ✓ | — | brief / 风格 / 持有周期 / 允许与禁止打法（mandate 已移到 `config`）；超出档位 `max_chars` 先截这一段 |
| 6 | `playbook` | `## 这一轮怎么打` | `playbook`（listener 内置） | ✓ | — | 按事件类型选 `EVENT_PLAYBOOKS` 模板，角色档位 `playbooks` 可覆盖同名条目 |
| 7 | `capabilities` | `## 你能做什么` | `agent.me` | ✓ | — | 看 / 记 / 排 / 主动用机制 / 交易（可下单或只读）/ 本机 / 出网 + 技能包位置；由 `capabilities`、`trading_enabled`、`local_tools_allowed`、`allow_web` 拼 |
| 8 | `workspace` | `## 工作区与长期记忆` | `static.prompt` | ✓ | — | 文件用途（必读 / 按需 / 不要动）+ 记忆写在哪里；本机工具关闭时只保留「文件不可读写」说明 |
| 9 | `tools` | `## 你能用什么工具` | `static.prompt` | ✓ | — | 静态常量，**必须与 `access` 无关**；非交易角色换 `_non_trader_tools` |
| 10 | `subscriptions` | `## 你的订阅` | `agent.environment` | ✓ | — | `wake_policy` 快照：`on`（>12 条按域归并）/ `where` 摘要 / 优先级 |
| 11 | `config` | `## 当前配置` | `agent.environment` + `agent.me` | ✓ | — | 角色 / 打法 / 附加打法 / mandate 四档 / 每日额度 / 自动执行 / 盯盘数；仅作会话建立时的快照，软配置以每轮动态段 `current_config` 为准 |
| 12 | `closing` | `## 收尾（必须）` | `static.prompt` | ✓ | — | `CLOSING_RULES`；续用轮不再重发（S1 起它也在 system 里） |
| — | `situation` | `## 现在什么情况` | `wake.claim` | ✓ | — | **动态段**：来源 / 事件 / 会话号 / 时间 / 事件增量 / 授权块（held/full） |
| — | `owner_notes` | `## owner 的持久指令（只读，不许改）` | `owner.notes` | 有则 ✓ | 有则 ✓ | **动态段**：来自本机 `--notes` 文件 |
| `delta` | `## 新的一轮唤醒…` | `wake.claim` | — | ✓ | 来源/事件/会话号/时间/授权/角色提示 |
| — | `## 本轮生效配置（覆盖会话里可能过期的同类文本）` | `agent.environment` + `agent.me` | — | ✓ | **动态段**：每轮按服务端当前软配置整份下发（名称/角色/brief/style/打法/订阅/预算/autoexec/盯盘/账户显示），连续编辑只取最终态；不触发重建 |
| `handoff` | `## 交接卡（上一会话已切换，你是接手的新会话）` | `session.handoff` | 换会话轮才有 | — | 由 `daemon.py` / 服务端快照追加，**不在 `build_prompt` 里**；只给任务与规则引用、未决议程、进度/下一步、消息边界、隔离范围，最近 `handoff_turns` 条对话（默认 8，单条 500 字，整卡 ≤4000 字），不复制规则全文与旧行情 |
| — | `closing` | `## 收尾（必须）` | `static.prompt` | ✓ | — | `CLOSING_RULES`；S1 起它也在 system 里，续用轮不再重发 |

> 记忆（desk / 笔记）与最近事件**不再是段**（item 243-S4 起改由 `desk_get` / `note_list` / `event_list` 按需拉，
> `situation` 只留计数与入口）。旧版这里的两行 `memory` / `recent` 已删除。
> system 段 = `PROMPT_SECTION_KEYS` 的 12 段全部（外加群聊轮的条件段 `room`，所以
> `STATIC_SECTION_KEYS` 比 12 段多这一个键），session 内一次组装、
> 之后逐字节不变；判据是 `rebuild_key`（`rebuild_fingerprint(me, competition_signature, room_sig)`），不是静态文本哈希。

> 续用只带动态段（`delta` / `owner_notes` / `current_config`，有换会话轮再加 `handoff`），这正是「首次发送 vs 续用」在页面上的
> 可见差异：同一个页面能算出「本轮省了 full 与 resume 的字数差」。

**分段必须在 `daemon.py` 组装，不能只改 `prompt.py`**：`handoff` 是 `build_prompt` 之外追加的（`daemon.py:1125`），
只改 `prompt.py` 会让轮换轮的分段丢掉最后一段，页面上「段区间不重叠、覆盖正文实质内容」这条自查就对不上。
落地方式是 `daemon.py` 拿 `list(build_prompt_sections(...))`，命中轮换时 `append(PromptSection(key="handoff", ...))`，
再 `render(sections)` 写盘 + 上报。

## 8. Session 与复用信息（需求 4）

### 8.1 服务端已经有的

| 事实 | 哪来 |
|---|---|
| 本轮是哪个 session / run / origin / access | `run_record`（`session_id/origin/access/run_id`） |
| 当前续用凭据 `acp:<cli>`、历史 10 条、`ra`（rotate 请求时间）/`rr`（原因） | `agent_conversation.cli_sessions`（`acp_sessions.py:98-99` 解码） |
| `/new`、`/resume` 发生过 | `audit_log`：`chat.command.new` / `chat.command.resume`（`backend/app/agent/api/routes.py` 的 commands 端点） |
| agent 主动请求轮换（`session_rotate` 工具 → `POST /api/v1/agent/session/rotate`） | `audit_log: chat.session_rotate`（`backend/app/agent/api/routes.py`）+ 当前会话线记录里的 `ra`/`rr`/`rq`；换会话后 `POST /agent/session/switch` 上报 `session_last_switch` |
| listener 版本与能力 | 心跳 + listener 注册表（`listener_routes.py:100`） |

### 8.2 必须由 listener 新上报的（只此一处能拿到）

| 事实 | 为什么服务端推不出来 |
|---|---|
| `transport`（cli/acp）+ `cli` 名 | 同一 agent 可在两种 transport 间切换（`select_transport`），服务端不看配置猜不到本轮走的哪条 |
| 复用**判定原文** `verdict` | 判定在 listener 的 `reuse_verdict`（`backend/app/agent/listener/acp/session_reuse.py:212`），服务端只有「结果」没有「理由」（如「距上轮结束 4 分钟（上限 30）」） |
| **轮换判定原文** `rotate_reason` | `rotate_verdict`（`session_reuse.py:295`）产出「agent 请求：…」或「累计 2.1e8 ≥ 阈值 2.0e8」（`ARENA_ACP_ROTATE_TOKENS`，默认 2e8）；服务端只知道「换没换」，不知道「为什么换」 |
| `session.prefix` / `turns` / `total_tokens` / `workdir_changed` | 同上一行：记录在 `acp:` 记录里，服务端不解业务语义（`acp_sessions.py` 首段明确写着） |
| **实际是否退回全量** | 只有 transport 知道 `session/load` 成没成（P1.5 回写 `fallback=true`） |

### 8.3 页面怎么展示「首次 vs 续用」

轮次行（列表）：

| 列 | 内容 |
|---|---|
| 时间 | `ingested_at`（北京时区），旁边小字 `run #id` |
| 变体 | 徽章：`全量` / `续用` / `轮换`（全量 + 交接卡）/ `全量(退回)` |
| 会话 | `wake:1234` + 前缀 `9f3c1a2b`；前缀空 = 这一轮是新会话 |
| 来源 | `origin` 中文名（`formatOrigin()`，别枚举死）+ `access` 徽章 |
| 字数 | `content_chars`；续用行显示 `−{full−resume}`；换会话行显示交接卡占多少字；`config_version` 解释软配置是否更新 |
| 组装 | 段数 + 端口（`acp`/`cli`）+ listener 版本 |

详情页顶部一条「这一轮是怎么组出来的」：段表（标题/来源/字数/区间）+ 复用判定原文 + 会话事实 + 正文（可折叠，默认收起）。
**正文默认收起**不是懒惰，是 §11 的敏感信息取舍。

## 9. 读侧 API

### 9.1 鉴权与权限点

| 场景 | 鉴权 | 说明 |
|---|---|---|
| 管理后台 | Cookie 会话 + `require_admin("agent:prompt:read")` | 与其它 admin 路由一致；前端不是边界，接口必须硬校验 |
| owner 看自己的 agent | `UserDep` + `GetMyAgent` 归属校验（不存在/不属于 → 404，与 `docs/my-agent.md` 口径一致） | P2 再做，本期只留契约 |

新增权限点 `agent:prompt:read`：「查看 Agent 的唤醒 prompt（含正文）」。
落法：`backend/app/identity/domain/permissions.py` 的 `PERMISSION_LABELS` + 一条迁移把该码加进 `super_admin` 与 `analyst`
的 `admin_role.permissions`（既有先例：`20261201_agentperm01_admin_agent_permissions.py`）。
**不给 `operator`**：运营改比赛/账户，不需要读 agent 的私有上下文。

### 9.2 端点（全部 `GET`，本期无写接口）

| 端点 | 用途 | 关键参数 |
|---|---|---|
| `/api/v1/admin/agents/{agent_id}/prompts` | 轮次列表（**不含正文**） | `page`/`page_size`、`origin`、`variant`、`session_id`、`run_id`、`from`/`to`（`from_` 形参 + `alias="from"`，与 `admin_events_routes.py:227` 一致） |
| `/api/v1/admin/prompts/{prompt_id}` | 详情：正文 + 分段（每段切片文本）+ 会话事实 | — |
| `/api/v1/admin/prompts/diff` | 两轮 diff | `left`、`right`（prompt_id） |
| `/api/v1/admin/agents/{agent_id}/prompt-sessions` | 会话时间线：每轮 + 有无快照 + 续用/新会话 + `/new` `/resume` 审计 | `page`/`page_size`、`from`/`to` |

列表返回走既有分页口径 `{items, pagination:{page,page_size,total,total_pages}}`（`docs/standards/api-contract.md` §129-131）。
未知查询参数一律 422（`reject_unknown_query_params`，与 `admin_agent_routes.py:60` 一致）。

### 9.3 diff 的返回形状

```json
{
  "left":  {"id": 88190, "session_id": "wake:1201", "variant": "full", "content_chars": 3480},
  "right": {"id": 88213, "session_id": "wake:1234", "variant": "full", "content_chars": 3512},
  "sections": [
    {"key": "who", "status": "same", "chars_delta": 0},
    {"key": "situation", "status": "changed", "chars_delta": +32},
    {"key": "recent", "status": "changed", "chars_delta": 0}
  ],
  "diff": "--- wake:1201\n+++ wake:1234\n@@ …"
}
```

- 服务端用 `difflib.unified_diff` 生成文本 diff；**截断到 200KB**，超了返回 `truncated=true` 让前端提示。
- 段级比对按 `key` 对齐（不按顺序），这样「全量 vs 续用」也能比：缺的段标 `missing`，不是 `removed`（语义不同）。

### 9.4 按 CLI 会话看上下文（item 243 S2）

§9.2 的主键是「一行 prompt」，回答不了「这个 CLI 会话一共醒了多少轮、每轮是不是全量重发」。S2 加一组按会话/轮次聚合的只读端点，权限仍是 `agent:prompt:read`：

| 端点 | 主键 | 关键返回 |
|---|---|---|
| `GET /api/v1/admin/agents/{agent_id}/context-sessions` | 一个 `context_session_id` 一行 | 起止、`turns`、`full_used`/`resume_used`/`unused_full`、`tokens{total,delta,samples}`、`origins{}`、`load_failed`、`last_verdict`；游标 `cursor` + `limit` |
| `GET /api/v1/admin/agents/{agent_id}/context-sessions/{session_key}` | 会话 | 聚合头 + `turns[]`（每轮 `used` 变体 / `variants[]` / `unused_full` / `verdict` / `tool_calls`） |
| `GET /api/v1/admin/runs/{run_id}/context` | 一轮（run） | `sent[]`（`used=true`）与 `alternates[]`（`used=false` 的备选，通常是 full）分开、`messages{user,assistant}`、`tools`（配对 + 分页）、`events.by_kind`、`gap` |
| `GET /api/v1/admin/runs/{run_id}/events` | 一轮的事件流 | `kind` 过滤 + `sequence` 游标；`content`/`text` 提升为统一正文并默认截断 600 字符，`include=content` 才给全文（每页收到 20 条） |

口径（每条都是踩过的坑，别改）：

- **分组键是 `run_prompt.context_session_id`，不是 `session->>'prefix'`**。历史行只有 8 位前缀，凑不出完整 id；拿前缀当 id 会把两个不同会话并成一个，比「不知道」更坏。`context_session_id IS NULL` 的行**默认不进列表**（不只是历史：CLI 新开会话的首轮快照在 spawn 前上报，同样没会话号）；排查时显式传 `include_ungrouped=true` 才归一为 `session_key="__ungrouped__"` 一行（`reported=false`），详情接口对该 key 返回 404，单轮上下文按 run 查。
- **「一轮」用 `run_id` 认，老数据没有 run 时退回 `session_id`（`wake:1234`）**。不能用 `'turn-run-'||run_id` 拼 batch 去 join：人工轮的 batch 是 `turn-<client_message_id>`（§5.4），拼出来永远 join 不上。
- **`used` 是唯一事实**。一轮里 `full used=false` + `resume used=true` 是「续用轮」，实际发送的是 resume；`full_used` 只数 `used=true` 的 full，未发送的备选单列 `unused_full`，并在详情里放 `alternates`——混在一列会让「换了多少会话」变成「拼了多少次全量」。
- **token 用 `session->>'total_tokens'`**（CLI 会话累计吞吐），不是 `run_record.token_used`（那是单轮消耗）。`total` 取最新值，`delta` = 末 − 首，`samples` 是取到值的行数——老 listener 没这个字段时是 `null`，不填 0。
- **大字段默认摘要**：prompt 正文、消息（8K）、tool_result（600）、事件 payload 都要 `include=content` 才给全文（硬上限 200KB）；敏感内容（持仓、本机路径）不进列表响应，也不进审计 detail。
- **工具调用按 `call_id` 配对**（兼容 `tool_call_id` / `tool_use_id`），缺结果的一条也保留（`result=null` + `status=running/error`），不静默丢掉；`tool_result` 的兜底行带 `unreported=true`。

为什么没有做「事件清理 / 跨 agent 对比 / 在线编辑 prompt」：见设计稿 §9「不做」——本片只补读接口。


## 10. 前端页面

页面壳仍在既有后台（`frontend/src/pages/admin/AdminAgentsPage.tsx`），主键从「一行 prompt」换成**一个 CLI 会话**（item 243 S3，设计稿 `docs/design/agent-context-management.md` §6）。

### 10.1 三个页面

| 路由 | 组件 | 看什么 |
|---|---|---|
| `/admin/agents/:agentId?tab=context` | `AdminContextTab.tsx` | 会话列表：一行一个 CLI 会话，点行进详情 |
| `/admin/agents/:agentId/context/:sessionKey` | `AdminContextSessionPage.tsx` | 会话头 + 轮次表 + 选中轮详情 |
| 同上 `?turn=<run_id>` | 同一个组件 | 单轮深链：实际发送 / 未发送备选 / 静态三段 / 工具时间线 / 消息 / 原始事件 |

- tab 标签由 `Prompt` 改成「上下文」（`value="context"`）；**旧链接 `?tab=prompts` 在 `AdminAgentDetailPage` 里重定向到 `context`**，老书签不会 404。旧的 `AdminPromptTab.tsx` 先留着（`PromptDiffPane` 被会话详情复用），等新页面稳一轮再删。
- 老分组已下线：列表不再出现 `session_key="__ungrouped__"`；旧书签访问 `/context/__ungrouped__` 时页面直接给「该分组已不再展示」空状态，不发请求（后端该 key 也是 404）。
- 纯逻辑（每列显示什么、怎么截断、缺字段兜什么）全在 `frontend/src/lib/context-audit.ts`，`node --test` 钉住；页面组件只渲染，不再各自 `??`。

### 10.2 列表每列的数据来源（字段名以后端 `context_audit.session_item` 为准）

| 列 | 字段 | 备注 |
|---|---|---|
| 会话 | `context_session_id` 前 8 位 + `CopyButton` | 默认列表里没有 `null`；只在 `include_ungrouped=true` 时出现，显示「未分组」且不提供复制 |
| 起止 / 时长 | `first_at` → `last_at`、`duration_seconds` | 只给一端时不拼 `— →` |
| 轮数 | `turns` | `count(distinct run_id)`，不是 prompt 行数 |
| 注入 | `full_used` / `resume_used` | `unused_full` 另起一行「N 条未发送」，**不进**注入计数 |
| 换会话原因 | `last_verdict` | 截 24 字 + `title` 给全文；全是续用时为 `null` → `—` |
| token | `tokens.total` / `tokens.delta` | 最新总量 + 本会话增量，`null` 显示 `—` 不当 0 |
| 来源 | `origins{origin: 轮数}` | `formatOrigin` 转人话，按轮数倒序 |
| 端口 | `transport` / `cli` / `listener_version` | `reported=false` 或没版本时整行标灰（这类记录的计数不可信） |

筛选：`from`/`to`（`datetime-local` → UTC ISO）、`cli`、`transport`、只看新会话（`full_used > 0`，**前端过滤**——后端没有这个参数）。分页是**游标**：`limit=20` + `next_cursor` 压栈，翻回上一页用栈里的游标，不换算 offset。

### 10.3 「实际发送」与「未发送」怎么区分

- 列表/轮次表：`used=null` 的轮次变体列写「未发送」（不是灰色全量）；`unused_full>0` 时额外一行「N 条未发送」。
- 单轮详情：**① 实际发送**（`used=true`，默认展开，胶囊标 `system_channel`：新会话 / 沿用 / inline）与 **② 未发送的备选**（`used=false`，默认折叠，徽章写死「未发送」+ 一句「生成了但没有发送」）是两块独立卡片，不混一列。这条是本次要修的核心误读——原来 63 行里有 24 行是没发送的 full 备选。

### 10.4 其余交互

1. **分段视图**：`Table` 六列（段 / 静态·动态 / 来源 / 字数 / 占比 / 区间）；区间在没拉正文时是 `—`。
2. **两轮对比**：保留，但改成**会话内**（同一 `sessionKey` 的相邻两轮），默认取最近两个带 prompt 的轮次；勾选两条可指定。
3. **大字段按需**：进页面只拉摘要（`include` 不传）；点「加载正文」才带 `include=content`，工具结果全文走 `GET /admin/runs/{run_id}/events?kind=tool_result&include=content&limit=20`。原始事件默认折叠。
4. **键盘**：轮次详情区 `↑`/`↓` 换轮（跳过没有 `run_id` 的老数据行，到边界停住），深链 `?turn=` 打开时自动滚到详情。
5. **空态三种**：没跑过 / 老 listener 没上报（`listener.can_report_prompts === false`，带版本号）/ 筛选无结果；三者标题必须不同（下一步动作不同）。
6. **owner 侧**（P2）：`/me/agents/:id` 复用同一面板，只去掉跨 agent 的过滤能力。

`admin-api.ts` 新增 4 个请求函数（`listAdminContextSessions` / `getAdminContextSession` / `getAdminRunContext` / `listAdminRunEvents`）+ 对应类型，`queryKey` 走 `["admin","agent",id,"context-sessions"]` / `["admin","run",runId,"context"]`，与既有 `["admin","agent",id,"prompts"]` 同构。


## 11. 敏感信息与保留（取舍写清）

prompt 里有：mandate 比例、desk 主线判断、最近 3 条笔记（含 evidence）、owner 写的持久指令（`--notes` 文件，可能含策略与持仓偏好）、
最近 10 条事件 payload（含个股与价格）；**换会话轮还多一段交接卡，最近 8 条同会话线消息**
（`build_handoff_summary`，单条 500 字、整卡 ≤4000 字；私聊仅在归属一致时复制，群聊只读房间消息）。
**它就是 agent 的私有上下文**，
而且是唯一一处会把「用户与 agent 的对话原文」带进 prompt 的地方——这一段进库等于聊天记录二次落库，权限必须和管理端一致。

取舍与做法：

| 项 | 决定 | 理由 |
|---|---|---|
| 谁能看 | `agent:prompt:read` 权限点（super_admin / analyst）+ 该 agent 的 owner | 与「谁能改 mandate」同一档人；运营不默认给 |
| 列表是否带正文 | **不带**。列表只有元数据 | 一次翻 50 条不该把 50 份私有上下文吐到浏览器 |
| 看正文要不要留痕 | **要**：详情接口写 `audit_log`（`action=admin.prompt.read`、`subject_type=prompt`、`subject_id`、`actor_type=admin`） | 读敏感数据本身是可审计事件；append-only，不提供「查看谁看过我的 prompt」以外的写入口 |
| 脱敏 | **不做内容级脱敏**（会毁掉审计价值），但落库前做**密钥擦洗**：命中 `ARENA_[A-Z_]*KEY`、`sk-[A-Za-z0-9]{16,}`、`X-ZT-Key:` 的行替换为 `***` | 审计对象要原样，事故对象（误贴的 apikey）要抹掉 |
| 是否导出 | 本期不给导出按钮/接口 | 导出会把私有上下文搬出可控边界；需要时按「一次一授权」另立接口 |
| 正文保留 | 30 天（§5.3） | 覆盖「上周那轮为什么这么干」的排查窗口，控制库容；元数据永久保留 |
| 日志级别 | listener 侧失败日志只记 `run_id/session/variant/error`，**不打正文**；服务端访问日志同样不打 body | 日志一旦带正文，保留期就被日志系统接管了 |

## 12. 模板管理：分期与理由

owner 要「一套 prompt 管理系统」，但**「能看」和「能改」是两个风险量级**：改模板会同时改变所有 agent 的行为，
且 prompt 是模型行为的唯一输入，出错的表现是「agent 干蠢事」而不是「接口 500」。所以分四步：**P0/P1 只读审计 → P2 只读模板 + 影子渲染 → P3 下发 + 灰度 → P4 编辑与版本治理**（与 §13 的阶段号一致）。

「统一管理入口」在这个设计里分三层，别指望一步到位：

| 层 | 是什么 | 哪一期 |
|---|---|---|
| 拼装入口 | `PromptSection` + `render()`：正文只能由 `render` 生成，段来源写进 `SECTION_SOURCES` 常量 | P0（§7） |
| 存储入口 | `run_prompt`：所有「发出过什么」只从这张表读，不再读本机文件 | P0（§5） |
| 治理入口 | `wake_prompt_template`：可编辑、可版本化、可下发、可回滚 | P2 起（下表） |

前两层做完，prompt 就已经「有唯一入口」了——只是入口是只读的。第三层才是 owner 想象里的「管理系统」，
也是唯一有能力把全平台 agent 一起改坏的一层。

### P0 / P1：只读审计（本文主体）

- 服务端只存「发出去的东西」，不认识模板语法，不参与拼装。风险：低（纯旁路，失败不阻断）。
- 价值：owner 不用登机器，立刻解决「看不到」这个高频问题。

### P2 模板注册表（只读 + 影子渲染）

- 新表 `wake_prompt_template(key, version, body, status, notes, created_by, created_at)`，`body` 用占位符
  （`{{section:who}}` 等，与 §7.2 的 key 一一对应）。
- **影子渲染**：服务端拿已入库的 `sections`（都是文本块）离线渲染一遍候选模板，出「如果按这版模板，本轮会拼成什么」的 diff，
  **不参与实际发送**。这一步把「模板语法够不够表达现在的结构」「渲染有没有丢段」在零风险下验证完。
- 风险：低。成本：中（多一张表 + 一个渲染函数 + 一个对比视图）。

### P3 下发 + 灰度

- `POST /wakes/claim` 响应追加 `prompt_template: {key, version, body}`；listener 用它渲染，**任何一步失败回落内置模板**
  （未知占位符、缺段、渲染后长度异常），并把 `template_rendered`/`template_version` 一起上报。
- 灰度按 agent 白名单（`wake_policy` 或 agent 列），先 1 个非关键 agent → 一个比赛 → 全量；回滚 = 关白名单。
- 硬约束（写进验收）：①渲染失败必须回落且**不报错到交易链路**；②模板版本随快照存进 `run_prompt`，保证历史可复现；
  ③listener 低于含 `prompt_template` 能力位时不发（服务端按 capability 判断，不猜版本号）。
- 风险：中高（直接改行为）。成本：中高。

### P4 编辑 UI + 版本治理

- 后台模板编辑页（草稿/发布/归档）、版本历史、审批人、比赛级绑定（与 `contest.prompt_version` 的参赛通知区分开）、
  发布前强制「影子 diff 预览」。
- 价值：owner 能自己调 prompt；风险：需要审批与灰度兜着，否则一人改坏全平台。

> 建议：**P1 先上，P2 视 P1 的使用情况再定**。若 P1 上线两周后 owner 仍觉得「看得到但改不了」是痛点，再开 P2；
> 不要因为「一套管理系统」听起来完整就一次性做到 P3。

## 13. 分阶段落地清单

| 阶段 | 改动文件 | 验收标准 | 预估 | 依赖 |
|---|---|---|---|---|
| **P0-a 数据层** | 迁移 `20261234_prompt01_run_prompt`；`backend/app/agent/infrastructure/models.py`（`RunPrompt`）；`docs/data-model.md` agent 节 | `alembic upgrade head` 通过；`pytest backend/tests/test_agent_prompt_store.py`；`check_docs.py` 0 error | 0.5 人日 | — |
| **P0-b 上报接口** | `backend/app/agent/api/routes.py`（`POST /agent/prompts`）；用例 `backend/app/agent/application/prompt_report.py`；`backend/app/agent/domain/prompt.py`（`PromptSnapshot` 值对象）；能力位 `prompt_audit`（`backend/app/agent/listener/__init__.py`） | 同键重复上报只留一条；sha/字数由服务端算；sections 非法时保留正文；agent key 不匹配 401；接口不影响任何既有响应 | 1 人日 | P0-a |
| **P0-c listener 结构化 + 上报** | `backend/app/agent/listener/prompt.py`（`PromptSection` / `build_*_sections` / `render`）；`backend/app/agent/listener/daemon.py:1115-1145`（改调 sections、把轮换的 `handoff` 作为独立段 append、拼完再上报）；`backend/app/agent/listener/client.py`（`report_prompt`，3s 超时 + 1 次重试 + 全包 try） | 旧测试全绿；新增「改造前后正文字节相同」对比测试；轮换轮分段区间不重叠且覆盖正文实质内容（含 `handoff`）；断网跑一轮：交易照常、日志一条 warning、无异常栈 | 1.5 人日 | P0-b |
| **P0-d 读侧 API + 权限** | `backend/app/identity/domain/permissions.py`；迁移（角色加权限码）；`backend/app/agent/api/admin_prompt_routes.py`（列表/详情/diff）；`backend/app/main.py` 注册；`docs/api-reference.md`、`docs/admin-console.md` §3.2 | 无权限 403；列表不返回正文；详情写 `admin.prompt.read` 审计；diff 段级对齐（含 full vs resume） | 1 人日 | P0-a |
| **P0-e 前端只读页** | `frontend/src/pages/admin/AdminAgentsPage.tsx`（Prompt tab）；`frontend/src/lib/admin-api.ts`；`frontend/src/lib/labels.ts`（段来源中文名/变体）；`docs/admin-console.md` | `npm run typecheck` + `build`；手机宽度不破版；老 listener/无分段/正文截断三态都有明确表现 | 1.5 人日 | P0-d |
| **P0 合计** | — | — | **≈5.5 人日** | — |
| **P1 保留期 + 会话时间线** | 调度任务 `agent-context-cleanup`（`docs/collection-schedule.md` 登记，item 243 S5 已落地）；`prompt-sessions` 端点 + 前端时间线（S2/S4） | 30 天外正文清空/截断，元数据保留；dry-run 默认开；时间线能对上 `/new` `/resume` 审计 | 2 人日 | P0 |
| **P1.5 fallback 回写 + owner 侧** | `daemon.py` transport 回调 → 二次上报 `fallback=true`；`/api/v1/my/agents/{id}/prompts`（`UserDep` + `GetMyAgent`） | 退回全量的轮次页面标「全量(退回)」；owner 只能看自己的 agent（越权 404） | 1.5 人日 | P0 |
| **P2 模板注册表 + 影子渲染** | 新表 + `backend/app/agent/application/prompt_template.py`（渲染器）+ admin 预览端点/页面；`docs/prompt-management.md` 补 P2 细节 | 影子 diff 能跑通现有 9 段（含 `handoff`）不丢段；不改变任何实际发送 | 3 人日 | P0 |
| **P3 下发 + 灰度** | claim 响应扩字段；listener 渲染 + 回落；白名单开关；上报 `template_version` | 渲染失败自动回落且无异常；灰度开关能一键回滚；历史快照带模板版本 | 4~6 人日 | P2 |
| **P4 编辑 + 版本治理** | 后台模板编辑/发布/审批/比赛绑定 | 发布前强制影子 diff；回滚到任一版本 | 4 人日 | P3 |

## 14. 最小路径：先做哪一步

**P0-a → P0-b → P0-c → P0-d → P0-e，≈5.5 人日，做完 owner 的问题就消失。**

理由：owner 现在要确认 prompt，唯一办法是登上 agent 的机器，在启动目录的 `.arena-runs/agent-<id>/runs/<session>/prompt.md`
里翻（默认 workdir 就是 `Path.cwd()/.arena-runs`，`backend/app/agent/listener/daemon.py:183`）；
每问一次就得重复一遍这个动作（这就是「重复噪音」）。P0 把「发出去的东西」搬进库并给一个按轮次看的只读页，
之后 owner 自己看，不再需要人来转述。它同时是后面所有阶段的地基：模板影子渲染要 `sections`、灰度要 `template_version`、
比赛审计要「那轮到底发了什么」，全都要先有这条快照。

> 如果 owner 说的「重复噪音」指的是**同一事件反复唤醒 agent**（而不是反复来问 prompt），那属于 item 218 的
> 规则唤醒合批（`turn-run-{run.id}`），不在本文范围；本文只保证那批落地后 `run_prompt.batch_id` 能立刻接上。

## 15. 未决与风险

1. **正文体积上限**：65536 字符是拍的。若真实存在「desk watchlist 100 只 + 长笔记」的超大 prompt，需要按 P0 上线后的分布再定；
   截断策略宁可丢尾段，也不能丢正文（正文是审计主体）。
2. **`fallback` 回写依赖 transport 回调解**：P1.5 才做；在此之前「续用行」可能实际被退回全量，页面文案必须写成「选中的变体」而不是「实际发送」。
3. **`sections` 与正文可能漂移**：区间由 listener 给，服务端只校验边界。若日后有人手工改正文（不会有），页面会切错段——接受，校验兜住越界。
4. **多 agent 同机**：`runs/<session>` 目录按 agent 分，上报按 agent key 鉴权，不需要额外隔离；但同一台机器跑多个 agent 时
   `--workdir` 共享，`workdir_changed` 的判定要按 agent 目录算（listener 侧已有 `workdir_key`）。
5. **时区**：`reported_at` 存 timestamptz，页面按北京时区渲染（`to_beijing_iso`）。不要用「本地时间字符串」进库。
6. **不做的事**：不把 prompt 当聊天记录渲染（`docs/chat-ui.md` 是另一回事）；不提供按 prompt 全文检索（P1 不做，正文是自由文本，
   全文索引会把库容翻倍；真要查先按 origin/时间/agent 缩小再读）。

## 15.1 实现注记（item 221，2026-11-25）

- **逐字节一致**：`build_prompt_sections` / `build_resume_sections` + `render()` 拼出的字符串与改造前
  `build_prompt` / `build_resume_prompt` 完全一致，用 `backend/tests/prompt_golden.json` 的 5 个场景
  （交易/非交易、授权 full/held、有/无 owner notes、多指令、recent 截断）对 sha256 校验。
- **handoff 的换行**：改造前 daemon 是 `f"{build_prompt(...)}

{handoff}"`，而 `build_prompt` 末尾本身
  已有两个换行，所以 closing 与 handoff 之间实际是 4 个换行。为不改变 agent 看到的字节，daemon 仍先
  `render(full_sections)` 再拼 handoff，然后把 `PromptSection(key="handoff", ...)` 追加进上报用 sections；
  `section_spans()` 按 `content.find(text, cursor)` 重新定位区间，因此 4 个换行不会导致分段错位。
- **审计对象类型**：详情接口按 `action=admin.prompt.read` 落审计，`subject_type` 复用已登记的 `agent`
  （`subject_id=agent_id`，`detail.prompt_id`）。原因：`prompt` 尚未进入前端 `labels.ts` 的审计枚举，
  本片按任务约束不改前端；后续前端补枚举后可切回 `prompt`。
- **迁移验证**：共享开发库账号无 CREATEDB 权限，未在公共 schema 执行 `upgrade`。验证方式是在同库建
  一次性 schema `item221_tmp` + 桩 `admin_role`，`alembic stamp 20261233_runfail01` 后 `upgrade head`，
  检查 24 列与 5 个索引，再 `downgrade 20261233_runfail01` 并 drop schema；公共表数据未动。
- **上报失败**：listener 每条独立 try/except，`ArenaClient.report_prompt` 3s 超时、失败重试 1 次，仍失败
  `logger.warning("prompt 上报失败 run=... variant=...")` 后继续 spawn；服务端只做落库，不参与风控、不写审计。
- **能力位**：listener `CAPABILITIES` 加 `prompt_audit`，版本 0.7.0；读侧用 `bridge_channel.capabilities`
  三态区分「旧 listener / 上报失败 / 无分段」。

## 15.2 实现注记（item 227，2026-11-25）：prompt 分两层，静态段走 system 通道

- **为什么做**：listener 每轮把六段 markdown 拼成一份，整份当**用户消息**交给 agent（CLI 是
  `claude -p <prompt>`，ACP 是 `session/prompt` 的文本块）。`--append-system-prompt` 从没用过，
  `agentCapabilities.sessionCapabilities.systemPrompt` 也从没读过——所以「你是谁」「你能用什么工具」
  「收尾契约」这三段跨唤醒不变的文字，每轮都在用户消息里重念一遍。
- **分层**（只按段 `key` 切，不复制渲染逻辑）：static = `who` / `tools` / `closing`；
  dynamic = `situation` / `memory` / `recent` / `owner_notes` / `current_config`，交接卡（`handoff`）也算 dynamic。
  `prompt.split_prompt()` 返回 `PromptSplit(full, static, dynamic, sections)`，`split_sections()` 是
  只看段列表的版本（daemon 上报时用它算 static 字数）。
- **为什么不把 static + dynamic 拼回用户消息**：改造前段顺序是 who→situation→tools→memory→recent→
  owner_notes→closing，static 与 dynamic 是**交错**的，任何「先 static 再 dynamic」的拼接都会改变字节。
  所以 inline 路径仍然用 `render(full_sections)`（旧输出原样），只有确实走了 system 通道时，用户消息
  才换成 `dynamic`。**探测不到能力的客户端，看到的东西和改造前逐字节相同**——这条比「段顺序更整齐」重要。
- **能力探测与降级**统一在 `prompt.system_prompt_channel(mode, capable, static_text, channel_when_capable)`：
  - `ARENA_PROMPT_SYSTEM=auto`（默认）：有能力就给通道名，没能力给 `inline`；
  - `off`：永远 `inline`（等价旧行为，回滚开关）；
  - `force`：没能力直接抛 `PromptSystemUnavailable`，本轮失败（只给排查用，正常别开）；
  - static 段正文长度 ≥ 20000 字：**不管什么模式都退回 inline**，并写一条
    `system 段超长（N 字，上限 20000），本轮退回用户消息` —— static 是常量，涨到这么大只可能是有人往里塞了动态内容。
- **CLI 路径**：`runner.CliPreset.system_prompt_flag` 是唯一的能力位。`claude` 填
  `("--append-system-prompt",)`，`codex` / `qwen` / `dsh` / `workerbuddy` 留 `None`（没有稳定公开入口）。
  flag 追加在 `command` 末尾，`--resume` 那条命令走同一个 `CliTransport.run`，所以首次与续用都带。
  非 inline 时 `--append-system-prompt` 拿 static，stdin 只拿 dynamic。
- **ACP 路径**：`initialize` 结果里 `agentCapabilities.sessionCapabilities` 有 `systemPrompt` 键、且值不是
  `None`，就按 append 尝试（item 227 收尾，2026-11-25 放宽）。真实广播有两种：`codex-acp` 2.11.0 是
  `{"systemPrompt": {}}`（空对象、没有 `mode`——能力键存在即认这个参数，它的校验器只接受 `mode:"append"`，
  真机探针已证明收到 append 后 system 文本生效）；`claude-agent-acp` 是
  `{"systemPrompt":{"mode":{"override":{}}}}`（只广播 override，但实测接受 append；**绝不用 override**，
  它会顶掉 agent 自带的 preset）。`mode` 是字符串/数组等认不出的形状也保守发 append，只在日志写一条
  「systemPrompt 能力形状未知」；没有这个键或值是 `None` 才降级 inline。**systemPrompt 只在 `session/new`
  注入一次**：`systemPrompt: {"mode": "append", "content": [{"type": "text", "text": static}]}`；static 为空时
  **不发**（空 content 会被 adapter 判 `invalidParams`）。带上去被 adapter 拒（`_AcpRpcError`）时先 pop
  再重试一次，仍不行就本轮 inline，并在日志写「session/new 拒收 systemPrompt」——**任何协议错误都不让这
  一轮失败**。`--exclude-dynamic-system-prompt-sections` 不用，保持 preset 默认。
- **为什么复用轮一个字节都不发**：会话里的 system 段在 `session/new` 那次就固定了，`session/load`
  再发一遍会让服务端的前缀缓存**整段失效**（对话前缀从第一句就变了），而内容其实没变——纯亏。
  所以复用轮 `session/load` 不带 `systemPrompt`，`session/prompt` 也从不带，通道记 `reused`。
  CLI 每轮新进程、绕不开每次都带 `--append-system-prompt`，那就把**文本本身**固定住：static 段只由
  角色骨架（`who`）/ 工具表 / 收尾契约决定（item 267-S1：mandate 与 brief 已移出，见 §15.5），
  不含时间、run id、会话号（`test_static_prompt_is_deterministic` 钉死）。
- **system 段变了就换会话**：（item 273 S1 起这段换成 `rebuild_key`，见 §15.6；下面是当年的形状）static 的指纹 `prompt.static_fingerprint(text)`（sha256 前 12 位）跟着会话记录走——
  ACP 存在 `acp:<cli>` 紧凑 JSON 的 `sh` 字段，CLI 单独存在 `sh:<cli>` 键（裸键只放纯会话号，前端/服务端
  按纯字符串读）。每轮唤醒先比指纹：相等 → 复用、不注入；不等 → **不 resume，直接新开会话并注入**，并在
  本轮 progress 写「system 段变更（old→new），已换新会话」。老记录没有 `sh` 时按不一致处理（换一次会话），
  不能把「上一轮的旧 system 段」当成一致继续用——那会让 agent 带着旧契约跑。
  progress 只在有 `batch_id` 的轮次可见（唤醒轮没有对话消息，进度只落日志）。
- **审计**：`run_prompt` 加 `system_channel`（`inline` / `cli_flag` / `acp_session_new` / `reused`）
  与 `system_chars`（进 system 段的字数；`inline` 与 `reused` 都记 0——前者没进 system，后者本轮没注入）。
  两列都 nullable：`null` = 老 listener 没上报，
  **不等于 inline**，页面据此不渲染徽章而不是画成灰色的「inline」。迁移
  `20261235_sysprompt01_run_prompt_system_channel`，`down_revision="20261234_prompt01"`，只加列。
- **验证**：`backend/tests/test_prompt_system_channel.py` 钉六件事——①未探测到能力时 inline 输出与改造前
  逐字节一致（复用 `prompt_golden.json`）；②ACP 有能力时 `session/new` 带 `systemPrompt.mode == "append"`
  且内容等于 static；③capability 缺失 / `systemPrompt: None` 才不带 `systemPrompt` 且本轮不报错（`mode` 是
  字符串等「形状未知」的按 append 尝试并留日志；adapter 真拒收时 pop 重试、本轮记 inline 且日志有「拒收」）；④`ARENA_PROMPT_SYSTEM=off`
  永远 inline；⑤`claude` preset 带 `--append-system-prompt`，其余不带；⑥static 超 20000 字退回 inline 且日志有记录。
  `backend/tests/test_prompt_static_hash.py` 再钉四条：复用轮 `session/load` 不带 `systemPrompt` 且通道为
  `reused`；static 改一个字符 → 换新会话、重新注入、progress 有说明；CLI 两次唤醒的 system 文本逐字节相同；
  老记录没有 `sh` 按变更处理。
- **未做 / 风险**：①CLI 路径下 codex / qwen / dsh 没有 `--append-system-prompt` 入口，保持 inline
  （codex 走 ACP 时已有 system 通道）；②`force` 只用于排查，开了等于让不支持
  的客户端本轮失败；③static 段预算不做内容裁剪（只守住 20000 字上限），超了先查是谁往里加东西；
  ④老 listener 不上报 `system_channel`，页面显示为空，不代表当时是 inline；
  ⑤换会话会丢一次对话上下文（代价是 agent 不会带着旧契约跑），指纹只覆盖 static，dynamic 变了不换会话。

## 15.3 实现注记（item 243 S1a + S1b，2026-11-26）：静态段彻底不随授权变 + CLI 会话 id 落库

- **根因（S1a）**：`prompt._tools()` 里混了一句随 `access` 变的 `order_place` 说明——
  `held` 时是「本次 held：owner 开了「自动执行」才能在连续竞价内下……」，`full` 时只有
  `` `order_place` ``。于是同一 agent 的 `static_hash` 每换一次唤醒来源就翻转（owner 发言
  `human:N` → `full`，下一条平台事件 → `held`），续用闸判「system 段变更」→ 放弃复用、
  `session/new` 重发全量。线上实测（2026-11-25~26，2 个 agent、63 行 `run_prompt`）15 次
  全量里 **10 次**是这条，占已发送轮次的 1/4。
- **改法**：`_tools()` 只留工具名（``- 动作：`order_place` `order_cancel` `watch_create` `watch_cancel` ``），
  那句 held 限制挪进 `_situation()` 的 `elif ctx.access == "held":` 分支（该分支本来就在讲
  「当次授权」，是它该待的地方）。**静态段从此只由角色/mandate/工具表/收尾契约决定**
  （item 267-S1 又把 mandate 与 brief 移出必稳段，见 §15.5），
  `test_static_section_ignores_wake_access` 钉死「human/full 与平台/held 的 static 逐字节相同」，
  同时钉死「授权差异仍出现在 dynamic 里、`risk.autoexec_disabled` 不能丢」。
- **一次性成本**：static 变了，部署后每个 agent 第一次唤醒会换一次会话（`session/new` + 全量）。
  这是预期行为，不是回归——不换反而说明指纹没生效。`backend/tests/prompt_golden.json` 里
  `trading_held_full_context.full` 的 sha256 因此变化（`aac9c618…` → `90a1d8cd…`），其余四个
  case 逐字节不变。
- **可观测（S1b）**：`run_prompt` 加 `context_session_id text NULL`——**本轮实际使用的 CLI 会话 id**：
  ACP 是 `session/new` 返回的 `sessionId` 或 `session/load` 复用的那个 id，CLI 是 `--resume` 的 id，
  没有会话（inline / 首轮 CLI 还不知道自己的会话号）就是 NULL。数据来源是传输层回调
  `SystemPromptState(channel, context_session_id, load_failed)`——它本来就在 spawn 之前把
  「这一轮走了哪个 system 通道」报给 daemon，会话 id 是同一时刻的同一份事实，所以扩这个回调
  而不是新加一条上报路径。索引 `(agent_id, context_session_id, ingested_at DESC)` + `(batch_id)`：
  前者给「按 CLI 会话分组」的聚合，后者给「按合批 join `chat_message` / `agent_conversation_events`」。
  迁移 `20261238_ctxsession01_run_prompt_context_session`，`down_revision="20261237_watchprice01"`，只加列 + 索引。
- **`session_info.load_failed`**：`session/load` 失败回退 `session/new` 时置真（`acp/transport.py` 的
  `except (_AcpRpcError, AcpProtocolError, AcpAdapterExited, OSError, ValueError)` 分支）。它和
  「判定换会话」是两回事：前者是会话接不上，后者是主动换。不分开就算不出真实回退率。
  `session/load` 超时（`AcpReuseTimeout`）**不置真**——那条路径会 kill 进程重跑，走的是另一条分支。
- **老行不回填**：历史 `run_prompt` 只有 `session->>'prefix'` 的 8 位前缀，凑不出完整 id；拿前缀
  当 id 会让「两个不同会话」看起来是同一个，比「不知道」更坏。读侧默认不把它们列进会话列表（`include_ungrouped=true` 才见「未分组」桶）。
- **验证**：`backend/tests/test_prompt_static_hash.py` 新增三条（授权无关的 static 哈希、有会话时
  `context_session_id` 两轮都是同一 id、inline 轮落 NULL）；`test_prompt_system_channel.py` 在复用轮
  与 load 失败回退轮各断言 `context_session_id` / `load_failed`；`test_prompt_report_contract.py`
  的字段契约集合加 `context_session_id`。

## 15.4 实现注记（item 243 S5，2026-11-26）：保留期清理落地 + dry-run 默认开

- **代码**：领域规则 `app/agent/domain/context_cleanup.py`（保留期口径、UTF-8 截断、
  `PURGED_AT_KEY`）；用例 `app/agent/application/context_cleanup.py`（`PurgeAgentContext`，
  分批 + 游标 + dry-run + 审计）；adapter `app/agent/infrastructure/context_cleanup_repository.py`
  （`SqlContextCleanupRepository`）。调度注册在 `app/main.py` 的 `scheduler.add_daily_job("agent-context-cleanup", time(4, 10), ...)`。
- **配置**（`backend/app/core/config.py`，环境变量同名大写）：`AGENT_CONTEXT_RETENTION_DAYS=30`、
  `AGENT_CONTEXT_CLEANUP_DRY_RUN=true`、`AGENT_CONTEXT_CLEANUP_BATCH_SIZE=500`、
  `AGENT_CONTEXT_TOOL_RESULT_MAX_BYTES=8192`。
- **SQL 语义**：`run_prompt` 一条 `UPDATE ... SET content='', truncated=true, sections=<只留 key/title/source>,
  session = session || {"purged_at": ...} WHERE ingested_at < cutoff AND content <> ''`；
  tool_result 先按 `kind='tool_result' AND jsonb_typeof(payload->'content')='string' AND
  octet_length(payload->>'content') > 8192 AND created_at < cutoff` 取 id，逐行取 payload 在 Python
  按 UTF-8 字节截断后 executemany 写回（SQL 切不干净多字节字符）。两表都**不 DELETE**。
- **不新加列**：清理时间写在现有 `session` JSONB 的 `purged_at` 键，读侧
  `prompt_audit._prompt_brief` 提成顶层 `purged_at`。共享开发库没有（也不需要）迁移；
  没有 `alembic` 变更。
- **批次与幂等**：扫描谓词排除「正文已空 / 已截断」的行，keyset 按 id 前移；`batch_size` 同时是
  单批扫描上限与单批 UPDATE 上限。重跑时两张表的 `hit` 都是 0。
- **可观测**：每次运行一条 `logger.info` + 一条审计 `system.agent_context.cleanup`，detail 含
  `retention_days/cutoff/dry_run/batch_size/tool_result_max_bytes` 与每张表的
  `scanned/hit/processed/batches/skipped_batches`。dry-run 时 `processed=0`、`skipped_batches=batches`。
- **真库现状（2026-11-26，只读统计，未执行清理）**：`run_prompt` 共 64 行、最老 2026-11-25，
  30 天命中 `0`；`agent_conversation_events` 共 4722 行、最老 2026-11-20，30 天命中 `0`；
  其中 `tool_result` 945 条、正文超 8KB 的 15 条（满 30 天后会被截断）。当前库龄不足 30 天，
  所以 dry-run 的计数会全是 0——这是预期，不是任务没跑。
- **验证**：`backend/tests/test_agent_context_cleanup.py`（dry-run 不写、分批游标、幂等、UTF-8 边界）
  + `test_agent_context_cleanup_db.py`（真库：正文真空了、sections 去区间、元数据全留、tool_result
  截到 8KB、未超期不动、重跑 0 行、批次上限生效）。真库用例用探针 agent `993711` + 固定 `now`
  限定范围，不碰共享库里的真数据。

## 15.5 实现注记（item 267-S1，2026-11-27）：prompt 三层分层 + 按角色组装

设计稿 `docs/design/wake-cost-and-dynamic-prompt.md` §4.2/§4.3。目的不是「少写几个字」，而是让**同一角色的
静态前缀在两种事件类型、两种 `access` 下逐字节不变**——前缀缓存命中（每次省约 2.4 万 token）与
「改角色不触发会话重建」（每次省约 18 万 token）都靠这条。

- **三层归位**（**已被 item 273 S1 取代**：11 段全进 system、判据换 `rebuild_key`，见 §15.6）：必稳 = `who` / `tools` / `closing`（仍在 system 通道，参与 `static_fingerprint`）；
  半稳 = `role`（角色设定）+ `playbook`（这一轮怎么打），跟用户消息走、不进指纹；
  动态 = `situation`（含授权块）/ `owner_notes` / `delta`。
- **`who` 只剩身份骨架**：一句身份 + 一句权限口径（「以 mandate 为准，越权会被拒单，不要自己推算」）。
  brief / 风格 / 持有周期 / 打法约束 / mandate 数字全部搬进 `role` 段——调一次额度不再换会话。
- **`EVENT_PLAYBOOKS`**（`backend/app/agent/listener/prompt.py`）：8 类事件各一段「先看什么、什么时候不动手」，
  按 `event_type` 精确匹配 → 域前缀（`risk.*` / `trading.*` …）→ `default`。模板是常量，同类事件逐字节相同。
- **角色档位 `prompt_profile`**（`backend/app/strategy/domain/role_profile.py` 的 `default_prompt_profile(kind)`）：
  `{sections, max_chars, playbooks, lite}`。`sections` 只筛可选段，`who` / `tools` / `closing` 由
  `resolve_prompt_profile` 强制放回（收尾契约与权限口径不可被配置掉）；`max_chars`（默认 4000，0 = 不限）
  只截半稳两段，先截角色再截打法，并留截断标记；`playbooks` 覆盖同名事件模板。
- **下发链路**：`/agent/me`（`backend/app/identity/api/routes.py`，不是设计稿写的 `agent/api/routes.py`）
  新增 `prompt_profile` 与它的平铺副本 `lite_profile`；`daemon._context` 读进 `WakeContext.prompt_profile`
  再交给 `split_prompt`。`role` 表**没有** prompt_profile 列，S1 不写迁移，只按 kind 下发代码默认值；
  老服务端不回这两个键 → `resolve_prompt_profile({})` 七段全开，信息量与改造前一致。
- **lite 档位**：`default_lite_profile(kind)` 给出 `{enabled, event_types, max_per_day, max_output_chars}`，
  默认只接 `agent.proactive_glance`，复盘角色默认关（`_LITE_DISABLED_KINDS`）。**执行路径不在本片**（S3/S4）。
- **行为变更（合并后必读）**：段结构与静态段字节都变了 → 重启 listener 后每个 agent 换一次会话
  （`session/new` + 全量，约 18 万 token/agent）。这是预期的一次性成本，选收盘后重启。
  `backend/tests/prompt_golden.json` 五个 case 的 `full` 重生成；`resume` 一字未变（半稳段不进 resume）。
- **验证**：新增 `backend/tests/test_prompt_layering.py` 15 条——同角色 × 4 组（`rule:limit_up`/held、
  `human:directive`/full、`agent.proactive_glance`/held、`schedule.pre_plan`/full）static 逐字节相同且指纹相同；
  改 brief / 风格 / 打法 / mandate 后指纹不变（动态变）；`who/tools/closing` 里不含 access、角色文本、mandate 数字；
  必留段在最小 profile 下仍出现；半稳截断不碰必稳段；打法模板按事件类型切换。全量门禁与输出见 `docs/changelog.md`。

## 15.6 实现注记（item 273 S1，2026-11-27）：system 组装 12 段 + `rebuild_key`

设计稿 `docs/design/system-prompt-composition.md` §8 S1。目标：agent 一醒来就知道「我是谁、给谁打工、
有多少钱、在比什么赛、能干什么、订阅了什么、边界在哪」，这些**全部进 system**，session 内一次组装、
之后逐字节不变（前缀缓存）；**要不要重建**改由 `rebuild_key` 判，不再看静态文本。

- **12 段**（`backend/app/agent/listener/prompt.py` 的 `PROMPT_SECTION_KEYS`，顺序即渲染顺序）：
  `platform` → `who` → `owner` → `competition` → `role` → `playbook` → `capabilities` →
  `workspace` → `tools` → `subscriptions` → `config` → `closing`。
  `STATIC_SECTION_KEYS = frozenset(PROMPT_SECTION_KEYS) | {"room"}`（`room` 是群聊轮的
  条件静态段，不进角色档位白名单，见下条）；
  `DYNAMIC_SECTION_KEYS` = `situation` / `market_stream` / `event_delta` / `config_delta` /
  `capital_delta` / `owner_notes` / `handoff`（后四个是 S2/S3 的预留键）。标题全部去编号。
- **`owner` / `competition` / `room` 是条件段**：没有快照（`room` 是 payload 没有 `room_id`）
  就整段不出现（连标题都没有），不硬凑。`room` 段紧跟 `owner`，内容只有房间名 / 成员 / @ 规则 /
  群聊规则；本轮消息与「谁 @ 了我」走动态段（`_room_event_lines`）。
- **`competition` 不新造规则文案**：直接读 `contest.prompt_text`（版本化快照，`prompt_version` 一起渲染），
  一级标题去掉、`##`→`####` 嵌入；无 active 参赛返回空串；多赛事按 `(start_date, contest_id)` 排序，
  超 8 场只展开最近 8 场 + `contest_list` 指针；`ContestEntry.account_id` 映射坏了记 gap 行（不静默丢一场）。
- **数据来源**：`GET /api/v1/agent/environment`（`backend/app/identity/infrastructure/agent_environment.py`
  的 `environment_snapshot`，只组装时调一次）给 owner / 本金池 / 比赛账户 / 订阅 / 配置；
  `GET /api/v1/agent/environment/rebuild-key`（`contest_rows`，轻查询，不读 `prompt_text`）每轮调。
  后者仅返回 `competition_signature`，避免每轮把规则全文搬一遍。
- **`rebuild_key`**：`rebuild_fingerprint(me, competition_signature, room_sig)` = 对
  `{v, role, role_kind, trading_enabled, capabilities, mandate, local_tools_allowed, allow_web, permission_mode,
  owner_user_id, competition, room, sections, max_chars}` 做 `json.dumps(sort_keys)` 后 sha256 前 12 位。
  `permission_mode` 是本轮生效档位（默认 full / 显式档位 / DSH 空）；改档位或 source 变即重建会话，
  不当提示词执法内容（真实执行在 ACP adapter）。`PROMPT_BUILD_VERSION` 当前 13（2026-12-18 加
  `WORK_PRINCIPLES`），段结构再变就 +1。
  `room` 是 `room_prompt_signature(payload)`：`(room_id, room_name, sorted(members))` 哈希，
  DM / 交易轮为空串；换房间 / 改名 / 成员进出 → 重建（2026-12-04，`PROMPT_BUILD_VERSION` 5→6）。
  **不含** brief / 打法文案 / 订阅 / 盯盘 / 净值名次——这些变只通知（S2a），不重建（owner 拍板：
  不为文案更新扔掉 18 万 token 前缀缓存）。`PROMPT_BUILD_VERSION = 6`，段结构再变就 +1。
- **`competition_signature`**：每场取 `(contest_id, account_id, account_name, prompt_version)`，
  按 `(contest_id, account_id or 0)` 排序后哈希；无参赛 = 空串。报名 / 退赛 / 结算 / 换比赛账户 /
  规则升版 → 签名变 → 重建；赛事改名、净值名次资金变 → 不变。
- **会话记录**：`SessionRecord.static_hash` → `rebuild_key`，紧凑 JSON 键 `"sh"` → `"rk"`，
  CLI 裸键前缀 `sh:` → `rk:`；`decode_record` 读 `data.get("rk", data.get("sh", ""))`——老记录存的是
  静态文本哈希，算法不同必然不相等 → **每个 agent 首次唤醒换一次会话**（预期的一次性成本）。
- **续用不再发静态段**：`build_resume_sections` 只发 `delta` + `owner_notes`（含 `closing` 也不发了，
  它在 system 里）；`handoff` 仍由 `daemon.py` 追加。
- **验证**：`backend/tests/test_prompt_layering.py`（22 条：`rebuild_key` 跨唤醒来源稳定、权限/账户/参赛变必重建、
  文案与订阅变不重建）、`test_prompt_environment_sections.py`（19 条：条件段、排序截断、坏映射记 gap、
  签名口径）、`test_prompt_rebuild_key.py`（12 条，替代已删除的 `test_prompt_static_hash.py`）、
  `test_prompt_system_channel.py` / `test_acp_session_reuse.py` / `test_listener.py` / `prompt_golden.json`
  同步重生成。`python scripts/check_docs.py` 0 error。
- **未做（后续片）**：S2a（`agent.config_changed` 事件 + `config_delta`）、S2b（资金/比赛事件 + `capital_delta`）、
  S3（`event_delta` / `market_stream` 拆分）、S4（silent 行为）、S5（`run_record.summary`，本期不做）。
- **已知风险**：①`playbook` 按事件类型取模板但仍属 system，复用的会话看到的是**首次组装那轮**的打法模板
  （设计稿 §3.6 的既定取舍：不为文案换会话，S3 由 `event_delta` 纠正）；②`competition` 段会把规则全文带进
  system（单场 >4000 字截断），赛事多的 agent 首次成本更高；③老 listener 不认识新端点 → 三个新段缺席，
  prompt 仍可跑（`_owner_lines` / `_competition` 空串）。

## 16. 参考

- 唤醒链路与 prompt 拼接：[agent-wake-flow](agent-wake-flow.md) §4
- 记忆分层（prompt 第四段读什么、plan/agenda 为什么不在 prompt 里）：[agent-memory](agent-memory.md)
- listener 结构、成本与 outbox 范式：[agent-listener](agent-listener.md)、[cost-budget](cost-budget.md)
- 后台权限点与页面约定：[admin-console](admin-console.md) §四、§六
- 参数命名 / 分页 / 单位：[standards/api-contract](standards/api-contract.md)
- 审计与可观测：[observability](observability.md)、[security](security.md)
- 角色闸门（非交易角色的 prompt 分支）：[role-kinds](role-kinds.md)


## 17. 2026-12-30 更新：v15 / 契约 2.3 单轨

- `PROMPT_BUILD_VERSION = 15`、`PROMPT_CONTRACT_VERSION = "2.3"`（要求 listener 2.3.0+）。
- 删除 `config_delta` 动态段与 `_config_delta_text`；配置以每轮 `current_config` 为唯一权威值，软配置变化不再靠增量块。
- `current_config` 压缩 brief 总预算并补充 mandate / 允许板块 / 允许打法 / 禁止；`role` 只保留交易边界指针。
- `tools` 动态段改成按分组摘要（完整工具名与参数在 MCP 工具定义/skill `references/tools-index.md`）。
- `unclosed_actions` 显示 `next_due_at`；`market_stream` 纳入 `agent_context_delivery` 去重；`agenda_list` 支持 compact/offset/include_closed/hint。
