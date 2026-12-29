"""strategy 预设种子单测：9 打法 + 20 角色的口径，以及 `ON CONFLICT DO NOTHING` 幂等。"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from sqlalchemy.dialects import postgresql

from app.strategy.domain.models import (
    BRIEF_SECTIONS,
    MANDATE_FIELDS,
    PRESET_PLAYBOOK_KEYS,
    normalize_mandate,
    validate_brief,
    validate_tags,
    validate_template,
)
from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES, seed_presets

BACKEND_ROOT = Path(__file__).resolve().parents[1]
BRIEF_FIX_MIGRATION = BACKEND_ROOT / "alembic/versions/20261130_brief_fix.py"
PRESET_ROLES_16_MIGRATION = BACKEND_ROOT / "alembic/versions/20261130_preset_roles_16.py"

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

#: 4 个基础角色（迁移 `20261130_preset_roles_16` 回填 tags 的那批）。
BASE_ROLE_TAGS = {
    "稳健打板手": ["游资", "打板", "龙头", "短线"],
    "接力选手": ["游资", "接力", "短线"],
    "低吸潜伏": ["游资", "低吸", "波段", "中线"],
    "趋势跟随": ["趋势", "波段", "中线"],
}

EXPECTED_ROLES = {
    "稳健打板手": ["daban", "shouban"],
    "接力选手": ["jieli", "erjin3"],
    "低吸潜伏": ["shouyin", "low_absorb", "ma5_pullback"],
    "趋势跟随": ["trend_follow", "sector_rotate"],
    "章盟主": ["daban", "jieli", "shouban"],
    "陈小群": ["daban", "jieli", "shouban"],
    "作手新一": ["daban", "low_absorb", "shouyin"],
    "赵老哥": ["shouban", "daban", "jieli"],
    "炒股养家": ["shouban", "daban"],
    "佛山无影脚": ["shouban", "daban"],
    "欢乐海岸": ["jieli", "daban"],
    "拉萨天团": ["jieli"],
    "成都帮": ["daban", "shouban"],
    "宁波桑田路": ["daban", "jieli"],
    "独股一箭": ["low_absorb", "ma5_pullback", "shouyin"],
    "张坤": ["trend_follow", "sector_rotate"],
    "葛兰": ["trend_follow", "sector_rotate"],
    "刘格菘": ["trend_follow", "sector_rotate"],
    "朱少醒": ["trend_follow", "sector_rotate"],
    "谢治宇": ["trend_follow", "sector_rotate"],
    # item 111 / S2：3 个非交易预设不绑打法（没有可执行交易动作）
    "研报挖掘": [],
    "风控调研": [],
    "盘后复盘": [],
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
        assert "capital" not in mandate
        assert set(mandate) == set(MANDATE_FIELDS)
        assert set(item["allowed_playbooks"]) <= set(PRESET_PLAYBOOK_KEYS)
        assert item["source"] == "preset"


def test_preset_roles_have_full_brief() -> None:
    """20 个角色都带 5 区块长文本说明（brief 只属于角色，键固定）。"""
    for item in PRESET_ROLES:
        brief = validate_brief(item.get("brief"))
        assert brief is not None, f"{item['name']} 缺 brief"
        assert tuple(brief) == BRIEF_SECTIONS
        assert all(text.strip() for text in brief.values())


def test_preset_roles_have_tags() -> None:
    """20 个预设角色都带标签，且已是清洗后的形态（不改写）。

    tags 是展示用分类（游资 / 基金经理 / 短线…），前端据此分组，不参与风控判定。
    """
    tags = {item["name"]: item["tags"] for item in PRESET_ROLES}
    assert len(tags) == 23
    for name, value in tags.items():
        cleaned, warnings = validate_tags(value)
        assert cleaned, f"{name} 缺 tags"
        assert cleaned == value, f"{name} 的 tags 需要清洗：{warnings}"
    assert {name: tags[name] for name in BASE_ROLE_TAGS} == BASE_ROLE_TAGS
    # 两类角色的数量口径：14 个游资风格（3 个基础 + 11 个新增）+ 5 个基金经理风格 + 1 个纯趋势
    assert sum("游资" in value for value in tags.values()) == 14
    assert sum("基金经理" in value for value in tags.values()) == 5
    # item 111 / S2：3 个非交易角色统一带「非交易」标签，前端据此分组
    for name in ("研报挖掘", "风控调研", "盘后复盘"):
        assert "非交易" in tags[name]
    # 基金经理只允许中线打法，短线打法全禁用（风格近似，不是真实持仓复刻）
    for item in PRESET_ROLES:
        if "基金经理" in item["tags"]:
            assert set(item["allowed_playbooks"]) == {"trend_follow", "sector_rotate"}
            assert item["horizon"] == "60d"


def test_brief_fix_migration_backfills_same_brief_as_seed() -> None:
    """迁移回填值与 seed.py 同源：两处漂移会让新库/老库角色说明不一致。

    只比对迁移覆盖的 4 个基础角色——后加的 16 个角色的 brief 由
    `20261130_preset_roles_16` 插入，不经过这次回填。
    """
    module = _load_migration(BRIEF_FIX_MIGRATION, "brief_fix")

    seeded = {item["name"]: validate_brief(item.get("brief")) for item in PRESET_ROLES}
    assert module.PRESET_ROLE_BRIEFS == {
        name: seeded[name] for name in module.PRESET_ROLE_BRIEFS
    }


def test_preset_roles_16_migration_matches_seed() -> None:
    """16 个新角色 + 4 个基础角色 tags 的迁移数据与 seed.py 逐字一致。

    守卫的是「同一份数据两个落地路径」：新库走迁移、老库走启动期 seed，任一侧改了
    另一边不跟着改，新库和老库的角色就会不一致。
    """
    module = _load_migration(PRESET_ROLES_16_MIGRATION, "preset_roles_16")
    seeded = {item["name"]: item for item in PRESET_ROLES}
    covered = set(module.PRESET_ROLE_TAGS) | {role["name"] for role in module.PRESET_NEW_ROLES}

    assert module.PRESET_ROLE_TAGS == BASE_ROLE_TAGS
    assert len(module.PRESET_NEW_ROLES) == 16
    for role in module.PRESET_NEW_ROLES:
        # 迁移写的是历史数据（含已废弃的 mandate.capital），
        # `20261202_drop_capital` 会在写入后把该键剥掉，所以比对时先剔除。
        legacy = {**role, "mandate": {k: v for k, v in role["mandate"].items() if k != "capital"}}
        assert legacy == seeded[role["name"]], f"{role['name']} 迁移与 seed 不一致"
    # name -> tags 全集两侧必须相等：多一个、少一个、标签改一个字都算漂移
    migration_tags = {**module.PRESET_ROLE_TAGS}
    migration_tags.update({role["name"]: role["tags"] for role in module.PRESET_NEW_ROLES})
    # 只比对迁移覆盖的 20 个角色；S2 新增的 3 个非交易角色只走 seed，
    # 断言剩下没被迁移覆盖的**正好**是它们，防止以后又漏同步却不自知。
    assert migration_tags == {
        name: item["tags"] for name, item in seeded.items() if name in covered
    }
    assert set(seeded) - covered == {"研报挖掘", "风控调研", "盘后复盘"}


def _load_migration(path: Path, name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_seed_presets_is_idempotent() -> None:
    session = FakeSession()
    await seed_presets(session)
    first = [_sql(statement) for statement in session.statements]
    await seed_presets(session)

    assert session.commits == 2
    assert len(session.statements) == 6
    assert [_sql(statement) for statement in session.statements[3:]] == first
    assert "ON CONFLICT (key) DO NOTHING" in first[0]
    # 补预设打法时同步写 v1 版本快照：幂等/并发由 ON CONFLICT DO NOTHING 兜底，不覆盖已有版本
    assert "INSERT INTO playbook_version" in first[1]
    assert "FROM playbook" in first[1]
    assert "ON CONFLICT (playbook_key, version) DO NOTHING" in first[1]
    assert "ON CONFLICT (name) DO NOTHING" in first[2]
    # 同一次 seed 内不重复插入（9 个 key 各自一次）
    assert first[0].count("%(key_m") == 9


def _sql(statement: Any) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))
