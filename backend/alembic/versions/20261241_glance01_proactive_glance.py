"""随机主动唤醒：只回填订阅，不动 schema（item 265）。

`agent.proactive_glance` 是平台节律事件（`docs/event-catalog.md`），新 agent 由
`DEFAULT_SUBSCRIPTIONS` 订上（`app/identity/application/agents.py`）；存量 agent 的
`wake_policy."on"` 里没有它，得一次性补。

**只补「还在收听平台节律」的 agent**（`on` 含 `market.*` 或 `schedule.*`）：这两条是
「我还在听平台说话」的可观察证据。已经完全退订市场/节律的 agent 是「自己装死了」，
回填不能把它复活——owner 的「关了订阅装死」正是这层意思。

列名是 `"on"`（SQL 保留字，必须双引号）；ORM 属性名是 `subscribe_on`
（`app/shared/events/infrastructure/models.py`）。

Revision ID: 20261241_glance01
Revises: 20261240_output01
Create Date: 2026-11-27
"""
from __future__ import annotations

from alembic import op

revision: str = "20261241_glance01"
down_revision: str | None = "20261240_output01"
branch_labels: str | None = None
depends_on: str | None = None

#: 回填：`NOT ... @>` 保证幂等（重复跑不重复追加），`EXISTS` 只认未删的活 agent。
UPGRADE_SQL = """
UPDATE wake_policy AS p
SET "on" = p."on" || '["agent.proactive_glance"]'::jsonb
WHERE NOT (p."on" @> '["agent.proactive_glance"]'::jsonb)
  AND (p."on" @> '["market.*"]'::jsonb OR p."on" @> '["schedule.*"]'::jsonb)
  AND EXISTS (
      SELECT 1 FROM agent a
      WHERE a.id = p.agent_id AND a.status = 'active' AND a.deleted_at IS NULL
  )
"""

#: 反向：只删自己加的那一个 pattern，别的订阅一个字不动。
DOWNGRADE_SQL = """
UPDATE wake_policy AS p
SET "on" = COALESCE(
    (SELECT jsonb_agg(e) FROM jsonb_array_elements(p."on") AS e
     WHERE e <> '"agent.proactive_glance"'::jsonb),
    '[]'::jsonb)
WHERE p."on" @> '["agent.proactive_glance"]'::jsonb
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
