"""用户自助解除日亏损熔断 `POST /my/accounts/{id}/breaker/clear`（item 385）。

口径：
1. 只能解**自己账户**（他人账户 404 `account.not_found`，与不存在同码，防枚举）；
2. 只解当日生效的熔断（已解除/跨日 → 409 `risk.breaker.not_active`）；
3. 留痕：审计 `risk.breaker.clear`、`cleared_by=user:<username>`，不删行。
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

from app.shared.kernel.errors import Conflict, NotFound
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.api import binding_routes
from app.trading.api.binding_routes import MyBreakerClearBody, clear_my_account_breaker
from app.trading.domain.breaker import Breaker, BreakerKind, BreakerStatus
from tests.test_my_account_detail import (
    FakeContainer,
    FakeMarket,
    FakeRepo,
    _account,
    _allow,
    _request,
    _user,
)

TODAY = trade_date_of(now_cn())


class BreakerRepo(FakeRepo):
    def __init__(self) -> None:
        super().__init__()
        self.breakers: dict[int, Breaker] = {}
        self.commits = 0

    async def get_breaker(self, account_id: int, day, kind=None):
        breaker = self.breakers.get(account_id)
        if breaker is None or breaker.day != day:
            return None
        return breaker

    async def clear_breaker(self, breaker_id: int, *, by: str, now, note: str = ""):
        breaker = replace(
            self.breakers[breaker_id],
            status=BreakerStatus.CLEARED,
            cleared_at=now,
            cleared_by=by,
            note=note,
        )
        self.breakers[breaker_id] = breaker
        return breaker

    async def commit(self) -> None:
        self.commits += 1


def _breaker(account_id: int = 1, *, day=TODAY) -> Breaker:
    return Breaker(
        id=account_id,
        kind=BreakerKind.DAILY_LOSS,
        account_id=account_id,
        principal_id=1,
        day=day,
        loss_pct=Decimal("0.200000"),
        limit_pct=Decimal("0.200000"),
        equity=Decimal("80000.00"),
        day_start_equity=Decimal("100000.00"),
    )


@pytest.fixture()
def audits(monkeypatch) -> list:
    captured: list = []

    async def fake_audit_record(session, record):
        captured.append(record)
        return record

    monkeypatch.setattr(binding_routes, "audit_record", fake_audit_record)
    return captured


async def test_owner_clears_own_account_breaker(monkeypatch, audits) -> None:
    repo = BreakerRepo()
    repo.accounts[1] = _account(account_id=1)
    repo.breakers[1] = _breaker(1)
    _allow(monkeypatch, {1})

    payload = await clear_my_account_breaker(
        _user(1),
        _request(FakeContainer(repo, FakeMarket())),
        1,
        MyBreakerClearBody(note="复核后恢复"),
    )

    assert payload["code"] == 0
    data = payload["data"]
    assert data["status"] == "cleared"
    assert data["cleared_by"] == "user:alice"
    assert data["gate_open"] is True
    assert data["account_name"] == "账户 #1"
    assert repo.commits == 1
    assert len(audits) == 1
    record = audits[0]
    assert record.action == "risk.breaker.clear"
    assert record.subject_type == "breaker"
    assert record.actor_id == "1"
    assert record.detail["via"] == "my_accounts"
    assert record.detail["note"] == "复核后恢复"


async def test_clear_without_active_breaker_is_409(monkeypatch, audits) -> None:
    repo = BreakerRepo()
    repo.accounts[1] = _account(account_id=1)
    repo.breakers[1] = _breaker(1, day=date.fromordinal(TODAY.toordinal() - 1))  # 跨日失效
    _allow(monkeypatch, {1})

    with pytest.raises(Conflict) as exc:
        await clear_my_account_breaker(
            _user(1), _request(FakeContainer(repo, FakeMarket())), 1
        )
    assert exc.value.code == "risk.breaker.not_active"
    assert repo.commits == 0
    assert audits == []


async def test_other_principals_account_is_404(monkeypatch, audits) -> None:
    repo = BreakerRepo()
    repo.accounts[1] = _account(account_id=1, principal_id=99)
    repo.breakers[1] = _breaker(1)
    _allow(monkeypatch, {1})

    with pytest.raises(NotFound) as exc:
        await clear_my_account_breaker(
            _user(1), _request(FakeContainer(repo, FakeMarket())), 1
        )
    assert exc.value.code == "account.not_found"
    assert repo.breakers[1].status is BreakerStatus.ACTIVE
    assert audits == []


async def test_unknown_account_is_404(monkeypatch, audits) -> None:
    repo = BreakerRepo()
    _allow(monkeypatch, {1})

    with pytest.raises(NotFound) as exc:
        await clear_my_account_breaker(
            _user(1), _request(FakeContainer(repo, FakeMarket())), uuid.uuid4()
        )
    assert exc.value.code == "account.not_found"

