"""全量指数分区列表：行情页「大盘 + 外盘合成一张卡片」与「全部行情页」的唯一数据源。

一次窗口查询取每个 key 最新两根：国内走 `index_kline`，外盘/港股/期货/汇率走
`overseas_kline`（两个查询，不是每个指数一个查询）。缺数据的标的不隐藏——照常返回
`available=false` + `price=null`，并把缺口写进 `gap`，前端才能画出「待补采」而不是空列表。

涨跌幅一律用 `close/prev_close - 1` 现算：`overseas_kline.change_pct` 历史行是百分数、
实时行是比例，直接读会差 100 倍（见 `docs/design/market-indexes.md`）。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime, timedelta

from app.marketdata.application.get_overseas import _is_stale
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import IndexQuote
from app.marketdata.domain.trading_days import market_session, next_trading_day
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]
#: `secids -> {secid: IndexQuote}`。容器注入 `EastmoneyAdapter.get_index_quotes`；
#: 上游不可用时抛异常，由用例降级为「只回日线」。
LiveQuotes = Callable[[list[str]], Awaitable[dict[str, IndexQuote]]]

GROUPS = index_catalog.GROUPS
GROUP_LABELS = index_catalog.GROUP_LABELS

_EVIDENCE = (
    "本地库 index_kline / overseas_kline；国内由每日 index 采集写入（15:05 后定格），"
    "盘中缺口叠加东财实时报价（10s 缓存）；外盘由 overseas 采集写入（每日 06:00 后增量）；"
    "涨跌幅 = close/prev_close-1"
)


class ListIndexes:
    """按分区返回全部指数的最新两根日线（含缺失标记）。"""

    def __init__(
        self,
        repo_scope: RepoScope,
        calendar: object | None = None,
        live: LiveQuotes | None = None,
    ) -> None:
        self._repo_scope = repo_scope
        self._calendar = calendar
        self._live = live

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
        built: list[tuple[index_catalog.IndexDef, dict]] = []
        for name in chosen:
            items = []
            for defn in index_catalog.group_defs(name):
                if defn.series == "index_kline":
                    item = self._cn_item(defn, cn_index.get(defn.key) or [], moment)
                else:
                    item = self._overseas_item(defn, overseas_index.get(defn.secid), moment)
                built.append((defn, item))
                items.append(item)
            sections.append({"group": name, "label": GROUP_LABELS[name], "items": items})

        # 盘中实时只叠加在「此刻应该有、但日线还没落」的行上；want 为空时一次上游都不打。
        await self._overlay_live(built, moment)

        missing: list[str] = []
        available = 0
        for defn, item in built:
            if item["available"]:
                available += 1
            else:
                missing.append(f"{defn.name}({defn.key})")

        gaps: list[str] = []
        if missing:
            gaps.append("本地无日线：" + "、".join(missing) + "（需先跑采集，不是 0）")
        gaps.append("国内日线盘中为最新一根、15:05 后定格，缺口叠加东财实时报价；外盘/期货为上一交易日，06:00 后更新")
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

    async def _overlay_live(
        self, built: list[tuple[index_catalog.IndexDef, dict]], now: datetime
    ) -> None:
        """把盘中实时报价叠到「日线还没跟上」的行上；上游失败只 warning，不抛。"""
        if self._live is None:
            return
        wanted = [(defn, item) for defn, item in built if self._needs_live(defn, item, now)]
        if not wanted:
            return
        secids = list(dict.fromkeys(defn.secid for defn, _ in wanted))
        try:
            quotes = await self._live(secids)
        except Exception as exc:  # noqa: BLE001 - 实时源不可用要回落日线，不能 500
            logger.warning("指数实时报价获取失败，回落日线：%s", exc)
            return
        if not isinstance(quotes, dict):
            quotes = {quote.secid: quote for quote in quotes}
        for defn, item in wanted:
            quote = quotes.get(defn.secid)
            if quote is not None:
                self._apply_quote(item, quote)

    def _needs_live(self, defn: index_catalog.IndexDef, item: dict, now: datetime) -> bool:
        """这一行此刻是否应该有比本地日线更新的价格。

        两段判断：
        1. 本地行没定格（当日半截日线 / 自有指数）或压根没数据 → 必打实时；
        2. 本地行已定格（上一会话收盘）→ 只有当**下一个交易会话已经到来且尚未收盘**
           时才打。上周五的行在周一盘中仍然 `final=True`，所以「全 final 就整组跳过」
           会让整张大盘卡停在周五（137 上 v1 的 bug）。

        外盘/港股/期货不走第 2 段：本地休市表只排 A 股，判断不了它们的「下一会话」，
        硬套 A 股日历会在周一上午把上周五的收盘价标成 live。它们的半截日线仍走第 1 段。
        """
        if not item["available"] or not item["final"]:
            return True
        if defn.series != "index_kline":
            return False
        trade_date = _parse_date(item.get("trade_date"))
        if trade_date is None:
            return True
        try:
            upcoming = next_trading_day(trade_date)
        except ValueError:  # 休市表异常：宁可不打上游，也不把接口拖挂
            return False
        if upcoming > now.date():
            return False
        close = index_catalog.close_moment(defn, upcoming)
        return close is not None and now < close

    @staticmethod
    def _apply_quote(item: dict, quote: IndexQuote) -> None:
        price = _float(quote.price)
        if price is None:
            return  # 停牌/无报价：保留日线值，绝不拿 0 顶上
        prev_close = _float(quote.prev_close)
        if prev_close is None:
            prev_close = item.get("prev_close")
        change_pct = _float(quote.change_pct)
        item["available"] = True
        item["price"] = price
        item["close"] = price
        item["prev_close"] = prev_close
        if quote.high is not None:
            item["high"] = _float(quote.high)
        if quote.low is not None:
            item["low"] = _float(quote.low)
        item["change"] = _round(price - prev_close) if prev_close is not None else None
        item["change_pct"] = change_pct if change_pct is not None else _pct(price, prev_close)
        item["as_of"] = _iso(quote.as_of)
        item["ingested_at"] = _iso(quote.ingested_at)
        item["source"] = "live"
        item["final"] = False
        item["stale"] = False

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


def _parse_date(value: object) -> date | None:
    """`trade_date` 可能是 date / datetime / ISO 字符串（live 行与库行不同）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None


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
