"""workdir 里的记忆文件 + 服务端快照同步（item 243 S4，`docs/agent-memory.md` §3）。

agent 在 workdir 里直接读写 `AGENTS.md`、`SOUL.md`、`ROLE.md`、`MEMORY.md` 与主题文件；这里负责三件事：

1. **唤醒时下发**：拉服务端清单，本地缺失、或本地自上次同步后没改过且服务端
   `version` 更高，才原子写（`os.replace`）。本地有新改动但还没上传时**绝不覆盖**。
2. **轮末上传**：扫上述根文件与 `memory/**/*.md`，带 `base_version` 上传；409 时把
   服务端版本另存成 `*.server.md`，本地版本保留，并在下一轮 prompt 里告诉 agent。
   以前同步过、现在本地已经没有的路径，同一次轮末**推给服务端删除**——不删的话下次
   唤醒 `sync_from_server` 又会把原文补回来，agent 的「归档」永远做不完。
3. **索引**：把 `MEMORY.md` 的标题 + 每节首行压成 ≤2KB 的索引放进 prompt，全文让
   agent 用 Read 打开——prompt 里永远不塞全文。

同步状态存 `workdir/agent-<id>/.arena-meta.json`（base version + 上次同步的 sha），
它是本地缓存而不是事实：丢了最坏结果是多传一次/多下一份，服务端 `version` 仍然兜底。
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from app.agent.domain.memory_files import (
    MAX_MEMORY_FILE_BYTES,
    MEMORY_DIR_PREFIX,
    MEMORY_ROOT_PATH,
    MEMORY_SERVER_SUFFIX,
    WORKSPACE_SYNC_ROOT_PATHS,
    is_archive_path,
    is_reserved_memory_path,
    normalize_memory_path,
    sha256_of,
)
from app.agent.domain.session_digest import is_session_path
from app.agent.listener.client import MemoryFileConflict
from app.shared.kernel.errors import InvalidArgument

logger = logging.getLogger(__name__)

#: 本地同步状态文件（workdir 根目录；不进 `memory/**`，也不上传）。
MEMORY_META_FILE = ".arena-meta.json"
#: 索引硬上限（字符，按 Python len 算）。超过就截断并提示用 Read 看全文。
MEMORY_INDEX_MAX_CHARS = 4096
#: 索引里最多列多少个 MEMORY.md 小节（再多也放不下，截断提示兜底）。
MEMORY_INDEX_MAX_SECTIONS = 48
#: 索引里最多列多少个 memory/ 下的文件。
MEMORY_INDEX_MAX_FILES = 12
#: 每节首行截断长度。
MEMORY_INDEX_FIRST_LINE_CHARS = 140
#: `MEMORY.md` 里可选的「常驻」小节标题（`## 常驻`）。约定最多写几条短锚点、每条一个 `###`
#: 标题；索引把它们排到普通小节之前，这样文件再长、小节再多也先看到常驻锚点。不写这个
#: 小节的记忆文件按原样渲染，不要求迁移。这里不强制条数上限（「少而短」是写法约定）。
MEMORY_INDEX_RESIDENT_HEADING = "常驻"
#: 关掉同步的开关值（默认开；回滚时设 `ARENA_MEMORY_SYNC=0`）。
_MEMORY_SYNC_OFF = frozenset({"0", "off", "false", "no", "disabled"})


class MemoryFileClient(Protocol):
    """listener 需要的三个平台能力（`ArenaClient` 实现；测试用假客户端）。"""

    async def memory_files(self, agent_id: str) -> list[dict[str, Any]] | None: ...

    async def upload_memory_file(
        self, agent_id: str, *, path: str, content: str, base_version: int
    ) -> dict[str, Any]: ...

    async def delete_memory_file(
        self, agent_id: str, *, path: str
    ) -> dict[str, Any]: ...


@dataclass(slots=True)
class MemorySyncResult:
    """一次同步/上传的结果；`index` 直接拼进 prompt。"""

    index: str = ""
    synced: list[str] = field(default_factory=list)
    uploaded: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    oversized: list[str] = field(default_factory=list)
    error: str = ""


def memory_sync_enabled() -> bool:
    """`ARENA_MEMORY_SYNC=0/off/...` 时整块关闭（回滚开关，见 docs/agent-memory.md §6）。"""
    raw = os.environ.get("ARENA_MEMORY_SYNC", "1").strip().lower()
    return raw not in _MEMORY_SYNC_OFF


# --------------------------------------------------------------- 本地状态


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def meta_path(agent_dir: Path) -> Path:
    return agent_dir / MEMORY_META_FILE


def load_meta(agent_dir: Path) -> dict[str, Any]:
    """读同步状态；文件坏了就当空状态（多传一次，不会丢数据）。"""
    try:
        raw = json.loads(meta_path(agent_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "files": {}, "conflicts": {}, "templates": {}}
    if not isinstance(raw, dict):
        return {"version": 1, "files": {}, "conflicts": {}, "templates": {}}
    files = raw.get("files")
    conflicts = raw.get("conflicts")
    #: 平台模板的下发记录（`AGENTS.md` 的模板版本 + 写入 sha），与 `files` 的服务端快照
    #: 版本是两套：前者判「要不要刷新模板」，后者是上传的 `base_version`。
    templates = raw.get("templates")
    return {
        "version": 1,
        "files": files if isinstance(files, dict) else {},
        "conflicts": conflicts if isinstance(conflicts, dict) else {},
        "templates": templates if isinstance(templates, dict) else {},
    }


def save_meta(agent_dir: Path, meta: dict[str, Any]) -> None:
    _write_atomic(
        meta_path(agent_dir),
        json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=1),
    )


def _write_atomic(path: Path, text: str) -> None:
    """先写同目录临时文件再 `os.replace`：agent 随时可能在 Read，不能看到半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    tmp.write_bytes(text.encode("utf-8"))
    os.replace(tmp, path)


