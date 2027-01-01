"""龙虎榜席位画像：纯函数口径 + 刷新链路（一次性库）。

纯函数部分不碰数据库，默认全跑；写库用例需要一次性 PG16，设
`ARENA_TEST_WRITE_DB=1` 才启用，避免误写共享开发库：
    $env:DATABASE_URL = "postgresql+asyncpg://.../ashare_arena_s5_test"
    $env:ARENA_TEST_WRITE_DB = "1"
    python -m pytest tests/test_lhb_stats.py -q
"""
from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

import pytest
from sqlalchemy import delete, func, select

from app.marketdata.application.lhb_stats import (
    alias_grade,
    alias_profile_tags,
    alias_profiles,
    derive_lhb_by_day,
    market_stat,
    org_stats,
    seat_events_with_returns,
    seat_stats,
    seat_tags,
    stock_stats,
)
from app.marketdata.application.refresh_seat_stats import RefreshLhbSeatStats
from app.marketdata.domain.models import LhbDetail, LhbSeat, LhbSeatEvent, LhbSeatStatsRow
from app.marketdata.infrastructure.container import market_repo_scope

WRITE_DB = os.environ.get("ARENA_TEST_WRITE_DB") == "1"

D = Decimal


def _event(
    *, day: date, seat: str = "T9001", code: str = "000001", side: str = "buy",
    buy: str | None = "1000000", sell: str | None = None, seat_type: str = "normal",
) -> LhbSeatEvent:
    return LhbSeatEvent(
        trade_date=day,
        code=code,
        seat_code=seat,
        seat_name=f"测试席位{seat}",
        side=side,
        buy=None if buy is None else D(buy),
        sell=None if sell is None else D(sell),
        seat_type=seat_type,
    )


def _bars(
    days: Sequence[date], closes: Sequence[str], *, adj: bool = True
) -> dict[str, list[tuple[date, Decimal | None, Decimal | None]]]:
    rows = [(day, D(close), D(close) if adj else None) for day, close in zip(days, closes)]
    return {"000001": rows}


# --------------------------------------------------------------------------- #
# 派生统计（stock_stats / market_stat / org_stats）：code 归一口径
# --------------------------------------------------------------------------- #

DERIVE_DAY = date(2026, 11, 25)
_DERIVE_NOW = datetime(2026, 11, 25, 17, 0, tzinfo=UTC)


def _detail(
    code: str,
    trade_id: str,
    *,
    trade_date: date = DERIVE_DAY,
    net_buy: str = "6000000",
    buy_inst: str = "6000000",
    is_primary: bool = True,
    seats_buy: tuple[LhbSeat, ...] = (),
    seats_sell: tuple[LhbSeat, ...] = (),
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name=f"测试{code}",
        trade_date=trade_date,
        close_price=D("10.00"),
        change_pct=D("0.0500"),
        turnover_rate=D("0.0100"),
        accum_amount=D("100000000"),
        net_buy=D(net_buy),
        buy_inst=D(buy_inst),
        sell_inst=D(0),
        reason="日涨幅偏离值达 7%",
        as_of=_DERIVE_NOW,
        ingested_at=_DERIVE_NOW,
        trade_id=trade_id,
        is_primary=is_primary,
        seats_buy=seats_buy,
        seats_sell=seats_sell,
    )


def _inst_seat(amount: str, *, name: str = "机构专用") -> LhbSeat:
    return LhbSeat(
        name=name,
        side="buy",
        buy=D(amount),
        sell=D(0),
        net=D(amount),
        seat_type="inst",
        seat_code="I1",
    )


class TestDerivedStatsNormalizedCode:
    """派生统计统一按 `normalize_code` 建键与计家数（与仓储去重键一致）。

    同一只票写成 `sh600000` / `600000` 各一条 primary 时，旧实现按原始 code
    建键：个股统计两行（被 `replace_lhb_derived` 静默吞掉一行）、市场家数算两家、
    金额/营业部桶重复计。新口径按归一 code 留第一条 primary，三个派生函数一致。
    """

    def test_mixed_spelling_collapses_to_one_row_count_and_amount(self) -> None:
        first = _detail("sh600000", "T1", seats_buy=(_inst_seat("6000000"),))
        second = _detail(
            "600000",
            "T2",
            net_buy="1000000",
            buy_inst="1000000",
            seats_buy=(_inst_seat("1000000"),),
        )
        details = [first, second]

        stats = stock_stats(details)
        # 旧实现 len(stats) == 2 → 红
        assert len(stats) == 1
        assert stats[0].code == "600000"  # 归一后的键
        assert stats[0].primary_trade_id == "T1"  # 保留第一条
        assert stats[0].inst_net_amt == D("6000000")  # 不是两条相加

        market = market_stat(details, DERIVE_DAY)
        assert market is not None
        # 旧实现 lhb_count == 2（未归一 code 集合）→ 红
        assert market.lhb_count == 1
        # 旧实现按每条 primary 求和 → 7,000,000 → 红
        assert market.net_amt == D("6000000")
        assert market.inst_net_amt == D("6000000")
        assert [item["code"] for item in market.top_net] == ["600000"]

        orgs = org_stats(details)
        # 旧实现两条 (code, 席位) 桶 → 红
        assert len(orgs) == 1
        assert orgs[0].code == "600000"
        assert orgs[0].buy_amt == D("6000000")  # 不重复计
        assert orgs[0].buy_times == 1

    def test_mixed_spelling_with_non_primary_second_record_is_not_double_counted(self) -> None:
        """第二条同票记录是非 primary：本身不参与统计，归一后结果与单条一致。"""
        primary = _detail("sh600000", "T1", seats_buy=(_inst_seat("6000000"),))
        other_reason = _detail(
            "600000", "T2", net_buy="9000000", buy_inst="0", is_primary=False
        )

        stats = stock_stats([primary, other_reason])
        assert [row.code for row in stats] == ["600000"]
        market = market_stat([primary, other_reason], DERIVE_DAY)
        assert market is not None
        assert market.lhb_count == 1
        assert market.net_amt == D("6000000")
        assert market.record_count == 2  # record_count 仍是原始记录数
        assert [row.code for row in org_stats([primary, other_reason])] == ["600000"]

    def test_single_spelling_derived_fields_are_unchanged(self) -> None:
        """正常单写法（裸 6 位码）逐字段等价：归一化不改变任何字段值。"""
        inst = _inst_seat("3000000")
        north = LhbSeat(
            name="沪股通专用",
            side="sell",
            buy=D(0),
            sell=D("1000000"),
            net=D("-1000000"),
            seat_type="north",
            seat_code="N1",
        )
        normal = LhbSeat(
            name="某营业部",
            side="buy",
            buy=D("2000000"),
            sell=D(0),
            net=D("2000000"),
            seat_type="normal",
            seat_code="S1",
        )
        detail = _detail(
            "600000",
            "T1",
            net_buy="6000000",
            buy_inst="3000000",
            seats_buy=(inst, normal),
            seats_sell=(north,),
        )

        [row] = stock_stats([detail])
        assert row.code == "600000"
        assert row.primary_trade_id == "T1"
        assert row.inst_net_amt == D("3000000")  # 只算 seat_type=inst（北向单独一桶）
        assert row.seat_inst_net_amt == D("3000000")
        assert row.north_net_amt == D("-1000000")
        assert row.active_net_amt is None
        assert row.normal_net_amt == D("2000000")
        assert row.top_buy_seat == "机构专用"
        assert row.concentration == D("1.0000")

        market = market_stat([detail], DERIVE_DAY)
        assert market is not None
        assert market.trade_date == DERIVE_DAY
        assert market.lhb_count == 1
        assert market.record_count == 1
        assert market.net_amt == D("6000000")
        assert market.inst_net_amt == D("3000000")
        assert market.active_net_amt is None
        assert market.capital_score == D("0.5000")
        assert market.capital_state == "机构主导"
        assert market.top_net == (
            {
                "code": "600000",
                "name": "测试600000",
                "net_buy": "6000000",
                "reason": "日涨幅偏离值达 7%",
            },
        )
        assert market.metrics == {"primary": 1, "records": 1, "seats": 3}

        # 营业部统计只收机构 / 北向席位（普通营业部不进 `lhb_org`）。
        orgs = {row.explanation: row for row in org_stats([detail])}
        assert set(orgs) == {"机构专用", "沪股通专用"}
        inst_org = orgs["机构专用"]
        assert inst_org.code == "600000"
        assert inst_org.buy_amt == D("3000000")
        assert inst_org.sell_amt == D(0)
        assert inst_org.net_amt == D("3000000")
        assert inst_org.ratio is None
        assert inst_org.buy_times == 1
        assert inst_org.sell_times == 0
        north_org = orgs["沪股通专用"]
        assert north_org.code == "600000"
        assert north_org.buy_amt == D(0)
        assert north_org.buy_times == 0
        assert north_org.sell_times == 1


