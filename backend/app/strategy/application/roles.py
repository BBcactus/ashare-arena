"""strategy 用例：Role 的增查改（用户选预设或自定义，mandate 即硬约束）。

**归属**：角色是**用户私有**资源，不是 agent 私有——同一用户名下所有 agent 都能选用，
换用户登录看不到私有角色。`visibility=public` 的角色对其他登录用户只读可选用。

mandate 的区间校验在 domain 复用 identity 的 `Mandate`，这里不再重复实现一遍；
`allowed_playbooks` 只做软校验（见 `check_allowed_playbooks`），warning 随结果返回。

**新建 vs 更新**：只有 `CreateRole` 套「初始配额」（配置中心 `risk.default.*`，
见 `docs/risk-control.md` §四）；`UpdateRole` 不套默认——更新是「改成什么就什么」，
缺字段仍然是错误。
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.domain.errors import RoleNameConflict, RoleNotFound
from app.strategy.domain.models import (
    ROLE_SOURCES,
    Role,
    build_role,
    is_visible_to_user,
    resolve_mandate_defaults,
    validate_source,
    validate_status,
)
from app.strategy.domain.role_profile import validate_kind

EVIDENCE = "strategy.role（docs/agent-cycle-and-arena.md §二 / docs/risk-control.md §二）"

#: update 的「没传这个字段」哨兵：与显式传 None（清空 brief）区分开。
_UNSET: Any = object()


class RoleRepositoryPort(Protocol):
    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: UUID | None = None,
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


def role_payload(
    role: Role,
    *,
    viewer_user_id: UUID | None = None,
    viewer_is_admin: bool = False,
) -> dict[str, Any]:
    """角色响应：附带 `can_edit`，前端不用自己猜归属。"""
    payload = role.to_payload()
    payload["can_edit"] = viewer_is_admin or (
        role.source != "preset"
        and role.user_id is not None
        and role.user_id == viewer_user_id
    )
    return payload


class ListRoles:
    def __init__(self, repository: RoleRepositoryPort) -> None:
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
            status = validate_status(status, code="strategy.role.invalid_status")
        if source is not None:
            source = validate_source(source, ROLE_SOURCES, code="strategy.role.invalid_source")
        items = await self._repository.list(
            status=status,
            source=source,
            visible_to_user_id=viewer_user_id,
            include_private=viewer_is_admin,
        )
        fact = {
            "items": [
                role_payload(
                    item,
                    viewer_user_id=viewer_user_id,
                    viewer_is_admin=viewer_is_admin,
                )
                for item in items
            ],
            "count": len(items),
            "as_of": datetime.now(UTC),
        }
        return ok(fact, evidence=EVIDENCE, as_of=datetime.now(UTC))


def _visible(
    role: Role, *, viewer_user_id: UUID | None, viewer_is_admin: bool
) -> bool:
    return is_visible_to_user(
        source=role.source,
        owner_user_id=role.user_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
        visibility=role.visibility,
    )


def _owns(role: Role, *, actor_user_id: UUID | None, actor_is_admin: bool) -> bool:
    return actor_is_admin or (
        role.source != "preset"
        and role.user_id is not None
        and role.user_id == actor_user_id
    )


class GetRole:
    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        name: str,
        *,
        viewer_user_id: UUID | None = None,
        viewer_is_admin: bool = False,
    ) -> ToolResult:
        role = await self._repository.get(name)
        # 他人的私有角色按「不存在」处理，不泄露名字是否存在。
        if role is None or not _visible(
            role, viewer_user_id=viewer_user_id, viewer_is_admin=viewer_is_admin
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        return ok(
            {
                "role": role_payload(
                    role,
                    viewer_user_id=viewer_user_id,
                    viewer_is_admin=viewer_is_admin,
                )
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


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
        preset_subscriptions: Any = None,
        kind: Any = None,
        capabilities: Any = None,
        trading_enabled: Any = None,
        budget: Any = None,
        run_profile: Any = None,
        output_contract: Any = None,
        source: Any = "user",
        agent_id: UUID | None = None,
        user_id: UUID | None = None,
        visibility: Any = "private",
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
            preset_subscriptions=preset_subscriptions,
            kind=kind,
            capabilities=capabilities,
            trading_enabled=trading_enabled,
            budget=budget,
            run_profile=run_profile,
            output_contract=output_contract,
            source=source,
            agent_id=agent_id,
            user_id=user_id,
            visibility=visibility,
            status=status,
            mandate_defaults=resolve_mandate_defaults(overrides),
        )
        if await self._repository.get(role.name) is not None:
            raise RoleNameConflict(f"角色 {role.name} 已存在", detail={"name": role.name})
        created = await self._repository.create(role)
        return ok(
            {
                "role": role_payload(
                    created, viewer_user_id=user_id, viewer_is_admin=False
                ),
                "warnings": warnings,
            },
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
        preset_subscriptions: Any = None,
        kind: Any = None,
        capabilities: Any = None,
        trading_enabled: Any = None,
        budget: Any = None,
        run_profile: Any = None,
        output_contract: Any = None,
        status: Any = None,
        visibility: Any = None,
        new_name: Any = None,
        actor_is_admin: bool = False,
        actor_user_id: UUID | None = None,
        actor_agent_id: UUID | None = None,
    ) -> ToolResult:
        existing = await self._repository.get(name)
        if existing is None or not _visible(
            existing, viewer_user_id=actor_user_id, viewer_is_admin=actor_is_admin
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        if not _owns(existing, actor_user_id=actor_user_id, actor_is_admin=actor_is_admin):
            raise Forbidden(
                "只能修改自己创建的角色（他人的角色只能看，预设角色只有管理员能改）",
                detail={"name": existing.name, "source": existing.source},
            )

        # 第二层闸门（D1）：agent 凭证不能改权限档案。REST 入口已拦（routes.py），
        # 这里再兜一次，防止未来新增调用方绕过路由直接调用例。owner/admin 的
        # actor_agent_id 为 None，不受影响；不传这三个字段（沿用原值）也放行。
        if actor_agent_id is not None and any(
            value is not None for value in (capabilities, kind, trading_enabled)
        ):
            raise Forbidden(
                "agent 不能修改角色的 capabilities / kind / trading_enabled",
                code="strategy.role.agent_profile_forbidden",
                detail={"name": existing.name},
            )

        # 只校验「这次真要改的字段」：没传的字段沿用原值，不做二次校验。
        # 例外：换 kind 时，没显式传的档案字段**重置成新类型的默认值**——否则
        # trading → research 会把 capabilities=["*"] / trading_enabled=true 带过去，
        # 角色标着研究却还能下单，闸门等于没装。
        target_kind = validate_kind(kind) if kind is not None else existing.kind
        kind_changed = target_kind != existing.kind

        def _carry(value: Any, current: Any) -> Any:
            if value is not None:
                return value
            return None if kind_changed else current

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
            preset_subscriptions=(
                preset_subscriptions
                if preset_subscriptions is not None
                else existing.preset_subscriptions
            ),
            kind=target_kind,
            capabilities=_carry(capabilities, existing.capabilities),
            trading_enabled=_carry(trading_enabled, existing.trading_enabled),
            budget=_carry(budget, existing.budget),
            run_profile=_carry(run_profile, existing.run_profile),
            output_contract=_carry(output_contract, existing.output_contract),
            source=existing.source,
            agent_id=existing.agent_id,
            user_id=existing.user_id,
            visibility=visibility if visibility is not None else existing.visibility,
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
            preset_subscriptions=role.preset_subscriptions,
            kind=role.kind,
            capabilities=role.capabilities,
            trading_enabled=role.trading_enabled,
            budget=role.budget,
            run_profile=role.run_profile,
            output_contract=role.output_contract,
            visibility=role.visibility,
            shared=role.shared,
            status=role.status,
        )
        return ok(
            {
                "role": role_payload(
                    updated,
                    viewer_user_id=actor_user_id,
                    viewer_is_admin=actor_is_admin,
                ),
                "warnings": warnings,
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class DeleteRole:
    """删角色：只允许删自己创建的（admin 可删任意），预设/他人角色不可删。"""

    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        name: str,
        *,
        actor_user_id: UUID | None = None,
        actor_is_admin: bool = False,
    ) -> ToolResult:
        existing = await self._repository.get(name)
        if existing is None or not _visible(
            existing, viewer_user_id=actor_user_id, viewer_is_admin=actor_is_admin
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        if not _owns(existing, actor_user_id=actor_user_id, actor_is_admin=actor_is_admin):
            raise Forbidden(
                "只能删除自己创建的角色（他人的角色只能看，预设角色只有管理员能删）",
                detail={"name": existing.name, "source": existing.source},
            )
        await self._repository.delete(existing.name)
        return ok(
            {"deleted": existing.name},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class SetRoleShared:
    """旧分享开关的兼容入口：本质上就是切换 `visibility` public/private。

    - 公开：其他登录用户可见、可选，但只有创建者能改/删；
    - 私有：只有创建者可见。
    预设角色本来就公共，分享对它们没有意义，统一按 422 `strategy.share.not_private`。
    """

    def __init__(self, repository: RoleRepositoryPort) -> None:
        self._repository = repository

    async def execute(
        self,
        name: str,
        *,
        shared: bool,
        actor_user_id: UUID | None = None,
        actor_is_admin: bool = False,
    ) -> ToolResult:
        existing = await self._repository.get(name)
        # 他人的私有角色按「不存在」处理，跟 GetRole/DeleteRole 一个口径。
        if existing is None or not _visible(
            existing, viewer_user_id=actor_user_id, viewer_is_admin=actor_is_admin
        ):
            raise RoleNotFound(f"角色 {name} 不存在", detail={"name": name})
        if existing.source == "preset":
            raise InvalidArgument(
                f"角色 {existing.name} 是预设角色，本来就对所有人可见，无需分享",
                code="strategy.share.not_private",
                detail={"name": existing.name, "source": existing.source},
            )
        if not _owns(existing, actor_user_id=actor_user_id, actor_is_admin=actor_is_admin):
            raise Forbidden(
                "只能分享自己创建的角色（别人分享出来的角色你只能看）",
                detail={"name": existing.name, "source": existing.source},
            )
        changed = (existing.visibility == "public") != shared
        role = await self._repository.set_shared(existing.name, shared) if changed else existing
        return ok(
            {
                "role": role_payload(
                    role,
                    viewer_user_id=actor_user_id,
                    viewer_is_admin=actor_is_admin,
                ),
                "changed": changed,
            },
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
    "role_payload",
]
