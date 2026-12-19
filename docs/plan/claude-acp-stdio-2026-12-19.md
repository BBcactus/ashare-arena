---
title: Claude ACP stdio 传输调研与迁移结论（2026-12-19）
aliases: [Claude ACP stdio, Claude ACP transport]
status: draft
updated: 2026-12-19
tags: [doc/plan, domain/agent, domain/listener]
code_anchor: [backend/app/agent/listener/transport.py, backend/app/agent/listener/acp/detect.py, backend/app/agent/listener/acp/transport.py, backend/app/agent/listener/acp/native_runtime.py, backend/app/agent/listener/acp_probe.py, backend/app/agent/listener/installer.py, backend/app/agent/listener/acp/session_reuse.py]
---

# Claude ACP stdio 传输调研与迁移结论（2026-12-19）

## 0. 结论

- **仓库已经实现 Claude 的 ACP stdio 传输**：`AcpTransport`（`transport=acp` 每轮）与
  `native_runtime`（`transport=native` 常驻）都通过 ACP JSON-RPC stdio 调用官方 ACP
  适配器 `claude-agent-acp`，Claude 与 Codex 共用同一条通用 ACP 传输，不需要再新增一个
  平行的「Claude 专用 transport」。本片不重复造实现，只补调研结论与迁移口径。
- **`transport=cli & cli=claude` 不是 Claude 只有 CLI 的证明**：默认 `transport=auto` 在
  探测不到 `claude-agent-acp` 时会降级 CLI 并记录原因；显式 `transport=cli`、安装时的
  `--no-acp`/`acp_policy=off`、或 `ARENA_AGENT_TRANSPORT=cli` 也会得到 `cli`。alpha 实际
  属于哪一条路径需要看它自己的配置/安装记录，不能从代码猜；任务限制也禁止本片读取 alpha
  的配置、密钥、服务或数据库。
- **ACP stdio 是适配器控制面，不等于脱离 Claude Code runtime**：`claude-agent-acp`
  是 ACP 项目维护的适配器，内部用 Anthropic 官方 Claude Agent SDK，并需要/捆绑
  Claude CLI（`claude`/`claude.exe`）。ACP 走 stdio 不会自动切到 API Key，也不会替代
  Claude CLI 的登录态或订阅限制。
- **迁移要求现有代码已满足**：无裸 CLI 文本解析、Arena 保留自己的会话历史、CLI 与 ACP
  会话映射分键（旧 CLI session 不当成可 resume）、认证/错误 fail-closed、`prompt_started`
  之后不降级或不静默重发。当前不改共享的 listener/transport/prompt 文件，避免与 #543
  的写集重叠。

## 1. 现有实现与文件证据

| 位置 | 已存在的事实 |
|---|---|
| `backend/app/agent/listener/transport.py:255`、`:368`、`:470` | `CliTransport`、`AcpTransport`、`FailedTransport` 统一实现 `AgentTransport` 边界；daemon 只消费事件，不解析 CLI 文本 |
| `backend/app/agent/listener/transport.py:531-605` | `select_transport`：`cli` 不探测；`auto` 有 adapter 走 ACP、没有则 CLI 并写 `fallback_reason`；显式 `acp`/`native` 或 DSH 缺失写 `FailedTransport`，不静默改道 |
| `backend/app/agent/listener/transport.py:510-529` | `fallback_after_failure` 只在 `auto` + 当前 ACP + `not prompt_started` + `error_code in ("crash","protocol")` 时降级；`ACP_FALLBACK_ERROR_CODES` 不含 `auth` |
| `backend/app/agent/listener/acp/detect.py:42-58`、`:71-96`、`:98-193` | `ACP_CLI_NAMES={"claude":"claude-agent-acp","codex":"codex-acp","dsh":"dsh"}`；探测顺序为配置 `acp_command` → `ARENA_ACP_CLAUDE` → PATH → `~/.arena-runs/acp`；显式配置坏路径不落到下一个来源 |
| `backend/app/agent/listener/acp_probe.py:60-65` | 平台验证并写进安装文档的 Claude 版本是 `@agentclientprotocol/claude-agent-acp@0.110.1`，注释明确「只给验证过的那一版，不锁死」；Codex 为 `@agentclientprotocol/codex-acp@2.11.0` |
| `backend/app/agent/listener/acp/transport.py:1660-1690`、`native_runtime.py:469-510` | 握手 `initialize` 声明 `protocolVersion:1`、`clientCapabilities.fs` 读写均 false、`terminal:false`；`authMethods` 只是能力广告，不作认证判据（item 547 修正，原「非空即报错」误杀 codex-acp 已登录会话）；真正的 `authRequired`（-32000）按 `auth` fail-closed，不调用 CLI 登录、不读私有凭证 |
| `backend/app/agent/listener/acp/session_reuse.py:67`、`:117-134` | ACP 会话键前缀 `acp:`，CLI 会话键是裸 `cli`/房间线；两套映射隔离，切到 ACP 不会拿旧 CLI session 当 ACP session id |
| `backend/app/agent/listener/acp/native_runtime.py`、`acp/session_protocol.py`、`acp/session_reuse.py` | 只用 initialize 广告的 `sessionCapabilities` 决定 `list`/`resume`/`load`；不可用时不发方法；仅 adapter 明确证明会话不存在才清映射重新建会话 |
| `backend/app/agent/listener/installer.py:130-135`、`:426-444` | `transport_setting`：`acp_policy=require→"acp"`、`off→"cli"`、`auto→""`；`resolve_transport` 探测 adapter，显式 require/DSH 缺失阻断 |
| `backend/app/agent/listener/daemon.py:1592-1606`、`:2399-2415` | 传输选择全交给 `select_transport`；`auto` 下 adapter 装了却跑不起来的崩溃才可能降级 CLI，显式 ACP 不降级 |
| `docs/agent-listener.md` §13.8（约 `:690-720`） | 已有 transport 选择、会话键、失败口径、认证不降级与 DSH ACP-only 说明；Claude 安装命令仍指 0.110.1 |
| `docs/provider-session-capability-matrix.md` | 记录 DSH/QwenPaw/Qoder 的能力矩阵与「能力只从 initialize 握手读取」原则；Claude/Codex 走通用 ACP adapter 路径 |

