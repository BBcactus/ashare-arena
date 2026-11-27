---
title: 唤醒成本与动态 prompt（合并定稿）
aliases: [wake-cost-and-dynamic-prompt, 廉价唤醒, 唤醒成本, lite 轮, 静默轮, 动态 prompt]
status: draft
updated: 2026-11-27
tags: [domain/agent, domain/events, domain/strategy, doc/design, doc/wake, doc/cost]
code_anchor: [backend/app/agent/listener/prompt.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/runner.py, backend/app/agent/listener/acp/session_reuse.py, backend/app/shared/events/application/publish.py, backend/app/shared/events/domain/catalog.py, backend/app/strategy/domain/role_profile.py, backend/app/identity/application/proactive_glance.py, backend/app/agent/application/watch_evaluator.py, backend/app/agent/application/wake.py, backend/app/agent/api/routes.py, backend/app/agent/api/mcp_server.py, backend/app/agent/domain/watch.py, docs/agent-bridge.md, docs/data-model.md, docs/event-catalog.md]
---

# 唤醒成本与动态 prompt（合并定稿）

## 0. 一句话与 owner 定稿

**一句话：钱不花在 prompt 文字上。一次唤醒的固定地板是 2.6 万 token，真正的杠杆是「一轮里模型被调用几次」；把高频唤醒变成「1 次调用、0 个工具、无会话」的 lite 轮，再用前缀缓存把 2.6 万地板压到 0.1 倍，500 次/天才算得过来。**

本文由三份并行调研合并而成（来源与取舍见 §8），owner 已对以下六条拍板，**不再作为开放问题**：

1. **「500 次」是 agent 醒来 500 次**，不是服务端触发 500 次。限额可配置、默认 500、支持无上限；前期验证阶段先不限制，跑通后再收紧。
2. **成本靠前缀缓存压**。`$45–205/天` 是按无缓存算的上界；命中 `cache_read`（约 0.1 倍单价）后，2.6 万地板 ≈ 2.6K 等效 token/次，加输出约 3K 等效/次，500 次约 **150 万等效 token/天**。边界是缓存 TTL 5 分钟：竞价时段高频唤醒命中率高，夜间/长间隔醒来会失效、按 1.25 倍重写前缀，但那时次数少、绝对量不大。**命中前提是前缀逐字节稳定**，所以 S1（把角色可变文本移出静态层）是前提条件。
3. **与 item 265 并存**：265 的日硬顶 3、30 分钟最小间隔、60 秒一拍、时段窗口全部不动，只给它标 `lite` 并计入轻唤醒池。
4. **静默轮不显示但必须记账**：不产生聊天气泡、不流式、不打断正在进行的轮；但 `wake_done` 与运行账要落，「为什么没动作」要能查。
5. **运行中不打断 + 积压事件一轮全量投递**：认领仍是一条，但把队列里同 agent 的待处理事件一起取出、合并进这一轮；不能靠提高 `limit` 认领多条（会触发 item 168 的重投环，见 `docs/agent-bridge.md` §3.2）。
6. **不引入服务端直连模型 API 的「轻判定通道」**。owner 2026-11-27 澄清：「我说的 claude 走 api 指的是 agent 客户端配置 api 登录不是 auth 登录。**我不想在服务端单独配置大模型配置，全走 acp**，最好 cli 开以下线」。所以所有模型调用（含 lite 轮）都必须由 listener 起 CLI、走现有 ACP 链路，服务端不维护第二份模型配置；lite 仍背 2.6 万固定地板，**500 次/天能否成立只取决于前缀缓存命中**（§3.3）。

---

## 1. 现状盘点（读代码，不猜）

### 1.1 一次唤醒的链路

1. `PublishEvent.execute`（`backend/app/shared/events/application/publish.py:227-330`）判预算/静默/主角收敛/合并，调 `enqueue_wake`。
2. listener claim 唤醒槽（`backend/app/agent/api/routes.py:430-560`），`limit=1` 是刻意的。
3. `AgentDaemon._run_session`（`backend/app/agent/listener/daemon.py:1065`）拼上下文（`:872-905`）。
4. `split_prompt`（`backend/app/agent/listener/prompt.py:847-880`）把 system 段与用户消息分开。
5. 按 capabilities 裁工具（`daemon.py:190-203`、`backend/app/agent/listener/acp/session_reuse.py:242-261`）。
6. 跑 CLI，模型通常发起 9–16 次工具调用。
7. 每轮 turn 落事件（`daemon.py:1219-1233`、`backend/app/agent/application/turns.py:190-216`）。
8. `wake_done` 收尾（`backend/app/agent/application/wake.py:225-283`），上报 `run_prompt`（`backend/app/agent/application/prompt_report.py:80-84`）。

