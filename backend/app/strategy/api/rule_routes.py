"""策略规则 REST（S1 #1–#8 + S2 #9–#13/#18，`docs/design/intraday-strategy-execution.md` §9.1）。

- 写接口与试验预算同口径：`current_actor`（admin 会话+CSRF / agent 凭证 / owner JWT），
  复用 `strategy/api/routes.py` 的 `_journal_viewer` / `_audit`，不新增权限串。
- 用例全部在 `strategy/application/rule_lifecycle.py`、`rules.py`、`rule_replay.py`（门槛）、
  `rule_shadow.py`（影子/启用/信号）；这里只做请求解析、审计与事务提交
  （写与审计同一事务，失败由路由回滚）。
- 校验失败回 422，data 仍是四段 `{fact,gap,evidence,as_of}`（`fact.ok=false` + `errors[]`），
  另带 `code`/`detail` 供 MCP `_request` 透传；版本状态不变，只记 `validate_report`。
- 门槛未通过回 200 + `conclusion_allowed=false` + `reason_code`（记录已产生，版本留 `validated`）。
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Path, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.shared.kernel.envelope import api_ok
from app.shared.kernel.result import ToolResult
from app.strategy.api.routes import (
    _ActorDep,
    _audit,
    _journal_viewer,
    _SessionDep,
    _ViewerDep,
)
from app.strategy.application.rule_lifecycle import (
    CreateRule,
    CreateRuleVersion,
    SaveDraftRuleVersion,
    SetAccountSwitch,
    ValidateRuleVersion,
)
from app.strategy.application.rule_replay import GetReplayGate, RecordReplayGate
from app.strategy.application.rule_shadow import (
    ActivateRule,
    EnterShadow,
    GetShadow,
    ListSignals,
)
from app.strategy.application.rules import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    GetAccountSwitches,
    GetRule,
    ListRules,
)
from app.strategy.domain.rule import MAX_RULE_KEY_LENGTH, MAX_RULE_NAME_LENGTH
from app.strategy.domain.rule_state import STATUSES
from app.strategy.infrastructure.rule_replay_adapter import SqlRuleReplayRunner
from app.strategy.infrastructure.rule_repository import (
    SqlRuleFacts,
    SqlRuleRepository,
)

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])

_RuleIdPath = Annotated[int, Path(ge=1, description="策略规则 id")]
_VersionPath = Annotated[int, Path(ge=1, description="规则版本号（从 1 起）")]
_AccountIdPath = Annotated[UUID, Path(description="资金账户 id")]

VALIDATION_FAILED_CODE = "strategy.rule.validation_failed"


class RuleCreateBody(BaseModel):
    """建规则 + v1 draft。`agent_id` 仅 owner 可选；agent 凭证恒取自身。"""

    account_id: UUID = Field(..., description="绑定资金账户 id")
    agent_id: UUID | None = Field(
        None, description="owner 指定执行 agent（需已绑定该账户）；agent 凭证忽略此字段"
    )
    name: str = Field(..., description=f"规则名（去空白后 1–{MAX_RULE_NAME_LENGTH} 字）")
    rule_key: str | None = Field(
        None,
        description=f"机器标识（^[a-z0-9][a-z0-9_-]{{2,{MAX_RULE_KEY_LENGTH - 1}}}$）；缺省自动生成",
    )
    spec: Any = Field(None, description="规则 spec（schema_version=1，可先留空后存草稿）")


class RuleDraftBody(BaseModel):
    """存草稿（仅 draft 版本）：覆盖整份 spec（含 binding）。"""

    spec: Any = Field(..., description="规则 spec（含 binding）；显式 null 表示清空草稿")


class RuleVersionCreateBody(BaseModel):
    """新版本 draft（n+1）；可指定从某个旧版本复制 spec。"""

    copy_from_version: int | None = Field(
        None, ge=1, description="从该版本复制 spec；缺省取当前版本"
    )


class AccountSwitchBody(BaseModel):
    """账户策略总闸（`enabled=false` 不拦策略单，见设计 §5.5）。"""

    enabled: bool = Field(..., description="是否启用该账户策略总闸（启用即拦截新开策略仓）")
    reason: str | None = Field(None, description="变更原因（≤500 字）")


class ReplayGateBody(BaseModel):
    """回放门槛请求（#9）：缺省最近 20 个交易日，跨度 ≤36 自然日。"""

    start_date: Any = Field(None, description="回放开始日 YYYY-MM-DD（缺省最近 20 个交易日）")
    end_date: Any = Field(None, description="回放结束日 YYYY-MM-DD（缺省今日）")
    config: Any = Field(None, description="636 回放 config 覆盖项（白名单键；不接受 account_rules）")


