"""P4b 板块成分等价源契约：新浪行业（JSON）+ 同花顺概念（HTML）+ 代码体系边界。

验收口径（`docs/design/marketdata-multisource-architecture.md` §7 P4）：
把其它源全禁用、只留新浪/同花顺，`SECTOR_MEMBERS` 仍能走通完整链路
（目录 → 构建 → 适配器 → 路由）；未声明的入参（非 `new_*` / 非 `881xxx`·`30xxxx`）
必须 `SourceNotApplicable`，不得静默返回空列表。

板块代码（调研 §0.1.3）：东财 `BKxxxx` 与新浪 `new_*`、同花顺 `881xxx`/`30xxxx`
是**互不兼容**的命名空间，只经 `sector_code_map.json` 按名称对齐。
"""

from __future__ import annotations

import json
from decimal import Decimal

import httpx
import pytest

from app.marketdata.application.source_router import RouteSelector, SourceRouter
from app.marketdata.domain.source_catalog import (
    BuiltinSourceCatalog,
    capability_spec,
    supports_capability,
)
from app.marketdata.domain.source_health import InMemorySourceHealthStore
from app.marketdata.infrastructure.sina_sector_members import (
    SinaSectorMemberAdapter,
    parse_sina_members,
    resolve_sina_node,
)
from app.marketdata.infrastructure.ths_sector_members import (
    ThsSectorMemberAdapter,
    amount_yuan,
    parse_list,
    parse_members,
    parse_page_count,
    resolve_ths_code,
)
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import DataUnavailable, SourceNotApplicable

SECTOR_MEMBERS = DataCapability.SECTOR_MEMBERS

#: 真实响应形状（2026-12-02 实测 `node=new_blhy`）。
_SINA_ROW = {
    "symbol": "sh600176",
    "code": "600176",
    "name": "中国巨石",
    "trade": "26.900",
    "pricechange": "0.400",
    "changepercent": "1.509",
    "buy": "26.890",
    "sell": "26.900",
    "settlement": "26.500",
    "open": "26.510",
    "high": "27.200",
    "low": "26.400",
    "volume": 13267383,
    "amount": "357973353.000",
    "ticktime": "15:00:00",
    "per": 18.42,
    "pb": 2.31,
    "mktcap": 1024000.0,
    "nmc": 980000.0,
    "turnoverratio": "1.510",
}
_SINA_SECTOR_FLOW = (
    'var S_Finance_bankuai_sinaindustry = {"new_blhy":'
    '"new_blhy,玻璃行业,19,12.52,-0.18,-1.469,439409034,5743071909,sh600176,1.509,26.900,0.400,中国巨石"};'
)


def _ths_row(
    code: str = "600176",
    name: str = "中国巨石",
    *,
    price: str = "26.90",
    change_pct: str = "1.51",
    turnover: str = "1.51",
    amount: str = "3.83亿",
) -> list[str]:
    """同花顺详情页表格行（14 列：序号 / 代码 / 名称 / 现价 / 涨跌幅 / 涨跌 / 涨速 /
    换手 / 量比 / 振幅 / 成交额 / 流通股 / 流通市值 / 市盈率）。"""
    return [
        "1",
        code,
        name,
        price,
        change_pct,
        "0.40",
        "0.05",
        turnover,
        "0.88",
        "3.02",
        amount,
        "30.2亿",
        "820.5亿",
        "18.42",
    ]


def _ths_page(rows: list[list[str]], *, page: int = 1, pages: int = 1) -> str:
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (
        "<html><body><table><tbody>"
        f"{body}"
        "</tbody></table>"
        f'<span class="page_info">{page}/{pages}</span>'
        "</body></html>"
    )


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _router(ports: dict[str, object]) -> SourceRouter:
    health = InMemorySourceHealthStore(failure_threshold=3, cooldown_seconds=60.0)
    selector = RouteSelector(
        BuiltinSourceCatalog(),
        health,
        lambda name, capability: ports.get(name),
        ttl_seconds=0.0,
        min_dwell_seconds=0.0,
        enabled_capabilities={SECTOR_MEMBERS},
    )
    return SourceRouter(selector, health)


# ---- 新浪行业（JSON）


def test_sina_units_are_yuan_and_percent_ratios() -> None:
    """`trade` 原始价、`changepercent`/`turnoverratio` 百分数、`amount` 元。"""
    members = parse_sina_members(json.dumps([_SINA_ROW]), sector_code="new_blhy")

    assert len(members) == 1
    member = members[0]
    assert member.sector_code == "new_blhy"
    assert member.code == "600176"
    assert member.name == "中国巨石"
    assert member.price == Decimal("26.900")
    assert member.change_pct == Decimal("0.0151")
    assert member.turnover_pct == Decimal("0.0151")
    assert member.amount == Decimal("357973353.000")


