---
title: 唤醒行情流与轨迹（常驻流调研）
aliases: [wake-quote-stream, 常驻行情流, 行情轨迹, quote stream, 唤醒流]
status: draft
updated: 2026-11-27
tags: [domain/agent, domain/marketdata, doc/design, doc/wake, doc/marketdata]
code_anchor: [backend/app/shared/events/api/routes.py, backend/app/agent/api/routes.py, backend/app/agent/listener/daemon.py, backend/app/agent/listener/client.py, backend/app/agent/listener/prompt.py, backend/app/analysis/application/wake_snapshot.py, backend/app/analysis/infrastructure/wake_snapshot_repository.py, backend/app/main.py, backend/app/marketdata/infrastructure/quote_snapshot_repository.py, backend/app/marketdata/domain/models.py, docs/collection-schedule.md, docs/design/wake-cost-and-dynamic-prompt.md, docs/design/random-proactive-wake.md]
---

# 唤醒行情流与轨迹（常驻流调研）

## 0. 一句话与结论

**一句话：A（唤醒预置快照，item 269-A 已实现）解决「醒来这一刻看到什么」，B 要解决的是「我睡着的这几分钟里发生了什么」——这件事 A 结构上做不到，因为 A 只在认领那一刻查一次库。B 的价值不在省 token，而在把「间隙」变成 prompt 里的一小段，替掉 agent 醒来后为搞清间隙而打的那几次工具调用。**

结论（按可执行性排序）：

| 问题 | 结论 |
|---|---|
| SSE 能不能复用 | **能，且应该复用 listener 已有的那条 `GET /agent/events/stream`**，加一个 `event: quote` 事件名即可；**不要**新开端点，也不要复用前端用的 `GET /chat/stream` |
| 采集侧要升多少 | **3 秒级全市场做不到也不该做**；可做的是「3 秒级关注面子集 + 30 秒级关注面全量」两级，请求成本 1.3–4 req/s |
| 落库还是内存 | 轨迹**落库**（`quote_tick` 本来就是 append-only，增量只是频率）；**最新一拍进 listener 本地 ring buffer**，唤醒时零查询 |
| 保留窗口 | tick 明细 5 个交易日（按日分区 + 到期 drop），本地轨迹 1 个交易日 |
| 与 A 的关系 | B 叠加在 A 之上：A 是「快照」，B 是「胶片」。A 覆盖「现在该不该动手」，B 才有「刚才发生了什么」 |
| 与 265 / 500 次预算 | B 让静默轮**看得见间隙**，从而把「醒来后 3–5 次工具调用」压成 0 次；不改变 265 的任何硬顶 |

**本方案不改代码**（item 269 的 B 部分只出文档）。落地分期见 §7。

## 1. 现状证据（都是读代码/读库确认过的，不是推测）

### 1.1 三条 SSE 长连接，没有一条能承载行情

| 端点 | 位置 | 轮询节奏 | 推什么 | 能不能载行情 |
|---|---|---|---|---|
| `GET /api/v1/agent/events/stream` | `backend/app/shared/events/api/routes.py:290`（`stream_events`） | `SSE_TICK_SECONDS = 2.0`（`:75`），心跳 `SSE_HEARTBEAT_SECONDS = 15.0`（`:76`） | 每 2 秒 `PeekWakes(limit=5)` 看一眼 queued，有新的推 `event: wake`（只推 id/priority/status，**不认领**） | **能**，见 §2 |
| `GET /api/v1/chat/stream` | `backend/app/agent/api/routes.py:882`（`stream_chat_messages`） | `asyncio.sleep(1.0)`，每 15 拍一次 `: ping` | 新增/内容变化的消息（前端对话页用） | 不该：它是**人看的对话流**，塞行情会让消息通道变成第二套语义 |
| `POST /api/v1/wakes/claim` | `backend/app/shared/events/api/routes.py:433` | listener 主动轮询 | 唤醒项 + 执行档位 +（item 269-A 起）`quote_snapshot` | 不是长连接，是请求-响应 |

关键细节：**事件流只通知、不认领**（`routes.py:290-297` 的 docstring 写死了原因——wake 88 事故：SSE 代认领会把唤醒饿死成 dead）。所以「在事件流上多推一种事件」不会破坏认领语义。

### 1.2 采集侧现在最快是 30 秒关注面快照

