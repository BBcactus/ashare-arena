"""龙虎榜窗口轮询（17:00–20:00 每 5 分钟）的取数语义。

- 当天已落库 → 不再爬东财（`skip_if_landed`）；
- 上游返回空列表 → `fact=None` + 「尚未发布」，**不是失败**（调度器据此 5 分钟后再来）；
- 手动 `--what lhb` 不带开关 → 照旧先删后插，能刷新上游订正。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.marketdata.application.sync import SyncLhb
from app.marketdata.domain.models import LhbDetail, LhbSeat
from app.shared.kernel.time import now_utc

DAY = date(2026, 11, 25)


def _detail() -> LhbDetail:
    now = now_utc()
    seat = LhbSeat(
        name="机构专用",
        side="buy",
        buy=Decimal(6000000),
        sell=Decimal(0),
        net=Decimal(6000000),
        seat_type="inst",
        seat_code="I1",
    )
    return LhbDetail(
        code="600000",
        name="浦发银行",
        trade_date=DAY,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(100000000),
        net_buy=Decimal(6000000),
        buy_inst=Decimal(6000000),
        sell_inst=Decimal(0),
        reason="日涨幅偏离值达 7%",
        as_of=now,
        ingested_at=now,
        trade_id="T1",
        seats_buy=(seat,),
    )


class _Port:
    """只实现 `get_lhb_detail`：够 `SyncLhb.execute` 用，调用次数用于断言「没爬东财」。"""

    def __init__(self, details: list[LhbDetail]) -> None:
        self.details = details
        self.calls: list[date] = []

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        self.calls.append(trade_date)
        return self.details


class _Repo:
    def __init__(self, landed: bool) -> None:
        self.landed = landed
        self.replaced: list[date] = []
        self.commits = 0

    async def lhb_landed(self, trade_date: date) -> bool:
        return self.landed

    async def replace_lhb(self, trade_date, details, *, ingested_at):
        self.replaced.append(trade_date)
        return len(details), sum(len(d.seats_buy) + len(d.seats_sell) for d in details)

    async def replace_lhb_derived(self, trade_date, **kwargs):
        return 1, 1

    async def commit(self) -> None:
        self.commits += 1


async def test_window_skips_upstream_when_already_landed():
    """当天已经在库里（本调度器 / 手动 CLI / 历史回补）→ 直连返回，不再爬东财。"""
    port, repo = _Port([_detail()]), _Repo(landed=True)

    result = await SyncLhb(port, repo).execute(trade_date=DAY, skip_if_landed=True)

    assert port.calls == []
    assert repo.replaced == []
    assert result.fact == {"trade_date": DAY.isoformat(), "landed": True}
    assert result.gap is None


async def test_window_empty_before_publish_is_not_a_failure():
    """17:00 第一槽常常还没有数据：fact=None（尚未发布），不是 error。"""
    port, repo = _Port([]), _Repo(landed=False)

    result = await SyncLhb(port, repo).execute(trade_date=DAY, skip_if_landed=True)

    assert port.calls == [DAY]
    assert result.fact is None
    assert result.gap is not None and "尚未发布" in result.gap
    assert repo.replaced == []


async def test_manual_rerun_still_replaces_even_when_landed():
    """手动重跑不带开关：先删后插，上游订正才能刷进库。"""
    port, repo = _Port([_detail()]), _Repo(landed=True)

    result = await SyncLhb(port, repo).execute(trade_date=DAY)

    assert port.calls == [DAY]
    assert repo.replaced == [DAY]
    assert repo.commits == 1
    assert result.fact is not None and result.fact["records"] == 1
