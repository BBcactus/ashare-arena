"""记忆图谱检索：按关键词/事件文本在图谱上找主题，并沿互引边扩展 1–2 跳。

复用 `memory_search` 的口径（同一份 `MemoryDocument` 解析、同一套 `query_terms`
归一化与同义扩展），不同的是返回「命中节点 + 邻域邻居」而不是只回扁平列表：

- 种子：标题 / slug / description / tags / 正文命中任一检索词的节点，按相关度排序；
- 扩展：沿 `[[slug]]` 与 frontmatter `related` 组成的有向边做无向 BFS，
  第 1 跳给种子分的 35%，第 2 跳再衰减；本身也是种子的节点保留自己的种子分；
- 状态：默认只看 `active`（`archived` / `outdated` / `superseded` 是旧结论，
  要回看旧账显式传 status）；
- 片段：正文命中点前后各 40 字，折叠空白后最多 160 字；不返回全文。

刻意不做向量检索 / 模型调用：查询是确定性的，同样的问题永远得到同样的命中。
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass

from app.agent.domain.memory_graph import MemoryGraph, build_memory_graph
from app.agent.domain.memory_query import query_terms
from app.agent.domain.memory_search import (
    MEMORY_STATUSES,
    MemoryDocument,
    _collapse,
    _snippet,
)
from app.shared.kernel.errors import InvalidArgument

MAX_QUERY_CHARS = 2000
MAX_LIMIT = 50
MAX_HOPS = 2
MAX_TERMS = 28
MAX_NEIGHBORS = 8
SNIPPET_TERMS = 4
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,24}")


@dataclass(frozen=True, slots=True)
class MemoryGraphSearchHit:
    """一条图谱检索命中（种子或邻域扩展）。"""

    slug: str
    path: str
    title: str
    description: str
    tags: tuple[str, ...]
    status: str
    updated: str | None
    score: float
    hop: int
    seed: bool
    matched_terms: tuple[str, ...]
    snippet: str
    degree: int
    neighbors: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "path": self.path,
            "title": self.title,
            "description": self.description,
            "tags": list(self.tags),
            "status": self.status,
            "updated": self.updated,
            "score": self.score,
            "hop": self.hop,
            "seed": self.seed,
            "matched_terms": list(self.matched_terms),
            "snippet": self.snippet,
            "degree": self.degree,
            "neighbors": list(self.neighbors),
        }


def _graph_terms(query: str) -> tuple[str, ...]:
    """为图谱检索生成有界候选词：query_terms + ASCII 词 + 中文 2–4 字窗口。"""
    terms: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        term = raw.strip()
        key = term.casefold()
        if len(term) < 2 or key in seen:
            return
        seen.add(key)
        terms.append(term)

    for term in query_terms(query):
        add(term)
    for token in _ASCII_TOKEN_RE.findall(query):
        add(token)
    for run in _CJK_RUN_RE.findall(query):
        if len(run) <= 4:
            add(run)
            # 没有空格的短语（如「大盘退潮」）也要拆出 2–3 字窗口，否则整词过严容易零命中。
            if len(run) >= 3:
                for size in (3, 2):
                    for start in range(len(run) - size + 1):
                        add(run[start : start + size])
            continue
        # 长句没有空格：取 4 字窗口优先（更具体），再取 3 字/2 字窗口。
        for size in (4, 3, 2):
            for start in range(len(run) - size + 1):
                add(run[start : start + size])
                if len(terms) >= MAX_TERMS:
                    return tuple(terms)
        if len(terms) >= MAX_TERMS:
            return tuple(terms)
    return tuple(terms)


def _parse_status(status: str | None) -> str | None:
    if status is None:
        return None
    wanted = status.strip().casefold()
    if not wanted or wanted == "all":
        return None
    if wanted not in MEMORY_STATUSES:
        raise InvalidArgument(
            f"status 只能是 {'/'.join(sorted(MEMORY_STATUSES))}/all",
            code="memory.graph_search.bad_status",
        )
    return wanted


def _score_node(
    doc: MemoryDocument,
    node_slug: str,
    node_title: str,
    node_degree: int,
    query_folded: str,
    terms: Sequence[str],
) -> tuple[float, list[str]]:
    title = node_title.casefold()
    slug = node_slug.casefold()
    description = doc.description.casefold()
    tags = [tag.casefold() for tag in doc.tags]
    body = doc.body.casefold()
    query = query_folded
    score = 0.0
    matched: list[str] = []
    for term in terms:
        low = term.casefold()
        hit = False
        if low in title:
            score += 6.0 + min(len(term), 4)
            hit = True
        if low in slug:
            score += 4.0
            hit = True
        if low in description:
            score += 4.0 + min(len(term), 4) * 0.5
            hit = True
        if any(low in tag for tag in tags):
            score += 3.0 + min(len(term), 4) * 0.5
            hit = True
        count = body.count(low) if low else 0
        if count:
            score += min(count, 4) * (1.0 + min(len(term), 5) * 0.25)
            hit = True
        if hit and len(matched) < SNIPPET_TERMS:
            matched.append(term)
    # 查询里直接点名了主题标题/slug（长句没分词也能命中：「... 兰石重装 ...」）。
    if len(node_title) >= 2 and node_title.casefold() in query and node_title not in matched:
        score += 12.0
        if len(matched) < SNIPPET_TERMS:
            matched.append(node_title)
    if len(node_slug) >= 3 and node_slug.casefold() in query and node_slug not in matched:
        score += 8.0
    # degree 只作为同分排序的稳定加分，避免把「被引多」误当成「相关」。
    if score > 0:
        score += min(node_degree, 12) * 0.05
    return round(score, 2), matched


def _snippet_for(doc: MemoryDocument, terms: Sequence[str], query: str) -> str:
    folded = doc.body.casefold()
    for term in terms:
        low = term.casefold()
        if low and low in folded:
            pattern = re.compile(re.escape(low), re.IGNORECASE)
            snippet = _snippet(doc, pattern)
            if snippet:
                return snippet
    if doc.description:
        return _collapse(doc.description)[:160]
    for line in doc.body.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            return _collapse(line)[:160]
    return ""


def search_memory_graph(
    documents: Sequence[MemoryDocument],
    *,
    query: str,
    max_hops: int = 1,
    limit: int = 8,
    status: str | None = "active",
) -> dict:
    """在当前状态的主题记忆图谱上检索，返回命中的节点与 0–max_hops 跳邻域。"""
    raw = (query or "").strip()
    if not raw:
        raise InvalidArgument("query 不能为空", code="memory.graph_search.empty_query")
    if len(raw) > MAX_QUERY_CHARS:
        raise InvalidArgument(
            f"query 最长 {MAX_QUERY_CHARS} 字", code="memory.graph_search.query_too_long"
        )
    if not 0 <= max_hops <= MAX_HOPS:
        raise InvalidArgument(f"max_hops 必须在 0–{MAX_HOPS}", code="memory.graph_search.bad_hops")
    if not 1 <= limit <= MAX_LIMIT:
        raise InvalidArgument(
            f"limit 必须在 1–{MAX_LIMIT}", code="memory.graph_search.bad_limit"
        )
    wanted_status = _parse_status(status)
    graph: MemoryGraph = build_memory_graph(documents, status=wanted_status)
    doc_by_path = {doc.path: doc for doc in documents}
    nodes = {node.slug: node for node in graph.nodes}
    if not nodes:
        return {
            "query": raw,
            "terms": [],
            "status": wanted_status,
            "count": 0,
            "scanned": len(documents),
            "graph_nodes": 0,
            "graph_edges": 0,
            "hits": [],
        }
    terms = _graph_terms(raw)
    query_folded = raw.casefold()
    adjacency: dict[str, set[str]] = {slug: set() for slug in nodes}
    for edge in graph.edges:
        if edge.source in nodes and edge.target in nodes and edge.source != edge.target:
            adjacency[edge.source].add(edge.target)
            adjacency[edge.target].add(edge.source)

    seed_scores: dict[str, float] = {}
    seed_terms: dict[str, list[str]] = {}
    for slug, node in nodes.items():
        doc = doc_by_path.get(node.path)
        if doc is None:
            continue
        score, matched = _score_node(doc, node.slug, node.title, node.degree, query_folded, terms)
        if score > 0:
            seed_scores[slug] = score
            seed_terms[slug] = matched

    if not seed_scores:
        return {
            "query": raw,
            "terms": list(terms),
            "status": wanted_status,
            "count": 0,
            "scanned": len(documents),
            "graph_nodes": len(graph.nodes),
            "graph_edges": len(graph.edges),
            "hits": [],
        }

    best: dict[str, tuple[float, int, bool, list[str]]] = {
        slug: (score, 0, True, seed_terms.get(slug, []))
        for slug, score in seed_scores.items()
    }
    # 按种子分从高到低做有界 BFS：邻居分 = 种子分 × 0.35 / 跳数。
    queue: deque[tuple[str, float, int]] = deque(
        (slug, score, 0)
        for slug, score in sorted(seed_scores.items(), key=lambda kv: (-kv[1], kv[0]))
    )
    while queue:
        slug, origin_score, hop = queue.popleft()
        if hop >= max_hops:
            continue
        for neighbor in sorted(adjacency.get(slug, ())):
            next_hop = hop + 1
            inherited = round(origin_score * (0.35 / next_hop), 2)
            if inherited <= 0:
                continue
            current = best.get(neighbor)
            if current is None or (not current[2] and inherited > current[0]):
                best[neighbor] = (inherited, next_hop, False, [])
            if next_hop < max_hops:
                queue.append((neighbor, origin_score, next_hop))

    ordered = sorted(
        best.items(),
        key=lambda item: (
            -item[1][0],
            item[1][1],
            -nodes[item[0]].degree,
            nodes[item[0]].path,
        ),
    )[:limit]
    hits: list[MemoryGraphSearchHit] = []
    for slug, (score, hop, is_seed, matched) in ordered:
        node = nodes[slug]
        doc = doc_by_path.get(node.path)
        if doc is None:
            continue
        neighbors = tuple(
            sorted(
                adjacency.get(slug, ()),
                key=lambda n: (-nodes[n].degree, n),
            )[:MAX_NEIGHBORS]
        )
        hits.append(
            MemoryGraphSearchHit(
                slug=slug,
                path=node.path,
                title=node.title,
                description=node.description,
                tags=node.tags,
                status=node.status,
                updated=node.updated,
                score=score,
                hop=hop,
                seed=is_seed,
                matched_terms=tuple(matched[:SNIPPET_TERMS]),
                snippet=_snippet_for(doc, matched or terms, raw),
                degree=node.degree,
                neighbors=neighbors,
            )
        )
    return {
        "query": raw,
        "terms": list(terms),
        "status": wanted_status,
        "count": len(hits),
        "scanned": len(documents),
        "graph_nodes": len(graph.nodes),
        "graph_edges": len(graph.edges),
        "hits": [hit.to_dict() for hit in hits],
    }
