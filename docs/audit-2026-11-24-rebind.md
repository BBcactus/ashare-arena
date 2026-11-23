---
title: listener 重装/重绑复盘与消息撤回评估（2026-11-24）
aliases: [Rebind Audit 2026-11-24, Listener Rebind Audit]
status: draft
updated: 2026-11-24
tags: [doc/audit, domain/agent, domain/identity, domain/frontend]
code_anchor: [backend/app/agent/application/content_guard.py, backend/app/agent/listener/install_scripts.py, backend/app/agent/application/rooms.py, backend/app/identity/application/presence.py, docs/chat-ui.md]
---

# item 124：listener 重装/重绑复盘 + 消息撤回能力评估

> 只读诊断 + B-3 防护实现。未提交、未推送。
> 工作区：`rebind_audit`（`BBcactus/rebind_audit`，基于 `origin/develop`）。

## 0. 结论摘要

1. **重装（`-Action install/update`）本质是同一条全量重装路径**：`Invoke-Install` 的 `$IsUpdate` 形参从未被使用，两条命令行为完全一致。
2. **`Wait-Online` 无法证明“新实例起来了”**：它只要求 `online=true` 且 `listener_version == 发布版`。重装通常同版本，旧实例 90 秒内的残留心跳同时满足两个条件；而新实例若因锁被占退出码 2，`run.cmd` 会当成“已有实例”直接停止守护循环。于是脚本报“已连上”，实际可能一个 listener 都没在跑。
3. **“已连接”消息不是必然重复，但重复时没有幂等保护**：`_greet` 用 `workdir/.greeted` 标记只发一次，重装保留 workdir 时不会重发；但消息先发、marker 后写，且 `/chat/messages/agent` 没有 dedupe，崩溃窗口内会重发。
4. **现有撤回能力只覆盖「群聊 + 本人 + 2 分钟」**；单聊没有撤回接口，agent 消息任何人都撤不了——`#325` 恰好两条都占。推荐方案 2（owner 可撤自己名下 agent 的消息，含单聊），不推荐做“编辑”。
5. **B-3 已落地**：写入路径检测 C0/DEL/C1/零宽/双向控制符，返回 400 + `data.code=chat.content_control_chars`，带位置与码位；turn 物化链路（listener 批量重投，无 HTTP 调用方）降级为清洗 + 告警。
6. **文档 `docs/agent-listener.md:408` 的判据不成立**：`presence.py` 的 `online` 只是“90 秒内有心跳”，不含版本/实例信息；该句把两个独立字段写成了一个复合保证。代码自洽，错在文档（:384 的 `$Expect` 也只挡版本变化，不挡同版本重装）。

---

## A. 重装 listener 链路复盘

### A1. 重装时到底发生什么

`Invoke-Install`（`backend/app/agent/listener/install_scripts.py:183-239`）的实际顺序：

```
Resolve-ApiKey → Stop-Listener → Find-Python → Get-Remote(/listener/version)
→ Install-Package（删 pkg/<version> 重解压）→ Ensure-Venv
→ Stop-Listener（第二次）→ 建 WorkDir → Write-RunScript → setx ARENA_API_KEY
→ Register-ScheduledTask(-Force) → Start-ScheduledTask
→ Wait-Online 60 <发布版版本号>
```

- **install 与 update 无差别**：`[bool]$IsUpdate` 在函数体内没有任何引用（`install_scripts.py:183`）；`update` 分支只是先回读 `install.json` 继承 `cli/notes/base_url`（`install_scripts.py:289-297`）。
- **旧计划任务处理**：`Stop-Listener`（`install_scripts.py:98-110`）= `Stop-ScheduledTask` + `Unregister-ScheduledTask` + 先杀命令行含 `$Root*run.cmd` 的 `cmd.exe`（守护循环），再杀命令行含 `run_listener.py` 且含 `$Root`/`--workdir` 的 `python.exe`。这一步本身是对的。
- **旧进程残留**：`Get-ListenerProcs`（`install_scripts.py:88-96`）只认两种命令行特征。手工从 `pkg/<ver>` 里执行 `python run_listener.py`（命令行无完整路径）或用源码 `python -m app.agent.listener` 起的实例都匹配不到；它会继续持有 `~/.arena-runs/listener-<apikey hash>.lock`。锁按 **apikey** 命名（`daemon.py` 的 `lock_path`），与 workdir 无关。
- **并发心跳**：锁保证同一 apikey 只有一个写者，所以不会出现“两个进程都发心跳”。但输家 `daemon.run()` 直接 `return 2`（`backend/app/agent/listener/daemon.py:156-159`），而 `run.cmd` 把退出码 2 视为“已有实例，正常停”（`install_scripts.py:140-168`，`if "%RC%"=="2" goto :done`）。**旧进程没死 → 新进程静默退出 → 守护循环终止 → 一个 listener 都没有。**
- **`Wait-Online` 的 `$Expect` 覆盖不到“重装但版本没变”**（`install_scripts.py:171-181`）：

