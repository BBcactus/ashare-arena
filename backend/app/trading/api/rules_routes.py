"""Agent 自设交易规则（片 B）：`rule_*` 的 REST 面。

规则归 agent 自己：`agent_id` 只从身份里取，body 不接受 agent_id，跨 agent 读写无从发起。
启停（`enabled`）给 owner 管理端留着字段与用例，管理端页面在后续片做。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.agent.domain.discipline import SCENE_SCREEN
from app.analysis.application.screen_query import ScreenQuery
from app.analysis.infrastructure.limit_up_history_repository import SqlLimitUpHistoryMarket
from app.analysis.infrastructure.screen_repository import SqlScreenMarket
from app.identity.api.deps import AgentIdentityDep
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params
from app.shared.kernel.time import now_cn
from app.trading.application import rules as rules_uc
from app.trading.application.preparation import (
    run_screen_preparation_checks,
    scene_audit_detail,
)
from app.trading.domain.trade_rule import TradeRule

router = APIRouter(
    prefix="/api/v1",
    tags=["trading"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)


class AccountScreenBody(BaseModel):
    """带绑定账户上下文的选股请求：只接受 DSL，不接受 agent_id（身份来自 apikey）。"""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID = Field(..., description="已绑定到当前 agent 的账户 id；规则只按该账户生效")
    query: dict[str, Any] = Field(..., description="结构化选股 DSL，与 /analysis/screen/query 相同")


class AgentScreenBody(BaseModel):
    """不带账户的通用选股请求：只接受 DSL，身份来自 apikey，按 Agent scope 自动准备场景记忆。"""

    model_config = ConfigDict(extra="forbid")

    query: dict[str, Any] = Field(..., description="结构化选股 DSL，与 /analysis/screen/query 相同")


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
    return api_ok(rules_uc.rules_payload(rules))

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


@router.post("/analysis/screen/account/query")
async def screen_query_for_account(
    request: Request, body: AccountScreenBody, identity: AgentIdentityDep
):
    """选股并自动应用作用到该绑定账户的已启用买入必要条件（排序分页前过滤）。

    账户未绑定到当前 agent 一律 404；不传/换账户不会泄漏别的账户的规则约束。
    """
    container = _container(request)
    async with container.repo_scope() as repo:
        constraints = await rules_uc.screen_constraints_for_account(
            repo, agent_id=identity.agent.id, account_id=body.account_id
        )
        result = await ScreenQuery(
            SqlScreenMarket(repo.session),
            limit_up_history=SqlLimitUpHistoryMarket(repo.session),
            constraints=constraints,
        ).execute(body.query)
        account = await repo.get_account(body.account_id)
        payload = _with_account_context(
            result.to_dict(),
            identity.agent.id,
            body.account_id,
            constraints,
            account_name=account.name if account else "",
        )
        payload = await _attach_screen_scene_memory(
            repo,
            payload,
            agent_id=identity.agent.id,
            scene_memory=container.scene_memory,
            actor_type="agent",
            actor_id=str(identity.agent.id),
            scope={"account": str(body.account_id)},
        )
        return api_ok(payload)


@router.post("/analysis/screen/account/explain")
async def screen_explain_for_account(
    request: Request, body: AccountScreenBody, identity: AgentIdentityDep
):
    """解释选股结果：额外给出账户必要条件的通过/不符合/待核实原因与排除诊断。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        constraints = await rules_uc.screen_constraints_for_account(
            repo, agent_id=identity.agent.id, account_id=body.account_id
        )
        result = await ScreenQuery(
            SqlScreenMarket(repo.session),
            limit_up_history=SqlLimitUpHistoryMarket(repo.session),
            constraints=constraints,
        ).explain(body.query)
        account = await repo.get_account(body.account_id)
        payload = _with_account_context(
            result.to_dict(),
            identity.agent.id,
            body.account_id,
            constraints,
            account_name=account.name if account else "",
        )
        payload = await _attach_screen_scene_memory(
            repo,
            payload,
            agent_id=identity.agent.id,
            scene_memory=container.scene_memory,
            actor_type="agent",
            actor_id=str(identity.agent.id),
            scope={"account": str(body.account_id)},
        )
        return api_ok(payload)


