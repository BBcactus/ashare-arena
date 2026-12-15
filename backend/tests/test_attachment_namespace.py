"""附件目录的环境命名空间（评审 P2-3）。

共享 `ATTACHMENT_DIR` 时，清理任务若只看「本库的附件引用集合」，会用本库的引用
去删别的环境（dev / 测试 / 生产）写在同一目录下的文件。修复：附件写入
`{attachment_dir}/{namespace}/{scope}/...`，namespace 默认取库名（或显式
`ATTACHMENT_DIR_NAMESPACE`），清理只扫本 namespace 子树。

迁移兼容：改造前的文件在 `{attachment_dir}/{scope}/...`（无 namespace），
`locate()/exists()/read()` 会回落到旧路径，下载不受影响；旧孤儿不自动删（人工处理）。
"""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime

from app.agent.application.attachment_cleanup import PurgeOrphanAttachments
from app.agent.application.attachments import (
    AttachmentStore,
    resolve_attachment_namespace,
)
from app.core.config import settings

OLD = time.time() - 48 * 3600
NOW = datetime.now(UTC)


class FakeRepo:
    def __init__(self, referenced: set[str]) -> None:
        self._referenced = referenced
        self.audit: dict | None = None

    async def referenced_storage_keys(self) -> set[str]:
        return set(self._referenced)

    async def lock_storage_keys(self, keys: list[str]) -> None:
        pass

    async def record_audit(self, *, action: str, detail: dict) -> None:
        self.audit = {"action": action, "detail": detail}

    async def commit(self) -> None:
        pass


def _configure(monkeypatch, tmp_path, *, db: str = "ashare_arena_test", namespace: str = ""):
    monkeypatch.setattr(settings, "attachment_dir", str(tmp_path))
    monkeypatch.setattr(
        settings, "database_url", f"postgresql+asyncpg://u:p@127.0.0.1:5432/{db}"
    )
    monkeypatch.setattr(settings, "attachment_dir_namespace", namespace)


def _write(path, data: bytes = b"x") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (OLD, OLD))


def test_default_namespace_is_database_name(monkeypatch, tmp_path) -> None:
    _configure(monkeypatch, tmp_path, db="ashare_arena_test")
    store = AttachmentStore()
    item = store.save(scope="7", filename="a.png", mime="image/png", data=b"x")

    assert store.root == (tmp_path / "ashare_arena_test").resolve()
    assert (tmp_path / "ashare_arena_test" / item["storage_key"]).is_file()
    # storage_key 形状不变（DB 行不用迁移）
    assert item["storage_key"].startswith("7/")


def test_explicit_namespace_overrides_database_name(monkeypatch, tmp_path) -> None:
    _configure(monkeypatch, tmp_path, db="ashare_arena", namespace="dev-a")
    store = AttachmentStore()
    item = store.save(scope="7", filename="a.png", mime="image/png", data=b"x")

    assert store.root == (tmp_path / "dev-a").resolve()
    assert (tmp_path / "dev-a" / item["storage_key"]).is_file()


def test_namespace_is_sanitized(monkeypatch, tmp_path) -> None:
    _configure(monkeypatch, tmp_path, namespace="../evil env")
    assert resolve_attachment_namespace(settings) == "evil_env"
    store = AttachmentStore()
    assert store.root == (tmp_path / "evil_env").resolve()


def test_legacy_layout_still_locatable(monkeypatch, tmp_path) -> None:
    """改造前落在 `{attachment_dir}/{scope}` 的文件仍能定位/读取（下载不 404）。"""
    _configure(monkeypatch, tmp_path, db="ashare_arena_test")
    key = f"7/{'a' * 32}.png"
    legacy = tmp_path / "7" / f"{'a' * 32}.png"
    _write(legacy, b"legacy-bytes")

    store = AttachmentStore()
    assert store.exists(key) is True
    assert store.read(key) == b"legacy-bytes"
    assert store.locate(key) == legacy.resolve()


def test_cleanup_only_touches_own_namespace(tmp_path) -> None:
    """同目录下别的环境（另一个 namespace）与旧布局的文件都不归本库清理。"""
    env_a = AttachmentStore(root=tmp_path / "env-a")
    env_b = AttachmentStore(root=tmp_path / "env-b")
    mine = env_a.save(scope="7", filename="orphan_a.png", mime="image/png", data=b"a")
    other = env_b.save(scope="7", filename="orphan_b.png", mime="image/png", data=b"b")
    legacy = tmp_path / "7" / f"{'c' * 32}.png"
    _write(legacy, b"legacy")
    for path in (
        env_a.path(mine["storage_key"]),
        env_b.path(other["storage_key"]),
        legacy,
    ):
        os.utime(path, (OLD, OLD))

    import asyncio

    asyncio.run(
        PurgeOrphanAttachments(
            env_a, FakeRepo(set()), retention_hours=24, dry_run=False
        ).execute(now=NOW)
    )

    assert env_a.exists(mine["storage_key"]) is False
    assert env_b.exists(other["storage_key"]) is True
    assert legacy.is_file()  # 旧布局/别的环境不归本库清理（显式 root 也不回落到父目录）

def test_unix_socket_dsn_uses_database_name(monkeypatch) -> None:
    """Unix socket DSN 的库名在 query 前（复评 P3-1）：不能解析成 `postgresql`。"""
    monkeypatch.setattr(settings, "attachment_dir_namespace", "")
    monkeypatch.setattr(
        settings,
        "database_url",
        "postgresql+asyncpg://u:p@/ashare_arena_sock?host=/var/run/postgresql",
    )
    assert resolve_attachment_namespace(settings) == "ashare_arena_sock"


def test_dsn_without_database_falls_back_to_default(monkeypatch) -> None:
    """无库名的 DSN 不能把账号/主机写进目录名，回落 `default`。"""
    monkeypatch.setattr(settings, "attachment_dir_namespace", "")
    for url in (
        "postgresql+asyncpg://u:p@127.0.0.1:5432",
        "postgresql+asyncpg://u:p@127.0.0.1:5432/",
    ):
        monkeypatch.setattr(settings, "database_url", url)
        assert resolve_attachment_namespace(settings) == "default"
