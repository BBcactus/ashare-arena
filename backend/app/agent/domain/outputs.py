"""agent 产出的服务端索引与正文快照（item 243 S5，`docs/design/agent-capabilities.md` §3.7）。

分工：**workdir 里的 `outputs/<kind>/<date>-<slug>.md` 是草稿与历史文件**（agent 用
读写工具自己迭代），服务端 `agent_output` 只做索引 + 正文快照（前端列表/搜索/详情、
跨机器、按可见性分享）。与记忆快照（`memory_files.py`）同构，但**语义不同**：记忆是
agent 自己的长期上下文，产出是「要给人看的东西」，因此多了 `kind` / `title` / `visibility`。

领域规则（不是 HTTP 校验）：
- `kind` 只能是 `diary | plan_review | daily_review | research | note`；
- `slug` 是服务端索引键（`(agent_id, slug)` 唯一），URL 里直接用它；**不允许纯数字**
  （纯数字被当成 `id` 查询，见 `read_output` 的 ref 规则）；
- `path` 必须是 workdir 相对路径 `outputs/<kind>/<something>.md`，且 kind 段与参数一致；
- 正文 ≤256KB 存 PG；更大的存 `data/outputs/<agent_id>/<id>/content.md`，表里存相对路径；
- 可见性：`private`（默认，agent + owner）→ `owner`（owner 已确认）→ `room`（房间内共享）。
  **agent 不能自己把产出设为 room**；既使 agent 传了也直接拒绝，不静默回落——静默回落会让
  agent 以为已经分享出去。深度研究（`research`）分享前必须 owner 显式确认
  （`confirm_share=True`），因为可能含第三方版权内容。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol
from uuid import UUID

OUTPUT_KINDS: tuple[str, ...] = (
    "diary",
    "plan_review",
    "daily_review",
    "research",
    "note",
)
OUTPUT_VISIBILITIES: tuple[str, ...] = ("private", "owner", "room")
#: 正文行内（PG）上限；超过的落到 `data/outputs/<agent_id>/<id>/`。
MAX_OUTPUT_INLINE_BYTES = 256 * 1024
MAX_OUTPUT_TITLE_CHARS = 200
MAX_OUTPUT_SLUG_CHARS = 120
MAX_OUTPUT_PATH_CHARS = 300
OUTPUT_PATH_PREFIX = "outputs/"
OUTPUT_SUFFIX = ".md"
#: slug 允许字母（含中文）/数字/下划线/短横线/点；不允许空白与路径分隔符。

_SLUG_RE = re.compile(r"^[\w.\-]+$", re.UNICODE)


@dataclass(frozen=True, slots=True)
class AgentOutput:
    """一份产出的服务端快照。

    `version` 只在**正文变化**时 +1（改可见性/标题不动它）；`size_bytes` 是 UTF-8 字节数。
    `content_path` 非空表示正文在盘上（超 256KB），`content_md` 为空串。
    """

    id: int
    agent_id: UUID
    kind: str
    title: str
    slug: str
    content_md: str
    content_sha256: str
    content_path: str | None
    source_path: str | None
    visibility: str
    room_id: int | None
    as_of: datetime
    trace_id: str | None
    version: int
    size_bytes: int
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None = None
    #: 写入时的有效 run（服务端从 `X-Arena-Session` 解析，不接受客户端自报）。
    #: 承诺履约靠它把产物钉到某一次触发。
    run_id: int | None = None


def sha256_of(content: str) -> str:
    """正文的 sha256（按 UTF-8 字节算，服务端重算，不信任客户端上报）。"""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def byte_size(content: str) -> int:
    """UTF-8 字节数——上限按字节算，中文一个字 3 字节。"""
    return len(content.encode("utf-8"))


def normalize_kind(kind: str) -> str:
    from app.shared.kernel.errors import InvalidArgument

    value = (kind or "").strip()
    if value not in OUTPUT_KINDS:
        raise InvalidArgument(
            f"kind 只能是 {'/'.join(OUTPUT_KINDS)}", code="output.invalid_kind"
        )
    return value


def normalize_title(title: str) -> str:
    from app.shared.kernel.errors import InvalidArgument

    value = (title or "").strip()
    if not value:
        raise InvalidArgument("title 必填", code="output.invalid_title")
    if len(value) > MAX_OUTPUT_TITLE_CHARS:
        raise InvalidArgument(
            f"title 超过 {MAX_OUTPUT_TITLE_CHARS} 字符", code="output.invalid_title"
        )
    return value


def normalize_slug(slug: str) -> str:
    """校验 slug；纯数字拒绝（会和 `id` 查询混淆）。"""
    from app.shared.kernel.errors import InvalidArgument

    value = (slug or "").strip()
    if not value:
        raise InvalidArgument("slug 必填", code="output.invalid_slug")
    if len(value) > MAX_OUTPUT_SLUG_CHARS:
        raise InvalidArgument(
            f"slug 超过 {MAX_OUTPUT_SLUG_CHARS} 字符", code="output.invalid_slug"
        )
    if not _SLUG_RE.match(value) or ".." in value:
        raise InvalidArgument(
            "slug 只能含字母/数字/中文/下划线/短横线/点，且不能含 `..`",
            code="output.invalid_slug",
        )
    if value.isdigit():
        raise InvalidArgument(
            "slug 不能是纯数字（会与 id 查询混淆）", code="output.invalid_slug"
        )
    return value


def normalize_output_path(path: str) -> str:
    """校验 workdir 相对路径 `outputs/<kind>/<date>-<slug>.md`。"""
    from app.shared.kernel.errors import InvalidArgument

    raw = (path or "").strip()
    if not raw:
        raise InvalidArgument("path 必填（outputs/<kind>/<date>-<slug>.md）", code="output.invalid_path")
    if len(raw) > MAX_OUTPUT_PATH_CHARS:
        raise InvalidArgument(
            f"path 超过 {MAX_OUTPUT_PATH_CHARS} 字符", code="output.invalid_path"
        )
    if "\\" in raw or "\x00" in raw or ":" in raw:
        raise InvalidArgument("path 只能用 / 分隔且不能带盘符", code="output.invalid_path")
    if not raw.startswith(OUTPUT_PATH_PREFIX) or not raw.endswith(OUTPUT_SUFFIX):
        raise InvalidArgument(
            "path 必须形如 outputs/<kind>/<date>-<slug>.md", code="output.invalid_path"
        )
    segments = raw.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise InvalidArgument("path 不能含空段 / . / ..", code="output.invalid_path")
        if segment.startswith("."):
            raise InvalidArgument("path 不能含隐藏段", code="output.invalid_path")
    if len(segments) < 3:
        raise InvalidArgument(
            "path 必须至少是 outputs/<kind>/<文件名>.md", code="output.invalid_path"
        )
    return raw


def kind_from_path(path: str) -> str:
    """从 `outputs/<kind>/...` 取 kind 段（调用前先过 `normalize_output_path`）。"""
    return normalize_output_path(path).split("/")[1]


def slug_from_path(path: str) -> str:
    """`outputs/diary/2026-11-26-盘后复盘.md` → `2026-11-26-盘后复盘`。

    文件名（去掉 `.md`）就是 slug，**保留日期前缀**：日记/复盘每天同名（都叫「盘后复盘」），
    剥掉日期会让不同的日子挤成同一行互相覆盖。同一天重传才是同一份产出（版本 +1）。
    """
    return normalize_slug(normalize_output_path(path).split("/")[-1][: -len(OUTPUT_SUFFIX)])


def normalize_visibility(visibility: str) -> str:
    from app.shared.kernel.errors import InvalidArgument

    value = (visibility or "").strip()
    if value not in OUTPUT_VISIBILITIES:
        raise InvalidArgument(
            f"visibility 只能是 {'/'.join(OUTPUT_VISIBILITIES)}",
            code="output.invalid_visibility",
        )
    return value


def ensure_visibility_allowed(
    *,
    actor: Literal["agent", "owner"],
    kind: str,
    visibility: str,
    confirm_share: bool = False,
) -> str:
    """可见性闸门：agent 不能自设 room，research 分享需 owner 确认。

    返回最终可见性（就是入参，校验失败抛异常）。**不回落**：agent 传 room 直接 403，
    让它改 private 重试；静默回落会让 agent 以为已经分享成功。
    """
    from app.shared.kernel.errors import Forbidden

    if visibility not in OUTPUT_VISIBILITIES:
        normalize_visibility(visibility)  # 抛 InvalidArgument
    if actor == "agent" and visibility == "room":
        raise Forbidden(
            "agent 不能把产出设为 room：room 内共享只能由 owner 在用户端操作",
            code="output.visibility_forbidden",
        )
    sharing = visibility in ("owner", "room")
    if kind == "research" and sharing and not confirm_share:
        raise Forbidden(
            "深度研究（research）可能含第三方版权内容，分享前必须 owner 显式确认"
            "（confirm_share=true）",
            code="output.share_confirmation_required",
        )
    return visibility


class OutputContentStorePort(Protocol):
    """超 256KB 的正文落盘（`data/outputs/<agent_id>/<id>/content.md`）。"""

    def put(self, *, agent_id: UUID, output_id: int, content: str) -> str:
        """写盘并返回**相对路径**（落库用，不存绝对路径）。"""
        ...

    def read(self, path: str) -> str: ...

    def delete(self, path: str | None) -> None: ...