def _read_local(agent_dir: Path, rel: str) -> str | None:
    full = agent_dir / rel
    if not full.is_file():
        return None
    try:
        return full.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None


def scan_local_memory(agent_dir: Path) -> tuple[dict[str, str], list[str]]:
    """扫描可上传的工作区根文件与 `memory/**/*.md`。

    返回 `(路径→正文, 超限被跳过的路径)`。`*.server.md`（冲突副本）、隐藏段、
    超过单文件上限的文件都不上传——副本不是独立记忆，超限的交给 agent 自己拆。
    """
    files: dict[str, str] = {}
    oversized: list[str] = []
    for root_path in sorted(WORKSPACE_SYNC_ROOT_PATHS):
        root = agent_dir / root_path
        if not root.is_file():
            continue
        if root.stat().st_size > MAX_MEMORY_FILE_BYTES:
            oversized.append(root_path)
        else:
            content = _read_local(agent_dir, root_path)
            if content is not None:
                files[root_path] = content
    memory_dir = agent_dir / MEMORY_DIR_PREFIX.rstrip("/")
    if memory_dir.is_dir():
        for full in sorted(memory_dir.rglob("*.md")):
            if not full.is_file():
                continue
            rel = full.relative_to(agent_dir).as_posix()
            if is_session_path(rel):
                # 摘要由服务端生成、只读下发；上传会把撤回前/失权前的旧副本写回。
                continue
            if rel.endswith(MEMORY_SERVER_SUFFIX) or _has_hidden_segment(rel):
                continue
            if _validated_memory_path(rel) is None:
                continue
            if is_reserved_memory_path(rel):
                # 保留命名空间由服务端纪律用例维护：本地改动不上传（不能伪造 owner/复活撤销），
                # 唤醒时服务端版本会覆盖本地镜像，见 sync_from_server。
                continue
            if full.stat().st_size > MAX_MEMORY_FILE_BYTES:
                oversized.append(rel)
                continue
            content = _read_local(agent_dir, rel)
            if content is not None:
                files[rel] = content
    return files, oversized


def _has_hidden_segment(rel: str) -> bool:
    return any(segment.startswith(".") for segment in rel.split("/"))


def _validated_memory_path(path: str) -> str | None:
    """合法则返回归一化路径，否则 None（领域规则在 `domain/memory_files.py`）。"""
    try:
        return normalize_memory_path(path)
    except InvalidArgument:
        return None


def server_copy_path(path: str) -> str:
    """冲突副本的相对路径：`MEMORY.md` → `MEMORY.server.md`。"""
    return f"{path.removesuffix('.md')}{MEMORY_SERVER_SUFFIX}"


# ----------------------------------------------------------------- 索引


