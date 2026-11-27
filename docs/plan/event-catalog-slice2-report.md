---
title: 交付报告 — 身份域派发断链 + 严重度对齐（item 288 片2）
aliases: [288 片2 报告]
status: draft
updated: 2026-11-28
tags: [doc/plan, domain/events]
code_anchor: []
---

# item 288 片2 交付报告

> 依据：`docs/design/event-catalog-audit.md` §2.3 / §4.2 / §7。片1（删 9 死事件 + 双投治理）已在 `32eb41b` 合入 `develop`。
> 分支基于 `origin/develop`（32eb41b）。**未提交、未推送、未开 PR**，等 owner 收口。

## 0. 一句话结论

身份域四个事件改走「仓储上的 `emit`（= `PublishEvent`）」后，改配置 / 停启 / 解绑**才第一次真正叫醒 agent**；但 `agent.deleted` 即使改成 emit 也**进不了 `wake_queue`**——同事务的 `purge_runtime` 会把它清掉，而 listener 的下线信号本来就是下一次轮询的 401。这个限制不是本片能消掉的，已在代码与文档里写明，不再假装它是通的。

## 1. P1：四处派发断链各怎么修的

根因不是「忘了发事件」，是**用错了投递入口**：

- `EventStorePort.append`（`backend/app/shared/events/infrastructure/sql_store.py:290-320`）只做 `INSERT ... ON CONFLICT (dedupe_key) DO NOTHING`；
- 匹配订阅 → 写 `wake_queue` → 跑旁路钩子全在 `PublishEvent.execute`（`backend/app/shared/events/application/publish.py`）里；
- 身份域四处全走 `append`，于是「只有落库、没有派发」。比赛域一直是对的（`backend/app/competition/infrastructure/sql_repository.py:350-355` 的 `repo.emit` 包了 `PublishEvent`），本片照它写。

### 1.1 新增 `emit`（`identity` 域）

- `backend/app/identity/domain/ports.py`：`async def emit(self, event: NewEvent) -> bool`，docstring 写明与 `append` 的语义差别。
- `backend/app/identity/infrastructure/sql_repository.py`：

```python
async def emit(self, event: NewEvent) -> bool:
    receipt = await PublishEvent(SqlEventStore(self.session)).execute(event, commit=False)
    return receipt.created
```

`commit=False` 是刻意的：store 用仓储自己的 session，事件与业务写入同一事务，提交由调用方收口。已验证 `publish.py` / `sql_store.py` 都不 import `identity`，无循环 import。

### 1.2 四处改造（`backend/app/identity/application/agents.py`）

| 事件 | 用例 | 之前 | 现在 |
|---|---|---|---|
| `agent.config_changed` | `UpdateAgentProfile` | `self.events.append(event)` | `await self.repo.emit(event)` |
| `agent.status_changed` | `SetAgentStatus` | `self.events.append(NewEvent(...))` | `await self.repo.emit(NewEvent(...))` |
| `agent.unbound` | `UnbindEngine` | 同上 | 同上 |
| `agent.deleted` | `DeleteAgent` | 同上 | 同上 |

三个用例因此不再需要 `events: EventStorePort` 字段；`identity/application/users.py`（`SetMyAgentStatus` 透传）与 `identity/api/user_routes.py` 的 4 个构造点同步收窄。`CreateAgent` 仍持 `EventStorePort`——它要用 `upsert_policy`。

### 1.3 顺带修掉第二层断链：origin 写成 agent 自激

`matching.is_reflow`（`backend/app/shared/events/domain/matching.py:73-79`）把 `origin == "agent:{自己的 id}"` 且 60 秒内的事件判为回灌，**不给同一个 agent 派唤醒**。`status_changed` / `unbound` / `deleted` 三处原本就写 `origin=f"agent:{agent_id}"`，所以只改 emit 的话这三条仍然一条唤醒都投不出去（改了等于没改）。

改法：新增 `_actor_origin(agent)` → `"owner"` / `user:{owner_user_id}`，三处统一用它。`UpdateAgentProfile` 早就写对了并留了注释（「不能写 `agent:{id}`：那是 agent 自己的副作用」），本片只是把同类三处拉齐。权限不受影响：`SessionAccess.for_origin` 只对字面量 `"owner"` 给 FULL，`user:{id}` 与原来的 `agent:{id}` 同为 HELD。

