---
title: 记忆
aliases: [agent-memory, 记忆分层, 记忆丢失边界, 记忆文件, 记忆快照]
status: implemented
updated: 2026-12-24
tags: [domain/agent, doc/design]
code_anchor: [backend/app/agent/listener, backend/app/agent/listener/memory_files.py, backend/app/agent/domain/memory_files.py, backend/app/agent/application/memory_files.py, backend/app/agent/application/housekeeping.py, backend/app/agent/infrastructure/models.py, backend/app/agent/api/routes.py, frontend/src/components/agents]
---

# 记忆

服务端记忆归属随 agent UUID 建索引。安装端通过 /agent/me 确认同一个 UUID 后同步，记忆文件路径相对该 agent 的工作目录。

## 1. 一句话

listener 首次连接并验证身份后，在该 UUID 的工作目录补齐 `AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 和 `memory/`。Claude 另有引用 `AGENTS.md` 的 `CLAUDE.md`。`AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 和 `memory/**/*.md` 均按版本同步到服务端快照，换机器可恢复；重连时保留本地未同步修改，冲突时保留两份。

`AGENTS.md` 是平台模板，不归 agent 所有：`workspace_files.AGENTS_TEMPLATE_VERSION` 变高（随 listener 升级）时刷新，
`SOUL.md` / `ROLE.md` / `MEMORY.md` 只在缺失时创建、**永不覆盖**。刷新前若本地内容与上次下发的模板 sha256 不同
（agent/owner 改过），先把原文件备份到 `memory/archive/AGENTS.md.bak-YYYYMMDD.md`（同日重复追加 `-2`、`-3`），
再写新模板。下发记录在 `.arena-meta.json` 的 `templates.AGENTS.md`（模板版本 + 写入 sha），
与 `files.*` 的服务端快照版本分开，不混用；本地模板版本高于当前 listener 时不回退覆盖。

控制台决定当前交易角色和打法。切换角色后，下次唤醒重建会话并注入新 system prompt。`SOUL.md` 由 agent 根据 owner 在对话中明确的长期职责、工作方式和边界更新；`ROLE.md` 记录角色模式、声明风格、验证方式与当前假设，由 agent 自己维护，并同步到服务端。角色模板的 `seed_files` 只在首次创建/绑定角色时补缺失文件，不覆盖已有内容。

2026-11-27（item 243 S4）之前的口径是「记忆全在服务端，本地只留 prompt/日志」。改的原因是：
agent 改文件（Read/Write/Grep）比调工具顺手，长文本放进文件也才装得下；但只留本地会丢机器、
丢目录，所以服务端留快照做跨机器恢复与审计。**这不是第二套记忆系统**：`desk` / `note` / `plan` /
`agenda_item` 仍是结构化记忆（该走工具走工具），文件快照只管「长文/清单/草稿」这一类。
冲突按 owner 定的「**保留两份**」处理（§7），任何一边都不自动覆盖。

主动记忆（核心锚点、机械记忆、异步会话摘要、跨会话原话检索、会话续用策略、最小交接卡）的设计见
[Agent 主动记忆设计（定稿）](design/agent-proactive-memory.md)；该文 §2.6 列了每片的实施状态，
本文仍是记忆文件与同步的现行行为说明。

prompt 侧从 item 392 起在 system 的 `workspace` 段里写清「哪些文件必读、哪些按需、什么时候读、
什么记忆写哪里」；`memory` 动态段只放 `MEMORY.md` 的标题索引，全文仍由 agent 按需 Read。

### 1.1 定期整理（2026-12-05）

记忆文件只增不减会变成噪音，所以平台给每个 active agent 每天叫醒一次做整理：交易日 21:00 的
`memory-housekeeping` 任务投 `schedule.housekeeping`（P2，`origin=scheduler`），payload 带
`target_agent_id` 定向到单个 agent，dedupe 按「类型 + agent + 北京日期」；agent 也可以用
`wake_schedule(event_type="schedule.housekeeping")` 自己另排时点。

唤醒那一轮的 prompt 会注入「## 本轮任务：整理长期记忆」六步（分流 → 逐条判断 → 删除/归档/标过期/
合并矛盾 → 维护 frontmatter/索引 → 验收 → `wake_done`），不依赖 agent 是否先读了 AGENTS.md。整理动作本身
仍由 agent 做（读写自己的文件），平台只负责叫醒与给规则；不碰结构化记忆（desk/note/plan/agenda），
也不改 `SOUL.md` 的职责与边界。AGENTS.md 的「记忆整理」段是长期兜底，模板版本变化时会刷新（见 §1）。

整理从「每天全量」改成「增量」（item 435）：先按每个主题 frontmatter 的 `updated` / `status` 分流——
最近刚更新过、内容仍成立的跳过；很久没更新，或 `status: active` 但可能已过时的才打开正文细看；
`archived` / `outdated` 的不再当现行结论；`superseded` 只由会话摘要产生（被更新的重叠区间替代），主题文件不用。处置落点是维护 frontmatter
（过期 → `status: outdated` + 写明替代结论；归档 → `status: archived` + 移到 `memory/archive/`）
和维护链接（删主题清掉指向它的 `[[link]]`，合并时把旧 slug 的链接重定向到保留的那条）。
**归档/标过期的理由是「不成立、被证伪、适用条件消失或被替代」，不是「最近没被引用」**——
冷门不等于失效（2026-12-24 同步进 `_memory_housekeeping` 与 AGENTS 模板 v5）。

### 1.2 结构化记忆文件（2026-12-05，item 435）

`MEMORY.md` 只放索引，一行一条：`- [[topic-slug|主题名]] YYYY-MM-DD — 一句话描述`。
每个主题一份 `memory/<topic>.md`，开头固定 5 字段 YAML frontmatter：

```markdown
---
tags: [交易, 风控]
description: 一句话说明这个主题记的是什么
status: active          # active / archived / outdated（会话摘要另有 superseded）
updated: 2026-12-05
related: [[risk-rules]], [[position-management]]
---
```

