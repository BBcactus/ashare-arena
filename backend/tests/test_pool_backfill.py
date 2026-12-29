"""历史涨停/炸板池补数（纯单测：假源 + 假仓储，不连真实库、不写任何表）。"""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.marketdata.application.backfill_pools import BackfillPools
from app.marketdata.domain.board_count import DailyBar
from app.marketdata.domain.models import ZbStock, ZtStock
from app.marketdata.domain.pool_backfill import (
    build_backfill_plan,
    build_listing_maps,
    derive_limit_days,
    normalize_kinds,
    pool_rows_digest,
    require_apply_confirmation,
    source_spec,
    validate_fetched_pool,
)
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ok
from scripts import backfill_pools as cli

CN = timezone(timedelta(hours=8))
DAY = date(2026, 9, 17)
TODAY = date(2026, 12, 21)
TOKEN = "ths:zt,zb:2026-09-17..2026-09-17"


def _zt(
    code: str = "600000",
    *,
    limit_days: int = 3,
    ingested_at: datetime | None = None,
) -> ZtStock:
    stamp = datetime(2026, 9, 17, 15, 5, tzinfo=CN)
    return ZtStock(
        code=code,
        name="测试涨停",
        first_limit_time=stamp,
        last_limit_time=stamp,
        break_count=2,
        seal_amount=Decimal(1000),
        turnover_pct=Decimal("0.10"),
        limit_days=limit_days,
        as_of=stamp,
        ingested_at=ingested_at or stamp,
        source="ths",
        price=Decimal("11.00"),
        change_pct=Decimal("0.10"),
        sector=None,
        board_count=limit_days,
        zt_stat=f"{limit_days}日{limit_days}板",
        seal_ratio=Decimal("0.01"),
        float_cap=Decimal(100000),
        amount=None,
    )


def _zb(code: str = "000001") -> ZbStock:
    stamp = datetime(2026, 9, 17, 15, 5, tzinfo=CN)
    return ZbStock(
        code=code,
        name="测试炸板",
        first_limit_time=stamp,
        break_count=2,
        turnover_pct=Decimal("0.20"),
        as_of=stamp,
        ingested_at=stamp,
        source="ths",
        price=Decimal("10.00"),
        change_pct=Decimal("0.05"),
        sector=None,
        amount=None,
    )


class FakeSource:
    def __init__(
        self,
        pools: dict[tuple[str, date], list[ZtStock | ZbStock]] | None = None,
        errors: dict[tuple[str, date], Exception] | None = None,
    ) -> None:
        self.pools = pools or {}
        self.errors = errors or {}
        self.calls: list[tuple[str, date]] = []

    async def get_zt_pool(self, trade_date: date) -> list[ZtStock]:
        self.calls.append(("zt", trade_date))
        if ("zt", trade_date) in self.errors:
            raise self.errors[("zt", trade_date)]
        return list(self.pools.get(("zt", trade_date), []))  # type: ignore[arg-type]

    async def get_zb_pool(self, trade_date: date) -> list[ZbStock]:
        self.calls.append(("zb", trade_date))
        if ("zb", trade_date) in self.errors:
            raise self.errors[("zb", trade_date)]
        return list(self.pools.get(("zb", trade_date), []))  # type: ignore[arg-type]