### 1.4 `DeleteAgent`：先发后清

审计 §2.3 指出的顺序问题是 `purge_runtime`（删 `wake_policy` / `wake_queue`）→ append → commit。现在：

```
查在途（只读） → 吊销 apikey + 解绑引擎（写） → purge.inspect → mode
→ repo.emit(agent.deleted)            # 先发
→ 软删 / 硬删（purge_owned + hard_delete）
→ purge_runtime                        # 后清
→ commit
```

理由：放到 `purge_runtime` 之后，订阅行已经没了，`PublishEvent` 匹配不到任何 policy；放到硬删之后，旁路钩子连 agent 行都查不到。payload / dedupe_key / origin 语义都保持（origin 按 1.3 改）。

**诚实的限制**：即使改成先发后清，`agent.deleted` 的唤醒行仍然进不了 `wake_queue`——同一事务里紧接着的 `purge_runtime` 会把它删掉，提交时净效果为零。而且更根本的是 `shared/events/api/routes.py` 的 `_awake()` 要求 `agent.status is ACTIVE`，删除后 status=disabled，SSE 与 claim 双关门。listener 真正的下线信号是**下一次轮询拿 401 自退役**（`backend/app/agent/listener/daemon.py:743-749` → `_retire`），`_run_session` 里的 `agent.deleted` 分支只是兜底。所以本片对删除的实际收益是：事件流有留痕、旁路钩子（`register_event_hook`）拿到完整输入；**不声称 listener 会因此收到唤醒**。若要真做到「删前通知」，需要单独设计直达通道或延迟清理，属另开一片。

## 2. P2：严重度对齐

| type | 目录 | 依据 |
|---|---|---|
| `market.break_board` | P0 → **P1** | 实现从第一天就按 1 发（`app/system/domain/pulse_rules.py` 的 `pool_signals` 硬写 severity=1），真库 454 行全是 1；炸板是全市场广播（不按 agent 收敛），P0 会绕过静默时段 / 唤醒笔数 / token 三闸（审计 §4.2） |
| `budget.exceeded` | P1 → **P2** | 读者是人和后台（`shared/events/api/routes.py` 注释「不指望 agent 自己读到」），P1/P2 行为等价、只差徽章 |

连带面（已确认）：
- `P0_SUBSCRIPTIONS` 8 → 7 条，`SAFETY_FLOOR = P0_SUBSCRIPTIONS` 自动跟随 → **新 agent 的默认订阅不再自动包含炸板**；存量 policy 不动。`test_identity_preset_subscriptions` 用符号而非字面量，未红。
- 前端 `frontend/src/lib/event-catalog.ts` 的 severity 镜像同步两处；`docs/event-catalog.md`（:41 / :116 / :179 / :69 标题）、`docs/cost-budget.md:71` 同步；`docs/changelog.md` 追加片2 条目。
- `docs/api-reference.md:430` 本来就写 `market.break_board`（P1），与改后一致，无需改。

## 3. 新增测试

### 3.1 `backend/tests/test_event_catalog.py`：「producer severity 必须等于目录」

- 做法：AST 静态扫全仓 `app/**/*.py` 的 `NewEvent(...)`，解析 severity 实参（常量、类属性 `Severity.P2`、`int(...)`、`self.X`），与 `EVENT_SEVERITY` 比对。用静态扫而不是跑代码，是因为 producer 散在十几个文件的三十多处、大半在 `if` 分支里，运行时覆盖不全。
- 扫描统计：**total 39 / checked 9（显式传 severity 且能静态定值）/ dynamic 6 / fallback 24（`severity=None` 交目录兜底）**。
- **白名单为空**。6 个 dynamic 点是「severity 由调用方传入」的中转函数（`publish_event` 路由、`PublishAdminEvent`、`PublishEvent`、`PulseEngine._publish`、`AgendaDispatcher`、`order_event`），列在 `_DYNAMIC_SITES` 里并断言「列表不腐化」（文档里没写、代码里也没有 → 报错）。
- `backend/app/system/domain/pulse_rules.py` 的 `pool_signals` `zb → severity=1` 硬写**不需要进白名单**：目录改后它就是 1，两者一致；该条由 `test_break_board_and_budget_exceeded_match_reality` 兜住（连 `pool_signals` 实际产出的 severity 一起断言）。
- 全仓其它 producer 没有传错 severity 的：显式字面量 7 处（`agent/application/tasks.py:124`、`tasks.py:144`、`agent/application/wake.py:139`、`wake.py:212`、`agent/application/watch_evaluator.py:155`、`trading/application/events.py:96` 等）全部与目录一致。
- 变异验证：把 `EVENT_SEVERITY['agent.agenda_due']` 临时改成 0，用例立刻指到 `app/agent/application/wake.py:AgendaDispatcher.execute:212`。

