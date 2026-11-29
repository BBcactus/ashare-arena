"""配置差异（item 273-S2a）：把「改前 / 改后」两份配置快照比成变更清单。

**纯函数、零框架依赖**：写入口只负责在同一个事务里把两份快照交进来，判断「改了哪些字段、
要不要重建会话」在这里做——避免每个写入口各写一套判断，让判定边界慢慢漂移
（`docs/design/system-prompt-composition.md` §5.3 / §5.4.3）。

两个口径分开：

- `changed`：给 prompt 的 `config_delta` 与审计看的「改了哪些键」（旧值 → 新值）；
- `rebuild_required`：**只供前端 / 审计展示**。事件本身不携带重建指令，`severity` 也不因它
  变化（统一 P2）——真正要不要换 session 由下一次唤醒比 `rebuild_key` 决定
  （`rebuild_fingerprint` 已经把这些字段算进去了）。

字段白名单 `CONFIG_FIELDS` 与 §5.3 的表一一对应：表里没有的键（status / 在线状态 /
skill 版本 / 全局配置）永远不算 agent 配置变更。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from app.shared.events.domain.models import NewEvent, Severity

#: 单个字段值在 payload 里的字符上限（文本类字段可能很长，给 agent 看的是「变没变」，
#: 不是全文；超了截断并留省略号，避免一条事件把唤醒预算吃穿）。
MAX_VALUE_CHARS = 300

#: `summary` 的字符上限（§5.4.1）：只写「谁在什么时候改了几项、改了哪几个字段」。
MAX_SUMMARY_CHARS = 200


@dataclass(frozen=True, slots=True)
class ConfigField:
    """白名单里的一个字段：中文标签 + 是否根本变更（决定 `rebuild_required`）。"""

    label: str
    rebuild: bool = False


#: 字段 → 标签 / 是否根本变更。键就是 payload 里 `changed[].field` 的值（点号分层，
#: 与 §5.5 渲染模板一致）。**加字段先改这里 + `docs/event-catalog.md`**。
CONFIG_FIELDS: dict[str, ConfigField] = {
    # ---- 根本变更：改变 system 段或权限口径（`rebuild_fingerprint` 已覆盖） ----
    "role": ConfigField("角色", rebuild=True),
    "role_kind": ConfigField("角色类型", rebuild=True),
    "trading_enabled": ConfigField("交易权限", rebuild=True),
    "capabilities": ConfigField("能力", rebuild=True),
    "mandate.max_position_pct": ConfigField("单票上限", rebuild=True),
    "mandate.max_gross_pct": ConfigField("总仓上限", rebuild=True),
    "mandate.max_daily_loss_pct": ConfigField("日亏损线", rebuild=True),
    "mandate.max_trades_per_day": ConfigField("每日交易笔数", rebuild=True),
    "local_tools_allowed": ConfigField("本机工具", rebuild=True),
    "allow_web": ConfigField("出网", rebuild=True),
    "owner_user_id": ConfigField("归属 owner", rebuild=True),
    "competition": ConfigField("参赛关系", rebuild=True),
    "prompt_profile.sections": ConfigField("system 段选择", rebuild=True),
    "prompt_profile.max_chars": ConfigField("角色档位字数上限", rebuild=True),
    # ---- 只通知：只影响文案 / 提醒口径，改 system 只会白烧一次重建 ----
    "playbook": ConfigField("打法"),
    "additional_playbooks": ConfigField("附加打法"),
    "brief.persona": ConfigField("人设"),
    "brief.buy_logic": ConfigField("买入逻辑"),
    "brief.sell_logic": ConfigField("卖出逻辑"),
    "brief.risk_discipline": ConfigField("风控纪律"),
    "brief.notes": ConfigField("注意事项"),
    "style": ConfigField("风格"),
    "horizon": ConfigField("持有周期"),
    "forbidden": ConfigField("禁止事项"),
    "allowed_playbooks": ConfigField("允许打法"),
    "subscriptions.on": ConfigField("订阅"),
    "subscriptions.where": ConfigField("订阅过滤"),
    "subscriptions.priority": ConfigField("订阅优先级"),
    "budget": ConfigField("唤醒预算"),
    "max_held_orders_per_day": ConfigField("自主下单额度"),
    "autoexec_enabled": ConfigField("自动执行"),
    "auto_level": ConfigField("操作档位"),
    "can_write": ConfigField("可写权限"),
    "watch_count": ConfigField("盯盘数量"),
}


@dataclass(frozen=True, slots=True)
class ConfigChange:
    """一个字段的变化：field 是白名单键，label 给 prompt 用，rebuild 给判定用。"""

    field: str
    label: str
    old: Any
    new: Any
    rebuild: bool = False

    def to_payload(self) -> dict[str, Any]:
        """事件 payload 里的形状（§5.4.1：`{field, old, new}`，不加别的键）。"""
        return {"field": self.field, "old": self.old, "new": self.new}


def _clip_text(text: str) -> str:
    """截到 `MAX_VALUE_CHARS` **含省略号**：payload 是给人看的上限，不是切片预算。"""
    if len(text) <= MAX_VALUE_CHARS:
        return text
    return text[: MAX_VALUE_CHARS - 1] + "…"


def _normalize(value: Any) -> Any:
    """把值收敛成可比、可 JSON 化的形状。

    - `Decimal` → 字符串（金额/比例不能变成 float 丢精度）；
    - 列表/元组 → 排序后的字符串列表（订阅、能力这类集合顺序不算变化）；
    - 映射 → 键排序的 dict；
    - 长文本截断到 `MAX_VALUE_CHARS`。
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return _clip_text(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, Mapping):
        return {str(key): _normalize(item) for key, item in sorted(value.items(), key=_key_text)}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return sorted((_normalize(item) for item in value), key=_key_text)
    if isinstance(value, (set, frozenset)):
        return sorted((_normalize(item) for item in value), key=_key_text)
    return _clip_text(str(value))


