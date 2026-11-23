"""配置中心领域模型（`docs/config-and-decoupling.md` §四 / §六，`docs/admin-console.md` §3.3）。

④类可调参数落 `config` 表，一行一个 `(key, scope)`。读走配置服务（分层合并 + 校验 +
缓存），写由后台配置中心完成并落审计。本模块只放**不依赖任何框架**的实体、口径与校验，
所以能脱离数据库单测。

口径：
- ②类交易所规则 / ③类平台默认值**不**进 `config` 表（写死 + 单测），后台只给只读说明；
- `risk.kill_switch` 虽然也在 `config` 表，但它由「风控与运维」页维护，配置中心只读，
  否则直接改原始 JSON 会破坏它的状态机与审计链；
- 变更统一写 `audit_log`：`action=config.update`、`subject_type=config`、`detail={key,scope,old,new}`，
  历史与回滚都从这条 append-only 链上取版本。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.time import to_beijing_iso

# 权限点：迁移 `20261120_b7c1d2e3f4a5_admin_auth` 已种子，不新增
READ_PERMISSION = "config:param:read"
WRITE_PERMISSION = "config:param:write"
ROLLBACK_PERMISSION = "config:param:rollback"

# 审计口径（历史 / 回滚的版本来源）
AUDIT_ACTION = "config.update"
AUDIT_SUBJECT_TYPE = "config"

SCOPE_GLOBAL = "global"

# 由其它模块管理、配置中心只读的运行时键
RESERVED_KEYS: dict[str, str] = {
    "risk.kill_switch": "紧急停止开关由「风控与运维」页管理，配置中心只读",
}

MAX_KEY_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 500
MAX_REASON_LENGTH = 200

# 键：`group.name` 起，允许数字段（如 `contest.3.entry_fee`）
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+$")
# scope：`global` / `role` / `env` / 具体 agent id 等，宽松但拒绝空值与路径分隔符
_SCOPE_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_GROUP_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ConfigValueType(StrEnum):
    """值的类型标签。编辑时按它校验，避免「数值写成字符串」这类静默错配。"""

    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    STR = "str"
    LIST = "list"
    DICT = "dict"
    JSON = "json"  # 结构化任意值（dict / list）


def is_reserved(key: str) -> bool:
    return key in RESERVED_KEYS


def group_of(key: str) -> str:
    """分组 = 键的第一段（`risk.kill_switch` → `risk`）。"""
    return key.split(".", 1)[0]


def validate_key(key: str) -> str:
    if not key or len(key) > MAX_KEY_LENGTH or not _KEY_RE.fullmatch(key):
        raise InvalidArgument(
            f"配置键不合法：{key!r}（需形如 group.name，小写字母/数字/下划线，至少一段）",
            code="config.invalid_key",
        )
    return key


def validate_scope(scope: str) -> str:
    if not scope or not _SCOPE_RE.fullmatch(scope):
        raise InvalidArgument(
            f"scope 不合法：{scope!r}", code="config.invalid_scope"
        )
    return scope


def validate_group(group: str) -> str:
    if not group or not _GROUP_RE.fullmatch(group):
        raise InvalidArgument(
            f"group 不合法：{group!r}", code="config.invalid_group"
        )
    return group


def infer_value_type(value: Any) -> str:
    """从 Python 值推类型；bool 必须先于 int 判断（`isinstance(True, int)` 为真）。"""
    if isinstance(value, bool):
        return ConfigValueType.BOOL
    if isinstance(value, int):
        return ConfigValueType.INT
    if isinstance(value, float):
        return ConfigValueType.FLOAT
    if isinstance(value, str):
        return ConfigValueType.STR
    if isinstance(value, list):
        return ConfigValueType.LIST
    if isinstance(value, dict):
        return ConfigValueType.DICT
    return ConfigValueType.JSON


def validate_value(value: Any, value_type: str) -> Any:
    """校验值类型，返回原值。`None` 一律拒绝——配置项没有「空值」语义。"""
    if value is None:
        raise InvalidArgument("配置值不能为空", code="config.value_required")
    try:
        vt = ConfigValueType(value_type)
    except ValueError as exc:
        raise InvalidArgument(
            f"value_type 不合法：{value_type!r}，可选 {[t.value for t in ConfigValueType]}",
            code="config.invalid_value_type",
        ) from exc

    matched = {
        ConfigValueType.INT: lambda v: isinstance(v, int) and not isinstance(v, bool),
        ConfigValueType.FLOAT: lambda v: isinstance(v, (int, float))
        and not isinstance(v, bool),
        ConfigValueType.BOOL: lambda v: isinstance(v, bool),
        ConfigValueType.STR: lambda v: isinstance(v, str),
        ConfigValueType.LIST: lambda v: isinstance(v, list),
        ConfigValueType.DICT: lambda v: isinstance(v, dict),
        ConfigValueType.JSON: lambda v: isinstance(v, (dict, list)),
    }[vt](value)
    if not matched:
        raise InvalidArgument(
            f"值类型与 value_type={value_type} 不匹配", code="config.value_type_mismatch"
        )
    return value


def values_equal(left: Any, right: Any) -> bool:
    """JSON 语义相等：`1` 与 `true` 不等（Python 里 `1 == True` 为真，不能直接用）。"""
    try:
        return json.dumps(left, sort_keys=True, ensure_ascii=False) == json.dumps(
            right, sort_keys=True, ensure_ascii=False
        )
    except (TypeError, ValueError):  # 非 JSON 值兜底
        return left == right


@dataclass(frozen=True, slots=True)
class ConfigEntry:
    """一行配置。`scope` 是分层维度（global / role / env / agent id）。"""

    key: str
    scope: str
    value: Any
    value_type: str
    description: str | None
    updated_by: str | None
    updated_at: datetime | None

    @property
    def group(self) -> str:
        return group_of(self.key)

    @property
    def editable(self) -> bool:
        return not is_reserved(self.key)

    def to_payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "scope": self.scope,
            "value": self.value,
            "value_type": self.value_type,
            "description": self.description,
            "group": self.group,
            "editable": self.editable,
            "readonly_reason": RESERVED_KEYS.get(self.key),
            "updated_by": self.updated_by,
            "updated_at": to_beijing_iso(self.updated_at) if self.updated_at else None,
        }


@dataclass(frozen=True, slots=True)
class ConfigVersion:
    """一次配置变更（来自 `audit_log` 的一条 `config.update`）。"""

    version: int
    key: str
    scope: str
    old_value: Any
    new_value: Any
    value_type: str | None
    description: str | None
    reason: str | None
    actor_id: str
    actor_type: str
    created_at: datetime | None
    rollback_from: int | None = None

    def to_payload(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "key": self.key,
            "scope": self.scope,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "value_type": self.value_type,
            "description": self.description,
            "reason": self.reason,
            "actor_id": self.actor_id,
            "actor_type": self.actor_type,
            "created_at": to_beijing_iso(self.created_at) if self.created_at else None,
            "rollback_from": self.rollback_from,
        }


# ②③类配置的只读说明：后台**不**提供编辑入口，解释为什么改不了。
HARDCODED_CLASSES: tuple[dict[str, Any], ...] = (
    {
        "category": "交易所 / 券商规则（② 写死）",
        "examples": [
            "涨跌停 10% / ST 5% / 创业板与科创板 20% / 北交所 30%",
            "T+1 交收（买入当天不可卖）",
            "申报单位 100 股（科创板 200 股起、1 股递增）",
            "佣金万 2.5 最低 5 元、印花税卖出 0.05%、过户费双边 0.001%",
        ],
        "note": "代码常量 + 精确单测。做成可配置反而可能被误改成 9% / 11%，只能改代码 + 走发布。",
    },
    {
        "category": "平台默认值（③）",
        "examples": [
            "采集频率 / 超时 / 重试",
            "限额默认值",
            "唤醒预算默认值",
        ],
        "note": "代码默认 + 配置 schema 校验，改默认值 = 改代码发布；单 agent / 单场比赛的覆盖值才进配置中心（④）。",
    },
)
