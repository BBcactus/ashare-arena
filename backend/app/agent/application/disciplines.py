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
    CATEGORY_LABELS,
    CHECK_LIMIT_UP_SEAL_WITHIN,
    CONFIRMATION_AGENT,
    CONFIRMATION_OWNER,
    CONFIRMATION_USER,
    KIND_ACTIVE_CONSTRAINT,
    KIND_CHECK_HABIT,
    KIND_CORE_REMINDER,
    KIND_LABELS,
    KIND_REVIEW_SUGGESTION,
    MAX_DISCIPLINES,
    SCENE_ALWAYS,
    STATUS_ACTIVE,
    STATUS_REJECTED,
    STATUS_WITHDRAWN,
    DisciplineItem,
    build_discipline,
    candidate_disciplines,
    discipline_path,
    effective_always_disciplines,
    effective_disciplines,
    is_expired,
    load_discipline_items,
    normalize_check_params,
    normalize_evidence,
    parse_discipline_file,
    render_discipline_file,
    split_by_kind,
    suspended_disciplines,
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


# 运行链路只解析 agent（当前 Agent）与 account（具体账户）两个作用域维度。
# owner/room/strategy 没有传入准备上下文，写进去也不会命中，因此在入口拒绝，
# 避免生成一条永远不生效、却在 UI 看起来已生效的记录。
RUNTIME_SCOPE_KEYS = frozenset({"agent", "account"})


def _runtime_scope(raw: Mapping[str, Any] | None) -> dict[str, str]:
    scope = {str(k): str(v) for k, v in (raw or {}).items()}
    unsupported = sorted(set(scope) - RUNTIME_SCOPE_KEYS)
    if unsupported:
        raise InvalidArgument(
            "作用域暂只支持 agent/account；运行链路不解析 "
            + "/".join(unsupported),
            code="discipline.unsupported_scope",
        )
    return scope


def _item_agent_scope_matches(item: DisciplineItem, agent_id: UUID | str | None) -> bool:
    """记录作用域必须能被当前运行链路满足。

    运行链路只提供 `agent`/`account`；旧文件若仍带 `strategy`/`owner`/`room`
    等已拒绝写入的维度，`scope_matches` 永远无法命中，列表与反馈也不得报生效。
    显式 `agent` 必须等于当前 Agent（未写则是隐式当前 Agent）。
    """
    if any(key not in RUNTIME_SCOPE_KEYS for key in item.scope):
        return False
    if agent_id is None:
        return True
    item_agent = item.scope.get("agent")
    return item_agent is None or item_agent == str(agent_id)


def _agent_scope_allows(
    item: DisciplineItem,
    replacement: DisciplineItem,
    agent_id: UUID | str | None,
) -> bool:
    """替代项的显式 agent 约束必须真的落在当前 Agent 上下文里。

    `agent` 是隐式作用域：文件归属哪个 Agent 就是哪个上下文。替代项写当前 Agent
    时覆盖未写 agent 的原记录；但如果替代项显式写了别的 Agent，运行链路
    `scope_matches` 会把它过滤掉，原记录仍会被注入，不能在列表/effective_after
    里把它误报成已被替代。
    """
    rep_agent = replacement.scope.get("agent")
    if rep_agent is None:
        return True
    if agent_id is not None and rep_agent != str(agent_id):
        return False
    item_agent = item.scope.get("agent")
    if item_agent is not None and item_agent != rep_agent:
        return False
    return not (agent_id is None and item_agent is None)


def _replacement_covers(
    item: DisciplineItem,
    replacement: DisciplineItem,
    *,
    agent_id: UUID | str | None = None,
) -> bool:
    if not _agent_scope_allows(item, replacement, agent_id):
        return False
    scenes_covered = not replacement.scenes or (
        bool(item.scenes) and set(item.scenes) <= set(replacement.scenes)
    )
    # 其余每条 scope 约束都被原记录包含时，替代项覆盖原记录的全部上下文；
    # 例如原记录限账户 A、替代项也限账户 A 即全覆盖，而原记录不限账户时不覆盖。
    scope_covered = all(
        item.scope.get(key) == value
        for key, value in replacement.scope.items()
        if key != "agent"
    )
    return scenes_covered and scope_covered


