"""自选用例（`docs/frontend-pages.md` §二）。

自选 = **观察池**（关注的票，还没买），区别于「我的 → 持仓」（已买的票）：
- `source=agent`：agent 的关注清单（`desk.watchlist` 的展开形式），用户只读；
- `source=user`：用户自己加的，可增删。

创建时可带**自定义条件**（阈值 + 命中频率 + 到期时间），由 watch 评估器判定并唤醒
（`docs/roadmap.md` §三 #1）。入参校验在这里一次做完：API 与 MCP 都走这条用例，
非法条件返回 400 而不是静默丢弃——悄悄忽略条件会变成「永不触发」的静默 bug。

页面把两者合并成一个列表展示（分组 Tab），行情通过 `GET /market/quotes` 批量补。
"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

from app.agent.domain.models import (
    MAX_WATCH_ITEMS,
    WatchItem,
    WatchOnTrigger,
    WatchSource,
)
from app.agent.domain.ports import AgentRepositoryPort, WatchQuotePort
from app.agent.domain.watch import (
    InvalidWatchCondition,
    WatchQuote,
    WatchTargetKind,
    is_expired,
    normalize_conditions,
    normalize_watch_target,
    watch_target_kind,
    watch_target_name,
)
from app.shared.events.domain.config_diff import config_changed_event
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.errors import Conflict, DomainError, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn, now_utc, to_beijing_iso, to_utc

#: 不传 `expires_at` 时的默认有效期：盘面在换，一个月前的阈值不该继续叫醒人
DEFAULT_WATCH_EXPIRY_DAYS = 30
#: 过期 watch 保留天数：过期后先留一段时间供 `include_expired` 查看，再由定时任务清掉
EXPIRED_WATCH_RETENTION_DAYS = 7


async def _announce_watch_count(
    events: EventStorePort | None, agent_id: UUID, *, before: int, after: int
) -> None:
    """盯盘数量变化 → `agent.config_changed`（§5.3 只通知组，prompt 里只报数量）。

    数量没变（理论上只在「删一只又加回来同一只」这种分步操作里出现）就不发：
    `config_changed_event` 自己会返回 None。
    """
    if events is None:
        return
    event = config_changed_event(
        agent_id=agent_id,
        before={"watch_count": before},
        after={"watch_count": after},
        by="owner",
        at=now_utc(),
        # agent 自己在加/删盯盘：标成自触发，别因为自己刚做的事再叫醒自己一轮。
        origin=f"agent:{agent_id}",
    )
    if event is not None:
        await events.append(event)


class WatchBadRequest(DomainError):
    """watch 入参非法 → 400（条件/到期时间格式错误比资源不存在更该是 400）。"""

    code = "watch.bad_request"
    http_status = 400


class WatchAlreadyExpired(DomainError):
    """到期时间已过去 → 422：建一条永远不触发的 watch 是配置错误，不当成成功。"""

    code = "watch.expires_at_in_past"
    http_status = 422


#: `add_price` / `add_change_pct` 的库列小数位（alembic 20261237_watchprice01）
_PRICE_SCALE = Decimal("0.0001")
_PCT_SCALE = Decimal("0.000001")


def _item(item: WatchItem) -> dict:
    return {
        "id": item.id,
        "code": item.code,
        "name": item.name,
        # stock / index / breadth：前端据此决定「行情列」还是「家数列」
        "target_kind": watch_target_kind(item.code).value,
        "source": item.source.value,
        "note": item.note,
        "conditions": list(item.conditions),
        "on_trigger": item.on_trigger.value,
        "expires_at": to_beijing_iso(item.expires_at) if item.expires_at else None,
        "created_at": to_beijing_iso(item.created_at) if item.created_at else None,
        # 创建时快照：Decimal 转字符串保精度。量化到库列的小数位（add_price 4 位、
        # add_change_pct 6 位，见 alembic 20261237_watchprice01），否则同一条 watch
        # 刚建时（内存 Decimal）与再读时（Numeric 回读）会给出 "10.50"/"10.5000" 两种写法。
        "add_price": (
            str(item.add_price.quantize(_PRICE_SCALE)) if item.add_price is not None else None
        ),
        "add_change_pct": (
            str(item.add_change_pct.quantize(_PCT_SCALE))
            if item.add_change_pct is not None
            else None
        ),
        "add_quote_at": (
            to_beijing_iso(item.add_quote_at) if item.add_quote_at else None
        ),
    }


def _on_trigger(value: WatchOnTrigger | str) -> WatchOnTrigger:
    try:
        return WatchOnTrigger(str(value).strip())
    except ValueError as exc:
        raise WatchBadRequest("on_trigger 只能是 every 或 once") from exc


def _expires_at(value: datetime | str | None) -> datetime | None:
    """ISO 时间（可带 `Z`/`+08:00`）；不带时区按上海墙上时间，落库前统一 UTC。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_utc(value)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return to_utc(datetime.fromisoformat(raw))
    except ValueError as exc:
        raise WatchBadRequest(
            f"expires_at 需要 ISO 时间（如 2026-11-30T15:00:00+08:00），收到 {raw}"
        ) from exc


