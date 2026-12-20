"""盘面历史聚合：情绪趋势 / 资金面（两融北向）/ 题材榜 / 外盘 / 龙虎榜资金面。

这些数据全部来自本地库（历史数据由本项目采集器回补，见 `docs/data-bootstrap.md`），
不依赖上游，因此盘前盘后都能稳定返回；缺数据写 gap 而不是填 0。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date as date_type
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from app.marketdata.application.sector_flow_local import (
    WATER_HISTORY_DAYS,
    live_capture_usable,
    live_sector_water,
)
from app.marketdata.domain import index_catalog
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.pagination import (
    attach_pagination,
    clamp,
    page_fact,
    page_meta,
)
from app.shared.kernel.pinyin import pinyin_of
from app.shared.kernel.result import ToolResult, jsonable
from app.shared.kernel.time import combine_cn, now_cn, now_utc, to_cn, trade_date_of
from app.shared.kernel.trading_rules import (
    ListingPosition,
    limit_prices,
    normalize_code,
)

if TYPE_CHECKING:
    from app.marketdata.domain.ports import ListingIndexPort

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 盘中快照多久算「实时」：轮询 300s，留一次重试余量（午休/盘后另有放宽，见 live_capture_usable）。
DEFAULT_LIVE_MAX_AGE_SECONDS = 240.0

#: seal_snapshot 的时点集合：说清楚「为什么没有记录」，别让 agent 以为脚本挂了
_SEAL_EVIDENCE = "本地 seal_snapshot（10:00/11:00/13:30/14:30/15:00 五个时点采集）"

#: 旧快照的外盘集合（key→名）。名称与顺序的唯一来源是指数目录；新增外盘默认不进快照，
#: 否则顶栏顺序与 agent watch 目标会跟着变。
OVERSEAS_LABELS = index_catalog.snapshot_labels("overseas_kline")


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


# 日期选择器的回看上限：只有 emotion_daily 与 zt_pool 都有数据的交易日才可选，
# 不另造交易日表；上限只防一次拉太多行。
LIMIT_UP_DATES_DEFAULT = 90
LIMIT_UP_DATES_MAX = 365


class GetLimitUpDates:
    """可用交易日（倒序，最新在前）：给涨停页的日期切换器用。

    `list_limit_up_dates` 升序返回（旧→新），这里倒过来给前端；空库返回空列表 + gap note，
    不拿自然日兜底（没有数据的日期不能让用户以为能看）。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self, *, limit: int = LIMIT_UP_DATES_DEFAULT) -> ToolResult:
        size = min(max(limit, 1), LIMIT_UP_DATES_MAX)
        async with self._repo_scope() as repo:
            ascending = await repo.list_limit_up_dates(limit=size)  # type: ignore[attr-defined]
            total = await repo.count_limit_up_dates()  # type: ignore[attr-defined]
        dates = list(reversed(ascending))
        return ToolResult.ok_result(
            {"dates": dates, "count": len(dates), "total": total},
            as_of=now_utc(),
            evidence="emotion_daily.trade_date ∩ zt_pool.trade_date",
            notes=[] if dates else ["limit_up_dates.empty"],
        )


class GetSealDay:
    """封单走势：当日 5 个时点的封单家数/总额/平均封单比 + 最新时点前 5 名。"""

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(self) -> ToolResult:
        async with self._repo_scope() as repo:
            fact = await repo.seal_day()  # type: ignore[attr-defined]
        if not fact.get("slots"):
            return ToolResult.missing("seal.empty", as_of=now_utc())
        return ToolResult.ok_result(fact, as_of=now_utc())