def _replacement_overlaps(
    item: DisciplineItem,
    replacement: DisciplineItem,
    *,
    agent_id: UUID | str | None = None,
) -> bool:
    if not _agent_scope_allows(item, replacement, agent_id):
        return False
    scene_overlap = (
        not item.scenes
        or not replacement.scenes
        or bool(set(item.scenes) & set(replacement.scenes))
    )
    scope_overlap = all(
        item.scope.get(key) == value
        for key, value in replacement.scope.items()
        if key in item.scope
    )
    return scene_overlap and scope_overlap


def _runtime_effective(
    item: DisciplineItem,
    items: Sequence[DisciplineItem],
    today: date,
    *,
    agent_id: UUID | str | None = None,
) -> bool:
    """该记录在运行链路是否可能被注入：与 `effective_disciplines` 同一套条件。

    没有具体 scene/scope 时用「至少存在一个可生效上下文」判断：已过期、未确认、
    有反例或已被另一条有效记录完整覆盖（scene 与 scope 都被包含）都不算生效。
    """
    if (
        item.status != STATUS_ACTIVE
        or is_expired(item, today)
        or not item.is_confirmed
        or item.counterexamples
        or not _item_agent_scope_matches(item, agent_id)
    ):
        return False
    for replacement in items:
        if (
            replacement.id != item.id
            and replacement.status == STATUS_ACTIVE
            and not is_expired(replacement, today)
            and replacement.is_confirmed
            and not replacement.counterexamples
            and item.id in replacement.supersedes
            and _replacement_covers(item, replacement, agent_id=agent_id)
        ):
            return False
    return True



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
        # 与 scene 生效口径一致：候选/被反例暂停的修订没有资格替代现行记录。
        # 列表没有当前 scene/scope 上下文，只有「在任何上下文都覆盖原记录」的修订
        # 才能标成全局已替代；限定账户/只覆盖部分场景的修订只标部分替代，
        # 否则 UI 会把仍会在其他场景注入的旧记录误报成已失效。
        replacements = [
            it
            for it in active
            if it.is_confirmed and not it.counterexamples and it.supersedes
        ]

        superseded = {
            item.id
            for item in active
            for replacement in replacements
            if item.id in replacement.supersedes
            and _replacement_covers(item, replacement, agent_id=agent_id)
        }
        out = []
        for item in items:
            payload = item.to_payload()
            scene_agnostic_effective = (
                item.status == STATUS_ACTIVE
                and not is_expired(item, day)
                and item.id not in superseded
                and item.is_confirmed
                and not item.counterexamples
                and _item_agent_scope_matches(item, agent_id)
            )
            related = [
                r
                for r in replacements
                if item.id in r.supersedes
                and _replacement_overlaps(item, r, agent_id=agent_id)
            ]
            payload["effective"] = scene_agnostic_effective
            payload["expired"] = is_expired(item, day)
            payload["suspended"] = bool(
                item.status == STATUS_ACTIVE
                and item.counterexamples
                and not is_expired(item, day)
            )
            payload["pending"] = bool(
                item.status == STATUS_ACTIVE
                and not item.is_confirmed
                and not is_expired(item, day)
            )
            payload["superseded"] = item.id in superseded
            payload["partially_superseded"] = bool(related) and item.id not in superseded
            payload["superseded_by"] = [r.id for r in related]
            payload["superseded_contexts"] = [
                {"id": r.id, "scenes": list(r.scenes), "scope": dict(r.scope)}
                for r in related
            ]
            out.append(payload)
        grouped = split_by_kind(items)
        by_category: dict[str, int] = {key: 0 for key in CATEGORY_LABELS}
        for item in items:
            by_category[item.category] = by_category.get(item.category, 0) + 1
        return {
            "items": out,
            "count": len(out),
            "active_count": len(active),
            "by_kind": {kind: len(v) for kind, v in grouped.items()},
            "by_category": by_category,
            "category_labels": CATEGORY_LABELS,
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
        row = await self.repo.get_memory_file(agent_id, discipline_path(item_id))
        if row is None:
            existing = None
        else:
            fresh = parse_discipline_file(row.content)
            if fresh is not None and fresh.id == item_id:
                existing = fresh
        if existing is not None:
            if existing.status == STATUS_WITHDRAWN:
                raise Forbidden(
                    "该记录已被撤销，不能由复盘重新激活；需授权用户确认",
                    code="discipline.withdrawn_locked",
                )
            if existing.status == STATUS_REJECTED:
                raise Forbidden(
                    "该候选已被打回，不能被自动重新提出；需授权用户重新新建",
                    code="discipline.rejected_locked",
                )
            if existing.source not in {REVIEW_SOURCE, "agent"} or existing.confirmed_by:
                raise Forbidden(
                    "该记录由授权用户维护，agent 不能覆盖或复活",
                    code="discipline.owner_only",
                )
        now = to_cn(self.now())
        # 重提不能抹掉反馈累积的过程证据：与既有证据合并，而不是整体替换。
        evidence = list(payload.get("evidence") or [])
        evidence_refs = list(payload.get("evidence_refs") or [])
        if existing is not None:
            for line in existing.evidence:
                if line not in evidence:
                    evidence.append(line)
            for ref in existing.evidence_refs:
                if ref not in evidence_refs:
                    evidence_refs.append(ref)
        confidence = (
            payload["confidence"]
            if "confidence" in payload and payload["confidence"] is not None
            else existing.confidence if existing is not None else None
        )
        item = build_discipline(
            item_id=item_id,
            kind=kind,
            title=str(payload.get("title") or ""),
            source=source,
            source_ref=str(payload.get("source_ref") or ""),
            scenes=list(payload.get("scenes") or []),
            reason=str(payload.get("reason") or ""),
            counterexample=str(payload.get("counterexample") or ""),
            evidence=evidence,
            check=payload.get("check"),
            check_params=payload.get("check_params") or {},
            supersedes=list(payload.get("supersedes") or []),
            expires_on=_parse_day(payload.get("expires_on")),
            version=(existing.version + 1) if existing else 1,
            updated_at=_now_iso(now),
            confirmation_level=CONFIRMATION_AGENT,
            confidence=confidence,
            invalid_when=str(payload.get("invalid_when") or ""),
            # 反例只能由 owner 经反馈端点清除；Agent 重提同一候选时保留既有反例，
            # 否则一次重提就能把 suspended 洗成干净候选。
            counterexamples=(
                list(existing.counterexamples)
                if existing is not None and existing.counterexamples
                else list(payload.get("counterexamples") or [])
            ),
            evidence_refs=evidence_refs,
            scope=_runtime_scope(payload.get("scope")),
        )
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
        requested_source = str(payload.get("source") or OWNER_SOURCE)
        source = requested_source if requested_source in (OWNER_SOURCE, "user") else OWNER_SOURCE
        requested_level = payload.get("confirmation_level")
        level = (
            requested_level
            if requested_level in (CONFIRMATION_OWNER, CONFIRMATION_USER)
            else (CONFIRMATION_USER if source == "user" else None)
        )
        if source == "user" and level is None:
            level = CONFIRMATION_USER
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
            rule_id=rule_id,
            supersedes=list(payload.get("supersedes") or []),
            expires_on=_parse_day(payload.get("expires_on")),
            confirmed_by=actor,
            version=1,
            updated_at=_now_iso(now),
            confirmation_level=level,
            confidence=payload.get("confidence"),
            invalid_when=str(payload.get("invalid_when") or ""),
            counterexamples=list(payload.get("counterexamples") or []),
            evidence_refs=list(payload.get("evidence_refs") or []),
            scope=_runtime_scope(payload.get("scope")),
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
        agent_actor: bool = False,
    ) -> dict[str, Any]:
        row = await self.repo.get_memory_file(agent_id, discipline_path(item_id))
        if row is None:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        existing = parse_discipline_file(row.content)
        if existing is None or existing.id != item_id:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        # 权限以「本次读到的行」为准，而不是调用方读列表时的快照：
        # owner 可能在两者之间确认了这条候选，agent 不能拿旧快照撤销新确认的记录。
        if agent_actor and (
            existing.source not in {REVIEW_SOURCE, "agent"} or existing.confirmed_by
        ):
            raise Forbidden(
                "该记录由授权用户维护，agent 不能撤销", code="discipline.owner_only"
            )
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
        if "invalid_when" in patch and patch["invalid_when"] is not None:
            changes["invalid_when"] = str(patch["invalid_when"])
        if "counterexamples" in patch and patch["counterexamples"] is not None:
            changes["counterexamples"] = tuple(
                normalize_evidence(patch["counterexamples"])
            )
        if "evidence_refs" in patch and patch["evidence_refs"] is not None:
            changes["evidence_refs"] = tuple(normalize_evidence(patch["evidence_refs"]))
        if "confidence" in patch and patch["confidence"] is not None:
            changes["confidence"] = patch["confidence"]
        if "scope" in patch and patch["scope"] is not None:
            changes["scope"] = _runtime_scope(patch["scope"])
        requested_level = patch.get("confirmation_level")
        if requested_level is not None:
            if requested_level not in (CONFIRMATION_OWNER, CONFIRMATION_USER):
                raise InvalidArgument(
                    "confirmation_level 只能由授权用户设为确认/用户显式偏好",
                    code="discipline.invalid",
                )
            changes["confirmation_level"] = requested_level
        status = str(patch.get("status") or existing.status)
        if status not in (STATUS_ACTIVE, STATUS_WITHDRAWN, STATUS_REJECTED):
            raise InvalidArgument(
                "status 只能是 active、withdrawn 或 rejected", code="discipline.invalid"
            )
        if existing.status == STATUS_WITHDRAWN and status != STATUS_WITHDRAWN:
            raise Forbidden(
                "已撤销的记录只能作为墓碑保留，不能改回生效", code="discipline.withdrawn_locked"
            )
        final_counterexamples = tuple(
            changes.get("counterexamples", existing.counterexamples)
        )
        # 反例确定性阻断晋级：有观测反例的候选不能被确认生效；owner 需先明确清空反例。
        if (
            status == STATUS_ACTIVE
            and not existing.is_confirmed
            and final_counterexamples
        ):
            raise InvalidArgument(
                "该候选存在反例，不能晋级为生效习惯；请先处理反例",
                code="discipline.counterexample_blocks",
            )
        explicitly_confirming = status == STATUS_ACTIVE and (
            "status" in patch
            or "confirmation_level" in patch
            or patch.get("kind") == KIND_ACTIVE_CONSTRAINT
        )
        if (
            explicitly_confirming
            and existing.confirmation_level == CONFIRMATION_AGENT
            and "confirmation_level" not in changes
        ):
            # 只有显式确认（status/confirmation_level，或升级为有效约束）才晋级；
            # 普通字段编辑不能把待观察候选变成生效习惯。
            changes["confirmation_level"] = (
                CONFIRMATION_USER if existing.source == "user" else CONFIRMATION_OWNER
            )
        # 普通编辑待观察候选不能写 confirmed_by：前端把非空 confirmed_by 当作
        # owner 维护并隐藏确认/打回，写上去会让候选再也无法被 owner 晋级。
        confirmed_by = (
            actor
            if status == STATUS_ACTIVE and (explicitly_confirming or existing.is_confirmed)
            else existing.confirmed_by
        )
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
            confirmed_by=confirmed_by,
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
            confirmation_level=updated.confirmation_level,
            confidence=updated.confidence,
            invalid_when=updated.invalid_when,
            counterexamples=list(updated.counterexamples),
            evidence_refs=list(updated.evidence_refs),
            scope=updated.scope,
        )
        if status in (STATUS_WITHDRAWN, STATUS_REJECTED):
            validated = replace(validated, status=status)
        saved = await _write_item(
            repo=self.repo, agent_id=agent_id, item=validated, base_version=row.version
        )
        result = validated.to_payload()
        result["file_version"] = saved.version
        result["path"] = saved.path
        return result