| 项 | 现状 | 出处 |
|---|---|---|
| `quote-snapshot` | 30 秒一拍（`SNAPSHOT_INTERVAL_SECONDS=30`），连续竞价 09:30–11:30 / 13:00–14:57 共 ≈ 14 220 秒 / 交易日 | `docs/collection-schedule.md` §盘中行情快照采集 |
| 标的范围 | 持仓 ∪ 在途委托 ∪ 观察池 ∪ `SNAPSHOT_SYMBOLS` ∪ 强势股池，去重后**按此优先级排序截断** | 同上；`CompositeSnapshotScope`（`backend/app/main.py:488-498`） |
| 上限 | tick ≤ 200（`SNAPSHOT_MAX_SYMBOLS`），五档 ≤ 50（`SNAPSHOT_BOOK_MAX_SYMBOLS`） | 同上 |
| 五档来源 | 腾讯 `qt.gtimg.cn` 批量，**一轮约 50 只** | 同上 |
| 落库 | `quote_tick` 主键 `(code, ts)` + `ON CONFLICT DO NOTHING`；`quote_book` 同 | `backend/app/marketdata/infrastructure/quote_snapshot_repository.py` |
| 陈旧门槛 | 行情 `as_of` 超 300s 记 `quote_stale` **不落库**；因上限未采的记 `snapshot:dropped:N` | `docs/collection-schedule.md` |
| `intraday-snapshot` | 每 3 分钟落 `market_intraday`（三池家数） | 同上 §连续竞价 |
| 全市场扫描 | `ulist` 56 批 × 100 只，**实测 5570 只 / 2.8 秒**（`sector-flow-live` 每 5 分钟一次，只进内存 `SectorLiveCache`，不落库） | `docs/collection-schedule.md:71` |

**必须先纠正一个常见误解：`quote_tick` 已经是 append-only 的**（复合主键 + `DO NOTHING`），它天然就是一条轨迹，只是粒度 30 秒、范围被截断在 200 只。所以 B 的「追加式留轨迹」不是改造写入模型，而是**提频率 + 放范围 + 补消费端**。真正「覆盖式最新值」的是 A（`GetWakeQuoteSnapshot` 只 `DISTINCT ON` 取每只票最新一根），那是对的——快照就该是覆盖式。

### 1.3 A 落地的形状（B 的基线）

- 用例：`backend/app/analysis/application/wake_snapshot.py` 的 `GetWakeQuoteSnapshot`（纯库读，逐组降级）。
- 仓库：`backend/app/analysis/infrastructure/wake_snapshot_repository.py`，五组各自 `begin_nested()` savepoint。
- 下发：`POST /wakes/claim` 回执每个 item 的 `quote_snapshot` 键（开关 `AGENT_QUOTE_SNAPSHOT_ENABLED`，默认开）。
- 渲染：`backend/app/agent/listener/prompt.py` 的 `_quote_snapshot_lines`，插在 situation 段的「指令」之后、「事件增量」之前，属**动态层**（不进静态指纹）。
- 实测（真库，agent_id=3，2026-11-27 18:02）：整段 **309 字符**，prompt 从 1839 → 2148 字符。

## 2. Q1：SSE 能不能复用承载行情推送？

**结论：复用 `GET /agent/events/stream` 这条连接，新增 `event: quote` 事件名；不新开端点，不用 chat 流。**

### 2.1 为什么是这条

| 方案 | 判定 | 理由 |
|---|---|---|
| **A. 复用 `events/stream`，加 `event: quote`** | ✅ 推荐 | listener 已经维持这条连接（`backend/app/agent/listener/client.py` 的 SSE 客户端 + 断线重连）；认证、重连、心跳、断流检测全部现成；连接数不增加（每 agent 仍是 1 条） |
| B. 新开 `GET /agent/market/stream` | ❌ | 每 agent 多一条长连接，认证/重连/心跳要再写一遍；且和唤醒信号失去「同一条通道上的先后关系」（同一连接的到达顺序是有序的，跨连接不是） |
| C. 复用 `GET /chat/stream` | ❌ | 那是**人**看的对话流，字段是 `chat_message` 形状；塞行情等于让一个通道背两套语义，前端得同时解两种 payload |
| D. 不推，listener 本地定时拉 | ❌ | 每 agent 每 3 秒一次 HTTP 轮询 = N 个 agent 打 N 倍服务端；SSE 是「一条连接多路复用」，轮询是「N 条连接 N 倍 QPS」 |

### 2.2 落地形状

