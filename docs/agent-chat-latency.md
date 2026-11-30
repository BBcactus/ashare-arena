---
title: 对话时延优化
aliases: [Chat Latency, 时延]
status: stable
updated: 2026-11-21
tags: [doc/reference, domain/agent, domain/performance]
code_anchor: [backend/app/agent]
---

# 对话时延优化（turn 链路）

> 对象：前端 `ChatPage` → `POST /api/v1/messages` → 事件中枢 → listener 认领 → 本地 CLI → turn 事件回流。
> 链路契约见 `agent-bridge.md` §3.1、`agent-listener.md` §11.1；本文只谈**快不快**，不谈对不对。

## 0. 一句话

**慢不是桥接的错，是"每轮起新进程 + 每轮重灌上下文 + CLI 不吐字"三件事叠出来的**。
A股盘面问答要的是"秒回 + 能干活"，所以这三件事都得打掉，但**不能**用"平台内置模型代答"这种断身份、断审计的捷径换速度。

## 1. 基线（真机实测，2026-11-21 凌晨，agent 3 / codex / gpt‑6.1‑sol）

| 轮次 | batch | queued→claimed | reset 到达 | 首个 delta | done | 全程 | CLI tokens |
|---|---|---|---|---|---|---|---|
| 探针 1 | `turn-smoke-turn-2` | ~0.5s | +2.2s | +26.6s | +36.9s | 36.5s | 未记 |
| 探针 2 | `turn-ui-smoke-…` | ~0.5s | +2.2s | +26.6s | +36.9s | 34.3s | 未记 |
| 界面使用 1 | `turn-f1615684-…`（"嗨"） | ~0.6s | +1.5s | **+32s** | +32.3s | 32s | 16,226 |
| 界面使用 2 | `turn-ab15da25-…`（能力询问） | ~0.6s | +1.8s | **+43s** | +53.7s | 54s | 23,751 |

可见：**广播链路只占 2s 以内，其余全是 CLI 侧**。首个字到达时间 ≈ 整轮结束时间，说明 codex 这一版基本不流式。

## 2. 时间花在哪（按可优化性归因）

| # | 环节 | 实测/证据 | 占时 | 可消除? |
|---|---|---|---|---|
| 1 | 广播链路：POST→事件→wake→listener 认领 | 日志 `wake.claim` 距 POST 0.5–0.6s | ~2% | 已接近下限（SSE 只通知、listener 自认领） |
| 2 | 事件→认领的轮询兜底 | 无 SSE 时每 3s 一轮 | 0–3s | 有 SSE 时已消除 |
| 3 | **CLI 冷启动 + 载入工作区** | `prompt.md` 落盘 → 首行输出 2–4s | ~10% | 可（常驻进程 / 会话续用） |
| 4 | **重灌上下文**：四段 prompt 3.6 KB + MCP 工具 schema + CLI 自带说明 | codex 每轮报 16k–24k tokens，而 prompt 只有 ~1.3k tokens | ~20%（token 生成时间） | 可（会话续用 / 工具集裁剪） |
| 5 | **agent 自己的推理 + 工具循环** | stderr 里 `hook: PreToolUse`、`mcp: ashare-arena/wake_done` 等 | 不可避免，但应可见 | 不可消除，可**暴露**成 progress |
| 6 | **CLI 输出缓冲（不吐字）** | 首 delta 26–43s，且和 done 同秒 | ~40%（主观等待的主要来源） | 可（真流式） |
| 7 | 服务端物化 + 前端 invalidate | 毫秒级 | ~0 | 不用管 |

结论：**"感觉慢"的 70% 来自第 6 项和第 4 项**，两者都能在不牺牲架构的前提下解决。

## 3. 目标（SLO）

| 指标 | 现在 | 目标 | 说明 |
|---|---|---|---|
| 首字延迟 p50 / p95（短问答） | 26–43s | **≤ 3s / ≤ 8s** | 以第一个 `delta` 或 `progress` 到达为准 |
| 整轮 p50 / p95（空仓问答） | 32–54s | **≤ 12s / ≤ 25s** | codex/claude 有差异，按 preset 分指标 |
| 唤醒→reset 到达 | 1.5–2.2s | ≤ 1.5s | 已接近 |
| 用户"感知在动"的时间 | 0（空白思考中） | 每次 spawn 后 3s 内必有 progress | 前端三点动画不算"在动" |

