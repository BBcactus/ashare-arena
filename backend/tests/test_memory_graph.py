"""记忆图谱 `memory_graph`（记忆页多 tab · 图谱 / 标签墙 / 反向链接）。

覆盖：`[[link]]` 归一（别名 / 锚点 / 目录 / 扩展名）与去重、悬空引用与自引用不建边、
frontmatter `related` 合入边、反向链接与度数、标签聚合（大小写不敏感、排序稳定）、
status 过滤（非法值报错而不是静默）、范围限定（只数 `memory/**/*.md`）、
以及 REST 链路（admin / owner 两侧都只读、归属先校验）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.agent.application.memory_graph import GetMemoryGraph
from app.agent.domain.memory_files import MemoryFile, byte_size, sha256_of
from app.agent.domain.memory_graph import (
    MEMORY_STATUS_ORDER,
    build_memory_graph,
    extract_memory_links,
    normalize_link_target,
)
from app.agent.domain.memory_search import build_memory_document
from app.shared.kernel.errors import InvalidArgument, NotFound
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(9)


def _doc(
    path: str,
    *,
    body: str = "",
    tags: str = "",
    status: str = "active",
    related: str = "",
):
    """构造一份主题记忆：frontmatter 只写测到的字段，其余留空走缺省。"""
    frontmatter = "\n".join(
        line
        for line in (
            "---",
            f"tags: {tags}" if tags else "",
            f"status: {status}" if status else "",
            f"related: {related}" if related else "",
            "---",
        )
        if line
    )
    return build_memory_document(path, f"{frontmatter}\n# {path}\n\n{body}\n")


# ---------------------------------------------------------------- 链接归一


def test_normalize_link_target_strips_anchor_dir_and_extension() -> None:
    assert normalize_link_target("risk-rules") == "risk-rules"
    assert normalize_link_target(" memory/risk-rules.md ") == "risk-rules"
    assert normalize_link_target("memory/risk-rules.md#止损") == "risk-rules"
    assert normalize_link_target("   ") == ""


def test_extract_memory_links_handles_alias_and_dedupes_in_order() -> None:
    body = (
        "先引用 [[risk-rules]]，再引用 [[position|仓位管理]]；\n"
        "别名再引一次 [[position]]，带锚点 [[memory/old.md#旧结论]]。\n"
        "空链 [[ ]] 不算。"
    )
    assert extract_memory_links(body) == ("risk-rules", "position", "old")


# ---------------------------------------------------------------- 构图


def _graph(*docs, status: str | None = None):
    return build_memory_graph(list(docs), status=status)


def test_edges_come_from_body_links_and_frontmatter_related() -> None:
    graph = _graph(
        _doc("memory/risk-rules.md", body="见 [[position]]", related="[[old]]"),
        _doc("memory/position.md", body="分批建仓"),
        _doc("memory/old.md", status="outdated"),
    )
    assert [(edge.source, edge.target) for edge in graph.edges] == [
        ("risk-rules", "position"),
        ("risk-rules", "old"),
    ]
    by_slug = {node.slug: node for node in graph.nodes}
    assert by_slug["risk-rules"].links == ("position", "old")
    assert by_slug["risk-rules"].degree == 2
    # related 保留 frontmatter 原文，给详情面板展示「声明了哪些关联」
    assert by_slug["risk-rules"].related == ("old",)


def test_dangling_and_self_links_do_not_create_edges() -> None:
    graph = _graph(
        _doc("memory/a.md", body="引用了不存在的 [[ghost]]，也引用了自己 [[a]]"),
    )
    assert graph.edges == ()
    assert graph.nodes[0].links == ()
    assert graph.nodes[0].degree == 0


def test_backlinks_answer_who_referenced_me() -> None:
    graph = _graph(
        _doc("memory/a.md", body="[[c]]"),
        _doc("memory/b.md", body="[[c|别名]]"),
        _doc("memory/c.md"),
    )
    by_slug = {node.slug: node for node in graph.nodes}
    assert by_slug["c"].backlinks == ("a", "b")
    assert by_slug["c"].degree == 2
    assert by_slug["a"].backlinks == ()


def test_duplicate_links_collapse_into_one_edge() -> None:
    graph = _graph(
        _doc("memory/a.md", body="[[b]] 和 [[b|再引一次]]", related="[[b]]"),
        _doc("memory/b.md"),
    )
    assert len(graph.edges) == 1
    assert graph.nodes[0].links == ("b",)
    assert graph.nodes[0].degree == 1


def test_status_filter_keeps_only_selected_nodes_and_their_edges() -> None:
    docs = (
        _doc("memory/a.md", body="[[b]] [[c]]"),
        _doc("memory/b.md", body="[[c]]"),
        _doc("memory/c.md", status="archived"),
    )
    active = _graph(*docs, status="active")
    assert [node.slug for node in active.nodes] == ["a", "b"]
    # c 被过滤掉，指向它的边也一并消失（不画悬空边）
    assert [(edge.source, edge.target) for edge in active.edges] == [("a", "b")]

    everything = _graph(*docs)
    assert {node.slug for node in everything.nodes} == {"a", "b", "c"}
    assert len(everything.edges) == 3
    assert everything.statuses == MEMORY_STATUS_ORDER


def test_invalid_status_raises_instead_of_returning_empty() -> None:
    with pytest.raises(InvalidArgument):
        _graph(_doc("memory/a.md"), status="draft")


def test_tags_aggregate_case_insensitively_and_sorted() -> None:
    graph = _graph(
        _doc("memory/a.md", tags="[交易, 风控]"),
        _doc("memory/b.md", tags="[交易, Macro]"),
        _doc("memory/c.md"),  # 没打标签的不进标签墙
    )
    assert [(tag.tag, tag.slugs) for tag in graph.tags] == [
        ("Macro", ("b",)),
        ("交易", ("a", "b")),
        ("风控", ("a",)),
    ]


def test_empty_documents_produce_empty_graph_not_error() -> None:
    graph = build_memory_graph([])
    assert graph.nodes == ()
    assert graph.edges == ()
    assert graph.tags == ()
    assert graph.statuses == MEMORY_STATUS_ORDER


# ---------------------------------------------------------------- 用例范围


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
    """只实现读方法：用例若偷偷写会 AttributeError。"""

    def __init__(self, files: dict[str, MemoryFile]) -> None:
        self.files = dict(files)

    async def list_memory_files(self, agent_id: int) -> list[MemoryFile]:
        assert agent_id == AGENT_ID  # 归属来自凭据，不接受跨 agent 查询
        return [self.files[path] for path in sorted(self.files)]


async def test_scope_only_counts_topic_files() -> None:
    repo = FakeRepo(
        {
            "MEMORY.md": _file("MEMORY.md", "- [[risk-rules|风控口径]] 2026-12-01 — 风控口径\n"),
            "AGENTS.md": _file("AGENTS.md", "# 协作约定\n[[risk-rules]]\n"),
            "SOUL.md": _file("SOUL.md", "# 长期职责\n[[risk-rules]]\n"),
            "memory/risk-rules.md": _file(
                "memory/risk-rules.md",
                "---\ntags: [风控]\nstatus: active\n---\n# 风控口径\n见 [[position]]\n",
            ),
            "memory/risk-rules.server.md": _file(
                "memory/risk-rules.server.md", "---\ntags: [风控]\n---\n# 冲突副本\n"
            ),
            "memory/position.md": _file(
                "memory/position.md", "---\ntags: [交易]\n---\n# 仓位管理\n"
            ),
        }
    )
    fact = await GetMemoryGraph(repo).execute(AGENT_ID)
    assert fact["scanned"] == 2  # 索引 / 工作区文件 / 冲突副本都不是节点
    assert fact["count"] == 2
    assert [node["slug"] for node in fact["nodes"]] == ["position", "risk-rules"]
    assert fact["edges"] == [{"source": "risk-rules", "target": "position"}]
    assert fact["status"] is None  # 未传即全部状态，别回显成 active
    assert fact["statuses"] == list(MEMORY_STATUS_ORDER)
    assert fact["scope"].startswith("memory/")
    assert fact["index_path"] == "MEMORY.md"


async def test_session_digests_are_not_in_default_graph() -> None:
    """摘要只做显式检索，默认图谱不把 `memory/session/` 当主题记忆节点。"""
    repo = FakeRepo(
        {
            "memory/topic.md": _file(
                "memory/topic.md", "---\ntags: [主题]\n---\n# 主题记忆\n"
            ),
            "memory/session/main-0001-0009.md": _file(
                "memory/session/main-0001-0009.md",
                "---\ntags: [会话摘要]\nstatus: active\n---\n# 会话摘要\n",
            ),
        }
    )
    fact = await GetMemoryGraph(repo).execute(AGENT_ID)
    assert fact["scanned"] == 1
    assert [node["slug"] for node in fact["nodes"]] == ["topic"]
    assert [tag["tag"] for tag in fact["tags"]] == ["主题"]


async def test_empty_memory_returns_empty_graph() -> None:
    fact = await GetMemoryGraph(FakeRepo({})).execute(AGENT_ID)
    assert fact["nodes"] == []
    assert fact["edges"] == []
    assert fact["tags"] == []
    assert fact["scanned"] == 0


async def test_graph_is_read_only() -> None:
    repo = FakeRepo({"memory/a.md": _file("memory/a.md", "---\ntags: [x]\n---\n# a\n")})
    before = {path: file.content for path, file in repo.files.items()}
    await GetMemoryGraph(repo).execute(AGENT_ID, status="active")
    assert {path: file.content for path, file in repo.files.items()} == before
    assert not hasattr(repo, "commit")


# ---------------------------------------------------------------- REST 链路


async def test_owner_route_checks_ownership_then_returns_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真实 FastAPI 路由：先校验 agent 归属，再走图谱用例。"""
    from contextlib import asynccontextmanager

    import httpx

    from app.identity.api import user_routes
    from app.identity.api.deps import require_user
    from app.main import app

    calls: dict = {}

    class FakeGetMyAgent:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, user_id, agent_id, *, include_deleted=True):
            calls.update(user_id=user_id, agent_id=agent_id)
            return SimpleNamespace(id=agent_id)

    class FakeGraph:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, agent_id, *, status=None):
            calls["status"] = status
            return {"nodes": [], "edges": [], "tags": [], "count": 0, "scanned": 0}

    @asynccontextmanager
    async def session_scope():
        yield object()

    monkeypatch.setattr(user_routes, "session_scope", session_scope)
    monkeypatch.setattr(user_routes, "SqlIdentityRepository", lambda session: object())
    monkeypatch.setattr(user_routes, "SqlAgentRepository", lambda session: object())
    monkeypatch.setattr(user_routes, "GetMyAgent", FakeGetMyAgent)
    monkeypatch.setattr(user_routes, "GetMemoryGraph", FakeGraph)
    app.dependency_overrides[require_user] = lambda: SimpleNamespace(user=SimpleNamespace(id=42))
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get(
                f"/api/v1/my/agents/{AGENT_ID}/memory/graph",
                params={"status": "archived"},
            )
            assert response.status_code == 200
            assert response.json()["data"]["count"] == 0
            assert calls == {
                "user_id": 42,
                "agent_id": AGENT_ID,
                "status": "archived",
            }

            # status 只接受三档；传别的直接 422，不进用例
            calls.pop("status", None)
            bad = await client.get(
                f"/api/v1/my/agents/{AGENT_ID}/memory/graph",
                params={"status": "draft"},
            )
            assert bad.status_code == 422
            assert "status" not in calls
    finally:
        app.dependency_overrides.pop(require_user, None)


