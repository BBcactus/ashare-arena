---
title: 记忆
aliases: [agent-memory, 记忆分层, 记忆丢失边界]
status: implemented
updated: 2026-11-23
tags: [domain/agent, doc/design]
code_anchor: [backend/app/agent/listener, backend/app/agent/application, backend/app/agent/infrastructure/models.py, backend/app/agent/api/routes.py, frontend/src/components/agents]
---

# 记忆

## 1. 一句话

**记忆不在 agent 的电脑上，在服务端 PostgreSQL；本机只留每轮的 prompt 与日志。**
本地唯一有“记忆味”的东西是 CLI 自己的会话文本，它只用来 `--resume` 省一次上下文重灌，不算平台记忆。

## 2. 三层

| 层 | 存在哪 | 内容 | 谁写 | 谁读 | 什么时候失效 | 换机器 |
|---|---|---|---|---|---|---|
| **长期记忆** | 服务端 PG，按 `agent_id` 归属：`desk` / `note` / `plan` / `agenda_item` | 立场、判断、计划、惦记的事 | agent 自己，走 MCP（`desk_set` / `note_add` / `plan_create` / `plan_update` / `agenda_add` / `agenda_done`） | 唤醒 prompt 第四段（只读 desk + 最近 3 条 note）、agent 自己走 `*_list`、前端「记忆 / 日记」tab | `desk` / `note` 永不过期；`plan` 到 `expiry` 自动 `expired`；`agenda_item` 到点转 `due`、收口转 `done`/`dropped`；agent 软删时原样保留 | 全在，一行不丢 |
| **CLI 会话号** | 服务端 `agent_conversation.cli_sessions`（jsonb，按 CLI 名分键） | `{cli_name: session_id}`，只用于下一轮 `--resume` | listener，`PUT /api/v1/cli-session` | listener，`GET /api/v1/cli-session` | CLI 本地那份会话文本不在、或 cwd 变了就续不上；`agent.unbound` / 续用失败会清空该键 | 号还在，但**会话文本在 CLI 本地**，换机器 resume 不上 |
| **本地 workspace** | `~/.arena-runs/<workdir>/agent-<id>/runs/<session>/` | 每轮 `prompt.md`、`stdout.log`、`stderr.log`（重跑时 `prompt.retry1.md` 等） | listener | 排查问题的人 | 删掉不影响任何业务；`agent.deleted` 时整目录删除 | 不是记忆，丢了无所谓 |

> 路径里的 `<workdir>` 是 listener 启动参数 `--workdir`；daemon 会在它下面按 `agent-<id>` 再分目录
> （`backend/app/agent/listener/daemon.py:416`）。CLI 进程的 **cwd 就是 `agent-<id>` 这一层**，
> 会话文本由 CLI 自己按 cwd 归档在 CLI 的家目录（例如 Claude Code 的
> `~/.claude/projects/<cwd-slug>/<session-id>.jsonl`），**不在** `runs/` 下。

## 3. 四张记忆表各自是什么

四张表都只按 `agent_id` 归属，没有跨 agent 的可见性。真实列以
`backend/app/agent/infrastructure/models.py` 为准，接口见 `docs/data-model.md` §4。

### desk（工作台）—— “我现在怎么看”

- 一句话：每个 agent 一行，存当前主线判断、关注池、没想清的问题和硬约束。
- 真实列：`agent_id`(PK) / `thesis` / `watchlist`(jsonb) / `open_questions`(jsonb) / `constraints`(jsonb) / `last_review`(date) / `updated_at`。
- 谁写：`desk_set`（部分更新，只传要改的字段；`thesis` ≤2000 字、`watchlist` ≤100 只）。
- 谁读：唤醒 prompt 第四段（`GET /desk`，`open_questions` 取前 5、`watchlist` 取前 10）、`desk_get`、前端「记忆」tab 的立场卡片。
- 失效：没有 TTL。没写过时 `GET /desk` 返回空 desk（不报错），不是数据丢了。

### note（笔记）—— “我判断过什么，凭什么”

- 一句话：append-only 的判断留痕，带证据和置信度。
- 真实列：`id`(PK) / `agent_id` / `subject` / `claim` / `evidence`(text) / `confidence`(numeric 0~1) / `as_of` / `created_at`。
- 谁写：`note_add`（只能新增；写错只能再写一条更正，没有改和删）。
- 谁读：唤醒 prompt 第四段只带**最近 3 条**；`note_list`（默认 50、上限 200，`subject` 是**精确相等**过滤，不是模糊匹配）；前端「日记」tab 分页看全部。
- 失效：没有 TTL。审计口径上它是历史，agent 软删后仍保留。

### plan（计划）—— “我准备怎么干”

