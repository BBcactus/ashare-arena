"""资讯周期采集单测（不连库不联网）。

覆盖：财联社 / 华尔街见闻 / 同花顺三源的解析与字段口径、财联社签名与 errno、
用例多源并发 / 部分失败隔离 / 全失败降级 / 按 id 去重、仓储 `ON CONFLICT DO NOTHING` 幂等 SQL。
连库语义（真实冲突执行）由仓储编译 SQL + 迁移冒烟覆盖。
"""
from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime

from sqlalchemy.dialects import postgresql

from app.marketdata.application.collect_news import CollectNews
from app.marketdata.domain.models import NewsItem
from app.marketdata.infrastructure.news_source import (
    ClsNewsAdapter,
    ThsNewsAdapter,
    WscnNewsAdapter,
    cls_sign,
    parse_cls_news,
    parse_ths_news,
    parse_wscn_news,
)
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

NOW = datetime(2026, 11, 20, 10, 0, 0, tzinfo=CN_TZ)
CTIME = int(NOW.timestamp())


def _item(news_id: str = "1", *, title: str = "标题", source: str = "ths") -> NewsItem:
    return NewsItem(
        id=f"{source}-{news_id}",
        source=source,
        title=title,
        content="摘要",
        topics={"sectors": [], "stocks": [], "level": ""},
        published_at=NOW,
    )


class FakeSource:
    def __init__(
        self,
        items: list[NewsItem] | None = None,
        *,
        fail: bool = False,
        name: str = "ths",
    ) -> None:
        self.source_name = name
        self.items = items if items is not None else [_item(source=name)]
        self.fail = fail
        self.calls = 0

    async def fetch_latest(self, *, limit: int = 50) -> list[NewsItem]:
        self.calls += 1
        if self.fail:
            raise DataUnavailable(f"{self.source_name} 挂了")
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
    def __init__(self, payload: dict | list[dict]) -> None:
        # 可传列表表示按调用顺序依次返回（重试用例）
        self.payloads = payload if isinstance(payload, list) else [payload]
        self.urls: list[str] = []
        self.params: list[dict] = []

    async def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append(url)
        self.params.append(dict(params or {}))
        index = min(len(self.urls), len(self.payloads)) - 1
        return _FakeResponse(self.payloads[index])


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


# ---------------------------------------------------------------- 财联社


def test_cls_sign_is_md5_of_sha1_of_sorted_query():
    params = {"rn": "50", "app": "CailianpressWeb", "os": "web", "sv": "7.7.5"}

    sign = cls_sign(params)

    # 与网页端公开算法一致：按 key 升序 → & 拼 → sha1 hex → md5 hex
    query = "app=CailianpressWeb&os=web&rn=50&sv=7.7.5"
    expected = hashlib.md5(hashlib.sha1(query.encode()).hexdigest().encode()).hexdigest()
    assert sign == expected
    assert len(sign) == 32


def test_parse_cls_news_maps_fields_and_filters_column_names():
    item = {
        "id": 8888,
        "title": "  某公司签订大单  ",
        "content": "【某公司签订大单】金额 10 亿",
        "ctime": CTIME,
        "level": "a",
        "subjects": [
            {"subject_name": "人工智能"},
            {"subject_name": "盘面直播"},  # 栏目名，不是题材
            {"subject_name": "A股公告速递"},
            {"subject_name": "光伏"},
            {"subject_name": "人工智能"},  # 重复去重
            {"subject_name": ""},
        ],
        "stock_list": [
            {"StockID": "sz002015", "name": "协鑫能科"},
            {"StockID": "bad"},
        ],
    }

    news = parse_cls_news(item)

    assert news.id == "cls-8888"
    assert news.source == "cls"
    assert news.title == "某公司签订大单"
    assert news.content == "【某公司签订大单】金额 10 亿"
    assert news.published_at == NOW
    assert news.topics["sectors"] == [{"name": "人工智能"}, {"name": "光伏"}]
    assert news.topics["stocks"] == [{"code": "002015", "name": "协鑫能科"}]
    assert news.topics["level"] == "A"


def test_parse_cls_news_falls_back_to_inline_title_and_rejects_incomplete():
    item = {"id": 1, "title": "", "content": "【没有独立标题的电报】正文……", "ctime": CTIME}

    news = parse_cls_news(item)

    assert news.title == "没有独立标题的电报"

    for bad in ({"content": "x", "ctime": CTIME}, {"id": 1, "content": "x"}):
        try:
            parse_cls_news(bad)
        except DataUnavailable:
            pass
        else:  # pragma: no cover - 断言分支
            raise AssertionError(f"应拒绝不完整 item: {bad}")


