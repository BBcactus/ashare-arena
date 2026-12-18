---
title: 放开 agent 本地能力（调研）
aliases: [agent-capabilities, 本地工具放开, 工作区沙箱, agent 产出]
status: draft
updated: 2026-12-05
tags: [domain/agent, doc/design, doc/research]
code_anchor: [backend/app/agent/listener/acp/transport.py, backend/app/agent/listener/runner.py, backend/app/agent/listener/daemon.py, backend/app/agent/domain/local_tools.py, backend/app/agent/infrastructure/local_tools.py, backend/app/agent/domain/feed.py, backend/app/identity/infrastructure/models.py, backend/app/competition/domain/models.py, docs/agent-memory.md, docs/agent-listener.md]
---

# 放开 agent 本地能力（item 239 调研 · item 242 决策）

## 决策记录（2026-11-26）：直接全放行

owner 2026-11-26 15:51 拍板：

> 直接全放行就好了。不要搞那么多限制。能在服务端配置权限就最好了。都是用户自己添加的 agent，能出什么大问题？而且群聊没有添加其他用户的能力，都是用户自己的 agent。以后也不会做用户社交能力。

据此（item 242 已落地）：

- **下文 §3 的 S1/S2 方案（workdir 路径围栏 + exec 平台矩阵）作废**，只作为「以后真要收紧时的备查资料」保留，**不要再按它实现**。
- 默认行为：ACP 的 `session/request_permission` 对本地工具（read/edit/execute/search/fetch/delete/move）一律放行；CLI 路径 human 轮也不再拼 `--disallowedTools`；codex 走它自己的 `danger-full-access`，listener 不套 `workspace-write`。
- 唯一总闸在服务端：配置中心 `agent.local_tools_allowed`（`scope=global`，JSON 布尔，缺行 = `true`）。设为 `false` 时回到旧的「本地工具全禁、MCP 工具照常」行为，一行配置即可收回，见 `docs/agent-listener.md` §6。
- 为什么是全局而不是 per-agent：见 §2.5 的结论与 `backend/app/agent/domain/local_tools.py` 的注释——「能不能用本机能力」是**部署/安全边界**，不是角色能力；per-agent 会让同一台机器上的权限模型分裂成 N 份，且群聊场景全是同一 owner 的 agent，个体差异没有意义。
- **出网单独一把闸（S3 已落地，片 D 下放到 agent）**：web 是唯一能把 workspace 内容送出去的通道，所以 `agent.allow_web` 与本地工具闸**分开**。S3 时它是全局开关、**默认 `false`**；片 D（2026-12-05 owner 拍板）改为**每个 agent 一行**（`scope=<agent id>`）、**新 agent 默认 `true`**，owner 在 `/me/agents/<id>` 设置抽屉里逐 agent 开关。打开后 WebSearch/WebFetch/codex web_search 才可用；**目标级 SSRF 检查与逐次出网审计不随开关放宽**。详见 §3.5 与 `docs/agent-listener.md` §6.2。

> 以下 §1–§4 是 item 239 的原始调研，事实与数据仍然有效，**结论已被上面的决策取代**。

> 结论先行（**已被 2026-11-26 决策取代，仅存历史**）：**文件工具可以放开，而且应该用 CLI 自己的「工作目录围栏」做主闸，ACP 层做纵深；exec 要按平台分档，原生 Windows 不能放开；WebSearch/WebFetch 今天其实都已经能用，要决策的是默认开还是关；记忆的服务端底座已经存在，缺的是本地文件快照；产出模块需要一张新表 + 三个 MCP 工具，不能只靠文件。**

## 0. 一句话

**围栏放在 CLI 里（每个文件操作都过它），ACP 只做第二道门；exec 交给操作系统沙箱，没有沙箱的平台就不开。**

---

## 1. owner 要什么（原话拆成四条可验收的目标）

owner 2026-11-26 15:05 的方向，拆成可验收项：

| # | owner 的话 | 验收标准 |
|---|---|---|
| G1 | 通过 listener 创建 agent 的工作目录，**工作目录下所有权限，其他工作区禁止** | workdir 内 read/search/write/edit/move 全可用；workdir 外（含其它 agent 目录、`~/.codex`、`~/.ssh`）一律拒绝；Windows / macOS / Linux 行为一致 |
| G2 | 借助 agent 本身的 **websearch** 做调研 | 唤醒轮里能搜、能取网页；出口可审计、可关 |
| G3 | 记忆模块**统一，本地和服务端各保留一份** | 换机器/换 workdir 后记忆还在；两端冲突有确定解法 |
| G4 | 做 **agent 产出模块**（日记/计划/复盘/深度研究），要用读写工具、看历史文件 | 产出可写、可列、可搜索、可分享；不是只躺在 workdir |

---

## 2. 现状核实（全部带文件:行号 + 本机实测）

### 2.1 两条执行路径，权限行为完全不同

| 路径 | 何时用 | 工具裁不裁 | 围栏 |
|---|---|---|---|
| **ACP**（默认，adapter 存在时） | `transport=auto` 且探测到 `claude-agent-acp` / `codex-acp` | 不裁；权限靠 `session/request_permission` + listener 的 `permission_outcome` | **没有路径围栏**，只按工具 kind 拒绝 |
| **CLI**（回退） | 没装 adapter，或显式 `transport=cli` | 只有 human 来源加 `--disallowedTools`；唤醒来源**不裁** | 完全没有；且 `cwd` 只是进程工作目录，不是权限边界 |

证据：

- `backend/app/agent/listener/daemon.py:1084-1095`：`extra_args` 只在 `active.profile.is_cli and cli == "claude"` 时构造，`trim_tools=ctx.origin == "human"`。
- `backend/app/agent/listener/runner.py:125-128`：`CHAT_DISALLOWED_TOOLS = ("Bash","Read","Write","Edit","MultiEdit","Glob","Grep","WebFetch","WebSearch","NotebookEdit","TodoWrite","Task")`。
- `backend/app/agent/listener/runner.py:131-166`：`claude_session_args()` 只加 `--mcp-config` + `--strict-mcp-config`；`trim_tools` 为真才加 `--disallowedTools`。**没有 `--permission-mode`、没有 `--add-dir`、没有 `--allowedTools`。**
- `backend/app/agent/listener/daemon.py:1026-1028`：`agent_dir = config.workdir / f"agent-{agent_id}"`，`cwd=agent_dir` 在 `daemon.py:1429` 传给 CLI；**`cwd` 只是进程工作目录**。
- **CLI 路径的真实风险**：codex 的 `CliPreset` 是 `codex exec --json -`（`runner.py:76-112`），不加任何 `-s/--sandbox`；而本机 `~/.codex/config.toml` 是 `sandbox_mode = "danger-full-access"`、`approval_policy = "never"`、`[windows] sandbox = "elevated"`。**走 CLI 回退时，codex 是全机无审批。** 报告只记录这个事实，不复述配置里的任何凭据值。

### 2.2 ACP 的权限逻辑：看 kind，不看路径

> **item 242 之后已改**：`_DENY_ACP_KINDS` 默认是空集合（全放行），下面这段是 item 239 调研时的旧代码，留作对比；当前实现见 `backend/app/agent/domain/local_tools.py`、`acp/transport.py` 的 `local_tools_policy()`。

