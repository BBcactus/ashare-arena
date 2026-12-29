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
from collections import Counter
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
    down_revision: str | tuple[str, ...] | None,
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


def _build_merge_script_dir(tmp_path: Path) -> Path:
    """造一个菱形迁移图：base → 左右两支 → merge → 再一条（item 68）。

    真实迁移链里 `20261265_watch_execution_merge` 的 `down_revision` 是 tuple；
    脚本若把 tuple `str()` 后当目标传给 `command.downgrade`，Alembic 报
    `Can't locate revision`，从 merge 点开始的降级腿全红。
    """
    root = tmp_path / "fake_alembic_merge"
    versions = root / "versions"
    versions.mkdir(parents=True)
    shutil.copy(_BACKEND / "alembic" / "env.py", root / "env.py")

    (versions / "fake1001_base.py").write_text(
        _rev(
            "fake1001",
            None,
            [
                (
                    'op.create_table("smoke_merge_item", '
                    'sa.Column("id", sa.Integer, primary_key=True))'
                ),
            ],
            ['op.drop_table("smoke_merge_item")'],
        ),
        encoding="utf-8",
    )
    (versions / "fake1002a_left.py").write_text(
        _rev(
            "fake1002a",
            "fake1001",
            ['op.add_column("smoke_merge_item", sa.Column("left_col", sa.Integer))'],
            ['op.drop_column("smoke_merge_item", "left_col")'],
        ),
        encoding="utf-8",
    )
    (versions / "fake1002b_right.py").write_text(
        _rev(
            "fake1002b",
            "fake1001",
            ['op.add_column("smoke_merge_item", sa.Column("right_col", sa.Integer))'],
            ['op.drop_column("smoke_merge_item", "right_col")'],
        ),
        encoding="utf-8",
    )
    (versions / "fake1003_merge.py").write_text(
        _rev("fake1003_merge", ("fake1002a", "fake1002b"), [], []),
        encoding="utf-8",
    )
    (versions / "fake1004_after.py").write_text(
        _rev(
            "fake1004",
            "fake1003_merge",
            ['op.add_column("smoke_merge_item", sa.Column("after_col", sa.Integer))'],
            ['op.drop_column("smoke_merge_item", "after_col")'],
        ),
        encoding="utf-8",
    )
    return root


#: 深度 ≥2 菱形图的全部 revision（base → 左支 → 右支 → merge → 尾）。
_DEEP_MERGE_REVS = (
    "fake2001",
    "fake2002a1",
    "fake2002a2",
    "fake2002b1",
    "fake2002b2",
    "fake2003_merge",
    "fake2004",
)


def _trace_log(kind: str, revision: str) -> str:
    """迁移体里夹一条执行记录，用来断言每条 revision 恰好升降各一次。"""
    return (
        "op.execute("
        f"\"INSERT INTO smoke_step_trace (kind, revision) VALUES ('{kind}', '{revision}')\""
        ")"
    )


