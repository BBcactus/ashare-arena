from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent.listener.market_bulletin import (
    BATCH_CONTEXT_MAX_CHARS,
    BATCH_RAW_MAX_CHARS,
    batch_lines,
)
from app.marketdata.application.market_feed import publish_market_slot
from app.marketdata.domain import index_catalog
from app.marketdata.domain.trading_days import is_trading_day
from app.marketdata.infrastructure.tencent import INDEX_SYMBOLS, TencentAdapter
from app.shared.events.domain.market_feed import MARKET_FEED, slot_due
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.events.infrastructure.batch_delivery import aggregate
from app.shared.kernel.result import ok
from app.shared.kernel.time import CN_TZ


def test_minute_closes_and_session_alignment():
    day = datetime(2026, 11, 27, tzinfo=CN_TZ)
    all_minutes = [day + timedelta(minutes=i) for i in range(24 * 60)]
    slots = [m.strftime("%H:%M") for m in all_minutes if slot_due(m, 1)]
    assert len(slots) == 250
    assert slots[:1] + slots[9:11] + slots[129:131] + slots[-1:] == [
        "09:16", "09:25", "09:31", "11:30", "13:01", "15:00",
    ]
    assert len([m for m in all_minutes if slot_due(m, 15)]) == 17


@pytest.mark.parametrize(("members", "result"), [
    (["noop", "noop"], "noop"), (["acted", "noop"], "acted"),
    (["blocked", "blocked"], "blocked"), (["noop", "blocked"], "partial"),
    (["acted", "blocked"], "partial"), (["partial", "noop"], "partial"),
])
def test_batch_outcomes(members, result):
    assert aggregate(members) == result


async def test_one_shared_read_with_projected_modules_and_no_out_of_session_reads(monkeypatch):
    moment = datetime(2026, 11, 27, 10, 15, tzinfo=CN_TZ)
    calendar = SimpleNamespace(is_trading_day=lambda d, today: is_trading_day(d))
    index_snapshot = ok({"groups": [{"group": "cn", "label": "国内", "items": [
        {"key": "sh", "name": "上证", "price": 3600.0, "change_pct": 0.01,
         "as_of": moment.isoformat(), "source": "live", "final": False}]}]}, as_of=moment)
    market = SimpleNamespace(calendar=SimpleNamespace(get_calendar=AsyncMock(return_value=calendar)),
        list_indexes=SimpleNamespace(execute=AsyncMock(return_value=index_snapshot)),
        get_market_breadth=SimpleNamespace(execute=AsyncMock(return_value=ok(
            {"limit_up_count": 420, "limit_down_count": None, "broken_board_count": 31, "advancing_count": 3000},
            as_of=moment))),
        get_overseas=SimpleNamespace(execute=AsyncMock(side_effect=TimeoutError())))
    def subscribed(agent, modules):
        return WakePolicyRecord(agent, [MARKET_FEED], {}, 2, {"market_feed": {"modules": modules}})
    store = SimpleNamespace(list_policies=AsyncMock(return_value=[
        subscribed(1, ["indexes", "pools", "breadth"]), subscribed(2, ["indexes", "overseas"]),
        WakePolicyRecord(3, ["market.*"], {}, 2, {}), subscribed(4, ["news"]),
    ]))
    publish = AsyncMock(return_value=SimpleNamespace(created=True))
    monkeypatch.setattr("app.marketdata.application.market_feed.PublishEvent.execute", publish)
    assert await publish_market_slot(market, store, moment) == 2
    items = [call.args[0] for call in publish.await_args_list]
    assert [item.payload["target_agent_id"] for item in items] == [1, 2]
    assert set(items[0].payload["modules"]) == {"indexes", "pools", "breadth"}
    assert items[0].payload["modules"]["pools"]["limit_up_count"] == 420
    assert items[1].payload["modules"]["overseas"]["gap"]
    assert market.list_indexes.execute.await_count == market.get_market_breadth.execute.await_count == 1
    for closed in (moment.replace(hour=23), moment.replace(hour=12), moment + timedelta(days=1)):
        assert await publish_market_slot(market, store, closed) == 0
    assert publish.await_count == 2 and store.list_policies.await_count == 1


async def test_indexes_use_exchange_qualified_symbols_and_source_clock():
    adapter = object.__new__(TencentAdapter)
    fields = [""] * 40
    fields[1:5] = ["上证指数", "000001", "3606.49", "3476.47"]
    fields[30], fields[32] = "20261127101500", "3.73"
    adapter._fetch_text = AsyncMock(return_value='v_sh000001="' + "~".join(fields) + '";')
    rows = await adapter.index_quotes()
    assert rows[0]["key"] == "sh" and rows[0]["change_pct"] == pytest.approx(0.0373)
    assert rows[0]["as_of"] == "2026-11-27T10:15:00+08:00"
    adapter._fetch_text.assert_awaited_once_with(",".join(INDEX_SYMBOLS.values()), what="指数快照")


