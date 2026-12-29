"""策略规则生命周期写用例（item 637 S1，`docs/design/intraday-strategy-execution.md`）。

S1 只落地：创建规则（v1 draft）、存草稿、两层校验（draft → validated）、
新版本（n+1 draft，受 20 版本上限约束）、账户开关 upsert。不执行交易、
不写信号/回放/影子表、不调用 place_order、不发事件。

权限（§9.3）：
- owner：仅自己账户（`account_owned_by_user`）；
- agent：仅绑定到自己且 `agent_id == self` 的规则（且账户仍归自己）；
- admin：规则写一律 403 `strategy.admin_readonly`；账户开关可写。
越权/不可见规则统一 404 `strategy.rule_not_found`（不泄露存在性）。
"""

from __future__ import annotations

import copy
import logging
import secrets
from collections.abc import Awaitable, Callable
from typing import Any, cast
from uuid import UUID

from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.application.journal import JournalViewer
from app.strategy.application.rules import (
    ACCOUNT_SWITCH_EVIDENCE,
    RULE_EVIDENCE,
    RuleFactsPort,
    RuleRepositoryPort,
    can_view_rule,
    require_rule_viewer,
    rule_detail_payload,
    utcnow,
)
from app.strategy.domain.errors import (
    AccountSwitchForbidden,
    RuleAccountForbidden,
    RuleAccountNotFound,
    RuleAdminReadonly,
    RuleInvalidKey,
    RuleNotFound,
    RuleVersionLimitExceeded,
    RuleVersionNotFound,
)
from app.strategy.domain.rule import (
    MAX_RULE_NAME_LENGTH,
    MAX_RULE_VERSIONS,
    StrategyRule,
    StrategyRuleVersion,
    is_valid_rule_key,
)
from app.strategy.domain.rule_features import FEATURE_CATALOG_VERSION
from app.strategy.domain.rule_spec import (
    DSL_VERSION,
    SCHEMA_VERSION,
    RuleSpecError,
    replay_warnings,
    spec_hash,
    validate_rule_spec,
)
from app.strategy.domain.rule_state import RuleStateInvalidTransition

logger = logging.getLogger(__name__)

MAX_SWITCH_REASON_LENGTH = 500
STATIC_EVIDENCE = "strategy_rule_spec: static whitelist validation (strategy-features.v1)"
BINDING_EVIDENCE = "strategy_rule_binding: DB account/agent/budget/playbook checks"
VALIDATE_EVIDENCE = f"{STATIC_EVIDENCE}; {BINDING_EVIDENCE}"


def _failure_result(
    *,
    fact: dict[str, Any],
    evidence: list[str],
    now: Any,
) -> ToolResult:
    """422 结果：`gap=[]`、`evidence=[...]`；调用方路由据此回 422 + errors[]。"""
    return ToolResult(
        fact=fact,
        gap=cast("Any", []),
        evidence=cast("Any", evidence),
        as_of=now,
    )


def _clean_name(name: Any) -> str:
    if not isinstance(name, str):
        raise InvalidArgument("规则名必须是字符串", code="strategy.rule.invalid_name")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_RULE_NAME_LENGTH:
        raise InvalidArgument(
            f"规则名长度需在 1–{MAX_RULE_NAME_LENGTH} 字符",
            code="strategy.rule.invalid_name",
        )
    return cleaned


def _generate_rule_key() -> str:
    key = f"rule_{secrets.token_hex(4)}"
    if not is_valid_rule_key(key):  # pragma: no cover - 固定格式恒真
        raise RuleInvalidKey("无法生成合法 rule_key", detail={"rule_key": key})
    return key


def _segment_ok(agent: dict[str, Any] | None, rule_user_id: UUID | None) -> bool:
    if agent is None or agent.get("deleted_at") is not None:
        return False
    owner_user_id = agent.get("owner_user_id")
    return not (
        rule_user_id is not None
        and owner_user_id is not None
        and owner_user_id != rule_user_id
    )


