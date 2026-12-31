"""strategy 用例：Playbook 的增查改（打法模板是数据，agent 可生成）。

**归属**：打法与角色一样是**用户私有**资源——`user_id` 记归属用户，同一用户名下
所有 agent 都能选用，换用户登录看不到私有打法；`visibility=public` 时其他登录用户
只读可选。`agent_id` 降级为来源标记（`source=agent` 时记生成者）。

可见 ≠ 可改：`_owns` 只认归属用户或管理员，公开条目对其他人仍然只读。
"""

from __future__ import annotations

import builtins
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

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
    PlaybookVersion,
    is_visible_to_user,
    validate_name,
    validate_playbook_key,
    validate_source,
    validate_status,
    validate_template,
    validate_visibility,
)

EVIDENCE = "strategy.playbook（docs/agent-cycle-and-arena.md §二）"


class PlaybookRepositoryPort(Protocol):
    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: UUID | None = None,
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
        visibility: str | None = None,
        change_reason: str | None = None,
        created_by: str | None = None,
    ) -> Playbook: ...

    async def delete(self, key: str) -> None: ...

    async def set_shared(self, key: str, shared: bool) -> Playbook: ...

    async def list_versions(self, key: str) -> builtins.list[PlaybookVersion]: ...

    async def get_version(self, key: str, version: int) -> PlaybookVersion | None: ...


def playbook_payload(
    playbook: Playbook,
    *,
    viewer_user_id: UUID | None = None,
    viewer_is_admin: bool = False,
    viewer_agent_id: UUID | None = None,
    summary: bool = False,
) -> dict[str, Any]:
    """打法响应：附带 `can_edit`，前端不用自己猜归属。

    `summary=True` 走列表摘要（不带 template / 时间戳），详情才带完整模板。
    """
    payload = playbook.to_summary() if summary else playbook.to_payload()
    owns = _owns(playbook, actor_user_id=viewer_user_id, actor_is_admin=viewer_is_admin, actor_agent_id=viewer_agent_id)
    payload["can_edit"] = viewer_is_admin or owns
    return payload


class ListPlaybooks:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        viewer_user_id: UUID | None = None,
        viewer_is_admin: bool = False,
    ) -> ToolResult:
        if status is not None:
            status = validate_status(status, code="strategy.playbook.invalid_status")
        if source is not None:
            source = validate_source(
                source, PLAYBOOK_SOURCES, code="strategy.playbook.invalid_source"
            )
        items = await self._repository.list(
            status=status,
            source=source,
            visible_to_user_id=viewer_user_id,
            include_private=viewer_is_admin,
        )
        fact = {
            "items": [
                playbook_payload(
                    item,
                    viewer_user_id=viewer_user_id,
                    viewer_is_admin=viewer_is_admin,
                    summary=True,
                )
                for item in items
            ],
            "count": len(items),
            "as_of": datetime.now(UTC),
        }
        return ok(fact, evidence=EVIDENCE, as_of=datetime.now(UTC))


def _visible(
    playbook: Playbook,
    *,
    viewer_user_id: UUID | None,
    viewer_is_admin: bool,
    viewer_agent_id: UUID | None = None,
) -> bool:
    if (
        viewer_agent_id is not None
        and playbook.source == "agent"
        and playbook.agent_id == viewer_agent_id
    ):
        return True
    return is_visible_to_user(
        source=playbook.source,
        owner_user_id=playbook.user_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
        visibility=playbook.visibility,
    )


def _owns(
    playbook: Playbook,
    *,
    actor_user_id: UUID | None,
    actor_is_admin: bool,
    actor_agent_id: UUID | None = None,
) -> bool:
    if actor_is_admin:
        return True
    if playbook.source == "preset":
        return False
    if (
        playbook.source == "agent"
        and actor_agent_id is not None
        and playbook.agent_id == actor_agent_id
    ):
        return True
    return playbook.user_id is not None and playbook.user_id == actor_user_id


