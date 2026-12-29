"""item 152 / 174 的读路径：

- `GetSectorMembers`：`kind` 只校验不筛选（对不上报错，而不是返回另一个板块的成分股），
  成分与行情全部读库（`sector_member` + `kline_daily`），不再打上游；
- `GetSealSeries`：只有进过涨停池的票才有封单快照，没记录返回空 + gap（不是 0）；
- `sector_members_get` 的分页：服务端切上游一次取回的全量。

全部纯内存，不打上游也不连库。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.marketdata.application.board_history import GetSealSeries
from app.marketdata.application.get_snapshot import GetSectorMembers
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import page_fact


def _row(
    code: str,
    *,
    trade_date: date | None = date(2026, 11, 21),
    close: str = "10.00",
    turnover_pct: Decimal | None = None,
) -> dict:
    return {
        "code": code,
        "name": f"股票{code}",
        "board_name": "半导体",
        "price": Decimal(close) if trade_date else None,
        "change_pct": Decimal("0.0123") if trade_date else None,
        "amount": Decimal(1000000) if trade_date else None,
        "turnover_pct": turnover_pct,
        "trade_date": trade_date,
    }


class _Repo:
    def __init__(self, meta: dict | None, rows: list[dict] | None = None) -> None:
        self._meta = meta
        self._rows = rows or []
        self.calls: list[tuple[str, str]] = []

    async def sector_meta_row(self, board_code: str):
        self.calls.append(("meta", board_code))
        return self._meta

    async def sector_member_rows(self, board_code: str, *, limit: int = 5000):
        self.calls.append(("members", board_code))
        return self._rows


def _scope(*, meta: dict | None = None, rows: list[dict] | None = None, series: dict | None = None):
    repo = _Repo(meta, rows)
    if series is not None:
        repo.seal_series = _series_fn(series)  # type: ignore[attr-defined]

    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm, repo


def _series_fn(series: dict):
    async def _call(code: str, *, trade_date=None, days: int = 5):
        return series

    return _call


def test_sector_members_reads_db_with_quotes_and_paginates():
    rows = [_row(f"60000{i}") for i in range(3)]
    scope, repo = _scope(meta={"board_name": "半导体", "kind": "concept"}, rows=rows)
    usecase = GetSectorMembers(scope)
    result = asyncio.run(usecase.execute(" bk1036 "))
    assert repo.calls == [("meta", "BK1036"), ("members", "BK1036")]  # 一次取全板块
    assert not hasattr(usecase, "_port")  # 上游端口已从构造器移除，读路径结构上不可能打上游
    assert result.fact is not None
    assert result.fact["sector_code"] == "BK1036"
    assert result.fact["sector_name"] == "半导体"
    assert result.fact["count"] == 3
    assert result.fact["trade_date"] == "2026-11-21"
    assert result.fact["missing_quote_count"] == 0
    assert result.fact["stale_count"] == 0
    first = result.fact["members"][0]
    assert first["price"] == "10.00"
    assert first["change_pct"] == "0.0123"
    assert first["amount"] == "1000000"
    assert first["trade_date"] == "2026-11-21"
    assert first["stale"] is False
    assert first["quote_missing"] is False
    # 上游不给的字段必须显式声明成缺口，并指明该去哪拿
    assert set(result.fact["gap_fields"]) == {
        "seal_amount",
        "board_count",
        "first_limit_time",
        "float_cap",
        "weight",
        "turnover_pct",
    }
    assert "item 172" in result.fact["gap_fields"]["turnover_pct"]
    assert result.as_of is not None
    page = page_fact(dict(result.fact), key="members", page=2, page_size=2)
    assert page["count"] == 3
    assert [row["code"] for row in page["members"]] == ["600002"]
    assert page["pagination"]["total_pages"] == 2


def test_sector_members_marks_stale_and_missing_quotes_as_null():
    rows = [
        _row("600000"),
        _row("600001", trade_date=date(2026, 11, 20)),
        _row("600002", trade_date=None),
    ]
    scope, _ = _scope(meta=None, rows=rows)
    result = asyncio.run(GetSectorMembers(scope).execute("BK1036"))
    assert result.fact is not None
    assert result.fact["trade_date"] == "2026-11-21"
    assert result.fact["stale_count"] == 1
    assert result.fact["missing_quote_count"] == 1
    stale, missing = result.fact["members"][1:]
    assert stale["stale"] is True and stale["trade_date"] == "2026-11-20"
    assert missing["price"] is None
    assert missing["change_pct"] is None
    assert missing["amount"] is None
    assert missing["quote_missing"] is True
    assert missing["stale"] is False
    assert any("不能据此断停牌" in note for note in result.extra["notes"])


def test_sector_members_turnover_present_and_missing_counted() -> None:
    """有流通股本的出换手率，没有的仍为 null 并计入缺口（不填 0）。"""
    rows = [
        _row("600000", turnover_pct=Decimal("0.0150")),
        _row("600001", turnover_pct=None),
    ]
    scope, _ = _scope(meta=None, rows=rows)
    result = asyncio.run(GetSectorMembers(scope).execute("BK1036"))
    assert result.fact is not None
    assert result.fact["members"][0]["turnover_pct"] == "0.0150"
    assert result.fact["members"][1]["turnover_pct"] is None
    assert result.fact["turnover_missing_count"] == 1
    # 缺口字段仍在，且说明缺股本给 null、有数时不填 0
    assert "turnover_missing_count" in result.fact["gap_fields"]["turnover_pct"]
    assert any("turnover_pct=null" in note for note in result.extra["notes"])


def test_sector_members_kind_mismatch_is_rejected_before_member_query():
    scope, repo = _scope(meta={"board_name": "半导体", "kind": "concept"}, rows=[_row("600000")])
    usecase = GetSectorMembers(scope)
    with pytest.raises(InvalidArgument) as exc:
        asyncio.run(usecase.execute("BK1036", kind="industry"))
    assert exc.value.code == "invalid_argument.sector_kind_mismatch"
    assert repo.calls == [("meta", "BK1036")]  # 校验失败不查成分


def test_sector_members_kind_without_local_meta_only_notes():
    scope, _ = _scope(meta=None, rows=[_row("600000")])
    result = asyncio.run(GetSectorMembers(scope).execute("BK9999", kind="industry"))
    assert result.fact is not None
    assert result.fact["kind"] == "industry"
    assert any("kind 未校验" in note for note in result.extra["notes"])


def test_sector_members_empty_is_gap_not_empty_list():
    scope, repo = _scope(meta=None, rows=[])
    result = asyncio.run(GetSectorMembers(scope).execute("BK9999"))
    assert result.fact is None
    assert result.gap == "sector_members.empty"
    assert repo.calls == [("meta", "BK9999"), ("members", "BK9999")]
    assert any("16:00" in note for note in result.extra["notes"])


def test_sector_members_rejects_unknown_kind():
    scope, _ = _scope()
    usecase = GetSectorMembers(scope)
    with pytest.raises(InvalidArgument):
        asyncio.run(usecase.execute("BK1036", kind="theme"))


def test_seal_series_empty_is_gap_not_zero():
    series = {
        "code": "002199",
        "name": None,
        "dates": [],
        "slots": [],
        "daily": [],
        "latest_ts": None,
    }
    scope, _ = _scope(series=series)
    result = asyncio.run(GetSealSeries(scope).execute("002199"))
    assert result.fact is None
    assert "seal_series.empty" in result.gap
    assert any("10:00/11:00/13:30/14:30/15:00" in note for note in result.extra["notes"])


def test_seal_series_returns_slots():
    series = {
        "code": "002199",
        "name": "东晶电子",
        "dates": ["2026-11-21"],
        "slots": [
            {
                "trade_date": "2026-11-21",
                "slot": "10:00",
                "seal_amount": 12000000.0,
                "seal_ratio": 0.052,
            }
        ],
        "daily": [{"trade_date": "2026-11-21", "point_count": 1}],
        "latest_ts": None,
    }
    scope, _ = _scope(series=series)
    result = asyncio.run(
        GetSealSeries(scope).execute("002199", trade_date=date(2026, 11, 21))
    )
    assert result.fact is not None
    assert result.fact["code"] == "002199"
    assert result.fact["slots"][0]["seal_ratio"] == 0.052


def test_seal_series_rejects_bad_code():
    scope, _ = _scope(series={"slots": []})
    usecase = GetSealSeries(scope)
    with pytest.raises(InvalidArgument):
        asyncio.run(usecase.execute("东晶电子"))


def test_tool_wrappers_report_endpoint_paths(monkeypatch):
    """三个新工具必须透传到 REST，参数名与路由签名逐字一致（守门才不会误伤）。"""
    from app.agent.api import mcp_server

    calls: list[SimpleNamespace] = []

    async def _fake_request(method: str, path: str, **kwargs):
        calls.append(SimpleNamespace(method=method, path=path, kwargs=kwargs))
        return {"fact": {"ok": True}, "gap": None, "evidence": [], "as_of": None}

    monkeypatch.setattr(mcp_server, "_request", _fake_request)

    asyncio.run(mcp_server.sector_members_get("BK0475", kind="industry", page=2, page_size=50))
    assert calls[-1].path == "/api/v1/market/sector/BK0475/members"
    assert calls[-1].kwargs["params"] == {"page": 2, "page_size": 50, "kind": "industry"}

    asyncio.run(mcp_server.stock_get(q="东晶电子"))
    assert calls[-1].path == "/api/v1/market/resolve"
    assert calls[-1].kwargs["params"] == {"q": "东晶电子", "limit": 5}

    asyncio.run(mcp_server.seal_snapshot_get("002199", trade_date=date(2026, 11, 21), days=3))
    assert calls[-1].path == "/api/v1/market/seal-snapshot/002199"
    assert calls[-1].kwargs["params"] == {"days": 3, "trade_date": "2026-11-21"}
