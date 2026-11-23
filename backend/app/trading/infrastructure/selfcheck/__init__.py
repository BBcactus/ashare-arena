"""运维自检探针（只读）：数据库 / 事件流 / 采集链路 / 撮合 / 调度器 / 本金池。

`build_selfcheck_probes` 是 `main.py` 唯一的装配入口：路由只拿到装配好的
`RunSelfCheck`，不自己 new 探针。
"""

from __future__ import annotations

from app.trading.domain.ports import SelfCheckPort
from app.trading.infrastructure.selfcheck.capital_pool import CapitalPoolSelfCheck
from app.trading.infrastructure.selfcheck.collection import (
    CollectionSelfCheck,
    SchedulerHealthPort,
)
from app.trading.infrastructure.selfcheck.database import DatabaseSelfCheck
from app.trading.infrastructure.selfcheck.event_stream import EventStreamSelfCheck
from app.trading.infrastructure.selfcheck.matching import (
    MatcherHealthPort,
    MatchingSelfCheck,
)
from app.trading.infrastructure.selfcheck.scheduler import SchedulerSelfCheck


def build_selfcheck_probes(
    *,
    scheduler: SchedulerHealthPort | None,
    matcher: MatcherHealthPort | None,
) -> tuple[SelfCheckPort, ...]:
    return (
        DatabaseSelfCheck(),
        EventStreamSelfCheck(),
        CapitalPoolSelfCheck(),
        CollectionSelfCheck(scheduler),
        MatchingSelfCheck(matcher),
        SchedulerSelfCheck(scheduler),
    )


__all__ = [
    "CapitalPoolSelfCheck",
    "CollectionSelfCheck",
    "DatabaseSelfCheck",
    "EventStreamSelfCheck",
    "MatchingSelfCheck",
    "SchedulerSelfCheck",
    "build_selfcheck_probes",
]
