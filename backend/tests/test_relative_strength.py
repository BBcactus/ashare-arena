"""个股相对强度 RS 的口径、边界与接口契约（item 176）。

三层：

1. **纯函数**：收益/等权/超额/分位/位次/一级行业判定——不碰库，口径的唯一防线；
2. **用例**：用假 port 造一个 5 只票的小市场，覆盖「板块基准剔除停牌成员」「无行业归属」
   「新股不足窗口」「停牌股按自己最后交易日算」「板块限定」这些边界；
3. **接口契约**：真 app + 真库（`conftest.api_client`，无库自动 skip），守住路由顺序、
   分页信封与未知参数 422。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest

from app.marketdata.application.relative_strength import (
    GetRelativeStrength,
    GetRelativeStrengthRanking,
)
from app.marketdata.domain.relative_strength import (
    WindowCloses,
    WindowClosesSnapshot,
    equal_weight_return,
    excess_return,
    normalize_windows,
    percentile_ranks,
    period_return,
    pick_primary_board,
    rank_positions,
)
from app.shared.kernel.errors import InvalidArgument, NotFound

module_loop = pytest.mark.asyncio(loop_scope="session")
#: 依赖真库行情数据；CI 空库时由 tests/conftest.py 统一 skip。
env_data = pytest.mark.env_data

T0 = date(2026, 11, 24)
ANCHOR20 = date(2026, 10, 27)
# 停牌股自己的时间轴：最后一根 11-20，往回数第 20 个交易日 10-23
STALE_T0 = date(2026, 11, 20)
STALE_ANCHOR20 = date(2026, 10, 23)
CN = timezone(timedelta(hours=8))
INGESTED = datetime(2026, 11, 24, 15, 10, tzinfo=CN)
_NUMBER = re.compile(r"-?\d+\.\d+")


# ---------------------------------------------------------------- 纯函数


def test_period_return_is_ratio_and_quantized() -> None:
    assert period_return(Decimal(110), Decimal(100)) == Decimal("0.1000")
    assert period_return(Decimal(90), Decimal(100)) == Decimal("-0.1000")
    # 四舍五入到 1bp，与 kline_daily.change_pct 同口径
    assert period_return(Decimal("100.013"), Decimal(100)) == Decimal("0.0001")


def test_period_return_missing_inputs_are_none_not_zero() -> None:
    assert period_return(None, Decimal(100)) is None
    assert period_return(Decimal(100), None) is None
    assert period_return(Decimal(100), Decimal(0)) is None


def test_equal_weight_skips_missing_members() -> None:
    # 停牌/窗口不足的成员不参与平均：按 0 摊进去会把板块涨幅稀释掉
    assert equal_weight_return([Decimal("0.10"), None, Decimal("0.20")]) == Decimal("0.1500")
    assert equal_weight_return([None, None]) is None


def test_excess_return_needs_both_sides() -> None:
    assert excess_return(Decimal("0.12"), Decimal("0.05")) == Decimal("0.0700")
    assert excess_return(None, Decimal("0.05")) is None
    assert excess_return(Decimal("0.12"), None) is None


def test_percentile_and_rank_follow_empirical_cdf() -> None:
    values = {"A": Decimal("0.03"), "B": Decimal("0.13"), "C": Decimal("-0.17"), "D": None}
    assert percentile_ranks(values) == {
        "A": Decimal("0.6667"),
        "B": Decimal("1.0000"),
        "C": Decimal("0.3333"),
    }
    assert rank_positions(values) == {"B": 1, "A": 2, "C": 3}


def test_primary_board_prefers_biggest_industry() -> None:
    sizes = {"BK100": 42, "BK101": 9, "BK102": 42}
    # 成分数最多的一级行业；并列取 board_code 升序（结果稳定，不吃上游顺序）
    assert pick_primary_board(["BK101", "BK102", "BK100"], sizes) == "BK100"
    assert pick_primary_board([], sizes) is None


def test_normalize_windows_rejects_out_of_range() -> None:
    assert normalize_windows([60, 20, 20]) == (60, 20)
    with pytest.raises(ValueError):
        normalize_windows([0])
    with pytest.raises(ValueError):
        normalize_windows([251])


# ---------------------------------------------------------------- 用例（假 port）


def _row(
    code: str,
    close: str | None,
    anchor: str | None,
    *,
    name: str | None = None,
) -> WindowCloses:
    return WindowCloses(
        code=code,
        name=name or f"股票{code}",
        close_now=Decimal(close) if close else Decimal(0),
        trade_date=T0,
        ingested_at=INGESTED,
        closes={20: Decimal(anchor) if anchor else None},
    )


class FakePort:
    """5 只票的小市场：A 在大小两个行业里、D 无锚点、E 无行业归属、F 当日停牌。"""

    def __init__(self) -> None:
        self.snapshot = WindowClosesSnapshot(
            trade_date=T0,
            anchors={20: ANCHOR20},
            rows=[
                _row("A", "110", "100"),
                _row("B", "120", "100"),
                _row("C", "90", "100"),
                _row("D", "80", None),
                _row("E", "105", "100"),
            ],
        )
        self.memberships = [
            {"code": "A", "board_code": "BK100", "board_name": "行业一"},
            {"code": "B", "board_code": "BK100", "board_name": "行业一"},
            {"code": "C", "board_code": "BK100", "board_name": "行业一"},
            {"code": "D", "board_code": "BK100", "board_name": "行业一"},
            {"code": "F", "board_code": "BK100", "board_name": "行业一"},
            # A 最细的行业只有它自己：不许选中（否则基准=自己，RS 恒 0）
            {"code": "A", "board_code": "BK900", "board_name": "细分三"},
        ]
        self.members = {
            "BK100": ["A", "B", "C", "D", "F"],
            "BK900": ["A"],
        }
        self.index = WindowClosesSnapshot(
            trade_date=T0,
            anchors={20: ANCHOR20},
            rows=[
                WindowCloses(
                    code="hs300",
                    name="沪深300",
                    close_now=Decimal(120),
                    trade_date=T0,
                    ingested_at=INGESTED,
                    closes={20: Decimal(100)},
                )
            ],
        )
        self.stale_rows = {
            # F 当日停牌：它自己的最后一根在 11-20，锚点按它自己的交易日前推
            "F": WindowCloses(
                code="F",
                name="股票F",
                close_now=Decimal(50),
                trade_date=STALE_T0,
                ingested_at=INGESTED,
                closes={20: Decimal(40)},
            ),
        }

    async def market_window_closes(self, windows: Sequence[int]) -> WindowClosesSnapshot:
        return self.snapshot

    async def stock_window_closes(self, code: str, windows: Sequence[int]):
        row = self.stale_rows.get(code)
        if row is None:
            return None
        return WindowClosesSnapshot(
            trade_date=row.trade_date, anchors={20: STALE_ANCHOR20}, rows=[row]
        )

    async def index_window_closes(self, code: str, windows: Sequence[int]):
        return self.index if code == "hs300" else None

    async def industry_memberships(self) -> list[dict[str, str]]:
        return self.memberships

    async def sector_meta_row(self, board_code: str) -> dict[str, str] | None:
        names = {"BK100": "行业一", "BK900": "细分三"}
        if board_code not in names:
            return None
        return {"board_code": board_code, "board_name": names[board_code], "kind": "industry"}

    async def sector_member_codes(self, board_code: str) -> list[str]:
        return self.members.get(board_code, [])


@pytest.fixture
def port() -> FakePort:
    return FakePort()


def _plain(value: Any) -> Any:
    """`to_dict()` 把 Decimal 序列化成字符串；还原成 Decimal 再断言口径。

    只认「带小数点」的数字串：股票代码 `600519`、日期 `2026-11-24` 保持字符串，
    不然 `code == "600519"` 这种断言会被悄悄改写。
    """
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item) for item in value]
    if isinstance(value, str) and _NUMBER.fullmatch(value):
        return Decimal(value)
    return value


def _fact(result: Any) -> dict:
    return _plain(result.to_dict()["fact"])


@module_loop
async def test_single_stock_uses_index_benchmark(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("A", window=20, benchmark="hs300")
    fact = _fact(result)
    assert fact["stock_return"] == Decimal("0.1000")
    assert fact["benchmark_return"] == Decimal("0.2000")
    assert fact["rs"] == Decimal("-0.1000")
    assert fact["benchmark_label"] == "沪深300"
    assert fact["population"] == 4  # A/B/C/E 有 RS，D 窗口不足
    assert fact["stale"] is False


@module_loop
async def test_sector_benchmark_picks_top_level_industry_and_skips_suspended(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("A", window=20, benchmark="sector")
    fact = _fact(result)
    # A 同时属于 BK100（4 只有效样本 + F 停牌）和 BK900（只有自己）：选 BK100
    assert fact["sector_code"] == "BK100"
    assert fact["sector_name"] == "行业一"
    # BK100 等权 = mean(A 10%, B 20%, C -10%)；D 无锚点、F 当日没成交 → 只计数不摊 0
    assert fact["benchmark_return"] == Decimal("0.0667")
    assert fact["benchmark_sample"] == 3
    assert fact["benchmark_missing"] == 2
    assert fact["rs"] == Decimal("0.0333")


@module_loop
async def test_rank_and_percentile_are_relative_to_universe(port: FakePort) -> None:
    use_case = GetRelativeStrength(port)
    best = _fact(await use_case.execute("B", window=20, benchmark="sector"))
    worst = _fact(await use_case.execute("C", window=20, benchmark="sector"))
    assert best["rank"] == 1
    assert best["rs_percentile"] == Decimal("1.0000")
    assert worst["rank"] == 3
    assert worst["rs_percentile"] == Decimal("0.3333")


@module_loop
async def test_insufficient_history_reports_gap_not_zero(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("D", window=20, benchmark="sector")
    fact = _fact(result)
    assert fact["rs"] is None
    assert fact["rank"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.insufficient_history")


@module_loop
async def test_stock_without_industry_has_no_sector_benchmark(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("E", window=20, benchmark="sector")
    fact = _fact(result)
    assert fact["sector_code"] is None
    assert fact["benchmark_return"] is None
    assert fact["rs"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.no_benchmark")
    # 换个基准就有数了：指数不需要行业归属
    index_fact = _fact(await GetRelativeStrength(port).execute("E", window=20, benchmark="hs300"))
    assert index_fact["rs"] == Decimal("-0.1500")


@module_loop
async def test_suspended_stock_uses_its_last_bar(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("F", window=20, benchmark="sector")
    fact = _fact(result)
    assert fact["stale"] is True
    assert fact["stock_return"] == Decimal("0.2500")
    # 时间轴是它自己的：11-20 的收盘 / 10-23 的锚点，不是全市场的 11-24 / 10-27
    assert fact["trade_date"] == STALE_T0.isoformat()
    assert fact["anchor_date"] == STALE_ANCHOR20.isoformat()
    assert fact["benchmark_return"] == Decimal("0.0667")
    assert fact["rs"] == Decimal("0.1833")
    assert fact["rank"] is None and fact["rs_percentile"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.stale")


@module_loop
async def test_unknown_code_is_missing(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("ZZZ", window=20, benchmark="hs300")
    assert result.to_dict()["fact"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.no_data")


@module_loop
async def test_short_calendar_reports_insufficient_history(port: FakePort) -> None:
    result = await GetRelativeStrength(port).execute("A", window=60, benchmark="hs300")
    assert result.to_dict()["fact"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.insufficient_history")


@module_loop
async def test_explicit_sector_limits_and_validates(port: FakePort) -> None:
    use_case = GetRelativeStrength(port)
    fact = _fact(await use_case.execute("A", window=20, benchmark="sector", sector="BK900"))
    assert fact["sector_code"] == "BK900"
    # 指定板块时基准就是该板块等权，不再按「成分最多」挑
    assert fact["benchmark_return"] == Decimal("0.1000")
    with pytest.raises(InvalidArgument):
        await use_case.execute("B", window=20, benchmark="sector", sector="BK900")
    with pytest.raises(NotFound):
        await use_case.execute("A", window=20, benchmark="sector", sector="BK404")


@module_loop
async def test_ranking_sorts_nulls_last_and_rank_is_direction_independent(port: FakePort) -> None:
    use_case = GetRelativeStrengthRanking(port)
    desc = _fact(await use_case.execute(window=20, benchmark="sector"))
    assert [item["code"] for item in desc["items"]] == ["B", "A", "C", "D", "E"]
    assert desc["universe_count"] == 5
    assert desc["valid_count"] == 3
    assert desc["missing_count"] == 2
    assert [item["rank"] for item in desc["items"][:3]] == [1, 2, 3]
    assert desc["items"][3]["rs"] is None

    asc = _fact(await use_case.execute(window=20, benchmark="sector", direction="asc"))
    assert [item["code"] for item in asc["items"]] == ["C", "A", "B", "D", "E"]
    # 位次永远按 RS 降序，与列表方向无关
    assert [item["rank"] for item in asc["items"][:3]] == [3, 2, 1]


@module_loop
async def test_ranking_limited_to_sector(port: FakePort) -> None:
    fact = _fact(await GetRelativeStrengthRanking(port).execute(window=20, benchmark="sector", sector="BK900"))
    assert [item["code"] for item in fact["items"]] == ["A"]
    assert fact["valid_count"] == 1
    assert fact["sector_name"] == "细分三"


@module_loop
async def test_ranking_rejects_bad_arguments(port: FakePort) -> None:
    use_case = GetRelativeStrengthRanking(port)
    with pytest.raises(InvalidArgument):
        await use_case.execute(window=0)
    with pytest.raises(InvalidArgument):
        await use_case.execute(window=20, benchmark="csi300")
    with pytest.raises(InvalidArgument):
        await use_case.execute(window=20, direction="up")


@module_loop
async def test_ranking_without_anchor_reports_gap(port: FakePort) -> None:
    result = await GetRelativeStrengthRanking(port).execute(window=60)
    assert result.to_dict()["fact"] is None
    assert result.to_dict()["gap"].startswith("relative_strength.insufficient_history")


# ---------------------------------------------------------------- 接口契约（真库）

ENDPOINT = "/api/v1/market/relative-strength"


@module_loop
@env_data
async def test_api_single_stock_contract(api_client) -> None:
    response = await api_client.get(
        f"{ENDPOINT}/600519", params={"window": 20, "benchmark": "hs300"}
    )
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["gap"] is None, payload
    fact = payload["fact"]
    assert fact["code"] == "600519"
    assert fact["window"] == 20
    assert fact["benchmark"] == "hs300"
    assert isinstance(fact["stock_return"], str), "Decimal 必须序列化成字符串"
    assert isinstance(fact["rs"], str)
    assert fact["population"] > 1000, "分位要相对全市场，样本不该是几只"
    assert 1 <= fact["rank"] <= fact["population"]
    assert payload["as_of"]


@module_loop
@env_data
async def test_api_ranking_envelope_and_order(api_client) -> None:
    response = await api_client.get(
        "/api/v1/market/relative-strength-ranking",
        params={"window": 20, "benchmark": "hs300", "page": 1, "page_size": 10},
    )
    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert len(fact["items"]) == 10
    # 标准信封：count == pagination.total == 榜单行数（含无 RS 的沉底行）
    assert fact["count"] == fact["pagination"]["total"] == fact["universe_count"]
    assert fact["valid_count"] <= fact["count"]
    assert fact["truncated"] is True
    values = [Decimal(item["rs"]) for item in fact["items"]]
    assert values == sorted(values, reverse=True)
    assert [item["rank"] for item in fact["items"]] == list(range(1, 11))


@module_loop
@env_data
async def test_api_sector_benchmark_contract(api_client) -> None:
    response = await api_client.get(
        "/api/v1/market/relative-strength/600519",
        params={"window": 20, "benchmark": "sector"},
    )
    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    assert fact["benchmark"] == "sector"
    assert fact["sector_code"], "白酒龙头应当有行业归属"
    assert fact["benchmark_sample"] and fact["benchmark_sample"] > 0


@module_loop
async def test_api_rejects_unknown_and_invalid_params(api_client) -> None:
    unknown = await api_client.get(f"{ENDPOINT}/600519", params={"limit": 5})
    assert unknown.status_code == 422
    assert "limit" in unknown.text
    bad_benchmark = await api_client.get(
        f"{ENDPOINT}/600519", params={"benchmark": "csi300"}
    )
    assert bad_benchmark.status_code == 422
    bad_window = await api_client.get(f"{ENDPOINT}/600519", params={"window": 0})
    assert bad_window.status_code == 422
