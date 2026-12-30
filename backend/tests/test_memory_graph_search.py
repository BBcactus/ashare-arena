from __future__ import annotations

import pytest

from app.agent.application.memory_graph_search import (
    MEMORY_GRAPH_TITLE,
    render_memory_graph_prompt,
)
from app.agent.domain.memory_graph_search import search_memory_graph
from app.agent.domain.memory_search import MemoryDocument
from app.shared.kernel.errors import InvalidArgument


def _doc(path: str, *, title: str, description: str, tags: tuple[str, ...], body: str, status: str = "active") -> MemoryDocument:
    return MemoryDocument(
        path=path,
        title=title,
        description=description,
        tags=tags,
        status=status,
        updated="2026-12-29",
        related=(),
        body=body,
    )


DOCS = [
    _doc(
        "memory/alpha.md",
        title="兰石重装复盘",
        description="核聚变龙头，涨停后分歧",
        tags=("交易", "复盘"),
        body="今天兰石重装又涨停，[[beta]] 的峨眉山风险要注意。",
    ),
    _doc(
        "memory/beta.md",
        title="峨眉山记录",
        description="六连板高位股风险记录",
        tags=("风控",),
        body="六连板后只看承接，不追高。",
    ),
    _doc(
        "memory/gamma.md",
        title="旧的风控提醒",
        description="止损口径（已过期）",
        tags=("风控",),
        body="止损线 5%。",
        status="archived",
    ),
]


def test_search_hits_seed_and_expands_one_hop_neighbors():
    result = search_memory_graph(DOCS, query="兰石重装 又涨停了", max_hops=1, limit=10)
    assert result["count"] >= 2
    by_slug = {hit["slug"]: hit for hit in result["hits"]}
    assert "alpha" in by_slug and by_slug["alpha"]["seed"] is True
    assert by_slug["alpha"]["hop"] == 0
    assert "beta" in by_slug and by_slug["beta"]["seed"] is False
    assert by_slug["beta"]["hop"] == 1
    assert by_slug["alpha"]["score"] > by_slug["beta"]["score"]
    assert "beta" in by_slug["alpha"]["neighbors"]
    assert "涨停" in by_slug["alpha"]["snippet"]
    assert "gamma" not in by_slug


def test_search_status_all_and_max_hops_zero():
    only_seed = search_memory_graph(DOCS, query="兰石重装", max_hops=0, limit=10)
    assert [hit["slug"] for hit in only_seed["hits"]] == ["alpha"]
    archived = search_memory_graph(DOCS, query="止损", status="all", max_hops=0)
    assert "gamma" in [hit["slug"] for hit in archived["hits"]]
    active_only = search_memory_graph(DOCS, query="止损", max_hops=0)
    assert "gamma" not in [hit["slug"] for hit in active_only["hits"]]


def test_search_no_query_or_bad_params_raise():
    with pytest.raises(InvalidArgument):
        search_memory_graph(DOCS, query="   ")
    with pytest.raises(InvalidArgument):
        search_memory_graph(DOCS, query="兰石", max_hops=3)
    with pytest.raises(InvalidArgument):
        search_memory_graph(DOCS, query="兰石", limit=0)
    with pytest.raises(InvalidArgument):
        search_memory_graph(DOCS, query="兰石", status="weird")


def test_prompt_render_and_empty():
    assert render_memory_graph_prompt({"hits": []}) == ""
    result = search_memory_graph(DOCS, query="兰石重装 又涨停了", max_hops=1)
    text = render_memory_graph_prompt(result)
    assert text.startswith(MEMORY_GRAPH_TITLE)
    assert "兰石重装复盘" in text
    assert "`alpha`" in text
    assert "memory/alpha.md" in text
    assert "互引" in text
    assert len(text) <= 1400


def test_search_without_spaces_splits_cjk_windows():
    # 没有空格的中文短语也要拆出 2–3 字窗口，避免整词过严导致零命中。
    result = search_memory_graph(DOCS, query="兰石重装涨停", max_hops=0, limit=5)
    assert result["count"] >= 1
    assert any("兰石" in term or "涨停" in term for term in result["terms"])