注意现状的一个洞：`wake_done.summary` / `next_at` 只在事件回执里回显，**没有列落库**（`wake.py:279`），所以今天答不出「这轮为什么没动作」。

### 1.2 prompt 分段现状

| 段 | 中位 token | 静态/动态 | 进 system |
|---|---|---|---|
| `who`（身份 + 角色设定） | 108 | 静态 | 是 |
| `situation`（时点/来源/持仓/行情） | 494 | 动态 | 否 |
| `tools`（只列工具名） | 229 | 静态 | 是（item 243） |
| `owner_notes` | 仅编辑后变 | 半动态 | 否 |
| `closing`（收尾协议） | 381 | 静态 | 是 |
| `delta`（本轮新事件） | 363 | 动态 | 否 |

静态指纹 = `sha256(static_text)[:12]`（`prompt.py:98-104`）。只有「必稳 / 动态」两层，没有半稳层——这正是角色文本一改就整段会话重建的原因（见 §2.5）。

### 1.3 角色现状

角色档 `backend/app/strategy/domain/role_profile.py` 已有 `kind / brief / style / horizon / playbooks / mandate / capabilities / run_profile`。`run_profile.model` 字段存在但**当前没有代码读它**；订阅的标的与 playbook 正文也不进 prompt。也就是说，「按角色组装 prompt」今天只有 `who` 段一段文字在起作用。

### 1.4 预算与 item 265

- 唤醒次数：`DEFAULT_MAX_WAKES_PER_DAY=100`（`publish.py:64`、`backend/app/identity/application/agents.py:64`），可被 agent 用 `subscribe_update` 自写。
- 角色档另有 trading 96 / research 24 / risk 24 / review 12（`role_profile.py:73-136`），但**发布侧闸门不读它**。
- token 日闸 100,000,000；未计量按 50,000 记；`human.directive` / `system.kill_switch` / `contest.eliminated` 与 `risk.*` 豁免。
- item 265：`MAX_PER_DAY=3`、`MIN_GAP_MINUTES=30`、60 秒一拍、p≈1.1%/分钟、窗口 09:50–11:20 / 13:00–14:50（`backend/app/identity/application/proactive_glance.py:57-65`）。

### 1.5 已经存在的便宜机制（先别重复造）

- `watch_evaluator` 连续竞价每 30 秒一拍（4 小时≈480 拍/天/agent，**0 token**，`backend/app/agent/application/watch_evaluator.py:53`、`backend/app/core/config.py:101-102`）。
- watch 已支持指数涨跌幅、涨跌家数（`backend/app/agent/domain/watch.py:63-102`），AND 语义。
- `market.watch_hit`（P1）、随机主动唤醒（item 265）、`quiet_hours`、退订、`wake_done(noop)`、离线 outbox。
- 静态指纹 + 会话续用：同一前缀能复用 CLI 会话。

这些说明：**不是所有「看一眼」都要叫模型**。lite 轮要解决的是「需要判断、但判断很小」的那部分。

---

## 2. 成本实测

### 2.1 取数口径

- 真库：`ashare_arena`，11-24 ~ 11-27 15:30，agent 3（Claude/ACP）、4（Codex/ACP）。`run_prompt` 157 行；`run_record` 近 7 天 563 行中 97 行 `token_measured`（11-24 起才有，不能拿全库平均当基线）。
- 探针：`claude-agent-acp` 空目录、单轮、读 `RunResult.token_usage`，±10%，只覆盖 agent 3/4 约 2.5 天。
- **等效成本**（唯一能横向比的量）：`eff = input + 0.1×cache_read + 1.25×cache_write + 5×output`。`token_billed` 把缓存读按全价记，会把成本高估一个量级。

### 2.2 单轮账单

| 指标 | 值 |
|---|---|
| 单轮实付中位 | **$1.85**（p90 $4.85，区间 $0.62–6.26） |
| 其中 cache_read 占比 | 约 90% |
| 按来源中位 billed | rule 421K、scheduler 688K、human 391K |
| 97 个 measured run 的 billed p10/p50/p90 | 181,571 / 465,540 / 1,285,033 |
| p50 构成 | input 24,991 + cache_read 415,872 + output 2,712 |
| 按变体中位 billed | resume+claude 387K、resume+codex 886K、full+claude 934K、full+codex 692K |
| acted vs noop 中位 | 635K vs 189K |

