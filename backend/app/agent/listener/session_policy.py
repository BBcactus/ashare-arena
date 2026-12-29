"""会话续用策略：由服务端按 agent 下发，listener 只读执行。

三种模式（`docs/agent-listener.md` §13.8.1、`docs/design/agent-proactive-memory.md` §2.8）：

- `continuous`：一直复用，跨北京自然日也不换（默认）。跨日后由本轮 prompt 的
  「跨日刷新」段告诉 agent 现在的时间和交易日，事实仍以工具 `as_of` 为准。
- `daily`：北京自然日一变就换新会话——0 点后第一轮带最小交接卡重建。
- `idle`：空闲超过 `idle_minutes` 分钟就换；未超时继续复用。

策略是**配置**，不是环境总开关：`ARENA_ACP_REUSE=0` / `ARENA_ACP_ROTATE_TOKENS`
仍然只作本机排障覆盖（显式写才生效），不替代 agent 自己的设置。

本模块是纯函数，不 import daemon / 服务端应用层：解析、判定、给人看的原因都在这，
daemon 只负责把结果接进轮次边界。
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

CN_TZ = timezone(timedelta(hours=8))

MODE_CONTINUOUS = "continuous"
MODE_DAILY = "daily"
MODE_IDLE = "idle"
SESSION_MODES = (MODE_CONTINUOUS, MODE_DAILY, MODE_IDLE)
DEFAULT_SESSION_MODE = MODE_CONTINUOUS

MODE_LABELS = {
    MODE_CONTINUOUS: "持续复用",
    MODE_DAILY: "每日重建",
    MODE_IDLE: "空闲后重建",
}

MAX_IDLE_MINUTES = 7 * 24 * 60


@dataclass(frozen=True, slots=True)
class SessionPolicy:
    """一个 agent 的有效会话策略；`raw` 保留服务端下发的原文，便于 Admin 对照。"""

    mode: str = DEFAULT_SESSION_MODE
    idle_minutes: int = 0
    reuse_enabled: bool = True
    rotate_tokens: int = 0
    handoff_turns: int = 0
    raw: Mapping[str, Any] | None = None

    @property
    def label(self) -> str:
        return MODE_LABELS.get(self.mode, self.mode)


def _as_int(value: Any, default: int, *, minimum: int = 0, maximum: int = 1_000_000_000) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed < minimum:
        return max(default, minimum)
    return min(parsed, maximum)


def _env_flag(env: Mapping[str, str], name: str) -> bool | None:
    raw = str(env.get(name, "") or "").strip().lower()
    if not raw:
        return None
    return raw not in {"0", "false", "off", "no"}


def parse_policy(
    raw: Mapping[str, Any] | None,
    *,
    enabled: bool = True,
    env: Mapping[str, str] | None = None,
    default_rotate_tokens: int = 0,
    default_handoff_turns: int = 0,
) -> SessionPolicy:
    """把服务端 `session_policy` JSON + 账户复用开关合成有效策略。

    脏值（未知 mode / 负数 / 非数字）按安全默认收口：未知模式退回 `continuous`，
    `idle_minutes` 夹到 `[0, 7*24*60]`；0 表示「没有配置空闲窗口」，此时 `idle` 模式
    退回 `continuous`，不会变成每轮重建。
    环境变量只做**本机覆盖**：`ARENA_ACP_REUSE` 显式给值才覆盖开关。`enabled=False`
    永远关闭复用（账户设置优先于本机排障开关）。
    """
    source = os.environ if env is None else env
    data: dict[str, Any] = dict(raw or {}) if isinstance(raw, Mapping) else {}
    mode = str(data.get("mode") or DEFAULT_SESSION_MODE).strip().lower()
    if mode not in SESSION_MODES:
        mode = DEFAULT_SESSION_MODE
    idle = _as_int(data.get("idle_minutes"), 0, minimum=0, maximum=MAX_IDLE_MINUTES)
    if mode == MODE_IDLE and idle <= 0:
        # 选了空闲模式却没给窗口 = 没有可执行条件，按持续复用跑，别静默变成每轮重建
        mode = MODE_CONTINUOUS
    rotate = _as_int(
        data.get("rotate_tokens"),
        default_rotate_tokens,
        minimum=0,
        maximum=1_000_000_000,
    )
    handoff = _as_int(
        data.get("handoff_turns"),
        default_handoff_turns,
        minimum=0,
        maximum=50,
    )
    env_reuse = _env_flag(source, "ARENA_ACP_REUSE")
    effective = bool(enabled) and (True if env_reuse is None else env_reuse)
    return SessionPolicy(
        mode=mode,
        idle_minutes=idle,
        reuse_enabled=effective,
        rotate_tokens=rotate,
        handoff_turns=handoff,
        raw=data,
    )


def _beijing_date(epoch: float) -> date:
    return datetime.fromtimestamp(epoch, tz=CN_TZ).date()


def policy_verdict(
    *,
    ended_at: float,
    now: float,
    policy: SessionPolicy,
) -> str:
    """按策略判断「是否该换新会话」；空串=可以复用，否则是给人看的原因。

    只评估时间/模式条件，不管记录是否存在、workdir 是否变——那些在
    `session_reuse.reuse_verdict` 里按更硬的条件先判。时间不可信时返回空串
    （保持「脏记录宁可继续用」的旧语义）。
    """
    if not math.isfinite(ended_at) or not math.isfinite(now):
        return ""
    # 结束时间明显在未来 = 记录/时钟被改过：不拿坏记录续用（与 reuse_verdict 同口径）
    if ended_at - now > 60:
        return "会话记录时间异常"
    if policy.mode == MODE_DAILY:
        if _beijing_date(ended_at) != _beijing_date(now):
            return "策略为每日重建，距上轮已跨北京自然日"
        return ""
    if policy.mode == MODE_IDLE and policy.idle_minutes > 0:
        age_minutes = (now - ended_at) / 60
        if age_minutes > policy.idle_minutes:
            return (
                f"策略为空闲后重建，距上轮结束 {age_minutes:.0f} 分钟"
                f"（上限 {policy.idle_minutes} 分钟）"
            )
    return ""


def context_refresh_text(ended_at: float, *, now: float) -> str:
    """跨北京自然日续用时必须显式给 agent 的「事实已过期」声明；同日返回空串。

    不换会话不等于不刷新事实：上一轮的「现在/今天/昨日」判断跨日就作废。这段放在
    每轮动态段里（不进静态 system），所以不会触发重建键变化。
    """
    if not math.isfinite(ended_at) or not math.isfinite(now):
        return ""
    previous = datetime.fromtimestamp(ended_at, tz=CN_TZ)
    current = datetime.fromtimestamp(now, tz=CN_TZ)
    if previous.date() == current.date():
        return ""
    return (
        f"- **跨日刷新**：上一会话结束于 {previous:%Y-%m-%d %H:%M}（北京时间），"
        f"现在是 {current:%Y-%m-%d %H:%M}（北京时间）。上一轮对「今天/昨日」、交易日、"
        "时段和行情的判断全部过期；今天是否交易日与当前时段以本轮「现在」行为准，"
        "日期、持仓、资金、涨停与规则等事实一律以本轮工具返回的 `as_of` 为准，"
        "不要沿用上一轮结论，也不要复制昨日行情。"
    )


def policy_summary(policy: SessionPolicy) -> dict[str, Any]:
    """给 API/前端/Admin 的稳定形状（不要直接把 dataclass 丢出去）。"""
    return {
        "mode": policy.mode,
        "mode_label": policy.label,
        "idle_minutes": policy.idle_minutes,
        "reuse_enabled": policy.reuse_enabled,
        "rotate_tokens": policy.rotate_tokens,
        "handoff_turns": policy.handoff_turns,
    }
