"""平台能力升级记录与 Agent 升级告知（item 632）。

守的口径：
- 首次观测只建基线（from_version=NULL），不是升级、不发事件、不告知；
- 同版本心跳幂等；A→B（含回滚）写一条、发一条 `agent.capability_upgraded`；
  去重按版本变化序列（`seq`）而不是 `(from, to)`：A→B→A→B 第二次 A→B 是新变化，
  照样记一条/发事件/告知；乱序心跳（observed_at 早于最新记录）不推进、不回退
  latest（宁可不记也不造假）；
- 事件 `wake_agents=False`：落库+旁路钩子，不读订阅、不入 wake_queue、不耗预算；
  `payload.agent_id` 定向收敛只给受影响 agent；
- 告知只在受影响 agent 下一次正常唤醒的 prompt 动态段出现一次，成功送达
  （record_delivery outcome=completed）才标 delivered_at；失败/取消/超时释放重投；
  跨 agent 隔离；
- 详情只读 API 校验归属/管理员权限。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.listener.prompt import (
    CAPABILITY_UPGRADE_TITLE,
    build_prompt_sections,
    build_resume_sections,
    render,
    wake_context,
)
from app.identity.api import admin_deps, user_routes
from app.identity.api.deps import require_agent, require_user
from app.identity.application.capability_upgrade import (
    ClaimCapabilityNotices,
    ListCapabilityUpgrades,
    RecordCapabilityUpgrades,
    ReleaseCapabilityNotices,
    SettleCapabilityNotices,
    capability_upgrade_dedupe_key,
)
from app.identity.application.users import UserContext
from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser
from app.identity.domain.capability_upgrade import (
    COMPONENT_LISTENER,
    COMPONENT_SKILL,
    CapabilityUpgradeRecord,
    clean_version,
    describe_upgrade,
    notice_payload,
    upgrade_payload,
)
from app.identity.domain.models import AgentStatus
from app.identity.domain.models import UserAccount as DomainUser
from app.identity.infrastructure.capability_upgrade_repository import (
    SqlCapabilityUpgradeRepository,
)
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.catalog import CAPABILITY_UPGRADED_TYPE, EVENT_LABELS, EVENT_SEVERITY
from app.shared.events.infrastructure.models import RunRecord, WakeQueue
from app.shared.events.infrastructure.sql_store import SqlEventStore
from app.shared.infra.db import get_engine
from app.shared.kernel.time import CN_TZ
from tests.identity_fixtures import principal_uuid, user_uuid

DAY = datetime(2026, 12, 24, 10, 0, tzinfo=CN_TZ)
OWNER_ID = user_uuid(999632)
OTHER_ID = user_uuid(999633)
LOOP_SCOPE = "session"


@asynccontextmanager
async def _session():
    try:
        conn = await get_engine().connect()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"能力升级用例需要真库：{exc}")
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


def _recorder(session: AsyncSession) -> RecordCapabilityUpgrades:
    return RecordCapabilityUpgrades(
        SqlCapabilityUpgradeRepository(session), PublishEvent(SqlEventStore(session))
    )


async def _rows(session: AsyncSession, agent_id: UUID) -> list[CapabilityUpgradeRecord]:
    return await SqlCapabilityUpgradeRepository(session).list_changes(agent_id=agent_id)


async def _row_count(session: AsyncSession, agent_id: UUID) -> int:
    from app.identity.infrastructure.models import AgentCapabilityUpgrade

    return int(
        await session.scalar(
            select(func.count())
            .select_from(AgentCapabilityUpgrade)
            .where(AgentCapabilityUpgrade.agent_id == agent_id)
        )
        or 0
    )


async def _events(session: AsyncSession, agent_id: UUID) -> list:
    return await SqlEventStore(session).list_events(
        types=[CAPABILITY_UPGRADED_TYPE], limit=50
    )


# --------------------------------------------------------------------- 纯函数


def test_clean_version_rejects_junk_and_description_never_promises() -> None:
    assert clean_version(" 2.2.31 ") == "2.2.31"
    assert clean_version("2.2.31.abc12345") == "2.2.31.abc12345"
    for junk in (None, "", "   ", "/etc/passwd", "a" * 65, "bad version", 123, ["x"]):
        assert clean_version(junk) == ""

    text_ = describe_upgrade(COMPONENT_LISTENER, "2.2.30", "2.2.31")
    assert "2.2.30" in text_ and "2.2.31" in text_
    assert "docs/changelog.md" in text_
    # 只陈述版本变化与文档已同步，不编造能力承诺
    for fabricated in ("新增", "支持", "上线", "提升"):
        assert fabricated not in text_
    assert "docs/changelog.md" in text_


def test_prompt_injects_capability_upgrades_once_only_when_present() -> None:
    agent_id = uuid4()
    base_item = {
        "agent_id": str(agent_id),
        "session_id": "wake:1",
        "origin": "rule",
        "event_type": "market.limit_up",
        "event_payload": {},
    }
    notice = {
        "id": 7,
        "component": COMPONENT_LISTENER,
        "component_label": "listener 执行端",
        "from_version": "2.2.30",
        "to_version": "2.2.31",
        "observed_at": "2026-12-24T02:00:00+00:00",
        "summary": describe_upgrade(COMPONENT_LISTENER, "2.2.30", "2.2.31"),
    }
    absent = wake_context(base_item, {"name": "测试 agent"}, {}, now_text="2026-12-24 10:00:00")
    with_notice = wake_context(
        {**base_item, "capability_upgrades": [notice]},
        {"name": "测试 agent"},
        {},
        now_text="2026-12-24 10:00:00",
    )
    for builder in (build_prompt_sections, build_resume_sections):
        plain = render(builder(absent))
        injected = render(builder(with_notice))
        assert CAPABILITY_UPGRADE_TITLE not in plain
        assert injected.count(CAPABILITY_UPGRADE_TITLE) == 1
        assert "2.2.30 → 2.2.31" in injected
        assert "listener 执行端" in injected
        assert "docs/changelog.md" in injected
    # 空列表与缺键同字节（prompt 不因无告知多一个字符）
    empty = wake_context(
        {**base_item, "capability_upgrades": []},
        {"name": "测试 agent"},
        {},
        now_text="2026-12-24 10:00:00",
    )
    assert render(build_prompt_sections(empty)) == render(build_prompt_sections(absent))
    assert render(build_resume_sections(empty)) == render(build_resume_sections(absent))


def test_payloads_and_dedupe_key_are_stable() -> None:
    record = CapabilityUpgradeRecord(
        id=11,
        agent_id=uuid4(),
        component=COMPONENT_SKILL,
        from_version="2.2.30.aaaa1111",
        to_version="2.2.30.bbbb2222",
        observed_at=DAY,
        source="heartbeat",
    )
    up = upgrade_payload(record)
    assert up["component"] == COMPONENT_SKILL
    assert up["component_label"] == "skill 技能包"
    assert up["from_version"] == "2.2.30.aaaa1111"
    assert up["to_version"] == "2.2.30.bbbb2222"
    assert up["delivered_at"] is None
    assert "docs/changelog.md" in up["description"]

    notice = notice_payload(record)
    assert notice["id"] == 11
    assert notice["from_version"] == "2.2.30.aaaa1111"
    assert "summary" in notice
    assert (
        capability_upgrade_dedupe_key(record.agent_id, COMPONENT_SKILL, 1, "a", "b")
        == f"{CAPABILITY_UPGRADED_TYPE}:{record.agent_id}:skill:1:a->b"
    )
    # 同一转换再次发生（seq 不同）必须是新的事件去重键，不能被首次 A→B 吞掉
    assert capability_upgrade_dedupe_key(
        record.agent_id, COMPONENT_SKILL, 1, "a", "b"
    ) != capability_upgrade_dedupe_key(
        record.agent_id, COMPONENT_SKILL, 2, "a", "b"
    )


def test_capability_upgrade_event_registered_in_catalog() -> None:
    assert EVENT_SEVERITY[CAPABILITY_UPGRADED_TYPE] == 2
    assert EVENT_LABELS[CAPABILITY_UPGRADED_TYPE].name == "平台能力升级"


# --------------------------------------------------------------- 记录与事件


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_baseline_repeat_upgrade_rollback_and_stale_heartbeat() -> None:
    agent_id = uuid4()
    other_agent = uuid4()
    async with _session() as session:
        recorder = _recorder(session)

        # 首次观测：两个组件都只建基线，不产生升级记录/事件
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.30",
            skill_version="2.2.30.aaaa1111",
            observed_at=DAY,
        )
        assert await _row_count(session, agent_id) == 2
        assert await _rows(session, agent_id) == []
        assert await _events(session, agent_id) == []

        # 重复同版本心跳：幂等，不新增
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.30",
            skill_version="2.2.30.aaaa1111",
            observed_at=DAY + timedelta(seconds=30),
        )
        assert await _row_count(session, agent_id) == 2
        assert await _events(session, agent_id) == []

        # 真实升级 A→B：listener 2.2.30→2.2.31，skill 包摘要变化
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=1),
        )
        changes = await _rows(session, agent_id)
        assert {(c.component, c.from_version, c.to_version) for c in changes} == {
            (COMPONENT_LISTENER, "2.2.30", "2.2.31"),
            (COMPONENT_SKILL, "2.2.30.aaaa1111", "2.2.31.bbbb2222"),
        }
        events = await _events(session, agent_id)
        assert len(events) == 2
        assert {e.payload["component"] for e in events} == {"listener", "skill"}
        listener_event = next(e for e in events if e.payload["component"] == "listener")
        assert listener_event.payload["agent_id"] == str(agent_id)
        assert listener_event.payload["from_version"] == "2.2.30"
        assert listener_event.payload["to_version"] == "2.2.31"
        assert "docs/changelog.md" in listener_event.payload["summary"]
        assert listener_event.origin == "system"

        # 再重复同一新版：不重复记录/事件
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=2),
        )
        assert await _row_count(session, agent_id) == 4
        assert len(await _events(session, agent_id)) == 2

        # 回滚 listener 2.2.31→2.2.30：真实变化，序列 +1 写一条
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.30",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=3),
        )
        after_rollback = await _rows(session, agent_id)
        # list_changes 按 observed_at desc, id desc：最新一条是回滚（seq=2）
        latest = after_rollback[0]
        assert latest.component == COMPONENT_LISTENER
        assert latest.from_version == "2.2.31" and latest.to_version == "2.2.30"
        assert latest.seq == 2
        assert [c.seq for c in after_rollback if c.component == COMPONENT_LISTENER] == [2, 1]
        assert len(await _events(session, agent_id)) == 3

        # 乱序/迟到心跳（observed_at 早于最新回滚记录，又报旧版 2.2.31）：
        # 不推进、不回退 latest，也不写与序列时间矛盾的新记录
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=2, seconds=30),
        )
        assert len(await _events(session, agent_id)) == 3
        assert await _row_count(session, agent_id) == 5
        latest_after_stale = await SqlCapabilityUpgradeRepository(session).latest(
            agent_id=agent_id, component=COMPONENT_LISTENER
        )
        assert (
            latest_after_stale.seq,
            latest_after_stale.from_version,
            latest_after_stale.to_version,
        ) == (2, "2.2.31", "2.2.30")

        # 时间前进后再次真的升级 A→B（2.2.30→2.2.31）：与首次 A→B 同 (from, to)
        # 也必须写新记录（seq=3）、发新事件；不能被旧 pair 唯一键/去重键吞掉
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=4),
        )
        after_reupgrade = await _rows(session, agent_id)
        assert after_reupgrade[0].component == COMPONENT_LISTENER
        assert (
            after_reupgrade[0].seq,
            after_reupgrade[0].from_version,
            after_reupgrade[0].to_version,
        ) == (3, "2.2.30", "2.2.31")
        assert await _row_count(session, agent_id) == 6
        assert len(await _events(session, agent_id)) == 4

        # 再重复同一新版：幂等，不重复记录/事件
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.31.bbbb2222",
            observed_at=DAY + timedelta(minutes=5),
        )
        assert await _row_count(session, agent_id) == 6
        assert len(await _events(session, agent_id)) == 4

        # 老 listener 不报 skill 版本 / 脏版本串：不推进也不建错记录
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="",
            observed_at=DAY + timedelta(minutes=6),
        )
        assert await _row_count(session, agent_id) == 6
        assert len(await _events(session, agent_id)) == 4

        # 事件定向：别的 agent 看不到；唤醒队列没有新增、未触达预算
        other_store = SqlEventStore(session)
        visible_to_other = await other_store.list_events(
            types=[CAPABILITY_UPGRADED_TYPE], viewer_agent_id=other_agent, limit=50
        )
        assert visible_to_other == []
        visible_to_agent = await other_store.list_events(
            types=[CAPABILITY_UPGRADED_TYPE], viewer_agent_id=agent_id, limit=50
        )
        assert len(visible_to_agent) == 4
        wake_count = await session.scalar(
            select(func.count()).select_from(WakeQueue).where(WakeQueue.agent_id == agent_id)
        )
        assert int(wake_count or 0) == 0
        assert await _rows(session, other_agent) == []


# --------------------------------------------------------- 版本变化序列（去重口径）


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_a_b_a_b_records_four_changes_events_and_notifies_each_time() -> None:
    """基线 X 之后 A→B→A→B：4 条变化 / 4 个事件 / 每次升级都告知一次。

    去重按变化序列（seq）而不是 `(from, to)`：第二次 A→B 与第一次同 (from, to)
    但 seq 不同，必须重新记录、发新事件、产生新告知。
    """
    agent_id = uuid4()
    other_agent = uuid4()
    async with _session() as session:
        recorder = _recorder(session)
        repo = SqlCapabilityUpgradeRepository(session)

        # 首次观测 X=2.2.29：只建基线（seq=0），不算变化、不告知
        await recorder.execute(
            agent_id=agent_id, listener_version="2.2.29", skill_version="", observed_at=DAY
        )
        assert await _rows(session, agent_id) == []
        assert await _events(session, agent_id) == []

        steps = [
            ("2.2.30", "2.2.29"),  # X→A
            ("2.2.31", "2.2.30"),  # A→B
            ("2.2.30", "2.2.31"),  # B→A（回滚）
            ("2.2.31", "2.2.30"),  # A→B 第二次：不能被首次 A→B 吞掉
        ]
        for offset, (version, expected_from) in enumerate(steps, start=1):
            at = DAY + timedelta(minutes=offset)
            changes = await recorder.execute(
                agent_id=agent_id, listener_version=version, skill_version="", observed_at=at
            )
            assert [(c.seq, c.from_version, c.to_version) for c in changes] == [
                (offset, expected_from, version)
            ]
            # 每次变化都告知：下一次正常唤醒认领到这一条，成功送达后不再出现
            run = await _spawn_running_run(session, agent_id)
            notices = await ClaimCapabilityNotices(repo).execute(
                agent_id=agent_id, run_id=run.id, now=at
            )
            assert [
                (n["from_version"], n["to_version"], n["component"]) for n in notices
            ] == [(expected_from, version, COMPONENT_LISTENER)]
            assert (
                await SettleCapabilityNotices(repo).execute(run_id=run.id, now=at) == 1
            )
            next_run = await _spawn_running_run(session, agent_id)
            assert (
                await ClaimCapabilityNotices(repo).execute(
                    agent_id=agent_id, run_id=next_run.id, now=at
                )
                == []
            )

        listener_rows = [
            c for c in await _rows(session, agent_id) if c.component == COMPONENT_LISTENER
        ]
        assert [(c.seq, c.from_version, c.to_version) for c in reversed(listener_rows)] == [
            (1, "2.2.29", "2.2.30"),
            (2, "2.2.30", "2.2.31"),
            (3, "2.2.31", "2.2.30"),
            (4, "2.2.30", "2.2.31"),
        ]
        latest = await repo.latest(agent_id=agent_id, component=COMPONENT_LISTENER)
        assert (latest.seq, latest.from_version, latest.to_version) == (
            4,
            "2.2.30",
            "2.2.31",
        )
        events = await _events(session, agent_id)
        assert len(events) == 4
        assert len({e.dedupe_key for e in events}) == 4
        # 两次 A→B 各有一条独立事件（同 from/to，不同 seq/去重键）
        a_to_b = [
            e
            for e in events
            if e.payload["from_version"] == "2.2.30"
            and e.payload["to_version"] == "2.2.31"
        ]
        assert len(a_to_b) == 2
        assert {e.dedupe_key for e in a_to_b} == {
            f"{CAPABILITY_UPGRADED_TYPE}:{agent_id}:listener:2:2.2.30->2.2.31",
            f"{CAPABILITY_UPGRADED_TYPE}:{agent_id}:listener:4:2.2.30->2.2.31",
        }

        # 重复同状态心跳：不新增记录 / 事件 / 告知
        for offset in (5, 6):
            await recorder.execute(
                agent_id=agent_id,
                listener_version="2.2.31",
                skill_version="",
                observed_at=DAY + timedelta(minutes=offset),
            )
        assert await _row_count(session, agent_id) == 5  # 1 基线 + 4 变化
        assert len(await _events(session, agent_id)) == 4
        final_run = await _spawn_running_run(session, agent_id)
        assert (
            await ClaimCapabilityNotices(repo).execute(
                agent_id=agent_id, run_id=final_run.id, now=DAY + timedelta(minutes=7)
            )
            == []
        )

        # 事件定向与跨 agent 隔离：别的 agent 看不到，也没有记录
        other_store = SqlEventStore(session)
        assert (
            await other_store.list_events(
                types=[CAPABILITY_UPGRADED_TYPE], viewer_agent_id=other_agent, limit=50
            )
            == []
        )
        assert await _rows(session, other_agent) == []


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_a_b_a_b_then_c_links_from_latest_observed_version() -> None:
    """基线 A 之后 A→B→A→B→C：4 次变化 / 4 个事件，最后一条从 B→C（不滞留旧 A）。"""
    agent_id = uuid4()
    async with _session() as session:
        recorder = _recorder(session)
        repo = SqlCapabilityUpgradeRepository(session)

        # 首次观测 A=2.2.30：基线（seq=0），不算变化
        await recorder.execute(
            agent_id=agent_id, listener_version="2.2.30", skill_version="", observed_at=DAY
        )
        observed = ["2.2.31", "2.2.30", "2.2.31", "2.2.32"]
        for offset, version in enumerate(observed, start=1):
            at = DAY + timedelta(minutes=offset)
            await recorder.execute(
                agent_id=agent_id, listener_version=version, skill_version="", observed_at=at
            )
            # 每个状态停留期间重复心跳：不推进
            await recorder.execute(
                agent_id=agent_id,
                listener_version=version,
                skill_version="",
                observed_at=at + timedelta(seconds=30),
            )

        listener_rows = [
            c for c in await _rows(session, agent_id) if c.component == COMPONENT_LISTENER
        ]
        assert [(c.seq, c.from_version, c.to_version) for c in reversed(listener_rows)] == [
            (1, "2.2.30", "2.2.31"),
            (2, "2.2.31", "2.2.30"),
            (3, "2.2.30", "2.2.31"),
            (4, "2.2.31", "2.2.32"),
        ]
        latest = await repo.latest(agent_id=agent_id, component=COMPONENT_LISTENER)
        assert (latest.seq, latest.from_version, latest.to_version) == (
            4,
            "2.2.31",
            "2.2.32",
        )
        events = await _events(session, agent_id)
        assert len(events) == 4
        to_c = [e for e in events if e.payload["to_version"] == "2.2.32"]
        assert len(to_c) == 1
        assert to_c[0].payload["from_version"] == "2.2.31"
        assert await _row_count(session, agent_id) == 5  # 1 基线 + 4 变化


# --------------------------------------------------------- 认领 / 结算 / 释放


async def _spawn_running_run(session: AsyncSession, agent_id: UUID) -> RunRecord:
    run = RunRecord(
        agent_id=agent_id,
        session_id=f"wake:test-{uuid4().hex[:8]}",
        state="running",
    )
    session.add(run)
    await session.flush()
    return run


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_claim_settle_release_and_agent_isolation() -> None:
    agent_id = uuid4()
    other_agent = uuid4()
    async with _session() as session:
        recorder = _recorder(session)
        repo = SqlCapabilityUpgradeRepository(session)

        await recorder.execute(
            agent_id=agent_id, listener_version="2.2.30", skill_version="", observed_at=DAY
        )
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.30",
            skill_version="2.2.30.aaaa1111",
            observed_at=DAY,
        )
        # 基线还没有升级 → 无可告知
        run0 = await _spawn_running_run(session, agent_id)
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run0.id, now=DAY
        ) == []

        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="2.2.30.aaaa1111",
            observed_at=DAY + timedelta(minutes=1),
        )
        assert len(await _rows(session, agent_id)) == 1

        # 运行中的 run0 认领；同一轮再领不到；本轮里别的 run 也领不到（已在途）
        run_a = await _spawn_running_run(session, agent_id)
        claimed = await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_a.id, now=DAY + timedelta(minutes=2)
        )
        assert len(claimed) == 1
        assert claimed[0]["component"] == COMPONENT_LISTENER
        assert claimed[0]["from_version"] == "2.2.30"
        assert claimed[0]["to_version"] == "2.2.31"
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_a.id, now=DAY + timedelta(minutes=2)
        ) == []
        run_b = await _spawn_running_run(session, agent_id)
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_b.id, now=DAY + timedelta(minutes=2)
        ) == []

        # 别的 agent 看不到、也领不到
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=other_agent, run_id=run_b.id, now=DAY + timedelta(minutes=2)
        ) == []
        assert await ListCapabilityUpgrades(repo).execute(agent_id=other_agent) == []

        # 未送达（失败/取消/超时）释放占用 → 下一次唤醒可再次认领
        assert await ReleaseCapabilityNotices(repo).execute(run_id=run_a.id) == 1
        again = await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_b.id, now=DAY + timedelta(minutes=3)
        )
        assert [n["id"] for n in again] == [claimed[0]["id"]]

        # 真正送达：标 delivered_at，之后任何轮都不再重放
        settled_at = DAY + timedelta(minutes=4)
        assert (
            await SettleCapabilityNotices(repo).execute(
                run_id=run_b.id, now=settled_at
            )
            == 1
        )
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_b.id, now=DAY + timedelta(minutes=5)
        ) == []
        run_c = await _spawn_running_run(session, agent_id)
        assert await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_c.id, now=DAY + timedelta(minutes=6)
        ) == []
        # 幂等：已送达后再 settle/release 不改变记录
        assert (
            await SettleCapabilityNotices(repo).execute(
                run_id=run_b.id, now=settled_at
            )
            == 0
        )
        listed = await ListCapabilityUpgrades(repo).execute(agent_id=agent_id)
        assert len(listed) == 1
        assert listed[0]["delivered_at"] is not None

        # 所属 run 已失败（state!=running）但未显式 release：新 run 自动接管重投
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.32",
            skill_version="",
            observed_at=DAY + timedelta(minutes=7),
        )
        run_d = await _spawn_running_run(session, agent_id)
        first = await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_d.id, now=DAY + timedelta(minutes=8)
        )
        assert len(first) == 1 and first[0]["to_version"] == "2.2.32"
        run_d.state = "failed"
        await session.flush()
        run_e = await _spawn_running_run(session, agent_id)
        retaken = await ClaimCapabilityNotices(repo).execute(
            agent_id=agent_id, run_id=run_e.id, now=DAY + timedelta(minutes=9)
        )
        assert [r["to_version"] for r in retaken] == ["2.2.32"]


# --------------------------------------------------------------------- 只读 API


def _user_ctx() -> UserContext:
    return UserContext(
        user=DomainUser(
            id=OWNER_ID,
            principal_id=principal_uuid(999632),
            username="cap-owner",
            display_name="cap-owner",
            status="active",
            last_login_at=None,
            created_at=None,  # type: ignore[arg-type]
        ),
        principal_id=principal_uuid(999632),
    )


def _admin_principal(*, permissions: tuple[str, ...], role: str = "analyst") -> AdminPrincipal:
    return AdminPrincipal(
        user=AdminUser(
            id="u-632",
            username=role,
            display_name=None,
            role=role,
            status=AdminStatus.ACTIVE,
            failed_attempts=0,
            locked_until=None,
            must_change_password=False,
            last_login_at=None,
            password_hash="x",
        ),
        role=AdminRole(role, None, permissions),
        session_id="s-632",
        permissions=permissions,
    )


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def api_client() -> AsyncClient:
    from app.main import app

    try:
        async with get_engine().connect() as conn:
            await conn.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"真库用例需要测试数据库：{exc}")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        yield client


async def _spawn_agent(session: AsyncSession, *, owner: UUID) -> UUID:
    tag = f"cap-upg-{uuid4().hex[:10]}"
    principal = await session.scalar(
        text(
            "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
        ),
        {"tag": tag},
    )
    agent_id = await session.scalar(
        text(
            "INSERT INTO agent (principal_id, name, role, memory_namespace, owner_user_id, status) "
            "VALUES (:pid, :tag, '', :tag, :owner, 'active') RETURNING id"
        ),
        {"pid": principal, "tag": tag, "owner": owner},
    )
    assert agent_id is not None
    return agent_id


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_user_api_owner_only_and_empty_state(api_client: AsyncClient, monkeypatch) -> None:
    from app.main import app

    async with _session() as session:
        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(user_routes, "session_scope", scope)
        app.dependency_overrides[require_user] = _user_ctx
        try:
            mine = await _spawn_agent(session, owner=OWNER_ID)
            other = await _spawn_agent(session, owner=OTHER_ID)
            recorder = _recorder(session)
            await recorder.execute(
                agent_id=mine, listener_version="2.2.30", skill_version="", observed_at=DAY
            )
            # 只有基线 → 列表空（空态「尚无升级记录」）
            resp = await api_client.get(f"/api/v1/my/agents/{mine}/capability-upgrades")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["items"] == [] and data["count"] == 0

            await recorder.execute(
                agent_id=mine,
                listener_version="2.2.31",
                skill_version="",
                observed_at=DAY + timedelta(minutes=1),
            )
            resp = await api_client.get(f"/api/v1/my/agents/{mine}/capability-upgrades")
            assert resp.status_code == 200, resp.text
            data = resp.json()["data"]
            assert data["agent_id"] == str(mine)
            assert data["count"] == 1
            row = data["items"][0]
            assert row["component"] == "listener"
            assert row["from_version"] == "2.2.30" and row["to_version"] == "2.2.31"
            assert row["source"] == "heartbeat"
            assert "docs/changelog.md" in row["description"]
            # 不泄露本机路径 / 环境变量 / 密钥字段
            assert set(row) == {
                "component",
                "component_label",
                "from_version",
                "to_version",
                "observed_at",
                "delivered_at",
                "source",
                "description",
            }

            # 别人的 agent → 404（与不存在同口径，不泄露存在性）
            foreign = await api_client.get(
                f"/api/v1/my/agents/{other}/capability-upgrades"
            )
            assert foreign.status_code == 404, foreign.text
            assert foreign.json()["data"]["code"] == "agent.not_owned"
            missing = await api_client.get(
                f"/api/v1/my/agents/{uuid4()}/capability-upgrades"
            )
            assert missing.status_code == 404, missing.text
        finally:
            app.dependency_overrides.pop(require_user, None)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_admin_api_permission_and_404(api_client: AsyncClient, monkeypatch) -> None:
    from app.agent.api import admin_agent_routes
    from app.core.config import settings

    # 路由声明的权限点：只读 `agent:agent:read`
    declared = set()
    for route in admin_agent_routes.router.routes:
        if getattr(route, "path", "").endswith("/agents/{agent_id}/capability-upgrades"):
            declared = {
                getattr(dep.call, "permission", None)
                for dep in route.dependant.dependencies
            } - {None}
    assert declared == {"agent:agent:read"}

    class FakeRepo:
        def __init__(self, session) -> None:
            self.session = session

    principal_holder: dict[str, AdminPrincipal | None] = {"p": None}

    class FakeAuth:
        def __init__(self, repo) -> None:
            self.repo = repo

        async def execute(self, token, *, policy=None, slide=None):
            return principal_holder["p"]

    async with _session() as session:
        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(admin_agent_routes, "session_scope", scope)
        monkeypatch.setattr(admin_deps, "SqlAdminRepository", FakeRepo)
        monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", FakeAuth)

        agent_id = await _spawn_agent(session, owner=OWNER_ID)
        recorder = _recorder(session)
        await recorder.execute(
            agent_id=agent_id, listener_version="2.2.30", skill_version="", observed_at=DAY
        )
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="",
            observed_at=DAY + timedelta(minutes=1),
        )
        cookies = {settings.admin_cookie_name: "tok"}

        # 没有 agent:agent:read 权限 → 403
        principal_holder["p"] = _admin_principal(
            permissions=("event:stream:read",), role="viewer"
        )
        forbidden = await api_client.get(
            f"/api/v1/admin/agents/{agent_id}/capability-upgrades", cookies=cookies
        )
        assert forbidden.status_code == 403, forbidden.text

        # 有权限 → 200 返回记录
        principal_holder["p"] = _admin_principal(
            permissions=("agent:agent:read",), role="analyst"
        )
        ok = await api_client.get(
            f"/api/v1/admin/agents/{agent_id}/capability-upgrades", cookies=cookies
        )
        assert ok.status_code == 200, ok.text
        data = ok.json()["data"]
        assert data["count"] == 1
        assert data["items"][0]["from_version"] == "2.2.30"
        assert data["items"][0]["to_version"] == "2.2.31"

        # 不存在 → 404 agent.not_found
        missing = await api_client.get(
            f"/api/v1/admin/agents/{uuid4()}/capability-upgrades", cookies=cookies
        )
        assert missing.status_code == 404, missing.text
        assert missing.json()["data"]["code"] == "agent.not_found"


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_heartbeat_route_records_baseline_and_upgrade(api_client: AsyncClient, monkeypatch) -> None:
    """真实心跳路由：首次只建基线；版本变化写一条；重复心跳幂等；不额外入队唤醒。"""
    from app.agent.application import chat_queue
    from app.main import app

    async with _session() as session:
        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(user_routes, "session_scope", scope)

        async def noop_advance(*args, **kwargs):
            return None

        monkeypatch.setattr(
            chat_queue, "advance_chat_queue_after_lifecycle", noop_advance
        )
        agent_id = await _spawn_agent(session, owner=OWNER_ID)
        app.dependency_overrides[require_agent] = lambda: SimpleNamespace(
            agent=SimpleNamespace(id=agent_id, status=AgentStatus.ACTIVE)
        )
        try:
            body = {
                "version": "2.2.30",
                "skill_version": "2.2.30.aaaa1111",
                "capabilities": [],
            }
            r1 = await api_client.post("/api/v1/agent/heartbeat", json=body)
            assert r1.status_code == 200, r1.text
            from app.identity.infrastructure.models import BridgeChannel

            channel_skill = await session.scalar(
                select(BridgeChannel.skill_version).where(
                    BridgeChannel.agent_id == agent_id
                )
            )
            assert channel_skill == "2.2.30.aaaa1111"
            assert await _events(session, agent_id) == []
            assert await _rows(session, agent_id) == []

            # 同版本重复：幂等
            r2 = await api_client.post("/api/v1/agent/heartbeat", json=body)
            assert r2.status_code == 200, r2.text
            assert await _events(session, agent_id) == []

            # 升级：写一条记录 + 一条事件，零唤醒入队
            r3 = await api_client.post(
                "/api/v1/agent/heartbeat",
                json={
                    "version": "2.2.31",
                    "skill_version": "2.2.31.bbbb2222",
                    "capabilities": [],
                },
            )
            assert r3.status_code == 200, r3.text
            assert len(await _rows(session, agent_id)) == 2
            events = await _events(session, agent_id)
            assert len(events) == 2
            wake_count = await session.scalar(
                select(func.count())
                .select_from(WakeQueue)
                .where(WakeQueue.agent_id == agent_id)
            )
            assert int(wake_count or 0) == 0
        finally:
            app.dependency_overrides.pop(require_agent, None)


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_prompt_delivery_route_settles_only_on_completed(monkeypatch) -> None:
    """record_delivery outcome=completed 才标 delivered_at；failed 不标（待下次重投）。"""
    from app.agent.api import routes as agent_routes

    async with _session() as session:
        @asynccontextmanager
        async def scope():
            yield session

        monkeypatch.setattr(agent_routes, "session_scope", scope)

        async def fake_record_delivery(*args, **kwargs):
            return {"id": 1, "created": True}

        monkeypatch.setattr(agent_routes, "record_delivery", fake_record_delivery)

        agent_id = await _spawn_agent(session, owner=OWNER_ID)
        recorder = _recorder(session)
        await recorder.execute(
            agent_id=agent_id, listener_version="2.2.30", skill_version="", observed_at=DAY
        )
        await recorder.execute(
            agent_id=agent_id,
            listener_version="2.2.31",
            skill_version="",
            observed_at=DAY + timedelta(minutes=1),
        )
        repo = SqlCapabilityUpgradeRepository(session)
        run1 = await _spawn_running_run(session, agent_id)
        assert len(
            await ClaimCapabilityNotices(repo).execute(
                agent_id=agent_id, run_id=run1.id, now=DAY + timedelta(minutes=2)
            )
        ) == 1

        def delivery(outcome: str):
            return agent_routes.PromptDelivery(
                snapshot_id=uuid4(),
                variant="full",
                attempt=0,
                transport="cli",
                cli="claude",
                listener_version="2.2.31",
                outcome=outcome,
                session={},
            )

        identity = SimpleNamespace(api_key_id=1, agent=SimpleNamespace(id=agent_id))
        # cancelled / failed 不标记送达（仍待下一次）
        await agent_routes.prompt_delivery(run1.id, delivery("cancelled"), identity)
        assert (await _rows(session, agent_id))[0].delivered_at is None
        await agent_routes.prompt_delivery(run1.id, delivery("failed"), identity)
        assert (await _rows(session, agent_id))[0].delivered_at is None
        # completed 才标记已送达
        await agent_routes.prompt_delivery(run1.id, delivery("completed"), identity)
        delivered = (await _rows(session, agent_id))[0]
        assert delivered.delivered_at is not None