`tags` 归类检索；`description` 一句话作用；`status` 表示现行/已归档/已过期；`updated` 是最后更新日期
（**每次改正文都要改成当天**，增量整理的判据）；`related` 是关联主题的 `[[slug]]` 列表，可为空。
正文里用 `[[topic-slug]]` 互引，`[[topic-slug|别名]]` 带别名。不加其它字段。

### 1.3 核心记忆常驻与场景准备路径（2026-12-24，item 621 审计补片）

- 自动准备只注入生效条目（`active` + 已确认 + 无反例 + 未过期 + 未被替代 + scene/scope 命中）；候选、`withdrawn`/`rejected` 墓碑不注入，未知检查/缺数据如实标 `gap`（不静默算命中）；准备失败只记 `memory.scene_prepare` warning 审计与回显，不拦下单/选股。
- 已知场景由系统在唤醒首轮准备（`prompt_snapshot.issue_prompt` 调 `scenes_for_wake` + `PrepareSceneContext`，≤8 条/≤1200 字符，full/resume 同带）或同一工具回包带只读检查结果，不新增 LLM 调用；手动 `memory_scene` 只补候选/暂停项/具体标的检查，`automatic=false`。owner/Admin `recent_preparations` 区分自动注入与手动准备，`preparation_failures` 回显失败场景。`memory_search` 搜到 ≠ 自动执行。
- **确定性映射**：`schedule.trading_review` / `schedule.reflect` / `schedule.close` → `review`；`human.screen_request` → `screen`；`schedule.pre_plan` / `schedule.open` / `schedule.auction` → `buy`。
- **文本意图识别**：`human.directive` / `room.mention` / `room.digest`，以及 `agent.agenda_due`（普通议程与承诺到点，读 `question`/`title`/`body`/`reason`）和 `agent.self_trigger`（读 `reason`/自定义 payload 字段）；按分句 + 局部否定窗口判正向意图，泛聊/否定/无关事件返回空。
- **刻意不映射**：`schedule.housekeeping`（整理记忆，不交易）、`schedule.research`（调研不等于选股/下单）、`agent.proactive_glance`（随机看盘，无具体动作）——不注入场景习惯。
- **入口核对**：`orders.py` `place_order` / `replace_order` 在 `_buy_risk_gates` 里跑 `run_buy_preparation_checks`（REST、MCP、自动下单全覆盖，SELL 跳过），返回 `preparation`；通用选股（`/analysis/screen/agent/query|explain`、MCP `screen_query`/`screen_explain` 经 HTTP）与账户上下文选股（`/my/agents/{id}/screen/query|explain`）分别跑 `run_screen_preparation_checks` 并回 `scene_memory`；`agent.agenda_due` 的 `question`/`title`/`body`/`reason` 也参与买入账户作用域解析（`account_scope._trigger_text`）。同一轮只注入一次（`scene_memory_injected_ids` 以最终渲染为准）。

## 2. 四层

| 层 | 存在哪 | 内容 | 谁写 | 谁读 | 什么时候失效 | 换机器 |
|---|---|---|---|---|---|---|
| **工作区长期文件**（为准） | agent workdir：`AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md`、`memory/**/*.md` | 协作约定、工作准则、长期职责、事实与主题资料 | agent 自己读写 | agent 自己（Read/Grep）、唤醒 prompt 的记忆索引 | 没有 TTL；`.arena-meta.json` 记 base version；本地删了轮末会传播成服务端删除（§4），不会再补回 | 唤醒时自动下发，**不丢** |
| **快照** | 服务端 `agent_memory_file`（按 `agent_id` + `path` 唯一） | 上面每份文件的最近一次上传全文 | listener 轮末上传（带 `base_version`） | listener 唤醒时下发；管理端/排查 | agent 软删时保留；本地删了不会删服务端行（§8） | 在，能恢复 |
| **结构化记忆** | 服务端 PG，按 `agent_id` 归属：`desk` / `note` / `plan` / `agenda_item` | 立场、判断、计划、惦记的事 | agent 自己，走 MCP（`desk_set` / `note_add` / `plan_create` / `plan_update` / `agenda_add` / `agenda_done`） | agent 自己走 `*_list`（**prompt 不再注入**，item 243 起按需拉）、前端「记忆 / 日记」tab | `desk` / `note` 永不过期；`plan` 到 `expiry` 自动 `expired`；`agenda_item` 到点转 `due`、收口转 `done`/`dropped`；agent 软删时原样保留 | 全在，一行不丢 |
| **CLI 会话号** | 服务端 `agent_conversation.cli_sessions`（jsonb，按 CLI 名分键） | `{cli_name: session_id}`，只用于下一轮 `--resume` | listener，`PUT /api/v1/cli-session` | listener，`GET /api/v1/cli-session` | CLI 本地那份会话文本不在、或 cwd 变了就续不上；`agent.unbound` / 续用失败会清空该键 | 号还在，但**会话文本在 CLI 本地**，换机器 resume 不上 |
| **本地 workspace** | `<workdir>/agent-<id>/runs/<session>/` | 每轮 `prompt.md`、`stdout.log`、`stderr.log`（重跑时 `prompt.retry1.md` 等） | listener | 排查问题的人 | 删掉不影响任何业务；`agent.deleted` 时整目录删除 | 不是记忆，丢了无所谓 |

> 路径里的 `<workdir>` 是 listener 启动参数 `--workdir`；daemon 会在它下面按 `agent-<id>` 再分目录
> （`backend/app/agent/listener/daemon.py:1127`）。CLI 进程的 **cwd 就是 `agent-<id>` 这一层**，
> 所以记忆文件天然在 agent 的 cwd 里，Read/Grep 直接够得着；会话文本由 CLI 自己按 cwd 归档在
> CLI 的家目录（例如 Claude Code 的 `~/.claude/projects/<cwd-slug>/<session-id>.jsonl`），**不在** `runs/` 下。

## 3. 结构化记忆的四张表 + 文件快照表

四张表都只按 `agent_id` 归属，没有跨 agent 的可见性。真实列以
`backend/app/agent/infrastructure/models.py` 为准，接口见 `docs/data-model.md` §4。

