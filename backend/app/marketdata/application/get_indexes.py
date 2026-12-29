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
#: `secids -> {secid: IndexQuote}`。容器注入 `IndexQuoteCache.get`（10s 进程缓存；
#: routed 模式下底层是 `INDEX_QUOTE` 能力路由，东财失败整组切腾讯）。
#: 上游不可用时抛异常，由用例降级为「只回日线」。
LiveQuotes = Callable[[list[str]], Awaitable[dict[str, IndexQuote]]]

GROUPS = index_catalog.GROUPS
GROUP_LABELS = index_catalog.GROUP_LABELS

#: 腾讯 `INDEX_QUOTE` 覆盖的 6 个指数（与 `tencent.INDEX_SYMBOLS` 同步），
#: 只用于 `live_missing` 文案：切到备源后其余指数会缺报价，必须说清是覆盖范围。
TENCENT_INDEX_COVERAGE = "上证/深成/创业板/科创50/北证50/沪深300"

_EVIDENCE = (
    "本地库 index_kline / overseas_kline；国内由每日 index 采集写入（15:05 后定格），"
    "外盘由 overseas 采集写入（每日 06:00 后增量）；盘中按各市场自己的交易时段叠加"
    "INDEX_QUOTE 能力路由选出的实时报价（eastmoney/tencent，10s 缓存，"
    "报价时间戳须晚于日线才采用）；"
    "涨跌幅 = close/prev_close-1"
)


def _live_missing_reason(quotes: dict[str, IndexQuote]) -> str:
    """「实时源没这只指数」的原因：区分上游没给 vs 备源覆盖不到。

    `INDEX_QUOTE` 整组切到腾讯后（partial：只覆盖 6 个指数），非这 6 个标的与
    全部外盘都会缺报价。整批都来自腾讯时必须让调用方知道是**覆盖范围**而不是
    上游异常，否则会把「备源本来就没有」误读成「盘中行情停摆」。
    """
    sources = {getattr(quote, "source", None) for quote in quotes.values()}
    if sources == {"tencent"}:
        return (
            "实时源无该指数报价（备源腾讯仅覆盖 6 个指数："
            f"{TENCENT_INDEX_COVERAGE}）"
        )
    return "实时源无该指数报价"


