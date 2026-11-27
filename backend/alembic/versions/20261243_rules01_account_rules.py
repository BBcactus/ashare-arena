"""capital_account 加账户级交易规则 7 列（item 275 S1）。

`docs/design/account-level-config.md` §2.2：规则从 agent 下沉到**证券账户**。S1 只加列、
回填、收紧约束；读路径与下单门禁仍走 agent mandate（S2/S3/S4 才切换），所以本迁移
不改任何行为，历史账户的规则值只是「把它们现在实际在用的 mandate 抄一份」。

7 列与回填优先级（高 → 低）：

1. **比赛账户**（`source='contest'` 且 `contest.params` 非空）：按赛制参数回填
   （`allow_boards` / `forbidden` / 四档），没配的参数留 NULL 交给下一级；
2. **有 active 绑定的账户**：复制绑定 agent 的四档 mandate（`agent` 表同名列），
   板块 `{main}`、打法与禁买为空；
3. **其余**（无绑定 / 无 params）：`Settings` 默认四档
   （`default_max_position_pct` 0.20 / `default_max_gross_pct` 1.00 /
   `default_max_daily_loss_pct` 0.03 / `default_max_trades_per_day` 5）+
   `{main}` + 空数组。

板块默认 `{main}` 是 **fail-closed**（设计稿 §2.2：规则缺省只能收紧不能放宽）。
回填幂等：所有 UPDATE 都用 `COALESCE(现值, 新值)`，重跑不会覆盖已写入的值。

锁：`ADD COLUMN` 不带默认值，PostgreSQL 11+ 只改目录不重写表；随后 `SET DEFAULT`
也不重写。`SET NOT NULL` 会扫表校验（`capital_account` 是百行级，毫秒级），
但仍持 ACCESS EXCLUSIVE 到事务结束——部署避开盘中写入高峰。

Reverse：`downgrade()` 只删这 7 列，不动 `agent` / `role` 的 mandate（它们仍是
S1 之前的唯一事实来源）。

Revision ID: 20261243_rules01
Revises: 20261242_water01
Create Date: 2026-11-27
"""

from __future__ import annotations

from alembic import op

