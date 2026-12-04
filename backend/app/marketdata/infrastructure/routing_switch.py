"""运行时可切换的数据源路由模式（`legacy` / `routed`），无需重启。

为什么要这么一层（item：后台切换源 / 保持故障自动转移）：
- 生产默认跑 `legacy`：主源 + 固定兜底链（东财→腾讯→新浪），改主源要改 env 再重启；
- `routed` 模式按「源 × 能力」的目录顺序 + 健康状态选路，主源失败自动漂移、恢复自动回切，
  管理员在后台改 enabled / priority 立刻生效（`RouteSelector` 每 5 秒重建一次顺序）；
- 但把整站一次性切到 routed 风险太大（部分能力的备源是 partial）。所以这里把**读路径**
  的两套端口都装配好，按开关逐次调用择一：默认仍是 legacy，管理员在后台点「启用自动
  换源」即时切到 routed，出问题再点回去，两个方向都不需要重启进程。

切换粒度是「每个端口一次调用」而不是进程级：`SwitchablePort` 只代理异步方法，属性
（名字/能力声明）仍取 legacy 那一份——两套实现暴露的是同一个端口协议，属性语义一致。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

MODES = ("legacy", "routed")


class RoutingModeSwitch:
    """进程内的模式开关；启动值来自 `config` 表覆盖或 `SOURCE_ROUTING_MODE`。"""

    def __init__(self, mode: str = "legacy") -> None:
        self._mode = mode if mode in MODES else "legacy"

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def routed(self) -> bool:
        return self._mode == "routed"

    def set(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"未知路由模式 {mode!r}（可用：{', '.join(MODES)}）")
        if mode != self._mode:
            logger.warning(
                "数据源路由模式切换：%s → %s（读路径即时生效，无需重启）", self._mode, mode
            )
        self._mode = mode


class SwitchablePort:
    """同一端口的两套实现，按开关逐次择一。

    `routed` 为 None（路由未装配 / 该能力没有备源）时永远用 legacy 那一套——
    调用方不用关心开关状态，行为与不包这一层一致。
    """

    def __init__(self, name: str, switch: RoutingModeSwitch, legacy: Any, routed: Any = None) -> None:
        self.__dict__["_name"] = name
        self.__dict__["_switch"] = switch
        self.__dict__["_legacy"] = legacy
        self.__dict__["_routed"] = routed

    def _active(self) -> Any:
        if self.__dict__["_routed"] is not None and self.__dict__["_switch"].routed:
            return self.__dict__["_routed"]
        return self.__dict__["_legacy"]

    def __getattr__(self, item: str) -> Any:
        legacy_attr = getattr(self.__dict__["_legacy"], item, None)
        routed_attr = (
            getattr(self.__dict__["_routed"], item, None)
            if self.__dict__["_routed"] is not None
            else None
        )
        if callable(legacy_attr) or callable(routed_attr):
            async def _call(*args: Any, **kwargs: Any) -> Any:
                target = self._active()
                return await getattr(target, item)(*args, **kwargs)

            return _call
        if legacy_attr is not None:
            return legacy_attr
        if routed_attr is not None:
            return routed_attr
        raise AttributeError(item)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"SwitchablePort({self.__dict__['_name']}, mode="
            f"{self.__dict__['_switch'].mode})"
        )


__all__ = ["MODES", "RoutingModeSwitch", "SwitchablePort"]
