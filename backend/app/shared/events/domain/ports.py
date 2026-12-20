"""事件中枢的仓储端口（domain 层，零框架依赖）。

`infrastructure/sql_store.py` 用 PostgreSQL 实现；application 用例只依赖本协议。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.shared.events.domain.models import (
    DeliveryItem,
    EventRecord,
    NewDelivery,
    NewEvent,
    RunRecord,
    WakeItem,
    WakePolicyRecord,
)
from app.shared.events.domain.quiet_backlog import QuietBacklog
from app.shared.events.domain.quiet_news import QuietNewsDigest
from app.shared.events.domain.usage import TokenUsage, UsageSummary


@dataclass(frozen=True, slots=True)
class AgentSummary:
    """订阅清单要展示的 agent 身份（只读快照，不碰 identity 的领域模型）。"""

    agent_id: UUID
    name: str
    status: str
    #: 归属用户的登录名（`user_account.username`）。后台闭环视图要一眼看出「哪个 owner 的
    #: agent」；账号已删 / 没归属时留 None，不拿 id 冒充。
    owner_username: str | None = None


class AgentDirectoryPort(Protocol):
    """按 agent_id 批量取身份（identity 领域提供，事件域只读）。

    只给后台「跨 agent 看订阅」用：`wake_policy.agent_id` 是裸 id（跨域不加 FK），
    展示必须回到 `agent` 表取名字。**批量**是硬要求——订阅清单按页渲染，
    逐行查库就是 N+1。
    """

    async def get_many(self, agent_ids: list[UUID]) -> dict[UUID, AgentSummary]:
        """返回 `{agent_id: 快照}`；`agent` 行已不存在的 id 不出现在结果里。"""
        ...


class AccountAudiencePort(Protocol):
    """按账户取「谁在用这个账户」（数据在 trading 域的 `agent_account_binding`，事件域只读）。

    用途：`trading.*` / `risk.*` 事件带 `account_id` 时，只投给绑定该账户的 agent。
    绑定关系在 `agent_account_binding`（trading 域的表），事件中枢不认识账户模型，
    因此只按协议问一句「这个账户归哪些 agent」；查不到账户 / 没绑定都返回空集。
    """

    async def agents_for_account(self, account_id: UUID) -> set[UUID]:
        """返回绑定该账户且在用的 `agent_id` 集合；无绑定时返回空集。"""
        ...


class DeliveryScopePort(Protocol):
    """投递授权需要的只读投影（identity 的 `agent` / agent 域的 `chat_room*`，事件域只读）。

    跨域不 import 对方 ORM，只按表名投影（与 `SqlAgentDirectory` 同口径）：

    - `owners_of`：批量取 agent 的 `owner_user_id`。**不存在/已软删的 id 不出现在结果里**
      （「查不到」与「平台公共 agent（owner 为 NULL）」是两件事，调用方必须分开处理）。
    - `room_member_ids`：某个未解散房间的成员集合；房间不存在/已解散返回空集。
    """

    async def owners_of(self, agent_ids: Sequence[UUID]) -> dict[UUID, UUID | None]:
        """返回 `{agent_id: owner_user_id}`；不存在或已软删的 id 缺席。"""
        ...

    async def room_member_ids(self, room_id: int) -> frozenset[UUID]:
        """房间成员；房间不存在或已解散时为空集。"""
        ...


class EventStorePort(Protocol):
    """持久化事件流 + 唤醒队列 + 运行账。"""

    # -- 事件 -------------------------------------------------------------

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        """追加事件；返回 (事件, 是否新建)。`dedupe_key` 冲突时返回已存在的行。"""

    async def get_event(self, event_id: int) -> EventRecord | None: ...

    async def add_deliveries(self, items: Sequence[NewDelivery]) -> int:
        """批量写投递账本，返回新插入行数。

        唯一键 `(event_id, consumer_kind, consumer_id, mode)` 冲突时静默跳过：
        事件重放、hook 重入都不应产生重复投递行。
        """

    # -- 出站投递队列（dispatcher 用，设计 §4.5） -------------------------

    async def claim_deliveries(
        self,
        *,
        kinds: Sequence[str],
        now: datetime,
        limit: int = 50,
        lease_seconds: int = 60,
    ) -> list[DeliveryItem]:
        """原子认领到期的外部通道投递行。

        `FOR UPDATE SKIP LOCKED` + 同事务置 `claimed` / `lease_until`，多 worker
        并发不重复发。可认领 = `delivered` 行 / 退避到点的 `failed` 行 / 租约过期的
        `claimed` 行（进程崩过，不能永远卡在 claimed）。认领时 `attempts + 1`，
        返回值里是**加过之后**的次数。
        """

    async def finish_delivery(
        self,
        delivery_id: int,
        *,
        status: str,
        now: datetime,
        external_ref: str | None = None,
        last_error: str | None = None,
        next_attempt_at: datetime | None = None,
        outcome: str | None = None,
    ) -> bool:
        """推进一行回执；只在它仍是 `claimed` 时生效（租约丢了就不覆盖别人的结果）。

        `status="acked"` 同时补 `consumed_at=acked_at=now`；`status="failed"` 带
        `next_attempt_at` 表示还会重试，置空表示终态（`outcome="expired"`）。
        返回是否真的更新了一行。
        """

    async def delete_terminal_deliveries_before(
        self, cutoff: datetime, *, limit: int
    ) -> int:
        """删一批终态且 `updated_at < cutoff` 的投递账本行（最多 `limit` 行），返回删除行数。

        终态 = `acked` / `consumed` / `skipped`，或 `failed` 且
        `next_attempt_at IS NULL`（重试耗尽）。在途（`delivered` / `claimed`）与
        可重试的 `failed` 永不删；`PurgeEventDeliveries` 循环调用直到返回 0。
        """

    async def list_events(
        self,
        *,
        types: Sequence[str] | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        after_id: int | None = None,
        ids: Sequence[int] | None = None,
        viewer_agent_id: UUID | None = None,
        viewer_room_ids: Sequence[int] | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[EventRecord]:
        """按条件读事件流。

        `viewer_agent_id` 是「谁在读」：带它时只返回这个 agent 有资格看到的事件
        （subject 是别的 agent、或 payload.agent_id 是别人的，都过滤掉）。过滤放在
        SQL 里做，`limit/offset` 的分页语义才不会被事后裁剪打乱。

        `viewer_room_ids` 是读者所在房间（item 92 P2-2）：`subject_type='room'` 的
        事件只返回这些房间的；不传按「不在任何房间」处理（房间事件全部隐藏）。

        `since`（含）与 `after_id`（`id > after_id`）是增量拉取的两个入口：给 `after_id`
        不会因时钟偏差漏事件，给 `since` 不用先知道 id。两个同时给是**交集**。
        `ids` 是按编号取回（批次里只显示了编号的成员走这条），仍受 `viewer_agent_id`
        的可见性过滤——不能借这个参数读到别人的事件。
        """

    async def list_events_by_ids(self, ids: Sequence[int]) -> list[EventRecord]:
        """按 id 批量取事件（活动流把唤醒队列和事件拼起来用，避免 N+1）。"""

    async def list_events_by_trace(
        self, trace_id: str, limit: int = 100
    ) -> list[EventRecord]:
        """同一条业务链路上的事件（`trace_id` 相同），详情面板画上下游用。"""

    async def lock_publish_quota(self, *, key: str) -> None:
        """把同一 key 的「计数 → 插入」串行化到本事务结束（item 92 P2-1）。

        PostgreSQL 用事务级 advisory lock 实现，**跨进程/多 worker 生效**：并发请求
        在 `count_events` 前阻塞到前一个事务提交，配额（3 条/日）与来源限流
        （N 条/分钟）因此是硬上限，而不是 check-then-insert 的软提示。

        内存 Fake 可以不实现——`PublishEvent` 只在 `agent.self_trigger` 配额路径
        调用它，Fake 用例不测并发；真实仓储必须实现。
        """

    async def count_events(
        self,
        *,
        types: Sequence[str] | None = None,
        origin: str | None = None,
        since: datetime | None = None,
        room_id: int | None = None,
    ) -> int:
        """按类型/来源/时间窗计数（自激防护配额用）。

        `room_id` 只数 `payload.room_id` 等于它的那部分事件：群聊社交配额是
        「每 agent 每房间每小时」口径，按 agent 全局计数会把 A 房的额度算进 B 房。
        """

    async def find_events(
        self,
        *,
        types: Sequence[str] | None = None,
        severities: Sequence[int] | None = None,
        agent_id: UUID | None = None,
        trace_id: str | None = None,
        dedupe_key: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[int, list[EventRecord]]:
        """后台检索：返回 `(命中总数, 当前页)`，总数与本页是同一条 where。

        `agent_id` 走 `wake_queue`（投递给该 agent 的事件），不是事件的 subject。
        """

    # -- 订阅 -------------------------------------------------------------

    async def list_policies(
        self, *, agent_ids: Sequence[UUID] | None = None
    ) -> list[WakePolicyRecord]: ...

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord: ...

    async def record_subscription_skips(self, event_id: int, reasons: Mapping[UUID, str]) -> None:
        """记录已匹配且属于该 agent 的事件，和未单独唤醒的原因。"""

    async def has_recent_wake(self, agent_id: UUID, event_type: str, since: datetime) -> bool:
        """串行检查同一订阅的最近入队时间，锁持续到发布事务提交。"""

    # -- 唤醒队列 ---------------------------------------------------------

    async def has_pending_wake(self, agent_id: UUID, event_type: str) -> bool:
        """该 agent 是否已有一条同类型、未认领的唤醒（用于 P1/P2 合并，防刷屏）。"""
        ...

    async def has_any_pending_wake(self, agent_id: UUID) -> bool:
        """该 agent 是否**还有任何未收尾的唤醒**（queued / claimed / running，不分类型）。

        `has_pending_wake` 问的是「同一类事件能不能合并」，这个问题问的是「它是不是
        已经在醒着」——随机主动唤醒（item 265）用它做第三道闸：人正在干活就别再敲一下，
        那一拍直接跳过（不是失败，也不占当日额度）。
        """
        ...

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: UUID,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        """入队；同一事件对同一 agent 只入一次（唯一键兜底）。"""

    async def count_wakes_since(self, agent_id: UUID, since: datetime) -> int: ...

    async def count_subscription_skips_since(
        self, agent_id: UUID, since: datetime, *, reason: str
    ) -> int:
        """该 agent 在 `since` 之后因指定原因被跳过的 `subscription_skip` 条数（item 583 摘要用）。"""

    async def attach_ready_market_event(
        self, agent_id: UUID, event: EventRecord, due: datetime, priority: int,
    ) -> tuple[bool, bool]:
        """Return (listener accepts individual receipts, attached to an existing wake)."""
        ...

    async def append_to_news_batch(
        self, agent_id: UUID, event_id: int, due: datetime, *, merge_pending: bool = False,
    ) -> int:
        """锁住订阅，将事件并入同窗、尚未认领的批次。没有批次时持锁至新建或放弃。

        返回并入后该批次的成员数（`0` = 没有可合并的批次，调用方走新建路径）。
        静默期累计（item 323）用这个数打「累计了几条」的日志。

        `merge_pending=True`（仅静默累计用）时，`run_after <= due` 的待领批次也算同窗：
        静默开始前那个窗口的资讯批还没被领走，直接并进去，窗口结束只投一次。
        """

    async def enqueue_news_batch(
        self, *, event_id: int, agent_id: UUID, priority: int, run_after: datetime,
    ) -> bool: ...

    async def news_batch_events(self, wake_id: int) -> list[EventRecord]: ...

    async def claim_quiet_news_digest(
        self, agent_id: UUID, *, now: datetime, limit: int
    ) -> QuietNewsDigest | None:
        """取「静默期未成批投递的资讯」摘要，并在同一事务里标记已投递。

        只认 `subscription_skip.reason='quiet_hours'` 且 `digest_delivered_at IS NULL`
        的 `market.news_flash` 事件；按 `severity` 升序、`as_of` 正序取前 `limit` 条，
        计数与时间范围是**全部**待补行。没有待补行返回 `None`（调用方一个字都不加）。
        """

    async def scan_quiet_backlog(
        self, agent_id: UUID, *, limit: int, scan_limit: int
    ) -> QuietBacklog | None:
        """扫描「静默期跳过、尚未补看」的普通事件，**不写任何状态**。

        只认 `subscription_skip.reason='quiet_hours'` 且 `digest_delivered_at IS NULL`
        的非资讯、非行情、非群聊、非 P0 事件；按 `severity` 升序、`as_of` 正序取前
        `limit` 条展示，`pending_event_ids` 最多带 `scan_limit` 条（其余保持未读）。
        若同一 agent 已有一轮 `running` 的 run 带着未结算的补看账，返回 `None`
        （同一批未读不能同时挂到两轮上重复投递）。没有待补行返回 `None`。
        """

    async def claim_quiet_backlog_for_run(
        self,
        run_id: int,
        *,
        agent_id: UUID,
        event_ids: Sequence[int],
        now: datetime,
    ) -> None:
        """把本次补看的 event_id 清单记到 `run_record.quiet_backlog`（认领事务内）。

        只是「给过模型哪些未读」的运行账，**不改** `subscription_skip`；收尾成功才结算。
        """

    async def settle_quiet_backlog(self, run_id: int, *, now: datetime) -> int:
        """本轮成功收尾时按运行账把对应 `subscription_skip.digest_delivered_at` 置位。

        只处理 `run_record.state='ok'`；同一 run 重复调用幂等（按运行账里的
        `settled_at` 跳过）。返回本次真正标记的行数。运行账保留（附 `settled_at`
        供事后追溯），失败/超时由 `discard_quiet_backlog` 清掉。
        """

    async def discard_quiet_backlog(self, run_id: int) -> None:
        """本轮失败 / 超时 / 未执行：清掉取消失效 run 的补看账，未读保持待补。"""

    async def sum_tokens_since(self, agent_id: UUID, since: datetime) -> int:
        """`since` 之后这个 agent 计入预算的 token 总数（`run_record.token_billed` 求和）。

        token 预算（`budget.max_tokens_per_day` / 三级硬闸）的数据源。`token_billed`
        在收尾时就已定稿：拿到了 CLI 自报 usage 就是实测总量，没拿到（超时收尸、
        老 listener 不上报、CLI 不吐 usage）按 `budget.unmeasured_run_tokens` 记一笔估算
        ——**未计量不等于没消耗**，所以求和只读这一列，不看 `token_measured`。
        """
        ...

    async def sum_room_tokens_since(self, room_id: int, since: datetime) -> int:
        """`since` 之后这个群聊房间计入预算的 token 总数（单 room 日限额的数据源）。

        维度是「房间」而不是「房间里的某个 agent」：一个群里 N 个 agent 同时被 @，
        烧的是同一份额度，按 agent 汇总会被各自的上限稀释掉。
        """
        ...

    async def claim_wakes(
        self, *, limit: int, now: datetime, agent_id: UUID | None = None
    ) -> list[WakeItem]:
        """`FOR UPDATE SKIP LOCKED` 认领 queued 项（at-least-once）。

        `agent_id` 用于 SSE 长连接：只认领该 agent 的唤醒项，别的 agent 不受影响。
        """

    async def update_wake(
        self,
        wake_id: int,
        *,
        status: str,
        attempts: int | None = None,
        run_after: datetime | None = None,
        priority: int | None = None,
    ) -> None:
        """改唤醒项状态；`priority` 只在重放时按新刻度重算（队列刻度，越大越急）。"""

    async def list_wakes(
        self,
        *,
        agent_id: UUID | None = None,
        status: str | None = None,
        ready_at: datetime | None = None,
        limit: int = 50,
    ) -> list[WakeItem]: ...

    async def lock_wake(self, wake_id: int) -> WakeItem | None: ...

    async def get_wake(self, wake_id: int) -> WakeItem | None: ...

    async def list_wakes_for_event(self, event_id: int) -> list[WakeItem]:
        """一条事件的订阅命中列表（后台详情：投给了谁、各自什么状态）。"""

    async def list_wakes_for_events(self, event_ids: Sequence[int]) -> list[WakeItem]:
        """批量取多条事件的唤醒项（列表页算投递徽标，避免 N+1）。"""

    async def list_dead_letters(
        self, *, limit: int = 50, offset: int = 0
    ) -> tuple[int, list[tuple[WakeItem, EventRecord]]]:
        """死信视图：`(总数, [(唤醒项, 事件)])`，按 attempts 降序（死得越多越靠前）。"""

    async def purge_agent_wakes(self, agent_id: UUID) -> int:
        """删掉某 agent 的全部唤醒项（queued/done/dead 一起），返回删除行数。

        agent 删除时同事务调用：行的意义挂在本 agent 上，agent 没了就是垃圾。
        """

    async def purge_agent_policy(self, agent_id: UUID) -> int:
        """删该 agent 的 `wake_policy` 行（订阅声明）。返回删除行数。

        `DeleteAgent` 最后一步调用：订阅是唤醒的来源，源不断，清了队列还会再进。
        """

    async def purge_agent_runs(self, agent_id: UUID) -> int:
        """删该 agent 的 `run_record` 行（唤醒运行记录）。返回删除行数。"""

    async def inspect_orphan_wakes(self) -> dict[str, int]:
        """只读盘点 `agent` 行已不存在的行，按表分组。

        返回 ``{"wake_queue": n, "wake_policy": n, "run_record": n, "total": n}``。
        `total` 由实现给出：自检和路由读总数，不该各自再求和一遍。
        """

    async def purge_orphan_wakes(self) -> dict[str, int]:
        """删掉三张表里 `agent` 行已不存在的行，按表返回删除计数（含 `total`）。"""

    # -- 运行账 -----------------------------------------------------------

    async def list_runs(self, agent_id: UUID, limit: int = 50) -> Sequence[RunRecord]:
        """该 agent 最近的运行账（按 id 倒序）。"""
        ...

    async def list_runs_by_ids(self, ids: Sequence[int]) -> Sequence[RunRecord]:
        """按 id 批量取运行账（历史时间线先分页拿 id，再补齐明细，避免 N+1）。"""
        ...

    async def open_run(
        self,
        *,
        agent_id: UUID,
        session_id: str,
        origin: str = "",
        access: str = "held",
        room_id: int | None = None,
        trigger_event_id: int | None = None,
    ) -> RunRecord: ...

    async def close_run(
        self,
        run_id: int,
        *,
        state: str,
        outcome: str | None = None,
        failure_reason: str | None = None,
        token_used: int = 0,
        usage: TokenUsage | None = None,
        unmeasured_charge: int | None = None,
        ended_at: datetime | None = None,
    ) -> None:
        """收尾写账。`usage` 是 listener 自报的 token 明细：

        - 有 usage 且 `measured=True`：按明细落 `token_input/output/cache_*`，
          `token_billed = usage.total`（口径见 `usage.py`）；
        - 没有 usage 或 `measured=False`（超时收尸 / listener 没上报 / CLI 不吐）：
          落 `token_measured=False` + `token_billed = unmeasured_charge`，**不写 0**。

        **终态守卫**：只允许 `running → ok/failed/timeout` 迁移一次。对已终态的 run
        再调是幂等空操作（不抛、不改 state、不重置 `ended_at`）——at-least-once 下
        迟到的回调不能被当成第二次收尾。`failure_reason` 只在 failed/timeout 时有意义，
        落库后经 `RunRecord.failure_reason` 事后可查（conformance 契约）。

        唯一的例外是 token 账：命中终态守卫、库里这一轮还是 `token_measured=False`、
        这次又带了实测用量时，补写 `token_*`（见 `backfill_run_usage`）。因为 agent
        在轮内自己调 MCP `wake_done` 会先一步关账（那个入口没有 token 数），listener
        退出时才是真实用量到达的时刻——不补写就等于把这一轮丢掉。
        """
        ...

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        """把迟到的**实测**用量补写到已关账的 run 上（item 224）。

        只改 `token_*` / `usage_source`，不动 `state/outcome/ended_at`；只接受
        `usage.measured=True`，且只补一次（`token_measured=False` 进 WHERE，重复投递
        不累加）。返回是否真的写入。未计量的回调一律返回 `False`——估算值由
        `close_run` 负责，这里不许凭空造数。
        """
        ...

    async def summarize_usage_since(self, agent_id: UUID, since: datetime) -> UsageSummary:
        """`since` 之后这个 agent 的用量汇总（成本视图：实测 / 未计量 / 计入预算各多少）。

        拆开返回而不是只给一个总数，是为了让「已用 0」不出现歧义：`measured_tokens=0`
        且 `unmeasured_runs>0` 的 agent 是**未计量**，不是没花钱。
        """
        ...

    async def list_reapable_runs(
        self,
        *,
        now: datetime,
        grace_before: datetime,
        hard_cap_before: datetime,
    ) -> list[RunRecord]:
        """该被代关的 running run（存活判定，见 `docs/agent-bridge.md` §5）。

        三种情况一条判据兜住：
        - run 真的在跑：listener 心跳持续刷新 `last_heartbeat_at`，不满足 `grace_before`；
        - listener 死了：心跳停，`last_heartbeat_at` 过期 → 收；
        - CLI 退了但回调丢了：心跳还在，但 `active_runs` 里没有这个 run → `last_heartbeat_at`
          过期 → 收。
        老 listener（channel 不带 `run_liveness` 能力）没有心跳可报，只走 `hard_cap_before`
        硬上限，行为与改造前一致。
        """
        ...

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        """该会话**当前**的 run：优先最新一条 running，没有 running 才给最新一条。

        同一 session 会因超时重投攒下多条 run（`session_id = wake:{id}` 不变），
        不能直接取最早那条——那通常是已经被收掉的 timeout，`wake.done` 会关错行。
        """
        ...

    async def commit(self) -> None: ...


class RunHeartbeatPort(Protocol):
    """把 listener 报活的 run 打上时间戳（顺带落进行中的 token 进度）。"""

    async def touch_runs(
        self,
        *,
        agent_id: UUID,
        run_ids: Sequence[int],
        now: datetime,
        tokens: Mapping[int, int] | None = None,
    ) -> int:
        """返回**实际更新到的行数**。

        与 `run_ids` 不等说明 listener 报了个不存在的 run（或已收尾），
        属于客户端状态漂移，值得在自检里提一句。

        `tokens` 是 `{run_id: 本轮累计 token}`（item 111 / S3）：**只写进度列
        `token_live`**，不碰账目列。老 listener 不带它，行为与以前一致。
        """
        ...
