"""交易侧读 agent 纪律/习惯（`memory/disciplines/*.md`）的只读适配器。

跨域只读用 `table()` 最小列投影，不 import agent 的 ORM；解析与生效规则复用
agent 域的纯函数（`load_discipline_items` / `effective_disciplines`），按场景
（选股/买入）直取 active、已确认、无反例、未过期、未被替代且 scenes 命中的记录。

习惯只是**检查/提醒**：结果随选股/下单审计记录，不阻断交易；真正的硬约束仍由
`trade_rule` 闸门（`require_limit_up_within`）执行。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from uuid import UUID

from sqlalchemy import Uuid, column, select, table
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.domain.discipline import (
    KIND_ACTIVE_CONSTRAINT,
    KIND_CHECK_HABIT,
    KIND_CORE_REMINDER,
    KIND_REVIEW_SUGGESTION,
    SCENE_BUY,
    SCENE_SCREEN,
    effective_disciplines,
    load_discipline_items,
)
from app.shared.infra.columns import TEXT
from app.shared.infra.db import session_scope
from app.shared.kernel.time import now_cn
from app.trading.domain.ports import SceneCheckHabit, SceneMemorySnapshot

_MEMORY_FILE = table(
    "agent_memory_file",
    column("agent_id", Uuid),
    column("path", TEXT),
    column("content", TEXT),
)


class SqlSceneMemoryReader:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def load_scene(
        self,
        agent_id: UUID,
        scene: str,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot:
        stmt = select(_MEMORY_FILE.c.path, _MEMORY_FILE.c.content).where(
            _MEMORY_FILE.c.agent_id == agent_id,
            _MEMORY_FILE.c.path.like("memory/disciplines/%"),
        )
        rows = (await self.session.execute(stmt)).all()
        items = load_discipline_items(
            [{"path": row.path, "content": row.content} for row in rows]
        )
        day = today or now_cn().date()
        scope_context = {"agent": str(agent_id), **dict(scope or {})}
        effective = effective_disciplines(
            items, scene=scene, today=day, scope=scope_context
        )
        reminders: list[str] = []
        reminders_detail: list[dict[str, object]] = []
        habits: list[SceneCheckHabit] = []
        suggestions: list[str] = []
        suggestions_detail: list[dict[str, object]] = []
        constraints: list[dict[str, object]] = []
        item_ids: list[str] = []

        def _detail(item) -> dict[str, object]:
            return {
                "item_id": item.id,
                "title": item.title,
                "reason": item.reason,
                "category": item.category,
                "source": item.source,
                "source_ref": item.source_ref,
                "confirmation_level": item.confirmation_level,
                "confidence": item.confidence,
                "invalid_when": item.invalid_when,
            }

        for item in effective:
            item_ids.append(item.id)
            if item.kind == KIND_CORE_REMINDER:
                reminders.append(item.title)
                reminders_detail.append(_detail(item))
            elif item.kind == KIND_REVIEW_SUGGESTION:
                suggestions.append(item.title)
                suggestions_detail.append(_detail(item))
            elif item.kind == KIND_CHECK_HABIT and item.check:
                habits.append(
                    SceneCheckHabit(
                        item_id=item.id,
                        title=item.title,
                        check=item.check,
                        check_params=dict(item.check_params),
                    )
                )
            elif item.kind == KIND_CHECK_HABIT:
                # 没勾选机械检查的 check_habit 仍是用户确认的习惯文本，按提醒透出，
                # 否则 API 接受保存却在选股/买入回包里静默消失。
                reminders.append(item.title)
                reminders_detail.append(_detail(item))
            elif item.kind == KIND_ACTIVE_CONSTRAINT:
                constraints.append(
                    {"item_id": item.id, "title": item.title, "rule_id": item.rule_id}
                )
        return SceneMemorySnapshot(
            reminders=tuple(reminders),
            check_habits=tuple(habits),
            suggestions=tuple(suggestions),
            constraints=tuple(constraints),
            reminders_detail=tuple(reminders_detail),
            suggestions_detail=tuple(suggestions_detail),
            item_ids=tuple(item_ids),
        )

    async def load_buy_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot:
        return await self.load_scene(agent_id, SCENE_BUY, today, scope=scope)

    async def load_screen_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot:
        return await self.load_scene(agent_id, SCENE_SCREEN, today, scope=scope)


class SqlSceneMemorySessionReader:
    """选股/下单链路使用独立短会话读取，不依赖调用方 repo 的 session 生命周期。"""

    async def load_buy_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot:
        async with session_scope() as session:
            return await SqlSceneMemoryReader(session).load_buy_scene(
                agent_id, today, scope=scope
            )

    async def load_screen_scene(
        self,
        agent_id: UUID,
        today: date | None = None,
        *,
        scope: Mapping[str, str] | None = None,
    ) -> SceneMemorySnapshot:
        async with session_scope() as session:
            return await SqlSceneMemoryReader(session).load_screen_scene(
                agent_id, today, scope=scope
            )
