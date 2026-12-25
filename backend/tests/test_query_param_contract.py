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

import asyncio
import re
from datetime import date
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from fastapi.routing import APIRoute

from app.core.config import settings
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


#: 行情/分析域之外显式纳入交易日别名契约的最小路由白名单。
#: 策略信号列表按交易日过滤（`strategy_signal.trade_date` 即交易日 YYYY-MM-DD），
#: 语义与行情/分析一致，因此同样必须同时接收 `trade_date` 与 `date`；只放这一条，
#: 不把整个 `/api/v1/strategy` 域纳入（其它策略接口的日期参数不一定是交易日口径）。
STRATEGY_TRADE_DATE_ROUTES = frozenset(
    {"/api/v1/strategy/rules/{rule_id}/versions/{version}/signals"}
)


def _trade_date_routes() -> list[tuple[str, set[str]]]:
    rows: list[tuple[str, set[str]]] = []
    for route in _walk_api_routes(app.routes):
        aliases = _query_aliases(route.dependant)
        if not (aliases & {"date", "trade_date"}):
            continue
        in_market_or_analysis = route.path.startswith(
            ("/api/v1/market", "/api/v1/analysis")
        )
        assert in_market_or_analysis or route.path in STRATEGY_TRADE_DATE_ROUTES, (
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


# -- 单位契约：ratio 字段不能混进百分数 ---------------------------------------------
#
# `docs/standards/api-contract.md` §5.1：`*_pct` / `*_rate` 后缀一律 ratio（0.2 = 20%）。
# 这条机器化——真库里有涨停股 change_pct=0.10，写错成 10 时这里才看得见。

#: （端点, fact 里装列表的键, 豁免字段 -> 理由）
#: 审计 B3/B4/C5 把「同名不同单位」全部收编成 ratio 后，这里已无豁免：
#: `exempt` 字段保留是为了将来真有例外时能显式登记（登记一次就少一处静默 100 倍）。
RATIO_ENDPOINTS: tuple[tuple[str, tuple[str, ...], dict[str, str], dict[str, Any]], ...] = (
    (
        "/api/v1/market/limit-up-pool",
        ("stocks", "items"),
        {},
        {"page_size": 20},
    ),
    (
        "/api/v1/analysis/candidates",
        ("items",),
        {},
        {},
    ),
    (
        # 审计 C5：同一个响应里 indexes[] / overseas[] 曾经是百分数，与
        # /market/search 的 stocks[] / sectors[] 的 ratio 差 100 倍，现已统一。
        "/api/v1/market/index-snapshot",
        ("indexes", "overseas"),
        {},
        {},
    ),
    (
        # item 147：排行/板块榜是 agent 新拿到的读工具，涨跌幅/换手率必须同样是 ratio。
        "/api/v1/market/ranking",
        ("items",),
        {},
        {},
    ),
    (
        "/api/v1/market/sector-board",
        ("boards",),
        # 板块日表缺当日行情（新板块/当日未采集）时 turnover_pct 是 null——
        # 「缺数据」不是「0 换手」。豁免后该字段不再由本用例守范围（change_pct 仍守）。
        {"turnover_pct": "板块当日无行情时该字段为 null（缺数据不当 0）"},
        {},
    ),
    (
        # item 133：外盘日线的 pct_chg 由 close/prev_close 现算（库里 change_pct 混口径），
        # 客户端拿到的必须是 ratio。
        "/api/v1/market/overseas",
        ("items",),
        {},
        {},
    ),
)


def _as_number(value: Any) -> float | None:
    """Numeric 列按 api-contract §4 序列化成字符串（"0.0999"），但要能转成数。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _is_new_listing(row: dict[str, Any], codes: frozenset[str] = frozenset()) -> bool:
    """上市首日 `N` / 创业·科创板第 2–5 日 `C`：当日无涨跌幅限制，涨幅可以远超 100%。

    这类行的 `change_pct` 是 ratio 也可能 >1（如 +285.04% → 2.8504），不能用 [-1,1]
    当单位判据；跌幅仍受「价格不为负」约束，所以下界仍然成立。

    名称前缀只在交易所原始行情里可靠；`securities` 主数据存的是基础名（「泰禾科技」，
    没有 N/C），所以还要用 `codes`（最近上市日窗口内的代码）兜住。
    """
    if str(row.get("code") or "") in codes:
        return True
    name = row.get("name")
    return isinstance(name, str) and name.strip()[:1] in {"N", "C"}


async def _new_listing_codes() -> frozenset[str]:
    """最新交易日往前 7 个自然日内上市的代码（最多跨 5 个交易日，正好覆盖无涨跌幅期）。"""
    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    try:
        conn = await asyncio.wait_for(asyncpg.connect(url), timeout=5)
    except (TimeoutError, OSError):
        return frozenset()
    try:
        rows = await conn.fetch(
            "select code from securities where listed_date is not null "
            "and listed_date >= (select max(trade_date) from kline_daily) - interval '6 days'"
        )
    finally:
        await conn.close()
    return frozenset(row["code"] for row in rows)


def _ratio_violations(
    value: Any,
    path: str,
    exempt: dict[str, str],
    new_listing_codes: frozenset[str] = frozenset(),
) -> tuple[list[str], int]:
    """递归找 `*_pct` / `*_rate` 字段，值必须是 ratio；返回（越界清单, 实际校验值个数）。

    `None` 是「当日缺数据」（盘前上游字段为空 / 板块当日无行情），按铁律缺数据写 gap、
    不当 0，也不是「单位写成百分数」——跳过不计；接口的 `gap` 已说明缺了哪些字段。
    `checked` 只统计真正拿到的数值：全 null 的一天不能算「校验通过」，由调用方 skip。
    """
    hits: list[str] = []
    checked = 0
    if isinstance(value, dict):
        unbounded_upper = _is_new_listing(value, new_listing_codes)
        for key, item in value.items():
            field = f"{path}.{key}" if path else key
            if key.endswith(("_pct", "_rate")) and (
                key not in exempt
            ):
                if item is None:
                    continue
                number = _as_number(item)
                if number is None:
                    hits.append(
                        f"{field} = {item!r}（比例字段应是 number 或数值字符串）"
                    )
                    continue
                checked += 1
                # 新股首日/前五日的 change_pct 上界不适用（无涨跌幅限制），只守下界。
                if unbounded_upper and key == "change_pct":
                    out_of_range = number < -1
                else:
                    out_of_range = abs(number) > 1
                if out_of_range:
                    hits.append(
                        f"{field} = {item!r} 超出 [-1,1]：ratio 字段存 0.2 不是 20"
                        "（docs/standards/api-contract.md §5.1）"
                    )
            else:
                sub_hits, sub_checked = _ratio_violations(
                    item, field, exempt, new_listing_codes
                )
                hits.extend(sub_hits)
                checked += sub_checked
    elif isinstance(value, list):
        for index, item in enumerate(value):
            sub_hits, sub_checked = _ratio_violations(
                item, f"{path}[{index}]", exempt, new_listing_codes
            )
            hits.extend(sub_hits)
            checked += sub_checked
    return hits, checked


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.env_data
async def test_ratio_fields_stay_within_unit_range(api_client: Any) -> None:
    problems: list[str] = []
    checked = 0
    new_listing_codes = await _new_listing_codes()
    for path, list_keys, exempt, params in RATIO_ENDPOINTS:
        response = await api_client.get(path, params=params)
        assert response.status_code == 200, f"{path} → {response.status_code}: {response.text}"
        fact = response.json()["data"]["fact"] or {}
        rows: list[Any] = []
        for key in list_keys:
            if isinstance(fact.get(key), list):
                rows.extend(fact[key])
        if not rows:
            continue  # 真库这天没数据：不是契约错，跳过
        endpoint_problems, endpoint_checked = _ratio_violations(
            rows, path, exempt, new_listing_codes
        )
        problems.extend(endpoint_problems)
        checked += endpoint_checked
    if checked == 0 and not problems:
        # 盘前（2026-11-25 09:07 实测）排行 items 的 price/change_pct 全 null：
        # 上游当日行情还没开始，接口如实给 null + gap；这一天没有可校验的数值。
        pytest.skip("真库当日没有可校验的 ratio 数值（盘前/非交易日：接口如实给 null + gap）")
    assert not problems, "比例字段混进了百分数：\n" + "\n".join(problems)


def test_ratio_checker_ignores_missing_values_but_still_catches_percent() -> None:
    """盘前排行全是 null 不能被判成单位错；真把 10 写进 ratio 仍要红。

    2026-11-25 09:07 实测 `/api/v1/market/ranking` 5931 条 price/change_pct 全 null、
    turnover_rate 是 `"0.0000"`：缺数据不是「比例存成百分数」，接口用 gap 说明缺字段。
    """
    pre_open = [
        {"code": "600000", "price": None, "change_pct": None, "turnover_rate": "0.0000"}
    ]
    hits, checked = _ratio_violations(pre_open, "/api/v1/market/ranking", {})
    assert hits == []
    assert checked == 1  # 只有 turnover_rate 是真值，null 不算「校验过」

    percent = [{"code": "600000", "change_pct": 10.0}]
    hits, checked = _ratio_violations(percent, "/api/v1/market/ranking", {})
    assert checked == 1
    assert hits and "超出 [-1,1]" in hits[0]

    # 上市首日（N）/ 第 2–5 日（C）无涨跌幅限制：+285.04% → ratio 2.8504 是合法值，
    # 不能当单位错；但跌不可能低于 -100%，-2 仍要报。
    new_listing = [{"code": "688845", "name": "N某某", "change_pct": 2.8504}]
    hits, checked = _ratio_violations(new_listing, "/api/v1/market/ranking", {})
    assert hits == [] and checked == 1
    broken = [{"code": "688845", "name": "C某某", "change_pct": -2.0}]
    hits, checked = _ratio_violations(broken, "/api/v1/market/ranking", {})
    assert hits and checked == 1


# -- 枚举标签覆盖：后端每个 StrEnum 成员，前端都要有中文名 -------------------------
#
# `docs/standards/labels.md`：后端每加一个枚举值，界面就得有一行中文名。
# 这里静态扫两边字符串集合比差集，不依赖运行 —— 新增枚举忘加中文时先红。

DOMAIN_MODELS = sorted((BACKEND / "app").rglob("domain/models.py"))
ENUM_CLASS_RE = re.compile(r"^class (\w+)\(StrEnum\):\n((?:(?:[ \t]+.*)?\n)*)", re.MULTILINE)
MEMBER_RE = re.compile(r"^[ \t]{4}(\w+)\s*=\s*[\"']([^\"']+)[\"']", re.MULTILINE)
#: labels.ts 里的对象键（2 空格缩进的 `key:` / `"key":`），就是前端已有的中文名条目。
LABEL_KEY_RE = re.compile(r"^[ \t]+(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_]\w*)):\s", re.MULTILINE)


def _backend_enum_members() -> dict[str, set[str]]:
    enums: dict[str, set[str]] = {}
    for file in DOMAIN_MODELS:
        text = file.read_text(encoding="utf-8")
        for match in ENUM_CLASS_RE.finditer(text):
            members = {value for _, value in MEMBER_RE.findall(match.group(2))}
            if members:
                enums[f"{file.relative_to(BACKEND).as_posix()}::{match.group(1)}"] = members
    return enums


def _frontend_label_keys() -> set[str]:
    text = (FRONTEND / "lib" / "labels.ts").read_text(encoding="utf-8")
    keys: set[str] = set()
    for groups in LABEL_KEY_RE.findall(text):
        keys.add(next(group for group in groups if group))
    return keys


@pytest.mark.skipif(not FRONTEND.is_dir(), reason="wheel 安装没有前端源码")
def test_every_backend_enum_value_has_frontend_label() -> None:
    enums = _backend_enum_members()
    assert len(enums) >= 20, f"只扫到 {len(enums)} 个 StrEnum，扫描器可能坏了"
    keys = _frontend_label_keys()
    assert len(keys) >= 100, f"labels.ts 只扫到 {len(keys)} 个键，扫描器可能坏了"
    problems: list[str] = []
    for name, members in sorted(enums.items()):
        missing = sorted(members - keys)
        if missing:
            problems.append(f"{name}: 缺中文名 {missing}")
    assert not problems, (
        "后端枚举值在前端 labels.ts 里没有中文名（docs/standards/labels.md）：\n"
        + "\n".join(problems)
    )