工具调用次数与单轮成本近似线性：

| 工具调用 | 轮数 | 单轮均价 |
|---|---|---|
| 0–2 | 15 | $0.443 |
| 3–5 | 17 | $1.382 |
| 6–10 | 21 | $2.428 |
| 11–20 | 12 | $3.857 |
| 21–40 | 10 | $5.595 |

单轮时长中位：rule 111s、scheduler 61s、human 48–122s，最长 787s。500 次/4 小时 = 29 秒一次——**现状的完整轮根本跑不到这个频率**。

### 2.3 固定地板：2.6 万 token

裸 harness 三组探针：

| 配置 | input | cache_read | 说明 |
|---|---|---|---|
| 裸 Claude Code harness | 27,230 | — | 不挂 MCP、不清 system |
| 挂全部 89 个 MCP 工具 | 23,329 | 4,096 | 合计 **27,425**，只多 195 |
| `systemPrompt` override + 400 字判定指令 | 25,848 | — | 仍在地板附近 |

结论：**arena 自己拼的 prompt 不是成本项**。S4 之后 full prompt 中位 1,213 token、resume 744 token，占 billed 不到 0.3%；改 prompt 最多省 4%。地板的大头是 harness 自带的系统提示与工具协议，砍不掉。

### 2.4 杠杆是轮数，不是字数

| 一轮内的模型轮次 | 中位等效 token |
|---|---|
| 0–1 | 20,532 |
| 2–3 | 42,171 |
| 4–6 | 90,074 |
| 7–12 | 96,218 |
| 13+ | 302,257 |

每多一轮，边际 1.5–2 万等效 token。11-27 平均 15 次工具调用/轮、中位 6、最大 66（另一份统计按 batch 聚合：p50 5、均值 10.9、max 77）。所以「lite 轮」的收益不在 prompt 短，而在**把 6 轮压成 1 轮、把工具循环压成 0 次**。

### 2.5 改角色 = 一次约 18 万 token 的会话重建

静态指纹只认 `who/tools/closing` 三个段。角色文本（brief/style/mandate）在 `who` 里，改一次角色就翻转指纹，`session_reuse` 判定不可复用，整段会话重建。实测一次重建约 **18 万 token**，等于 7 次普通唤醒（run 1923–1934）。

这条比「prompt 瘦身」值钱：把角色可变文本移出静态层（S1），既让角色可编辑而不触发重建，也让前缀在角色之间保持逐字节稳定——后者正是缓存命中的前提。

### 2.6 工具面：schema 很大，但不进首包

89 个工具的完整 JSON（name + description + inputSchema）是 86,065 字符（CJK 11,731 / ASCII 74,334），cl100k 口径 31,486 token、o200k 口径 27,660 token；description 占 28,284 字符，最长 `role_update` 803 字符。

但**它不进首包**：挂满 89 个工具只多 195 token，日志里能看到 `ToolSearch` 按需加载。真正进首包的是 Claude Code 自带的 12 个内置工具——`runner.py:126-130` 的注释实测裁掉后 input 从 23.4k 降到 16.1k（12 个 schema ≈ 7.3K）。

所以工具面的正确结论是：

- 裁 MCP 工具**不省地板**，只省「模型真要调用时加载 schema」的那部分；lite 轮零工具，连这部分也省了。
- 完整轮的工具裁剪仍有意义（少一次 `ToolSearch`、少一段 schema 进上下文），但它是第二位的。

> 第一份调研用字符折算得出「工具面占 88%」，已被本节探针证伪：它把 harness 自带的部分算成了 MCP 工具。该结论不采信。

### 2.7 结论

1. prompt 文字不是成本项；固定地板 2.6 万，砍不动。
2. 成本 ≈ 工具循环次数 × 上下文体积；每多一轮 1.5–2 万等效 token。
3. 现状无法高频唤醒：一轮 61–111 秒，500 次/4 小时 = 29 秒一次。
4. 静默轮今天并不静默：`noop` 仍产生约 150 条 turn 事件、一条 `chat_message`、一份 `run_prompt`。
5. 改角色会触发整段会话重建（约 18 万 token），高频编辑角色必须先把静态层拆干净。
6. lite 不是另一条链路：它仍是 CLI 的一次无会话调用，地板照背，没有服务端直连旁路可绕。

