"""Rename `identity_uuid_map.value` unique constraint to the model's naming convention.

`20261250_identity_uuid` 用行内 SQL 建表（`value uuid NOT NULL UNIQUE`），Postgres 自动
命名为 `identity_uuid_map_value_key`；而 `IdentityUuidMap.value` 走
`NAMING_CONVENTION["uq"]`，模型侧的名字是 `uq_identity_uuid_map_value`。`alembic check`
会把两者判成「删一个、加一个」的漂移。历史迁移不改，这里只把名字对齐。
"""
from __future__ import annotations

from alembic import op

revision = "20261252_identity_uuid_uq"
down_revision = "20261251_run_prompt_snapshot"
branch_labels = None
depends_on = None

_OLD = "identity_uuid_map_value_key"
_NEW = "uq_identity_uuid_map_value"


def _rename(old: str, new: str) -> None:
    """存在才改名：某些库可能已经手工改过名字，重复改名会炸掉整条链。"""
    op.execute(
        f"""
        DO $$
        DECLARE
            tbl regclass := to_regclass('identity_uuid_map');
        BEGIN
            IF tbl IS NOT NULL AND EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = tbl AND conname = '{old}'
            ) THEN
                ALTER TABLE identity_uuid_map RENAME CONSTRAINT {old} TO {new};
            END IF;
        END $$;
        """
    )


def upgrade() -> None:
    _rename(_OLD, _NEW)


def downgrade() -> None:
    _rename(_NEW, _OLD)
