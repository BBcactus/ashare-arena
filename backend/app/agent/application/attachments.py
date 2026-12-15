"""消息附件（`docs/chat-ui.md` §4.3）：上传到本地盘，消息里挂 `storage_key`。

房间与单聊共用一套：`scope` 是落盘目录名——房间是 `room_{id}`、单聊是 `chat_{agent_id}`
（历史房间 key 是纯数字 `{room_id}`，正则仍兼容）。两步式：先 `POST .../attachments`
落盘拿 `storage_key`，发消息时把 `attachments=[{storage_key,name,size_bytes,mime}]`
带上，服务端校验后落库关联。好处是「先传后发」——图片能立刻预览，失败也不产生半条消息。
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from uuid import UUID

from app.agent.domain.attachment_cleanup import StoredAttachmentFile
from app.agent.domain.models import (
    ATTACHMENT_MIME_ALLOWLIST,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_ATTACHMENTS_TOTAL_BYTES,
)
from app.core.config import settings
from app.shared.kernel.errors import DomainError, InvalidArgument
from app.shared.kernel.uuid_values import UUID_TEXT_PATTERN

#: `{scope}/{32 位 hex}{后缀}`——只认自己生成的形状，避免把任意路径塞进库。
#: scope 允许 `123`（历史房间）、`room_123`、`chat_<uuid>`。
STORAGE_KEY_RE = re.compile(rf"^(\d+|room_\d+|chat_{UUID_TEXT_PATTERN})/([0-9a-f]{{32}})(\.[a-z0-9]{{1,8}})?$")
_EXT_RE = re.compile(r"^[A-Za-z0-9]{1,8}$")


def room_scope(room_id: int) -> str:
    return str(room_id)  # 兼容已落库的历史 key


def chat_scope(agent_id: UUID) -> str:
    return f"chat_{agent_id}"


class AttachmentTooLarge(DomainError):
    """413：单文件或单条合计超限。"""

    http_status = 413

    def __init__(self, message: str) -> None:
        super().__init__(message, code="attachment.too_large")


class AttachmentTypeDenied(DomainError):
    """415：不在白名单里的 MIME。"""

    http_status = 415

    def __init__(self, message: str) -> None:
        super().__init__(message, code="attachment.type_denied")


class AttachmentMultipleFiles(DomainError):
    """400：同一请求里出现多个 `file` part。

    重复 part 会被 multipart 解析器完整 spool，而端点只用到最后一个——匿名/恶意
    客户端可以用「一个正常 part + 一个超大 part」把解析成本放大到体上限。这里在
    第二个 file part 的头部出现时就拒绝，正文不再读。
    """

    http_status = 400

    def __init__(
        self, message: str = "一次只能上传一个附件（同一请求里出现了多个 file part）"
    ) -> None:
        super().__init__(message, code="attachment.multiple_files")


class AttachmentMalformed(DomainError):
    """400：multipart 解析失败 / 缺 `file` part / 夹带额外字段。"""

    http_status = 400

    def __init__(self, message: str) -> None:
        super().__init__(message, code="attachment.malformed")


def attachment_kind(mime: str) -> str:
    """图片内联展示，其余按文件卡片。"""
    return "image" if (mime or "").startswith("image/") else "file"


def oversize_error() -> AttachmentTooLarge:
    """单文件超限的统一错误（落盘与上传读取共用同一条文案）。"""
    return AttachmentTooLarge(
        f"单个文件不能超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)}MB"
    )


class UploadReader(Protocol):
    """我们需要的 `UploadFile` 最小面：只读 `size` 与异步 `read(n)`。"""

    size: int | None

    async def read(self, size: int = -1) -> bytes: ...


async def read_upload_capped(
    file: UploadReader, *, limit: int = MAX_ATTACHMENT_BYTES
) -> bytes:
    """有界读取上传文件：超过单文件上限立即 413，不把整个文件读进内存。

    框架解析 multipart 时按实际写入字节累加 `size`（不是客户端自报的头），先信它；
    再按 `limit + 1` 做一次有界读兜底——`size` 缺失或偏小时，多读的那一个字节就足以
    判定超限，绝不会把超限内容交给落盘逻辑。
    """
    if file.size is not None and file.size > limit:
        raise oversize_error()
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise oversize_error()
    return data


def safe_ext(filename: str) -> str:
    suffix = Path(filename or "").suffix.lstrip(".")
    return f".{suffix.lower()}" if _EXT_RE.match(suffix or "") else ""


_NAMESPACE_SAFE = re.compile(r"[^A-Za-z0-9_.-]")


def _safe_namespace(value: str) -> str:
    """命名空间只允许安全字符：`../x` / 空格 / 斜杠一律清洗，不造路径穿越。"""
    return _NAMESPACE_SAFE.sub("_", (value or "").strip()).strip("._-")


def _database_name(database_url: str) -> str:
    """从 SQLAlchemy DSN 取库名，兼容 Unix socket 与无库名的写法。

    先砍 query 再取最后一段路径：`...://u:p@/db?host=/var/run/postgresql` 的
    库名在 query 前面，直接 `rsplit("/")` 会拿到 `postgresql`（复评 P3-1），
    多个 socket DSN 的库会共享同一 namespace，恰好破坏环境隔离；无库名时返回空，
    由调用方回落 `default`，不把账号/主机写进目录名。
    """
    raw = (database_url or "").strip()
    if "://" not in raw:
        return ""
    authority_and_path = raw.split("?", 1)[0].split("://", 1)[1]
    if "/" not in authority_and_path:
        return ""
    return authority_and_path.rsplit("/", 1)[-1]


def resolve_attachment_namespace(settings_obj=settings) -> str:
    """附件目录的环境命名空间：显式 `ATTACHMENT_DIR_NAMESPACE`，否则取库名。

    清理任务只扫本 namespace，因此同目录被 dev/测试/生产共享时不会用本库的引用
    集合删掉别的环境的文件；库名天然对应「引用集合属于哪个库」。库名为空时回落
    `default`。
    """
    explicit = _safe_namespace(settings_obj.attachment_dir_namespace)
    if explicit:
        return explicit
    return _safe_namespace(_database_name(settings_obj.database_url)) or "default"


@dataclass
class AttachmentStore:
    """本地盘存储：`{root}/{scope}/{uuid}{ext}`（root 已含 namespace）。

    显式传 `root`（单测/迁移脚本）时直接用该目录、不再套 namespace；生产用
    `AttachmentStore()` 时 root = `{ATTACHMENT_DIR}/{namespace}`。
    `legacy_root` 是加 namespace 之前的旧目录：`locate()/exists()/read()` 会回落到
    旧路径，改造前落盘的文件仍能下载；清理只扫新 root，不碰旧目录与别的 namespace。
    """

    root: Path | None = None
    namespace: str | None = None
    _legacy_root: Path | None = field(init=False, default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.root is None:
            base = Path(settings.attachment_dir)
            ns = self.namespace if self.namespace is not None else resolve_attachment_namespace()
            self.root = base / ns if ns else base
            self._legacy_root = base
        else:
            self.root = Path(self.root)
            self._legacy_root = self.root
        self.root = self.root.resolve()
        self._legacy_root = self._legacy_root.resolve()

    @property
    def legacy_root(self) -> Path:
        assert self._legacy_root is not None
        return self._legacy_root

    def _target(self, root: Path, storage_key: str) -> Path:
        match = STORAGE_KEY_RE.fullmatch(storage_key or "")
        if match is None:
            raise InvalidArgument("附件标识不合法")
        target = (root / match.group(1) / f"{match.group(2)}{match.group(3) or ''}").resolve()
        if not str(target).startswith(str(root)):
            raise InvalidArgument("附件标识不合法")
        return target

    def path(self, storage_key: str) -> Path:
        """把 key 还原成盘上路径（本 namespace）；形状不对或越界一律当不存在。"""
        assert self.root is not None  # `__post_init__` 已解析
        return self._target(self.root, storage_key)

    def locate(self, storage_key: str) -> Path | None:
        """先找本 namespace，再回落旧布局；都没有返回 None（下载据此 404）。"""
        current = self.path(storage_key)
        if current.is_file():
            return current
        if self.legacy_root != self.root:
            legacy = self._target(self.legacy_root, storage_key)
            if legacy.is_file():
                return legacy
        return None

    def save(self, *, scope: str, filename: str, mime: str, data: bytes) -> dict:
        mime = (mime or "").split(";")[0].strip() or "application/octet-stream"
        if mime not in ATTACHMENT_MIME_ALLOWLIST:
            raise AttachmentTypeDenied(f"不支持的文件类型：{mime}")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise oversize_error()
        key = f"{scope}/{uuid.uuid4().hex}{safe_ext(filename)}"
        target = self.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return {
            "storage_key": key,
            "name": (filename or "附件")[:200],
            "size_bytes": len(data),
            "mime": mime[:120],
            "kind": attachment_kind(mime),
        }

    def exists(self, storage_key: str) -> bool:
        try:
            return self.locate(storage_key) is not None
        except InvalidArgument:
            return False

    def read(self, storage_key: str) -> bytes:
        found = self.locate(storage_key)
        if found is not None:
            return found.read_bytes()
        return self.path(storage_key).read_bytes()  # 触发 FileNotFoundError（带路径）

    def iter_files(self) -> list[StoredAttachmentFile]:
        """附件目录里形状合法的落盘文件（孤儿清理用；其它文件一律不归清理管）。"""
        root = self.root
        assert root is not None  # `__post_init__` 已把 None 换成配置目录
        if not root.is_dir():
            return []
        found: list[StoredAttachmentFile] = []
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            key = path.relative_to(root).as_posix()
            if STORAGE_KEY_RE.fullmatch(key) is None:
                continue
            found.append(
                StoredAttachmentFile(
                    storage_key=key,
                    modified_at=datetime.fromtimestamp(
                        path.stat().st_mtime, tz=UTC
                    ),
                )
            )
        return found

    def remove(self, storage_key: str) -> bool:
        """删一个落盘文件；并发下已被删掉不算错误。返回是否真的删了。"""
        try:
            self.path(storage_key).unlink()
        except FileNotFoundError:
            return False
        return True


async def lock_upload_keys(repo: object, uploads: list[dict] | None) -> None:
    """发消息前锁住附件 key，直到本事务 commit（防清理任务删掉刚引用的文件）。

    清理侧在「复查引用 → 删文件 → commit」持有同一组锁（`shared/infra/advisory.py`），
    两边都按 key 排序；先拿锁的一方决定结果：发消息先 → 清理复查能看到引用；
    清理先 → 发消息的 `exists()` 看不到文件 → 422「附件已过期」，不会写悬空引用。
    内存仓储（单测 fake）没有跨进程清理竞态，跳过。
    """
    keys = sorted(
        {str(item.get("storage_key") or "") for item in (uploads or [])} - {""}
    )
    if not keys:
        return
    lock = getattr(repo, "lock_storage_keys", None)
    if lock is None:
        return
    await lock(keys)


def validate_uploads(*, scope: str, uploads: list[dict], store: AttachmentStore) -> list[dict]:
    """发消息时校验客户端回传的附件清单：数量、总大小、白名单、key 归属与落盘存在性。"""
    if not uploads:
        return []
    if len(uploads) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise InvalidArgument(f"一条消息最多 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件")
    cleaned: list[dict] = []
    total = 0
    for item in uploads:
        key = str(item.get("storage_key") or "")
        match = STORAGE_KEY_RE.fullmatch(key)
        if match is None or match.group(1) != str(scope):
            raise InvalidArgument("附件不属于这条对话")
        mime = str(item.get("mime") or "application/octet-stream")
        if mime not in ATTACHMENT_MIME_ALLOWLIST:
            raise AttachmentTypeDenied(f"不支持的文件类型：{mime}")
        if not store.exists(key):
            raise InvalidArgument("附件已过期，请重新上传")
        size = int(item.get("size_bytes") or 0)
        if size > MAX_ATTACHMENT_BYTES:
            raise oversize_error()
        total += size
        if total > MAX_ATTACHMENTS_TOTAL_BYTES:
            raise AttachmentTooLarge(
                f"单条消息附件合计不能超过 {MAX_ATTACHMENTS_TOTAL_BYTES // (1024 * 1024)}MB"
            )
        cleaned.append(
            {
                "storage_key": key,
                "name": str(item.get("name") or "附件")[:200],
                "size_bytes": size,
                "mime": mime,
                "kind": attachment_kind(mime),
            }
        )
    return cleaned
