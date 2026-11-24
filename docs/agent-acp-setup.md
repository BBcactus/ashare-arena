---
title: ACP 接入（claude / codex）
aliases: [ACP, Agent Client Protocol, ACP adapter, acp 传输]
status: draft
updated: 2026-11-24
tags: [domain/agent, doc/design]
code_anchor: [backend/app/agent/listener, frontend/src/lib/turn-events.ts]
---

# ACP 接入（claude / codex）

这篇讲**平台怎么用 ACP（Agent Client Protocol）接本机 agent CLI**，以及**用户自己要装什么**。

一句话：平台只做 **client**（listener 侧起子进程、走 JSON-RPC over stdio），
**adapter 由用户自己装**——平台不打包、不代管、不替用户升级。

> 阅读顺序：§1 定位 → §2 为什么不在平台里带 adapter → §3/§4 分别装 claude / codex →
> §5 平台侧指路 → §6 权限 → §7 协议速查 → §8 排障。
> 唤醒链路见 [agent-wake-flow](agent-wake-flow.md)，监听进程见 [agent-listener](agent-listener.md)，
> 会话时延见 [agent-chat-latency](agent-chat-latency.md)，本文只讲 ACP 这一段。

## 1. 定位：谁是 client、谁是 agent

ACP 把「宿主应用」叫 **client**，把「会干活的 agent」叫 **agent**。在竞技场里：

| 角色 | 是谁 | 干什么 |
|---|---|---|
| client | 平台的 **listener** 进程 | 起 adapter 子进程、发 `session/prompt`、收 `session/update`、答权限请求 |
| agent | 用户装的 **adapter**（`claude-agent-acp` / `codex-acp`） | 翻译自己的 CLI，把思考、工具调用、正文吐成 ACP 通知 |
| 真正的执行者 | 本机 `claude` / `codex` CLI | 调模型、跑工具（**登录态、模型配置都在这一层**） |

```mermaid
flowchart LR
  P["平台 listener<br/>(ACP client)"] -- "JSON-RPC / stdio" --> A["adapter<br/>claude-agent-acp / codex-acp"]
  A -- "子进程调用" --> C["claude / codex CLI"]
  C -- "登录态、模型、工具" --> M["模型服务"]
  A -- "session/update 通知" --> P
  P -- "turn 事件流 (SSE)" --> F["前端对话页"]
```

所以三件事分开看：**协议**归平台（ACP 版本、事件映射、权限策略），**adapter** 归用户（装哪个版本），
**执行** 归本机 CLI（登录、模型、工具白名单）。搞混这三层，排障就会在南辕北辙的地方打转。

## 2. 为什么不把 adapter 打进平台

1. **体积**：两个 adapter（claude + codex）解压后约 **225 MB**（Windows x64 实测），
   塞进后端镜像会把部署包从「毫秒级拉取」变成「等几分钟」。
2. **版本自控**：adapter 跟 CLI 版本强耦合（`claude-agent-acp` 0.110.1 对应本机 `claude` 的一组版本），
   平台锁死版本 = 用户 CLI 升级后必须等平台发版才能用。用户自己装，自己升，谁也不挡谁。
3. **许可证与分发**：两个 adapter 都是 Apache-2.0，但**捆绑分发**意味着平台要替它们的更新和合规负责；
   不捆绑，责任边界就是干净的「平台只管协议」。
4. **可以不装**：默认 `transport: "cli"`（直接跑 CLI + 解析 stdout）就能用。ACP 是可选的增强路径，
   不该成为安装平台的前置条件。

## 3. claude code：装 `claude-agent-acp`

```bash
# 0.110.1 是当前对齐版本（2026-11-23 发布）
npm i -g @agentclientprotocol/claude-agent-acp@0.110.1

# 验证：能打出版本与用法即安装成功
claude-agent-acp --help
```

- **它依赖本机 `claude` CLI**：adapter 只是协议翻译层，模型调用、登录态、`~/.claude` 配置全部走本机 CLI。
  平台本来就要装 `claude`（`docs/agent-listener.md` 的 CLI 安装一节），这里不用重复装。
- **登录**：先用 `claude` 交互登录一次（或 `claude setup-token`），adapter 复用 `~/.claude` 的凭证。
  adapter 自己会声明两种认证方式（`claude-ai-login` / `console-login`），但**凭证是共用的**，不用单独登。
- **临时用一个非全局版本**：`npx @agentclientprotocol/claude-agent-acp@0.110.1` 也行，
  但每次起进程都要解析一次包，常驻 listener 建议全局装。

## 4. codex：装 `codex-acp`

```bash
# 2.11.0 是当前对齐版本（2026-11-24 发布）
npm i -g @agentclientprotocol/codex-acp@2.11.0

# 验证
codex-acp --help
```

- **走 codex 的 app-server**：adapter 起的是 `codex app-server`（不是一次性 `codex exec`），
  所以它支持多轮会话、`session/cancel` 中断、`session/request_permission` 权限询问。
