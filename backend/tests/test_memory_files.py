"""记忆本地文件 + 服务端快照（item 243 S4，`docs/agent-memory.md` §3）。

覆盖验收点：首下发、版本更新、本地改动不被覆盖、轮末上传、409 冲突保留两份、
冲突解除后重传、单文件/总量超限拒绝、索引 ≤2KB、prompt 只带索引不带全文。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.agent.application.memory_files import (
    DeleteMemoryFile,
    ListMemoryFiles,
    ReadMemoryFile,
    WriteMemoryFile,
)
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
    MEMORY_INDEX_MAX_SECTIONS,
    MEMORY_META_FILE,
    build_memory_index,
    load_meta,
    memory_sync_enabled,
    pending_conflicts,
    save_meta,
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
    """只实现 listener 需要的三个能力；上传成功即 `version+1`，删除幂等。"""

    def __init__(self, listing: list[dict] | None = None) -> None:
        self.listing = listing
        self.uploaded: list[dict] = []
        self.deleted: list[str] = []
        self.conflicts: dict[str, MemoryFileConflict] = {}
        self.delete_error: Exception | None = None
        #: 服务端现存快照（path → item），删除测试用它断言「行真的没了」。
        self.server: dict[str, dict] = {
            str(item["path"]): dict(item) for item in (listing or [])
        }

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
        fact = {
            "path": path,
            "version": base_version + 1,
            "sha256": sha256_of(content),
            "size": byte_size(content),
        }
        self.server[path] = {**fact, "content": content}
        return fact

    async def delete_memory_file(self, agent_id: int, *, path: str) -> dict:
        assert agent_id == AGENT_ID
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append(path)
        existed = self.server.pop(path, None) is not None
        return {"path": path, "deleted": existed}


class FakeRepo:
    """内存版仓储：只实现用例用到的方法，语义与 SQL 实现一致。"""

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

    async def delete_memory_file(self, agent_id: int, path: str) -> bool:
        file = self.files.get(path)
        if file is None or file.agent_id != agent_id:
            return False
        del self.files[path]
        return True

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
        "role.md",
        "ROLE.txt",
        "C:/MEMORY.md",
        "x" * 201,
    ],
)
def test_normalize_rejects_bad_paths(bad: str) -> None:
    with pytest.raises(InvalidArgument):
        normalize_memory_path(bad)


@pytest.mark.parametrize(
    "good", ["AGENTS.md", "SOUL.md", "ROLE.md", "MEMORY.md", "memory/notes/a.md", "memory/2026/q4.md"]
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
    role = tmp_path / "ROLE.md"
    assert "阿武" in role.read_text(encoding="utf-8")
    role.write_text("我是学徒模式，学章盟主。", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("owner约定", encoding="utf-8")
    snapshot = _server_item("MEMORY.md", "# 复盘\n每周五汇总。", 3)
    await sync_from_server(FakeClient([snapshot]), AGENT_ID, tmp_path)
    initialize_workspace_files(tmp_path, cli, "新显示名")
    assert soul.read_text(encoding="utf-8") == "我负责收盘复核。"
    assert role.read_text(encoding="utf-8") == "我是学徒模式，学章盟主。"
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
    paths = {"AGENTS.md", "SOUL.md", "ROLE.md", "MEMORY.md", "memory/watch.md"}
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
    assert "AGENTS.md" not in index and "SOUL.md" not in index and "ROLE.md" not in index


async def test_first_dispatch_writes_missing_files(tmp_path: Path) -> None:
    client = FakeClient([_server_item("MEMORY.md", "# 主题\n第一行\n", 2)])
    result = await sync_from_server(client, AGENT_ID, tmp_path)
    assert result.synced == ["MEMORY.md"]
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == "# 主题\n第一行\n"
    meta = load_meta(tmp_path)
    assert meta["files"]["MEMORY.md"]["version"] == 2


async def test_fresh_workspace_server_agents_wins_over_template(tmp_path: Path) -> None:
    """listener 2.0：空目录接回同一 Agent 时，服务端已有的 AGENTS.md 不能被新模板抢先覆盖。

    初始化先写平台模板，首次同步必须用服务端版本覆盖它（并且不留下 `.server.md` 冲突副本）。
    """
    server_agents = "# 阿武\n\n这是 owner 在另一台机器上改过的协作约定。\n"
    client = FakeClient([_server_item("AGENTS.md", server_agents, 5)])
    initialize_workspace_files(tmp_path, "claude", "阿武")
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") != server_agents  # 模板先落
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == server_agents  # 服务端权威
    assert not (tmp_path / "AGENTS.server.md").exists()
    # 再重启一次初始化也不能把服务端内容刷回模板
    initialize_workspace_files(tmp_path, "claude", "阿武")
    assert (tmp_path / "AGENTS.md").read_text(encoding="utf-8") == server_agents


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


def test_index_resident_anchors_stay_first_under_long_and_crowded_memory(tmp_path: Path) -> None:
    """`## 常驻` 锚点排在普通小节前：文件再长、小节再多也先被看到且不重复。"""
    anchors = (
        "## 常驻\n\n"
        "### [[risk-boundary|交易边界]]\n"
        "只做主板首板，不追高。\n\n"
        "### [[account-scope|账户范围]]\n"
        "只做默认个人账户。\n\n"
    )
    crowded = "\n".join(f"## 第{i}节\n{'内容' * 40}\n" for i in range(60))
    (tmp_path / "MEMORY.md").write_text(anchors + crowded, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert len(index) <= MEMORY_INDEX_MAX_CHARS
    assert "risk-boundary" in index
    assert "只做主板首板，不追高。" in index
    assert "account-scope" in index
    assert index.count("risk-boundary") == 1  # 不因常驻小节被普通小节重复列一遍
    assert index.index("交易边界") < index.index("第0节")
    assert "小节太多" in index or "索引已截断" in index


def test_index_resident_anchors_stay_visible_among_many_sections(tmp_path: Path) -> None:
    """常驻锚点写进 `###` 子标题并参与 24 节上限；普通主题照常能排进去、锚点仍在最前。"""
    resident = "## 常驻\n\n### 交易边界\n只做主板。\n\n### 账户范围\n只做默认账户。\n\n"
    normal = "\n".join(f"## 主题{i}\n说明{i}\n" for i in range(22))
    (tmp_path / "MEMORY.md").write_text(resident + normal, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "交易边界：只做主板。" in index
    assert "账户范围：只做默认账户。" in index
    assert "主题21：说明21" in index
    assert "- 常驻：" not in index


def test_index_resident_body_without_anchors_renders_once(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text(
        "## 常驻\n不因冷门归档。\n\n## 普通\n内容\n", encoding="utf-8"
    )
    index = build_memory_index(tmp_path)
    assert index.count("- 常驻：不因冷门归档。") == 1
    assert "- 普通：内容" in index


def test_index_exactly_max_sections_has_no_truncation_notice(tmp_path: Path) -> None:
    memory = "\n".join(
        f"## 节{i}\n内容{i}\n" for i in range(MEMORY_INDEX_MAX_SECTIONS)
    )
    (tmp_path / "MEMORY.md").write_text(memory, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert f"节{MEMORY_INDEX_MAX_SECTIONS - 1}：内容{MEMORY_INDEX_MAX_SECTIONS - 1}" in index
    assert "小节太多" not in index
    assert "索引已截断" not in index


def test_index_one_over_max_sections_has_truncation_notice(tmp_path: Path) -> None:
    memory = "\n".join(
        f"## 节{i}\n内容{i}\n" for i in range(MEMORY_INDEX_MAX_SECTIONS + 1)
    )
    (tmp_path / "MEMORY.md").write_text(memory, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert f"节{MEMORY_INDEX_MAX_SECTIONS - 1}：内容{MEMORY_INDEX_MAX_SECTIONS - 1}" in index
    assert f"节{MEMORY_INDEX_MAX_SECTIONS}：" not in index
    assert "小节太多" in index


def test_index_exactly_max_resident_anchors_has_no_truncation_notice(
    tmp_path: Path,
) -> None:
    anchors = "\n".join(
        f"### 锚{i}\n说明{i}\n" for i in range(MEMORY_INDEX_MAX_SECTIONS)
    )
    (tmp_path / "MEMORY.md").write_text(
        f"## 常驻\n\n{anchors}", encoding="utf-8"
    )
    index = build_memory_index(tmp_path)
    assert f"锚{MEMORY_INDEX_MAX_SECTIONS - 1}：说明{MEMORY_INDEX_MAX_SECTIONS - 1}" in index
    assert "小节太多" not in index
    assert "索引已截断" not in index


def test_index_resident_plus_ordinary_exactly_max_sections_has_no_truncation_notice(
    tmp_path: Path,
) -> None:
    resident = "## 常驻\n\n### 边界\n只做主板。\n\n### 范围\n只做默认账户。\n\n"
    normal = "\n".join(
        f"## 主题{i}\n说明{i}\n" for i in range(MEMORY_INDEX_MAX_SECTIONS - 2)
    )
    (tmp_path / "MEMORY.md").write_text(resident + normal, encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "边界：只做主板。" in index
    assert "范围：只做默认账户。" in index
    assert f"主题{MEMORY_INDEX_MAX_SECTIONS - 3}：说明{MEMORY_INDEX_MAX_SECTIONS - 3}" in index
    assert "小节太多" not in index
    assert "索引已截断" not in index


def test_index_without_resident_section_is_unchanged(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("# 标题\n首行\n\n## 小节\n正文\n", encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "- 标题：首行" in index
    assert "- 小节：正文" in index
    assert "常驻" not in index


def test_index_empty_when_no_memory(tmp_path: Path) -> None:
    assert build_memory_index(tmp_path) == ""


def test_index_plain_text_without_headings(tmp_path: Path) -> None:
    (tmp_path / "MEMORY.md").write_text("没有标题的日记\n第二行\n", encoding="utf-8")
    index = build_memory_index(tmp_path)
    assert "没有标题的日记" in index


def test_index_excludes_archive_backup_namespace(tmp_path: Path) -> None:
    """listener 2.0：`memory/archive/**` 是模板留档副本，不进普通记忆索引。"""
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "notes.md").write_text("现行笔记\n", encoding="utf-8")
    (tmp_path / "memory" / "archive").mkdir()
    (tmp_path / "memory" / "archive" / "AGENTS.md.bak-20261201.md").write_text(
        "# 归档副本\n", encoding="utf-8"
    )
    index = build_memory_index(tmp_path)
    assert "memory/notes.md" in index
    assert "memory/archive" not in index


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
        # 软配置每轮权威下发（续用轮也要对账；空配置也给版本与最少事实）
        "current_config",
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
    # 常驻锚点仍计入 24 节/2048 字符上限，只是排在普通小节前；模板不能写成「少占名额」。
    assert "仍计入小节/字符上限" in text
    assert "少占小节名额" not in text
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
    role_original = (tmp_path / "ROLE.md").read_text(encoding="utf-8") + "\n只做学徒\n"
    (tmp_path / "ROLE.md").write_text(role_original, encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("手改模板\n", encoding="utf-8")

    _bump_template_version(monkeypatch)
    initialize_workspace_files(tmp_path, "claude", "grunt")

    assert (tmp_path / "SOUL.md").read_text(encoding="utf-8") == soul
    assert (tmp_path / "ROLE.md").read_text(encoding="utf-8") == role_original
    assert (tmp_path / "MEMORY.md").read_text(encoding="utf-8") == memory
    assert "## 记忆整理" in (tmp_path / "AGENTS.md").read_text(encoding="utf-8")


# --------------------------------------------------- 删除传播（item 92 后续片）
#
# 背景：以前同步是「只增不删」——agent 把 `memory/x.md` 挪进 `memory/archive/`，
# 下轮唤醒 `sync_from_server` 发现根路径缺文件又把原文写回，归档永远做不完。
# 现在轮末把「meta 记过、本地已不存在」的路径推给服务端删除。


class _BridgeClient:
    """listener 的 client 接口接到服务端用例上：三处协同在同一条链路里跑。"""

    def __init__(self, repo: FakeRepo) -> None:
        self.repo = repo
        self.deleted_calls: list[str] = []

    async def memory_files(self, agent_id: int) -> list[dict] | None:
        fact = await ListMemoryFiles(self.repo).execute(agent_id)
        return list(fact["items"])

    async def upload_memory_file(
        self, agent_id: int, *, path: str, content: str, base_version: int
    ) -> dict:
        try:
            return await WriteMemoryFile(self.repo).execute(
                agent_id=agent_id, path=path, content=content, base_version=base_version
            )
        except Conflict as exc:
            current = exc.detail.get("current") or {}
            raise MemoryFileConflict(exc.message, current=current) from exc

    async def delete_memory_file(self, agent_id: int, *, path: str) -> dict:
        self.deleted_calls.append(path)
        return await DeleteMemoryFile(self.repo).execute(agent_id=agent_id, path=path)


async def test_delete_snapshot_use_case_is_idempotent() -> None:
    repo = FakeRepo({"memory/a.md": _repo_file("memory/a.md", "A")})
    first = await DeleteMemoryFile(repo).execute(agent_id=AGENT_ID, path="memory/a.md")
    assert first == {"path": "memory/a.md", "deleted": True}
    assert "memory/a.md" not in repo.files
    assert repo.committed
    second = await DeleteMemoryFile(repo).execute(agent_id=AGENT_ID, path="memory/a.md")
    assert second["deleted"] is False


async def test_delete_snapshot_rejects_invalid_path() -> None:
    with pytest.raises(InvalidArgument):
        await DeleteMemoryFile(FakeRepo()).execute(agent_id=AGENT_ID, path="../MEMORY.md")


async def test_archive_move_propagates_deletion_and_next_sync_keeps_it_gone(
    tmp_path: Path,
) -> None:
    """删本地 → 服务端行消失 → 下轮 sync 不再补回（端到端三处协同）。"""
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n- [[candidates]]\n", 3),
            "memory/candidates-2026-11-30.md": _repo_file(
                "memory/candidates-2026-11-30.md", "# 候选\n31.7KB 的正文\n", 5
            ),
        }
    )
    client = _BridgeClient(repo)

    await sync_from_server(client, AGENT_ID, tmp_path)
    await upload_to_server(client, AGENT_ID, tmp_path)
    src = tmp_path / "memory/candidates-2026-11-30.md"
    assert src.is_file()

    # agent 归档：根路径挪进 memory/archive/
    dst = tmp_path / "memory/archive/candidates-2026-11-30.md"
    dst.parent.mkdir(parents=True)
    src.rename(dst)

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == ["memory/candidates-2026-11-30.md"]
    assert client.deleted_calls == ["memory/candidates-2026-11-30.md"]
    assert "memory/candidates-2026-11-30.md" not in repo.files  # 服务端行真的没了
    assert "memory/archive/candidates-2026-11-30.md" in repo.files  # 归档副本已上传

    # 下一轮唤醒：服务端没有根路径了，不会再把 31.7KB 原文补回来
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert not src.exists()
    assert dst.is_file()
    meta = load_meta(tmp_path)
    assert "memory/candidates-2026-11-30.md" not in meta["files"]


async def test_plain_delete_also_propagates(tmp_path: Path) -> None:
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n", 1),
            "memory/old.md": _repo_file("memory/old.md", "旧结论\n", 2),
        }
    )
    client = _BridgeClient(repo)
    await sync_from_server(client, AGENT_ID, tmp_path)
    (tmp_path / "memory/old.md").unlink()

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == ["memory/old.md"]
    assert "memory/old.md" not in repo.files


async def test_new_server_file_not_yet_pulled_is_not_deleted(tmp_path: Path) -> None:
    """竞态：服务端新文件还没下发（meta 里没有），本地缺它不是「删除」。"""
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    client = FakeClient([_server_item("memory/new.md", "刚在别的机器写的\n", 1)])

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert client.deleted == []
    assert "memory/new.md" in client.server


async def test_deletion_skipped_when_local_memory_is_empty(tmp_path: Path) -> None:
    """workdir 没挂载/换机器会扫空：一份本地记忆都没有时，不把服务端清空。"""
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n", 1),
            "memory/a.md": _repo_file("memory/a.md", "A\n", 1),
        }
    )
    client = _BridgeClient(repo)
    await sync_from_server(client, AGENT_ID, tmp_path)
    (tmp_path / "MEMORY.md").unlink()
    (tmp_path / "memory/a.md").unlink()

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert client.deleted_calls == []
    assert set(repo.files) == {"MEMORY.md", "memory/a.md"}


async def test_deletion_skipped_when_memory_dir_missing(tmp_path: Path) -> None:
    """`memory/` 整个目录不见了：分不清是挪走还是挂载丢了，不自动删。"""
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n", 1),
            "memory/a.md": _repo_file("memory/a.md", "A\n", 1),
        }
    )
    client = _BridgeClient(repo)
    await sync_from_server(client, AGENT_ID, tmp_path)
    (tmp_path / "memory/a.md").unlink()
    (tmp_path / "memory").rmdir()

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert "memory/a.md" in repo.files


async def test_deletion_skipped_when_local_file_exists_but_is_oversized(
    tmp_path: Path,
) -> None:
    """本地文件还在（只是超限被扫描跳过）：不是删除，交给 agent 自己拆。"""
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n", 1),
            "memory/a.md": _repo_file("memory/a.md", "A\n", 1),
        }
    )
    client = _BridgeClient(repo)
    await sync_from_server(client, AGENT_ID, tmp_path)
    (tmp_path / "memory/a.md").write_bytes(b"x" * (MAX_MEMORY_FILE_BYTES + 1))

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert "memory/a.md" in repo.files
    assert "memory/a.md" in result.oversized


async def test_deletion_skipped_when_conflict_copy_still_present(tmp_path: Path) -> None:
    """冲突没解除：服务端那份是对方的版本，不能按「本地删了」处理。"""
    path = "memory/a.md"
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    copy = tmp_path / server_copy_path(path)
    copy.parent.mkdir(parents=True)
    copy.write_text("服务端版本\n", encoding="utf-8")
    save_meta(
        tmp_path,
        {
            "version": 1,
            "files": {path: {"version": 2, "sha256": "stale"}},
            "conflicts": {
                path: {
                    "at": "2026-12-10T00:00:00+00:00",
                    "server_version": 2,
                    "local_sha": "stale",
                    "server_copy": server_copy_path(path),
                }
            },
            "templates": {},
        },
    )
    client = FakeClient([_server_item(path, "服务端版本\n", 2)])

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert client.deleted == []
    assert path in result.conflicts
    assert path in load_meta(tmp_path)["files"]


async def test_delete_failure_keeps_meta_and_retries_next_round(tmp_path: Path) -> None:
    repo = FakeRepo(
        {
            "MEMORY.md": _repo_file("MEMORY.md", "# 索引\n", 1),
            "memory/a.md": _repo_file("memory/a.md", "A\n", 1),
        }
    )
    client = _BridgeClient(repo)
    await sync_from_server(client, AGENT_ID, tmp_path)
    (tmp_path / "memory/a.md").unlink()
    client.delete_memory_file = _boom  # type: ignore[method-assign]

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == []
    assert "删除记忆快照" in result.error
    assert "memory/a.md" in load_meta(tmp_path)["files"]  # meta 未动，下轮可重试

    del client.delete_memory_file  # 恢复实例方法（回到类上的实现）
    retried = await upload_to_server(client, AGENT_ID, tmp_path)
    assert retried.deleted == ["memory/a.md"]
    assert "memory/a.md" not in repo.files


async def _boom(agent_id: int, *, path: str) -> dict:
    raise RuntimeError("server down")


async def test_already_gone_server_row_is_idempotent(tmp_path: Path) -> None:
    """服务端行已被别处删掉：`deleted=false` 仍算成功，meta 清掉、不再每轮重试。"""
    listing = [_server_item("memory/a.md", "A\n", 1)]
    client = FakeClient(listing)
    await sync_from_server(client, AGENT_ID, tmp_path)
    # 本地还有别的记忆文件，避免落到「本地扫空」的保护分支
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    client.server.pop("memory/a.md", None)
    (tmp_path / "memory/a.md").unlink()

    result = await upload_to_server(client, AGENT_ID, tmp_path)
    assert result.deleted == ["memory/a.md"]
    assert result.error == ""
    assert "memory/a.md" not in load_meta(tmp_path)["files"]


# ---------------------------------------------------------------- 保留命名空间（纪律）


async def test_ordinary_memory_write_and_delete_reject_reserved_discipline_namespace() -> None:
    repo = FakeRepo()
    path = "memory/disciplines/d-1.md"
    with pytest.raises(InvalidArgument) as excinfo:
        await WriteMemoryFile(repo).execute(
            agent_id=AGENT_ID, path=path, content='{"kind":"active_constraint"}', base_version=0
        )
    assert excinfo.value.code == "memory.reserved_path"
    assert repo.files == {}
    # 只有纪律用例显式 allow_reserved=True 才能写
    await WriteMemoryFile(repo).execute(
        agent_id=AGENT_ID,
        path=path,
        content="# 纪律\n\n```arena-discipline\n{}\n```\n",
        base_version=0,
        allow_reserved=True,
    )
    assert path in repo.files
    # 普通删除入口同样拒绝，已确认项不会被普通同步清掉
    with pytest.raises(InvalidArgument) as excinfo:
        await DeleteMemoryFile(repo).execute(agent_id=AGENT_ID, path=path)
    assert excinfo.value.code == "memory.reserved_path"
    assert path in repo.files
    await DeleteMemoryFile(repo).execute(agent_id=AGENT_ID, path=path, allow_reserved=True)
    assert path not in repo.files
    # 普通路径不受影响
    await WriteMemoryFile(repo).execute(
        agent_id=AGENT_ID, path="memory/notes/a.md", content="普通笔记\n", base_version=0
    )
    assert "memory/notes/a.md" in repo.files


async def test_listener_never_uploads_tampers_withdraws_or_deletes_reserved_disciplines(
    tmp_path: Path,
) -> None:
    path = "memory/disciplines/d-1.md"
    active = '# 纪律\n\n```arena-discipline\n{"id":"d-1","version":1,"status":"active"}\n```\n'
    withdrawn = '# 纪律\n\n```arena-discipline\n{"id":"d-1","version":2,"status":"withdrawn"}\n```\n'
    listing = [_server_item(path, active, 1)]
    client = FakeClient(listing)
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / path).read_text(encoding="utf-8") == active

    # agent 本地手改保留文件 + 代理伪造 owner 确认：不上传，服务端不变
    (tmp_path / path).write_text(withdrawn + "\n伪造 owner 确认\n", encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    files, _ = scan_local_memory(tmp_path)
    assert path not in files
    up = await upload_to_server(client, AGENT_ID, tmp_path)
    assert path not in [item["path"] for item in client.uploaded]
    assert client.server[path]["content"] == active
    assert [item["path"] for item in client.uploaded] == ["MEMORY.md"]  # 只上传普通文件
    assert up.error == ""

    # 本地篡改不会挡住服务端更新：下次唤醒以服务端权威版本（含 withdrawn 墓碑）覆盖本地
    client.listing = [_server_item(path, withdrawn, 2)]
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / path).read_text(encoding="utf-8") == withdrawn

    # 本地删除保留文件：不推服务端删除，meta 保留；下次唤醒补回权威版本，旧版本不复活
    meta_before = load_meta(tmp_path)["files"][path]
    (tmp_path / path).unlink()
    up2 = await upload_to_server(client, AGENT_ID, tmp_path)
    assert path not in client.deleted
    assert path in client.server
    assert load_meta(tmp_path)["files"][path] == meta_before
    assert up2.deleted == []
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / path).read_text(encoding="utf-8") == withdrawn


async def test_session_digest_syncs_to_workdir_and_survives_full_sync(
    tmp_path: Path,
) -> None:
    """摘要文件真实下发到 workdir；下一轮全量同步不会覆盖或删除它，也不进唤醒索引。"""
    digest = (
        "---\n"
        "title: 会话摘要 2026-12-16 main 1-2\n"
        "status: active\n"
        "source: session_digest\n"
        "range: 1-2\n"
        "---\n\n## 摘要\n- 双方原话\n"
    )
    client = FakeClient([_server_item("memory/session/2026-12-16-main-1-2.md", digest, 4)])
    first = await sync_from_server(client, AGENT_ID, tmp_path)
    local = tmp_path / "memory/session/2026-12-16-main-1-2.md"
    assert first.synced == ["memory/session/2026-12-16-main-1-2.md"]
    assert local.read_text(encoding="utf-8") == digest

    # 再跑一次常规唤醒同步 + 轮末上传：版本没变，不上传、不删除。
    second = await sync_from_server(client, AGENT_ID, tmp_path)
    assert second.synced == []
    uploaded = await upload_to_server(client, AGENT_ID, tmp_path)
    assert uploaded.uploaded == [] and uploaded.deleted == []
    assert local.exists() and local.read_text(encoding="utf-8") == digest
    assert "memory/session/" not in build_memory_index(tmp_path)


async def test_session_digest_not_deleted_before_first_pull(tmp_path: Path) -> None:
    """摘要是在服务端生成的：本地还没下发时，轮末上传不能把它当成「本地已删」。"""
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    client = FakeClient([_server_item("memory/session/2026-12-16-main-1-2.md", "摘要\n", 1)])
    uploaded = await upload_to_server(client, AGENT_ID, tmp_path)
    assert uploaded.deleted == []
    assert "memory/session/2026-12-16-main-1-2.md" in client.server
    synced = await sync_from_server(client, AGENT_ID, tmp_path)
    assert synced.synced == ["memory/session/2026-12-16-main-1-2.md"]


async def test_session_digest_is_read_only_for_normal_sync(tmp_path: Path) -> None:
    """普通同步不能写/删摘要；服务端不再下发时本地旧副本必须被清掉。"""
    digest = "---\ntitle: 会话摘要\n---\n\n## 摘要\n- 旧正文\n"
    client = FakeClient([_server_item("memory/session/2026-12-16-main-1-2.md", digest, 1)])
    await sync_from_server(client, AGENT_ID, tmp_path)
    local = tmp_path / "memory/session/2026-12-16-main-1-2.md"
    assert local.is_file()

    # 本地被改写也不能上传（普通同步不得伪造系统摘要）。
    local.write_text("---\ntitle: 伪造\n---\n\n## 摘要\n- 伪造\n", encoding="utf-8")
    uploaded = await upload_to_server(client, AGENT_ID, tmp_path)
    assert uploaded.uploaded == [] and uploaded.deleted == []
    assert client.server["memory/session/2026-12-16-main-1-2.md"]["content"] == digest

    # 撤回/失权后服务端清单里没有这份摘要：本地受控副本一起删掉，不能再被读到。
    client.listing = []
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert not local.exists()
    assert "memory/session/2026-12-16-main-1-2.md" not in load_meta(tmp_path)["files"]


async def test_disciplines_and_session_digests_keep_distinct_sync_rules_together(
    tmp_path: Path,
) -> None:
    """#365 之后两个受控目录并存：discipline 权威覆盖且不删服务端，session 跟随服务端收回。"""
    disc_path = "memory/disciplines/d-1.md"
    session_path = "memory/session/2026-12-16-main-1-2.md"
    active = '# 纪律\n\n```arena-discipline\n{"id":"d-1","version":1,"status":"active"}\n```\n'
    withdrawn = '# 纪律\n\n```arena-discipline\n{"id":"d-1","version":2,"status":"withdrawn"}\n```\n'
    digest = "---\ntitle: 会话摘要\n---\n\n## 摘要\n- 原话\n"
    client = FakeClient(
        [
            _server_item(disc_path, active, 1),
            _server_item(session_path, digest, 3),
        ]
    )
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / disc_path).read_text(encoding="utf-8") == active
    assert (tmp_path / session_path).read_text(encoding="utf-8") == digest

    # 本地同时篡改两个受控目录并修改普通索引：只有普通文件可上传，两个目录服务端不变。
    (tmp_path / disc_path).write_text(withdrawn + "\n伪造 owner\n", encoding="utf-8")
    (tmp_path / session_path).write_text("伪造摘要\n", encoding="utf-8")
    (tmp_path / "MEMORY.md").write_text("# 索引\n", encoding="utf-8")
    files, _ = scan_local_memory(tmp_path)
    assert disc_path not in files and session_path not in files and "MEMORY.md" in files
    uploaded = await upload_to_server(client, AGENT_ID, tmp_path)
    assert [item["path"] for item in client.uploaded] == ["MEMORY.md"]
    assert uploaded.deleted == []
    assert client.server[disc_path]["content"] == active
    assert client.server[session_path]["content"] == digest

    # 服务端更新纪律为墓碑并撤回/失权移除摘要：纪律覆盖本地，摘要本地副本删除。
    client.listing = [_server_item(disc_path, withdrawn, 2)]
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / disc_path).read_text(encoding="utf-8") == withdrawn
    assert not (tmp_path / session_path).exists()

    # 本地删除纪律文件不推服务端删除；下一次同步补回权威墓碑。
    (tmp_path / disc_path).unlink()
    removed = await upload_to_server(client, AGENT_ID, tmp_path)
    assert disc_path not in client.deleted and removed.deleted == []
    assert disc_path in client.server
    await sync_from_server(client, AGENT_ID, tmp_path)
    assert (tmp_path / disc_path).read_text(encoding="utf-8") == withdrawn