@router.post("/analysis/screen/agent/query")
async def screen_query_for_agent(
    request: Request, body: AgentScreenBody, identity: AgentIdentityDep
):
    """通用选股（不绑定账户）：不套用账户硬约束，但按 Agent scope 自动准备该场景的
    核心提醒/习惯并批量执行检查习惯；习惯只提示、不过滤候选。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await ScreenQuery(
            SqlScreenMarket(repo.session),
            limit_up_history=SqlLimitUpHistoryMarket(repo.session),
        ).execute(body.query)
        payload = await _attach_screen_scene_memory(
            repo,
            result.to_dict(),
            agent_id=identity.agent.id,
            scene_memory=container.scene_memory,
            actor_type="agent",
            actor_id=str(identity.agent.id),
            trigger="screen.generic",
        )
        return api_ok(payload)


@router.post("/analysis/screen/agent/explain")
async def screen_explain_for_agent(
    request: Request, body: AgentScreenBody, identity: AgentIdentityDep
):
    """通用选股解释（不绑定账户）：自动带出按 Agent scope 准备的场景记忆与检查缺口。"""
    container = _container(request)
    async with container.repo_scope() as repo:
        result = await ScreenQuery(
            SqlScreenMarket(repo.session),
            limit_up_history=SqlLimitUpHistoryMarket(repo.session),
        ).explain(body.query)
        payload = await _attach_screen_scene_memory(
            repo,
            result.to_dict(),
            agent_id=identity.agent.id,
            scene_memory=container.scene_memory,
            actor_type="agent",
            actor_id=str(identity.agent.id),
            trigger="screen.generic",
        )
        return api_ok(payload)


async def _attach_screen_scene_memory(
    repo: Any,
    payload: dict[str, Any],
    *,
    agent_id: UUID,
    scene_memory: Any,
    actor_type: str,
    actor_id: str,
    now: datetime | None = None,
    scope: Mapping[str, str] | None = None,
    trigger: str | None = None,
) -> dict[str, Any]:
    """选股命中后自动带出适用提醒并批量执行检查习惯，结果随响应返回并落审计。

    与手动 `memory_scene` 共用同一套场景直取与评估器；不依赖向量/会话历史。
    习惯只是提示，不改变入选；硬约束仍由 `account_constraints` 规则闸门执行。
    """
    fact = dict(payload.get("fact") or {})
    raw_day = fact.get("trade_date")
    if isinstance(raw_day, date):
        day = raw_day
    elif raw_day:
        day = date.fromisoformat(str(raw_day)[:10])
    else:
        day = now_cn().date()
    codes = [
        str(item.get("code"))
        for item in fact.get("items") or []
        if str(item.get("code") or "").strip()
    ]
    current = now or now_cn()
    prep = await run_screen_preparation_checks(
        scene_memory,
        agent_id=agent_id,
        codes=codes,
        today=day,
        now=current,
        limit_up_history=SqlLimitUpHistoryMarket(repo.session),
        scope=scope,
    )
    if prep is None:
        return payload
    if any(
        prep.get(key)
        for key in ("checks", "reminders", "suggestions", "constraints", "error")
    ):
        await audit_record(
            repo.session,
            AuditRecord(
                actor_type=actor_type,
                actor_id=actor_id,
                action="memory.scene_prepare",
                subject_type="agent_scene",
                subject_id=SCENE_SCREEN,
                result="success",
                detail=scene_audit_detail(
                    prep,
                    agent_id=agent_id,
                    scene=SCENE_SCREEN,
                    automatic=True,
                    trigger=trigger,
                ),
            ),
        )
        await repo.commit()
    fact["scene_memory"] = prep
    return {**payload, "fact": fact}


def _with_account_context(
    payload: dict[str, Any],
    agent_id: UUID,
    account_id: UUID,
    constraints: list[Any],
    *,
    account_name: str = "",
) -> dict[str, Any]:
    fact = dict(payload.get("fact") or {})
    fact["account_context"] = {
        "agent_id": str(agent_id),
        "account_id": str(account_id),
        "account_name": account_name,
        "constraints_applied": len(constraints),
        "rule_ids": [item.rule_id for item in constraints],
    }
    return {**payload, "fact": fact}
