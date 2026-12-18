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
import tempfile
import uuid
from typing import IO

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


def _spawn_upgrade(
    url: str, *, stdout: IO[str], wait_ms: int = 900_000
) -> subprocess.Popen[str]:
    """启动一路升级，输出写到调用方给的临时文件而不是 PIPE。

    Windows 上 venv 的 `python.exe` 是启动器，会再起一个真正的解释器子进程；
    两路都继承 PIPE 时曾出现父进程等启动器、启动器等孙进程、孙进程等管道被读的
    死锁（DB 里能看到一路停在 `idle in transaction`，两路都不退出）。临时文件
    不依赖读端持续消费，断言仍读完整输出。
    """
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
        stdout=stdout,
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
    with (
        tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log1,
        tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace") as log2,
    ):
        procs = [
            _spawn_upgrade(scratch_db, stdout=log1),
            _spawn_upgrade(scratch_db, stdout=log2),
        ]
        outputs: list[str] = []
        codes: list[int] = []
        for proc, log in zip(procs, (log1, log2), strict=True):
            try:
                code = proc.wait(timeout=900)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=30)
                code = 124
            log.seek(0)
            outputs.append(log.read())
            codes.append(code)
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


def test_advisory_lock_is_mutex_within_one_database_only(scratch_db: str) -> None:
    """advisory lock 按库隔离：同键在两张库各自能拿，同库第二路拿不到。

    评审 P2 实测修正了之前文档里的错误前提（曾写作「advisory lock 是集群级的」）。
    env.py 的键带 `current_database()` 只为让 `pg_locks` 诊断查询只命中本库，
    不是跨库隔离的来源；这里把真正的互斥范围固化成测试：
    **同库互斥、跨库无关、同库不同 schema 也互斥**（后者是设计意图，不在本用例内）。
    """
    key = "hashtextextended('ashare-arena:alembic:' || current_database(), 0)"

    async def _run() -> None:
        base = _pg_dsn(scratch_db).rsplit("/", 1)[0]
        admin = base + "/postgres"
        other = f"arena_miglock_scope_{uuid.uuid4().hex[:10]}"
        conn = await asyncpg.connect(admin)
        try:
            await conn.execute(f'CREATE DATABASE "{other}"')
        finally:
            await conn.close()
        a1 = await asyncpg.connect(_pg_dsn(scratch_db))
        a2 = await asyncpg.connect(_pg_dsn(scratch_db))
        b1 = await asyncpg.connect(base + "/" + other)
        try:
            assert await a1.fetchval(f"SELECT pg_try_advisory_lock({key})") is True
            assert await a2.fetchval(f"SELECT pg_try_advisory_lock({key})") is False, (
                "同一张库上第二路必须拿不到锁"
            )
            assert await b1.fetchval(f"SELECT pg_try_advisory_lock({key})") is True, (
                "不同库天然隔离（锁按 database 打标），不应互相阻塞"
            )
        finally:
            for c in (a1, a2, b1):
                await c.close()
            conn = await asyncpg.connect(admin)
            try:
                await conn.execute(f'DROP DATABASE IF EXISTS "{other}" WITH (FORCE)')
            finally:
                await conn.close()

    asyncio.run(_run())


def test_lock_connection_server_keepalive_readback() -> None:
    """取锁连接下发的**服务端** keepalive GUC 必须真的生效（`SHOW` / `pg_settings` 回读）。

    评审 P2-1：客户端 socket keepalive 缩短不了服务端的僵尸锁窗口——PG 默认
    `tcp_keepalives_idle=7200s`（约 2h 才判对端已死、释放会话锁）。这里用 env.py 实际
    传给 asyncpg 的同一份 `LOCK_KEEPALIVE_SERVER_SETTINGS` 建连，回读必须是 60/10/3/30000。

    `tcp_user_timeout` 的 `SHOW` 值在 WSL1（Linux 4.4.0 Microsoft 内核）恒为 `-1`：
    Postgres 二进制支持该 GUC，但内核没有 `TCP_USER_TIMEOUT`，服务端日志会记
    `getsockopt(TCP_USER_TIMEOUT) failed: Protocol not available`。因此：
    - 始终精确断言 `application_name` 与三个 keepalive（不受内核能力影响）；
    - 始终查 `pg_settings`，要求 `reset_val='30000'` 且 `source='client'`——证明建连启动参数
      被 PG 接受且就是这个值，即使内核不支持也能抓配置回归；
    - `SHOW` 在支持平台上必须回 `30000`；只有恰好回 `-1` 时按内核能力受限放行，
      其它值（含 0 / 空 / 配置漂移）一律失败。
    """
    from app.shared.infra.migration_lock_timeout import LOCK_KEEPALIVE_SERVER_SETTINGS

    async def _run() -> tuple[dict[str, str], dict[str, str]]:
        conn = await asyncpg.connect(
            _pg_dsn(_template_url()),
            server_settings=dict(LOCK_KEEPALIVE_SERVER_SETTINGS),
        )
        try:
            got = {}
            for guc in (
                "application_name",
                "tcp_keepalives_idle",
                "tcp_keepalives_interval",
                "tcp_keepalives_count",
                "tcp_user_timeout",
            ):
                got[guc] = await conn.fetchval(f"SHOW {guc}")
            meta = await conn.fetchrow(
                "SELECT reset_val, source FROM pg_settings "
                "WHERE name = 'tcp_user_timeout'"
            )
            assert meta is not None
            return got, {
                "reset_val": str(meta["reset_val"]),
                "source": str(meta["source"]),
            }
        finally:
            await conn.close()

    got, timeout_meta = asyncio.run(_run())
    assert got["application_name"] == "alembic-migration-lock"
    assert got["tcp_keepalives_idle"] == "60"
    assert got["tcp_keepalives_interval"] == "10"
    assert got["tcp_keepalives_count"] == "3"
    assert timeout_meta == {"reset_val": "30000", "source": "client"}, (
        f"取锁连接未接受 tcp_user_timeout 启动参数：{timeout_meta}"
    )
    if got["tcp_user_timeout"] == "-1":
        # 已知平台能力限制（WSL1 内核无 TCP_USER_TIMEOUT）。上面的 pg_settings 断言已
        # 证明启动参数被 PG 接受；这里不是无条件跳过，只放行 `-1` 这一种受限回读。
        return
    assert got["tcp_user_timeout"] == "30000", got


def test_lock_timeout_is_transaction_scoped_not_session() -> None:
    """`lock_timeout` 必须按事务生效（SET LOCAL）：会话级会打断 autocommit 块里的 CIC。

    结构断言：env.py 里不许再出现会话级 `SET lock_timeout`，实现只在
    `app/shared/infra/migration_lock_timeout.py`（行为用例见 test_migration_lock_timeout.py）。
    """
    src = (BACKEND / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "apply_per_transaction_lock_timeout" in src
    assert "SET lock_timeout" not in src, (
        "会话级 SET lock_timeout 会覆盖 autocommit_block 里的 CREATE INDEX CONCURRENTLY，"
        "打断它留下 indisvalid=false 的索引（评审 P1）"
    )
    assert "pg_try_advisory_lock" in src, (
        "等待必须用 pg_try_advisory_lock 轮询：阻塞版会让等待者停在事务里，"
        "把 CREATE INDEX CONCURRENTLY（20261264）挡住"
    )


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
