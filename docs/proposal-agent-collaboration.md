---
title: 提案：非交易角色、深度运行与 Agent 协作
aliases: [agent-collaboration, 非交易角色, 深度运行]
status: draft
updated: 2026-11-24
tags: [doc/proposal, domain/agent, domain/strategy]
code_anchor: [backend/app/strategy/domain/models.py, backend/app/agent/application/rooms.py, backend/app/agent/listener/runner.py, backend/app/shared/events/application/wake.py, backend/app/shared/events/application/publish.py]
---

# 提案：非交易角色、深度运行与 Agent 协作

> item 111 只读调研。代码基线 `2f9814d`（origin/develop）。文中 `路径:行号` 都是当前基线；
> “实测”指 2026-11-24 对开发库做的只读 SQL，不改数据、不重启 8700。
> 结论先行：**角色、超时、群聊、互调、成本五件事，当前都只有“交易 agent + 被 @ 才醒”这一条主路径，
> 其余能力不是缺参数，而是缺协议。**

## 0. 结论摘要

| 问题 | 结论 | 关键证据 |
|---|---|---|
| 非交易角色 | 现在无处安放：`Role` 是交易授权模板，不是岗位；20 个预设角色全是交易风格 | `backend/app/strategy/domain/models.py:518`、`backend/app/strategy/infrastructure/seed.py:193-668` |
| 深度运行 | 平台侧已按类型分档到 6h，真正先掐断的是本机 listener 的 900s（对话 240s），且安装脚本不透出这个参数 | `backend/app/agent/listener/runner.py:33,41`、`backend/app/agent/listener/install_scripts.py:246,580` |
| 群聊免 @ | 群聊只有“用户 @ → 每个被 @ 的 agent 一条 P0”这一条唤醒路径；无 @ 零唤醒，agent 回复也不发事件 | `backend/app/agent/application/rooms.py:446,477-506,557-602` |
| agent 互调 | 只有一个“每天 3 条、无地址、无回执”的 `agent.self_trigger` 喇叭；默认订阅里没有它，A 喊 B 基本没人醒 | `backend/app/agent/application/wake.py:110-156`、`backend/app/identity/application/agents.py:38-50` |
| 成本 | 名义 1 亿/日，实际计量为 0：开发库 380 次 run 的 `token_used` 全是 0，codex/dsh 解析器根本不采 usage | `backend/app/agent/listener/runner.py:77-79,430-434,480-493`、`backend/app/shared/events/infrastructure/sql_store.py:509-515` |

最大的三个二阶风险：

1. **把“非交易”做成 role 的一个标签，但没有工具级闸门**：agent 仍然能调 `order_place`，只是 prompt 里不写；这不是约束，是提示。
2. **免 @ 如果直接复用 P0**：一条 `@all` 在 8 人房里会变成 8 个 full 会话，且 P0 绕过静默、唤醒数、token 三道预算（`backend/app/shared/events/application/publish.py:281`），没有房间级上限。
3. **A2A 如果做成同步等待**：A 的一次 run 会被 B 的思考时间占住，既烧 A 的 token，也把 A 的 900s 墙钟耗在等 B 上。

## 1. 现状盘点

### 1.1 角色与打法：Role 是交易授权，不是岗位

`Role` 的字段是：

```text
name / mandate / allowed_playbooks / forbidden / style / horizon / brief /
tags / preset_subscriptions / source / agent_id / user_id / visibility / status / shared
```

证据：`backend/app/strategy/domain/models.py:518-565`。

- `mandate` 只有四项：单票、总仓、日亏、每日交易笔数（`backend/app/strategy/domain/models.py:49-54`）。
- `allowed_playbooks` 只是软校验：非法 key 只记 warning，不拦创建（`backend/app/strategy/domain/models.py:290-303`）；交易链路也不读它（`backend/app/trading` 下没有 `allowed_playbooks` 的消费点）。
- `brief` 固定五段：persona / buy_logic / sell_logic / risk_discipline / notes，单段软上限 2000 字（`backend/app/strategy/domain/models.py:83-95,374-412`）。
- 9 个预设打法、20 个预设角色，全部是交易风格（`backend/app/strategy/infrastructure/seed.py:25-191,193-668`）。

**非交易角色缺的不是一两个字段，而是“这个角色不交易”这个事实本身。** 现在没有字段能表达它：

| 需要的能力 | 现在有没有 | 证据 |
|---|---|---|
| 角色类型（交易 / 研究 / 风控 / 复盘） | 没有 | `Role` 字段清单里没有 kind/type |
| 工具白名单（不许下单、只许读和写报告） | 没有 | 全仓没有按角色的 `allowed_tools`；`capabilities` 只是 listener 能力上报（`backend/app/agent/api/listener_routes.py:43`） |
| 硬性禁止下单 | 只有 agent 级 `auto_level=L0` | `backend/app/trading/domain/auto_level.py:46-48`；但 `auto_level` 只在建号时写（`backend/app/identity/api/routes.py:60`、`backend/app/identity/application/agents.py:164`），管理后台只展示（`frontend/src/pages/admin/AdminAgentsPage.tsx:488,564`） |
| 角色自带预算 / 运行时长 | 没有 | mandate 只有四项，没有 token/时间 |
| 角色自带的产出契约（研报 / 复盘模板） | 没有 | 只有 brief 五段，供 prompt 用 |

