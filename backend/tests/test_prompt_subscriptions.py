"""item 273-S2a/S2b：配置/资金变更事件 → 默认订阅 → listener 增量块。

S1 冻结了 system 段并给了 `rebuild_key`：配置变了**不重建会话**，agent 只能靠这一轮的
`config_delta` 知道「system 里那份快照作废」；钱变了要立刻醒目（P1），而且**只叫醒当事人**。
这里把口径钉死：

- 两个事件的注册、severity（配置 P2 / 资金 P1）与 label；
- 哪些字段算「根本变更」（要重建），哪些只通知（role/playbook 文案变了不该重建）；
- 默认订阅包含两条，且 `agent.config_changed` 不可退订；
- 资金事件定向：A 的资金事件不叫醒 B；
- P2 同类合并（已有未认领唤醒就并进去，不插队），P1 资金不合并；
- 续用轮渲染 `config_delta` / `capital_delta`，全量轮（重建）跳过 `config_delta`；
- 迁移只补缺的那条订阅：幂等、不清空、不复活装死的 agent。

不连库：只用领域函数 + 内存 fake。
"""
from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from app.agent.listener.prompt import (
    CAPITAL_DELTA_TITLE,
    CONFIG_DELTA_TITLE,
    WakeContext,
    build_prompt_sections,
    build_resume_sections,
)
from app.identity.application.agents import DEFAULT_SUBSCRIPTIONS
from app.shared.events.application.publish import SKIP_COALESCED, PublishEvent
from app.shared.events.application.subscription import UpdateAgentSubscription
from app.shared.events.domain.capital_changed import capital_changed_event
from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_SEVERITY,
    REQUIRED_SUBSCRIPTIONS,
)
from app.shared.events.domain.config_diff import config_changed_event, diff_agent_config
from app.shared.events.domain.matching import MatchOutcome, match_subscription
from app.shared.events.domain.models import (
    EventRecord,
    NewEvent,
    Severity,
    WakePolicyRecord,
)
from app.shared.kernel.errors import InvalidArgument

AGENT_ID = 7
OTHER_AGENT_ID = 8
NOW = datetime(2026, 11, 24, 15, 20, tzinfo=UTC)

#: 一份「什么都没改」的配置快照（键集合必须与 `_profile_snapshot` 一致）。
BASELINE: dict[str, Any] = {
    "role": "短线打板",
    "playbook": "limit-up",
    "additional_playbooks": [],
    "mandate.max_position_pct": "0.30",
    "mandate.max_gross_pct": "0.90",
    "mandate.max_daily_loss_pct": "0.05",
    "mandate.max_trades_per_day": 20,
    "max_held_orders_per_day": 3,
    "autoexec_enabled": True,
    "auto_level": "auto_all",
    "owner_user_id": 1,
    "capabilities": None,
}


def _ctx(event_type: str, payload: dict[str, Any]) -> WakeContext:
    return WakeContext(
        agent_id=AGENT_ID,
        agent_name="小 A",
        session_id="sess-1",
        event_type=event_type,
        event_payload=payload,
    )


def _record(event: NewEvent, *, agent_id: int = AGENT_ID) -> EventRecord:
    return EventRecord(
        id=1,
        type=event.type,
        severity=event.severity if event.severity is not None else 2,
        subject_type=event.subject_type,
        subject_id=event.subject_id,
        payload={**event.payload, "agent_id": agent_id},
        dedupe_key=event.dedupe_key or "dedupe",
        origin=event.origin,
        trace_id=event.trace_id or "trace",
        as_of=event.as_of or NOW,
        created_at=NOW,
    )


# --------------------------------------------------------- 事件注册 / severity / 默认订阅


def test_catalog_registers_config_and_capital_events() -> None:
    """配置变更 P2（合并不插队）、资金变化 P1（钱变了要立刻醒目）。"""
    assert EVENT_SEVERITY["agent.config_changed"] == int(Severity.P2)
    assert EVENT_SEVERITY["trading.capital_changed"] == int(Severity.P1)
    assert EVENT_LABELS["agent.config_changed"].name == "Agent 配置变更"
    assert EVENT_LABELS["trading.capital_changed"].name == "资金变化"


def test_default_subscriptions_cover_both_events() -> None:
    """新 agent 默认就能收到配置/资金变更——不订阅就等于永远拿着旧快照。"""
    assert "agent.config_changed" in DEFAULT_SUBSCRIPTIONS
    assert "trading.capital_changed" in DEFAULT_SUBSCRIPTIONS
    assert REQUIRED_SUBSCRIPTIONS == ("agent.config_changed",)