def build_memory_index(
    agent_dir: Path,
    *,
    notices: Sequence[str] = (),
    max_chars: int = MEMORY_INDEX_MAX_CHARS,
) -> str:
    """把本地记忆压成 ≤`max_chars` 的索引；没有任何记忆就返回空串（prompt 不加段）。

    冲突提示排在最前：它是「两份都在」的唯一出口，不能被截断吃掉。
    """
    lines: list[str] = []
    for path in pending_conflicts(agent_dir):
        copy_rel = server_copy_path(path)
        if not (agent_dir / copy_rel).is_file():
            continue  # 副本已被 agent 删掉 = 正在解除冲突，下一轮上传会收尾
        lines.append(
            f"⚠️ 记忆冲突：`{path}` 的服务端版本已另存为 `{copy_rel}`，本地版本保留；"
            "合并后删掉那个 .server.md 就会恢复上传。"
        )
    files, oversized = scan_local_memory(agent_dir)
    limit_kb = MAX_MEMORY_FILE_BYTES // 1024
    for path in oversized:
        lines.append(f"⚠️ `{path}` 超过 {limit_kb}KB，没有上传；请拆成 memory/ 下多个文件。")
    for notice in notices:
        lines.append(f"⚠️ {notice}")
    return memory_index_from_files(files, notices=lines, max_chars=max_chars)


def memory_index_from_files(
    files: dict[str, str], *, versions: dict[str, int] | None = None, notices: Sequence[str] = (), max_chars: int = MEMORY_INDEX_MAX_CHARS
) -> str:
    lines = list(notices)
    versions = versions or {}
    root_version = f" v{versions[MEMORY_ROOT_PATH]}" if MEMORY_ROOT_PATH in versions else ""
    root_content = files.get(MEMORY_ROOT_PATH)
    if root_content is not None:
        lines.append(
            f"**记忆索引**（`{MEMORY_ROOT_PATH}`{root_version} 的小节；全文用 Read 打开，别凭索引猜）："
        )
        lines.extend(_outline(root_content))
    # `memory/session/**` 是切会话摘要的派生材料，按设计不进默认唤醒索引（§8/§11）；
    # 要用时显式 `memory_search(source="session")` 或直接 Read。`memory/archive/**` 是
    # 平台模板被改过时的留档副本（listener 2.0），同样不进索引——否则「归档」会被当成
    # 现行结论读回来。回看用 Read 打开具体文件。
    # `memory/disciplines/**` 由场景记忆/纪律工具按「已确认生效」口径给正文与来源；
    # 通用索引只列路径会把 withdrawn/rejected 墓碑也带进来，还诱导模型去读文件而不是
    # 用服务端口径。要查候选/反例用 `discipline_list`/`memory_scene`。
    others = sorted(
        path
        for path in files
        if path.startswith(MEMORY_DIR_PREFIX)
        and not path.startswith("memory/session/")
        and not is_archive_path(path)
        and not is_reserved_memory_path(path)
    )
    if others:
        if not lines:
            lines.append("**记忆索引**（全文用 Read 打开，别凭索引猜）：")
        for path in others[:MEMORY_INDEX_MAX_FILES]:
            size_kb = len(files[path].encode("utf-8")) / 1024
            version = f" v{versions[path]}" if path in versions else ""
            lines.append(f"- `{path}`{version}（{size_kb:.1f}KB）")
        if len(others) > MEMORY_INDEX_MAX_FILES:
            lines.append(f"- …还有 {len(others) - MEMORY_INDEX_MAX_FILES} 个文件，用 Grep/Glob 找")
    if not lines:
        return ""
    return _fit(lines, max_chars)


def pending_conflicts(agent_dir: Path) -> list[str]:
    """还没解除的冲突路径（`.arena-meta.json` 里记着、副本还在的那批）。"""
    meta = load_meta(agent_dir)
    return sorted(str(path) for path in meta["conflicts"])


