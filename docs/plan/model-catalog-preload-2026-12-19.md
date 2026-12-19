---
title: 多 Agent 模型目录预加载与 Listener 主动上报调研（2026-12-19）
aliases: [模型目录预加载, 模型目录预检, model catalog preload]
status: draft
updated: 2026-12-19
tags: [doc/plan, domain/agent, domain/listener]
code_anchor: [backend/app/agent/domain/model_selection.py, backend/app/agent/application/model_selection.py, backend/app/agent/infrastructure/model_selection.py, backend/app/agent/api/routes.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/acp/transport.py, backend/app/agent/listener/acp/native_runtime.py, backend/app/agent/listener/transport.py, backend/app/agent/listener/acp/detect.py, frontend/src/components/chat/chat-model-picker.tsx, frontend/src/lib/agent-queries.ts]
---

# 多 Agent 模型目录预加载与 Listener 主动上报调研（2026-12-19）

> 触发：owner 2026-12-19 17:32 问「模型没有提前加载，需要等建立 ACP 才加载？listener 不能去获取上报吗，claude 的 settings.json，codex 的 config.toml，其他的你自己调研」。
> 本轮只调研 + 方案，不改生产代码/环境/凭据。

## 0. 结论

1. **现状确实是「先建 ACP 会话才拿得到目录」**：聊天页的模型目录只来自后端 `agent_model_selection` 表；表只由 listener 在一轮 ACP 执行结束后 `POST /agent/model-selection/observed` 写入；listener 那一轮又必须 `initialize` → `session/new`（或 `session/resume|load`）的响应里才带 `configOptions`。首个 ACP 轮之前（全新 agent、或从未 ACP 跑过）= `unknown`。
2. **listener 本来就负责上报，缺口只在「时机」**：不是没上报，而是只在轮次结束才上报一次。观测一旦落库是跨轮持久的，但下一轮之前不会刷新；`native` 传输复用已缓存会话状态时也不会重新向 adapter 取 `configOptions`。
3. **存在免建会话的协议入口，但只有部分 adapter 有**：
   - **Claude**（`claude-agent-acp@0.110.1`）：v1 `initialize` 广告 `sessionCapabilities.options`，支持 `session/options`（不建会话、不落盘；实现上仍会拉起一次 optionsOnly 的 Claude Code query）。
   - **Codex**（`codex-acp@2.11.0`）：v1/v2 都广告并实现 `session/options`（`config/read` + `model/list`，不开 thread；仍需拉起 Codex app-server 子进程）。**但当前 listener 的 ACP fail-closed 认证闸门会把 Codex 的 ACP 路径拒掉**（`initialize.authMethods` 非空），这条先要 owner 决策/核实。
   - **DSH**（`@deepseek-ai/dsh-acp@0.3.0-rc.4`）：只有 `session/new` / `session/resume` / `session/list` / `session/close` / `session/set_config_option`，**没有 `session/options`，也没有任何免建会话拿目录的 RPC**；`session/new` 会把空会话 `flush` 落盘，不能为了拿目录去建会话。
   - **其他 Agent**（Qoder / ZCode / Pi / WorkBuddy / QwenPaw）：仓库目前没有它们的 ACP adapter/transport 适配（只在能力矩阵/调研文档出现），不做假设。