```powershell
if ($status -and $status.data -and $status.data.online -and
    (-not $Expect -or $status.data.listener_version -eq $Expect)) { return $status.data }
```

  - `online` 来自 `presence.is_online`，纯粹判断 `now - last_seen_at <= 90s`（`backend/app/identity/application/presence.py:17-20`）；
  - 重装同版本时，旧实例 90 秒内的最后一次心跳同时满足 `online=true` 和 `listener_version == 发布版`；
  - 于是安装脚本在旧心跳上“成功”，写入 `install.json`，用户看到“已连上”，但新进程可能早已退出。
  - `$Expect` 是为“跨版本 update”加的；它不能区分**同一版本的两个实例**。

**最小改动方案（按性价比排序）：**

1. `Stop-Listener` 之后、`Start-ScheduledTask` 之前，轮询 `Get-ListenerProcs` 直到返回 0（最多 10 秒），非 0 就报错退出，不要继续（`install_scripts.py:206-221`）。
2. `Wait-Online` 增加 `$Since`（安装开始时间），要求 `status.data.last_seen_at >= $Since`；更稳的做法是 listener 每次启动生成 `boot_id` 随心跳上报，脚本要求 `boot_id` 与安装前不同（客户端 2 行、服务端 1 字段、脚本 1 个判断）。
3. `run.cmd` 把退出码 2 从 `goto :done` 改成“等 5 秒重试，最多 30 秒”——锁被占通常是旧进程正在退出，直接停会把一次重启变成永久停摆。
4. 可选：`Say "已连上"` 之前先确认 `Wait-Online` 返回的 `last_seen_at` 晚于本次启动，避免文案再次撒谎。

> 只出建议，未改安装脚本（任务约束）。

### A2. “listener 已连接”是谁发的、能不能静默

- 发送点：`backend/app/agent/listener/daemon.py:220-231` 的 `_greet()`，经 `client.say()`（`backend/app/agent/listener/client.py:185-190`）→ `POST /chat/messages/agent`，落**单聊**（不是房间）。
- 触发条件：`workdir/.greeted` 不存在。`_greet` 先 `client.say(...)`，后写 marker；marker 只是普通文件，不 fsync。
- 重装是否重发：
  - 重装保留 `$Root\work`，`uninstall` 也不删 workdir，所以**正常重装不会重发**；
  - 以下情况会重发：换 workdir/换机器；`.greeted` 被清掉；`say` 成功后、写 marker 前进程被杀（崩溃窗口）；workdir 不可写导致 marker 写失败（每次启动都发）。
- 与 agent 自己的“配置成功”是否必然重复：**不必然**。`#326` 是 agent 的一轮 turn 结束物化（`backend/app/agent/application/turns.py` 的 DONE → `ensure_chat_message`），或 agent 直接 `room_reply`；只有“首次安装/新 workdir”这一种场景两条会同时出现。它们语义不同（通道已通 vs 配置完成），但对用户是同一件事的两次播报。
- 幂等性：`client.say` 只发 `{"content": ...}`；`AppendAgentReply`（`backend/app/agent/application/chat.py`）直接 `create_chat_message`，**没有 client_message_id/dedupe**。所以 greet 在崩溃窗口内可能重复。
- **最小改动方案**：
  - **推荐（最小）**：删掉 `_greet` 里的 `client.say`，只保留一行 `logger.info("listener 已连接 ...")`。连接状态本来就由 `presence`/`status`/心跳表达，不需要占用一条对话消息。零新增状态、零重复。
  - 若产品坚持要一个可见回执：发 `role=system`（`POST /chat/messages/agent` 已支持 `role=system`，见 `backend/app/agent/api/routes.py:721-739`），并带固定 `client_message_id="listener-greet:<agent_id>"`，服务端按 `(agent_id, client_message_id)` 去重。改动约 10 行 + 一次仓储查询。
  - **不建议“60 秒时间去重”**：它把“重复”换成“静默丢消息”，还会掩盖真正的重连。