## 4. 优化项

### A. 真流式（收益最大，先做）

- **claude preset 已具备**：`claude -p --output-format stream-json --verbose` 是逐 token 的，`runner._delta_of` 已能取 `delta/text/content`，只是从未真机跑过完整对话。→ **先用 claude 跑一轮做对照基线**，很可能立刻达标。
- **codex preset 目前不吐字**：`codex exec -` 把整段答复在收尾时一次性写 stdout。改法：按版本核对 `codex exec --json`（JSONL 事件流）或 `--experimental-json`，在 `runner.py` 里按 preset 声明 `streaming=True` + 行解析器。
- 兜底：若某版本 codex 确实不流式，**降级策略**是"先出 progress、再出全文"，并把该 preset 标注为 `streaming=False`，前端据此把光标换成"正在处理…"而不是假装打字。

验收：codex 一轮里 `delta` 事件数 ≥ 3 且首 delta 距 spawn ≤ 8s；不达标则记录版本号并走兜底。

### B. progress 事件（主观时延减半）

- 现状：`kind=progress` 在契约里留好了，listener 一次也没发。
- 数据源现成：codex 的 stderr 里有 `hook: PreToolUse` / `mcp: ashare-arena/wake_done started` / `tokens used`；claude 的 stream-json 里有 tool_use 事件。
- 映射规则（只给"人话"，不泄内部）：
  - `mcp: ashare-arena/market_*` → "在看行情"
  - `mcp: ashare-arena/order_*` → "在下单/撤单"
  - `mcp: ashare-arena/note_*|agenda_*` → "在记笔记/排计划"
  - 其它 tool_use → "在调用工具"
- 节流：同一文案 2s 内只发一次；一轮最多 20 条（`MAX_TURN_EVENTS=200` 不变）。
- 前端：`StreamingBubble` 已显示 `stream.progress`，只需后端补数据。

验收：spawn 后 3s 内必有一条 progress；一轮 progress 数 1–20。

### C. 会话续用（去掉"每轮重新认识自己"）

- 现状：每轮新进程 + 全量四段 prompt，agent 没有跨轮记忆，16k–24k tokens 里大半是重复的自我描述与工具 schema。
- 做法：
  1. `agent_conversation` 增 `cli_session_id`（每个 CLI 一族一个）；
  2. 首轮正常起，从 CLI 输出里抓 session id（claude stream-json 有 `session_id`；codex 有 session/thread id），存库；
  3. 后续轮用 `--resume <id>`（claude）/ `exec resume <id>`（codex），prompt 退化为**增量段**：只给"第 2–4 段 + 本轮用户消息"，不再重灌"你是谁"和工具清单；
  4. 会话失效（CLI 报找不到 session）→ 清空 `cli_session_id` 走首轮路径，用户无感。
- 收益：token 降 50–70%，首字延迟随之下移；多轮连贯（"它记得上一句"）。
- 风险：跨轮记忆会让审计变模糊 → 对策是**每轮仍然落 `chat_message` 与 turn 事件**，审计以事件流为准，不以 CLI 会话为准。
- 配置开关：原计划 `listener --session-reuse on|off` 默认 off；实测后直接**默认开**（失效自动回退一次），暂不加开关，需要时再加。

### D. 工具集裁剪（token 瘦身）

- 现状：对话轮也挂全量 MCP 工具（交易/行情/笔记/计划/事件…），schema 占了 token 大头。
- 做法：按唤醒来源给工具集：`human` 对话轮只挂 **只读 + 对话必需**（quotes/kline/pool/position/account/note/agenda/wake_done），交易类工具在对话里也可挂但要求 `confirmed`（已是现状）；定时/行情唤醒才挂全量。
- 收益：codex 报的 16k+ tokens 有明显下降；也降低 agent"误用工具"的概率。
- 风险：用户在对话里直接说"买入"而工具没挂 → 对策：`human` 轮保留交易工具，只裁掉与对话无关的（如批量采集/管理类）。

### E. 常驻进程（长期项，收益大但复杂）

