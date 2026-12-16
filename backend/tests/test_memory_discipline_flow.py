"""纪律/习惯真实路径：复盘提议 → owner 确认 → 场景选股/买前同一口径 → 撤销不复活。

隔离库 + 合成行情（固定过去交易日窗口，只插本用例自己的票，跑完删干净）。
"""
from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, datetime, time
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete, text

from app.agent.application.disciplines import (
    PrepareSceneMemory,
    ProposeDiscipline,
    UpdateDiscipline,
)
from app.agent.infrastructure.sql_repository import SqlAgentRepository
from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryRequest,
    completed_trading_days_before,
)
from app.analysis.application.screen_query import ScreenQuery
from app.analysis.infrastructure.limit_up_history_repository import SqlLimitUpHistoryMarket
from app.marketdata.infrastructure.models import KlineDaily, Security, ZtPool
from app.shared.infra.db import session_scope
from app.shared.kernel.time import CN_TZ, combine_cn
from app.system.infrastructure.models import TaskRunRow
from tests.test_screen_query import FakeMarket, _row

AS_OF = date(2026, 11, 24)
AFTER = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
WINDOW = completed_trading_days_before(AS_OF, 60, now=AFTER)
A, B, C, FILLER = "600971", "600972", "600973", "600979"
CODES = (A, B, C, FILLER)
NEW_LISTED = WINDOW[40]


def _bar(code: str, day: date) -> KlineDaily:
    return KlineDaily(
        code=code,
        trade_date=day,
        open=Decimal(10),
        high=Decimal(10),
        low=Decimal(10),
        close=Decimal(10),
        volume=1_000_000,
        amount=Decimal(10_000_000),
        change_pct=Decimal("0.01"),
    )


async def _seed() -> None:
    async with session_scope() as session:
        session.add_all(
            [
                Security(code=A, name="流程甲", market="主板", is_st=False, listed_date=date(2020, 1, 2)),
                Security(code=B, name="流程乙", market="主板", is_st=False, listed_date=date(2020, 1, 2)),
                Security(code=C, name="流程新股", market="创业板", is_st=False, listed_date=NEW_LISTED),
                Security(code=FILLER, name="市场填充", market="主板", is_st=False, listed_date=date(2020, 1, 2)),
            ]
        )
        for day in WINDOW:
            for code in (A, B, FILLER):
                session.add(_bar(code, day))
            if day >= NEW_LISTED:
                session.add(_bar(C, day))
            if day != WINDOW[0]:
                session.add(ZtPool(code=FILLER, trade_date=day, limit_days=1))
        # 窗口最左端（第 60 个已结束交易日）A 收盘封板。
        session.add(ZtPool(code=A, trade_date=WINDOW[0], limit_days=1))
        # 每个窗口交易日都有 15:05 后完成的全量涨停池采集凭据（zb/dt 也完整写入）。
        for day in WINDOW:
            started = combine_cn(day, time(15, 5))
            finished = combine_cn(day, time(15, 10))
            session.add(
                TaskRunRow(
                    task_name="pools",
                    status="ok",
                    trigger="schedule",
                    started_at=started,
                    finished_at=finished,
                    duration_ms=1000,
                    result={
                        "pools": {
                            "fact": {
                                "trade_date": day.isoformat(),
                                "written": {"zt": 1, "zb": 0, "dt": 0},
                                "gaps": [],
                            },
                            "gap": None,
                            "evidence": "test",
                            "as_of": finished.isoformat(),
                        }
                    },
                )
            )


async def _cleanup() -> None:
    async with session_scope() as session:
        for model in (ZtPool, KlineDaily):
            await session.execute(
                delete(model).where(model.code.in_(CODES), model.trade_date.in_(WINDOW))
            )
        await session.execute(delete(Security).where(Security.code.in_(CODES)))
        await session.execute(
            text(
                "DELETE FROM task_run WHERE task_name = 'pools' "
                "AND result -> 'pools' -> 'fact' ->> 'trade_date' = ANY(:days)"
            ),
            {"days": [d.isoformat() for d in WINDOW]},
        )


@pytest.fixture
async def seeded() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机无测试库
        pytest.skip(f"需要真库（ARENA_TEST_DATABASE_URL）：{exc}")
    await _cleanup()
    await _seed()
    try:
        yield
    finally:
        await _cleanup()


