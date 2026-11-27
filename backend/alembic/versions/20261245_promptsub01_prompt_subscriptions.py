"""配置/资金变更订阅回填：只动数据，不动 schema（item 273-S2a/S2b）。

`agent.config_changed`（P2，配置变更）与 `trading.capital_changed`（P1，资金变化）是
`docs/design/system-prompt-composition.md` §5.4/§5.8 的新事件，新 agent 由
`DEFAULT_SUBSCRIPTIONS`（`app/identity/application/agents.py`）订上；存量 agent 的
`wake_policy."on"` 里没有它们，得一次性补。

**只补「还在收听平台」的 agent**（`on` 含 `market.*` 或 `schedule.*`），与
`20261241_glance01` 同一口径：已经完全退订的 agent 是「自己装死了」，回填不能把它
复活——owner 关订阅的意图比「回填完整性」更重要。

`agent.config_changed` 在用例层是**不可退订**的（`REQUIRED_SUBSCRIPTIONS`），
所以这里也顺手补：存量 agent 若不补，owner 下一次保存订阅会拿到 422。

列名是 `"on"`（SQL 保留字，必须双引号）；ORM 属性名是 `subscribe_on`
（`app/shared/events/infrastructure/models.py`）。

Revision ID: 20261245_promptsub01
Revises: 20261244_agentcaps01
Create Date: 2026-11-28
"""
from __future__ import annotations

from alembic import op

revision: str = "20261245_promptsub01"
down_revision: str | None = "20261244_agentcaps01"
branch_labels: str | None = None
depends_on: str | None = None

#: 要回填的两个 pattern（顺序即追加顺序，agent.config_changed 在前）。
BACKFILL_PATTERNS: tuple[str, ...] = ("agent.config_changed", "trading.capital_changed")

#: 回填：**只补缺的那几个**（逐个 `NOT @>` 过滤后再拼），整条幂等、重复跑不变。
#: 只补「还在收听平台」的 agent（含 `market.*` 或 `schedule.*`）+ `EXISTS` 只认活 agent。
UPGRADE_SQL = """
UPDATE wake_policy AS p
SET "on" = p."on" || COALESCE(
    (SELECT jsonb_agg(t.pattern)
     FROM jsonb_array_elements(
              '["agent.config_changed", "trading.capital_changed"]'::jsonb
          ) AS t(pattern)
     WHERE NOT (p."on" @> jsonb_build_array(t.pattern))),
    '[]'::jsonb)
WHERE (p."on" @> '["market.*"]'::jsonb OR p."on" @> '["schedule.*"]'::jsonb)
  AND NOT (p."on" @> '["agent.config_changed", "trading.capital_changed"]'::jsonb)
  AND EXISTS (
      SELECT 1 FROM agent a
      WHERE a.id = p.agent_id AND a.status = 'active' AND a.deleted_at IS NULL
  )
"""

#: 反向：只删自己加的这两个 pattern，别的订阅一个字不动。
DOWNGRADE_SQL = """
UPDATE wake_policy AS p
SET "on" = COALESCE(
    (SELECT jsonb_agg(e) FROM jsonb_array_elements(p."on") AS e
     WHERE e <> '"agent.config_changed"'::jsonb
       AND e <> '"trading.capital_changed"'::jsonb),
    '[]'::jsonb)
WHERE p."on" ?| array['agent.config_changed', 'trading.capital_changed']
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
