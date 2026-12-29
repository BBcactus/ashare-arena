"""agent 产出的服务端索引（item 243 S5，`docs/design/agent-capabilities.md` §3.7）。

覆盖验收点：写/读/列、同 slug 幂等更新（version 只在正文变化时 +1）、
`(agent_id, slug)` 跨 agent 隔离、可见性权限（agent 不能设 room，**拒绝而不是静默回落**
——静默回落会让 agent 以为已经分享出去）、research 分享需 owner 确认、
>256KB 正文落盘（表里只留相对路径）、软删除后列表/详情都看不到、删了再传同 slug 能复活。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.agent.application.outputs import (
    DEFAULT_OUTPUT_LIMIT,
    MAX_OUTPUT_LIMIT,
    DeleteOutput,
    ListOutputs,
    ReadOutput,
    WriteOutput,
)
from app.agent.domain.outputs import (
    MAX_OUTPUT_INLINE_BYTES,
    AgentOutput,
    kind_from_path,
    normalize_kind,
    normalize_output_path,
    normalize_slug,
    normalize_visibility,
    sha256_of,
    slug_from_path,
)
from app.agent.infrastructure.output_store import OutputFileStore
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(7)
OTHER_AGENT_ID = agent_uuid(8)
AS_OF = datetime(2026, 11, 26, 15, 5, tzinfo=UTC)


# ------------------------------------------------------------------ 假仓储


class FakeOutputRepository:
    """内存版 `agent_output`：语义逐条对齐 `sql_repository.write_output`。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[int, str], AgentOutput] = {}
        self._next_id = 1
        self.commits = 0

    # -- 读 ---------------------------------------------------------
    async def list_outputs(
        self,
        *,
        agent_id: int,
        kind: str | None = None,
        since: datetime | None = None,
        q: str | None = None,
        limit: int = DEFAULT_OUTPUT_LIMIT,
    ) -> list[AgentOutput]:
        rows = [
            row
            for row in self.rows.values()
            if row.agent_id == agent_id and row.deleted_at is None
        ]
        if kind:
            rows = [row for row in rows if row.kind == kind]
        if since is not None:
            rows = [row for row in rows if row.as_of >= since]
        if q:
            needle = q.lower()
            rows = [
                row
                for row in rows
                if needle in row.title.lower() or needle in row.content_md.lower()
            ]
        rows.sort(key=lambda row: (row.as_of, row.id), reverse=True)
        return rows[:limit]

    async def get_output(self, *, agent_id: int, ref: str) -> AgentOutput | None:
        for (row_agent, _slug), row in self.rows.items():
            if row_agent != agent_id or row.deleted_at is not None:
                continue
            if (ref.isdigit() and row.id == int(ref)) or row.slug == ref:
                return row
        return None

    # -- 写 ---------------------------------------------------------
    async def write_output(
        self,
        *,
        agent_id: int,
        kind: str,
        title: str,
        slug: str,
        content_md: str,
        content_sha256: str,
        content_path: str | None,
        source_path: str | None,
        visibility: str,
        room_id: int | None,
        as_of: datetime,
        trace_id: str | None,
        size_bytes: int,
        run_id: int | None = None,
    ) -> tuple[AgentOutput | None, str]:
        key = (agent_id, slug)
        now = datetime.now(UTC)
        existing = self.rows.get(key)
        if existing is None:
            row = AgentOutput(
                id=self._next_id,
                agent_id=agent_id,
                kind=kind,
                title=title,
                slug=slug,
                content_md=content_md,
                content_sha256=content_sha256,
                content_path=content_path,
                source_path=source_path,
                visibility=visibility,
                room_id=room_id,
                as_of=as_of,
                trace_id=trace_id,
                version=1,
                size_bytes=size_bytes,
                created_at=now,
                updated_at=now,
            )
            self._next_id += 1
            self.rows[key] = row
            return row, "created"
        changed = (
            existing.content_sha256 != content_sha256
            or existing.content_md != content_md
            or (existing.content_path is None) != (content_path is None)
            or existing.deleted_at is not None
        )
        row = AgentOutput(
            id=existing.id,
            agent_id=agent_id,
            kind=kind,
            title=title,
            slug=slug,
            content_md=content_md,
            content_sha256=content_sha256,
            content_path=content_path,
            source_path=source_path,
            visibility=visibility,
            room_id=room_id,
            as_of=as_of,
            trace_id=trace_id,
            version=existing.version + 1 if changed else existing.version,
            size_bytes=size_bytes,
            created_at=existing.created_at,
            updated_at=now,
        )
        self.rows[key] = row
        return row, "updated" if changed else "unchanged"

    async def set_output_content_path(
        self, *, output_id: int, content_path: str | None
    ) -> None:
        for (agent_id, slug), row in list(self.rows.items()):
            if row.id == output_id:
                self.rows[(agent_id, slug)] = replace(row, content_path=content_path)

    async def delete_output(self, *, agent_id: int, slug: str) -> bool:
        row = self.rows.get((agent_id, slug))
        if row is None or row.deleted_at is not None:
            return False
        self.rows[(agent_id, slug)] = replace(row, deleted_at=datetime.now(UTC))
        return True

    async def commit(self) -> None:
        self.commits += 1


