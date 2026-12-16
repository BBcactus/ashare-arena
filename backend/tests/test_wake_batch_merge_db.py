"""排队事件在下一次认领时合并成一轮（真实发布→认领→listener 渲染→收尾闭环）。

用户口径（2026-12-16）：正在处理 1 时，2 涨停 / 3 规则 / 4 资讯 / 5 行情到达，
下一次唤醒应当把这 4 条合成一轮交给 agent，而不是 4 轮 CLI。

这里不手造批次结构：全部走 `PublishEvent` → `ClaimWakes`（带
`event_receipts=True`，等价 listener 的 `x-arena-event-receipts: 1`）→
listener prompt 渲染 / `record_results` → `CompleteWake`，用的就是线上那条链路。
断言的是「下一轮实际开了几条 run、载荷里有哪些 event_id、prompt 给了模型什么、
逐项回执怎么落账」。所有动作在外层事务里，结束统一 rollback。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.listener.prompt import (
    build_prompt_sections,
    build_resume_sections,
    render,
    wake_context,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.application.wake import (
    ClaimWakes,
    CompleteWake,
    ReapTimeouts,
)
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.infrastructure.batch_delivery import (
    MAX_BATCH_MEMBERS,
    MAX_BATCH_PAYLOAD_CHARS,
    freeze_members,
    payload_chars,
    record_results,
)
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ, now_utc

# 2026-12-16 是周三（交易日），盘中 10:00 起跑，不跨静默窗口。
DAY = datetime(2026, 12, 16, tzinfo=CN_TZ)


def _at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute, second=second)


@asynccontextmanager
async def _session():
    """一次性 PG16：外层事务 + savepoint，退出统一回滚（不写共享库真实数据）。"""
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001 - 本机无库时跳过，而不是把用例判红
        pytest.skip(f"合批用例需要真库：{exc}")
    transaction = await conn.begin()
    session = AsyncSession(
        bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
    )
    try:
        yield session
    finally:
        await session.close()
        await transaction.rollback()
        await conn.close()


async def _subscribe(
    store: SqlEventStore,
    agent_id: UUID,
    *,
    budget: dict | None = None,
    on: list[str] | None = None,
) -> None:
    await store.upsert_policy(
        WakePolicyRecord(
            agent_id=agent_id,
            # `market.minute` 必须显式订阅（`market.*` 不含它，catalog.match_type 的约定）
            subscribe_on=on or ["market.*", "market.minute", "trading.*", "risk.*", "schedule.*"],
            subscribe_where={},
            priority=1,
            budget=budget if budget is not None else {"quiet_hours": [0, 0]},
        )
    )


async def _capability(session: AsyncSession, agent_id: UUID) -> None:
    await session.execute(
        text(
            "INSERT INTO bridge_channel(agent_id, kind, capabilities) "
            """VALUES (:agent, 'listener', '["event_receipts"]'::jsonb)"""
        ),
        {"agent": agent_id},
    )


async def _publish(
    publisher: PublishEvent,
    agent_id: UUID,
    now: datetime,
    *,
    event_type: str,
    key: str,
    payload: dict | None = None,
    severity: int | None = None,
    origin: str = "rule",
):
    body = {"target_agent_id": str(agent_id), "title": key}
    if payload:
        body.update(payload)
    return await publisher.execute(
        NewEvent(
            type=event_type,
            subject_type="news" if event_type == "market.news_flash" else "agent",
            subject_id=key,
            dedupe_key=f"{agent_id}-{key}",
            as_of=now,
            payload=body,
            severity=severity,
            origin=origin,
        ),
        now=now,
        commit=False,
    )


async def _claim(store: SqlEventStore, agent_id: UUID, now: datetime, *, limit: int = 1):
    """一次认领 = listener 的一次 `POST /wakes/claim?limit=1`（带逐项回执能力）。"""
    return await ClaimWakes(store).execute(now=now, agent_id=agent_id, commit=False, limit=limit)


def _listener_prompt(agent_id: UUID, wake, run, members) -> tuple[str, str]:
    """用认领回执的批次载荷走 listener 真实 prompt 拼装（全量 + 续用）。"""
    item = {
        "agent_id": str(agent_id),
        "session_id": f"wake:{wake.id}",
        "run_id": run.id,
        "origin": run.origin,
        "access": run.access,
        "event_type": members[0].type if members else "",
        "event_receipts": True,
        "event_payload": {
            "receipt_run_id": run.id,
            "events": [
                {
                    "event_id": member.id,
                    "type": member.type,
                    "as_of": member.as_of.isoformat(),
                    "data": member.payload,
                }
                for member in members
            ],
        },
    }
    ctx = wake_context(
        item,
        {"name": "测试 agent"},
        {},
        now_text="2026-12-16 10:20:00",
    )
    return (
        render(build_prompt_sections(ctx)),
        render(build_resume_sections(ctx)),
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_heterogeneous_backlog_merges_into_one_turn() -> None:
    """1 在跑时到达 2 涨停 / 3 规则 / 4 资讯 / 5 行情：下一轮必须是一轮四成员。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        legacy = SqlEventStore(session)  # 旧 listener：未声明逐项回执能力
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 1 先到并被认领（正在处理）
        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="e1")
        first = await _claim(store, agent_id, _at(10, 0))
        assert len(first) == 1
        wake1, run1 = first[0]
        assert wake1.event_id is not None

        # 1 还在跑：2/3/4/5 陆续到达（没有 bridge_channel 能力时走认领时 freeze_members）
        await _publish(
            publisher, agent_id, _at(10, 1), event_type="market.limit_up",
            key="e2", payload={"code": "600000", "name": "浦发银行", "price": 10.5, "change_pct": 0.1},
        )
        await _publish(
            publisher, agent_id, _at(10, 2), event_type="risk.take_profit",
            key="e3", payload={"code": "600000", "return_pct": 0.125, "price": 10.5},
        )
        await _publish(
            publisher, agent_id, _at(10, 3), event_type="market.news_flash", key="e4",
            payload={"title": "央行公开市场净投放 2000 亿", "source": "cls"},
        )
        await _publish(
            publisher, agent_id, _at(10, 4), event_type="market.minute", key="e5",
            payload={"modules": {"indexes": {"items": [{"name": "上证指数", "price": 3600}]}}},
        )
        queued = await store.list_wakes(agent_id=agent_id)
        assert [w.status for w in queued if w.id != wake1.id] == ["queued"] * (len(queued) - 1)

        # 1 收尾（长任务跑到 10:20，资讯 10:15 窗口已到期）
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome="acted", expected_run_id=run1.id,
            now=_at(10, 20),
        )

        # 下一轮：一次认领应当带走 2/3/4/5
        second = await _claim(store, agent_id, _at(10, 20))
        assert len(second) == 1, "一次认领 = 一轮"
        wake2, run2 = second[0]
        assert wake2.item_receipts is True, "合并后必须按批次下发（逐项回执）"
        members = await store.news_batch_events(wake2.id)
        types = sorted(m.type for m in members)
        assert types == sorted(
            ["market.limit_up", "risk.take_profit", "market.news_flash", "market.minute"]
        ), f"下一轮成员不全：{types}"
        assert len({m.id for m in members}) == 4
        # 两次 run：1 单独一轮，2-5 共用同一轮
        runs = await store.list_runs(agent_id)
        assert len(runs) == 2
        assert {r.state for r in runs} == {"ok", "running"}

        # listener 同一轮 prompt 展示所有成员、类型、关键信息与逐项回执要求（全量 + 续用都要）
        full_prompt, resume_prompt = _listener_prompt(agent_id, wake2, run2, members)
        for prompt in (full_prompt, resume_prompt):
            assert f"本批 {len(members)} 条" in prompt
            assert f"run_id={run2.id}" in prompt
            for member in members:
                assert f"#{member.id}" in prompt
                assert member.type in prompt
            assert "浦发银行" in prompt
            assert "止盈提醒" in prompt
            assert "央行公开市场净投放 2000 亿" in prompt
            assert "上证指数" in prompt
        # 第一轮 run 没带 batch item_receipts，第二轮带
        assert wake2.item_receipts is True

        # 旧 listener 看不到这条批次（能力不匹配时不得降级成单条把成员吞掉）
        assert await _claim(legacy, agent_id, _at(10, 20)) == []
        legacy_batch = await ClaimWakes(legacy).execute(
            now=_at(10, 20), agent_id=agent_id, commit=False, limit=1,
        )
        assert legacy_batch == []

        # 逐项收尾：所有成员落 outcome 后才关 run；回执可按事件追溯
        results = [
            {
                "event_id": m.id,
                "outcome": "acted" if m.type in {"market.limit_up", "risk.take_profit"} else "noop",
                "summary": "已处理" if m.type in {"market.limit_up", "risk.take_profit"} else "",
            }
            for m in members
        ]
        missing, outcome, summary = await record_results(session, wake2, run2.id, results)
        assert missing == [] and outcome == "acted"
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome=outcome, summary=summary,
            expected_run_id=run2.id, now=_at(10, 21),
        )
        receipts = await store.event_receipts_for(agent_id, [m.id for m in members])
        assert receipts[members[0].id]["outcome"] in {"acted", "noop"}
        assert all(receipts[m.id]["outcome"] is not None for m in members)
        acked = await store.completed_news_ids(f"wake:{wake2.id}", agent_id)
        assert sorted(acked) == sorted(m.id for m in members)


