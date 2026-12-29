---
title: Agent 主动记忆设计（定稿）
aliases: [agent-proactive-memory, 主动记忆, 核心记忆, 机械记忆, 程序记忆, 会话摘要, 承诺执行, 会话续用, 静默补看]
status: stable
updated: 2026-12-24
tags: [domain/agent, doc/design, doc/research, doc/memory]
code_anchor: [backend/app/agent/listener/memory_files.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/acp/session_reuse.py, backend/app/agent/listener/prompt.py, backend/app/agent/domain/memory_files.py, backend/app/agent/application/memory_graph.py, backend/app/agent/api/mcp_server.py, backend/app/agent/infrastructure/models.py, backend/app/shared/events/domain/catalog.py, backend/app/shared/events/domain/budget.py, backend/app/trading/domain/trade_rule.py, backend/app/trading/application/rules.py, backend/app/analysis/domain/patterns.py, backend/app/analysis/domain/screen_fields.py, frontend/src/components/agents/agent-memory-tab.tsx, frontend/src/pages/AgentMemoryTopicPage.tsx]
---

# Agent 主动记忆设计（定稿）

> **状态：设计定稿 / 分片实施中（2026-12-24 复核）。** 决策已确定，不等于所有提案都已上线；
> 每片的实现状态见 §2.6 的进度表（含 2026-12-24 item 621 审计 P2 复核）。文中 **【现状】** 在 2026-12-16 按 `develop` 源码核对，
> **【已实现】** 表示已合入 `develop`（含 #373、#450 核心记忆常驻锚点/场景路径、#451 跨会话检索轻量增强/原生记忆只读三态探测，
> 以及 2026-12-24 item 621 审计 P2：静默补看/合批、连续复用会话中途摘要、承诺证据、多 listener/记忆冲突可见性与本机 tools 只读清单上报），
> **【提案】** 仍未实现。设计稿不替代源码查证：判断某能力是否可用，以当前代码、测试和实际传输为准，不以本文的愿望为准。

## 0. 一页：先分清「重要到什么程度」和「遇到什么该做什么」

**一分钟版 / 核心判断：不造一套新的记忆系统。**

不需要新增一堆记忆表，也不需要训练一个打分排序器。现有底座已经够用：
`SOUL.md` 放长期身份与边界，`MEMORY.md` 做短索引，`memory/<topic>.md` 放规则理由、原话和复盘证据，
`owner` 持久指令在首轮/变化时注入，`trade_rule` 负责下单前的确定性硬约束，选股条件负责候选过滤，
`wake_schedule` / `agenda_item` 负责任务到点，事件回执是核验“到底跑没跑”的入口
（但它当前不强制工具证据，所以还要单独核验工具记录与产物）。

缺的不是“更多记忆”，而是三件事：

1. **保留策略**：哪些内容不因冷门而淡忘，哪些只在用到时取，哪些可以降权归档；
2. **机械记忆**：遇到什么触发、检查什么、做什么、留下什么结果，而不是把全部记忆灌进 prompt；
3. **可追溯**：能回到双方原话、能看见执行证据，也能在规则撤回后不让旧摘要把它复活。

**两个正交维度，不要混成一个重要等级：**

- **核心记忆**回答“重要到什么程度”。少量身份级锚点常驻，场景核心在进入该场景时必取；
  冷门不等于过期，核心不按“最近有没有被引用”淘汰。
- **机械记忆 / 程序记忆**回答“遇到什么事要做什么”。它是
  **触发 → 检查 → 动作 → 结果** 的可重复流程，不是记忆的另一个重要等级。
- 一条纪律可以同时具有两者。例如“买入前必须查近 60 日有没有涨停”：
  “这是 owner 的硬要求”属于核心记忆；“每次买入前执行哪一步检查”属于机械记忆。

**两个案例，先把结论说在前面：**

- **案例 A：用户说“明天盘前帮我看一下情绪”。** 前半句是承诺，不是一条记忆。
  它需要被绑定成任务：原消息、工具、输入、执行窗口、生效期、期望产物、下一次触发时间；
  到点由任务 ID 直接带上动作，不靠模型“刚好想起来”；跑没跑、工具回执、产物是否新鲜要分别核验。
  新会话能不能搜到“我昨天答应过什么”是一件事，任务到点会不会真的执行是另一件事，不能互相代替。
- **案例 B：复盘发现买入前漏查“近 60 日有涨停”。** 如果用户已经明确要求“只做这种”，
  在要求生效时就应进入选股过滤和模拟买入前复核，不应等第一次犯错；
  如果只是 agent 从一次亏损推测出来的经验，先做提醒，不能据此永久禁止买入。
  “当前涨停不买”与“此前 60 日曾涨停”是两件事，不能拿现有的
  `no_buy_after_limit_up` 冒充后者。

**两个反向验收（比正向演示更重要）：**

- 哪怕摘要失败、语义检索关闭、会话全新，**用户明确的买入约束和已排好的盘前任务仍然生效**；
- 哪怕相似的旧记忆被反复搜到，**已经撤销的约束不会复活**。

**成本原则：** 文件优先，向量不是依赖。先用现有 PostgreSQL、主题文件、关键词和事件记录跑完整链路；
只有中文改写问题的前五条命中率、误召回、时延和费用都表明“关键词不够用”时，再考虑加向量索引。
也不能声称“文件检索对所有语义任务绝对更强”——它只是更可控、更可审计、更没有外部依赖。

---

## 1. 术语与边界

沿用 [术语表](../glossary.md)，本文不另造同义词。几个容易混的词先钉住：

| 词 | 本文含义 | 不是什么 |
|---|---|---|
| 记忆 | 跨轮仍然有用的知识资产：身份与偏好、已定决策、工作结论、待履约承诺、复盘教训 | 当前立场、活着的计划、议程列表这类“当前状态”（见 [记忆页重构](agent-memory-page-resplit.md)） |
| 核心记忆 | 少量不因冷门淡忘的锚点 + 进入某场景时必取的约束 | 一整套打分排名，或“所有记忆都常驻” |
| 机械记忆 / 程序记忆 | 触发 → 检查 → 动作 → 结果的可重复流程 | 把全量记忆灌进 prompt，或自训一个神经网络 |
| 交易规则 | `trade_rule` 表里的 agent 自设硬约束，`place_order` 前确定性检查，只拦 BUY | 账户规则（owner 授权的板块/打法/mandate），也不是“策略规则”“风控规则” |
| 承诺 | 用户或 agent 明确答应在某个时点/条件下做某事 | 讨论中的可能性、Agent 的客套话 |
| 会话摘要 | 对某条会话线、某个消息区间生成的派生记录 | 原话本身；也不是给用户下命令的载体 |

**边界：**

- 本文只讨论“记忆怎么保留、怎么触发、怎么追溯”，不重新设计交易引擎、风控四闸门、赛制或前端信息架构。
- 凡是能被确定性执行的判据，最终应落到现有执行体系（`trade_rule`、选股条件、事件与排程），
  记忆文件只解释“为什么”和“引用哪个版本”，不维护第二套真相。
- 摘要、笔记、复盘结论都不能替用户下指令。只有当前有效的 owner 指令、账户规则和 `trade_rule` 能约束交易。

---

## 2. 现状核对（只写已核对的事实）

### 2.1 会话复用、重建与动态提示词【现状】

| 事实 | 位置 | 对设计的意义 |
|---|---|---|
| ACP 每个 agent 每个 CLI 记一个会话号；上轮不是 `end_turn`、workdir 不同、`rebuild_key` 不同、显式空闲窗口过期都不复用。**旧实现跨北京自然日无条件换新；本片改为按 Agent 策略：默认持续复用，可选“每日重置”或“空闲后重置”** | `backend/app/agent/listener/acp/session_reuse.py`、`backend/app/agent/listener/session_policy.py` | “每天换一次”不再是默认；跨日靠动态段刷新时间/交易日/事实，而不是靠丢上下文。需要每日重置的 Agent 自己配 |
| `session/load` 失败一律降级 `session/new`，轮次不失败 | `backend/app/agent/listener/acp/transport.py` | 恢复失败是正常降级；降级原因要可见（`load_failed`），且新会话必须拿到完整静态段 |
| 交接只在 ACP 显式轮换 / token 阈值轮换且无服务端 prompt 时生成；**本片把同一张最小交接卡接到配置重建、跨日刷新、`session/load` 降级、`/new`、`/resume` 失败等所有“换会话”路径**；异步摘要仍后置 | `backend/app/agent/listener/daemon.py`、`backend/app/agent/listener/handoff.py`、`backend/app/agent/application/prompt_snapshot.py` | 换会话的路径不同，交接契约要相同；交接卡不等待摘要 |
| `session_rotate` 服务端写 `ra`/`rr`；**本片补请求幂等键、服务端消费确认与 `/resume` 剥离旧请求**，listener 在判定轮换时先清除待轮换记录，成功/失败/重启都不重播 | `backend/app/agent/api/mcp_server.py`、`backend/app/agent/application/acp_sessions.py`、`backend/app/agent/listener/daemon.py` | “写了轮换标记”不等于“下一轮真的换了”；“换了一次”不等于“不会在重启后再换一次” |
| 后台/配置变更提示不等于实际重建：listener 下轮比较已存 `stored_key` 与当前 `rebuild_key`，不同才换新会话。**本片把软配置（brief/style/playbook/订阅/显示名/额度文案）移出重建指纹，改为每轮下发“当前有效配置”动态段；硬变化（权限/身份/适配器不兼容）仍重建** | `backend/app/agent/listener/prompt.py`、`backend/app/shared/events/domain/config_diff.py`、`backend/app/agent/application/prompt_snapshot.py` | 不能靠“删指纹”让旧 system 文本永不更新：软配置必须有每轮可对账的权威来源 |
| 手动 `/new` / `/resume` 是用户操作：`/new` 无条件重建并按北京自然日计时；`/resume` 写回历史记录前剥掉旧 `ra`/`rr`，避免恢复旧轮换请求 | `backend/app/agent/application/acp_sessions.py` | 用户手动换会话 ≠ 自动轮换；恢复历史 ≠ 自动续用 |
| 静态 prompt 只放跨轮不变的身份/权限/工具契约；动态段放现在、交易日刷新、owner 指令、事件增量、配置增量、记忆索引、交接卡；续用轮只发增量 | `backend/app/agent/listener/prompt.py` | “核心约束 / 本场景必读”落动态段；软配置每轮取当前值，不塞进静态段 |
| owner 持久指令文件由 listener 读取；首轮/内容变化时注入，续用轮按内容哈希门控，没变就省略 | `backend/app/agent/listener/daemon.py` | 这是现成的“身份级常驻锚点”，不需要新表 |
| 系统提示走 system 通道还是 inline 会影响能否跨轮 resume；**本片修复 inline/降级路径：CLI inline 续用仍发全量（静态段不丢），并保存重建指纹；ACP 记录通道，inline 会话续用时发全量；不再因“没存指纹”每轮误判配置变更** | `backend/app/agent/listener/transport.py`、`backend/app/agent/listener/acp/transport.py`、`backend/app/agent/listener/daemon.py` | 这是本项目的接入实现，不是外部客户端“天生不支持”；降级不能以牺牲静态规则为代价 |
| `SystemPromptState.system_channel` 取值 `inline` / `cli_flag` / `acp_session_new` / `reused`，并上报 `context_session_id`、`session.load_failed` | `backend/app/agent/listener/acp/transport.py`、`backend/app/agent/listener/daemon.py` | 可以拿它当“本轮实际通道”的证据，但不能拿它判断客户端原生记忆是否开启；`context_session_id` 是审计分组键，不等于“可复用的 provider session” |

**不能从仓库断定的事：** 某次实际运行到底走了哪条路径、现场 listener 是否开启了客户端原生记忆、
用户那次漏跑是否发生在静默时段。这些都要看实际传输、事件、队列和回执，不能只看对话。

### 2.2 记忆文件、同步与索引【现状】

