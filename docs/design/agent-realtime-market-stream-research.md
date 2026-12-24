---
title: Agent 实时行情流与「看着盘」能力调研（OpenAI Skydive 对照）
aliases: [agent-realtime-market-stream, 实时行情流调研, Skydive 对照, 盯盘行情流, market stream research]
status: draft
updated: 2026-12-25
tags: [doc/design, domain/agent, domain/marketdata, doc/realtime, doc/wake]
code_anchor: [backend/app/agent/listener/client.py, backend/app/agent/listener/prompt.py, backend/app/agent/api/mcp_server.py, backend/app/agent/domain/watch.py, backend/app/agent/application/watch_evaluator.py, backend/app/marketdata/infrastructure/tencent.py, backend/app/marketdata/application/collect_snapshot.py, backend/app/marketdata/infrastructure/models.py, backend/app/marketdata/application/get_quote.py, backend/app/shared/events/api/routes.py, backend/app/main.py, backend/app/core/config.py, frontend/src/components/charts/MinuteChart.tsx, docs/collection-schedule.md, docs/design/wake-quote-stream.md]
---

# Agent 实时行情流与「看着盘」能力调研（OpenAI Skydive 对照）

> 任务：对应 owner 2026-12-24 的问题——「调研 OpenAI Skydive 的工程能力，agent 能否通过实时语音/实时画面流实时操作；我们的 agent 能不能像人一样看分时走势，而不是调 MCP 接口返回；或者后端 3s 调一次分时、把买卖五档合并成一个数据流接口，支持主动订阅，让 agent 用这个流盯盘分析，模拟人看分时图做高抛低吸。」
>
> **只做调研与设计，不改业务代码、不写迁移、不新增依赖、不动真实数据/配置/服务、不部署。**
> **实现状态追记（2026-12-24）**：§4.10 的硬前置「日分区 + 保留期」已由 M1a 落地（`quote_tick`/`quote_book` 按 `ts` 上海自然日 RANGE 分区 + 默认关闭的 5 交易日 `DROP TABLE` 分区清理；迁移 `20261310_quote_partitions`，详见 `docs/data-model.md` §quote_tick、`docs/collection-schedule.md`）。M1 的 3s `quote-stream` + 进程内 ring 已在分支 `BBcactus/m1b-collector-629`（PR #456）实现并**默认关闭**；M2 唤醒摘要 + 按需只读 `stream_read` 已由 item 630 实现并合入（见 §6.2.2）；M3 订阅租约/纯函数信号/watch 流指标扩展已由 item 631 实现（见 §6.2.3）；M3 之后的 SSE/前端与按需 `market.stream_signal` 事件仍未实施。
> 基线：`origin/develop` @ `474f13c0`（2026-12-24）。术语沿用[术语表](../glossary.md)、[架构](../architecture.md)、[采集调度表](../collection-schedule.md)、[时间语义](../time-semantics.md)。本文与 [wake-quote-stream](wake-quote-stream.md) 是**续作关系**：沿用它对 SSE 复用、3s 敞口子集、分区前置的结论；新增五档合并、订阅语义、派生信号、与视觉路线的对比，并修正其中「必须推给 listener 本地 ring」这一条（理由见 §4.4）。

## 0. 结论先行

1. **OpenAI Skydive 确实存在，但公开一手资料只到产品与官方博客声明层**：2026-12-14 发布（macOS，12-18 Windows），OpenAI 官方定位是 ChatGPT 桌面端的实时 computer-use 界面——把实时桌面视频流和实时语音 token 流直接送进 GPT-6 系列模型，模型在连续会话里边看边点、可被打断、用户随时接管。官方**没有**公开协议、帧率、毫秒延迟、视觉 tokenizer、动作词表或 API/SDK。网上流传的 WebRTC/H.264、200ms 微回合、帧代数等是第三方静态分析或推断，本文单独标注，不能当规格用（§1）。
2. **Arena 的 agent 不能直接消费「实时语音/实时画面流」**。盘点代码后确认：三条 CLI/ACP 运行时都是**文本输入**（headless 文本 prompt / ACP 只发 text block），聊天附件只把文件名/大小/mime 写进事件 payload，listener 不下载、不渲染附件；平台内无语音、无音频、无视频、无服务端截图渲染、无 WebSocket 行情推送；前端 `MinuteChart` 是浏览器端 React/SVG 画图。所谓「视觉读图」在当前平台不是可用能力，只是「agent 本机工具若支持读本地图片」这一未验证假设（§2.1、§3.3）。
3. **推荐路线 B：服务端 3 秒数值行情流**——把腾讯批量响应的**现价 tick 与五档盘口合并成单一行情帧**（同一份 `qt.gtimg.cn` 响应本来就同时带两者），只对「有敞口/被订阅」的 ≤50 只子集 3s 采集（其余关注面保持 30s），服务端维护短窗口 ring + 派生特征，**用 0 token 的服务端规则把 3s 流聚合为异动信号**；agent 侧只通过两种方式消费：① 被唤醒时 prompt 动态段里带一段 ≤ 数百字的「盯盘摘要/轨迹」；② 主动调 `stream_read` 看窗口明细。路线 C（再叠加按需截一张分时图）只作为 P3 可选补充；**不做 A 的连续画面流**（§3、§4）。
4. **最关键的一条：推送 ≠ 唤醒，流 ≠ 每 tick 调模型。** 当前 CLI/ACP 是轮次制，模型在跑一轮时不会异步消费 SSE 帧；把 3s 帧塞进模型既做不到也无意义。所以「流」的核心价值是**服务端在 agent 睡觉时用 0 token 持续记录与求特征**，醒来时给它一段「刚才发生了什么」，并在异常时用现有 `PublishEvent → 订阅/预算/静默/合并` 机制叫醒它。3s 一拍 × 4 小时 = 4800 帧/日，若每帧都叫醒模型 ≈ 1.2 亿 token/日，绝不可行；本方案把唤醒次数仍锁在现有 `max_wakes_per_day` 与事件冷却里（§4.7）。
5. **「模拟人看分时图高抛低吸」的边界**：能做到**分钟级、事件驱动的盯盘**（异动发现 → 醒来判断 → 调工具确认 → 下单走风控/撮合），不能做到人的秒级盘感与打板抢筹。端到端「行情产生 → 信号 → 唤醒 → 模型首轮 → 下单 → 撮合」现实是**十秒到两分钟量级**（其中模型启动与轮次占大头），且受 T+1、只有 5 档快照无逐笔、免费源 3s 更新、模型轮次地板 ~2.6 万 token 等约束（§5）。分时图上的趋势、急拉跳水、均价线偏离、量能、封单、五档失衡都能数值化；但「形态直觉」无法完整数值化，用视觉模型补也要按次付费、且不可回测不可审计。
6. **硬前置（M1a 已于 2026-12-24 落地）**：`quote_tick` / `quote_book` 原先**没有按日分区、没有保留期清理**（`docs/collection-schedule.md` §盘中行情快照采集、`docs/roadmap.md` §三 #2）。3s 子集把写入从 30s 提频 10 倍，**分区与保留期必须先落地**，否则不上线——现已按 M1a 落地：按 `ts` 上海自然日 RANGE 分区（不新增 `trade_date` 列，保留现有主键与 `ON CONFLICT DO NOTHING`）+ 默认关闭的 5 交易日期限 `DROP TABLE` 分区清理（`docs/data-model.md` §quote_tick）。多进程/多实例部署前进程内 ring 不成立，需要 Redis/DB 回退；当前单进程 `DataScheduler` 是前提。
7. **MVP 不只是「再加一个 3s 采集」**：真正的验收点是「同等异动下，唤醒时带摘要的 agent 比只带 30s 快照时**少调工具、少误判、不增加唤醒洪水**」。分期 M0 探针 → M1 采集/ring/分区 → M2 摘要/按需读 → M3 信号/订阅/预警 →（可选）M4 按需看图，详见 §6。

## 1. 核实「OpenAI Skydive」

### 1.1 一手来源能确认到什么程度

核实日期 2026-12-24。主要一手来源为 OpenAI 官方发布页 <https://openai.com/index/meet-skydive/>（官方口径，2026-12-14）。检索到的 OpenAI 系统卡附录 `https://deploymentsafety.openai.com/gpt-6-1-terra/skydive` 在本次工作区网络下 TLS 握手失败，**未读到原文**；因此系统卡中的红队细节不列为已核实。

| 项 | 官方披露（原文/口径） | 证据级 |
|---|---|---|
| 是什么 | "Skydive is a new interface for your computer that turns words into actions"：ChatGPT 桌面端的实时 computer-use 界面，语音或打字下达任务，模型实时看屏并点击、输入、导航 | 官方 |
| 可用性 | 2026-12-14 macOS 上线；12-18 扩展到 Windows；Pro / Business 档；macOS 首发地区有限制（EEA/UK/CH 外） | 官方 |
| 基座 | GPT-6 模型家族；页面把能力归因到 GPT-6 系列，并与 `GPT-6.1 Terra` 对比（区分 Default/Fastest 档） | 官方 |
| 流式输入 | "sends a live video feed of the entire desktop so the model can see the screen continuously"；"your voice goes straight into the model as a stream of audio tokens"；不再是一轮截图→发送→再截图 | 官方 |
| 推理栈 | "optimized our inference stack to stream real-time audio and images to the model as fast as possible" | 官方 |
| 交互 | 可随时打断、语音/文字同一会话切换；用户操作永远优先，移动鼠标即接管；屏幕可叠加标注/停止按钮，连按两次 Esc 停止 | 官方 |
| 性能口径 | 比现有 computer use "over 10× faster"；同模型响应时间 Default 17×、Fastest 26×；OSWorld 2.1 准确率相近，任务耗时约 11 分钟 → 约 2 分钟（>5×，人类中位约 1.6 小时） | 官方（相对值，非 SLA） |
| 安全 | 实时 safeguard 在动作前拦截不安全动作；发消息、永久删除等敏感动作暂停几秒请求确认 | 官方 |
| 隐私/留存 | 实时音视频 "never stored or retained"；安全触发时可保留 prompt、口述转写、屏幕文本摘要与动作日志 | 官方 |
| 成本 | 消耗 ChatGPT/Codex 额度；Pro 500：Default 25 小时/周、Fastest 2.7 小时/周；Pro 100 5h/周、Pro 200 10h/周、Business Premium 5h/周 | 官方（数值） |
| 限制 | 仍要等 app/网页响应；部分 app 限制操作速度；不是跳过 GUI 的底层接口 | 官方 |

官方**没有披露**：传输协议、视频/音频编码、帧率、端到端毫秒延迟、视觉 token 化方式、动作空间/词表、工具 schema、上下文窗口策略、是否存在公开 API/SDK、模型侧是否为端到端音视频模型（还是级联 ASR/视觉编码器）。这些只能标注为未知。

### 1.2 第三方拆解（非官方，仅作参考，未独立核实）

社区文章（如 codebridge-ai 的客户端拆解、folkbench/pitchwall 的架构分析）基于 macOS 客户端静态分析或工程推断，给出了一套看似完整的参数：WebRTC + H.264（IPPP、无 B 帧）、H.264 SEI 带采集时间戳、多屏拼帧与帧代数围栏、AX 树 diff 与纯视觉的混合比例未知；媒体口径约 170ms 反应 / 300 次点击每分钟；推测按 1080p×~1000 视觉 token/帧×10fps 会是 60 万 token/分钟，实际必须靠静止帧剪枝（脏区）压下来；按 200ms 上限倒推解码只余约 50ms，串行输出 ≤10 token，所以需要紧凑动作原语/受限解码；失败模式包括微回合边界错过语音修正、切屏后坐标陈旧、KV 增长与时钟漂移、长静默后的离线偏差。

**这些不能作为 Arena 的设计依据**：来源非官方、部分是作者推断、未经实测；本文只借用两条**定性启发**：① 连续观测必须配合稀疏采样/剪枝，否则成本爆炸；② 安全与动作必须内联前置，不能靠事后审计。具体数字一律不引用到设计中。