@pytest.fixture
def repo() -> FakeOutputRepository:
    return FakeOutputRepository()


@pytest.fixture
def store(tmp_path: Path) -> OutputFileStore:
    return OutputFileStore(root=tmp_path / "outputs")


def _write(
    repo: FakeOutputRepository, store: OutputFileStore, **kwargs: Any
) -> WriteOutput:
    return WriteOutput(repo, store)


# ------------------------------------------------------------------ 写 / 读 / 列


async def test_write_then_read_roundtrip(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    wrote = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="# 盘后复盘\n\n空仓过夜。",
        path="outputs/diary/2026-11-26-盘后复盘.md",
        as_of=AS_OF,
        trace_id="trace-1",
    )
    assert wrote["created"] is True and wrote["changed"] is True
    assert wrote["version"] == 1
    assert wrote["slug"] == "2026-11-26-盘后复盘"
    assert wrote["visibility"] == "private"
    assert wrote["source_path"] == "outputs/diary/2026-11-26-盘后复盘.md"
    assert wrote["content_sha256"] == sha256_of("# 盘后复盘\n\n空仓过夜。")
    assert repo.commits == 1

    detail = await ReadOutput(repo, store).execute(
        agent_id=AGENT_ID, ref="2026-11-26-盘后复盘"
    )
    assert detail["content_md"] == "# 盘后复盘\n\n空仓过夜。"
    # 纯数字 ref 走 id（MCP `output_read(id|slug)` 两种都认）
    by_id = await ReadOutput(repo, store).execute(agent_id=AGENT_ID, ref=str(wrote["id"]))
    assert by_id["content_md"] == detail["content_md"]


async def test_write_returns_trace_id_for_route_audit(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """回归：REST 成功审计段读 `fact["trace_id"]`，缺键会 KeyError → 500。

    直接钉住路由审计段用到的每个键（`backend/app/agent/api/routes.py` 的
    `write_agent_output`），不只 trace_id——否则下次少别的键照样 500。
    """
    fact = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
        trace_id="trace-1",
    )
    assert fact["trace_id"] == "trace-1"
    for key in (
        "id",
        "kind",
        "slug",
        "version",
        "visibility",
        "size_bytes",
        "changed",
        "source_path",
    ):
        assert key in fact


async def test_write_trace_id_on_idempotent_update_and_none(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """同 slug 再写（幂等更新）也带 trace_id；trace_id 为 None 时键仍在（路由 `or ""` 安全）。"""
    await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
        trace_id="trace-1",
    )
    updated = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
        trace_id="trace-2",
    )
    assert updated["changed"] is False
    assert updated["trace_id"] == "trace-2"

    # 未传 trace_id：键必须存在（值为 None），路由 `str(fact["trace_id"] or "")` 才不炸。
    no_trace = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="note",
        title="临时想法",
        content="正文",
        slug="2026-11-26-临时想法",
        as_of=AS_OF,
    )
    assert "trace_id" in no_trace and no_trace["trace_id"] is None
    assert str(no_trace["trace_id"] or "") == ""