async def test_review_to_scene_and_screen_share_same_fact_then_withdraw(
    seeded: None,
) -> None:
    agent_id = uuid4()
    try:
        # 1) 复盘给出待验证检查习惯（不直接成为禁令）
        async with session_scope() as session:
            repo = SqlAgentRepository(session)
            await ProposeDiscipline(repo, now=lambda: AFTER).execute(
                agent_id,
                {
                    "id": "d-flow",
                    "kind": "check_habit",
                    "title": "近60日收盘涨停过不追",
                    "scenes": ["screen", "buy"],
                    "reason": "复盘一次追高亏损",
                    "counterexample": "一次亏损不构成禁令",
                    "evidence": ["2026-11-20 复盘"],
                    "check": "limit_up_seal_within",
                    "check_params": {"days": 60, "min_times": 1},
                },
            )
            await session.commit()

        # 2) owner 确认后，新场景直接取有效项并批量检查
        async with session_scope() as session:
            repo = SqlAgentRepository(session)
            await UpdateDiscipline(repo, now=lambda: AFTER).execute(
                agent_id, "d-flow", {"status": "active"}, actor="owner:alice"
            )
            await session.commit()
        async with session_scope() as session:
            session_repo = SqlAgentRepository(session)
            scene = await PrepareSceneMemory(
                session_repo,
                limit_up_history=SqlLimitUpHistoryMarket(session),
                now=lambda: AFTER,
            ).execute(agent_id, scene="screen", codes=[A, B, C], as_of=AS_OF)
            scene_statuses = {
                r["code"]: r["status"] for r in scene["checks"][0]["results"]
            }
            assert scene_statuses == {
                A: "hit",
                B: "complete_no_hit",
                C: "unknown",
            }
            assert scene["grouped"]["check_habits"][0]["id"] == "d-flow"
            assert session_repo is not None

        # 3) 选股条件显式配置同一口径；筛选与单票复核结果一致
        async with session_scope() as session:
            port = SqlLimitUpHistoryMarket(session)
            screen = await ScreenQuery(
                FakeMarket(
                    [
                        _row(A, name="流程甲", amount=1000.0),
                        _row(B, name="流程乙", amount=2000.0),
                        _row(C, name="流程新股", amount=3000.0),
                    ],
                    resolved=AS_OF,
                ),
                limit_up_history=port,
                now=lambda: AFTER,
            ).execute(
                {
                    "where": {"field": "limit_up_seal_60d", "op": "=", "value": "hit"},
                    "order_by": [{"field": "amount", "dir": "asc"}],
                    "limit": 10,
                }
            )
            assert screen.ok, screen.gap
            assert [it["code"] for it in screen.fact["items"]] == [A]
            assert screen.fact["items"][0]["limit_up_history"]["hit_dates"] == [
                WINDOW[0].isoformat()
            ]
            assert screen.fact["items"][0]["limit_up_history"]["window_days"] == 60

            # 买入前硬规则/准备检查使用同一 EvaluateLimitUpHistory 入口
            evaluated = await EvaluateLimitUpHistory(port, now=lambda: AFTER).execute(
                LimitUpHistoryRequest(codes=(A, B, C), as_of=AS_OF, window_days=60)
            )
            assert {
                it["code"]: it["status"] for it in evaluated.fact["items"]
            } == scene_statuses
            c_item = next(it for it in evaluated.fact["items"] if it["code"] == C)
            assert c_item["insufficient_history"] is True and c_item["gap"]

        # 4) 撤销 → 记录保留 tombstone，场景不再出现；复盘不能重新复活
        async with session_scope() as session:
            repo = SqlAgentRepository(session)
            withdrawn = await UpdateDiscipline(repo, now=lambda: AFTER).execute(
                agent_id, "d-flow", {"status": "withdrawn"}, actor="owner:alice"
            )
            assert withdrawn["status"] == "withdrawn"
            await session.commit()
        async with session_scope() as session:
            after = await PrepareSceneMemory(
                SqlAgentRepository(session),
                limit_up_history=SqlLimitUpHistoryMarket(session),
                now=lambda: AFTER,
            ).execute(agent_id, scene="screen", codes=[A, B, C], as_of=AS_OF)
            assert after["items"] == [] and after["checks"] == []
        from app.shared.kernel.errors import Forbidden

        async with session_scope() as session:
            with pytest.raises(Forbidden) as exc:
                await ProposeDiscipline(SqlAgentRepository(session), now=lambda: AFTER).execute(
                    agent_id,
                    {
                        "id": "d-flow",
                        "kind": "check_habit",
                        "title": "复活",
                        "scenes": ["screen", "buy"],
                    },
                )
            assert exc.value.code == "discipline.withdrawn_locked"
    finally:
        async with session_scope() as session:
            await session.execute(
                text("DELETE FROM agent_memory_file WHERE agent_id = :a"), {"a": agent_id}
            )
            await session.commit()
