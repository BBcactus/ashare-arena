"""板块成分股行情的口径（纯函数，不连库）。

「最新」指**每只成分股在 `kline_daily` 里的最后一根日线**，不是全市场同一个交易日：

- 正常交易的股票，最后一根就是全市场最新交易日；
- 停牌股停在停牌前最后一个交易日，`trade_date` 会早于 `fact.trade_date`；
- `kline-daily` 全市场约 5900 只 × 0.9s，一天采不完、跨日续跑（roadmap #9），
  采集滞后同样表现为更早的 `trade_date`。所以 `stale=true` 只能说「这根不是板块
  最新交易日的」，**不能据此断言停牌**；
- 没有日线的成分（B 股 / 新股 / 退市太久）价格、涨跌幅、成交额全为 `null`，不填 0。

价格口径：取 `kline_daily.close`（不复权原价，真实成交价），不用 `adj_*` / `hfq_*`
派生列；`change_pct` 是比例（0.0512 = +5.12%），`amount` 单位是元。

换手率：取仓储算好的 `turnover_pct`（`domain/turnover.py` 的唯一口径：当日成交量 ÷
最新流通股本，比例 4 位）；缺流通股本或当日没有成交 → `null`，不填 0，并计入
`turnover_missing_count`。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any


def _num(value: Any) -> str | None:
    return None if value is None else str(value)


def latest_quote_date(rows: Iterable[Mapping[str, Any]]) -> date | None:
    """成分股里最新的那根日线日期；一只都没有就是 None。"""
    dates = [row.get("trade_date") for row in rows]
    return max((day for day in dates if isinstance(day, date)), default=None)


def member_quote_payload(row: Mapping[str, Any], latest: date | None) -> dict[str, Any]:
    """单只成分股的行情字段：缺数据给 null，不填 0。"""
    trade_date = row.get("trade_date")
    price = row.get("price")
    bar_date = trade_date if isinstance(trade_date, date) else None
    return {
        "sector_code": row.get("sector_code"),
        "code": row["code"],
        "name": row.get("name") or row["code"],
        "board_name": row.get("board_name"),
        "price": _num(price),
        "change_pct": _num(row.get("change_pct")),
        "amount": _num(row.get("amount")),
        "turnover_pct": _num(row.get("turnover_pct")),
        "trade_date": bar_date.isoformat() if bar_date else None,
        "quote_missing": price is None,
        "stale": bool(bar_date is not None and latest is not None and bar_date < latest),
    }


def build_member_quote_rows(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """把仓储行整理成接口字段 + 口径计数。

    返回的 `trade_date` 是成分股行情的最新交易日（板块层面），每行自己的
    `trade_date` 才是该股最后一根日线；两者不同即 `stale=true`。
    """
    rows = list(rows)
    latest = latest_quote_date(rows)
    members = [member_quote_payload(row, latest) for row in rows]
    return {
        "trade_date": latest.isoformat() if latest else None,
        "members": members,
        "missing_quote_count": sum(1 for member in members if member["quote_missing"]),
        "stale_count": sum(1 for member in members if member["stale"]),
        "turnover_missing_count": sum(
            1 for member in members if member["turnover_pct"] is None
        ),
    }


__all__ = ["build_member_quote_rows", "latest_quote_date", "member_quote_payload"]
