"""strategy 用例：Playbook 的增查改（打法模板是数据，agent 可生成）。

`CreatePlaybook` 的 `source=agent` 由 API 层按凭证解析（请求体里的 agent_id 不认），
这里只负责「agent 来源必须能追到人」这一条硬约束。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.domain.errors import (
    PlaybookKeyConflict,
    PlaybookNotFound,
    PresetPlaybookProtected,
)
from app.strategy.domain.models import (
    PLAYBOOK_SOURCES,
    Playbook,
    is_visible,
    validate_name,
    validate_playbook_key,
    validate_source,
    validate_status,
    validate_template,
)

EVIDENCE = "strategy.playbook（docs/agent-cycle-and-arena.md §二）"


class PlaybookRepositoryPort(Protocol):
    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_agent_id: int | None = None,
        include_private: bool = False,
    ) -> list[Playbook]: ...

    async def get(self, key: str) -> Playbook | None: ...

    async def create(self, playbook: Playbook) -> Playbook: ...

    async def update(
        self,
        key: str,
        *,
        template: dict[str, Any] | None = None,
        description: str | None = None,
        name: str | None = None,
        status: str | None = None,
    ) -> Playbook: ...

    async def delete(self, key: str) -> None: ...

    async def set_shared(self, key: str, shared: bool) -> Playbook: ...


class ListPlaybooks:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        viewer_agent_id: int | None = None,
        viewer_is_admin: bool = False,
    ) -> ToolResult:
        if status is not None:
            status = validate_status(status, code="strategy.playbook.invalid_status")
        if source is not None:
            source = validate_source(source, PLAYBOOK_SOURCES, code="strategy.playbook.invalid_source")
        items = await self._repository.list(
            status=status,
            source=source,
            visible_to_agent_id=viewer_agent_id,
            include_private=viewer_is_admin,
        )
        fact = {
            "items": [item.to_summary() for item in items],
            "count": len(items),
            "as_of": datetime.now(UTC),
        }
        return ok(fact, evidence=EVIDENCE, as_of=datetime.now(UTC))


class GetPlaybook:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self, key: str, *, viewer_agent_id: int | None = None, viewer_is_admin: bool = False
    ) -> ToolResult:
        playbook = await self._repository.get(validate_playbook_key(key))
        # 他人的私有打法按「不存在」处理：404 不泄露 key 是否存在（docs/security.md）。
        if playbook is None or not is_visible(
            source=playbook.source,
            owner_agent_id=playbook.agent_id,
            viewer_agent_id=viewer_agent_id,
            viewer_is_admin=viewer_is_admin,
            shared=playbook.shared,
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": key})
        return ok(
            {"playbook": playbook.to_payload()}, evidence=EVIDENCE, as_of=datetime.now(UTC)
        )


class CreatePlaybook:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        *,
        key: Any,
        name: Any,
        template: Any,
        description: Any = None,
        source: Any = "user",
        agent_id: int | None = None,
        status: Any = "active",
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        checked_name = validate_name(name, code="strategy.playbook.invalid_name", label="打法名称")
        checked_source = validate_source(
            source, PLAYBOOK_SOURCES, code="strategy.playbook.invalid_source"
        )
        checked_status = validate_status(status, code="strategy.playbook.invalid_status")
        if checked_source == "agent" and agent_id is None:
            raise InvalidArgument(
                "source=agent 时无法解析到调用者的 agent_id",
                code="strategy.playbook.agent_required",
            )
        if await self._repository.get(checked_key) is not None:
            raise PlaybookKeyConflict(f"打法 key {checked_key} 已存在", detail={"key": checked_key})

        playbook = await self._repository.create(
            Playbook(
                key=checked_key,
                name=checked_name,
                template=validate_template(template),
                description=_clean_description(description),
                source=checked_source,
                version=1,
                agent_id=agent_id if checked_source == "agent" else None,
                status=checked_status,
            )
        )
        return ok(
            {"playbook": playbook.to_payload()},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class UpdatePlaybook:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        template: Any = None,
        description: Any = None,
        name: Any = None,
        status: Any = None,
        actor_is_admin: bool = False,
        actor_agent_id: int | None = None,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        if existing is None:
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        # 预设/用户打法是公共基线，只有管理员能改；agent 生成的打法只有生成者本人能改。
        # 注意这里比「可见」更严：能看见 user 打法不等于能改它。
        if not actor_is_admin and not (
            existing.source == "agent" and existing.agent_id == actor_agent_id
        ):
            raise Forbidden(
                "只能修改自己生成的打法（预设/他人的打法只有管理员能改）",
                detail={"key": existing.key, "source": existing.source},
            )
        checked_template = validate_template(template) if template is not None else None
        checked_name = (
            validate_name(name, code="strategy.playbook.invalid_name", label="打法名称")
            if name is not None
            else None
        )
        checked_status = (
            validate_status(status, code="strategy.playbook.invalid_status")
            if status is not None
            else None
        )
        update_fields: dict[str, Any] = {
            "template": checked_template,
            "description": _clean_description(description) if description is not None else None,
            "name": checked_name,
            "status": checked_status,
        }
        playbook = await self._repository.update(checked_key, **update_fields)
        return ok(
            {"playbook": playbook.to_payload()},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class DeletePlaybook:
    """删打法：预设不可删（409，只能改）；用户打法只有管理员能删，agent 打法只有生成者本人能删。"""

    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        actor_is_admin: bool = False,
        actor_agent_id: int | None = None,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        if existing is None:
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        # 预设是公共基线：即使管理员也不允许删，避免引用它的角色/账户失去执行规则。
        if existing.source == "preset":
            raise PresetPlaybookProtected(
                f"预设打法 {checked_key} 不允许删除；不用了就把 status 改成 draft",
                detail={"key": existing.key, "source": existing.source},
            )
        if not actor_is_admin and not (
            existing.source == "agent" and existing.agent_id == actor_agent_id
        ):
            raise Forbidden(
                "只能删除自己生成的打法（预设/他人的打法只有管理员能删）",
                detail={"key": existing.key, "source": existing.source},
            )
        await self._repository.delete(checked_key)
        return ok(
            {"deleted": checked_key},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class SetPlaybookShared:
    """分享/撤回自己的打法：只放宽「可见」，不放宽「可改」。

    预设/用户打法本来就公共，分享对它们没有意义，统一 422 `strategy.share.not_private`。
    """

    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        shared: bool,
        actor_agent_id: int | None = None,
        actor_is_admin: bool = False,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        if existing is None or not is_visible(
            source=existing.source,
            owner_agent_id=existing.agent_id,
            viewer_agent_id=actor_agent_id,
            viewer_is_admin=actor_is_admin,
            shared=existing.shared,
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        if existing.source != "agent":
            raise InvalidArgument(
                f"打法 {existing.key} 是 {existing.source} 来源，本来就对所有人可见，无需分享",
                code="strategy.share.not_private",
                detail={"key": existing.key, "source": existing.source},
            )
        if not actor_is_admin and existing.agent_id != actor_agent_id:
            raise Forbidden(
                "只能分享自己生成的打法（别人分享出来的打法你只能看）",
                detail={"key": existing.key, "source": existing.source},
            )
        changed = existing.shared != shared
        playbook = (
            await self._repository.set_shared(existing.key, shared) if changed else existing
        )
        return ok(
            {"playbook": playbook.to_payload(), "changed": changed},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


def _clean_description(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgument("description 必须是字符串", code="strategy.invalid_argument")
    return value.strip() or None


__all__ = [
    "CreatePlaybook",
    "DeletePlaybook",
    "GetPlaybook",
    "ListPlaybooks",
    "PlaybookRepositoryPort",
    "SetPlaybookShared",
    "UpdatePlaybook",
]
