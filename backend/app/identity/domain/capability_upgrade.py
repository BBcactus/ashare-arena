"""平台能力升级记录与告知（skill / listener）。

**为什么要有这张表**：`SkillSyncer` / `updater` 只做本机文件切换，`bridge_channel`
只存「此刻」的 `listener_version` / `skill_version`。执行端同步成功 ≠ agent 知道
「平台刚给我升级了什么」：旧版本被覆盖后没人留下历史，agent 下一轮 prompt 里也没有
任何痕迹。这里只补一条轻量闭环，不做大版本管理系统：

- 每条记录是一个 agent 的某个组件（`skill` / `listener`）真实观察到的版本**变化**：
  `from_version`（NULL = 首次观测基线，不是升级）→ `to_version`，观察时刻 `observed_at`。
- 不记录本机路径 / 环境变量 / 密钥 / 文件修改时间；`source` 只标可信的观察入口
  （目前只有心跳 `heartbeat`）。
- 基线只建一行（`seq=0`）、不产生升级告知；重复同版本心跳幂等；真的 A→B（含回滚）
  才写一行（`seq` 递增）。去重按**版本变化序列**而不是 `(from, to)` 二元组：同一状态
  连续重复心跳只记一次、不重复事件；离开后再次回到同一转换（A→B→A→B）是新的一步，
  得到新 `seq`、新记录与新事件；`observed_at` 早于最新记录的乱序心跳不推进、
  不回退 `latest`（宁可不记也不造假）。
- 升级告知只对受影响的 agent：系统在它**下一次正常被唤醒**时把未送达的升级记录
  挂到本轮 prompt 动态段，本轮成功收尾才标 `delivered_at`；取消/失败/超时下一轮
  继续补发，不额外唤醒模型、不占唤醒预算、不依赖手动订阅、不广播给无关 agent。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.shared.kernel.time import to_beijing_iso

COMPONENT_SKILL = "skill"
COMPONENT_LISTENER = "listener"
COMPONENTS: tuple[str, ...] = (COMPONENT_SKILL, COMPONENT_LISTENER)

#: 目前唯一的可信观察入口：listener 心跳自报（`bridge_channel` 同源字段）。
SOURCE_HEARTBEAT = "heartbeat"

#: 说明里引用的仓库事实来源；不生成能力承诺，只指路。
UPGRADE_DOCS_REFERENCE = "docs/changelog.md"

#: 版本号形状闸：心跳 body 是外部输入，版本串会进库并注入 prompt。只认常见版本
#: 字符与有限长度；空串/换行/控制字符一律丢（返回空串 = 不参与记录/展示）。
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+~-]{0,63}$")

#: 心跳 body 里的 `skill_version` 是 `package_version()` 产出的
#: `<listener 版本>.<8 位 hex>`；listener 版本是 `<major>.<minor>.<patch>`。两者都
#: 落在上面的字符集里，不需要额外分模式校验。
_VERSION_MAX_CHARS = 64


def clean_version(value: object) -> str:
    """把外部来的版本串收成可安全落库/注入 prompt 的形状；不合法返回空串。"""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or not _VERSION_RE.match(text):
        return ""
    return text


def component_of(component: str) -> str | None:
    return component if component in COMPONENTS else None


def component_label(component: str) -> str:
    """面向 owner / admin 的中文组件名；未知值原样返回（不丢信息）。"""
    return {
        COMPONENT_SKILL: "skill 技能包",
        COMPONENT_LISTENER: "listener 执行端",
    }.get(component, component)


def describe_upgrade(component: str, from_version: str, to_version: str) -> str:
    """给 agent 看的一句事实说明。

    只说可核实的版本变化与文档入口，**不生成/不编造新能力承诺**：仓库没有按版本
    查询能力说明的可靠索引，硬写「新增了 X」在 changelog 没写清时就是幻觉来源。
    """
    if component == COMPONENT_SKILL:
        return (
            f"{component_label(component)}从 {from_version} 更新到 {to_version}："
            f"本机 skill 文档已随包同步；具体变化以仓库 {UPGRADE_DOCS_REFERENCE} 与当前工具/说明文档为准。"
        )
    if component == COMPONENT_LISTENER:
        return (
            f"{component_label(component)}从 {from_version} 更新到 {to_version}："
            f"本地执行端已切换；具体变化以仓库 {UPGRADE_DOCS_REFERENCE} 与当前工具/说明文档为准。"
        )
    return (
        f"{component} 从 {from_version} 更新到 {to_version}；"
        f"具体变化以仓库 {UPGRADE_DOCS_REFERENCE} 为准。"
    )


@dataclass(frozen=True, slots=True)
class CapabilityUpgradeRecord:
    """`agent_capability_upgrade` 的一行（不动点快照）。"""

    id: int
    agent_id: UUID
    component: str
    from_version: str | None
    to_version: str
    observed_at: datetime
    #: 每 (agent, component) 内的变化序号：0 = 基线，1..N = 按观察顺序的真实变化。
    seq: int = 0
    source: str | None = None
    claimed_run_id: int | None = None
    claimed_at: datetime | None = None
    delivered_at: datetime | None = None

    @property
    def is_baseline(self) -> bool:
        return self.from_version is None

    @property
    def is_delivered(self) -> bool:
        return self.delivered_at is not None


def upgrade_payload(record: CapabilityUpgradeRecord) -> dict[str, object]:
    """只读 API 的一行（用户端与 Admin 共用；不含路径/密钥/内部状态）。"""
    return {
        "component": record.component,
        "component_label": component_label(record.component),
        "from_version": record.from_version,
        "to_version": record.to_version,
        "observed_at": to_beijing_iso(record.observed_at),
        "delivered_at": (
            to_beijing_iso(record.delivered_at)
            if record.delivered_at is not None
            else None
        ),
        "source": record.source,
        "description": describe_upgrade(
            record.component,
            record.from_version or "",
            record.to_version,
        ),
    }


def notice_payload(record: CapabilityUpgradeRecord) -> dict[str, object]:
    """挂到本轮唤醒回执（`item["capability_upgrades"]`）的一条待告知。

    服务端统一渲染好标题/摘要文本，listener 只原样转述（与 `quiet_backlog` 同口径；
    listener 不二次加工业务）。
    """
    return {
        "id": record.id,
        "component": record.component,
        "component_label": component_label(record.component),
        "from_version": record.from_version or "",
        "to_version": record.to_version,
        "observed_at": to_beijing_iso(record.observed_at),
        "summary": describe_upgrade(
            record.component,
            record.from_version or "",
            record.to_version,
        ),
    }


__all__ = [
    "COMPONENTS",
    "COMPONENT_LISTENER",
    "COMPONENT_SKILL",
    "SOURCE_HEARTBEAT",
    "UPGRADE_DOCS_REFERENCE",
    "_VERSION_MAX_CHARS",
    "CapabilityUpgradeRecord",
    "clean_version",
    "component_label",
    "component_of",
    "describe_upgrade",
    "notice_payload",
    "upgrade_payload",
]