---

## 3. 成本模型（500 次/天怎么算）

### 3.1 算式

```
每次唤醒等效 token E = 固定地板 × 缓存系数 + 输出 × 5 + 额外轮次 × 18,000
缓存系数 = h × 0.1 + (1 − h) × 1.25      # h = 命中 cache_read 的比例
500 次/天 = 500 × E
```

- **固定地板**：26,000（§2.3 实测 25,848–27,425，取 2.6 万）。
- **缓存系数**：命中按 0.1 倍读，未命中按 1.25 倍写（当前 provider 实测单价；换 provider 要重测）。
- **输出**：按 5 倍单价折算；lite 单行判定 100–200 token。
- **额外轮次**：完整轮每多一次模型调用约 1.8 万等效 token（§2.4），lite 轮为 0。

### 3.2 500 次/天的估算区间

lite 轮（0 工具、单次调用、输出 200 token）：

| 缓存命中率 h | 每次等效 token | 500 次/天 | 折价后金额/天 |
|---|---|---|---|
| ≈100%（定稿口径） | 3.0K | **1.5M** | ≈$7 |
| 100%（按输出 200 计） | 3.6K | 1.8M | ≈$8 |
| 90% | 6.6K | 3.3M | ≈$15 |
| 50% | 18.6K | 9.3M | ≈$41 |
| 0（每次 1.25 倍重写） | 33.5K | 16.8M | ≈$74 |
| 对照：完整轮现状中位（6 轮） | 93K | 46M | ≈$205 |

- owner 定稿的 **1.5M 等效 token/天** 对应「命中率接近 100%、输出按 100 token 计」；真实区间按命中率 1.5M–3.3M（h≥90%），最坏全 miss 16.8M。
- 金额按实测混合单价 $4.4/M 折算，只用来比量级，不作为预算承诺。
- 无缓存上界 `$45–205/天` 来自探针：500 × $0.09（0–1 轮冷启动）到 500 × $0.41（现状中位）。**缓存把它压到 $7–15 量级，这是 owner 判断成立的地方。**

### 3.3 唯一支点：前缀缓存命中（最高风险假设）

lite 轮也走 CLI/ACP（§0.6），没有服务端直连旁路，所以 2.6 万地板绕不过去。代入 §3.1 的算式，**500 次/天唯一的自由变量就是缓存系数 h**：

- 命中条件三条，缺一不可：
  1. **同 agent、同一份前缀**：lite 每轮用同一套必稳段（S1 固化），不同角色之间不共享。
  2. **前缀逐字节稳定**：段顺序、分隔符、角色可变文本都必须固定；任何按条件拼接让指纹抖动，缓存就断。
  3. **两次请求间隔 < TTL（5 分钟）**：竞价时段 30 秒–2 分钟的唤醒节奏天然满足；夜间长间隔会失效。
- 命中率掉下来的代价（lite，0 工具，输出 200 token）：

| h | 每次等效 | 500 次/天 | 相对满命中 |
|---|---|---|---|
| 100% | 3.6K | 1.8M | 1× |
| 90% | 6.6K | 3.3M | 1.8× |
| 50% | 18.6K | 9.3M | 5× |
| 0 | 33.5K | 16.8M | 9×（未命中按 1.25 倍写，比不缓存还贵） |

这是本方案**风险最高的假设**：地板、单价、轮次都是实测，只有 h 是估算，而 500 次/天完全建立在它上面。S4 落地后第一件事是量 lite 轮的 `cache_read / (input + cache_read)`；低于 80% 就把 lite 频率或窗口收回来，不要硬撑 500。

### 3.4 失效边界与写放大

- **TTL 5 分钟**：夜间与长间隔醒来必然失效，按 1.25 倍重写；好在 `quiet_hours` 让夜间次数少，绝对量不大。
- **写放大**：首次写入与每次失效重写都是 1.25 倍。如果唤醒间隔长期大于 TTL，缓存比不缓存更贵——所以 lite 必须集中在竞价时段（item 265 的窗口正好合适），不要为了「保温」在夜间空转。
- **完整轮靠 `session_reuse` 保持会话前缀**；lite 无会话，靠「每轮前缀相同」跨请求命中。
- **前缀主体是 harness 自带的 2.4 万**，arena 只能保证自己那 1–2K 不抖动。所以 S1 的价值有两层：避免改角色触发 18 万重建，以及让同一角色跨轮共享前缀。