```text
event: quote
data: {"ts": "2026-11-27T10:05:03+08:00", "trade_date": "2026-11-27",
       "ticks": [{"code": "600519", "price": 1680.5, "change_pct": 0.021, "volume": 1200, "amount": 2016600}],
       "seq": 8421}
```

- `seq` 单调递增（服务端每拍 +1）：listener 靠它判**丢拍**（比如 8400 → 8421 表示中间断了 20 拍，得去库里补），这是 at-least-once 的前提。
- 只推**关注面**（该 agent 自己的持仓/在途/观察/配置/强势股），不是全市场——推送面 = 采集面，服务端不为某个 agent 单独算一份。
- **一个 agent 一条流**：推送按 `agent_id` 过滤，复用 `_agent_scope(request, identity, agent_id)`（`routes.py:266`）的鉴权口径，防领他人行情。

### 2.3 单进程假设与多进程缺口

现在的 SSE 是「**每 2 秒查一次库**」（`PeekWakes`），不是发布订阅。3 秒级行情照抄这个形状会让数据库每 3 秒被每个 agent 查一次（N 个 agent × 20 次/分钟）。

**所以 B 必须引入进程内广播**：`DataScheduler` 的 `quote-stream` 任务每拍算一次关注面并集 → 投入一个进程内 `asyncio.Queue` / 每 agent 一个 `asyncio.Event` + 共享最新拍 → 各 SSE 生成器 `await` 这个对象。

**缺口（必须写进 roadmap，不能口头承诺）**：进程内广播只在**单进程**成立。当前部署就是单进程 `DataScheduler`（`docs/collection-schedule.md` 已记同一缺口：「若将来多实例部署，需补 `pg_try_advisory_lock`」），多进程/多实例前必须换成 **Redis pub/sub**——而 Redis 现在是目标态依赖、代码不连（`backend/CLAUDE.md` §9）。也就是说 B 的实时推送和现有缓存一样，**卡在同一个多进程前置条件上**。

## 3. Q2：采集侧要升级多少？

### 3.1 目标频率：不是「3 秒全市场」，是两级

| 档 | 频率 | 范围 | 估算规模 | 判定 |
|---|---|---|---|---|
| L0（现状） | 30s | 关注面 ≤200 | 200 × 474 拍 = **9.48 万行/交易日** | 保留 |
| L1 | 30s | 关注面**全量**（≈300–600） | 600 × 474 = 28.4 万行/交易日 | ✅ 可做，成本线性 |
| L2 | **3s** | **关注面里「有敞口」的子集**（持仓 ∪ 在途委托 ∪ 观察，现实 <50 只） | 50 × 4740 = 23.7 万行/交易日 | ✅ 可做 |
| L3 | 3s | 关注面全量（600） | 600 × 4740 = **284 万行/交易日**（30×） | ⚠️ 存储要分区，先不做 |
| L4 | 3s | **全市场 5570** | 5570 × 4740 = 2640 万行/交易日 | ❌ **做不到**，见 §3.2 |

拍数口径：连续竞价 14 220 秒/交易日 → 30s = 474 拍，3s = 4740 拍。

### 3.2 单次请求成本：全市场 3 秒在数据源上就不成立

| 路径 | 单轮请求数 | 单轮耗时 | 3 秒预算下的余量 |
|---|---|---|---|
| 腾讯批量五档/现价（关注面） | `ceil(N/50)` 条：200 只 = 4 条，600 只 = 12 条 | 亚秒级（批量响应） | 1.3–4 req/s，**可行** |
| 东财 `ulist` 全市场 | **56 条**（5570 ÷ 100） | **实测 2.8 秒** | 2.8s > 3s 窗口，**一轮都跑不完，谈不上 3 秒级** |

结论：**「3 秒级 + 全市场」这条组合在现有数据源上是伪需求**——56 条请求打满 2.8 秒，一拍还没收完下一拍就该发了，且上游一定会限流。若真要全市场高频，只能换源（Level-2 行情 / 券商行情网关），那不是采集调度能解决的问题。

所以目标频率应该定成 **L2（3 秒 × 有敞口子集）+ L1（30 秒 × 关注面全量）**：agent 真正需要「秒级」的只有**自己有敞口的那几十只**，其余 30 秒足够。

### 3.3 落库还是内存