class FakeRepo:
    def __init__(
        self,
        *,
        counts: dict[date, dict[str, int]] | None = None,
        bars: dict[str, list[tuple[date, Decimal, Decimal | None]]] | None = None,
        market_dates: list[date] | None = None,
        listed: dict[str, date | None] | None = None,
        earliest: dict[str, date] | None = None,
    ) -> None:
        self.counts = {day: dict(v) for day, v in (counts or {}).items()}
        self.bars = bars or {}
        self.market_dates = list(market_dates or [])
        self.listed = dict(listed or {})
        self.earliest = dict(earliest or {})
        self.upsert_calls: list[dict[str, Any]] = []
        self.delete_calls: list[tuple[str, date]] = []
        self.commit_calls = 0
        self.fail_on_upsert_call: int | None = None
        self.upsert_error: Exception = RuntimeError("db write failed")

    async def pool_counts_by_date(
        self, kinds: tuple[str, ...] | list[str], dates: list[date]
    ) -> dict[date, dict[str, int]]:
        return {
            day: {kind: int(self.counts.get(day, {}).get(kind, 0)) for kind in kinds}
            for day in dates
        }

    async def kline_board_bars(
        self, codes: list[str], start: date, end: date
    ) -> dict[str, list[tuple[date, Decimal, Decimal | None]]]:
        return {
            code: [row for row in self.bars.get(code, []) if start <= row[0] <= end]
            for code in codes
            if code in self.bars
        }

    async def market_dates_between(self, start: date, end: date) -> list[date]:
        return [day for day in self.market_dates if start <= day <= end]

    async def listed_dates(self, codes: list[str]) -> dict[str, date | None]:
        return {code: self.listed[code] for code in codes if code in self.listed}

    async def earliest_kline_dates(self, codes: list[str]) -> dict[str, date]:
        return {code: self.earliest[code] for code in codes if code in self.earliest}

    async def delete_pools(self, kind: str, trade_date: date) -> int:
        removed = int(self.counts.get(trade_date, {}).get(kind, 0))
        self.delete_calls.append((kind, trade_date))
        self.counts.setdefault(trade_date, {})[kind] = 0
        return removed

    async def upsert_pools(
        self,
        kind: str,
        trade_date: date,
        stocks: list[ZtStock | ZbStock],
        *,
        ingested_at: datetime,
        source: str | None = None,
    ) -> int:
        call_no = len(self.upsert_calls) + 1
        if self.fail_on_upsert_call == call_no:
            raise self.upsert_error
        self.upsert_calls.append(
            {
                "kind": kind,
                "trade_date": trade_date,
                "stocks": list(stocks),
                "ingested_at": ingested_at,
                "source": source,
            }
        )
        self.counts.setdefault(trade_date, {})[kind] = len(stocks)
        return len(stocks)

    async def commit(self) -> None:
        self.commit_calls += 1


def _repo(single_zt: bool = True) -> FakeRepo:
    bars = {
        "600000": [
            (date(2026, 9, 16), Decimal("10.00"), Decimal("0.00")),
            (DAY, Decimal("11.00"), Decimal("0.10")),
        ]
    }
    market_dates = [date(2026, 9, 16), DAY]
    listed = {"600000": date(2020, 1, 1), "000001": date(2020, 1, 1)}
    return FakeRepo(
        bars=bars,
        market_dates=market_dates,
        listed=listed,
        earliest={},  # 无需兜底：listed_dates 已给出
    )


async def _execute(
    repo: FakeRepo,
    source: FakeSource,
    *,
    apply: bool = False,
    confirmation: str | None = None,
    start: date = DAY,
    end: date = DAY,
    kinds: tuple[str, ...] = ("zt", "zb"),
    overwrite: bool = False,
):
    return await BackfillPools(source, repo).execute(
        start=start,
        end=end,
        kinds=kinds,
        source="ths",
        apply=apply,
        confirmation=confirmation,
        today=TODAY,
        overwrite=overwrite,
    )


# ---- domain：范围 / 来源 / 校验


def test_normalize_kinds_accepts_only_zt_zb() -> None:
    assert normalize_kinds("zb, zt,zt") == ("zt", "zb")
    with pytest.raises(InvalidArgument):
        normalize_kinds("")
    with pytest.raises(InvalidArgument):
        normalize_kinds("dt")


def test_source_spec_whitelist_and_evidence_gate() -> None:
    spec = source_spec("ths")
    assert spec.name == "ths"
    assert spec.native is False
    assert spec.supported_kinds == ("zt", "zb")
    assert "task_run" in spec.evidence_gate
    assert "白名单" in spec.evidence_gate
    with pytest.raises(InvalidArgument):
        source_spec("eastmoney")


def test_plan_expands_trading_days_and_skips_weekend() -> None:
    plan = build_backfill_plan(
        start=date(2026, 9, 18),
        end=date(2026, 9, 21),
        kinds=("zt", "zb"),
        source="ths",
        today=TODAY,
    )
    assert plan.trading_days == (date(2026, 9, 18), date(2026, 9, 21))
    assert plan.skipped_non_trading == (date(2026, 9, 19), date(2026, 9, 20))
    assert plan.calendar == "offline"
    assert plan.confirmation == "ths:zt,zb:2026-09-18..2026-09-21"
    require_apply_confirmation(plan, plan.confirmation)
    with pytest.raises(InvalidArgument):
        require_apply_confirmation(plan, "ths:zt,zb:2026-09-18..2026-09-20")
    with pytest.raises(InvalidArgument):
        require_apply_confirmation(plan, None)