### 3.5 完整轮的真实位置

500 次/天只对 lite 轮成立。完整轮（带工具、多轮）按现状 93K 等效/次，500 次 = 46M/天，**不可行**；所以完整轮继续走池 A 的 96/24/12 档，lite 才是「高频看盘」的载体。两者不是替代关系，是分层。

---

## 4. 方案

### 4.1 预算语义（定稿 1）

- **计数单位 = agent 被真的叫醒并跑了一轮**（lite 或完整），不是服务端规则检查。`watch_evaluator` 的 480 拍/天、服务端预筛都不计入。
- 两个池：
  - **池 A（完整轮）**：沿用 `max_wakes_per_day` 与角色档 96/24/12，本方案不动。
  - **池 B（轻唤醒/lite）**：新增 `lite.max_per_day`，**默认 500**，`None`/`0` 表示不限；平台级 `Settings.lite_wakes_per_day` 同口径。验证期把环境配置设为不限，跑通后再收紧到 500。
- 计数口径：`wake_queue` join 事件按 `type` 统计当日已消费；写入口只允许角色档与平台配置，**不进 agent 可自写的 `budget`**（item 265 的常量同理，见 §4.6）。
- 无上限时的兜底是平台日 token 闸（1 亿）+ 80% 告警，不是靠次数。

### 4.2 prompt 三层（S1，lite 500 次的前置条件）

**S1 不是优化项，是准入条件**：前缀不稳定 → 缓存不命中 → 500 次/天不成立（§3.3）。它同时消掉「改角色触发 18 万 token 重建」这个隐藏成本。

按「变化频率 × 正确性」切，不按语义切：

| 层 | 内容 | 放哪 | 缓存 |
|---|---|---|---|
| **必稳** | 身份骨架、权限声明、工具协议、收尾契约 | system | 逐字节不变，参与静态指纹 |
| **半稳** | 角色人设/brief/mandate/playbook 正文、按事件类的模板 | 用户消息 | 不参与指纹；同类事件逐字节相同 |
| **动态** | 时间、来源、事件增量、行情快照、持仓、access、上轮结论 | 用户消息 | 不缓存 |

要点：

- `who` 里只留「你是谁 + 权限边界 + 输出契约」，角色可变的 brief/style/mandate 移到半稳层。
- 半稳层按事件类型索引：`EVENT_PLAYBOOKS: dict[str, str]`，先做 8 类（`human.directive`、`market.watch_hit`、`agent.proactive_glance`、`risk.*`、`trading.*`、`competition.*`、`schedule.*`、默认）。同类事件的前缀逐字节相同，才可能命中缓存。
- 段顺序固定，段之间用固定分隔符；任何「按条件拼接」都可能让指纹抖动，必须走模板而不是 f-string 拼散句。
- 角色新增 `prompt_profile`（JSONB）：`sections` 可选段、`max_chars`（默认 4000）、`playbooks` 模板集、`lite` 档、工具集合（复用 `capabilities`）、运行档位（复用 `run_profile`）。
- **不可由角色配置**：收尾契约、权限口径、`as_of`/`gap` 语义、审计、静默上报口径、预算硬闸。

### 4.3 按角色组装

角色决定六件事：可选段、段上限、半稳模板集、lite 档、工具集合、运行档位。

- 配置流到 listener：`run_limits`（`backend/app/agent/api/routes.py:398-428`）新增 `prompt_profile` / `lite_profile`，**不新表、不迁移**。
- 研究角色可以关掉交易段、只留数据与事件段；风控角色只留持仓与风险段；复盘角色可以关 lite。
- 工具集合已有 `capabilities`，角色组装不重复造一套。

### 4.4 lite 静默轮

- **触发**：先只接 `agent.proactive_glance`（item 265）；S5 再放开 P2 事件。`market.watch_hit` 仍走完整轮（它通常需要动作）。
- **输入**：服务端在 claim 回执里预置 `lite_snapshot`（约 250–350 token）：时间、指数、涨跌家数/涨停数、持仓摘要、watch 命中项、上一轮结论。数据源全部是已有读用例，不新增采集。
- **输出**：强制单行 ≤40 字：
  - `SILENT <理由 ≤20 字>` → `outcome=noop`，理由落 `run_record.summary`；
  - `WAKE <理由>` → 同轮升级为完整判断（见 §4.5）。
