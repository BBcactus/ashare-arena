"""板块日 K 历史解析（`90.BKxxxx` kline/get，回补 sector_daily 历史 share 用）。

背景：`fflow/daykline`（资金流）没有成交额，板块成交额只在 `kline/get` 的 f57。
2026-12-07 实测 BK0475 可回溯 70 个交易日、单位元。这里用桩替掉 `_get_json`，断言：

1. secid 走 `90.` 前缀、`klt=101`、limit 夹到 250、取 11 个 fields2；
2. f57 成交额 / f53 收盘 / f59 涨跌幅按位置解析；
3. 缺列、坏日期、成交额或收盘为空的整行丢弃（不写 0）；
4. 全空抛 `DataUnavailable`，非 BK 代码抛 `InvalidArgument`。
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
from app.shared.kernel.errors import DataUnavailable, InvalidArgument


def _adapter(klines: list[str] | None, calls: list[dict[str, Any]]) -> EastmoneyAdapter:
    adapter = EastmoneyAdapter(httpx.AsyncClient(), install_edge=False)

    async def fake_get_json(url: str, params: dict[str, Any], *, endpoint: str) -> dict[str, Any]:
        calls.append({"url": url, "params": params, "endpoint": endpoint})
        return {"data": {"klines": klines} if klines is not None else None}

    adapter._get_json = fake_get_json  # type: ignore[method-assign]
    return adapter


async def test_parses_amount_and_close() -> None:
    calls: list[dict[str, Any]] = []
    adapter = _adapter(
        [
            "2026-12-03,4559.58,4561.02,4589.73,4534.18,34809298,28362817600.00,1.22,0.02,1.10,0.26",
            "2026-12-04,4562.93,4579.29,4583.90,4511.84,48641122,42706684182.00,1.58,0.40,18.27,0.37",
        ],
        calls,
    )
    points = await adapter.get_sector_kline_history("bk0475", days=60)

    assert [p.trade_date for p in points] == [date(2026, 12, 3), date(2026, 12, 4)]
    assert points[0].amount == Decimal("28362817600.00")
    assert points[1].close == Decimal("4579.29")
    assert points[1].change_pct == Decimal("0.0040")

    sent = calls[0]["params"]
    assert sent["secid"] == "90.BK0475"
    assert sent["klt"] == "101"
    assert sent["lmt"] == "60"
    assert sent["fields2"].count(",") == 10


async def test_limit_is_capped() -> None:
    calls: list[dict[str, Any]] = []
    adapter = _adapter(["2026-12-04,1,2,3,4,5,6,7,8,9,10"], calls)
    await adapter.get_sector_kline_history("BK0475", days=9999)
    assert calls[0]["params"]["lmt"] == "250"


async def test_bad_rows_are_dropped() -> None:
    calls: list[dict[str, Any]] = []
    adapter = _adapter(
        [
            "2026-12-04,1,2,3,4,5,6,7,8,9,10",          # 正常
            "not-a-date,1,2,3,4,5,6,7,8,9,10",          # 坏日期
            "2026-12-03,1,2",                            # 缺列
            "2026-12-02,1,2,3,4,5,-,7,8,9,10",           # 成交额为 "-"
            "2026-12-01,1,-,3,4,5,6,7,8,9,10",           # 收盘为 "-"
        ],
        calls,
    )
    points = await adapter.get_sector_kline_history("BK0475", days=5)
    assert [p.trade_date for p in points] == [date(2026, 12, 4)]


async def test_empty_payload_raises() -> None:
    adapter = _adapter(None, [])
    with pytest.raises(DataUnavailable):
        await adapter.get_sector_kline_history("BK0475", days=5)


async def test_non_board_code_rejected() -> None:
    adapter = _adapter(["2026-12-04,1,2,3,4,5,6,7,8,9,10"], [])
    with pytest.raises(InvalidArgument):
        await adapter.get_sector_kline_history("600519", days=5)
