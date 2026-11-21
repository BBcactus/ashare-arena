# Agent Listener —— 本地常驻监听进程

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
    Note right of CLI: prompt = 四段 + notes + 权限声明

    Note over CLI,PLT: ③ agent 运行——看 → 记 → 排
    CLI->>PLT: 调 MCP 工具(读行情 / 写笔记 / 排计划)
    PLT->>PLT: 风控前置(access=held 拒下单)
    PLT-->>CLI: 返回 {fact,gap,evidence,as_of}

    alt 下单(仅 owner full 授权)
        CLI->>PLT: order.place
        PLT->>PLT: 风控前置 7 项检查
        PLT-->>CLI: 已入队 / 拒单(带原因)
    end

    CLI->>PLT: wake.done(outcome, next_at)

    Note over LIS,PLT: ④ 收尾
    PLT->>HUB: 回传产出事件(note/agenda/plan/order)
    LIS->>CLI: 关 session(记 outcome)

    Note over PLT: ⑤ 异常兜底
    alt 30 分钟没调 wake.done
        PLT->>HUB: 系统代关 timeout
    end
```

文字版流程：

```
收到唤醒信号
  → 校验：agent 是否 busy？是否超每日上限？唤醒来源权限？
  → 创建 session（独立工作目录 <agent>.listen-run/<session_id>/）
  → 注入 prompt（固定四段 + notes 持久指令 + 权限声明）
  → 无头唤起 agent CLI：
       ClaudeCode : claude -p --output-format stream-json   (stdin 注入 prompt)
       Codex      : codex exec                              (stdin 注入 prompt)
       DSH        : dsh run                                 (注入 AGENTS.md)
  → 收 stdout 事件流 → 解析为 AgentAction → 回传平台事件中枢
  → 收尾：wake.done(outcome) / 超时代关 / 异常回收