- **工具**：零个。判断所需数据全在 prompt 里；不给工具就不会有工具循环。
- **链路**：仍由 listener 起 CLI 走 ACP（§0.6），只是不建/不复用会话；所以 2.6 万地板照背，快照只是 arena 自己那 250–350 token，省钱全靠前缀缓存。
- **模型**：只能用 `run_profile.model`（CLI 侧已配置的档位，多数是 flash 档）；服务端不新增模型配置，也不起直连 API 的旁路。
- **会话**：不建 CLI 会话、不复用、不产生 turn 事件、不 `start_message`/`chunk`、不物化 `chat_message`、不报正文。
- **wake_done**：由 listener 代调，`outcome=noop`，`summary` 写理由。

### 4.5 静默轮记账（定稿 4）

三个方案里选 B+：

| 方案 | 可行性 | 问题 |
|---|---|---|
| A 完全不上报 | 不可行 | pending 槽不释放，后续唤醒被挡；reaper 记 timeout |
| B 只 `wake_done(noop)` | 可行 | 答不出「为什么没动作」 |
| **C = B + 理由落库** | **推荐** | 需要 `run_record.summary` 列 |

三条硬约束：

1. **不显示**：不物化 `chat_message`，不推 `chat_message` 事件，前端无气泡。
2. **不打断**：lite 与完整轮共用 `_drain` 串行；有轮在跑时 lite 排队，不抢占。
3. **必须能查**：`wake_done` 落库；`run_record` 增 `summary text nullable`（截断 500 字）；`run_prompt` 只留 `variant='lite'`、`content=''`、`sections=[]`（`VARIANTS` 扩为 `full/resume/lite`，`prompt.py:19`）。

`claim` 回执带 `recent_summaries`（最近 3 条 noop），供下一轮 `last` 段使用，避免重复判断同一件事。

### 4.6 与 item 265 并存（定稿 3）

- 265 的常量（3 次/日、30 分钟、60 秒一拍、窗口）**全部不动**；它自身仍受 3 次/日限制。
- 265 只是池 B 的一个来源：发事件时标 `mode=lite`，计入 `lite.max_per_day`，不占池 A。
- S5 再放开 P2 事件走 lite；P0/P1 仍走完整轮。
- **反推荐**：把 265 改成 500 次/30 秒——那会让它在 item 265 的语义里失真，且绕过角色档的差异化配置。

### 4.7 批量投递（定稿 5）

现状：**不打断已成立**（`daemon.py:727-773` 的 `_drain` 一次只跑一条；SSE 只置信号 `:563/:835`），但**一次性交付不成立**：`publish.py:318-330` 只合并同类型，`COALESCED_WAKE_TYPES` 只有 `human.directive`（`publish.py:78-84`）。事件唤醒逐条认领逐条跑。

改法：

1. `wake_queue` 增 `event_ids bigint[]`，保留 `event_id = event_ids[0]` 兼容旧查询。
2. `enqueue_wake` 时查同 agent 的 pending 未认领槽：有则追加 `event_ids`、`priority=min(...)`、`run_after` 取更早。
3. 不再按类型白名单合并——`COALESCED_WAKE_TYPES` 连 `room_id` 例外一起退役。
4. P0 合并时抬 `priority=0`，但**不打断**当前轮；`system.kill_switch` 仍在服务端直接执行。
5. claim 回执加 `events: [{event_id, type, severity, payload, as_of}]`，按 `created_at` 排序，单次 ≤20 条；保留 `event_type`/`event_payload` = 首条，兼容旧 listener。
6. prompt 只写「共 N 条：类型×次数 + 首末时间 + 每条一行摘要」（约 15 token/条），正文用 `event_list` 按需取。
7. `wake_done` 关 run 视为 `event_ids` 全部已投递。

影响面 7 个文件（迁移、`ports.py`、`sql_store.py`、`publish.py`、`routes.py`、`prompt.py`、`daemon.py`）。风险：单轮变大（限 20 条）、P0 需能查「随哪轮消费」、旧 listener 双向兼容。

### 4.8 飞书 / 企微（判断，不在本方案实现）

可复用：事件中枢、`wake_queue`、prompt 三层、lite、预算与审计、transport。要新做：长连接 adapter、外部身份映射、`dedupe`、出站回复、富文本。外部消息走 lite 的价值更大（大部分是「在吗/怎么样」），但**不能直接沿用静默策略**——不回消息是产品行为，不是省钱。

