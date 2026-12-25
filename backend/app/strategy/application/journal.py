"""strategy 用例：结构化交易日志、事后反事实复盘、统计归因（`docs/trade-journal.md`）。

分工不变：**数字归工具，判断归 agent**。
- 记录当时：agent 写理由/假设/失效条件/市场特征快照（缺就显式 `unknown`，不编造）。
- 成交事实：成交价、数量、费用、已实现/浮动盈亏一律从订单/成交流水只读推导（`JournalFactsPort`），
  agent 不能手填覆盖；对不上就显式 `unknown`，不阻塞下单、不强制每笔记。
- 事后视角：`review` 里的 `counterfactual` 用决策日之后的日线计算，与决策当时信息分开并带 `perspective="post_hoc"`。
- 统计归因：样本不足时显式标 `insufficient` / `preliminary`，不把 1–2 笔当结论。
"""

from __future__ import annotations

import builtins
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast
from uuid import UUID

from app.shared.kernel.errors import Forbidden, InvalidArgument
from app.shared.kernel.result import ToolResult, ok
from app.strategy.domain.counterfactual import (
    CN_TZ,
    compute_counterfactual,
    position_from_trades,
    trading_close_status,
)
from app.strategy.domain.errors import JournalNotFound, PlaybookNotFound
from app.strategy.domain.journal import (
    JournalEntry,
    JournalReview,
    clean_text,
    normalize_market_snapshot,
    validate_code,
    validate_decision,
    validate_error_type,
    validate_plan_position_pct,
    validate_tags,
    validate_verdict,
)
from app.strategy.domain.journal_stats import DIMENSIONS, aggregate_journal_stats
from app.strategy.domain.models import (
    Playbook,
    PlaybookVersion,
    is_visible_to_user,
    validate_playbook_key,
)

EVIDENCE = "strategy.trade_journal（docs/trade-journal.md）"

JOURNAL_LOOKBACK_LIMIT = 2000


@dataclass(frozen=True)
class JournalViewer:
    """调用者身份：agent 凭证 / 登录用户（owner）/ 管理员。"""

    kind: str  # "agent" | "owner" | "admin"
    agent_id: UUID | None = None
    user_id: UUID | None = None
    label: str = ""


