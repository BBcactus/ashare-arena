"""搜索与指数快照：给顶栏、个股页、竞价页共用的两个轻接口。

口径：
- 搜索只查本地 `securities` / `sector_meta`（含拼音列），不走上游排行；
- 指数快照以**库里最新一根**为准；盘中若最新一根不是今天，才对单个指数补一次实时（不全量打上游）；
- 外盘按名字严格对齐 9 个，缺数据写 `unavailable`，绝不拿别的指数顶替。
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime

from app.marketdata.application.board_history import OVERSEAS_LABELS
from app.marketdata.domain import index_catalog
from app.marketdata.domain.ports import KlinePort, QuotePort
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import now_cn
from app.shared.kernel.trading_rules import exchange_of

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 旧快照的国内集合（key→名，声明顺序）。这是「快照 6 个」而不是全部 14 个国内指数：
#: `/market/index-snapshot` 与 agent watch 目标共用它，扩容会改顶栏与唤醒内容；
#: 要看全部指数走 `/market/indexes`。
INDEX_LABELS: dict[str, str] = index_catalog.snapshot_labels("index_kline")

class SearchMarket:
    """个股 + 板块的模糊搜索（代码/名称/全拼/首字母）。"""

    def __init__(self, repo_scope: RepoScope, quotes: QuotePort | None = None) -> None:
        self._repo_scope = repo_scope
        self._quotes = quotes

    async def execute(
        self, q: str, *, limit: int = 20, kind: str | None = None
    ) -> ToolResult:
        keyword = (q or "").strip()
        if len(keyword) < 1:
            raise InvalidArgument("q 不能为空")
        if limit < 1 or limit > 50:
            raise InvalidArgument("limit 必须在 1..50")
        notes: list[str] = []
        async with self._repo_scope() as repo:
            stocks = await repo.search_securities(keyword, limit=limit)  # type: ignore[attr-defined]
            sectors = await repo.search_sectors(keyword, kind=kind, limit=min(limit, 10))  # type: ignore[attr-defined]

        quotes = await self._quotes_for([row["code"] for row in stocks], notes)
        stock_items = []
        for row in stocks:
            quote = quotes.get(row["code"])
            stock_items.append(
                {
                    "code": row["code"],
                    "name": row["name"],
                    "board": row.get("board"),
                    "is_st": row.get("is_st"),
                    "price": jsonable(getattr(quote, "price", None)) if quote else None,
                    "change_pct": jsonable(getattr(quote, "change_pct", None)) if quote else None,
                }
            )

        sector_items = []
        seen_names: set[str] = set()
        for row in sectors:
            # 同一个名字可能来自东财行业/概念与申万，只留第一条（仓储已把有资金流的排前）
            if row["board_name"] in seen_names:
                continue
            seen_names.add(row["board_name"])
            sector_items.append(
                {
                    "sector_code": row["board_code"],
                    "sector_name": row["board_name"],
                    "kind": row.get("kind"),
                    "change_pct": jsonable(row.get("change_pct")),
                    "main_net": jsonable(row.get("main_net")),
                    "trade_date": jsonable(row.get("trade_date")),
                }
            )

        fact = {"q": keyword, "stocks": stock_items, "sectors": sector_items}
        as_of = now_cn()
        if not stock_items and not sector_items:
            return ToolResult.missing(
                "search.empty", evidence=f"没有匹配「{keyword}」的个股或板块", as_of=as_of
            )
        if self._quotes is not None and stocks and not quotes:
            notes.append("行情源不可用，搜索结果不含现价")
        return ToolResult.ok_result(
            fact,
            as_of=as_of,
            evidence="securities/sector_meta 拼音索引 + 实时行情（价格缺失留空）",
            notes=notes,
        )

    async def _quotes_for(self, codes: list[str], notes: list[str]) -> dict:
        return await fetch_quotes(self._quotes, codes, notes)


async def fetch_quotes(port: QuotePort | None, codes: list[str], notes: list[str]) -> dict:
    """批量补现价（搜索 / 代码解析共用）：行情源失败只记 note，不让读接口失败。"""
    if port is None or not codes:
        return {}
    try:
        quotes = await port.get_quotes(codes)
    except Exception:  # pragma: no cover - 行情缺失不该让搜索失败
        logger.exception("搜索补行情失败")
        notes.append("行情源不可用，搜索结果不含现价")
        return {}
    if isinstance(quotes, dict):
        return quotes
    return {getattr(quote, "code", ""): quote for quote in quotes}


class ResolveCode:
    """名称/拼音/代码 → 候选代码（多命中全给，不猜）。

    为什么单独一条读路径：agent 收到的常是「东晶电子」这种名称，而所有下单/行情工具
    都要 6 位代码。搜索接口顺手带板块与行情；这里只把它收敛成「候选 + 是否精确」，
    **命中多个就都返回**，让 agent 自己按涨幅/板块确认，而不是拿第一条当答案。
    """

    def __init__(self, repo_scope: RepoScope, quotes: QuotePort | None = None) -> None:
        self._repo_scope = repo_scope
        self._quotes = quotes

    async def execute(self, q: str, *, limit: int = 5) -> ToolResult:
        keyword = (q or "").strip()
        if not keyword:
            raise InvalidArgument("q 不能为空")
        if limit < 1 or limit > 20:
            raise InvalidArgument("limit 必须在 1..20")
        async with self._repo_scope() as repo:
            rows = await repo.search_securities(keyword, limit=limit)  # type: ignore[attr-defined]

        notes: list[str] = []
        quotes = await fetch_quotes(self._quotes, [row["code"] for row in rows], notes)
        lookup = keyword.lower()
        candidates = [
            {
                "code": row["code"],
                "name": row["name"],
                "exchange": exchange_of(row["code"]),
                "board": row.get("board"),
                "is_st": row.get("is_st"),
                "price": jsonable(getattr(quotes.get(row["code"]), "price", None)),
                "change_pct": jsonable(getattr(quotes.get(row["code"]), "change_pct", None)),
            }
            for row in rows
        ]
        if not candidates:
            return ToolResult.missing(
                "resolve.not_found",
                evidence=f"securities（本地库）没有匹配「{keyword}」的证券",
                as_of=now_cn(),
                notes=["换全称或拼音首字母（如 yhdz）；已知代码直接传 6 位代码"],
            )
        exact = next(
            (
                item
                for item in candidates
                if item["code"] == lookup or (item["name"] or "").lower() == lookup
            ),
            None,
        )
        fact = {
            "query": keyword,
            "count": len(candidates),
            "exact": exact is not None,
            "ambiguous": exact is None and len(candidates) > 1,
            "resolved": exact or (candidates[0] if len(candidates) == 1 else None),
            "candidates": candidates,
        }
        return ToolResult.ok_result(
            fact,
            as_of=now_cn(),
            evidence="securities 拼音索引 + 实时行情（价格缺失留空，不是 0）",
            notes=notes,
        )


class GetIndexSnapshot:
    """6 个 A 股指数的最新点位与开高低 + 10 个外盘指数（供顶栏指数带与首页卡片）。"""

    def __init__(self, kline: KlinePort | None, repo_scope: RepoScope) -> None:
        self._kline = kline
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        moment = now_cn()
        today = moment.date()
        async with self._repo_scope() as repo:
            bars = await repo.latest_index_bars(list(INDEX_LABELS))  # type: ignore[attr-defined]
            overseas = await repo.latest_overseas()  # type: ignore[attr-defined]

        notes: list[str] = []
        live_needed = [
            key
            for key in INDEX_LABELS
            if not bars.get(key) or bars[key][-1]["trade_date"] < today
        ]
        if live_needed and self._kline is not None and _in_session_window(moment):
            fetched = await asyncio.gather(
                *(self._live_index(key) for key in live_needed), return_exceptions=True
            )
            for key, result in zip(live_needed, fetched, strict=False):
                if isinstance(result, Exception) or not result:
                    continue
                bars[key] = result

        indexes = []
        for key, name in INDEX_LABELS.items():
            rows = bars.get(key) or []
            if not rows:
                indexes.append(
                    {"key": key, "name": name, "price": None, "open": None,
                     "high": None, "low": None, "change": None,
                     "change_pct": None, "as_of": None, "source": None,
                     "stale": False}
                )
                continue
            last = rows[-1]
            previous = rows[-2] if len(rows) > 1 else None
            price = float(last["close"]) if last.get("close") is not None else None
            previous_close = (
                float(previous["close"])
                if previous and previous.get("close") is not None
                else None
            )
            change = price - previous_close if price is not None and previous_close else None
            # 单位统一为 ratio（0.05 = 5%），与 /market/search 的 stocks[]/sectors[] 同口径
            # （`docs/standards/api-contract.md` §5.1；审计 C5）。
            change_pct = (
                float(last["change_pct"])
                if last.get("change_pct") is not None
                else (change / previous_close if change and previous_close else None)
            )
            indexes.append(
                {
                    "key": key,
                    "name": name,
                    "price": _round_price(price),
                    # 开高低与 price 取同一根日线：agent 报「开+0.98%/高+1.48%」时不必去
                    # quote_get 抓 OHLC，那会落到同码个股上（item 238）。
                    "open": _round_price(last.get("open")),
                    "high": _round_price(last.get("high")),
                    "low": _round_price(last.get("low")),
                    "change": round(change, 2) if change is not None else None,
                    "change_pct": round(change_pct, 4) if change_pct is not None else None,
                    "as_of": jsonable(last.get("trade_date")),
                    "source": last.get("source") or "db",
                    # 最新一根不是今天 = 展示的不是最新价，前端据此打「截至 MM-DD」
                    "stale": _is_stale(last.get("trade_date"), today),
                }
            )

        by_secid = {row["secid"]: row for row in overseas}
        overseas_items = []
        for secid, name in OVERSEAS_LABELS.items():
            row = by_secid.get(secid)
            if row is None:
                overseas_items.append(
                    {"name": name, "price": None, "change_pct": None,
                     "us_date": None, "source": None, "unavailable": True}
                )
                continue
            overseas_items.append(
                {
                    "name": name,
                    "price": float(row["close"]) if row.get("close") is not None else None,
                    "change_pct": round(float(row["change_pct"]), 4)
                    if row.get("change_pct") is not None
                    else None,
                    "us_date": jsonable(row.get("us_date")),
                    "source": "db",
                    "unavailable": False,
                }
            )

        missing = [item["name"] for item in overseas_items if item["unavailable"]]
        if missing:
            notes.append(f"外盘缺数据：{'、'.join(missing)}")

        minutes = moment.hour * 60 + moment.minute
        if minutes < 9 * 60 + 15:
            session = "closed"
        elif minutes < 9 * 60 + 30:
            session = "auction"
        elif 11 * 60 + 30 <= minutes < 13 * 60:
            session = "break"
        elif minutes < 15 * 60:
            session = "trading"
        else:
            session = "closed"
        fact = {
            "trade_date": jsonable(today),
            "session": session,
            "indexes": indexes,
            "overseas": overseas_items,
        }
        stale = [item for item in indexes if item["stale"]]
        if stale:
            notes.append(
                "指数最新数据不是今天："
                + "、".join(f"{item['name']} {item['as_of']}" for item in stale)
            )
        return ToolResult.ok_result(
            fact,
            as_of=now_cn(),
            evidence="index_kline 最新一根 + overseas_kline（盘中缺当日时按指数补实时；"
            "stale=true 表示展示的不是当日数据）",
            notes=notes,
        )

    async def _live_index(self, key: str) -> list[dict]:
        assert self._kline is not None
        bars = await self._kline.get_index_kline(key, count=2)
        rows: list[dict] = []
        for index, bar in enumerate(bars):
            previous = bars[index - 1].close if index > 0 else None
            close = bar.close
            change_pct = None
            if previous is not None and previous:
                change_pct = float((close - previous) / previous)
            trade_date = bar.as_of.date() if hasattr(bar.as_of, "date") else bar.as_of
            rows.append(
                {"code": key, "trade_date": trade_date, "open": bar.open,
                 "high": bar.high, "low": bar.low, "close": close,
                 "change_pct": change_pct, "source": "live"}
            )
        return rows


def _round_price(value) -> float | None:
    """价格统一两位小数；**拿不到就是 None**——0 会被 agent 当成真实开盘价（item 238）。"""
    return round(float(value), 2) if value is not None else None


def _is_stale(value, today: date) -> bool:
    """最新一根的时间是否早于今天（库里的 DATE 列、live 的 date、JSON 的字符串都接受）。"""
    if value is None:
        return False
    moment = value
    if isinstance(moment, datetime):
        moment = moment.date()
    elif isinstance(moment, str):
        try:
            moment = date.fromisoformat(moment[:10])
        except ValueError:
            return False
    return isinstance(moment, date) and moment < today


def _in_session_window(moment) -> bool:
    """9:15–15:30 之间都算「盘中窗口」：午休也要拿到上午收盘的最新点位。"""
    minutes = moment.hour * 60 + moment.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60 + 30


__all__ = ["INDEX_LABELS", "GetIndexSnapshot", "SearchMarket"]
