"""比赛管理后台 REST（`/api/v1/admin/contests`，管理员 Cookie 会话 + RBAC）。

前端 `/admin/contests` 用；用户侧 `/api/v1/contests` 只保留报名/取消/退赛。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field

from app.competition.application.contests import (
    ApproveEntry,
    CancelContest,
    CreateContest,
    GetAnnouncementStatus,
    GetContest,
    GetContestPrompt,
    ListContests,
    ListEntries,
    PushContestAnnouncement,
    RejectEntry,
    SetContestPrompt,
    SettleContest,
    TransitionContest,
    UpdateContest,
)
from app.competition.application.prompt_presets import (
    DeletePromptPreset,
    ListPromptPresets,
    SavePromptPreset,
)
from app.competition.domain.contest_params import (
    DEFAULT_PARAMS,
    board_options,
    contest_account_rules,
)
from app.competition.domain.models import ContestStatus, Duration, Eligibility
from app.competition.infrastructure.adapters import SqlAgentDirectory, TradingAccountAdapter
from app.competition.infrastructure.prompt_presets import SqlPromptPresetRepository
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.core.config import settings
from app.identity.api.admin_deps import require_admin
from app.identity.domain.admin import AdminPrincipal
from app.shared.audit.records import AuditRecord
from app.shared.audit.store import record as audit_record
from app.shared.infra.db import session_scope
from app.shared.kernel.envelope import api_ok
from app.shared.kernel.query import reject_unknown_query_params

router = APIRouter(
    prefix="/api/v1/admin", tags=["admin-contest"],
    # 未声明的查询参数直接 422：FastAPI 默认静默忽略，调用方会拿着默认值当查询结果用。
    dependencies=[Depends(reject_unknown_query_params)],
)

AdminDep = Annotated[AdminPrincipal, Depends(require_admin("contest:contest:read"))]
AdminWriteDep = Annotated[AdminPrincipal, Depends(require_admin("contest:contest:write"))]
AdminSettleDep = Annotated[AdminPrincipal, Depends(require_admin("contest:settle:write"))]


class ContestBody(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    start_date: date
    duration: Duration = Duration.SEASON_90
    end_date: date | None = None
    entry_fee: Decimal = Field(Decimal("10000.00"), ge=0)
    eligibility: Eligibility = Eligibility.OPEN
    initial_capital: Decimal = Field(Decimal("100000.00"), gt=0)
    prize_pool: Decimal | None = Field(None, ge=0)
    prize_split: list[float] | None = None
    params: dict | None = None
    # 自定义提示词（item 358）：传了就落原文、跳过模板渲染；不传维持模板。
    prompt_text: str | None = None


class ContestPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=64)
    start_date: date | None = None
    end_date: date | None = None
    entry_fee: Decimal | None = Field(None, ge=0)
    eligibility: Eligibility | None = None
    initial_capital: Decimal | None = Field(None, gt=0)
    prize_split: list[float] | None = None
    params: dict | None = None
    prompt_text: str | None = None


class PromptBody(BaseModel):
    """提示词正文。空白的判定在用例层（返回统一 `contest.prompt_empty` 信封）。"""

    prompt_text: str


class PresetBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=100_000)
    expected_version: int = Field(0, ge=0, le=2_147_483_646)


class PresetDeleteBody(BaseModel):
    expected_version: int = Field(ge=1, le=2_147_483_646)


class AnnouncementBody(BaseModel):
    request_id: UUID
    message: str = Field("", max_length=2000)


class ReasonBody(BaseModel):
    reason: str = ""


class TransitionBody(BaseModel):
    status: ContestStatus
    reason: str = ""


class SettleBody(BaseModel):
    """人工豁免赛末末日校验（F8/G2/G4）：仅管理员 settling 入口，MCP/agent 不暴露。"""

    accept_final_day_anomaly: bool = False
    # 只传 accept=True 时校验 4–200 个可见字符；校验在用例层（统一 400 信封）。
    reason: str = ""


def _trading(request: Request) -> TradingAccountAdapter:
    return TradingAccountAdapter(settings, request.app.state.trading.market)


@router.get("/contests")
async def admin_list_contests(
    admin: AdminDep,
    status: Annotated[ContestStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    async with session_scope() as session:
        items = await ListContests(SqlContestRepository(session)).execute(
            status=status, limit=limit
        )
    return api_ok({"items": items, "count": len(items)})


@router.post("/contests")
async def admin_create_contest(body: ContestBody, request: Request, admin: AdminWriteDep):
    async with session_scope() as session:
        contest = await CreateContest(SqlContestRepository(session)).execute(
            name=body.name,
            start_date=body.start_date,
            duration=body.duration,
            end_date=body.end_date,
            entry_fee=body.entry_fee,
            eligibility=body.eligibility,
            initial_capital=body.initial_capital,
            prize_pool=body.prize_pool,
            prize_split=body.prize_split,
            params=body.params,
            prompt_text=body.prompt_text,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.create",
                subject_type="contest",
                subject_id=str(contest.get("id")),
                result="success",
                detail={"name": body.name, "start_date": str(body.start_date)},
            ),
        )
        await session.commit()
    return api_ok(contest)


@router.get("/contests/account-rule-options")
async def admin_contest_account_rule_options(admin: AdminDep):
    """赛制账户规则的可选值（item 360）：板块枚举 + 默认规则 + 常见禁买标签。

    **注册在 `/contests/{contest_id}` 之前**，否则 "account-rule-options" 会被当成
    contest_id 解析成 422。板块清单与账户配置同源（`Board` + `MARKET_LABELS`），
    前端不写死。
    """
    return api_ok(
        {
            "boards": board_options(),
            "defaults": contest_account_rules(DEFAULT_PARAMS).to_payload(),
            "forbidden_presets": list(DEFAULT_PARAMS.get("forbidden") or []),
        }
    )


@router.get("/contests/prompt-presets")
async def admin_list_prompt_presets(admin: AdminDep):
    """按赛期时长的预设模板（1w/1m/1q，顺序固定，无单日赛）。

    必须声明在 `/contests/{contest_id}` 之前：动态段是 int，先匹配到它会 422。
    """
    async with session_scope() as session:
        items = await ListPromptPresets(SqlPromptPresetRepository(session)).execute()
    return api_ok(items)


async def _save_preset(key: str, body: PresetBody, admin: AdminPrincipal):
    async with session_scope() as session:
        result = await SavePromptPreset(SqlPromptPresetRepository(session)).execute(
            key=key, name=body.name, text=body.text, expected_version=body.expected_version,
        )
        await audit_record(session, AuditRecord(
            actor_type="admin", actor_id=admin.user.id, action="admin.contest.preset_save",
            subject_type="contest_prompt_preset", subject_id=key, result="success",
            detail={"name": result["name"], "version": result["version"], "chars": len(body.text)},
        ))
    return api_ok(result)


@router.post("/contests/prompt-presets")
async def admin_create_prompt_preset(body: PresetBody, admin: AdminWriteDep):
    return await _save_preset(f"custom-{uuid4()}", body.model_copy(update={"expected_version": 0}), admin)


@router.put("/contests/prompt-presets/{key}")
async def admin_save_prompt_preset(
    key: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")],
    body: PresetBody, admin: AdminWriteDep,
):
    return await _save_preset(key, body, admin)


@router.delete("/contests/prompt-presets/{key}")
async def admin_delete_prompt_preset(
    key: Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9_-]{0,79}$")],
    body: PresetDeleteBody, admin: AdminWriteDep,
):
    async with session_scope() as session:
        result = await DeletePromptPreset(SqlPromptPresetRepository(session)).execute(
            key=key, expected_version=body.expected_version,
        )
        await audit_record(session, AuditRecord(
            actor_type="admin", actor_id=admin.user.id, action="admin.contest.preset_delete",
            subject_type="contest_prompt_preset", subject_id=key, result="success", detail=result,
        ))
    return api_ok(result)


@router.get("/contests/{contest_id}/announcements")
async def admin_contest_announcements(contest_id: int, admin: AdminDep):
    async with session_scope() as session:
        result = await GetAnnouncementStatus(SqlContestRepository(session)).execute(contest_id=contest_id)
    return api_ok(result)


@router.post("/contests/{contest_id}/announcements")
async def admin_push_contest_announcement(contest_id: int, body: AnnouncementBody, admin: AdminWriteDep):
    async with session_scope() as session:
        result = await PushContestAnnouncement(SqlContestRepository(session)).execute(
            contest_id=contest_id, request_id=body.request_id, message=body.message,
        )
        await audit_record(session, AuditRecord(
            actor_type="admin", actor_id=admin.user.id, action="admin.contest.announce",
            subject_type="contest", subject_id=str(contest_id), result="success",
            detail={"request_id": str(body.request_id), "created": result["created"],
                    "recipients": len(result["announced"]), "message": body.message},
        ))
    return api_ok(result)


@router.get("/contests/{contest_id}/prompt")
async def admin_get_contest_prompt(contest_id: int, admin: AdminDep):
    async with session_scope() as session:
        prompt = await GetContestPrompt(SqlContestRepository(session)).execute(
            contest_id=contest_id
        )
    return api_ok(prompt)


@router.put("/contests/{contest_id}/prompt")
async def admin_set_contest_prompt(
    contest_id: int, body: PromptBody, admin: AdminWriteDep
):
    async with session_scope() as session:
        prompt = await SetContestPrompt(SqlContestRepository(session)).execute(
            contest_id=contest_id, prompt_text=body.prompt_text
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.prompt_update",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={
                    "prompt_version": prompt["prompt_version"],
                    "previous_version": prompt["previous_version"],
                    "chars": len(prompt["prompt_text"]),
                },
            ),
        )
        await session.commit()
    return api_ok(prompt)


@router.get("/contests/{contest_id}")
async def admin_get_contest(contest_id: int, admin: AdminDep):
    async with session_scope() as session:
        contest = await GetContest(SqlContestRepository(session)).execute(contest_id)
    return api_ok(contest)


@router.patch("/contests/{contest_id}")
async def admin_update_contest(
    contest_id: int, body: ContestPatch, request: Request, admin: AdminWriteDep
):
    async with session_scope() as session:
        contest = await UpdateContest(SqlContestRepository(session)).execute(
            contest_id=contest_id,
            name=body.name,
            start_date=body.start_date,
            end_date=body.end_date,
            entry_fee=body.entry_fee,
            eligibility=body.eligibility,
            initial_capital=body.initial_capital,
            prize_split=body.prize_split,
            params=body.params,
            prompt_text=body.prompt_text,
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.update",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"fields": sorted(body.model_dump(exclude_none=True))},
            ),
        )
        await session.commit()
    return api_ok(contest)


@router.get("/contests/{contest_id}/entries")
async def admin_list_entries(contest_id: int, admin: AdminDep):
    async with session_scope() as session:
        result = await ListEntries(SqlContestRepository(session)).execute(
            contest_id=contest_id
        )
    return api_ok(result)


@router.post("/contests/{contest_id}/cancel")
async def admin_cancel_contest(
    contest_id: int,
    request: Request,
    admin: AdminWriteDep,
    body: ReasonBody | None = None,
):
    reason = body.reason if body else ""
    async with session_scope() as session:
        result = await CancelContest(
            SqlContestRepository(session), _trading(request)
        ).execute(contest_id=contest_id, reason=reason)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.cancel",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"reason": reason, "refunded": result.get("refunded")},
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/contests/{contest_id}/settle")
async def admin_settle_contest(
    contest_id: int,
    request: Request,
    admin: AdminSettleDep,
    body: SettleBody | None = None,
):
    accept_anomaly = bool(body and body.accept_final_day_anomaly)
    waiver_reason = body.reason if body else ""
    async with session_scope() as session:
        result = await SettleContest(
            SqlContestRepository(session),
            SqlAgentDirectory(),
            _trading(request),
            # 赛末最后一个交易日校验：结算必须确认 end_date 前最后一个交易日已有冻结
            # 快照（fail closed），日历来自 marketdata 只读 port。
            request.app.state.marketdata.calendar,
        ).execute(
            contest_id=contest_id,
            accept_final_day_anomaly=accept_anomaly,
            reason=waiver_reason,
        )
        audit_detail: dict[str, object] = {
            "paid": result["paid"],
            "eliminated": result["eliminated"],
        }
        # 人工豁免必须可审计（F8/G8/N1）：reason 与 expected/final/entries 与 409 detail
        # 同口径；日历类另带机器判定码 calendar_code（P3-4），expected 不可算时带
        # expected_unavailable_reason。正常结算不写这些键，避免审计行多出恒为 null 的字段。
        for key in (
            "waiver_reason",
            "end_date",
            "expected_trade_date",
            "expected_unavailable_reason",
            "final_date",
            "entries",
            "calendar_code",
            "final_day_waived",
            "calendar_unknown_waived",
            "active_snapshot_waived",
        ):
            if key in result:
                audit_detail[key] = result[key]
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.settle",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail=audit_detail,
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/contests/{contest_id}/transition")
async def admin_transition_contest(
    contest_id: int, body: TransitionBody, request: Request, admin: AdminWriteDep
):
    async with session_scope() as session:
        result = await TransitionContest(
            SqlContestRepository(session), _trading(request)
        ).execute(contest_id=contest_id, target=body.status, reason=body.reason)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.transition",
                subject_type="contest",
                subject_id=str(contest_id),
                result="success",
                detail={"to": body.status.value, "reason": body.reason},
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/contests/{contest_id}/entries/{entry_id}/approve")
async def admin_approve_entry(
    contest_id: int, entry_id: int, request: Request, admin: AdminWriteDep
):
    async with session_scope() as session:
        result = await ApproveEntry(
            SqlContestRepository(session), SqlAgentDirectory(), _trading(request)
        ).execute(contest_id=contest_id, entry_id=entry_id)
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.entry_approve",
                subject_type="contest_entry",
                subject_id=str(entry_id),
                result="success",
                detail={"contest_id": contest_id, "agent_id": result.get("agent_id")},
            ),
        )
        await session.commit()
    return api_ok(result)


@router.post("/contests/{contest_id}/entries/{entry_id}/reject")
async def admin_reject_entry(
    contest_id: int,
    entry_id: int,
    request: Request,
    admin: AdminWriteDep,
    body: ReasonBody | None = None,
):
    reason = body.reason if body else ""
    async with session_scope() as session:
        result = await RejectEntry(SqlContestRepository(session)).execute(
            contest_id=contest_id, entry_id=entry_id, reason=reason
        )
        await audit_record(
            session,
            AuditRecord(
                actor_type="admin",
                actor_id=admin.user.id,
                action="admin.contest.entry_reject",
                subject_type="contest_entry",
                subject_id=str(entry_id),
                result="success",
                detail={"contest_id": contest_id, "reason": reason},
            ),
        )
        await session.commit()
    return api_ok(result)