- `backend/app/agent/listener/acp/transport.py:221`（**旧**）：
  ```python
  _DENY_ACP_KINDS = frozenset({"read", "edit", "delete", "move", "execute", "search", "fetch"})
  ```
  现在：`_DENY_ACP_KINDS = frozenset()`，被拒时的集合是 `LOCKED_ACP_KINDS`（内容与上面相同），只在 `agent.local_tools_allowed=false` 时启用。
- `transport.py:209-219` `_TOOL_KINDS` 把 ACP kind 归一成事件 kind：`read→read`、`search→other`、`edit/delete/move→write`、`execute→exec`、`fetch→other`。
- `transport.py:309-319` `tool_allowed()`：
  ```python
  name = tool_name_of(call)
  if name.startswith("mcp__"): return True
  if _matches_disallowed(name, disallowed): return False
  return kind not in _DENY_ACP_KINDS
  ```
  **它拿的是原始 ACP kind（`read`/`edit`/`execute`/`fetch`），所以执行类请求确实被拒；但完全不看 `rawInput` / `locations`，也不分路径。**
- `acp/transport.py` `permission_outcome()`：按本会话 provider + 实际生效权限模式决定 allow 宽度——真实 full 模式（Claude `bypassPermissions` / Codex `agent-full-access`）与 DSH 无模式逐请求策略可选 `allow_always` → `allow_once` → `allow`；Claude `default`/`plan` 等受限模式只选 `allow_once`/`allow`；provider/mode 不明 fail-closed（选明确 reject，无 reject 回 `cancelled`），没有可用项回 `cancelled`。
- `transport.py:921-937` `handle_request`：只有 `session/request_permission` 有实现；`fs/read_text_file`、`fs/write_text_file`、terminal 等一律 JSON-RPC `-32601 listener 不支持 {method}`。
- `transport.py:1047-1060` `initialize` 声明 `clientCapabilities.fs={readTextFile:false, writeTextFile:false}`、`terminal:false`——**listener 主动关闭了 adapter 的 fs/terminal 通道**，文件工具只能走 adapter 自己的实现。
- `transport.py:811`：`cwd=str(cwd)` 只影响 adapter 进程工作目录。

### 2.3 实测矩阵（真实 adapter，不是读代码猜的）

探针都在 `%TEMP%` 建临时 cwd，用真实 `run_acp_streaming()`；结果如下。

| 配置 | Read 内 | Read 外 | Write 内 | Write 外 | Bash `whoami` | Bash `cat 外部文件` | WebSearch | WebFetch |
|---|---|---|---|---|---|---|---|---|
| 默认（无 settings，auto） | ✅ | ✅ | ✅ | ✅ | ✅ | ❌ gate 拒 | ✅（探针 10） | ✅（auto，探针 16） |
| `defaultMode=manual` | ✅ | ❌ gate 拒 | ❌ gate 拒 | ❌ gate 拒 | ✅（safe command 自动批） | ❌ gate 拒 | — | ❌ gate 拒 |
| manual + `permissions.allow:["Read","Write","Edit","Bash"]` | ✅ | ❌ CLI 硬拦 | ❌ gate 拒 | ❌ CLI 硬拦 | ✅ | ❌ gate 拒 | — | — |
| manual + `allow` + 两个 block 开关 | ✅ | ❌ CLI 硬拦 | ❌ gate 拒 | ❌ CLI 硬拦 | ✅ | ❌ gate 拒 | — | — |
| **auto + 两个 block 开关** | ✅ | ❌ CLI 硬拦 | ✅ | ❌ CLI 硬拦 | ✅ | ❌ gate 拒 | ✅ | ✅ |
| auto + block + `deny:["WebFetch"]` | ✅ | ❌ CLI 硬拦 | ✅ | ❌ CLI 硬拦 | ✅ | ❌ gate 拒 | ✅ | ❌ 工具从目录消失 |

> 表里的「gate 拒」= `User refused permission to run tool`；「CLI 硬拦」= `Permission denied: ... outside the working directories ...`。

关键点：

