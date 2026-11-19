from datetime import date

from app.marketdata.application.get_snapshot import GetLimitUpLadder
from app.shared.kernel.result import ToolResult


class _Pool:
    def __init__(self, stocks):
        self.stocks = stocks

    async def execute(self, trade_date=None, *, now=None):
        return ToolResult.ok_result(
            {
                "trade_date": "2026-11-19",
                "is_final": True,
                "count": len(self.stocks),
                "stocks": self.stocks,
                "notes": [],
            },
            as_of=None,
        )


class _Reasons:
    def __init__(self, rows, *, boom=False):
        self.rows = rows
        self.boom = boom

    async def execute(self, trade_date=None, *, now=None):
        if self.boom:
            raise RuntimeError("10jqka down")
        return ToolResult.ok_result({"trade_date": str(trade_date), "count": len(self.rows), "stocks": self.rows}, as_of=None)


def _stock(code, *, days, seal_ratio="0.01"):
    return {"code": code, "name": code, "board_count": days, "seal_ratio": seal_ratio}


async def test_ladder_merges_reason_and_sorts_by_seal_ratio():
    ladder = GetLimitUpLadder(
        _Pool([_stock("A", days=3, seal_ratio="0.02"), _stock("B", days=3, seal_ratio="0.05")]),
        reasons=_Reasons([{"code": "B", "reason": "机器人+减速器", "tags": ["机器人"]}]),
    )
    result = await ladder.execute(date(2026, 11, 19))
    level = result.fact["ladder"][0]
    assert [row["code"] for row in level["stocks"]] == ["B", "A"]
    assert level["stocks"][0]["reason"] == "机器人+减速器"
    assert level["stocks"][0]["tags"] == ["机器人"]
    assert "reason" not in level["stocks"][1]


async def test_ladder_survives_reason_failure():
    ladder = GetLimitUpLadder(_Pool([_stock("A", days=1)]), reasons=_Reasons([], boom=True))
    result = await ladder.execute(date(2026, 11, 19))
    assert result.fact["ladder"][0]["stocks"][0]["code"] == "A"
    assert result.fact["max_days"] == 1
