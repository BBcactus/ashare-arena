"""唤醒队列用例：认领 / 收尾 / 超时代关（`docs/agent-bridge.md` §5 容错契约）。

一次唤醒的账目关系：
    wake_queue 行  ──(认领)──►  run_record(session_id="wake:{id}", state=running)
                                  │
                       wake.done ─┴─► state=ok/failed + outcome
                       超时 5 分钟 ──► state=timeout（系统代关）
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.shared.events.domain.models import (
    RunRecord,
    RunState,
    WakeItem,
    WakeOutcome,
    access_for_origin,
)
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_utc

# `wake.done` 超时 5 分钟系统代关（agent-bridge §5）
WAKE_TIMEOUT_SECONDS = 1800
# 失败重试退避：5s / 30s / 2min，3 次后进死信（agent-bridge §5）
RETRY_BACKOFF_SECONDS = (5, 30, 120)
MAX_ATTEMPTS = len(RETRY_BACKOFF_SECONDS) + 1


def session_of(wake: WakeItem) -> str:
    """唤醒项 ↔ 运行会话号的唯一映射（wake.done 靠它回查）。"""
    return f"wake:{wake.id}"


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
            "next_scheduled": next_at.isoformat() if next_at else None,
            "idempotent": False,
        }


@dataclass(slots=True)
class FailWake:
    """一次唤醒失败：按退避重试，超过 3 次进死信（状态 dead）。"""

    store: EventStorePort

    async def execute(
        self, *, wake_id: int, run_id: int, reason: str = "", now: datetime | None = None
    ) -> str:
        now = now or now_utc()
        wakes = [w for w in await self.store.list_wakes(limit=1_000) if w.id == wake_id]
        attempts = wakes[0].attempts if wakes else MAX_ATTEMPTS
        if attempts >= MAX_ATTEMPTS:
            await self.store.update_wake(wake_id, status="dead")
            state = RunState.FAILED.value
        else:
            delay = RETRY_BACKOFF_SECONDS[min(attempts - 1, len(RETRY_BACKOFF_SECONDS) - 1)]
            await self.store.update_wake(
                wake_id, status="queued", run_after=now + timedelta(seconds=delay)
            )
            state = RunState.FAILED.value
        await self.store.close_run(run_id, state=state, outcome=None, ended_at=now)
        await self.store.commit()
        return state


@dataclass(slots=True)
class ReapTimeouts:
    """超时代关：`wake.done` 超过 5 分钟没调 → 系统代关记 timeout。"""

    store: EventStorePort
    timeout_seconds: int = WAKE_TIMEOUT_SECONDS

    async def execute(self, *, now: datetime | None = None) -> list[RunRecord]:
        now = now or now_utc()
        deadline = now - timedelta(seconds=self.timeout_seconds)
        stale = await self.store.list_running_runs(older_than=deadline)
        for run in stale:
            await self.store.close_run(
                run.id, state=RunState.TIMEOUT.value, outcome=None, ended_at=now
            )
            wake_id = _wake_id(run.session_id)
            if wake_id is not None:
                await self.store.update_wake(wake_id, status="dead")
        await self.store.commit()
        return stale


def _wake_id(session_id: str) -> int | None:
    """`wake:{id}` → id；非唤醒会话（chat/bridge）返回 None。"""
    if not session_id.startswith("wake:"):
        return None
    try:
        return int(session_id.split(":", 1)[1])
    except ValueError:
        return None
