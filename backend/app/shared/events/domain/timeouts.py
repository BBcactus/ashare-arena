"""长任务超时按任务类型分档（owner 2026-11-23：不是一刀切放宽）。

为什么分档：`run_record` 里 agent 会话和单次模型调用的正常时长差一个数量级，
用一个 1800s 卡所有类型，「跑得久的正常任务」和「真卡死的任务」分不开（2026-11-23
有 5 条 timeout 落在 1814–1824s，全是被统一阈值切掉的）。

**一个来源**：`core/config.py` 的 `task_timeout_tiers`（`类型=秒`）+ `task_timeout_default_seconds`。
回收点（唤醒代关 `ReapTimeouts`、采集任务孤儿回收 `abandon_running`、事件流自检的
`stale_runs` 计数）都从这里取上限，别在调用点写死秒数。

类型从会话号前缀识别（`wake:12` / `chat:abc` / `task_run:...`），因为 `run_record`
的写入方是 listener 与 `ClaimWakes`，前缀就是它们各自的开账约定；认不出的前缀落默认档，
日志里标 `limit_source=default`，方便以后补档。
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum

from app.shared.events.domain.liveness import RUN_HEARTBEAT_GRACE_SECONDS
from app.shared.events.domain.models import RunRecord
from app.shared.events.domain.ports import EventStorePort

logger = logging.getLogger(__name__)


class TaskKind(StrEnum):
    """会被判超时的任务类型（值即配置里的键名，也是日志里的 `kind`）。"""

    AGENT_WAKE = "agent_wake"  # agent 会话 / 长任务（深度研究、连续交易决策）
    MODEL_CALL = "model_call"  # 单次模型调用（一次问答、一次摘要）
    TASK_RUN = "task_run"  # 数据采集 / 定时任务
    UNKNOWN = "unknown"  # 前缀认不出：落默认档


#: 会话号前缀 → 任务类型；前缀是开账方的约定（`ClaimWakes` 开 `wake:`，listener 开其余）
SESSION_PREFIX_KINDS: Mapping[str, TaskKind] = {
    "wake": TaskKind.AGENT_WAKE,
    "chat": TaskKind.MODEL_CALL,
    "task_run": TaskKind.TASK_RUN,
}

#: 内置默认档：配置只覆盖想调的，没写的类型仍用这些值
DEFAULT_TIER_SECONDS: Mapping[TaskKind, int] = {
    # 长任务：放宽到 6 小时，跟原来的「硬上限」一致（30 分钟统一阈值才是病根）
    TaskKind.AGENT_WAKE: 6 * 3600,
    # 单次模型调用：1 小时（listener 本机 CLI 按平台下发的 run_timeout_seconds 中止，这里是平台侧兜底）
    TaskKind.MODEL_CALL: 3600,
    # 采集 / 定时任务：应当短，从 2 小时收紧到 30 分钟（正常采集是秒级）
    TaskKind.TASK_RUN: 1800,
}

#: 认不出类型时的默认档：宁可晚收（活性判据会先收掉真死的），也不要误杀长任务
DEFAULT_FALLBACK_SECONDS = DEFAULT_TIER_SECONDS[TaskKind.AGENT_WAKE]


def task_kind_of(session_id: str) -> TaskKind:
    """按会话号前缀判断任务类型；认不出就 `UNKNOWN`（调用方据此落默认档）。"""
    prefix, _, _ = session_id.partition(":")
    return SESSION_PREFIX_KINDS.get(prefix, TaskKind.UNKNOWN)


def parse_tiers(raw: str) -> dict[TaskKind, int]:
    """`agent_wake=21600,model_call=3600` → {TaskKind: 秒}。

    坏配置不该让服务起不来，但必须留痕：未知类型名、非正整数都跳过并 warning，
    效果只是回到内置默认档。`unknown` 不接受单独配档——它就是默认档。
    """
    tiers: dict[TaskKind, int] = {}
    for item in raw.replace(";", ",").split(","):
        name, sep, seconds = item.partition("=")
        name, seconds = name.strip(), seconds.strip()
        if not sep or not name:
            continue
        try:
            kind = TaskKind(name)
        except ValueError:
            logger.warning("task_timeout_tiers 里有未知任务类型 %r，已忽略", name)
            continue
        if kind is TaskKind.UNKNOWN:
            logger.warning(
                "task_timeout_tiers 不支持给 unknown 单独配档（它就是默认档），已忽略"
            )
            continue
        try:
            value = int(seconds)
        except ValueError:
            value = 0
        if value <= 0:
            logger.warning(
                "task_timeout_tiers 里 %s 的上限 %r 不是正整数，已忽略", name, seconds
            )
            continue
        tiers[kind] = value
    return tiers


@dataclass(frozen=True, slots=True)
class TimeoutPolicy:
    """类型 → 上限秒数；`fallback_seconds` 兜住认不出类型的 run。"""

    tiers: Mapping[TaskKind, int] = field(
        default_factory=lambda: dict(DEFAULT_TIER_SECONDS)
    )
    fallback_seconds: int = DEFAULT_FALLBACK_SECONDS

    @classmethod
    def from_config(cls, raw: str, fallback_seconds: int | None = None) -> TimeoutPolicy:
        """配置覆盖内置默认档；空串 = 全用默认值。"""
        tiers = {**DEFAULT_TIER_SECONDS, **parse_tiers(raw)}
        fallback = (
            fallback_seconds if fallback_seconds and fallback_seconds > 0 else None
        ) or DEFAULT_FALLBACK_SECONDS
        return cls(tiers=tiers, fallback_seconds=fallback)

    def resolve(self, kind: TaskKind) -> tuple[int, str]:
        """(上限秒数, 来源)：来源 `tier` / `default`，日志和回收记录都带上。"""
        seconds = self.tiers.get(kind)
        if seconds is None:
            return self.fallback_seconds, "default"
        return seconds, "tier"

    def cap_for(self, kind: TaskKind) -> int:
        return self.resolve(kind)[0]

    @property
    def cap_seconds(self) -> tuple[int, ...]:
        """所有生效上限（去重升序）：分档查询就对这几个阈值各问一次。"""
        return tuple(sorted(set(self.tiers.values()) | {self.fallback_seconds}))


@dataclass(frozen=True, slots=True)
class StaleRun:
    """一条该被代关的 run + 判它超时用的口径（回收记录就是它）。"""

    run: RunRecord
    kind: TaskKind
    limit_seconds: int
    #: 上限来自哪一档：`tier`（配了）/ `default`（认不出类型）/ `override`（运维强制）
    limit_source: str
    elapsed_seconds: float


async def find_stale_runs(
    store: EventStorePort,
    policy: TimeoutPolicy,
    *,
    now: datetime,
    force_seconds: int | None = None,
) -> list[StaleRun]:
    """按各档上限枚举该代关的 run（同一 `now`、同一心跳宽限）。

    分档查询的做法：`list_reapable_runs` 的可变参数只有「出生早于 hard_cap_before」，
    所以对每个不同上限各问一次，再按**每条 run 自己的类型**过滤掉「只是过了更短档阈值」
    的行。心跳过期（90s）是独立判据，不管哪一档都会把死掉的 run 带出来。

    `force_seconds` 是运维手段（`POST /wakes/reap?timeout_seconds=`）：所有 run 共用
    这一个阈值，记录里 `limit_source=override`。
    """
    if force_seconds is not None:
        thresholds: tuple[int, ...] = (force_seconds,)
    else:
        thresholds = policy.cap_seconds
    grace_before = now - timedelta(
        seconds=force_seconds if force_seconds is not None else RUN_HEARTBEAT_GRACE_SECONDS
    )
    stale: dict[int, StaleRun] = {}
    for cap in sorted(thresholds):
        rows = await store.list_reapable_runs(
            now=now,
            grace_before=grace_before,
            hard_cap_before=now - timedelta(seconds=cap),
        )
        for run in rows:
            if run.id in stale:
                continue
            kind = task_kind_of(run.session_id)
            if force_seconds is not None:
                limit_seconds, source = force_seconds, "override"
            else:
                limit_seconds, source = policy.resolve(kind)
                if limit_seconds > cap:
                    continue  # 这一轮阈值比它自己的档还短，不该现在收
            stale[run.id] = StaleRun(
                run=run,
                kind=kind,
                limit_seconds=limit_seconds,
                limit_source=source,
                elapsed_seconds=max(0.0, (now - run.started_at).total_seconds()),
            )
    return list(stale.values())


def describe_stale(item: StaleRun) -> str:
    """一行可 grep 的回收记录：类型、实际跑多久、用的上限、上限来源。"""
    return (
        f"run={item.run.id} session={item.run.session_id} agent={item.run.agent_id} "
        f"kind={item.kind.value} 实际={item.elapsed_seconds:.0f}s "
        f"上限={item.limit_seconds}s 来源={item.limit_source}"
    )