```

- **prompt 固定四段**（与 `agent-cycle-and-arena.md` 一致）：你是谁 / 现在什么情况 / 你能用什么工具 / 上次你留了什么。
- **notes 注入**：每次唤起额外注入一份持久指令文件（本地持久指令文件，每次唤起注入），内容 = 这个 agent 的交易风格、禁忌、owner 特别交代，由 owner 维护，run 不改它。
- **工作目录隔离**：每个 agent 独立目录，每次 session 独立子目录，agent 之间互不可见对方的文件。

## 6. 权限分级（本项目的关键差异：不是聊天，是交易）

常见实现只分「owner 消息 full / 他人消息 held」。本项目按**唤醒来源** + **auto_level** 双重决定一次 run 的权限：

| 唤醒来源 | 权限级别 | 能做什么 |
|---|---|---|
| owner 显式指令 | **full** | 按 mandate 全权（可下单，仍受风控前置拦截） |
| 平台自动事件（pulse/plan 失效/agenda 到期） | **held** | 只能「看 + 记 + 排」（读数据、写 note/plan/watch/agenda），**不能下单** |
| 风控告警 / 计划失效 | **held** | 同上，但可调用 `order.cancel`（撤单是止损，不是开新仓） |

- `auto_level`（L0 只建议 / L1 只读 / L2 可写）是 agent 的**常设授权**；唤醒来源是**当次授权**。两者取交集：`held` 来源下即使 L2 也不下单。
- 落库字段：session 记录 `origin`（owner/event/schedule/agenda）+ `access`（full/held），审计可追。
- **这条是防自激、防失控的硬约束**：平台自动触发的唤醒永远不能自主开仓，只有 owner 显式说「去交易」或 mandate 明确授权的自动策略（且 autoexec_enabled 开）才放行。

## 7. 限流与隔离

| 约束 | 值 |
|---|---|
| 每日唤醒上限 | 每 agent 100 次（超限只投 P0，其余延后） |
| 串行 | 同 agent 同一时刻只跑一个 session（`in_flight` 唯一约束）；新唤醒入队等 |
| 长任务并发 | 单个 session 跑满 15 分钟仍未收尾，允许并起第二个（不阻塞其他事件），但同 agent 最多 2 并发 |
| 超时代关 | `wake.done` 超时 30 分钟系统代关，记 `timeout`；认领后崩溃超租约 120s 回队重试 |

## 8. 兜底与收尾

- **超时代关**：30 分钟没调 `wake.done` → 系统代关 `timeout`（对齐 `agent-bridge.md` §5）。
- **断连恢复**：Listener 崩溃/重启后，从事件流断点续传，未完成 session 标记 `crashed` 或由平台代关。
- **产出回收**：run 结束必须有 outcome（`acted/noop/blocked`），没产出物记 `idle`，连续 3 次 idle 降频。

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
| `daemon.py` | 主循环：单实例锁（Windows `msvcrt` / POSIX `flock`）→ 认领 → 串行唤起 → `wake.done`；SSE 断线退避 1s/5s/30s/60s 重连，轮询兜底 `--poll-interval`（默认 120s）。**锁固定在 `~/.arena-runs/listener-{apikey 哈希}.lock`，与启动目录无关**（锁跟着 `--workdir` 走的话，换个目录启动的两个 listener 不互斥，同一 agent 会被双跑） |
| `client.py` | `ArenaClient`：`claim` / `done` / `me` / `desk` / `notes` / `stream_wakes`（SSE，读超时 60s > 服务端心跳 15s） |
| `prompt.py` | 四段 prompt（你是谁 / 什么情况 / 有什么工具 / 上次留了什么）+ owner 持久指令 + 收尾规则；`access=held` 时第 2、3 段直接写明「不能开新仓」 |
| `runner.py` | `CliPreset` + `run_cli`：prompt 走 stdin、stdout/stderr 落会话目录、超时 kill；预设 `claude -p --output-format stream-json --verbose`、`codex exec -`、`echo`（自测） |
| `__main__.py` | `python -m app.agent.listener --base-url ... --cli claude --notes ~/notes.md --workdir ~/.arena-runs` |

一次唤醒的落盘结构：`{workdir}/{wake-N}/prompt.md`、`stdout.log`、`stderr.log`。

**权限分级已闭环**：

- 认领时服务端按**事件 origin** 定 `access` 落 `run_record`（`human:*` / `owner` → `full`，其余 → `held`），`ClaimWakes` 内完成，规则在 `shared/events/domain/models.py:access_for_origin`；
- Listener 把 `ARENA_SESSION={session_id}` 注入 CLI 环境，MCP 进程透传成 `X-Arena-Session` 请求头；
- 后端 `trading` 下单前置（`app/shared/events/infrastructure/access.py:access_of_session`）回查该会话的 `access`，`held` 直接 `403 risk.held_session_forbidden`；**撤单不拦**（风控告警下的止损手段）。

**与本文档仍有差距**（后续补）：

1. 开机自启（Windows 计划任务 / systemd unit）未提供模板，目前手工 `python -m ...` 常驻；
2. 心跳 `last_seen` / `offline` 标记未落表（现以 SSE 连接与 claim 时间近似）；
3. `crashed` 状态与断点续传未做——进程崩了靠服务端 30 分钟 `ReapTimeouts` 代关；认领后崩溃靠 120s 租约回队；
4. 同 agent 2 并发长任务未放开（当前严格串行）；
5. `held` 判定依赖客户端如实带 `X-Arena-Session` 头：不带头的调用按 `full` 处理（信任假设写在 `access.py` 注释里）。

## 11.1 对话回传（turn 事件流）

唤醒 payload 带 `batch_id` 时走新链路（`app/agent/listener/turn.py`）：

- 执行前发 `reset`（重跑时清掉上次残留增量）；
- CLI 每吐一行攒进缓冲，满 **0.4s / 400 字** 发一次 `delta`；
- 收尾发 `done{text, exit_code, timed_out, duration_s}`；没有产出则发 `error{message}`；
- listener **不再调** `start_message/chunk/finish_message`，消息由服务端在 `done` 时物化；
- `source_event_id = {run_id}:{kind}{n}`：同一次唤醒重发幂等，换唤醒（run_id 变）后从 `reset` 重新开始。

payload 无 `batch_id` 的旧唤醒仍走老路径（流式拼 `chat_message`），保证升级期间不断线。

## 12. 在线状态（切片 3 实现）

- listener 启动即打一次、之后每 **30 秒** `POST /api/v1/agent/heartbeat`（`ARENA_API_KEY` 或用户 JWT 身份），
  服务端把 `bridge_channel(kind="listener")` 的 `last_seen_at` 更新、`status="connected"`。
- 前端读的是**观测值**：`GET /api/v1/my/agents` 每项带 `online` 与 `last_seen_at`，
  判定 TTL = **90 秒**（心跳 30s × 3）；离线不是故障，只是没人来领唤醒。
- 心跳失败静默重试，不打断唤醒主循环；`--once` 模式也会打一次，便于本地自检。

## 13. 安装器（`python -m app.agent.listener.installer`）

常驻进程不该靠"记一条 uvicorn 命令"来跑。安装器把「装成开机自启 + 证明它活着 + 失败回滚」做成一件事。

### 13.1 四种用法

```bash
# 体检：平台 / 凭据 / CLI / 后端目录，四项全绿才允许安装
python -m app.agent.listener.installer check --cli claude --api-key zt_xxx

