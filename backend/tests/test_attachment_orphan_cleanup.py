"""孤儿附件清理：只删「超期且没挂到任何消息」的落盘文件，已挂 / 新文件不动。

两步式上传先落盘、发消息时才把 `storage_key` 关联进 `chat_room_attachment` /
`dm_attachment`，中间失败会留下孤儿文件。清理任务按文件 mtime 判超期、
按两张附件表的 `storage_key` 集合判孤儿；`dry_run` 默认开（只统计不删）。
"""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta

from app.agent.application.attachment_cleanup import PurgeOrphanAttachments
from app.agent.application.attachments import AttachmentStore, chat_scope
from tests.identity_fixtures import agent_uuid

NOW = datetime.now(UTC)
OLD = time.time() - 48 * 3600


class FakeRepo:
    def __init__(self, referenced: set[str]) -> None:
        self._referenced = referenced
        self.audit: dict | None = None
        self.committed = False
        self.locked: list[str] = []

    async def referenced_storage_keys(self) -> set[str]:
        return set(self._referenced)

    async def lock_storage_keys(self, keys: list[str]) -> None:
        self.locked.append(list(keys))

    async def record_audit(self, *, action: str, detail: dict) -> None:
        self.audit = {"action": action, "detail": detail}

    async def commit(self) -> None:
        self.committed = True


def _save(store: AttachmentStore, *, scope: str, name: str, old: bool) -> dict:
    item = store.save(scope=scope, filename=name, mime="image/png", data=b"x")
    if old:
        path = store.path(item["storage_key"])
        os.utime(path, (OLD, OLD))
    return item


async def test_cleanup_deletes_only_old_unreferenced_files(tmp_path) -> None:
    store = AttachmentStore(root=tmp_path)
    orphan = _save(store, scope="7", name="orphan.png", old=True)
    attached = _save(store, scope=chat_scope(agent_uuid(7)), name="sent.png", old=True)
    recent = _save(store, scope="7", name="fresh.png", old=False)
    repo = FakeRepo({attached["storage_key"]})

    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24, dry_run=False
    ).execute(now=NOW)

    assert store.exists(orphan["storage_key"]) is False
    assert store.exists(attached["storage_key"]) is True
    assert store.exists(recent["storage_key"]) is True
    fact = result.fact
    assert fact["scanned"] == 3
    assert fact["expired"] == 2
    assert fact["deleted"] == 1
    assert fact["dry_run"] is False
    assert repo.audit is not None
    assert repo.audit["action"] == "system.attachment_orphan.cleanup"
    assert repo.committed is True


async def test_dry_run_reports_but_deletes_nothing(tmp_path) -> None:
    store = AttachmentStore(root=tmp_path)
    orphan = _save(store, scope="7", name="orphan.png", old=True)
    repo = FakeRepo(set())

    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24, dry_run=True
    ).execute(now=NOW)

    assert store.exists(orphan["storage_key"]) is True
    assert result.fact["dry_run"] is True
    assert result.fact["expired"] == 1
    assert result.fact["deleted"] == 0  # dry_run 不删，只报「本可删 N 个」
    assert result.fact["would_delete"] == 1


async def test_cleanup_ignores_files_outside_storage_key_shape(tmp_path) -> None:
    """附件目录里的人工文件（.gitkeep / 非 key 形状）不归清理任务管。"""
    store = AttachmentStore(root=tmp_path)
    stray = tmp_path / "notes.txt"
    stray.write_text("keep me")
    os.utime(stray, (OLD, OLD))
    repo = FakeRepo(set())

    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24
    ).execute(now=NOW)

    assert stray.exists()
    assert result.fact["scanned"] == 0
    assert result.fact["deleted"] == 0


async def test_retention_cutoff_is_hours_not_days(tmp_path) -> None:
    store = AttachmentStore(root=tmp_path)
    just_inside = store.save(scope="7", filename="a.png", mime="image/png", data=b"x")
    just_outside = store.save(scope="7", filename="b.png", mime="image/png", data=b"x")
    os.utime(
        store.path(just_inside["storage_key"]),
        (TIME_23H_AGO, TIME_23H_AGO),
    )
    os.utime(
        store.path(just_outside["storage_key"]),
        (TIME_25H_AGO, TIME_25H_AGO),
    )
    repo = FakeRepo(set())

    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24, dry_run=False
    ).execute(now=NOW)

    assert store.exists(just_inside["storage_key"]) is True
    assert store.exists(just_outside["storage_key"]) is False
    assert result.fact["deleted"] == 1


