"""合并个人自选与执行链迁移，保留两个分支的历史版本。"""

revision = "20261265_watch_execution_merge"
down_revision = ("20261264_execution_chain", "20261264_personal_watchlist")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
