"""纪律与习惯用例：复盘建议 / 核心提醒 / 检查习惯 / 有效约束（引用规则）。

不新增表：记录复用 `agent_memory_file` 的 `memory/disciplines/<id>.md`；
场景读取直接过滤有效项（不依赖向量、历史相似度或跨会话恢复）；
机械检查复用 analysis 域公开评估器 `EvaluateLimitUpHistory`，与筛选/买入规则
同口径；有效约束不在这里执行，只引用 `trade_rule`，执行归交易域闸门。
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from app.agent.domain.discipline import (
    CHECK_LIMIT_UP_SEAL_WITHIN,
    KIND_ACTIVE_CONSTRAINT,
    KIND_CHECK_HABIT,
    KIND_CORE_REMINDER,
    KIND_LABELS,
    KIND_REVIEW_SUGGESTION,
    MAX_DISCIPLINES,
    STATUS_ACTIVE,
    STATUS_WITHDRAWN,
    DisciplineItem,
    build_discipline,
    discipline_path,
    effective_disciplines,
    is_expired,
    load_discipline_items,
    normalize_check_params,
    normalize_evidence,
    render_discipline_file,
    split_by_kind,
)
from app.agent.domain.memory_files import MemoryFile
from app.agent.domain.ports import AgentRepositoryPort
from app.analysis.application.limit_up_history_query import (
    EvaluateLimitUpHistory,
    LimitUpHistoryPort,
    LimitUpHistoryRequest,
)
from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, to_beijing_iso, to_cn
from app.shared.kernel.trace import ensure_trace_id

REVIEW_SOURCE = "review"
OWNER_SOURCE = "owner"


def _now_iso(now: datetime) -> str:
    return to_beijing_iso(to_cn(now)) or ""


def _files_as_pairs(files: Sequence[MemoryFile]) -> list[dict[str, str]]:
    return [{"path": f.path, "content": f.content} for f in files]


@dataclass(slots=True)
class ListDisciplines:
    repo: AgentRepositoryPort

    async def execute(self, agent_id: UUID, *, today: date | None = None) -> dict[str, Any]:
        files = await self.repo.list_memory_files(agent_id)
        items = load_discipline_items(_files_as_pairs(files))
        day = today or now_cn().date()
        active = [
            it
            for it in items
            if it.status == STATUS_ACTIVE and not is_expired(it, day)
        ]
        superseded = {sid for it in active for sid in it.supersedes}
        out = []
        for item in items:
            payload = item.to_payload()
            payload["effective"] = (
                item.status == STATUS_ACTIVE
                and not is_expired(item, day)
                and item.id not in superseded
            )
            payload["expired"] = is_expired(item, day)
            out.append(payload)
        grouped = split_by_kind(items)
        return {
            "items": out,
            "count": len(out),
            "active_count": len(active),
            "by_kind": {kind: len(v) for kind, v in grouped.items()},
            "kind_labels": KIND_LABELS,
        }


async def _write_item(
    repo: AgentRepositoryPort,
    *,
    agent_id: UUID,
    item: DisciplineItem,
    base_version: int,
) -> MemoryFile:
    path = discipline_path(item.id)
    content = render_discipline_file(item)
    from app.agent.application.memory_files import WriteMemoryFile

    await WriteMemoryFile(repo).execute(
        agent_id=agent_id,
        path=path,
        content=content,
        base_version=base_version,
        allow_reserved=True,
    )
    current = await repo.get_memory_file(agent_id, path)
    assert current is not None
    return current


@dataclass(slots=True)
class ProposeDiscipline:
    """复盘/agent 只能提出待验证提醒或检查习惯；不能写有效约束或规则引用。"""

    repo: AgentRepositoryPort
    now: Callable[[], datetime] = now_cn

    async def execute(
        self, agent_id: UUID, payload: Mapping[str, Any], *, source: str = REVIEW_SOURCE
    ) -> dict[str, Any]:
        if source not in {REVIEW_SOURCE, "agent"}:
            raise InvalidArgument("只能以复盘或 agent 身份提出建议", code="discipline.invalid")
        kind = str(payload.get("kind") or KIND_REVIEW_SUGGESTION)
        if kind not in (KIND_REVIEW_SUGGESTION, KIND_CHECK_HABIT):
            raise InvalidArgument(
                "复盘只能形成待验证提醒或检查习惯；核心提醒/有效约束需授权用户确认",
                code="discipline.review_cannot_constrain",
            )
        item_id = str(payload.get("id") or "").strip()
        existing_files = await self.repo.list_memory_files(agent_id)
        items = {it.id: it for it in load_discipline_items(_files_as_pairs(existing_files))}
        if len(items) >= MAX_DISCIPLINES and item_id not in items:
            raise InvalidArgument(
                f"纪律/习惯记录已达上限 {MAX_DISCIPLINES}", code="discipline.too_many"
            )
        existing = items.get(item_id)
        if existing is not None:
            if existing.status == STATUS_WITHDRAWN:
                raise Forbidden(
                    "该记录已被撤销，不能由复盘重新激活；需授权用户确认",
                    code="discipline.withdrawn_locked",
                )
            if existing.source not in {REVIEW_SOURCE, "agent"} or existing.confirmed_by:
                raise Forbidden(
                    "该记录由授权用户维护，agent 不能覆盖或复活",
                    code="discipline.owner_only",
                )
        now = to_cn(self.now())
        item = build_discipline(
            item_id=item_id,
            kind=kind,
            title=str(payload.get("title") or ""),
            source=source,
            source_ref=str(payload.get("source_ref") or ""),
            scenes=list(payload.get("scenes") or []),
            reason=str(payload.get("reason") or ""),
            counterexample=str(payload.get("counterexample") or ""),
            evidence=list(payload.get("evidence") or []),
            check=payload.get("check"),
            check_params=payload.get("check_params") or {},
            supersedes=list(payload.get("supersedes") or []),
            expires_on=_parse_day(payload.get("expires_on")),
            version=(existing.version + 1) if existing else 1,
            updated_at=_now_iso(now),
        )
        row = await self.repo.get_memory_file(agent_id, discipline_path(item.id))
        saved = await _write_item(
            repo=self.repo,
            agent_id=agent_id,
            item=item,
            base_version=row.version if row else 0,
        )
        result = item.to_payload()
        result["file_version"] = saved.version
        result["path"] = saved.path
        result["note"] = "已记录为待验证项；不会自动升级为交易禁令，需授权用户确认"
        return result


@dataclass(slots=True)
class CreateDiscipline:
    """授权用户直接新建核心提醒/检查习惯/有效约束（source=owner，立即生效）。"""

    repo: AgentRepositoryPort
    now: Callable[[], datetime] = now_cn

    async def execute(
        self,
        agent_id: UUID,
        payload: Mapping[str, Any],
        *,
        actor: str,
        rule_id_check: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        files = await self.repo.list_memory_files(agent_id)
        items = {it.id: it for it in load_discipline_items(_files_as_pairs(files))}
        item_id = str(payload.get("id") or "").strip() or f"d-{uuid4().hex[:12]}"
        if item_id in items:
            raise Forbidden("该 id 已存在，请改用修改或撤销", code="discipline.exists")
        if len(items) >= MAX_DISCIPLINES:
            raise InvalidArgument(
                f"纪律/习惯记录已达上限 {MAX_DISCIPLINES}", code="discipline.too_many"
            )
        kind = str(payload.get("kind") or "")
        rule_id = payload.get("rule_id")
        if kind == KIND_ACTIVE_CONSTRAINT:
            if not rule_id:
                raise InvalidArgument(
                    "有效约束必须引用服务端规则 rule_id", code="discipline.invalid"
                )
            if rule_id_check is not None:
                rule_id_check(str(rule_id))
        now = to_cn(self.now())
        item = build_discipline(
            item_id=item_id,
            kind=kind,
            title=str(payload.get("title") or ""),
            source=OWNER_SOURCE,
            source_ref=str(payload.get("source_ref") or ""),
            scenes=list(payload.get("scenes") or []),
            reason=str(payload.get("reason") or ""),
            counterexample=str(payload.get("counterexample") or ""),
            evidence=list(payload.get("evidence") or []),
            check=payload.get("check"),
            check_params=payload.get("check_params") or {},
            rule_id=rule_id,
            supersedes=list(payload.get("supersedes") or []),
            expires_on=_parse_day(payload.get("expires_on")),
            confirmed_by=actor,
            version=1,
            updated_at=_now_iso(now),
        )
        saved = await _write_item(repo=self.repo, agent_id=agent_id, item=item, base_version=0)
        result = item.to_payload()
        result["file_version"] = saved.version
        result["path"] = saved.path
        return result


@dataclass(slots=True)
class UpdateDiscipline:
    """授权用户确认/修改/撤销；每次写更高版本，撤销留 tombstone。"""

    repo: AgentRepositoryPort
    now: Callable[[], datetime] = now_cn

    async def execute(
        self,
        agent_id: UUID,
        item_id: str,
        patch: Mapping[str, Any],
        *,
        actor: str,
        rule_id_check: Callable[[str], None] | None = None,
    ) -> dict[str, Any]:
        existing_files = await self.repo.list_memory_files(agent_id)
        items = {it.id: it for it in load_discipline_items(_files_as_pairs(existing_files))}
        existing = items.get(item_id)
        row = await self.repo.get_memory_file(agent_id, discipline_path(item_id))
        if existing is None or row is None:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        now = to_cn(self.now())
        changes: dict[str, Any] = {}
        if "kind" in patch and patch["kind"] is not None:
            changes["kind"] = str(patch["kind"])
        if "title" in patch and patch["title"] is not None:
            changes["title"] = str(patch["title"])
        if "scenes" in patch and patch["scenes"] is not None:
            changes["scenes"] = tuple(patch["scenes"])
        if "reason" in patch and patch["reason"] is not None:
            changes["reason"] = str(patch["reason"])
        if "counterexample" in patch and patch["counterexample"] is not None:
            changes["counterexample"] = str(patch["counterexample"])
        if "evidence" in patch and patch["evidence"] is not None:
            changes["evidence"] = normalize_evidence(patch["evidence"])
        if "check" in patch:
            changes["check"] = patch["check"] or None
        if "check_params" in patch and patch["check_params"] is not None:
            changes["check_params"] = dict(patch["check_params"])
        if "rule_id" in patch:
            changes["rule_id"] = patch["rule_id"] or None
        if "supersedes" in patch and patch["supersedes"] is not None:
            changes["supersedes"] = tuple(patch["supersedes"])
        if "expires_on" in patch:
            changes["expires_on"] = _parse_day(patch["expires_on"])
        status = str(patch.get("status") or existing.status)
        if status not in (STATUS_ACTIVE, STATUS_WITHDRAWN):
            raise InvalidArgument("status 只能是 active 或 withdrawn", code="discipline.invalid")
        kind = changes.get("kind", existing.kind)
        rule_id = changes.get("rule_id", existing.rule_id)
        check = changes.get("check", existing.check)
        check_params = changes.get("check_params", existing.check_params)
        if kind == KIND_ACTIVE_CONSTRAINT:
            if not rule_id:
                raise InvalidArgument(
                    "有效约束必须引用服务端规则 rule_id", code="discipline.invalid"
                )
            if rule_id_check is not None:
                rule_id_check(str(rule_id))
        elif rule_id:
            changes["rule_id"] = None
        if kind not in (KIND_CHECK_HABIT, KIND_REVIEW_SUGGESTION):
            changes["check"] = None
            changes["check_params"] = {}
        elif check:
            changes["check_params"] = normalize_check_params(check, check_params)
        elif check_params:
            changes["check_params"] = {}
        updated = replace(
            existing,
            **changes,
            status=status,
            version=existing.version + 1,
            confirmed_by=actor if status == STATUS_ACTIVE else existing.confirmed_by,
            updated_at=_now_iso(now),
        )
        # build_discipline 负责跨字段校验（类型/场景/检查参数/规则引用）
        validated = build_discipline(
            item_id=updated.id,
            kind=updated.kind,
            title=updated.title,
            source=updated.source,
            source_ref=updated.source_ref,
            scenes=list(updated.scenes),
            reason=updated.reason,
            counterexample=updated.counterexample,
            evidence=list(updated.evidence),
            check=updated.check,
            check_params=updated.check_params,
            rule_id=updated.rule_id,
            supersedes=list(updated.supersedes),
            expires_on=updated.expires_on,
            confirmed_by=updated.confirmed_by,
            version=updated.version,
            updated_at=updated.updated_at,
        )
        if status == STATUS_WITHDRAWN:
            validated = replace(validated, status=STATUS_WITHDRAWN)
        saved = await _write_item(
            repo=self.repo, agent_id=agent_id, item=validated, base_version=row.version
        )
        result = validated.to_payload()
        result["file_version"] = saved.version
        result["path"] = saved.path
        return result


@dataclass(slots=True)
class PrepareSceneMemory:
    """场景必取：直接读有效项，并在有标的时执行检查习惯（记录结果和原因）。"""

    repo: AgentRepositoryPort
    limit_up_history: LimitUpHistoryPort | None = None
    now: Callable[[], datetime] = now_cn

    async def execute(
        self,
        agent_id: UUID,
        *,
        scene: str,
        codes: Sequence[str] = (),
        as_of: date | None = None,
    ) -> dict[str, Any]:
        now = to_cn(self.now())
        today = as_of or now.date()
        files = await self.repo.list_memory_files(agent_id)
        items = load_discipline_items(_files_as_pairs(files))
        effective = effective_disciplines(items, scene=scene, today=today)
        normalized_codes = list(dict.fromkeys(c.strip().upper() for c in codes if c.strip()))
        checks: list[dict[str, Any]] = []
        habits = [it for it in effective if it.kind == KIND_CHECK_HABIT and it.check]
        for habit in habits:
            entry: dict[str, Any] = {
                "item_id": habit.id,
                "title": habit.title,
                "check": habit.check,
                "params": dict(habit.check_params),
                "results": [],
            }
            if habit.check != CHECK_LIMIT_UP_SEAL_WITHIN:
                entry["gap"] = "memory.unsupported_check"
            elif not normalized_codes:
                entry["gap"] = "codes.empty"
                entry["reason"] = "未提供标的，未执行检查"
            elif self.limit_up_history is None:
                entry["gap"] = "memory.check_unavailable"
                entry["reason"] = "涨停事实端口未配置，未能执行检查"
                entry["results"] = [
                    {"code": code, "status": "unknown", "gap": "memory.check_unavailable"}
                    for code in normalized_codes
                ]
            else:
                try:
                    result = await EvaluateLimitUpHistory(
                        self.limit_up_history, now=lambda: now
                    ).execute(
                        LimitUpHistoryRequest(
                            codes=tuple(normalized_codes),
                            as_of=today,
                            window_days=int(habit.check_params.get("days", 60)),
                            min_times=int(habit.check_params.get("min_times", 1)),
                        )
                    )
                    for item in (result.fact or {}).get("items") or []:
                        entry["results"].append(
                            {
                                "code": item.get("code"),
                                "status": item.get("status"),
                                "reason": item.get("reason"),
                                "as_of": item.get("as_of"),
                                "window": item.get("window"),
                                "hit_dates": item.get("hit_dates", []),
                                "unknown_days": item.get("unknown_days", []),
                                "suspended_days": item.get("suspended_days", []),
                                "gap": item.get("gap"),
                            }
                        )
                    if result.gap:
                        entry["gap"] = result.gap
                except Exception as exc:  # noqa: BLE001 - 检查失败降级为 unknown 不阻断场景读取
                    entry["gap"] = "memory.check_failed"
                    entry["reason"] = str(exc)[:200]
                    entry["results"] = [
                        {"code": code, "status": "unknown", "gap": "memory.check_failed"}
                        for code in normalized_codes
                    ]
            checks.append(entry)
        grouped = split_by_kind(effective)
        return {
            "scene": scene,
            "as_of": today.isoformat(),
            "evaluated_at": _now_iso(now),
            "items": [it.to_payload() for it in effective],
            "grouped": {
                "review_suggestions": [it.to_payload() for it in grouped[KIND_REVIEW_SUGGESTION]],
                "core_reminders": [it.to_payload() for it in grouped[KIND_CORE_REMINDER]],
                "check_habits": [it.to_payload() for it in grouped[KIND_CHECK_HABIT]],
                "active_constraints": [it.to_payload() for it in grouped[KIND_ACTIVE_CONSTRAINT]],
            },
            "checks": checks,
            "count": len(effective),
        }


def _parse_day(raw: Any) -> date | None:
    if not raw:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return date.fromisoformat(str(raw)[:10])
    except ValueError as exc:
        raise InvalidArgument(f"日期格式非法：{raw!r}", code="discipline.invalid") from exc


def trace_for(actor_id: str) -> str:
    return ensure_trace_id()


def diagnose_disciplines(
    fact: Mapping[str, Any],
    *,
    rules: Sequence[Any],
    audit_logs: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """附上引用规则状态与最近复核结果（来自 `memory.scene_prepare` / `memory.prepare_check` 审计）。

    只读聚合，供 owner / 管理端诊断；不额外建表，也不反写纪律记录。
    """
    normalized_rules = [
        r.to_payload() if hasattr(r, "to_payload") else dict(r) for r in rules
    ]
    rules_by_id = {str(r.get("id")): r for r in normalized_rules}
    recent_checks: dict[str, list[dict[str, Any]]] = {}
    for log in audit_logs:
        action = str(log.get("action") or "")
        detail = log.get("detail") or {}
        checked_at = log.get("created_at")
        automatic = bool(detail.get("automatic"))
        trigger = detail.get("trigger") or ("automatic" if automatic else "manual")
        if action == "memory.prepare_check":
            prep = detail.get("preparation") or {}
            code = detail.get("code")
            for check in prep.get("checks") or []:
                recent_checks.setdefault(check["item_id"], []).append(
                    {
                        "checked_at": checked_at,
                        "scene": detail.get("scene") or "buy",
                        "code": check.get("code") or code,
                        "status": check.get("status"),
                        "reason": check.get("reason"),
                        "gap": check.get("gap"),
                        "hit_dates": check.get("hit_dates") or [],
                        "automatic": automatic,
                        "trigger": trigger,
                    }
                )
        elif action == "memory.scene_prepare":
            for check in detail.get("checks") or []:
                results = check.get("results")
                if results:
                    for result in results:
                        recent_checks.setdefault(check["item_id"], []).append(
                            {
                                "checked_at": checked_at,
                                "scene": detail.get("scene"),
                                "code": result.get("code"),
                                "status": result.get("status"),
                                "reason": result.get("reason"),
                                "gap": result.get("gap") or check.get("gap"),
                                "hit_dates": result.get("hit_dates") or [],
                                "automatic": automatic,
                                "trigger": trigger,
                            }
                        )
                    continue
                statuses = check.get("statuses") or {}
                for code, status in statuses.items():
                    recent_checks.setdefault(check["item_id"], []).append(
                        {
                            "checked_at": checked_at,
                            "scene": detail.get("scene"),
                            "code": code,
                            "status": status,
                            "reason": None,
                            "gap": check.get("gap"),
                            "hit_dates": [],
                            "automatic": automatic,
                            "trigger": trigger,
                        }
                    )
    items: list[dict[str, Any]] = []
    for raw in fact.get("items") or []:
        item = dict(raw)
        rule_id = item.get("rule_id")
        rule = rules_by_id.get(str(rule_id)) if rule_id else None
        item["rule"] = (
            {
                "id": rule.get("id"),
                "rule_type": rule.get("rule_type"),
                "label": rule.get("label"),
                "params": rule.get("params"),
                "enabled": rule.get("enabled"),
                "source": rule.get("source"),
                "note": rule.get("note"),
            }
            if rule
            else None
        )
        item["rule_missing"] = bool(rule_id) and rule is None
        item["recent_checks"] = recent_checks.get(item["id"], [])[:10]
        items.append(item)
    return {**fact, "items": items}
