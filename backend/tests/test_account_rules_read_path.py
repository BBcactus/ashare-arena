"""账户级配置读路径（item 275-S4）：`/agent/me` 账户优先 + 绑定打法硬校验。

不连库：`session_scope`、`SqlRoleCatalog`、`SqlAgentAccountRules` 与 presence/闸门
全部用假对象替换，只验优先级与拒单口径（设计 `account-level-config.md` §7.1）：

- 账户规则 > `agent.mandate` > role profile（打法/禁买账户空时回退 role）；
- 板块账户未配 → `["main"]`（fail-closed），不回退「全放开」；
- 打法绑定：默认账户白名单非空且 key 不在其中 → `risk.mandate.playbook`；
  无账户 / 空白名单 / 没注入端口 → 跳过（老数据不阻断）。
"""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
from decimal import Decimal

import pytest

from app.identity.api import routes
from app.identity.application import prompt_identity
from app.identity.application.agents import UpdateAgentProfile
from app.identity.domain.models import (
    Agent,
    AgentIdentity,
    AgentStatus,
    AutoLevel,
    Mandate,
    Principal,
    PrincipalKind,
)
from app.identity.domain.ports import AccountRulesSnapshot, PlaybookRef
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Forbidden

AGENT_ID = 7


def _agent(**overrides) -> Agent:
    base = {
        "id": AGENT_ID,
        "principal_id": 11,
        "name": "研报机",
        "role": "稳健打板手",
        "mandate": Mandate(
            max_position_pct=Decimal("0.20"),
            max_gross_pct=Decimal("0.60"),
            max_daily_loss_pct=Decimal("0.03"),
            max_trades_per_day=8,
        ),
        "status": AgentStatus.ACTIVE,
        "auto_level": AutoLevel.L2,
        "autoexec_enabled": True,
        "memory_namespace": "agent-7",
        "owner_user_id": 3,
        "playbook_id": 1,
        "additional_playbook_ids": (),
    }
    base.update(overrides)
    return Agent(**base)


def _identity(agent: Agent | None = None) -> AgentIdentity:
    return AgentIdentity(
        principal=Principal(id=11, kind=PrincipalKind.AGENT, display_name="研报机"),
        agent=agent or _agent(),
        api_key_id=99,
        user_id=None,
    )


class FakeCatalog:
    """`RoleCatalogPort` 子集：只实现 me() 与新校验用得到的方法。"""

    def __init__(self, profile: dict | None = None) -> None:
        self.profile = profile or {}
        self.keys = {1: "dragon_head", 2: "low_absorb", 3: "news_chase"}

    async def visible_playbooks(
        self, playbook_ids, *, viewer_user_id, viewer_is_admin=False
    ):
        return {
            int(pid): PlaybookRef(int(pid), self.keys[int(pid)])
            for pid in playbook_ids
            if int(pid) in self.keys
        }

    async def role_gate(self, name):
        return None

    async def role_profile(self, name):
        return self.profile

    async def playbook_exists(self, playbook_id):
        return int(playbook_id) in self.keys

    async def playbook_keys(self, playbook_ids):
        return {int(pid): self.keys[int(pid)] for pid in playbook_ids if int(pid) in self.keys}

    async def allowed_playbooks(self, name):
        return ()


class FakeAccountRules:
    def __init__(
        self,
        snapshot: AccountRulesSnapshot | None = None,
        *,
        snapshots: list[AccountRulesSnapshot] | None = None,
    ) -> None:
        """`snapshot` = 默认户单户；`snapshots` = 多户（默认户排第一）。"""
        self.snapshots = (
            list(snapshots)
            if snapshots is not None
            else ([snapshot] if snapshot is not None else [])
        )
        self.calls: list[int] = []

    async def default_account_rules(self, agent_id: int):
        self.calls.append(agent_id)
        return self.snapshots[0] if self.snapshots else None

    async def bound_account_rules(self, agent_id: int):
        self.calls.append(agent_id)
        return list(self.snapshots)


