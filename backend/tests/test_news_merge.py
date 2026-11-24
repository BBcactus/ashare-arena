"""资讯读路径同题去重单测（不连库不联网）。

口径：同一标题（去空白 + 截 40 字）被多源都报到时只展示主源那条，
优先级 `cls` > `wscn` > `ths`；**归并在截断之前**，否则最新一页会被跨源重复占满。
去重只影响展示，库里原始记录保留（用例不负责删数据）。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from app.marketdata.application.board_history import (
    NEWS_SEARCH_MAX,
    GetNews,
    merge_same_title,
)
from app.shared.kernel.time import CN_TZ

BASE = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)


def _row(
    news_id: str,
    *,
    source: str,
    title: str,
    minutes: int = 0,
) -> dict:
    return {
        "id": f"{source}-{news_id}",
        "source": source,
        "title": title,
        "content": "正文",
        "topics": {"sectors": [], "stocks": [], "level": ""},
        "published_at": BASE - timedelta(minutes=minutes),
    }


def test_same_title_keeps_primary_source():
    rows = [
        _row("t1", source="ths", title="某公司中标 10 亿", minutes=0),
        _row("w1", source="wscn", title="某公司中标10亿 ", minutes=1),
        _row("c1", source="cls", title=" 某公司中标10亿", minutes=2),
    ]

    merged = merge_same_title(rows, 10)

    assert [row["id"] for row in merged] == ["cls-c1"]
    # 原始行不被改动（展示口径，不删数据）
    assert len(rows) == 3


def test_priority_is_cls_then_wscn_then_ths():
    for sources, expected in (
        (["ths", "wscn"], "wscn-w1"),
        (["ths", "cls"], "cls-c1"),
        (["wscn", "ths"], "wscn-w1"),
    ):
        rows = [
            _row(f"{source[0]}1", source=source, title="同一条消息") for source in sources
        ]
        rows.sort(key=lambda row: row["source"])  # 输入顺序不该影响结果
        assert merge_same_title(rows, 10)[0]["id"] == expected


def test_different_titles_are_not_merged():
    rows = [
        _row("c1", source="cls", title="央行降准 0.5 个百分点"),
        _row("c2", source="cls", title="证监会发布新规"),
        _row("t1", source="ths", title="某公司中标 10 亿"),
    ]

    merged = merge_same_title(rows, 10)

    assert len(merged) == 3


def test_merge_truncates_after_dedup_and_sorts_by_published_at():
    # 最新 10 条是同一标题的三源重复（cls 主源 + 两条被丢弃），另两条是更早的独立消息
    rows = [
        _row(f"{source}-dup", source=source, title="重复快讯", minutes=0)
        for source in ("cls", "wscn", "ths")
    ]
    rows += [
        _row("old1", source="cls", title="较早的消息一", minutes=30),
        _row("old2", source="ths", title="较早的消息二", minutes=60),
    ]

    merged = merge_same_title(rows, 2)

    assert [row["id"] for row in merged] == ["cls-cls-dup", "cls-old1"]
    assert merged[0]["published_at"] > merged[1]["published_at"]


def test_empty_title_falls_back_to_id_and_does_not_merge_all():
    rows = [
        _row("c1", source="cls", title=""),
        _row("t1", source="ths", title=""),
    ]

    assert len(merge_same_title(rows, 10)) == 2


# ---------------------------------------------------------------- 读用例


class _NewsRepo:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.calls: list[dict] = []
        self.dedup_calls: list[dict] = []

    async def search_news(
        self,
        *,
        q: str | None = None,
        source: str | None = None,
        since=None,
        until=None,
        topic: str | None = None,
        limit: int = NEWS_SEARCH_MAX,
    ) -> list[dict]:
        self.calls.append(
            {
                "q": q,
                "source": source,
                "since": since,
                "until": until,
                "topic": topic,
                "limit": limit,
            }
        )
        rows = [row for row in self.rows if source is None or row["source"] == source]
        return rows[:limit]

    async def search_news_dedup_page(
        self,
        *,
        q: str | None = None,
        since=None,
        until=None,
        topic: str | None = None,
        page: int = 1,
        page_size: int = 50,
    ) -> tuple[list[dict], int, int]:
        """内存版 SQL 去重分页（与 `search_news_dedup_page` 同契约）。"""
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
        merged = merge_same_title(list(self.rows), len(self.rows))
        total = len(merged)
        total_pages = max(1, -(-total // page_size))
        effective = min(max(1, page), total_pages)
        start = (effective - 1) * page_size
        return merged[start : start + page_size], total, effective


def _scope(repo: _NewsRepo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


def test_get_news_dedups_before_paging():
    rows = [
        _row("c1", source="cls", title="重复标题", minutes=0),
        _row("w1", source="wscn", title="重复标题", minutes=1),
        _row("t1", source="ths", title="重复标题", minutes=2),
        _row("c2", source="cls", title="另一条", minutes=3),
    ]
    repo = _NewsRepo(rows)

    # 旧调用方式：不给 page_size 时 limit 就是页大小
    result = asyncio.run(GetNews(_scope(repo)).execute(limit=2))

    # 无 source 时归并 + 分页都走 SQL 版本，不再全量拉 6 万行
    assert repo.calls == []
    assert repo.dedup_calls == [
        {
            "q": None,
            "since": None,
            "until": None,
            "topic": None,
            "page": 1,
            "page_size": 2,
        }
    ]
    assert result.fact["count"] == 2
    assert result.fact["total"] == 2  # 去重后 2 条（三源重复算 1 条）
    assert result.fact["page_size"] == 2
    assert [row["id"] for row in result.fact["news"]] == ["cls-c1", "cls-c2"]


def test_get_news_with_source_filter_does_not_merge_other_sources():
    rows = [
        _row("c1", source="cls", title="重复标题"),
        _row("w1", source="wscn", title="重复标题"),
    ]
    repo = _NewsRepo(rows)

    result = asyncio.run(GetNews(_scope(repo)).execute(limit=10, source="wscn"))

    # 「只看某源」就是那个源的全部资讯，不按主源归并
    assert repo.calls[0]["source"] == "wscn"
    assert [row["id"] for row in result.fact["news"]] == ["wscn-w1"]


def test_get_news_empty_returns_gap():
    result = asyncio.run(GetNews(_scope(_NewsRepo([]))).execute(limit=10))

    assert result.gap == "news.empty"
