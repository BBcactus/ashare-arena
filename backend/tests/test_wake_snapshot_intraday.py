"""唤醒行情流的时间口径（owner 2026-11-30 13:34 报的 bug）：盘中必须是当日实时。

现象：实盘唤醒 prompt 里指数段写着「指数（11-27 收盘）」——上一交易日收盘——而三池
是当日 13:26 拍的快照。根因是唤醒快照只读库（`index_kline` 的当天那根 15:05 后才落库），
而 REST 层（item 321）早就叠了实时报价。

这里锁死三件事：

1. **交易时段**：指数段走 `ListIndexes`（批量 + 10s 缓存 + 两档会话判定）的实时报价，
   标注 `（实时 13:34）`，值和时点都是当日的；
2. **收盘后**：不叠实时，标注当日收盘 `（11-30 收盘）`；
3. **实时不可用**：回落上一收盘，但必须写明「实时不可用，回落到 11-27 收盘」，
   不能静默把旧收盘冒充当日。

真库用例（`@pytest.mark.env_data`）用真实 `SqlWakeSnapshotRepository` 读库：
构造「库里只有上一交易日日线、但 `now` 处于下一交易日盘中」，断言最终 prompt 文本
里是当日实时值而不是上一交易日收盘。不写库、不打上游。
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

from app.agent.listener.prompt import WakeContext, _quote_snapshot_lines
from app.analysis.application.wake_snapshot import GetWakeQuoteSnapshot
from app.analysis.domain.wake_snapshot import IndexQuote, WakeSnapshot, expected_trade_date
from app.analysis.infrastructure.wake_snapshot_repository import SqlWakeSnapshotRepository
from app.marketdata.application.get_indexes import ListIndexes
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import IndexQuote as SourceQuote
from app.marketdata.domain.trading_days import next_trading_day
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import CN_TZ

MONDAY = datetime(2026, 11, 30, 13, 34, 5, tzinfo=CN_TZ)  # 周一盘中
FRIDAY_DAY = date(2026, 11, 27)
FRIDAY_CLOSE = datetime(2026, 11, 27, 15, 0, tzinfo=CN_TZ)


# -- 夹具 -------------------------------------------------------------------


def _ctx(**overrides: Any) -> WakeContext:
    base: dict[str, Any] = {
        "agent_id": 3,
        "agent_name": "grunt",
        "session_id": "wake:9001",
        "origin": "rule:limit_up",
        "access": "held",
        "event_type": "market.limit_up_pool",
        "event_payload": {"agent_id": 3},
        "now_text": "2026-11-30 13:34 (Asia/Shanghai)",
        "allowed_playbooks": ["dragon_head"],
    }
    base.update(overrides)
    return WakeContext(**base)


def _snapshot() -> WakeSnapshot:
    """库里只有上一交易日（周五）收盘的指数行——盘中/收盘前的真实形态。"""
    return WakeSnapshot(
        as_of=MONDAY,
        trade_date=date(2026, 11, 30),
        indexes=(
            IndexQuote("sh", "上证指数", Decimal("3606.49"), Decimal("0.0373"), FRIDAY_DAY, True),
            IndexQuote("sz", "深证成指", Decimal("10814.02"), Decimal("0.0724"), FRIDAY_DAY, True),
        ),
    )


class _FakePort:
    def __init__(self, snapshot: WakeSnapshot) -> None:
        self._snapshot = snapshot

    async def load(self, *, agent_id: Any, now: datetime) -> WakeSnapshot:
        return self._snapshot


class _FakeLive:
    """`ListIndexes.execute` 的假实现：给 fact，或抛。"""

    def __init__(self, fact: dict[str, Any] | None = None, error: Exception | None = None):
        self._fact = fact
        self._error = error
        self.calls: list[tuple[str, datetime | None]] = []

    async def __call__(self, group: str, *, now: datetime | None = None) -> ToolResult:
        self.calls.append((group, now))
        if self._error is not None:
            raise self._error
        return ToolResult(fact=self._fact)


def _live_fact(*, observed: datetime = MONDAY) -> dict[str, Any]:
    items = [
        {
            "key": "sh",
            "name": "上证指数",
            "price": "3610.20",
            "change_pct": "0.0358",
            "trade_date": "2026-11-30",
            "as_of": observed.isoformat(),
            "source": "live",
            "final": False,
            "live_missing": "",
        },
        {
            "key": "sz",
            "name": "深证成指",
            "price": "10820.11",
            "change_pct": "0.0729",
            "trade_date": "2026-11-30",
            "as_of": observed.isoformat(),
            "source": "live",
            "final": False,
            "live_missing": "",
        },
    ]
    return {
        "group": "cn",
        "session": {"label": "盘中", "is_trading_day": True, "holiday": ""},
        "groups": [{"group": "cn", "items": items}],
    }


def _line(payload: dict[str, Any]) -> str:
    lines = _quote_snapshot_lines(_ctx(quote_snapshot=payload))
    return next(line for line in lines if line.startswith("- 指数"))


# -- 单元：三种口径 ---------------------------------------------------------


@pytest.mark.asyncio
async def test_trading_session_renders_live_quote_with_clock():
    """盘中：叠实时、标 `（实时 13:34）`，读数不是周五收盘。"""
    live = _FakeLive(_live_fact())
    result = await GetWakeQuoteSnapshot(
        _FakePort(_snapshot()), live_indexes=live
    ).execute(agent_id=uuid.uuid4(), now=MONDAY)

    assert result.fact is not None
    indexes = result.fact["indexes"]
    assert [item["source"] for item in indexes] == ["live", "live"]
    assert [item["as_of"] for item in indexes] == ["2026-11-30", "2026-11-30"]
    assert indexes[0]["observed_at"] == MONDAY.isoformat()
    line = _line(result.fact)
    assert line.startswith("- 指数（实时 13:34）：")
    assert "上证指数 3610.20 +3.58%" in line
    assert "3606.49" not in line
    assert "收盘" not in line
    assert live.calls == [("cn", MONDAY)]


@pytest.mark.asyncio
async def test_after_close_renders_same_day_close():
    """收盘后（15:05 采集落库）：不叠实时，标当日收盘。"""
    closed = replace(
        _snapshot(),
        indexes=tuple(
            IndexQuote(i.key, i.name, i.price, i.change_pct, date(2026, 11, 30), False)
            for i in _snapshot().indexes
        ),
    )
    live = _FakeLive(
        {
            "group": "cn",
            "groups": [
                {
                    "group": "cn",
                    "items": [
                        {
                            "key": "sh",
                            "name": "上证指数",
                            "price": "3606.49",
                            "change_pct": "0.0373",
                            "trade_date": "2026-11-30",
                            "as_of": "2026-11-30T15:00:00+08:00",
                            "source": "db",
                            "final": True,
                            "live_missing": "",
                        }
                    ],
                }
            ],
        }
    )
    result = await GetWakeQuoteSnapshot(
        _FakePort(closed), live_indexes=live
    ).execute(agent_id=uuid.uuid4(), now=datetime(2026, 11, 30, 16, 0, tzinfo=CN_TZ))

    assert [item["source"] for item in result.fact["indexes"]] == ["db", "db"]
    line = _line(result.fact)
    assert line.startswith("- 指数（11-30 收盘）：")
    assert "实时" not in line


@pytest.mark.asyncio
async def test_live_failure_falls_back_and_says_so():
    """实时源挂了：回落上一收盘，但 prompt 必须写明回落原因与日期。"""
    result = await GetWakeQuoteSnapshot(
        _FakePort(_snapshot()), live_indexes=_FakeLive(error=RuntimeError("upstream 502"))
    ).execute(agent_id=uuid.uuid4(), now=MONDAY)

    payload = result.fact
    assert payload is not None
    assert all(item["source"] == "db" for item in payload["indexes"])
    assert "RuntimeError" in payload["indexes"][0]["fallback_reason"]
    assert any("实时源不可用" in gap and "11-27 收盘" in gap for gap in payload["gaps"])
    line = _line(payload)
    assert line.startswith("- 指数（实时不可用，回落到 11-27 收盘）：")
    assert "3606.49" in line


@pytest.mark.asyncio
async def test_partial_live_marks_each_index():
    """一只叠上实时、一只没叠：整组不标，逐条标清楚，不能整段含糊。"""
    fact = _live_fact()
    sh = fact["groups"][0]["items"][0]
    sz = dict(sh)
    sz.update(
        {
            "key": "sz",
            "name": "深证成指",
            "price": "10814.02",
            "change_pct": "0.0724",
            "source": "db",
            "live_missing": "报价时点早于日线",
        }
    )
    fact["groups"][0]["items"] = [sh, sz]
    result = await GetWakeQuoteSnapshot(
        _FakePort(_snapshot()), live_indexes=_FakeLive(fact)
    ).execute(agent_id=uuid.uuid4(), now=MONDAY)

    line = _line(result.fact)
    assert line.startswith("- 指数：")
    assert "上证指数 3610.20 +3.58%（实时 13:34）" in line
    assert "深证成指 10814.02 +7.24%（实时不可用，11-27 收盘）" in line


@pytest.mark.asyncio
async def test_without_live_provider_keeps_previous_day_close():
    """没装配行情容器（裁剪部署 / 单测）：退化为纯库读，仍然标清是收盘。"""
    result = await GetWakeQuoteSnapshot(_FakePort(_snapshot())).execute(
        agent_id=uuid.uuid4(), now=MONDAY
    )
    assert all(item["source"] == "db" for item in result.fact["indexes"])
    assert _line(result.fact).startswith("- 指数（11-27 收盘）：")


# -- 集成：真实 ListIndexes → 快照 → prompt 渲染 ------------------------------


def _bar(trade_date: date, close: str) -> dict[str, Any]:
    return {
        "code": "sh",
        "trade_date": trade_date,
        "open": Decimal(close),
        "high": Decimal(close),
        "low": Decimal(close),
        "close": Decimal(close),
        "change_pct": None,
        "ingested_at": FRIDAY_CLOSE,
    }


class _DbLikeRepo:
    """库里只有周五那根已 final 的日线（14 个国内指数都有）。"""

    def __init__(self) -> None:
        self.cn = {
            defn.key: [_bar(FRIDAY_DAY, "3606.49")] for defn in index_catalog.index_defs()
        }

    async def latest_index_bars(self, codes):
        return {key: rows for key, rows in self.cn.items() if key in codes}

    async def latest_overseas(self):
        return []


def _scope(repo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


def _source_quote(key: str, *, as_of: datetime = MONDAY) -> SourceQuote:
    return SourceQuote(
        secid=next(d.secid for d in index_catalog.index_defs() if d.key == key),
        code=key,
        name="上证指数",
        price=Decimal("3610.20"),
        change_pct=Decimal("0.0358"),
        prev_close=Decimal("3606.49"),
        high=Decimal(3620),
        low=Decimal(3600),
        amount=Decimal(1000000),
        as_of=as_of,
        ingested_at=as_of,
    )


class _LiveQuotes:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def __call__(self, secids):
        self.calls.append(list(secids))
        return {q.secid: q for q in (_source_quote("sh"),) if q.secid in secids}


@pytest.mark.asyncio
async def test_real_list_indexes_feeds_prompt_with_monday_live_value():
    """链路级：真实 `ListIndexes` 叠实时 → 快照 → prompt 文本是周一实时值。"""
    live = _LiveQuotes()
    list_indexes = ListIndexes(_scope(_DbLikeRepo()), live=live)
    result = await GetWakeQuoteSnapshot(
        _FakePort(_snapshot()), live_indexes=list_indexes.execute
    ).execute(agent_id=uuid.uuid4(), now=MONDAY)

    sh = next(item for item in result.fact["indexes"] if item["key"] == "sh")
    assert sh["source"] == "live"
    assert Decimal(str(sh["price"])) == Decimal("3610.20")
    assert sh["observed_at"].startswith("2026-11-30T13:34")
    assert len(live.calls) == 1  # 批量一次，不是逐指数打上游
    assert "1.000001" in live.calls[0]

    line = _line(result.fact)
    assert "上证指数 3610.20 +3.58%（实时 13:34）" in line
    assert "深证成指 10814.02 +7.24%（实时不可用，11-27 收盘）" in line


# -- 真库：库里只有上一交易日日线，但 now 处于下一交易日盘中 -------------------


@pytest.mark.env_data
@pytest.mark.asyncio(loop_scope="session")
async def test_db_has_only_previous_day_bar_but_prompt_uses_live_value():
    """真实仓储读到的是上一交易日收盘；`now` 落在下一交易日盘中时 prompt 必须是实时值。

    不写库、不打上游：`now` 由库里最新的日线推出来（`next_trading_day`），实时报价用
    fake。库不可用 / 没有指数日线时 skip（与 `api_client` 同口径）。
    """
    from app.shared.infra.db import session_scope

    try:
        async with session_scope() as session:
            latest = await session.scalar(text("select max(trade_date) from index_kline"))
    except Exception as exc:  # noqa: BLE001 - 连不上库只表示本机跑不了真库用例
        pytest.skip(f"唤醒快照真库用例需要 Postgres + alembic head：{exc}")
    if latest is None:
        pytest.skip("index_kline 还没有日线，真库用例无从构造")

    day = next_trading_day(latest)
    moment = datetime(day.year, day.month, day.day, 13, 34, tzinfo=CN_TZ)
    if expected_trade_date(moment) != day:  # 日历表缺将来交易日时退化，跳过不误报
        pytest.skip(f"交易日历未覆盖 {day}，无法构造盘中场景")

    async with session_scope() as session:
        snapshot = await SqlWakeSnapshotRepository(session).load(
            agent_id=uuid.uuid4(), now=moment
        )
    assert snapshot.indexes, "库里应有指数日线"
    stale = [item for item in snapshot.indexes if item.as_of and item.as_of < day]
    assert stale, "库里最新日线应早于下一交易日（当天那根 15:05 后才落库）"
    assert all(item.stale for item in stale)

    live = _FakeLive(
        {
            "group": "cn",
            "groups": [
                {
                    "group": "cn",
                    "items": [
                        {
                            "key": item.key,
                            "name": item.name,
                            "price": item.price,
                            "change_pct": item.change_pct,
                            "trade_date": day.isoformat(),
                            "as_of": moment.isoformat(),
                            "source": "live",
                            "final": False,
                            "live_missing": "",
                        }
                        for item in stale
                    ],
                }
            ],
        }
    )
    result = await GetWakeQuoteSnapshot(
        _FakePort(snapshot), live_indexes=live
    ).execute(agent_id=uuid.uuid4(), now=moment)

    payload = result.fact
    prompt_live = {
        item["key"] for item in payload["indexes"] if item["source"] == "live"
    }
    assert prompt_live == {item.key for item in stale}
    line = _line(payload)
    assert f"（实时 {moment:%H:%M}）" in line
    assert f"（{latest:%m-%d} 收盘）" not in line
