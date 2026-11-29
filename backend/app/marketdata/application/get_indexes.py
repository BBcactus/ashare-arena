"""全量指数分区列表：行情页「大盘 + 外盘合成一张卡片」与「全部行情页」的唯一数据源。

一次窗口查询取每个 key 最新两根：国内走 `index_kline`，外盘/港股/期货/汇率走
`overseas_kline`（两个查询，不是每个指数一个查询）。缺数据的标的不隐藏——照常返回
`available=false` + `price=null`，并把缺口写进 `gap`，前端才能画出「待补采」而不是空列表。

涨跌幅一律用 `close/prev_close - 1` 现算：`overseas_kline.change_pct` 历史行是百分数、
实时行是比例，直接读会差 100 倍（见 `docs/design/market-indexes.md`）。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timedelta

from app.marketdata.application.get_overseas import _is_stale
from app.marketdata.domain import index_catalog
from app.marketdata.domain.trading_days import market_session
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

GROUPS = index_catalog.GROUPS
GROUP_LABELS = index_catalog.GROUP_LABELS

_EVIDENCE = (
    "本地库 index_kline / overseas_kline；国内由每日 index 采集写入（15:05 后定格），"
    "外盘由 overseas 采集写入（每日 06:00 后增量）；涨跌幅 = close/prev_close-1"
)


class ListIndexes:
    """按分区返回全部指数的最新两根日线（含缺失标记）。"""

    def __init__(self, repo_scope: RepoScope, calendar: object | None = None) -> None:
        self._repo_scope = repo_scope
        self._calendar = calendar

    async def execute(self, group: str = "all", *, now: datetime | None = None) -> ToolResult:
        wanted = (group or "all").strip().lower()
        if wanted != "all" and wanted not in GROUPS:
            raise InvalidArgument(
                f"group 仅支持 all / {' / '.join(GROUPS)}"
            )
        moment = now or now_cn()
        chosen = [wanted] if wanted != "all" else list(GROUPS)

        cn_keys = [d.key for d in index_catalog.index_defs()]
        try:
            async with self._repo_scope() as repo:
                cn_bars = await repo.latest_index_bars(cn_keys)  # type: ignore[attr-defined]
                overseas_bars = await repo.latest_overseas()  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - 缺表/缺库要转 gap，不能 500
            logger.warning("读取指数列表失败: %s", exc)
            return ToolResult(
                fact={"group": wanted, "groups": [], "count": 0},
                gap=f"本地库读取指数列表失败：{exc}",
                evidence=_EVIDENCE,
                as_of=moment,
            )

        cn_index = {key: rows for key, rows in cn_bars.items()}
        overseas_index = {row["secid"]: row for row in overseas_bars}

        sections: list[dict] = []
        missing: list[str] = []
        available = 0
        for name in chosen:
            items = []
            for defn in index_catalog.group_defs(name):
                if defn.series == "index_kline":
                    item = self._cn_item(defn, cn_index.get(defn.key) or [], moment)
                else:
                    item = self._overseas_item(defn, overseas_index.get(defn.secid), moment)
                if item["available"]:
                    available += 1
                else:
                    missing.append(f"{defn.name}({defn.key})")
                items.append(item)
            sections.append({"group": name, "label": GROUP_LABELS[name], "items": items})

        gaps: list[str] = []
        if missing:
            gaps.append("本地无日线：" + "、".join(missing) + "（需先跑采集，不是 0）")
        gaps.append("国内日线盘中为最新一根、15:05 后定格；外盘/期货为上一交易日，06:00 后更新")
        session = market_session(moment)
        return ToolResult(
            fact={
                "group": wanted,
                "session": {
                    "label": session.label,
                    "is_trading_day": session.is_trading_day,
                    "holiday": session.holiday,
                },
                "groups": sections,
                "count": available,
            },
            gap="；".join(gaps),
            evidence=_EVIDENCE,
            as_of=moment,
        )

    def _cn_item(self, defn: index_catalog.IndexDef, rows: list[dict], now: datetime) -> dict:
        row = rows[-1] if rows else None
        prev = rows[-2] if len(rows) > 1 else None
        price = _float(row.get("close")) if row else None
        prev_close = _float(prev.get("close")) if prev else None
        trade_date = row.get("trade_date") if row else None
        final = bool(trade_date) and index_catalog.is_final(defn, trade_date, now)
        return {
            "key": defn.key,
            "name": defn.name,
            "secid": defn.secid,
            "market": defn.market,
            "groups": list(defn.groups),
            "currency": defn.currency,
            "chart": defn.chart,
            "series": defn.series,
            "available": row is not None and price is not None,
            "price": price,
            "open": _float(row.get("open")) if row else None,
            "high": _float(row.get("high")) if row else None,
            "low": _float(row.get("low")) if row else None,
            "close": price,
            "prev_close": prev_close,
            "change": _round(price - prev_close) if price is not None and prev_close is not None else None,
            "change_pct": _pct(price, prev_close),
            "trade_date": trade_date.isoformat() if trade_date else None,
            "as_of": _moment_iso(defn, trade_date) if trade_date else None,
            "ingested_at": _iso(row.get("ingested_at")) if row else None,
            "source": "db",
            "final": final,
            "stale": self._cn_stale(trade_date, final, now) if trade_date else False,
            "continuous": defn.continuous,
        }

    def _overseas_item(
        self, defn: index_catalog.IndexDef, row: dict | None, now: datetime
    ) -> dict:
        price = _float(row.get("close")) if row else None
        prev_close = _float(row.get("prev_close")) if row else None
        trade_date = row.get("us_date") if row else None
        return {
            "key": defn.key,
            "name": defn.name,
            "secid": defn.secid,
            "market": defn.market,
            "groups": list(defn.groups),
            "currency": defn.currency,
            "chart": defn.chart,
            "series": defn.series,
            "available": row is not None and price is not None,
            "price": price,
            "open": _float(row.get("open")) if row else None,
            "high": _float(row.get("high")) if row else None,
            "low": _float(row.get("low")) if row else None,
            "close": price,
            "prev_close": prev_close,
            "change": _round(price - prev_close) if price is not None and prev_close is not None else None,
            "change_pct": _pct(price, prev_close),
            "trade_date": trade_date.isoformat() if trade_date else None,
            "as_of": _moment_iso(defn, trade_date) if trade_date else None,
            "ingested_at": _iso(row.get("ingested_at")) if row else None,
            "source": "db",
            # 外盘的“收盘”按各市场 CLOSE_AT 判定；数据本身是日线，不存在盘中值。
            "final": bool(trade_date) and index_catalog.is_final(defn, trade_date, now),
            "stale": _is_stale(defn.secid, trade_date, now) if trade_date else False,
            "continuous": defn.continuous,
        }

    def _cn_stale(self, latest: date | None, final: bool, now: datetime) -> bool:
        """落后「最近一个已收盘交易日」就算过期（交易日历优先，缺日历退回工作日推算）。"""
        if latest is None:
            return False
        expected: date | None = None
        calendar = self._calendar
        if calendar is not None and hasattr(calendar, "latest_on_or_before"):
            try:
                today = now.date()
                expected = calendar.latest_on_or_before(today)  # type: ignore[attr-defined]
                if not final and expected == today:
                    expected = calendar.prev_trading_day(today)  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - 日历不可用不该让接口失败
                expected = None
        if expected is None:
            today = now.date()
            defn = index_catalog.get_index("sh")
            expected = index_catalog.expected_trade_date(defn, now)
            if not final and expected == today:
                expected = _previous_weekday(today)
        return latest < expected


def _previous_weekday(day: date) -> date:
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _float(value: object) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _round(value: float) -> float:
    return round(value, 2)


def _pct(price: float | None, prev_close: float | None) -> float | None:
    if price is None or prev_close in (None, 0):
        return None
    return round(price / prev_close - 1, 6)


def _iso(value: object) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _moment_iso(defn: index_catalog.IndexDef, trade_date) -> str | None:
    moment = index_catalog.close_moment(defn, trade_date)
    return moment.isoformat() if moment is not None else None
