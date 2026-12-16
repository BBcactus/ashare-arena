"""记忆检索 `memory_search`（自主进化 Phase 3 · 片 C）。

覆盖：frontmatter 解析、关键词命中（标题/description/正文，不区分大小写）、
tags AND 筛选、status 默认 active / 显式回看旧结论、空结果、范围限定（只搜本 agent
的 `memory/**/*.md`，排除索引/工作区文件/冲突副本）、只读边界。
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.agent.application.memory_search import SearchMemoryFiles
from app.agent.domain.memory_files import MemoryFile, byte_size, sha256_of
from app.agent.domain.memory_search import (
    MEMORY_STATUS_DEFAULT,
    MemoryDocument,
    MemoryIndexEntry,
    build_memory_document,
    parse_memory_index,
    search_memory_documents,
)
from app.shared.kernel.errors import InvalidArgument
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(7)


def _file(path: str, content: str) -> MemoryFile:
    return MemoryFile(
        agent_id=AGENT_ID,
        path=path,
        content=content,
        sha256=sha256_of(content),
        version=1,
        size=byte_size(content),
        updated_at=datetime.now(UTC),
    )


class FakeRepo:
    """只实现检索用到的方法；不实现任何写方法——用例若偷偷写会 AttributeError。"""

    def __init__(self, files: dict[str, MemoryFile]) -> None:
        self.files = dict(files)

    async def list_memory_files(self, agent_id: int) -> list[MemoryFile]:
        assert agent_id == AGENT_ID  # 归属来自凭据，不接受跨 agent 查询
        return [self.files[path] for path in sorted(self.files)]


RISK = """---
tags: [交易, 风控]
description: 风控口径与熔断处理
status: active
updated: 2026-12-01
related: [[position-management]]
---
# 风控口径

单票不超过总仓位的 20%。触发熔断只许平仓，不许开新仓。
如果日亏损触及 -3%，当天停止开仓并复盘。
"""

POSITION = """---
tags: [交易, 仓位]
description: 仓位管理
status: active
updated: 2026-11-20
related: [[risk-rules]]
---
# 仓位管理

分批建仓，单笔不超过计划仓位的 1/3。
"""

OLD = """---
tags: [交易, 风控]
description: 旧版熔断阈值（已被 risk-rules 取代）
status: outdated
updated: 2026-09-01
---
# 旧熔断阈值

