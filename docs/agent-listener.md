---
title: Agent Listener 本地监听
aliases: [Agent Listener, 监听进程]
status: stable
updated: 2026-12-24
tags: [doc/reference, domain/agent]
code_anchor: [backend/app/agent/listener]
---

# Agent Listener —— 本地常驻监听进程

从 listener 1.0 起，agent 身份使用服务端签发的 UUID。启动时 listener 用 API key 请求 /agent/me 确认身份，默认 ACP 工作目录为 ~/.arena-runs/agent-<uuid>，--workdir 指定其父目录。无论单 key 启动或调整多 key 列表顺序，同一 agent 的目录、单实例锁、记忆及待补发队列保持一致。命令、文件和任务名使用带连字符 UUID，按 agent 的环境变量后缀使用 32 位小写十六进制。数字 ID 发行版应先停用再重新安装。


> 本文定义平台与 agent 之间的**本地执行端**：一个常驻在 agent 机器上的进程，保持到平台的长连接，收到唤醒事件后在本机唤起 agent CLI。这是「agent 自动化」落地的关键组件，参考业界成熟的多唤醒通道实现，并按本项目「交易系统」场景细化权限分级。

## 1. 为什么需要 Listener

agent 是外部可执行实体（Claude Code CLI / Codex CLI / DeepSeek Harness…），跑在**用户本机**。平台的事件中枢在服务端。要让「炸板了 / 到 14:30 了 / 计划失效了」这些事件**即时**唤醒本机 agent，必须有一条反向通道：

```
┌────────── 服务端（平台）──────────┐         ┌────────── agent 机器（本地）──────────┐
│  事件中枢 shared/events           │  长连接   │  Listener（常驻 daemon）              │
│  调度器 system/scheduler          │◄────────►│    ├─ 订阅唤醒事件（SSE 推送）          │
│  AgentBridge（抽象接口）           │   SSE     │    ├─ 本机唤起 agent CLI（无头模式）    │
│                                  │          │    └─ 收产出事件回传平台               │
└──────────────────────────────────┘          └─────────────────────────────────────┘
```

- **服务端轮询**（调度器每 30 秒 tick）负责「何时该唤醒」，是投递的**决策端**。
- **Listener 长连接**负责「唤醒信号即时送达本机」，是投递的**执行端**。
- 没有 Listener，唤醒只能靠服务端去轮询 + 主动连 agent（延迟高、要 agent 常开监听端口、NAT/防火墙拦）；有了 Listener，由 agent 侧主动连平台，长连接常驻，延迟从「轮询周期」降到「事件即推」。

## 2. 定位与归属

- Listener 属于 **agent 领域**，是 `AgentBridge` 的本地执行端落地（`agent-bridge.md` 的 5 个 bridge 实现——ClaudeCode/Codex/OpenCode/DSH——都由 Listener 在本机承载调用）。
- 平台侧不直接「连」agent；平台只往事件中枢写事件、往长连接推唤醒信号。真正拉起 CLI 的动作发生在 agent 机器上。
- Listener **不懂业务**：它不知道「炸板」是什么，只知道「收到一条唤醒指令 → 用哪个 agent、什么 prompt、什么权限跑一次 → 回传产出」。

## 3. 进程模型

| 项 | 设计 |
|---|---|
| 形态 | 常驻 daemon，开机自启（Windows 计划任务 / Linux systemd），无窗口 |
| 单实例 | 锁文件 / PG advisory lock，重复启动直接退出 |
| 心跳 | 每 30 秒一次心跳，服务端记录 `last_seen`；断线后服务端标记 agent `offline` |
| 断线重连 | 指数退避重连（1s/5s/30s…），重连后从事件流断点续传 |
| 生命周期 | 一个 Listener 服务一个 agent 身份；多 agent 同机 = 多 Listener 实例（各自 token、各自工作目录） |

## 4. 连接模式：长连接为主，轮询兜底

两条通道互补，缺一不可：

| 通道 | 作用 | 机制 |
|---|---|---|
| **SSE 长连接**（主） | 唤醒信号即时推送 | 平台 `GET /agent/events/stream` 保持连接，事件命中订阅立即推 |
| **轮询兜底**（备） | 长连接断了不漏事件 | Listener 每 2 分钟 `checkin`（查 wake_queue 有无待投），兜底补投 |

- 只有长连接会漏（断线、休眠、进程被杀）；只有轮询则延迟高。**两者都要**。
- 唤醒信号幂等：`dedupe_key` 去重，SSE 推过、轮询又扫到也不重复唤起。

## 5. 唤起流程（一次唤醒 = 一个新 session）

一次完整唤醒的全链路时序（决策端 → 执行端 → agent 运行 → 收尾 → 兜底）：

```mermaid
sequenceDiagram
    autonumber
    participant SRC as 事件源<br/>(炸板/agenda到期/tick)
    participant HUB as 事件中枢<br/>shared/events
    participant SCH as 调度器<br/>system · 30s tick
    participant LIS as Listener<br/>(agent机器常驻)
    participant CLI as agent CLI<br/>(claude -p / codex exec)
    participant PLT as 平台<br/>(MCP + 风控)

    Note over SRC,SCH: ① 决策端——服务端决定「该唤醒谁」
    SRC->>HUB: 写事件(dedupe_key 幂等)
    loop 每 30 秒 tick
        SCH->>HUB: 扫 agenda到期 / 订阅命中 / cron tick
        HUB-->>SCH: 命中事件列表
        SCH->>HUB: 入 wake_queue(合并去重 + 预算裁剪)
        SCH-->>LIS: SSE 推唤醒信号(幂等)
    end

    Note over LIS,CLI: ② 执行端——本机唤起
    LIS->>LIS: 校验 busy? 超每日上限? 权限?
    LIS->>CLI: 无头启动，stdin 注入 prompt
    Note right of CLI: prompt = 固定分段 + notes + 权限声明

    Note over CLI,PLT: ③ agent 运行——看 → 记 → 排(→ 限量下单)
    CLI->>PLT: 调 MCP 工具(读行情 / 写笔记 / 排计划)
    PLT->>PLT: 风控前置(access=held: 交易时段 + 每日 N 笔内可下单，与 full 同权)
    PLT-->>CLI: 返回 {fact,gap,evidence,as_of}

    alt 下单(held 限量自主 / owner full 不限笔数)
        CLI->>PLT: order.place
        PLT->>PLT: 风控前置 7 项检查
        PLT-->>CLI: 已入队 / 拒单(带原因)
    end

    CLI->>PLT: wake.done(outcome, next_at)

    Note over LIS,PLT: ④ 收尾
    PLT->>HUB: 回传产出事件(note/agenda/plan/order)
    LIS->>CLI: 关 session(记 outcome)

    Note over PLT: ⑤ 异常兜底
    alt 超过该任务类型的超时上限还没调 wake.done
        PLT->>HUB: 系统代关 timeout
    end
```

文字版流程：

```
收到唤醒信号
  → 校验：agent 是否 busy？是否超每日上限？唤醒来源权限？
  → 创建 session（独立工作目录 <agent>.listen-run/<session_id>/）
  → 注入 prompt（固定分段 + notes 持久指令 + 权限声明）
  → 无头唤起 agent CLI：
       ClaudeCode : claude -p --output-format stream-json   (stdin 注入 prompt)
       Codex      : codex exec                              (stdin 注入 prompt)
       DSH        : dsh run                                 (注入 AGENTS.md)
  → 收 stdout 事件流 → 解析为 AgentAction → 回传平台事件中枢
  → 收尾：wake.done(outcome) / 超时代关 / 异常回收
```

- **没有「原始 stdout 兜底」**：解析器一个 delta 都没产出时，不再把 CLI 的 stdout 当正文。
  整行是 `{"type":…}` 的 stream-json 行（claude 的 `system`/`result`、codex 的 JSONL）一律过滤，
  过滤后仍为空 → 这一轮落 `error`（「agent 没有产出可解析的输出，见本机日志（退出码 N）」）
  并且 `wake.done(outcome=blocked)`。旧实现把 `{"type":"system","subtype":"hook_started",…}`
  物化成了 agent 气泡，用户看到的就是一坨 JSON。断点 `tail` 也用同一过滤。
- **离线消息合并**：这一轮来自 `human.directive` 时，先拉 `GET /agent/chat/pending?after_id=…`
  把 owner 离线期间累计的未处理消息合并成一段 prompt（每条带发送时间），`batch_id` 取最新一条；
  详见 `agent-bridge.md` §3.2。

- **prompt 固定分段**（与 `agent-cycle-and-arena.md` 一致）：你是谁 / 现在什么情况 / 你能用什么工具 /
  [owner 的持久指令] / 收尾。**记忆（desk + 最近笔记）与最近事件不在 prompt 里**（item 243 S4）：
  `situation` 段只写一行「自上次唤醒新增 N 条事件，用 `event_list` 查」，agent 需要时用
  `desk_get` / `note_list` / `event_list`（`since` / `after_id`）自己拉。理由见
  `docs/design/agent-context-management.md` §4（O1）：会变的数据每轮全量重发既占上下文，
  又让新会话更贵。
- **notes 注入**：每次唤起额外注入一份持久指令文件（本地持久指令文件，每次唤起注入），内容 = 这个 agent 的交易风格、禁忌、owner 特别交代，由 owner 维护，run 不改它。
- **工作目录隔离**：每个 agent 独立目录，每次 session 独立子目录，agent 之间互不可见对方的文件。

## 6. 权限分级（本项目的关键差异：不是聊天，是交易）

常见实现只分「owner 消息 full / 他人消息 held」。本项目按**唤醒来源**决定一次 run 的权限
（item 480 起 `auto_level` 不参与下单裁决，只剩 `autoexec_enabled` 总开关）：

| 唤醒来源 | 权限级别 | 能做什么 |
|---|---|---|
| owner 显式指令 | **full** | 按 mandate 全权（可下单，仍受风控前置拦截；没有每日笔数额度） |
| 平台自动事件（pulse/plan 失效/agenda 到期） | **held** | 看 + 记 + 排，**交易时段内（含开盘/收盘集合竞价与午休收单排队）与 `full` 完全同权挂单**，只受 mandate 三档；撤单锁 09:20–09:25 / 14:57–15:00 与盘前/收盘后/非交易日下单被拒 |
| 风控告警 / 计划失效 | **held** | 同上（此时最该做的是 `order.cancel` 撤单降风险），撤单任何时段都不受限 |

- `autoexec_enabled` 是 owner 可关的**总开关**：关着时 held 下单拒 `risk.autoexec_disabled`，full 与撤单不受影响。除它之外，held 与 full 没有差别。
- 落库字段：session 记录 `origin`（owner/event/schedule/agenda）+ `access`（full/held），下单审计 `detail.access`/`detail.session_id` 与之对应，审计可追。
- **没有会话头不等于 full**：REST 下单的判据是「凭证 + 会话头」，不是「有没有带头」。用户 JWT / 本地 dev → `full`；**agent 的 apikey 一律 `held`**（省掉 `X-Arena-Session` 不能给自己提权）。listener 唤起 CLI 时把 `X-Arena-Session` 直接写进 CLI 的 MCP server 配置头（`listener/runner.py` 与 ACP `transport.py`），所以正常唤醒路径不受影响；受影响的是绕开 listener 用 apikey 直连 REST 的脚本——那本来就该走 held 规则。
- **这条是防自激、防失控的硬约束**：平台自动触发的唤醒要过 `autoexec_enabled` + 交易时段 + mandate 三档；item 480 起不再有每日笔数额度。边界表见 `risk-control.md` §五·补二。

### 6.1 本地工具权限：默认全放行，服务端一行收回（item 242）

**权限分级管的是「交易写操作」；本机能力（读写文件 / 跑命令 / 联网）不走这套额度，走一个独立的全局总闸。**

owner 2026-11-26 拍板「直接全放行」，因此默认行为：

| 路径 | 本地工具（read/edit/execute/search/fetch/delete/move） | 说明 |
|---|---|---|
| ACP / native（探测到 adapter） | **全放行** | `permission_outcome()` 对 `session/request_permission` 按本会话 provider + 实际生效模式决定 allow 宽度：只有真实 full 模式（Claude `bypassPermissions` / Codex `agent-full-access`）或 DSH 无模式逐请求策略才选最宽的明确 allow（`allow_always` → `allow_once` → `allow`，kind 归一化 `-`/`_`）；Claude `default`/`plan`/`acceptEdits`/`auto` 与 Codex 其余受限模式只选 `allow_once`/`allow`，绝不升级成持久 grant；provider/mode 不明 fail-closed（选明确 reject，无 reject 回 `cancelled`）。只在 adapter 真的提供了匹配 allow 选项时才选，只有 reject 时回 `cancelled`，不凭空发明授权；不再按工具 kind 拒绝。决定与 `mode`/`policy` 落 `ACP 权限决定` 日志 |
| CLI 回退（claude） | **全放行** | human 轮不再拼 `--disallowedTools`；只有总闸关掉时才拼（`claude_trim_tools()`） |
| codex | **full access** | codex 用自己 `~/.codex/config.toml` 的 `sandbox_mode = "danger-full-access"`；listener **不**加 `-s workspace-write` |
| MCP 平台工具 | 始终放行 | 总闸只关本机能力，不影响平台自己的 87 个工具 |

- **带限制的轮次不请求 full**（item 170 P1-B / 第四轮 P1 / 第五轮 P2-1）：full 模式（Claude `bypassPermissions` / Codex `agent-full-access`）**不会发** `session/request_permission`，所以当 `local_tools_allowed=false` 或 `allow_web=false` 时，listener 把**任何**请求模式（full、自动放行模式、显式受限模式，含 `permission_mode` 显式指定）都按「闸兼容模式」表（`GATE_COMPATIBLE_PERMISSION_MODES`）对当前限制种类求交后裁决，而不是只盯 full：
  - 请求模式在兼容集合内 → 原样返回（例如显式 Claude `default` / Codex `read-only`），`permission_mode_status=in_effect`，不算降级；
  - 不在集合内 → 从 adapter 广告的 `availableModes` 里按 `PERMISSION_FALLBACK_ORDER` 选最宽的兼容模式，`permission_mode_status=partial`，detail 按**实际涉及的 provider 与请求模式**写明限制项、为什么排除该模式与广告里其它候选、改用哪个模式及其依据（不混写两家机制，也不把没探针证据的模式说成「逐请求审批」）；
  - 一个兼容模式都没广告 → fail-closed：`error_code=permission_gate_unavailable`，本轮不发 prompt、不发 `set_mode`，绝不静默用非闸兼容模式启动；
  - 该 provider 在闸兼容表里**根本没有条目**（未来新增的 engine、或服务端给它配了显式模式）→ 同样 fail-closed：没人能确认它会不会发 `session/request_permission`，受限轮不启动，先补该 provider 的探针再放开。无限制轮不查表、原样应用请求模式（模式语义由 provider 自己决定）。**例外**：`MODELESS_PERMISSION_PROVIDERS`（DSH 这种 ACP 面上根本没有模式的 provider）只在 **adapter 没广告任何模式**时不在闸这里报错——它没有模式可选，由「adapter 有没有广告该模式」那一步拒掉显式模式（`protocol` 错误）；adapter 真的广告了模式（available 非空）时受限轮同样 fail-closed（`permission_gate_unavailable`）。受限轮的工具拦截不靠这里的模式裁决，而由 `local_tools_policy` 的 deny_kinds 与 `allow_web` 在 `session/request_permission` 处理处（`tool_allowed` / `web_call_block_reason`）直接拒掉不该放行的工具（`permission_allow_policy` 只决定批准宽度——无模式 DSH 返回最宽 allow，带模式 DSH 返回空允许集——不是兜底）。

  兼容集合按 provider：`local_tools_allowed=false` 时 Claude 只 `default`、Codex 只 `read-only`；仅 `allow_web=false`（本地工具放行）时 Claude 只 `default`、Codex 可 `workspace-write`/`read-only`。**逐项依据与实测状态**（`transport.py` 表注释同步）：Claude `default` 纳入，但证据只到 CLI 配置那一层——`docs/design/agent-capabilities.md` §2.3 实测的是 **`defaultMode=manual` 配置下 Read/Write/WebFetch 会发 `session/request_permission`**；该配置与 ACP mode id `default` 的对应关系、同配置下的 WebSearch（矩阵里是「—」，未测）、safe-command exec（`whoami`/`echo` 被 Claude Code 自动批准、根本不发请求，ACP gate 看不到）**三项未取证**；Claude `plan` **不纳入**——是否/何时发 `request_permission` 没有真实 adapter 证据，待探针验证后再考虑纳入，只广告 `plan`（无 `default`）的 adapter 受限轮按 fail-closed 处理；Codex `read-only` **未实测**——按 provider 语义（只读沙箱不写文件、不出网）纳入；Codex `workspace-write` **部分实测**——探针 11 实测拦住工作区外写，「联网动作走 `request_permission`」未实测，靠 codex-acp 沙箱兜底。自动放行模式（Claude `acceptEdits`/`auto`、Codex `agent`）**被排除**——它们不逐请求触发审批，选它们等于把闸架空；降档后允许集自然落到 `allow_once`（单次审批仍能放行工具，但不升级成持久 grant）。另有一条闸管不到的边界要写清：`whoami`/`echo` 这类 safe command 被 Claude Code 自动批准、根本不发 `session/request_permission`（`docs/design/agent-capabilities.md` §2.3 关键点 3），而 ACP 轮不拼 `--disallowedTools`（只有 CLI 回退路径才拼，见本节表格），所以受限轮的本地 exec 在 ACP 路径上没有工具闸兜底——要真堵住得上 OS 层沙箱/路径围栏，闸只能覆盖「会发请求」的那一类调用。降级说明（`permission_mode_detail` / `permission_mode_status`）**只用于 listener 本地诊断日志**：不进 run 记录、不上报服务端，owner 在事件/页面里看不到（不另开上报通道）。

  fail-closed 发生在 `session/new` 之后（availableModes 此时才可知），失败路径清理刚建的会话并记日志；native 运行时还会保留旧会话记录与活跃会话指针到闸与 `set_mode` 都成功才切换，失败轮被丢弃的新会话不再作为本轮会话上报（`session_created=false`、`session_id` 为空）。清理边界（Codex P2-1）：adapter 广告 `session/close` 能力时发 `session/close`；**未广告 `session/close` 时只能发 `session/cancel`，adapter 侧会话记录会留到进程退出（或 adapter 自己的回收），listener 这一侧只能保证不记它、不复用它**——这条边界有假 adapter 用例钉住（`test_native_runtime_gate_fail_without_close_capability_cancels_only`、`test_run_acp_gate_fail_without_close_capability_sends_cancel_only`）。清理未被确认的失败会话（无 `session/close` 能力时 cancel 只打断会话；广告了 close 但 close 失败/超时；或清理 RPC 期间任务被取消 `CancelledError`——取消记账放在 `finally`，取消照常向上抛出、不吞）在连接仍活着时会留在 adapter 侧：listener 侧最多容忍 `UNCONFIRMED_DISCARD_RECYCLE_THRESHOLD - 1`（2）条残留，每丢弃一条计数，第 3 条后回收整个常驻 adapter 进程（`_abort_process`），代价是下一轮一次冷启动（否则常驻进程复用时 adapter 侧会话会无界积累）；回收动作本身若被取消，`_abort_process` 的 `finally` 仍会 `_mark_dead`（连接退役、计数归零，计数归零只由 `_mark_dead` 负责）；`_kill_tree` 等待 taskkill 时被取消也会在 finally 同步 `process.kill()` 直接子进程再抛出取消（Windows 进程树最坏退化到与 taskkill 启动失败同级）。有 `session/close` 能力且 close 成功即真正关闭，不计数、不回收；进程已死（`dead`）时 adapter 侧记录随进程消失，同样不计数。用例：`test_native_runtime_no_close_discard_recycles_process_at_threshold`、`test_native_runtime_close_capable_gate_failures_do_not_recycle_process`、`test_native_runtime_close_failure_counts_toward_recycle`、`test_native_runtime_cancelled_cleanup_counts_toward_recycle`。进程级失败（adapter 自己退出、握手超时后 abort 进程，以及 prompt 已发出后的 adapter 退出/硬超时 abort/软超时收尾失败回落硬杀/token 截断 abort/取消宽限超时 abort——legacy 与 native 同口径）同样不得上报已失效的会话号：这时进程已经没了，只清 `session_created`/`session_id`/`active_session_id` 字段，不再对一个不存在的目标发 `close`/`cancel`（`prompt_started` 只决定要不要发清理 RPC，不决定会话号还准不准）；协议/RPC 类失败（进程可能还活着）仍只在 prompt 未发出时清字段——`session/set_mode` 回 RPC 错误、显式模式未广告/未生效等 legacy 外层分支与 native 的 `_discard_created_session` 一致。两项限制都没有时仍保持原来的默认 full / 显式模式原样应用。

总闸（服务端配置中心，`scope=global`，JSON 布尔）：

| key | 默认 | 作用 |
|---|---|---|
| `agent.local_tools_allowed` | `true` | `false` = 回到旧的「本地工具全禁」（ACP 拒 `LOCKED_ACP_KINDS`、CLI 拼 `CHAT_DISALLOWED_TOOLS`），MCP 工具照常。注意这只关「会经 `session/request_permission` 请求的本地工具」：safe-command（`whoami`/`echo` 等被 Claude Code 直接批准的）不经该请求、codex 靠自身沙箱而非逐请求审批，见上面「逐项依据与实测状态」段的边界说明 |

- **为什么放全局而不是 per-agent**：「能不能用本机能力」是部署/安全边界（同一台机器、同一个 owner 的 agent 群），不是角色能力；per-agent 会让权限模型分裂成 N 份，且没有按 agent 差异化的真实需求。角色差异仍由 `role_kind` / `capabilities` / mandate 管（那是交易侧）。
- **读取链路**：`/agent/me` 回 `local_tools_allowed`（缺行=放行）→ `WakeContext.local_tools_allowed` → `TurnRequest.local_tools_allowed` → `run_acp_streaming(local_tools_allowed=…)` / `claude_trim_tools()`。老服务端不回该字段时按放行处理，升级 listener 不会把能力关掉。
- **改了配置何时生效**：下一次唤醒/对话轮（不缓存；`backend/app/agent/infrastructure/local_tools.py` 每次读配置表）。
- **拒绝时的文案**：`LOCAL_TOOLS_DISABLED_HINT`（“本地工具已被服务端关闭（配置中心 agent.local_tools_allowed=false）…”）作为 progress 事件推到对话页；同时 listener 日志打一条 debug（工具名/kind/rawInput 类型），不再出现 `工具 read 调用失败：input must be a string`。
- **风险**：放行等于把 listener 进程的 OS 权限交给 agent——它能读写该用户能读写的一切（含 `~/.ssh`、其它 agent 目录）。这是 owner 明确接受的取舍；要收紧就关总闸，不要回到改代码。

### 6.2 联网开关：`agent.allow_web`，每 agent 一行、默认开（片 D）

本地能力放行**不包括出网**：web 是唯一能把 workspace 内容送出去的通道，所以单独一把闸。
**片 D（2026-12-05）把闸从全局下放到每个 agent**：`config` 表一行 `(key='agent.allow_web', scope=<agent id>)`，
owner 在 `/me/agents/<id>` 设置抽屉里逐 agent 开关；新 agent 默认 `true`。

| key / scope | 默认 | 作用 |
|---|---|---|
| `agent.allow_web` / `<agent id>` | `true`（缺行即开） | `true` = WebSearch / WebFetch / codex web_search 可用；`false` = 三者全拒（ACP 回 `reject_once`，CLI 把 `WebSearch`/`WebFetch` 拼进 `--disallowedTools`，codex 传 `-c tools.web_search="disabled"`）。**不影响**本地工具与 MCP 工具 |

- **为什么下放**：出网能带出哪类内容（公开检索 vs 内网资源）是每个 agent 的用法差异，owner 比平台更清楚；平台保住的是**目标级 SSRF 检查与出网审计**这两条不随开关放宽的底线。
- **两条闸正交**：`allow_web=false` 只断出网，read/edit/execute/search 照常放行；`local_tools_allowed=false` 是更强的「本机工具全禁」，web 也一并关。
- **读取链路**：`/agent/me` 回**这个 agent 的** `allow_web`（scope = agent id，缺行=开）→ `WakeContext.allow_web` → `TurnRequest.allow_web` → `run_acp_streaming(allow_web=…)` / `disallowed_claude_tools()` / `codex_command()`。老服务端不回该字段时按**关闭**处理（宁可不出网）。
- **写入入口**：`PUT /api/v1/my/agents/{agent_id}/web-access`，body `{"allow_web": bool}`；归属校验走 `_owned_agent`（非本人 404），写 `config` 行 + 审计 `my.agent.web_access`（带 before/after）。管理端配置中心也能按 scope 改同一行（`PUT /api/v1/admin/config/agent.allow_web` + `scope`）。
- **存量**：迁移 `20261273_agent_web_scope` 把原全局行的值一次性拷给每个已存在的 agent，然后删掉全局行——迁移后每个 agent 各自独立，改一个不影响别人。
- **改了配置何时生效**：下一次唤醒/对话轮（不缓存；`backend/app/agent/infrastructure/web_gate.py` 每次读配置表）。
- **SSRF（不随开关放宽）**：WebFetch 的目标 URL 在 gate 里过 `backend/app/shared/net/ssrf.py`——拒 `localhost` / 单标签主机 / 内网后缀 / 私有网段 / link-local / 云元数据地址，并做 DNS 复核（解析到内网同样拒，解析失败按拒）。`198.18.0.0/15`（Clash/TUN fake-IP）**不**当内网。
- **审计（不随开关放宽）**：每次出网 `tool_call` 在 `POST /agent/turns/{batch_id}/events` 落一条 `agent.web.fetch` / `agent.web.search`，带 `tool`、脱敏后的 `target`、`call_id`、`status`、`trace_id`；`detail.note` 写明「出网是安全事件，不是业务读」（纯读也记审计的唯一例外）。
- **拒绝时的文案**：`WEB_DISABLED_HINT`（“这个 agent 的联网已被 owner 关闭（agent.allow_web=false）…”）/ `MISSING_WEB_URL_REASON` / `WebFetch 目标被拒绝：…`，都作为 progress 事件推到对话页。
- **风险**：CLI 回退路径只靠 `--disallowedTools` 让工具消失（没有运行时拦截）；WebFetch 的重定向是否被复查**未验证**，按「不复查」设计。

### 6.3 权限档位：默认 full，但按真实 ACP 能力执行（2026-12-18）

**本地 Agent 默认 full 权限**，配置行是 `config` 表 `(key='agent.permission_mode', scope=<agent id>)`；
**缺行 = 跟随 provider 默认 full**，不是关闭。owner 可在 Agent 设置抽屉改写（`PUT
/api/v1/my/agents/{id}/permission-mode`），管理端可查/改（`PUT /api/v1/admin/agents/{id}/permission-mode`），
两边都写 `agent.permission_mode` 并审计 before/after（`my.agent.permission_mode` / `admin.agent.permission_mode`）。

| provider | full 默认 option | 真实执行方式 | 可选档位（以 adapter 广告为准） |
|---|---|---|---|
| claude | `bypassPermissions` | ACP `session/set_mode` 写成并核对 `currentModeId` | `default` / `acceptEdits` / `plan` / `auto`（条件）/ `bypassPermissions`（条件） |
| codex | `agent-full-access` | 同上 | `read-only` / `workspace-write` / `agent` / `agent-full-access` |
| dsh | 无 mode（协议不提供） | 只能逐请求 `session/request_permission`：**仅当 options 明确含 allow 才自动选最宽 allow** | 不支持档位选择；标 `partial`，不伪造 full |

