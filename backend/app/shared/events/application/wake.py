"""唤醒队列用例：认领 / 收尾 / 超时代关（`docs/agent-bridge.md` §5 容错契约）。

一次唤醒的账目关系：
    wake_queue 行  ──(认领)──►  run_record(session_id="wake:{id}", state=running)
                                  │
                       wake.done ─┴─► state=ok/failed + outcome
                       心跳过期（90s）/ 硬上限（6h）──► state=timeout（系统代关，唤醒回队重试）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.shared.events.domain.liveness import (
    RUN_HARD_CAP_SECONDS,
    RUN_HEARTBEAT_GRACE_SECONDS,
)
from app.shared.events.domain.models import (
    RunRecord,
    RunState,
    WakeItem,
    WakeOutcome,
    access_for_origin,
)
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

# 老 listener 的硬上限（它们不上报 active_runs，只走 started_at 判据）。
# 语义变化：从「主判据」降级为「老 listener 兼容 + 兜底」，值保持 1800 不动。
WAKE_TIMEOUT_SECONDS = 1800
# 失败重试退避：5s / 30s / 2min，4 次尝试后进死信（agent-bridge §5）
RETRY_BACKOFF_SECONDS = (5, 30, 120)
MAX_ATTEMPTS = len(RETRY_BACKOFF_SECONDS) + 1
# 认领租约：claimed 后这么久还没开跑，判定进程崩了，回队列重投
CLAIM_LEASE_SECONDS = 120


def session_of(wake: WakeItem) -> str:
    """唤醒项 ↔ 运行会话号的唯一映射（wake.done 靠它回查）。"""
    return f"wake:{wake.id}"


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
        agent_id: int,
        now: datetime | None = None,
        limit: int = 20,
    ) -> list[WakeItem]:
        now = now or now_utc()
        queued = await self.store.list_wakes(agent_id=agent_id, status="queued", limit=limit)
        return [w for w in queued if w.run_after is None or w.run_after <= now]


@dataclass(slots=True)
class ClaimWakes:
    """认领待投递的唤醒项，并开一条运行账。

    认领时按**事件来源**定当次授权（`agent-listener.md` §6）：owner 显式指令 full，
    平台自动事件 held —— 落进 `run_record.access`，下单前置用它拦截。
    """

    store: EventStorePort

    async def execute(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
        agent_id: int | None = None,
    ) -> list[tuple[WakeItem, RunRecord]]:
        now = now or now_utc()
        claimed = await self.store.claim_wakes(limit=limit, now=now, agent_id=agent_id)
        result: list[tuple[WakeItem, RunRecord]] = []
        for wake in claimed:
            event = await self.store.get_event(wake.event_id)
            origin = event.origin if event is not None else ""
            run = await self.store.open_run(
                agent_id=wake.agent_id,
                session_id=session_of(wake),
                origin=origin,
                access=access_for_origin(origin).value,
            )
            await self.store.update_wake(wake.id, status="running")
            result.append((wake, run))
        await self.store.commit()
        return result


@dataclass(slots=True)
class CompleteWake:
    """`wake.done`：关运行账（outcome 必填，否则 agent 的「主动」会失联）。"""

    store: EventStorePort

    async def execute(
        self,
        *,
        session_id: str,
        outcome: WakeOutcome | str,
        summary: str = "",
        next_at: datetime | None = None,
        token_used: int = 0,
        now: datetime | None = None,
    ) -> dict:
        now = now or now_utc()
        if outcome not in {o.value for o in WakeOutcome}:
            raise InvalidArgument(
                "outcome 必须是 acted/noop/blocked", detail={"outcome": str(outcome)}
            )
        run = await self.store.get_run_by_session(session_id)
        if run is None:
            raise NotFound("会话不存在", detail={"session_id": session_id})
        if run.state != RunState.RUNNING.value:
            # 幂等：重复收尾不再改账
            await self.store.commit()
            return {
                "run_closed": True,
                "outcome": run.outcome,
                "next_scheduled": None,
                "idempotent": True,
            }
        await self.store.close_run(
            run.id, state=RunState.OK.value, outcome=outcome, token_used=token_used, ended_at=now
        )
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
        }


@dataclass(slots=True)
class FailWake:
    """一次唤醒失败（agent 主动报错）：按退避重试，用完额度进死信（状态 dead）。"""

    store: EventStorePort

    async def execute(
        self, *, wake_id: int, run_id: int, reason: str = "", now: datetime | None = None
    ) -> str:
        now = now or now_utc()
        wakes = [w for w in await self.store.list_wakes(limit=1_000) if w.id == wake_id]
        attempts = wakes[0].attempts if wakes else MAX_ATTEMPTS
        await _retry_or_dead(self.store, wake_id=wake_id, attempts=attempts, now=now)
        await self.store.close_run(
            run_id, state=RunState.FAILED.value, outcome=None, ended_at=now
        )
        await self.store.commit()
        return RunState.FAILED.value


@dataclass(slots=True)
class ReapTimeouts:
    """存活判定代关：run 最近没有被 listener 报活 → 系统代关记 timeout，唤醒按退避回队。

    **判据只有一条**：「这个 run 最近有没有被报活」。listener 的心跳带着本机在跑的
    `run_id`，平台据此给 run 打 `last_heartbeat_at`，于是三种情况自然区分开：

    - run 真的在跑 → 心跳持续报这个 run_id → 不收，跑多久都不收；
    - listener 死了 → 心跳停了 → `last_heartbeat_at` 过期 → 90 秒后收；
    - CLI 退了但回调丢了 → 心跳在，但 `active_runs` 里没这个 run_id → 同样过期 → 90 秒后收。

    30 分钟定时器**降级为 6 小时硬上限**（`RUN_HARD_CAP_SECONDS`），只防「listener
    活着但在撒谎」这种极端情况；不能直接删，删了就少一层保险。老 listener 不上报
    `run_liveness` 能力，只走硬上限，行为与改造前一致。

    超时**不直接进死信**：可恢复故障（重启 / 部署 / OOM）和逻辑死循环要能区分开，
    所以跟 `FailWake` 走同一套重试收尾（`_retry_or_dead`）。run 记录的 state 仍记
    `timeout` 而不是 `failed`——超时率统计不能跟主动报错混在一起。
    """

    store: EventStorePort
    #: 显式覆盖：传了就按时间收（运维手段），不传走活性判据。
    timeout_seconds: int | None = None

    async def execute(self, *, now: datetime | None = None) -> list[RunRecord]:
        now = now or now_utc()
        if self.timeout_seconds is not None:
            # 运维手段：按「started_at 距今超过 N 秒」强制收，两个分支都收敛到同一阈值
            stale = await self.store.list_reapable_runs(
                now=now,
                grace_before=now - timedelta(seconds=self.timeout_seconds),
                hard_cap_before=now - timedelta(seconds=self.timeout_seconds),
            )
        else:
            stale = await self.store.list_reapable_runs(
                now=now,
                grace_before=now - timedelta(seconds=RUN_HEARTBEAT_GRACE_SECONDS),
                hard_cap_before=now - timedelta(seconds=RUN_HARD_CAP_SECONDS),
            )
        for run in stale:
            await self.store.close_run(
                run.id, state=RunState.TIMEOUT.value, outcome=None, ended_at=now
            )
            wake_id = _wake_id(run.session_id)
            if wake_id is not None:
                wake = await self.store.get_wake(wake_id)
                if wake is not None:
                    await _retry_or_dead(
                        self.store, wake_id=wake_id, attempts=wake.attempts, now=now
                    )
        await self.store.commit()
        return stale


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