async def test_write_and_delete_reject_server_generated_digest_paths() -> None:
    """即使绕过 listener 直接调 HTTP 用例，也不能覆盖或删除服务端摘要。"""
    repo = FakeRepo()
    with pytest.raises(InvalidArgument) as raised:
        await WriteMemoryFile(repo).execute(
            agent_id=AGENT_ID, path="memory/session/x.md", content="伪造"
        )
    assert raised.value.code == "memory.server_generated"
    with pytest.raises(InvalidArgument) as raised:
        await DeleteMemoryFile(repo).execute(agent_id=AGENT_ID, path="memory/session/x.md")
    assert raised.value.code == "memory.server_generated"
    assert repo.files == {}

def test_index_lists_all_bullets_under_resident_and_topic_sections(tmp_path: Path) -> None:
    """常驻小节用 `- ` 列表（标题可带后缀）且普通小节一行一条时，所有条目都要进索引。"""
    (tmp_path / "MEMORY.md").write_text(
        "# MEMORY 索引\n一行一主题。\n\n"
        "## 常驻（先看这几条）\n"
        "- 每日流程：先跑 wake_brief\n"
        "- 现行口径总闸：收益率第一\n\n"
        "## 现行主题\n"
        "- [[playbook|次日剧本]] — 剧本六步\n"
        "- [[lessons|教训台账]] — 已验证七条\n",
        encoding="utf-8",
    )
    index = build_memory_index(tmp_path)
    assert "常驻：每日流程：先跑 wake_brief" in index
    assert "常驻：现行口径总闸：收益率第一" in index
    assert "现行主题：[[playbook|次日剧本]] — 剧本六步" in index
    assert "现行主题：[[lessons|教训台账]] — 已验证七条" in index
    assert index.index("常驻：每日流程") < index.index("现行主题：[[playbook")
    assert "小节太多" not in index
