"""strategy Playbook 用例单测：CRUD、结构校验、越权与 key 冲突（不连库）。"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.strategy.application.playbooks import (
    CreatePlaybook,
    GetPlaybook,
    ListPlaybooks,
    UpdatePlaybook,
)
from app.strategy.domain.errors import PlaybookKeyConflict
from app.strategy.domain.models import Playbook

_UNSET: Any = object()

TEMPLATE: dict[str, Any] = {
    "mode": "daban",
    "entry": "首封 <= 10:00 且封单比 >= 3%",
    "entry_window": "09:30-14:30",
    "sizing_pct": 20,
    "stop_loss_pct": -5,
    "take_profit_pct": None,
    "exit": "炸板 2 次走",
}


class FakePlaybookRepository:
    def __init__(self, items: list[Playbook] | None = None) -> None:
        self.items = list(items or [])

    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_agent_id: int | None = None,
        include_private: bool = False,
    ) -> list[Playbook]:
        return [
            item
            for item in self.items
            if (status is None or item.status == status)
            and (source is None or item.source == source)
            and (
                include_private
                or item.source != "agent"
                or item.agent_id == visible_to_agent_id
            )
        ]

    async def get(self, key: str) -> Playbook | None:
        return next((item for item in self.items if item.key == key), None)

    async def create(self, playbook: Playbook) -> Playbook:
        self.items.append(playbook)
        return playbook

    async def update(
        self,
        key: str,
        *,
        template: dict[str, Any] | None = None,
        description: str | None = None,
        name: str | None = None,
        status: str | None = None,
        brief: Any = _UNSET,
    ) -> Playbook:
        index = next(i for i, item in enumerate(self.items) if item.key == key)
        current = self.items[index]
        updated = replace(
            current,
            version=current.version + 1,
            template=template if template is not None else current.template,
            description=description if description is not None else current.description,
            name=name if name is not None else current.name,
            status=status if status is not None else current.status,
            brief=brief if brief is not _UNSET else current.brief,
        )
        self.items[index] = updated
        return updated


def _preset_playbook(**overrides: Any) -> Playbook:
    base = Playbook(
        key="daban",
        name="打板",
        template=dict(TEMPLATE),
        source="preset",
        description="主线题材首封打板",
    )
    return replace(base, **overrides)


async def test_list_returns_summaries_without_template() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    result = await ListPlaybooks(repo).execute()
    assert result.fact["count"] == 1
    item = result.fact["items"][0]
    assert item["key"] == "daban"
    assert item["name"] == "打板"
    assert "template" not in item
    assert result.evidence and "strategy.playbook" in result.evidence


async def test_list_filters_by_status_and_source() -> None:
    repo = FakePlaybookRepository(
        [
            _preset_playbook(),
            _preset_playbook(key="custom_x", name="自定义", source="agent", status="draft"),
        ]
    )
    assert (await ListPlaybooks(repo).execute(source="agent")).fact["count"] == 1
    assert (await ListPlaybooks(repo).execute(status="draft")).fact["count"] == 1
    assert (await ListPlaybooks(repo).execute(status="active")).fact["count"] == 1


async def test_list_rejects_unknown_source() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await ListPlaybooks(FakePlaybookRepository()).execute(source="robot")
    assert exc.value.code == "strategy.playbook.invalid_source"


async def test_get_returns_full_template() -> None:
    result = await GetPlaybook(FakePlaybookRepository([_preset_playbook()])).execute("daban")
    assert result.fact["playbook"]["template"] == TEMPLATE


async def test_get_missing_raises_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await GetPlaybook(FakePlaybookRepository()).execute("daban")
    assert exc.value.code == "strategy.playbook.not_found"
    assert exc.value.http_status == 404


BRIEF = {
    "persona": "只做主线首封",
    "buy_logic": "封单比 >= 5%",
    "sell_logic": "炸板走",
    "risk_discipline": "单票 20% 上限",
    "notes": "不碰冷门题材",
}


async def test_create_playbook_brief_round_trip() -> None:
    result = await CreatePlaybook(FakePlaybookRepository()).execute(
        key="custom_brief", name="带说明的打法", template=TEMPLATE, brief=dict(BRIEF)
    )
    assert result.fact["playbook"]["brief"] == BRIEF


async def test_list_playbook_summary_includes_brief() -> None:
    repo = FakePlaybookRepository([_preset_playbook(brief=dict(BRIEF))])
    item = (await ListPlaybooks(repo).execute()).fact["items"][0]
    assert item["brief"] == BRIEF


async def test_create_playbook_rejects_malformed_brief() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key="custom_bad", name="坏说明", template=TEMPLATE, brief={"persona": 1}
        )
    assert exc.value.code == "strategy.brief.invalid"


async def test_update_playbook_brief_only() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    result = await UpdatePlaybook(repo).execute(
        "daban", brief={"buy_logic": "新逻辑"}, actor_is_admin=True
    )
    assert result.fact["playbook"]["brief"] == {"buy_logic": "新逻辑"}
    assert result.fact["playbook"]["template"] == TEMPLATE
    assert result.fact["playbook"]["version"] == 2


async def test_update_playbook_brief_omitted_keeps_existing() -> None:
    repo = FakePlaybookRepository([_preset_playbook(brief=dict(BRIEF))])
    result = await UpdatePlaybook(repo).execute(
        "daban", template={**TEMPLATE, "sizing_pct": 10}, actor_is_admin=True
    )
    assert result.fact["playbook"]["brief"] == BRIEF


async def test_update_playbook_brief_can_be_cleared() -> None:
    repo = FakePlaybookRepository([_preset_playbook(brief=dict(BRIEF))])
    result = await UpdatePlaybook(repo).execute(
        "daban", brief=None, actor_is_admin=True
    )
    assert result.fact["playbook"]["brief"] is None


async def test_create_agent_playbook_records_agent_id() -> None:
    repo = FakePlaybookRepository()
    result = await CreatePlaybook(repo).execute(
        key="custom_breakout",
        name="突破回踩",
        template=TEMPLATE,
        description="  突破后回踩均线  ",
        source="agent",
        agent_id=7,
    )
    playbook = result.fact["playbook"]
    assert playbook["key"] == "custom_breakout"
    assert playbook["version"] == 1
    assert playbook["agent_id"] == 7
    assert playbook["description"] == "突破后回踩均线"
    assert repo.items[0].source == "agent"


async def test_create_agent_playbook_requires_agent_id() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key="custom_x", name="自定义", template=TEMPLATE, source="agent"
        )
    assert exc.value.code == "strategy.playbook.agent_required"


async def test_create_duplicate_key_conflicts_409() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    with pytest.raises(PlaybookKeyConflict) as exc:
        await CreatePlaybook(repo).execute(key="daban", name="打板2", template=TEMPLATE)
    assert exc.value.http_status == 409
    assert exc.value.code == "strategy.playbook.key_conflict"


@pytest.mark.parametrize("key", ["打板", "Daban", "a", "daban-2", "daban gap"])
async def test_create_rejects_bad_keys(key: str) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key=key, name="打板", template=TEMPLATE
        )
    assert exc.value.code == "strategy.playbook.invalid_key"


@pytest.mark.parametrize(
    "template",
    [
        {},
        {"mode": "daban", "sizing_pct": 20},
        {"mode": "", "sizing_pct": 20, "stop_loss_pct": -5},
        {"mode": "daban", "sizing_pct": 0, "stop_loss_pct": -5},
        {"mode": "daban", "sizing_pct": 120, "stop_loss_pct": -5},
        {"mode": "daban", "sizing_pct": 20, "stop_loss_pct": 5},
        {"mode": "daban", "sizing_pct": "两成", "stop_loss_pct": -5},
    ],
)
async def test_create_rejects_bad_template(template: dict[str, Any]) -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key="custom_x", name="自定义", template=template
        )
    assert exc.value.code == "strategy.playbook.invalid_template"


async def test_update_bumps_version() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    result = await UpdatePlaybook(repo).execute(
        "daban", template={**TEMPLATE, "sizing_pct": 10}, actor_is_admin=True
    )
    assert result.fact["playbook"]["version"] == 2
    assert result.fact["playbook"]["template"]["sizing_pct"] == 10


async def test_update_preset_requires_admin() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    with pytest.raises(Forbidden) as exc:
        await UpdatePlaybook(repo).execute("daban", status="draft")
    assert exc.value.http_status == 403


async def test_update_agent_playbook_requires_owner() -> None:
    repo = FakePlaybookRepository(
        [_preset_playbook(key="agent_abc12345", source="agent", agent_id=7)]
    )
    with pytest.raises(Forbidden):
        await UpdatePlaybook(repo).execute("agent_abc12345", status="draft", actor_agent_id=8)
    result = await UpdatePlaybook(repo).execute(
        "agent_abc12345", status="draft", actor_agent_id=7
    )
    assert result.fact["playbook"]["status"] == "draft"


async def test_update_missing_playbook_404() -> None:
    with pytest.raises(NotFound):
        await UpdatePlaybook(FakePlaybookRepository()).execute("daban", status="draft")


async def test_list_hides_others_private_playbooks() -> None:
    repo = FakePlaybookRepository(
        [
            _preset_playbook(),
            _preset_playbook(key="agent_mine", name="我的", source="agent", agent_id=7),
            _preset_playbook(key="agent_other", name="他人", source="agent", agent_id=8),
        ]
    )
    mine = await ListPlaybooks(repo).execute(viewer_agent_id=7)
    assert [item["key"] for item in mine.fact["items"]] == ["daban", "agent_mine"]
    admin = await ListPlaybooks(repo).execute(viewer_is_admin=True)
    assert admin.fact["count"] == 3


async def test_get_private_playbook_hidden_from_others() -> None:
    repo = FakePlaybookRepository(
        [_preset_playbook(key="agent_mine", source="agent", agent_id=7)]
    )
    with pytest.raises(NotFound):
        await GetPlaybook(repo).execute("agent_mine", viewer_agent_id=8)
    assert (await GetPlaybook(repo).execute("agent_mine", viewer_agent_id=7)).fact["playbook"][
        "agent_id"
    ] == 7


async def test_update_user_playbook_requires_admin() -> None:
    repo = FakePlaybookRepository([_preset_playbook(key="custom_x", source="user")])
    with pytest.raises(Forbidden):
        await UpdatePlaybook(repo).execute("custom_x", status="draft", actor_agent_id=7)
    result = await UpdatePlaybook(repo).execute("custom_x", status="draft", actor_is_admin=True)
    assert result.fact["playbook"]["status"] == "draft"