### 1.3 与 Arena 的本质差异（为什么不能照搬）

| 维度 | Skydive | Arena |
|---|---|---|
| 模型接入 | OpenAI 自家模型 + 实时多模态推理栈，音视频 token 直接进模型 | 外部 CLI/ACP（Claude Code / Codex / DSH 等），平台只发**文本 prompt**，模型由外部 CLI 托管；owner 已否决服务端直连模型（见 [wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md) §0.6） |
| 输入通道 | 实时桌面视频 + 音频流 + 文本 + 本地鼠标键盘 | 文本事件/prompt + MCP 工具返回的 JSON 文本 |
| 执行器 | 本机原生坐标注入、本地抢占、OS 级安全探针 | 交易后端队列 → matcher（3s）→ 风控/mandate/熔断；不操作 GUI |
| 会话模型 | 全双工、连续共享时间线、可打断 | 轮次制：唤醒 → 读 prompt →（若干 tool call）→ 结束；`wake_done`；预算/静默/合并 |
| 成本模型 | 按小时计额的实时推理（Fastest 档约 9.26× 价差） | 按次唤醒，固定地板 ~2.6 万 token/轮（[wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md)） |
| 安全 | 动作前实时探针 + 人工确认摩擦 + 硬件抢占 | mandate 越权拒单、日亏损熔断、kill_switch、风控四闸门；没有 GUI 抢占，但有事件取消/预算闸 |

**能借鉴的**：连续上下文（模型看到一段时间窗而非只看到「现在」）、把连续观测交给确定性系统做稀疏化、动作前内联校验、成本分层与降级。**不能照搬的**：全双工音视频传输、微回合实时推理、纯视觉读屏、把 LLM 放进每 tick 闭环。Arena 的恰当类比是：**Skydive 的「连续桌面视频流」↔ 本设计的「连续行情数值流」；Skydive 的本地动作执行器 ↔ Arena 的撮合/风控；Skydive 的实时安全探针 ↔ Arena 的风控闸门 + 服务端信号阈值。** 两者的「实时性」量级差一个数量级（Skydive 目标百毫秒级，Arena 模型轮次本身就是秒到几十秒）。

## 2. Arena 现有能力盘点（基于 `origin/develop` 代码与文档）

### 2.1 Agent 运行时与输入形态：文本为主，且只有文本

| 事实 | 位置 | 对「看画面/听语音」的含义 |
|---|---|---|
| 三条 CLI 路径都是 headless 文本：`claude -p --output-format stream-json`、`codex exec --json -`、`dsh -p` | `backend/app/agent/listener/runner.py:89-124` | 输入是命令行文本/ stdin，不是媒体流 |
| ACP 路径 `session/prompt` 只发 `[{"type":"text","text":...}]`；系统 prompt 也只发 text block | `backend/app/agent/listener/acp/native_runtime.py:1305`、`backend/app/agent/listener/acp/transport.py:2574`、`:170` | 没有 image/audio content block，也没有流式媒体输入 |
| 聊天附件只把 `{name, kind, size_bytes, mime}` 写进事件 payload；prompt 渲染层没有附件代码 | `backend/app/agent/application/chat.py:87`、`backend/app/agent/application/attachments.py:86`、`backend/app/agent/listener/prompt.py` | agent 收不到图片/文件本体，也拿不到可读 URL |
| listener 收到的事件流：`stream_wakes` 直接丢弃 `event:` 行，只 `yield` 所有 `data:` JSON；不带 `Last-Event-ID`；断线由调用方退避重连 | `backend/app/agent/listener/client.py:898-927` | 若在现有 SSE 上新增非 wake 事件，必须先改造客户端区分事件名与缺口 |
| 唤醒上下文里已有的行情信息只有 `quote_snapshot`（文本） | `prompt.py:599/651`、`_quote_snapshot_lines` `:2546`、`_market_stream_text` `:2664` | 已有一块「本轮行情流（增量）」的文本段落（上限 `QUOTE_SNAPSHOT_MAX_CHARS=1024`），可自然扩展为摘要载体 |
| 平台内无语音/音频/视频链路；全库只有 3 个 `StreamingResponse` 端点（事件 SSE、人看的聊天 SSE、审计导出），无 WebSocket 业务端点，无媒体处理 | `backend/app/shared/events/api/routes.py:609`、`backend/app/agent/api/routes.py:1479`、`backend/app/system/api/admin_audit_routes.py:327` | 没有麦克风采集、ASR/TTS、音视频编解码或推流可复用 |

**结论**：agent 能否直接消费「实时语音/画面流」——**不能**，这不是配置问题而是架构与运行时事实。模型可能本身是多模态的，但平台没有把图像/音频送进 CLI/ACP 的通道，也没有把行情图渲染成图像再交付的链路。「视觉读图」若要发生，必须同时补：服务端渲染（或截图服务）、图像交付通道（本地路径/附件/URL）、运行时支持读图（Claude Code 的本地 Read 可能能读本机图片，但 headless 权限、Codex/DSH 是否支持、ACP 是否透传 image block 均**未实测**）。这最多是未来可选补充，不是现状能力。

### 2.2 唤醒、Listener、事件与预算

- **唤醒主链**：`POST /api/v1/wakes/claim`（`backend/app/shared/events/api/routes.py:735`）由 listener 主动认领；认领时由组合根算好 `quote_snapshot`，经 `freeze_prompt_claim(session, item, quote_snapshot=...)`（`:920`）落进 prompt；`analysis/application/wake_snapshot.py:236` 只在非空时带。SSE `GET /agent/events/stream`（`:518`）只推 `event: wake` 提示有新项，**只通知不认领**（wake 88 事故的硬口径，认领必须留给 claim）。
- **事件/订阅**：`PublishEvent` 是唯一入队唤醒的路径；订阅可写 `where`（等值/in/gte/regex/contains）、`priority`、`budget`（`max_wakes_per_day` 默认 100、`max_tokens_per_day` 默认一亿、`quiet_hours`、`coalesce_ms`、`max_severity`、按类型冷却）；P0 不被静默；`budget.market_feed` 可配 `market.minute` P2 模块快照（`docs/event-catalog.md`）。
- **周期任务**（`backend/app/main.py`）：`watch-evaluate` 30s（`:606`，`watch_evaluator.py:100`，每 30s 批量拉行情、0 token、命中发 `market.watch_hit`）；`proactive-glance` 60s 一拍、最小间隔 30 分钟、日上限 3（`proactive_glance.py:60-62`、`main.py:630`）；`quote-snapshot` 30s（`main.py:1040`）；`screen-live` 180s（`main.py:947/967`）；`market-minute` 10s 一拍检查时段（`main.py:1058`）。
- **成本地板**：`docs/design/wake-cost-and-dynamic-prompt.md` 实测一次唤醒的固定地板约 **2.6 万 token**（system prompt 中位 25,848–27,425），成本杠杆在「一轮里模型被调用几次」；现状一轮中位 61–111 秒、约 9–16 次工具调用；轻唤醒（lite 轮）目标是 1 次调用、0 工具、无会话，但代码里目前只看到 `prompt.py:334` 的 `lite` 模板占位，不能当成已全量上线。
- **术语现状**：prompt 里已有 `## 本轮行情流（增量）`（`MARKET_STREAM_TITLE`），当前只装 `quote_snapshot`。本设计不新造同义段名，摘要直接扩进这一段（或相邻动态段），不污染静态前缀缓存。

### 2.3 行情工具与实时性

| 能力 | 入口 | 数据与时点 | 实时性/限制 |
|---|---|---|---|
| 批量现价 | MCP `quote_get`（`mcp_server.py:1283`）→ `GET /api/v1/market/quotes`；`GetQuotes`（`get_quote.py:61`） | 东财批量；单次最多 50 只（`MAX_BATCH_QUOTES` `:30`）；返回 `Quote`（价格/涨跌幅/量额/开高低/昨收/涨跌停等） | 请求-响应，每次现拉；无订阅、无推送 |
| 五档 | MCP `depth_get`（`mcp_server.py:1368`）；`GetDepth`（`get_quote.py:109`）；腾讯 `get_depth`/`get_depths`（`tencent.py:90/103`） | 腾讯 `qt.gtimg.cn` 批量，单请求 ≤50 只；同一响应**本就带现价与五档**；单只 1s 缓存防抖；批量不缓存 | 请求-响应；只有 5 档，无逐笔 |
| 分时 | MCP `minute_get`（`mcp_server.py:1473`）；`GetMinuteBars`（`get_minute.py:43`） | 个股当日 1 分钟线实时按需拉东财（≤241 根，太大有截断风险）；历史 5 分钟线走 `kline_minute` 盘后采集；指数 5 分钟约 21 日 | 请求-响应，非流；无 3s 级分时 |
| 涨速 | MCP `speed_get`（`mcp_server.py:1535`） | 由 1 分钟线本地算 30–600s 窗口涨速，不落库 | 分钟级粒度，不是 3s |
| 观察池/条件 | MCP `watch_create`/`watch_cancel`（`mcp_server.py:2654`）；`agent/domain/watch.py:86` | 个股指标仅 `price/change_pct/limit_up/limit_down/volume_ratio`；事件条件 `first_seal/re_seal/broken_board/seal_ratio_drop` | 30s 评估一次；无涨速/盘口失衡指标 |
| 订阅 | MCP `subscribe_update`（`mcp_server.py:3113`） | 事件订阅 + 预算 + `market_feed` | 管的是唤醒，不是行情流；推送面是事件不是 tick |

**缺口**：没有任何一处持续保存 3s 级现价+五档；agent 睡着时发生的过程只能事后用 1 分钟线/30s 快照拼，拼不出 3s 级急拉、封单撤回、五档瞬间失衡；也没有「合并现价+五档的单一行情帧」接口。现有 `quote_tick`/`quote_book` 每 30s 才落一拍。

### 2.4 采集、存储与上游约束

| 事实 | 依据 | 对新设计的约束 |
|---|---|---|
| `quote-snapshot` 默认 30s，范围 = 持仓 ∪ 在途委托(`submitted`/`partial`) ∪ 观察池 ∪ `SNAPSHOT_SYMBOLS` ∪ 强势股池；tick ≤200、五档 ≤50；行情 `as_of` 超 300s 记 `quote_stale` 不落库，超限记 `snapshot:dropped:N` | `docs/collection-schedule.md` §盘中行情快照采集；`collect_snapshot.py:88`；`config.py:323` | 3s 只能对更小的「有敞口/订阅」子集；复用同一范围优先级与 gap 口径 |
| 腾讯 `qt.gtimg.cn` 批量：`get_quotes` 与 `get_depths` 各自按 50 只分块，**同一端点、同一响应同时含现价与五档**；`parse_quote` 解析 parts[3]价、[4]昨收、[5]开、[30]时间戳、[32]涨跌幅%、[33]高、[34]低、[37]额(万)、[6]量（手；688 按股），`parse_depth` 解析 parts[9..] 五档量×100、时间戳同为秒级 | `backend/app/marketdata/infrastructure/tencent.py:103-140, 413-438, 450-559` | 合并流可在**一次 HTTP** 内同时拿到 tick+五档；50 只 = 1 请求/拍 |
| 落库 `quote_tick`（PK `(code, ts)`，列 price/change_pct/volume/amount/etl_error/ingested_at）与 `quote_book`（PK `(code, ts)`，20 个档位列）；写入 `ON CONFLICT DO NOTHING`；**已由 M1a（2026-12-24）按 `ts` 上海自然日 RANGE 分区，保留期清理默认关闭（`QUOTE_DETAIL_RETENTION_ENABLED=false`）**；`docs/roadmap.md` §三 #2 缺口已关闭 | `backend/app/marketdata/infrastructure/models.py:177-228`；`docs/collection-schedule.md:236` | 分区/保留期已就位；现有表不存开高低/昨收/均价，但均价可由 `amount/volume` 推、高低可由 tick 序列推，**MVP 可不加列** |
| 单进程 `DataScheduler`；旧链路 3 秒全量采集与 `collector_lease` 单实例锁未迁移；collector 进程内还有全局 3 秒节流 `_LAST_REQUEST_AT` | `docs/collection-schedule.md:234, 319` | 进程内 ring 成立的前提是单进程；3s 任务必须与现有采集共享节流/令牌桶，不能各自打上游 |
| 全市场 3s 在东财 `ulist` 上不成立：56 批 × 100 只实测 2.8s 一拍；`sector-flow-live` 2 分钟；`screen-live` 180s | `docs/collection-schedule.md`；[live-market-screen](live-market-screen.md) §4.2 | 明确排除「3s 全市场」；全市场仍走分钟级扫描/资金流 |