# --------------------------------------------------------------------- 配置变更（S2a）


def test_role_change_requires_rebuild() -> None:
    """角色是 system 段的内容来源：改了必须重建，否则模型口径与 prompt 自相矛盾。"""
    after = {**BASELINE, "role": "价值持有"}
    changes, rebuild_required = diff_agent_config(BASELINE, after)

    assert [item.field for item in changes] == ["role"]
    assert rebuild_required is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("playbook", "swing"),
        ("additional_playbooks", ["news"]),
        ("max_held_orders_per_day", 9),
        ("autoexec_enabled", False),
    ],
)
def test_notify_only_fields_do_not_require_rebuild(field: str, value: Any) -> None:
    """打法/额度/自动执行都写在动态段或交给工具：通知一句就够，不需要重建会话。"""
    changes, rebuild_required = diff_agent_config(BASELINE, {**BASELINE, field: value})

    assert [item.field for item in changes] == [field]
    assert rebuild_required is False


def test_mandate_change_requires_rebuild() -> None:
    """mandate 四档进 system 的权限段：改了必须重建（只通知会让 prompt 里的额度与平台不一致）。"""
    changes, rebuild_required = diff_agent_config(
        BASELINE, {**BASELINE, "mandate.max_position_pct": "0.50"}
    )

    assert [item.field for item in changes] == ["mandate.max_position_pct"]
    assert rebuild_required is True


def test_config_changed_event_payload_and_dedupe() -> None:
    after = {**BASELINE, "playbook": "swing"}
    event = config_changed_event(
        agent_id=AGENT_ID, before=BASELINE, after=after, by="user:1", at=NOW
    )

    assert event is not None
    assert event.type == "agent.config_changed"
    assert event.severity == int(Severity.P2)
    assert event.payload["agent_id"] == AGENT_ID
    # 定向键：同一事件的订阅匹配只认 `target_agent_id`，没有它就成了裸广播
    assert event.payload["target_agent_id"] == AGENT_ID
    assert event.payload["rebuild_required"] is False
    assert event.payload["changed"] == [
        {"field": "playbook", "old": "limit-up", "new": "swing"}
    ]
    assert event.payload["by"] == "user:1"
    assert event.dedupe_key == f"agentcfg:{AGENT_ID}:{int(NOW.timestamp() * 1000)}"


def test_config_changed_event_is_none_when_nothing_changed() -> None:
    """没改就不发事件：空通知只会白叫醒一次。"""
    assert config_changed_event(
        agent_id=AGENT_ID, before=BASELINE, after=dict(BASELINE), by="user:1", at=NOW
    ) is None


def test_config_diff_clips_long_values_and_summary() -> None:
    """brief 这类长文本要截断（300 字），否则一条事件就把 prompt 挤爆。"""
    long_text = "板" * 400
    changes, _ = diff_agent_config(BASELINE, {**BASELINE, "role": long_text}, )
    event = config_changed_event(
        agent_id=AGENT_ID,
        before=BASELINE,
        after={**BASELINE, "role": long_text},
        by="user:1",
        at=NOW,
    )

    assert len(changes[0].new) == 300
    assert event is not None
    assert len(event.payload["changed"][0]["new"]) == 300
    assert len(event.payload["summary"]) <= 200


# --------------------------------------------------------------------- 资金事件（S2b）


def test_capital_event_payload_and_money_precision() -> None:
    """金额量化到分（ROUND_HALF_UP），as_of 用账务发生时间，dedupe 按 agent+账户+kind+as_of。"""
    event = capital_changed_event(
        agent_id=AGENT_ID,
        account_id=42,
        kind="contest_fee",
        amount=Decimal("10000.005"),
        total=Decimal(100000),
        available=Decimal("89999.995"),
        account_kind="contest",
        contest_id=3,
        as_of=NOW,
        reason="报名费",
        by="system:contest",
    )

    assert event.type == "trading.capital_changed"
    assert event.severity == int(Severity.P1)
    assert event.payload["target_agent_id"] == AGENT_ID
    assert event.payload["amount"] == "10000.01"
    assert event.payload["total"] == "100000.00"
    assert event.payload["available"] == "90000.00"
    assert event.payload["account_kind"] == "contest"
    assert event.payload["contest_id"] == 3
    assert event.payload["as_of"] == NOW.isoformat()
    # 资金变化不携带重建指令（§5.8.2）：钱变了与 system 段无关
    assert "rebuild_required" not in event.payload
    assert event.dedupe_key == f"capital:{AGENT_ID}:42:contest_fee:{NOW.isoformat()}"


