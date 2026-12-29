"""搜索与指数快照：给顶栏、个股页、竞价页共用的两个轻接口。

口径：
- 搜索只查本地 `securities` / `sector_meta`（含拼音列），不走上游排行；
- 指数快照以**库里最新一根**为准；盘中若最新一根不是今天，用**一次批量** `ulist`
  补实时（进程内 10s 缓存，见 `infrastructure/index_quotes.py`），不逐指数拉 K 线；
- 外盘按名字严格对齐 9 个，缺数据写 `unavailable`，绝不拿别的指数顶替。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime

from app.marketdata.application.board_history import OVERSEAS_LABELS
from app.marketdata.domain import index_catalog
from app.marketdata.domain.models import IndexQuote
from app.marketdata.domain.ports import QuotePort
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import now_cn
from app.shared.kernel.trading_rules import exchange_of

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]
#: `secids -> {secid: IndexQuote}`；容器注入 `IndexQuoteCache.get`（进程级 10s 缓存）。
LiveIndexQuotes = Callable[[list[str]], Awaitable[dict[str, IndexQuote]]]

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
    """6 个 A 股指数的最新点位与开高低 + 10 个外盘指数（供顶栏指数带与首页卡片）。

    盘中补实时只打**一次**批量报价（`infrastructure/index_quotes.py` 的 10s 进程级
    缓存），不再逐指数拉 `kline/get count=2`：2026-11-30 东财封禁时，那条路径单浏览器
    一分钟能打 100+ 次上游 k 线（6 指数 × 3 重试 × 6 拍），是请求风暴的主源。
    """

    def __init__(self, repo_scope: RepoScope, live: LiveIndexQuotes | None = None) -> None:
        self._repo_scope = repo_scope
        self._live = live

    async def execute(self, *, now: datetime | None = None) -> ToolResult:
        moment = now or now_cn()
        today = moment.date()
        async with self._repo_scope() as repo:
            bars = await repo.latest_index_bars(list(INDEX_LABELS))  # type: ignore[attr-defined]
            overseas = await repo.latest_overseas()  # type: ignore[attr-defined]

        notes: list[str] = []
        # 当日日线可能只是盘中半截；已有当日行也要更新，同时可作为缺失 OHLC 的同日回退。
        live_needed = list(INDEX_LABELS)
        if live_needed and self._live is not None and _in_session_window(moment):
            quotes = await self._live_quotes(live_needed)
            replaced = 0
            for key, quote in quotes.items():
                if key not in INDEX_LABELS:
                    continue
                row = _live_row(key, quote)
                if row is None:
                    continue
                # 宽限缓存可能仍是昨天：不能把它叠成今天的实时行。
                if row["trade_date"] != today:
                    continue
                same_day = next(
                    (
                        bar
                        for bar in reversed(bars.get(key, []))
                        if bar["trade_date"] == row["trade_date"]
                    ),
                    None,
                )
                if same_day is not None:
                    for field in ("open", "high", "low"):
                        if row.get(field) is None:
                            row[field] = same_day.get(field)
                if row.get("open") is not None and (
                    (row.get("low") is not None and row["open"] < row["low"])
                    or (row.get("high") is not None and row["open"] > row["high"])
                ):
                    row["open"] = None
                bars[key] = [bar for bar in bars.get(key, []) if bar["trade_date"] != today] + [row]
                replaced += 1
            if replaced:
                notes.append(f"盘中实时报价已更新 {replaced} 个指数（批量报价，10s 缓存）")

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
            evidence="index_kline 最新一根 + overseas_kline（盘中一次批量报价补实时，"
            "10s 进程内缓存；stale=true 表示展示的不是当日数据）",
            notes=notes,
        )

    async def _live_quotes(self, keys: list[str]) -> dict[str, IndexQuote]:
        """一次批量取实时报价；上游不可用只 warning（顶栏回落日线，不能 500）。"""
        if self._live is None:
            return {}
        defs = [d for d in (index_catalog.find_index(key) for key in keys) if d is not None]
        if not defs:
            return {}
        try:
            quotes = await self._live([d.secid for d in defs])
        except Exception as exc:  # noqa: BLE001 - 实时源不可用要回落日线，不能 500
            logger.warning("指数快照实时报价获取失败，回落日线：%s", exc)
            return {}
        # 缓存返回 `secid -> IndexQuote`；别的实现回 list 也照收
        if not isinstance(quotes, dict):
            quotes = {quote.secid: quote for quote in quotes}
        return {d.key: quotes[d.secid] for d in defs if d.secid in quotes}


def _live_row(key: str, quote: IndexQuote) -> dict | None:
    """把一条实时报价折成「跟库里那根日线同构的一行」，供下面统一渲染。

    `as_of` 仍是**交易日**（快照接口历来给日期串）；`change_pct` 保持 ratio。
    """
    if quote.price is None:
        return None
    defn = index_catalog.find_index(key)
    if defn is None:
        return None
    return {
        "code": key,
        "trade_date": index_catalog.session_trade_date(defn, quote.as_of),
        "open": quote.open,
        "high": quote.high,
        "low": quote.low,
        "close": quote.price,
        "change_pct": float(quote.change_pct) if quote.change_pct is not None else None,
        "source": "live",
    }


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
