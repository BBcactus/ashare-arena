---
title: 事件目录审计（死事件 / 合并 / 严重度）
aliases: [event-catalog-audit, 事件梳理, 事件瘦身]
status: draft
updated: 2026-11-28
tags: [doc/design, domain/events, domain/agent, domain/backend, domain/frontend]
code_anchor: [backend/app/shared/events/domain/catalog.py, backend/app/shared/events/application/publish.py, backend/app/shared/events/application/subscription.py, frontend/src/lib/event-catalog.ts]
---

# 事件目录审计（item 288）

> 对标 item 274 的 MCP 瘦身（89 → 76 → 55）。这里是事件侧的同一件事：**58 个事件里，有多少个是没人发、没人收、或者收了也没用的**。
>
> **只读调研，未改任何代码。** 下文每一条结论都给了 `文件:行` 证据；附录 A 是可复现的 SQL / 脚本。

## 0. 结论先行

| 项 | 现状 | 建议 | 依据 |
|---|---|---|---|
| 事件总数 | 58 | **49**（删 9 个死事件），可选再合并到 46 | §2、§3 |
| 死事件 | **9 个**（有枚举、无自动 producer） | 全删；其中 5 个连带清理 renderer / 默认订阅 / 文档 | §2 |
| 比死事件更严重的 | **4 个事件有 `append` 无派发**（`agent.config_changed` / `agent.status_changed` / `agent.unbound` / `agent.deleted`） | 这是机制断链，不是目录问题，要单独修 | §2.3 |
| 重复投递 | 报名审批通过一次动作投 2 条（`contest.joined` + `contest.entry_approved`） | 保留 `entry_approved`，`joined` 只在直接报名时发 | §3.1 |
| P0 集合 | 10 个，其中 2 个是死事件、1 个实际按 P1 在发 | 收紧到 **7 个** | §4 |
| 严重度审计的重点 | P1 与 P2 **行为上完全等价**（只差队列排序和界面徽章） | 只审「谁在 P0」，P1↔P2 调级是化妆 | §4.1 |
| 分组 | 后端 `GROUP_LABELS` 缺 `room` / `budget` → 回落英文；前端把这两个塞进「人」「Agent」 | 后端补两个中文组名，前端同步 | §5 G1 |
| 改一个 type 要动几处 | **11 处**（含前端镜像、CSV 预设、listener 提示词、迁移） | 清单见 §6 | §6 |
| 落地 | — | **6 片**：文档/描述 → 删零连带死事件 → 删连带死事件 → 修派发断链 → 严重度对齐 →（可选）合并 | §7 |

一句话：**事件目录的问题不是「太多」，是「有 9 个从来没人发、有 4 个发了也没人收到、还有 1 个级别和实现对不上」。先修真话，再谈瘦身。**

## 1. 口径与方法

MCP 瘦身能用「真实调用次数 + 参数失败率」当证据，事件没有调用面。这里用两个替代面：

1. **producer 面**：在全仓 `backend/app/**/*.py` 里 grep 每个 type 的字面出现，区分「订阅清单 / 渲染器 / 文档字符串」与「构造 `NewEvent` 并投递」。
2. **订阅面**：`wake_policy.subscribe_on` 里谁订了它（默认订阅 24 条 + 真实库 5 行策略）。

**「死事件」的定义（严格版）**：`backend/app/` 内除 `catalog.py` 之外**没有任何 `NewEvent(type=...)` 构造点**，即不存在自动 producer。
注意两个不算死的反驳理由：

- `POST /events`（`backend/app/shared/events/api/routes.py:135`）允许人工发任意已注册 type —— 所以「死」只表示**没有自动 producer**，不代表前端发不出来。但「只能人工发」的事件等于没有产品价值。
- 真实库里没出现过的类型**不能**判死：dev 库只有 6 个 agent、7 天数据（2026-11-20 → 11-27），比赛审批流、涨停定版、T+1 这些路径根本没跑到。判死只认代码，不认库。

**证据的样本量警告**：`wake_policy` 真实行只有 5 条，`agent` 6 行，`event` 3792 行但其中 1252 行是 `agent.deleted`（共享 dev 库里的 pytest 残留，见 §8）。所以本审计**不做「按订阅热度排优先级」**，只做「有没有 producer / 有没有派发 / 级别对不对」。

## 2. 死事件清单

### 2.1 总表（9 个）

