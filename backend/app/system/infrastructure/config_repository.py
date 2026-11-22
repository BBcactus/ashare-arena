"""配置表 + 审计链的 SQLAlchemy 适配器（实现 `ConfigRepositoryPort`）。

`config` 表一行一个 `(key, scope)`（唯一约束在迁移里）；历史不另建表——直接读
`audit_log` 里 `action=config.update` 的 append-only 链，版本号就是审计行 id。
这样「每次变更写审计」与「按版本回滚」共用同一份事实，不会出现两套账。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.models import AuditLog, ConfigEntry
from app.shared.kernel.time import to_utc
from app.system.domain.config import (
    AUDIT_ACTION,
    AUDIT_SUBJECT_TYPE,
    ConfigVersion,
    infer_value_type,
)
from app.system.domain.config import (
    ConfigEntry as ConfigEntryEntity,
)


def _entry(row: ConfigEntry) -> ConfigEntryEntity:
    return ConfigEntryEntity(
        key=row.key,
        scope=row.scope,
        value=row.value,
        value_type=row.value_type or infer_value_type(row.value),
        description=row.description,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _version(row: AuditLog) -> ConfigVersion:
    detail: dict[str, Any] = row.detail or {}
    return ConfigVersion(
        version=row.id,
        key=str(detail.get("key") or row.subject_id or ""),
        scope=str(detail.get("scope") or ""),
        old_value=detail.get("old"),
        new_value=detail.get("new"),
        value_type=detail.get("value_type"),
        description=detail.get("description"),
        reason=detail.get("reason"),
        actor_id=row.actor_id,
        actor_type=row.actor_type,
        created_at=row.created_at,
        rollback_from=detail.get("rollback_from"),
    )


class SqlConfigRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_entries(self, group: str | None) -> list[ConfigEntryEntity]:
        stmt = select(ConfigEntry).order_by(ConfigEntry.key, ConfigEntry.scope)
        if group:
            stmt = stmt.where(ConfigEntry.key.like(f"{group}.%"))
        rows = (await self.session.execute(stmt)).scalars()
        return [_entry(row) for row in rows]

    async def list_groups(self) -> list[str]:
        keys = (await self.session.execute(select(ConfigEntry.key))).scalars()
        return sorted({key.split(".", 1)[0] for key in keys})

    async def get_entry(self, key: str, scope: str) -> ConfigEntryEntity | None:
        row = (
            await self.session.execute(
                select(ConfigEntry).where(
                    ConfigEntry.key == key, ConfigEntry.scope == scope
                )
            )
        ).scalar_one_or_none()
        return _entry(row) if row is not None else None

    async def upsert(
        self, entry: ConfigEntryEntity, *, by: str, now: datetime
    ) -> ConfigEntryEntity:
        stmt = (
            pg_insert(ConfigEntry)
            .values(
                key=entry.key,
                scope=entry.scope,
                value=entry.value,
                value_type=entry.value_type,
                description=entry.description,
                updated_by=by,
                updated_at=to_utc(now),
            )
            .on_conflict_do_update(
                index_elements=[ConfigEntry.key, ConfigEntry.scope],
                set_={
                    "value": entry.value,
                    "value_type": entry.value_type,
                    "description": entry.description,
                    "updated_by": by,
                    "updated_at": to_utc(now),
                },
            )
            .returning(ConfigEntry)
        )
        row = (await self.session.execute(stmt)).scalar_one()
        return _entry(row)

    async def list_history(
        self, key: str, scope: str, *, limit: int
    ) -> list[ConfigVersion]:
        stmt = (
            select(AuditLog)
            .where(
                AuditLog.action == AUDIT_ACTION,
                AuditLog.subject_type == AUDIT_SUBJECT_TYPE,
                AuditLog.subject_id == key,
                AuditLog.detail["scope"].astext == scope,
            )
            .order_by(AuditLog.id.desc())
            .limit(limit)
        )
        rows = (await self.session.execute(stmt)).scalars()
        return [_version(row) for row in rows]

    async def get_version(self, version_id: int) -> ConfigVersion | None:
        row = await self.session.get(AuditLog, version_id)
        if (
            row is None
            or row.action != AUDIT_ACTION
            or row.subject_type != AUDIT_SUBJECT_TYPE
        ):
            return None
        return _version(row)

    async def add_audit(self, record: AuditRecord) -> None:
        await audit_record(self.session, record)

    async def commit(self) -> None:
        await self.session.commit()