def _outline(content: str) -> list[str]:
    """标题 + 每个条目一行；`## 常驻` 的锚点优先进入索引。

    两种写法都支持：
    - `### 小标题` + 首行说明（模板约定）；
    - `- 一行一条` 的列表（agent 实际更常用）。
    常驻条目排最前且仍计入小节/字符上限；只有确实截掉/跳过了小节或字符
    超预算时才加截断提示（恰好上限不提示）；完整内容仍用 Read 打开。
    """
    lines = content.splitlines()
    headings: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        level = len(stripped) - len(stripped.lstrip("#"))
        heading = stripped.lstrip("#").strip()
        if heading:
            headings.append((index, level, heading))

    def section_end(pos: int) -> int:
        _, level, _ = headings[pos]
        for next_index, next_level, _ in headings[pos + 1 :]:
            if next_level <= level:
                return next_index
        return len(lines)

    resident_items: list[str] = []
    resident_lines: set[int] = set()
    for pos, (index, level, heading) in enumerate(headings):
        if not heading.startswith(MEMORY_INDEX_RESIDENT_HEADING):
            continue
        end_index = section_end(pos)
        anchors = [entry for entry in headings[pos + 1 :] if entry[0] < end_index]
        resident_lines.add(index)
        if anchors:
            for anchor_index, _, anchor_heading in anchors:
                resident_lines.add(anchor_index)
                first = _first_body_line(lines[anchor_index + 1 : end_index])
                resident_items.append(
                    f"- {anchor_heading}：{first}" if first else f"- {anchor_heading}"
                )
            continue
        bullets = _list_items(lines[index + 1 : end_index])
        if bullets:
            resident_items.extend(
                f"- {MEMORY_INDEX_RESIDENT_HEADING}：{item}" for item in bullets
            )
        else:
            first = _first_body_line(lines[index + 1 : end_index])
            resident_items.append(
                f"- {MEMORY_INDEX_RESIDENT_HEADING}：{first}"
                if first
                else f"- {MEMORY_INDEX_RESIDENT_HEADING}"
            )

    truncated = len(resident_items) > MEMORY_INDEX_MAX_SECTIONS
    items: list[str] = resident_items[:MEMORY_INDEX_MAX_SECTIONS]
    for pos, (index, _level, heading) in enumerate(headings):
        if index in resident_lines:
            continue
        if len(items) >= MEMORY_INDEX_MAX_SECTIONS:
            truncated = True
            break
        # 普通标题的正文只看到下一个任意级别标题为止，避免一级标题把子节列表当成自己的首行。
        end_index = headings[pos + 1][0] if pos + 1 < len(headings) else len(lines)
        bullets = _list_items(lines[index + 1 : end_index])
        if bullets:
            for item in bullets:
                if len(items) >= MEMORY_INDEX_MAX_SECTIONS:
                    truncated = True
                    break
                items.append(f"- {heading}：{item}")
        else:
            first = _first_body_line(lines[index + 1 : end_index])
            items.append(f"- {heading}：{first}" if first else f"- {heading}")
    if truncated:
        items.append("- …（小节太多，用 Read 看全文）")
    if items:
        return items
    # 没有 markdown 标题：取前两行非空文本当预览（很多 agent 会写成纯文本日记）。
    preview = [line.strip() for line in lines if line.strip()][:2]
    return [f"- 正文：{line[:MEMORY_INDEX_FIRST_LINE_CHARS]}" for line in preview]


def _list_items(lines: Sequence[str]) -> list[str]:
    """小节内的顶层列表项（`- ` / `* ` / `+ `），每项压成一条短句。"""
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith(("- ", "* ", "+ ")):
            continue
        text = stripped[2:].strip()
        if not text:
            continue
        if len(text) > MEMORY_INDEX_FIRST_LINE_CHARS:
            text = text[:MEMORY_INDEX_FIRST_LINE_CHARS] + "…"
        out.append(text)
    return out


def _first_body_line(lines: Sequence[str]) -> str:
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("#"):
            return ""
        text = stripped.lstrip("-*+> ").strip()
        if len(text) > MEMORY_INDEX_FIRST_LINE_CHARS:
            return text[:MEMORY_INDEX_FIRST_LINE_CHARS] + "…"
        return text
    return ""


def _fit(lines: list[str], max_chars: int) -> str:
    """按行累加，装不下就补一行截断提示；硬保证 `len(result) <= max_chars`。"""
    out: list[str] = []
    total = 0
    tail = "…（索引已截断，完整内容用 Read 打开）"
    for line in lines:
        cost = len(line) + 1
        if total + cost > max_chars:
            while out and total + len(tail) + 1 > max_chars:
                total -= len(out.pop()) + 1
            out.append(tail)
            break
        out.append(line)
        total += cost
    return "\n".join(out)[:max_chars]


# ------------------------------------------------------------- 下发 / 上传