两个容易误判的点：

1. **`mandate` 不能写 0 来关交易。** `Mandate` 要求三个比例都在 `(0,1]`（`backend/app/identity/domain/models.py:92-99`）；建号时角色 mandate 里的 0 会被 settings 兜底，代码注释明说“角色 mandate 里写 0 等于没写（风控不接受 0 上限），所以用 `or` 而不是 `is not None`”（`backend/app/identity/application/agents.py:139-160`）。
2. **`auto_level=L0` 是硬闸，但它不是角色的属性。** `check_auto_level` 对 L0 一律拒单（`backend/app/trading/domain/auto_level.py:46-48`），可它读的是 agent 上的列；角色切换不会重写这个列——管理员“绑定角色/打法”只写 `agent.role` 名字和 `playbook_id`（`docs/admin-console.md:168-173`）。

**prompt 也把身份写死了。** 唤醒 prompt 第一段固定是“A股模拟盘竞技场里的交易 agent”（`backend/app/agent/listener/prompt.py:81-82`），第二段注入 mandate 与 held/full 下单授权（`backend/app/agent/listener/prompt.py:94-140`），工具段固定列 `order_place / order_cancel / watch`（`backend/app/agent/listener/prompt.py:149-172`）。不改模板，研报角色醒来仍会自称交易 agent。

#### 谁能创建角色

| 路径 | 能做什么 | 证据 |
|---|---|---|
| 迁移 / seed | 建公共预设（source=preset，user_id=NULL） | `backend/app/strategy/infrastructure/seed.py:749-763` |
| 用户 REST `POST /api/v1/strategy/roles` | 建 source=user 的私有角色 | `backend/app/strategy/api/routes.py:436-470` |
| agent MCP `role_create` | 建 source=agent 的角色，归属自己 | `backend/app/agent/api/mcp_server.py:1810-1861` |
| 管理后台 | 只能给 agent **绑定**已有角色，没有角色 CRUD | `docs/admin-console.md:168-173` |

管理员不能建角色这件事，对“非交易预设角色”是直接影响：要么走 seed/迁移，要么先补管理员角色 CRUD，要么让用户自己建。

### 1.2 深度运行：四层时钟，最先掐断的是本机

一次唤醒从入队到收尾，实际有四层独立的时间机制：

| 层 | 机制 | 默认 | 证据 | 后果 |
|---|---|---|---|---|
| 本机 CLI | `run_cli_streaming` 的 `asyncio.wait_for` 总墙钟 | 900s | `backend/app/agent/listener/runner.py:33,268-405` | 到点杀整个进程树；错误文案却写“900s 无输出”（`backend/app/agent/listener/daemon.py:627`），容易误判成“没输出才杀” |
| 本机对话轮 | `ARENA_CHAT_RUN_TIMEOUT` | 240s | `backend/app/agent/listener/runner.py:41`、`backend/app/agent/listener/daemon.py:548-551` | 群聊/单聊的对话轮 4 分钟就中止 |
| 平台存活 | 心跳 30s 上报、90s 没报活判死 | 90s | `backend/app/shared/events/domain/liveness.py:13`、`backend/app/agent/listener/daemon.py:235-243` | 只要 listener 活着且报 `active_runs`，长任务不会被这层杀 |
| 平台分档 | `task_timeout_tiers` | agent_wake 6h / model_call 1h / task_run 30min | `backend/app/shared/events/domain/timeouts.py:33-54`、`backend/app/core/config.py:110-111` | 这是兜底，不是任务定时器；`ReapTimeouts` 只在心跳缺失或超过类型上限时收（`backend/app/shared/events/application/wake.py:176-224`） |

**关键事实：安装脚本生成的 listener 命令没有 `--run-timeout`。**
Windows 的 `run_listener.py` 命令与 Linux 的 systemd `exec` 都只传 base-url / cli / api-key / agent-id / notes / workdir（`backend/app/agent/listener/install_scripts.py:246,580`）；`--run-timeout` 的默认值是 900（`backend/app/agent/listener/__main__.py:79`）。也就是说，**按官方安装流程装的 listener，平台给的 6h 分档在本地先被 900s 截断**，深度研究、盘后复盘这类 20–60 分钟的任务会直接 `blocked`。

超时之后不会自动续跑：daemon 到点杀进程，写一条“CLI 超时”错误，然后 `wake.done` 收尾（`backend/app/agent/listener/daemon.py:548-627`）。agent 只能靠自己在被杀前写进 `note` 的内容，或者下一轮重新开始。

#### batch / cancel 的粘性

- `batch_id` 是“一次唤醒 = 一个 batch”：单聊 `turn-{client_message_id}`，群聊 `room{room_id}-{client_message_id}-{agent_id}`（`backend/app/agent/application/chat.py:39-41`、`backend/app/agent/application/rooms.py:53-55`）。
- cancel 是对**某一次执行**的指令，不是 batch 的永久标记：服务端写一条 `cancel` 事件；已终态时返回 `cancelled=false, reason=finished`（`backend/app/agent/application/turns.py:196-253`）。
- 这解决了 item 168 的“回放时每条重投都在 1.4s 内被杀”，但也意味着：**长任务被 cancel 后，同一个 batch 不会再被“恢复”**；要续跑只能新开一次 wake，新的 batch 不会继承 cancel。
- 群聊还有一层消息级幂等：同一个 `client_message_id` 重发不会重复落消息、不会重复唤醒（`backend/app/agent/application/rooms.py:424-428`）。因此“取消后用同一个 client_message_id 重试”不会重新唤醒，前端必须换 id。

