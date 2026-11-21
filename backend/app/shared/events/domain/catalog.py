"""事件类型目录（唯一事实来源：`docs/event-catalog.md`）。

**新增事件类型先改文档，再改这里**——不要在业务代码里临时发明 type。
`EVENT_SEVERITY` 是 type → severity 的注册表；发布时用它兜底 severity，
避免调用方漏传导致 P0 事件被当 P2 合并掉。
"""
from __future__ import annotations

from app.shared.events.domain.models import Severity

# type -> 默认 severity（0=P0 1=P1 2=P2）
EVENT_SEVERITY: dict[str, int] = {
    # market（行情）
    "market.limit_up": int(Severity.P1),
    "market.break_board": int(Severity.P0),
    "market.limit_down": int(Severity.P1),
    # 观察池标的触及涨跌停：定向给 watch 的 owner（watch 评估器产出）
    "market.watch_hit": int(Severity.P1),
    "market.sector_surge": int(Severity.P1),
    "market.lhb_publish": int(Severity.P2),
    "market.zt_pool_final": int(Severity.P2),
    "market.news_flash": int(Severity.P1),
    # risk（风控）
    "risk.mandate_violation": int(Severity.P0),
    "risk.stop_loss": int(Severity.P0),
    "risk.take_profit": int(Severity.P1),
    "risk.anomaly_pause": int(Severity.P0),
    "risk.daily_loss_limit": int(Severity.P0),
    # trading（交易）
    "trading.order_filled": int(Severity.P1),
    "trading.order_partial": int(Severity.P2),
    "trading.order_rejected": int(Severity.P1),
    "trading.order_cancelled": int(Severity.P2),
    "trading.order_expired": int(Severity.P2),
    "trading.t1_missed": int(Severity.P2),
    # agent（agent 自身）
    "agent.plan_invalidated": int(Severity.P0),
    "agent.agenda_due": int(Severity.P1),
    "agent.note_created": int(Severity.P2),
    "agent.idle": int(Severity.P2),
    "agent.wake_done": int(Severity.P2),
    # 生命周期：解绑（换引擎）/ 删除 / 启停用，定向给该 agent 的 listener 做本地清理或停跑
    "agent.unbound": int(Severity.P1),
    "agent.deleted": int(Severity.P0),
    "agent.status_changed": int(Severity.P1),
    # schedule（节律）
    "schedule.open": int(Severity.P1),
    "schedule.pre_plan": int(Severity.P1),
    "schedule.auction": int(Severity.P1),
    "schedule.close": int(Severity.P1),
    "schedule.reflect": int(Severity.P1),
    "schedule.research": int(Severity.P2),
    # system（系统）
    "system.config_changed": int(Severity.P2),
    "system.kill_switch": int(Severity.P0),
    "system.agent_connected": int(Severity.P2),
    # contest（比赛）
    "contest.eliminated": int(Severity.P0),
    "contest.joined": int(Severity.P2),
    "contest.entry_requested": int(Severity.P1),
    "contest.entry_approved": int(Severity.P1),
    "contest.entry_rejected": int(Severity.P1),
    "contest.entry_cancelled": int(Severity.P2),
    "contest.withdrawn": int(Severity.P2),
    "contest.cancelled": int(Severity.P1),
    "contest.leaderboard_update": int(Severity.P2),
    "contest.finished": int(Severity.P1),
    "contest.status_changed": int(Severity.P2),
    # human（人）
    "human.directive": int(Severity.P0),
    # 内部：agent 自建触发事件的兜底 type（按 security.md 限制每天 3 条）
    "agent.self_trigger": int(Severity.P2),
}

# P0 全订：这些事件默认推给对应 agent，不受预算裁剪
P0_SUBSCRIPTIONS: tuple[str, ...] = tuple(
    t for t, sev in EVENT_SEVERITY.items() if sev == int(Severity.P0)
)

# agent 不能自建的 schedule tick（防自激，见 security.md §四）
SCHEDULE_TYPES = frozenset(t for t in EVENT_SEVERITY if t.startswith("schedule."))


def severity_of(event_type: str) -> int:
    """取事件默认 severity；未注册类型按 P2 处理并保留原 type（便于审计发现漏注册）。"""
    return EVENT_SEVERITY.get(event_type, int(Severity.P2))


def is_registered(event_type: str) -> bool:
    return event_type in EVENT_SEVERITY


def match_type(pattern: str, event_type: str) -> bool:
    """订阅 pattern 匹配：支持精确与 `market.*` 通配。"""
    if pattern == event_type:
        return True
    if pattern.endswith("*"):
        return event_type.startswith(pattern[:-1])
    return False