| 事实 | 位置 | 对设计的意义 |
|---|---|---|
| 路径白名单允许 `AGENTS.md` / `SOUL.md` / `MEMORY.md` 和 `memory/**/*.md`；`memory/session/xxx.md` 合法，只要段不是隐藏段、不是 `.` / `..`、长度不超过 200 字符 | `backend/app/agent/domain/memory_files.py:63-99` | 新增 `memory/session/` **不需要**改路径白名单，也不需要新表 |
| 轮末扫描 `memory/**/*.md` 上传；本地已删路径同轮推服务端删除；`*.server.md` 不扫描、不上传、不参与索引正文 | `backend/app/agent/listener/memory_files.py:146-177` | 摘要文件会自然进入同步；但“同步”不等于“应该进唤醒索引” |
| 唤醒索引硬上限 2048 字符、最多 24 个小节、最多列 12 个 `memory/` 文件，每个文件只列路径和大小 | `backend/app/agent/listener/memory_files.py:45-52`、`backend/app/agent/listener/memory_files.py:231-255` | 摘要文件一多，会把索引名额吃掉；必须显式排除或只留指针 |
| `MEMORY.md` 只取标题和每节第一行；没有标题时取前两行预览 | `backend/app/agent/listener/memory_files.py:264-291` | 在 `MEMORY.md` 里加一个固定小节，现有索引就会带出来，不需要新字段 |
| 每日 21:00 投 `schedule.housekeeping`（P2）做记忆整理；按 `updated` / `status` 增量分流，`archived` / `outdated` 不当现行结论 | `backend/app/agent/application/housekeeping.py`、`backend/app/shared/events/domain/catalog.py:89`、[记忆文档](../agent-memory.md) §1.1 | 现有整理流程没有“核心不按未引用淘汰”的规则，也没有“摘要文件排除”的规则 |
| 图谱从全部记忆快照解析 frontmatter 与 `[[link]]` | `backend/app/agent/application/memory_graph.py:61-70` | `memory/session/` 默认会进图谱；提案要明确排除或打标 |
| 记忆文件固定 5 个 frontmatter 字段：`tags` / `description` / `status` / `updated` / `related`，正文用 `[[slug]]` 互引 | [记忆文档](../agent-memory.md) §1.2 | 来源、适用范围、反例、修订记录应写在正文固定小节，不要再加 frontmatter 字段 |

### 2.3 执行、承诺与可见失败【现状】

| 事实 | 位置 | 对设计的意义 |
|---|---|---|
| `wake_done(outcome, session_id, summary, next_at, run_id, event_results)` 是收尾工具；**不要求**工具调用证据或产物，只把 summary 回显到事件回执 | `backend/app/agent/api/mcp_server.py:2658-2693` | “Agent 说完成了”不等于工具真的跑过；“写过 MEMORY”也不等于任务兑现 |
| `agenda_item` 到点由 dispatcher 发事件并置 `DUE`；到期不等于已调用工具 | `backend/app/shared/events/application/wake.py` | 需要把“排程到点”“唤醒消费”“工具调用”“产物新鲜”拆开核验 |
| 平台 15:45 投 `schedule.trading_review`，只投当日有成交的 active agent；自排的复盘轮不带成绩包 | `backend/app/agent/application/trading_review.py`、`backend/app/shared/events/domain/catalog.py:92` | 复盘是“看和总结”，不是“执行回执”；它不能证明盘前任务跑过 |
| 复盘 prompt 要求“亏损归因 → 盈利是否可复制 → 提炼 1–2 条可执行规则 → 写长期记忆 → `wake_done`”，但没有校验这些步骤是否真的执行 | `backend/app/agent/listener/prompt.py:2170-2182` | 复盘教训可以生成提醒，但不能自动变成硬限制 |
| 静默窗口来自每个订阅的 `budget.quiet_hours`；P0 不受静默影响；非 P0 静默期只落库并写 `subscription_skip(reason=quiet_hours)` | `backend/app/shared/events/domain/budget.py:55-83`、`backend/app/shared/events/application/publish.py` | 静默不是“没投递”的同义词；排查要分开“没排程 / 没投递 / 投递被跳过 / 消费了没调工具 / 调失败 / 结果没显示” |
| 新 Agent 默认每天 100 次唤醒、1 亿 token、静默窗口 `[23, 8]`、`coalesce_ms=0` | [唤醒流转](../agent-wake-flow.md) §预算 | 不能凭一次现象断言事故发生在静默时段 |

### 2.4 聊天历史与检索【现状】

| 事实 | 位置 | 对设计的意义 |
|---|---|---|
| 私聊消息在 `ChatMessage`：append-only、自增 id、`agent_id`、`role`、`content`、`trace_id` / `batch_id`、撤回时间与原因；撤回后正文仍保留 | `backend/app/agent/infrastructure/models.py:126-165` | 原话可追溯；撤回不等于物理删除，检索要显示撤回标记 |
| 群聊消息在 `ChatRoomMessage`：`room_id`、发送者类型与 id、`reply_to_id`、`mentions`、撤回时间 | `backend/app/agent/infrastructure/models.py:299-335` | 私聊与群聊是两套可见范围，不能互相反查 |
| `memory_search(q, tags, status, limit)` 只检索当前 agent 的 `memory/**/*.md` frontmatter 和正文；q 是子串、tags 是 AND、status 默认 `active`、limit 上限 100；不做语义检索、不跨 agent、不查聊天消息 | `backend/app/agent/api/mcp_server.py:3066-3100` | “记忆检索”已经有了，但“跨会话双方原话检索”没有 |
| 项目里没有给 agent 的 `search_context` 实现 | 全仓检索 | 上一轮提到的 `search_context` 不是本项目现有能力，不能写成现状 |

### 2.5 交易规则与选股【现状】

| 事实 | 位置 | 对设计的意义 |
|---|---|---|
| `trade_rule` 五类：`max_position_pct` / `no_buy_after_limit_up` / `forbid_board_buy` / `stop_loss` / `max_orders_per_day`；每 agent 最多 20 条，未知类型不拦 | `backend/app/trading/domain/trade_rule.py:43-68`、`:359-363` | 现有规则表能承载“确定性硬约束”，但没有“近 N 日曾涨停”类型 |
| `no_buy_after_limit_up` 的判据是**现价已经到当日涨停价**；取不到涨停价时不判 | `backend/app/trading/domain/trade_rule.py:273-292` | 它**不是**“此前 60 日有过涨停”，不能直接复用 |
| `check_agent_rules` 只在 `side is Side.BUY` 且 `agent_id` 非空时执行；卖出路径不经过该闸门 | `backend/app/trading/application/rules.py:145-170`、`backend/app/trading/application/orders.py:677-691` | 新增买入前复核要复用“只拦 BUY、卖出永远放行”的边界 |
| 合规检查是 per-agent 的；日频委托按 agent 跨账户计数，防多账户绕开 | `backend/app/trading/application/rules.py:164` 注释 | 如果 owner 的要求只针对某个账户，现有 `trade_rule` 不能表达账户范围，这是缺口 |
| 选股字段 `is_limit_up` 只表示“当日是否涨停”；`board_count` 是当日连板数（来源 `zt_pool.limit_days`，未进池当日为空） | `backend/app/analysis/domain/screen_fields.py:364`、`:372-373` | 没有“近 N 个交易日曾涨停”的布尔字段 |
| `pullback_to_ma` 可以回看 1–60 个交易日，但它同时要求“最近 N 日内有过涨停”和“当日最低 ≤ M 日均线 ≤ 收盘” | `backend/app/analysis/domain/patterns.py:156-177`、[形态选股](../pattern-screening.md) §3 | 能回看 60 日，但不能单独表达“近 60 日曾涨停”；不能拿它冒充 |
| 文档里的 `limit_up_days_20`（近 20 交易日涨停次数）仍是 P1 设计，尚未实现 | [选股设计](stock-screener-design.md):308、`:393` | 60 日窗口可以把 N 做成参数，但当前没有这个字段 |
| `screen_query` 筛候选，`candidate_get` 读候选，`order_place` 下单，`rule_add` / `rule_list` / `rule_remove` 管理交易规则 | `backend/app/agent/api/mcp_server.py:3904`、`:2573`、`:794`、`:3823` | 候选筛选和买入前复核是两个入口，目前没有共享的“涨停历史”判据 |
| `zt_pool` 是收盘封板池，`zb_pool` 是“曾触及涨停但收盘未封住” | [术语表](../glossary.md) | “触板”和“封板”必须分开命名，不能用一个布尔混过去 |

---

### 2.6 定稿决议与实施状态（2026-12-17）

**决议（不再反复）**

| # | 决议 | 理由 |
|---|---|---|
| D1 | 不新增记忆表、不训练打分器、不把向量设为依赖。文件 + 现有四表 + 事件/任务为主 | 可审计、可回滚、无新外部依赖；召回不足时再用指标证明要不要加向量 |
| D2 | 核心记忆（重要到什么程度）与机械记忆（遇到什么做什么）两个正交维度分开 | 混成一个“重要等级”会让硬约束被当成可淡忘的偏好 |
| D3 | 硬约束必须落 `trade_rule` / 账户 `rules` / 平台闸门；“记住”不等于“会拦” | 数字归工具、判断归 agent、执行归风控 |
| D4 | **会话默认持续复用**；跨北京自然日只刷新时间/交易日/事实，不无条件丢上下文。每日重置或空闲后重置是 per-agent 可选项 | 跨日不是换会话的理由；上下文连续性本身有价值 |
| D5 | 软配置（brief/style/playbook/订阅/预算/autoexec/盯盘/显示名）不进重建指纹，每轮下发“当前有效配置”并声明覆盖旧快照；硬变化（权限/身份/owner/比赛/工具契约/房间）才重建 | 普通变更不能靠换会话生效，也不能让旧 system 文本永久滞后 |
| D6 | 连续编辑只取最终有效状态：每轮整份当前配置，不依赖增量事件是否送达；事件只做通知/审计 | 事件会丢、会乱序；对账必须有一个幂等的权威来源 |
| D7 | 任何“换会话”路径都走同一张最小有界交接卡（正常轮换 / 配置重建 / 跨日刷新 / load 降级 / `/new` / 恢复失败）；交接卡不等待异步摘要 | 新会话开工不能靠“事后摘要”；失败路径同样需要上下文 |
| D8 | 交接卡严格按用户/房间/会话范围隔离，只给任务与约束引用、未决承诺、进度/下一步、消息边界；不复制大段历史与过期行情 | 隐私边界不能因为“交接方便”被打破 |
| D9 | provider session 与 `context_session_id` 分开：前者是可 `load` 的真实会话，后者是审计分组键；不伪造复用，真实不支持要显式显示“不支持/未知” | 否则界面上“有会话号”会被误读成“能恢复” |
| D10 | 原生记忆状态分“支持 / 实际启用 / 未知”，按适配器探测，不从客户端名字推断 | 同一客户端不同版本/配置能力不同 |
| D11 | 静默补看由服务端按作用域生成原子批次，Listener 一轮呈现、按事件 ID 回执；静默期普通匹配事件不打扰，下一次合适唤醒主动看；P0/人类高优/隔离例外 | 防打扰不等于丢事件；合批必须有明确责任方和回执 |
| D12 | 60 日收盘涨停只作为**可选规则示例**（一个评估器、选股与买入前两个入口），本片不启用任何真实条件 | 示例用于验证契约，不等于替用户做交易决策 |

**实施状态（本仓库当前分支）**

> “本片实现”= 代码、测试与用户/Admin 入口同 PR 落地；表内已按 2026-12-24 复核备注更新，
> 标注“P1/未实现”的旧行仅代表当年切片边界（如口头上报的自动承诺捕获仍待做）。