def test_plan_uses_db_market_dates_over_offline_calendar() -> None:
    """离线休市表 2026 缺中秋 09-25 / 多标 10-08；历史交易日必须以库内日线为准。"""
    plan = build_backfill_plan(
        start=date(2026, 10, 8),
        end=date(2026, 10, 9),
        kinds=("zt", "zb"),
        source="ths",
        today=TODAY,
        market_dates=[date(2026, 10, 8), date(2026, 10, 9), date(2026, 10, 12)],
    )
    assert plan.trading_days == (date(2026, 10, 8), date(2026, 10, 9))
    assert plan.calendar == "kline_daily"

    plan2 = build_backfill_plan(
        start=date(2026, 9, 24),
        end=date(2026, 9, 28),
        kinds=("zt", "zb"),
        source="ths",
        today=TODAY,
        market_dates=[date(2026, 9, 24), date(2026, 9, 28)],
    )
    assert plan2.trading_days == (date(2026, 9, 24), date(2026, 9, 28))
    assert date(2026, 9, 25) in plan2.skipped_non_trading


def test_plan_rejects_range_without_market_dates() -> None:
    with pytest.raises(InvalidArgument, match="库内无交易日日线"):
        build_backfill_plan(
            start=date(2026, 9, 19),
            end=date(2026, 9, 20),
            source="ths",
            today=TODAY,
            market_dates=[],
        )


@pytest.mark.parametrize(
    ("start", "end", "today"),
    [
        (None, DAY, TODAY),
        (DAY, None, TODAY),
        (date(2026, 9, 18), DAY, TODAY),
        (DAY, TODAY, TODAY),
        (date(2025, 1, 1), date(2026, 12, 18), TODAY),  # >250 交易日
        (date(2026, 9, 19), date(2026, 9, 20), TODAY),  # 无交易日
        (date(2027, 1, 4), date(2027, 1, 4), date(2027, 1, 5)),  # 预估休市表年份
    ],
)
def test_plan_rejects_invalid_ranges(start, end, today) -> None:
    with pytest.raises(InvalidArgument):
        build_backfill_plan(start=start, end=end, source="ths", today=today)


def test_validate_fetched_pool_checks_shape_and_duplicates() -> None:
    assert validate_fetched_pool("zt", DAY, [_zt()]) == (_zt(),)
    with pytest.raises(DataUnavailable):
        validate_fetched_pool("zt", DAY, [])
    with pytest.raises(DataUnavailable):
        validate_fetched_pool("zt", DAY, [_zb()])  # type: ignore[list-item]
    with pytest.raises(DataUnavailable):
        validate_fetched_pool("zt", DAY, [_zt(code="ABC")])
    with pytest.raises(DataUnavailable):
        validate_fetched_pool("zt", DAY, [_zt(), _zt()])


def test_derive_limit_days_uses_kline_and_rejects_missing_bar() -> None:
    bars = [
        DailyBar(date(2026, 9, 16), Decimal("10.00")),
        DailyBar(DAY, Decimal("11.00")),
    ]
    count, result = derive_limit_days(
        _zt(limit_days=3),
        bars,
        trade_date=DAY,
        market_dates=[date(2026, 9, 16), DAY],
        listing=None,
    )
    assert count == 1
    assert result.count == 1
    with pytest.raises(DataUnavailable, match="连板数自证失败"):
        derive_limit_days(
            _zt(),
            bars[:1],
            trade_date=DAY,
            market_dates=[date(2026, 9, 16), DAY],
            listing=None,
        )


def test_build_listing_maps_only_new_listings() -> None:
    market_dates = [date(2026, 9, 16), DAY]
    maps = build_listing_maps(
        {"600000": date(2020, 1, 1), "301999": date(2026, 9, 16), "301998": None},
        market_dates,
    )
    assert set(maps) == {"301999"}
    assert set(maps["301999"]) == {date(2026, 9, 16), DAY}
    assert maps["301999"][DAY].trade_index == 2


def test_digest_ignores_ingested_at_and_tracks_content() -> None:
    first = _zt()
    later = replace(first, ingested_at=datetime(2026, 9, 18, 1, 0, tzinfo=CN))
    changed = replace(first, limit_days=1)
    assert pool_rows_digest("zt", [first]) == pool_rows_digest("zt", [later])
    assert pool_rows_digest("zt", [first]) != pool_rows_digest("zt", [changed])
    with pytest.raises(InvalidArgument):
        pool_rows_digest("dt", [first])


