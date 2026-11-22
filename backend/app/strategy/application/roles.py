"""strategy 用例：Role 的增查改（用户选预设或自定义，mandate 即硬约束）。

mandate 的区间校验在 domain 复用 identity 的 `Mandate`，这里不再重复实现一遍；
`allowed_playbooks` 只做软校验（见 `check_allowed_playbooks`），warning 随结果返回。

**新建 vs 更新**：只有 `CreateRole` 套「初始配额」（配置中心 `risk.default.*`，
见 `docs/risk-control.md` §四）；`UpdateRole` 不套默认——更新是「改成什么就什么」，
缺字段仍然是错误。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol

from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.domain.errors import RoleNameConflict, RoleNotFound
from app.strategy.domain.models import (
    ROLE_SOURCES,
    Role,
    build_role,
    is_visible,
    resolve_mandate_defaults,
    validate_source,
    validate_status,
)

EVIDENCE = "strategy.role（docs/agent-cycle-and-arena.md §二 / docs/risk-control.md §二）"

#: update 的「没传这个字段」哨兵：与显式传 None（清空 brief）区分开。
_UNSET: Any = object()


class RoleRepositoryPort(Protocol):
    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_agent_id: int | None = None,
        include_private: bool = False,
    ) -> list[Role]: ...

    async def get(self, name: str) -> Role | None: ...

    async def create(self, role: Role) -> Role: ...

    async def update(self, current_name: str, **fields: Any) -> Role: ...

    async def delete(self, name: str) -> None: ...

    async def set_shared(self, name: str, shared: bool) -> Role: ...


class MandateDefaultsPort(Protocol):
    """「初始配额」来源：配置中心 `risk.default.*` 的原始值（键 → 值）。"""

    async def get_mandate_defaults(self) -> dict[str, Any]: ...


class ListRoles:
    def __init__(self, repository: RoleRepositoryPort) -> None:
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
            status = validate_status(status, code="strategy.role.invalid_status")
        if source is not None:
            source = validate_source(source, ROLE_SOURCES, code="strategy.role.invalid_source")
        items = await self._repository.list(
            status=status,
            source=source,
            visible_to_agent_id=viewer_agent_id,
            include_private=viewer_is_admin,
        )
        fact = {
            "items": [item.to_payload() for item in items],
            "count": len(items),
            "as_of": datetime.now(UTC),
        }
        return ok(fact, evidence=EVIDENCE, as_of=datetime.now(UTC))


class GetRole:
    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self, name: str, *, viewer_agent_id: int | None = None, viewer_is_admin: bool = False
    ) -> ToolResult:
        role = await self._repository.get(name)
        # 他人的私有角色按「不存在」处理，不泄露名字是否存在。
        if role is None or not is_visible(
            source=role.source,
            owner_agent_id=role.agent_id,
            viewer_agent_id=viewer_agent_id,
            viewer_is_admin=viewer_is_admin,
            shared=role.shared,
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        return ok({"role": role.to_payload()}, evidence=EVIDENCE, as_of=datetime.now(UTC))


class CreateRole:
    def __init__(
        self,
        repository: RoleRepositoryPort,
        mandate_defaults: MandateDefaultsPort | None = None,
    ) -> None:
        self._repository = repository
        self._mandate_defaults = mandate_defaults

    async def execute(
        self,
        *,
        name: Any,
        mandate: Any = None,
        allowed_playbooks: Any = None,
        forbidden: Any = None,
        style: Any = None,
        horizon: Any = None,
        brief: Any = None,
        tags: Any = None,
        source: Any = "user",
        agent_id: int | None = None,
        status: Any = "active",
    ) -> ToolResult:
        # 新建走「初始配额」：mandate 整体不传 / 只给部分字段，都用配置中心默认值补齐；
        # 更新（UpdateRole）不传 defaults，缺字段仍然报错。
        overrides = (
            await self._mandate_defaults.get_mandate_defaults()
            if self._mandate_defaults is not None
            else None
        )
        role, warnings = build_role(
            name=name,
            mandate=mandate,
            allowed_playbooks=allowed_playbooks,
            forbidden=forbidden,
            style=style,
            horizon=horizon,
            brief=brief,
            tags=tags,
            source=source,
            agent_id=agent_id,
            status=status,
            mandate_defaults=resolve_mandate_defaults(overrides),
        )
        if await self._repository.get(role.name) is not None:
            raise RoleNameConflict(f"角色 {role.name} 已存在", detail={"name": role.name})
        created = await self._repository.create(role)
        return ok(
            {"role": created.to_payload(), "warnings": warnings},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class UpdateRole:
    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        name: str,
        *,
        mandate: Any = None,
        allowed_playbooks: Any = None,
        forbidden: Any = None,
        style: Any = None,
        horizon: Any = None,
        brief: Any = _UNSET,
        tags: Any = None,
        status: Any = None,
        new_name: Any = None,
        actor_is_admin: bool = False,
        actor_agent_id: int | None = None,
    ) -> ToolResult:
        existing = await self._repository.get(name)
        if existing is None:
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        # 预设/用户角色是公共基线，只有管理员能改；agent 只能改自己创建的私有角色。
        if not actor_is_admin and not (
            existing.source == "agent" and existing.agent_id == actor_agent_id
        ):
            raise Forbidden(
                "只能修改自己创建的角色（预设/他人的角色只有管理员能改）",
                detail={"name": existing.name, "source": existing.source},
            )

        # 只校验「这次真要改的字段」：没传的字段沿用原值，不做二次校验。
        role, warnings = build_role(
            name=new_name if new_name is not None else existing.name,
            mandate=mandate if mandate is not None else existing.mandate,
            allowed_playbooks=(
                allowed_playbooks if allowed_playbooks is not None else existing.allowed_playbooks
            ),
            forbidden=forbidden if forbidden is not None else existing.forbidden,
            style=style if style is not None else existing.style,
            horizon=horizon if horizon is not None else existing.horizon,
            brief=brief if brief is not _UNSET else existing.brief,
            tags=tags if tags is not None else existing.tags,
            source=existing.source,
            agent_id=existing.agent_id,
            status=status if status is not None else existing.status,
        )
        if role.name != existing.name and await self._repository.get(role.name) is not None:
            raise RoleNameConflict(f"角色 {role.name} 已存在", detail={"name": role.name})

        updated = await self._repository.update(
            existing.name,
            name=role.name,
            mandate=role.mandate,
            allowed_playbooks=role.allowed_playbooks,
            forbidden=role.forbidden,
            style=role.style,
            horizon=role.horizon,
            brief=role.brief,
            tags=role.tags,
            status=role.status,
        )
        return ok(
            {"role": updated.to_payload(), "warnings": warnings},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )



class DeleteRole:
    """删角色：只允许删自己创建的（admin 可删任意），预设/他人角色不可删。"""

    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self, name: str, *, actor_agent_id: int | None = None, actor_is_admin: bool = False
    ) -> ToolResult:
        existing = await self._repository.get(name)
        if existing is None or not is_visible(
            source=existing.source,
            owner_agent_id=existing.agent_id,
            viewer_agent_id=actor_agent_id,
            viewer_is_admin=actor_is_admin,
            shared=existing.shared,
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        if not actor_is_admin and not (
            existing.source == "agent" and existing.agent_id == actor_agent_id
        ):
            raise Forbidden(
                "只能删除自己创建的角色（预设/他人的角色只有管理员能删）",
                detail={"name": existing.name, "source": existing.source},
            )
        await self._repository.delete(existing.name)
        return ok(
            {"deleted": existing.name},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class SetRoleShared:
    """分享/撤回自己的角色：只放宽「可见」，不放宽「可改」。

    预设/用户角色本来就公共，分享对它们没有意义，统一按 422 `strategy.share.not_private`
    （而不是静默成功），免得前端以为开关生效了。
    """

    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        name: str,
        *,
        shared: bool,
        actor_agent_id: int | None = None,
        actor_is_admin: bool = False,
    ) -> ToolResult:
        existing = await self._repository.get(name)
        # 他人的私有角色按「不存在」处理，跟 GetRole/DeleteRole 一个口径。
        if existing is None or not is_visible(
            source=existing.source,
            owner_agent_id=existing.agent_id,
            viewer_agent_id=actor_agent_id,
            viewer_is_admin=actor_is_admin,
            shared=existing.shared,
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        if existing.source != "agent":
            raise InvalidArgument(
                f"角色 {existing.name} 是 {existing.source} 来源，本来就对所有人可见，无需分享",
                code="strategy.share.not_private",
                detail={"name": existing.name, "source": existing.source},
            )
        if not actor_is_admin and existing.agent_id != actor_agent_id:
            raise Forbidden(
                "只能分享自己创建的角色（别人分享出来的角色你只能看）",
                detail={"name": existing.name, "source": existing.source},
            )
        changed = existing.shared != shared
        role = await self._repository.set_shared(existing.name, shared) if changed else existing
        return ok(
            {"role": role.to_payload(), "changed": changed},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


__all__ = [
    "CreateRole",
    "DeleteRole",
    "GetRole",
    "ListRoles",
    "MandateDefaultsPort",
    "RoleRepositoryPort",
    "SetRoleShared",
    "UpdateRole",
]