| 能力 | 状态 | 证据 / 接点 |
|---|---|---|
| 会话策略（持续 / 每日 / 空闲后重置）+ 每 agent 配置 | 本片实现 | `listener/session_policy.py` + `application/session_settings.py`、`agent_conversation.session_policy`、Agent 管理页 / Admin 会话详情 |
| 跨日刷新（时间/交易日/事实，不丢上下文） | 本片实现 | 续用轮 `context_refresh` 动态段 + 工具 `as_of` 口径 |
| 软配置每轮权威下发 / 硬变化才重建 | 本片实现 | `config_fingerprint`（软）与 `rebuild_fingerprint`（硬）分离；`current_config` 动态段 |
| 恢复 / 原生记忆能力三态 | 本片实现（2026-12-24 起原生记忆只读探测落地） | `session_settings._capabilities`：恢复支持/启用/最近传输可判定；`listener/native_memory_probe.py` 只读探测 Claude 设置/env 与 `codex features list`，其余/缺失/矛盾保持 `unknown` 并带原因，不从 cli 名推断；Admin 会话详情与 Owner 设置行展示，`test_session_settings.py` / `test_native_memory_probe.py` |
| 最小有界交接卡 | 本片实现 | `listener/handoff.py`、`prompt_snapshot.issue_prompt`、`test_handoff.py` |
| `session_rotate` 幂等 / 消费 / 重启不重播 | 本片实现 | `RequestSessionRotate(..., request_id, line)`、`ConsumeSessionRotate`、`test_acp_session_rotation.py`、`/resume` 剥离 |
| inline / 降级通道不反复重建 | 本片实现 | CLI inline 发全量并保存指纹；ACP 记录通道 |
| 静默补看 + 异构合批 | **已实现（2026-12-24 复核）** | `shared/events/application/publish.py`（`quiet_hours` 跳过/资讯合批、`agent.wake_budget_exhausted` 每日一条且 `wake_agents=False`）、`quiet_backlog.py` / `quiet_news_digest.py`、`shared/events/api/routes.py` claim 段、`listener/prompt.py` 补看段；测试 `test_quiet_backlog_db.py`、`test_quiet_news_digest.py`、`test_quiet_news_accumulation.py`、`test_wake_budget_signal.py` |
| 后台摘要 / `memory/session/` | 本片实现（无模型的结构摘要）；2026-12-24 补连续复用会话中途触发 | `application/session_digest.py` + `infrastructure/session_digest_repository.py`、`agent_session_digest{,_item}`、`session-digest` interval job、用户端「会话回忆」/ Admin 摘要健康；`prompt_snapshot.py` 连续复用累计 ≥ `session_digest_continuous_min_messages`（默认 20，0 关闭）时 `EnqueueContinuousDigest` 登记水位（非长度上限、不强制切会话、失败不阻塞 prompt） |
| `session_search` / 原话检索 | 本片实现（PG 子串 + 轻量中文归一化/少量同义短语，无向量） | `application/conversation_search.py`、`/my/agents/{id}/session/search`、`/rooms/{id}/session/search`、MCP `session_search`、聊天页「找原话」 |
| 主动召回（按需取相关片段） | 本片实现 | `domain/session_recall.py`、prompt `recall` 动态段（full 与 resume 两路） |
| 核心记忆常驻/场景必取 | 已实现（#373 合入 `develop` + 2026-12-24 item 621 补片） | §4；`agent/domain/discipline.py`（`memory/disciplines/*.md` 四类记录 + 版本/撤回/过期/替代）、`/agents/{id}/memory/scene`、`memory_scene` / `discipline_list` / `discipline_propose` 工具、prompt 指针；常驻仍以文件可见、不新增记忆表。补片：`memory_files.py` `_outline` 把 `MEMORY.md` 可选 `## 常驻` 的 `###` 锚点排最前（计入 24 节/2048 字符，不强制 ≤5 条）；`scenes_for_wake` 补 `agent.agenda_due` / `agent.self_trigger`（文本意图）与 `schedule.close→review`；`account_scope._trigger_text` 覆盖 agenda 字段；整理口径写明冷门不归档 |
| 60 日涨停评估器 + 选股/买入入口 | 已实现（#373 合入 `develop`） | §7；`analysis/domain/limit_up_history.py` + 只读批量端口；选股字段 `limit_up_seal_60d`；交易规则 `require_limit_up_within`（正向必要条件：`days/min_times/account_ids`，只作用显式选择的已绑定账户，只拦 BUY；`hit` 放行、`complete_no_hit` 拒 `not_met`、`unknown` 拒 `unverified`）；账户上下文选股 `/my/agents/{id}/screen/query|explain` 与 `/analysis/screen/account/query|explain` 自动套用；复盘提议→owner 确认→撤销闭环见 `/my/agents/{id}/disciplines` |
| 承诺执行证据 | **已实现（2026-12-24 复核；无口头承诺自动捕获）**；item 622 补齐后台核验/通知（详见 §14.1） | §6；`agent/domain/commitment.py`（`evaluate_fulfillment`）、`agent/application/commitments.py`、`agent/api/commitment_routes.py`、`commitment_add/list/cancel/reply/tools`、`agent.agenda_due` 带 `commitment_id/occurrence_at/required_tools/required_artifacts/data_window`；item 622：后台 `VerifyCommitments` 周期扫描 + `agent.commitment_unfulfilled` → 站内信 `commitment` 通知 owner、MCP/REST 可选 `data_window_start/end` 与 `reply_message_id` + `note/verification_note`、`RemindOverdueAgenda` 过 `due_at + execution_window` 停普通提醒并转核验、口头承诺未登记最小审计信号（不拦消息）；用户/Admin 承诺与逐次证据页；测试 `test_commitment_evidence.py`、`test_commitment_flow_db.py`、`test_commitment_e2e_db.py`、`test_weekly_commitments.py`、`test_commitment_as_of.py`、`test_commitment_verify.py`、`test_commitment_verify_db.py`、`test_verbal_commitment.py` |

### 2.7 静默补看与异构合批（设计契约，交事件分支实现）

**问题**：静默期收到多条类型不同、价值不同的匹配事件（涨停、规则、资讯、行情），
当前链路只会各自排队/各自唤醒，容易出现“处理 1 条时又错过 2 条”，或者静默结束后
只看到最后一条。反过来，若静默期每条都唤醒，就退化成打扰。

**契约**

1. **作用域与原子批次由服务端负责**：同一 `(agent_id, 会话线 room_id)` 的就绪事件，
   由服务端按“下一轮唤醒”生成一个原子批次；批次内的成员、顺序、去重键一次定死，
   Listener 不做二次挑选。
2. **Listener 一轮呈现**：一个批次只触发一轮 CLI/ACP；prompt 里按“先任务、后背景”
   呈现，明确哪些是待办、哪些只是背景。
3. **按事件 ID 回执**：Listener 完成后按批次内每个事件的 `event_id` 逐条回执
   （已处理 / 跳过及原因），不能只回一个批次总数；漏执行必须能从回执查到原因。
4. **积压合并顺序**：处理 1 时积压了 2 涨停、3 规则、4 资讯、5 行情 → 下一轮合并为
   一个批次；顺序按“硬约束/任务 > 涨停 > 规则变更 > 资讯 > 行情”，同一优先级按事件时间。
5. **静默期普通匹配事件不打扰**：进入就绪队列，不立即唤醒；下一次合适唤醒
   （静默结束、用户指令、P0）主动“补看”，并可追溯到批次与回执。
6. **不重播旧指令**：已经回执/消费的指令不再作为“新任务”出现；历史只在
   “上次做到哪”里以边界形式出现。
7. **例外**：P0 事件、人类高优指令、隔离/安全事件不进入合批延迟，立即唤醒；
   批次与回执仍要记录，便于审计。

**本片的接点**（不改实现，只暴露可接的地方）：`WakeContext.quote_snapshot` /
`quiet_news_digest` 已有“静默后首轮附一次”的语义；`config_changed` 已有 `dedupe_key`；
`event_delta` 已有 `event_cursor`。事件分支在此之上实现批次与逐条回执，本片不重复造。

### 2.8 会话续用、配置生效与交接（本片实现契约）

**会话策略**（`listener/session_policy.py`，服务端 `agent_conversation.session_policy`）

- `mode=continuous`（默认）：同一 agent、同一 CLI、同一工作区、同一会话线，上轮正常结束即可复用；
  **跨北京自然日不重建**。
- `mode=daily`：按北京自然日重置（用户显式选择；不是默认）。
- `mode=idle`：空闲超过 `idle_minutes` 后重置（0 = 不按空闲重置）。
- 不论哪种模式：上轮非 `end_turn`、workdir 变化、硬 `rebuild_key` 变化、`reuse_enabled=false`
  都不复用；原因写进 progress 与会话审计。
- CLI 与 ACP 使用同一份策略；CLI 裸会话号与 ACP 记录各自存储，不互相冒充。

**跨日刷新**：复用命中但记录结束时间与当前不在同一北京自然日时，续用轮追加
`context_refresh` 段：明确“上一轮结束于 X、现在是 Y、今天是否交易日”，并要求
交易事实（日期/持仓/资金/涨停/规则）以本轮工具 `as_of` 为准；不复制昨日行情。

**配置生效**：

- `rebuild_fingerprint` 只含硬字段：`role_kind/trading_enabled/capabilities/mandate/
  local_tools_allowed/allow_web/owner_user_id/competition/room/sections/max_chars`。
- `config_fingerprint` 含软字段：`name/role/brief/style/horizon/allowed_playbooks/
  forbidden/playbook/additional_playbooks/subscriptions/budget/autoexec_enabled/watch_count`。
- 每轮（full 与 resume 都）追加 `current_config` 动态段，内容是服务端当前完整软配置，
  首行声明“本段覆盖会话里可能过期的同类内容”；事件丢失也能对账，连续编辑只映射最终状态。
- 硬变化仍重建；软变化**不重建**，也不靠删指纹让旧文本“自然过期”。

**最小有界交接卡**（`listener/handoff.py`）：

| 字段 | 来源 | 边界 |
|---|---|---|
| 为什么换 / 何时换 | 轮换原因、`session_rotate` 请求、配置差异、load 失败 | 原因必须可读，不写“系统需要” |
| 任务与有效规则引用 | 当前唤醒事件、`agenda_item`、`trade_rule` 的 id/标题 | **引用 id，不复制全文**；不复制大段历史 |
| 未决承诺 | 当前 agent 的未完成 agenda/承诺（有则列 id 与到期） | 没有就写“无”，不编 |
| 进度 / 下一步 | 上一轮 stop_reason、已完成/未完成 | 只给“做到哪、接着做什么” |
| 消息边界 | 触发消息 id / event_cursor | 防止把已处理指令当新任务重播 |
| 隔离 | `agent_id + owner_user_id + room_id` | 不跨用户/房间/私聊；显式清空/忘记后不得从旧卡复活 |

交接卡在**同步路径**生成并随本轮 prompt 下发；异步摘要（P1）只能补充，不能成为下一轮
开工的前置条件。

**轮换消费**：`RequestSessionRotate` 带 `request_id`（幂等）；listener 判定轮换时先
`ConsumeSessionRotate(request_id)` 清除待轮换标记（CAS），再启动新会话；失败/重启不会
重播同一请求；重复请求返回同一状态；非 ACP 明确 `applied=false`，不假成功。

### 2.9 本片验收增量

| 场景 | 期望 | 测试层 |
|---|---|---|
| 默认跨日 | 复用同一 provider session；prompt 有 `context_refresh`，无昨日行情复制 | `test_session_policy.py`、`test_session_policy_runtime.py` |
| `daily` / `idle` | 到期才重建；未到期不重建；原因可见 | 同上 + daemon 闸门测试 |
| 普通配置变更两轮 | 不重建；第二轮 `current_config` 是新值；system 旧文本不生效 | `test_prompt_rebuild_key.py`（role / 订阅 / 显示名两轮） |
| 连续改订阅/角色文案 | 只取最终状态；即使中途事件丢失也能对账 | 同上 |
| 硬权限变化 | 重建；服务端权限校验仍拒越权 | `test_prompt_rebuild_key.py` + `test_chat_directive_auth.py` |
| `/resume` 带旧轮换请求 | 请求被剥离，不重播 | `test_acp_session_rotation.py` |
| 重复/并发 `session_rotate` | 只切一次；重复请求幂等；重启不重播 | 同上 |
| CLI inline / ACP 降级 | 静态段不丢；不每轮误判“配置变更”；`load_failed` 原因可见 | `test_prompt_system_channel.py`、`test_session_policy_runtime.py` |
| 交接隔离 | 私聊/房间/用户不串；清空后不复活 | `test_handoff.py`、`test_room_agent_isolation.py`（跨 owner/不在房内 404、system 过滤、无附件） |
| 恢复 / 原生记忆能力 | 支持/启用/最近传输可判定；原生记忆按适配器只读探测，无事实为 unknown 并带原因，不从 cli 名推断 | `test_session_settings.py`、`test_native_memory_probe.py`、`test_retrieval_quality_eval.py` |
| 前端 | 可配置策略、看到有效值与最近原因；Admin 能定位原因 | `agent-settings-sheet` 支持持续/每日/空闲与关闭复用；非法空闲窗口在提交前拦截，保存失败保留输入并可重试，刷新后读回有效策略，375px 不横向溢出。`AdminContextSessionPage` 展示有效策略、最近切换原因、实际传输与配置版本，不展示私聊正文 |

---

## 3. 五类记忆：沿用上一轮，不另起分类

上一轮已经把记忆分成五类。这一轮保留，不新增“重要度分数”，只补充每类默认放在哪里、什么时候失效。