### 3.2 `backend/tests/test_identity_agent_events.py`：真库集成（3 passed）

共享 dev 库（`DATABASE_URL` 取主 checkout `backend/.env`），裸 SQL 造 agent / apikey / `wake_policy`（转全量订阅），teardown 逐表 DELETE，可重复跑。

1. `test_profile_update_dispatches_wake`：`UpdateAgentProfile` 改 `mandate.max_trades_per_day` → `agent.config_changed`（sev 2、origin `user:999152`）**且** `wake_queue` 出现该 agent 一行 `status=queued`、`priority=2`。
2. `test_status_change_dispatches_wake`：`SetAgentStatus(paused)` → 入队（priority 1）；再 `active` → 2 条事件但**仍只 1 条唤醒**（`has_pending_wake` 同类型合流）。
3. `test_delete_emits_event_but_leaves_no_wake`：`DeleteAgent` → `agent.deleted` P0 落库（payload `mode=hard`、`target_agent_id`），`wake_queue` 为空、`wake_policy` 与 agent 行均被清——正是 §1.4 那个限制的证据。

跑法（本 worktree 没有 `.venv` / `.env`，用主 checkout 的）：

```bash
cd <worktree>/backend
set -a && . /d/projects/ashare-arena/backend/.env && set +a
PYTHONIOENCODING=utf-8 /d/projects/ashare-arena/backend/.venv/Scripts/python.exe \
  -m pytest tests/test_identity_agent_events.py -q
```

## 4. 门禁原始输出

```
$ python -m ruff check app tests
All checks passed!

$ pytest tests/test_identity_agent_events.py tests/test_event_catalog.py tests/test_event_hub.py \
    tests/test_agent_lifecycle.py tests/test_agent_delete.py tests/test_agent_delete_db.py \
    tests/test_wake_orphans.py tests/test_my_agent_workspace.py tests/test_my_agent_create.py \
    tests/test_account_rules_read_path.py tests/test_held_quota_entry.py \
    tests/test_identity_preset_subscriptions.py -q
146 passed, 1 warning in 7.39s
（warning = sqlite datetime adapter 的 DeprecationWarning，与逻辑无关）

$ python scripts/check_docs.py
0 error(s), 0 warning(s)

$ python -m scripts.check_changelog_monotonic
[OK] 原有条目一段未少（顺序变化忽略）

$ python -m alembic current
20261246_catclean01 (head)          # 单头，本片无迁移
```

全仓 `pytest -q`：**3722 passed, 1 skipped, 1 failed**。唯一失败与本片无关，见下。

## 5. 遗留 / 风险（如实）

1. **`tests/test_migrations.py::test_single_head` 是片1 引入的既有失败**：它把 head 写死成 `["20261245_promptsub01"]`，而片1 的 `20261246_catclean01` 已在基线提交 `32eb41b` 里。本片未动该文件（按「不改测试断言藏失败」的规矩留着，改法就是把那一行字面量换掉）。
2. **`agent.deleted` 唤醒行的限制**（§1.4）：需要直达通道 / 延迟清理才能真正「删前通知 listener」，属另开一片。
3. **`identity` 的 `emit` 没注入 `AccountAudiencePort`**：账户受众的订阅不参与身份域事件匹配（与比赛域现状一致；身份域事件都靠 `target_agent_id` 收敛）。
4. **前端未跑 typecheck**：本 worktree 无 `node_modules`（`tsc` not found）。改动只有两个数字字面量（`0|1|2` 联合类型内），不影响类型。
5. P3（`trading.order_*` 合并）按 owner 决定不做。
