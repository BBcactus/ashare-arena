"""watch 自定义条件单测（不连库、不联网）。

覆盖：conditions 归一化与非法入参（400）、自定义阈值 AND 语义、自定义覆盖客观涨跌停、
`WatchTrigger.CUSTOM` 投事件、`expires_at` 跳过、`on_trigger=once` 命中即自过期、
`AddWatch` 三参数落库与校验。仓储/行情源都是内存 fake（复用 `test_watch_evaluator` 的）。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.agent.application.watch_evaluator import EvaluateWatches
from app.agent.application.watchlist import AddWatch, WatchAlreadyExpired, WatchBadRequest
from app.agent.domain.models import WatchOnTrigger
from app.agent.domain.watch import (
    InvalidWatchCondition,
    WatchTrigger,
    evaluate_watch,
    normalize_conditions,
)
from app.shared.kernel.time import to_beijing_iso
from tests.identity_fixtures import agent_uuid
from tests.test_chat_watchlist import FakeAgentRepo
from tests.test_watch_evaluator import (
    NOW,
    FakeEventStore,
    FakeQuotes,
    FakeWatchRepo,
    _item,
    _quote,
)


def _cond(metric: str = "change_pct", op: str = ">=", value: object = "0.05") -> dict:
    return {"metric": metric, "op": op, "value": value}


# ---------------------------------------------------------------- 条件归一化


def test_normalize_conditions_keeps_decimal_precision() -> None:
    normalized = normalize_conditions([_cond("change_pct", ">=", 0.05), _cond("price", ">", 11)])
    assert normalized == [
        {"metric": "change_pct", "op": ">=", "value": "0.05"},
        {"metric": "price", "op": ">", "value": "11"},
    ]


def test_normalize_conditions_empty_means_objective_only() -> None:
    assert normalize_conditions(None) == []
    assert normalize_conditions([]) == []


@pytest.mark.parametrize(
    "raw",
    [
        [_cond(metric="volume")],  # 未支持的 metric
        [_cond(op="==")],  # 未支持的 op
        [_cond(value="abc")],  # 非数字
        [_cond(value=None)],
        [_cond(value=True)],  # bool 不算数字
        ["not-a-dict"],  # 不是对象
        "not-a-list",  # 不是数组
        [{"metric": "price"}],  # 缺 op
    ],
)
def test_normalize_conditions_rejects_invalid(raw) -> None:
    with pytest.raises(InvalidWatchCondition):
        normalize_conditions(raw)


# ---------------------------------------------------------------- 命中判定


def test_change_pct_threshold_hits_as_custom() -> None:
    item = _item(conditions=normalize_conditions([_cond("change_pct", ">=", "0.05")]))
    hit = evaluate_watch(item, _quote(price="10.50", change_pct="0.05"))

    assert hit is not None
    assert hit.trigger is WatchTrigger.CUSTOM


def test_below_threshold_is_not_a_hit() -> None:
    item = _item(conditions=normalize_conditions([_cond("change_pct", ">=", "0.05")]))
    assert evaluate_watch(item, _quote(price="10.20", change_pct="0.02")) is None


def test_multiple_conditions_are_and() -> None:
    conditions = normalize_conditions(
        [_cond("change_pct", ">=", "0.05"), _cond("price", "<=", "10.50")]
    )
    item = _item(conditions=conditions)

    hit = evaluate_watch(item, _quote(price="10.50", change_pct="0.05"))
    assert hit is not None and hit.trigger is WatchTrigger.CUSTOM
    # 第二条不满足（价格超过 10.50）→ 不命中
    assert evaluate_watch(item, _quote(price="10.60", change_pct="0.05")) is None


def test_custom_conditions_override_limit_facts() -> None:
    """自定义条件覆盖客观判定：涨停了但条件不满足，也不报 limit_up。"""
    item = _item(conditions=normalize_conditions([_cond("price", "<", "9.00")]))
    assert evaluate_watch(item, _quote(price="11.00", limit_up="11.00")) is None


def test_missing_metric_never_satisfies_condition() -> None:
    item = _item(conditions=normalize_conditions([_cond("limit_down", "<=", "9.00")]))
    quote = _quote(price="10.00", limit_up=None, limit_down=None)
    assert evaluate_watch(item, quote) is None


def test_expired_watch_is_not_evaluated() -> None:
    item = _item(expires_at=NOW - timedelta(minutes=1))
    assert evaluate_watch(item, _quote(price="11.00")) is None


def test_future_expiry_still_evaluates() -> None:
    item = _item(expires_at=NOW + timedelta(hours=1))
    hit = evaluate_watch(item, _quote(price="11.00"))
    assert hit is not None and hit.trigger is WatchTrigger.LIMIT_UP


# ---------------------------------------------------------------- 评估用例


async def test_custom_hit_publishes_custom_trigger() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    item = _item(conditions=normalize_conditions([_cond("change_pct", ">=", "0.05")]))
    case = EvaluateWatches(
        FakeWatchRepo([item]), FakeQuotes({"600000": _quote(price="10.50", change_pct="0.05")}), store
    )

    result = await case.execute(now=NOW)

    assert (result.evaluated, result.hits, result.published) == (1, 1, 1)
    assert store.events[0].payload["trigger"] == "custom"
    assert store.events[0].payload["conditions"] == [
        {"metric": "change_pct", "op": ">=", "value": "0.05"}
    ]
    # watch_item_id 进 dedupe：同一 agent 同一代码的不同阈值不能互相压掉
    assert store.events[0].dedupe_key == f"watch_hit:{agent_uuid(1)}:1:600000:2026-11-20:custom"


async def test_custom_hit_is_deduped_per_day() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    item = _item(conditions=normalize_conditions([_cond("change_pct", ">=", "0.05")]))
    case = EvaluateWatches(
        FakeWatchRepo([item]), FakeQuotes({"600000": _quote(price="10.50", change_pct="0.05")}), store
    )

    first = await case.execute(now=NOW)
    second = await case.execute(now=NOW + timedelta(seconds=30))

    assert (first.published, second.published) == (1, 0)
    assert len(store.events) == 1


async def test_once_marks_watch_fired_and_stops_evaluating() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    repo = FakeWatchRepo(
        [
            _item(
                on_trigger=WatchOnTrigger.ONCE,
                conditions=normalize_conditions([_cond("change_pct", ">=", "0.05")]),
            )
        ]
    )
    case = EvaluateWatches(
        repo, FakeQuotes({"600000": _quote(price="10.50", change_pct="0.05")}), store
    )

    await case.execute(now=NOW)

    assert repo.fired == [(1, NOW)]
    # 模拟仓储落库：expires_at 被置成本次评估时刻 → 下一轮直接跳过
    repo.items = [replace(repo.items[0], expires_at=NOW)]
    again = await case.execute(now=NOW + timedelta(seconds=30))
    assert (again.expired, again.evaluated, again.hits) == (1, 0, 0)


async def test_every_trigger_does_not_self_expire() -> None:
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    repo = FakeWatchRepo([_item()])
    case = EvaluateWatches(repo, FakeQuotes({"600000": _quote()}), store)

    await case.execute(now=NOW)

    assert repo.fired == []


async def test_expired_items_are_skipped_before_quote_fetch() -> None:
    quotes = FakeQuotes({"600000": _quote()})
    repo = FakeWatchRepo([_item(expires_at=NOW - timedelta(minutes=5))])
    store = FakeEventStore()

    result = await EvaluateWatches(repo, quotes, store).execute(now=NOW)

    assert (result.expired, result.evaluated, result.hits) == (1, 0, 0)
    assert quotes.calls == []


async def test_condition_created_through_add_watch_is_evaluated() -> None:
    """落库形状（value 是字符串）经评估器仍按 Decimal 正确比较——存储与判定口径对齐。"""
    repo = FakeAgentRepo()
    await AddWatch(repo).execute(
        agent_id=agent_uuid(1), code="600000", conditions=[_cond("change_pct", ">=", 0.05)]
    )
    store = FakeEventStore()
    store.subscribe(agent_uuid(1))
    items = [
        _item(agent_id=agent_uuid(1), code="600000", conditions=list(repo.watch[0].conditions))
    ]

    result = await EvaluateWatches(
        FakeWatchRepo(items),
        FakeQuotes({"600000": _quote(price="10.50", change_pct="0.05")}),
        store,
    ).execute(now=NOW)

    assert result.published == 1
    assert store.events[0].payload["trigger"] == "custom"


# ---------------------------------------------------------------- 建 watch


async def test_add_watch_persists_conditions_and_trigger() -> None:
    repo = FakeAgentRepo()
    fact = await AddWatch(repo).execute(
        agent_id=agent_uuid(1),
        code="600000",
        conditions=[_cond("change_pct", ">=", 0.05)],
        on_trigger="once",
        expires_at="2026-11-30T15:00:00+08:00",
        now=NOW,
    )

    assert fact["conditions"] == [{"metric": "change_pct", "op": ">=", "value": "0.05"}]
    assert fact["on_trigger"] == "once"
    assert fact["expires_at"] == to_beijing_iso(datetime(2026, 11, 30, 7, 0, tzinfo=UTC))
    stored = repo.watch[0]
    assert stored.on_trigger is WatchOnTrigger.ONCE
    assert stored.expires_at == datetime(2026, 11, 30, 7, 0, tzinfo=UTC)


async def test_add_watch_defaults_to_thirty_days() -> None:
    """到期时间必填是前端契约：后端不传就默认 30 天，历史调用方不用改。"""
    repo = FakeAgentRepo()
    fact = await AddWatch(repo).execute(agent_id=agent_uuid(1), code="600000", now=NOW)

    assert (fact["conditions"], fact["on_trigger"]) == ([], "every")
    expected = datetime(2026, 12, 20, 2, 0, tzinfo=UTC)  # NOW + 30d，按北京口径回读
    assert fact["expires_at"] == to_beijing_iso(expected)
    assert repo.watch[0].expires_at == expected


async def test_add_watch_rejects_expiry_in_the_past_with_422() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchAlreadyExpired) as excinfo:
        await AddWatch(repo).execute(
            agent_id=agent_uuid(1), code="600000", expires_at="2026-11-19T15:00:00+08:00", now=NOW
        )
    assert excinfo.value.http_status == 422
    assert repo.watch == []


async def test_add_watch_rejects_invalid_condition_with_400() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest) as excinfo:
        await AddWatch(repo).execute(
            agent_id=agent_uuid(1), code="600000", conditions=[_cond(metric="turnover")]
        )
    assert excinfo.value.http_status == 400
    assert repo.watch == []


async def test_add_watch_rejects_invalid_on_trigger() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest):
        await AddWatch(repo).execute(agent_id=agent_uuid(1), code="600000", on_trigger="daily")


async def test_add_watch_rejects_invalid_expires_at() -> None:
    repo = FakeAgentRepo()
    with pytest.raises(WatchBadRequest):
        await AddWatch(repo).execute(agent_id=agent_uuid(1), code="600000", expires_at="明天下午")


async def test_add_watch_accepts_naive_expires_at_as_shanghai_wall_time() -> None:
    repo = FakeAgentRepo()
    fact = await AddWatch(repo).execute(
        agent_id=agent_uuid(1), code="600000", expires_at="2026-11-30T15:00:00", now=NOW
    )
    # 不带时区按上海墙上时间解析，落库前统一 UTC（15:00+08:00 == 07:00Z）
    assert fact["expires_at"] == to_beijing_iso(datetime(2026, 11, 30, 7, 0, tzinfo=UTC))


def test_custom_trigger_value_is_stable() -> None:
    assert WatchTrigger.CUSTOM.value == "custom"
    assert Decimal("0.05") == Decimal(normalize_conditions([_cond()])[0]["value"])