# --------------------------------------------------------------------------- #
# 派生统计面的非有限净额（第 15 轮评审 P3-2 / C15-6）：钉现状，不加守卫
# --------------------------------------------------------------------------- #


class TestMarketStatNonFiniteNet:
    """`market_stat` 遇上非有限 `net_buy` 的**现状**回归牙齿（只断言今天会怎样）。

    背景（口径按协调端订正后的 C15-6）：`lhb_stats.py` 内没有任何显式的非有限值守卫
    （现跑 grep `is_finite|InvalidOperation|NaN|isnan` 0 命中），`Decimal("NaN")` 参与
    `>=` / `<=` 时由标准库抛 `decimal.InvalidOperation`——「抛」与「不抛」都是隐式行为，
    而此前没有任何用例拿非有限值打这些路径（本文件与 `test_lhb_key_unify_db.py` /
    `test_lhb_derived_guard.py` / `test_backfill_lhb_derived.py` 的 NaN 命中都是 0）。
    是否加有限值闸门属另一片、等主人拍板；本组只把现状钉住，让「顺手加了守卫」或
    「把抛改成静默」这类改动必须显式过测试。夹具是 `LhbDetail`（`parse_lhb_detail` 那类
    对象，派生统计的真实入参），不是 `_fetch_dragon_tiger` 的 `DragonTiger`。
    """

    def test_nonfinite_net_with_inst_seat_raises_on_capital_state_compare(self) -> None:
        """有 `inst` 席位 → `score` 为 NaN → 在资金状态分类的 `>=` 处抛。

        归因用排除法钉死：只有 1 条 primary，`top = sorted(...)` 不发生元素间比较，故这里的
        异常只可能来自 `if score >= Decimal("0.1")` / `elif score <= Decimal("-0.1")`。
        """
        details = [_detail("600000", "T1", net_buy="NaN", seats_buy=(_inst_seat("6000000"),))]
        with pytest.raises(InvalidOperation):
            market_stat(details, DERIVE_DAY)

    def test_nonfinite_net_two_primaries_raises_on_top_net_sort(self) -> None:
        """无 `inst` 席位（`score is None`、状态分类不执行）但两条 primary → 在排序处抛。

        `Decimal("NaN")` 是真值，`detail.net_buy or Decimal(0)` 折不掉它。这条同时钉住一个
        此前被写错的前提：第二处炸点不要求「存在机构席位」。
        """
        details = [
            _detail("600000", "T1", net_buy="NaN"),
            _detail("600001", "T2", net_buy="100"),
        ]
        with pytest.raises(InvalidOperation):
            market_stat(details, DERIVE_DAY)

    def test_single_primary_without_inst_seat_writes_nan_into_row(self) -> None:
        """静默形态：单条 primary 且无 `inst` 席位 → 两处有序比较都不成立，NaN 原样进 `net_amt`。

        这是「非有限值被写进 `lhb_market_stat`」的路径（与 roadmap 三·六 11⑥ 的写侧拦截待定项
        同族）；`inst_total` 缺 → `capital_score` / `capital_state` 为 None。
        """
        row = market_stat([_detail("600000", "T1", net_buy="NaN")], DERIVE_DAY)
        assert row is not None
        assert str(row.net_amt) == "NaN", f"现状是 NaN 原样进派生行：{row.net_amt!r}"
        assert (row.inst_net_amt, row.capital_score, row.capital_state) == (None, None, None), (
            f"无机构席位时三项应为 None：{row.inst_net_amt!r} / {row.capital_score!r} / "
            f"{row.capital_state!r}"
        )


