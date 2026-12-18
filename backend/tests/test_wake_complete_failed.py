"""`wake.done` 显式失败收尾（item 541）：provider 已接 prompt 后失败不能落成 state=ok。

`CompleteWake(failed=True, failure_code=...)` 必须关成 `failed` + `failure_reason`
（带类别前缀、空原因有兜底），但仍保留真实 usage 口径：未计量只按估算入账，
不能伪装成实测；幂等重放与过期回执不改状态；失败不收尾静默补看。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.shared.events.application.wake import CompleteWake
from app.shared.events.domain.budget import billed
from app.shared.events.domain.models import RunRecord, RunState
from app.shared.events.domain.usage import TokenUsage

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=UTC)
AGENT_ID = UUID("00000000-0000-0000-0000-000000000001")


class FakeStore:
    def __init__(self, *, state: str = RunState.RUNNING.value) -> None:
        self.run = RunRecord(
            id=7,
            agent_id=AGENT_ID,
            session_id="wake:7",
            state=state,
            outcome=None,
            token_used=0,
            started_at=NOW - timedelta(seconds=5),
            ended_at=None,
        )
        self.wakes: dict[int, dict] = {
            7: {"status": "running", "attempts": 1, "run_after": None}
        }
        self.close_calls: list[dict] = []
        self.settled: list[int] = []
        self.commits = 0

    async def get_run_by_session(self, session_id: str) -> RunRecord | None:
        return self.run if session_id == self.run.session_id else None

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
        self.close_calls.append(
            {
                "run_id": run_id,
                "state": state,
                "outcome": outcome,
                "failure_reason": failure_reason,
                "usage": usage,
                "unmeasured_charge": unmeasured_charge,
                "ended_at": ended_at,
            }
        )
        if self.run.state != RunState.RUNNING.value:
            return
        resolved, charge = billed(
            usage,
            token_used=token_used,
            unmeasured_run_tokens=unmeasured_charge,
        )
        self.run = replace(
            self.run,
            state=state,
            outcome=outcome,
            failure_reason=failure_reason or None,
            token_used=charge,
            token_measured=resolved.measured,
            token_input=resolved.input,
            token_output=resolved.output,
            token_cache_read=resolved.cache_read,
            token_cache_write=resolved.cache_write,
            token_billed=charge,
            usage_source=resolved.source,
            ended_at=ended_at or NOW,
        )

    async def settle_quiet_backlog(self, run_id: int, *, now: datetime) -> None:
        self.settled.append(run_id)

    async def update_wake(self, wake_id: int, *, status: str, **kwargs) -> None:
        self.wakes[wake_id]["status"] = status

    async def backfill_run_usage(self, run_id: int, *, usage: TokenUsage) -> bool:
        return False

    async def commit(self) -> None:
        self.commits += 1


async def test_complete_wake_failed_closes_run_as_failed_with_reason() -> None:
    store = FakeStore()
    usage = TokenUsage.unmeasured("acp")

    fact = await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="blocked",
        summary="Insufficient Balance",
        usage=usage,
        unmeasured_charge=50000,
        expected_run_id=7,
        failed=True,
        failure_code="quota",
        now=NOW,
    )

    assert fact["run_closed"] is True
    assert fact["failed"] is True
    assert fact["idempotent"] is False
    assert store.run.state == RunState.FAILED.value
    assert store.run.outcome == "blocked"
    assert store.run.failure_reason == "quota: Insufficient Balance"
    # 未计量：只能按估算入账，不能伪装成实测 token
    assert store.run.token_measured is False
    assert store.run.usage_source == "acp"
    assert store.run.token_used == 50000
    assert store.run.token_billed == 50000
    assert store.run.ended_at == NOW
    assert store.wakes[7]["status"] == "done"
    # 失败终态不把静默期未读事件标成已补看
    assert store.settled == []
    assert store.commits == 1


async def test_complete_wake_failed_without_reason_or_code_uses_stable_fallback() -> None:
    store = FakeStore()

    await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="blocked",
        summary="   ",
        failure_code="  ",
        failed=True,
        now=NOW,
    )

    assert store.run.state == RunState.FAILED.value
    assert store.run.failure_reason == "provider 在接收本轮后失败，未返回可用结果"


async def test_complete_wake_failed_is_idempotent_and_keeps_first_reason() -> None:
    store = FakeStore()
    first = await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="blocked",
        summary="quota exceeded",
        failure_code="quota",
        failed=True,
        now=NOW,
    )
    second = await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="blocked",
        summary="later duplicate",
        failure_code="uncertain",
        failed=True,
        now=NOW + timedelta(seconds=1),
    )

    assert first["failed"] is True and second["idempotent"] is True
    assert store.run.state == RunState.FAILED.value
    assert store.run.failure_reason == "quota: quota exceeded"
    assert len(store.close_calls) == 1  # 第二次在幂等分支返回，不再关账
    assert store.close_calls[0]["state"] == RunState.FAILED.value
    assert store.run.ended_at == NOW


async def test_complete_wake_expired_receipt_does_not_touch_failed_run() -> None:
    store = FakeStore()

    fact = await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="blocked",
        summary="Insufficient Balance",
        expected_run_id=99,
        failed=True,
        failure_code="quota",
        now=NOW,
    )

    assert fact["run_expired"] is True
    assert store.run.state == RunState.RUNNING.value
    assert store.run.failure_reason is None
    assert store.close_calls == []
    assert store.wakes[7]["status"] == "running"


async def test_complete_wake_success_still_closes_ok_and_settles_backlog() -> None:
    store = FakeStore()
    usage = TokenUsage(input=120, output=30, measured=True, source="acp")

    fact = await CompleteWake(store).execute(  # type: ignore[arg-type]
        session_id="wake:7",
        outcome="acted",
        usage=usage,
        expected_run_id=7,
        now=NOW,
    )

    assert fact["failed"] is False
    assert store.run.state == RunState.OK.value
    assert store.run.outcome == "acted"
    assert store.run.failure_reason is None
    assert store.run.token_measured is True
    assert store.run.token_billed == 150
    assert store.settled == [7]
    assert store.wakes[7]["status"] == "done"
