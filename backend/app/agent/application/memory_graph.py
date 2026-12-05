"""记忆图谱用例（记忆页「图谱 / 标签墙」tab）。

只读：读该 agent 的 `agent_memory_file` 快照，把 `memory/**/*.md` 解析成
`MemoryDocument` 后交给 `memory_graph` 纯函数构图。**不返回全文**——节点只带
标题 / 描述 / tags / status / updated 与互引关系，正文点开详情时按 `path` 另取。

范围与 `SearchMemoryFiles` 完全一致（同一份 `memory_documents` 解析）：`MEMORY.md`
索引只兜底标题与描述，`*.server.md` 冲突副本不参与，不跨 agent。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.agent.application.memory_search import MEMORY_INDEX_PATH, memory_documents
from app.agent.domain.memory_files import MEMORY_DIR_PREFIX
from app.agent.domain.memory_graph import (
    MEMORY_STATUS_ORDER,
    MemoryGraph,
    MemoryGraphNode,
    build_memory_graph,
)
from app.agent.domain.ports import AgentRepositoryPort

MEMORY_SCOPE = f"{MEMORY_DIR_PREFIX}**/*.md（本 agent 自己的记忆）"


def memory_graph_node_dict(node: MemoryGraphNode) -> dict:
    return {
        "slug": node.slug,
        "path": node.path,
        "title": node.title,
        "description": node.description,
        "tags": list(node.tags),
        "status": node.status,
        "updated": node.updated,
        "related": list(node.related),
        "links": list(node.links),
        "backlinks": list(node.backlinks),
        "degree": node.degree,
    }


def memory_graph_dict(graph: MemoryGraph, *, status: str | None, scanned: int) -> dict:
    """`status` 原样回显（`None` = 未过滤），前端据此判断当前筛选。"""
    return {
        "status": status,
        "scanned": scanned,
        "count": len(graph.nodes),
        "statuses": list(graph.statuses or MEMORY_STATUS_ORDER),
        "nodes": [memory_graph_node_dict(node) for node in graph.nodes],
        "edges": [{"source": edge.source, "target": edge.target} for edge in graph.edges],
        "tags": [{"tag": item.tag, "slugs": list(item.slugs)} for item in graph.tags],
        "scope": MEMORY_SCOPE,
        "index_path": MEMORY_INDEX_PATH,
    }


@dataclass(slots=True)
class GetMemoryGraph:
    """该 agent 的记忆图谱：节点 + 互引边 + 标签聚合，可按 status 过滤。"""

    repo: AgentRepositoryPort

    async def execute(self, agent_id: UUID, *, status: str | None = None) -> dict:
        files = await self.repo.list_memory_files(agent_id)
        documents = memory_documents(files)
        graph = build_memory_graph(documents, status=status)
        return memory_graph_dict(graph, status=status, scanned=len(documents))