class _WriteAuth:
    """规则写权限：admin 只读；不可见/非自己账户 → 404；非自己 agent/账户 → 404。"""

    def __init__(self, facts: RuleFactsPort) -> None:
        self._facts = facts

    async def check(self, rule: StrategyRule, viewer: JournalViewer) -> None:
        require_rule_viewer(viewer)
        if viewer.kind == "admin":
            raise RuleAdminReadonly(
                "管理员对策略规则只读，不能创建/编辑/校验/新建版本",
                detail={"rule_id": rule.id, "rule_key": rule.rule_key},
            )
        if not await can_view_rule(rule, viewer, self._facts):
            raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule.id})
        if viewer.kind == "agent":
            if viewer.agent_id is None or rule.agent_id != viewer.agent_id:
                raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule.id})
            if not await self._facts.account_owned_by_agent(rule.account_id, viewer.agent_id):
                raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule.id})
            return
        if viewer.kind == "owner":
            if viewer.user_id is None or not await self._facts.account_owned_by_user(
                rule.account_id, viewer.user_id
            ):
                raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule.id})
            return
        raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule.id})


class CreateRule:
    """#1 创建规则 + v1 `draft`。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        account_id: UUID,
        agent_id: UUID | None = None,
        name: str,
        rule_key: str | None = None,
        spec: dict[str, Any] | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        if viewer.kind == "admin":
            raise RuleAdminReadonly("管理员不能创建策略规则", detail={"account_id": str(account_id)})
        if viewer.kind not in ("owner", "agent"):
            raise Forbidden("调用者身份不完整，无法创建策略规则", code="strategy.rule.forbidden")

        clean_name = _clean_name(name)
        if rule_key is None or rule_key == "":
            clean_key = _generate_rule_key()
        else:
            if not is_valid_rule_key(rule_key):
                raise RuleInvalidKey(
                    "rule_key 需匹配 ^[a-z0-9][a-z0-9_-]{2,39}$",
                    detail={"rule_key": rule_key},
                )
            clean_key = rule_key

        snapshot = await self._facts.account_snapshot(account_id)
        if snapshot is None:
            raise RuleAccountNotFound("账户不存在", detail={"account_id": str(account_id)})

        if viewer.kind == "owner":
            if viewer.user_id is None or not await self._facts.account_owned_by_user(
                account_id, viewer.user_id
            ):
                raise RuleAccountForbidden(
                    "只能为自己名下账户创建策略规则",
                    detail={"account_id": str(account_id)},
                )
            resolved_agent_id = await self._resolve_agent_for_owner(
                account_id, snapshot, agent_id
            )
            rule_user_id: UUID | None = viewer.user_id
            created_by_type = "owner"
            created_by_actor_id = viewer.label or f"user:{viewer.user_id}"
        else:
            if viewer.agent_id is None:
                raise Forbidden("agent 凭证缺少 agent_id", code="strategy.rule.forbidden")
            # agent 凭证下 agent_id 恒取自身，忽略请求体传入值
            bound = await self._facts.agent_bound_to_account(account_id, viewer.agent_id)
            owned = await self._facts.account_owned_by_agent(account_id, viewer.agent_id)
            if not bound or not owned:
                raise RuleAccountForbidden(
                    "只能为自己绑定的账户创建策略规则",
                    detail={"account_id": str(account_id), "agent_id": str(viewer.agent_id)},
                )
            resolved_agent_id = viewer.agent_id
            rule_user_id = viewer.user_id
            created_by_type = "agent"
            created_by_actor_id = str(viewer.agent_id)

        stored_spec: dict[str, Any] | None = None
        stored_hash: str | None = None
        if spec is not None:
            if not isinstance(spec, dict):
                raise InvalidArgument(
                    "spec 必须是 JSON 对象", code="strategy.rule.invalid_spec"
                )
            stored_spec = copy.deepcopy(spec)
            stored_hash = spec_hash(stored_spec)

        rule, version = await self._repo.insert_rule_with_v1(
            rule_key=clean_key,
            name=clean_name,
            account_id=account_id,
            agent_id=resolved_agent_id,
            user_id=rule_user_id,
            created_by_type=created_by_type,
            created_by_actor_id=created_by_actor_id,
            spec=stored_spec,
            spec_hash=stored_hash,
            now=now,
        )
        return ok(
            rule_detail_payload(rule, current_version=version, versions=[version]),
            evidence=RULE_EVIDENCE,
            as_of=now,
        )

    async def _resolve_agent_for_owner(
        self, account_id: UUID, snapshot: dict[str, Any], requested: UUID | None
    ) -> UUID:
        if requested is not None:
            if not await self._facts.agent_bound_to_account(account_id, requested):
                raise InvalidArgument(
                    "所选 agent 未绑定到该账户",
                    code="binding.agent_not_bound",
                    detail={"account_id": str(account_id), "agent_id": str(requested)},
                )
            return requested
        candidates: list[UUID] = []
        owner_agent_id = snapshot.get("owner_agent_id")
        if owner_agent_id is not None:
            candidates.append(owner_agent_id)
        for candidate in await self._facts.account_agent_ids(account_id):
            if candidate not in candidates:
                candidates.append(candidate)
        for candidate in candidates:
            if await self._facts.agent_bound_to_account(account_id, candidate):
                return candidate
        raise InvalidArgument(
            "账户没有绑定任何可用 agent，请先绑定 agent 或显式传 agent_id",
            code="binding.agent_not_bound",
            detail={"account_id": str(account_id)},
        )


class SaveDraftRuleVersion:
    """#4 存草稿：仅 `draft` 可改 spec + binding；重算 spec_hash。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts
        self._auth = _WriteAuth(facts)

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        version: int,
        spec: dict[str, Any] | None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule_id})
        await self._auth.check(rule, viewer)
        version_row = await self._repo.fetch_version(
            rule_id, version, for_update=True
        )
        if version_row is None:
            raise RuleVersionNotFound(
                "策略规则版本不存在", detail={"rule_id": rule_id, "version": version}
            )
        if rule.status == "retired" or version_row.status != "draft":
            raise RuleStateInvalidTransition(
                f"版本 {version} 状态为 {version_row.status}，仅 draft 可存草稿",
                detail={
                    "rule_id": rule_id,
                    "rule_key": rule.rule_key,
                    "version": version,
                    "status": version_row.status,
                },
            )
        if spec is not None and not isinstance(spec, dict):
            raise InvalidArgument(
                "spec 必须是 JSON 对象", code="strategy.rule.invalid_spec"
            )
        stored_spec = copy.deepcopy(spec) if spec is not None else None
        new_hash = spec_hash(stored_spec) if stored_spec is not None else None
        updated = await self._repo.update_version_draft(
            version_id=version_row.id,
            spec=stored_spec,
            spec_hash=new_hash,
            now=now,
        )
        rule_updated = await self._repo.update_rule_mirror(rule_id, now=now)
        return ok(
            {
                "rule": rule_updated.to_payload(),
                "version": updated.to_payload(),
                "spec_hash": updated.spec_hash,
            },
            evidence=RULE_EVIDENCE,
            as_of=now,
        )