class TestSeatNetCrossListDedupe:
    """同一席位同时进买榜、卖榜时 `seat.net` 只计一次（P12 修复的既有双计）。

    东财席位行同时出现在买榜、卖榜时发的是同一份 `(buy, sell, net)`；旧实现
    `stock_stats` / `market_stat` 把 `seats_buy + seats_sell` 的 `seat.net`
    直接相加，这类席位的净额被计两次。真库 5 个交易日（2026-11-30~12-04，
    primary 明细）完全重复席位 425 个，双计毛差 ¥10,181,892,094.10。

    判据（真库逐席位手工重建验证，north 210 / normal 389 条记录 0 差异）：
    - 完全相同行（名 + 代码 + buy + sell + net）只计一次；
    - 互补行（买榜 sell=0、卖榜 buy=0）相加恰为 买 − 卖，不合并也不重复；
    - 同名同代码但金额不同是不同席位（「机构专用」全部同名、seat_code 恒为 0），
      必须都计，不能按名字合并；
    - 良构记录（买榜行 sell=0、卖榜行 buy=0、无重复行）新旧口径结果一致。

    用例分工：前 5 例里只有 `test_identical_row_on_both_lists_counts_once` 与
    `test_duplicate_rows_plus_sell_only_seat` 在旧口径下真红（8M≠4M、7M≠2M）；
    `test_well_formed_record_matches_old_direct_sum` /
    `test_complementary_rows_on_both_lists_net_buy_minus_sell` /
    `test_same_name_different_amounts_are_different_seats` 在旧实现下本来就绿，
    锁的是「不该变的语义」。后 4 例锁去重键与边界：`seat_code` 分量（键漏掉它
    会误并 → 红）、`net=None` 行不计入且不回退 `buy − sell`、全 None → None
    （不静默当 0）、同侧同额重复行合并（防御性边界，现库同侧同额重复 0 例，
    见 `seat_type_net` docstring）。
    """

    def test_well_formed_record_matches_old_direct_sum(self) -> None:
        inst = LhbSeat(
            name="机构专用", side="buy", buy=D("6000000"), sell=D(0),
            net=D("6000000"), seat_type="inst", seat_code="I1",
        )
        north = LhbSeat(
            name="沪股通专用", side="sell", buy=D(0), sell=D("1000000"),
            net=D("-1000000"), seat_type="north", seat_code="N1",
        )
        normal_buy = LhbSeat(
            name="某营业部", side="buy", buy=D("2000000"), sell=D(0),
            net=D("2000000"), seat_type="normal", seat_code="S1",
        )
        normal_sell = LhbSeat(
            name="另一营业部", side="sell", buy=D(0), sell=D("500000"),
            net=D("-500000"), seat_type="normal", seat_code="S2",
        )
        detail = _detail(
            "600000",
            "T1",
            buy_inst="6000000",
            seats_buy=(inst, normal_buy),
            seats_sell=(north, normal_sell),
        )

        def old_style(seat_type: str) -> Decimal | None:
            nets = [
                seat.net
                for seat in (*detail.seats_buy, *detail.seats_sell)
                if seat.seat_type == seat_type and seat.net is not None
            ]
            return sum(nets, D(0)) if nets else None

        [row] = stock_stats([detail])
        # 良构记录：没有重复行，新旧口径同值
        assert row.inst_net_amt == old_style("inst") == D("6000000")
        assert row.north_net_amt == old_style("north") == D("-1000000")
        assert row.normal_net_amt == old_style("normal") == D("1500000")

        market = market_stat([detail], DERIVE_DAY)
        assert market is not None
        assert market.inst_net_amt == old_style("inst") == D("6000000")

    def test_identical_row_on_both_lists_counts_once(self) -> None:
        """同一席位两榜完全重复：新口径只计一次，旧实现两榜相加 → 红。"""
        buy_seat = LhbSeat(
            name="机构专用", side="buy", buy=D("6000000"), sell=D("2000000"),
            net=D("4000000"), seat_type="inst", seat_code="I1",
        )
        sell_seat = LhbSeat(
            name="机构专用", side="sell", buy=D("6000000"), sell=D("2000000"),
            net=D("4000000"), seat_type="inst", seat_code="I1",
        )
        detail = _detail(
            "600000", "T1", buy_inst="6000000",
            seats_buy=(buy_seat,), seats_sell=(sell_seat,),
        )

        [row] = stock_stats([detail])
        # 旧实现 = 4,000,000 + 4,000,000 = 8,000,000 → 红
        assert row.inst_net_amt == D("4000000")
        assert row.seat_inst_net_amt == D("4000000")

        market = market_stat([detail], DERIVE_DAY)
        assert market is not None
        # 旧实现 = 8,000,000 → 红
        assert market.inst_net_amt == D("4000000")

    def test_complementary_rows_on_both_lists_net_buy_minus_sell(self) -> None:
        """同一营业部买卖同现且互补：净额 = 买 − 卖，两行都保留、不合并成一行。"""
        buy_seat = LhbSeat(
            name="某营业部", side="buy", buy=D("5000000"), sell=D(0),
            net=D("5000000"), seat_type="normal", seat_code="S1",
        )
        sell_seat = LhbSeat(
            name="某营业部", side="sell", buy=D(0), sell=D("2000000"),
            net=D("-2000000"), seat_type="normal", seat_code="S1",
        )
        detail = _detail(
            "600000", "T1", seats_buy=(buy_seat,), seats_sell=(sell_seat,)
        )

        [row] = stock_stats([detail])
        assert row.normal_net_amt == D("3000000")
        assert row.inst_net_amt is None
        assert row.north_net_amt is None

    def test_same_name_different_amounts_are_different_seats(self) -> None:
        """两个「机构专用」同名同代码不同金额：是不同席位，两侧都计、不误合并。"""
        buy_seat = LhbSeat(
            name="机构专用", side="buy", buy=D("3000000"), sell=D(0),
            net=D("3000000"), seat_type="inst", seat_code="0",
        )
        sell_seat = LhbSeat(
            name="机构专用", side="sell", buy=D("1000000"), sell=D("2000000"),
            net=D("-1000000"), seat_type="inst", seat_code="0",
        )
        detail = _detail(
            "600000", "T1", buy_inst="3000000",
            seats_buy=(buy_seat,), seats_sell=(sell_seat,),
        )

        [row] = stock_stats([detail])
        # 按名字合并会得 3,000,000 或 -1,000,000 → 红；两席都计 = 2,000,000
        assert row.inst_net_amt == D("2000000")

    def test_duplicate_rows_plus_sell_only_seat(self) -> None:
        """真实形态复现：4 条重复行（2 席 × 两榜）+ 1 条只出现在卖榜的席位。"""
        buy_a = LhbSeat(
            name="机构专用", side="buy", buy=D("5000000"), sell=D("3000000"),
            net=D("2000000"), seat_type="inst", seat_code="0",
        )
        buy_b = LhbSeat(
            name="机构专用", side="buy", buy=D("4000000"), sell=D("1000000"),
            net=D("3000000"), seat_type="inst", seat_code="0",
        )
        sell_a = LhbSeat(
            name="机构专用", side="sell", buy=D("5000000"), sell=D("3000000"),
            net=D("2000000"), seat_type="inst", seat_code="0",
        )
        sell_b = LhbSeat(
            name="机构专用", side="sell", buy=D("4000000"), sell=D("1000000"),
            net=D("3000000"), seat_type="inst", seat_code="0",
        )
        sell_only = LhbSeat(
            name="机构专用", side="sell", buy=D("1000000"), sell=D("4000000"),
            net=D("-3000000"), seat_type="inst", seat_code="0",
        )
        detail = _detail(
            "600000", "T1", buy_inst="9000000",
            seats_buy=(buy_a, buy_b),
            seats_sell=(sell_a, sell_b, sell_only),
        )

        [row] = stock_stats([detail])
        # 2,000,000 + 3,000,000 − 3,000,000；旧实现 = 2+3+2+3−3 = 7,000,000 → 红
        assert row.inst_net_amt == D("2000000")

    def test_seat_code_is_part_of_dedupe_key(self) -> None:
        """同名同金额但 seat_code 不同（None vs "1234"）：不是同一席位，两行都计。

        去重键漏掉 `seat_code` 时这两行会被并成一份（得 3,000,000 → 红）。
        """
        buy_seat = LhbSeat(
            name="机构专用", side="buy", buy=D("3000000"), sell=D(0),
            net=D("3000000"), seat_type="inst", seat_code=None,
        )
        sell_seat = LhbSeat(
            name="机构专用", side="sell", buy=D("3000000"), sell=D(0),
            net=D("3000000"), seat_type="inst", seat_code="1234",
        )
        detail = _detail(
            "600000", "T1", buy_inst="3000000",
            seats_buy=(buy_seat,), seats_sell=(sell_seat,),
        )

        [row] = stock_stats([detail])
        assert row.inst_net_amt == D("6000000")

    def test_net_none_row_is_skipped_not_fatal(self) -> None:
        """net=None 的行不计入净额、不抛错，也不回退成 `buy − sell`。

        锁三件事：①`net=None` 且买列有值的行（buy=5,000,000、sell=0，
        `buy − sell = 5,000,000 ≠ 0`）不计入——实现若回退为 `buy − sell`
        会得 5,000,000 − 2,000,000 = 3,000,000 → 红；②净额只由 net 有值的
        另一行贡献（−2,000,000）；③不抛错。
        """
        missing_net = LhbSeat(
            name="机构专用", side="buy", buy=D("5000000"), sell=D(0),
            net=None, seat_type="inst", seat_code="0",
        )
        sell_seat = LhbSeat(
            name="机构专用", side="sell", buy=D(0), sell=D("2000000"),
            net=D("-2000000"), seat_type="inst", seat_code="0",
        )
        detail = _detail(
            "600000", "T1", buy_inst="5000000",
            seats_buy=(missing_net,), seats_sell=(sell_seat,),
        )

        [row] = stock_stats([detail])
        assert row.inst_net_amt == D("-2000000")

    def test_all_seats_net_none_returns_none(self) -> None:
        """该类型所有席位 net 都是 None → 净额 None，不静默当 0。

        个股统计与市场统计两处都要保持 None（`seat_type_net` 返回 None、
        `market_stat` 的 `_sum` 跳过 None）；写成 0 会让「缺数据」被读成
        「净额为零」。
        """
        buy_seat = LhbSeat(
            name="机构专用", side="buy", buy=D("2000000"), sell=D(0),
            net=None, seat_type="inst", seat_code="0",
        )
        sell_seat = LhbSeat(
            name="机构专用", side="sell", buy=D(0), sell=D("1000000"),
            net=None, seat_type="inst", seat_code="1",
        )
        detail = _detail(
            "600000", "T1", buy_inst="2000000",
            seats_buy=(buy_seat,), seats_sell=(sell_seat,),
        )

        [row] = stock_stats([detail])
        assert row.inst_net_amt is None
        market = market_stat([detail], DERIVE_DAY)
        assert market is not None
        assert market.inst_net_amt is None

    def test_same_side_identical_rows_merge(self) -> None:
        """同一侧内两行完全相同：按「同一行重复发布」合并（防御性边界，现库 0 例）。

        去重键不含 `side` / `rank`，这是 `seat_type_net` 的有意行为；旧实现
        （直接求和）会得 4,000,000 → 红。
        """
        seat = LhbSeat(
            name="机构专用", side="buy", buy=D("2000000"), sell=D(0),
            net=D("2000000"), seat_type="inst", seat_code="0",
        )
        detail = _detail(
            "600000", "T1", buy_inst="4000000", seats_buy=(seat, seat)
        )

        [row] = stock_stats([detail])
        assert row.inst_net_amt == D("2000000")

    def test_seat_type_case_insensitive(self) -> None:
        """历史行 seat_type 存大写（INST/NORTH），新采集行小写；按小写判定。

        真库 2021-10-15…2026-11-18 的席位全是大写。精确匹配小写时机构/北向
        净额会返回 None（被读成「没有该类型席位」），与 `lhb_stock_stat` 已按
        大写算出的值不一致；dragon_tiger_get 历史日期也受影响。
        """
        upper = LhbSeat(
            name="机构专用", side="sell", buy=D(0), sell=D("41027636"),
            net=D("-41027636"), seat_type="INST", seat_code="0",
        )
        north = LhbSeat(
            name="深股通专用", side="sell", buy=D(0), sell=D("68536378"),
            net=D("-68536378"), seat_type="NORTH", seat_code="2000002",
        )
        detail = _detail(
            "600000", "T1", seats_buy=(), seats_sell=(upper, north)
        )

        [row] = stock_stats([detail])
        assert row.inst_net_amt == D("-41027636")
        assert row.north_net_amt == D("-68536378")