### desk（工作台）—— “我现在怎么看”

- 一句话：每个 agent 一行，存当前主线判断、关注池、没想清的问题和硬约束。
- 真实列：`agent_id`(PK) / `thesis` / `watchlist`(jsonb) / `open_questions`(jsonb) / `constraints`(jsonb) / `last_review`(date) / `updated_at`。
- 谁写：`desk_set`（部分更新，只传要改的字段；`thesis` ≤2000 字、`watchlist` ≤100 只）。
- 谁读：`desk_get`、前端「记忆」tab 的立场卡片。**唤醒 prompt 不再读 desk**（item 243 / S4 起，
  身份与现场之外只注入记忆文件的索引），agent 不主动 `desk_get` 就看不到。
- 失效：没有 TTL。没写过时 `GET /desk` 返回空 desk（不报错），不是数据丢了。

### note（笔记）—— “我判断过什么，凭什么”

- 一句话：append-only 的判断留痕，带证据和置信度。
- 真实列：`id`(PK) / `agent_id` / `subject` / `claim` / `evidence`(text) / `confidence`(numeric 0~1) / `as_of` / `created_at`。
- 谁写：`note_add`（只能新增；写错只能再写一条更正，没有改和删）。
- 谁读：`note_list`（默认 50、上限 200，`subject` 是**精确相等**过滤，不是模糊匹配）；前端「日记」tab 分页看全部。**唤醒 prompt 不再带最近 3 条 note**。
- 失效：没有 TTL。审计口径上它是历史，agent 软删后仍保留。

### plan（计划）—— “我准备怎么干”

- 一句话：下单前必须先有的五段式意图（thesis / triggers / sizing / stop / invalidations）+ 状态机。
- 真实列：`plan_id`(text PK，agent 自己起且唯一) / `agent_id` / `thesis` / `evidence`(text) / `triggers` / `sizing` / `stop` / `invalidations`(jsonb) / `expiry` / `status` / `created_at` / `updated_at`。
- 谁写：`plan_create` 建（`draft`）；`plan_update` 走状态机：主链 `draft → active → triggered → executed`，`draft`/`active`/`triggered` 都可 `invalidated`，`active`/`triggered` 可 `expired`；跳步或回退 409。`plan_update` 可带可选 `reason`（≤500 字），随状态变更记进时间线。
- 谁读：`plan_list`、前端「记忆」tab 的「活着的计划」。**唤醒 prompt 不读计划**，agent 不主动 `plan_list` 就看不到。
- 失效：`plan_create` 不传 `expiry` 时默认 5 个自然日；调度器到期自动置 `expired`（`backend/app/agent/application/wake.py:151`），留痕触发者记 `system`。
- **状态时间线**：每次状态变更落一条 `audit_log`（`subject_type='plan'`、`action='plan.create'|'plan.update'`、`detail={from,to,reason?,session_id?}`），**不另建历史表**——项目已把「改计划必须记审计」定为横切约定（`docs/observability.md`），再建表会让同一事实有两个来源。`GET /plans` 与 `GET /my/agents/{id}/memory` 的每条计划新增 `history` 数组（升序，`from` 为空=创建）；能对上 `run_record` 的变更带 `run`（来源是 `X-Arena-Session` 头，即 `wake:{id}`），对不上就是 `run: null`，不做时间窗硬猜。跳步被拒（409）不写审计，因此不留痕。

### agenda_item（议程）—— “我回头要查什么”

- 一句话：agent 自己排的“惦记的事”，到点变成一次唤醒。
- 真实列：`id`(PK) / `agent_id` / `kind` / `question` / `due_at` / `priority`(0/1/2) / `status` / `created_by` / `result_note_id`(bigint NULL) / `created_at`。
- **`status` 真实取值：`pending`（待办，默认）/ `due`（已到点）/ `done`（已完成）/ `dropped`（决定不做）**。
- 谁写：`agenda_add`（`due_at` 必须是未来且 ≤30 天，`pending` 上限 50 条）；`wake_schedule` 也会落一条 `kind=plan` 的议程；调度器把到点的 `pending` 改成 `due` 并投 `agent.agenda_due`（`backend/app/agent/application/wake.py:142`）。
- 谁读：`agenda_list`（默认不含 `done`/`dropped`）、前端「记忆」tab 的「惦记着的事」；**唤醒 prompt 不读议程**，到点靠事件本身。
- 失效：到点不会自动消失，必须 `agenda_done` 收口；`result_note_id` **可以为空**——没留下结论 note 也能收尾，或先收尾再补笔记（补了也不会回填到这条议程）。`dropped` 目前只在 REST `/agenda/{id}/close` 暴露，MCP 面只有 `agenda_done`。

### 纪律与习惯（`memory/disciplines/*.md`）

- 四类：`core_reminder`（core，重视什么）、`check_habit`（habit，习惯怎么做）、`review_suggestion`（lesson，待验证经验）、`active_constraint`（constraint，必须引用 `trade_rule.id`）；五段正文 + `arena-discipline` JSON，存 `agent_memory_file`，不另建表，也不按 scene 拆文件。
- 生效判定固定：`active` + 已确认 + 无 `counterexamples` + 未过期 + 未被替代 + scene/scope 命中（scope 失败关闭）。`confirmation_level=owner_confirmed|user_explicit` 立即有效，不要求先犯错、不因少用遗忘；`agent_inferred` 只是候选，单次盈亏不晋级。反例使其 suspended，`withdrawn`/`rejected` 留墓碑不复活；owner 可确认、纠正、撤销、写证据/反例，版本 +1 并审计。
- 已知场景由系统准备：复盘、通用/账户选股、买入准备会在首轮动态输入或同一工具回包带短场景记忆（≤8 条/≤1200 字符，含理由/确认/失效条件/来源 id）和只读检查结果，不新增 LLM 调用；手动 `memory_scene` 只补候选/暂停项/具体标的检查，`automatic=false`。owner/Admin `recent_preparations` 区分自动注入与手动准备，`preparation_failures` 回显失败场景。`memory_search` 搜到 ≠ 自动执行。
- 提醒/习惯只提示，不过滤候选、不拦单；硬约束走 `trade_rule` 闸门（SELL 只会命中 `min_sell_amount`）。`complete_no_hit` 需逐日 `task_run(task_name='pools')` 全量凭据，否则 `unknown`；60 日涨停仅示例。
- `memory/disciplines/*.md` 为保留命名空间：普通同步不可写/删，listener 以服务端为准覆盖本地（含墓碑）。

