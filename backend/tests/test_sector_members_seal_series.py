"""item 152 的三条新读路径：

- `GetSectorMembers`：`kind` 只校验不筛选（对不上报错，而不是返回另一个板块的成分股），
  上游给不到的字段进 `fact.gap_fields`；
- `GetSealSeries`：只有进过涨停池的票才有封单快照，没记录返回空 + gap（不是 0）；
- `sector_members_get` 的分页：服务端切上游一次取回的全量。

全部纯内存，不打上游也不连库。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import pytest

from app.marketdata.application.board_history import GetSealSeries
from app.marketdata.application.get_snapshot import GetSectorMembers
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import page_fact


class _Member:
    def __init__(self, code: str) -> None:
        self._code = code

    def to_payload(self) -> dict:
        return {"code": self._code, "name": f"股票{self._code}", "price": "10.00"}


class _SnapshotPort:
    def __init__(self, members: list[_Member]) -> None:
        self._members = members
        self.calls: list[str] = []

    async def get_sector_members(self, sector_code: str):
        self.calls.append(sector_code)
        return self._members


class _Repo:
    def __init__(self, meta: dict | None) -> None:
        self._meta = meta

    async def sector_meta_row(self, board_code: str):
        return self._meta


def _scope(*, meta: dict | None = None, series: dict | None = None):
    repo = _Repo(meta)
    if series is not None:
        repo.seal_series = _series_fn(series)  # type: ignore[attr-defined]

    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def _series_fn(series: dict):
    async def _call(code: str, *, trade_date=None, days: int = 5):
        return series

    return _call


def test_sector_members_lists_gap_fields_and_paginates():
    port = _SnapshotPort([_Member(f"60000{i}") for i in range(3)])
    result = asyncio.run(
        GetSectorMembers(port, _scope(meta={"board_name": "半导体", "kind": "concept"})).execute(
            " bk1036 "
        )
    )
    assert port.calls == ["BK1036"]  # 代码统一大写后再打上游
    assert result.fact is not None
    assert result.fact["sector_code"] == "BK1036"
    assert result.fact["sector_name"] == "半导体"
    assert result.fact["count"] == 3
    # 上游不给的字段必须显式声明成缺口，并指明该去哪拿
    assert set(result.fact["gap_fields"]) == {
        "seal_amount",
        "board_count",
        "first_limit_time",
        "float_cap",
        "weight",
    }
    page = page_fact(dict(result.fact), key="members", page=2, page_size=2)
    assert page["count"] == 3
    assert [row["code"] for row in page["members"]] == ["600002"]
    assert page["pagination"]["total_pages"] == 2


def test_sector_members_kind_mismatch_is_rejected():
    port = _SnapshotPort([_Member("600000")])
    usecase = GetSectorMembers(port, _scope(meta={"board_name": "半导体", "kind": "concept"}))
    with pytest.raises(InvalidArgument) as exc:
        asyncio.run(usecase.execute("BK1036", kind="industry"))
    assert exc.value.code == "invalid_argument.sector_kind_mismatch"
    assert port.calls == []  # 校验失败不打上游


def test_sector_members_kind_without_local_meta_only_notes():
    port = _SnapshotPort([_Member("600000")])
    result = asyncio.run(
        GetSectorMembers(port, _scope(meta=None)).execute("BK9999", kind="industry")
    )
    assert result.fact is not None
    assert result.fact["kind"] == "industry"
    assert any("kind 未校验" in note for note in result.extra["notes"])


def test_sector_members_rejects_unknown_kind():
    usecase = GetSectorMembers(_SnapshotPort([]), _scope())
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
    result = asyncio.run(GetSealSeries(_scope(series=series)).execute("002199"))
    assert result.fact is None
    assert "seal_series.empty" in result.gap
    assert any("10:00/11:00/14:30/15:00" in note for note in result.extra["notes"])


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
    result = asyncio.run(
        GetSealSeries(_scope(series=series)).execute("002199", trade_date=date(2026, 11, 21))
    )
    assert result.fact is not None
    assert result.fact["code"] == "002199"
    assert result.fact["slots"][0]["seal_ratio"] == 0.052


def test_seal_series_rejects_bad_code():
    usecase = GetSealSeries(_scope(series={"slots": []}))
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

    asyncio.run(mcp_server.resolve_code_get("东晶电子"))
    assert calls[-1].path == "/api/v1/market/resolve"
    assert calls[-1].kwargs["params"] == {"q": "东晶电子", "limit": 5}

    asyncio.run(mcp_server.seal_snapshot_get("002199", trade_date=date(2026, 11, 21), days=3))
    assert calls[-1].path == "/api/v1/market/seal-snapshot/002199"
    assert calls[-1].kwargs["params"] == {"days": 3, "trade_date": "2026-11-21"}
