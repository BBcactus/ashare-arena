"""agent 清库漏表补齐的真库契约（数据一致性 P2-5）。

三条：
1. **清单契约**：真实 `information_schema` 里所有 `*agent_id*` 列的表都必须落在
   `shared.agent_purge` 的三类清单或显式例外里（忘了登记新表 → 红）；
2. **DeleteAgent**：硬删清空全部运行时与私有配置行、历史表任一行都会强制软删并保留；
   新增的每个历史表单独存在时都必须把删除分流成软删；
3. **SqlUserPurge**：删号清库后清单里所有表的相关行都归零，且 FK 顺序正确（不会
   撞 `capital_account` 的 NO ACTION 外键报错）；与 DeleteAgent 并发不出现死锁。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.agent.infrastructure.models import (
    AgentMemoryFile,
    AgentModelSelection,
    AgentOutput,
    AgentTask,
    ChatDmRead,
    RunPrompt,
    ScreenRequest,
)
from app.competition.infrastructure.models import LeaderboardSnapshot
from app.identity.application.agents import DeleteAgent
from app.identity.infrastructure.models import (
    AgentConfigRequestRow,
    ApiKey,
    BridgeChannel,
    PairingCode,
    PrincipalSession,
)
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.identity.infrastructure.user_purge import SqlUserPurge
from app.shared.agent_purge.domain import (
    AGENT_KEYED_RUNTIME_TABLES,
    HISTORY_TABLES,
    OWNED_TABLES,
    PRINCIPAL_KEYED_TABLES,
    RUNTIME_TABLES,
)
from app.shared.agent_purge.sql_store import SqlAgentPurge
from app.shared.events.infrastructure.models import (
    NewsBatchEvent,
    SubscriptionSkip,
    WakePolicy,
    WakeQueue,
)
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import NotFound
from app.strategy.infrastructure.models import PlaybookRow, RoleRow
from app.trading.infrastructure.models import (
    AccountEquityDaily,
    AgentAccountBinding,
    OmsOrder,
    OmsOrderReject,
    OmsOrderTrigger,
    OmsRoll,
    RiskBreaker,
    TradeRule,
)

LOOP_SCOPE = "session"
pytestmark = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)

NOW = datetime(2026, 12, 16, 4, 0, tzinfo=UTC)


def _owner_columns(table: str) -> tuple[str, ...]:
    """按契约，该表用于判定「属于这个 agent」的列（与 `HISTORY_OWNER_COLUMNS` 同口径）。

    本地单独写一份而不是 import 被测实现：基线缺少新表时这个测试照样能收集并
    指出漏表清单（红灯是「漏表」，不是 ImportError）。
    """
    return ("from_agent_id", "to_agent_id") if table == "agent_task" else ("agent_id",)
#: 新增的历史表（P2-5 补齐的 9 张）：单独存在一行就必须把 DeleteAgent 分流成软删。
NEW_HISTORY_TABLES: tuple[str, ...] = (
    "run_prompt",
    "agent_memory_file",
    "agent_output",
    "agent_task",
    "agent_config_request",
    "oms_order_trigger",
    "oms_order_reject",
    "leaderboard_snapshot",
    "screen_request",
)

#: 显式不纳入 agent 行删除清库的表/列（理由见 `shared/agent_purge/domain.py`）。
EXEMPT_AGENT_LINK_TABLES: dict[str, str] = {
    "agent": "被删主体自身",
    "capital_account": "owner_agent_id 是账户归属，走 open_exposure 拦截与账户生命周期",
    "channel_app": "企微自建应用的 AgentId 文本，不是本平台 agent 引用",
    "agent_playbook_link": "FK agent_id ON DELETE CASCADE，硬删 agent 行时自动级联",
}


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def require_db() -> AsyncIterator[None]:
    try:
        async with session_scope() as session:
            await session.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"agent 清库真库用例需要 DATABASE_URL：{exc}")
    yield


class Ctx:
    """一次用例造出来的全部主体 id（清理靠它们）。"""

    def __init__(self) -> None:
        self.tag = uuid.uuid4().hex[:12]
        self.agent_id: uuid.UUID | None = None
        self.principal_id: uuid.UUID | None = None
        self.user_id: uuid.UUID | None = None
        self.user_principal_id: uuid.UUID | None = None
        self.account_id: uuid.UUID | None = None
        self.event_id: int | None = None
        self.other_agent_id = uuid.uuid4()
        self.other_user_id = uuid.uuid4()
        self.room_ids: list[int] = []
        self.own_room_id: int | None = None
        self.other_room_id: int | None = None
        self.link_codes: list[str] = []
        self.channel_external_ids: list[str] = []


async def _create_agent(
    ctx: Ctx, *, owner_user_id: uuid.UUID | None = None
) -> None:
    name = f"purgeprobe-{ctx.tag}"
    async with session_scope() as session:
        ctx.principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('agent', :name) RETURNING id"
                ),
                {"name": name},
            )
        ).scalar_one()
        ctx.agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent "
                    "(principal_id, name, role, memory_namespace, owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') "
                    "RETURNING id"
                ),
                {
                    "pid": ctx.principal_id,
                    "name": name,
                    "ns": f"agent.{name}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()


async def _create_user(ctx: Ctx) -> None:
    username = f"purgeprobe-{ctx.tag}"
    async with session_scope() as session:
        ctx.user_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) "
                    "VALUES ('user', :name) RETURNING id"
                ),
                {"name": username},
            )
        ).scalar_one()
        ctx.user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :username, 'active') RETURNING id"
                ),
                {"pid": ctx.user_principal_id, "username": username},
            )
        ).scalar_one()


async def _create_account(ctx: Ctx) -> None:
    async with session_scope() as session:
        ctx.account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account (principal_id, name, source) "
                    "VALUES (:pid, :name, 'personal') RETURNING id"
                ),
                {"pid": ctx.principal_id, "name": f"acct-{ctx.tag}"},
            )
        ).scalar_one()


async def _create_event(ctx: Ctx) -> None:
    async with session_scope() as session:
        ctx.event_id = (
            await session.execute(
                text(
                    "INSERT INTO event "
                    "(type, severity, subject_type, subject_id, payload, dedupe_key, "
                    " origin, trace_id, as_of) "
                    "VALUES ('system.probe', 2, 'system', :sid, '{}'::jsonb, :key, "
                    " 'scheduler', :trace, now()) RETURNING id"
                ),
                {
                    "sid": ctx.tag,
                    "key": f"purge-probe-{ctx.tag}",
                    "trace": f"trace-{ctx.tag}",
                },
            )
        ).scalar_one()


async def _seed_runtime(ctx: Ctx) -> None:
    assert ctx.agent_id is not None and ctx.principal_id is not None
    assert ctx.account_id is not None and ctx.event_id is not None
    async with session_scope() as session:
        session.add(ApiKey(principal_id=ctx.principal_id, key_hash=f"hash-{ctx.tag}"))
        session.add(
            PairingCode(
                principal_id=ctx.principal_id,
                agent_id=ctx.agent_id,
                code_hash=f"code-{ctx.tag}",
                expires_at=NOW + timedelta(hours=1),
            )
        )
        session.add(
            PrincipalSession(
                session_id=f"sess-{ctx.tag}",
                principal_id=ctx.principal_id,
                kind="agent",
                agent_id=ctx.agent_id,
            )
        )
        session.add(BridgeChannel(agent_id=ctx.agent_id, kind="claude"))
        session.add(WakePolicy(agent_id=ctx.agent_id))
        session.add(
            SubscriptionSkip(
                agent_id=ctx.agent_id, event_id=ctx.event_id, reason="quiet_hours"
            )
        )
        wake = WakeQueue(agent_id=ctx.agent_id, event_id=ctx.event_id)
        session.add(wake)
        await session.flush()
        session.add(
            NewsBatchEvent(
                agent_id=ctx.agent_id, event_id=ctx.event_id, wake_id=wake.id
            )
        )
        session.add(ChatDmRead(principal_id=ctx.principal_id, agent_id=ctx.agent_id))
        session.add(
            AgentAccountBinding(agent_id=ctx.agent_id, account_id=ctx.account_id)
        )
        session.add(
            AgentModelSelection(
                agent_id=ctx.agent_id,
                selected_value='["probe","model"]',
            )
        )


async def _seed_owned(ctx: Ctx) -> None:
    assert ctx.agent_id is not None
    async with session_scope() as session:
        session.add(
            RoleRow(
                name=f"probe-role-{ctx.tag}",
                mandate={},
                source="agent",
                agent_id=ctx.agent_id,
            )
        )
        session.add(
            PlaybookRow(
                key=f"probe-pb-{ctx.tag}",
                name="探针打法",
                template={},
                source="agent",
                agent_id=ctx.agent_id,
            )
        )
        session.add(
            TradeRule(
                agent_id=ctx.agent_id,
                rule_type="probe",
                params={},
                note="probe",
            )
        )


async def _seed_history_row(
    table_name: str, ctx: Ctx, *, direction: str = "outbound"
) -> None:
    """给指定表造一行属于该 agent 的历史数据。

    `agent_task` 的 `direction="inbound"` 造 `to_agent_id=aid` 的入向行（F6：
    `HISTORY_OWNER_COLUMNS["agent_task"]` 漏了 `to_agent_id` 时它必须变红）。
    """
    assert ctx.agent_id is not None and ctx.principal_id is not None
    aid = ctx.agent_id
    async with session_scope() as session:
        if table_name == "run_prompt":
            session.add(
                RunPrompt(
                    agent_id=aid,
                    session_id=f"sess-{ctx.tag}",
                    variant="full",
                    content="probe",
                    content_chars=5,
                    content_sha256="a" * 64,
                    reported_at=NOW,
                )
            )
        elif table_name == "agent_memory_file":
            session.add(
                AgentMemoryFile(
                    agent_id=aid,
                    path="AGENTS.md",
                    content="probe",
                    sha256="a" * 64,
                )
            )
        elif table_name == "agent_output":
            session.add(
                AgentOutput(
                    agent_id=aid,
                    kind="note",
                    title="探针产出",
                    slug=f"probe-{ctx.tag}",
                    content_sha256="a" * 64,
                    as_of=NOW,
                )
            )
        elif table_name == "agent_task":
            from_agent_id, to_agent_id = (
                (ctx.other_agent_id, aid)
                if direction == "inbound"
                else (aid, ctx.other_agent_id)
            )
            session.add(
                AgentTask(
                    from_agent_id=from_agent_id,
                    to_agent_id=to_agent_id,
                    title="探针任务",
                )
            )
        elif table_name == "agent_config_request":
            session.add(
                AgentConfigRequestRow(
                    agent_id=aid,
                    kind="role",
                    current="稳健打板手",
                    requested="研究",
                    reason="probe",
                    requested_by="agent",
                )
            )
        elif table_name == "oms_order_trigger":
            assert ctx.account_id is not None
            session.add(
                OmsOrderTrigger(
                    account_id=ctx.account_id,
                    agent_id=aid,
                    code="600000",
                    side="sell",
                    kind="stop_loss",
                    status="armed",
                    qty=100,
                    trigger_spec={},
                    action_spec={},
                )
            )
        elif table_name == "oms_order_reject":
            assert ctx.account_id is not None
            session.add(
                OmsOrderReject(
                    account_id=ctx.account_id,
                    agent_id=aid,
                    code="600000",
                    side="buy",
                    price=Decimal("10.00"),
                    qty=100,
                    reason_code="risk.probe",
                    scope="platform",
                    message="probe",
                )
            )
        elif table_name == "leaderboard_snapshot":
            session.add(
                LeaderboardSnapshot(
                    contest_id=999901,
                    agent_id=aid,
                    trade_date=date(2026, 12, 1),
                    rank=1,
                    return_pct=Decimal("0.010000"),
                    equity=Decimal("1010000.0000"),
                )
            )
        elif table_name == "screen_request":
            session.add(
                ScreenRequest(
                    request_id=uuid.uuid4(),
                    user_id=uuid.uuid4(),
                    agent_id=aid,
                    question="probe",
                    expires_at=NOW + timedelta(minutes=5),
                )
            )
        else:  # pragma: no cover - 参数写错直接报出来
            raise AssertionError(f"未支持的历史表种子: {table_name}")


async def _seed_trading_children(ctx: Ctx) -> None:
    assert ctx.agent_id is not None and ctx.account_id is not None
    async with session_scope() as session:
        session.add(
            OmsOrder(
                account_id=ctx.account_id,
                agent_id=ctx.agent_id,
                code="600000",
                side="buy",
                price=Decimal("10.00"),
                qty=100,
                status="submitted",
            )
        )
        session.add(
            RiskBreaker(
                kind="daily_loss",
                account_id=ctx.account_id,
                agent_id=ctx.agent_id,
                day=date(2026, 12, 16),
                loss_pct=Decimal("0.030000"),
                limit_pct=Decimal("0.030000"),
                equity=Decimal("970000.00"),
                day_start_equity=Decimal("1000000.00"),
            )
        )
        session.add(
            OmsRoll(account_id=ctx.account_id, trade_date=date(2026, 12, 16))
        )
        session.add(
            AccountEquityDaily(
                account_id=ctx.account_id,
                trade_date=date(2026, 12, 16),
                equity_close=Decimal("970000.00"),
                cash_close=Decimal("0.00"),
            )
        )


async def _seed_channel_refs(ctx: Ctx) -> None:
    """造非 `*_agent_id*` 列的 agent 引用（P2-4）：`channel_binding` / `channel_link_code`。

    同一批再给 `other_agent_id` 造一条对照行：清理必须只命中
    `target_kind='agent' AND target_id=str(agent)`，不能误删别的 agent。
    """
    assert ctx.agent_id is not None
    owner = ctx.user_id or uuid.uuid4()
    targets = [
        (f"chat-{ctx.tag}", str(ctx.agent_id)),
        (f"chat-{ctx.tag}-other", str(ctx.other_agent_id)),
    ]
    codes = [
        (f"C{ctx.tag[:11].upper()}", str(ctx.agent_id)),
        (f"D{ctx.tag[:11].upper()}", str(ctx.other_agent_id)),
    ]
    ctx.channel_external_ids += [ext for ext, _ in targets]
    ctx.link_codes += [code for code, _ in codes]
    async with session_scope() as session:
        for ext, target_id in targets:
            await session.execute(
                text(
                    "INSERT INTO channel_binding "
                    "(owner_user_id, channel, external_type, external_id, "
                    " target_kind, target_id) "
                    "VALUES (:owner, 'feishu', 'chat', :ext, 'agent', :tid)"
                ),
                {"owner": owner, "ext": ext, "tid": target_id},
            )
        for code, target_id in codes:
            await session.execute(
                text(
                    "INSERT INTO channel_link_code "
                    "(code, provider, user_id, target_kind, target_id, external_type, "
                    " expires_at) "
                    "VALUES (:code, 'feishu', :owner, 'agent', :tid, 'chat', :exp)"
                ),
                {
                    "code": code,
                    "owner": owner,
                    "tid": target_id,
                    "exp": NOW + timedelta(hours=1),
                },
            )


async def _seed_user_side_data(ctx: Ctx) -> None:
    """造 P2-4 的删号侧数据：通知、渠道身份、本金流水、自己/他人房间的 agent 消息。"""
    assert ctx.user_id is not None and ctx.agent_id is not None
    assert ctx.principal_id is not None and ctx.account_id is not None
    mentions = json.dumps([str(ctx.agent_id)])
    payload = json.dumps({"agent_id": str(ctx.agent_id), "agent_name": "probe"})
    async with session_scope() as session:
        await session.execute(
            text(
                "INSERT INTO notification "
                "(recipient_user_id, kind, severity, title, body, payload) "
                "VALUES (:uid, 'risk_alert', 1, '探针通知', 'probe', CAST(:payload AS jsonb))"
            ),
            {"uid": ctx.user_id, "payload": payload},
        )
        await session.execute(
            text(
                "INSERT INTO channel_identity (channel, external_user_id, user_id) "
                "VALUES ('feishu', :ext, :uid)"
            ),
            {"ext": f"open-{ctx.tag}", "uid": ctx.user_id},
        )
        await session.execute(
            text(
                "INSERT INTO capital_transfer "
                "(principal_id, account_id, kind, amount, pool_balance_after, note) "
                "VALUES (:pid, :acc, 'allocate', 1000.00, 99000.00, 'probe')"
            ),
            {"pid": ctx.principal_id, "acc": ctx.account_id},
        )
        own_room_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO chat_room (owner_user_id, name) "
                        "VALUES (:uid, :name) RETURNING id"
                    ),
                    {"uid": ctx.user_id, "name": f"own-{ctx.tag}"},
                )
            ).scalar_one()
        )
        other_room_id = int(
            (
                await session.execute(
                    text(
                        "INSERT INTO chat_room (owner_user_id, name) "
                        "VALUES (:uid, :name) RETURNING id"
                    ),
                    {"uid": ctx.other_user_id, "name": f"other-{ctx.tag}"},
                )
            ).scalar_one()
        )
        ctx.room_ids += [own_room_id, other_room_id]
        ctx.own_room_id = own_room_id
        ctx.other_room_id = other_room_id
        for room_id, content in ((own_room_id, "own"), (other_room_id, "other")):
            await session.execute(
                text(
                    "INSERT INTO chat_room_message "
                    "(room_id, sender_type, sender_id, content, mentions, recalled_by, "
                    " recalled_reason) "
                    "VALUES (:rid, 'agent', :sid, :content, CAST(:mentions AS jsonb), "
                    " :recalled_by, 'probe')"
                ),
                {
                    "rid": room_id,
                    "sid": ctx.agent_id,
                    "content": f"probe-{content}",
                    "mentions": mentions,
                    "recalled_by": f"agent:{ctx.agent_id}",
                },
            )


async def _cleanup(ctx: Ctx) -> None:
    """按 FK 安全顺序把本用例造的行全部清掉（含软删留下的历史表）。"""
    aid, pid, uid = ctx.agent_id, ctx.principal_id, ctx.user_id
    acc, upid, eid = ctx.account_id, ctx.user_principal_id, ctx.event_id
    async with session_scope() as session:
        if ctx.room_ids:
            await session.execute(
                text("delete from chat_room_message where room_id = any(:rids)"),
                {"rids": ctx.room_ids},
            )
            await session.execute(
                text("delete from chat_room where id = any(:rids)"),
                {"rids": ctx.room_ids},
            )
        if ctx.channel_external_ids:
            await session.execute(
                text("delete from channel_binding where external_id = any(:exts)"),
                {"exts": ctx.channel_external_ids},
            )
        if ctx.link_codes:
            await session.execute(
                text("delete from channel_link_code where code = any(:codes)"),
                {"codes": ctx.link_codes},
            )
        if uid is not None:
            await session.execute(
                text("delete from notification where recipient_user_id = :uid"),
                {"uid": uid},
            )
            await session.execute(
                text("delete from channel_identity where user_id = :uid"),
                {"uid": uid},
            )
            await session.execute(
                text("delete from channel_link_code where user_id = :uid"),
                {"uid": uid},
            )
        statements: list[tuple[str, dict]] = []
        if aid is not None:
            statements += [
                ("delete from news_batch_event where agent_id = :aid", {"aid": aid}),
                ("delete from subscription_skip where agent_id = :aid", {"aid": aid}),
                (
                    "delete from chat_dm_read where agent_id = :aid or principal_id = :pid",
                    {"aid": aid, "pid": pid},
                ),
                ("delete from wake_queue where agent_id = :aid", {"aid": aid}),
                ("delete from wake_policy where agent_id = :aid", {"aid": aid}),
                (
                    "delete from agent_account_binding where agent_id = :aid or account_id = :acc",
                    {"aid": aid, "acc": acc},
                ),
                ("delete from bridge_channel where agent_id = :aid", {"aid": aid}),
                (
                    "delete from pairing_code where agent_id = :aid or principal_id = :pid",
                    {"aid": aid, "pid": pid},
                ),
                (
                    "delete from principal_session where agent_id = :aid or principal_id = :pid",
                    {"aid": aid, "pid": pid},
                ),
                ("delete from apikey where principal_id = :pid", {"pid": pid}),
                ("delete from run_prompt where agent_id = :aid", {"aid": aid}),
                ("delete from agent_memory_file where agent_id = :aid", {"aid": aid}),
                ("delete from agent_output where agent_id = :aid", {"aid": aid}),
                ("delete from agent_config_request where agent_id = :aid", {"aid": aid}),
                ("delete from trade_rule where agent_id = :aid", {"aid": aid}),
                ("delete from leaderboard_snapshot where agent_id = :aid", {"aid": aid}),
                ("delete from screen_request where agent_id = :aid", {"aid": aid}),
                ("delete from oms_order_reject where agent_id = :aid", {"aid": aid}),
                (
                    "delete from oms_order_trigger where agent_id = :aid or account_id = :acc",
                    {"aid": aid, "acc": acc},
                ),
                (
                    "delete from agent_task where from_agent_id = :aid or to_agent_id = :aid",
                    {"aid": aid},
                ),
                (
                    "delete from risk_breaker where agent_id = :aid or account_id = :acc",
                    {"aid": aid, "acc": acc},
                ),
                (
                    "delete from oms_order where agent_id = :aid or account_id = :acc",
                    {"aid": aid, "acc": acc},
                ),
                ("delete from oms_roll where account_id = :acc", {"acc": acc}),
                (
                    "delete from account_equity_daily where account_id = :acc",
                    {"acc": acc},
                ),
                ("delete from role where agent_id = :aid", {"aid": aid}),
                ("delete from playbook where agent_id = :aid", {"aid": aid}),
                ("delete from agent_playbook_link where agent_id = :aid", {"aid": aid}),
            ]
        pids = [p for p in (pid, upid) if p is not None]
        if pids:
            statements.append(
                (
                    "delete from capital_transfer where principal_id = any(:pids)",
                    {"pids": pids},
                )
            )
        if acc is not None:
            statements.append(
                ("delete from capital_account where id = :acc", {"acc": acc})
            )
        if aid is not None:
            statements.append(("delete from agent where id = :aid", {"aid": aid}))
        if eid is not None:
            statements.append(("delete from event where id = :eid", {"eid": eid}))
        if uid is not None:
            statements.append(
                ("delete from user_account where id = :uid", {"uid": uid})
            )
        for principal_id in (pid, upid):
            if principal_id is not None:
                statements.append(
                    (
                        "delete from principal where id = :pid",
                        {"pid": principal_id},
                    )
                )
        for sql, params in statements:
            await session.execute(text(sql), params)


async def _count(sql: str, **params: object) -> int:
    async with session_scope() as session:
        return int((await session.execute(text(sql), params)).scalar_one())


async def _owner_count(table: str, ctx: Ctx) -> int:
    """按该表在清单中的归属列数这个 agent 的行数。"""
    assert ctx.agent_id is not None and ctx.principal_id is not None
    if table in PRINCIPAL_KEYED_TABLES:
        return await _count(
            f"select count(*) from {table} where principal_id = :pid",
            pid=ctx.principal_id,
        )
    columns = _owner_columns(table) if table in HISTORY_TABLES else ("agent_id",)
    where = " or ".join(f"{column} = :aid" for column in columns)
    return await _count(f"select count(*) from {table} where {where}", aid=ctx.agent_id)


# -- 1. 清单契约 -------------------------------------------------------------------


async def test_every_agent_linked_table_is_classified(require_db: None) -> None:
    async with session_scope() as session:
        rows = (
            await session.execute(
                text(
                    "select table_name, column_name, data_type "
                    "from information_schema.columns where table_schema = current_schema()"
                )
            )
        ).all()
    columns: dict[str, dict[str, str]] = {}
    for table_name, column_name, data_type in rows:
        columns.setdefault(str(table_name), {})[str(column_name)] = str(data_type)

    linked = {
        table
        for table, cols in columns.items()
        if any(c == "agent_id" or c.endswith("_agent_id") for c in cols)
    }
    declared = set(HISTORY_TABLES) | set(OWNED_TABLES) | set(RUNTIME_TABLES)
    unclassified = linked - declared - set(EXEMPT_AGENT_LINK_TABLES)
    assert unclassified == set(), (
        "这些表有 agent 引用列，但不在 shared.agent_purge 清单里（硬删/删号会留下悬空"
        f" agent_id）：{sorted(unclassified)}"
    )

    # 反向：清单里的表必须真实存在，且归属列真实存在
    for name in (*HISTORY_TABLES, *OWNED_TABLES, *AGENT_KEYED_RUNTIME_TABLES):
        assert name in columns, f"{name} 在清理清单里，但真实库没有这张表"
        owner_columns = _owner_columns(name) if name in HISTORY_TABLES else ("agent_id",)
        for column in owner_columns:
            assert column in columns[name], f"{name} 缺归属列 {column}"
    for name in PRINCIPAL_KEYED_TABLES:
        assert name in columns and "principal_id" in columns[name]
    # channel_app.agent_id 是 TEXT 的企微 AgentId，别被当成 UUID agent 引用
    assert columns["channel_app"]["agent_id"] == "text"
    # 例外表确实仍带 agent 列（防止哪天改列后例外变空转）
    for table in ("capital_account", "agent_playbook_link", "channel_app"):
        assert table in linked, f"{table} 已不带 agent 列，可以从例外表移除"


# -- 2. DeleteAgent：硬删清空 / 软删保留 --------------------------------------------


async def test_hard_delete_clears_all_runtime_and_owned_tables(require_db: None) -> None:
    ctx = Ctx()
    await _create_agent(ctx)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_owned(ctx)
    await _seed_channel_refs(ctx)
    try:
        async with session_scope() as session:
            result = await DeleteAgent(
                SqlIdentityRepository(session), SqlAgentPurge(session)
            ).execute(agent_id=ctx.agent_id)

        assert result.mode == "hard"
        for table in (*AGENT_KEYED_RUNTIME_TABLES, *OWNED_TABLES):
            assert await _owner_count(table, ctx) == 0, f"{table} 硬删后仍有残留行"
        # P2-4：非 `*_agent_id*` 列的 channel 引用按 target_id 清掉，别的 agent 不动
        assert (
            await _count(
                "select count(*) from channel_binding "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.agent_id),
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from channel_link_code "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.agent_id),
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from channel_binding "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.other_agent_id),
            )
            == 1
        )
        assert (
            await _count(
                "select count(*) from channel_link_code "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.other_agent_id),
            )
            == 1
        )
        assert (
            await _count("select count(*) from apikey where principal_id = :pid", pid=ctx.principal_id)
            == 0
        )
        assert (
            await _count("select count(*) from agent where id = :aid", aid=ctx.agent_id)
            == 0
        )
        # 历史表在硬删路径必然全 0（inspect 为 0 才会走 hard）
        for table in HISTORY_TABLES:
            assert await _owner_count(table, ctx) == 0, f"{table} 硬删后仍有残留行"
    finally:
        await _cleanup(ctx)


@pytest.mark.parametrize("table_name", NEW_HISTORY_TABLES)
async def test_new_history_table_forces_soft_delete_and_is_retained(
    require_db: None, table_name: str
) -> None:
    ctx = Ctx()
    await _create_agent(ctx)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_history_row(table_name, ctx)
    try:
        async with session_scope() as session:
            result = await DeleteAgent(
                SqlIdentityRepository(session), SqlAgentPurge(session)
            ).execute(agent_id=ctx.agent_id)

        assert result.mode == "soft", f"{table_name} 有行时 DeleteAgent 必须软删"
        assert await _owner_count(table_name, ctx) == 1, f"{table_name} 软删后应保留"
        # 运行时行两条路都清（含新增的 chat_dm_read / news_batch_event）
        assert (
            await _count(
                "select count(*) from wake_policy where agent_id = :aid",
                aid=ctx.agent_id,
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from chat_dm_read where agent_id = :aid",
                aid=ctx.agent_id,
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from news_batch_event where agent_id = :aid",
                aid=ctx.agent_id,
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from agent where id = :aid and deleted_at is not null",
                aid=ctx.agent_id,
            )
            == 1
        )
    finally:
        await _cleanup(ctx)


async def test_soft_delete_also_clears_agent_channel_target_refs(require_db: None) -> None:
    """P2-4：软删两条路都清运行时引用——channel_binding/link_code 指向该 agent 的行也清。"""
    ctx = Ctx()
    await _create_agent(ctx)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_history_row("agent_memory_file", ctx)
    await _seed_channel_refs(ctx)
    try:
        async with session_scope() as session:
            result = await DeleteAgent(
                SqlIdentityRepository(session), SqlAgentPurge(session)
            ).execute(agent_id=ctx.agent_id)

        assert result.mode == "soft"
        assert (
            await _count(
                "select count(*) from channel_binding "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.agent_id),
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from channel_link_code "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.agent_id),
            )
            == 0
        )
        # 对照：别的 agent 的绑定/配对码保留
        assert (
            await _count(
                "select count(*) from channel_binding "
                "where target_kind = 'agent' and target_id = :tid",
                tid=str(ctx.other_agent_id),
            )
            == 1
        )
    finally:
        await _cleanup(ctx)


async def test_inbound_agent_task_row_forces_soft_delete_and_is_retained(
    require_db: None,
) -> None:
    """F6：只有入向行（`to_agent_id=aid`）的 agent_task 也必须把删除分流成软删并保留。

    `HISTORY_OWNER_COLUMNS["agent_task"]` 若退化成 `("from_agent_id",)`，inspect 会
    把它判成无历史 → 硬删，本用例在 mode 断言处变红。
    """
    ctx = Ctx()
    await _create_agent(ctx)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_history_row("agent_task", ctx, direction="inbound")
    try:
        async with session_scope() as session:
            result = await DeleteAgent(
                SqlIdentityRepository(session), SqlAgentPurge(session)
            ).execute(agent_id=ctx.agent_id)

        assert result.mode == "soft"
        assert await _owner_count("agent_task", ctx) == 1
        assert (
            await _count(
                "select count(*) from agent where id = :aid and deleted_at is not null",
                aid=ctx.agent_id,
            )
            == 1
        )
    finally:
        await _cleanup(ctx)


# -- 3. SqlUserPurge：全清单归零、FK 顺序、并发无死锁 --------------------------------


async def test_user_purge_zeroes_all_agent_tables_without_fk_error(
    require_db: None,
) -> None:
    ctx = Ctx()
    await _create_user(ctx)
    await _create_agent(ctx, owner_user_id=ctx.user_id)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_owned(ctx)
    for table_name in NEW_HISTORY_TABLES:
        await _seed_history_row(table_name, ctx)
    await _seed_trading_children(ctx)
    await _seed_channel_refs(ctx)
    await _seed_user_side_data(ctx)
    try:
        async with session_scope() as session:
            await SqlUserPurge(session).purge(ctx.user_id, ctx.user_principal_id)
            await session.commit()

        for table in (*HISTORY_TABLES, *OWNED_TABLES):
            if table in ("role", "playbook"):
                # role/playbook 归 user_id（用户资产），删号清库保持既有口径不动；
                # DeleteAgent 的 OWNED 清单另测（见上）。
                continue
            assert await _owner_count(table, ctx) == 0, f"{table} 删号后仍有残留行"
        for table in (*AGENT_KEYED_RUNTIME_TABLES, *PRINCIPAL_KEYED_TABLES):
            assert await _owner_count(table, ctx) == 0, f"{table} 删号后仍有残留行"
        assert (
            await _count(
                "select count(*) from oms_roll where account_id = :acc", acc=ctx.account_id
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from account_equity_daily where account_id = :acc",
                acc=ctx.account_id,
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from capital_account where id = :acc", acc=ctx.account_id
            )
            == 0
        )
        assert (
            await _count("select count(*) from agent where id = :aid", aid=ctx.agent_id) == 0
        )
        # P2-4：非 agent_id 列引用与删号侧缺口清零
        for label, sql, params in (
            (
                "channel_binding",
                "select count(*) from channel_binding where external_id = any(:exts)",
                {"exts": ctx.channel_external_ids},
            ),
            (
                "channel_link_code",
                "select count(*) from channel_link_code where code = any(:codes)",
                {"codes": ctx.link_codes},
            ),
            (
                "notification",
                "select count(*) from notification where recipient_user_id = :uid",
                {"uid": ctx.user_id},
            ),
            (
                "channel_identity",
                "select count(*) from channel_identity where user_id = :uid",
                {"uid": ctx.user_id},
            ),
            (
                "capital_transfer",
                (
                    "select count(*) from capital_transfer "
                    "where principal_id = :pid or account_id = :acc"
                ),
                {"pid": ctx.principal_id, "acc": ctx.account_id},
            ),
            (
                "chat_room_message(own rooms)",
                "select count(*) from chat_room_message where room_id = any(:rids)",
                {"rids": [ctx.own_room_id]},
            ),
            (
                "chat_room(own rooms)",
                "select count(*) from chat_room where id = any(:rids)",
                {"rids": [ctx.own_room_id]},
            ),
        ):
            assert await _count(sql, **params) == 0, f"{label} 删号后仍有残留行"

        # 他人房间里的消息是房间资产：保留，sender_id/mentions/recalled_by 为历史 id
        assert ctx.other_room_id is not None
        message = (
            await _count(
                "select count(*) from chat_room_message "
                "where room_id = :rid and sender_type = 'agent' and sender_id = :sid "
                "and mentions ? :sid_text and recalled_by = :recalled_by",
                rid=ctx.other_room_id,
                sid=ctx.agent_id,
                sid_text=str(ctx.agent_id),
                recalled_by=f"agent:{ctx.agent_id}",
            )
        )
        assert message == 1, "他人房间里的历史消息应保留（sender_id 为历史 id）"
        assert (
            await _count(
                "select count(*) from chat_room where id = :rid",
                rid=ctx.other_room_id,
            )
            == 1
        )
        assert (
            await _count(
                "select count(*) from user_account where id = :uid", uid=ctx.user_id
            )
            == 0
        )
        assert (
            await _count(
                "select count(*) from principal where id = any(:pids)",
                pids=[ctx.principal_id, ctx.user_principal_id],
            )
            == 0
        )
    finally:
        await _cleanup(ctx)


async def test_user_purge_and_delete_agent_concurrently_do_not_deadlock(
    require_db: None,
) -> None:
    ctx = Ctx()
    await _create_user(ctx)
    await _create_agent(ctx, owner_user_id=ctx.user_id)
    await _create_account(ctx)
    await _create_event(ctx)
    await _seed_runtime(ctx)
    await _seed_history_row("agent_memory_file", ctx)
    try:
        async def _purge() -> None:
            async with session_scope() as session:
                await SqlUserPurge(session).purge(ctx.user_id, ctx.user_principal_id)
                await session.commit()

        async def _delete() -> str:
            async with session_scope() as session:
                try:
                    result = await DeleteAgent(
                        SqlIdentityRepository(session), SqlAgentPurge(session)
                    ).execute(agent_id=ctx.agent_id)
                    return result.mode
                except NotFound:
                    # 清库先赢：agent 行已删，DeleteAgent 返回 404 是预期语义
                    return "gone"

        outcomes = await asyncio.wait_for(
            asyncio.gather(_purge(), _delete(), return_exceptions=True), timeout=15
        )
        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert errors == [], [repr(e) for e in errors]
        assert not any(isinstance(e, DBAPIError) for e in errors)
        assert (
            await _count("select count(*) from agent where id = :aid", aid=ctx.agent_id) == 0
        )
    finally:
        await _cleanup(ctx)