### A3. `#325` 乱码的平台侧防护

乱码发生在**客户端拼装阶段**：PowerShell 把反引号当转义符（`` `a `` = BEL、`` `e `` = ESC、`` `0 `` = NUL），HTTP 请求体里已经是控制字符。平台能做、且已经做的：**写入时拒绝，不静默落库**（见 B-3）。

返回体（统一 envelope，`backend/app/shared/kernel/envelope.py:16-23`）：

```json
{
  "code": 400,
  "message": "消息正文包含控制字符或不可见字符（位置 12，U+001B）。...",
  "data": {
    "code": "chat.content_control_chars",
    "message": "...",
    "detail": {"index": 12, "codepoint": "U+001B"}
  }
}
```

注意稳定错误码在 `data.code`（与其它领域错误一致），不是顶层 `code`。前端提示时读 `data.code`。

补充建议（未改接口行为）：前端在 400 时把 `detail.index` 高亮出来，并提示“反引号请写成两个反引号或用单引号字符串”；listener/CLI 侧在拼正文时统一走 JSON 序列化而不是手拼 PowerShell 字符串。

---

## B. 撤回/编辑能力

### B1. 现状边界

| 维度 | 现状 | 证据 |
|---|---|---|
| 接口 | 只有群聊撤回：`POST /api/v1/agent/rooms/{room_id}/messages/{message_id}/recall` | `backend/app/agent/api/rooms_routes.py:365-376` |
| 谁能撤 | 房间 owner 且必须是**该消息的发送者**（`sender is RoomSender.USER and sender_id == user_id`）；agent 消息、别人消息一律 `404 room.message_not_found` | `backend/app/agent/application/rooms.py:533-538` |
| 时间窗 | 120 秒，硬编码 `RECALL_WINDOW_SECONDS`；`age > 120` 抛 `400 room.recall_expired` | `backend/app/agent/domain/models.py:265`；`rooms.py:541-545` |
| 幂等 | 已撤回再撤返回原 `recalled_at`，不报错 | `rooms.py:539-540` |
| 落库方式 | 只写 `recalled_at`，**正文保留**做审计 | `rooms.py:519`（docstring）、`infrastructure/room_repository.py:502` |
| 前端显示 | 群聊：撤回后灰字“该消息已撤回”，引用处“原消息已撤回”；按钮窗口用 `RECALL_WINDOW_MS = 120_000` 硬编码 | `frontend/src/components/chat/room-thread.tsx:32、86、116、136-141、199`；`frontend/src/lib/room-queries.ts:201` |
| 单聊 | **没有撤回接口、没有 `recalled_at` 字段、没有前端入口** | `backend/app/agent/domain/models.py:152-165`（`ChatMessage` 无 `recalled_at`）；全仓只有 rooms 一个 recall 路由 |
| 编辑 | 不存在；对话/房间消息按 append-only 设计 | `ChatMessage` docstring `models.py:153` |

`#325` 是 agent 在**单聊**里发的：`sender != USER` + 无单聊撤回接口，两道门都过不去，所以“2 分钟窗口”甚至不是它撤不掉的第一原因。

### B2. 方案对比