def _target(code: str) -> tuple[WatchTargetKind, str]:
    """归一化目标：个股 6 位码 / 指数短键 / 全市场 `market`，非法转 400。"""
    raw = str(code or "").strip()
    if not raw:
        raise InvalidArgument("code 必填")
    try:
        return normalize_watch_target(raw)
    except InvalidWatchCondition as exc:
        raise WatchBadRequest(str(exc)) from exc


def _conditions(
    value: list[dict] | None, kind: WatchTargetKind = WatchTargetKind.STOCK
) -> list[dict]:
    try:
        return normalize_conditions(value, kind=kind)
    except InvalidWatchCondition as exc:
        raise WatchBadRequest(str(exc)) from exc


def _moment(now: datetime | None) -> datetime:
    return to_utc(now) if now is not None else now_utc()


class ListWatch:
    """列出一个 agent 的观察池：默认只返回未过期项（过期项不干扰列表/agent 判断）。"""

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agent_id: UUID,
        source: WatchSource | str | None = None,
        include_expired: bool = False,
        now: datetime | None = None,
    ) -> list[dict]:
        items = await self.repo.list_watch_items(agent_id=agent_id, source=source)
        if not include_expired:
            moment = _moment(now)
            items = [item for item in items if not is_expired(item, moment)]
        return [_item(i) for i in items]


