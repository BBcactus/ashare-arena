"""导入卫生守卫：analysis 域不得 import marketdata 的 infrastructure 层。

跨域只读的约定是 `table()` 列投影（见 `.claude/skills/arena-backend/reference/layering.md`
「跨域怎么办·只读」）。import 对端 `infrastructure.models` 会把对方的 SQLAlchemy 元数据
拖进本域：两个限界上下文焊死在一起，还会引入循环 import 风险。

两条互补检查（都对 `app/analysis/**` 生效）：
1. 静态 import：`ast.Import` / `ast.ImportFrom`（含相对 import）指向
   `app.marketdata.infrastructure` 即红；
2. 动态 import：`importlib.import_module(...)` / `__import__(...)`——识别范围包括模块别名
   （`import importlib as il; il.import_module(...)`）与函数别名
   （`from importlib import import_module as im; im(...)`、
   `from builtins import __import__ as imp; imp(...)`）：
   - 常量参数（含 f-string 常量段、字符串 `+` 拼接）能静态还原出目标模块的，按同一前缀判定；
   - 还原不出来的动态参数（变量、复杂表达式）走保守策略：**默认违规**；确需使用且与
     marketdata 无关时，把文件相对路径登记进 `ALLOWED_DYNAMIC_IMPORTS` 并写明理由；
   - 任何字符串常量里出现完整可疑路径 `marketdata.infrastructure` 也报（注释/文档字符串里
     单提 "marketdata" 是正常引用，不算；文档字符串是文档不是数据流，显式排除在字符串检查外，
     避免「写一句不要 import 某某」反而把守卫写红）。

**静态扫描的边界（如实声明，不假装全覆盖）**：callee 在运行时二次派发的情形——把函数对象
赋给普通变量后再调用（`f = import_module; f(name)`）、用 `getattr` 拼出函数名
（`getattr(importlib, "import_" + "module")`）、跨语句把模块路径拆进不同变量再拼接——AST
静态扫描都跟踪不了。参数侧由「无法静态解析即保守判违规」兜底；callee 侧兜不住，只能靠
代码评审。能覆盖的是：模块别名、`ImportFrom ... as` 函数别名、同一实参表达式内的字面量
拼接/拆段（常量折叠后可完整还原）。

注入验证（在 /tmp 副本里做，勿污染工作区）：往 analysis 任一模块追加
`importlib.import_module("app.marketdata.infrastructure.models")`、
`__import__("app.marketdata." + "infrastructure.models")`、
`name = "app.marketdata.infrastructure.models"; importlib.import_module(name)`、
`from importlib import import_module as im; im(name)`、
`from builtins import __import__ as imp; imp(name)` 各一条，本文件必须红；移除后恢复绿。
当前 analysis 包内没有动态 import，这两条是防回归。
"""
from __future__ import annotations

import ast
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
ANALYSIS_ROOT = APP_ROOT / "analysis"
FORBIDDEN_PREFIX = "app.marketdata.infrastructure"
#: 动态 import 目标 / 字符串常量里出现这个完整路径即视为可疑（"marketdata" 单独出现不算）。
SUSPICIOUS_MARKER = "marketdata.infrastructure"

#: 显式允许清单：无法静态解析的动态 import 默认违规，登记后才放行（键=相对 `app/` 的
#: 路径，值=理由）。保持极少；这里为空表示当前没有合法用例。
ALLOWED_DYNAMIC_IMPORTS: dict[str, str] = {}

#: 动态 import 的**字面**调用名：`Name.id` / `Attribute.attr` 命中即按动态 import 处理
#: （`importlib.import_module`、`il.import_module` 这类 module 别名由 `Attribute.attr` 覆盖）。
_DYNAMIC_IMPORT_NAMES = {"import_module", "__import__"}


def _resolve_from(node: ast.ImportFrom, package: tuple[str, ...]) -> list[str]:
    """把 ImportFrom 展开成候选绝对模块名列表；相对 import 按当前包解析。"""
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
    # `from pkg import name` 的 name 也可能是子模块（from app.marketdata import infrastructure）
    names.extend(f"{base}.{alias.name}" if base else alias.name for alias in node.names)
    return names