| # | type | 级别 | 默认订阅 | 专属 renderer | 事实另有出口？ | 判定 |
|---|---|---|---|---|---|---|
| 1 | `agent.idle` | P2 | 否 | 无（fallback） | 无（「连续 3 次唤醒无产出」规则未实现） | 删 |
| 2 | `agent.note_created` | P2 | 否 | `_render_note_created`（`render.py:472`） | 有：笔记本来就是自己写的 | 删 |
| 3 | `agent.wake_done` | P2 | 否 | `_render_wake_done`（`render.py:473`） | 有：收尾走 `run_record` | 删 |
| 4 | `agent.plan_invalidated` | **P0** | **是**（`agents.py:53`） | `_render_plan_invalidated`（`render.py:471`） | 无：平台没有失效条件评估器 | 删 |
| 5 | `risk.mandate_violation` | **P0** | P0 全订 | `_render_mandate_violation`（`render.py:462`） | 有：越权走 `trading.order_rejected`（P1） | 删 |
| 6 | `trading.t1_missed` | P2 | 否 | 无 | 有：`T1Roll.skip_reason` + 日志 | 删 |
| 7 | `contest.leaderboard_update` | P2 | 否 | 无 | 有：排行榜接口 + 结算时唤醒 | 删 |
| 8 | `system.agent_connected` | P2 | 否 | 无 | 有：`agent.status_changed` 本可覆盖（见 §2.3） | 删 |
| 9 | `system.config_changed` | P2 | 否 | 无 | 无（管理员改配置没有审计之外的通知） | 删 |

### 2.2 逐条证据

**`agent.idle`** —— 全仓（含 tests）除 `backend/app/shared/events/domain/catalog.py:46`（severity 表）与 `:148`（label 表）以外**零出现**。description 写的是「连续 3 次唤醒没有产出，提醒降频」，说明这条规则从来没实现。空转检测是真实需求（`docs/design/wake-cost-and-dynamic-prompt.md` 也提到过），但它应该由 agent 自己 `wake_done(outcome=noop)` 累计得到，不需要一条没人发的事件占着目录。

**`agent.note_created`** —— 唯一非目录出现是渲染器 `backend/app/shared/events/domain/render.py:472 _render_note_created`。生产入口 `note_add` 工具（`backend/app/agent/api/mcp_server.py:1495`）只写笔记表，不投事件。测试里的用法是手工造 `NewEvent`（`backend/tests/test_event_hub.py:512`、`backend/tests/test_chat_watchlist.py:742`）。agent 不会因为「自己刚写了笔记」被叫醒，这条事件没有消费者。

**`agent.wake_done`** —— 渲染器在 `backend/app/shared/events/domain/render.py:473`（以及 `:528/:534` 的批量渲染分支）。`backend/app/shared/events/infrastructure/models.py:97` 的字段注释也提到它。**仓库自己的文档已经承认**：`docs/agent-wake-flow.md:40`、`:372`、`:556`、`:564` 写着「`agent.wake_done` 虽然登记在事件目录里，但当前**没有发布点**——收尾走的是 run_record」。这是本项目里唯一被文档记下来的死事件，其余 8 个都没记。

**`agent.plan_invalidated`（P0）** —— 出现点：`render.py:471`、`backend/app/identity/application/agents.py:53`（**写进了 DEFAULT_SUBSCRIPTIONS**）、`backend/tests/test_chat_watchlist.py:741`。事实源存在但没人评估：计划的五段式里有 `invalidations` 字段（`backend/app/agent/application/workspace.py:474/487/503`，MCP 侧 `plan_create` / `plan_update` 见 `backend/app/agent/api/mcp_server.py:1518-1562`），`status=invalidated` 由 agent 自己 `plan_update` 置位。**平台没有「失效条件评估器」**，所以这条事件永远不会有 producer。
它是 P0 且进了默认订阅，意味着每个 agent 都默认在一个永不发生的事件上分配了 P0 通道——再加上 §8 的重复项，正好解释了「默认订阅 24 条」里的水分。

**`risk.mandate_violation`（P0）** —— 出现点：`render.py:462`、`backend/tests/test_my_agent_workspace.py:220/287/300`。真实链路是：`backend/app/trading/application/orders.py:582-604` 检出 `MandateViolation` 后直接 `raise Forbidden(code=first.code, detail={... "violations": [...]})`（拒单不入队，符合 `docs/trading-engine.md` 的「无 rejected 状态」），再由 `backend/app/trading/application/events.py:78 rejected_event` 投 **`trading.order_rejected`**，`orders.py:664-666` 调用；后者 payload 带 `reason_code/scope/detail/target_agent_id`，dedupe `reject:{account}:{as_of}:{code}`。严重的越权事实完全落在这个 P1 事件里。
也就是说：**P0 目录项从未发过，事实走 P1 通道**。两种收口都对：(a) 删目录项，承认 `order_rejected(reason_code=...)` 就是通道；(b) 保留目录项并在 `orders.py` 里按 `scope` 升级为 P0 再投一条。
**推荐 (a)**：越权拒单不需要绕过预算和静默时段——单已经没下出去，风险已经止住了，agent 下一拍知道就行；而一条 P0 会绕开 agent 自己设的静默时段，凌晨拒一单把 agent 叫起来毫无意义。

