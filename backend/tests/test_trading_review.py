"""片 A（owner 2026-12-05）：收盘交易复盘事件。

钉住四件事：
- `schedule.trading_review` 已登记（P2 / scheduler / 中文标签），且 SCHEDULE_TYPES 认它；
- 平台只投「当日有成交」的 active agent，按「类型 + agent + 上海日期」去重，非交易日不发；
- 成绩包原样进 payload（收益/回撤/成交/持仓/名次/基准），缺数据用 gap 不用 0；
- 全量与续用两条 prompt 路径都带复盘指令，静态 system 里不出现（续用轮靠动态段补）。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from app.agent.application.trading_review import (
    DispatchTradingReview,
    fill_rows,
    trading_review_dedupe_key,
)
from app.agent.listener.prompt import (
    TRADING_REVIEW_TITLE,
    build_prompt,
    build_resume_prompt,
    split_prompt,
)
from app.shared.events.domain.catalog import (
    SCHEDULE_TYPES,
    TRADING_REVIEW_EVENT_TYPE,
    label_of,
    origin_of,
    severity_of,
)
from tests.test_listener import _ctx

#: 2026-12-04 是周五；07:45 UTC = 15:45 北京时间，与 `trading-review` 任务同一时点。
REVIEW_AT = datetime(2026, 12, 4, 7, 45, tzinfo=UTC)


class _Roster:
    def __init__(self, ids: list) -> None:
        self._ids = ids

    async def list_active_agents(self) -> list[tuple]:
        return [(agent_id, f"agent-{index}") for index, agent_id in enumerate(self._ids)]


class _Review:
    def __init__(self, traded: list, rows: list[dict]) -> None:
        self.traded = traded
        self.rows = rows
        self.calls: list[tuple] = []

    async def agents_with_trades(self, day, agent_ids):
        self.calls.append(("agents_with_trades", day, list(agent_ids)))
        return self.traded

    async def review_for_agents(self, agent_ids, day):
        self.calls.append(("review_for_agents", day, list(agent_ids)))
        return self.rows


class _Publisher:
    def __init__(self, *, created: bool = True) -> None:
        self.events = []
        self.created = created

    async def execute(self, event, *, now=None):
        self.events.append(event)
        return SimpleNamespace(created=self.created)


class _Store:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1


def _row(agent_id) -> dict:
    return {
        "agent_id": str(agent_id),
        "trade_date": "2026-12-04",
        "performance": {"return_pct": 0.0123, "equity_close": "123456.78"},
        "drawdown": {"pct": -0.021, "account_name": "主账户"},
        "benchmark": {"name": "沪深300", "change_pct": 0.0045},
        "excess_pct": 0.0078,
        "trades": [{"code": "600000", "side": "sell", "qty": 100}],
        "positions": [],
        "ranks": [{"contest_name": "周赛", "rank": 3, "total_entries": 12}],
        "gaps": [],
    }


async def test_dispatch_targets_only_agents_with_trades() -> None:
    first, second = uuid4(), uuid4()
    review = _Review([first], [_row(first)])
    publisher = _Publisher()
    store = _Store()

    sent = await DispatchTradingReview(
        _Roster([first, second]), review, store, publisher
    ).execute(now=REVIEW_AT)

    assert sent == 1
    assert store.commits == 1
    assert review.calls[0][0] == "agents_with_trades"
    assert review.calls[0][1].isoformat() == "2026-12-04"
    assert set(review.calls[0][2]) == {first, second}
    # 复盘只查当日有成交的那一个，不把无交易的 agent 拉进来。
    assert review.calls[1][2] == [first]
    event = publisher.events[0]
    assert event.type == TRADING_REVIEW_EVENT_TYPE
    assert event.origin == "scheduler"
    assert event.severity == severity_of(TRADING_REVIEW_EVENT_TYPE)
    assert event.subject_id == str(first)
    assert event.payload["target_agent_id"] == str(first)
    assert event.payload["performance"]["return_pct"] == 0.0123
    assert event.payload["benchmark"]["name"] == "沪深300"
    assert event.dedupe_key == trading_review_dedupe_key(first, REVIEW_AT)


async def test_dispatch_skips_non_trading_day() -> None:
    agent_id = uuid4()
    review = _Review([agent_id], [_row(agent_id)])
    publisher = _Publisher()

    sent = await DispatchTradingReview(
        _Roster([agent_id]), review, _Store(), publisher
    ).execute(now=datetime(2026, 12, 5, 7, 45, tzinfo=UTC))  # 周六

    assert sent == 0
    assert review.calls == []
    assert publisher.events == []


async def test_dispatch_no_trades_no_event() -> None:
    agent_id = uuid4()
    review = _Review([], [])
    publisher = _Publisher()

    sent = await DispatchTradingReview(
        _Roster([agent_id]), review, _Store(), publisher
    ).execute(now=REVIEW_AT)

    assert sent == 0
    assert publisher.events == []


async def test_dispatch_same_day_rerun_uses_the_same_dedupe_key() -> None:
    agent_id = uuid4()
    publisher = _Publisher()
    job = DispatchTradingReview(
        _Roster([agent_id]), _Review([agent_id], [_row(agent_id)]), _Store(), publisher
    )

    await job.execute(now=REVIEW_AT)
    await job.execute(now=REVIEW_AT.replace(hour=8))

    assert publisher.events[0].dedupe_key == publisher.events[1].dedupe_key
    assert publisher.events[0].dedupe_key == f"schedule.trading_review:{agent_id}:20261204"


async def test_dispatch_counts_only_newly_created_events() -> None:
    agent_id = uuid4()

    sent = await DispatchTradingReview(
        _Roster([agent_id]),
        _Review([agent_id], [_row(agent_id)]),
        _Store(),
        _Publisher(created=False),
    ).execute(now=REVIEW_AT)

    assert sent == 0


def test_catalog_registers_trading_review() -> None:
    assert TRADING_REVIEW_EVENT_TYPE in SCHEDULE_TYPES
    assert severity_of(TRADING_REVIEW_EVENT_TYPE) == 2
    assert origin_of(TRADING_REVIEW_EVENT_TYPE) == "scheduler"
    label = label_of(TRADING_REVIEW_EVENT_TYPE)
    assert label is not None
    assert label.name == "交易复盘"


def test_fill_rows_realized_pnl_uses_fee_inclusive_cost() -> None:
    account_id = uuid4()
    trades = [
        SimpleNamespace(
            account_id=account_id,
            code="600000",
            side="buy",
            price=Decimal("10.00"),
            qty=100,
            amount=Decimal("1000.00"),
            fee=Decimal("5.00"),
            traded_at=datetime(2026, 12, 4, 1, 35, tzinfo=UTC),
        ),
        SimpleNamespace(
            account_id=account_id,
            code="600000",
            side="sell",
            price=Decimal("9.00"),
            qty=100,
            amount=Decimal("900.00"),
            fee=Decimal("5.00"),
            traded_at=datetime(2026, 12, 4, 6, 20, tzinfo=UTC),
        ),
        # 前一日成交不进当日明细，但必须计入成本。
        SimpleNamespace(
            account_id=account_id,
            code="000001",
            side="buy",
            price=Decimal("10.00"),
            qty=10,
            amount=Decimal("100.00"),
            fee=Decimal("5.00"),
            traded_at=datetime(2026, 12, 3, 1, 35, tzinfo=UTC),
        ),
    ]

    rows = fill_rows(trades, date(2026, 12, 4), {"600000": "浦发银行"})

    assert [row["side"] for row in rows] == ["buy", "sell"]
    sell = rows[1]
    # 成本 = 1000 + 5 费用 = 1005；卖出净额 900 - 5 = 895 → 实现 -110。
    assert sell["realized_pnl"] == "-110.00"
    assert sell["realized_pct"] == float(Decimal(-110) / Decimal(1005))
    assert sell["name"] == "浦发银行"
    assert rows[0]["realized_pnl"] is None
    assert rows[0]["traded_at"].startswith("2026-12-04T09:35")


def test_review_prompt_carries_objective_results_and_instructions() -> None:
    payload = _row(uuid4())
    ctx = _ctx(
        event_type=TRADING_REVIEW_EVENT_TYPE,
        origin="schedule:trading_review",
        event_payload=payload,
    )

    for prompt in (build_prompt(ctx), build_resume_prompt(ctx)):
        assert TRADING_REVIEW_TITLE in prompt
        assert "+1.23%" in prompt
        assert "沪深300" in prompt
        assert "超额" in prompt
        assert "回撤" in prompt
        assert "逐笔成交" in prompt
        assert "600000" in prompt
        assert "纯运气" in prompt
        assert "`rule_add`" in prompt
        assert "`wake_done`" in prompt
        # 不准把整段 payload 按 dict repr 再贴一遍。
        assert "事件内容：`" not in prompt

    # 普通唤醒不带复盘段，也不带成绩包。
    assert TRADING_REVIEW_TITLE not in build_prompt(_ctx())
    # 动态段：静态 system 里不出现，续用轮靠 resume 补。
    assert TRADING_REVIEW_TITLE not in split_prompt(ctx).static


def test_review_prompt_shows_gaps_instead_of_zero() -> None:
    payload = _row(uuid4())
    payload["performance"]["return_pct"] = None
    payload["gaps"] = ["当日尚未生成日终权益快照（equity-close 15:40 之后才有）"]
    ctx = _ctx(
        event_type=TRADING_REVIEW_EVENT_TYPE,
        origin="schedule:trading_review",
        event_payload=payload,
    )

    prompt = build_prompt(ctx)

    assert "收益：—" in prompt
    assert "缺口" in prompt
    assert "当日尚未生成日终权益快照" in prompt