async def test_same_slug_keeps_version_when_content_unchanged(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    first = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="同样的正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    second = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘（改了标题）",
        content="同样的正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    assert second["created"] is False and second["changed"] is False
    assert second["version"] == first["version"] == 1
    assert second["title"] == "盘后复盘（改了标题）"

    third = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘（改了标题）",
        content="换了一版判断",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    assert third["changed"] is True and third["version"] == 2


async def test_slug_unique_per_agent(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """`(agent_id, slug)` 唯一：另一个 agent 用同 slug 不冲突、互不可见。"""
    await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="我的复盘",
        content="A 的判断",
        slug="2026-11-26-复盘",
        as_of=AS_OF,
    )
    other = await _write(repo, store).execute(
        agent_id=OTHER_AGENT_ID,
        actor="agent",
        kind="diary",
        title="我的复盘",
        content="B 的判断",
        slug="2026-11-26-复盘",
        as_of=AS_OF,
    )
    assert other["created"] is True and other["version"] == 1
    mine = await ReadOutput(repo, store).execute(agent_id=AGENT_ID, ref="2026-11-26-复盘")
    theirs = await ReadOutput(repo, store).execute(
        agent_id=OTHER_AGENT_ID, ref="2026-11-26-复盘"
    )
    assert mine["content_md"] == "A 的判断"
    assert theirs["content_md"] == "B 的判断"


async def test_list_filters_and_order(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    for offset, (kind, title, content) in enumerate(
        [
            ("diary", "周一复盘", "银行护盘"),
            ("research", "银行板块深度", "息差见底"),
            ("note", "临时想法", "明天看券商"),
        ]
    ):
        await _write(repo, store).execute(
            agent_id=AGENT_ID,
            actor="agent",
            kind=kind,
            title=title,
            content=content,
            slug=f"2026-11-2{4 + offset}-{title}",
            as_of=AS_OF + timedelta(days=offset),
        )
    listed = await ListOutputs(repo).execute(agent_id=AGENT_ID)
    assert listed["count"] == 3
    # 按 as_of 倒序：最新的先
    assert [item["title"] for item in listed["items"]] == [
        "临时想法",
        "银行板块深度",
        "周一复盘",
    ]
    # 列表不带正文，只给摘要
    assert "content_md" not in listed["items"][0]
    assert listed["items"][0]["excerpt"] == "明天看券商"

    only_research = await ListOutputs(repo).execute(agent_id=AGENT_ID, kind="research")
    assert [item["slug"] for item in only_research["items"]] == ["2026-11-25-银行板块深度"]

    recent = await ListOutputs(repo).execute(
        agent_id=AGENT_ID, since=AS_OF + timedelta(days=1)
    )
    assert recent["count"] == 2

    hit = await ListOutputs(repo).execute(agent_id=AGENT_ID, q="息差")
    assert [item["kind"] for item in hit["items"]] == ["research"]

    capped = await ListOutputs(repo).execute(agent_id=AGENT_ID, limit=1)
    assert capped["count"] == 1 and capped["limit"] == 1
    # limit 夹在 1..MAX_OUTPUT_LIMIT
    assert (await ListOutputs(repo).execute(agent_id=AGENT_ID, limit=0))["limit"] == 1
    assert (
        await ListOutputs(repo).execute(agent_id=AGENT_ID, limit=9999)
    )["limit"] == MAX_OUTPUT_LIMIT


# ------------------------------------------------------------------ 可见性权限


async def test_agent_cannot_publish_to_room(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """agent 设 room 必须被拒（不是静默回落 private）。"""
    with pytest.raises(Forbidden) as excinfo:
        await _write(repo, store).execute(
            agent_id=AGENT_ID,
            actor="agent",
            kind="diary",
            title="盘后复盘",
            content="正文",
            slug="2026-11-26-盘后复盘",
            visibility="room",
            room_id=3,
            as_of=AS_OF,
        )
    assert excinfo.value.code == "output.visibility_forbidden"
    assert repo.rows == {}


async def test_owner_can_publish_to_room(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    fact = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="owner",
        kind="diary",
        title="盘后复盘",
        content="正文",
        slug="2026-11-26-盘后复盘",
        visibility="room",
        room_id=3,
        as_of=AS_OF,
    )
    assert fact["visibility"] == "room" and fact["room_id"] == 3


async def test_visibility_defaults_and_downgrade(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """缺省新建 private；owner 分享过之后 agent 再传不带 visibility 不会把 room 降级。"""
    await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="owner",
        kind="diary",
        title="盘后复盘",
        content="v1",
        slug="2026-11-26-盘后复盘",
        visibility="room",
        room_id=9,
        as_of=AS_OF,
    )
    kept = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="v2",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    assert kept["visibility"] == "room" and kept["room_id"] == 9

    fresh = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="note",
        title="新笔记",
        content="正文",
        slug="2026-11-26-新笔记",
        as_of=AS_OF,
    )
    assert fresh["visibility"] == "private"


# ------------------------------------------------------------------ research 分享钩子


async def test_research_share_requires_owner_confirmation(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    """深度研究可能含第三方版权：agent 自己 share 不了，owner 也得显式确认。"""
    with pytest.raises(Forbidden) as excinfo:
        await _write(repo, store).execute(
            agent_id=AGENT_ID,
            actor="owner",
            kind="research",
            title="银行板块深度",
            content="研报摘录",
            slug="2026-11-26-银行板块深度",
            visibility="owner",
            as_of=AS_OF,
        )
    assert excinfo.value.code == "output.share_confirmation_required"

    # agent 传 confirm_share 也不算数（没有确认分享的权限）
    with pytest.raises(Forbidden):
        await _write(repo, store).execute(
            agent_id=AGENT_ID,
            actor="agent",
            kind="research",
            title="银行板块深度",
            content="研报摘录",
            slug="2026-11-26-银行板块深度",
            visibility="owner",
            confirm_share=True,
            as_of=AS_OF,
        )

    confirmed = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="owner",
        kind="research",
        title="银行板块深度",
        content="研报摘录",
        slug="2026-11-26-银行板块深度",
        visibility="owner",
        confirm_share=True,
        as_of=AS_OF,
    )
    assert confirmed["visibility"] == "owner"

    # research 留在 private 不需要确认
    private = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="research",
        title="银行板块深度（草稿）",
        content="研报摘录",
        slug="2026-11-26-银行板块深度草稿",
        as_of=AS_OF,
    )
    assert private["visibility"] == "private"


# ------------------------------------------------------------------ 大正文落盘


async def test_oversize_content_goes_to_disk(
    repo: FakeOutputRepository, store: OutputFileStore, tmp_path: Path
) -> None:
    """> 256KB 的正文落 `data/outputs/<agent_id>/<id>/content.md`，表里只留相对路径。"""
    big = "长" * (MAX_OUTPUT_INLINE_BYTES // 3 + 1024)  # UTF-8 下每字 3 字节
    assert len(big.encode("utf-8")) > MAX_OUTPUT_INLINE_BYTES

    fact = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="research",
        title="长报告",
        content=big,
        slug="2026-11-26-长报告",
        as_of=AS_OF,
    )
    row = repo.rows[(AGENT_ID, "2026-11-26-长报告")]
    assert row.content_md == ""
    assert row.content_path == f"{AGENT_ID}/{fact['id']}/content.md"
    assert fact["size_bytes"] == len(big.encode("utf-8"))
    on_disk = tmp_path / "outputs" / row.content_path
    assert on_disk.read_text(encoding="utf-8") == big

    detail = await ReadOutput(repo, store).execute(
        agent_id=AGENT_ID, ref="2026-11-26-长报告"
    )
    assert detail["content_md"] == big

    # 缩回行内：旧文件清掉，不留孤儿
    small = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="research",
        title="长报告",
        content="缩成一句话",
        slug="2026-11-26-长报告",
        as_of=AS_OF,
    )
    assert small["version"] == 2
    assert not on_disk.exists()
    assert repo.rows[(AGENT_ID, "2026-11-26-长报告")].content_path is None