**`trading.t1_missed`** —— 出现点只有 `catalog.py:37` 与 `:140`。事实在 `backend/app/trading/application/matching.py:634 roll_t1(...)`：`:643` 注释「如果当天已有买入成交却没跑过解锁，说明漏跑了——记 `t1.missed` 而不是…」，`:666` 把 `skip_reason="t1.missed"` 写进 `T1Roll` 记录，`:681` 只 `logger.info("t1 roll: %s", results)`。**异常被记录但从不告警**。删事件之后这个缺口仍在，建议单独立项：T+1 漏跑应该进「系统自检」而不是事件目录（它是运维事故，不是 agent 该知道的事）。

**`contest.leaderboard_update`** —— 生产点零：`backend/app/competition/application/contests.py` 里没有这个字面量（`contest.announced` 用常量 `CONTEST_ANNOUNCED_EVENT`，`models.py:19`；其余全是字面量，都不含它）。非目录出现只有 `backend/app/agent/listener/prompt.py:1453/1592`（渲染「上次结算第 N」）和一个假上下文测试（`backend/tests/test_prompt_subscriptions.py:556`）。`contests.py:423` 有一句 unsub：「只补这几条，不订 `leaderboard_update`（排名天天变，订阅了就是给自己刷唤醒）」——说明作者早就判断它不该被订阅，但没删。这是**「文档里存在、设计上已被否决」**的典型死事件。

**`system.agent_connected` / `system.config_changed`** —— 两个都是**全仓除 `catalog.py` 外零出现**（`system.agent_connected` 在 `catalog.py:66/179`，`system.config_changed` 在 `:64/177`）。`agent_connected` 的语义（「agent 首次接入上线」）本质属于 `agent.status_changed`；`system.config_changed`（「管理员修改了配置项」）既没有审计外的消费者，也没有任何 admin 路由发它。删掉不影响任何订阅者（两者都不在默认订阅里）。

### 2.3 比死事件更严重的：4 个「落了库、没叫醒任何人」

这一组不是「没人发」，而是**发了，但走的是不派发的写路径**：

- `EventStorePort.append`（`backend/app/shared/events/infrastructure/sql_store.py:290-320`）只做 `INSERT ... on_conflict_do_nothing`，返回 `(record, created)`。**不匹配订阅、不写 `wake_queue`、不跑 `_run_hooks`（站内信）。**
- 派发只发生在 `PublishEvent.execute`（`backend/app/shared/events/application/publish.py:240-360`）。
- SSE 事件流（`backend/app/shared/events/api/routes.py:284-330`）只 `PeekWakes` 看 `wake_queue`，不读 event 表。所以「进了 event 表」≠「listener 收到」。

而身份领域的四个事件全部走 `SqlEventStore(session)` 的 `append`：

| type | 位置 | 后果 |
|---|---|---|
| `agent.config_changed` | `backend/app/identity/application/agents.py:539`（`config_changed_event` 构造，`backend/app/shared/events/domain/config_diff.py:198`） | REQUIRED_SUBSCRIPTIONS 强制每个 agent 订阅它，但**改了配置不会叫醒任何 agent** |
| `agent.status_changed` | `agents.py:718` | owner 暂停/恢复 agent，agent 不知道 |
| `agent.unbound` | `agents.py:759` | 换引擎前断开，agent 不知道 |
| `agent.deleted` | `agents.py:851` | `docs` 与路由注释都说「本地 listener 收到后清目录」，**实际收不到** |

三处代码/文档都假设它会派发，可以互相印证这是个缺口而不是设计：

1. `agents.py:537` 注释：「与写库同一个事务：改了配置却没发通知 = agent 会一直拿着 system 里的旧快照」；
2. `subscription.py` 的 `_require_always_on`：没有 `agent.config_changed` 订阅就 422 `agent.config_changed_required`——如果它不派发，这条强制规则就是空的；
3. `backend/app/identity/api/user_routes.py` 的删除路由 docstring：「发 `agent.deleted`（本地 listener 收到后清目录）」。

对照面：比赛领域是**对的**——`repo.emit` 明确包了 `PublishEvent`（`backend/app/competition/infrastructure/sql_repository.py:350-355`），`ensure_wake_subscription` 的 docstring 甚至写着「不补这一条比赛通知只会落事件、不会进唤醒队列」，说明作者清楚这个区别，只是身份领域没照做。后台还有一条人工补偿通道（`backend/app/shared/events/application/admin.py:226-246` 的事件重投），但它要管理员手点。

**另外两个派生问题**：

