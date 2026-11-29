"""Seed `index_meta` with the full domestic index catalog (14 rows).

`docs/design/market-indexes.md` 把指数目录收敛到
`app/marketdata/domain/index_catalog.py`；这张表是 `index_kline` 的父表，数据健康按它
统计覆盖，所以目录里的每个国内指数都该有一行。这里写**静态** 14 行而不是 import 目录：
迁移是历史快照，目录日后还会变，跑迁移时不应该跟着变。

`kind='index'`，`secid` 与目录一致（东财 secid）。已存在的行只更新名称/secid/时间，不删。
外盘没有 meta 表（`overseas_kline` 以 secid 为键），故不在此表登记。
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261253_index_catalog_seed"
down_revision = "20261252_identity_uuid_uq"
branch_labels = None
depends_on = None

_ROWS: tuple[tuple[str, str, str], ...] = (
    ("sh", "上证指数", "1.000001"),
    ("sz", "深证成指", "0.399001"),
    ("cyb", "创业板指", "0.399006"),
    ("kc50", "科创50", "1.000688"),
    ("bj50", "北证50", "0.899050"),
    ("hs300", "沪深300", "1.000300"),
    ("sh50", "上证50", "1.000016"),
    ("zz500", "中证500", "1.000905"),
    ("zz1000", "中证1000", "1.000852"),
    ("zza500", "中证A500", "1.000510"),
    ("cyb50", "创业板50", "0.399673"),
    ("sz100", "深证100", "0.399330"),
    ("zx100", "中小100", "0.399005"),
    ("zza50", "中证A50", "2.930050"),
)


def upgrade() -> None:
    conn = op.get_bind()
    stmt = sa.text(
        """
        INSERT INTO index_meta (code, name, secid, kind, ingested_at)
        VALUES (:code, :name, :secid, 'index', now())
        ON CONFLICT (code) DO UPDATE
           SET name = EXCLUDED.name,
               secid = EXCLUDED.secid,
               kind = EXCLUDED.kind,
               ingested_at = EXCLUDED.ingested_at
        """
    )
    for code, name, secid in _ROWS:
        conn.execute(stmt, {"code": code, "name": name, "secid": secid})


def downgrade() -> None:
    # 只删本迁移新增的 8 行；原有 6 行是历史种子，回滚不该动它们。
    op.execute(
        "DELETE FROM index_meta WHERE code IN ("
        "'sh50','zz500','zz1000','zza500','cyb50','sz100','zx100','zza50'"
        ")"
    )