async def test_admin_route_404s_for_unknown_agent_and_returns_graph(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """admin 路由：agent 不存在 → 404（不泄露其它信息）；存在 → 原样回 api_ok。"""
    from app.agent.api import admin_agent_routes

    class FakeSession:
        def __init__(self, agent: object | None) -> None:
            self.agent = agent

        async def get(self, model, key):
            return self.agent

    class FakeGraph:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, agent_id, *, status=None):
            return {"nodes": [], "edges": [], "tags": [], "status": status}

    monkeypatch.setattr(admin_agent_routes, "SqlAgentRepository", lambda session: object())
    monkeypatch.setattr(admin_agent_routes, "GetMemoryGraph", FakeGraph)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def missing_scope():
        yield FakeSession(None)

    monkeypatch.setattr(admin_agent_routes, "session_scope", missing_scope)
    with pytest.raises(NotFound):
        await admin_agent_routes.admin_agent_memory_graph(
            admin=object(), agent_id=AGENT_ID, status=None
        )

    @asynccontextmanager
    async def found_scope():
        yield FakeSession(object())

    monkeypatch.setattr(admin_agent_routes, "session_scope", found_scope)
    payload = await admin_agent_routes.admin_agent_memory_graph(
        admin=object(), agent_id=AGENT_ID, status="active"
    )
    assert payload["data"] == {
        "nodes": [],
        "edges": [],
        "tags": [],
        "status": "active",
    }