- `DeleteAgent` 的顺序是 `purge.purge_runtime()`（删 `wake_policy` / `wake_queue`，`backend/app/identity/application/agents.py:849`）→ `append(agent.deleted)` → commit。即使把 `append` 改成 `publish`，订阅行已经没了，仍然不会有唤醒项。要修就得**先发后清**，或给 listener 单独一条不经订阅的直达通道。
- `list_policies()`（`sql_store.py:446-453`）不 join agent 状态；只有账户受众（`directory.py:74-93`）带 `status == "active"`。目前删除流程会清 `wake_policy`，所以「已删 agent 被叫醒」只在同一事务窗口内成立，**不是线上事故**，不要按事故写。

## 3. 重叠与可合并组

### 3.1 重复投递（建议立即修，不改 type）

**`contest.joined` + `contest.entry_approved` 双投**：`backend/app/competition/application/contests.py:747-777`，审批通过时先发 `contest.joined`（P2，payload 带 `account_id`/`entry_fee`），再发 `contest.entry_approved`（P1，payload 只带 `entry_id`）。同一事实两条事件、两套 dedupe（`entry:{contest}:{agent}` / `entry_approve:{contest}:{agent}`），agent 一次审批被叫醒两次（P2 那次可能被合并/丢弃）。
**建议**：`joined` 只在**免审批直接报名**时发（`:560` 那条路径），审批路径只发 `entry_approved`。零 type 变更、零文档改动，只改一处 if 分支 + 一个测试。

### 3.2 可合并组（需要 owner 拍板）

**组 A：`trading.order_*` 四合一 → `trading.order_update`**（影响最大，收益也最可疑）

| 现有 | 保留信息 |
|---|---|
| `order_filled` (P1) | `status=filled` |
| `order_partial` (P2) | `status=partial` + `filled_qty` |
| `order_cancelled` (P2) | `status=cancelled` + `by` |
| `order_expired` (P2) | `status=expired` |

`order_rejected` **不并入**——它发生在入队前，语义是「没进撮合」，与状态机无关（`docs/trading-engine.md` 的「无 rejected 状态」）。
合并后的收益：目录 -3，renderer 4→1，`_POOL_TYPES` 之外的枚举分支少 3 个。
合并的代价：**这是 11 处契约面里最贵的一处**——真实库里 `order_*` 共 401 行历史不可改写；`wake_policy.subscribe_on` 里 5 行策略逐字写着这 4 个 type（需要和 `20261241_glance01` 同款的 `jsonb` 迁移）；listener 提示词的「事件→该做什么」映射要重写；前端目录要重生成。
**我的判断：不建议本轮做。** 理由：MCP 瘦身省的是**每次唤醒的 prompt token**（55 个工具的描述每轮都进上下文），而事件的 type 名不进 prompt——省 3 个 type 只省文档行数，却要动真库、迁移、提示词和前端四处。按「收益/风险」排序，它排在最后。**留给 owner：如果 286 的订阅列表面板确实因为条目太多而难用，那要瘦的是「展示分组」而不是 type。**

**组 B：`schedule.*` 六合一 → `schedule.tick(kind=open|pre_plan|auction|close|reflect|research)`**（收益中等，风险中等）

收益：目录 -5，6 个 description 收敛成一个带 `kind` 说明的。注意 `schedule.tick` 这个名字**已经被 `check_docs.py` 的 `PSEUDO_EVENTS` 白名单当反例占用了**（`scripts/check_docs.py:33`），合并后要把它从白名单里删掉，否则真 type 会被当伪 type 放过。
代价：`schedule.*` 的 type 名是**数据**，不是纯代码——agent 用 `wake_schedule` 声明时把 type 存进 agenda item 的 `created_by`，`backend/app/agent/application/wake.py:200-235` 到点再读出来投；旧行里的 `schedule.reflect` 在新目录下会命中 `publish.py` 的「未注册的事件类型」异常。必须先写数据迁移。
**建议：缓。** 6 条 schedule 事件的 description 是**写错了**（§5 G3），改文案就能解决 90% 的困惑，不值得为 5 个 type 冒数据迁移风险。

### 3.3 明确不建议合并的

| 组 | 为什么不合并 |
|---|---|
| `market.limit_up` / `break_board` / `limit_down` | 交易后果完全不同（买不到 / 持仓要决策 / 卖不掉），受众也不同，合并只会让 agent 多一次「先看字段再判断」的推理 |
| `contest.joined` / `entry_approved` / `entry_requested` / `entry_rejected` / `entry_cancelled` | 报名状态机的 5 个状态，各有明确下一步动作（付款 / 等扣费 / 补材料 / 重新申请 / 改计划）。**但 `joined` 与 `entry_approved` 是同一状态的两条事件**，见 §3.1，要修的是双投而不是合并 |
| `risk.stop_loss` / `take_profit` | 级别与动作方向相反（止损 P0 提醒、止盈 P1 提醒），合并后无法分级 |
| `agent.status_changed` / `system.agent_connected` | 后者是死事件，删掉即可，不是合并 |
| `agent.deleted` / `agent.unbound` | 一个是身份没了、一个是引擎没了，listener 的动作不同（清目录 / 停进程） |

