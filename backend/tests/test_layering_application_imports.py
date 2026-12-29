"""分层守卫：application 层不得 import **其它域**的 infrastructure。

`check-layering.py`（skill 脚本）用 `baseline.txt` 白名单放行历史存量，只对「新增」退出 1。
本文件把同一条规矩钉进 pytest，让它跟着 `pytest -q` / CI 跑，而不是只在那条命令被手动
想起来时才生效——**新增一条跨域 infra import 就是红**。

扫描范围是这三域的 `application/`：`agent`、`identity`、`system`（item 112 修的五处都在这
里）。`shared` 是共享内核、本域 `application → infrastructure` 是既有常态，都不算违规
（口径与 `check-layering.py` 逐字一致）。

两条互补检查（写法参照 `test_analysis_import_hygiene.py`）：

1. **静态 import**：`ast.Import` / `ast.ImportFrom`（含相对 import）解析后指向
   `app.<别的域>.infrastructure` 即违规；
2. **动态 import**：`importlib.import_module(...)` / `__import__(...)` 的实参能静态还原成
   常量的按同一前缀判定；还原不出来的**保守判违规**（确需使用就登记
   `ALLOWED_DYNAMIC_IMPORTS` 并写明理由）。当前这三个目录里没有任何动态 import，
   这条专防「用变量拼模块名绕过静态扫描」。

`test_known_legacy_matches_skill_baseline` 锁住「存量只有 4 处」：想让
`check-layering.py` 变绿而往 `baseline.txt` 加条目，本文件会红——两份清单必须逐条一致，
加白名单是一次代码评审可见的动作，不是改一行配置。

注入验证（红→绿，勿在工作区留痕）：

    cp backend/app/identity/application/prompt_identity.py /tmp/pi.py
    # 把前两行 import 换回 app.agent.infrastructure.local_tools / web_gate
    (cd backend && pytest tests/test_layering_application_imports.py -q)   # 红
    cp /tmp/pi.py backend/app/identity/application/prompt_identity.py
    (cd backend && pytest tests/test_layering_application_imports.py -q)   # 绿
"""
from __future__ import annotations

import ast
import asyncio
from datetime import time
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND_ROOT / "app"
REPO_ROOT = BACKEND_ROOT.parent
BASELINE_FILE = REPO_ROOT / ".claude" / "skills" / "arena-backend" / "scripts" / "baseline.txt"

#: 本守卫覆盖的三域 `application/`（item 112 的五处违规都在这里）。
GUARDED_DOMAINS = ("agent", "identity", "system")

#: 历史存量，与 `baseline.txt` 的 `application-cross-domain-infra` 段逐条一致
#: （键 = 相对 `backend/` 的路径 + 被 import 的**模块根**，见 `_infra_root`；不含行号，
#: 改代码时行会漂）。**别再加。**
KNOWN_LEGACY: frozenset[tuple[str, str]] = frozenset(
    {
        ("app/identity/application/skill_package.py", "app.strategy.infrastructure.seed"),
        ("app/system/application/data_repair.py", "app.analysis.infrastructure.repository"),
        ("app/system/application/scheduler.py", "app.marketdata.infrastructure.container"),
    }
)
#: 存量上限 = layering.md 的「已知存量（4 处，别再加）」。baseline.txt 里第 4 条是
#: `app/strategy/application/backtest.py -> app.marketdata.infrastructure.models`，在
#: strategy 域、不在本文件的扫描目录内，但仍计入这个上限（它由 `check-layering.py` 放行）。
BASELINE_LAYERING_CAP = 4

#: 动态 import 的**字面**调用名（`Name.id` / `Attribute.attr` 命中即按动态 import 处理，
#: 模块别名 `import importlib as il; il.import_module(...)` 由 `Attribute.attr` 覆盖）。
_DYNAMIC_IMPORT_NAMES = {"import_module", "__import__"}

