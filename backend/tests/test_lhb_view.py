"""龙虎榜展示层四净额：与派生表 `lhb_stock_stat` 同口径（P13）。

P13 前 `enrich_lhb_rows` 是旧口径：
- `inst_net = buy_inst - sell_inst`——不是「官方统计」，而是适配器按买榜 inst.buy /
  卖榜 inst.sell 求和后的毛额差，会丢掉只在单榜出现的 inst 席位行上的对侧金额；
- `north_net` / `active_net` 把买榜 + 卖榜的 `seat.net` 直接相加——同一席位两榜
  完全重复时双计；
- `normal_net = 记录净额 - inst - north - active`（残差），与派生表的
  「normal 席位直接求和」不同。

真库 5 个交易日（2026-11-30~12-04，393 条 primary 记录）现状展示口径 vs P12 派生：
inst 135 票、north 100 票、normal 321 票不同（normal |差| 合计 ¥20,153,988,780.51）。

本文件锁 P13 后的口径：
- inst / north / normal 与同 fixture 的 `stock_stats` 数值一致；
- 完全重复行不翻倍（旧实现红）；
- active 在「活跃席位集合过滤」之上同样去重；
- net 缺失跳过、全缺返回 null（不回退 0、不回退 buy − sell）；
- 严重异常波动榜的投资者分类行（2026-11-30 300044）不是席位，不参与净额聚合；
- P14：分类行也不出现在 `seats_buy[]` / `seats_sell[]`（与净额同一判据过滤，
  其余席位保持原序）。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from app.marketdata.application.lhb_stats import stock_stats
from app.marketdata.application.lhb_view import enrich_lhb_rows
from app.marketdata.domain.models import LhbDetail, LhbSeat

D = Decimal
DAY = date(2026, 12, 4)
_NOW = datetime(2026, 12, 4, 17, 0, tzinfo=UTC)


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


def _detail(
    *,
    code: str = "600000",
    trade_id: str = "T1",
    net_buy: str = "1200",
    buy_inst: str = "600",
    sell_inst: str = "0",
    seats_buy: tuple[LhbSeat, ...] = (),
    seats_sell: tuple[LhbSeat, ...] = (),
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="测试股",
        trade_date=DAY,
        close_price=D("10"),
        change_pct=D("0.01"),
        turnover_rate=D("0.02"),
        accum_amount=D("1000000"),
        net_buy=D(net_buy),
        buy_inst=D(buy_inst),
        sell_inst=D(sell_inst),
        reason="日涨幅达到7%的前5只证券",
        as_of=_NOW,
        ingested_at=_NOW,
        trade_id=trade_id,
        seats_buy=seats_buy,
        seats_sell=seats_sell,
    )


def _row(detail: LhbDetail, **kwargs) -> dict:
    [row] = enrich_lhb_rows([detail.to_payload()], **kwargs)
    return row


def _mixed_detail() -> LhbDetail:
    """一条良构记录：inst / north / 活跃 normal / 非活跃 normal 各一席。"""
    return _detail(
        seats_buy=(
            _seat("机构专用", "buy", "600", "0", "600", "inst", "I1"),
            _seat("沪股通专用", "buy", "300", "0", "300", "north", "N1"),
            _seat("某游资", "buy", "500", "0", "500", "normal", "A1"),
        ),
        seats_sell=(
            _seat("某券商", "sell", "0", "200", "-200", "normal", "S1"),
        ),
    )


def test_four_nets_match_stock_stats_on_same_fixture() -> None:
    """展示层 inst/north/normal 与派生表同一 fixture 数值一致（P13 的核心契约）。"""
    detail = _mixed_detail()
    [stat] = stock_stats([detail])
    row = _row(detail, active={"A1"})

    assert row["inst_net"] == str(stat.inst_net_amt) == "600"
    assert row["north_net"] == str(stat.north_net_amt) == "300"
    assert row["normal_net"] == str(stat.normal_net_amt) == "300"
    # 派生表没有 active 列；展示层的活跃净额是活跃席位子集的同口径去重和。
    assert row["active_net"] == "500"


def test_normal_net_is_direct_sum_including_active_seats() -> None:
    """normal = 全部 normal 席位直接求和（含活跃）；不再是「净额 − 前三项」残差。

    旧残差口径 = 1200 − 600 − 300 − 500 = −200 → 红；新口径 = 500 + (−200) = 300。
    """
    row = _row(_mixed_detail(), active={"A1"})
    assert row["normal_net"] == "300"
    assert row["normal_net"] == str(stock_stats([_mixed_detail()])[0].normal_net_amt)


def test_identical_seat_on_both_lists_not_double_counted() -> None:
    """同一席位两榜完全重复：north 只计一次；旧实现两榜相加（2000）→ 红。"""
    buy_row = _seat("沪股通专用", "buy", "1000", "0", "1000", "north", "N1")
    sell_row = _seat("沪股通专用", "sell", "1000", "0", "1000", "north", "N1")
    detail = _detail(net_buy="1000", seats_buy=(buy_row,), seats_sell=(sell_row,))

    row = _row(detail)
    assert row["north_net"] == "1000"
    assert row["north_net"] == str(stock_stats([detail])[0].north_net_amt)
    assert row["inst_net"] is None
    assert row["normal_net"] is None


def test_active_net_filters_active_codes_and_dedupes() -> None:
    """active 过滤与跨榜去重叠加：重复的活跃行只计一次，非活跃席位不进 active。"""
    active_buy = _seat("某游资", "buy", "400", "0", "400", "normal", "A1")
    active_sell = _seat("某游资", "sell", "400", "0", "400", "normal", "A1")
    other = _seat("某券商", "buy", "700", "0", "700", "normal", "S1")
    detail = _detail(
        seats_buy=(active_buy, other), seats_sell=(active_sell,)
    )

    row = _row(detail, active={"A1"})
    # 旧实现 = 400 + 400 = 800 → 红
    assert row["active_net"] == "400"
    # 非活跃席位只进 normal，不进 active
    assert row["normal_net"] == str(D("400") + D("700"))
    # 没有活跃席位时留空，不写 0
    assert _row(detail, active=set())["active_net"] is None


def test_inst_net_uses_seat_net_not_buy_inst_minus_sell_inst() -> None:
    """`buy_inst` / `sell_inst` 不再参与净额：旧口径 999999 − 1 → 红。"""
    detail = _detail(
        buy_inst="999999",
        sell_inst="1",
        seats_buy=(_seat("机构专用", "buy", "100", "0", "100", "inst", "I1"),),
    )
    row = _row(detail)
    assert row["inst_net"] == "100"


def test_none_net_rows_skipped_and_all_none_returns_null() -> None:
    """net 缺失的行跳过、不回退 `buy − sell`；该类型全缺 → null（不写 0）。

    `LhbSeat.to_payload()` 把 None 落成字符串 `"None"`，展示层要按缺失处理。
    """
    missing = _seat("机构专用", "buy", "500", "0", None, "inst", "I1")
    present = _seat("机构专用", "sell", "0", "200", "-200", "inst", "I2")
    row = _row(_detail(seats_buy=(missing,), seats_sell=(present,)))
    # 回退 buy − sell 会得 500 − 200 = 300 → 红
    assert row["inst_net"] == "-200"

    only_missing = _detail(
        seats_buy=(_seat("机构专用", "buy", "500", "0", None, "inst", "I1"),)
    )
    row = _row(only_missing)
    assert row["inst_net"] is None
    assert stock_stats([only_missing])[0].inst_net_amt is None


def test_ratio_and_top_seats_unchanged() -> None:
    """net_ratio、top_buy / top_sell 仍按原口径（净额 / 成交额、金额最大席位）。"""
    row = _row(_mixed_detail(), active={"A1"})
    assert row["net_ratio"] == "0.0012"  # 1200 / 1,000,000
    assert row["top_buy"]["seat_code"] == "I1"
    assert row["top_sell"]["seat_code"] == "S1"


def _investor_category_detail() -> LhbDetail:
    """2026-11-30 300044 *ST赛为：严重异常波动榜发的是投资者分类行（真库原值）。

    5 类同时出现在买、卖两榜（完全重复行），且 自然人 = 中小投资者 + 其他自然人
    （−5,042,929.00 = 150,575,405.06 + (−155,618,334.06)）——类别相互重叠，
    逐行求和会把同一笔钱计两次，席位级净额口径对它不成立。
    """
    categories = (
        ("深股通投资者", "0.00", "0.00", "0.00", "north"),
        ("其他自然人", "254283874.93", "409902208.99", "-155618334.06", "normal"),
        ("中小投资者", "688424791.34", "537849386.28", "150575405.06", "normal"),
        ("自然人", "942708666.27", "947751595.27", "-5042929.00", "normal"),
        ("机构投资者", "28194715.60", "23151786.60", "5042929.00", "normal"),
    )
    seats_buy = tuple(
        _seat(name, "buy", buy, sell, net, seat_type, "10000128629")
        for name, buy, sell, net, seat_type in categories
    )
    seats_sell = tuple(
        _seat(name, "sell", buy, sell, net, seat_type, "10000128629")
        for name, buy, sell, net, seat_type in categories
    )
    return _detail(
        code="300044",
        trade_id="100454292",
        net_buy="0.00",
        buy_inst="0.00",
        sell_inst="0.00",
        seats_buy=seats_buy,
        seats_sell=seats_sell,
    )


def test_investor_category_rows_are_not_seats() -> None:
    """分类行不参与净额与买一/卖一：四净额与 top_buy/top_sell 全 null（旧实现 → 红）。"""
    detail = _investor_category_detail()
    row = _row(detail, active={"10000128629"})
    assert row["inst_net"] is None
    assert row["north_net"] is None
    assert row["active_net"] is None
    assert row["normal_net"] is None
    # 分类行不是席位：买一/卖一同样为 null（P13 复审；旧实现返回「自然人」→ 红）
    assert row["top_buy"] is None
    assert row["top_sell"] is None
    stat = stock_stats([detail])[0]
    assert stat.normal_net_amt is None
    assert stat.top_buy_seat is None
    assert stat.concentration is None


def test_same_name_seat_with_normal_broker_code_is_not_excluded() -> None:
    """普通榜真实席位恰好叫「自然人」、但 seat_code 是正常营业部代码 → 不得剔除。

    P13 复审 F1：分类行判据以 seat_code 为准。旧实现按名称全局枚举，会把这条
    真实席位误剔（normal 变 null）→ 红。
    """
    seat = _seat("自然人", "buy", "500", "0", "500", "normal", "10678762")
    detail = _detail(seats_buy=(seat,))
    row = _row(detail)
    assert row["normal_net"] == "500"
    assert row["top_buy"]["seat_code"] == "10678762"
    assert stock_stats([detail])[0].normal_net_amt == D("500")


def test_category_row_renamed_but_same_code_still_excluded() -> None:
    """分类行改名 / 带空格但 seat_code 仍是分类 code → 仍剔除（旧名称枚举 → 红）。"""
    renamed = _seat("自然人（新分类）", "buy", "500", "0", "500", "normal", "10000128629")
    spaced = _seat(" 其他自然人 ", "sell", "0", "200", "-200", "normal", "10000128629")
    detail = _detail(seats_buy=(renamed,), seats_sell=(spaced,))
    row = _row(detail)
    assert row["normal_net"] is None
    assert row["top_buy"] is None
    assert row["top_sell"] is None


def test_category_row_without_code_falls_back_to_name() -> None:
    """seat_code 缺失时名称枚举兜底：分类行仍剔除（名称不单独决定正常 code 的席位）。"""
    seat = _seat("自然人", "buy", "500", "0", "500", "normal", None)
    detail = _detail(seats_buy=(seat,))
    assert _row(detail)["normal_net"] is None


def test_category_rows_not_returned_in_seat_arrays() -> None:
    """P14：分类行不再出现在 `seats_buy[]` / `seats_sell[]`（旧实现原样返回 5 行 → 红）。

    调用方（页面 / agent 遍历席位数组）不必再自行过滤；四净额、top_buy/top_sell
    的 null 语义不变。
    """
    row = _row(_investor_category_detail(), active={"10000128629"})
    assert row["seats_buy"] == []
    assert row["seats_sell"] == []
    assert row["inst_net"] is None
    assert row["top_buy"] is None


def test_seat_arrays_filter_category_rows_and_keep_real_order() -> None:
    """分类行夹在真实席位中间：剔除后其余席位原样保留、顺序不变。

    旧实现原样返回（`10678762`, `10000128629`, `0`）→ 顺序断言红。
    """
    real_a = _seat("营业部甲", "buy", "100", "0", "100", "normal", "10678762")
    category = _seat("自然人", "buy", "500", "0", "500", "normal", "10000128629")
    real_b = _seat("机构专用", "buy", "300", "0", "300", "inst", "0")
    sell_real = _seat("营业部乙", "sell", "0", "50", "-50", "normal", "2002")
    detail = _detail(
        seats_buy=(real_a, category, real_b),
        seats_sell=(sell_real, _seat("深股通投资者", "sell", "0", "0", "0", "north", "10000128629")),
    )
    row = _row(detail)
    assert [seat["seat_code"] for seat in row["seats_buy"]] == ["10678762", "0"]
    assert [seat["seat_code"] for seat in row["seats_sell"]] == ["2002"]
    # 保留席位的派生字段（alias/grade/tags）照常附带
    assert row["seats_buy"][0]["alias"] is None
    assert row["seats_buy"][0]["tags"] == []
    # 四净额只按真实席位算：normal = 100（营业部甲）+ (−50)（营业部乙），inst = 300
    assert row["normal_net"] == "50"
    assert row["inst_net"] == "300"


def test_same_name_real_inst_north_seats_stay_in_arrays() -> None:
    """真实 inst/north 席位与分类行**同名**、但 code 正常 → 必须仍在数组里（P14 复审 P2-1）。

    数组过滤若退化成「按名称剔」，名为 `机构投资者` 的真实 inst 席位与名为
    `深股通投资者` 的真实 north 席位会被静默剔掉；判据须以 `seat_code` 为准，
    分类行（同名的 `10000128629`）才剔。
    """
    real_inst = _seat("机构投资者", "buy", "100", "0", "100", "inst", "10678762")
    category = _seat("自然人", "buy", "500", "0", "500", "normal", "10000128629")
    real_north = _seat("深股通投资者", "sell", "0", "50", "-50", "north", "10634757")
    category_north = _seat("深股通投资者", "sell", "0", "0", "0", "north", "10000128629")
    detail = _detail(
        seats_buy=(real_inst, category),
        seats_sell=(real_north, category_north),
    )
    row = _row(detail)
    # 按名称剔的注入实现会让两个数组都变空 → 红
    assert [seat["seat_code"] for seat in row["seats_buy"]] == ["10678762"]
    assert [seat["seat_code"] for seat in row["seats_sell"]] == ["10634757"]
    # 四净额同时只按真实席位：inst=100、north=−50；分类行不参与
    assert row["inst_net"] == "100"
    assert row["north_net"] == "-50"
