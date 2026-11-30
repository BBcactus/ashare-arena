"""参赛即订阅的事件集合（item 378，与 item 377 的赛事事件源对齐）。

报名变 active 时平台替 agent 订阅这批 `contest.*` 事件，赛期内不允许取消
（`subscription.contest_locked`）。集合放 domain 而不是 application，是因为
订阅锁的读取端在 infrastructure（`competition/infrastructure/subscription_lock.py`），
而 infrastructure 不能反过来 import application。

**为什么不含 `contest.status_changed`**：它描述的是「管理员推进状态机」，不是
「我这场比赛发生了什么」，而且订阅是**按事件类型**匹配（`wake_policy.subscribe_on`），
没有按 `contest_id` 过滤——订阅它就意味着别的赛事每次推进状态都会把本 agent 唤醒一次。
`contest.announced` / `finished` / `eliminated` 这些才是参赛者真正要知道的转折点。

**为什么包含 `CONTEST_AUTONOMY_EVENTS`（item 377 四类）**：开盘/收盘/名次变化/对手调仓
是自主循环的输入（`docs/agent-cycle-and-arena.md`），报名时 `_ensure_lifecycle_subscriptions`
本来就会连它们一起订；锁定的清单必须是「实际订了什么」的超集，否则 agent 能在赛期内把
这四类退掉，自主循环当场停摆，而用户看不出任何异常。
"""
from __future__ import annotations

from app.competition.domain.models import CONTEST_AUTONOMY_EVENTS

#: 报名成功即自动订阅、赛期内不可取消的比赛事件类型。
#: = 生命周期与报名转折点（10）+ 赛事事件源（4，item 377）。
CONTEST_SUBSCRIPTION_EVENTS: tuple[str, ...] = (
    "contest.joined",
    "contest.entry_requested",
    "contest.entry_approved",
    "contest.entry_rejected",
    "contest.entry_cancelled",
    "contest.announced",
    "contest.withdrawn",
    "contest.eliminated",
    "contest.cancelled",
    "contest.finished",
    *CONTEST_AUTONOMY_EVENTS,
)

#: 赛期内取消比赛事件订阅的错误码 / 文案（REST 与 MCP 共用一份）。
CONTEST_SUBSCRIPTION_LOCKED_CODE = "subscription.contest_locked"
CONTEST_SUBSCRIPTION_LOCKED_MESSAGE = "比赛期间不可取消比赛事件订阅"

__all__ = [
    "CONTEST_SUBSCRIPTION_EVENTS",
    "CONTEST_SUBSCRIPTION_LOCKED_CODE",
    "CONTEST_SUBSCRIPTION_LOCKED_MESSAGE",
]
