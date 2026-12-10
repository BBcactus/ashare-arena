"""盘中全市场选股扫描的批量快照用例（S1）。

内部用例，**不是 MCP 工具**：返回 `LiveScreenQuoteBatch` 原样，由 analysis 的
`ScanLiveScreen`（S2）求值、判定覆盖率与 gap；这里不平铺成 `ToolResult`。
"""
from __future__ import annotations

from collections.abc import Sequence

from app.marketdata.domain.models import LiveScreenQuoteBatch
from app.marketdata.domain.ports import LiveScreenQuotePort


class GetLiveScreenQuotes:
    """一次全市场快照：≈56 批 × 100 只，失败批次由调用方记 gap。"""

    def __init__(self, port: LiveScreenQuotePort) -> None:
        self._port = port

    async def execute(self, codes: Sequence[str]) -> LiveScreenQuoteBatch:
        return await self._port.get_live_screen_quotes(codes)
