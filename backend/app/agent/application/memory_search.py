"""记忆检索用例（自主进化 Phase 3 · 片 C）。

只读：读该 agent 的 `agent_memory_file` 快照，把 `memory/**/*.md` 主题文件解析后
交给 `memory_search` 纯函数过滤。**不返回全文、不写审计**——检索是读操作，正文由
agent 自己按命中 `path` 去 Read 本地文件（`docs/agent-memory.md` §3：正文以本地为准）。

范围限定在「该 agent 自己的主题记忆」：
- 归属：`list_memory_files(agent_id)` 只查这一行 agent 的 row，不跨 agent；
- 路径：只取 `memory/` 前缀的 `.md`；`MEMORY.md`（索引）/ `AGENTS.md` / `SOUL.md`
  是工作区约定不是主题资料，不进命中；`*.server.md` 是冲突另存的副本，不参与检索
  （否则同一个结论会命中两次，agent 分不清哪份为准）。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.agent.domain.memory_files import (
    MEMORY_DIR_PREFIX,
    MEMORY_SERVER_SUFFIX,
    MemoryFile,
)
from app.agent.domain.memory_search import (
    MemoryDocument,
    MemoryHit,
    MemoryIndexEntry,
    build_memory_document,
    parse_memory_index,
    search_memory_documents,
)
from app.agent.domain.ports import AgentRepositoryPort

MEMORY_INDEX_PATH = "MEMORY.md"


def memory_hit_dict(hit: MemoryHit) -> dict:
    return {
        "path": hit.path,
        "slug": hit.slug,
        "title": hit.title,
        "description": hit.description,
        "tags": list(hit.tags),
        "status": hit.status,
        "updated": hit.updated,
        "related": list(hit.related),
        "snippet": hit.snippet,
        "score": hit.score,
    }


@dataclass(slots=True)
class SearchMemoryFiles:
    """检索该 agent 的 `memory/**/*.md`：关键词 + tags(AND) + status。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        agent_id: UUID,
        *,
        q: str,
        tags: Sequence[str] = (),
        status: str | None = None,
        limit: int = 20,
    ) -> dict:
        files = await self.repo.list_memory_files(agent_id)
        documents = memory_documents(files)
        hits = search_memory_documents(
            documents, q=q, tags=tags, status=status, limit=limit
        )
        return {
            "query": q.strip(),
            "tags": [tag.strip() for tag in tags if tag and tag.strip()],
            "status": status.strip().casefold() if status and status.strip() else "active",
            "items": [memory_hit_dict(hit) for hit in hits],
            "count": len(hits),
            "scanned": len(documents),
            "scope": f"{MEMORY_DIR_PREFIX}**/*.md（本 agent 自己的记忆）",
        }


def topic_memory_files(files: Sequence[MemoryFile]) -> list[MemoryFile]:
    """主题记忆文件：`memory/` 下的 `.md`，排除 `.server.md` 冲突副本。"""
    return [
        file
        for file in files
        if file.path.startswith(MEMORY_DIR_PREFIX)
        and file.path.endswith(".md")
        and not file.path.endswith(MEMORY_SERVER_SUFFIX)
    ]


def memory_index_of(files: Sequence[MemoryFile]) -> dict[str, MemoryIndexEntry]:
    """取 `MEMORY.md` 索引（slug → 标题/描述）；没有索引文件就是空表。"""
    for file in files:
        if file.path == MEMORY_INDEX_PATH:
            return parse_memory_index(file.content)
    return {}


def memory_documents(files: Sequence[MemoryFile]) -> list[MemoryDocument]:
    """把主题文件解析成 `MemoryDocument`（索引只用来兜底标题与描述）。"""
    index = memory_index_of(files)
    return [
        build_memory_document(file.path, file.content, index=index)
        for file in topic_memory_files(files)
    ]