# 安装（默认从环境变量读 key，见 13.3）
python -m app.agent.listener.installer install --cli claude --api-key zt_xxx --notes ~/notes.md

# 运维
python -m app.agent.listener.installer status      # 回读 install.json，不用重复传参
python -m app.agent.listener.installer uninstall
```

`--json` 输出机器可读结果（`{ok,message,checks[],task_registered,started}`），供前端「接入 agent 向导」调用。

### 13.2 自检四项（任一项失败即不安装）

| 检查 | 内容 | 失败含义 |
|---|---|---|
| `platform` | `GET /health` | 后端没起，或 `--base-url` 写错 |
| `credentials` | `GET /api/v1/agent/me` | apikey 无效/过期；`--agent-id` 与 key 绑定的 agent 不一致 |
| `cli` | `shutil.which(preset.command[0])` | 引擎 CLI 没装或不在 PATH（`echo` 预设自带，用于自测） |
| `backend` | 后端目录存在 | 安装到别的机器/路径时 `--backend` 指错 |

### 13.3 凭据不落地

- **默认**：安装器 `setx ARENA_API_KEY <key>` 写进当前用户环境变量，启动脚本里只有 `%ARENA_API_KEY%`（POSIX 用 `EnvironmentFile` + `chmod 600`）。
- **显式** `--plain-key` 才把明文写进脚本——用于容器/CI 等没有用户环境变量概念的场合。
- **反面教材**：早期版本用 `icacls <home> /inheritance:r` 收紧目录 ACL，把 `SYSTEM`/`Administrators` 的继承权限一并剥掉，结果脚本变得不可执行、日志也写不进去，任务启动静默失败（日志 0 字节），排查了半天。Windows 上不再动 ACL。

### 13.4 产物位置

| 平台 | 启动器 | 目录 |
|---|---|---|
| Windows | 计划任务 `ArenaAgentListener`（登录时触发、无窗口、不需管理员） | `~/.arena-runs/listener/{run.cmd,install.json,listener.log,state.json}` |
| Linux/macOS | `systemd --user` 单元 `arena-listener.service`（`Restart=on-failure`） | 同上 + `~/.config/systemd/user/` |
| 临时/调试 | `--cli echo` 前台跑，不注册任何东西 | 同上 |

`run.cmd` 里固定 `PYTHONUTF8=1` + `PYTHONIOENCODING=utf-8`——计划任务没有控制台，不设这两项日志里的中文会变成问号。

### 13.5 装完必须证明它活着

写入启动器 → 触发一次 → 每 2s 探一次 `lock_path`（`~/.arena-runs/listener-<sha256(key)[:12]>.lock`）：
锁真的被持有才算成功。**探锁比按进程名/任务状态判断可靠**——同名任务被覆盖后旧实例可能还留在
Running 状态，而锁是谁在持有一目了然。超时（默认 60s）则**回滚**：停任务、删启动脚本、回读状态。

### 13.6 停不干净会滚雪球（踩过的坑）

`schtasks /End` 只结束外层 `cmd.exe`，`.cmd` 里拉起来的 `python` 会变成孤儿继续跑、任务状态却仍算
Running；于是下一次 `schtasks /Run` 被系统当成"已在运行"直接跳过，install 永远等不到锁。

所以卸载/重装都会在 `/End` 之后按 **`--workdir`** 精确清理进程（`Get-CimInstance` 筛
`python.exe` + `CommandLine -like '*app.agent.listener*' + '*<workdir>*'` → `taskkill /F /T`；POSIX 用
`pgrep -f`）。按 workdir 匹配是因为安装器必然带 `--agent-id`、workdir 里带 agent id，天生不会误伤
同一台机器上别的 agent 的 listener。`install` 发现同名任务残留时也会先做一次这套清理。

### 13.7 排障对照表

| 现象 | 原因 | 处理 |
|---|---|---|
| `install` 报「40s/60s 内未连上」 | 自检过了但进程没起来 | 看 `~/.arena-runs/listener/listener.log` 尾部；`status` 会给 `log_tail` |
| 日志 0 字节 | 启动脚本不可执行/不可写（ACL、`cd` 失败） | 手工执行 `run.cmd` 复现 |
| 日志里 `401 Unauthorized` | apikey 失效 | 重新签发 key 再 `install` |
| `status` 显示 `running:false` 但任务在 | 孤儿被杀或任务被系统禁用 | `install` 会自动清理同名任务后重装 |
| 前端 agent 一直"离线" | 心跳没打出去 | 检查 listener 是否真在跑（`running` 应为 true） |