### 4.9 可选优化与明确不做

**明确不做：服务端直连模型 API 的「轻判定通道」。** owner 2026-11-27 澄清后，这条从「可选」改为「不做」：不在服务端单独配置模型，所有模型调用全走 ACP/CLI。它原本的价值是用 1.5K/次 换掉 2.6 万地板；代价是第二套调用链、第二套计量与审计，而且会绕开 agent 自己的角色档与工具边界。前缀缓存能把地板压到 0.1 倍后，这条旁路的收益不足以抵消分裂。

**仍可选：服务端规则预筛**（不叫模型，不违反「全走 ACP/CLI」）：把一部分「明显没事」的判断留在 `watch_evaluator`（0 token），只把命中项送进 lite。它符合「数字归工具，判断归 agent」，但规则会侵蚀 agent 的自主性，先只做数据预筛（涨跌家数、指数阈值），不做动作判断。

---

## 5. 分片落地（S1–S6）

> S1、S2 排最前：S1 是 lite 500 次能否成立的**前置条件**（前缀不稳就没有缓存，没有缓存就没有 500 次），S2 是 owner 明确要的功能（15:41）。

### S1 prompt 分层 + 按角色组装

**改哪些文件**

- `backend/app/agent/listener/prompt.py`：固化 `who/tools/closing` 的必稳段；新增 `EVENT_PLAYBOOKS`；`situation` 留在动态层；`build_prompt_sections` 按 `prompt_profile` 选段、按角色填半稳模板。
- `backend/app/strategy/domain/role_profile.py`：默认 `prompt_profile` / `lite`。
- `backend/app/agent/api/routes.py:398-428`：下发 `prompt_profile`、`lite_profile`。
- `backend/app/agent/listener/daemon.py:872-905`：接收并传给 `split_prompt`。
- `docs/glossary.md`：新增「轻唤醒 / lite 轮 / 静默轮 / 唤醒槽」术语。

**验证**：同一角色、两种事件类型、两种 `access` 下，`static_fingerprint` 不变；连续两次 full 唤醒日志不出现 `acp_session_new`；改角色 brief 后不触发会话重建（对比 `session_reuse` 命中）；上线后 lite 轮 `cache_read` 占比 ≥90%（即 §3.3 的 h）。

**风险**：段顺序变化会让在线会话重建一次（约 18 万 token/agent），发布时选在收盘后。

### S2 批量投递（积压事件一轮全量）

**改哪些文件**：迁移 `wake_queue.event_ids`；`backend/app/shared/events/domain/ports.py`；`backend/app/shared/events/infrastructure/sql_store.py`；`publish.py`；`backend/app/agent/api/routes.py`（claim 回执）；`prompt.py`；`daemon.py`；`docs/agent-bridge.md` §3.2、`docs/data-model.md`、`docs/event-catalog.md`。

**验证**：同 agent 连发 5 类事件只产生 1 个槽、`event_ids` 5 条；P0 合并后 `priority=0`；重复 claim 幂等；旧 listener（不认 `events`）仍能跑；单轮 20 条上限生效。

**风险**：单轮上下文变大（限 20 条 + 摘要行）；P0 需要能查「随哪轮被消费」；旧 listener 兼容要双向测。

### S3 服务端 lite 轮与池 B

**改哪些文件**：`backend/app/identity/application/proactive_glance.py`（标 `mode=lite`）；`publish.py`（池 B 闸）；`backend/app/core/config.py`（`lite_wakes_per_day=500`）；`backend/app/agent/api/routes.py`（claim 加 `mode`/`lite_snapshot`/`recent_summaries`/`lite_profile`）；新增快照读用例（放 `analysis` 领域 application）；迁移 `run_record.summary`；`backend/app/agent/application/wake.py`（落库）。

**验证**：池 B 满 / `None` / 计数正确；265 仍只到 3 次/日；`mode` 在回执里正确；快照缺数据时写 `gap` 不当 0。

**风险**：`wake_queue` 没有 `run_id`，计数需 join 事件表，量大时要加索引。

### S4 listener lite 执行

**改哪些文件**：`daemon.py` 新增 `_run_lite` 并按 `mode` 分流；`runner.py` 支持 `--model` 并裁全部工具；`prompt.py` 新增 `build_lite_prompt`、`VARIANTS` 加 `lite`；`session_reuse.py` 不走会话。