class GetSealSeries:
    """单票封单时序（打板细节）：最近 N 个交易日 × 5 个时点的封单额/封单比/炸板次数。

    数据只来自 `seal_snapshot`（10:00/11:00/13:30/14:30/15:00 采集）。没进过涨停池的票没有记录，
    返回空 + `gap` 并说明为什么没有，**不编造也不补 0**。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self, code: str, *, trade_date: date_type | None = None, days: int = 5
    ) -> ToolResult:
        normalized = normalize_code(code)
        if not normalized:
            raise InvalidArgument(f"code={code!r} 不是 6 位 A 股代码")
        async with self._repo_scope() as repo:
            fact = await repo.seal_series(normalized, trade_date=trade_date, days=days)  # type: ignore[attr-defined]
        if not fact.get("slots"):
            when = trade_date.isoformat() if trade_date else f"最近 {days} 个交易日"
            return ToolResult.missing(
                f"seal_series.empty: {normalized} 在{when}没有封单快照",
                as_of=now_utc(),
                evidence=_SEAL_EVIDENCE,
                notes=[
                    "只有当日进过涨停池、且落在 10:00/11:00/13:30/14:30/15:00 五个采集时点的票才有记录",
                    "先确认它今天/那天是否涨停：用 pool_get(kind=zt)；盘中盘口（含五档）用 quote_get",
                ],
            )
        return ToolResult.ok_result(fact, as_of=now_utc(), evidence=_SEAL_EVIDENCE)


class GetSealSlots:
    """批量取当日封单快照时点（watch 封单比骤降事件用；只读本地 `seal_snapshot`）。

    返回 `{code: [{slot, ts, seal_ratio}]}`，无数值不猜：没进过涨停池 / 当日还没采到
    拍的代码不出现在返回里。`ts` 原样返回给调用方按评估时刻过滤未来拍。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self, codes: list[str], *, trade_date: date_type
    ) -> dict[str, list[dict]]:
        if not codes:
            return {}
        async with self._repo_scope() as repo:
            return await repo.seal_slots(list(codes), trade_date=trade_date)  # type: ignore[attr-defined]


class GetSectorWater:
    """板块水位：成交额占比 + 相对 5 日均值的水位（crowd）。

    两个数据源，口径一致、按时间自动切换：

    - **盘中**：`sector_flow_tick`（`sector-flow-live` 每 5 分钟一拍的全市场逐只快照）
      实时聚合，`source="local"`、`as_of` 是那一拍的采集时点；
    - **收盘后**：`sector_daily` 15:25 定格值（`source="sector_daily"`）——只要今天这
      kind 已经落库，就以它为准，盘中值和收盘值不会同一天并存。

    读路径**只查库**，不现场打上游：后续接更多 agent 也不会放大东财压力
    （owner 2026-11-27 明确要求）。
    """

    def __init__(
        self,
        repo_scope: RepoScope,
        *,
        clock: Callable[[], datetime] = now_cn,
        live_max_age_seconds: float = DEFAULT_LIVE_MAX_AGE_SECONDS,
    ) -> None:
        self._repo_scope = repo_scope
        self._clock = clock
        self._live_max_age = live_max_age_seconds

    async def execute(
        self, *, kind: str = "industry", limit: int = 8, now: datetime | None = None
    ) -> ToolResult:
        moment = to_cn(now or self._clock())
        today = trade_date_of(moment)
        limit = max(int(limit), 1)
        async with self._repo_scope() as repo:
            latest_daily = await repo.sector_daily_latest(kind=kind)  # type: ignore[attr-defined]
            if latest_daily is not None and latest_daily >= today:
                return await self._closing(repo, kind=kind, limit=limit, day=latest_daily)

            captured_at = await repo.latest_sector_flow_capture(trade_date=today)  # type: ignore[attr-defined]
            if live_capture_usable(
                captured_at=captured_at, now=moment, max_age_seconds=self._live_max_age
            ):
                live = await self._live(
                    repo, kind=kind, limit=limit, today=today, captured_at=captured_at
                )
                if live is not None:
                    return live

            closing = await self._closing(repo, kind=kind, limit=limit, day=latest_daily)
        if closing.ok:
            closing.fact["live_gap"] = "sector_water.live_unavailable"
            closing.fact["live_gap_detail"] = (
                f"{today} 没有新鲜的全市场快照（sector-flow-live 未跑或落库失败），"
                "下面是最近一个收盘定格"
            )
        return closing

    async def _closing(
        self, repo: object, *, kind: str, limit: int, day: date_type | None
    ) -> ToolResult:
        fact = await repo.sector_water(kind=kind, limit=limit)  # type: ignore[attr-defined]
        if not fact.get("boards"):
            return ToolResult.missing(
                "sector_water.empty",
                as_of=now_utc(),
                evidence="sector_daily（收盘 15:25 定格）+ sector_flow_tick（盘中 5 分钟快照）",
            )
        fact["data_source"] = "sector_daily"
        fact["source"] = "sector_daily"
        as_of = combine_cn(day, time(15, 25)) if day is not None else now_utc()
        return ToolResult.ok_result(
            fact, as_of=as_of, evidence=f"sector_daily {fact['kind']}（收盘定格）"
        )

    async def _live(
        self,
        repo: object,
        *,
        kind: str,
        limit: int,
        today: date_type,
        captured_at: datetime,
    ) -> ToolResult | None:
        board = await repo.sector_live_board_amounts(captured_at=captured_at)  # type: ignore[attr-defined]
        history = await repo.sector_share_history(kind=kind, before=today)  # type: ignore[attr-defined]
        fact = live_sector_water(
            amounts=board["amounts"],
            board_names=board["names"],
            board_kinds=board["kinds"],
            history=history,
            kind=kind,
            limit=limit,
        )
        if not fact["boards"]:
            return None
        fact["trade_date"] = today.isoformat()
        fact["captured_at"] = jsonable(captured_at)
        fact["data_source"] = "sector_flow_tick"
        fact["source"] = "local"
        return ToolResult.ok_result(
            fact,
            as_of=to_cn(captured_at),
            evidence=(
                f"sector_flow_tick {kind}（盘中 5 分钟全市场快照，Σ成分股成交额 ÷ "
                f"同 kind 板块成交额之和；crowd 分母为最近 {WATER_HISTORY_DAYS} 个交易日收盘 share 均值）"
            ),
        )


