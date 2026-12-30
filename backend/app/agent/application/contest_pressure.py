"""比赛落后压力与追赶处方（m02728）。

比赛 agent 的普遍问题是「太保守」：比赛提示词给了、名次差距摆着，但缺少每轮
把「你现在落后多少、还剩几天、今天必须做什么」推到眼前的机制。本模块提供两块：

1. `build_pressure_fields(...)`：纯函数，按实时账户快照/名次计算差距、剩余交易日、
   所需日均收益、落后等级与策略处方。供 `contest_autonomy` 事件 payload 和
   `contest_pressure_text` 共用。
2. `contest_pressure_text(session, agent_id, now)`：给 `prompt_snapshot` 用，
   在每轮 prompt 里生成「比赛策略处方」动态段（只在参加 running 赛事时出现）。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.config import settings
from app.marketdata.domain.trading_days import is_trading_day
from app.shared.kernel.time import now_cn, trade_date_of

CN = ZoneInfo("Asia/Shanghai")


def _trading_days_left(today: date, end_date: date, now: datetime | None = None) -> int:
    """从今天（收盘前含今天）到赛事结束日的交易日数；收盘后从下一交易日起算。"""
    if now is not None and now.tzinfo is not None:
        local_now = now.astimezone(CN)
    elif now is not None:
        local_now = now.replace(tzinfo=CN)
    else:
        local_now = now_cn()
    start = today
    if local_now.date() >= today and local_now.hour >= 15:
        start = today + timedelta(days=1)
    if start > end_date:
        return 0
    count = 0
    cursor = start
    while cursor <= end_date:
        if is_trading_day(cursor):
            count += 1
        cursor += timedelta(days=1)
    return count


def _decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal(0)
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return Decimal(0)


def _pct(value: Decimal) -> str:
    return f"{float(value) * 100:+.2f}%"


def pressure_tier(rank: int, total: int, gap: Decimal, days_left: int) -> str:
    if rank == 1:
        return "领先"
    if days_left <= 5:
        return "末段追赶"
    if gap >= Decimal("0.03") or (total > 0 and rank > max(1, total * 0.7)):
        return "大幅落后"
    return "落后"


def strategy_directive(
    *,
    tier: str,
    rank: int,
    total: int,
    gap: Decimal,
    days_left: int,
    required_total: float,
    required_daily: float,
    cash: float | None,
    position_ratio: float | None,
    positions: int | None,
    trades_today: int | None,
) -> str:
    """落后时给出强制行动处方；领先时提醒不要守成空仓。"""
    if tier == "领先":
        parts = [
            (
                f"你当前第1名（共{total}人），领先第2名 {abs(gap) * 100:.2f} 个百分点。"
                "目标是保持第1名并扩大收益：继续主动找主线机会，不要用空仓守领先；"
                "同时设好回撤保护线，保住领先。"
            ),
        ]
        if trades_today == 0:
            parts.append(
                "今日尚无成交：请在今天给出至少一个可执行的调仓/试仓动作，"
                "或写清等待的触发价并挂 watch_create 叫醒。"
            )
        return " ".join(parts)

    parts = [
        (
            f"你当前第{rank}/{total}名，落后第1名 {gap * 100:.2f} 个百分点。"
            f"剩余 {days_left} 个交易日；从当前净值追到第1名需要再涨约 "
            f"{required_total * 100:.1f}%（按剩余交易日折算日均约 {required_daily * 100:.2f}%）。"
            "只防守、空仓等待无法完成目标。"
        )
    ]
    parts.append(
        "禁止把「不熟不做」当作默认空仓理由：不熟就现在查清逻辑和风险再决定。"
        "本轮必须产出至少一个可执行动作（买入/加仓/调仓/换方向），"
        "或给出带触发价的交易条件并立刻用 watch_create/agenda_add 排进叫醒；"
        "不要只写「继续观察 / 无操作」。"
    )
    if trades_today is not None and trades_today == 0:
        parts.append(
            "今日尚无成交：若仓位不足，今天必须完成一次有依据的试仓，"
            "或把明确触发条件写进 watch_create，行情到了自动叫醒。"
        )
    if cash is not None and position_ratio is not None and position_ratio < 0.30:
        parts.append(
            f"当前仓位约 {position_ratio * 100:.0f}%（现金约 {cash:.0f} 元），"
            "远低于落后阶段应有的进攻仓位；请明确今天把仓位提高到多少、买什么方向、"
            "错了在哪里止损。"
        )
    if positions is not None and positions == 0 and trades_today == 0:
        parts.append("当前空仓且今日无成交：空仓=把收益让给对手，今天必须开始行动。")
    if tier == "末段追赶":
        parts.append(
            f"已进入最后 {days_left} 个交易日：这是必须冲刺的阶段，"
            "在不违反账户硬规则（仓位上限/止损/禁买）的前提下提高进攻性与集中度，"
            "把资金用到主线龙头和高弹性方向；保守等待=接受失败。"
        )
    parts.append(
        "每次收尾用 note_add 写清今天的判断、已做动作或放弃理由、明日触发条件；"
        "答应的动作和条件用 promise_add/commitment_add/watch_create 落成机制。"
    )
    return " ".join(p for p in parts if p)


def build_pressure_fields(
    *,
    contest_id: int,
    contest_name: str,
    end_date: date,
    today: date,
    now: datetime | None,
    ranked: list[dict[str, Any]],
    own_agent_id: Any,
) -> dict[str, Any] | None:
    """从排名行（rank/return_pct/equity/可选 cash/market_value/positions/trades_today）
    计算某个参赛 agent 的压力字段；不在榜单/不在赛程内返回 None。"""
    if not ranked:
        return None
    own = next((row for row in ranked if str(row.get("agent_id")) == str(own_agent_id)), None)
    if own is None:
        return None
    try:
        own_rank = int(own.get("rank") or 1)
    except (TypeError, ValueError):
        own_rank = 1
    total = len(ranked)
    leader = ranked[0]
    own_ret = _decimal(own.get("return_pct"))
    own_eq = _decimal(own.get("equity"))
    leader_ret = _decimal(leader.get("return_pct"))
    leader_eq = _decimal(leader.get("equity"))
    gap = max(Decimal(0), leader_ret - own_ret)
    if own_rank == 1:
        second_ret = _decimal(ranked[1].get("return_pct")) if total > 1 else own_ret
        gap = max(Decimal(0), own_ret - second_ret)
    days_left = _trading_days_left(today, end_date, now)
    if own_eq > 0 and leader_eq > 0 and own_rank > 1:
        ratio = float(leader_eq / own_eq)
        required_total = max(0.0, ratio - 1.0)
        required_daily = (ratio ** (1.0 / days_left) - 1.0) if days_left > 0 else required_total
    else:
        required_total = 0.0
        required_daily = 0.0
    tier = pressure_tier(own_rank, total, gap, days_left)
    cash = float(own["cash"]) if own.get("cash") is not None else None
    position_ratio: float | None = None
    if own.get("cash") is not None and own_eq > 0:
        position_ratio = max(
            0.0, min(1.0, float(own_eq - _decimal(own.get("cash"))) / float(own_eq))
        )
    positions = int(own["positions"]) if own.get("positions") is not None else None
    trades_today = int(own["trades_today"]) if own.get("trades_today") is not None else None
    directive = strategy_directive(
        tier=tier,
        rank=own_rank,
        total=total,
        gap=gap,
        days_left=days_left,
        required_total=required_total,
        required_daily=required_daily,
        cash=cash,
        position_ratio=position_ratio,
        positions=positions,
        trades_today=trades_today,
    )
    leader_name = leader.get("agent_name") or leader.get("agent_id")
    return {
        "contest_id": contest_id,
        "contest_name": contest_name,
        "rank": own_rank,
        "total_entries": total,
        "return_pct": str(own_ret),
        "equity": str(own_eq),
        "leader_return_pct": str(leader_ret),
        "leader_equity": str(leader_eq),
        "leader_name": str(leader_name) if leader_name is not None else "",
        "gap_to_leader": str(gap.quantize(Decimal("0.000001"))),
        "days_left": days_left,
        "required_total_return": round(required_total, 6),
        "required_daily_return": round(required_daily, 6),
        "pressure_tier": tier,
        "strategy_directive": directive,
        "cash": cash,
        "position_ratio": round(position_ratio, 4) if position_ratio is not None else None,
        "positions": positions,
        "trades_today": trades_today,
        "as_of": (now or now_cn()).astimezone(CN).isoformat(timespec="minutes"),
    }


async def _load_pressures(session: Any, agent_id: UUID, now: datetime) -> list[dict[str, Any]]:
    today = trade_date_of(now)
    contests = (
        (
            await session.execute(
                text(
                    """
                SELECT c.id, c.name, c.end_date
                FROM contest c
                JOIN contest_entry e ON e.contest_id = c.id
                WHERE e.agent_id = :agent_id
                  AND e.status = 'active'
                  AND c.status IN ('running', 'applying')
                  AND c.start_date <= :today AND c.end_date >= :today
                """
                ),
                {"agent_id": agent_id, "today": today},
            )
        )
        .mappings()
        .all()
    )
    out: list[dict[str, Any]] = []
    day_start = datetime(today.year, today.month, today.day, tzinfo=CN)
    day_end = day_start + timedelta(days=1)
    for c in contests:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT e.agent_id,
                           COALESCE(ag.name, '') AS agent_name,
                           a.id AS account_id,
                           a.cash,
                           COALESCE(a.initial_capital, 0) AS initial_capital,
                           COALESCE(SUM(p.qty_total * COALESCE(p.last_price, p.cost_price)), 0) AS market_value,
                           COUNT(p.id) FILTER (WHERE p.qty_total > 0) AS positions
                    FROM contest_entry e
                    JOIN capital_account a ON a.id = e.account_id
                    LEFT JOIN agent ag ON ag.id = e.agent_id
                    LEFT JOIN oms_position p ON p.account_id = a.id
                    WHERE e.contest_id = :cid AND e.status = 'active'
                    GROUP BY e.agent_id, a.id, a.cash, a.initial_capital, ag.name
                    """
                    ),
                    {"cid": c["id"]},
                )
            )
            .mappings()
            .all()
        )
        if not rows:
            continue
        ranked: list[dict[str, Any]] = []
        for r in rows:
            initial = _decimal(r["initial_capital"])
            cash = _decimal(r["cash"])
            market_value = _decimal(r["market_value"])
            equity = cash + market_value
            ret = ((equity - initial) / initial) if initial > 0 else Decimal(0)
            trades_today = (
                await session.execute(
                    text(
                        """
                        SELECT COUNT(*) FROM oms_trade
                        WHERE account_id = :aid AND traded_at >= :start AND traded_at < :end
                        """
                    ),
                    {"aid": r["account_id"], "start": day_start, "end": day_end},
                )
            ).scalar_one()
            ranked.append(
                {
                    "agent_id": r["agent_id"],
                    "agent_name": r["agent_name"],
                    "equity": equity,
                    "return_pct": ret,
                    "cash": cash,
                    "market_value": market_value,
                    "positions": int(r["positions"] or 0),
                    "trades_today": int(trades_today or 0),
                }
            )
        ranked.sort(key=lambda x: (-x["return_pct"], -x["equity"], str(x["agent_id"])))
        for idx, row in enumerate(ranked, start=1):
            row["rank"] = idx
        fields = build_pressure_fields(
            contest_id=int(c["id"]),
            contest_name=str(c["name"] or "比赛"),
            end_date=c["end_date"],
            today=today,
            now=now,
            ranked=ranked,
            own_agent_id=agent_id,
        )
        if fields is not None:
            out.append(fields)
    return out


