"""承诺履约用例：创建 / 查询 / 取消 / 替代 / 授权只读工具。

领域判定在 `app/agent/domain/commitment.py`；这里只做：
1. **服务端取作用域**（owner / agent / room）并校验，不接受客户端自报；
2. 把承诺与「下一次」agenda 行在同一事务里落库（真正派发仍由 `AgendaDispatcher`）；
3. 读回已落库的轨迹，组装证据后调纯判定，返回用户能看懂的结论。

没有第二套调度器、没有开放执行接口：工具名只是引用，执行仍走 listener 自己的 MCP。
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import UUID

from app.agent.domain.commitment import (
    Cadence,
    Commitment,
    CommitmentOccurrence,
    CommitmentScope,
    EvidenceCoverage,
    FulfillmentStatus,
    FulfillmentVerdict,
    PersistenceReceipt,
    ReceiptKind,
    TimeWindow,
    assess_scheduling,
    evaluate_fulfillment,
    next_occurrence_at,
)
from app.agent.domain.commitment_ports import CommitmentEvidencePort
from app.agent.domain.commitment_reasons import reason_text, status_text
from app.agent.domain.commitment_tools import (
    authorized_read_only_tools,
    unauthorized_tool_names,
)
from app.agent.domain.models import AgendaItem, AgendaKind, AgendaStatus, ChatRole
from app.agent.domain.outputs import OUTPUT_KINDS
from app.agent.domain.ports import AgentRepositoryPort
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.audit.records import AuditRecord
from app.shared.events.domain.catalog import (
    COMMITMENT_UNFULFILLED_TYPE,
    severity_of,
)
from app.shared.events.domain.models import NewEvent
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import now_utc, to_beijing_iso, to_cn

MAX_COMMITMENT_HORIZON_DAYS = 30
MAX_COMMITMENT_TITLE_CHARS = 200
MIN_EXECUTION_WINDOW = timedelta(minutes=1)
MAX_EXECUTION_WINDOW = timedelta(days=1)
_LISTENER_ONLINE_TTL = timedelta(seconds=90)
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _require_text(value: str, *, field: str, limit: int) -> str:
    text = (value or "").strip()
    if not text:
        raise InvalidArgument(f"{field} 必填")
    if len(text) > limit:
        raise InvalidArgument(f"{field} 超过 {limit} 字")
    return text


def _iso(value: datetime | None) -> str | None:
    return to_beijing_iso(value) if value is not None else None


def _normalize_tools(values: list[str] | None) -> tuple[str, ...]:
    names = tuple(dict.fromkeys((value or "").strip() for value in (values or ())))
    if any(not name for name in names):
        raise InvalidArgument("required_tools 不能包含空名字")
    for name in names:
        if not _TOOL_NAME_RE.fullmatch(name):
            raise InvalidArgument(
                f"工具名 {name!r} 不合法：只允许字母/数字/下划线/点/短横线",
                code="commitment.invalid_tool_name",
            )
    return names


def _normalize_artifacts(values: list[str] | None) -> tuple[str, ...]:
    kinds = tuple(dict.fromkeys((value or "").strip() for value in (values or ())))
    invalid = [kind for kind in kinds if kind not in OUTPUT_KINDS]
    if invalid:
        raise InvalidArgument(
            f"产物种类只能是 {'/'.join(OUTPUT_KINDS)}",
            code="commitment.invalid_artifact_kind",
            detail={"invalid": invalid},
        )
    return kinds


def _scope_matches(commitment: Commitment, *, owner_user_id: UUID | None, agent_id: UUID) -> bool:
    """服务端算出来的 owner/agent 必须与落库时逐字一致。"""
    return commitment.scope.agent_id == agent_id and commitment.scope.owner_user_id == owner_user_id


def _first_trigger_for(commitment: Commitment) -> datetime:
    """幂等重试只补回**原请求那一次**的 agenda，不替调度器排新的一轮。

    每交易日承诺的「下一次」由 `AgendaDispatcher` 在本次触发后单独落库；重试如果
    发生在触发之后，今天/明天的行已经存在，按原 `due_at` 回查即可。这里绝不能
    顺手取「当前之后的下一次」，否则一次重试会多排一天。周度承诺的首次触发可能
    因配置周几 / 非交易日顺延而晚于锚点 `due_at`，但只由锚点本身确定，不随时间漂移。
    """
    if commitment.cadence == Cadence.WEEKLY:
        first = next_occurrence_at(
            commitment, after=to_cn(commitment.due_at) - timedelta(microseconds=1)
        )
        if first is None:
            raise InvalidArgument("找不到下一个交易日")
        return first
    return commitment.due_at


def _commitment_id_for(
    *,
    agent_id: UUID,
    owner_user_id: UUID | None,
    room_id: int | None,
    title: str,
    due_at: datetime,
    cadence: Cadence,
    cadence_weekday: int | None,
    execution_window: timedelta,
    required_tools: tuple[str, ...],
    required_artifacts: tuple[str, ...],
    data_window_start: datetime | None,
    data_window_end: datetime | None,
    source_message_id: int | None,
    reply_message_id: int | None,
) -> str:
    """同一承诺请求得到同一 id：MCP / REST 超时重试不会多出一份。

    不能用随机 id 再靠去重查询兜——两个并发重试会各自查到「还没有」然后各插一行。
    这里把**服务端归一后的请求内容**（不含 now）做成稳定摘要，数据库主键就是
    幂等键；两次完全相同的请求第二次直接命中已有行。内容真的改了（时刻、工具、
    节奏）就是另一条承诺，不会被误合并。
    """
    body = {
        "agent_id": str(agent_id),
        "owner_user_id": str(owner_user_id) if owner_user_id is not None else None,
        "room_id": room_id,
        "title": title,
        "due_at": due_at.isoformat(),
        "cadence": cadence.value,
        "execution_window_seconds": int(execution_window.total_seconds()),
        "required_tools": list(required_tools),
        "required_artifacts": list(required_artifacts),
        "data_window_start": (
            data_window_start.isoformat() if data_window_start is not None else None
        ),
        "data_window_end": (
            data_window_end.isoformat() if data_window_end is not None else None
        ),
        "source_message_id": source_message_id,
        "reply_message_id": reply_message_id,
    }
    # 仅在周度承诺时加进摘要：保持旧节奏的幂等 id 不变。
    if cadence_weekday is not None:
        body["cadence_weekday"] = cadence_weekday
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return f"cm_{digest[:32]}"


@dataclass(slots=True)
class CreateCommitment:
    agents: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        room_id: int | None,
        title: str,
        due_at: datetime,
        cadence: Cadence | str = Cadence.ONCE,
        cadence_weekday: int | None = None,
        execution_window: timedelta = timedelta(hours=1),
        required_tools: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        data_window_start: datetime | None = None,
        data_window_end: datetime | None = None,
        source_message_id: int | None = None,
        reply_message_id: int | None = None,
        created_by: str = "agent",
        now: datetime | None = None,
        commit: bool = True,
    ) -> dict:
        current = to_cn(now or now_utc())
        try:
            cadence_value = Cadence(str(cadence))
        except ValueError:
            raise InvalidArgument(
                "cadence 只能是 once / every_trading_day / weekly"
            ) from None
        if cadence_value == Cadence.WEEKLY:
            if (
                isinstance(cadence_weekday, bool)
                or cadence_weekday is None
                or not 1 <= cadence_weekday <= 7
            ):
                raise InvalidArgument(
                    "周度承诺必须给出 cadence_weekday（1=周一…7=周日）",
                    code="commitment.invalid_cadence_weekday",
                )
        elif cadence_weekday is not None:
            raise InvalidArgument(
                "只有 weekly 承诺才能给 cadence_weekday",
                code="commitment.invalid_cadence_weekday",
            )
        title_text = _require_text(
            title, field="承诺内容", limit=MAX_COMMITMENT_TITLE_CHARS
        )
        due = to_cn(due_at)
        if due <= current:
            raise InvalidArgument("承诺时点必须晚于当前时间")
        if due > current + timedelta(days=MAX_COMMITMENT_HORIZON_DAYS):
            raise InvalidArgument(f"承诺最远 {MAX_COMMITMENT_HORIZON_DAYS} 天")
        if not MIN_EXECUTION_WINDOW <= execution_window <= MAX_EXECUTION_WINDOW:
            raise InvalidArgument("执行窗口需在 1 分钟到 24 小时之间")
        if cadence_value == Cadence.ONCE and not is_trading_day(due.date()):
            raise InvalidArgument(
                "一次性承诺的日期不是交易日；请选一个交易日，或改用每交易日",
                code="commitment.trigger_not_trading_day",
            )

        tools = _normalize_tools(required_tools)
        artifacts = _normalize_artifacts(required_artifacts)
        grants = await self.agents.list_readonly_tool_names(agent_id)
        allowed = authorized_read_only_tools(grants)
        rejected = unauthorized_tool_names(tools, allowed)
        if rejected:
            raise Forbidden(
                "承诺引用了未登记或未授权的只读工具",
                code="commitment.tool_not_authorized",
                detail={"tools": list(rejected)},
            )

        if data_window_start is not None and data_window_end is not None:
            data_window_start = to_cn(data_window_start)
            data_window_end = to_cn(data_window_end)
            if data_window_end < data_window_start:
                raise InvalidArgument("数据窗结束不能早于开始")
        elif data_window_start is not None or data_window_end is not None:
            raise InvalidArgument("数据窗开始和结束必须成对给出")

        await self._check_message(
            agent_id=agent_id,
            message_id=source_message_id,
            field="source_message_id",
            expected_role=None,
        )
        await self._check_message(
            agent_id=agent_id,
            message_id=reply_message_id,
            field="reply_message_id",
            expected_role=ChatRole.AGENT,
        )

        commitment_id = _commitment_id_for(
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            room_id=room_id,
            title=title_text,
            due_at=due,
            cadence=cadence_value,
            cadence_weekday=cadence_weekday,
            execution_window=execution_window,
            required_tools=tools,
            required_artifacts=artifacts,
            data_window_start=data_window_start,
            data_window_end=data_window_end,
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
        )
        existing = await self.agents.get_commitment(commitment_id)
        if existing is not None:
            if not _scope_matches(
                existing, owner_user_id=owner_user_id, agent_id=agent_id
            ):
                # 摘要里已经带了 agent/owner；走到这里说明存储行被篡改或碰撞，
                # 绝不能把别人的承诺当成自己的幂等命中返回。
                raise Forbidden("承诺不属于当前 agent", code="commitment.scope_mismatch")
            if existing.canceled_at is not None or existing.superseded_by:
                if commit:
                    await self.agents.commit()
                verdict = assess_scheduling(
                    existing,
                    None,
                    now=current,
                    authorized_read_only_tools=allowed,
                )
                return {
                    "commitment": _commitment_dict(existing),
                    "scheduled": verdict.scheduled,
                    "scheduling_status": verdict.status.value,
                    "next_trigger_at": _iso(verdict.next_trigger_at),
                    "reasons": list(verdict.reasons),
                    "reason_text": [reason_text(code) for code in verdict.reasons],
                    "agenda_id": None,
                    "note": _verification_note(existing),
                    "idempotent_replay": True,
                }
            agenda = await self.agents.ensure_commitment_agenda(
                agent_id=agent_id,
                commitment_id=commitment_id,
                kind=AgendaKind.PLAN,
                question=existing.title,
                due_at=_first_trigger_for(existing),
                priority=2,
                created_by=f"commitment:{commitment_id}",
            )
            if commit:
                await self.agents.commit()
            verdict = assess_scheduling(
                existing,
                PersistenceReceipt(
                    kind=ReceiptKind.AGENDA_ITEM,
                    agenda_id=agenda.id,
                    stored_due_at=agenda.due_at,
                    cadence=existing.cadence,
                    next_trigger_at=agenda.due_at,
                ),
                now=current,
                authorized_read_only_tools=allowed,
            )
            return {
                "commitment": _commitment_dict(existing),
                "scheduled": verdict.scheduled,
                "scheduling_status": verdict.status.value,
                "next_trigger_at": _iso(verdict.next_trigger_at),
                "reasons": list(verdict.reasons),
                "reason_text": [reason_text(code) for code in verdict.reasons],
                "agenda_id": agenda.id,
                "note": _verification_note(existing),
                "idempotent_replay": True,
            }
        commitment = Commitment(
            commitment_id=commitment_id,
            scope=CommitmentScope(
                owner_user_id=owner_user_id, agent_id=agent_id, room_id=room_id
            ),
            due_at=due,
            execution_window=execution_window,
            cadence=cadence_value,
            cadence_weekday=cadence_weekday,
            required_tools=tools,
            required_artifacts=artifacts,
            data_window=(
                TimeWindow(start=data_window_start, end=data_window_end)
                if data_window_start is not None and data_window_end is not None
                else None
            ),
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
            title=title_text,
            created_by=created_by,
        )
        # 每交易日：周末 / 节假日不虚排一行；第一次实际触发顺延到下一个交易日。
        # 周度：首次触发落在锚点当周或之后的配置周几（非交易日顺延），不直接用锚点。
        first_trigger = _first_trigger_for(commitment)
        if cadence_value == Cadence.EVERY_TRADING_DAY and not is_trading_day(due.date()):
            candidate = next_occurrence_at(commitment, after=current)
            if candidate is None:
                raise InvalidArgument("找不到下一个交易日")
            first_trigger = candidate

        created = await self.agents.create_commitment(
            commitment_id=commitment_id,
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            room_id=room_id,
            title=title_text,
            cadence=cadence_value,
            cadence_weekday=cadence_weekday,
            due_at=due,
            execution_window_seconds=int(execution_window.total_seconds()),
            required_tools=tools,
            required_artifacts=artifacts,
            data_window_start=data_window_start,
            data_window_end=data_window_end,
            source_message_id=source_message_id,
            reply_message_id=reply_message_id,
            created_by=created_by,
        )
        item = await self.agents.ensure_commitment_agenda(
            agent_id=agent_id,
            commitment_id=commitment_id,
            kind=AgendaKind.PLAN,
            question=title_text,
            due_at=first_trigger,
            priority=2,
            created_by=f"commitment:{commitment_id}",
        )
        if commit:
            await self.agents.commit()
        verdict = assess_scheduling(
            created,
            PersistenceReceipt(
                kind=ReceiptKind.AGENDA_ITEM,
                agenda_id=item.id,
                stored_due_at=item.due_at,
                cadence=created.cadence,
                next_trigger_at=item.due_at,
            ),
            now=current,
            authorized_read_only_tools=allowed,
        )
        return {
            "commitment": _commitment_dict(created),
            "scheduled": verdict.scheduled,
            "scheduling_status": verdict.status.value,
            "next_trigger_at": _iso(verdict.next_trigger_at),
            "reasons": list(verdict.reasons),
            "reason_text": [reason_text(code) for code in verdict.reasons],
            "agenda_id": item.id,
            "note": _verification_note(created),
        }

    async def _check_message(
        self,
        *,
        agent_id: UUID,
        message_id: int | None,
        field: str,
        expected_role: ChatRole | None,
    ) -> None:
        if message_id is None:
            return
        message = await self.agents.get_chat_message(message_id=message_id)
        if message is None or message.agent_id != agent_id:
            # 别人的消息与不存在同一个口径，不泄露 id 是否存在。
            raise NotFound(f"{field} 不存在", code="commitment.source_message_not_found")
        if message.recalled_at is not None:
            raise Conflict(
                "来源消息已撤回，不能作为可追溯引用",
                code="commitment.source_message_recalled",
            )
        if expected_role is not None and message.role != expected_role:
            raise InvalidArgument(
                f"{field} 必须是 {expected_role.value} 消息",
                code="commitment.invalid_source_role",
            )


async def _evaluate_commitment_occurrences(
    *,
    evidence: CommitmentEvidencePort,
    commitment: Commitment,
    now: datetime,
    allowed: frozenset[str],
    self_built_tools: Collection[str],
    listener_offline: bool,
) -> tuple[
    list[AgendaItem],
    list[tuple[AgendaItem, CommitmentOccurrence, FulfillmentVerdict]],
]:
    """取一条承诺的落库证据并逐行判定（List 与后台核验共用同一口径）。"""
    agenda = await evidence.list_commitment_agenda(commitment.commitment_id)
    triggers = [
        row.trigger_event_id for row in agenda if row.trigger_event_id is not None
    ]
    runs = await evidence.runs_for_triggers(
        agent_id=commitment.scope.agent_id,
        trigger_event_ids=triggers,
        scope=commitment.scope,
        room_id=commitment.scope.room_id,
    )
    run_ids = [run.run_id for run in runs]
    tools, complete = await evidence.tool_evidence_for_runs(
        agent_id=commitment.scope.agent_id,
        run_ids=run_ids,
        self_built_tools=self_built_tools,
    )
    for index, run in enumerate(runs):
        runs[index] = replace(
            run, tool_trace_complete=complete.get(run.run_id, True)
        )
    artifacts, artifact_trace = await evidence.artifacts_for_runs(
        agent_id=commitment.scope.agent_id, run_ids=run_ids
    )
    delivered = await evidence.wake_delivered_at(event_ids=triggers)
    declarations = await evidence.declarations_for(
        commitment=commitment,
        agenda_ids=[row.id for row in agenda],
        runs=runs,
    )
    evaluated: list[tuple[AgendaItem, CommitmentOccurrence, FulfillmentVerdict]] = []
    for row in agenda:
        occurrence = CommitmentOccurrence(
            commitment_id=commitment.commitment_id,
            occurrence_at=row.due_at,
            deadline=row.due_at + commitment.execution_window,
            trigger_event_id=row.trigger_event_id,
            delivered_at=(
                delivered.get(row.trigger_event_id)
                if row.trigger_event_id is not None
                else None
            ),
        )
        verdict = evaluate_fulfillment(
            commitment,
            occurrence,
            now=now,
            runs=runs,
            tools=tools,
            artifacts=artifacts,
            declarations=declarations,
            coverage=EvidenceCoverage(
                wake_trace=True,
                tool_trace=True,
                artifact_trace=artifact_trace,
                listener_offline=listener_offline,
            ),
            authorized_read_only_tools=allowed,
        )
        evaluated.append((row, occurrence, verdict))
    return agenda, evaluated


@dataclass(slots=True)
class ListCommitments:
    agents: AgentRepositoryPort
    evidence: CommitmentEvidencePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID | None,
        limit: int = 20,
        now: datetime | None = None,
    ) -> dict:
        current = to_cn(now or now_utc())
        rows = await self.agents.list_commitments(agent_id=agent_id, limit=limit)
        if owner_user_id is not None:
            rows = [row for row in rows if row.scope.owner_user_id == owner_user_id]
        grants = await self.agents.list_readonly_tool_names(agent_id)
        allowed = authorized_read_only_tools(grants)
        last_seen = await self.evidence.listener_last_seen(agent_id)
        listener_offline = last_seen is None or current - last_seen > _LISTENER_ONLINE_TTL
        views = []
        for commitment in rows:
            views.append(
                await self._view(
                    commitment,
                    now=current,
                    allowed=allowed,
                    self_built_tools=set(grants),
                    listener_offline=listener_offline,
                )
            )
        return {"items": views, "count": len(views)}

    async def _view(
        self,
        commitment: Commitment,
        *,
        now: datetime,
        allowed: frozenset[str],
        self_built_tools: Collection[str],
        listener_offline: bool,
    ) -> dict:
        agenda, evaluated = await _evaluate_commitment_occurrences(
            evidence=self.evidence,
            commitment=commitment,
            now=now,
            allowed=allowed,
            self_built_tools=self_built_tools,
            listener_offline=listener_offline,
        )
        future = [
            row
            for row in agenda
            if to_cn(row.due_at) > now
            and row.status in (AgendaStatus.PENDING, AgendaStatus.DUE)
            and commitment.canceled_at is None
            and commitment.superseded_by is None
        ]
        next_item = min(future, key=lambda row: row.due_at) if future else None
        scheduling = assess_scheduling(
            commitment,
            (
                PersistenceReceipt(
                    kind=ReceiptKind.AGENDA_ITEM,
                    agenda_id=next_item.id,
                    stored_due_at=next_item.due_at,
                    cadence=commitment.cadence,
                    next_trigger_at=next_item.due_at,
                )
                if next_item is not None
                else None
            ),
            now=now,
            authorized_read_only_tools=allowed,
        )
        occurrences = [
            _occurrence_dict(row, occurrence, verdict)
            for row, occurrence, verdict in evaluated
        ]
        source = await self._message(commitment.scope.agent_id, commitment.source_message_id)
        reply = await self._message(commitment.scope.agent_id, commitment.reply_message_id)
        return {
            "commitment": _commitment_dict(commitment),
            "scheduled": scheduling.scheduled,
            "scheduling_status": scheduling.status.value,
            "scheduling_reasons": list(scheduling.reasons),
            "scheduling_reason_text": [
                reason_text(code) for code in scheduling.reasons
            ],
            "next_trigger_at": _iso(scheduling.next_trigger_at),
            "occurrences": occurrences,
            "source_message": source,
            "reply_message": reply,
        }

    async def _message(self, agent_id: UUID, message_id: int | None) -> dict | None:
        if message_id is None:
            return None
        message = await self.agents.get_chat_message(message_id=message_id)
        if message is None or message.agent_id != agent_id:
            return None
        return {
            "id": message.id,
            "role": message.role.value,
            "content": message.content,
            "created_at": _iso(message.created_at),
            "recalled": message.recalled_at is not None,
        }


@dataclass(slots=True)
class CancelCommitment:
    agents: AgentRepositoryPort
    evidence: CommitmentEvidencePort

    async def execute(
        self,
        *,
        commitment_id: str,
        agent_id: UUID,
        owner_user_id: UUID | None,
        now: datetime | None = None,
    ) -> dict:
        current = to_cn(now or now_utc())
        commitment = await self.agents.get_commitment(commitment_id)
        if commitment is None or not _scope_matches(
            commitment, owner_user_id=owner_user_id, agent_id=agent_id
        ):
            raise NotFound("承诺不存在", code="commitment.not_found")
        if commitment.superseded_by:
            raise Conflict("承诺已被替代，不能再取消", code="commitment.already_superseded")
        await self.agents.cancel_commitment(commitment_id, canceled_at=current)
        items = await self.evidence.list_commitment_agenda(commitment_id)
        await self._drop_pending(items)
        await self._discard_queued(items)
        await self.agents.commit()
        updated = await self.agents.get_commitment(commitment_id)
        return {
            "commitment": _commitment_dict(updated or commitment),
            "canceled_at": _iso(current),
        }

    async def _drop_pending(self, items: list[AgendaItem]) -> None:
        # pending = 还没派发的行（包括已过期但尚未扫到的）；全部撤掉，防止取消后被补派。
        # 已派发的行是 DUE/DONE，保留作证据。
        for item in items:
            if item.status == AgendaStatus.PENDING:
                await self.agents.delete_agenda(item.id)

    async def _discard_queued(self, items: list[AgendaItem]) -> None:
        # 取消/替代可能发生在「事件已投、唤醒还没被认领」之间：只收议程不改队列的话，
        # listener 仍会拿旧授权跑一轮。这里把尚未认领的唤醒置 skipped（已 claimed 的不动）。
        event_ids = [item.trigger_event_id for item in items if item.trigger_event_id]
        if event_ids:
            await self.evidence.discard_queued_wakes(event_ids=event_ids)


@dataclass(slots=True)
class RescheduleCommitment:
    """修改 = 新建一条并替代旧的；旧行的未来 pending 议程撤掉，历史证据保留。"""

    agents: AgentRepositoryPort
    evidence: CommitmentEvidencePort
    create: CreateCommitment

    async def execute(
        self,
        *,
        commitment_id: str,
        agent_id: UUID,
        owner_user_id: UUID | None,
        room_id: int | None,
        title: str,
        due_at: datetime,
        cadence: Cadence | str = Cadence.ONCE,
        cadence_weekday: int | None = None,
        execution_window: timedelta = timedelta(hours=1),
        required_tools: list[str] | None = None,
        required_artifacts: list[str] | None = None,
        data_window_start: datetime | None = None,
        data_window_end: datetime | None = None,
        reply_message_id: int | None = None,
        created_by: str = "agent",
        now: datetime | None = None,
    ) -> dict:
        current = to_cn(now or now_utc())
        old = await self.agents.get_commitment(commitment_id)
        if old is None or not _scope_matches(old, owner_user_id=owner_user_id, agent_id=agent_id):
            raise NotFound("承诺不存在", code="commitment.not_found")
        if old.canceled_at is not None:
            raise Conflict("承诺已取消，不能修改", code="commitment.canceled")
        if old.superseded_by:
            raise Conflict("承诺已被替代，不能重复修改", code="commitment.already_superseded")
        created = await self.create.execute(
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            room_id=room_id,
            title=title,
            due_at=due_at,
            cadence=cadence,
            cadence_weekday=cadence_weekday,
            execution_window=execution_window,
            required_tools=required_tools,
            required_artifacts=required_artifacts,
            data_window_start=data_window_start,
            data_window_end=data_window_end,
            source_message_id=old.source_message_id,
            reply_message_id=(
                reply_message_id if reply_message_id is not None else old.reply_message_id
            ),
            created_by=created_by,
            now=current,
            commit=False,
        )
        new_id = str(created["commitment"]["commitment_id"])
        target = created["commitment"]
        if target["canceled_at"] or target["superseded_by"]:
            # 改期到「内容完全相同」时命中的可能是早已取消/替代的同 id 记录；
            # 把旧承诺 supersede 到一个终态记录上会让两条都消失，直接拒绝。
            raise Conflict(
                "改期目标已被取消或替代，不能复用",
                code="commitment.reschedule_target_terminal",
            )
        if new_id == commitment_id:
            # 改期参数与原承诺完全相同：幂等键相同 → 新 id 就是旧 id。再无脑 supersede
            # 会把承诺标成「被自己替代」并删掉它的 pending 议程，承诺凭空消失。
            # 这种情况什么都不用动，按幂等重放返回（旧行与议程保持原样）。
            await self.agents.commit()
            created["superseded"] = None
            created["unchanged"] = True
            return created
        items = await self.evidence.list_commitment_agenda(commitment_id)
        await self.agents.supersede_commitment(
            commitment_id, superseded_by=new_id, superseded_at=current
        )
        for item in items:
            if item.status == AgendaStatus.PENDING:
                await self.agents.delete_agenda(item.id)
        # 旧承诺可能已经投出事件但还没被认领：别让 listener 拿旧授权再跑一轮。
        event_ids = [item.trigger_event_id for item in items if item.trigger_event_id]
        if event_ids:
            await self.evidence.discard_queued_wakes(event_ids=event_ids)
        await self.agents.commit()
        created["superseded"] = commitment_id
        return created


@dataclass(slots=True)
class LinkCommitmentReply:
    agents: AgentRepositoryPort

    async def execute(
        self,
        *,
        commitment_id: str,
        agent_id: UUID,
        owner_user_id: UUID | None,
        reply_message_id: int,
    ) -> dict:
        commitment = await self.agents.get_commitment(commitment_id)
        if commitment is None or not _scope_matches(
            commitment, owner_user_id=owner_user_id, agent_id=agent_id
        ):
            raise NotFound("承诺不存在", code="commitment.not_found")
        message = await self.agents.get_chat_message(message_id=reply_message_id)
        if message is None or message.agent_id != agent_id or message.role != ChatRole.AGENT:
            raise InvalidArgument(
                "reply_message_id 必须是本 agent 的答复消息",
                code="commitment.invalid_reply_message",
            )
        await self.agents.link_commitment_reply(commitment_id, reply_message_id=reply_message_id)
        await self.agents.commit()
        return {"commitment_id": commitment_id, "reply_message_id": reply_message_id}


@dataclass(slots=True)
class GrantReadOnlyTool:
    agents: AgentRepositoryPort

    async def execute(
        self,
        *,
        agent_id: UUID,
        owner_user_id: UUID,
        name: str,
        label: str = "",
    ) -> dict:
        tool_name = (name or "").strip()
        if not _TOOL_NAME_RE.fullmatch(tool_name):
            raise InvalidArgument(
                "只读工具名只允许字母/数字/下划线/点/短横线",
                code="commitment.invalid_tool_name",
            )
        await self.agents.grant_readonly_tool(
            agent_id=agent_id,
            owner_user_id=owner_user_id,
            name=tool_name,
            label=(label or "").strip()[:120],
        )
        await self.agents.commit()
        return {"agent_id": str(agent_id), "name": tool_name, "label": (label or "").strip()}


@dataclass(slots=True)
class RevokeReadOnlyTool:
    agents: AgentRepositoryPort
    evidence: CommitmentEvidencePort

    async def execute(
        self,
        *,
        agent_id: UUID,
        name: str,
        now: datetime | None = None,
    ) -> dict:
        await self.agents.revoke_readonly_tool(agent_id, name, revoked_at=to_cn(now or now_utc()))
        # 撤权前已经派发、但还没被认领的承诺唤醒也要撤掉：否则 listener 仍会按旧授权
        # 唤起一轮（dispatcher 只能拦住此后到点的，拦不住已入队的）。
        event_ids: list[int] = []
        for commitment in await self.agents.list_commitments(agent_id=agent_id, limit=200):
            if commitment.canceled_at or commitment.superseded_by:
                continue
            if name not in commitment.required_tools:
                continue
            for item in await self.evidence.list_commitment_agenda(commitment.commitment_id):
                if item.status == AgendaStatus.DUE and item.trigger_event_id:
                    event_ids.append(item.trigger_event_id)
        discarded = 0
        if event_ids:
            discarded = await self.evidence.discard_queued_wakes(event_ids=event_ids)
        await self.agents.commit()
        return {
            "agent_id": str(agent_id),
            "name": name,
            "revoked": True,
            "discarded_wakes": discarded,
        }


@dataclass(slots=True)
class ListReadOnlyTools:
    agents: AgentRepositoryPort

    async def execute(self, *, agent_id: UUID) -> dict:
        granted = await self.agents.list_readonly_tool_names(agent_id)
        return {
            "items": [
                {"name": name, "builtin": False, "granted": True}
                for name in granted
            ],
            "builtin": sorted(authorized_read_only_tools() - set(granted)),
        }


def _verification_note(commitment: Commitment) -> str | None:
    """这条承诺能不能被证据核验的说明（可读提示，不是拦截/报错）。"""
    if not commitment.required_tools and not commitment.required_artifacts:
        return (
            "未指定 required_tools/required_artifacts：这次承诺只能靠议程自述收尾"
            "（agenda_done / wake_done），没有可核验的执行证据，状态最多是「自称完成」；"
            "有执行要求时请补 required_tools（先用 commitment_tools 查已授权工具）或 "
            "required_artifacts。"
        )
    if commitment.data_window is not None:
        return (
            "已声明 data_window：核验按所绑只读工具返回的 data_as_of 判断；"
            "若工具不返回 data_as_of，或时点不在窗口内，该次会显示无法核实"
            "（data_as_of_missing / data_not_in_window）——请确认工具链支持带时点的返回。"
        )
    return None


def _commitment_dict(commitment: Commitment) -> dict:
    return {
        "commitment_id": commitment.commitment_id,
        "title": commitment.title,
        "cadence": commitment.cadence.value,
        "cadence_weekday": commitment.cadence_weekday,
        "due_at": _iso(commitment.due_at),
        "execution_window_seconds": int(commitment.execution_window.total_seconds()),
        "required_tools": list(commitment.required_tools),
        "required_artifacts": list(commitment.required_artifacts),
        "data_window": (
            {
                "start": _iso(commitment.data_window.start),
                "end": _iso(commitment.data_window.end),
            }
            if commitment.data_window is not None
            else None
        ),
        "source_message_id": commitment.source_message_id,
        "reply_message_id": commitment.reply_message_id,
        "verification_note": _verification_note(commitment),
        "created_by": commitment.created_by,
        "created_at": _iso(commitment.created_at),
        "canceled_at": _iso(commitment.canceled_at),
        "superseded_by": commitment.superseded_by,
        "superseded_at": _iso(commitment.superseded_at),
    }


def _occurrence_dict(
    item: AgendaItem,
    occurrence: CommitmentOccurrence,
    verdict: FulfillmentVerdict,
) -> dict:
    return {
        "agenda_id": item.id,
        "occurrence_at": _iso(occurrence.occurrence_at),
        "deadline": _iso(occurrence.deadline),
        "trigger_event_id": occurrence.trigger_event_id,
        "delivered_at": _iso(occurrence.delivered_at),
        "agenda_status": item.status.value,
        "status": verdict.status.value,
        "status_text": status_text(verdict.status.value),
        "verified": verdict.verified,
        "actionable": verdict.actionable,
        "replay_allowed": verdict.replay_allowed,
        "reasons": list(verdict.reasons),
        "reason_text": [reason_text(code) for code in verdict.reasons],
        "run_ids": list(verdict.run_ids),
        "tool_call_ids": list(verdict.tool_call_ids),
        "artifact_ids": list(verdict.artifact_ids),
        "claims": list(verdict.claims),
        "next_occurrence_at": _iso(verdict.next_occurrence_at),
    }


#: 过了执行窗仍未核验通过、需要主动告诉 owner 的状态（自述/已核验完成不算）。
VERIFY_ATTENTION_STATUSES = frozenset(
    {
        FulfillmentStatus.MISSED,
        FulfillmentStatus.FAILED,
        FulfillmentStatus.UNPROVEN,
        FulfillmentStatus.PARTIAL,
    }
)
#: 后台核验默认回看窗：截止后 7 天内仍回扫；更早的历史不一次性全翻出来。
DEFAULT_VERIFY_LOOKBACK = timedelta(days=7)
DEFAULT_VERIFY_LIMIT = 200


@dataclass(slots=True)
class VerifyCommitments:
    """承诺后台核验：扫过执行窗的绑定议程，把 missed/failed/unproven 推给 owner。

    复用 `ListCommitments` 同一证据组装与纯判定（不新造规则，不只在用户打开列表时才算）；
    发布走事件中枢 `agent.commitment_unfulfilled` + 站内信钩子：`wake_agents=False`，
    不唤醒 agent、不消耗唤醒预算、不因静默时段丢失、不递归。去重键 = 承诺 + occurrence +
    状态，重启/周期扫描命中同一键不重复通知；状态变化时才再通知一次。
    不覆盖历史、不伪造成功：only-declared 自述不算核验成功，后续证据补齐后
    `commitment_list` 按最新证据如实显示（本作业从不改写核验结果）。
    """

    agents: AgentRepositoryPort
    evidence: CommitmentEvidencePort
    events: EventStorePort
    lookback: timedelta = DEFAULT_VERIFY_LOOKBACK
    limit: int = DEFAULT_VERIFY_LIMIT
    audit: Callable[[AuditRecord], Awaitable[None]] | None = None

    async def execute(self, *, now: datetime | None = None) -> dict:
        from app.shared.events.application.publish import PublishEvent

        moment = now or now_utc()
        current = to_cn(moment)
        candidates = await self.agents.unfulfilled_commitment_agenda(
            now=moment,
            lookback_start=moment - self.lookback,
            limit=self.limit,
        )
        if not candidates:
            return {"scanned": 0, "notified": 0, "skipped": 0}
        by_commitment: dict[str, set[int]] = {}
        for row in candidates:
            if row.commitment_id:
                by_commitment.setdefault(row.commitment_id, set()).add(row.id)
        publisher = PublishEvent(self.events)
        grants_cache: dict[UUID, tuple[frozenset[str], set[str]]] = {}
        listener_cache: dict[UUID, bool] = {}
        notified = 0
        skipped = 0
        changed = False
        for commitment_id, agenda_ids in by_commitment.items():
            commitment = await self.agents.get_commitment(commitment_id)
            if (
                commitment is None
                or commitment.canceled_at is not None
                or commitment.superseded_by
            ):
                skipped += len(agenda_ids)
                continue
            agent_id = commitment.scope.agent_id
            if agent_id not in grants_cache:
                grants = await self.agents.list_readonly_tool_names(agent_id)
                grants_cache[agent_id] = (
                    authorized_read_only_tools(grants),
                    set(grants),
                )
            allowed, self_built_tools = grants_cache[agent_id]
            if agent_id not in listener_cache:
                last_seen = await self.evidence.listener_last_seen(agent_id)
                listener_cache[agent_id] = (
                    last_seen is None or current - last_seen > _LISTENER_ONLINE_TTL
                )
            _agenda, evaluated = await _evaluate_commitment_occurrences(
                evidence=self.evidence,
                commitment=commitment,
                now=current,
                allowed=allowed,
                self_built_tools=self_built_tools,
                listener_offline=listener_cache[agent_id],
            )
            for row, occurrence, verdict in evaluated:
                if row.id not in agenda_ids:
                    continue
                if to_cn(occurrence.deadline) >= current:
                    continue
                if verdict.status not in VERIFY_ATTENTION_STATUSES:
                    # 已核验完成 / 自称完成 / 取消 / 过渡态：不推 owner 通知。
                    skipped += 1
                    continue
                occurred_iso = to_beijing_iso(occurrence.occurrence_at)
                deadline_iso = to_beijing_iso(occurrence.deadline)
                payload = {
                    "agent_id": str(agent_id),
                    "commitment_id": commitment.commitment_id,
                    "agenda_id": row.id,
                    "title": commitment.title,
                    "cadence": commitment.cadence.value,
                    "occurrence_at": occurred_iso,
                    "deadline": deadline_iso,
                    "status": verdict.status.value,
                    "status_text": status_text(verdict.status.value),
                    "verified": verdict.verified,
                    "reasons": list(verdict.reasons),
                    "reason_text": [reason_text(code) for code in verdict.reasons],
                    "run_ids": list(verdict.run_ids),
                    "tool_call_ids": list(verdict.tool_call_ids),
                    "artifact_ids": list(verdict.artifact_ids),
                    "claims": list(verdict.claims),
                }
                event = NewEvent(
                    type=COMMITMENT_UNFULFILLED_TYPE,
                    subject_type="agent_commitment",
                    subject_id=commitment.commitment_id,
                    payload=payload,
                    dedupe_key=(
                        f"commitment_verify:{commitment.commitment_id}:"
                        f"{occurred_iso}:{verdict.status.value}"
                    ),
                    origin="scheduler",
                    severity=severity_of(COMMITMENT_UNFULFILLED_TYPE),
                    as_of=moment,
                )
                receipt = await publisher.execute(
                    event, now=moment, commit=False, wake_agents=False
                )
                if not receipt.created:
                    skipped += 1
                    continue
                changed = True
                notified += 1
                if self.audit is not None:
                    await self.audit(
                        AuditRecord(
                            actor_type="system",
                            actor_id="commitment-verify",
                            action="commitment.verify",
                            subject_type="agent_commitment",
                            subject_id=commitment.commitment_id,
                            result="success",
                            detail={
                                "agenda_id": row.id,
                                "occurrence_at": occurred_iso,
                                "deadline": deadline_iso,
                                "status": verdict.status.value,
                                "reasons": list(verdict.reasons),
                                "notified": True,
                                "event_id": receipt.event.id,
                            },
                        )
                    )
        if changed:
            await self.agents.commit()
        return {
            "scanned": len(candidates),
            "notified": notified,
            "skipped": skipped,
        }


__all__ = [
    "CancelCommitment",
    "CreateCommitment",
    "GrantReadOnlyTool",
    "LinkCommitmentReply",
    "ListCommitments",
    "ListReadOnlyTools",
    "RescheduleCommitment",
    "RevokeReadOnlyTool",
    "VerifyCommitments",
]