class TestInvestorCategoryRows:
    """严重异常波动榜的「投资者分类」行不是席位，净额/席位统计整行跳过（P13）。

    2026-11-30 300044 *ST赛为（真库唯一一例，全库 1 条记录 / 10 行）：东财不发营业部
    席位，而是 深股通投资者 / 其他自然人 / 中小投资者 / 自然人 / 机构投资者 五类，
    且 **自然人 = 中小投资者 + 其他自然人**（net −5,042,929.00 = 150,575,405.06 +
    (−155,618,334.06)）——类别相互重叠，逐行求和会把同一笔钱计两次。P12 的去重只解决
    「同一行两榜翻倍」，不解决类别重叠。P13 判据以 `seat_code=10000128629` 为准
    （名称枚举只在 code 缺失时兜底，P13 复审 F1），四个净额与 top_buy_seat /
    concentration 都留 None。P14 起 `org_stats` 也不为分类行建营业部桶。
    """

    def _category_detail(self) -> LhbDetail:
        categories = (
            ("深股通投资者", "0.00", "0.00", "0.00", "north"),
            ("其他自然人", "254283874.93", "409902208.99", "-155618334.06", "normal"),
            ("中小投资者", "688424791.34", "537849386.28", "150575405.06", "normal"),
            ("自然人", "942708666.27", "947751595.27", "-5042929.00", "normal"),
            ("机构投资者", "28194715.60", "23151786.60", "5042929.00", "normal"),
        )
        seats_buy = tuple(
            LhbSeat(
                name=name, side="buy", buy=D(buy), sell=D(sell), net=D(net),
                seat_type=seat_type, seat_code="10000128629",
            )
            for name, buy, sell, net, seat_type in categories
        )
        seats_sell = tuple(
            LhbSeat(
                name=name, side="sell", buy=D(buy), sell=D(sell), net=D(net),
                seat_type=seat_type, seat_code="10000128629",
            )
            for name, buy, sell, net, seat_type in categories
        )
        return _detail(
            "300044", "100454292", net_buy="0.00", buy_inst="0.00",
            seats_buy=seats_buy, seats_sell=seats_sell,
        )

    def test_category_rows_do_not_enter_type_nets(self) -> None:
        """不跳过会得 north 0.00、normal −5,042,929.00（旧派生值）→ 红。"""
        [row] = stock_stats([self._category_detail()])
        assert row.inst_net_amt is None
        assert row.north_net_amt is None
        assert row.normal_net_amt is None
        # 买一/集中度同样不把分类行当席位（P13 复审 F3；旧实现「自然人」/1.0000 → 红）
        assert row.top_buy_seat is None
        assert row.concentration is None

    def test_category_rows_do_not_pollute_other_seats(self) -> None:
        """分类行被跳过时，同记录里的真实营业部席位照常计入（含买一/集中度）。"""
        real = LhbSeat(
            name="某营业部", side="buy", buy=D("1000000"), sell=D(0),
            net=D("1000000"), seat_type="normal", seat_code="S1",
        )
        detail = _detail(
            "300044", "T2", seats_buy=(real, *self._category_detail().seats_buy)
        )
        [row] = stock_stats([detail])
        assert row.normal_net_amt == D("1000000")
        assert row.north_net_amt is None
        assert row.top_buy_seat == "某营业部"
        assert row.concentration == D("1.0000")

    def test_same_name_normal_code_seat_is_a_real_seat(self) -> None:
        """名字叫「自然人」但 seat_code 是正常营业部 → 真实席位，不剔（旧名称枚举 → 红）。"""
        seat = LhbSeat(
            name="自然人", side="buy", buy=D("500"), sell=D(0),
            net=D("500"), seat_type="normal", seat_code="10678762",
        )
        [row] = stock_stats([_detail("600000", "T3", seats_buy=(seat,))])
        assert row.normal_net_amt == D("500")
        assert row.top_buy_seat == "自然人"

    def test_category_rows_do_not_create_org_buckets(self) -> None:
        """分类行不是营业部：`org_stats` 不为它们建桶（P14）。

        旧实现按原始行聚合：`深股通投资者` 的 seat_type 是 north，会留下
        `(300044, 深股通投资者)` 0/0 桶（真库 2026-11-30 `lhb_org` 81 行里的那行）
        → 本断言红。
        """
        assert org_stats([self._category_detail()]) == []

    def test_org_buckets_keep_real_seats_only(self) -> None:
        """同记录的真实机构/北向桶原样保留：分类行不改变金额/次数，也不新增桶。"""
        category = self._category_detail()
        real_inst = LhbSeat(
            name="机构专用", side="buy", buy=D("1000000"), sell=D(0),
            net=D("1000000"), seat_type="inst", seat_code="0",
        )
        real_north = LhbSeat(
            name="沪股通专用", side="sell", buy=D(0), sell=D("2000000"),
            net=D("-2000000"), seat_type="north", seat_code="10634757",
        )
        detail = _detail(
            "300044",
            "T2",
            seats_buy=(real_inst, *category.seats_buy),
            seats_sell=(real_north, *category.seats_sell),
        )
        orgs = {row.explanation: row for row in org_stats([detail])}
        # 旧实现多出「深股通投资者」桶 → 集合断言红
        assert set(orgs) == {"机构专用", "沪股通专用"}
        assert orgs["机构专用"].buy_amt == D("1000000")
        assert orgs["机构专用"].buy_times == 1
        assert orgs["沪股通专用"].sell_amt == D("2000000")
        assert orgs["沪股通专用"].sell_times == 1

    def test_same_name_real_inst_north_seats_keep_org_buckets(self) -> None:
        """真实 inst/north 席位与分类行**同名**、但 code 正常 → 桶必须保留（P14 复审 P2-1）。

        org 只收 inst/north 席位，正好撞上分类名称枚举：若判据退化成「按名称剔」，
        名为 `机构投资者` 的真实 inst 席位与名为 `深股通投资者` 的真实 north 席位会
        被静默误剔。判据以 `seat_code` 为准，这两类真实席位必须仍在桶里、金额/次数不变。
        """
        real_inst = LhbSeat(
            name="机构投资者", side="buy", buy=D("1000000"), sell=D(0),
            net=D("1000000"), seat_type="inst", seat_code="10678762",
        )
        real_north = LhbSeat(
            name="深股通投资者", side="sell", buy=D(0), sell=D("2000000"),
            net=D("-2000000"), seat_type="north", seat_code="10634757",
        )
        detail = _detail(
            "300044",
            "T4",
            seats_buy=(real_inst, *self._category_detail().seats_buy),
            seats_sell=(real_north, *self._category_detail().seats_sell),
        )
        orgs = {row.explanation: row for row in org_stats([detail])}
        # 按名称剔的注入实现会让这里只剩分类行的桶被剔后的空集 → 红
        assert set(orgs) == {"机构投资者", "深股通投资者"}
        assert orgs["机构投资者"].buy_amt == D("1000000")
        assert orgs["机构投资者"].buy_times == 1
        assert orgs["深股通投资者"].sell_amt == D("2000000")
        assert orgs["深股通投资者"].sell_times == 1