# 同题去重的主源顺序：财联社题材最全 > 华尔街见闻 > 同花顺
NEWS_SOURCE_PRIORITY = {"cls": 0, "wscn": 1, "ths": 2}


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
    """同题去重的**参照实现**（生产读路径已下推 SQL，见 `SyncRepository.search_news_dedup_page`）。

    同一 key 只保留主源那条（`cls` > `wscn` > `ths`），其余丢弃——`News` 表没有
    `alsoFrom` 字段，也不为了来源可追溯去改契约；原始数据仍在库里，随时可回溯。

    为什么还留着：SQL 版（`distinct on (title_key)` + `case` 优先级）与这里的口径
    必须逐字一致，`tests/test_news_merge.py` / `tests/test_news_api.py` 用本函数当
    oracle 断言两者等价。改归并规则时两处一起改。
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


# 资讯全量拉取的安全上限：去重与分页都在内存里做，必须先把匹配行拉全才能算对 total。
# 2026-11-24 实测库里有 20296 行，旧上限 20000 已经**实际截断**（total 少 296）；
# 抬到 60000 并保留 `scan_truncated` 标记，未来再超限时调用方能看到 total 只是下界，
# 而不是静默少一截。
NEWS_SEARCH_MAX = 60000
# 单页上限：比通用分页（200）更小，资讯页一次看不了那么多
NEWS_PAGE_SIZE_MAX = 100


def news_window(
    days: int = 0, day: date_type | None = None, *, now: datetime | None = None
) -> tuple[datetime | None, datetime | None]:
    """资讯时间窗 `[since, until)`：给了 `date` 就忽略 `days`。

    - date → 上海时区当日 00:00 ~ 次日 00:00（半开区间，避免 23:59:59 的边界误差）；
    - days>0 → 最近 N 天（以 UTC now 为基准，timestamptz 直接比较）；
    - 都没有 → 不限时间。
    """
    if day is not None:
        start = combine_cn(day, time(0, 0))
        return start, start + timedelta(days=1)
    if days and days > 0:
        return (now or now_utc()) - timedelta(days=days), None
    return None, None


class GetNews:
    """资讯流：按发布时间倒序读本地库（财联社 / 华尔街见闻 / 同花顺三源）。

    先按 q/source/topic/days/date 过滤 → **全量**拉取并同题去重 → 再在去重结果上分页，
    这样 `total` 与页边界才是去重后的口径（先 SQL limit 再去重会两边都错）。
    `topic` 命中 `topics.sectors[].name`，与其它条件是 AND。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        limit: int = 30,
        source: str | None = None,
        q: str | None = None,
        topic: str | None = None,
        days: int = 0,
        date: date_type | None = None,
        page: int = 1,
        page_size: int | None = None,
    ) -> ToolResult:
        # 不传 page_size 时沿用旧的 limit 当页大小，`?limit=30` 的调用结果不变
        size = page_size if page_size is not None else min(max(limit, 1), NEWS_PAGE_SIZE_MAX)
        safe_size = min(max(size, 1), NEWS_PAGE_SIZE_MAX)
        since, until = news_window(days, date)
        if not source:
            # 无 source：同题归并与分页都下沉 SQL，只取当前页正文（旧路径全量物化 6 万行，0.9s 起）
            async with self._repo_scope() as repo:
                rows, total, effective_page = await repo.search_news_dedup_page(  # type: ignore[attr-defined]
                    q=q,
                    since=since,
                    until=until,
                    topic=topic,
                    page=max(1, page),
                    page_size=safe_size,
                )
            if total == 0:
                return ToolResult.missing("news.empty", as_of=now_utc())
            fact = attach_pagination(
                {"news": rows, "scan_truncated": False},
                key="news",
                page=effective_page,
                page_size=safe_size,
                total=total,
            )
            fact.update(fact["pagination"])  # 扁平兼容字段与 pagination 同值
            return ToolResult.ok_result(fact, as_of=now_utc())
        async with self._repo_scope() as repo:
            rows = await repo.search_news(  # type: ignore[attr-defined]
                q=q, source=source, since=since, until=until, topic=topic, limit=NEWS_SEARCH_MAX
            )
        if not rows:
            return ToolResult.missing("news.empty", as_of=now_utc())
        # 读取上限被顶满时 total 只是下界：必须自报，不能把「扫到 60000」当成全库。
        scan_truncated = len(rows) >= NEWS_SEARCH_MAX
        # 分页走共享信封（`items` + `pagination` + `count` + `truncated`），
        # 扁平的 page/page_size/total/total_pages 是 NewsPage 早已消费的旧字段，保留不改。
        fact = page_fact(
            {"news": rows, "scan_truncated": scan_truncated},
            key="news",
            page=max(1, page),
            page_size=safe_size,
        )
        fact.update(fact["pagination"])  # 扁平兼容字段与 pagination 同值
        if scan_truncated:
            fact["page_note"] = (
                f"{fact['page_note']}；本地读取上限 {NEWS_SEARCH_MAX} 条已顶满，"
                "total 只是下界（可能还有更早的资讯未参与去重）"
            )
        return ToolResult.ok_result(fact, as_of=now_utc())


