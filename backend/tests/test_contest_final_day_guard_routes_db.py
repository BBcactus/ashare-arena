"""PR #318 评审修复轮：settle 路由级用例（F9 / F8 审计）。

打真实 admin 路由（`/api/v1/admin/contests/{id}/settle`），核 `request.app.state.marketdata.
calendar` 的装配点与统一 409/400 envelope；不 mock `SettleContest` 本身。
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.marketdata.domain.trading_days import previous_trading_day
from app.shared.infra.db import session_scope
from app.shared.infra.models import AuditLog
from app.shared.kernel.time import now_cn
from tests.calendar_fixtures import FakeCalendarPort, UnavailableCalendarPort
from tests.test_competition_audit_p2b2_db import (
    _cleanup,
    _create_contest,
    _end_contest,
    _insert_entries_accounts,
    _seed_agents,
    _settled_at,
    _write_snapshot,
)
from tests.test_contest_final_day_guard_db import _set_end_date

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _headers() -> dict[str, str]:
    from app.core.config import settings

    return {"cookie": f"{settings.admin_cookie_name}=tok", "x-admin-request": "1"}


@pytest.fixture()
def admin_auth(monkeypatch):
    from app.identity.api import admin_deps
    from tests.test_contest_prompt_admin import _admin_principal, _FakeAuth

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(
        admin_deps, "AuthenticateAdminSession", _FakeAuth(_admin_principal())
    )


async def _seed_route_contest(tag: str, *, with_accounts: bool = False) -> tuple[int, list[dict]]:
    seeded = await _seed_agents(tag, 2)
    contest_id = await _create_contest(tag, prize_pool=Decimal("1000.00"))
    await _insert_entries_accounts(contest_id, seeded, with_accounts=with_accounts)
    await _end_contest(contest_id)
    return contest_id, seeded


def _set_route_calendar(monkeypatch, calendar) -> None:
    from app.main import app

    monkeypatch.setattr(app.state.marketdata, "calendar", calendar, raising=False)


async def test_settle_route_returns_calendar_unavailable_envelope(
    api_client, admin_auth, monkeypatch
) -> None:
    tag = f"i114rt-cal-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_route_contest(tag)
        end = previous_trading_day(now_cn().date())
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        _set_route_calendar(monkeypatch, UnavailableCalendarPort())

        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/settle", headers=_headers()
        )

        assert resp.status_code == 409, resp.text
        payload = resp.json()
        assert payload["code"] == 409
        assert payload["data"]["code"] == "settlement.calendar_unavailable"
        assert payload["data"]["detail"]["end_date"] == end.isoformat()
        assert await _settled_at(contest_id) is None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settle_route_returns_calendar_not_covering_envelope(
    api_client, admin_auth, monkeypatch
) -> None:
    tag = f"i114rt-cov-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_route_contest(tag)
        end = previous_trading_day(now_cn().date())
        previous = end - timedelta(days=1)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=end,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        _set_route_calendar(monkeypatch, FakeCalendarPort([previous]))

        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/settle", headers=_headers()
        )

        assert resp.status_code == 409, resp.text
        payload = resp.json()["data"]
        assert payload["code"] == "settlement.calendar_not_covering_end_date"
        assert payload["detail"]["calendar_last"] == previous.isoformat()
        assert await _settled_at(contest_id) is None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settle_route_rejects_short_waiver_reason(
    api_client, admin_auth, monkeypatch
) -> None:
    tag = f"i114rt-wr-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, _seeded = await _seed_route_contest(tag)
        end = previous_trading_day(now_cn().date())
        await _set_end_date(contest_id, end)
        _set_route_calendar(monkeypatch, FakeCalendarPort([end]))

        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/settle",
            headers=_headers(),
            json={"accept_final_day_anomaly": True, "reason": "abc"},
        )

        assert resp.status_code == 400, resp.text
        payload = resp.json()["data"]
        assert payload["code"] == "settlement.waiver_reason_required"
        assert await _settled_at(contest_id) is None
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settle_route_audits_calendar_unknown_waiver(
    api_client, admin_auth, monkeypatch
) -> None:
    """日历故障豁免：回执/审计都带 calendar_unknown_waived 与 reason/entries（G2/G8）。"""
    tag = f"i114rt-cu-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_route_contest(tag)
        end = previous_trading_day(now_cn().date())
        stale = previous_trading_day(end)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        _set_route_calendar(monkeypatch, UnavailableCalendarPort())
        reason = "日历源故障人工确认"

        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/settle",
            headers=_headers(),
            json={"accept_final_day_anomaly": True, "reason": reason},
        )

        assert resp.status_code == 200, resp.text
        payload = resp.json()["data"]
        assert "settlement.calendar_unknown_waived" in payload["gaps"]
        assert payload["calendar_unknown_waived"] is True
        assert payload["waiver_reason"] == reason
        assert payload["end_date"] == end.isoformat()
        assert payload["expected_trade_date"] == end.isoformat()
        assert payload["final_date"] == stale.isoformat()
        assert payload["calendar_code"] == "settlement.calendar_unavailable"
        assert payload["entries"] == 2
        assert await _settled_at(contest_id) is not None

        async with session_scope() as session:
            row = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "admin.contest.settle",
                        AuditLog.subject_id == str(contest_id),
                    )
                )
            ).scalars().first()
        assert row is not None
        assert row.detail["calendar_unknown_waived"] is True
        assert row.detail["waiver_reason"] == reason
        assert row.detail["end_date"] == end.isoformat()
        assert row.detail["expected_trade_date"] == end.isoformat()
        assert row.detail["final_date"] == stale.isoformat()
        assert row.detail["calendar_code"] == "settlement.calendar_unavailable"
        assert row.detail["entries"] == 2
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])


async def test_settle_route_audits_waiver_reason(
    api_client, admin_auth, monkeypatch
) -> None:
    tag = f"i114rt-waive-{uuid.uuid4().hex[:6]}"
    contest_id = 0
    try:
        contest_id, seeded = await _seed_route_contest(tag)
        end = previous_trading_day(now_cn().date())
        stale = previous_trading_day(end)
        await _set_end_date(contest_id, end)
        for row in seeded:
            await _write_snapshot(
                contest_id,
                row["agent_id"],
                trade_date=stale,
                rank=row["idx"],
                return_pct="0.100000",
                equity="110000.0000",
            )
        _set_route_calendar(monkeypatch, FakeCalendarPort([stale, end]))
        reason = "人工确认末日快照缺采"

        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/settle",
            headers=_headers(),
            json={"accept_final_day_anomaly": True, "reason": reason},
        )

        assert resp.status_code == 200, resp.text
        payload = resp.json()["data"]
        assert "settlement.final_day_waived" in payload["gaps"]
        assert payload["final_day_waived"] == reason
        assert payload["waiver_reason"] == reason
        assert payload["expected_trade_date"] == end.isoformat()
        assert payload["final_date"] == stale.isoformat()
        assert payload["entries"] == 2
        assert await _settled_at(contest_id) is not None

        async with session_scope() as session:
            row = (
                await session.execute(
                    select(AuditLog).where(
                        AuditLog.action == "admin.contest.settle",
                        AuditLog.subject_id == str(contest_id),
                    )
                )
            ).scalars().first()
        assert row is not None
        assert row.detail["final_day_waived"] == reason
        assert row.detail["waiver_reason"] == reason
        assert row.detail["expected_trade_date"] == end.isoformat()
        assert row.detail["final_date"] == stale.isoformat()
        assert row.detail["entries"] == 2
    finally:
        await _cleanup(tag, [contest_id] if contest_id else [])