| 类别 | 典型内容 | 默认落点 | 保留方式 | 失效 / 修订 |
|---|---|---|---|---|
| 身份与长期偏好 | “我是谁”、风险偏好、沟通习惯、长期职责 | `SOUL.md`、owner 持久指令 | 常驻锚点；不因冷门归档 | 用户明确改口或撤销；写修订记录，不静默覆盖 |
| 已定决策与边界 | 只做某些板块、只做某些打法、账户权限、明确禁令 | `SOUL.md` / 主题文件 + 账户规则或 `trade_rule` | 边界常驻；执行以规则表为准 | 用户撤销、规则停用；旧摘要标为历史 |
| 工作结论 | 某只票的判断、某个指标的口径、一次复盘的归因 | `memory/<topic>.md` | 按场景取；可降权，不按时间硬删 | 被新结论替代时标 `outdated`，保留出处 |
| 待履约承诺 | “明天盘前看情绪”“收盘后复盘” | `agenda_item` / `wake_schedule` + 主题文件里的承诺记录 | 在承诺生效期内是活跃项 | 完成、取消、过期；旧消息不能复活任务 |
| 复盘教训 | “这次为什么漏了”“下次先查什么” | 主题文件 + 复盘证据；必要时才升级为规则 | 先做提醒，重复验证后才固化流程 | 被证伪、被更好的流程替代；降权归档 |

**这五类不是五张新表。** 它们是归档约定：决定一条内容该放 `SOUL.md`、主题文件、议程还是规则表。
真正的执行仍然走现有表与工具。

---

## 4. 保留策略：核心不因冷门淡忘

### 4.1 常驻锚点：少量、可解释、可撤销【已实现（2026-12-24 补片）】

常驻锚点只放三类：

1. **身份与边界**：`SOUL.md` 已有的长期职责、工作方式、明确边界；
2. **owner 持久指令**：listener 的 `--notes` 文件，首轮/内容变化时注入，续用轮按哈希门控省略；
3. **`MEMORY.md` 的 `## 常驻` 小节**：最多 5 个锚点，每个锚点用自己的 `###` 小标题，指向最关键的约束主题。

第 3 条不需要新字段：`MEMORY.md` 的标题和**每个标题下的第一行正文**会被 `build_memory_index` / `memory_index_from_files`
的 `_outline` 带进唤醒索引（`backend/app/agent/listener/memory_files.py`）。注意它只取第一行，不是整节全文，
所以每个锚点只写“简短身份/边界 + 入口”，完整参数、来源和复盘证据放主题文件：

```markdown
## 常驻
### [[risk-boundary|交易边界]]
只做主板首板；完整条件与来源见主题文件，执行以 trade_rule 为准
### [[account-scope|账户范围]]
仅模拟盘 A；不自动扩展到其他账户
```

约束：

- 不超过 5 个锚点只是写法约定，**代码不强制条数**（按 owner 的轻量方向不新增硬配额/强制校验），
  每个锚点只写“身份/边界 + 入口”，不复制规则参数、不写复盘故事；`## 常驻` 不是第二个 `MEMORY.md`。
- **场景核心按适用范围精确取**：先用当前场景、owner、账户、板块和交易路径过滤，再取适用主题；
  不把所有记忆交给普通索引的 Top-K 排序后取前几条，也不让核心约束和普通主题抢同一组截断名额。
- 锚点各占一个小节名额、**计入** 24 节 / 2048 字符上限；`_outline` 先渲染常驻锚点、再渲染普通小节
  （`## 常驻` 自身与其 `###` 不重复列为普通小节），所以正常规模下锚点稳定可见，锚点太多或太长时
  仍会挤掉普通主题——这是刻意的既有上限，不做动态分层/分片。恰好 24 节（含 24 个常驻锚点）没有
  截掉任何内容时不加「小节太多」提示，只有真的跳过小节或超出字符预算才提示用 Read 看全文。
  无常驻小节的 `MEMORY.md` 行为不变。
- **截断不影响执行**：prompt 里的索引可能被 2048 字符截断，但已生效的 mandate、账户规则和
  `trade_rule` 仍由服务端在下单前做确定性检查；锚点只是提醒，不是执行闸门。硬约束不能依赖模型读到锚点全文。
- 这是对现有 `MEMORY.md` 书写约定的扩展，不是代码字段：已同步 [记忆文档](../agent-memory.md)
  与 AGENTS 模板（v5）；当前代码只按“标题 + 首行”渲染，不解析额外字段。
- 锚点必须能回答“来源是什么、适用哪个账户/场景、什么时候失效”。
- 锚点不是免死金牌：被用户撤销、被证伪、被新版本替代时，必须显式改状态或删除，不能因为“常驻”就不敢动。

### 4.2 场景核心必取：到场景取指针，不取全文【部分实现：L1 场景注入 + L2 工具检查已实现，必读清单指针未做】

“必取”不是把全文塞进 prompt，而是**进入该场景时，prompt 必须给出指针，并明确要求先读再做**。

**已实现（2026-12-24 状态）**：唤醒路径由 `prompt_snapshot.issue_prompt` 调 `scenes_for_wake` + `PrepareSceneContext`
注入该场景已确认且有效的纪律/习惯（≤8 条、≤1200 字符，只算 rendered shown 的 id 进审计）；确定性映射
`schedule.pre_plan|open|auction→buy`、`schedule.trading_review|reflect|close→review`、`human.screen_request→screen`；
文本意图路径 `human.directive|room.mention|room.digest` 加 `agent.agenda_due`（普通议程/承诺到点，读
`question`/`title`/`body`/`reason`）与 `agent.self_trigger`（读 `reason`/content 等字段），按分句 + 局部否定窗口；
`schedule.housekeeping`/`schedule.research`/`agent.proactive_glance` 刻意不映射。选股/买入工具回包侧的
`run_screen_preparation_checks` / `run_buy_preparation_checks` 检查与只读提醒已覆盖 REST、MCP 与自动触发入口
（见 [记忆文档](../agent-memory.md) §3）。**未做**：下表“建议补的指针”中的专门必读清单段；承诺到点仅走既有
承诺任务段 + 场景纪律，不额外拼承诺/未读指针；`memory_scene` 手动准备仍只补候选与具体标的检查。

| 场景 | 当前已有的入口 | 建议补的指针 |
|---|---|---|
| 每日盘前 | `schedule.pre_plan`（P1） | 盘前必读：`SOUL.md` 的边界、`## 常驻`、当日待履约承诺、上次盘前未完成项 |
| 交易复盘 | `schedule.trading_review`（P2，15:45） | 复盘必读：当前有效的 `trade_rule`、上次复盘提炼的教训、未验证的提醒 |
| 买入前 | `order_place` 的规则闸门 | 买入前必读：与本次候选相关的主题文件、当前规则版本、未决的“待核实”项 |
| 用户说“你昨天答应我什么” | 目前没有专门入口 | 必读：承诺主题 + 对应消息区间；必要时走原话检索 |

“必取”只保证**指针出现**，不保证模型一定读；所以真正要拦交易的条件仍必须落到确定性执行体系，
不能只靠 prompt 里写一句“记得查”。

取用顺序不是打分：先用当前场景 + owner/账户/板块/交易路径过滤，再取适用主题。普通主题索引仍按原规则，
核心约束不参与普通索引的 Top-K 竞争；即使索引被截断，执行侧仍以服务端规则为准。

### 4.3 冷门不衰减，但可以降权【已写入整理口径（2026-12-24 补片）】

整理规则已按“是否仍然成立”写入 `schedule.housekeeping` 的六步 prompt（`_memory_housekeeping`）与
AGENTS 模板 v5；是否真属于冷门/失效仍由模型逐条判断，代码不自动判定归档（轻量方向，不新增硬规则）：

- **不因“很久没被引用”归档**。一个交易边界可能三个月没触发，但它仍然有效；冷门不是过期。
- **只有以下情况才降权或归档**：被新结论替代、被证据证伪、适用条件消失、用户明确撤销。
- **降权不等于删除**：`status: outdated` 表示“旧结论，别当现行”；`status: archived` 表示“移到 `memory/archive/`，
  仍可检索”。检索时默认 `active`，回看旧账时显式传 `status`。
- **删除只用于明确的“忘掉”**：用户要求删除，或内容重复且已合并；删除前先确认没有 `[[link]]` 指向它。

`schedule.housekeeping` 的六步整理第 3 步已写明：“这条内容是因为不再成立/被证伪/条件消失/被替代，
还是只是最近没用到？后者不归档、不删，留着”。

### 4.4 来源、适用范围、反例、修订与生效版本【提案】

主题文件仍然只用现有 5 个 frontmatter 字段。正文建议固定小节，不新增字段：

```markdown
## 结论
只做主板首板；近 60 日有收盘封板的不做（讨论口径，待确认）。

## 来源
- 用户 2026-12-10 对话原话（消息 id：…）
- 2026-12-12 复盘：漏查导致一次亏损（成交 id：…）

## 适用范围
- 账户：模拟盘 A（若只针对该账户，必须写明；现有 trade_rule 不能按账户区分）
- 路径：直接买入、加仓；不拦截卖出
- 时间：要求生效日 2026-12-11 起

## 反例
- 2026-12-12 买入 600xxx 时只查了“当前是否涨停”，没查前 60 日 → 违反
- 不能把“资料不足”判成“没有涨停”

## 修订记录
- 2026-12-11 生效：用户明确要求“只做”
- 2026-12-15 修订：窗口从 20 日改为 60 日（讨论中，未确认）
- 2026-12-20 撤销：用户改口，规则停用；旧摘要标历史
```

“生效版本”用一行写清“哪一天起、哪一版规则、被什么替代”。执行侧引用规则表的版本或更新时间，
不在记忆文件里复制一份规则参数。

### 4.5 摘要不能替用户下指令【提案】

- 摘要只能记录“当时说了什么、做了什么、结果如何”，不能生成“用户要求你以后都……”这种新指令。
- 摘要里出现的约束，必须带来源消息区间；当前是否有效，以 `SOUL.md`、owner 指令、账户规则、`trade_rule` 为准。
- 如果摘要与当前规则冲突，保留摘要作为历史，但执行侧只认当前规则；冲突要显式显示，不能静默择一。

---

## 5. 机械记忆：触发 → 检查 → 动作 → 结果

### 5.1 定义【提案】

机械记忆不是“更重要的记忆”，而是一段可重复的流程：

| 要素 | 要写清什么 | 例子 |
|---|---|---|
| 触发 | 什么场景/事件/时点会用到它 | 每次买入前；每日 08:50；复盘时 |
| 检查 | 具体查什么、查不到怎么办 | 近 60 个已结束交易日是否有收盘封板；资料不足标“待核实” |
| 动作 | 命中/不命中/未知分别做什么 | 命中排除；完整历史且不命中放行；未知不默认放行，转人工/待核实 |
| 结果 | 留下什么证据、在哪里能看到 | 选股结果标记、下单拒单原因、复盘记录、回执 |
| 适用范围 | 哪个账户、哪条路径、哪个时间段 | 只拦买入和加仓；不拦卖出；只对模拟盘 A |
| 反例 | 什么情况不算命中、什么情况不能下结论 | 盘中触板但收盘没封住；窗口内缺数据；第 61 日 |

### 5.2 三种落地层级，不要一步到位【提案】

| 层级 | 落点 | 适合什么 | 约束 |
|---|---|---|---|
| 提醒 | `agenda_item`、复盘 prompt、主题文件 | 一次明确纠正、一次亏损后的初步教训 | 只提醒，不改变交易结果；下次复盘要回看 |
| 流程 | 主题文件的检查清单 + 场景 prompt 的“必读/必做” | 重复出现、步骤稳定的操作 | 仍然依赖 agent 执行；要有结果证据 |
| 硬约束 | `trade_rule`、账户规则、平台闸门 | 用户明确要求“只做/不许”，或多次独立验证后的稳定判据 | 只拦 BUY；卖出永远放行；可撤销、可审计、有生效版本 |

**升级规则：**

- **一次明确纠正**就可以触发提醒：写进相关主题，排一个下次复盘要回看的议程；不需要等第二次。
- **复盘教训和用户硬性条件权限不同**：用户明确要求可以进入硬约束；agent 自己从一次亏损推测的经验，
  先做提醒，不能据此永久禁止买入。
- **重复验证可以固化流程，但不自动升级硬限制**。要升级为硬约束，至少要有：
  明确的适用范围、可复现的证据、用户知情（或用户原本就明确要求）、撤销方式。