# ---------------------------------------------------------------- 同名主题去重


def test_same_slug_from_archive_copy_collapses_into_one_node() -> None:
    """`memory/x.md` 与 `memory/archive/x.md` 同 slug：只出一个节点，边仍认这个名字。"""
    graph = _graph(
        _doc("memory/risk-rules.md", body="见 [[position]]"),
        _doc("memory/archive/risk-rules.md", body="旧版本"),
        _doc("memory/position.md"),
    )
    assert [node.slug for node in graph.nodes] == ["risk-rules", "position"]
    # 保留的是正本（非 archive 路径）
    assert graph.nodes[0].path == "memory/risk-rules.md"
    assert [(edge.source, edge.target) for edge in graph.edges] == [
        ("risk-rules", "position")
    ]


def test_archive_namespace_nodes_are_excluded() -> None:
    """归档备份命名空间（`memory/archive/**`）不进图谱：它是留档副本，不是现行结论。"""
    live = build_memory_document(
        "memory/risk-rules.md", "---\nupdated: 2026-12-09\n---\n# 现行\n"
    )
    archived = build_memory_document(
        "memory/archive/AGENTS.md.bak-20261201.md",
        "---\nupdated: 2026-12-01\n---\n# 旧模板副本\n",
    )
    graph = _graph(live, archived)
    assert [node.path for node in graph.nodes] == ["memory/risk-rules.md"]


def test_same_slug_prefers_updated_when_paths_differ() -> None:
    """同名主题（不同目录）比 updated；updated 相同再按 path 字典序，保证确定性。"""
    older = build_memory_document(
        "memory/notes/risk-rules.md", "---\nupdated: 2026-12-01\n---\n# 旧版本\n"
    )
    newer = build_memory_document(
        "memory/deep/risk-rules.md", "---\nupdated: 2026-12-09\n---\n# 新版本\n"
    )
    graph = _graph(older, newer)
    assert [node.path for node in graph.nodes] == ["memory/deep/risk-rules.md"]
