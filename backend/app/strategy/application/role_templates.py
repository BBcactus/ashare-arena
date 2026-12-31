"""角色模板应用服务：列出模板、按模板实例化角色（自主成长 Phase 2）。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.trace import get_trace_id
from app.strategy.application.roles import (
    CreateRole,
    MandateDefaultsPort,
    RoleRepositoryPort,
)
from app.strategy.domain.role_cards import merge_role_card, render_role_card
from app.strategy.domain.role_templates import (
    RoleTemplate,
    get_role_template,
    list_role_templates,
)

EVIDENCE = "strategy.role_template（docs/design/autonomous-agent-growth.md §4.4 / §5.2）"

#: 模板实例化时允许由请求体覆盖的字段（其余字段由模板/服务端决定）。
_OVERRIDE_FIELDS = frozenset(
    {
        "mandate",
        "allowed_playbooks",
        "forbidden",
        "style",
        "horizon",
        "brief",
        "tags",
        "preset_subscriptions",
        "kind",
        "capabilities",
        "trading_enabled",
        "budget",
        "run_profile",
        "output_contract",
        "seed_version",
        "mentor_benchmark",
        "evaluation_contract",
    }
)

#: 调用方不允许通过模板实例化写入的字段（由模板/服务端决定）。
_IGNORED_OVERRIDE_FIELDS = frozenset({"template_key", "role_card"})


def list_template_payloads() -> list[dict[str, Any]]:
    return [template.to_payload() for template in list_role_templates()]


def template_payload(key: str) -> dict[str, Any]:
    return get_role_template(key).to_payload()


def _merge_seed_files(
    template: RoleTemplate,
    overrides: Mapping[str, Any],
    role_card: Mapping[str, Any] | None,
) -> tuple[dict[str, str], dict[str, Any]]:
    """合并模板种子与角色卡覆盖，返回 ``(seed_files, evaluation_contract)``。"""
    raw_seed = overrides.get("seed_files")
    if isinstance(raw_seed, Mapping):
        seed_files = {str(path): str(text) for path, text in raw_seed.items()}
    else:
        seed_files = dict(template.seed_files)

    contract = overrides.get("evaluation_contract")
    if not isinstance(contract, Mapping):
        contract = dict(template.evaluation_contract)

    card = role_card if isinstance(role_card, Mapping) else None
    if card:
        merged = merge_role_card(seed_files.get("ROLE.md"), card)
        seed_files["ROLE.md"] = render_role_card(merged)
        card_mode = merged.get("mode")
        if card_mode and "evaluation_contract" not in overrides:
            contract = dict(contract)
            contract["mode"] = card_mode
            contract["style_similarity_enabled"] = card_mode == "apprentice"
    return seed_files, dict(contract)


@dataclass(slots=True)
class InstantiateRoleTemplate:
    """用启动包模板创建一个角色（可同时写入角色卡字段并记录 template_key）。"""

    repository: RoleRepositoryPort
    mandate_defaults: MandateDefaultsPort | None = None

    async def execute(
        self,
        key: str,
        *,
        name: Any = None,
        overrides: Mapping[str, Any] | None = None,
        role_card: Mapping[str, Any] | None = None,
        actor_is_admin: bool = False,
        actor_user_id: UUID | None = None,
        actor_agent_id: UUID | None = None,
    ) -> ToolResult:
        template = get_role_template(key)
        raw_overrides = dict(overrides or {})
        for ignored in _IGNORED_OVERRIDE_FIELDS:
            raw_overrides.pop(ignored, None)

        seed_files, evaluation_contract = _merge_seed_files(
            template, raw_overrides, role_card
        )

        requested_source = raw_overrides.pop("source", None)
        if actor_is_admin:
            source = requested_source or "user"
        elif actor_agent_id is not None:
            source = "agent"
        else:
            source = "user"

        requested_agent_id = raw_overrides.pop("agent_id", None)
        role_agent_id = (
            requested_agent_id if actor_is_admin else actor_agent_id
        )
        visibility = raw_overrides.pop("visibility", "private") or "private"
        status = raw_overrides.pop("status", "active") or "active"

        requested_name = raw_overrides.pop("name", None)
        clean_name = name if name is not None else requested_name
        if clean_name is None or (isinstance(clean_name, str) and not clean_name.strip()):
            clean_name = template.name
        if not isinstance(clean_name, str):
            raise InvalidArgument(
                "角色名必须是字符串", code="strategy.role.invalid_name"
            )

        kwargs: dict[str, Any] = {
            "mandate": None,
            "allowed_playbooks": None,
            "forbidden": None,
            "style": None,
            "horizon": None,
            "brief": None,
            "tags": list(template.tags),
            "preset_subscriptions": None,
            "kind": None,
            "capabilities": None,
            "trading_enabled": None,
            "budget": None,
            "run_profile": None,
            "output_contract": None,
            "seed_files": seed_files,
            "seed_version": template.seed_version,
            "mentor_benchmark": dict(template.mentor_benchmark),
            "evaluation_contract": evaluation_contract,
        }
        for field_name, value in raw_overrides.items():
            if field_name in _OVERRIDE_FIELDS and value is not None:
                kwargs[field_name] = value

        use_case = CreateRole(self.repository, self.mandate_defaults)
        result = await use_case.execute(
            name=clean_name,
            source=source,
            agent_id=role_agent_id,
            user_id=actor_user_id,
            visibility=visibility,
            status=status,
            template_key=template.key,
            **kwargs,
        )
        return result


def instantiate_trace() -> str:
    return get_trace_id()


__all__ = [
    "EVIDENCE",
    "InstantiateRoleTemplate",
    "list_template_payloads",
    "template_payload",
]