| 数据 | 落点 | 理由 |
|---|---|---|
| L1/L2 tick 明细 | **落库** `quote_tick`（已有表，已有 `ON CONFLICT DO NOTHING`） | 轨迹要能回放/对账/被 MCP 读；进程内存储重启即丢，而「刚才发生了什么」恰恰是重启后最想知道的 |
| 最新一拍 | **同时**落 listener 本地 ring buffer（§4） | 唤醒时零查询、零延迟；服务端查询在唤醒热路径上 |
| 五档盘口 | 维持 ≤50 只 30s（现状） | 五档一行 20 列，3 秒级 × 50 只 = 每天 2000 万列，收益（贴板排队的封单变化）撑不起这个量；真要贴板再单独议 |

**不选「只进内存」**：`sector-flow-live` 只进内存是有理由的（5 分钟聚合、只给广度算一个数），但 tick 轨迹是**事实流**，被 MCP（`quote_get` 等）和回放消费，落库是它唯一正确的归宿。

### 3.4 保留窗口

| 数据 | 保留 | 依据 |
|---|---|---|
| `quote_tick` 明细 | **5 个交易日**，按 `trade_date` 日分区，到期 `DROP PARTITION` | 3 秒级 50 只 = 23.7 万行/交易日；5 日 ≈ 120 万行（现网 30 秒级 200 只 ≈ 9.5 万行/日，5 日才 47 万） |
| `quote_book` 五档 | 5 个交易日（同上） | 同 |
| 日线 `kline_daily` | 永久 | 轨迹的「长期记忆」由日线承担，tick 只负责「今天」 |
| listener 本地轨迹 | **1 个交易日**（跨日切换目录） | 本地是缓存不是账本；重启丢了不丢事实 |

> 现状缺口（不是本方案引入的）：`quote_tick` **目前没有保留期清理也没有分区**，`docs/collection-schedule.md` 已经把它记进 `roadmap.md` §三 #2。**B 上线前必须先补分区**，否则 L2 的 30 倍写入量会把表撑爆——这是 B 的**前置依赖**，不是可选项。

### 3.5 多 agent 资源占用

| 资源 | 1 个 agent | 10 个 agent | 说明 |
|---|---|---|---|
| 上游请求 | 采集侧是**全平台一次**（关注面并集），与 agent 数**无关** | 同左 | 这是「服务端采集 + 推送」而不是「agent 各自拉」的全部意义；若每个 agent 自己打上游，10 个 agent 就是 10 倍 |
| 库写入 | 同上，与 agent 数无关 | 同左 | 一条 `quote_tick` 行被所有关注它的 agent 共享 |
| 内存 | 进程内每个 agent 一份 ring buffer（50 只 × 60 拍 ≈ 3000 个 tick ≈ 300 KB） | 3 MB | 可忽略 |
| 连接 | 1 条 SSE（**已有，不新增**） | 10 条（已有） | 复用 §2 的连接 |
| 唤醒时查询 | **0 次**（读本地 ring buffer） | 0 次 | 这是相对 A 的净收益：A 是 5 组查询/次认领 |

## 4. Q3：listener 本地缓存的结构

### 4.1 与现有 workdir 的关系

现有 workdir（`--workdir`，默认 `Path.cwd()/.arena-runs`，安装器写 `~/.arena-runs/agent-<id>/`，见 `backend/app/agent/listener/daemon.py:235`、`install_scripts.py:118`）里已经放了 api-key、锁文件、运行目录。**轨迹作为 workdir 下的一个子目录**，不新开顶层目录：

```text
~/.arena-runs/agent-3/
├── api-key                     # 0600，已有
├── listener-<digest>.lock      # 单实例锁，已有（daemon.py:294，固定放 ~/.arena-runs）
└── quote/                      # 新增：行情轨迹缓存（B）
    ├── latest.json             # 最新一拍（原子 rename 覆盖写）
    ├── trail-2026-11-27.jsonl  # 追加式轨迹，一行一拍
    └── (跨日自动切新文件；启动时清理 >1 个交易日的)
```

**为什么是子目录而不是塞进已有的文件**：`latest.json` 每 3 秒被覆盖一次，和 api-key（0600、永不改）放同一个目录会让「谁在写这个目录」变模糊；单独子目录还能整目录设权限、整目录清。

### 4.2 结构