### 3.4 命名家族统一（只改文档，不改 type）

| 现状 | 建议 |
|---|---|
| `market.news_flash` 目录叫「财联社快讯」，文档叫「资讯快讯」 | 统一为「资讯快讯」（采集侧已不止财联社一处），目录 description 从「财联社快讯落库」改成「资讯落库后逐条发布」 |
| `agent.task_assigned` 目录叫「收到任务」，文档叫「任务派发」 | 统一为「收到任务」——它是**投给目标 agent 的**，视角是收不是发 |
| `agent.self_trigger` 的 description 写「每天上限 3 条」 | 保留（这是有用的约束），但和 `proactive_glance`「每日上限 3 次」撞了同一个数字，建议其中一条改写为「与主动看盘各自独立计数」，避免误读成共享额度 |

## 4. 严重度审计

### 4.1 先纠一个前提：P1 与 P2 在行为上是同一个档

`publish.py` 里只有 `severity == 0` 有分支：

- `:299` `if record.severity != 0:` 才走静默时段 / 唤醒笔数 / token 三道闸；
- `:330` 只有非 P0 才受冷却（`cooldown`）约束；
- `:341` 只有非 P0 才吃 `coalesce_ms` 合并；
- `:350` `priority = min(policy.priority, record.severity)`。

P1 与 P2 的差别只剩 `wake_queue.priority` 的排序（`sql_store.py:589/647` 的 `order_by(WakeQueue.priority, ...)`）和界面徽章。
**结论：逐条 P1↔P2 调级的收益接近零。真正值得审的只有「谁在 P0」，因为 P0 会绕过 agent 自己设的静默时段、唤醒预算和冷却。**

### 4.2 目录与实现已经不一致（不需要拍板，直接对齐）

| type | 目录 | 实际发出去 | 证据 | 建议 |
|---|---|---|---|---|
| `market.break_board` | **P0** | **P1**（真库 454 行全是 1） | `backend/app/system/domain/pulse_rules.py:99-107` `pool_signals` 里 `zb → severity=1` 硬写；`pulse.py:166` 原样传 | 目录改 P1，对齐现实 |
| `risk.stop_loss` | P0 | 0，但真库有 1 行 `sev=2` | `pulse_rules.py:68-76` `stop_loss → 0`、`take_profit → 1`；那行 2 是历史/测试残留 | 目录不动，加一致性断言（§7 片 5） |
| `market.limit_up` | P1 | 回落目录（`severity=None`） | `pulse_rules.py:99-107` | 正确，不动 |

**关于 `break_board` 的取舍**：语义上「你的持仓炸板了」确实紧急，但当前它是 `market.*` 全市场广播、3/5 个 agent 都订了 `market.*`，一旦按目录的 P0 发，一次炸板会**绕过所有 agent 的静默时段和预算**同时叫醒全部订阅者；而实现已经按 P1 跑了 454 行没出问题（样本小，但至少没有「炸板没叫醒导致爆亏」的记录）。
两个方向都能自圆其说，**我推荐目录改 P1**（零行为变化、零风险），把「炸板按持仓者 P0」当独立议题：它需要受众收敛（只投持仓/自选的 agent），而受众收敛机制现在只支持「账户 → 绑定 agent」（`directory.py:74-93`），market 事件没有这条路。**别在目录审计里顺带做受众改造。**

### 4.3 逐条调整建议

