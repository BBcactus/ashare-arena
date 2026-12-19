"""ACP 模型选择：owner 显式覆盖（override）+ 本地观测缓存（follow_local）。

本地 Agent 配置是模型选择的唯一真相；Arena 的 `agent_model_selection.selected_value`
只表示 owner 的**显式覆盖**（不是 Arena 独立模型配置）：

- `selected_value IS NULL` = 跟随本地默认（follow_local）：listener 不向 ACP 传
  `config_values={"model": ...}`，由 adapter/本地配置决定当前模型；若复用的会话
  此前被写过显式覆盖，必须显式 `session/set_config_option` 重置回已验证的本地默认，
  无可信默认或重置失败则换新 `session/new`（ACP 没有 unset config）；
- `selected_value` 非空 = 显式覆盖（override）：仅 owner 明确选择后持久化，可通过
  `DELETE /agent/model-selection` 清除回到 follow_local；
- 目录与 `observed_current` 只是最近一次执行端握手的观测缓存，不是 Arena 配置；
- 模型选择只认 ACP `configOptions` 里 `id == "model"` 的 select 选项：
  - 当前选中值是 **不透明字符串**（DSH `0.3.0-rc.4` 为 `JSON.stringify([provider, model])`），
    领域层不拆解、不拼造 provider/model 语义；
  - 可选项来自最近一次执行端握手上报的广告目录，未知/未广告/尚未观测一律不可选；
  - 覆盖已失效（`selection_valid=false`，本地模型改名/移除）保持 fail-closed，
    错误信息明确引导重选或恢复跟随本地默认。
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from app.shared.kernel.errors import Conflict, InvalidArgument

MODEL_CONFIG_ID = "model"
MAX_MODEL_VALUE_CHARS = 512
DEFAULT_SOURCE = "acp_config_options"
#: 观测来源：对话轮 session 握手 / 空闲能力门控预检 `session/options`（item 551）。
OBSERVED_SOURCE_TURN = "turn_session"
OBSERVED_SOURCE_PREFLIGHT = "preflight_session_options"
OBSERVED_SOURCES = (OBSERVED_SOURCE_TURN, OBSERVED_SOURCE_PREFLIGHT)
#: listener 在心跳能力位里声明「支持模型目录预检」（仅能力门控实现会带）。
PREFLIGHT_CAPABILITY = "model_catalog_preflight"
#: 手动刷新模型目录的最小冷却秒数（服务端限频，429 带 Retry-After）。
REFRESH_COOLDOWN_SECONDS = 60.0
#: 模式：`selected_value` 为空 = 跟随本地默认（不向 ACP 传 model）；非空 = owner 显式覆盖。
MODE_FOLLOW_LOCAL = "follow_local"
MODE_OVERRIDE = "override"
#: 失效覆盖的结构化错误码（视图 `override_error` / 执行端失败 `error_code` 共用）。
MODEL_OVERRIDE_INVALID_CODE = "model_override_invalid"
#: 清除覆盖后在线重置回本地默认失败的错误码：执行端不再复用旧会话，daemon 换新会话。
MODEL_RESET_FAILED_CODE = "model_reset_failed"
MODEL_OVERRIDE_INVALID_MESSAGE = (
    "当前模型覆盖已失效，请在模型选择器重选或恢复跟随本地默认"
)


def invalid_override_message(detail: str = "") -> str:
    """失效覆盖的可操作中文提示（可选补充协议细节）。"""
    detail = _text(detail, 256)
    return (
        f"{MODEL_OVERRIDE_INVALID_MESSAGE}（{detail}）"
        if detail
        else MODEL_OVERRIDE_INVALID_MESSAGE
    )


def _text(value: Any, limit: int = 256) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _timestamp(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 3)
    if hasattr(value, "timestamp"):
        return round(float(value.timestamp()), 3)
    return None


def normalize_observed_source(value: Any) -> str:
    """观测来源只认两种：``turn_session`` / ``preflight_session_options``。"""
    if isinstance(value, str) and value in OBSERVED_SOURCES:
        return value
    raise InvalidArgument("观测来源非法", detail={"field": "source"})


def listener_supports_preflight(capabilities: Any) -> bool:
    """认领方 listener 是否上报了模型目录预检能力位（未上报 = 不支持，不猜）。"""
    if not isinstance(capabilities, (list, tuple)):
        return False
    return any(
        isinstance(item, str) and item == PREFLIGHT_CAPABILITY for item in capabilities
    )


def normalize_selected_value(value: Any) -> str:
    """校验并返回用户选择值；空值/非字符串/超长直接拒绝（不猜测 provider/model）。"""
    if not isinstance(value, str):
        raise InvalidArgument("模型选择值必须是字符串", detail={"field": "value"})
    text = value.strip()
    if not text:
        raise InvalidArgument("模型选择值不能为空", detail={"field": "value"})
    if len(text) > MAX_MODEL_VALUE_CHARS or "\x00" in text:
        raise InvalidArgument("模型选择值过长或包含非法字符", detail={"field": "value"})
    return text


def _choice(item: Any) -> dict[str, Any] | None:
    """单个广告模型项：必须是非空字符串 value；name 缺失回退 value。"""
    if not isinstance(item, Mapping):
        return None
    raw_value = item.get("value")
    if not isinstance(raw_value, str) or not raw_value:
        return None
    name = _text(item.get("name")) or raw_value
    out: dict[str, Any] = {"value": raw_value, "name": name}
    description = _text(item.get("description"), 512)
    if description:
        out["description"] = description
    return out


def _parse_choices(option: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把 normalized `options`（扁平或 provider 分组）收口为（groups, flat）。"""
    groups: list[dict[str, Any]] = []
    flat: list[dict[str, Any]] = []
    seen: set[str] = set()
    raw_options = option.get("options")
    if not isinstance(raw_options, list):
        return groups, flat
    for item in raw_options:
        if not isinstance(item, Mapping):
            continue
        nested = item.get("options")
        if isinstance(nested, list):
            entries: list[dict[str, Any]] = []
            for child in nested:
                entry = _choice(child)
                if entry is None or entry["value"] in seen:
                    continue
                seen.add(entry["value"])
                entries.append(entry)
                flat.append(entry)
            if entries:
                groups.append(
                    {
                        "group": _text(item.get("group")) or "",
                        "name": _text(item.get("name")) or _text(item.get("group")) or "",
                        "options": entries,
                    }
                )
        else:
            entry = _choice(item)
            if entry is None or entry["value"] in seen:
                continue
            seen.add(entry["value"])
            flat.append(entry)
    return groups, flat


