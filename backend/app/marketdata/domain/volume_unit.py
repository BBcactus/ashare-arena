"""成交量单位守卫：`volume` 与 `amount/close` 的量级必须对得上（写入口用）。

背景（item 181）：2026-11-20 全市场 5572 根 `kline_daily` 的 `volume` 是上游「手」原样
入库（1 手 = 100 股），与其它交易日的「股」口径不一致。item 177 曾在读侧用 `amount/close`
兜底归一；历史行已由 `scripts/fix_volume_unit.py --apply` 改正（2026-11-24），读侧兜底已删除。
本模块是**写侧的守卫**——同一类错误再发生时不许静默入库，由用例按 gap 报出来。

判据：A 股日线的 `amount = Σ(价 × 量)`，所以 `volume ≈ amount / close`（差额来自「当日均价
vs 收盘价」）。实测（真库 2023-11-24 起的 393 万行）合法行落在 `0.89 ~ 2.85`，另有个别股转
系统票（`810011/810014`，价恒 100）落在 `10.0`；手/股混用差 100 倍。因此门槛取
`[0.02, 20]`——**偏差 20 倍以上才怀疑单位**，留足噪音余量，又能稳稳抓住整百倍的错。

为什么不在写入前自动乘 100：单位错了是「数据不知道对错」，不是「缺一点点」。猜着改就等于
把错误洗成事实，宁可整根不写、按 gap 报出来让人重采（铁律：缺数据写 gap 不当 0）。
"""
from __future__ import annotations

from decimal import Decimal

#: `volume / (amount / close)` 的下界：比 1/50 还小，只可能是单位错，不可能是同一天的真实行情
VOLUME_UNIT_RATIO_MIN = Decimal("0.02")
#: 上界：比 20 倍还大同理（实测合法最大 10.0，见模块 docstring）
VOLUME_UNIT_RATIO_MAX = Decimal(20)


def volume_to_amount_ratio(
    volume: int | None, close: Decimal | None, amount: Decimal | None
) -> Decimal | None:
    """`volume(股) ÷ (amount / close)`：正常行 ≈ 1，按手入库 ≈ 0.01。

    `volume <= 0`、`close <= 0`、`amount` 为空或 `<= 0` 时返回 `None`——缺数据本来就走
    gap，这里不参与单位判断（不许拿缺值当成「单位可疑」）。
    """
    if volume is None or volume <= 0:
        return None
    if close is None or close <= 0:
        return None
    if amount is None or amount <= 0:
        return None
    expected = amount / close  # 用收盘价折算的「应有股数」
    if expected <= 0:
        return None
    return Decimal(volume) / expected


def is_volume_unit_suspect(
    volume: int | None, close: Decimal | None, amount: Decimal | None
) -> bool:
    """量级明显对不上（偏差 ≥ 20 倍）→ True。三者任一不可判（见上）→ False。"""
    ratio = volume_to_amount_ratio(volume, close, amount)
    if ratio is None:
        return False
    return ratio < VOLUME_UNIT_RATIO_MIN or ratio > VOLUME_UNIT_RATIO_MAX


def volume_unit_gap(
    count: int, samples: str, total: int | None = None, *, action: str = "已拒绝写入"
) -> str:
    """拼一句写进 `gap` 的话；`samples` 是人工可读的样例串（代码 + 日期/trade_date）。"""
    scope = f"{count}/{total} 根" if total is not None else f"{count} 根"
    return (
        f"volume_unit_suspect:{scope} volume/(amount/close) 不在 "
        f"[{VOLUME_UNIT_RATIO_MIN}, {VOLUME_UNIT_RATIO_MAX}] 之间，疑似按「手」入库"
        f"（1 手=100 股），{action}；样例 {samples}"
    )
