"""撮合纯函数单测：盘口闸门 / 价格笼子 / 五档吃单 / 费用累计 / 时段闸。"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.config import Settings
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side, calc_fee
from app.trading.domain.matching import (
    FillPlan,
    MatchPlan,
    QueueMatchPlan,
    QueueState,
    _guard_out_of_band,
    book_gap,
    check_price,
    plan_fills,
)
from app.trading.domain.models import BookLevel, BookView, money

NOW = datetime(2026, 11, 19, 10, 0, 0, tzinfo=CN_TZ)
TODAY = date(2026, 11, 19)


def _book(*, asks=(), bids=(), ts=NOW, trade_date=TODAY) -> BookView:
    return BookView(
        code="600000",
        bids=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in bids),
        asks=tuple(BookLevel(price=Decimal(p), qty=q) for p, q in asks),
        ts=ts,
        ingested_at=ts or NOW,
        trade_date=trade_date,
        source="test",
    )


def test_book_gate():
    assert book_gap(_book(ts=None, trade_date=None), now=NOW, max_age_seconds=10) == "book.no_trade_date"
    assert (
        book_gap(_book(trade_date=date(2026, 11, 18)), now=NOW, max_age_seconds=10)
        == "book.not_today"
    )
    assert (
        book_gap(_book(ts=NOW - timedelta(seconds=11)), now=NOW, max_age_seconds=10)
        == "book.stale"
    )
    assert book_gap(_book(ts=NOW - timedelta(seconds=9)), now=NOW, max_age_seconds=10) is None


def test_buy_eats_multiple_levels_and_charges_min_commission_once():
    book = _book(asks=[("10.00", 500), ("10.01", 1000)], bids=[("9.99", 100)])
    plan = plan_fills(
        side=Side.BUY,
        limit_price=Decimal("10.05"),
        remaining_qty=1000,
        book=book,
    )
    assert [f.qty for f in plan.fills] == [500, 500]
    assert plan.fills[0].fee.total == Decimal("5.05")
    # 第二档只补 0.05：最低佣金 5 元已在第一档收过
    assert plan.fills[1].fee.total == Decimal("0.05")
    assert sum(f.fee.total for f in plan.fills) == calc_fee(
        Side.BUY, Decimal("10005.00")
    ).total
    assert plan.avg_price == money(Decimal(10005) / Decimal(1000))


def test_limit_price_is_the_intercept_line():
    book = _book(asks=[("10.10", 500)], bids=[("9.99", 500)])
    plan = plan_fills(
        side=Side.BUY, limit_price=Decimal("10.00"), remaining_qty=500, book=book
    )
    assert plan.fills == ()
    assert "book.no_fill_in_limit" in plan.gaps


def test_cash_cap_never_overdraws():
    book = _book(asks=[("10.00", 1000)], bids=[("9.99", 100)])
    plan = plan_fills(
        side=Side.BUY,
        limit_price=Decimal("10.10"),
        remaining_qty=1000,
        book=book,
        cash_for_order=Decimal("6000.00"),
    )
    filled = sum(f.qty for f in plan.fills)
    spent = sum((f.amount + f.fee.total for f in plan.fills), Decimal("0.00"))
    assert filled == 599  # 600 股要 6000 + 5.10 费用
    assert spent <= Decimal("6000.00")
    assert "risk.cash" in plan.gaps


def test_zero_cash_yields_gap_without_fills():
    book = _book(asks=[("10.00", 1000)])
    plan = plan_fills(
        side=Side.BUY,
        limit_price=Decimal("10.00"),
        remaining_qty=100,
        book=book,
        cash_for_order=Decimal("0.00"),
    )
    assert plan.fills == ()
    assert "risk.cash" in plan.gaps


def test_sell_only_hits_bids_above_limit():
    book = _book(bids=[("10.10", 300), ("10.00", 500)], asks=[("10.11", 100)])
    plan = plan_fills(
        side=Side.SELL,
        limit_price=Decimal("10.05"),
        remaining_qty=600,
        book=book,
        qty_for_order=600,
    )
    assert [f.qty for f in plan.fills] == [300]
    assert plan.fills[0].price == Decimal("10.10")
    # 卖出费用含印花税，按累计成交额计
    assert plan.fills[0].fee.total == calc_fee(Side.SELL, Decimal("3030.00")).total


def test_sell_capped_by_sellable_qty():
    book = _book(bids=[("10.10", 1000)], asks=[("10.11", 100)])
    plan = plan_fills(
        side=Side.SELL,
        limit_price=Decimal("10.00"),
        remaining_qty=500,
        book=book,
        qty_for_order=200,
    )
    assert sum(f.qty for f in plan.fills) == 200
    assert "risk.available" in plan.gaps


def test_empty_book_gaps():
    assert "book.empty_asks" in plan_fills(
        side=Side.BUY, limit_price=Decimal(10), remaining_qty=100, book=_book()
    ).gaps
    assert "book.empty_bids" in plan_fills(
        side=Side.SELL, limit_price=Decimal(10), remaining_qty=100, book=_book()
    ).gaps


def test_star_board_price_cage():
    book = _book(asks=[("100.00", 100)], bids=[("99.99", 100)])
    # 买入基准 = 卖一 100 → 102 是上限
    assert check_price(
        "688981",
        side=Side.BUY,
        price=Decimal("102.01"),
        limit_up=Decimal("120.00"),
        limit_down=Decimal("80.00"),
        book=book,
    ) == ["risk.price_out_of_cage"]
    assert check_price(
        "688981",
        side=Side.BUY,
        price=Decimal("102.00"),
        limit_up=Decimal("120.00"),
        limit_down=Decimal("80.00"),
        book=book,
    ) == []
    # 主板无笼子
    assert check_price(
        "600000",
        side=Side.BUY,
        price=Decimal("102.01"),
        limit_up=Decimal("120.00"),
        limit_down=Decimal("80.00"),
        book=book,
    ) == []
    # 涨跌停硬边界对所有板生效
    assert "risk.price_out_of_cage" in check_price(
        "600000",
        side=Side.BUY,
        price=Decimal("120.01"),
        limit_up=Decimal("120.00"),
        limit_down=Decimal("80.00"),
        book=_book(),
    )


# ---------------------------------------------------------------- 撮合兜底：板外价不成交


def test_buy_skips_ask_above_limit_up():
    """涨停 11.00 的股票出现 12.00 卖档：上游/涨跌停算错，跳过该档，不按板外价成交。"""
    book = _book(asks=[("10.00", 500), ("12.00", 500)])
    plan = plan_fills(
        side=Side.BUY,
        limit_price=Decimal("12.00"),
        remaining_qty=1000,
        book=book,
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
    )
    assert [fill.price for fill in plan.fills] == [Decimal("10.00")]
    assert "book.out_of_band" in plan.gaps


def test_sell_skips_bid_below_limit_down():
    book = _book(bids=[("9.00", 500), ("7.00", 500)])
    plan = plan_fills(
        side=Side.SELL,
        limit_price=Decimal("7.00"),
        remaining_qty=1000,
        book=book,
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
    )
    assert [fill.price for fill in plan.fills] == [Decimal("9.00")]
    assert "book.out_of_band" in plan.gaps


def test_all_levels_out_of_band_fills_nothing():
    """宁可漏撮：整侧盘口都在板外时一笔都不成交，只留 gap 说明原因。"""
    book = _book(asks=[("12.00", 500)])
    plan = plan_fills(
        side=Side.BUY,
        limit_price=Decimal("13.00"),
        remaining_qty=500,
        book=book,
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
    )
    assert plan.fills == ()
    assert plan.gaps == ("book.limit_up", "book.out_of_band")


def test_match_exit_guard_drops_out_of_band_fills():
    """撮合出口再兜一层：即使上游给了板外成交，也在这里丢弃并记 gap。"""
    inside = FillPlan(
        price=Decimal("15.00"),
        qty=100,
        amount=money(Decimal("1500.00")),
        fee=calc_fee(Side.SELL, Decimal("1500.00")),
        level=0,
    )
    outside = FillPlan(
        price=Decimal("9.99"),
        qty=600,
        amount=money(Decimal("5994.00")),
        fee=calc_fee(Side.SELL, Decimal("5994.00")),
        level=1,
    )
    outcome = QueueMatchPlan(
        plan=MatchPlan(
            fills=(inside, outside),
            benchmark=Decimal("15.00"),
            avg_price=Decimal("15.00"),
            slippage=Decimal("0.00"),
        ),
        state=QueueState(),
        sealed=False,
        queued=False,
    )

    guarded = _guard_out_of_band(
        outcome, side=Side.SELL, limit_up=Decimal("17.11"), limit_down=Decimal("14.00")
    )

    assert [fill.price for fill in guarded.plan.fills] == [Decimal("15.00")]
    assert guarded.plan.avg_price == Decimal("15.00")
    assert "book.out_of_band" in guarded.plan.gaps


def test_match_exit_guard_gaps_when_every_fill_is_out_of_band():
    outside = FillPlan(
        price=Decimal("9.99"),
        qty=600,
        amount=money(Decimal("5994.00")),
        fee=calc_fee(Side.SELL, Decimal("5994.00")),
        level=0,
    )
    outcome = QueueMatchPlan(
        plan=MatchPlan(fills=(outside,), avg_price=Decimal("9.99")),
        state=QueueState(),
        sealed=True,
        queued=True,
    )

    guarded = _guard_out_of_band(
        outcome, side=Side.SELL, limit_up=Decimal("17.11"), limit_down=Decimal("14.00")
    )

    assert guarded.plan.fills == ()
    assert guarded.plan.gaps == ("book.out_of_band",)


def test_split_stale_orders_stops_overnight_orders_from_matching():
    """隔夜委托不参与撮合（A 股当日有效）；当日单照常撮。"""
    from app.trading.application.matching import split_stale_orders
    from app.trading.domain.models import Order, OrderStatus

    def _order(order_id: int, submitted: datetime) -> Order:
        return Order(
            account_id=1,
            code="600000",
            side=Side.BUY,
            price=Decimal("10.00"),
            qty=100,
            status=OrderStatus.SUBMITTED,
            submitted_at=submitted,
            id=order_id,
        )

    yesterday = _order(1, NOW - timedelta(days=1))
    today = _order(2, NOW)
    fresh, stale = split_stale_orders([yesterday, today], NOW)

    assert [o.id for o in fresh] == [2]
    assert [o.id for o in stale] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hh", "mm"),
    [(9, 15), (9, 20), (9, 25), (9, 29), (14, 58)],
)
async def test_matcher_never_matches_in_auction_even_when_forced(
    hh: int, mm: int
) -> None:
    """09:15–09:30 与 14:57–15:00 的成交只能由竞价结算产生。

    `matcher_force_session` 只能绕过交易日历（本地演示开关），不能把连续竞价
    五档吃单带进集合竞价窗口——那段盘口本来就没有可成交的价（R9）。
    """
    from app.trading.application.matching import OrderMatcher

    class _ExplodingRepo:
        # T+1 解锁（item 88 P1-1）在竞价窗口里本来就该跑：允许它读账户列表并提交。
        # 撮合相关的仓储调用（清竞价标记、读在途委托）仍必须是零次。
        async def list_accounts(self):
            return []

        async def commit(self) -> None:
            pass

        async def clear_auction_pending(self, **_kwargs):  # pragma: no cover
            raise AssertionError("竞价窗口不应触碰撮合仓储")

        async def list_open_orders(self, **_kwargs):  # pragma: no cover
            raise AssertionError("竞价窗口不应读取在途委托")

    @asynccontextmanager
    async def scope():
        yield _ExplodingRepo()

    matcher = OrderMatcher(
        repo_scope=scope,
        market=object(),
        settings=Settings(matcher_force_session=True),
    )
    summary = await matcher.run_once(
        now=datetime(2026, 11, 19, hh, mm, tzinfo=CN_TZ)
    )

    assert summary.scanned == 0
    assert summary.filled_orders == 0


class _EmptyRollRepo:
    """T+1 解锁的最小仓储桩：没有账户要解锁，只需能走完一轮。"""

    async def list_accounts(self):
        return []

    async def commit(self) -> None:
        pass


def _roll_window_matcher():
    from app.trading.application.matching import OrderMatcher

    @asynccontextmanager
    async def scope():
        yield _EmptyRollRepo()

    return OrderMatcher(repo_scope=scope, market=object(), settings=Settings())


@pytest.mark.asyncio
async def test_should_run_in_opening_auction_before_t1_roll() -> None:
    """09:16 竞价窗口、当天还没解锁：循环要跑（兜底 T+1 解锁，09:25 结算前放开隔夜仓）。"""
    matcher = _roll_window_matcher()
    assert await matcher._should_run(datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)) is True


@pytest.mark.asyncio
async def test_should_run_skips_roll_window_after_t1_roll() -> None:
    """解锁跑过之后（`_rolled_day` 已记）：竞价窗口不再每 3 秒空转写 task_run。"""
    matcher = _roll_window_matcher()
    now = datetime(2026, 11, 19, 9, 16, tzinfo=CN_TZ)
    await matcher._roll_t1(now)
    assert await matcher._should_run(now) is False


@pytest.mark.asyncio
async def test_should_run_false_before_unlock_time() -> None:
    """09:10（盘前，解锁时点 09:15 之前）：不撮合也不解锁。"""
    matcher = _roll_window_matcher()
    assert await matcher._should_run(datetime(2026, 11, 19, 9, 10, tzinfo=CN_TZ)) is False


@pytest.mark.asyncio
async def test_should_run_true_in_continuous_session() -> None:
    """10:00 连续竞价：正常撮合轮次。"""
    matcher = _roll_window_matcher()
    assert await matcher._should_run(datetime(2026, 11, 19, 10, 0, tzinfo=CN_TZ)) is True


# -- 九轮 P1：run_once 运行位/健康态/台账的 try 外窗口（#465 协调端新报） ----------

_AFTER_HOURS = datetime(2026, 11, 19, 20, 0, tzinfo=CN_TZ)  # 盘后：_run_once 快速空轮


class _StartedRaisesHistory:
    """第一次 `started()` 抛错（DB 抖动形态），第二次正常返回 run_id。"""

    def __init__(self) -> None:
        self.started_calls = 0
        self.finished_calls: list[dict] = []

    async def started(self, task_name, *, trigger, started_at):
        self.started_calls += 1
        if self.started_calls == 1:
            raise RuntimeError("task_run started 炸")
        return 11

    async def finished(self, run_id, **kwargs) -> None:
        self.finished_calls.append({"run_id": run_id, **kwargs})


class _CancelAtStartedHistory:
    """第一次 `started()` 挂住（慢提交后被取消的形态），第二次正常。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.started_calls = 0
        self.finished_calls: list[dict] = []

    async def started(self, task_name, *, trigger, started_at):
        self.started_calls += 1
        if self.started_calls == 1:
            self.entered.set()
            await asyncio.Event().wait()  # 永不返回，由测试 cancel
        return 12

    async def finished(self, run_id, **kwargs) -> None:
        self.finished_calls.append({"run_id": run_id, **kwargs})


