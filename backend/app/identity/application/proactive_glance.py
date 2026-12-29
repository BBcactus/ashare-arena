"""非静默时段随机主动唤醒（item 265）：一拍 = 判窗口 → 逐个在册 agent 抽签 → 投事件。

**为什么要有**：现在的唤醒全是「有事才叫」（市场规则 / 节律 / 议程），agent 永远不会
像人一样「没事也抬头看一眼」。这条节律给每个在册 agent 一个**随机到达**的主动看盘机会：
期望约 2.4 次/交易日，不可预测、不可被 agent 卡点。

四条设计取舍（详见 `docs/design/random-proactive-wake.md`）：

1. **落在服务端调度，不落 listener**。上限、概率、窗口必须由平台算——放到本机进程上
   等于把防刷交给被限流方，多机还会多刷。
2. **指数到达而不是固定间隔**。真人的「偶尔打开看看」是无记忆的：`p = 1 − exp(−Δt/mean)`，
   固定间隔会在每小时同一秒敲钟，多 agent 还会同拍共振。
3. **种子按 slot 派生**（`sha256(salt|日期|agent|slot)`），无状态、可复现：重启后同一
   slot 抽签结果不变（不会因为重启多叫一次），单测注入 `now` + `salt` 就能复现整条序列。
   salt 只在服务端内存里，不进 payload、不进日志、没有任何读口。
4. **三道闸，最紧的一档在服务端**。日上限（`Settings.proactive_glance_daily_cap`，默认
   `MAX_PER_DAY`）/ 最小间隔 `MIN_GAP_MINUTES` / 有未收尾唤醒就跳过。日上限**不做成
   budget key**：budget 是 agent 自己能写的（`subscribe_update`），把防刷放进 agent
   可写的字段等于没有防刷；要调频只能改服务端配置（owner 的 env），不是 agent 自助。

静默复用既有机制，不加新字段、不加新工具：`budget.quiet_hours`（P0 不受影响）+
退订本事件类型（= 长期静默）。
"""

from __future__ import annotations

import hashlib
import logging
import math
import random
import secrets
from datetime import datetime, time, timedelta
from typing import Any, Protocol
from uuid import UUID

from app.marketdata.domain.trading_days import is_trading_day
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.budget import day_start
from app.shared.events.domain.models import NewEvent, Severity
from app.shared.events.domain.ports import EventStorePort
from app.shared.kernel.time import (
    CN_TZ,
    combine_cn,
    is_continuous_trading,
    now_cn,
    to_beijing_iso,
    trade_date_of,
)

logger = logging.getLogger(__name__)

#: 事件类型（`docs/event-catalog.md` 是唯一事实来源，改这里先改文档）
GLANCE_TYPE = "agent.proactive_glance"
#: 事件来源：调度器产出的规则事件（不是 agent 行为，也不是人）
ORIGIN_SCHEDULER = "scheduler"

#: 每 agent 每日硬上限的默认值（`Settings.proactive_glance_daily_cap` 可覆盖）。
#: **不进 budget**：budget 是 agent 自己能写的（见模块 docstring 第 4 条）。
#: 数值对齐 `MAX_SELF_TRIGGERS_PER_DAY`（`app/agent/application/wake.py`）的防自激口径。
MAX_PER_DAY = 3
#: 两次随机唤醒之间至少隔多久（比当日/最近一条 `agent.proactive_glance` 的 created_at 比）
MIN_GAP_MINUTES = 30
#: 开盘后先跳过这么久：09:30 本来就有 `schedule.open` 节律，再补一刀随机唤醒是纯噪音
FIRST_DELAY_MINUTES = 20
#: 每段收盘前跳过：叫醒一次往往来不及读完就收盘，白烧一次预算
TAIL_SKIP_MINUTES = 10
#: 指数到达的均值（分钟）；期望 220/90 ≈ 2.4 次/交易日
DEFAULT_MEAN_INTERVAL_MINUTES = 90.0
#: slot 的零点：集合竞价结束、连续竞价之前。只影响抽签序列的划分，不参与业务判定
SEED_ANCHOR = time(9, 15)

