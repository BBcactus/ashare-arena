"""静默期未读普通事件补看（owner 2026-12-16）的真实链路测试。

口径：
- 静默期被暂缓的普通事件（涨停 / 风控 / 交易通知…）在**静默窗口外的下一次普通唤醒**
  随回执附 `quiet_backlog`（不凭空多叫一次唤醒）；静默中不抢跑、P0/群聊不混入；
- 资讯有自己的静默摘要/资讯批，行情旧 tick 不是信号，两者都不进补看（避免同条双投）；
- 认领只把 event_id 挂到 `run_record.quiet_backlog`；**成功收尾**才置
  `subscription_skip.digest_delivered_at`；认领后崩溃 / 失败 / 超时重投仍能再次补看；
- 超扫描上限的未读保持未标已读，下一次唤醒续批；同条不因管理员重放/已入队再补一次。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.listener.prompt import (
    QUIET_BACKLOG_TITLE,
    build_prompt_sections,
    build_resume_sections,
    render,
    wake_context,
)
from app.identity.api.deps import require_agent
from app.identity.domain.models import AgentStatus
from app.main import app
from app.shared.events.api import routes
from app.shared.events.application import wake as wake_application
from app.shared.events.application.publish import PublishEvent
from app.shared.events.application.quiet_backlog import ClaimQuietBacklog
from app.shared.events.application.quiet_news_digest import ClaimQuietNewsDigest
from app.shared.events.application.wake import (
    ClaimWakes,
    CompleteWake,
    FailWake,
    ReapTimeouts,
    expired_receipt_fact,
)
from app.shared.events.domain.models import NewEvent, WakePolicyRecord
from app.shared.events.domain.quiet_news import QuietNewsDigest, QuietNewsItem
from app.shared.events.infrastructure.models import RunRecord, SubscriptionSkip
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import user_uuid

DAY1 = datetime(2026, 12, 16, tzinfo=CN_TZ)
DAY2 = DAY1 + timedelta(days=1)


def _at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute)


@asynccontextmanager
async def _session():
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"静默补看用例需要真库：{exc}")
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
            subscribe_on=on or ["market.*", "market.minute", "trading.*", "risk.*", "schedule.*"],
            subscribe_where={},
            priority=1,
            budget=budget if budget is not None else {"quiet_hours": [23, 8]},
        )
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
    subject_type: str | None = None,
):
    body = {"target_agent_id": str(agent_id), "title": key}
    if payload:
        body.update(payload)
    return await publisher.execute(
        NewEvent(
            type=event_type,
            subject_type=subject_type or ("news" if event_type == "market.news_flash" else "agent"),
            subject_id=key,
            dedupe_key=f"{agent_id}-{key}",
            as_of=now,
            payload=body,
            severity=severity,
        ),
        now=now,
        commit=False,
    )


async def _seed_event(session: AsyncSession, agent_id: UUID, *, event_type: str, key: str,
                      when: datetime, payload: dict | None = None, severity: int = 1) -> int:
    row = await session.scalar(
        text(
            "INSERT INTO event(type, severity, subject_type, subject_id, payload, dedupe_key,"
            " origin, trace_id, as_of) VALUES (:t, :s, :st,"
            " :sub, CAST(:payload AS jsonb), :dedupe, 'rule', '', :at) RETURNING id"
        ),
        {
            "t": event_type,
            "s": severity,
            "st": "news" if event_type == "market.news_flash" else "agent",
            "sub": key,
            "payload": json.dumps(payload or {"title": key, "target_agent_id": str(agent_id)}),
            "dedupe": f"{agent_id}-{key}", "at": when,
        },
    )
    assert row is not None
    return int(row)


async def _pending_skips(
    session: AsyncSession, agent_id: UUID
) -> list[tuple[int, str, datetime | None]]:
    rows = (
        await session.execute(
            select(SubscriptionSkip.event_id, SubscriptionSkip.reason, SubscriptionSkip.digest_delivered_at)
            .where(SubscriptionSkip.agent_id == agent_id)
            .order_by(SubscriptionSkip.event_id)
        )
    ).all()
    return [(int(e), r, d) for e, r, d in rows]


def _prompt(agent_id: UUID, wake, run, *, backlog: dict | None = None,
            quiet_news: dict | None = None, batch_members=None) -> tuple[str, str]:
    payload: dict = {}
    if batch_members:
        payload = {
            "receipt_run_id": run.id,
            "events": [
                {
                    "event_id": m.id,
                    "type": m.type,
                    "as_of": m.as_of.isoformat(),
                    "data": m.payload,
                }
                for m in batch_members
            ],
        }
    item = {
        "agent_id": str(agent_id),
        "session_id": f"wake:{wake.id}",
        "run_id": run.id,
        "origin": run.origin,
        "access": run.access,
        "event_type": "market.limit_up",
        "event_receipts": bool(batch_members),
        "event_payload": payload,
    }
    if backlog is not None:
        item["quiet_backlog"] = backlog
    if quiet_news is not None:
        item["quiet_news_digest"] = quiet_news
    ctx = wake_context(item, {"name": "测试 agent"}, {}, now_text="2026-12-17 08:05:00")
    return (
        render(build_prompt_sections(ctx)),
        render(build_resume_sections(ctx)),
    )


def _backlog_payload(total: int = 3, shown: int = 2, *, remaining: int = 0) -> dict:
    start = _at(DAY1, 23, 30)
    return {
        "total": total,
        "shown": shown,
        "omitted": max(0, total - shown),
        "remaining": remaining,
        "range_start": start.isoformat(),
        "range_end": (start + timedelta(minutes=30)).isoformat(),
        "items": [
            {
                "event_id": 800 + index,
                "type": "market.limit_up",
                "as_of": (start + timedelta(minutes=index)).isoformat(),
                "severity": 1,
                "title": f"60000{index} 浦东金桥 涨停",
                "summary": "封板价 10.5 元 · 涨幅 10.00%",
            }
            for index in range(shown)
        ],
    }


# --------------------------------------------------------------- 纯函数 prompt


def test_quiet_backlog_prompt_marks_history_and_retrieval() -> None:
    payload = _backlog_payload(total=13, shown=2, remaining=11)
    item = {
        "agent_id": str(uuid4()), "session_id": "wake:1", "origin": "rule",
        "event_type": "market.limit_up", "event_payload": {},
        "quiet_backlog": payload,
    }
    ctx = wake_context(item, {"name": "测试 agent"}, {}, now_text="2026-12-17 08:05:00")
    full = render(build_prompt_sections(ctx))
    resume = render(build_resume_sections(ctx))
    for rendered in (full, resume):
        assert QUIET_BACKLOG_TITLE in rendered
        assert "**13** 条普通事件" in rendered
        assert "前 2 条" in rendered
        assert "其余 11 条本次没有展开、仍保持未读" in rendered
        assert "下一次唤醒继续补看" in rendered
        assert "#800" in rendered and "#801" in rendered
        assert "600000 浦东金桥 涨停" in rendered
        assert "封板价 10.5 元" in rendered
        assert "另有" not in rendered
        assert "历史事件，不是刚发生的实时信号" in rendered
        assert 'wake_skip_list(since="' in rendered
        assert "按返回项的 `reason` 字段" in rendered and "`quiet_hours`" in rendered
        assert "不是本轮批次成员" in rendered and "event_results" in rendered


def test_no_quiet_backlog_keeps_prompt_byte_identical() -> None:
    agent_id = uuid4()
    absent = {
        "agent_id": str(agent_id), "session_id": "wake:1", "origin": "rule",
        "event_type": "market.limit_up", "event_payload": {},
    }
    explicit_none = {**absent, "quiet_backlog": None}
    ctx_a = wake_context(absent, {"name": "测试 agent"}, {}, now_text="2026-12-17 08:05:00")
    ctx_b = wake_context(explicit_none, {"name": "测试 agent"}, {}, now_text="2026-12-17 08:05:00")
    for builder in (build_prompt_sections, build_resume_sections):
        assert render(builder(ctx_a)) == render(builder(ctx_b))
        assert QUIET_BACKLOG_TITLE not in render(builder(ctx_a))


def test_quiet_backlog_and_quiet_news_sections_coexist_without_duplicate_ids() -> None:
    agent_id = uuid4()
    news = QuietNewsDigest(
        range_start=_at(DAY1, 23, 30), range_end=_at(DAY2, 7, 50), total=1,
        items=(QuietNewsItem(event_id=900, news_id=77, as_of=_at(DAY2, 7, 50),
                             title="隔夜要闻", source="cls", severity=1),),
    ).to_payload()
    item = {
        "agent_id": str(agent_id), "session_id": "wake:1", "origin": "rule",
        "event_type": "market.news_flash", "event_payload": {},
        "quiet_news_digest": news, "quiet_backlog": _backlog_payload(total=1, shown=1),
    }
    ctx = wake_context(item, {"name": "测试 agent"}, {}, now_text="2026-12-17 08:05:00")
    text = render(build_prompt_sections(ctx))
    assert "## 静默期资讯摘要（历史，非实时）" in text
    assert QUIET_BACKLOG_TITLE in text
    assert "隔夜要闻" in text and "#800" in text


# --------------------------------------------------------------- 认领与结算


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_claimed_once_then_settled_on_completion() -> None:
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 静默期（23:30）：涨停 / 止盈提醒被暂缓；旧行情 tick 也被暂缓但不进补看
        up = await _publish(
            publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up",
            payload={"code": "600000", "name": "浦发银行", "price": 10.5, "change_pct": 0.1},
        )
        tp = await _publish(
            publisher, agent_id, _at(DAY1, 23, 31), event_type="risk.take_profit", key="q-tp",
            payload={"code": "600000", "return_pct": 0.12, "price": 10.5},
        )
        tick = await _publish(
            publisher, agent_id, _at(DAY1, 23, 32), event_type="market.minute", key="q-tick",
            payload={"modules": {"indexes": {"items": []}}},
        )
        assert up.woken_agents == [] and tp.woken_agents == [] and tick.woken_agents == []
        wakes = await store.list_wakes(agent_id=agent_id)
        assert wakes == []  # 静默中不抢醒、不凭空建唤醒
        skips = await _pending_skips(session, agent_id)
        assert {event_id for event_id, reason, _ in skips} == {up.event.id, tp.event.id, tick.event.id}
        assert {reason for _, reason, _ in skips} == {"quiet_hours"}
        assert all(delivered is None for _, _, delivered in skips)

        # 08:05 窗口外的普通唤醒（下一轮）
        morning = await _publish(
            publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning",
            payload={"plan": "今天只看不追高"},
        )
        assert morning.woken_agents == [agent_id]
        claimed = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False, limit=1,
        )
        wake, run = claimed[0]

        claim_backlog = ClaimQuietBacklog(store, max_items=10)
        backlog = await claim_backlog.execute(agent_id, run_id=run.id, now=_at(DAY2, 8, 5))
        assert backlog is not None
        assert backlog.total == 2 and backlog.shown == 2 and backlog.omitted == 0
        assert [item.type for item in backlog.items] == ["market.limit_up", "risk.take_profit"]
        payload = backlog.to_payload()
        assert {item["event_id"] for item in payload["items"]} == {up.event.id, tp.event.id}
        assert tick.event.id not in {item["event_id"] for item in payload["items"]}
        assert payload["range_start"] == _at(DAY1, 23, 30).isoformat()
        assert payload["range_end"] == _at(DAY1, 23, 31).isoformat()
        # 「给可实际取回明细」的区间按发布时刻（created_at）筛选，wake_skip_list 用同一口径
        assert payload["retrieve_since"] and payload["retrieve_until"]

        # 认领只挂运行账，不标已读；同一轮重入不会把同一批再挂一份（幂等）
        pending = await _pending_skips(session, agent_id)
        assert all(delivered is None for _, _, delivered in pending)
        stored = await session.scalar(
            select(RunRecord.quiet_backlog).where(RunRecord.id == run.id)
        )
        assert stored is not None
        assert sorted(stored["event_ids"]) == sorted([up.event.id, tp.event.id])
        again = await claim_backlog.execute(agent_id, run_id=run.id, now=_at(DAY2, 8, 5))
        assert again is None  # 本轮 run 已在跑且带未结算补看，不重复挂

        # listener prompt：历史非实时 + 明细 + 可实际取回的入口（全量 + 续用）
        full_prompt, resume_prompt = _prompt(agent_id, wake, run, backlog=payload)
        for body in (full_prompt, resume_prompt):
            assert QUIET_BACKLOG_TITLE in body
            assert f"#{up.event.id}" in body and f"#{tp.event.id}" in body
            assert f"#{tick.event.id}" not in body
            assert "浦发银行" in body and "止盈提醒" in body
            assert "历史事件，不是刚发生的实时信号" in body
            assert 'wake_skip_list(since="' in body

        # 成功收尾才置已读：失败收尾不标，重投还能再补
        await FailWake(store).execute(wake_id=wake.id, run_id=run.id, reason="测试失败", now=_at(DAY2, 8, 6))
        pending_after_fail = await _pending_skips(session, agent_id)
        assert all(delivered is None for _, _, delivered in pending_after_fail)
        retry = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 12), agent_id=agent_id, commit=False, limit=1,
        )
        wake_retry, run_retry = retry[0]
        backlog_retry = await claim_backlog.execute(agent_id, run_id=run_retry.id, now=_at(DAY2, 8, 12))
        assert backlog_retry is not None and backlog_retry.total == 2
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_retry.id}", outcome="noop", expected_run_id=run_retry.id,
            now=_at(DAY2, 8, 13),
        )
        settled = await _pending_skips(session, agent_id)
        by_id = {eid: delivered for eid, _, delivered in settled}
        assert by_id[up.event.id] is not None and by_id[tp.event.id] is not None
        assert by_id[tick.event.id] is None  # 旧行情依然没标（本来就不该补看）
        final_run = await session.scalar(
            select(RunRecord.quiet_backlog).where(RunRecord.id == run_retry.id)
        )
        assert final_run is not None and final_run["settled_at"]
        assert final_run["marked_count"] == 2
        # 下一轮不会再给同一批
        assert await claim_backlog.execute(agent_id, run_id=run_retry.id, now=_at(DAY2, 8, 20)) is None


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_scan_skips_zero_severity_events() -> None:
    """补看只认 `severity > 0`：手工种一条 severity=0 的 quiet skip 行，不得带出去。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        up = await _publish(
            publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up",
            payload={"code": "600000", "name": "浦发银行"},
        )
        assert up.woken_agents == []
        # 真实链路不会产生 severity=0 的 quiet skip；这里直接种行锁住 scan 的过滤。
        quiet_zero = await _seed_event(
            session, agent_id, event_type="market.limit_up", key="q-zero",
            when=_at(DAY1, 23, 31), severity=0,
        )
        await session.execute(
            insert(SubscriptionSkip).values(
                agent_id=agent_id, event_id=quiet_zero, reason="quiet_hours"
            )
        )

        morning = await _publish(
            publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning",
            payload={"plan": "今天只看不追高"},
        )
        assert morning.woken_agents == [agent_id]
        claimed = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False, limit=1,
        )
        wake, run = claimed[0]
        backlog = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_id, run_id=run.id, now=_at(DAY2, 8, 5)
        )
        assert backlog is not None
        assert backlog.total == 1
        assert [item.event_id for item in backlog.items] == [up.event.id]
        # 零严重度那条仍未被读：scan 根本没选中它，本轮运行账上也没有它，
        # 没有 CompleteWake 结算路径可走 → `digest_delivered_at` 保持 NULL。
        skips = {eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)}
        assert skips[quiet_zero] is None
        stored = await session.scalar(
            select(RunRecord.quiet_backlog).where(RunRecord.id == run.id)
        )
        assert stored is not None
        assert sorted(stored["event_ids"]) == [up.event.id]
        # 走一次成功收尾：结算只覆盖运行账挂上的条目（severity>0 那条），
        # 零严重度行仍然留在 `digest_delivered_at IS NULL`。
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome="noop", expected_run_id=run.id,
            now=_at(DAY2, 8, 6),
        )
        settled = await _pending_skips(session, agent_id)
        by_id = {eid: delivered for eid, _, delivered in settled}
        assert by_id[up.event.id] is not None
        assert by_id[quiet_zero] is None


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_news_has_own_digest_and_is_not_repeated_in_backlog() -> None:
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 静默期普通事件 + 静默期资讯（走累计批，不写 quiet_hours skip）
        up = await _publish(
            publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up",
            payload={"code": "600000", "name": "浦发银行"},
        )
        news_batch = await _publish(
            publisher, agent_id, _at(DAY1, 23, 35), event_type="market.news_flash", key="news",
            payload={"title": "隔夜快讯", "source": "cls"},
        )
        assert news_batch.batched_agents == [agent_id] and news_batch.woken_agents == []
        # 另造一条「旧口径」静默资讯跳过行（item 323 之前只落 skip），由 quiet_news_digest 补
        legacy_news_id = await _seed_event(
            session, agent_id, event_type="market.news_flash", key="legacy-news",
            when=_at(DAY1, 23, 40), payload={"title": "老过滤漏掉的隔夜资讯", "news_id": 9001,
                                            "source": "cls", "target_agent_id": str(agent_id)},
        )
        await session.execute(
            insert(SubscriptionSkip).values(
                agent_id=agent_id, event_id=legacy_news_id, reason="quiet_hours"
            )
        )

        # 08:05：资讯批到期，认领时同时附 quiet_news_digest 与 quiet_backlog
        claimed = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False, limit=1,
        )
        wake, run = claimed[0]
        members = await store.news_batch_events(wake.id)
        assert {m.payload.get("title") for m in members} == {"隔夜快讯"}

        digest = await ClaimQuietNewsDigest(store, max_items=10).execute(agent_id, now=_at(DAY2, 8, 5))
        assert digest is not None
        assert [item.event_id for item in digest.items] == [legacy_news_id]

        backlog = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_id, run_id=run.id, now=_at(DAY2, 8, 5)
        )
        assert backlog is not None
        assert backlog.total == 1
        backlog_ids = {item.event_id for item in backlog.items}
        assert up.event.id in backlog_ids
        # 资讯有自己的一条路：既不在 backlog 里，也不重复计入
        assert news_batch.event.id not in backlog_ids
        assert legacy_news_id not in backlog_ids

        full_prompt, resume_prompt = _prompt(
            agent_id, wake, run, backlog=backlog.to_payload(),
            quiet_news=digest.to_payload(), batch_members=members,
        )
        for prompt in (full_prompt, resume_prompt):
            assert "## 静默期资讯摘要（历史，非实时）" in prompt
            assert QUIET_BACKLOG_TITLE in prompt
            assert "老过滤漏掉的隔夜资讯" in prompt
            assert "浦发银行" in prompt
            # 同一条旧口径资讯只在资讯摘要里出现一次，不重复进普通事件补看
            assert prompt.count("老过滤漏掉的隔夜资讯") == 1
            assert f"#{up.event.id}" in prompt


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_in_quiet_and_p0_are_not_attached() -> None:
    """静默期内的 P0 唤醒不读补看；静默外普通唤醒才给。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        await _publish(publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up")
        p0 = await _publish(
            publisher, agent_id, _at(DAY1, 23, 40), event_type="risk.stop_loss", key="p0",
            payload={"code": "600000", "return_pct": -0.08, "price": 9.2},
        )
        assert p0.woken_agents == [agent_id]
        claimed = await ClaimWakes(store).execute(now=_at(DAY1, 23, 40), agent_id=agent_id, commit=False)
        assert len(claimed) == 1
        wake, run = claimed[0]
        assert await ClaimQuietBacklog(store, max_items=10).execute(
            agent_id, run_id=run.id, now=_at(DAY1, 23, 40)
        ) is None  # 静默期内不给
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome="acted", expected_run_id=run.id, now=_at(DAY1, 23, 41)
        )
        # 窗口外正常唤醒：补看仍在（P0 没有把它吃掉）
        await _publish(publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning")
        claimed2 = await ClaimWakes(store).execute(now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False)
        _wake2, run2 = claimed2[0]
        backlog = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_id, run_id=run2.id, now=_at(DAY2, 8, 5)
        )
        assert backlog is not None and backlog.total == 1
        # P0 自身的事件不进入补看（它从来不是 quiet skip）
        assert backlog.items[0].event_id != p0.event.id


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_window_boundaries_and_next_ordinary_wake_resumes() -> None:
    """静默窗口边界：22:59 可主动唤醒，23:00/跨日 00:00/07:59 只暂缓；08:00 后仍只在
    下一次适用普通唤醒时补看，不凭空伪造 08:00 定时唤醒。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})

        # 22:59 窗口外：普通事件立刻唤醒，不落 skip
        before = await _publish(
            publisher, agent_id, _at(DAY1, 22, 59), event_type="market.limit_up", key="b-2259",
            payload={"code": "600000", "name": "浦发银行"},
        )
        assert before.woken_agents == [agent_id]
        claimed_before = await ClaimWakes(store).execute(
            now=_at(DAY1, 22, 59), agent_id=agent_id, commit=False
        )
        wake_before, run_before = claimed_before[0]
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_before.id}", outcome="noop", expected_run_id=run_before.id,
            now=_at(DAY1, 22, 59) + timedelta(seconds=30),
        )

        # 23:00 进入静默 / 跨日 00:00 / 07:59 窗口内最后一分钟：只落 skip、不建唤醒
        quiet = []
        for when, key in (
            (_at(DAY1, 23, 0), "q-2300"),
            (_at(DAY2, 0, 0), "q-0000"),
            (_at(DAY2, 7, 59), "q-0759"),
        ):
            receipt = await _publish(
                publisher, agent_id, when, event_type="market.limit_up", key=key,
                payload={"code": "600000", "name": "浦发银行"},
            )
            assert receipt.woken_agents == []
            quiet.append(receipt)
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []
        skips = await _pending_skips(session, agent_id)
        assert {eid for eid, reason, _ in skips if reason == "quiet_hours"} == {
            receipt.event.id for receipt in quiet
        }
        assert all(delivered is None for _, _, delivered in skips)

        # P0 安全链路不受静默限制，但静默中即使已有运行中的 run 也不补看
        p0 = await _publish(
            publisher, agent_id, _at(DAY2, 7, 59), event_type="risk.stop_loss", key="p0-0759",
            payload={"code": "600000", "return_pct": -0.08, "price": 9.2},
        )
        assert p0.woken_agents == [agent_id]
        claimed_p0 = await ClaimWakes(store).execute(
            now=_at(DAY2, 7, 59), agent_id=agent_id, commit=False
        )
        wake_p0, run_p0 = claimed_p0[0]
        claim_backlog = ClaimQuietBacklog(store, max_items=10)
        assert await claim_backlog.execute(agent_id, run_id=run_p0.id, now=_at(DAY2, 7, 59)) is None
        assert await claim_backlog.execute(
            agent_id, run_id=run_p0.id, now=_at(DAY2, 7, 59) + timedelta(seconds=59)
        ) is None  # 07:59:59 仍在静默窗口内
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_p0.id}", outcome="acted", expected_run_id=run_p0.id,
            now=_at(DAY2, 7, 59) + timedelta(seconds=59),
        )

        # 07:59 → 08:00：窗口结束不会凭空伪造定时唤醒
        assert await store.list_wakes(agent_id=agent_id, status="queued") == []
        # 只有下一次适用普通唤醒（真实普通事件）才把 3 条静默事件一起补看
        morning = await _publish(
            publisher, agent_id, _at(DAY2, 8, 0), event_type="market.limit_up", key="b-0800",
            payload={"code": "600001", "name": "浦发银行"},
        )
        assert morning.woken_agents == [agent_id]
        claimed_morning = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 0), agent_id=agent_id, commit=False
        )
        wake_morning, run_morning = claimed_morning[0]
        backlog = await claim_backlog.execute(agent_id, run_id=run_morning.id, now=_at(DAY2, 8, 0))
        assert backlog is not None and backlog.total == 3
        assert {item.event_id for item in backlog.items} == {r.event.id for r in quiet}
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_morning.id}", outcome="noop", expected_run_id=run_morning.id,
            now=_at(DAY2, 8, 1),
        )
        by_id = {eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)}
        assert all(by_id[r.event.id] is not None for r in quiet)
        # 非静默事件不混进补看
        assert before.event.id not in by_id
        assert p0.event.id not in by_id
        assert morning.event.id not in by_id


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_survives_claim_crash_and_timeout() -> None:
    """认领后进程崩溃（run 超时回收）：未读不被吃掉，下一轮重新补看。

    回收与重投全程用用例自己的固定时间线（DAY2 08:05 起），不混入真实 wall clock：
    `run_record.started_at` 的库默认值是真实时钟，这里显式对齐到同一固定时刻，
    否则在真实北京时间 23:00–08:00 跑用例时 `retry_now` 会落进静默窗口，
    `ClaimQuietBacklog` 按设计返回 None，导致假红。
    """
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        up = await _publish(
            publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up",
            payload={"code": "600000", "name": "浦发银行"},
        )
        await _publish(publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning")
        claimed_at = _at(DAY2, 8, 5)
        claimed = await ClaimWakes(store).execute(now=claimed_at, agent_id=agent_id, commit=False)
        _wake, run = claimed[0]
        # 库默认写真实时钟；对齐到固定时间线后，reaper 的判定才与显式 now 同一条线。
        await session.execute(
            update(RunRecord).where(RunRecord.id == run.id).values(started_at=claimed_at)
        )
        claim_backlog = ClaimQuietBacklog(store, max_items=10)
        first = await claim_backlog.execute(agent_id, run_id=run.id, now=claimed_at)

        assert first is not None and first.total == 1
        # 认领后没有收尾：模拟心跳超时被系统回收（固定时间线推 30s，timeout_seconds=1 必收）
        reap_now = claimed_at + timedelta(seconds=30)
        reaped = await ReapTimeouts(store, timeout_seconds=1).execute(now=reap_now)
        assert any(item.run.id == run.id for item in reaped)
        # 旧 run 的补看账被清掉、skip 仍未标已读
        old_payload = await session.scalar(
            select(RunRecord.quiet_backlog).where(RunRecord.id == run.id)
        )
        assert old_payload is None
        assert all(delivered is None for _, _, delivered in await _pending_skips(session, agent_id))
        # 重投后的下一轮还能再看到同一条（固定时刻在静默窗口外）
        retry_now = reap_now + timedelta(seconds=30)
        retried = await ClaimWakes(store).execute(now=retry_now, agent_id=agent_id, commit=False)
        wake_retry, run_retry = retried[0]
        # 旧 run 的迟到回执不关掉正在跑的新一轮、也不结算未读
        late = await CompleteWake(store).execute(
            session_id=f"wake:{wake_retry.id}", outcome="noop", expected_run_id=run.id,
            now=retry_now + timedelta(seconds=1),
        )
        assert late == expired_receipt_fact()
        assert all(delivered is None for _, _, delivered in await _pending_skips(session, agent_id))
        second = await claim_backlog.execute(agent_id, run_id=run_retry.id, now=retry_now)
        assert second is not None and [item.event_id for item in second.items] == [up.event.id]
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_retry.id}", outcome="noop", expected_run_id=run_retry.id,
            now=retry_now + timedelta(seconds=2),
        )
        by_id = {eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)}
        assert by_id[up.event.id] is not None


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_multi_window_budget_and_scan_continuation(monkeypatch) -> None:
    """错过多个静默窗口 / 展示条数上限 / 扫描上限续批：不编窗口、不吞未读。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        events = []
        # 两个不同的夜晚各攒 2 条（中间没醒来）
        for day_index, day in enumerate((DAY1, DAY2)):
            for index in range(2):
                receipt = await _publish(
                    publisher, agent_id, _at(day, 23, 30 + day_index + index),
                    event_type="market.limit_up", key=f"up-{day_index}-{index}",
                    payload={"code": f"60000{day_index}{index}", "name": f"票{day_index}{index}"},
                )
                events.append(receipt.event)
        # 只展示前 2 条：只有这 2 条记到运行账上，另 2 条仍保持未读
        await _publish(publisher, agent_id, _at(DAY2 + timedelta(days=1), 8, 5),
                       event_type="schedule.pre_plan", key="morning")
        claimed = await ClaimWakes(store).execute(
            now=_at(DAY2 + timedelta(days=1), 8, 5), agent_id=agent_id, commit=False
        )
        wake, run = claimed[0]
        claim_backlog = ClaimQuietBacklog(store, max_items=2)
        backlog = await claim_backlog.execute(
            agent_id, run_id=run.id, now=_at(DAY2 + timedelta(days=1), 8, 5)
        )
        assert backlog is not None
        assert backlog.total == 4 and backlog.shown == 2 and backlog.omitted == 2
        assert backlog.range_start == _at(DAY1, 23, 30)
        assert backlog.range_end == _at(DAY2, 23, 32)
        assert len(backlog.pending_event_ids) == 2
        payload = backlog.to_payload()
        assert {item["event_id"] for item in payload["items"]} == {events[0].id, events[1].id}
        assert payload["omitted"] == 2 and payload["remaining"] == 2
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome="noop", expected_run_id=run.id,
            now=_at(DAY2 + timedelta(days=1), 8, 6),
        )
        delivered = {
            eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)
        }
        # 没展示的 2 条不能被这一轮成功收尾顺手标已读。
        assert delivered[events[0].id] is not None
        assert delivered[events[1].id] is not None
        assert delivered[events[2].id] is None
        assert delivered[events[3].id] is None
        # 下一次正常唤醒继续补看剩余 2 条，不重放已确认的那 2 条。
        await _publish(
            publisher, agent_id, _at(DAY2 + timedelta(days=1), 8, 10),
            event_type="schedule.pre_plan", key="morning-again",
        )
        claimed_again = await ClaimWakes(store).execute(
            now=_at(DAY2 + timedelta(days=1), 8, 10), agent_id=agent_id, commit=False
        )
        wake_again, run_again = claimed_again[0]
        second = await ClaimQuietBacklog(store, max_items=2).execute(
            agent_id, run_id=run_again.id, now=_at(DAY2 + timedelta(days=1), 8, 10)
        )
        assert second is not None
        assert second.total == 2 and second.shown == 2
        assert {item.event_id for item in second.items} == {events[2].id, events[3].id}
        await CompleteWake(store).execute(
            session_id=f"wake:{wake_again.id}", outcome="noop", expected_run_id=run_again.id,
            now=_at(DAY2 + timedelta(days=1), 8, 11),
        )
        delivered = {
            eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)
        }
        assert all(delivered[event.id] is not None for event in events)

    # 扫描上限：本次只记前 2 条，剩余 2 条下一轮继续补看
    agent_b = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_b)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        ids = []
        for index in range(4):
            r = await _publish(
                publisher, agent_b, _at(DAY1, 23, 30 + index),
                event_type="market.limit_up", key=f"scan-{index}",
                payload={"code": f"60000{index}", "name": f"票{index}"},
            )
            ids.append(r.event.id)
        await _publish(publisher, agent_b, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning")
        claimed = await ClaimWakes(store).execute(now=_at(DAY2, 8, 5), agent_id=agent_b, commit=False)
        wake, run = claimed[0]
        monkeypatch.setattr(
            "app.shared.events.application.quiet_backlog.MAX_QUIET_BACKLOG_SCAN", 2
        )
        first = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_b, run_id=run.id, now=_at(DAY2, 8, 5)
        )
        assert first is not None and first.total == 4 and first.remaining == 2
        assert len(first.pending_event_ids) == 2
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome="noop", expected_run_id=run.id, now=_at(DAY2, 8, 6)
        )
        by_id = {eid: delivered for eid, _, delivered in await _pending_skips(session, agent_b)}
        assert sum(1 for event_id in ids if by_id[event_id] is not None) == 2
        # 下一轮再次补看剩余 2 条
        await _publish(publisher, agent_b, _at(DAY2, 8, 10), event_type="schedule.pre_plan", key="morning2")
        claimed2 = await ClaimWakes(store).execute(now=_at(DAY2, 8, 10), agent_id=agent_b, commit=False)
        wake2, run2 = claimed2[0]
        second = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_b, run_id=run2.id, now=_at(DAY2, 8, 10)
        )
        assert second is not None and second.total == 2 and second.remaining == 0
        assert len(set(second.pending_event_ids) & set(first.pending_event_ids)) == 0
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome="noop", expected_run_id=run2.id, now=_at(DAY2, 8, 11)
        )
        by_id = {eid: delivered for eid, _, delivered in await _pending_skips(session, agent_b)}
        assert all(by_id[event_id] is not None for event_id in ids)


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_excludes_unmatched_room_and_already_queued() -> None:
    """未匹配 / 定向排除 / 群聊 / 已重新入队的事件不得借补看漏出来。"""
    agent_id, other_agent = uuid4(), uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        # 只订阅 market.* + room.*（不订 risk.* / market.minute）
        await _subscribe(store, agent_id, on=["market.*", "room.*"])
        # 另一个 agent 的订阅不能影响 A 的补看
        await _subscribe(store, other_agent, on=["market.*"])
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        up = await _publish(
            publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up",
            payload={"code": "600000", "name": "浦发银行"},
        )
        # 未订阅 risk.*：不落 skip，不应补出
        unmatched = await _publish(
            publisher, agent_id, _at(DAY1, 23, 31), event_type="risk.take_profit", key="q-tp",
            payload={"code": "600000", "return_pct": 0.1},
        )
        # 定向给别的 agent：不投给 A
        targeted_elsewhere = await _publish(
            publisher, other_agent, _at(DAY1, 23, 32), event_type="market.limit_up", key="other",
            payload={"code": "000001", "name": "平安银行"},
        )
        # 群聊 digest（P2、payload room_id、origin human:room）在静默期只落 skip，不进补看
        room = await _publish(
            publisher, agent_id, _at(DAY1, 23, 33), event_type="room.digest", key="room-msg",
            payload={"room_id": 7, "room_name": "测试群", "summary": "群里聊了几句"},
        )
        assert room.skipped_reasons.get(agent_id) == "quiet_hours"
        assert unmatched.skipped_reasons.get(agent_id) is None
        assert targeted_elsewhere.skipped_reasons.get(agent_id) is None
        # 已重新入队（如管理员重放）的事件不算静默未读：为 up 造一条队列行
        await session.execute(
            text("INSERT INTO wake_queue(agent_id, event_id, priority, status, attempts) "
                 "VALUES (:a, :e, 1, 'queued', 0)"),
            {"a": str(agent_id), "e": up.event.id},
        )
        await _publish(publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning")
        claimed = await ClaimWakes(store).execute(now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False)
        _wake, run = claimed[0]
        backlog = await ClaimQuietBacklog(store, max_items=10).execute(
            agent_id, run_id=run.id, now=_at(DAY2, 8, 5)
        )
        # up 已重新入队、room 是群聊、risk 未匹配：没有一条该进补看
        assert backlog is None


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_disabled_and_empty_have_no_prompt_key() -> None:
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        await _publish(publisher, agent_id, _at(DAY1, 23, 30), event_type="market.limit_up", key="q-up")
        await _publish(publisher, agent_id, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="morning")
        claimed = await ClaimWakes(store).execute(now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False)
        _wake, run = claimed[0]
        # max_items=0：关闭补看（不附、不标已读）
        assert await ClaimQuietBacklog(store, max_items=0).execute(
            agent_id, run_id=run.id, now=_at(DAY2, 8, 5)
        ) is None
        pending = await _pending_skips(session, agent_id)
        assert all(delivered is None for _, _, delivered in pending)
        # 没有待补行时返回 None（不产生回执键）
        agent_empty = uuid4()
        await _subscribe(store, agent_empty)
        await _publish(publisher, agent_empty, _at(DAY2, 8, 5), event_type="schedule.pre_plan", key="m")
        claimed_e = await ClaimWakes(store).execute(now=_at(DAY2, 8, 5), agent_id=agent_empty, commit=False)
        _wake_e, run_e = claimed_e[0]
        assert await ClaimQuietBacklog(store, max_items=10).execute(
            agent_empty, run_id=run_e.id, now=_at(DAY2, 8, 5)
        ) is None


@pytest.mark.asyncio(loop_scope="session")
async def test_claim_route_attaches_quiet_backlog_and_wake_done_settles(api_client, monkeypatch) -> None:
    """真实 REST 链路：认领回执顶层带 quiet_backlog（不进 event_payload），wake_done 收尾才标已读。"""
    tag = f"quiet-backlog-route-{uuid4().hex}"
    owner = SimpleNamespace(user=SimpleNamespace(id=user_uuid(510)), username=tag)
    async with get_engine().connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False)

        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(routes, "session_scope", scope)
        monkeypatch.setitem(app.dependency_overrides, require_agent, lambda: SimpleNamespace(
            agent=SimpleNamespace(id=agent_id_holder["id"], status=AgentStatus.ACTIVE)
        ))
        try:
            principal = await session.scalar(text(
                "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
            ), {"tag": tag})
            agent = await session.scalar(text(
                "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
                "VALUES (:pid, :tag, '', :tag, :owner, 'active') RETURNING id"
            ), {"pid": principal, "tag": tag, "owner": owner.user.id})
            agent_id_holder["id"] = agent
            store = SqlEventStore(session)
            await _subscribe(store, agent, budget={"quiet_hours": [23, 8]})
            clock = _at(DAY1, 23, 30)
            monkeypatch.setattr(wake_application, "now_utc", lambda: clock)
            monkeypatch.setattr(routes, "now_utc", lambda: clock)
            publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
            up = await _publish(
                publisher, agent, clock, event_type="market.limit_up", key="route-up",
                payload={"code": "600000", "name": "浦发银行"},
            )
            clock = _at(DAY2, 8, 5)
            await _publish(
                publisher, agent, clock, event_type="schedule.pre_plan", key="route-morning",
                payload={"plan": "早盘先看"},
            )
            response = await api_client.post(
                "/api/v1/wakes/claim",
                headers={"x-arena-event-receipts": "1"},
                params={"agent_id": str(agent), "limit": 1},
            )
            assert response.status_code == 200, response.text
            item = response.json()["data"]["items"][0]
            assert "quiet_backlog" in item
            assert "quiet_backlog" not in item["event_payload"]
            backlog = item["quiet_backlog"]
            assert backlog["total"] == 1
            assert [entry["event_id"] for entry in backlog["items"]] == [up.event.id]
            assert backlog["items"][0]["title"]
            # 认领后（未收尾）仍是未读
            pending = await _pending_skips(session, agent)
            assert all(delivered is None for _, _, delivered in pending)
            done = await api_client.post(
                "/api/v1/agent/wake/done",
                json={"session_id": item["session_id"], "outcome": "noop"},
            )
            assert done.status_code == 200, done.text
            pending = await _pending_skips(session, agent)
            assert all(delivered is not None for _, _, delivered in pending)
            # 下一轮普通唤醒不再重复带已补看的条目
            clock = _at(DAY2, 8, 10)
            await _publish(
                publisher, agent, clock, event_type="schedule.pre_plan", key="route-morning-2",
                payload={"plan": "第二次看"},
            )
            response2 = await api_client.post(
                "/api/v1/wakes/claim",
                headers={"x-arena-event-receipts": "1"},
                params={"agent_id": str(agent), "limit": 1},
            )
            item2 = response2.json()["data"]["items"][0]
            assert "quiet_backlog" not in item2
        finally:
            app.dependency_overrides.pop(require_agent, None)
            await session.close()
            await transaction.rollback()


agent_id_holder: dict[str, UUID] = {}


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_backlog_default_display_limit_keeps_tail_unread() -> None:
    """默认展示 10 条时，第 11–15 条不随成功收尾被吞，下一轮继续补看。"""
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session, event_receipts=True)
        await _subscribe(store, agent_id)
        publisher = PublishEvent(store, wake_cooldowns={"market.news_flash": 900})
        ids = []
        for index in range(15):
            receipt = await _publish(
                publisher, agent_id, _at(DAY1, 23, 30) + timedelta(minutes=index),
                event_type="market.limit_up", key=f"limit-{index}",
                payload={"code": f"600{index:03d}", "name": f"票{index}"},
            )
            ids.append(receipt.event.id)
        await _publish(
            publisher, agent_id, _at(DAY2, 8, 5),
            event_type="schedule.pre_plan", key="default-limit-morning",
        )
        claimed = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 5), agent_id=agent_id, commit=False
        )
        wake, run = claimed[0]
        first = await ClaimQuietBacklog(store).execute(
            agent_id, run_id=run.id, now=_at(DAY2, 8, 5)
        )
        assert first is not None
        assert first.total == 15 and first.shown == 10
        assert first.omitted == 5 and first.remaining == 5
        assert first.pending_event_ids == tuple(ids[:10])
        await CompleteWake(store).execute(
            session_id=f"wake:{wake.id}", outcome="noop", expected_run_id=run.id,
            now=_at(DAY2, 8, 6),
        )
        delivered = {
            eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)
        }
        assert all(delivered[event_id] is not None for event_id in ids[:10])
        assert all(delivered[event_id] is None for event_id in ids[10:])

        await _publish(
            publisher, agent_id, _at(DAY2, 8, 10),
            event_type="schedule.pre_plan", key="default-limit-morning-2",
        )
        claimed2 = await ClaimWakes(store).execute(
            now=_at(DAY2, 8, 10), agent_id=agent_id, commit=False
        )
        wake2, run2 = claimed2[0]
        second = await ClaimQuietBacklog(store).execute(
            agent_id, run_id=run2.id, now=_at(DAY2, 8, 10)
        )
        assert second is not None
        assert second.total == 5 and second.shown == 5
        assert second.pending_event_ids == tuple(ids[10:])
        await CompleteWake(store).execute(
            session_id=f"wake:{wake2.id}", outcome="noop", expected_run_id=run2.id,
            now=_at(DAY2, 8, 11),
        )
        delivered = {
            eid: delivered for eid, _, delivered in await _pending_skips(session, agent_id)
        }
        assert all(delivered[event_id] is not None for event_id in ids)