- 现有 AGENTS 模板说“同一个错误出现两次，再固化成规则或脚本”，本文沿用这个方向；
  但“固化成流程”不等于“自动变成永久禁令”。

### 5.3 机械记忆不是全量灌入【提案】

- 主题文件写流程和理由；prompt 只给指针和本次场景需要的那几条。
- 执行时读规则表/选股条件，不读一整本记忆。
- 不训练模型、不维护打分器；排序靠场景、标签、关键词和显式锚点，不靠一个不可解释的分数。

### 5.4 反例

- **一次亏损 → 永久禁买**：把推测当作用户授权，越权改写交易边界。
- **把提醒写成硬规则**：用户只是说“注意一下”，agent 却加了永久 `trade_rule`。
- **规则只写在记忆文件里**：prompt 写了“买入前要查”，但 `order_place` 没有检查，等于没执行。
- **摘要说“用户要求”**：摘要生成出一条新指令，下一轮当成现行规则。
- **把“没查到”当成“0”**：窗口内缺数据，却判定“没有涨停”，从而放行或错误排除。

---

## 6. 承诺：从“记住”到“兑现”

### 6.1 承诺和执行证据是两条链【现状 + 提案】

| 链路 | 要回答的问题 | 现有能力 | 缺口 |
|---|---|---|---|
| 记忆链 | “我昨天答应过什么？” | `ChatMessage` 保留双方原话；`memory_search` 搜主题文件 | 没有跨会话原话检索工具；`memory_search` 不查聊天消息 |
| 执行链 | “到点到底跑没跑？” | `wake_schedule` / `agenda_item` / 事件队列 / `wake_done` | `wake_done` 不要求工具证据；议程到期不等于调用工具；失败展示不完整 |

**不能互相代替：** 搜到原话不等于任务会执行；任务执行了也不等于新会话知道为什么。
两条链都要有，且要能对上同一个任务标识。

### 6.2 承诺成立时要做的事【提案】

当用户明确说“明天盘前做 X”时：

1. **区分一次性与重复**：是“明天一次”还是“每个交易日”？只讨论可能性时不创建任务。
2. **绑定任务**：复用 `agenda_item` / `wake_schedule` / 事件队列，把原消息、工具标识、输入、
   执行窗口、生效期、期望产物绑到同一个任务。
3. **给出回执**：收到持久化回执和下次触发时间，才能说“已安排”；没有回执就说“还没安排上”。
4. **单独核对产物**：如果还承诺写文件/发消息，文件写入和消息发送要分别核对；文件不替代日程。

### 6.3 到点时怎么执行【提案】

- 已登记且允许自动调用的只读工具，由执行端先运行，agent 负责解读；
- 非固定任务交给 agent 选择步骤，但任务 ID 和期望产物要随唤醒带上；
- 不能因为聊天里出现一段命令，就把它变成自动执行脚本；
- 执行端要先检查工具是否存在、输入是否有效、数据是否新鲜；失败要分类展示。

### 6.4 收尾时怎么核验【提案】

按“计划执行时点”去重，逐项核验：

- 工具运行记录是否存在；
- 结果是否新鲜（是不是盘中数据冒充盘前）；
- 应交付产物是否存在；
- 失败属于哪一类：listener 离线、工具不存在、无有效数据、超时、被静默跳过、窗口内重试耗尽。

**明确不算回执的东西：** 唤醒已消费、Agent 说“完成了”、写过 `MEMORY`、议程状态变成 `DONE`。
过期任务要明确标“错过”，不补做；用户取消后，旧消息不能复活任务。

---

## 7. 案例：近 60 日有涨停

> 这一节是讨论用口径，不是用户已经确认的定义，也不是荐股。案例只用于说明“记忆、检查、授权、回执”怎么分工。

### 7.1 先把三种说法分开

| 说法 | 含义 | 现有能力 |
|---|---|---|
| “当前涨停不买” | 现价已经到当日涨停价，不追 | `trade_rule.no_buy_after_limit_up` 已有；判据是 `market_price >= limit_up` |
| “此前 60 日有过涨停” | 在最近 60 个已结束交易日里，至少有一次收盘封板 | **没有**独立字段/规则；`pullback_to_ma` 只能耦合表达 |
| “这股股性差” | 对历史活跃度的主观判断 | 不是规则；不能因为查不到就下这个结论 |

**不要把第一行当成第二行。** 现有 `no_buy_after_limit_up` 看的是“今天现价是否到涨停价”，
与“过去 60 日是否涨停过”无关。

#### 确认纪律、复盘经验、操作习惯

同一个“近 60 日”要求，来源不同，权限和生效方式就不同：

| 类型 | 来源 | 生效方式 | 不能做什么 |
|---|---|---|---|
| **确认纪律** | 用户明确说“只做/不许”，带原话、生效日和适用范围 | 生效即进入候选筛选和买入前复核，**不需要先犯一次错**；适用范围按 owner/账户/路径写清 | 不能只写进记忆文件；不能擅自扩大到其他账户或卖出路径 |
| **复盘经验** | agent 从一次亏损或复盘里推断“以后要查” | 先提醒、补检查、留防复发用例；重复验证后才固化成流程 | 不能一次亏损就永久禁止买入；不能替代用户确认 |
| **操作习惯** | 反复执行的“触发 → 检查 → 动作 → 结果” | 记成机械记忆流程，按场景调用 | 不是授权，不自动升级成硬限制 |

用户确认的纪律在生效时就应被检查；复盘经验先作为提醒；操作习惯解决“每次怎么做”，不解决“谁授权”。
撤销或修订后，以当前有效版本为准，迟到摘要不能把旧版复活。

### 7.2 讨论口径【提案，待确认】

- **窗口**：最近 60 个**已结束交易日**，不含买入当日；即 `[T-60, T-1]`，按交易日历回溯，不按自然日减 60 天。
- **命中**：窗口内至少一个交易日**收盘封板**（`zt_pool` 命中）。这是默认口径。
- **触板**：盘中触及涨停但收盘未封住（`zb_pool`）是另一种口径，必须单独命名，不能默认混入“封板”。
- **数据截止**：买入前复核只看 `T-1` 收盘及以前的数据；`T` 日盘中/收盘数据不能用于 `T` 日买入前判断，避免未来数据。
- **涨停幅度**：按板块规则取（主板 10%、创业/科创 20%、北交 30%、ST 等），不硬编码一个百分比；
  历史封板优先读 `zt_pool`，不要用现价百分比反推。
- **完整性**：窗口内每个市场交易日都要有可判定记录：正常交易需有行情/封板数据，**已知停牌**需有停牌记录；
  停牌日不算命中，也不因此判 `unknown`。两者都没有（应有数据但缺失/采集失败）才是资料不足。
  未上市满 60 个交易日仍算资料不足，不能当成“没有涨停”。

### 7.3 三种结果，不能只有“命中/不命中”【提案】

| 结果 | 条件 | 候选筛选 | 买入前复核 |
|---|---|---|---|
| **有证据命中** | 窗口完整，至少 `min_times` 次收盘封板 | 命中，保留 | **放行**（唯一满足条件的状态；别日未知不推翻已有完备正证据） |
| **完整历史且不满足** | 窗口内每个交易日可判定，收盘封板次数不足 | 不符合，排除 | **拒绝** `rule.require_limit_up_within.not_met`（完整无命中是明确负证据） |
| **未知 / 缺数据** | 应有数据缺失、窗口不完整、未上市满 60 日、数据源失败 | 待核实，排除并给缺失理由 | **拒绝** `rule.require_limit_up_within.unverified`，返回 `gap` 并待核实/人工确认；未知不等于“没有涨停”，不能声称完整无命中 |

关键约束：

- **不能把“没查到”当 0**。缺数据是 `gap`，不是“没有涨停”。
- **正向必要条件**：`require_limit_up_within` 只允许 `hit` 买入；完整无命中（`complete_no_hit`）与未知（`unknown`）都拒绝但错误码不同；只有可靠正证据（至少 `min_times` 个封板日期）才放行，命中后不因别日缺失推翻。
- **已知停牌不是未知缺口**。停牌日该股没有交易，不能算作封板；只要停牌本身有记录、其余数据齐全，
  仍可给出“完整历史且不满足”。只有应有数据缺失才转 `unknown`。
- **硬性要求下不能默认放行**。如果用户明确说“只做近 60 日有收盘涨停的”，未知结果不能当作满足条件。
- **不能判为“股性差”**。未知只是未知，不是负面结论。
- **不影响卖出**。任何情况下卖出都放行；只拦买入和加仓（两者都是 `Side.BUY`）。

### 7.4 现有支持范围与缺口

| 环节 | 现有支持 | 缺口 |
|---|---|---|
| 选股条件 | `is_limit_up` 当日、`board_count` 当日连板、`pullback_to_ma` 可回看 1–60 日但强制叠加“当日回踩均线” | 没有独立的“近 N 日曾涨停”条件；`limit_up_days_20` 只是 P1 设计，未实现 |
| 交易规则 | 五类 `trade_rule`，只拦 BUY；`no_buy_after_limit_up` 只判当日现价 | 没有“近 N 日曾涨停”规则类型；不能按账户限定 |
| 候选入口 | `screen_query` / `candidate_get` | 筛选结果没有“历史完整性”字段，无法区分“不满足”和“待核实” |
| 买入入口 | `order_place` 先查账户规则，再查 `trade_rule` | 没有自定义/记忆条件的复核钩子；不能把主题文件里的检查变成确定性拦截 |
| 复盘 | `schedule.trading_review` 日终投递，复盘 prompt 要求提炼规则 | 复盘不校验步骤是否执行，也不自动生成选股条件 |
| 记忆整理 | `schedule.housekeeping` 整理主题文件 | 只整理文本，不校验规则是否与执行侧一致 |
| 数据源 | `zt_pool` 收盘封板池、`zb_pool` 触板池；`is_limit_up`、`board_count` | 窗口内缺日没有统一完整性检查；`pullback_to_ma` 在窗口不足时返回 `insufficient`，但“已知停牌”和“真实缺数据”是否区分要按实现核对；提案要求区分，不能假定已覆盖 |

**结论：当前不支持“近 60 日曾涨停”的独立筛选和买入前硬拦截。** 设计稿只能把它标为待扩展，
（2026-12-16 更新：本分支已补上评估器、筛选字段 `limit_up_seal_60d` 与买入前规则
`require_limit_up_within`（正向必要条件：窗口内有足够收盘涨停才放行），默认不启用；
`account_ids` 必填非空且只作用当前 agent 已绑定账户；账户上下文筛选在排序分页前自动套用。
完整无命中要求逐日可信覆盖凭据：复用 `task_run(task_name='pools', status='ok')` 的全量写入记录
（`written.zt>0`、无 `zt` 失败、完成时间 ≥ 15:05、库内行数 ≥ 写入数），缺凭据/部分失败/只有他票记录
均保守判 `unknown`，正证据仍 `hit`；不新增采集或回填。账户上下文选股与 BUY 闸门自动执行场景提醒与
检查习惯并写 `automatic=true` 审计；不传 `account_id` 的通用选股无 agent 上下文，不在覆盖范围。）
不能写成“已有能力”。

### 7.5 提案：一个定义，两个入口【提案】

**目标：候选筛选与买入前复核共用同一种定义，不复制判据。**

1. **一个纯评估器**：输入股票代码、交易日 `T`、窗口天数、口径（封板/触板）、最小次数，
   返回三种结果之一：`hit`（带证据日期）、`complete_no_hit`、`unknown`（带缺失原因）。
   评估器只读 `T-1` 及以前的数据，按交易日历回溯，不读未来数据。
2. **一个选股条件/字段**：例如 `limit_up_within(days=60, mode=seal, min_times=1)`，
   在 `screen_query` 中可用；结果带 `status` / `evidence_dates` / `gap`，不能只返回布尔。
3. **一个买入前检查**：在 `order_place` 的 BUY 路径上调用同一个评估器。若要硬拦截，
   增加一种 `trade_rule` 类型（例如 `require_limit_up_within`，参数 `days` / `min_times` / `account_ids`），
   由现有 `check_agent_rules` 执行；卖出路径不经过。
4. **一个版本引用**：记忆主题只写“为什么”和“引用哪条规则/条件版本”，不复制参数；
   规则停用/修改后，记忆文件引用新版本或标 `outdated`。