### 2.5 前端与图表

- 前端全部用 React Query 轮询：`useQuote` 5s、`useDepth` 5s、部分列表 3s、其余 10–60s（`frontend/src/lib/queries.ts:78, 220, 234, 462, 477, 573`）；无 WebSocket。
- 分时图组件 `frontend/src/components/charts/MinuteChart.tsx:91` 是纯 SVG（241 个 1 分钟槽位、昨收/均价线/成交量），在浏览器里画；**服务端没有渲染图片/截图的进程或依赖**。前端画得好不代表 agent 看得到。

### 2.6 盘点结论

1. **输入侧**：agent 只有文本 prompt + 工具返回 JSON；不能直接吃语音/画面流，多模态输入不可用。
2. **数据侧**：3s 数值行情在腾讯批量源上**工程可行**（同一响应 tick+五档），但只能覆盖小范围（≤50 只，硬顶 100 只分两批）；全市场 3s 不可行。
3. **机制侧**：可复用的有 event/订阅/预算/静默/合并、`quote_snapshot` 认领注入、`market_stream` prompt 段、`watch_evaluate` 30s 评估、`quote_tick`/`quote_book` 两表（日分区/保留期已由 M1a 落地）、腾讯适配器；缺的是 3s 调度、ring、摘要、派生信号、订阅租约。
4. **约束侧**：唤醒地板 ~2.6 万 token、单进程、无分区、上游限流、T+1/无 L2 逐笔。这些决定了「流」必须是**服务端稀疏化 + 事件驱动**，而不是把原始帧灌给模型。

## 3. 三条路线对比

### 3.1 路线定义

- **A 视觉路线**：服务端把分时图/盘口图渲染成图片（或视频帧/截图），通过图像输入或本地文件给 agent 看；agent 像人一样「看图」判断形态。
- **B 数值流路线**：后端 3s 采合并的 tick+五档帧，服务端短窗口缓冲与特征计算，agent 通过唤醒摘要、`stream_read` 或（可选）流式事件消费；不产出图像。
- **C 混合路线**：B 为主（精确价位/盘口/回测证据），A 只在按需时截取单张图（例如被异动唤醒后「看一眼形态」），不做连续视觉流。

### 3.2 对比表

| 维度 | A 视觉（连续/看图） | B 数值流 | C 混合（B + 按需单图） |
|---|---|---|---|
| 价位/盘口精度 | 差：模型从像素读数易错、五档小字难稳定识别；不精确 | 高：价格、涨跌幅、量额、五档、均价线都是原始数字 | 高（以 B 为准） |
| 形态直觉 | 最强（前提是模型真能看清且稳定） | 中：趋势/斜率/急拉/VWAP 偏离/量能/封单/失衡可算；W 底/头肩/趋势线需模型从数字自行推断 | 强（按需补一张图） |
| 当前平台可行性 | **不可行**：无图像输入通道、无渲染服务；CLI/ACP 文本；headless 读图未验证 | **可行**：腾讯批量支持，增量工作量集中在采集/ring/摘要 | 需先做 B，再补渲染+交付，工程最多 |
| 实时性 | 连续视频需 1–10fps；3s 一张图也慢于行情且贵 | 3s 帧；信号服务端 <1s 计算 | 同 B；图只按次生成 |
| Token/成本 | 每图 ~1–2k tokens；4800 图/只/日不可承受（且生成/传输更贵） | 摘要 300–800 字/次唤醒（约 200–500 token，占 2.6 万地板 1–2%）；服务端特征 0 token | B + 少量单图（每次 ~1–2k token） |
| 可回测/可审计 | 差：图像不可 diff、模型描述不可重现 | 好：tick/book 原始序列可重放、公式确定、阈值可回测 | 好（图像只作辅助、不进核心判定） |
| 模型要求 | 强视觉模型 + 稳定读图，且每轮都调用 | 普通文本模型即可 | 文本模型为主，视觉可选 |
| 主要风险 | 幻觉形态、读错数字、成本爆炸、平台改造大 | 阈值过拟合、信号误报、唤醒洪水、上游限流 | B 的风险 + 渲染/图片交付的复杂度 |

### 3.3 分路线判断

**A（连续画面流）否决**：不是「好不好」，是当前架构根本不具备——没有图像通道（`native_runtime.py:1305` 只发 text block）、没有服务端渲染（前端是客户端 SVG）、没有媒体传输与推理栈；即使补上，每 3s 一张图的成本与不可回测性也不适合交易决策。**纯视觉读分时图是低精度、高成本、不可审计的路线。**

**B 推荐为主线**：A 股分时图上 80% 的有效信息（价格相对昨收/均价线、涨跌斜率、窗口高低点、量能突变、封单变化、五档失衡）都可直接数值化；现有系统已有其载体（`quote_snapshot` + `market_stream` 段）和治理机制（订阅/预算/静默/事件目录）。工程增量可控，且所有结论可回放。

**C 只作 P3 可选**：如果未来验证出「按需看图」对形态判断有稳定增量（且 CLI 读图实测可行），可在 B 之上加一个**按需单张渲染**（仅在 agent 主动请求或被唤醒时生成，不做连续流、不自动进入 prompt）。它不改变主线判定。

## 4. 路线 B 的工程设计

### 4.1 数据采样与上游

| 决策 | 取值 | 理由 |
|---|---|---|
| 频率 | **3 秒一拍**（与 matcher 3s 同拍） | 腾讯快照更新本身就是秒级；现有系统最细实时链路就是撮合 3s；1s/500ms 只增加上游压力，得不到更可靠的新信息（需 M0 实测确认更新节奏） |
| 范围 | **流范围 = 有敞口子集 ∪ 活跃流订阅**：持仓 ∪ 在途委托 ∪ 正在被 3s 信号评估/订阅的观察票；默认上限 **50 只**（腾讯单请求 50 只），硬顶 100 只（两批） | 只有自己有敞口的票需要秒级；全市场 3s 在数据源上不成立（§2.4） |
| 其余关注面 | 保持现有 30s `quote-snapshot`（200 tick / 50 五档） | 不破坏现有采集预算与存量职责 |
| 上游 | 腾讯 `qt.gtimg.cn` 批量：**一次请求同时拿现价 + 五档**；不新增数据源、不走东财 3s | `tencent.py:103` 已确认同响应带五档；当前 tick 与 book 是两次取数，流任务应合并成一次（新增一个「批量取现价+五档」适配器方法，或在 marketdata 层合并解析），每拍 ≤50 只 = 1 请求/3s ≈ 0.33 req/s |
| 与现有任务共存 | 与 `quote-snapshot`、`watch-evaluate`、`sector-flow-live` 共享 host 令牌桶/全局 3s 节流；流任务优先级高于 30s 快照，低峰可跳过 | 避免 3s 任务把上游打爆；M0 需实测节流耦合 |
| 时段 | 仅连续竞价 09:30–11:30 / 13:00–14:57（含交易日历闸）；14:57 后停；集合竞价不纳入 MVP | 与 `is_continuous_trading` 同口径（`shared/kernel/time.py:140`） |
| 触发条件 | 至少有一个活跃订阅/敞口才跑；无订阅时回落到现有 30s 采集，不空转 | 节省上游与写库 |
| 字段 | Tick：`code/price/change_pct/volume/amount/avg_price(amount÷volume)/open/high/low/prev_close/limit_up/limit_down/as_of`；Book：`bids[5]{price,vol}`、`asks[5]{price,vol}`、`spread_bps`、`imbalance`、`seal_vol`（涨停时 bid1 量）；帧级：`seq/trade_date/ts/source` | 与 `Quote`/`Depth` 领域模型一致；`avg_price` 为分时均价线；tencent 原始单位换算沿用 `parse_quote`/`parse_depth`（注意 688 量单位差异） |

**关于「分时」**：这里的 3s 流是**逐拍快照**，不是东财 1 分钟接口；1 分钟分时线由 tick 流在服务端聚合（或继续用 `minute_get` 按需拉）。不要把「3s 调一次分时接口」理解成每 3s 打一次东财一分钟线——那条路既慢又没意义。

### 4.2 单一行情流格式（StreamFrame）

一帧 = 一次 3s 采集拍，tick 与 book 按 `code` 对齐放在同一 JSON 对象里：

```json
{
  "seq": 8421,
  "trade_date": "2026-12-24",
  "ts": "2026-12-24T10:05:03+08:00",
  "source": "tencent",
  "ticks": [
    {"code": "600519", "price": 1680.5, "change_pct": 0.021, "volume": 120000,
     "amount": 201660000, "avg_price": 1680.50, "open": 1660.0, "high": 1685.0,
     "low": 1655.0, "prev_close": 1645.9, "limit_up": 1810.49, "limit_down": 1481.31,
     "as_of": "2026-12-24T10:05:03+08:00"}
  ],
  "books": [
    {"code": "600519", "as_of": "2026-12-24T10:05:03+08:00",
     "bids": [[1680.5, 1200], [1680.4, 800], [1680.3, 500], [1680.2, 300], [1680.1, 900]],
     "asks": [[1680.6, 700], [1680.7, 600], [1680.8, 400], [1680.9, 300], [1681.0, 1100]],
     "spread_bps": 5.9, "imbalance": 0.12, "seal_vol": null}
  ],
  "gaps": []
}
```

- **`seq`**：每交易日从 1 起单调递增（服务端生成，跨重启从 DB 最大拍续号或显式重置+gap）；接收方/摘要靠它判丢拍，**不靠墙钟猜**。
- **双时间戳**：`as_of` 是上游行情时点（秒级，来自腾讯 parts[30]），`ts` 是这一拍服务端采集时刻；逻辑计算用 `as_of`，延迟统计用 `ingested_at/ts`。同一 `as_of` 可能被相邻两拍重复拿到（上游未更新），按 `(code, as_of)` 幂等，不当作两次变化。
- **`gaps`**：本拍缺失/陈旧的代码或原因（`book_missing`、`quote_stale`、`upstream_failed`），缺数据不补 0；断拍由 `seq` 跳号体现。
- **传输压缩**：MVP 不做增量/差量编码（全量 5 档对 ≤50 只足够小：约 0.4KB/只 → 50 只约 20KB/帧，HTTP 层可 gzip）；差量会引入状态与回放 bug，收益不抵复杂度，拒绝。五档全量每帧发，避免「漏一帧后错位」。
- **落库映射**：`ticks` 的 `code/price/change_pct/volume/amount/as_of` 落 `quote_tick`；`books` 五档落 `quote_book`；其余字段（open/high/low/prev_close/avg_price/派生特征）只留在 ring/摘要里（或由序列现算），**MVP 不改现有表结构**（只加分分区）。

### 4.3 主动订阅 / 取消 / 超时