日亏损 -5% 才熔断。
"""


# ---------------------------------------------------------------- frontmatter


def test_build_memory_document_parses_frontmatter() -> None:
    doc = build_memory_document("memory/risk-rules.md", RISK)
    assert doc.title == "风控口径"
    assert doc.description == "风控口径与熔断处理"
    assert doc.tags == ("交易", "风控")
    assert doc.status == "active"
    assert doc.updated == "2026-12-01"
    assert doc.related == ("position-management",)
    assert "tags:" not in doc.body and "单票不超过总仓位的 20%" in doc.body
    assert doc.slug == "risk-rules"


def test_unclosed_frontmatter_is_treated_as_body() -> None:
    doc = build_memory_document("memory/broken.md", "---\ntags: [a]\n没有闭合\n正文关键词")
    assert doc.tags == ()
    assert "正文关键词" in doc.body


def test_missing_status_defaults_active_and_index_fills_title() -> None:
    index = parse_memory_index(
        "- [[risk-rules|风控口径]] 2026-12-01 — 风控口径与熔断处理\n"
        "- [[position|仓位管理]] 2026-11-20 — 仓位管理\n"
    )
    assert index["risk-rules"] == MemoryIndexEntry(
        title="风控口径", description="风控口径与熔断处理"
    )
    doc = build_memory_document(
        "memory/position.md", "---\ntags: [交易]\n---\n正文没有 H1\n", index=index
    )
    assert doc.status == MEMORY_STATUS_DEFAULT
    assert doc.title == "仓位管理"
    assert doc.description == "仓位管理"


# ---------------------------------------------------------------- 关键词


def _docs() -> list[MemoryDocument]:
    return [
        build_memory_document("memory/risk-rules.md", RISK),
        build_memory_document("memory/position.md", POSITION),
        build_memory_document("memory/old.md", OLD),
    ]


def test_keyword_matches_title_description_and_body_case_insensitive() -> None:
    docs = [
        build_memory_document(
            "memory/a.md",
            "---\ndescription: 英伟达（NVDA）产业链\n---\n# NVDA 观察\n正文提到 nvda 一次。",
        )
    ]
    hits = search_memory_documents(docs, q="nvda")
    assert len(hits) == 1
    hit = hits[0]
    # 标题 5 + description 3 + 正文 2 次（H1 也在正文里）
    assert hit.score == 10
    assert "NVDA" in hit.snippet

    # 中文同样走子串，不需要分词
    assert [hit.slug for hit in search_memory_documents(_docs(), q="熔断")] == [
        "risk-rules"
    ]  # outdated 默认不出现
    assert "熔断" in search_memory_documents(_docs(), q="熔断")[0].snippet


def test_title_hit_returns_snippet_from_body() -> None:
    hits = search_memory_documents(_docs(), q="仓位管理", status="active")
    position = next(hit for hit in hits if hit.slug == "position")
    assert position.score >= 5  # 标题命中
    assert "仓位管理" in position.snippet


# ---------------------------------------------------------------- tags


def test_tags_filter_requires_all_tags() -> None:
    # 两份都带「交易」标签，但只有 position 的正文提到「分批」
    assert [hit.slug for hit in search_memory_documents(_docs(), q="分批", tags=["交易"])] == [
        "position"
    ]
    # AND：position 没有「风控」标签
    assert search_memory_documents(_docs(), q="分批", tags=["交易", "风控"]) == []
    assert [hit.slug for hit in search_memory_documents(_docs(), q="分批", tags=["交易", "仓位"])] == [
        "position"
    ]
    # 标签大小写不敏感
    docs = [build_memory_document("memory/x.md", "---\ntags: [Macro]\n---\n# 宏观\n")]
    assert len(search_memory_documents(docs, q="宏观", tags=["macro"])) == 1


# ---------------------------------------------------------------- status


def test_status_filter_defaults_to_active() -> None:
    slugs = [hit.slug for hit in search_memory_documents(_docs(), q="熔断")]
    assert slugs == ["risk-rules"]
    archived = search_memory_documents(_docs(), q="熔断", status="outdated")
    assert [hit.slug for hit in archived] == ["old"]
    assert search_memory_documents(_docs(), q="熔断", status="archived") == []


def test_invalid_status_raises_instead_of_silently_empty() -> None:
    with pytest.raises(InvalidArgument):
        search_memory_documents(_docs(), q="熔断", status="draft")


def test_empty_query_and_bad_limit_raise() -> None:
    with pytest.raises(InvalidArgument):
        search_memory_documents(_docs(), q="   ")
    with pytest.raises(InvalidArgument):
        search_memory_documents(_docs(), q="熔断", limit=0)


def test_no_match_returns_empty_list() -> None:
    assert search_memory_documents(_docs(), q="永不对命中") == []


def test_results_sorted_by_score_then_path_and_limited() -> None:
    hits = search_memory_documents(_docs(), q="仓")
    assert [hit.slug for hit in hits] == ["position", "risk-rules"]
    assert hits[0].score > hits[1].score
    assert len(search_memory_documents(_docs(), q="仓", limit=1)) == 1


# ---------------------------------------------------------------- 用例范围


async def test_scope_only_this_agents_memory_topic_files() -> None:
    repo = FakeRepo(
        {
            "MEMORY.md": _file(
                "MEMORY.md", "- [[risk-rules|风控口径]] 2026-12-01 — 风控口径与熔断处理\n"
            ),
            "AGENTS.md": _file("AGENTS.md", "# 协作约定\n熔断只许平仓\n"),
            "SOUL.md": _file("SOUL.md", "# 长期职责\n熔断相关研究\n"),
            "memory/risk-rules.md": _file("memory/risk-rules.md", RISK),
            "memory/risk-rules.server.md": _file(
                "memory/risk-rules.server.md", RISK.replace("-3%", "-4%")
            ),
            "memory/archive/old.md": _file("memory/archive/old.md", OLD),
        }
    )
    fact = await SearchMemoryFiles(repo).execute(AGENT_ID, q="熔断")
    # 只数主题文件：archive/ 是留档副本，默认 excluded（listener 2.0）
    assert fact["scanned"] == 1
    assert fact["count"] == 1
    assert [item["path"] for item in fact["items"]] == ["memory/risk-rules.md"]
    # 索引只用于兜底描述，自身不出现在命中里
    assert fact["scope"].startswith("memory/")

    # 归档副本默认不出现（即使 status 命中）
    archived = await SearchMemoryFiles(repo).execute(AGENT_ID, q="熔断", status="outdated")
    assert [item["path"] for item in archived["items"]] == []

    # 显式指定归档前缀时才回看
    explicit = await SearchMemoryFiles(repo).execute(
        AGENT_ID, q="熔断", source="topic", path_prefix="memory/archive/", status="outdated"
    )
    assert [item["path"] for item in explicit["items"]] == ["memory/archive/old.md"]


async def test_search_is_read_only() -> None:
    repo = FakeRepo({"memory/risk-rules.md": _file("memory/risk-rules.md", RISK)})
    before = {path: (file.content, file.version) for path, file in repo.files.items()}
    await SearchMemoryFiles(repo).execute(AGENT_ID, q="熔断", tags=["风控"])
    after = {path: (file.content, file.version) for path, file in repo.files.items()}
    assert after == before
    # FakeRepo 没有 commit / write_memory_file：用例真的调用会 AttributeError
    assert not hasattr(repo, "commit")


async def test_empty_memory_returns_empty_not_error() -> None:
    fact = await SearchMemoryFiles(FakeRepo({})).execute(AGENT_ID, q="熔断")
    assert fact == {
        "query": "熔断",
        "tags": [],
        "status": "active",
        "items": [],
        "count": 0,
        "scanned": 0,
        "source": "topic",
        "path_prefix": None,
        "scope": "memory/**/*.md（本 agent 自己的记忆，不含会话摘要）",
    }


# ---------------------------------------------------------------- REST 链路


async def test_rest_memory_search_scopes_to_credential_and_parses_repeated_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 FastAPI 路由：apikey 对应的 agent 才能搜；`tags` 重复查询参数按 list 收。"""
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import httpx

    from app.agent.api import routes as agent_routes
    from app.identity.api.deps import require_agent
    from app.main import app

    captured: dict = {}

    class FakeSearch:
        def __init__(self, repo, *, digests=None, owner_user_id=None) -> None:
            self.repo = repo
            self.digests = digests
            self.owner_user_id = owner_user_id

        async def execute(
            self, agent_id, *, q, tags=(), status=None, limit=20, source="topic", path_prefix=None
        ):
            captured.update(
                agent_id=agent_id,
                q=q,
                tags=list(tags),
                status=status,
                limit=limit,
                source=source,
                path_prefix=path_prefix,
            )
            return {"items": [], "count": 0, "scanned": 0}

    @asynccontextmanager
    async def session_scope():
        yield object()

    monkeypatch.setattr(agent_routes, "session_scope", session_scope)
    monkeypatch.setattr(agent_routes, "SqlAgentRepository", lambda session: object())
    monkeypatch.setattr(agent_routes, "SearchMemoryFiles", FakeSearch)
    app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
        agent=SimpleNamespace(id=AGENT_ID, owner_user_id=agent_uuid(1))
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                f"/api/v1/agents/{AGENT_ID}/memory/search",
                params=[("q", "熔断"), ("tags", "风控"), ("tags", "交易")],
            )
            assert response.status_code == 200
            data = response.json()["data"]
            assert data["fact"]["count"] == 0
            assert data["evidence"].startswith("agent_memory_file")
            assert captured == {
                "agent_id": AGENT_ID,
                "q": "熔断",
                "tags": ["风控", "交易"],
                "status": None,
                "limit": 20,
                "source": "topic",
                "path_prefix": None,
            }

            # 拿别人的 agent_id 搜 → 404（不泄露存在性），也不进用例
            captured.clear()
            other = await client.get(
                f"/api/v1/agents/{agent_uuid(8)}/memory/search", params={"q": "熔断"}
            )
            assert other.status_code == 404
            assert captured == {}
    finally:
        app.dependency_overrides.pop(require_agent, None)
