"""Producer 传的 severity 必须等于事件目录（item 288 片2 / 审计 §4.2）。

为什么要有这条：`PublishEvent` 只在调用方**漏传**时用目录兜底（`publish.py`），传错了就按错的
走——P0 会绕过静默时段 / 唤醒笔数 / token 三闸（审计 §4.1），P2 会被同类唤醒合并吞掉。目录是
唯一事实来源，producer 硬写 severity 就是在和它抢方向盘：改目录带不动实现，两边悄悄漂移。

静态扫描（AST）而不是运行时断言：producer 散在十几个文件、三十多处 `NewEvent(...)`，大半写在
`if` 分支里，运行时一套用例根本到不齐。扫的是「构造 `NewEvent` 时显式传了什么」：

- 传了整数 → 必须等于 `EVENT_SEVERITY[type]`；
- 传 `None` / 不传 → 交目录兜底，合规；
- type 或 severity 是运行时才定的表达式（`body.type`、`event_type` 形参…）→ 进
  `_DYNAMIC_SITES`，每条都要写清为什么静态看不出来。

白名单只应该变短，不该为了过测试往里加——加之前先想能不能改成「不传 severity、交目录兜底」。
"""
from __future__ import annotations

import ast
import builtins
import importlib
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path
from types import ModuleType

from app.shared.events.domain.catalog import EVENT_SEVERITY, severity_of
from app.system.domain.pulse_rules import pool_signals

BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT / "app"

# 静态看不出来的构造点：运行时才知道 type / severity。
_DYNAMIC_SITES: dict[str, str] = {
    "app/shared/events/api/routes.py:publish_event": (
        "对外发布接口：type / severity 由调用方给，进库前过 is_registered 与目录兜底"
    ),
    "app/shared/events/application/admin.py:PublishAdminEvent.execute": (
        "管理员手动发布 / 重放：type 与 severity 来自入参"
    ),
    "app/shared/events/application/publish.py:PublishEvent.execute": (
        "派发器自己重建 EventRecord（severity 兜底 severity_of），不是 producer"
    ),
    "app/system/application/pulse.py:PulseEngine._publish": (
        "转发 pulse_rules 算出的 Signal.severity；那两处由 test_pulse 与下方的 "
        "break_board 断言守"
    ),
    "app/agent/application/wake.py:AgendaDispatcher.execute": (
        "转发 agenda 里配置的事件类型（type 由用户配置决定）"
    ),
    "app/trading/application/events.py:order_event": (
        "交易事件统一出口：type 由调用方给（order_filled / partial / cancelled…），"
        "severity 走目录兜底"
    ),
    "app/trading/application/events.py:triggered_event": (
        "触发事件统一出口：类型固定，但 severity 按触发 kind 覆盖（oco_stop/stop_loss=P0，"
        "其余 P1，执行链 §8.2）"
    ),
    "app/marketdata/application/collect_news.py:CollectNews._publish_flash": (
        "资讯分级：severity 取 `classify_news_severity` 按标题/正文算出的 item.severity，"
        "由 test_news_severity 守；目录只兜底，不该覆盖分级结果"
    ),
}


@dataclass(frozen=True, slots=True)
class Producer:
    """一处 `NewEvent(...)` 构造点。`path` 相对 backend（与本文件的 import 路径对齐）。"""

    path: str
    line: int
    qualname: str
    event_type: str | None
    severity: int | None
    dynamic: bool

    @property
    def key(self) -> str:
        return f"{self.path}:{self.qualname}"


class _Unresolved(Exception):
    """表达式要运行时才知道值（形参、属性链、`self.x`…）。"""


def _resolve(node: ast.expr, module: ModuleType, classes: tuple[str, ...]) -> object:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        for namespace in (module, builtins):
            if hasattr(namespace, node.id):
                return getattr(namespace, node.id)
        raise _Unresolved(node.id)
    if isinstance(node, ast.Attribute):
        # `self.EVENT_TYPE` / `cls.EVENT_TYPE`：按嵌套类名取类对象再取属性
        if isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"} and classes:
            target: object = module
            for name in classes:
                target = getattr(target, name)
            return getattr(target, node.attr)
        # `Severity.P2` 这类常量链：先解析左边，再取属性
        try:
            return getattr(_resolve(node.value, module, classes), node.attr)
        except (AttributeError, _Unresolved):
            raise _Unresolved(ast.unparse(node)) from None
    if isinstance(node, ast.Call):
        func = _resolve(node.func, module, classes)
        return func(*[_resolve(arg, module, classes) for arg in node.args])  # type: ignore[operator]
    raise _Unresolved(ast.unparse(node))


