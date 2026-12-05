"""记忆本地文件 + 服务端快照（item 243 S4，`docs/agent-memory.md` §3）。

覆盖验收点：首下发、版本更新、本地改动不被覆盖、轮末上传、409 冲突保留两份、
冲突解除后重传、单文件/总量超限拒绝、索引 ≤2KB、prompt 只带索引不带全文。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.agent.application.memory_files import ListMemoryFiles, ReadMemoryFile, WriteMemoryFile
from app.agent.domain.memory_files import (
    MAX_MEMORY_FILE_BYTES,
    MAX_MEMORY_TOTAL_BYTES,
    MemoryFile,
    byte_size,
    normalize_memory_path,
    sha256_of,
)
from app.agent.listener import workspace_files
from app.agent.listener.client import MemoryFileConflict
from app.agent.listener.memory_files import (
    MEMORY_INDEX_MAX_CHARS,
    MEMORY_META_FILE,
    build_memory_index,
    load_meta,
    memory_sync_enabled,
    pending_conflicts,
    scan_local_memory,
    server_copy_path,
    sync_from_server,
    upload_to_server,
)
from app.agent.listener.prompt import WakeContext, build_prompt_sections, render
from app.agent.listener.workspace_files import (
    AGENTS_TEMPLATE_VERSION,
    initialize_workspace_files,
)
from app.shared.kernel.errors import Conflict, InvalidArgument
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(7)


# ------------------------------------------------------------------ 假依赖


class FakeClient:
    """只实现 listener 需要的两个能力；上传成功即 `version+1`。"""

    def __init__(self, listing: list[dict] | None = None) -> None:
        self.listing = listing
        self.uploaded: list[dict] = []
        self.conflicts: dict[str, MemoryFileConflict] = {}

    async def memory_files(self, agent_id: int) -> list[dict] | None:
        assert agent_id == AGENT_ID
        return self.listing

    async def upload_memory_file(
        self, agent_id: int, *, path: str, content: str, base_version: int
    ) -> dict:
        assert agent_id == AGENT_ID
        conflict = self.conflicts.pop(path, None)
        if conflict is not None:
            raise conflict
        self.uploaded.append({"path": path, "content": content, "base_version": base_version})
        return {
            "path": path,
            "version": base_version + 1,
            "sha256": sha256_of(content),
            "size": byte_size(content),
        }


class FakeRepo:
    """内存版仓储：只实现用例用到的三个方法，语义与 SQL 实现一致。"""

    def __init__(self, files: dict[str, MemoryFile] | None = None) -> None:
        self.files = dict(files or {})
        self.committed = False

    async def commit(self) -> None:
        self.committed = True

    async def list_memory_files(self, agent_id: int) -> list[MemoryFile]:
        return [file for path, file in sorted(self.files.items())]

    async def get_memory_file(self, agent_id, path):
        file = self.files.get(path)
        return file if file is not None and file.agent_id == agent_id else None

    async def memory_files_size(self, agent_id: int, *, exclude_path: str | None = None) -> int:
        return sum(f.size for p, f in self.files.items() if p != exclude_path)

    async def write_memory_file(
        self,
        *,
        agent_id: int,
        path: str,
        content: str,
        sha256: str,
        size: int,
        base_version: int,
    ) -> tuple[MemoryFile | None, str]:
        current = self.files.get(path)
        if current is not None and current.version != base_version:
            return current, "conflict"
        if current is not None and current.sha256 == sha256:
            return current, "unchanged"
        row = MemoryFile(
            agent_id=agent_id,
            path=path,
            content=content,
            sha256=sha256,
            version=1 if current is None else current.version + 1,
            size=size,
            updated_at=datetime.now(UTC),
        )
        self.files[path] = row
        return row, "created" if current is None else "updated"


def _server_item(path: str, content: str, version: int) -> dict:
    return {
        "path": path,
        "content": content,
        "sha256": sha256_of(content),
        "version": version,
        "size": byte_size(content),
    }


def _repo_file(path: str, content: str, version: int = 1) -> MemoryFile:
    return MemoryFile(
        agent_id=AGENT_ID,
        path=path,
        content=content,
        sha256=sha256_of(content),
        version=version,
        size=byte_size(content),
        updated_at=datetime.now(UTC),
    )


# ------------------------------------------------------------ 路径与上限


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "../MEMORY.md",
        "CLAUDE.md",
        "README.md",
        "/MEMORY.md",
        "MEMORY.md/",
        "notes/a.md",
        "memory/a.txt",
        "memory//a.md",
        "memory/./a.md",
        "memory/.hidden/a.md",
        "memory/a.server.md",
        "memory\\a.md",
        "C:/MEMORY.md",
        "x" * 201,
    ],
)
def test_normalize_rejects_bad_paths(bad: str) -> None:
    with pytest.raises(InvalidArgument):
        normalize_memory_path(bad)


@pytest.mark.parametrize(
    "good", ["AGENTS.md", "SOUL.md", "MEMORY.md", "memory/notes/a.md", "memory/2026/q4.md"]
)
def test_normalize_accepts_memory_paths(good: str) -> None:
    assert normalize_memory_path(good) == good


async def test_write_rejects_oversized_file() -> None:
    repo = FakeRepo()
    with pytest.raises(InvalidArgument) as exc:
        await WriteMemoryFile(repo).execute(
            agent_id=AGENT_ID, path="MEMORY.md", content="x" * (MAX_MEMORY_FILE_BYTES + 1)
        )
    assert exc.value.code == "memory.too_large"
    assert repo.files == {}


async def test_write_rejects_oversized_total() -> None:
    # 先用 8 份 256KB 铺满 2MB，再写 1 字节就该被拒。
    chunk = "x" * MAX_MEMORY_FILE_BYTES
    repo = FakeRepo({f"memory/{i}.md": _repo_file(f"memory/{i}.md", chunk) for i in range(8)})
    assert sum(f.size for f in repo.files.values()) == MAX_MEMORY_TOTAL_BYTES
    with pytest.raises(InvalidArgument) as exc:
        await WriteMemoryFile(repo).execute(
            agent_id=AGENT_ID, path="memory/extra.md", content="x"
        )
    assert exc.value.code == "memory.too_large"
    assert "memory/extra.md" not in repo.files


async def test_write_conflict_returns_server_copy() -> None:
    repo = FakeRepo({"MEMORY.md": _repo_file("MEMORY.md", "服务端版本", version=3)})
    with pytest.raises(Conflict) as exc:
        await WriteMemoryFile(repo).execute(
            agent_id=AGENT_ID, path="MEMORY.md", content="本地版本", base_version=1
        )
    assert exc.value.code == "memory.conflict"
    current = exc.value.detail["current"]
    assert current["content"] == "服务端版本"
    assert current["version"] == 3


async def test_write_creates_then_unchanged() -> None:
    repo = FakeRepo()
    first = await WriteMemoryFile(repo).execute(
        agent_id=AGENT_ID, path="MEMORY.md", content="# 记忆\n- 一条\n"
    )
    assert first["created"] is True and first["version"] == 1
    again = await WriteMemoryFile(repo).execute(
        agent_id=AGENT_ID, path="MEMORY.md", content="# 记忆\n- 一条\n", base_version=1
    )
    assert again["changed"] is False and again["version"] == 1


async def test_list_returns_content_and_total() -> None:
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "abc"),
            "memory/a.md": _repo_file("memory/a.md", "de"),
        }
    )
    fact = await ListMemoryFiles(repo).execute(AGENT_ID)
    assert fact["count"] == 2
    assert fact["total_size"] == 5
    assert {item["path"] for item in fact["items"]} == {"MEMORY.md", "memory/a.md"}


# ------------------------------------------------------------- 唤醒下发


@pytest.mark.parametrize("cli", ["codex", "claude", "dsh", "workerbuddy"])
async def test_workspace_survives_reconnect_and_restores_snapshot(tmp_path: Path, cli: str) -> None:
    initialize_workspace_files(tmp_path, cli, "阿武")
    assert (tmp_path / "memory").is_dir()
    assert (tmp_path / "AGENTS.md").is_file()
    assert (tmp_path / "CLAUDE.md").exists() == (cli == "claude")
    if cli == "claude":
        assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8").strip() == "@AGENTS.md"
    soul = tmp_path / "SOUL.md"
    assert "阿武" in soul.read_text(encoding="utf-8")
    soul.write_text("我负责收盘复核。", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("owner约定", encoding="utf-8")
    snapshot = _server_item("MEMORY.md", "# 复盘\n每周五汇总。", 3)
    await sync_from_server(FakeClient([snapshot]), AGENT_ID, tmp_path)
    initialize_workspace_files(tmp_path, cli, "新显示名")
    assert soul.read_text(encoding="utf-8") == "我负责收盘复核。"
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == "owner约定"
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == snapshot["content"]
    assert load_meta(tmp_path)["files"]["MEMORY.md"]["version"] == 3


async def test_workspace_moves_between_machines(tmp_path: Path) -> None:
    old = tmp_path / "old"
    new = tmp_path / "new"
    initialize_workspace_files(old, "claude", "阿武")
    (old / "SOUL.md").write_text("和 owner 约好周五复盘。", encoding="utf-8")
    (old / "memory/watch.md").write_text("跟踪成交量。", encoding="utf-8")
    client = FakeClient([])
    await upload_to_server(client, AGENT_ID, old)
    paths = {"AGENTS.md", "SOUL.md", "MEMORY.md", "memory/watch.md"}
    assert {item["path"] for item in client.uploaded} == paths
    repo = FakeRepo()
    for item in client.uploaded:
        await WriteMemoryFile(repo).execute(agent_id=AGENT_ID, **item)
    client.listing = (await ListMemoryFiles(repo).execute(AGENT_ID))["items"]

    initialize_workspace_files(new, "codex", "新显示名")
    result = await sync_from_server(client, AGENT_ID, new)
    assert set(result.synced) == paths
    for path in paths:
        assert (new / path).read_text(encoding="utf-8") == (old / path).read_text(encoding="utf-8")
    assert (await upload_to_server(client, AGENT_ID, new)).uploaded == []
    index = build_memory_index(new)
    assert "memory/watch.md" in index
    assert "AGENTS.md" not in index and "SOUL.md" not in index


async def test_first_dispatch_writes_missing_files(tmp_path: Path) -> None:
    client = FakeClient([_server_item("MEMORY.md", "# 主题\n第一行\n", 2)])
    result = await sync_from_server(client, AGENT_ID, tmp_path)
    assert result.synced == ["MEMORY.md"]
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "# 主题\n第一行\n"
    meta = load_meta(tmp_path)
    assert meta["files"]["MEMORY.md"]["version"] == 2


async def test_higher_version_overwrites_untouched_local(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("旧版", encoding="utf-8")
    old = _server_item("MEMORY.md", "旧版", 2)
    await sync_from_server(FakeClient([old]), AGENT_ID, tmp_path)  # 记下 base
    # 本地没动过（sha 与 meta 一致），服务端升到 3 → 覆盖
    result = await sync_from_server(
        FakeClient([_server_item("MEMORY.md", "新版", 3)]), AGENT_ID, tmp_path
    )
    assert result.synced == ["MEMORY.md"]
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "新版"


async def test_local_unsynced_edits_are_not_overwritten(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("服务端旧版", encoding="utf-8")
    await sync_from_server(
        FakeClient([_server_item("MEMORY.md", "服务端旧版", 1)]), AGENT_ID, tmp_path
    )
    (tmp_path / "MEMORY.md").write_text("本地新写的", encoding="utf-8")
    result = await sync_from_server(
        FakeClient([_server_item("MEMORY.md", "服务端又改", 5)]), AGENT_ID, tmp_path
    )
    assert result.synced == []
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "本地新写的"


async def test_listing_failure_leaves_local_alone(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("本地", encoding="utf-8")
    result = await sync_from_server(FakeClient(None), AGENT_ID, tmp_path)
    assert result.error
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "本地"


# ------------------------------------------------------------- 轮末上传


async def test_upload_new_files_records_version(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("# 甲\n", encoding="utf-8")
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "b.md").write_text("乙\n", encoding="utf-8")
    (tmp_path / "memory" / "b.server.md").write_text("副本不上传\n", encoding="utf-8")
    client = FakeClient()
    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert sorted(result.uploaded) == ["MEMORY.md", "memory/b.md"]
    assert {item["path"] for item in client.uploaded} == {"MEMORY.md", "memory/b.md"}
    assert all(item["base_version"] == 0 for item in client.uploaded)
    meta = load_meta(tmp_path)
    assert meta["files"]["MEMORY.md"]["version"] == 1


async def test_upload_skips_unchanged_files(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("# 甲\n", encoding="utf-8")
    client = FakeClient()
    await upload_to_server(client, AGENT_ID, tmp_path)
    client.uploaded.clear()
    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.uploaded == []
    assert client.uploaded == []


async def test_upload_conflict_keeps_both_copies(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("本地版本\n", encoding="utf-8")
    client = FakeClient()
    client.conflicts["MEMORY.md"] = MemoryFileConflict(
        "版本冲突",
        current={
            "path": "MEMORY.md",
            "content": "服务端版本\n",
            "version": 4,
            "sha256": sha256_of("服务端版本\n"),
        },
    )
    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.conflicts == ["MEMORY.md"]
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "本地版本\n"
    assert (tmp_path / "MEMORY.server.md").read_text(encoding="utf-8") == "服务端版本\n"
    meta = load_meta(tmp_path)
    assert meta["conflicts"]["MEMORY.md"]["server_version"] == 4
    # 下一轮索引必须告诉 agent「两份都在」，且副本不能被当成独立记忆
    index = build_memory_index(tmp_path)
    assert "记忆冲突" in index and "MEMORY.server.md" in index
    assert "MEMORY.server.md" not in [p for p in scan_local_memory(tmp_path)[0]]


async def test_upload_conflict_not_retried_until_resolved(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("本地版本\n", encoding="utf-8")
    client = FakeClient()
    client.conflicts["MEMORY.md"] = MemoryFileConflict(
        "冲突", current={"content": "服务端版本\n", "version": 4}
    )
    await upload_to_server(client, AGENT_ID, tmp_path)
    client.uploaded.clear()
    # 本地和副本都没动：不该每轮再撞一次 409
    second = await upload_to_server(client, AGENT_ID, tmp_path)
    assert second.conflicts == ["MEMORY.md"]
    assert client.uploaded == []


async def test_upload_after_agent_deletes_server_copy_resolves(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("本地版本\n", encoding="utf-8")
    client = FakeClient()
    client.conflicts["MEMORY.md"] = MemoryFileConflict(
        "冲突", current={"content": "服务端版本\n", "version": 4}
    )
    await upload_to_server(client, AGENT_ID, tmp_path)
    (tmp_path / "MEMORY.server.md").unlink()  # agent 看过并合并，删掉副本 = 以本地为准
    client.uploaded.clear()
    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.uploaded == ["MEMORY.md"]
    assert client.uploaded[0]["base_version"] == 4
    assert pending_conflicts(tmp_path) == []
    assert "记忆冲突" not in build_memory_index(tmp_path)


async def test_upload_oversized_file_is_skipped(tmp_path: Path) -> None:
    (tmp_path / "memory").mkdir()
    big = tmp_path / "memory" / "big.md"
    big.write_text("x" * (MAX_MEMORY_FILE_BYTES + 1), encoding="utf-8")
    client = FakeClient()
    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.oversized == ["memory/big.md"]
    assert client.uploaded == []
    assert "超过 256KB" in build_memory_index(tmp_path)


async def test_manual_meta_does_not_break_sync(tmp_path: Path) -> None:
    (tmp_path / MEMORY_META_FILE).write_text("{不是 json", encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text("# 甲\n", encoding="utf-8")
    result = await upload_to_server(FakeClient(), AGENT_ID, tmp_path)
    assert result.uploaded == ["MEMORY.md"]


# ----------------------------------------------------------------- 索引


def test_index_outline_has_heading_and_first_line(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text(
        "# 交易风格\n我偏右侧交易，不做逆势。\n\n## 观察池\n- 600519 贵州茅台\n",
        encoding="utf-8",
    )
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "notes.md").write_text("笔记\n", encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "交易风格：我偏右侧交易" in index
    assert "观察池：600519 贵州茅台" in index
    assert "memory/notes.md" in index
    assert "不做逆势" in index  # 首行本身要在
    assert len(index) <= MEMORY_INDEX_MAX_CHARS


def test_index_truncates_to_budget(tmp_path: Path) -> None:
    body = "\n".join(f"## 第{i}节\n{'内容' * 60}\n" for i in range(200))
    (tmp_path / "MEMORY.md").write_text(body, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert len(index) <= MEMORY_INDEX_MAX_CHARS
    assert "索引已截断" in index


def test_index_empty_when_no_memory(tmp_path: Path) -> None:
    assert build_memory_index(tmp_path) == ""


def test_index_plain_text_without_headings(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("没有标题的日记\n第二行\n", encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "没有标题的日记" in index


def test_server_copy_path() -> None:
    assert server_copy_path("MEMORY.md") == "MEMORY.server.md"
    assert server_copy_path("memory/notes/a.md") == "memory/notes/a.server.md"


def test_sync_switch_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARENA_MEMORY_SYNC", "0")
    assert memory_sync_enabled() is False
    monkeypatch.setenv("ARENA_MEMORY_SYNC", "1")
    assert memory_sync_enabled() is True


# ----------------------------------------------------------------- prompt


def _wake_ctx() -> WakeContext:
    return WakeContext(
        agent_id=AGENT_ID,
        agent_name="grunt",
        session_id="s-1",
        origin="scheduler",
        access="held",
        event_type="market.limit_up",
        event_payload={"code": "600001"},
        mandate={"max_position_pct": 0.2},
        max_held_orders_per_day=5,
        now_text="2026-11-27 10:30:00",
    )


def test_prompt_carries_index_only() -> None:
    text = "**记忆索引**（`MEMORY.md` 的小节；全文用 Read 打开）：\n- 交易风格：右侧"
    sections = build_prompt_sections(_wake_ctx(), memory_index=text)
    # item 273 S1：system 12 段在前（角色 / 打法也在 system），动态段 situation 最后。
    # item 273 S3：事件增量是独立顶层段，跟在 situation 之后（这个 ctx 没有 event_delta
    # 计数 → 只有「用 event_list 查」的入口行；没有行情快照 → market_stream 整段省略）。
    assert [section.key for section in sections] == [
        "platform",
        "who",
        "role",
        "playbook",
        "capabilities",
        "workspace",
        "tools",
        "subscriptions",
        "config",
        "closing",
        "situation",
        "memory",
        "event_delta",
    ]
    memory = next(section for section in sections if section.key == "memory")
    assert text in memory.text


def test_prompt_unchanged_without_index() -> None:
    ctx = _wake_ctx()
    assert render(build_prompt_sections(ctx)) == render(
        build_prompt_sections(ctx, memory_index="")
    )


async def test_nested_topic_upload_is_listed_and_readable_on_server(tmp_path: Path) -> None:
    """递归扫描 → 真实写入用例 → 服务端清单与单文件读取，保留目录与正文。"""
    paths = {
        "memory/复盘/2026/12-03.md": "# 复盘\n当日完整结论。\n",
        "memory/行业/芯片.md": "# 芯片\n**主题证据**\n",
    }
    for path, content in paths.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    repo = FakeRepo()

    class UploadClient:
        async def upload_memory_file(self, agent_id, **kwargs):
            return await WriteMemoryFile(repo).execute(agent_id=agent_id, **kwargs)

    uploaded = await upload_to_server(UploadClient(), AGENT_ID, tmp_path)
    assert set(uploaded.uploaded) == set(paths)
    assert uploaded.error == ""
    listing = await ListMemoryFiles(repo).execute(AGENT_ID)
    assert {file["path"] for file in listing["items"]} == set(paths)
    for path, content in paths.items():
        detail = await ReadMemoryFile(repo).execute(AGENT_ID, path)
        assert detail["path"] == path and detail["content"] == content
        assert detail["version"] == 1 and detail["sha256"] == sha256_of(content)
        assert detail["size"] == byte_size(content)


# ------------------------------------------------- AGENTS.md 模板更新（item 435）
#
# AGENTS.md 是平台模板：listener 升级（模板版本变高）时刷新；被改过的先备份再覆盖；
# SOUL.md / MEMORY.md 归 agent 自己维护，任何情况下都不动。


def _bump_template_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace_files, "AGENTS_TEMPLATE_VERSION", AGENTS_TEMPLATE_VERSION + 1)


def _backup_paths(agent_dir: Path) -> list[Path]:
    archive = agent_dir / "memory" / "archive"
    return sorted(archive.glob("AGENTS.md.bak-*.md")) if archive.is_dir() else []


def test_agents_template_written_on_first_connect(tmp_path: Path) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    text = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "## 长期记忆" in text and "## 记忆整理" in text
    assert "status: outdated" in text
    assert "由 listener 随版本自动更新" in text
    meta = load_meta(tmp_path)
    assert meta["templates"]["AGENTS.md"]["version"] == AGENTS_TEMPLATE_VERSION
    assert meta["templates"]["AGENTS.md"]["sha256"] == sha256_of(text)
    assert _backup_paths(tmp_path) == []


def test_agents_template_same_version_keeps_agent_edits(tmp_path: Path) -> None:
    initialize_workspace_files(tmp_path, "codex", "grunt")
    edited = (tmp_path / "AGENTS.md").read_text(encoding="utf-8") + "\n我加的本地备注\n"
    (tmp_path / "AGENTS.md").write_text(edited, encoding="utf-8")

    initialize_workspace_files(tmp_path, "codex", "grunt")

    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == edited
    assert _backup_paths(tmp_path) == []


def test_agents_template_refresh_keeps_untouched_file_without_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    before = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")

    _bump_template_version(monkeypatch)
    initialize_workspace_files(tmp_path, "claude", "grunt")

    meta = load_meta(tmp_path)
    assert meta["templates"]["AGENTS.md"]["version"] == AGENTS_TEMPLATE_VERSION + 1
    # 内容没变：模板原样重写即可，没有「被改过」就没有备份
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == before
    assert _backup_paths(tmp_path) == []


def test_agents_template_refresh_backs_up_edited_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    edited = "# grunt\n\nowner 手改的约定：只做主板\n"
    (tmp_path / "AGENTS.md").write_text(edited, encoding="utf-8")

    _bump_template_version(monkeypatch)
    initialize_workspace_files(tmp_path, "claude", "grunt")

    backups = _backup_paths(tmp_path)
    assert len(backups) == 1
    assert backups[0].name == f"AGENTS.md.bak-{date.today():%Y%m%d}.md"
    assert backups[0].read_text(encoding="utf-8") == edited  # 改过的内容一字不丢
    refreshed = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    assert "## 记忆整理" in refreshed and "owner 手改的约定" not in refreshed
    assert _backup_paths(tmp_path) == backups  # 再启动一次不再重复备份

    initialize_workspace_files(tmp_path, "claude", "grunt")
    assert _backup_paths(tmp_path) == backups


def test_agents_template_backup_does_not_overwrite_same_day_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    (tmp_path / "AGENTS.md").write_text("第一次手改\n", encoding="utf-8")
    _bump_template_version(monkeypatch)
    initialize_workspace_files(tmp_path, "claude", "grunt")
    (tmp_path / "AGENTS.md").write_text("第二次手改\n", encoding="utf-8")
    monkeypatch.setattr(workspace_files, "AGENTS_TEMPLATE_VERSION", AGENTS_TEMPLATE_VERSION + 2)
    initialize_workspace_files(tmp_path, "claude", "grunt")

    texts = [path.read_text(encoding="utf-8") for path in _backup_paths(tmp_path)]
    assert set(texts) == {"第一次手改\n", "第二次手改\n"}


def test_agents_template_does_not_downgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    monkeypatch.setattr(workspace_files, "AGENTS_TEMPLATE_VERSION", AGENTS_TEMPLATE_VERSION + 1)
    initialize_workspace_files(tmp_path, "claude", "grunt")
    newer = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
    # 旧版 listener 再启动：本地模板比它新，不往回覆盖
    monkeypatch.setattr(workspace_files, "AGENTS_TEMPLATE_VERSION", AGENTS_TEMPLATE_VERSION)
    initialize_workspace_files(tmp_path, "claude", "grunt")
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == newer


def test_agents_template_refresh_leaves_soul_and_memory_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_workspace_files(tmp_path, "claude", "grunt")
    soul = (tmp_path / "SOUL.md").read_text(encoding="utf-8") + "\n只做低吸\n"
    memory = "# 长期记忆\n\n- [[risk-rules|风控规则]] 2026-12-05 — 单票不超两成\n"
    (tmp_path / "SOUL.md").write_text(soul, encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text(memory, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("手改模板\n", encoding="utf-8")

    _bump_template_version(monkeypatch)
    initialize_workspace_files(tmp_path, "claude", "grunt")

    assert (tmp_path / "SOUL.md").read_text(encoding="utf-8") == soul
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == memory
    assert "## 记忆整理" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