def _facts(session: Any) -> SqlRuleFacts:
    return SqlRuleFacts(session)


def _repo(session: Any) -> SqlRuleRepository:
    return SqlRuleRepository(session)


def _actor_scope(actor: Any) -> str:
    return "admin" if actor.is_admin else actor.actor_type


def _validation_failed_response(result: ToolResult) -> JSONResponse:
    """422：四段 `data` + 错误 `code`/`detail`（供 MCP `_request` 与前端定位 path）。"""
    fact = result.fact if isinstance(result.fact, dict) else {}
    errors = fact.get("errors") or []
    data = result.to_dict()
    data["code"] = VALIDATION_FAILED_CODE
    data["detail"] = {
        "errors": errors,
        "spec_hash": fact.get("spec_hash"),
        "validate_report": fact.get("validate_report"),
    }
    return JSONResponse(
        status_code=422,
        content={
            "code": 422,
            "message": f"策略规则校验失败（{len(errors)} 项）",
            "data": data,
        },
    )


# ------------------------------------------------------------------ #1 创建


@router.post("/rules")
async def create_rule(session: _SessionDep, actor: _ActorDep, body: RuleCreateBody):
    """创建策略规则 + v1 `draft`（不执行交易、不下单）。"""
    result = await CreateRule(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        account_id=body.account_id,
        agent_id=body.agent_id,
        name=body.name,
        rule_key=body.rule_key,
        spec=body.spec,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    rule_payload = payload.get("rule") or {}
    version_payload = payload.get("version") or {}
    await _audit(
        session,
        actor,
        action="strategy.rule.created",
        subject_type="strategy_rule",
        subject_id=str(rule_payload.get("id")),
        detail={
            "rule_key": rule_payload.get("rule_key"),
            "version": version_payload.get("version"),
            "status": version_payload.get("status"),
            "spec_hash": version_payload.get("spec_hash"),
            "account_id": str(body.account_id),
            "agent_id": rule_payload.get("agent_id"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #2 列表


@router.get("/rules")
async def list_rules(
    session: _SessionDep,
    actor: _ViewerDep,
    account_id: Annotated[UUID | None, Query(description="按账户过滤")] = None,
    status: Annotated[
        str | None, Query(description=f"按状态过滤：{'/'.join(STATUSES)}")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """策略规则列表（owner 自己范围 / agent 自己 / admin 全部）。"""
    result = await ListRules(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        account_id=account_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #3 详情


@router.get("/rules/{rule_id}")
async def get_rule(session: _SessionDep, actor: _ViewerDep, rule_id: _RuleIdPath):
    """策略规则详情：版本摘要 + 门槛/影子占位（S2 落表）+ `auto_stop_reason`。"""
    result = await GetRule(_repo(session), _facts(session)).execute(
        _journal_viewer(actor), rule_id
    )
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #4 存草稿


@router.put("/rules/{rule_id}/versions/{version}")
async def save_rule_draft(
    session: _SessionDep,
    actor: _ActorDep,
    body: RuleDraftBody,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """存草稿（仅 `draft` 版本；spec 含 binding，重算 spec_hash）。"""
    result = await SaveDraftRuleVersion(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        rule_id=rule_id,
        version=version,
        spec=body.spec,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    rule_payload = payload.get("rule") or {}
    version_payload = payload.get("version") or {}
    await _audit(
        session,
        actor,
        action="strategy.rule.draft_saved",
        subject_type="strategy_rule_version",
        subject_id=str(version_payload.get("id")),
        detail={
            "rule_id": rule_id,
            "rule_key": rule_payload.get("rule_key"),
            "version": version,
            "status": version_payload.get("status"),
            "spec_hash": version_payload.get("spec_hash"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #5 两层校验


@router.post("/rules/{rule_id}/versions/{version}/validate")
async def validate_rule_version(
    session: _SessionDep,
    actor: _ActorDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """两层校验（静态白名单 + DB 绑定）；通过转 `validated`，失败 422 带 errors[] 且状态不变。"""
    result = await ValidateRuleVersion(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        rule_id=rule_id,
        version=version,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    ok_flag = bool(payload.get("ok"))
    rule_payload = payload.get("rule") or {}
    version_payload = payload.get("version") or {}
    errors = payload.get("errors") or []
    await _audit(
        session,
        actor,
        action="strategy.rule.validated",
        subject_type="strategy_rule_version",
        subject_id=str(version_payload.get("id")),
        result="success" if ok_flag else "failed",
        detail={
            "rule_id": rule_id,
            "rule_key": rule_payload.get("rule_key"),
            "version": version,
            "status": version_payload.get("status"),
            "spec_hash": payload.get("spec_hash"),
            "ok": ok_flag,
            "error_count": len(errors),
            "error_codes": [e.get("code") for e in errors if isinstance(e, dict)],
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    if not ok_flag:
        return _validation_failed_response(result)
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #6 新版本


@router.post("/rules/{rule_id}/versions")
async def create_rule_version(
    session: _SessionDep,
    actor: _ActorDep,
    rule_id: _RuleIdPath,
    body: RuleVersionCreateBody | None = None,
):
    """新建下一版本 `draft`（`n+1`；受 20 版本上限约束，可复制旧版 spec）。"""
    copy_from = body.copy_from_version if body is not None else None
    result = await CreateRuleVersion(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        rule_id=rule_id,
        copy_from_version=copy_from,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    rule_payload = payload.get("rule") or {}
    version_payload = payload.get("version") or {}
    await _audit(
        session,
        actor,
        action="strategy.rule.draft_saved",
        subject_type="strategy_rule_version",
        subject_id=str(version_payload.get("id")),
        detail={
            "rule_id": rule_id,
            "rule_key": rule_payload.get("rule_key"),
            "version": version_payload.get("version"),
            "status": version_payload.get("status"),
            "spec_hash": version_payload.get("spec_hash"),
            "new_version": True,
            "copied_from_version": payload.get("copied_from_version"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #7 账户开关列表


@router.get("/account-switches")
async def list_account_switches(session: _SessionDep, actor: _ViewerDep):
    """账户策略开关列表（按可见账户逐项返回；未设置过即默认关闭）。"""
    result = await GetAccountSwitches(_repo(session), _facts(session)).execute(
        _journal_viewer(actor)
    )
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #8 设账户开关


@router.put("/account-switches/{account_id}")
async def set_account_switch(
    session: _SessionDep,
    actor: _ActorDep,
    body: AccountSwitchBody,
    account_id: _AccountIdPath,
):
    """设置账户策略开关（owner 自己账户 / admin 任意账户；agent 403）。"""
    result = await SetAccountSwitch(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        account_id=account_id,
        enabled=body.enabled,
        reason=body.reason,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    switch_payload = payload.get("account_switch") or {}
    await _audit(
        session,
        actor,
        action="strategy.account_switch.set",
        subject_type="strategy_account_switch",
        subject_id=str(account_id),
        detail={
            "account_id": str(account_id),
            "enabled": switch_payload.get("enabled"),
            "reason": switch_payload.get("reason"),
            "changed": payload.get("changed"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #9 跑回放门槛

@router.post("/rules/{rule_id}/versions/{version}/replay-gate")
async def run_replay_gate(
    session: _SessionDep,
    actor: _ActorDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
    body: ReplayGateBody | None = None,
):
    """跑 636 回放门槛：三条件 + 30 天有效期。

    允许在 `validated` / `replay_checked` / `shadow` / `paused` / `auto_stopped`
    重跑（门槛过期恢复前必须重跑）；仅 `validated → replay_checked` 推进状态，
    其余状态保持原状态、只把版本 `replay_gate_id` 指向本次新记录。
    `draft` / `retired` / `active` 拒绝（409）。
    """
    result = await RecordReplayGate(
        _repo(session), _facts(session), SqlRuleReplayRunner(session)
    ).execute(
        _journal_viewer(actor),
        rule_id=rule_id,
        version=version,
        start_date=body.start_date if body is not None else None,
        end_date=body.end_date if body is not None else None,
        config=body.config if body is not None else None,
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    passed = bool(payload.get("conclusion_allowed"))
    gate_payload = payload.get("replay_gate") or {}
    await _audit(
        session,
        actor,
        action="strategy.rule.gate_recorded",
        subject_type="strategy_rule_version",
        subject_id=str(payload.get("version_id")),
        result="success" if passed else "failed",
        detail={
            "rule_id": rule_id,
            "rule_key": payload.get("rule_key"),
            "version": version,
            "status": payload.get("status"),
            "conclusion_allowed": passed,
            "reason_code": payload.get("reason_code"),
            "spec_hash": payload.get("spec_hash") or gate_payload.get("spec_hash"),
            "gate_id": gate_payload.get("id"),
            "data_fingerprint": payload.get("data_fingerprint"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #10 门槛结果


@router.get("/rules/{rule_id}/versions/{version}/replay-gate")
async def get_replay_gate(
    session: _SessionDep,
    actor: _ViewerDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """最新回放门槛记录 + 636 summary / warnings / data_fingerprint / as_of。"""
    result = await GetReplayGate(_repo(session), _facts(session)).execute(
        _journal_viewer(actor), rule_id=rule_id, version=version
    )
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #11 进影子


@router.post("/rules/{rule_id}/versions/{version}/shadow")
async def enter_shadow(
    session: _SessionDep,
    actor: _ActorDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """进入影子观察（`replay_checked → shadow`；门槛须未过期；重置观测起点）。"""
    result = await EnterShadow(_repo(session), _facts(session)).execute(
        _journal_viewer(actor), rule_id=rule_id, version=version
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    await _audit(
        session,
        actor,
        action="strategy.rule.shadow_entered",
        subject_type="strategy_rule_version",
        subject_id=str(payload.get("version_id")),
        detail={
            "rule_id": rule_id,
            "rule_key": payload.get("rule_key"),
            "version": version,
            "status": payload.get("status"),
            "shadow_reset": payload.get("shadow_reset"),
            "scope": "shadow",
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #12 影子进度


@router.get("/rules/{rule_id}/versions/{version}/shadow")
async def get_shadow(
    session: _SessionDep,
    actor: _ViewerDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """影子观测与资格进度（covered_seconds / evaluations / invariant_errors / 门槛）。"""
    result = await GetShadow(_repo(session), _facts(session)).execute(
        _journal_viewer(actor), rule_id=rule_id, version=version
    )
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #13 启用


@router.post("/rules/{rule_id}/versions/{version}/activate")
async def activate_rule_version(
    session: _SessionDep,
    actor: _ActorDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
):
    """启用版本（`shadow` / `standby` / `paused` / `auto_stopped` → `active`）。

    门槛有效、总闸/预算校验通过才转；仅 `shadow` 来源校验影子观察资格；
    同规则其它 `active` 版本在仓储层降级为 `standby`（S3 再 best-effort 撤其未成交买单）。
    """
    result = await ActivateRule(_repo(session), _facts(session)).execute(
        _journal_viewer(actor), rule_id=rule_id, version=version
    )
    payload = result.fact if isinstance(result.fact, dict) else {}
    await _audit(
        session,
        actor,
        action="strategy.rule.activated",
        subject_type="strategy_rule_version",
        subject_id=str(payload.get("version_id")),
        detail={
            "rule_id": rule_id,
            "rule_key": payload.get("rule_key"),
            "version": version,
            "status": payload.get("status"),
            "gate_expires_at": payload.get("gate_expires_at"),
            "actor_scope": _actor_scope(actor),
        },
    )
    await session.commit()
    return api_ok(result.to_dict())


# ------------------------------------------------------------------ #18 信号列表


@router.get("/rules/{rule_id}/versions/{version}/signals")
async def list_rule_signals(
    session: _SessionDep,
    actor: _ViewerDep,
    rule_id: _RuleIdPath,
    version: _VersionPath,
    status: Annotated[
        str | None, Query(description="按信号状态过滤：claimed/shadow/placed/rejected/error")
    ] = None,
    mode: Annotated[
        str | None, Query(description="按模式过滤：live/shadow")
    ] = None,
    code: Annotated[str | None, Query(description="按证券代码过滤")] = None,
    trade_date: Annotated[
        str | None, Query(description="按交易日过滤 YYYY-MM-DD")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = DEFAULT_LIST_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    """版本信号列表（影子信号 `mode=shadow, status=shadow`；仅读，按可见性过滤）。"""
    result = await ListSignals(_repo(session), _facts(session)).execute(
        _journal_viewer(actor),
        rule_id=rule_id,
        version=version,
        status=status,
        mode=mode,
        code=code,
        trade_date=trade_date,
        limit=limit,
        offset=offset,
    )
    return api_ok(result.to_dict())


__all__ = ["VALIDATION_FAILED_CODE", "router"]