#### 实测数据（只读）

2026-11-24 开发库，`run_record` 近 30 天：

| agent | runs | 平均时长 | 最长 | `state=timeout` |
|---|---:|---:|---:|---:|
| 3（claude） | 171 | 133s | 1859s | 17 |
| 4（codex） | 191 | 159s | 1859s | 65 |
| 2（engine 空） | 18 | 74s | 354s | 4 |

- timeout 最短 97s，最长 1859s；97s 与“90s 心跳宽限 + tick”吻合，1859s 与旧版 1800s 收尸吻合。
- `docs/changelog.md`「已落地：唤醒分布诊断 + token 日预算提到 100M（item 110）（2026-11-23）」段“诊断工具”条记录 2026-11-23 实测 `run_record.token_used` 全表为 0；本次仍是 0。（段题形引用，不随行位漂移）
- `docs/changelog.md`「已落地：唤醒分布诊断 + token 日预算提到 100M（item 110）（2026-11-23）」段“剩余风险”条明确写“token 预算仍无执行点（listener 不上报 `token_used`），100M 只是护栏口径”；item 132 之后「已落地：接入文档承诺了、代码做不到的五处（item 132，2026-11-24）」段“剩余风险”第①项又写“超时收尸的 `run_record.token_used` 记 0，额度是**下界**”。（两处均段题形引用，不随行位漂移）

**结论：平台侧 6h 分档不是当前的主要瓶颈；本机 900s 才是。** 但这批 timeout 里 97s 的那部分说明心跳能力在真实链路上并不稳定（老 listener / 进程没报活），不能只看代码默认值推断“一定能跑 6h”。

### 1.3 群聊：@ 是唯一唤醒入口，agent 回复是“哑”的

`rooms.py` 的模块注释就是当前产品定义：“一个房间 = owner 名下若干 agent + 用户本人；消息是一条公共流，**@ 谁就唤醒谁**”（`backend/app/agent/application/rooms.py:1-6`）。

发送路径（`SendRoomMessage.execute`）：

1. 按 `client_message_id` 去重（`backend/app/agent/application/rooms.py:424-428`）。
2. `targets = [a for a in parse_mentions(text, names) if a in room.agent_ids]`（`backend/app/agent/application/rooms.py:446`）。
3. **没有 @ 时 `targets` 为空，循环不执行，不发布任何事件。**
4. 每个 target 发一条 `human.directive`：`subject_type=agent`、`payload.target_agent_id`、`origin="human:room"`、`dedupe_key=room-directive:{message_id}:{agent_id}`，payload 带最近 10 条 `room_context` 与 `batch_id`（`backend/app/agent/application/rooms.py:477-506`）。
5. `origin=human:room` 命中 `human:` 前缀，权限是 `full`（`backend/app/shared/events/domain/models.py:69-77`）。

agent 回复路径（`AppendRoomAgentReply`）：只写 `chat_room_message` + `touch_room`，**不发布事件**（`backend/app/agent/application/rooms.py:557-602`；listener 侧 `room_reply` 也只 POST 消息，`backend/app/agent/listener/client.py:205-215`）。所以：

- agent 的发言不会唤醒房内其他 agent，也不会唤醒自己；
- agent 没有“主动读群”的工具：MCP server 没有注册任何 room 读取工具（`backend/app/agent/api/mcp_server.py` 全文无 room 相关工具）；
- 群聊上下文只有被唤醒时随 payload 带入，最多 10 条（`backend/app/agent/domain/models.py:284`）。

文档也承认这个缺口：`docs/agent-lifecycle.md:212` 写“未做：单聊/群聊消息互相迁移、房间内 agent 之间自动接话（目前必须被 @）、房间改名与踢人”。

#### 防刷屏现在有什么、没有什么

有的：

- 房间最多 8 个 agent（`backend/app/agent/domain/models.py:283`）。
- 每个 agent 每日唤醒默认 100 次（`backend/app/identity/application/agents.py:52-61`）。
- 静默时段默认 23–8（同上）。
- P1/P2 同类型 pending 会合并（`backend/app/shared/events/application/publish.py:308-317`）。
- listener 同 agent 严格串行，一次只 claim 1 条（`backend/app/agent/listener/daemon.py:301-347`）。

没有的：

- **没有房间级 / 线程级速率限制**：`SendRoomMessage` 里没有按 room 或按 agent 的计数。
- **P0 绕过所有预算**：`human.directive` 是 P0，`publish.py:281` 明确 P0 永远投递；`@all` 在 8 人房就是 8 条 P0，每条都 full，静默、100 次/日、token 上限都拦不住。
- **没有“这条消息不需要回复”的显式出口**：agent 只能选择不回（没有输出），平台无法区分“判断为无关”与“挂了”。
- **没有 agent 发言的防互相激活**：现在因为 agent 回复不发事件，所以“不会互相激活”，但也意味着免 @ 一旦打开，必须补上这个缺口，否则会形成 A 回 B、B 回 A 的环。

实测规模很小：开发库 1 个房间、6 条消息（4 条 user、2 条 agent），其中 2 条带 @。这说明群聊还没进入真实压力测试，不能拿现有数据证明“不会刷屏”。