def _build_deep_merge_script_dir(tmp_path: Path) -> Path:
    """造一个两支深度均为 2 的菱形图（item 68 P2）。

    ```
    fake2001 ─┬─ fake2002a1 ── fake2002a2 ─┐
              └─ fake2002b1 ── fake2002b2 ─┴─ fake2003_merge ── fake2004
    ```

    深度 1 时「降到共同祖先」只会连带降另一支的一条，恰好是无害 no-op；
    深度 ≥2 时同样的顺序会对已经连带降掉的 revision 再发一次 downgrade，
    Alembic 报 `Destination ... is not a valid downgrade target` 假失败。
    每条迁移把自己的 upgrade/downgrade 执行写进 `smoke_step_trace`，
    测试据此断言「每条 revision 恰好降一次、升两次（首升 + 恢复）」。
    """
    root = tmp_path / "fake_alembic_deep_merge"
    versions = root / "versions"
    versions.mkdir(parents=True)
    shutil.copy(_BACKEND / "alembic" / "env.py", root / "env.py")

    def write(
        filename: str,
        revision: str,
        down_revision: str | tuple[str, ...] | None,
        upgrade: list[str],
        downgrade: list[str],
        *,
        auto_log: bool = True,
    ) -> None:
        (versions / filename).write_text(
            _rev(
                revision,
                down_revision,
                ([_trace_log("upgrade", revision)] if auto_log else []) + upgrade,
                downgrade + ([_trace_log("downgrade", revision)] if auto_log else []),
            ),
            encoding="utf-8",
        )

    write(
        "fake2001_base.py",
        "fake2001",
        None,
        [
            (
                'op.execute("CREATE TABLE IF NOT EXISTS smoke_step_trace '
                '(kind text, revision text)")'
            ),
            _trace_log("upgrade", "fake2001"),
            (
                'op.create_table("smoke_deep_item", '
                'sa.Column("id", sa.Integer, primary_key=True))'
            ),
        ],
        [
            _trace_log("downgrade", "fake2001"),
            'op.drop_table("smoke_deep_item")',
        ],
        auto_log=False,
    )
    for branch, column in (("a", "left"), ("b", "right")):
        write(
            f"fake2002{branch}1_step1.py",
            f"fake2002{branch}1",
            "fake2001",
            [f'op.add_column("smoke_deep_item", sa.Column("{column}1", sa.Integer))'],
            [f'op.drop_column("smoke_deep_item", "{column}1")'],
        )
        write(
            f"fake2002{branch}2_step2.py",
            f"fake2002{branch}2",
            f"fake2002{branch}1",
            [f'op.add_column("smoke_deep_item", sa.Column("{column}2", sa.Integer))'],
            [f'op.drop_column("smoke_deep_item", "{column}2")'],
        )
    write("fake2003_merge.py", "fake2003_merge", ("fake2002a2", "fake2002b2"), [], [])
    write(
        "fake2004_after.py",
        "fake2004",
        "fake2003_merge",
        ['op.add_column("smoke_deep_item", sa.Column("after_col", sa.Integer))'],
        ['op.drop_column("smoke_deep_item", "after_col")'],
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


async def _fetch_step_trace(schema: str) -> list[tuple[str, str]]:
    """读临时 schema 里假迁移写下的 (kind, revision) 执行记录。"""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings

    engine: Any = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            await conn.execute(text(f'SET search_path TO "{schema}", pg_catalog'))
            rows = (
                await conn.execute(text("SELECT kind, revision FROM smoke_step_trace"))
            ).all()
        return [(row[0], row[1]) for row in rows]
    finally:
        await engine.dispose()


async def _drop_schema(schema: str) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings

    engine: Any = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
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


async def test_downgrade_target_uses_single_parent_for_merge() -> None:
    """merge revision 的 down_revision 是 tuple，目标必须收敛成单个字符串（item 68）。"""
    from scripts.alembic_roundtrip_smoke import _downgrade_target

    class _Rev:
        def __init__(self, down_revision: str | tuple[str, ...] | None) -> None:
            self.down_revision = down_revision

    assert _downgrade_target(_Rev(None)) == "base"
    assert _downgrade_target(_Rev("fake0001")) == "fake0001"
    assert _downgrade_target(_Rev(("fake0002a", "fake0002b"))) == "fake0002a"


async def test_merge_revision_roundtrip(tmp_path: Path) -> None:
    """merge 点能往返：修复前目标被 `str()` 成 `"('a', 'b')"`，Alembic 直接报错。"""
    await _require_live_db()
    script_dir = _build_merge_script_dir(tmp_path)

    report = await run_smoke(script_location=script_dir)

    assert report.ok is True, report.failures()
    assert report.public_untouched is True
    merge_steps = [(s.direction, s.status) for s in report.steps if s.revision == "fake1003_merge"]
    assert merge_steps == [("upgrade", "ok"), ("downgrade", "ok"), ("recover", "ok")]
    assert await _schema_exists(report.schema) is False


async def test_deep_merge_branches_downgrade_each_revision_once(
    tmp_path: Path,
) -> None:
    """两支深度 ≥2 时按支遍历：每条 revision 恰好降一次，不得对已降的再发命令。

    修复前脚本按全局逆序逐条发 `downgrade(父 revision)`；第一支降到共同祖先时
    会把另一支整段连带降掉，随后再对已不存在的 revision 发命令，Alembic 报
    `Destination ... is not a valid downgrade target`，整条链假失败（P2）。
    """
    await _require_live_db()
    script_dir = _build_deep_merge_script_dir(tmp_path)

    report = await run_smoke(script_location=script_dir, keep_schema=True)
    try:
        assert report.ok is True, report.failures()
        assert report.public_untouched is True
        trace = await _fetch_step_trace(report.schema)
    finally:
        await _drop_schema(report.schema)

    downgrades = Counter(rev for kind, rev in trace if kind == "downgrade")
    upgrades = Counter(rev for kind, rev in trace if kind == "upgrade")
    assert dict(downgrades) == {rev: 1 for rev in _DEEP_MERGE_REVS}
    # 首轮 upgrade 一次 + 恢复腿再升一次（连带降掉的 revision 由 Alembic 补齐 ancestor 隐式升级）
    assert dict(upgrades) == {rev: 2 for rev in _DEEP_MERGE_REVS}
    assert await _schema_exists(report.schema) is False