| | 方案 1：窗口 2 分钟 → N 分钟 | 方案 2：owner 可撤自己名下 agent 的消息（治理） | 方案 3：编辑 + 历史版本 |
|---|---|---|---|
| 解决 `#325`？ | **否**：agent 消息仍不能撤，单聊仍无接口 | **是**（需同时覆盖单聊） | 部分：能改内容，但需要“已编辑”痕迹与版本 |
| 后端改动 | 改 1 个常量 + 测试（121 秒用例改 N+1）；建议把窗口随消息 payload 下发，避免前端硬编码 | 群聊：放开 sender 判定为 `USER(本人) 或 AGENT(owner 名下)`，不限时或单独窗口；写审计事件（谁撤了哪条）。单聊：加 `chat_message.recalled_at`（可选 `recalled_by_user_id`）迁移 + 路由 + 仓储 + 规则 | 新表或 `meta.versions` + 校验 + 权限 + 并发；每条消息存多版 |
| 前端改动 | 改一个常量（或读服务端窗口） | 单聊消息菜单加“撤回”；群聊把 agent 消息的撤回按钮对 owner 放开；`已撤回` 占位复用 | 新增“已编辑”标记、版本入口/对比视图；输入框改成编辑态 |
| 迁移 | 无 | 群聊无；**单聊 1 个迁移** | 1 个迁移（版本表或 JSON 字段） |
| 主要风险 | “撤回”变成事实上的删除/改历史；审计叙事变弱 | owner 擦掉 agent 的不当言行；缓解：正文保留 + append-only 审计（actor/message_id/时间），UI 只做占位 | 成本最高；与 append-only 审计冲突；编辑后的内容仍需留痕，等于自建版本库 |
| 工作量 | 0.5 小时 | 群聊 0.5 天；含单聊 1 天 | 2–3 天 |

**推荐：方案 2（并把单聊纳入）**。理由：

- 这次的真实痛点是“agent 发错了，owner 想收回”，而不是“人发错了想改”。agent 是 owner 名下的执行体，owner 对它产出的消息有治理权，这是产品上成立的能力，不是给所有人放开删除。
- `#325` 在单聊，方案 1 单独做完全救不了它；方案 3 成本高且与 append-only 冲突。
- 风险可控：正文本来就不删（只写 `recalled_at`），再加一条审计（actor、message_id、原 sender、时间）即可；UI 显示“已撤回”，不伪装成没发生。
- 方案 1 可作为附带 UX 改进：人工消息窗口从 2 分钟放到 **15 分钟**。理由：读一条长 agent 回复并发现乱码需要时间；15 分钟仍属于“即时更正”，不是改历史；Telegram 的 48 小时对本项目太松，Slack 的无限编辑不适合审计型产品。前端窗口应由服务端下发（例如房间/消息 payload 带 `recall_window_seconds`），不要再硬编码 120000。
- 方案 3 明确不推荐：需要版本历史 + “已编辑”UI + 审计，成本高；而这次乱码的根因已经由 B-3 在写入时挡住。

### B3. 已实现：正文控制字符/不可见字符防护

**新增** `backend/app/agent/application/content_guard.py`

- `ContentHasControlChars(DomainError)`：`code = "chat.content_control_chars"`、`http_status = 400`。
- 拒绝：C0（除 `\t\n\r`）、DEL + C1、零宽字符 `U+200B–200F`、双向控制 `U+202A–202E` / `U+2066–2069`、`U+2060–U+2064`、`U+FEFF`；**放行 `U+200D`（ZWJ）**，否则 👨‍👩‍👧‍👦 这类 emoji 会被误杀。
- `ensure_plain_text(text, field=...)`：抛 400，`detail={index, codepoint}`。
- `strip_invisible_chars(text) -> (cleaned, removed)`：给无 HTTP 调用方的批量链路用。

**接入的四个写入口**（都在落库/投事件之前）：

| 入口 | 位置 | 行为 |
|---|---|---|
| 单聊用户指令 | `backend/app/agent/application/chat.py` `SendDirective.execute` | 校验在 `validate_uploads` 之前，避免先存孤儿附件再 400 |
| 单聊 agent 回复 | `backend/app/agent/application/chat.py` `AppendAgentReply.execute` | 400 |
| 群聊用户消息 | `backend/app/agent/application/rooms.py` `SendRoomMessage.execute` | 400，且在 `_load_room` 之前 |
| 群聊 agent 回复 | `backend/app/agent/application/rooms.py` `AppendRoomAgentReply.execute` | 400；放在“超长截断”之前，避免截断切坏控制序列 |
| 流式增量 | `backend/app/agent/api/routes.py` `append_chat_chunk` | 400，逐 delta 拒绝 |

**turn 物化链路**（`backend/app/agent/application/turns.py`）：listener 的 turn 事件是 at-least-once 批量重投，400 会让整批反复重试，因此这里**不清洗就落库是不行的，但也不能硬失败**——改为 `strip_invisible_chars` 清洗后落库，并 `logger.warning("turn 物化正文含不可见字符，已清洗 removed=%d agent=%s batch=%s")`。这样 `#325` 类乱码在服务端被清洗，且日志能追到哪个客户端。