def _imports_of(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    # 文件所在包（相对 app/），用于解析相对 import；例如 app/analysis/infrastructure/x.py
    # → ("app", "analysis", "infrastructure")
    package = ("app", *path.relative_to(APP_ROOT).parent.parts)
    imports: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.extend((node.lineno, name) for name in _resolve_from(node, package))
    return imports


def _is_forbidden(module: str) -> bool:
    return module == FORBIDDEN_PREFIX or module.startswith(f"{FORBIDDEN_PREFIX}.")


def _string_value(node: ast.expr) -> str | None:
    """能静态还原成完整字符串就返回（常量 / f-string 常量段 / `+` 拼接），否则 None。"""
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                return None  # 有运行时插值，无法完整还原
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_value(node.left)
        right = _string_value(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _string_fragments(node: ast.expr) -> list[str]:
    """收集表达式里能读出的常量片段（给违规信息提示用）。"""
    return [
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]


def _dynamic_import_aliases(tree: ast.AST) -> set[str]:
    """`from <任意模块> import import_module/__import__ as <alias>` 绑定的本地函数别名。

    任意来源模块都收：`from importlib import import_module as im`、
    `from builtins import __import__ as imp`、甚至 `from somewhere import import_module as x`
    ——后者运行时可能不是真 import 函数，但静态扫描按保守策略一律当动态 import 处理。
    没有 `as` 的 `ImportFrom` 绑定原名，已被 `_DYNAMIC_IMPORT_NAMES` 的字面名检查覆盖。
    """
    aliases: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname and alias.name in _DYNAMIC_IMPORT_NAMES:
                    aliases.add(alias.asname)
    return aliases


def _dynamic_import_target(call: ast.Call, alias_names: set[str]) -> ast.expr | None:
    """识别动态 import 调用，返回模块名参数表达式。

    callee 形态：`importlib.import_module(...)` / `<任意别名>.import_module(...)`
    （Attribute.attr）、`__import__(...)` / `import_module(...)`（Name.id）、
    以及 `ImportFrom ... as` 收集到的函数别名调用（Name.id ∈ alias_names）。
    """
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


def _docstring_node_ids(tree: ast.AST) -> set[int]:
    """模块/类/函数的第一条字符串语句是文档字符串（文档不是数据流，字符串检查跳过）。"""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _dynamic_import_violations(path: Path) -> list[str]:
    rel = path.relative_to(APP_ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    alias_names = _dynamic_import_aliases(tree)
    violations: list[str] = []
    #: 已被动态 import 检查覆盖的实参节点，避免字符串常量检查重复报同一处。
    covered_nodes: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = _dynamic_import_target(node, alias_names)
        if target is None:
            continue
        covered_nodes.update(id(child) for child in ast.walk(target))
        value = _string_value(target)
        if value is not None:
            if _is_forbidden(value) or SUSPICIOUS_MARKER in value:
                violations.append(f"{rel}:{node.lineno} 动态 import 目标命中：{value}")
            continue
        if rel in ALLOWED_DYNAMIC_IMPORTS:
            continue
        fragments = _string_fragments(target)
        hint = " | ".join(fragments) if fragments else "<无字符串常量片段>"
        violations.append(
            f"{rel}:{node.lineno} 无法静态解析的动态 import（保守判违规，"
            f"确需使用请登记 ALLOWED_DYNAMIC_IMPORTS）：{hint}"
        )
    docstrings = _docstring_node_ids(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in covered_nodes or id(node) in docstrings:
            continue
        if SUSPICIOUS_MARKER in node.value:
            violations.append(f"{rel}:{node.lineno} 可疑字符串常量含 {SUSPICIOUS_MARKER}")
    return violations


def _analysis_files() -> list[Path]:
    return [
        path for path in sorted(ANALYSIS_ROOT.rglob("*.py")) if "__pycache__" not in path.parts
    ]


def test_analysis_does_not_import_marketdata_infrastructure() -> None:
    violations: list[str] = []
    for path in _analysis_files():
        rel = path.relative_to(APP_ROOT).as_posix()
        for lineno, module in _imports_of(path):
            if _is_forbidden(module):
                violations.append(f"{rel}:{lineno} -> {module}")
    assert not violations, (
        "analysis 域不得 import marketdata 的 infrastructure（跨域只读用 table() 列投影，"
        "不绑定对端 ORM 元数据）：\n" + "\n".join(violations)
    )


def test_analysis_has_no_dynamic_marketdata_imports() -> None:
    violations: list[str] = []
    for path in _analysis_files():
        violations.extend(_dynamic_import_violations(path))
    assert not violations, (
        "analysis 域不得通过 importlib.import_module / __import__ 动态摸 marketdata 的 "
        "infrastructure（无法静态解析的动态 import 默认判违规）：\n" + "\n".join(violations)
    )
