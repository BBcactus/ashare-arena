"""龙虎榜窗口轮询（17:00–20:00 每 5 分钟）的取数语义。

- 当天已落库 → 不再爬东财（`skip_if_landed`）；
- 上游返回空列表 → `fact=None` + 「尚未发布」，**不是失败**（调度器据此 5 分钟后再来）；
- 手动 `--what lhb` 不带开关 → 照旧先删后插，能刷新上游订正。
"""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date
from decimal import Decimal

import pytest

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
        self.details: list[LhbDetail] = []
        self.derived: dict = {}
        self.by_day: dict = {}
        self.derived_dates: list[date] = []

    async def lhb_landed(self, trade_date: date) -> bool:
        return self.landed

    async def replace_lhb(self, trade_date, details, *, ingested_at):
        self.replaced.append(trade_date)
        self.details = list(details)
        return len(details), sum(len(d.seats_buy) + len(d.seats_sell) for d in details)

    async def replace_lhb_derived(self, trade_date, *, stock_stats, market_stat, orgs, ingested_at):
        self.derived_dates.append(trade_date)
        # 保留单日视图，兼容既有断言；按日视图供混合日期用例断言。
        if trade_date == DAY:
            self.derived = {
                "market_stat": market_stat,
                "orgs": orgs,
                "stock_stats": stock_stats,
            }
        self.by_day[trade_date] = (stock_stats, market_stat, orgs)
        return len(stock_stats), 1 if market_stat is not None else 0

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


async def test_mixed_trade_dates_rewrites_only_target_day_derived(
    caplog: pytest.LogCaptureFixture,
):
    """明细混入两个交易日时，只重写目标日的派生统计，非目标日派生行不被整日删重。

    注入点（P2-2）：`SyncLhb` 对 `derive_lhb_by_day` 的每个交易日各调一次
    `replace_lhb_derived` 会把非目标日的派生表整日 DELETE 再写——比基线的删除面更大。
    修正后只重写「本批完整覆盖」的目标日（`get_lhb_detail` 按日取数），其余日跳过并
    记 warning。断言 `replace_lhb_derived` 只对目标日调用，即非目标日既有派生行不被删。
    """
    other_day = date(2026, 11, 24)
    other = replace(
        _detail(),
        trade_date=other_day,
        trade_id="T2",
        net_buy=Decimal(2000000),
        buy_inst=Decimal(0),
        seats_buy=(),
    )
    port, repo = _Port([_detail(), other]), _Repo(landed=False)

    with caplog.at_level(logging.WARNING):
        result = await SyncLhb(port, repo).execute(trade_date=DAY)

    assert result.fact is not None and result.fact["records"] == 2
    # 目标日派生只数目标日的记录，另一日的净额不被折进来。
    target_market = repo.derived["market_stat"]
    assert target_market is not None
    assert target_market.trade_date == DAY
    assert target_market.record_count == 1
    assert target_market.net_amt == Decimal(6000000)
    # 关键不变式：派生表只对目标日整日替换，非目标日一次都没被调用（其旧派生行保留）。
    assert repo.derived_dates == [DAY]
    assert other_day not in repo.by_day
    # 混入非目标日的明细必须可见（不静默丢弃）。
    assert any(
        "非目标交易日" in record.getMessage() and other_day.isoformat() in record.getMessage()
        for record in caplog.records
    )


async def test_sync_lhb_fact_reports_target_day_counts_and_market_flag():
    """SyncLhb 的 fact 只报目标日：`stats`/`orgs` 是计数，`market` 是当日全市场统计
    是否落库的 0/1 标记。

    P2-1 口径锁（2026-12-04 起）：`market` 旧含义是「营业部/席位行数」（与 `orgs` 同为
    计数），本片改为 0/1 标记。这里让 `orgs > 1` 而 `market == 1`，若把 `market` 改回
    「行数」本断言即红。
    """
    seat_inst = LhbSeat(
        name="机构专用", side="buy", buy=Decimal(5000000), sell=Decimal(0),
        net=Decimal(5000000), seat_type="inst", seat_code="I1",
    )
    seat_north = LhbSeat(
        name="沪股通专用", side="sell", buy=Decimal(0), sell=Decimal(1000000),
        net=Decimal(-1000000), seat_type="north", seat_code="N1",
    )
    first = _detail()  # 600000，一条机构买入席位
    second = replace(
        _detail(), code="600001", trade_id="T2",
        seats_buy=(seat_inst,), seats_sell=(seat_north,),
    )
    port, repo = _Port([first, second]), _Repo(landed=False)

    result = await SyncLhb(port, repo).execute(trade_date=DAY)

    fact = result.fact
    assert fact is not None
    assert fact["trade_date"] == DAY.isoformat()
    assert fact["records"] == 2
    assert fact["stats"] == 2       # 两只股票各一条个股统计
    assert fact["orgs"] == 3        # (600000,机构) (600001,机构) (600001,北向)
    assert fact["market"] == 1      # 有当日全市场统计 → 1，而不是营业部行数 3
    assert fact["market"] != fact["orgs"]


async def test_sync_lhb_fact_market_flag_is_zero_without_primary_record():
    """无主记录 → 当日全市场统计不落库 → `fact["market"] == 0`（锁住 0/1 语义的下界）。"""
    non_primary = replace(_detail(), is_primary=False)
    port, repo = _Port([non_primary]), _Repo(landed=False)

    result = await SyncLhb(port, repo).execute(trade_date=DAY)

    fact = result.fact
    assert fact is not None
    assert fact["records"] == 1
    assert fact["market"] == 0
    assert fact["stats"] == 0
    assert fact["orgs"] == 0


async def test_duplicate_trade_id_is_deduped_before_write_and_derivation():
    """重复 TRADE_ID 必须在用例入口去重，落库与派生统计吃同一份列表。

    仓储层的兜底去重只保证 `lhb_record` 不撞主键；派生统计若吃原始列表，
    `lhb_market_stat.record_count` / `net_amt` 与 `lhb_org` 金额会按重复条数翻倍。
    """
    original = _detail()
    duplicate = replace(
        _detail(),
        net_buy=Decimal(12000000),
        buy_inst=Decimal(12000000),
        seats_buy=(
            LhbSeat(
                name="机构专用",
                side="buy",
                buy=Decimal(12000000),
                sell=Decimal(0),
                net=Decimal(12000000),
                seat_type="inst",
                seat_code="I1",
            ),
        ),
    )
    port, repo = _Port([original, duplicate]), _Repo(landed=False)

    result = await SyncLhb(port, repo).execute(trade_date=DAY)

    assert result.fact is not None and result.fact["records"] == 1
    assert repo.details == [original]  # 用例层保留第一条；仓储兜底去重仍在，只是这份输入不再需要它

    market = repo.derived["market_stat"]
    assert market is not None
    assert market.record_count == 1
    assert market.net_amt == Decimal(6000000)  # 不能是 6m + 12m

    assert len(repo.derived["orgs"]) == 1
    assert repo.derived["orgs"][0].buy_amt == Decimal(6000000)
