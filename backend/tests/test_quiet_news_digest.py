"""静默期资讯摘要（owner 2026-11-30）：静默窗口结束后第一次唤醒，把「静默期内没成批投递
的资讯」补进这次的唤醒上下文。

两条腿各自钉住：
1. **拼装**（纯函数，无库）：摘要段渲染出时间范围 / 总条数 / 前 N 条 / 「历史、非实时」标注；
   没有待补资讯时上下文与改造前逐字节一致（不多一个空段、不加 token）。
2. **认领**（一次性 PG16）：`subscription_skip(reason='quiet_hours')` 的行被收进摘要，
   第二次唤醒不再出现（同一窗口每 agent 只附一次），静默期内不认领（窗口没结束不给半份）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.listener.prompt import (
    QUIET_NEWS_DIGEST_TITLE,
    build_prompt_sections,
    build_resume_sections,
    render,
    wake_context,
)
from app.shared.events.application.quiet_news_digest import ClaimQuietNewsDigest
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.events.domain.quiet_news import QuietNewsDigest, QuietNewsItem
from app.shared.events.infrastructure.models import Event, SubscriptionSkip
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ

DAY = datetime(2026, 11, 30, tzinfo=CN_TZ)


def _at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day.replace(hour=hour, minute=minute)


def _digest_payload(total: int = 113, shown: int = 10) -> dict:
    """构造一份服务端协议形态的摘要（条数照 owner 给的 113 条现场）。"""
    start = _at(DAY, 2, 0)
    return QuietNewsDigest(
        range_start=start,
        range_end=start + timedelta(minutes=5 * (total - 1)),
        total=total,
        items=tuple(
            QuietNewsItem(
                event_id=1000 + index,
                news_id=9000 + index,
                as_of=start + timedelta(minutes=5 * index),
                title=f"第 {index} 条静默资讯",
                source="cls",
                severity=index % 3,
            )
            for index in range(shown)
        ),
    ).to_payload()


_MISSING = object()
#: 拼装用例共用的 agent id（随机会让「逐字节一致」的对比假红）
_CTX_AGENT = uuid4()


def _ctx(*, digest: dict | None = _MISSING):
    item: dict = {
        "agent_id": str(_CTX_AGENT),
        "session_id": "wake:1",
        "origin": "rule",
        "event_type": "market.news_flash",
        "event_payload": {"count": 0, "events": []},
    }
    if digest is not _MISSING:
        item["quiet_news_digest"] = digest
    return wake_context(item, {"name": "测试 agent"}, {}, now_text="2026-11-30 09:30:00")


def test_no_digest_keeps_prompt_byte_identical() -> None:
    """没有待补资讯：上下文与不带这个字段时**逐字节一致**（不加空段、不多 token）。"""
    absent = render(build_prompt_sections(_ctx()))
    explicit_none = render(build_prompt_sections(_ctx(digest=None)))
    assert absent == explicit_none
    assert QUIET_NEWS_DIGEST_TITLE not in absent


def test_digest_renders_range_count_and_top_items() -> None:
    ctx = _ctx(digest=_digest_payload())
    text = render(build_prompt_sections(ctx))

    assert QUIET_NEWS_DIGEST_TITLE in text
    # 时间范围（窗口起止）
    assert "11-30 02:00 – 11-30 11:20" in text
    # 总条数 + 前 N 条 + 其余只计数
    assert "**113** 条资讯没有实时投递" in text
    assert "前 10 条" in text
    assert "其余 103 条只计数" in text
    # 逐条：时间 + 标题 + 来源编号
    assert "[11-30 02:00] 第 0 条静默资讯（财联社快讯 #9000）" in text
    assert "第 9 条静默资讯" in text
    assert "第 10 条静默资讯" not in text
    # 明确标注「历史、非实时」，防止拿旧消息做交易决策
    assert "静默期间已经发生的资讯（历史），不是刚发生的新闻" in text


def test_digest_also_lands_on_resume_path() -> None:
    """续用轮（resume）同样要补——上一轮会话里没有这段历史。"""
    text = render(build_resume_sections(_ctx(digest=_digest_payload())))
    assert QUIET_NEWS_DIGEST_TITLE in text
    assert "**113** 条资讯没有实时投递" in text


def test_digest_with_zero_items_still_reports_count() -> None:
    """`quiet_news_digest_max_items=0`：只给计数，不列条目（也不报「前 0 条」）。"""
    payload = _digest_payload(total=7, shown=0)
    text = render(build_prompt_sections(_ctx(digest=payload)))
    assert "**7** 条资讯没有实时投递（只给计数，不列条目）" in text


@asynccontextmanager
async def _session():
    """一次性 PG16：外层事务 + savepoint 模式，退出统一回滚。"""
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001 - 本机无库时跳过，而不是把用例判红
        pytest.skip(f"静默期资讯摘要用例需要真库：{exc}")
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


async def _subscribe(store: SqlEventStore, agent_id: UUID, *, budget: dict) -> None:
    await store.upsert_policy(
        WakePolicyRecord(
            agent_id=agent_id,
            subscribe_on=["market.*"],
            subscribe_where={},
            priority=1,
            budget=budget,
        )
    )


async def _seed_skipped_news(
    session: AsyncSession,
    agent_id: UUID,
    count: int,
    *,
    start: datetime,
    event_type: str = "market.news_flash",
    tag: str = "n",
) -> list[int]:
    """造「静默期只落库、没进任何资讯批」的现场：event 行 + `quiet_hours` 跳过行。"""
    rows = [
        {
            "type": event_type,
            "severity": index % 3,
            "subject_type": "news",
            "subject_id": f"{agent_id}-{tag}{index}",
            "payload": {
                "title": f"静默资讯 {index}",
                "news_id": 9000 + index,
                "source": "cls",
            },
            "dedupe_key": f"{agent_id}-{tag}{index}",
            "origin": "rule",
            "trace_id": f"trace-{agent_id}-{tag}{index}",
            "as_of": start + timedelta(minutes=index),
        }
        for index in range(count)
    ]
    event_ids = list(
        (await session.execute(insert(Event).values(rows).returning(Event.id))).scalars().all()
    )
    await session.execute(
        insert(SubscriptionSkip).values(
            [
                {"agent_id": agent_id, "event_id": event_id, "reason": "quiet_hours"}
                for event_id in event_ids
            ]
        )
    )
    return event_ids


async def _pending_count(session: AsyncSession, agent_id: UUID) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(SubscriptionSkip)
                .where(
                    SubscriptionSkip.agent_id == agent_id,
                    SubscriptionSkip.digest_delivered_at.is_(None),
                )
            )
        ).scalar_one()
    )


@pytest.mark.asyncio(loop_scope="session")
async def test_quiet_digest_claimed_once_after_window() -> None:
    agent_id = uuid4()
    async with _session() as session:
        store = SqlEventStore(session)
        await _subscribe(store, agent_id, budget={"quiet_hours": [23, 8]})
        event_ids = await _seed_skipped_news(
            session, agent_id, 113, start=_at(DAY, 2, 0)
        )
        # 非资讯类型的静默跳过行不进摘要（agent 用 event_list 就能看到它们）
        await _seed_skipped_news(
            session,
            agent_id,
            2,
            start=_at(DAY, 2, 30),
            event_type="risk.alert",
            tag="r",
        )
        claim = ClaimQuietNewsDigest(store, max_items=10)

        # 静默期内（23:30）不认领：窗口还没结束，给了也只是半份摘要
        assert await claim.execute(agent_id, now=_at(DAY, 23, 30)) is None
        assert await _pending_count(session, agent_id) == 115

        # 窗口结束后第一次唤醒：摘要带全量计数 + 重要度前 10 条
        digest = await claim.execute(agent_id, now=_at(DAY, 10))
        assert digest is not None
        assert digest.total == 113
        assert digest.shown == 10
        assert digest.omitted == 103
        assert digest.range_start == _at(DAY, 2, 0)
        assert digest.range_end == _at(DAY, 2, 0) + timedelta(minutes=112)
        # severity 升序、同档按时间正序（0、3、6… 都是 P0）
        assert [item.event_id for item in digest.items[:3]] == [
            event_ids[0],
            event_ids[3],
            event_ids[6],
        ]
        assert digest.items[0].title == "静默资讯 0"
        assert digest.items[0].news_id == 9000

        # 「只附一次」：第二次唤醒查不到待补行
        assert await claim.execute(agent_id, now=_at(DAY, 11)) is None
