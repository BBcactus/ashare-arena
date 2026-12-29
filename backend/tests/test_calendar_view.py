"""日历视图（`GET /calendar`）：交易日口径 + 按天分桶 + 归属 404。

三层各管一段：
- `day_flags`：纯函数，未来日期不依赖日线（2027+ 标 estimated）；
- `GetCalendar`：桶的边界在**北京日界**（UTC 16:30 属于次日），盈亏恒 null 且 gap 显式；
- 路由：别人的 agent → 404（不暴露存在性），需要真库，无库自动 skip。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime

import pytest

from app.agent.application.calendar import (
    CALENDAR_ESTIMATED_GAP,
    HOLIDAY_NAME_GAP,
    PNL_HISTORY_GAP,
    GetCalendar,
)
from app.agent.domain.calendar import CalendarEntry, CalendarEntryKind, DayStats
from app.marketdata.domain.trading_days import day_flags, is_estimated, is_trading_day
from app.shared.kernel.errors import InvalidArgument

module_loop = pytest.mark.asyncio(loop_scope="session")


def _entry(kind: CalendarEntryKind, entry_id: str, at: datetime, agent_id: int = 1) -> CalendarEntry:
    return CalendarEntry(
        kind=kind,
        entry_id=entry_id,
        agent_id=agent_id,
        agent_name=f"agent-{agent_id}",
        title=f"title-{entry_id}",
        at=at,
        status=None,
        source="test",
    )


class _FakeCalendar:
    def __init__(self, entries: list[CalendarEntry], stats: dict | None = None) -> None:
        self.entries = entries
        self.stats = stats or {}
        self.calls: list[tuple[list[int], datetime, datetime]] = []

    async def collect_entries(self, *, agent_ids, start, end):
        self.calls.append((agent_ids, start, end))
        return list(self.entries)

    async def collect_stats(self, *, agent_ids, start, end):
        return dict(self.stats)


# --------------------------------------------------------------- 交易日纯函数


def test_day_flags_marks_weekend_and_holiday():
    flags = {day: trading for day, trading, _ in day_flags(date(2026, 11, 20), date(2026, 11, 23))}
    assert flags[date(2026, 11, 20)] is True  # 周五
    assert flags[date(2026, 11, 21)] is False  # 周六
    assert flags[date(2026, 11, 23)] is True  # 下周一


def test_day_flags_marks_estimated_beyond_authoritative_table():
    """2027 起休市表只是预估：必须在响应里说清楚，不能当成确定事实。"""
    assert is_estimated(date(2026, 12, 31)) is False
    assert is_estimated(date(2027, 1, 4)) is True
    flags = day_flags(date(2027, 1, 4), date(2027, 1, 5))
    assert all(estimated for _, _, estimated in flags)
    assert is_trading_day(date(2027, 1, 4)) in (True, False)  # 不抛异常即可


def test_day_flags_empty_when_reversed():
    assert day_flags(date(2026, 11, 24), date(2026, 11, 23)) == []


# --------------------------------------------------------------- 用例聚合


@module_loop
async def test_buckets_by_beijing_date_and_reports_pnl_gap():
    # UTC 2026-11-23 16:30 == 北京 11-24 00:30，必须落到 11-24
    late = datetime(2026, 11, 23, 16, 30, tzinfo=UTC)
    entries = [
        _entry(CalendarEntryKind.NOTE, "note:1", datetime(2026, 11, 23, 10, 0, tzinfo=UTC)),
        _entry(CalendarEntryKind.PLAN, "plan:a", late),
    ]
    repo = _FakeCalendar(entries)
    result = await GetCalendar(repo).execute([1, 2], start=date(2026, 11, 23), end=date(2026, 11, 24))

    days = result.fact["days"]
    assert [day["date"] for day in days] == ["2026-11-23", "2026-11-24"]
    assert days[0]["entries"][0]["id"] == "note:1"
    assert days[1]["entries"][0]["id"] == "plan:a"
    assert days[0]["is_trading_day"] is True
    # 缺数据不当 0：pnl 恒 null，且两个来源缺口都显式列出
    assert all(day["pnl"] is None for day in days)
    assert PNL_HISTORY_GAP in result.fact["gaps"]
    assert HOLIDAY_NAME_GAP in result.fact["gaps"]
    assert result.gap  # 顶层 gap 有人话说明，不静默
    # 区间是半开：右端取次日北京零点
    agent_ids, start, end = repo.calls[0]
    assert agent_ids == [1, 2]
    assert start.isoformat().startswith("2026-11-23T00:00:00")
    assert end.isoformat().startswith("2026-11-25T00:00:00")


@module_loop
async def test_future_range_flags_estimated_gap():
    result = await GetCalendar(_FakeCalendar([])).execute(
        [], start=date(2027, 2, 1), end=date(2027, 2, 3)
    )
    assert all(day["estimated"] for day in result.fact["days"])
    assert CALENDAR_ESTIMATED_GAP in result.fact["gaps"]


@module_loop
async def test_rejects_inverted_and_oversized_range():
    with pytest.raises(InvalidArgument):
        await GetCalendar(_FakeCalendar([])).execute(
            [1], start=date(2026, 11, 24), end=date(2026, 11, 23)
        )
    with pytest.raises(InvalidArgument):
        await GetCalendar(_FakeCalendar([])).execute(
            [1], start=date(2026, 1, 1), end=date(2026, 12, 31)
        )


@module_loop
async def test_no_agents_still_returns_trading_calendar():
    """用户一个 agent 都没有时，日历本身仍然有意义（交易日/休市），不该 404。"""
    repo = _FakeCalendar([])
    result = await GetCalendar(repo).execute([], start=date(2026, 11, 23), end=date(2026, 11, 23))
    assert repo.calls[0][0] == []
    assert len(result.fact["days"]) == 1
    assert result.fact["days"][0]["entries"] == []


# --------------------------------------------------------------- 路由：归属检查
#
# 这里不落库：写一份 user/agent 到开发库再删是更贵的债（agent 还会连带 wake_policy、
# 事件、principal）。归属判定是路由**分支**逻辑，用替身钉住分支就够；真实 404 手测验过
# （见 PROGRESS.md 的验收记录），接口层由 test_load 的路由清单兜住。


class _FakeSession:
    """`session_scope()` 的替身：仓储构造函数只把它存成属性，不会碰它。"""


@asynccontextmanager
async def _fake_scope():
    yield _FakeSession()


class _FakeUser:
    class user:
        id = 7


@module_loop
async def test_route_checks_ownership_when_agent_id_given(monkeypatch):
    """传了 agent_id 就先钉归属：不是我的 → NotFound，绝不进聚合。"""
    from app.agent.api import calendar_routes as routes
    from app.shared.kernel.errors import NotFound

    calls: list[int] = []

    class _GetMyAgent:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, owner_user_id: int, agent_id: int, *, include_deleted=True):
            calls.append(agent_id)
            raise NotFound("agent 不存在", code="agent.not_owned")

    monkeypatch.setattr(routes, "GetMyAgent", _GetMyAgent)
    monkeypatch.setattr(routes, "session_scope", _fake_scope)

    with pytest.raises(NotFound):
        await routes.calendar(
            user=_FakeUser(),
            from_=date(2026, 11, 1),
            to=date(2026, 11, 30),
            agent_id=99,
        )
    assert calls == [99]


@module_loop
async def test_route_unions_all_owned_agents_when_agent_id_absent(monkeypatch):
    """不传 agent_id = 我的全部 agent 并集（一次拿齐，不做每 agent 一次请求）。"""
    from app.agent.api import calendar_routes as routes
    from app.agent.application.calendar import GetCalendar as _RealGetCalendar

    captured: dict[str, list[int]] = {}

    class _Agent:
        def __init__(self, agent_id: int) -> None:
            self.id = agent_id

    class _ListMyAgents:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, owner_user_id: int, *, include_deleted=True):
            return [_Agent(1), _Agent(2)]

    class _GetCalendar:
        def __init__(self, calendar, equity=None) -> None:
            self.calendar = calendar
            self.equity = equity

        async def execute(self, agent_ids, *, start, end):
            captured["agent_ids"] = agent_ids
            captured["equity_injected"] = self.equity is not None
            return await _RealGetCalendar(_EmptyRepo()).execute(agent_ids, start=start, end=end)

    class _EmptyRepo:
        async def collect_entries(self, *, agent_ids, start, end):
            return []

        async def collect_stats(self, *, agent_ids, start, end):
            return {}

    monkeypatch.setattr(routes, "ListMyAgents", _ListMyAgents)
    monkeypatch.setattr(routes, "GetCalendar", _GetCalendar)
    monkeypatch.setattr(routes, "session_scope", _fake_scope)

    payload = await routes.calendar(
        user=_FakeUser(), from_=date(2026, 11, 23), to=date(2026, 11, 23), agent_id=None
    )
    assert captured["agent_ids"] == [1, 2]
    # 路由要把同一个仓储当权益端口一起注入，否则 pnl 永远 null
    assert captured["equity_injected"] is True
    assert payload["data"]["days"][0]["date"] == "2026-11-23"


@module_loop
async def test_days_carry_full_stats_and_chinese_status():
    """`stats` 是全量计数（独立于当页 entries），`status` 不露英文枚举。"""
    at = datetime(2026, 11, 23, 1, 30, tzinfo=UTC)  # 北京 09:30
    entry = CalendarEntry(
        kind=CalendarEntryKind.AGENDA,
        entry_id="agenda:1",
        agent_id=1,
        agent_name="agent-1",
        title="复盘议程",
        at=at,
        status="done",
        source="agenda_item",
    )
    repo = _FakeCalendar(
        [entry],
        stats={date(2026, 11, 23): DayStats(runs=85, notes=45, plans=1, agenda=11, wakes=43)},
    )
    result = await GetCalendar(repo).execute([1], start=date(2026, 11, 23), end=date(2026, 11, 23))
    day = result.fact["days"][0]
    assert day["stats"] == {"runs": 85, "notes": 45, "plans": 1, "agenda": 11, "wakes": 43}
    assert day["entries"][0]["status"] == "已完成"
    # 没有统计的日期给零值，不丢字段
    empty = await GetCalendar(_FakeCalendar([])).execute(
        [1], start=date(2026, 11, 24), end=date(2026, 11, 24)
    )
    assert empty.fact["days"][0]["stats"] == {
        "runs": 0,
        "notes": 0,
        "plans": 0,
        "agenda": 0,
        "wakes": 0,
    }
