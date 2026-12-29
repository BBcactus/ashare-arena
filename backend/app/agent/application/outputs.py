"""agent 产出的用例：写入 / 列表 / 读取 / 删除（`docs/design/agent-capabilities.md` §3.7）。

职责边界：
- **domain**（`app/agent/domain/outputs.py`）管规则：kind / slug / path / 可见性闸门；
- **infrastructure** 管落库（`sql_repository.py`）与落盘（`output_store.py`）；
- 这里只做编排：算 sha、决定正文进 PG 还是进盘、把领域异常原样抛给 api 层。

为什么要 agent 显式上传正文（MCP `output_write` 带 `content`）而不是服务端去 workdir 读：
MCP 走 HTTP，进程与 agent 的 workdir 不在一起（远程部署、容器、另一台机器），服务端读不到；
反过来让服务端按 agent 给的路径读文件，等于给了一个任意文件读取口子。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import UUID

from app.agent.domain.outputs import (
    MAX_OUTPUT_INLINE_BYTES,
    AgentOutput,
    OutputContentStorePort,
    byte_size,
    ensure_visibility_allowed,
    kind_from_path,
    normalize_kind,
    normalize_output_path,
    normalize_slug,
    normalize_title,
    sha256_of,
    slug_from_path,
)
from app.agent.domain.ports import AgentRepositoryPort
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso

DEFAULT_OUTPUT_LIMIT = 50
MAX_OUTPUT_LIMIT = 200
#: 列表里的摘要长度：够前端扫一眼，不用为了预览去读盘。
EXCERPT_CHARS = 160


def output_summary(output: AgentOutput, *, content_md: str | None = None) -> dict[str, object]:
    """列表项：不带正文，只带摘要（超 256KB 的产出摘要为空，前端点详情再取）。"""
    body = output.content_md if content_md is None else content_md
    return {
        "id": output.id,
        "agent_id": output.agent_id,
        "kind": output.kind,
        "title": output.title,
        "slug": output.slug,
        "visibility": output.visibility,
        "room_id": output.room_id,
        "as_of": to_beijing_iso(output.as_of),
        "trace_id": output.trace_id,
        "version": output.version,
        "size_bytes": output.size_bytes,
        "source_path": output.source_path,
        "content_path": output.content_path,
        "content_sha256": output.content_sha256,
        "excerpt": body[:EXCERPT_CHARS],
        "created_at": to_beijing_iso(output.created_at),
        "updated_at": to_beijing_iso(output.updated_at),
    }


def output_detail(output: AgentOutput, content_md: str) -> dict[str, object]:
    return {**output_summary(output, content_md=content_md), "content_md": content_md}


@dataclass(slots=True)
class WriteOutput:
    """写入（按 `(agent_id, slug)` upsert）。

    `actor` 决定可见性权限：`agent`（apikey / listener）不能自己设 room，`research` 只能
    留在 private；`owner`（用户 JWT）可以设 room，但 `research` 分享仍需 `confirm_share=True`。
    """

    repo: AgentRepositoryPort
    store: OutputContentStorePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        actor: Literal["agent", "owner"],
        kind: str,
        title: str,
        content: str,
        path: str | None = None,
        slug: str | None = None,
        visibility: str | None = None,
        room_id: int | None = None,
        as_of: datetime | None = None,
        trace_id: str | None = None,
        confirm_share: bool = False,
        run_id: int | None = None,
    ) -> dict[str, object]:
        kind = normalize_kind(kind)
        title = normalize_title(title)
        if not isinstance(content, str):
            raise InvalidArgument("content 必须是字符串", code="output.invalid_content")

        source_path: str | None = None
        if path:
            source_path = normalize_output_path(path)
            if kind_from_path(source_path) != kind:
                raise InvalidArgument(
                    f"path 的 kind 段与参数不一致：{source_path} vs {kind}",
                    code="output.invalid_path",
                )
            slug = slug or slug_from_path(source_path)
        if slug is None:
            raise InvalidArgument(
                "path 与 slug 至少给一个（path 形如 outputs/<kind>/<date>-<slug>.md）",
                code="output.invalid_slug",
            )
        slug = normalize_slug(slug)

        size = byte_size(content)
        digest = sha256_of(content)

        existing = await self.repo.get_output(agent_id=agent_id, ref=slug)
        # 未指定可见性：新建 private；更新沿用现有（owner 分享过的 room 不会被 agent 悄悄降级）。
        # 沿用不算「设 room / 主动分享」，因此不过闸门——否则 agent 连已分享产出的正文都改不了。
        if visibility is None:
            final_visibility = existing.visibility if existing is not None else "private"
        else:
            final_visibility = ensure_visibility_allowed(
                actor=actor,
                kind=kind,
                visibility=visibility,
                # agent 没有「确认分享」的权限，传 true 也不认。
                confirm_share=confirm_share if actor == "owner" else False,
            )
        final_room_id = room_id if final_visibility == "room" else None
        if final_visibility == "room" and final_room_id is None:
            # 只改可见性不带 room_id 时沿用原值，避免 owner 分享时把房间清空。
            final_room_id = existing.room_id if existing is not None else None

        inline = size <= MAX_OUTPUT_INLINE_BYTES
        output, status = await self.repo.write_output(
            agent_id=agent_id,
            kind=kind,
            title=title,
            slug=slug,
            content_md=content if inline else "",
            content_sha256=digest,
            content_path=None,
            source_path=source_path,
            visibility=final_visibility,
            room_id=final_room_id,
            as_of=as_of or now_utc(),
            trace_id=trace_id,
            size_bytes=size,
            run_id=run_id,
        )
        if output is None:  # 并发写同一 slug 且对方刚删：让 agent 重试，别静默丢内容
            raise InvalidArgument("产出正在被并发修改，请重试", code="output.write_conflict")

        if inline:
            # 从「大正文落盘」改成行内：旧文件删掉，别留孤儿。
            if existing is not None and existing.content_path:
                self.store.delete(existing.content_path)
        else:
            rel_path = self.store.put(
                agent_id=agent_id, output_id=output.id, content=content
            )
            await self.repo.set_output_content_path(
                output_id=output.id, content_path=rel_path
            )
            output = replace(output, content_path=rel_path)

        if status != "unchanged":
            await self.repo.commit()
        return {
            "id": output.id,
            "agent_id": output.agent_id,
            "slug": output.slug,
            "kind": output.kind,
            "title": output.title,
            "version": output.version,
            "visibility": output.visibility,
            "room_id": output.room_id,
            "size_bytes": output.size_bytes,
            # 路由成功审计段读 fact["trace_id"]，缺键会 KeyError → 500。
            "trace_id": trace_id,
            "content_sha256": output.content_sha256,
            "source_path": output.source_path,
            "run_id": output.run_id,
            "as_of": to_beijing_iso(output.as_of),
            "created": status == "created",
            "changed": status != "unchanged",
        }


@dataclass(slots=True)
class ListOutputs:
    repo: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        kind: str | None = None,
        since: datetime | None = None,
        q: str | None = None,
        limit: int = DEFAULT_OUTPUT_LIMIT,
    ) -> dict[str, object]:
        if kind is not None:
            kind = normalize_kind(kind)
        limit = max(1, min(int(limit), MAX_OUTPUT_LIMIT))
        items = await self.repo.list_outputs(
            agent_id=agent_id, kind=kind, since=since, q=(q or "").strip() or None, limit=limit
        )
        return {
            "items": [output_summary(item) for item in items],
            "count": len(items),
            "limit": limit,
        }


@dataclass(slots=True)
class ReadOutput:
    repo: AgentRepositoryPort
    store: OutputContentStorePort

    async def execute(self, *, agent_id: UUID, ref: str) -> dict[str, object]:
        output = await self.repo.get_output(agent_id=agent_id, ref=str(ref).strip())
        if output is None:
            raise NotFound("产出不存在", code="output.not_found")
        content = output.content_md
        if output.content_path:
            content = self.store.read(output.content_path)
        return output_detail(output, content)


@dataclass(slots=True)
class DeleteOutput:
    repo: AgentRepositoryPort

    async def execute(self, *, agent_id: UUID, slug: str) -> dict[str, object]:
        slug = normalize_slug(slug)
        removed = await self.repo.delete_output(agent_id=agent_id, slug=slug)
        if not removed:
            raise NotFound("产出不存在", code="output.not_found")
        await self.repo.commit()
        return {"slug": slug, "deleted": True}