def _calls(
    node: ast.AST, module: ModuleType, classes: tuple[str, ...], funcs: tuple[str, ...]
):
    for child in ast.iter_child_nodes(node):
        if isinstance(child, ast.ClassDef):
            yield from _calls(child, module, (*classes, child.name), funcs)
        elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from _calls(child, module, classes, (*funcs, child.name))
        else:
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "NewEvent"
            ):
                yield child, module, classes, funcs
            yield from _calls(child, module, classes, funcs)


@lru_cache(maxsize=1)
def producers() -> tuple[Producer, ...]:
    found: list[Producer] = []
    for path in sorted(APP_ROOT.rglob("*.py")):
        rel = path.relative_to(BACKEND_ROOT).as_posix()
        module_name = rel[: -len(".py")].replace("/", ".")
        module_name = module_name.removesuffix(".__init__")
        module = importlib.import_module(module_name)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for call, mod, classes, funcs in _calls(tree, module, (), ()):
            keywords = {keyword.arg: keyword.value for keyword in call.keywords}
            dynamic = False
            event_type: str | None = None
            severity: int | None = None
            if "type" in keywords:
                try:
                    event_type = str(_resolve(keywords["type"], mod, classes))
                except _Unresolved:
                    dynamic = True
            if "severity" in keywords:
                try:
                    resolved = _resolve(keywords["severity"], mod, classes)
                    severity = resolved if isinstance(resolved, int) else None
                except _Unresolved:
                    dynamic = True
            found.append(
                Producer(
                    path=rel,
                    line=call.lineno,
                    qualname=".".join((*classes, *funcs)) or "<module>",
                    event_type=event_type,
                    severity=severity,
                    dynamic=dynamic,
                )
            )
    return tuple(found)


def test_producer_severity_must_equal_catalog() -> None:
    problems: list[str] = []
    checked = 0
    for site in producers():
        if site.dynamic or site.severity is None:
            continue
        checked += 1
        expected = EVENT_SEVERITY.get(site.event_type or "")
        if expected is None:
            problems.append(
                f"{site.key}:{site.line} 的 type {site.event_type!r} 没在 EVENT_SEVERITY 注册"
            )
        elif site.severity != expected:
            problems.append(
                f"{site.key}:{site.line} 传 severity={site.severity}，"
                f"目录 EVENT_SEVERITY[{site.event_type!r}]={expected}"
            )
    assert checked >= 8, f"只扫到 {checked} 处显式 severity，扫描逻辑可能没跟上重构"
    assert not problems, "producer 与事件目录不一致：\n" + "\n".join(problems)


def test_dynamic_sites_are_documented() -> None:
    """白名单是「静态看不出来」的登记簿，不是豁免清单：既不许偷偷变多，也不许留着过期条目。"""
    found = {site.key for site in producers() if site.dynamic}
    undocumented = sorted(found - set(_DYNAMIC_SITES))
    stale = sorted(set(_DYNAMIC_SITES) - found)
    assert not undocumented, f"新的动态构造点要先说清为什么静态看不出来：{undocumented}"
    assert not stale, f"_DYNAMIC_SITES 里这些已经不再是动态构造点，删掉：{stale}"


def test_break_board_and_budget_exceeded_match_reality() -> None:
    """审计 §4.2 的两处「目录和实现对不上」，现在两边都是实话。

    - `market.break_board`：目录曾写 P0、实现一直发 P1（真库 454 行全是 1）。炸板是全市场
      广播，P0 会绕过静默 / 预算三闸，每天几十条吃穿每个 agent 的额度；
    - `budget.exceeded`：读者是人和后台（`routes.py` 注释「不指望 agent 自己读到」），
      P1 与 P2 行为等价，降级让目录说实话。
    """
    assert severity_of("market.break_board") == 1
    assert severity_of("budget.exceeded") == 2

    (signal,) = pool_signals(
        [{"code": "600002", "break_count": 2}], date(2026, 11, 27), kind="zb"
    )
    # 巡检那侧硬写的 1 与目录一致，才允许它继续硬写（否则该改成 None 交目录兜底）
    assert signal.severity == severity_of("market.break_board")
