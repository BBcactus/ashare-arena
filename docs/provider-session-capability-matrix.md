---
title: Coding Agent 会话与 ACP 能力矩阵（官方资料核实）
aliases: [Provider capability matrix, provider-session-capability-matrix, Provider 能力矩阵]
status: living
updated: 2026-12-20
tags: [domain/agent, dialect/acp, doc/matrix, provider]
code_anchor: [backend/app/agent/listener/acp/session_protocol.py]
---

# Coding Agent 会话与 ACP 能力矩阵（官方资料核实）

> 目的：把「启动 transport」「ACP session lifecycle」「Arena 历史存储/回放」「模型上下文续接」
> 分开判断。以下只记录在 2026-12-19 核对到的**官方一手资料**；未核实的一律写 `unknown`，
> 不从产品名、CLI 名或第三方 adapter 推断。`supported` 表示官方文档/源码明确提供该能力
> （可能是 CLI/桌面/ACP 形态之一，**不代表 Arena 已接入**）。

## 判定规则

- `supported`：官方文档或官方源码明确声明/实现，并给出依据链接。
- `unsupported`：官方资料明确说缺该能力（例如明确「无内置权限系统」）。
- `unknown`：所核对版本/官方页面未声明，或证据只覆盖另一形态；设计 adapter 前必须用官方
  版本与 fake peer 复核。
- **本 item 不实现未来 provider adapter**；它们只用于验证 Arena 分层与协议端口是否可扩展。

## 结构化矩阵

