"""跨端契约：交易日期参数别名 + 前端查询参数必须真的被后端接收。

为什么值得一条测试：FastAPI 对**未声明**的查询参数静默忽略。前端把 `trade_date`
传给只认 `date` 的接口时，URL 看着对、数据永远是默认值，没有任何报错——
2026-11-23「涨停天梯切不了日期」就是这类。机器能比人先发现，就别靠人眼。

本文件守三件事：
1. `trade_date` / `date` 两个名字在行情/分析接口上都收（规范名 `trade_date`）；
2. 两个都给且不一致时显式 422，不静默选一个；
3. 前端 API 调用点里写死的查询参数名，必须出现在对应后端路由的签名里。

扫描前端是静态的、保守的：只认字符串/模板字面量里的键与对象字面量的键；
`URLSearchParams` 动态拼出来的键看不到，跳过不猜（见 `docs/consistency-audit-2026-11-23.md`）。
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute

from app.main import app
from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.query import resolve_trade_date

BACKEND = Path(__file__).resolve().parents[1]
FRONTEND = BACKEND.parent / "frontend" / "src"

CALL_RE = re.compile(r"\b(apiGet|apiDelete|apiGetBlob|adminRequest)\s*(?:<[^>]*>)?\s*\(")


# -- 别名解析 ---------------------------------------------------------------------


def test_resolve_prefers_trade_date_and_accepts_legacy_alias() -> None:
    day = date(2026, 11, 20)
    assert resolve_trade_date(trade_date_value=day, date_value=None) == day
    assert resolve_trade_date(trade_date_value=None, date_value=day) == day
    assert resolve_trade_date(trade_date_value=day, date_value=day) == day
    assert resolve_trade_date(trade_date_value=None, date_value=None) is None


def test_resolve_rejects_conflicting_names() -> None:
    with pytest.raises(InvalidArgument) as exc:
        resolve_trade_date(
            trade_date_value=date(2026, 11, 20), date_value=date(2026, 11, 19)
        )
    assert exc.value.code == "invalid_argument.conflicting_trade_date"
    assert exc.value.http_status == 422


# -- 路由签名 ---------------------------------------------------------------------


def _walk_api_routes(routes: Any) -> list[APIRoute]:
    """本机这版 FastAPI 的 `include_router` 会包一层 `_IncludedRouter`，两种形态都认。"""
    found: list[APIRoute] = []
    for route in routes:
        if isinstance(route, APIRoute):
            found.append(route)
            continue
        inner = getattr(route, "original_router", None)
        sub = getattr(inner, "routes", None) or getattr(route, "routes", None)
        if sub:
            found.extend(_walk_api_routes(sub))
    return found


def _query_aliases(dependant: Any) -> set[str]:
    """依赖里声明的 Query 参数也算（别名是放在 `Depends(resolve_trade_date)` 里的）。"""
    aliases = {param.alias for param in dependant.query_params}
    for sub in dependant.dependencies:
        aliases |= _query_aliases(sub)
    return aliases


def _trade_date_routes() -> list[tuple[str, set[str]]]:
    rows: list[tuple[str, set[str]]] = []
    for route in _walk_api_routes(app.routes):
        aliases = _query_aliases(route.dependant)
        if not (aliases & {"date", "trade_date"}):
            continue
        assert route.path.startswith(("/api/v1/market", "/api/v1/analysis")), (
            f"{route.path} 用了交易日参数，但不在行情/分析域——别在别处自造日期参数"
        )
        rows.append((route.path, aliases))
    return rows


def test_every_date_parameter_accepts_both_names() -> None:
    rows = _trade_date_routes()
    assert len(rows) >= 13, "交易日参数的路由数明显变少，检查路由是否没被扫到"
    bad = [path for path, aliases in rows if not {"date", "trade_date"} <= aliases]
    assert not bad, f"这些路由只收一个日期参数名：{bad}"


# -- 前端调用点 -------------------------------------------------------------------


def _scan_call(text: str, open_paren: int) -> list[str]:
    """从 `(` 起做括号配对，按顶层逗号切参数（识别引号/模板/注释）。"""
    args: list[str] = []
    current: list[str] = []
    depth = 0
    index = open_paren + 1
    quote: str | None = None
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if quote == "`" and char == "$" and index + 1 < len(text) and text[index + 1] == "{":
                level = 0
                end = index + 1
                while end < len(text):
                    if text[end] == "{":
                        level += 1
                    elif text[end] == "}":
                        level -= 1
                        if level == 0:
                            break
                    end += 1
                current.append(text[index + 1 : end + 1])
                index = end + 1
                continue
            if char == "\\":
                current.append(text[index + 1] if index + 1 < len(text) else "")
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'`":
            quote = char
            current.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            newline = text.find("\n", index)
            index = len(text) if newline < 0 else newline
            continue
        if char in "([{":
            depth += 1
            current.append(char)
        elif char in ")]}":
            if depth == 0:
                args.append("".join(current).strip())
                return args
            depth -= 1
            current.append(char)
        elif char == "," and depth == 0:
            args.append("".join(current).strip())
            current = []
        else:
            current.append(char)
        index += 1
    raise ValueError("unbalanced call")


def _string_literal(code: str) -> str | None:
    code = code.strip()
    if len(code) >= 2 and code[0] == code[-1] and code[0] in "\"'`":
        return code[1:-1]
    return None


def _split_template(template: str) -> tuple[str, list[str]]:
    """返回（去掉 `${...}` 的路径骨架, 顶层查询里的字面量键）。"""
    skeleton: list[str] = []
    keys: list[str] = []
    index = 0
    in_query = False
    while index < len(template):
        if template.startswith("${", index):
            level = 1
            end = index + 2
            while end < len(template) and level:
                if template[end] == "{":
                    level += 1
                elif template[end] == "}":
                    level -= 1
                end += 1
            skeleton.append("${}")
            index = end
            continue
        char = template[index]
        if char == "?" and not in_query:
            in_query = True
            index += 1
            continue
        if in_query:
            match = re.match(r"([a-z_]+)=", template[index:])
            if match and (index == 0 or template[index - 1] in "&?"):
                keys.append(match.group(1))
            index += 1
            continue
        skeleton.append(char)
        index += 1
    return "".join(skeleton), keys


def _object_keys(code: str) -> list[str]:
    """读对象字面量第二参数的键（`{ a: 1, b }`），不认识的形态直接跳过。"""
    code = code.strip()
    if not (code.startswith("{") and code.endswith("}")):
        return []
    parts: list[str] = []
    token = ""
    depth = 0
    quote: str | None = None
    for char in code[1:-1]:
        if quote:
            token += char
            if char == quote:
                quote = None
            continue
        if char in "\"'`":
            quote = char
            token += char
            continue
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(token)
            token = ""
            continue
        token += char
    parts.append(token)
    keys: list[str] = []
    for part in parts:
        part = part.strip()
        if not part or part.startswith("..."):
            continue
        match = re.match(r"(?:\"(\w+)\"|'(\w+)'|([A-Za-z_]\w*))\s*(?::|$)", part)
        if match:
            keys.append(next(group for group in match.groups() if group))
    return keys


def _frontend_calls() -> list[tuple[str, str, list[str]]]:
    """（文件, 路径骨架, 查询键）——只收能静态看懂的调用。"""
    calls: list[tuple[str, str, list[str]]] = []
    for file in sorted(list(FRONTEND.rglob("*.ts")) + list(FRONTEND.rglob("*.tsx"))):
        text = file.read_text(encoding="utf-8")
        for match in CALL_RE.finditer(text):
            name = match.group(1)
            args = _scan_call(text, match.end() - 1)
            path_index = 1 if name == "adminRequest" else 0
            if name == "adminRequest":
                method = (_string_literal(args[0]) or "").upper() if args else ""
                if method not in {"GET", "DELETE"}:
                    continue
            if len(args) <= path_index:
                continue
            path = _string_literal(args[path_index])
            if path is None:
                continue
            skeleton, keys = _split_template(path)
            if len(args) > path_index + 1:
                keys = keys + _object_keys(args[path_index + 1])
            if keys:
                calls.append((file.relative_to(FRONTEND).as_posix(), skeleton, keys))
    return calls


def _routes_matching(skeleton: str) -> list[tuple[str, set[str]]]:
    """`${}` / `{x}` 都当通配（动态插值可能为空，也可能带 `/`），取匹配到的路由并集。"""
    pattern = "^" + re.sub(r"\$\{\}", ".*", "/api/v1" + skeleton) + "$"
    hits: list[tuple[str, set[str]]] = []
    for route in _walk_api_routes(app.routes):
        route_regex = "^" + re.sub(r"\{[^/}]+\}", ".*", route.path) + "$"
        if re.match(pattern, re.sub(r"\{[^/}]+\}", "x", route.path)) or re.match(
            route_regex, ("/api/v1" + skeleton).replace("${}", "")
        ):
            hits.append((route.path, _query_aliases(route.dependant)))
    return hits


@pytest.mark.skipif(not FRONTEND.is_dir(), reason="wheel 安装没有前端源码")
def test_frontend_query_keys_are_declared_by_backend() -> None:
    problems: list[str] = []
    calls = _frontend_calls()
    assert len(calls) >= 20, f"只扫到 {len(calls)} 个前端调用点，扫描器可能坏了"
    for file, skeleton, keys in calls:
        hits = _routes_matching(skeleton)
        if not hits:
            problems.append(f"{file}: 找不到匹配的路由 {skeleton}")
            continue
        allowed: set[str] = set()
        for _, aliases in hits:
            allowed |= aliases
        missing = [key for key in keys if key not in allowed]
        if missing:
            problems.append(f"{file}: {skeleton} 传了后端没声明的 {missing}（已声明 {sorted(allowed)}）")
    assert not problems, "前端查询参数与后端签名不一致：\n" + "\n".join(problems)
