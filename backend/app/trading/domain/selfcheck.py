"""运维自检的结果模型（**不是风控**）。

后台「自检」是给管理员点一下的体检：数据库 / 事件流 / 采集链路 / 撮合 / 调度器各自
活没活着。它挂在 `/admin/risk` 路径下只是历史命名；平台不做实时限额风控
（见 `docs/risk-control.md` §四），所以这里没有 mandate / 熔断语义。

严重度只在这里定义一次：`fail > warn > ok`。路由层与前端都读报告里算好的 `status`，
不各自再 `max()` 一遍，否则以后加一档状态会出现两套排序。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, cast

CheckStatus = Literal["ok", "warn", "fail"]

CHECK_STATUSES: tuple[CheckStatus, ...] = ("ok", "warn", "fail")

_STATUS_RANK: dict[str, int] = {"ok": 0, "warn": 1, "fail": 2}


def check_status(value: str) -> CheckStatus:
    """校验并收窄状态字符串；未知状态直接报错，别让它悄悄按 ok 处理。"""
    if value not in _STATUS_RANK:
        raise ValueError(f"未知自检状态：{value!r}（只允许 {' / '.join(CHECK_STATUSES)}）")
    return cast(CheckStatus, value)


def status_rank(value: str) -> int:
    """严重度序号：0 ok / 1 warn / 2 fail。"""
    return _STATUS_RANK[check_status(value)]


def worst_status(statuses: Iterable[str]) -> CheckStatus:
    """取一组状态里最高的严重度；空集按 ok（没有检查项 = 没有坏消息）。"""
    worst: CheckStatus = "ok"
    for value in statuses:
        if status_rank(value) > status_rank(worst):
            worst = check_status(value)
    return worst


@dataclass(frozen=True, slots=True)
class CheckResult:
    """单个探针的结论。`name` 是稳定英文标识（前端按它排图标），`label` 给人看。"""

    name: str
    label: str
    status: CheckStatus
    detail: str
    metrics: dict[str, Any] = field(default_factory=dict)
    latency_ms: int | None = None

    def __post_init__(self) -> None:
        check_status(self.status)

    def to_payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "status": self.status,
            "detail": self.detail,
            "metrics": dict(self.metrics),
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True, slots=True)
class SelfCheckReport:
    """一次自检的汇总：`status` 是全部检查项的最高严重度。"""

    status: CheckStatus
    checked_at: datetime
    checks: tuple[CheckResult, ...]

    def __post_init__(self) -> None:
        check_status(self.status)

    def to_payload(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "checked_at": self.checked_at,
            "checks": [check.to_payload() for check in self.checks],
        }
