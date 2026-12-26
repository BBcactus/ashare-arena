"""下单 / 撤单用例（交易链路的核心写路径）。

**铁律**：数字归工具，判断归 agent，执行归风控。
- 数字（涨跌停价、申报单位、费用）全走 `shared.kernel.trading_rules` 纯函数；
- 判断（买不买）由调用方决定，这里只做「合法性与资金/持仓是否够」的硬检查；
- 执行（撮合）不在这里发生——下单只入队 + 冻结，matcher 每 3 秒扫队列。

委单被拒**不入队**（没有 rejected 状态）：返回稳定错误码，agent 按码修正重试。
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from dataclasses import replace as dataclass_replace
from datetime import date, datetime, time
from decimal import Decimal
from uuid import UUID

from app.analysis.application.limit_up_history_query import LimitUpHistoryPort
from app.core.config import Settings
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.audit.records import FULL_ACCESS, HELD_ACCESS, ORDER_ACCESS_KEY, AuditRecord
from app.shared.kernel.errors import (
    Conflict,
    DataUnavailable,
    DomainError,
    Forbidden,
    InvalidArgument,
    NotFound,
)
from app.shared.kernel.result import ToolResult, ok
from app.shared.kernel.time import MARKET_CLOSE, combine_cn, now_cn, to_beijing_iso, trade_date_of
from app.shared.kernel.trace import ensure_trace_id
from app.shared.kernel.trading_rules import (
    Side,
    calc_fee,
    normalize_code,
    validate_buy_qty,
    validate_sell_qty,
)
from app.trading.application.anomaly import (
    active_anomaly,
    detect_order_anomaly,
    trip_anomaly,
)
from app.trading.application.autoexec_gate import ensure_autoexec_allowed
from app.trading.application.breaker import active_breaker, trip_daily_loss
from app.trading.application.contest_gate import ensure_contest_trading_open
from app.trading.application.events import order_event, rejected_event
from app.trading.application.kill_switch import ensure_not_killed
from app.trading.application.mandate import ensure_day_start_equity
from app.trading.application.preparation import run_buy_preparation_checks
from app.trading.application.protection import (
    build_protection_triggers,
    cancel_triggers,
    on_child_terminal,
    on_parent_terminal,
    protection_summary,
    trigger_payload,
    validate_protect,
)
from app.trading.application.protection import (
    cancel as cancel_trigger_legs,
)
from app.trading.application.rules import check_agent_rules
from app.trading.application.session_window import ensure_held_window
from app.trading.domain.account_rules import check_account_rules
from app.trading.domain.anomaly import CODE_ANOMALY_PAUSE
from app.trading.domain.breaker import CODE_DAILY_LOSS_BREAKER
from app.trading.domain.idempotency import DuplicateOrderIdempotencyError
from app.trading.domain.mandate import (
    CODE_DAILY_LOSS,
    CODE_EQUITY_INVALID,
    CODE_UNPRICED,
    check_mandate,
    equity_snapshot,
)
from app.trading.domain.models import (
    Account,
    AccountBinding,
    BookView,
    LedgerType,  # noqa: F401  (留作文档锚点：撤单不动资金流水)
    Order,
    OrderStatus,
    Position,
    QuoteView,
    money,
    replace_delta,
)
from app.trading.domain.ports import MarketReadPort, SceneMemoryPort, TradingRepository
from app.trading.domain.price_band import check_price
from app.trading.domain.rejections import scope_of
from app.trading.domain.scope import READ_SCOPE_OWNER, ReadScope
from app.trading.domain.session import OrderWindow, order_window
from app.trading.domain.trigger import TriggerStatus

#: 角色闸门拒单码（item 111 / S2）：角色没开交易，开仓被最外层拒。
#: **撤单与平仓不走这条**——见 `place_order` 里的判据与 `docs/role-kinds.md` §闸门。
CODE_ROLE_TRADING_DISABLED = "role.trading_disabled"

#: 触发引擎 stale 拒单码（§5.12 风险第 1 行）：保护会静默失效，带 protect 的新 BUY 暂不允许。
CODE_PROTECTION_UNAVAILABLE = "risk.protection_unavailable"


@dataclass(frozen=True, slots=True)
class PlaceOrderCommand:
    code: str
    side: str
    price: Decimal
    qty: int
    reason: str = ""
    idempotency_key: str | None = None
    agent_id: UUID | None = None
    account_id: UUID | None = None
    # 当次会话授权（api 从 `X-Arena-Session` 回查）：held = 平台唤醒后自主，full = owner 指令。
    # held 与 full 同权挂单（item 478 / item 480）：只剩非交易时段闸与 autoexec 总开关，
    # 不再有每日笔数或 auto_level 档位限制。
    session_access: str = FULL_ACCESS
    session_id: str | None = None
    # 执行链 §4.2：归因与排序。`risk_trigger` = 保护子单，跳过交易类闸门（§3.3）。
    origin: str = "agent"
    priority: int = 100
    #: 保护子单回指触发单（`origin == "risk_trigger"` 时必填，§4.2）
    parent_trigger_id: int | None = None
    #: OCO 绑定参数（仅在 `origin == "agent"` 的 BUY 上生效，§5.2）
    protect: dict | None = None
    #: 策略试验预算归属（item 635）：可选取值。预算只做额外约束，不改变任何既有风控。
    trial_budget_id: int | None = None
    playbook_key: str | None = None
    playbook_version: int | None = None
    #: 策略模拟盘归属（item 641 S3）：策略执行器下出的单带三列；普通单/手工单为 None。
    strategy_rule_id: int | None = None
    strategy_version_id: int | None = None
    strategy_signal_id: int | None = None


def _strategy_attribution_for_closeout(order: Order) -> dict:
    """零剩余收口（`new_remaining == 0`）的策略归属透传，带完整性闸。

    三列要么全空（存量/手工无归因单：本来就没归因，透传不改变行为）、要么全齐；
    只缺其中若干列按 `strategy.guard_unavailable` 拒绝——与
    `_authorize_strategy` 的完整闸同口径。零剩余旁路只豁免「新增买入敞口」的
    版本状态校验，不是绕过归属完整性契约的口子（A1 第 4 轮 P2-B）。
    """
    rule_id = order.strategy_rule_id
    version_id = order.strategy_version_id
    signal_id = order.strategy_signal_id
    if rule_id is None and version_id is None and signal_id is None:
        return {"strategy_rule_id": None, "strategy_version_id": None, "strategy_signal_id": None}
    if rule_id is None or version_id is None or signal_id is None:
        raise InvalidArgument(
            "策略订单归属字段不完整（strategy_rule_id/strategy_version_id/strategy_signal_id 需同时提供）",
            code="strategy.guard_unavailable",
            detail={
                "strategy_rule_id": rule_id,
                "strategy_version_id": version_id,
                "strategy_signal_id": signal_id,
            },
        )
    return {
        "strategy_rule_id": int(rule_id),
        "strategy_version_id": int(version_id),
        "strategy_signal_id": int(signal_id),
    }


async def _authorize_strategy(
    strategy_guard: object | None,
    *,
    account_id: UUID | None,
    agent_id: UUID | None,
    side: Side,
    code: str,
    strategy_rule_id: int | None,
    strategy_version_id: int | None,
    strategy_signal_id: int | None,
    now: datetime,
    account: object | None = None,
) -> dict:
    """调用策略执行守卫（S3）：仅 BUY 需要版本 active；SELL/保护腿一律放行。

    守卫未装配却带了 `strategy_version_id` 时 fail-closed 拒单
    （`strategy.guard_unavailable`）；未带策略归属的普通单原样透传。
    """
    if strategy_version_id is None and strategy_rule_id is None and strategy_signal_id is None:
        return {
            "strategy_rule_id": None,
            "strategy_version_id": None,
            "strategy_signal_id": None,
        }
    if (
        strategy_rule_id is None
        or strategy_version_id is None
        or strategy_signal_id is None
    ):
        raise InvalidArgument(
            "策略订单归属字段不完整（strategy_rule_id/strategy_version_id/strategy_signal_id 需同时提供）",
            code="strategy.guard_unavailable",
            detail={
                "strategy_rule_id": strategy_rule_id,
                "strategy_version_id": strategy_version_id,
                "strategy_signal_id": strategy_signal_id,
            },
        )
    if strategy_guard is None:
        raise InvalidArgument(
            "策略执行守卫未装配，不能下策略归属单",
            code="strategy.guard_unavailable",
            detail={"strategy_version_id": strategy_version_id},
        )
    authorize = getattr(strategy_guard, "authorize_order", None)
    if not callable(authorize):
        raise InvalidArgument(
            "策略执行守卫缺少 authorize_order",
            code="strategy.guard_unavailable",
        )
    return await authorize(
        account_id=account_id,
        agent_id=agent_id,
        side=side,
        code=code,
        strategy_rule_id=strategy_rule_id,
        strategy_version_id=strategy_version_id,
        strategy_signal_id=strategy_signal_id,
        now=now,
        account=account,
    )


async def _authorize_trial(
    trial_guard: object | None,
    *,
    account_id: UUID | None,
    agent_id: UUID | None,
    side: Side,
    code: str,
    amount: Decimal,
    est_fee: Decimal,
    trial_budget_id: int | None,
    playbook_key: str | None,
    playbook_version: int | None,
    now: datetime,
    account: object | None = None,
    current_order: Order | None = None,
) -> dict:
    """调用试验预算守卫解析订单归属（在已有硬风控之后；未装配时按无预算透传）。

    `current_order`：改单路径传被改的原单，供守卫在预算已暂停/耗尽时只撤这一条
    在途买单（不跨单批量撤，A1 第 4 轮 P2-A）；下单路径尚无订单，留空。
    """
    if account_id is None:
        if trial_budget_id is not None:
            raise InvalidArgument(
                "账户缺少持久化标识，不能挂用试验预算",
                code="strategy.trial_budget.account_mismatch",
                detail={"trial_budget_id": trial_budget_id},
            )
        return {
            "trial_budget_id": None,
            "playbook_key": playbook_key,
            "playbook_version": playbook_version,
        }
    if trial_guard is None:
        if trial_budget_id is not None:
            raise InvalidArgument(
                "试验预算校验未装配，不能挂用试验预算",
                code="strategy.trial_budget.guard_unavailable",
                detail={"trial_budget_id": trial_budget_id},
            )
        return {
            "trial_budget_id": None,
            "playbook_key": playbook_key,
            "playbook_version": playbook_version,
        }
    authorize = getattr(trial_guard, "authorize_order", None)
    if authorize is None:
        raise InvalidArgument(
            "试验预算守卫缺少 authorize_order",
            code="strategy.trial_budget.guard_unavailable",
        )
    return await authorize(
        account_id=account_id,
        agent_id=agent_id,
        side=side,
        code=code,
        amount=amount,
        est_fee=est_fee,
        trial_budget_id=trial_budget_id,
        playbook_key=playbook_key,
        playbook_version=playbook_version,
        now=now,
        account=account,
        current_order=current_order,
    )


def is_held(cmd: PlaceOrderCommand) -> bool:
    return cmd.session_access.strip().lower() == HELD_ACCESS


def parse_side(raw: str) -> Side:
    try:
        return Side(raw.strip().lower())
    except ValueError as exc:
        raise InvalidArgument(
            f"买卖方向必须是 buy / sell，收到 {raw!r}", code="risk.bad_side"
        ) from exc


def _binding_order(binding: AccountBinding) -> tuple[bool, float, int]:
    """绑定时间的升序键：`created_at` 缺失的排最后，同一时刻按 id 升序。"""
    created = binding.created_at
    return (
        created is None,
        created.timestamp() if created is not None else 0.0,
        binding.id or 0,
    )


async def _default_binding_account(
    repo: TradingRepository, bindings: list[AccountBinding]
) -> Account | None:
    """隐式默认户：只认**个人账户**；没有个人账户返回 `None`（item 376）。

    规则（owner 2026-11-30 定）：显式把个人账户设为默认的优先，否则取最早绑定的个人账户。
    **比赛账户（`source='contest'`）永不作为隐式兜底目标**——报名会自动把比赛账户绑给
    agent，若它当默认，没打算换户的下单/查询就会落到比赛账户，甚至落到刚报名的另一场。
    需要操作比赛账户时必须显式传 `account_id`；比赛账户在赛期内仍可正常交易（owner
    2026-11-24 定；报名期/赛后的开仓锁定见 `trading.application.contest_gate`，item 361）。
    """
    # 「比赛账户」以 `Account.is_contest`（contest_id 非空）为准：老路径里 source='contest'
    # 但没有 contest_id 的账户是 principal 的资金池户，仍可当默认。
    personal: list[tuple[AccountBinding, Account]] = []
    for binding in sorted(bindings, key=_binding_order):
        account = await repo.get_account(binding.account_id)
        if account is not None and not account.is_contest:
            personal.append((binding, account))
    for binding, account in personal:
        if binding.is_default:
            return account
    return personal[0][1] if personal else None


async def default_account_for_agent(
    repo: TradingRepository, agent_id: UUID
) -> Account | None:
    """该 agent 的隐式默认户；没有个人账户时返回 `None`（列表接口据此标 `is_default`）。"""
    bindings = await repo.list_bindings_by_agent(agent_id)
    if not bindings:
        return None
    return await _default_binding_account(repo, bindings)


async def resolve_account(
    repo: TradingRepository,
    settings: Settings,
    principal_id: UUID | None = None,
    *,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
) -> Account:
    """按请求身份取账户；未带身份（如命令行脚本）退化到 `settings.dev_principal_id`。

    带 agent 身份时只认绑定（没绑定就不许下单）；未指定 `account_id` 走**个人默认户**
    （显式 `is_default` 的个人账户，否则最早绑定的个人账户，见 `_default_binding_account`）。
    **比赛账户永不作为隐式兜底目标**（item 376）：只绑了比赛账户的 agent 不传
    `account_id` 会报 422 `account.required`，必须显式指明要操作哪个比赛账户。
    显式传的 `account_id` 必须绑过，否则 404 `account.not_found`。
    """
    if agent_id is not None:
        # 带 agent 身份：只认绑定（用户口径：没绑定就不许下单）；显式 account_id 必须绑过
        if account_id is not None:
            binding = await repo.get_binding(agent_id, account_id)
            if binding is None:
                raise NotFound("账户不存在", code="account.not_found")
            hit = await repo.get_account(account_id)
            if hit is None:
                raise NotFound("账户不存在", code="account.not_found")
            return hit
        bindings = await repo.list_bindings_by_agent(agent_id)
        if not bindings:
            raise NotFound(
                "agent 尚未绑定任何证券账户，请先在「我的」页授权账户",
                code="account.not_bound",
            )
        hit = await _default_binding_account(repo, bindings)
        if hit is None:
            raise InvalidArgument(
                "你没有个人默认账户，比赛账户不会被自动兜底：请显式传 account_id"
                "（account_query 不带 id 可列出全部绑定账户）",
                code="account.required",
                detail={"account_ids": [str(b.account_id) for b in bindings]},
            )
        return hit
    target = principal_id if principal_id is not None else settings.dev_principal_id
    account = await repo.get_account_by_principal(target) if target is not None else None
    if account is None:
        raise NotFound(
            f"principal={target} 没有模拟盘账户，请先跑 scripts/seed_dev_account.py 或报名赛事开户",
            code="account.not_found",
        )
    return account


async def can_access_account(
    repo: TradingRepository,
    account_id: UUID,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
) -> bool:
    """请求身份是否有权操作该账户（委托查询/撤单的归属校验）。

    - 带 agent 身份：必须有 active 绑定——不要求是默认账户，共用账户下每个绑定
      agent 都算有权限（账户级熔断/账务本来就是按账户算的）；
    - 仅带 principal：账户必须归属该 principal；
    - 都不带（命令行脚本 / 内部任务）：放行，与 `resolve_account` 的 dev 兜底一致。
    """
    if agent_id is not None:
        return await repo.get_binding(agent_id, account_id) is not None
    if principal_id is not None:
        account = await repo.get_account(account_id)
        return account is not None and account.principal_id == principal_id
    return True


#: 跨 agent 只读审计动作名（S6）：谁（reader）读了同一 owner 下谁的哪个账户、用哪个工具。
ACTION_CROSS_AGENT_READ = "account.cross_agent_read"


async def _owner_binding_for_account(
    repo: TradingRepository,
    account_id: UUID,
    *,
    agent_id: UUID | None,
    owner_user_id: UUID | None,
) -> AccountBinding | None:
    """`account_id` 是否**同 owner 下其他 agent** 的账户；是则返回那条绑定。

    返回 `None` 的两种情况都落回普通读口径：自己的账户（`get_binding` 命中，不算跨
    agent，也允许共用账户），或身份里没有 owner（平台公共 agent，不放大范围）。
    """
    if agent_id is None or owner_user_id is None:
        return None
    if await repo.get_binding(agent_id, account_id) is not None:
        return None
    bindings = await repo.list_bindings_by_owner(owner_user_id)
    return next((b for b in bindings if b.account_id == account_id), None)


async def audit_cross_agent_read(
    repo: TradingRepository,
    *,
    reader_agent_id: UUID,
    target_agent_id: UUID,
    account_id: UUID,
    tool: str,
) -> None:
    """跨 agent 只读落审计（append-only）：只读、不影响主流程。

    `tool` 是 MCP 工具名（account_query / position_query / order_query / ledger_get /
    risk_get），读方与工具名一起进 `detail`，事后可追「谁借只读越过了 agent 边界」。
    """
    await repo.add_audit(
        AuditRecord(
            actor_type="agent",
            actor_id=str(reader_agent_id),
            action=ACTION_CROSS_AGENT_READ,
            result="success",
            subject_type="account",
            subject_id=str(account_id),
            trace_id=ensure_trace_id(),
            detail={
                "reader_agent_id": str(reader_agent_id),
                "target_agent_id": str(target_agent_id),
                "account_id": str(account_id),
                "tool": tool,
            },
        )
    )


async def resolve_read_account(
    repo: TradingRepository,
    settings: Settings,
    principal_id: UUID | None = None,
    *,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> Account:
    """**读路径**账户解析（S6 跨 agent 只读）。

    `scope=self`（默认）与 `resolve_account` 完全一致，行为不变；`scope=owner` 时，
    若 `account_id` 是**同一个 owner 名下其他 agent** 的账户，放行读取并落
    `account.cross_agent_read` 审计。

    写路径（下单 / 撤单 / 转账 / 调仓）只调 `resolve_account`，**永远不认 scope**：
    `scope=owner` 不可能带出任何写操作。
    """
    if scope != READ_SCOPE_OWNER or account_id is None or agent_id is None or owner_user_id is None:
        return await resolve_account(
            repo, settings, principal_id, agent_id=agent_id, account_id=account_id
        )
    cross = await _owner_binding_for_account(
        repo, account_id, agent_id=agent_id, owner_user_id=owner_user_id
    )
    if cross is None:
        # 自己的账户 / 不同 owner：落回原口径（未绑定依旧是 404 account.not_found）。
        return await resolve_account(
            repo, settings, principal_id, agent_id=agent_id, account_id=account_id
        )
    account = await repo.get_account(account_id)
    if account is None:
        raise NotFound("账户不存在", code="account.not_found")
    await audit_cross_agent_read(
        repo,
        reader_agent_id=agent_id,
        target_agent_id=cross.agent_id,
        account_id=account_id,
        tool=tool,
    )
    return account


async def can_read_account(
    repo: TradingRepository,
    account_id: UUID,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    scope: ReadScope = "self",
    owner_user_id: UUID | None = None,
    tool: str = "",
) -> bool:
    """**读路径**归属校验（S6）：按单号/触发单号反查账户时用。

    `scope=self` 与 `can_access_account` 一致；`scope=owner` 时同 owner 下其他 agent
    的账户也放行，并落跨 agent 只读审计。
    """
    if scope != READ_SCOPE_OWNER or agent_id is None or owner_user_id is None:
        return await can_access_account(
            repo, account_id, principal_id=principal_id, agent_id=agent_id
        )
    cross = await _owner_binding_for_account(
        repo, account_id, agent_id=agent_id, owner_user_id=owner_user_id
    )
    if cross is None:
        return await can_access_account(
            repo, account_id, principal_id=principal_id, agent_id=agent_id
        )
    await audit_cross_agent_read(
        repo,
        reader_agent_id=agent_id,
        target_agent_id=cross.agent_id,
        account_id=account_id,
        tool=tool,
    )
    return True


async def _audit(
    repo: TradingRepository,
    *,
    action: str,
    result: str,
    actor_id: str,
    subject_type: str | None = None,
    subject_id: str | None = None,
    detail: dict | None = None,
) -> None:
    await repo.add_audit(
        AuditRecord(
            actor_type="owner",
            actor_id=actor_id,
            action=action,
            result=result,
            subject_type=subject_type,
            subject_id=subject_id,
            trace_id=ensure_trace_id(),
            detail=detail or {},
        )
    )


def _order_fact(order: Order, account: Account, **extra) -> dict:
    payload = order.to_payload()
    payload.update(
        {
            "account": account.to_payload(),
            # 顶层回显账户维度（item 159）：agent 每笔都知道自己在哪个户上，
            # 嵌套的 `account` 保持不变，这里只是平铺一份。
            "account_name": account.name,
            "source": account.source,
            "est_fee": order.est_fee,
            "frozen_remaining": order.frozen_remaining(),
        }
    )
    payload.update(extra)
    return payload


def _ensure_protection_available(health: dict) -> None:
    """触发引擎 stale 时拒绝「带 protect 的新 BUY」（§5.12 风险第 1 行）。

    为什么只拒带 `protect` 的 BUY：`protect` 是 opt-in，只有它承诺了「成交后自动
    止损/止盈」；引擎失效时这张单会变成裸仓，必须拦。不带 protect 的买单不依赖
    引擎，拦它属于误伤；SELL 更不拦（平仓永远放行，否则会造出裸仓）。
    """
    if not health.get("stale"):
        return
    last_ok = health.get("last_ok_at")
    raise Forbidden(
        "触发引擎已失效，带保护的委托无法保证止损/止盈；暂不能开新仓",
        code=CODE_PROTECTION_UNAVAILABLE,
        detail={
            "last_ok_at": last_ok.isoformat() if isinstance(last_ok, datetime) else last_ok,
            "last_ok_age_seconds": health.get("last_ok_age_seconds"),
            "stale_threshold_seconds": health.get("stale_threshold_seconds"),
            "engine_state": health.get("state"),
            "last_error": health.get("last_error"),
            "hint": "先平仓或等待引擎恢复；恢复后重试，不要反复重试",
        },
    )


async def _auction_quote(market: MarketReadPort, code: str) -> QuoteView:
    """竞价窗口取价：优先用适配器的 `auction_quote`（容忍 `price<=0`，R1）。

    生产适配器实现了 `auction_quote`；测试/诊断替身可能只有 `quote`，此时退回它，
    保持原有行为。不能把「最新价为 0」直接当行情缺失——09:15–09:25 本来就没有
    最新价，真正需要的是昨收算出的涨跌停。
    """
    getter = getattr(market, "auction_quote", None)
    if getter is None:
        return await market.quote(code)
    return await getter(code)


async def _quote_and_band_check(
    market: MarketReadPort,
    settings: Settings,
    *,
    code: str,
    side: Side,
    price: Decimal,
    now: datetime,
    auction: bool,
    window: OrderWindow,
) -> tuple[QuoteView, str | None, float]:
    """取行情并做新鲜度 + 涨跌停/价格笼子校验（place_order 与 replace_order 共用）。"""
    # ---- 行情新鲜度（三对齐：时点对齐 + 采集对齐） ----
    # 竞价窗口（09:15–09:30）单独一套口径（研究 R1）：
    # - 09:15–09:25 可能还没有成交价（price=0），不能因此拒单；
    # - 行情可能是竞价快照（as_of 在几分钟前），用更宽的 auction_quote_max_age_seconds；
    # - 不要求 trade_date 等于今天：隔夜行情会被年龄闸拦掉，用日期闸会误伤
    #   09:15 前后的当日快照（数据源把快照记成上一交易日的情形）。
    try:
        quote = await _auction_quote(market, code) if auction else await market.quote(code)
    except DataUnavailable as exc:
        raise DataUnavailable(f"{code} 行情不可用：{exc.message}", code="quote.missing") from exc
    if quote.prev_close <= 0:
        raise DataUnavailable(f"{code} 昨收缺失，无法计算涨跌停", code="quote.no_prev_close")
    age = (now - quote.as_of).total_seconds()
    if auction:
        if age > settings.auction_quote_max_age_seconds:
            raise Conflict(
                f"{code} 竞价行情已过期 {age:.0f}s > "
                f"{settings.auction_quote_max_age_seconds:.0f}s",
                code="quote.stale",
            )
    else:
        if quote.trade_date != trade_date_of(now):
            raise Conflict(
                f"{code} 行情不是今天的（as_of={quote.as_of.isoformat()}）",
                code="quote.stale",
            )
        # 排队阶段（午休 / 收盘竞价占位）放宽年龄闸（PR #292 评审 P1-1）：
        # 交易所已停止连续撮合，行情源停在上一段连续竞价的最后成交时点
        # （东财 f86；采集器午休不采），12:00 的行情 age≈1800s，按 60s 闸门
        # 「收单排队」会被全量误拒成 quote.stale、新功能形同虚设。
        # 放宽不等于不校验：仍要求行情是今天的（上面的日期闸），涨跌停/价格
        # 笼子照常按 prev_close 与最新价校验，`quote_age` 透出到证据/拒因 detail。
        if not window.is_queued and age > settings.risk_quote_max_age_seconds:
            raise Conflict(
                f"{code} 行情已过期 {age:.0f}s > "
                f"{settings.risk_quote_max_age_seconds:.0f}s",
                code="quote.stale",
            )

    # ---- 涨跌停 + 价格笼子（科创/创业需要盘口基准） ----
    book = BookView(code=code, bids=(), asks=(), ts=None, ingested_at=now, trade_date=None)
    book_gap: str | None = None
    try:
        book = await market.book(code)
    except DataUnavailable:
        book_gap = "book.missing"
    gaps = check_price(
        code,
        side=side,
        price=price,
        quote=quote,
        book=book,
        # D8=A：竞价时段科创/创业豁免 2% 价格笼子，只校验涨跌停；
        # 09:25 前的盘口本身不完整，拿它当笼子基准会把正常竞价单拒掉。
        skip_cage=auction,
    )
    if gaps:
        # 上市初期无涨跌幅：此时唯一的拦截来源是价格笼子，提示里不能说「跌停 None」
        if quote.limit_up is None or quote.limit_down is None:
            message = f"{code} 申报价 {price} 超出价格笼子（当日无涨跌幅，上市初期）"
            detail = {
                "price": str(price),
                "limit_up": None,
                "limit_down": None,
                # 排队阶段参考价可能停在上一段竞价（见上面的新鲜度放宽）
                "quote_age": round(age, 1),
            }
        else:
            message = (
                f"{code} 申报价 {price} 超出有效区间"
                f"（跌停 {quote.limit_down} ~ 涨停 {quote.limit_up}）"
            )
            detail = {
                "price": str(price),
                "limit_up": str(quote.limit_up),
                "limit_down": str(quote.limit_down),
                "quote_age": round(age, 1),
            }
        raise InvalidArgument(message, code="risk.price_out_of_cage", detail=detail)
    return quote, book_gap, age


async def _buy_risk_gates(
    repo: TradingRepository,
    *,
    account: Account,
    agent_id: UUID | None,
    code: str,
    price: Decimal,
    qty: int,
    amount: Decimal,
    quote: QuoteView,
    today: date,
    now: datetime,
    limit_up_history: LimitUpHistoryPort | None = None,
    scene_memory: SceneMemoryPort | None = None,
) -> dict | None:
    """买单的平台授权/风控闸门（place_order 与 replace_order 共用）。

    调用方必须已持有账户 advisory + 账户行锁，并在锁内调用：这里会读持仓快照、
    写异常暂停/熔断（与拒单同一事务），不能放在锁外。只处理 BUY；`amount` / `qty`
    是**本次新增敞口**（改单用 `new_price × (new_qty − filled_qty)`，不是累计量）。
    """
    account_id = account.id
    assert account_id is not None

    # ---- 账户规则闸门（item 275 / S2）：板块权限 + 打法白/黑名单 ----
    account_rules = account.rules
    playbook = None
    if agent_id is not None and (
        account_rules.allowed_playbooks or account_rules.forbidden
    ):
        if account.playbook_id is not None:
            playbook = await repo.playbook_key_by_id(account.playbook_id)
        else:
            playbook = await repo.agent_playbook_key(agent_id)
    violation = check_account_rules(
        account_rules, side=Side.BUY, code=code, playbook=playbook
    )
    if violation is not None:
        raise Forbidden(violation.message, code=violation.code, detail=violation.to_detail())

    # ---- mandate 前置风控（只拦买入；越权不是 bug 是特性） ----
    limits = account.rules.mandate
    paused = await active_anomaly(repo, account_id, today)
    if paused is not None:
        raise Forbidden(
            f"当日已异常暂停（{paused.note or '异常下单'}），只能平仓不能开新仓；"
            "需人工解除",
            code=CODE_ANOMALY_PAUSE,
            detail={
                **paused.to_payload(),
                "resume": "POST /api/v1/admin/risk/breakers/{id}/clear",
            },
        )
    trip = await detect_order_anomaly(
        repo, account=account, notional=amount, today=today, now=now
    )
    if trip is not None:
        saved = await trip_anomaly(
            repo,
            account=account,
            trip=trip,
            today=today,
            now=now,
            agent_id=agent_id,
        )
        raise Forbidden(
            f"本单命中异常规则 {trip.rule}（{trip.count} / 阈值 {trip.threshold}），"
            "当日买入已暂停，需人工解除",
            code=CODE_ANOMALY_PAUSE,
            detail={
                **trip.to_payload(),
                "breaker_id": saved.id,
                "resume": "POST /api/v1/admin/risk/breakers/{id}/clear",
            },
        )
    positions = await repo.list_positions(account_id)
    snapshot = equity_snapshot(account.cash, positions)
    if snapshot.unpriced:
        raise Conflict(
            f"持仓估值缺失（{','.join(snapshot.unpriced)} 无最新价），"
            "无法判断仓位是否越权，已拦截本单",
            code=CODE_UNPRICED,
            detail={"codes": list(snapshot.unpriced)},
        )
    if snapshot.equity <= 0:
        raise Conflict(
            f"账户权益 {snapshot.equity} 非正，无法判断仓位",
            code=CODE_EQUITY_INVALID,
            detail={"equity": str(snapshot.equity)},
        )
    breaker = await active_breaker(repo, account_id, today)
    if breaker is not None:
        raise Forbidden(
            f"当日已熔断（亏损 {breaker.loss_pct:.2%}，上限 "
            f"{breaker.limit_pct:.2%}），只能平仓不能开新仓；需人工解除",
            code=CODE_DAILY_LOSS_BREAKER,
            detail={
                "breaker_id": breaker.id,
                "account_id": account_id,
                "account_name": account.name,
                "loss_pct": str(breaker.loss_pct),
                "limit_pct": str(breaker.limit_pct),
                "day": today.isoformat(),
                "resume": f"POST /api/v1/my/accounts/{account_id}/breaker/clear",
                "triggered_at": (
                    to_beijing_iso(breaker.triggered_at)
                    if breaker.triggered_at
                    else None
                ),
            },
        )
    await ensure_day_start_equity(repo, account, equity=snapshot.equity, today=today)
    position = await repo.get_position(account_id, code)
    violation = await check_agent_rules(
        repo,
        agent_id=agent_id,
        side=Side.BUY,
        code=code,
        price=price,
        qty=qty,
        market_price=quote.price,
        limit_up=quote.limit_up,
        position=position,
        equity=snapshot.equity,
        today=today,
        account_id=account_id,
        limit_up_history=limit_up_history,
        now=now,
    )
    if violation is not None:
        raise Forbidden(violation.message, code=violation.code, detail=violation.to_detail())
    # 笔数按「已入队」算：当日 00:00 之后入库的委托，不分状态（拒单不入库故天然不计）。
    # replace 的调用点把「本次改单」当新增 1 笔：这里拿到的是本次之前的计数，
    # check_mandate 内部 +1；agent 自设规则内部也是「已达上限才拒」口径。
    orders_today = await repo.count_orders_since(account_id, combine_cn(today, time.min))
    violations = check_mandate(
        limits,
        side=Side.BUY,
        code=code,
        order_amount=amount,
        positions=positions,
        snapshot=snapshot,
        day_start_equity=account.day_start_equity,
        orders_today=orders_today,
    )
    if violations:
        if any(v.code == CODE_DAILY_LOSS for v in violations):
            await trip_daily_loss(
                repo,
                account=account,
                snapshot=snapshot,
                limits=limits,
                today=today,
                now=now,
                agent_id=agent_id,
                note="下单触发",
            )
        first = violations[0]
        raise Forbidden(
            first.message,
            code=first.code,
            detail={
                **first.to_detail(),
                "mandate": limits.to_payload(),
                "violations": [v.code for v in violations],
            },
        )
    return await run_buy_preparation_checks(
        scene_memory,
        agent_id=agent_id,
        code=code,
        today=today,
        now=now,
        limit_up_history=limit_up_history,
        scope={"account": str(account_id)},
    )


class _IdempotencyReplayConflict(Conflict):
    """幂等键竞态/回读失败时的 409：与预检分支同口径，不写拒单事件与拒单审计。

    跨账户复用同一 key 在预检命中时（`try` 之外）直接抛 409、不落
    `trading.order_rejected`；竞态分支（`add_order` 撞唯一索引后回读）若抛普通
    `Conflict` 会被 `except DomainError` 当业务拒单再落一套事件/审计，同一错误
    因时序不同产生两种副作用足迹。这里用私有子类在 `except DomainError` 之前
    原样透传，保证两种时序一致。
    """


async def place_order(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    cmd: PlaceOrderCommand,
    *,
    principal_id: UUID | None = None,
    now: datetime | None = None,
    protection_health: Callable[[], dict] | None = None,
    limit_up_history: LimitUpHistoryPort | None = None,
    scene_memory: SceneMemoryPort | None = None,
    trial_guard: object | None = None,
    strategy_guard: object | None = None,
) -> ToolResult:
    now = now or now_cn()
    side = parse_side(cmd.side)
    code = normalize_code(cmd.code)
    today = trade_date_of(now)
    window = order_window(now)
    # 空白/纯空格幂等键等价于「未提供」：空串若落库会占用全局唯一键，之后所有
    # `idempotency_key=""` 的请求（含其它账户）都撞 `uq_oms_order_idempotency_key`。
    # API schema 的 validator 已归一；这里再兜一层，保证 MCP/内部调用同样安全。
    idempotency_key = (cmd.idempotency_key or "").strip() or None
    # 保护子单（§3.3）：只走市场/券商/账务事实闸门，跳过交易授权类闸门——
    # 否则 owner 关掉 autoexec 或收紧 mandate 会让已经承诺的止损失效。
    risk_trigger = cmd.origin == "risk_trigger"
    held = is_held(cmd) and not risk_trigger
    access_value = HELD_ACCESS if held else FULL_ACCESS
    account = await resolve_account(
        repo, settings, principal_id, agent_id=cmd.agent_id, account_id=cmd.account_id
    )
    assert account.id is not None  # 已落库账户；下面按非空 id 取锁/持仓
    # 归因：agent 下的单记 agent，脚本/未认证路径退回 principal
    actor_id = str(cmd.agent_id) if cmd.agent_id is not None else str(account.principal_id)

    if idempotency_key:
        existing = await repo.find_order_by_idempotency(idempotency_key)
        if existing is not None:
            # 幂等键全局唯一，但绝不能跨账户复用：撞到别人的单要拒，不能把
            # 别人的委托当成自己的「重复单」返回
            if existing.account_id != account.id:
                raise Conflict(
                    "idempotency_key 已被其他账户使用",
                    code="order.idempotency_conflict",
                )
            return ok(
                _order_fact(existing, account),
                evidence="idempotency_key 命中，返回原委托（未重复冻结）",
                as_of=existing.submitted_at,
                duplicate=True,
            )

    preparation: dict[str, object] | None = None
    try:
        # ---- 保护可用性闸门（§5.12 风险第 1 行）----
        # 放在身份/比赛/行情判定之前：引擎 stale 是平台自身故障，先拒可以避免
        # 在行情缺失时给出 quote.stale 这种误导性理由。只拦带 protect 的 BUY。
        if (
            protection_health is not None
            and cmd.protect is not None
            and side is Side.BUY
            and not risk_trigger
        ):
            _ensure_protection_available(protection_health())
        # ---- 角色闸门（item 111 / S2）：最外层，先于 kill switch/额度/行情判定 ----
        # 为什么在最外层：非交易角色「能不能下单」是**身份问题**，不是行情或资金问题；
        # 放在 any 一道行情检查之后，就会在行情缺失时返回 quote.stale 这种误导性理由。
        # 为什么 owner full 也拒：mandate/autoexec 是 owner 可放宽的策略闸，角色类型不是；
        # 一个研究角色被 owner 要求下单，正确做法是换角色，而不是让「研究角色」产生成交。
        # 为什么 sell / cancel 放行：本闸门的目标是「不让非交易角色开新仓」，不是
        # 「不让它处理已有持仓」——挡住平仓会造出裸仓，违背风控第一原则。
        # 为什么只对 BUY 取闸门（D4）：查不到角色的实现是 fail-closed 抛错，若对卖单
        # 也取，角色被删的 agent 连平仓都做不到；闸门语义本来就只约束开仓。
        if cmd.agent_id is not None and side is Side.BUY and not risk_trigger:
            gate = await repo.agent_role_gate(cmd.agent_id)
            if gate is not None and not gate.can_open:
                raise Forbidden(
                    f"角色「{gate.role}」（kind={gate.kind}）未开启交易，不能开仓；"
                    "平仓与撤单不受限",
                    code=CODE_ROLE_TRADING_DISABLED,
                    detail={
                        "role": gate.role,
                        "kind": gate.kind,
                        "trading_enabled": gate.trading_enabled,
                        "capabilities": list(gate.capabilities),
                        "side": str(side),
                        "hint": "换一个交易类角色，或让管理员在角色里开启交易",
                    },
                )
        # ---- 比赛账户闸门（item 361）：报名期/赛后锁定开仓，赛期内放行 ----
        # 与角色闸门同一定位：这是**账户所属比赛的赛期状态**，不是行情/资金问题，
        # 所以在任何行情判定之前拒，理由才不会被误报成 quote.stale。
        # 判据只有 `ensure_contest_trading_open` 一处；只拦 BUY（平仓永远放行），
        # 非比赛账户与卖单在该函数里直接返回。开赛解锁不需要额外动作：phase 按
        # start_date 推导，到日子自动 running。
        if not risk_trigger:
            await ensure_contest_trading_open(repo, account, side=side, today=today)
        # 全局紧急停止：事故态下不看行情、不算额度，直接拒（撤单不经过这里）
        # 保护子单同样被 kill_switch 拦（§3.3 闸门矩阵里唯一的全拦项）。
        await ensure_not_killed(repo)
        # 自动执行总开关（item 136）：平台唤醒（held）且 agent 没开 autoexec 时，
        # 连时段与 mandate 都不用看，直接拒；owner 指令（full）不拦。
        # 撤单不经过 place_order，因此「撤单永远放行」天然成立。
        if held and cmd.agent_id is not None:
            ensure_autoexec_allowed(
                enabled=await repo.agent_autoexec_enabled(cmd.agent_id),
                agent_id=cmd.agent_id,
                session_access=cmd.session_access,
                session_id=cmd.session_id,
            )
        if held:
            # 平台唤醒的会话：与 owner 直接指令同权挂单（含三张竞价窗口、午休排队、
            # 收盘竞价），只剩「非交易时段」这一道（item 478 二期 / item 480）。
            ensure_held_window(now)

        # ---- 统一交易窗口闸门（item 88 P1-3）----
        # 口径（docs/trading-rules-reference.md §1）：盘前（<09:15）、收盘（>=15:00）、
        # 非交易日不接受申报；午休（11:30–13:00）平台收单排队，13:00 起参与连续竞价；
        # 竞价窗口（09:15–09:30 / 14:57–15:00）收单，由竞价/连续撮合各自处理。
        # 位置在行情/风控判定之前：时段关着的时候，行情新不新鲜都不该给出「可下单」的错觉。
        # 保护子单（risk_trigger）同样受这道闸门约束——它是市场事实闸，不是授权闸。
        # `matcher_force_session` 是本地非交易时段演示开关（默认关）：开着时撮合都不看
        # 墙钟，下单也要一起放行，否则演示模式下委托根本进不来。
        if not settings.matcher_force_session and (
            not window.can_place or not is_trading_day(today)
        ):
            raise Conflict(
                f"当前时段不接受下单（{window.phase.value}）："
                "盘前 09:15 前、收盘 15:00 后与非交易日暂停申报；"
                "午休 11:30–13:00 收单排队，13:00 起参与连续竞价",
                code="order.session_closed",
                detail={
                    "phase": window.phase.value,
                    "trade_date": today.isoformat(),
                    "as_of": now.isoformat(),
                },
            )

        if cmd.qty <= 0:
            raise InvalidArgument("申报数量必须为正", code="risk.bad_qty")
        if cmd.price <= 0:
            raise InvalidArgument("限价必须为正", code="risk.bad_price")
        price = money(cmd.price)

        security = await repo.security(code)
        if security is None:
            raise NotFound(f"证券不存在: {code}", code="stock.not_found")

        # 保护子单：与 `_fire` 的认领、撮合、撤单、清算同序，在锁持仓行之前先拿
        # 账户 advisory（评审 324F-4B7Q）。子单是自动化平仓，拿不到按账户忙碌拒绝，
        # `_fire` 按可重试拒因把腿退回 armed，下一轮再来；不在这里等行锁。
        if cmd.parent_trigger_id is not None and not await repo.try_lock_account(
            account.id
        ):
            raise Conflict(
                "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
            )

        # 锁序不变量：持仓行锁只出现在 SELL，且是该路径唯一的行锁；BUY 在取账户
        # 咨询锁 / 账户行之前**不得**持有持仓行锁。撮合与清算按「advisory → 账户行 →
        # 持仓行」加锁，这里反着来就是 ABBA（roadmap #20④，真库实测 40P01）。
        #
        # BUY 给 `check_agent_rules` 的持仓输入也不能在这里读（评审 P2-1）：锁前读到
        # 的是并发成交提交之前的快照，可能放过「实际已超仓位上限」的加仓单（review
        # 实测 70% 真实仓位被 50% 上限放过）。真正可用的读点在拿到 advisory 之后——
        # 那时撮合/清算/撤单都被同一把锁挡着，读到的是规则判定时点的仓位。该读只读
        # 不锁：BUY 不改这一行，加锁只会把反向边加回来。
        position: Position | None = None
        if side is Side.SELL:
            position = await repo.get_position(account.id, code, for_update=True)
            holding = position.qty_total if position else 0
            valid, reason = validate_sell_qty(code, cmd.qty, holding)
        else:
            valid, reason = validate_buy_qty(code, cmd.qty)
        if not valid:
            raise InvalidArgument(reason or "申报数量不合法", code="risk.bad_qty")

        auction = window.opening_auction and not risk_trigger
        quote, book_gap, age = await _quote_and_band_check(
            market,
            settings,
            code=code,
            side=side,
            price=price,
            now=now,
            auction=auction,
            window=window,
        )

        # ---- protect 静态校验（§5.2）：必须在任何持久化之前 ----
        # 拒单路径（`except DomainError`）要 commit 拒单事件/审计；若 protect 校验
        # 发生在 `add_order` / 冻结之后，这次 commit 会把已入队订单和冻结一起提交
        # （item 85 P0-1）。入队拿到 order.id 后再用同一份 spec 构造触发单。
        protection_spec = None
        if cmd.protect is not None:
            if not settings.protection_enabled:
                raise InvalidArgument(
                    "服务端保护（protect）当前已关闭，请用 protect=null 或联系管理员",
                    code="trigger.disabled",
                )
            protection_spec = validate_protect(
                cmd.protect, side=side, qty=cmd.qty, current_price=quote.price
            )

        # ---- 资金 / 持仓 ----
        amount = money(price * cmd.qty)
        est_fee = calc_fee(Side.BUY, amount).total if side is Side.BUY else Decimal("0.00")
        if side is Side.BUY:
            # 账户行锁 + 锁内重读（item 85 P0-2）：resolve_account 读到的对象在
            # 入队/冻结之前可能已被撮合成交或出入金改过；不重读就会拿陈旧现金做
            # 校验并把整行写回去，抹掉并发提交的变更。advisory 锁与 matcher 同序
            # （先 advisory 后行锁），try 失败按账户忙碌处理。
            if not await repo.try_lock_account(account.id):
                raise Conflict(
                    "账户正在记账（撮合结算中），请稍后重试", code="account.busy"
                )
            fresh = await repo.get_account_for_update(account.id)
            if fresh is None:
                raise NotFound("账户不存在", code="account.not_found")
            account = fresh
            assert account.id is not None
            # 规则输入用 advisory 之后的持仓读（评审 P2-1）：此时同一把 advisory
            # 挡住了撮合/清算/撤单，读到的是判定时点的仓位；锁前读可能过期。
            position = await repo.get_position(account.id, code)
            required = money(amount + est_fee)
            if account.available_cash < required:
                raise Conflict(
                    f"可用资金不足：需要 {required}（含预估费 {est_fee}），"
                    f"可用 {account.available_cash}",
                    code="risk.insufficient_cash",
                    detail={
                        "required": str(required),
                        "available": str(account.available_cash),
                        "est_fee": str(est_fee),
                    },
                )
        else:
            sellable = position.sellable_qty if position else 0
            if cmd.qty > sellable:
                raise Conflict(
                    f"可卖数量不足：申报 {cmd.qty} 股，可卖 {sellable} 股"
                    "（T+1：当天买入的股票次日才能卖）",
                    code="risk.insufficient_position",
                    detail={"qty": cmd.qty, "sellable": sellable},
                )
            # agent 自设规则里只有 `min_sell_amount` 作用于 SELL（其余全部只拦 BUY）；
            # 保护子单（止盈止损自动平仓）跳过规则闸门，避免自设下限把风控腿锁死。
            if not risk_trigger:
                violation = await check_agent_rules(
                    repo,
                    agent_id=cmd.agent_id,
                    side=Side.SELL,
                    code=code,
                    price=price,
                    qty=cmd.qty,
                    market_price=quote.price,
                    limit_up=quote.limit_up,
                    position=position,
                    today=today,
                    account_id=account.id,
                    now=now,
                )
                if violation is not None:
                    raise Forbidden(
                        violation.message, code=violation.code, detail=violation.to_detail()
                    )

        if side is Side.BUY and not risk_trigger:
            preparation = await _buy_risk_gates(
                repo,
                account=account,
                agent_id=cmd.agent_id,
                code=code,
                price=price,
                qty=cmd.qty,
                amount=amount,
                quote=quote,
                today=today,
                now=now,
                limit_up_history=limit_up_history,
                scene_memory=scene_memory,
            )
            if preparation is not None and (
                preparation.get("checks") or preparation.get("error")
            ):
                await _audit(
                    repo,
                    action="memory.prepare_check",
                    result="success",
                    actor_id=actor_id,
                    subject_type="preparation",
                    subject_id=code,
                    detail={
                        "scene": "buy",
                        "automatic": True,
                        "trigger": "buy",
                        "account_id": str(account.id),
                        "agent_id": str(cmd.agent_id) if cmd.agent_id else None,
                        "code": code,
                        "preparation": preparation,
                    },
                )

        # 试验预算边界（item 635）：叠加在已有硬风控之后，仅约束挂用预算的单；
        # 拒单走下面统一 DomainError 路径（拒单事件 + 审计 + 回滚），不削弱原风控。
        trial_attribution = await _authorize_trial(
            trial_guard,
            account_id=account.id,
            agent_id=cmd.agent_id,
            side=side,
            code=code,
            amount=amount,
            est_fee=est_fee,
            trial_budget_id=cmd.trial_budget_id,
            playbook_key=cmd.playbook_key,
            playbook_version=cmd.playbook_version,
            now=now,
            account=account,
        )

        # 策略执行守卫（item 641 S3）：仅 BUY 校验版本 active/归属齐全；SELL/保护腿放行。
        strategy_attribution = await _authorize_strategy(
            strategy_guard,
            account_id=account.id,
            agent_id=cmd.agent_id,
            side=side,
            code=code,
            strategy_rule_id=cmd.strategy_rule_id,
            strategy_version_id=cmd.strategy_version_id,
            strategy_signal_id=cmd.strategy_signal_id,
            now=now,
            account=account,
        )

        # ---- 入队 + 冻结（冻结按限价算，成交按实际价算） ----
        order = Order(
            account_id=account.id,
            agent_id=cmd.agent_id,
            code=code,
            side=side,
            price=price,
            qty=cmd.qty,
            est_fee=est_fee,
            reason=cmd.reason,
            idempotency_key=idempotency_key,
            submitted_at=now,
            origin=cmd.origin,
            parent_trigger_id=cmd.parent_trigger_id,
            priority=cmd.priority,
            # 09:15–09:30 的普通委托先进竞价池，09:25 统一按开盘价撮合，
            # 未成交余量 09:30 转连续竞价（D1=B 平台暂存口径）。
            auction_pending=auction,
            trial_budget_id=trial_attribution.get("trial_budget_id"),
            playbook_key=trial_attribution.get("playbook_key"),
            playbook_version=trial_attribution.get("playbook_version"),
            strategy_rule_id=strategy_attribution.get("strategy_rule_id"),
            strategy_version_id=strategy_attribution.get("strategy_version_id"),
            strategy_signal_id=strategy_attribution.get("strategy_signal_id"),
        )
        try:
            order = await repo.add_order(order)
        except DuplicateOrderIdempotencyError:
            # 并发同键（数据一致性 P2-3）：两路都过了预检，另一路先提交成功；
            # repository 已回滚本事务（冻结/审计等副作用未落库）。回读原单并按
            # 「预检命中」的同一语义返回 200，不重复副作用。
            if not idempotency_key:
                raise
            existing = await repo.find_order_by_idempotency(idempotency_key)
            if existing is None:
                # 23505 后原单被并发迁走（如 replace_order 改单换 key）或已不可见：
                # 不能把非 DomainError 漏成 500，也不当作业务拒单写事件/审计。
                raise _IdempotencyReplayConflict(
                    "幂等键冲突但回读不到原委托，请重试或换一个 key",
                    code="order.idempotency_conflict",
                ) from None
            if existing.account_id != account.id:
                raise _IdempotencyReplayConflict(
                    "idempotency_key 已被其他账户使用",
                    code="order.idempotency_conflict",
                ) from None
            return ok(
                _order_fact(existing, account),
                evidence="idempotency_key 命中，返回原委托（未重复冻结）",
                as_of=existing.submitted_at,
                duplicate=True,
            )

        if side is Side.BUY:
            account.frozen_cash = money(account.frozen_cash + amount + est_fee)
            account.sync_withdrawable()
            await repo.save_account(account)
        else:
            assert position is not None
            position.frozen_qty += cmd.qty
            await repo.save_position(position)

        # ---- OCO 绑定（§5.2）：与父单同一事务，状态 pending_fill 等成交激活 ----
        # 参数已在入队前校验（见上），这里只构造触发单；parent_order_id 需要 order.id。
        protection: dict | None = None
        if protection_spec is not None:
            triggers = build_protection_triggers(order, protection_spec, now=now)
            stored = [await repo.add_trigger(trigger) for trigger in triggers]
            protection = protection_summary(stored)

        await _audit(
            repo,
            action="place_order",
            result="success",
            actor_id=actor_id,
            subject_type="order",
            subject_id=str(order.id),
            detail={
                "code": code,
                "side": str(side),
                "price": str(price),
                "qty": cmd.qty,
                "est_fee": str(est_fee),
                "frozen_cash": str(account.frozen_cash),
                # 来源标记：held = 平台唤醒后自己下的；full = owner 指令。
                # 只用于事后复盘/归因，不再参与任何额度计算（item 480）。
                ORDER_ACCESS_KEY: access_value,
                "session_id": cmd.session_id,
                "preparation": preparation,
            },
        )
        await repo.commit()

        evidence = (
            f"已入队（未成交）：matcher 每 {settings.matcher_interval_seconds:g}s 扫队列，"
            f"盘口年龄>{settings.matcher_book_max_age_seconds:g}s 不撮"
        )
        if book_gap:
            evidence += f"；{book_gap}，价格笼子按最新价兜底"
        if window.is_queued:
            # 排队阶段的参考价必然落后墙钟（行情源停在上一段竞价），把年龄透出，
            # 让 agent 知道涨跌停/笼子是按哪个时点的行情算的。
            evidence += (
                f"；{window.phase.value} 排队单：参考价用最近可得行情"
                f"（as_of={quote.as_of.isoformat()}，age≈{age:.0f}s）"
            )
        fact_extra: dict[str, object] = {
            "quote": _quote_payload(quote),
            "gaps": [book_gap] if book_gap else [],
            "protection": protection,
        }
        if preparation is not None:
            fact_extra["preparation"] = preparation
        return ok(
            _order_fact(order, account, **fact_extra),
            evidence=evidence,
            as_of=quote.as_of,
        )

    except _IdempotencyReplayConflict:
        # 与预检分支口径一致：跨账户/回读失败是 409 冲突，不是业务拒单，不落
        # `trading.order_rejected` 事件与 rejected 审计。repository 已回滚事务。
        raise
    except DomainError as exc:
        if exc.code == "account.busy":
            # 内部锁竞争不是业务拒单（评审 324F-2R6X）：不投
            # `trading.order_rejected`、不写拒绝审计，否则保护子单每撞一次撮合/
            # 清算的 advisory，事件流里就多一条假拒单，`_fire` 还会把它当可重试
            # 拒因消耗 `retry_count`（连续 4 次纯锁竞争即可把腿打成 rejected）。
            # 回滚半开事务后原样抛出，调用方（`_fire` / MCP）按可重试处理。
            await repo.rollback()
            raise
        # 拒单也进事件流：agent 不该靠轮询才知道自己被打回（P1，dedupe 见 rejected_event）
        await repo.emit(
            rejected_event(
                account_id=account.id,
                agent_id=cmd.agent_id,
                code=code,
                side=str(side),
                price=cmd.price,
                qty=cmd.qty,
                reason_code=exc.code or "error.unknown",
                message=exc.message,
                as_of=now,
                detail=exc.detail,
                # 执行链 §8.3：保护子单被拒时，agent 要能把 order_rejected 与
                # order_triggered(child_status="rejected") 关联起来。
                origin=cmd.origin,
                trigger_id=cmd.parent_trigger_id,
            )
        )
        await _audit(
            repo,
            action="place_order",
            result="rejected",
            actor_id=actor_id,
            subject_type="stock",
            subject_id=code,
            detail={
                "code": code,
                "side": str(side),
                "price": str(cmd.price),
                "qty": cmd.qty,
                "error": exc.code,
                "message": exc.message,
                # 拒单分层：市场不接(market) / 券商不接(broker) / 平台不授权(platform)
                "scope": scope_of(exc.code).value,
                ORDER_ACCESS_KEY: access_value,
                "session_id": cmd.session_id,
                **(exc.detail or {}),
            },
        )
        await repo.commit()
        raise


def _quote_payload(quote: QuoteView) -> dict:
    return {
        "code": quote.code,
        "name": quote.name,
        "price": quote.price,
        "prev_close": quote.prev_close,
        "limit_up": quote.limit_up,
        "limit_down": quote.limit_down,
        "as_of": quote.as_of,
    }


#: 改单撤旧的原因码（设计 §7.1）
REPLACE_CANCEL_REASON = "replace"
#: 批量撤单原因码（execution-chain S3）
CANCEL_ALL_REASON = "cancel_all"
#: 批量撤单单次上限：避免长事务锁账户；超出返回 partial/next_cursor（§7.2）
CANCEL_ALL_MAX = 200
#: 保护单里已终结的状态：改单 re-parent 时不动它们
_TERMINAL_TRIGGER_STATUSES = frozenset(
    {
        TriggerStatus.FILLED,
        TriggerStatus.CANCELLED,
        TriggerStatus.EXPIRED,
        TriggerStatus.REJECTED,
    }
)


async def cancel_order_locked(
    repo: TradingRepository,
    order: Order,
    account: Account,
    *,
    now: datetime,
    row_reason: str | None = None,
    event_reason: str | None = None,
    replaced_by_order_id: int | None = None,
    protection_enabled: bool = False,
    save_account_row: bool = False,
) -> int:
    """对**已锁定**的在途委托执行撤单账务（单笔撤单 / 批量撤 / 收口共用）。

    解冻 → 终态 → 事件 → 保护联动。调用方负责：账户 advisory + 订单行锁 + 状态复检，
    并在同一事务里提交；买单对 `account.frozen_cash` 的修改留在传入的账户对象上，
    `save_account_row=True` 时立即落库，否则由调用方统一 `save_account`。卖单持仓
    用 `get_position(for_update=True)`（同事务多张卖单依赖身份映射累计扣减）。
    """
    remaining = order.remaining_qty
    if order.side is Side.BUY:
        unfreeze = order.frozen_remaining()
        account.frozen_cash = money(max(Decimal("0.00"), account.frozen_cash - unfreeze))
        account.sync_withdrawable()
        if save_account_row:
            await repo.save_account(account)
    else:
        position = await repo.get_position(account.id, order.code, for_update=True)
        if position is not None:
            position.frozen_qty = max(0, position.frozen_qty - remaining)
            await repo.save_position(position)

    order.enter_terminal(OrderStatus.CANCELLED, at=now)
    if row_reason is not None:
        order.reason = row_reason
    await repo.save_order(order)
    event = order_event(
        order,
        as_of=now,
        reason=event_reason,
        replaced_by_order_id=replaced_by_order_id,
    )
    if event is not None:
        await repo.emit(event)

    # ---- 保护联动（§5.7，与撤单同一事务） ----
    if protection_enabled:
        if order.side is Side.BUY:
            # 撤未成交/部分成交的买单：只取消还没激活的保护腿，已 armed 的保持不动
            await on_parent_terminal(repo, order, now=now, reason="parent_cancelled")
        else:
            child = await repo.get_trigger_by_child_order(order.id) if order.id else None
            if child is not None:
                # 撤的是保护子单：回 armed 等下一轮重试（或累计失败后 rejected）
                await on_child_terminal(repo, child, order, now=now)
    return remaining


async def _reparent_protection_triggers(
    repo: TradingRepository,
    old_order: Order,
    new_order: Order,
    *,
    now: datetime,
) -> None:
    """把旧买单上的存活保护腿迁到改单后的新买单，并按新数量缩减（§7.1）。

    现有机制没有 `pending_fill` 表/列：绑定期保护腿是 `oms_order_trigger.status =
    pending_fill` 且 `parent_order_id=旧单`；部分成交后同一批腿会转 `armed` 并按
    `reserved_qty = min(qty, filled_qty)` 逻辑预留。因此 re-parent 必须覆盖全部
    未终结的腿（pending_fill + armed/paused/child_live），否则新单后续成交时
    `on_buy_fill` 查 `list_triggers_by_parent_order(new.id)` 会漏掉这些腿。
    """
    if old_order.id is None or new_order.id is None:
        return
    for trigger in await repo.list_triggers_by_parent_order(old_order.id):
        if trigger.status in _TERMINAL_TRIGGER_STATUSES:
            continue
        # 保护数量只放大到「原本就覆盖整张买单」的腿：用户显式设了更小保护量的
        # 部分保护不因改单变相加大；已被上一次改单缩小的腿也会按当前旧单 qty
        # 重新对齐（其 qty == old_order.qty 时继续跟随放大）。
        if new_order.qty > old_order.qty and trigger.qty >= old_order.qty:
            target_qty = new_order.qty
        else:
            target_qty = min(trigger.qty, new_order.qty)
        shrunk_qty = target_qty
        shrunk_reserved = min(trigger.reserved_qty, shrunk_qty)
        fresh = dataclass_replace(
            trigger,
            parent_order_id=new_order.id,
            qty=shrunk_qty,
            reserved_qty=shrunk_reserved,
            updated_at=now,
        )
        await repo.save_trigger(fresh)


@dataclass(frozen=True, slots=True)
class ReplaceOrderCommand:
    """改单入参（`order_replace` / `PUT /order/{order_id}`）。"""

    order_id: int
    price: Decimal
    qty: int
    reason: str = ""
    account_id: UUID | None = None
    session_access: str = FULL_ACCESS
    session_id: str | None = None


async def replace_order(
    repo: TradingRepository,
    market: MarketReadPort,
    settings: Settings,
    order_id: int | ReplaceOrderCommand | None = None,
    price: Decimal | int | str | None = None,
    qty: int | None = None,
    *,
    command: ReplaceOrderCommand | None = None,
    reason: str = "",
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    session_access: str = FULL_ACCESS,
    session_id: str | None = None,
    now: datetime | None = None,
    limit_up_history: LimitUpHistoryPort | None = None,
    scene_memory: SceneMemoryPort | None = None,
    trial_guard: object | None = None,
    strategy_guard: object | None = None,
) -> ToolResult:
    """改单：单事务原子「撤旧 + 建新」（执行链 §7.1）。

    - 旧单必须是在途（submitted/partial）且不是 trigger 子单；新单继承
      `filled_qty/filled_amount`（累计成交不丢），`origin="replace"`、
      `replaces_order_id=旧单`，旧单 `cancelled reason="replace"` 且
      `replaced_by_order_id=新单`；
    - 新单视为新委托：`submitted_at=now`、队列字段全空（时间优先丢失），
      新单不发 `submitted` 事件；旧单发 `trading.order_cancelled`（payload 带
      `replaced_by_order_id`）；
    - 冻结按差额调整（`buy_replace_frozen_delta` / `sell_replace_frozen_qty_delta`），
      任一校验失败/异常整笔回滚：旧单、账户、持仓、保护单、事件零副作用；
    - 买单的保护腿（pending_fill + 已激活的 armed/paused/child_live）re-parent 到
      新单，新数量更小时按新量缩减 `qty/reserved_qty`。
    """
    if isinstance(order_id, ReplaceOrderCommand):
        command = order_id
        order_id = command.order_id
    if command is not None:
        if order_id is None:
            order_id = command.order_id
        if price is None:
            price = command.price
        if qty is None:
            qty = command.qty
        if not reason:
            reason = command.reason
        if account_id is None:
            account_id = command.account_id
        if command.session_access:
            session_access = command.session_access
        if command.session_id:
            session_id = command.session_id
    if order_id is None or price is None or qty is None:
        raise InvalidArgument("改单需要 order_id、price 与 qty", code="order.replace_invalid")

    now = now or now_cn()
    price_dec = price if isinstance(price, Decimal) else Decimal(str(price))
    if qty <= 0:
        raise InvalidArgument("申报数量必须为正", code="risk.bad_qty")
    if price_dec <= 0:
        raise InvalidArgument("限价必须为正", code="risk.bad_price")

    existing = await repo.get_order(order_id)
    if existing is None:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    if account_id is not None and existing.account_id != account_id:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    if not await can_access_account(
        repo, existing.account_id, principal_id=principal_id, agent_id=agent_id
    ):
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    account = await repo.get_account(existing.account_id)
    if account is None or account.archived:
        raise NotFound("账户不存在", code="account.not_found")
    assert account.id is not None
    actor_id = str(agent_id) if agent_id is not None else str(account.principal_id)

    if existing.parent_trigger_id is not None:
        raise Conflict(
            "保护子单由触发引擎管理，不可改单；请撤保护单后重新绑定",
            code="order.trigger_child_immutable",
            detail={
                "order_id": existing.id,
                "parent_trigger_id": existing.parent_trigger_id,
            },
        )
    if existing.status is OrderStatus.FILLED:
        raise Conflict("委托已全部成交，无法改单", code="order.already_filled")
    if not existing.status.is_open:
        raise Conflict(
            "委托状态已变化，无法改单",
            code="order.state_changed",
            detail={"order_id": existing.id, "status": str(existing.status)},
        )
    if qty < existing.filled_qty:
        raise Conflict(
            f"改单数量 {qty} 小于已成交数量 {existing.filled_qty}，不能改到低于已成交",
            code="order.qty_below_filled",
            detail={
                "order_id": existing.id,
                "qty": qty,
                "filled_qty": existing.filled_qty,
                "min_qty": existing.filled_qty,
            },
        )

    side = existing.side
    code = existing.code
    price_dec = money(price_dec)
    today = trade_date_of(now)
    window = order_window(now)

    # ---- 时段闸门：改单同时是撤单（旧单）和新委托（新单），两侧窗口都要满足 ----
    if not settings.matcher_force_session and not is_trading_day(today):
        raise Conflict(
            "非交易日不接受改单",
            code="order.cancel_closed",
            detail={
                "phase": window.phase.value,
                "trade_date": today.isoformat(),
                "as_of": now.isoformat(),
            },
        )
    if window.open_cancel_locked:
        raise Conflict(
            "09:20–09:25 为开盘集合竞价撤单锁定期，交易所不接受撤单/改单",
            code="order.auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if window.close_cancel_locked:
        raise Conflict(
            "14:57–15:00 为收盘集合竞价，交易所不接受撤单/改单",
            code="order.closing_auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if not settings.matcher_force_session and not window.can_cancel:
        raise Conflict(
            "当前时段不接受改单：盘前 09:15 前、收盘 15:00 后暂停受理；"
            "午休 11:30–13:00 可改单（立即生效）",
            code="order.cancel_closed",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if not settings.matcher_force_session and not window.can_place:
        raise Conflict(
            "当前时段不接受新委托（改单）：盘前 09:15 前、收盘 15:00 后与非交易日暂停申报",
            code="order.session_closed",
            detail={
                "phase": window.phase.value,
                "trade_date": today.isoformat(),
                "as_of": now.isoformat(),
            },
        )

    # ---- 授权类闸门（与 place_order 同口径，§3.3 replace 列） ----
    if agent_id is not None and side is Side.BUY:
        gate = await repo.agent_role_gate(agent_id)
        if gate is not None and not gate.can_open:
            raise Forbidden(
                f"角色「{gate.role}」（kind={gate.kind}）未开启交易，不能开仓；"
                "平仓与撤单不受限",
                code=CODE_ROLE_TRADING_DISABLED,
                detail={
                    "role": gate.role,
                    "kind": gate.kind,
                    "trading_enabled": gate.trading_enabled,
                    "capabilities": list(gate.capabilities),
                    "side": str(side),
                    "hint": "换一个交易类角色，或让管理员在角色里开启交易",
                },
            )
    await ensure_contest_trading_open(repo, account, side=side, today=today)
    await ensure_not_killed(repo)
    held = session_access.strip().lower() == HELD_ACCESS
    if held and agent_id is not None:
        ensure_autoexec_allowed(
            enabled=await repo.agent_autoexec_enabled(agent_id),
            agent_id=agent_id,
            session_access=session_access,
            session_id=session_id,
        )
        ensure_held_window(now)

    security = await repo.security(code)
    if security is None:
        raise NotFound(f"证券不存在: {code}", code="stock.not_found")

    if side is Side.BUY:
        valid, reason_msg = validate_buy_qty(code, qty)
        if not valid:
            raise InvalidArgument(reason_msg or "申报数量不合法", code="risk.bad_qty")

    auction = window.opening_auction
    quote, book_gap, age = await _quote_and_band_check(
        market,
        settings,
        code=code,
        side=side,
        price=price_dec,
        now=now,
        auction=auction,
        window=window,
    )

    mutated = False
    preparation: dict[str, object] | None = None
    try:
        if not await repo.try_lock_account(account.id):
            raise Conflict("账户正在记账，请稍后重试", code="account.busy")
        order = await repo.get_order_for_update(order_id)
        if order is None:
            raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
        if order.account_id != account.id:
            raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
        if order.parent_trigger_id is not None:
            raise Conflict(
                "保护子单由触发引擎管理，不可改单；请撤保护单后重新绑定",
                code="order.trigger_child_immutable",
                detail={
                    "order_id": order.id,
                    "parent_trigger_id": order.parent_trigger_id,
                },
            )
        if order.status is OrderStatus.FILLED:
            raise Conflict("委托已全部成交，无法改单", code="order.already_filled")
        if not order.status.is_open:
            raise Conflict(
                "委托状态已变化，无法改单",
                code="order.state_changed",
                detail={"order_id": order.id, "status": str(order.status)},
            )
        if qty < order.filled_qty:
            raise Conflict(
                f"改单数量 {qty} 小于已成交数量 {order.filled_qty}，不能改到低于已成交",
                code="order.qty_below_filled",
                detail={
                    "order_id": order.id,
                    "qty": qty,
                    "filled_qty": order.filled_qty,
                    "min_qty": order.filled_qty,
                },
            )

        fresh_account = await repo.get_account_for_update(account.id)
        if fresh_account is None or fresh_account.archived:
            raise NotFound("账户不存在", code="account.not_found")
        account = fresh_account
        assert account.id is not None

        position: Position | None = None
        new_est_fee = Decimal("0.00")
        old_frozen_remaining: Decimal | int
        new_remaining = qty - order.filled_qty
        if side is Side.BUY:
            new_amount = money(price_dec * qty)
            new_est_fee = calc_fee(Side.BUY, new_amount).total
            old_frozen_remaining = order.frozen_remaining()
        else:
            position = await repo.get_position(account.id, code, for_update=True)
            if position is None:
                raise Conflict(
                    f"持仓不存在：改卖单 {code} 时找不到持仓，不能改到无仓位的卖单",
                    code="position.not_found",
                    detail={"order_id": order.id, "code": code},
                )
            old_remaining = order.remaining_qty
            sellable = position.sellable_qty
            max_new_remaining = sellable + old_remaining
            if new_remaining > max_new_remaining:
                raise Conflict(
                    f"可卖数量不足：改单后剩余 {new_remaining} 股，"
                    f"可卖 {max_new_remaining} 股（含原单未成交 {old_remaining} 股）",
                    code="risk.insufficient_position",
                    detail={
                        "qty": new_remaining,
                        "sellable": max_new_remaining,
                        "old_remaining": old_remaining,
                        "filled_qty": order.filled_qty,
                    },
                )
            # 申报单位只约束「本次新提交的剩余量」：旧单已成交部分不再申报。
            # 放在可卖数量检查之后：超仓优先报 insufficient_position（更具体），
            # 走到这里时 new_remaining 必然 <= position.qty_total。
            if new_remaining > 0:
                valid, reason_msg = validate_sell_qty(
                    code, new_remaining, position.qty_total
                )
                if not valid:
                    raise InvalidArgument(
                        reason_msg or "申报数量不合法", code="risk.bad_qty"
                    )
            old_frozen_remaining = old_remaining

        # 冻结差额统一走纯函数分发（买=元、卖=股）；replace_delta 是唯一入口。
        delta = replace_delta(
            side,
            old_price=order.price,
            old_qty=order.qty,
            old_filled_qty=order.filled_qty,
            old_est_fee=order.est_fee,
            new_price=price_dec,
            new_qty=qty,
            new_est_fee=new_est_fee,
        )
        if side is Side.BUY and delta > 0 and account.available_cash < delta:
            raise Conflict(
                f"可用资金不足：改单需要额外冻结 {delta}（含预估费 {new_est_fee}），"
                f"可用 {account.available_cash}",
                code="risk.insufficient_cash",
                detail={
                    "required": str(delta),
                    "available": str(account.available_cash),
                    "est_fee": str(new_est_fee),
                    "frozen_delta": str(delta),
                },
            )

        # ---- 平台授权/风控闸门：与 place_order 共用同一实现 ----
        # 改单等价于「撤旧 + 新下一笔」：按新单口径（new_price × (new_qty −
        # filled_qty)）过 mandate / 异常暂停 / 日亏损熔断 / 账户规则 / agent
        # 自设规则 / 笔数。放在锁内、持久化之前，拒单时旧单与账务零副作用。
        # 买单不再区分「加仓还是减仓」：减量/降价同样过闸，口径与 place_order
        # 一致（design §7.8 已显式记录这一取舍）。
        # 例外——`new_remaining == 0`（改量到已成交量）不进买入闸门：这等于
        # 「只取消剩余敞口」，是收口动作而非新增敞口，不存在可被 min_order_amount /
        # buy_time_window 约束的「新买的部分」；下方状态机已备好按 FILLED 收口，
        # 拦它只会逼用户改走撤单（语义自相矛盾）。剩余 >0 仍全量过闸。
        if side is Side.BUY and new_remaining > 0:
            preparation = await _buy_risk_gates(
                repo,
                account=account,
                # 新单仍归属原委托的 agent：授权/日频按「这笔单是谁的」判。
                agent_id=order.agent_id,
                code=code,
                price=price_dec,
                qty=new_remaining,
                amount=money(price_dec * new_remaining),
                quote=quote,
                today=today,
                now=now,
                limit_up_history=limit_up_history,
                scene_memory=scene_memory,
            )
            if preparation is not None and (
                preparation.get("checks") or preparation.get("error")
            ):
                await _audit(
                    repo,
                    action="memory.prepare_check",
                    result="success",
                    actor_id=actor_id,
                    subject_type="preparation",
                    subject_id=code,
                    detail={
                        "scene": "buy",
                        "automatic": True,
                        "trigger": "buy",
                        "account_id": str(account.id),
                        "agent_id": str(order.agent_id) if order.agent_id else None,
                        "code": code,
                        "preparation": preparation,
                    },
                )
        elif new_remaining > 0:
            # 改卖单只过 `min_sell_amount`（唯一的 SELL 规则）：按改后剩余数量 × 新限价判，
            # 与买单 `_buy_risk_gates` 的「本次新增/剩余敞口」口径一致；旧单已成交部分不再申报。
            violation = await check_agent_rules(
                repo,
                agent_id=order.agent_id,
                side=Side.SELL,
                code=code,
                price=price_dec,
                qty=new_remaining,
                market_price=quote.price,
                limit_up=quote.limit_up,
                position=position,
                today=today,
                account_id=account.id,
                now=now,
            )
            if violation is not None:
                raise Forbidden(
                    violation.message, code=violation.code, detail=violation.to_detail()
                )

        # 改单继承原单的试验归属并重新过预算边界（与新单同口径：超限整笔回滚，
        # 不产生半成品）。卖出改单仅校验归属，不因暂停/停用被拦。
        # `new_remaining == 0`（改量到已成交量）= 「只取消剩余敞口」的收口动作，
        # 没有新增买入敞口（A1 第 4 轮 P2-A/P2-B）：
        #  - 试验闸（item 635）与策略闸（item 641 S3）都走**零敞口旁路**——不进
        #    暂停/耗尽/限额判定，也不让守卫代撤在途买单：收口的撤单与解冻由本函数
        #    下方分支自己做，若进暂停分支会先被守卫撤单再抛 Conflict，纯收口请求
        #    反而被拒（旧行为）。守卫侧的跨单批量撤也已在同一轮收窄为「只撤本次请求
        #    对应的那条单」（`SqlTrialBudgetGuard.authorize_order` 的 `current_order`，
        #    见 `new_remaining > 0` 分支传参）。试验/策略归属原样随单透传；
        #  - **归属完整性闸保留**：策略归属三列要么全空（存量/手工无归因单，
        #    本来就没归因，透传不破坏行为）、要么全齐，只缺若干列仍按
        #    `strategy.guard_unavailable` 拒绝——零剩余旁路不是绕过 fail-closed
        #    契约的口子（口径与 `_authorize_strategy` 一致，见
        #    `tests/test_trading_replace_strategy_close_db.py` 与
        #    `tests/test_trading_replace_trial_close_db.py`）。
        # `new_remaining > 0` 仍完整过两道闸（fail-closed 语义不变）。
        if new_remaining == 0:
            strategy_attribution = _strategy_attribution_for_closeout(order)
            # 归属来源口径（A1 第 6 轮 P3-3）：正常出单/改单（`new_remaining > 0`）
            # 时试验归属由守卫按预算行**现值**组装（含非买单早返回分支，见
            # `SqlTrialBudgetGuard.authorize_order` 的 attribution）；零剩余收口
            # 不过预算校验、不重读预算行，透传的是**挂单时的订单快照**。收口不产生
            # 资金/敞口变化，成交归因本就应锚定下单那一刻所属的试验轮次——预算在
            # 挂单后被暂停/耗尽/停用时会带终态注记，现值回填反而会篡改历史归属，
            # 故取快照。口径详见 `docs/trial-budget.md` §3。
            trial_attribution = {
                "trial_budget_id": order.trial_budget_id,
                "playbook_key": order.playbook_key,
                "playbook_version": order.playbook_version,
            }
        else:
            trial_attribution = await _authorize_trial(
                trial_guard,
                account_id=account.id,
                agent_id=order.agent_id,
                side=side,
                code=code,
                amount=money(price_dec * new_remaining),
                est_fee=new_est_fee,
                trial_budget_id=order.trial_budget_id,
                playbook_key=order.playbook_key,
                playbook_version=order.playbook_version,
                now=now,
                account=account,
                current_order=order,
            )
            strategy_attribution = await _authorize_strategy(
                strategy_guard,
                account_id=account.id,
                agent_id=order.agent_id,
                side=side,
                code=code,
                strategy_rule_id=order.strategy_rule_id,
                strategy_version_id=order.strategy_version_id,
                strategy_signal_id=order.strategy_signal_id,
                now=now,
                account=account,
            )

        if order.filled_qty == qty:
            new_status = OrderStatus.FILLED
        elif order.filled_qty > 0:
            new_status = OrderStatus.PARTIAL
        else:
            new_status = OrderStatus.SUBMITTED
        new_order = Order(
            account_id=account.id,
            agent_id=order.agent_id,
            code=code,
            side=side,
            price=price_dec,
            qty=qty,
            filled_qty=order.filled_qty,
            filled_amount=order.filled_amount,
            est_fee=new_est_fee,
            status=new_status,
            reason=reason or order.reason,
            # 幂等键随单走：改单后 replay 原 key 命中的是新单，不是已撤旧单。
            idempotency_key=order.idempotency_key,
            submitted_at=now,
            origin="replace",
            parent_trigger_id=None,
            replaces_order_id=order.id,
            priority=100,
            auction_pending=(auction and new_status.is_open),
            trial_budget_id=trial_attribution.get("trial_budget_id"),
            playbook_key=trial_attribution.get("playbook_key"),
            playbook_version=trial_attribution.get("playbook_version"),
            strategy_rule_id=strategy_attribution.get("strategy_rule_id"),
            strategy_version_id=strategy_attribution.get("strategy_version_id"),
            strategy_signal_id=strategy_attribution.get("strategy_signal_id"),
        )
        if new_status is OrderStatus.FILLED:
            new_order.filled_at = order.filled_at or now

        # ---- 从这里开始落库：任何异常整笔回滚 ----
        mutated = True
        if order.idempotency_key is not None:
            # 唯一约束先腾位：旧单清空并 flush，新单再写同一个 key。
            order.idempotency_key = None
            await repo.save_order(order)
            await repo.flush()
        new_order = await repo.add_order(new_order)
        assert new_order.id is not None
        order.enter_terminal(OrderStatus.CANCELLED, at=now)
        order.reason = REPLACE_CANCEL_REASON
        order.replaced_by_order_id = new_order.id
        await repo.save_order(order)
        if side is Side.BUY:
            account.frozen_cash = money(
                max(Decimal("0.00"), account.frozen_cash + Decimal(delta))
            )
            account.sync_withdrawable()
            await repo.save_account(account)
        else:
            assert position is not None
            position.frozen_qty = max(0, position.frozen_qty + int(delta))
            await repo.save_position(position)

        if settings.protection_enabled and side is Side.BUY:
            await _reparent_protection_triggers(repo, order, new_order, now=now)

        event = order_event(
            order,
            as_of=now,
            reason=REPLACE_CANCEL_REASON,
            replaced_by_order_id=new_order.id,
        )
        if event is not None:
            await repo.emit(event)

        await _audit(
            repo,
            action="replace_order",
            result="success",
            actor_id=actor_id,
            subject_type="order",
            subject_id=str(new_order.id),
            detail={
                "old_order_id": order.id,
                "new_order_id": new_order.id,
                "code": code,
                "side": str(side),
                "old_price": str(order.price),
                "old_qty": order.qty,
                "price": str(price_dec),
                "qty": qty,
                "filled_qty": new_order.filled_qty,
                "filled_amount": str(new_order.filled_amount),
                "est_fee": str(new_est_fee),
                "frozen_delta": str(delta),
                "old_frozen_remaining": str(old_frozen_remaining),
                "cancelled_reason": REPLACE_CANCEL_REASON,
                "replaced_by_order_id": new_order.id,
                "reason": reason,
                "preparation": preparation,
            },
        )
        await repo.commit()
    except DuplicateOrderIdempotencyError:
        # 新契约：`add_order` 撞 `uq_oms_order_idempotency_key` 时已先回滚本事务
        # （见 `domain/idempotency.py`）。当前锁序下实际不可达（两路 replace 被
        # 账户 advisory 串行化，后到者看到旧单已 cancelled；并发 place 的预检能
        # 看到旧单），但非 DomainError 漏出去会变 500——统一转成 409 幂等键冲突。
        raise Conflict(
            "幂等键并发冲突，改单未生效，请稍后重试",
            code="order.idempotency_conflict",
        ) from None
    except DomainError as exc:
        if mutated or exc.code == "account.busy":
            # 已开始持久化 / 内部锁竞争：整笔回滚，不提交半成品与拒单审计
            # （account.busy 回滚半开事务，与 place_order 同口径）。
            await repo.rollback()
            raise
        # 闸门拒绝：异常暂停/日亏损熔断的副作用已在同一事务里，需要提交；
        # 同时补一条 rejected 审计，失败也可从审计页追溯。
        await _audit(
            repo,
            action="replace_order",
            result="rejected",
            actor_id=actor_id,
            subject_type="order",
            subject_id=str(order_id),
            detail={
                "order_id": order_id,
                "code": code,
                "side": str(side),
                "price": str(price_dec),
                "qty": qty,
                "filled_qty": existing.filled_qty,
                "error": exc.code,
                "message": exc.message,
                "scope": scope_of(exc.code).value,
                **(exc.detail or {}),
            },
        )
        await repo.commit()
        raise
    except BaseException:
        if mutated:
            await repo.rollback()
        raise

    evidence = (
        "原子改单完成：旧单已撤（reason=replace），新单继承累计成交；"
        "新单失去时间优先（submitted_at=now，队列字段为空）；新单不发 submitted 事件"
    )
    if book_gap:
        evidence += f"；{book_gap}，价格笼子按最新价兜底"
    if window.is_queued:
        evidence += (
            f"；{window.phase.value} 排队单：参考价用最近可得行情"
            f"（as_of={quote.as_of.isoformat()}，age≈{age:.0f}s）"
        )
    return ok(
        {
            "old_order_id": order.id,
            "new_order_id": new_order.id,
            "price": price_dec,
            "qty": qty,
            "filled_qty": new_order.filled_qty,
            "remaining_qty": new_order.remaining_qty,
            "est_fee": new_order.est_fee,
            "status": str(new_order.status),
            "origin": new_order.origin,
            "replaces_order_id": order.id,
            "frozen_delta": delta,
            "cancelled_reason": REPLACE_CANCEL_REASON,
            "account_id": account.id,
            "account_name": account.name,
            "source": account.source,
            "frozen_cash": account.frozen_cash,
            "available_cash": account.available_cash,
            "queue_ahead": new_order.queue_ahead,
            "queued_at": new_order.queued_at,
            "last_match_skip": new_order.last_match_skip,
            "last_match_at": new_order.last_match_at,
            "submitted_at": new_order.submitted_at,
            **({"preparation": preparation} if preparation is not None else {}),
        },
        evidence=evidence,
        as_of=now,
    )


async def cancel_orders(
    repo: TradingRepository,
    settings: Settings,
    *,
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    code: str | None = None,
    side: str | None = None,
    include_triggers: bool = False,
    cursor: str | int | None = None,
    now: datetime | None = None,
) -> ToolResult:
    """批量撤单（执行链 §7.2）：按账户/代码/方向撤在途委托。

    - 单事务、账户 advisory 一次；查询窗口只取 `submitted|partial`（终态历史单不占
      200 名额），窗口内并发转为终态的行进 `skipped` 并带原因码
      （`order.already_filled` / `order.expired` / `order.state_changed`）；
    - 单次最多处理 `CANCEL_ALL_MAX=200` 笔在途委托（按 id 升序），超出返回
      `partial=true` 与 `next_cursor`，再次调用传回 `cursor` 继续；
    - `include_triggers=false`（默认）不碰保护单：保护触发腿保持有效，其子单
      （`parent_trigger_id != NULL`）进 `skipped`（`order.trigger_child`），避免撤子单
      触发 `on_child_terminal` 消耗保护重试预算；`true` 先撤销匹配的活跃触发腿
      （OCO 两腿整组取消），再撤包括保护子单在内的在途委托；
    - 逐单发 `order_cancelled` 事件；整批落一条审计 `action="cancel_all"`。
    """
    now = now or now_cn()
    side_enum: Side | None = None
    if side is not None and str(side).strip():
        side_enum = parse_side(side)
    code_norm: str | None = None
    if code is not None and str(code).strip():
        code_norm = normalize_code(code)
    cursor_id: int | None = None
    if cursor is not None and str(cursor).strip():
        try:
            cursor_id = int(str(cursor))
        except ValueError as exc:
            raise InvalidArgument(
                f"cursor 无效: {cursor!r}", code="order.bad_cursor"
            ) from exc
        if cursor_id <= 0:
            raise InvalidArgument(
                f"cursor 无效: {cursor!r}", code="order.bad_cursor"
            )

    if account_id is not None:
        if not await can_access_account(
            repo, account_id, principal_id=principal_id, agent_id=agent_id
        ):
            raise NotFound("账户不存在", code="account.not_found")
        account = await repo.get_account(account_id)
        if account is None or account.archived:
            raise NotFound("账户不存在", code="account.not_found")
    else:
        account = await resolve_account(
            repo, settings, principal_id, agent_id=agent_id
        )
    assert account.id is not None
    actor_id = str(agent_id) if agent_id is not None else str(account.principal_id)

    today = trade_date_of(now)
    window = order_window(now)
    if not settings.matcher_force_session and not is_trading_day(today):
        raise Conflict(
            "非交易日不接受撤单",
            code="order.cancel_closed",
            detail={
                "phase": window.phase.value,
                "trade_date": today.isoformat(),
                "as_of": now.isoformat(),
            },
        )
    if window.open_cancel_locked:
        raise Conflict(
            "09:20–09:25 为开盘集合竞价撤单锁定期，交易所不接受撤单",
            code="order.auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if window.close_cancel_locked:
        raise Conflict(
            "14:57–15:00 为收盘集合竞价，交易所不接受撤单",
            code="order.closing_auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if not settings.matcher_force_session and not window.can_cancel:
        raise Conflict(
            "当前时段不接受撤单：盘前 09:15 前、收盘 15:00 后暂停受理；"
            "午休 11:30–13:00 可撤（立即生效，不排队）",
            code="order.cancel_closed",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )

    mutated = False
    try:
        if not await repo.try_lock_account(account.id):
            raise Conflict("账户正在记账，请稍后重试", code="account.busy")
        locked = await repo.get_account_for_update(account.id)
        if locked is None or locked.archived:
            raise NotFound("账户不存在", code="account.not_found")
        account = locked
        assert account.id is not None

        triggers_cancelled: list[dict[str, object]] = []
        if include_triggers:
            mutated = True
            cancelled_triggers = await cancel_triggers(
                repo,
                account.id,
                now=now,
                reason=CANCEL_ALL_REASON,
                code=code_norm,
                side=side_enum,
            )
            triggers_cancelled = [
                {"trigger_id": t.id, "kind": str(t.kind)} for t in cancelled_triggers
            ]

        rows = await repo.list_orders(
            account.id,
            # 只扫在途：历史上已成交/已撤/已废的委托不占单次 200 笔名额。
            statuses=[OrderStatus.SUBMITTED, OrderStatus.PARTIAL],
            code=code_norm,
            side=side_enum,
            limit=CANCEL_ALL_MAX + 1,
            after_id=cursor_id,
            ascending=True,
        )
        partial = len(rows) > CANCEL_ALL_MAX
        rows = rows[:CANCEL_ALL_MAX]
        next_cursor = (
            str(rows[-1].id)
            if partial and rows and rows[-1].id is not None
            else None
        )

        cancelled: list[dict[str, object]] = []
        skipped: list[dict[str, object]] = []
        touched_buy = False
        for row in rows:
            assert row.id is not None
            fresh = await repo.get_order_for_update(row.id)
            if fresh is None:
                skipped.append(
                    {"order_id": row.id, "code": row.code, "reason": "order.not_found"}
                )
                continue
            if fresh.status is OrderStatus.FILLED:
                skipped.append(
                    {
                        "order_id": row.id,
                        "code": fresh.code,
                        "reason": "order.already_filled",
                    }
                )
                continue
            if fresh.status is OrderStatus.EXPIRED:
                skipped.append(
                    {"order_id": row.id, "code": fresh.code, "reason": "order.expired"}
                )
                continue
            if fresh.status is not OrderStatus.SUBMITTED and fresh.status is not OrderStatus.PARTIAL:
                skipped.append(
                    {
                        "order_id": row.id,
                        "code": fresh.code,
                        "reason": "order.state_changed",
                    }
                )
                continue
            if not include_triggers and fresh.parent_trigger_id is not None:
                # 保护子单由触发引擎管理：默认批量撤单不碰它，否则 on_child_terminal
                # 会把腿退回 armed 并 retry_count+1，反复默认撤单可耗尽保护重试预算。
                skipped.append(
                    {
                        "order_id": row.id,
                        "code": fresh.code,
                        "reason": "order.trigger_child",
                    }
                )
                continue
            if fresh.side is Side.BUY:
                touched_buy = True
            row_reason = (
                f"{fresh.reason} | 撤单：{CANCEL_ALL_REASON}"
                if fresh.reason
                else f"撤单：{CANCEL_ALL_REASON}"
            )
            mutated = True
            remaining = await cancel_order_locked(
                repo,
                fresh,
                account,
                now=now,
                row_reason=row_reason,
                event_reason=CANCEL_ALL_REASON,
                protection_enabled=settings.protection_enabled,
                save_account_row=False,
            )
            cancelled.append(
                {
                    "order_id": row.id,
                    "code": fresh.code,
                    "remaining_qty": remaining,
                }
            )

        if touched_buy:
            account.sync_withdrawable()
            await repo.save_account(account)

        await _audit(
            repo,
            action="cancel_all",
            result="success",
            actor_id=actor_id,
            subject_type="account",
            subject_id=str(account.id),
            detail={
                "filters": {
                    "account_id": str(account.id),
                    "code": code_norm,
                    "side": str(side_enum) if side_enum is not None else None,
                },
                "include_triggers": include_triggers,
                "cursor": cursor_id,
                "cancelled_order_ids": [item["order_id"] for item in cancelled],
                "cancelled_count": len(cancelled),
                "skipped": skipped,
                "triggers_cancelled_ids": [
                    item["trigger_id"] for item in triggers_cancelled
                ],
                "triggers_cancelled_count": len(triggers_cancelled),
                "partial": partial,
                "next_cursor": next_cursor,
            },
        )
        await repo.commit()
    except DomainError as exc:
        if mutated or exc.code == "account.busy":
            # 账户忙碌是内部锁竞争：回滚半开事务，与 place_order 同口径。
            await repo.rollback()
        raise
    except BaseException:
        if mutated:
            await repo.rollback()
        raise

    total = len(cancelled) + len(skipped)
    evidence = f"批量撤单：撤 {len(cancelled)} 笔，跳过 {len(skipped)} 笔"
    if triggers_cancelled:
        evidence += f"，取消触发单 {len(triggers_cancelled)} 条"
    if partial:
        evidence += "；还有下一批，用 next_cursor 继续"
    return ok(
        {
            "cancelled": cancelled,
            "skipped": skipped,
            "triggers_cancelled": triggers_cancelled,
            "total": total,
            "partial": partial,
            "next_cursor": next_cursor,
        },
        evidence=evidence,
        as_of=now,
    )


#: 语义别名：设计文档也写作 cancel_all
cancel_all = cancel_orders


async def cancel_order(
    repo: TradingRepository,
    settings: Settings,
    order_id: int,
    *,
    reason: str = "",
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    now: datetime | None = None,
    # 执行链 §8.3：改单撤旧时由 S3 replace 传入新单 id，普通撤单为 None
    replaced_by_order_id: int | None = None,
) -> ToolResult:
    now = now or now_cn()
    existing = await repo.get_order(order_id)
    if existing is None:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    # 归属校验：显式 account_id 与委托账户不一致、或身份没有该账户的绑定，
    # 一律按「不存在」处理（防枚举），避免 agent 撤别人的单
    if account_id is not None and existing.account_id != account_id:
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    if not await can_access_account(
        repo, existing.account_id, principal_id=principal_id, agent_id=agent_id
    ):
        raise NotFound(f"委托不存在: {order_id}", code="order.not_found")
    account = await repo.get_account(existing.account_id)
    if account is None:
        raise NotFound("账户不存在", code="account.not_found")
    actor_id = str(agent_id) if agent_id is not None else str(account.principal_id)

    if existing.status is OrderStatus.FILLED:
        raise Conflict("委托已全部成交，无法撤单", code="order.already_filled")
    if existing.status is OrderStatus.EXPIRED:
        raise Conflict(
            "委托已收盘废单（A 股委托当日有效），无需撤单",
            code="order.expired",
        )
    if existing.status is OrderStatus.CANCELLED:
        return ok(
            _order_fact(existing, account),
            evidence="委托已是已撤状态（幂等返回）",
            as_of=existing.cancelled_at,
            duplicate=True,
        )

    # 撤单时段闸（研究报告 §5.4）：锁定期所有 origin 一律拒，不给 admin 后门。
    # 09:20–09:25 交易所撮合中，撤单不生效；14:57–15:00 收盘集合竞价同理。
    # 其余时段按统一窗口判 `can_cancel`：盘前 / 收盘后拒绝（order.cancel_closed），
    # 午休按「收单排队」口径允许（item 88 P1-3）。
    window = order_window(now)
    # 非交易日与 place 的日历闸对齐（PR #292 评审 P2-1）：order_window 只看墙钟，
    # 周六 10:00 的 phase 仍是 MORNING、can_cancel=True，不补这道闸就会在交易所
    # 不营业的日子立即改单状态/解冻资金。放在竞价锁检查之前：周末撞上锁定时段，
    # 理由应是「非交易日」而不是「竞价锁」。`matcher_force_session` 演示开关整组放行。
    if not settings.matcher_force_session and not is_trading_day(trade_date_of(now)):
        raise Conflict(
            "非交易日不接受撤单",
            code="order.cancel_closed",
            detail={
                "phase": window.phase.value,
                "trade_date": trade_date_of(now).isoformat(),
                "as_of": now.isoformat(),
            },
        )
    if window.open_cancel_locked:
        raise Conflict(
            "09:20–09:25 为开盘集合竞价撤单锁定期，交易所不接受撤单",
            code="order.auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if window.close_cancel_locked:
        raise Conflict(
            "14:57–15:00 为收盘集合竞价，交易所不接受撤单",
            code="order.closing_auction_cancel_locked",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )
    if not settings.matcher_force_session and not window.can_cancel:
        raise Conflict(
            "当前时段不接受撤单：盘前 09:15 前、收盘 15:00 后暂停受理；"
            "午休 11:30–13:00 可撤（立即生效，不排队）",
            code="order.cancel_closed",
            detail={"phase": window.phase.value, "as_of": now.isoformat()},
        )

    if not await repo.try_lock_account(account.id):
        raise Conflict("账户正在记账，请稍后重试", code="account.busy")

    order = await repo.get_order_for_update(order_id)
    if order is None or order.status is not OrderStatus.SUBMITTED and order.status is not OrderStatus.PARTIAL:
        raise Conflict("委托状态已变化，请刷新后重试", code="order.state_changed")
    # 锁内重读最新值（item 85 P0-2）：本函数在锁前已 `get_account` 读过一次，
    # 身份映射里的旧对象可能早于锁等待期间提交的成交/出入金；整行回写会抹掉它。
    account = await repo.get_account_for_update(account.id)
    assert account is not None

    if reason:
        order.reason = f"{order.reason} | 撤单：{reason}" if order.reason else f"撤单：{reason}"
    remaining = await cancel_order_locked(
        repo,
        order,
        account,
        now=now,
        event_reason=reason or None,
        replaced_by_order_id=replaced_by_order_id,
        protection_enabled=settings.protection_enabled,
        save_account_row=True,
    )

    await _audit(
        repo,
        action="cancel_order",
        result="success",
        actor_id=actor_id,
        subject_type="order",
        subject_id=str(order.id),
        detail={"remaining_qty": remaining, "reason": reason},
    )
    await repo.commit()
    return ok(
        _order_fact(order, account),
        evidence="已撤单并释放冻结（资金/数量）",
        as_of=now,
    )


async def cancel_trigger(
    repo: TradingRepository,
    settings: Settings,
    trigger_id: int,
    *,
    oco: bool = True,
    reason: str = "",
    principal_id: UUID | None = None,
    agent_id: UUID | None = None,
    account_id: UUID | None = None,
    now: datetime | None = None,
) -> ToolResult:
    """撤触发单（§5.2）：`oco=true`（默认）整组撤，`false` 只撤该腿。"""
    now = now or now_cn()
    if not settings.protection_enabled:
        raise InvalidArgument("服务端保护（protect）当前已关闭", code="trigger.disabled")
    trigger = await repo.get_trigger(trigger_id)
    if trigger is None:
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    if account_id is not None and trigger.account_id != account_id:
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    if not await can_access_account(
        repo, trigger.account_id, principal_id=principal_id, agent_id=agent_id
    ):
        raise NotFound(f"触发单不存在: {trigger_id}", code="trigger.not_found")
    account = await repo.get_account(trigger.account_id)

    # 整组撤会按 OCO 组逐腿改 trigger 行；与认领/清算同序，先拿账户 advisory，
    # 避免与 `_claim`/`cancel_account_protections` 的相反遍历顺序成环。
    if not await repo.try_lock_account(trigger.account_id):
        raise Conflict("账户正在记账（撮合结算中），请稍后重试", code="account.busy")
    cancelled = await cancel_trigger_legs(
        repo, trigger, now=now, oco=oco, reason=reason or "manual"
    )
    await _audit(
        repo,
        action="cancel_trigger",
        result="success",
        actor_id=str(agent_id) if agent_id is not None else str(trigger.account_id),
        subject_type="order_trigger",
        subject_id=str(trigger_id),
        detail={
            "oco": oco,
            "oco_group": trigger.oco_group,
            "trigger_ids": [t.id for t in cancelled],
            "reason": reason,
        },
    )
    await repo.commit()
    return ok(
        {
            "trigger_ids": [t.id for t in cancelled],
            "oco_group": trigger.oco_group,
            "items": [trigger_payload(t) for t in cancelled],
            "account": account.to_payload() if account is not None else None,
        },
        evidence=f"已撤 {len(cancelled)} 条触发单" + ("（OCO 整组）" if oco else "（单腿）"),
        as_of=now,
    )


# ----------------------------------------------------------------- 日终废单


@dataclass(slots=True)
class ExpirySummary:
    """一轮日终废单的结果（数字归工具：扫了多少、废了多少、为什么没废）。"""

    day: str = ""
    scanned: int = 0
    expired: int = 0
    skipped: list[str] = field(default_factory=list)
    accounts: list[UUID] = field(default_factory=list)

    def to_payload(self) -> dict:
        return {
            "day": self.day,
            "scanned": self.scanned,
            "expired": self.expired,
            "accounts": self.accounts,
            "skipped": self.skipped,
        }


def is_expiry_due(order: Order, now: datetime) -> bool:
    """这张委托是否已到「当日有效」的终点。

    券商口径：A 股委托当日有效（GFO），收盘后未成交部分自动失效。
    - 早于今天下的单：隔夜残留，任何时刻都该废；
    - 今天下的单：仅在收盘（15:00）之后才废——盘中不能动，否则等于收盘前撤单。
    """
    submitted = order.submitted_at or now
    if trade_date_of(submitted) < trade_date_of(now):
        return True
    return now.timetz().replace(tzinfo=None) >= MARKET_CLOSE


async def expire_open_orders(
    repo: TradingRepository,
    settings: Settings,
    *,
    now: datetime | None = None,
    reason: str = "收盘废单（当日委托当日有效）",
) -> ToolResult:
    """日终废单：把到期的 `submitted`/`partial` 委托置为 `expired` 并释放冻结。

    与撤单同一套账务：买单解冻 `frozen_remaining()`，卖单解冻 `position.frozen_qty`；
    状态写 `expired`（不是 `cancelled`——不是用户撤的，交易所/券商日终作废）。
    幂等：已终态的单不再处理，重复跑没有副作用。
    """
    now = now or now_cn()
    summary = ExpirySummary(day=trade_date_of(now).isoformat())
    seen: set[int] = set()

    while True:
        orders = await repo.list_open_orders(limit=200)
        batch = [o for o in orders if o.id is not None and o.id not in seen]
        if not batch:
            break
        for order in batch:
            assert order.id is not None
            seen.add(order.id)
            summary.scanned += 1
            if not is_expiry_due(order, now):
                summary.skipped.append(f"{order.code}:not_closed")
                continue
            if not await repo.try_lock_account(order.account_id):
                summary.skipped.append(f"{order.code}:account.busy")
                continue
            fresh = await repo.get_order_for_update(order.id)
            if fresh is None or not fresh.status.is_open:
                continue
            account = await repo.get_account_for_update(order.account_id)
            if account is None:
                summary.skipped.append(f"{order.code}:account.not_found")
                continue

            remaining = fresh.remaining_qty
            if fresh.side is Side.BUY:
                unfreeze = fresh.frozen_remaining()
                account.frozen_cash = money(
                    max(Decimal("0.00"), account.frozen_cash - unfreeze)
                )
                account.sync_withdrawable()
                await repo.save_account(account)
            else:
                # 锁内重读持仓（列读绕过身份映射）：本循环每单 commit，同一会话里
                # 第二张卖单可能命中上一单留下的旧 Position 对象；用旧 `frozen_qty`
                # 解冻会把两单之间并发成交解冻的冻结重新冻回去（roadmap #20②）。
                position = await repo.get_position_for_update(fresh.account_id, fresh.code)
                if position is not None:
                    position.frozen_qty = max(0, position.frozen_qty - remaining)
                    await repo.save_position(position)

            fresh.enter_terminal(OrderStatus.EXPIRED, at=now)
            fresh.reason = (
                f"{fresh.reason} | {reason}" if fresh.reason else reason
            )
            await repo.save_order(fresh)
            event = order_event(fresh, as_of=now, reason=reason)
            if event is not None:
                await repo.emit(event)

            # 日终废单同样要推动保护腿流转：买单只废 pending_fill，卖单回 armed/rejected
            if not settings.protection_enabled:
                pass
            elif fresh.side is Side.BUY:
                await on_parent_terminal(repo, fresh, now=now, reason="parent_expired")
            else:
                child = (
                    await repo.get_trigger_by_child_order(fresh.id)
                    if fresh.id
                    else None
                )
                if child is not None:
                    await on_child_terminal(repo, child, fresh, now=now)

            await _audit(
                repo,
                action="expire_order",
                result="success",
                actor_id=str(account.principal_id),
                subject_type="order",
                subject_id=str(fresh.id),
                detail={"remaining_qty": remaining, "reason": reason},
            )
            await repo.commit()
            summary.expired += 1
            if account.id is not None and account.id not in summary.accounts:
                summary.accounts.append(account.id)

    fact = summary.to_payload()
    gaps = [f"order:{item}" for item in summary.skipped]
    return ok(
        fact,
        evidence=(
            f"日终废单：扫 {summary.scanned} 笔，作废 {summary.expired} 笔"
            if summary.expired
            else f"日终废单：扫 {summary.scanned} 笔，无未成交委托"
        ),
        gaps=gaps,
        as_of=now,
    )
