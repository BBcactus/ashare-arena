"""User-owned watchlist entries independent of an agent."""

import sqlalchemy as sa

from alembic import op

revision = "20261264_personal_watchlist"
down_revision = "20261263_etl_source_merge"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"]: column for column in inspector.get_columns("watch_item")}
    if "owner_user_id" not in columns:
        op.add_column("watch_item", sa.Column("owner_user_id", sa.Uuid(), nullable=True))
    if not columns["agent_id"]["nullable"]:
        op.alter_column("watch_item", "agent_id", existing_type=sa.Uuid(), nullable=True)
    if not any(
        item["name"].endswith("watch_has_owner")
        for item in inspector.get_check_constraints("watch_item")
    ):
        op.create_check_constraint(
            "watch_has_owner", "watch_item", "agent_id IS NOT NULL OR owner_user_id IS NOT NULL"
        )
    if "uq_watch_personal_owner_code" not in {
        item["name"] for item in inspector.get_indexes("watch_item")
    }:
        op.create_index(
            "uq_watch_personal_owner_code",
            "watch_item",
            ["owner_user_id", "code"],
            unique=True,
            postgresql_where=sa.text("agent_id IS NULL"),
        )


def downgrade():
    if op.get_bind().scalar(
        sa.text("select exists(select 1 from watch_item where agent_id is null)")
    ):
        raise RuntimeError("请先为个人自选分配 agent，再回退迁移；不会删除用户数据")
    op.drop_index("uq_watch_personal_owner_code", table_name="watch_item")
    op.drop_constraint("watch_has_owner", "watch_item", type_="check")
    op.alter_column("watch_item", "agent_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_column("watch_item", "owner_user_id")