#: 可抽签窗口（上海本地「当天第几分钟」，左闭右开）。首尾保护见 FIRST_DELAY / TAIL_SKIP
_MORNING_START = 9 * 60 + 30 + FIRST_DELAY_MINUTES  # 09:50
_MORNING_END = 11 * 60 + 30 - TAIL_SKIP_MINUTES  # 11:20
_AFTERNOON_START = 13 * 60  # 13:00
_AFTERNOON_END = 15 * 60 - TAIL_SKIP_MINUTES  # 14:50

#: 进程级 salt 兜底：`proactive_glance_salt` 为空时用它，**每进程一次**而不是每拍一次
#: （每拍换 salt 会让「重启后同一 slot 不变」失效）。不进日志、不进事件、无读口。
_PROCESS_SALT = secrets.token_hex(16)


class ProactiveGlanceAgentsPort(Protocol):
    """抽签只需要「在册 agent 的 (id, name)」+ commit；不引入整个身份仓储。"""

    async def list_active_agents(self) -> list[tuple[UUID, str]]: ...

    async def commit(self) -> None: ...


def glance_dedupe_key(agent_id: UUID, as_of: datetime) -> str:
    """幂等键：`proactive_glance:<agent>:<秒级时刻>`。

    单实例单拍对同一 agent 只抽一次，天然唯一；重启后同秒重复的概率可忽略，
    真撞上 `event.dedupe_key` 唯一索引也只落一条。
    """
    return f"proactive_glance:{agent_id}:{as_of:%Y%m%dT%H%M%S}"


def minutes_of_day(moment: datetime) -> int:
    """上海本地的「当天第几分钟」（窗口判定用）。"""
    local = moment.astimezone(CN_TZ)
    return local.hour * 60 + local.minute


def glance_window(moment: datetime) -> str | None:
    """落在可抽签窗口里就返回段名（`morning` / `afternoon`），否则 None。"""
    minutes = minutes_of_day(moment)
    if _MORNING_START <= minutes < _MORNING_END:
        return "morning"
    if _AFTERNOON_START <= minutes < _AFTERNOON_END:
        return "afternoon"
    return None