def _snapshot(**overrides) -> AccountRulesSnapshot:
    base = {
        "account_id": 9,
        "mandate": {
            "max_position_pct": 0.05,
            "max_gross_pct": 0.3,
            "max_daily_loss_pct": 0.01,
            "max_trades_per_day": 2,
        },
        "allowed_boards": ("main", "gem"),
        "allowed_playbooks": ("dragon_head",),
        "forbidden": ("average_down",),
    }
    base.update(overrides)
    return AccountRulesSnapshot(**base)


@contextlib.asynccontextmanager
async def _fake_scope():
    yield None


async def _me(monkeypatch, *, snapshot: AccountRulesSnapshot | None, profile: dict):
    """直接调路由函数，替换掉所有 IO。"""
    monkeypatch.setattr(routes, "session_scope", _fake_scope)
    monkeypatch.setattr(prompt_identity, "SqlRoleCatalog", lambda session: FakeCatalog(profile))
    monkeypatch.setattr(
        prompt_identity, "SqlAgentAccountRules", lambda session: FakeAccountRules(snapshot)
    )
    monkeypatch.setattr(
        prompt_identity,
        "presence_map",
        lambda repo, ids: _presence(ids[0]),
    )
    monkeypatch.setattr(prompt_identity, "is_local_tools_allowed", _always(True))
    monkeypatch.setattr(prompt_identity, "is_web_allowed", _always(False))
    monkeypatch.setattr(prompt_identity, "get_permission_mode", _always(None))
    return (await routes.me(_identity()))["data"]


async def _presence(agent_id: int) -> dict:
    return {
        agent_id: {
            "online": True,
            "last_seen_at": None,
            "skill_version": None,
            "skill_outdated": False,
            "latest_skill_version": None,
        }
    }


def _always(value):
    async def _call(*args, **kwargs):
        return value

    return _call


async def test_me_prefers_default_account_rules(monkeypatch) -> None:
    payload = await _me(
        monkeypatch,
        snapshot=_snapshot(),
        profile={"allowed_playbooks": ["role_play"], "forbidden": ["role_forbidden"]},
    )

    assert payload["mandate"] == {
        "max_position_pct": 0.05,
        "max_gross_pct": 0.3,
        "max_daily_loss_pct": 0.01,
        "max_trades_per_day": 2,
    }
    assert payload["allowed_playbooks"] == ["dragon_head"]
    assert payload["forbidden"] == ["average_down"]
    assert payload["allowed_boards"] == ["main", "gem"]


async def test_me_falls_back_to_agent_when_no_account(monkeypatch) -> None:
    payload = await _me(
        monkeypatch,
        snapshot=None,
        profile={"allowed_playbooks": ["role_play"], "forbidden": ["role_forbidden"]},
    )

    assert payload["mandate"] == {
        "max_position_pct": 0.2,
        "max_gross_pct": 0.6,
        "max_daily_loss_pct": 0.03,
        "max_trades_per_day": 8,
    }
    # 账户未绑定：打法/禁买回退 role profile，板块 fail-closed 只给主板。
    assert payload["allowed_playbooks"] == ["role_play"]
    assert payload["forbidden"] == ["role_forbidden"]
    assert payload["allowed_boards"] == ["main"]


async def test_me_account_empty_playbook_falls_back_to_role_but_keeps_boards(
    monkeypatch,
) -> None:
    payload = await _me(
        monkeypatch,
        snapshot=_snapshot(
            allowed_boards=("star",), allowed_playbooks=(), forbidden=()
        ),
        profile={"allowed_playbooks": ["role_play"], "forbidden": ["role_forbidden"]},
    )

    assert payload["allowed_playbooks"] == ["role_play"]
    assert payload["forbidden"] == ["role_forbidden"]
    # 板块绝不回退「全放开」：账户明确只开科创就只给科创。
    assert payload["allowed_boards"] == ["star"]