class _RecordingHistory:
    """正常 started 发号、记录每次 finished。"""

    def __init__(self, run_id: int = 7) -> None:
        self._run_id = run_id
        self.finished_calls: list[dict] = []

    async def started(self, task_name, *, trigger, started_at):
        return self._run_id

    async def finished(self, run_id, **kwargs) -> None:
        self.finished_calls.append({"run_id": run_id, **kwargs})


class _ExplodingFinishedHistory(_RecordingHistory):
    """`finished()` 自身抛错：台账错误不得顶掉本轮真实结局。"""

    async def finished(self, run_id, **kwargs) -> None:
        raise RuntimeError("台账炸")


def _lifecycle_matcher(history, repo_scope=None):
    from app.trading.application.matching import OrderMatcher

    @asynccontextmanager
    async def scope():
        yield _EmptyRollRepo()

    return OrderMatcher(
        repo_scope=repo_scope or scope,
        market=object(),
        settings=Settings(),
        history=history,
    )


@pytest.mark.asyncio
async def test_run_once_started_failure_does_not_wedge_matcher() -> None:
    """行为 1/3(a) 异常形态：`started()` 抛错后运行位必须释放，第二轮正常起跑。

    红（4ee808ab）：`self._running = True` 之后、`try:` 之前有 `await
    self._history.started(...)`，抛错走不到 `finally`，之后每一轮都被自己挡成
    Conflict(`system.matcher_running`)——「永久 409」。本 fake 的 started() 失败
    不落库、交不出 run_id，台账不得出现 `finished(None)` 空转；真 recorder「行已
    提交、句柄被取消」的窗口与就地收口见 `test_task_run_started_cancel_db.py`
    （十轮 A10-P2）。
    """
    history = _StartedRaisesHistory()
    matcher = _lifecycle_matcher(history)
    with pytest.raises(RuntimeError, match="task_run started 炸"):
        await matcher.run_once(now=_AFTER_HOURS)
    summary = await matcher.run_once(now=_AFTER_HOURS)  # 未修形态在此抛 Conflict
    assert summary.scanned == 0
    assert [c["run_id"] for c in history.finished_calls] == [11]
    assert history.finished_calls[0]["ok"] is True