# ------------------------------------------------------------------ 删除


async def test_delete_is_soft_and_revivable(
    repo: FakeOutputRepository, store: OutputFileStore
) -> None:
    fact = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="正文",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    deleted = await DeleteOutput(repo).execute(
        agent_id=AGENT_ID, slug="2026-11-26-盘后复盘"
    )
    assert deleted == {"slug": "2026-11-26-盘后复盘", "deleted": True}

    assert (await ListOutputs(repo).execute(agent_id=AGENT_ID))["count"] == 0
    with pytest.raises(NotFound) as excinfo:
        await ReadOutput(repo, store).execute(agent_id=AGENT_ID, ref="2026-11-26-盘后复盘")
    assert excinfo.value.code == "output.not_found"
    # 幂等：再删一次 404
    with pytest.raises(NotFound):
        await DeleteOutput(repo).execute(agent_id=AGENT_ID, slug="2026-11-26-盘后复盘")

    # 同 slug 再传：复活同一行（不撞唯一约束），版本 +1
    revived = await _write(repo, store).execute(
        agent_id=AGENT_ID,
        actor="agent",
        kind="diary",
        title="盘后复盘",
        content="重写一版",
        slug="2026-11-26-盘后复盘",
        as_of=AS_OF,
    )
    assert revived["id"] == fact["id"]
    assert revived["version"] == 2
    assert (await ListOutputs(repo).execute(agent_id=AGENT_ID))["count"] == 1