def test_sina_symbol_only_row_still_normalizes() -> None:
    row = {key: value for key, value in _SINA_ROW.items() if key != "code"}
    members = parse_sina_members(json.dumps([row]), sector_code="new_blhy")

    assert members[0].code == "600176"


def test_sina_null_payload_is_unavailable() -> None:
    with pytest.raises(DataUnavailable):
        parse_sina_members("null", sector_code="new_blhy")
    with pytest.raises(DataUnavailable):
        parse_sina_members("", sector_code="new_blhy")


def test_sina_resolves_bk_through_mapping() -> None:
    """东财 `BK0428`（电力）经映射表找到新浪 `new_dlhy`（电力行业）。"""
    assert resolve_sina_node("new_blhy") == "new_blhy"
    assert resolve_sina_node("BK0428") == "new_dlhy"


def test_sina_unmapped_or_foreign_code_is_not_applicable() -> None:
    """`BK0475` 只映射到同花顺（新浪没有银行Ⅱ）→ 让路由换源，不返回空。"""
    with pytest.raises(SourceNotApplicable):
        resolve_sina_node("BK0475")
    with pytest.raises(SourceNotApplicable):
        resolve_sina_node("600000")


@pytest.mark.asyncio
async def test_sina_members_hit_node_and_paginate() -> None:
    first = [{**_SINA_ROW, "code": f"{index:06d}"} for index in range(100)]
    pages = {1: json.dumps(first), 2: json.dumps([_SINA_ROW])}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["num"] == "100"
        assert request.url.params["sort"] == "symbol"
        assert request.url.params["node"] == "new_blhy"
        page = int(request.url.params["page"])
        seen.append(request.url.params["page"])
        return httpx.Response(200, text=pages[page])

    adapter = SinaSectorMemberAdapter(_client(handler), page_delay=0.0)

    members = await adapter.get_sector_members("new_blhy")

    assert seen == ["1", "2"]
    assert len(members) == 101
    assert members[-1].code == "600176"


@pytest.mark.asyncio
async def test_sina_http_error_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    adapter = SinaSectorMemberAdapter(_client(handler))

    with pytest.raises(DataUnavailable):
        await adapter.get_sector_members("new_blhy")


@pytest.mark.asyncio
async def test_sina_sector_flow_delegates_and_rejects_concepts() -> None:
    """探活要一份行业清单；新浪没有概念板块，必须明说不可用。"""
    adapter = SinaSectorMemberAdapter(
        _client(
            lambda request: httpx.Response(
                200, content=_SINA_SECTOR_FLOW.encode("gbk"), headers={"content-type": "text/plain"}
            )
        )
    )

    sectors = await adapter.get_sector_flow("industry")
    assert [sector.sector_code for sector in sectors] == ["new_blhy"]

    with pytest.raises(DataUnavailable):
        await adapter.get_sector_flow("concept")


# ---- 同花顺（HTML）


def test_ths_resolves_bk_and_own_codes() -> None:
    assert resolve_ths_code("881101") == ("industry", "881101")
    assert resolve_ths_code("301558") == ("concept", "301558")
    assert resolve_ths_code("BK0475") == ("industry", "881155")  # 银行Ⅱ → 银行
    assert resolve_ths_code("BK0490") == ("concept", "300082")


def test_ths_unmapped_or_foreign_code_is_not_applicable() -> None:
    with pytest.raises(SourceNotApplicable):
        resolve_ths_code("BK0437")  # 煤炭只映射到新浪
    with pytest.raises(SourceNotApplicable):
        resolve_ths_code("600176")
    with pytest.raises(SourceNotApplicable):
        resolve_ths_code("885611")  # 指数码不是成分页代码


def test_ths_amount_units() -> None:
    """同花顺成交额带「亿 / 万」后缀（调研 §0.1.5 的「亿元」坑）。"""
    assert amount_yuan("3.83亿") == Decimal(383000000)
    assert amount_yuan("4200.5万") == Decimal(42005000)
    assert amount_yuan("1234") == Decimal(1234)
    assert amount_yuan("--") is None
    assert amount_yuan("") is None


def test_ths_parse_members_columns() -> None:
    members = parse_members(_ths_page([_ths_row()]), sector_code="881101")

    assert len(members) == 1
    member = members[0]
    assert member.sector_code == "881101"
    assert member.code == "600176"
    assert member.name == "中国巨石"
    assert member.price == Decimal("26.90")
    assert member.change_pct == Decimal("0.0151")
    assert member.turnover_pct == Decimal("0.0151")
    assert member.amount == Decimal(383000000)


def test_ths_parse_members_skips_short_rows() -> None:
    short = _ths_row()[:6]
    page = _ths_page([short, _ths_row()])

    members = parse_members(page, sector_code="881101")

    assert [member.code for member in members] == ["600176"]


