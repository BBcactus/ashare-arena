"""role / playbook: 预设事件订阅（item 137）

角色与打法各自带一份「选了我，大概关心这些事件」的默认订阅：

- `role.preset_subscriptions`（新列，JSONB 数组）：角色的性格口径，3–5 条；
- `playbook.template.preset_subscriptions`（JSONB 模板里的新键）：打法的动作口径，
  2 条。放在 `template` 而不是另开一张表，是因为 `validate_template` 本就保留额外键、
  打法模板随版本一起读，多一张关联表只为一两个字符串不划算。

**两者都不是规则**：绑定角色时只在 agent 当前订阅为空时写进 `wake_policy`，已有订阅
一律不覆盖；之后用户与 agent 照常增删（`docs/event-catalog.md` §预设订阅）。

刻意**不写 `schedule.*`**：节律事件只有 agent 自己 `wake_schedule` 声明 agenda 后才
定向发出（item 110），塞进预设等于订阅一个永远不来的事件。

回填数据与 `backend/app/strategy/infrastructure/seed.py` 的
`PRESET_ROLE_SUBSCRIPTIONS` / `PRESET_PLAYBOOK_SUBSCRIPTIONS` **逐字一致**，
由 `tests/test_strategy_seed.py` 守卫：改预设要同时改两处，否则测试红。

Revision ID: 20261214_role_preset_subs
Revises: 20261213_agent_held_quota
Create Date: 2026-11-24 02:10:00.000000
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "20261214_role_preset_subs"
down_revision: str | None = "20261213_agent_held_quota"
branch_labels = None
depends_on = None

PRESET_ROLE_SUBSCRIPTIONS: dict[str, list[str]] = {
    "稳健打板手": [
        "market.limit_up",
        "market.sector_surge",
        "market.zt_pool_final",
        "trading.order_rejected",
    ],
    "接力选手": [
        "market.limit_up",
        "market.sector_surge",
        "market.lhb_publish",
        "market.zt_pool_final",
    ],
    "低吸潜伏": [
        "market.limit_down",
        "market.watch_hit",
        "market.sector_surge",
        "trading.order_filled",
        "risk.take_profit",
    ],
    "趋势跟随": [
        "market.sector_surge",
        "market.box_breakout",
        "market.limit_up",
        "market.limit_down",
        "risk.take_profit",
    ],
    "章盟主": [
        "market.limit_up",
        "market.sector_surge",
        "market.zt_pool_final",
        "market.lhb_publish",
    ],
    "陈小群": [
        "market.limit_up",
        "market.limit_down",
        "market.sector_surge",
        "market.zt_pool_final",
    ],
    "作手新一": [
        "market.limit_up",
        "market.limit_down",
        "market.watch_hit",
        "market.sector_surge",
    ],
    "赵老哥": [
        "market.limit_up",
        "market.sector_surge",
        "market.zt_pool_final",
        "trading.order_rejected",
    ],
    "炒股养家": [
        "market.limit_up",
        "market.sector_surge",
        "market.news_flash",
        "market.zt_pool_final",
    ],
    "佛山无影脚": [
        "market.limit_up",
        "market.sector_surge",
        "market.zt_pool_final",
        "trading.order_rejected",
    ],
    "欢乐海岸": [
        "market.limit_up",
        "market.sector_surge",
        "market.lhb_publish",
        "market.zt_pool_final",
    ],
    "拉萨天团": [
        "market.limit_up",
        "market.sector_surge",
        "trading.order_rejected",
        "market.zt_pool_final",
    ],
    "成都帮": [
        "market.limit_up",
        "market.sector_surge",
        "market.news_flash",
        "market.zt_pool_final",
    ],
    "宁波桑田路": [
        "market.limit_up",
        "market.sector_surge",
        "market.lhb_publish",
        "market.zt_pool_final",
    ],
    "独股一箭": [
        "market.watch_hit",
        "market.limit_down",
        "market.sector_surge",
        "risk.take_profit",
    ],
    "张坤": [
        "market.sector_surge",
        "market.news_flash",
        "market.limit_down",
        "risk.take_profit",
    ],
    "葛兰": [
        "market.sector_surge",
        "market.news_flash",
        "market.limit_down",
        "risk.take_profit",
    ],
    "刘格菘": [
        "market.sector_surge",
        "market.news_flash",
        "market.limit_down",
        "risk.take_profit",
    ],
    "朱少醒": [
        "market.sector_surge",
        "market.news_flash",
        "market.limit_down",
        "risk.take_profit",
    ],
    "谢治宇": [
        "market.sector_surge",
        "market.news_flash",
        "market.limit_down",
        "risk.take_profit",
    ],
}

PRESET_PLAYBOOK_SUBSCRIPTIONS: dict[str, list[str]] = {
    "daban": ["market.limit_up", "market.sector_surge"],
    "jieli": ["market.limit_up", "market.lhb_publish"],
    "erjin3": ["market.limit_up", "market.zt_pool_final"],
    "shouyin": ["market.limit_down", "market.watch_hit"],
    "shouban": ["market.limit_up", "market.sector_surge"],
    "ma5_pullback": ["market.watch_hit", "risk.take_profit"],
    "trend_follow": ["market.sector_surge", "market.box_breakout", "risk.take_profit"],
    "low_absorb": ["market.limit_down", "market.watch_hit"],
    "sector_rotate": ["market.sector_surge", "market.news_flash"],
}

_BACKFILL_ROLE_SQL = sa.text(
    "UPDATE role SET preset_subscriptions = CAST(:preset AS jsonb) WHERE name = :name"
)
_BACKFILL_PLAYBOOK_SQL = sa.text(
    "UPDATE playbook "
    "SET template = template || jsonb_build_object('preset_subscriptions', CAST(:preset AS jsonb)) "
    "WHERE key = :key AND template IS NOT NULL"
)
_STRIP_PLAYBOOK_SQL = sa.text(
    "UPDATE playbook SET template = template - 'preset_subscriptions' WHERE key = :key"
)


def upgrade() -> None:
    op.add_column(
        "role",
        sa.Column(
            "preset_subscriptions",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    connection = op.get_bind()
    for name, patterns in PRESET_ROLE_SUBSCRIPTIONS.items():
        connection.execute(
            _BACKFILL_ROLE_SQL.bindparams(
                name=name, preset=json.dumps(patterns, ensure_ascii=False)
            )
        )
    for key, patterns in PRESET_PLAYBOOK_SUBSCRIPTIONS.items():
        connection.execute(
            _BACKFILL_PLAYBOOK_SQL.bindparams(
                key=key, preset=json.dumps(patterns, ensure_ascii=False)
            )
        )


def downgrade() -> None:
    connection = op.get_bind()
    for key in PRESET_PLAYBOOK_SUBSCRIPTIONS:
        connection.execute(_STRIP_PLAYBOOK_SQL.bindparams(key=key))
    op.drop_column("role", "preset_subscriptions")