@dataclass(slots=True)
class RecordDisciplineFeedback:
    """把真实运行/复盘/用户纠正落成过程证据与反例（确定性，不靠盈亏单值自动晋级）。

    观察类反馈（工具结果、检查结果、用户纠正）自动记录到 evidence/evidence_refs；
    反例写入 counterexamples 后该项立即暂停生效且不能被晋级，必须由授权用户明确清除；
    任何反馈都不会把 Agent 候选自动改成已确认，也不会自动生成交易禁令。
    """

    repo: AgentRepositoryPort
    now: Callable[[], datetime] = now_cn

    async def execute(
        self,
        agent_id: UUID,
        item_id: str,
        payload: Mapping[str, Any],
        *,
        actor: str,
        actor_type: str = "owner",
    ) -> dict[str, Any]:
        existing_files = await self.repo.list_memory_files(agent_id)
        items = {it.id: it for it in load_discipline_items(_files_as_pairs(existing_files))}
        row = await self.repo.get_memory_file(agent_id, discipline_path(item_id))
        if row is None:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        existing = parse_discipline_file(row.content)
        if existing is None or existing.id != item_id:
            raise NotFound("纪律/习惯记录不存在", code="discipline.not_found")
        items[item_id] = existing
        if existing.status == STATUS_WITHDRAWN:
            raise Forbidden(
                "已撤销的记录不接受反馈，也不能借此复活", code="discipline.withdrawn_locked"
            )
        if existing.status == STATUS_REJECTED and existing.counterexamples:
            raise InvalidArgument(
                "已打回的记录不再接受反馈", code="discipline.rejected_locked"
            )
        outcome = str(payload.get("outcome") or "evidence").strip()
        if outcome not in ("evidence", "counterexample", "cleared_counterexample", "correction"):
            raise InvalidArgument(
                "outcome 只能是 evidence/counterexample/cleared_counterexample/correction",
                code="discipline.invalid",
            )
        if outcome in ("cleared_counterexample", "correction") and actor_type != "owner":
            raise Forbidden(
                "只有授权用户能清除反例或修订纪律", code="discipline.owner_only"
            )
        now = to_cn(self.now())
        stamp = _now_iso(now)
        run_id = str(payload.get("run_id") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        evidence = list(existing.evidence)
        evidence_refs = list(existing.evidence_refs)
        if run_id:
            evidence_refs.append(run_id)
        extra_refs = payload.get("evidence_refs") or []
        evidence_refs.extend(str(x).strip() for x in extra_refs if str(x).strip())
        evidence_refs = list(dict.fromkeys(evidence_refs))[-20:]
        recorded_evidence = bool(summary or run_id or any(str(x).strip() for x in extra_refs))
        if summary:
            evidence.append(f"{stamp[:16]} {actor}({actor_type}) {summary}"[:2000])
        evidence = evidence[-20:]
        counterexamples = list(existing.counterexamples)
        confidence = existing.confidence
        confidence_raw = payload.get("confidence")
        changes: dict[str, Any] = {}
        if outcome == "counterexample":
            text = str(payload.get("counterexample") or summary).strip()
            if not text:
                raise InvalidArgument(
                    "反例反馈必须给出 counterexample 或 summary", code="discipline.invalid"
                )
            if text not in counterexamples:
                counterexamples.append(text[:2000])
            confidence = min(confidence, 0.2)
        elif outcome == "cleared_counterexample":
            target = str(payload.get("counterexample") or "").strip()
            clear_all = bool(payload.get("clear_all"))
            if not clear_all and not target:
                raise InvalidArgument(
                    "清除反例必须指定 counterexample 或 clear_all=true",
                    code="discipline.invalid",
                )
            if clear_all:
                counterexamples = []
            else:
                counterexamples = [c for c in counterexamples if c != target]
            if existing.confirmation_level == CONFIRMATION_AGENT and not counterexamples:
                confidence = max(confidence, 0.5)
        elif outcome == "correction":
            correction = str(payload.get("correction") or summary).strip()
            if not correction:
                raise InvalidArgument(
                    "纠正反馈必须给出 correction 或 summary", code="discipline.invalid"
                )
            evidence.append(f"{stamp[:16]} 用户纠正：{correction}"[:2000])
            evidence = evidence[-20:]
            patch = payload.get("patch") or {}
            if isinstance(patch, Mapping):
                for key in ("title", "reason", "counterexample", "invalid_when"):
                    if patch.get(key) is not None:
                        changes[key] = str(patch[key])
                if patch.get("scenes") is not None:
                    changes["scenes"] = tuple(patch["scenes"])
                if patch.get("scope") is not None:
                    changes["scope"] = _runtime_scope(patch["scope"])
                if patch.get("expires_on") is not None:
                    changes["expires_on"] = _parse_day(patch["expires_on"])
                if patch.get("counterexamples") is not None:
                    counterexamples = list(normalize_evidence(patch["counterexamples"]))
        else:  # evidence
            if confidence_raw is not None:
                confidence = payload["confidence"]
            elif not existing.is_confirmed and recorded_evidence:
                # 空反馈不抬置信度：重复空调用不能把候选从 0.4 刷到 0.8。
                confidence = min(0.8, confidence + 0.1)
        updated = replace(
            existing,
            **changes,
            evidence=tuple(evidence),
            evidence_refs=tuple(evidence_refs),
            counterexamples=tuple(counterexamples),
            confidence=confidence,
            version=existing.version + 1,
            updated_at=stamp,
        )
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
            confirmation_level=updated.confirmation_level,
            confidence=updated.confidence,
            invalid_when=updated.invalid_when,
            counterexamples=list(updated.counterexamples),
            evidence_refs=list(updated.evidence_refs),
            scope=updated.scope,
        )
        if updated.status in (STATUS_WITHDRAWN, STATUS_REJECTED):
            validated = replace(validated, status=updated.status)
        saved = await _write_item(
            repo=self.repo, agent_id=agent_id, item=validated, base_version=row.version
        )
        result = validated.to_payload()
        result["file_version"] = saved.version
        result["path"] = saved.path
        result["outcome"] = outcome
        # effective_after 面向用户/Agent，必须和运行链路当前会注入的记录一致；
        # 反馈期间别的进程可能确认/撤销/新增了替代项，写后重读一次全量再判定。
        fresh_files = await self.repo.list_memory_files(agent_id)
        fresh_items = {it.id: it for it in load_discipline_items(_files_as_pairs(fresh_files))}
        fresh_items[validated.id] = validated
        result["effective_after"] = _runtime_effective(
            validated, list(fresh_items.values()), now.date(), agent_id=agent_id
        )
        return result