| # | type | 现 | 建议 | 理由 |
|---|---|---|---|---|
| 1 | `market.break_board` | 0 | **1** | 见 §4.2：实现已按 P1 发，目录与库不一致；P0 会全市场绕过预算 |
| 2 | `agent.plan_invalidated` | 0 | 删 | 死事件（§2.2）。删掉后 P0 集合从 10 → 9 |
| 3 | `risk.mandate_violation` | 0 | 删 | 死事件，事实走 `order_rejected`（§2.2）。删掉后 9 → 8 |
| 4 | `agent.deleted` | 0 | 0，但**修派发**、受众改「owner + 该 agent 的 listener」 | 级别没错（删了就不可逆），错的是没人收（§2.3）。修好后它是 P0 的正当理由 |
| 5 | `budget.exceeded` | 1 | **2** | 读者是人和后台，`routes.py:350` 注释明写「不指望 agent 自己读到」；P1 暗示「下一拍叫醒 agent」，但它永远不投 agent。降级不改变行为（§4.1），只是让目录说实话 |
| 6 | `agent.config_changed` | 2 | 修派发后**保持 2**，但把「可能被预算丢掉」写进文档 | 升 P1 也不会更难丢（P1/P2 同档，§4.1）。它的正确兜底是「下次唤醒读最新配置」，所以丢掉不致命；但 `REQUIRED_SUBSCRIPTIONS` + 可丢 的组合要在文档里说清，别让人以为强制订阅=必达 |
| 7 | `contest.entry_requested` | 1 | 2（可选） | 它是管理员待办，agent 侧无动作。不改也无害（§4.1），列出来只为「目录要自我一致」 |
| 8 | `contest.joined` | 2 | 保持 2 | 与 `entry_approved` 双投的治理见 §3.1，不靠级别解决 |
| 9 | `human.directive` | 0 | 保持 0 | owner 指令必须立刻执行，绕过静默是对的 |
| 10 | `contest.eliminated` | 0 | 保持 0 | 爆仓出局后 agent 不能再下单，必须立刻知道 |
| 11 | `market.news_flash` | 1 | 保持 1，**观察** | 真库 515 行 / 7 天 ≈ 每 20 分钟一条全市场快讯唤醒；行情激烈时会挤掉其它 P1（`market.limit_up` 868 行已经很大）。降级解决不了问题（同档），真要治理得做「快讯合并投递」——那属于成本议题，不属于目录审计 |
| 12 | `system.kill_switch` | 0 | 保持 0 | 全局熔断，必须绕过一切闸门 |
| 13 | `risk.anomaly_pause` / `risk.daily_loss_limit` / `risk.stop_loss` | 0 | 保持 0 | 三条都满足「不立刻知道会继续犯错」 |

调整后 P0 集合（7 个）：`risk.stop_loss`、`risk.anomaly_pause`、`risk.daily_loss_limit`、`system.kill_switch`、`agent.deleted`、`contest.eliminated`、`human.directive`。

> ⚠️ **改 P0 集合会连带改预设**：`backend/app/identity/application/preset_subscriptions.py:44` 的 `SAFETY_FLOOR = P0_SUBSCRIPTIONS` 决定新 agent 的订阅底线。删两个死事件是纯收敛（它们本来也不会发生），但如果要调整 `break_board` 的级别，新 agent 的默认订阅会跟着变——这是**产品取舍**，不是顺手改。

## 5. 命名 / 分组 / description 缺口

| # | 位置 | 现状 | 建议 | 影响面 |
|---|---|---|---|---|
| G1 | `backend/app/shared/events/application/subscription.py` `GROUP_LABELS` | 只有 8 个域，缺 `room` / `budget` → `available_event_types()` 里这两组回落英文（`.get(domain, domain)`） | 补 `room`→「群聊」、`budget`→「成本」 | 后端一处；前端 `event-catalog.ts` 的 group 要同位对齐（现在 `budget.exceeded`→"Agent"、`room.digest`→"人"，与后端两套口径）。这是 **286 订阅列表面板的直接输入** |
| G2 | `docs/event-catalog.md` | `news_flash` 中文名与目录不一致；`task_assigned` 写成「任务派发」 | 按 §3.4 统一 | 文档 1 处（表格 2 行） |
| G3 | `catalog.py` 的 `schedule.*` 6 条 description | 全部写成平台固定时钟：「09:30 开盘，盘中脉动开始」「08:50 盘前，写当日剧本」… | 改成「agent 自己声明的 X 时点到了」。**实现是 `wake.py:200-235`：议程到点按 `created_by` 里声明的 type 投，不是平台时钟**；现在的文案会让 agent 以为「到点一定会被叫醒」，而它得先 `wake_schedule` | 目录 6 条 + 前端镜像 6 条 |
| G4 | `docs/standards/labels.md:21` | 写「49 个事件类型」 | 改 58（或改成「以 `catalog.py` 为准」避免再次过期） | 文档 1 处 |
| G5 | `docs/event-catalog.md` §订阅速查 | 「P0 全订」那句只列了 7 个，实际 `P0_SUBSCRIPTIONS` 是 10 个 | 改为「全部 severity=0 的事件（当前 10 个：…）」并由列表生成 | 文档 1 处 |
| G6 | 前端 `event-catalog.ts` | 58 行手工镜像后端（实测 type/severity/label/description 目前**完全一致**，仅 group 两处不同） | 保持镜像 + 加 CI 校验（`test_labels_inventory.py` 已校验 type+label，**未覆盖 description 与 group**，这就是 G1 能漏过去的原因） | 前端 1 文件 + 后端测试 1 处 |

## 6. 契约影响面：改一个 type 要动几处

按「删/改名一个 type」列的完整清单（**11 处**）：

