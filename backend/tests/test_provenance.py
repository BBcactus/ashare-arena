"""P3 来源标记单测：contextvar 语义、legacy 代理、仓储写入与 evidence。"""
from __future__ import annotations

import asyncio
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from app.core.config import settings
from app.marketdata.application.get_quote import GetQuote
from app.marketdata.domain.models import DailyBar, Quote, ZtStock
from app.marketdata.domain.source_health import current_source
from app.marketdata.infrastructure.provenance import (
    SourceTaggedPort,
    note_source,
    resolve_source,
    source_scope,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 12, 1, 15, 30, tzinfo=CN_TZ)
DAY = NOW.date()


class _RecordingSession:
    def __init__(self) -> None:
        self.params: list[dict] = []

    async def execute(self, stmt):
        self.params.append(dict(stmt.compile(dialect=postgresql.dialect()).params))
        return type("_Result", (), {"rowcount": 1})()


def _source_param(params: dict):
    """Insert 多行时列名带 `_m0` 后缀；取第一行的 source 绑定值。"""
    return next(value for key, value in params.items() if key.startswith("source"))


def _bar() -> DailyBar:
    return DailyBar(
        code="600000",
        trade_date=DAY,
        open=Decimal("9.90"),
        high=Decimal("10.20"),
        low=Decimal("9.80"),
        close=Decimal("10.00"),
        volume=10000,
        amount=Decimal(100000),
        change_pct=Decimal("0.0123"),
        as_of=NOW,
        ingested_at=NOW,
    )


def _zt() -> ZtStock:
    return ZtStock(
        code="600000",
        name="浦发银行",
        first_limit_time=None,
        last_limit_time=None,
        break_count=0,
        seal_amount=Decimal(1000000),
        turnover_pct=Decimal("0.05"),
        limit_days=1,
        as_of=NOW,
        ingested_at=NOW,
    )


def test_resolve_source_prefers_explicit_then_context_then_disabled(monkeypatch):
    monkeypatch.setattr(settings, "marketdata_provenance_enabled", True)
    note_source(None)
    assert resolve_source() is None
    note_source("tencent")
    assert resolve_source() == "tencent"
    assert resolve_source("eastmoney") == "eastmoney"
    with source_scope("sina"):
        assert resolve_source() == "sina"
    assert resolve_source() == "tencent"

    monkeypatch.setattr(settings, "marketdata_provenance_enabled", False)
    assert resolve_source("eastmoney") is None
    note_source(None)


def test_source_tagged_port_notes_source_only_for_async_success():
    class _Port:
        async def fetch(self) -> str:
            return "ok"

        def sync_value(self) -> int:
            return 7

    port = SourceTaggedPort("tencent", _Port())

    async def _run() -> None:
        assert current_source() is None
        assert port.sync_value() == 7
        assert current_source() is None
        assert await port.fetch() == "ok"
        assert current_source() == "tencent"

    asyncio.run(_run())


def test_repository_writes_resolved_source(monkeypatch):
    monkeypatch.setattr(settings, "marketdata_provenance_enabled", True)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    async def _run() -> None:
        note_source("tencent")
        await repo.upsert_kline_daily([_bar()], ingested_at=NOW)
        assert _source_param(session.params[-1]) == "tencent"

        await repo.upsert_kline_daily([_bar()], ingested_at=NOW, source="sina")
        assert _source_param(session.params[-1]) == "sina"

        await repo.upsert_pools("zt", DAY, [_zt()], ingested_at=NOW)
        assert _source_param(session.params[-1]) == "tencent"

    asyncio.run(_run())


def test_repository_derived_tables_are_marked_derived(monkeypatch):
    monkeypatch.setattr(settings, "marketdata_provenance_enabled", True)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    row = SimpleNamespace(
        kind="concept",
        board_code="BK1",
        main_net=Decimal(1),
        zt_main_net=Decimal(0),
        share_pct=None,
    )
    asyncio.run(repo.replace_pool_flow(DAY, [row], ingested_at=NOW))
    assert _source_param(session.params[-1]) == "derived"


def test_repository_ignores_source_when_provenance_disabled(monkeypatch):
    monkeypatch.setattr(settings, "marketdata_provenance_enabled", False)
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    asyncio.run(repo.upsert_kline_daily([_bar()], ingested_at=NOW, source="tencent"))
    assert _source_param(session.params[-1]) is None


def test_get_quote_evidence_carries_real_source():
    class _Port:
        async def get_quote(self, code: str) -> Quote:
            return Quote(
                code=code,
                name="浦发银行",
                price=Decimal("10.00"),
                change_pct=Decimal("0.01"),
                prev_close=Decimal("9.90"),
                limit_up=Decimal("10.89"),
                limit_down=Decimal("8.91"),
                volume=10000,
                amount=Decimal(100000),
                as_of=NOW,
                ingested_at=NOW,
                source="tencent",
            )

    result = asyncio.run(GetQuote(_Port()).execute("600000"))
    assert "source=tencent" in result.evidence