def find_model_option(config_options: Any) -> Mapping[str, Any] | None:
    """从规范化 configOptions 里找唯一 `model` select 选项。"""
    if not isinstance(config_options, list):
        return None
    for option in config_options:
        if not isinstance(option, Mapping):
            continue
        if option.get("id") == MODEL_CONFIG_ID and option.get("type") == "select":
            return option
    return None


def catalog_from_options(config_options: Any) -> dict[str, Any]:
    """从最近一次执行端广告的 configOptions 派生模型目录（不读本机配置）。"""
    option = find_model_option(config_options)
    if option is None:
        return {"option_present": False, "groups": [], "models": [], "current_value": None}
    groups, flat = _parse_choices(option)
    current = option.get("currentValue")
    return {
        "option_present": True,
        "groups": groups,
        "models": flat,
        "current_value": current if isinstance(current, str) and current else None,
    }


def _choice_from(models: list[dict[str, Any]], value: str | None) -> dict[str, Any] | None:
    if not value:
        return None
    for entry in models:
        if entry["value"] == value:
            return entry
    return None


def build_model_selection_view(record: Mapping[str, Any] | None) -> dict[str, Any]:
    """把持久化记录投影成 API/UI 可读视图，三态如实呈现、未观测不冒充支持。"""
    data = record if isinstance(record, Mapping) else {}
    observed_at = _timestamp(data.get("observed_at"))
    # 来源字段：旧记录（迁移前/未带字段）有观测时间就按轮次观测口径，不冒充预检。
    raw_source = data.get("observed_source")
    if isinstance(raw_source, str) and raw_source in OBSERVED_SOURCES:
        observed_source = raw_source
    elif observed_at is not None:
        observed_source = OBSERVED_SOURCE_TURN
    else:
        observed_source = ""
    observed = bool(data.get("config_options_observed", False))
    config_options = data.get("config_options")
    catalog = catalog_from_options(config_options)
    option_present = bool(catalog["option_present"])
    models: list[dict[str, Any]] = catalog["models"]
    observed_current_value = catalog["current_value"]

    if observed_at is None:
        supported = False
        status = "unknown"
        reason = "尚无执行端 ACP 握手观测，无法判断模型切换能力"
    elif not observed:
        supported = False
        status = "unknown"
        reason = "最近一次执行端握手未返回 configOptions，模型切换能力未知"
    elif not option_present:
        supported = False
        status = "unsupported"
        reason = "执行端未在 configOptions 中广告 model 选项"
    elif not models:
        supported = False
        status = "unsupported"
        reason = "执行端广告的 model 选项没有可切换模型"
    else:
        supported = True
        status = "supported"
        reason = ""

    selected_raw = data.get("selected_value")
    selected_value = selected_raw if isinstance(selected_raw, str) and selected_raw else None
    selected: dict[str, Any] | None = None
    selection_valid = True
    if selected_value:
        matched = _choice_from(models, selected_value)
        if matched is not None:
            selected = {**matched, "advertised": True}
        else:
            selected = {
                "value": selected_value,
                "name": selected_value,
                "advertised": False,
            }
            selection_valid = False
    observed_current: dict[str, Any] | None = None
    if observed_current_value:
        matched_current = _choice_from(models, observed_current_value)
        if matched_current is not None:
            observed_current = {**matched_current, "advertised": True}
        else:
            observed_current = {
                "value": observed_current_value,
                "name": observed_current_value,
                "advertised": False,
            }
    effective = selected if selected is not None else observed_current
    pending = bool(
        selected_value
        and (not observed_current_value or selected_value != observed_current_value)
    )
    refresh_requested_at = _timestamp(data.get("refresh_requested_at"))
    refresh_acked_at = _timestamp(data.get("refresh_acked_at"))
    refresh_pending = bool(
        refresh_requested_at is not None
        and (refresh_acked_at is None or refresh_requested_at > refresh_acked_at)
    )
    mode = MODE_OVERRIDE if selected_value else MODE_FOLLOW_LOCAL
    override_error: dict[str, Any] | None = None
    if selected_value and not selection_valid:
        override_error = {
            "code": MODEL_OVERRIDE_INVALID_CODE,
            "message": invalid_override_message(),
            "action": "reselect_or_follow_local",
            "selected_value": selected_value,
            "observed_current_value": observed_current_value,
        }
    return {
        "source": DEFAULT_SOURCE,
        "supported": supported,
        "status": status,
        "reason": reason,
        "mode": mode,
        "selected_value": selected_value,
        "selected": selected,
        "observed_current": observed_current,
        "effective": effective,
        "pending": pending,
        "selection_valid": selection_valid if selected_value else True,
        "override_error": override_error,
        "groups": catalog["groups"],
        "models": models,
        "observed_at": observed_at,
        "observed_source": observed_source,
        "observed_transport": _text(data.get("observed_transport"), 16),
        "observed_cli": _text(data.get("observed_cli"), 32),
        "refresh_pending": refresh_pending,
        "refresh_requested_at": refresh_requested_at,
    }


