"""事件目录收敛：从存量订阅里剔掉已删除的类型（item 288 片1）。

9 个死事件从 `catalog.py` 删除后，`wake_policy."on"` 里仍可能留着它们的字面
pattern。这不只是噪音：`_validate_on`（`app/shared/events/application/subscription.py`）
对未注册 pattern 直接 422，所以只要存量里还躺着一条，该 agent 就再也改不了订阅
（整条替换和部分更新都过这道校验）。因此迁移必须把 9 条一起清掉，不能只清
`agent.plan_invalidated`。

列名是 `"on"`（SQL 保留字，必须双引号）；ORM 属性名是 `subscribe_on`
（`app/shared/events/infrastructure/models.py`）。

**幂等**：`EXISTS` 只在还有残留时才命中，`jsonb_agg` 逐元素过滤；重复跑不改变结果。
**通配不动**：`agent.*` / `market.*` 这类 pattern 原样保留。
**反向**：把 `agent.plan_invalidated` 还给「还在收听平台节律」的活 agent——它是
唯一进过 `DEFAULT_SUBSCRIPTIONS` 的那条；另外 8 条从来不是默认值，用户如果显式
订过，反向下迁移无法还原，只能由人重新勾选。

Revision ID: 20261246_catclean01
Revises: 20261245_promptsub01
Create Date: 2026-11-28
"""
from __future__ import annotations

from alembic import op

revision: str = "20261246_catclean01"
down_revision: str | None = "20261245_promptsub01"
branch_labels: str | None = None
depends_on: str | None = None

#: item 288 从目录删除的 9 个类型。
REMOVED_EVENT_TYPES: tuple[str, ...] = (
    "agent.idle",
    "system.agent_connected",
    "system.config_changed",
    "trading.t1_missed",
    "agent.note_created",
    "agent.wake_done",
    "agent.plan_invalidated",
    "risk.mandate_violation",
    "contest.leaderboard_update",
)

_NAMES_SQL = ", ".join(f"'{event_type}'" for event_type in REMOVED_EVENT_TYPES)

#: 逐元素过滤：只留不在删除清单里的 string 元素；通配 pattern 原样留下。
UPGRADE_SQL = f"""
UPDATE wake_policy AS p
SET "on" = COALESCE(
    (SELECT jsonb_agg(e) FROM jsonb_array_elements(p."on") AS e
     WHERE e #>> '{{}}' <> ALL(ARRAY[{_NAMES_SQL}])),
    '[]'::jsonb)
WHERE EXISTS (
    SELECT 1 FROM jsonb_array_elements_text(p."on") AS t(v)
    WHERE t.v = ANY(ARRAY[{_NAMES_SQL}])
)
"""

#: 反向：只补回默认订阅里曾经有的那一条，且只补活着的、还在听平台节律的 agent。
DOWNGRADE_SQL = """
UPDATE wake_policy AS p
SET "on" = p."on" || '["agent.plan_invalidated"]'::jsonb
WHERE NOT (p."on" @> '["agent.plan_invalidated"]'::jsonb)
  AND (p."on" @> '["market.*"]'::jsonb OR p."on" @> '["schedule.*"]'::jsonb)
  AND EXISTS (
      SELECT 1 FROM agent a
      WHERE a.id = p.agent_id AND a.status = 'active' AND a.deleted_at IS NULL
  )
"""


def upgrade() -> None:
    op.execute(UPGRADE_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_SQL)
