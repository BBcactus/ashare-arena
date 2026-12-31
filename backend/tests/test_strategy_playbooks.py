"""strategy Playbook 用例单测：CRUD、结构校验、可见性矩阵、key 冲突（不连库）。

打法与角色同一套归属口径：`user_id` 是归属用户，`visibility` 决定别人能不能看；
能看 ≠ 能改（改/删只认归属用户或管理员）。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.shared.kernel.errors import Forbidden, InvalidArgument, NotFound
from app.strategy.application.playbooks import (
    CreatePlaybook,
    DeletePlaybook,
    GetPlaybook,
    ListPlaybooks,
    SetPlaybookShared,
    UpdatePlaybook,
)
from app.strategy.domain.errors import (
    PlaybookKeyConflict,
    PlaybookNotFound,
    PresetPlaybookProtected,
)
from app.strategy.domain.models import Playbook, is_visible_to_user

TEMPLATE: dict[str, Any] = {
    "mode": "daban",
    "entry": "首封 <= 10:00 且封单比 >= 3%",
    "entry_window": "09:30-14:30",
    "sizing_pct": 20,
    "stop_loss_pct": -5,
    "take_profit_pct": None,
    "exit": "炸板 2 次走",
}

AUTHOR = 7
OTHER = 8


class FakePlaybookRepository:
    """内存仓储：过滤/归属逻辑与 `SqlPlaybookRepository` 保持一致。"""

    def __init__(self, items: list[Playbook] | None = None) -> None:
        self.items = list(items or [])

    async def list(
        self,
        *,
        status: str | None = None,
        source: str | None = None,
        visible_to_user_id: int | None = None,
        include_private: bool = False,
    ) -> list[Playbook]:
        def visible(item: Playbook) -> bool:
            return include_private or is_visible_to_user(
                source=item.source,
                owner_user_id=item.user_id,
                viewer_user_id=visible_to_user_id,
                visibility=item.visibility,
            )

        return [
            item
            for item in self.items
            if (status is None or item.status == status)
            and (source is None or item.source == source)
            and visible(item)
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
        visibility: str | None = None,
        change_reason: str | None = None,
        created_by: str | None = None,
    ) -> Playbook:
        self.last_change = (change_reason, created_by)
        index = next(i for i, item in enumerate(self.items) if item.key == key)
        current = self.items[index]
        updated = replace(
            current,
            version=current.version + 1,
            template=template if template is not None else current.template,
            description=description if description is not None else current.description,
            name=name if name is not None else current.name,
            status=status if status is not None else current.status,
            visibility=visibility if visibility is not None else current.visibility,
            shared=(
                visibility == "public" if visibility is not None else current.shared
            ),
        )
        self.items[index] = updated
        return updated

    async def delete(self, key: str) -> None:
        index = next((i for i, item in enumerate(self.items) if item.key == key), None)
        if index is None:
            raise PlaybookNotFound(f"打法 {key} 已不存在", detail={"key": key})
        self.items.pop(index)

    async def set_shared(self, key: str, shared: bool) -> Playbook:
        index = next(i for i, item in enumerate(self.items) if item.key == key)
        updated = replace(
            self.items[index],
            shared=shared,
            visibility="public" if shared else "private",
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


def _user_playbook(**overrides: Any) -> Playbook:
    """用户私有打法：source=agent（agent 生成）或 user（用户自建），归属 AUTHOR。"""
    base = Playbook(
        key="custom_mine",
        name="我的打法",
        template=dict(TEMPLATE),
        source="user",
        user_id=AUTHOR,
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
            _preset_playbook(
                key="custom_x", name="自定义", source="agent", user_id=AUTHOR, status="draft"
            ),
        ]
    )
    viewer = {"viewer_user_id": AUTHOR}
    assert (await ListPlaybooks(repo).execute(source="agent", **viewer)).fact["count"] == 1
    assert (await ListPlaybooks(repo).execute(status="draft", **viewer)).fact["count"] == 1
    assert (await ListPlaybooks(repo).execute(status="active", **viewer)).fact["count"] == 1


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


async def test_playbook_payload_has_no_brief() -> None:
    """brief 只属于角色：打法无论列表摘要还是详情都不该再有这个字段（2026-11-22 拍板）。"""
    repo = FakePlaybookRepository([_preset_playbook()])
    summary = (await ListPlaybooks(repo).execute()).fact["items"][0]
    payload = (await GetPlaybook(repo).execute("daban")).fact["playbook"]
    assert "brief" not in summary
    assert "brief" not in payload
    created = await CreatePlaybook(repo).execute(
        key="custom_x", name="自定义", template=TEMPLATE, user_id=AUTHOR
    )
    assert "brief" not in created.fact["playbook"]


# ------------------------------------------------------------------ 新建


async def test_create_agent_playbook_records_agent_id_and_owner() -> None:
    repo = FakePlaybookRepository()
    result = await CreatePlaybook(repo).execute(
        key="custom_breakout",
        name="突破回踩",
        template=TEMPLATE,
        description="  突破后回踩均线  ",
        source="agent",
        agent_id=7,
        user_id=AUTHOR,
    )
    playbook = result.fact["playbook"]
    assert playbook["key"] == "custom_breakout"
    assert playbook["version"] == 1
    assert playbook["agent_id"] == 7
    assert playbook["user_id"] == AUTHOR
    assert playbook["description"] == "突破后回踩均线"
    assert repo.items[0].source == "agent"


async def test_create_agent_playbook_requires_agent_id() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key="custom_x", name="自定义", template=TEMPLATE, source="agent"
        )
    assert exc.value.code == "strategy.playbook.agent_required"


async def test_plain_user_without_agent_can_create_playbook() -> None:
    """纯用户 JWT（没有 agent）也能建打法：落 source=user + 自己的 user_id，默认私有。"""
    repo = FakePlaybookRepository()
    result = await CreatePlaybook(repo).execute(
        key="custom_user", name="纯用户打法", template=TEMPLATE, user_id=AUTHOR
    )
    playbook = result.fact["playbook"]
    assert playbook["source"] == "user"
    assert playbook["user_id"] == AUTHOR
    assert playbook["agent_id"] is None
    assert playbook["visibility"] == "private"
    assert playbook["shared"] is False
    assert playbook["can_edit"] is True
    # 建完自己能看到，别人看不到
    assert (await ListPlaybooks(repo).execute(viewer_user_id=AUTHOR)).fact["count"] == 1
    assert (await ListPlaybooks(repo).execute(viewer_user_id=OTHER)).fact["count"] == 0


async def test_create_with_public_visibility_syncs_shared() -> None:
    repo = FakePlaybookRepository()
    result = await CreatePlaybook(repo).execute(
        key="custom_public",
        name="公开打法",
        template=TEMPLATE,
        user_id=AUTHOR,
        visibility="public",
    )
    playbook = result.fact["playbook"]
    assert playbook["visibility"] == "public"
    assert playbook["shared"] is True
    assert (await ListPlaybooks(repo).execute(viewer_user_id=OTHER)).fact["count"] == 1


async def test_create_rejects_unknown_visibility() -> None:
    with pytest.raises(InvalidArgument) as exc:
        await CreatePlaybook(FakePlaybookRepository()).execute(
            key="custom_x", name="自定义", template=TEMPLATE, visibility="friends"
        )
    assert exc.value.code == "strategy.playbook.invalid_visibility"


async def test_create_duplicate_key_conflicts_409() -> None:
    repo = FakePlaybookRepository([_preset_playbook()])
    with pytest.raises(PlaybookKeyConflict) as exc:
        await CreatePlaybook(repo).execute(
            key="daban", name="打板2", template=TEMPLATE, user_id=AUTHOR
        )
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


# ------------------------------------------------------------------ 更新 / 删除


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
        await UpdatePlaybook(repo).execute("daban", status="draft", actor_user_id=OTHER)
    assert exc.value.http_status == 403


async def test_update_own_playbook_allows_owner() -> None:
    repo = FakePlaybookRepository([_user_playbook()])
    # 他人私有 = 看不见 = 改不了，按不存在处理（与角色同一口径）
    with pytest.raises(NotFound):
        await UpdatePlaybook(repo).execute("custom_mine", status="draft", actor_user_id=OTHER)
    result = await UpdatePlaybook(repo).execute(
        "custom_mine", status="draft", actor_user_id=AUTHOR
    )
    assert result.fact["playbook"]["status"] == "draft"
    assert result.fact["playbook"]["can_edit"] is True


async def test_update_can_publish_and_retract() -> None:
    repo = FakePlaybookRepository([_user_playbook()])
    published = await UpdatePlaybook(repo).execute(
        "custom_mine", visibility="public", actor_user_id=AUTHOR
    )
    assert published.fact["playbook"]["visibility"] == "public"
    assert repo.items[0].shared is True
    # 公开后别人可见但只读
    detail = await GetPlaybook(repo).execute("custom_mine", viewer_user_id=OTHER)
    assert detail.fact["playbook"]["can_edit"] is False
    with pytest.raises(Forbidden):
        await UpdatePlaybook(repo).execute("custom_mine", status="draft", actor_user_id=OTHER)

    await UpdatePlaybook(repo).execute("custom_mine", visibility="private", actor_user_id=AUTHOR)
    with pytest.raises(NotFound):
        await GetPlaybook(repo).execute("custom_mine", viewer_user_id=OTHER)


async def test_update_missing_playbook_404() -> None:
    with pytest.raises(NotFound):
        await UpdatePlaybook(FakePlaybookRepository()).execute("daban", status="draft")


# ------------------------------------------------------------------ 可见性矩阵


async def test_visibility_matrix_list_and_get() -> None:
    """本人 private/public、他人 public、他人 private、预设、历史公共行。"""
    repo = FakePlaybookRepository(
        [
            _preset_playbook(),
            _user_playbook(key="mine_private", name="我的私有", user_id=AUTHOR),
            _user_playbook(
                key="mine_public",
                name="我的公开",
                user_id=AUTHOR,
                visibility="public",
                shared=True,
            ),
            _user_playbook(key="other_public", name="别人的公开", user_id=OTHER, visibility="public"),
            _user_playbook(key="other_private", name="别人的私有", user_id=OTHER),
            _preset_playbook(key="legacy_user", name="历史公共", source="user"),
        ]
    )

    # 本人：全部自己的 + 预设 + 他人 public + 历史公共行
    mine = await ListPlaybooks(repo).execute(viewer_user_id=AUTHOR)
    assert [item["key"] for item in mine.fact["items"]] == [
        "daban",
        "mine_private",
        "mine_public",
        "other_public",
        "legacy_user",
    ]
    can_edit = {item["key"]: item["can_edit"] for item in mine.fact["items"]}
    assert can_edit == {
        "daban": False,
        "mine_private": True,
        "mine_public": True,
        "other_public": False,
        "legacy_user": False,
    }

    # 他人：看不到 AUTHOR 的私有；public 能看不能改
    others = await ListPlaybooks(repo).execute(viewer_user_id=OTHER)
    assert [item["key"] for item in others.fact["items"]] == [
        "daban",
        "mine_public",
        "other_public",
        "other_private",
        "legacy_user",
    ]
    other_public = await GetPlaybook(repo).execute("mine_public", viewer_user_id=OTHER)
    assert other_public.fact["playbook"]["can_edit"] is False

    # 他人 private → 404；预设永远只读、删不掉
    with pytest.raises(NotFound):
        await GetPlaybook(repo).execute("mine_private", viewer_user_id=OTHER)
    with pytest.raises(Forbidden):
        await DeletePlaybook(repo).execute("mine_public", actor_user_id=OTHER)
    with pytest.raises(Forbidden):
        await UpdatePlaybook(repo).execute("daban", status="draft", actor_user_id=OTHER)

    # 管理员：全可见、可改（预设也不能删）
    admin = await ListPlaybooks(repo).execute(viewer_is_admin=True)
    assert admin.fact["count"] == 6
    assert all(item["can_edit"] for item in admin.fact["items"])
    with pytest.raises(PresetPlaybookProtected):
        await DeletePlaybook(repo).execute("daban", actor_is_admin=True)


async def test_other_private_playbook_is_not_found_for_write() -> None:
    """他人私有：改/删/分享都按「不存在」处理（404，不泄露 key）。"""
    repo = FakePlaybookRepository([_user_playbook(user_id=OTHER)])
    for call in (
        UpdatePlaybook(repo).execute("custom_mine", status="draft", actor_user_id=AUTHOR),
        DeletePlaybook(repo).execute("custom_mine", actor_user_id=AUTHOR),
        SetPlaybookShared(repo).execute("custom_mine", shared=True, actor_user_id=AUTHOR),
    ):
        with pytest.raises(NotFound):
            await call


# ------------------------------------------------------------------ 删除打法


async def test_delete_preset_is_protected_even_for_admin() -> None:
    """预设打法是公共基线：管理员也不能删（409 playbook.preset_protected），只能改/停用。"""
    repo = FakePlaybookRepository([_preset_playbook()])
    with pytest.raises(PresetPlaybookProtected) as exc:
        await DeletePlaybook(repo).execute("daban", actor_is_admin=True)
    assert exc.value.code == "playbook.preset_protected"
    assert exc.value.http_status == 409
    assert [item.key for item in repo.items] == ["daban"]


async def test_delete_own_playbook() -> None:
    repo = FakePlaybookRepository([_user_playbook()])
    result = await DeletePlaybook(repo).execute("custom_mine", actor_user_id=AUTHOR)
    assert result.fact["deleted"] == "custom_mine"
    assert repo.items == []


async def test_delete_others_playbook_forbidden() -> None:
    repo = FakePlaybookRepository([_user_playbook(visibility="public", shared=True)])
    with pytest.raises(Forbidden):
        await DeletePlaybook(repo).execute("custom_mine", actor_user_id=OTHER)
    assert [item.key for item in repo.items] == ["custom_mine"]


async def test_delete_legacy_user_playbook_only_by_admin() -> None:
    """历史 source=user 且 user_id 为空 = 公共基线：普通用户只读，管理员可删。"""
    repo = FakePlaybookRepository([_preset_playbook(key="custom_x", source="user")])
    with pytest.raises(Forbidden):
        await DeletePlaybook(repo).execute("custom_x", actor_user_id=AUTHOR)
    result = await DeletePlaybook(repo).execute("custom_x", actor_is_admin=True)
    assert result.fact["deleted"] == "custom_x"


async def test_delete_missing_playbook_not_found() -> None:
    with pytest.raises(NotFound) as exc:
        await DeletePlaybook(FakePlaybookRepository()).execute("daban")
    assert exc.value.code == "strategy.playbook.not_found"


# ------------------------------------------------------------------ 自主打法默认放行


async def test_agent_created_playbook_allowed_and_updatable_by_default() -> None:
    """agent 自建打法默认直接生效、可自行迭代（版本号递增 + 变更原因留存），无需 owner 审批。"""
    from uuid import UUID

    agent_id = UUID(int=42)
    repo = FakePlaybookRepository()
    created = await CreatePlaybook(repo).execute(
        key="custom_self_built",
        name="自建低吸",
        template=dict(TEMPLATE),
        source="agent",
        agent_id=agent_id,
        user_id=None,
    )
    playbook = created.fact["playbook"]
    assert playbook["version"] == 1
    assert playbook["status"] == "active"
    assert playbook["source"] == "agent"
    assert playbook["can_edit"] is True

    updated = await UpdatePlaybook(repo).execute(
        "custom_self_built",
        template={**TEMPLATE, "sizing_pct": 15},
        change_reason="连续回撤，先降单票仓位",
        created_by="agent:self_built",
        actor_agent_id=agent_id,
    )
    revised = updated.fact["playbook"]
    assert revised["version"] == 2
    assert revised["template"]["sizing_pct"] == 15
    assert repo.last_change == ("连续回撤，先降单票仓位", "agent:self_built")
    assert revised["can_edit"] is True

    # 另一个 agent 改不了它（私有打法不可见，按不存在处理）。
    with pytest.raises(NotFound):
        await UpdatePlaybook(repo).execute(
            "custom_self_built", status="draft", actor_agent_id=UUID(int=43)
        )