# ---- application：dry-run / apply / 幂等 / 失败不写


@pytest.mark.asyncio
async def test_dry_run_is_default_and_never_writes() -> None:
    repo = _repo()
    source = FakeSource(
        {("zt", DAY): [_zt(limit_days=3)], ("zb", DAY): [_zb()]}
    )

    result = await _execute(repo, source)

    assert result.ok
    fact = result.fact
    assert fact["mode"] == "dry_run"
    assert fact["applied"] is False
    assert fact["plan"]["calendar"] == "kline_daily"
    assert fact["written"] == []
    assert fact["targets"] == [
        {"trade_date": "2026-09-17", "kind": "zt"},
        {"trade_date": "2026-09-17", "kind": "zb"},
    ]
    assert source.calls == [("zt", DAY), ("zb", DAY)]
    assert repo.upsert_calls == []
    assert repo.commit_calls == 0
    check = fact["limit_days_check"]
    assert (check["compared"], check["mismatched"]) == (1, 1)
    assert check["samples"][0]["ths_boards"] == 3
    assert check["samples"][0]["derived_limit_days"] == 1
    assert "dry-run" in fact["note"]
    payload = result.to_dict()
    assert "task_run" in payload["evidence_gate"]


@pytest.mark.asyncio
async def test_dry_run_with_fetch_failure_writes_nothing() -> None:
    repo = _repo()
    source = FakeSource(
        {("zb", DAY): [_zb()]},
        errors={("zt", DAY): DataUnavailable("上游限流")},
    )

    result = await _execute(repo, source)

    assert not result.ok
    assert result.fact["aborted"] == "fetch_failed"
    assert "上游限流" in (result.gap or "")
    assert repo.upsert_calls == []
    assert repo.commit_calls == 0


@pytest.mark.asyncio
async def test_apply_writes_corrected_rows_then_single_commit() -> None:
    repo = _repo()
    source = FakeSource(
        {("zt", DAY): [_zt(limit_days=3)], ("zb", DAY): [_zb()]}
    )

    result = await _execute(repo, source, apply=True, confirmation=TOKEN)

    assert result.ok
    assert result.fact["applied"] is True
    assert [call["kind"] for call in repo.upsert_calls] == ["zt", "zb"]
    assert {call["source"] for call in repo.upsert_calls} == {"ths"}
    assert {call["trade_date"] for call in repo.upsert_calls} == {DAY}
    assert repo.commit_calls == 1
    zt_written = repo.upsert_calls[0]["stocks"][0]
    assert isinstance(zt_written, ZtStock)
    assert (zt_written.limit_days, zt_written.board_count) == (1, 1)
    assert zt_written.zt_stat == "3日3板"  # 保留上游原始统计串，不伪造
    assert result.fact["written"] == [
        {"trade_date": "2026-09-17", "kind": "zt", "rows": 1},
        {"trade_date": "2026-09-17", "kind": "zb", "rows": 1},
    ]


@pytest.mark.asyncio
async def test_apply_without_matching_confirmation_is_rejected_before_any_work() -> None:
    repo = _repo()
    source = FakeSource()

    for bad in (None, "", "ths:zt,zb:2026-09-17..2026-09-18"):
        with pytest.raises(InvalidArgument):
            await _execute(repo, source, apply=True, confirmation=bad)

    assert source.calls == []
    assert repo.upsert_calls == []
    assert repo.commit_calls == 0


@pytest.mark.asyncio
async def test_existing_rows_skipped_and_repeat_apply_is_idempotent() -> None:
    repo = _repo()
    repo.counts[DAY] = {"zt": 5}
    source = FakeSource({("zb", DAY): [_zb()]})

    first = await _execute(repo, source, apply=True, confirmation=TOKEN)

    assert first.ok
    assert source.calls == [("zb", DAY)]
    assert [call["kind"] for call in repo.upsert_calls] == ["zb"]
    assert repo.commit_calls == 1

    second = await _execute(repo, source, apply=True, confirmation=TOKEN)

    assert second.ok
    assert second.fact["targets"] == []
    assert source.calls == [("zb", DAY)]
    assert len(repo.upsert_calls) == 1
    assert repo.commit_calls == 1
    assert "没有库内空档" in second.fact["note"]