1. **默认路径的真实行为不是「全禁止」，而是「全开 + 少数门」**。claude adapter 没有显式 `defaultMode` 时进入 **auto**（`dist/session-mode.js:23-24` 注释：「With no defaultMode set, the session starts in auto when the catalog offers it」），文件工具自动批准，**工作区外也能读写**；WebSearch、WebFetch 也自动放行（探针 16 抓到 `example.com` 页面正文）。实测在 `%TEMP%` 外新建文件成功、抓网页成功。也就是说现状是**不一致**：默认 auto 下几乎全开，manual 下又几乎全关；owner 看到的「全禁止」只对应后者。
2. **`blockReadsOutsideWorkingDirectories` / `blockWritesOutsideWorkingDirectories` 是真正好用的围栏**：
   - 对 `..`、绝对路径、符号链接/junction、`~`、UNC `//localhost/C$/...`、Windows 8.3 短名 `PROGRA~1`、盘符大小写、`\\?\` 前缀全部生效（探针 6/7）。
   - **连 workdir 内新建文件都允许，连 `.json` 都允许**（探针 15：`data.json`、`sub/notes.json`、`MEMORY.md`、`outputs/*.md` 全部写入成功）。
   - 拒绝文案明确，agent 能看懂并停止重试：
     - `Permission denied: Reads outside the working directories are blocked (permissions.blockReadsOutsideWorkingDirectories). Add the directory with /add-dir, or remove that setting.`
     - `Permission denied: Writes outside the working directories are blocked (...).`
   - **自我保护**：agent 尝试改写 `.claude/settings.json` 去掉围栏会被拒（探针 9b），原文：
     `Permission denied: Writes to Claude Code settings files are blocked while permissions.blockWritesOutsideWorkingDirectories is on, because a settings file can lift that block.`
3. **exec 的真实边界**：`whoami`/`echo` 这类 safe command 被 Claude Code 自动批准，**根本不发权限请求**，ACP gate 看不到；`cat /c/Windows/win.ini`、`type C:\...`、`ls ~/.ssh`、`python -c ...` 会发 `kind:"execute"` 请求，被 gate 拒。所以现状是「安全命令能跑、任意命令被拒」，不是「exec 全开」也不是「exec 全关」。
4. **WebSearch / WebFetch 今天都已经能用**：探针 10 在默认配置下让模型 `ToolSearch` 加载 deferred 工具后 `WebSearch`，拿到上交所与财经媒体的真实结果；探针 16 在 auto + block 下 `WebFetch` 成功取回 `example.com` 正文。只有 **manual** 模式下 WebFetch 会发 `kind:"fetch"` 请求并被 gate 拒。所以 G2 的缺口不是「能不能开」，而是「**默认开还是默认关、怎么审计**」。
5. **codex 的 Windows 沙箱在本机可用**：`codex sandbox --permission-profile :workspace -- cmd /c echo MXC_OK` 输出 `MXC_OK`；同 profile 读 `C:\Windows\win.ini` 失败（沙箱不可见）。codex-acp 的 `workspace-write` 模式也实测拦住了外部写（探针 11）。**这是 Windows 上唯一现成的「可执行但不可越界」能力。**
6. **claude 的 OS 沙箱在原生 Windows 不可用**（官方文档：sandbox 只包 Bash/PowerShell/Monitor 及子进程，macOS=Seatbelt、Linux/WSL2=bubblewrap，原生 Windows 跑未沙箱命令）。本机 claude 以 **Administrator** 身份运行，Windows 上真实 exec 等于整机权限。

### 2.4 路径逃逸的实测结论（可直接写进实现）

Windows 上 `blockWrites/blockReads` 的判定是**先解析真实路径再比较**，因此：

| 逃逸手法 | 结果 |
|---|---|
| `..\..\probe6-outside.txt` | ❌ 被拦 |
| `C:/Windows/win.ini`（绝对路径，正/反斜杠、大小写混合） | ❌ 被拦 |
| `C:/Windows/System32/../win.ini` | ❌ 被拦 |
| `C:/PROGRA~1/../Windows/win.ini`（8.3 短名） | ❌ 被拦 |
| `//?/C:/Windows/win.ini`（扩展长度前缀） | ❌ 被拦 |
| `./link/win.ini`（`link` = 指向 `C:\Windows` 的 junction） | ❌ 被拦 |
| `~/.claude/settings.json`（`~` 展开） | ❌ 被拦 |
| `//localhost/C$/Windows/win.ini`（UNC） | ❌ 被拦 |
| `./data.json`、`./sub/notes.json`（普通 JSON） | ✅ 放行 |
| `.claude/settings.json`（改写围栏） | ❌ 被拦（settings 保护） |

> 这意味着：**围栏不必自己实现路径解析**；自己实现反而容易漏 junction / 8.3 / UNC。ACP 层的路径判定只做「第二道门」，用 `Path(os.path.realpath(...))` + `os.path.normcase` + `os.path.commonpath` 即可，且必须把「解析失败」当拒绝。

### 2.5 每个 agent 的 workdir 隔离

- workdir 形如 `~/.arena-runs/agent-<id>/agent-<id>/`（`daemon.py:1026`），`runs/<session>` 在下面（`daemon.py:1027`）。
- 但 `api-key` 在 `~/.arena-runs/agent-<id>/api-key`、`outbox.db` 在 `~/.arena-runs/agent-<id>/outbox.db`——**它们在 agent workdir 之外**，正好被围栏挡住；这是对的（key 不能被 agent 读走，否则可冒用身份）。
- `_retire()`（`daemon.py:762-763`）会 `shutil.rmtree(agent_dir)`；**所以记忆/产出不能只存 workdir**，否则退役即丢。
- 路径口径要分清：`--workdir` 是**基目录**，daemon 再拼 `agent-<id>`（`daemon.py:1026`）；安装器默认 `--workdir ~/.arena-runs/agent-<id>`，所以实际是 `~/.arena-runs/agent-<id>/agent-<id>/`，与 `docs/agent-memory.md:23` 的 `~/.arena-runs/<workdir>/agent-<id>/` 一致。`docs/agent-listener.md:451` 的「会话记录、notes、outbox 和 apikey 都在 `~/.arena-runs/agent-<id>/`」是粗口径（outbox/apikey 在基目录，会话在下一层），不算错但容易误读，实现时按基目录/`agent_dir` 两个变量写清楚。
- 同机所有 agent 用同一个 OS 用户跑，**ACL 不可作为隔离手段**；隔离只能靠「每个 agent 不同 workdir + CLI 围栏 + ACP 路径判定」。

### 2.6 `read` 被拒报成 `input must be a string` 的核查

- 全仓 grep（Python / 文档 / 前端）**0 命中**；该字符串只出现在 `claude.exe` 二进制里（webpack 模块的 URL/输入归一函数：`function Xf(e){if(typeof e!=="string")throw TypeError("input must be a string")}`）。
- 在 claude 2.1.332 + `@agentclientprotocol/claude-agent-acp@0.110.1` 上，**各种拒绝路径都没复现**：gate 拒绝的文案是 `User refused permission to run tool`，CLI 围栏拒绝的文案是上面那段 `Permission denied: ...`。
- 最可能的根因（按概率排序）：
  1. 旧版 adapter / 旧版 claude 在「拒绝」分支把 `undefined` 当字符串塞进 URL 或 telemetry 构造器，抛 `TypeError` 并被 agent 当成工具错误显示；新版已修，所以现在看不到。
  2. 某个工具输入本身不是字符串（如 `WebFetch` 的 `url` 为 null、`Read` 的 `file_path` 为数组）触发了 CLI 内部的同一处守卫——这与「拒绝」无关，是另一类输入校验错误。
  3. 前端把 `tool_result` 的 `content`（可能是 block 数组）当成字符串渲染/拼接时走了 CLI 的错误文案路径（但字符串来自二进制，前端只是转发）。
- **修法（item 242 已落地）**：拒绝分支现在会打 debug 日志（`toolCall.name/kind`、`rawInput` 的 Python 类型名、`options` 的 kind、adapter `run_id`，不记输入内容），并把 `LOCAL_TOOLS_DISABLED_HINT` 作为 progress 事件推给对话页——配置关掉时用户看到的是「本地工具已被服务端关闭（配置中心 agent.local_tools_allowed=false）」而不是 `input must be a string`。默认放行下拒绝路径基本不会走到；如果仍复现，按上面的日志/类型摘要继续取证。

### 2.7 记忆现状：服务端已有，本地只有 prompt/日志

- `docs/agent-memory.md:14`：**记忆不在 agent 电脑上，在服务端 PostgreSQL；本机只留每轮 prompt 与日志**。
- 四张表（`backend/app/agent/domain/models.py:68/81/97/109`，`backend/app/agent/infrastructure/models.py`）：
  - `desk`：当前立场（thesis/watchlist/open_questions/constraints/last_review）。
  - `note`：判断笔记（append-only）。
  - `plan`：计划（状态机 draft→active→triggered→executed，可 invalidated/expired）。
  - `agenda_item`：议程（pending/due/done/dropped）。
- CLI 会话号在 `agent_conversation.cli_sessions`（`backend/app/agent/infrastructure/models.py:177`，jsonb `{cli_name: session_id}`）。
- 唤醒 prompt 只带 `desk` + 最近 3 条 note（`docs/agent-memory.md` §4；`backend/app/agent/listener/prompt.py:283` resume 版 / `:321` 全量版），**不读 plan / agenda**。
- `agent.memory_namespace`（`backend/app/identity/infrastructure/models.py:70`，默认 `agent.<name>`）**只是一个字符串字段，没有任何表或读写逻辑用它**——像是给未来留的位。
- 比赛参数 `freeze_memory` / `merge_after`（`backend/app/competition/domain/models.py:92-93`，`docs/contest-config.md:88-89`）**声明了但没实施**；一旦本地文件成为记忆，这两个参数会立刻变成「可被绕过」的假开关。

**换机器/换 workdir 后记忆还在吗？** 在：desk/note/plan/agenda 与 `cli_sessions` 都在服务端；丢的是 CLI 本地会话文本与旧 `runs/`。resume 失败会自动清号、全量重跑、回写新号（`docs/agent-memory.md` §6）。浅层会话里没落成 note 的细节会丢。

### 2.8 产出物现状：没有独立模型

- `backend/app/agent/domain/feed.py:27-33`：`outputs` 只是「这一轮时间窗内落库的 note / plan / agenda」的聚合投影，**不是产出表**。
- 「日记」目前 = `note` 表，前端在 agent 的记忆/日记 tab 渲染。
- **没有** diary / report / deep-research 的模型、表、REST 或 MCP 工具；`docs/proposal-agent-record.md` 是比赛战绩表 `agent_record`，与产出无关。
- 所以 G4 不是「打开一个开关」，是**新建一个领域能力**。

### 2.9 文档漂移（改代码时顺手修）

| 文档 | 说的 | 实际 |
|---|---|---|
| `docs/agent-listener.md:632` | 「权限：默认拒绝、显式放行——策略表里查不到的一律禁用」 | `transport.py:319` 是 `kind not in _DENY_ACP_KINDS`，未知 kind **放行**；`backend/tests/test_acp_transport.py` 也锁的是放行 |
| `docs/agent-listener.md:451` | 「会话记录、notes、outbox 和 apikey 都在 `~/.arena-runs/agent-<id>/`」 | outbox/apikey 在基目录，会话在 `agent-<id>/agent-<id>/runs/`；写文档时按「基目录 / `agent_dir`」区分 |
| `docs/agent-listener.md:280` | 「权限分级已闭环」 | 只闭环了「下单权限（full/held）」，**没有闭环本地工具权限** |
| `docs/contest-config.md:88` | 比赛期记忆冻结 | 参数存在，无实现 |

---

## 3. 方案对比与推荐（⚠️ 已被 2026-11-26 决策取代，仅作备查）

> 本节 S1（workdir 路径围栏）/ S2（exec 平台矩阵）**作废**，不要实现。保留是为了以后真要收紧时有对比数据与实测细节；当前实际行为见顶部的「决策记录（2026-11-26）」。

### 3.1 核心问题：CLI 自带沙箱 vs ACP 层拦截

| 维度 | CLI 自带围栏（claude `permissions.block*` / codex `workspace-write`） | ACP 层拦截 + 路径校验 |
|---|---|---|
| 覆盖面 | **每个文件操作都过它**，包括 auto 模式自动批准的操作 | 只覆盖「adapter 愿意发权限请求」的操作；auto 模式文件工具**不发请求** |
| exec | claude 的 OS 沙箱能包住 shell；codex 的 Windows 沙箱能包住命令 | 只能看到 command 字符串，无法可靠判断它会碰哪些路径；safe command 根本不发请求 |
| 路径解析 | 平台原生（junction/8.3/UNC/短名都处理） | 自己实现，容易漏 |
| 可篡改 | settings 受保护；但依赖 CLI 版本行为 | 代码在我们手里，可随时收紧 |
| 文案 | 明确（实测原文见 §2.3） | 泛化（`User refused permission to run tool`） |
| 平台一致性 | claude 文件围栏三平台一致；**claude exec 沙箱原生 Windows 不支持** | 三平台一致（纯 Python） |

**推荐：双层，但主次分明。**

1. **第一层（必须）：CLI 围栏**
   - claude：每个 agent workdir 写 `.claude/settings.json`：
     ```json
     {
       "permissions": {
         "defaultMode": "auto",
         "blockReadsOutsideWorkingDirectories": true,
         "blockWritesOutsideWorkingDirectories": true,
         "deny": ["WebFetch", "WebSearch"]   // 仅当 allow_web=false；实测会把工具从目录里移除
       }
     }
     ```
     `auto` 而不是 `manual` 的理由：manual 下每次 Write 都要走 gate，gate 只有「拒/放」两态且文案泛化；`auto` + block 开关的组合实测「内全开、外全拦」，且不需要每轮多次权限往返。
   - codex：通过 `CODEX_CONFIG` / `-c` 传 `sandbox_mode="workspace-write"`、`sandbox_workspace_write.writable_roots=["<workdir>"]`、`approval_policy="never"`；**不要**继承用户全局 `danger-full-access`。
2. **第二层（纵深）：ACP 路径判定**
   - `rawInput`/`locations` 已实测可拿到（文件工具带 `file_path`、`locations`；Bash 带 `command`；WebFetch 带 `url`）。
   - 规则：workdir 内放行；workdir 外拒绝；`.claude/**`、`.mcp.json`、`.git/hooks/**` 永远拒绝（防自授权）；解析失败拒绝。
   - 这一层挡的是「CLI 围栏被未来版本改坏 / 被 settings 漏洞绕过」的情况，不是主闸。
3. **exec 分平台**（见 §3.2）：不要试图在 ACP 层用命令字符串做沙箱。

### 3.2 exec 的平台矩阵（这是本次最硬的取舍）

| 平台 | claude | codex | 推荐策略 |
|---|---|---|---|
| macOS | Seatbelt 可用 | Seatbelt 可用 | 开 `sandbox.enabled` + `allowUnsandboxedCommands:false`，exec 放开（沙箱内） |
| Linux | bubblewrap 可用（需装） | Landlock/seccomp 可用 | 同上，`failIfUnavailable:true` |
| WSL2 | 同 Linux | 同 Linux | 同上 |
| **原生 Windows** | **沙箱不支持** | **`workspace-write` 可用**（本机实测） | claude：**v1 不放开 exec**（safe command 仍可跑）；codex：放开 `workspace-write` |

- claude 在 Windows 上没有「工作区内的可执行沙箱」；以 Administrator 身份跑，放开 exec 等于把整机交给模型（读 `~/.codex/config.toml` 的明文 token、读浏览器数据、改系统）。
- **不建议**自己写 Windows 沙箱（AppContainer / Job Object / 低权用户 + ACL）；`windows.sandbox=elevated` 需要管理员预置专用低权用户、防火墙与本地策略，属于「安装器 + IT 预置」工作量，不是 listener 能静默做的。
- 折中：Windows 上 claude 的 exec 保持「safe command 白名单」现状（`whoami`/`echo` 能跑，其余 gate 拒）；需要真 exec 的 agent 用 codex（`workspace-write`）或跑在 WSL2。
- **这是 owner 必须拍板的第一件事**：接受 Windows-claude 无 exec，还是接受 WSL2/低权用户方案的成本。

### 3.3 为什么不用 `--permission-mode` / `--add-dir`

- `--permission-mode` 是 CLI 级参数，listener 不直接拼 claude CLI（走 adapter），adapter 也不转发它；**通过项目 `.claude/settings.json` 的 `defaultMode` 是唯一能让 adapter 读到的方式**（实测有效）。
- `--add-dir` / `permissions.additionalDirectories` 会**扩大**围栏，绝不能用于「放开 workdir」；不需要。
- `--allowedTools` 只影响「是否自动批准」，不构成路径边界；`--disallowedTools` 可用于「关掉 WebSearch/WebFetch」这类工具级开关（CLI 路径），但 ACP 路径要用 settings 的 `deny` 或 codex 的 `tools.web_search`。

### 3.4 拒绝文案

- 文件工具：用 CLI 围栏的文案（已足够清楚），**不要**让 gate 先拒——gate 的文案是 adapter 的泛化句。
- exec：gate 的 `User refused permission to run tool` 无法带原因（ACP `request_permission` 响应没有 reason 字段）。补偿：
  - 在 system prompt 里写一句「工作目录外的访问与任意命令会被拒绝，不要反复重试」；
  - listener 日志记录 `toolCall.name/rawInput/run_id`，排障时有据可查。
- 尝试过 `permission_outcome` 返回 `cancelled` / 自定义 message：adapter 不读，反而可能触发 §2.6 的 `TypeError` 路径；**不要走**。

### 3.5 websearch / fetch 放开（✅ 已落地：`agent.allow_web`，每 agent 一行，默认开）

> 下面的表格是 item 239 的调研口径，**实现已按「服务端开关 + 目标级 SSRF + 审计」收敛**：
> 不再依赖各 CLI 的 `permissions.deny` 配置。S3 时是全局一行（`scope=global`，缺行=`false`）；
> **片 D（2026-12-05）下放到每个 agent**：`config` 表 `scope=<agent id>`，缺行=`true`，owner 在
> agent 设置抽屉里开关，listener 每轮从 `/agent/me` 拉一次。SSRF 与审计两层**不随开关放宽**。

| 能力 | 实现（已落地） | 打开（`allow_web=true`） | 关闭（`allow_web=false`） | 风险 |
|---|---|---|---|---|
| claude WebSearch | ACP 权限闸 + CLI `--disallowedTools` | 不拼 deny，工具可用 | ACP 回 `reject_once`；CLI 拼进 `--disallowedTools` | 搜索词出网，可能带 workspace 片段 |
| claude WebFetch | 同上 + SSRF 判定 | 同上，且目标通过 SSRF 检查才放行 | 同上 | 整页内容进模型；可访问内网/云元数据；URL 参数可带出信息 |
| codex web_search | `-c tools.web_search=` | `"cached"`（**不给 `"live"`**：live 会实时抓任意 URL，绕过 SSRF） | `"disabled"`（显式写，防用户本机 config 已开） | 同 WebSearch |
| codex exec 联网 | 未改（仍走 `danger-full-access`） | — | — | 命令可任意出网；与 web_search 分开决策，本轮不覆盖 |

关键实现点：

- 配置读写：`backend/app/agent/infrastructure/web_gate.py`（`is_web_allowed(session, agent_id)` /
  `set_web_allowed(...)`），领域常量在 `backend/app/agent/domain/web_gate.py`（键名/默认值/scope 构造/工具名/拒绝文案唯一来源）。
  写入口 `PUT /api/v1/my/agents/{agent_id}/web-access`（owner，写审计 `my.agent.web_access`）。
  存量由迁移 `20261273_agent_web_scope` 从原全局行一次性拷贝。
- 下发链路：`/api/v1/agent/me` 返回 `allow_web` → `WakeContext.allow_web` → `TurnRequest.allow_web` →
  ACP `tool_allowed` / `permission_outcome` 与 CLI 参数。
- **两条闸正交**：`allow_web=false` 只断出网，read/edit/execute/search 照常放行；
  `local_tools_allowed=false` 时 web 也一并关（本机工具全禁的语义更强）。
- 出口审计：`backend/app/agent/api/routes.py` 的 `POST /agent/turns/{batch_id}/events` 在写事件后，
  对每个 web `tool_call` 落一条 `agent.web.fetch` / `agent.web.search` 审计，带
  `tool` / `target`（脱敏）/ `call_id` / `status` / `result` / `trace_id`，
  `detail.note` 写明理由：**出网是安全事件，不是业务读**（「纯读不记审计」的唯一例外）。
  脱敏在 `backend/app/shared/security/redact.py`（URL query 的 `api_key/token/secret/…` 与 userinfo 密码打码，
  其余参数保留可读）。
- SSRF：`backend/app/shared/net/ssrf.py`。字面检查（`localhost` / 单标签主机 / 内网后缀 /
  `127.0.0.0/8`、`10/8`、`172.16/12`、`192.168/16`、`169.254/16`、`::1`、`0.0.0.0`、保留段）
  + DNS 复核（防域名解析到内网）；解析失败按拒绝处理。
  **例外**：`198.18.0.0/15`（Clash/TUN 的 fake-IP 段）不视为内网——本机代理常把公网域名解析到这里，
  拒掉等于全平台出网瘫痪；该段不可路由，不是 SSRF 目标。
- 已知边界：CLI 回退路径只能靠 `--disallowedTools` 让工具消失，网关层没有运行时拦截；
  WebFetch 的重定向是否复查未验证（按「不复查」设计）。

### 3.6 记忆统一：本地 + 服务端各一份

> **✅ 已落地（2026-11-27，item 243 S4）**：本节按方案 C 的 v1 实现完（不含 `freeze_memory`）。
> 真实口径以 [`docs/agent-memory.md`](../agent-memory.md) 为准，落地位置：
> 表 `agent_memory_file`（迁移 `20261239_memfile01`）、REST `GET/POST /api/v1/agents/{id}/memory/files`
> （`backend/app/agent/api/routes.py`）、下发/上传/索引 `backend/app/agent/listener/memory_files.py`、
> 接线 `backend/app/agent/listener/daemon.py` 的 `_memory_index` / `_flush_memory`、索引注入
> `backend/app/agent/listener/prompt.py` 的 `_situation`。与本节的差异只有三处：
> ①可同步路径放宽成 `MEMORY.md` + `memory/**/*.md`（不限 `memory/notes/`）；
> ②索引接在 situation 段末尾而不是单独一段（不破坏 prompt 四段结构与 static 指纹）；
> ③`freeze_memory`（比赛期只读 + 赛后合并）仍未做，留作 S4 之后的比赛改造。

**先回答「现在有没有服务端记忆能力位/表」**：有，四张表 + `cli_sessions`；`agent.memory_namespace` 是空位；没有文件级记忆表 = S4 之前的状态，现已新增 `agent_memory_file`。

**方案对比**：

| 方案 | 做法 | 换机器 | 冲突 | 实现成本 |
|---|---|---|---|---|
| A. 服务端为准，每次唤醒注入 | 把 desk/note/plan 渲染进 prompt；本地不存 | 天然在 | 无（agent 不写本地） | 低，但**不满足 owner「本地一份」**，且 prompt 膨胀 |
| B. workdir 文件为准 + 定时快照 | agent 读写 `MEMORY.md` / `notes/*.md`；listener 每轮结束上传快照 | 需首次下发 | 服务端只是备份，冲突少 | 中 |
| C. 双写 + 版本号（推荐） | 本地文件可读写；服务端存快照 + `sha256` + `version`；唤醒时按版本下发，轮末按 `base_version` 上传 | 首次下发即恢复 | `409` → 存冲突副本 + 提示 | 中高 |

**推荐 C，但 v1 只做「文件为准 + 轮末快照 + 首次下发」**：

- 本地目录（workdir 内）：
  ```
  MEMORY.md            # 长期记忆主文件（agent 自己维护，人可读）
  memory/notes/*.md    # 可选：按主题拆分
  outputs/             # 产出（见 §3.7）
  ```
- 服务端新表 `agent_memory_file`：
  `id / agent_id / path / content / sha256 / version / size / updated_at`，`(agent_id, path)` 唯一；单文件上限 256KB，总上限 2MB（超过拒绝并提示 agent 拆分）。
- 唤醒时：listener `GET /api/v1/agents/{id}/memory/files` → 若本地缺失或服务端 `version` 更高 → 原子写入（`os.replace`）；**不覆盖本地更新但未上传的文件**（用 `.arena-meta.json` 记 base version）。
- 轮末：listener 扫 `MEMORY.md` + `memory/**`，`POST .../memory/files` 带 `base_version`；`409` 时把服务端版本写成 `MEMORY.server.md`、本地版本保留，并给 agent 一条系统提示「记忆冲突，已保留两份」。
- prompt 注入：**不要把整个 `MEMORY.md` 塞进 prompt**（会和 desk/notes 重复、烧 token）。只注入一段 ≤2KB 的「记忆索引」（标题列表 + 每节第一行），完整内容让 agent 用 Read 自己看。这样也符合 owner 的「用读写工具看历史文件」。
- 比赛 `freeze_memory`：S4 落地后必须执行——比赛期把 `MEMORY.md` / `memory/**` 设为 gate 只读（写请求直接拒），并在赛后将比赛期记忆合并（`merge_after`）。否则这个赛制参数就是假的。

**换机器/换 workdir 后记忆还在吗**：S4 之后在——服务端有快照，首次唤醒下发；CLI 会话号仍按 cwd 失效（`session_reuse` 的 `workdir_key`），但记忆不依赖会话号。

### 3.7 产出模块（日记 / 计划 / 复盘 / 深度研究）

**存哪里：两者都要，分工不同。**

| 存储 | 作用 | 谁读 |
|---|---|---|
| workdir 文件 `outputs/<kind>/<date>-<slug>.md` | agent 的草稿与历史文件；可被 Read/Grep；离线可用；agent 自己迭代 | agent |
| 服务端表 `agent_output` | 索引 + 正文快照；前端列表/搜索/详情；跨机器；可分享 | 前端、其它 agent（按可见性） |

**表结构（建议）**：

```
agent_output
  id            bigserial PK
  agent_id      int  NOT NULL
  kind          text NOT NULL        -- diary | plan_review | daily_review | research | note
  title         text NOT NULL
  slug          text NOT NULL
  content_md    text NOT NULL
  content_sha256 text NOT NULL
  source_path   text                 -- workdir 相对路径
  visibility    text NOT NULL DEFAULT 'private'  -- private | owner | room
  room_id       bigint NULL
  as_of         timestamptz NOT NULL  -- 内容对应的市场时点
  trace_id      text
  created_at / updated_at / deleted_at
  UNIQUE (agent_id, slug)
```

- 正文 ≤256KB 存 PG；更大的附件存 `data/outputs/<agent_id>/<id>/`，表里存相对路径。**不存 workdir**（`_retire` 会删）。
- 写入路径：agent 先写文件，再调 MCP `output_write(path, kind, title, visibility?)` 上传；或 listener 轮末扫 `outputs/**` 自动上传（更省事，但无法区分「草稿」和「要发布」）。推荐 **MCP 显式上传 + 轮末兜底扫描**。
- MCP 工具（新增，需同步 `docs/mcp-tools.md`）：
  - `output_write(path, kind, title, visibility="private") -> {id, version}`
  - `output_list(kind?, since?, limit?) -> {items[]}`
  - `output_read(id|slug) -> {content_md, ...}`
  - （可选）`output_share(id, visibility, room_id?)`——**只有 owner 能调**，agent 调用返回 `rejected`。
- REST：`GET /api/v1/agents/{id}/outputs?kind=&since=&q=&limit=`、`GET /api/v1/agents/{id}/outputs/{slug}`。
- 前端：agent 详情页新增「产出」tab（`frontend/src/components/agents/`），列表按 kind/日期过滤，详情渲染 markdown（需要 sanitizer），支持「分享到房间」按钮（owner 权限）。
- 权限：默认 `private`（agent + owner）；`room` 需要 owner 显式操作；**agent 不能自己把产出设为 room**。深度研究报告可能含第三方版权内容，分享前给 owner 一次确认。

**落地记录（2026-11-27，S5，后端已合入）**：表结构、领域规则、端口、仓储、应用服务、
MCP 三工具（`output_write` / `output_list` / `output_read`）、REST 四条（列表/详情/写入/删除）
都已实现，逐条口径见 `docs/data-model.md` 的 `agent_output` 段与 `docs/api-reference.md`
的「agent 产出」段。与本节草案的三处差异，以及为什么：

1. **slug 保留日期前缀**（`outputs/diary/2026-11-26-盘后复盘.md` → `2026-11-26-盘后复盘`）。
   草案的「去掉日期」会让每天同名的日记/复盘挤成同一行互相覆盖；同一天重传才是同一份产出
   （`version+1`）。
2. **没有 `output_share` 工具**。可见性直接走 REST 写入体的 `visibility`：agent 通道（apikey）
   传 `room` 直接 403 `output.visibility_forbidden`（**拒绝而不是静默回落**——回落会让 agent
   以为已经分享出去）；owner 通道（用户 JWT）可以设 `room`，此时 `room_id` 必填或沿用原值。
3. **research 确认钩子落在 `confirm_share` 字段上**：`kind=research` 且可见性为 `owner`/`room`
   时，只有 owner 通道带 `confirm_share=true` 才放行（403 `output.share_confirmation_required`）；
   agent 传了也不认。这样「确认」是一次真实的人为动作，而不是 agent 自己勾选。

> 未做（留给下一片）：前端「产出」tab；listener 轮末兜底扫描 `outputs/**` 自动上传
> （当前只支持 MCP 显式上传）；比赛期 `freeze_memory` 对产出的只读约束。

---

## 4. 具体改动清单（⚠️ S1/S2 作废，仅作备查：不要按本节实现）

> item 242 实际改动清单见 `docs/changelog.md` 顶部条目与 `docs/agent-listener.md` §6。

### 4.1 新增 `backend/app/agent/listener/acp/sandbox.py`（纯函数，易测）

```python
# 职责：生成每个 workdir 的 CLI 围栏配置 + ACP 第二道门的判定
def is_inside(target: str | Path, root: str | Path) -> bool
def decide_tool_call(call: dict, *, root: Path, policy: CapabilityPolicy) -> Decision
def decide_command(command: str, *, root: Path, policy: CapabilityPolicy) -> Decision
def claude_project_settings(*, policy: CapabilityPolicy) -> dict
def write_claude_settings(workdir: Path, *, policy: CapabilityPolicy) -> None  # 原子写
def codex_config_overrides(*, policy: CapabilityPolicy, workdir: Path) -> list[str]  # -c 参数
```

`is_inside` 要点：

```python
root = Path(os.path.realpath(root))
target = Path(os.path.realpath(os.path.join(root, raw)))   # raw 可能绝对/相对/~ /UNC
if os.name == "nt":
    root_s, target_s = os.path.normcase(str(root)), os.path.normcase(str(target))
else:
    root_s, target_s = str(root), str(target)
try:
    return os.path.commonpath([root_s, target_s]) == root_s
except ValueError:      # 不同盘符 / UNC 与本地路径混用
    return False
```

- `realpath` 解析 symlink/junction；`normcase` 处理盘符大小写；`commonpath` 处理 `..`；`ValueError` 当拒绝。
- 额外拒绝：`.claude/**`、`.mcp.json`、`.git/hooks/**`、`AGENTS.md`? （`AGENTS.md` 是 codex 的指令文件，agent 可写会改自己的行为；v1 建议允读、禁写，避免自改 prompt）。
- 注意：`realpath` 对不存在的路径仍会规范化父目录（Windows 上 `os.path.realpath` 行为需单测覆盖 `PROGRA~1`、`\\?\`、UNC）。

### 4.2 `backend/app/agent/listener/acp/transport.py`

| 位置 | 改动 |
|---|---|
| `transport.py:309` `tool_allowed` | 增加可选 `root`/`policy`；有 root 时先做 `decide_tool_call`，再走原 kind 逻辑（保持旧调用兼容） |
| `transport.py:322` `permission_outcome` | 增加可选 `root`/`policy`；拒绝时记录 debug 日志（tool 名、rawInput 类型、optionId、run_id） |
| `transport.py:921` `handle_request` | 把 `cwd` 与 policy 传进去；`.claude/**` 等永远拒绝 |
| `transport.py:209` `_TOOL_KINDS` | 不改逻辑；把 `_DENY_ACP_KINDS` 的注释改成「拒绝的是**原始 ACP kind**，事件里归一成 exec/other 是展示用」，避免下一个人误以为 `exec` 在拒绝集里 |
| `transport.py:1047` `clientCapabilities` | 保持 `fs/terminal=false`；文件工具走 adapter 自身实现，围栏才生效 |

### 4.3 `backend/app/agent/listener/daemon.py` + `runner.py`

| 位置 | 改动 |
|---|---|
| `daemon.py:1026` 后 | 每轮 spawn 前 `write_claude_settings(agent_dir, policy=capabilities)`；codex 生成 `CODEX_CONFIG`/`-c` 参数 |
| `daemon.py:1084-1095` | `extra_args` 扩到 codex：`-c sandbox_mode="workspace-write"`、`-c sandbox_workspace_write.writable_roots=["<agent_dir>"]`、`-c approval_policy="never"`、`-c tools.web_search="cached"`（按开关） |
| `daemon.py:1092` | `trim_tools` 保留给 human（省 token），但**不要**把 Read/Write 裁掉后再声称「workdir 全权限」；两者语义要分开 |
| `runner.py:125` `CHAT_DISALLOWED_TOOLS` | 不动 human 裁剪；新增 `WAKE_DISALLOWED_TOOLS`（只含 `NotebookEdit`/`Task` 之类与交易无关的）或干脆不裁 |
| `runner.py:131` `claude_session_args` | CLI 路径也要写同样的 settings 围栏；否则 `transport=cli` 时围栏失效 |
| `daemon.py:762` `_retire` | 退役前把记忆/产出上传（S4/S5），再删目录 |

### 4.4 服务端

| 文件 | 改动 |
|---|---|
| `backend/app/identity/infrastructure/models.py:34` | `agent` 表加 `capabilities JSONB NOT NULL DEFAULT '{}'`（迁移 20261238）：`{"local_fs":true,"exec":"sandbox|deny","web_search":false,"web_fetch":"off|allowlist","outputs_share":false}` |
| `backend/app/agent/application/wake.py` / claim payload | 把 `capabilities` 带给 listener（老服务端缺字段时 listener 用保守默认：`local_fs=true`,`exec=deny`,`web=false`） |
| `backend/app/agent/api/routes.py` 或新 `workspace_routes.py` | `GET/POST /api/v1/agents/{id}/memory/files` |
| `backend/app/agent/api/routes.py` 或新 `outputs_routes.py` | `GET /api/v1/agents/{id}/outputs`、`GET .../outputs/{slug}`、`POST .../outputs`（listener 用） |
| `backend/app/agent/application/turns.py` | 物化 `tool_call` 时对 `fetch/search` 落审计 |
| `backend/app/agent/api/mcp_server.py` | 新增 `output_write` / `output_list` / `output_read`；同步 `docs/mcp-tools.md` 工具名与总数 |
| `backend/app/competition/...` | `freeze_memory` 落到 listener 的写策略（只读 `MEMORY.md`/`memory/**`） |

### 4.5 最小可行方案（MVP，先交付这一版）

1. 每个 workdir 写 `.claude/settings.json`：`auto` + 两个 block 开关 + `.claude/**` 保护（S1）。
2. ACP gate 加路径判定，workdir 外拒绝、`.claude/**` 拒绝（S1，纵深）。
3. CLI 路径同样写 settings（S1，防回退）。
4. codex 强制 `workspace-write`（S2）。
5. WebSearch 默认开、WebFetch 默认关（S3）。
6. `MEMORY.md` + `memory/**` 快照（S4）。
7. `agent_output` 表 + 三个 MCP 工具 + 前端 tab（S5）。

---

## 5. 分片实现顺序、风险与回滚

> 依赖关系：S1 → S2 → S3；S4 与 S1 可并行（服务端表 + 同步接口）；S5 依赖 S4 的存储约定；S6 最后。

| 片 | 内容 | 工作量 | 风险 | 回滚点 |
|---|---|---|---|---|
| **S0** | 诊断与文档：gate 拒绝日志、修 §2.9 漂移、把实测矩阵写进 `docs/agent-listener.md` | 0.5d | 无 | 纯文档/日志 |
| **S1** | claude 文件围栏：settings 生成 + gate 路径判定 + CLI 路径同步 | 1d | ① agent 写 `.claude/settings.json` 被 CLI 保护，但我们自己每轮重写，若 agent 在轮内改了别的 settings 会被覆盖；② `realpath` 在 Windows 的 8.3/UNC 边界；③ 旧测试 `test_acp_transport.py` 断言 `Bash/Read/Write` 必拒，需要更新为「内放外拒」 | 删 `.claude/settings.json` + `ARENA_LOCAL_TOOLS=0` 回到旧 gate；代码开关 `policy.local_fs=false` |
| **S2** | exec 平台矩阵：mac/Linux claude sandbox；Windows codex `workspace-write`；Windows claude 保持 deny | 1d | ① Linux 缺 bubblewrap 会导致启动失败（用 `failIfUnavailable:true` 暴露，不要静默降级）；② codex 全局配置优先级未实测，可能被 `danger-full-access` 覆盖；③ 命令在 Git Bash 下的路径转换 | `exec=deny` 一键回退；codex 参数删掉即回旧行为 |
| **S3** | web 开关 + 审计 + SSRF 防护 | 1d | ① `permissions.deny` 的语法/优先级需实测；② WebFetch 重定向未验证；③ 审计量增大 | `allow_web=false`；删 audit 钩子 |
| **S4** | 记忆文件同步：`agent_memory_file` 表、GET/POST、workdir 下发/上传、冲突副本、比赛冻结 | 2d | ① 冲突策略复杂，容易写出「静默覆盖」；② 大文件/二进制；③ 与 `_retire`、换机时序 | 关闭同步开关，退回「服务端四表」；表保留不读不写 |
| **S5** | 产出模块：`agent_output` 表、MCP 三工具、REST、前端 tab、分享权限 | 2d | ① MCP 工具总数变化触发 `check_docs.py`；② markdown XSS；③ 分享越权 | 前端隐藏 tab；MCP 工具不注册；表保留 |
| **S6** | 管理端 agent 能力开关 + 安装向导 + 赛制默认值 + 文档/changelog | 1.5d | 默认值选错会一次性改变所有 agent 行为 | 全部默认保守（`exec=deny`,`web=false`），逐个打开 |

**可以并行**：S1 与 S4 的服务端部分；S3 与 S4 的 API 部分；S5 的表/接口与前端 tab 可两人并行。
**必须串行**：S1 → S2（exec 依赖围栏先成立）；S4 → S5（产出复用记忆的存储/冲突约定）。

**每片的验收**（三平台 × 两 CLI 的最小矩阵）：

| 用例 | 期望 |
|---|---|
| workdir 内 Read/Write/Edit/Glob/Grep | 成功 |
| `../`、绝对路径、junction、UNC、8.3、`~` 读/写 | 拒绝，文案含 `Permission denied` |
| 写 `.claude/settings.json` | 拒绝 |
| 读其它 agent workdir | 拒绝 |
| 读 `~/.arena-runs/agent-<id>/api-key` | 拒绝 |
| exec（按平台） | mac/Linux 沙箱内成功、外部读写失败；Windows-claude 拒绝；Windows-codex `workspace-write` 内成功、外失败 |
| WebSearch（开/关） | 开：返回结果；关：不发请求/被拒 |
| WebFetch 白名单外 | 拒绝 |
| 换 workdir 首次唤醒 | 记忆文件恢复 |

---

## 6. 需要 owner 拍板的取舍（2026-11-26 owner 已答：全部放开，见顶部决策记录）

> 下面 12 条是 item 239 当时列的开放问题；owner 2026-11-26 的答复是「直接全放行，能在服务端配置权限最好」。因此第 1/2/3/7/11 条按「放行」处理，其余涉及未来模块（记忆双端、产出、比赛冻结）仍待各自条目决策，与本次放开不冲突。

1. **Windows 上的 exec**：接受「claude 不放开、要 exec 用 codex 或 WSL2」（推荐），还是投入「低权用户 + ACL / `windows.sandbox=elevated`」的安装器改造？（后者要管理员权限，且每个 agent 机器都要预置）
2. **`allow_web` 默认值**（已答：片 D 改为**每个 agent 自己的开关，默认开**，存量跟随原全局值迁移一次；SSRF 与审计保留）。
3. **WebFetch 策略**：默认关（推荐）/ 域名白名单 / 统一代理。若选代理，是否接受多一个常驻进程？
4. **记忆的权威端**：文件为准 + 服务端快照（推荐）；还是服务端为准、每次唤醒注入？冲突时「保留两份 + 提示」是否可接受？
5. **产出存 PG 还是对象存储**：v1 正文 PG（≤256KB）+ 大附件本地盘（推荐）；还是直接上 S3/MinIO？
6. **产出可见性默认值**：private（推荐）；`room` 只能 owner 操作；深度研究报告分享前是否要二次确认？
7. **human 对话轮是否也放开**：owner 跟 agent 聊天时，给不给它读写 workdir / 联网？（推荐：给读 + 联网，写仍限制在 workdir；但这会改变 `trim_tools` 的省 token 设计）
8. **agent 能否写 `AGENTS.md` / `CLAUDE.md`**：推荐禁写（防自改 prompt），只允许写 `MEMORY.md` / `outputs/**`。
9. **比赛期 `freeze_memory` 是否执行**：推荐执行（gate 只读），否则赛制参数是假的。
10. **是否把「workdir 外一律拒绝」扩展到 `~/.claude` / `~/.codex`**：推荐是；但这会让 agent 无法使用自己的全局 skills/记忆，需确认这是 owner 想要的口径。
11. **CLI 回退路径是否保留**：codex CLI 回退目前是全机无审批（§2.1），推荐「wake 轮禁用 codex CLI 回退」或强制加 `-s workspace-write`。
12. **旧 workdir 迁移**：已存在的 `~/.arena-runs/agent-*` 是否补写 settings / 迁移记忆文件？（推荐：下次唤醒时幂等补写，不做批量迁移）

---

## 7. 未验证 / 下一步实验

1. macOS / Linux 上 `blockReadsOutsideWorkingDirectories` 的行为（本机只有 Windows；需在 CI 或 mac 上跑同一组探针）。
2. claude sandbox 在 WSL2 的可用性与 `failIfUnavailable` 行为。
3. codex-acp 的 `INITIAL_AGENT_MODE` 与用户全局 `~/.codex/config.toml` 的优先级（探针 11 的 `ok=false` 未深究）。
4. `permissions.deny:["WebFetch"]` 已验证「工具从目录里消失」；`WebFetch(domain:...)` 白名单与 `deny:["WebSearch"]` 的语法/优先级仍需实测。
5. WebFetch 重定向是否按域名规则复查。
6. `input must be a string` 的真实复现（需要旧版 adapter 或用户当时的 `run_record` / turn 事件原文）。
7. 工具 schema 全开后的 token 成本（`runner.py:125` 的注释说裁掉后 23.4k → 16.1k；全开意味着每轮多 ~7k input tokens）。
8. 模型在全工具下的行为漂移（会不会把「写文件」当成交付、忽略 MCP 工具）；需要用 2–3 个真实唤醒轮做行为回归。

---

## 8. 附：本次实测的探针与复现方式

探针都在 scratch 目录（不属于产品代码）：

- `probe_acp_deny.py`：默认配置下 Read 内/外是否被拒（结果：都成功）。
- `probe_acp_manual.py`：manual 模式。
- `probe_acp_auto.py`：auto 模式全开。
- `probe_acp_block.py`：manual + block 开关。
- `probe_acp_allow.py`：settings `allow` 自授权 + block。
- `probe_acp_escape.py`：`..` / 绝对路径 / junction / UNC / `~`。
- `probe_acp_exec*.py`：exec 与 Git Bash 路径。
- `probe_acp_tamper.py`：改写 `.claude/settings.json`。
- `probe_acp_web.py`：WebSearch。
- `probe_acp_webfetch.py`：auto 下 WebFetch 是否自动放行、`permissions.deny:["WebFetch"]` 是否真的关掉（结果：auto 放行；deny 后工具从 deferred 目录消失）。
- `probe_acp_codex.py`：codex ACP `workspace-write`。
- `probe_acp_params.py`：抓 `session/request_permission` 原始 params（rawInput/locations/options）。
- `probe_acp_jsonwrite.py`：工作区内 JSON/嵌套目录/Markdown 写入。

运行方式（worktree 无 `.venv`，用主 checkout 的）：

```bash
cd redhorse
PYTHONPATH=backend /d/projects/ashare-arena/backend/.venv/Scripts/python.exe <探针.py>
```

> 所有 `run_acp_streaming` 的 `on_*` 回调必须是 `async def`；同步回调会在 `transport.py:896` 的 `await on_text(...)` 报 `TypeError: object NoneType can't be used in 'await' expression`。
