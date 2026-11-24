"""换手率口径：**成交量 / 流通股本**，全项目唯一实现。

为什么单独一个文件而不是塞进某个用例：换手率有三个来源（库里算、上游给、回测重算），
只要有一处口径飘了，同一只票在排行、板块成分、个股详情里就会显示三个数字。口径写在这里，
调用方只调函数、不自己写除法。

口径约定（`docs/data-model.md` §换手率）：

- 分子 = **当日成交量**（`kline_daily.volume`，单位**股**，不是手、不是均量）。
  用当日量是券商行情软件与东财 `f8` 的口径；用 5 日均量那是「活跃度」指标，不是换手率。
- 分母 = **最新一期流通股本**（`securities.float_shares`，单位**股**，不含限售股）。
  总股本算出来的叫「总股本换手率」，与行情软件对不上，本项目不用。
- 返回值是**比例**（`0.0512` = 5.12%），与 `RATIO` 列、上游百分数 ÷100 后的口径一致；
  格式化交给前端（`formatRatioPct`），别在这里乘 100。
- 任一侧缺失或 ≤ 0 → `None`。**缺数据不当 0**：0 换手率是「一字板没成交」这种真实现象，
  和「没采到流通股本」不能混成一个数字。

失真提醒：股本只在送转/解禁时变，快照过期会让换手率成倍偏高（10 送 10 后旧分母 → 2 倍）。
所以 `securities.float_shares_as_of` 要一起落库，出现「换手率 > 100% 的常态票」先查快照日。
"""
from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal

#: 与 `RATIO = Numeric(7, 4)`、上游两位小数百分数（÷100）同粒度：0.01%。
_TURNOVER_QUANT = Decimal("0.0001")


def turnover_rate(volume: int | None, float_shares: int | None) -> Decimal | None:
    """换手率 = 当日成交量(股) / 流通股本(股)，返回比例；缺任一侧返回 `None`。"""
    if volume is None or float_shares is None or volume <= 0 or float_shares <= 0:
        return None
    return (Decimal(volume) / Decimal(float_shares)).quantize(
        _TURNOVER_QUANT, rounding=ROUND_HALF_UP
    )