**分层注意：** 评估器属于分析域的只读能力，交易应用层通过公开用例/端口调用，不 import 对方的
infrastructure；具体放 domain 还是 application，按 [架构文档](../architecture.md) 与
`check-layering.py` 的约束在实现时定。本文只要求“同一判据、两个入口”，不先搭一套跨域服务。

**账户范围：** 现有 `trade_rule` 是 per-agent，不能只对某个账户生效。如果 owner 的要求只针对模拟盘 A，
要么把条件留在选股/人工复核层并明确“不是全账户硬规则”，要么后续扩展账户维度；
**不能默认把它当成所有账户的全局硬规则。**

### 7.6 验收例（写死，不靠印象）

| 编号 | 场景 | 期望 |
|---|---|---|
| A1 | `T-60` 当天收盘封板，`T-61` 没有 | 命中；窗口包含第 60 日 |
| A2 | 只有 `T-61` 收盘封板 | 不命中；第 61 日不算 |
| A3 | `T-30` 盘中触板但收盘未封住，口径=`seal` | 不命中；口径=`touch` 才命中，且名称不同 |
| A4 | `T-10` 收盘封板，`T-5` 已知停牌 | 命中；停牌不是 `unknown`。若 `T-5` 是应有数据但采集缺失，才返回 `unknown`，硬性要求下不放行 |
| A5 | 上市不足 60 个交易日 | `unknown`，不是“没有涨停”，也不是“股性差” |
| A6 | 跨日：`T` 变为 `T+1` | 窗口整体后移一天；按交易日历，不按自然日 |
| A7 | 用户撤销要求 | 规则停用；旧摘要/旧主题标历史；相似记忆被搜到也不复活 |
| A8 | 卖出 | 永远放行，不经过该检查 |
| A9 | 直接买入、加仓 | 都走 BUY 路径，都检查；不能只拦“新开仓” |
| A10 | 盘中用当日封板数据判断当日买入 | 不允许；只用到 `T-1`，避免未来数据 |
| A11 | 主板/创业/科创/北交/ST | 涨停幅度按板块规则，不硬编码 10% |
| A12 | 候选筛选与买入前复核 | 同一股票、同一交易日、同一口径，结果一致；不一致要有解释 |

### 7.7 五种职责，不要混在一起

| 职责 | 放在哪里 | 不能做什么 |
|---|---|---|
| 身份记忆 | `SOUL.md`、owner 指令 | 不写具体买卖判据 |
| 场景教训 | 主题文件的“复盘教训” | 不自动变成永久禁令 |
| 检查动作 | 机械记忆的“触发→检查” + prompt 必读 | 不靠模型自觉；能确定性的要落到执行侧 |
| 授权规则 | 账户规则 / `trade_rule` | 不替用户扩大授权；不拦卖出 |
| 执行回执 | 事件回执、工具记录、拒单原因、产物 | 不用“Agent 说完成了”代替 |

---

## 8. 异步会话摘要：`memory/session/`

### 8.1 先核实边界【现状】

- `memory/session/xxx.md` 在路径白名单内，轮末同步会扫描 `memory/**/*.md`，**不需要新目录白名单**。
- 但唤醒索引会把 `memory/` 下所有文件列进去（最多 12 个），图谱也会解析所有快照。
  **如果直接开始写摘要，摘要会占索引名额、进图谱。**
- 所以提案的第一条不是“建目录”，而是“**从首次引入 `memory/session/` 起，就排除出唤醒索引、默认
  `memory_search` 结果和默认图谱；只保留显式入口**”。显式入口包括按来源/路径查会话摘要，以及
  `session_search` 回溯原话；不靠模型碰巧搜到，也不把摘要混进普通主题索引。

### 8.2 目录与命名【提案】

```text
memory/
├── MEMORY.md                  # 短索引，不含摘要全文
├── session/
│   ├── 2026-12-16-main.md     # 某条会话线某天的摘要
│   ├── 2026-12-16-room-42.md  # 群聊房间 42 的摘要（只在房间可见）
│   └── handoff-main.md        # 当前主线的交接卡（下一轮直接读）
└── ...
```

命名只用于人找文件；真正的定位靠 frontmatter/正文里的 `source`（会话线、消息区间、可见范围）。
单个摘要建议不超过实测预算（`fact-priority-v2` 默认 `DEFAULT_DIGEST_TOKENS=768`，运行时从 `run_record.context_size` 取最新实报的 provider 上下文窗口并按 1% 夹 512–1536 token，写入 frontmatter `budget_tokens`；未观测/非法回退 768；不是硬编码 2KB），超过就按事实优先级压缩并明确标出未纳入范围，或拆成“当天摘要 + 主题文件”，不要把 transcript 全量转储。

### 8.3 先交接，再异步摘要【提案】

**切换前（同步、短）：**

- 写一张交接卡：当前目标、有效约束引用（不是复制参数）、未决承诺与下一步、消息截止点（watermark）。
- 交接卡给**新会话**直接读，不依赖模型生成的摘要；模型摘要失败也不影响新会话开工。
- 交接卡只写“现在要做什么、哪些约束还有效”，不写“用户以后都必须……”。
- 交接和摘要旁路**互不等待**：交接写完即可开新一轮；摘要可以在后台继续跑，失败不回滚交接，
  也不为了生成摘要另开主会话或触发 `session_rotate`。

**切换后（异步、低优先）：**

- 只对**有新增内容**的消息区间生成摘要；没有新增就跳过。
- 摘要任务不占主会话、不阻塞新一轮；不带聊天副作用；**不允许总结任务再次触发总结**。
- 摘要写到 `memory/session/`，**默认不进 `MEMORY.md`、不进唤醒索引、不进 `memory_search` 普通结果、
  不进默认图谱**；记忆页/显式查询按日期、会话线、来源查看，原话用 `session_search` 回溯。

### 8.4 水位、幂等与重试【提案】

每条会话线维护一个水位：

```json
{
  "line": "main",
  "last_summarized_seq": 1280,
  "last_summary_path": "memory/session/2026-12-16-main.md",
  "updated_at": "2026-12-16T16:10:00+08:00"
}
```

- **区间**：`(last_summarized_seq, cutoff_seq]`；`cutoff_seq` 在任务开始时冻结，任务运行期间的新消息留到下一轮。
- **幂等键**：`session_digest:{agent_id}:{line}:{start_seq}:{end_seq}`；同一区间重复投递只产生一份结果。
- **原子写**：先写临时文件再重命名；失败不留下半份摘要。
- **重试**：有限次重试，指数退避；超过上限写可见失败记录，不静默丢弃。
- **无增量**：区间为空直接跳过，不生成“今天没什么”的摘要。
- **崩溃断点**：水位只在摘要落盘并校验后推进；崩溃后从旧水位重跑，可能重复生成，但幂等键保证不重复落盘。
- **并发切换/恢复旧会话**：按会话线加锁/租约；旧区间的摘要可以继续跑完，但写之前必须重新读水位；
  如果已有更新的摘要，旧结果标 `superseded` 或丢弃，不能覆盖。
- **迟到摘要**：写之前检查当前规则/任务/用户决定是否已变化；迟到摘要不能覆盖更新后的规则、
  不能复活已取消的任务、不能把旧决定写成现行。

### 8.5 隐私与可见范围【提案】

- 私聊摘要只属于该 agent 与该用户；群聊摘要只属于该房间的可见成员；**群聊不能反查私聊，私聊不能读群聊**。
- 摘要文件要记录 `visibility`（`private` / `room:<id>`）与来源消息区间；跨房间不合并。
- 撤回消息仍可作为历史证据，但摘要要标“已撤回”，不能拿它当现行指令；**撤回发生在摘要生成之后时，服务端立即按当前可见消息重写摘要，正文不再保留**，不能等下一次摘要才清理。
- `memory/session/` 是服务端派生材料：普通文件同步只读下发，客户端不可写/删；服务端不再下发的摘要要在下一次同步时删掉本地副本，否则旧正文会在本地复活。
- 系统消息、progress、心跳、`noop`、重复事件不进入摘要；低价值事件不单独生成摘要。
- 摘要里不写密钥、token、完整账户号等敏感信息；需要时只写引用。

### 8.6 过期与可追溯【提案】

每份摘要至少带：

```markdown
## 来源
- 会话线：main
- 消息区间：seq 1201–1280
- 可见范围：private
- 生成时间：2026-12-16T16:10:00+08:00
- 模型/任务：session-digest（低优先）

## 摘要
- 目标：……
- 已决定：……（来源 seq 1220）
- 未决：……
- 下一步：……

## 状态
- active | superseded | outdated
```

- **摘要过期**：被更新的摘要替代时标 `superseded`；规则/决定变化时标 `outdated`，不删除。
- **可追溯**：从摘要能回到原消息区间；原话是源，摘要是派生。没有原话区间，摘要不算可审计。
- **短示例**，不要转储全量：

```markdown
## 摘要
- 用户要求：本周只做主板首板，仓位不超过 30%。（seq 1220）
- 已安排：12-17 08:50 盘前看情绪，工具 X，产物写到 memory/pre-market/2026-12-17.md。
- 未决：60 日窗口是否按“收盘封板”算，用户还没确认。
- 下一步：盘前先查承诺，再跑工具，失败要报原因。
```

### 8.7 成本控制【提案】

- 只摘要新增区间；消息太少（例如 < 20 条且无决定/承诺）不生成。
- 每个区间设字符/消息上限；超出先截断并标注“未覆盖区间”，不要假装总结完整。
- 主索引不列摘要（也不默认放指针）；记忆页按日期/会话线/来源筛选；默认不进图谱和普通主题检索。
  摘要仍可显式查，原话仍可回溯；默认隐藏的是注入成本，不是把历史删掉。
- 优先用已有事件、主题文件、关键词和数据库检索；摘要只是“减少重复阅读”，不是新的真相来源。

### 8.8 反例

- 每天把全部历史重新摘要一遍：成本高、容易覆盖新决定。
- 摘要失败就阻塞新会话：交接卡必须独立于摘要。
- 为了生成摘要主动切新主会话：摘要应旁路运行，不改变主会话，也不触发 `session_rotate`。
- 迟到的旧摘要覆盖新规则：写前不检查水位和当前版本。
- 群聊摘要被私聊读到：可见范围没隔离。
- 总结任务又触发一次总结：递归、费用失控。
- 拿摘要当执行回执：摘要说“已安排”，不等于任务真的跑过。

---

## 9. 跨会话原话检索与按需召回

### 9.1 现状【现状】

- `memory_search` 只搜主题记忆文件，不搜 `ChatMessage` / `ChatRoomMessage`。
- 没有 `search_context` 实现；没有给 agent 的跨会话原话检索工具。
- 私聊和群聊分表，撤回保留正文；这为“回到原话”提供了数据基础，但还没有检索入口。

### 9.2 提案：一个受权限约束的 `session_search`【提案】

建议新增一个只读 MCP 工具（名字暂定，最终以工具清单为准）：

```text
session_search(
  q: str,
  scope: "private" | "room",
  room_id?: int,
  since?: date,
  until?: date,
  role?: "user" | "agent",
  limit?: int
)
```

返回：`message_id`、`role`、`created_at`、`snippet`、`conversation_id` / `room_id`、`recalled`、
以及可选的上下文条数。约束：

- 只查当前 agent、当前用户、当前可见范围；不跨 agent、不跨房间、不把群聊结果带进私聊。
- 返回片段和定位，不返回整段 transcript；需要上下文时再按 id 取少量。
- 撤回消息可以返回，但必须标 `recalled`，不能当现行指令。
- 默认按时间倒序；支持关键词 + 时间 + 角色过滤；中文检索先用现有 PG 能力，不假设有中文分词扩展。

### 9.3 场景准备与召回的分层【已实现】

| 层级 | 什么时候出现 | 内容 | 成本 |
|---|---|---|---|
| L0 常驻锚点 | 每轮 | `SOUL.md` 边界、owner 指令、`## 常驻` 锚点（可选，≤5 条约定；`_outline` 排最前、计入 24 节） | 固定、很小 |
| L1 场景记忆 | 已知复盘 / 选股 / 买入场景到达时 | 该场景有效核心认知/习惯/约束的短段（标题、理由、确认级别、失效条件、来源 id；≤8 条、≤1200 字符），进本轮 full/resume 动态 user 输入 | 小，确定性读取，不新增 LLM 调用 |
| L2 工具内事实 | 通用/账户选股、买入准备同一工具回包 | `scene_memory`/`preparation`：提醒明细 + 逐标的检查 `hit/complete_no_hit/unknown/gap`，只读、不过滤候选、不改排序 | 中，走既有数据端口 |
| L3 深挖 | 需要原话/证据、完整授权流程 | 按消息 id 取上下文、按文件 Read、`memory_scene` 手动补候选/暂停项、定时 run 存证 | 大，按需 |

