"""冒烟脚本自己也要有门禁：坏降级必须被判定成「失败」（item 188）。

`scripts/alembic_roundtrip_smoke.py` 的价值全在「发现坏降级」——如果它把失败的
downgrade 判成通过，CI 就只是多了 3 分钟噪音。所以这里用**假的迁移目录**（两个
revision，第二个的 downgrade 故意传全名）触发 item 185 那类 bug，断言脚本：

1. 判定整体失败、失败步骤的 revision / 方向对得上；
2. 报错里有被命名约定二次加前缀后的真名（证明它抓到的是真异常，不是「某个步骤超时」）；
3. 定位到出错的迁移文件（`file:行号`）；
4. 临时 schema 用完即删，`public.alembic_version` 没被动过。

同样跑一遍「名字写对」的对照组，证明它不会见谁都报红。连不上库就 skip。
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from scripts.alembic_roundtrip_smoke import run_smoke

pytestmark = pytest.mark.asyncio(loop_scope="session")

_BACKEND = Path(__file__).resolve().parents[1]

_REV_TEMPLATE = '''"""冒烟脚本测试用的假迁移（item 188），不进真实迁移链。"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "{revision}"
down_revision = {down_revision}
branch_labels = None
depends_on = None


def upgrade() -> None:
{upgrade}


def downgrade() -> None:
{downgrade}
'''


def _rev(
    revision: str,
    down_revision: str | None,
    upgrade: list[str],
    downgrade: list[str],
) -> str:
    def _body(lines: list[str]) -> str:
        return "\n".join(f"    {line}" for line in lines) or "    pass"

    return _REV_TEMPLATE.format(
        revision=revision,
        down_revision=repr(down_revision),
        upgrade=_body(upgrade),
        downgrade=_body(downgrade),
    )


def _build_script_dir(tmp_path: Path, *, broken_downgrade: bool) -> Path:
    """造一个两 revision 的迁移目录；env.py 复制真的（隔离逻辑就在它配合下生效）。"""
    root = tmp_path / "fake_alembic"
    versions = root / "versions"
    versions.mkdir(parents=True)
    shutil.copy(_BACKEND / "alembic" / "env.py", root / "env.py")

    (versions / "fake0001_create.py").write_text(
        _rev(
            "fake0001",
            None,
            [
                (
                    'op.create_table("smoke_fake_item", '
                    'sa.Column("id", sa.Integer, primary_key=True))'
                ),
            ],
            ['op.drop_table("smoke_fake_item")'],
        ),
        encoding="utf-8",
    )
    # 真名是 ck_smoke_fake_item_qty_positive（命名约定补前缀）；
    # broken 版本传全名 → 被再补一次前缀 → DROP 一个不存在的约束，正是 item 185 的形状。
    drop_name = (
        "ck_smoke_fake_item_qty_positive" if broken_downgrade else "qty_positive"
    )
    (versions / "fake0002_check.py").write_text(
        _rev(
            "fake0002",
            "fake0001",
            [
                'op.add_column("smoke_fake_item", sa.Column("qty", sa.Integer))',
                'op.create_check_constraint("qty_positive", "smoke_fake_item", "qty > 0")',
            ],
            [
                f'op.drop_constraint("{drop_name}", "smoke_fake_item", type_="check")',
                'op.drop_column("smoke_fake_item", "qty")',
            ],
        ),
        encoding="utf-8",
    )
    return root


async def _require_live_db() -> None:
    """连不上库就 skip（与 `tests/test_owner_agenda_db.py` 同口径）。"""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings

    engine: Any = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - 连不上只表示本机无库
        pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
    finally:
        await engine.dispose()


async def _schema_exists(schema: str) -> bool:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings

    engine: Any = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            found = await conn.scalar(
                text("SELECT 1 FROM pg_namespace WHERE nspname = :name"),
                {"name": schema},
            )
        return found is not None
    finally:
        await engine.dispose()


async def test_broken_downgrade_is_reported_as_failure(tmp_path: Path) -> None:
    await _require_live_db()
    script_dir = _build_script_dir(tmp_path, broken_downgrade=True)

    report = await run_smoke(script_location=script_dir)

    assert report.ok is False
    assert report.public_untouched is True
    failures = report.failures()
    assert len(failures) == 1, [s.revision for s in failures]
    bad = failures[0]
    assert (bad.direction, bad.revision) == ("downgrade", "fake0002")
    # 真异常原文：被命名约定再补一次前缀的约束名
    assert "ck_smoke_fake_item_ck_smoke_fake_item_qty_positive" in bad.error
    assert "does not exist" in bad.error
    # 定位到出错的迁移文件与行
    assert "fake0002_check.py" in bad.location
    # 再 upgrade 的两条都成功，说明失败之前链路是通的（不是环境问题）
    assert [s.status for s in report.steps if s.direction == "upgrade"] == ["ok", "ok"]
    # 临时 schema 跑完就删，不留在库里
    assert await _schema_exists(report.schema) is False


async def test_correct_downgrade_passes_roundtrip(tmp_path: Path) -> None:
    await _require_live_db()
    script_dir = _build_script_dir(tmp_path, broken_downgrade=False)

    report = await run_smoke(script_location=script_dir)

    assert report.ok is True, report.failures()
    assert report.public_untouched is True
    directions = [s.direction for s in report.steps]
    assert directions == ["upgrade", "upgrade", "downgrade", "downgrade", "recover", "recover"]
    assert await _schema_exists(report.schema) is False
