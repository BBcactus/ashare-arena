"""记忆图谱（记忆页多 tab · 图谱视图，`docs/agent-memory.md` §记忆结构）。

纯函数、确定性：把已解析的主题记忆（`MemoryDocument`）组成「节点 + 互引边 + 标签」，
给前端画图用。口径与 `memory_search` 一致，不另造解析：

- 节点：一份 `memory/<topic>.md` 就是一个节点，`slug` 是节点 id（文件名去扩展名）；
- 边：正文里的 `[[slug]]` / `[[slug|别名]]` **加** frontmatter 的 `related: [[slug]]`，
  方向都是「引用方 → 被引用方」；目标不存在（悬空引用）不建边，避免画出一堆孤点；
- 反向链接：入边来源，回答「哪些主题引用了它」；
- 标签聚合：tag（大小写不敏感）→ 命中主题列表，按 tag 排序，保证同一份数据每次顺序一致。

刻意**不做**自动聚类 / 向量相似度：边只来自 agent 自己写的互引，图上一条线就是它
明确认下的因果关系，复盘时能顺着线找回原始判断。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.agent.domain.memory_files import is_archive_path
from app.agent.domain.memory_search import (
    MEMORY_STATUS_DEFAULT,
    MEMORY_STATUSES,
    MemoryDocument,
)
from app.shared.kernel.errors import InvalidArgument

#: 状态固定顺序：前端图例 / 过滤下拉按这个顺序排，不依赖 frozenset 的迭代顺序。
MEMORY_STATUS_ORDER: tuple[str, ...] = ("active", "archived", "outdated", "superseded")

_LINK_RE = re.compile(r"\[\[([^\[\]|]+?)(?:\|([^\[\]]+))?\]\]")


@dataclass(frozen=True, slots=True)
class MemoryGraphNode:
    """一个记忆主题。`links` 是出边目标（已归一、已去重），`backlinks` 是入边来源。"""

    slug: str
    path: str
    title: str
    description: str
    tags: tuple[str, ...]
    status: str
    updated: str | None
    related: tuple[str, ...]
    links: tuple[str, ...]
    backlinks: tuple[str, ...]
    degree: int


@dataclass(frozen=True, slots=True)
class MemoryGraphEdge:
    """有向互引：`source` 的正文或 frontmatter 引用了 `target`。"""

    source: str
    target: str


@dataclass(frozen=True, slots=True)
class MemoryGraphTag:
    """标签聚合：`tag` 下命中的主题 `slug` 列表（保持文档顺序）。"""

    tag: str
    slugs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MemoryGraph:
    nodes: tuple[MemoryGraphNode, ...]
    edges: tuple[MemoryGraphEdge, ...]
    tags: tuple[MemoryGraphTag, ...]
    statuses: tuple[str, ...]


def normalize_link_target(raw: str) -> str:
    """`[[memory/risk-rules.md#止损]]` → `risk-rules`：去掉锚点、目录与扩展名。"""
    target = (raw or "").strip()
    if "#" in target:
        target = target.split("#", 1)[0]
    target = target.strip().strip("/")
    target = target.removesuffix(".md")
    if "/" in target:
        target = target.rsplit("/", 1)[-1]
    return target.strip()


def extract_memory_links(body: str) -> tuple[str, ...]:
    """正文里的 `[[slug]]` / `[[slug|别名]]`，归一后去重保序（自引用留给构图阶段丢）。"""
    links: list[str] = []
    seen: set[str] = set()
    for match in _LINK_RE.finditer(body or ""):
        slug = normalize_link_target(match.group(1))
        if not slug or slug in seen:
            continue
        seen.add(slug)
        links.append(slug)
    return tuple(links)


def _is_preferred(candidate: MemoryDocument, current: MemoryDocument) -> bool:
    """同 slug 时谁代表这个主题：先比 updated（新的优先），再比 path 字典序。

    归档副本在构图前已被 `build_memory_graph` 过滤，这里不用再比「正本优先」。
    """
    candidate_updated = candidate.updated or ""
    current_updated = current.updated or ""
    if candidate_updated != current_updated:
        return candidate_updated > current_updated
    return candidate.path < current.path


def _dedupe_by_slug(documents: Sequence[MemoryDocument]) -> list[MemoryDocument]:
    """同名主题只留一份（保持原顺序）。

    `slug` 是文件名去扩展名，`memory/x.md` 与更深的 `memory/notes/x.md` 会撞成同一个
    slug；图谱拿 slug 当节点 id，重复节点会让前端图的节点数组比数据条数少一条，
    ECharts 布局时对 `undefined` 写 `dataIndex` 直接抛 TypeError，整页白屏。
    """
    kept: dict[str, MemoryDocument] = {}
    for doc in documents:
        current = kept.get(doc.slug)
        if current is None or _is_preferred(doc, current):
            kept[doc.slug] = doc
    seen: set[str] = set()
    ordered: list[MemoryDocument] = []
    for doc in documents:
        if kept.get(doc.slug) is not doc or doc.slug in seen:
            continue
        seen.add(doc.slug)
        ordered.append(doc)
    return ordered


def build_memory_graph(
    documents: Sequence[MemoryDocument], *, status: str | None = None
) -> MemoryGraph:
    """把主题记忆组成图谱；`status` 过滤只影响节点集合，两端都在集合内的边才保留。

    归档备份命名空间（`memory/archive/**`）不进图谱：它是平台模板被改过时的留档副本，
    不是现行结论；`status: archived` 的主题（正本仍在 `memory/` 下）照常参与。
    """
    wanted = _parse_graph_status(status)
    selected = [
        doc
        for doc in documents
        if (wanted is None or doc.status == wanted) and not is_archive_path(doc.path)
    ]
    # 同名主题只留一份：`memory/x.md` 与更深层的 `x.md` 是同一个 slug。
    selected = _dedupe_by_slug(selected)
    by_slug = {doc.slug: doc for doc in selected}
    outgoing: dict[str, tuple[str, ...]] = {}
    edges: list[MemoryGraphEdge] = []
    backlinks: dict[str, list[str]] = {slug: [] for slug in by_slug}
    for doc in selected:
        targets: list[str] = []
        seen: set[str] = set()
        for raw_target in (*extract_memory_links(doc.body), *doc.related):
            target = normalize_link_target(raw_target)
            if not target or target == doc.slug or target not in by_slug:
                continue
            if target in seen:
                continue
            seen.add(target)
            targets.append(target)
        outgoing[doc.slug] = tuple(targets)
        for target in targets:
            edges.append(MemoryGraphEdge(source=doc.slug, target=target))
            backlinks[target].append(doc.slug)

    tag_labels: dict[str, str] = {}
    tag_slugs: dict[str, list[str]] = {}
    for doc in selected:
        seen_tags: set[str] = set()
        for raw_tag in doc.tags:
            tag = raw_tag.strip()
            if not tag:
                continue
            key = tag.casefold()
            if key in seen_tags:
                continue
            seen_tags.add(key)
            tag_labels.setdefault(key, tag)
            tag_slugs.setdefault(key, []).append(doc.slug)

    nodes = tuple(
        MemoryGraphNode(
            slug=doc.slug,
            path=doc.path,
            title=doc.title,
            description=doc.description,
            tags=doc.tags,
            status=doc.status,
            updated=doc.updated,
            related=doc.related,
            links=outgoing[doc.slug],
            backlinks=tuple(backlinks[doc.slug]),
            degree=len(outgoing[doc.slug]) + len(backlinks[doc.slug]),
        )
        for doc in selected
    )
    return MemoryGraph(
        nodes=nodes,
        edges=tuple(edges),
        tags=tuple(
            MemoryGraphTag(tag=tag_labels[key], slugs=tuple(slugs))
            for key, slugs in sorted(tag_slugs.items())
        ),
        statuses=MEMORY_STATUS_ORDER,
    )


def _parse_graph_status(status: str | None) -> str | None:
    """缺省不过滤；传错直接报错，别把 `archived` 静默当成全部或 active。"""
    if status is None or not status.strip():
        return None
    wanted = status.strip().casefold()
    if wanted not in MEMORY_STATUSES:
        raise InvalidArgument(
            f"status 只能是 {'/'.join(MEMORY_STATUS_ORDER)}",
            code="memory.graph.bad_status",
        )
    return wanted


__all__ = [
    "MEMORY_STATUS_DEFAULT",
    "MEMORY_STATUS_ORDER",
    "MemoryGraph",
    "MemoryGraphEdge",
    "MemoryGraphNode",
    "MemoryGraphTag",
    "build_memory_graph",
    "extract_memory_links",
    "normalize_link_target",
]
