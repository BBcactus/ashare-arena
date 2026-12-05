"""Agent 自设交易规则（片 B）：`rule_*` 的 REST 面。

规则归 agent 自己：`agent_id` 只从身份里取，body 不接受 agent_id，跨 agent 读写无从发起。
启停（`enabled`）给 owner 管理端留着字段与用例，管理端页面在后续片做。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.identity.api.deps import AgentIdentityDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.trading.application import rules as rules_uc
from app.trading.domain.trade_rule import TradeRule, rule_catalog

router = APIRouter(
    prefix="/api/v1",
    tags=["trading"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class RuleAddBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_type: str = Field(..., description="规则类型，见 GET /api/v1/rules 的 supported_types")
    params: dict[str, Any] = Field(default_factory=dict, description="规则参数，按类型严格校验")
    note: str = Field("", max_length=200, description="给自己看的备注")


def _container(request: Request):
    return request.app.state.trading


def _rule_payload(rule: TradeRule) -> dict[str, Any]:
    return rule.to_payload()


@router.get("/rules")
async def list_rules(request: Request, identity: AgentIdentityDep):
    """当前 agent 的全部规则 + 支持的类型目录（agent 据此知道 rule_add 该传什么）。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        rules = await rules_uc.list_rules(repo, agent_id=identity.agent.id)
    items = [_rule_payload(rule) for rule in rules]
    return api_ok(
        {
            "rules": items,
            "count": len(items),
            "enabled_count": sum(1 for rule in rules if rule.enabled),
            "supported_types": rule_catalog(),
        }
    )


@router.post("/rules")
async def add_rule(request: Request, body: RuleAddBody, identity: AgentIdentityDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        rule = await rules_uc.add_rule(
            repo,
            agent_id=identity.agent.id,
            rule_type=body.rule_type,
            params=body.params,
            note=body.note,
        )
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="rule_add",
                subject_type="trade_rule",
                subject_id=str(rule.id),
                result="success",
                detail={
                    "rule_type": rule.rule_type.value,
                    "params": rule.params,
                    "note": rule.note,
                },
            ),
        )
        await repo.commit()
    return api_ok(_rule_payload(rule))


@router.delete("/rules/{rule_id}")
async def remove_rule(request: Request, rule_id: int, identity: AgentIdentityDep):
    container = _container(request)
    async with container.repo_scope() as repo:
        rule = await rules_uc.remove_rule(repo, agent_id=identity.agent.id, rule_id=rule_id)
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type="agent",
                actor_id=str(identity.agent.id),
                action="rule_remove",
                subject_type="trade_rule",
                subject_id=str(rule_id),
                result="success",
                detail={"rule_type": rule.rule_type.value, "params": rule.params},
            ),
        )
        await repo.commit()
    return api_ok({"rule_id": rule_id, "removed": True, "rule_type": rule.rule_type.value})
