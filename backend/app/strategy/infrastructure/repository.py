"""strategy 域仓储实现：`playbook` / `role` 两张表的读写。

唯一约束冲突在这里转成领域异常（`PlaybookKeyConflict` / `RoleNameConflict`），
API 层只管把它们映射成 409；并发下的竞态也由数据库约束兜住，不靠「先查再插」。
"""

from __future__ import annotations

import builtins
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.strategy.domain.errors import (
    PlaybookKeyConflict,
    PlaybookNotFound,
    RoleNameConflict,
    RoleNotFound,
)
from app.strategy.domain.models import Playbook, PlaybookVersion, Role
from app.strategy.infrastructure.models import (
    PlaybookRow,
    PlaybookVersionRow,
    RoleRow,
)


def _to_playbook(row: PlaybookRow) -> Playbook:
    return Playbook(
        id=row.id,
        key=row.key,
        name=row.name,
        version=row.version,
        template=dict(row.template or {}),
        description=row.description,
        source=row.source,
        agent_id=row.agent_id,
        user_id=row.user_id,
        visibility=row.visibility,
        status=row.status,
        shared=bool(row.shared),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _to_version(row: PlaybookVersionRow) -> PlaybookVersion:
    return PlaybookVersion(
        id=row.id,
        playbook_key=row.playbook_key,
        version=row.version,
        name=row.name,
        template=dict(row.template or {}),
        description=row.description,
        change_reason=row.change_reason,
        effective_at=row.effective_at,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _synthetic_version(row: PlaybookRow) -> PlaybookVersion:
    """历史行没有快照时（如迁移前版本 / 种子插入）用当前行兜底出一份只读快照。"""
    return PlaybookVersion(
        playbook_key=row.key,
        version=row.version,
        name=row.name,
        template=dict(row.template or {}),
        description=row.description,
        change_reason=None,
        effective_at=row.updated_at,
        created_by=None,
        id=None,
        created_at=row.created_at,
    )


def _to_role(row: RoleRow) -> Role:
    return Role(
        id=row.id,
        name=row.name,
        mandate=dict(row.mandate or {}),
        allowed_playbooks=list(row.allowed_playbooks or []),
        forbidden=list(row.forbidden or []),
        style=row.style,
        horizon=row.horizon,
        brief=dict(row.brief) if row.brief else None,
        tags=list(row.tags or []),
        preset_subscriptions=list(row.preset_subscriptions or []),
        kind=row.kind,
        capabilities=list(row.capabilities or []),
        trading_enabled=bool(row.trading_enabled),
        budget=dict(row.budget or {}),
        run_profile=dict(row.run_profile or {}),
        output_contract=dict(row.output_contract or {}),
        seed_files=dict(row.seed_files or {}),
        seed_version=int(row.seed_version or 1),
        mentor_benchmark=dict(row.mentor_benchmark or {}),
        evaluation_contract=dict(row.evaluation_contract or {}),
        template_key=row.template_key,
        source=row.source,
        agent_id=row.agent_id,
        user_id=row.user_id,
        visibility=row.visibility,
        status=row.status,
        shared=bool(row.shared),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


class SqlPlaybookRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: UUID | None = None,
        include_private: bool = False,
    ) -> list[Playbook]:
        stmt = select(PlaybookRow).order_by(PlaybookRow.id)
        if status is not None:
            stmt = stmt.where(PlaybookRow.status == status)
        if source is not None:
            stmt = stmt.where(PlaybookRow.source == source)
        if not include_private:
            # 预设 + 公开 + 归属当前用户的私有；历史 user 行（user_id 为空）沿用公共基线，
            # 旧 shared 行也保底可见，避免升级后已有打法消失。
            visible = [
                PlaybookRow.source == "preset",
                PlaybookRow.visibility == "public",
                PlaybookRow.shared.is_(True),
                and_(PlaybookRow.source == "user", PlaybookRow.user_id.is_(None)),
            ]
            if visible_to_user_id is not None:
                visible.append(PlaybookRow.user_id == visible_to_user_id)
            stmt = stmt.where(or_(*visible))
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_playbook(row) for row in rows]

    async def get(self, key: str) -> Playbook | None:
        row = await self._session.scalar(select(PlaybookRow).where(PlaybookRow.key == key))
        return _to_playbook(row) if row is not None else None

    async def create(self, playbook: Playbook) -> Playbook:
        # 删除后重建同一 key：历史版本快照仍保留，新版本号接续历史最大值，
        # 否则会撞 `uq_playbook_version_key_version` 并丢掉旧版本的可追溯性。
        latest_version = await self._session.scalar(
            select(func.max(PlaybookVersionRow.version)).where(
                PlaybookVersionRow.playbook_key == playbook.key
            )
        )
        next_version = max(int(latest_version or 0) + 1, playbook.version)
        row = PlaybookRow(
            key=playbook.key,
            name=playbook.name,
            version=next_version,
            template=playbook.template,
            description=playbook.description,
            source=playbook.source,
            agent_id=playbook.agent_id,
            user_id=playbook.user_id,
            visibility=playbook.visibility,
            status=playbook.status,
            shared=playbook.shared,
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise PlaybookKeyConflict(
                f"打法 key {playbook.key} 已存在", detail={"key": playbook.key}
            ) from exc
        # 版本化打法账本：新建即 v1 快照（只追加，不原地覆盖）。
        self._session.add(
            PlaybookVersionRow(
                playbook_key=row.key,
                version=row.version,
                name=row.name,
                template=dict(row.template or {}),
                description=row.description,
                change_reason=None,
                created_by=playbook.source,
            )
        )
        await self._session.commit()
        await self._session.refresh(row)
        return _to_playbook(row)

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
    ) -> Playbook:
        row = await self._session.scalar(
            select(PlaybookRow).where(PlaybookRow.key == key).with_for_update()
        )
        if row is None:
            raise PlaybookNotFound(f"打法 {key} 已不存在", detail={"key": key})
        if template is not None:
            row.template = template
        if description is not None:
            row.description = description
        if name is not None:
            row.name = name
        if status is not None:
            row.status = status
        if visibility is not None:
            row.visibility = visibility
            row.shared = visibility == "public"
        row.version += 1
        # 每次修改都留一份新的版本快照（旧版本行不动），change_reason 记录为什么改。
        self._session.add(
            PlaybookVersionRow(
                playbook_key=row.key,
                version=row.version,
                name=row.name,
                template=dict(row.template or {}),
                description=row.description,
                change_reason=change_reason,
                created_by=created_by,
            )
        )
        await self._session.commit()
        await self._session.refresh(row)
        return _to_playbook(row)

    async def list_versions(self, key: str) -> builtins.list[PlaybookVersion]:
        """版本历史（新→旧）；没有快照行的历史行用当前行兜底一份只读快照。"""
        rows = (
            (
                await self._session.execute(
                    select(PlaybookVersionRow)
                    .where(PlaybookVersionRow.playbook_key == key)
                    .order_by(PlaybookVersionRow.version.desc())
                )
            )
            .scalars()
            .all()
        )
        if rows:
            return [_to_version(row) for row in rows]
        playbook_row = await self._session.scalar(select(PlaybookRow).where(PlaybookRow.key == key))
        return [_synthetic_version(playbook_row)] if playbook_row is not None else []

    async def get_version(self, key: str, version: int) -> PlaybookVersion | None:
        """取指定版本快照；无快照行的历史行仅在 version==当前版本时兜底。"""
        row = await self._session.scalar(
            select(PlaybookVersionRow).where(
                PlaybookVersionRow.playbook_key == key,
                PlaybookVersionRow.version == version,
            )
        )
        if row is not None:
            return _to_version(row)
        playbook_row = await self._session.scalar(select(PlaybookRow).where(PlaybookRow.key == key))
        if playbook_row is not None and playbook_row.version == version:
            return _synthetic_version(playbook_row)
        return None

    async def delete(self, key: str) -> None:
        row = await self._session.scalar(
            select(PlaybookRow).where(PlaybookRow.key == key).with_for_update()
        )
        if row is None:
            raise PlaybookNotFound(f"打法 {key} 已不存在", detail={"key": key})
        await self._session.delete(row)
        await self._session.commit()

    async def set_shared(self, key: str, shared: bool) -> Playbook:
        """旧分享开关：同时切换 `visibility`（public ⇔ shared=True），不碰 version。"""
        row = await self._session.scalar(
            select(PlaybookRow).where(PlaybookRow.key == key).with_for_update()
        )
        if row is None:
            raise PlaybookNotFound(f"打法 {key} 已不存在", detail={"key": key})
        row.shared = shared
        row.visibility = "public" if shared else "private"
        await self._session.commit()
        await self._session.refresh(row)
        return _to_playbook(row)


class SqlRoleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: UUID | None = None,
        include_private: bool = False,
    ) -> list[Role]:
        stmt = select(RoleRow).order_by(RoleRow.id)
        if status is not None:
            stmt = stmt.where(RoleRow.status == status)
        if source is not None:
            stmt = stmt.where(RoleRow.source == source)
        if not include_private:
            # 预设 + 公开 + 自己创建的私有；历史 user 行（user_id 为空）沿用公共基线，
            # 旧 shared 行也保底可见，避免升级后已有角色消失。
            visible = [
                RoleRow.source == "preset",
                RoleRow.visibility == "public",
                RoleRow.shared.is_(True),
                and_(RoleRow.source == "user", RoleRow.user_id.is_(None)),
            ]
            if visible_to_user_id is not None:
                visible.append(RoleRow.user_id == visible_to_user_id)
            stmt = stmt.where(or_(*visible))
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_to_role(row) for row in rows]

    async def get(self, name: str) -> Role | None:
        row = await self._session.scalar(select(RoleRow).where(RoleRow.name == name))
        return _to_role(row) if row is not None else None

    async def create(self, role: Role) -> Role:
        row = RoleRow(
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
            seed_files=role.seed_files,
            seed_version=role.seed_version,
            mentor_benchmark=role.mentor_benchmark,
            evaluation_contract=role.evaluation_contract,
            template_key=role.template_key,
            source=role.source,
            agent_id=role.agent_id,
            user_id=role.user_id,
            visibility=role.visibility,
            status=role.status,
            shared=role.shared,
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise RoleNameConflict(f"角色 {role.name} 已存在", detail={"name": role.name}) from exc
        await self._session.commit()
        await self._session.refresh(row)
        return _to_role(row)

    async def update(self, current_name: str, **fields: Any) -> Role:
        row = await self._session.scalar(
            select(RoleRow).where(RoleRow.name == current_name).with_for_update()
        )
        if row is None:
            raise RoleNotFound(f"角色 {current_name} 已不存在", detail={"name": current_name})
        for key, value in fields.items():
            if key == "brief":
                row.brief = value  # 允许显式 None 清空
            elif key == "template_key":
                row.template_key = value  # 允许显式 None 清空
            elif value is not None and hasattr(row, key):
                setattr(row, key, value)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise RoleNameConflict(
                f"角色 {fields.get('name', current_name)} 已存在",
                detail={"name": fields.get("name")},
            ) from exc
        await self._session.refresh(row)
        return _to_role(row)

    async def delete(self, name: str) -> None:
        row = await self._session.scalar(
            select(RoleRow).where(RoleRow.name == name).with_for_update()
        )
        if row is None:
            raise RoleNotFound(f"角色 {name} 已不存在", detail={"name": name})
        await self._session.delete(row)
        await self._session.commit()

    async def set_shared(self, name: str, shared: bool) -> Role:
        """旧分享开关：同时切换 `visibility`（public ⇔ shared=True）。"""
        row = await self._session.scalar(
            select(RoleRow).where(RoleRow.name == name).with_for_update()
        )
        if row is None:
            raise RoleNotFound(f"角色 {name} 已不存在", detail={"name": name})
        row.shared = shared
        row.visibility = "public" if shared else "private"
        await self._session.commit()
        await self._session.refresh(row)
        return _to_role(row)


__all__ = ["SqlPlaybookRepository", "SqlRoleRepository"]