| 语义 | 设计 |
|---|---|
| 默认范围 | 不需要显式订阅：agent 的持仓/在途委托/活跃观察已自动进入流范围（与 30s 快照优先级一致），用于生成唤醒摘要与信号评估 |
| 主动订阅 | MCP `stream_subscribe(codes?, fields=["tick","book"], ttl_seconds=1800)`：把额外关注票（或延长已有票的流覆盖）注册为租约；`codes` 缺省 = 当前敞口集；返回 `{subscription_id, codes, fields, expires_at, seq}`；重复调用幂等并续期 |
| 取消 | MCP `stream_unsubscribe(codes?)`；显式取消、TTL 到期、收盘、agent 删除、数据源开关关闭都会释放 |
| 超时 | 默认 TTL 30 分钟，可续期；硬顶到当日 15:00（最长 4h 交易时段）；到期后不再为其扩展采集面，但历史仍可从 DB 回看 |
| 上限 | 每 agent 订阅 ≤50 只，全平台流范围去重后 ≤100 只（默认 50）；超限返回明确错误而不是静默截断 |
| 时段 | 非交易时段订阅可登记但 `active=false`，返回 `outside_trading`，不排队旧帧；开盘后从新拍开始 |
| 存储 | 单进程内存租约表（与 `DataScheduler` 同进程）；重启丢失可重订；需要持久化时再落一张小表，MVP 不落库 |
| 与事件订阅的区别 | `subscribe_update` 管「什么事件叫醒我」并吃预算；`stream_subscribe` 管「哪些票给我持续采数/算信号」，**不吃唤醒预算**。两者不合并，避免把「推送行情」误当成「唤醒」 |

### 4.4 传输取舍：SSE / WebSocket / 长轮询 / REST+MCP / 唤醒摘要

| 方案 | 判定 | 理由 |
|---|---|---|
| **服务端 ring + 唤醒摘要 + MCP 拉取（`stream_read`）** | ✅ **MVP 主方案** | 模型在轮次中不消费异步推送（CLI/ACP 是请求-响应式一轮）；服务端与 `DataScheduler` 同进程，claim 时直接读 ring 是零查询；不需要新长连接、不改 listener 解析器、不增加每 agent 连接数 |
| SSE 复用 `GET /agent/events/stream` 加 `event: quote` | ⏸ 可选（P2/M3 之后） | 技术上最顺（认证/心跳/重连现成，且 `wake-quote-stream` 已论证优于新端点），但**当前收益低**：推送终点只是 listener 本地缓存，模型要等下一轮才看得到；且 `client.py:898` 会丢弃 `event:` 名，需先改造事件分发与 `Last-Event-ID`。只有出现「listener 需离线积累轨迹」或「前端要消费」的证据再做 |
| WebSocket | ❌ | 单向服务端→客户端用不上双向；listener 无 WS 客户端，认证/重连/心跳要重写；`backend/app/core/http_protocols.py` 虽有 WebSocket 升级处理，但无业务端点 |
| 长轮询 | ❌ | 每 agent 每拍一次 HTTP（N agent × 20 次/分）；与 SSE 相比把连接复用丢掉了，与现有 REST 轮询等价但更复杂 |
| 继续 REST/MCP 按需拉（不建流） | ❌（单用） | 零开发，但拿不到「睡着期间发生了什么」；`minute_get` 分钟粒度凑不出 3s 急拉与封单变化 |

> **对 [wake-quote-stream](wake-quote-stream.md) §2 的修正**：它推荐「复用 events/stream 推 `event: quote` 到 listener 本地 ring」，前提是「唤醒时零查询 + 单连接多路复用」。本调研确认：由于调度器与 API 同进程，**服务端 ring 同样零查询**；而模型轮次中不吃异步推送，所以 listener 本地 ring 只对「断网离线」有价值，不该作为 MVP 的前置工程。MVP 先做服务端 ring + 摘要；SSE 推送作为可选增量保留，一旦要做仍复用 `events/stream`（不新开端点、不用 chat 流）。

### 4.5 重连、幂等与缺口

- **幂等**：帧以 `(trade_date, seq)` 标识；tick/book 以 `(code, as_of)` 幂等写入（现有 `ON CONFLICT DO NOTHING`）；同一 `as_of` 的重复帧不重复计变化；`stream_subscribe/unsubscribe` 幂等；`stream_read` 天然只读。
- **缺口显式化**：`seq` 跳号 → 记 `dropped_frames`；ring 只保留最近 600 拍（30 分钟），更早窗口从 DB 补；DB 也缺（上游失败/停牌）→ 摘要与读结果里写 `gaps`（如 `10:07:12–10:08:30 断流，缺 26 拍`），绝不把缺失拍编成连续。
- **重连（若启用 SSE）**：客户端带 `Last-Event-ID: <seq>`，服务端从 ring 回放；超出 ring 窗口回 `event: quote_reset` + 最新 `seq`，客户端走 `stream_read` 回补；否则不发帧、只发 reset，不静默丢。
- **进程重启**：ring 清空 → 从 DB 最近一拍重建（或标记 `ring_warmup` gap）；不承诺重启期连续。
- **多进程**：ring/订阅租约都在进程内，多 uvicorn worker 或多实例下会各有一份；回退路径是 `stream_read` 直接读 DB，或后续换 Redis pub/sub（Redis 仍是目标态依赖，代码未连，`backend/CLAUDE.md` §9）。

### 4.6 背压、丢弃与短窗缓存

| 层 | 策略 |
|---|---|
| 上游采集 | 固定 3s 节拍；上一拍未回不叠加新请求（丢一拍并记 `upstream_slow`），绝不排队堆积；单个 ≤50 只分块请求超时默认 2s（同值注入 HTTP 请求超时与采集层分块 `wait_for`，块间失败隔离）；scope 读取/DB 单批写入各 0.5s 预算，超时跳过/记 gap |
| 服务端 ring | **按 symbol**（非按 agent）保存最近 600 帧（30 分钟）tick+book；内层紧凑二进制编码 286B/拍，`tracemalloc` 实测 50 只×600 拍 ≈ 9.5MiB、100 只 ≈ 18.9MiB（含 Python 对象开销；容量 `QUOTE_STREAM_RING_CAPACITY` 可配 1–600）；ring 是读加速不是账本 |
| 每 agent 下游 | 若未来加 SSE：每 agent 一个有界队列（如 8 帧）；慢客户端**丢最旧**并在下一帧带 `dropped_frames`；广播器绝不 await 慢客户端 |
| 落库 | 每拍同步批量写（≤50 行 tick + ≤50 行 book，一条 INSERT），失败记 gap 后继续；DB 是回放的唯一事实源 |
| 读放大防护 | `stream_read` 默认返回「特征序列 + 关键拍」，窗口 >5 分钟自动降采样为 1 分钟聚合（最多 ≤120 点/只）；原始 3s 明细需显式 `raw=true` 且限短窗口/少代码 |
| 本地缓存 | MVP 不在 listener 落盘；服务端 ring 覆盖唤醒间隔（现有轮次中位 61–111 秒，ring 30 分钟够用）；若加本地 ring 参考原方案 60 拍（3 分钟） |

### 4.7 推送 ≠ 唤醒：如何避免每 tick 烧 token

**四条硬不变量**（写进实现与测试）：

1. 3s 采集、写库、写 ring **只做数据**，永不调用 `PublishEvent` / `enqueue_wake`；原始帧不进事件目录，不产生 wake。
2. 只有**服务端派生信号评估器**（确定性代码，0 token）在阈值+冷却+去重通过后，才允许 `PublishEvent`；它走现有订阅/预算/静默/合并全链路。
3. 唤醒 prompt 里只放**压缩摘要**（≤800 字符、只写有变化/异常票、最多 5 只），不注入原始帧数组。
4. 现有硬顶不动：`max_wakes_per_day`（默认 100）、`quiet_hours`、`coalesce_ms`、`proactive_glance` 日上限 3/最小间隔 30 分钟、事件按类型冷却。

**为什么必须这样（token 账）**，按固定地板 ~2.6 万 token/轮估算：

| 唤醒节奏 | 轮次/4h 交易时段 | 输入 token 量级（未计缓存） | 结论 |
|---|---|---|---|
| 每 3s 一帧就唤醒 | 4800 | ≈ 1.25 亿 | 不可能，也超出任何预算 |
| 每 1 分钟 | 240 | ≈ 624 万 | 仍远高于常态，除非缓存/工具全 0，且无必要 |
| 事件驱动（合计 10–30 次/日） | — | ≈ 26–78 万 | 与现有唤醒预算同一量级；摘要仅占动态层 1–2%，不破坏前缀缓存 |

结论：**3s 是采集与特征窗口的频率，不是唤醒频率。** 推送（若将来有）也不等于唤醒；agent 只在被值得叫醒的事叫醒时看盘。

### 4.8 把 3s 流聚合为事件（派生信号）

在服务端对 ring 做增量特征计算（纯函数，可单测、可离线回放）。信号结构：`{code, signal, value, threshold, window_s, features:{...}, as_of, frame_seq}`；**命中只是数字事实，不是买卖建议**。

| 信号（拟名） | 定义（窗口内） | 参考默认阈值（env 可调） | 复位/冷却/备注 |
|---|---|---|---|
| `speed_surge` / `speed_drop`（急拉/跳水） | `price(t)/price(t−w)−1`，w=30s/60s | 30s ≥ +1.0% / ≤ −1.0%，或 60s ≥ ±1.5%；要求 `amount` 达最低流动性 | 迟滞：回落到阈值一半才复位；同票同方向冷却 60s；按 `as_of` 去重 |
| `volume_surge`（放量） | 最近 60s 成交量增量 ÷ 过去 5 个交易日同时段 60s 均值 | ≥ 2.5；无历史基线时用当日开盘以来同窗口均值并标 `baseline=session` gap | 分母缺数据不猜 0；基线可离线从 1 分钟线/历史 tick 算 |
| `seal_change`（封单变化） | 现价 = 涨停价时，`bid1_vol(t)` 相对 60s 前的变化率（或绝对手数） | 变化 ≥ ±20%（或 ≥ 50 万股）；封单为 0 记 `seal_broken` | 只在涨停且 bid1 价=涨停价时有效；跌停同理看 ask1；五档只有 5 档，不代表全部封单 |
| `book_imbalance`（五档失衡） | `(Σbid_vol − Σask_vol) / (Σbid_vol + Σask_vol)`（或 top1/top5 两版） | ±0.5 触发，±0.3 复位；要求 spread ≤ 阈值（如 30bps）且两侧非空 | 单边涨跌停/停牌标 gap；不把五档失衡当「主力意图」 |
| `vwap_deviation`（均价线偏离） | `price/avg_price − 1`（`avg_price=amount/volume`） | ±2% 提示；常配合 speed 信号 | 成交量为 0 时无定义，不计算 |
| `intraday_break`（分时新高/新低） | `price > max(high, 最近 30 分钟)` 或 breakout 当日 high/low | 量能确认（≥前 60s 的 1.5×） | 可选 P2，避免噪音 |

**从信号到事件（两条路，先走前者）**：

1. **复用 `watch_item`（MVP/M3 优先）**：`watch_create` 的条件指标现有 `price/change_pct/limit_up/limit_down/volume_ratio`（`agent/domain/watch.py:86`），扩展 `speed_1m`、`book_imbalance`、`seal_change_pct` 等 3s 特征；`watch-evaluate` 对命中票直接从 ring 读帧（省一次上游），命中仍发既有 `market.watch_hit`（P1，定向给条目所属 agent）。优点：订阅/去重/唤醒/风控口径全部现成；缺点：现有 watch dedupe 是「每事件每日一次」，对日内重复急拉太粗——需要为流指标加**按冷却桶**去重（如 `watch_hit:{agent}:{item}:{code}:{signal}:{day}:{bucket}`），或仅对扩展指标使用新 dedupe 规则。
2. **新的广播型事件（P2 以后，若确有多 agent 订阅需求）**：拟议 `market.stream_signal`，severity P1（持仓/在途）或 P2（观察），payload 带 `signal/value/threshold/window_s/features/code/as_of`，dedupe `stream:{signal}:{day}:{code}:{bucket_5m}`，订阅者用 `where` 做个性化阈值。新增事件类型必须与 `catalog.py`、`docs/event-catalog.md`、前端事件中文名同提交——**本文不预登记**（`check_docs.py` 会判「文档已登记、代码未注册」为 error）。

