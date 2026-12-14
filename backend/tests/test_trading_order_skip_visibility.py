"""撮合跳过可见性（roadmap #17）：原因落库、有界写与终态清空。

问题：盘口缺失/过期时 matcher 只在本轮 summary 记 gap，订单仍是 `submitted`，
agent 只看到「未成交」，分不清「价格没到拦截线」与「撮合没数据可用」。
这里钉住三件事：跳过原因写到委托行、同原因按阈值节流、终态清空。
"""
from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.matching import (
    MATCH_SKIP_CODES,
    MATCH_SKIP_OTHER,
    first_recordable_match_skip,
    should_record_match_skip,
)
from app.trading.application.orders import cancel_order, place_order
from app.trading.domain.matching import MatchPlan, QueueMatchPlan
from app.trading.domain.models import (
    BookLevel,
    BookView,
    MatchSummary,
    Order,
    OrderStatus,
)
from tests.test_trading_order_flow import (
    NOW,
    PERSONAL_ACCOUNT_ID,
    TODAY,
    FakeMarket,
    FakeRepo,
    _buy,
    _limit_up_buy_setup,
    _limit_up_quote,
    _matcher,
    _quote,
    _sealed_book,
    _sell_book,
    _sell_setup,
    _settings,
    _setup,
)

AUCTION_NOW = datetime(2026, 11, 19, 9, 26, tzinfo=CN_TZ)


def _book_with_ts(ts: datetime, *, trade_date: date = TODAY) -> BookView:
    return BookView(
        code="600000",
        bids=(BookLevel(Decimal("9.99"), 500),),
        asks=(BookLevel(Decimal("10.00"), 1000),),
        ts=ts,
        ingested_at=ts,
        trade_date=trade_date,
        source="test",
    )


async def _skip_round(
    repo, order: Order, *, quote, book
) -> MatchSummary:
    matcher = _matcher(repo, FakeMarket(_quote(), _sell_book(("9.99", 500))))
    summary = MatchSummary()
    await matcher._apply(order=order, quote=quote, book=book, now=NOW, summary=summary)
    return summary


@pytest.mark.asyncio
async def test_quote_missing_is_persisted_on_order():
    repo, account_id, order = await _sell_setup()

    summary = await _skip_round(repo, order, quote=None, book=_book_with_ts(NOW))

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip == "quote.missing"
    assert fresh.last_match_at == NOW
    assert repo.skip_writes == 1
    assert summary.skipped == {"600000:quote.missing": 1}
    # 列表/详情同源序列化能读到（`Order.to_payload` 被 /portfolio/order 与
    # /order/{id} 共用）。
    listed = await repo.list_orders(account_id)
    payload = listed[0].to_payload()
    assert payload["last_match_skip"] == "quote.missing"
    assert payload["last_match_at"] == NOW


@pytest.mark.asyncio
async def test_book_missing_is_persisted_on_order():
    repo, _account_id, order = await _sell_setup()

    await _skip_round(repo, order, quote=_quote(), book=None)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip == "book.missing"
    assert fresh.last_match_at == NOW
    assert repo.skip_writes == 1


@pytest.mark.asyncio
async def test_book_not_today_is_persisted_on_order():
    repo, _account_id, order = await _sell_setup()
    book = _book_with_ts(NOW, trade_date=date(2026, 11, 18))

    await _skip_round(repo, order, quote=_quote(), book=book)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip == "book.not_today"
    assert fresh.last_match_at == NOW


@pytest.mark.asyncio
async def test_book_stale_is_persisted_on_order():
    repo, _account_id, order = await _sell_setup()
    book = _book_with_ts(NOW - timedelta(seconds=11))

    await _skip_round(repo, order, quote=_quote(), book=book)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip == "book.stale"
    assert fresh.last_match_at == NOW