class TestOrgStatsSellBucket:
    """`org_stats` 卖出桶累加 `seat.sell`（P11 修复）。

    旧实现两侧都累加 `seat.buy`（lhb_stats.py 旧 :244 `bucket[side] += seat.buy`）：
    卖出桶装的是卖侧行的买列金额——该列为 0 时表现为 `sell_amt=0`（开发库 sell-only
    桶 67 个中 33 个），非 0 时是错误非零值（其余 34 个，最大 ¥200,425,363.11）。
    修复后 sell 桶吃 `seat.sell`，buy 桶不变，`net_amt = buy_amt - sell_amt` 公式不变。
    """

    def test_sell_only_inst_seat_reports_sell_amount(self) -> None:
        """机构席位只出现在卖方（sell=200 万、buy=0）：sell_amt 必须是卖出金额本身。

        旧实现 sell 桶累加 `seat.buy`=0 → `sell_amt == 0`、`net_amt == 0` → 前两条断言红。
        """
        sell_seat = LhbSeat(
            name="机构专用",
            side="sell",
            buy=D(0),
            sell=D("2000000"),
            net=D("-2000000"),
            seat_type="inst",
            seat_code="I1",
        )
        detail = _detail("600000", "T1", seats_sell=(sell_seat,))

        [row] = org_stats([detail])
        assert row.code == "600000"
        assert row.explanation == "机构专用"
        assert row.buy_amt == D(0)
        assert row.sell_amt == D("2000000")  # 旧实现 == 0 → 红
        assert row.net_amt == D("-2000000")  # 旧实现 == 0 → 红
        assert row.buy_times == 0
        assert row.sell_times == 1

    def test_seat_on_both_sides_keeps_each_bucket_own_amount(self) -> None:
        """同名席位买卖同现：buy 桶取 buy 侧的 `seat.buy`，sell 桶取 sell 侧的 `seat.sell`。

        卖方那条自带的 `buy=150 万`（东财席位行买卖两列都有值）不能进 sell 桶——
        旧实现 sell_amt 会算成 150 万而非 200 万 → `sell_amt`、`net_amt` 断言红。
        """
        buy_seat = LhbSeat(
            name="机构专用",
            side="buy",
            buy=D("5000000"),
            sell=D(0),
            net=D("5000000"),
            seat_type="inst",
            seat_code="I1",
        )
        sell_seat = LhbSeat(
            name="机构专用",
            side="sell",
            buy=D("1500000"),
            sell=D("2000000"),
            net=D("-500000"),
            seat_type="inst",
            seat_code="I1",
        )
        detail = _detail("600000", "T1", seats_buy=(buy_seat,), seats_sell=(sell_seat,))

        [row] = org_stats([detail])
        assert row.buy_amt == D("5000000")
        assert row.sell_amt == D("2000000")  # 旧实现 == 1500000 → 红
        assert row.net_amt == D("3000000")  # 旧实现 == 3500000 → 红
        assert row.buy_times == 1
        assert row.sell_times == 1