**分层与限流**：同一票同拍可命中多信号 → 合并成一条事件/一次唤醒（利用现有 `coalesce_ms` 或信号内聚合）；同一票 5 分钟内最多一次信号唤醒；每 agent 每日信号唤醒上限沿用预算；全平台对信号事件做总量告警观察（防阈值写松导致洪水）。

### 4.9 与现有预算 / 静默 / 事件目录 / glance / watch 的统一

| 现有机制 | 与新流的关系 | 是否改动 |
|---|---|---|
| `subscribe_update` 的 `where` / `budget` | 订阅 `market.watch_hit` 或未来 `market.stream_signal`；`where` 可对数值字段比较；`quiet_hours` 生效；`budget.market_feed` 保持只管 `market.minute` | 不改，只新增可订阅的信号事件（若做） |
| `max_wakes_per_day` / token 日闸 | 信号唤醒照样计入；流采集/摘要本身不产生唤醒 | 不改 |
| P0 / P1 / P2 | 流信号**绝不 P0**；持仓/在途用 P1（仍受静默/预算约束），观察用 P2 | 不改机制 |
| `proactive_glance` | 静默轮（lite）醒来时同样拿到摘要，能让「0 工具」真正看得见间隙（呼应 [wake-quote-stream](wake-quote-stream.md) §6） | 不改其抽签/间隔/日上限 |
| `watch-evaluate` 30s | 扩展指标后，30s 评估与 3s ring 各司其职：3s 信号可即时触发，30s 评估负责慢条件与兼容；**评估逻辑共用一套** | 扩指标不另起规则引擎 |
| `market_stream` prompt 段 | 现有 `本轮行情流（增量）` 段把 `quote_snapshot` 扩为「快照 + 最近窗口摘要/轨迹」，受字符上限；无内容整段省略 | 改渲染与 `WakeContext` 字段 |
| 事件目录 | 原始帧不登记；信号事件在真正实现时登记 | 本文不改 `docs/event-catalog.md` |

### 4.10 存储与迁移评估

| 数据 | 落点 | 量级估算（50 只 × 3s × 4740 拍/交易日） |
|---|---|---|
| tick 明细 | `quote_tick`（已有表） | 23.7 万行/日（现 30s/200 只 ≈ 9.5 万/日）；5 日 ≈ 118 万行 |
| 五档明细 | `quote_book`（已有表，20 个档位列） | 23.7 万行/日（现 30s/50 只 ≈ 2.37 万/日）；5 日 ≈ 118 万行 |
| 短窗 ring | 进程内存，按 symbol | 实测 ~9.5MiB（50 只）/ ~18.9MiB（100 只），600 拍/只；可用 `QUOTE_STREAM_RING_CAPACITY` 调小 |
| 派生信号/摘要 | 不落新表；事件落既有 `event` 表；需要回放时用 tick/book 重算 | — |

- **必须的前置迁移（M1a 已落地 2026-12-24）**：`quote_tick`/`quote_book` 已按 `ts` 的**上海自然日**做 RANGE 分区（子分区 `quote_tick_YYYYMMDD`/`quote_book_YYYYMMDD`；迁移 `20261310_quote_partitions`）。**未新增 `trade_date` 列**：PK `(code, ts)` 已含分区键，`ON CONFLICT (code, ts) DO NOTHING`、现有 `ts` 查询与分区裁剪零改动；新增列方案必须回填全表并把 `trade_date` 加进 PK/唯一约束，改变现有主键与写入语义。保留期清理每日 04:18 `quote-detail-retention`：默认关闭（`QUOTE_DETAIL_RETENTION_ENABLED=false`）且默认 dry-run（`QUOTE_DETAIL_RETENTION_DRY_RUN=true`），启用后按交易日历保留最近 5 个交易日分区（cutoff 当天及之后保留），更早的交易日分区 `DROP TABLE`，非交易日/当前分区不动，迁移本身不删旧数据；部署风险与前置检查见 `docs/deployment.md` §6。`docs/roadmap.md` 缺口关闭。
- **不新增列**：open/high/low/prev_close/avg_price 在 ring 与帧里有；落库仍用现有列。若将来回测需要 open/high，可从 tick 序列推（开盘第一拍缺失时标 gap）。
- **不新增表（MVP）**：订阅租约在内存；信号日志可由 tick/book 重算。若后续要审计每次信号，再加小表 `stream_signal_log` 另议。

## 5. 「模拟人看分时图高买低卖」的边界

### 5.1 人看图在看什么，流里有什么

| 人看分时图 | 能否数值化 | 流里能否得到 |
|---|---|---|
| 价格相对昨收/均价线位置 | 能：`change_pct`、`price/avg_price−1` | ✅ tick 的 `price/change_pct/amount/volume` |
| 急拉/跳水/斜率/趋势段 | 能：30s/60s 收益、连续同向拍数、速度 | ✅ 3s tick 序列 |
| 分时新高/新低/突破 | 能：窗口 max/min、当日 high/low | ✅ ring 内可算 |
| 量能柱/突然放量 | 部分：60s Δvolume 对比历史同时段均值；`volume_ratio` 需外部估值口径 | ✅ Δvolume；⚠️ 精确量比基线需历史分钟数据 |
| 封单/五档买卖力量 | 能：五档量、imbalance、spread、涨停 bid1 封单量 | ✅ 腾讯 5 档（仅 5 档快照，不是全队列） |
| 图表形态（W 底、头肩、趋势线、支撑阻力、旗形） | 不能完整数值化；可做近似（swing high/low、回归斜率），但主观且易过拟合 | ⚠️ 数值只能近似；视觉反而「直观」但不可审计 |
| 逐笔主动买卖、大单流向、撤单队列 | 不能：免费源只有 5 档快照，无逐笔成交与委托队列 | ❌ |

### 5.2 延迟账与 token 账

**延迟链（从行情发生到成交，现实量级）**：

| 环节 | 量级 | 依据/备注 |
|---|---|---|
| 行情更新与采集拍 | 0–3s（+上游秒级时间戳） | 3s 拍；腾讯 `as_of` 秒级 |
| 解析/特征/信号判定 | <0.1s | 纯内存计算 |
| 事件入队 → listener 感知 | 0–2s（SSE peek 2s 拍）+ claim | `SSE_TICK_SECONDS=2.0` |
| 模型启动 + 首轮 | 数秒到数十秒（因 CLI/模型而异，未精确测） | headless CLI 进程/会话启动 |
| 模型决策（可能含工具轮次） | 一轮中位 61–111 秒（含 9–16 次工具调用） | `wake-cost-and-dynamic-prompt` 实测；摘要到位可减工具数，但不会变成 1 秒 |
| 下单 → matcher（3s 扫队列）→ 成交 | 0–3s+ | `docs/trading-engine.md`；盘口年龄 >10s 不撮 |

**结论：端到端现实是十秒到两分钟量级，不是人的秒级反应。** 它适合「分钟级趋势/事件驱动」的盯盘（例如持仓 3 分钟内急跌 3%、封单从 8 万手掉到 2 万手、五档失衡突然反转），不适合打板抢筹、秒级 T0、追涨停首封这类对人都不容易的动作；A 股 T+1 也决定了当日买入不能当日卖出（只能对昨日持仓做日内高抛低吸，且有费用与滑点）。

**token 账**：单次唤醒固定地板 ~2.6 万 token；动态摘要 300–800 字约数百 token（占 1–2%），对前缀缓存的静态段零影响；但**唤醒次数**是成本主开关（§4.7 表）。所以不能「为了盯盘加密唤醒」，只能提高每次唤醒的信息密度 + 让服务端决定何时值得叫醒。

### 5.3 数据噪声与不可得

- 腾讯是**快照**：五档约 3s 更新、秒级时间戳，非逐笔、非交易所 L2；同价重复拍不代表新成交；`parse_depth` 的量单位换算与 688 量单位差异已有实现，但批量合并路径要复用同一解析避免口径漂移（铁律 3）。
- 涨停时五档结构失真（无卖盘、买一即封单），跌停反之；停牌、集合竞价、临停无连续价格；缺失一律 gap，不当 0。
- 合并/聚合过程中同 `as_of` 重复、上游慢一拍、`qt.gtimg.cn` 偶发断连（历史有过断连/风控，clist 路径也依赖 `PinnedNetworkBackend`）——需要 M0 实测限流与成功率，并保留 30s 快照降级。
- 模型侧噪声：LLM 对高频价格序列的「盘感」不可靠，容易把随机波动叙述成形态；阈值若用一两天数据调出来就是过拟合。必须多交易日回放 + 影子观察 + 明示「信号只是数字」。

### 5.4 可做与不建议做

| 结论 | 内容 |
|---|---|
| ✅ 可做（推荐） | 事件驱动盯盘：3s 数值流维护 + 服务端信号 + 唤醒摘要 + `stream_read` 回看；对持仓/在途/观察票的急拉跳水、封单变化、五档失衡、量能异动提醒；分钟级波段/回踩判断；打板排队时的封单变化辅助；静默轮（lite）带摘要做到 0 工具 |
| ⚠️ 谨慎做 | 每个活跃交易时段 5–15 分钟一次的周期摘要（不是新唤醒，只在已有唤醒顺带，或明确计入预算后单独评估）；盘中看图（按需单张，P3）；基于 3s 特征的自定义 watch 条件（需要多日回测校准阈值） |
| ❌ 不建议/不做 | 每 3s 唤醒模型；连续视觉流/视频流；用LLM做秒级择时或打板首封；把五档快照当逐笔大单/主力意图；用 1–2 天数据拟合「稳赚」阈值；流信号自动下单（提醒归 agent，执行归风控：mandate/熔断/kill_switch）；为盯盘另开每个 agent 独立的上游采集 |

**替代「一直盯着看」的三件套**：① **事件驱动采样**（服务端 0 token 持续算）；② **唤醒摘要**（每次醒来带最近 3–30 分钟异常/变化，不新增定时唤醒）；③ **按需回看**（`stream_read` 窗口 + 现有 `minute_get`/`depth_get` 交叉验证）。

## 6. 落地方案与分期

### 6.1 MVP 定义

MVP = 用最小改动证明「3s 数值流 + 摘要」比现有 30s 快照在**异动发现**与**唤醒后少调工具**上有净收益，同时不引入唤醒洪水。MVP 不含：视觉、SSE 新事件、新广播事件类型、多维规则 DSL。

### 6.2 分期

