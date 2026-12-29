"""同日成分与个股日线的本地水位口径，不生成官方板块指数 OHLC。"""

from collections import defaultdict
from datetime import time
from decimal import Decimal

from app.shared.kernel.time import combine_cn


def local_sector_water(rows: list[dict]) -> list[dict]:
    groups = defaultdict(list)
    for row in rows:
        groups[(row["snapshot_date"], row["kind"])].append(row)
    result = []
    for (day, kind), boards in groups.items():
        expected = max(row["expected_boards"] for row in boards)
        complete = (
            expected > 0
            and len(boards) == expected
            and all(row["expected_boards"] == expected for row in boards)
            and all(
                row["member_count"] > 0
                and row["priced_count"] == row["member_count"]
                and row["amount"] is not None
                and row["amount"] >= 0
                for row in boards
            )
        )
        total = sum((row["amount"] or Decimal(0) for row in boards), Decimal(0))
        for row in boards:
            amount = (
                row["amount"]
                if row["member_count"] > 0
                and row["priced_count"] == row["member_count"]
                and row["amount"] is not None
                and row["amount"] >= 0
                else None
            )
            result.append(
                {
                    "board_code": row["board_code"],
                    "trade_date": day,
                    "kind": kind,
                    "board_name": row["board_name"],
                    "amount": amount,
                    "share": (amount / total).quantize(Decimal("0.0001"))
                    if complete and total > 0
                    else None,
                    "member_count": row["member_count"],
                    "priced_count": row["priced_count"],
                    "universe_complete": complete,
                    "source": "local_members_daily",
                    "as_of": combine_cn(day, time(15, 0)),
                }
            )
    return result