**谁触发是系统职责，不是模型自由裁量。** `schedule.trading_review` / `schedule.reflect` / `schedule.close` 或明确复盘意图
→ review；`schedule.pre_plan|open|auction` → buy；明确选股意图或通用选股入口 → screen；
`agent.agenda_due`（普通议程/承诺到点）与 `agent.self_trigger` 走同一套正向文本意图判定（读 `question`/`title`/`body`/`reason`/`content`）。
泛聊、无关事件、否定句不盲注；`schedule.housekeeping`（整理记忆）、`schedule.research`（调研）、`agent.proactive_glance`
（随机看盘）刻意不映射场景；`memory_search` 搜到不等于自动执行。L1 不改 system 段、不改重建键；full 与 resume 同带。
**普通行情事件不塞聊天记录。** 定时任务直接给本次任务和期望产物；只有用户明确回指过去、
新会话交接、复盘归因时才自动检索。

**成长闭环**：用户明确偏好/owner 确认 → 立即有效（不要求先犯错、不因少用遗忘）；agent 自己从复盘
归纳 → `discipline_propose` 候选（默认 confidence 0.4，带证据/范围/反例/失效条件），单次盈亏不晋级；
`discipline_feedback` 记录执行证据/反例，反例使其 suspended，owner 可清除反例、纠正正文、打回、撤销；
所有变更版本 +1 并写审计。物理存储仍是 `memory/disciplines/<id>.md` 单文件一条，工作区/前端按
core/habit/lesson/constraint/session/archive 分类视图，不按 scene 拆文件。

