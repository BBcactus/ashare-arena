# 盘前承诺履约验收报告（脱敏）

日期：2026-12-17 · 分支：`BBcactus/agenda-commitment-evidence` · PR #368

## 1. 基线与工作区

| 项 | 实际值 |
|---|---|
| 工作区 | `C:\Users\Administrator\orca\workspaces\ashare-arena\agenda-commitment-evidence`（独立 worktree） |
| 任务交接时分支 tip | `58837c19` |
| 本次复核对齐的 develop 基线 | `80f1ffaa31ad77dd7b68f0702389485cf1554aff`（`origin/develop`，已含 #366/#370/#371） |
| 复核修复提交 | `79197a46`（改期/取消/撤权收口 + listener 1.2.28；随后仅文档与报告更新） |
| 迁移单头 | `20261301_commitment`，`down_revision=20261300_session_digest`，`alembic heads` 仅一个 |
| 前置 PR | #366 已合入本次基线；#368 不再依赖未合分支 |

本轮新增提交：

- `a222bcdf feat(agent): 承诺到点提示执行工具并修正多议程唤醒合并`
- `7290356a feat(frontend): 承诺详情区分排程、自称与可核验证据`
- `79197a46 fix(agent): 收口承诺改期/取消/撤权后的旧授权派发`

未触碰主 checkout、共享数据库、真实 listener、行情/账户服务；未安装真实 Listener、未改系统配置。

## 2. 用户链路：哪一步由谁决定

```
owner 口头交代
  → agent 判断“这是需要到点实际做事的承诺”
  → MCP commitment_add（模型决定调用；参数由模型填）
  → 后端确定性校验：标题/未来时点/交易日/节奏/窗口/产物种类
       + 只读工具必须是内置白名单或 owner 已登记的自建工具名
  → 同一事务写 agent_commitment + agenda_item(commitment_id, due_at)
  → 返回 scheduled / next_trigger_at / agenda_id；scheduled=false 时禁止说“已安排”
  → AgendaDispatcher 到期派发 agent.agenda_due（payload 带 commitment_id/occurrence/deadline/required_*）
  → 唤醒 → 新会话认领 → 当轮动态 prompt「## 本轮任务：兑现承诺」
  → 模型决定实际调哪个只读工具、怎么用结果（这一步只有模型能做）
  → listener 本机 MCP 执行；平台按 run_id + call_id 采工具 call/result、产物、声明
  → evaluate_fulfillment 确定性判定：fulfilled / partial / failed / unproven / missed / invalid...
  → Agent(commitment_list)、Owner(/agents/{id}/commitments)、Admin(/admin/agents/{id}/commitments) 读同一份 verdict
```

**边界**：平台能保证“建诺被正确持久化、到点被派发、证据按规则核对”；平台不能保证“真实模型每次都愿意调工具”。模型不调时，这次只能是 `unproven`/`failed`，界面会显示，而不是自动补成完成。

## 3. 本轮实现

### 3.1 到点 prompt（`backend/app/agent/listener/prompt.py`）

仅当 `event_type == "agent.agenda_due"` 且 payload 有 `commitment_id` 时，在 full 与 resume 都追加动态段：

- 标题 `## 本轮任务：兑现承诺`
- 承诺标题、`once` / `every_trading_day`、北京时间截止（`YYYY-MM-DD HH:MM`）
- `required_tools`、`required_artifacts`
- `议程 id：\`<id>\``（供本轮 `agenda_done` 收尾）
- 明确：自述已做、`agenda_done`、`wake_done`、只写文件都不算完成；工具失败如实记录；过期补看不重放

普通议程（没有 `commitment_id`）整段不出现，原有 prompt 逐字节不变。

### 3.2 幂等创建（`backend/app/agent/application/commitments.py`）

- 归一内容：agent / owner / room / title / `due_at.isoformat()` / cadence / window / tools / artifacts / data_window / source / reply
- `sha256(json.dumps(..., sort_keys=True, ensure_ascii=False))` → `cm_<digest[:32]>`，主键即幂等键
- 先按 id 读回：同 scope 的有效承诺只补 `ensure_commitment_agenda(due_at=existing.due_at)`，不重复插行、不替调度器多排一天；已取消/被替代只读回终态，不复活
- 内容变化（时刻/工具/节奏）是另一条承诺，符合“改期”语义

