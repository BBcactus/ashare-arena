"""盘面历史聚合：情绪趋势 / 资金面（两融北向）/ 题材榜 / 外盘 / 龙虎榜资金面。

这些数据全部来自本地库（历史数据由 `scripts/import_from_longtou.py` 搬入），
不依赖上游，因此盘前盘后都能稳定返回；缺数据写 gap 而不是填 0。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from decimal import Decimal

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pinyin import pinyin_of
from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import now_utc
from app.shared.kernel.trading_rules import limit_prices

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

OVERSEAS_LABELS = {
    "100.DJIA": "道琼斯",
    "100.NDX": "纳指100",
    "100.SPX": "标普500",
    "100.HSI": "恒生指数",
    "100.N225": "日经225",
    "100.KS11": "韩国综合",
    "100.GDAXI": "德国DAX",
    "100.UDI": "美元指数",
    "101.GC00Y": "COMEX黄金",
}


def _matches_keyword(row: dict, keyword: str) -> bool:
    """代码 / 名称 / 全拼 / 首字母，任一命中即可（与个股搜索同一口径）。"""
    name = row.get("name") or ""
    full = row.get("name_pinyin")
    initials = row.get("name_initials")
    if full is None or initials is None:
        full, initials = pinyin_of(name)
    haystack = (row["code"].lower(), name.lower(), full, initials)
    return any(keyword in item for item in haystack if item)


class GetBoardHistory:
    """一次取回盘面页需要的全部历史侧数据（前端 1 个请求，避免瀑布）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, days: int = 30) -> ToolResult:
        gaps: list[str] = []
        evidence: list[str] = []
        async with self._repo_scope() as repo:
            emotion = await repo.list_emotion(days=days)  # type: ignore[attr-defined]
            margin = await repo.latest_margin()  # type: ignore[attr-defined]
            themes = await repo.list_theme_daily(limit=12)  # type: ignore[attr-defined]
            overseas = await repo.recent_overseas(days=2)  # type: ignore[attr-defined]
            lhb_market = await repo.latest_lhb_market(days=5)  # type: ignore[attr-defined]

        if not emotion:
            gaps.append("emotion_history.empty")
        if margin is None:
            gaps.append("margin.empty")
        if not themes:
            gaps.append("theme_daily.empty")
        if not overseas:
            gaps.append("overseas.empty")
        if not lhb_market:
            gaps.append("lhb_market.empty")

        latest: dict[str, dict] = {}
        for row in overseas:
            latest.setdefault(row["secid"], row)
        overseas_rows = [
            {
                "secid": secid,
                "label": OVERSEAS_LABELS.get(secid, secid),
                "us_date": row["us_date"],
                "close": jsonable(row["close"]),
                "change_pct": jsonable(row["change_pct"]),
            }
            for secid, row in latest.items()
        ]

        fact = {
            "emotion": [
                {key: jsonable(value) for key, value in row.items()} for row in emotion
            ],
            "margin": (
                {key: jsonable(value) for key, value in margin.items()} if margin else None
            ),
            "themes": [
                {key: jsonable(value) for key, value in row.items()} for row in themes
            ],
            "overseas": overseas_rows,
            "lhb_market": [
                {key: jsonable(value) for key, value in row.items()} for row in lhb_market
            ],
        }
        if emotion:
            evidence.append(f"emotion_daily {len(emotion)} 天")
        if themes:
            evidence.append(f"theme_daily {len(themes)} 行")
        return ToolResult.ok_result(
            fact,
            as_of=now_utc(),
            evidence="，".join(evidence) if evidence else None,
            notes=list(gaps),
        )