@pytest.mark.asyncio(loop_scope="session")
async def test_future_or_unready_events_are_not_pulled_early() -> None:
    """未到期的资讯批不提前并进上一轮：按各自 run_after 分批投递。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="e1")
        first = await _claim(store, agent_id, _at(10, 0))
        wake1, run1 = first[0]
        await _publish(publisher, agent_id, _at(10, 3), event_type="market.news_flash", key="news")
        up = await _publish(publisher, agent_id, _at(10, 4), event_type="market.limit_up", key="up")
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome="acted", expected_run_id=run1.id, now=_at(10, 6)
        )
        # 10:06 时资讯批 due=10:15 还没到，只能带走已就绪的涨停
        second = await _claim(store, agent_id, _at(10, 6))
        assert len(second) == 1
        wake2, run2 = second[0]
        assert wake2.event_id == up.event.id and wake2.item_receipts is False
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome="noop", expected_run_id=run2.id, now=_at(10, 7)
        )
        # 10:16 资讯批已到期（10:15 整点给匹配的行情 tick 留 40s 等待窗），
        # 下一轮只带资讯，不被提前合并也不丢
        third = await _claim(store, agent_id, _at(10, 16))
        assert len(third) == 1
        wake3, _run3 = third[0]
        members3 = await store.news_batch_events(wake3.id)
        assert [m.subject_id for m in members3] == ["news"]


@pytest.mark.asyncio(loop_scope="session")
async def test_p0_wake_is_not_delayed_or_merged() -> None:
    """P0（风控/紧急）照旧单独一轮立即投递，不并入普通批次、也不被普通事件拖住。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="e1")
        wake1, run1 = (await _claim(store, agent_id, _at(10, 0)))[0]
        await _publish(publisher, agent_id, _at(10, 1), event_type="market.limit_up", key="up")
        p0 = await _publish(
            publisher, agent_id, _at(10, 2), event_type="risk.stop_loss", key="stop",
            payload={"code": "600000", "return_pct": -0.08, "price": 9.2},
        )
        assert p0.woken_agents == [agent_id]
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome="acted", expected_run_id=run1.id, now=_at(10, 3)
        )
        # P0 先被认领，且不把 queued 的涨停吞进自己的批次
        urgent = await _claim(store, agent_id, _at(10, 3))
        assert len(urgent) == 1
        uwake, urun = urgent[0]
        umembers = await store.news_batch_events(uwake.id)
        assert [m.type for m in umembers] in ([], ["risk.stop_loss"])
        assert uwake.item_receipts is False
        await CompleteWake(store).execute(
            session_id=f"wake:{uwake.id}", outcome="acted", expected_run_id=urun.id, now=_at(10, 4)
        )
        # 下一轮才拿普通积压涨停
        normal = await _claim(store, agent_id, _at(10, 4))
        assert len(normal) == 1
        nwake, _ = normal[0]
        assert nwake.item_receipts is False
        up_event = await store.get_event(nwake.event_id)
        assert up_event is not None and up_event.type == "market.limit_up"


