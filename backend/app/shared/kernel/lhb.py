"""龙虎榜（LHB）跨域共享口径：投资者分类伪席位的稳定标识与识别词。

「严重异常波动」榜东财不发行营业部席位，而是五类投资者分类行（深股通投资者 /
其他自然人 / 中小投资者 / 自然人 / 机构投资者），且类别相互重叠（自然人 =
中小投资者 + 其他自然人），席位级求和 / 展示必须整行剔除。判据以**稳定标识
`seat_code`** 为准，名称枚举只在 code 缺失时兜底。

为什么放 shared 而不是 marketdata 私有常量：两个域消费同一判据——
marketdata 的派生/展示剔除（`application/lhb_stats.py`）与 system 的数据健康
巡检（发现上游更换了分类行 code，见 `system/domain/data_health.py`）。各存一份
会在上游换码时让两处判据漂移，巡检本身也就失去意义。
"""
from __future__ import annotations

#: 「严重异常波动」榜投资者分类行的 OPERATEDEPT_CODE（上游东财取值）。
#: 2026-11-30 `300044` 记录的 10 行席位全部同码、当时全库唯一一例；2026-12-08
#: `000826` / `300338` 两条记录同样全部同码。上游换码时数据健康看板会报警
#: （`system/domain/data_health.py` 的投资者分类行巡检），确认后在这里补新码。
INVESTOR_CATEGORY_SEAT_CODES = frozenset({"10000128629"})
#: 分类行名称（仅在 `seat_code` 缺失时兜底；有 code 时只认 code）。
INVESTOR_CATEGORY_SEAT_NAMES = frozenset(
    {"自然人", "中小投资者", "其他自然人", "机构投资者", "沪股通投资者", "深股通投资者"}
)
#: 「严重异常波动」榜的上榜原因标记：这类榜东财发的是投资者分类行而不是营业部席位。
#: 数据健康巡检用它圈定「本该出现分类行」的记录（见 docs/data-model.md 投资者分类行一节）。
INVESTOR_CATEGORY_BOARD_REASON_MARKER = "严重异常"