@pytest.mark.asyncio
async def test_overwrite_deletes_old_rows_before_upsert() -> None:
    repo = _repo()
    repo.counts[DAY] = {"zt": 5, "zb": 3}
    source = FakeSource({("zt", DAY): [_zt()], ("zb", DAY): [_zb()]})

    result = await _execute(
        repo, source, apply=True, confirmation=TOKEN, overwrite=True
    )

    assert result.ok
    assert result.fact["overwrite"] is True
    assert repo.delete_calls == [("zt", DAY), ("zb", DAY)]
    assert [c["kind"] for c in repo.upsert_calls] == ["zt", "zb"]
    assert repo.commit_calls == 1
    assert result.fact["deleted"] == [
        {"trade_date": "2026-09-17", "kind": "zt", "rows": 5},
        {"trade_date": "2026-09-17", "kind": "zb", "rows": 3},
    ]


@pytest.mark.asyncio
async def test_verify_failure_aborts_all_writes() -> None:
    repo = _repo()
    # 600001 当日无日线 → 连板自证失败；即使 600000 正常也不得写
    repo.bars["600001"] = [(date(2026, 9, 16), Decimal("10.00"), Decimal("0.00"))]
    source = FakeSource(
        {
            ("zt", DAY): [_zt(limit_days=1), _zt(code="600001", limit_days=2)],
            ("zb", DAY): [_zb()],
        }
    )

    result = await _execute(repo, source, apply=True, confirmation=TOKEN)

    assert not result.ok
    assert result.fact["aborted"] == "verify_failed"
    assert result.fact["verify_failures"][0]["code"] == "600001"
    assert repo.upsert_calls == []
    assert repo.commit_calls == 0


@pytest.mark.asyncio
async def test_upsert_failure_propagates_without_commit() -> None:
    repo = _repo()
    repo.fail_on_upsert_call = 2
    source = FakeSource(
        {("zt", DAY): [_zt()], ("zb", DAY): [_zb()]}
    )

    with pytest.raises(RuntimeError, match="db write failed"):
        await _execute(repo, source, apply=True, confirmation=TOKEN)

    assert len(repo.upsert_calls) == 1
    assert repo.commit_calls == 0


# ---- CLI：默认 dry-run、apply 闸门（不连库）


def _stub_result() -> Any:
    return ok(
        {
            "mode": "dry_run",
            "source": {"name": "ths"},
            "plan": {},
            "existing": [],
            "fetched": [],
            "limit_days_check": {},
            "written": [],
            "would_write": [],
            "applied": False,
        },
        evidence="e",
    )


def test_cli_defaults_to_dry_run(monkeypatch, capsys) -> None:
    captured: dict[str, Any] = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return _stub_result()

    monkeypatch.setattr(cli, "_run", fake_run)

    rc = cli.main(["--from", "2026-09-17", "--to", "2026-09-17", "--json"])

    assert rc == 0
    assert captured["apply"] is False
    assert captured["source"] == "ths"
    assert captured["kinds"] == ("zt", "zb")
    assert '"mode": "dry_run"' in capsys.readouterr().out


def test_cli_apply_requires_confirm(monkeypatch, capsys) -> None:
    async def fake_run(**kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("拒绝 apply 前不应进入执行")

    monkeypatch.setattr(cli, "_run", fake_run)

    rc = cli.main(["--from", "2026-09-17", "--to", "2026-09-17", "--apply"])

    assert rc == 1
    assert "拒绝 apply" in capsys.readouterr().err


def test_cli_apply_refuses_when_provenance_disabled(monkeypatch, capsys) -> None:
    async def fake_run(**kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("provenance 关闭时不应进入执行")

    monkeypatch.setattr(cli, "_run", fake_run)
    monkeypatch.setattr(cli.settings, "marketdata_provenance_enabled", False)

    rc = cli.main(
        [
            "--from",
            "2026-09-17",
            "--to",
            "2026-09-17",
            "--apply",
            "--confirm",
            TOKEN,
        ]
    )

    assert rc == 1
    assert "marketdata_provenance_enabled" in capsys.readouterr().err


def test_cli_rejects_reversed_range(monkeypatch, capsys) -> None:
    async def fake_run(**kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("范围非法时不应进入执行")

    monkeypatch.setattr(cli, "_run", fake_run)

    rc = cli.main(["--from", "2026-09-18", "--to", "2026-09-17"])

    assert rc == 1
    assert "晚于" in capsys.readouterr().err
