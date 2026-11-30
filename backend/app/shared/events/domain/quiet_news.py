"""静默期资讯摘要（owner 2026-11-30）：静默窗口结束后第一次唤醒，把「静默期内没成批
投递的资讯」补进这次的唤醒上下文。

为什么需要它：静默期资讯按 item 323 的语义累计到窗口结束再投，但**修复前**被
`quiet_hours` 跳过的事件只落了库、从未进过任何资讯批——agent 永远看不到。这里按
`subscription_skip.reason='quiet_hours'` 把这类事件找回来，窗口结束后第一次唤醒附一份
摘要（总条数 + 按重要度取前 N 条），并在同一事务里标记已投递：同一窗口每个 agent 只附一次。

口径（别按直觉改）：
- 只收 `market.news_flash`。其它类型的静默跳过事件本来就能用 `event_list` 读到，
  不必占用唤醒 prompt 的 token。
- 排序按 `severity` 升序（0 = P0 最重要，先列），同档按 `as_of` 正序——先看最要紧的，
  同档按发生时间读起来像时间线。
- 摘要是**历史资讯**，不是实时行情；提示词侧必须写明（见
  `app/agent/listener/prompt.py` 的 `_quiet_news_text`），避免 agent 当成刚发生的新闻追单。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.shared.events.domain.render import news_source_label

#: 静默跳过的原因码（发布侧 `publish.py` 与基础设施层共用；基础设施不能反向 import
#: application，所以常量落在 domain）。
QUIET_HOURS_SKIP_REASON = "quiet_hours"

#: 摘要里逐条展示的默认条数（其余只给计数；正文让 agent 用 `news_get` 按编号拉）。
DEFAULT_QUIET_NEWS_DIGEST_ITEMS = 10


@dataclass(frozen=True, slots=True)
class QuietNewsItem:
    """摘要里的一条资讯（只带时间和标题，正文不进 prompt）。"""

    event_id: int
    news_id: int | None
    as_of: datetime
    title: str
    source: str
    severity: int


@dataclass(frozen=True, slots=True)
class QuietNewsDigest:
    """静默期累计、未成批投递的资讯摘要。

    `total` 是全部条数，`items` 只含前 N 条（`omitted = total - shown` 是只给计数的部分）。
    `range_start` / `range_end` 是这批资讯实际覆盖的时间范围——正常情况就是一个静默窗口
    的起止；agent 离线跨了好几个窗口时也会如实展成更大的区间，不编造窗口边界。
    """

    range_start: datetime
    range_end: datetime
    total: int
    items: tuple[QuietNewsItem, ...] = ()

    @property
    def shown(self) -> int:
        return len(self.items)

    @property
    def omitted(self) -> int:
        return max(0, self.total - self.shown)

    def to_payload(self) -> dict[str, Any]:
        """认领回执里的协议形态（listener 只消费，不加工业务）。

        这是**顶层 item 字段**，不进 `event_payload`——载荷会原样进 prompt，多一个字段
        就改了提示词（`api/routes.py` 的口径）。
        """
        return {
            "total": self.total,
            "shown": self.shown,
            "omitted": self.omitted,
            "range_start": self.range_start.isoformat(),
            "range_end": self.range_end.isoformat(),
            "items": [
                {
                    "event_id": item.event_id,
                    "news_id": item.news_id,
                    "as_of": item.as_of.isoformat(),
                    "title": item.title,
                    "source": item.source,
                    "source_label": news_source_label(item.source),
                    "severity": item.severity,
                }
                for item in self.items
            ],
        }