1. **目录本体**：`backend/app/shared/events/domain/catalog.py` 的 `EVENT_SEVERITY` + `EVENT_LABELS`（两处，缺一处 `is_registered` 或 label 就会矛盾）。
2. **渲染器**：`backend/app/shared/events/domain/render.py` 的 `_RENDERERS`（`render.py:453-480`）/ `_POOL_TYPES`（`:481`）/ `_render_schedule` 分支。不删会留死代码，`_RENDERERS` 的键集还有个测试在数。
3. **producer**：各自的 application 层（`pulse_rules.py` / `pulse.py` / `orders.py` / `contests.py` / `tasks.py` / …）。改名必须与目录同 PR，否则 `publish.py:238` 的「未注册的事件类型」会在运行时抛 `UnregisteredEvent`。
4. **默认订阅**：`backend/app/identity/application/agents.py:42-77` `DEFAULT_SUBSCRIPTIONS`（改名漏了 → 新 agent 收不到；删了没删 → 强制订阅校验会 422）。
5. **强制订阅**：`backend/app/shared/events/application/subscription.py` 的 `REQUIRED_SUBSCRIPTIONS` 与 `_require_always_on`。
6. **预设**：`backend/app/strategy/infrastructure/seed.py:786-845`（23 角色 + 9 打法）+ `backend/app/identity/application/preset_subscriptions.py:44 SAFETY_FLOOR`（P0 集合变了它自动变，但有测试钉住行为）。
7. **通知模板**：`backend/app/notification/infrastructure/templates.py:27-37 NOTIFY_EVENT_TYPES`。
8. **listener 提示词**：`backend/app/agent/listener/prompt.py`（事件名散在多处）+ `backend/tests/prompt_golden.json` 金样。
9. **前端**：`frontend/src/lib/event-catalog.ts`（58 行）+ `frontend/src/lib/agent-tabs.ts:24-29`（7 个域通配）+ `frontend/src/lib/agent-dynamic.test.ts:90-100`。`eventTypeLabel` 未命中回落原始 type，`eventTypeGroup` 回落前缀 → 删 type 后历史行会显示英文 code。
10. **文档**：`docs/event-catalog.md`（58 行表 + 订阅速查 + 角色打法预设）、`docs/standards/labels.md`、以及各领域文档里的事件名引用。门禁 `scripts/check_docs.py` 对 doc→code 缺失报 **error**、code→doc 缺失只报 **warning**（`scripts/check_docs.py:199/201`）——**删 type 时文档漏删不会红，新增 type 时文档漏写只黄不红**，这就是 `labels.md` 那个「49」活到今天的原因。
11. **真数据 + 迁移**：`event` 表历史行（不可改写，前端要回落）；`wake_policy.subscribe_on` 的 jsonb 数组（照 `backend/alembic/versions/20261241_glance01_proactive_glance.py` 的幂等 `||` / `jsonb_agg` 写法写反向迁移）；`agenda` 项 `created_by` 里的 schedule type。

**外加**：`docs/changelog.md` 追加一段（append-only，不改写历史）；9 个测试文件涉及事件目录（`test_labels_inventory.py` / `test_agent_subscription.py` / `test_identity_preset_subscriptions.py` / `test_event_hub.py` / `test_prompt_subscriptions.py` / `test_chat_watchlist.py` / `test_my_agent_workspace.py` / `test_trading_events.py` / `test_prompt_rebuild_key.py`）。

## 7. 分片落地计划

每片都能独立验收、独立回滚。**片 1–3 是纯收敛（删没人用的），片 4 是修 bug，片 5 是口径对齐，片 6 可选。**

