"""GetLhbDetail 画像装饰失败回退：不泄漏分类行、派生列不消失（P15 T2 / item 49 审计 P2-3）。

旧实现 `self._decorator(rows)` 抛错时回退 `[detail.to_payload() for detail in details]`：
- `seats_buy` / `seats_sell` 含 P14 已剔除的投资者分类行（`seat_code=10000128629`）；
- `inst_net` / `north_net` / `active_net` / `normal_net` / `net_ratio` / `top_buy` /
  `top_sell` 全部消失，与 `docs/api-reference.md` 对调用方的承诺不一致。

P15 把「分类行过滤 + 纯派生」（`enrich_lhb_rows` 不传画像数据、无外部 I/O）放到任何
可能失败的画像装饰之前：装饰失败时回退这份已过滤、已派生的 rows，画像字段
（alias/grade/tags、active_net）缺省并在 `notes` 标注；成功路径输出逐字段不变（A/B）。
"""
from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

from app.marketdata.application.get_snapshot import GetLhbDetail
from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.domain.models import LhbDetail, LhbSeat

D = Decimal
DAY = date(2026, 12, 2)
NOW = datetime(2026, 12, 2, 17, 0, tzinfo=UTC)
CATEGORY_CODE = "10000128629"

ALIASES = {"A1": "章盟主"}
PROFILES = {"A1": {"grade": "A", "tags": ["打板"]}}
ACTIVE = {"A1"}


def _seat(
    name: str,
    side: str,
    buy: str | None,
    sell: str | None,
    net: str | None,
    seat_type: str = "normal",
    seat_code: str | None = None,
) -> LhbSeat:
    return LhbSeat(
        name=name,
        side=side,
        buy=None if buy is None else D(buy),
        sell=None if sell is None else D(sell),
        net=None if net is None else D(net),
        seat_type=seat_type,
        seat_code=seat_code,
    )


def _detail() -> LhbDetail:
    """严重异常波动榜形态：两侧都有投资者分类行（P14 应剔除），另有真实席位。"""
    return LhbDetail(
        code="300044",
        name="*ST赛为",
        trade_date=DAY,
        close_price=D("3"),
        change_pct=D("-0.05"),
        turnover_rate=D("0.1"),
        accum_amount=D("200000"),
        net_buy=D("-5042929.00"),
        buy_inst=D("600"),
        sell_inst=D("0"),
        reason="严重异常期间日收盘价格跌幅偏离值累计达到-50%的证券",
        as_of=NOW,
        ingested_at=NOW,
        trade_id="T1",
        seats_buy=(
            _seat("深股通投资者", "buy", "0", "0", "0", "north", CATEGORY_CODE),
            _seat("机构专用", "buy", "600", "0", "600", "inst", "I1"),
            _seat("某游资", "buy", "500", "0", "500", "normal", "A1"),
        ),
        seats_sell=(
            _seat("其他自然人", "sell", "0", "0", "0", "normal", CATEGORY_CODE),
            _seat("某券商", "sell", "0", "200", "-200", "normal", "S1"),
        ),
    )


class _Port:
    def __init__(self, details: list[LhbDetail]) -> None:
        self._details = details

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        return self._details


class _FailingDecorator:
    """模拟画像库不可用：装饰链在查询 alias/grade/tags 时抛错。"""

    async def __call__(self, rows: list[dict]) -> list[dict]:
        raise RuntimeError("席位画像库连接失败")


class _ProfileDecorator:
    """仿 container._decorate_lhb：对（现在已纯派生的）rows 套画像数据。"""

    async def __call__(self, rows: list[dict]) -> list[dict]:
        return enrich_lhb_rows(rows, aliases=ALIASES, active=ACTIVE, profiles=PROFILES)


def _run(details: list[LhbDetail], decorator):
    usecase = GetLhbDetail(_Port(details), None, decorator=decorator)
    return asyncio.run(usecase.execute(trade_date=DAY, now=NOW))


def test_decorator_failure_keeps_filtered_and_derived_rows():
    result = _run([_detail()], _FailingDecorator())
    [row] = result.fact["stocks"]

    # 分类行不得随回退泄漏（与 P14 正常路径同一判据），其余席位保持原序。
    assert [seat["name"] for seat in row["seats_buy"]] == ["机构专用", "某游资"]
    assert [seat["name"] for seat in row["seats_sell"]] == ["某券商"]
    assert all(seat["seat_code"] != CATEGORY_CODE for seat in row["seats_buy"] + row["seats_sell"])

    # 纯派生列仍在：inst/normal 有值；north 只剩分类行、剔除后按「无该类型席位」给 None；
    # active_net 依赖画像数据（活跃席位集合），装饰失败时缺省为 None（不是 0）。
    assert row["inst_net"] == "600"
    assert row["north_net"] is None
    assert row["normal_net"] == "300"
    assert row["active_net"] is None
    assert row["net_ratio"] == "-25.2146"
    assert row["top_buy"]["seat_code"] == "I1"
    assert row["top_sell"]["seat_code"] == "S1"

    # 画像字段缺省：alias=None、grade=None、tags=[]（与无画像席位同形）。
    for seat in row["seats_buy"] + row["seats_sell"]:
        assert seat["alias"] is None
        assert seat["grade"] is None
        assert seat["tags"] == []

    # 不得静默：notes 点名装饰失败与原因。
    assert any(
        "席位画像装饰失败" in note and "席位画像库连接失败" in note
        for note in result.fact["notes"]
    )


def test_normal_path_output_identical_to_direct_enrich():
    """A/B：正常路径（装饰成功）输出与旧链路 `enrich(raw, 画像数据)` 逐字段一致。"""
    details = [_detail()]
    expected = enrich_lhb_rows(
        [detail.to_payload() for detail in details],
        aliases=ALIASES,
        active=ACTIVE,
        profiles=PROFILES,
    )
    result = _run(details, _ProfileDecorator())
    assert result.fact["stocks"] == expected
    assert not any("装饰失败" in note for note in result.fact["notes"])


def test_normal_path_applies_decoration_fields():
    """装饰成功时 alias/grade/tags/active_net 生效（防止回退路径把装饰短路掉）。"""
    result = _run([_detail()], _ProfileDecorator())
    [row] = result.fact["stocks"]
    assert row["active_net"] == "500"
    [youzi] = [seat for seat in row["seats_buy"] if seat["seat_code"] == "A1"]
    assert youzi["alias"] == "章盟主"
    assert youzi["grade"] == "A"
    assert youzi["tags"] == ["打板"]
