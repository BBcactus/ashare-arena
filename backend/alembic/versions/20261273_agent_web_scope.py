"""出网总闸下放到 agent：`agent.allow_web` 从 global 一行拆成每 agent 一行

片 D（2026-12-05 owner 拍板）：联网开关归每个 agent 自己，新 agent 默认**开**；
存量 agent 的初始值**跟随迁移时的全局值**，之后各自独立。

upgrade 三步：

1. 读迁移时的全局行 `(key='agent.allow_web', scope='global')`。用 `value::text`
   比较而不是让驱动反序列化 JSONB：只有 `'true'` 才算开，和旧代码
   `resolve_web_allowed`（只认 JSON 布尔）同口径；缺行或非布尔 → `false`
   （迁移前的「缺行 = 关」）。
2. 为 `agent` 表里每个 id 插一行 `(key, scope=id::text)`，`ON CONFLICT DO NOTHING`
   —— 已经有了（重复执行 / 手工补过）就不覆盖。
3. 删掉全局行。新代码不再读它；留着只会在配置中心多一个「改了没效果」的开关。
   配置历史在 `audit_log` 里，不在这张表。

新 agent 不需要默认行：`is_web_allowed` 缺行返回代码默认（开）。

downgrade 把逐 agent 的值并回一行全局（任一 agent 开着就当全局开），再删掉
per-agent 行。它只用于回滚；per-agent 时期各自分叉过的值无法完整还原，这是
一次性迁移的已知代价。
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261273_agent_web_scope"
down_revision = "20261272_news_url_severity"
branch_labels = None
depends_on = None

CONFIG_KEY = "agent.allow_web"
DESCRIPTION = (
    "单个 agent 的出网（WebSearch / WebFetch / codex web_search）开关："
    "true=允许（默认），false=关闭。关闭时本机读写/命令照常，只断出网；"
    "出网调用仍受目标级 SSRF 检查约束，并全部落审计。"
)


def upgrade() -> None:
    bind = op.get_bind()
    legacy = bind.execute(
        sa.text("SELECT value::text FROM config WHERE key = :k AND scope = 'global'"),
        {"k": CONFIG_KEY},
    ).scalar_one_or_none()
    initial = "true" if legacy == "true" else "false"
    bind.execute(
        sa.text(
            "INSERT INTO config (key, scope, value, value_type, description, updated_by) "
            "SELECT :k, a.id::text, CAST(:v AS jsonb), 'bool', :d, "
            "'migration:agent-web-scope' FROM agent AS a "
            "ON CONFLICT (key, scope) DO NOTHING"
        ),
        {"k": CONFIG_KEY, "v": initial, "d": DESCRIPTION},
    )
    bind.execute(
        sa.text("DELETE FROM config WHERE key = :k AND scope = 'global'"),
        {"k": CONFIG_KEY},
    )


def downgrade() -> None:
    bind = op.get_bind()
    any_on = bind.execute(
        sa.text(
            "SELECT bool_or(value::text = 'true') FROM config "
            "WHERE key = :k AND scope <> 'global'"
        ),
        {"k": CONFIG_KEY},
    ).scalar_one_or_none()
    value = "true" if any_on else "false"
    bind.execute(
        sa.text(
            "INSERT INTO config (key, scope, value, value_type, description, updated_by) "
            "VALUES (:k, 'global', CAST(:v AS jsonb), 'bool', :d, "
            "'migration:agent-web-scope') "
            "ON CONFLICT (key, scope) DO UPDATE SET value = CAST(:v AS jsonb)"
        ),
        {"k": CONFIG_KEY, "v": value, "d": DESCRIPTION},
    )
    bind.execute(
        sa.text("DELETE FROM config WHERE key = :k AND scope <> 'global'"),
        {"k": CONFIG_KEY},
    )