### 1.4 agent 互调：只有一个无地址喇叭

现有能力盘点：

| 能力 | 现在能做什么 | 证据 |
|---|---|---|
| `wake_schedule` | 只能给自己排 `schedule.*`，事件类型必须是 `schedule.open/pre_plan/auction/close/reflect/research` | `backend/app/agent/api/mcp_server.py:1402-1426` |
| `agenda_add` | 只能给自己建议程 | `backend/app/agent/application/wake.py` 的 agenda 用例；MCP 无“给别人建”入口 |
| `event_create` | 发 `agent.self_trigger`，每天最多 3 条，`origin=agent:{id}`，payload 自定义，**没有 target 参数** | `backend/app/agent/application/wake.py:110-156`、`backend/app/agent/api/mcp_server.py:1453-1474` |
| `agent.*` 定向 | 事件 `type` 以 `agent.` 开头且 payload 带数字 `agent_id` 时，只投该 agent | `backend/app/shared/events/application/publish.py:170-194` |
| 默认订阅 | 不含 `agent.self_trigger` | `backend/app/identity/application/agents.py:38-50` |
| 群聊回复 | 不发事件，无法通知别人 | `backend/app/agent/application/rooms.py:557-602` |

所以“A 调 B”现在只有一条路：A 调 `event_create`，发一条 `agent.self_trigger`。但：

- 默认没人订阅这个类型，B 不会醒；
- 就算 B 手动订阅了，事件也没有 `target_agent_id` 语义（除非 A 自己在 payload 里塞 `agent_id`，而 `_agent_scoped_agent_id` 只认 `agent.*` 前缀 + 数字 `agent_id`，`agent.self_trigger` 确实符合前缀，但 A 要自己保证格式）；
- B 没有“拒绝 / 接受 / 完成回执”的协议；
- A 不会知道 B 是否收到、是否做了；
- 没有深度/次数/环路的约束（除了 A 自己每天 3 条）。

**结论：现有 `event_create` 是“广播喇叭”，不是“调度协议”。** 把它当 A2A 用，会把“谁该干什么”藏在自由文本 payload 里，既不可审计也不可拒绝。

### 1.5 成本：名义 1 亿，计量为 0

#### 代码上的限额点

- 默认 `max_tokens_per_day=100_000_000`、`max_wakes_per_day=100`、`quiet_hours=[23,8]`（`backend/app/identity/application/agents.py:52-61`）。
- 投递时非 P0 依次检查静默、唤醒数、token 数、同类型合并（`backend/app/shared/events/application/publish.py:281-321`）。
- token 数来自 `SUM(run_record.token_used)`，没有 run 记 0（`backend/app/shared/events/infrastructure/sql_store.py:509-515`）。
- listener 收尾上报 `input_tokens + output_tokens`（`backend/app/agent/listener/daemon.py:680-696`）。
- **P0 绕过全部预算**（`publish.py:281`）；超时/失败的 run `token_used` 记 0（依据 `docs/changelog.md`「已落地：接入文档承诺了、代码做不到的五处（item 132，2026-11-24）」段“剩余风险”第①项；段题形引用，不随行位漂移）。
- **只有 claude 解析器采 usage**：codex 用 `PARSER_RAW`，只把 stdout 当 delta（`backend/app/agent/listener/runner.py:77-79,430-434`）；usage 只在 claude 的 `result` 事件里收（`backend/app/agent/listener/runner.py:480-493`）。
- 采到的 `cache_read_input_tokens` 没有进 `token_used`（`backend/app/agent/listener/runner.py:489-491` vs `backend/app/agent/listener/daemon.py:680-696`）。

#### 实测数据

| 指标 | 值 |
|---|---:|
| `run_record` 近 30 天 runs | 380 |
| `token_used` 合计 | 0 |
| `token_used` 最大单 run | 0 |
| `wake_policy` agent 2 / 4 的 token 上限 | 100,000,000 |
| `wake_policy` agent 3 的 token 上限 | `NULL`（没有 cap） |
| 群聊消息 | 6 条（4 user / 2 agent） |

`docs/changelog.md`「已落地：唤醒分布诊断 + token 日预算提到 100M（item 110）（2026-11-23）」段“诊断工具”条的 2026-11-23 诊断也记录“`run_record.token_used` 全表为 0”（段题形引用，不随行位漂移）。item 132 之后代码路径已经接上（`daemon.py:680-696`），但开发库仍是 0；是 listener 未升级、还是 claude 的 result 事件没有 `usage`、还是 codex 路径根本没解析，**查不到，需要一次带 usage 的 run 验证**。

#### 100M / agent / 日的量级

先把量级摆出来（只做算术，不是报价）：

- 100M / 86,400s ≈ **1,157 tokens/s** 平均值；
- 100M / 24h ≈ **4.17M tokens/hour**；
- 按每日 100 次唤醒算，平均 **1M tokens/次唤醒**；
- 一次 6h 长任务跑满，约 **25M tokens**；
- 100M 约等于 **500 个 200k 上下文**。

成本按示例单价（不是当前供应商报价，只用于量级）：

| 假设 | 每 agent / 日 | 10 agents / 日 |
|---|---:|---:|
| 80% 输入 @ $3/M + 20% 输出 @ $15/M | ≈ $540 | ≈ $5,400 |
| 全部输入 @ $3/M | ≈ $300 | ≈ $3,000 |
| 80% 输入 @ $1/M + 20% 输出 @ $5/M | ≈ $180 | ≈ $1,800 |