**文档**：`docs/chat-ui.md` §6.2 错误码表新增 `chat.content_control_chars`（400，含 `index`/`codepoint`）。

**测试** `backend/tests/test_content_guard.py`（18 用例）：

- `\x00`/`\x07`/`\x1b`/`\x0c`/`\x7f`/`\x9b` → 400，`code`/`http_status`/`codepoint` 断言；
- `​`/`‮`/`⁦`/`﻿` → 400；
- 中文 + emoji（含 ZWJ 家庭 emoji）+ markdown 反引号/代码块 + `\n\r\t` → 通过；
- 四个写入口用 Spy 仓储/事件证明**异常发生在任何写库/投事件之前**；
- turn DONE 含 `\x1b`/`\x07` → 清洗为“已配置成功”落库，并产生 warning。

---

## C. `docs/agent-listener.md` 与 `presence.py` 是否一致

**不一致，错在文档。**

- 代码：`presence.is_online()` 只判断 `now - last_seen_at <= 90s`（`backend/app/identity/application/presence.py:17-20`）；`listener_routes.py:96` 的 `online` 就是这个值。版本是**并列字段**：`listener_version` / `latest_version` / `outdated`，`online` 从不参与版本比较。
- 文档 `docs/agent-listener.md:408` 写的是「`status` 返回 `online=true` 且 `listener_version` 等于发布版」就算“活着”。这是把两个独立字段拼成一个代码从未保证的复合条件；同版本重装时，旧实例的残留心跳可以同时满足两者。
- 文档 `:384` 的 `$Expect` 修复只覆盖“跨版本更新”，注释里也写明是为“版本号是上一次的”设计的；它**不覆盖同版本重装**。

**一句话修法（改文档）**：把 `:408` 改为「`status` 返回 `online=true`、`outdated=false`，且 `last_seen_at` 晚于本次安装开始时间（`$Expect` 只能挡版本不一致）」；`:384` 踩坑行补一句「同版本重装时 `$Expect` 无效，需用 `last_seen_at` 或 listener `boot_id` 判新实例」。

（更稳的代码修法是 heartbeat 带每次启动生成的 `boot_id`，但这超出“一句话修法”，本次未做。）

---

## D. 验证门禁（原始输出摘要）

```
$ cd backend && python -m pytest -q
2 failed, 1903 passed, 21 skipped, 1 warning in 100.55s

FAILED tests/test_db_first_read_path.py::test_pool_reads_never_hit_upstream_after_lock[get_sector_flow]
FAILED tests/test_seal_snapshot_slot.py::test_slot_written_even_when_clock_is_far_past
  assert result["seal"]["fact"]["late"] is True  →  False
```

这两个失败**与本次改动无关**：`git stash -u` 后在干净树复跑同样 2 failed（0.94s，2 failed / 6 passed），涉及 marketdata 读路径与 seal 槽位，本次未触碰。

```
$ python -m ruff check app tests
All checks passed!

$ python -m ruff check .
Found 56 errors.   # 既有：alembic/versions 的 I001/F401 + scripts 的 LOG015/RUF015/S110/BLE001
                   # CI 实际命令是 `ruff check app tests`（.github/workflows/ci.yml:56）
```

```
$ python -m alembic heads
20261212_account_equity_daily (head)   # 仍单头
```

定向回归：

```
$ python -m pytest -q tests/test_content_guard.py tests/test_chat_attachments.py tests/test_rooms.py
39 passed
```

> 基线说明：任务书写的是 1887 passed / 21 skipped；本分支 `origin/develop` 已前进，干净树基线为 1885 passed + 2 既有失败，加上本次 18 个新用例 = 1903 passed。

## E. 改动清单（未提交）

- 新增 `backend/app/agent/application/content_guard.py`
- 新增 `backend/tests/test_content_guard.py`
- 修改 `backend/app/agent/application/chat.py`（单聊两个写入口）
- 修改 `backend/app/agent/application/rooms.py`（群聊两个写入口）
- 修改 `backend/app/agent/application/turns.py`（turn 物化清洗 + 告警）
- 修改 `backend/app/agent/api/routes.py`（流式 delta 防护）
- 修改 `docs/chat-ui.md`（错误码一行）
