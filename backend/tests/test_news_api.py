"""资讯接口增强：模糊搜索 / 日期窗 / 去重后分页 / 原始统计（不连库不联网）。

口径：
- `GetNews` 先过滤 → 全量拉取并同题去重 → 再分页，`total` 是去重后的总数；
- 指定 `source` 时只看该源，不做跨源归并；
- `date` 优先于 `days`，按 Asia/Shanghai 的当日 `[00:00, 次日 00:00)`；
- `stats` 统计的是库中原始条数（不去重）。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from app.marketdata.application.board_history import (
    NEWS_SEARCH_MAX,
    GetNews,
    GetNewsStats,
    merge_same_title,
    news_window,
)
from app.marketdata.infrastructure.models import News
from app.marketdata.infrastructure.sync_repository import (
    NEWS_TOPIC_LIMIT,
    SqlSyncRepository,
    _escape_like,
)
from app.shared.kernel.time import CN_TZ, combine_cn, now_utc

BASE = combine_cn(date(2026, 11, 20), time(10, 0))


def _row(
    news_id: str,
    *,
    source: str = "cls",
    title: str = "标题",
    content: str = "正文",
    at: datetime | None = None,
    minutes: int = 0,
    sectors: list[str] | None = None,
) -> dict:
    return {
        "id": f"{source}-{news_id}",
        "source": source,
        "title": title,
        "content": content,
        "topics": {
            "sectors": [{"name": name} for name in sectors or []],
            "stocks": [],
            "level": "",
        },
        "published_at": (at or BASE) - timedelta(minutes=minutes),
    }


class FakeNewsRepo:
    """内存仓储：按 search_news / news_stats 的契约过滤、排序、分组。"""

    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.search_calls: list[dict] = []
        self.dedup_calls: list[dict] = []
        self.stats_calls: list[dict] = []

    def _filtered(self, q, source, since, until, topic=None) -> list[dict]:
        out = []
        for row in self.rows:
            if source and row["source"] != source:
                continue
            if topic and not any(
                (sector.get("name") or "") == topic
                for sector in (row.get("topics") or {}).get("sectors") or []
            ):
                continue
            if q:
                haystack = f'{row.get("title") or ""} {row.get("content") or ""}'.lower()
                if q.lower() not in haystack:
                    continue
            if since is not None and row["published_at"] < since:
                continue
            if until is not None and row["published_at"] >= until:
                continue
            out.append(row)
        out.sort(key=lambda row: row["published_at"], reverse=True)
        return out

    async def search_news(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        topic: str | None = None,
        limit: int = NEWS_SEARCH_MAX,
    ) -> list[dict]:
        self.search_calls.append(
            {
                "q": q,
                "source": source,
                "since": since,
                "until": until,
                "topic": topic,
                "limit": limit,
            }
        )
        return self._filtered(q, source, since, until, topic)[:limit]

    async def search_news_dedup_page(
        self,
        *,
        q: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        topic: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict], int, int]:
        """内存版「同题去重 + 分页」（与 SQL 的 `search_news_dedup_page` 同契约）。"""
        self.dedup_calls.append(
            {
                "q": q,
                "since": since,
                "until": until,
                "topic": topic,
                "page": page,
                "page_size": page_size,
            }
        )
        merged = merge_same_title(self._filtered(q, None, since, until, topic), len(self.rows))
        total = len(merged)
        total_pages = max(1, -(-total // page_size))
        effective = min(max(1, page), total_pages)
        start = (effective - 1) * page_size
        return merged[start : start + page_size], total, effective

    async def news_stats(self, *, q=None, source=None, since=None, until=None) -> dict:
        self.stats_calls.append({"q": q, "source": source, "since": since, "until": until})
        # 总数 / 分源 / 分天是全量口径（忽略 source）；题材榜跟随 source
        rows = self._filtered(q, None, since, until)
        by_source: dict[str, int] = {}
        by_day: dict[str, int] = {}
        for row in rows:
            by_source[row["source"]] = by_source.get(row["source"], 0) + 1
            day = row["published_at"].astimezone(CN_TZ).date().isoformat()
            by_day[day] = by_day.get(day, 0) + 1
        topic_counts: dict[str, int] = {}
        for row in self._filtered(q, source, since, until):
            for sector in (row.get("topics") or {}).get("sectors") or []:
                name = (sector.get("name") or "").strip()
                if name:
                    topic_counts[name] = topic_counts.get(name, 0) + 1
        return {
            "total": len(rows),
            "by_source": by_source,
            "by_day": [
                {"date": day, "count": count}
                for day, count in sorted(by_day.items(), reverse=True)
            ],
            "by_topic": [
                {"name": name, "count": count}
                for name, count in sorted(
                    topic_counts.items(), key=lambda pair: (-pair[1], pair[0])
                )[:NEWS_TOPIC_LIMIT]
            ],
        }


def _scope(repo: FakeNewsRepo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


def _run_news(repo: FakeNewsRepo, **kwargs):
    return asyncio.run(GetNews(_scope(repo)).execute(**kwargs))


def _run_stats(repo: FakeNewsRepo, **kwargs):
    return asyncio.run(GetNewsStats(_scope(repo)).execute(**kwargs))


# ---------------------------------------------------------------- 模糊搜索


def test_fuzzy_search_matches_title_and_content():
    rows = [
        _row("c1", title="央行降准 0.5 个百分点", content="释放流动性", minutes=0),
        _row("c2", title="证监会发布新规", content="降准预期升温", minutes=1),
        _row("c3", title="某公司中标", content="订单落地", minutes=2),
    ]

    by_title = _run_news(FakeNewsRepo(rows), q="降准")
    assert sorted(row["id"] for row in by_title.fact["news"]) == ["cls-c1", "cls-c2"]
    assert by_title.fact["total"] == 2

    by_content = _run_news(FakeNewsRepo(rows), q="新规")
    assert [row["id"] for row in by_content.fact["news"]] == ["cls-c2"]


def test_search_forwards_filters_and_uses_full_fetch_limit():
    repo = FakeNewsRepo([_row("c1")])

    _run_news(repo, q="降准", source="cls", days=3)

    call = repo.search_calls[0]
    assert call["q"] == "降准"
    assert call["source"] == "cls"
    assert call["since"] is not None and call["until"] is None
    assert call["limit"] == NEWS_SEARCH_MAX  # 指定 source 时仍是全量拉取再去重（不归并）


def test_no_source_news_dedup_and_paging_push_down_to_sql():
    repo = FakeNewsRepo([_row("c1")])

    _run_news(repo, q="降准", days=3, page=2, page_size=20)

    assert repo.search_calls == []  # 不再全量物化 6 万行
    call = repo.dedup_calls[0]
    assert call["q"] == "降准"
    assert call["since"] is not None and call["until"] is None
    assert call["page"] == 2
    assert call["page_size"] == 20


def test_like_wildcards_are_escaped():
    assert _escape_like("100%_a\\b") == "100\\%\\_a\\\\b"

    filters = SqlSyncRepository._news_filters(
        q="50%_off", source=None, since=None, until=None
    )
    compiled = select(News).where(*filters).compile()
    patterns = [value for value in compiled.params.values() if isinstance(value, str)]
    assert "%50\\%\\_off%" in patterns
    assert "ESCAPE" in str(select(News).where(*filters))


# ---------------------------------------------------------------- 日期窗


def test_news_window_plain_days():
    now = datetime(2026, 11, 22, 12, 0, tzinfo=CN_TZ)
    assert news_window(0) == (None, None)

    since, until = news_window(3, now=now)
    assert since == now - timedelta(days=3)
    assert until is None


def test_news_window_date_is_shanghai_day_and_overrides_days():
    day = date(2026, 11, 20)

    since, until = news_window(999, day)

    assert since == datetime(2026, 11, 20, 0, 0, tzinfo=CN_TZ)
    assert until == datetime(2026, 11, 21, 0, 0, tzinfo=CN_TZ)


def test_date_filter_keeps_only_that_shanghai_day():
    rows = [
        _row("c1", title="凌晨消息", at=datetime(2026, 11, 20, 0, 30, tzinfo=CN_TZ)),
        _row("c2", title="深夜消息", at=datetime(2026, 11, 20, 23, 30, tzinfo=CN_TZ)),
        _row("c3", title="次日消息", at=datetime(2026, 11, 21, 0, 30, tzinfo=CN_TZ)),
    ]
    repo = FakeNewsRepo(rows)

    result = _run_news(repo, date=date(2026, 11, 20), days=999)

    assert sorted(row["id"] for row in result.fact["news"]) == ["cls-c1", "cls-c2"]
    assert repo.dedup_calls[0]["since"] == datetime(2026, 11, 20, 0, 0, tzinfo=CN_TZ)
    assert repo.dedup_calls[0]["until"] == datetime(2026, 11, 21, 0, 0, tzinfo=CN_TZ)


def test_days_filter_uses_now_minus_n_days():
    now = now_utc()
    rows = [
        _row("recent", at=now - timedelta(hours=1)),
        _row("old", at=now - timedelta(days=5)),
    ]
    repo = FakeNewsRepo(rows)

    result = _run_news(repo, days=2)

    assert [row["id"] for row in result.fact["news"]] == ["cls-recent"]


# ---------------------------------------------------------------- 分页


def test_pagination_total_and_pages_do_not_duplicate_or_skip():
    rows = [_row(f"c{index}", title=f"消息 {index}", minutes=index) for index in range(5)]
    repo = FakeNewsRepo(rows)

    seen: list[str] = []
    page_lengths: list[int] = []
    totals: list[int] = []
    for page in (1, 2, 3):
        fact = _run_news(repo, page=page, page_size=2).fact
        assert fact["total"] == 5
        assert fact["total_pages"] == 3
        # count 是总条数（= total），本页条数看 items/news 长度
        assert fact["count"] == 5
        assert fact["items"] == fact["news"]
        totals.append(fact["count"])
        page_lengths.append(len(fact["news"]))
        seen.extend(row["id"] for row in fact["news"])

    assert page_lengths == [2, 2, 1]
    assert totals == [5, 5, 5]
    assert sorted(seen) == sorted(row["id"] for row in rows)
    assert len(set(seen)) == 5


def test_dedup_happens_before_pagination():
    rows = [
        _row("c1", source="cls", title="同一快讯", minutes=0),
        _row("w1", source="wscn", title="同一快讯 ", minutes=1),
        _row("t1", source="ths", title=" 同一快讯", minutes=2),
        _row("c2", source="cls", title="独立消息二", minutes=3),
        _row("c3", source="cls", title="独立消息三", minutes=4),
    ]

    result = _run_news(FakeNewsRepo(rows), page=1, page_size=2)

    assert result.fact["total"] == 3  # 三源同题只算 1 条
    assert [row["id"] for row in result.fact["news"]] == ["cls-c1", "cls-c2"]
    assert result.fact["total_pages"] == 2


def test_source_filter_does_not_dedup():
    rows = [
        _row("w1", source="wscn", title="同一快讯", minutes=0),
        _row("w2", source="wscn", title="同一快讯", minutes=1),
        _row("c1", source="cls", title="同一快讯", minutes=2),
    ]

    result = _run_news(FakeNewsRepo(rows), source="wscn", page_size=10)

    assert result.fact["total"] == 2
    assert [row["id"] for row in result.fact["news"]] == ["wscn-w1", "wscn-w2"]


def test_page_beyond_last_clamps_to_last_page():
    rows = [_row(f"c{index}", title=f"消息 {index}", minutes=index) for index in range(3)]

    fact = _run_news(FakeNewsRepo(rows), page=99, page_size=2).fact

    assert fact["page"] == 2
    assert fact["total_pages"] == 2
    assert [row["id"] for row in fact["news"]] == ["cls-c2"]


def test_page_size_is_clamped_to_100():
    rows = [_row(f"c{index}", title=f"消息 {index}", minutes=index) for index in range(3)]

    fact = _run_news(FakeNewsRepo(rows), page_size=9999).fact

    assert fact["page_size"] == 100


def test_limit_still_works_as_page_size_for_old_callers():
    rows = [_row(f"c{index}", title=f"消息 {index}", minutes=index) for index in range(5)]

    fact = _run_news(FakeNewsRepo(rows), limit=2).fact

    assert fact["page_size"] == 2
    assert fact["total"] == 5
    assert fact["count"] == 5  # 总条数；本页 2 条看 len(news)
    assert len(fact["news"]) == 2


def test_empty_search_returns_gap():
    result = _run_news(FakeNewsRepo([_row("c1", title="央行降准")]), q="不存在的关键词")

    assert result.gap == "news.empty"


# ---------------------------------------------------------------- 原始统计


def test_stats_counts_raw_rows_by_source_and_day():
    rows = [
        _row("c1", source="cls", title="同一快讯", at=datetime(2026, 11, 20, 9, 0, tzinfo=CN_TZ)),
        _row("w1", source="wscn", title="同一快讯", at=datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ)),
        _row("c2", source="cls", title="另一条", at=datetime(2026, 11, 19, 23, 50, tzinfo=CN_TZ)),
    ]

    result = _run_stats(FakeNewsRepo(rows))

    assert result.gap is None
    assert result.fact["total"] == 3  # 不去重，库里几条就是几条
    assert result.fact["by_source"] == {"cls": 2, "wscn": 1}
    assert result.fact["by_day"] == [
        {"date": "2026-11-20", "count": 2},
        {"date": "2026-11-19", "count": 1},
    ]


def test_stats_forwards_filters():
    repo = FakeNewsRepo([_row("c1", source="cls", title="央行降准", at=BASE)])

    _run_stats(repo, q="降准", source="cls", date=date(2026, 11, 20))

    assert repo.stats_calls == [
        {
            "q": "降准",
            "source": "cls",
            "since": datetime(2026, 11, 20, 0, 0, tzinfo=CN_TZ),
            "until": datetime(2026, 11, 21, 0, 0, tzinfo=CN_TZ),
        }
    ]


def test_stats_empty_returns_zero_shapes():
    result = _run_stats(FakeNewsRepo([]))

    assert result.gap is None
    assert result.fact == {"total": 0, "by_source": {}, "by_day": [], "by_topic": []}


def test_stats_by_topic_follows_source_while_summary_stays_global():
    rows = [
        _row("c1", source="cls", title="一", sectors=["新能源汽车", "锂电"]),
        _row("w1", source="wscn", title="二", sectors=["新能源汽车"]),
        _row("t1", source="ths", title="三"),
    ]

    fact = _run_stats(FakeNewsRepo(rows), source="cls").fact

    # 题材榜随 source 收窄；总数 / 分源仍是全量口径（切来源不归零）
    assert fact["total"] == 3
    assert fact["by_source"] == {"cls": 1, "wscn": 1, "ths": 1}
    assert fact["by_topic"] == [
        {"name": "新能源汽车", "count": 1},
        {"name": "锂电", "count": 1},
    ]


def test_stats_by_topic_switches_with_source():
    rows = [
        _row("c1", source="cls", title="一", sectors=["半导体"]),
        _row("w1", source="wscn", title="二", sectors=["新能源汽车"]),
    ]
    repo = FakeNewsRepo(rows)

    assert _run_stats(repo, source="cls").fact["by_topic"] == [
        {"name": "半导体", "count": 1}
    ]
    assert _run_stats(repo, source="wscn").fact["by_topic"] == [
        {"name": "新能源汽车", "count": 1}
    ]
    # 不传 source 时是全部题材
    assert _run_stats(repo).fact["by_topic"] == [
        {"name": "半导体", "count": 1},
        {"name": "新能源汽车", "count": 1},
    ]


def test_stats_by_topic_sorts_by_count_then_name_and_limits():
    # 16 个题材各 1 条 + 「热门」3 条：热门排第一，其余按名字升序，截到 NEWS_TOPIC_LIMIT
    rows = [_row(f"hot{index}", title=f"热门 {index}", sectors=["热门"]) for index in range(3)]
    rows += [
        _row(f"t{index}", title=f"题材 {index}", sectors=[f"题材{index:02d}"])
        for index in range(NEWS_TOPIC_LIMIT + 1)
    ]

    by_topic = _run_stats(FakeNewsRepo(rows)).fact["by_topic"]

    assert len(by_topic) == NEWS_TOPIC_LIMIT
    assert by_topic[0] == {"name": "热门", "count": 3}
    rest = [item["name"] for item in by_topic[1:]]
    assert rest == sorted(rest)


# ---------------------------------------------------------------- 题材过滤


def test_topic_filter_matches_sector_name():
    rows = [
        _row("c1", title="新能源车销量创新高", sectors=["新能源汽车"]),
        _row("c2", title="半导体扩产", sectors=["半导体"]),
        _row("c3", title="新能源车再报", sectors=["新能源汽车"]),
    ]
    repo = FakeNewsRepo(rows)

    result = _run_news(repo, topic="新能源汽车")

    assert [row["id"] for row in result.fact["news"]] == ["cls-c1", "cls-c3"]
    assert result.fact["total"] == 2
    assert repo.dedup_calls[0]["topic"] == "新能源汽车"


def test_topic_ands_with_source_and_query():
    rows = [
        _row("c1", source="cls", title="降准落地", sectors=["银行"]),
        _row("w1", source="wscn", title="降准落地", sectors=["银行"]),
        _row("c2", source="cls", title="降准预期", sectors=["证券"]),
    ]

    result = _run_news(FakeNewsRepo(rows), topic="银行", source="cls", q="降准")

    assert [row["id"] for row in result.fact["news"]] == ["cls-c1"]


def test_topic_filter_empty_result_returns_gap():
    result = _run_news(FakeNewsRepo([_row("c1", sectors=["半导体"])]), topic="银行")

    assert result.gap == "news.empty"