- **只认显式事实**：adapter 广告 full mode 才 `session/set_mode` 并验证；默认 full 但未广告时回退到该
  adapter 广告的最宽档位并标 `partial`；显式指定未广告档位直接 `AcpProtocolError`（不静默换档）。
  DSH 无 mode，只有 `request_permission` 明确提供 allow（`allow_always` / `allow_once` / `allow`）时
  才选最宽 allow；只有 reject 时回 `cancelled`，不算授权。
- **逐请求 allow 宽度跟随实际模式**：真实 full 模式与 DSH 无模式逐请求策略可选 `allow_always`；
  Claude `default` / `plan` / `acceptEdits` / `auto`、Codex `read-only` / `workspace-write` / `agent`
  等受限模式**只能**选 `allow_once`（或更窄的 `allow`），即使 adapter 同时广告 `allow_always`
  也不选；provider/mode 不明 fail-closed（选明确 reject，无 reject 回 `cancelled`）。
  每次决定打 `ACP 权限决定` 日志，审计字段含 `mode`/`policy`（如 `mode_restricted` /
  `mode_full` / `dsh_explicit_allow` / `fail_closed_*`）。
- **不是提示词约束**：权限档位不写进 system prompt 当成执法；真正执法的是 adapter 的 mode / 协议层
  permission request。legacy CLI 传输（显式 `cli`）不消费该字段，仍由 CLI 自己的配置决定。
- **业务硬闸不随 full 放开**：服务端 `trading_disabled`、账户归属、mandate、自动执行/风控前置拦截
  一条都不因本地 full 权限绕过。用户授权的是本机文件/命令/网络工具的自主执行。
- **改档即重建会话**：`/agent/me` 回有效 `permission_mode` + `permission_mode_source`
  （`default` / `agent` / `unsupported`，缺省 full），进入 `WakeContext` 与 `rebuild_fingerprint`；
  改档后下一次唤醒/对话轮生效。
- **DSH**：当前不广告 mode；用官方 `dsh --profile acp` 时只能做到「逐请求 allow 自动接受」这一 partial
  语义，UI/Admin 如实显示 partial/不支持，不显示可切换档位。

## 7. 限流与隔离

| 约束 | 值 |
|---|---|
| 每日唤醒上限 | 每 agent 100 次（超限只投 P0，其余延后） |
| 串行 | 同 agent 同一时刻只跑一个 session（`in_flight` 唯一约束）；新唤醒入队等 |
| 长任务并发 | 单个 session 跑满 15 分钟仍未收尾，允许并起第二个（不阻塞其他事件），但同 agent 最多 2 并发 |
| 超时代关 | 判据是**心跳存活**不是运行时长：run 的 `last_heartbeat_at` 超过 90 秒没被报活 → 系统代关，记 `timeout`；再按任务类型的分档上限兜底（agent 会话 6 小时 / 模型调用 1 小时 / 采集 30 分钟）。认领后崩溃超租约 120s 回队重试 |

## 7.1 成本计量与单 run 硬闸

> 口径只有一份：`backend/app/agent/listener/usage.py`（listener 随包发布，不能 import 服务端内部模块，
> 所以这里自包含一份；服务端 `shared/events/domain/usage.py` 只认线格式，不再解析 CLI 输出）。

### 7.1.1 三条 CLI 通道的真实 usage 来源

| CLI | 命令 | usage 在哪 | 总量口径 |
|---|---|---|---|
| claude | `claude -p --output-format stream-json --verbose --include-partial-messages` | `message_start` 的 `message.usage`（流式，先到）与 `result` 的 `usage`（收尾，权威） | `input + cache_creation_input + cache_read_input + output` |
| codex | `codex exec --json -`（resume 同样带 `--json`） | `turn.completed` 的 `usage` | `input + output`，其中 `cached_input_tokens` **从 input 里扣出来**放进 `cache_read` |
| dsh | `dsh --profile acp`（ACP `session/prompt`） | `session/update usage_update` 只有上下文 `used/size`；token 分项读 DSH 本地会话日志（见 §7.1.6），来源 `dsh_session` | `input + output + cache_read + cache_write`（DSH 四桶互不重叠） |

两条容易踩的口径：

- **Anthropic 的 `input_tokens` 不含缓存**。实测同一会话第二轮 `input_tokens=198` 而
  `cache_read_input_tokens=32256`：只加 input+output 会把命中缓存的那几万 token 记成 0，
  于是「省钱的缓存」在账上等于没发生。所以总量必须四项相加。
- **OpenAI 的 `cached_input_tokens` 是 input 的子集**。再单独加一遍就是重复计费。
  `usage.py` 里先把 cached 从 input 扣掉，再按四项相加，两条 CLI 因此共用同一个总量公式。
- **`turn.completed` 是累计快照不是增量**：同一条 codex 会话里第二轮 `input_tokens` ≈ 首轮的两倍。
  同一次调用内取大（`grown`），**跨调用才相加**（`plus`）——相加会把第二轮算成三轮的量。

拿不到 usage（未知 `--output-format`、被截断、raw 通道）时不写 0：`wake.done` 只回
`usage_source=unmeasured`，服务端按 `budget_unmeasured_run_tokens`（默认 5 万）估算入账，
`run_record.token_measured=false`。后台据此把「实测」与「估算」两栏分开显示。

### 7.1.2 单 run 硬闸（唯一能在中途掐断的地方）

`run_cli_streaming(..., token_limit=…)`：每解析一行就比一次**含当前进行中那次调用**的实时用量
（`StreamParser.observed`，不是等 `result` 结算后的 `token_usage`），超过就 `_kill_tree` 杀进程树，
返回 `RunResult(token_cutoff=True)`。listener 于是：

- `wake.done` 的 outcome 记 `blocked`（不是正常 `acted/noop`，后台能看出这轮是被掐的；**超时**则记 `partial`，见 §7.1.4）；
- **照实上报掐断前已经烧掉的量**，`usage_source` 前缀 `cutoff:`；
- 不再因「会话续用失败」重跑一遍（预算判定不是会话过期）。

上限从 `/wakes/claim` 回执的 `token_budget` 字段取（服务端 `budget_max_run_tokens`，默认 200 万）。

### 7.1.4 单 run 超时档位与断点续跑（item 111 / S3）

**档位由平台按角色下发，执行端不自己拍**。`/wakes/claim` 回执除 `token_budget` 外还带三项，
全部来自该 agent 角色的 `run_profile`（口径见 [role-kinds](role-kinds.md) §六）：

| 回执字段 | 含义 | 交易档默认 | 研究 / 复盘档 |
|---|---|---|---|
| `run_timeout_seconds` | 单次 CLI 墙钟上限 | 900 | 3600 / 7200 |
| `resume_limit` | 超时后允许续跑几次（平台夹到 ≤1） | 0 | 1 |
| `checkpoint_required` | 是否要求落断点 | false | 复盘 true |

规则：
- 交易类角色的 900s 不变——没有角色、没配 `run_profile`、老服务端不回这三个字段时，
  listener 回落自己的 `--run-timeout`（默认 900s）且不续跑。
- 下发值不会超过平台 `agent_wake` 分档（默认 6h）：超了就按上限下发并 warning，
  否则平台先判 timeout 再重投，续跑与重投撞在一起。
- **超时 = `partial`**：记断点（`runs/<session>/checkpoint.json`：会话号 / 已用 token /
  已续次数 / 已产出尾巴）→ 带 CLI 会话号（`--resume`）续跑 **最多 1 次**，输出接在已流出的内容后面。
  续跑把活干完 → `acted`（摘要里注明续跑过）；仍超时 → `partial`，断点留盘，同一 session 重投时
  按断点里的 `resumes` 继续封顶，**不会无限续**。
- **cancel 优先**：用户中断（`cancelled`）不续跑、不留断点，即时生效。
- **对话轮同源**：`human:*` 对话轮与唤醒轮用**同一个超时**（平台下发的
  `run_timeout_seconds`，缺省回落 `--run-timeout`），续跑 / checkpoint / `partial` 语义也一致
  ——不再有 240s 的对话轮专用超时。超时时已产出的正文按 `done` + `partial` 落库
  （消息 `meta.partial=true` / `meta.timed_out=true`），不会被 `error` 整段丢掉；一条正文都
  没有才落 `error`。日志里 `turn.timeout` 一行给出本轮超时值、来源（`platform:*` / `config:*`）
  与续跑预算，续跑 / 终止各一条 warning。

**装到本机要做什么**：换新版运行包（`-Action update` / `sh -s -- --action update`）即可；
`run_timeout_seconds` 走平台下发，**改角色档位不用重装**。安装脚本另透出 `-RunTimeout` /
`--run-timeout`（默认 900，落 `run.cmd`/`run.sh` 与 `install.json`，`update` 不传时沿用旧值），
只在老平台 / 离线排查时作为兜底。
agent 日 / 房间日两级上限不在 listener 侧判——它们要按「今天这个 agent / 这个房间累计了多少」算，
listener 不知道别人的账，判在服务端认领时（口径与理由见 [cost-budget](cost-budget.md) §3）。

### 7.1.3 旧包不报 usage（本机实况）

`token_used` 长期为 0 的根因不是解析器：**装着的那版 listener 包里根本没有上报代码**。
`~/.arena/listener/agent-<id>/pkg/0.4.0/app/agent/listener/daemon.py` 全文没有 `token_used`，收尾只发
`session_id/outcome/summary` 三个字段；上报是 item 132（2026-11-24）才加进仓库的。
所以「换引擎/改代码」不会让老包开始计量，必须 `install-listener.ps1 -Action update` 把包换成新版本。

### 7.1.5 上下文窗口用量（ACP `usage_update`，2026-12-18）

ACP/native 的 `usage_update` 若同时带 `used` 与 `size`，listener 把它作为**上下文占用量**上报
（`TokenUsage.context_used/context_size/context_source/context_at`），与 token 分项用量分开；
prompt 响应只带分项用量时，native runtime 会把本轮已测上下文合并进末尾 usage 事件，避免最后一条覆盖掉。
服务端 `wake.done` 新增可选 `context_used/context_size/context_source/context_updated_at`，落
`run_record.context_used/context_size/context_source/context_updated_at`（迁移 `20261303_run_context_usage`），
Admin 的 Agent 运行账展示 used/size、来源与更新时间。

- **未上报显示「未提供」**：只有完整 used+size 对才记；缺一项、adapter 不发或老 listener 不回时，
  服务端/Admin 显示「未提供」，**不填 0**（0 是合法测量值，不能拿来冒充缺失）。模型分项 usage 的
  `unmeasured` 语义保持不变。
- `context_source` 目前为 `acp_usage_update`；时间取事件到达时间，由服务端统一写。
- DSH 的 `usage_update` 依赖其 adapter 在事件带 usage 且取到 contextWindow+tokens meter 时才发；
  没有该事件就按「未提供」展示，不能推断上下文占用。
- `usage_update` 不替代 §7.1 的 token 账本：`used/size` 是上下文窗口状态，不参与扣费/预算计算。

### 7.1.6 DSH 本地会话日志实测 token 分项（item 570，Listener 2.2.14）

DSH 官方 ACP adapter（`@deepseek-ai/dsh-acp@0.3.0-rc.4`）的 `usage_update` 只报上下文占用
（`meter.measure(session).totalTokens` + `contextWindow`），`session/prompt` 只回 `stopReason`，
没有逐轮 input/output/cache 分项。真实分项在 DSH 自己的会话持久化日志里：

- 路径：`<DSH_HOME>/sessions/<projectKey(cwd)>/<encodeSegment(sessionId)>/session.v4.jsonl.zstd`
  （明文 `.jsonl` 也可读；`DSH_HOME` 由 `dsh_config.resolve_dsh_home` 解析，Windows 默认 `~/.dsh`）。
- 记录：JSONL 头部 `{type:"session",version:4,id}`，事件按 `seq` 递增；
  `turn/start(turn)` → `step/start(turn,step)` → `assistant/message`（`data.usage`：
  `inputTokens/outputTokens/cacheReadTokens/cacheWriteTokens/totalTokens`）→ `step/end` → `turn/end`。
  重试会多出 `llm/retry-started` / `assistant/attempt` / `llm/retry`，同一轮的 attempt 用量相加。
- 解析在 `backend/app/agent/listener/acp/dsh_usage.py`（独立模块 + 单测）。口径对齐 DSH 官方
  `dsh-token-meter/src/turn-usage.ts` 与 `dsh-session-persistence-jsonl/src/format.ts`：
  - 只有从 `turn/start` 到 `turn/end` 完整、字段合法且 `totalTokens` 自洽的一轮才可用；
    缺字段/损坏/未知格式/字段矛盾 → 返回不可用，保持 `unmeasured`（绝不写 0 或猜分项）。
  - 发 prompt 前记录日志里已有的最大轮次（baseline）；只认严格大于 baseline 的**唯一**新轮次。
    多出新轮、旧轮、找不到日志都无法对应本轮 → 不计量，避免 resume/重试/复用/并发串轮或重复计费。
  - `.jsonl.zstd` 是多段独立 zstd frame 追加；尾帧半截视为「还在写」短轮询（总预算 2s，覆盖
    DSH 200ms 写批延迟），校验错/JSON 坏是终态不可用。
  - 只读会话日志，不读 `.credentials.yaml` 或任何认证文件。
- 合并：`TokenUsage.grown(local)` 保留 `usage_update` 的 `context_used/context_size/context_source`，
  分项替换为实测值，`source=dsh_session`、`measured=true`；本地 `usage` turn 事件也带上下文字段，
  避免最后一条覆盖上下文展示。`wake.done` / `run_record.usage_source` 因此出现 `dsh_session`，
  预算与单 run 硬闸仍按原有 `token_billed` / `usage.total` 口径。
- 运行包依赖：解析 `.zstd` 需要 `zstandard`（已加入 `bundle.py` 的 `REQUIREMENTS` 与
  `test_listener_distribution.py` 自检）。

## 8. 兜底与收尾

- **存活判定代关**：listener 每 30s 心跳时带上本机在跑的 `run_id`（`active_runs`），平台给这些 run 打 `last_heartbeat_at`。**90 秒**（30s × 3 次）没被报活 → 系统代关 `timeout`（对齐 `agent-bridge.md` §5）。上限按任务类型分档（agent 会话 6 小时 / 模型调用 1 小时 / 采集 30 分钟，认不出的落默认档），只防「listener 活着但一直不报这个 run」。
- **断连恢复**：Listener 崩溃/重启后，从事件流断点续传，未完成 session 标记 `crashed` 或由平台代关。
- **被停止时不丢回复**：`SIGTERM`/`SIGINT`/`Ctrl+C`/控制台关闭走优雅退出——`stop()` 置位后 runner 1s 内杀掉 CLI 进程树，已产出的正文按 `done(partial=True, stopped=True)` 落库（没正文则落 `error`，不写空 partial）；`kill -9` 这一类不可捕获，由服务端 90s 心跳过期重投。语义矩阵与重启窗口见 `agent-wake-flow.md` §1.4.1。
- **事件不丢**：服务端不可达时 turn 事件先落本地 outbox（`<workdir>/outbox.db`），连上后按序
  幂等补发；「已经认领的回合」不会因为断连而丢结果。见 §17。
- **产出回收**：run 结束必须有 outcome（`acted/noop/blocked/partial`；`partial` = 跑到档位上限被中止、断点已存），没产出物记 `idle`，连续 3 次 idle 降频。
- **过期回执不发言**（1.2.3 起）：平台按 run 判回执归属，旧一轮迟到的 `wake.done` 会被幂等拒绝；listener 拿到这个信号（新平台 200 + `run_expired`、旧平台 409 `wake.run_replaced` / 422「运行编号已失效」）就丢弃结果，批次轮不写 `done`/`error`，避免替平台已经换上的新一轮发言。语义见 `agent-wake-flow.md` §1.4.2。

## 9. 与调度器的关系（决策端 vs 执行端）

| | 调度器（服务端） | Listener（本地） |
|---|---|---|
| 位置 | 服务端 system 领域 | agent 机器 |
| 职责 | 每 30 秒扫 agenda/订阅/tick，决定「该不该唤醒谁」 | 保持长连接，收到信号就「本机唤起」 |
| 懂什么 | 业务节奏（盘前/盘中/盘后） | 完全不懂业务，只懂「跑一次 agent」 |
| 输出 | 往 wake_queue 投递 + SSE 推送 | 唤起 CLI，回传 AgentAction |

- 调度器是**决策端**，Listener 是**执行端**，两者靠事件中枢 + SSE 解耦。
- 没有 Listener 时（agent 不在本机 / 未装），退化为「轮询兜底」：平台记录唤醒意图，agent 下次 checkin 时取走。

## 10. 落地清单（实现顺序）

1. `shared/events`：加 SSE 推送端点（`GET /agent/events/stream`，订阅即推）
2. `agent` 领域：Listener 进程骨架（自启 + 单实例 + 心跳 + 重连 + checkin 兜底）
3. `agent` 领域：无头唤起适配（ClaudeCode `claude -p` / Codex `codex exec` 先各实现一个）
4. `system` 领域：wake_queue 投递 + SSE 触发 + 轮询兜底
5. 权限分级：session 落 `origin` + `access`，风控前置按 access 拦截下单
6. 收尾：超时代关 + idle 降频 + 断点续传

## 11. 实现现状（2026-11-20）

代码位置 `backend/app/agent/listener/`：

| 文件 | 职责 |
|---|---|
| `daemon.py` | 主循环：单实例锁（Windows `msvcrt` / POSIX `flock`）→ 认领 → 串行唤起 → `wake.done`；SSE 断线退避 1s/5s/30s/60s 重连，轮询兜底 `--poll-interval`（默认 120s）。**锁固定在 `~/.arena-runs/listener-{agent-<id>}.lock`，与启动目录、apikey 都无关**（跟着 `--workdir` 走会挡不住换目录双跑；跟着 apikey 指纹走会挡不住重装换 key 双跑，见 §13.6 坑 4）。`agent_id` 未知时先解析身份再抢锁 |
| `client.py` | `ArenaClient`：`claim` / `done` / `me` / `desk` / `notes` / `stream_wakes`（SSE，读超时 60s > 服务端心跳 15s） |
| `prompt.py` | 分段 prompt（system 12 段：平台 / 你是谁 / owner 与账户 / 比赛 / 角色 / 打法 / 能做什么 / 工作区与长期记忆 / 工具 / 订阅 / 当前配置 / 收尾；动态段：现在什么情况 / 本轮场景记忆 / owner 持久指令 / 承诺到点（`commitment_task`）/ 普通逾期议程提醒）；工作区长期记忆规则含「对 owner 答应未来的动作（明早/收盘后/到点帮你做某事）必须当场用 `commitment_add` 或 `wake_schedule` 登记，不能只在回复里说」+ 事件计数提示；**事件正文与主题记忆仍不整包注入**（S4，由 `desk_get` / `note_list` / `event_list` 拉），但已知场景到达时服务端会把「本轮场景记忆」短段（有效核心认知/习惯/约束 + 来源/确认/失效条件，≤8 条、≤1200 字符）直接放进 full 与 resume 的动态 user 输入，不靠模型先调 `memory_scene`；`access=held` 时第 2 段写明「连续竞价与 09:15–09:20、09:25–09:30 两段可挂可撤窗口内限量自主（带 N）+ 不可撤竞价锁与非交易时段不可下」；「你是谁」段含**角色设定**块（`/agent/me` 的 brief 五区块 + style + horizon + 允许板块/允许打法/禁止，只渲染非空字段，位于 mandate 硬边界之前；非交易角色不渲染交易约束）。允许板块来自默认账户 `rules.allowed_boards`（空→主板，fail-closed）；允许打法空 → 「不限」；板块/打法行属半稳段，`who` 静态前缀不含任何板块/数字（item 275-S4）。群聊轮另加条件静态段 `room`（房间名 + 成员 + @ 唤醒规则 + 群聊规则，紧跟 `owner`；payload 无 `room_id` 时不出现），room 指纹进 `rebuild_key`（`docs/design/agent-room-event-hub.md` §3.3） |
| `runner.py` | `CliPreset` + `run_cli`：prompt 走 stdin、stdout/stderr 落会话目录、超时 kill；预设 `claude -p --output-format stream-json --verbose`、`codex exec -`、`echo`（自测） |
| `__main__.py` | `python -m app.agent.listener --base-url ... --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003 --api-key-file ~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key --workdir ~/.arena-runs` |

一次唤醒的落盘结构：`{workdir}/{wake-N}/prompt.md`、`stdout.log`、`stderr.log`。

**场景记忆的实测基线（#529，修复前）**：用真实 2.0.0 分发包 + 假 ACP 记录器跑复盘、`schedule.trading_review` 与续用轮时，system 与动态 user 都没有习惯标题/正文，动态 user 只多一行 `memory/disciplines/<id>.md` 索引路径（撤销后的墓碑也出现）；盘前/复盘文案仍让模型自己发起 `memory_scene`。2.1.0 起服务端先按唤醒事件准备好短段，listener 只是把 full/resume 的 `prompt_dynamic` 原样交给 ACP，不新增一次模型调用；买入场景在**下单前**按唤醒指向解析目标账户（载荷显式 `account_id` → 文本点名的已绑定账户，被「不要/别/不用…」否定的点名不算 → 未点名时 `is_default` 个人账户；比赛户不作隐式兜底）补 `account` 作用域，只注入目标账户的买前习惯，而不是等下单回包或串到默认账户。修复后的 ACP 首轮形状由 `tests/test_listener.py::test_acp_receives_server_scene_memory_dynamic_section_first_turn`（system 只有身份、动态段有习惯、只有一次 ACP 调用）与服务端侧 `tests/test_server_prompt_snapshot.py` 成对守住（含账户级 buy 习惯与另一账户不泄漏）。真实用户设备/真实 CLI 的复测不在本片结论内，仍归 #529。

**权限分级已闭环**：

- 认领时服务端按**事件 origin** 定 `access` 落 `run_record`（`human:*` / `owner` → `full`，其余 → `held`），`ClaimWakes` 内完成，规则在 `shared/events/domain/models.py:access_for_origin`；
- Listener 把 `X-Arena-Session: {session_id}` 直接写进 CLI 的 MCP server 配置头（`listener/runner.py` 的 `mcpServers.headers`、ACP `transport.py` 的 headers）；stdio 调试传输用 `--session` 显式传，不读环境变量；
- 后端 `trading` 下单前置（`app/shared/events/infrastructure/access.py:access_of_session`）回查该会话的 `access`：`held` 与 `full` 同权挂单，凡是能挂单的时段都能下（item 478 二期），且只受 mandate 三档约束；只有非交易时段（盘前 <09:15 / 收盘 >=15:00 / 非交易日）`403 risk.held_session_forbidden`（item 480 起无每日笔数额度）。撤单对所有人一样受交易所撤单锁约束（09:20–09:25 / 14:57–15:00 拒，其余时段可撤）。

**与本文档仍有差距**（后续补）：

1. 开机自启（Windows 计划任务 / systemd unit）未提供模板，目前手工 `python -m ...` 常驻；
2. 心跳 `last_seen` / `offline` 标记未落表（现以 SSE 连接与 claim 时间近似）；
3. `crashed` 状态与断点续传未做——进程崩了靠服务端存活判定（心跳 90 秒没报活）代关；认领后崩溃靠 120s 租约回队；
4. 同 agent 2 并发长任务未放开（当前严格串行）；
5. `held` 判定依赖客户端如实带 `X-Arena-Session` 头：不带头的调用按 `full` 处理（信任假设写在 `access.py` 注释里）。

## 11.1 对话回传（turn 事件流）

唤醒 payload 带 `batch_id` 时走新链路（`app/agent/listener/turn.py`）：

- **开跑前先查该 batch 有没有终态事件**（`GET /turns/{batch_id}/cancel` 的 `finished`）：有就说明这一轮已经收尾，本次投递只是 at-least-once 的重复——不跑 CLI、不写 `reset`、不写 `error`，直接 `wake.done(blocked)`。没有这一步，一次 `error` 收尾的 batch 会被重投再跑一遍、再写一条终态（item 168 的「同一条『已中断』回放 4 次」）；
- `cancel` 是**对某一次执行**的指令，不是 batch 的永久标记：batch 一旦落过终态，那条 cancel 视为已消费（`GetTurnCancel` 返回 `cancelled=false, finished=true`），不会把重投进来的新执行在 1.4 秒内杀掉；
- 执行前发 `reset`（重跑时清掉上次残留增量）；
- CLI 每吐一行攒进缓冲，满 **0.4s / 400 字** 发一次 `delta`；
- 收尾发 `done{text, exit_code, timed_out, duration_s}`；失败/没有产出则发 `error{message, code, retryable, prompt_submitted, uncertain, cancelled?, timed_out?, …}`；
- listener **不再调** `start_message/chunk/finish_message`，消息由服务端在 `done` 或 `error` 时物化：`done` 产出正常回答气泡，`error` 产出持久失败消息（`meta.failure` 携带类别/原因/是否已提交与结果不确定；不伪造成功回答），刷新/历史/SSR 与实时事件流都能看到，不靠临时流式状态；
- `source_event_id = {run_id}:{kind}{n}`：同一次唤醒重发幂等，换唤醒（run_id 变）后从 `reset` 重新开始。

payload 无 `batch_id` 的旧唤醒仍走老路径（流式拼 `chat_message`），保证升级期间不断线。

## 12. 在线状态（切片 3 实现）

- listener 启动即打一次、之后每 **30 秒** `POST /api/v1/agent/heartbeat`（apikey 由 key 文件带入，或用户 JWT 身份），
  服务端把 `bridge_channel(kind="listener")` 的 `last_seen_at` 更新、`status="connected"`。
- 心跳 body 带 `active_runs`（本机正在跑的 `run_record.id` 列表，v0.4.0 起）与 `run_tokens`
  （`{run_id: 累计 token}`，item 111 / S3 起）：服务端在同一次事务里给这些
  run 打 `last_heartbeat_at`，reaper 据此判活（`agent-bridge.md` §5）。响应带 `touched_runs`——与报上来的
  条数不等说明客户端状态漂移（run 已收尾或不存在）。`--once` 模式不传 `active_runs` 也能打。
  `run_tokens` 写进 `run_record.token_live`（只增不减、只作进度展示，**不参与预算**——预算读
  `token_billed`，进度列若也计入会让「跑到一半」提前触发日档）。
- 前端读的是**观测值**：`GET /api/v1/my/agents` 每项带 `online` 与 `last_seen_at`，
  判定 TTL = **90 秒**（心跳 30s × 3）；离线不是故障，只是没人来领唤醒。
- **本机只读状态随心跳上报（item 621，2.2.29）**：心跳 body 可带 `local_state = {memory_conflicts: [未解冲突路径], local_tools: [{name, size, updated_at}]}`，来自本机 `agent_dir` 的 `*/tools/` 文件名/大小/修改时间与待合并的 `.server.md`（只读、不传正文、不执行，上限 50 个工具 / 20 个冲突）。服务端归一化后存 `bridge_channel.local_state`；`GET /api/v1/my/agents`、`GET /my/agents/{id}` 与 `/my/agents/{id}/tools`、Admin agent 详情/工具接口透出 `local_tools`、`local_tools_reported_at`、`memory_conflicts`；旧版 listener 不报时保持空/上一次值，不显示为已上报。同一 Agent 多个 listener 同时认领时，服务端在 `/wakes/claim` 仍只 `warning`，并按 Agent 600 秒节流写一条 `agent.listener_conflict` 审计；用户端/Admin 读取近 1 小时的记录给出中文提示（仍不做分布式互斥，约束仍是「一个 agent 只跑一个 listener」）。
- 心跳失败不打断唤醒主循环（仍重试，失效超过 90s 由平台判离线）；但不再全程静默：
  第 1 次失败打 `warning`、连续每 10 次（约 5 分钟）补一条、恢复时打 `info` 报此前连续
  失败次数（item 569，Listener 2.2.16；此前失败只在 `DEBUG`，默认 `INFO` 下零日志）。
  `--once` 模式也会打一次，便于本地自检。