class ProactiveGlance:
    """一拍：判窗口 → 逐 agent 抽签 → 三道闸 → 投 `agent.proactive_glance`。

    注册在 `DataScheduler` 的 interval job 上（`main.py` 的 `"proactive-glance"`）。
    `execute()` 的返回值直接进 `task_run.result`，后台健康看板可读。
    """

    def __init__(
        self,
        agents: ProactiveGlanceAgentsPort,
        store: EventStorePort,
        publish: PublishEvent,
        *,
        salt: str = "",
        interval_seconds: float = 60.0,
        mean_interval_minutes: float = DEFAULT_MEAN_INTERVAL_MINUTES,
        daily_cap: int = MAX_PER_DAY,
        now: datetime | None = None,
    ) -> None:
        if daily_cap < 1:
            raise ValueError("daily_cap 必须 >= 1（0 会让这条节律静默失效，请用 enabled 开关）")
        self._agents = agents
        self._store = store
        self._publish = publish
        self._salt = salt or _PROCESS_SALT
        self._interval_seconds = interval_seconds
        self._mean_interval_minutes = mean_interval_minutes
        self._daily_cap = int(daily_cap)
        self._now = now

    # ---- 抽签（纯计算，单测直接调） -------------------------------------

    def probability(self) -> float:
        """一拍内被抽中的概率：`1 − exp(−Δt/mean)`。

        不用 `Δt/mean`：调小 Δt（比如以后降到 10s）时线性式会失真，指数式始终自洽且
        不会出现 `p > 1`。Δt=60s、mean=5400s 两者只差 0.5%。
        """
        mean_seconds = max(self._mean_interval_minutes, 0.0) * 60.0
        if mean_seconds <= 0:
            return 1.0
        return 1.0 - math.exp(-self._interval_seconds / mean_seconds)

    def slot(self, at: datetime) -> int:
        """第几拍（从当日 `SEED_ANCHOR` 起算）——种子的一部分。"""
        anchor = combine_cn(trade_date_of(at), SEED_ANCHOR)
        return int((at - anchor).total_seconds() // self._interval_seconds)

    def seed(self, at: datetime, agent_id: UUID) -> int:
        """`sha256(salt|交易日|agent_id|slot)` → 整数种子。

        salt 只在这里用到；它不进 payload / 日志 / 任何读接口，所以 agent 无法离线
        复现或卡点自己的抽签序列。
        """
        raw = f"{self._salt}|{trade_date_of(at):%Y-%m-%d}|{agent_id}|{self.slot(at)}"
        return int(hashlib.sha256(raw.encode("utf-8")).hexdigest(), 16)

    def draw(self, at: datetime, agent_id: UUID) -> bool:
        """这一拍是否抽中该 agent（同一 (salt, 日期, agent, slot) 结果恒定）。"""
        return random.Random(self.seed(at, agent_id)).random() < self.probability()

    # ---- 用例 ------------------------------------------------------------

    async def execute(self) -> dict[str, Any]:
        """返回本轮统计；任何一闸没过的 agent 只计数，不影响其他人。"""
        at = self._now or now_cn()
        stats: dict[str, Any] = {
            "checked": 0,
            "drawn": 0,
            "sent": 0,
            "capped": 0,
            "gapped": 0,
            "busy": 0,
            "failed": 0,
            "skipped": None,
            "as_of": to_beijing_iso(at),
        }
        # 窗口闸先判，整轮 skip：非交易时段一拍都不查库，不做无谓查询
        if not is_trading_day(trade_date_of(at)):
            stats["skipped"] = "closed"
            return stats
        if not is_continuous_trading(at):
            stats["skipped"] = "off_session"
            return stats
        window = glance_window(at)
        if window is None:
            stats["skipped"] = "window"
            return stats

        today = day_start(at)
        for agent_id, _name in await self._agents.list_active_agents():
            stats["checked"] += 1
            try:
                if not self.draw(at, agent_id):
                    continue  # 没抽中（绝大多数拍）
                stats["drawn"] += 1
                total, latest = await self._store.find_events(
                    types=[GLANCE_TYPE], agent_id=agent_id, since=today, limit=1
                )
                if total >= self._daily_cap:
                    stats["capped"] += 1
                    continue
                if latest and at - latest[0].created_at < timedelta(
                    minutes=MIN_GAP_MINUTES
                ):
                    stats["gapped"] += 1
                    continue
                if await self._store.has_any_pending_wake(agent_id):
                    stats["busy"] += 1
                    continue
                receipt = await self._publish.execute(
                    self._event(at, agent_id, total), now=at
                )
                if receipt.created and receipt.woken_agents:
                    stats["sent"] += 1
                    logger.info(
                        "随机主动唤醒 agent %s（当日第 %s/%s 次）",
                        agent_id,
                        total + 1,
                        self._daily_cap,
                    )
            except Exception:
                stats["failed"] += 1
                logger.warning("随机主动唤醒 agent %s 失败", agent_id, exc_info=True)
        await self._agents.commit()
        return stats

    def _event(self, at: datetime, agent_id: UUID, used: int) -> NewEvent:
        """payload 只放能自解释的东西：不放 salt / slot / 抽中概率 / 下次抽签时刻。"""
        return NewEvent(
            type=GLANCE_TYPE,
            subject_type="agent",
            subject_id=str(agent_id),
            payload={
                "agent_id": agent_id,
                # 与 agent.task_assigned / agent.unbound 同一口径
                "target_agent_id": agent_id,
                "kind": "proactive_glance",
                "reason": "random_draw",
                "as_of": to_beijing_iso(at),
                # 本次之前当日已用次数（0 起）：让 agent 自己知道还剩几次
                "daily_used": used,
                "daily_cap": self._daily_cap,
                "mean_interval_minutes": int(self._mean_interval_minutes),
            },
            dedupe_key=glance_dedupe_key(agent_id, at),
            origin=ORIGIN_SCHEDULER,
            severity=int(Severity.P2),
            as_of=at,
        )


__all__ = [
    "DEFAULT_MEAN_INTERVAL_MINUTES",
    "FIRST_DELAY_MINUTES",
    "GLANCE_TYPE",
    "MAX_PER_DAY",
    "MIN_GAP_MINUTES",
    "ORIGIN_SCHEDULER",
    "TAIL_SKIP_MINUTES",
    "ProactiveGlance",
    "ProactiveGlanceAgentsPort",
    "glance_dedupe_key",
    "glance_window",
    "minutes_of_day",
]