@pytest.mark.asyncio(loop_scope="session")
async def test_other_agent_and_account_scope_are_not_mixed() -> None:
    """不同 Agent / 账户范围的事件不能混进同一批。"""
    agent_a, agent_b = uuid4(), uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_a)
        await _subscribe(store, agent_b)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        await _publish(publisher, agent_a, _at(10, 0), event_type="trading.order_filled", key="a1")
        wake_a, run_a = (await _claim(store, agent_a, _at(10, 0)))[0]
        await _publish(publisher, agent_a, _at(10, 1), event_type="market.limit_up", key="a2")
        await _publish(publisher, agent_b, _at(10, 2), event_type="market.limit_up", key="b2")
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_a.id}", outcome="acted", expected_run_id=run_a.id, now=_at(10, 3)
        )
        second = await _claim(store, agent_a, _at(10, 3))
        assert len(second) == 1
        wake2, _ = second[0]
        assert wake2.item_receipts is False
        a_event = await store.get_event(wake2.event_id)
        assert a_event is not None and a_event.payload.get("title") == "a2"
        # B 自己的唤醒仍在队列（没有并进 A 的批次）
        b_wakes = await store.list_wakes(agent_id=agent_b)
        assert len(b_wakes) == 1 and b_wakes[0].status == "queued"