#: 无法静态还原的动态 import 的显式允许清单（键 = 相对 `backend/` 的路径，值 = 理由）。
#: 保持空：当前三域没有动态 import。
ALLOWED_DYNAMIC_IMPORTS: dict[str, str] = {}


def _resolve_from(node: ast.ImportFrom, package: tuple[str, ...]) -> list[str]:
    """`ImportFrom` 展开成候选绝对模块名；相对 import 按当前包解析。"""
    if node.level == 0:
        base = node.module or ""
    else:
        up = node.level - 1  # level 1 = 当前包
        if up > len(package):
            return []
        base = ".".join(package[: len(package) - up])
        if node.module:
            base = f"{base}.{node.module}" if base else node.module
    names = [base] if base else []
    # `from pkg import name` 的 name 也可能是子模块（from app.strategy import infrastructure）
    names.extend(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
    return names


def _imports_of(path: Path) -> list[tuple[int, str]]:
    """文件里的全部 import 目标（绝对模块名 + 行号），含 `from ... import 子模块`。"""
    tree = _tree(path)
    package = ("app", *path.relative_to(APP_ROOT).parent.parts)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.extend((node.lineno, name) for name in _resolve_from(node, package))
    return found


def _tree(path: Path) -> ast.AST:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _cross_domain_infra(domain: str, module: str) -> bool:
    """`app.<别的域>.infrastructure[.*]` 为 True；本域与 `app.shared` 不算。

    判定与 `check-layering.py` 逐字一致（那里只豁免 `domain` 与共享内核 `shared`），
    免得守卫比门禁松——松一环就等于给新违规留了个没人管的口子。
    """
    parts = module.split(".")
    if len(parts) < 3 or parts[0] != "app" or parts[2] != "infrastructure":
        return False
    return parts[1] not in (domain, "shared")


def _application_files() -> list[tuple[str, Path]]:
    """返回 (所属域, 文件路径)：三域 `application/` 下的全部 .py。"""
    out: list[tuple[str, Path]] = []
    for domain in GUARDED_DOMAINS:
        root = APP_ROOT / domain / "application"
        out.extend((domain, path) for path in sorted(root.rglob("*.py")))
    return [(domain, path) for domain, path in out if "__pycache__" not in path.parts]


def _infra_root(module: str) -> str:
    """违规模块名的比对键：`app.<域>.infrastructure.<模块>` 为止。

    `_resolve_from` 会把 `from app.x.infrastructure.y import Z` 展成 `...y.Z`（为了抓住
    `from app.x import infrastructure.y` 这种写法），而 `baseline.txt` 的键是**被 import
    的模块根**（同 `check-layering.py` 的 `Violation.key`）。这里折回模块根，两份清单才
    能用同一把尺子比，否则存量白名单一条都匹配不上。
    """
    return ".".join(module.split(".")[:4])


def _static_violations() -> list[str]:
    #: 一条 import 语句可能展成多个候选模块名（`...y` 与 `...y.Z`），按键去重，
    #: 报错清单与 `check-layering.py` 的 `文件:行 -> 模块根` 一一对应。
    found: dict[tuple[str, int, str], None] = {}
    for domain, path in _application_files():
        rel = path.relative_to(BACKEND_ROOT).as_posix()
        for lineno, module in _imports_of(path):
            root = _infra_root(module)
            if (rel, root) in KNOWN_LEGACY:
                continue
            if _cross_domain_infra(domain, module):
                found[(rel, lineno, root)] = None
    return [f"backend/{rel}:{lineno} -> {root}" for rel, lineno, root in found]


def _string_value(node: ast.expr) -> str | None:
    """能静态还原成完整字符串就返回（常量 / f-string 常量段 / `+` 拼接），否则 None。"""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                return None  # 有运行时插值，无法完整还原
            parts.append(value.value)
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_value(node.left)
        right = _string_value(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _dynamic_import_aliases(tree: ast.AST) -> set[str]:
    """`from <任意模块> import import_module/__import__ as <别名>` 绑定的本地别名。

    来源模块不校验（`from builtins import __import__ as imp` 也收）：静态扫描按保守策略
    一律当动态 import 处理。
    """
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname and alias.name in _DYNAMIC_IMPORT_NAMES:
                    aliases.add(alias.asname)
    return aliases


def _dynamic_import_target(call: ast.Call, alias_names: set[str]) -> ast.expr | None:
    """识别动态 import 调用，返回模块名参数的表达式节点。"""
    func = call.func
    if isinstance(func, ast.Name):
        name = func.id
    elif isinstance(func, ast.Attribute):
        name = func.attr
    else:
        return None
    if name not in _DYNAMIC_IMPORT_NAMES and name not in alias_names:
        return None
    if call.args:
        return call.args[0]
    for keyword in call.keywords:
        if keyword.arg == "name":
            return keyword.value
    return None


def _dynamic_violations(domain: str, path: Path) -> list[str]:
    rel = path.relative_to(BACKEND_ROOT).as_posix()
    tree = _tree(path)
    alias_names = _dynamic_import_aliases(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _dynamic_import_target(node, alias_names)
        if target is None:
            continue
        value = _string_value(target)
        if value is not None:
            if _cross_domain_infra(domain, value):
                violations.append(f"backend/{rel}:{node.lineno} 动态 import 目标：{value}")
            continue
        if rel in ALLOWED_DYNAMIC_IMPORTS:
            continue
        fragments = [
            child.value
            for child in ast.walk(target)
            if isinstance(child, ast.Constant) and isinstance(child.value, str)
        ]
        hint = " | ".join(fragments) if fragments else "<无字符串常量片段>"
        violations.append(
            f"backend/{rel}:{node.lineno} 无法静态解析的动态 import（保守判违规，"
            f"确需使用请登记 ALLOWED_DYNAMIC_IMPORTS）：{hint}"
        )
    return violations


def _baseline_layering_keys() -> set[tuple[str, str]]:
    """解析 skill 的 baseline.txt，取 application→跨域 infra 那几条存量。"""
    keys: set[tuple[str, str]] = set()
    for line in BASELINE_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "::" not in line:
            continue
        path_part, module_part = (part.strip() for part in line.split("::", 1))
        # 迁移那条（check-migration.py 的白名单）与 application 无关，按前缀排除。
        if not path_part.startswith("backend/app/") or "/application/" not in path_part:
            continue
        if not module_part.startswith("app."):
            continue
        keys.add((path_part.removeprefix("backend/"), module_part))
    return keys


def test_application_does_not_import_other_domain_infrastructure() -> None:
    """三域 application 不得出现对其它域 infrastructure 的静态 import（存量除外）。"""
    violations = _static_violations()
    assert not violations, (
        "application 层跨域摸对端 infrastructure：改用 table() 列投影 / 发事件，"
        "或在 owner 域的 application 层加公开面（见 "
        ".claude/skills/arena-backend/reference/layering.md「跨域怎么办」）。\n"
        + "\n".join(violations)
    )


def test_application_has_no_hidden_dynamic_infrastructure_imports() -> None:
    """动态 import 也不能摸到其它域的 infrastructure（含还原不出目标的保守判定）。"""
    violations: list[str] = []
    for domain, path in _application_files():
        violations.extend(_dynamic_violations(domain, path))
    assert not violations, (
        "application 层不得用 importlib.import_module / __import__ 动态摸其它域的 "
        "infrastructure：\n" + "\n".join(violations)
    )


def test_known_legacy_matches_skill_baseline() -> None:
    """本文件的存量清单必须与 `baseline.txt` 逐条一致，且总数不许超过 4 条。

    往 `baseline.txt` 加一条来让 `check-layering.py` 变绿 → 第一个断言红（两份清单不一致）；
    存量被修掉一条 → 同一断言红（本文件要跟着删那条，白名单只减不增）；
    加到第 5 条 → 第二个断言红（layering.md 的规矩是「已知存量 4 处，别再加」）。
    """
    baseline = _baseline_layering_keys()
    in_scope = {key for key in baseline if key[0].split("/")[1] in GUARDED_DOMAINS}
    assert in_scope == KNOWN_LEGACY, (
        "本守卫的存量清单与 .claude/skills/arena-backend/scripts/baseline.txt 不一致："
        f"\n  只在 baseline: {sorted(in_scope - KNOWN_LEGACY)}"
        f"\n  只在测试: {sorted(KNOWN_LEGACY - in_scope)}"
        "\n白名单只减不增——新增违规要修，不许加白名单。"
    )
    assert len(baseline) <= BASELINE_LAYERING_CAP, (
        f"跨域 application→infrastructure 的存量上限是 {BASELINE_LAYERING_CAP} 条"
        f"（见 layering.md「已知存量（4 处，别再加）」），现在 {len(baseline)} 条：\n"
        + "\n".join(f"  {path}::{module}" for path, module in sorted(baseline))
    )


def test_owner_domain_facades_only_reexport() -> None:
    """两个跨域公开面必须是**再导出**，不能长成第二份实现。

    本片修法是「把入口放到 owner 域的 application 层」：语义（SQL、缺行默认值、非布尔
    回落、warning）仍只在 owner 域 infrastructure 一处。若有人把判定逻辑抄进封装层，
    下面的同一性断言会红——两份逻辑迟早漂移，漂移的是权限闸门。
    """
    from app.agent.application import agent_gates
    from app.agent.infrastructure import local_tools, web_gate
    from app.identity.application import agent_environment
    from app.identity.infrastructure import agent_environment as env_infra

    assert agent_gates.is_local_tools_allowed is local_tools.is_local_tools_allowed
    assert agent_gates.is_web_allowed is web_gate.is_web_allowed
    assert agent_environment.contest_rows is env_infra.contest_rows
    assert agent_environment.environment_snapshot is env_infra.environment_snapshot
    assert (
        agent_environment.prompt_environment_signature is env_infra.prompt_environment_signature
    )


class _StubSettings:
    """够 `DataScheduler.__init__` 用的最小配置面（同 `test_daily_tables_sync.py`）。"""

    scheduler_enabled = False
    scheduler_force_session = False
    scheduler_interval_seconds = 20.0


def _indicator_job(scheduler: object) -> object:
    return next(job for job in scheduler._jobs if job.name == "indicator")  # type: ignore[attr-defined]


def test_indicator_job_runs_the_injected_assembly() -> None:
    """`indicator` 作业跑组合根注入的装配函数，时点与任务名不变（15:32）。

    system 的调度器不再 import analysis 的仓储：这里钉住「作业仍注册在原来的时点、
    产物原样透传」，否则依赖方向改对了而 15:32 的物化不再跑，要到 screen 缺列才发现。
    """
    from app.system.application.scheduler import DataScheduler

    seen: list[int] = []

    async def _assembly() -> dict:
        seen.append(1)
        return {"ok": True, "fact": {"rows": 1204}}

    scheduler = DataScheduler(_StubSettings(), None, materialize_indicators=_assembly)  # type: ignore[arg-type]
    job = _indicator_job(scheduler)
    assert job.at == time(15, 32)
    assert asyncio.run(job.run()) == {"ok": True, "fact": {"rows": 1204}}
    assert seen == [1]


def test_indicator_job_fails_loudly_when_unwired() -> None:
    """没注入装配函数时报错，而不是静默不注册作业（后者会让后台任务页少一行、无人察觉）。"""
    from app.system.application.scheduler import DataScheduler

    scheduler = DataScheduler(_StubSettings(), None)  # type: ignore[arg-type]
    job = _indicator_job(scheduler)
    with pytest.raises(RuntimeError, match="未装配"):
        asyncio.run(job.run())
