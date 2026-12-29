"""可管理的比赛提示词模板；内置模板保留为恢复默认值。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class PromptPreset:
    key: str
    name: str
    text: str
    version: int
    updated_at: datetime | None = None


class PromptPresetRepositoryPort(Protocol):
    async def list(self) -> list[PromptPreset]: ...
    async def save(self, preset: PromptPreset, expected_version: int) -> bool: ...
    async def delete(self, key: str, expected_version: int) -> bool: ...