现有测试（全部为 fake CLI/fake ACP，不触真实 Claude/服务/DB）：

- `backend/tests/test_acp_transport.py`：initialize/auth、ACP 每轮传输、错误分类、无认证降级。
- `backend/tests/test_acp_native_runtime.py`：fake ACP 常驻 runtime 握手、权限、session
  list/resume/load、崩溃清理。
- `backend/tests/test_transport_conformance.py`：CLI/ACP 共享事件契约与 `select_transport`。
- `backend/tests/test_acp_probe.py`、`test_listener_installer.py`、`test_install_docs.py`：
  adapter 探测、安装策略/版本号与文档同步。

## 2. 官方组件与版本（2026-12-19 查询 npm registry）

| 包 | 查询结果 | 说明 |
|---|---|---|
| `@agentclientprotocol/claude-agent-acp` | 最新 `0.118.1`（`2026-12-16T14:29:32.970Z` 修改；另有 preview `0.118.1-preview.4`）；仓库 `agentclientprotocol/claude-agent-acp`；Apache-2.0；依赖 `@agentclientprotocol/sdk 2.15.0`、`@anthropic-ai/claude-agent-sdk 0.3.347`、`zod 4.6.7`、`diff 9.0.0` | ACP 项目维护的 Claude 适配器；本仓库当前验证/安装 pin 仍是 `0.110.1` |
| `@anthropic-ai/claude-agent-sdk` | 最新 `0.3.353`（`2026-12-18T20:39:53.371Z` 修改）；仓库 `anthropics/claude-agent-sdk-typescript`；许可为自定义 README 条款 | 适配器运行时依赖；SDK 自带/调用 Claude Code binary |
| `@agentclientprotocol/codex-acp` | 仓库 pin `2.11.0` | 本次未改 Codex |

官方适配器 `0.118.1` 源码包（npm tarball）核查要点：

- `dist/v1/acp-agent.js`：`initialize` 返回 `protocolVersion:1`，支持
  `sessionCapabilities`（list/resume/load/fork/close/delete/status/title/options/systemPrompt
  等按能力广告）、`authMethods`、`agentCapabilities.auth.{logout,status}`、图片与
  embeddedContext prompt、MCP http/sse/acp。
- `dist/serve.js`：`CLAUDE_AGENT_ACP_PROTOCOL=auto|v1|v2`，默认 `auto` 按客户端协商；
  本端只发 `protocolVersion:1`，落到稳定 v1，不会自动启用 v2 preview。
- `dist/claude-cli.js`：`claudeCliPath()` 顺序为 `CLAUDE_CODE_EXECUTABLE` → 与
  `claude-agent-acp` 同目录的 bundled CLI → SDK 平台包；缺失时明确报
  「The Claude CLI is missing…」。README 说明 `CLAUDE_CODE_EXECUTABLE` 指向已有 CLI 时需
  Claude Code ≥ `2.1.327`（更旧版本在经 stdin 传 MCP/settings 时失败）；Windows 应指向原生
  `claude.exe` 或 npm shim 实际可执行文件。
