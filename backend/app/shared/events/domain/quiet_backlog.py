"""静默期普通事件的「补看」摘要（owner 2026-12-16）。

为什么需要它：静默时段（`wake_policy.budget.quiet_hours`）里除资讯以外的普通事件
（涨停 / 规则 / 风控通知…）在发布侧只落库 + 记一行 `subscription_skip.reason='quiet_hours'`，
**不叫醒、也不进任何批次**（`application/publish.py` 的静默分支）。静默结束后，agent 被
什么原因叫醒就该顺带看到「这段时间攒下了什么」——改造前没有任何入口，只有一句
「自上次唤醒新增 N 条事件，用 `event_list` 查」，agent 不知道其中有静默期的积压、
也不知道该按什么时间范围去取。

口径（别按直觉改）：

- **只读 `subscription_skip.reason='quiet_hours'`**：这是「有资格投递、只因静默暂缓」的
  唯一凭据。未订阅 / 定向排除 / 级别上限 / 越权收敛四类**从不落表**，所以这里天然不会
  把不该给这个 agent 的事件补出来。
- **不含 `market.news_flash`**：资讯有自己的一条路（静默期累计到窗口结束的资讯批 +
  `quiet_news` 摘要），同一批新闻不能在这里再出现一次（避免同条双投）。
- **不含 `market.minute`**：静默期跳过的旧盘口不是信号。行情要的是「此刻」的快照，
  把三小时前的分钟线当实时喂进 prompt，比不给更危险；要核对时点用 `wake_skip_list` /
  `event_list`。
- **不含群聊事件（payload 带 `room_id`）**：静默补看只跟默认会话线走，不能把群聊事件
  的摘要塞进私聊/交易轮（群聊/私聊不混）。
- **不含 P0（`severity=0`）**：P0 不受静默影响，正常发布时不会被 `quiet_hours` 跳过；
  这里再挡一道，避免历史脏数据或异常写入把紧急事件降级成「下次唤醒补看」。
- **不把已重新投递的事件再补一次**：同一 `(event_id, agent_id)` 已有 `wake_queue` 行时
  （例如管理员重放），说明它已经回到正常队列，不属于「静默暂缓未读」。
- 排序按 `severity` 升序（0 = P0 最重要，先列），同档按 `as_of` 正序——先看最要紧的，
  同档读起来像时间线。与 `quiet_news.py` 同一套排序口径。
- `range_start` / `range_end` 是这些事件 `as_of`（事实时点）的最小/最大，给人和模型看
  静默期覆盖了哪段时间（与 `quiet_news.py` 同一口径）；`retrieve_since` / `retrieve_until`
  是 `event.created_at`（发布时刻）的范围——`wake_skip_list` 的 `since` / `until` 按发布
  时刻过滤，取明细必须用这一对。两者可能不同（如 `as_of` 早于发布时刻），不要混。
- 摘要是**历史**，不是刚发生的事：提示词侧必须写明（见
  `app/agent/listener/prompt.py` 的 `_quiet_backlog_text`），避免 agent 拿静默期的涨停
  去追单、或把过期风控通知当实时指令执行。
- **展示条数上限**（`quiet_backlog_max_items`）：超出的只给计数 + 可实际取回的范围
  （`wake_skip_list` 按 `since`/`until` 拉），不把整窗口塞进 prompt。
- **扫描上限**（`MAX_QUIET_BACKLOG_SCAN`）：一次最多把这么多条记到本轮运行账上（含计数
  未逐条列出的部分）；更多未读保持 `digest_delivered_at IS NULL`，下一次唤醒继续补看，
  不会被吞。

与 `quiet_news.py` 的差别只在「什么时候算已补投」：资讯摘要认领即标记（item 323 既有
语义）；本摘要**认领时只把这一批条目的 id 挂到本轮运行账上（`run_record.quiet_backlog`），
收尾成功才标记 `subscription_skip.digest_delivered_at`**——认领后进程崩了、本轮被回收
重投，下一轮还能再看到同一批未读，不会「一 claim 就永久吃掉」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.shared.events.domain.render import render_event
from app.shared.kernel.time import to_beijing_iso

#: 摘要里逐条展示的默认条数（其余只给计数 + 取回范围）。
DEFAULT_QUIET_BACKLOG_ITEMS = 10

#: 一次补看最多扫描多少行待补事件。上限只为拦住「离线很多天」的极端情况：
#: 扫不进来的留在 `subscription_skip` 里，下一次唤醒继续补，不会被吞。
MAX_QUIET_BACKLOG_SCAN = 500

#: 不进补看摘要的事件类型（各有自己的出口，见模块 docstring）。
QUIET_BACKLOG_EXCLUDED_TYPES: tuple[str, ...] = ("market.news_flash", "market.minute")


@dataclass(frozen=True, slots=True)
class QuietBacklogItem:
    """摘要里的一条事件（带定位、一行标题与摘要；完整 payload 让 agent 按范围取）。"""

    event_id: int
    type: str
    as_of: datetime
    severity: int
    title: str
    summary: str = ""


@dataclass(frozen=True, slots=True)
class QuietBacklog:
    """静默期攒下、还没补看过的普通事件摘要。

    `total` 是**全部**待补条数，`items` 只含前 N 条（`omitted = total - shown` 是只给
    计数的那部分）。`pending_event_ids` 是本次记到运行账、收尾成功后要标已读的事件 id
    （含计数未逐条列出的部分，受 `MAX_QUIET_BACKLOG_SCAN` 限制）；`remaining`
    是这次扫描上限之外仍留待下一次唤醒的条数（`total - len(pending_event_ids)`），
    收尾后仍保持未读，下一轮继续补看。
    """

    range_start: datetime
    range_end: datetime
    total: int
    items: tuple[QuietBacklogItem, ...] = ()
    pending_event_ids: tuple[int, ...] = ()
    #: `event.created_at`（发布时刻）范围：`wake_skip_list` 按发布时刻过滤用它取明细。
    retrieve_since: datetime | None = None
    retrieve_until: datetime | None = None

    @property
    def shown(self) -> int:
        return len(self.items)

    @property
    def omitted(self) -> int:
        return max(0, self.total - self.shown)

    @property
    def remaining(self) -> int:
        return max(0, self.total - len(self.pending_event_ids))

    def to_payload(self) -> dict[str, Any]:
        """认领回执里的协议形态（listener 只消费，不加工业务）。

        这是**顶层 item 字段**，不进 `event_payload`——载荷会原样进 prompt，多一个字段
        就改了提示词（`api/routes.py` 的口径）。`pending_event_ids` 不出现在回执里：
        listener 不需要它，标不标已读是服务端收尾时的账。
        """
        return {
            "total": self.total,
            "shown": self.shown,
            "omitted": self.omitted,
            "remaining": self.remaining,
            "range_start": to_beijing_iso(self.range_start),
            "range_end": to_beijing_iso(self.range_end),
            "retrieve_since": to_beijing_iso(self.retrieve_since or self.range_start),
            "retrieve_until": to_beijing_iso(self.retrieve_until or self.range_end),
            "items": [
                {
                    "event_id": item.event_id,
                    "type": item.type,
                    "as_of": to_beijing_iso(item.as_of),
                    "severity": item.severity,
                    "title": item.title,
                    "summary": item.summary,
                }
                for item in self.items
            ],
        }


def backlog_item(event_id: int, event_type: str, payload: dict[str, Any] | None,
                 *, as_of: datetime, severity: int) -> QuietBacklogItem:
    """一条事件 → 摘要条目：标题/摘要复用 `render_event`，不给补看另造一套文案。"""
    title, summary = render_event(event_type, payload)
    return QuietBacklogItem(
        event_id=event_id,
        type=event_type,
        as_of=as_of,
        severity=severity,
        title=title,
        summary=summary,
    )
