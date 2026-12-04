"""模板管理独立于赛事快照；显式版本防止覆盖其它管理员的修改。"""
from __future__ import annotations

from app.competition.domain.contest_prompt import CONTEST_PROMPT_PRESETS, preset_list
from app.competition.domain.prompt_presets import PromptPreset, PromptPresetRepositoryPort
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import now_utc, to_beijing_iso


def preset_payload(preset: PromptPreset) -> dict:
    builtin = CONTEST_PROMPT_PRESETS.get(preset.key)
    return {
        "key": preset.key, "name": preset.name, "text": preset.text,
        "version": preset.version, "builtin": preset.key in CONTEST_PROMPT_PRESETS,
        "customized": not builtin or preset.name != builtin["name"] or preset.text != builtin["text"],
        "updated_at": to_beijing_iso(preset.updated_at),
    }


class ListPromptPresets:
    def __init__(self, repo: PromptPresetRepositoryPort):
        self.repo = repo

    async def execute(self) -> list[dict]:
        items = {
            item["key"]: {**item, "version": 0, "builtin": True, "customized": False,
                          "updated_at": None}
            for item in preset_list()
        }
        for preset in await self.repo.list():
            items[preset.key] = preset_payload(preset)
        return list(items.values())


class SavePromptPreset:
    def __init__(self, repo: PromptPresetRepositoryPort):
        self.repo = repo

    async def execute(self, *, key: str, name: str, text: str, expected_version: int) -> dict:
        if not name.strip() or not text.strip():
            raise InvalidArgument("模板名称和正文不能为空", code="contest.preset_empty")
        preset = PromptPreset(key, name.strip(), text, expected_version + 1, now_utc())
        if not await self.repo.save(preset, expected_version):
            raise Conflict("模板已被修改，请刷新后重试", code="contest.preset_conflict")
        return preset_payload(preset)


class DeletePromptPreset:
    def __init__(self, repo: PromptPresetRepositoryPort):
        self.repo = repo

    async def execute(self, *, key: str, expected_version: int) -> dict:
        builtin = CONTEST_PROMPT_PRESETS.get(key)
        # 恢复内置模板也递增版本，避免删除重建后旧编辑页的版本号再次命中。
        if builtin:
            changed = await self.repo.save(
                PromptPreset(key, builtin["name"], builtin["text"], expected_version + 1),
                expected_version,
            )
        else:
            changed = await self.repo.delete(key, expected_version)
        if not changed:
            raise Conflict("模板已被修改或删除，请刷新后重试", code="contest.preset_conflict")
        return {"key": key, "restored_default": key in CONTEST_PROMPT_PRESETS}