TIME_23H_AGO = time.time() - timedelta(hours=23).total_seconds()
TIME_25H_AGO = time.time() - timedelta(hours=25).total_seconds()

async def test_exactly_at_cutoff_is_not_expired(tmp_path) -> None:
    """边界：mtime 正好等于 cutoff 不算超期（判定是严格小于），不删。"""
    from app.agent.domain.attachment_cleanup import StoredAttachmentFile

    now = datetime(2026, 12, 15, 4, 25, tzinfo=UTC)
    cutoff = now - timedelta(hours=24)
    key = f"7/{'d' * 32}.png"
    removed: list[str] = []

    class FakeStore:
        def iter_files(self) -> list[StoredAttachmentFile]:
            return [StoredAttachmentFile(storage_key=key, modified_at=cutoff)]

        def remove(self, storage_key: str) -> bool:
            removed.append(storage_key)
            return True

    result = await PurgeOrphanAttachments(
        FakeStore(), FakeRepo(set()), retention_hours=24, dry_run=False
    ).execute(now=now)

    assert result.fact["expired"] == 0
    assert result.fact["deleted"] == 0
    assert removed == []


async def test_cleanup_rechecks_references_after_locking(tmp_path) -> None:
    """竞态：候选快照时未引用、拿锁后消息事务已提交 → 复查命中，不删。

    发消息侧在「校验存在 → 写引用 → commit」持同一组 advisory lock；清理侧必须先
    拿锁再复查引用，否则会删掉刚被引用、尚未提交的附件。
    """
    store = AttachmentStore(root=tmp_path)
    item = store.save(scope="7", filename="race.png", mime="image/png", data=b"x")
    os.utime(store.path(item["storage_key"]), (OLD, OLD))

    class RacingRepo(FakeRepo):
        def __init__(self) -> None:
            super().__init__(set())
            self.snapshots = 0

        async def referenced_storage_keys(self) -> set[str]:
            self.snapshots += 1
            # 第一次（无锁快照）没看到；拿锁后的第二次看到新提交的引用
            return set() if self.snapshots == 1 else {item["storage_key"]}

    repo = RacingRepo()
    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24, dry_run=False
    ).execute(now=NOW)

    assert repo.locked == [[item["storage_key"]]]  # 删除前确实拿了锁
    assert repo.snapshots == 2  # 锁内复查过引用
    assert store.exists(item["storage_key"]) is True
    assert result.fact["would_delete"] == 1
    assert result.fact["deleted"] == 0  # 复查命中 → 没删


async def test_large_orphan_backlog_is_cleaned_in_batches() -> None:
    """积压远超单事务锁上限时按批取锁/删除/提交（评审 P2-3：15k 把锁会 out of shared memory）。"""
    from app.agent.domain.attachment_cleanup import StoredAttachmentFile

    total = 450
    old = datetime.now(UTC) - timedelta(hours=48)

    class BulkStore:
        def __init__(self) -> None:
            self.files = [
                StoredAttachmentFile(storage_key=f"7/{i:032x}.png", modified_at=old)
                for i in range(total)
            ]
            self.removed: list[str] = []

        def iter_files(self) -> list[StoredAttachmentFile]:
            return list(self.files)

        def remove(self, storage_key: str) -> bool:
            self.removed.append(storage_key)
            return True

    class CountingRepo(FakeRepo):
        def __init__(self) -> None:
            super().__init__(set())
            self.lock_batches: list[int] = []
            self.commits = 0

        async def lock_storage_keys(self, keys: list[str]) -> None:
            self.lock_batches.append(len(keys))
            await super().lock_storage_keys(keys)

        async def commit(self) -> None:
            self.commits += 1

    store = BulkStore()
    repo = CountingRepo()
    result = await PurgeOrphanAttachments(
        store, repo, retention_hours=24, dry_run=False, batch_size=200
    ).execute(now=datetime.now(UTC))

    assert repo.lock_batches == [200, 200, 50]  # 3 批，不一次锁 450 把
    assert len(store.removed) == total
    assert repo.commits >= 3  # 每批都提交，释放 advisory lock
    assert result.fact["batches"] == 3
    assert result.fact["deleted"] == total