def _key_text(value: Any) -> str:
    return str(value)


def diff_agent_config(
    before: Mapping[str, Any], after: Mapping[str, Any]
) -> tuple[list[ConfigChange], bool]:
    """比两份扁平快照（键见 `CONFIG_FIELDS`）→ `(changed, rebuild_required)`。

    只比白名单字段：快照里带了别的键（比如 `status`）也不会被当成配置变更。
    两份快照都缺某个键 = 没变化（老服务端不回这个字段时不该凭空报一条变更）。
    """
    changed: list[ConfigChange] = []
    rebuild_required = False
    for field, spec in CONFIG_FIELDS.items():
        old = _normalize(before.get(field))
        new = _normalize(after.get(field))
        if old == new:
            continue
        changed.append(
            ConfigChange(field=field, label=spec.label, old=old, new=new, rebuild=spec.rebuild)
        )
        rebuild_required = rebuild_required or spec.rebuild
    return changed, rebuild_required


def summarize(changes: Sequence[ConfigChange], *, by: str, at: datetime) -> str:
    """一句话摘要（≤200 字）：谁、什么时候、改了几项、改了哪几个字段。"""
    labels = "、".join(dict.fromkeys(change.label for change in changes))
    actor = by or "平台"
    when = at.strftime("%H:%M")
    text = f"{when} {actor} 改了 {len(changes)} 项配置：{labels}"
    if len(text) <= MAX_SUMMARY_CHARS:
        return text
    return text[: MAX_SUMMARY_CHARS - 1] + "…"


def config_changed_event(
    *,
    agent_id: UUID,
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    by: str,
    at: datetime,
    origin: str = "rule",
) -> NewEvent | None:
    """配置变更事件（§5.4.1）；没有任何白名单字段变化时返回 `None`（不发空事件）。

    `target_agent_id` 是投递定向键（`matching.targeted_away` 只认它）：配置变更只叫醒
    被改的那个 agent，不吵醒同一 owner 的其他 agent。
    """
    changed, rebuild_required = diff_agent_config(before, after)
    if not changed:
        return None
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "target_agent_id": agent_id,
        "changed": [change.to_payload() for change in changed],
        # 只给前端 / 审计展示：事件不携带重建指令，severity 也不因它变化（统一 P2）
        "rebuild_required": rebuild_required,
        "summary": summarize(changed, by=by, at=at),
        "by": by,
        "at": at.isoformat(),
    }
    return NewEvent(
        type="agent.config_changed",
        subject_type="agent",
        subject_id=str(agent_id),
        payload=payload,
        dedupe_key=f"agentcfg:{agent_id}:{int(at.timestamp() * 1000)}",
        origin=origin,
        severity=int(Severity.P2),
        as_of=at,
    )