- 一句话：下单前必须先有的五段式意图（thesis / triggers / sizing / stop / invalidations）+ 状态机。
- 真实列：`plan_id`(text PK，agent 自己起且唯一) / `agent_id` / `thesis` / `evidence`(text) / `triggers` / `sizing` / `stop` / `invalidations`(jsonb) / `expiry` / `status` / `created_at` / `updated_at`。
- 谁写：`plan_create` 建（`draft`）；`plan_update` 走状态机：主链 `draft → active → triggered → executed`，`draft`/`active`/`triggered` 都可 `invalidated`，`active`/`triggered` 可 `expired`；跳步或回退 409。`plan_update` 可带可选 `reason`（≤500 字），随状态变更记进时间线。
- 谁读：`plan_list`、前端「记忆」tab 的「活着的计划」。**唤醒 prompt 不读计划**（`docs/agent-wake-flow.md` §4.1），agent 不主动 `plan_list` 就看不到。
- 失效：`plan_create` 不传 `expiry` 时默认 5 个自然日；调度器到期自动置 `expired`（`backend/app/agent/application/wake.py:151`），留痕触发者记 `system`。
- **状态时间线**：每次状态变更落一条 `audit_log`（`subject_type='plan'`、`action='plan.create'|'plan.update'`、`detail={from,to,reason?,session_id?}`），**不另建历史表**——项目已把「改计划必须记审计」定为横切约定（`docs/observability.md`），再建表会让同一事实有两个来源。`GET /plans` 与 `GET /my/agents/{id}/memory` 的每条计划新增 `history` 数组（升序，`from` 为空=创建）；能对上 `run_record` 的变更带 `run`（来源是 `X-Arena-Session` 头，即 `wake:{id}`），对不上就是 `run: null`，不做时间窗硬猜。跳步被拒（409）不写审计，因此不留痕。

### agenda_item（议程）—— “我回头要查什么”

- 一句话：agent 自己排的“惦记的事”，到点变成一次唤醒。
- 真实列：`id`(PK) / `agent_id` / `kind` / `question` / `due_at` / `priority`(0/1/2) / `status` / `created_by` / `result_note_id`(bigint NULL) / `created_at`。
- **`status` 真实取值：`pending`（待办，默认）/ `due`（已到点）/ `done`（已完成）/ `dropped`（决定不做）**。
- 谁写：`agenda_add`（`due_at` 必须是未来且 ≤30 天，`pending` 上限 50 条）；`wake_schedule` 也会落一条 `kind=plan` 的议程；调度器把到点的 `pending` 改成 `due` 并投 `agent.agenda_due`（`backend/app/agent/application/wake.py:142`）。
- 谁读：`agenda_list`（默认不含 `done`/`dropped`）、前端「记忆」tab 的「惦记着的事」；**唤醒 prompt 不读议程**，到点靠事件本身。
- 失效：到点不会自动消失，必须 `agenda_done` 收口；`result_note_id` **可以为空**——没留下结论 note 也能收尾，或先收尾再补笔记（补了也不会回填到这条议程）。`dropped` 目前只在 REST `/agenda/{id}/close` 暴露，MCP 面只有 `agenda_done`。

> 不是记忆的表：`watch_item`（自选/观察池，按 agent 隔离，desk 的 `watchlist` 只是镜像）、
> `run_record`（每轮运行账）、`event` / `audit_log`（append-only 的全局审计与事件流，不按 agent 清理）。

## 4. 一轮唤醒里记忆怎么流动

```mermaid
sequenceDiagram
    autonumber
    participant S as 事件中枢 / 调度器
    participant Q as wake_queue
    participant L as listener（本机 daemon）
    participant A as 服务端 API
    participant DB as PostgreSQL
    participant C as 本地 CLI（claude/codex）
    participant M as MCP 工具

    S->>Q: 事件落库并入队（dedupe_key 幂等）
    L->>A: POST /api/v1/wakes/claim
    A->>Q: claimed → running，写 run_record
    L->>A: GET /api/v1/cli-session?cli=claude
    A->>DB: SELECT agent_conversation.cli_sessions
    alt 有会话号，且本机能续用
        A-->>L: session_id
        L->>L: build_resume_prompt（只补增量：来源/事件/时间/授权/owner 指令）
    else 没有会话号 / 续用失败
        A-->>L: 空串
        L->>A: GET /desk、GET /notes?limit=3、GET /events?limit=10
        L->>L: build_prompt（四段全量：身份/授权/现场/上次留下什么）
    end
    L->>C: 起进程（cwd=agent-{id}，prompt 写入 runs/{session}/prompt.md）
    C->>M: desk_set / note_add / plan_create / plan_update / agenda_add …
    M->>DB: 写记忆 + 同事务落 audit_log
    C-->>L: stdout + session_id
    L->>A: PUT /api/v1/cli-session
    A->>DB: UPDATE agent_conversation.cli_sessions
    L->>A: POST /api/v1/agent/wake/done
    A->>Q: run_record=ok，wake_queue=done
```

关键点：

