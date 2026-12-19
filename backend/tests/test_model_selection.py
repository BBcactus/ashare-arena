"""模型选择纯领域/用例契约：分组目录、独立持久化、未知/不支持/未广告 fail-closed。"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.agent.application.model_selection import (
    ClearModelSelection,
    GetModelSelection,
    ReportModelOptions,
    RequestModelRefresh,
    SetModelSelection,
    model_selection_snapshot,
)
from app.agent.domain.model_selection import (
    MODE_FOLLOW_LOCAL,
    MODE_OVERRIDE,
    MODEL_OVERRIDE_INVALID_CODE,
    MODEL_OVERRIDE_INVALID_MESSAGE,
    OBSERVED_SOURCE_PREFLIGHT,
    OBSERVED_SOURCE_TURN,
    PREFLIGHT_CAPABILITY,
    build_model_selection_view,
    listener_supports_preflight,
    normalize_observed_source,
    normalize_selected_value,
    require_selectable,
)
from app.shared.kernel.errors import Conflict, InvalidArgument, RateLimited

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
    def __init__(self, *, capabilities: list[str] | None = None) -> None:
        self.capabilities = list(capabilities or [])
        self.record: dict[str, Any] = {
            "agent_id": AGENT_ID,
            "selected_value": None,
            "config_options": [],
            "config_options_observed": False,
            "observed_at": None,
            "observed_transport": "",
            "observed_cli": "",
            "observed_source": "",
            "refresh_requested_at": None,
            "refresh_acked_at": None,
        }

    async def get_model_selection(self, *, agent_id: UUID) -> dict[str, Any]:
        assert agent_id == AGENT_ID
        record = dict(self.record)
        for key in ("observed_at", "refresh_requested_at", "refresh_acked_at"):
            value = record.get(key)
            if isinstance(value, datetime):
                record[key] = value.timestamp()
        return record

    async def set_model_selection(self, *, agent_id: UUID, value: str) -> None:
        assert agent_id == AGENT_ID
        self.record["selected_value"] = value

    async def clear_model_selection(self, *, agent_id: UUID) -> None:
        assert agent_id == AGENT_ID
        self.record["selected_value"] = None

    async def listener_capabilities(self, *, agent_id: UUID) -> list[str]:
        assert agent_id == AGENT_ID
        return list(self.capabilities)

    async def report_model_options(
        self,
        *,
        agent_id: UUID,
        config_options: list[dict[str, Any]],
        observed: bool,
        observed_at: float,
        transport: str = "",
        cli: str = "",
        source: str = OBSERVED_SOURCE_TURN,
    ) -> bool:
        assert agent_id == AGENT_ID
        moment = datetime.fromtimestamp(observed_at, tz=UTC)
        existing = self.record["observed_at"]
        if existing is not None and existing > moment:
            return False
        self.record.update(
            {
                "config_options": config_options,
                "config_options_observed": observed,
                "observed_at": moment,
                "observed_transport": transport,
                "observed_cli": cli,
                "observed_source": source,
            }
        )
        return True

    async def request_model_refresh(
        self, *, agent_id: UUID, at: float, cooldown_seconds: float
    ) -> float | None:
        assert agent_id == AGENT_ID
        existing = self.record["refresh_requested_at"]
        if existing is not None and (at - existing.timestamp()) < cooldown_seconds:
            return None
        self.record["refresh_requested_at"] = datetime.fromtimestamp(at, tz=UTC)
        return at

    async def ack_model_refresh(self, *, agent_id: UUID, acked_at: float) -> None:
        assert agent_id == AGENT_ID
        moment = datetime.fromtimestamp(acked_at, tz=UTC)
        existing = self.record["refresh_acked_at"]
        if existing is None or moment > existing:
            self.record["refresh_acked_at"] = moment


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
    assert stale["mode"] == MODE_OVERRIDE
    assert stale["selected"]["advertised"] is False
    assert stale["selection_valid"] is False
    assert stale["pending"] is True and stale["supported"] is True
    assert stale["observed_current"]["value"] == PRO
    assert stale["override_error"] == {
        "code": MODEL_OVERRIDE_INVALID_CODE,
        "message": MODEL_OVERRIDE_INVALID_MESSAGE,
        "action": "reselect_or_follow_local",
        "selected_value": CUSTOM,
        "observed_current_value": PRO,
    }
    with pytest.raises(InvalidArgument):
        require_selectable(stale, CUSTOM)
    assert build_model_selection_view({})["status"] == "unknown"


def test_observed_source_and_older_observation_never_overwrites_newer() -> None:
    """来源区分 turn/preflight；旧轮次/旧重投不倒退覆盖更新的预检观测。"""
    repo = _MemoryRepo(capabilities=[PREFLIGHT_CAPABILITY])
    assert listener_supports_preflight(repo.capabilities) is True
    assert listener_supports_preflight(["turn_stream", "token_usage"]) is False
    assert listener_supports_preflight(None) is False

    first = asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=RAW_OPTIONS,
            observed=True,
            transport="acp",
            cli="codex",
            at=1000.0,
        )
    )
    assert first["applied"] is True
    assert first["observed_source"] == OBSERVED_SOURCE_TURN

    fresh = asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=RAW_OPTIONS,
            observed=True,
            transport="acp",
            cli="codex",
            at=1060.0,
            source=OBSERVED_SOURCE_PREFLIGHT,
        )
    )
    assert fresh["applied"] is True
    assert fresh["observed_source"] == OBSERVED_SOURCE_PREFLIGHT

    # 延迟到达的旧轮次观测（时间戳更早）不能覆盖更新的预检结果，也不清空目录。
    stale = asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=[],
            observed=False,
            transport="acp",
            cli="codex",
            at=1030.0,
            source=OBSERVED_SOURCE_TURN,
        )
    )
    assert stale["applied"] is False
    assert stale["status"] == "supported"
    assert stale["observed_source"] == OBSERVED_SOURCE_PREFLIGHT

    view = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert view["observed_source"] == OBSERVED_SOURCE_PREFLIGHT
    assert view["observed_at"] == 1060.0
    assert view["observed_current"]["value"] == DEFAULT
    assert view["preflight_supported"] is True
    assert view["status"] == "supported"

    # 同时间戳允许幂等重投（最后一次写入为准）。
    tie = asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=RAW_OPTIONS,
            observed=True,
            transport="acp",
            cli="codex",
            at=1060.0,
            source=OBSERVED_SOURCE_PREFLIGHT,
        )
    )
    assert tie["applied"] is True

    # 迁移前的旧记录（无 observed_source）按轮次观测口径展示，不冒充预检。
    legacy = build_model_selection_view(
        {
            "observed_at": 900.0,
            "config_options_observed": True,
            "config_options": RAW_OPTIONS,
        }
    )
    assert legacy["observed_source"] == OBSERVED_SOURCE_TURN
    assert build_model_selection_view({})["observed_source"] == ""
    with pytest.raises(InvalidArgument):
        normalize_observed_source("bogus")
    with pytest.raises(InvalidArgument):
        asyncio.run(
            ReportModelOptions(repo).execute(
                agent_id=AGENT_ID,
                config_options=RAW_OPTIONS,
                observed=True,
                transport="acp",
                cli="codex",
                at=1061.0,
                source="bogus",
            )
        )


def test_refresh_request_requires_preflight_capability_cli_and_cooldown() -> None:
    """手动刷新：DSH 明文拒绝、listener 未报能力拒绝、60s 冷却 429，不伪造刷新。"""
    dsh_repo = _MemoryRepo(capabilities=[PREFLIGHT_CAPABILITY])
    with pytest.raises(Conflict) as dsh_err:
        asyncio.run(
            RequestModelRefresh(dsh_repo).execute(agent_id=AGENT_ID, cli="dsh", now=2000.0)
        )
    assert dsh_err.value.detail == {"cli": "dsh", "preflight_supported": False}
    assert dsh_repo.record["refresh_requested_at"] is None

    unknowing_repo = _MemoryRepo(capabilities=["turn_stream"])
    with pytest.raises(Conflict) as cap_err:
        asyncio.run(
            RequestModelRefresh(unknowing_repo).execute(agent_id=AGENT_ID, cli="codex", now=2000.0)
        )
    assert cap_err.value.detail == {
        "cli": "codex",
        "preflight_supported": False,
        "capability": PREFLIGHT_CAPABILITY,
    }
    assert unknowing_repo.record["refresh_requested_at"] is None

    repo = _MemoryRepo(capabilities=[PREFLIGHT_CAPABILITY])
    before = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert before["preflight_supported"] is True
    assert before["refresh_pending"] is False and before["refresh_requested_at"] is None

    requested = asyncio.run(
        RequestModelRefresh(repo).execute(agent_id=AGENT_ID, cli="claude", now=2000.0)
    )
    assert requested["refresh_pending"] is True
    assert requested["refresh_requested_at"] == 2000.0
    assert "listener" in requested["message"]

    # 冷却内（2000→2030）拒绝并带 Retry-After，不覆盖已登记请求时间。
    with pytest.raises(RateLimited) as limited:
        asyncio.run(
            RequestModelRefresh(repo).execute(agent_id=AGENT_ID, cli="claude", now=2030.0)
        )
    assert limited.value.retry_after == 30.0
    assert limited.value.detail == {"retry_after_seconds": 30}
    assert repo.record["refresh_requested_at"].timestamp() == 2000.0

    # 冷却满（=60s）可再次登记，时间戳前进。
    again = asyncio.run(
        RequestModelRefresh(repo).execute(agent_id=AGENT_ID, cli="claude", now=2060.0)
    )
    assert again["refresh_pending"] is True
    assert again["refresh_requested_at"] == 2060.0


def test_follow_local_default_override_and_idempotent_clear_preserve_observation() -> None:
    """默认跟随本地（selected_value=None）不发 model；清除只移除显式覆盖，保留目录观测。"""
    repo = _MemoryRepo()
    asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID,
            config_options=RAW_OPTIONS,
            observed=True,
            transport="acp",
            cli="dsh",
        )
    )
    initial = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert initial["mode"] == MODE_FOLLOW_LOCAL
    assert initial["selected_value"] is None
    assert initial["selected"] is None and initial["override_error"] is None
    assert initial["effective"]["value"] == DEFAULT
    assert initial["observed_current"]["value"] == DEFAULT
    assert initial["pending"] is False and initial["selection_valid"] is True

    selected = asyncio.run(
        SetModelSelection(repo).execute(agent_id=AGENT_ID, value=CUSTOM)
    )
    assert selected["mode"] == MODE_OVERRIDE
    assert selected["selected_value"] == CUSTOM and selected["override_error"] is None

    observed_before = repo.record["observed_at"], repo.record["config_options"]
    cleared = asyncio.run(ClearModelSelection(repo).execute(agent_id=AGENT_ID))
    assert cleared["cleared"] is True
    assert cleared["mode"] == MODE_FOLLOW_LOCAL
    assert cleared["selected_value"] is None and cleared["override_error"] is None
    assert cleared["selection_valid"] is True and cleared["pending"] is False
    assert cleared["effective"]["value"] == DEFAULT
    assert cleared["observed_current"]["value"] == DEFAULT
    assert (repo.record["observed_at"], repo.record["config_options"]) == observed_before
    assert "跟随本地默认" in cleared["message"] and "下一轮生效" in cleared["message"]

    again = asyncio.run(ClearModelSelection(repo).execute(agent_id=AGENT_ID))
    assert again["cleared"] is False
    assert again["mode"] == MODE_FOLLOW_LOCAL and again["selected_value"] is None
    assert "无需清除" in again["message"]
    assert (repo.record["observed_at"], repo.record["config_options"]) == observed_before


def test_clear_stale_override_restores_valid_follow_local_without_touching_catalog() -> None:
    repo = _MemoryRepo()
    asyncio.run(
        ReportModelOptions(repo).execute(
            agent_id=AGENT_ID, config_options=RAW_OPTIONS, observed=True, transport="acp", cli="dsh"
        )
    )
    asyncio.run(SetModelSelection(repo).execute(agent_id=AGENT_ID, value=CUSTOM))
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
            agent_id=AGENT_ID, config_options=trimmed, observed=True, transport="acp", cli="dsh"
        )
    )
    stale = asyncio.run(GetModelSelection(repo).execute(agent_id=AGENT_ID))
    assert stale["selection_valid"] is False and stale["override_error"]["code"] == MODEL_OVERRIDE_INVALID_CODE
    assert stale["override_error"]["observed_current_value"] == PRO

    cleared = asyncio.run(ClearModelSelection(repo).execute(agent_id=AGENT_ID))
    assert cleared["cleared"] is True and cleared["mode"] == MODE_FOLLOW_LOCAL
    assert cleared["selection_valid"] is True and cleared["override_error"] is None
    assert cleared["observed_current"]["value"] == PRO and cleared["effective"]["value"] == PRO
    assert [m["value"] for m in cleared["models"]] == [PRO]
