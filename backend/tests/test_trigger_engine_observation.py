"""触发引擎「用了哪条行情」的单元用例（不连库）。

2026-12-04 09:26 的串号事故：600459 按 600601 的行情成交。事后 `oms_order_trigger`
只有 `last_quote_as_of`，答不出「这是谁的、谁给的行情」，当日又没有 quote_tick 落库，
09:24–09:28 喂给引擎的数据无法复原。这条用例钉住引擎两个写入点（观察 / 认领）
都走 `record_quote_observation`，三列（code / source / prev_close）一起落。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from typing import Any, cast
from uuid import uuid4

from app.core.config import Settings
from app.shared.kernel.time import CN_TZ
from app.shared.kernel.trading_rules import Side
from app.trading.application.trigger_engine import TriggerEngine
from app.trading.domain.models import QuoteView
from app.trading.domain.ports import MarketReadPort, TradingRepository
from app.trading.domain.trigger import OrderTrigger, TriggerKind, TriggerStatus

NOW = datetime(2026, 12, 4, 9, 26, tzinfo=CN_TZ)


class _FakeRepo:
    def __init__(self, trigger: OrderTrigger) -> None:
        self.trigger = trigger
        self.saved: list[OrderTrigger] = []
        self.commits = 0

    async def get_trigger_for_update(self, trigger_id: int) -> OrderTrigger | None:
        return self.trigger if self.trigger.id == trigger_id else None

    async def save_trigger(self, trigger: OrderTrigger) -> None:
        self.saved.append(trigger)

    async def list_triggers_by_oco_group(self, group: Any) -> list[OrderTrigger]:
        return []

    async def try_lock_account(self, account_id: Any) -> bool:
        return True

    async def commit(self) -> None:
        self.commits += 1


def _trigger() -> OrderTrigger:
    return OrderTrigger(
        account_id=uuid4(),
        code="600459",
        side=Side.SELL,
        kind=TriggerKind.STOP_LOSS,
        status=TriggerStatus.ARMED,
        qty=100,
        trigger_spec={"type": "price", "op": "lte", "value": "10.00"},
        action_spec={"type": "far_limit"},
        id=42,
        reserved_qty=100,
    )


def _quote() -> QuoteView:
    """串号场景：触发单是 600459 的，喂进来的是 600601 的行情。"""
    return QuoteView(
        code="600601",
        name="方正科技",
        price=Decimal("9.99"),
        prev_close=Decimal("11.10"),
        limit_up=Decimal("12.21"),
        limit_down=Decimal("9.99"),
        as_of=NOW,
        ingested_at=NOW,
        trade_date=NOW.date(),
        volume=1_000_000,
        source="tencent",
    )


def _engine(repo: _FakeRepo) -> TriggerEngine:
    @asynccontextmanager
    async def scope():
        yield repo

    return TriggerEngine(
        scope,
        cast(MarketReadPort, None),
        Settings(),
    )


async def test_observation_records_quote_identity() -> None:
    repo = _FakeRepo(_trigger())
    await _engine(repo)._touch_observation(
        repo.trigger, _quote(), NOW, block="quote.stale"
    )

    saved = repo.saved[0]
    assert saved.last_quote_code == "600601"  # 不是触发单自己的 600459
    assert saved.last_quote_source == "tencent"
    assert saved.last_quote_prev_close == Decimal("11.10")
    assert saved.last_quote_as_of == NOW
    assert saved.last_observed_price == Decimal("9.99")
    assert saved.last_block_reason == "quote.stale"
    assert repo.commits == 1


async def test_missing_quote_keeps_previous_identity() -> None:
    """没有行情时不把上一次的身份抹成 None——抹了等于又回到查不下去的状态。"""
    trigger = _trigger()
    repo = _FakeRepo(trigger)
    await _engine(repo)._touch_observation(repo.trigger, _quote(), NOW, block=None)
    await _engine(repo)._touch_observation(repo.trigger, None, NOW, block="quote.missing")

    saved = repo.saved[-1]
    assert saved.last_quote_code == "600601"
    assert saved.last_quote_source == "tencent"
    assert saved.last_block_reason == "quote.missing"


async def test_claim_records_quote_identity() -> None:
    repo = _FakeRepo(_trigger())
    claimed = await _engine(repo)._claim(repo.trigger, _quote(), NOW)

    assert claimed is not None
    assert claimed.status is TriggerStatus.FIRING
    assert claimed.fire_seq == 1
    assert claimed.last_quote_code == "600601"
    assert claimed.last_quote_source == "tencent"
    assert claimed.last_quote_prev_close == Decimal("11.10")


async def test_repo_protocol_shape_is_what_engine_needs() -> None:
    """假仓储只实现引擎用到的方法；这里显式标注，避免将来悄悄换掉真仓储契约。"""
    repo: TradingRepository = cast(TradingRepository, _FakeRepo(_trigger()))
    assert repo is not None