def test_cls_adapter_sends_sign_and_skips_bad_rows():
    client = _FakeHttpClient(
        {
            "errno": 0,
            "data": {
                "roll_data": [
                    {"id": 1, "title": "ok", "content": "ok", "ctime": CTIME},
                    {"id": 2, "title": "缺时间戳", "content": "x"},  # 脏数据被跳过
                ]
            },
        }
    )
    adapter = ClsNewsAdapter(client)  # type: ignore[arg-type]

    items = asyncio.run(adapter.fetch_latest(limit=20))

    assert [item.id for item in items] == ["cls-1"]
    assert client.urls == ["https://www.cls.cn/v1/roll/get_roll_list"]
    sent = client.params[0]
    assert sent["rn"] == "20"
    assert sent["app"] == "CailianpressWeb"
    assert sent["sign"] == cls_sign(
        {"app": "CailianpressWeb", "os": "web", "sv": "7.7.5", "rn": "20"}
    )


def test_cls_adapter_raises_on_errno_without_retry():
    client = _FakeHttpClient({"errno": 10012, "msg": "sign error", "data": {}})
    adapter = ClsNewsAdapter(client, retries=3)  # type: ignore[arg-type]

    try:
        asyncio.run(adapter.fetch_latest())
    except DataUnavailable as exc:
        assert "10012" in str(exc)
    else:  # pragma: no cover - 断言分支
        raise AssertionError("errno 异常应抛 DataUnavailable")
    # 签名换了重试也没用：只发一次
    assert len(client.urls) == 1


def test_cls_adapter_raises_on_empty_payload():
    adapter = ClsNewsAdapter(  # type: ignore[arg-type]
        _FakeHttpClient({"errno": "0", "data": {"roll_data": []}})
    )

    try:
        asyncio.run(adapter.fetch_latest())
    except DataUnavailable:
        pass
    else:  # pragma: no cover - 断言分支
        raise AssertionError("空返回应抛 DataUnavailable")


# ---------------------------------------------------------------- 华尔街见闻


def test_parse_wscn_news_maps_fields_and_empty_sectors_is_ok():
    item = {
        "id": 4321,
        "title": " 美联储维持利率不变 ",
        "content_text": "美联储维持利率不变，点阵图下调……",
        "display_time": CTIME,
        "score": 2,
        "related_themes": [{"name": "美联储"}],
        "tags": [{"name": "美联储"}, {"name": "宏观"}],
        "symbols": [{"code": "sh600000", "name": "浦发银行"}],
    }

    news = parse_wscn_news(item)

    assert news.id == "wscn-4321"
    assert news.source == "wscn"
    assert news.title == "美联储维持利率不变"
    assert news.published_at == NOW
    assert news.topics["sectors"] == [{"name": "美联储"}, {"name": "宏观"}]
    assert news.topics["stocks"] == [{"code": "600000", "name": "浦发银行"}]
    assert news.topics["level"] == "2"

    # 海外宏观常没有题材：sectors 为空是预期，不伪造
    bare = parse_wscn_news(
        {"id": 1, "title": "某海外消息", "content_text": "x", "display_time": CTIME}
    )
    assert bare.topics["sectors"] == []
    assert bare.topics["stocks"] == []


def test_parse_wscn_news_falls_back_to_inline_title_and_rejects_incomplete():
    news = parse_wscn_news(
        {"id": 7, "content_text": "【正文标题】详情", "display_time": CTIME}
    )
    assert news.title == "正文标题"

    for bad in ({"content_text": "x", "display_time": CTIME}, {"id": 1, "content_text": "x"}):
        try:
            parse_wscn_news(bad)
        except DataUnavailable:
            pass
        else:  # pragma: no cover - 断言分支
            raise AssertionError(f"应拒绝不完整 item: {bad}")


def test_wscn_adapter_skips_bad_rows():
    client = _FakeHttpClient(
        {
            "code": 20000,
            "data": {
                "items": [
                    {"id": 1, "title": "ok", "content_text": "ok", "display_time": CTIME},
                    {"id": 2, "title": "缺时间", "content_text": "x"},
                ]
            },
        }
    )
    adapter = WscnNewsAdapter(client)  # type: ignore[arg-type]

    items = asyncio.run(adapter.fetch_latest(limit=30))

    assert [item.id for item in items] == ["wscn-1"]
    assert client.urls == ["https://api-one.wallstcn.com/apiv1/content/lives"]
    assert client.params[0]["channel"] == "global-channel"
    assert client.params[0]["limit"] == "30"