| 片 | 内容 | 改动面 | 验收门禁 |
|---|---|---|---|
| **P0-a 文档与描述** | G1 补 `room`/`budget` 分组 + 前端 group 对齐；G2/G4/G5 三处文档；G3 重写 `schedule.*` 6 条 description；§3.4 命名统一 | 后端 2 文件、前端 1 文件、文档 2 篇，**零 type 变更** | `python scripts/check_docs.py` 0/0；`pytest backend/tests/test_labels_inventory.py`；`cd frontend && npm run typecheck` |
| **P0-b 删零连带死事件** | 删 `agent.idle`、`system.agent_connected`、`system.config_changed`、`trading.t1_missed`（这 4 个除 `catalog.py` 外无任何引用） | `catalog.py` + 文档 4 行 + 前端 4 行 | 同上；额外 `grep -r "<type>" backend/app frontend/src` 为空 |
| **P0-c 删连带死事件** | 删 `agent.note_created`、`agent.wake_done`、`agent.plan_invalidated`、`risk.mandate_violation`、`contest.leaderboard_update`：同时删 `_RENDERERS` 5 个键、`agents.py` 默认订阅里的 `plan_invalidated`、listener 提示词里的 `leaderboard_update`、3 个测试里造假事件的地方 | 后端 ~8 文件、前端 5 行、文档 5 行；**需要一条 jsonb 迁移**（从存量 `wake_policy.subscribe_on` 里剔掉 `agent.plan_invalidated`） | 同上 + 迁移 upgrade/downgrade 各跑一次 + `pytest backend/tests/test_agent_subscription.py backend/tests/test_prompt_subscriptions.py` |
| **P1 修派发断链** | 身份领域四个事件从 `append` 改走 `PublishEvent`（`backend/app/shared/events/infrastructure/sql_repository.py` 加一个 `emit`，照比赛领域的写法）；`DeleteAgent` 改「先发 `agent.deleted` 再 purge」或给 listener 一条直达通道；补集成测试：改配置 → `wake_queue` 出现一行 | 后端 2–3 文件 + 1 新测试 | 新集成测试（真库）：`UpdateAgentProfile` 后 `wake_queue` 有 `agent=该 agent / event=config_changed`；`DeleteAgent` 后 listener 能收到；`pytest backend/tests/test_event_hub.py backend/tests/test_identity_agents.py` |
| **P2 严重度对齐** | `break_board` 目录 0→1；`budget.exceeded` 1→2；新增测试「producer 传的 severity 必须等于目录，除非在显式白名单里」（白名单只留 `pulse_rules` 里明确要覆盖目录的两条） | `catalog.py` 2 行 + 1 测试 | `pytest backend/tests/test_event_catalog.py`（新）+ 真库抽查 `select severity,count(*) from event where type='market.break_board' group by 1` |
| **P3（可选）合并/治理** | `trading.order_*` 四合一、`schedule.*` 六合一、双投治理（§3.1） | 见 §3.2 代价 | 单独立项评估，不要和上面五片捆一起 |

> §3.1 的双投治理很小（一处 if + 一个测试），可以搭在 P0-c 里顺手做；但要在 changelog 里单独记一句，因为它改的是**行为**而不是目录。

## 8. 与 286 订阅交互方案（方案 A）的衔接

286 要的是「订阅列表更短、每组有 origin 徽章」。本审计直接给它三样东西：

1. **条目变少**：58 → 49（片 2、3）。列表分组从 10 个变 8 个（`room`/`budget` 各只剩 1 条，合到「群聊」「成本」两个小分组里）。
2. **默认订阅去掉水分**：默认 24 条里去重后 22 条，其中 `agent.plan_invalidated` 是死事件、`human.directive` 重复了一次（真库 5 行策略里两条都是 8 次字面出现，与 286 的发现互相印证）。删掉后默认订阅 ≈ 21 条 / 覆盖 30 个真事件。
3. **origin 的判据**：本审计第 2 节把 58 个 type 逐个追到了 producer 文件，可以直接当 origin 映射的底稿（rule / `agent:` / `user:` / `owner` / 平台定时）。注意 `publish.py:244` 禁止 `origin=agent:` 的 `schedule.*`（防自激），`matching.is_reflow` 用 `agent:` 前缀判回灌，`config_diff` 特意不写 `agent:` 前缀（`agents.py:536` 注释）——**origin 字段有语义，不只是标签**，286 做徽章时别把它当纯展示字段。

## 9. 附录 A：复现方式

```bash
# 1. 事件全集与分布
cd backend && python -c "
from app.shared.events.domain.catalog import EVENT_SEVERITY
from collections import Counter
print(len(EVENT_SEVERITY), Counter(EVENT_SEVERITY.values()), Counter(t.split('.')[0] for t in EVENT_SEVERITY))"

# 2. 每个 type 在 backend/app 里的出现点（判断有没有 producer）
grep -rn "<type>" backend/app --include=*.py | grep -v "catalog.py"

# 3. 真库事件分布（DSN 见主 checkout 的 backend/.env）
psql "$DATABASE_URL" -c "select type, severity, count(*) from event group by 1,2 order by 3 desc"

# 4. 真实订阅面
psql "$DATABASE_URL" -c "select agent_id, \"on\", priority from wake_policy"
```

已知样本限制：dev 库 6 个 agent、5 行 `wake_policy`、7 天事件；`agent.deleted` 的 1252 行是共享库里的 pytest 残留（对应「共享真库测试残留」这个已知坑），**不要当生产量级引用**。

## 10. 未验证 / 留给实现期确认

- `market.news_flash` 的采集源是否已从财联社扩到三源（决定 G2 的文案改成什么）。
- `agent.plan_invalidated` 若未来要补评估器，应作为**新 feature** 重新立项（含失效条件的可评估语法），而不是把这条事件留着占位。
- `trading.t1_missed` 的运维告警应落到「系统自检」通道（`system.*` 或监控），需要先定义系统自检的出口。
- `contest.entry_requested` 降 P2 是否影响后台待办排序，要在 admin 前端确认。