class ValidateRuleVersion:
    """#5 两层校验：静态白名单 + DB 绑定；全过 draft → validated。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts
        self._auth = _WriteAuth(facts)

    async def execute(
        self, viewer: JournalViewer, *, rule_id: int, version: int
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule_id})
        await self._auth.check(rule, viewer)
        version_row = await self._repo.fetch_version(
            rule_id, version, for_update=True
        )
        if version_row is None:
            raise RuleVersionNotFound(
                "策略规则版本不存在", detail={"rule_id": rule_id, "version": version}
            )
        if rule.status == "retired" or version_row.status != "draft":
            raise RuleStateInvalidTransition(
                f"版本 {version} 状态为 {version_row.status}，仅 draft 可校验",
                detail={
                    "rule_id": rule_id,
                    "rule_key": rule.rule_key,
                    "version": version,
                    "status": version_row.status,
                },
            )

        static_errors: list[dict[str, str]] = []
        normalized: dict[str, Any] | None = None
        if version_row.spec is None:
            static_errors = [
                RuleSpecError(
                    code="spec.missing_field",
                    path="$",
                    message="spec 为空，无法校验（请先保存草稿）",
                ).to_dict()
            ]
        else:
            normalized, errors = validate_rule_spec(version_row.spec)
            static_errors = [error.to_dict() for error in errors]

        if static_errors or normalized is None:
            report = {
                "ok": False,
                "checked_at": now.isoformat(),
                "spec_hash": version_row.spec_hash,
                "feature_catalog_version": FEATURE_CATALOG_VERSION,
                "errors": static_errors,
            }
            failed = await self._repo.record_validation_failure(
                version_id=version_row.id, report=report, now=now
            )
            return _failure_result(
                fact={
                    "ok": False,
                    "errors": static_errors,
                    "warnings": [],
                    "spec_hash": version_row.spec_hash,
                    "validate_report": report,
                    "rule": rule.to_payload(),
                    "version": failed.to_payload(),
                },
                evidence=[STATIC_EVIDENCE],
                now=now,
            )

        binding_errors = await self._binding_errors(rule, viewer, normalized)
        if binding_errors:
            report = {
                "ok": False,
                "checked_at": now.isoformat(),
                "spec_hash": version_row.spec_hash,
                "feature_catalog_version": FEATURE_CATALOG_VERSION,
                "errors": binding_errors,
            }
            failed = await self._repo.record_validation_failure(
                version_id=version_row.id, report=report, now=now
            )
            return _failure_result(
                fact={
                    "ok": False,
                    "errors": binding_errors,
                    "warnings": [],
                    "spec_hash": version_row.spec_hash,
                    "validate_report": report,
                    "rule": rule.to_payload(),
                    "version": failed.to_payload(),
                },
                evidence=[STATIC_EVIDENCE, BINDING_EVIDENCE],
                now=now,
            )

        warnings = replay_warnings(normalized)
        normalized_hash = spec_hash(normalized)
        report = {
            "ok": True,
            "checked_at": now.isoformat(),
            "spec_hash": normalized_hash,
            "feature_catalog_version": FEATURE_CATALOG_VERSION,
            "schema_version": SCHEMA_VERSION,
            "dsl_version": DSL_VERSION,
            "warnings": warnings,
        }
        binding = normalized["binding"]
        validated = await self._repo.mark_version_validated(
            version_id=version_row.id,
            spec=normalized,
            spec_hash=normalized_hash,
            report=report,
            trial_budget_id=binding["budget_id"],
            playbook_key=binding["playbook_key"],
            playbook_version=binding["playbook_version"],
            now=now,
        )
        # 镜像以最大版本行为准：校验旧版本可能不改镜像（§5.1）。
        rule = await self._repo.update_rule_mirror(rule.id, now=now)
        return ok(
            {
                "ok": True,
                "errors": [],
                "warnings": warnings,
                "spec_hash": normalized_hash,
                "validate_report": report,
                "rule": rule.to_payload(),
                "version": validated.to_payload(),
            },
            evidence=VALIDATE_EVIDENCE,
            as_of=now,
        )

    async def _binding_errors(
        self,
        rule: StrategyRule,
        viewer: JournalViewer,
        normalized: dict[str, Any],
    ) -> list[dict[str, str]]:
        errors: list[dict[str, str]] = []
        snapshot = await self._facts.account_snapshot(rule.account_id)
        if snapshot is None:
            errors.append(
                {
                    "code": "binding.account_not_found",
                    "path": "$.binding",
                    "message": f"绑定账户 {rule.account_id} 不存在",
                }
            )
        else:
            forbidden = False
            if viewer.kind == "owner":
                forbidden = viewer.user_id is None or not await self._facts.account_owned_by_user(
                    rule.account_id, viewer.user_id
                )
            elif viewer.kind == "agent":
                forbidden = viewer.agent_id is None or not await self._facts.account_owned_by_agent(
                    rule.account_id, viewer.agent_id
                )
            if forbidden:
                errors.append(
                    {
                        "code": "binding.account_forbidden",
                        "path": "$.binding",
                        "message": "绑定账户不属于当前调用者",
                    }
                )

        agent = await self._facts.agent_snapshot(rule.agent_id)
        agent_bound = await self._facts.agent_bound_to_account(
            rule.account_id, rule.agent_id
        )
        if not agent_bound or not _segment_ok(agent, rule.user_id):
            errors.append(
                {
                    "code": "binding.agent_not_bound",
                    "path": "$.binding",
                    "message": "执行 agent 不存在、已删除、未绑定到该账户或归属不一致",
                }
            )

        binding = normalized["binding"]
        budget_id = binding["budget_id"]
        playbook_key = binding["playbook_key"]
        playbook_version = binding["playbook_version"]
        budget = await self._facts.budget_snapshot(budget_id)
        if budget is None:
            errors.append(
                {
                    "code": "binding.budget_not_found",
                    "path": "$.binding.budget_id",
                    "message": f"试验预算 {budget_id} 不存在",
                }
            )
        elif (
            budget.get("account_id") != rule.account_id
            or budget.get("agent_id") != rule.agent_id
            or budget.get("playbook_key") != playbook_key
            or budget.get("playbook_version") != playbook_version
        ):
            errors.append(
                {
                    "code": "binding.budget_mismatch",
                    "path": "$.binding",
                    "message": (
                        "试验预算必须属于绑定账户/执行 agent，且 playbook_key/playbook_version "
                        "与 spec.binding 一致"
                    ),
                }
            )
        elif budget.get("status") != "active":
            errors.append(
                {
                    "code": "binding.budget_inactive",
                    "path": "$.binding.budget_id",
                    "message": f"试验预算状态为 {budget.get('status')}，必须为 active",
                }
            )

        if not await self._facts.playbook_version_exists(playbook_key, playbook_version):
            errors.append(
                {
                    "code": "binding.playbook_not_found",
                    "path": "$.binding.playbook_key",
                    "message": f"打法 {playbook_key} 版本 {playbook_version} 不存在",
                }
            )
        return errors


class CreateRuleVersion:
    """#6 新版本 `draft`（n+1）：可选 copy_from_version；上限 20。"""

    def __init__(self, repo: RuleRepositoryPort, facts: RuleFactsPort) -> None:
        self._repo = repo
        self._facts = facts
        self._auth = _WriteAuth(facts)

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        rule_id: int,
        copy_from_version: int | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        rule = await self._repo.fetch_rule(rule_id, for_update=True)
        if rule is None:
            raise RuleNotFound("策略规则不存在或无权访问", detail={"rule_id": rule_id})
        await self._auth.check(rule, viewer)
        if rule.status == "retired":
            raise RuleStateInvalidTransition(
                "已退役规则不能新建版本",
                detail={"rule_id": rule_id, "rule_key": rule.rule_key, "status": rule.status},
            )
        versions = await self._repo.list_versions(rule_id)
        highest = max((v.version for v in versions), default=rule.current_version)
        new_version = max(highest, rule.current_version) + 1
        if new_version > MAX_RULE_VERSIONS:
            raise RuleVersionLimitExceeded(
                f"规则版本数已达上限 {MAX_RULE_VERSIONS}",
                detail={
                    "rule_id": rule_id,
                    "current_version": rule.current_version,
                    "max_versions": MAX_RULE_VERSIONS,
                },
            )
        source: StrategyRuleVersion | None
        if copy_from_version is not None:
            source = await self._repo.fetch_version(rule_id, copy_from_version)
            if source is None:
                raise RuleVersionNotFound(
                    "要复制的版本不存在",
                    detail={"rule_id": rule_id, "copy_from_version": copy_from_version},
                )
        else:
            source = next(
                (v for v in versions if v.version == rule.current_version), None
            )
        copied_spec = (
            copy.deepcopy(source.spec)
            if source is not None and source.spec is not None
            else None
        )
        copied_hash = source.spec_hash if copied_spec is not None and source is not None else None
        created = await self._repo.insert_version(
            rule_id=rule_id,
            version=new_version,
            spec=copied_spec,
            spec_hash=copied_hash,
            now=now,
        )
        # 新版本是最大版本 → 镜像恒等为它的状态 draft（即使旧版正在 active，§5.1）
        rule_updated = await self._repo.update_rule_mirror(rule_id, now=now)
        return ok(
            {
                "rule": rule_updated.to_payload(),
                "version": created.to_payload(),
                "copied_from_version": source.version if source is not None else None,
                "spec_hash": created.spec_hash,
            },
            evidence=RULE_EVIDENCE,
            as_of=now,
        )