class JournalRepositoryPort(Protocol):
    async def create(self, entry: JournalEntry) -> JournalEntry: ...

    async def get(self, journal_id: int) -> JournalEntry | None: ...

    async def list(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> builtins.list[JournalEntry]: ...

    async def count(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
    ) -> int: ...

    async def count_reviewed(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
    ) -> int:
        """统计同一过滤条件下已有复盘的日志数（与 `total` 同口径，不受分页限制）。"""
        ...

    async def attach_order(self, journal_id: int, order_id: int) -> JournalEntry | None: ...

    async def get_review(self, journal_id: int) -> JournalReview | None: ...

    async def upsert_review(self, review: JournalReview) -> JournalReview: ...

    async def list_reviews(self, journal_ids: builtins.list[int]) -> dict[int, JournalReview]: ...

    async def list_for_stats(
        self,
        *,
        agent_ids: builtins.list[UUID] | None = None,
        user_id: UUID | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        limit: int = JOURNAL_LOOKBACK_LIMIT,
    ) -> builtins.list[tuple[JournalEntry, JournalReview | None]]: ...


class PlaybookLookupPort(Protocol):
    async def get(self, key: str) -> Playbook | None: ...

    async def get_version(self, key: str, version: int) -> PlaybookVersion | None: ...


class JournalFactsPort(Protocol):
    async def agent_owner(self, agent_id: UUID) -> dict[str, Any] | None: ...

    async def account_owned_by_agent(self, account_id: UUID, agent_id: UUID) -> bool: ...

    async def default_account_id(self, agent_id: UUID) -> UUID | None: ...

    async def order(self, order_id: int) -> dict[str, Any] | None: ...

    async def trades_for_order(self, order_id: int) -> list[dict[str, Any]]: ...

    async def account_trades(self, account_id: UUID, code: str) -> list[dict[str, Any]]: ...

    async def position(self, account_id: UUID, code: str) -> dict[str, Any] | None: ...

    async def bars(
        self, code: str, *, from_date: Any, limit: int = 120
    ) -> list[dict[str, Any]]: ...

    async def latest_bar(self, code: str) -> dict[str, Any] | None: ...

    async def find_order_near(
        self,
        *,
        agent_id: UUID,
        code: str,
        side: str,
        around: datetime,
        window_minutes: int = 60,
        account_id: UUID | None = None,
    ) -> int | None: ...

    async def actual_briefs(self, entries: list[JournalEntry]) -> dict[int, dict[str, Any]]:
        """批量取统计摘要所需的轻量事实 `{journal_id: {status, filled, fees, filled_amount}}`。

        语义必须与 `_build_actual(entry, facts, auto_link=False)` 的这四个键一致，
        但不查行情/持仓/账户流水（统计不依赖它们），一次批量查询避免逐条 N+1。
        """
        ...


# ---------------------------------------------------------------- 权限与归属


async def _authorize_write(
    viewer: JournalViewer, requested_agent_id: UUID | None, facts: JournalFactsPort
) -> tuple[UUID, UUID | None, UUID | None]:
    """写操作解析归属：返回 (agent_id, user_id, 默认账户 id)。"""
    if viewer.kind == "agent":
        if viewer.agent_id is None:
            raise Forbidden("agent 凭证未解析到 agent", code="strategy.journal.forbidden")
        if requested_agent_id is not None and requested_agent_id != viewer.agent_id:
            raise Forbidden(
                "agent 只能写自己的交易日志",
                code="strategy.journal.forbidden_agent",
                detail={"agent_id": str(requested_agent_id)},
            )
        return viewer.agent_id, viewer.user_id, None
    if requested_agent_id is None:
        raise InvalidArgument(
            "需要 agent_id：指定要写日志的 agent",
            code="strategy.journal.agent_required",
        )
    owner = await facts.agent_owner(requested_agent_id)
    if viewer.kind == "owner":
        if owner is None or owner["owner_user_id"] != viewer.user_id:
            raise Forbidden(
                "只能为自己的 agent 记录交易日志",
                code="strategy.journal.agent_not_owned",
                detail={"agent_id": str(requested_agent_id)},
            )
        return requested_agent_id, viewer.user_id, None
    # admin：可代任何存在的 agent 记录（不越俎代庖成 owner 日志——user_id 记为归属用户）
    if owner is None:
        raise InvalidArgument(
            "agent 不存在",
            code="strategy.journal.agent_not_found",
            detail={"agent_id": str(requested_agent_id)},
        )
    return requested_agent_id, owner["owner_user_id"], None


async def _can_access(entry: JournalEntry, viewer: JournalViewer, facts: JournalFactsPort) -> bool:
    if viewer.kind == "admin":
        return True
    if viewer.kind == "agent":
        return viewer.agent_id is not None and entry.agent_id == viewer.agent_id
    if viewer.kind == "owner":
        if entry.user_id is not None and entry.user_id == viewer.user_id:
            return True
        owner = await facts.agent_owner(entry.agent_id)
        return owner is not None and owner["owner_user_id"] == viewer.user_id
    return False


async def _list_scope(
    viewer: JournalViewer, requested_agent_id: UUID | None, facts: JournalFactsPort
) -> tuple[list[UUID] | None, UUID | None]:
    """列表/统计的过滤范围（agent_ids 与 user_id 取 AND）。"""
    if viewer.kind == "agent":
        if viewer.agent_id is None:
            raise Forbidden("agent 凭证未解析到 agent", code="strategy.journal.forbidden")
        if requested_agent_id is not None and requested_agent_id != viewer.agent_id:
            raise Forbidden(
                "agent 只能查看自己的交易日志",
                code="strategy.journal.forbidden_agent",
                detail={"agent_id": str(requested_agent_id)},
            )
        return [viewer.agent_id], None
    if viewer.kind == "admin":
        return ([requested_agent_id] if requested_agent_id is not None else None), None
    # owner：指定了 agent 就先验归属；否则按 user_id 过滤（不合法/别人的 agent 按无权）
    if requested_agent_id is not None:
        owner = await facts.agent_owner(requested_agent_id)
        if owner is None or owner["owner_user_id"] != viewer.user_id:
            raise Forbidden(
                "只能查看自己 agent 的交易日志",
                code="strategy.journal.agent_not_owned",
                detail={"agent_id": str(requested_agent_id)},
            )
        return [requested_agent_id], None
    return None, viewer.user_id


# ---------------------------------------------------------------- 事实推导


def _parse_decision_at(value: Any) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise InvalidArgument(
                "decision_at 不能为空串",
                code="strategy.journal.invalid_decision_at",
            )
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            value = datetime.fromisoformat(text)
        except ValueError as exc:
            raise InvalidArgument(
                "decision_at 需要 ISO8601 时间",
                code="strategy.journal.invalid_decision_at",
            ) from exc
    if not isinstance(value, datetime):
        raise InvalidArgument(
            "decision_at 需要 ISO8601 时间",
            code="strategy.journal.invalid_decision_at",
        )
    if value.tzinfo is None:
        # 约定：不带时区按 UTC 解释（REST 传带偏移的 ISO8601 最稳）
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _cn_date(moment: datetime) -> Any:
    return moment.astimezone(CN_TZ).date()


async def _build_actual(
    entry: JournalEntry,
    facts: JournalFactsPort,
    *,
    auto_link: bool = True,
) -> tuple[dict[str, Any], int | None]:
    """从订单/成交/持仓事实推导「实际发生了什么」。返回 (actual, 自动识别的 order_id)。"""
    unknown: list[str] = []
    actual: dict[str, Any] = {
        "perspective": "actual",
        "status": "unknown",
        "source": None,
        "order_id": entry.order_id,
        "order": None,
        "trades": [],
        "trade_count": 0,
        "filled_qty": None,
        "avg_fill_price": None,
        "filled_amount": None,
        "fees": None,
        "filled": None,
        "first_fill_date": None,
        "position": None,
        "open_qty": None,
        "open_avg_cost": None,
        "realized_pnl": None,
        "floating_pnl": None,
        "floating_pnl_basis": None,
        "unknown": unknown,
    }
    discovered_order_id: int | None = None
    order: dict[str, Any] | None = None
    if entry.order_id is not None:
        candidate = await facts.order(entry.order_id)
        if candidate is None:
            unknown.append("order_missing: 关联订单不存在")
        elif not await _order_owned(candidate, entry, facts):
            unknown.append("order_not_owned: 关联订单不属于该 agent/账户")
        else:
            order = candidate
    elif auto_link and entry.decision in ("buy", "sell") and entry.code:
        account_id = entry.account_id or await facts.default_account_id(entry.agent_id)
        if account_id is not None:
            found = await facts.find_order_near(
                agent_id=entry.agent_id,
                code=entry.code,
                side=entry.decision,
                around=entry.decision_at,
                account_id=entry.account_id,
            )
            if found is not None:
                candidate = await facts.order(found)
                if candidate is not None and await _order_owned(candidate, entry, facts):
                    order = candidate
                    discovered_order_id = found
                    actual["order_id"] = found

    trades: list[dict[str, Any]] = []
    order_account_id: UUID | None = None
    if order is not None:
        actual["source"] = "oms_order"
        actual["status"] = "ok"
        actual["order"] = order
        order_account_id = order["account_id"]
        trades = await facts.trades_for_order(order["id"])
        actual["trades"] = trades
        actual["trade_count"] = len(trades)
        if trades:
            qty = sum(int(t["qty"]) for t in trades)
            amount = sum(float(t["amount"]) for t in trades)
            fees = sum(float(t["fee"] or 0) for t in trades)
            actual["filled_qty"] = qty
            actual["avg_fill_price"] = round(amount / qty, 4) if qty else None
            actual["filled_amount"] = round(amount, 2)
            actual["fees"] = round(fees, 2)
            actual["filled"] = qty > 0
            actual["first_fill_date"] = _cn_date(trades[0]["traded_at"])
            actual["source"] = "oms_order+oms_trade"
        else:
            filled_qty = int(order["filled_qty"] or 0)
            if filled_qty == 0:
                actual["filled_qty"] = 0
                actual["filled"] = False
                actual["fees"] = 0.0
                actual["filled_amount"] = 0.0
            else:
                unknown.append("trades_missing: 订单有成交数量但未查到成交流水")
    else:
        unknown.append("order_not_linked: 未关联到可核验的订单（可显式传 order_id）")

    account_id = order_account_id or entry.account_id
    if account_id is None and entry.code:
        account_id = await facts.default_account_id(entry.agent_id)
    if entry.code and account_id is not None:
        account_trades = await facts.account_trades(account_id, entry.code)
        if account_trades:
            fifo = position_from_trades(account_trades)
            open_avg_cost = fifo["open_avg_cost"]
            realized_pnl = fifo["realized_pnl"]
            actual["open_qty"] = fifo["open_qty"]
            # 已清仓（open_qty==0）时 open_avg_cost 为 None，不能无条件 round。
            actual["open_avg_cost"] = round(open_avg_cost, 4) if open_avg_cost is not None else None
            actual["realized_pnl"] = round(realized_pnl, 2) if realized_pnl is not None else None
            if fifo["insufficient_history"]:
                unknown.append("trade_history_insufficient: 成交流水不足以还原成本")
            if fifo["open_qty"] > 0:
                latest = await facts.latest_bar(entry.code)
                if (
                    latest is not None
                    and latest.get("close")
                    and open_avg_cost is not None
                    and open_avg_cost > 0
                ):
                    close = float(latest["close"])
                    pnl = (close - open_avg_cost) * fifo["open_qty"]
                    actual["floating_pnl"] = round(pnl, 2)
                    actual["floating_pnl_basis"] = (
                        f"latest_close({latest['trade_date']}) vs fifo_avg_cost"
                    )
                else:
                    unknown.append("floating_price_missing: 缺最新行情价，浮动盈亏不可算")
            else:
                actual["floating_pnl"] = 0.0
        else:
            unknown.append("account_trades_missing: 账户暂无该标的成交流水")
        position = await facts.position(account_id, entry.code)
        actual["position"] = position
    elif closed := trading_close_status(entry.decision_at):
        actual["trading_status_at_decision"] = closed
    return actual, discovered_order_id


async def _order_owned(order: dict[str, Any], entry: JournalEntry, facts: JournalFactsPort) -> bool:
    if order.get("agent_id") == entry.agent_id:
        return True
    if entry.agent_id is not None and order.get("account_id") is not None:
        return await facts.account_owned_by_agent(order["account_id"], entry.agent_id)
    return False


# ---------------------------------------------------------------- 用例


class RecordJournal:
    """记录一条交易日志/决策（买入/卖出/持有/观望 当时视角），并立即回读成交事实。"""

    def __init__(
        self,
        repository: JournalRepositoryPort,
        facts: JournalFactsPort,
        playbooks: PlaybookLookupPort,
    ) -> None:
        self._repository = repository
        self._facts = facts
        self._playbooks = playbooks

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        decision: Any,
        reason: Any,
        agent_id: UUID | None = None,
        code: Any = None,
        name: Any = None,
        sector: Any = None,
        playbook_key: Any = None,
        playbook_version: Any = None,
        setup: Any = None,
        hypothesis: Any = None,
        invalidation: Any = None,
        plan_position_pct: Any = None,
        risk_points: Any = None,
        market_snapshot: Any = None,
        decision_at: Any = None,
        order_id: Any = None,
        account_id: UUID | None = None,
    ) -> ToolResult:
        resolved_agent_id, user_id, _ = await _authorize_write(viewer, agent_id, self._facts)
        checked_decision = validate_decision(decision)
        checked_reason = clean_text(reason, field_name="reason", max_len=4000, required=True)
        checked_code = validate_code(code, required=checked_decision in ("buy", "sell"))
        checked_name = clean_text(name, field_name="name", max_len=64)
        checked_sector = clean_text(sector, field_name="sector", max_len=64)
        checked_setup = clean_text(setup, field_name="setup", max_len=64)
        checked_hypothesis = clean_text(hypothesis, field_name="hypothesis", max_len=2000)
        checked_invalidation = clean_text(invalidation, field_name="invalidation", max_len=2000)
        checked_risk = clean_text(risk_points, field_name="risk_points", max_len=2000)
        checked_plan_pct = validate_plan_position_pct(plan_position_pct)
        checked_snapshot = normalize_market_snapshot(market_snapshot)
        checked_decision_at = _parse_decision_at(decision_at)
        if checked_decision_at > datetime.now(UTC) + timedelta(minutes=5):
            raise InvalidArgument(
                "decision_at 不能是未来时间",
                code="strategy.journal.decision_in_future",
            )

        checked_order_id: int | None = None
        order_account_id: UUID | None = None
        if order_id is not None:
            if isinstance(order_id, bool) or not isinstance(order_id, int) or order_id <= 0:
                raise InvalidArgument(
                    "order_id 需要正整数", code="strategy.journal.invalid_order_id"
                )
            order = await self._facts.order(order_id)
            probe = JournalEntry(
                id=0,
                agent_id=resolved_agent_id,
                user_id=user_id,
                account_id=account_id,
                decision=checked_decision,
                code=checked_code,
                name=None,
                sector=None,
                playbook_key=None,
                playbook_version=None,
                setup=None,
                reason="",
                hypothesis=None,
                invalidation=None,
                plan_position_pct=None,
                risk_points=None,
                market_snapshot=checked_snapshot,
                decision_at=checked_decision_at,
                order_id=order_id,
                created_at=None,
                updated_at=None,
            )
            if order is None or not await _order_owned(order, probe, self._facts):
                raise InvalidArgument(
                    "关联订单不存在或不属于该 agent/账户",
                    code="strategy.journal.order_not_owned",
                    detail={"order_id": order_id},
                )
            checked_order_id = order_id
            # 订单归属已在上方校验；显式传 order_id 且省略 account_id 时，
            # 以订单事实里的账户回填 journal.account_id，避免日志与订单脱账。
            raw_order_account = order.get("account_id")
            if raw_order_account is not None:
                order_account_id = raw_order_account

        checked_account_id = account_id
        if checked_account_id is not None and not await self._facts.account_owned_by_agent(
            checked_account_id, resolved_agent_id
        ):
            raise Forbidden(
                "账户不属于该 agent",
                code="strategy.journal.account_forbidden",
                detail={"account_id": str(checked_account_id)},
            )
        if checked_account_id is None:
            if order_account_id is not None:
                checked_account_id = order_account_id
            elif checked_order_id is None:
                checked_account_id = await self._facts.default_account_id(resolved_agent_id)

        # 打法引用：key 必填时才关联版本；给了 version 就必须是真实存在过的版本（旧版可追溯）。
        checked_playbook_key: str | None = None
        checked_playbook_version: int | None = None
        if playbook_key is not None and playbook_key != "":
            checked_playbook_key = validate_playbook_key(playbook_key)
            playbook = await self._playbooks.get(checked_playbook_key)
            if playbook is None or not is_visible_to_user(
                source=playbook.source,
                owner_user_id=playbook.user_id,
                viewer_user_id=user_id,
                viewer_is_admin=viewer.kind == "admin",
                visibility=playbook.visibility,
            ):
                raise PlaybookNotFound(
                    f"打法 {checked_playbook_key} 不存在",
                    detail={"key": checked_playbook_key},
                )
            if playbook_version is None:
                checked_playbook_version = playbook.version
            else:
                if (
                    isinstance(playbook_version, bool)
                    or not isinstance(playbook_version, int)
                    or playbook_version < 1
                ):
                    raise InvalidArgument(
                        "playbook_version 需要正整数",
                        code="strategy.journal.invalid_playbook_version",
                    )
                version_row = await self._playbooks.get_version(
                    checked_playbook_key, playbook_version
                )
                if version_row is None:
                    raise InvalidArgument(
                        f"打法 {checked_playbook_key} 不存在版本 v{playbook_version}",
                        code="strategy.journal.unknown_playbook_version",
                        detail={
                            "key": checked_playbook_key,
                            "version": playbook_version,
                            "current_version": playbook.version,
                        },
                    )
                checked_playbook_version = playbook_version
        elif playbook_version is not None:
            raise InvalidArgument(
                "指定 playbook_version 时必须同时给 playbook_key",
                code="strategy.journal.playbook_key_required",
            )

        entry = await self._repository.create(
            JournalEntry(
                id=0,
                agent_id=resolved_agent_id,
                user_id=user_id,
                account_id=checked_account_id,
                decision=checked_decision,
                code=checked_code,
                name=checked_name,
                sector=checked_sector,
                playbook_key=checked_playbook_key,
                playbook_version=checked_playbook_version,
                setup=checked_setup,
                reason=cast(str, checked_reason),
                hypothesis=checked_hypothesis,
                invalidation=checked_invalidation,
                plan_position_pct=checked_plan_pct,
                risk_points=checked_risk,
                market_snapshot=checked_snapshot,
                decision_at=checked_decision_at,
                order_id=checked_order_id,
                created_at=None,
                updated_at=None,
            )
        )
        actual, discovered = await _build_actual(entry, self._facts, auto_link=True)
        if discovered is not None and entry.order_id is None:
            updated = await self._repository.attach_order(entry.id, discovered)
            if updated is not None:
                entry = updated
        return ok(
            {"journal": entry.to_payload(), "actual": actual},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class GetJournal:
    """单条日志详情：当时记录 + 实时事实（actual）+ 事后复盘（review，含事后反事实）。"""

    def __init__(self, repository: JournalRepositoryPort, facts: JournalFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(self, journal_id: int, viewer: JournalViewer) -> ToolResult:
        entry = await self._repository.get(journal_id)
        if entry is None or not await _can_access(entry, viewer, self._facts):
            raise JournalNotFound(
                f"交易日志 {journal_id} 不存在", detail={"journal_id": journal_id}
            )
        actual, discovered = await _build_actual(entry, self._facts, auto_link=True)
        if discovered is not None and entry.order_id is None:
            updated = await self._repository.attach_order(entry.id, discovered)
            if updated is not None:
                entry = updated
        review = await self._repository.get_review(entry.id)
        return ok(
            {
                "journal": entry.to_payload(),
                "actual": actual,
                "review": review.to_payload() if review is not None else None,
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class ListJournals:
    """按归属范围列日志（按决策时间倒序），附复盘摘要（不展开反事实）。"""

    def __init__(self, repository: JournalRepositoryPort, facts: JournalFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        agent_id: UUID | None = None,
        decision: str | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
        setup: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> ToolResult:
        agent_ids, user_id = await _list_scope(viewer, agent_id, self._facts)
        checked_decision = validate_decision(decision) if decision else None
        checked_code = validate_code(code) if code else None
        checked_key = validate_playbook_key(playbook_key) if playbook_key else None
        checked_setup = clean_text(setup, field_name="setup", max_len=64) if setup else None
        try:
            lim = int(limit)
            off = int(offset)
        except (TypeError, ValueError) as exc:
            raise InvalidArgument(
                "limit/offset 需要整数", code="strategy.journal.invalid_pagination"
            ) from exc
        if lim < 1 or lim > 200 or off < 0:
            raise InvalidArgument(
                "limit 取 1..200，offset ≥ 0", code="strategy.journal.invalid_pagination"
            )
        entries = await self._repository.list(
            agent_ids=agent_ids,
            user_id=user_id,
            decision=checked_decision,
            code=checked_code,
            playbook_key=checked_key,
            setup=checked_setup,
            limit=lim,
            offset=off,
        )
        total = await self._repository.count(
            agent_ids=agent_ids,
            user_id=user_id,
            decision=checked_decision,
            code=checked_code,
            playbook_key=checked_key,
            setup=checked_setup,
        )
        reviewed_total = await self._repository.count_reviewed(
            agent_ids=agent_ids,
            user_id=user_id,
            decision=checked_decision,
            code=checked_code,
            playbook_key=checked_key,
            setup=checked_setup,
        )
        pending_total = max(total - reviewed_total, 0)
        reviews = (
            await self._repository.list_reviews([e.id for e in entries if e.id is not None])
            if entries
            else {}
        )
        items = []
        for entry in entries:
            review = reviews.get(entry.id) if entry.id is not None else None
            payload = entry.to_payload()
            payload["review_summary"] = (
                {
                    "verdict": review.verdict,
                    "error_type": review.error_type,
                    "counterfactual_status": (review.counterfactual or {}).get("status"),
                    "reviewed_at": review.reviewed_at,
                }
                if review is not None
                else None
            )
            items.append(payload)
        return ok(
            {
                "items": items,
                "count": len(items),
                "total": total,
                "reviewed_total": reviewed_total,
                "pending_total": pending_total,
                "limit": lim,
                "offset": off,
                "has_more": off + len(items) < total,
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class ReviewJournal:
    """事后复盘：写 verdict/错误类型/教训标签，并用决策日之后的行情计算反事实。"""

    def __init__(
        self,
        repository: JournalRepositoryPort,
        facts: JournalFactsPort,
    ) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        journal_id: int,
        viewer: JournalViewer,
        *,
        verdict: Any,
        error_type: Any = None,
        lessons: Any = None,
        tags: Any = None,
        notes: Any = None,
        horizon_days: Any = 5,
    ) -> ToolResult:
        entry = await self._repository.get(journal_id)
        if entry is None or not await _can_access(entry, viewer, self._facts):
            raise JournalNotFound(
                f"交易日志 {journal_id} 不存在", detail={"journal_id": journal_id}
            )
        checked_verdict = validate_verdict(verdict)
        checked_error = (
            validate_error_type(error_type) if error_type is not None and error_type != "" else None
        )
        checked_lessons = clean_text(lessons, field_name="lessons", max_len=4000)
        checked_notes = clean_text(notes, field_name="notes", max_len=4000)
        checked_tags = validate_tags(tags)
        if isinstance(horizon_days, bool) or not isinstance(horizon_days, int):
            raise InvalidArgument("horizon_days 需要整数", code="strategy.journal.invalid_horizon")
        if horizon_days < 1 or horizon_days > 60:
            raise InvalidArgument("horizon_days 取 1..60", code="strategy.journal.invalid_horizon")

        actual, discovered = await _build_actual(entry, self._facts, auto_link=True)
        if discovered is not None and entry.order_id is None:
            updated = await self._repository.attach_order(entry.id, discovered)
            if updated is not None:
                entry = updated
        bars: list[dict[str, Any]] = []
        if entry.code:
            # 从决策日（北京时间）当天起取日线，多留余量以确保窗口足够
            from_date = _cn_date(entry.decision_at) - timedelta(days=1)
            bars = await self._facts.bars(entry.code, from_date=from_date, limit=horizon_days + 60)
        fill_price = None
        fill_date = None
        if actual["status"] == "ok" and actual["filled"] and actual["avg_fill_price"]:
            fill_price = actual["avg_fill_price"]
            fill_date = actual["first_fill_date"]
        counterfactual = compute_counterfactual(
            decision=entry.decision,
            decision_at=entry.decision_at,
            code=entry.code,
            bars=bars,
            actual_fill_price=fill_price,
            actual_fill_date=fill_date,
            horizon_days=horizon_days,
        )
        saved = await self._repository.upsert_review(
            JournalReview(
                id=0,
                journal_id=entry.id,
                agent_id=entry.agent_id,
                verdict=checked_verdict,
                error_type=checked_error,
                lessons=checked_lessons,
                tags=checked_tags,
                notes=checked_notes,
                horizon_days=horizon_days,
                counterfactual=counterfactual,
                reviewed_by=viewer.label or viewer.kind,
                reviewed_at=None,
                created_at=None,
                updated_at=None,
            )
        )
        return ok(
            {
                "review": saved.to_payload(),
                "journal": entry.to_payload(),
                "actual": actual,
            },
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


class JournalStats:
    """统计归因：按 setup/playbook/playbook_version/market_stage/sector/code 汇总。"""

    def __init__(self, repository: JournalRepositoryPort, facts: JournalFactsPort) -> None:
        self._repository = repository
        self._facts = facts

    async def execute(
        self,
        viewer: JournalViewer,
        *,
        by: str = "setup",
        min_sample: int = 5,
        agent_id: UUID | None = None,
        code: str | None = None,
        playbook_key: str | None = None,
    ) -> ToolResult:
        if by not in DIMENSIONS:
            raise InvalidArgument(
                f"by 只支持 {', '.join(DIMENSIONS)}",
                code="strategy.journal.invalid_dimension",
                detail={"by": by},
            )
        if isinstance(min_sample, bool) or not isinstance(min_sample, int):
            raise InvalidArgument("min_sample 需要整数", code="strategy.journal.invalid_min_sample")
        if min_sample < 1 or min_sample > 100:
            raise InvalidArgument(
                "min_sample 取 1..100", code="strategy.journal.invalid_min_sample"
            )
        agent_ids, user_id = await _list_scope(viewer, agent_id, self._facts)
        checked_code = validate_code(code) if code else None
        checked_key = validate_playbook_key(playbook_key) if playbook_key else None
        rows = await self._repository.list_for_stats(
            agent_ids=agent_ids,
            user_id=user_id,
            code=checked_code,
            playbook_key=checked_key,
            limit=JOURNAL_LOOKBACK_LIMIT,
        )
        # 统计只需要 status/filled/fees/filled_amount 四个轻量事实，批量取一次，避免逐条重查行情/持仓。
        entries = [entry for entry, _ in rows]
        briefs = await self._facts.actual_briefs(entries)
        records: list[dict[str, Any]] = []
        for entry, review in rows:
            brief = briefs.get(entry.id) if entry.id is not None else None
            if brief is None:
                brief = {"status": "unknown"}
            records.append(
                {
                    "decision": entry.decision,
                    "decision_at": entry.decision_at,
                    "setup": entry.setup,
                    "playbook_key": entry.playbook_key,
                    "playbook_version": entry.playbook_version,
                    "sector": entry.sector,
                    "code": entry.code,
                    "market_snapshot": entry.market_snapshot,
                    "review": review.to_payload() if review is not None else None,
                    "actual": {
                        "status": brief.get("status", "unknown"),
                        "filled": brief.get("filled"),
                        "fees": brief.get("fees"),
                        "filled_amount": brief.get("filled_amount"),
                    },
                }
            )
        stats = aggregate_journal_stats(records, by=by, min_sample=min_sample)
        return ok(
            {"stats": stats, "by": by, "min_sample": min_sample},
            evidence=EVIDENCE,
            as_of=datetime.now(UTC),
        )


__all__ = [
    "EVIDENCE",
    "GetJournal",
    "JournalFactsPort",
    "JournalRepositoryPort",
    "JournalStats",
    "JournalViewer",
    "ListJournals",
    "PlaybookLookupPort",
    "RecordJournal",
    "ReviewJournal",
]
