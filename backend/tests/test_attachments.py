"""房间附件（`docs/chat-ui.md` §4.3）：落盘、key 校验、两步式绑定。"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.agent.application.attachments import (
    AttachmentStore,
    AttachmentTooLarge,
    AttachmentTypeDenied,
    attachment_kind,
    safe_ext,
    validate_uploads,
)
from app.agent.domain.models import (
    ATTACHMENT_MIME_ALLOWLIST,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
)
from app.shared.kernel.errors import InvalidArgument


def test_store_saves_under_room_dir(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    item = store.save(room_id=7, filename="复盘.PNG", mime="image/png", data=b"png-bytes")

    assert item["kind"] == "image"
    assert item["name"] == "复盘.PNG"
    assert item["size_bytes"] == 9
    assert item["storage_key"].startswith("7/")
    assert item["storage_key"].endswith(".png")  # 后缀小写
    assert store.exists(item["storage_key"])
    assert store.read(item["storage_key"]) == b"png-bytes"


def test_store_rejects_bad_keys_without_raising_on_exists(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    for key in ("../../etc/passwd", "7/../1/deadbeef", "x/0" * 4, ""):
        with pytest.raises(InvalidArgument):
            store.path(key)
        assert store.exists(key) is False


def test_store_rejects_oversize_file(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    with pytest.raises(AttachmentTooLarge) as exc:
        store.save(
            room_id=1,
            filename="big.bin",
            mime="application/pdf",
            data=b"x" * (MAX_ATTACHMENT_BYTES + 1),
        )
    assert exc.value.code == "room.attachment_too_large"
    assert exc.value.http_status == 413


def test_store_rejects_disallowed_mime(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    with pytest.raises(AttachmentTypeDenied) as exc:
        store.save(room_id=1, filename="a.zip", mime="application/zip", data=b"PK")
    assert exc.value.http_status == 415
    assert not list(tmp_path.glob("*/*"))  # 校验在写盘之前

    # 带 charset 的参数要剥掉再判断
    item = store.save(room_id=1, filename="a.txt", mime="text/plain; charset=utf-8", data=b"hi")
    assert item["mime"] == "text/plain"


def test_safe_ext_and_kind() -> None:
    assert safe_ext("a.csv") == ".csv"
    assert safe_ext("no-ext") == ""
    assert safe_ext("weird.na me") == ""
    assert attachment_kind("image/webp") == "image"
    assert attachment_kind("application/pdf") == "file"


def _upload(tmp_path: Path, room_id: int = 3, filename: str = "a.txt") -> dict:
    store = AttachmentStore(root=tmp_path)
    return store.save(room_id=room_id, filename=filename, mime="text/plain", data=b"hi")


def test_validate_uploads_checks_room_mime_and_existence(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    good = _upload(tmp_path, room_id=3)
    ok = validate_uploads(room_id=3, uploads=[good], store=store)
    assert ok[0]["storage_key"] == good["storage_key"]
    assert ok[0]["kind"] == "file"

    with pytest.raises(InvalidArgument):
        validate_uploads(room_id=4, uploads=[good], store=store)  # 别的房间

    denied = dict(good, mime="application/zip")
    with pytest.raises(AttachmentTypeDenied) as exc:
        validate_uploads(room_id=3, uploads=[denied], store=store)
    assert exc.value.code == "room.attachment_type_denied"

    with pytest.raises(InvalidArgument):
        validate_uploads(room_id=3, uploads=[dict(good, storage_key="3/" + "0" * 32)], store=store)


def test_validate_uploads_limits_count_and_total(tmp_path: Path) -> None:
    store = AttachmentStore(root=tmp_path)
    item = _upload(tmp_path)
    with pytest.raises(InvalidArgument):
        validate_uploads(
            room_id=3,
            uploads=[item] * (MAX_ATTACHMENTS_PER_MESSAGE + 1),
            store=store,
        )

    heavy = dict(item, size_bytes=MAX_ATTACHMENT_BYTES)
    with pytest.raises(AttachmentTooLarge):
        validate_uploads(room_id=3, uploads=[heavy] * 3, store=store)


@pytest.mark.parametrize("mime", sorted(ATTACHMENT_MIME_ALLOWLIST))
def test_allowlist_covers_common_types(mime: str) -> None:
    assert isinstance(mime, str) and "/" in mime