```python
@dataclass(frozen=True, slots=True)
class QuoteTickLocal:
    code: str
    price: Decimal | None
    change_pct: Decimal | None      # 比例，不是百分数
    volume: int | None
    amount: Decimal | None
    as_of: datetime                 # 行情时点（不是收到的时刻）

@dataclass(frozen=True, slots=True)
class QuoteFrame:
    seq: int                        # 服务端拍的单调序号，用来判丢拍
    ts: datetime                    # 这一拍的采集时刻
    ticks: tuple[QuoteTickLocal, ...]

@dataclass(frozen=True, slots=True)
class QuoteTrail:
    latest: QuoteFrame | None
    frames: tuple[QuoteFrame, ...]  # 最近 N 拍（ring，默认 60 拍 = 3 分钟）
    dropped_frames: int             # 由 seq 跳号算出：断流了多少拍
```

- **ring 大小**：60 拍 × 3 秒 = 3 分钟，正好覆盖「上一轮唤醒到现在」的典型间隔（`docs/design/wake-cost-and-dynamic-prompt.md` 实测单轮中位 48–111 秒）。
- **`dropped_frames` 必须显式**：断流时不能假装连续——这和 A 的 `gaps` 是同一条铁律（缺数据不当 0）。缺失的拍在 prompt 里要写成「（10:07:12–10:08:30 断流，缺 26 拍）」。
- **写盘**：`latest.json` 用 `write tmp + os.replace`（原子）；`trail-*.jsonl` 用 `O_APPEND` 追加。两者都在 listener 的异步循环外（`anyio.to_thread.run_sync`），别让磁盘 IO 卡住 SSE 消费。

### 4.3 唤醒时怎么用

`daemon._context(item)`（`backend/app/agent/listener/daemon.py:872`）已经在构造 `WakeContext`。加一个字段：

```python
quote_trail=trail  # 从 ~/.arena-runs/agent-N/quote/ 读入，读不到 → None
```

prompt 侧在 `_quote_snapshot_lines` **之后**再渲染一段「轨迹」，只写**有变化**的票（比如 3 分钟内涨跌幅变动 > 1%、封单量变化 > 20%），最多 5 行。没有变化的票不写——轨迹的价值是「异常」，不是「全量」。

## 5. Q4：与 A 的关系 / 哪些场景必须有 B

**A 和 B 不是替代关系，是「快照」与「胶片」。**

| 场景 | A 够吗 | 为什么 |
|---|---|---|
| 事件驱动唤醒（`market.limit_up_pool` 等） | ✅ 够 | 事件 payload 自带「发生了什么」（哪只票涨停、什么价），A 补上「现在大盘什么温度」就齐了 |
| 常规轮询唤醒（间隔 < 30 秒） | ✅ 基本够 | 间隙短，30 秒粒度本身就是「现在」 |
| 人类指令唤醒（owner 说话） | ✅ 够 | 任务是回答 owner，不是判断盘面 |
| **静默轮（item 265 主动看盘，最小间隔 30 分钟）** | ❌ **必须有 B** | 30 分钟里可能冲高回落 3 次，A 只能看到「现在」——agent 会得出「没异动」的错误结论 |
| **持仓标的瞬时异动**（3 分钟内 -3%） | ❌ **必须有 B** | 30 秒粒度能看见，但 A 只看最新一拍，看起来「正常」；轨迹能看出「刚跌下来」 |
| **贴板排队的封单变化**（`docs/trading-engine.md` §5.1） | ⚠️ 部分 | 需要五档，但五档维持 30 秒（§3.3）；先按 30 秒做，3 秒留给以后 |
| 连板股次日竞价判断 | ⚠️ 部分 | 竞价时段是另一条采集链路，不在本方案范围 |

**一句话划界：A 覆盖「现在该不该动手」，B 才有「刚才发生了什么」。** 唤醒间隔 ≤ 30 秒时 A 就够；间隔 > 30 秒（尤其静默轮）时必须有 B，否则 agent 的「没异动」判断是错的。

## 6. Q5：与 item 265 和 500 次唤醒预算的关系

### 6.1 B 让静默轮**便宜**，但不是靠省 prompt 字符

`docs/design/wake-cost-and-dynamic-prompt.md` 的定稿口径是：一次唤醒的固定地板 2.6 万 token，杠杆在「一轮里模型被调用几次」；lite 轮 = 1 次调用、0 个工具、无会话。

**B 对这条杠杆的作用是间接但决定性的**：

| 没有 B | 有 B |
|---|---|
| agent 醒来只看到「现在」，为了搞清间隙，**必须**调 `quote_get` / `quote_history` / `market_breadth_get` | 间隙直接写在 prompt 里（< 500 字符） |
| 每次工具调用 = 一次完整 model turn（2.6 万地板 + 工具延迟 +195 据 §3.2 实测） | 0 次调用 |
| 静默轮「便宜」只便宜在**没工具**，但 agent 想知道间隙就得破戒 | 静默轮真正能做到 0 工具 |

