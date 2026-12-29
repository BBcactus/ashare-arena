"""发布事件用例：幂等落库 + 订阅匹配 + 入队（`docs/agent-bridge.md` §4-5）。

一条事件发布要过五道关：
1. **类型注册**：type 必须来自 `event-catalog.md`（未注册直接拒绝，防自造同义词）；
2. **幂等**：`dedupe_key` 唯一，重复发布返回首次事件、不重复入队；
3. **订阅匹配**：`wake_policy.on` 精确 / `market.*` 通配 + `where` 条件过滤；
3.5 **主角收敛**：`trading.*` / `risk.*` 带 `account_id` 时只投绑定该账户的 agent；
   `agent.*` 带 `agent_id` 时只投那个 agent（没带就回落为广播，见 `scoped_agent_ids`）；
4. **回灌防护**：`origin=agent:{id}` 的事件 60 秒内不回灌同 agent（防自激）；
5. **注意力预算**：超每日唤醒配额只投 P0，P1/P2 丢弃（防刷屏）。
5.5 **唤醒间隔**：采集的资讯按固定窗口完整组批，一批占一个唤醒名额。其余类型沿用冷却跳过。

另外给「事件落库后」留了一个旁路钩子（`register_event_hook`）：站内信这类辅助链路
在**同事务、独立 SAVEPOINT** 里跑，失败只回滚它自己，不影响事件提交。
钩子由各域自己注册（`app/notification/application/dispatch.py`），事件中枢只认协议。
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from app.shared.events.application.wake_signal import notify_wake_queued
from app.shared.events.domain.admin import GATE_SCOPED_OUT
from app.shared.events.domain.authorization import (
    DeliveryActor,
    actor_from_origin,
    ensure_delivery_authorized,
    self_targeted_event,
)
from app.shared.events.domain.budget import BudgetLimits, day_start, quiet_until
from app.shared.events.domain.catalog import (
    MAX_SELF_TRIGGERS_PER_DAY,
    SCHEDULE_TYPES,
    SELF_TRIGGER_TYPE,
    WAKE_BUDGET_EXHAUSTED_TYPE,
    is_registered,
    self_trigger_quota_key,
    severity_of,
)
from app.shared.events.domain.market_feed import MARKET_FEED, feed_settings, session_window
from app.shared.events.domain.matching import (
    REFLOW_GUARD_SECONDS,
    MatchOutcome,
    match_subscription,
)
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    PublishReceipt,
    WakePolicyRecord,
)
from app.shared.events.domain.ports import (
    AccountAudiencePort,
    DeliveryScopePort,
    EventStorePort,
)
from app.shared.events.domain.priority import (
    HUMAN_DIRECTIVE,
    MAX_WAKE_PRIORITY,
    wake_priority,
)
from app.shared.events.domain.quiet_news import QUIET_HOURS_SKIP_REASON
from app.shared.kernel.errors import Forbidden, InvalidArgument, RateLimited
from app.shared.kernel.time import now_utc
from app.shared.kernel.uuid_values import optional_uuid

logger = logging.getLogger(__name__)

# 回灌防护窗口在 `domain/matching.py`（重放共用同一口径），这里保留可导入的名字。
__all__ = [
    "COALESCED_WAKE_TYPES",
    "DEFAULT_MAX_WAKES_PER_DAY",
    "REFLOW_GUARD_SECONDS",
    "SKIP_COALESCED",
    "SKIP_ENQUEUE_CONFLICT",
    "SKIP_QUIET_HOURS",
    "SKIP_QUIET_QUEUED",
    "SKIP_REFLOW",
    "SKIP_SCOPED_OUT",
    "SKIP_TOKEN_BUDGET",
    "SKIP_WAKE_BUDGET",
    "SKIP_WAKE_COOLDOWN",
    "PublishEvent",
    "register_event_hook",
    "scoped_agent_ids",
]

# 默认每日唤醒预算（`agent-cycle-and-arena.md` §5 注意力预算）
DEFAULT_MAX_WAKES_PER_DAY = 100

# 跳过原因码：进 `PublishReceipt.skipped_reasons` 与日志，运维照着这几个词就能 grep。
# 预算类（quiet_hours / wake_budget / token_budget）说明「不是没订阅，是被限额挡住」，
# 投递类（reflow / scoped_out / coalesced / enqueue_conflict）说明「这条没投给它」。
SKIP_REFLOW = "reflow"
# 词表常量放在 domain，admin 的「为什么没投」重算与本文件共用同一个字面量。
SKIP_SCOPED_OUT = GATE_SCOPED_OUT
#: 静默丢弃（item 323 之前的老口径）：只落库、没进任何资讯批。静默期资讯摘要
#: （owner 2026-11-30）就是把这些行补进窗口结束后第一次唤醒。
SKIP_QUIET_HOURS = QUIET_HOURS_SKIP_REASON
#: 静默期资讯不丢唤醒：累计到窗口结束一起投（item 323）。只用于日志区分「静默丢弃」，
#: 不进 `subscription_skip`——这些事件确实进了队列，写进跳过表会和 `wake_id` 自相矛盾。
SKIP_QUIET_QUEUED = "quiet_queued"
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
COALESCED_WAKE_TYPES = frozenset({HUMAN_DIRECTIVE})

#: 即使同为 P1/P2 也**不合并**唤醒的事件类型：每一条 `agent.agenda_due` 是一个独立的
#: 议程实例（承诺还要按它逐次核验证据）。合并掉待唤醒的那条会让另一条议程永远停在
#: `due`——事件入了库，却没有任何唤醒去认领它。宁可让 agent 顺序处理，也不能静默吞掉。
NON_COALESCED_WAKE_TYPES = frozenset({"agent.agenda_due"})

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


def daily_wake_limit(budget: dict[str, Any]) -> int:
    if type(budget.get("max_wakes_per_day")) is int and budget["max_wakes_per_day"] == 0:
        return 0
    return _positive_int(budget.get("max_wakes_per_day")) or DEFAULT_MAX_WAKES_PER_DAY


def _news_due(now: datetime, seconds: int, delay_ms: int) -> datetime:
    if seconds > 0:
        # 按采集轮次的时间分窗。窗口只向前推进，同窗后来一条不能推迟到期时间。
        end = (int(now.timestamp()) // seconds + 1) * seconds
        return datetime.fromtimestamp(end, tz=now.tzinfo) + timedelta(milliseconds=delay_ms)
    return now + timedelta(milliseconds=delay_ms)


#: 按账户收敛的事件前缀。`market.*` / `competition.*` 不带账户语义，照常广播。
_ACCOUNT_SCOPED_PREFIXES = ("trading.", "risk.")
#: 按 agent 收敛的事件前缀：事件主角就是 payload 里那个 agent（议程到点 / 生命周期）。
_AGENT_SCOPED_PREFIX = "agent."


def _account_scoped_account_id(event: EventRecord) -> UUID | None:
    """`trading.` / `risk.` 事件里带了合法 `account_id` 时返回它，否则 None（不收敛）。

    保守退化：payload 没带 / 不是数字都按广播投递——宁可多投一次，也不要因为某个事件
    忘了带 `account_id` 就静默丢掉唤醒。返回 `None` 与「账户没人绑」（返回空集）是两个
    不同的意思，调用方必须分开处理。
    """
    if not event.type.startswith(_ACCOUNT_SCOPED_PREFIXES):
        return None
    return optional_uuid(event.payload.get("account_id"))


def _agent_scoped_agent_id(event: EventRecord) -> UUID | None:
    """`agent.*` 事件里带了合法 `agent_id` 时返回它，否则 None（不收敛）。

    事故背景（2026-11-23）：`agent.agenda_due` 的 payload 带 `agent_id=3`，却被广播给
    所有订阅了 `agent.*` 的 agent，agent 4 醒来看到的是 agent 3 的议程。`agent.*` 的主角
    写得很明确，直接按 payload 收敛。退化规则与账户收敛一致：没带 / 不是数字就广播。
    """
    if not event.type.startswith(_AGENT_SCOPED_PREFIX):
        return None
    return optional_uuid(event.payload.get("agent_id"))


async def scoped_agent_ids(
    event: EventRecord, audience: AccountAudiencePort | None
) -> set[UUID] | None:
    """这条事件只该投给哪些 agent；`None` 表示不收敛（广播）。

    - `agent.*` 带 `agent_id` → 只投该 agent（不需要 audience port）；
    - `trading.*` / `risk.*` 带 `account_id` 且装配了 audience → 投绑定该账户的 agent；
    - 其余情况（没带 id / 未装配 audience）→ `None`，保持广播。

    后台闭环视图的重算也走这里：主角收敛的规则只有一份，详情页与真实投递同口径。
    """
    agent_id = _agent_scoped_agent_id(event)
    if agent_id is not None:
        return {agent_id}
    if event.type.startswith(_AGENT_SCOPED_PREFIX) and event.payload.get("agent_id") is not None:
        return set()
    account_id = _account_scoped_account_id(event)
    if account_id is not None and audience is not None:
        return await audience.agents_for_account(account_id)
    if account_id is None and event.type.startswith(_ACCOUNT_SCOPED_PREFIXES) and event.payload.get("account_id") is not None:
        return set()
    return None


@dataclass(slots=True)
class PublishEvent:
    """发布一条事件，返回投递回执。

    `audience` 为 `None` 时退回广播（现有测试与不关心账户的调用方不用改）：
    `trading.*` / `risk.*` 事件照常投给所有订阅者。
    """

    store: EventStorePort
    audience: AccountAudiencePort | None = None
    #: 投递授权（`domain/authorization.py`）：agent 来源的事件只允许投给自己 / 同 owner
    #: 的 agent / 同一房间成员。`None` 时跨 agent 投递一律拒绝（fail-closed）；
    #: 只投给自己的事件不需要它。
    delivery_scope: DeliveryScopePort | None = None
    #: 调用方身份；缺省按 `event.origin` 推导（进程内调用都自己写 origin）。
    actor: DeliveryActor | None = None
    #: 三级 token 硬闸的取值（item 111 / S1）；`wake_policy.budget.max_tokens_per_day`
    #: 逐 agent 覆盖 agent 日档，没写就用这里的默认值（owner 定：100M 不动）
    limits: BudgetLimits = field(default_factory=BudgetLimits)
    #: 逐事件的唤醒冷却窗口（`{event_type: 秒}`），缺省不冷却（保持历史行为）。
    #: 只压「叫醒」不压「落库」：窗口内的事件照样进 `event` 表，agent 下次醒来一次读完。
    #: 来源默认值。订阅者可用 budget.cooldown_seconds_by_type 覆盖各类事件的间隔。
    wake_cooldowns: dict[str, int] | None = None
    market_feed_open: bool = False

    async def execute(
        self,
        event: NewEvent,
        *,
        now: datetime | None = None,
        commit: bool = True,
        wake_agents: bool = True,
    ) -> PublishReceipt:
        """发布一条事件。`commit=False` 用于「调用方自己管事务」的场景（如撮合成交同事务投事件）。

        `wake_agents=False` 用于**运营侧事件**（如日终新鲜度汇总）：事件照常落库并跑
        旁路钩子（站内信），但跳过 `wake_policy` 匹配，杜绝 agent 被 system.* 叫醒。
        目录里 `system.*` 的口径是「不唤醒 agent」，这里是该口径的代码闸。
        """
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
        # 投递授权：agent 来源的事件只能是「投给自己 / 同 owner 的 agent / 同一房间成员」。
        # 必须在 append/入队之前判定（拒绝不能留下 event / wake_queue 残留）。
        actor = self.actor or actor_from_origin(event.origin)
        if event.type == SELF_TRIGGER_TYPE and actor.kind == "agent" and actor.agent_id is not None:
            event = self_targeted_event(event, actor.agent_id)
        await ensure_delivery_authorized(
            event, actor, self.delivery_scope, wake_agents=wake_agents
        )
        # 自建触发配额在**发布层**生效（item 92）：专用端点 `/events/self-trigger`
        # 与通用 `POST /events` 走同一个 PublishEvent，换端点/换 severity 都不能绕过。
        # 并发下 count → insert 是竞态（审计 P2-1）：先拿事务级 advisory lock 把同一
        # agent 当天的配额判定串行化，锁持有到本次插入提交（跨进程生效）。
        if event.type == SELF_TRIGGER_TYPE and event.origin.startswith("agent:"):
            await self.store.lock_publish_quota(
                key=self_trigger_quota_key(
                    event.origin, day_start(now).date().isoformat()
                )
            )
            used = await self.store.count_events(
                types=[SELF_TRIGGER_TYPE], origin=event.origin, since=day_start(now)
            )
            if used >= MAX_SELF_TRIGGERS_PER_DAY:
                raise RateLimited(
                    f"自建触发事件每天限 {MAX_SELF_TRIGGERS_PER_DAY} 条（防自激）",
                    detail={"used": used, "limit": MAX_SELF_TRIGGERS_PER_DAY},
                )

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

        if not wake_agents:
            # 运营侧事件：只落库 + 旁路通知，不读 wake_policy、不入 wake_queue。
            if commit:
                await self.store.commit()
            return PublishReceipt(
                event=record, created=True, woken_agents=[], skipped_agents=[]
            )

        policies = await self.store.list_policies()
        # 主角收敛一次算完（账户受众也不在循环里按 policy 查）：整条事件只有一个受众集合。
        scoped_agents = await scoped_agent_ids(record, self.audience)
        woken: list[UUID] = []
        batched: list[UUID] = []
        skipped: list[UUID] = []
        reasons: dict[UUID, str] = {}
        #: 撞唤醒预算的 agent → 当日用量（用于记录跳过之后发一条可观察信号，item 583）
        wake_budget_hits: dict[UUID, tuple[int, int]] = {}

        def skip(agent_id: UUID, reason: str) -> None:
            """记一条跳过：回执里可查、日志里可 grep（同一个原因只说一次）。"""
            skipped.append(agent_id)
            reasons[agent_id] = reason
            logger.info(
                "唤醒跳过 event=%s agent=%s reason=%s", record.id, agent_id, reason
            )

        for policy in sorted(policies, key=lambda policy: policy.agent_id):
            if (self.market_feed_open and record.type == "market.news_flash"
                    and MARKET_FEED in policy.subscribe_on and "news" in feed_settings(policy.budget)["modules"]):
                policy = replace(policy, subscribe_on=[*policy.subscribe_on, record.type])
            outcome = match_subscription(policy, record, now=now)
            # 订阅级别上限：比 max_severity 更吵的事件照旧落库，但不叫醒这个 agent。
            # 与 where 不匹配同口径——不算「唤醒被跳过」，不写 subscription_skip。
            if outcome in (
                MatchOutcome.UNSUBSCRIBED,
                MatchOutcome.TARGETED_AWAY,
                MatchOutcome.SEVERITY_CAPPED,
            ):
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
            # 已预留名额的资讯批次仍可追加，只有新批次消耗一个唤醒名额。
            cooldown = (self.wake_cooldowns or {}).get(record.type, 0)
            overrides = policy.budget.get("cooldown_seconds_by_type")
            if isinstance(overrides, dict):
                value = overrides.get(record.type)
                if type(value) is int and 0 <= value <= 2_147_483_647:
                    cooldown = value
            news_batch = (
                record.type == "market.news_flash" and record.origin == "rule"
                and record.subject_type == "news" and record.severity != 0
            )
            delay_ms = int(policy.budget.get("coalesce_ms", 0))
            # 人类指令是交互链路：首条消息立即到期，不能等 `coalesce_ms` 的批量窗口
            # （否则首轮被拖 ~10s，期间后续消息还会被当成并入同一轮，item 564）。
            # 队列派发的指令由 chat_queue 自己按逐条/合并模式排序，同样不吃发布延迟。
            queue_dispatched = bool(record.payload.get("queue_dispatched"))
            if record.type == HUMAN_DIRECTIVE or queue_dispatched:
                due = now
            else:
                due = _news_due(now, cooldown, delay_ms) if news_batch else now + timedelta(milliseconds=delay_ms)
            # 静默时段（item 323）：资讯不丢唤醒，累计到静默结束一起投；其余类型仍只落库不叫醒。
            # 静默结束晚于普通合批窗口时以静默结束为准（取较晚者），同一静默窗口内所有资讯
            # 共用同一个 due，`append_to_news_batch` 据此把它们并进同一个批次。
            quiet_end = quiet_until(now, policy.budget) if record.severity != 0 else None
            quiet_queued = news_batch and quiet_end is not None
            if quiet_queued and due < quiet_end:
                due = quiet_end
            # 实时行情与资讯互斥投递（item 325）：交易时段内、agent 订了实时行情时，资讯不再
            # 单独开批，优先并入待领的行情唤醒（`attach_ready_market_event`，同一事件只认一份
            # 状态）。没有可用行情批时退回独立资讯批，行情 tick 到期仍可并进来。
            feed_ride = (
                news_batch and not quiet_queued
                and MARKET_FEED in policy.subscribe_on
                and session_window(now) is not None
            )
            accepts_receipts = False
            if record.severity != 0:
                if quiet_end is not None and not quiet_queued:
                    # 静默时段内不唤醒：事件照旧落库（agent 醒来能读到），只是不把它叫起来
                    skip(policy.agent_id, SKIP_QUIET_HOURS)
                    continue
                # 静默期资讯累计跳过「当日」token 闸与唤醒笔数闸：这两道闸按今天算，
                # 今天耗尽的额度不能把明早才投的资讯吞掉；认领侧的 token 硬闸仍然生效。
                if not quiet_queued:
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
                if news_batch and not feed_ride and (size := await self.store.append_to_news_batch(
                    policy.agent_id, record.id, due, merge_pending=quiet_queued
                )):
                    # 已经预留过一次唤醒额度。最后一个可用批次仍能接收整个窗口的新闻。
                    batched.append(policy.agent_id)
                    if quiet_queued:
                        logger.info(
                            "静默累计资讯 event=%s agent=%s reason=%s count=%d due=%s",
                            record.id, policy.agent_id, SKIP_QUIET_QUEUED, size, due,
                        )
                    continue
                want_attach = feed_ride or (
                    not news_batch and not cooldown and MARKET_FEED in policy.subscribe_on
                    and record.origin in {"rule", "scheduler"} and not record.payload.get("room_id")
                    and record.type.startswith(("market.", "trading.", "risk."))
                )
                if want_attach:
                    accepts_receipts, attached = await self.store.attach_ready_market_event(
                        policy.agent_id, record, due, wake_priority(policy.priority, record.severity),
                    )
                    if attached:
                        batched.append(policy.agent_id)
                        continue
                if not quiet_queued:
                    used, limit = await self._wake_budget_usage(policy, now)
                    if limit > 0 and used >= limit:
                        skip(policy.agent_id, SKIP_WAKE_BUDGET)
                        wake_budget_hits[policy.agent_id] = (used, limit)
                        continue
            # 唤醒冷却：窗口内已经叫醒过这个 agent 就不再叫（事件已落库）。
            # 放在预算闸之后：预算用光了才是主因（回执里要给 owner 看得见的原因是 wake_budget）。
            if (
                not news_batch and cooldown > 0
                and record.severity != 0  # P0（风控/止损）不受冷却约束，永远叫醒
                and await self.store.has_recent_wake(
                    policy.agent_id, record.type, now - timedelta(seconds=cooldown)
                )
            ):
                skip(policy.agent_id, SKIP_WAKE_COOLDOWN)
                continue
            # 合并：同类事件只留一条未认领的唤醒（agent 醒来后读事件流看全量）。
            # P1/P2 无差别合并；单聊 `human.directive` 也合并——agent 离线时连发多条，
            # 醒来由 listener 合并成一轮，队列里只留一条唤醒（否则 N 条消息 = N 轮 CLI）。
            # 群聊 directive 带 `room_id`（语义是「这条消息 @ 了你」），不能并。
            coalesce = (
                record.severity != 0 and record.type not in NON_COALESCED_WAKE_TYPES
            ) or (
                record.type in COALESCED_WAKE_TYPES and not record.payload.get("room_id")
            )
            # chat_queue 已为每条派发建好队列项并 mark_sent：若这里再被同类合并跳过，
            # 事件落库却没有对应唤醒，到期的那条唤醒会把所有 sent 未答消息误并成一轮
            # （item 564）。队列派发一律不参与发布侧合并，由队列模式决定串行/合并。
            if (not queue_dispatched and not accepts_receipts and record.type != MARKET_FEED
                    and not news_batch and coalesce
                    and await self.store.has_pending_wake(policy.agent_id, record.type)):
                skip(policy.agent_id, SKIP_COALESCED)
                continue
            enqueue = self.store.enqueue_news_batch if news_batch or record.type == MARKET_FEED else self.store.enqueue_wake
            # 人类指令是交互链路：无论订阅档位/事件级别怎么配，入队一律最高档（`priority DESC`
            # 认领，所以 owner 的消息永远排在行情/定时批前面）。其余类型按 P 级换算。
            priority = (
                MAX_WAKE_PRIORITY
                if record.type == HUMAN_DIRECTIVE
                else wake_priority(policy.priority, record.severity)
            )
            enqueued = await enqueue(
                event_id=record.id,
                agent_id=policy.agent_id,
                priority=priority,
                run_after=due,
            )
            if enqueued:
                if quiet_queued:
                    # 静默期资讯新建批次：唤醒已排到静默结束，现在还不到认领时刻，
                    # 记成「已合批」而不是「已唤醒」。
                    batched.append(policy.agent_id)
                    logger.info(
                        "静默累计资讯 event=%s agent=%s reason=%s count=1 due=%s",
                        record.id, policy.agent_id, SKIP_QUIET_QUEUED, due,
                    )
                else:
                    woken.append(policy.agent_id)
                    if record.type == HUMAN_DIRECTIVE:
                        # 入队即唤醒：SSE 心跳立刻去看队列，不等下一个 tick（`application/wake_signal.py`）
                        notify_wake_queued()
            else:
                skip(policy.agent_id, SKIP_ENQUEUE_CONFLICT)
        # 被定向/账户范围排除的事件不能出现在其他 owner 的订阅明细中。
        visible_reasons = {
            agent_id: reason for agent_id, reason in reasons.items()
            if reason != SKIP_SCOPED_OUT and (scoped_agents is None or agent_id in scoped_agents)
        }
        if visible_reasons:
            await self.store.record_subscription_skips(record.id, visible_reasons)
        # 唤醒预算耗尽可见信号：跳过记录已经落库，按 agent 当日汇总一次；信号本身
        # `wake_agents=False`，不读订阅、不入唤醒队列、不消耗预算，杜绝递归。
        for agent_id, (used, limit) in wake_budget_hits.items():
            if visible_reasons.get(agent_id) != SKIP_WAKE_BUDGET:
                continue
            await self._emit_wake_budget_exhausted(
                agent_id, used=used, limit=limit, now=now
            )
        if commit:
            await self.store.commit()
        return PublishReceipt(
            event=record,
            created=True,
            woken_agents=woken,
            skipped_agents=skipped,
            skipped_reasons=reasons,
            batched_agents=batched,
        )

    async def _wake_budget_usage(
        self, policy: WakePolicyRecord, now: datetime
    ) -> tuple[int, int]:
        """返回 `(当日已用唤醒次数, 每日上限)`；上限 0 表示不限。"""
        used = await self.store.count_wakes_since(policy.agent_id, day_start(now))
        return used, daily_wake_limit(policy.budget)

    async def _wake_limit_reached(self, policy: WakePolicyRecord, now: datetime) -> bool:
        used, limit = await self._wake_budget_usage(policy, now)
        return limit > 0 and used >= limit

    async def _emit_wake_budget_exhausted(
        self,
        agent_id: UUID,
        *,
        used: int,
        limit: int,
        now: datetime,
    ) -> None:
        """唤醒预算耗尽时每 agent 每上海自然日发一条摘要事件（item 583）。

        - `wake_agents=False`：只落库 + 旁路通知，不参与 `wake_policy` 匹配，所以
          不会被同一个已经耗尽的预算再次吞掉，也不会递归进入本方法；
        - `dedupe_key` 含 agent 与上海日期：同日多次撞闸只保留第一条（并发由
          `event.dedupe_key` 唯一约束兜底），不刷屏；
        - 不改 `wake_queue` / `subscription_skip` / `count_wakes_since` 的口径。
        """
        day = day_start(now)
        day_iso = day.date().isoformat()
        skip_count = await self.store.count_subscription_skips_since(
            agent_id, day, reason=SKIP_WAKE_BUDGET
        )
        payload = {
            "agent_id": str(agent_id),
            "day": day_iso,
            "daily_wake_limit": limit,
            "wakes_used": used,
            "wake_skip_count": skip_count,
            "summary": (
                f"今日唤醒 {used}/{limit} 次已达上限，"
                f"截至 {day_iso} 共 {skip_count} 条事件因 wake_budget 未入队"
            ),
        }
        await PublishEvent(self.store).execute(
            NewEvent(
                type=WAKE_BUDGET_EXHAUSTED_TYPE,
                subject_type="agent",
                subject_id=str(agent_id),
                payload=payload,
                dedupe_key=f"{WAKE_BUDGET_EXHAUSTED_TYPE}:{agent_id}:{day_iso}",
                origin="system",
                severity=severity_of(WAKE_BUDGET_EXHAUSTED_TYPE),
                as_of=now,
            ),
            now=now,
            commit=False,
            wake_agents=False,
        )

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
            agent_id = optional_uuid(event.payload.get("target_agent_id"))
            if agent_id is not None:
                targets.add(agent_id)
        return targets
