"""盘中巡检（pulse）自测：规则是纯函数，引擎靠假 publisher 跑，不连库。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from app.shared.events.domain.models import PublishReceipt, Severity
from app.shared.kernel.time import CN_TZ
from app.system.application.pulse import PulseEngine
from app.system.domain.pulse_rules import (
    STOP_LOSS_PCT,
    TAKE_PROFIT_PCT,
    pool_signals,
    position_signals,
    sector_signals,
)

DAY = date(2026, 11, 20)
INTRADAY = datetime(2026, 11, 20, 10, 30, tzinfo=CN_TZ)
AFTER_HOURS = datetime(2026, 11, 20, 20, 0, tzinfo=CN_TZ)


# -- 规则 ---------------------------------------------------------------


def test_position_signals_marks_stop_loss_and_take_profit():
    positions = [
        {"account_id": 1, "principal_id": 1, "code": "600000", "qty_total": 1000, "cost_price": "10.00"},
        {"account_id": 1, "principal_id": 1, "code": "000001", "qty_total": 1000, "cost_price": "10.00"},
        {"account_id": 1, "principal_id": 1, "code": "600519", "qty_total": 100, "cost_price": "10.00"},
    ]
    quotes = {
        "600000": {"code": "600000", "price": "9.00"},  # -10% → 止损
        "000001": {"code": "000001", "price": "12.00"},  # +20% → 止盈
        "600519": {"code": "600519", "price": "10.20"},  # +2% → 不动
    }
    signals, gaps = position_signals(positions, quotes, DAY)

    assert gaps == []
    assert [s.type for s in signals] == ["risk.stop_loss", "risk.take_profit"]
    stop = signals[0]
    assert stop.severity == int(Severity.P0)
    assert stop.dedupe_key == "pulse:risk.stop_loss:2026-11-20:600000"
    assert Decimal(stop.payload["return_pct"]) <= STOP_LOSS_PCT
    assert Decimal(signals[1].payload["return_pct"]) >= TAKE_PROFIT_PCT


def test_position_signals_reports_missing_quote_instead_of_zero():
    positions = [{"account_id": 1, "code": "600000", "qty_total": 100, "cost_price": "10.00"}]
    signals, gaps = position_signals(positions, {}, DAY)
    assert signals == []
    assert gaps == ["600000:quote.missing"]


def test_pool_signals_payload_and_dedupe():
    zt = pool_signals(
        [{"code": "600001", "name": "甲", "price": "11", "change_pct": "0.1", "board_count": 3}],
        DAY,
        kind="zt",
    )
    zb = pool_signals([{"code": "600002", "break_count": 2}], DAY, kind="zb")
    assert zt[0].type == "market.limit_up"
    assert zt[0].payload["board_count"] == 3
    assert zt[0].severity is None  # 交给事件目录定级（P2）
    assert zb[0].type == "market.break_board"
    assert zb[0].severity == int(Severity.P1)


def test_sector_signals_filters_sorts_and_limits():
    rows = [
        {"sector_code": "BK1", "sector_name": "机器人", "change_pct": "0.05", "net_inflow": "1e8"},
        {"sector_code": "BK2", "sector_name": "算力", "change_pct": "0.04", "net_inflow": "3e8"},
        {"sector_code": "BK3", "sector_name": "煤炭", "change_pct": "0.01", "net_inflow": "9e8"},
        {"sector_code": "BK4", "sector_name": "稀土", "change_pct": "0.035", "net_inflow": "2e8"},
    ]
    signals = sector_signals(rows, DAY, limit=2)
    assert [s.subject_id for s in signals] == ["BK2", "BK4"]  # 按净流入降序，超限截断
    assert signals[0].dedupe_key == "pulse:market.sector_surge:2026-11-20:BK2"


# -- 引擎（假 publisher / 假容器） ---------------------------------------


class FakePublisher:
    def __init__(self) -> None:
        self.seen: set[str] = set()
        self.published: list = []

    async def execute(self, event) -> PublishReceipt:
        created = event.dedupe_key not in self.seen
        if created:
            self.seen.add(event.dedupe_key)
            self.published.append(event)
        return PublishReceipt(
            event=SimpleNamespace(
                id=len(self.published),
                type=event.type,
                subject_id=event.subject_id,
                dedupe_key=event.dedupe_key,
                severity=event.severity,
            ),
            created=created,
            woken_agents=[1] if created else [],
            skipped_agents=[],
        )


def _factory(publisher: FakePublisher):
    @asynccontextmanager
    async def _ctx():
        yield publisher

    return _ctx


class FakeRepo:
    def __init__(self, positions) -> None:
        self._positions = positions

    async def list_accounts(self):
        # 无当日基准权益：熔断巡检跳过（本文件只测异动事件，熔断见 test_breaker.py）
        return [
            SimpleNamespace(
                id=1,
                principal_id=1,
                day_start_equity=None,
                day_start_date=None,
                archived=False,
                cash=Decimal(100000),
            )
        ]

    async def list_positions(self, account_id):
        return self._positions

    async def save_position(self, position) -> None:
        # 盯市/解锁禁止整行回写（item 88 P1-4）：读到的持仓在「读 → 写」之间可能已被
        # 撮合改过 qty_total/cost_price，整行写会抹掉成交。调用点必须走定向列更新，
        # 这里抛错把「回归到 save_position」变成红灯（PR #292 评审 P2-2）。
        raise AssertionError(
            "pulse 盯市必须走 update_position_last_price，禁止整行 save_position"
        )

    async def update_position_last_price(self, account_id, code, price) -> None:
        # 定向更新：只改 last_price，其余字段不动（与 SQL 实现同口径）
        for position in self._positions:
            if position.code == code:
                position.last_price = price

    async def commit(self) -> None:
        pass


class FakeRepoScope:
    def __init__(self, positions) -> None:
        self._positions = positions

    def repo_scope(self):
        repo = FakeRepo(self._positions)

        @asynccontextmanager
        async def _scope():
            yield repo

        return _scope()


def _market(zt=None, zb=None, sectors=None, quotes=None):
    def _use_case(fact):
        class _Case:
            async def execute(self, *args, **kwargs):
                return SimpleNamespace(fact=fact, gap=None)

        return _Case()

    return SimpleNamespace(
        get_zt_pool=_use_case({"stocks": zt or []}),
        get_zb_pool=_use_case({"stocks": zb or []}),
        get_sector_flow=_use_case({"sectors": sectors or []}),
        get_quotes=_use_case({"items": quotes or []}),
    )


def test_pulse_skips_outside_continuous_trading():
    engine = PulseEngine(_market(), FakeRepoScope([]), publisher_factory=_factory(FakePublisher()))
    result = asyncio.run(engine.execute(now=AFTER_HOURS))
    assert result.ran is False
    assert "非连续竞价" in result.skipped


def test_pulse_publishes_and_dedupes_within_a_day():
    publisher = FakePublisher()
    market = _market(
        zt=[{"code": "600001", "name": "甲", "price": "11", "change_pct": "0.1"}],
        zb=[{"code": "600002", "break_count": 1}],
        sectors=[{"sector_code": "BK1", "sector_name": "机器人", "change_pct": "0.05", "net_inflow": "1e8"}],
        quotes=[{"code": "600000", "price": "9.0"}],
    )
    positions = [SimpleNamespace(
        account_id=1, code="600000", qty_total=100, cost_price=Decimal(10), last_price=Decimal(10)
    )]
    engine = PulseEngine(
        market, FakeRepoScope(positions), publisher_factory=_factory(publisher)
    )

    first = asyncio.run(engine.execute(now=INTRADAY))
    second = asyncio.run(engine.execute(now=INTRADAY))

    assert first.ran and second.ran
    assert first.counts == {
        "risk.stop_loss": 1,
        "market.limit_up": 1,
        "market.break_board": 1,
        "market.sector_surge": 1,
    }
    assert second.counts == {}  # 同一天同一标的不重复投
    assert len(publisher.published) == 4


def test_pulse_force_ignores_session_gate():
    engine = PulseEngine(_market(), FakeRepoScope([]), publisher_factory=_factory(FakePublisher()))
    assert asyncio.run(engine.execute(now=AFTER_HOURS, force=True)).ran is True


def test_pulse_marks_positions_to_market() -> None:
    """巡检把当日行情写回 last_price；缺价的持仓不动（不拿 0 顶）。"""
    held = SimpleNamespace(
        account_id=1, code="600000", qty_total=100, cost_price=Decimal(10), last_price=Decimal(10)
    )
    missing = SimpleNamespace(
        account_id=1, code="000001", qty_total=200, cost_price=Decimal(12), last_price=Decimal(12)
    )
    engine = PulseEngine(
        _market(quotes=[{"code": "600000", "price": 10.87}]),
        FakeRepoScope([held, missing]),
        publisher_factory=_factory(FakePublisher()),
    )
    result = asyncio.run(engine.execute(now=INTRADAY, force=True))
    assert result.marked == 1
    assert held.last_price == Decimal("10.87")
    assert missing.last_price == Decimal(12)