class GetNewsStats:
    """资讯原始统计（**不去重**，统计库里真实条数）：总数 / 分源 / 分天 / 题材。

    `source` 只收窄题材榜（`by_topic`），总数与分源分天仍是全量口径，见仓储实现。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        days: int = 0,
        date: date_type | None = None,
    ) -> ToolResult:
        since, until = news_window(days, date)
        async with self._repo_scope() as repo:
            fact = await repo.news_stats(  # type: ignore[attr-defined]
                q=q, source=source, since=since, until=until
            )
        return ToolResult.ok_result(fact, as_of=now_utc())


class GetAuction:
    """集合竞价榜：某交易日竞价额前 N 名（默认最近一天），SQL 分页 + 真实 total。

    本地 `auction_daily` 单日 5523 行（2026-11-20 实测），旧实现 `limit=min(limit, 200)`
    只回前 200 且不说总量，调用方会把「前 50」当成全部。现在按 `page/page_size`
    下推到 SQL（`OFFSET/LIMIT`），同一次查询同时取 `count(*)` 作为 total。
    """

    def __init__(self, repo_scope: RepoScope) -> None:
        self._repo_scope = repo_scope

    async def execute(
        self, *, trade_date=None, page: int = 1, page_size: int = 50, code: str | None = None
    ) -> ToolResult:
        if code:
            return await self._execute_one(code=code, trade_date=trade_date)
        safe_page, safe_size = clamp(page, page_size)
        async with self._repo_scope() as repo:
            fact = await repo.auction_top(  # type: ignore[attr-defined]
                trade_date=trade_date,
                limit=safe_size,
                offset=(safe_page - 1) * safe_size,
            )
        total = int(fact.get("total") or 0)
        # 今天没有竞价数据是「数据没到」，不是截断：走 gap，不写 truncated 信封。
        # 注意先判 total==0 再判 rows：页码越界时 rows 也可能为空（offset 超出末尾），
        # 那是「页号太大」而不是「当日没数据」，要按末页重查而不是报 gap。
        if total == 0:
            return ToolResult.missing("auction.empty", as_of=now_utc())
        meta = page_meta(safe_page, safe_size, total)
        if meta["page"] != safe_page:
            # 页码越界（如 total=5523、请求第 200 页）：按收敛后的页重查一次，
            # 不能返回空 rows + page=最后一页的错位响应。
            async with self._repo_scope() as repo:
                fact = await repo.auction_top(  # type: ignore[attr-defined]
                    trade_date=fact["trade_date"],
                    limit=safe_size,
                    offset=(meta["page"] - 1) * safe_size,
                )
        if not fact.get("rows"):
            return ToolResult.missing("auction.empty", as_of=now_utc())
        if "total" in fact:
            fact.pop("total")
        fact = attach_pagination(
            fact, key="rows", page=meta["page"], page_size=safe_size, total=total
        )
        return ToolResult.ok_result(fact, as_of=now_utc())

    async def _execute_one(self, *, code: str, trade_date=None) -> ToolResult:
        """单票竞价：只读本地 `auction_daily`，09:31 之后（窗口外）照样能读。"""
        c = normalize_code(code)
        async with self._repo_scope() as repo:
            fact = await repo.auction_one(  # type: ignore[attr-defined]
                code=c, trade_date=trade_date
            )
        rows = fact.get("rows") or []
        evidence = (
            "本地 auction_daily（交易日 09:25 采集；窗口外读的是当日已落库结果，"
            "不再抓上游的连续竞价价）"
        )
        if not rows:
            day = fact.get("trade_date")
            return ToolResult.missing(
                f"auction.empty:{c}",
                evidence=f"{evidence}；trade_date={day} 没有 {c} 的竞价记录",
                as_of=now_utc(),
            )
        day = fact.get("trade_date")
        row = dict(rows[0])
        # `open_price` 别名：09:25 之后 auction_daily 的竞价价就是当日开盘价。
        # 保留 auction_price 原键，老调用方不受影响。
        row.setdefault("open_price", row.get("auction_price"))
        payload = {
            "trade_date": day,
            "code": c,
            "open_price": row.get("auction_price"),
            "rows": [row],
        }
        payload = attach_pagination(payload, key="rows", page=1, page_size=1, total=1)
        captured_at = row.get("captured_at")
        return ToolResult.ok_result(
            payload, evidence=evidence, as_of=captured_at or now_utc()
        )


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

    def __init__(self, repo_scope: RepoScope, listing: ListingIndexPort | None = None) -> None:
        self._repo_scope = repo_scope
        self._listing = listing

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

        # 上市初期无涨跌幅：按当日上市位置重算，库里存的 limit_up 是采集时按板块比例
        # 算的（不知道上市日），历史行也要在读取时纠正。
        positions = (
            await self._listing.positions(
                [row["code"] for row in rows], raw["trade_date"]
            )
            if self._listing is not None and raw.get("trade_date") is not None
            else {}
        )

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
            if self._listing is not None:
                position = positions.get(normalize_code(row["code"]), ListingPosition())
                limits = (
                    limit_prices(
                        Decimal(prev_close),
                        row["code"],
                        row.get("name"),
                        listing_trade_index=position.trade_index,
                        listed_date=position.listed_date,
                    )
                    if prev_close
                    else None
                )
                limit_up = limits.up if limits is not None else None
            elif limit_up is None and prev_close:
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
