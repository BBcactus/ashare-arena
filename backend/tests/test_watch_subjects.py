"""指数 / 全市场涨跌家数作为 watch 目标的单测（不连库、不联网）。

覆盖：目标写法归一化（指数六键 / market / 个股）与按目标校验 metric、
指数与广度条件命中、广度 AND 语义、缺数据不判定、评估器定向去重与 payload
`subject_kind`/`metrics`、AddWatch 落库与拒绝空条件、事件渲染。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.agent.application.watch_evaluator import EvaluateWatches
from app.agent.application.watchlist import AddWatch, WatchBadRequest
from app.agent.domain.watch import (
    BREADTH_METRICS,
    INDEX_TARGETS,
    InvalidWatchCondition,
    WatchSubject,
    WatchTargetKind,
    WatchTrigger,
    evaluate_subject,
    evaluate_subjects,
    normalize_conditions,
    normalize_watch_target,
)
from app.shared.events.domain.render import render_event
from tests.identity_fixtures import agent_uuid
from tests.test_chat_watchlist import FakeAgentRepo
from tests.test_watch_evaluator import (
    NOW,
    FakeEventStore,
    FakeQuotes,
    FakeWatchRepo,
    _item,
)


def _cond(metric: str, op: str = ">=", value: object = "0") -> dict:
    return {"metric": metric, "op": op, "value": value}


def _index_subject(
    code: str = "sh",
    *,
    price: str | None = "3500",
    change_pct: str | None = "0.03",
    as_of=NOW,
) -> WatchSubject:
    return WatchSubject(
        code=code,
        name=INDEX_TARGETS[code],
        kind=WatchTargetKind.INDEX,
        as_of=as_of,
        price=Decimal(price) if price is not None else None,
        change_pct=Decimal(change_pct) if change_pct is not None else None,
    )


def _breadth_subject(**counts: int | None) -> WatchSubject:
    values = {
        "advancing_count": 3200,
        "declining_count": 1800,
        "limit_up_count": 60,
        "limit_down_count": 5,
        "broken_board_count": 12,
    }
    values.update(counts)
    return WatchSubject(
        code="market",
        name="全市场",
        kind=WatchTargetKind.BREADTH,
        as_of=NOW,
        counts={
            name: Decimal(value) if value is not None else None
            for name, value in values.items()
        },
    )


class FakeIndexes:
    def __init__(self, subjects: dict[str, WatchSubject] | None = None, error=None) -> None:
        self.subjects = dict(subjects or {})
        self.error = error
        self.calls: list[list[str]] = []

    async def get_index_snapshots(self, keys: list[str]) -> dict[str, WatchSubject]:
        self.calls.append(list(keys))
        if self.error is not None:
            raise self.error
        return {key: subject for key, subject in self.subjects.items() if key in keys}


class FakeBreadth:
    def __init__(self, subject: WatchSubject | None = None, error=None) -> None:
        self.subject = subject
        self.error = error
        self.calls = 0

    async def get_breadth(self) -> WatchSubject | None:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.subject


# ---------------------------------------------------------------- 目标归一化


@pytest.mark.parametrize("key", sorted(INDEX_TARGETS))
def test_normalize_watch_target_accepts_index_keys(key: str) -> None:
    assert normalize_watch_target(key.upper()) == (WatchTargetKind.INDEX, key)


@pytest.mark.parametrize("raw", ["market", "MARKET", "breadth", "  breadth  "])
def test_normalize_watch_target_accepts_breadth(raw: str) -> None:
    assert normalize_watch_target(raw) == (WatchTargetKind.BREADTH, "market")


@pytest.mark.parametrize(("raw", "code"), [("600000", "600000"), ("sh600000", "600000")])
def test_normalize_watch_target_keeps_stocks(raw: str, code: str) -> None:
    assert normalize_watch_target(raw) == (WatchTargetKind.STOCK, code)


def test_normalize_watch_target_rejects_unknown() -> None:
    with pytest.raises(InvalidWatchCondition):
        normalize_watch_target("not-a-code")


# ---------------------------------------------------------------- 条件词表


def test_index_conditions_accept_price_and_change_pct() -> None:
    assert normalize_conditions(
        [_cond("change_pct", ">=", 0.02), _cond("price", "<", 3400)],
        kind=WatchTargetKind.INDEX,
    ) == [
        {"metric": "change_pct", "op": ">=", "value": "0.02"},
        {"metric": "price", "op": "<", "value": "3400"},
    ]


def test_index_conditions_reject_limit_price_metrics() -> None:
    with pytest.raises(InvalidWatchCondition):
        normalize_conditions([_cond("limit_up")], kind=WatchTargetKind.INDEX)


def test_breadth_conditions_accept_count_metrics() -> None:
    normalized = normalize_conditions(
        [_cond("advancing_count", ">=", 3000), _cond("limit_up_count", ">", 50)],
        kind=WatchTargetKind.BREADTH,
    )
    assert normalized == [
        {"metric": "advancing_count", "op": ">=", "value": "3000"},
        {"metric": "limit_up_count", "op": ">", "value": "50"},
    ]


def test_breadth_conditions_reject_price_metrics() -> None:
    with pytest.raises(InvalidWatchCondition):
        normalize_conditions([_cond("price")], kind=WatchTargetKind.BREADTH)


@pytest.mark.parametrize("kind", [WatchTargetKind.INDEX, WatchTargetKind.BREADTH])
def test_non_stock_target_requires_conditions(kind: WatchTargetKind) -> None:
    with pytest.raises(InvalidWatchCondition):
        normalize_conditions([], kind=kind)
    with pytest.raises(InvalidWatchCondition):
        normalize_conditions(None, kind=kind)


def test_stock_conditions_still_allow_empty() -> None:
    assert normalize_conditions([]) == []


# ---------------------------------------------------------------- 命中判定


def test_index_change_pct_threshold_hits_as_custom() -> None:
    item = _item(
        code="sh",
        name="上证指数",
        conditions=normalize_conditions(
            [_cond("change_pct", ">=", 0.02)], kind=WatchTargetKind.INDEX
        ),
    )

    hit = evaluate_subject(item, _index_subject(change_pct="0.03"))

    assert hit is not None
    assert hit.kind is WatchTargetKind.INDEX
    assert hit.trigger is WatchTrigger.CUSTOM
    assert hit.price == Decimal(3500)
    assert hit.metrics["change_pct"] == Decimal("0.03")


def test_index_threshold_not_met() -> None:
    item = _item(
        code="sh",
        name="上证指数",
        conditions=normalize_conditions(
            [_cond("change_pct", ">=", 0.02)], kind=WatchTargetKind.INDEX
        ),
    )
    assert evaluate_subject(item, _index_subject(change_pct="0.01")) is None


def test_index_without_conditions_never_fires() -> None:
    """指数没有「客观涨跌停」，空条件不判定（否则每次评估都会命中）。"""
    item = _item(code="sh", name="上证指数")
    assert evaluate_subject(item, _index_subject()) is None


def test_index_without_price_is_not_evaluated() -> None:
    item = _item(
        code="sh",
        name="上证指数",
        conditions=[{"metric": "change_pct", "op": ">=", "value": "0.02"}],
    )
    assert evaluate_subject(item, _index_subject(price=None)) is None


def test_breadth_conditions_use_and_semantics() -> None:
    item = _item(
        code="market",
        name="全市场",
        conditions=normalize_conditions(
            [_cond("advancing_count", ">=", 3000), _cond("limit_up_count", ">=", 50)],
            kind=WatchTargetKind.BREADTH,
        ),
    )

    hit = evaluate_subject(item, _breadth_subject())

    assert hit is not None
    assert hit.kind is WatchTargetKind.BREADTH
    assert hit.trigger is WatchTrigger.CUSTOM
    assert hit.price is None
    assert hit.metrics["advancing_count"] == Decimal(3200)
    assert hit.metrics["broken_board_count"] == Decimal(12)


def test_breadth_one_condition_missing_blocks_hit() -> None:
    item = _item(
        code="market",
        name="全市场",
        conditions=normalize_conditions(
            [_cond("advancing_count", ">=", 3000), _cond("limit_up_count", ">=", 50)],
            kind=WatchTargetKind.BREADTH,
        ),
    )
    assert evaluate_subject(item, _breadth_subject(limit_up_count=None)) is None


def test_evaluate_subjects_maps_by_code() -> None:
    items = [
        _item(
            item_id=1,
            code="sh",
            name="上证指数",
            conditions=normalize_conditions(
                [_cond("change_pct", ">=", 0.02)], kind=WatchTargetKind.INDEX
            ),
        ),
        _item(
            item_id=2,
            code="cyb",
            name="创业板指",
            conditions=normalize_conditions(
                [_cond("change_pct", ">=", 0.02)], kind=WatchTargetKind.INDEX
            ),
        ),
    ]

    hits = evaluate_subjects(
        items,
        {"sh": _index_subject("sh", change_pct="0.03")},
        at=NOW,
    )

    assert [hit.watch_item_id for hit in hits] == [1]


# ---------------------------------------------------------------- 评估器接线


@pytest.mark.asyncio
async def test_evaluator_publishes_index_hit_with_subject_kind() -> None:
    item = _item(
        code="sh",
        name="上证指数",
        conditions=normalize_conditions(
            [_cond("change_pct", ">=", 0.02)], kind=WatchTargetKind.INDEX
        ),
    )
    repo, store = FakeWatchRepo([item]), FakeEventStore()
    indexes = FakeIndexes({"sh": _index_subject(change_pct="0.03")})

    result = await EvaluateWatches(
        repo, FakeQuotes(), store, indexes=indexes, breadth=FakeBreadth()
    ).execute(now=NOW)

    assert result.published == 1
    assert indexes.calls == [["sh"]]
    event = store.events[0]
    assert event.payload["subject_kind"] == "index"
    assert event.payload["target_agent_id"] == agent_uuid(1)
    assert event.payload["code"] == "sh"
    assert event.payload["name"] == "上证指数"
    assert event.payload["price"] == "3500"
    assert event.payload["metrics"] == {"price": "3500", "change_pct": "0.03"}
    assert event.dedupe_key == f"watch_hit:{agent_uuid(1)}:1:sh:2026-11-20:custom"


@pytest.mark.asyncio
async def test_evaluator_publishes_breadth_hit() -> None:
    item = _item(
        code="market",
        name="全市场",
        conditions=normalize_conditions(
            [_cond("advancing_count", ">=", 3000)], kind=WatchTargetKind.BREADTH
        ),
    )
    repo, store = FakeWatchRepo([item]), FakeEventStore()
    store.subscribe(agent_uuid(1))
    breadth = FakeBreadth(_breadth_subject())

    result = await EvaluateWatches(
        repo, FakeQuotes(), store, indexes=FakeIndexes(), breadth=breadth
    ).execute(now=NOW)

    assert result.published == 1
    payload = store.events[0].payload
    assert payload["subject_kind"] == "breadth"
    assert payload["price"] is None
    assert payload["metrics"]["advancing_count"] == "3200"
    assert store.wakes == [(1, agent_uuid(1))]


@pytest.mark.asyncio
async def test_evaluator_records_gaps_for_missing_subjects() -> None:
    index_item = _item(
        item_id=1,
        code="sh",
        name="上证指数",
        conditions=[{"metric": "change_pct", "op": ">=", "value": "0.02"}],
    )
    breadth_item = _item(
        item_id=2,
        code="market",
        name="全市场",
        conditions=[{"metric": "advancing_count", "op": ">=", "value": "3000"}],
    )
    repo = FakeWatchRepo([index_item, breadth_item])

    result = await EvaluateWatches(
        repo, FakeQuotes(), FakeEventStore(), indexes=FakeIndexes(), breadth=FakeBreadth()
    ).execute(now=NOW)

    assert result.published == 0
    assert "watch.index:sh:missing" in result.gaps
    assert "watch.breadth:missing" in result.gaps


@pytest.mark.asyncio
async def test_evaluator_marks_stale_subject_as_gap() -> None:
    item = _item(
        code="sh",
        name="上证指数",
        conditions=[{"metric": "change_pct", "op": ">=", "value": "0.02"}],
    )
    stale = _index_subject(as_of=NOW - timedelta(seconds=301))

    result = await EvaluateWatches(
        FakeWatchRepo([item]),
        FakeQuotes(),
        FakeEventStore(),
        indexes=FakeIndexes({"sh": stale}),
    ).execute(now=NOW)

    assert result.published == 0
    assert "watch.index:sh:stale" in result.gaps


# ---------------------------------------------------------------- AddWatch


@pytest.mark.asyncio
async def test_add_watch_persists_index_target() -> None:
    repo = FakeAgentRepo()

    fact = await AddWatch(repo).execute(
        agent_id=agent_uuid(1),
        code="SH",
        conditions=[_cond("change_pct", ">=", 0.02)],
        now=NOW,
    )

    assert fact["code"] == "sh"
    assert fact["target_kind"] == "index"
    assert fact["name"] == "上证指数"
    assert fact["add_price"] is None
    assert repo.watch[0].code == "sh"


@pytest.mark.asyncio
async def test_add_watch_persists_breadth_target() -> None:
    repo = FakeAgentRepo()

    fact = await AddWatch(repo).execute(
        agent_id=agent_uuid(1),
        code="market",
        conditions=[_cond("limit_up_count", ">=", 50)],
        now=NOW,
    )

    assert fact["target_kind"] == "breadth"
    assert fact["name"] == "全市场"
    assert repo.watch[0].code == "market"


@pytest.mark.asyncio
async def test_add_watch_rejects_breadth_without_conditions() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest) as excinfo:
        await AddWatch(repo).execute(agent_id=agent_uuid(1), code="market", now=NOW)
    assert excinfo.value.http_status == 400
    assert repo.watch == []


@pytest.mark.asyncio
async def test_add_watch_rejects_metric_outside_target_kind() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest):
        await AddWatch(repo).execute(
            agent_id=agent_uuid(1), code="sh", conditions=[_cond("limit_up", ">=", 1)], now=NOW
        )
    assert repo.watch == []


# ---------------------------------------------------------------- 渲染


def test_render_breadth_watch_hit_shows_counts_and_count_conditions() -> None:
    title, summary = render_event(
        "market.watch_hit",
        {
            "code": "market",
            "name": "全市场",
            "subject_kind": "breadth",
            "trigger": "custom",
            "conditions": [{"metric": "advancing_count", "op": ">=", "value": "3000"}],
            "price": None,
            "change_pct": None,
            "metrics": {
                "advancing_count": "3200",
                "declining_count": "1800",
                "limit_up_count": "60",
                "limit_down_count": "5",
                "broken_board_count": "12",
            },
        },
    )

    assert title == "全市场 观察池命中（自定义阈值，上涨家数≥3000 家）"
    assert summary == "上涨 3200 家，下跌 1800 家，涨停 60 家，跌停 5 家，炸板 12 家"


def test_render_index_watch_hit_omits_pseudo_code() -> None:
    title, summary = render_event(
        "market.watch_hit",
        {
            "code": "sh",
            "name": "上证指数",
            "subject_kind": "index",
            "trigger": "custom",
            "conditions": [{"metric": "change_pct", "op": ">=", "value": "0.02"}],
            "price": "3500",
            "change_pct": "0.03",
        },
    )

    assert title == "上证指数 观察池命中（自定义阈值，涨幅≥2.00%）"
    assert summary == "现价 3500.00 元，涨幅 3.00%"


def test_render_legacy_stock_watch_hit_unchanged() -> None:
    title, summary = render_event(
        "market.watch_hit",
        {
            "code": "600000",
            "name": "浦发银行",
            "trigger": "limit_up",
            "conditions": [],
            "price": "11.00",
            "change_pct": "0.10",
        },
    )

    assert title == "600000 浦发银行 观察池命中（涨停）"
    assert summary == "现价 11.00 元，涨幅 10.00%"


def test_index_targets_match_marketdata_labels() -> None:
    """指数短键/中文名与 marketdata 的 `INDEX_LABELS` 同口径（防两处漂移）。"""
    from app.marketdata.application.search import INDEX_LABELS

    assert INDEX_TARGETS == INDEX_LABELS


def test_breadth_metric_names_are_declared() -> None:
    """事件目录/渲染用的指标词表保持一致，避免新增 metric 漏掉标签。"""
    assert set(BREADTH_METRICS) == {
        "advancing_count",
        "declining_count",
        "limit_up_count",
        "limit_down_count",
        "broken_board_count",
    }
