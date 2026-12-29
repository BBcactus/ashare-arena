"""三级 token 硬闸：单 run / 单 agent 日 / 单 room 日（item 111 / S1）。

三道闸位置不同，是因为能拦的时机不同：

| 级别 | 在哪拦 | 拦不住会怎样 |
|---|---|---|
| 单 run | listener 流式解析里，超了直接杀进程树 | 一轮就能烧穿日预算 |
| 单 agent 日 | 投递侧（publish 入队）+ 认领侧（claim） | 一个 agent 把全平台额度吃掉 |
| 单 room 日 | 认领侧按 `event_payload.room_id` 汇总 | 一个群聊 @所有人 × N 个 agent 反复空转 |

两个口径决定，别按直觉改：

1. **白名单只放过「人的直接指令」与「安全事件」**（`human.directive` / `risk.*` /
   `system.kill_switch` / `contest.eliminated`）。owner 在对话里说话不能被预算静音，
   风控熔断同理。`agent.self_trigger`、`market.*`、`schedule.*` 这类低优先级一律进闸——
   agent 自己造的事件没有资格吃掉人的额度。
2. **没计量的轮次不算 0**。超时收尸、listener 没上报、CLI 不吐 usage 的 run，
   `run_record.token_billed` 落的是 `unmeasured_run_tokens` 的估算值。宁可多算一笔，
   也不能让「不知道」变成「免费」——这正是 item 111 里 `token_used` 恒 0 的病根。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from app.shared.events.domain.usage import TokenUsage
from app.shared.kernel.time import CN_TZ

#: 默认单 run 上限：一次唤醒烧到 200 万 token 基本只剩空转（正常一轮 2–5 万）
DEFAULT_MAX_RUN_TOKENS = 2_000_000
#: 单 agent 日上限（owner 定：默认 100M 不动；`wake_policy.budget.max_tokens_per_day` 可覆盖）
DEFAULT_MAX_AGENT_TOKENS_PER_DAY = 100_000_000
#: 单 room 日上限：一个群聊里 N 个 agent 共享（默认取 agent 档的 2 倍）
DEFAULT_MAX_ROOM_TOKENS_PER_DAY = 200_000_000
#: 未计量轮次的记账估算：一轮真实 run 的实测中位数在 2–5 万，取 5 万当上限侧估算
DEFAULT_UNMEASURED_RUN_TOKENS = 50_000

#: 越限错误码（listener / 前端 / 日志统一用这一个词，别自造同义词）
CODE_TOKEN_BUDGET = "token_budget"

LEVEL_RUN = "run"
LEVEL_AGENT_DAY = "agent_day"
LEVEL_ROOM_DAY = "room_day"

#: 不受「agent 日限额」拦的事件类型：人的指令与安全事件
EXEMPT_TYPES: frozenset[str] = frozenset(
    {"human.directive", "system.kill_switch", "contest.eliminated"}
)
#: 前缀豁免：风控全家（止损/止盈/越权/熔断）都是安全链路
EXEMPT_PREFIXES: tuple[str, ...] = ("risk.",)


def _quiet_window(raw: Any) -> tuple[int, int] | None:
    """`quiet_hours=[start, end]`（上海小时）→ 元组；不合法或空窗口返回 `None`。

    `start == end` 按「不静默」处理（空区间），不是「静默 24 小时」——写反了不该
    让一个 agent 整天收不到唤醒。
    """
    if not isinstance(raw, list | tuple) or len(raw) != 2:
        return None
    try:
        start, end = (int(item) for item in raw)
    except (TypeError, ValueError):
        return None
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        return None
    return start, end


def _in_quiet_hours(moment: datetime, window: tuple[int, int]) -> bool:
    """上海墙上时间是否落在静默窗口里（`[23, 8]` 这种跨零点也算）。"""
    start, end = window
    hour = moment.astimezone(CN_TZ).hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def quiet_until(moment: datetime, budget: dict[str, Any]) -> datetime | None:
    window = _quiet_window(budget.get("quiet_hours"))
    if window is None or not _in_quiet_hours(moment, window):
        return None
    local = moment.astimezone(CN_TZ)
    end = local.replace(hour=window[1], minute=0, second=0, microsecond=0)
    return end if end > local else end + timedelta(days=1)


def day_start(moment: datetime) -> datetime:
    """当日 00:00（上海）——日预算的窗口起点。

    不用 `now - 24h` 也不用 UTC 日：A股与用户都在东八区，跨零点时「今天烧了多少」
    必须按用户看到的日历翻页。
    """
    local = moment.astimezone(CN_TZ)
    return datetime.combine(local.date(), time.min, tzinfo=CN_TZ)


def budget_exempt_reason(event_type: str, origin: str = "") -> str | None:
    """这条事件能不能越过「agent 日限额」。返回豁免理由（写进回执/日志），不豁免返回 None。

    `origin` 只用来区分「人的指令」的来源（owner 对话 `human:{id}`、群聊 `human:room`），
    两类都放过——群聊自己另有 room 日限额兜着，不吃 agent 档的额度。
    """
    if event_type in EXEMPT_TYPES:
        return "owner_directive" if event_type == "human.directive" else "safety"
    if event_type.startswith(EXEMPT_PREFIXES):
        return "safety"
    return None


def billed(
    usage: TokenUsage | None,
    *,
    token_used: int = 0,
    unmeasured_run_tokens: int | None = None,
) -> tuple[TokenUsage, int]:
    """收尾入账口径（仓储与测试假实现共用，别各写一份）。

    - 调用方给了归一后的 `usage` → 用它；
    - 只给了总数（旧 listener / 存量代码）→ 当实测值记，不编造 input/output 拆分；
    - 什么都没给 → **未计量**，按 `unmeasured_run_tokens` 记一笔估算（不是 0）。
    返回 `(归一后的 usage, 计入预算的 token 数)`。
    """
    resolved = usage or TokenUsage.legacy(token_used)
    return resolved, resolved.charge(
        unmeasured_run_tokens or DEFAULT_UNMEASURED_RUN_TOKENS
    )


def limit_from_policy(budget: Mapping[str, Any] | None, key: str, default: int) -> int:
    """读 `wake_policy.budget` 里的整数限额；0 表示不限，缺省 / 脏数据 / 负数回落默认值。

    脏数据不当 0（= 不限额）：读错一个字段不该让整条链路失声。
    """
    if not budget:
        return default
    raw = budget.get(key)
    if raw is None or isinstance(raw, bool):
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


@dataclass(frozen=True, slots=True)
class BudgetLimits:
    """三级限额的取值快照（配置读一次就定死，一次请求里不再变）。"""

    max_run_tokens: int = DEFAULT_MAX_RUN_TOKENS
    max_agent_tokens_per_day: int = DEFAULT_MAX_AGENT_TOKENS_PER_DAY
    max_room_tokens_per_day: int = DEFAULT_MAX_ROOM_TOKENS_PER_DAY
    unmeasured_run_tokens: int = DEFAULT_UNMEASURED_RUN_TOKENS

    @classmethod
    def from_settings(cls, settings: Any) -> BudgetLimits:
        """按 `app/core/config.py` 的 Settings 组装（测试可直接构造，不依赖配置）。"""
        return cls(
            max_run_tokens=int(
                getattr(settings, "budget_max_run_tokens", DEFAULT_MAX_RUN_TOKENS)
            ),
            max_agent_tokens_per_day=int(
                getattr(
                    settings,
                    "budget_agent_tokens_per_day",
                    DEFAULT_MAX_AGENT_TOKENS_PER_DAY,
                )
            ),
            max_room_tokens_per_day=int(
                getattr(settings, "budget_room_tokens_per_day", DEFAULT_MAX_ROOM_TOKENS_PER_DAY)
            ),
            unmeasured_run_tokens=int(
                getattr(settings, "budget_unmeasured_run_tokens", DEFAULT_UNMEASURED_RUN_TOKENS)
            ),
        )

    def with_policy(self, budget: Mapping[str, Any] | None) -> BudgetLimits:
        """按 agent 的 `wake_policy.budget` 覆盖 agent 日档（其它档不受单 agent 配置影响）。"""
        return BudgetLimits(
            max_run_tokens=self.max_run_tokens,
            max_agent_tokens_per_day=limit_from_policy(
                budget, "max_tokens_per_day", self.max_agent_tokens_per_day
            ),
            max_room_tokens_per_day=self.max_room_tokens_per_day,
            unmeasured_run_tokens=self.unmeasured_run_tokens,
        )


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    """一次闸门判定。`allowed=False` 时带够证据：哪一级、上限多少、用了多少、什么时候重置。"""

    allowed: bool
    level: str = ""
    code: str = ""
    limit: int = 0
    used: int = 0
    detail: str = ""

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def as_dict(self) -> dict[str, Any]:
        """进 API 回执 / 事件载荷的形态（字段名 snake_case，与其它契约一致）。"""
        return {
            "code": self.code,
            "level": self.level,
            "limit": self.limit,
            "used": self.used,
            "remaining": self.remaining,
            "detail": self.detail,
        }


#: 通过（不限额或没用完）的统一回执
ALLOWED = BudgetVerdict(allowed=True)


def evaluate_daily(*, level: str, limit: int, used: int) -> BudgetVerdict:
    """日限额判定（agent 档与 room 档共用；两档只是汇总维度不同）。

    `used` 传**计入预算的总量**（`token_billed` 求和）：未计量轮次的估算在收尾时
    已经并按每次估算记进账里，这里不再重复加。
    """
    if limit <= 0:
        return ALLOWED
    if used < limit:
        return BudgetVerdict(allowed=True, level=level, limit=limit, used=used)
    return BudgetVerdict(
        allowed=False,
        level=level,
        code=CODE_TOKEN_BUDGET,
        limit=limit,
        used=used,
        detail=f"{level} 当日已用 {used} ≥ 上限 {limit}",
    )


def evaluate_run(*, limit: int, observed_tokens: int) -> BudgetVerdict:
    """单 run 判定（listener 侧掐断用；服务端只做展示与事后核对）。"""
    if limit <= 0 or observed_tokens < limit:
        return BudgetVerdict(allowed=True, level=LEVEL_RUN, limit=limit, used=observed_tokens)
    return BudgetVerdict(
        allowed=False,
        level=LEVEL_RUN,
        code=CODE_TOKEN_BUDGET,
        limit=limit,
        used=observed_tokens,
        detail=f"单 run 已用 {observed_tokens} ≥ 上限 {limit}",
    )
