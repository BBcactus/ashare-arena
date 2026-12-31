"""system prompt 的环境快照（item 273 S1，设计稿 `docs/design/system-prompt-composition.md` §3.3.1）。

listener 拼 system 段需要五类事实：owner/账户/本金池（owner 段）、比赛（competition
段）、订阅（subscriptions 段）、IM 渠道身份（capabilities 段）。它们分散在 identity /
trading / competition / events / notification 五个域，这里按**只读投影**查一次
（`table()` + 列名，不 import 对方 ORM，与 `role_catalog.py` 同口径）。

渠道只投影**非密文字段**（provider / app_id / 绑定名 / 回复模式）：secret 与
verification_token 永不进 agent 上下文。

两条口径：

- **逐块降级**：某一块查不到 / 数据异常，就给空值 + `gaps` 里一句人话，不让整份
  快照失败——system prompt 少一段可以跑，整轮唤醒失败不行。
- **隐私**：只给 `display_name`（owner）+ 账户名，不给 username / 手机号。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import column, func, select, table
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, settings
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.shared.kernel.trading_rules import MARKET_LABELS, Board
from app.trading.domain.capital import MAX_ACTIVE_ACCOUNTS

#: 还能继续比赛的赛事状态：报名中 / 已发布 / 进行中 / 结算中。
#: 结算完成（finished/archived）与取消（cancelled）算「没有 active 参赛」，
#: 比赛段整段消失 → 重建键随之变化（设计稿 §3.7.4）。
ACTIVE_CONTEST_STATUSES = ("published", "applying", "running", "settling")

_CONTESTS = table(
    "contest",
    column("id"),
    column("name"),
    column("status"),
    column("start_date"),
    column("end_date"),
    column("entry_fee"),
    column("eligibility"),
    column("initial_capital"),
    column("prompt_version"),
    column("prompt_text"),
    column("params", JSONB),
)
_ENTRIES = table(
    "contest_entry",
    column("contest_id"),
    column("agent_id"),
    column("account_id"),
    column("status"),
    column("joined_at"),
)
_ACCOUNTS = table(
    "capital_account",
    column("id"),
    column("name"),
    column("principal_id"),
    column("archived_at"),
    column("contest_id"),
    column("owner_agent_id"),
    column("max_position_pct"),
    column("max_gross_pct"),
    column("max_daily_loss_pct"),
    column("max_trades_per_day"),
    column("allowed_boards", JSONB),
    column("allowed_playbooks", JSONB),
    column("forbidden", JSONB),
    column("playbook_id"),
)
_ACCOUNT_BINDINGS = table(
    "agent_account_binding",
    column("agent_id"),
    column("account_id"),
    column("is_default"),
    column("created_at"),
    column("id"),
    column("revoked_at"),
)
_PLAYBOOKS = table(
    "playbook", column("id"), column("key"), column("name"), column("template", JSONB)
)
_AGENTS = table("agent", column("id"), column("playbook_id"))
_USER_ACCOUNTS = table("user_account", column("id"), column("principal_id"), column("display_name"))
_POOLS = table(
    "user_capital", column("principal_id"), column("total_capital"), column("available_capital")
)
_WATCH_ITEMS = table(
    "watch_item",
    column("agent_id"),
    column("id"),
)

_WAKE_POLICIES = table(
    "wake_policy",
    column("agent_id"),
    column("on", JSONB),
    column("where", JSONB),
    column("priority"),
)

#: 渠道绑定（notification 域写，这里只读）。`target_kind='agent'` 时 `target_id`
#: 存的是 agent UUID 的字符串形式，与 `channel_bindings.create_binding` 落库一致。
CHANNEL_TARGET_KIND_AGENT = "agent"

_CHANNEL_BINDINGS = table(
    "channel_binding",
    column("id"),
    column("channel"),
    column("external_type"),
    column("external_name"),
    column("target_kind"),
    column("target_id"),
    column("direction"),
    column("reply_mode"),
    column("enabled"),
)
_CHANNEL_APPS = table("channel_app", column("provider"), column("app_id"))
_CHANNEL_IDENTITIES = table(
    "channel_identity",
    column("channel"),
    column("user_id"),
    column("trusted"),
)


def _env_app_ids(config: Settings) -> dict[str, str]:
    """库里还没有 `channel_app` 行时，凭据可能只在 env（`resolve` 的 env 分支）。

    当前只有飞书有 env 凭据项（`core/config.py`）；企微没有 env 口径，只认库。
    """
    return {"feishu": config.feishu_app_id} if config.feishu_app_id else {}


def _money(value: Any) -> float | None:
    """Decimal → float（prompt 只做展示，精度要求到分）。"""
    if value is None:
        return None
    return float(value)


async def _owner(session: AsyncSession, *, owner_user_id: UUID | None, gaps: list[str]) -> dict:
    if owner_user_id is None:
        return {"display_name": "", "is_platform": True, "user_id": None}
    row = (
        await session.execute(
            select(_USER_ACCOUNTS.c.principal_id, _USER_ACCOUNTS.c.display_name).where(
                _USER_ACCOUNTS.c.id == owner_user_id
            )
        )
    ).first()
    if row is None:
        gaps.append(f"owner 用户 #{owner_user_id} 不存在")
        return {"display_name": "", "is_platform": False, "user_id": owner_user_id}
    return {
        "display_name": row.display_name,
        "is_platform": False,
        "user_id": owner_user_id,
        # 本金池 / 个人账户挂在 owner 的 principal 上（agent 的 principal 是另一条）
        "principal_id": row.principal_id,
    }


async def _accounts(session: AsyncSession, *, agent_id: UUID) -> list[dict]:
    agent_playbook_id = (
        await session.execute(
            select(_AGENTS.c.playbook_id).where(_AGENTS.c.id == agent_id)
        )
    ).scalar_one_or_none()
    rows = (
        await session.execute(
            select(
                _ACCOUNTS.c.id,
                _ACCOUNTS.c.name,
                _ACCOUNTS.c.contest_id,
                _ACCOUNTS.c.max_position_pct,
                _ACCOUNTS.c.max_gross_pct,
                _ACCOUNTS.c.max_daily_loss_pct,
                _ACCOUNTS.c.max_trades_per_day,
                _ACCOUNTS.c.allowed_boards,
                _ACCOUNTS.c.allowed_playbooks,
                _ACCOUNTS.c.forbidden,
                _ACCOUNTS.c.playbook_id,
                _ACCOUNT_BINDINGS.c.is_default,
            )
            .select_from(
                _ACCOUNT_BINDINGS.join(
                    _ACCOUNTS, _ACCOUNT_BINDINGS.c.account_id == _ACCOUNTS.c.id
                )
            )
            .where(
                _ACCOUNT_BINDINGS.c.agent_id == agent_id,
                _ACCOUNT_BINDINGS.c.revoked_at.is_(None),
                _ACCOUNTS.c.archived_at.is_(None),
            )
            .order_by(
                _ACCOUNT_BINDINGS.c.is_default.desc(),
                _ACCOUNT_BINDINGS.c.created_at.desc(),
                _ACCOUNT_BINDINGS.c.id.desc(),
            )
        )
    ).all()
    accounts = []
    keys: set[str] = set()
    playbook_ids: set[int] = set()
    for row in rows:
        allowed = [str(key) for key in (row.allowed_playbooks or []) if str(key).strip()]
        keys.update(allowed)
        # 账户主打法优先，没设才回退 agent 主打法（D2）；来源一起下发，prompt 标「跟随」。
        effective_id = row.playbook_id if row.playbook_id is not None else agent_playbook_id
        if effective_id is not None:
            playbook_ids.add(int(effective_id))
        accounts.append(
            {
                "id": row.id,
                "name": row.name or "",
                "contest_id": row.contest_id,
                "is_default": bool(row.is_default),
                "playbook_id": effective_id,
                "playbook_source": (
                    "account" if row.playbook_id is not None else "agent_fallback"
                ),
                "playbook": None,
                "rules": {
                    "max_position_pct": float(row.max_position_pct) if row.max_position_pct is not None else None,
                    "max_gross_pct": float(row.max_gross_pct) if row.max_gross_pct is not None else None,
                    "max_daily_loss_pct": float(row.max_daily_loss_pct) if row.max_daily_loss_pct is not None else None,
                    "max_trades_per_day": row.max_trades_per_day,
                    "allowed_boards": list(row.allowed_boards or []),
                    "allowed_playbooks": allowed,
                    "forbidden": list(row.forbidden or []),
                },
                "playbooks": [],
            }
        )
    if keys:
        playbook_rows = (
            await session.execute(
                select(_PLAYBOOKS.c.key, _PLAYBOOKS.c.name, _PLAYBOOKS.c.template).where(
                    _PLAYBOOKS.c.key.in_(keys)
                )
            )
        ).all()
        details = {
            str(row.key): {
                "key": str(row.key),
                "name": str(row.name or row.key),
                "template": dict(row.template) if isinstance(row.template, dict) else {},
            }
            for row in playbook_rows
        }
        for account in accounts:
            account["playbooks"] = [
                details[key]
                for key in account["rules"]["allowed_playbooks"]
                if key in details
            ]
    detail_by_id: dict[int, dict[str, str]] = {}
    if playbook_ids:
        rows_by_id = (
            await session.execute(
                select(_PLAYBOOKS.c.id, _PLAYBOOKS.c.key, _PLAYBOOKS.c.name).where(
                    _PLAYBOOKS.c.id.in_(playbook_ids)
                )
            )
        ).all()
        detail_by_id = {
            int(row.id): {"key": str(row.key), "name": str(row.name or row.key)}
            for row in rows_by_id
        }
    for account in accounts:
        playbook_id = account["playbook_id"]
        detail = detail_by_id.get(int(playbook_id)) if playbook_id is not None else None
        account["playbook"] = (
            {
                "playbook_id": playbook_id,
                "key": detail["key"],
                "name": detail["name"],
                "source": account["playbook_source"],
            }
            if detail is not None
            else None
        )
    return accounts


async def _pool(session: AsyncSession, *, principal_id: UUID | None) -> dict:
    if principal_id is None:
        return {"has_pool": False, "total": None, "allocated": None, "available": None}
    row = (
        await session.execute(
            select(_POOLS.c.total_capital, _POOLS.c.available_capital).where(
                _POOLS.c.principal_id == principal_id
            )
        )
    ).first()
    if row is None:
        return {"has_pool": False, "total": None, "allocated": None, "available": None}
    total = _money(row.total_capital)
    available = _money(row.available_capital)
    allocated = None if total is None or available is None else total - available
    return {
        "has_pool": True,
        "total": total,
        "allocated": allocated,
        "available": available,
    }


def _board_label(value: Any) -> str:
    """板块 key → 中文名；认不出的原样给，不猜（摘要不是事实源）。"""
    try:
        return MARKET_LABELS[Board(str(value).strip().lower())]
    except (KeyError, ValueError):
        return str(value)


def _rules_line(params: Any) -> str:
    """`contest.params` → 一行裸规则摘要（比赛清单表格的单元格）。

    口径与 `app/competition/domain/contest_prompt.py::rules_summary` 同名同义，
    但这里只输出一行文本：常驻 system 只放这行，规则全文让 agent 用 `contest_get`
    按需取（item 368 片 2）。不带列表前缀，方便直接拼进 Markdown 表格。
    平铺键由 `contest_params.normalize_contest_params` 从 `account_rules` 重算，
    这里只读镜像、不反推规则。
    """
    data = params if isinstance(params, dict) else {}

    def pct(key: str) -> str:
        value = data.get(key)
        try:
            return f"{float(value):.0%}"
        except (TypeError, ValueError):
            return "?"

    boards = data.get("allow_boards")
    if boards is None or (isinstance(boards, str) and boards.strip().lower() == "all"):
        board_text = "不限"
    elif isinstance(boards, str):
        board_text = _board_label(boards)
    else:
        board_text = "、".join(_board_label(item) for item in boards)
    forbidden = "、".join(str(item) for item in (data.get("forbidden") or [])) or "无"
    return (
        f"单票 ≤ {pct('max_position_pct')}、总仓 ≤ {pct('max_gross_pct')}、"
        f"日亏 ≤ {pct('max_daily_loss_pct')}、每日 ≤ {data.get('max_trades_per_day', '?')} 笔、"
        f"板块 {board_text}、禁买 {forbidden}"
    )


def _rules_summary_text(params: Any) -> str:
    """带 `- 规则摘要：` 前缀的一行（旧版 prompt 渲染口径，保留给跨版本兼容）。"""
    return f"- 规则摘要：{_rules_line(params)}"


async def _contests(session: AsyncSession, *, agent_id: UUID, gaps: list[str]) -> list[dict]:
    """active 参赛 + 赛事规则摘要（`prompt_text` 只用来判断全文绑没绑，不内联）。

    比赛账户的校验（存在 / 未归档 / contest_id 对得上）在这里做，结果以
    `account_ok` + `gap` 下发给 listener——渲染是 listener 的事，判真伪是服务端的事，
    但不能因为映射坏掉就把这一场从签名里悄悄抹掉（那会让旧会话继续带着错规则跑）。
    """
    rows = (
        await session.execute(
            select(
                _CONTESTS.c.id,
                _CONTESTS.c.name,
                _CONTESTS.c.status,
                _CONTESTS.c.start_date,
                _CONTESTS.c.end_date,
                _CONTESTS.c.entry_fee,
                _CONTESTS.c.eligibility,
                _CONTESTS.c.initial_capital,
                _CONTESTS.c.prompt_version,
                _CONTESTS.c.prompt_text,
                _CONTESTS.c.params,
                _ENTRIES.c.account_id,
                _ACCOUNTS.c.name.label("account_name"),
                _ACCOUNTS.c.contest_id.label("account_contest_id"),
                _ACCOUNTS.c.archived_at.label("account_archived_at"),
            )
            .select_from(
                _ENTRIES.join(_CONTESTS, _CONTESTS.c.id == _ENTRIES.c.contest_id).outerjoin(
                    _ACCOUNTS, _ACCOUNTS.c.id == _ENTRIES.c.account_id
                )
            )
            .where(
                _ENTRIES.c.agent_id == agent_id,
                _ENTRIES.c.status == "active",
                _CONTESTS.c.status.in_(ACTIVE_CONTEST_STATUSES),
            )
        )
    ).all()

    contests: list[dict] = []
    for row in rows:
        prompt_text = row.prompt_text or ""
        # 运行中旧场次（v3 及更早）库内保留旧快照供审计，但注入/展示时动态换成中性规则卡。
        if prompt_text:
            from app.competition.domain.contest_prompt import (
                effective_contest_prompt,
                has_legacy_advisory,
            )

            if has_legacy_advisory(prompt_text):
                from app.competition.domain.models import Contest, Eligibility

                try:
                    prompt_text = effective_contest_prompt(
                        Contest(
                            id=row.id,
                            name=row.name,
                            start_date=row.start_date,
                            end_date=row.end_date,
                            entry_fee=row.entry_fee,
                            eligibility=Eligibility(row.eligibility),
                            initial_capital=row.initial_capital,
                            params=dict(row.params or {}),
                            prompt_version=row.prompt_version,
                            prompt_text=row.prompt_text,
                        )
                    )
                except ValueError:
                    prompt_text = row.prompt_text or ""
        account_ok = True
        gap = ""
        if row.account_id is None:
            account_ok = False
            gap = "缺少有效比赛账户"
        elif row.account_archived_at is not None:
            account_ok = False
            gap = "比赛账户已归档"
        elif row.account_contest_id != row.id:
            account_ok = False
            gap = "比赛账户不属于这场赛事"
        if not account_ok:
            gaps.append(f"比赛 #{row.id} 参赛记录异常：{gap}")
        contests.append(
            {
                "contest_id": row.id,
                "name": row.name,
                "status": row.status,
                "account_id": row.account_id,
                "account_name": row.account_name or "",
                "account_ok": account_ok,
                "gap": gap,
                "entry_fee": _money(row.entry_fee),
                "initial_capital": _money(row.initial_capital),
                "start_date": row.start_date.isoformat() if row.start_date else "",
                "end_date": row.end_date.isoformat() if row.end_date else "",
                "prompt_version": row.prompt_version,
                # 版本化快照：listener 不内联全文，只用它判断「全文绑没绑」，
                # 阅读材料由 agent 用 `contest_get` 按需取（item 368 片 2）
                "prompt_text": prompt_text,
                # 常驻 system 只放这一行裸摘要（表格单元格）；`rules_summary` 留给老版
                # listener 兼容（带 `- 规则摘要：` 前缀）
                "rules_line": _rules_line(row.params),
                "rules_summary": _rules_summary_text(row.params),
            }
        )
    contests.sort(key=lambda item: (item["start_date"], item["contest_id"]))
    return contests


async def _watch_count(session: AsyncSession, *, agent_id: UUID) -> int:
    """盯盘条数（config 段的「盯盘 N 个」）。明细用 `watchlist_get` 查，这里只给计数。"""
    total = (
        await session.execute(
            select(func.count()).select_from(_WATCH_ITEMS).where(_WATCH_ITEMS.c.agent_id == agent_id)
        )
    ).scalar_one()
    return int(total or 0)


async def _subscriptions(session: AsyncSession, *, agent_id: UUID) -> dict:
    row = (
        await session.execute(
            select(_WAKE_POLICIES.c.on, _WAKE_POLICIES.c.where, _WAKE_POLICIES.c.priority).where(
                _WAKE_POLICIES.c.agent_id == agent_id
            )
        )
    ).first()
    if row is None:
        return {"on": [], "where": {}, "priority": None}
    return {
        "on": list(row.on or []),
        "where": dict(row.where or {}),
        "priority": row.priority,
    }


async def _channels(
    session: AsyncSession,
    *,
    agent_id: UUID,
    owner_user_id: UUID | None,
    config: Settings | None = None,
) -> dict[str, Any]:
    """agent 的 IM 渠道身份（审计缺口 #8）：绑了哪些 provider、哪个应用、哪些会话。

    口径（与 `docs/design/channel-config-surface.md` 一致）：

    - **只给 app_id，不给 secret / verification_token**；app_id 是公开标识，飞书后台可见。
    - 库里有 `channel_app` 行就以库为准；没有行才回落 env（`resolve` 的 database > env > none）。
    - 绑定按 `channel` 聚合，停用的绑定也带上（`enabled=False`），由 prompt 决定怎么渲染。
    - `owner_linked` = owner 在某个已接入渠道里认过身份（`channel_identity.trusted`），
      决定 prompt 能不能说「owner 可以从 IM 直接指挥你」。
    """
    app_ids: dict[str, str] = {
        row.provider: row.app_id
        for row in (
            await session.execute(select(_CHANNEL_APPS.c.provider, _CHANNEL_APPS.c.app_id))
        ).all()
        if row.app_id
    }
    for provider, app_id in _env_app_ids(config or settings).items():
        app_ids.setdefault(provider, app_id)

    rows = (
        await session.execute(
            select(
                _CHANNEL_BINDINGS.c.channel,
                _CHANNEL_BINDINGS.c.external_type,
                _CHANNEL_BINDINGS.c.external_name,
                _CHANNEL_BINDINGS.c.direction,
                _CHANNEL_BINDINGS.c.reply_mode,
                _CHANNEL_BINDINGS.c.enabled,
            )
            .where(
                _CHANNEL_BINDINGS.c.target_kind == CHANNEL_TARGET_KIND_AGENT,
                _CHANNEL_BINDINGS.c.target_id == str(agent_id),
            )
            .order_by(_CHANNEL_BINDINGS.c.id)
        )
    ).all()

    bindings: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        bindings.setdefault(row.channel, []).append(
            {
                "external_type": row.external_type,
                "external_name": row.external_name or "",
                "direction": row.direction,
                "reply_mode": row.reply_mode,
                "enabled": bool(row.enabled),
            }
        )

    providers = [
        {
            "provider": provider,
            "app_id": app_ids.get(provider, ""),
            "bindings": bindings.get(provider, []),
        }
        for provider in sorted(set(app_ids) | set(bindings))
    ]

    owner_linked = False
    if owner_user_id is not None and providers:
        owner_linked = bool(
            (
                await session.execute(
                    select(func.count())
                    .select_from(_CHANNEL_IDENTITIES)
                    .where(
                        _CHANNEL_IDENTITIES.c.user_id == owner_user_id,
                        _CHANNEL_IDENTITIES.c.trusted.is_(True),
                        _CHANNEL_IDENTITIES.c.channel.in_(
                            [item["provider"] for item in providers]
                        ),
                    )
                )
            ).scalar_one()
        )
    return {"providers": providers, "owner_linked": owner_linked}


async def environment_snapshot(
    session: AsyncSession,
    *,
    agent_id: UUID,
    owner_user_id: UUID | None,
    config: Settings | None = None,
) -> dict[str, Any]:
    """组装一次环境快照（`GET /agent/environment`）。

    只是**读**：不建池、不建户、不补默认值。缺什么就在 `gaps` 里说清楚，listener
    按缺口决定哪一段不渲染。
    """
    gaps: list[str] = []
    owner = await _owner(session, owner_user_id=owner_user_id, gaps=gaps)
    accounts = await _accounts(session, agent_id=agent_id)
    capital = await _pool(session, principal_id=owner.pop("principal_id", None))
    contests = await _contests(session, agent_id=agent_id, gaps=gaps)
    subscriptions = await _subscriptions(session, agent_id=agent_id)
    watch_count = await _watch_count(session, agent_id=agent_id)
    channels = await _channels(
        session, agent_id=agent_id, owner_user_id=owner_user_id, config=config
    )
    return {
        "as_of": to_beijing_iso(now_cn()),
        "owner": owner,
        "accounts": {
            "active": len(accounts),
            "contest": len([a for a in accounts if a.get("contest_id") is not None]),
            "limit": MAX_ACTIVE_ACCOUNTS,
            "list": accounts,
        },
        "capital": capital,
        "contests": contests,
        "subscriptions": subscriptions,
        "watch_count": watch_count,
        "channels": channels,
        "gaps": gaps,
    }


async def contest_rows(session: AsyncSession, *, agent_id: UUID) -> list[dict[str, Any]]:
    """只查比赛签名需要的列（`GET /agent/environment/rebuild-key`，每轮调）。

    和 `_contests()` 分开：这里不读 `prompt_text`（可能几千字），
    签名只认 contest_id / account_id / 规则版本。
    """
    rows = (
        await session.execute(
            select(
                _CONTESTS.c.id,
                _CONTESTS.c.prompt_version,
                _ENTRIES.c.account_id,
                _ACCOUNTS.c.name.label("account_name"),
            )
            .select_from(
                _ENTRIES.join(_CONTESTS, _CONTESTS.c.id == _ENTRIES.c.contest_id).outerjoin(
                    _ACCOUNTS, _ACCOUNTS.c.id == _ENTRIES.c.account_id
                )
            )
            .where(
                _ENTRIES.c.agent_id == agent_id,
                _ENTRIES.c.status == "active",
                _CONTESTS.c.status.in_(ACTIVE_CONTEST_STATUSES),
            )
        )
    ).all()
    return [
        {
            "contest_id": row.id,
            "account_id": row.account_id,
            "account_name": row.account_name or "",
            "prompt_version": row.prompt_version,
        }
        for row in rows
    ]


async def prompt_environment_signature(
    session: AsyncSession,
    *,
    agent_id: UUID,
    owner_user_id: UUID | None = None,
    config: Settings | None = None,
) -> str:
    """签署会话静态段里的**硬环境**：账户权限边界 + IM 渠道身份。

    `docs/design/agent-proactive-memory.md` §2.8（D5/D6）：
    - 进签名（硬）：账户集合与结构、mandate 四项、允许板块、IM 渠道绑定/应用身份；
      这些变了旧会话的权限口径或渠道身份就是错的，必须重建；
    - 不进签名（软）：订阅、唤醒预算、盯盘数、账户显示名、账户/角色打法名与模板、
      `allowed_playbooks` / `forbidden` 文案——它们每轮由 `current_config` 动态段按
      当前值整份下发，普通变更不重建会话；配置事件丢失也能在下一轮对账。
    """
    accounts = []
    for account in await _accounts(session, agent_id=agent_id):
        rules = account.get("rules") if isinstance(account.get("rules"), Mapping) else {}
        accounts.append(
            {
                "id": account.get("id"),
                "contest_id": account.get("contest_id"),
                "is_default": account.get("is_default"),
                "rules": {
                    "max_position_pct": rules.get("max_position_pct"),
                    "max_gross_pct": rules.get("max_gross_pct"),
                    "max_daily_loss_pct": rules.get("max_daily_loss_pct"),
                    "max_trades_per_day": rules.get("max_trades_per_day"),
                    "allowed_boards": list(rules.get("allowed_boards") or []),
                },
            }
        )
    payload = {
        "accounts": accounts,
        "channels": await _channels(
            session, agent_id=agent_id, owner_user_id=owner_user_id, config=config
        ),
    }
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]