@pytest.mark.asyncio(loop_scope="session")
async def test_large_backlog_caps_members_and_continues_next_round() -> None:
    """大批次有成员上限：超限的保持 queued，下一轮续批，一条不丢。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        # 认证过的 listener 能力让发布侧也走 attach 路径（同一批最多 MAX_BATCH_MEMBERS 条）
        await _capability(session, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="e1")
        wake1, run1 = (await _claim(store, agent_id, _at(10, 0)))[0]
        total = MAX_BATCH_MEMBERS + 8
        for index in range(total):
            await _publish(
                publisher, agent_id, _at(10, 1, index), event_type="market.limit_up",
                key=f"up-{index}", payload={"code": f"600{index:03d}", "name": f"票{index}"},
            )
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome="acted", expected_run_id=run1.id, now=_at(10, 3)
        )
        first_batch = await _claim(store, agent_id, _at(10, 3))
        assert len(first_batch) == 1
        bwake, brun = first_batch[0]
        first_members = await store.news_batch_events(bwake.id)
        assert len(first_members) == MAX_BATCH_MEMBERS
        seen = {m.id for m in first_members}
        # 未确认（只确认前 10 条）时不会关 run；先全部确认再收尾，下一轮只带剩余
        await record_results(
            session, bwake, brun.id,
            [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in first_members],
        )
        await CompleteWake(store).execute(
            session_id=f"wake:{bwake.id}", outcome="noop", expected_run_id=brun.id, now=_at(10, 4)
        )
        next_batch = await _claim(store, agent_id, _at(10, 4))
        assert len(next_batch) == 1
        nwake, _ = next_batch[0]
        remaining_members = await store.news_batch_events(nwake.id)
        assert len(remaining_members) == total - MAX_BATCH_MEMBERS
        assert seen.isdisjoint({m.id for m in remaining_members})
        assert len(seen) + len(remaining_members) == total
        assert all(m.type == "market.limit_up" for m in remaining_members)


class _FakeListenerClient:
    """listener 的 HTTP 客户端替身：认领一次、记录 done，不碰网络。"""

    def __init__(self, item: dict) -> None:
        self._items = [item]
        self.claim_calls = 0
        self.done_calls = 0
        self.done_payloads: list[dict] = []

    async def claim(self, *, agent_id: str | None = None, limit: int = 1) -> list[dict]:
        self.claim_calls += 1
        if not self._items:
            return []
        item, self._items = self._items[0], []
        return [item]

    async def recent_events(self, limit: int = 10) -> list[dict]:
        return []

    async def me(self) -> dict:
        return {"name": "测试 agent"}

    async def environment(self) -> dict:
        return {}

    async def rebuild_key(self) -> dict:
        return {}

    async def turn_state(self, batch_id: str) -> dict:
        return {"cancelled": False, "finished": False}

    async def cli_session(self, cli: str) -> str:
        return ""

    async def report_prompt(self, body: dict, **_: object) -> dict:
        return {"created": True}

    async def set_cli_session(self, *args: object, **kwargs: object) -> None:
        return None

    async def turn_cancel_requested(self, batch_id: str) -> bool:
        return False

    async def turn_events(self, batch_id: str, events: list[dict]) -> dict:
        return {"count": len(events)}

    async def done(self, **kwargs: object) -> dict:
        self.done_calls += 1
        self.done_payloads.append(dict(kwargs))
        return {"run_closed": True, "outcome": "acted", "public_summary": "四类事件已处理"}


@pytest.mark.asyncio(loop_scope="session")
async def test_listener_drain_renders_batch_and_late_event_stays_next_turn(tmp_path, monkeypatch) -> None:
    """真实 listener `_drain`: 一轮模型只看到 2–5，6 在批次冻结后到达只能下一轮。

    与上一个用例的区别：这里不手拼 prompt，而是把服务端认领回执交给
    `Listener._drain`，由 `_context` / `wake_context` 生成真实 prompt，再用 fake
    transport 统计实际调用次数；agent 的 `wake_done` 也走 `record_results` +
    `CompleteWake`，逐项回执落在同一批成员上。
    """
    from app.agent.listener import daemon as daemon_mod
    from app.agent.listener.runner import RunResult

    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        await _capability(session, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="d1")
        first = await _claim(store, agent_id, _at(10, 0))
        wake1, run1 = first[0]
        cases: list[tuple[int, int, str, str, dict]] = [
            (10, 1, "market.limit_up", "d2", {"code": "600000", "name": "浦发银行"}),
            (10, 2, "risk.take_profit", "d3", {"code": "600000", "return_pct": 0.125}),
            (10, 3, "market.news_flash", "d4", {"title": "央行公开市场净投放 2000 亿"}),
            (10, 4, "market.minute", "d5", {"modules": {"indexes": {"items": [{"name": "上证指数", "price": 3600}]}}}),
        ]
        for hour, minute, event_type, key, payload in cases:
            await _publish(
                publisher, agent_id, _at(hour, minute), event_type=event_type, key=key, payload=payload,
            )
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome="acted", expected_run_id=run1.id, now=_at(10, 20),
        )

        second = await _claim(store, agent_id, _at(10, 20))
        wake2, run2 = second[0]
        members = await store.news_batch_events(wake2.id)
        assert len(members) == 4

        item = {
            "agent_id": str(agent_id),
            "session_id": f"wake:{wake2.id}",
            "run_id": run2.id,
            "origin": run2.origin,
            "access": run2.access,
            "event_type": members[0].type,
            "event_receipts": True,
            "batch_id": f"turn-run-{run2.id}",
            "event_payload": {
                "receipt_run_id": run2.id,
                "batch_id": f"turn-run-{run2.id}",
                "events": [
                    {
                        "event_id": m.id,
                        "type": m.type,
                        "as_of": m.as_of.isoformat(),
                        "data": m.payload,
                    }
                    for m in members
                ],
            },
        }
        client = _FakeListenerClient(item)
        listener = daemon_mod.Listener(
            daemon_mod.ListenerConfig(
                agent_id=str(agent_id), cli="claude", workdir=tmp_path, transport="cli",
                skill_sync=False, auto_update=False,
            )
        )
        listener.client = client  # type: ignore[assignment]  # 鸭子类型 fake，只实现 _drain 用到的协议
        monkeypatch.setattr(daemon_mod, "memory_sync_enabled", lambda: False)

        prompts: list[str] = []
        late_event_id: dict[str, int] = {}

        async def fake_run(
            preset, prompt, *, cwd, env=None, timeout=0, command=None, on_line=None,
            on_progress=None, on_session=None, on_thinking=None, on_block=None,
            cancel_check=None, token_limit=None, on_usage=None, soft_timeout=None,
        ):
            prompts.append(prompt)
            results = [
                {
                    "event_id": m.id,
                    "outcome": "acted" if m.type in {"market.limit_up", "risk.take_profit"} else "noop",
                    "summary": "已看",
                }
                for m in members
            ]
            missing, outcome, summary = await record_results(session, wake2, run2.id, results)
            assert missing == []
            await CompleteWake(store).execute(
                session_id=f"wake:{wake2.id}", outcome=outcome, summary=summary,
                expected_run_id=run2.id, now=_at(10, 21),
            )
            # 本轮批次已经冻结并收尾后才到的事件：只能是下一轮，不能被这一轮补领。
            late = await _publish(
                publisher, agent_id, _at(10, 21), event_type="market.limit_up",
                key="d6", payload={"code": "000001", "name": "平安银行"},
            )
            late_event_id["id"] = late.event.id
            return RunResult(exit_code=0, stdout="", stderr="", duration_s=0.1, session_id="sid-drain")

        monkeypatch.setattr(daemon_mod, "run_cli_streaming", fake_run)
        processed = await listener._drain()

        assert processed == 1
        assert client.claim_calls == 2, "第一次拿到批次，第二次空页；不应为 6 再开一轮"
        assert len(prompts) == 1, "四条成员只能让模型跑一次"
        prompt = prompts[0]
        assert "本批 4 条" in prompt
        for member in members:
            assert f"#{member.id}" in prompt
            assert member.type in prompt
        assert "浦发银行" in prompt and "止盈" in prompt
        assert "央行公开市场净投放 2000 亿" in prompt and "上证指数" in prompt
        assert f"#{late_event_id['id']}" not in prompt
        assert client.done_calls == 1
        receipts = await store.event_receipts_for(agent_id, [m.id for m in members])
        assert {m.id for m in members} <= set(receipts)
        assert all(receipts[m.id]["outcome"] is not None for m in members)

        nxt = await _claim(store, agent_id, _at(10, 22))
        assert len(nxt) == 1
        next_wake, _ = nxt[0]
        assert next_wake.event_id == late_event_id["id"]


async def _publish_news_group(
    publisher: PublishEvent, agent_id: UUID, now: datetime, prefix: str, count: int,
) -> list[int]:
    ids: list[int] = []
    for i in range(count):
        receipt = await _publish(
            publisher, agent_id, now, event_type="market.news_flash",
            key=f"{prefix}-{i}", payload={"title": f"{prefix} 第 {i} 条"},
        )
        ids.append(receipt.event.id)
    return ids


@pytest.mark.asyncio(loop_scope="session")
async def test_freeze_counts_candidate_batch_members_not_just_root() -> None:
    """候选本身是资讯批时，成员数/预算按整批算，不能只算根事件。

    根 1 条 + 候选 A 20 条 + 候选 B 20 条 + 候选 C 33 条：A 合入后 21 条；
    B/C 都不能再合入（32 上限），必须留在队列里下一轮可领。C 自身已超 32
    （静默期 `append_to_news_batch` 没有上限），认领时按 32 冻结、超出的 1 条
    真实续批——不截断、不吞成员、不提前写回执。
    """
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        # 不订实时行情：资讯走独立的资讯批（否则 feed_ride 会把每条都并进行情唤醒，
        # 构造不出「候选自身已是一个成批根」的场景）。
        await _subscribe(store, agent_id, on=["market.*", "trading.*", "risk.*", "schedule.*"])
        await _capability(session, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 0})

        await _publish(publisher, agent_id, _at(10, 0), event_type="trading.order_filled", key="root")
        await _publish_news_group(publisher, agent_id, _at(10, 1), "A", 20)
        await _publish_news_group(publisher, agent_id, _at(10, 2), "B", 20)
        c_ids = await _publish_news_group(publisher, agent_id, _at(10, 3), "C", 33)

        first = await _claim(store, agent_id, _at(10, 5))
        wake1, run1 = first[0]
        members1 = await store.news_batch_events(wake1.id)
        assert len(members1) == 21, "A 整批 20 条 + 根事件 1 条，不能只算根事件"
        assert {m.id for m in members1}.isdisjoint(
            {w.event_id for w in await store.list_wakes(agent_id=agent_id) if w.status == "queued"}
        )

        results = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members1]
        missing, outcome, summary = await record_results(session, wake1, run1.id, results)
        assert missing == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome=outcome, summary=summary,
            expected_run_id=run1.id, now=_at(10, 6),
        )

        queued = [w for w in await store.list_wakes(agent_id=agent_id) if w.status == "queued"]
        assert len(queued) == 2, "B 和 C 必须各自留在队列，不能被父批吞掉"

        second = await _claim(store, agent_id, _at(10, 6))
        wake2, run2 = second[0]
        members2 = await store.news_batch_events(wake2.id)
        assert len(members2) == 20
        assert all(m.id not in {x.id for x in members1} for m in members2)
        results2 = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members2]
        missing2, outcome2, summary2 = await record_results(session, wake2, run2.id, results2)
        assert missing2 == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome=outcome2, summary=summary2,
            expected_run_id=run2.id, now=_at(10, 7),
        )

        third = await _claim(store, agent_id, _at(10, 7))
        wake3, run3 = third[0]
        members3 = await store.news_batch_events(wake3.id)
        assert len(members3) == MAX_BATCH_MEMBERS, "C 自身 33 条超上限：冻结时必须按 32 条拆"
        assert all(m.id not in {x.id for x in members1 + members2} for m in members3)
        results3 = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members3]
        missing3, outcome3, summary3 = await record_results(session, wake3, run3.id, results3)
        assert missing3 == []
        # 拆出去的成员不能跟着本批一起被标成 acked（账本 join key 必须按事件重指）。
        tail_ids = set(c_ids) - {m.id for m in members3}
        assert len(tail_ids) == 1
        acknowledged = await store.event_receipts_for(agent_id, c_ids)
        assert tail_ids.isdisjoint(acknowledged), "拆出去的成员不能跟着本批被标成已回执"
        await CompleteWake(store).execute(
            session_id=f"wake:{wake3.id}", outcome=outcome3, summary=summary3,
            expected_run_id=run3.id, now=_at(10, 8),
        )

        fourth = await _claim(store, agent_id, _at(10, 8))
        wake4, run4 = fourth[0]
        members4 = await store.news_batch_events(wake4.id)
        assert len(members4) == 1, "超出的那条必须真实续批，不能被截断丢掉"
        results4 = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members4]
        missing4, outcome4, summary4 = await record_results(session, wake4, run4.id, results4)
        assert missing4 == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake4.id}", outcome=outcome4, summary=summary4,
            expected_run_id=run4.id, now=_at(10, 9),
        )
        # 33 条按入库顺序拆成 32 + 1：不重、不漏、不跳号。
        assert [m.id for m in members3 + members4] == sorted(c_ids)
        assert [m.id for m in members3 + members4] == c_ids
        all_members = members1 + members2 + members3 + members4
        receipts = await store.event_receipts_for(agent_id, [m.id for m in all_members])
        assert {m.id for m in all_members} <= set(receipts)
        assert all(receipts[m.id]["outcome"] is not None for m in all_members)
        assert len({m.id for m in all_members}) == len(all_members)
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []


@pytest.mark.asyncio(loop_scope="session")
async def test_payload_budget_splits_large_members_without_losing_events() -> None:
    """单条 payload 很大时不能为了凑批把 ctx 撑爆：超预算的事件另起可领取的批。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id, on=["market.*", "trading.*", "risk.*", "schedule.*"])
        publisher = PublishEvent(store)

        event_types = [
            "trading.order_filled",
            "market.limit_up",
            "risk.take_profit",
            "schedule.pre_plan",
        ]
        published = []
        for index, event_type in enumerate(event_types):
            receipt = await _publish(
                publisher, agent_id, _at(10, index), event_type=event_type,
                key=f"big-{index}",
                payload={"codes": [f"60000{i}" for i in range(300)], "blob": "x" * 6000},
            )
            published.append(receipt.event.id)

        claimed_ids: list[int] = []
        rounds = 0
        for round_index in range(8):
            batch = await _claim(store, agent_id, _at(10, 10 + round_index))
            if not batch:
                break
            rounds += 1
            wake, run = batch[0]
            members = await store.news_batch_events(wake.id)
            if wake.item_receipts:
                member_ids = [member.id for member in members]
                results = [
                    {"event_id": event_id, "outcome": "noop", "summary": ""}
                    for event_id in member_ids
                ]
                missing, outcome, summary = await record_results(
                    session, wake, run.id, results
                )
                assert missing == []
            else:
                member_ids = [wake.event_id]
                outcome, summary = "noop", ""
            claimed_ids.extend(member_ids)
            await CompleteWake(store).execute(
                session_id=f"wake:{wake.id}", outcome=outcome, summary=summary,
                expected_run_id=run.id,
                now=_at(10, 10 + round_index) + timedelta(seconds=1),
            )

        assert sorted(claimed_ids) == sorted(published)
        assert len(claimed_ids) == len(set(claimed_ids)) == 4
        assert rounds == 4, "超预算的成员必须分轮可领，不能硬塞进同一批"


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("count", [33, 64, 65])
async def test_preexisting_news_batch_splits_within_caps(count: int) -> None:
    """静默期累积出来的资讯批在认领时按真实成员收敛：每轮 ≤32 条、正文 ≤ 预算。

    `append_to_news_batch` 在生产链路上没有上限（静默期只是不投递），所以「一个已经
    成批的根批 33/64/65 条」是真实可达的。冻结时必须按成员上限拆成续批：不截断、
    不丢成员、不重复回执，逐轮都能前进（最终队列无饥饿）。
    """
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id, on=["market.*", "trading.*", "risk.*", "schedule.*"])
        await _capability(session, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 0})
        published = await _publish_news_group(publisher, agent_id, _at(10, 1), "N", count)
        # 一条根唤醒里装下了整批（静默期没有上限）。
        assert len(await store.list_wakes(agent_id=agent_id, status="queued")) == 1

        claimed: list[int] = []
        round_sizes: list[int] = []
        for round_index in range(8):
            now = _at(10, 5 + round_index)
            batch = await _claim(store, agent_id, now)
            if not batch:
                break
            assert len(batch) == 1, "一次只开一轮模型调用"
            wake, run = batch[0]
            members = await store.news_batch_events(wake.id)
            assert len(members) <= MAX_BATCH_MEMBERS
            assert (
                sum(payload_chars(m.payload) for m in members) <= MAX_BATCH_PAYLOAD_CHARS
            ), "冻结的批不能超过正文预算"
            round_sizes.append(len(members))
            results = [
                {"event_id": m.id, "outcome": "noop", "summary": ""} for m in members
            ]
            missing, outcome, summary = await record_results(session, wake, run.id, results)
            assert missing == []
            await CompleteWake(store).execute(
                session_id=f"wake:{wake.id}", outcome=outcome, summary=summary,
                expected_run_id=run.id, now=now + timedelta(seconds=1),
            )
            claimed.extend(m.id for m in members)

        assert claimed == published, "原始 ID 与入库顺序必须完整保留（不重不漏）"
        assert round_sizes == [MAX_BATCH_MEMBERS] * (count // MAX_BATCH_MEMBERS) + (
            [count % MAX_BATCH_MEMBERS] if count % MAX_BATCH_MEMBERS else []
        )
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []
        receipts = await store.event_receipts_for(agent_id, published)
        assert set(published) <= set(receipts)


