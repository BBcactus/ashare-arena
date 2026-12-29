"""把 market.box_breakout 补进已存在预设的订阅（S2）

`20261214_role_preset_subs` 已经给「趋势跟随」角色与 `trend_follow` 打法回填过
预设订阅，但那一版没有 `market.box_breakout`（事件 S2 才落地）。老库的预设在
启动期 `seed_presets` 是 `ON CONFLICT DO NOTHING`，不会自己补——所以这里只做
一次幂等追加：

- `role.name = '趋势跟随'` → `preset_subscriptions` 追加 `market.box_breakout`；
- `playbook.key = 'trend_follow'` → `template.preset_subscriptions` 追加同一个值。

未命中的行（用户改过名字、自定义角色）保持原样；重复执行不会追加两次。
`seed.py` / `20261214_role_preset_subs.py` 的常量已同步，新库走到这里时是 no-op。

Revision ID: 20261286_box_breakout_preset_subs
Revises: 20261285_screen_live_hit
Create Date: 2026-12-11 15:10:00.000000
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision: str = "20261286_box_breakout_subs"
down_revision: str | None = "20261285_screen_live_hit"
branch_labels = None
depends_on = None

_EVENT_TEXT = "market.box_breakout"
_EVENT_JSON = '["market.box_breakout"]'

_ROLE_ADD = sa.text(
    "UPDATE role "
    "SET preset_subscriptions = preset_subscriptions || CAST(:event AS jsonb) "
    "WHERE name = :name "
    "  AND preset_subscriptions IS NOT NULL "
    "  AND NOT preset_subscriptions @> CAST(:event AS jsonb)"
)
_ROLE_REMOVE = sa.text(
    "UPDATE role "
    "SET preset_subscriptions = preset_subscriptions - :event "
    "WHERE name = :name "
    "  AND preset_subscriptions @> CAST(:event_json AS jsonb)"
)
_PLAYBOOK_ADD = sa.text(
    "UPDATE playbook "
    "SET template = template || jsonb_build_object("
    "  'preset_subscriptions', "
    "  COALESCE(template->'preset_subscriptions', '[]'::jsonb) || CAST(:event AS jsonb)"
    ") "
    "WHERE key = :key "
    "  AND template IS NOT NULL "
    "  AND NOT COALESCE(template->'preset_subscriptions', '[]'::jsonb) @> CAST(:event AS jsonb)"
)
_PLAYBOOK_REMOVE = sa.text(
    "UPDATE playbook "
    "SET template = template || jsonb_build_object("
    "  'preset_subscriptions', "
    "  COALESCE(template->'preset_subscriptions', '[]'::jsonb) - :event"
    ") "
    "WHERE key = :key "
    "  AND template IS NOT NULL "
    "  AND COALESCE(template->'preset_subscriptions', '[]'::jsonb) @> CAST(:event_json AS jsonb)"
)


def upgrade() -> None:
    conn = op.get_bind()
    conn.execute(_ROLE_ADD, {"event": _EVENT_JSON, "name": "趋势跟随"})
    conn.execute(_PLAYBOOK_ADD, {"event": _EVENT_JSON, "key": "trend_follow"})


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(_ROLE_REMOVE, {"event": _EVENT_TEXT, "event_json": _EVENT_JSON, "name": "趋势跟随"})
    conn.execute(
        _PLAYBOOK_REMOVE, {"event": _EVENT_TEXT, "event_json": _EVENT_JSON, "key": "trend_follow"}
    )