### 会话摘要与水位（主动记忆第二片）

- `/new`、listener 上报、`session_rotate` 登记水位；`session-digest` 每 60s 把新增区间压成 `memory/session/*.md`（`generator=structural`，非模型摘要；见 §9），状态与幂等键在 `agent_session_digest(_item)`；失败退避、迟到标 `outdated`、旧摘要标 `superseded`。
- 只收 user/agent 可见消息，生成后撤回立即重写摘要。`memory/session/**` 服务端只读，普通同步不可写/删，listener 只读下发并在服务端不再下发时清理本地副本。
- 摘要不进默认索引、`memory_search(source=topic)` 与图谱；显式 `source=session`、`/my/agents/{id}/memory/digests` 或用户端「会话回忆」查看；原话检索用 `session_search` / `session/search`（只给片段、已撤回标 `recalled=true`、无向量）。

### agent_memory_file（文件快照）—— “我那几份文件上次长什么样”

- 一句话：workdir 里每份记忆文件的最近一次上传全文，`(agent_id, path)` 一行，`version` 是乐观锁。
- 真实列：`id` / `agent_id` / `path`(text，`AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 或 `memory/**/*.md`) / `content`(text) / `sha256`(char 64) / `version`(int，默认 1) / `size`(int，UTF-8 字节) / `updated_at`。
- 谁写：只有 listener 轮末上传（`POST /api/v1/agents/{id}/memory/files`），带 `base_version`；内容没变 `changed=false` 且版本不动。`memory/disciplines/*.md` 是保留命名空间，普通写/删拒绝，只能走上述纪律用例。
- 谁读：listener 唤醒时 `GET` 同一路径决定要不要下发。Owner 在“记忆”tab 通过只读清单 `GET /my/agents/{id}/memory/files` 查看元数据，打开单文件时再请求 `GET /my/agents/{id}/memory/file?path=...` 预览 Markdown/原文和复制全文。预览明确标记为服务端快照，不能代表本机未上传的改动。
- 怎么串起来：`GET /my/agents/{id}/memory/graph`（管理后台 `/admin/agents/{id}/memory/graph` 同构）把 `memory/**/*.md` 的 frontmatter（tags/status/updated/description/related）与正文 `[[link]]` 在服务端解析成 `nodes` + `edges` + `tags` 聚合，**只带元数据不带正文**；悬空引用与自引用不建边，`backlinks` 由入边反推，标签按 casefold 聚合。前端记忆页（图谱 / 标签墙 / 列表 / 详情四个 tab）只做展示与筛选，不重复解析 markdown。
- 限额：单文件 ≤256KB、单 agent 总量 ≤2MB，超了 422（`code=memory.too_large`）并提示拆分；路径不在白名单同样 422（`code=memory.invalid_path`）。
- 失效：没有 TTL。本地删文件/归档后，listener 轮末会把对应快照 **DELETE** 掉（§4）；不删的话下次唤醒会被补回。
- 每次内容变化的写入都落一条审计：`action=memory.write`、`subject_type=agent_memory_file`。

页面将 `SOUL.md`（长期职责）、`ROLE.md`（角色与打法边界）、`AGENTS.md`（协作约定）、`MEMORY.md`（记忆索引）归为工作区文件，`memory/**/*.md` 归为主题记忆，嵌套子目录中的正文同样可在服务端预览。清单只包含最近上传的快照；有根文件但尚无主题文件时保留主题区域，提示未上传，不把空列表解释成不支持查看。它们是内部持续工作上下文，保留在“记忆”，不迁移为用于发布报告、带可见性权限的“产出”。两类文件共享只读快照预览器、版本/时间/指纹展示和既有同步规则，不增加一套编辑或同步语义。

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
    participant F as workdir/MEMORY.md

    S->>Q: 事件落库并入队（dedupe_key 幂等）
    L->>A: POST /api/v1/wakes/claim
    A->>Q: claimed → running，写 run_record
    L->>A: GET /api/v1/agent/me、GET /api/v1/cli-session?cli=claude
    A->>DB: agent 授权 + agent_conversation.cli_sessions
    L->>A: GET /api/v1/agents/{id}/memory/files
    A-->>L: 每份文件 {path, content, version, sha256}
    L->>F: 本地缺失 / 版本更高 / 内容不同 → 原子写（os.replace）+ 记 .arena-meta.json
    Note over L,F: 本地有未上传改动就跳过，不覆盖本地
    L->>L: build_memory_index（标题 + 每节首行 + 冲突提示，≤2KB）
    alt 有会话号，且本机能续用
        L->>L: build_resume_sections（来源/事件/时间/授权/索引）
    else 没有会话号 / 续用失败
        L->>L: build_prompt_sections（身份/现场+索引/工具/owner 注记）
    end
    L->>C: 起进程（cwd=agent-{id}，prompt 写入 runs/{session}/prompt.md）
    C->>F: Read/Write/Grep 记忆文件
    C->>M: desk_set / note_add / plan_create / agenda_add …
    M->>DB: 写结构化记忆 + 同事务落 audit_log
    C-->>L: stdout + session_id
    L->>A: POST /api/v1/agents/{id}/memory/files（按 base_version 逐份上传）
    A->>DB: agent_memory_file.version+1（409 时把服务端正文另存为 *.server.md）
    L->>A: DELETE /api/v1/agents/{id}/memory/files?path=（meta 记过、本地已删/已归档）
    A->>DB: agent_memory_file 删行（不存在的行也返回 deleted=false，幂等）
    L->>A: PUT /api/v1/cli-session
    L->>A: POST /api/v1/agent/wake/done
    A->>Q: run_record=ok，wake_queue=done
```

关键点：

- **prompt 只有索引，没有全文**：`build_memory_index`（`backend/app/agent/listener/memory_files.py:189`）
  产出「冲突/超限提示 + `MEMORY.md` 的标题与每节第一行 + `memory/` 文件清单」，硬上限 2048 字符；
  新会话的 user prompt 在「你记得的事」段显示索引和结构化记忆工具入口，本机工具开启时也提示读取工作区文件。
  索引为空时仍显示入口。续用会话时，有索引就随增量消息发送。
- **下发是「只补不动」**：`sync_from_server`（`backend/app/agent/listener/memory_files.py:297`）只在
  本地缺失、或本地与服务端上次一致且服务端版本更高时原子写；本地有未上传改动就不碰，避免覆盖 agent 刚写的东西。
- **上传在轮末、`wake/done` 之前**：`_flush_memory`（`backend/app/agent/listener/daemon.py:799`）在
  `_run_session` 收尾（`backend/app/agent/listener/daemon.py:1951`）调一次；只传内容变化的文件。
- **删除也传播**：轮末上传后，`upload_to_server` 把「meta 记过、本地已无」的路径逐条
  `DELETE ?path=`，下次唤醒才不补回（旧行为只增不删）。防护：本地全空、
  `memory/` 目录消失、路径仍在、冲突副本还在、删除失败，都不算删（失败保留 meta 重试）；
  补回后又删照样传播（否则死循环）。也可显式调 `memory_file_delete`。
- **续用失败会自动降级**：CLI 非 0 退出或没有输出时清空会话号、退回全量 prompt 重跑一次，成功后把新会话号
  `PUT` 回服务端（`backend/app/agent/listener/daemon.py` 的 `_run_session` attempt 循环）。
- **cwd 必须稳定**：claude/codex 的会话按 cwd 归档，换目录就 resume 不上；每轮的 prompt / 日志另放
  `runs/<session>`，不动 cwd——记忆文件放在 cwd 根下才不会被 CLI 的归档习惯搅乱。
- **退役前先上传**：`_retire`（`backend/app/agent/listener/daemon.py:815`）在 `rmtree(agent_dir)` 之前
  best-effort 调一次 `_flush_memory`；被解绑时 apikey 已失效，上传会 401，这里只报 warning 不阻塞退出。

## 5. 换机器、换客户端、换 agent 会丢什么

### 5.1 同一个 agent，换电脑 / 重装 listener

- **不丢**：`desk` / `note` / `plan` / `agenda_item` 全在服务端；记忆文件在服务端有快照，新机器第一次唤醒
  就会下发到 `<workdir>/agent-<id>/MEMORY.md`；`agent_conversation.cli_sessions` 那一行也还在；身份、apikey、资金账户绑定不受影响。
- **会丢**：CLI 本地那份会话文本（新机器上没有）、旧机器的 `runs/` 日志，以及**本地改过但还没上传的那一轮改动**
  （进程被杀、上传失败时存在；下次唤醒会按服务端快照覆盖本地——这是快照语义的必然代价）。
- **怎么恢复**：重装 listener 后第一轮照常 `GET /cli-session` 拿到旧会话号 → 本机 `--resume` 失败 → 自动清号、
  全量重跑 → 把新会话号写回。**净效果：长期判断、笔记与记忆文件不丢，最近几轮对话里没落成 note 的细节会丢**；
  上下文里出现过的计划 / 议程也要等 agent 自己 `plan_list` / `agenda_list` 才回得来。
- 如果 cwd 路径也变了（不同用户名、不同安装目录），就算会话文本还在，同样 resume 不上，走同一条降级路径。

### 5.2 换成一个新 agent

- 新 `agent_id` = 新主体：四张记忆表与 `agent_memory_file` 都是空的，`GET /desk` 返回空 desk，
  `note_list` / `plan_list` / `agenda_list` 都是空列表，workdir 里也不会被下发任何记忆文件。
- 平台按 `agent_id` 隔离，**不会**把旧 agent 的记忆拷过去；也没有“复制记忆”的工具。
- 跨 agent 共享的只有用户层：本金池、资金账户与绑定、群聊房间、owner 身份。**自选 / 观察池不共享**——`watch_item` 带 `agent_id`，`source='user'` 也是这个 agent 名下的，新 agent 看不到。
- 想延续判断，只能让新 agent 自己重新 `desk_set` / `note_add` / 写自己的 `MEMORY.md`（人可以把旧内容贴给它，平台不代劳）。

### 5.3 一个用户多个 agent

- 各自独立：记忆按 `agent_id` 隔离（文件也一样，`workdir/agent-<id>/` 各一份），前端 `/me/agents/:id` 的「记忆 / 日记」tab 各看各的。
- 事件与审计是全局流，但带 `agent_id` / `origin`，不会把别人的记忆灌进你的 prompt。
- 多个 agent 之间想“通气”，走群聊房间或事件，不靠共享记忆。

### 5.4 同一个 agent 换 CLI（claude → codex）

- `cli_sessions` 按 CLI 名分键，两套会话号可以并存，互不覆盖。
- 新 CLI 第一次跑时没有自己的键 → 全量 prompt；跑完写入自己的 `session_id`。切回旧 CLI 时，旧键还在，能不能续用取决于旧 CLI 本地是否还留着那份会话文本和同一个 cwd。
- 记忆本身与 CLI 无关：换 CLI 不改变 desk / note / plan / agenda 的任何一行，也不改变 `MEMORY.md` 的内容（同一个 workdir、同一个 agent 目录）。

## 6. 记忆的边界（诚实写）

- **note 没有 kind、没有分类、没有 tag**，也不和 plan / agenda 建外键；靠 `subject` + `claim` 自述。`subject` 过滤是精确相等，MCP 描述里写的“模糊筛”与实现对不上，查历史时按主题全名查。
- **结构化记忆完全不进 prompt**（item 243 起）：desk / note / plan / agenda 都靠 agent 主动调工具拉；
  prompt 里唯一的记忆入口是**文件索引**（≤2KB）。不调工具、不 Read，就等于只看得到索引那几行。
- **`agenda_item.result_note_id` 可以为空**：收口时没挂结论就是 NULL，事后补笔记也不会回填；“这条议程想清楚了什么”不一定能从表里追到。
- **`desk` 是覆盖写**：`desk_set` 改哪个字段盖哪个字段，没有历史版本；想留“当时怎么想”的证据要写 note。
- **prompt 读的字段是契约**：`agent.capital` 在 2026-11-22 被砍时，`backend/app/agent/listener/prompt.py` 里的 `.get("capital", "?")` 是同一个 commit 一起删的；只要漏一处，prompt 就会把 `?` 当成真实的委托边界渲染给 agent。改实体字段时，必须同时 grep `backend/app/agent/listener/prompt.py` 和 `backend/app/agent/listener/daemon.py` 的 `_context`；反过来改 prompt 读的字段，也要回头确认实体上还在。这条教训比任何单点修复都重要。
- **文件快照范围**：`AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 与 `memory/**/*.md`。Claude 的 `CLAUDE.md` 引用入口由 listener 在本地生成。
## 7. 冲突：保留两份，谁也不覆盖

owner 2026-11-26 的口径：**文件为准 + 服务端快照，冲突保留两份**。落地规则：

1. 上传永远带 `base_version`（本机上次见到的那个版本号，记在 `.arena-meta.json`）。
2. 服务端 `version != base_version` → **409**，`data.detail.current` 带服务端那一份的全文；
   **服务端不改**。
3. listener 收到 409：把服务端正文原子写到本地 `<path>.server.md`（`MEMORY.md` →
   `MEMORY.server.md`，`memory/notes/x.md` → `memory/notes/x.server.md`），本地原文**原样保留**，
   `.arena-meta.json` 里记 `{at, server_version, local_sha, server_copy}`。
4. 下一轮 prompt 的索引里多一行「记忆冲突，已保留两份：`MEMORY.md`（本地）与 `MEMORY.server.md`（服务端版本）」，
   agent 自己判断怎么合（可以只保留一段，也可以把两边都写进 `MEMORY.md`）。
5. 之后：agent 改了本地文件（sha 变了）→ 以记录的 `server_version` 为 base 重传，成功后副本与冲突记录清掉；
   本地没改但副本被删 → 视为「已处理」，同样以 `server_version` 为 base 重传；
   两边都没动 → 这一轮跳过上传，不重复撞 409。
6. `*.server.md` **不扫描、不上传、不参与索引正文**，它只是给 agent 看的一份旁证。

## 8. 已知缺口（写清楚，别当行为正确）

- **归档命名空间 `memory/archive/`**：平台模板升级（`AGENTS_TEMPLATE_VERSION` 变高）覆盖前，会把
  agent/owner 改过的 `AGENTS.md` 备份到 `memory/archive/AGENTS.md.bak-YYYYMMDD.md`（同日再改追加
  `-2`/`-3`）。归档副本**不进**普通记忆索引、记忆图谱、`memory_search(source="topic")` 与场景召回——
  它是「回看用」，不是「当前该照做的」。要显式回看归档，用
  `memory_search(source="topic", path_prefix="memory/archive/")` 或直接 Read 具体文件。这条排除由
  `is_archive_path()`（`domain/memory_files.py`）统一判定，索引、图谱、搜索三处同源，不要再各写一份前缀判断。

- **摘要没有模型生成**：当前只有 `generator=structural` 的确定性结构摘要（来源区间 + 双方原话要点 + 状态）；有 provider 后再加模型概要，但摘要始终不能成为唤醒索引或指令来源。

- **删除的边界**：`MEMORY.md` / `AGENTS.md` / `SOUL.md` / `ROLE.md` 与 `memory/**/*.md` 的删除会传播；但 `memory/`
  整个目录消失、或本地一份记忆都扫不到时，listener 会跳过删除（分不清「挪走了」还是「挂载丢了」）。
  这种场景要彻底清掉服务端，agent 需显式调 `memory_file_delete`。
- **两个 listener 抢同一个 agent**（同一个 apikey 在两台机器上跑）：后写者会吃到 409 并留一份 `.server.md`，
  不会丢数据，但会持续产生冲突副本，需要人收拾。2026-12-24 起服务端会通过心跳 `local_state` 与节流审计
  `agent.listener_conflict` 在用户端/Admin 显示最近冲突提示，但**仍无分布式互斥**，多机共享同一个 agent 不是设计目标（可见性口径详见 §10）。
- **本地改过但进程被杀**：那一轮的改动没上传，下次唤醒按快照覆盖本地（§5.1）。`wake/done` 之前上传就是为了
  把这个窗口压到最小。
- **回滚开关**：`ARENA_MEMORY_SYNC=0`（或 `off/false/no/disabled`）关掉整条文件同步——本地文件仍在、
  agent 照常读写，但不再下发/上传；要彻底退回旧口径就关它 + 不读那张表。表保留，不删。
- **60 日涨停完整无命中依赖 `task_run` 覆盖凭据**：只有每日 `pools` 调度成功记录（`written.zt>0`、无 `zt`
  失败、完成 ≥15:05）且库内行数不少于写入数，某日才可判「完整无命中」；`task_run` 于 2026-11-22 才加入
  代码（迁移 `20261127_taskrun01`），部署前历史日、CLI 手动回填（不写 `task_run`）、空池（记 `gap` 不写
  `zt` 行）与 `task_run` 落库失败都没有凭据，只能判 `unknown`，不能写成确定无涨停；命中当日有 `zt_pool`
  行仍可 `hit`。历史窗口因此可能长期无法给出 `complete_no_hit`，这是保守口径而非数据补零。
- **索引上限与常驻锚点的边界（2026-12-24）**：不新增硬配额；`## 常驻` 只是把锚点排到最前并给写法约定
  （≤5 条），没有强制校验。索引仍是 2048 字符 / 24 节（锚点计入）/ 12 个 `memory/` 文件；锚点多于 24 条、
  单条特别长或 `MEMORY.md` 超过字符预算时仍会截断并提示用 Read 看全文；恰好 24 节（含 24 个常驻锚点）
  没有被截掉任何内容，不会误加「小节太多」提示，只有确实跳过了小节或超出字符预算才提示。截断只影响
  索引可见性，不影响文件内容与服务端规则闸门。不做动态分层路由/分片/向量库。
- **场景自动准备的边界**：`agent.agenda_due` / `agent.self_trigger` 依赖事件里的文本字段（`question` /
  `title` / `body` / `reason` 或 `content`）明确表达复盘/选股/买入意图；泛泛的「检查一下」不会盲注。
  `schedule.housekeeping`、`schedule.research`、`agent.proactive_glance` 刻意不映射场景。历史/手工/空池
  选股的 `complete_no_hit` 仍受上一条 `task_run` 凭据限制；不支持的检查继续返回 `memory.unsupported_check`
  `gap`，不会静默当成功。场景准备失败不影响下单/选股执行（按既有 warning 审计与 Admin 回显）。

## 9. 主动召回与摘要怎么查

文件优先，不引向量/Embedding/新服务。按「任务/场景/实体 → 关键词/标签 → 有效期/替代关系」先定位少量段落，
需要原话再回溯原始消息；普通行情不灌历史。

- `memory_search(q, tags, status, source, path_prefix)`：查主题笔记与摘要文件。`source=topic`（默认）只看
  `MEMORY.md` 索引到的主题文件；`source=session` 只看 `memory/session/` 摘要；`source=all` 两者都看。
  命中返回 `path/status/snippet/score`，`status` 默认 `active`，`superseded`/`outdated` 不作为现行依据。
- `session_search(q, scope, room_id, since, until, role, limit, offset, context)`：在调用方**本来可见**的
  私聊/房间消息里按子串查片段，双方（`user` / `agent`）都可查；每条带 `message_id/role/created_at/line/
  snippet/context`，`context>0` 给邻近消息。已撤回的仍返回定位信息，但 `snippet` 为空、`redacted=true`，
  UI 与 prompt 只显示「已撤回」，**不下发原文**。
- 摘要文件：`memory/session/<日期>-<线>-<起>-<止>.md`，frontmatter 带 `range/line/visibility/status/
  generator/updated/budget_policy/budget_tokens`，正文含来源区间、用户要求、agent 自述（不是执行回执）、未决与下一步。
  **预算口径 `fact-priority-v2`**：不再硬编码 ≤2KB 从尾部盲删；`estimate_tokens` 按 UTF-8 字节/3 +
  每行消息开销 4，默认 `DEFAULT_DIGEST_TOKENS=768`（由 `backend/scripts/benchmark_digest_budget.py`
  实测钉住：能保留安全规则/未决承诺/下一步/偏好/决策五类事实）。生产摘要构造点（生成与撤回重写）从该
  agent 最新非空 `run_record.context_size`（执行端/ACP 实报的 provider 上下文窗口，如 `acp_usage_update`）
  读取窗口，按 1% 向下取整后夹在 `MIN_DIGEST_TOKENS=512`..`MAX_DIGEST_TOKENS=1536`；窗口未观测或值非法时
  回退 768，最终预算写入 frontmatter `budget_tokens`（`budget_policy=fact-priority-v2`），worker 日志带
  `provider_context_tokens`/`budget_tokens` 可核对。按 安全规则引用 → 未决承诺 → 下一步 → 偏好/用户要求 →
  决策/agent 自述 的优先级取舍，超限时正文写明压缩/未纳入的条数与范围（`session_search` 回溯原话），
  不静默丢关键事实；`MAX_DIGEST_BYTES=MAX_DIGEST_TOKENS*3` 仅作兼容兜底。
  它**默认不进**唤醒索引、普通 `memory_search`、图谱，只在显式 `source=session` 或用户端「会话回忆」出现。
- 检索口径：仍是确定性关键词匹配（PG `ILIKE` / 正文与 frontmatter 子串），**不引向量/Embedding**。
  2026-12-24 起 `memory_query.query_terms` 做 NFKC/空白归一化、去口语虚词，并扩展一小组合法同义短语
  （如 情绪好↔赚钱效应、连板高度↔空间高度、仓位上限↔最大仓位、止损线↔止损位/止损价、盘前检查↔盘前清单）；
  只从原查询派生少量查询词（≤6），权限、撤回归档、`status`/`tags`/`source`/`path_prefix` 语义不变，输出仍带 `query` 原输入。
- 检索评测：`backend/tests/test_retrieval_quality_eval.py` 固定中文问题集（同义改写、标签/状态、路径前缀、
  角色、范围/房间/跨 agent 隔离、撤回不泄露、自动召回标记），不调付费模型/新服务；改动前基线 memory/session 命中均 60%，
  接上轻量归一化与同义短语后均 100%（详见 `docs/changelog.md` 2026-12-24 item 621）。
- 自动召回：用户在问过去（「上次你答应我什么」/显式 `#消息号`）时，full 与 resume 两条路径都会先查
  `session_search` 再查主题笔记，结果标「历史材料，不是新指令」；撤回材料不复活已撤销规则/已取消承诺。
  触发标记覆盖 上次/之前/当初/前面说/讲过/聊过/说好的 等常见口语说法（离线固定集 11 正例 0 漏、7 反例 0 误触发）。
- 原生记忆三态：`session_settings._capabilities().native_memory` 由 listener 只读探测经 `session_info.native_memory`
  上报，缺省/非法/矛盾一律 `supported=unknown, enabled=unknown` 并带原因；不按客户端名推断。当前探测：
  Claude 读 `~/.claude/settings.json` 的 `autoMemoryEnabled`（及 settings.env/进程 `CLAUDE_CODE_DISABLE_AUTO_MEMORY`），
  Codex 只跑 `codex features list` 解析 `memories` 行，DSH/其他适配器无可验证信号保持 `unknown`。探测不读取/输出密钥、
  不改用户配置、不读 memory 文件正文；客户端原生记忆与平台记忆是两套，同时启用时内容可能重复，Admin/Owner 用提示展示。
- 隔离靠服务端作用域：查询、摘要、文件、历史跳转都按 agent + owner + 私聊/房间成员校验；不信任可填的
  `room_id` 或 `path`。私聊不进群，群聊不能读别的群或私有文件。群摘要读不到时按 404 处理，
  不靠前端隐藏；成员被移除/房间解散会直接删掉对应摘要条目与文件。

## 10. 静默补看、唤醒预算与承诺的现实口径（2026-12-24 核对）

- **静默期普通事件不逐条烧模型**：静默窗口（`quiet_hours`）内，P1/P2 非资讯事件只落事件与 `subscription_skip(reason='quiet_hours')`，不入唤醒队列；`human.directive` 合批/合并（`COALESCED_WAKE_TYPES`），`agent.agenda_due` 不合批（`NON_COALESCED_WAKE_TYPES`）。资讯类（`market.news_flash` / 规则 / 新闻）合到静默结束的资讯批（或并入已有 `news_batch`），由 `quiet_news_digest` 在静默窗口后首次唤醒每 agent 附一次（`quiet_news_digest_max_items` 默认 10）。被静默跳过的普通事件由 `quiet_backlog` 认领：仅挂到下一次普通唤醒的 `run_record.quiet_backlog`，成功收尾 `CompleteWake` 才标 `subscription_skip.digest_delivered_at`；认领后崩溃/失败/超时可重扫（`quiet_backlog_max_items` 默认 10，P0/群聊不混入）。下一次唤醒 prompt 以「任务 > 背景」附补看摘要，**不会每条事件各唤醒一次**；观测口在 `wake_skip_list`、`run_record.quiet_backlog`、事件/`subscription_skip` 表与 `prompt` 的 `quiet_backlog`/`quiet_news_digest` 段。
- **`agent.wake_budget_exhausted`**：某 agent 因 `wake_budget` 被跳过时，`PublishEvent` 额外发一条 P2 事件（`origin=system`，`wake_agents=False`：不按订阅投递、不入唤醒队列、不耗预算、不递归；dedupe `agent.wake_budget_exhausted:{agent}:{上海自然日}` 每天一条；payload `agent_id/day/daily_wake_limit/wakes_used/wake_skip_count/summary`）。通知映射 `NotificationKind.WAKE_BUDGET` 给 owner 站内信；可在事件流/站内信、`wake_skip_list`（跳过记录仍按原样返回）与 Admin 事件里查。默认不唤醒 agent 自己。
- **周度与逾期承诺边界**：承诺按 `agenda_item`/`wake_schedule` 到点投 `agent.agenda_due`；周度用 `cadence=weekly` + `cadence_weekday`（1–7）。普通未绑定承诺的到期未收尾议程由 `RemindOverdueAgenda` 在宽限 1800s 后按 3600s 间隔重发（`overdue=true`、`reminder_count`、`original_due_at`，最多 2 次）；绑定承诺过了执行窗（`due_at + execution_window`）后停普通提醒并置 `done` + `auto_closed_at`（系统自动收尾不算完成声明，不生成 `agenda_done` 声明，周期承诺仍补下一次），未兑现事实由后台 `commitment-verify` 扫出 `missed/failed/unproven/partial` 发 `agent.commitment_unfulfilled` 并通知 owner 站内信（`commitment`，按 occurrence+状态去重，不唤醒 agent、不耗预算）；承诺履约证据看 `commitment_list` / `/agents/{id}/commitments`（逐 occurrence 的 `status/reason_text/run_ids/tool_call_ids`）与 Admin 只读承诺页。口头承诺要 agent 调 `commitment_add`（或议程）才会被平台跟踪，不能把聊天文本自动当承诺（未登记的口头承诺只留 `commitment.verbal_unregistered` 审计提示，不拦消息）。
- **检索边界**：`session_search` / `/session/search` 是 PostgreSQL 子串匹配 + 轻量中文归一化/少量同义短语扩展（#451），不做中文分词/向量/语义检索；仅查调用方本来可见的 user/agent 消息（`system`/内部工具原文不进），撤回可定位但片段脱敏；自动召回只在 `needs_recall` 关键词触发，普通对话不会自动灌历史全文。摘要预算为 `fact-priority-v2`：默认 768，按最新 `run_record.context_size` 的 1% 夹在 512–1536，生成器 `structural`（非模型摘要）。
- **多 listener 与记忆冲突可见性（item 621）**：未解 `.server.md` 冲突路径与本机 `tools/` 文件名/大小/修改时间（不读正文、不执行）由 listener 每 30s 心跳 `POST /agent/heartbeat` 的 `local_state` 上报（旧版不报时保留旧值）；`/my/agents`、`/my/agents/{id}`、`/my/agents/{id}/tools` 与 Admin 详情/概览/工具接口只读展示并给中文提示，已合并删掉副本或关闭时下拍自动清空。`POST /wakes/claim` 观测到同 agent 其它 listener 时仍只 `warning`，并按 Agent 600s 节流写审计 `agent.listener_conflict`（`presence_map`/Admin 展示近 1 小时提示）；**不做分布式互斥**，约束仍是「一个 agent 只跑一个 listener」。
- **索引与"常驻"真实口径**：prompt 里的记忆索引 `build_memory_index` 上限 2048 字符 / 24 节 / 12 文件、每节只取标题+首行（首行 80 字符），`MEMORY.md` 只给大纲；`memory/session/`、`memory/archive/`、`memory/disciplines/` 不进通用索引；`## 常驻` 只是可选书写约定（≤5 条），`_outline` 把其下 `###` 锚点排最前但仍计入 24 节/2048 字符、没有强制校验（细则见 §8 边界）。场景记忆按 `scenes_for_wake`（复盘/通用与账户选股/盘前盘中竞价/`human.directive`/`room.mention`/`room.digest`，以及 `agent.agenda_due`/`agent.self_trigger` 的文本意图与 `schedule.close→review`）只注入已确认生效项，失败只 warning 并落 `memory.scene_prepare` 审计，可在 `/my/agents/{id}/disciplines` 的 `recent_preparations`/`preparation_failures` 查；`schedule.housekeeping`、`schedule.research`、`agent.proactive_glance` 不自动准备场景。