class ListWatchForAgents:
    """用户作用域：把一个用户名下多个 agent 的自选合成一列。

    页面按「用户」看，不按「某个 agent」看——但每条数据仍属于某个 agent，增删要回到
    那个 agent 上（前端用 `X-Arena-Agent` 指定）。所以条目除原有字段外带
    `agent_id` / `agent_name`，前端据此显示「所属 agent」列并决定写操作打给谁。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        agents: Sequence[tuple[UUID, str]],
        agent_id: UUID | None = None,
        source: WatchSource | str | None = None,
        include_expired: bool = False,
        now: datetime | None = None,
    ) -> list[dict]:
        # 传了 agent_id 但不在 `agents` 里（别人的 agent）时返回空列表，不报错
        scopes = [
            (owner_id, name)
            for owner_id, name in agents
            if agent_id is None or owner_id == agent_id
        ]
        moment = _moment(now)
        items: list[dict] = []
        for owner_id, name in scopes:
            rows = await self.repo.list_watch_items(agent_id=owner_id, source=source)
            if not include_expired:
                rows = [row for row in rows if not is_expired(row, moment)]
            items.extend(
                {**_item(row), "agent_id": owner_id, "agent_name": name} for row in rows
            )
        return items


class AddWatch:
    def __init__(
        self,
        repo: AgentRepositoryPort,
        quotes: WatchQuotePort | None = None,
        events: EventStorePort | None = None,
    ) -> None:
        self.repo = repo
        self.quotes = quotes
        self.events = events

    async def execute(
        self,
        *,
        agent_id: UUID,
        code: str,
        name: str = "",
        source: WatchSource | str = WatchSource.USER,
        note: str = "",
        conditions: list[dict] | None = None,
        on_trigger: WatchOnTrigger | str = WatchOnTrigger.EVERY,
        expires_at: datetime | str | None = None,
        now: datetime | None = None,
    ) -> dict:
        kind, c = _target(code)
        if len(note) > 200:
            raise InvalidArgument("备注最多 200 字")
        triggers = _on_trigger(on_trigger)
        rules = _conditions(conditions, kind)
        moment = to_utc(now) if now is not None else now_cn()
        deadline = _expires_at(expires_at)
        if deadline is None:
            deadline = moment + timedelta(days=DEFAULT_WATCH_EXPIRY_DAYS)
        elif deadline <= moment:
            raise WatchAlreadyExpired(
                "expires_at 必须晚于当前时间；不传则默认 "
                f"{DEFAULT_WATCH_EXPIRY_DAYS} 天后到期"
            )

        existing = await self.repo.get_watch_item(agent_id=agent_id, code=c, source=source)
        if existing is not None:
            if not is_expired(existing, moment):
                raise Conflict(f"{c} 已在自选里（{source}）")
            # 已过期项不占位：先删旧行再重建，否则过期 watch 会让同码永远加不回来
            await self.repo.delete_watch_item(agent_id=agent_id, code=c, source=source)

        items = await self.repo.list_watch_items(agent_id=agent_id)
        used = sum(1 for item in items if not is_expired(item, moment))
        if used >= MAX_WATCH_ITEMS:
            raise Conflict(f"自选已满 {MAX_WATCH_ITEMS} 只，先删一些")

        # 指数/广度没有个股行情，建仓快照留空；个股仍记创建时价格
        quote = await self._quote(c) if kind is WatchTargetKind.STOCK else None

        item = await self.repo.create_watch_item(
            agent_id=agent_id,
            code=c,
            name=name.strip() or watch_target_name(c),
            source=source,
            note=note.strip(),
            conditions=rules,
            on_trigger=triggers,
            expires_at=deadline,
            add_price=quote.price if quote else None,
            add_change_pct=quote.change_pct if quote else None,
            add_quote_at=quote.as_of if quote else None,
        )
        # 盯盘清单也是配置面（§5.3 只通知组）：只报数量，不把票名塞进事件。
        await _announce_watch_count(self.events, agent_id, before=used, after=used + 1)
        return _item(item)

    async def _quote(self, code: str) -> WatchQuote | None:
        """取创建时刻的行情快照；拿不到（源不可用 / 无该代码 / 无有效价）返回 None，不阻断建 watch。

        `price <= 0` 视为**无有效行情**（与 `domain/watch.py` `evaluate_watch`、
        `watch_evaluator` 同口径；`GetQuotes` 也把 `price <= 0` 当缺失）：零价快照
        会给前端派生收益一个 0 分母，还会留下一条非法快照，宁可不记。
        """
        if self.quotes is None:
            return None
        try:
            quote = (await self.quotes.get_quotes([code])).get(code)
        except DomainError:
            return None
        if quote is None or quote.price <= 0:
            return None
        return quote


class RemoveWatch:
    def __init__(
        self, repo: AgentRepositoryPort, events: EventStorePort | None = None
    ) -> None:
        self.repo = repo
        self.events = events

    async def execute(
        self,
        *,
        agent_id: UUID,
        code: str,
        source: WatchSource | str | None = None,
        now: datetime | None = None,
    ) -> dict:
        _kind, c = _target(code)
        moment = _moment(now)
        before = sum(
            1
            for item in await self.repo.list_watch_items(agent_id=agent_id)
            if not is_expired(item, moment)
        )
        removed = await self.repo.delete_watch_item(
            agent_id=agent_id, code=c, source=source
        )
        if removed == 0:
            raise NotFound(f"{c} 不在自选里")
        remaining = sum(
            1
            for item in await self.repo.list_watch_items(agent_id=agent_id)
            if not is_expired(item, moment)
        )
        await _announce_watch_count(
            self.events, agent_id, before=before, after=remaining
        )
        return {"code": c, "removed": removed}


class PurgeExpiredWatches:
    """清理过期 watch：删除 `expires_at <= now - retention_days` 的行（含个人自选）。

    「过期不评估、列表默认不返回」由评估器与列表层保证；这里只负责把久过期行从库里
    清掉，避免表无限增长。保留窗口（默认 7 天）让 `include_expired` 仍可回看近期过期项。
    """

    def __init__(self, repo: AgentRepositoryPort) -> None:
        self.repo = repo

    async def execute(
        self,
        *,
        now: datetime | None = None,
        retention_days: int = EXPIRED_WATCH_RETENTION_DAYS,
    ) -> int:
        if retention_days < 0:
            raise InvalidArgument("retention_days 不能为负")
        cutoff = _moment(now) - timedelta(days=retention_days)
        deleted = await self.repo.delete_expired_watch_items(cutoff=cutoff)
        await self.repo.commit()
        return deleted