revision: str = "20261243_rules01"
down_revision: str | None = "20261242_water01"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    # 1) 先加 7 列，全 NULL：回填期间不阻塞、也不给错误默认值
    op.execute(
        """
        ALTER TABLE capital_account
            ADD COLUMN IF NOT EXISTS max_position_pct numeric(6,4),
            ADD COLUMN IF NOT EXISTS max_gross_pct numeric(6,4),
            ADD COLUMN IF NOT EXISTS max_daily_loss_pct numeric(6,4),
            ADD COLUMN IF NOT EXISTS max_trades_per_day integer,
            ADD COLUMN IF NOT EXISTS allowed_boards text[],
            ADD COLUMN IF NOT EXISTS allowed_playbooks jsonb,
            ADD COLUMN IF NOT EXISTS forbidden jsonb
        """
    )

    # 2a) 比赛账户：按 contest.params 回填（缺的键保持 NULL，交给 2b/2c）
    op.execute(
        """
        UPDATE capital_account AS a
        SET max_position_pct = COALESCE(
                a.max_position_pct,
                (c.params ->> 'max_position_pct')::numeric(6,4)
            ),
            max_gross_pct = COALESCE(
                a.max_gross_pct,
                (c.params ->> 'max_gross_pct')::numeric(6,4)
            ),
            max_daily_loss_pct = COALESCE(
                a.max_daily_loss_pct,
                (c.params ->> 'max_daily_loss_pct')::numeric(6,4)
            ),
            max_trades_per_day = COALESCE(
                a.max_trades_per_day,
                (c.params ->> 'max_trades_per_day')::integer
            ),
            allowed_boards = COALESCE(
                a.allowed_boards,
                CASE jsonb_typeof(c.params -> 'allow_boards')
                    -- "all" 展开成四板块全集；单个板块名按一元数组存
                    WHEN 'string' THEN CASE lower(c.params ->> 'allow_boards')
                        WHEN 'all' THEN ARRAY['main', 'gem', 'star', 'bse']
                        WHEN 'main' THEN ARRAY['main']
                        WHEN 'gem' THEN ARRAY['gem']
                        WHEN 'star' THEN ARRAY['star']
                        WHEN 'bse' THEN ARRAY['bse']
                    END
                    WHEN 'array' THEN (
                        -- 只收已知板块名：赛制参数是管理员手填的 JSON，历史脏值
                        -- （中文名/拼错）不能进 text[]，否则读路径归一化会抛错。
                        SELECT array_agg(DISTINCT b)
                        FROM (
                            SELECT lower(btrim(e)) AS b
                            FROM jsonb_array_elements_text(c.params -> 'allow_boards') AS e
                        ) AS s
                        WHERE b IN ('main', 'gem', 'star', 'bse')
                    )
                END
            ),
            allowed_playbooks = COALESCE(a.allowed_playbooks, '[]'::jsonb),
            forbidden = COALESCE(a.forbidden, c.params -> 'forbidden')
        FROM contest AS c
        WHERE a.contest_id = c.id
          AND a.source = 'contest'
          AND c.params <> '{}'::jsonb
        """
    )

    # 2b) 有 active 绑定的账户：抄绑定 agent 的四档（一个账户同时只有一条 active 绑定，
    #     由部分唯一索引 uq_agent_account_binding_account_active 保证）
    op.execute(
        """
        UPDATE capital_account AS a
        SET max_position_pct = COALESCE(a.max_position_pct, ag.max_position_pct),
            max_gross_pct = COALESCE(a.max_gross_pct, ag.max_gross_pct),
            max_daily_loss_pct = COALESCE(a.max_daily_loss_pct, ag.max_daily_loss_pct),
            max_trades_per_day = COALESCE(a.max_trades_per_day, ag.max_trades_per_day),
            allowed_boards = COALESCE(a.allowed_boards, ARRAY['main']),
            allowed_playbooks = COALESCE(a.allowed_playbooks, '[]'::jsonb),
            forbidden = COALESCE(a.forbidden, '[]'::jsonb)
        FROM agent_account_binding AS b
        JOIN agent AS ag ON ag.id = b.agent_id
        WHERE b.account_id = a.id
          AND b.revoked_at IS NULL
        """
    )

    # 2c) 剩下的（无绑定 / agent 列为空 / 无 params）：Settings 默认四档 + 只主板
    op.execute(
        """
        UPDATE capital_account
        SET max_position_pct = COALESCE(max_position_pct, 0.20),
            max_gross_pct = COALESCE(max_gross_pct, 1.00),
            max_daily_loss_pct = COALESCE(max_daily_loss_pct, 0.03),
            max_trades_per_day = COALESCE(max_trades_per_day, 5),
            allowed_boards = COALESCE(allowed_boards, ARRAY['main']),
            allowed_playbooks = COALESCE(allowed_playbooks, '[]'::jsonb),
            forbidden = COALESCE(forbidden, '[]'::jsonb)
        WHERE max_position_pct IS NULL
           OR max_gross_pct IS NULL
           OR max_daily_loss_pct IS NULL
           OR max_trades_per_day IS NULL
           OR allowed_boards IS NULL
           OR allowed_playbooks IS NULL
           OR forbidden IS NULL
        """
    )

    # 3) 默认值 + NOT NULL：此后新账户不显式写规则也拿到同一套缺省
    op.execute(
        """
        ALTER TABLE capital_account
            ALTER COLUMN max_position_pct SET DEFAULT 0.20,
            ALTER COLUMN max_gross_pct SET DEFAULT 1.00,
            ALTER COLUMN max_daily_loss_pct SET DEFAULT 0.03,
            ALTER COLUMN max_trades_per_day SET DEFAULT 5,
            ALTER COLUMN allowed_boards SET DEFAULT '{main}'::text[],
            ALTER COLUMN allowed_playbooks SET DEFAULT '[]'::jsonb,
            ALTER COLUMN forbidden SET DEFAULT '[]'::jsonb,
            ALTER COLUMN max_position_pct SET NOT NULL,
            ALTER COLUMN max_gross_pct SET NOT NULL,
            ALTER COLUMN max_daily_loss_pct SET NOT NULL,
            ALTER COLUMN max_trades_per_day SET NOT NULL,
            ALTER COLUMN allowed_boards SET NOT NULL,
            ALTER COLUMN allowed_playbooks SET NOT NULL,
            ALTER COLUMN forbidden SET NOT NULL
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE capital_account
            DROP COLUMN IF EXISTS forbidden,
            DROP COLUMN IF EXISTS allowed_playbooks,
            DROP COLUMN IF EXISTS allowed_boards,
            DROP COLUMN IF EXISTS max_trades_per_day,
            DROP COLUMN IF EXISTS max_daily_loss_pct,
            DROP COLUMN IF EXISTS max_gross_pct,
            DROP COLUMN IF EXISTS max_position_pct
        """
    )
