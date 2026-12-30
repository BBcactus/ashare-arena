"""记忆检索用例（自主进化 Phase 3 · 片 C）。

只读：读该 agent 的 `agent_memory_file` 快照，把 `memory/**/*.md` 主题文件解析后
交给 `memory_search` 纯函数过滤。**不返回全文、不写审计**——检索是读操作，正文由
agent 自己按命中 `path` 去 Read 本地文件（`docs/agent-memory.md` §3：正文以本地为准）。

范围限定在「该 agent 自己的主题记忆」：
- 归属：`list_memory_files(agent_id)` 只查这一行 agent 的 row，不跨 agent；
- 路径：只取 `memory/` 前缀的 `.md`；`MEMORY.md`（索引）/ `AGENTS.md` / `SOUL.md` / `ROLE.md`
  是工作区约定不是主题资料，不进命中；`*.server.md` 是冲突另存的副本，不参与检索
  （否则同一个结论会命中两次，agent 分不清哪份为准）。
- 摘要：`memory/session/**` 是切会话后的派生摘要，**默认不参与**普通主题检索与图谱
  （设计 §11）；要查它们用 `source="session"` 或显式 `path_prefix="memory/session/"`。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from uuid import UUID

from app.agent.application.memory_files import visible_memory_files
from app.agent.domain.discipline import STATUS_ACTIVE, parse_discipline_file
from app.agent.domain.memory_files import (
    MEMORY_DIR_PREFIX,
    MEMORY_SERVER_SUFFIX,
    MemoryFile,
    is_archive_path,
    is_reserved_memory_path,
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
from app.agent.domain.session_digest import SESSION_DIGEST_DIR, is_session_path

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
    digests: object | None = None
    owner_user_id: UUID | None = None

    async def execute(
        self,
        agent_id: UUID,
        *,
        q: str,
        tags: Sequence[str] = (),
        status: str | None = None,
        limit: int = 20,
        source: str = "topic",
        path_prefix: str | None = None,
    ) -> dict:
        files = await visible_memory_files(
            await self.repo.list_memory_files(agent_id),
            digests=self.digests,
            owner_user_id=self.owner_user_id,
        )
        documents = memory_documents(files, source=source, path_prefix=path_prefix)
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
            "source": source,
            "path_prefix": path_prefix,
            "scope": _scope_text(source, path_prefix),
        }


def _scope_text(source: str, path_prefix: str | None) -> str:
    if source == "session":
        return f"{SESSION_DIGEST_DIR}**/*.md（本 agent 的会话摘要，派生材料）"
    if source == "all":
        return f"{MEMORY_DIR_PREFIX}**/*.md（本 agent 自己的记忆，含会话摘要）"
    if path_prefix:
        return f"{path_prefix}（本 agent 自己的记忆）"
    return f"{MEMORY_DIR_PREFIX}**/*.md（本 agent 自己的记忆，不含会话摘要）"


def topic_memory_files(
    files: Sequence[MemoryFile],
    *,
    source: str = "topic",
    path_prefix: str | None = None,
) -> list[MemoryFile]:
    """主题记忆文件：`memory/` 下的 `.md`，排除 `.server.md` 与会话摘要。

    归档备份命名空间（`memory/archive/**`）默认排除——它是平台模板留档副本，不是现行
    主题记忆；只有显式给出 `path_prefix="memory/archive/"` 时才回看。
    """
    picked: list[MemoryFile] = []
    archive_explicit = bool(path_prefix and path_prefix.startswith("memory/archive/"))
    discipline_explicit = bool(path_prefix and path_prefix.startswith("memory/disciplines/"))
    for file in files:
        if not file.path.startswith(MEMORY_DIR_PREFIX) or not file.path.endswith(".md"):
            continue
        if file.path.endswith(MEMORY_SERVER_SUFFIX):
            continue
        if is_archive_path(file.path) and not archive_explicit:
            continue
        if is_reserved_memory_path(file.path) and not discipline_explicit:
            # 撤销/打回的 tombstone 是审计记录，不是现行结论；默认检索不能把它们
            # 当经验召回。要回看历史显式传 path_prefix="memory/disciplines/"。
            record = parse_discipline_file(file.content)
            if record is not None and record.status != STATUS_ACTIVE:
                continue
        session = is_session_path(file.path)
        if source == "topic" and session:
            continue
        if source == "session" and not session:
            continue
        if path_prefix and not file.path.startswith(path_prefix):
            continue
        picked.append(file)
    return picked


def memory_index_of(files: Sequence[MemoryFile]) -> dict[str, MemoryIndexEntry]:
    """取 `MEMORY.md` 索引（slug → 标题/描述）；没有索引文件就是空表。"""
    for file in files:
        if file.path == MEMORY_INDEX_PATH:
            return parse_memory_index(file.content)
    return {}


def memory_documents(
    files: Sequence[MemoryFile],
    *,
    source: str = "topic",
    path_prefix: str | None = None,
) -> list[MemoryDocument]:
    """把主题文件解析成 `MemoryDocument`（索引只用来兜底标题与描述）。"""
    index = memory_index_of(files)
    return [
        build_memory_document(file.path, file.content, index=index)
        for file in topic_memory_files(files, source=source, path_prefix=path_prefix)
    ]