@dataclass
class RecordingRepo:
    agent: Agent
    updates: list[dict] | None = None
    emitted: list[NewEvent] = field(default_factory=list)

    async def get_agent(self, agent_id: int):
        return self.agent if agent_id == self.agent.id else None

    async def update_agent_profile(self, agent_id: int, **fields):
        self.updates = getattr(self, "updates", None) or []
        self.updates.append(fields)
        return self.agent

    async def replace_additional_playbooks(self, agent_id: int, playbook_ids):
        self.additional = list(playbook_ids)

    async def emit(self, event: NewEvent) -> bool:
        """派发口径的桩（item 288 片2）：真实现走 `PublishEvent`，这里只记录。"""
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        pass


async def _update_playbook(
    *,
    snapshot: AccountRulesSnapshot | None = None,
    snapshots: list[AccountRulesSnapshot] | None = None,
    playbook_id: int | None = None,
    additional: list[int] | None = None,
):
    repo = RecordingRepo(_agent())
    use = UpdateAgentProfile(
        repo,
        FakeCatalog(),
        FakeAccountRules(snapshot, snapshots=snapshots),  # type: ignore[arg-type]
    )
    return await use.execute(
        agent_id=AGENT_ID,
        playbook_id=playbook_id,
        additional_playbook_ids=additional,
        viewer_user_id=3,
    )


async def test_binding_rejects_playbook_outside_account_whitelist() -> None:
    with pytest.raises(Forbidden) as exc:
        await _update_playbook(snapshot=_snapshot(), playbook_id=2)

    assert exc.value.code == "risk.mandate.playbook"
    assert exc.value.detail["playbook"] == "low_absorb"
    assert exc.value.detail["allowed_playbooks"] == ["dragon_head"]


async def test_binding_rejects_additional_playbook_outside_whitelist() -> None:
    with pytest.raises(Forbidden) as exc:
        await _update_playbook(snapshot=_snapshot(), additional=[1, 3])

    assert exc.value.code == "risk.mandate.playbook"
    assert exc.value.detail["playbook"] == "news_chase"


async def test_binding_allows_whitelisted_playbook() -> None:
    outcome = await _update_playbook(snapshot=_snapshot(), playbook_id=1)
    assert outcome.agent.id == AGENT_ID


async def test_binding_skips_check_without_account_or_empty_whitelist() -> None:
    assert (await _update_playbook(snapshot=None, playbook_id=2)).agent.id == AGENT_ID
    empty = _snapshot(allowed_playbooks=())
    assert (await _update_playbook(snapshot=empty, playbook_id=2)).agent.id == AGENT_ID


# ---------------------------------------------------------------- 多户（D3）


async def test_binding_checks_every_fallback_account_not_just_default() -> None:
    """多户：默认户放行、另一个跟随账户不放行 → 按跟随账户拒。

    旧实现只读默认户，这里会误放；改口后逐户校验，detail 里带出是哪一户。
    """
    default = _snapshot(account_id=9, allowed_playbooks=("low_absorb",))
    fallback = _snapshot(account_id=10, allowed_playbooks=("dragon_head",))

    with pytest.raises(Forbidden) as exc:
        await _update_playbook(snapshots=[default, fallback], playbook_id=2)

    assert exc.value.code == "risk.mandate.playbook"
    assert exc.value.detail["account_id"] == "10"
    assert exc.value.detail["playbook"] == "low_absorb"
    assert exc.value.detail["allowed_playbooks"] == ["dragon_head"]


async def test_binding_skips_accounts_with_their_own_playbook() -> None:
    """账户自设了主打法的按账户打法走（D2），agent 主打法对它不生效。

    旧实现拿默认户（这里自设了打法）的白名单会误拒；改口后跳过该户。
    """
    own = _snapshot(account_id=9, allowed_playbooks=("dragon_head",), playbook_id=1)
    fallback = _snapshot(account_id=10, allowed_playbooks=("low_absorb",))

    outcome = await _update_playbook(snapshots=[own, fallback], playbook_id=2)

    assert outcome.agent.id == AGENT_ID