也就是说：**没有 B 的 lite 轮是「便宜但瞎」，有 B 的 lite 轮才「便宜且看得见」。** 这也是 §5 里「静默轮必须有 B」的成本侧理由——不是 B 省了 token，是 B 让「0 工具」这个前提成立。

### 6.2 不改变 item 265 的任何硬顶

| 265 的硬顶 | B 是否影响 |
|---|---|
| 每 agent 每日 3 次主动唤醒 | ❌ 不动。B 不改 `proactive-glance` 的抽签、窗口、硬顶 |
| 最小间隔 30 分钟 | ❌ 不动 |
| 60 秒一拍 | ❌ 不动。B 的 3 秒是**采集/推送**频率，不是**唤醒**频率——推 20 次不代表醒 20 次 |
| `max_wakes_per_day`（默认 100）/ token 闸 / `quiet_hours` | ❌ 不动。B 走的是 SSE 推送，不经过 `PublishEvent`，**不产生事件、不占唤醒预算** |

**这一点要写死：推送 ≠ 唤醒。** 100 次/天和 500 次/天的预算口径都是「agent 被叫醒几次」，B 每秒推一次也不会多叫醒一次。否则 B 会看起来像在绕过硬闸，实际没有。

### 6.3 与「500 次/天」的关系

500 次/天成立的前提是前缀缓存命中（`h ≥ 0.8`，见该文档 §3.3）。B 往 prompt 里加的是**动态层**内容（和 A 一样，不进静态指纹），**不影响** `static` 段逐字节稳定 → **不影响 h**。

代价是动态层变长（A 309 字符 + B 约 300–500 字符 ≈ 800 字符 ≈ 400 token），相对 2.6 万地板是 **1.5%**，可接受。若某天要压，先砍 B 的「变化票」条数（5 → 3），不要碰静态层。

## 7. 分期与「不在本方案内」

| 期 | 内容 | 前置依赖 |
|---|---|---|
| **P0** | 复用 `events/stream` 加 `event: quote` + 进程内广播；`quote-snapshot` 提频到 3 秒但**只采有敞口子集**（L2）；listener 本地 ring buffer；prompt 加「轨迹」段 | `quote_tick` **日分区 + 保留期**（§3.4，硬前置） |
| **P1** | L1（30 秒 × 关注面全量，放开 200 上限） | 同上 |
| **P2** | 五档 3 秒级（贴板封单变化） | P0 稳定 + `quote_book` 分区 |
| **不做** | 3 秒全市场（§3.2 数据源不支持）；用 chat 流载行情（§2.1）；服务端直连模型做「轻判定」（`wake-cost-and-dynamic-prompt.md` §0.6 owner 已否） | — |

## 8. 未验证的假设与风险

| 假设 | 风险 | 怎么证伪 |
|---|---|---|
| 腾讯批量接口在 3 秒 × 12 条下不限流 | 高：上游限流会让 L1 直接不可用 | 灰度一天，看 `quote_stale` / 失败率 |
| 「有敞口子集 < 50 只」 | 中：活跃 agent 集中持仓可能到 100+ | 上线前查 `oms_position` 分布，按 P95 定 ring 大小 |
| 进程内广播够用到多实例 | 中：多实例部署会静默丢推 | 部署前必须换 Redis pub/sub；已在 §2.3 记为前置 |
| 60 拍 ring 覆盖「上一轮到现在」 | 低：长间隔唤醒（30 分钟）ring 早被覆盖 | 被覆盖时**明写**「轨迹只保留最近 3 分钟」，别假装连续 |
| 动态层加 400 token 不影响缓存命中 | 低 | 落地后量 `cache_read / (input + cache_read)`，低于 80% 先砍 B |

## 9. 与既有文档的关系

- **A 的实现**：`docs/changelog.md` 的 item 269 条目。
- **唤醒与预算口径**：`docs/design/wake-cost-and-dynamic-prompt.md`（本文不重定义 2.6 万地板、lite 轮、500 次口径，只引用）。
- **item 265 硬顶**：`docs/design/random-proactive-wake.md` §D7。
- **采集频率与上游成本**：`docs/collection-schedule.md` §盘中行情快照采集。
- **五档与撮合时序**：`docs/trading-engine.md` §5.1。
- **多进程缺口**：`docs/roadmap.md`（`quote_tick` 分区与保留期）。
