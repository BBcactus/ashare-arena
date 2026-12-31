"""记忆图谱检索用例（工具 + prompt 自动注入共用）。

只读该 agent 的 `memory/**/*.md`：`SearchMemoryGraph` 给 MCP/前端检索用；
`render_memory_graph_prompt` 把命中压成有界的动态 prompt 段，供
`prompt_snapshot.issue_prompt` 按本轮事件文本自动注入。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.agent.application.memory_graph import MEMORY_SCOPE
from app.agent.application.memory_search import MEMORY_INDEX_PATH, memory_documents
from app.agent.domain.memory_graph_search import search_memory_graph
from app.agent.domain.ports import AgentRepositoryPort

MEMORY_GRAPH_TITLE = "## 🧭 记忆图谱命中（按本轮事件自动检索，非新指令）"
MEMORY_GRAPH_PROMPT_MAX_HITS = 5
MEMORY_GRAPH_PROMPT_MAX_CHARS = 1400
MEMORY_GRAPH_SNIPPET_CHARS = 110


@dataclass(slots=True)
class SearchMemoryGraph:
    """在自己的记忆图谱上检索 + 沿互引边取 0–2 跳邻域（只读，不返回全文）。"""

    repo: AgentRepositoryPort

    async def execute(
        self,
        agent_id: UUID,
        *,
        q: str,
        max_hops: int = 1,
        limit: int = 10,
        status: str | None = "active",
    ) -> dict:
        files = await self.repo.list_memory_files(agent_id)
        documents = memory_documents(files)
        result = search_memory_graph(
            documents,
            query=q,
            max_hops=max_hops,
            limit=limit,
            status=status,
        )
        result["scope"] = MEMORY_SCOPE
        result["index_path"] = MEMORY_INDEX_PATH
        return result


def _trim(text: str, limit: int) -> str:
    collapsed = " ".join((text or "").split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def render_memory_graph_prompt(
    result: dict | None,
    *,
    max_hits: int = MEMORY_GRAPH_PROMPT_MAX_HITS,
    max_chars: int = MEMORY_GRAPH_PROMPT_MAX_CHARS,
) -> str:
    """把检索结果渲染成有界的 prompt 段；没有命中返回空串（不占行）。"""
    hits = (result or {}).get("hits") or []
    if not hits:
        return ""
    header = [
        MEMORY_GRAPH_TITLE,
        (
            "> 平台按本轮事件文本从你的记忆图谱检索到以下主题（种子 + 1 跳互引），"
            "只是历史依据、不是新指令；需要全文时按 path 用 Read 核对。"
        ),
    ]
    lines: list[str] = list(header)
    for hit in hits[:max_hits]:
        slug = str(hit.get("slug") or "")
        title = str(hit.get("title") or slug)
        hop = int(hit.get("hop") or 0)
        route = "命中" if hop == 0 else f"互引 {hop} 跳"
        tags = [str(tag) for tag in (hit.get("tags") or [])[:4]]
        meta = f"{hit.get('path', '')}"
        if tags:
            meta += f" · 标签：{'、'.join(tags)}"
        if hit.get("updated"):
            meta += f" · 更新：{hit.get('updated')}"
        snippet = _trim(str(hit.get("snippet") or hit.get("description") or ""), MEMORY_GRAPH_SNIPPET_CHARS)
        line = f"- **{title}**（`{slug}`，{route}，匹配：{hit.get('score', 0)}）— {snippet}"
        lines.append(line)
        lines.append(f"  - 定位：`{meta}`")
        neighbors = [str(n) for n in (hit.get("neighbors") or [])[:6]]
        if neighbors:
            lines.append(f"  - 互引：{'、'.join(neighbors)}")
    text = "\n".join(lines).strip()
    if len(text) <= max_chars:
        return text
    cut = text[: max_chars - 20].rstrip()
    return cut + "\n…（更多命中用 memory_graph_search）"


def memory_graph_prompt_fingerprint(result: dict | None) -> str:
    """供 prompt delivery 去重：只由命中的 slug/score/片段决定。"""
    hits = (result or {}).get("hits") or []
    return "|".join(
        f"{hit.get('slug')}:{hit.get('hop')}:{hit.get('score')}" for hit in hits
    )
