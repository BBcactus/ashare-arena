"""模型选择纯领域/用例契约：分组目录、独立持久化、未知/不支持/未广告 fail-closed。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.agent.application.model_selection import (
    GetModelSelection,
    ReportModelOptions,
    SetModelSelection,
    model_selection_snapshot,
)
from app.agent.domain.model_selection import (
    build_model_selection_view,
    normalize_selected_value,
    require_selectable,
)
from app.shared.kernel.errors import Conflict, InvalidArgument

AGENT_ID = UUID("00000000-0000-0000-0000-000000000543")
CUSTOM = '["custom-gateway","my-custom-model"]'
DEFAULT = '["deepseek-official","deepseek-v4-flash"]'
PRO = '["deepseek-official","deepseek-v4-pro"]'

RAW_OPTIONS = [
    {
        "id": "model",
        "name": "Model",
        "description": "选择本次会话的模型",
        "category": "model",
        "type": "select",
        "currentValue": DEFAULT,
        "options": [
            {
                "group": "deepseek-official",
                "name": "DeepSeek",
                "options": [
                    {"value": DEFAULT, "name": "DeepSeek V4 Flash", "description": "fast"},
                    {"value": PRO, "name": "DeepSeek V4 Pro"},
                ],
            },
            {
                "group": "custom-gateway",
                "name": "Custom Gateway",
                "options": [{"value": CUSTOM, "name": "My Custom Model"}],
            },
            {"group": "empty", "name": "No Models", "options": []},
        ],
    },
    {
        "id": "reasoning_effort",
        "name": "Reasoning effort",
        "category": "thought_level",
        "type": "select",
        "currentValue": "",
        "options": [
            {"value": "", "name": "Provider default"},
            {"value": "high", "name": "High"},
        ],
    },
]


class _MemoryRepo:
    def __init__(self) -> None:
        self.record: dict[str, Any] = {
            "agent_id": AGENT_ID,
            "selected_value": None,
            "config_options": [],
            "config_options_observed": False,
            "observed_at": None,
            "observed_transport": "",
            "observed_cli": "",
        }

    async def get_model_selection(self, *, agent_id: UUID) -> dict[str, Any]:
        assert agent_id == AGENT_ID
        return dict(self.record)

    async def set_model_selection(self, *, agent_id: UUID, value: str) -> None:
        assert agent_id == AGENT_ID
        self.record["selected_value"] = value

    async def report_model_options(
        self,
        *,
        agent_id: UUID,
        config_options: list[dict[str, Any]],
        observed: bool,
        observed_at: float,
        transport: str = "",
        cli: str = "",
    ) -> None:
        assert agent_id == AGENT_ID
        self.record.update(
            {
                "config_options": config_options,
                "config_options_observed": observed,
                "observed_at": datetime.fromtimestamp(observed_at, tz=UTC),
                "observed_transport": transport,
                "observed_cli": cli,
            }
        )


def test_unknown_and_unsupported_fail_closed_before_observation() -> None:
    repo = _MemoryRepo()
    initial = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert initial["status"] == "unknown" and initial["supported"] is False
    assert initial["groups"] == [] and initial["models"] == []
    assert initial["selected_value"] is None
    with pytest.raises(Conflict):
        asyncio.run(SetModelSelection(repo).execute(agent_id=AGENT_ID, value=CUSTOM))
    assert repo.record["selected_value"] is None

    # 握手明确返回 configOptions 但没有 model 选项 -> unsupported，同样不可写
    asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=[{"id": "reasoning_effort", "type": "select", "currentValue": "", "options": []}],
            observed=True,
            transport="acp",
            cli="dsh",
        )
    )
    unsupported = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert unsupported["status"] == "unsupported" and unsupported["supported"] is False
    with pytest.raises(Conflict):
        asyncio.run(SetModelSelection(repo).execute(agent_id=AGENT_ID, value=CUSTOM))

    # observed=False（未观测到 configOptions）保持 unknown，不把空目录当支持
    asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID, config_options=[], observed=False, transport="acp", cli="dsh"
        )
    )
    still_unknown = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert still_unknown["status"] == "unknown" and still_unknown["supported"] is False


def test_grouped_catalog_roundtrip_selection_and_invalid_removal() -> None:
    repo = _MemoryRepo()
    reported = asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=RAW_OPTIONS,
            observed=True,
            transport="acp",
            cli="dsh",
        )
    )
    assert reported["status"] == "supported" and reported["observed"] is True

    view = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert [g["group"] for g in view["groups"]] == ["deepseek-official", "custom-gateway"]
    assert [g["name"] for g in view["groups"]] == ["DeepSeek", "Custom Gateway"]
    assert [m["value"] for m in view["models"]] == [DEFAULT, PRO, CUSTOM]
    flash = next(m for m in view["models"] if m["value"] == DEFAULT)
    assert flash["name"] == "DeepSeek V4 Flash" and flash["description"] == "fast"
    assert view["observed_current"] == {**flash, "advertised": True}
    assert view["pending"] is False

    selected = asyncio.run(
        SetModelSelection(repo).execute(agent_id=AGENT_ID, value=f"  {CUSTOM}  ")
    )
    assert selected["selected_value"] == CUSTOM
    assert selected["selected"]["name"] == "My Custom Model"
    assert selected["pending"] is True and selected["selection_valid"] is True
    assert repo.record["selected_value"] == CUSTOM
    snap = model_selection_snapshot(selected)
    assert snap["selected_value"] == CUSTOM and snap["supported"] is True

    with pytest.raises(InvalidArgument):
        asyncio.run(
            SetModelSelection(repo).execute(
                agent_id=AGENT_ID, value='["rogue","not-advertised"]'
            )
        )
    assert repo.record["selected_value"] == CUSTOM
    for value in ("", "   ", None, 123, "x" * 513, "bad\x00model"):
        with pytest.raises(InvalidArgument):
            normalize_selected_value(value)

    # 后续握手目录里不再包含已选值：诚实标失效，不偷偷回退或清空选择
    trimmed = [
        {
            "id": "model",
            "name": "Model",
            "category": "model",
            "type": "select",
            "currentValue": PRO,
            "options": [{"value": PRO, "name": "DeepSeek V4 Pro"}],
        }
    ]
    asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=trimmed,
            observed=True,
            transport="acp",
            cli="dsh",
        )
    )
    stale = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert stale["selected_value"] == CUSTOM
    assert stale["selected"]["advertised"] is False
    assert stale["selection_valid"] is False
    assert stale["pending"] is True and stale["supported"] is True
    assert stale["observed_current"]["value"] == PRO
    with pytest.raises(InvalidArgument):
        require_selectable(stale, CUSTOM)
    assert build_model_selection_view({})["status"] == "unknown"
