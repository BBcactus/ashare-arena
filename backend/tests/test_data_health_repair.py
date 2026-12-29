"""数据健康闭环修复：可修性判定 + 修复计划 + 执行语义。

不连真库：仓储/日历/采集/审计全部换成 fake，只验用例自己的规则。
最重要的一条是 `test_every_table_has_a_repair_verdict`——将来往 `TABLE_SPECS`
加表却忘了给判定，这条会红，看板才不会出现「点了没反应」的行。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pytest

from app.shared.infra.calendar import TradingCalendar
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ
from app.system.application import data_repair
from app.system.application.data_repair import (
    MAX_REPAIR_DAYS,
    RepairAllDataHealth,
    RepairDataHealth,
)
from app.system.domain.data_health import (
    ORPHAN_REPAIR,
    REPAIR_BY_TABLE,
    SCHEDULE_REPAIR,
    TABLE_LABELS,
    TABLE_SPECS,
    UNREPAIRABLE_REASON,
    Anomaly,
    TableFreshness,
    TableStat,
    table_repair_advice,
)

NOW = datetime(2026, 11, 23, 1, 20, tzinfo=CN_TZ)  # 周日凌晨，最近交易日 = 11-20


def _trading_days() -> tuple[date, ...]:
    """2026-11-02（周一）到 2026-11-20（周五）的工作日。"""
    start = date(2026, 11, 2)
    return tuple(
        day
        for offset in range(19)
        if (day := start + timedelta(days=offset)).weekday() < 5
    )


TRADING_DAYS = _trading_days()
EXPECTED = date(2026, 11, 20)


# ---------------------------------------------------------------------------
# fake：仓储 / 日历 / 采集 / 审计
# ---------------------------------------------------------------------------
class FakeStore:
    """只回答 `table_stats()`；写方法一个不留，`dry_run` 想写也写不了。"""

    def __init__(self, latest: dict[str, date | None] | None = None) -> None:
        self._latest = latest or {}
        self.table_stats_calls = 0

    async def table_stats(self) -> tuple[TableStat, ...]:
        self.table_stats_calls += 1
        return tuple(
            TableStat(
                table=spec.table,
                rows=1 if self._latest.get(spec.table) else 0,
                latest=self._latest.get(spec.table),
            )
            for spec in TABLE_SPECS
        )


class FakeCalendar:
    def __init__(self, days: tuple[date, ...] = TRADING_DAYS) -> None:
        self._days = days

    async def get_calendar(self) -> TradingCalendar:
        return TradingCalendar(days=self._days)


class _FakeScope:
    async def __aenter__(self) -> Any:
        return object()

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


def _fake_session_scope() -> _FakeScope:
    return _FakeScope()


class Recorder:
    """记录 fake 采集的调用，用来断言「同 what 只跑一次」。"""

    def __init__(self, *, fail_on: str | None = None) -> None:
        self.calls: list[tuple[tuple[str, ...], date | None]] = []
        self._fail_on = fail_on

    async def run_sync(
        self,
        container: Any,
        what: list[str],
        *,
        session_scope: Any,
        trade_date: date | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        self.calls.append((tuple(what), trade_date))
        if self._fail_on is not None and self._fail_on in what:
            raise RuntimeError("上游超时")
        return {name: {"ok": True} for name in what}

    @property
    def whats(self) -> list[str]:
        return [what[0] for what, _ in self.calls]


@pytest.fixture
def patched(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """把采集与审计换成内存实现；返回审计记录列表。"""
    audited: list[Any] = []

    async def fake_audit(session: Any, entry: Any) -> None:
        audited.append(entry)

    monkeypatch.setattr(data_repair, "session_scope", _fake_session_scope)
    monkeypatch.setattr(data_repair, "_audit_record", fake_audit)
    return audited


def _repair(
    store: FakeStore,
    *,
    clock=NOW,
    calendar: FakeCalendar | None = None,
    container: Any | None = None,
) -> RepairDataHealth:
    return RepairDataHealth(
        store,
        container=container or object(),
        calendar=calendar or FakeCalendar(),
        clock=lambda: clock,
    )


# ---------------------------------------------------------------------------
# 1. 每张表都有且只有一个判定
# ---------------------------------------------------------------------------
def test_every_table_has_a_repair_verdict() -> None:
    """`TABLE_SPECS` 里每张表必须能修或说明为什么不能修，且只能二选一。"""
    for spec in TABLE_SPECS:
        in_repair = spec.table in REPAIR_BY_TABLE
        in_reason = spec.table in UNREPAIRABLE_REASON
        assert in_repair ^ in_reason, (
            f"{spec.table} 必须恰好有 repair 或 unrepairable_reason 之一"
        )


def test_repair_verdicts_do_not_leak_unknown_tables() -> None:
    """映射里不能出现 `TABLE_SPECS` 之外的幽灵表名。"""
    known = {spec.table for spec in TABLE_SPECS}
    assert set(REPAIR_BY_TABLE) <= known
    assert set(UNREPAIRABLE_REASON) <= known


def test_every_table_has_a_chinese_label() -> None:
    """看板表名旁的中文说明不能漏；也不能给不存在的表留说明。"""
    known = {spec.table for spec in TABLE_SPECS}
    assert set(TABLE_LABELS) == known
    assert all(label.strip() for label in TABLE_LABELS.values())


def test_table_payload_carries_exactly_one_verdict() -> None:
    for spec in TABLE_SPECS:
        payload = TableFreshness(
            table=spec.table,
            date_column=spec.date_column,
            rows=1,
            latest=EXPECTED,
            expected=EXPECTED,
            lag_days=0,
            status="ok",
        ).to_payload()
        assert (payload["repair"] is None) ^ (payload["unrepairable_reason"] is None)
        if payload["repair"] is not None:
            assert payload["repair"]["description"]
            assert payload["repair"]["kind"] in {
                "sync",
                "kline",
                "recompute",
                "manual",
                "none",
            }
        else:
            assert payload["unrepairable_reason"]


# ---------------------------------------------------------------------------
# 2. dry_run 不动数据
# ---------------------------------------------------------------------------
async def test_dry_run_never_calls_collection(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()

    async def fail(*_: Any, **__: Any) -> Any:
        raise AssertionError("dry_run 不该触发采集")

    monkeypatch.setattr(data_repair, "_run_sync", fail)
    outcomes = await _repair(FakeStore({"zt_pool": date(2026, 11, 13)})).execute(
        ["zt_pool", "index_kline", "candidates"], mode="dry_run"
    )
    assert all(outcome.ok for outcome in outcomes)
    assert recorder.calls == []
    assert patched == []  # 没跑就没有审计


# ---------------------------------------------------------------------------
# 3. 同 what 只跑一次
# ---------------------------------------------------------------------------
async def test_same_what_runs_once(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    outcomes = await _repair(
        FakeStore(
            {
                "zt_pool": date(2026, 11, 13),
                "zb_pool": date(2026, 11, 13),
                "dt_pool": date(2026, 11, 13),
            }
        )
    ).execute(["zt_pool", "zb_pool", "dt_pool"], mode="apply")

    assert recorder.whats.count("pools") == 5  # 5 个交易日各跑一次，不是 3 张表各跑 5 次
    assert {outcome.table for outcome in outcomes} == {"zt_pool", "zb_pool", "dt_pool"}
    assert all(outcome.ok for outcome in outcomes)
    assert len(patched) == 1  # 一个 what 一条审计


# ---------------------------------------------------------------------------
# 4. 日期范围
# ---------------------------------------------------------------------------
async def test_missing_dates_start_after_latest_trading_day(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    outcomes = await _repair(FakeStore({"zt_pool": date(2026, 11, 13)})).execute(
        ["zt_pool"], mode="apply"
    )

    assert outcomes[0].missing_dates == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-11-20",
    ]
    assert [day for _, day in recorder.calls] == [
        date(2026, 11, 16),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]


async def test_long_gap_is_truncated_and_explained(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    outcomes = await _repair(FakeStore({"zt_pool": date(2026, 11, 2)})).execute(
        ["zt_pool"], mode="apply"
    )

    assert len(outcomes[0].missing_dates) == MAX_REPAIR_DAYS
    assert outcomes[0].missing_dates[-1] == EXPECTED.isoformat()
    # 11-02 之后共 14 个交易日，只补最近 10 个，剩 4 个要人工处理
    assert "更早的 4 个交易日需人工处理" in outcomes[0].detail


# ---------------------------------------------------------------------------
# 5. 不支持日期的表无视日期跑一次
# ---------------------------------------------------------------------------
async def test_whole_table_refresh_ignores_dates(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    outcomes = await _repair(FakeStore({"index_kline": date(2026, 11, 2)})).execute(
        ["index_kline"], mode="apply"
    )

    assert recorder.calls == [(("index",), None)]
    assert outcomes[0].missing_dates == []
    assert outcomes[0].ok is True


# ---------------------------------------------------------------------------
# 6. 个股日线：走本项目自己的采集器，按缺口区间一次补齐
# ---------------------------------------------------------------------------
class FakeKlineCollector:
    """记录回补区间与写入行数，不碰网络/数据库。"""

    def __init__(self) -> None:
        self.calls: list[tuple[date, date]] = []

    async def execute(self, *, beg: date, end: date, **_: Any) -> Any:
        self.calls.append((beg, end))

        class _Result:
            inserted = 5

        return _Result()


class FakeContainer:
    def __init__(self, collector: Any) -> None:
        self.collect_daily_kline = collector


async def test_kline_backfills_the_missing_range_once(
    patched: list[Any],
) -> None:
    collector = FakeKlineCollector()
    collector.calls = []
    outcomes = await _repair(
        FakeStore({"kline_daily": date(2026, 11, 13)}),
        container=FakeContainer(collector),
    ).execute(["kline_daily"], mode="apply")

    assert collector.calls == [(date(2026, 11, 16), EXPECTED)]
    assert outcomes[0].kind == "kline"
    assert outcomes[0].ok is True
    assert "新增 5 行" in outcomes[0].detail


async def test_kline_up_to_date_skips_collection(patched: list[Any]) -> None:
    class _Refuse:
        async def execute(self, **_: Any) -> Any:
            raise AssertionError("已是最新交易日时不该回补")

    outcomes = await _repair(
        FakeStore({"kline_daily": EXPECTED}), container=FakeContainer(_Refuse())
    ).execute(["kline_daily"], mode="apply")

    assert outcomes[0].ok is True
    assert "无需回补" in outcomes[0].detail


@pytest.mark.parametrize(
    "table",
    ["auction_daily", "margin_trade_daily", "market_intraday", "news", "fact_valuation"],
)
def test_historical_snapshots_point_to_bootstrap_doc(table: str) -> None:
    """时点快照补不了，原因必须指回 data-bootstrap，而不是留个空洞。"""
    assert table in UNREPAIRABLE_REASON
    assert "docs/data-bootstrap.md" in UNREPAIRABLE_REASON[table]


# ---------------------------------------------------------------------------
# 7. 不可回补的表原样返回原因
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("table", sorted(UNREPAIRABLE_REASON))
async def test_unrepairable_table_returns_reason(
    table: str, patched: list[Any]
) -> None:
    outcome = (await _repair(FakeStore()).execute([table], mode="apply"))[0]
    assert outcome.ok is False
    assert outcome.kind == "none"
    assert outcome.detail == UNREPAIRABLE_REASON[table]


# ---------------------------------------------------------------------------
# 8. 一张表失败不影响其余
# ---------------------------------------------------------------------------
async def test_one_table_failure_does_not_break_others(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder(fail_on="pools")
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    outcomes = {
        outcome.table: outcome
        for outcome in await _repair(
            FakeStore(
                {"zt_pool": date(2026, 11, 13), "lhb_record": date(2026, 11, 13)}
            )
        ).execute(["zt_pool", "lhb_record"], mode="apply")
    }

    assert outcomes["zt_pool"].ok is False
    assert "修复失败" in outcomes["zt_pool"].detail
    assert "上游超时" in outcomes["zt_pool"].detail
    assert outcomes["lhb_record"].ok is True


# ---------------------------------------------------------------------------
# 9/10. 参数校验
# ---------------------------------------------------------------------------
async def test_unknown_table_is_invalid_argument(patched: list[Any]) -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        await _repair(FakeStore()).execute(["no_such_table"], mode="apply")
    assert excinfo.value.http_status == 422
    assert "no_such_table" in excinfo.value.message


async def test_empty_tables_is_invalid_argument(patched: list[Any]) -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        await _repair(FakeStore()).execute([], mode="apply")
    assert excinfo.value.http_status == 422
    assert "未指定要修复的表" in excinfo.value.message


# ---------------------------------------------------------------------------
# 附加：交易时段不回补当日
# ---------------------------------------------------------------------------
async def test_apply_refuses_today_during_trading_hours(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)
    moment = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)  # 交易日盘中

    outcomes = await _repair(
        FakeStore({"zt_pool": EXPECTED, "lhb_record": date(2026, 11, 13)}),
        clock=moment,
    ).execute(["zt_pool", "lhb_record"], mode="apply")

    # zt_pool 已是最新交易日，没有要补的；lhb_record 要补 11-20，落在交易时段 → 拒绝
    by_table = {outcome.table: outcome for outcome in outcomes}
    assert by_table["lhb_record"].ok is False
    assert "交易时段禁止回补当日数据" in by_table["lhb_record"].detail
    assert recorder.whats == []


async def test_dry_run_allows_today_during_trading_hours(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    async def fail(*_: Any, **__: Any) -> Any:
        raise AssertionError("dry_run 不该触发采集")

    monkeypatch.setattr(data_repair, "_run_sync", fail)
    moment = datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)
    outcomes = await _repair(
        FakeStore({"lhb_record": date(2026, 11, 13)}), clock=moment
    ).execute(["lhb_record"], mode="dry_run")

    assert outcomes[0].ok is True
    assert outcomes[0].missing_dates == [
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
        "2026-11-20",
    ]


# ---------------------------------------------------------------------------
# 附加：重算走 RefreshCandidates
# ---------------------------------------------------------------------------
async def test_recompute_calls_refresh_candidates(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    days: list[date] = []

    class FakeRefresh:
        def __init__(self, *_: Any) -> None:
            pass

        async def execute(self, trade_date: date) -> dict[str, Any]:
            days.append(trade_date)
            return {"scored": 0, "saved": 0}

    monkeypatch.setattr(data_repair, "RefreshCandidates", FakeRefresh)
    outcomes = await _repair(FakeStore({"candidates": date(2026, 11, 13)})).execute(
        ["candidates"], mode="apply"
    )

    assert days == [
        date(2026, 11, 16),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]
    assert outcomes[0].kind == "recompute"
    assert outcomes[0].ok is True



# ---------------------------------------------------------------------------
# 11. 一键「修复全部」：只修 auto，其余进 skipped 并说明原因
# ---------------------------------------------------------------------------
class FakeHealth:
    """只回答 anomalies；体检口径本身由 test_admin_data_health 覆盖。"""

    def __init__(self, anomalies: tuple[Anomaly, ...]) -> None:
        self._anomalies = anomalies

    async def execute(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(anomalies=self._anomalies)


def _anomalies() -> tuple[Anomaly, ...]:
    return (
        Anomaly(
            "fail",
            "zt_pool 停在 2026-11-13，落后最近交易日 2026-11-20 共 5 个交易日",
            repair=table_repair_advice("zt_pool"),
            table="zt_pool",
        ),
        Anomaly(
            "fail",
            "capital_account #314 的 principal_id=999151 在 principal 表不存在，"
            "挂 200000.00 元现金",
            repair=ORPHAN_REPAIR["capital_account"],
        ),
        Anomaly(
            "warn",
            "mandate-baseline 到 09:20 仍未执行",
            repair=SCHEDULE_REPAIR,
        ),
    )


async def test_repair_all_only_runs_auto_tables(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(data_repair, "_run_sync", recorder.run_sync)

    result = await RepairAllDataHealth(
        FakeHealth(_anomalies()),
        _repair(FakeStore({"zt_pool": date(2026, 11, 13)})),
    ).execute(mode="apply")

    assert [outcome.table for outcome in result.outcomes] == ["zt_pool"]
    assert recorder.whats == ["pools"] * 5
    assert len(result.skipped) == 2
    assert [item.repair_mode for item in result.skipped] == ["manual", "manual"]
    assert "孤儿账户需要人确认" in result.skipped[0].reason
    assert "时点任务" in result.skipped[1].reason
    payload = result.to_payload()
    assert payload["mode"] == "apply"
    assert payload["skipped"][0]["anomaly"].startswith("capital_account #314")
    assert payload["skipped"][0]["repair"]["mode"] == "manual"


async def test_repair_all_with_nothing_automatic_skips_collection(
    monkeypatch: pytest.MonkeyPatch, patched: list[Any]
) -> None:
    async def fail(*_: Any, **__: Any) -> Any:
        raise AssertionError("没有能自动修的异常时不该触发采集")

    monkeypatch.setattr(data_repair, "_run_sync", fail)
    result = await RepairAllDataHealth(
        FakeHealth(_anomalies()[1:]),
        _repair(FakeStore()),
    ).execute(mode="apply")

    assert result.outcomes == ()
    assert len(result.skipped) == 2
    assert patched == []