@pytest.mark.asyncio(loop_scope="session")
async def test_single_over_budget_event_advances_alone() -> None:
    """单条 payload 自己就超正文预算：单独成批前进（不拆散、不吞掉），详情按 ID 取。

    预算不能靠「拆」解决单条超大的事件（拆不出更小的一条），所以它的批只有自己一条；
    后面的事件不能被塞进来（塞进来就必然超预算），只能等下一轮。prompt 里正文按
    渲染预算截断，完整内容走 `event_list(event_ids=...)`。
    """
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store)
        big = await _publish(
            publisher, agent_id, _at(10, 0), event_type="market.news_flash",
            key="big", payload={"title": "超大 payload 资讯", "blob": "x" * 12_000},
        )
        small = await _publish(
            publisher, agent_id, _at(10, 1), event_type="risk.take_profit",
            key="small", payload={"code": "600000"},
        )
        assert payload_chars(big.event.payload) > MAX_BATCH_PAYLOAD_CHARS

        first = await _claim(store, agent_id, _at(10, 5))
        assert len(first) == 1, "一次只开一轮模型调用"
        wake1, run1 = first[0]
        members1 = await store.news_batch_events(wake1.id)
        assert [m.id for m in members1] == [big.event.id], "超预算的单条必须自己成批前进"
        prompt, _ = _listener_prompt(agent_id, wake1, run1, members1)
        assert f"#{big.event.id}" in prompt
        assert len(prompt) < MAX_BATCH_PAYLOAD_CHARS, "prompt 不能把整条大 payload 塞进去"
        # 详情入口：按 event_id 取回完整 payload（listener 的 event_list 工具走同一条）。
        detail = await store.list_events(ids=[big.event.id], limit=100)
        assert [e.id for e in detail] == [big.event.id]
        assert len(detail[0].payload["blob"]) == 12_000
        # 后一条没被吞进超预算的批：还在队列里，下一轮能领到。
        assert [w.event_id for w in await store.list_wakes(agent_id=agent_id, status="queued")] == [
            small.event.id
        ]

        results = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members1]
        missing, outcome, summary = await record_results(session, wake1, run1.id, results)
        assert missing == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake1.id}", outcome=outcome, summary=summary,
            expected_run_id=run1.id, now=_at(10, 6),
        )

        second = await _claim(store, agent_id, _at(10, 6))
        wake2, run2 = second[0]
        # 后一条是普通单事件唤醒（不是批），成员就是它自己。
        assert wake2.event_id == small.event.id
        assert wake2.item_receipts is False
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome="noop", summary="",
            expected_run_id=run2.id, now=_at(10, 7),
        )
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []


