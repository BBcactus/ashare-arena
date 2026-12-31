"""角色 seed_files 一次性播种：缺的建、已有的永不覆盖、坏路径拒绝（不连库）。"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.agent.application.role_seed import RoleWorkspaceSeeder, seed_workspace_from_role
from app.identity.application.agents import CreateAgent
from app.identity.domain.models import Agent, AgentStatus, AutoLevel, Mandate, Principal

AGENT_ID = UUID("00000000-0000-0000-0000-000000000001")
MANDATE: dict[str, Any] = {
    "max_position_pct": 0.2,
    "max_gross_pct": 0.6,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}


class FakeMemoryRepo:
    """模拟 SqlAgentRepository.write_memory_file 的 base_version 语义。"""

    def __init__(self, existing: dict[str, tuple[str, int]] | None = None) -> None:
        # path -> (content, version)
        self.files: dict[str, tuple[str, int]] = dict(existing or {})
        self.calls: list[tuple[str, int]] = []

    async def memory_files_size(self, agent_id: UUID) -> int:
        return sum(len(content.encode("utf-8")) for content, _ in self.files.values())

    async def write_memory_file(
        self,
        *,
        agent_id: UUID,
        path: str,
        content: str,
        sha256: str,
        size: int,
        base_version: int,
    ) -> tuple[object | None, str]:
        self.calls.append((path, base_version))
        if path in self.files:
            current, version = self.files[path]
            if version != base_version:
                return (current, version), "conflict"
            self.files[path] = (content, version + 1)
            return (content, version + 1), "updated"
        self.files[path] = (content, 1)
        return (content, 1), "created"


async def test_seed_creates_missing_and_never_overwrites_existing() -> None:
    repo = FakeMemoryRepo({"ROLE.md": ("agent 自己改过的内容", 4)})
    seed = {
        "ROLE.md": "角色模板内容（不许覆盖）",
        "SOUL.md": "角色给的 SOUL",
        "memory/plan.md": "初始计划",
        "memory/session/2099-01-01.md": "会话摘要不允许做种子",
        "README.md": "非法根路径",
        "memory/notes.txt": "只允许 md",
    }

    first = await seed_workspace_from_role(repo, agent_id=AGENT_ID, seed_files=seed)  # type: ignore[arg-type]

    assert first.created == ["SOUL.md", "memory/plan.md"]
    assert sorted(first.skipped_existing) == ["ROLE.md"]
    assert set(first.rejected) == {
        "memory/session/2099-01-01.md",
        "README.md",
        "memory/notes.txt",
    }
    assert repo.files["ROLE.md"] == ("agent 自己改过的内容", 4)
    assert repo.files["SOUL.md"] == ("角色给的 SOUL", 1)
    assert repo.files["memory/plan.md"] == ("初始计划", 1)
    assert repo.calls == [("ROLE.md", 0), ("SOUL.md", 0), ("memory/plan.md", 0)]

    # 再播种一次（例如角色更新后重跑）：全跳过，已有内容与版本原样保留。
    second = await seed_workspace_from_role(repo, agent_id=AGENT_ID, seed_files=seed)  # type: ignore[arg-type]
    assert second.created == []
    assert sorted(second.skipped_existing) == ["ROLE.md", "SOUL.md", "memory/plan.md"]
    assert repo.files["ROLE.md"] == ("agent 自己改过的内容", 4)
    assert repo.files["SOUL.md"] == ("角色给的 SOUL", 1)
    assert repo.files["memory/plan.md"] == ("初始计划", 1)


async def test_seed_skips_oversized_seed_without_failing_others() -> None:
    repo = FakeMemoryRepo()
    huge = "x" * (256 * 1024 + 1)
    result = await seed_workspace_from_role(
        repo,  # type: ignore[arg-type]
        agent_id=AGENT_ID,
        seed_files={"memory/huge.md": huge, "ROLE.md": "ok"},
    )
    assert result.created == ["ROLE.md"]
    assert "memory/huge.md" in result.rejected
    assert "memory/huge.md" not in repo.files


class RecordingRepo:
    def __init__(self) -> None:
        self.order: list[str] = []
        self.agent_kwargs: dict[str, Any] | None = None

    async def is_agent_name_taken(self, name: str) -> bool:
        return False

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        self.order.append("principal")
        return Principal(id=1, kind=kind, display_name=display_name)

    async def create_agent(self, **kwargs: Any) -> Agent:
        self.order.append("agent")
        self.agent_kwargs = kwargs
        return Agent(
            id=AGENT_ID,
            principal_id=kwargs["principal_id"],
            name=kwargs["name"],
            role=kwargs["role"],
            mandate=Mandate(
                max_position_pct=kwargs["max_position_pct"],
                max_gross_pct=kwargs["max_gross_pct"],
                max_daily_loss_pct=kwargs["max_daily_loss_pct"],
                max_trades_per_day=kwargs["max_trades_per_day"],
            ),
            status=AgentStatus.ACTIVE,
            auto_level=AutoLevel(kwargs["auto_level"]),
            autoexec_enabled=False,
            memory_namespace=kwargs["memory_namespace"],
            playbook_id=kwargs.get("playbook_id"),
            owner_user_id=kwargs.get("owner_user_id"),
        )

    async def commit(self) -> None:
        self.order.append("commit")


class RecordingEvents:
    def __init__(self, order: list[str]) -> None:
        self.order = order

    async def upsert_policy(self, policy: Any) -> None:
        self.order.append("policy")


class CatalogWithSeed:
    def __init__(self, seed_files: dict[str, str] | None) -> None:
        self.seed_files = seed_files

    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        return MANDATE

    async def playbook_exists(self, playbook_id: int) -> bool:
        return True

    async def role_seed(self, name: str) -> dict[str, str] | None:
        return dict(self.seed_files) if self.seed_files is not None else None


class CatalogWithoutSeed:
    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        return MANDATE

    async def playbook_exists(self, playbook_id: int) -> bool:
        return True


class RecordingSeeder:
    def __init__(self, order: list[str]) -> None:
        self.order = order
        self.calls: list[tuple[UUID, dict[str, str]]] = []

    async def seed_workspace(self, *, agent_id: UUID, seed_files: dict[str, str]) -> None:
        self.order.append("seed")
        self.calls.append((agent_id, dict(seed_files)))


async def test_create_agent_seeds_role_files_before_commit() -> None:
    repo = RecordingRepo()
    events = RecordingEvents(repo.order)
    seeder = RecordingSeeder(repo.order)
    use_case = CreateAgent(
        repo,  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        CatalogWithSeed({"ROLE.md": "角色种子"}),  # type: ignore[arg-type]
        seeder,  # type: ignore[arg-type]
    )

    agent = await use_case.execute(name="阿甲", role="学徒角色", owner_user_id=None)

    assert agent.id == AGENT_ID
    assert seeder.calls == [(AGENT_ID, {"ROLE.md": "角色种子"})]
    assert repo.order == ["principal", "agent", "seed", "policy", "commit"]


async def test_create_agent_without_role_seed_or_catalog_method_is_noop() -> None:
    repo = RecordingRepo()
    events = RecordingEvents(repo.order)
    seeder = RecordingSeeder(repo.order)
    await CreateAgent(
        repo,  # type: ignore[arg-type]
        events,  # type: ignore[arg-type]
        CatalogWithSeed({}),  # type: ignore[arg-type]
        seeder,  # type: ignore[arg-type]
    ).execute(name="阿乙", role="空种子角色")
    repo2 = RecordingRepo()
    events2 = RecordingEvents(repo2.order)
    seeder2 = RecordingSeeder(repo2.order)
    await CreateAgent(
        repo2,  # type: ignore[arg-type]
        events2,  # type: ignore[arg-type]
        CatalogWithoutSeed(),  # type: ignore[arg-type]
        seeder2,  # type: ignore[arg-type]
    ).execute(name="阿丙", role="旧目录角色")
    assert seeder.calls == []
    assert seeder2.calls == []


async def test_role_workspace_seeder_adapter_delegates() -> None:
    repo = FakeMemoryRepo({"ROLE.md": ("已存在", 1)})
    result = await RoleWorkspaceSeeder(repo).seed_workspace(  # type: ignore[arg-type]
        agent_id=AGENT_ID, seed_files={"ROLE.md": "覆盖尝试", "SOUL.md": "新"}
    )
    assert result.created == ["SOUL.md"]
    assert result.skipped_existing == ["ROLE.md"]
    assert repo.files["ROLE.md"] == ("已存在", 1)