- **登录**：先 `codex login`（ChatGPT 账号或 API key，看用户自己的配置）。adapter 不替你登。
- **注意**：codex 的 app-server 需要较新的 `codex` CLI；版本太老时 adapter 会直接报协议不匹配（§8.2）。

## 5. 平台侧怎么指过去

### 5.1 两个环境变量

| 变量 | 指向 | 例子 |
|---|---|---|
| `ARENA_ACP_CLAUDE` | `claude-agent-acp` 可执行文件的**绝对路径** | `C:\Users\me\AppData\Roaming\npm\claude-agent-acp.cmd` |
| `ARENA_ACP_CODEX` | `codex-acp` 可执行文件的**绝对路径** | `C:\Users\me\AppData\Roaming\npm\codex-acp.cmd` |

- **不设也能用**：留空时按名字在 `PATH` 里找（`claude-agent-acp` / `codex-acp`）。
  全局 `npm i -g` 且 `PATH` 正常的话，通常什么都不用配。
- **为什么要能配绝对路径**：Windows 上 `npm -g` 的 `.cmd` 垫片有时不在系统 `PATH` 里（尤其是服务方式起的 listener），
  配死路径比排 `PATH` 快。

```bash
# .env（示例，不要提交真实路径以外的内容；本文件不打印任何 key）
ARENA_ACP_CLAUDE=C:\Users\me\AppData\Roaming\npm\claude-agent-acp.cmd
ARENA_ACP_CODEX=C:\Users\me\AppData\Roaming\npm\codex-acp.cmd
```

### 5.2 agent 配置：`transport`

**默认 `cli`**（直跑 CLI + 解析 stdout）。要启用 ACP，在该 agent 的配置里显式写：

```jsonc
{
  "transport": "acp",       // "cli"（默认） | "acp"
  "cli": "claude",          // 用哪个 adapter 家族：claude | codex
  "acp_command": null       // 可选：单 agent 覆盖 §5.1 的全局路径
}
```

| 字段 | 取值 | 说明 |
|---|---|---|
| `transport` | `"cli"` \| `"acp"` | 默认 `"cli"`。**只有显式写 `"acp"` 才走 ACP**，不会因为装了 adapter 就自动切 |
| `cli` | `"claude"` \| `"codex"` | 决定读 `ARENA_ACP_CLAUDE` 还是 `ARENA_ACP_CODEX` |
| `acp_command` | 路径 \| `null` | 单 agent 覆盖，优先级高于环境变量；一般是「换个版本试试」时用 |

> **字段名口径**：以 `transport` / `acp_command` / `ARENA_ACP_*` 为准（`spec-acp-transport`，
> 在 `feature/acp-transport` 分支，尚未合入 develop）。**若最终合并的代码改了字段名，以后端代码为准**，
> 并回来改这张表——文档不许先于代码自创字段。

### 5.3 两条路径的差别

| | `transport: "cli"`（默认） | `transport: "acp"` |
|---|---|---|
| 接入方式 | `claude -p --output-format stream-json` + 解析 stdout | 起 adapter 子进程 + JSON-RPC |
| 思考 / 工具调用 | 靠解析 stdout 猜 | 协议里有一等公民（`thinking` / `tool_call` / `tool_result`） |
| 中断 | 杀进程 | `session/cancel`（优雅） |
| 依赖 | 只要本机 CLI | 本机 CLI **+** adapter |
| 适用 | 开箱即用 | 想要结构化事件、想接别的 agent |

## 6. 权限：`session/request_permission`

ACP 里 agent 要执行「有副作用」的动作（写文件、跑命令、调 MCP 工具）时会发
`session/request_permission`，**等 client 回答**才继续。平台的答法由**预设策略**决定：

| 场景 | 平台回答 | 为什么 |
|---|---|---|
| 该工具在禁用名单里（`CHAT_DISALLOWED_TOOLS`，如 `Bash` / `Write` / `Edit`） | `deny`（拒绝，并说明原因） | 聊天场景不给执行权；拒绝要带原因，agent 才知道该换路子 |
| 其余请求 | `allow_once`（只这次允许） | 不 `allow_always`：一次授权不等于永久授权，免得后面静默拿到更大权限 |

两条硬口径：

1. **默认拒绝、显式放行**：策略表里查不到的一律按禁用处理，不做「没配就放行」。
2. **权限请求不落成「用户点一下就行」的弹窗**：竞技场里没有人在旁边守着，
   策略是**配置时定好**的（`docs/risk-control.md` 的闸门思路一致），运行期不阻塞等人工。

## 7. 协议速查（平台用到的部分）

| 方向 | 方法 / 通知 | 平台怎么用 |
|---|---|---|
| client → agent | `initialize` | 握手，交换协议版本与能力；**版本不匹配直接失败并给排障文案**（§8.2） |
| client → agent | `session/new` | 开会话。**只收 `cwd`（绝对路径）+ `mcpServers`**，没有 `model` 参数 |
| client → agent | `session/prompt` | 发一轮用户输入（一轮 = 一个 turn） |
| client → agent | `session/cancel` | 中断当前轮（对应前端的「中断」按钮） |
| agent → client | `session/update` | 流式通知：正文 / 思考 / 工具调用 / 用量……见下表 |
| agent → client | `session/request_permission` | 权限询问，按 §6 答 |
| agent → client | `usage_update` | 上下文用量（只有 used/size 与 cost；分项在 `_meta.quota.token_count`，属扩展字段，**要 pin adapter 版本**） |