async def sync_from_server(
    client: MemoryFileClient, agent_id: str, agent_dir: Path
) -> MemorySyncResult:
    """唤醒时按版本下发；本地有未上传改动时不覆盖。"""
    result = MemorySyncResult()
    listing = await client.memory_files(agent_id)
    if listing is None:
        result.error = "拉记忆清单失败，本轮沿用本地文件"
        return result
    meta = load_meta(agent_dir)
    changed = False
    seen: set[str] = set()
    for item in listing:
        path = _validated_memory_path(str(item.get("path") or ""))
        content = item.get("content")
        if path is None or not isinstance(content, str):
            continue
        seen.add(path)
        try:
            version = int(item.get("version") or 0)
        except (TypeError, ValueError):
            continue
        entry = meta["files"].get(path)
        entry_version = int(entry.get("version") or 0) if isinstance(entry, dict) else 0
        entry_sha = str(entry.get("sha256") or "") if isinstance(entry, dict) else ""
        local = _read_local(agent_dir, path)
        if is_reserved_memory_path(path):
            # 保留命名空间以服务端为准：始终同步服务端版本（含 withdrawn 墓碑），
            # 本地手改/删除既不会上传，也不会被当作撤销。
            if local != content or entry is None or entry_sha != sha256_of(content) or version != entry_version:
                _write_atomic(agent_dir / path, content)
                meta["files"][path] = {"version": version, "sha256": sha256_of(content)}
                meta["conflicts"].pop(path, None)
                result.synced.append(path)
                changed = True
            continue
        if local is None:
            _write_atomic(agent_dir / path, content)
            meta["files"][path] = {"version": version, "sha256": sha256_of(content)}
            meta["conflicts"].pop(path, None)
            result.synced.append(path)
            changed = True
            continue
        local_sha = sha256_of(local)
        if local_sha != entry_sha:
            # 本地改过还没上传：不能拿服务端版本盖掉它，轮末上传时按冲突处理。
            # 例外是「内容本来就一样、只是没记过版本」（首次升级 / 换机）：认领服务端
            # 版本号，否则每次上传都从 base 0 起步，白白吃一次 409。
            if local_sha == sha256_of(content):
                meta["files"][path] = {"version": version, "sha256": local_sha}
                meta["conflicts"].pop(path, None)
                changed = True
            continue
        if version > entry_version or local_sha != sha256_of(content):
            _write_atomic(agent_dir / path, content)
            meta["files"][path] = {"version": version, "sha256": sha256_of(content)}
            meta["conflicts"].pop(path, None)
            result.synced.append(path)
            changed = True
    # 服务端不再下发的摘要（撤回后正文已清、失权后整份被删）必须从本地删掉：
    # 否则 agent 仍能读到旧副本，普通同步也不会再上传它。
    for path in sorted(meta["files"]):
        if path in seen or not is_session_path(path):
            continue
        if (agent_dir / path).is_file():
            (agent_dir / path).unlink()
        meta["files"].pop(path, None)
        meta["conflicts"].pop(path, None)
        changed = True
    if changed:
        save_meta(agent_dir, meta)
    return result


async def upload_to_server(
    client: MemoryFileClient, agent_id: str, agent_dir: Path
) -> MemorySyncResult:
    """轮末上传本地改动；409 时保存服务端副本并记下冲突（不再自动重试同一条）。

    上传完再把「以前同步过、现在本地已删/已归档」的路径推给服务端删除（`_propagate_deletions`），
    否则下次唤醒会把原文补回来。
    """
    result = MemorySyncResult()
    files, oversized = scan_local_memory(agent_dir)
    result.oversized = oversized
    meta = load_meta(agent_dir)
    dirty = False
    for path in sorted(files):
        content = files[path]
        sha = sha256_of(content)
        entry = meta["files"].get(path)
        entry = entry if isinstance(entry, dict) else {}
        base_version = int(entry.get("version") or 0)
        conflict = meta["conflicts"].get(path)
        if isinstance(conflict, dict):
            conflict_sha = str(conflict.get("local_sha") or "")
            copy_rel = str(conflict.get("server_copy") or server_copy_path(path))
            unresolved = sha == conflict_sha and (agent_dir / copy_rel).is_file()
            if unresolved:
                # 两份都还在、本地也没改：保持现状，别每轮撞一次 409。
                result.conflicts.append(path)
                continue
            # 本地改过（合并了）或删掉了服务端副本（明确「本地为准」）：以当时看到的
            # 服务端版本为 base 重传；服务端若又变了，会再走一次 409 + 另存。
            base_version = int(conflict.get("server_version") or 0)
            meta["conflicts"].pop(path, None)
            dirty = True
        elif base_version > 0 and entry.get("sha256") == sha:
            continue
        try:
            fact = await client.upload_memory_file(
                agent_id, path=path, content=content, base_version=base_version
            )
        except MemoryFileConflict as exc:
            current = exc.current or {}
            copy_rel = server_copy_path(path)
            server_content = current.get("content")
            if isinstance(server_content, str):
                _write_atomic(agent_dir / copy_rel, server_content)
            meta["conflicts"][path] = {
                "at": _now_iso(),
                "server_version": int(current.get("version") or 0),
                "local_sha": sha,
                "server_copy": copy_rel,
            }
            result.conflicts.append(path)
            dirty = True
            logger.warning("记忆冲突 %s：服务端版本另存为 %s，本地保留", path, copy_rel)
            continue
        except Exception as exc:  # noqa: BLE001 - 上传失败不能影响本轮收尾
            result.error = f"上传记忆 {path} 失败：{exc}"
            logger.warning("上传记忆失败 path=%s err=%s", path, exc)
            break
        meta["files"][path] = {
            "version": int(fact.get("version") or 0),
            "sha256": str(fact.get("sha256") or sha),
        }
        meta["conflicts"].pop(path, None)
        result.uploaded.append(path)
        dirty = True
    if dirty:
        save_meta(agent_dir, meta)
    if not result.error:
        await _propagate_deletions(client, agent_id, agent_dir, files, meta, result)
    return result