@pytest.mark.asyncio
async def test_auction_quote_book_skew_is_persisted():
    """竞价窗口 quote 与五档时间戳差 >2s：记 `quote.book_skew`，不动订单状态。"""
    repo, _account_id, order = await _sell_setup()
    quote = replace(_quote(), as_of=AUCTION_NOW)
    book = _book_with_ts(AUCTION_NOW - timedelta(seconds=3))
    matcher = _matcher(repo, FakeMarket(quote, book))

    await matcher._apply(
        order=order, quote=quote, book=book, now=AUCTION_NOW, summary=MatchSummary()
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip == "quote.book_skew"
    assert fresh.last_match_at == AUCTION_NOW
    assert repo.skip_writes == 1
    payload = fresh.to_payload()
    assert payload["last_match_skip"] == "quote.book_skew"
    assert payload["last_match_at"] == AUCTION_NOW


@pytest.mark.asyncio
async def test_same_reason_is_throttled_but_reason_change_writes_immediately():
    """同原因 60s 内不重复写；原因变化立即写；超过阈值再写一次。"""
    repo, _account_id, order = await _sell_setup()
    matcher = _matcher(repo, FakeMarket(_quote(), _sell_book(("9.99", 500))))

    await matcher._apply(
        order=order, quote=None, book=None, now=NOW, summary=MatchSummary()
    )
    assert repo.skip_writes == 1

    # 同一原因 3 秒后：不写。
    await matcher._apply(
        order=repo.orders[order.id],
        quote=None,
        book=None,
        now=NOW + timedelta(seconds=3),
        summary=MatchSummary(),
    )
    assert repo.skip_writes == 1
    assert repo.orders[order.id].last_match_at == NOW

    # 原因变化（quote.missing → book.missing）：立即写，不等阈值。
    await matcher._apply(
        order=repo.orders[order.id],
        quote=_quote(),
        book=None,
        now=NOW + timedelta(seconds=6),
        summary=MatchSummary(),
    )
    assert repo.skip_writes == 2
    assert repo.orders[order.id].last_match_skip == "book.missing"
    assert repo.orders[order.id].last_match_at == NOW + timedelta(seconds=6)

    # 同原因超过 60s：刷新时间戳。
    await matcher._apply(
        order=repo.orders[order.id],
        quote=_quote(),
        book=None,
        now=NOW + timedelta(seconds=67),
        summary=MatchSummary(),
    )
    assert repo.skip_writes == 3
    assert repo.orders[order.id].last_match_at == NOW + timedelta(seconds=67)


def test_threshold_decision_is_pure():
    """阈值判据本身：未落库/原因变化/NULL 时间/到期四种情形。"""
    order = Order(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
        id=1,
        submitted_at=NOW,
    )
    interval = 60.0
    assert should_record_match_skip(
        order, reason="book.stale", now=NOW, min_interval_seconds=interval
    )
    order.last_match_skip = "book.stale"
    order.last_match_at = NOW
    assert not should_record_match_skip(
        order,
        reason="book.stale",
        now=NOW + timedelta(seconds=59),
        min_interval_seconds=interval,
    )
    assert should_record_match_skip(
        order,
        reason="book.stale",
        now=NOW + timedelta(seconds=60),
        min_interval_seconds=interval,
    )
    assert should_record_match_skip(
        order,
        reason="quote.missing",
        now=NOW + timedelta(seconds=1),
        min_interval_seconds=interval,
    )
    unsaved = Order(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
    )
    assert not should_record_match_skip(
        unsaved, reason="book.stale", now=NOW, min_interval_seconds=interval
    )


@pytest.mark.asyncio
async def test_partial_fill_without_persistable_gap_clears_stale_skip():
    """`book.stale` → 盘口恢复 → 部分成交且本轮无持久化 gap：旧原因清空、时间刷新。

    这正是评审对抗实测的反例：旧实现只在「跳过」时写，部分成交后仍挂着
    `book.stale`，与真实（数据已恢复、成交已发生）相反。
    """
    repo, _account_id, order = await _sell_setup()
    order.last_match_skip = "book.stale"
    order.last_match_at = NOW - timedelta(seconds=5)
    book = _sell_book(("9.99", 1000))
    matcher = _matcher(repo, FakeMarket(_quote(), book))

    await matcher._apply(
        order=order, quote=_quote(), book=book, now=NOW, summary=MatchSummary()
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.PARTIAL
    assert fresh.filled_qty == 1000
    assert fresh.last_match_skip is None
    assert fresh.last_match_at == NOW


@pytest.mark.asyncio
async def test_partial_fill_with_slippage_does_not_persist_slippage():
    """部分成交 + `slippage` gap：滑点是成交质量指标，不得作为跳过原因落库。"""
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(1000), now=NOW)
    order = repo.orders[1]
    order.last_match_skip = "book.stale"
    order.last_match_at = NOW - timedelta(seconds=5)
    book = BookView(
        code="600000",
        bids=(BookLevel(Decimal("9.00"), 500),),
        asks=(BookLevel(Decimal("10.00"), 500),),
        ts=NOW,
        ingested_at=NOW,
        trade_date=TODAY,
        source="test",
    )
    matcher = _matcher(repo, FakeMarket(_quote(), book))
    summary = MatchSummary()

    await matcher._apply(order=order, quote=_quote(), book=book, now=NOW, summary=summary)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.PARTIAL
    assert "600000:slippage" in summary.skipped
    assert fresh.last_match_skip is None
    assert fresh.last_match_at == NOW


@pytest.mark.asyncio
async def test_plan_gap_is_persisted_without_separate_skip_write():
    """数据可用但限价内无成交：plan gap 随订单行保存，显示 `book.no_fill_in_limit`。"""
    repo, _account_id, order = await _sell_setup()
    book = _sell_book(("9.40", 500))  # 卖单限价 9.50，买盘够不着
    matcher = _matcher(repo, FakeMarket(_quote(), book))
    summary = MatchSummary()

    await matcher._apply(order=order, quote=_quote(), book=book, now=NOW, summary=summary)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.filled_qty == 0
    assert summary.skipped == {"600000:book.no_fill_in_limit": 1}
    assert fresh.last_match_skip == "book.no_fill_in_limit"
    assert fresh.last_match_at == NOW
    # 走的是订单行保存（与撮合同事务），不是额外的可见性 UPDATE。
    assert repo.skip_writes == 0


def test_persistable_codes_exclude_slippage():
    """落库码表是正表：`slippage` 与部分成交不是跳过原因。"""
    assert "slippage" not in MATCH_SKIP_CODES
    assert "quote.book_skew" in MATCH_SKIP_CODES
    assert "book.no_fill_in_limit" in MATCH_SKIP_CODES


class _BrokenSkipRepo(FakeRepo):
    """可见性写入必炸的仓储：证明失败只丢可见性。"""

    async def record_match_skip(self, *args, **kwargs):
        raise RuntimeError("visibility write failed")


@pytest.mark.asyncio
async def test_visibility_write_failure_keeps_skip_reason_and_order():
    repo, _account_id, order = await _sell_setup()
    broken = _BrokenSkipRepo()
    broken.accounts = repo.accounts
    broken.orders = repo.orders
    matcher = _matcher(broken, FakeMarket(_quote(), _sell_book(("9.99", 500))))
    summary = MatchSummary()

    await matcher._apply(
        order=order,
        quote=None,
        book=_book_with_ts(NOW),
        now=NOW,
        summary=summary,
    )

    fresh = broken.orders[order.id]
    assert summary.skipped == {"600000:quote.missing": 1}
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip is None
    assert broken.skip_writes == 0


@pytest.mark.asyncio
async def test_full_fill_clears_last_skip():
    """全部成交进入终态：两列清空。"""
    repo, _account_id, order = await _sell_setup()
    order.last_match_skip = "book.stale"
    order.last_match_at = NOW - timedelta(seconds=5)
    book = _sell_book(("9.99", 9000))
    matcher = _matcher(repo, FakeMarket(_quote(), book))

    await matcher._apply(
        order=order, quote=_quote(), book=book, now=NOW, summary=MatchSummary()
    )

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.FILLED
    assert fresh.last_match_skip is None
    assert fresh.last_match_at is None


@pytest.mark.asyncio
async def test_cancel_clears_last_skip():
    repo, market = _setup()
    await place_order(repo, market, _settings(), _buy(100), now=NOW)
    order = repo.orders[1]
    order.last_match_skip = "book.missing"
    order.last_match_at = NOW

    await cancel_order(repo, _settings(), order.id, now=NOW)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.CANCELLED
    assert fresh.last_match_skip is None
    assert fresh.last_match_at is None


def test_legacy_order_serializes_nulls():
    """老订单（两列 NULL）序列化正常，新增字段为 null。"""
    order = Order(
        account_id=PERSONAL_ACCOUNT_ID,
        code="600000",
        side=Side.BUY,
        price=Decimal("10.00"),
        qty=100,
        submitted_at=NOW,
    )
    payload = order.to_payload()
    assert payload["last_match_skip"] is None
    assert payload["last_match_at"] is None


@pytest.mark.asyncio
async def test_partial_fill_keeps_persistable_queued_gap():
    """部分成交与 `book.limit_up_queued` 并存：该 gap 仍成立，必须保留而不是清空。"""
    repo, _market, order = await _limit_up_buy_setup(volume=1_000_000)
    order.queue_ahead = 0
    order.queue_ref_volume = 1_000_000
    order.queue_ref_seal = 1000
    order.queued_at = NOW
    book = _sealed_book(1000)
    quote = _limit_up_quote(1_000_500)
    matcher = _matcher(repo, FakeMarket(quote, book))
    summary = MatchSummary()

    await matcher._apply(order=order, quote=quote, book=book, now=NOW, summary=summary)

    fresh = repo.orders[order.id]
    assert fresh.status is OrderStatus.PARTIAL
    assert fresh.filled_qty == 500
    assert fresh.last_match_skip == "book.limit_up_queued"
    assert fresh.last_match_at == NOW


def test_recordable_gap_prefers_known_code_then_falls_back():
    assert first_recordable_match_skip(["slippage"]) is None
    assert first_recordable_match_skip(["slippage", "risk.cash"]) == "risk.cash"
    assert first_recordable_match_skip(["future.new_gap"]) == MATCH_SKIP_OTHER
    assert first_recordable_match_skip(["future.new_gap", "risk.cash"]) == "risk.cash"


@pytest.mark.asyncio
async def test_unknown_plan_gap_is_persisted_as_other(monkeypatch, caplog):
    """白名单外的 plan gap 不得静默：落 `match.skip_other` 并限流 warning。"""
    repo, _account_id, order = await _sell_setup()

    def fake_plan_order_fills(**_kwargs):
        return QueueMatchPlan(plan=MatchPlan(gaps=("future.new_gap",)))

    monkeypatch.setattr(
        "app.trading.application.matching.plan_order_fills", fake_plan_order_fills
    )
    book = _sell_book(("9.99", 500))
    matcher = _matcher(repo, FakeMarket(_quote(), book))
    with caplog.at_level(logging.WARNING):
        await matcher._apply(
            order=order, quote=_quote(), book=book, now=NOW, summary=MatchSummary()
        )

    fresh = repo.orders[order.id]
    assert fresh.last_match_skip == MATCH_SKIP_OTHER
    assert any(
        "unknown match skip gap" in record.getMessage() for record in caplog.records
    )


@pytest.mark.asyncio
async def test_visibility_failures_are_log_throttled(caplog):
    """系统性写失败：连续 20 次只留 1 条完整 warning，其余计数抑制。"""
    repo, _account_id, order = await _sell_setup()
    broken = _BrokenSkipRepo()
    broken.accounts = repo.accounts
    broken.orders = repo.orders
    matcher = _matcher(broken, FakeMarket(_quote(), _sell_book(("9.99", 500))))

    with caplog.at_level(logging.WARNING):
        for _ in range(20):
            await matcher._apply(
                order=order,
                quote=None,
                book=_book_with_ts(NOW),
                now=NOW,
                summary=MatchSummary(),
            )

    failures = [
        record
        for record in caplog.records
        if "record match skip failed" in record.getMessage()
    ]
    assert 1 <= len(failures) <= 2
    assert matcher._skip_warn.suppressed_total == 19


class _NoWriteRepo(FakeRepo):
    """UPDATE 命中 0 行：订单已终态，正常路径。"""

    async def record_match_skip(self, *args, **kwargs):
        return False


@pytest.mark.asyncio
async def test_zero_row_update_is_normal_path(caplog):
    repo, _account_id, order = await _sell_setup()
    no_write = _NoWriteRepo()
    no_write.accounts = repo.accounts
    no_write.orders = repo.orders
    matcher = _matcher(no_write, FakeMarket(_quote(), _sell_book(("9.99", 500))))

    with caplog.at_level(logging.WARNING):
        await matcher._apply(
            order=order,
            quote=None,
            book=_book_with_ts(NOW),
            now=NOW,
            summary=MatchSummary(),
        )

    fresh = no_write.orders[order.id]
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip is None
    assert fresh.last_match_at is None
    assert not [
        record
        for record in caplog.records
        if "record match skip failed" in record.getMessage()
    ]


class _BusyBrokenRepo(_BrokenSkipRepo):
    async def try_lock_account(self, account_id):
        return False


@pytest.mark.asyncio
async def test_lock_path_visibility_failure_is_isolated():
    """锁内跳过（account.busy）可见性写失败：仍按原原因跳过，不动订单。"""
    repo, _account_id, order = await _sell_setup()
    broken = _BusyBrokenRepo()
    broken.accounts = repo.accounts
    broken.orders = repo.orders
    book = _sell_book(("9.99", 500))
    matcher = _matcher(broken, FakeMarket(_quote(), book))
    summary = MatchSummary()

    await matcher._apply(
        order=order, quote=_quote(), book=book, now=NOW, summary=summary
    )

    fresh = broken.orders[order.id]
    assert summary.skipped == {"600000:account.busy": 1}
    assert fresh.status is OrderStatus.SUBMITTED
    assert fresh.last_match_skip is None
    assert broken.skip_writes == 0


@pytest.mark.asyncio
async def test_at_most_one_visibility_write_per_order_round():
    """每轮每单至多一次可见性写：跳过轮 ≤1 次 UPDATE，plan 轮不额外发 UPDATE。"""
    repo, _account_id, order = await _sell_setup()
    matcher = _matcher(repo, FakeMarket(_quote(), _sell_book(("9.99", 500))))
    await matcher._apply(
        order=order, quote=None, book=_book_with_ts(NOW), now=NOW, summary=MatchSummary()
    )
    assert (repo.skip_writes, repo.save_writes) == (1, 0)

    await matcher._apply(
        order=repo.orders[order.id],
        quote=None,
        book=_book_with_ts(NOW),
        now=NOW + timedelta(seconds=3),
        summary=MatchSummary(),
    )
    assert repo.skip_writes == 1  # 同原因 60s 内不重复写

    repo2, _account_id2, order2 = await _sell_setup()
    book2 = _sell_book(("9.40", 500))
    matcher2 = _matcher(repo2, FakeMarket(_quote(), book2))
    await matcher2._apply(
        order=order2,
        quote=_quote(),
        book=book2,
        now=NOW,
        summary=MatchSummary(),
    )
    assert (repo2.skip_writes, repo2.save_writes) == (0, 1)