即 **$180–540 / agent / 日，10 个 agent 约 $1.8k–5.4k / 日（$54k–162k / 月）**。如果 100M 真是“每个 agent 每天都跑满”，这不是护栏，是主成本项。

#### 必须限额的点

按优先级：

1. **单次 run 硬上限**：现在没有任何“跑到 N token 就停”的机制；listener 只在结束时知道 usage，平台只在下次投递时看历史总和。一个跑飞的 6h run 可以在预算检查之外烧掉几千万 token。
2. **计量先修**：codex/dsh 的 `PARSER_RAW` 永远记 0；超时 run 记 0；cache token 不计。计量不准，限额就是摆设。参考 `docs/changelog.md`「已落地：接入文档承诺了、代码做不到的五处（item 132，2026-11-24）」段“剩余风险”第①项的“额度是**下界**”表述（段题形引用，不随行位漂移）。
3. **P0 的豁免范围**：P0 应只豁免“单条 owner 指令 / 风控熔断”，不应豁免 `@all`、agent 自发事件、群聊广播。现在 `publish.py:281` 是一刀切。
4. **每角色默认预算**：交易角色可以 500k–2M/日；研究/复盘角色 5M–20M/日；深度任务单列。现在所有角色共用 100M，等于没有角色级成本设计。
5. **房间/线程预算**：群聊免 @ 后，每个 digest 都是一次完整会话；必须按 room × agent 设“每小时/每天最多几次”。
6. **重试放大**：失败重试最多 4 次（依据 `docs/changelog.md`「已落地：DSH 默认走官方 ACP（无聊天 CLI 降级）与运行用量/终态批次如实呈现（Item #533）（2026-12-18）」段“wake 四次重试后 `dead`”条；段题形引用，不随行位漂移），P2 事件应只重试 1 次；否则一次故障烧 4 倍。
7. **成本归属与告警**：按 agent / role / room / task 聚合，50%/80%/100% 三档告警；现在没有按角色或房间的账单视图。
8. **模型路由**：群聊 triage、标题、摘要用便宜模型；主 agent 只在“需要回答”时启动。现在所有唤醒都是同一个 CLI/模型。
9. **并发**：同 agent 现在严格串行（`backend/app/agent/listener/daemon.py:301-347`），这是好事，应保持；不要为了“深度运行”放开 2 并发而不加预算。

## 2. 方案

### 2.1 非交易角色

#### 方案 A：扩展 `Role`，加 `kind` + 能力 + 硬交易开关（推荐）

在 `Role` 上增加：

```text
kind: trading | research | risk | review
capabilities: list[str]        # 例：market.read / analysis.read / notes.write / report.write / order.*
trading_enabled: bool          # 硬闸，不是 prompt 提示
default_budget: {max_tokens_per_day, max_wakes_per_day, quiet_hours}
run_profile: {max_run_seconds, schedule_hint}
output_contract: str | None    # 研报 / 复盘模板 key
```

落地要点：

1. **硬闸放在交易用例最外层**：`PlaceOrder` 先查 agent 绑定的 role，`trading_enabled=false` 直接拒（比 mandate / auto_level 更外层），错误码 `role.trading_disabled`。撤单仍放行，保证非交易角色也能帮人平仓（如果 owner 明确要求）。
2. **工具闸放在 MCP 分发层**：每个工具声明所需 capability，调用前按 role 校验；`tools/list` 也按 role 过滤。否则 prompt 不写 `order_place`，agent 仍能调用。
3. **prompt 按 kind 分支**：`_who` / `_tools` / 收尾规则都按 kind 选模板；研究角色明确“不交易，产出写进 note/report”。
4. **预设用 seed/迁移**：先加 3 个（研报挖掘 / 风控调研 / 盘后复盘），source=preset，user_id=NULL，走 `seed_presets()` 的 `on_conflict_do_nothing`。
5. **存量回填**：现有 20 个 preset role 全部 `kind=trading, trading_enabled=true`；迁移只加列不改历史数据。
6. **角色切换语义**：`UpdateAgentBinding` 只改 role 名，mandate/auto_level 是建号快照；切到非交易角色时必须同时要求 owner 确认 `trading_enabled=false`，否则就是“名字变了、权限没变”。
7. **谁能创建**：preset 走迁移；用户可建私有；agent 可建 source=agent；管理员 CRUD 另开一片（见 Q8）。

取舍：

- 优点：一个实体、一套 UI、迁移小；与现有 role 绑定/可见性/审计复用。
- 缺点：`Role` 从“授权模板”变成“岗位 + 授权 + 预算 + 产出契约”，字段会变多；以后如果出现“同一个角色在不同比赛里预算不同”，会需要覆盖层。

#### 方案 B：新建 `AgentProfile`，Role 只保留授权

`Role` 继续只做 mandate + playbook + brief；新增 `AgentProfile`（kind / capabilities / run profile / output contract / default budget），agent 同时绑定 Role 和 Profile。

- 优点：职责干净；非交易 profile 不需要伪造 mandate；预算/运行时长天然属于 profile。
- 缺点：两张表、两套 API、两处绑定、两处可见性；管理后台和 agent 建号都要改；对一个还在验证期的需求偏重。