class GetPlaybook:
    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        viewer_user_id: UUID | None = None,
        viewer_is_admin: bool = False,
    ) -> ToolResult:
        playbook = await self._repository.get(validate_playbook_key(key))
        # 他人的私有打法按「不存在」处理：404 不泄露 key 是否存在（docs/security.md）。
        if playbook is None or not _visible(
            playbook, viewer_user_id=viewer_user_id, viewer_is_admin=viewer_is_admin
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": key})
        return ok(
            {
                "playbook": playbook_payload(
                    playbook,
                    viewer_user_id=viewer_user_id,
                    viewer_is_admin=viewer_is_admin,
                )
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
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
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        visibility: Any = "private",
        status: Any = "active",
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        checked_name = validate_name(name, code="strategy.playbook.invalid_name", label="打法名称")
        checked_source = validate_source(
            source, PLAYBOOK_SOURCES, code="strategy.playbook.invalid_source"
        )
        checked_status = validate_status(status, code="strategy.playbook.invalid_status")
        checked_visibility = validate_visibility(
            visibility, code="strategy.playbook.invalid_visibility"
        )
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
                user_id=user_id,
                visibility=checked_visibility,
                shared=checked_visibility == "public",
                status=checked_status,
            )
        )
        return ok(
            {
                "playbook": playbook_payload(
                    playbook,
                    viewer_user_id=user_id,
                    viewer_is_admin=False,
                    viewer_agent_id=agent_id if checked_source == "agent" else None,
                )
            },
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
        visibility: Any = None,
        change_reason: Any = None,
        created_by: str | None = None,
        actor_is_admin: bool = False,
        actor_user_id: UUID | None = None,
        actor_agent_id: UUID | None = None,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        if existing is None or not _visible(
            existing,
            viewer_user_id=actor_user_id,
            viewer_is_admin=actor_is_admin,
            viewer_agent_id=actor_agent_id,
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        # 预设打法是公共基线，只有管理员能改；其余只有归属用户（同一用户名下任意 agent）或
        # 创建它的 agent 自己能改。能看见公开打法不等于能改它。
        if not _owns(
            existing,
            actor_user_id=actor_user_id,
            actor_is_admin=actor_is_admin,
            actor_agent_id=actor_agent_id,
        ):
            raise Forbidden(
                "只能修改自己的打法（预设/他人的打法只读）",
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
        checked_visibility = (
            validate_visibility(visibility, code="strategy.playbook.invalid_visibility")
            if visibility is not None
            else None
        )
        update_fields: dict[str, Any] = {
            "template": checked_template,
            "description": _clean_description(description) if description is not None else None,
            "name": checked_name,
            "status": checked_status,
            "visibility": checked_visibility,
        }
        # 版本化打法账本：每次修改都生成新版本快照；change_reason 记录「为什么改」。
        checked_reason = _clean_change_reason(change_reason) if change_reason is not None else None
        if checked_reason is not None:
            update_fields["change_reason"] = checked_reason
        if created_by is not None:
            update_fields["created_by"] = created_by
        playbook = await self._repository.update(checked_key, **update_fields)
        return ok(
            {
                "playbook": playbook_payload(
                    playbook,
                    viewer_user_id=actor_user_id,
                    viewer_is_admin=actor_is_admin,
                    viewer_agent_id=actor_agent_id,
                )
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class DeletePlaybook:
    """删打法：预设不可删（409，只能改）；其余只有归属用户或管理员能删。"""

    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        actor_is_admin: bool = False,
        actor_user_id: UUID | None = None,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        # 他人的私有打法按「不存在」处理（404 不泄露存在性）；预设存在但不可删（409）。
        if existing is None or not _visible(
            existing, viewer_user_id=actor_user_id, viewer_is_admin=actor_is_admin
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        # 预设是公共基线：即使管理员也不允许删，避免引用它的角色/账户失去执行规则。
        if existing.source == "preset":
            raise PresetPlaybookProtected(
                f"预设打法 {checked_key} 不允许删除；不用了就把 status 改成 draft",
                detail={"key": existing.key, "source": existing.source},
            )
        if not _owns(existing, actor_user_id=actor_user_id, actor_is_admin=actor_is_admin):
            raise Forbidden(
                "只能删除自己的打法（预设/他人的打法只读）",
                detail={"key": existing.key, "source": existing.source},
            )
        await self._repository.delete(checked_key)
        return ok(
            {"deleted": checked_key},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class SetPlaybookShared:
    """旧分享开关的兼容入口：本质上就是切换 `visibility` public/private。

    - 公开：其他登录用户可见、可选，但只有归属用户能改/删；
    - 私有：只有归属用户可见。
    预设打法本来就公共，分享对它们没有意义，统一按 422 `strategy.share.not_private`。
    """

    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        shared: bool,
        actor_user_id: UUID | None = None,
        actor_is_admin: bool = False,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        existing = await self._repository.get(checked_key)
        # 他人的私有打法按「不存在」处理，跟 GetPlaybook/DeletePlaybook 一个口径。
        if existing is None or not _visible(
            existing, viewer_user_id=actor_user_id, viewer_is_admin=actor_is_admin
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": checked_key})
        if existing.source == "preset":
            raise InvalidArgument(
                f"打法 {existing.key} 是预设打法，本来就对所有人可见，无需分享",
                code="strategy.share.not_private",
                detail={"key": existing.key, "source": existing.source},
            )
        if not _owns(existing, actor_user_id=actor_user_id, actor_is_admin=actor_is_admin):
            raise Forbidden(
                "只能分享自己的打法（别人分享出来的打法你只能看）",
                detail={"key": existing.key, "source": existing.source},
            )
        changed = (existing.visibility == "public") != shared
        playbook = await self._repository.set_shared(existing.key, shared) if changed else existing
        return ok(
            {
                "playbook": playbook_payload(
                    playbook,
                    viewer_user_id=actor_user_id,
                    viewer_is_admin=actor_is_admin,
                ),
                "changed": changed,
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class ListPlaybookVersions:
    """打法版本历史（只读）：旧版保留可追溯，交易日志按 `(key, version)` 关联。"""

    def __init__(self, repository: PlaybookRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        key: str,
        *,
        viewer_user_id: UUID | None = None,
        viewer_is_admin: bool = False,
    ) -> ToolResult:
        checked_key = validate_playbook_key(key)
        playbook = await self._repository.get(checked_key)
        if playbook is None or not _visible(
            playbook, viewer_user_id=viewer_user_id, viewer_is_admin=viewer_is_admin
        ):
            raise PlaybookNotFound(f"打法 {key} 不存在", detail={"key": key})
        versions = await self._repository.list_versions(checked_key)
        items = [version.to_payload() for version in versions]
        return ok(
            {
                "key": checked_key,
                "current_version": playbook.version,
                "items": items,
                "count": len(items),
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


def _clean_description(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgument("description 必须是字符串", code="strategy.invalid_argument")
    return value.strip() or None


def _clean_change_reason(value: Any) -> str | None:
    """变更原因：为什么改成这一版（≤1000 字符，空串视为未填）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgument(
            "change_reason 必须是字符串",
            code="strategy.playbook.invalid_change_reason",
        )
    cleaned = value.strip()
    if len(cleaned) > 1000:
        raise InvalidArgument(
            "change_reason 最长 1000 字符",
            code="strategy.playbook.invalid_change_reason",
        )
    return cleaned or None


__all__ = [
    "CreatePlaybook",
    "DeletePlaybook",
    "GetPlaybook",
    "ListPlaybookVersions",
    "ListPlaybooks",
    "PlaybookRepositoryPort",
    "SetPlaybookShared",
    "UpdatePlaybook",
    "playbook_payload",
]
