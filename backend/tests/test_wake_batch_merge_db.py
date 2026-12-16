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
from app.shared.events.application.wake import ClaimWakes, CompleteWake
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.infrastructure.batch_delivery import MAX_BATCH_MEMBERS, record_results
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ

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
) -> None:
    for i in range(count):
        await _publish(
            publisher, agent_id, now, event_type="market.news_flash",
            key=f"{prefix}-{i}", payload={"title": f"{prefix} 第 {i} 条"},
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_freeze_counts_candidate_batch_members_not_just_root() -> None:
    """候选本身是资讯批时，成员数/预算按整批算，不能只算根事件。

    根 1 条 + 候选 A 20 条 + 候选 B 20 条 + 候选 C 33 条：A 合入后 21 条；
    B/C 都不能再合入（32 上限），必须留在队列里下一轮可领。C 自身已超 32，
    也不能被拆散或吞掉。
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
        await _publish_news_group(publisher, agent_id, _at(10, 3), "C", 33)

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
        assert len(members3) == 33
        assert all(m.id not in {x.id for x in members1 + members2} for m in members3)
        results3 = [{"event_id": m.id, "outcome": "noop", "summary": ""} for m in members3]
        missing3, outcome3, summary3 = await record_results(session, wake3, run3.id, results3)
        assert missing3 == []
        await CompleteWake(store).execute(
            session_id=f"wake:{wake3.id}", outcome=outcome3, summary=summary3,
            expected_run_id=run3.id, now=_at(10, 8),
        )
        all_members = members1 + members2 + members3
        receipts = await store.event_receipts_for(agent_id, [m.id for m in all_members])
        assert {m.id for m in all_members} <= set(receipts)
        assert all(receipts[m.id]["outcome"] is not None for m in all_members)
        assert len({m.id for m in all_members}) == len(all_members)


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
