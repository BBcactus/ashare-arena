"""配置服务用例（`docs/config-and-decoupling.md` §六「统一入口」）。

后台配置中心是**唯一**写入口：读走同一套用例（列表 / 历史），写走乐观锁 + 审计。
不各自 `SELECT config`、不各自读环境变量——配置的分层合并与校验都收在这里，
将来 agent / role / env 级覆盖接到同一处即可，不改造调用方。

领域里只放实体与口径，`ConfigRepositoryPort` 由 infrastructure 实现；本层不碰 SQLAlchemy。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol

from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, now_utc
from app.system.domain.config import (
    AUDIT_ACTION,
    AUDIT_SUBJECT_TYPE,
    HARDCODED_CLASSES,
    MAX_REASON_LENGTH,
    RESERVED_KEYS,
    ConfigEntry,
    ConfigVersion,
    group_of,
    is_reserved,
    validate_group,
    validate_key,
    validate_scope,
    validate_value,
    values_equal,
)

MAX_HISTORY_LIMIT = 200
DEFAULT_HISTORY_LIMIT = 50


class ConfigRepositoryPort(Protocol):
    """配置表 + 审计链的读写端口（infrastructure 实现）。"""

    async def list_entries(self, group: str | None) -> list[ConfigEntry]: ...

    async def list_groups(self) -> list[str]: ...

    async def get_entry(self, key: str, scope: str) -> ConfigEntry | None: ...

    async def upsert(
        self, entry: ConfigEntry, *, by: str, now: datetime
    ) -> ConfigEntry: ...

    async def list_history(
        self, key: str, scope: str, *, limit: int
    ) -> list[ConfigVersion]: ...

    async def get_version(self, version_id: int) -> ConfigVersion | None: ...

    async def add_audit(self, record: AuditRecord) -> None: ...

    async def commit(self) -> None: ...


def _clean_reason(reason: str | None) -> str | None:
    text = (reason or "").strip()
    if not text:
        return None
    if len(text) > MAX_REASON_LENGTH:
        raise InvalidArgument(
            f"原因最多 {MAX_REASON_LENGTH} 字", code="config.reason_too_long"
        )
    return text


def _clean_description(description: str | None) -> str | None:
    text = (description or "").strip()
    return text or None


def _ensure_editable(key: str) -> None:
    if is_reserved(key):
        raise Forbidden(
            RESERVED_KEYS[key],
            detail={"key": key, "reason": "reserved_key"},
        )


def _assert_optimistic_lock(
    current: ConfigEntry | None, old_value: Any, *, key: str, scope: str
) -> None:
    """`old_value` 是编辑者看到的旧值（`None` 表示「当时不存在」）。

    值本身不允许为空，所以 `None` 无歧义。不一致 → 409，前端刷新后重试。
    """
    if current is None:
        if old_value is not None:
            raise Conflict(
                "配置已被他人创建，请刷新后重试",
                detail={"key": key, "scope": scope, "current": None},
            )
        return
    if old_value is None or not values_equal(old_value, current.value):
        raise Conflict(
            "配置已被他人修改，请刷新后重试",
            detail={
                "key": key,
                "scope": scope,
                "current": current.value,
                "current_value_type": current.value_type,
            },
        )


class ListConfig:
    """配置列表（+ 分组 + ②③类只读说明）。"""

    def __init__(self, repo: ConfigRepositoryPort) -> None:
        self._repo = repo

    async def execute(self, *, group: str | None = None) -> dict[str, Any]:
        wanted = validate_group(group) if group else None
        entries = await self._repo.list_entries(wanted)
        groups = await self._repo.list_groups()
        return {
            "items": [entry.to_payload() for entry in entries],
            "groups": groups,
            "hardcoded": [dict(item) for item in HARDCODED_CLASSES],
            "as_of": now_cn().isoformat(),
        }


class SetConfig:
    """编辑一行配置：校验 → 乐观锁 → 落库 → 写审计。"""

    def __init__(self, repo: ConfigRepositoryPort) -> None:
        self._repo = repo

    async def execute(
        self,
        key: str,
        *,
        scope: str,
        value: Any,
        value_type: str,
        description: str | None,
        old_value: Any,
        reason: str | None,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        validate_key(key)
        validate_scope(scope)
        _ensure_editable(key)
        validate_value(value, value_type)
        clean_reason = _clean_reason(reason)
        clean_description = _clean_description(description)

        current = await self._repo.get_entry(key, scope)
        _assert_optimistic_lock(current, old_value, key=key, scope=scope)

        now = now_utc()
        saved = await self._repo.upsert(
            ConfigEntry(
                key=key,
                scope=scope,
                value=value,
                value_type=value_type,
                description=clean_description,
                updated_by=actor_name,
                updated_at=now,
            ),
            by=actor_name,
            now=now,
        )
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=key,
                result="success",
                detail={
                    "key": key,
                    "scope": scope,
                    "old": current.value if current is not None else None,
                    "new": value,
                    "value_type": value_type,
                    "description": clean_description,
                    "reason": clean_reason,
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return saved.to_payload()


class ConfigHistory:
    """某行配置的版本历史（append-only 审计链，新的在前）。"""

    def __init__(self, repo: ConfigRepositoryPort) -> None:
        self._repo = repo

    async def execute(
        self, key: str, *, scope: str, limit: int = DEFAULT_HISTORY_LIMIT
    ) -> dict[str, Any]:
        validate_key(key)
        validate_scope(scope)
        safe_limit = min(max(1, int(limit)), MAX_HISTORY_LIMIT)
        versions = await self._repo.list_history(key, scope, limit=safe_limit)
        return {
            "key": key,
            "scope": scope,
            "items": [version.to_payload() for version in versions],
        }


class RollbackConfig:
    """把配置回滚到某个历史版本；回滚本身也写一条新审计（不删历史）。"""

    def __init__(self, repo: ConfigRepositoryPort) -> None:
        self._repo = repo

    async def execute(
        self,
        key: str,
        *,
        scope: str,
        version_id: int,
        old_value: Any,
        reason: str,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        validate_key(key)
        validate_scope(scope)
        _ensure_editable(key)
        clean_reason = _clean_reason(reason)
        if clean_reason is None:
            raise InvalidArgument("回滚必须填写原因", code="config.reason_required")

        version = await self._repo.get_version(version_id)
        if version is None or version.key != key or version.scope != scope:
            raise NotFound(
                "版本不存在或不属于该配置",
                detail={"key": key, "scope": scope, "version": version_id},
            )

        current = await self._repo.get_entry(key, scope)
        _assert_optimistic_lock(current, old_value, key=key, scope=scope)

        value_type = version.value_type or "json"
        validate_value(version.new_value, value_type)

        now = now_utc()
        saved = await self._repo.upsert(
            ConfigEntry(
                key=key,
                scope=scope,
                value=version.new_value,
                value_type=value_type,
                description=version.description,
                updated_by=actor_name,
                updated_at=now,
            ),
            by=actor_name,
            now=now,
        )
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=key,
                result="success",
                detail={
                    "key": key,
                    "scope": scope,
                    "old": current.value if current is not None else None,
                    "new": version.new_value,
                    "value_type": value_type,
                    "description": version.description,
                    "reason": clean_reason,
                    "rollback_from": version_id,
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return saved.to_payload()


def group_of_key(key: str) -> str:
    """给 API 层复用：从路径键取分组（非法键会抛 `InvalidArgument`）。"""
    return group_of(validate_key(key))