class SetAccountSwitch:
    """#8 账户策略开关 upsert（owner 自己账户 / admin 任意账户；agent 403）。

    开启开关（`enabled=True`）时是账户级「止血」：状态落库优先，随后 best-effort 撤销
    该账户下所有未成交策略 BUY（含 paused/standby 等版本，§5.5 第 3 层）。撤单失败只记
    `gap` 与 WARNING，不丢开关状态（成交前守卫 `allow_strategy_fill` 仍 fail-closed。
    """

    def __init__(
        self,
        repo: RuleRepositoryPort,
        facts: RuleFactsPort,
        *,
        cancel_open_buys: Callable[..., Awaitable[list[int]]] | None = None,
    ) -> None:
        self._repo = repo
        self._facts = facts
        self._cancel_open_buys = cancel_open_buys

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        account_id: UUID,
        enabled: bool,
        reason: str | None = None,
    ) -> ToolResult:
        require_rule_viewer(viewer)
        now = utcnow()
        if viewer.kind == "agent":
            raise AccountSwitchForbidden(
                "agent 不能修改账户策略开关；请联系 owner 或管理员",
                detail={"account_id": str(account_id)},
            )
        if viewer.kind not in ("owner", "admin"):
            raise Forbidden(
                "调用者身份不完整，无法修改账户策略开关",
                code="strategy.rule.forbidden",
            )
        cleaned_reason: str | None = None
        if reason is not None:
            if not isinstance(reason, str):
                raise InvalidArgument(
                    "reason 必须是字符串", code="strategy.account_switch.invalid_reason"
                )
            cleaned_reason = reason.strip() or None
            if cleaned_reason is not None and len(cleaned_reason) > MAX_SWITCH_REASON_LENGTH:
                raise InvalidArgument(
                    f"reason 最长 {MAX_SWITCH_REASON_LENGTH} 字符",
                    code="strategy.account_switch.invalid_reason",
                )
        snapshot = await self._facts.account_snapshot(account_id)
        if snapshot is None:
            raise RuleAccountNotFound("账户不存在", detail={"account_id": str(account_id)})
        if viewer.kind == "owner" and (
            viewer.user_id is None
            or not await self._facts.account_owned_by_user(account_id, viewer.user_id)
        ):
            raise RuleAccountForbidden(
                "只能修改自己名下账户的策略开关",
                detail={"account_id": str(account_id)},
                )
        switch, changed = await self._repo.upsert_account_switch(
            account_id,
            enabled=bool(enabled),
            reason=cleaned_reason,
            by_type="admin" if viewer.kind == "admin" else "owner",
            by_actor_id=viewer.label,
            now=now,
        )
        cancelled_orders = 0
        gaps: list[str] = []
        if enabled:
            if self._cancel_open_buys is None:
                gaps.append(
                    "策略执行守卫未装配：未撤销账户未成交策略 BUY（开关已落库，成交前守卫仍 fail-closed）"
                )
            else:
                cancel_reason = (
                    f"账户策略开关开启：{cleaned_reason}"
                    if cleaned_reason
                    else "账户策略开关开启（账户止血）"
                )
                try:
                    nested = getattr(self._repo, "begin_nested", None)
                    if callable(nested):
                        async with nested():
                            ids = await self._cancel_open_buys(
                                account_id=account_id, now=now, reason=cancel_reason
                            )
                    else:
                        ids = await self._cancel_open_buys(
                            account_id=account_id, now=now, reason=cancel_reason
                        )
                    cancelled_orders = len(ids or [])
                except Exception as exc:  # 撤单失败不得丢开关状态
                    logger.warning(
                        "strategy.account_switch.cancel_failed account_id=%s error=%s",
                        account_id,
                        exc,
                        exc_info=True,
                    )
                    gaps.append(
                        f"账户开关已落库，但撤销未成交策略 BUY 失败：{str(exc)[:120]}"
                    )
        fact = {
            "account_switch": switch.to_payload(account_name=snapshot.get("name")),
            "changed": changed,
            "cancelled_orders": cancelled_orders,
        }
        return ToolResult(
            fact=fact,
            gap="; ".join(gaps) or None,
            evidence=ACCOUNT_SWITCH_EVIDENCE,
            as_of=now,
        )


__all__ = [
    "BINDING_EVIDENCE",
    "MAX_SWITCH_REASON_LENGTH",
    "STATIC_EVIDENCE",
    "VALIDATE_EVIDENCE",
    "CreateRule",
    "CreateRuleVersion",
    "SaveDraftRuleVersion",
    "SetAccountSwitch",
    "ValidateRuleVersion",
]
