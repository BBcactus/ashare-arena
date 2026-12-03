"""随机主动唤醒（item 265）：抽签、窗口、三道闸、事件字段与失败隔离。

为什么这些必须单测：「叫醒一个 agent」花的是真钱（token），而这条节律一拍一个决定。
抽签错 → 有人被叫疯、有人永远不被叫；闸门错 → 日上限/最小间隔失效，防刷就没了。
全部用内存替身 + 注入 `now` / `salt`，不连库、不等待。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.identity.application.proactive_glance import (
    GLANCE_TYPE,
    MAX_PER_DAY,
    MIN_GAP_MINUTES,
    ProactiveGlance,
    glance_dedupe_key,
    glance_window,
)
from app.shared.events.domain.models import NewEvent, Severity
from app.shared.kernel.time import combine_cn, trade_date_of

# 2026-11-27 是周五（交易日），09:15 起算 slot —— 固定下来让抽签可复现
TRADE_DAY = datetime(2026, 11, 27, tzinfo=UTC)


def cn(hour: int, minute: int, *, day: datetime = TRADE_DAY) -> datetime:
    """构造「上海某天的某时某分」的带时区时刻。"""
    return combine_cn(trade_date_of(day), datetime.min.time()).replace(
        hour=hour, minute=minute
    )


class FakeAgents:
    """在册 agent 的内存替身；`checked` 用来断言「窗口没开就一个都不查」。"""

    def __init__(self, agents: list[tuple[int, str]], *, boom: set[int] | None = None) -> None:
        self.agents = agents
        self.boom = boom or set()
        self.calls = 0
        self.commits = 0

    async def list_active_agents(self) -> list[tuple[int, str]]:
        self.calls += 1
        return list(self.agents)

    async def commit(self) -> None:
        self.commits += 1


class FakeStore:
    """事件中枢的内存替身：只实现抽签用到的两个读口。"""

    def __init__(
        self,
        *,
        total: int = 0,
        latest: datetime | None = None,
        busy: bool = False,
        boom: set[int] | None = None,
    ) -> None:
        self.total = total
        self.latest = latest
        self.busy = busy
        self.boom = boom or set()
        self.find_calls: list[int] = []

    async def find_events(self, *, types, agent_id, since, limit):
        self.find_calls.append(agent_id)
        if agent_id in self.boom:
            raise RuntimeError("store 炸了")
        latest = (
            [SimpleNamespace(created_at=self.latest)] if self.latest is not None else []
        )
        # 语义与真实实现一致：total 是「当日实际投给该 agent 的条数」，
        # latest 是其中最近一条（limit=1 + created_at desc）
        return (self.total, latest[:limit])

    async def has_any_pending_wake(self, agent_id: int) -> bool:
        return self.busy


class FakePublish:
    """发布替身：记下事件，可配置「被订阅/静默挡掉」（woken_agents 为空）。"""

    def __init__(self, *, woken: bool = True, created: bool = True) -> None:
        self.woken = woken
        self.created = created
        self.events: list[NewEvent] = []

    async def execute(self, event: NewEvent, *, now=None, commit: bool = True):
        self.events.append(event)
        return SimpleNamespace(
            created=self.created,
            woken_agents=[1] if self.woken and self.created else [],
            skipped_agents=[1] if not self.woken else [],
            skipped_reasons={},
        )


def build(
    *,
    agents: FakeAgents | None = None,
    store: FakeStore | None = None,
    publish: FakePublish | None = None,
    now: datetime | None = None,
    salt: str = "test-salt",
    daily_cap: int = MAX_PER_DAY,
) -> tuple[ProactiveGlance, FakeAgents, FakeStore, FakePublish]:
    agents = agents or FakeAgents([(7, "alpha")])
    store = store or FakeStore()
    publish = publish or FakePublish()
    use_case = ProactiveGlance(
        agents,
        store,
        publish,
        salt=salt,
        interval_seconds=60.0,
        mean_interval_minutes=90.0,
        daily_cap=daily_cap,
        now=now or cn(10, 30),
    )
    return use_case, agents, store, publish


def find_draw(
    agent_ids: tuple[int, ...] = (7,), *, start: datetime | None = None
) -> tuple[str, datetime]:
    """找一个「这些 agent 在窗口内同一拍全部抽中」的 `(salt, 时刻)`。

    抽签是 1.1%/拍的真概率，不摆位硬凑会写出随机翻红的测试；这里用**换 salt**
    而不是改概率/改常量——测的就是真概率下的闸门行为。
    """
    start = start or cn(9, 50)
    for index in range(4000):
        salt = f"test-salt-{index}"
        probe = ProactiveGlance(None, None, None, salt=salt, interval_seconds=60.0)
        for step in range(220):  # 一个交易日的窗口拍数
            moment = start + timedelta(minutes=step)
            if glance_window(moment) is None:
                continue
            if all(probe.draw(moment, agent_id) for agent_id in agent_ids):
                return salt, moment
    raise AssertionError(f"4000 个 salt 里找不到 {agent_ids} 同拍全中的时刻（概率算错？）")


# ---------------------------------------------------------------- 1. 窗口闸


async def test_non_trading_day_skips_without_touching_agents():
    # 2026-11-28 是周六
    saturday = combine_cn(trade_date_of(TRADE_DAY) + timedelta(days=1), datetime.min.time())
    use_case, agents, store, publish = build(now=saturday.replace(hour=10, minute=30))
    stats = await use_case.execute()
    assert stats["skipped"] == "closed"
    assert stats["checked"] == 0
    assert agents.calls == 0
    assert store.find_calls == []
    assert publish.events == []


async def test_off_session_skips_without_touching_agents():
    # 12:05 是午休：不是连续竞价
    use_case, agents, _store, _publish = build(now=cn(12, 5))
    stats = await use_case.execute()
    assert stats["skipped"] == "off_session"
    assert agents.calls == 0


async def test_window_guards_first_delay_and_tail():
    # 09:40 在首延迟（20min）内；14:55 在尾跳（10min）内
    assert glance_window(cn(9, 40)) is None
    assert glance_window(cn(9, 50)) == "morning"
    assert glance_window(cn(11, 19)) == "morning"
    assert glance_window(cn(11, 20)) is None
    assert glance_window(cn(13, 0)) == "afternoon"
    assert glance_window(cn(14, 49)) == "afternoon"
    assert glance_window(cn(14, 50)) is None

    for moment in (cn(9, 40), cn(14, 55)):
        use_case, agents, _store, publish = build(now=moment)
        stats = await use_case.execute()
        assert stats["skipped"] == "window", moment
        assert agents.calls == 0
        assert publish.events == []


# ---------------------------------------------------------------- 2/3. 种子


def test_same_slot_same_seed_is_reproducible():
    use_case, *_ = build()
    moment = cn(10, 30)
    first = [use_case.draw(moment, agent_id) for agent_id in range(1, 20)]
    second = [use_case.draw(moment, agent_id) for agent_id in range(1, 20)]
    assert first == second
    # 同一拍的 slot 相同 → 种子只随 agent 变
    assert use_case.slot(moment) == use_case.slot(cn(10, 30))
    assert use_case.seed(moment, 7) != use_case.seed(moment, 8)


def test_different_salt_changes_draws():
    moment = cn(10, 30)
    left = build(salt="salt-a")[0]
    right = build(salt="salt-b")[0]
    hits_left = [a for a in range(1, 200) if left.draw(moment, a)]
    hits_right = [a for a in range(1, 200) if right.draw(moment, a)]
    assert hits_left != hits_right


def test_probability_matches_exponential_arrival():
    use_case, *_ = build()
    # Δt=60s、mean=90min → p ≈ 1.1%
    assert 0.0105 < use_case.probability() < 0.0115


# ---------------------------------------------------------------- 4/5/6. 三道闸


async def test_daily_cap_blocks_publish():
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment, salt=salt, store=FakeStore(total=MAX_PER_DAY)
    )
    stats = await use_case.execute()
    assert stats["drawn"] == 1
    assert stats["capped"] == 1
    assert stats["sent"] == 0
    assert publish.events == []


async def test_configured_daily_cap_takes_effect():
    # 默认 3 次已用完，但服务端把上限调到 5：这一拍应当照常叫醒，且 payload 报新上限。
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment,
        salt=salt,
        store=FakeStore(total=MAX_PER_DAY, latest=moment - timedelta(minutes=60)),
        daily_cap=5,
    )
    stats = await use_case.execute()
    assert stats["capped"] == 0
    assert stats["sent"] == 1
    assert publish.events[0].payload["daily_cap"] == 5


def test_daily_cap_must_be_positive():
    # 0 会让这条节律静默失效，比报错更难查：要在启动时就炸，而不是每天悄悄不叫醒。
    for bad in (0, -1):
        try:
            ProactiveGlance(None, None, None, daily_cap=bad)
        except ValueError:
            continue
        raise AssertionError(f"daily_cap={bad} 应当被拒绝")


async def test_min_gap_blocks_publish():
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment,
        salt=salt,
        store=FakeStore(total=1, latest=moment - timedelta(minutes=MIN_GAP_MINUTES - 5)),
    )
    stats = await use_case.execute()
    assert stats["gapped"] == 1
    assert stats["sent"] == 0
    assert publish.events == []


async def test_busy_agent_is_skipped():
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment, salt=salt, store=FakeStore(busy=True)
    )
    stats = await use_case.execute()
    assert stats["drawn"] == 1
    assert stats["busy"] == 1
    assert stats["sent"] == 0
    assert publish.events == []


# ---------------------------------------------------------------- 7. 事件字段


async def test_event_fields_and_no_seed_leak():
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment,
        salt=salt,
        store=FakeStore(total=1, latest=moment - timedelta(minutes=60)),
    )
    stats = await use_case.execute()

    assert stats["sent"] == 1
    (event,) = publish.events
    assert event.type == GLANCE_TYPE == "agent.proactive_glance"
    assert event.severity == int(Severity.P2) == 2
    assert event.subject_type == "agent"
    assert event.subject_id == "7"
    assert event.origin == "scheduler"
    assert event.as_of == moment
    assert event.dedupe_key == glance_dedupe_key(7, moment)
    assert event.dedupe_key == f"proactive_glance:7:{moment:%Y%m%dT%H%M%S}"

    payload = event.payload
    assert payload["agent_id"] == 7
    assert payload["target_agent_id"] == 7
    assert payload["kind"] == "proactive_glance"
    assert payload["reason"] == "random_draw"
    assert payload["daily_used"] == 1
    assert payload["daily_cap"] == MAX_PER_DAY
    assert payload["mean_interval_minutes"] == 90
    # 种子/概率/slot 一律不泄露
    assert not {"salt", "slot", "p", "seed"} & set(payload)


# ---------------------------------------------------------------- 8/9. 隔离与降级


async def test_one_agent_failure_does_not_stop_others():
    salt, moment = find_draw((7, 8))
    use_case, _agents, _store, publish = build(
        agents=FakeAgents([(7, "alpha"), (8, "beta")]),
        store=FakeStore(boom={7}),  # agent 7 的读口炸掉
        now=moment,
        salt=salt,
    )
    stats = await use_case.execute()
    assert stats["drawn"] == 2
    assert stats["failed"] == 1
    assert stats["sent"] == 1
    assert [event.subject_id for event in publish.events] == ["8"]


async def test_publish_without_woken_agents_counts_nothing():
    # 被订阅/静默挡掉（woken_agents 空）：不增 sent，但 stats 照常返回，不打挂节律
    salt, moment = find_draw()
    use_case, _agents, _store, publish = build(
        now=moment, salt=salt, publish=FakePublish(woken=False)
    )
    stats = await use_case.execute()
    assert stats["drawn"] == 1
    assert stats["sent"] == 0
    assert len(publish.events) == 1
    assert stats["as_of"]


# ---------------------------------------------------------------- 10. 常量守卫


def test_defaults_stay_server_side_and_out_of_budget():
    # 默认值 = 原口径 3/30；频率只能由 owner 改服务端配置，agent 自己写不了 budget。
    assert MAX_PER_DAY == 3
    assert MIN_GAP_MINUTES == 30
    from app.core.config import Settings
    from app.identity.application import agents as agents_module

    assert Settings.model_fields["proactive_glance_daily_cap"].default == MAX_PER_DAY
    assert Settings.model_fields["proactive_glance_mean_interval_minutes"].default == 90.0
    budget = agents_module.DEFAULT_BUDGET
    assert "max_proactive_glance_per_day" not in budget
    assert not any("glance" in key for key in budget)