async def test_indexes_module_reads_the_same_live_snapshot_as_market_indexes(monkeypatch):
    """feed 的 indexes 与 `/market/indexes` 同源：本地日线 + 东财盘中实时，不再走腾讯。"""
    moment = datetime(2026, 11, 30, 10, 15, tzinfo=CN_TZ)
    labels = index_catalog.snapshot_labels("index_kline")
    items = [
        {"key": key, "name": name, "price": 3500.0 if key == "sh" else None,
         "change_pct": 0.01 if key == "sh" else None, "as_of": moment.isoformat(),
         "source": "live" if key == "sh" else None, "final": False}
        for key, name in labels.items()
    ]
    snapshot = ok(
        {"groups": [{"group": "cn", "label": "国内", "items": items}]}, as_of=moment
    )
    market = SimpleNamespace(
        calendar=SimpleNamespace(get_calendar=AsyncMock(return_value=SimpleNamespace(
            is_trading_day=lambda d, today: True))),
        list_indexes=SimpleNamespace(execute=AsyncMock(return_value=snapshot)),
    )
    store = SimpleNamespace(list_policies=AsyncMock(return_value=[
        WakePolicyRecord(1, [MARKET_FEED], {}, 2, {"market_feed": {"modules": ["indexes"]}}),
    ]))
    publish = AsyncMock(return_value=SimpleNamespace(created=True))
    monkeypatch.setattr("app.marketdata.application.market_feed.PublishEvent.execute", publish)

    assert await publish_market_slot(market, store, moment) == 1

    module = publish.await_args.args[0].payload["modules"]["indexes"]
    assert module["source"] == "本地日线 + 东财盘中实时"
    assert [item["key"] for item in module["items"]] == ["sh"]
    assert module["items"][0]["source"] == "live"
    assert module["gap"] == "指数报价覆盖 1/6"


def test_render_backlog_keeps_ids_and_range_and_each_news():
    def tick(eid, value):
        return {"event_id": eid, "type": MARKET_FEED, "as_of": "10:15",
                "data": {"modules": {"pools": {"limit_up_count": value, "as_of": "10:15"}}}}
    payload = {"receipt_run_id": 900, "events": [tick(1, 401), tick(2, 420),
        {"event_id": 3, "type": "market.news_flash", "as_of": "10:14", "data": {"title": "标题"}}]}
    text = "\n".join(batch_lines(payload))
    assert all(word in text for word in ["#1", "#2", "#3", "标题", "401–420", "涨停 420", "run_id=900"])
    assert "指数快照" not in text


def test_batch_lines_render_each_member_type_and_key_info():
    payload = {
        "receipt_run_id": 901,
        "events": [
            {"event_id": 11, "type": "market.limit_up", "as_of": "2026-12-16T10:01:00+08:00",
             "data": {"code": "600000", "name": "浦发银行", "price": 10.5, "change_pct": 0.1}},
            {"event_id": 12, "type": "risk.take_profit", "as_of": "2026-12-16T10:02:00+08:00",
             "data": {"code": "600000", "return_pct": 0.12, "price": 10.5}},
            {"event_id": 13, "type": "market.news_flash", "as_of": "2026-12-16T10:03:00+08:00",
             "data": {"source": "cls", "title": "央行公开市场净投放 2000 亿"}},
            {"event_id": 14, "type": "market.minute", "as_of": "2026-12-16T10:04:00+08:00",
             "data": {"modules": {"indexes": {"items": [{"name": "上证指数", "price": 3600}]}}}},
        ],
    }
    text = "\n".join(batch_lines(payload))
    for word in (
        "本批 4 条", "run_id=901", "#11", "#12", "#13", "#14",
        "market.limit_up", "risk.take_profit", "market.news_flash", "market.minute",
        "浦发银行", "止盈提醒", "央行公开市场净投放 2000 亿", "上证指数",
    ):
        assert word in text


def test_batch_lines_marks_truncated_payload_with_detail_entry():
    """单条正文超上限时必须自称「已截断」并给出按 ID 取详情的入口。

    只看半截 JSON 的模型不知道自己漏了字段；当这条事件自己就超预算、批次里没有别的
    成员能提示它时，这句说明是唯一线索。
    """
    payload = {
        "receipt_run_id": 903,
        "events": [
            {"event_id": 21, "type": "market.limit_up",
             "as_of": "2026-12-16T10:05:00+08:00",
             "data": {"code": "600000", "blob": "x" * 5000}},
        ],
    }
    text = "\n".join(batch_lines(payload))
    assert "已截断" in text
    assert "event_list(event_ids=[21])" in text
    assert "#21" in text
    assert "x" * BATCH_RAW_MAX_CHARS not in text
    assert len(text) < BATCH_CONTEXT_MAX_CHARS


def test_batch_lines_context_budget_lists_remaining_ids_explicitly():
    events = [
        {"event_id": 100 + index, "type": "market.limit_up",
         "as_of": f"2026-12-16T10:{index:02d}:00+08:00",
         "data": {"code": f"600{index:03d}", "name": "名称" * 30, "payload": "x" * 300}}
        for index in range(40)
    ]
    lines = batch_lines({"receipt_run_id": 902, "events": events})
    text = "\n".join(lines)
    assert "上下文预算内未展开剩余" in text
    assert "event_list(event_ids=[...], limit=100)" in text
    assert "按下面的编号取完整 payload" in text
    assert len(text) <= BATCH_CONTEXT_MAX_CHARS + 2000
    # 没展开的成员也必须保留 event_id，不能静默吞掉
    for event in events:
        assert f"#{event['event_id']}" in text