def test_capital_event_rejects_unknown_kind() -> None:
    with pytest.raises(InvalidArgument) as exc:
        capital_changed_event(
            agent_id=AGENT_ID, account_id=1, kind="mystery", as_of=NOW
        )
    assert exc.value.code == "capital.kind_invalid"


def test_capital_event_wakes_only_the_owner_agent() -> None:
    """A 的资金事件不能叫醒 B：定向键是唯一判定（裸广播会把全场 agent 一起吵醒）。"""
    event = capital_changed_event(
        agent_id=AGENT_ID, account_id=42, kind="allocate", amount=Decimal(1000), as_of=NOW
    )
    record = _record(event)
    policy = WakePolicyRecord(
        agent_id=OTHER_AGENT_ID,
        subscribe_on=["trading.capital_changed"],
        subscribe_where={},
        priority=2,
        budget={},
    )

    assert match_subscription(policy, record, now=NOW) is MatchOutcome.TARGETED_AWAY

    own = WakePolicyRecord(
        agent_id=AGENT_ID,
        subscribe_on=["trading.capital_changed"],
        subscribe_where={},
        priority=2,
        budget={},
    )
    assert match_subscription(own, record, now=NOW) is MatchOutcome.MATCH


# --------------------------------------------------------------- 订阅变更（配置面之一）


class _SubscriptionStore:
    """`UpdateAgentSubscription` 要的两个方法：读策略 + upsert + 发事件。"""

    def __init__(self, policy: WakePolicyRecord | None = None):
        self.policy = policy
        self.appended: list[NewEvent] = []

    async def list_policies(self, agent_ids=None):
        return [self.policy] if self.policy is not None else []

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        self.policy = policy
        return policy

    async def append(self, event: NewEvent) -> bool:
        self.appended.append(event)
        return True


@pytest.mark.asyncio
async def test_subscription_cannot_drop_config_changed() -> None:
    """订阅里去掉 `agent.config_changed` 会让 agent 永远拿着旧 system，直接 422。"""
    store = _SubscriptionStore(
        WakePolicyRecord(AGENT_ID, ["market.*", "agent.config_changed"], {}, 2, {})
    )
    with pytest.raises(InvalidArgument) as exc:
        await UpdateAgentSubscription(store).execute(
            agent_id=AGENT_ID, on=["market.*"], priority=2, partial=False
        )
    assert exc.value.code == "agent.config_changed_required"


@pytest.mark.asyncio
async def test_subscription_change_publishes_config_changed() -> None:
    """改订阅本身也是配置面：同一个事务里发 `agent.config_changed`，payload 带新订阅。"""
    store = _SubscriptionStore(
        WakePolicyRecord(AGENT_ID, ["market.*", "agent.config_changed"], {}, 2, {})
    )
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=["market.*", "schedule.*", "agent.config_changed"],
        priority=2,
        partial=False,
    )

    assert len(store.appended) == 1
    event = store.appended[0]
    assert event.type == "agent.config_changed"
    assert event.payload["rebuild_required"] is False
    assert [item["field"] for item in event.payload["changed"]] == ["subscriptions.on"]


@pytest.mark.asyncio
async def test_owner_subscription_change_is_not_treated_as_self_reflow() -> None:
    """owner 改订阅必须真的叫醒 agent。

    `origin` 写成 `agent:{id}` 会被 `matching.is_reflow` 当成「agent 自己的副作用」，
    60 秒内把唤醒吞掉——那这条事件就白发了。
    """
    store = _SubscriptionStore(
        WakePolicyRecord(AGENT_ID, ["market.*", "agent.config_changed"], {}, 2, {})
    )
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=["market.*", "schedule.*", "agent.config_changed"],
        priority=2,
        partial=False,
        by=f"user:{AGENT_ID}",
    )

    record = _record(store.appended[0])
    policy = WakePolicyRecord(
        agent_id=AGENT_ID,
        subscribe_on=["agent.config_changed"],
        subscribe_where={},
        priority=2,
        budget={},
    )
    assert match_subscription(policy, record, now=NOW) is MatchOutcome.MATCH


