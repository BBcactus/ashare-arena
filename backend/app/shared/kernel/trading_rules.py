"""A 股交易规则纯函数（唯一事实来源：docs/trading-rules-reference.md）。

本模块只做**确定性计算**，不读写任何外部状态，domain 层可直接依赖：
- 板块判定 / 涨跌幅限制 / 涨跌停价
- 申报单位（主板/创业/北交 100 起；科创 200 起、1 股递增；卖出零股）
- 费用（佣金万 2.5 最低 5、印花税卖出 0.05%、过户费双边 0.001%）

所有价格计算走 `Decimal`，不要用 float。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from enum import StrEnum

from app.shared.kernel.errors import InvalidArgument

CENT = Decimal("0.01")
_MILLI = Decimal("0.001")


class Board(StrEnum):
    """证券所属板块。"""

    MAIN = "main"    # 主板：沪 600/601/603/605，深 000/001/002/003
    GEM = "gem"      # 创业板：300/301
    STAR = "star"    # 科创板：688/689
    BSE = "bse"      # 北交所：4/8 开头、920


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


def normalize_code(code: str) -> str:
    """归一化证券代码：去掉 `sh/sz/bj` 前缀与 `.SH` 后缀，保留 6 位数字。

    非法输入（非数字 / 长度不符）抛 `InvalidArgument`，绝不让脏代码流进数据源。
    """
    text = code.strip().upper()
    for prefix in ("SH", "SZ", "BJ"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if "." in text:
        text = text.split(".", 1)[0]
    if not text.isdigit() or len(text) > 6:
        raise InvalidArgument(f"非法证券代码: {code!r}")
    return text.zfill(6)


def board_of(code: str) -> Board:
    """按代码判断板块（ST 状态由名称单独判断）。"""
    c = normalize_code(code)
    if c.startswith(("688", "689")):
        return Board.STAR
    if c.startswith(("300", "301")):
        return Board.GEM
    if c.startswith(("4", "8", "920")):
        return Board.BSE
    return Board.MAIN


def exchange_of(code: str) -> str:
    """按代码判断交易所：`SH` 沪 / `SZ` 深 / `BJ` 北交所。

    agent 拿到的常是股票名称，解析成代码后还要知道去哪个市场取数；
    沪市 6 开头（含 900 开头的 B 股），深市 0/2/3 开头，北交所 4/8 开头与 920。
    """
    c = normalize_code(code)
    if c.startswith("920"):
        return "BJ"
    if c.startswith(("4", "8")):
        return "BJ"
    if c.startswith(("6", "9")):
        return "SH"
    return "SZ"


def is_st(name: str | None) -> bool:
    """名称含 ST / *ST / S*ST 视为风险警示股（大小写不敏感）。"""
    if not name:
        return False
    upper = name.upper().replace(" ", "")
    return "ST" in upper


def limit_pct(code: str, name: str | None = None) -> Decimal:
    """涨跌幅限制（比例，如 0.10）。

    主板 10% / ST 5%；创业、科创 20%（含 ST）；北交所 30%。
    """
    board = board_of(code)
    if board is Board.BSE:
        return Decimal("0.30")
    if board in (Board.GEM, Board.STAR):
        return Decimal("0.20")
    if is_st(name):
        return Decimal("0.05")
    return Decimal("0.10")


def round_price(value: Decimal | int | str) -> Decimal:
    """价格四舍五入到分（ROUND_HALF_UP，不用银行家舍入）。"""
    return Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def limit_prices(
    prev_close: Decimal | int | str,
    code: str,
    name: str | None = None,
) -> tuple[Decimal, Decimal]:
    """按交易所口径计算 (涨停价, 跌停价)，精确到分。

    - 沪深创科（含 ST）：`round(昨收 × (1 ± pct), 2)`，ROUND_HALF_UP。
    - 北交所：涨停**向下**取整、跌停**向上**取整。依据是交易所行情字段实测
      （腾讯 `qt.gtimg.cn` 的 f47/f48 官方涨停价/跌停价）：60 只北交所样本里
      涨停分叉 29 只全为 floor、跌停分叉 22 只全为 ceil，0 例四舍五入；
      全市场日线对涨停池/跌停池对拍同向、零反例。两向取整只会让可报区间更窄，
      不会让越界委托通过，也不会误杀任何合法的分价委托。
    """
    base = Decimal(prev_close)
    pct = limit_pct(code, name)
    raw_up = base * (Decimal(1) + pct)
    raw_down = base * (Decimal(1) - pct)
    if board_of(code) is Board.BSE:
        return (
            raw_up.quantize(CENT, rounding=ROUND_DOWN),
            raw_down.quantize(CENT, rounding=ROUND_UP),
        )
    return round_price(raw_up), round_price(raw_down)


@dataclass(frozen=True, slots=True)
class LotRule:
    """申报单位规则。"""

    min_lot: int
    step: int
    odd_lot_sell_allowed: bool = True


def lot_rule(code: str) -> LotRule:
    """买入最小申报数量与递增单位。

    - 科创板：200 股起，1 股递增；
    - 北交所：100 股起，1 股递增；
    - 主板/创业板：100 股起，100 股整数倍；
    - 卖出允许零股一次性卖出（`odd_lot_sell_allowed`）。
    """
    board = board_of(code)
    if board is Board.STAR:
        return LotRule(min_lot=200, step=1)
    if board is Board.BSE:
        return LotRule(min_lot=100, step=1)
    return LotRule(min_lot=100, step=100)


def validate_buy_qty(code: str, qty: int) -> tuple[bool, str | None]:
    """校验买入申报数量；返回 (是否合法, 不合法原因)。"""
    rule = lot_rule(code)
    if qty < rule.min_lot:
        return False, f"买入数量不足最小申报单位 {rule.min_lot} 股"
    if rule.step > 1 and qty % rule.step != 0:
        return False, f"买入数量必须为 {rule.step} 股的整数倍"
    return True, None


def validate_sell_qty(code: str, qty: int, holding_qty: int) -> tuple[bool, str | None]:
    """校验卖出申报数量：允许一次性卖出零股，但不得超过持仓。"""
    if qty <= 0:
        return False, "卖出数量必须为正"
    if qty > holding_qty:
        return False, "卖出数量超过持仓"
    rule = lot_rule(code)
    if qty < rule.min_lot and qty != holding_qty:
        return False, "零股只能一次性全部卖出"
    if qty != holding_qty and rule.step > 1 and qty % rule.step != 0:
        return False, f"卖出数量必须为 {rule.step} 股的整数倍（零股一次性卖出除外）"
    return True, None


@dataclass(frozen=True, slots=True)
class Fee:
    """一笔成交的费用明细（单位：元）。"""

    commission: Decimal   # 佣金（已含经手费、证管费，全佣）
    stamp_tax: Decimal    # 印花税（仅卖出）
    transfer_fee: Decimal  # 过户费（双边）
    total: Decimal

    def to_payload(self) -> dict[str, str]:
        return {
            "commission": str(self.commission),
            "stamp_tax": str(self.stamp_tax),
            "transfer_fee": str(self.transfer_fee),
            "total": str(self.total),
        }


COMMISSION_RATE = Decimal("0.00025")   # 万 2.5（全佣）
MIN_COMMISSION = Decimal(5)          # 单笔最低 5 元
STAMP_TAX_RATE = Decimal("0.0005")     # 卖出 0.05%
TRANSFER_FEE_RATE = Decimal("0.00001")  # 双边 0.001%


def calc_fee(
    side: Side | str,
    amount: Decimal | int | str,
    *,
    commission_rate: Decimal = COMMISSION_RATE,
    min_commission: Decimal = MIN_COMMISSION,
) -> Fee:
    """按成交金额计费。

    - 佣金：max(成交额 × 万2.5, 5)
    - 印花税：卖出成交额 × 0.05%（买入 0）
    - 过户费：成交额 × 0.001%（双边）
    """
    amt = Decimal(amount)
    if amt < 0:
        raise ValueError("成交金额不能为负")
    commission = round_price(amt * commission_rate)
    commission = max(commission, min_commission)
    stamp = round_price(amt * STAMP_TAX_RATE) if Side(side) is Side.SELL else Decimal("0.00")
    transfer = round_price(amt * TRANSFER_FEE_RATE)
    return Fee(
        commission=commission,
        stamp_tax=stamp,
        transfer_fee=transfer,
        total=commission + stamp + transfer,
    )