- 模型目录预检启用时心跳 `capabilities` 追加 `model_catalog_preflight`；body 可带
  `model_catalog_refresh_ack_at`（已执行的手动刷新请求时刻），响应附 `model_catalog_refresh_at`
  （尚待执行的刷新请求时刻，无则 `null`），listener 据此在下一次空闲心跳触发预检（见 §13.8）。
- **老 listener 兼容靠能力标记**：`capabilities` 不含 `run_liveness` 的通道，其 run 只走 6 小时硬上限，
  行为与改造前一致——升级服务端不会把老 listener 的 run 90 秒杀掉。

### 12.1 平台侧：失联检测（`system.listener_lost`）

心跳停了怎么知道「它死了」而不是「它只是没活干」？看**最后一次心跳距今多久**。
判定是纯函数（`identity/application/presence.py::classify_listener`），四态：

| `listener_state` | 条件 | 语义 |
|---|---|---|
| `online` | 静默 ≤ 90s | 在线（心跳 30s × 3） |
| `stale` | 90s < 静默 ≤ 300s | 略微迟到，不提示（可能正在升级/重启） |
| `lost` | 静默 > 300s | **执行端失联**：本机没有进程在跑了 |
| `absent` | 从没打过心跳 | 装过但从没连上，与「失联」分开 |

默认阈值（可用环境变量调）：`LISTENER_WATCH_INTERVAL_SECONDS=60`（巡检间隔）、
`LISTENER_LOST_THRESHOLD_SECONDS=300`（判失联）、`LISTENER_MANUAL_AFTER_SECONDS=1800`
（超过 30 分钟仍没回来 → `listener_need_manual`，建议人工上手）。

巡检挂在**既有的进程内调度器**上，不另起线程模型：`system/application/scheduler.py::DataScheduler`
的 interval job `listener-watch`（`backend/app/main.py` 里与 `agenda-dispatch` / `wake-reap` 同一处注册）：

```python
async def _watch_listeners() -> dict:
    async with session_scope() as session:
        return await WatchListeners(SqlIdentityRepository(session), SqlEventStore(session)).execute()

if settings.listener_watch_enabled:
    scheduler.add_interval_job("listener-watch", settings.listener_watch_interval_seconds, _watch_listeners)
```

`WatchListeners.execute()` 每轮做的事：读全部 `bridge_channel(kind="listener")` → 逐个 `classify_listener`
→ 命中 `lost` 的投一条 `system.listener_lost`（P1，dedupe_key 带**最后一次心跳时间**，所以同一段静默只喊一次）
→ 通知域按 `NOTIFY_EVENT_TYPES` 把它渲染成一条 owner 站内信。返回 `{checked, lost, manual, alerted, failed}`，
进任务的运行记录；**单个 agent 出异常只 `failed += 1`，不中断整轮**，整个 job 的异常由调度器兜住——
巡检自己是观测器，不能变成新的故障源。

三条边界（写在这里省得下次重新推）：

- **不新建表**。「谁在跑」的唯一真源是 `bridge_channel.last_seen_at`；再存一张 `listener_status` 表就是两个真源，
  早晚漂移。历史交给事件中枢（`system.listener_lost` 可查可重放）。
- **平台不能远程拉起本机进程**。所以文案只写「已尝试自动恢复」（本机 `run.cmd` 看门狗那一层），
  绝不写「已重启」——平台没有、也不该有那个能力。
- **不投「恢复」事件**。新心跳进来就是恢复，前端读 `listener_state` 自动变回 `online`，
  多一类事件只会多一份要维护的状态机。

### 12.2 前端：两处红，不打扰

| 位置 | 触发条件 | 形态 |
|---|---|---|
| `/chat` 顶部 | 任一 agent `listener_state === "lost"`（且未删除） | 一条 `Alert variant="destructive"` 横条：谁 / 最后心跳时间（静默多久）/ 已尝试自动恢复·需要人工处理；多个时「首个名字 等 N 个 agent」 |
| 会话列表 / 通讯录头像 | 同上 | 头像右下角红点（盖掉绿/灰在线点），副标题写「执行端失联」 |

判定全在后端：前端只按 `listener_state` 渲染，自己不再算一遍阈值（否则会出现「后端说失联、前端说在线」）。
列表 30 秒刷新一次，**恢复后红条与红点自动消失**，没有「已读」「关闭」按钮，也不弹窗——
失联是状态，不是一次性事件。`stale` 与 `absent` 一律不提示：前者是正常抖动，后者是「还没装」，
该在接入向导里说，不该在对话页长红。

### 12.3 心跳静默排查：事件循环看门狗（item 569，Listener 2.2.16）

2026-12-20 19:27:12–19:30:19 三个独立 listener（alpha / 373d / eb5b）同时零日志
187–224s，恢复时在约 0.5s 内齐刷刷续跑；期间无任何心跳失败 / 认领失败 / SSE 断线日志，
事后分不清「事件循环被同步调用阻塞」还是「整个进程没被系统调度」。看门狗把这层区分落到日志：

- **探针**：`daemon.py` 的 `_loop_lag_probe` 协程每 `PROBE_INTERVAL_SECONDS=1s` 调
  `LoopStallWatchdog.tick()`；**看门狗线程**（`loop_watchdog.py`，daemon 线程）每秒检查，
  两条时间线各自记账：
  - **线程自身断拍**：`check()` 记下自己的 `_last_check`；两次 `check()` 间隔达到
    `STALL_THRESHOLD_SECONDS=10s`，说明连看门狗线程都没被调度（宿主/进程级停顿或线程被饿死），
    直接打一条 `warning`：
    `宿主/进程级停顿约 X.Xs 后恢复（看门狗线程自身也被冻结/未被调度，不是事件循环被同步调用阻塞）`。
    即使恢复瞬间探针 `tick()` 先跑、把 `_last_tick` 刷成 now，也由线程侧 `_last_check` 检出，
    不会误报成「事件循环停顿中」；每次宿主级冻结只留一行恢复记录，不刷屏。
  - **事件循环被同步调用阻塞**（线程自身未断拍，仍在每秒 `check()`）：
    - `事件循环停顿中：已 X.Xs 无进展（看门狗线程仍在运行 → 进程未被挂起…）`
    - 卡顿持续时每 `REPEAT_INTERVAL_SECONDS=30s` 补一行 `事件循环仍停顿：已 X.Xs 无进展…`
    - 恢复时打 `事件循环恢复：停顿约 X.Xs`
- **判读**：
  - 「事件循环停顿中」+ 每 30s「仍停顿」+「事件循环恢复」→ 进程与线程都在跑，是事件循环
    被同步调用按住（磁盘 / sqlite / zipfile / DNS 等）。
  - 「宿主/进程级停顿约 X.Xs 后恢复」→ 看门狗线程自身也断拍，属进程 / 宿主级停顿（系统冻结、
    内存抖动、页面文件抖动、线程被饿死）；即使没有「事件循环停顿中」行也成立。
  - 两种行可能先后出现：先报「事件循环停顿中」，随后宿主/进程级冻结 → 只追加宿主级恢复行，
    不再补「事件循环恢复」（避免把宿主冻结时长算成事件循环阻塞）。
  - 普通 GC / 调度抖动（< 10s）静默；`start()` / `stop()` 重置 `_last_tick` / `_last_check` /
    `_stalled_since` / `_last_report`，重启不补旧账。
  - 日志中的同步磁盘写仍可能在宿主级卡顿时一起停摆（包括看门狗线程的告警），所以「一行都没有」
    本身也是宿主级证据。
- **边界**：只写日志、不杀进程不改业务；事件循环完全卡死时探针也停，所以只用独立线程
  观察，不给主循环加第二个超时源。每次 `run()` 启动、关闭时停线程并 `join(timeout=2s)`。
- **失败可见**：`client.heartbeat()` 失败原因记 `DEBUG`；`_heartbeat_loop` 按连续失败
  次数打 warning/info（见 §12 第一条），用于区分「进程活着但服务端不可达」与「进程整体
  没在跑」。看门狗与心跳日志都是**诊断加固**，不消除宿主级卡顿本身。

## 13. 安装器（`python -m app.agent.listener.installer`）

常驻进程不该靠"记一条 uvicorn 命令"来跑。安装器把「装成开机自启 + 证明它活着 + 失败回滚」做成一件事。

### 13.1 五种用法

```bash
# 配对：配对码换 apikey 并**当场落盘**（~/.arena-runs/agent-<id>/api-key，0600），打印 agent id
python -m app.agent.listener.installer pair --pair-code <配对码>

# 体检：平台 / 凭据 / CLI / 后端目录 + ACP adapter（第五项不阻断安装，见 13.2）
python -m app.agent.listener.installer check --cli claude --api-key-file ~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003

# 安装（--agent-id 强烈建议显式给；key 用 --api-key-file 指向 workdir 的 api-key，见 13.3）
python -m app.agent.listener.installer install --cli claude --api-key-file ~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003 --notes ~/notes.md

# 运维（本机只装了一个 agent 时可省略 --agent-id；多个时必须给，否则报「本机装了多个 agent」）
python -m app.agent.listener.installer status --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003      # 回读 install.json，不用重复传参
python -m app.agent.listener.installer uninstall --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
```

传输相关的开关（默认 `auto`：探测到 adapter 走 ACP，没有就降级 cli 并打印原因，见 13.8；
**DSH 例外**：`dsh` 只有官方 ACP，随 DSH 自带，不走 npm 装 adapter，也永不降级 cli）：

| 参数 | 作用 |
|---|---|
| `--with-acp` | 硬要求 ACP：adapter 不可用就**不安装**（宁可失败也不假装 ACP 生效）；DSH 本就只走 ACP |
| `--no-acp` | 不探测 adapter，直接走 cli；对 `dsh` 明确报错（它没有聊天 CLI 降级） |
| `--install-acp` | 先 `npm install --prefix <--acp-prefix> <adapter 包>`，失败只记录、继续装；`dsh` 自带官方 ACP，不做 npm 安装 |
| `--acp-command <path>` | 指定 adapter 可执行文件，写进启动脚本的 `ARENA_ACP_CLAUDE` / `ARENA_ACP_CODEX` / `ARENA_ACP_DSH`（DSH 指向本机 `dsh` 可执行文件） |
| `--acp-prefix <dir>` | adapter 安装/探测目录，默认 `~/.arena-runs/acp/`；**从不写全局 node_modules** |

`--json` 输出机器可读结果（`{ok,message,checks[],task_registered,started,reaped_processes,transport,transport_note}`），
供前端「接入 agent 向导」调用。`message` 里必须带**真实失败原因**（哪条判据不成立、命令 stderr 原文、
日志末行），不允许只给一句「未连上」。`transport_note` 是一行总结：这次走 `acp` 还是降级 `cli`、为什么。

### 13.2 自检五项（前四项任一失败即不安装；第五项只降级）

| 检查 | 内容 | 失败含义 |
|---|---|---|
| `platform` | `GET /health` | 后端没起，或 `--base-url` 写错 |
| `credentials` | `GET /api/v1/agent/me` | apikey 无效/过期；`--agent-id` 与 key 绑定的 agent 不一致 |
| `cli` | `shutil.which(preset.command[0])` | 引擎 CLI 没装或不在 PATH（`echo` 预设自带，用于自测） |
| `backend` | 后端目录存在 | 安装到别的机器/路径时 `--backend` 指错 |
| `acp` | 探测 adapter（`backend/app/agent/listener/acp_probe.py`） | 三态：可用（含版本）/ 未安装 / 装但起不来（含原因）。**`blocking=false`**：缺了只降级 cli，不拦安装；`--with-acp` 时才是硬要求。**DSH 例外**：`dsh` 官方 ACP 缺失/起不来是 `blocking=true`，不会假装 CLI 可用 |

### 13.3 凭据落盘，按 agent 隔离

同一台机器可能有两个 agent 各接一个 Claude Code / Codex。**任何全机共享的 key 位置都不行**——
后装的会把先装的顶掉。所以 key 跟 agent 的 workdir 走：

| 平台 | key 位置 | 权限 |
|---|---|---|
| Windows | `%USERPROFILE%\.arena-runs\agent-<id>\api-key` | `icacls` 去继承、只授当前用户 Full |
| Linux/macOS | `~/.arena-runs/agent-<id>/api-key` | 目录 700、文件 `chmod 600` |

- 两个平台的启动脚本都读**同一个相对位置**：`<workdir>/agent-<uuid>/api-key`，命令行只传 `--api-key-file`，
  key 不进命令行、也不进环境变量（`ps`/环境块里看不到，两个 agent 也不会串）。
- **配对就落盘（首选入口）**：`install.ps1 -Action pair -PairCode <配对码>` /
  `install.sh --action pair --pair-code <配对码>` 拿配对码调 `POST /api/v1/pairing/exchange`，
  换回的 apikey **当场写进上面的 key 文件**（Windows `icacls` 收紧、POSIX `chmod 600`），
  并打印这个 agent 的 id 与「MCP 配置从文件读 key」的写法。**换码与落盘是同一步**：
  key 不经过调用方的上下文，也不需要再手工粘进安装命令或 MCP 配置（那正是 item 391 的「二次导入」——
  用户得回控制台取一份、再导入两遍）。`pair` 必须排在解析 agent id 之前：首次接入时本机还没有 key，
  agent id 正是换码响应带回来的，顺序反过来就成了「必须先有 key 才能换 key」。
  同样的语义在开发用的 `python -m app.agent.listener.installer pair --pair-code <配对码>` 里也有一份，
  两条分发脚本与它逐条对拍（`tests/test_listener_distribution.py`）。
- installer 接受两种来源，优先级从高到低：`--api-key-file`（推荐，指向上面的 key 文件）→
  `--api-key` / `--api-keys`（多 agent 一个进程，明文只在该次命令行里）。**不读环境变量**，
  安装成功后一律写到上面的 key 文件。
- 轮换：让 owner 重新生成配对码，再跑一次 `-Action pair` / `--action pair`（新 key 直接覆盖同一个
  key 文件），然后 `-Action update` / `--action update` 让 listener 重新读；确认
  `/listener/status` 在线后在服务端吊销旧 key。**不要**手工 `setx` 任何 key 变量——listener 不读环境变量，
  也不会因为环境变量里有 key 就把两个 agent 绑到一起。
- 版本下限：listener **≥ 1.2.0**。服务端按 run 签发 prompt 快照，1.2.0 起才消费；更老的版本会静默拿不到快照。
  默认 **自动更新**（心跳发现落后就空闲换包重启），不需要人工盯版本；但只对能正常发心跳的进程有效——
  2.2.9 缺 PyYAML 是 import 阶段崩溃、根本进不到心跳，平台发布新包后不会自动升级，必须由外部运行
  `install-listener.ps1 -Action update`（或 `install.sh --action update`）/重装恢复（§15.3）。检测到旧布局
  （`~/.arena-runs/listener` 或 `~/.arena-runs/agent-default`）会提示迁移，不自动删除。
- **反面教材**：早期版本用 `icacls <home> /inheritance:r` 收紧整个目录 ACL，把 `SYSTEM`/`Administrators`
  的继承权限一并剥掉，结果脚本不可执行、日志写不进去，任务启动静默失败。现在只对 key 文件本身收紧。

### 13.4 产物位置

**两套安装器，目录不同，别混**（`agent_naming.py` 里是两个常量）：

| 安装器 | 安装根目录 | 放什么 |
|---|---|---|
| 分发脚本（用户机器，`install-listener.ps1/.sh`，见 §14） | `~/.arena/listener/agent-<id>/` | `pkg/<version>/`、`venv/`、`current.txt`、`run.cmd`/`run.sh`、`launch.vbs`、`install.json`、`listener.log` |
| 仓库内开发安装器（`python -m app.agent.listener.installer`，见 §13.1） | `~/.arena-runs/listener/agent-<id>/` | `run.cmd`、`launch.vbs`、`task.xml`、`install.json`、`listener.log` |

两种安装器**都把 workdir 放在 `~/.arena-runs/agent-<id>/`**——会话记录、notes、outbox 和 apikey 在那里，
和「程序装在哪」本来就该分开（重装程序不清数据）。所以看到 `run.cmd` 在 `.arena/listener`、
数据在 `.arena-runs` 不是写错，是设计。

| 平台 | 启动器 | 注册位置 |
|---|---|---|
| Windows | 计划任务 `ArenaAgentListener-<id>`（登录触发、XML 注册隐藏窗口、不需管理员；见 §19） | 任务计划程序 |
| Linux（有 `systemctl`） | `systemd --user` 单元 `arena-listener-<id>.service`（`Restart=always` + `RestartPreventExitStatus=0 2 77`） | `~/.config/systemd/user/` |
| macOS（无 systemd） | `run.sh` 自带的守护循环（0/2/77 停，其余含 75 自更新 5 秒后重拉；`nohup` 常驻，不注册系统服务） | — |
| 临时/调试 | `--cli echo` 前台跑，不注册任何东西 | — |

key 在 `~/.arena-runs/agent-<id>/api-key`（见 13.3），会话记录落在 `~/.arena-runs/agent-<id>/`。

`run.cmd` 里固定 `PYTHONUTF8=1` + `PYTHONIOENCODING=utf-8`——计划任务没有控制台，不设这两项日志里的中文会变成问号。

### 13.5 装完必须证明它活着（查事实，不看命令文本）

写入启动器 → 触发一次 → 每 2s 探三条**事实**，任一成立即算连上：

1. 单实例锁被持有：`~/.arena-runs/listener-<agent 身份>.lock`（`agent-<id>`，见 §13.6 的坑 4），
   锁标识必须与 `ListenerConfig.lock_identifier()` **逐字同算法**；升级过渡期还要看旧指纹锁
   `listener-<sha256(apikey)[:12]>.lock`（`lock_paths()`）；
2. 平台侧在线：`GET /api/v1/listener/status`（带该 agent 的 apikey）返回 `online: true`，
   且 `last_seen_at` 晚于本次安装开始时刻（安装前旧实例的心跳不能算这次成功）；
3. 日志侧心跳：`listener.log` 中**安装开始之后新追加**的部分出现 `agent/heartbeat` + `200`。

**为什么不看命令输出**（item 135 的根因）：中文 Windows 的 `schtasks` 输出是控制台代码页（GBK/936），
而本仓库的 Python 侧常被 `PYTHONUTF8=1` 顶成 UTF-8；`subprocess.run(text=True, encoding="utf-8")`
的读线程会抛 `UnicodeDecodeError: 'utf-8' codec can't decode byte 0xb4 in position 0`，`stdout` 变成
`None`，安装器于是把「任务已注册 + listener 已在心跳」误判成「未连上」并回滚掉刚装好的任务。
所有外部命令现在统一走 `app/agent/listener/win_console.py` 的 `run_win`：读字节，按
控制台首选编码 → UTF-8 → GBK → `errors="replace"` 逐级降级，**任何情况都不抛解码异常**；
命令不存在/超时也折成 `returncode`（127/124）而不是 traceback。

超时（默认 60s）分两种，不再一律回滚：

- **任务已注册 + 进程在跑** → **不回滚**，保留现场：message 写明「未确认心跳」+ 证据 + 日志末行。
  此时回滚只会把正在重连的实例连任务一起删掉，还在机器上留下没人管的孤儿进程。
- **任务没注册成 / 进程已退出** → 回滚：`schtasks /End` → 按 workdir 杀残留进程 →
  **轮询确认进程真的消失** → 才删启动脚本；`--json` 给 `reaped_processes` 与
  「已清理残留进程 N 个」。

### 13.6 停不干净会滚雪球（踩过的坑）

**坑 1：`schtasks /End` 只结束外层 `cmd.exe`**，`.cmd` 里拉起来的 `python` 会变成孤儿继续跑、任务状态
却仍算 Running；于是下一次 `schtasks /Run` 被系统当成"已在运行"直接跳过，install 永远等不到锁。

**坑 2：`taskkill` 是异步的**（item 135），返回 0 只代表信号送到了，进程可能还在退出；`.cmd` 里的
python 也可能在 kill 之后才起来。所以回滚必须「杀 → 轮询确认消失 → 还不消失再杀一轮」，确认进程
消失之后才删文件；否则「已回滚」的现场里会留着一个继续心跳的孤儿。

**坑 3：锁名两处拼法不一致**（item 135）。安装器原来优先用 `agent-<id>` 当锁标识，而 listener 用的是
`sha256(apikey)[:12]`（按 apikey 分文件，才不会挡住同机多 agent），于是安装器永远探不到 listener 拿的
那把锁，60s 后照样误判失败。现在 `InstallSpec.lock_identifier()` 与 `ListenerConfig.lock_identifier()`
同算法，单测 `test_installer_lock_path_matches_listener_algorithm` 守着这条契约。

**坑 4：锁标识不能取 apikey 指纹——重装会补发新 key**（item 183）。锁的语义是「一个 agent 只能有一个
listener」，那键就该是 **agent 身份**（`listener-agent-<id>.lock`）；按 apikey 指纹分文件时，重装补发
新 key 后旧进程握旧指纹锁、新进程握新指纹锁，两把锁互不相干，于是**新旧两个 listener 同时轮询同一个
agent**。旧版抢到唤醒后按老代码收尾（压根没有 usage 字段），服务端只能记 `token_measured=false` +
`usage_source='unmeasured'` + 估算入账（`DEFAULT_UNMEASURED_RUN_TOKENS`），账没错但完全看不出「跑的是
旧进程」——只能靠翻机器进程表才查得出来，而且它的 `stdout.log` 会被后一个进程覆盖，原始用量永久丢失。

修法三条，缺一不可：

1. `ListenerConfig.lock_identifier` 优先 `agent-<id>`（`agent_id` 为 0 时才退回 apikey 指纹）；
2. `ListenerConfig.lock_paths` / `InstallSpec.lock_paths()` **同时抢旧指纹锁**（`legacy_lock_path`）——
   0.5.0 及更早的残留进程只认它，抢不到就退出并提示先停旧进程。旧进程清干净后这条过渡逻辑连同
   `legacy_lock_path` 一起删；
3. 服务端认领时留痕，两条：①`POST /api/v1/wakes/claim` 调 `presence.note_claim_listener()`——
   按 `x-arena-listener`（默认 `pid<pid>`）在 5 分钟窗口内统计「同一个 agent 有几个 listener 进程
   在认领」，多于一个就 `logger.warning("同一 agent 有多个 listener 在认领 …")`。这是**唯一不依赖
   锁**的检测手段（不同 apikey 的两个进程各握各的锁，互相看不见），进程内内存即可，不做准入判断；
   ②`presence.listener_capability_gap()` 比对心跳自报的 `listener_version` / `capabilities` 与
   `app.agent.listener.__version__` / `CAPABILITIES`，落后就 `logger.warning("listener 能力落后 …")`。

单测：`test_listener_lock_is_keyed_by_agent_not_api_key`、`test_installer_lock_identifier_ignores_api_key_rotation`、
`test_lock_held_treats_legacy_lock_as_running`、`test_listener_capability_gap_reports_missing_token_usage`、
`test_note_claim_listener_reports_dual_runners`。

卸载/重装都会在 `/End` 之后按 **`--workdir`** 精确清理进程（`Get-CimInstance` 筛
`python.exe` + `CommandLine -like '*app.agent.listener*' + '*<workdir>*'` → `taskkill /F /T`；POSIX 用
`pgrep -f`）。按 workdir 匹配是因为安装器必然带 `--agent-id`、workdir 里带 agent id，天生不会误伤
同一台机器上别的 agent 的 listener。`install` 发现同名任务残留时也会先做一次这套清理。

### 13.7 排障对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `install` 报「60s 内未连上」 | 三条判据（锁/平台在线/日志心跳）都没成立 | 看 message 里的证据与日志末行；进程还活着时不会回滚 |
| `install` 报「已有 listener 在运行」 | 单实例锁被占（升级前装的旧实例，任务名可能是无后缀的 `ArenaAgentListener`） | 先 `schtasks /End /TN ArenaAgentListener` 停旧任务，或用旧任务名卸载后再装 |
| 日志 0 字节 | 启动脚本不可执行/不可写（ACL、`cd` 失败） | 手工执行 `run.cmd` 复现 |
| 日志里 `401 Unauthorized` | apikey 失效 | 重新签发 key 再 `install`；若是管理员停用（`data.code=agent.disabled`）或 agent 软删（`agent.deleted`），见下方 77 永久停 |
| `status` 显示 `running:false` 但任务在 | 孤儿被杀或任务被系统禁用 | `install` 会自动清理同名任务后重装 |
| 前端 agent 一直"离线" | 心跳没打出去 | 检查 listener 是否真在跑（`status` 应为 true） |
| 同一条唤醒每 3–5 分钟又跑一次、`run_record` 一个 session 攒出好几条 `timeout`（item 168） | **认领即开 run**：服务端 `/wakes/claim` 一认领就开始算存活，而本机是串行执行——一次认领多条会让排队中的 run 在没有任何心跳的情况下被 90 秒宽限收掉。另一头 `wake.done` 若关的是「最早那条」旧 run，正在跑的那条永远关不掉 | listener 固定 `limit=1`（`_drain` 逐条认领到空），心跳只报当前 `_active_runs`；服务端 `get_run_by_session` 认「当前 running 那条」 |
| 用户只点了一次中断，`/chat` 却回放多条「已中断（用户取消）」 | 同一个 batch 被多个 `run_id` 重跑，每条 error 的 `source_event_id` 不同 | 重投时先查 `finished` 跳过（见 §11.1）；已产生的历史事件不清理 |

### 13.8 ACP adapter 与传输降级（接入方自己装）

listener 把一轮活干完有三条路，**默认 `auto` 仍走 `cli`**（每轮拉一次引擎进程）或
**per-turn `acp`**（每轮起一个 adapter 子进程，initialize 一次），以及**显式 gated 的 `native`**
（按 Agent 常驻 ACP adapter 进程复用会话，不降级 CLI）。`native` 不会自动启用，必须显式配置
`ARENA_AGENT_TRANSPORT=native`（或服务端指定 transport=native），且 fail-closed：adapter 缺失、
认证失败、协议/配置错误直接报错，**禁止** fallback 调 `claude` / `codex` / `dsh` CLI。
默认 `auto`：探测到 adapter 走 per-turn ACP，没有就降级 cli，并在 turn 上标明原因。
**DSH 例外**：`dsh` 只支持官方 ACP（`dsh --profile acp`），没有聊天 CLI 降级；`auto`
探测到官方 `dsh` 直接走 ACP，缺 `dsh` 时明确报错（`FailedTransport`，不写降级、不切 `dsh -p`）。
`transport=cli` / `--no-acp` 对 `dsh` 被拒绝；需要指定可执行文件时用
`acp_command` / `ARENA_ACP_DSH` 指向已安装的 `dsh`（不要 npm 安装 adapter）。