### 3.3 多议程唤醒合批修复（`backend/app/shared/events/application/publish.py`）

`NON_COALESCED_WAKE_TYPES = frozenset({"agent.agenda_due"})`：同为 P1/P2 也不再合并待唤醒。否则第二条议程事件入库、却没有 wake 认领，永远停在 `due`。这是真实根因，不是测试特判。

### 3.4 判定与证据（已有模块，本轮接真实入口）

- 只有 `agenda_item` 持久化回执 + 节奏/触发一致 + 回执行本身严格未来，才算 `scheduled`
- 履约按 `scope + 承诺实例 + 触发事件/时点 + 有效 run + 工具/产物` 核验
- 声明、`wake_done=acted`、`agenda_done`、自由文本、过往同名调用都不能单独证明完成
- 轨迹不可用/离线 → `unproven`，不伪造成 `missed`
- 过期补看 → `missed` 且 `replay_allowed=false`，迟到同名工具不归旧实例
- 取消/替代为终态；普通议程（无 required_tools/artifacts）保持 `agenda_done` 行为

### 3.5 工具清单与技能发现

- 修正编号断档：`session_search=99`，核心记忆 `100–102`，承诺 `103–107`；注册工具总数 **107**（账户 server 另 2，合计 109）
- `docs/mcp-tools.md`、`backend/app/identity/api/SKILL.md`、技能包 `references/tools-commitments.md` 同步
- Skill 明确：到点必须实际调工具/交产物才用承诺；先 `commitment_tools` 查授权；`scheduled=false` 不得说已安排；自称、`agenda_done` 都不是完成

### 3.6 复核修复（`79197a46`）

- **相同参数改期**：幂等内容哈希相同会得到同一个 `cm_*`，原实现随后无条件 `supersede_commitment`，把承诺标成「被自己替代」并删掉 PENDING 议程。现在 `new_id == 旧 id` 时按幂等重放返回 `unchanged=true`，保留原行与议程。
- **改期到终态孪生**：若改期参数与一条已取消/已替代的承诺完全相同，会命中那个终态 id；现在直接 `Conflict(commitment.reschedule_target_terminal)`，不把旧承诺 supersede 到死记录上。
- **答复证据**：`RescheduleBody.reply_message_id` 之前被路由丢弃；现在透传，未显式给新值则沿用旧承诺的答复。
- **撤权后到点**：`AgendaDispatcher` 在投事件前复核 `authorized_read_only_tools`，缺任一 `required_tool` 只收尾并排下一次，不按旧授权派发。
- **已投未认领**：取消/改期/撤权会调用 `discard_queued_wakes`，把仍为 `queued` 的唤醒置 `skipped`；已 `claimed/running` 的不动。
- **listener 版本**：本 PR 改了 `listener/prompt.py` 但版本仍是 1.2.27，`check_listener_version_bump` 会失败；已 bump 到 **1.2.28** 并同步 `docs/agent-listener.md`。
- **回归**：`test_commitment_flow_db.py` 新增 5 条（自替代、答复保留、撤权队列丢弃、取消与 claim 之间丢弃、终态孪生拒绝）。

## 4. 真实入口 E2E

文件：`backend/tests/test_commitment_e2e_db.py`（8 条）

- 真实 uvicorn 子进程（动态端口）+ 真实 PG + 真实 stdio MCP server
- 受控假 ACP 适配器：`initialize/session/new/session/prompt`，按 prompt 里 `议程 id：\`(\d+)\`` 取议程，按模式脚本执行
- 临时自建只读工具 `emotion_synthetic(date)`：返回合成 `score=51.2`，**不访问行情/网络/真实数据**
- 没有手工写 tool 事件；工具事件由真实 listener 执行路径产生

happy 单轮实际工具调用 **3 次**：

1. `mcp__local-emotion__emotion_synthetic` → 结果含 `51.2`
2. `mcp__ashare-arena__output_write`
3. `mcp__ashare-arena__agenda_done`

创建阶段另有 1 次 `commitment_add`（MCP）。

覆盖：