class TestDeriveLhbByDay:
    """`derive_lhb_by_day` 按明细各自的 `trade_date` 分组派生（纯函数，无 DB）。

    该函数当前没有生产调用方（`SyncLhb` 自 P10 起只派生目标日，走
    `derive_lhb(target_details, target)`），保留为逐日派生入口，本类锁它的分组契约。
    """

    def test_multi_day_batch_groups_each_row_into_its_own_trade_date(self) -> None:
        first_day = date(2026, 11, 25)
        second_day = date(2026, 11, 26)
        same_code_first = _detail("600000", "T1", trade_date=first_day)
        same_code_second = _detail("600000", "T2", trade_date=second_day)
        other_code_second = _detail("000001", "T3", trade_date=second_day)

        by_day = derive_lhb_by_day([same_code_first, same_code_second, other_code_second])

        # 返回键恰为本批实际出现的两个交易日（按日期升序），没有预置的空组。
        assert list(by_day) == [first_day, second_day]
        first_stats, first_market, _ = by_day[first_day]
        second_stats, second_market, _ = by_day[second_day]
        assert first_market is not None
        assert second_market is not None

        # 每日市场统计的 trade_date 是自己的交易日，不是整批的某一天。
        assert first_market.trade_date == first_day
        assert second_market.trade_date == second_day

        # 各日个股行只含本日 primary：第一日不混入第二日的 000001。
        assert [row.code for row in first_stats] == ["600000"]
        assert [row.primary_trade_id for row in first_stats] == ["T1"]
        assert [row.code for row in second_stats] == ["600000", "000001"]
        assert [row.primary_trade_id for row in second_stats] == ["T2", "T3"]

        # 同 code 跨日不折叠：600000 两日各一行，各来自自己的 trade_id。
        assert first_market.lhb_count == 1
        assert second_market.lhb_count == 2
        # 空批返回空字典，不预置任何日期组。
        assert derive_lhb_by_day([]) == {}


