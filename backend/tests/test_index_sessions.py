"""设计中「各市场自己的会话」这层常量的边界测试。

实时层要回答两个问题，这里只守第一个（第二个在 `test_index_live_overseas.py`）：
「此刻这个品种是否在自己的交易时段里」。时段写当地挂钟时间，夏令时交给
`ZoneInfo`，所以美股夏令/冬令对应的北京时间不同——这里逐边界锁死，防止有人
把北京窗口写死进常量表。
"""
from __future__ import annotations

from datetime import datetime, time

import pytest

from app.marketdata.domain import index_catalog
from app.marketdata.domain.index_catalog import IndexDef
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import CN_TZ


def _cn(*args: int) -> datetime:
    return datetime(*args, tzinfo=CN_TZ)


def test_every_index_declares_a_known_session():
    for defn in index_catalog.INDEX_DEFS:
        assert defn.session in index_catalog.SESSION_KEYS, defn.key


def test_unknown_session_is_rejected_at_definition_time():
    with pytest.raises(InvalidArgument):
        IndexDef("xxx", "未知", "1.999999", "cn", ("cn",), "minute", "index_kline", 1, session="mars")


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_cn(2026, 11, 30, 22, 29), False),  # 冬令（EST）：北京 22:29 = 纽约 09:29
        (_cn(2026, 11, 30, 22, 30), True),   # 开盘
        (_cn(2026, 11, 30, 23, 59), True),
        (_cn(2026, 12, 1, 3, 59), True),     # 跨北京零点仍是纽约周一 14:59
        (_cn(2026, 12, 1, 4, 0), True),      # 纽约 15:00（冬令差 13h，不是 12h）
        (_cn(2026, 12, 1, 5, 0), False),     # 纽约 16:00 收盘 = 北京次日 05:00
        (_cn(2026, 7, 6, 21, 29), False),    # 夏令（EDT）：北京 21:29 = 纽约 09:29
        (_cn(2026, 7, 6, 21, 30), True),
        (_cn(2026, 7, 7, 4, 0), False),      # 夏令 16:00 收盘 = 北京次日 04:00
        (_cn(2026, 11, 28, 23, 0), False),   # 周六（北京）＝ 纽约周六，不开
    ],
)
def test_us_session_follows_the_local_clock_across_dst(now, expected):
    assert index_catalog.is_session_open(index_catalog.get_index("100.DJIA"), now) is expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_cn(2026, 11, 30, 9, 29), False),   # 港股 09:29
        (_cn(2026, 11, 30, 9, 30), True),
        (_cn(2026, 11, 30, 11, 59), True),
        (_cn(2026, 11, 30, 12, 0), False),   # 午休
        (_cn(2026, 11, 30, 13, 0), True),
        (_cn(2026, 11, 30, 16, 0), False),   # 收盘（左闭右开）
        (_cn(2026, 11, 28, 11, 0), False),   # 周六
    ],
)
def test_hk_session_windows(now, expected):
    assert index_catalog.is_session_open(index_catalog.get_index("100.HSI"), now) is expected


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (_cn(2026, 11, 28, 3, 0), True),     # 周五夜盘
        (_cn(2026, 11, 28, 5, 0), False),    # 周六 05:00 收市
        (_cn(2026, 11, 29, 23, 0), False),   # 周日（周一 05:00 前还没开）
        (_cn(2026, 11, 30, 5, 0), True),     # 周一 05:00 开
        (_cn(2026, 11, 30, 12, 0), True),
    ],
)
def test_continuous_session_spans_the_weeknight(now, expected):
    assert (
        index_catalog.is_session_open(index_catalog.get_index("104.CN00Y"), now) is expected
    )


def test_session_trade_date_uses_the_instrument_timezone():
    djia = index_catalog.get_index("100.DJIA")
    hsi = index_catalog.get_index("100.HSI")
    cn00y = index_catalog.get_index("104.CN00Y")

    # 北京周二 03:00 的报价属于纽约周一，不能算成周二
    assert index_catalog.session_trade_date(djia, _cn(2026, 12, 1, 3, 0)).isoformat() == "2026-11-30"
    # 北京周一 23:00 的报价是纽约周一（不是北京日期推出来的周二）
    assert index_catalog.session_trade_date(djia, _cn(2026, 11, 30, 23, 0)).isoformat() == "2026-11-30"
    # 港股用自己的日期
    assert index_catalog.session_trade_date(hsi, _cn(2026, 11, 30, 15, 0)).isoformat() == "2026-11-30"
    # 连续品种取北京日期：夜盘跨零点归到新的一天
    assert index_catalog.session_trade_date(cn00y, _cn(2026, 12, 1, 3, 0)).isoformat() == "2026-12-01"


def test_cn_indices_stay_on_the_cn_session():
    """国内 14 个指数按 A 股钟走（判定仍以交易日历为准，这里只锁常量）。"""
    for defn in index_catalog.index_defs():
        assert defn.session == "cn", defn.key
    assert index_catalog.session_spec(index_catalog.get_index("sh")).windows == (
        (time(9, 30), time(11, 30)),
        (time(13, 0), time(15, 0)),
    )


def test_a50_index_future_trades_through_the_a_share_lunch_break():
    """`100.XIN9` 富时中国A50 是期货合约：午休与 A 股收盘后仍在交易。

    用 `cn` 会话会让北京 12:00–13:00、15:00 之后误判「已收盘」而丢掉盘中价
    （2026-11-30 11:35 实测：上游报价就在 11:30:01，但 cn 窗口判成关闭）。
    """
    xin9 = index_catalog.get_index("100.XIN9")
    assert xin9.session == "continuous"
    assert index_catalog.is_session_open(xin9, _cn(2026, 11, 30, 12, 0)) is True
    assert index_catalog.is_session_open(xin9, _cn(2026, 11, 30, 15, 30)) is True
