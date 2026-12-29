"""附件上传的内存上限（安全整改）：超限在落盘前拒绝，读取永远有界。

审计口径：`POST /chat/attachments` 与 `POST /rooms/{id}/attachments` 以前直接
`await file.read()`，10MB 上限要到 `AttachmentStore.save` 才检查——超大文件先整块
进内存。现在先看框架给的 `size`（实际解析字节数，不是客户端头），再按 `上限 + 1`
有界读兜底；`size` 缺失或偏小也只多读一个字节就能判定超限。

用例用 fake UploadFile 记录每次 `read(n)` 的长度：超大文件必须零次或一次「上限+1」
的读取，不能出现 `read(-1)`（整块读）。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.agent.api import rooms_routes
from app.agent.api import routes as agent_routes
from app.agent.api.uploads import UPLOAD_FIELD
from app.agent.application.attachments import (
    AttachmentStore,
    AttachmentTooLarge,
    read_upload_capped,
)
from app.agent.domain.models import MAX_ATTACHMENT_BYTES
from tests.identity_fixtures import agent_uuid

LIMIT = MAX_ATTACHMENT_BYTES


class FakeUpload:
    """最小 UploadFile 面：`size` 可伪造/缺失，`read(n)` 记录调用长度。"""

    def __init__(
        self,
        *,
        size: int | None,
        total: int,
        filename: str = "a.txt",
        content_type: str = "text/plain",
    ) -> None:
        self.size = size
        self.total = total
        self.filename = filename
        self.content_type = content_type
        self.reads: list[int] = []
        self.position = 0

    async def read(self, size: int = -1) -> bytes:
        self.reads.append(size)
        if size < 0:
            chunk = self.total - self.position
        else:
            chunk = min(size, self.total - self.position)
        self.position += chunk
        return b"x" * chunk


class FakeForm:
    """`request.form()` 返回的最小 FormData 面（本接口只收一个 file part）。"""

    def __init__(self, file: FakeUpload) -> None:
        self._items = [(UPLOAD_FIELD, file)]

    def multi_items(self) -> list[tuple[str, object]]:
        return list(self._items)

    async def close(self) -> None:
        pass


class FakeRequest:
    """只实现上传端点用到的 `Request.form()`；顺带断言上传契约。"""

    def __init__(self, file: FakeUpload) -> None:
        self.file = file

    async def form(
        self,
        *,
        max_files: int = 1000,
        max_fields: int = 1000,
        max_part_size: int = 1024 * 1024,
    ) -> FakeForm:
        assert max_files == 1, "上传端点必须只允许一个 file part"
        assert max_fields == 0, "上传端点不接受文本字段"
        return FakeForm(self.file)


async def test_read_upload_capped_rejects_on_size_before_reading() -> None:
    file = FakeUpload(size=LIMIT + 1, total=0)
    with pytest.raises(AttachmentTooLarge) as exc:
        await read_upload_capped(file)
    assert exc.value.code == "attachment.too_large"
    assert exc.value.http_status == 413
    assert file.reads == []  # 一次都没读


@pytest.mark.parametrize("size", [None, 1])  # size 缺失 / 被伪造得比实际小
async def test_read_upload_capped_bounded_read_catches_oversize(size: int | None) -> None:
    file = FakeUpload(size=size, total=LIMIT + 1)
    with pytest.raises(AttachmentTooLarge):
        await read_upload_capped(file)
    assert file.reads == [LIMIT + 1]  # 有界读，绝不 read(-1)


async def test_read_upload_capped_accepts_exactly_limit() -> None:
    file = FakeUpload(size=LIMIT, total=LIMIT)
    data = await read_upload_capped(file)
    assert len(data) == LIMIT
    assert file.reads == [LIMIT + 1]


def _dm_identity() -> SimpleNamespace:
    return SimpleNamespace(agent=SimpleNamespace(id=agent_uuid(7)))


async def test_dm_upload_rejects_oversize_without_reading(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(agent_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path))
    file = FakeUpload(size=LIMIT + 1, total=0)
    with pytest.raises(AttachmentTooLarge):
        await agent_routes.upload_chat_attachment(_dm_identity(), FakeRequest(file))
    assert file.reads == []
    assert list(tmp_path.iterdir()) == []  # 没落盘


@pytest.mark.parametrize("size", [None, 1])
async def test_dm_upload_bounded_read_catches_oversize(monkeypatch, tmp_path, size) -> None:
    monkeypatch.setattr(agent_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path))
    file = FakeUpload(size=size, total=LIMIT + 1)
    with pytest.raises(AttachmentTooLarge):
        await agent_routes.upload_chat_attachment(_dm_identity(), FakeRequest(file))
    assert file.reads == [LIMIT + 1]
    assert list(tmp_path.iterdir()) == []


async def test_dm_upload_accepts_normal_file(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(agent_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path))
    file = FakeUpload(size=4, total=4)
    result = await agent_routes.upload_chat_attachment(_dm_identity(), FakeRequest(file))
    item = result["data"]["fact"]
    assert item["size_bytes"] == 4
    assert file.reads == [LIMIT + 1]
    assert AttachmentStore(root=tmp_path).exists(item["storage_key"])


def _room_user() -> SimpleNamespace:
    return SimpleNamespace(user=SimpleNamespace(id=5))


def _patch_room(monkeypatch, tmp_path) -> list[tuple[int, int]]:
    calls: list[tuple[int, int]] = []

    @asynccontextmanager
    async def session_scope():
        yield object()

    class GetRoom:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, *, room_id: int, owner_user_id: int) -> None:
            calls.append((room_id, owner_user_id))

    monkeypatch.setattr(rooms_routes, "session_scope", session_scope)
    monkeypatch.setattr(rooms_routes, "SqlRoomRepository", lambda session: session)
    monkeypatch.setattr(rooms_routes, "GetRoom", GetRoom)
    monkeypatch.setattr(rooms_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path))
    return calls


async def test_room_upload_rejects_oversize_without_reading(monkeypatch, tmp_path) -> None:
    calls = _patch_room(monkeypatch, tmp_path)
    file = FakeUpload(size=LIMIT + 1, total=0)
    with pytest.raises(AttachmentTooLarge):
        await rooms_routes.upload_room_attachment(3, _room_user(), FakeRequest(file))
    assert calls == [(3, 5)]  # 归属校验仍在读取之前
    assert file.reads == []
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("size", [None, 1])
async def test_room_upload_bounded_read_catches_oversize(monkeypatch, tmp_path, size) -> None:
    _patch_room(monkeypatch, tmp_path)
    file = FakeUpload(size=size, total=LIMIT + 1)
    with pytest.raises(AttachmentTooLarge):
        await rooms_routes.upload_room_attachment(3, _room_user(), FakeRequest(file))
    assert file.reads == [LIMIT + 1]
    assert list(tmp_path.iterdir()) == []


async def test_room_upload_accepts_normal_file(monkeypatch, tmp_path) -> None:
    _patch_room(monkeypatch, tmp_path)
    file = FakeUpload(size=4, total=4)
    result = await rooms_routes.upload_room_attachment(3, _room_user(), FakeRequest(file))
    item = result["data"]["fact"]
    assert item["size_bytes"] == 4
    assert item["storage_key"].startswith("3/")
    assert file.reads == [LIMIT + 1]

async def test_room_upload_releases_db_session_while_reading_body(
    monkeypatch, tmp_path
) -> None:
    """慢上传不能占着 DB 会话：读 multipart 必须发生在 session_scope 之外。

    评审 P2-1：原实现把 `read_single_upload` 放在 `async with session_scope()` 里，
    30 个慢上传就能把连接池占满。这里用计数版 session_scope + 阻塞的 form 复现：
    所有请求都卡在读 body 时，active 必须为 0（会话已退出），释放后各自落盘成功。
    """
    concurrency = 5
    active = 0
    blocked = 0
    all_blocked = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def counting_session():
        nonlocal active
        active += 1
        try:
            yield object()
        finally:
            active -= 1

    class GetRoom:
        def __init__(self, repo) -> None:
            pass

        async def execute(self, *, room_id: int, owner_user_id: int) -> None:
            pass

    class SlowForm(FakeForm):
        pass

    class SlowRequest:
        async def form(
            self,
            *,
            max_files: int = 1000,
            max_fields: int = 1000,
            max_part_size: int = 1024 * 1024,
        ) -> FakeForm:
            nonlocal blocked
            assert max_files == 1 and max_fields == 0
            blocked += 1
            if blocked == concurrency:
                all_blocked.set()
            await release.wait()
            return SlowForm(FakeUpload(size=4, total=4))

    monkeypatch.setattr(rooms_routes, "session_scope", counting_session)
    monkeypatch.setattr(rooms_routes, "SqlRoomRepository", lambda session: session)
    monkeypatch.setattr(rooms_routes, "GetRoom", GetRoom)
    monkeypatch.setattr(
        rooms_routes, "AttachmentStore", lambda: AttachmentStore(root=tmp_path)
    )

    tasks = [
        asyncio.create_task(
            rooms_routes.upload_room_attachment(room_id, _room_user(), SlowRequest())
        )
        for room_id in range(1, concurrency + 1)
    ]
    await asyncio.wait_for(all_blocked.wait(), timeout=2)

    assert active == 0, "读 multipart 时仍占着 DB 会话（慢上传会耗尽连接池）"

    release.set()
    results = await asyncio.gather(*tasks)
    assert active == 0
    assert [item["data"]["fact"]["size_bytes"] for item in results] == [4] * concurrency