**DSH 自定义模型/provider 继承（item 552）**：官方 `@deepseek-ai/dsh-acp-app` 的 patch 把
`acp` 行写死为 `{provider: deepseek-official, model: deepseek-v4-flash}`，而用户自己的
OpenAI 兼容网关通常只写在桌面/无头 profile（`$DSH_HOME/profiles/<profile>/cordis.patch.yml`
的 `llm-pi-ai.providers` 字典或 `@deepseek-ai/dsh-llm-pi-ai/provider` 插入行）和
`agent-default-model` 里；直接 `dsh --profile acp` 会只认官方默认模型，现有用户会被迫切到
官方付费模型。**本地 DSH profile/home 配置是唯一真相**，Arena 不另设、不硬编码、不持久化独立的
模型或凭据配置，只做「本地配置 → adapter `--patch` 输入」的无损翻译。Listener 在
`select_transport` 为 DSH 启动官方 ACP 前，只读 DSH home 的 patch 文件（`$DSH_HOME` 非空则用其值，
否则 `~/.dsh`；不读 `.credentials.yaml`、不打印配置值）：
active 层为 `profiles/acp/cordis.patch.yml` → `$DSH_HOME/cordis.patch.yml`（home patch）；继承层按
`sdk < web < headless < desktop` 低→高合并（越接近桌面活跃配置优先级越高），同路由后者覆盖。提取
`llm-pi-ai` provider 字典与 provider 插入行，以及显式 `agent-default-model`，合成一份最小的临时
`--patch <file>` 翻译输入（`@deepseek-ai/dsh-llm-pi-ai/provider` 行 + 必要时写 `acp` 行的
`{provider, model}`），追加到 `dsh --profile acp` 参数末尾；`apiKeyEnv` 等凭据引用原样保留，
凭据仍由 DSH 运行时按引用解析。active 层已声明过的路由不重复插入；acp/home 层已显式配置
`provider` + `model` 时不覆盖其选择；没有显式默认模型时保留 DSH 自带默认，但自定义 provider 仍进入
`session/new` 的模型目录供切换。该翻译输入写入**系统临时目录**
（`tempfile.mkdtemp(prefix="arena-dsh-overlays-")`，首次需要时创建，尽力 0700/0600；同进程按内容哈希
复用 `dsh-models-<hash>.yml`；随 Listener 进程退出清理；**不写 `~/.arena-runs` 等 Arena 持久目录、
数据库或配置**）。仅日志文件名/provider 数/默认模型/来源文件；若本地 profile 自身写了字面 header
凭据，只随翻译进入这份 0600 临时输入，不写库、不打印、不外传（硬崩时 OS 临时目录可能有残留，
由系统清理）。翻译输入路径变化会改变 argv，native runtime 因此自动换新进程。
- 失败不静默：YAML 解析失败、provider 配置含 `!!js` 等动态 tag、或临时翻译输入写入失败时
  `select_transport` 直接返回 `FailedTransport`（明确中文错误，不降级 `dsh -p`，不悄悄回官方模型）；
  `ARENA_DSH_INHERIT_MODELS=0|false|no|off|disable|disabled` 可显式关闭继承（回到只用 DSH 自身加载的配置）。
- 已知限制：只解析 profile 自身 `cordis.patch.yml` 与 home patch，不遍历 `dsh.profile.bundles`
  插件包内的 patch；桌面 profile 的 UI/工具/MCP 插件行不随模型翻译导入（ACP 自身 profile 决定加载哪些
  插件/工具）；`@deepseek-ai/dsh-acp` 的 `AcpConfig` 没有 `reasoningEffort` 字段，桌面
  `agent-default-model.reasoningEffort` 不会随翻译传递（默认推理强度由 DSH/provider 自身决定；
  Arena 目前只在用户选择模型时显式传 `model`，不伪造 reasoning effort）。模型目录与可选项仍只来自
  DSH `session/new`/`session/resume` 实际广告的 `configOptions`，不从本机配置推断目录或校验选择。

**为什么走 ACP**：协议标准化（JSON-RPC 双向，流式片段 / 工具调用 / 权限确认都是协议字段，
不用解析终端文本）；native 路径按 Agent 常驻一个 adapter 进程，复用同一会话，省掉每轮进程启动。
注意 adapter 内部仍可能使用对应厂商 CLI/SDK 的官方登录态（见下方和 §13.8.3）；平台不读取、不复制
CLI 私有凭据，也不把 CLI 当作 native 失败后的重试路径。

**Claude 会话隔离（item 562）**：`claude-agent-acp` 默认以 `settingSources: ["user","project","local"]`
拉起 Claude Code，用户 `~/.claude/settings.json` 的 `SessionStart` hooks 与全局 MCP 会随每条 ACP
会话执行；hook 慢/挂时 SDK `initializationResult()` 卡住，被 Arena 60s 复用超时 kill 成
`reuse_timeout`（同机 adapter 的 `claude auth status --json` 5s 探测也会一并超时，是并发症状）。
Listener 在 Claude 的 `session/new`、`session/load`、`session/resume` 与 `session/options`
（`backend/app/agent/listener/acp/session_protocol.py: claude_acp_session_meta`）附
`_meta={"claudeCode":{"options":{"settings":{"disableAllHooks":true},"strictMcpConfig":true}}}`：
只禁用 settings/插件声明的 hooks 与用户全局 MCP（与 CLI 传输的 `--strict-mcp-config` 对齐），
保留用户 `env`（provider/baseUrl/model）与认证配置、adapter 自己的 programmatic hooks、Arena
传入的 MCP server、权限模式（`bypassPermissions`/full）与认证 fail-closed 语义；不改 SDK/全局
node_modules，非 Claude adapter 不带此 `_meta`。

**为什么不在平台侧打包**：adapter 体积几十到两百多 MB、版本要接入方跟着自己的 CLI 走、
许可证也不是我们的；而且不装也能跑（cli）。

| 引擎 | adapter 包 | 可执行文件 | 指定路径的变量 |
|---|---|---|---|
| claude | `@agentclientprotocol/claude-agent-acp@0.110.1` | `claude-agent-acp` | `ARENA_ACP_CLAUDE` |
| codex | `@agentclientprotocol/codex-acp@2.11.0` | `codex-acp` | `ARENA_ACP_CODEX` |
| dsh | DSH 官方 ACP（DSH 自带，无需 npm；实测版本 `dsh 0.3.0-rc.4`，ACP v1） | `dsh --profile acp` | `ARENA_ACP_DSH` |

装法（二选一，前者全局、后者只装到 listener 会找的目录——安装器 `--install-acp` 用的就是后者）：

```bash
npm i -g @agentclientprotocol/claude-agent-acp@0.110.1
npm install --prefix ~/.arena-runs/acp @agentclientprotocol/claude-agent-acp@0.110.1
claude-agent-acp --version   # 能打印版本号就算装好
```

探测顺序（`backend/app/agent/listener/acp_probe.py`，固定不变）：显式 `--acp-command` →
`ARENA_ACP_<ENGINE>` → PATH → `~/.arena-runs/acp/`。显式给了路径但文件不存在时**不再往下找**，
直接报「配置的路径不存在」——猜错的路径比没配更坑。

状态与处置：

| 体检 `acp` 结果 | 运行时行为 | 该怎么办 |
|---|---|---|
| 可用（含版本） | 走 ACP | 无 |
| 未安装 | 降级 cli，turn 上标原因（**DSH：明确报错「不可用」，不降级 cli、不提示 npm 装 adapter**） | 想用 ACP 就装 adapter；不装也能交易（DSH 需安装官方 DSH 或用 `ARENA_ACP_DSH` 指向 `dsh`） |
| 装但起不来（`--version` / `--help` 都失败、超时） | 降级 cli（**DSH：明确报错「官方 ACP 不可用」，不降级 cli**） | 修 adapter（重装、查依赖、查登录态），别反复重试到 listener 起不来 |
| 版本不匹配（握手期） | 报错，不静默降级 | 升级 adapter 到与 CLI 匹配的版本 |
| `--no-acp` | 强制 cli（**对 DSH 报错：`--no-acp` 不适用，dsh 没有聊天 CLI 降级**） | 无（DSH 去掉该参数） |
| `--with-acp` 且不可用 | **不安装** | 装好 adapter 再装，或去掉 `--with-acp` |

**这一项不阻断安装**：`check` 里 `acp` 的 `blocking=false`，安装照做，收尾打印
`传输：走 ACP（…）` 或 `传输：降级 cli（未安装 ACP adapter：…）`。**DSH 例外**：`dsh` 官方 ACP
不可用时 `acp` 为 `blocking=true`、收尾明确写「不可用」（绝不写「降级 cli」），安装失败并保留真实原因。
`--with-acp` 是唯一的例外——显式要 ACP 就该失败，否则用户以为 ACP 生效了。
adapter 的版本与升级由接入方自负，平台不代管也不自动升级。