- listener 每轮 `spawn` 一次 CLI；改为**每 agent 一个常驻 CLI 进程**，用 stdin/stdout 的 stream-json 协议对话（claude 支持 `--input-format stream-json --output-format stream-json`）。
- 收益：冷启动归零（省 2–4s），会话天然连续（C 的强化版）。
- 成本：进程生命周期、崩溃重启、串行化、超时、日志切分全要重做；与"一个唤醒一个独立工作目录"的隔离模型冲突。
- 结论：**先不做**。等 A/B/C 上线、仍不达标再评估；届时另写设计。

### F. 双车道（分流，不是替代）

- 纯问答（"为什么买 XX""复盘今天"）走**短上下文 + 完整 agent**；下单/写操作走完整链路 + 风控 + 审计。
- 明确不做：平台内置模型代答。那会断掉"判断归 agent"、断审计、断记忆——省 10 秒，赔掉整个架构。

## 5. 分期

| 期 | 内容 | 产出 | 验收 |
|---|---|---|---|
| P0 | 时延埋点（见 §6）+ claude 流式对照 + codex 流式改造/兜底 | 每轮 `turn.timing` 日志与 done payload 里的计时 | 能用一条 SQL/一行日志看出各阶段耗时 |
| P1 | progress 映射（B）+ 工具集裁剪（D） | spawn 后 3s 内必有"在看行情/在思考" | 首字 p50 ≤ 8s |
| P2 | 会话续用（C） | `cli_session_id` + 增量 prompt + 失效回退 | 首字 p50 ≤ 3s、token 降 ≥ 50% |
| P3 | 常驻进程（E）评估 | 设计稿，不写码 | — |

### 5.1 落地状态（2026-11-21，P0–P2 已上线）

| 项 | 状态 | 位置 |
|---|---|---|
| P0 埋点 | ✅ `timing` 进 done payload + `turn.timing` 一行日志（含 `in_tokens/out_tokens`） | `backend/app/agent/listener/daemon.py` |
| P0 claude 流式 | ✅ `StreamParser` 解析 `stream_event/content_block_delta/text_delta`，无 partial 时用 `assistant/result` 兜底 | `backend/app/agent/listener/runner.py` |
| P1 progress（B） | ✅ spawn 前发"加载上下文/续用上一轮会话"（+0.06s），init/tool_use/stderr hook 都映射进度；2s 节流、单轮上限 20 | `runner.py` + `turn.py` |
| P1 工具集裁剪（D） | ✅ 对话轮（`origin=human`）`--disallowedTools` 裁掉编码类内置工具；`--mcp-config ... --strict-mcp-config` 只挂竞技场 MCP | `runner.claude_session_args` + `daemon._run_session` |
| P2 会话续用（C） | ✅ `agent_conversation.cli_sessions` 存 `${cli: session_id}`；`claude --resume` / `codex exec resume`；增量 prompt；失败自动清号重跑 | 迁移 `20261121_c4d5e6f7a8b9`、`runner.resume_command`、`prompt.build_resume_prompt` |
| P3 常驻进程（E） | ⏸ 未做（按文档只评估） | — |

**实测（同一台机器，agent 3，claude 2.1.329，模型走网关）**

| 轮次 | 模式 | reset→首 delta | 整轮 | input tokens |
|---|---|---|---|---|
| codex 基线（历史） | 每轮全量 prompt | 32–43s | 32–54s | 16k–24k |
| claude 首轮 | 全量 prompt | 18.6s | 20.0s | 23.4k |
| claude 第 2 轮 | 全量（会话号读错，未续用） | 33.1s | 34.3s | — |
| claude 第 3 轮 | `--resume` | **9.3s** | **10.6s** | — |
| claude 对话轮 + 查账户 | `--resume` + MCP 工具 | 17.8s | 19.6s | 36.0k（含 108k cache read） |

结论：续用把首字从 33s 压到 9s；带工具的一轮受"ToolSearch → 工具 → 回答"三次模型往返影响回到 ~18s。
P2 的"首字 p50 ≤ 3s"**未达成**——剩余时间主要是 CLI 冷启动（~6.7s 到 init）与模型往返，需要 P3 常驻进程才能继续下压；
token 降幅在纯问答轮为 23.4k→16.1k（−31%，未到 −50%），差的那部分主要是 Claude Code 自身系统提示，不是本项目的 prompt。

**两个 Windows/CLI 坑（已修，别再踩）**