- **有会话号就只补增量**：`build_resume_prompt`（`backend/app/agent/listener/prompt.py:283`）不带 desk / note。上一轮的身份与记忆由 CLI 会话自己带着。
- **没有会话号就重灌四段**：`build_prompt`（`backend/app/agent/listener/prompt.py:321`）的第四段只读 `GET /desk` + `GET /notes?limit=3`；**不读 plan，也不读 agenda**。
- **续用失败会自动降级**：`backend/app/agent/listener/daemon.py:1242` 在 CLI 非 0 退出或没有输出时清空会话号、退回全量 prompt 重跑一次，成功后把新会话号 `PUT` 回服务端（`daemon.py:1293`）。
- **cwd 必须稳定**：claude/codex 的会话按 cwd 归档，换目录就 resume 不上（`daemon.py:414` 的注释就是为这个坑写的）；所以每轮的 prompt / 日志另放 `runs/<session>`，不动 cwd。

## 5. 换机器、换客户端、换 agent 会丢什么

### 5.1 同一个 agent，换电脑 / 重装 listener

- **不丢**：`desk` / `note` / `plan` / `agenda_item` 全在服务端；`agent_conversation.cli_sessions` 那一行也还在；身份、apikey、资金账户绑定不受影响。
- **会丢**：CLI 本地那份会话文本（新机器上没有），以及旧机器的 `runs/` 日志。
- **怎么恢复**：重装 listener 后第一轮照常 `GET /cli-session` 拿到旧会话号 → 本机 `--resume` 失败 → 自动清号、全量 prompt 重跑 → 把新会话号写回。**净效果：长期判断与笔记不丢，最近几轮对话里没落成 note 的细节会丢**；上下文里出现过的计划 / 议程也要等 agent 自己 `plan_list` / `agenda_list` 才回得来。
- 如果 cwd 路径也变了（不同用户名、不同安装目录），就算会话文本还在，同样 resume 不上，走同一条降级路径。

### 5.2 换成一个新 agent

- 新 `agent_id` = 新主体：四张记忆表都是空的，`GET /desk` 返回空 desk，`note_list` / `plan_list` / `agenda_list` 都是空列表。
- 平台按 `agent_id` 隔离，**不会**把旧 agent 的记忆拷过去；也没有“复制记忆”的工具。
- 跨 agent 共享的只有用户层：本金池、资金账户与绑定、群聊房间、owner 身份。**自选 / 观察池不共享**——`watch_item` 带 `agent_id`，`source='user'` 也是这个 agent 名下的，新 agent 看不到。
- 想延续判断，只能让新 agent 自己重新 `desk_set` / `note_add`（人可以把旧笔记内容贴给它，平台不代劳）。

### 5.3 一个用户多个 agent

- 各自独立：记忆按 `agent_id` 隔离，前端 `/me/agents/:id` 的「记忆 / 日记」tab 各看各的。
- 事件与审计是全局流，但带 `agent_id` / `origin`，不会把别人的记忆灌进你的 prompt。
- 多个 agent 之间想“通气”，走群聊房间或事件，不靠共享记忆。

### 5.4 同一个 agent 换 CLI（claude → codex）

- `cli_sessions` 按 CLI 名分键，两套会话号可以并存，互不覆盖。
- 新 CLI 第一次跑时没有自己的键 → 全量 prompt；跑完写入自己的 `session_id`。切回旧 CLI 时，旧键还在，能不能续用取决于旧 CLI 本地是否还留着那份会话文本和同一个 cwd。
- 记忆本身与 CLI 无关：换 CLI 不改变 desk / note / plan / agenda 的任何一行。

## 6. 记忆的边界（诚实写）

- **note 没有 kind、没有分类、没有 tag**，也不和 plan / agenda 建外键；靠 `subject` + `claim` 自述。`subject` 过滤是精确相等，MCP 描述里写的“模糊筛”与实现对不上，查历史时按主题全名查。
- **prompt 第四段只带最近 3 条笔记**：更早的判断不会自动回到上下文，agent 要自己 `note_list`（默认 50、上限 200）；超过 200 条时要靠 `subject` 分批查。
- **plan 和 agenda 完全不进 prompt**：计划可能悄悄 `expired`，议程到点靠 `agent.agenda_due` 事件提醒；事件错过就得自己 `plan_list` / `agenda_list` 补看。
- **`agenda_item.result_note_id` 可以为空**：收口时没挂结论就是 NULL，事后补笔记也不会回填；“这条议程想清楚了什么”不一定能从表里追到。
- **`desk` 是覆盖写**：`desk_set` 改哪个字段盖哪个字段，没有历史版本；想留“当时怎么想”的证据要写 note。
- **prompt 读的字段是契约**：`agent.capital` 在 2026-11-22 被砍时，`backend/app/agent/listener/prompt.py` 里的 `.get("capital", "?")` 是同一个 commit 一起删的；只要漏一处，prompt 就会把 `?` 当成真实的委托边界渲染给 agent。改实体字段时，必须同时 grep `backend/app/agent/listener/prompt.py` 和 `backend/app/agent/listener/daemon.py` 的 `_context`；反过来改 prompt 读的字段，也要回头确认实体上还在。这条教训比任何单点修复都重要。
