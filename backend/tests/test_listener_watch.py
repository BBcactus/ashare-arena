"""执行端失联判定 + 巡检（item 204）。

两个纯函数口径（`classify_listener`）与巡检的幂等性（同一轮失联只落一条事件）都在这里，
因为这两处错了没人会立刻发现：前者只影响一个「状态字段」，后者会在事件流里刷屏，
把好好的告警埋掉。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.identity.application.listener_watch import (
    LISTENER_LOST_TYPE,
    WatchListeners,
    lost_dedupe_key,
)
from app.identity.application.presence import (
    ONLINE_TTL_SECONDS,
    STATE_ABSENT,
    STATE_LOST,
    STATE_ONLINE,
    STATE_STALE,
    classify_listener,
    presence_map,
)


class FakeStore:
    """事件中枢的内存替身：只做 dedupe_key 去重（真实实现是唯一索引）。"""

    def __init__(self) -> None:
        self.events: list[object] = []
        self.keys: set[str] = set()

    async def append(self, event):
        created = event.dedupe_key not in self.keys
        if created:
            self.keys.add(event.dedupe_key)
            self.events.append(event)
        return SimpleNamespace(dedupe_key=event.dedupe_key), created


class FakeRepo:
    def __init__(self, channels: dict[int, SimpleNamespace]) -> None:
        self.channels = channels
        self.commits = 0

    async def list_channels(self, agent_ids, *, kind):
        return {
            a: SimpleNamespace(
                last_seen_at=self.channels[a].last_seen_at,
                listener_version=None,
                capabilities=None,
                skill_version=None,
            )
            for a in agent_ids
            if a in self.channels
        }

    async def list_channels_by_kind(self, *, kind):
        return dict(self.channels)

    async def commit(self) -> None:
        self.commits += 1


class ExplodingRepo(FakeRepo):
    """一个 agent 的脏数据不能让整轮巡检停摆。"""

    async def list_channels_by_kind(self, *, kind):
        return {
            1: SimpleNamespace(last_seen_at=None),
            # last_seen_at 是字符串而不是 datetime → classify 里减法会抛 TypeError
            2: SimpleNamespace(last_seen_at="2026-11-25T00:02:55+08:00"),
            # 3 号必须跟巡检用同一个假时钟 `_now()`：拿 now_utc() 混进去，
            # 真实时间一旦晚于 _now()+2h，silent 变负数被夹成 0 就成了 online，
            # 这条「脏数据算 lost、其余照常」的断言会随运行时刻变红。
            3: SimpleNamespace(last_seen_at=_now() - timedelta(hours=2)),
        }


def _now() -> datetime:
    """整份用例共用的假时钟；所有 last_seen_at 都必须由它派生，别掺真实时间。"""
    return datetime(2026, 11, 25, 9, 30, tzinfo=UTC)


def test_heartbeat_within_ttl_is_online() -> None:
    state = classify_listener(_now() - timedelta(seconds=ONLINE_TTL_SECONDS), now=_now())
    assert state.state == STATE_ONLINE
    assert state.need_manual is False


def test_heartbeat_silent_past_threshold_is_lost() -> None:
    """超过 5 分钟没心跳 = 执行端失联（默认阈值）。"""
    state = classify_listener(_now() - timedelta(minutes=6), now=_now())
    assert state.state == STATE_LOST
    # 6 分钟还没到 30 分钟，先按「看门狗该拉起来了」处理，不催人
    assert state.need_manual is False
    assert state.silent_seconds == 360


def test_between_ttl_and_threshold_is_stale_not_lost() -> None:
    """心跳停 90 秒～5 分钟只是「慢了」：不能天天误报失联。"""
    state = classify_listener(_now() - timedelta(minutes=2), now=_now())
    assert state.state == STATE_STALE


def test_lost_long_enough_needs_manual() -> None:
    state = classify_listener(_now() - timedelta(minutes=45), now=_now())
    assert state.state == STATE_LOST
    assert state.need_manual is True


def test_never_connected_is_absent_not_lost() -> None:
    """装了但一次心跳都没来过：不该按「失联」喊，那是没装好。"""
    assert classify_listener(None, now=_now()).state == STATE_ABSENT


def test_thresholds_are_configurable() -> None:
    """阈值走参数（线上从 `Settings` 取），改小以后判定跟着变。"""
    state = classify_listener(
        _now() - timedelta(seconds=30),
        now=_now(),
        ttl_seconds=5,
        lost_after_seconds=10,
    )
    assert state.state == STATE_LOST


async def test_presence_map_clears_listener_state_after_recovery() -> None:
    """恢复（心跳重新变新）后状态字段自动回到 online——前端不需要额外的清除动作。"""
    lost_at = _now() - timedelta(minutes=10)
    repo = FakeRepo({7: SimpleNamespace(last_seen_at=lost_at)})
    before = (await presence_map(repo, [7], now=_now()))[7]
    assert before["listener_state"] == STATE_LOST

    repo.channels[7] = SimpleNamespace(last_seen_at=_now())
    after = (await presence_map(repo, [7], now=_now()))[7]
    assert after["listener_state"] == STATE_ONLINE
    assert after["listener_need_manual"] is False


async def test_watch_appends_one_event_per_episode() -> None:
    """同一轮失联巡检跑三遍只落一条事件（dedupe by 最后心跳）。"""
    last_seen = _now() - timedelta(minutes=8)
    repo = FakeRepo({7: SimpleNamespace(last_seen_at=last_seen)})
    store = FakeStore()

    first = await WatchListeners(repo, store, now=_now()).execute()
    second = await WatchListeners(repo, store, now=_now() + timedelta(minutes=1)).execute()

    assert first == {"checked": 1, "lost": 1, "manual": 0, "alerted": 1, "failed": 0}
    assert second["lost"] == 1
    assert second["alerted"] == 0  # 判了失联，但没重复喊
    assert len(store.events) == 1
    event = store.events[0]
    assert event.type == LISTENER_LOST_TYPE
    assert event.subject_type == "agent"
    assert event.subject_id == "7"
    assert event.origin == "scheduler"
    assert event.payload["silent_seconds"] == 480
    assert event.dedupe_key == lost_dedupe_key(7, last_seen)


async def test_watch_recovering_agent_does_not_alert() -> None:
    repo = FakeRepo({7: SimpleNamespace(last_seen_at=_now())})
    store = FakeStore()
    stats = await WatchListeners(repo, store, now=_now()).execute()
    assert stats["lost"] == 0
    assert store.events == []
    assert repo.commits == 1


async def test_watch_survives_one_bad_agent() -> None:
    """一个 agent 的数据坏了不能停掉整轮巡检，也不能把异常抛给调度器。"""
    store = FakeStore()
    stats = await WatchListeners(ExplodingRepo({}), store, now=_now()).execute()
    assert stats["failed"] == 1
    assert stats["checked"] == 3
    assert stats["lost"] == 1  # agent 3 仍然被判失联
    assert len(store.events) == 1