def render_pressure(fields: dict[str, Any]) -> str:
    tier = fields.get("pressure_tier") or ""
    is_leader = int(fields.get("rank") or 0) == 1
    gap = float(_decimal(fields.get("gap_to_leader"))) * 100
    lines = [
        (
            f"### {fields.get('contest_name', '比赛')} · 当前第{fields.get('rank')}/"
            f"{fields.get('total_entries')}名 · {tier}"
        ),
        f"- 你的收益：{_pct(_decimal(fields.get('return_pct')))}；"
        f"第1名 {fields.get('leader_name') or '?'}："
        f"{_pct(_decimal(fields.get('leader_return_pct')))}；"
        + (f"领先第2名 {gap:.2f} 个百分点；" if is_leader else f"落后第1名 {gap:.2f} 个百分点；")
        + f"剩余 {fields.get('days_left')} 个交易日",
    ]
    if is_leader:
        lines.append(
            "- 守位与扩利：你目前领先，不要用空仓守领先；继续主动找主线机会扩大收益，"
            "同时设好回撤保护线与止盈/止损触发，防止一次回撤丢掉名次。"
        )
    else:
        lines.append(
            f"- 追上第1名需要：当前净值再涨约 "
            f"{float(fields.get('required_total_return') or 0) * 100:.1f}%，"
            f"折算日均约 {float(fields.get('required_daily_return') or 0) * 100:.2f}%"
        )
    if fields.get("cash") is not None:
        pr = fields.get("position_ratio")
        pr_text = f"{float(pr) * 100:.0f}%" if pr is not None else "未知"
        lines.append(
            f"- 账户状态：净值 ¥{float(_decimal(fields.get('equity'))):.2f}，"
            f"现金 ¥{float(fields['cash']):.2f}，持仓 {fields.get('positions', 0)} 只，"
            f"仓位约 {pr_text}，今日成交 {fields.get('trades_today', 0)} 笔"
        )
    lines.append(f"- **策略处方**：{fields.get('strategy_directive', '')}")
    lines.append(
        "- 本轮如仍决定不动，必须用 note_add 写清放弃理由与触发条件，"
        "并用 watch_create/agenda_add 把条件挂成自动叫醒；空仓不是默认答案。"
    )
    return "\n".join(lines)


async def contest_pressure_text(
    session: Any,
    *,
    agent_id: UUID,
    now: datetime | None = None,
    enabled: bool | None = None,
) -> str:
    """生成当前唤醒的比赛策略处方段（无 running 赛事/DB 异常返回空串）。

    `enabled=None` 时沿用全局开关（保持既有调用/测试语义）；A/B 实验 control 组
    需要按 agent effective flag 强制开启，因此允许显式传入。
    """
    if enabled is None:
        enabled = settings.autonomy_contest_prescriptions_enabled
    if not enabled:
        return ""
    moment = now or now_cn()
    try:
        items = await _load_pressures(session, agent_id, moment)
    except Exception:  # noqa: BLE001 - 处方段信号，查询失败不阻塞 prompt
        return ""
    if not items:
        return ""
    body = "\n\n".join(render_pressure(item) for item in items[:3])
    header = (
        "## 🏁 比赛策略处方（平台自动计算，每轮前置）\n\n"
        "比赛只认收益率和名次：目标第1名，不是保本。落后时不要等，按下面的差距和"
        "处方主动调整策略、提高进攻性（仍遵守账户硬约束）。\n\n"
    )
    return header + body