| 期 | 内容 | 产物 | 门禁（通过才进下一期） | 估算 |
|---|---|---|---|---|
| **M0 探针**（无生产代码） | 交易时段对 ≤50 只连续打腾讯批量 3s（同时解析 tick+五档），记录成功率/时延/`as_of` 更新节奏/限流；抽样回放算特征分布与误报；dry-run 分区迁移 | 探针脚本（用完不合并）+ 数据贴回本文 | 成功率 ≥99%、p95 响应 <1s、3s 内确有新拍、无 429/断连、与现有采集节流共存不打架；否则降级到 5s/缩范围或暂停 | 0.5–1d |
| **M1 采集 + ring + 分区** | `quote_tick`/`quote_book` 日分区与保留期（硬前置，**M1a 已落地 2026-12-24**）；新增 `quote-stream` interval job（3s，流范围，≤50 默认/100 硬顶），一次批量取 tick+五档，写现有两表 + 进程内 ring（600 拍）；共享令牌桶；时段闸；无订阅不空转；配置开关默认关灰度 | 迁移 + marketdata 适配器/用例 + ring + 调度 + `docs/data-model.md`/`collection-schedule.md` 同步 | 单测（分块/单位/分区清理/ring 淘汰/seq）；真库幂等重复写不增行；不影响 matcher/watch 时延；实测一天行数/内存/请求数符合预算 | 2–3d |
| **M2 摘要 + 按需读** | `WakeContext` 加摘要字段（或扩 `QUOTE_SNAPSHOT` 来源）；`market_stream` 段渲染最近窗口：只写有变化/异常票、最多 5 行、≤800 字符、含 gap；新增 MCP `stream_read(codes, window_seconds)` 读 ring/DB（降采样、封顶）；无新 SSE、无新事件 | 摘要构造（纯函数可单测）+ claim 注入 + MCP 工具 + prompt 测试/golden 同步 + `docs/mcp-tools.md` 总数同步 | 摘要字符/token 增量 ≤ 动态层预算、静态指纹不变（缓存命中不降）；真实链路盘中唤醒能看到 3s 轨迹；`stream_read` 响应 ≤ 上限且 gap 明示；`check_docs.py` 0/0 | 2–3d |
| **M3 信号 + 订阅 + 预警** | `stream_subscribe/unsubscribe` 租约（TTL/上限/收盘释放）；派生特征与信号评估器（§4.8 前 4 个信号，env 阈值 + 冷却 + 迟滞）；`watch_create` 扩展流指标并在 ring 上评估；命中走既有 `market.watch_hit`（必要时加桶去重）；按需再议 `market.stream_signal` | 订阅工具 + 纯领域信号模块 + 评估器接入 + 单测/回放 + 同步文档 | 多日回放误报率/覆盖可量化；每 agent 信号唤醒不超预算、无洪水（观察一周）；`where` 个性化生效；关闭开关立即停；不改撮合/风控 | 3–4d |
| **M4 可选：按需单图** | 若前几期证明形态判断有缺口：服务端按请求渲染一张分时/盘口图并走可用交付通道给 agent；先验证 headless CLI 读图能力与收益 | spike 报告优先于代码 | 仅当「读图」在实测中改变决策且成本可接受；连续流永不做 | 2–3d（可选） |
| **多实例/Redis** | 进程内 ring/租约换 Redis pub/sub 或 DB 读回退 | 部署前置 | 多进程前必须完成；本文不实施 | 另开 |

**不做的清单**：3s 全市场；WebSocket；每 tick 唤醒；原始帧进 prompt；新增技术依赖/可视化；改撮合、风控、账务、采集现有 30s 口径；把信号自动转下单。

### 6.2.1 M1 服务端采集 + ring 落地状态（2026-12-24）

- **已落地（分支 `BBcactus/m1b-collector-629`，仅后端）**：`app/marketdata/domain/quote_stream.py`（帧/gap/ring/端口，ring 每 symbol 600 拍、有界 `deque`、`(code, as_of)` 幂等、跨日清空）、`app/marketdata/application/collect_quote_stream.py`（`CollectQuoteStream` / `QuoteStreamSequencer` / `QuoteStreamRunner`：固定 3s 网格、未回不叠加记 `upstream_slow` 并跳 `seq`、唯一时钟可注入）、`app/marketdata/infrastructure/quote_stream.py`（`FileQuoteStreamSeqStore` 原子 JSON 水位，重启续号/跨日重置/写失败 `seq_persist_failed`）、`TencentAdapter.get_quote_stream`（一次 `qt.gtimg.cn` 批量响应解析 tick+五档，50 分块、~2s 超时、429/非 200/超时/断连/限流/熔断显式 gap，坏行/缺字段不编造）、`parse_depth` 过滤 0 价/0 量并按单边空截断（量仍统一 ×100；688 对拍见 `docs/collection-schedule.md`）。`main.py` 仅在 `QUOTE_STREAM_ENABLED=true` 时创建 runner/collector 并把 ring 挂 `app.state.quote_stream_ring`；默认 false 零请求。配置 `QUOTE_STREAM_MAX_SYMBOLS`（默认 50/硬顶 100）、`QUOTE_STREAM_TIMEOUT_SECONDS`、`QUOTE_STREAM_MAX_AGE_SECONDS`、`QUOTE_STREAM_SEQ_FILE`。
- **复用现有表**：每拍批量写 `quote_tick` / `quote_book`（`ON CONFLICT DO NOTHING`），不加表/列；已 rebase 到 M1a（e0546830），与 30s 快照共用 `SqlQuoteSnapshotRepository` 写前 `ensure_quote_partitions` 自动建当日分区（跨午夜按各 `ts` 各自 ensure），不重做/修改 M1a 分区逻辑；本项默认关闭，不代表可直接长期开启（真实连续竞价长跑与实测内存/时延仍是上线前置）。
- **M2 接口位置**：`app.state.quote_stream_ring`（`QuoteStreamRing.latest/series/since/reset/duplicates`）、`QuoteStreamFrame.to_payload()`、`StreamGap`；采集侧 `CollectQuoteStream` / `QuoteStreamSequencer` 可按需复用。**未做**：MCP `stream_read`、唤醒摘要、订阅租约、信号事件、SSE/WS/前端，也未在采集/落库/ring 路径调用 `PublishEvent`/`enqueue_wake`/模型。
- **独立 review 加固（2026-12-24，PR #456）**：① `QUOTE_STREAM_TIMEOUT_SECONDS` 经 registry 注入 `TencentAdapter.stream_timeout`（HTTP 请求超时真实生效），并与采集层每个 ≤50 分块的 `wait_for` 同值；② >50 只由采集层按块并发、每块独立超时/失败隔离，已成功块不因另一块超时被取消丢弃，分块 gap detail 带起止范围（`:chunk:start..end`）使同类型两块失败保留 2 条；③ `SqlQuoteSnapshotRepository.save_ticks/save_books` 以 SAVEPOINT 隔离，真实 DB 写入失败只回滚该表 savepoint、不污染共享 session、不虚报写入行数；④ ring 改紧凑二进制编码（286B/拍，实测 50 只×600 拍 9.5MiB / 100 只 18.9MiB），容量 `QUOTE_STREAM_RING_CAPACITY` 可配 1–600；`append_frame` 先局部预编码全部条目、成功后才原子提交状态，编码失败 ring 不变并记 `ring_append_failed` gap；seq 水位读写同样受 0.5s 超时约束记 `seq_persist_failed`；⑤ scope 加载（含外部活跃强势股源）与单批 DB 写入分别 0.5s 超时，超时跳过/记 gap 并打 warning，慢源不拖死 3s 节拍；⑥ 3s 流默认不逐拍落 raw（`QUOTE_STREAM_RAW_ENABLED=false`），避免 70–180MB/交易日膨胀，30s 快照 raw 行为不变；⑦ 配置注释补齐「活跃强势股」第四类目标。新增回归覆盖注册表注入/raw 开关、真实 `TencentAdapter` 跨块超时隔离、慢 scope/慢 DB/慢日历预算、ring 全字段往返与 tracemalloc 12MiB 预算、真实测试库 tick/book savepoint 失败隔离与同 session 下一拍写入。
- **验证**：单测 `backend/tests/test_quote_stream.py`（解析/单位/畸形/分块/超时/429/时段/非交易日/目标上限/ring/seq/不叠加/事件禁用 AST 断言），测试库集成 `backend/tests/test_quote_stream_db.py`（隔离 schema 建 RANGE(ts) 分区父表，验证 `SqlQuoteSnapshotRepository` 写前自动建当日分区、批量写、按代码 as_of、幂等、单边空 NULL 与 savepoint 失败隔离；不改共享测试库 public 分区）。连续竞价真实长窗口 3s 采集**未在本项运行**（默认关闭，未部署/未写真实数据）。

### 6.2.2 M2 唤醒摘要 + 按需只读 `stream_read` 落地状态（2026-12-24）

- **范围**：按 item 630 在 M1b ring 上叠加「有界唤醒摘要（入口快照）+ 按需只读 `stream_read`」，不新建第二套行情流、不加 SSE/WS/新事件、不改采集开关与 wake 预算/静默/去重/coalesce 语义。
- **ring 元数据**：`QuoteStreamRing` 增 `_frames: deque[QuoteStreamFrameMeta]`（`last_frame` / `frames_between(start,end)`，跨日/`reset()` 清空），只为摘要与 `stream_read` 提供来源/`as_of`/`ts`/`gaps`/帧内 codes；`payload_bytes()` 紧凑载荷口径不变（仍 286B/拍）。
- **纯领域视图**：`app/marketdata/domain/quote_stream_view.py`——`StreamSummaryConfig(max_chars,max_symbols,window_seconds,change_pct,book_imbalance,stale_after_seconds)`、`build_stream_code_view`（窗口裁剪、按步长降采样、每只 ≤120 点 / 全局 ≤240 点、`raw` 短窗硬上限 30s/3 只/10 点、显式 gaps）、`build_stream_market_view`（只回聚合计数不列代码）、`build_stream_summary`（状态机 `ok/disabled/outside_trading/no_data/no_focus/unavailable`，≤800 字 ≤5 只，按缺失/陈旧→异动→幅度选重点，含「更多/更长窗口/原始短窗用 stream_read」提示，空/不可用给明确原因且不抛）、`summary_payload_for_item`（过滤内部视图）；`StreamFeatureProvider`（`version` + `compute(code, entries, now)`）是给 item 633 特征快照的可选复用接口，当前 `feature_provider=None` 也能独立工作，返回 `features{...}` 与 `view_version/feature_version`。
- **用例/适配器**：`app/marketdata/application/read_quote_stream.py` 的 `ReadQuoteStream`（参数校验为 `invalid_argument.*` gap；`scope=codes/agent/market`；raw 超限拒绝；`window_clipped/history_limited/seq_gap/downsampled/truncated:raw_points` 显式说明）与 `BuildWakeStreamSummary`（读 ring+agent 重点+日历；日历失败回落本地日历并记 `calendar_unavailable:*`，取数失败兜底 `unavailable` 不阻塞唤醒）；`app/marketdata/infrastructure/quote_stream_scope.py` 的 `SqlAgentStreamScope` 用 `table()` 投影持仓/在途委托/未过期自选，只返回本 agent 代码集合。
- **接入面**：REST `GET /api/v1/market/stream`（挂 `ReadAgentIdentityDep`，不是公开路由；MCP `stream_read` 同源）；MCP `stream_read(codes, scope, window_seconds, fields, raw, sample_seconds)` 本地校验并对 `ArenaError` 映射 gap（合并 item 634 后工具总数 115→116，账户合计 118）；`/wakes/claim` 仅在 `x-arena-prompt-snapshot: 1` 时把摘要挂 `item["stream_summary"]`（不进 `event_payload`，不改 wake 预算/静默/去重），随 `prompt_claim` 冻结。
- **Listener**：`__version__` 2.2.31→2.2.32；`WakeContext.stream_summary` 由 `wake_context` 映射；`_stream_summary_lines` 与快照行同并入 `market_stream` 动态段（`stream_summary=None` 时 prompt 与旧版逐字节一致，不进静态指纹）；默认上限 800、硬上限 2000，超长按行截断并 warning；为空/不可用渲染显式状态行。
- **配置（默认值不变）**：`QUOTE_STREAM_SUMMARY_MAX_CHARS=800 (200–2000)`、`QUOTE_STREAM_SUMMARY_MAX_SYMBOLS=5 (1–20)`、`QUOTE_STREAM_SUMMARY_WINDOW_SECONDS=60 (3–600)`、`QUOTE_STREAM_SUMMARY_CHANGE_PCT=0.005`、`QUOTE_STREAM_SUMMARY_BOOK_IMBALANCE=0.35`、`QUOTE_STREAM_SUMMARY_STALE_SECONDS=15.0`。
- **未做/边界**：真实连续竞价盘中链路未跑、未部署、未写真实数据；订阅租约、信号自动唤醒、item 633 完整市场特征快照、SSE/WS/前端、DB 补历史（`history_limited` 会明说）均不在本项。

### 6.2.3 M3 订阅租约 + 纯函数信号 + watch 流指标扩展 落地状态（2026-12-25）

