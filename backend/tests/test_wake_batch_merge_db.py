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
from datetime import datetime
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