`session/update` → 平台 turn 事件的映射（前端 `frontend/src/lib/turn-events.ts` 消费的就是这些 `kind`）：

| ACP 通知 | 平台 `kind` | 前端表现 |
|---|---|---|
| agent message chunk | `text`（旧 `delta`） | 正文追加 |
| agent thought chunk | `thinking`（`mode=delta` / `snapshot`） | 折叠一行「思考中… / 思考（N 字）」，点开看全文 |
| `tool_call` | `tool_call` | 建卡：工具名 + 参数摘要 |
| `tool_call_update`（结果） | `tool_result` | 回填同一张卡（按 `call_id` 配对），未到显示「运行中」 |
| `usage_update` | `usage` | 小字：输入/输出 token（有额度再显示上下文） |
| 轮结束 | `done` / `error` | 终态；`error` 带 `code` / `retryable` |

> 认不出的 `kind` 前端不白屏，折成一行原始摘要可展开（协议演进时的兜底，不靠「一定认识」）。

## 8. 排障

### 8.1 找不到 adapter

现象：`transport: "acp"` 的 agent 一启动就失败，错误里含 `ENOENT` / `not found` / `spawn ... ENOENT`。

```bash
# 1. 名字在不在 PATH 里（两个都试）
where claude-agent-acp
where codex-acp

# 2. 装了但 PATH 里没有 → 直接跑绝对路径确认能起来
C:\Users\me\AppData\Roaming\npm\claude-agent-acp.cmd --help
```

修法：`npm i -g` 重装；或把 `ARENA_ACP_CLAUDE` / `ARENA_ACP_CODEX` 配成绝对路径（§5.1）；
或在该 agent 的 `acp_command` 里单独覆盖。

### 8.2 版本不匹配

现象：握手阶段就失败，或者 `session/new` 之后没有任何 `session/update`。

```bash
claude-agent-acp --help    # 看版本
codex-acp --help
claude --version            # 底层 CLI 版本
codex --version
```

- `claude-agent-acp` 与 `claude` CLI 强耦合：CLI 太新/太旧都可能握不上手，**按 adapter 声明的兼容范围对齐**。
- `codex-acp` 需要较新的 `codex`（app-server 协议），老版本 CLI 会直接报协议错误。
- 平台侧**不猜**：握手失败就报「adapter 版本不匹配」+ 两边版本号，不静默降级成 cli（静默降级会让用户以为 ACP 生效了）。

### 8.3 登录态

ACP 不接管登录，登录失败的表现是「能握手、能开会话，但第一轮就报认证错误」。

```bash
# claude：凭证在 ~/.claude（adapter 与 CLI 共用）
claude            # 交互跑一次，能正常对话即登录好了
claude setup-token  # 需要 token 方式时

# codex：凭证在 ~/.codex
codex login       # 按提示用账号或 API key
codex             # 交互跑一次确认
```

排查顺序：**先在本机 CLI 里跑通，再回来接平台**。CLI 跑不通，adapter 一定跑不通。

### 8.4 卡在「运行中」不动

- 工具卡长时间「运行中」：多半是 `tool_call_update` 没来——先看 listener 日志里有没有对应的
  `session/update`；没有就是 adapter 侧没发（版本问题，回 §8.2）。
- 整轮没输出：listener 有「CLI 无输出超时」的兜底，会落 `error`（`timed_out=true`），
  前端显示「超时已中止」。这不是 ACP 特有的，见 `docs/agent-listener.md`。

## 9. 责任边界：adapter 升级归用户

**平台只管协议，不管 adapter 的发版、升级、回滚。**

- 平台保证：ACP 的**协议版本范围**、事件映射、权限策略、错误文案。
- 用户负责：装哪个 adapter、升到哪个版本、CLI 与 adapter 的兼容、登录态。
- 升级建议：adapter 小版本升级（`0.110.x` → `0.110.y`）一般可以直接升；
  **跨 minor 先看它的 CHANGELOG**——`usage_update` 的 `_meta.quota` 这类扩展字段随时可能变，
  变了前端用量那行会退化成「未测量」，不会崩，但也别当成 bug 报给平台。

## 10. 相关文档

| 文档 | 关系 |
|---|---|
| [agent-listener](agent-listener.md) | listener 进程本身：常驻、串行、权限分级 |
| [agent-wake-flow](agent-wake-flow.md) | 事件 → 唤醒 → 跑一轮 → 收尾的完整链路 |
| [agent-bridge](agent-bridge.md) | 桥接层容错契约（at-least-once / 幂等 / 死信） |
| [agent-chat-latency](agent-chat-latency.md) | 一轮对话的时延拆解与度量 |
| [event-catalog](event-catalog.md) | turn 事件的类型与 payload 口径 |
| [glossary](glossary.md) | 术语：`transport` / `turn` / `adapter` |