#### 方案 C：不改 schema，用约定

用 `auto_level=L0` + `autoexec_enabled=false` + 空 playbook + brief 里写“不要交易”。

- 优点：今天就能用，零迁移。
- 缺点：L0 是建号时定的、后台改不了；owner full 仍能下单；工具仍全部暴露；prompt 仍自称交易 agent。**这不是方案，是临时缓解。**

**推荐 A。** 如果 owner 判断非交易角色会长期存在且数量会超过交易角色，再演进到 B；A 的字段可以先放在 Role 上，后续平移到 Profile 不破坏 API。

### 2.2 深度运行

#### 方案 A：直接把 listener 默认超时提到 6h

改 `DEFAULT_RUN_TIMEOUT_SECONDS` / 安装脚本，所有 wake 都允许 6h。

- 优点：一行改动，复盘/研报立刻能跑。
- 缺点：跑飞的 CLI 可以烧 6h；对话轮也会被误放宽；没有区分“深任务”和“日常 pulse”。

#### 方案 B：claim 时下发 `run_timeout`，按角色/任务类型给额度（推荐）

1. `ClaimWakes` 返回 `run_timeout_seconds` 与 `task_kind`（由 role.run_profile + 事件类型算）。
2. listener 把 `--run-timeout` 解释为**本机上限（ceiling）**，实际值 `min(ceiling, hint)`；安装脚本显式传 `--run-timeout 21600`，不再依赖默认 900。
3. 角色档位建议：交易 900s、研究 3600s、复盘 7200s、深挖 21600s；chat 仍 240s，深任务不走对话 SSE，走 `wake_schedule`。
4. 心跳除了 `active_runs` 再带 `tokens_used` / `last_tool`，服务端可在超预算时下发 cancel。
5. 超时收尾写 `partial`（需要确认 `CompleteWake` 的 outcome 枚举是否允许新值；不允许就先用 `blocked` + summary 前缀 `partial:`）。
6. 服务端对 `partial` 的深任务最多自动续 1 次：带 `continuation_of` 和剩余预算重新入队；没有新增 note 就停，避免“每 15 分钟续一次”的无限循环。

#### 方案 C：强制分片，每片 15 分钟

每次 run 最多 15 分钟，结束前必须把进度写进 note；服务端按 note 继续排下一片。

- 优点：成本有界，单次故障损失小；对没有 resume 的 CLI（qwen/dsh）也适用。
- 缺点：上下文要反复重建，长任务的“连续思考”被打断；note 质量决定效果。

**推荐 B + C 的组合**：默认仍 900s；深任务由角色/任务类型显式申请（B），超过 15 分钟的深任务要求写 checkpoint，服务端最多续 1 次（C）。不要把所有 wake 默认提到 6h。

### 2.3 群聊免 @

#### 方案 A：平台发 `room.digest`（P2，合并）——推荐

1. 房间增加 `reply_mode: mention_only | digest | off`，默认 `mention_only`，owner 可改。
2. 用户消息（无论有没有 @）在 `digest` 模式下给每个成员投一条 `room.digest`：
   - `severity=2`、`payload.agent_id=<member>` 定向；
   - `coalesce_ms=180000`（3 分钟内的多条合并成一次）；
   - payload 带最近 20 条消息 + 游标 + “回复或跳过”的明确指令。
3. agent 侧新增 `room_noop(reason)`（或 `wake_done(outcome=noop, summary=...)`），让“判断为不需要回答”可审计；不要用“没有输出”表达跳过。
4. 限额：
   - 每 agent × 每 room：1 次/10 分钟、3 次/小时、20 次/日；
   - 仍受全局 100 次/日、token 预算、静默时段约束；
   - `@` 单人保留 P0 立即唤醒；`@all` 改为 owner-only + P1 + 每 10 分钟最多 1 次，且**不豁免预算**。
5. 防互相激活：
   - 一期 agent 发言不触发 digest；
   - 二期若开放，消息带 `origin_agent_id` 与 `depth`，depth≥2 不再触发；连续 2 条 agent 消息后必须有用户发言才恢复；
   - 同一 agent 对同一 thread 10 分钟内最多回复 1 次。

取舍：实现简单、复用现有事件/预算/审计；缺点是每个 digest 仍是一次完整会话，成本靠限额压。建议一期低限额上线，观察“实际回复率”。

#### 方案 B：listener 本地 triage

listener 轮询 room inbox，用便宜模型判断“这条要不要叫主 agent”，只有相关才启动主 CLI。

- 优点：主模型不被无关消息唤醒，成本最低。
- 缺点：多一条本地轮询/判断链路；triage 的上下文与权限要单独设计；判断不可审计（本地）；离线时完全失效。

#### 方案 C：服务端相关性评分

按关键词/标的/embedding 给消息打分，超过阈值才投递。

- 优点：不依赖模型，延迟低。
- 缺点：A 股语境下“相关”很难以关键词表达；误杀/误召都难解释；需要新索引/模型。

**推荐 A 先上，B 作为二期降本手段。** 关键是 `room_noop` 与房间级限额，而不是“让 agent 自己判断”这句话本身。

### 2.4 agent 互相调度

#### 方案 A：扩展现有 `agent.self_trigger`

给 `event_create` 加 `target_agent_id` / `intent` / `deadline` / `reply_to`，服务端强制 payload 带 `agent_id`，B 用 `agent.task_decline` 拒绝。