class ListIndexes:
    """按分区返回全部指数的最新两根日线（含缺失标记）。"""

    def __init__(
        self,
        repo_scope: RepoScope,
        calendar: object | None = None,
        live: LiveQuotes | None = None,
        *,
        clock: Callable[[], datetime] = now_cn,
    ) -> None:
        self._repo_scope = repo_scope
        self._calendar = calendar
        self._live = live
        # `clock` 只为测试注入固定时刻（路由不传 `now`）；生产默认 `now_cn`。
        self._clock = clock

    async def execute(self, group: str = "all", *, now: datetime | None = None) -> ToolResult:
        wanted = (group or "all").strip().lower()
        if wanted != "all" and wanted not in GROUPS:
            raise InvalidArgument(
                f"group 仅支持 all / {' / '.join(GROUPS)}"
            )
        moment = now or self._clock()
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
        gaps.append(
            "国内日线盘中为最新一根、15:05 后定格；港股/外盘/期货在各自交易时段叠加东财实时报价，"
            "休市时显示最近收盘（日线）；上游无 f124 时退化为按会话判定"
        )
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
            # 交易时段本该有实时价却没拿到时的原因（唤醒 prompt 据此写「实时不可用」）；
            # 不需要实时（休市/收盘后）与叠加成功都留 None。
            "live_missing": None,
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
            "live_missing": None,
            "continuous": defn.continuous,
        }

    async def _overlay_live(
        self, built: list[tuple[index_catalog.IndexDef, dict]], now: datetime
    ) -> None:
        """把盘中实时报价叠到「日线还没跟上」的行上；上游失败只 warning，不抛。

        「该打实时却没打成」的原因写在 `item["live_missing"]` 上：唤醒 prompt 要据此
        明确告诉 agent「这是回落的收盘价，不是此刻的盘中价」，不能让旧值冒充实时。
        """
        wanted = [(defn, item) for defn, item in built if self._needs_live(defn, item, now)]
        if not wanted:
            return
        if self._live is None:
            for _, item in wanted:
                item["live_missing"] = "实时通道未配置"
            return
        secids = list(dict.fromkeys(defn.secid for defn, _ in wanted))
        try:
            quotes = await self._live(secids)
        except Exception as exc:  # noqa: BLE001 - 实时源不可用要回落日线，不能 500
            logger.warning("指数实时报价获取失败，回落日线：%s", exc)
            reason = f"实时源不可用（{type(exc).__name__}）"
            for _, item in wanted:
                item["live_missing"] = reason
            return
        if not isinstance(quotes, dict):
            quotes = {quote.secid: quote for quote in quotes}
        for defn, item in wanted:
            quote = quotes.get(defn.secid)
            if quote is None:
                item["live_missing"] = _live_missing_reason(quotes)
                continue
            item["live_missing"] = self._apply_quote(defn, item, quote, now)

    def _needs_live(self, defn: index_catalog.IndexDef, item: dict, now: datetime) -> bool:
        """这一行此刻是否应该有比本地日线更新的价格。

        两段判断：
        1. 本地行没定格（当日半截日线 / 自有指数）或压根没数据 → 必打实时；
        2. 本地行已定格（上一会话收盘）→ 判断该标的**自己的**会话是否正在进行：
           - A 股用交易日历（本地休市表只排 A 股）：上一个交易日之后的下一个交易日
             已到来且尚未收盘才打。上周五的行在周一盘中仍 `final=True`，所以
             「全 final 就整组跳过」会让整张大盘卡停在周五（137 上 v1 的 bug）。
           - 港股/外盘/期货/汇率用各自的会场（`index_catalog.is_session_open`）：
             硬套 A 股日历会在周一上午把上周五的美股收盘标成 live，而 A 股日历也
             判不了美股节假日；节假日由第 3 段的「报价时间戳须晚于日线」兜底。
        """
        if not item["available"] or not item["final"]:
            return True
        if defn.series != "index_kline":
            return index_catalog.is_session_open(defn, now)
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

    def _apply_quote(
        self, defn: index_catalog.IndexDef, item: dict, quote: IndexQuote, now: datetime
    ) -> str | None:
        """叠加一条实时报价；**没叠上时返回原因**（`None` = 已采用）。"""
        price = _float(quote.price)
        if price is None:
            return "实时源无有效价格"  # 停牌/无报价：保留日线值，绝不拿 0 顶上
        if not _is_newer_than_bar(defn, quote, item, now):
            # 上游缓存/延迟/节假日：报价不比库里那根日线新，标 live 就是假实时。
            return "实时报价未更新（仍是上一次收盘）"
        prev_close = _float(quote.prev_close)
        if prev_close is None:
            prev_close = item.get("prev_close")
        change_pct = _float(quote.change_pct)
        item["available"] = True
        item["price"] = price
        item["close"] = price
        item["prev_close"] = prev_close
        same_day = _parse_date(item.get("trade_date")) == index_catalog.session_trade_date(
            defn, quote.as_of
        )
        for field in ("open", "high", "low"):
            value = getattr(quote, field)
            item[field] = (
                _float(value) if value is not None else item.get(field) if same_day else None
            )
        # 开盘价必须跟实时报价一起换：库里那根日线是**上一交易日**的，只叠 price/high/low
        # 而漏了 open，就会出现「open 是上周五、high/low 是今天」的越界
        # （2026-11-30 现场：sh open=3482.38 < 今日 low=3592.51，物理不可能）。
        # quote.open 缺失时仅保留同日 index_kline.open；不得拿上一交易日的 open 冒充。
        if item["open"] is not None and (
            (item["low"] is not None and item["open"] < item["low"])
            or (item["high"] is not None and item["open"] > item["high"])
        ):
            item["open"] = None
        item["change"] = _round(price - prev_close) if prev_close is not None else None
        item["change_pct"] = change_pct if change_pct is not None else _pct(price, prev_close)
        item["as_of"] = _iso(quote.as_of)
        if quote.as_of is not None:
            # 交易日必须跟报价时点一致：周一 10:00 的 A 股报价要算周一，不能留在
            # 库里那根周五的 trade_date；美股按纽约日期取，不能按北京日期推到「次日」。
            item["trade_date"] = index_catalog.session_trade_date(defn, quote.as_of).isoformat()
        item["ingested_at"] = _iso(quote.ingested_at)
        item["source"] = "live"
        item["final"] = False
        item["stale"] = False
        return None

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


def _is_newer_than_bar(
    defn: index_catalog.IndexDef, quote: IndexQuote, item: dict, now: datetime
) -> bool:
    """报价是否比库里那根日线新，且属于「当前这个交易会话」。

    日线已定格时，它代表的时点就是 `item["as_of"]`（收盘时刻）；报价自带 `f124`
    时间戳，只有晚于它才算「新的盘中价」。上游缓存、延迟、节假日休市都会让
    `f124` 停在上一次收盘，这时必须回落日线，不能标 live。

    第二道闸是会话日一致：上游冻结在收盘后几分钟（报价比日线新、但仍是上一
    会话）时，只比时间戳会把它标成今天的盘中价；要求报价与此刻归属于同一
    交易日（按标的所在时区折算，见 `session_trade_date`）才能拦住。

    例外：日线未定格（当日半截日线）或不带报价时间（`f124` 缺失，`as_of`
    退化为采集时刻）——前者本来就该被盘中值覆盖，后者无从证明新鲜度，按会话
    判定已经打过上游，直接采用（退化行为见 docs/design/market-indexes.md）。
    """
    if not item.get("final"):
        return True
    bar_moment = _parse_moment(item.get("as_of"))
    if bar_moment is None or quote.as_of is None:
        return True
    if quote.as_of <= bar_moment:
        return False
    return index_catalog.session_trade_date(defn, quote.as_of) >= index_catalog.session_trade_date(
        defn, now
    )


def _parse_moment(value: object) -> datetime | None:
    """`as_of` 是带时区的 ISO 串（`_moment_iso` 产出），也容忍 datetime。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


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
