"""角色 / 打法预设事件订阅（item 137）：并集去重、带出时机、不覆盖、来源标注。

三条被守的口径（`docs/event-catalog.md` §预设订阅）：

1. **预设是并集**：角色（性格口径）+ 打法（动作口径）去重保序；
2. **带出只在空订阅时发生**：已有订阅一律不覆盖，只回 `suggested` 让前端提示；
3. **带出时附 P0 安全底线**：按角色定制不能顺手剪掉 owner 指令 / 熔断 / 亏损上限。

另外守住「预设数据与迁移回填逐字一致」：迁移写在 `alembic/versions`，种子写在
`strategy/infrastructure/seed.py`，两边漂移就是两台库两个口径。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
from collections.abc import Sequence
from typing import Any

import pytest
from sqlalchemy import text

from app.identity.application.preset_subscriptions import (
    SAFETY_FLOOR,
    ApplyRolePresetSubscriptions,
    DescribeAgentPresets,
    classify_sources,
    merge_presets,
    uncovered_presets,
)
from app.shared.events.application.subscription import UpdateAgentSubscription
from app.shared.events.domain.catalog import EVENT_SEVERITY, is_registered
from app.shared.events.domain.models import WakePolicyRecord
from app.shared.kernel.errors import InvalidArgument
from app.strategy.domain.models import build_role, validate_template
from app.strategy.infrastructure.seed import (
    PRESET_PLAYBOOK_SUBSCRIPTIONS,
    PRESET_PLAYBOOKS,
    PRESET_ROLE_SUBSCRIPTIONS,
    PRESET_ROLES,
)
from tests.identity_fixtures import agent_uuid

AGENT_ID = agent_uuid(990001)


class FakeStore:
    """只实现预定订阅用例碰到的两个方法（`EventStorePort` 是 Protocol）。"""

    def __init__(self, policies: Sequence[WakePolicyRecord] = ()) -> None:
        self.policies = {policy.agent_id: policy for policy in policies}
        self.upserts: list[WakePolicyRecord] = []

    async def list_policies(
        self, *, agent_ids: Sequence[int] | None = None
    ) -> list[WakePolicyRecord]:
        if agent_ids is None:
            return list(self.policies.values())
        return [self.policies[i] for i in agent_ids if i in self.policies]

    async def upsert_policy(self, policy: WakePolicyRecord) -> WakePolicyRecord:
        self.policies[policy.agent_id] = policy
        self.upserts.append(policy)
        return policy


class FakePresets:
    def __init__(
        self,
        roles: dict[str, list[str]] | None = None,
        playbooks: dict[int, list[str]] | None = None,
    ) -> None:
        self.roles = roles or {}
        self.playbooks = playbooks or {}

    async def role_presets(self, name: str) -> list[str]:
        return list(self.roles.get(name, []))

    async def playbook_presets(self, playbook_id: int | None) -> list[str]:
        return list(self.playbooks.get(playbook_id or -1, []))


def _policy(**overrides: Any) -> WakePolicyRecord:
    values: dict[str, Any] = {
        "agent_id": AGENT_ID,
        "subscribe_on": ["market.limit_up"],
        "subscribe_where": {"code": "600519"},
        "priority": 1,
        "budget": {"max_wakes_per_day": 50},
    }
    values.update(overrides)
    return WakePolicyRecord(**values)


# ------------------------------------------------------- 纯函数：并集 / 覆盖 / 来源


def test_merge_keeps_role_first_and_dedupes() -> None:
    merged = merge_presets(
        ["market.limit_up", "market.sector_surge"],
        ["market.sector_surge", "trading.order_rejected"],
    )
    assert merged == [
        "market.limit_up",
        "market.sector_surge",
        "trading.order_rejected",
    ]


def test_merge_drops_unknown_patterns() -> None:
    """预设里混进未注册类型（手改数据库、老版本迁移）不能让绑定角色 500。"""
    assert merge_presets(["market.not_a_type", "market.limit_up", "nope"]) == [
        "market.limit_up"
    ]


def test_merge_keeps_domain_wildcard() -> None:
    assert merge_presets(["market.*"]) == ["market.*"]


def test_uncovered_respects_existing_wildcard() -> None:
    preset = ["market.limit_up", "risk.take_profit"]
    assert uncovered_presets(preset, ["market.*"]) == ["risk.take_profit"]
    assert uncovered_presets(preset, ["risk.*"]) == ["market.limit_up"]
    assert uncovered_presets(preset, ["market.*", "risk.*"]) == []


def test_classify_sources_role_wins_over_playbook() -> None:
    sources = classify_sources(
        on=["market.limit_up", "trading.order_filled", "contest.joined"],
        role_presets=["market.limit_up"],
        playbook_presets=["market.limit_up", "trading.order_filled"],
    )
    assert sources == {
        "role": ["market.limit_up"],
        "playbook": ["trading.order_filled"],
        "manual": ["contest.joined"],
    }


# ------------------------------------------------------- 带出时机：空写 / 非空只建议


async def test_empty_subscription_gets_preset_plus_safety_floor() -> None:
    store = FakeStore()
    presets = FakePresets(
        roles={"稳健打板手": ["market.limit_up", "market.sector_surge"]},
        playbooks={3: ["market.zt_pool_final"]},
    )

    result = await ApplyRolePresetSubscriptions(store, presets).execute(
        agent_id=AGENT_ID,
        role="稳健打板手",
        playbook_id=3,
        budget={"max_wakes_per_day": 100},
    )

    assert result["applied"] == [
        "market.limit_up",
        "market.sector_surge",
        "market.zt_pool_final",
        *SAFETY_FLOOR,
        # 不可退订：新建/带出订阅必须带配置变更通知（item 273-S2a）
        "agent.config_changed",
    ]
    assert result["suggested"] == []
    written = store.upserts[-1]
    assert written.subscribe_on == result["applied"]
    assert written.priority == 2
    assert written.budget == {"max_wakes_per_day": 100}
    assert "human.directive" in written.subscribe_on
    assert "system.kill_switch" in written.subscribe_on


async def test_existing_subscription_is_never_overwritten() -> None:
    store = FakeStore([_policy()])
    presets = FakePresets(roles={"稳健打板手": ["market.limit_up", "risk.take_profit"]})

    result = await ApplyRolePresetSubscriptions(store, presets).execute(
        agent_id=AGENT_ID, role="稳健打板手"
    )

    assert result["applied"] == []
    assert result["suggested"] == ["risk.take_profit"]
    assert store.upserts == []
    assert store.policies[AGENT_ID].subscribe_on == ["market.limit_up"]
    assert store.policies[AGENT_ID].priority == 1
    assert store.policies[AGENT_ID].subscribe_where == {"code": "600519"}


async def test_switching_role_keeps_manual_choices_and_only_suggests() -> None:
    store = FakeStore([_policy(subscribe_on=["market.limit_up", "contest.joined"])])
    presets = FakePresets(
        roles={"趋势跟随": ["market.sector_surge", "risk.take_profit"]},
    )

    result = await ApplyRolePresetSubscriptions(store, presets).execute(
        agent_id=AGENT_ID, role="趋势跟随"
    )

    assert result["suggested"] == ["market.sector_surge", "risk.take_profit"]
    assert "contest.joined" in store.policies[AGENT_ID].subscribe_on


async def test_policy_without_events_counts_as_empty() -> None:
    """有策略行但 `on` 为空（早期默认值、人工清空）算「没有订阅」，该带出。"""
    store = FakeStore([_policy(subscribe_on=[])])

    result = await ApplyRolePresetSubscriptions(
        store, FakePresets(roles={"低吸潜伏": ["market.watch_hit"]})
    ).execute(agent_id=AGENT_ID, role="低吸潜伏")

    assert result["applied"][0] == "market.watch_hit"
    assert store.policies[AGENT_ID].priority == 1  # 原有优先级不变
    assert store.policies[AGENT_ID].subscribe_where == {"code": "600519"}


async def test_no_preset_writes_nothing() -> None:
    store = FakeStore()

    result = await ApplyRolePresetSubscriptions(store, FakePresets()).execute(
        agent_id=AGENT_ID, role="自定义角色"
    )

    assert result == {
        "role": "自定义角色",
        "role_preset": [],
        "playbook_preset": [],
        "preset": [],
        "applied": [],
        "suggested": [],
    }
    assert store.upserts == []


async def test_describe_reports_sources_and_suggestions() -> None:
    presets = FakePresets(
        roles={"接力选手": ["market.limit_up", "market.lhb_publish"]},
        playbooks={4: ["market.zt_pool_final"]},
    )

    data = await DescribeAgentPresets(presets).execute(
        role="接力选手",
        playbook_id=4,
        on=["market.limit_up", "contest.joined"],
    )

    assert data["preset"] == [
        "market.limit_up",
        "market.lhb_publish",
        "market.zt_pool_final",
    ]
    assert data["sources"] == {
        "role": ["market.limit_up"],
        "playbook": [],
        "manual": ["contest.joined"],
    }
    assert data["suggested_subscriptions"] == [
        "market.lhb_publish",
        "market.zt_pool_final",
    ]


# ------------------------------------------------------- 预设数据本身的体检


def test_every_preset_pattern_is_a_known_event() -> None:
    for role, patterns in PRESET_ROLE_SUBSCRIPTIONS.items():
        for pattern in patterns:
            assert is_registered(pattern), f"角色 {role} 订阅了未注册事件 {pattern}"
    for key, patterns in PRESET_PLAYBOOK_SUBSCRIPTIONS.items():
        for pattern in patterns:
            assert is_registered(pattern), f"打法 {key} 订阅了未注册事件 {pattern}"


def test_presets_never_use_schedule_events() -> None:
    """item 110：`schedule.*` 没有全局发布点，只有 agent 自己声明 agenda 才有——不进预设。"""
    for patterns in list(PRESET_ROLE_SUBSCRIPTIONS.values()) + list(
        PRESET_PLAYBOOK_SUBSCRIPTIONS.values()
    ):
        assert not [p for p in patterns if p.startswith("schedule.")]


def test_preset_size_stays_small_and_quiet() -> None:
    """宁少勿多：3–6 条；不订阅整个域，否则等于没定制。"""
    for role, patterns in PRESET_ROLE_SUBSCRIPTIONS.items():
        assert 3 <= len(patterns) <= 6, f"{role} 的预设条数 {len(patterns)} 越界"
        assert "*" not in patterns, f"{role} 用了通配，等于全订阅"
    for key, patterns in PRESET_PLAYBOOK_SUBSCRIPTIONS.items():
        assert 2 <= len(patterns) <= 6, f"{key} 的预设条数 {len(patterns)} 越界"
        assert "*" not in patterns, f"{key} 用了通配，等于全订阅"


def test_every_seeded_role_carries_presets() -> None:
    role_names = {role["name"] for role in PRESET_ROLES}
    assert set(PRESET_ROLE_SUBSCRIPTIONS) == role_names
    playbook_keys = {playbook["key"] for playbook in PRESET_PLAYBOOKS}
    assert set(PRESET_PLAYBOOK_SUBSCRIPTIONS) == playbook_keys


def test_migration_backfill_matches_seed() -> None:
    """迁移里的回填数据必须与种子逐字一致，否则「新库」与「升级库」两个口径。"""
    path = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"
    spec = importlib.util.spec_from_file_location(
        "role_preset_subs", path / "20261214_role_preset_subs.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # S2 新增的 3 个非交易角色只走 seed（老库启动期 seed_presets 会补），不进历史迁移；
    # 迁移覆盖的 20 个角色必须逐字一致。
    covered = set(module.PRESET_ROLE_SUBSCRIPTIONS)
    assert module.PRESET_ROLE_SUBSCRIPTIONS == {
        name: events for name, events in PRESET_ROLE_SUBSCRIPTIONS.items() if name in covered
    }
    assert set(PRESET_ROLE_SUBSCRIPTIONS) - covered == {"研报挖掘", "风控调研", "盘后复盘"}
    assert module.PRESET_PLAYBOOK_SUBSCRIPTIONS == PRESET_PLAYBOOK_SUBSCRIPTIONS


def test_preset_priority_is_bounded_by_severity_scale() -> None:
    for patterns in PRESET_ROLE_SUBSCRIPTIONS.values():
        severities = [EVENT_SEVERITY[pattern] for pattern in patterns]
        assert min(severities) >= 1, "预设不该订 P0（P0 由带出时的安全底线统一附加）"


# ------------------------------------------------------- 校验：字段与模板


MANDATE = {
    "max_position_pct": 0.2,
    "max_gross_pct": 1.0,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 5,
}


def test_role_rejects_non_list_presets() -> None:
    with pytest.raises(InvalidArgument):
        build_role(name="x", mandate=MANDATE, preset_subscriptions="market.limit_up")


def test_role_rejects_unknown_event_type() -> None:
    with pytest.raises(InvalidArgument):
        build_role(name="x", mandate=MANDATE, preset_subscriptions=["market.nope"])


def test_role_normalises_presets() -> None:
    role, _ = build_role(
        name="x",
        mandate=MANDATE,
        preset_subscriptions=[" market.limit_up ", "market.limit_up", "", "market.*"],
    )
    assert role.preset_subscriptions == ["market.limit_up", "market.*"]
    assert role.to_payload()["preset_subscriptions"] == ["market.limit_up", "market.*"]


def test_role_payload_keeps_old_keys_and_defaults_presets_empty() -> None:
    """契约只加不改：老键一个不少，新键缺省是空数组（老客户端忽略即可）。"""
    role, _ = build_role(name="x", mandate=MANDATE)
    payload = role.to_payload()
    assert payload["preset_subscriptions"] == []
    for key in (
        "name",
        "mandate",
        "allowed_playbooks",
        "forbidden",
        "style",
        "horizon",
        "brief",
        "tags",
        "source",
        "visibility",
        "status",
        "shared",
    ):
        assert key in payload, f"to_payload 丢了老字段 {key}"


def test_role_api_bodies_accept_preset_subscriptions() -> None:
    """请求体同样只加不改：不传就没有这个键（PATCH 才不会误清空），传空数组能清空。"""
    from app.strategy.api.routes import RoleCreateBody, RoleUpdateBody

    created = RoleCreateBody(name="x", mandate=MANDATE)
    assert created.preset_subscriptions is None
    patched = RoleUpdateBody(preset_subscriptions=[])
    assert patched.model_dump(exclude_unset=True) == {"preset_subscriptions": []}
    untouched = RoleUpdateBody()
    assert "preset_subscriptions" not in untouched.model_dump(exclude_unset=True)


def test_playbook_template_keeps_and_validates_presets() -> None:
    template = validate_template(
        {
            "mode": "daban",
            "sizing_pct": 20,
            "stop_loss_pct": -5,
            "preset_subscriptions": ["market.limit_up", "market.limit_up"],
        }
    )
    assert template["preset_subscriptions"] == ["market.limit_up"]
    with pytest.raises(InvalidArgument):
        validate_template(
            {
                "mode": "daban",
                "sizing_pct": 20,
                "stop_loss_pct": -5,
                "preset_subscriptions": ["market.nope"],
            }
        )


# ------------------------------------------------------- 真库：落盘与「换角色不丢手动订阅」

module_loop = pytest.mark.asyncio(loop_scope="session")

#: 独立 schema：真库往返用例只在里面建表，跑完就删——不碰公共 `alembic_version`
#: 与业务表（别的 worker 可能正跑着另一条迁移分支）。
LIVE_SCHEMA = "test_role_preset_subs"

_SETUP_SQL = [
    (
        "CREATE TABLE role (name varchar(64) PRIMARY KEY, mandate jsonb, "
        "allowed_playbooks jsonb, preset_subscriptions jsonb)"
    ),
    "CREATE TABLE playbook (id serial PRIMARY KEY, key varchar(64) UNIQUE, template jsonb)",
    # 订阅变更会发 `agent.config_changed`（item 273-S2a），落库要一张真 event 表。
    (
        "CREATE TABLE event (id serial PRIMARY KEY, type text NOT NULL, "
        "severity smallint NOT NULL DEFAULT 2, subject_type text NOT NULL, "
        "subject_id text NOT NULL, payload jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "dedupe_key text NOT NULL UNIQUE, origin text NOT NULL, trace_id text NOT NULL, "
        "as_of timestamptz NOT NULL, created_at timestamptz NOT NULL DEFAULT now())"
    ),
    (
        'CREATE TABLE wake_policy (agent_id uuid PRIMARY KEY, "on" jsonb NOT NULL '
        "DEFAULT '[]'::jsonb, \"where\" jsonb NOT NULL DEFAULT '{}'::jsonb, "
        "priority smallint NOT NULL DEFAULT 2, budget jsonb NOT NULL DEFAULT '{}'::jsonb)"
    ),
]


class LiveSchema:
    """真库 + 隔离 schema：连不上库就跳过（与 `tests/conftest.py` 同口径）。"""

    def __init__(self) -> None:
        self.engine: Any = None
        self.session: Any = None

    async def __aenter__(self) -> LiveSchema:  # noqa: PYI034 - 这里只当上下文用，不回 self 类型
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.core.config import settings

        self.engine = create_async_engine(settings.database_url)
        try:
            async with self.engine.begin() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:  # noqa: BLE001 - 任何连库失败都只表示「本机无库」
            await self.engine.dispose()
            pytest.skip(f"需要真库（backend/.env 的 DATABASE_URL）：{exc}")
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {LIVE_SCHEMA} CASCADE"))
            await conn.execute(text(f"CREATE SCHEMA {LIVE_SCHEMA}"))
            await conn.execute(text(f"SET search_path TO {LIVE_SCHEMA}"))
            for statement in _SETUP_SQL:
                await conn.execute(text(statement))
            for name, patterns in PRESET_ROLE_SUBSCRIPTIONS.items():
                if name not in {"稳健打板手", "趋势跟随"}:
                    continue
                await conn.execute(
                    text(
                        "INSERT INTO role (name, mandate, allowed_playbooks, "
                        "preset_subscriptions) VALUES (:name, '{}'::jsonb, '[]'::jsonb, "
                        "CAST(:patterns AS jsonb))"
                    ),
                    {"name": name, "patterns": json.dumps(patterns, ensure_ascii=False)},
                )
            await conn.execute(
                text(
                    "INSERT INTO playbook (key, template) VALUES (:key, CAST(:template AS jsonb))"
                ),
                {
                    "key": "daban",
                    "template": json.dumps(
                        {"preset_subscriptions": PRESET_PLAYBOOK_SUBSCRIPTIONS["daban"]}
                    ),
                },
            )
        self.session = AsyncSession(self.engine)
        await self.session.execute(text(f"SET search_path TO {LIVE_SCHEMA}"))
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.session.close()
        async with self.engine.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {LIVE_SCHEMA} CASCADE"))
        await self.engine.dispose()


@module_loop
async def test_seeded_presets_visible_through_catalog() -> None:
    """identity 的只读投影能从真表读到角色与打法的预设（含「没配=空」）。"""
    from app.identity.infrastructure.role_catalog import SqlRoleCatalog

    async with LiveSchema() as live:
        catalog = SqlRoleCatalog(live.session)
        assert await catalog.role_presets("稳健打板手") == PRESET_ROLE_SUBSCRIPTIONS["稳健打板手"]
        assert await catalog.playbook_presets(1) == PRESET_PLAYBOOK_SUBSCRIPTIONS["daban"]
        assert await catalog.role_presets("我自己建的") == []
        assert await catalog.role_presets("不存在的角色") == []
        assert await catalog.playbook_presets(None) == []
        assert await catalog.playbook_presets(9999) == []


@module_loop
async def test_binding_then_switching_role_writes_then_stops() -> None:
    """空订阅绑定 → 落盘；手动加一条；换角色 → 不覆盖、只建议。"""
    from app.identity.infrastructure.role_catalog import SqlRoleCatalog
    from app.shared.events.infrastructure.sql_store import SqlEventStore

    async with LiveSchema() as live:
        store = SqlEventStore(live.session)
        first = await ApplyRolePresetSubscriptions(
            store, SqlRoleCatalog(live.session)
        ).execute(agent_id=AGENT_ID, role="稳健打板手")
        await live.session.commit()

        persisted = await store.list_policies(agent_ids=[AGENT_ID])
        assert persisted and persisted[0].subscribe_on == first["applied"]
        assert persisted[0].subscribe_on[: len(first["preset"])] == first["preset"]
        assert set(SAFETY_FLOOR) <= set(persisted[0].subscribe_on)

        # 用户手动加一条与角色无关的订阅
        await UpdateAgentSubscription(store).execute(
            agent_id=AGENT_ID,
            on=[*persisted[0].subscribe_on, "contest.joined"],
            partial=True,
        )
        await live.session.commit()

        second = await ApplyRolePresetSubscriptions(
            store, SqlRoleCatalog(live.session)
        ).execute(agent_id=AGENT_ID, role="趋势跟随")
        await live.session.commit()

        assert second["applied"] == [], "非空订阅不许被覆盖"
        assert second["suggested"], "换到不同角色应给出未覆盖的建议"
        after = (await store.list_policies(agent_ids=[AGENT_ID]))[0]
        assert "contest.joined" in after.subscribe_on, "手动订阅不许被换角色抹掉"