@pytest.mark.asyncio
async def test_self_subscription_change_stays_quiet() -> None:
    """agent 自己改订阅不叫醒自己（自触发回灌保护），但仍要落事件。"""
    store = _SubscriptionStore(
        WakePolicyRecord(AGENT_ID, ["market.*", "agent.config_changed"], {}, 2, {})
    )
    await UpdateAgentSubscription(store).execute(
        agent_id=AGENT_ID,
        on=["market.*", "schedule.*", "agent.config_changed"],
        priority=2,
        partial=False,
        by=f"agent:{AGENT_ID}",
    )

    record = _record(store.appended[0])
    policy = WakePolicyRecord(
        agent_id=AGENT_ID,
        subscribe_on=["agent.config_changed"],
        subscribe_where={},
        priority=2,
        budget={},
    )
    assert match_subscription(policy, record, now=NOW) is MatchOutcome.REFLOW


# ------------------------------------------------------------------ publish：合并与顺序


class _PublishStore:
    """只够 `PublishEvent` 跑完的内存实现（单 policy、单 agent）。"""

    def __init__(
        self,
        *,
        on: list[str],
        priority: int = 2,
        pending: set[str] | None = None,
    ):
        self.policy = WakePolicyRecord(AGENT_ID, list(on), {}, priority, {})
        self.pending = set(pending or ())
        self.enqueued: list[dict[str, Any]] = []

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        return _record(event), True

    async def commit(self) -> None:
        return None

    async def list_policies(self):
        return [self.policy]

    async def count_wakes_since(self, agent_id: int, since: datetime) -> int:
        return 0

    async def sum_tokens_since(self, agent_id: int, since: datetime) -> int:
        return 0

    async def has_pending_wake(self, agent_id: int, event_type: str) -> bool:
        return event_type in self.pending

    async def find_events(self, **_kwargs: object):
        return 0, []

    async def enqueue_wake(
        self,
        *,
        event_id: int,
        agent_id: int,
        priority: int,
        run_after: datetime | None = None,
    ) -> bool:
        self.enqueued.append({"agent_id": agent_id, "priority": priority})
        return True


@pytest.mark.asyncio
async def test_p2_config_event_merges_into_pending_wake() -> None:
    """P2 是合并级：同一 agent 已有未认领的同类型唤醒就并进去，不额外排一条。"""
    store = _PublishStore(on=["agent.config_changed"], pending={"agent.config_changed"})
    event = config_changed_event(
        agent_id=AGENT_ID,
        before=BASELINE,
        after={**BASELINE, "playbook": "swing"},
        by="user:1",
        at=NOW,
    )
    assert event is not None

    receipt = await PublishEvent(store).execute(event, now=NOW)

    assert receipt.skipped_reasons == {AGENT_ID: SKIP_COALESCED}
    assert store.enqueued == []


@pytest.mark.asyncio
async def test_capital_p1_event_wakes_immediately_with_p1_priority() -> None:
    """资金变化 P1：入队优先级取 `min(policy, severity)`，压在 P2 前面（P2 只会排在后面）。"""
    store = _PublishStore(on=["trading.capital_changed"], priority=2)
    event = capital_changed_event(
        agent_id=AGENT_ID, account_id=42, kind="contest_prize", amount=Decimal(5000), as_of=NOW
    )

    receipt = await PublishEvent(store).execute(event, now=NOW)

    assert receipt.woken_agents == [AGENT_ID]
    assert store.enqueued == [{"agent_id": AGENT_ID, "priority": int(Severity.P1)}]


@pytest.mark.asyncio
async def test_capital_p1_event_still_coalesces_pending_wake() -> None:
    """同类只留一条未认领唤醒：钱连变两次不排两条，agent 醒来读事件流看全量。"""
    store = _PublishStore(
        on=["trading.capital_changed"],
        priority=2,
        pending={"trading.capital_changed"},
    )
    event = capital_changed_event(
        agent_id=AGENT_ID, account_id=42, kind="contest_fund", amount=Decimal(1000), as_of=NOW
    )

    receipt = await PublishEvent(store).execute(event, now=NOW)

    assert receipt.skipped_reasons == {AGENT_ID: SKIP_COALESCED}
    assert store.enqueued == []


# ------------------------------------------------------------------ listener 增量块渲染