class GetSealDay:
    """封单走势：当日 4 个时点的封单家数/总额/平均封单比 + 最新时点前 5 名。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.seal_day()  # type: ignore[attr-defined]
        if not fact.get("slots"):
            return ToolResult.missing("seal.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc())


class GetSectorWater:
    """板块水位：成交额占比 + 相对 5 日均值的水位（crowd）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, kind: str = "industry", limit: int = 8) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.sector_water(kind=kind, limit=limit)  # type: ignore[attr-defined]
        if not fact.get("boards"):
            return ToolResult.missing("sector_water.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc(), evidence=f"sector_daily {fact['kind']}")


# 同题去重的主源顺序：财联社题材最全 > 华尔街见闻 > 同花顺
NEWS_SOURCE_PRIORITY = {"cls": 0, "wscn": 1, "ths": 2}
# 多取候选再归并：只按 limit 取会因为最新一天被多源重复占满，把前几天的好资讯挤掉
NEWS_CANDIDATE_FACTOR = 10
NEWS_CANDIDATE_MAX = 1000


def _news_title_key(row: dict) -> str:
    """同题 key：去空白 + 截 40 字（跨源标题常有「【】」「空格」「后缀」差异）。"""
    title = re.sub(r"\s+", "", row.get("title") or "")
    return title[:40] or str(row.get("id") or "")


def _news_sort_key(row: dict) -> str:
    """按发布时间倒序排（datetime 与字符串都归一成 ISO 文本，避免混合类型比较）。"""
    published_at = row.get("published_at")
    if hasattr(published_at, "isoformat"):
        return published_at.isoformat()
    return str(published_at or "")


def merge_same_title(rows: list[dict], limit: int) -> list[dict]:
    """同题去重（**只影响展示**，库里原始记录不删）。

    同一 key 只保留主源那条（`cls` > `wscn` > `ths`），其余丢弃——`News` 表没有
    `alsoFrom` 字段，也不为了来源可追溯去改契约；原始数据仍在库里，随时可回溯。
    """
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for row in rows:
        key = _news_title_key(row)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    picked: list[dict] = []
    for key in order:
        group = sorted(
            groups[key], key=lambda row: NEWS_SOURCE_PRIORITY.get(row.get("source") or "", 9)
        )
        picked.append(group[0])
    picked.sort(key=_news_sort_key, reverse=True)
    return picked[:limit]


class GetNews:
    """资讯流：按发布时间倒序读本地库（财联社 / 华尔街见闻 / 同花顺三源）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = 30, source: str | None = None) -> ToolResult:
        want = max(1, min(limit, 100))
        # 归并在截断之前：候选取 want 的 10 倍（封顶 1000），否则跨源重复会把一页占满
        candidates = want if source else min(NEWS_CANDIDATE_MAX, want * NEWS_CANDIDATE_FACTOR)
        async with self._repo_scope() as repo:
            rows = await repo.recent_news(limit=candidates, source=source)
        if not rows:
            return ToolResult.missing("news.empty", as_of=now_utc())
        # 指定 source 时是「只看某源」，不能再按主源归并，否则会把别的源的重复项算进来
        if not source:
            rows = merge_same_title(rows, want)
        return ToolResult.ok_result({"count": len(rows), "news": rows}, as_of=now_utc())


class GetAuction:
    """集合竞价榜：某交易日竞价额前 N 名（默认最近一天）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, trade_date=None, limit: int = 50) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.auction_top(trade_date=trade_date, limit=min(limit, 200))
        if not fact.get("rows"):
            return ToolResult.missing("auction.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc())


def _bucket(pct: float | None) -> str:
    if pct is None:
        return "flat"
    if pct > 0.05:
        return "up5"
    if pct > 0.03:
        return "up3"
    if pct > 0:
        return "up0"
    if pct == 0:
        return "flat"
    if pct >= -0.03:
        return "down0"
    if pct >= -0.05:
        return "down3"
    return "down5"


def _num(value: object) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


class GetAuctionBoard:
    """集合竞价全表 + 强弱分布（读本地库，昨收缺失时用前一根日线回填）。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        trade_date=None,
        limit: int = 6000,
        order: str = "amount",
        filter: str = "all",
        q: str | None = None,
    ) -> ToolResult:
        if order not in {"amount", "pct", "desc"}:
            raise InvalidArgument("order 仅支持 amount / pct / desc")
        if filter not in {"all", "limit", "up3", "down3"}:
            raise InvalidArgument("filter 仅支持 all / limit / up3 / down3")
        async with self._repo_scope() as repo:
            raw = await repo.auction_board(trade_date=trade_date, limit=6000)
        rows = raw.get("rows") or []
        if not rows:
            return ToolResult.missing("auction.empty", as_of=now_utc())

        counts = {"up5": 0, "up3": 0, "up0": 0, "flat": 0, "down0": 0, "down3": 0, "down5": 0}
        pcts: list[float] = []
        total_amount = Decimal(0)
        snapshot = 0
        limit_count = 0
        enriched: list[dict] = []
        for row in rows:
            price = row.get("auction_price")
            prev_close = row.get("prev_close")
            change_pct = row.get("change_pct")
            if change_pct is None and price and prev_close:
                change_pct = (Decimal(price) / Decimal(prev_close) - 1).quantize(Decimal("0.0001"))
            limit_up = row.get("limit_up")
            if limit_up is None and prev_close:
                limit_up = limit_prices(Decimal(prev_close), row["code"], row.get("name"))[0]
            is_limit = bool(price and limit_up and Decimal(price) >= Decimal(limit_up))
            amount = row.get("auction_amount")
            if amount is not None:
                total_amount += Decimal(amount)
                snapshot += 1
            if is_limit:
                limit_count += 1
            pct_value = float(change_pct) if change_pct is not None else None
            if pct_value is not None:
                pcts.append(pct_value)
            counts[_bucket(pct_value)] += 1
            enriched.append(
                {
                    "code": row["code"],
                    "name": row.get("name"),
                    "auction_price": price,
                    "prev_close": prev_close,
                    "change_pct": change_pct,
                    "limit_up": limit_up,
                    "is_limit": is_limit,
                    "auction_volume": row.get("auction_volume"),
                    "auction_amount": amount,
                    "match_ratio": row.get("match_ratio"),
                    "captured_at": row.get("captured_at"),
                    "name_pinyin": row.get("name_pinyin"),
                    "name_initials": row.get("name_initials"),
                }
            )
        summary = {
            "count": len(enriched),
            "counts": counts,
            "avg_pct": round(sum(pcts) / len(pcts), 4) if pcts else None,
            "amount": total_amount,
            "snapshot_rows": snapshot,
            "is_snapshot": snapshot > 0,
            "limit_count": limit_count,
            "up_ratio": round(
                (counts["up5"] + counts["up3"] + counts["up0"]) / len(enriched), 4
            ),
        }
        keyword = (q or "").strip().lower()
        picked = []
        for row in enriched:
            if keyword and not _matches_keyword(row, keyword):
                continue
            pct = float(row["change_pct"]) if row["change_pct"] is not None else None
            if filter == "limit" and not row["is_limit"]:
                continue
            if filter == "up3" and (pct is None or pct <= 0.03):
                continue
            if filter == "down3" and (pct is None or pct >= -0.03):
                continue
            picked.append(row)
        pickers = {
            "amount": lambda r: (r["auction_amount"] is None, -_num(r["auction_amount"])),
            "pct": lambda r: (r["change_pct"] is None, -_num(r["change_pct"])),
            "desc": lambda r: (r["change_pct"] is None, _num(r["change_pct"])),
        }
        picked.sort(key=pickers[order])
        return ToolResult.ok_result(
            {
                "trade_date": raw["trade_date"],
                "summary": summary,
                "rows": picked[: max(limit, 1)],
                "filters": {"order": order, "filter": filter, "q": q or ""},
            },
            as_of=now_utc(),
            evidence="auction_daily",
        )