@pytest.mark.asyncio
async def test_run_once_cancelled_at_started_does_not_wedge_matcher() -> None:
    """行为 1/2/3(a) 取消形态：在 started() 的 await 上被取消，运行位与健康态都落终态。

    红（4ee808ab）：CancelledError 同样绕过 finally——`_running` 永久 True、
    `_health["state"]` 僵尸在 `running`、第二轮 409。
    """
    history = _CancelAtStartedHistory()
    matcher = _lifecycle_matcher(history)
    task = asyncio.create_task(matcher.run_once(now=_AFTER_HOURS))
    await asyncio.wait_for(history.entered.wait(), timeout=5)
    assert matcher._running is True  # 真在飞：运行位由 run_once 自己置上
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert matcher._health["state"] == "error"
    assert history.finished_calls == []  # fake 未插行：无 run_id，也不空转
    summary = await matcher.run_once(now=_AFTER_HOURS)
    assert summary.scanned == 0


@pytest.mark.asyncio
async def test_run_once_cancelled_mid_round_closes_task_run_row() -> None:
    """行为 3(b)：started 已发号、在撮合本体里被取消——那一行 task_run 当场收口。

    红（4ee808ab）：`except Exception` 接不住 CancelledError，只有 finally 跑，
    台账行悬在 running、健康态僵尸。收口选择「当场补写 ok=False + 取消继续传播」
    （与调度器 `_run` 的 CancelledError 分支同口径），启动/周期 `abandon_running`
    作第二层兜底而非主收口——否则页面上的假「运行中」要留到下个 sweep。
    """
    history = _RecordingHistory(run_id=7)
    entered = asyncio.Event()

    @asynccontextmanager
    async def hanging_scope():
        entered.set()
        await asyncio.Event().wait()  # 永不返回，由测试 cancel
        yield _EmptyRollRepo()

    matcher = _lifecycle_matcher(history, repo_scope=hanging_scope)
    task = asyncio.create_task(matcher.run_once(now=_AFTER_HOURS))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(history.finished_calls) == 1  # 未修形态：[]
    closing = history.finished_calls[0]
    assert closing["run_id"] == 7 and closing["ok"] is False
    assert "取消" in (closing.get("error") or "")
    assert matcher._health["state"] == "error"


@pytest.mark.asyncio
async def test_run_once_keeps_match_error_when_ledger_close_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """行为 4：except Exception 分支里 `finished()` 自身抛错，原始撮合异常必须保持上抛。

    红（4ee808ab）：台账错误直接顶掉原始异常（原始只在 __context__ 链里），
    排障时看到的是「台账炸」而不是真正的撮合失败原因。处置：包住收口、只记
    warning——台账失败照旧可见（admin 页 task_run 缺终态 + 日志），但本轮结局
    以撮合异常为准。
    """

    @asynccontextmanager
    async def boom_scope():
        raise RuntimeError("原始撮合错")
        yield _EmptyRollRepo()  # pragma: no cover

    matcher = _lifecycle_matcher(_ExplodingFinishedHistory(), repo_scope=boom_scope)
    with caplog.at_level(logging.WARNING), pytest.raises(
        RuntimeError, match="原始撮合错"
    ):  # 未修形态抛「台账炸」
        await matcher.run_once(now=_AFTER_HOURS)
    assert "收口失败" in caplog.text
    assert matcher._health["state"] == "error"
