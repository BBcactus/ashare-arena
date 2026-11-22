"""strategy 预设种子单测：9 打法 + 4 角色的口径，以及 `ON CONFLICT DO NOTHING` 幂等。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from sqlalchemy.dialects import postgresql

from app.strategy.domain.models import (
    BRIEF_SECTIONS,
    PRESET_PLAYBOOK_KEYS,
    normalize_mandate,
    validate_brief,
    validate_template,
)
from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES, seed_presets

BACKEND_ROOT = Path(__file__).resolve().parents[1]
BRIEF_FIX_MIGRATION = BACKEND_ROOT / "alembic/versions/20261130_brief_fix.py"

EXPECTED_NAMES = {
    "daban": "打板",
    "jieli": "接力",
    "erjin3": "二进三",
    "shouyin": "首阴低吸",
    "shouban": "首板",
    "ma5_pullback": "5日线回踩",
    "trend_follow": "趋势跟随",
    "low_absorb": "低吸",
    "sector_rotate": "板块轮动",
}

EXPECTED_ROLES = {
    "稳健打板手": ["daban", "shouban"],
    "接力选手": ["jieli", "erjin3"],
    "低吸潜伏": ["shouyin", "low_absorb", "ma5_pullback"],
    "趋势跟随": ["trend_follow", "sector_rotate"],
}


class FakeSession:
    """只记录 SQL 与 commit，不连库：幂等性由 `ON CONFLICT DO NOTHING` 保证。"""

    def __init__(self) -> None:
        self.statements: list[Any] = []
        self.commits = 0

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    async def commit(self) -> None:
        self.commits += 1


def test_preset_playbooks_match_glossary_keys_and_names() -> None:
    assert [item["key"] for item in PRESET_PLAYBOOKS] == list(PRESET_PLAYBOOK_KEYS)
    assert {item["key"]: item["name"] for item in PRESET_PLAYBOOKS} == EXPECTED_NAMES


def test_preset_playbooks_are_executable_templates() -> None:
    for item in PRESET_PLAYBOOKS:
        template = validate_template(item["template"])
        assert template["mode"] == item["key"]
        assert template["stop_loss_pct"] < 0
        assert 0 < template["sizing_pct"] <= 100
        assert item["source"] == "preset"
        assert item["status"] == "active"
        assert item["version"] == 1


def test_preset_roles_have_valid_mandate_and_allowed_playbooks() -> None:
    assert {item["name"]: item["allowed_playbooks"] for item in PRESET_ROLES} == EXPECTED_ROLES
    for item in PRESET_ROLES:
        mandate = normalize_mandate(item["mandate"])
        assert mandate["capital"] == 100000
        assert set(item["allowed_playbooks"]) <= set(PRESET_PLAYBOOK_KEYS)
        assert item["source"] == "preset"


def test_preset_roles_have_full_brief() -> None:
    """4 个默认角色都带 5 区块长文本说明（brief 只属于角色，键固定）。"""
    for item in PRESET_ROLES:
        brief = validate_brief(item.get("brief"))
        assert brief is not None, f"{item['name']} 缺 brief"
        assert tuple(brief) == BRIEF_SECTIONS
        assert all(text.strip() for text in brief.values())


def test_brief_fix_migration_backfills_same_brief_as_seed() -> None:
    """迁移回填值与 seed.py 同源：两处漂移会让新库/老库角色说明不一致。"""
    spec = importlib.util.spec_from_file_location("brief_fix", BRIEF_FIX_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    seeded = {item["name"]: validate_brief(item.get("brief")) for item in PRESET_ROLES}
    assert module.PRESET_ROLE_BRIEFS == seeded


async def test_seed_presets_is_idempotent() -> None:
    session = FakeSession()
    await seed_presets(session)
    first = [_sql(statement) for statement in session.statements]
    await seed_presets(session)

    assert session.commits == 2
    assert len(session.statements) == 4
    assert [_sql(statement) for statement in session.statements[2:]] == first
    assert "ON CONFLICT (key) DO NOTHING" in first[0]
    assert "ON CONFLICT (name) DO NOTHING" in first[1]
    # 同一次 seed 内不重复插入（9 个 key 各自一次）
    assert first[0].count("%(key_m") == 9


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))