@pytest.mark.asyncio(loop_scope="session")
async def test_duplicate_publish_keeps_one_member_and_one_receipt() -> None:
    """同一条事件被重复发布（dedupe_key 相同）只能是一个成员、一份回执。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store)
        first = await _publish(
            publisher, agent_id, _at(10, 0), event_type="market.limit_up",
            key="dup", payload={"code": "600000"},
        )
        other = await _publish(
            publisher, agent_id, _at(10, 1), event_type="risk.take_profit",
            key="other", payload={"code": "600001"},
        )
        again = await _publish(
            publisher, agent_id, _at(10, 2), event_type="market.limit_up",
            key="dup", payload={"code": "600000"},
        )
        assert again.created is False, "同 dedupe_key 的重复发布必须命中幂等，不再入队"
        assert again.event.id == first.event.id

        batch = await _claim(store, agent_id, _at(10, 5))
        wake, run = batch[0]
        members = await store.news_batch_events(wake.id)
        assert [m.id for m in members] == [first.event.id, other.event.id], "重复发布不能多出成员"
        results = [{"event_id": m.id, "outcome": "acted", "summary": "已记录"} for m in members]
        missing, outcome, summary = await record_results(session, wake, run.id, results)
        assert missing == [] and outcome == "acted"
        # 重复提交同一份回执是幂等的，不会报「重复事件编号」。
        missing_again, outcome_again, _ = await record_results(session, wake, run.id, results)
        assert missing_again == [] and outcome_again == "acted"
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome=outcome_again, summary=summary,
            expected_run_id=run.id, now=_at(10, 6),
        )
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []
        receipts = await store.event_receipts_for(agent_id, [first.event.id, other.event.id])
        assert set(receipts) >= {first.event.id, other.event.id}


@pytest.mark.asyncio(loop_scope="session")
async def test_claimed_batch_members_are_frozen_until_lease_reap() -> None:
    """租约中的批不再吸收新成员；超时重投后成员不变，迟到事件下一轮单独前进。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store)
        # 同类型 P1 会被 publish 层的 coalesce 合掉（只留一条待唤醒），所以用不同类型。
        frozen: list[int] = []
        for index, event_type in enumerate(
            ("market.limit_up", "risk.take_profit", "trading.order_filled")
        ):
            receipt = await _publish(
                publisher, agent_id, _at(10, index), event_type=event_type,
                key=f"frozen-{index}", payload={"code": f"60000{index}"},
            )
            frozen.append(receipt.event.id)

        batch = await _claim(store, agent_id, _at(10, 5))
        assert len(batch) == 1
        wake, run = batch[0]
        assert [m.id for m in await store.news_batch_events(wake.id)] == frozen
        assert wake.attempts == 1

        late = await _publish(
            publisher, agent_id, _at(10, 5, 30), event_type="market.limit_down",
            key="late", payload={"code": "600004"},
        )
        # 租约里再冻一次（另一个 claim 撞上同一 wake）：成员不能变。
        assert await freeze_members(session, wake.id, _at(10, 5, 40)) is True
        assert [m.id for m in await store.news_batch_events(wake.id)] == frozen
        assert [w.event_id for w in await store.list_wakes(agent_id=agent_id, status="queued")] == [
            late.event.id
        ]

        # 认领后进程崩了：run 一直 running 没有回执，超时兜底回收（started_at 是真实
        # 时钟，所以回收用真实 now 往后推；退避的 run_after 也从这里算）。
        reaped = await ReapTimeouts(store, timeout_seconds=1).execute(
            now=now_utc() + timedelta(seconds=120)
        )
        assert run.id in {item.run.id for item in reaped}
        current = await store.get_run_by_session(f"wake:{wake.id}")
        assert current is not None and current.state == "timeout"
        requeued = await store.get_wake(wake.id)
        assert requeued is not None and requeued.status == "queued"
        assert requeued.attempts == 1, "超时重投不重复计次"
        assert requeued.run_after is not None

        # 退避到点后重领：还是同一批成员（租约里没被改），不重不漏。
        retry_now = requeued.run_after + timedelta(seconds=1)
        retry = await _claim(store, agent_id, retry_now)
        wake2, run2 = retry[0]
        assert wake2.id == wake.id, "重投的是同一条唤醒，不新开批次"
        members = await store.news_batch_events(wake2.id)
        assert [m.id for m in members] == frozen, "重试不能丢成员、不能多成员"
        results = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members]
        missing, outcome, summary = await record_results(session, wake2, run2.id, results)
        assert missing == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome=outcome, summary=summary,
            expected_run_id=run2.id, now=retry_now + timedelta(seconds=1),
        )

        # 迟到的那条下一轮单独前进（不饥饿）。
        third = await _claim(store, agent_id, retry_now + timedelta(seconds=10))
        wake3, run3 = third[0]
        assert wake3.event_id == late.event.id
        await CompleteWake(store).execute(
            session_id=f"wake:{wake3.id}", outcome="noop", summary="",
            expected_run_id=run3.id, now=retry_now + timedelta(seconds=11),
        )
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []
        # 批次成员逐条回执；迟到的单事件唤醒按「整条唤醒完成」收尾（没有成员行）。
        receipts = await store.event_receipts_for(agent_id, frozen)
        assert set(receipts) >= set(frozen)
        finished = await store.get_wake(wake3.id)
        assert finished is not None and finished.status == "done"


