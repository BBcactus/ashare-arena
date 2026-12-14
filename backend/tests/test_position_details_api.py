from decimal import Decimal

from app.main import app
from app.trading.domain.models import AccountBinding
from tests.identity_fixtures import account_uuid, agent_uuid, principal_uuid
from tests.test_position_metrics import TODAY, position, quote, trade
from tests.test_trading_account_route import FakeRepo, _account, _client


class Repo(FakeRepo):
    def __init__(self):
        super().__init__(
            [_account(account_uuid(1), principal_uuid(1), "100000", "持仓测试")],
            [AccountBinding(agent_id=agent_uuid(7), account_id=account_uuid(1), is_default=True)],
        )
        self.item = position()
        self.item.account_id = account_uuid(1)
        self.history = [
            trade("2026-12-03", "buy", 100, "10.45", "5.01", account_id=account_uuid(1))
        ]
        self.missing_other = False

    async def list_positions(self, account_id):
        assert account_id == account_uuid(1)
        rows = [self.item]
        if self.missing_other:
            from dataclasses import replace

            rows.append(replace(self.item, code="600000"))
        return rows

    async def list_closed_positions(self, account_id, day):
        return getattr(self, "closed", [])

    async def list_position_trades(self, account_id, codes):
        assert account_id == account_uuid(1) and "600601" in codes
        return self.history


class Market:
    async def quotes(self, codes):
        return {"600601": quote()}


def test_position_api_returns_typed_metrics_and_preserves_existing_fields(monkeypatch):
    from datetime import datetime

    from app.shared.kernel.time import CN_TZ

    monkeypatch.setattr(
        "app.trading.application.portfolio.now_cn", lambda: datetime(2026, 12, 3, 11, tzinfo=CN_TZ)
    )
    with _client(Repo()) as client:
        app.state.trading.market = Market()
        response = client.get(
            "/api/v1/portfolio/position", params={"account_id": str(account_uuid(1))}
        )
    assert response.status_code == 200, response.text
    row = response.json()["data"]["fact"]["items"][0]
    assert row["daily_pnl"] == "-15.01" and row["pnl"] == "-15.01"
    assert Decimal(row["position_pct"]) == Decimal(1035) / Decimal(101035)
    assert row["holding_days"] == 1 and row["opened_on"] == TODAY.isoformat()
    assert row["opened_at"] == "2026-12-03T10:00:00+08:00"
    assert row["daily_pnl_date"] == TODAY.isoformat()
    assert row["quote_as_of"].endswith("+08:00")
    assert row["protection"] == []
    assert row["unprotected_qty"] == 100


def test_closed_today_positions_are_listed_separately(monkeypatch):
    from dataclasses import replace

    from app.shared.kernel.time import CN_TZ
    from datetime import datetime

    monkeypatch.setattr(
        "app.trading.application.portfolio.now_cn",
        lambda: datetime(2026, 12, 3, 15, tzinfo=CN_TZ),
    )
    repo = Repo()
    closed = replace(position(qty=0, cost="0"), code="600601")
    closed.account_id = account_uuid(1)
    repo.closed = [closed]
    repo.history = [
        trade("2026-12-02", "buy", 100, "10", "5", account_id=account_uuid(1)),
        trade("2026-12-03", "sell", 100, "10.5", "5", account_id=account_uuid(1)),
    ]
    with _client(repo) as client:
        app.state.trading.market = Market()
        response = client.get(
            "/api/v1/portfolio/position", params={"account_id": str(account_uuid(1))}
        )
    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["closed_count"] == 1
    row = fact["closed_items"][0]
    assert row["code"] == "600601" and row["qty_total"] == 0
    assert row["realized_pnl"] == "40.00"
    assert row["closed_qty"] == 100
    assert Decimal(row["closed_avg_price"]) == Decimal("10.45")
    assert row["closed_at"] == "2026-12-03T10:00:00+08:00"
    # 在持仓仍只列 qty_total>0 的行
    assert [item["qty_total"] for item in fact["items"]] == [100]


def test_missing_other_stock_quote_does_not_invent_account_weight():
    repo = Repo()
    repo.missing_other = True
    with _client(repo) as client:
        app.state.trading.market = Market()
        response = client.get("/api/v1/portfolio/position")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert all(row["position_pct"] is None for row in data["fact"]["items"])
    assert "600000:quote.missing" in data["gaps"]
