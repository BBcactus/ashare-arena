"""strategy 域值对象：Playbook（打法模板）/ Role（授权对象）。

口径来源：
- `docs/agent-cycle-and-arena.md` §二（Role / Playbook 语义）；
- `docs/glossary.md:63`（9 个预设打法 key 固定，不得自造同义词）；
- `docs/risk-control.md`（playbook 模板字段、`allowed_playbooks` 是 mandate 字段）。

**打法是数据不是代码**：agent 可以生成新打法、owner 可以调参，因此校验只拦
「结构坏到无法执行」的输入（缺 mode、仓位越界、止损为正），不替用户做风格取舍。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from app.agent.domain.memory_files import (
    MAX_MEMORY_FILE_BYTES,
    ensure_memory_path_writable,
    normalize_memory_path,
)
from app.agent.domain.session_digest import is_session_path
from app.identity.domain.models import Mandate
from app.shared.events.domain.catalog import EVENT_SEVERITY, is_registered
from app.shared.kernel.errors import InvalidArgument
from app.strategy.domain.role_profile import (
    CAP_ALL,
    KIND_TRADING,
    resolve_budget,
    resolve_capabilities,
    resolve_output_contract,
    resolve_run_profile,
    resolve_trading_enabled,
    validate_kind,
)

#: 预设打法 key（`docs/glossary.md:63`）。agent 生成的自定义打法用 `custom_*` / `agent_*`。
PRESET_PLAYBOOK_KEYS: tuple[str, ...] = (
    "daban",
    "jieli",
    "erjin3",
    "shouyin",
    "shouban",
    "ma5_pullback",
    "trend_follow",
    "low_absorb",
    "sector_rotate",
)

#: playbook key：小写字母开头，允许字母数字下划线，2–64 字符（`custom_xxx` 也满足）。
PLAYBOOK_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

PLAYBOOK_SOURCES = frozenset({"preset", "user", "agent"})
ROLE_SOURCES = frozenset({"preset", "user", "agent"})
#: 用户私有资源（role / playbook）的可见性：私有只对归属用户可见，
#: 公开对所有登录用户可见（只读可选）。两种资源同一套口径，不分叉。
VISIBILITIES = frozenset({"private", "public"})
STATUSES = frozenset({"active", "draft"})

#: 角色评估契约的模式（docs/design/autonomous-agent-growth.md §4.4）。
EVALUATION_MODES = frozenset({"apprentice", "self_created", "hybrid"})

#: mandate 字段口径与 `app.identity.domain.models.Mandate` 一致，不写第二套区间。
MANDATE_FIELDS: tuple[str, ...] = (
    "max_position_pct",
    "max_gross_pct",
    "max_daily_loss_pct",
    "max_trades_per_day",
)
RATIO_FIELDS: tuple[str, ...] = (
    "max_position_pct",
    "max_gross_pct",
    "max_daily_loss_pct",
)

#: 新建角色时的「初始配额」：管理端在配置中心（group `risk`，scope `global`）配的默认值。
#: 平台不做实时限额风控（2026-11-22 owner 决策，见 `docs/risk-control.md` §四），
#: 风控口径由每个 agent 的 mandate 决定；这里只决定「新建角色没填 mandate 时拿什么」。
MANDATE_CONFIG_KEYS: dict[str, str] = {
    "max_position_pct": "risk.default.max_position_pct",
    "max_gross_pct": "risk.default.max_gross_pct",
    "max_daily_loss_pct": "risk.default.max_daily_loss_pct",
    "max_trades_per_day": "risk.default.max_trades_per_day",
}

#: 配置中心没有对应行时（空表 / 新增部署）的兜底常量。
#: 取值 = `seed.py` 里 20 个预设角色中最常见的那组（稳健打板手）。
DEFAULT_MANDATE: dict[str, Any] = {
    "max_position_pct": 0.20,
    "max_gross_pct": 0.60,
    "max_daily_loss_pct": 0.03,
    "max_trades_per_day": 8,
}

#: playbook.template 里必须有值的键（其余键（entry/entry_window/exit…）自由扩展）。
TEMPLATE_REQUIRED_KEYS: tuple[str, ...] = ("mode", "sizing_pct", "stop_loss_pct")

#: 角色长文本说明（role.brief）的固定 5 区块，顺序即前端展示顺序。
#: 键名固定，禁止自造同义词（`docs/glossary.md`）；值为可选字符串。
#: 只属于角色：打法（playbook）不需要人设/买卖逻辑，模板足够表达（2026-11-22 owner 拍板）。
BRIEF_SECTIONS: tuple[str, ...] = (
    "persona",  # 人设：agent.md 式角色设定、说话/决策风格
    "buy_logic",  # 买入逻辑：什么条件下买
    "sell_logic",  # 卖出逻辑：止盈/止损/离场
    "risk_discipline",  # 风控纪律：不可逾越的红线
    "notes",  # 注意事项：其他补充
)

#: 单段软上限（字符）。brief 是软指导，超长只拦保存，不参与风控判定。
BRIEF_SECTION_MAX_LENGTH = 2000

#: 角色标签（tags）单个元素上限（字符）。tags 只用于展示/分组，不参与风控判定。
TAG_MAX_LENGTH = 32

_brief_logger = logging.getLogger(__name__)


# ------------------------------------------------------------------ 校验


def validate_playbook_key(key: Any) -> str:
    """playbook key 必须是稳定的机器标识，不能是中文名或带空格的展示名。"""
    if not isinstance(key, str) or not PLAYBOOK_KEY_RE.match(key):
        raise InvalidArgument(
            "playbook key 只能是小写字母开头的字母/数字/下划线，2–64 字符（如 daban、custom_my_daban）",
            code="strategy.playbook.invalid_key",
            detail={"key": key},
        )
    return key


def validate_name(name: Any, *, code: str, label: str, max_length: int = 64) -> str:
    if not isinstance(name, str) or not name.strip():
        raise InvalidArgument(f"{label}不能为空", code=code)
    value = name.strip()
    if len(value) > max_length:
        raise InvalidArgument(f"{label}最长 {max_length} 字符", code=code)
    return value


def validate_source(source: Any, allowed: frozenset[str], *, code: str) -> str:
    if source not in allowed:
        raise InvalidArgument(
            f"source 只能是 {'/'.join(sorted(allowed))}",
            code=code,
            detail={"source": source},
        )
    return str(source)


def validate_status(status: Any, *, code: str) -> str:
    if status not in STATUSES:
        raise InvalidArgument(
            f"status 只能是 {'/'.join(sorted(STATUSES))}",
            code=code,
            detail={"status": status},
        )
    return str(status)


def _as_decimal(value: Any, *, field_name: str, code: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InvalidArgument(f"{field_name} 必须是数字", code=code, detail={"field": field_name})
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise InvalidArgument(
            f"{field_name} 必须是数字", code=code, detail={"field": field_name}
        ) from exc


def _as_number(value: Decimal) -> int | float:
    """JSON 里整数就存整数（max_trades_per_day 5 而不是 5.0）。"""
    return int(value) if value == value.to_integral_value() else float(value)


def validate_template(template: Any) -> dict[str, Any]:
    """声明式模板校验：只要求可执行所需的最小结构（见 `docs/risk-control.md` §四）。"""
    code = "strategy.playbook.invalid_template"
    if not isinstance(template, dict) or not template:
        raise InvalidArgument("template 必须是非空对象", code=code)
    missing = [key for key in TEMPLATE_REQUIRED_KEYS if template.get(key) is None]
    if missing:
        raise InvalidArgument(
            f"template 缺必填键：{', '.join(missing)}", code=code, detail={"missing": missing}
        )
    mode = template["mode"]
    if not isinstance(mode, str) or not mode.strip():
        raise InvalidArgument("template.mode 必须是非空字符串", code=code)

    sizing = _as_decimal(template["sizing_pct"], field_name="template.sizing_pct", code=code)
    if not Decimal(0) < sizing <= Decimal(100):
        raise InvalidArgument(
            "template.sizing_pct 必须在 (0, 100] 区间（百分数，20 = 两成仓）",
            code=code,
            detail={"sizing_pct": str(sizing)},
        )

    stop = _as_decimal(template["stop_loss_pct"], field_name="template.stop_loss_pct", code=code)
    if stop >= 0:
        raise InvalidArgument(
            "template.stop_loss_pct 必须是负数（-5 表示亏 5% 走）",
            code=code,
            detail={"stop_loss_pct": str(stop)},
        )

    take_profit = template.get("take_profit_pct")
    if take_profit is not None:
        _as_decimal(take_profit, field_name="template.take_profit_pct", code=code)
    if "preset_subscriptions" in template:
        checked = dict(template)
        checked["preset_subscriptions"] = validate_preset_subscriptions(
            template["preset_subscriptions"], code=code
        )
        return checked
    return dict(template)


def resolve_mandate_defaults(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """把配置中心读到的 `risk.default.*` 合到兜底常量上（配置优先，缺行用兜底）。

    `overrides` 的键是**配置键**（`risk.default.max_position_pct`），值原样保留——
    类型/区间校验统一由 `normalize_mandate` 做，这里不做第二套。
    """
    resolved = dict(DEFAULT_MANDATE)
    for field_name, key in MANDATE_CONFIG_KEYS.items():
        value = (overrides or {}).get(key)
        if value is not None:
            resolved[field_name] = value
    return resolved


def normalize_mandate(payload: Any, *, defaults: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """mandate 校验复用 identity 的 `Mandate`（(0,1] 比例、trades>=0）。

    `defaults` 只在**新建角色**时传：缺字段（或显式传 None）用它补齐，不报错——
    管理员配角色时只想改一个数，不该被迫把四个都写一遍。更新角色不传 defaults，
    缺字段仍然是错误（「改成什么就什么」）。补齐后照旧逐项校验。
    """
    code = "strategy.role.invalid_mandate"
    if payload is None and defaults is not None:
        payload = {}
    if not isinstance(payload, dict):
        raise InvalidArgument("mandate 必须是对象", code=code)
    missing = [name for name in MANDATE_FIELDS if payload.get(name) is None]
    if missing:
        if defaults is None:
            raise InvalidArgument(
                f"mandate 缺字段：{', '.join(missing)}", code=code, detail={"missing": missing}
            )
        payload = {
            **defaults,
            **{name: value for name, value in payload.items() if value is not None},
        }
        missing = [name for name in MANDATE_FIELDS if payload.get(name) is None]
        if missing:
            raise InvalidArgument(
                f"mandate 缺字段：{', '.join(missing)}", code=code, detail={"missing": missing}
            )

    raw = {
        name: _as_decimal(payload[name], field_name=f"mandate.{name}", code=code)
        for name in MANDATE_FIELDS
    }
    trades = raw["max_trades_per_day"]
    if trades != trades.to_integral_value():
        raise InvalidArgument("mandate.max_trades_per_day 必须是整数", code=code)
    try:
        Mandate(
            max_position_pct=raw["max_position_pct"],
            max_gross_pct=raw["max_gross_pct"],
            max_daily_loss_pct=raw["max_daily_loss_pct"],
            max_trades_per_day=int(trades),
        )
    except ValueError as exc:
        raise InvalidArgument(f"mandate 不合法：{exc}", code=code) from exc
    if raw["max_position_pct"] > raw["max_gross_pct"]:
        raise InvalidArgument(
            "max_position_pct 不能大于 max_gross_pct（单票上限超过总仓上限没有意义）",
            code=code,
            detail={
                "max_position_pct": str(raw["max_position_pct"]),
                "max_gross_pct": str(raw["max_gross_pct"]),
            },
        )

    normalized: dict[str, Any] = {
        name: _as_number(raw[name]) for name in MANDATE_FIELDS if name not in RATIO_FIELDS
    }
    normalized.update({name: float(raw[name]) for name in RATIO_FIELDS})
    normalized["max_trades_per_day"] = int(trades)
    return {name: normalized[name] for name in MANDATE_FIELDS}


def _string_list(values: Any, *, code: str, label: str) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        raise InvalidArgument(f"{label} 必须是字符串数组", code=code)
    return [item.strip() for item in values if item.strip()]


def check_allowed_playbooks(values: Any) -> tuple[list[str], list[str]]:
    """`allowed_playbooks` 做**软校验**：格式不对只给 warning，不拦保存。

    为什么软：自定义打法（`custom_*`）本来就不在预设表里，硬拦会让「先建角色、
    后建打法」的正常顺序失败；真正的越权拒单在交易风控做（`risk.mandate.playbook`）。
    """
    code = "strategy.role.invalid_playbooks"
    items = _string_list(values, code=code, label="allowed_playbooks")
    warnings = [
        f"allowed_playbooks 里的 {item!r} 不是合法 playbook key，已按原样保存"
        for item in items
        if not PLAYBOOK_KEY_RE.match(item)
    ]
    return list(dict.fromkeys(items)), warnings


def validate_forbidden(values: Any) -> list[str]:
    return _string_list(values, code="strategy.role.invalid_forbidden", label="forbidden")


def validate_tags(values: Any) -> tuple[list[str], list[str]]:
    """角色标签软校验：`游资` / `基金经理` / `短线` 这类展示用分类，不参与风控判定。

    结构坏（非字符串数组）才拦保存；空串直接剔除、超长元素丢弃并给 warning，
    与 `allowed_playbooks` 的软校验口径一致。去重保序。
    """
    code = "strategy.role.invalid_tags"
    if values is None:
        return [], []
    if not isinstance(values, list) or any(not isinstance(item, str) for item in values):
        raise InvalidArgument("tags 必须是字符串数组", code=code)
    warnings: list[str] = []
    cleaned: list[str] = []
    for item in values:
        text = item.strip()
        if not text:
            continue
        if len(text) > TAG_MAX_LENGTH:
            warnings.append(f"tags 里的 {text[:8]!r}… 超过 {TAG_MAX_LENGTH} 字符，已丢弃")
            continue
        cleaned.append(text)
    return list(dict.fromkeys(cleaned)), warnings


def validate_preset_subscriptions(
    values: Any, *, code: str = "strategy.role.invalid_preset_subscriptions"
) -> list[str]:
    """角色/打法「带出的预设事件订阅」：已注册事件类型或 `域.*` 通配。

    与 `shared/events` 的 `_validate_on` 同一口径（同一份 `EVENT_SEVERITY` 注册表），
    但**允许为空**——预设只是默认建议，没有预设的角色合法（用户自己订阅即可）。
    未知类型一律拦保存：预设会直接写进 `wake_policy`，静默丢一条等于悄悄少一个唤醒源。
    """
    if values is None:
        return []
    if isinstance(values, (str, bytes)) or not isinstance(values, list):
        raise InvalidArgument("preset_subscriptions 必须是字符串数组", code=code)
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise InvalidArgument("preset_subscriptions 里的每一项都必须是字符串", code=code)
        pattern = item.strip()
        if not pattern:
            continue
        if not _known_event_pattern(pattern):
            raise InvalidArgument(
                f"未知事件类型 {pattern!r}；只能是已注册类型或 `域.*` 通配",
                code=code,
            )
        if pattern not in cleaned:
            cleaned.append(pattern)
    return cleaned


def _known_event_pattern(pattern: str) -> bool:
    """已注册类型，或至少命中一个已注册类型的 `xxx.*` 通配。"""
    if is_registered(pattern):
        return True
    if pattern.endswith(".*"):
        prefix = pattern[:-1]
        return any(event_type.startswith(prefix) for event_type in EVENT_SEVERITY)
    return False


def validate_brief(value: Any) -> dict[str, str] | None:
    """校验 brief（固定 5 区块的长文本说明）。

    只拦「结构坏」：非 dict、值非 str、单段超长；未知键**丢弃并记 warning**（不拦保存）。
    空串/纯空白视为未填、直接剔除；全空返回 None，方便数据库存 NULL。
    内容本身不做任何审查——brief 是软指导，硬约束仍在 mandate。
    """
    code = "strategy.brief.invalid"
    if value is None:
        return None
    if not isinstance(value, dict):
        raise InvalidArgument("brief 必须是对象", code=code)

    unknown = [key for key in value if key not in BRIEF_SECTIONS]
    if unknown:
        _brief_logger.warning(
            "strategy.brief.unknown_sections_dropped",
            extra={"sections": unknown, "allowed": list(BRIEF_SECTIONS)},
        )

    normalized: dict[str, str] = {}
    for section in BRIEF_SECTIONS:
        if section not in value:
            continue
        text = value[section]
        if not isinstance(text, str):
            raise InvalidArgument(
                f"brief.{section} 必须是字符串", code=code, detail={"section": section}
            )
        stripped = text.strip()
        if len(stripped) > BRIEF_SECTION_MAX_LENGTH:
            raise InvalidArgument(
                f"brief.{section} 最长 {BRIEF_SECTION_MAX_LENGTH} 字符",
                code=code,
                detail={"section": section},
            )
        if stripped:
            normalized[section] = stripped
    return normalized or None


def validate_seed_files(value: Any) -> dict[str, str]:
    """校验角色初始工作区文件：路径必须是工作区允许路径，正文必须是字符串。

    只校验结构与路径，不执行任何落盘；真正写入只在 agent 首次绑定角色时进行，
    且只补缺失文件（见 `agent.application.role_seed`）。
    """
    code = "strategy.role.invalid_seed_files"
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidArgument("seed_files 必须是对象（路径 → 正文）", code=code)
    cleaned: dict[str, str] = {}
    for raw_path, content in value.items():
        if not isinstance(raw_path, str):
            raise InvalidArgument("seed_files 的路径必须是字符串", code=code)
        if not isinstance(content, str):
            raise InvalidArgument(
                f"seed_files[{raw_path!r}] 的正文必须是字符串",
                code=code,
                detail={"path": raw_path},
            )
        try:
            path = normalize_memory_path(raw_path)
            ensure_memory_path_writable(path)
            if is_session_path(path):
                raise InvalidArgument(
                    "会话摘要由服务端生成，不能作为角色种子",
                    code="memory.server_generated",
                )
        except InvalidArgument as exc:
            raise InvalidArgument(
                f"seed_files 路径不合法：{raw_path!r}（{exc.message}）",
                code=code,
                detail={"path": raw_path, "reason": exc.message},
            ) from exc
        if path in cleaned:
            raise InvalidArgument(
                f"seed_files 含重复路径：{path}",
                code=code,
                detail={"path": path},
            )
        if len(content.encode("utf-8")) > MAX_MEMORY_FILE_BYTES:
            raise InvalidArgument(
                f"seed_files[{path!r}] 超过单文件上限 {MAX_MEMORY_FILE_BYTES} 字节",
                code=code,
                detail={"path": path},
            )
        cleaned[path] = content
    return cleaned


def validate_seed_version(value: Any) -> int:
    code = "strategy.role.invalid_seed_version"
    if value is None:
        return 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidArgument("seed_version 必须是 >=1 的整数", code=code)
    return value


def validate_mentor_benchmark(value: Any) -> dict[str, Any]:
    """导师基准元数据：仅要求是对象（结构随数据源演进，不做过度约束）。"""
    code = "strategy.role.invalid_mentor_benchmark"
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidArgument("mentor_benchmark 必须是对象", code=code)
    return dict(value)


def validate_evaluation_contract(value: Any) -> dict[str, Any]:
    """评估契约：只校验最关键的 mode 与几个基础类型，其余字段宽松保留。"""
    code = "strategy.role.invalid_evaluation_contract"
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise InvalidArgument("evaluation_contract 必须是对象", code=code)
    contract = dict(value)
    mode = contract.get("mode")
    if mode is not None:
        if not isinstance(mode, str) or mode.strip() not in EVALUATION_MODES:
            raise InvalidArgument(
                "evaluation_contract.mode 只能是 apprentice / self_created / hybrid",
                code=code,
                detail={"mode": mode},
            )
        contract["mode"] = mode.strip()
    for key in ("min_sample", "window"):
        number = contract.get(key)
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, int) or number < 1
        ):
            raise InvalidArgument(f"evaluation_contract.{key} 必须是正整数", code=code)
    enabled = contract.get("style_similarity_enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise InvalidArgument("evaluation_contract.style_similarity_enabled 必须是布尔值", code=code)
    metric = contract.get("primary_metric")
    if metric is not None and not isinstance(metric, str):
        raise InvalidArgument("evaluation_contract.primary_metric 必须是字符串", code=code)
    return contract


def _optional_text(value: Any, *, label: str, max_length: int = 200) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidArgument(f"{label} 必须是字符串", code="strategy.invalid_argument")
    text = value.strip()
    if len(text) > max_length:
        raise InvalidArgument(f"{label}最长 {max_length} 字符", code="strategy.invalid_argument")
    return text or None


def validate_template_key(value: Any) -> str | None:
    """启动包模板 key：None/空串 → None；超长或非字符串报错。"""
    return _optional_text(value, label="template_key", max_length=64)


def validate_visibility(value: Any, *, code: str) -> str:
    """可见性：只能是 private / public（role 与 playbook 同一错误码口径）。"""
    if value not in VISIBILITIES:
        raise InvalidArgument("visibility 只能是 private / public", code=code)
    return str(value)


def is_visible_to_user(
    *,
    source: str,
    owner_user_id: UUID | None,
    viewer_user_id: UUID | None,
    viewer_is_admin: bool = False,
    visibility: str = "private",
) -> bool:
    """用户私有资源（role / playbook）的可见性：`visibility=public` 才给其他登录用户看。

    预设条目是公共基线；`source=user` 且 `user_id` 为空的历史行沿用旧口径
    （公共基线），避免升级后已有角色/打法从列表里消失。

    **可见 ≠ 可改**：改/删仍只认归属用户或管理员（见 `_owns`，application 层）。
    """
    if viewer_is_admin:
        return True
    if source == "preset":
        return True
    if visibility == "public":
        return True
    if source == "user" and owner_user_id is None:
        return True
    return owner_user_id is not None and owner_user_id == viewer_user_id


# ------------------------------------------------------------------ 实体


@dataclass(frozen=True, slots=True)
class Playbook:
    """一套打法模板。`source=agent` 时 `agent_id` 记生成者，归属看 `user_id`。

    自定义规则写在 `template`（声明式 JSON）里，不新增表/列；内置 9 种与用户
    新建的打法共用同一结构（mode / entry / entry_window / sizing_pct /
    stop_loss_pct / take_profit_pct / exit / notes）。
    """

    key: str
    name: str
    template: dict[str, Any]
    source: str = "user"
    description: str | None = None
    version: int = 1
    agent_id: UUID | None = None
    #: 归属用户：打法与角色一样是用户私有资源，同一用户名下所有 agent 都能选用。
    user_id: UUID | None = None
    #: 可见性 private（默认，仅归属用户）/ public（其他登录用户只读可选）。
    visibility: str = "private"
    status: str = "active"
    #: 旧分享开关，保留与 visibility 同步（public ⇔ shared=True），供旧接口兼容。
    shared: bool = False
    id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "key": self.key,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "source": self.source,
            "shared": self.shared,
            "status": self.status,
            # 列表也要能判断「是不是我自己建的」：来源 agent 与归属用户都返回。
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "visibility": self.visibility,
        }

    def to_payload(self) -> dict[str, Any]:
        payload = self.to_summary()
        payload.update(
            {
                "template": self.template,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }
        )
        return payload


@dataclass(frozen=True, slots=True)
class PlaybookVersion:
    """打法某一版本的只读快照（`playbook_version`，只追加不覆盖）。

    交易日志用 `(playbook_key, version)` 关联到决策当时的具体版本；
    旧版本保留可追溯，见 `docs/trade-journal.md` §二。
    """

    playbook_key: str
    version: int
    name: str
    template: dict[str, Any]
    description: str | None = None
    #: 为什么改成这一版；历史回填基线为空。
    change_reason: str | None = None
    effective_at: datetime | None = None
    created_by: str | None = None
    id: int | None = None
    created_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "playbook_key": self.playbook_key,
            "version": self.version,
            "name": self.name,
            "template": self.template,
            "description": self.description,
            "change_reason": self.change_reason,
            "effective_at": self.effective_at,
            "created_by": self.created_by,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class Role:
    """授权对象模板：mandate（硬约束）+ 允许打法 + 风格。"""

    name: str
    mandate: dict[str, Any]
    allowed_playbooks: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    style: str | None = None
    horizon: str | None = None
    brief: dict[str, str] | None = None
    tags: list[str] = field(default_factory=list)  # 展示用分类标签：游资/基金经理/短线…
    #: 绑定这个角色时**带出**的预设事件订阅（只是默认值：用户/agent 之后可随意增删）。
    preset_subscriptions: list[str] = field(default_factory=list)
    #: 角色类型（item 111 / S2，见 `docs/role-kinds.md`）：trading/research/risk/review。
    #: 存量 20 个预设回填成 trading，行为不变。
    kind: str = KIND_TRADING
    #: 这个角色能用哪些能力（`market.read` / `trading.write` …，`*` = 全量）。
    #: MCP tools/list 与 REST 下单闸门都读它——**权限在数据里，不在 prompt 里**。
    capabilities: list[str] = field(default_factory=lambda: [CAP_ALL])
    #: 是否允许开仓。非交易角色恒 false（`resolve_trading_enabled` 拦自相矛盾的行）。
    trading_enabled: bool = True
    #: 日预算（token/次数/成本），None = 不限；S3 运行档案读它。
    budget: dict[str, Any] = field(default_factory=dict)
    #: 怎么跑：单轮超时 / 每日唤醒上限 / 单轮 token 上限 / 检查点 / 续跑 / 模型覆盖。
    run_profile: dict[str, Any] = field(default_factory=dict)
    #: 交付什么：deliverable / format / sections / requires_evidence。
    output_contract: dict[str, Any] = field(default_factory=dict)
    #: 角色首次绑定到 agent 时写入工作区的初始文件（路径 → 正文，只在文件不存在时落盘）。
    seed_files: dict[str, str] = field(default_factory=dict)
    #: 初始种子版本；模板升级不覆盖 agent 已改过的文件，仅用于审计追踪。
    seed_version: int = 1
    #: 导师/席位基准元数据（外部参照，仅统计参考不做强制约束）。
    mentor_benchmark: dict[str, Any] = field(default_factory=dict)
    #: 评估契约：mode / min_sample / window / primary_metric / style_similarity_enabled…
    evaluation_contract: dict[str, Any] = field(default_factory=dict)
    #: 创建该角色时使用的启动包模板 key（apprentice/self_created/hybrid），非模板创建为 None。
    template_key: str | None = None
    source: str = "user"
    agent_id: UUID | None = None  # source=agent 时记创建者 agent，仅作来源标记
    #: 归属用户：角色是用户私有资源，同一用户名下所有 agent 都可选用。
    user_id: UUID | None = None
    #: 可见性 private（默认，仅本人）/ public（其他登录用户只读可选）。
    visibility: str = "private"
    status: str = "active"
    #: 旧分享开关，保留与 visibility 同步（public ⇔ shared=True），供旧接口兼容。
    shared: bool = False
    id: int | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "mandate": self.mandate,
            "allowed_playbooks": self.allowed_playbooks,
            "forbidden": self.forbidden,
            "style": self.style,
            "horizon": self.horizon,
            "brief": self.brief,
            "tags": self.tags,
            "preset_subscriptions": self.preset_subscriptions,
            "kind": self.kind,
            "capabilities": self.capabilities,
            "trading_enabled": self.trading_enabled,
            "budget": self.budget,
            "run_profile": self.run_profile,
            "output_contract": self.output_contract,
            "seed_files": self.seed_files,
            "seed_version": self.seed_version,
            "mentor_benchmark": self.mentor_benchmark,
            "evaluation_contract": self.evaluation_contract,
            "template_key": self.template_key,
            "source": self.source,
            "agent_id": self.agent_id,
            "user_id": self.user_id,
            "visibility": self.visibility,
            "status": self.status,
            "shared": self.shared,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def build_role(
    *,
    name: Any,
    mandate: Any,
    allowed_playbooks: Any = None,
    forbidden: Any = None,
    style: Any = None,
    horizon: Any = None,
    brief: Any = None,
    tags: Any = None,
    preset_subscriptions: Any = None,
    kind: Any = None,
    capabilities: Any = None,
    trading_enabled: Any = None,
    budget: Any = None,
    run_profile: Any = None,
    output_contract: Any = None,
    seed_files: Any = None,
    seed_version: Any = None,
    mentor_benchmark: Any = None,
    evaluation_contract: Any = None,
    template_key: Any = None,
    source: Any = "user",
    agent_id: UUID | None = None,
    user_id: UUID | None = None,
    visibility: Any = "private",
    status: Any = "active",
    role_id: int | None = None,
    mandate_defaults: Mapping[str, Any] | None = None,
) -> tuple[Role, list[str]]:
    """校验并组装 Role；返回（实体, 软校验 warning）。

    `mandate_defaults` 只有新建角色时传（初始配额），更新时留 None 走严格校验。
    """
    code = "strategy.role.invalid_name"
    checked_name = validate_name(name, code=code, label="role name")
    checked_source = validate_source(source, ROLE_SOURCES, code="strategy.role.invalid_source")
    checked_visibility = validate_visibility(visibility, code="strategy.role.invalid_visibility")
    checked_status = validate_status(status, code="strategy.role.invalid_status")
    playbooks, warnings = check_allowed_playbooks(allowed_playbooks)
    checked_tags, tag_warnings = validate_tags(tags)
    checked_kind = validate_kind(kind)
    return (
        Role(
            name=checked_name,
            mandate=normalize_mandate(mandate, defaults=mandate_defaults),
            allowed_playbooks=playbooks,
            forbidden=validate_forbidden(forbidden),
            style=_optional_text(style, label="style"),
            horizon=_optional_text(horizon, label="horizon", max_length=32),
            brief=validate_brief(brief),
            tags=checked_tags,
            preset_subscriptions=validate_preset_subscriptions(preset_subscriptions),
            kind=checked_kind,
            capabilities=resolve_capabilities(capabilities, checked_kind),
            trading_enabled=resolve_trading_enabled(checked_kind, trading_enabled),
            budget=resolve_budget(budget, checked_kind),
            run_profile=resolve_run_profile(run_profile, checked_kind),
            output_contract=resolve_output_contract(output_contract, checked_kind),
            seed_files=validate_seed_files(seed_files),
            seed_version=validate_seed_version(seed_version),
            mentor_benchmark=validate_mentor_benchmark(mentor_benchmark),
            evaluation_contract=validate_evaluation_contract(evaluation_contract),
            template_key=validate_template_key(template_key),
            source=checked_source,
            agent_id=agent_id if checked_source == "agent" else None,
            user_id=user_id,
            visibility=checked_visibility,
            shared=checked_visibility == "public",
            status=checked_status,
            id=role_id,
        ),
        warnings + tag_warnings,
    )


__all__ = [
    "BRIEF_SECTIONS",
    "BRIEF_SECTION_MAX_LENGTH",
    "DEFAULT_MANDATE",
    "EVALUATION_MODES",
    "MANDATE_CONFIG_KEYS",
    "MANDATE_FIELDS",
    "PLAYBOOK_KEY_RE",
    "PLAYBOOK_SOURCES",
    "PRESET_PLAYBOOK_KEYS",
    "ROLE_SOURCES",
    "STATUSES",
    "TAG_MAX_LENGTH",
    "TEMPLATE_REQUIRED_KEYS",
    "VISIBILITIES",
    "Playbook",
    "PlaybookVersion",
    "Role",
    "build_role",
    "check_allowed_playbooks",
    "is_visible_to_user",
    "normalize_mandate",
    "resolve_mandate_defaults",
    "validate_brief",
    "validate_evaluation_contract",
    "validate_forbidden",
    "validate_mentor_benchmark",
    "validate_name",
    "validate_playbook_key",
    "validate_preset_subscriptions",
    "validate_seed_files",
    "validate_seed_version",
    "validate_source",
    "validate_status",
    "validate_tags",
    "validate_template",
    "validate_template_key",
    "validate_visibility",
]