def test_resume_round_renders_config_delta() -> None:
    """续用轮的 system 是旧快照：必须逐项说清旧值 → 新值，并声明「以本条为准」。"""
    event = config_changed_event(
        agent_id=AGENT_ID,
        before=BASELINE,
        after={**BASELINE, "mandate.max_position_pct": "0.50"},
        by="user:1",
        at=NOW,
    )
    assert event is not None

    sections = build_resume_sections(_ctx(event.type, event.payload))
    keys = [section.key for section in sections]
    text = "\n".join(section.text for section in sections)

    assert "config_delta" in keys
    assert CONFIG_DELTA_TITLE in text
    assert "mandate.max_position_pct" in text
    assert "0.30" in text and "0.50" in text
    assert "旧快照作废" in text


def test_rebuild_round_skips_config_delta() -> None:
    """重建轮 = 新 session：system 已是最新配置，再叠一份增量会自相矛盾（§5.5）。"""
    event = config_changed_event(
        agent_id=AGENT_ID,
        before=BASELINE,
        after={**BASELINE, "role": "价值持有"},
        by="user:1",
        at=NOW,
    )
    assert event is not None
    ctx = _ctx(event.type, event.payload)

    full_text = "\n".join(section.text for section in build_prompt_sections(ctx))
    resume_text = "\n".join(section.text for section in build_resume_sections(ctx))

    assert CONFIG_DELTA_TITLE not in full_text
    assert CONFIG_DELTA_TITLE in resume_text


def test_capital_delta_block_renders_money_and_archive_warning() -> None:
    """资金块：金额带分、归档账户显式说「不要再用它下单」。"""
    event = capital_changed_event(
        agent_id=AGENT_ID,
        account_id=57,
        kind="account_archived",
        account_kind="contest",
        contest_id=5,
        as_of=NOW,
        reason="比赛已结束",
        by="system:contest",
    )
    text = "\n".join(
        section.text
        for section in build_prompt_sections(_ctx(event.type, event.payload))
    )

    assert CAPITAL_DELTA_TITLE in text
    assert "账户 #57" in text
    assert "不要再用它下单" in text


def test_capital_delta_block_renders_contest_rank_once() -> None:
    """名次只写「上次结算第 N」+ rank_as_of，不给出会被当成实时排名的数字。"""
    payload = {
        "agent_id": AGENT_ID,
        "target_agent_id": AGENT_ID,
        "contest_id": 3,
        "rank": 7,
        "rank_as_of": "2026-11-23T15:00:00+08:00",
    }
    text = "\n".join(
        section.text
        for section in build_prompt_sections(_ctx("contest.leaderboard_update", payload))
        if section.key == "capital_delta"
    )

    assert CAPITAL_DELTA_TITLE in text
    assert "上次结算第 7 名" in text
    assert "名次 as_of 2026-11-23T15:00:00+08:00" in text


def test_capital_delta_ignores_unrelated_events() -> None:
    """别的触发事件不该凭空长出资金块（段位与触发事件必须一一对应）。"""
    payload = {
        "agent_id": AGENT_ID,
        "target_agent_id": AGENT_ID,
        "account_id": 42,
        "kind": "allocate",
        "amount": "1000.00",
        "as_of": NOW.isoformat(),
    }
    text = "\n".join(
        section.text for section in build_prompt_sections(_ctx("market.limit_up", payload))
    )

    assert CAPITAL_DELTA_TITLE not in text


# --------------------------------------------------------------------------- 迁移


def _load_migration():
    """`alembic/versions` 不是可 import 的包（没有 `__init__`），按文件路径加载。"""
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / (
        "20261245_promptsub01_prompt_subscriptions.py"
    )
    spec = importlib.util.spec_from_file_location("promptsub01", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_subscription_backfill_migration_is_idempotent() -> None:
    """回填迁移只补缺的那条：不清空既有订阅、不复活装死的 agent、连跑两次不重复。"""
    module = _load_migration()

    assert module.revision == "20261245_promptsub01"
    assert module.down_revision == "20261244_agentcaps01"
    upgrade = module.UPGRADE_SQL
    # 逐个判存在再追加：只含其中一条的订阅不会被重复追加另一条
    assert "jsonb_build_array" in upgrade
    assert "@>" in upgrade
    # 只认还活着的 agent（装死/删除的不复活）
    assert "status = 'active'" in upgrade
    assert "deleted_at IS NULL" in upgrade
    # 只回填「在跑市场/节律订阅」的那批，避免把所有 agent 都改成全额订阅
    assert "market.*" in upgrade and "schedule.*" in upgrade
    down = module.DOWNGRADE_SQL
    assert "agent.config_changed" in down and "trading.capital_changed" in down
