"""行情身份护栏：code 断言 + 库内收盘锚点 + 批量剔除 + 开关与兜底。

复现 2026-12-04 600459 串号事故的输入：请求 600459，拿到的却是 600601 的行情。
错价本身是「自洽」的（按 600601 昨收算出来的板内价），所以只测价格区间没用——
这里测的是外部事实：返回代码必须对得上、昨收必须对得上库内收盘。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.marketdata.domain.models import Quote
from app.shared.kernel.errors import DataUnavailable
from app.trading.infrastructure.quote_identity import (
    QuoteIdentityGuard,
    QuoteIdentityPolicy,
)

CN = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 12, 4)
AS_OF = datetime(2026, 12, 4, 9, 26, tzinfo=CN)


def _quote(
    code: str = "600459",
    *,
    price: str = "9.99",
    prev_close: str = "10.00",
    as_of: datetime = AS_OF,
) -> Quote:
    return Quote(
        code=code,
        name="贵研铂业" if code == "600459" else "方正科技",
        price=Decimal(price),
        change_pct=Decimal("-0.01"),
        prev_close=Decimal(prev_close),
        limit_up=Decimal("11.00"),
        limit_down=Decimal("9.00"),
        volume=1000,
        amount=Decimal("9990.00"),
        as_of=as_of,
        ingested_at=as_of,
        source="fake",
    )


class _FakeAnchor:
    """内存锚点：模拟 `kline_daily` 里该 code 最近一根收盘。"""

    def __init__(self, closes: Mapping[str, str] | None = None) -> None:
        self._closes = {code: Decimal(close) for code, close in (closes or {}).items()}
        self.calls: list[tuple[tuple[str, ...], date]] = []

    async def last_closes(
        self, codes: Iterable[str], *, before: date
    ) -> Mapping[str, Decimal]:
        wanted = set(codes)
        self.calls.append((tuple(sorted(wanted)), before))
        return {code: close for code, close in self._closes.items() if code in wanted}


class _BrokenAnchor:
    async def last_closes(
        self, codes: Iterable[str], *, before: date
    ) -> Mapping[str, Decimal]:
        raise RuntimeError("锚点库连不上")


def _guard(
    anchor: _FakeAnchor | _BrokenAnchor | None = None, *, enabled: bool = True
) -> QuoteIdentityGuard:
    return QuoteIdentityGuard(
        policy=QuoteIdentityPolicy(enabled=enabled),
        anchor=anchor if anchor is not None else _FakeAnchor({"600459": "15.55"}),
    )


# ---------------------------------------------------------------- 单只校验


@pytest.mark.asyncio
async def test_identity_mismatch_rejects_and_skips_anchor_query() -> None:
    """请求 600459 返回 600601：身份先拒，连锚点都不用查。"""
    anchor = _FakeAnchor({"600459": "15.55"})
    guard = _guard(anchor)

    with pytest.raises(DataUnavailable) as caught:
        await guard.verify("600459", _quote(code="600601", prev_close="10.00"))

    assert caught.value.code == "quote.identity_mismatch"
    assert anchor.calls == []


@pytest.mark.asyncio
async def test_prev_close_far_from_anchor_rejects() -> None:
    """事故数字：prev_close=10.00（600601 昨收）vs 库内 15.55，偏离 35% > 20%。"""
    guard = _guard(_FakeAnchor({"600459": "15.55"}))

    with pytest.raises(DataUnavailable) as caught:
        await guard.verify("600459", _quote(prev_close="10.00"))

    assert caught.value.code == "quote.anchor_deviation"


@pytest.mark.asyncio
async def test_prev_close_close_to_anchor_passes() -> None:
    guard = _guard(_FakeAnchor({"600459": "15.69"}))
    await guard.verify("600459", _quote(prev_close="15.55"))


@pytest.mark.asyncio
async def test_anchor_missing_rejects_instead_of_trusting_quote() -> None:
    """库内没有日线（新上市 / 长期停牌 / 未回补）→ 拒绝，不放过。"""
    guard = _guard(_FakeAnchor({}))

    with pytest.raises(DataUnavailable) as caught:
        await guard.verify("600459", _quote())

    assert caught.value.code == "quote.anchor_missing"


@pytest.mark.asyncio
async def test_anchor_query_failure_fails_closed() -> None:
    """锚点库故障不能降级放行——这正是护栏要挡的「无法证明身份」。"""
    guard = _guard(_BrokenAnchor())

    with pytest.raises(DataUnavailable) as caught:
        await guard.verify("600459", _quote())

    assert caught.value.code == "quote.anchor_missing"


@pytest.mark.asyncio
async def test_missing_prev_close_rejects() -> None:
    guard = _guard(_FakeAnchor({"600459": "15.55"}))

    with pytest.raises(DataUnavailable) as caught:
        await guard.verify("600459", _quote(prev_close="0"))

    assert caught.value.code == "quote.no_prev_close"


@pytest.mark.asyncio
async def test_anchor_query_uses_quote_trade_date() -> None:
    """锚点取「行情所属交易日之前」最近一根日线，避免用当天未收盘的日线当昨收。"""
    anchor = _FakeAnchor({"600459": "15.55"})
    guard = _guard(anchor)

    await guard.verify("600459", _quote(prev_close="15.55"))

    assert anchor.calls == [(("600459",), DAY)]


# ---------------------------------------------------------------- 批量校验


@pytest.mark.asyncio
async def test_filter_batch_drops_extra_and_mismatched_codes() -> None:
    """批量结果只能包含请求里的代码，且键必须与行情代码一致。"""
    guard = _guard(_FakeAnchor({"600459": "15.55"}))

    kept = await guard.filter_batch(
        ["600459"],
        {
            "600601": _quote(code="600601", prev_close="10.00"),  # 请求 600459 拿到 600601
            "600459": _quote(prev_close="15.55"),  # 正常命中
            "000001": _quote(code="000001", prev_close="12.00"),  # 没请求过的多余项
        },
    )

    assert list(kept) == ["600459"]


@pytest.mark.asyncio
async def test_filter_batch_drops_entries_without_anchor() -> None:
    guard = _guard(_FakeAnchor({"600459": "15.55"}))

    kept = await guard.filter_batch(
        ["600459", "600601"],
        {
            "600459": _quote(prev_close="15.55"),
            "600601": _quote(code="600601", prev_close="10.00"),
        },
    )

    assert list(kept) == ["600459"]


@pytest.mark.asyncio
async def test_filter_batch_queries_anchor_once_per_trade_date() -> None:
    anchor = _FakeAnchor({"600459": "15.55", "600601": "10.05"})
    guard = _guard(anchor)

    await guard.filter_batch(
        ["600459", "600601"],
        {
            "600459": _quote(prev_close="15.55"),
            "600601": _quote(code="600601", prev_close="10.05"),
        },
    )

    assert anchor.calls == [(("600459", "600601"), DAY)]


# ---------------------------------------------------------------- 开关


@pytest.mark.asyncio
async def test_guard_disabled_is_noop() -> None:
    """应急开关：关掉后退回裸取价，但代码路径保持同一套。"""
    guard = _guard(_FakeAnchor({}), enabled=False)

    await guard.verify("600459", _quote(code="600601"))
    guard.verify_book("600459", "600601")
    kept = await guard.filter_batch(["600459"], {"600601": _quote(code="600601")})
    assert list(kept) == ["600601"]


@pytest.mark.asyncio
async def test_book_identity_mismatch_rejects() -> None:
    guard = _guard()

    with pytest.raises(DataUnavailable) as caught:
        guard.verify_book("600459", "600601")

    assert caught.value.code == "book.identity_mismatch"