4. **不建议把本机配置文件（`~/.claude/settings.json`、`~/.codex/config.toml`）当目录来源**：它们只给得出「用户配置的默认模型/字段」，给不出「adapter 实际可切换的模型目录」；且这两份文件含密钥类字段（`ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`experimental_bearer_token`、`base_url`），读它就得处理凭据泄露风险，还要复制一套第三方的配置解析逻辑（会随版本漂移）。目录应以 adapter 实际广告为准——这是 #543 的既有原则（「未观测/不支持/未广告值 fail-closed」「不按 CLI 名称推断」）。
5. **推荐方案（混合、以协议预检为主）**：listener 在空闲时做一次**能力门控的「模型目录预检」**——走同一套 `initialize`（同样 fail-closed 认证）→ 只在 adapter 广告 `sessionCapabilities.options` 时调 `session/options` → 用既有 `normalize_config_options` 归一 → 用既有 `POST /agent/model-selection/observed` 上报（新增来源字段区分「会话观测」与「预检观测」）。没有该能力的 adapter（DSH）保持「首轮握手后才有目录」并如实显示 `unknown`，不为拿目录建会话。本机配置解析不做（或最多未来作为明确标注「未验证的默认模型提示」的非权威补充，不进目录、不参与校验）。

## 1. 现状链路（代码事实）

### 1.1 模型目录从哪来、何时来

| 环节 | 位置 | 事实 |
|---|---|---|
| 前端模型选择器 | `frontend/src/components/chat/chat-model-picker.tsx`；`frontend/src/lib/agent-queries.ts:753-776` | `useModelSelection(agentId)` → `GET /agent/model-selection`；`useSetModelSelection` → `PUT /agent/model-selection`。打开弹层时 `refetch()` 一次。目录只读后端返回，不本地推导。 |
| 类型与状态 | `frontend/src/lib/agent-types.ts:409-415` | `ModelSelectionStatus = "supported" \| "unsupported" \| "unknown"`；`ModelSelectionResult` 含 `groups/models/selected_value/observed_current/effective/pending/selection_valid/observed_at/observed_transport/observed_cli`。 |
| 后端读 | `backend/app/agent/api/routes.py:2485-2492` → `GetModelSelection`（`application/model_selection.py`） | 只读 `agent_model_selection` 单行，不探测、不缓存外部数据。 |
| 后端设选择 | `routes.py:2495-2520` → `SetModelSelection` | 仅 owner；按最近一次观测 `require_selectable` 强校验；写 `selected_value` + owner 审计 `chat.model_selection`。 |
| 后端收观测 | `routes.py:2523-2536` → `ReportModelOptions` | listener 上报 `config_options/observed/transport/cli/at`；只覆盖观测列，不改 `selected_value`。 |
| 存储 | `backend/app/agent/infrastructure/model_selection.py` | 表 `agent_model_selection`，每 agent 一行：`selected_value/config_options/config_options_observed/observed_at/observed_transport/observed_cli`，默认 `observed_at=NULL`、`config_options=[]`。 |
| 状态推导 | `backend/app/agent/domain/model_selection.py` | `catalog_from_options` 只从已上报 `configOptions` 推导；`build_model_selection_view` 给 `unknown/unsupported/supported` 与原因文案（见 §1.3）。 |

**观测写入点**：`backend/app/agent/listener/daemon.py:2390-2403`——一轮 run 结束后，仅当 `use_acp and (config_options_observed or prompt_started or session_id)` 时调 `client.report_model_options(...)`；失败只 warning「上报模型选项观测失败」。也就是说**每次 ACP 轮次结束才写一次目录**。

### 1.2 ACP 传输侧：目录为什么必须等会话

`backend/app/agent/listener/acp/transport.py`（每轮一个 adapter 子进程，`run_acp_streaming`）：

1. `initialize`（:1644-1657，`protocolVersion=1`，`clientCapabilities={fs:{readTextFile:false,writeTextFile:false}, terminal:false}`）——**不回模型列表**；`authMethods` 非空直接 `AcpProtocolError` fail-closed（:1662-1668，不读 CLI 凭据）。
2. 有 `resume_session_id` → `session/list` + `session/resume|session/load`；否则 `session/new`（:1860 附近）——**目录从这一步的响应取**：`config_options_observed = "configOptions" in session_result`，`advertised_configs = normalize_config_options(session_result.get("configOptions"))`。
3. 若本轮有 `config_values`（daemon 每轮读 `GET /agent/model-selection` 取 `selected_value` → `{"model": ...}`，`daemon.py:1760-1765, 2312-2315, 2367`）：只允许白名单 `model/reasoning_effort` 且值必须在已广告值里 → `session/set_config_option`，用回包 `configOptions` 覆盖（无 `configOptions` 即协议错）。
4. `RunResult` 带 `config_options/config_options_observed` 回 daemon 上报。

因此对 DSH 这类没有 `session/options` 的 adapter，不建立会话就拿不到 `configOptions`。

`backend/app/agent/listener/acp/native_runtime.py`（仅 `transport=native` 显式启用）：同会话复用缓存 `session_state`（含 `configOptions/configOptionsObserved`），不再向 adapter 重取；只有新会话/恢复新会话才重取。

### 1.3 「未知 / 未观测 / 不支持」分别是什么

`model_selection.py` `build_model_selection_view`：

| 条件 | status | reason |
|---|---|---|
| `observed_at IS NULL` | `unknown` | 「尚无执行端 ACP 握手观测，无法判断模型切换能力」 |
| 已观测但 `config_options_observed=False`（响应里没有 `configOptions` 字段） | `unknown` | 「最近一次执行端握手未返回 configOptions，模型切换能力未知」 |
| 已观测、但没有 `id=="model"` 的 select 选项 | `unsupported` | 「执行端未在 configOptions 中广告 model 选项」 |
| 有 model 选项但 `values` 为空 | `unsupported` | 「执行端广告的 model 选项没有可切换模型」 |
| 以上都不满足 | `supported` | 可切换；`selected_value` 不在已广告值内则 `selected.advertised=False`、`selection_valid=False`（前端提示「当前选择已失效，请重选」） |

`normalize_config_options`（`transport.py:1162-1199`）只保留 `select/boolean`，`select` 的 `values` 排序、分组选项保留。

### 1.4 传输选择与认证闸门（影响 Codex）

- `backend/app/agent/listener/acp/detect.py:42-58`：`ACP_CLI_NAMES={claude, codex, dsh}`；`ACP_ONLY_CLIS={dsh}`。`transport.py:531-620` `select_transport`：`auto` 下探测到 adapter 就走 ACP（claude/codex 失败可 `_cli_fallback`，DSH 不降级）。
- Codex adapter 的 `initialize` 返回 `authMethods: getCodexAuthMethods(...)`（`dist/index.js:42243-42256`，恒含 `api-key`，无 `NO_BROWSER` 时还含 `chat-gpt`），非空 → 命中 `transport.py:1662-1668` 的 fail-closed（拒绝 ACP）→ 走 `fallback_after_failure` 回 CLI。**这是代码推断，未在本机真跑验证**；结论：Codex 想走 `session/options` 预检，必须先处理这条认证口径。
- Claude 在 `terminal:false` 且无 gateway capability 时 `authMethods=[]`，所以 Claude ACP 路径不被闸门挡。

## 2. 各 Agent 调研

### 2.1 Claude（`@agentclientprotocol/claude-agent-acp@0.110.1`，已适配）

| 项 | 事实（源码/本机只读） |
|---|---|
| `session/options` | 有。`dist/v1/acp-agent.js:8691` 注册 `methods.agent.session.options` → `sessionOptions(params)`（:646-658）：`sessionId==null` 时 `createSession(setup,{optionsOnly:true})`，返回 `{modes, configOptions}`；注释写明「不创建/加载/持久化会话、不写 transcript、不推 update」，但仍会启动一次 optionsOnly 的 Claude Code query（可能触发用户 SessionStart hooks），读完 options 关闭。 |
| 能力广告 | v1 `initialize` 的 `sessionCapabilities` 含 `options`（另有 close/delete/fork/list/resume/status/systemPrompt/title/additionalDirectories，`loadSession:true`）。 |
| 目录真正来源 | Claude Agent SDK / CLI 运行时模型信息（`dist/session-config-options.js:107 buildConfigOptions(...)`，model 选项带分组/元数据）；配了 gateway 时 `dist/gateway-models.js` 会去 `${baseUrl}/v1/models` 拉列表；别名/fuzzy 解析在 `dist/session-model.js:128-173`。**不是直接解析 `settings.json`**。 |
| `~/.claude/settings.json` 实况（本机只读，仅键名） | 顶层有 `env/modelSettings/permissions/hooks/...`。`env` 键含：`ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`、`ANTHROPIC_DEFAULT_{OPUS,SONNET,HAIKU,FABLE}_MODEL`、`ANTHROPIC_DEFAULT_*_MODEL_NAME`、`CLAUDE_CODE_SUBAGENT_MODEL`、`CLAUDE_CODE_AUTO_MODE_SERVER`、`DISABLE_AUTO_COMPACT`。`modelSettings` 键是模型名对象。**含凭据/自定义端点 → 任何路径都不得读取/打印/上报这些值。** |
| 静态解析能拿到什么 | 最多是「用户配置的默认模型别名」（`ANTHROPIC_MODEL` / `ANTHROPIC_DEFAULT_*_MODEL`）——不是可切换目录；别名对应的真实模型与完整目录只有 SDK 运行时知道。 |
| 需 ACP 才知道的事 | 当前生效模型（`model` 选项 `currentValue`，别名解析后）、可选模型全集与分组、reasoning effort 等连带能力。 |
| 建议 | 预检走 `initialize` + 能力门控 `session/options`；静态解析 `settings.json` 不做。上线前实测 `session/options` 是否耗 token / 触发 hooks / 耗时，再决定默认开还是开关控制。 |

### 2.2 Codex（`@agentclientprotocol/codex-acp@2.11.0`，已适配；ACP 路径当前被认证闸门拦）

| 项 | 事实 |
|---|---|
| `session/options` | 有。v1 `initialize`（`dist/index.js:53034`）与 v2（:53119）在 `isSessionConfigEnabled()` 时广告 `sessionCapabilities.options:{}`；`isSessionConfigEnabled() = !isJetBrains2026_1Client(clientInfo)`（:55467；判定 :49556-49564，仅 JetBrains 2026.1 客户端为 false）→ **我们的 listener `clientInfo={"name":"ashare-arena-listener"}` 满足启用条件**。处理函数 `sessionOptions`（:54302-54320）/`sessionOptionsV2`（:54321）；`readSessionOptions`：不建 thread，调 `config/read`（读 workspace 配置）+ `codexClient.listModels` → Codex app-server `model/list`（分页）→ `filterAvailableModels`，返回 `{modes, configOptions}`；仍要拉起 Codex app-server 子进程。 |
| `initialize` 返回 | 不含模型列表/configOptions；返回 `authMethods` 非空（见 §1.4）→ 当前 listener ACP fail-closed。 |
| `~/.codex/config.toml` 实况（本机只读，仅键名） | 顶层：`approval_policy/approvals_reviewer/sandbox_mode/notify/model_provider/model/model_reasoning_effort/disable_response_storage/model_context_window/model_auto_compact_token_limit/model_catalog_json/windows.sandbox/model_providers/desktop/marketplaces/plugins/mcp_servers/projects/agents.default_subagent_model/tui.screen_reader_detection_done/notice.model_migrations/hooks.state`；**无顶层 `profiles`**。`model_providers.custom` 子键：`base_url/experimental_bearer_token/name/requires_openai_auth/wire_api`（含凭据）。`model_catalog_json` 是相对路径 `cc-switch-model-catalog.json`，对应文件当前不存在。`~/.codex/auth.json` 不存在。 |
| 静态解析能拿到什么 | 默认模型/推理档位/自定义 provider 名——只是「配置提示」，不是目录；且要读含 token 的 TOML。目录由 Codex app-server `model/list` / `model_catalog_json` / 自定义 gateway 过滤决定（`filterAvailableModels` 依 `getGatewayListedModels()`）。 |
| 建议 | 同 Claude：走能力门控 `session/options`（需先解 §1.4 认证闸门）；静态不解析。`config/read` 的响应本身可能含 provider 配置，预检上报前必须只保留 `normalize_config_options` 白名单字段（现有函数已只保留 `id/name/description/type/category/currentValue/values/options`），不落原始响应。 |

### 2.3 DSH（`@deepseek-ai/dsh-acp@0.3.0-rc.4`，已适配，唯一 ACP-only）

| 项 | 事实 |
|---|---|
| 协议方法 | 从安装包 `app.asar` 提取的 `@deepseek-ai/dsh-acp` 源码（只读提取，未运行）：注册方法仅 `initialize / authenticate / session/new / session/list / session/resume / session/close / session/set_config_option / session/prompt / cancel`。 |
| `initialize` 能力 | `agentCapabilities.sessionCapabilities={close:{}, list:{}, resume:{}}`（src/index.ts:179-195），`authMethods:[]`；**无 `session/options`、无 `loadSession`**。 |
| 目录来源 | `src/model-control.ts`：`llm.listProviders()` → 每个 provider `llm.listModels(provider.id)` 组装按 provider 分组的 `model` select，值 `JSON.stringify([provider, model])`；effort 依赖 provider/model。只在 `session/new` 或 `session/resume` 返回时给出 `configOptions`。 |
| 副作用 | `session/new` 会对空会话 `ctx.sessions.flush(record.agent.session)` 落盘（src/index.ts 内 `session.new` 处理）→ 为拿目录建会话会凭空多一个持久会话。 |
| 是否需网络/凭据 | `llm.listProviders/listModels` 走 DSH 自身运行时与配置（`~/.dsh` 存在）；是否触网/读凭据**未验证**。 |
| 建议 | 不预检；保持「首轮握手后观测」。可选跟进：向 DSH 上游提 `session/options`（或等价只读能力）需求；前端对 DSH 的 `unknown` 状态不加「刷新」按钮。**后续 item 552**：为了解决官方 `acp` 行默认模型顶掉用户自定义 provider/默认模型的问题，Listener 已做**启动参数层的本地 profile 继承**（只读 patch 把本地配置无损翻译为临时 `--patch` 输入，系统临时目录、进程退出清理，不在 Arena 另存模型/凭据配置；不把本地配置当模型目录、也不用于 `require_selectable`）；目录来源/预检结论不变，详见 `docs/agent-listener.md` §13.8 与 §2.5。 |

### 2.4 其他 Agent（仓库现状）

- 仓库代码只对 `claude/codex/dsh` 有 ACP adapter 适配（`detect.py:42-58`、`acp_probe.py`、`listener/runner.py` presets 含 `claude/codex/qwen/dsh/workerbuddy/echo`）；`qwen`/`workerbuddy` 走 CLI runner。
- `docs/provider-session-capability-matrix.md` 里 Qoder/ZCode/Pi/WorkBuddy/QwenPaw 属矩阵调研（能力多标 `unknown`），无适配实现、无本机安装（本机 `~/.zcode ~/.pi ~/.qoder ~/.qwenpaw ~/.workbuddy` 均不存在）→ **不调研其配置文件、不做假设**，未来接入时按同样「能力门控预检」判定。

### 2.5 后续落地补充：DSH 自定义模型继承（item 552，非目录预检）

- **问题**：`@deepseek-ai/dsh-acp-app` 默认 `acp` 行写死 `{provider: deepseek-official, model: deepseek-v4-flash}`；用户自定义网关/默认模型只在桌面/无头 profile `cordis.patch.yml` 的 `llm-pi-ai.providers` / provider 插入行 / `agent-default-model` 中。`dsh --profile acp` 不会继承这些 profile，导致现存用户被切到官方付费模型。
- **已落地**：`backend/app/agent/listener/acp/dsh_config.py` 只读 `$DSH_HOME`（非空否则 `~/.dsh`）的 profile/home patch（不读凭据文件），按 `sdk < web < headless < desktop` 合并 provider 路由与默认模型，把本地配置无损翻译为最小临时 `--patch` 输入追加到 `dsh --profile acp`（系统临时目录、进程退出清理，不写 Arena 持久目录/不另设独立模型或凭据配置；active acp/home 显式配置优先；`ARENA_DSH_INHERIT_MODELS` 可关闭；解析/写入失败 fail-closed）。实现与验证见 `docs/changelog.md` item 552。
- **不变**：模型目录仍只来自 `session/new`/`session/resume` 广告的 `configOptions`；本地 profile 集成**不**作为目录来源、不参与 `require_selectable`、不新增「刷新」入口；DSH 仍无 `session/options`。ACP `AcpConfig` 无 `reasoningEffort` 字段，桌面推理档位不随临时翻译输入传递；桌面 UI/工具/MCP 插件配置不在模型翻译范围。

### 2.6 后续落地补充：模型选择跟随本地默认/清除覆盖 + ACP 通知（item #556）

- **原则**：本地 Agent 配置是唯一真相，Arena 不另设独立模型配置、不解析本地配置文件生成目录。
  `agent_model_selection.selected_value` 仅表示 owner 显式覆盖（`mode=override`），NULL（默认）=`mode=follow_local`：
  listener 不向 adapter 传 `config_values={"model": ...}`，由 adapter/本地配置决定；`config_options`/`observed_*`
  只是握手/通知/预检观测缓存。无需 DB 迁移（既有列可空）。
- **API**：`GET /agent/model-selection` 新增 `mode`（`follow_local`/`override`）与 `override_error`（`code=model_override_invalid`、
  可操作提示、`action=reselect_or_follow_local`、当前 `observed_current`）；`PUT` 保持显式覆盖；新增幂等
  `DELETE /agent/model-selection`（owner，清回 NULL、保留观测缓存，审计 `chat.model_selection.clear`；已跟随时
  `cleared:false`）。覆盖失效（目录不含已选值/未知/不支持）保持 fail-closed：daemon 调 adapter 前直接返回
  `error_code=model_override_invalid`，不重试/不降级/不自动清覆盖。
- **ACP 通知**：`AcpMapper.map_update` 解析 `config_option_update`（更新会话 `configOptions` 观测，`config_options_observed=true`）与
  `current_mode_update`（只记录通知值，不改本轮权限模式/门控）；`available_commands_update` 只读记录命令名/描述
  （不启停本地工具/skills、不伪造 DSH 能力）；未知通知忽略。native 常驻连接把通知写回该会话状态并刷新后续/轮末
  `report_model_options`；streaming 同步更新本轮 `RunResult.config_options`。通知仍记 `turn_session`，不产生虚假预检来源。
- **前端**：模型选择器展示当前 `mode`（跟随本地默认/已覆盖本地默认）、本地观测当前值与覆盖值；提供「恢复跟随本地默认」
  一键清除；失效覆盖与 `model_override_invalid` 失败行（私聊及群聊历史失败行/未物化流式失败占位，按目标 agent 清除与回显错误）
  展示可操作中文错误与重置入口，不显示「重新发送…」，不静默退化。
- **边界**：DSH 仍无 `session/options` 预检，首轮前目录 `unknown`；继承 overlay 只翻译 provider/显式默认模型，profile
  变更需 overlay/argv 变化触发 native 换进程或重启；临时 overlay 为系统临时目录、硬崩可能残留（由系统清理）。
  本节为落地追加记录；其余章节是调研时点快照，最新口径以 `docs/agent-listener.md` §13.8 为准。

## 3. 方案比较

### 3.1 候选

| 方案 | 做法 | 优点 | 缺点/风险 |
|---|---|---|---|
| A. 静态读本机配置上报 | listener 每次启动/定时读 `~/.claude/settings.json`、`~/.codex/config.toml` 白名单字段上报 | 零协议交互、最快 | 拿不到真实目录（只有默认模型别名/provider 名）；含密钥字段，泄露面大；解析逻辑随第三方版本漂移；与 adapter 实际广告值可能冲突（#543 fail-closed 会被这类「未广告值」打穿）；多环境（项目级 settings、shell env、profile）覆盖顺序难对齐 |
| B. ACP `initialize` + 能力门控 `session/options` 预检 | listener 空闲时（启动/显式刷新）用同一套 fail-closed `initialize`，有 `sessionCapabilities.options` 才调 `session/options`，归一后走既有 `/observed` 上报 | 目录与真实会话同源（同一个 adapter 运行时/adapter catalog）；不建会话、不落盘；复用现有归一/校验/展示；无 capability 自动跳过 | Claude/Codex `session/options` 是较新 RFD，版本漂移需能力门控兜底；Claude 会起一次 optionsOnly query（hooks/耗时/是否耗 token 未验证）；Codex 当前被认证闸门拦；DSH 不支持 |
| C. 后端静态 provider/模型表 | 后端维护一份 provider→模型清单，不依赖观测 | 首屏即有内容 | 与执行端真实可用模型脱节（自定义 provider/gateway/登录态/版本差异），会把「猜的目录」当事实 → 违反「不按名字推断、未观测 fail-closed」；直接否掉 |
| D. 混合：B 为主 + A 仅作非权威提示 | 以 B 上报目录；可选把配置里的默认模型作为「配置的默认（未经握手确认）」单独字段展示，不进目录、不参与 `require_selectable` | 首屏更快有提示 | 仍要读含密钥的配置（需严格白名单 + 不落库不日志）；增量价值低（B 在 listener 启动后几秒内就有结果）；建议暂不做 |

### 3.2 横向关切（针对推荐方案 B）

- **安全**：预检与正式轮次共用同一 `initialize` 失败闭锁（`authMethods` 非空即拒，不读 CLI 凭据）；不读 `settings.json`/`config.toml`；adapter 响应先经 `normalize_config_options`（仅白名单字段）再上报；日志沿用 `redact_secrets`。
- **多 Agent 隔离**：上报接口按 agent 身份鉴权（`AgentIdentityDep`），与现有 `/observed` 一致；listener 进程只处理自己 agent 的 profile。
- **用户自定义 provider**：目录由 adapter 运行时给出（Claude gateway、Codex gateway/custom provider 过滤），预检与会话同源，天然一致；不做本地解析即不需要理解自定义 provider 语义。
- **版本兼容**：只在 `initialize` 广告 `sessionCapabilities.options` 时才走；`session/options` 返回 `-32601/-32602` 或超时视为「不支持预检」，本轮不上报、不清空已有观测（不要上报 `observed:false` 覆盖掉早先有效观测）。
- **无 ACP 时降级**：`transport=cli`（或 adapter 不可用）→ 不发预检；状态维持既有语义。DSH → 仅首轮观测。
- **刷新时机**：① listener 启动收敛身份后空闲预检一次（限频）；② 用户打开模型选择器时若 `unknown`/过期可点刷新 → 后端下发刷新请求 → listener 下一拍执行预检（需限制频率，如 ≥60s 一次，且 `_busy()` 时不跑）；③ 正式轮次观测仍照旧写入（与预检按 `observed_at` 新者为准，避免旧轮次结果覆盖新预检）。
- **存储/API/前端**：`agent_model_selection` 增加 `observed_source`（`turn_session` | `preflight_session_options`）；`ModelSelectionResult` 透出 `observed_source`；前端模型选择器在 `unknown` 且存在预检能力时给「刷新」入口（不写说明书文案）；不支持预检的 agent（DSH）不给刷新。
- **审计**：用户触发刷新时写 owner 审计（如 `chat.model_selection.refresh`，append-only）；listener 自动预检只记结构化日志（info），不落审计（无用户状态变更）。
- **可测试性**：listener 侧可用假 adapter 脚本（JSON-RPC）覆盖：广告 options→调用并上报；不广告→不调用不上报；`authMethods` 非空→拒绝；超时/崩溃→不上报不告警清理；后端单测覆盖 `observed_source` 写入与 `observed_at` 新旧合并、刷新接口权限与审计、迁移测试。

## 4. 推荐落地拆分与最小第一步

**推荐：方案 B（能力门控 ACP 预检）+ 现有轮次观测**，不读本地配置文件（D 留待验证 B 的耗时后再评估）。

| 层 | 改动 | 说明 |
|---|---|---|
| Listener 协议 | `acp/transport.py` 抽出复用 `initialize` + 新增 `probe_session_options(...)`（仅 `sessionCapabilities.options` 时发 `session/options`，参数 `{cwd, mcpServers: []}`，超时沿用握手阈值或单独 30s）；`RunResult` 或独立 `ProbeResult` 带 `source` | 不改会话/复用逻辑 |
| Listener daemon | 启动收敛后空闲预检一次 + 处理「刷新请求」（轮询/心跳响应或指令项，择现有通道）；遵守 `_busy()` 与冷却；上报走既有 `client.report_model_options` 增 `source` 字段 | 需要 `listener/__init__.py __version__` bump |
| Backend | 迁移 `agent_model_selection` 加 `observed_source`；`report_model_options` 接受 `source` 且按 `observed_at` 不倒退覆盖；`GET /agent/model-selection` 返回该字段；可选 `POST /agent/model-selection/refresh`（owner，审计） | 严格 `require_selectable` 逻辑不变 |
| Frontend | `ModelSelectionResult` 类型加 `observed_source`；选择器对可预检/已支持的 agent 提供刷新动作；`unknown` 文案不改语义 | 遵守 shadcn / 无说明书式文案 |
| 文档 | 同步 `docs/agent-listener.md`、`docs/data-model.md`、`docs/api-reference.md`、`docs/chat-ui.md`、`docs/changelog.md`（落地时） | 契约同步表要求 |

**最小可交付第一步（建议先做，验证后再铺开）**：
1. 只做 **Claude 预检实测 + 上报**：写一个一次性只读探针（不落仓或落 `scripts/` 临时脚本，不入生产代码）对 `claude-agent-acp` 调 `initialize`→`session/options`，实测耗时、是否耗 token、是否触发 SessionStart hooks、返回 `configOptions` 形状是否被 `normalize_config_options` 兼容。
2. 实测 `codex-acp` `initialize` 在本机登录态下 `authMethods` 是否仍非空——决定是否要调整 ACP 认证闸门口径（见下）。
3. 实测 DSH `session/resume`/`session/new` 响应 `configOptions` 是否与文档一致（已有 #543 集成测试覆盖，可跳过）。

## 5. 风险与需 owner 决策的点

| # | 事项 | 默认选择（若 owner 不另指示） |
|---|---|---|
| 1 | **Codex ACP 认证闸门**：Codex `initialize.authMethods` 恒非空（列的是支持的登录方式，不等同「当前未登录」），现口径直接 fail-closed | 先只读核实 Codex 是否已在 ACP 路径成功握手（看最近轮次 `turn.timing.transport`/日志）；未核实前不放开闸门；放开需设计成「有登录态证据（auth status）才放行」而非简单豁免 |
| 2 | Claude `session/options` 的副作用（optionsOnly query 是否耗 token / 触发 hooks） | 先实测；无副作用则默认启用（启动一次 + 手动刷新），有副作用则做成 listener 配置开关默认关 |
| 3 | DSH 无法预检 | 保持「首轮观测」，不建会话换目录；可向上游提能力需求 |
| 4 | 是否读本机配置文件（settings.json/config.toml） | 不读、不作为目录来源、不上报敏感字段 |
| 5 | 刷新入口 | 先做启动预检；前端手动刷新作为第二步 |

## 6. 证据

- 仓库代码：`backend/app/agent/domain/model_selection.py`、`backend/app/agent/application/model_selection.py`、`backend/app/agent/infrastructure/model_selection.py`、`backend/app/agent/api/routes.py:2485-2536`、`backend/app/agent/listener/daemon.py:1590-1770, 2312-2403`、`backend/app/agent/listener/acp/transport.py:1162-1199, 1644-1668, 1860-1865`、`backend/app/agent/listener/acp/native_runtime.py:1204-1255`、`backend/app/agent/listener/transport.py:531-620`、`backend/app/agent/listener/acp/detect.py:42-58`、`frontend/src/components/chat/chat-model-picker.tsx`、`frontend/src/lib/agent-queries.ts:753-776`、`frontend/src/lib/agent-types.ts:409-415`。
- 文档：`docs/agent-listener.md`（§13.8 模型选择/复用）、`docs/provider-session-capability-matrix.md`（2026-12-19）、`docs/plan/claude-acp-stdio-2026-12-19.md`、`docs/data-model.md:1927-1938`、`docs/api-reference.md:573-575`、`docs/chat-ui.md:91`、`docs/glossary.md:123`。
- 本机只读盘点（仅路径/存在性与键名，未打印值、未读凭据文件）：`claude-agent-acp@0.110.1`、`codex-acp@2.11.0` 安装于 `~/.arena-runs/acp/node_modules`；`~/.claude/settings.json`、`~/.codex/config.toml` 存在；`~/.claude/.credentials.json`、`~/.claude.json` 存在（未读）；`~/.codex/auth.json` 不存在；`~/.zcode`/`~/.pi`/`~/.qoder`/`~/.qwenpaw`/`~/.workbuddy` 不存在；DSH adapter 从 `DeepSeek Harness/resources/app.asar` 只读提取 @deepseek-ai/dsh-acp@0.3.0-rc.4 源码至系统临时目录（未执行任何进程）。
- 代码事实 vs 推断：§1、§2、§3.1 中除标注外均为代码/源码直读事实；「Codex ACP 会因 authMethods 被闸门拒并回退 CLI」为基于代码路径的推断，**未在本机实跑验证**；Claude/Codex `session/options` 的实际耗时、token 消耗、hooks 触发情况**未实测**；DSH `llm.listModels` 是否触网**未验证**。
