"""发布事件用例：幂等落库 + 订阅匹配 + 入队（`docs/agent-bridge.md` §4-5）。

一条事件发布要过五道关：
1. **类型注册**：type 必须来自 `event-catalog.md`（未注册直接拒绝，防自造同义词）；
2. **幂等**：`dedupe_key` 唯一，重复发布返回首次事件、不重复入队；
3. **订阅匹配**：`wake_policy.on` 精确 / `market.*` 通配 + `where` 条件过滤；
3.5 **主角收敛**：`trading.*` / `risk.*` 带 `account_id` 时只投绑定该账户的 agent；
   `agent.*` 带 `agent_id` 时只投那个 agent（没带就回落为广播，见 `_scoped_agent_ids`）；
4. **回灌防护**：`origin=agent:{id}` 的事件 60 秒内不回灌同 agent（防自激）；
5. **注意力预算**：超每日唤醒配额只投 P0，P1/P2 丢弃（防刷屏）。
5.5 **唤醒冷却**（可选，`wake_cooldowns={type: 秒}`）：同一 agent 在窗口内已被同类事件叫醒过
   就只落库不叫醒。给「高频同质事件」用（如 3 分钟一轮的 `market.news_flash`）——
   预算闸只能事后丢弃，冷却能在窗口内主动合流，不浪费当日配额。

另外给「事件落库后」留了一个旁路钩子（`register_event_hook`）：站内信这类辅助链路
在**同事务、独立 SAVEPOINT** 里跑，失败只回滚它自己，不影响事件提交。
钩子由各域自己注册（`app/notification/application/dispatch.py`），事件中枢只认协议。
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.shared.events.domain.budget import BudgetLimits, day_start
from app.shared.events.domain.catalog import (
    SCHEDULE_TYPES,
    is_registered,
    severity_of,
)
from app.shared.events.domain.matching import (
    REFLOW_GUARD_SECONDS,
    MatchOutcome,
    match_subscription,
)
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    PublishReceipt,
)
from app.shared.events.domain.ports import AccountAudiencePort, EventStorePort
from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.time import CN_TZ, now_utc

logger = logging.getLogger(__name__)

# 回灌防护窗口在 `domain/matching.py`（重放共用同一口径），这里保留可导入的名字。
__all__ = [
    "COALESCED_WAKE_TYPES",
    "DEFAULT_MAX_WAKES_PER_DAY",
    "REFLOW_GUARD_SECONDS",
    "SKIP_COALESCED",
    "SKIP_ENQUEUE_CONFLICT",
    "SKIP_QUIET_HOURS",
    "SKIP_REFLOW",
    "SKIP_SCOPED_OUT",
    "SKIP_TOKEN_BUDGET",
    "SKIP_WAKE_BUDGET",
    "SKIP_WAKE_COOLDOWN",
    "PublishEvent",
    "register_event_hook",
]

# 默认每日唤醒预算（`agent-cycle-and-arena.md` §5 注意力预算）
DEFAULT_MAX_WAKES_PER_DAY = 100

# 跳过原因码：进 `PublishReceipt.skipped_reasons` 与日志，运维照着这几个词就能 grep。
# 预算类（quiet_hours / wake_budget / token_budget）说明「不是没订阅，是被限额挡住」，
# 投递类（reflow / scoped_out / coalesced / enqueue_conflict）说明「这条没投给它」。
SKIP_REFLOW = "reflow"
SKIP_SCOPED_OUT = "scoped_out"
SKIP_QUIET_HOURS = "quiet_hours"
SKIP_WAKE_BUDGET = "wake_budget"
SKIP_TOKEN_BUDGET = "token_budget"
SKIP_COALESCED = "coalesced"
SKIP_ENQUEUE_CONFLICT = "enqueue_conflict"
#: 唤醒冷却命中：事件已落库，只是这个 agent 在冷却窗口里已经被同类事件叫醒过了
SKIP_WAKE_COOLDOWN = "wake_cooldown"

#: P1/P2 之外也要合并唤醒的事件类型：人发来的指令离线排队时只叫醒一次。
#: 事件本身照旧逐条落库（消息不丢），listener 醒来把「同 batch 还没回复的用户消息」
#: 合成一轮 prompt（`agent/application/chat.py` 的 `ListPendingDirectives`）——
#: 不加这一条，owner 离线连发 5 条 = agent 回来跑 5 轮 CLI。
COALESCED_WAKE_TYPES = frozenset({"human.directive"})

# 事件落库后的旁路钩子（(store, event) -> None）。辅助链路必须自己兜异常：
# 事件中枢是核心链路，一个通知失败不能让整条业务链回滚。
EventHook = Callable[[EventStorePort, EventRecord], Awaitable[None]]

_event_hooks: list[EventHook] = []


def register_event_hook(hook: EventHook) -> None:
    """注册旁路钩子；重复注册同一函数是空操作（import 多次也安全）。"""
    if hook not in _event_hooks:
        _event_hooks.append(hook)


async def _run_hooks(store: EventStorePort, event: EventRecord) -> None:
    for hook in tuple(_event_hooks):
        await hook(store, event)


def _positive_int(raw: Any) -> int | None:
    """budget 里的正整数；缺省 / 0 / 脏数据一律 `None`（= 不限额）。

    `wake_policy.budget` 是 JSONB，历史数据里出现过字符串与浮点（`800000` vs
    `"800000"`），这里统一按整数解析，解析不出来**不当限额**——预算读错成 0 会让
    整条链路静音，比多叫醒一次危险得多。
    """
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _quiet_window(raw: Any) -> tuple[int, int] | None:
    """`quiet_hours=[start, end]`（上海小时）→ 元组；不合法或空窗口返回 `None`。

    `start == end` 按「不静默」处理（空区间），不是「静默 24 小时」——写反了不该
    让一个 agent 整天收不到唤醒。
    """
    if not isinstance(raw, list | tuple) or len(raw) != 2:
        return None
    try:
        start, end = (int(item) for item in raw)
    except (TypeError, ValueError):
        return None
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        return None
    return start, end


def _in_quiet_hours(moment: datetime, window: tuple[int, int]) -> bool:
    """上海墙上时间是否落在静默窗口里（`[23, 8]` 这种跨零点也算）。"""
    start, end = window
    hour = moment.astimezone(CN_TZ).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


#: 按账户收敛的事件前缀。`market.*` / `competition.*` 不带账户语义，照常广播。
_ACCOUNT_SCOPED_PREFIXES = ("trading.", "risk.")
#: 按 agent 收敛的事件前缀：事件主角就是 payload 里那个 agent（议程到点 / 生命周期）。
_AGENT_SCOPED_PREFIX = "agent."


def _parse_agent_id(raw: object) -> int | None:
    """把 payload 里的 id 解析成 int；bool / float / 杂七杂八一律不认。"""
    # bool 是 int 的子类，要排掉；float 也不认，免得把 `27.5` 截成 27 投给错的人。
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _account_scoped_account_id(event: EventRecord) -> int | None:
    """`trading.` / `risk.` 事件里带了合法 `account_id` 时返回它，否则 None（不收敛）。

    保守退化：payload 没带 / 不是数字都按广播投递——宁可多投一次，也不要因为某个事件
    忘了带 `account_id` 就静默丢掉唤醒。返回 `None` 与「账户没人绑」（返回空集）是两个
    不同的意思，调用方必须分开处理。
    """
    if not event.type.startswith(_ACCOUNT_SCOPED_PREFIXES):
        return None
    return _parse_agent_id(event.payload.get("account_id"))


def _agent_scoped_agent_id(event: EventRecord) -> int | None:
    """`agent.*` 事件里带了合法 `agent_id` 时返回它，否则 None（不收敛）。

    事故背景（2026-11-23）：`agent.agenda_due` 的 payload 带 `agent_id=3`，却被广播给
    所有订阅了 `agent.*` 的 agent，agent 4 醒来看到的是 agent 3 的议程。`agent.*` 的主角
    写得很明确，直接按 payload 收敛。退化规则与账户收敛一致：没带 / 不是数字就广播。
    """
    if not event.type.startswith(_AGENT_SCOPED_PREFIX):
        return None
    return _parse_agent_id(event.payload.get("agent_id"))


async def _scoped_agent_ids(
    event: EventRecord, audience: AccountAudiencePort | None
) -> set[int] | None:
    """这条事件只该投给哪些 agent；`None` 表示不收敛（广播）。

    - `agent.*` 带 `agent_id` → 只投该 agent（不需要 audience port）；
    - `trading.*` / `risk.*` 带 `account_id` 且装配了 audience → 投绑定该账户的 agent；
    - 其余情况（没带 id / 未装配 audience）→ `None`，保持广播。
    """
    agent_id = _agent_scoped_agent_id(event)
    if agent_id is not None:
        return {agent_id}
    account_id = _account_scoped_account_id(event)
    if account_id is not None and audience is not None:
        return await audience.agents_for_account(account_id)
    return None


@dataclass(slots=True)
class PublishEvent:
    """发布一条事件，返回投递回执。

    `audience` 为 `None` 时退回广播（现有测试与不关心账户的调用方不用改）：
    `trading.*` / `risk.*` 事件照常投给所有订阅者。
    """

    store: EventStorePort
    audience: AccountAudiencePort | None = None
    #: 三级 token 硬闸的取值（item 111 / S1）；`wake_policy.budget.max_tokens_per_day`
    #: 逐 agent 覆盖 agent 日档，没写就用这里的默认值（owner 定：100M 不动）
    limits: BudgetLimits = field(default_factory=BudgetLimits)
    #: 逐事件的唤醒冷却窗口（`{event_type: 秒}`），缺省不冷却（保持历史行为）。
    #: 只压「叫醒」不压「落库」：窗口内的事件照样进 `event` 表，agent 下次醒来一次读完。
    #: 为什么放在发布侧而不是 wake_policy：这是「事件源的固有频率」，跟订阅方偏好无关；
    #: 每个订阅者各配一遍 15 分钟，漏配一个就回到刷屏。
    wake_cooldowns: dict[str, int] | None = None

    async def execute(
        self,
        event: NewEvent,
        *,
        now: datetime | None = None,
        commit: bool = True,
    ) -> PublishReceipt:
        """发布一条事件。`commit=False` 用于「调用方自己管事务」的场景（如撮合成交同事务投事件）。"""
        now = now or now_utc()
        if not event.type:
            raise InvalidArgument("事件 type 必填")
        if not is_registered(event.type):
            raise InvalidArgument(
                f"未注册的事件类型 {event.type}，先在 docs/event-catalog.md 登记",
                detail={"type": event.type, "known": sorted(SCHEDULE_TYPES)[:0]},
            )
        # agent 不能自建 schedule tick（否则可无限自唤醒）
        if event.type in SCHEDULE_TYPES and event.origin.startswith("agent:"):
            raise Forbidden("agent 不能自建 schedule 事件（防自激）")

        record, created = await self.store.append(
            NewEvent(
                type=event.type,
                subject_type=event.subject_type,
                subject_id=event.subject_id,
                payload=event.payload,
                dedupe_key=event.dedupe_key or f"{event.type}:{event.subject_id}:{uuid.uuid4().hex}",
                origin=event.origin or "rule",
                severity=event.severity if event.severity is not None else severity_of(event.type),
                trace_id=event.trace_id,
                as_of=event.as_of or now,
            )
        )
        if not created:
            # 幂等命中：同 dedupe_key 已经发过，不再入队
            if commit:
                await self.store.commit()
            return PublishReceipt(event=record, created=False, woken_agents=[], skipped_agents=[])

        # 旁路（站内信等）：在提交之前、独立 savepoint 里跑，失败只回滚它自己
        await _run_hooks(self.store, record)

        policies = await self.store.list_policies()
        # 主角收敛一次算完（账户受众也不在循环里按 policy 查）：整条事件只有一个受众集合。
        scoped_agents = await _scoped_agent_ids(record, self.audience)
        woken: list[int] = []
        skipped: list[int] = []
        reasons: dict[int, str] = {}

        def skip(agent_id: int, reason: str) -> None:
            """记一条跳过：回执里可查、日志里可 grep（同一个原因只说一次）。"""
            skipped.append(agent_id)
            reasons[agent_id] = reason
            logger.info(
                "唤醒跳过 event=%s agent=%s reason=%s", record.id, agent_id, reason
            )

        for policy in policies:
            outcome = match_subscription(policy, record, now=now)
            if outcome is MatchOutcome.UNSUBSCRIBED or outcome is MatchOutcome.TARGETED_AWAY:
                continue
            # 回灌防护：agent 自己刚发的事件不回灌给它自己
            if outcome is MatchOutcome.REFLOW:
                skip(policy.agent_id, SKIP_REFLOW)
                continue
            # 主角收敛：交易/风控事件只投绑定该账户的 agent、agent 事件只投主角
            # （空集 = 一个都不投，与「不收敛」的 None 不同）
            if scoped_agents is not None and policy.agent_id not in scoped_agents:
                skip(policy.agent_id, SKIP_SCOPED_OUT)
                continue
            # 注意力预算：P0 永远投递（风控/止损不能被预算吞掉），P1/P2 超限丢弃。
            # 三道闸从便宜到贵：静默时段（纯内存）→ 唤醒笔数（count）→ token（sum）。
            if record.severity != 0:
                window = _quiet_window(policy.budget.get("quiet_hours"))
                if window is not None and _in_quiet_hours(now, window):
                    # 静默时段内不唤醒：事件照旧落库（agent 醒来能读到），只是不把它叫起来
                    skip(policy.agent_id, SKIP_QUIET_HOURS)
                    continue
                budget_limit = (
                    _positive_int(policy.budget.get("max_wakes_per_day"))
                    or DEFAULT_MAX_WAKES_PER_DAY
                )
                used = await self.store.count_wakes_since(
                    policy.agent_id, day_start(now)
                )
                if used >= budget_limit:
                    skip(policy.agent_id, SKIP_WAKE_BUDGET)
                    continue
                # token 闸：默认上限对所有 agent 生效，`wake_policy.budget.max_tokens_per_day`
                # 只用来逐 agent 调档（以前没写这个键 = 完全不拦，agent 3 就是这样裸奔的）
                token_limit = self.limits.with_policy(policy.budget).max_agent_tokens_per_day
                if token_limit > 0:
                    tokens = await self.store.sum_tokens_since(
                        policy.agent_id, day_start(now)
                    )
                    if tokens >= token_limit:
                        skip(policy.agent_id, SKIP_TOKEN_BUDGET)
                        continue
            # 唤醒冷却：窗口内已经叫醒过这个 agent 就不再叫（事件已落库）。
            # 放在预算闸之后：预算用光了才是主因（回执里要给 owner 看得见的原因是 wake_budget）。
            cooldown = (self.wake_cooldowns or {}).get(record.type, 0)
            if (
                cooldown > 0
                and record.severity != 0  # P0（风控/止损）不受冷却约束，永远叫醒
                and await self._woken_within(
                    policy.agent_id, record.type, now, cooldown
                )
            ):
                skip(policy.agent_id, SKIP_WAKE_COOLDOWN)
                continue
            # 合并：同类事件只留一条未认领的唤醒（agent 醒来后读事件流看全量）。
            # P1/P2 无差别合并；单聊 `human.directive` 也合并——agent 离线时连发多条，
            # 醒来由 listener 合并成一轮，队列里只留一条唤醒（否则 N 条消息 = N 轮 CLI）。
            # 群聊 directive 带 `room_id`（语义是「这条消息 @ 了你」），不能并。
            coalesce = record.severity != 0 or (
                record.type in COALESCED_WAKE_TYPES and not record.payload.get("room_id")
            )
            if coalesce and await self.store.has_pending_wake(policy.agent_id, record.type):
                skip(policy.agent_id, SKIP_COALESCED)
                continue
            enqueued = await self.store.enqueue_wake(
                event_id=record.id,
                agent_id=policy.agent_id,
                priority=min(policy.priority, record.severity),
                run_after=now + timedelta(seconds=int(policy.budget.get("coalesce_ms", 0)) / 1000),
            )
            if enqueued:
                woken.append(policy.agent_id)
            else:
                skip(policy.agent_id, SKIP_ENQUEUE_CONFLICT)
        if commit:
            await self.store.commit()
        return PublishReceipt(
            event=record,
            created=True,
            woken_agents=woken,
            skipped_agents=skipped,
            skipped_reasons=reasons,
        )

    async def _woken_within(
        self, agent_id: int, event_type: str, now: datetime, seconds: int
    ) -> bool:
        """该 agent 在 `seconds` 窗口内是否已被同类事件叫醒过。

        判据是 `find_events(agent_id=...)`——它按 `wake_queue` 反查「投递给该 agent 的事件」，
        也就是「真的入过队」，而不是「事件落库了」。为什么不看 `has_pending_wake`：那只认
        `queued`，agent 一认领（claimed/running）窗口就失效，3 分钟一轮的资讯流照样次次叫醒。
        `limit=1` 只为拿 count，不拉整页。
        """
        total, _ = await self.store.find_events(
            types=[event_type],
            agent_id=agent_id,
            since=now - timedelta(seconds=seconds),
            limit=1,
        )
        return total > 0

    async def recent_targets(
        self,
        *,
        event_type: str,
        room_id: int,
        since: datetime,
        limit: int = 200,
    ) -> set[int]:
        """房间维度滑窗：`since` 之后投过的 `event_type` 事件，都定向给了哪些 agent。

        为什么需要它：`execute` 的合并只按「同类型是否还有未认领唤醒」去重（P1/P2），
        一旦 agent 认领掉，下一条同类事件又会唤醒它——挡不住「10 条消息 = 10 次唤醒」。
        `room.digest` 的口径是「每 agent 每房间 10 分钟最多 1 条」，必须在发布前查
        窗口内已经投给谁，靠 `subject_type="room"` + `payload.target_agent_id` 收敛。

        一次调用最多扫 `limit` 条（每个房间每 10 分钟的 digest 条数受成员数约束，
        200 足够；超出部分按「最近优先」截断，最坏情况只是多合并一轮）。
        """
        events = await self.store.list_events(
            types=[event_type],
            subject_type="room",
            subject_id=str(room_id),
            since=since,
            limit=limit,
        )
        targets: set[int] = set()
        for event in events:
            agent_id = _parse_agent_id(event.payload.get("target_agent_id"))
            if agent_id is not None:
                targets.add(agent_id)
        return targets
