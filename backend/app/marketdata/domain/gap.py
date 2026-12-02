"""采集缺口（market_data_gap）领域模型与端口（P3.3）。

设计口径（docs/design/marketdata-multisource-architecture.md §6.2）：
- 只记**调度数据点**：一次采集任务失败/空结果写一行，按
  `(trade_date, data_point, code, source)` 幂等累加 `attempts`；
- 恢复后把未解决行置 `resolved_at`，不删行（保留 `MARKETDATA_GAP_RETENTION_DAYS`）；
- 缺口行是给管理端和数据健康看的**事实**，不是给 agent 的实时错误；
  实时读请求失败只更新源健康，不写缺口。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Protocol

#: 允许的 error_type 取值（写库前归一，避免同一类错误出现多个叫法）。
GAP_ERROR_TYPES = frozenset(
    {
        "timeout",
        "http_5xx",
        "rate_limited",
        "blocked",
        "empty",
        "insufficient_rows",
        "parse_error",
        "all_sources_failed",
    }
)

_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("timeout", ("超时", "timeout", "timed out")),
    ("rate_limited", ("限流", "429", "rate limit", "too many requests")),
    ("http_5xx", ("500", "502", "503", "504", "5xx", "server error")),
    ("blocked", ("封禁", "blocked", "forbidden", "403")),
    ("insufficient_rows", ("insufficient_rows", "根数不足", "不足以覆盖")),
    ("parse_error", ("解析", "parse", "json", "格式")),
    ("empty", ("空", "empty", "无数据", "没有数据")),
)


def classify_error(text: str | None) -> str:
    """把错误文案归一到 `GAP_ERROR_TYPES`；认不出就按全源失败处理。"""
    if not text:
        return "all_sources_failed"
    lowered = text.lower()
    for error_type, markers in _MARKERS:
        if any(marker in lowered for marker in markers):
            return error_type
    return "all_sources_failed"


@dataclass(frozen=True, slots=True)
class SourceAttempt:
    """一次源尝试（写进 gap.detail，供管理端看清试过谁）。"""

    source: str
    error_kind: str
    latency_ms: int | None = None


@dataclass(frozen=True, slots=True)
class GapRecord:
    trade_date: date
    data_point: str
    error_type: str
    code: str = ""
    source: str = ""
    attempts: int = 1
    first_seen_at: datetime | None = None
    last_seen_at: datetime | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    trace_id: str = ""


class GapRecorderPort(Protocol):
    """缺口记录端口：实现方独立事务，写失败只告警，不影响采集主流程。"""

    async def record(
        self,
        *,
        trade_date: date,
        data_point: str,
        error_type: str,
        code: str = "",
        source: str = "",
        detail: dict[str, Any] | None = None,
        trace_id: str = "",
        now: datetime | None = None,
    ) -> bool:
        """写一行缺口；返回 True 表示这是本轮第一次出现（可发 data_gap 事件）。"""
        ...

    async def resolve(
        self,
        *,
        trade_date: date,
        data_point: str,
        code: str = "",
        now: datetime | None = None,
    ) -> int:
        """把 `(trade_date, data_point, code)` 的未解决行置为已解决，返回行数。"""
        ...
