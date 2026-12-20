"""批量量比读用例（watch 阈值条件 `volume_ratio` 用）。

量比是东财 `ulist.np/get` 的 `f10` 字段（multiple：`2.0` = 2 倍，非百分数）。
不新增采集表：watch 评估每轮按需取「配置了 `volume_ratio` 条件的代码」的量比，
上游不可用由调用方记 gap（缺数据不当 0）。
"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Protocol, runtime_checkable


@runtime_checkable
class VolumeRatioPort(Protocol):
    """批量量比端口：拿不到的代码不出现在返回里（缺数据不当 0）。"""

    async def get_volume_ratios(self, codes: Sequence[str]) -> dict[str, Decimal]: ...


class GetVolumeRatios:
    """批量取当前量比（multiple，2.0 = 2 倍）。"""

    def __init__(self, port: VolumeRatioPort) -> None:
        self._port = port

    async def execute(self, codes: Sequence[str]) -> dict[str, Decimal]:
        if not codes:
            return {}
        return await self._port.get_volume_ratios(codes)
