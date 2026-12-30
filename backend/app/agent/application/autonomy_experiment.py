"""自主化 A/B 实验分组与 effective flags（Phase 5）。

设计约定：
- `control` 复刻旧机制：`autonomy_promise_gate_enabled=True` 且
  `autonomy_contest_prescriptions_enabled=True`；
- `treatment` 使用 Phase 1 新默认：两个开关都 False；
- 未分配（或已 rollback / inactive）的 agent 使用全局 `settings` 默认值。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.infrastructure.models import AutonomyExperimentAssignment
from app.core.config import settings as app_settings
from app.shared.kernel.errors import InvalidArgument

logger = logging.getLogger(__name__)

DEFAULT_EXPERIMENT_KEY = "autonomy_v1"
ARMS = ("control", "treatment")
ARM_UNASSIGNED = "unassigned"


@dataclass(frozen=True, slots=True)
class EffectiveFlags:
    """某个 agent 在当前实验分组下实际生效的平台机制开关。"""

    promise_gate_enabled: bool
    contest_prescriptions_enabled: bool
    arm: str = ARM_UNASSIGNED


def _normalize_experiment_key(experiment_key: str) -> str:
    key = (experiment_key or "").strip()
    if not key:
        raise InvalidArgument("experiment_key 不能为空", code="experiment.key_invalid")
    if len(key) > 120:
        raise InvalidArgument(
            "experiment_key 过长（上限 120）", code="experiment.key_invalid"
        )
    return key


def _normalize_agent_id(value: Any) -> UUID:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InvalidArgument(
            "agent_id 不是合法 UUID",
            code="experiment.agent_id_invalid",
            detail={"agent_id": str(value)},
        ) from exc


def _global_flag(settings_obj: Any, name: str) -> bool:
    return bool(getattr(settings_obj, name, False))


async def resolve_autonomy_flags(
    session: Any,
    agent_id: UUID | str | None,
    settings: Any | None = None,
    *,
    experiment_key: str = DEFAULT_EXPERIMENT_KEY,
) -> EffectiveFlags:
    """解析 agent 的 effective flags：active assignment 优先，否则回退全局默认。

    `session` 允许为 None（旧单元测试直接调用 `_check_unclosed_promises(None, ...)`），
    此时按全局 settings 返回 unassigned，不访问数据库。
    """
    settings_obj = settings if settings is not None else app_settings
    base_pg = _global_flag(settings_obj, "autonomy_promise_gate_enabled")
    base_cp = _global_flag(settings_obj, "autonomy_contest_prescriptions_enabled")
    if session is None or agent_id is None:
        return EffectiveFlags(base_pg, base_cp, ARM_UNASSIGNED)
    try:
        aid = _normalize_agent_id(agent_id)
        row = await session.scalar(
            select(AutonomyExperimentAssignment)
            .where(
                AutonomyExperimentAssignment.experiment_key
                == _normalize_experiment_key(experiment_key),
                AutonomyExperimentAssignment.agent_id == aid,
                AutonomyExperimentAssignment.status == "active",
            )
            .order_by(AutonomyExperimentAssignment.id.desc())
            .limit(1)
        )
    except Exception:  # 分组查询失败不能让 prompt/wake_done 崩掉
        logger.warning(
            "resolve autonomy experiment assignment failed agent=%s", agent_id, exc_info=True
        )
        return EffectiveFlags(base_pg, base_cp, ARM_UNASSIGNED)
    if row is None:
        return EffectiveFlags(base_pg, base_cp, ARM_UNASSIGNED)
    if row.arm == "control":
        return EffectiveFlags(True, True, "control")
    if row.arm == "treatment":
        return EffectiveFlags(False, False, "treatment")
    return EffectiveFlags(base_pg, base_cp, ARM_UNASSIGNED)


def _normalize_assignment_items(
    assignments: Mapping[Any, Any] | Iterable[Any],
) -> list[tuple[UUID, str, str | None]]:
    items: list[tuple[UUID, str, str | None]] = []
    if isinstance(assignments, Mapping):
        source: Iterable[Any] = assignments.items()
    else:
        source = assignments
    for entry in source:
        if isinstance(assignments, Mapping):
            raw_id, raw_arm = entry  # type: ignore[misc]
            raw_notes = None
        elif isinstance(entry, Mapping):
            raw_id = entry.get("agent_id")
            raw_arm = entry.get("arm")
            raw_notes = entry.get("notes")
        elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
            raw_id, raw_arm = entry[0], entry[1]
            raw_notes = entry[2] if len(entry) >= 3 else None
        else:
            raise InvalidArgument(
                "assignments 每项须为 {agent_id, arm} 或 (agent_id, arm)",
                code="experiment.assignments_invalid",
            )
        arm = str(raw_arm or "").strip().lower()
        if arm not in ARMS:
            raise InvalidArgument(
                "arm 只能是 control 或 treatment",
                code="experiment.arm_invalid",
                detail={"agent_id": str(raw_id), "arm": raw_arm},
            )
        notes = None if raw_notes is None else str(raw_notes).strip()[:500]
        items.append((_normalize_agent_id(raw_id), arm, notes))
    if not items:
        raise InvalidArgument(
            "assignments 不能为空", code="experiment.assignments_invalid"
        )
    # 同一请求内后项覆盖前项，避免 VALUES 中重复唯一键
    deduped: dict[UUID, tuple[UUID, str, str | None]] = {}
    for aid, arm, notes in items:
        deduped[aid] = (aid, arm, notes)
    return list(deduped.values())


def _assignment_row(row: AutonomyExperimentAssignment) -> dict[str, Any]:
    return {
        "id": row.id,
        "experiment_key": row.experiment_key,
        "agent_id": str(row.agent_id),
        "arm": row.arm,
        "status": row.status,
        "assigned_at": row.assigned_at.isoformat() if isinstance(row.assigned_at, datetime) else row.assigned_at,
        "assigned_by": row.assigned_by,
        "notes": row.notes,
        "created_at": row.created_at.isoformat() if isinstance(row.created_at, datetime) else row.created_at,
        "updated_at": row.updated_at.isoformat() if isinstance(row.updated_at, datetime) else row.updated_at,
    }


async def assign_experiment(
    session: AsyncSession,
    experiment_key: str,
    assignments: Mapping[Any, Any] | Iterable[Any],
    assigned_by: str,
    *,
    notes: str = "",
) -> list[dict[str, Any]]:
    """幂等 upsert 分组：同 key+agent 再分配只更新 arm/status/assigned_by/notes。"""
    key = _normalize_experiment_key(experiment_key)
    actor = (assigned_by or "").strip()[:120]
    if not actor:
        raise InvalidArgument("assigned_by 不能为空", code="experiment.actor_invalid")
    items = _normalize_assignment_items(assignments)
    default_notes = (notes or "").strip()[:500]
    rows = [
        {
            "experiment_key": key,
            "agent_id": aid,
            "arm": arm,
            "status": "active",
            "assigned_by": actor,
            "notes": item_notes if item_notes is not None else default_notes,
        }
        for aid, arm, item_notes in items
    ]
    insert_stmt = pg_insert(AutonomyExperimentAssignment).values(rows)
    stmt = insert_stmt.on_conflict_do_update(
        constraint="uq_autonomy_experiment_assignment_key_agent",
        set_={
            "arm": insert_stmt.excluded.arm,
            "status": "active",
            "assigned_at": func.now(),
            "assigned_by": insert_stmt.excluded.assigned_by,
            "notes": insert_stmt.excluded.notes,
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)
    await session.flush()
    ids = [aid for aid, _, _ in items]
    result = await session.scalars(
        select(AutonomyExperimentAssignment)
        .where(
            AutonomyExperimentAssignment.experiment_key == key,
            AutonomyExperimentAssignment.agent_id.in_(ids),
        )
        .order_by(AutonomyExperimentAssignment.agent_id.asc())
    )
    return [_assignment_row(row) for row in result]


async def rollback_experiment(
    session: AsyncSession,
    experiment_key: str,
    *,
    agent_ids: Iterable[Any] | None = None,
    assigned_by: str = "",
) -> dict[str, Any]:
    """停用当前生效的分组，使其回退到全局 settings 默认。"""
    key = _normalize_experiment_key(experiment_key)
    stmt = update(AutonomyExperimentAssignment).where(
        AutonomyExperimentAssignment.experiment_key == key,
        AutonomyExperimentAssignment.status == "active",
    )
    if agent_ids is not None:
        ids = [_normalize_agent_id(item) for item in agent_ids]
        if not ids:
            return {"experiment_key": key, "deactivated": 0}
        stmt = stmt.where(AutonomyExperimentAssignment.agent_id.in_(ids))
    stmt = stmt.values(status="inactive", updated_at=func.now())
    result = await session.execute(stmt)
    await session.flush()
    return {
        "experiment_key": key,
        "deactivated": int(result.rowcount or 0),
        "rolled_back_by": (assigned_by or "").strip()[:120],
    }


async def list_assignments(
    session: AsyncSession,
    experiment_key: str = DEFAULT_EXPERIMENT_KEY,
    *,
    include_inactive: bool = False,
) -> list[dict[str, Any]]:
    key = _normalize_experiment_key(experiment_key)
    stmt = select(AutonomyExperimentAssignment).where(
        AutonomyExperimentAssignment.experiment_key == key
    )
    if not include_inactive:
        stmt = stmt.where(AutonomyExperimentAssignment.status == "active")
    stmt = stmt.order_by(
        AutonomyExperimentAssignment.arm.asc(),
        AutonomyExperimentAssignment.agent_id.asc(),
    )
    rows = await session.scalars(stmt)
    return [_assignment_row(row) for row in rows]


async def get_agent_assignment(
    session: AsyncSession,
    agent_id: UUID | str,
    experiment_key: str = DEFAULT_EXPERIMENT_KEY,
) -> dict[str, Any] | None:
    """返回 agent 在当前实验的最新记录（含 inactive），用于 owner/agent 只读状态。"""
    try:
        aid = _normalize_agent_id(agent_id)
        key = _normalize_experiment_key(experiment_key)
    except InvalidArgument:
        return None
    row = await session.scalar(
        select(AutonomyExperimentAssignment)
        .where(
            AutonomyExperimentAssignment.experiment_key == key,
            AutonomyExperimentAssignment.agent_id == aid,
        )
        .order_by(AutonomyExperimentAssignment.id.desc())
        .limit(1)
    )
    return _assignment_row(row) if row is not None else None