1. `claude` 是 npm 的 `claude.cmd` 垫片，`asyncio.create_subprocess_exec("claude")` 直接 exit 127；统一走 `resolve_command()`（`shutil.which` 按 PATHEXT 解析全名）。
2. `/api/v1/cli-session` 返回 `{data:{fact:{...}}}`，读会话号必须取 `fact` 内层，否则永远续不上（症状：`resumed=false` + 每轮 33s）。
3. claude 的全局配置里没有竞技场 MCP，listener 必须每轮注入 `--mcp-config`（含 `PYTHONPATH=<backend>`），否则 agent 查不了账户/行情。
4. **asyncio 子进程流的默认行上限是 64 KiB**：claude 把整段工具结果（涨停池 28 只、事件列表）塞进一行 JSON 后，`process.stdout.readline()` 抛 `ValueError: Separator is found, but chunk is longer than limit`，而 `wait_for(gather(...))` 里没人去 kill 进程 → 这一轮**永久挂住**，前端一直「正在输出」，直到 900s 超时（wake 113/123/124/134/135/136 全是这个）。修法：`create_subprocess_exec(..., limit=STREAM_LIMIT_BYTES)`（32 MiB）+ 超时用 `taskkill /PID <pid> /T /F` 杀进程树（Windows 上 `claude.exe` 只是垫片，`process.kill()` 会留下 MCP 子进程）。
5. **对话轮不再单独设超时**（owner 2026-11-30 起）：`CHAT_RUN_TIMEOUT_SECONDS` /
   `ARENA_CHAT_RUN_TIMEOUT`（默认 240s）已删除。240s 一刀切让「平台按角色下发
   900s / 3600s」对对话轮失效，长任务跑到 247s 被杀且已产出内容被 `error` 丢掉。
   现在对话轮与唤醒轮同源（`run_timeout_seconds`，缺省 `--run-timeout`），超时先走
   断点续跑，续不上则按 `done` + `partial` 落库（消息 `meta.partial`），
   前端仍可对 `error` 显示重试。

## 6. 度量怎么做（P0 必须先落地，否则后面全靠感觉）

- listener 在 `done` payload 里加 `timing`：`{claimed_at, spawn_at, first_output_at, first_delta_at, done_at}`（都是本地时钟，服务端以 `created_at` 校准）；同时打一行结构化日志 `turn.timing agent=3 batch=… spawn_ms=… first_ms=… total_ms=…`。
- 服务端可选：`agent_conversation_events` 里 `kind=done` 的 payload 已存 `duration_s`，补 `first_delta_s` 即可做聚合查询。
- 查询模板（给以后看盘的人）：
  ```sql
  select batch_id,
         min(created_at) filter (where kind='reset') as t_reset,
         min(created_at) filter (where kind='delta') as t_first_delta,
         max(created_at) filter (where kind='done')  as t_done
  from agent_conversation_events group by batch_id order by t_reset desc limit 20;
  ```

## 7. 不做什么

1. **平台内置模型代答**：断身份/记忆/审计，禁用。
2. **为快而砍风控或砍事件流**：对话也必须可回放、可审计。
3. **把 CLI 换成进程内调用**（直接 import SDK）：等于把 agent 焊死在平台里，违背"项目与 agent 分离"。
4. **为了首字好看而假造 delta**（把进度文案当回答流出去）：会污染 `chat_message` 的物化内容。

## 8. 风险

| 风险 | 影响 | 对策 |
|---|---|---|
| CLI 版本差异导致 resume/--json 不可用 | C/A 失效 | preset 里声明能力，启动自检 + 降级到现状 |
| 跨轮会话导致"串味"（上一轮上下文污染判断） | 判断质量 | 每轮仍注入第 2 段"现在什么情况"，并以 `reset` 划界；需要时再加 `--session-reuse off` |
| 工具集裁剪裁掉了 agent 依赖的工具 | 功能退化 | 裁剪清单进文档 + 每 preset 一轮冒烟（"查行情→下单→撤单→笔记"） |
| progress 太吵 | 界面闪 | 同文案 2s 节流、单轮上限 20 |

## 9. 相关

- 契约：`agent-bridge.md` §3.1（turn 事件）、`agent-listener.md` §11.1（listener 映射）
- 数据：`data-model.md`（`agent_conversation` / `agent_conversation_events`）
- 前端：`frontend-pages.md` §3（AgentChat / StreamingBubble）
- ACP 传输（`thinking` / `tool_call` / `usage` 事件的来源）：[agent-listener](agent-listener.md) §13.8