- `dist/auth-methods.js`：只有客户端声明 `clientCapabilities.auth.terminal:true` 或
  `_meta["terminal-auth"]` 时才广告 `terminal` 登录方式（`claude-ai-login` / `console-login`
  等）；`--hide-claude-auth` 会隐藏 claude.ai 订阅登录并对 Free/Pro/Max/Team 回
  `authRequired`（Enterprise 例外）。本端声明 `terminal:false` 且不配置 gateway 能力，
  官方适配器对默认握手返回空 `authMethods`，即不向本端广告终端登录。
- `dist/auth-methods.js` 的登录命令是 `--cli auth login …`（`dist/index.js` 的 `--cli`
  分支启动 `claudeCliPath()` 并继承 stdio）；**平台不调用它**，不读取/保存任何 Claude 凭证。
- ACP v1 协议认证文档（`agentclientprotocol.com/protocol/v1/initialization.md`）明确：
  `authMethods` 是 Agent 广告的可用登录方式，客户端没声明 terminal 能力时不得到 terminal
  方式；认证失败以 `authRequired` 等错误体现。此前平台把「非空 `authMethods`」直接当认证
  失败，比协议更严格；2026-12-19 item 547 起已收紧到协议语义：广告不阻断，只有 adapter
  明确 `authRequired`（-32000）才按 `auth` fail-closed（`codex-acp@2.11.0` 无条件广告
  `getCodexAuthMethods()`，旧写法把 awu-beta 已登录的会话整轮拦下）。

## 3. 问题核对：协议支持 / adapter / stdio / runtime

1. **Claude Code CLI 原生协议 vs 第三方 ACP adapter**：Claude Code CLI 本身没有可替代
   ACP 的原生 stdio ACP 服务端；本仓库走的是 ACP 项目维护的 `claude-agent-acp` 适配器，
   它基于 Anthropic 官方 `@anthropic-ai/claude-agent-sdk`。因此是「官方 Agent SDK +
   ACP 适配层」，不是「Claude Code 原生 ACP」，也不是本仓库自写的 Claude 解析器。
2. **ACP stdio vs 底层 runtime**：ACP 消息走适配器 stdio（JSON-RPC）；适配器内部仍要
   启动自己的 bundled Claude CLI（或 `CLAUDE_CODE_EXECUTABLE` 指向的 Claude Code）来完成
   模型回合与工具调用。ACP 省掉的是平台与 CLI 之间的私有文本协议，不是 Claude Code
   进程/登录依赖。适配器 README 也说明它对 Claude CLI 版本有下限要求。
3. **QwenPaw runner vs AgentScope 内建**：QwenPaw 的 `qwenpaw acp` 是产品层的 ACP
   runner/委托能力（产品自带客户端/服务端胶水），不是 AgentScope core/runtime 的通用
   内建 ACP 传输。不能把 QwenPaw 的产品能力当成「AgentScope 框架原生支持」来复用到本
   仓库；本仓库的做法是独立 `AcpTransport` + 适配器探测。
4. **auth / subscription**：本端不配置订阅凭据、不执行终端登录；使用用户已经通过官方
   途径配置好的 Claude 登录态由适配器/Claude Code 自己处理。官方 SDK 文档提示第三方应用
   使用 claude.ai 登录态/速率额度可能需要授权，平台不能把订阅登录当成稳定的程序化认证
   方案；受支持认证失败时 fail-closed，不降级 CLI、不重试静默发送。
5. **session / model / tool capabilities**：
   - session：能力只从 `initialize` 的 `agentCapabilities`/`sessionCapabilities` 读取；
     `session/load`/`resume` 只在被广告时使用；adapter 明确 `session not found` 才丢映射；
     Arena 自己的聊天历史保存在平台数据库，不依赖 adapter 的 history replay。
   - model：模型选择属于引擎/adapter 自身配置，不与 transport 混为一个字段；ACP 协议层
     不提供跨引擎的统一模型切换 UI。
   - tool/permission：工具调用通过 ACP `session/update`（tool_call/tool_call_update）和
     permission 请求回传；本端不声明 fs/terminal 能力，adapter 调到时回不支持；Arena MCP
     工具通过 `mcpServers` 随会话建立注入，工具结果仍回到 Arena 的事件/审计链路。

## 4. `transport=cli, cli=claude` 的来源与迁移判定

代码能解释、但不能在禁令下读取真实环境确认的路径只有三条：

1. **显式配置**：listener `--transport cli`/配置 `transport=cli`、安装器 `--no-acp` 或
   `acp_policy=off` → `ARENA_AGENT_TRANSPORT=cli`（`installer.py:130-135`、`:521-526`），
   `select_transport` 直接选 CLI，完全不探测。