# ---------------------------------------------------------------- 用例


def test_collect_dedupes_duplicate_ids_in_one_page():
    source = FakeSource([_item("1"), _item("1"), _item("2")])
    repo = FakeRepo()

    result = asyncio.run(CollectNews([source], repo).execute(now=NOW))

    assert result.ran is True
    assert result.fetched == 3
    assert result.written == 2
    assert {item.id for item in repo.written} == {"ths-1", "ths-2"}
    assert repo.ingested_at == NOW


def test_collect_does_not_reinsert_existing_ids():
    source = FakeSource([_item("1"), _item("2")])
    repo = FakeRepo(existing={"ths-1", "ths-2"})

    result = asyncio.run(CollectNews([source], repo).execute(now=NOW))

    assert result.ran is True
    assert result.written == 0
    assert repo.written == []


def test_collect_all_sources_fail_is_skipped_with_per_source_gaps():
    repo = FakeRepo()
    sources = [
        FakeSource(fail=True, name="cls"),
        FakeSource(fail=True, name="wscn"),
        FakeSource(fail=True, name="ths"),
    ]

    result = asyncio.run(CollectNews(sources, repo).execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "fetch_failed"
    assert result.gaps == (
        "news:fetch_failed:cls:DataUnavailable",
        "news:fetch_failed:wscn:DataUnavailable",
        "news:fetch_failed:ths:DataUnavailable",
    )
    assert repo.written == []


def test_collect_merges_three_sources_and_dedupes_ids():
    sources = [
        FakeSource([_item("c1", source="cls"), _item("c2", source="cls")], name="cls"),
        FakeSource([_item("w1", source="wscn")], name="wscn"),
        FakeSource([_item("t1", source="ths"), _item("t1", source="ths")], name="ths"),
    ]
    repo = FakeRepo()

    result = asyncio.run(CollectNews(sources, repo).execute(now=NOW))

    assert result.ran is True
    assert result.skipped is None
    assert result.gaps == ()
    # fetched 是各源原始条数之和，written 是按 id 去重后的新增
    assert result.fetched == 5
    assert result.written == 4
    assert {item.id for item in repo.written} == {"cls-c1", "cls-c2", "wscn-w1", "ths-t1"}


def test_collect_partial_failure_still_writes_and_records_gap():
    sources = [
        FakeSource([_item("c1", source="cls")], name="cls"),
        FakeSource(fail=True, name="wscn"),
        FakeSource([_item("t1", source="ths")], name="ths"),
    ]
    repo = FakeRepo()

    result = asyncio.run(CollectNews(sources, repo).execute(now=NOW))

    assert result.ran is True
    assert result.skipped is None
    assert result.written == 2
    assert result.gaps == ("news:fetch_failed:wscn:DataUnavailable",)
    assert {item.id for item in repo.written} == {"cls-c1", "ths-t1"}


async def test_collect_fetches_sources_concurrently():
    """三源必须并发：串行的话第一个源的 barrier 等不到第三个，会超时失败。"""
    barrier = asyncio.Barrier(3)

    class BarrierSource:
        def __init__(self, name: str, items: list[NewsItem]) -> None:
            self.source_name = name
            self.items = items
            self.error: Exception | None = None

        async def fetch_latest(self, *, limit: int = 50) -> list[NewsItem]:
            try:
                await asyncio.wait_for(barrier.wait(), timeout=2.0)
            except TimeoutError as exc:  # 串行执行才会走到这里
                self.error = exc
                raise
            return self.items

    sources = [
        BarrierSource("cls", [_item("c1", source="cls")]),
        BarrierSource("wscn", [_item("w1", source="wscn")]),
        BarrierSource("ths", [_item("t1", source="ths")]),
    ]
    result = await CollectNews(sources, FakeRepo()).execute(now=NOW)  # type: ignore[arg-type]

    assert [source.error for source in sources] == [None, None, None]
    assert result.ran is True
    assert result.written == 3


def test_collect_skips_without_source():
    result = asyncio.run(CollectNews([], FakeRepo()).execute(now=NOW))

    assert result.ran is False
    assert result.skipped == "source_unavailable"


def test_collect_ignores_none_sources():
    source = FakeSource([_item("1")])

    result = asyncio.run(CollectNews([None, source], FakeRepo()).execute(now=NOW))

    assert result.ran is True
    assert result.written == 1
    assert result.gaps == ()


def test_collect_skips_on_empty_page():
    result = asyncio.run(CollectNews([FakeSource([])], FakeRepo()).execute(now=NOW))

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