@pytest.mark.asyncio(loop_scope="session")
async def test_frozen_over_cap_batch_keeps_members_and_renders_details() -> None:
    """已冻结的超上限批不再拆成员：正文走渲染预算，明细按 event_id 取回。

    `append_to_news_batch` 在静默期没有上限，历史数据（或修复前就认领过、
    attempts>0 的重试批）确实可能存在 33 条以上的已冻结批次。这类批次不能拆：
    成员与该 run 的回执集绑定，把成员移走会让「谁确认过哪一条」失去依据
    （`freeze_members` 在 `attempts or claimed_at` 时直接放行）。
    安全的替代是渲染预算——prompt 只展开预算内的成员，其余按 event_id 列出并给出
    `event_list(event_ids=[...], limit=100)` 明细入口；33 条逐条回执全部可落账，
    不丢、不重、不饥饿。
    """
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        # 不订实时行情：资讯走独立的资讯批（否则 feed_ride 会把每条都并进行情唤醒）。
        await _subscribe(store, agent_id, on=["market.*", "trading.*", "risk.*", "schedule.*"])
        await _capability(session, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 0})

        ids: list[int] = []
        for index in range(MAX_BATCH_MEMBERS + 1):
            receipt = await _publish(
                publisher, agent_id, _at(10, 0), event_type="market.news_flash",
                key=f"frozen-{index}",
                payload={
                    "title": f"冻结批第 {index} 条 " + "标" * 200,
                    "summary": "摘" * 700,
                    "blob": "y" * 3_000,
                },
            )
            ids.append(receipt.event.id)

        # 模拟「修复前就已认领过」：attempts>0 的批属于重试，成员必须原样保留。
        wake_id = (
            await session.execute(
                text("SELECT wake_id FROM news_batch_event WHERE event_id = :eid"),
                {"eid": ids[0]},
            )
        ).scalar_one()
        await session.execute(
            text("UPDATE wake_queue SET attempts = 1 WHERE id = :wid"), {"wid": wake_id}
        )

        claimed = await _claim(store, agent_id, _at(10, 5))
        assert len(claimed) == 1, "一次只开一轮模型调用"
        wake, run = claimed[0]
        members = await store.news_batch_events(wake.id)
        assert [m.id for m in members] == ids, "已冻结批的成员与原顺序不能被改动"
        assert len(members) > MAX_BATCH_MEMBERS, "重试批按协议放行（成员不搬走）"
        assert await store.list_wakes(agent_id=agent_id, status="queued") == [], "不额外造排队批"

        # 正文预算：超出的成员只列 event_id，且都指向明细入口。
        prompt, _ = _listener_prompt(agent_id, wake, run, members)
        assert "上下文预算内未展开" in prompt
        unrendered = [eid for eid in ids if f"#{eid} " in prompt]
        assert set(unrendered) == set(ids), "33 条都要能在 prompt 里按编号找到"
        assert "event_list(event_ids=[...], limit=100)" in prompt

        # 明细入口：按 ID 取回完整 payload（listener 的 event_list 工具走同一条）。
        detail = await store.list_events(ids=ids, limit=100)
        assert {e.id for e in detail} == set(ids)
        assert all(len(e.payload["blob"]) == 3_000 for e in detail)

        results = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members]
        missing, outcome, summary = await record_results(session, wake, run.id, results)
        assert missing == [], "33 条逐项回执都要能落账"
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome=outcome, summary=summary,
            expected_run_id=run.id, now=_at(10, 6),
        )
        receipts = await store.event_receipts_for(agent_id, ids)
        assert set(receipts) == set(ids), "每条都拿到了自己的回执，不重不漏"
        finished = await store.get_wake(wake.id)
        assert finished is not None and finished.status == "done"