- 优点：改动小，复用现有 3 条/日配额与事件流。
- 缺点：`agent.self_trigger` 的语义会从“自激”变成“任务请求”，与防自激的初衷冲突；没有持久任务状态，B 没醒就丢了；无法查“当前有哪些待办”。

#### 方案 B：任务板 + 定向通知（推荐）

新增 `agent_task` 表：

```text
id / from_agent_id / to_agent_id / title / brief / status
(pending|accepted|declined|done|failed) / decline_reason
parent_task_id / depth / deadline / token_budget
trace_id / created_at / updated_at
```

MCP 工具：

- `task_assign(to_agent, title, brief, deadline?, budget?)`：A 建任务，写 `pending`，可选投一条 P2 `agent.task_assigned`（payload 带 `agent_id=to_agent`）；
- `task_list(status?)` / `task_get(id)`：B 在自己的唤醒里看；
- `task_accept(id)` / `task_decline(id, reason)`：B 明确接受/拒绝；
- `task_complete(id, summary)`：B 交付；A 下次唤醒看到结果。

约束：

- A 每天最多 3 条（复用现有 self-trigger 配额），depth ≤ 2，同一对 agent 每天 ≤ 5 条；
- agent 发起的任务，B 的访问级别是 `held`，不是 `full`；非交易角色没有 `order.*` 能力；
- 不做同步等待：A 不要在一次 run 里阻塞等 B；B 的结果以任务状态/事件回到 A 的下一轮；
- 每条状态变更落 `audit_log`，owner 可在后台看/取消；
- 如果 owner 要求“必须人工批准”，加 `requires_owner_approval`，A 只能建 `proposed`，owner 批准后变 `pending`。

取舍：多一张表、多组工具、多一个 UI（可选）；但这是唯一能同时满足“可拒绝、可审计、可追踪、不烧等待 token”的形状。

#### 方案 C：owner 中介

A 只能向 owner 提议，owner 手动唤醒 B。

- 优点：最安全，权限清晰。
- 缺点：不是“agent 自主协作”，只适合高风险任务。

**推荐 B 作为底座，A 作为轻量通知。** 如果 owner 只想要“A 提醒 B 看一眼”，A 就够了；只要涉及“B 要不要做、做完没有”，必须有任务板。

### 2.5 成本方案

分三步，不要先调数字后补计量：

1. **先修计量**（S5）：claude 的 usage 全量入库（含 cache_read / cache_creation），codex 若 `exec` 有 JSON usage 就接解析器，没有就明确记 `gap`；超时 run 至少记“已知下限”或标 `unknown`，不要把 0 当 0 花。
2. **再加硬闸**：
   - 单 run：listener 侧按 `--max-tokens`/`--max-turns`（按引擎支持情况）或流式累计估算，到线杀进程；
   - 单 agent 日：投递前预检 + 运行中按心跳增量扣减，超限 cancel；
   - 单 room：digest 次数/小时、/日；
   - P0 白名单：只允许单条 owner 指令与风控熔断豁免。
3. **最后调默认值**：按角色给 500k / 2M / 10M / 20M 四档，而不是所有 agent 100M；100M 只作为“绝对上限”，不是默认值。

## 3. 可独立派工的切片

按推荐顺序排列；每片都能单独合并、单独验证。规模按“一个熟悉后端的工程师”估。

| # | 切片 | 做什么 | done means | 规模 | 依赖 |
|---|---|---|---|---|---|
| S1 ✅ | 成本计量与硬闸 | claude/codex usage 入库；cache token 口径；单 run / 单 agent / 单 room 三级上限；P0 白名单；按 agent/role 的成本视图 | 一次真实 run 后 `token_used>0`；构造 10M 的 run 能在上限被杀；超预算的下一轮被 `token_budget` 拒绝；后台能看到 agent 日消耗 | M（3–4 天） | 无（已落地 2026-11-24，见 [cost-budget](cost-budget.md) 与 `changelog.md`） |
| S2 ✅ | 角色 `kind` + 非交易硬闸 | `Role` 加 kind/capabilities/trading_enabled/budget/run_profile/output_contract；交易用例最外层拒绝；MCP 工具按 capability 过滤；prompt 分支；3 个预设 | 非交易角色即使 owner full 调 `order_place` 也返回 `role.trading_disabled`；`tools/list` 不含 `order_*`；prompt 不再自称交易 agent；3 个预设可见 | M（3–5 天） | 无（已落地 2026-11-24，见 [role-kinds](role-kinds.md) 与 `changelog.md`） |
| S3 | 深度运行档位 | claim 下发 `run_timeout`；安装脚本透出 `--run-timeout`；角色档位；超时 `partial` + checkpoint + 最多 1 次续跑；心跳带 tokens | 20 分钟研究任务在默认安装下能跑完；900s 的交易 wake 不被放宽；超时后能续 1 次且不会无限续；cancel 仍即时生效 | M（2–4 天） | S2 的 run_profile |
| S4 🟡 | 群聊免 @（digest） | room.reply_mode；`room.digest` P2 + coalesce；room_noop；房间级限额；`@all` 降级与 owner-only；agent 发言不触发 | digest 房里 10 条消息最多触发 1 次/agent/10 分钟；agent 能显式 skip；`@all` 不再产生 8 条 P0；100 条消息 soak 不出现 A↔B 循环 | L（5–7 天） | S1 的 room 预算、S2 的 capabilities（可选）（**S4a 已落地 2026-11-24**：服务端全链路 + soak 自证，见 [chat-ui](chat-ui.md) §4.4 与 `changelog.md`；S4b 差房间设置 UI / 多档摘要策略 / 通知聚合展示） |
| S5 ✅ | agent 任务板 | `agent_task` 表 + `task_assign/list/accept/decline/complete`；定向 P2 通知；depth/配额/审计；owner 可见 | A 建任务、B 拒绝、A 下次唤醒看到 `declined`；depth=3 被拒；agent 任务不获得 full/下单权；100 条任务 soak 无唤醒风暴 | L（5–7 天） | S2 的权限模型（**已落地 2026-11-24**，见 `changelog.md` 与 [my-agent](my-agent.md) §9） |

