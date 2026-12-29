"""`20261263_etl_source_merge` 的搬值 + 幂等单测（真库，临时表）。

迁移在 develop / 新库上是 no-op；这里用两张临时表模拟 137 的 `etl_source` 列，
验证「先搬值、再删列」和重复执行安全。临时表只在当前连接可见，不碰真实行情表。
"""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings

MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261263_etl_source_merge.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("_etl_source_merge", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.asyncio(loop_scope="session")
async def test_merge_moves_values_then_drops_column_and_is_idempotent():
    module = _load_module()
    tables = ("etl_merge_a", "etl_merge_b")

    def _run(conn) -> None:
        conn.execute(
            text("CREATE TEMP TABLE etl_merge_a (code text, source text, etl_source text)")
        )
        conn.execute(
            text("CREATE TEMP TABLE etl_merge_b (code text, source text, etl_source text)")
        )
        conn.execute(
            text(
                """
                INSERT INTO etl_merge_a (code, source, etl_source) VALUES
                  ('600000', NULL, 'eastmoney'),
                  ('600001', 'tencent', 'eastmoney'),
                  ('600002', NULL, NULL)
                """
            )
        )
        conn.execute(
            text("INSERT INTO etl_merge_b (code, source, etl_source) VALUES ('000001', NULL, 'sina')")
        )

        assert module.merge_etl_source(conn, tables=tables) == list(tables)
        assert conn.execute(
            text("SELECT code, source FROM etl_merge_a ORDER BY code")
        ).all() == [("600000", "eastmoney"), ("600001", "tencent"), ("600002", None)]
        assert conn.execute(text("SELECT source FROM etl_merge_b")).scalar_one() == "sina"
        inspector = sa.inspect(conn)
        for table in tables:
            assert "etl_source" not in {c["name"] for c in inspector.get_columns(table)}
        # 列已不存在：重复执行是 no-op
        assert module.merge_etl_source(conn, tables=tables) == []

    # 专用 NullPool engine：全局 `get_engine()` 的连接池里可能留着别的用例
    # `asyncio.run()` 建在已关闭事件循环上的连接，本用例在 session loop 里 checkout
    # 时 pre_ping 会撞上「Event loop is closed」（全量跑才偶发）。临时表只活在这条连接上。
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.run_sync(_run)
            await conn.rollback()
    finally:
        await engine.dispose()