class TestSeatEventsWithReturns:
    def test_ret1_ret3_and_two_day_board(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = _bars(days, ["10.00", "11.00", "12.10", "13.31"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")
        # 次日 11.00 涨停、T+2 12.10 继续涨停 → 连板
        assert out.next_lianban is True

    def test_single_limit_is_not_lianban(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(3)]
        bars = _bars(days, ["10.00", "11.00", "10.50"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.next_lianban is False

    def test_missing_future_bars_stay_none(self) -> None:
        days = [date(2026, 11, 2)]
        bars = _bars(days, ["10.00"])
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None and out.ret3 is None and out.next_lianban is None

    def test_gem_board_uses_20_percent_limit(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(3)]
        bars = {
            "300001": [
                (days[0], D("10.00"), D("10.00")),
                (days[1], D("11.00"), D("11.00")),  # 主板口径算涨停，创业板不算
                (days[2], D("12.10"), D("12.10")),
            ]
        }
        event = _event(day=days[0], code="300001")
        [out] = seat_events_with_returns([event], bars)
        assert out.next_lianban is False

    def test_returns_fall_back_to_close_when_adj_close_is_null(self) -> None:
        """全库 adj_close 为 NULL 时仍要用 close 算出 T+1 / T+3。"""
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = _bars(days, ["10.00", "11.00", "12.10", "13.31"], adj=False)
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")

    def test_returns_use_adj_close_when_both_ends_have_it(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {
            "000001": [
                (days[0], D("10.00"), D("12.00")),
                (days[1], D("11.00"), D("12.60")),
                (days[2], D("12.10"), D("13.86")),
                (days[3], D("13.31"), D("15.25")),
            ]
        }
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        # 复权口径 12.00 → 12.60 / 15.25，不是 close 的 10.00 → 11.00 / 13.31
        assert out.ret1 == D("0.0500")
        assert out.ret3 == D("0.2708")

    def test_never_mixes_adj_close_with_raw_close(self) -> None:
        """回填到一半（基准日有 adj、后续日没有）时两端统一回退 close。"""
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {
            "000001": [
                (days[0], D("10.00"), D("9.00")),
                (days[1], D("11.00"), None),
                (days[2], D("12.10"), D("12.00")),
                (days[3], D("13.31"), None),
            ]
        }
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        # ret1 用 close（10.00 → 11.00）；ret3 也回退 close（10.00 → 13.31），
        # 不能出现 9.00 → 11.00 这种跨口径假收益
        assert out.ret1 == D("0.1000")
        assert out.ret3 == D("0.3310")

    def test_returns_stay_none_without_usable_prices(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(4)]
        bars = {"000001": [(day, None, None) for day in days]}
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None and out.ret3 is None

    def test_zero_base_price_stays_none(self) -> None:
        days = [date(2026, 11, 2) + timedelta(days=i) for i in range(2)]
        bars = _bars(days, ["0.00", "11.00"], adj=False)
        [out] = seat_events_with_returns([_event(day=days[0])], bars)
        assert out.ret1 is None


class TestSeatTags:
    @pytest.mark.parametrize(
        ("ret1", "expected"),
        [("0.0160", True), ("0.0159", False)],
    )
    def test_premium_threshold(self, ret1: str, expected: bool) -> None:
        tags = seat_tags(n_buy=10, n_sell=1, ret1_mean=D(ret1), lianban_hit=D("0"), hhi=D("0"))
        assert ("高溢价" in tags) is expected

    def test_all_tags_in_fixed_order(self) -> None:
        tags = seat_tags(
            n_buy=10,
            n_sell=10,
            ret1_mean=D("0.02"),
            lianban_hit=D("0.12"),
            hhi=D("0.6"),
        )
        assert tags == ("高溢价", "高连板", "出货型", "单票型")

    @pytest.mark.parametrize(
        ("lianban", "expected"),
        [("0.1200", True), ("0.1199", False)],
    )
    def test_lianban_threshold(self, lianban: str, expected: bool) -> None:
        tags = seat_tags(
            n_buy=10,
            n_sell=1,
            ret1_mean=D("0"),
            lianban_hit=D(lianban),
            hhi=D("0"),
        )
        assert ("高连板" in tags) is expected

    def test_none_never_becomes_zero(self) -> None:
        assert seat_tags(
            n_buy=None, n_sell=None, ret1_mean=None, lianban_hit=None, hhi=None
        ) == ()


class TestSeatStats:
    def _events(self, seats: int, days: int = 10) -> list[LhbSeatEvent]:
        start = date(2026, 11, 2)
        out: list[LhbSeatEvent] = []
        for index in range(seats):
            for offset in range(days):
                out.append(
                    _event(
                        day=start + timedelta(days=offset),
                        seat=f"T{9000 + index}",
                        buy=str(1000000 + index * 100000),
                        sell=str(950000 + index * 100000),
                    )
                )
        return out

    def test_active_floor_and_grade_mix(self) -> None:
        events = self._events(20)
        rows = seat_stats(events, as_of=date(2026, 11, 13))
        assert len(rows) == 20
        grades = [row.grade for row in rows]
        # 分位切分：S 1 个、A 1 个、B 4~5 个，其余观察池
        assert grades.count("S") == 1
        assert grades.count("A") == 1
        assert 3 <= grades.count("B") <= 6

    def test_seats_below_min_buy_are_dropped(self) -> None:
        start = date(2026, 11, 2)
        thin = [
            _event(day=start + timedelta(days=i), seat="T7777") for i in range(7)
        ]
        assert seat_stats(thin, as_of=date(2026, 11, 13)) == []
        # 画像需要全量成员时按 min_buy=0 保留
        assert len(seat_stats(thin, as_of=date(2026, 11, 13), min_buy=0)) == 1

    def test_institution_seats_do_not_enter_grade_pool(self) -> None:
        start = date(2026, 11, 2)
        events = [
            _event(day=start + timedelta(days=i), seat="T8888", seat_type="inst")
            for i in range(10)
        ]
        assert seat_stats(events, as_of=date(2026, 11, 13)) == []

    def test_investor_category_rows_do_not_form_a_fake_seat(self) -> None:
        """投资者分类行不是席位：不产生 `10000128629` 的席位统计行（P14 复审 P2-2）。

        五类分类行共用 `seat_code=10000128629`，`seat_stats` 按 code 分组会把它们
        拼成一个不存在的「营业部」（名字来自一类、金额来自另一类）。旧实现
        （未跳过分类行）在 `min_buy=0`（别名画像成员口径）下产出
        `n_buy=1, n_sell=1, net=−5,042,929.00, buy_sum=¥942,708,666.27` 的伪席位 → 红。
        真库分类行（2026-11-30 300044，买卖两榜各 5 行、金额为原值）。
        """
        day = date(2026, 11, 2)
        next_day = day + timedelta(days=1)

        def category_event(name: str, side: str, buy: str, sell: str, net: str,
                           seat_type: str = "normal", when: date = day) -> LhbSeatEvent:
            return LhbSeatEvent(
                trade_date=when,
                code="300044",
                seat_code="10000128629",
                seat_name=name,
                side=side,
                buy=D(buy),
                sell=D(sell),
                net=D(net),
                seat_type=seat_type,
            )

        rows = (
            ("深股通投资者", "0.00", "0.00", "0.00", "north"),
            ("其他自然人", "254283874.93", "409902208.99", "-155618334.06", "normal"),
            ("中小投资者", "688424791.34", "537849386.28", "150575405.06", "normal"),
            ("自然人", "942708666.27", "947751595.27", "-5042929.00", "normal"),
            ("机构投资者", "28194715.60", "23151786.60", "5042929.00", "normal"),
        )
        events = [
            category_event(name, side, buy, sell, net, seat_type)
            for name, buy, sell, net, seat_type in rows
            for side in ("buy", "sell")
        ]
        # 同窗口的真实普通席位照常统计
        events.append(_event(day=day, seat="T9001", buy="2000000"))
        events.append(
            _event(day=next_day, seat="T9001", side="sell", buy=None, sell="300000")
        )

        stats = seat_stats(events, as_of=date(2026, 11, 13), min_buy=0)
        codes = [row.seat_code for row in stats]
        # 旧实现会多出 10000128629 的伪席位行 → 红
        assert codes == ["T9001"]
        [real] = stats
        assert real.n_buy == 1
        assert real.n_sell == 1
        assert real.net_sum == D("2000000") - D("300000")


class TestAliasProfileTags:
    def test_keeps_manual_tags_and_dedupes(self) -> None:
        tags = alias_profile_tags(
            style="短线打板",
            existing_tags=("大资金", "江苏路", "大资金"),
            win1=D("0.60"),
            net_sum=D("-1"),
            gross=D("30000000000"),
            has_stats=True,
        )
        assert tags == ("打板", "短线", "江苏路", "高胜率", "大资金", "净卖出")

    def test_no_recent_trade(self) -> None:
        tags = alias_profile_tags(
            style=None,
            existing_tags=("净卖出",),
            win1=None,
            net_sum=None,
            gross=None,
            has_stats=False,
        )
        assert tags == ("无近期交易",)


class TestAliasGrade:
    @pytest.mark.parametrize(
        ("score", "expected"),
        [
            ("65", "A"),
            ("64.99", "B"),
            ("55", "B"),
            ("54.99", "C"),
            ("45", "C"),
            ("44.99", "D"),
            (None, None),
        ],
    )
    def test_absolute_cuts(self, score: str | None, expected: str | None) -> None:
        assert alias_grade(None if score is None else D(score)) == expected


class TestAliasProfiles:
    def test_alias_level_returns_are_weighted_by_member_buy_count(self) -> None:
        members = [
            {"alias": "测试游资", "seat_code": "S1", "style": "短线打板"},
            {"alias": "测试游资", "seat_code": "S2", "style": "短线打板"},
        ]
        stats = [
            LhbSeatStatsRow(
                seat_code="S1",
                as_of_date=date(2026, 11, 13),
                n_buy=10,
                n_sell=3,
                buy_sum=D("100"),
                sell_sum=D("10"),
                ret1_mean=D("0.0100"),
                ret3_mean=D("0.0200"),
                win1=D("0.4000"),
                lianban_hit=D("0.0000"),
            ),
            LhbSeatStatsRow(
                seat_code="S2",
                as_of_date=date(2026, 11, 13),
                n_buy=30,
                n_sell=5,
                buy_sum=D("300"),
                sell_sum=D("20"),
                ret1_mean=D("0.0300"),
                ret3_mean=D("0.0600"),
                win1=D("0.6000"),
                lianban_hit=D("0.1000"),
            ),
        ]
        rows = alias_profiles(
            members,
            stats,
            existing={
                "测试游资": {
                    "alias_type": "youzi",
                    "style": "短线打板",
                    "tags": ("高胜率", "人工标签"),
                }
            },
            as_of=date(2026, 11, 13),
        )

        assert len(rows) == 1
        row = rows[0]
        assert row.seat_count == 2
        assert (row.n_buy, row.n_sell) == (40, 8)
        # 按成员 n_buy 加权：(0.01*10 + 0.03*30) / 40 = 0.025
        assert row.ret1_mean == D("0.0250")
        assert row.ret3_mean == D("0.0500")
        assert row.win1 == D("0.5500")
        assert row.lianban_hit == D("0.0750")
        assert row.tags == ("打板", "短线", "人工标签", "高胜率")

    def test_alias_without_member_stats_keeps_row_without_numbers(self) -> None:
        rows = alias_profiles(
            [{"alias": "测试游资", "seat_code": "S1", "style": None}],
            [],
            existing={"测试游资": {"alias_type": "youzi", "style": None, "tags": ()}},
            as_of=date(2026, 11, 13),
        )
        assert len(rows) == 1
        assert rows[0].n_buy is None
        assert rows[0].ret1_mean is None
        assert rows[0].win1 is None
        assert rows[0].grade is None
        assert rows[0].tags == ("无近期交易",)


# --------------------------------------------------------------------------- #
# 一次性库：刷新幂等 + dry-run 不写 + 读侧取最新日期
# --------------------------------------------------------------------------- #

as_of = date(2026, 11, 13)
_event_days = [date(2026, 11, 2) + timedelta(days=i) for i in range(12)]
_bar_days = _event_days + [date(2026, 11, 16), date(2026, 11, 17)]
_fixture_code = "000001"
_seat_codes = ("T9001", "T9002")
_alias = "单元测试游资"


async def _cleanup() -> None:
    from app.marketdata.infrastructure.models import (
        KlineDaily,
        LhbAliasProfile,
        LhbAliasSeat,
        LhbSeat,
        LhbSeatAlias,
        LhbSeatStats,
    )
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        await session.execute(
            delete(LhbSeatStats).where(LhbSeatStats.seat_code.in_(_seat_codes))
        )
        await session.execute(delete(LhbSeat).where(LhbSeat.seat_code.in_(_seat_codes)))
        await session.execute(
            delete(KlineDaily).where(
                KlineDaily.code == _fixture_code,
                KlineDaily.trade_date >= _event_days[0],
                KlineDaily.trade_date <= _bar_days[-1],
            )
        )
        await session.execute(
            delete(LhbSeatAlias).where(LhbSeatAlias.alias == _alias)
        )
        await session.execute(delete(LhbAliasSeat).where(LhbAliasSeat.alias == _alias))
        await session.execute(
            delete(LhbAliasProfile).where(LhbAliasProfile.alias == _alias)
        )


async def _seed() -> None:
    from app.marketdata.infrastructure.models import (
        KlineDaily,
        LhbAliasProfile,
        LhbAliasSeat,
        LhbSeat,
        LhbSeatAlias,
    )
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        for trade_id, day in enumerate(_event_days):
            for seat in _seat_codes:
                session.add(
                    LhbSeat(
                        trade_date=day,
                        trade_id=f"s5-test-{trade_id}-{seat}",
                        side="buy",
                        rank=1,
                        code=_fixture_code,
                        seat_name=f"测试席位{seat}",
                        seat_code=seat,
                        seat_type="normal",
                        buy=D("10000000"),
                        sell=D("100000"),
                        net=D("9900000"),
                    )
                )
        # 收盘价连续涨停：用于验证收益与连板口径能落库
        for index, day in enumerate(_bar_days):
            close = D("10.00") * (D("1.10") ** index)
            session.add(
                KlineDaily(
                    code=_fixture_code,
                    trade_date=day,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    adj_close=close,
                    volume=D("1000000"),
                    amount=D("10000000"),
                    change_pct=D("10.00"),
                )
            )
        session.add(
            LhbSeatAlias(
                seat_code="T9001",
                alias=_alias,
                style="短线打板",
                confidence=D("1"),
                source="test",
                valid_from=date(2026, 1, 1),
            )
        )
        session.add(LhbAliasSeat(alias=_alias, seat_code="T9001", source="test", confidence=D("1")))
        session.add(
            LhbAliasProfile(
                alias=_alias,
                alias_type="youzi",
                style="短线打板",
                tags=["人工标签"],
                source="test",
            )
        )


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.skipif(not WRITE_DB, reason="写库用例需要一次性库（ARENA_TEST_WRITE_DB=1）")
async def test_refresh_is_idempotent_and_dry_run_does_not_write() -> None:
    from app.marketdata.infrastructure.models import LhbAliasProfile, LhbSeatStats
    from app.shared.infra.db import session_scope

    await _cleanup()
    await _seed()
    try:
        refresh = RefreshLhbSeatStats(market_repo_scope)
        async with session_scope() as session:
            before = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()

        dry = await refresh.execute(as_of=as_of, write=False)
        assert dry.gap is None
        assert dry.fact["dry_run"] is True
        assert dry.fact["seats"] == 2
        async with session_scope() as session:
            after_dry = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()
            tags = (
                await session.execute(
                    select(LhbAliasProfile.tags).where(LhbAliasProfile.alias == _alias)
                )
            ).scalar_one()
        assert after_dry == before  # dry-run 一行都没写

        first = await refresh.execute(as_of=as_of, write=True)
        assert first.fact["stats_written"] == 2
        second = await refresh.execute(as_of=as_of, write=True)
        assert second.fact["stats_written"] == 2
        async with session_scope() as session:
            count = (
                await session.execute(
                    select(func.count()).select_from(LhbSeatStats).where(
                        LhbSeatStats.as_of_date == as_of
                    )
                )
            ).scalar_one()
            tags = (
                await session.execute(
                    select(LhbAliasProfile.tags).where(LhbAliasProfile.alias == _alias)
                )
            ).scalar_one()
        assert count == before + 2  # 跑两次行数不变
        assert "人工标签" in tags and "打板" in tags and "短线" in tags
        assert tags.count("大资金") <= 1

        # 读侧按 max(as_of_date) 取刚写入的评级/标签
        async with market_repo_scope() as repo:
            mapping = await repo.seat_grade_tags(["T9001", "T9002"])
        assert set(mapping) == {"T9001", "T9002"}
        assert mapping["T9001"]["grade"] in {"S", "A", "B", "观察池"}
    finally:
        await _cleanup()
