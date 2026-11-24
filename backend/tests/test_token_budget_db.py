"""成本计量与硬闸（item 111 / S1）的真库契约。

为什么必须真库：这一片的全部判据都是**SQL 聚合**——
`sum(run_record.token_billed)`（agent 日档）、`sum(...) where room_id=...`（房间日档）、
`summarize_usage_since` 的「实测 / 未计量」两列分开统计。假存储测不出
「未计量被当成 0」这类 bug（那正是 S1 之前 `token_used` 恒 0 的原因），也测不出
`close_run` 到底往哪几列写了什么。

隔离 schema：只建 event / run_record / wake_queue 三张表，跑完 DROP，不碰公共
`alembic_version` 与别的 worker 正在用的业务表。连不上库就 skip（与 conftest 同口径）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from app.shared.events.application.wake import ClaimWakes
from app.shared.events.domain.budget import (
    CODE_TOKEN_BUDGET,
    LEVEL_AGENT_DAY,
    LEVEL_ROOM_DAY,
    BudgetLimits,
)
from app.shared.events.domain.usage import TokenUsage

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCHEMA = "test_token_budget_db"
AGENT_ID = 7
OTHER_AGENT_ID = 8
OTHER_ROOM_ID = 66
CN = timezone(timedelta(hours=8))
NOW = datetime(2026, 11, 24, 10, 0, tzinfo=CN)  # 上海 10:00，跨日边界由 day_start 保证
LIMIT = 1_000


class LiveSchema:
    """真库 + 隔离 schema（三张表：event / run_record / wake_queue）。"""

    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None
        self._seq = 0

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 只当上下文用
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.core.config import settings
        from app.shared.events.infrastructure.models import (
            Event,
            WakeQueue,
        )
        from app.shared.events.infrastructure.models import (
            RunRecord as RunRecordRow,
        )
        from app.shared.infra.db import Base

        self.engine = create_async_engine(settings.database_url)
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            await self.engine.dispose()
            pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
            await conn.execute(text(f"CREATE SCHEMA {SCHEMA}"))
            await conn.execute(text(f"SET search_path TO {SCHEMA}"))
            await conn.run_sync(
                lambda sync_conn: Base.metadata.create_all(
                    sync_conn,
                    tables=[
                        Event.__table__,
                        RunRecordRow.__table__,
                        WakeQueue.__table__,
                    ],
                )
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {SCHEMA}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        await self.engine.dispose()

    # -- 布置 --------------------------------------------------------------

    async def seed_run(
        self,
        *,
        agent_id: int = AGENT_ID,
        room_id: int | None = None,
        usage: TokenUsage | None = None,
        started: datetime | None = None,
    ) -> int:
        """开一条真实运行账并收尾（走 `SqlEventStore` 的真 `close_run`）。"""
        from app.shared.events.infrastructure.sql_store import SqlEventStore

        store = SqlEventStore(self.session)
        run = await store.open_run(
            agent_id=agent_id,
            session_id=f"wake:{started or NOW}",
            origin="schedule",
            access="held",
            room_id=room_id,
        )
        await store.close_run(run.id, state="ok", outcome="acted", usage=usage)
        if started is not None:
            await self.session.execute(
                text("UPDATE run_record SET started_at = :ts WHERE id = :rid"),
                {"ts": started, "rid": run.id},
            )
        await self.session.commit()
        return run.id

    async def seed_wake(
        self,
        *,
        event_type: str,
        origin: str,
        payload: dict | None = None,
        agent_id: int = AGENT_ID,
        wake_id: int | None = None,
    ) -> tuple[int, int]:
        """一条事件 + 一条排队中的唤醒（真表、真列，不绕开状态机）。"""
        self._seq += 1  # dedupe_key 唯一：同一用例里同类事件可能有多条
        event_id = int(
            (
                await self.session.execute(
                    text(
                        "INSERT INTO event (type, severity, subject_type, subject_id, "
                        "payload, dedupe_key, origin, trace_id, as_of, created_at) "
                        "VALUES (:type, 2, 'agent', :subject, CAST(:payload AS jsonb), "
                        ":dedupe, :origin, :trace, :ts, :ts) RETURNING id"
                    ),
                    {
                        "type": event_type,
                        "subject": str(agent_id),
                        "payload": __import__("json").dumps(payload or {}),
                        "dedupe": f"t-{event_type}-{agent_id}-{self._seq}",
                        "origin": origin,
                        "trace": "trace-token-budget",
                        "ts": NOW,
                    },
                )
            ).scalar_one()
        )
        params: dict[str, Any] = {"aid": agent_id, "eid": event_id, "ts": NOW}
        sql = (
            "INSERT INTO wake_queue (agent_id, event_id, priority, status, created_at) "
            "VALUES (:aid, :eid, 2, 'queued', :ts) RETURNING id"
        )
        if wake_id is not None:
            sql = (
                "INSERT INTO wake_queue (id, agent_id, event_id, priority, status, created_at) "
                "VALUES (:wid, :aid, :eid, 2, 'queued', :ts) RETURNING id"
            )
            params["wid"] = wake_id
        wake = int((await self.session.execute(text(sql), params)).scalar_one())
        await self.session.commit()
        return event_id, wake

    async def status_of(self, wake_id: int) -> str:
        return str(
            (
                await self.session.execute(
                    text("SELECT status FROM wake_queue WHERE id = :wid"),
                    {"wid": wake_id},
                )
            ).scalar_one()
        )

    async def run_columns(self, run_id: int) -> dict[str, Any]:
        row = (
            await self.session.execute(
                text(
                    "SELECT token_used, token_measured, token_input, token_output, "
                    "token_cache_read, token_cache_write, token_billed, usage_source, "
                    "room_id FROM run_record WHERE id = :rid"
                ),
                {"rid": run_id},
            )
        ).mappings().one()
        return dict(row)


async def _claim(
    session: Any, *, limits: BudgetLimits
) -> tuple[ClaimWakes, list[int]]:
    """真 `ClaimWakes` 跑一遍：返回 (认领器, 被放行的 wake_id 列表)。"""
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    claimer = ClaimWakes(SqlEventStore(session), limits=limits)
    claimed = await claimer.execute(limit=10, now=NOW)
    return claimer, [wake.id for wake, _run in claimed]


# --------------------------------------------------------------- agent 日档 + 白名单


async def test_over_agent_day_budget_rejects_next_round_but_owner_directive_passes() -> None:
    """超预算的下一轮被拒 `token_budget`；owner 直接对话（human.directive）不拦。

    这条就是 done-means 里的「超预算的下一轮被 `token_budget` 拒绝」：命中额度的是
    **平台自己发起的**唤醒（`agent.self_trigger`），而人在对话里说话不该被成本闸挡住。
    """
    async with LiveSchema() as live:
        await live.seed_run(usage=TokenUsage(input=LIMIT, measured=True, source="claude-result"))
        _, self_trigger = await live.seed_wake(
            event_type="agent.self_trigger", origin="agent:7"
        )
        _, owner_chat = await live.seed_wake(
            event_type="human.directive", origin="human:3"
        )

        claimer, claimed_wakes = await _claim(
            live.session, limits=BudgetLimits(max_agent_tokens_per_day=LIMIT)
        )
        rejected = {item["wake_id"]: item for item in claimer.rejected}

        assert claimed_wakes == [owner_chat]
        assert rejected[self_trigger]["code"] == CODE_TOKEN_BUDGET
        assert rejected[self_trigger]["level"] == LEVEL_AGENT_DAY
        assert rejected[self_trigger]["limit"] == LIMIT
        assert rejected[self_trigger]["used"] == LIMIT
        assert rejected[self_trigger]["remaining"] == 0
        assert await live.status_of(self_trigger) == "skipped"
        assert await live.status_of(owner_chat) == "running"


async def test_under_budget_lets_platform_wake_through() -> None:
    """用量还没撞线时平台事件照常唤醒：闸是「≥ 上限」，不是「有消耗就停」。"""
    async with LiveSchema() as live:
        await live.seed_run(usage=TokenUsage(input=LIMIT - 1, measured=True, source="claude-result"))
        _, wake = await live.seed_wake(event_type="agent.self_trigger", origin="agent:7")

        claimer, claimed = await _claim(
            live.session, limits=BudgetLimits(max_agent_tokens_per_day=LIMIT)
        )

        assert claimed == [wake]
        assert claimer.rejected == []


# ------------------------------------------------------------------- 房间日档


async def test_over_room_day_budget_rejects_room_wake_even_for_human() -> None:
    """房间烧穿了连人都拦；别的房间与不带房间的唤醒不受影响（三级各管各的）。"""
    async with LiveSchema() as live:
        room = BudgetLimits(max_agent_tokens_per_day=10**9, max_room_tokens_per_day=LIMIT)
        await live.seed_run(
            room_id=OTHER_ROOM_ID,
            usage=TokenUsage(input=LIMIT, measured=True, source="claude-result"),
        )
        _, in_room = await live.seed_wake(
            event_type="human.directive",
            origin="human:room",
            payload={"room_id": OTHER_ROOM_ID},
        )
        _, alone = await live.seed_wake(event_type="human.directive", origin="human:3")

        claimer, claimed = await _claim(live.session, limits=room)

        assert claimed == [alone]
        rejected = {item["wake_id"]: item for item in claimer.rejected}
        assert rejected[in_room]["level"] == LEVEL_ROOM_DAY
        assert rejected[in_room]["code"] == CODE_TOKEN_BUDGET
        assert await live.status_of(in_room) == "skipped"


# --------------------------------------------------------- 未计量 ≠ 0 消耗


async def test_unmeasured_run_is_charged_an_estimate_not_zero() -> None:
    """CLI 不报 usage 的轮次按估算记账（`token_billed>0`），并且标记 `token_measured=false`。

    S1 之前 `token_used` 写 0 的后果是：预算求和永远是 0，那条额度等于没开。这里钉住
    「未计量也计入预算」，同时钉住「明细列如实留空、来源说明未计量」，不被误读成「真的 0」。
    """
    async with LiveSchema() as live:
        run_id = await live.seed_run()  # 不给 usage = CLI 没报
        columns = await live.run_columns(run_id)

        assert columns["token_measured"] is False
        assert columns["token_billed"] > 0
        assert columns["token_billed"] == columns["token_used"]
        assert columns["usage_source"] == "unmeasured"
        assert columns["token_input"] == 0 and columns["token_output"] == 0

        from app.shared.events.infrastructure.sql_store import SqlEventStore

        store = SqlEventStore(live.session)
        assert await store.sum_tokens_since(AGENT_ID, NOW - timedelta(hours=1)) == columns[
            "token_billed"
        ]


async def test_unmeasured_runs_alone_can_exhaust_the_day_budget() -> None:
    """连续几轮都没报 usage 也能把日预算耗尽——否则「拿不到 usage」就是免检通道。"""
    async with LiveSchema() as live:
        for _ in range(3):
            await live.seed_run()  # 每轮各按估算记一笔
        _, wake = await live.seed_wake(event_type="agent.self_trigger", origin="agent:7")

        claimer, claimed = await _claim(
            live.session, limits=BudgetLimits(max_agent_tokens_per_day=LIMIT)
        )

        assert claimed == []
        assert [item["level"] for item in claimer.rejected] == [LEVEL_AGENT_DAY]
        assert await live.status_of(wake) == "skipped"


async def test_summarize_usage_since_separates_measured_from_unmeasured() -> None:
    """后台视图的两列必须分开：实测多少 token、多少轮是估的（否则剩余额度不可信）。"""
    async with LiveSchema() as live:
        await live.seed_run(
            usage=TokenUsage(
                input=100, output=20, cache_read=300, cache_write=40,
                measured=True, source="claude-result",
            )
        )
        await live.seed_run()

        from app.shared.events.infrastructure.sql_store import SqlEventStore

        summary = await SqlEventStore(live.session).summarize_usage_since(
            AGENT_ID, NOW - timedelta(hours=1)
        )

        assert summary.runs == 2
        assert summary.measured_runs == 1
        assert summary.measured_tokens == 460
        assert summary.unmeasured_runs == 1
        assert summary.unmeasured_tokens > 0
        assert summary.billed == 460 + summary.unmeasured_tokens
        assert summary.as_dict()["measured"] is False


# ------------------------------------------------------------- 计量列落库口径


async def test_usage_columns_follow_the_wire_contract() -> None:
    """`input` 不含缓存（Anthropic 口径）：总量 = input + cache_read + cache_write + output。"""
    async with LiveSchema() as live:
        run_id = await live.seed_run(
            usage=TokenUsage(
                input=100, output=20, cache_read=300, cache_write=40,
                measured=True, source="claude-result",
            )
        )
        columns = await live.run_columns(run_id)

        assert columns["token_measured"] is True
        assert columns["token_input"] == 100
        assert columns["token_output"] == 20
        assert columns["token_cache_read"] == 300
        assert columns["token_cache_write"] == 40
        assert columns["token_billed"] == 460 == columns["token_used"]
        assert columns["usage_source"] == "claude-result"


async def test_room_id_makes_room_budget_sum_work() -> None:
    """房间日档依赖 `run_record.room_id` 落值；不带房间的轮次不该被算进任何房间。"""
    async with LiveSchema() as live:
        await live.seed_run(
            room_id=OTHER_ROOM_ID,
            usage=TokenUsage(input=700, measured=True, source="claude-result"),
        )
        await live.seed_run(agent_id=OTHER_AGENT_ID)

        from app.shared.events.infrastructure.sql_store import SqlEventStore

        store = SqlEventStore(live.session)
        since = NOW - timedelta(hours=1)
        assert await store.sum_room_tokens_since(OTHER_ROOM_ID, since) == 700
        assert await store.sum_room_tokens_since(OTHER_ROOM_ID + 1, since) == 0
