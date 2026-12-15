"""迁移安全契约：并发 `alembic upgrade` 的 advisory lock + 分库锁键。

真库集成：两路 `alembic upgrade head` 打**同一张临时库**必须全部成功，且不能出现
`UniqueViolation`（并发建 `alembic_version`）或死锁；去掉锁必须能复现失败（红→绿）。

为什么要独立建库：整条 141 迁移链跑一次约 6 分钟，而本文件的库是全空的；共用的
测试库已被 `alembic upgrade head` 升到 head，再并发升级只会各自 no-op，证明不了互斥。
整套用例只跑**两路**控制时长，4 路实测证据（39s、4/4 成功）记在 `docs/deployment.md`。
"""
from __future__ import annotations

import ast
import asyncio
import os
import pathlib
import subprocess
import sys
import uuid

import asyncpg
import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
VERSIONS = BACKEND / "alembic" / "versions"


def _template_url() -> str:
    url = os.environ.get("ARENA_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("迁移锁用例需要真库（ARENA_TEST_DATABASE_URL）")
    return url


def _pg_dsn(url: str) -> str:
    return url.replace("postgresql+asyncpg://", "postgresql://")


def _run_upgrade(url: str, *, wait_ms: int = 900_000) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": url,
            "ALEMBIC_LOCK_WAIT_MS": str(wait_ms),
            "ALL_PROXY": "",
            "all_proxy": "",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=1800,
    )


def _run_state_check(url: str) -> subprocess.CompletedProcess[str]:
    """`start-dev` 在 alembic 退出码 3 之后跑的那个「库是否已在 head」判定。"""
    return subprocess.run(
        [sys.executable, "-m", "scripts.check_alembic_at_head"],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": url,
            "ALL_PROXY": "",
            "all_proxy": "",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def _spawn_upgrade(url: str, *, wait_ms: int = 900_000) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "alembic", "-c", "alembic.ini", "upgrade", "head"],
        cwd=BACKEND,
        env={
            **os.environ,
            "DATABASE_URL": url,
            "ALEMBIC_LOCK_WAIT_MS": str(wait_ms),
            "ALL_PROXY": "",
            "all_proxy": "",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )


@pytest.fixture()
def scratch_db() -> str:
    """新建一张空库（同 PG 实例），用完 `DROP DATABASE ... WITH (FORCE)`。"""
    template = _template_url()
    # 交给 alembic 的 URL 保留 `+asyncpg`（env.py 用 async 引擎，没有同步驱动）；
    # 只在 asyncpg 直连时剥掉驱动后缀。
    pg_base = _pg_dsn(template).rsplit("/", 1)[0]
    app_base = template.rsplit("/", 1)[0]
    name = f"arena_miglock_{uuid.uuid4().hex[:12]}"

    async def _create() -> None:
        conn = await asyncpg.connect(pg_base + "/postgres")
        try:
            await conn.execute(f'CREATE DATABASE "{name}"')
        finally:
            await conn.close()

    async def _drop() -> None:
        conn = await asyncpg.connect(pg_base + "/postgres")
        try:
            await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await conn.close()

    try:
        asyncio.run(_create())
    except Exception as exc:  # noqa: BLE001 - 没有建库权限/连不上库都只表示「本机跑不了」
        pytest.skip(f"需要能 CREATE DATABASE 的真库：{exc}")
    try:
        yield app_base + "/" + name
    finally:
        asyncio.run(_drop())


def test_two_concurrent_upgrades_both_succeed(scratch_db: str) -> None:
    """两路并发 `upgrade head`：都成功，输出里没有 UniqueViolation / 死锁。

    升完后还要满足 `start-dev` 的续跑前提：`check_alembic_at_head` 必须判定「已在
    head」——否则退出码 3 之后脚本会拒绝启动。
    """
    procs = [_spawn_upgrade(scratch_db) for _ in range(2)]
    outputs = [proc.communicate(timeout=1800)[0] for proc in procs]
    codes = [proc.returncode for proc in procs]
    assert codes == [0, 0], "\n".join(outputs)
    combined = "\n".join(outputs)
    for marker in ("UniqueViolation", "deadlock detected", "already exists"):
        assert marker not in combined, combined[-4000:]

    state = _run_state_check(scratch_db)
    assert state.returncode == 0, state.stdout + state.stderr


def test_state_check_rejects_db_below_head(scratch_db: str) -> None:
    """空库（无 `alembic_version`）必须判「未到 head」：退出码 3 之后不能继续启动。"""
    state = _run_state_check(scratch_db)
    assert state.returncode == 1, state.stdout + state.stderr
    assert "不在 head" in state.stderr


def test_upgrade_then_lock_is_released(scratch_db: str) -> None:
    """升级完成后迁移锁必须已释放（下一路能直接拿）。"""
    result = _run_upgrade(scratch_db)
    assert result.returncode == 0, result.stdout + result.stderr

    async def _held() -> int:
        conn = await asyncpg.connect(_pg_dsn(scratch_db))
        try:
            return int(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE locktype='advisory' AND objsubid=1 "
                    "AND ((classid::bigint << 32) | objid::bigint) = "
                    "(hashtextextended('ashare-arena:alembic:' || current_database(), 0)"
                    "  & x'FFFFFFFFFFFFFFFF'::bigint)"
                )
                or 0
            )
        finally:
            await conn.close()

    assert asyncio.run(_held()) == 0


def test_lock_key_is_scoped_to_database() -> None:
    """锁键必须按库名分域：advisory lock 是集群级的，固定键会让不同库互相阻塞。"""
    src = (BACKEND / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "current_database()" in src, "锁键没有按库名分域"
    assert "pg_try_advisory_lock" in src, (
        "等待必须用 pg_try_advisory_lock 轮询：阻塞版会让等待者停在事务里，"
        "把 CREATE INDEX CONCURRENTLY（20261264）挡住"
    )
    assert "lock_timeout" in src


#: `check-migration.py` 的既有存量（baseline.txt）：历史迁移 import 过应用代码，
#: 允许继续存在，但不许新增。权威判据在脚本里，这里只是防「有人把逻辑搬进 versions/」。
_KNOWN_APP_IMPORT_OFFENDERS = {
    "20261120_e96689f307e0_security_pinyin_and_sector_meta.py:60",
}


def test_migration_files_do_not_import_app_code() -> None:
    """迁移文件不许**新增** import app.*（离线 `alembic upgrade --sql` 会崩）。"""
    offenders: set[str] = set()
    for path in sorted(VERSIONS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app."):
                offenders.add(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("app."):
                        offenders.add(f"{path.name}:{node.lineno}")
    new_offenders = offenders - _KNOWN_APP_IMPORT_OFFENDERS
    assert not new_offenders, f"迁移文件新增 import 应用代码：{sorted(new_offenders)}"
