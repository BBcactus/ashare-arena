"""拼音搜索：全拼/首字母命中、精确优先、limit 截断与空结果口径（纯内存）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

from app.marketdata.application.search import ResolveCode, SearchMarket
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pinyin import pinyin_of


class _Repo:
    def __init__(self) -> None:
        self.stocks = [
            {"code": "002519", "name": "银河电子", "board": "主板", "is_st": False,
             "name_pinyin": "yinhedianzi", "name_initials": "yhdz"},
            {"code": "600000", "name": "浦发银行", "board": "主板", "is_st": False,
             "name_pinyin": "pufayinhang", "name_initials": "pfyh"},
            {"code": "000806", "name": "银河退", "board": "主板", "is_st": False,
             "name_pinyin": "yinhetui", "name_initials": "yht"},
        ]
        self.sectors = [
            {"board_code": "BK1036", "board_name": "半导体", "kind": "concept",
             "name_initials": "bdt", "change_pct": Decimal("0.0212"),
             "main_net": Decimal("123456.0"), "trade_date": "2026-11-20"},
        ]

    async def search_securities(self, q: str, limit: int = 20):
        kw = q.lower()
        hits = [
            row for row in self.stocks
            if kw in row["code"] or kw in row["name"].lower()
            or kw in row["name_pinyin"] or kw in row["name_initials"]
        ]
        hits.sort(key=lambda r: 0 if r["code"] == kw else 1 if r["name"] == q else 2)
        return hits[:limit]

    async def search_sectors(self, q: str, *, kind=None, limit=10):
        kw = q.lower()
        return [row for row in self.sectors if kw in row["name_initials"]][:limit]


@dataclass
class _Quote:
    code: str
    price: Decimal | None
    change_pct: Decimal | None


class _Quotes:
    async def get_quotes(self, codes):
        return {code: _Quote(code, Decimal("10.70"), Decimal("0.0123")) for code in codes}


def _scope(repo: _Repo):
    @asynccontextmanager
    async def _cm():
        yield repo

    return _cm


def test_pinyin_of():
    assert pinyin_of("银河电子") == ("yinhedianzi", "yhdz")
    assert pinyin_of("*ST海航") == ("sthaihang", "sthh")
    assert pinyin_of("") == ("", "")


def test_search_by_initials():
    result = asyncio.run(SearchMarket(_scope(_Repo()), _Quotes()).execute("yhdz"))
    assert result.fact is not None
    assert [row["code"] for row in result.fact["stocks"]] == ["002519"]
    assert result.fact["stocks"][0]["price"] == "10.70"


def test_search_merges_sectors():
    result = asyncio.run(SearchMarket(_scope(_Repo()), _Quotes()).execute("bdt"))
    assert result.fact is not None
    assert result.fact["stocks"] == []
    assert result.fact["sectors"][0]["sector_code"] == "BK1036"
    assert result.fact["sectors"][0]["change_pct"] == "0.0212"


def test_empty_query_rejected_and_no_hit_gap():
    usecase = SearchMarket(_scope(_Repo()), None)
    try:
        asyncio.run(usecase.execute("  "))
    except InvalidArgument:
        pass
    else:  # pragma: no cover
        raise AssertionError("空查询应抛 InvalidArgument")
    result = asyncio.run(usecase.execute("zzzz"))
    assert result.fact is None
    assert "search.empty" in result.gap


def test_limit_is_capped():
    usecase = SearchMarket(_scope(_Repo()), None)
    try:
        asyncio.run(usecase.execute("yh", limit=99))
    except InvalidArgument:
        pass
    else:  # pragma: no cover
        raise AssertionError("limit 上限 50")


# ---------------------------------------------------------------- 名称→代码解析（item 152）
def test_resolve_code_by_name_returns_candidates():
    result = asyncio.run(ResolveCode(_scope(_Repo()), _Quotes()).execute("银河电子"))
    assert result.fact is not None
    assert result.fact["count"] == 1
    assert result.fact["exact"] is True
    assert result.fact["ambiguous"] is False
    assert result.fact["resolved"]["code"] == "002519"
    assert result.fact["candidates"][0]["exchange"] == "SZ"
    assert result.fact["candidates"][0]["price"] == "10.70"


def test_resolve_code_ambiguous_does_not_guess():
    result = asyncio.run(ResolveCode(_scope(_Repo()), None).execute("银河"))
    assert result.fact is not None
    assert [row["code"] for row in result.fact["candidates"]] == ["002519", "000806"]
    assert result.fact["exact"] is False
    assert result.fact["ambiguous"] is True
    assert result.fact["resolved"] is None


def test_resolve_code_empty_and_miss():
    usecase = ResolveCode(_scope(_Repo()), None)
    try:
        asyncio.run(usecase.execute("   "))
    except InvalidArgument:
        pass
    else:  # pragma: no cover
        raise AssertionError("空 q 应抛 InvalidArgument")
    result = asyncio.run(usecase.execute("zzzz"))
    assert result.fact is None
    assert "resolve.not_found" in result.gap