**#529 实测缺口与修复边界**：修复前，真实分发包的复盘/续用轮里 system 与动态 user 都没有习惯正文，
只有一行索引路径；通用选股不带 `account_id` 时没有场景记忆；工具回包只给提醒标题；反例不参与生效。
本片把服务端场景准备、通用 Agent 选股入口、`reminders_detail` 与反例 suspended 补上，但只用隔离库、
假 ACP 和录音 stub 验收，**不把本片写成真实用户设备上的端到端实测**；真实分发包复测仍归 #529。
逐项证据与失败边界见 [唤醒流转 §4.1.1](../agent-wake-flow.md#4111-场景记忆从-529-实测缺口到本链路2026-12-17)。

### 9.4 检索实现顺序【提案】

1. **先用现有 PostgreSQL**：`ChatMessage` / `ChatRoomMessage` 的子串、时间、角色、会话/房间过滤；
   主题文件用 `memory_search` 的关键词 + tags + status。
2. **中文改写问题**：先比较“市场情绪”与“赚钱效应”这类同义说法在关键词检索下的前 5 条命中率；
   如果经常找不到，再考虑同义词表/别名。
3. **再考虑向量**：用同一批中文改写问题比较前 5 条命中率、误召回、时延、费用；
   向量需要兼容的文本嵌入模型，存储可用现有 PostgreSQL + pgvector，不必另起数据库；
   异步建索引，失败回退关键词，不阻塞唤醒。
4. **不声称文件检索绝对更强**：文件检索可控、可审计、无外部依赖；语义检索在改写问题上可能更好，
   但成本和不确定性更高。两者是互补，不是替代。

---

## 10. 原生记忆与接入差异

### 10.1 四件事要分开【现状 + 提案】

| 能力 | 是什么 | 本项目现状 | 不能混同 |
|---|---|---|---|
| 恢复指定会话 | ACP `session/load` 或 CLI `--resume` | ACP 需 `agentCapabilities.loadSession === true`；CLI 按各自机制 | 能恢复 ≠ 客户端有长期记忆 |
| 客户端能找历史 | CLI 自己的历史/`/resume` | 取决于客户端；`/resume` 回填仍可能被跨日判定清掉 | 能找到 ≠ 平台能审计 |
| 平台可见历史（可存储） | `ChatMessage` / `ChatRoomMessage` 持久化 | 已存储、可回看、可审计 | 存储 ≠ 模型在会话里自动看到；也不等于已有检索工具 |
| 模型有检索工具 | 客户端或平台提供的搜索能力 | 平台只有 `memory_search`（主题文件） | 有工具 ≠ 会自动用 |
| 自动记忆 | 客户端后台提取/写入 | Claude Code / Codex 各自实现，按适配器不同 | 自动记忆 ≠ 平台可见历史 |

### 10.2 现有检测点【现状】

- `SystemPromptState.system_channel` 能说明本轮静态规则走的是 `inline`、`cli_flag`、`acp_session_new` 还是 `reused`。
- `session.load_failed` 能说明恢复是否失败；失败后降级 `session/new`，轮次不失败。
- 这些都不能说明客户端原生记忆是否开启，也不能说明它记住了什么。2026-12-24 起另由 listener 只读探测把可验证事实
  写入 `session_info.native_memory`，上述通道字段仍不当原生记忆证据。

### 10.3 按适配器只读探测并展示【已落地 2026-12-24】

- `listener/native_memory_probe.py` 只读：Claude 看 `~/.claude/settings.json` 的 `autoMemoryEnabled` 与
  settings.env/进程的 `CLAUDE_CODE_DISABLE_AUTO_MEMORY`；Codex 只跑 `codex features list` 解析 `memories` 行；
  DSH/其他适配器没有可验证信号就保持 `supported=unknown, enabled=unknown` 并带原因（不从客户端名推断）。
  不修改用户配置、不启用原生写入、不读取 memory 文件正文、不输出密钥/路径值；短时缓存探测结果。
- 服务端 `normalize_native_memory` 校验三态，非法/矛盾输入回落 unknown；Admin 会话详情与 Owner 设置行显示
  启用状态并用提示展示支持性/原因，客户端原生记忆与平台记忆并存时提示可能重复，不做接管。
- 管理端保留每个 adapter 的能力与最近一次恢复结果；用户端仍只显示“本轮是否续用/为什么换”，不暴露内部细节。
- **平台不把原生记忆当定时任务的保证**：盘前任务、承诺执行、回执必须由平台事件与工具链保证；
  原生记忆只作为辅助。
- 验收按实际传输分：ACP 请求 → 下一轮只切一次 → 交接成功；CLI 路径同样要验证；
  不支持就明示“不支持”，不能假成功。

### 10.4 本项目的接入限制不是客户端天生不支持【现状】

- Codex CLI 的 inline 路径不保存复用指纹，测试明确预期下轮不续用；Claude CLI 关闭系统提示通道也有相同路径。
- ACP 适配器拒收系统提示而走 inline 时，也可能因标识为空反复重建。
- 这些是仓库行为，验收要按本项目实际路径测，不能笼统归因于“外部客户端不行”。

---

## 11. 用户端、管理端、Prompt/Skill/MCP

### 11.1 用户端【现状 + 提案】

现状：

- `/me/agents/:agentId/memory` 是记忆文件/图谱入口；`AgentMemoryTab` 内层有 `files` / `graph` 两个视图，
  点主题跳 `/me/agents/:agentId/memory/topic/:slug`。
- 记忆页重构已经把“立场/计划/议程”从记忆中拆出（见 [记忆页重构](agent-memory-page-resplit.md)）。

提案：

- 会话摘要作为**记忆文件视图下的一个筛选/分区**，不新增顶级 tab；默认不进图谱。
- 主题详情页显示来源、适用范围、修订记录和“查看原话”入口；原话入口走 `session_search`，
  没有权限就不显示。
- 常驻锚点仍以 `SOUL.md` / `MEMORY.md` 文件形式可见，不另做一套“核心记忆编辑器”。
- 撤销约束走明确的用户动作（对话指令或管理端），写审计；不做“点一下就把旧记忆删掉”的危险操作。

### 11.2 管理端【现状 + 提案】

现状：`AdminAgentMemoryTab` 有记忆图谱与 desk/notes/plans 卡片；管理端与 owner 端契约存在字段差
（见 [记忆页重构](agent-memory-page-resplit.md) §1.1）。

提案：

- 增加“记忆整理/摘要任务”状态：最近水位、成功/失败、失败原因、迟到/被替代的摘要；
  不展示完整聊天转储。
- 显示 adapter 能力与最近恢复结果，便于判断“是接入不支持，还是本轮失败”。
- 所有人工操作（撤销约束、停用规则、重跑摘要）写审计，带 trace_id。

### 11.3 Prompt【提案】

- 静态段主要放 who / tools / closing；核心约束、场景必读、每轮生效配置、交接卡走动态段。
- `MEMORY.md` 的 `## 常驻` 小节自动进入索引；不需要把 `SOUL.md` 全文塞进 prompt。
- 盘前/复盘/买入前的 prompt 只加“必读指针 + 期望产物”，不复制主题全文。
- 续用轮只发增量；新会话或重建轮发交接卡。不能让“摘要生成”成为 prompt 的前置条件。

### 11.4 Skill【现状 + 提案】

- 现有项目 skill 只做路由与门禁，事实在 `docs/`；本讨论稿不修改任何 skill。
- 若后续落地，skill 只增加“去哪里找主动记忆设计/怎么验收”的指针，不把规则正文复制进 skill。

### 11.5 MCP【提案】

| 变更 | 目的 | 契约影响 |
|---|---|---|
| `memory_search` 默认排除 `memory/session/`，另加显式的来源/路径过滤 | 摘要可查，但不混入普通主题检索 | 工具描述、`docs/mcp-tools.md` |
| 新增 `session_search`（只读，按可见范围） | 跨会话双方原话检索 | 工具清单、权限说明、`docs/mcp-tools.md` |
| `agenda_add` / `wake_schedule` 的承诺字段补“期望产物/工具标识” | 让承诺可核验 | 工具描述、事件 payload、`docs/event-catalog.md` |
| （2026-12-24 现状）`commitment_add` 已可选 `data_window_start/data_window_end/reply_message_id`；未设 `required_tools/artifacts` 时返回 `note` 明说只能自述收尾，不拒收 | 让承诺可核验且不阻断 | `docs/mcp-tools.md` §五之三、`docs/event-catalog.md` |
| 新增“近 N 日曾涨停”的选股条件/规则（若采纳） | 候选与买入前共用定义 | `docs/pattern-screening.md`、`docs/trading-rules-reference.md`、`docs/glossary.md` |

**不新增记忆表。** 如果实现时发现必须加表，先回到本文 §13 重新讨论，不要在本设计里默认开表。

---

## 12. 分期与验收

### 12.1 分期

| 阶段 | 交付 | 验收 | 不包含 |
|---|---|---|---|
| **P0 约定与指针** | 会话续用策略（默认持续、跨日刷新而非遗忘）+ 软配置每轮权威下发 + 最小交接卡；`MEMORY.md` 的 `## 常驻` 小节约定；housekeeping 的“冷门不归档”规则；盘前/复盘/买入前 prompt 的必读指针 | 新会话能看到锚点；复盘能看到上次教训；不靠摘要也能开工 | 不改表（会话策略列除外）、不加向量、不做摘要任务 |
| **P1 执行闭环** | 承诺绑定任务与产物；执行回执分类；`session_search`；`memory/session/` 摘要任务（首次引入即排除出唤醒索引、普通主题检索和图谱）；60 日涨停共用一个评估器 + 选股条件 + 买入前检查 | 反向验收全部通过；60 日案例 A1–A12；摘要失败不阻塞新会话 | 不做账户级规则范围、不做原生记忆强依赖 |
| **P2 适配与可选增强** | 原生能力只读探测与展示、中文改写固定评测已落地（2026-12-24）；必要时 pgvector 实验 | 按 adapter 的恢复/降级矩阵；向量只在指标证明需要时引入 | 不以向量为必经路径 |

### 12.2 验收矩阵

| 场景 | 期望 |
|---|---|
| 跨日 | 默认续用同一会话；prompt 刷新时间/交易日/事实；不复制昨日行情；配了 `daily` 的才换新并给交接卡 |
| 显式轮换 / token 阈值轮换 | 只切一次；交接成功；失败有可见原因 |
| 连续改配置 | 该重建的重建；不该重建的不误切；用户能看到原因 |
| 断线重启 | 未完成承诺仍能查到；未执行要显示失败/错过 |
| 重复投递 | 摘要/任务幂等；不重复生成、不重复执行 |
| 取消 | 旧消息不能复活任务；旧摘要不能复活约束 |
| 工具失败 | 区分不存在/无数据/超时/离线；不静默 |
| 群聊/私聊 | 摘要与原话检索不跨可见范围 |
| 摘要失败 | 交接卡仍可用；明确买入约束与盘前任务仍生效 |
| 语义检索关闭 | 关键词/文件链路仍能完成上述验收 |
| 会话全新 | 锚点、规则、承诺仍生效 |
| 撤销后相似记忆 | 旧约束不复活 |

### 12.3 两个反向验收（必须单独跑）

1. **关闭摘要 + 关闭语义检索 + 强制新会话**：明确的买入约束仍进入选股与买入前复核；
   已排的盘前任务仍按时执行；没跑要能看到原因。
2. **让相似旧记忆反复被搜到**：已撤销的约束不能重新变成现行规则；旧摘要只能作为历史。

---

## 13. 不做什么

- 不新增一堆记忆表，不做记忆打分/排序引擎，不训练神经网络。
- 不把全量记忆或全量 transcript 灌进 prompt。
- 不把“一次亏损推测”自动升级成永久硬限制。
- 不因为“用户提过一次”就替用户扩大授权。
- 不拦截卖出；不把卖出纳入买入前复核。
- 不把“当前涨停不买”写成“此前 60 日曾涨停”。
- 不把“没查到”当成 0，也不把未知判成“股性差”。
- 不把原生记忆当作平台定时任务/承诺执行的保证。
- 不把向量库放在盘前任务的必经路径。
- 不让摘要任务产生聊天副作用，或递归触发新的总结。
- 不在本轮改代码、改配置、改数据库、改 skill 或实际 agent 文件。

---

## 14. 没查到 / 存疑

- **那次漏跑的确切原因未知**：可能是没排程、没投递、被静默/预算跳过、消费了没调工具、调用了失败、
  或结果没显示。没有实际事件、队列、工具轨迹和回执，不能从对话断定。
- **现场原生记忆是否开启未知**：仓库只能说明接入路径与能力标记，不能说明用户机器上某个 CLI 的实际配置。
- **60 日窗口的数据完整性靠 `task_run` 调度凭据**：`task_run(task_name='pools', status='ok')` 于
  2026-11-22 才加入代码（迁移 `20261127_taskrun01`），以 append-only 保存
  `result.pools.fact.{trade_date,written,gaps}`，无保留清理；只有带 `zt` 全量写入凭据且库内行数不少于
  写入数的交易日可判「完整无命中」。部署前历史日、CLI 手动回填、空池或部分失败日历史证据不足，只能判
  `unknown`（命中正证据仍 `hit`），不能写成确定无涨停；未连生产库实测缺日分布。
- **账户级规则范围已按 `account_ids` 绑定支持**：`require_limit_up_within` 必须显式绑定当前账户，解绑期间
  不生效、同一账户重绑恢复；其它交易规则类型仍 per-agent，不自动扩账户范围。
- **中文全文检索能力未核实**：PostgreSQL 是否装了中文分词扩展、`pg_trgm` 是否可用，本文没有实测；
  实现前要先确认，不能假设。
- **`memory/session/` 的 UI 行为未实测**：路径白名单允许、同步会扫描、索引和图谱会包含，这些是代码事实；
  但实际写入后的页面表现、索引截断情况没有跑过。
- **跨日复用的真实收益未量化**：本片按“默认持续复用”落地，收益（缓存命中、token 成本、连续性）要等
  会话审计积累后再评估；如果实测显示跨日复用的成本更高，改回 `daily` 只是改一个 Agent 配置项。
- **静默补看/合批已合入并实测（2026-12-24 复核）**：§2.7 的契约已由 `quiet_backlog` / `quiet_news_digest` 认领与 `agent.wake_budget_exhausted` 路由落地，隔离库测试见 `test_quiet_backlog_db.py` 等（详见 §2.6/§14）。
- **本文的“现状”来自源码与文档核对**：除 §2.8 的会话策略与交接卡外，其余标注为“未实现”的能力都没有运行验证。

---

## 15. 参考

- [记忆](../agent-memory.md)：四层、四张表、文件同步、冲突与已知缺口。
- [唤醒流转](../agent-wake-flow.md)：事件→队列→claim→CLI→收尾、预算与静默。
- [Agent Listener](../agent-listener.md)：ACP adapter、跨轮复用、轮换与交接（§13.8）。
- [Agent 上下文管理](agent-context-management.md)：按 CLI 会话看 prompt、静态/动态分层。
- [记忆页重构](agent-memory-page-resplit.md)：记忆与当前状态、文件/图谱信息架构。
- [形态选股](../pattern-screening.md)：`pullback_to_ma` 等条件的真实口径。
- [选股设计](stock-screener-design.md)：`limit_up_days_20` 等 P1 设计边界。
- [交易规则基准](../trading-rules-reference.md)：涨跌停、申报、费用与账户规则。
- [风控](../risk-control.md)：四闸门、mandate、熔断。
- [事件目录](../event-catalog.md)：`schedule.*`、`agent.agenda_due` 等事件类型。
- [时间语义](../time-semantics.md)：交易日、时点、采集对齐。
- [术语表](../glossary.md)：交易规则、账户规则、会话、轻唤醒等术语。

---

## 14. 第二片落地对照（2026-12-16，`BBcactus/agent-memory-recall`）

| 契约（§8–§11） | 实际落点 | 说明 |
|---|---|---|
| 摘要只写 `memory/session/`，不新增记忆表 | 正文仍进 `agent_memory_file`；新增 `agent_session_digest`（水位）+ `agent_session_digest_item`（条目/幂等键） | 水位与文件分离：文件丢了能重建，水位丢了会重复摘要（幂等键兜住） |
| 切换后低优先、不阻塞交接 | `prompt_snapshot` 只登记 `EnqueueSessionDigest`；`session-digest` interval job（60s）用 `FOR UPDATE SKIP LOCKED` 取线 | 登记走当前请求事务，生成不占本轮唤醒 |
| 有界、可追溯、无模型也能用 | `build_structural_digest`：来源区间 + 双方原话摘要 + 状态；`fact-priority-v2` token 预算（默认 768，provider 上下文 1% 夹 512–1536），按安全规则/未决/下一步/偏好/决策优先级保留，超限写明未纳入条数与区间 | `generator=structural` 明示不是模型摘要；缺模型不拼 transcript |
| 失败保留水位可重试 | `state=failed` + `attempts` + 指数退避（60s→1800s）+ `last_error`；Admin 可手动清退避 | 失败不推进 `last_seq`，下一轮从旧水位重跑 |
| 快速连续切换 / 重启 / 乱序 | `pending_to_seq` 只进不退、`dedupe_key` 唯一、租约 `lease_until`、迟到结果 `outdated` | 旧任务不覆盖新摘要，不产生重复文件 |
| 摘要不进默认记忆面 | `memory_search` 默认 `source=topic`（排除 `memory/session/`）、`memory_index_from_files` 跳过 session、图谱沿用同一过滤 | 只有显式 `source=session` 或摘要接口能取到 |
| 原话检索返回双方可见消息 | `SearchConversations` 只查 `chat_message`（user/agent）与 `chat_room_message`（owner+成员校验），`system` 不进检索 | 返回片段 + 邻近上下文；撤回返回但标 `recalled=true` |
| 隔离不靠 prompt | 用户端每个 `/my/...` 先 `GetMyAgent`；Agent 端 `_require_own_agent`；房间 `room_visible_to_agent` 双校验；Admin 默认无正文 | 作用域缺失/伪造 → 404，不提权 |
| 后台无模型时的退化 | 结构摘要（`## 来源` / `## 摘要` / `## 状态`） | 不是"假实现"：有来源、区间、决策/未决事项，能被检索与核对 |

**本片/第二片未做**：模型生成摘要（等 provider 能力）。**2026-12-24 复核已合入 `develop`**：静默补看/合批（#363）、核心记忆常驻（`## 常驻` 锚点排前/场景路径，不强制 ≤5 条、无强制校验）、60 日涨停示例、承诺执行证据（见 §2.6）、跨会话检索轻量中文归一化与原生记忆只读三态探测（#451）；另补连续复用会话中途摘要触发、多 listener/记忆冲突可见性（心跳 `local_state` + `agent.listener_conflict` 节流审计）与本机自建 `tools/` 只读清单上报（2026-12-24 item 621 审计 P2）。

**item 622 补齐承诺核验闭环**：后台周期核验与 owner 站内信通知、MCP/API 可核验参数、逾期/deadline 语义、口头承诺未登记最小兜底，见 §14.1。

### 14.1 承诺核验闭环落地对照（2026-12-24，item 622）

> §2.6 表中「承诺执行证据 | P1，未实现」与 §7.4/§11.5 的「MCP 缺数据窗」描述均按 2026-12-17 口径写就，
> 截至 2026-12-24 已过期，以本节为准。

| 契约 | 实际落点 | 说明 |
|---|---|---|
| 过了执行窗仍未兑现要主动发现，不靠打开页面才计算 | `VerifyCommitments`（`application/commitments.py`）+ `main.py` interval job `commitment-verify`（默认 300s；`commitment_verify_enabled` / `commitment_verify_lookback_hours`=168 / `commitment_verify_limit`=200）扫 `unfulfilled_commitment_agenda`（绑定未取消/未替代承诺、`now >= due_at + execution_window`、状态 pending/due/done） | 复用 `ListCommitments` 同一证据组装与 `evaluate_fulfillment`；attention 状态 `missed/failed/unproven/partial`；核验作业不新增列 |
| 通知 owner 且不消耗唤醒预算 / 不递归 / 静默不丢 | 发布 `agent.commitment_unfulfilled`（catalog P1，origin=scheduler，`wake_agents=False`，`dedupe_key=commitment_verify:{commitment_id}:{occurrence_at}:{status}`）→ `PublishEvent` 通知钩子写站内信 `commitment`（`_commitment` 模板） | `dedupe_key` 去重：周期扫描/重启/静默时段均不刷屏也不丢；不改写历史，后续证据补齐按最新状态展示 |
| 逾期提醒与 deadline 语义 | `RemindOverdueAgenda` 对绑定承诺在 `now > due_at + execution_window` 时置 `done` 并写 `agenda_item.auto_closed_at`（迁移 `20261309_agenda_auto_closed`）+ `_ensure_next_for`（周期承诺补下一次），不再普通逾期再提醒；普通未绑定议程保持原配置（grace 1800s / interval 3600s / max 2） | 与后台核验共用 attention 状态说明；系统自动收尾（含超窗/静音/撤权/承诺缺失）不算完成声明，`declarations_for` 只看 `auto_closed_at IS NULL` 的 done 行，显式 `agenda_done`（带/不带 note）仍算自述完成；`RemindOverdueAgenda` 不重复发核验通知 |
| MCP/API 可核验参数 | REST `CommitmentBody` 与 MCP `commitment_add` 都可选 `data_window_start/data_window_end`（成对）与 `reply_message_id`（`_create` 透传）；创建/列表返回 `note` / `verification_note` | 声明数据窗但无时点工具返回 `data_as_of_missing` / `data_not_in_window`（unproven，不拦截）；无 `required_tools/artifacts` 时 `declared_done` 非 `verified`，返回值明说 |
| 口头承诺最小兜底 | listener prompt 记忆写入规则 + 承诺任务段明确「答应未来动作必须当场登记，不能只在回复里说」；`append_turn_events` 在保存助手回复后用纯函数 `verbal_commitment_signal` 检承诺式措辞且本轮未调登记工具 → 仅审计 `commitment.verbal_unregistered` + warning，不拦消息、不改结果 | 本轮工具名取该 batch 已持久化全部事件、只看最后一次 `reset` 之后（`AppendTurnEvents` 返回 `tool_names`），先 POST tool_call 再单独 POST done 不误报；不做模型抽取/硬拦截；Admin 审计页/自主时间线（PLAN 类）可见 |
| 前端/Admin 感知 | 用户通知页筛选与标签（`notification-types.ts`）、Admin 通知页（后端标签）、事件页目录（`event-catalog.ts`）、用户承诺卡与 Admin 承诺 tab 展示 `verification_note` | 与后端 `NOTIFICATION_KIND_LABELS` / `EVENT_LABELS` 逐条对齐（`test_labels_inventory`） |
