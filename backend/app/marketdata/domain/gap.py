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

#: `ToolResult.extra["gap_kind"]` 的取值：预期内的跳过，不是数据缺口。
#:
#: 例：`float-shares` 里待上市/申购中的新股（上游有、尚无上市日，本来就不该入库）、
#: `security-status` 里不在 `securities` 主表的非 A 股代码、上市日与上游冲突需人工核对。
#: 这些每天都会出现、且重试也不会变；当成 `all_sources_failed` 落 `market_data_gap`
#: 会逐日累积成永远无法 resolve 的异常（item 500）。采集器负责标出来，
#: `_record_gaps` 据此不写缺口，并把历史上同类未解决行合上。
EXPECTED_SKIP_GAP_KIND = "expected_skip"

#: 允许的 error_type 取值（写库前归一，避免同一类错误出现多个叫法）。
GAP_ERROR_TYPES = frozenset(
    {
        "timeout",
        "http_5xx",
        "rate_limited",
        "blocked",
        "empty",
        "insufficient_rows",
        # 批量接口里部分批次重试后仍失败（估值 ulist 分批采集）：其余批次已落库，
        # 不是全源失败，但也不能当「完整采到」。
        "batch_failed",
        # 单位守卫拒收（例如两融金额疑似亿元写成元）：既不是行数不足，也不是源全挂。
        "unit_mismatch",
        "parse_error",
        "all_sources_failed",
    }
)

_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # 全源失败先于源内标记：`AllSourcesUnavailable` 的文案会带 attempts 的
    # "timeout" / "502" 等字样，不能被它们抢走分类（否则 16:30 守卫只发 warn）。
    (
        "all_sources_failed",
        ("所有源均不可用", "所有源均失败", "all sources unavailable"),
    ),
    # 单位守卫先于 5xx/403：真实两融文案带原始金额，`1900500000000.0` 含 "500"、
    # `403000000000` 含 "403"，按文本 marker 的旧顺序会被误判成 http_5xx / blocked。
    ("unit_mismatch", ("unit_mismatch", "数量级不像", "不像「元」")),
    ("timeout", ("超时", "timeout", "timed out")),
    ("rate_limited", ("限流", "429", "rate limit", "too many requests")),
    ("http_5xx", ("500", "502", "503", "504", "5xx", "server error")),
    ("blocked", ("封禁", "blocked", "forbidden", "403")),
    ("batch_failed", ("batch_failed", "批次失败")),
    ("insufficient_rows", ("insufficient_rows", "根数不足", "不足以覆盖")),
    ("parse_error", ("解析", "parse", "json", "格式")),
    ("empty", ("空", "empty", "无数据", "没有数据")),
)


def classify_exception(exc: BaseException | None) -> str | None:
    """异常对象 → 结构化 `error_type`（可回传 `classify_error`）；认不出返回 None。

    调用方按异常类型传结构化类型，比事后解析中文文案可靠：`AllSourcesUnavailable`
    的 message 内嵌各源失败原因（timeout/502），文本 marker 无法区分「全源失败」
    与「单源超时」。
    """
    from app.shared.kernel.errors import AllSourcesUnavailable

    if isinstance(exc, AllSourcesUnavailable):
        return "all_sources_failed"
    return None


def classify_error(text: str | None, *, error_type: str | None = None) -> str:
    """把错误归一到 `GAP_ERROR_TYPES`；认不出就按全源失败处理。

    判定顺序（结构化优先，文本兜底）：
    1. 调用方显式传入的 `error_type`（异常类型 / `ToolResult.extra`）；
    2. `AllSourcesUnavailable` 的 `code`（`all_sources_unavailable`）→ `all_sources_failed`；
    3. 全源失败 canonical 文案；
    4. 单位守卫拒收（先于 5xx/403，避免金额数字抢分类）；
    5. 其它源内文本 marker；
    6. 认不出 → `all_sources_failed`。
    """
    if error_type:
        if error_type in GAP_ERROR_TYPES:
            return error_type
        if error_type == "all_sources_unavailable":
            return "all_sources_failed"
    if not text:
        return "all_sources_failed"
    lowered = text.lower()
    for kind, markers in _MARKERS:
        if any(marker in lowered for marker in markers):
            return kind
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