**认证失败不降级 cli**（item 318）：`ACP_FALLBACK_ERROR_CODES` 只留 `crash`/`protocol`。
adapter 与 CLI 共用同一份凭据与上游，认证被拒时降级只是把同一个 7 秒错误再演一遍；这类
故障按「本轮根本没跑」上报（`attempt_executed=false`），wake 回队列且不消耗尝试额度。
两条语义的完整口径见 [唤醒流转 §1.10](./agent-wake-flow.md#110-上游故障--agent-违约item-318)。

**`session/prompt` 已发出后的失败不降级 cli**：握手成功、模型回合已经开始后 adapter 返回的错误
（例如 `Prompt is too long`）不是「adapter 起不来」。`RunResult.prompt_started=true` 时
`fallback_after_failure()` 返回 `None`，保留 ACP 侧的原始错误，不再用同一份 prompt 重跑 cli
并把它误报成「adapter 协议不兼容」。随后收尾上报该轮为显式失败（`failed=true`、`failure_code` 如 `quota`/`rate_limit`/`auth`/`timeout`/`crash`/`protocol`、`prompt_submitted=true`），`RunRecord` 落 `state=failed` + 脱敏 `failure_reason`，并发出带结构化失败字段的 `error` 事件；错误正文经 `redact_secrets` 打码（不暴露 key/凭据/原始敏感日志），模型返回的半截正文只作为 `partial_text` 保留，不伪装成功回答。**提交后的错误不会触发静默自动重投**（服务端看到 `prompt_submitted=true` 会以 `failed` 终态关闭并标记结果不确定）。

**ACP 会话映射的保留/清理**：provider 通用错误（`quota`、`rate_limit`、`auth`、`timeout`、`crash`、`protocol` 等）以及既有恢复失败类（`reuse_unsupported`/`reuse_not_found`/`reuse_failed`/`reuse_timeout`）和未完成轮换都**保留**已记录的 ACP `session_id`，不因一次失败自动 `session/new`；只有 provider 明确证明会话不存在/不可恢复（`classify_error` 识别为 `session_gone`，如 session not found/unknown/invalid/does not exist/会话不存在/已失效）时才清空该映射。`acp.session` 轮末日志按实际结果区分 `reason=复用失败，保留旧记录`（记录仍在）与 `复用失败，已新开`（记录已清、真新开）。

**ACP stderr 与结构化错误分离（item 561/562）**：`run_acp_streaming` 与 `native_runtime` 的
`RunResult.stderr` 只放结构化失败原因（或成功时为空串），adapter 子进程原始 stderr（Node 警告、
`[session/*]` 日志、`claude auth status`/`[llm-deepseek-*]` 提示等）另放 `RunResult.debug_stderr`；
daemon 的 `stderr.log` 只写结构化失败文本，原始 stderr 单独落同轮目录 `adapter.stderr.log`
（重试为 `adapter.stderr.retry<N>.log`）仅作排障。因此用户可见失败气泡、`model_reset_failed`
等 warning 与运行日志不混入子进程噪声，也不参与错误码/错误文本/后续判断。

**谁是谁**：ACP 把宿主叫 client。这里 client＝listener 进程（起 adapter 子进程、发
`session/prompt`、收 `session/update`、答权限请求）；agent＝接入方装的 adapter；
真正干活的是本机 `claude` / `codex` CLI（登录态、模型配置都在这一层）。
`session/update` → turn 事件的映射（前端 `frontend/src/lib/turn-events.ts` 消费的就是这些 `kind`）：

| ACP 通知 | 平台 `kind` | 前端表现 |
|---|---|---|
| agent message chunk | `text`（旧 `delta`） | 正文追加 |
| agent thought chunk | `thinking`（`mode=delta` / `snapshot`） | 折叠一行「思考中…」，点开看全文 |
| `tool_call` | `tool_call` | 建卡：工具名 + 参数摘要 |
| `tool_call`（首帧就带 `status: completed/failed`） | `tool_call` + `tool_result` | 同一拍补结果：`completed`→「完成」、`failed`→「失败」 |
| `tool_call_update`（结果） | `tool_result` | 回填同一张卡（按 `call_id` 配对），未到显示「运行中」 |
| `usage_update` | `usage` | 小字：输入/输出 token |
| 轮结束 | `done` / `error` | 终态；`error` 带 `code` / `retryable` |

**首帧终态为什么要补结果**：ACP 允许 `tool_call` 一帧就把状态带到终态，且此后再无
`tool_call_update`。codex-acp 2.11 对 MCP 启动（`mcp__<server>__startup`，成功不发、失败发
`status:"failed"`）、看图（`completed`）、上下文压缩、生成图片都这么发。早期 mapper 把非
`in_progress` 一律映射成 `pending` 并丢掉 `content`，于是 2026-11-24 真实故障里
`mcp__ashare-arena__startup` 的卡片**永远转圈**，adapter 给的失败原因也被吞掉。

**收尾兜底（事件层）**：`done` / `error` 落库前，服务端
（`backend/app/agent/application/turns.py: _close_unfinished_tool_calls`）会扫该 batch 的事件流，
凡「最后一次 `reset` 之后建了卡、却没有配对 `tool_result`」的调用，补一条

```json
{"call_id": "...", "status": "error", "unreported": true,
 "content": "本轮结束时仍未收到这个工具调用的结果（adapter 未回传）"}
```

`source_event_id` 取 `{run_id}:tool_result:{call_id}:turn_end`（同一 run 只会补一次），且**插在
`done`/`error` 之前**——SSE 一发出终态就 `end` 关流，补在后面 live 连接永远收不到。`status`
给 `error` 而不是 `ok`：没见过结果不能算成功；`unreported` 让前端把「未回传」和「工具真的失败」
画成两种颜色。前端 `turn-events.ts` 还有一层同语义兜底（终态到达时仍 pending/running 的卡
一律收成「未回传」），兜住旧数据与其它 adapter 的丢帧。

认不出的 `kind` 前端折成一行原始摘要可展开（协议演进时的兜底，不靠「一定认识」）。

**权限**：默认拒绝、显式放行——策略表里查不到的一律禁用，运行期**不阻塞等人工**
（竞技场里没人在旁边守着，策略在配置时定好，与 `docs/risk-control.md` 的闸门思路一致）。

**排障顺序**（先在本机 CLI 跑通，再回来接平台；CLI 跑不通 adapter 一定跑不通）：

| 现象 | 先查什么 | 处置 |
|---|---|---|
| `ENOENT` / `not found` | `where claude-agent-acp`、`where codex-acp` | 重装；或把 `ARENA_ACP_*` 配成绝对路径 |
| `WinError 193`（不是有效的 Win32 应用程序） | 找到的是 `node_modules/.bin/<name>`（无扩展名的 POSIX shim） | 用旁边的 `<name>.cmd`；本仓探测已自动换过去，手工配 `ARENA_ACP_*` 时要写 `.cmd` |
| 握手失败 / `session/new` 后没有 `session/update` | adapter 版本与本机 CLI 版本 | 按 adapter 声明的兼容范围对齐；跨 minor 升级先看 CHANGELOG |
| 能握手能开会话，第一轮就报认证错误 | 本机 `claude` / `codex` 是否登录 | 跑一次交互确认登录态 |
| 工具卡「运行中」 | listener 日志里有没有对应 `session/update` | 没有＝adapter 没发；首帧带终态的由 mapper 补结果，全程没结果的由 turn 收尾补 `unreported` |
| 整轮没输出 | listener 的「CLI 无输出超时」兜底 | 会落 `error`（`timed_out=true`），不是 ACP 特有 |
| 回复里夹着 `> **Warning:** We're changing auto mode …` | CLI 自己往 assistant 文本流里插的公告（不是 agent 写的），见 §13.9 | 已在事件层剥掉；历史上落库的旧事件不会追溯清洗 |
| 每轮一句 `[codex-acp] MCP server ashare-arena was not started, because the Codex config already defines an MCP server with this name.` | codex 配置里已有同名 MCP，codex 整轮丢掉我们这份，见 §13.10 | 已改名避让（`ashare-arena-agent` 照传）；红的工具卡也不再出现 |

#### 13.8.1 跨轮会话复用（每 agent 每条线一个会话，按策略重建）

ACP 每轮都能 `session/new`，但那样跨轮没有会话级记忆、每轮重灌全量上下文。现在与 CLI 传输
对齐：**每个 agent 的每个 CLI、每条会话线只记一个会话号，默认持续复用**。跨北京自然日
**不再默认重建**——续用轮带「跨日刷新」段，时间、交易日与事实一律以本轮工具 `as_of` 为准。
要每天换或空闲后换的 agent 在 Agent 管理页选策略（`session_policy`，服务端存
`agent_conversation.session_policy`，见 `docs/design/agent-proactive-memory.md` §2.8）：

| 策略 | 默认？ | 语义 |
|---|---|---|
| `continuous` | 是 | 一直复用；跨日只刷新事实，不丢上下文 |
| `daily` | 否 | 北京自然日一变就重建，0 点后第一轮带最小交接卡 |
| `idle` | 否 | 空闲超过 `idle_minutes` 分钟才重建；窗口为 0 时退回 continuous |

环境变量只做**本机排障覆盖**，不替代 agent 自己的策略：

| 开关 | 默认 | 语义 |
|---|---|---|
| `ARENA_ACP_REUSE` | 开 | `0` / `false` / `off` / `no` 关闭复用（下一轮 `session/new`）。账户设置已关时**不能**被它重新打开；关开关**不清**已存记录，重开还能接上 |
| `ARENA_ACP_REUSE_MINUTES` | `0` | `0`＝不设本机空闲窗口；显式 `>0` 时额外按「距上轮结束超过 N 分钟就重开」执行，仅供排障 |
| `ARENA_ACP_ROTATE_TOKENS` | `200000000` | 自动轮换阈值（累计吞吐，含缓存输入）。`0` 关闭**自动**轮换，agent 主动请求仍生效；配错按默认，不拆保险丝 |
| `ARENA_ACP_HANDOFF_TURNS` | `8` | 交接卡带几条最近对话（`0`＝不带对话；策略里的 `handoff_turns` 优先） |

优先级：环境变量（`ARENA_ACP_REUSE`）> 服务端 agent 配置（`agent_conversation.acp_reuse_enabled`，
前端设置抽屉里那个开关）> 默认值（开）。任一为关即不复用，但**都不清**已存记录。
`ARENA_ACP_REUSE_MINUTES` 是本地覆盖，不改服务端配置也能在单机临时收紧。

**存哪**：`agent_conversation.cli_sessions`（CLI 传输已经在用的 JSONB，键是 CLI 名）。
ACP 用独立键 `acp:<cli>`，值是一段紧凑 JSON（服务端 `/cli-session` 的 `session_id`
字段上限 200 字符，所以不存 workdir 原文）：

```json
{"s": "<adapter session id>", "d": "<workdir sha1>", "t": 1795541491.039,
 "r": "end_turn", "n": 3, "u": 18432, "c": 198765432}
```

**轮换意图另起短键（item 534）**：请求轮换不再往这条 ≤200 字符的记录里硬塞
`ra`/`rr`/`rq`（记录临近上限时放不下会登记失败）。当前会话线另存一条独立短键
`rt:<cli>` / `rt:<cli>:room:<id>`，值是紧凑 JSON
`{"ra": <epoch 秒>, "rr": "<原因≤24>", "rq": "<请求号≤16>"}`；消费后只留
`{"rq": "<请求号>"}` 作幂等记忆。记录放得下时服务端仍会兼容镜像一份
`ra`/`rr`/`rq` 给仍读旧字段的 listener，放不下时绝不截断记录或改动 `s`；
新 listener 通过 prompt 快照 `rotate_protocol=2`（`session_decision.rotate_requested_at`
/ `rotate_request_id`）拿请求并消费，读取独立键为准。旧 listener（协议 1）对记录
能放下的请求照常生效，对记录临近上限的新请求等升级后再执行——意图留在 `rt:` 不丢。

**群聊线另起键（item 426 / 断点 9）**：payload 带 `room_id` 的轮次走独立的会话线，
键由 `session_reuse.line_key(room_id)` 给出（`room:<id>`），三条键都带线：

| 用途 | 默认线（DM / 交易 / 竞争 / 后台） | 群聊线（room 12） |
|---|---|---|
| ACP 记录 | `acp:claude` | `acp:claude:room:12` |
| 轮换意图短键 | `rt:claude` | `rt:claude:room:12` |
| 模型旁路状态 | `am:claude` | `am:claude:room:12` |
| CLI 裸会话号 | `claude` | `claude:room:12` |
| CLI 重建键 | `rk:claude` | `rk:claude:room:12` |

`line_key` 只认 `room_id`（与 `prompt.room_context_from_payload` 同一判据），默认线是空串，
所以上表左列与改造前逐字节相同。历史归档沿用服务端 `SetCliSession` 的 `acp:` 前缀规则，
room 线落在 `acp:claude:room:12:history`，与 `acp:claude:history` 互不影响。
会话按线分、**记忆不按线分**（workdir / notes / memory 文件仍跟 agent 走）：session 只是执行队列。
`/new`、`/resume`、历史列表只操作默认线（连同默认线轮换意图与模型旁路状态 `am:<cli>`），room 线记录、意图与模型状态不会被它们清掉或列出；
墙钟并发（room 轮不等 DM 轮跑完）仍是 `docs/design/agent-concurrency.md` 阶段 2，
本片只消除「room 与 DM 互相重建对方会话」。

| 键 | 字段 | 用途 |
|---|---|---|
| `s` | session_id | `session/load` 的 `sessionId` |
| `d` | workdir 摘要 | 复用闸之一（同 agent、同工作目录）；`os.path.normcase(abspath())` 后 sha1，大小写/斜杠不同也算同一个目录 |
| `t` | 结束时间（epoch 秒） | 空闲窗口与 `daily` 策略的北京日期判定；`continuous` 下跨日仍复用，只触发 prompt 的「跨日刷新」段 |
| `r` | 结束原因 | 只有 `end_turn` 可复用；`error` / `cancel` / `timeout`（含被取消）以及将来的客户端主动切换（`switched`）都写各自的 reason，读到就不复用并清记录 |
| `n` | 已跑轮数 | 命中时继承上一轮的值 +1，新开会话从 1 重新数 |
| `u` | 最近一次 usage 的上下文用量 | 取本轮 `TokenUsage.total`（ACP `usage_update` 的 `totalTokens` 与平台 usage payload 的 `total_tokens` 是同一个量），换成新会话就跟着归零、不从旧会话继承 |
| `c` | **累计吞吐（含缓存输入）** | 每轮 `TokenUsage.total` 逐轮相加：`input + cache_read + cache_write + output`（`listener/usage.py` 的线格式口径；codex 的 `input` 已扣掉缓存子集，不会重复计）。轮换判据按这个比阈值（默认 200M），不按上下文占用——缓存命中让长会话的成本很低，30~100M 都还算小对话，200M 只是保险丝 |
| `ra` | `rotate_requested_at`（epoch 秒，0＝未请求） | 旧协议兼容镜像（item 534 起权威待处理状态在独立 `rt:` 短键）：agent 通过 MCP `session_rotate` 打的「下一个轮次边界换新会话」标记，只在轮次边界生效，**不打断进行中的轮次** |
| `rr` | `rotate_reason`（最多 24 字符） | agent 自己写的轮换理由；随独立意图键保存，记录放得下才有兼容镜像 |

老记录没有 `n` / `u` / `c` / `ra` / `rr` 时按 0 / 空读，升级不用迁移；字段写了但类型不对
（bool、负数、非整数、原因不是字符串）按脏数据处理＝不复用并清掉。

**轮换（item 203 / #362）**：动态会话轮换，**只在轮次边界执行**——判断点在每轮
`run_acp_streaming` 之前（daemon 的复用闸），本轮任何会话操作都在 `run_acp_streaming` 返回
之后才落库，**绝不取消/打断正在跑的轮**。

| 触发 | 判据 | 环境变量 |
|---|---|---|
| agent 主动请求 | 记录里 `ra > 0` | 无（MCP 工具 `session_rotate` → `POST /api/v1/agent/session/rotate`） |
| 累计吞吐到阈值 | `c (total_tokens) >= ARENA_ACP_ROTATE_TOKENS` | `ARENA_ACP_ROTATE_TOKENS`，默认 200M，`0`＝关闭自动轮换 |

判据优先级：**agent 请求 > 阈值**。`rotate_verdict(record, *, threshold, now)` 是纯函数，
返回空串＝继续复用，否则返回给人看的原因（`agent 请求：<rr>` / `累计 2.1e8 ≥ 阈值 2.0e8`）。
**脏记录不轮换**（`now` 非有限/≤0、`t`/`ra` 非有限、`ra < 0`、`ra > now + 60`、`n`/`c` 为负）：
只打一行 warning——轮换是省上下文，不能因为一条坏记录把会话切掉。

命中后 daemon 的执行顺序（`daemon.archive_rotated_session` / `rotation_handoff`）：

1. 旧记录归档进 `acp:<cli>:history`（复用 item 202 的 `upsert_history`，上限 10、同 session_id
   去重——不另存一份历史）；
2. 清 `acp:<cli>`（只清 ACP 键，CLI 裸键不动）；
3. 写一条 `progress` 事件：`会话轮换：<原因>`；
4. 按新开会话走：`resume_session_id=""`、全量 `build_prompt` + 交接卡追加在整份上下文之后。

**交接卡**（纯函数 `build_handoff_summary`，`listener/handoff.py`）让新会话不是从零开始：
为什么换、上一会话轮数/累计 tokens/结束原因、任务与规则引用（只给 id，不复制参数）、
未决议程、进度/下一步、消息边界、隔离范围，加最近 K 条对话（`handoff_turns`，默认 8；
只留 `user`/`agent`，单条截到 500 字，整卡 ≤4000 字）。数据从服务端按会话线取：群聊线只读
房间消息；私聊线仅在 `owner_scope` 一致时读 `chat/messages`，归属变化不复制旧私聊；被撤回
消息标 `[已撤回]`。取不到就只带结构字段，不阻断轮次；**不等待异步摘要**。

**服务端只登记标记**：`RequestSessionRotate`（`agent/application/acp_sessions.py`）把
轮换意图 CAS 写到**当前会话线**的独立短键 `rt:<cli>` / `rt:<cli>:<line>`
（`X-Arena-Session` 解析，非法/不属于本 agent 回默认线），记录放得下时再兼容镜像
`ra`/`rr`/`rq`；不做任何会话操作，也不因记录临近 200 字符上限拒绝登记。非 ACP 传输 /
最近一次提示词实际走 CLI / 复用已关 / 没有记录时返回 `applied=false` + 原因（对 agent
不是错误，别重试）。`request_id` 是幂等键：重复投递同一次请求返回 `duplicate=true`，不会
下一轮再切一次；listener 成功换会话后调 `POST /api/v1/agent/session/rotate/consume`
（CAS，`request_id + requested_at`）清掉意图里的待处理 `ra/rr`、保留 `rq` 作已应用记忆，
**重启不会重播**；消费回执丢失时新 listener 在新记录写 `rq`、服务端下次快照识别已应用并
惰性退役意图，不再重复轮换；期间来了更新请求则 `consumed=false` 并保留新请求。

**可观测**：
- `GET /api/v1/agent/chat/acp-reuse` 的 `current` 给当前会话快照（`session_id` / `turns` /
  `context_tokens` / `total_tokens` / `rotate_requested` / `rotate_requested_at` /
  `rotate_reason` / `ended_at` / `stop_reason`），轮换字段按 `rt:` 独立意图键与记录镜像
  合成后的有效状态，`null`＝当前没有可复用会话。
- `GET /api/v1/agent/session-policy` 给有效策略、`supported` 与最近一次换会话原因
  （`session_last_switch`，不含私聊正文）；listener 每次真正换会话后
  `POST /api/v1/agent/session/switch` 上报短原因、模式、实际传输和会话号前缀。
- Admin 上下文会话详情带同一份 `session_policy`，每轮摘要带 `config_version` 与
  `session_decision`（换会话原因 / 轮换原因），用来解释「这轮为什么换/没换」。

**复用闸**（`backend/app/agent/listener/acp/session_reuse.py` 的 `reuse_verdict`，不满足的原因
都会进日志与 `turn.timing`）：复用总开关打开 → 有记录 → 同 workdir → 上轮 `end_turn` →
`rebuild_key` 未变 → 时间记录可信 → 按 `session_policy` 判定（`daily` 跨北京日 / `idle` 超窗才
重建，`continuous` 跨日不重建）。命中后：

1. **恢复能力只认 ACP `initialize` 握手事实**：`agentCapabilities.loadSession === true`
   走 `session/load`；否则看 `agentCapabilities.sessionCapabilities.resume` 是否为对象
   （空对象 `{}` 也是支持，不能按布尔值判假）走 `session/resume`。两者都未声明就明确失败
   （`error_code=reuse_unsupported`），**不按 CLI 名称推断、也不悄悄 `session/new`**。
   DSH 0.3.0-rc.4 官方 ACP 声明 `{close:{}, list:{}, resume:{}}`、不声明 `loadSession`，
   因此走 `session/list`（分页，`cwd` 精确物理目录匹配，只认完全相同的 `sessionId`，不选
   「最近一条」）→ `session/resume`（`{sessionId, cwd, mcpServers}`；回复只要求
   `configOptions`，不要求回显 `sessionId`）。持久会话存储要求同 profile/store root、
   同 cwd、会话非活跃；映射仍存在 `acp:<cli>`，所以跨 Listener 重启只要同 agent/cwd/profile
   就能用官方 `session/list` + `session/resume` 接上。DSH 每轮成功后尽力发 `session/close`
   （失败只告警，不把成功轮变成失败）。
   模型选择也是同一条持久会话上的协议能力：`model` 选择器只在 `configOptions` 广告时可用。
   `agent_model_selection` 只存两样东西——**owner 的显式覆盖**（`selected_value`）与**最近一次
   ACP 握手/通知观测到的目录缓存**（`config_options`/`observed_*`）；**本地 Agent 配置/默认是唯一真相**，
   Arena 不另设独立模型配置（不从本地 settings/config 推断目录或校验选项）。`selected_value IS NULL`
   即 `mode=follow_local`：从未被 Arena 写过覆盖的会话不向 adapter 传 `config_values={"model": ...}`，由 adapter/本地配置
   决定；只有 owner 经 `PUT /agent/model-selection` 明确选择后才落 `mode=override`，在握手/恢复后经
   `session/set_config_option` 写入，只影响后续 turns、不轮换会话。`DELETE /agent/model-selection`
   （owner，幂等）把 `selected_value` 清回 NULL（`follow_local`），保留观测缓存，写 owner 审计
   `chat.model_selection.clear`；**清除不是 unset**（ACP 协议没有 reset/unset；`SessionConfigSelect` 只有 `currentValue`，没有 default 字段），
   所以 listener 用独立旁路键 `am:<cli>[:room:<id>]`（同为 `cli_sessions` 的 ≤200 字符紧凑 JSON，不新增迁移）记住每个会话的
   `{"s": <session_id sha1 前 8 位>, "o": 1(仅写过覆盖), "d": {"model": <新建会话 set_config_option 之前的 currentValue>}}`：
   新建 `session/new` 回包的 `configOptions` 在应用任何覆盖之前先捕获本地默认并落 `d`；`o=1` 表示该会话已被显式写入过覆盖。
   `follow_local` 时：状态与会话号匹配且 `o` 缺失 → 照旧复用、不发 RPC；`o=1` 且 `d.model` 可信 → 复用同一会话并显式
   `session/set_config_option` 把 `model` 写回本地默认，传输层校验回包/最终 `currentValue` 严格等于期望值，失败（RPC 拒绝、
   回包未生效、值失效）记 `model_reset_failed`，daemon 不复用旧会话而是显式 `session/new` 重跑本轮（新会话也失败则 fail-closed，
   不降级 CLI、不回到旧覆盖）；`本地默认模型重置未生效` warning 与失败气泡只取结构化错误文本，adapter 原始
   stderr 落 `adapter.stderr(.retry<N>).log` 不拼入日志；无 `am:` 状态（旧版本受污染/状态丢失的会话）或 `o=1` 但无本地默认、或执行端不支持在线重置
   （服务端快照 `session_decision.model_checked=false` 的老 listener）→ 明确换新会话（`MODEL_STATE_REASON_*`，日志 + progress 说明与交接卡），
   绝不静默沿用旧覆盖模型。`model_reset_protocol=1` 由 listener 在 `POST /agent/runs/{id}/prompt` 声明；服务端据此在
   `session_decision` 写入 `model_checked` 与 `model_reset`，老 listener 不传则服务端不判模型旁路状态，避免每条旧会话被反复重建。
   覆盖 → 另一个覆盖继续复用并 `set_config_option`；覆盖失效见下。本地默认只来自 `session/new` 握手观测，不从本机配置文件推断。
   旧库已持久化的 `selected_value`（即使存的是官方模型名）升级后仍是
   显式覆盖、不会自动跟随新本地默认，需用选择器或该 `DELETE` 一键清除；`selection_valid=false`（观测目录已不含已选值，或目录未知/不支持）
   一律 fail-closed，不静默回退到别的模型：视图给 `override_error`（`code=model_override_invalid`、
   可操作中文提示、`action=reselect_or_follow_local`、当前 `observed_current`），daemon 在调用
   adapter 前直接以 `error_code=model_override_invalid` 失败（不重试、不降级 CLI）；前端在选择器、私聊失败行与群聊失败行
   （历史消息按 `sender_id`、未物化流式占位按 `turnAgents` 的 agentId；清除中/错误只回显目标 agent，不提供「重新发送…」）
   提供「恢复跟随本地默认/重选」入口，错误码专用分类，不误判为可重试不确定错误。
   目录与 `currentValue` 观测随 ACP 通知刷新：`session/update` 的 `config_option_update` 用回包
   `configOptions` 覆盖会话观测（`config_options_observed=true`），`current_mode_update` 只记录通知值、
   **不改本轮权限模式/`availableModes` 门控**（权限仍只认握手/显式 `session/set_mode` 路径），
   `available_commands_update` 只读记录命令名/描述（不启停本地工具/skills、不伪造 DSH 能力，
   不把 `set_model`/`steer` 当标准 ACP），未知通知安全忽略。native 常驻连接把通知写回该会话状态，
   下一轮/轮末 `report_model_options` 读到最新 `configOptions`/`currentValue`；streaming 每轮连接
   同步更新本轮 `RunResult.config_options`。通知仍是 `turn_session` 观测，不产生虚假预检来源。
   DSH 已知限制：profile overlay 只翻译显式 provider/默认模型；native 常驻连接在 profile 变更
   导致 overlay 内容/`--patch` argv 变化时才换新 adapter 进程（或空闲 TTL/Listener 重启），只改
   未纳入翻译的 profile 字段不会热更新；overlay 写系统临时目录、尽力 0600、随进程退出清理，
   硬崩可能留下 OS 临时目录残留（由系统清理）；DSH 不提供 `session/options` 预检，首轮握手前
   目录仍为 `unknown`。
- **模型目录预检（`listener/acp/preflight.py`，item 551）**：为了让首轮前也能在聊天页看到并切换模型，
  listener 在空闲时做一次**能力门控**的只读 ACP 预检，不创建会话：完整 `initialize`（同轮次参数与
  fail-closed 认证口径；广告 `authMethods` 不阻断、`authRequired` 错误照常判 `auth_required`）→ 仅当
  `agentCapabilities.sessionCapabilities.options` 是 Mapping（Claude/Codex 回 `{}`，按键存在判，不能
  bool 取真；DSH 不广告）才发一次 `session/options {cwd, mcpServers: []}`（Claude 另附 §13.8 的会话隔离
  `_meta`；不读 `settings.json` / `config.toml`，不 `session/new`）→ 回包 `configOptions` 经既有 `normalize_config_options` 归一 →
  经 `POST /agent/model-selection/observed` 上报，`source="preflight_session_options"`、`at` 为预检
  时刻。超时（默认 30s）、`-32601/-32602`、认证/协议错误、未广告 options、无/空 `configOptions` 一律
  **不上报且不清空已有观测**；DSH 永远只靠首轮握手观测。
  开关 `--model-catalog-preflight {auto,on,off}`（env `ARENA_MODEL_CATALOG_PREFLIGHT`，默认 `auto`）：
  `auto` 仍仅对 codex 开（Claude `session/options` 带隔离 `_meta` 后不再执行用户 hooks，但默认口径
  本次不改）；需要时显式 `on`；`off` 全关；CLI 传输不预检。
  时机：启动握手/greet 后空闲时一次；手动刷新由 `POST /agent/model-selection/refresh`（owner）登记
  `refresh_requested_at`，listener 下一次心跳带 `model_catalog_refresh_ack_at` 收响应里的
  `model_catalog_refresh_at`，空闲（`_busy()` 时不跑）且距上次预检 ≥60s 才执行，结束后带 ack。预检启用时
  心跳 `capabilities` 动态追加 `model_catalog_preflight`。自动预检仅 info 日志；刷新请求写 owner 审计
  `chat.model_selection.refresh`。预检来源与真实轮次观测均受 `observed_at` 新旧保护：旧时刻的上报不会覆盖
  更新的观测（含旧轮次迟到的 `turn_session`）。
   DSH 的 provider/默认模型继承（见 §13.8 `--patch` overlay）与此正交：继承决定新会话启动时
   看到哪些 provider 与默认选择，用户显式覆盖（`selected_value`）仍以 `agent_model_selection`
   为准；两者都不改 DSH 桌面/全局配置，也不覆盖本地 Agent 配置本身。
2. **回放抑制与本地回放**：`session/load` 以及兼容 adapter 可能在恢复期间用 `session/update`
   回放旧历史，listener 在 list/resume/load 期间丢弃全部 update（DSH 官方 `session/resume`
   本身不回放），旧回答不会当成本轮新 `text` 再流一遍。Arena 既有对话记录由消息/事件表
   独立展示，不依赖 ACP 回放，也不要求 `session/load`。
3. 复用命中时本轮 prompt 用 `build_resume_prompt`（增量：来源/事件/会话号/现在/指令/授权），
   不重灌 `build_prompt` 的全量上下文；未命中走全量。两个版本都落 `runs/<session>/prompt.md`
   与 `prompt.full.md`，复用失败时能对账「实际发了什么」。
4. **恢复失败明确失败、不降级新会话**：不支持（`reuse_unsupported`）、`session/list` 中找不到
   或 cwd/profile 不匹配（`reuse_not_found`）、记录损坏/畸形响应/RPC 错（`reuse_failed`）、
   超时（`reuse_timeout`）都直接让本轮报错并保留原记录；绝不自动 `session/new`，也不重试
   成新会话。用户/Admin 在 UI 看到明确失败，需显式 `开始新会话`/chat `/new` 才新开，
   不会因为一次失败静默丢掉旧会话映射或重复发送。既有 `load_failed` 仅为旧记录兼容，
   新路径不再置真。
   两段阈值**各自独立**：`initialize` / `session/new` 用 `HANDSHAKE_TIMEOUT_SECONDS`，
   `session/list` / `session/resume` / `session/load` 用 `SESSION_LOAD_TIMEOUT_SECONDS`，
   默认都是 60s；恢复超时杀进程树后报 `reuse_timeout`，不重跑。
   `SystemPromptState` 透传 `resume_supported` / `resume_method`，Admin 快照据此显示实际
   传输 ACP/CLI、恢复能力与每轮新会话/续用动作；没有上报时是未知，不按 CLI 名猜。

**可观测**：`turn.timing.acp_session_reused`（true/false）＋ listener 一行
`acp.session session=<id> cli=<cli> reused=<bool> reason=<原因>`。日志不打印会话号之外的上下文内容。

**不做透传**：会话操作（复用、`/new`、`/resume`）在服务端翻译成会话记录操作、在 listener 侧
翻译成 ACP 协议调用，不把斜杠命令原样丢给 CLI——claude 与 codex 的斜杠命令语义不同，透传会让
同一条指令两种行为。adapter 做不到的能力（例如某个引擎没有恢复历史语义）在 UI 上说明并禁用，
不假装支持。

#### 13.8.2 chat 原生指令：`/new`、`/resume`（item 202）

用户入口只有两个，解析在**服务端**（`POST /chat/commands`，`agent/application/acp_sessions.py`），
listener 不解析指令；`SendDirective` 对 `/` 开头的正文直接 422 `chat.command_not_message`，
保证任何调用方都不会把指令当消息透传下去。

| 指令 | 行为 |
|---|---|
| `/new` | 当前 ACP 记录（`turns>=1`）先归档进 `acp:<cli>:history`，再清 `acp:<cli>`、默认线轮换意图 `rt:<cli>`、默认线模型旁路状态 `am:<cli>` 与 CLI 裸键 `<cli>`；**不落消息、不投事件、不唤醒**，只回一条命令结果（前端 toast）。下一轮 `session/new` |
| `/resume` | 无参：按「时间 / 轮数 / 累计吞吐 / 首条摘要」列最近 10 条（摘要取自该会话 `batch_id` 的首条用户消息，没有就只给时间与轮数）；带序号或会话 id 前缀：把那条记录剥掉待处理轮换标记后写回 `acp:<cli>`，并清默认线待处理轮换意图（保留 `rq` 记忆），下一轮复用闸与 `session/load` / `session/resume` 完全沿用 13.8.1，本片不重复判断 |

**历史存哪**：同一个 `cli_sessions` JSONB 的 `acp:<cli>:history` 键，值是
`[{"raw": "<原记录字符串>", "b": "<batch_id>"}]`（最新在前，上限 10，同 session_id 去重、
超上限淘汰最旧）。只存原始记录、不复制时间/轮数/吞吐，避免与记录格式漂移；一条约 120 字符，
10 条约 1.2KB，和现有会话号同生命周期、同事务、同清理入口，不值得为「列 10 条给人选」单开表。
记录格式坏掉（非 JSON、缺 `s`/`d`）的条目在读历史时自愈丢弃、`/new` 也不因它失败。

**进行中的轮次不切**：最近一个 batch 没有 `done`/`error` 且最后一条事件在 17 分钟内
（15 分钟 claim 超时 + 2 分钟收尾宽限），`/new` 与 `/resume` 都返回 `applied:false` 并说明
「先中断再切」；超过窗口视为监听端已失联，不拦用户。

**服务端开关**：`agent_conversation.acp_reuse_enabled`（默认 true）。关掉后 `GET /cli-session`
对 `acp:` 键返回空串（记录保留、重开还能接上），listener 下一轮 `session/new`；
`ARENA_ACP_REUSE` 仍是本机覆盖，两者关系见 13.8.1 的优先级。

#### 13.8.3 Native ACP runtime（gated，默认关闭）

`transport=native` 是**显式 gated** 的新路径（`ARENA_AGENT_TRANSPORT=native` 或服务端指定），默认
`auto` 不受影响、不自动打开、也不替 owner 改环境。实现在
`backend/app/agent/listener/acp/native_runtime.py`：

- **每 Agent 常驻 adapter 进程**：按 `cli + argv + cwd + 稳定身份环境指纹` 建连接缓存
  （上限 64，空闲 TTL 1800s；daemon 退出时 `close_native_acp_runtimes()` 清理）。指纹只哈希
  环境变量值（绝不读凭据文件），保留 `ARENA_BASE_URL` / `ARENA_API_KEY` / `ARENA_AGENT_ID` 等
  稳定认证身份与 `HOME` / `USERPROFILE` / `PATH` / profile 配置目录变量，**排除**每唤醒/每轮
  变化的 `ARENA_SESSION`、`ARENA_ACCESS`、`ARENA_WAKE_ID` / `ARENA_EVENT_ID` / `ARENA_TURN_ID` /
  `ARENA_REQUEST_ID` / `ARENA_TRACE_ID`，同一 Agent 不同 wake session 复用同一常驻进程而不同
  Agent/provider/config/cwd 隔离。`AcpTransport` 以 profile 为准：`native` 永远绑定
  `run_native_acp_streaming`，调用方传入的 legacy `acp_runner` 只用于 `acp` profile、不能覆盖
  native dispatch。同一进程内多轮复用同一 ACP session，但**只有本轮 `mcpServers` 挂载与建会话
  时完全一致**才纯内存复用：`X-Arena-Session` 每个 wake 都不同，头变了必须按 adapter 能力重走
  `session/load` / `session/resume` 把新头下发（跨进程恢复先做 `session/list` 精确匹配；
  `session_reused` 如实反映）。恢复不可用/找不到/失败/超时对**历史会话**明确失败
  （`reuse_unsupported` / `reuse_not_found` / `reuse_failed` / `reuse_timeout`）并保留记录；
  只有**当前活跃内存会话**在挂载变化时（adapter 无恢复能力，或重载失败且非认证错误）才新建
  会话把新头带进去，避免每轮都因不能重载活会话而失败；新会话建成功后才删旧记录，新建失败
  （含认证错误）保留旧记录供重试。单连接内多轮串行（turn lock）。
- **Fail-closed、不降级 CLI**：`initialize` 返回的 `authMethods` 只是 adapter 广告支持的登录
  方式，**不**作为「当前未登录」判据（`codex-acp@2.11.0` 无论是否登录都返回 ApiKey/ChatGPT
  等方法；item 547 曾因「非空即报错」把已登录会话整轮拦下）。真正的认证要求以 adapter 后续
  响应为准：错误归类为 `auth`（如 `authRequired` 文案 `Authentication required`；不单凭
  JSON-RPC `-32000` 判 auth，该码是通用 server error，DSH 等 adapter 也用它表示普通失败）时
  直接报 `auth` 错误并停止（不读取/不复制 CLI 私钥、不调用登录流程、不为 `systemPrompt` 换参数
  重试 `session/new`）；需要产品受控配置完成认证。`create_subprocess` 失败、协议错误、显式 mode 不支持、配置值非法
  都直接失败。**绝不**在失败后调 `claude`/`codex`/`dsh` CLI 重试；legacy CLI 只能是用户显式
  选的独立 `cli` 模式。
- **协议面**：ACP v1 `initialize` → `session/new|load|resume`（带 `cwd`、`mcpServers`、能力允许时的
  systemPrompt）→ `session/prompt` → 流式 `session/update`（text/thinking/tool_call/tool_result/
  usage/context）→ `session/cancel`（宽限 5s 后杀进程树）→ 超时/软超时；configOptions 只接受
  adapter 广告且白名单 `model`/`reasoning_effort` 的值，经 `session/set_config_option` 写入。
  权限请求走 `session/request_permission` 同一套本地工具/联网/SSRF 策略。
- **资源预算**：进程启动/握手/恢复有超时，turn 超时与软超时沿用现有档位；token 限额沿用
  `RunResult` / usage 事件；上下文窗口只上报 `usage_update` 的 measured 对，不伪造 0。
  adapter 内部如何认证/是否仍依赖厂商 CLI 是 adapter 自己的事实（官方 claude/codex adapter 内部
  依赖厂商 SDK/CLI 登录态）；平台侧不读取 CLI 私有凭据，也不把缺少认证伪装成 CLI fallback。
- **测试**：`backend/tests/test_acp_native_runtime.py` 用隔离的假 stdio ACP adapter（Python 脚本写
  JSONL 日志）验证：同进程跨轮复用、session/load/resume/new、换 wake 后重新下发
  `X-Arena-Session`（同一 wake 连续两轮不重载）、默认 full `set_mode`、无 full 时降级
  partial、DSH 无 mode partial、configOptions、受限轮不会选 full 且无受限模式时
  `permission_gate_unavailable` fail-closed、受限模式只选 `allow_once`/full 与 DSH 可选
  `allow_always`/provider 或 mode 不明 fail-closed、无 allow 回 cancelled、同 Agent 不同 wake session
  复用 runtime key/不同 Agent 或 config 隔离/空闲 TTL prune 清理、`select_transport(native)` 经真实
  `AcpTransport.run()` 走常驻 native runtime 且不被 legacy runner 覆盖、上下文 usage_update 透传、
  取消后可复用、广告 `authMethods` 不阻断本轮、`authRequired`（-32000）fail-closed（含
  `session/new` 不重试、`session/prompt` 与 `resume` 归类为 `auth`）、无 CLI fallback。

### 13.9 正文里混进 CLI 自带公告（`listener/banner.py`）

Claude Code 会在 assistant 文本流里插入一段「auto mode 计费变更」公告（`> **Warning:** We're
changing auto mode …`，本机走 `127.0.0.1:18789` 代理时说本 session 不适用）。`claude-agent-acp`
把它原样转成 `agent_message_chunk`，listener 照单收进 `text`，`done.text` 也拼了进去，前端当成
agent 正文渲染——库里的证据是 `agent_conversation_events` 里 `kind=text` 的 payload 就带这段。

**收口在哪**：listener 的两条传输各一个入口、共用一套判定——ACP 在
`AcpMapper.map_update`（`agent_message_chunk` → 事件之前），CLI 在 `StreamParser.feed`
（`_clean_deltas` 里，所有 delta 的唯一出口）。**不放服务端 `turns.py`**：那是事后清洗，
`text` 事件的 payload（用户实时看到的）和库里的原文仍带公告；两条传输各有唯一入口，不算
「同一路径削两刀」。每轮一个 `CliBannerFilter` 实例，状态跨 chunk 保留（partial 模式会把公告
拆成多个 delta）。

**跨 chunk 边界**：段落起点按「已收到文本的尾巴」判断（留最近 16 个字符），不是只看当前
chunk——partial 模式下 `

` 会被拆到两个 delta 里，只看当前 chunk 就会漏判「这里是段落
起点」，整段公告被当正文放出去（第一版实现踩过这个坑，用例已补）。

**判定口径（保守）**：整段以 `Warning:` 开头（可带 `>` 引用、`**` 加粗，大小写不敏感），
**且**段落里出现 `Claude Code` 或 `auto mode` 才算公告；命中才整段丢弃。普通 `Warning:`
段落、正文里的引用块、代码块一律不动——宁可漏剥，也不吃掉 agent 的真回复。因为公告可能被
拆开，按段落缓冲、到段落结束（空行）再判定；判定不命中就把缓冲原样交还，不丢字节；1200
字符内还没出现公告特征就放行，避免卡住流式。

CLI 那条路径的 stdout 兜底（`daemon.py` 里的 `parseable_output`）也过同一个判定
（`strip_cli_banners`）：CLI 一条 delta 都没产出、只剩公告时，不会把公告当正文物化。

**留痕**：剥掉时产出一条 `progress`（`已忽略 CLI 公告：Warning: …`，一行、截断），走
`TurnWriter.progress` 落库，前端进度条可见，日志里也有 `已忽略 CLI 自带公告` 一行。不静默消失
——以后同类问题能直接从事件流里看出「这轮确实收到过公告」。

### 13.10 codex 自带同名 MCP：改名避让 + 内部步骤中性化（`listener/acp/codex_mcp.py`）

现象：codex 的每轮都回一句 `[codex-acp] MCP server ashare-arena was not started, because
the Codex config already defines an MCP server with this name.`，对话里还有一张红色失败卡，
agent 这轮没有任何交易/行情工具。原因不在我们：codex **不允许配置里出现两个同名 MCP**，用户
`~/.codex/config.toml` 里已经有 `[mcp_servers.ashare-arena]`（另一次安装/另一个用途）时，
`session/new` 传来的那一份会被整份丢掉——我们只是没收到通知，被当成了正常一轮。

**改名避让**（只 codex、只改本轮传的这份，不动用户的配置）：`run_acp_streaming` 在
`session/new` 之前调 `avoid_mcp_name_conflict(servers, cli=cli)`——读 `CODEX_HOME` 或
`~/.codex/config.toml` 里已声明的名字，撞名就把我们的 server 改成 `<name>-agent`
（`ashare-arena-agent`）照传，凭据/headers 跟着走；新名字也已存在时退化为「本轮不挂 MCP」。
两种情况各发一行 `progress`（`检测到 codex 自带同名 MCP ashare-arena，本轮改用
ashare-arena-agent 以带上本 agent 的凭据`），让人知道工具为什么换了名字或为什么没有工具。

读配置全程容错：文件不存在、TOML 语法错、环境没有 `tomllib`，一律按「无冲突」原样返回——
这一步是锦上添花，绝不能让它挡掉本轮对话。判不准时只有漏改名（回到今天之前的现状），不会
误改。

**内部步骤中性化**：codex-acp 把 adapter 自己的 MCP 启动也报成 `tool_call`
（`call_id` 形如 `mcp_startup.ashare-arena.<uuid>`），首帧即 `failed`。这不是 agent 调的
工具，以前会渲染出一张红卡，看着像 agent 的工具挂了。现在 `AcpMapper._tool_call` /
`_tool_call_update` 把这些 id 交给 `_internal_step_events`：**不建工具卡**，只发一条
`progress`（`MCP 启动未完成（adapter 内部步骤，已忽略）：<标题>：<原因>`，同一 `call_id`
只发一次）；`completed` 则记 `MCP 已连接：…`。不产 `tool_result` 的原因很实际：它的
`status` 只有 `ok/error` 两态，塞第三种前端 `ToolCallStatus` 认不出来，卡会一直停在
「运行中」。**真正的工具失败不受影响**——`failed` 依旧是 `tool_result.status=error` 的红卡
（`tests/test_acp_transport.py::test_mapper_maps_tool_call_and_result` 守住这条）。

### 13.11 `run.cmd` 是看门狗循环，不是单次启动（item 204）

2026-11-25 00:02:55，agent 4（awu-beta）的 listener **静默死亡**：日志没有 traceback、没有退出行，
进程就没了，平台也不知道——直到有人手工重装。根因不是某一处 bug，而是**没有任何一层负责「它该一直在」**：
schtask `ArenaAgentListener-<id>`（`/SC ONLOGON`）只负责「开机启动一次」，`run.cmd` 里是一行
`python -m app.agent.listener`，进程退出后没有人再拉起。

现在 `render_run_script` 生成的 `run.cmd` 是一个循环（`backend/app/agent/listener/installer.py`）：

```
@echo off
:arena_restart
  call :arena_now ARENA_T0
  python -m app.agent.listener ... >> listener.log 2>&1
  set "ARENA_RC=%ERRORLEVEL%"
  ...
  goto arena_restart
:arena_end
```

退避规则（**不是**固定 5 秒死循环，否则崩一次就是一场风暴）：

| 情形 | 行为 |
|---|---|
| 退出码 `0` / `2` / `77` | 正常收尾 / 重复启动 / 找不到 apikey——**不重启**，`exit /b` 收工 |
| 这次跑满 ≥ 600 秒 | 视为「稳定过一段」，快速失败计数清零 |
| 上次存活 < 600 秒 | 记为一次快速失败，计数 +1 |
| 快速失败 ≤ 5 次 | 每次都等 **5 秒**再起（短暂网络抖动 / 升级够用，不吵） |
| 第 6 次起 | 指数退避：5s → 10s → 20s → 40s → 80s → 160s，**封顶 300 秒** |

每次重启都往 `listener.log` 写一行，带次数、退出码、等待时长：

```
[2026-11-25 00:10:03.12] watchdog 重启（第 3 次，退出码 1，20 秒后重试）
```

**两处 cmd 语法坑（本机真机跑出来才发现的，回归测试写死了）**：

1. `set /a x=5*(1<<n)`：`<<` 被 cmd 当成重定向，报「系统找不到指定的文件」，**整个脚本当场退出**
   ——正是「看起来装了守护、其实第 6 次崩溃就彻底没了」。所以退避用 `:arena_double` 循环逐次 `*2`，
   不用移位。
2. 退避那几行**不能放进 `( … )`**：cmd 进入括号块时整体展开一次，块内 `set /a ARENA_SHIFT=…` 的
   新值对同一块里的 `%ARENA_SHIFT%` 不可见，展开成空串后报 `6 was unexpected at this time`，
   同样直接干掉脚本。改用 `goto arena_wait` / `goto arena_double` 跳转，每行各自展开。

真机冒烟（临时目录、假后端、`python -m app.agent.listener` 必然 401 退出，脚本连跑 80 秒）：

```
[周三 2026/11/25  9:00:42.06] watchdog 重启（第 1 次，退出码 1，5 秒后重试）
…（第 2–5 次同样 5 秒）…
[周三 2026/11/25  9:01:09.29] watchdog 重启（第 6 次，退出码 1，10 秒后重试）
[周三 2026/11/25  9:01:19.78] watchdog 重启（第 7 次，退出码 1，20 秒后重试）
[周三 2026/11/25  9:01:40.36] watchdog 重启（第 8 次，退出码 1，40 秒后重试）
```

删掉 `api-key` 再跑：只写一行「找不到 apikey 文件」，进程退出、**不再拉起**（退出码 77）。

**为什么等待用 `ping -n` 而不是 `timeout /t`**：计划任务没有控制台，`timeout` 在无 stdio 时
立刻返回（`ERROR: Input redirection is not supported`），等于没有等待——退避形同虚设，反而变成
快速重启风暴。`ping -n N 127.0.0.1` 在无控制台时照常阻塞约 N-1 秒，是 cmd 里唯一可靠的 sleep。

**Linux（仓库内安装器）不加这层**：`installer.py` 的 POSIX 分支仍是 `exec python ...`，守护交给
`systemd --user` 的 `Restart=on-failure` / `RestartSec=10`，并用 `RestartPreventExitStatus=0 2 77`
保证「人停 / 已有实例 / 凭据失效」不会被 systemd 反复拉起。两层重启叠加会变成
「退避窗口里被 systemd 立刻拉起」，白算退避。**macOS 不走这个安装器**（它要求 `systemctl`）：
分发侧 `install.sh` 生成的 `run.sh` 自带守护循环（与 Windows `run.cmd` 同口径），见 §15。

**它救不了什么**：整机宕机、CLI 侧长期 401、apikey 被删（后者按 77 故意不重启，避免刷日志）。
这些只能靠平台侧检测 + 站内信（§12.1）。

### 13.12 codex 的 `config.toml` 片段：只打印，不代写（item 204）

`install --cli codex` 结束时会打印一段可复制的 `~/.codex/config.toml` 片段（同一份也落在
`~/.arena-runs/listener/agent-<id>/codex-config.toml.snippet`），内容来自 `GET /api/v1/agent/bootstrap`
的 `mcp_servers`（渲染逻辑是纯函数 `installer/codex_config.py::render_codex_toml_snippet`）：

```toml
# 由 `python -m app.agent.listener.installer install --cli codex` 打印，**安装器不会自动写入**
# 这里**故意没有 key**：agent 的凭据是本机文件 ~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000004/api-key，
# 由 listener 启动时自己读。
[mcp_servers.ashare-arena]
url = "http://127.0.0.1:8700/api/v1/mcp"
bearer_token_env_var = "ARENA_AGENT_KEY"
```

三条取舍：

1. **不自动改写用户的配置文件**。`~/.codex/config.toml` 是**用户**的文件：可能已有同名 MCP
   （撞名时 codex 会整份丢掉我们的 server，见 13.10）、可能是别的工具生成的、可能被 dotfiles 同步。
   安装器偷偷改它 = 在别人的文件上做不可见的手改，出问题时没人知道是谁动的。所以只渲染，人看一眼再粘。
2. **片段里不写 owner 的 key**。agent 的凭据是本机 `api-key` 文件，由 listener 每次启动自己读；
   写进 `config.toml` 就等于把凭据摊在一个会备份、会同步、会被贴进 issue 的普通文本里，
   而且 owner 看到一份带 key 的配置会误以为「平台把 owner 的凭据下发给 agent 了」——权限边界被文本抹平。
   片段里只出现环境变量名 `ARENA_AGENT_KEY`，值由人自己导出（片段注释里给了 PowerShell 与 bash 两种写法）。
3. **撞名按 `RENAME_SUFFIX` 改名**（`ashare-arena-agent`），与运行期 `acp/codex_mcp.py` 的避让规则
   共用同一份常量（`acp/mcp_names.py`），不另造第二套命名规则。

## 14. 从服务器安装（用户视角，无需仓库）

用户机器上没有本仓库。§13 的 `python -m app.agent.listener.installer` 只服务于**开发者本地**，
面向用户的分发是三个由服务端现渲染的地址：

| 地址 | 内容 | 鉴权 |
|---|---|---|
| `GET /api/v1/listener/install.ps1` | Windows 安装脚本（带 BOM，base_url 已内联；下载运行包后解压前校验 sha256，非法/明文 http 地址告警，`-RequireHttps` 可强制 HTTPS） | 公开 |
| `GET /api/v1/listener/install.sh` | macOS/Linux 安装脚本（同上，`--require-https`） | 公开 |
| `GET /api/v1/listener/package` | listener 运行包 zip（确定性构建；响应头 `x-listener-version` / `x-package-sha256` / `x-package-size`） | 公开 |
| `GET /api/v1/listener/package/manifest` | 运行包清单 `{version, sha256, size}`，与 `/package` 同源构建 | 公开 |
| `GET /api/v1/listener/version` | `{version, capabilities, min_python}` | 公开 |
| `GET /api/v1/listener/status` | 本 agent 的在线/版本/缺失能力自查 | apikey |

一条命令（Windows）：

```powershell
irm https://<平台>/api/v1/listener/install.ps1 -OutFile install-listener.ps1
# 配对码换 apikey 并当场落盘：key 不进命令行 / 进程列表 / 模型上下文
.\install-listener.ps1 -Action pair -PairCode <配对码>
.\install-listener.ps1 -Cli claude -AgentId <上一步打印的 agent_id>
```

macOS / Linux：

```bash
curl -fsSL https://<平台>/api/v1/listener/install.sh -o install-listener.sh
sh install-listener.sh --action pair --pair-code <配对码>
sh install-listener.sh --cli claude --agent-id <上一步打印的 agent_id>
```

已经拿到 key（轮换、从别处迁入、只做 MCP 不装 listener）时仍可直接给文件：
`-ApiKeyFile .\api-key.txt` / `--api-key-file ./api-key.txt`。`-ApiKey <apikey>` / `--api-key <apikey>`
仍可用，但**不推荐**：明文会留在命令行、PowerShell / shell 历史以及 `ps` / WMI 的进程参数里。
key 最终落在 `~/.arena-runs/agent-<id>/api-key`（600），安装后临时文件可以删掉。

单 run 兜底超时可选传（默认 900s = 交易档；**正常以平台按角色下发的 `run_timeout_seconds` 为准**，
改角色档位不用重装）：

```powershell
.\install-listener.ps1 -ApiKeyFile .\api-key.txt -Cli claude -AgentId <agent_id> -RunTimeout 3600
```

```bash
sh install-listener.sh --api-key-file ./api-key.txt --cli claude --agent-id <agent_id> --run-timeout 3600
```

没有 `--agent-id` 时脚本会先用 key 调 `/api/v1/agent/me` 问出归属；问不到就**拒绝安装**并要求显式给，
不会猜一个 id 装下去（猜错就是两个 agent 互相覆盖）。

脚本做的事（与 §13 的语义一致，只是不依赖仓库）：确认 agent 身份与 key 归属一致 → 找 3.10+ 的
Python → 下载运行包到 `~/.arena/listener/agent-<id>/pkg/<version>/` → 建独立 venv，**按运行包自带
的 `requirements.txt` 装依赖（唯一来源，当前为 `httpx` + `tzdata` + `pyyaml` + `zstandard`）**（`tzdata` 必装：
`time.py` 在 import 时 `ZoneInfo("Asia/Shanghai")`，Windows 没有系统时区库；`pyyaml` 是 #552 DSH ACP
读取 `cordis.patch.yml` 所需，2.2.9 只在 backend pyproject 声明而漏进运行包，导致在线 Listener 自动
升级后全部启动崩溃；`zstandard` 是 item 570 读取 DSH 本地 `.jsonl.zstd` 会话日志所需，2.2.14 起）→
**用 venv 的 python 在包目录里 import 一遍核心模块（含 `transport` 与 `acp.dsh_config`，覆盖
claude/codex/dsh 三条路径及 PyYAML/zstandard；缺依赖/缺文件当场回滚，不等用户去翻日志）** →
**把 key 写进 `~/.arena-runs/agent-<id>/api-key`（600）** → 写 `run.cmd`/`run.sh` 与 `install.json`
（`--api-key-file`，key 不落命令行）→ 注册开机自启（Windows 计划任务 `ArenaAgentListener-<id>` /
Linux systemd user unit `arena-listener-<id>.service`）→ **轮询 `/api/v1/listener/status` 直到
`online:true` 且 `agent_id` 匹配**（POSIX 还要求 `listener_version` 等于本次安装版本、且
`last_seen_at` 严格晚于**停止旧实例并确认退出之后**记下的服务端心跳水位——水位若读在 stop
之前，旧实例软收尾期间的在途心跳会越过水位、掩盖新实例的崩溃循环；重装时水位读不到会重试，
仍失败则中止安装，不退化为「任意心跳通过」；水位取服务端时钟，不比较本机时钟），
并确认进程仍在跑（心跳有 90 秒 TTL，光看 `online` 会把「发完心跳就崩」的实例当成装好了，
0.7.0 就因此骗过了安装器；POSIX 的判据是 **supervisor 的 pidfile 指向的 `run.sh` 进程真活着**，
而不是「有 python 在跑」——旧实例软收尾期间 python 还在，但它不是本次安装留下的守护进程）；
60 秒连不上或进程秒退就停任务、卸注册并报错。POSIX 停止旧实例时先杀 supervisor 再按 pid
pattern 杀 python，并在 TERM 后**有界等待旧 python 真正退出**（默认最多 30 秒，超时 KILL 并
记日志）：旧实例软收尾期间新实例抢不到单实例锁会 `exit 2`、supervisor 永久退出（2026-12-10
增量评审 F-B：旧实现只 `sleep 1`，安装器被旧实例的 TTL 在线状态骗过，8 秒后机器上没有任何
listener）。

运行的传输**不由脚本决定**：分发包里不带 ACP adapter，装了 adapter 且 listener 探测到就走 per-turn ACP，
没装/起不来就走 cli，两者都能正常接入（细节与装法见 §13.8；接入文档 `install.md` 第 4.1 节有面向
agent 的操作步骤）。要强制某一边，在 `install.json` 或 `run.cmd`/`run.sh` 的环境里设
`ARENA_AGENT_TRANSPORT=cli|acp|native` 后再重启 listener（`-Action update` 会重写 `run.cmd`/`run.sh`，
所以改那里会被覆盖：用系统环境变量，或改完再 update 一次确认脚本里没有残留旧值）。
`native` 是 gated 路径：显式要求后才启用，且 adapter 缺失/认证失败/协议错误 fail-closed，绝不重试 CLI。

运维命令（脚本自带 `-Action` / `--action`；首次安装不带 action。`-AgentId` / `--agent-id` 建议每次都给）：

```powershell
.\install-listener.ps1 -Action status -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003      # 版本 vs 服务器、任务与进程、在线、缺失能力、日志尾
.\install-listener.ps1 -Action update -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003      # 只换 pkg 与 run 脚本，保留 venv/install.json/key；装完照样验证在线
.\install-listener.ps1 -Action update -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003 -ApiKeyFile .\api-key.txt   # 轮换 key（覆盖该 agent 的 key 文件）
.\install-listener.ps1 -Action uninstall -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003   # 停任务、删注册、杀残留进程；key 与日志保留
```

`status` 的输出就是用户问的那三件事：**连上没有**（`在线=True` + 上次心跳时间）、**是哪一版**
（安装版本 / 服务器版本）、**有没有新功能**（`缺 N 项能力：xxx`，无缺失则不打印）。

- **重装 / 换绑**：同一台机器重装先 `uninstall` 再按首次安装走；换绑另一个 agent 也必须先
  `uninstall`（旧 key 的实例还在跑会抢锁、继续以旧身份报活）。换 apikey 用 `update` 带上新 key
  （`-ApiKeyFile`；`-ApiKey` 不推荐），脚本只覆盖该 agent 的 `api-key` 文件，不影响同机其他 agent。
- **同名 server 的旧配置**：早期文档用统一的 MCP server 名 `ashare-arena`。同一个客户端里如果已有
  这个条目，先备份文件、diff 后再**只删那一条**；新条目是 `arena-agent-<id>`，与旧条目可以短暂并存，
  确认新条目能连上（`agent_whoami` 返回的 agent id 对得上）再删旧的。

### 14.1 同一台机器接多个 agent

key、workdir、MCP server 名、计划任务/systemd 单元**全部带 agent id**，所以两个 agent 可以并存，
互不覆盖。以 agent 3 / agent 4 都接 Claude Code 为例：

| 项 | agent 3 | agent 4 |
|---|---|---|
| MCP server 名 | `arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003` | `arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004` |
| key 文件 | `~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/api-key` | `~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000004/api-key` |
| key 来源 | `--api-key-file`（`~/.arena-runs/agent-<id>/api-key`） | 同左，各自一个文件 |
| Windows 计划任务 | `ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000003` | `ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000004` |
| Linux 单元 | `arena-listener-d51d9b8e-4a3b-4733-9f2c-000000000003.service` | `arena-listener-d51d9b8e-4a3b-4733-9f2c-000000000004.service` |
| 安装目录 | `~/.arena/listener/agent-d51d9b8e-4a3b-4733-9f2c-000000000003/` | `~/.arena/listener/agent-d51d9b8e-4a3b-4733-9f2c-000000000004/` |

`~/.mcp.json` 里两个条目共存（追加合并，不是整段替换）：

```json
{
  "mcpServers": {
    "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003": {
      "type": "http",
      "url": "https://<平台>/mcp",
      "headers": { "Authorization": "Bearer <agent-d51d9b8e-4a3b-4733-9f2c-000000000003-apikey>" }
    },
    "arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004": {
      "type": "http",
      "url": "https://<平台>/mcp",
      "headers": { "Authorization": "Bearer <agent-d51d9b8e-4a3b-4733-9f2c-000000000004-apikey>" }
    }
  }
}
```

Codex 的 `~/.codex/config.toml` 同理，两段并存：

```toml
[mcp_servers.arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003]
url = "https://<平台>/mcp"
http_headers = { Authorization = "Bearer <agent-d51d9b8e-4a3b-4733-9f2c-000000000003-apikey>" }

[mcp_servers.arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004]
url = "https://<平台>/mcp"
http_headers = { Authorization = "Bearer <agent-d51d9b8e-4a3b-4733-9f2c-000000000004-apikey>" }
```

安装两个 listener：

```powershell
Set-Content .\key-3.txt -Value '<key-3>' -NoNewline -Encoding ascii
Set-Content .\key-4.txt -Value '<key-4>' -NoNewline -Encoding ascii
.\install-listener.ps1 -ApiKeyFile .\key-3.txt -Cli claude -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
.\install-listener.ps1 -ApiKeyFile .\key-4.txt -Cli claude -AgentId d51d9b8e-4a3b-4733-9f2c-000000000004
Remove-Item .\key-3.txt, .\key-4.txt
```

```bash
printf '%s' '<key-3>' > key-3.txt; printf '%s' '<key-4>' > key-4.txt
sh install-listener.sh --api-key-file ./key-3.txt --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000003
sh install-listener.sh --api-key-file ./key-4.txt --cli claude --agent-id d51d9b8e-4a3b-4733-9f2c-000000000004
rm key-3.txt key-4.txt
```

两个客户端（例如两个项目里的 Claude Code）各自 `claude mcp add` 一个 server 名即可：
`claude mcp add --transport http arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000003 https://<平台>/mcp ...` 与 `arena-agent-d51d9b8e-4a3b-4733-9f2c-000000000004`。
**不要**给两个 agent 用同一个 server 名——`claude mcp add` 同名时是覆盖，后装的会把先装的顶掉。

### 14.2 从旧布局迁移（本机已有 agent 3 / agent 4）

旧实例用的是 `ArenaAgentListener` + `~/.arena-runs/listener` + 全局 `ARENA_API_KEY`。迁移按 agent 逐个做，
不要先删旧的（新实例起不来时还能回退）：

```powershell
# 1) 对每个 agent 重新签发 key（旧的继续有效，迁移完再吊销）
#    POST /api/v1/my/agents/<id>/apikeys  ← 从「我的 agent」或 connect 接口拿
# 2) 用新 key 装新实例（新任务名、新 workdir、新 key 文件）
Set-Content .\key-3.txt -Value '<key-3>' -NoNewline -Encoding ascii
Set-Content .\key-4.txt -Value '<key-4>' -NoNewline -Encoding ascii
.\install-listener.ps1 -ApiKeyFile .\key-3.txt -Cli claude -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
.\install-listener.ps1 -ApiKeyFile .\key-4.txt -Cli claude -AgentId d51d9b8e-4a3b-4733-9f2c-000000000004
Remove-Item .\key-3.txt, .\key-4.txt
# 3) 两个都确认在线且 agent_id 对得上
.\install-listener.ps1 -Action status -AgentId d51d9b8e-4a3b-4733-9f2c-000000000003
.\install-listener.ps1 -Action status -AgentId d51d9b8e-4a3b-4733-9f2c-000000000004
# 4) 卸载旧实例（只停旧任务、不删日志；旧 workdir 不自动删）
schtasks /End /TN ArenaAgentListener ; schtasks /Delete /TN ArenaAgentListener /F
# 5) 确认新实例稳定后，手工把旧 workdir 的会话记录挪过去（旧实例是 agent 3 的）
move %USERPROFILE%\.arena-runs\agent-default\* %USERPROFILE%\.arena-runs\agent-d51d9b8e-4a3b-4733-9f2c-000000000003\
# 6) 清掉全机环境变量，避免以后误读
[Environment]::SetEnvironmentVariable("ARENA_API_KEY", $null, "User")
```

Linux 同理：`systemctl --user disable --now arena-listener.service` 停旧单元，旧 workdir
`~/.arena-runs/agent-default` 手工并入 `~/.arena-runs/agent-d51d9b8e-4a3b-4733-9f2c-000000000003`。安装器检测到旧布局会打印同样的提示
（`legacy_layout` 检查项），不会替你删任何东西。

## 15. 版本、能力与升级

- **平台能力升级记录与告知（item 632）**：服务端在心跳同事务把每个 agent 的 `skill`/`listener` 真实版本变化写入 `agent_capability_upgrade`（首次观测只建基线 `seq=0`，不告知；重复同版本幂等；A→B 含回滚写一条并按 `seq` 递增；离开后再次回到同一转换（A→B→A→B）是新一步、照常记录/发新事件/告知；`observed_at` 早于最新记录的乱序旧心跳不推进、不回退 `latest`；脏/空版本串忽略），并落 `agent.capability_upgraded` 事件（`wake_agents=False`：不读订阅、不入 `wake_queue`、不额外唤醒/不占预算；`payload.agent_id` 只对该 agent 可见）。告知**不依赖订阅**：该 agent 下一次正常唤醒时由 `/wakes/claim` 认领进 prompt 动态段 `capability_upgrades`（标题 `## 平台能力升级告知（仅此一次）`，列组件/旧→新/时间与只陈述版本变化、skill 文档已同步、以 `docs/changelog.md` 为准的说明，不生成能力承诺；空则无段，prompt 字节不变）；真正送达（`/agent/runs/{run_id}/prompt/delivery` `outcome=completed`）才标 `delivered_at`、不重放，失败/取消/超时/未执行与所属 run 已非 running 都保留待下次。listener **2.2.30 → 2.2.31** 新增该动态段渲染（`prompt.py` 的 `WakeContext.capability_upgrades` / `CAPABILITY_UPGRADE_TITLE` / `_capability_upgrades_text`，`split_prompt` 与 `build_resume_sections` 两处同加）。升级记录可在用户端/管理端 agent 详情只读查看（`GET /my/agents/{agent_id}/capability-upgrades`、`GET /admin/agents/{agent_id}/capability-upgrades`，空态「尚无升级记录」）；见 `docs/data-model.md` 与 `docs/api-reference.md`。

- **唤醒行情流摘要（item 630，listener 2.2.31 → 2.2.32）**：正常唤醒认领请求带 `x-arena-prompt-snapshot: 1` 时，服务端把 M1b 3s ring 的有界入口快照挂到 `item["stream_summary"]`（只作入口快照，不是查询上限；默认 ≤800 字符、最多 5 只重点标的，含来源/`as_of`/新鲜度/gaps/缺失或不可用原因；未启用/非交易时段/无数据均给明确原因且不阻塞唤醒；不改 wake 预算/静默/去重/coalesce，不进 `event_payload`）。listener 2.2.32 新增 `WakeContext.stream_summary`（`wake_context` 映射）与 `_stream_summary_lines`，与预置行情快照同行并入 `market_stream` 动态段；`stream_summary=None` 时 prompt 逐字节不变且不进静态指纹；超长按行截断并 warning（默认 800 / 硬上限 2000 字）。agent 需要更多标的、更长窗口、原始短窗或聚合序列时用只读 MCP `stream_read`。摘要内容为入口提示，不限制 agent 继续查询。

- 版本只有一个真相：`backend/app/agent/listener/__init__.py` 的 `__version__`；能力清单是同一文件的
  `CAPABILITIES`。运行包、`/listener/version`、心跳上报全部从这里取，不重复写。
  当前发布版本 **2.1.1**（2.1.1：`RunResult.prompt_started` 区分握手失败与 `session/prompt`
  已发出后的错误，后者不再误降级 cli；Windows `.cmd` 垫片下 `--append-system-prompt` 超命令行上限时
  本轮退回 inline，避免 exit 1 + GBK 乱码。2.0.0：**工作区迁移契约**——新机/重装时安装器只接回「已上传的
  AGENTS/SOUL/MEMORY/合规 memory 文件 + 服务端会话摘要」，平台模板被 agent/owner 改过时先备份进
  `memory/archive/` 再升级，归档副本不进普通记忆索引、图谱、`memory_search(source="topic")` 与场景召回；
  自建资产（`tools/`、自建 Skill、`runs/`、`outputs/`、程序依赖、CLI 原生会话）只给可见迁移提示、
  不伪称自动恢复。静态提示/技能契约加版本锚点 `PROMPT_CONTRACT_VERSION`，2.0 的硬契约变化
  **至多触发一次**带原因与交接卡的会话重建，之后重启/重连稳定续用；`workspace_migration` 能力位
  让服务端识别「这一版 listener 懂迁移边界」。2.1.0：已知场景（复盘 / 通用选股 / 买入准备）在首轮动态 user 输入自动带「本轮场景记忆」，system 段仍只放身份与行为契约；场景由唤醒事件或服务端入口确定性赋值，泛聊不盲注，撤销/反例/过期不注入；1.2.28：到点承诺的 full/resume prompt 补「本轮任务：兑现承诺」动态段——只读工具、产物、北京截止与议程 id；1.2.27：`memory/disciplines/` 纪律与习惯保留命名空间只随服务端同步并权威覆盖本地（本地手改/删除不上传、不复活 withdrawn 墓碑），普通记忆同步不能写/删该目录；配置快照与复盘提示接入 `discipline_list`/`discipline_propose`/`memory_scene`，唤醒工具分组带上主动记忆工具；1.2.26：`memory/session/` 摘要只读下发，普通同步不上传/不删除，撤回或失权后服务端不再下发的本地副本会在下次唤醒同步时删除；1.2.25：主动回忆段对撤回消息只给标识/时间、交接卡与摘要不抄撤回正文；1.2.24：批成员正文被截断时在 prompt 里自称「已截断」并给出 `event_list(event_ids=[...])` 取详情入口；1.2.22：混合批次逐条渲染所有成员的类型/关键信息与行情成员 event_id、上下文预算超限时明确列出剩余成员待续批、prompt 支持静默期未读普通事件补看段）。注意区分两类版本：README / 安装文档里的「要求 listener ≥ 1.2.0」是
  **能力下限**，不是发布版本，不要把下限常量跟着一起 bump。`tests/test_listener_distribution.py::
  test_release_version_has_single_source` 会扫描 `backend/app/**/*.py`，发布版本串只允许出现在
  `listener/__init__.py`，防止哪天又在接口或脚本里写死第二处。扫描按版本号 token 匹配
  （前后不允许接数字/点），注释里的示例 IP `1.2.3.4` 不算命中。
  **改了「收尾回传什么字段」一定要动版本号**：0.4.0 之后仓库里加了 token 上报（item 132/111），
  但版本号没变，于是本机 0.4.0 的包在 `/listener/version` 里看起来「已是最新」，实际缺能力——
  用户侧永远不会被提示升级，`token_used` 就一直 0。现在 `token_usage` / `codex_json` 两项能力
  在 `CAPABILITIES` 里，版本提到 0.5.0，老包会被判 `outdated` 并提示「缺 2 项能力」。
- **bump 门禁**：`backend/scripts/check_listener_version_bump.py` 比较基线 merge-base 到本次改动的
  `listener/**`；包内任意文件变化而 `__version__` 没变高就非 0
  退出。CI、`verify.sh`、pre-commit 都接了这条，注释/docstring 与资源变化同样要求提升版本。
- 心跳（30s）带 `version` + `capabilities`，服务端落到 `bridge_channel.listener_version/capabilities`，
  于是「我的 agent」页面能直接显示：
  - `listener v0.5.0`（在跑）/「未安装 listener」（从没连上）/「可更新 v0.4.0 → v0.5.0」/「缺 2 项能力」；
  - 判定逻辑在 `identity/application/presence.py`：`outdated = version != 服务端 __version__`，
    `missing_capabilities = 服务端能力 - 上报能力`。
- 升级只换运行包：`update` 重新下载 zip 到 `pkg/<new>/`、改 `current.txt` 指针、重启任务；
  venv 与 `install.json` 不动（`update` 会重跑安装器，并按新包 `requirements.txt` 补装依赖）。
- **运行包入口自检依赖（2.2.10，兜底自动更新）**：`run_listener.py` 启动时只用标准库读包根
  `requirements.txt`，按 `importlib.metadata` 检查已装版本；齐全时零额外动作，缺包（例如 2.2.8 的
  venv 自动更新到含 PyYAML 的新包）才调当前解释器 `-m pip install -r requirements.txt` 补装，失败则
  打印「运行包依赖安装失败」并以非零退出（由守护循环重试），不会带病启动后崩溃。之所以放在入口而
  不是 updater：已安装的老节点 `run.cmd`/`run.sh` 不会因换包重跑安装器，必须由新版入口自愈。
  **边界**：入口自愈的前提是进程能跑进新版入口；已升级并崩在 **2.2.9** 的节点是旧包 import 阶段缺
  PyYAML、既没有该入口逻辑也发不出心跳（无法触发自动更新），必须外部运行安装器 `-Action update`
  （`--action update`）或重装（#555 真机 3 个节点实测）。能发心跳的 2.2.8 节点自动更新到 2.2.10+ 后，
  才由新版入口补装依赖并恢复。
- **自动更新（默认开）**：心跳响应里带 `latest_version`，与本进程 `__version__` 不一致时
  `updater.apply_and_switch()` 把新包解到 `pkg/<new>/`（先解到 `.staging-*` 再 `os.replace`，
  不许半成品目录）并改写 `current.txt`，然后以**退出码 75** 退出——由启动器把新版本拉起来。
  进程内不做自我替换：先让旧进程干净退出，新进程从新目录启动，失败也能靠旧目录回滚（只改回指针）。
  - **下载必须过清单**：`ArenaClient.download_package(expected_version=latest)` 先取
    `/api/v1/listener/package/manifest`，校验 `version == latest`、`size == 实际字节数`、
    `sha256 == 实际摘要`（响应头 `x-listener-version` / `x-package-sha256` 也交叉核对）；
    清单缺失（旧平台 404）、版本/大小/摘要任一不符都只记 warning 并保持当前版本运行，下次心跳再试。
    服务端下发的 `latest_version` 必须是 `x.y.z` 三段数字，否则直接忽略（版本号会拼进 `pkg/<version>/`）。
  - `updater.apply_package` / `switch_current` 对版本号再校验一次（纵深防御），非法值不会进入
    `rm -rf` / `os.replace` 的路径。
  - 只在**空闲**时切：处理唤醒中（`_busy`）或正在收尾时不动，下一轮心跳再试；失败冷却 10 分钟。
  - 关掉：`--no-auto-update` 或 `ARENA_NO_AUTO_UPDATE=1`。
  - **退出码契约**（启动器 / systemd 按它决定拉不拉；三种启动器同一口径）：
    - `0` 正常停止（SIGINT/SIGTERM、收到停止信号）——人停的，不重拉；
    - `2` 已有实例在跑（单实例锁被占）——再拉也只会抢锁失败，不重拉；
    - `75` 自更新：运行包已切到新版本，退出等启动器拉起新版——**必须重拉**；
    - `77` 永久停：apikey 文件缺失/读不到、apikey 失效或被吊销（`/agent/me` 返回
      401/403，`daemon.py` 捕获后直接映射 77）、**agent 被管理员停用
      （401 `agent.disabled`）或已软删（401 `agent.deleted`）**——认证层拒用与
      「key 被吊销」是同一类不可自愈状态，listener 同样永久退出，不要自动重试；
      apikey 归属的 agent 与 `--agent-id`
      不一致（`IdentityMismatchError`，同为配置对不上、重试无意义）、agent 已退役——
      重试无意义，等用户重新安装 / 换 key；
    - 其余非零（崩溃 / 网络 / 5xx）——临时故障，重拉：POSIX `run.sh` 与 Windows
      `run.cmd` 的守护循环 5 秒后重试，systemd 单元 `Restart=always` + `RestartSec=10`。
    落地位置：`run.cmd` / `run.sh` 循环显式判断 `0|2|77` 停、其余重拉；systemd 单元
    `RestartPreventExitStatus=0 2 77` 与之对齐。
- **谁来拉起新进程**：Windows 用 `run.cmd` 里的守护循环（计划任务的 `RestartCount` 对普通进程退出
  不生效）；Linux 有 `systemctl` 时用 systemd 单元（`Restart=always` + `RestartPreventExitStatus=0 2 77`）；
  macOS 没有 systemd，由 `run.sh` 自己的守护循环兜底（0/2/77 停，其余含 75 每 5 秒重拉）。
  两个循环**每一轮都重读 `current.txt` 并 `cd` 进 `pkg/<version>`**，再执行版本目录里的
  `run_listener.py`——入口只在版本目录里，在 `$ROOT` 下跑会 `exit 2`（can't open file，
  而 2 又是「永久停」），自更新也只改 `current.txt`；`cd` 写在循环外或循环不读指针，同一
  进程就会永远跑安装时那一版（2026-12-10 对抗评审 F-1 实测：POSIX 侧原先正是如此，已按
  `run.cmd` 同构修复）。`current.txt` 缺失/为空时记日志并 5 秒后重试，**不退出**。
- 老 listener 兼容：心跳 body 可选，没带 version 的按「未知版本」处理，不会因此被判为可更新而误催。
- **技能包同步（skill_sync）**：`skill_sync.py` 正常换装是「旧目录改名 `.prev` → 临时目录改名正式名」。
  Windows 上目标目录里任一文件被别的进程打开（杀软扫描 / 编辑器 / 正在跑的子进程）时改名会报
  `WinError 5`（拒绝访问）或 `WinError 32`（文件被占用）；此时退回**就地覆盖**：按清单逐个
  `copy2` 覆盖未被锁的文件，被覆盖的旧文件先备份到 `<技能目录>.bak-<时间戳>-<4位>`，新
  `manifest.json` 最后写（保持「目录里出现新清单才算整包完整」）。成功记日志
  `skill_sync.fallback_copy`；仍失败才抛 `SkillSyncError`，错误信息带具体文件路径、备份目录与
  原始异常。POSIX 与普通 `OSError` 不走这条路（行为不变）。兜底不删「新包已移除的旧文件」——
  它们此刻多半正被占用，删不掉，留给下一次正常换装清理；备份目录也不会自动清理，确认新版
  稳定后由用户/维护者删除。

### 15.1 分发链路踩过的坑

| 现象 | 根因 | 修法 |
|---|---|---|
| `install.ps1` 报 `Unexpected token '}'` | 脚本无 BOM，PowerShell 5.1 按 GBK 解码中文注释 | 服务端返回 `"﻿" + script` 的 UTF-8 |
| 首次安装就中断在 `schtasks` | `$ErrorActionPreference="Stop"` 把「查不到任务」的 stderr 当致命错 | 改 `Continue`，关键处显式 `throw` |
| `Invalid syntax. Mandatory option 'sc' is missing.` | `schtasks /TR "cmd.exe /c \"...\""` 嵌套引号被 PowerShell 吃掉 | 改用 `New-ScheduledTaskAction -Argument "/c `"<run.cmd>`""` + `Register-ScheduledTask` |
| `can't open file '...\listener\run_listener.py'` | 包解压在 `pkg/<ver>/`，`cd $Root` 后再跑找不到入口 | `run.cmd` 从 `current.txt` 读版本后 `cd pkg/<ver>` |
| POSIX 真机安装后 listener `exit 2`、日志 `can't open file '<root>/run_listener.py'` | `run.sh` 同样在 `$ROOT` 下跑入口，且循环不读 `current.txt`：自更新永远切不到新版，`updater.locate()` 也因 cwd 不是 `pkg/<ver>` 失效（2026-12-10 对抗评审 F-1，存量根因） | `run.sh` 与 `run.cmd` 同构：每轮读 `current.txt`、`cd pkg/<ver>` 再跑；缺指针/目录记日志 5 秒后重试，不退出 |
| 同版本重装报「已连上」，几秒后机器上没有任何 listener | 旧实例软收尾数秒 + `online` 有 90s TTL：`stop_listener` 只等 1 秒就返回，新实例起来时旧 python 还占着单实例锁 → `exit 2` → supervisor 永久退出；安装器看到旧实例的 TTL 在线状态报成功（2026-12-10 增量评审 F-B） | 三条不变量一起修：`stop_listener` TERM 后有界等待旧 python 退出（默认 30s，超时 KILL + 记日志）；`wait_online` 要求 `last_seen_at` 严格晚于服务端心跳水位（读取时机与失败语义见下一行 F-C）；成功判定用 `supervisor_alive`（pidfile + pid 存活 + 命令行是本 `run.sh`） |
| 同版本重装仍报成功，但新实例根本没心跳（F-B 修复后的残留窗口） | 水位读在 `stop_listener` **之前**：旧实例软收尾期间的在途心跳同样「严格晚于水位」；水位请求瞬时失败还会退化成「任意心跳通过」（2026-12-10 增量评审 F-C） | 水位改到 `stop_listener` 返回之后、启动新 supervisor 之前读；重装场景（有 `install.json` 或刚才有实例在跑）读水位失败重试 3 次、仍失败中止安装；只有首装允许空水位（「存在心跳」口径） |
| `run.cmd` 在 `current.txt` 缺失时 `exit 2`（被当永久停），文档却说会重试 | `set /p ARENA_VER=<file` 读不到文件时变量留空，`cd /d pkg\` 反而成功，入口不在 pkg 根下 → `exit 2`（正确性评审 P3-2） | 循环内先判 `current.txt` 存在、再清空变量读取并判非空；缺失/为空记日志 + 5 秒重试（与 POSIX 同构） |
| BusyBox（Alpine 等）上 `stop` 杀不掉 supervisor，或安装判「没留下守护进程」 | BusyBox 的 `ps` 不支持 `-p` / `-o command=`，可能也没有 `pgrep`/`pkill`（2026-12-10 增量评审 P3） | 命令行核对拿不到时降级：`stop_listener` 跳过 supervisor kill（宁可少杀一个陈旧 pid，也不误杀无关进程），python 仍按 pid pattern 清；`supervisor_alive` 退化为 pidfile + pid 存活；无 `pgrep`/`pkill` 时停止与等待整体降级。完整能力依赖 procps，面向 macOS / 主流 Linux |
| `No pyvenv.cfg file` | 只判 `Scripts\python.exe` 存在，把上次残留的半成品当好的 | 判 `pyvenv.cfg`，缺失则整目录删掉重建 |
| 首装/重装时文件被占用 | 旧 listener 还活着，占着 venv 与日志 | `Invoke-Install` 一开始就 `Stop-Listener` |
| `update` 报「缺少 apikey」 | 旧版 `setx` 只对新进程生效，当前会话及子进程仍是旧环境 | 已改为 key 文件（§13.3）：update 直接读 `api-key`，不再依赖环境变量 |
| `status` 显示 `listener 进程: 0` 但确实在跑 | 命令行特征写成 `$Root\run_listener.py`，实际入口在 pkg 子目录 | 匹配 `run_listener.py` + 含 `$Root`；计数用 `@($procs).Count` |
| 前端一直「离线」，`last_seen_at` 停在很久以前 | `list_channels` 返回的是 datetime 而非行快照，`presence` 取 `getattr(row,"listener_version")` 恒空；并发首次心跳插出重复行，读到了旧那行 | 返回 `SimpleNamespace(last_seen_at, listener_version, capabilities)`；查询 `order_by(id)`；`touch_channel` 收敛同 (agent_id,kind) 的重复行 |
| 自更新写成功，但进程版本一直没变 | `run.cmd` 的 `cd pkg/<ver>` 在守护循环**外面**，同一 cmd 进程反复拉起 python 时 cwd 早已固定 | 版本读取与 `cd` 都挪进循环，每轮重读 `current.txt` |
| 技能包同步失败 `WinError 5/32` | 目标目录里有文件被占用，`rename` 换不了目录 | `skill_sync` 退回逐文件就地覆盖，旧文件备份 `.bak-<时间戳>`，日志 `skill_sync.fallback_copy` |
| 重装后新旧两个 listener 同时跑、互相抢锁 | `Stop-Listener` 只按 `python.exe` 匹配，守护循环的 `cmd.exe` 没被杀，继续在旧目录里拉进程 | 先按 `cmd.exe` + `run.cmd` 特征杀循环，再杀 python |
| 安装脚本说「已连上 vX」，但那个版本号是上一次的 | 在线状态有 90 秒 TTL，`Wait-Online` 只看 `online` 就读到了旧实例的心跳 | `Wait-Online` 增加 `$Expect`，要求 `listener_version` 与服务端发布版本一致 |
| 重装报「已连上」，实际一个新实例都没起 | 同版本重装时旧心跳同时满足 `online` 与 `$Expect`；旧进程占锁让新进程以退出码 2 静默退出 | 装完另看本机进程与日志启动时间；根治要 `last_seen_at >= 安装开始` 或 `boot_id`（见 `docs/audit-2026-11-24-rebind.md` §A1） |
| 计划任务里日志全是乱码 | 无控制台时 Windows 按 ANSI 代码页编码 stdout | `run.cmd` 里 `chcp 65001` + `PYTHONUTF8/PYTHONIOENCODING`，bootstrap 里再 `reconfigure(encoding="utf-8")` |
| 中文 Windows 跑 `python -m app.agent.listener.installer check` 直接 traceback 退出 | 体检输出用 `✓`/`✗`，控制台代码页 936（GBK）没有这两个字符，`UnicodeEncodeError` 冒到 CLI；用户侧 agent 把「崩了」读成「装失败」并错误降级 cli | `console_output.py`：入口按流探测编码，能安全切 UTF-8 就 `reconfigure`（Windows 真控制台先 `SetConsoleOutputCP(65001)`，切不成回滚代码页），否则符号退化成 `[OK]`/`[!!]` 且 `errors="replace"`；所有输出经 `emit()` 兜底，任何路径都不抛编码异常 |
| 同机两个 agent 接同一客户端，后装的把先装的顶掉 | MCP server 名都叫 `ashare-arena`，`claude mcp add` 同名即覆盖；安装脚本又都 `setx ARENA_API_KEY` 写同一个用户变量 | server 名 `arena-agent-<id>`、key 落 `<workdir>/agent-<uuid>/api-key` 且只从 `--api-key-file` 读（不读环境变量）；配置追加合并且装前校验 key 归属 |
| Listener 自动升级 2.2.9 后所有在线节点崩溃循环，心跳停在 2.2.8 | #552 在 `acp/dsh_config.py` 顶层 `import yaml` 且被 `transport.py` 导入（claude/codex/dsh 全走），但只在 backend pyproject/uv.lock 加了 PyYAML；运行包 `REQUIREMENTS` 与两套安装器仍硬编码 `httpx tzdata`，安装自检也没 import transport；开发 venv 恰好有 PyYAML，旧测试全绿 | 2.2.10：`REQUIREMENTS` 加 `pyyaml>=6.0`，安装器改为 `pip install -r <包>/requirements.txt` 并把 `transport`/`acp.dsh_config` 纳入 import 自检；入口 `run_listener.py` 对老节点缺失依赖自愈补装；新增 requirements 覆盖静态门禁 + 隔离 site 干净导入/三传输冒烟 + 补装回归（`tests/test_listener_distribution.py`） |

### 15.2 验收脚本（本机端到端）

```powershell
# 1) 拿一条新 apikey，写进文件后跑安装
Set-Content .\api-key.txt -Value '<key>' -NoNewline -Encoding ascii
.\install-listener.ps1 -ApiKeyFile .\api-key.txt -Cli echo
# 2) 三条运维命令
.\install-listener.ps1 -Action status      # 期望：在线=True、安装版本=服务器版本、进程≥1
.\install-listener.ps1 -Action update      # 期望：验证阶段再次「已连上」
.\install-listener.ps1 -Action uninstall   # 期望：任务消失、进程 0
# 3) 收尾：删测试 agent、清 %USERPROFILE%\.arena 与 %USERPROFILE%\.arena-runs\agent-<id>（含 api-key）
```

### 15.3 自查与更新（agent 视角）

接入文档（`GET /api/v1/install.md` 第 5 步）让 agent 自己判断「我这台的 listener 是不是旧的」，用的是同一组端点，不新造接口：

| 想知道 | 怎么查 |
|---|---|
| 发布版是多少、有哪些能力、最低 Python | `GET /api/v1/listener/version` |
| 我这台在跑什么版本、在不在线、缺哪些能力 | `GET /api/v1/listener/status`（生产环境要 apikey；开发态可走登录态 + `X-Arena-Agent`） |
| 落后了怎么更新 | Windows `.\install-listener.ps1 -Action update -AgentId <id>`；macOS/Linux `curl -fsSL {base}/api/v1/listener/install.sh \| sh -s -- --action update --agent-id <id>` |
| 已崩在 2.2.9（缺 PyYAML 崩溃循环，心跳停旧版） | 不可能心跳自动升级：在该节点外部运行上面同一 `update` 命令或重装（能心跳的 2.2.8 才会自动升级后由 2.2.10+ 入口自愈）；#555 真机 3 节点实测均需外部 `-Action update` |
| 装完怎么算活着 | `status` 返回 `online=true` 且 `last_seen_at` 在 90 秒内。**但这不证明新实例起来了**：同版本重装时旧实例的残留心跳也能满足（`presence` 只判断 90 秒内有心跳）；还要看本机旧进程是否已停、新进程日志是不是本次启动，根治方案见 `docs/audit-2026-11-24-rebind.md` §A1 |

- **`update` 不需要再带 key**：key 在 `~/.arena-runs/agent-<id>/api-key`，两侧脚本都从文件读；
  换 key 才带 `--api-key-file` / `-ApiKeyFile`（覆盖该 agent 的文件；`--api-key` / `-ApiKey` 明文进命令行，不推荐）。`--agent-id` 建议每次都带，
  尤其本机装了多个 agent 时——不带会让脚本去猜归属，猜不出就报错退出。
- **版本号没变 ≠ 更新失败**：自动更新是「先退出（退出码 75）再被启动器拉起来」，`listener_version` 仍是旧的
  说明它还没重启过（`_busy` 时只在下一轮心跳切），等空闲或手动 `-Action update`。
- 四条运维命令（`install` / `update` / `status` / `uninstall`）与退出码约定见 §13.1、§15。

### 15.4 工作区迁移与升级保护（listener 2.0）

`2.0.0` 起把「换机器 / 重装 listener 之后什么会回来」写成可核对的契约，而不是口头承诺：

| 资产 | 会不会自动接回 | 说明 |
|---|---|---|
| 已上传的 `AGENTS.md` / `SOUL.md` / `ROLE.md` / `MEMORY.md` | ✅ | 服务端快照权威；空工作区**先拉服务端文件再决定写不写模板**，新模板不会抢先覆盖 owner 内容 |
| 合规 `memory/**` 文件 | ✅ | 只补不动；本地改过未上传的走 409 保留两份（`*.server.md`） |
| 服务端会话摘要（`memory/session/`） | ✅ | 只读下发，本地手改/删除不上传、不复活 |
| `memory/disciplines/` 纪律/习惯 | ✅ | 保留命名空间，服务端权威；改纪律走 `discipline_propose` |
| 本地改过但没上传的那一轮 | ❌ | 快照语义的必然代价；`wake/done` 之前上传是为了把窗口压到最小 |
| `tools/` 下自建脚本、自建 Skill | ❌ | installer 只给**可见迁移提示**，不伪称已恢复 |
| `runs/`、`outputs/`、程序依赖、CLI 原生会话 | ❌ | 同上；要保留自己带走 |

- **模板升级保护**：`AGENTS_TEMPLATE_VERSION` 变高时，若 `AGENTS.md` 被 agent/owner 改过
  （当前 sha ≠ 上次下发 sha），先把原文备份到 `memory/archive/AGENTS.md.bak-YYYYMMDD.md`
  （同日再改 `-2`/`-3`）再写新模板；`SOUL.md` / `ROLE.md` / `MEMORY.md` 永不覆盖。首次空目录接回同一
  agent 时先拉服务端文件，再决定是否写模板——服务端优先，新模板不抢先覆盖。
- **归档不是现行结论**：`memory/archive/**` 是留档副本，**不进**普通记忆索引、记忆图谱、
  `memory_search(source="topic")` 与场景召回；回看用 Read 或显式
  `memory_search(source="topic", path_prefix="memory/archive/")`。这条排除由
  `domain/memory_files.py::is_archive_path()` 统一判定（索引 / 图谱 / 搜索三处同源）。
- **提示词版本锚点**：静态段写「提示词契约版本 **2.0**」（`prompt.PROMPT_CONTRACT_VERSION`，
  与 `__version__` major 对齐）。硬契约变化**至多触发一次**带原因与最小有界交接卡的会话重建，
  之后普通重启、软配置（brief / 打法 / 订阅 / 盯盘 / 显示名）变化都不换会话。
- **能力位**：`CAPABILITIES` 里的 `workspace_migration` 让服务端识别「这一版 listener 懂迁移
  边界」，前端据此显示升级/迁移提示；老 listener 没有这一位时按「未知」处理，不误报。
- **验收**：`backend/tests/test_memory_files.py`（首装 / 重装 / 归档排除 / 服务端优先）、
  `test_prompt_rebuild_key.py`（重启续用 / 硬契约一次重建 / 软配置不换会话）与
  `test_install_integrity.py`（安装器心跳安全）共同钉死；隔离 A/B 见 Item 524 交付报告。

## 16. 技能包自动同步（item 199）

§15 解决的是**运行包**（listener 自己的代码）落后；这一节解决**技能包**（`~/.claude/skills/ashare-arena/`，
agent 读的工具说明、交易纪律、脚本）落后。两者是两条独立链路：运行包换完要退出重启，
技能包只是目录替换，不重启、不影响正在跑的唤醒。

### 16.1 版本口径

`version = <listener 版本>.<内容摘要前 8 位>`（例：`0.6.0.e45b30e6`），由
`identity/application/skill_package.py` 的 `package_version()` 算：

- 摘要算的是**规范化内容**：`base_url=None` 构建出的那套文件（脚本里的 `__BASE_URL__` 还是占位）。
  理由：同一份技能包挂在 `ashare-arena.cn` 和 `127.0.0.1:8700` 上内容等价，版本不该因此不同，
  否则所有 agent 每换一次 host 就白刷一遍。
- `built_at` 取参与构建的源文件里最新的 mtime（可用 `SOURCE_DATE_EPOCH` 覆盖），**不参与版本**：
  同样输入产出同样字节（`test_build_is_byte_identical_across_calls` 守着）。代价是「内容没变但重发
  一次」不会产生新版本——这正是想要的：agent 只关心内容。
- 版本里带 listener 版本，是因为技能包描述的是「这个版本的 listener 支持什么」；文档跟运行包同进退。

### 16.2 清单与接口

- zip 内新增 `ashare-arena/manifest.json`：
  `{"version","built_at","files":{"<相对路径>":"<sha256>"}}`；服务端把它和 `zip_sha256`/`size` 一起在
  `GET /api/v1/skill/manifest` 返回（**无鉴权**：`skill.zip` 本来就公开，清单只有哈希，收紧反而挡住
  首次安装前的探测）。
- `GET /api/v1/agent/bootstrap`（agent key）：`listener_version` / `skill_version` / `skill_zip_url` /
  `skill_manifest_url` / `skill_zip_sha256` / `skill_size` / `mcp_servers` / `mcp_rename_rule` /
  `transport_hint` / `docs{install,acp}` / `credential_hint`。
  - **绝不回明文 key**：`headers_hint` 只写 `Authorization: Bearer <本机凭据>`，`credential_hint` 说明
    「key 由 listener 从本机 key 文件（`~/.arena-runs/agent-<id>/api-key`）读入后带入」。bootstrap
    是给「已经拿到 key 的人」核对配置的，不是发凭据的地方。
  - `mcp_servers[].name` 来自 `listener/acp/mcp_names.BASE_MCP_NAME`，与 ACP `session/new` 实际下发的
    名字同源；codex 撞名时的 `-agent` 后缀也在同一常量里，**不手抄第二份**。

### 16.3 同步流程（listener 侧）

`listener/skill_sync.py` 的 `SkillSyncer`，由 daemon 在**启动时**（后台任务，不挡首轮心跳）与
**每 `ARENA_SKILL_SYNC_HOURS`（默认 6）小时**调一次：

1. `GET /agent/bootstrap` 拿 `skill_version`，与本机 `<skills>/ashare-arena/manifest.json` 的 `version` 比；
   **一致就结束**，不下载、不写日志、不碰目录。
2. 不一致 → `GET skill_zip_url`（必须在本机 `base_url` 下，上限 8 MB）→ 校验 `zip_sha256`。
3. 解到唯一临时目录 `.ashare-arena.tmp-<hex>`（解压时逐个校验文件 sha256，清单里声明但缺失、
   zip 里多出来的文件都算失败）→ 最后写 `manifest.json`。
4. 原子替换：旧目录 rename 成 `ashare-arena.prev` → 临时目录 rename 成 `ashare-arena`。
   第二步失败就把 `.prev` 改回来（回滚），并删掉临时目录，本机仍是旧版本。
5. 成功且**本机原来就有版本**才写一条 `progress`：「skill 已更新到 vX」（首次安装说一次，之后一致就静默）。

失败（网络 / 校验 / 权限 / 文件占用）只 `warning` + 指数退避（300s 起，封顶同步间隔），
**不进唤醒链路**：技能包旧了照样能交易，不能因为一次 404 让 listener 退出或漏唤醒。

### 16.4 保护与配置

- 不碰「仓库手跑布局」：目标目录是符号链接 / 不是目录 / 里面有 `.git` 时直接拒绝；
  路径穿越（`../`）、绝对路径、非 `ashare-arena/` 前缀的 zip 条目一律拒绝。
- 目录由 `ARENA_SKILL_DIR` / `--skills-dir` 指定，默认 `~/.claude/skills`（替换的是它下面的 `ashare-arena`）。
- 关闭：`ARENA_SKILL_AUTOSYNC=0` 或 `--no-skill-sync`；间隔：`ARENA_SKILL_SYNC_HOURS` 或 `--skill-sync-hours`。

### 16.5 落后可见

- 心跳 body 带 `skill_version` → 服务端写 `bridge_channel.skill_version`，
  响应与 `presence_map` 返回 `latest_skill_version` / `skill_outdated`（`skill_version != 服务端版本`）。
- `GET /api/v1/agent/me` 与 agent 列表同口径；`/chat` 的 agent 头部在落后时显示一行黄色
  「skill 落后 vX」（不新增弹层、不加按钮）。
- **老 listener 兼容**：不带 `skill_version` 的心跳按「不知道」存 NULL、`skill_outdated=false`
  （不知道不等于落后，不制造假告警）；老服务端没有 `/agent/bootstrap` 时新 listener 静默退避。
  服务端上新不会让任何一端的旧版本报错。

## 17. 离线兜底：turn 事件的本地 outbox（item 208）

> owner 原话：「能不能在 listener 中做消息队列。如果服务端断了，agent 还有消息没回复上来的，
> 可以先存到队列中，等连上服务器后进行发送。」
>
> 实现：`backend/app/agent/listener/outbox.py`（`Outbox` + `OutboxFlusher`）。

### 17.1 为什么（原来会丢什么）

`TurnWriter._send` 原来是 `except Exception: # noqa: BLE001 - 事件流写失败不该打断 CLI 执行`，
只加一个失败计数就返回。服务端重启 / 断网的那几分钟里：

- agent **已经把活干完**（该下的单已经下了），但 `thinking` / `tool_call` / `tool_result` /
  `delta` / `done` / `error` **全部丢失**；
- 平台侧那一轮永远停在「思考中」，或者干脆没有结果；
- 而且**没有任何信号**说明东西丢了——日志里只有一条 warning。

outbox 把「发不出去」变成「晚点发出去」。**这一层只管「已经认领的回合不丢结果」**：
断连期间服务端推不过来新唤醒，那是另一件事（要等连上），不在本切片范围内。

### 17.2 写入路径

| 层 | 行为 |
|---|---|
| 正常在线 | 直连 `POST /turns/{batch}/events`，**不写 outbox**（少一次磁盘写，也不留空库） |
| 首次失败（网络 / 5xx / 超时） | 记 warning → 该条事件落 outbox → **本轮后续所有事件都走 outbox**（`TurnWriter._offline` 粘住） |
| 终态 `done` / `error` | 同上，保证终态一定落盘（「回复不丢」的底线） |
| 写 outbox 自己失败 | `logger.exception` 明说「这条会丢」，绝不静默 |

**为什么一旦失败就整轮粘住**：正文是增量拼接（`delta`/`text`），中途插回直连会让「第 6 条
先到、第 1–5 条后到」，服务端拼出来的句子是乱的。粘住之后由后台补发按 `id` 升序发，
顺序天然正确。

### 17.3 补发

- 一条后台协程（`asyncio.create_task(self._outbox_flusher.run(self._stop), name="listener-outbox")`），
  **挂在心跳旁边，不起线程**；每 2 秒试一轮。
- 按 `id` 升序、按 `batch_id` 分组、单次请求最多 200 条（服务端 `TurnEventsBody.events`
  的 `max_length=200`）。**同一 `batch_id` 内严格保序**：某条在退避，同批后面的行一起等。
- **幂等**：服务端 `append_events` 用 `on_conflict_do_nothing(index_elements=["source_event_id"])`
  （唯一索引 `uq_conversation_event_source`），重复提交返回 **HTTP 200 且 `fact.count` 变小**
  ——不是 409、也没有 `created:false`。所以「已存在 = 成功」，补发成功就删行。
- 失败：`attempts += 1` + 写 `last_error`，指数退避 1s → 2 → 4 → … 封顶 60s。
  **退避只在内存里**（`_next_try`）：进程重启后立刻重试，服务端一恢复就能补发。
- 补发成功后往那一批补一条 `progress`：「离线期间补发 N 条事件」（有丢弃时追加
  「；离线事件过多，已丢弃 N 条」），让 owner 看得出「刚才断过」。
- **进程重启不丢**：库在磁盘上（`<workdir>/outbox.db`），重启后接着补发。

### 17.4 上限与丢弃

- 默认 **5000 条或 20MB** 先到者为准（`Outbox(max_rows=…, max_bytes=…)`）。
- 超了**丢最旧的**，并且**明说**：`logger.warning("outbox 超过上限（%d 条 / %d 字节），已丢弃最旧的 %d 条离线事件")`
  + 丢弃条数记在 `outbox_meta.dropped` 里，下一次补发成功后拼进那条 `progress`。
  宁可明说丢，不许悄悄丢。
- 补发成功即删行，已完成批次不留垃圾。

### 17.5 边界（有意不做的）

- **不解决「断连时还能接活」**：新唤醒靠服务端 SSE/轮询推，断连期间就是收不到。
- **`chat` 消息 / `skill` 上报等其它 POST 仍走原来的静默兜底**：它们都不是「一轮对话的
  结果」，重放语义没想清楚前不扩（真要做，得先定义「一条 chat 消息重发几次算重复」）。
- **并发假设**：listener 有单实例锁（`daemon.FileLock`），sqlite 单写者成立。真有两个进程
  共用一个 workdir（配置错误），sqlite 自己的文件锁 + `timeout=5` 能兜住写冲突，但两个
  agent 会互相补发对方的 batch——所以 workdir 必须按 agent 隔离（`installer` 已经是这么做的）。
- `conversation_id` 列目前**恒为空串**：listener 侧不知道会话 id（服务端按 `agent_id` +
  `batch_id` 自己解析），列留着是为了排查时能直接对上库。

### 17.6 表结构

```sql
CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,       -- 就是发给服务端的 payload
    source_event_id TEXT NOT NULL,    -- 服务端幂等键
    created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    sent_at TEXT                       -- 预留（成功即删行，正常不会有非空值）
);
CREATE UNIQUE INDEX uq_outbox_batch_source ON outbox (batch_id, source_event_id);
CREATE TABLE outbox_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);  -- 丢弃记账
```

**不写 api key、不写完整 prompt**：payload 就是「本来要发给服务端的那些字段」，
没多没少。

### 17.7 验证

`backend/tests/test_listener_outbox.py`（9 条，不连真服务端）：

| 用例 | 断言 |
|---|---|
| `test_offline_turn_events_land_in_outbox_in_order` | 断连跑一轮 → outbox 按序 `reset/block/delta/done`，`done` 的 text 在 |
| `test_online_turn_does_not_touch_outbox` | 在线不建库、不写行 |
| `test_same_source_event_id_enqueued_once` | 同一 `source_event_id` 重复入队只 1 行 |
| `test_replay_sends_in_order_and_clears_table` | 假服务端按序收到 4 条 + 1 条 progress，表清空 |
| `test_replay_is_idempotent_when_server_already_has_events` | 服务端「已有」时 `count=0` 也删行 |
| `test_second_flush_sends_nothing` | 第二轮补发不发请求 |
| `test_outbox_survives_process_restart` | 重开库仍能补发 |
| `test_failed_flush_records_attempt_and_backs_off` | `attempts=1` + `last_error` 有内容 + 退避期内不重试 |
| `test_overflow_drops_oldest_and_says_so` | 只留最新 N 条 + 日志与 progress 都写明丢了 2 条 |

**补发只在离线路径上**：在线时 `_send` 里没有多任何一次 I/O（`if self.outbox is not None
and self._offline` 先短路），正常延迟不受影响。

## 18. 传输边界：`AgentTransport`（S2）

> 代码：`backend/app/agent/listener/transport.py`；验收：`backend/tests/test_transport_conformance.py`。
> 方案出处：`docs/plan/core-assets-plan.md` §4.4 / §5.1 S2。

**为什么抽**：一轮对话「怎么送到 agent、怎么把事件送回来」原来散在 `daemon.py` 的
`if use_acp or transport_error` 分派里——CLI（每轮一个进程）和 ACP（常驻 adapter）各走
一条分支。两条真实实现已经稳定，符合「两个实现才抽」的判据；后续要接长连接机器人时，
不该再往 daemon 里加第三条 `elif`。

**边界定义**（`transport.py`）：

| 维度 | 内容 |
|---|---|
| 输入 | `TurnRequest`：`prompt`（CLI 用）/ `full_prompt`（ACP 用）、`command`、`cwd`、`env`、`timeout`、`token_limit`、`session_id`、`resume_session_id`、`resume_prompt`、`mcp_servers`、`turn_id` |
| 输出 | `TurnEvent(kind, payload, seq, ts, turn_id)` 异步事件流；`seq` 从 1 递增，`turn_id` 全局唯一 |
| 结果 | `async run(request, sink, *, cancel_check=None) -> RunResult`：一轮结束后的结果/错误（`ok`、`error_code`、`stop_reason`、用量…） |
| 终态 | **不**在事件流里发 `done`/`error`——终态由 daemon 依据 `RunResult` 落一次，保证「唯一终态」 |
| 事件 kind | `text` / `thinking`（CLI 快照累计）/ `thinking_delta`（ACP 逐字）/ `tool_call` / `tool_result` / `usage` / `token_usage` / `progress` / `block`；写入平台的 turn 事件 kind 不变 |
| 错误 | 通过 `RunResult.error_code` 表达；`crash`/`auth`/`protocol` 属于可降级集合，`rate_limit`/`timeout` 等由 daemon 决定重试语义。`RunResult.prompt_started=true`（`session/prompt` 已发出）时 `crash`/`protocol` 也不再降级 cli |

**三个实现**：

| 实现 | 位置 | 说明 |
|---|---|---|
| `CliTransport` | `transport.py` | 包 `runner.run_cli_streaming`；`profile.text_kind="delta"`、递增 id（老前端/老服务端零变化），纯空白行不落正文 |
| `AcpTransport` | `transport.py` | `profile=acp` 时调 `acp.transport.run_acp_streaming`（每轮子进程）；显式 `profile=native` 时调 `acp.native_runtime.run_native_acp_streaming`（每 Agent 常驻进程/会话复用）；`profile.text_kind="text"`、原生 id；把 ACP 回调原样映射到边界事件 |
| `FailedTransport` | `transport.py` | 显式 ACP 但 adapter 不可用 / 配置非法时的一轮：直接返回 127 错误，不发事件 |
| （测试）`FakeRobotTransport` | `backend/tests/test_transport_conformance.py` | 只实现 Protocol、不接网络，与 CLI/ACP 跑同一组断言——证明接长连接机器人时能直接复用验收 |

**工厂与降级**：`select_transport()` 复刻原来的探测顺序（`resolve_transport` → 仅 ACP 引擎
`detect_adapter`：`acp_command` → `ARENA_ACP_*` → PATH → `~/.arena-runs/acp`），并返回
`TransportSelection`：

- 显式 `acp` 探测不到 → `FailedTransport` + `error`（该轮写 error，**不静默改道**）；
- `auto` 探测不到 → `CliTransport` + `fallback_reason`（该轮 progress 写明原因后照跑）；
- **DSH（`dsh` 属于 ACP-only）**：`auto` / `acp` / `native` 探测不到 → `FailedTransport` + `error`，
  不设 `_cli_fallback`、不写 `fallback_reason`，运行期失败也不降级 CLI；`transport=cli` 直接拒绝；
- 运行期 adapter 起不来（`crash`/`auth`/`protocol`）→ `selection.fallback_after_failure()`
  只在 `auto` 且当前是 ACP、且不是 DSH 时给出 `CliTransport` + 中文归因；显式 ACP 与 DSH 永不降级。

daemon 侧只持有 `active: AgentTransport` 与 `selection`，不再出现「cli 走 runner / else 走
acp」的分派。outbox 的落盘与补发仍由 `TurnWriter` 负责（§17），传输层只交付事件，不碰磁盘。

**行为等价性怎么守**：`test_transport_conformance.py` 对 CLI / ACP / 假 robot 跑同一组断言
（kind 合法、`seq` 连续、`turn_id` 一致、终态唯一、`tool_call`/`tool_result` 按 `call_id` 配对、
用量归一化为 `TokenUsage`）；原有 `test_listener*.py` / `test_acp_*.py` 不改断言即可全绿，
覆盖 `auto` 探测顺序、降级 progress 文案、显式 ACP 失败语义、turn 事件 kind 与 outbox 补发。

**尚未做**：真机长连接机器人实现（本片只留 Protocol 与假实现）；每 agent 独立的 transport
配置项（当前仍是 listener 级 `transport=auto|cli|acp|native`，其中 `native` 显式 gated、fail-closed、
不走 ACP→CLI 降级，按 `docs/plan/core-assets-plan.md` §4.4 的目标态逐步推进）。

### 18.1 prompt 分两层：静态段走 system 通道（item 227）

> 代码：`listener/prompt.py`（切分 + 通道决策）、`listener/transport.py`（`TurnRequest` 新字段）、
> `listener/runner.py`（`CliPreset.system_prompt_flag`）、`listener/acp/transport.py`（能力探测）。
> 详细取舍见 `docs/prompt-management.md` §15.2。

一轮唤醒的 prompt 分两份：**static**（`## 一、你是谁` / `## 三、你能用什么工具` / `## 收尾（必须）`）
与 **dynamic**（`## 二、现在什么情况` / `## 四、owner 的持久指令` / `## 本轮生效配置` / 交接卡）。static 跨唤醒不变，
dynamic 每轮都变。S4 起 `situation` 只保留「自上次唤醒新增 N 条事件」的计数与 `event_list` 入口，
不再贴事件内容（原先的 `## 最近事件` 段）也不再贴记忆（`## 上次你留了什么` 段）。

- **谁来选通道**：核心层 `prompt.system_prompt_channel()`，按 `ARENA_PROMPT_SYSTEM`（`auto|off|force`）
  + 客户端能力位 + static 字数决定。`transport.py` 不认识任何客户端，只把结果交给实现。
- **CLI**：`CliPreset.system_prompt_flag` 是能力位，只有 `claude` 有（`--append-system-prompt`）。
  有 flag 时 static 走 flag，stdin 只给 dynamic；没有就整份 inline（与改造前逐字节相同）。
  **Windows `.cmd` 命令行上限**：npm 安装的 `claude` 是 `claude.cmd` 垫片，经 cmd.exe 解释时的
  命令行上限约 8160 字符；`CliTransport` 在拼 `--append-system-prompt <static>` 前按
  `subprocess.list2cmdline` 估算**PATH 解析后的全名**（`claude` → `...\npm\claude.cmd`，安装路径
  同样计入上限），超限（`.cmd`/`.bat` 取 8000 保守上限，原生 exe 取 32767）就本轮
  static 段退回 inline（内容不丢），避免 cmd.exe 以 exit 1 输出 GBK「命令行太长」被按 UTF-8 解码成乱码。
- **ACP**：`initialize` 的 `agentCapabilities.sessionCapabilities` 里有 `systemPrompt` 键、且值不是 `None`，
  就按 append 尝试（2026-11-25 放宽）：`codex-acp` 2.11.0 广播 `{"systemPrompt": {}}`（空对象、没有
  `mode`，能力键存在即认这个参数），`claude-agent-acp` 广播 `{"mode":{"override":{}}}`（只声明 override，
  但实测接受 append；我们绝不用 override——会顶掉 agent 自带的 preset）。`mode` 是字符串/数组等认不出的
  形状也保守发 append，只在日志记一条「systemPrompt 能力形状未知」；没有这个键或值为 `None` 才降级 inline。
  `systemPrompt` **只在 `session/new` 注入一次**（`{"mode":"append","content":[…]}`），`session/load` 与
  `session/prompt` 都不带——复用轮再发一遍会让服务端前缀缓存整段失效，通道记 `reused`。带上去被 adapter
  拒收就 pop 重试，仍不行本轮 inline 并在日志写原因——**探测/协议问题永远只降级，不让这一轮失败**。
- **system 段变了就换会话**（item 273 S1 起判据换 `rebuild_key`，见下一条；这里保留旧链路说明）：
  `prompt.static_fingerprint(static)`（sha256 前 12 位）随会话记录落库
  （ACP 存在记录 JSON 的 `sh`，CLI 存在 `sh:<cli>` 键），**但只在本轮真注入过时写**：ACP 要求通道为
  `acp_session_new`（会话新建时带上了 `systemPrompt`），CLI 要求通道为 `cli_flag`（真加了
  `--append-system-prompt`）；`inline` 轮写空串。每轮先比指纹：相等 → 复用不注入；不等 →
  不 resume、新开会话并注入，progress 写「system 段变更（old→new），已换新会话」；老记录没有 `sh`
  按不一致处理。因此 inline 客户端（codex CLI、`ARENA_PROMPT_SYSTEM=off`、静态段超长）不跨轮 resume——
  续用只发增量（不含静态段），复用等于丢契约。前提取舍见 `docs/prompt-management.md` §15.2。
- **判据：`rebuild_key`，不是静态文本**（item 273 S1）：system 段从 3 段扩到 12 段（`platform` / `who` /
  `owner` / `competition` / `role` / `playbook` / `capabilities` / `workspace` / `tools` /
  `subscriptions` / `config` / `closing`），每轮重生一次静态文本，但**要不要换会话**只看
  `prompt.rebuild_fingerprint(me, competition_signature, room_sig)`（sha256 前 12 位）：它哈希权限边界（role_kind /
  trading_enabled / capabilities / mandate / local_tools_allowed / allow_web / permission_mode）、账户归属（`owner_user_id`）、
  参赛签名（`contest_id + account_id + account_name + prompt_version`）与 `prompt_profile.sections` /
  `max_chars`，以及群聊轮的 `room_sig`（房间 + 成员；DM 轮为空串）。**不哈希** brief / 打法文案 / 订阅 / 盯盘 / 净值名次。于是「改一句角色描述」「多订阅一类事件」
  只通知不重建（owner 拍板：文案更新不值得扔掉前缀缓存），而「改 mandate」「换 owner」「报名/退赛/升版规则」
  必须重建。记录 JSON 键 `sh` → `rk`（CLI 裸键前缀 `sh:` → `rk:`），`decode_record` 读
  `data.get("rk", data.get("sh", ""))`——老记录存的是静态文本哈希，算法不同必然不等，**每个 agent 首次唤醒
  换一次会话**。`rebuild-key` 由 `GET /api/v1/agent/environment/rebuild-key` 每轮提供（轻查询，
  `GET /api/v1/agent/environment` 才是组装时才调的完整快照）。
- **契约版本锚点 `PROMPT_CONTRACT_VERSION`（listener 2.0）**：静态段首行写「提示词契约版本 **2.0**」，
  对应 `prompt.py` 的 `PROMPT_CONTRACT_VERSION`（与 `listener/__init__.py` 的 `__version__` major 对齐）。
  它和 `PROMPT_BUILD_VERSION` 是两件事：`PROMPT_BUILD_VERSION`（当前 13）是**缓存键**——只在静态段结构/文案
  真变时 +1，触发一次性的会话重建；`PROMPT_CONTRACT_VERSION` 是**给人看的语义版本**，用来解释「为什么这一轮
  换了会话」。硬契约变化（如 2.0 的迁移边界、分层提醒）**至多触发一次**带原因（progress「配置需要重建会话
  （old→new）」）与最小有界交接卡的重建，之后普通重启、软配置（brief / 打法 / 订阅 / 盯盘 / 显示名）变化
  **都不换会话**，同一会话重启/重连稳定续用（`test_rebuild_key.py` / `test_prompt_rebuild_key.py` 钉死）。
  不要把每次小补丁都做成重建——`rebuild_key` 只看硬边界，软配置走每轮动态 `current_config` 段。
- **长度守卫**：static ≥ 100000 字（`STATIC_PROMPT_MAX_CHARS`）一律退回 inline 并打 warning（常量段涨这么大
  说明有人塞了动态内容）。
- **审计**：这一轮走哪条通道会随 prompt 快照上报（`run_prompt.system_channel` / `system_chars`，
  通道取值 `inline` / `cli_flag` / `acp_session_new` / `reused`），后台 Prompt 审计 tab 的徽章就来自这两列；
  老 listener 不传时为空，页面不画徽章。**同一份快照还带 `context_session_id`（item 243 S1b）**——
  本轮实际用的 CLI 会话 id（ACP 是 `session/new` 返回的或 `session/load` 复用的 id，CLI 是 `--resume`
  的 id，没有会话就是 NULL），以及 `session.load_failed`（`session/load` 失败回退新开会话时置真）。
  传输层把这三件事一起放进 `SystemPromptState` 回调给 daemon——它们本来就是「spawn 前那一刻」的同一份
  事实，多一条上报路径只会多一个能漂移的地方。
- **system 段不许随授权变**（item 243 S1a，S1 后仍然成立）：12 段的文字只由角色、mandate、工具表、
  收尾契约、环境快照决定；`access`（`full` / `held`）是「这一轮能干什么」，属于 `situation`（dynamic）。
  混进去的后果是每次换唤醒来源就翻新 system 文本 → 前缀缓存失效（线上实测：15 次全量里 10 次是它）。
  两条钉死：`test_static_section_ignores_wake_access`（文本逐字节相同）、
  `test_rebuild_key_is_stable_across_event_types_and_access`（`rebuild_key` 相同——复用轮连文本都不重发）。
- **记忆与事件不自注入**（item 243 S4）：`build_prompt_sections` 不再拼 `## 上次你留了什么`
  （desk + 最近 3 条笔记）与 `## 最近事件` 两段；`situation` 里只写一行增量
  「自上次唤醒新增 N 条事件，用 `event_list` 查」。N 由 `Listener._event_delta()` 用**进程内游标**
  `_last_event_id`（上次唤醒看到的最大事件 id）算 `#{id > 游标}`，不是「最近 10 条」的条数；
  窗口顶到 10 条时写「至少」（更早可能还有），拉取失败或重启第一轮（没有游标）只给入口、
  不把历史条数冒充新增。agent 要看内容自己调 `desk_get` / `note_list` / `event_list`
  （`since` / `after_id` 增量）。超预算裁剪因此只剩 `tools` 一段。
  **合并后每个 agent 会换一次会话**（静态段不变量 + 段结构变化 → 指纹变），这是预期行为；
  回滚方式 = 把两段注回 `build_prompt_sections`，无数据迁移。
- **真机生效前提**：prompt 在 listener 侧拼，**不重装 listener 不生效**；`ARENA_PROMPT_SYSTEM=off`
  可随时回滚到「整份当用户消息」。



## 19. Windows 静默运行（隐藏窗口 + 无控制台子进程）

owner 反馈「本机经常弹出 cmd 窗口」。根因有两层，必须同时修，只做一层仍会闪窗：

1. **计划任务本身带可见控制台**：`schtasks /Create /TR 'cmd.exe /c run.cmd'` 注册出来的任务，
   登录后常驻一个可见的 `cmd.exe` 窗口（`user32` 枚举得到 `PseudoConsoleWindow` 类）。
2. **子进程每轮新建控制台**：listener 拉起 `claude` / `codex` CLI、ACP adapter，以及
   `taskkill` 时都没有抑制控制台分配，每次唤醒闪一下。

### 19.1 注册：隐藏任务 + wscript 垫片

`schtasks` 的命令行参数**没有**隐藏窗口的开关，`<Hidden>true</Hidden>` 也**只隐藏任务计划
程序界面里的条目**（Windows 11 22631 实测：加了这个节点，任务拉起的 `cmd.exe` 仍有可见
窗口）。所以注册改走 XML，并且把启动方式整体换掉：

- `installer.py` 生成 `task.xml`（UTF-16，`schtasks /Create /TN <task> /XML task.xml /F`）：
  `Principal` 仍是 `InteractiveToken` + `LeastPrivilege`（等价原 `/RL LIMITED`），触发器仍是
  `LogonTrigger`（等价 `/SC ONLOGON`），`Settings` 复刻 `schtasks` 默认值（含
  `MultipleInstancesPolicy=IgnoreNew`），另加 `<Hidden>true</Hidden>`。
- `Action` 改为 `wscript.exe //B //Nologo "<home>\launch.vbs"`。`launch.vbs` 用
  `CreateObject("WScript.Shell").Run(...)` 以**窗口样式 0（SW_HIDE）** 拉起
  `cmd.exe /c "<home>\run.cmd"`，第三个参数 `True` 表示等它结束 —— 任务状态仍算 Running，
  与原来「cmd 常驻」一致，且退出码通过 `WScript.Quit rc` 回传，失败重启语义不变。
- `run.cmd` 里的 `>> listener.log 2>&1` 重定向**不受影响**（隐藏的是窗口，不是句柄）。
  日志仍在 `~/.arena-runs/listener/agent-<id>/listener.log`。
- 分发包的 PowerShell 安装器（`install_scripts.py`）同构：`Write-LauncherScript` 写同一份
  VBS，`New-ScheduledTaskSettingsSet -Hidden`，`Action` 为 `wscript.exe`。

两个 VBS 踩过的坑：

- **取返回值必须写函数调用式** `rc = sh.Run("cmd.exe /c ""...""", 0, True)`。省略括号的
  语句式 `sh.Run "..."` 只能当独立语句；赋值给变量时 `cscript` 报
  `(5, 13) 语句未结束`——这个只有真机跑任务才暴露，单测只能钉字符串形态。
- 文件必须写 **UTF-16（带 BOM）**：wscript 按 ANSI 读无 BOM 文件，路径里有中文会乱码。

**停止/卸载必须整树杀**：`schtasks /End` 只结束任务**直接启动**的那个进程。换成 wscript
之后，被结束的是 wscript，而 `run.cmd` 的守护循环（item 204）和里面的 python 会活下来；
只杀 python 的话循环 5 秒后又把它拉回来。所以 `_find_listener_processes` 同时按
`--workdir` 匹配 python、按 `run.cmd` 匹配 `cmd.exe`、按 `launch.vbs` 匹配 `wscript.exe`，
`_terminate` 用 `taskkill /F /T` 整树杀（Windows 11 实测：只做 `/End` 时循环 cmd 残留，
修复后停止前后进程集合从 3 个降为 0）。

### 19.2 子进程：`CREATE_NO_WINDOW`

新增 `backend/app/agent/listener/windowless.py`：

```python
def no_window_kwargs(os_name: str | None = None) -> dict[str, int]:
    """Windows 下让子进程不分配控制台；其它平台返回空 dict（不传 flag）。"""
```

覆盖点（漏一处就还会闪窗）：

| 位置 | 用途 |
|---|---|
| `runner.py` `run_cli` / `run_cli_streaming` | 每轮拉起 CLI（`claude` / `codex` 是 `.cmd` 垫片） |
| `runner.py` `_kill_tree` | 超时掐断时的 `taskkill` |
| `acp/transport.py` `run_acp_streaming` | ACP adapter（`cmd /c *.cmd` 垫片，`acp` 模式每轮） |
| `acp/native_runtime.py` `run_native_acp_streaming` | 同一 `spawn_argv` 启动常驻 adapter 进程（`native` 模式） |
| `acp/detect.py` `_probe_version` | 安装/选择传输时跑 `adapter --version` |
| `win_console.py` `run_win` | 安装器的 `schtasks` / `taskkill` / `powershell` / `icacls` |

`CREATE_NO_WINDOW` 只影响控制台窗口的分配，**不影响** stdin/stdout/stderr 管道 ——
ACP 的 JSON-RPC 走管道，CLI 的 prompt 也走管道，语义不变
（`test_transport_conformance.py` 与 `test_acp_transport.py` 的假 adapter 端到端用例验证）。

### 19.3 单测与真机验证

- `backend/tests/test_listener_windowless.py`：平台映射（nt → `CREATE_NO_WINDOW`，posix → 空）
  + 上表每个转发点用 monkeypatch 捕获 kwargs 断言 flag 确实传下去。
- `backend/tests/test_listener_installer.py`：`task.xml` 含 `<Hidden>true</Hidden>` / 登录触发 /
  最小权限 / `wscript.exe`，`launch.vbs` 是 UTF-16 且用 `sh.Run(...)`，卸载与回滚都不留这两个文件。
- 真机验收（一次性 agent-id，验完立刻卸载；**不要**拿正在交易的 agent 做实验）：
  1. `install` 后 `Export-ScheduledTask -TaskName ArenaAgentListener-<id>` 应看到
     `<Hidden>true</Hidden>`、`<Command>wscript.exe</Command>`、`<Arguments>//B //Nologo "...\launch.vbs"</Arguments>`；
  2. `schtasks /Run` 后 `Get-ScheduledTaskInfo` 的 `State` 为 `Running`；
  3. 用 `user32 EnumWindows` 枚举该任务进程树（wscript / cmd）的可见窗口，应为空；
     对照组（旧格式的 `ArenaAgentListener-d51d9b8e-4a3b-4733-9f2c-000000000003`）的 `cmd.exe` 能枚举到 `PseudoConsoleWindow`，
     证明检测本身有效；
  4. `installer uninstall --agent-id <id>` 后任务与脚本消失，进程为 0——包括 wscript、
     循环中的 `cmd.exe` 与 python（`schtasks /End` 只杀掉 wscript，必须整树清）。


### 2026-12-03 运行包版本门禁

`python -m scripts.check_listener_version_bump` 比较基线与工作区（`--staged` 比较暂存区）。`backend/app/agent/listener/**` 内任一纳入版本控制的文件变化都要求 `__version__` 提升，包括资源、注释、docstring 和删除文件；Python 缓存除外。AST 分类只解释差异，不提供豁免。CI 已调用该门禁。运行包版本为 2.1.1。


## 2026-12-30：listener 2.3.0

- `__version__` 2.2.33 → **2.3.0**；提示词契约版本 2.3（`PROMPT_CONTRACT_VERSION`）。
- 新协议只维护单轨 prompt：`config_delta` 增量段已删除，配置以每轮 `current_config` 为权威；平台建议所有 agent 升级到 2.3.0 以获得最新 prompt 与去重能力。