- **范围**：按 item 631 在 M1b ring / M2 视图上叠加「订阅租约 + 纯函数信号 + watch 条件扩展」；不新建独立事件类型/广播服务/SSE/WS，不每拍唤醒模型，不自动下单、不改 OMS/风控/撮合/采集开关。
- **纯领域信号**：`app/marketdata/domain/quote_stream_signals.py`——`StreamSignalConfig`（阈值/窗口/冷却/陈旧秒全部经 Settings 配置）、`evaluate_stream_signals(entries, code, now, config)` 复用 `quote_stream_view._compute_features` 产出 `metrics`（price/change_pct/ret_30s/ret_60s/window_return/volume_delta/volume_surge_ratio/book_imbalance/spread_bps）与 10 类信号 `ret_30s_up/down`、`ret_60s_up/down`、`window_return_up/down`、`volume_surge`、`book_imbalance_bid/ask`、`spread_wide`（每条 `code/kind/metric/value/op/threshold/reason/as_of/source/window_seconds/freshness`）；`status=ok/stale/no_data/disabled`，缺失/陈旧/无基线（`volume_surge` 60s 前基期缺数据→gap `signals.volume_surge:no_baseline*`）不补 0、不伪造信号；`skipped(below_threshold|metric_missing)` 可观测；`cooldown_bucket(at, cooldown_seconds)` 与 `apply_signal_cooldown(signals, now, last_fired, cooldown_seconds)` 按 `(code, kind)` 冷却去重。
- **订阅租约（M3）**：`app/marketdata/domain/quote_stream_subscription.py`（`StreamSubscription`、`StreamSubscriptionLimits`、`normalize_signal_kinds/normalize_fields/normalize_ttl_seconds`、`StreamSubscriptionRegistryPort`）+ `infrastructure/stream_subscriptions.py::InMemoryStreamSubscriptionRegistry`（**进程内内存，重启即失效**；按 `(agent_id, code)` 唯一、幂等续期保留 `subscription_id`/`created_at`、过期访问即清理）。`application/stream_subscriptions.py`：`SubscribeQuoteStream`（TTL 默认 300 / 30–1800、每 agent 活跃上限默认 50 / 硬顶 100，超限 `quota_exceeded`、非法代码/TTL 越界/字段/信号种类/`watch_item_id` 显式 gap；非交易时段可登记但 `active=false`/`status=inactive_outside_trading`）、`UnsubscribeQuoteStream`（`removed`/`not_found` 显式）、`ListQuoteStreamSubscriptions`（清理过期并记 gap）。严格按 `identity.agent.id` 隔离。REST `POST/GET/DELETE /api/v1/market/stream/subscriptions`（写审计 `stream.subscribe`/`stream.unsubscribe`），MCP `stream_subscribe`/`stream_unsubscribe`（工具总数 116→118，账户合计 120）。`stream_read(scope=agent)` 范围并入本 agent 活跃订阅（`SubscribedAgentStreamScope`）。
- **watch 接入**：`agent/domain/watch.py` 的 `STOCK_METRICS` 增 `ret_30s/ret_60s/window_return/volume_delta/volume_surge_ratio/book_imbalance/spread_bps`，`WatchSubject.from_quote(..., stream=...)`、`apply_stream_snapshot`；`WatchStreamPort`/`MarketWatchStreamAdapter` 逐条目按 `(agent, watch_item_id, code, required metrics)` 查租约与 ring，缺失状态记 `watch.stream:{code}:<status>` gap（`disabled/unavailable/outside_trading/no_subscription/stale/no_data`）；`EvaluateWatches` 新增 `streams`/`stream_cooldown_seconds`，流条件条目逐条组装快照避免跨 agent 串用，命中仍发既有 `market.watch_hit`（payload 增 `stream{...}/source/gaps`），去重键对流条件改冷却桶 `watch_hit:{agent}:{item}:{code}:{day}:{trigger}:stream:{kinds}:{bucket}`（默认 60s，桶内跳过记 `watch.stream:{code}:cooldown` gap），非流条件键不变。非交易时段/无订阅/无数据/陈旧不触发。
- **配置（Settings）**：`QUOTE_STREAM_SIGNALS_ENABLED=true`、`QUOTE_STREAM_SIGNAL_RET_30S=0.01`、`QUOTE_STREAM_SIGNAL_RET_60S=0.015`、`QUOTE_STREAM_SIGNAL_WINDOW_RETURN=0.02`、`QUOTE_STREAM_SIGNAL_VOLUME_SURGE_RATIO=2.5`、`QUOTE_STREAM_SIGNAL_BOOK_IMBALANCE=0.5`、`QUOTE_STREAM_SIGNAL_SPREAD_BPS=30`、`QUOTE_STREAM_SIGNAL_VOLUME_WINDOW_SECONDS=60`、`QUOTE_STREAM_SIGNAL_WINDOW_SECONDS=180`、`QUOTE_STREAM_SIGNAL_COOLDOWN_SECONDS=60`、`QUOTE_STREAM_SIGNAL_STALE_SECONDS=15`、`QUOTE_STREAM_SUBSCRIBE_DEFAULT_TTL_SECONDS=300`、`QUOTE_STREAM_SUBSCRIBE_MIN_TTL_SECONDS=30`、`QUOTE_STREAM_SUBSCRIBE_MAX_TTL_SECONDS=1800`、`QUOTE_STREAM_SUBSCRIBE_MAX_CODES=50`。
- **未做/边界**：不新增 `market.stream_signal` 事件类型、不自动下单（item 637）、不部署/不重启主 checkout、真实盘中长跑未跑；租约进程内重启失效（多实例/Redis 留到后续）；流条件仍按 watch-evaluate 30s 节拍评估（不是每拍）。

### 6.2.4 服务端特征层先行落地（item 633，2026-12-25）

- **已落地（仅后端只读查询，不依赖 M2 其他片）**：
  - `app/marketdata/domain/market_temperature.py`（纯函数、0 框架依赖、`rule_version="mt-1"`）：`compute_microstructure(ticks, books, window_seconds, now, stale_after_seconds=90, max_points=40)`（只取 `ts<=now`；窗口 `[last_ts-window, last_ts]`；VWAP=`Σamount/Σvolume` 与 `vwap_deviation`；`ret_30s/60s`；`volume_ratio_60s`（最近 60s ÷ 前 60s）与 `volume_surge`（≥2.0 倍）；`volume_ratio_5m`（最近 60s ÷ 前 5 分钟均量，需 360s 基线）；`price_volume` 量增/缩 ±20% 与价反向判 `divergent`；五档 `spread_bps`、`imbalance_top1`/`imbalance_top5`、`age_seconds`/`stale`；`at_limit_up`、涨停封单 `seal_volume/seal_amount/seal_change_60s/broken`（相对 60s 前同票盘口，缺基线写 gap）；`large_order` 恒 `None` + gap `microstructure.large_order_unavailable`；`points` ≤40 等距采样）、`build_sector_linkage`（最强/涨停最多前 5、涨停板块扩散比、同 kind 截面）、`build_market_temperature`（透明权重 20/15/15/15/10/10/15，缺项剔除后按可用权重归一、覆盖 <0.5 不出分；`classify_stage` 规则化六档 `冰点/修复/发酵/分歧/高潮/退潮/unknown`，`stage_reason` 给命中阈值）、`render_*_summary`（概览 ≤800 字、个股/板块 ≤400 字）、`temperature_payload_status`（ok/partial/stale/not_available）。gap 码统一 `microstructure.*`、`sector_linkage.*`、`money_effect.*`、`seal_quality.*`、`turnover.*`、`sector_temperature.*`，**缺项不补 0**。
  - `app/marketdata/application/get_market_temperature.py`：`GetMarketTemperature`（骨架：复用 `GetEmotion`/`GetZtPool`/`GetSealDay`/`GetSectorBoard` + `sector_flow_tick` 今日最新拍 Σamount 对比上一交易日同时刻；单节失败降级 gap 不拖垮整体）、`GetStockTemperature`（ring 优先、`quote_tick`/`quote_book` 回退；可选相对强度子块；`status` ok/stale/not_available）、`GetSectorTemperature`（`sector_meta`+`sector_member` 代码+`GetSectorBoard(sort=change)`+`GetEmotion` 梯队交集定龙头/跟随+`sector_limit_up_counts`；`status` ok/stale/partial/not_available）。读路径只查本地库/进程内 ring，**不现场打上游、不写库、不改采集开关、不算审计写操作、不自动下单**。
  - `SqlSyncRepository` 新增只读方法 `recent_quote_ticks`/`recent_quote_books`/`sector_member_codes`/`sector_flow_tick_turnover`；容器装配三用例并把 `ring=lambda: self.quote_stream_ring`，`main.py` 在创建 ring 后回填 `marketdata.quote_stream_ring`（默认关闭时保持 `None`，个股自动回退 DB）。
  - REST（`/api/v1/market/market-temperature`、`/market-temperature/stock/{code}?window_seconds=30..900&include_points=&include_relative_strength=`、`/market-temperature/sector/{sector_code}?kind=`）与 MCP（`market_temperature_get`/`stock_temperature_get`/`sector_temperature_get`，rebase 到 item 630/631/636 后工具编号 120–122、总数 119→122、账户合计 124）；路由在 `MARKET_PUBLIC_PATHS` 公开只读白名单（行情类同等口径），其余非公开路由仍受守卫。
- **与草案差异/与后续片关系**：本片先把「模型要看的压缩状态」做成三份只读特征快照（不依赖 M2/M3 才可用）；`window_seconds` 现为 30–900 默认 180（草案 30–1800 自动降采样留在 `stream_read`）；无 `raw` 开关、无新配置项、无表/迁移、无 SSE/WS、无事件/唤醒；`stage` 只描述与检索，不约束交易、不触发下单。rebase 到 item 630/631 后：`stream_read`/唤醒 `stream_summary`/订阅租约与信号已由 630/631 提供（`StreamFeatureProvider` 可替换为注入本特征层），本片特征层未改动它们的语义；**时间语义（2026-12-25 校正）**：三用例当前只提供实时快照，`now` 仅用于时钟注入/`as_of`/测试——概览/板块复用的情绪、涨停池、封单快照、板块榜与成交额 capture 取各自最新截面、不吃 `now` 做历史过滤，不做历史时点回放（待后续统一 as-of 接口）；仅个股微观纯函数按 `now` 严格剔除 `ts>now` 未来样本；**仍未做**：item 637 策略执行层消费本特征、E2E 盘中真实长跑、长期依赖特征的评测基线。

### 6.3 接口草案（字段/事件/订阅语义）

**MCP 工具（拟新增 3 个；实现时须同步 `docs/mcp-tools.md` 工具总数与描述规范）**

```text
stream_subscribe(
  codes: list[str] | null = null,      # 缺省=当前敞口集；≤50 只
  fields: list[str] = ["tick","book"], # 子集：tick / book
  ttl_seconds: int = 1800              # 30s–14400s，收盘硬截断
) -> {
  subscription_id: str,
  codes: list[str],
  fields: list[str],
  active: bool,                        # 非交易时段 false
  expires_at: datetime,
  seq: int,                            # 当前帧序号
  skipped: str | null                  # outside_trading / cap_exceeded / unknown_code
}

stream_unsubscribe(codes: list[str] | null = null) -> {released: int, remaining: list[str]}

stream_read(
  codes: list[str],                    # ≤20 只（读取上限）
  window_seconds: int = 180,           # 30–1800；>300s 自动降采样 1 分钟桶
  fields: list[str] = ["tick","book"],
  raw: bool = false                    # 仅短窗口允许原始 3s 明细
) -> {
  as_of: datetime, ts: datetime, seq: int,
  series: [{code, points: [...], features: {ret_30s, ret_60s, vwap_dev, volume_surge,
            book_imbalance, seal_change, spread_bps}}],
  gaps: [...],                         # 断流/缺档/上游失败，明确写
  dropped_frames: int
}
```