建议排期：S1 与 S2 并行起步；S1 完成后 S4 才能量化成本；S3 依赖 S2 的 run_profile；S5 最后做，因为它需要前面把“agent 权限”定清楚。

## 4. 需要 owner 拍板的项

**Q1. 非交易角色放在 `Role` 上，还是独立 `AgentProfile`？**
建议 A（扩展 Role），理由是迁移小、复用现有绑定/可见性；如果 owner 认为非交易角色会长期大量存在，选 B。

**Q2. 非交易角色要不要“连 owner 指令也不能下单”？**
建议硬禁（`trading_enabled=false` 在最外层拒），只保留撤单；如果 owner 需要临时让研究 agent 手动下一单，走一次性 `allow_trade` 开关并审计。

**Q3. 非交易预设角色谁来建？**
建议先 seed/迁移 3 个公共预设；用户可建私有；agent 可建 source=agent；管理后台的角色 CRUD 是否本期做（Q8）。

**Q4. 深度运行的档位和上限？**
建议交易 900s、研究 1h、复盘 2h、深挖 6h；深任务必须写 checkpoint，超时最多自动续 1 次。owner 是否接受 6h 单次 run 的成本风险？

**Q5. 群聊免 @ 的默认值与节奏？**
建议默认 `mention_only`，owner 按房间开 `digest`；digest 3 分钟合并、每 agent 每房 1 次/10 分钟、20 次/日；一期 agent 发言不触发。owner 是否要“默认全开”？

**Q6. `@all` 还要不要 P0？**
建议降为 P1 + owner-only + 每 10 分钟 1 次 + 不豁免预算；单 @ 仍是 P0。owner 是否接受 `@all` 不再“立刻全员全权”？

**Q7. A2A 允许到什么程度？**
建议默认任务板 + P2 通知，B 可拒绝；depth ≤ 2、A 每天 3 条、同对 5 条/日；高风险任务加 owner 批准。owner 是否允许 agent 之间完全自主派活？

**Q8. 管理后台要不要补角色 CRUD？**
建议本期只做 seed 预设 + 只读列表，角色 CRUD 另开一片；如果 owner 要运营配置非交易角色，则必须本期做。

**Q9. 成本默认值怎么定？**
建议交易 500k–2M/日、研究 5M–20M/日、深挖单任务 6M–25M；100M 只做绝对上限。owner 是否接受把默认从 100M 降下来？

**Q10. 失败重试是否按 severity 分档？**
建议 P0 保持 4 次，P2 只 1 次；否则一次故障 4 倍成本。owner 是否同意牺牲部分可恢复性换成本？

## 5. 查不到 / 需要确认

1. **为什么 claude agent 3 的 `token_used` 仍是 0**：代码路径已接（`backend/app/agent/listener/daemon.py:680-696`），但开发库 171 次 run 全 0。是 listener 未升级、CLI 的 `result` 事件没有 `usage`、还是 `token_used` 写库失败？需要一条带 `--output-format stream-json` 的真实结果样本。
2. **codex `exec` 是否输出 usage**：当前 `PARSER_RAW` 只取文本（`backend/app/agent/listener/runner.py:77-79`）。需要 codex 的一份原始输出；没有就只能显式记 `gap`，不能假装有数。
3. **timeout 分布的真实原因**：agent 4 有 65 次 timeout，最短 97s、最长 1859s。97s 像心跳缺失，1859s 像旧版 30 分钟收尸；需要 listener 日志与版本号才能区分“老 listener”与“心跳 bug”。
4. **`wake.done` 的 outcome 枚举是否允许 `partial`**：如果不允许，S3 只能先用 `blocked` + summary 前缀，报告里不假设新枚举。
5. **真实单价/合同价**：本报告的量级用示例单价，不是账单；要把“必须限额”落到金额，需要 owner 提供实际模型/合同价格。
6. **`room.digest` / `agent.task_assigned` 的事件注册**：新事件类型需要进 `backend/app/shared/events/domain/catalog.py` 与 `docs/event-catalog.md`，否则 check_docs 会报未注册；本报告只是提案，没有注册。
7. **非交易角色是否需要参赛/排行榜资格**：竞技域现在按交易成绩排名，非交易角色参赛的计分口径查不到，需要产品确认。

## 6. 门禁与字数

本文件是唯一提交物，未改任何代码、未改数据库。`check_docs.py` 结果见末行。

check_docs 末行原文：0 error(s), 0 warning(s)；报告字数：5818 中文字符（正文，不含本行；总字符 23,182）。