2. **默认 `auto` 但 adapter 不可用**：`select_transport` 调 `detect_adapter("claude")`，
   探测顺序为 `--acp-command`/配置 → `ARENA_ACP_CLAUDE` → PATH 的 `claude-agent-acp` →
   `~/.arena-runs/acp/`；找不到、配置路径不存在或不可执行，都会写 `fallback_reason`
   并落 CLI。
3. **DSH 之外没有第四种**：`transport=acp` 缺失 adapter 是 fail-closed 错误，不会落 CLI。

因此 alpha 的 `transport=cli, cli=claude` 不是「平台没有 Claude ACP 支持」，而是上述配置/
探测结果之一。迁移到 ACP 的实操是：安装/配置可信的 `claude-agent-acp`（或有意识地把
`acp_command` 指向它），把该 agent 的 transport 设为 `acp`（要常驻则 `native`；普通
CLI agent 也可先用 `acp`），然后重启 listener。**不要用 `auto` 证明迁移完成**：adapter
缺失时 `auto` 会回到 CLI，显示仍是 `cli`。`require`/显式 `acp`/`native` 才保证配置缺失
时直接报错而不是悄悄跑 CLI。

会话与历史迁移口径：

- Arena 平台自己的聊天消息/审计历史不因换传输清空，也不依赖 Claude 会话保存。
- 旧 `cli` 键下保存的 Claude CLI session id 与新 `acp:<cli>` 键隔离，**不能假定 ACP
  adapter 能 resume 旧 CLI session**；首次 ACP 回合会走 `session/new` 建新 Agent 会话，
  不读取旧 CLI 映射。
- 切到 ACP 前应在产品内提示：平台聊天记录保留，但旧 Claude CLI 会话的模型上下文不会
  自动带入新的 ACP 会话；需要模型上下文延续时，由用户在 ACP 侧从新会话继续，或使用
  Arena 自己的上下文规则重建输入，不伪造 `session/load`。
- 错误路径：认证失败不降级；`session/prompt` 已发出后的失败不降级、不静默重发；
  只有 `auto` 且 ACP 还没发 prompt 的 `crash`/`protocol` 才按旧规则降级到 CLI。切换到
  `acp`/`native` 后，错误按失败事件呈现，供用户修复登录/适配器版本。

## 5. 本片决定与后续

- **不新增独立 Claude transport 模块、不复制 `AcpTransport`**：通用 ACP 传输已是正确抽象，
  再包一层只会产生两套握手/会话/认证口径。本片以文档固化证据与迁移口径，代码与测试不改。
- **不把安装 pin 从 `0.110.1` 直接升到 `0.118.1`**：`0.118.1` 已从 npm 源码包核对能力，
  但本任务禁止真实 Claude/服务/凭证验证；升级 pin 需要真实适配器兼容性验证与安装文档/
  测试同步，留给后续专门校验片。文档只记录「最新已知版本」与现有验证 pin 的区别。
- **认证判定已收紧到协议语义（item 547 落地）**：不再把「`authMethods` 非空」当认证失败
  （协议上它只是广告可用方式）；`acp/transport.py` 新增 `is_auth_required_error()`（按
  `classify_error` 文本归类为 `auth` 的 `_AcpRpcError` 判定，如 `authRequired` 的
  `Authentication required`；**不单凭 `-32000`**，该码是通用 server error，DSH 等用它表示
  普通失败）；`session/new` 遇 auth 不再为 `systemPrompt` 换参数重试；`session/list`、
  `load|resume` 遇 auth 归 `AcpResumeError("auth", ...)`；`native_runtime.py` 同步。真正
  认证失败以 `authRequired` 等错误体现并继续 fail-closed（不降级 CLI、不读 CLI 凭据、不计作
  已执行）。fake ACP 测试见 `test_acp_transport.py` 与 `test_acp_native_runtime.py`。
  Admin 登录流程呈现仍属后续，不在本片。
- **展示字段**：PromptRun 目前只记录 `transport`（`cli`/`acp`）与 `cli`，没有独立的
  `runner`/provider/model 字段；若要显示「transport=ACP、runner=claude-agent-acp、
  provider/model 分开」，需改 `prompt_snapshot.py`、Admin API/前端等共享文件（#543 已
  占用），本片不触碰，也不含 DSH 模型切换 UI。
- **后续验证门**：默认 `auto` 降级仍应明确记录原因；文档/安装文档中的 Claude 版本号由
  `test_acp_probe.py`、`test_install_docs.py`、`test_listener_installer.py` 三者锁定，
  升版本必须三处同改并通过对应 fake 测试与 docs gate。