| Provider（官方核实版本/源） | 官方 ACP 现状 | MCP | permission | stream | cancel | storage | context（跨轮续接） | usage |
|---|---|---|---|---|---|---|---|---|
| **DeepSeek Harness / DSH** `@deepseek-ai/dsh-acp@0.3.0-rc.4`（仓库 `deepseek-ai/deepseek-harness` `packages/acp/acp`，`@agentclientprotocol/sdk@1.4.0`） | **supported**：`dsh --profile acp` stdio；`initialize` 声明 `sessionCapabilities:{close:{},list:{},resume:{}}`；无 `loadSession` | **supported**（stdio/HTTP MCP；`initialize.agentCapabilities.mcpCapabilities.http:true`） | **supported**（`session/request_permission` 一次性 allow/reject；`configOptions` + `session/set_config_option`；`model` 为分组 select，`currentValue = JSON.stringify([provider,model])`，写后返回完整 `configOptions`，下一次模型步生效） | **supported**（`session/update` 提交后的消息/思考/工具生命周期/配置/上下文用量，按会话串行） | **supported**（`session/cancel` / `$/cancel_request`；`session/close` 先静默取消、排空、flush） | **supported**（JSONL 持久化，显式 store root；跨进程 `session/list`/`session/resume`/`session/close`，`session/close` 后仍保留以供 list/resume） | **supported**（`session/resume` 恢复持久日志且**不回放旧通知**；prompt 绑定路线；`session/prompt` 失败时输入可能仍在 inbox，客户端不得静默重发/回放） | **supported**（`session/update usage_update`；README 明确 committed context usage；官方 adapter 只报上下文 `used/size`，逐轮 input/output/cache 分项需读 DSH 本地会话日志 `session.v4.jsonl[.zstd]`，Arena Listener 2.2.14 已适配） |
| **ZCode**（`zai-org/ZCode` `main` `82a618d4`，CLI 文档 `apps/zcode-cli/docs/usage`） | **unknown/未见官方 ACP**：官方文档只有 CLI；官方源码树未检到 `acp` 路径（不据此宣称永久不支持） | **supported**（`mcp.servers`；stdio/HTTP 类型，`features.mcp`） | **supported**（`--mode plan/edit/build/yolo/guarded`；审批客户端与 Hook 规则） | **supported**（`--output-format stream-json` 事件流） | **unknown**（没有文档化的运行时 cancel API；文档只说明超时要清理整个进程树） | **supported**（SQLite 默认 `~/.zcode/cli/db/db.sqlite`，可用配置/环境变量重定向；数据目录隔离） | **supported（CLI）**（显式 `--resume <sessionId> --cwd` 加载历史；保持同数据目录与 cwd；不要依赖 `--continue` 的最近会话） | **supported（单次输出）**（JSON `usage` 为本次输出统计，不同 provider 字段可能缺失；不能外推整段会话/账单） |
| **Pi**（`earendil-works/pi` `main` `fc8e8f05`；`packages/coding-agent/docs`） | **unknown/未见官方 ACP**：官方仓库文档列 CLI/RPC/JSON/SDK，未列 ACP server 或 ACP 文档 | **supported**（MCP stdio / streamable HTTP；`pi mcp`、`~/.pi/agent/mcp.json`、`.pi/mcp.json`） | **unsupported**（README 明确无内置文件系统/进程/网络/凭据权限系统，以启动用户 OS 权限运行；project trust 不是逐工具审批） | **supported**（RPC JSONL 事件：`message_update` delta、工具/队列/压缩/重试事件） | **supported**（RPC `abort` 中止当前操作等会话空闲；`abort_retry`；提供 `clear_queue`） | **supported**（会话自动保存为 JSONL，`--session-dir`；记录 cwd；session picker/命名/分支/压缩） | **supported**（`--resume` / `--session` / `--continue`，`/resume` 选择器，`/fork` 分支，自动/手动 compaction；cwd 记录在会话中） | **supported**（`message_update`/`agent_settled` 含 provider 上报 usage；流式期间可能为 0，缺失不等于真实 0） |
| **QwenPaw**（`agentscope-ai/QwenPaw` `main` `b00e36b0`；官方文档 `qwenpaw.agentscope.io/docs/acp-integration`） | **supported**：`qwenpaw acp --agent ... --workspace ...` stdio JSON-RPC；声明 `load_session:true` + `session_capabilities:{close,list,resume}` | **supported**（README/文档 MCP clients、内置工具与 MCP 集成） | **supported**（Tool Guard 与 ACP 配置 `mode`：default / bypassPermissions；官方另列权限提示） | **supported**（`session_update`：`agent_message_chunk` / `agent_thought_chunk` / `tool_call` / `tool_call_update`） | **supported**（官方 Supported ACP Methods 列 `cancel`） | **supported（官方 ACP 声明）**（`new_session`/`load_session`/`resume_session`/`list_sessions`/`close_session`；实际 store root 与跨进程隔离需按版本复核） | **supported**（`load_session`/`resume_session`；文档提醒 loaded/resumed sessions 不会被 `--agent-mode` 重新加前缀；`--agent-mode` 不持久 mode 状态） | **unknown**（所核对的 ACP 官方页未声明 usage 字段/更新） |
| **Qoder CLI**（官方文档 `docs.qoder.com/cli/acp`、`/cli/cli-reference`、`/cli/permissions`、`/cli/mcp-servers`，2026-12-19 读取） | **supported**：`qoder --acp` 以 stdio ACP server 启动；官方给 Zed `agent_servers` 配置（`command:qoder,args:["--acp"]`） | **supported**（官方 ACP 页列 MCP Server：同 CLI 的 stdio/SSE/Streamable HTTP；`qoder mcp`、`--mcp-config`） | **supported**（同 CLI 权限配置；`--permission-mode default/plan/auto/bypass_permissions/accept_edits/dont_ask`，ACP 页描述 Default/Bypass permissions） | **unknown**（ACP 页未逐项声明 stream/update 方法；只列能力表与工具行） | **unknown**（ACP 页 Supported methods 未列 cancel；仅列 ACP 通用能力表，需官方协议实测） | **unknown（ACP 持久化/根目录）**（CLI 有 `/resume` 历史与 session 管理，但 ACP 页未声明 list/resume 与跨进程存储） | **supported（CLI/ACP 页声明）**（ACP 页列 Context Compression 与 CLI 相同；会话 `load/resume` 方法未在该页列出） | **unknown**（ACP 页未声明 usage 更新字段） |
| **WorkBuddy（含 Coding Mode / 用户所称 WorkBuddy Code）**（官方 `www.workbuddy.ai/llms.txt` 与官方文档；`CodeBuddy` 是其同团队独立编程产品） | **unknown**：所查官方 llms/功能索引未列 ACP 或 `--acp`；列为桌面+Web 产品，不能把 CodeBuddy CLI 当成 WorkBuddy 的 ACP 证据 | **supported**（官方 llms：Skills + MCP servers 扩展） | **supported**（Default Permissions / Full Access 两档，工作区边界内提示高风险操作） | **unknown**（官方 llms 未声明事件/流式协议） | **unknown**（官方 llms 未声明任务取消协议；仅有任务管理/计费文档链接） | **unknown**（文档描述每个 task 独立 workspace；未声明可移植持久会话协议/根目录） | **supported（产品记忆/上下文）**（官方 llms：记住偏好与相关对话上下文供未来会话；不等于可验证的 ACP session resume） | **unknown**（文档有 credits/usage 计费页，但未声明运行 usage 事件协议） |

## 官方一手来源（核对日期 2026-12-19）

