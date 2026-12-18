"""唤醒队列用例：认领 / 收尾 / 超时代关（`docs/agent-bridge.md` §5 容错契约）。

一次唤醒的账目关系：
    wake_queue 行  ──(认领)──►  run_record(session_id="wake:{id}", state=running)
                                  │
                       wake.done ─┴─► state=ok/failed + outcome
             心跳过期（90s）/ 该类型的分档上限 ──► state=timeout（系统代关，唤醒回队重试）

上限不是统一秒数：按任务类型分档，见 `domain/timeouts.py`（一个来源 = `core/config.py`）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from uuid import UUID

from app.shared.events.domain.budget import (
    LEVEL_AGENT_DAY,
    LEVEL_ROOM_DAY,
    BudgetLimits,
    BudgetVerdict,
    budget_exempt_reason,
    day_start,
    evaluate_daily,
    quiet_until,
)
from app.shared.events.domain.models import (
    RunRecord,
    RunState,
    WakeItem,
    WakeOutcome,
    access_for_origin,
)
from app.shared.events.domain.ports import EventStorePort
from app.shared.events.domain.timeouts import (
    StaleRun,
    TimeoutPolicy,
    describe_stale,
    find_stale_runs,
)
from app.shared.events.domain.usage import TokenUsage
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

logger = logging.getLogger(__name__)

# 失败重试退避：5s / 30s / 2min，4 次尝试后进死信（agent-bridge §5）
RETRY_BACKOFF_SECONDS = (5, 30, 120)
MAX_ATTEMPTS = len(RETRY_BACKOFF_SECONDS) + 1
# 认领租约：claimed 后这么久还没开跑，判定进程崩了，回队列重投
CLAIM_LEASE_SECONDS = 120


def session_of(wake: WakeItem) -> str:
    """唤醒项 ↔ 运行会话号的唯一映射（wake.done 靠它回查）。"""
    return f"wake:{wake.id}"


def expired_receipt_fact() -> dict:
    """过期回执的幂等回执：**什么都没动**，尤其是当前 run 与唤醒状态。

    `wake:{id}` 的 session 号是稳定的，同一唤醒被超时代关后会重新认领、开一条新
    run——同一个 session 下就有多条历史 run。旧 listener 跑完上一轮时回调的
    `wake.done` 带的是**已过期**的 run_id；如果按 session 收尾，会把正在跑的新一轮
    关掉并把唤醒落成 done（`agent-wake-flow.md` §过期回执）。

    所以这类回执一律按 run_id 判过期、原样回 `run_closed=False`：调用方（listener）
    可以安全丢弃，运维在日志里能看出「确实收到过、只是没落地」。
    """
    return {
        "run_closed": False,
        "idempotent": True,
        "run_expired": True,
        "reason": "expired",
    }


def _room_id(payload: dict) -> int | None:
    """群聊轮次的房间号（`human.directive` 载荷里的 `room_id`）。

    认不出就返回 None（= 不计房间额度）：脏载荷不该让整轮唤醒失败，也不该被
    硬塞进 0 号房间把别人的额度算它头上。
    """
    raw = payload.get("room_id")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


@dataclass(slots=True)
class PeekWakes:
    """只读看一眼队列（SSE 通知专用）：**绝不认领**。

    SSE 曾直接在服务端 `ClaimWakes` 再把载荷丢掉，listener 随即轮询拿不到已认领项，
    唤醒饿死成 dead（wake 88）。通知与认领从此彻底分离：SSE 只推 wake_id，
    认领只发生在 listener 自己的 `POST /wakes/claim`。
    """

    store: EventStorePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        now: datetime | None = None,
        limit: int = 20,
    ) -> list[WakeItem]:
        now = now or now_utc()
        return await self.store.list_wakes(agent_id=agent_id, status="queued", ready_at=now, limit=limit)


@dataclass(slots=True)
class ClaimWakes:
    """认领待投递的唤醒项，并开一条运行账。

    认领时按**事件来源**定当次授权（`agent-listener.md` §6）：owner 显式指令 full，
    平台自动事件 held —— 落进 `run_record.access`，下单前置用它拦截。

    认领也是**成本硬闸的最后一处关卡**（item 111 / S1，`domain/budget.py`）：投递侧
    已经按 agent 日限额拦了一道，但那是「发的时候」的判定，队列里积压的、并发投递的、
    以及群聊按房间汇总的额度，只有到认领这一刻才能算准。被挡的唤醒落 `status=skipped`
    （不是失败，不进失败率），原因记在 `self.rejected` 里给接口回执。
    """

    store: EventStorePort
    #: 三级限额；不传就用代码默认值（测试与手动触发够用，生产由路由按配置注入）
    limits: BudgetLimits = field(default_factory=BudgetLimits)
    #: 本次认领中被预算挡掉的唤醒（接口回执用；每次 execute 重置）
    rejected: list[dict] = field(default_factory=list)

    async def execute(
        self,
        *,
        limit: int = 20,
        commit: bool = True,
        now: datetime | None = None,
        agent_id: UUID | None = None,
    ) -> list[tuple[WakeItem, RunRecord]]:
        now = now or now_utc()
        day_start = self._day_start(now)
        self.rejected = []
        agent_used: dict[UUID, int] = {}
        room_used: dict[int, int] = {}
        claimed = await self.store.claim_wakes(limit=limit, now=now, agent_id=agent_id)
        result: list[tuple[WakeItem, RunRecord]] = []
        for wake in claimed:
            event = await self.store.get_event(wake.event_id)
            origin = event.origin if event is not None else ""
            event_type = event.type if event is not None else ""
            payload = event.payload if event is not None else {}
            if event_type in {"market.news_flash", "market.minute"} or wake.item_receipts:
                policies = await self.store.list_policies(agent_ids=[wake.agent_id])
                resume_at = quiet_until(now, policies[0].budget) if policies else None
                if resume_at is not None:
                    # 例如 22:45–23:00 的批次正好在静默开始时到期，留到早上。
                    await self.store.update_wake(
                        wake.id, status="queued", attempts=max(0, wake.attempts - 1), run_after=resume_at,
                    )
                    continue
            room_id = _room_id(payload)
            verdict = await self._blocked(
                wake=wake,
                event_type=event_type,
                room_id=room_id,
                day_start=day_start,
                agent_used=agent_used,
                room_used=room_used,
            )
            if verdict is not None:
                await self.store.update_wake(wake.id, status="skipped")
                self.rejected.append(
                    {"wake_id": wake.id, "agent_id": wake.agent_id, **verdict.as_dict()}
                )
                logger.warning(
                    "认领被预算拦下：wake=%s agent=%s level=%s used=%s limit=%s",
                    wake.id,
                    wake.agent_id,
                    verdict.level,
                    verdict.used,
                    verdict.limit,
                )
                continue
            run = await self.store.open_run(
                agent_id=wake.agent_id,
                session_id=session_of(wake),
                origin=origin,
                access=access_for_origin(origin).value,
                room_id=room_id,
                trigger_event_id=wake.event_id,
            )
            await self.store.update_wake(wake.id, status="running")
            result.append((wake, run))
        if commit:
            await self.store.commit()
        return result

    async def _blocked(
        self,
        *,
        wake: WakeItem,
        event_type: str,
        room_id: int | None,
        day_start: datetime,
        agent_used: dict[UUID, int],
        room_used: dict[int, int],
    ) -> BudgetVerdict | None:
        """这一条唤醒该不该被预算挡掉；不挡返回 None。

        房间档先判：它管的是「这个群今天烧了多少」，与事件类型无关——human 指令也不能
        在一个已经烧穿的房间里无限续。agent 档后判，人的指令与安全事件豁免。
        """
        if room_id is not None:
            if room_id not in room_used:
                room_used[room_id] = await self.store.sum_room_tokens_since(room_id, day_start)
            verdict = evaluate_daily(
                level=LEVEL_ROOM_DAY,
                limit=self.limits.max_room_tokens_per_day,
                used=room_used[room_id],
            )
            if not verdict.allowed:
                return verdict
        if budget_exempt_reason(event_type) is not None:
            return None
        if wake.agent_id not in agent_used:
            agent_used[wake.agent_id] = await self.store.sum_tokens_since(
                wake.agent_id, day_start
            )
        verdict = evaluate_daily(
            level=LEVEL_AGENT_DAY,
            limit=self.limits.max_agent_tokens_per_day,
            used=agent_used[wake.agent_id],
        )
        if not verdict.allowed:
            return verdict
        return None

    @staticmethod
    def _day_start(moment: datetime) -> datetime:
        return day_start(moment)


@dataclass(slots=True)
class CompleteWake:
    """`wake.done`：关运行账（outcome 必填，否则 agent 的「主动」会失联）。

    `usage` 是 listener 自报的 token 明细（item 111 / S1）。缺省即「未计量」——
    老 listener 不带这个字段，落 `token_measured=False` + 按每次估算记账，
    **不写 0**：写 0 等于宣称「这一轮没花钱」，预算就永远拦不住。

    `expected_run_id` 是调用方认领时拿到的 run（新 listener 的非批轮、批次回执的
    `run_id`）。**带了就以它为准**：与当前 run 不符即过期回执，回
    `expired_receipt_fact()` 且不碰任何状态。不带就沿用老语义按 session 收尾——
    老 listener 的纯文本唤醒没有 run 身份可对，这条兼容路径不能断。
    """

    store: EventStorePort

    async def execute(
        self,
        *,
        session_id: str,
        outcome: WakeOutcome | str,
        summary: str = "",
        next_at: datetime | None = None,
        token_used: int = 0,
        usage: TokenUsage | None = None,
        unmeasured_charge: int | None = None,
        expected_run_id: int | None = None,
        failed: bool = False,
        failure_code: str = "",
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        if outcome not in {o.value for o in WakeOutcome}:
            raise InvalidArgument(
                "outcome 必须是 acted/noop/blocked/partial",
                detail={"outcome": str(outcome)},
            )
        run = await self.store.get_run_by_session(session_id)
        if expected_run_id is not None and (run is None or run.id != expected_run_id):
            # 红线：过期回执绝不能按 session 关掉当前那一轮、更不能把唤醒落成 done。
            # run=None 也走这里（历史行被清理 / 会话已不存在），幂等比 NotFound 更稳。
            logger.info(
                "wake.done 忽略过期回执：session=%s 回执 run=%s 当前 run=%s",
                session_id,
                expected_run_id,
                run.id if run is not None else None,
            )
            return expired_receipt_fact()
        if run is None:
            raise NotFound("会话不存在", detail={"session_id": session_id})
        if run.state != RunState.RUNNING.value:
            # 幂等：重复收尾不再改 state/outcome/summary。**但迟到的实测用量要补写**：
            # agent 轮内自己调 MCP `wake_done` 会先一步把账关成「未计量」（那个入口
            # 没有 token 数），listener 进程退出时才带着真实用量回调。不补写就等于把
            # 这一轮的真实消耗丢掉、预算按估算值记（item 224）。
            backfilled = usage is not None and await self.store.backfill_run_usage(
                run.id, usage=usage
            )
            await self.store.commit()
            return {
                "run_closed": True,
                "outcome": run.outcome,
                "next_scheduled": None,
                "idempotent": True,
                "usage_backfilled": backfilled,
            }
        failure_reason: str | None = None
        if failed:
            # 显式失败（如 provider 在 prompt 已提交后报 quota/服务错误）：不能再把
            # RunRecord 落成 state=ok / failure_reason=NULL。保留可读类别前缀，正文
            # 已由 listener 脱敏；空原因也给稳定兜底，Admin 不显示空白。
            reason = " ".join(str(summary or "").split()).strip()
            code = "".join(str(failure_code or "").split())[:64]
            if not reason:
                reason = "provider 在接收本轮后失败，未返回可用结果"
            failure_reason = (f"{code}: {reason}" if code else reason)[:500]
        await self.store.close_run(
            run.id,
            state=(
                RunState.FAILED.value if failed else RunState.OK.value
            ),
            outcome=outcome,
            failure_reason=failure_reason,
            token_used=token_used,
            usage=usage,
            unmeasured_charge=unmeasured_charge,
            ended_at=now,
        )
        # 静默期普通事件补看：本轮成功收尾才把运行账里那批未读标成已补看；
        # 认领后崩溃 / 超时重投时旧 run 不会走到这里，未读保持待补（下一轮再给）。
        settle_backlog = getattr(self.store, "settle_quiet_backlog", None)
        if not failed and settle_backlog is not None:
            await settle_backlog(run.id, now=now)
        wake_id = _wake_id(session_id)
        if wake_id is not None:
            await self.store.update_wake(wake_id, status="done")
        await self.store.commit()
        return {
            "run_closed": True,
            "outcome": outcome,
            "summary": summary,
            "next_scheduled": to_beijing_iso(next_at) if next_at else None,
            "idempotent": False,
            "usage_backfilled": False,
            "failed": failed,
        }


@dataclass(slots=True)
class FailWake:
    """一次唤醒失败（agent 主动报错）：按退避重试，用完额度进死信（状态 dead）。

    支持逐项回执的 listener 在进程退出时报告遗漏项。失败尝试单独计量费用，
    已确认的事件保留结果，剩余成员按退避重新投递。
    """

    store: EventStorePort

    async def execute(
        self, *, wake_id: int, run_id: int, reason: str = "", now: datetime | None = None,
        usage: TokenUsage | None = None, unmeasured_charge: int | None = None,
    ) -> str:
        now = now or now_utc()
        wake = await self.store.get_wake(wake_id)
        attempts = wake.attempts if wake else MAX_ATTEMPTS
        await _retry_or_dead(self.store, wake_id=wake_id, attempts=attempts, now=now)
        await self.store.close_run(
            run_id,
            state=RunState.FAILED.value,
            outcome=None,
            failure_reason=reason or None,
            ended_at=now,
            usage=usage,
            unmeasured_charge=unmeasured_charge,
        )
        discard_backlog = getattr(self.store, "discard_quiet_backlog", None)
        if discard_backlog is not None:
            await discard_backlog(run_id)
        await self.store.commit()
        return RunState.FAILED.value


@dataclass(slots=True)
class RequeueUnexecutedWake:
    """本轮**根本没跑**（上游拒绝 / CLI 不存在）：关 run、唤醒按租约回队列，不消耗尝试额度。

    判据在 listener 侧（`daemon.unexecuted_upstream_reason`：`exit_code == 127`，或
    `auth`/`crash` 且零 token、零输出）。这类故障不是 agent 违约——2026-11-30 出口 IP
    不在腾讯 tokenhub 白名单的 50 分钟里，它把 4 个新闻批各 4 次尝试全部烧完进死信，
    79 条事件留在队列外（item 318）。所以这里刻意**不走** `FailWake`：

    - `attempts` 认领时已 +1，这里回退 1（与 `ReapStaleClaims` 同一语义：attempts
      记「真的执行过几次」，上游没让跑就不算一次）；
    - `run_after` 推迟 `CLAIM_LEASE_SECONDS`，与认领租约同节奏——上游持续故障时
      按 2 分钟试探恢复，而不是每 7 秒空转重试；
    - run 记 `failed` + 真实原因，但它从未执行，用量记「实测零」而不是按未计量估算
      5 万 token（`billed` 对未计量会估算入账，这里必须显式给 measured 的 0）。
    """

    store: EventStorePort
    lease_seconds: int = CLAIM_LEASE_SECONDS

    async def execute(
        self,
        *,
        session_id: str,
        reason: str = "",
        expected_run_id: int | None = None,
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        run = await self.store.get_run_by_session(session_id)
        if expected_run_id is not None and (run is None or run.id != expected_run_id):
            # 与 CompleteWake 同一条红线：过期回执不关当前 run、不动队列 attempts，
            # 否则旧 listener 一句「上游拒绝」就能把新一轮放回队列再跑一遍。
            logger.info(
                "wake.done（未执行）忽略过期回执：session=%s 回执 run=%s 当前 run=%s",
                session_id,
                expected_run_id,
                run.id if run is not None else None,
            )
            return expired_receipt_fact()
        wake_id = _wake_id(session_id)
        wake = await self.store.lock_wake(wake_id) if wake_id is not None else None
        run_closed = run is not None and run.state == RunState.RUNNING.value
        if run_closed and run is not None:
            await self.store.close_run(
                run.id,
                state=RunState.FAILED.value,
                outcome=WakeOutcome.BLOCKED.value,
                failure_reason=reason or None,
                ended_at=now,
                usage=TokenUsage(measured=True, source="unexecuted"),
            )
            discard_backlog = getattr(self.store, "discard_quiet_backlog", None)
            if discard_backlog is not None:
                await discard_backlog(run.id)
        requeued = False
        if run_closed and wake is not None and wake.status in ("claimed", "running"):
            await self.store.update_wake(
                wake.id,
                status="queued",
                attempts=max(wake.attempts - 1, 0),
                run_after=now + timedelta(seconds=self.lease_seconds),
            )
            requeued = True
        await self.store.commit()
        # `run_closed` 语义与 wake_done 其他分支一致：这次调用真的关掉了一条账；
        # 重复回调（run 已关）不二次回退 attempts，返回 run_closed=False 即可幂等。
        return {
            "run_closed": run_closed,
            "untried": True,
            "requeued": requeued,
            "outcome": WakeOutcome.BLOCKED.value,
            "reason": reason,
        }


@dataclass(slots=True)
class ReapTimeouts:
    """存活判定代关：run 最近没有被 listener 报活 / 过了自己那一档上限 → 代关记 timeout。

    **主判据还是「这个 run 最近有没有被报活」**。listener 的心跳带着本机在跑的
    `run_id`，平台据此给 run 打 `last_heartbeat_at`，于是三种情况自然区分开：

    - run 真的在跑 → 心跳持续报这个 run_id → 不收，跑多久都不收；
    - listener 死了 → 心跳停了 → `last_heartbeat_at` 过期 → 90 秒后收；
    - CLI 退了但回调丢了 → 心跳在，但 `active_runs` 里没这个 run_id → 同样过期 → 90 秒后收。

    **兜底上限按任务类型分档**（`domain/timeouts.py`，配置在 `core/config.py`）：
    agent 会话 6 小时、单次模型调用 1 小时、采集任务 30 分钟，认不出的类型落默认档。
    以前这里是一个 1800s 的统一阈值，把正常跑 30 分钟以上的长任务一并切掉（2026-11-23
    的 5 条 1814–1824s 超时）。老 listener 不上报 `run_liveness` 能力，只走自己类型的上限。

    超时**不直接进死信**：可恢复故障（重启 / 部署 / OOM）和逻辑死循环要能区分开，
    所以跟 `FailWake` 走同一套重试收尾（`_retry_or_dead`）。run 记录的 state 仍记
    `timeout` 而不是 `failed`——超时率统计不能跟主动报错混在一起。

    返回 `list[StaleRun]`：每条带类型、实际时长、用的上限与来源，日志/接口直接用它，
    调档时不用再猜「刚才那 5 条是按哪一档收的」。
    """

    store: EventStorePort
    #: 内置默认档 + 配置覆盖；不传就用代码里的默认值（测试与后台手动触发都够用）
    policy: TimeoutPolicy = field(default_factory=TimeoutPolicy)
    #: 显式覆盖：传了就按时间收（运维手段），不传走活性判据 + 分档上限。
    timeout_seconds: int | None = None

    async def execute(self, *, now: datetime | None = None) -> list[StaleRun]:
        now = now or now_utc()
        stale = await find_stale_runs(
            self.store, self.policy, now=now, force_seconds=self.timeout_seconds
        )
        reaped = []
        for item in stale:
            run = item.run
            wake_id = _wake_id(run.session_id)
            wake = await self.store.lock_wake(wake_id) if wake_id is not None else None
            if wake and wake.item_receipts:
                current = await self.store.get_run_by_session(run.session_id)
                if wake.status != "running" or not current or current.id != run.id or current.state != "running":
                    continue
            reaped.append(item)
            logger.warning("唤醒超时回收：%s", describe_stale(item))
            await self.store.close_run(
                run.id,
                state=RunState.TIMEOUT.value,
                outcome=None,
                # 判据原样落库（类型 / 实际时长 / 上限档 / 来源）：事后翻 run_record
                # 就知道这条是「心跳停了」还是「撞了分档硬上限」，不用再去猜日志
                failure_reason=describe_stale(item),
                ended_at=now,
            )
            discard_backlog = getattr(self.store, "discard_quiet_backlog", None)
            if discard_backlog is not None:
                await discard_backlog(run.id)
            if wake:
                await _retry_or_dead(self.store, wake_id=wake.id, attempts=wake.attempts, now=now)
        await self.store.commit()
        return reaped


@dataclass(slots=True)
class ReapStaleClaims:
    """认领后进程崩了：超租约还没开跑的唤醒回队列，不重复计次。

    `claim_wakes` 认领时已把 `attempts+1`；这里回退 1，让 `attempts` 保持
    「真的执行过几次」的语义，避免一次崩溃就吃掉重试额度。
    """

    store: EventStorePort
    lease_seconds: int = CLAIM_LEASE_SECONDS

    async def execute(self, *, now: datetime | None = None) -> list[WakeItem]:
        now = now or now_utc()
        deadline = now - timedelta(seconds=self.lease_seconds)
        requeued: list[WakeItem] = []
        for wake in await self.store.list_wakes(status="claimed", limit=500):
            if wake.claimed_at is not None and wake.claimed_at > deadline:
                continue
            run = await self.store.get_run_by_session(session_of(wake))
            if run is not None and run.state == RunState.RUNNING.value:
                continue
            await self.store.update_wake(
                wake.id, status="queued", attempts=max(wake.attempts - 1, 0)
            )
            requeued.append(wake)
        await self.store.commit()
        return requeued


@dataclass(slots=True)
class ReapOrphanWakes:
    """清掉三张表里 agent 行已不存在的残留行：`wake_queue` / `wake_policy` / `run_record`。

    agent 表在 identity 域，判据用 `NOT EXISTS` 子查询（同一数据库，不开跨域调用）：
    只有 `agent` 表真的没有这一行才算孤儿。**软删的 agent 行还在，它的行不删**——
    那批唤醒要留给 listener 认领后自己发现「agent 已删」再走 `agent.deleted` 流程。

    订阅（`wake_policy`）也清：只清队列的话，残留订阅会继续命中新事件、再长出新的
    `wake_queue` 孤儿，后台「谁订阅了 X」也会一直数出幽灵行。
    """

    store: EventStorePort

    async def execute(self) -> dict[str, int]:
        purged = await self.store.purge_orphan_wakes()
        await self.store.commit()
        return purged


def _wake_id(session_id: str) -> int | None:
    """`wake:{id}` → id；非唤醒会话（chat/bridge）返回 None。"""
    if not session_id.startswith("wake:"):
        return None
    try:
        return int(session_id.split(":", 1)[1])
    except ValueError:
        return None


async def _retry_or_dead(
    store: EventStorePort, *, wake_id: int, attempts: int, now: datetime
) -> None:
    """失败/超时的统一收尾：还没用完重试额度就按退避回队列，用完了进死信。

    `FailWake`（agent 主动报错）和 `ReapTimeouts`（系统判超时）是同一件事的两种触发源，
    收尾口径必须一致——否则「agent 报错会重试、卡死不会」这种不对称会在排查时骗人。
    """
    if attempts >= MAX_ATTEMPTS:
        await store.update_wake(wake_id, status="dead")
        return
    delay = RETRY_BACKOFF_SECONDS[min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
    await store.update_wake(
        wake_id, status="queued", run_after=now + timedelta(seconds=delay)
    )