**唤醒摘要（文本，进 `market_stream` 段；示意）**

```text
## 本轮行情流（增量）
快照 10:05:03 ｜ 摘要窗口 09:35–10:05（ring 30 分钟，缺 26 拍：09:52 起断流）
600519 贵州茅台 1682.0 (+2.1%) ｜ 30s +0.8% 60s +1.4% ｜ 均价 1678.9 偏离 +0.2%
  ｜ 五档失衡 +0.42 ｜ 60s 量增 2.9× ｜ 分时新高 1685.0
  ｜ 信号：急拉(speed_surge, 30s +1.0%)、放量(volume_surge, 2.9×)
000001 平安银行 11.20 (-1.8%) ｜ 已跌破 30 分钟低点，封单 —
（无变化票不列；完整序列用 stream_read）
```

**SSE `event: quote`（仅 P2 可选，MVP 不做）**

```text
event: quote
id: 8421
data: {"seq": 8421, "trade_date": "2026-12-24", "ts": "...", "ticks": [...], "books": [...], "gaps": [...]}
```

语义：只向有活跃订阅/敞口的 agent 推其代码子集；`id` = `seq` 供 `Last-Event-ID` 回放；断线超出 ring 回 `event: quote_reset`；不改认领语义、不进预算。

**事件（M3 若新增）**：`market.stream_signal`，P1（持仓/在途）/P2（观察），payload `{code, signal, value, threshold, window_s, features, as_of, frame_seq}`，dedupe `stream:{signal}:{day}:{code}:{bucket_5m}`，`where` 可按 `value/features.*` 过滤；实现时才登记目录。

### 6.4 验证指标

| 类别 | 指标 | 目标/口径 |
|---|---|---|
| 上游 | 3s 拍成功率、p95 响应、限流/断连次数 | ≥99%、<1s、0 限流（M0 校准） |
| 数据完整 | seq 缺口率、`as_of` 新鲜度（拍时刻−as_of ≤5s 的比例）、重复 `as_of` 处理 | 缺口率 <0.5%；新鲜度 ≥95%；重复不重复计变化 |
| 摘要 | 字符/token 增量、静态段缓存命中率、唤醒时工具调用次数中位数 | ≤800 字符；缓存命中不降（≥80% 口径按既有实测）；工具数相对基线下降（至少不升） |
| 信号 | 信号→入队延迟 p95；回放误报/漏报（人工抽样 + 与 1 分钟线对拍）；每 agent 每日信号唤醒数 | 入队 p95 <5s；误报可量化且逐期下降；日均唤醒不超过既有预算、无集中洪水 |
| 预算 | 日唤醒数、quiet_hours 生效、coalesce 合并率 | 全部不超现有硬顶 |
| 成本 | 每日上游请求数、DB 行数/写入耗时、进程 RSS | 50 只≈28800 请求/日；23.7 万行/表/日；内存增量 <50MB |
| 决策质量（弱指标） | 唤醒后是否引用摘要/回看窗口；同事件下 agent 判断与人工标注一致率（抽样）；影子盘不交易的结果仅作参考，不单独当结论 | 先定性、再累计 5+ 交易日 |

### 6.5 复用与新增

| 组件 | 复用/新增 | 说明 |
|---|---|---|
| 腾讯适配器 `get_quotes`/`get_depths` | 复用并新增合并批量方法（同一响应解析 tick+book） | 不新增数据源；单位口径沿用现有解析 |
| `quote_tick`/`quote_book` | 复用；日分区/保留期已由 M1a 落地（2026-12-24） | 不加列（按 `ts` 上海自然日分区）；写入 `ON CONFLICT DO NOTHING`，写入前自动 ensure 分区 |
| `DataScheduler` | 复用，加 `quote-stream` 3s interval job | 单进程；共享令牌桶 |
| `events/stream` SSE + listener client | **MVP 不用**；P2 可选复用 | 若启用须改 `client.py:898` 事件名分发与 `Last-Event-ID` |
| `wake claim` + `quote_snapshot` + `market_stream` 段 | 复用并扩展摘要 | 静态前缀不变；动态段受 1024 字符上限约束，可评估是否放宽到 1536/2048 |
| `watch_evaluate` / `watch_create` | 扩展指标（speed/book/seal/volume surge） | 共用一套条件求值；不改已有指标语义 |
| `subscribe_update` / 预算 / 静默 / 合并 | 复用（只对信号事件） | 原始流不经过 |
| 新模块 | 流 ring、摘要构造、租约表、纯领域信号特征模块 | 按 DDD 放 `marketdata`（行情事实/特征）/`agent` 或 `analysis`（摘要/信号与唤醒衔接）；实现时按 `docs/architecture.md` 分层与 `table()` 投影规则定落点 |

## 7. 过拟合与过度设计防线

1. **不造第二套行情采集体系**：就 3s 小范围 + 现有 30s；不复刻 L2/逐笔、不做全市场高频、不引入新数据源。
2. **不造通用流处理/规则 DSL**：固定 5 个特征 + 环境变量阈值 + 迟滞/冷却；规则集中在纯领域模块，单测+回放可验；新增指标是加一行，不是加框架。
3. **不为了「实时」新建长连接/中间件**：MVP 不用 SSE 新事件、不用 WebSocket、不接 Redis；确有需求再按 §4.4 复用既有通道。
4. **不把阈值拟合当策略**：每类信号至少 5 个交易日回放看误报/覆盖分布；默认阈值偏保守（宁可漏报不可洪水）；个性化交给 agent 用 `where`/watch 条件表达；上线后第一周盯唤醒量与误报。
5. **不让流抢走唤醒预算**：信号唤醒量有日上限与总闸；出现异常能把流整体关掉（env/数据源开关），不发明新预算体系。
6. **不改交易语义**：信号只是数字事实；下单仍走 agent 判断 + mandate/风控/matcher；不自动平仓（止损止盈要自动须显式绑 `protect`，这是既有口径）。
7. **承认不确定性**：不把「模拟人看盘」写成「超越人」；验收看「少调工具/看得见间隙/异动不漏/不误唤醒」，不拿单日盈亏当结论。

## 8. 未核实点、假设与风险

| # | 事项 | 状态 | 如何验证/处置 |
|---|---|---|---|
| 1 | Skydive 内部协议、帧率、延迟、tokenizer、动作空间、是否有 API | **未公开**；第三方参数（WebRTC/H.264/200ms 等）未独立核实，不用于设计 | 只引用官方定性声明；如需再查官方系统卡附录（本次 TLS 失败） |
| 2 | 系统卡附录红队数字（18 人/400 小时/31 项等） | **未核实**（仅检索摘要） | 不写入结论 |
| 3 | CLI/ACP 无头运行时能否读本地图片（Claude Code `Read`、Codex/DSH、ACP image block） | **未实测**；当前平台无图像通道是事实 | M4 前做最小 spike；未通过则路线 C 不做 |
| 4 | 腾讯 3s 批量在连续竞价持续 30–60 分钟的成功率/限流/更新节奏 | **M0 已实测**（item 627，2026-12-24 13:51–14:07：321 拍 100% 成功 / p95 39.8ms / 0 限流）；M1 真实连续竞价长窗口未跑 | M1 默认关；开启前在测试环境连续竞价小规模灰度 |
| 5 | 腾讯批量响应同时解析 tick+五档后，与现有两条路径字段/单位完全一致 | **M1 已实现合并解析** `TencentAdapter.get_quote_stream` + 单测（含 688 五档 ×100 收盘后小样本对拍）；连续竞价对拍未做 | 灰度时抽样与 `get_quotes`/`get_depths` 对拍 |
| 6 | `quote_tick`/`quote_book` 分区迁移成本与现有查询兼容 | **已落地（M1a，2026-12-24）**：`ts` 上海自然日 RANGE 分区，PK/`ON CONFLICT`/`ts` 查询不变；M1b 已 rebase 并复用 `SqlQuoteSnapshotRepository` 的 `ensure_quote_partitions` | 隔离 schema 实测 `upgrade/downgrade/upgrade` 保留种子行并按日路由；`EXPLAIN` 单日裁剪；写入前 `ensure_quote_partitions` 并发幂等；保留期默认关闭/dry-run 用例；M1b 测试验证写前自动建当日分区。生产迁移耗时/锁/磁盘前置检查见 `docs/deployment.md` §6 |
| 7 | 全局 3s 节流 `_LAST_REQUEST_AT` 是否覆盖腾讯批量路径、与新任务如何共享 | **已确认**：现有源没有全局 `_LAST_REQUEST_AT`，容器统一为每个源注入同 `httpx` client 的 `HostRateLimiter`（8 QPS / burst 16 / max_wait 2s）+ 熔断器；M1 复用同一 client，不另建限流 | 单测覆盖限流/429/熔断映射为 `upstream_failed` |
| 8 | 60s 量能基线所需历史分钟数据在 3s 粒度下是否够、缺失时 fallback 是否可接受 | 未实测 | M0/M3 回放评估；缺基线时标 gap 或降级为当日均值 |
| 9 | 模型从摘要/序列做判断的真实质量与延迟 | 未验证；依赖具体 CLI/模型 | M2/M3 影子观察 + 人工抽样；不承诺 alpha |
| 10 | 多进程/多实例下进程内 ring 与租约失效 | 已知风险（单进程 `DataScheduler` 前提）；M1b 进程内 ring 与本地 seq 文件水位同样仅为单进程假设 | 多实例前换 Redis/DB 回退；写进 roadmap |
| 11 | `quote_tick` 按 30s 现有表是否已有数据分区规范 | **已落地（M1a）**：两表按 `ts` 上海自然日 RANGE 分区，`docs/data-model.md` / `docs/collection-schedule.md` 已同步；M1b 3s 写入复用 `ensure_quote_partitions`，不新增列 | M1b 单测+测试库验证跨日/缺分区自动建区；后续不新增列 |
| 12 | 信号阈值与「每事件每日一次」watch dedupe 的冲突 | 设计已指出（§4.8） | M3 用冷却桶去重/新事件类型时解决，先回放验证量级 |

**结论性立场**：把路线 B 当作「给 agent 装上短时视觉皮层之外的**数值盯盘神经**」——服务端廉价地持续看、必要时才叫醒；视觉（路线 A/C）只在证明有稳定增量后再按需补一张图。它不会把 Arena 变成 Skydive，但能把「agent 只能轮询 MCP、睡着就瞎」变成「睡着时有人替它记着胶片，异常时叫醒它，醒来能回看」。

## 9. 与现有文档的关系与参考来源

- 续作与前序：[wake-quote-stream](wake-quote-stream.md)（常驻行情流、SSE 复用、L2 3s 子集、ring、推送≠唤醒）；[wake-cost-and-dynamic-prompt](wake-cost-and-dynamic-prompt.md)（2.6 万 token 地板、lite 轮、500 次/天口径）；[random-proactive-wake](random-proactive-wake.md)（item 265 抽签/间隔/硬顶）；[live-market-screen](live-market-screen.md)（全市场批量路径与限流教训）。
- 事实依据：`docs/collection-schedule.md`、`docs/data-model.md`、`docs/event-catalog.md`、`docs/mcp-tools.md`、`docs/time-semantics.md`、`docs/trading-engine.md`、`docs/risk-control.md`、`docs/glossary.md`、`docs/architecture.md`、`docs/agent-listener.md`、`docs/changelog.md`。
- 外部来源（核实日期 2026-12-24）：
  - 一手：[OpenAI — Meet Skydive](https://openai.com/index/meet-skydive/)（2026-12-14）。
  - 未读到的官方附录：`https://deploymentsafety.openai.com/gpt-6-1-terra/skydive`（TLS 连接失败）。
  - 第三方（非官方、仅作背景，不用于参数）：codebridge-ai.com 的 Skydive 客户端拆解（2026-12-15）；folkbench.com / pitchwall.co 的实时 CUA 架构分析（2026-12-21）。