async def _propagate_deletions(
    client: MemoryFileClient,
    agent_id: str,
    agent_dir: Path,
    present: dict[str, str],
    meta: dict[str, Any],
    result: MemorySyncResult,
) -> None:
    """把「同步过、现在本地已经没有」的路径推给服务端删除（幂等）。

    「删了」的判据只有一条：`.arena-meta.json` 记过这份快照，而本轮扫描本地没有它。
    防护（任何一条命中都不删）：
    - 本地一份记忆都没有：workdir 没挂载/换机器时会扫空，宁可这轮不动；
    - 路径本身还在（目录、符号链接、超限被扫描跳过、读不了的普通文件）；
    - `memory/` 整个目录不见了：分不清「挪到别处继续用」还是「挂载丢了」，留人工；
    - 冲突没解除且 `*.server.md` 还在：服务端那份是对方的版本，不能按删除处理；
    - 某次删除请求失败：记 `error` 并停手，剩下的下轮再推（meta 未动，可重试）。

    刚被 `sync_from_server` 补回的文件其实一定在 `present` 里（补回时已经原子写进本地），
    所以不会误判成删除；只有 agent 在补回后**又删了一次**才会走到这里，那正是要传播的
    删除意图（否则「补回→归档→补回」会无限循环）。
    """
    if not present:
        if meta["files"]:
            logger.warning(
                "本地没有任何记忆文件，跳过删除传播（workdir=%s）；确认要清空请显式删除",
                agent_dir,
            )
        return
    memory_dir = agent_dir / MEMORY_DIR_PREFIX.rstrip("/")
    dirty = False
    for path in sorted(meta["files"]):
        if path in present or _validated_memory_path(path) is None:
            continue
        if is_reserved_memory_path(path) or is_session_path(path):
            # 本地删了保留命名空间/服务端生成的文件：不推服务端删除（否则会抹掉已确认纪律、
            # 撤回墓碑或会话摘要），meta 保留，下一次唤醒由 sync_from_server 补回/清理权威版本。
            continue
        if (agent_dir / path).exists():
            continue
        if path.startswith(MEMORY_DIR_PREFIX) and not memory_dir.is_dir():
            logger.warning("memory/ 目录不存在，跳过删除 %s（避免误判挂载丢失）", path)
            continue
        conflict = meta["conflicts"].get(path)
        if isinstance(conflict, dict):
            copy_rel = str(conflict.get("server_copy") or server_copy_path(path))
            if (agent_dir / copy_rel).is_file():
                result.conflicts.append(path)
                continue
        try:
            fact = await client.delete_memory_file(agent_id, path=path)
        except Exception as exc:  # noqa: BLE001 - 删除失败不能影响本轮收尾
            result.error = f"删除记忆快照 {path} 失败：{exc}"
            logger.warning("删除记忆快照失败 path=%s err=%s", path, exc)
            break
        meta["files"].pop(path, None)
        meta["conflicts"].pop(path, None)
        result.deleted.append(path)
        dirty = True
        if not (fact or {}).get("deleted", True):
            logger.info("记忆快照 %s 服务端本来就没有（幂等）", path)
    if dirty:
        save_meta(agent_dir, meta)