def require_selectable(view: Mapping[str, Any], value: str) -> None:
    """写入前强校验：不支持/未知/未广告值一律拒绝，不保存可能静默失效的选择。"""
    if not view.get("supported"):
        status = str(view.get("status") or "unknown")
        reason = str(view.get("reason") or "")
        raise Conflict(
            f"当前无法切换模型（{status}）：{reason}",
            detail={"status": status, "reason": reason},
        )
    models = view.get("models") if isinstance(view.get("models"), list) else []
    if _choice_from(models, value) is None:
        raise InvalidArgument(
            "所选模型不在执行端最近一次广告的 model 选项内",
            detail={"field": "value", "status": "unadvertised"},
        )


def observation_payload(
    *,
    config_options: list[dict[str, Any]],
    observed: bool,
    transport: str = "",
    cli: str = "",
    at: float | None = None,
    source: str = OBSERVED_SOURCE_TURN,
) -> dict[str, Any]:
    """listener 上报的握手观测记录（独立于 selected_value 持久化）。"""
    return {
        "config_options": config_options,
        "observed": bool(observed),
        "observed_at": time.time() if at is None else float(at),
        "source": normalize_observed_source(source),
        "transport": _text(transport, 16),
        "cli": _text(cli, 32),
    }


__all__ = [
    "DEFAULT_SOURCE",
    "MAX_MODEL_VALUE_CHARS",
    "MODEL_CONFIG_ID",
    "MODEL_OVERRIDE_INVALID_CODE",
    "MODEL_OVERRIDE_INVALID_MESSAGE",
    "MODE_FOLLOW_LOCAL",
    "MODE_OVERRIDE",
    "OBSERVED_SOURCES",
    "OBSERVED_SOURCE_PREFLIGHT",
    "OBSERVED_SOURCE_TURN",
    "PREFLIGHT_CAPABILITY",
    "REFRESH_COOLDOWN_SECONDS",
    "build_model_selection_view",
    "catalog_from_options",
    "find_model_option",
    "invalid_override_message",
    "listener_supports_preflight",
    "normalize_observed_source",
    "normalize_selected_value",
    "observation_payload",
    "require_selectable",
]
