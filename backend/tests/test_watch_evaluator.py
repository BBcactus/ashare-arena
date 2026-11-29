"""watch 评估器单测（不连库）。

覆盖：涨跌停命中 / 未命中 / 无 watch / 非交易时段 / 缺行情 / 过期行情 /
定向唤醒只投 owner / 同日去重 / 用户自选不评估。
连库语义（watch_item 唯一约束、事件表 dedupe）由迁移冒烟覆盖。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest

from app.agent.application.watch_evaluator import EvaluateWatches, WatchEvaluationResult
from app.agent.domain.models import WatchItem, WatchOnTrigger, WatchSource
from app.agent.domain.watch import WatchQuote, WatchTrigger, evaluate_watch
from app.shared.events.domain.models import EventRecord, NewEvent, WakePolicyRecord
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import agent_uuid

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


DEFAULT_AGENT_ID = agent_uuid(1)


def _item(
    *,
    item_id: int = 1,
    agent_id: UUID = DEFAULT_AGENT_ID,
    code: str = "600000",
    name: str = "浦发银行",
    source: WatchSource = WatchSource.AGENT,
    conditions: list[dict] | None = None,
    on_trigger: WatchOnTrigger = WatchOnTrigger.EVERY,
    expires_at: datetime | None = None,
) -> WatchItem:
    return WatchItem(
        id=item_id,
        agent_id=agent_id,
        code=code,
        name=name,
        source=source,
        note="",
        created_at=NOW,
        conditions=list(conditions or []),
        on_trigger=on_trigger,
        expires_at=expires_at,
    )


def _quote(
    *,
    code: str = "600000",
    price: str = "11.00",
    limit_up: str | None = "11.00",
    limit_down: str | None = "9.00",
    change_pct: str = "0.10",
    as_of: datetime = NOW,
) -> WatchQuote:
    return WatchQuote(
        code=code,
        name="浦发银行",
        price=Decimal(price),
        change_pct=Decimal(change_pct),
        limit_up=Decimal(limit_up) if limit_up is not None else None,
        limit_down=Decimal(limit_down) if limit_down is not None else None,
        as_of=as_of,
    )


class FakeWatchRepo:
    def __init__(self, items: list[WatchItem] | None = None) -> None:
        self.items = list(items or [])
        #: 记录「命中即自过期」的调用（watch_item_id, at）
        self.fired: list[tuple[int, datetime]] = []

    async def list_all_watch_items(
        self, *, source: WatchSource | str | None = None, limit: int | None = None
    ) -> list[WatchItem]:
        rows = self.items
        if source is not None:
            rows = [item for item in rows if item.source == WatchSource(str(source))]
        return list(rows[:limit] if limit is not None else rows)

    async def mark_watch_fired(self, watch_item_id: int, at: datetime) -> None:
        self.fired.append((watch_item_id, at))


class FakeQuotes:
    def __init__(self, quotes: dict[str, WatchQuote] | None = None, error=None) -> None:
        self.quotes = dict(quotes or {})
        self.error = error
        self.calls: list[list[str]] = []

    async def get_quotes(self, codes: list[str]) -> dict[str, WatchQuote]:
        self.calls.append(list(codes))
        if self.error is not None:
            raise self.error
        return {code: quote for code, quote in self.quotes.items() if code in codes}


class FakeEventStore:
    """事件端口最小实现：记录事件与唤醒，去重按 dedupe_key。"""

    def __init__(self) -> None:
        self.events: list[EventRecord] = []
        self.by_dedupe: dict[str, EventRecord] = {}
        self.policies: list[WakePolicyRecord] = []
        self.wakes: list[tuple[int, UUID]] = []
        self._next = 1

    def subscribe(self, agent_id: UUID, on: Sequence[str] = ("market.*",)) -> None:
        self.policies.append(
            WakePolicyRecord(
                agent_id=agent_id,
                subscribe_on=list(on),
                subscribe_where={},
                priority=2,
                budget={"max_wakes_per_day": 100},
            )
        )

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        key = event.dedupe_key or f"{event.type}:{self._next}"
        existing = self.by_dedupe.get(key)
        if existing is not None:
            return existing, False
        record = EventRecord(
            id=self._next,
            type=event.type,
            severity=event.severity if event.severity is not None else 0,
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=dict(event.payload),
            dedupe_key=key,
            origin=event.origin or "rule",
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self._next += 1
        self.events.append(record)
        self.by_dedupe[key] = record
        return record, True

    async def list_policies(
        self, *, agent_ids: Sequence[UUID] | None = None
    ) -> list[WakePolicyRecord]:
        if agent_ids is None:
            return list(self.policies)
        return [policy for policy in self.policies if policy.agent_id in agent_ids]

    async def has_pending_wake(self, agent_id: UUID, event_type: str) -> bool:
        return False

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: UUID,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.wakes.append((event_id, agent_id))
        return True

    async def count_wakes_since(self, agent_id: UUID, since: datetime) -> int:
        return sum(1 for _, woke in self.wakes if woke == agent_id)
    async def sum_tokens_since(self, agent_id: UUID, since: datetime) -> int:
        # 测试里没有运行记录（= 0 token），token 预算不生效；要测超预算的用例自带假实现
        return 0


    async def commit(self) -> None:
        return None


# ---------------------------------------------------------------- 领域规则


def test_limit_up_hit() -> None:
    hit = evaluate_watch(_item(), _quote(price="11.00", limit_up="11.00"))
    assert hit is not None
    assert hit.trigger is WatchTrigger.LIMIT_UP
    assert hit.agent_id == agent_uuid(1)
    assert hit.price == Decimal("11.00")


def test_limit_down_hit() -> None:
    hit = evaluate_watch(
        _item(), _quote(price="9.00", limit_up="11.00", limit_down="9.00")
    )
    assert hit is not None
    assert hit.trigger is WatchTrigger.LIMIT_DOWN


def test_no_hit_between_limits() -> None:
    assert evaluate_watch(_item(), _quote(price="10.00")) is None


def test_no_hit_without_limit_prices() -> None:
    assert evaluate_watch(_item(), _quote(price="10.00", limit_up=None, limit_down=None)) is None


def test_missing_quote_or_zero_price_is_not_a_hit() -> None:
    assert evaluate_watch(_item(), None) is None
    assert evaluate_watch(_item(), _quote(price="0")) is None


# ---------------------------------------------------------------- 用例


async def test_hit_publishes_targeted_event_and_wakes_owner() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    case = EvaluateWatches(
        FakeWatchRepo([_item()]), FakeQuotes({"600000": _quote()}), store
    )

    result = await case.execute(now=NOW)

    assert isinstance(result, WatchEvaluationResult)
    assert result.ran is True
    assert (result.evaluated, result.hits, result.published) == (1, 1, 1)
    assert store.events[0].type == "market.watch_hit"
    assert store.events[0].payload["target_agent_id"] == agent_uuid(1)
    assert store.events[0].payload["trigger"] == "limit_up"
    # 事件要能自解释「凭什么算异动」：空条件 + 触发时刻
    assert store.events[0].payload["conditions"] == []
    assert store.events[0].payload["triggered_at"] == "2026-11-20T10:00:00+08:00"
    assert store.wakes == [(1, agent_uuid(1))]


async def test_two_agents_get_their_own_targeted_events() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    store.subscribe(agent_uuid(2))
    items = [_item(item_id=1, agent_id=agent_uuid(1)), _item(item_id=2, agent_id=agent_uuid(2))]
    case = EvaluateWatches(FakeWatchRepo(items), FakeQuotes({"600000": _quote()}), store)

    result = await case.execute(now=NOW)

    assert result.published == 2
    assert [(event.payload["target_agent_id"]) for event in store.events] == [agent_uuid(1), agent_uuid(2)]
    assert store.wakes == [(1, agent_uuid(1)), (2, agent_uuid(2))]


async def test_same_day_second_run_does_not_rewake() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    case = EvaluateWatches(
        FakeWatchRepo([_item()]), FakeQuotes({"600000": _quote()}), store
    )

    first = await case.execute(now=NOW)
    second = await case.execute(now=NOW + timedelta(seconds=30))

    assert first.published == 1
    assert second.published == 0
    assert len(store.events) == 1
    assert store.wakes == [(1, agent_uuid(1))]


async def test_no_watch_does_not_call_market() -> None:
    quotes = FakeQuotes()
    result = await EvaluateWatches(FakeWatchRepo(), quotes, FakeEventStore()).execute(
        now=NOW
    )
    assert result.ran is True
    assert (result.evaluated, result.hits, result.published) == (0, 0, 0)
    assert quotes.calls == []


async def test_non_trading_hours_skips_unless_forced() -> None:
    night = datetime(2026, 11, 20, 20, 0, 0, tzinfo=CN_TZ)
    case = EvaluateWatches(
        FakeWatchRepo([_item()]),
        # 手工补跑时行情必须仍是「当前」的，否则按 stale 记 gap
        FakeQuotes({"600000": _quote(as_of=night)}),
        FakeEventStore(),
    )

    skipped = await case.execute(now=night)
    forced = await case.execute(now=night, force=True)

    assert skipped.ran is False
    assert skipped.skipped
    assert forced.ran is True
    assert forced.hits == 1


async def test_user_source_watch_is_evaluated_too() -> None:
    """用户自选也是提醒：用户建了阈值就得收到事件（否则前端表单等于摆设）。"""
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    case = EvaluateWatches(
        FakeWatchRepo([_item(source=WatchSource.USER)]),
        FakeQuotes({"600000": _quote()}),
        store,
    )

    result = await case.execute(now=NOW)

    assert result.evaluated == 1
    assert result.published == 1
    assert store.events[0].payload["target_agent_id"] == agent_uuid(1)


async def test_missing_quote_records_gap() -> None:
    result = await EvaluateWatches(
        FakeWatchRepo([_item()]), FakeQuotes(), FakeEventStore()
    ).execute(now=NOW)

    assert result.hits == 0
    assert "watch.quote:600000:missing" in result.gaps


async def test_quote_source_unavailable_records_gap() -> None:
    result = await EvaluateWatches(
        FakeWatchRepo([_item()]),
        FakeQuotes(error=DataUnavailable("行情源不可用")),
        FakeEventStore(),
    ).execute(now=NOW)

    assert result.hits == 0
    assert "watch.quote:data_unavailable" in result.gaps


async def test_stale_quote_is_skipped() -> None:
    stale = _quote(as_of=NOW - timedelta(minutes=10))
    result = await EvaluateWatches(
        FakeWatchRepo([_item()]), FakeQuotes({"600000": stale}), FakeEventStore()
    ).execute(now=NOW)

    assert result.hits == 0
    assert "watch.quote:600000:stale" in result.gaps


async def test_quote_port_is_batched() -> None:
    quotes = FakeQuotes()
    quotes.error = DataUnavailable("boom")
    items = [_item(item_id=i, code=f"{i:06d}") for i in range(1, 56)]
    case = EvaluateWatches(
        FakeWatchRepo(items),
        quotes,
        FakeEventStore(),
    )
    await case.execute(now=NOW)
    # 55 只 → 50 + 5 两批
    assert [len(call) for call in quotes.calls] == [50, 5]


async def test_registered_event_type() -> None:
    from app.shared.events.domain.catalog import is_registered, severity_of

    assert is_registered("market.watch_hit")
    assert severity_of("market.watch_hit") == 1


@pytest.mark.parametrize("trigger", [WatchTrigger.LIMIT_UP, WatchTrigger.LIMIT_DOWN])
def test_trigger_values_are_stable(trigger: WatchTrigger) -> None:
    assert trigger.value in {"limit_up", "limit_down"}
