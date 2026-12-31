"""角色卡读取服务（自主成长 Phase 2）。

读取优先级：本 agent 工作区 ``ROLE.md`` 的当前内容 → 角色 seed_files 的 ``ROLE.md``
（尚未落盘时的启动卡）→ 空卡。后续评估状态由 ``evaluation_contract`` 与声明风格判定。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from app.strategy.application.roles import RoleRepositoryPort
from app.strategy.domain.models import Role
from app.strategy.domain.role_cards import (
    CARD_FIELDS,
    evaluation_contract_of,
    evaluation_status,
    parse_role_card,
)

ROLE_CARD_PATH = "ROLE.md"
EVIDENCE = "agent_memory_file(ROLE.md) + strategy.role(seed_files)"


class MemoryFileReaderPort(Protocol):
    async def get_memory_file(self, agent_id: UUID, path: str) -> Any | None: ...


def _role_seed_card(role: Role | None) -> dict[str, str]:
    if role is None:
        return {}
    files = role.seed_files if isinstance(role.seed_files, dict) else {}
    if not isinstance(files.get(ROLE_CARD_PATH), str):
        return {}
    return {str(k): str(v) for k, v in files.items()}


@dataclass(slots=True)
class GetAgentRoleCard:
    memory_repo: MemoryFileReaderPort
    role_repo: RoleRepositoryPort

    async def execute(
        self, *, agent_id: UUID, role_name: str | None
    ) -> dict[str, Any]:
        role: Role | None = None
        if role_name:
            role = await self.role_repo.get(role_name)
        seed_files = _role_seed_card(role)

        file = await self.memory_repo.get_memory_file(agent_id, ROLE_CARD_PATH)
        if file is not None and getattr(file, "content", None):
            source = "workspace"
            content = str(file.content)
        elif ROLE_CARD_PATH in seed_files:
            source = "role_seed"
            content = seed_files[ROLE_CARD_PATH]
        else:
            source = "none"
            content = ""

        fields = parse_role_card(content)
        contract = evaluation_contract_of(role.evaluation_contract) if role else {}
        declared_style = fields.get("declared_style")
        if declared_style is None and role is not None:
            declared_style = role.style
        mode = fields.get("mode") or (
            contract.get("mode") if isinstance(contract.get("mode"), str) else None
        )
        return {
            "agent_id": str(agent_id),
            "role_name": role_name,
            "path": ROLE_CARD_PATH if source != "none" else None,
            "source": source,
            "content": content,
            "fields": {key: fields.get(key) for key in CARD_FIELDS},
            "mode": mode,
            "declared_style": fields.get("declared_style"),
            "evaluation_status": evaluation_status(contract, declared_style),
            "evaluation_contract": contract,
            "template_key": role.template_key if role is not None else None,
            "mentor_benchmark": dict(role.mentor_benchmark) if role is not None else {},
            "seed_files": sorted(seed_files),
            "seed_version": role.seed_version if role is not None else None,
        }


__all__ = ["ROLE_CARD_PATH", "GetAgentRoleCard", "MemoryFileReaderPort"]