def test_ths_parse_members_without_tbody_is_empty() -> None:
    assert parse_members("<html>验证码</html>", sector_code="881101") == []


def test_ths_page_count() -> None:
    assert parse_page_count(_ths_page([], pages=35)) == 35
    assert parse_page_count("<html>no pager</html>") == 1


def test_ths_parse_list_dedupes() -> None:
    page = (
        '<a href="http://q.10jqka.com.cn/thshy/detail/code/881101/">煤炭</a>'
        '<a href="https://q.10jqka.com.cn/thshy/detail/code/881101/">煤炭</a>'
        '<a href="https://q.10jqka.com.cn/gn/detail/code/301558/">低空经济</a>'
    )

    assert parse_list(page) == [("881101", "煤炭"), ("301558", "低空经济")]


@pytest.mark.asyncio
async def test_ths_members_paginate() -> None:
    pages = {
        # 第一页 URL 末尾是代码，第二页是页码
        "881101": _ths_page([_ths_row()], page=1, pages=2),
        "2": _ths_page([_ths_row(code="600519", name="贵州茅台")], page=2, pages=2),
    }
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Referer"] == "https://q.10jqka.com.cn/"
        page = request.url.path.rstrip("/").split("/")[-1]
        seen.append(page)
        return httpx.Response(200, content=pages[page].encode("gbk"))

    adapter = ThsSectorMemberAdapter(_client(handler), page_delay=0.0)

    members = await adapter.get_sector_members("881101")

    assert [member.code for member in members] == ["600176", "600519"]
    assert seen == ["881101", "2"]


@pytest.mark.asyncio
async def test_ths_members_unparsable_is_unavailable() -> None:
    adapter = ThsSectorMemberAdapter(
        _client(lambda request: httpx.Response(200, content=b"<html>busy</html>"))
    )

    with pytest.raises(DataUnavailable):
        await adapter.get_sector_members("881101")


@pytest.mark.asyncio
async def test_ths_sector_flow_lists_industries_and_concepts() -> None:
    list_page = (
        '<a href="https://q.10jqka.com.cn/thshy/detail/code/881101/">煤炭</a>'
        '<a href="https://q.10jqka.com.cn/thshy/detail/code/881102/">电力</a>'
    )
    adapter = ThsSectorMemberAdapter(
        _client(lambda request: httpx.Response(200, content=list_page.encode("gbk")))
    )

    sectors = await adapter.get_sector_flow("industry")

    assert [sector.sector_name for sector in sectors] == ["煤炭", "电力"]
    assert {sector.kind for sector in sectors} == {"industry"}
    assert all(sector.net_inflow is None for sector in sectors)
    assert all(sector.level["gap"] == "net_inflow_missing" for sector in sectors)

    with pytest.raises(SourceNotApplicable):
        await adapter.get_sector_flow("lhb")


# ---- 目录与路由


@pytest.mark.asyncio
async def test_router_serves_members_with_only_sina_enabled() -> None:
    """P4 验收：只留新浪，行业成分（含东财代码映射）走通完整链路。"""
    adapter = SinaSectorMemberAdapter(
        _client(lambda request: httpx.Response(200, text=json.dumps([_SINA_ROW])))
    )

    members = await _router({"sina": adapter}).call(SECTOR_MEMBERS, "get_sector_members", "BK0428")

    assert [member.code for member in members] == ["600176"]
    assert {member.sector_code for member in members} == {"BK0428"}


@pytest.mark.asyncio
async def test_router_serves_members_with_only_ths_enabled() -> None:
    """P4 验收：只留同花顺，概念成分（东财代码 → 30xxxx 详情页）走通完整链路。"""
    adapter = ThsSectorMemberAdapter(
        _client(lambda request: httpx.Response(200, content=_ths_page([_ths_row()]).encode("gbk"))),
        page_delay=0.0,
    )

    members = await _router({"ths": adapter}).call(SECTOR_MEMBERS, "get_sector_members", "BK0490")

    assert [member.code for member in members] == ["600176"]
    assert {member.sector_code for member in members} == {"BK0490"}


def test_catalog_declares_members_for_both_sources() -> None:
    for source, adapter in (("sina", "SinaSectorMemberAdapter"), ("ths", "ThsSectorMemberAdapter")):
        assert supports_capability(source, SECTOR_MEMBERS)
        declared = capability_spec(source, SECTOR_MEMBERS)
        assert declared is not None
        assert declared.equivalence == "partial"
        assert declared.limitations  # partial 必须写清缺什么
        assert set(declared.methods) == {"get_sector_flow", "get_sector_members"}
        assert declared.adapter is not None
        assert declared.adapter.endswith(f":{adapter}")