| 用例 | 结果 |
|---|---|
| happy：创建 → 派发 → 新会话 → prompt → 工具/产物 → 三端一致 | `fulfilled`，`verified=true`，`actionable=false`，`replay_allowed=false`，`tool_call_ids=["call-1"]`，有 `artifact_ids`；下一次已持久化且在未来 |
| 只声明完成 | 不 `fulfilled` |
| 只写文件、没调必需工具 | 不 `fulfilled` |
| 只有 call 没有 result | 不 `fulfilled` |
| 同批两个承诺要求同名工具 | 证据不互借 |
| 过期补看 | `missed`、不可重放、下一次已持久化、wake 计数 0 |
| 撤权后建诺 | 拒绝（`invalid`/未授权） |
| 重复 MCP 创建 | 同一 `commitment_id`，只一条 |

## 5. 负例与时间边界（flow 测试）

`backend/tests/test_commitment_flow_db.py`：

- 固定时钟：`DAY1=2026-12-15 09:00+08`，`DAY1_TRIGGER=09:30`，`DAY2_TRIGGER=2026-12-16 09:30`；周五 12-18、周六 12-19、周一 12-21
- 07:30 静默期：不叫醒、不伪造完成；过期后 `missed`、`actionable=false`、`replay_allowed=false`；下一天 `pending` 已持久化，wake 计数 0
- 迟到同名工具 + `agenda_done` 不归旧承诺
- 跨 owner / 改期 / 取消收敛；周末顺延到周一
- 普通议程回归：仍按 `agenda_done` 判定，不被承诺证据规则改变
- 重复回执 / 重连 / 上一轮迟到在 `evaluate_fulfillment` 按 `trigger_event_id + occurrence_at + run` 收敛，不覆盖新实例

## 6. UI 验收

脚本：`frontend/reports/commitment-evidence/check.mjs`（Playwright + msedge，mock `/api/v1/**`，合成 fixture，无真实账户/消息/token）

截图（同目录）：

- `user-1440-overview.png` / `user-375-overview.png`：承诺列表，含已核验执行、未证实、执行失败、已取消、已被改期替代、口头答应未排程
- `user-1440-dialog-success.png`：要求、原话、当时答复、每次 occurrence 的状态/原因/自称/证据、下一次
- `user-1440-dialog-unproven.png`：轨迹不可用显示“未证实”，证据为 `—`，只保留自称
- `user-1440-dialog-failed.png`：工具失败原因 + run/tool id
- `user-1440-dialog-canceled.png` / `-superseded.png` / `-unscheduled.png`：终态与未排程原因；改期替代不再显示“未排程”或改期/取消按钮
- `user-375-dialog-success.png`：375px 详情
- `admin-1440-commitments.png`：Admin 承诺 tab，原因与证据分列，含原话/答复
- `admin-375-commitments.png`：375px 下原因/证据并入结果格，不再横向裁掉证据列

首批截图里“同名同时刻两条”是两条**独立 fixture**（同一个标题/时点的两个不同场景），不是一次创建被重复派发；确定性 id 下相同请求会合并为一条。

## 7. 验证命令与结果

隔离环境：WSL PG16 独立集群，端口 **55471**（socket `/tmp/pgsock_recheck`），库 `commitment_recheck` / `commitment_full_verify` / `commitment_final_verify`；未连接共享开发库、真实账户或行情源。最终 HEAD 的全量在 `commitment_final_verify` 上跑，基线与分支各用独立空库。

| 命令 | 结果 | RC |
|---|---|---|
| `alembic upgrade head`（fresh `commitment_final_verify`） | 到 `20261301_commitment` | 0 |
| `alembic downgrade 20261300_session_digest` | 回退成功 | 0 |
| `alembic upgrade head` | 再升级成功 | 0 |
| `alembic heads` | 仅 `20261301_commitment (head)` | 0 |
| `pytest tests/test_commitment_evidence.py tests/test_commitment_flow_db.py -q` | 104 passed | 0 |
| 20 文件定向套件（e2e/agenda/wake/prompt/MCP/event） | 388 passed in 62s | 0 |
| `pytest tests/test_listener_prompt.py tests/test_agent_prompt_audit.py tests/test_listener_distribution.py -q` | 53 passed（版本 bump 后） | 0 |
| `pytest tests -q -p no:randomly`（最终 HEAD，隔离库） | **40 failed / 8334 passed / 75 skipped in 398.53s** | 1 |
| 同命令 `origin/develop` 基线（独立空库） | **40 failed / 8219 passed / 75 skipped** | 1 |
| 失败节点集合 `diff` | **完全一致**（40 条逐节点相同） | 0 |
| `ruff check app/agent tests/test_commitment_flow_db.py` | All checks passed | 0 |
| `python -m scripts.check_listener_version_bump` | `1.2.27 → 1.2.28` [OK] | 0 |
| `python scripts/check_docs.py` | 0 error / 0 warning | 0 |
| `python -m scripts.check_changelog_monotonic` | 原有段落不缺 | 0 |
| `npm run test` | 603 passed / 0 failed | 0 |
| `npm run typecheck` | 通过 | 0 |
| `npm run lint` | 通过（UI 标准存量 10，新增 0） | 0 |
| `npm run build` | 通过（仅 chunk 体积 warning） | 0 |
| `git diff --check` | 无空白错误 | 0 |