**验证**：连续 20 轮 lite 不产生 turn 事件、不物化 `chat_message`、`run_prompt` 只有 `variant=lite` 空行、`wake_done.summary` 有值。

**风险**：`--model` 在不同 CLI 上参数不同（Claude/Codex/OpenCode/DSH 四套实现），需要按 adapter 能力探测。

### S5 与 item 265 合并 + 放开 P2

**改哪些文件**：`proactive_glance.py`（仅标 lite、计池 B，常量不动）；`publish.py`（P2 走 lite）。

**验证**：265 仍 3 次/日、≥30 分钟间隔；P2 事件走 lite；`WAKE` 率过高时能自动回落到完整轮（升级率指标）。

**风险**：`WAKE` 率过高会把 lite 变成完整轮的入口，成本回到池 A；S6 的观测要先到位。

### S6 观测与收尾

**改哪些文件**：admin 视图（lite/full 分开、silent 率、升级率、池 B 用量、合并轮次、P0 消费）；`docs/glossary.md`；`docs/data-model.md`；`docs/changelog.md` 追加。

**验证**：管理后台能按 agent 看「今天醒了多少次、多少次 SILENT、为什么」；`check_docs.py` 0/0。

**风险**：指标口径要与 `run_record`/`run_prompt` 对齐，避免两套数。

---

## 6. 开放问题（真正待决）

1. **lite 用哪个模型**：只能在 `run_profile.model` 已配置的档位里选——服务端不新增模型配置，也不起直连旁路（§0.6）。推荐先用角色当前档位跑通；确实要更小档位，就改该 agent 的 CLI 配置，而不是加第二条调用链。
2. **WAKE 升级路径**：推荐同轮继续（追加完整工具集再跑完整回合，首调用上下文 3K→16K），不另起一轮。
3. **lite 时段**：推荐沿用 item 265 的 09:50–11:20 / 13:00–14:50，先不扩到夜盘（无夜盘）。
4. **无上限的兜底**：推荐平台日 token 1 亿 + 80% 告警；次数不设第二道闸。
5. **单槽合并上限**：推荐 20 条；超过的留到下轮，不丢事件。
6. **静默理由字段**：推荐 `run_record.summary` ≤200 字（列长 500），不够再开 `meta`。

## 7. 未验证与缺口

- lite 的实际成本未实测：$0.01–0.03/次是算式外推，S4 落地后用 `run_record` 复核。
- 2.6 万地板只在 Claude Code 上实测；Codex / OpenCode / DSH 要各自重测，lite 跨 CLI 时成本不同。
- `--model` 跨 CLI 未验证。
- lite 快照用例归属（`analysis` vs `identity`）未定。
- 500 轮/天的 DB 写压未测（`wake_done` + `run_record` + `run_prompt` 各一行）。
- 批量投递的收益无法用历史数据量化（过去没有合并记录）。
- 快照字段是否够判断未验证。
- 缓存命中率只有竞价时段的间接证据（cache_read 占 90%），没有按 lite 轮/时段拆过——这是 §3.3 的风险点。

## 8. 合并说明

| 来源 | 取什么 | 不取什么 |
|---|---|---|
| `37a73ba`（第三份，已按 owner 拍板定稿） | S1–S6 骨架、prompt 分段与角色组装、lite 执行、silent 记账、item 265 整合、批量投递 | — |
| `fc23680`（第二份，探针实测） | 2.6 万地板三组实测、工具延迟加载（+195）、轮数分桶、「改角色≈18 万重建」、`eff` 口径、已存在的便宜机制 | 其「服务端看 500 次」的预算口径（被 owner 定稿 1 推翻）、B1/B2 两条服务端直连路线（明确不做：owner 要求全走 ACP/CLI） |
| `95728b3`（第一份） | 真库统计口径：97 个 measured run 的 p10/p50/p90 与构成、按变体/outcome 的分布、预算与 265 的实现事实 | 「工具面占 88%」「lite 9 工具 2.4k」的结论——已被探针证伪，前者把 harness 自带部分算成了 MCP 工具，后者假设工具进首包 |

定稿后新增/改写的部分：§0 六条定稿、§3 成本模型（缓存折扣、500 次区间、唯一支点与失效边界）、§4.1 预算语义、§4.9 明确不做服务端直连模型、§8 合并说明。原三份中的开放问题只保留真正待决的 6 条（§6）。
