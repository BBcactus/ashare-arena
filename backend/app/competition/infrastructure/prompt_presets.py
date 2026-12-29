"""模板的 PostgreSQL 存储与原子版本检查。"""
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.competition.domain.prompt_presets import PromptPreset
from app.competition.infrastructure.models import ContestPromptPreset
from app.shared.kernel.time import now_utc


class SqlPromptPresetRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def list(self) -> list[PromptPreset]:
        rows = (await self.session.scalars(
            select(ContestPromptPreset).order_by(ContestPromptPreset.created_at, ContestPromptPreset.key)
        )).all()
        return [PromptPreset(row.key, row.name, row.text, row.version, row.updated_at) for row in rows]

    async def save(self, preset: PromptPreset, expected_version: int) -> bool:
        values = {"name": preset.name, "text": preset.text, "version": preset.version, "updated_at": now_utc()}
        if expected_version == 0:
            result = await self.session.execute(
                insert(ContestPromptPreset).values(key=preset.key, **values)
                .on_conflict_do_nothing()
                .returning(ContestPromptPreset.key)
            )
        else:
            result = await self.session.execute(
                update(ContestPromptPreset)
                .where(ContestPromptPreset.key == preset.key, ContestPromptPreset.version == expected_version)
                .values(**values)
                .returning(ContestPromptPreset.key)
            )
        return result.scalar_one_or_none() is not None

    async def delete(self, key: str, expected_version: int) -> bool:
        result = await self.session.execute(delete(ContestPromptPreset).where(
            ContestPromptPreset.key == key, ContestPromptPreset.version == expected_version
        ).returning(ContestPromptPreset.key))
        return result.scalar_one_or_none() is not None