@dataclass(slots=True)
class PrepareSceneContext:
    """唤醒首轮自动准备：按场景直取**已生效**记录（无检查执行，不依赖模型先调工具）。

    与 `PrepareSceneMemory`（显式/工具场景必取，返回候选与检查结果）分工不同：
    这里只把已确认、无观测反例、未过期、未被替代的短认知/习惯交给首轮输入；
    Agent 自己归纳的候选不进入首轮提示，只在场景工具/复盘里作为待观察项可见。
    """

    repo: AgentRepositoryPort
    now: Callable[[], datetime] = now_cn

    async def execute(
        self,
        agent_id: UUID,
        *,
        scene: str,
        as_of: date | None = None,
        account_id: UUID | None = None,
    ) -> dict[str, Any]:
        now = to_cn(self.now())
        today = as_of or now.date()
        files = await self.repo.list_memory_files(agent_id)
        items = load_discipline_items(_files_as_pairs(files))
        scope = {"agent": str(agent_id)}
        if account_id is not None:
            scope["account"] = str(account_id)
        if scene == SCENE_ALWAYS:
            effective = effective_always_disciplines(items, today=today, scope=scope)
            candidates = []
            suspended = []
        else:
            effective = effective_disciplines(items, scene=scene, today=today, scope=scope)
            candidates = candidate_disciplines(items, scene=scene, today=today, scope=scope)
            suspended = suspended_disciplines(items, scene=scene, today=today, scope=scope)
        return {
            "scene": scene,
            "as_of": today.isoformat(),
            "evaluated_at": _now_iso(now),
            "items": [it.to_payload() for it in effective],
            "candidate_count": len(candidates),
            "suspended": [it.to_payload() for it in suspended],
            "item_ids": [it.id for it in effective],
        }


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
        scope = {"agent": str(agent_id)}
        effective = effective_disciplines(items, scene=scene, today=today, scope=scope)
        candidates = candidate_disciplines(items, scene=scene, today=today, scope=scope)
        suspended = suspended_disciplines(items, scene=scene, today=today, scope=scope)
        prepared = [*effective, *candidates]
        normalized_codes = list(dict.fromkeys(c.strip().upper() for c in codes if c.strip()))
        checks: list[dict[str, Any]] = []
        habits = [it for it in prepared if it.kind == KIND_CHECK_HABIT and it.check]
        for habit in habits:
            entry: dict[str, Any] = {
                "item_id": habit.id,
                "title": habit.title,
                "check": habit.check,
                "params": dict(habit.check_params),
                "pending": not habit.is_confirmed,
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
        grouped = split_by_kind(prepared)
        return {
            "scene": scene,
            "as_of": today.isoformat(),
            "evaluated_at": _now_iso(now),
            "items": [it.to_payload() for it in prepared],
            "grouped": {
                "review_suggestions": [it.to_payload() for it in grouped[KIND_REVIEW_SUGGESTION]],
                "core_reminders": [it.to_payload() for it in grouped[KIND_CORE_REMINDER]],
                "check_habits": [it.to_payload() for it in grouped[KIND_CHECK_HABIT]],
                "active_constraints": [it.to_payload() for it in grouped[KIND_ACTIVE_CONSTRAINT]],
            },
            "candidate_ids": [it.id for it in candidates],
            "suspended": [it.to_payload() for it in suspended],
            "checks": checks,
            "count": len(prepared),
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
    recent_preparations: dict[str, list[dict[str, Any]]] = {}
    preparation_failures: list[dict[str, Any]] = []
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
            if log.get("result") != "success":
                # 准备失败不假装「没有习惯」：只回显异常类型，方便定位数据源/权限问题。
                preparation_failures.append(
                    {
                        "prepared_at": checked_at,
                        "scene": detail.get("scene"),
                        "automatic": automatic,
                        "trigger": trigger,
                        "error_type": detail.get("error_type"),
                    }
                )
            # 「实际是否注入」以审计里的 item_ids 为准：自动首轮准备与手动场景查询都记，
            # 但 automatic/trigger 不同，界面必须能区分，不能把扫过候选当成已生效。
            for item_id in detail.get("item_ids") or []:
                recent_preparations.setdefault(str(item_id), []).append(
                    {
                        "prepared_at": checked_at,
                        "scene": detail.get("scene"),
                        "automatic": automatic,
                        "trigger": trigger,
                        "candidate_count": int(detail.get("candidate_count") or 0),
                        "suspended_ids": detail.get("suspended_ids") or [],
                    }
                )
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
        item["recent_preparations"] = recent_preparations.get(item["id"], [])[:10]
        items.append(item)
    return {
        **fact,
        "items": items,
        "preparation_failures": preparation_failures[:10],
    }
