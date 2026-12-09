"""候选池用例单测：编排、覆盖写、缺数据 gap、角色过滤/详情（不连库）。"""
from __future__ import annotations

from datetime import date, time
from typing import Any

import pytest

from app.analysis.application.scoring import (
    CandidateSource,
    GetCandidateDetail,
    GetCandidates,
    RefreshCandidates,
)
from app.shared.kernel.errors import InvalidArgument, NotFound

DAY = date(2026, 11, 21)


def _item(code: str, score: float, role: str = "跟风", board: int = 2) -> dict[str, Any]:
    return {
        "code": code,
        "name": f"股票{code}",
        "role": role,
        "score": score,
        "board_count": board,
        "sector": "AI",
        "sector_zt": 5,
        "concept": "机器人概念",
        "concept_zt": 60,
        "concepts": [{"board_code": "BK1090", "board_name": "机器人概念", "hits": 60}],
        "seal_pct": 0.04,
        "seal_amount": 1.5e8,
        "break_count": 0,
        "turnover": 0.09,
        "float_cap": 40e8,
        "first_seal": time(9, 35),
        "uniboard": False,
        "dims": {"concept": 14.0, "industry": 4.0},
        "reasons": ["测试"],
        "engine_version": "v6",
    }


class FakeSource:
    def __init__(self, source: CandidateSource | None) -> None:
        self._source = source
        self.calls: list[date] = []

    async def load(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> CandidateSource | None:
        self.calls.append(trade_date)
        return self._source


class FakeRepository:
    def __init__(self, items: list[dict[str, Any]] | None = None, scored_at=None) -> None:
        self.items = items or []
        self.replaced: list[tuple[date, list[dict[str, Any]]]] = []
        self.committed = 0
        self._scored_at = scored_at

    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int:
        self.replaced.append((trade_date, items))
        self.items = items
        return len(items)

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]:
        found = [item for item in self.items if role is None or item["role"] == role]
        return sorted(found, key=lambda item: (-item["score"], item["code"]))

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None:
        return next((item for item in self.items if item["code"] == code), None)

    async def latest_trade_date(self) -> date | None:
        return DAY if self.items else None

    async def scored_at(self, trade_date: date):
        return self._scored_at

    async def commit(self) -> None:
        self.committed += 1


def _source(max_board: int = 3) -> CandidateSource:
    return CandidateSource(
        max_board=max_board,
        sector_counts={"AI": 5},
        concept_counts={"BK1090": 60},
        rows=[
            {
                "code": "600001",
                "name": "主板龙",
                "board_count": 3,
                "first_seal": time(9, 31),
                "seal_amount": 2e8,
                "seal_ratio": 0.06,
                "float_cap": 50e8,
                "break_count": 0,
                "turnover_pct": 0.10,
                "sector": "AI",
                "concepts": [
                    {"board_code": "BK1090", "board_name": "机器人概念", "hits": 60}
                ],
                "main_pct": 0.10,
            },
            {
                "code": "300001",
                "name": "创业板",
                "board_count": 3,
                "first_seal": time(9, 31),
                "seal_amount": 2e8,
                "seal_ratio": 0.06,
                "float_cap": 50e8,
                "break_count": 0,
                "turnover_pct": 0.10,
                "sector": "AI",
                "concepts": [
                    {"board_code": "BK1090", "board_name": "机器人概念", "hits": 60}
                ],
                "main_pct": 0.10,
            },
        ],
    )


@pytest.mark.asyncio
async def test_refresh_scores_and_replaces_day():
    repo = FakeRepository()
    use_case = RefreshCandidates(FakeSource(_source()), repo)

    result = await use_case.execute(DAY)

    assert result["scored"] == 1  # 创业板被过滤
    assert result["saved"] == 1
    assert result["gap"] is None
    assert repo.committed == 1
    day, items = repo.replaced[0]
    assert day == DAY
    assert items[0]["code"] == "600001"
    assert items[0]["role"] == "真龙"
    assert items[0]["engine_version"] == "v6"


@pytest.mark.asyncio
async def test_refresh_without_emotion_data_writes_nothing():
    repo = FakeRepository()
    use_case = RefreshCandidates(FakeSource(None), repo)

    result = await use_case.execute(DAY)

    assert result["scored"] == 0
    assert result["saved"] == 0
    assert result["gap"]
    assert repo.replaced == []
    assert repo.committed == 0


@pytest.mark.asyncio
async def test_get_candidates_defaults_to_latest_and_sorts():
    repo = FakeRepository([_item("600001", 70.0, "真龙", 3), _item("600002", 90.0)])
    result = await GetCandidates(repo).execute()

    assert result.ok
    assert result.fact["trade_date"] == DAY.isoformat()
    assert [item["code"] for item in result.fact["items"]] == ["600002", "600001"]
    assert result.fact["count"] == 2


@pytest.mark.asyncio
async def test_get_candidates_role_filter():
    repo = FakeRepository([_item("600001", 70.0, "真龙", 3), _item("600002", 90.0)])
    result = await GetCandidates(repo).execute(DAY, role="真龙")

    assert result.ok
    assert [item["code"] for item in result.fact["items"]] == ["600001"]


@pytest.mark.asyncio
async def test_get_candidates_unknown_role_rejected():
    with pytest.raises(InvalidArgument):
        await GetCandidates(FakeRepository()).execute(DAY, role="龙头")


@pytest.mark.asyncio
async def test_get_candidates_empty_returns_gap():
    result = await GetCandidates(FakeRepository()).execute(DAY)
    assert not result.ok
    assert "无候选池数据" in result.gap


@pytest.mark.asyncio
async def test_get_candidate_detail_and_not_found():
    repo = FakeRepository([_item("600001", 70.0)])
    result = await GetCandidateDetail(repo).execute("600001")
    assert result.ok
    assert result.fact["code"] == "600001"
    assert result.fact["dims"] == {"concept": 14.0, "industry": 4.0}

    with pytest.raises(NotFound):
        await GetCandidateDetail(repo).execute("600999")