- **DSH**：本机安装包 `@deepseek-ai/dsh-acp@0.3.0-rc.4`（`package.json` 仓库 `git+https://github.com/deepseek-ai/deepseek-harness.git`，目录 `packages/acp/acp`，MIT，依赖 `@deepseek-ai/...@0.3.0-rc.4`、`@agentclientprotocol/sdk@1.4.0`）；包内 `README.md`（Protocol contract、Use this package、Known Limitations）与 `src/index.ts`（`initialize`/`session/list`/`session/resume`/`close`/`cancel` 接线）、`src/updates.ts`（`tool_call`/`tool_call_update`/`usage_update`）、`persistence-jsonl-README.md`。只读安装包/官方仓库，不读用户 profile、登录态或 credential。
- **ZCode**：<https://github.com/zai-org/ZCode>（核对 commit `82a618d43999f50b22115cfba5d602ec2c6b9e8b`）；`apps/zcode-cli/docs/usage/05-permissions.md`、`06-sessions.md`、`07-mcp.md`、`13-automation.md`。
- **Pi**：<https://github.com/earendil-works/pi>（核对 commit `fc8e8f0546308188b6f0c390e6755a1eb7b52e32`）；`README.md`、`packages/coding-agent/docs/{sessions,mcp,rpc,rpc-commands,json,security}.md`。
- **QwenPaw**：<https://github.com/agentscope-ai/QwenPaw>（核对 commit `b00e36b07a8c96d7ec9053bf9efcf50ee7e7bde9`）与官方 <https://qwenpaw.agentscope.io/docs/acp-integration>（Supported ACP Methods、Declared Capabilities、Streaming Updates、Config Options、Configured order）。
- **Qoder CLI**：<https://docs.qoder.com/cli/acp>、<https://docs.qoder.com/cli/cli-reference>、<https://docs.qoder.com/cli/permissions>、<https://docs.qoder.com/cli/mcp-servers>、<https://docs.qoder.com/cli/commands>。
- **WorkBuddy**：<https://www.workbuddy.ai/llms.txt>（官方文档索引：Core Capabilities、Permissions and Safety、Task Modes、Feature Reference）；<https://www.codebuddy.ai> 为独立 CodeBuddy 产品，未把其 CLI 能力混算到 WorkBuddy。

## 对 Arena 分层的直接结论

1. **Platform / transport**：按 agent/provider 显式选启动器（ACP stdio、CLI JSON/stream、桌面 UI 不在本片接入范围），不把
   `dsh --profile acp` 与 `dsh -p`、`qoder --acp` 与 `qoder -p` 混作同一路径。
2. **Session lifecycle**：能力只认握手 `initialize.agentCapabilities`（`loadSession`、`sessionCapabilities.resume/list/close`
   用 Mapping 判空对象 `{}`）及官方实际支持的 RPC；DSH 走 `session/list` 精确匹配 + `session/resume`，不能假定
   `session/load` 或旧通知重放。Qoder/QwenPaw 等未来 adapter 也必须以各自版本握手与实测 fixture 决定，不共享「默认新会话」。
3. **Arena 对话历史**：独立存消息/事件/工具调用并由 UI 回放，不依赖 ACP transcript replay（DSH 明确不支持 replay）；
   续用后续轮只追加本轮 `session/update`。
4. **模型上下文续接**：映射 `(agent, provider, profile/store root, cwd, line/room)` 到持久 session id，跨 Listener 重启
   用官方 list/resume 校验精确 id；存储根/cwd/profile 变化、会话丢失、能力不支持、RPC/超时都必须明确失败并保留旧记录，
   由用户显式 `/new`/开始新会话，绝不悄悄新建或跨 agent/room/cwd 复用。
5. **DSH 自定义模型/provider 与目录（item 552）**：官方 `@deepseek-ai/dsh-acp-app` 的 `acp` 行默认
   `{provider: deepseek-official, model: deepseek-v4-flash}`，但用户网关与默认选择写在
   `$DSH_HOME/profiles/<profile>/cordis.patch.yml` 的 `llm-pi-ai.providers` / provider 插入行和
   `agent-default-model`；Listener 只读这些 patch，把本地配置无损翻译为临时 `--patch` 输入
   （系统临时目录、进程退出清理，不写 Arena 持久目录/不另存独立模型或凭据配置）追加到
   `dsh --profile acp`；凭据引用（`apiKeyEnv`）仍由 DSH 解析，失败 fail-closed、可用
   `ARENA_DSH_INHERIT_MODELS` 关闭（详见 `docs/agent-listener.md` §13.8）。目录与可切换项仍只认
   `session/new`/`session/resume` 广告的 `configOptions`（实现 `session/list`/`resume`/`close` +
   `model` 分组 select 与 `reasoning_effort`），不从本地 profile 推断目录；ACP schema 无
   `reasoningEffort` 入口，桌面推理档位不随该临时输入迁移；桌面 UI/工具/MCP 插件配置不在模型翻译范围。
6. **ACP `session/update` 通知**：`config_option_update` 用回包 `configOptions` 更新会话观测缓存（`turn_session`）；
   `current_mode_update` 只记录通知值、**不改变本轮权限模式/`availableModes` 门控**（权限仍只认握手/显式
   `session/set_mode` 路径）；`available_commands_update` 只读记录命令名/描述（不启停本地工具/skills、
   不伪造 DSH 能力）；未知通知安全忽略。目录/可选项仍只认握手/通知广告，不从本地 profile 推断；
   `model` 选择默认跟随本地（`mode=follow_local`，`selected_value=null`），owner 显式覆盖（`mode=override`）
   可清除并可失效可操作报错（fail-closed）；ACP 无 unset，清除覆盖后被写过覆盖的复用会话由执行端显式重置回新建时观测的本地默认，无可靠默认或重置失败则换新会话，详见 `docs/agent-listener.md` §13.8。
