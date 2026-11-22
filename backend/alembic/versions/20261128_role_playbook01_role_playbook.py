"""strategy role / playbook (授权对象与打法模板)

切片 2：把 `docs/agent-cycle-and-arena.md` §二 定义、代码一直没落地的 **Role** 与
**Playbook** 落成 strategy 域一等数据实体。

- `playbook`：打法是数据不是代码。9 个预设 key 固定（`docs/glossary.md:63`），
  agent 生成的新打法用 `custom_*` / `agent_*`；`version` 用来追溯模板演进。
- `role`：授权对象模板（mandate 硬约束 + allowed_playbooks + 风格），用户可选预设
  或自定义。本迁移只建表，**不接线** `identity.agent.role` / `playbook_id`（后续切片）。

种子用 `INSERT ... ON CONFLICT DO NOTHING`：重复跑迁移不重复插，也不覆盖 owner
改过的预设行（`version>1` 保留）。启动期 `seed_presets()` 用同一份数据补老库。

Revision ID: 20261128_role_playbook01
Revises: 20261128_candidates01
Create Date: 2026-11-22 15:45:00.000000

"""
from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261128_role_playbook01"
down_revision: str | None = "20261128_candidates01"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# JSONB 列在 offline（`alembic upgrade --sql`）下没有 literal renderer，所以种子 SQL
# 用 text + `CAST(:x AS jsonb)`：迁移在线/离线都能跑，也不用手工拼 JSON 字面量。
PLAYBOOK_SEED_SQL = sa.text(
    "INSERT INTO playbook (key, name, version, template, description, source, status) "
    "VALUES (:key, :name, :version, CAST(:template AS jsonb), :description, :source, :status) "
    "ON CONFLICT (key) DO NOTHING"
)

ROLE_SEED_SQL = sa.text(
    "INSERT INTO role (name, mandate, allowed_playbooks, forbidden, style, horizon, source, status) "
    "VALUES (:name, CAST(:mandate AS jsonb), CAST(:allowed_playbooks AS jsonb), "
    "CAST(:forbidden AS jsonb), :style, :horizon, :source, :status) "
    "ON CONFLICT (name) DO NOTHING"
)


def upgrade() -> None:
    op.create_table(
        "playbook",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "template",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("key", name="uq_playbook_key"),
    )
    op.create_index("ix_playbook_status_source", "playbook", ["status", "source"])

    op.create_table(
        "role",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("mandate", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "allowed_playbooks",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "forbidden",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("style", sa.Text(), nullable=True),
        sa.Column("horizon", sa.Text(), nullable=True),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("agent_id", sa.BigInteger(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("name", name="uq_role_name"),
    )
    op.create_index("ix_role_status_source", "role", ["status", "source"])
    op.create_index("ix_role_agent", "role", ["agent_id"])

    # 种子只在这一处定义（`app/strategy/infrastructure/seed.py`），迁移和启动共用。
    from app.strategy.infrastructure.seed import PRESET_PLAYBOOKS, PRESET_ROLES

    for item in PRESET_PLAYBOOKS:
        op.execute(
            PLAYBOOK_SEED_SQL.bindparams(
                **{**item, "template": json.dumps(item["template"], ensure_ascii=False)}
            )
        )
    for item in PRESET_ROLES:
        op.execute(
            ROLE_SEED_SQL.bindparams(
                **{
                    **item,
                    "mandate": json.dumps(item["mandate"], ensure_ascii=False),
                    "allowed_playbooks": json.dumps(item["allowed_playbooks"], ensure_ascii=False),
                    "forbidden": json.dumps(item["forbidden"], ensure_ascii=False),
                }
            )
        )


def downgrade() -> None:
    op.drop_index("ix_role_agent", table_name="role")
    op.drop_index("ix_role_status_source", table_name="role")
    op.drop_table("role")
    op.drop_index("ix_playbook_status_source", table_name="playbook")
    op.drop_table("playbook")
