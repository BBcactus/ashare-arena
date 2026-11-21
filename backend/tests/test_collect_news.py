"""资讯周期采集单测（不连库不联网）。

覆盖：同花顺 7×24 解析与字段口径、用例去重 / 不重插 / 空返回 / 单源失败降级、
仓储 `ON CONFLICT DO NOTHING` 幂等 SQL。
连库语义（真实冲突执行）由仓储编译 SQL + 迁移冒烟覆盖。
"""
from __future__ import annotations

import asyncio
from datetime import datetime

from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_news import CollectNews
from app.marketdata.domain.models import NewsItem
from app.marketdata.infrastructure.news_source import ThsNewsAdapter, parse_ths_news
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)
CTIME = int(NOW.timestamp())


def _item(news_id: str = "1", *, title: str = "标题") -> NewsItem:
    return NewsItem(
        id=f"ths-{news_id}",
        source="ths",
        title=title,
        content="摘要",
        topics={"sectors": [], "stocks": [], "level": ""},
        published_at=NOW,
    )


class FakeSource:
    def __init__(self, items: list[NewsItem] | None = None, *, fail: bool = False) -> None:
        self.items = items if items is not None else [_item()]
        self.fail = fail
        self.calls = 0

    async def fetch_latest(self, *, limit: int = 50) -> list[NewsItem]:
        self.calls += 1
        if self.fail:
            raise DataUnavailable("同花顺挂了")
        return self.items


class FakeRepo:
    """模拟 news 主键去重：已存在的 id 不再算新写入。"""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = set(existing or set())
        self.written: list[NewsItem] = []
        self.ingested_at: datetime | None = None

    async def upsert_news(self, items, *, ingested_at: datetime) -> int:
        self.ingested_at = ingested_at
        new = [item for item in items if item.id not in self.existing]
        self.written.extend(new)
        self.existing.update(item.id for item in new)
        return len(new)


# ---------------------------------------------------------------- 解析


def test_parse_ths_news_maps_fields_and_topics():
    item = {
        "id": 123,
        "title": "  某公司中标  ",
        "digest": " 摘要内容 ",
        "ctime": CTIME,
        "color": "red",
        "tags": [{"name": "A股"}, {"name": "人工智能"}, {"name": ""}],
        "stock": [{"stockCode": "sz002015", "name": "协鑫能科"}, {"stockCode": "bad"}],
    }

    news = parse_ths_news(item)

    assert news.id == "ths-123"
    assert news.source == "ths"
    assert news.title == "某公司中标"
    assert news.content == "摘要内容"
    assert news.published_at == NOW
    # 市场标签被过滤，只留真题材；股票代码取 6 位
    assert news.topics["sectors"] == [{"name": "人工智能"}]
    assert news.topics["stocks"] == [{"code": "002015", "name": "协鑫能科"}]
    assert news.topics["level"] == "red"


def test_parse_ths_news_falls_back_to_digest_and_rejects_incomplete():
    item = {"id": 9, "title": "", "digest": "只有摘要没有标题的一长串内容", "ctime": CTIME}

    news = parse_ths_news(item)

    assert news.title == "只有摘要没有标题的一长串内容"[:40]
    assert news.content == "只有摘要没有标题的一长串内容"

    # 缺 id 或缺时间戳直接丢，不落半条
    for bad in ({"title": "x", "ctime": CTIME}, {"id": 1, "title": "x"}):
        try:
            parse_ths_news(bad)
        except DataUnavailable:
            pass
        else:  # pragma: no cover - 断言分支
            raise AssertionError(f"应拒绝不完整 item: {bad}")


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._payload


class _FakeHttpClient:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.urls: list[str] = []

    async def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append(url)
        return _FakeResponse(self.payload)


def test_adapter_fetch_latest_skips_bad_rows():
    client = _FakeHttpClient(
        {
            "data": {
                "list": [
                    {"id": 1, "title": "ok", "ctime": CTIME},
                    {"id": 2, "title": "缺时间"},  # 脏数据被跳过
                ]
            }
        }
    )
    adapter = ThsNewsAdapter(client)  # type: ignore[arg-type]

    items = asyncio.run(adapter.fetch_latest(limit=10))

    assert [item.id for item in items] == ["ths-1"]
    assert client.urls == ["https://news.10jqka.com.cn/tapp/news/push/stock/"]


def test_adapter_raises_on_empty_payload():
    adapter = ThsNewsAdapter(_FakeHttpClient({"data": {"list": []}}))  # type: ignore[arg-type]

    try:
        asyncio.run(adapter.fetch_latest())
    except DataUnavailable:
        pass
    else:  # pragma: no cover - 断言分支
        raise AssertionError("空返回应抛 DataUnavailable")


# ---------------------------------------------------------------- 用例


def test_collect_dedupes_duplicate_ids_in_one_page():
    source = FakeSource([_item("1"), _item("1"), _item("2")])
    repo = FakeRepo()

    result = asyncio.run(CollectNews(source, repo).execute(now=NOW))

    assert result.ran is True
    assert result.fetched == 3
    assert result.written == 2
    assert {item.id for item in repo.written} == {"ths-1", "ths-2"}
    assert repo.ingested_at == NOW


def test_collect_does_not_reinsert_existing_ids():
    source = FakeSource([_item("1"), _item("2")])
    repo = FakeRepo(existing={"ths-1", "ths-2"})

    result = asyncio.run(CollectNews(source, repo).execute(now=NOW))

    assert result.ran is True
    assert result.written == 0
    assert repo.written == []


def test_collect_records_gap_on_source_failure():
    source = FakeSource(fail=True)
    repo = FakeRepo()

    result = asyncio.run(CollectNews(source, repo).execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "fetch_failed"
    assert "news:fetch_failed:DataUnavailable" in result.gaps
    assert repo.written == []


def test_collect_skips_without_source():
    result = asyncio.run(CollectNews(None, FakeRepo()).execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "source_unavailable"


def test_collect_skips_on_empty_page():
    result = asyncio.run(CollectNews(FakeSource([]), FakeRepo()).execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "empty"


# ---------------------------------------------------------------- 仓储幂等


class _FakeExecuteResult:
    rowcount = 1


class _RecordingSession:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, stmt):
        self.statements.append(str(stmt.compile(dialect=postgresql.dialect())))
        return _FakeExecuteResult()


def test_repository_upsert_news_is_on_conflict_do_nothing():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    written = asyncio.run(repo.upsert_news([_item("1")], ingested_at=NOW))

    assert written == 1
    assert "ON CONFLICT (id) DO NOTHING" in session.statements[0]
    assert "published_at" in session.statements[0]


def test_repository_upsert_news_empty_is_noop():
    session = _RecordingSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    assert asyncio.run(repo.upsert_news([], ingested_at=NOW)) == 0
    assert session.statements == []