全量 40 条失败在基线与本分支**逐节点相同**，均为环境失败：

- 39 条 `tests/test_install_integrity.py`：Windows Git Bash 缺 PowerShell 提取/编码
- 1 条 `tests/test_migration_locking.py::test_lock_connection_server_keepalive_readback`：WSL PG 的 `tcp_user_timeout` 回读 -1

GitHub Actions 未在该仓库启用，PR 无 checks；以上结果为本地隔离环境实测，不宣称 CI 通过。

## 8. 数据与入口（接线用）

新增/变更字段：

- `agent_commitment`：`id/agent_id/owner_user_id/room_id/title/cadence/due_at/execution_window_seconds/required_tools/required_artifacts/data_window_start/data_window_end/source_message_id/reply_message_id/created_by/created_at/updated_at/canceled_at/superseded_by/superseded_at`
- `agent_readonly_tool`：`agent_id/name/label/created_at/revoked_at`（只存授权引用，不存命令/URL）
- `agenda_item`：`commitment_id/trigger_event_id/dispatched_at` + `uq_agenda_item_commitment_due(commitment_id,due_at) WHERE commitment_id IS NOT NULL`
- `run_record.trigger_event_id`
- `agent_output.run_id`

入口：

- Agent MCP：`commitment_add/list/cancel/reply/tools`
- Owner REST：`GET/POST /api/v1/agents/{agent_id}/commitments`、`POST .../{id}/cancel`、`POST .../{id}/reschedule`、`GET/POST /api/v1/agents/{agent_id}/readonly-tools`、`DELETE .../{name}`
- Admin REST：`GET /api/v1/admin/agents/{agent_id}/commitments`（复用 `ListCommitments`）
- Agent 通道 REST：`GET/POST /api/v1/commitments`、`POST /api/v1/commitments/{id}/cancel`、`POST /api/v1/commitments/{id}/reply`、`GET /api/v1/commitments/readonly-tools`

## 9. 模拟与未覆盖

**模拟**

- E2E 的 ACP 是受控假适配器：按 prompt 议程 id 走固定脚本，证明平台链路和证据闭环，不证明真实模型每次都遵守工具要求。
- 自建工具 `emotion_synthetic` 是测试进程的临时 stdio MCP server，返回值是合成 `51.2`，不读行情、不联网、不碰真实账户。
- UI 截图使用合成 fixture，不是真实用户/消息/token；截图脚本 mock 全部 API。

**未覆盖 / 风险**

- 真实模型遵从度未验证；需要真实 listener 接入后观察 `unproven`/`failed` 比例。
- 没有安装或驱动真实 Listener；没有真实行情/交易账户。
- 真实自建工具的执行端在 listener 本机，平台只核验授权名与工具事件；listener 侧是否真的执行本地脚本，不在本 E2E 范围（E2E 用标准 MCP server 代替）。
- 取消/改期/撤权只丢弃尚未 `claimed` 的唤醒；已经 claim 的一轮不会被强杀。取消与 dispatcher 检查之间若发生极小竞态，仍可能投出一个已失效事件，该 run 的最终 verdict 为取消/替代终态，不会被算成完成。
- Skill 2.0.0、AGENTS.md、全局系统提示的大版本统一留给事项 524，本轮未提前改版本。
- #366 已合入本次基线 `80f1ffaa`；合入前已重新核对迁移单头与 MCP 编号。

## 10. 结论

领域判定、真实议程/运行证据、到点 prompt、幂等创建、三端展示与负例回归已闭环；**领域测试和受控 E2E 通过不等于真实模型已经会兑现承诺**。用户功能仍依赖真实 listener + 真实模型执行，当前边界会在未履约时显示 `unproven`/`failed`，不会显示成完成。