# ------------------------------------------------------------------ 领域规则


def test_normalize_output_path() -> None:
    assert (
        normalize_output_path("outputs/diary/2026-11-26-盘后复盘.md")
        == "outputs/diary/2026-11-26-盘后复盘.md"
    )
    assert kind_from_path("outputs/research/2026-11-26-银行深度.md") == "research"
    # slug 保留日期前缀（日记每天同名，剥掉日期会互相覆盖）
    assert slug_from_path("outputs/diary/2026-11-26-盘后复盘.md") == "2026-11-26-盘后复盘"
    assert slug_from_path("outputs/diary/盘后复盘.md") == "盘后复盘"
    for bad in (
        "",  # 空
        "/etc/passwd",  # 绝对路径
        "outputs/../secret.md",  # 上跳
        "outputs/diary/../../x.md",  # 上跳
        "outputs/diary/2026-11-26-复盘.txt",  # 后缀不是 .md
        "notes/2026-11-26-复盘.md",  # 不在 outputs/ 下
        "outputs//2026-11-26-复盘.md",  # 空段
        "outputs/diary/.hidden.md",  # 隐藏文件
        "outputs\\diary\\2026-11-26-复盘.md",  # 反斜杠
        "outputs/2026-11-26-复盘.md",  # 至少三段：outputs/<kind>/<file>.md
    ):
        with pytest.raises(InvalidArgument):
            normalize_output_path(bad)


def test_normalize_slug_rejects_pure_number() -> None:
    assert normalize_slug("2026-11-26-盘后复盘") == "2026-11-26-盘后复盘"
    for bad in ("", "   ", "12345", "a/b", "..", "a" * 200):
        with pytest.raises(InvalidArgument):
            normalize_slug(bad)


def test_normalize_kind_and_visibility() -> None:
    assert normalize_kind("plan_review") == "plan_review"
    with pytest.raises(InvalidArgument):
        normalize_kind("blog")
    assert normalize_visibility("room") == "room"
    for bad in ("", "   ", "public"):
        with pytest.raises(InvalidArgument):
            normalize_visibility(bad)
