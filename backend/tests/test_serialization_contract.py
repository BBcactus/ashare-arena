"""跨端序列化契约：Decimal 必须是字符串、datetime 必须是 `+08:00`。

**为什么值得一条测试**：FastAPI 会把 `Decimal` 原样丢进 JSON（`17.35`，number），
而 SQLAlchemy `Numeric` 读出来是 `Decimal`；前端 `types.ts` 若按 number 声明，
TypeScript 抓不到，运行时才炸——2026-11-23 `/market/candidates` 白屏（`e282b2e`）
就是这么来的。口径见 `docs/standards/api-contract.md` §4：

| Python | JSON |
|---|---|
| `Decimal`（Numeric 列） | **string**（`"17.350"`，保留标度） |
| `float` | number |
| `int` | number |
| `datetime` | ISO 字符串，**必须 `+08:00`** |
| `date` | `"YYYY-MM-DD"` |

本文件对核心端点逐字段断言。字段表变化时先改这里，再改前端类型声明。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, NamedTuple
from uuid import UUID

import pytest
import pytest_asyncio
from pydantic import BaseModel
from sqlalchemy import text

from app.identity.application.agents import IssueApiKey
from app.identity.infrastructure.sql_repository import SqlIdentityRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.schemas import BeijingDateTime
from app.shared.kernel.time import now_cn

LOOP_SCOPE = "session"
module_loop = pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
#: 依赖真库行情数据；CI 空库时由 tests/conftest.py 统一 skip。
env_data = pytest.mark.env_data

#: 断言失败时统一附在消息后：让后来者知道为什么必须是字符串，而不是照抄改断言。
STRING_RULE = (
    "该字段必须是字符串（前端按 string 声明并用 toNumber 转数值）；"
    "返回 number 会让「金额精度」和「前端类型」两边同时失去约束，"
    "先例见 2026-11-23 /market/candidates 白屏（commit e282b2e）。口径："
    "docs/standards/api-contract.md §4。"
)
TIME_RULE = (
    "时间字段必须是带 +08:00 的 ISO 字符串（docs/standards/time.md §2）；"
    "出现 +00:00 / 无时区说明有出口绕过了 to_beijing_iso。"
)

DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
#: 金额列 `Numeric(18,2)` 的序列化形态：两位小数，可负（`total_pnl`）。
MONEY_RE = re.compile(r"^-?\d+\.\d{2}$")
#: 价格列 `Numeric(10,3)` / 成本 `Numeric(10,4)`：标度随列走，但必须是十进制字符串。
DECIMAL_RE = re.compile(r"^-?\d+\.\d+$")


def _get(payload: dict[str, Any], path: str) -> Any:
    """按 `a.b.c` 取值；路径不存在直接失败（字段改名比字段变类型更该被看见）。"""
    current: Any = payload
    for part in path.split("."):
        assert isinstance(current, dict), f"取值路径 {path} 在 {part} 处不是对象"
        assert part in current, f"响应里没有字段 {path}（字段被改名或没返回）"
        current = current[part]
    return current


def _assert_str(payload: dict[str, Any], path: str) -> str:
    value = _get(payload, path)
    assert isinstance(value, str), f"{path} = {value!r}（{type(value).__name__}）。{STRING_RULE}"
    return value


def _assert_int(payload: dict[str, Any], path: str) -> int:
    """整数计数类字段本就该是 number：显式断言，避免有人「顺手统一成字符串」。"""
    value = _get(payload, path)
    assert isinstance(value, int) and not isinstance(value, bool), (
        f"{path} = {value!r} 应为整数（计数/序号类不是 Numeric 列，保持 number）"
    )
    return value


def _assert_money_str(payload: dict[str, Any], path: str) -> str:
    """金额必须是**两位小数**的字符串（`Numeric(18,2)` 的标度不能被出口抹掉）。"""
    value = _assert_str(payload, path)
    assert MONEY_RE.match(value), f"{path} = {value!r} 不是两位小数的金额字符串。{STRING_RULE}"
    return value


def _assert_decimal_str(payload: dict[str, Any], path: str) -> str:
    """价格/成本类：标度随列（价格 3 位、成本 4 位），但必须是十进制字符串。"""
    value = _assert_str(payload, path)
    assert DECIMAL_RE.match(value), f"{path} = {value!r} 不是十进制字符串。{STRING_RULE}"
    return value


def _walk_strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    if isinstance(value, dict):
        rows: list[tuple[str, str]] = []
        for key, item in value.items():
            rows.extend(_walk_strings(item, f"{path}.{key}" if path else key))
        return rows
    if isinstance(value, list):
        rows = []
        for index, item in enumerate(value):
            rows.extend(_walk_strings(item, f"{path}[{index}]"))
        return rows
    if isinstance(value, str):
        return [(path, value)]
    return []


def _assert_all_times_beijing(payload: dict[str, Any]) -> None:
    """任何形如 datetime 的字符串都必须以 `+08:00` 结尾（D1 的机器化门禁）。"""
    bad = [
        f"{path} = {value!r}"
        for path, value in _walk_strings(payload)
        if DATETIME_RE.match(value) and not value.endswith("+08:00")
    ]
    assert not bad, "这些时间字段不是 +08:00：\n" + "\n".join(bad) + f"\n{TIME_RULE}"


def _ratio_number(value: Any) -> float | None:
    """Numeric 列序列化成字符串（"0.0557"）；转成数做量级断言，转不了当缺失。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _first(items: Any) -> dict[str, Any]:
    assert isinstance(items, list) and items, "端点返回空列表，无法断言字段契约（真库缺数据）"
    first = items[0]
    assert isinstance(first, dict)
    return first


# ---------------------------------------------------------------- 类型出口本身


class _BeijingTimeOut(BaseModel):
    at: BeijingDateTime


def test_beijing_datetime_type_serializes_to_plus_8() -> None:
    """`BeijingDateTime` 是响应模型的唯一正确写法；它坏了，以后所有新字段都坏。"""
    raw = datetime(2026, 11, 23, 1, 30, tzinfo=UTC)  # UTC 01:30 = 北京 09:30
    dumped = _BeijingTimeOut(at=raw).model_dump_json()
    assert "2026-11-23T09:30:00+08:00" in dumped, dumped


# ---------------------------------------------------------------- analysis


@module_loop
@env_data
async def test_candidates_numeric_fields_are_strings(api_client) -> None:
    response = await api_client.get("/api/v1/analysis/candidates")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    item = _first((data["fact"] or {}).get("items"))
    for field in ("score", "seal_pct", "seal_amount", "turnover", "float_cap"):
        _assert_str(item, field)
    # 计数类保持 number（board_count / sector_zt / concept_zt / break_count 不是 Numeric 列）
    for field in ("board_count", "sector_zt", "concept_zt", "break_count"):
        _assert_int(item, field)
    # 概念列表是 JSONB 数组，元素字段名与 domain 的 concepts 契约一致
    assert isinstance(item["concepts"], list), item["concepts"]
    if item["concepts"]:
        assert set(item["concepts"][0]) == {"board_code", "board_name", "hits"}, item["concepts"][0]
    # first_seal 是 time 列：只到秒，没有日期与时区（前端唯一允许切片的场景）
    assert re.match(r"^\d{2}:\d{2}:\d{2}$", _assert_str(item, "first_seal")), item["first_seal"]
    # 审计 B3/B4：seal_pct / turnover 与 zt_pool 的 seal_ratio / turnover_pct 同口径（ratio），
    # 落库前已 ÷100，绝对值不可能超过 1（1 = 100%）。超过就是又写回了百分数。
    for field in ("seal_pct", "turnover"):
        number = _ratio_number(item[field])
        assert number is None or abs(number) <= 1, (
            f"candidates.{field} = {item[field]!r} 仍是百分数"
            "（docs/standards/api-contract.md §5.1.1：同名不同单位禁止）"
        )
    _assert_all_times_beijing(data)


@module_loop
@env_data
async def test_market_sector_flow_level_emits_net_inflow_pct(api_client) -> None:
    """审计 C3：`level.net_inflow_pct` 两条产线必须发同一个键。

    东财实时（`eastmoney.py`）发 `net_inflow_pct`，本地库（`db_snapshot.py`）曾发 `main_pct`，
    前端按 `net_inflow_pct` 读 → DB 路径下恒显示「-」。这里钉住「键名存在且是 ratio」，
    哪天两条产线又分叉，这条先红。
    """
    response = await api_client.get("/api/v1/market/sector-flow", params={"page_size": 5})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    fact = data["fact"]
    rows = fact["sectors"]
    assert rows, "板块资金流返回空列表，无法断言 level 契约（真库缺数据）"
    for row in rows:
        level = row["level"]
        assert "net_inflow_pct" in level, (
            f"{row['sector_code']} 的 level 缺 net_inflow_pct，实际键：{sorted(level)}"
            "（docs/standards/api-contract.md §5.2；审计 C3）"
        )
        number = _ratio_number(level["net_inflow_pct"])
        assert number is None or abs(number) <= 1, (
            f"{row['sector_code']}.level.net_inflow_pct = {level['net_inflow_pct']!r} 仍是百分数"
        )
    _assert_all_times_beijing(data)


@module_loop
@env_data
async def test_market_search_change_pct_is_ratio(api_client) -> None:
    """审计 C5：`/market/search` 里 `stocks[]` 与 `sectors[]` 的 `change_pct` 同一口径（ratio）。"""
    response = await api_client.get("/api/v1/market/search", params={"q": "600", "limit": 5})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    fact = data["fact"]
    checked = 0
    for key in ("stocks", "sectors"):
        for row in fact.get(key) or []:
            number = _ratio_number(row.get("change_pct"))
            if number is None:
                continue
            assert abs(number) <= 1, (
                f"search.{key}[{row.get('code') or row.get('sector_code')}].change_pct"
                f" = {row['change_pct']!r} 仍是百分数（`docs/standards/api-contract.md` §5.1）"
            )
            checked += 1
    assert checked, "搜索没返回任何带 change_pct 的行，无法验证 C5 口径（真库缺数据）"
    _assert_all_times_beijing(data)


@module_loop
@env_data
async def test_index_snapshot_change_pct_is_ratio(api_client) -> None:
    """审计 C5：顶栏指数带 / 外盘卡片的 `change_pct` 是 ratio。

    这两个字段在 JSON 里是**裸 number**（不是 Numeric 列序列化的字符串），
    所以只能断言量级，不能套 `_assert_str`。
    """
    response = await api_client.get("/api/v1/market/index-snapshot")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    fact = data["fact"]
    checked = 0
    for key in ("indexes", "overseas"):
        for row in fact.get(key) or []:
            number = _ratio_number(row.get("change_pct"))
            if number is None:
                continue
            assert abs(number) <= 1, (
                f"index-snapshot.{key}[{row.get('code')}].change_pct"
                f" = {row['change_pct']!r} 仍是百分数（`docs/standards/api-contract.md` §5.1）"
            )
            checked += 1
    assert checked, "指数快照没返回任何带 change_pct 的行，无法验证 C5 口径（真库缺数据）"
    _assert_all_times_beijing(data)


@module_loop
@env_data
async def test_index_snapshot_carries_open_high_low(api_client) -> None:
    """item 238：指数开高低与 price 取同一根 index_kline，agent 报「开/高/低」不必再调 quote_get。

    本地没有该指数数据时三项必须是 null（不能填 0，0 会被当成真实开盘价）。
    """
    response = await api_client.get("/api/v1/market/index-snapshot")
    assert response.status_code == 200, response.text
    fact = response.json()["data"]["fact"]
    checked = 0
    for row in fact["indexes"]:
        if row.get("price") is None:
            assert row.get("open") is None and row.get("high") is None and row.get("low") is None, (
                f"index-snapshot.indexes[{row['key']}] 没有 price 却给了开高低：{row!r}"
            )
            continue
        for field in ("open", "high", "low"):
            value = row.get(field)
            assert isinstance(value, int | float) and value > 0, (
                f"index-snapshot.indexes[{row['key']}].{field} = {value!r}，"
                "应为 index_kline 的正数价格（item 238）"
            )
        assert row["low"] <= row["open"] <= row["high"], row
        assert row["low"] <= row["price"] <= row["high"], row
        checked += 1
    assert checked, "指数快照没有一行带 price，无法验证开高低（真库缺数据）"


# ---------------------------------------------------------------- marketdata


@module_loop
@env_data
async def test_limit_up_pool_price_fields_are_strings(api_client) -> None:
    response = await api_client.get("/api/v1/market/limit-up-pool", params={"page_size": 5})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    item = _first((data["fact"] or {}).get("stocks"))
    for field in (
        "price",
        "change_pct",
        "turnover_pct",
        "seal_ratio",
        "seal_amount",
        "float_cap",
        "amount",
    ):
        _assert_str(item, field)
    for field in ("board_count", "limit_days", "break_count"):
        _assert_int(item, field)
    _assert_all_times_beijing(data)


# ---------------------------------------------------------------- trading


class BoundAccount(NamedTuple):
    """一次用例自造的完整链路：用户 principal → agent → 个人账户 → 绑定 + apikey。"""

    account_id: UUID
    agent_id: UUID
    agent_principal_id: UUID
    owner_user_id: UUID
    owner_principal_id: UUID
    headers: dict[str, str]


async def _spawn_bound_account() -> BoundAccount:
    """造一条真实的身份/账户链路，用完即删（不写共享开发库的既有数据）。

    这两条契约以前直接读「库里现成的那个 agent/账户」：CI 空库恒 skip、开发库有数据时
    报 `account.not_bound`（那台机器上的第一个 agent 没绑户），等于**没有任何门禁在跑**。
    现在自己造：用户 principal + user_account（账户归属人）→ agent principal + agent →
    `capital_account`（落在用户 principal 上，与用户端 `/my/*` 开户同口径）→
    `agent_account_binding` 授权给 agent → `oms_position` 一笔持仓 → `IssueApiKey` 签凭证。
    金额取两位小数、价格取三位、持仓量取整，正好覆盖三类标度的序列化。
    """
    tag = f"serialization-contract-{uuid.uuid4().hex[:10]}"
    async with session_scope() as session:
        owner_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('user', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        owner_user_id = (
            await session.execute(
                text(
                    "INSERT INTO user_account "
                    "(principal_id, username, password_hash, display_name, status) "
                    "VALUES (:pid, :username, 'x', :tag, 'active') RETURNING id"
                ),
                {"pid": owner_principal_id, "username": tag, "tag": tag},
            )
        ).scalar_one()
        agent_principal_id = (
            await session.execute(
                text(
                    "INSERT INTO principal (kind, display_name) VALUES ('agent', :tag) RETURNING id"
                ),
                {"tag": tag},
            )
        ).scalar_one()
        agent_id = (
            await session.execute(
                text(
                    "INSERT INTO agent (principal_id, name, role, memory_namespace, "
                    "owner_user_id, status) "
                    "VALUES (:pid, :name, '稳健打板手', :ns, :owner, 'active') RETURNING id"
                ),
                {
                    "pid": agent_principal_id,
                    "name": tag,
                    "ns": f"agent.{tag}",
                    "owner": owner_user_id,
                },
            )
        ).scalar_one()
        await session.execute(
            text("INSERT INTO wake_policy (agent_id) VALUES (:aid)"), {"aid": agent_id}
        )
        account_id = (
            await session.execute(
                text(
                    "INSERT INTO capital_account "
                    "(principal_id, name, currency, initial_capital, cash, frozen_cash, "
                    "withdrawable_cash, source, day_start_equity, day_start_date) "
                    "VALUES (:pid, :name, 'CNY', 200000.00, 180000.50, 1500.25, "
                    "178500.25, 'personal', 181000.00, :day) RETURNING id"
                ),
                {"pid": owner_principal_id, "name": tag, "day": now_cn().date()},
            )
        ).scalar_one()
        await session.execute(
            text(
                "INSERT INTO oms_position "
                "(account_id, code, qty_total, qty_available, frozen_qty, cost_price, last_price) "
                "VALUES (:acc, '600519', 100, 100, 0, 12.3456, 13.500)"
            ),
            {"acc": account_id},
        )
        await session.execute(
            text(
                "INSERT INTO agent_account_binding (agent_id, account_id, is_default) "
                "VALUES (:aid, :acc, true)"
            ),
            {"aid": agent_id, "acc": account_id},
        )
        plain, _api_key = await IssueApiKey(SqlIdentityRepository(session)).execute(
            agent_id=agent_id, name=tag
        )
    return BoundAccount(
        account_id=account_id,
        agent_id=agent_id,
        agent_principal_id=agent_principal_id,
        owner_user_id=owner_user_id,
        owner_principal_id=owner_principal_id,
        headers={"X-API-Key": plain},
    )


async def _drop_bound_account(temp: BoundAccount) -> None:
    """按外键反向清干净：持仓 → 绑定 → 账户 → apikey → wake_policy → agent → 用户 → principal。"""
    async with session_scope() as session:
        for sql, params in (
            ("DELETE FROM oms_roll WHERE account_id = :acc", {"acc": temp.account_id}),
            ("DELETE FROM oms_position WHERE account_id = :acc", {"acc": temp.account_id}),
            ("DELETE FROM agent_account_binding WHERE agent_id = :aid", {"aid": temp.agent_id}),
            ("DELETE FROM capital_account WHERE id = :acc", {"acc": temp.account_id}),
            ("DELETE FROM apikey WHERE principal_id = :pid", {"pid": temp.agent_principal_id}),
            ("DELETE FROM wake_policy WHERE agent_id = :aid", {"aid": temp.agent_id}),
            ("DELETE FROM agent WHERE id = :aid", {"aid": temp.agent_id}),
            ("DELETE FROM user_account WHERE id = :uid", {"uid": temp.owner_user_id}),
            (
                "DELETE FROM principal WHERE id IN (:apid, :opid)",
                {"apid": temp.agent_principal_id, "opid": temp.owner_principal_id},
            ),
        ):
            await session.execute(text(sql), params)


class _NoQuoteMarket:
    """持仓估值只读 `quotes`；这里回空表，让用例不摸上游行情源（价格用落库快照）。"""

    async def quotes(self, codes: list[str]) -> dict[str, Any]:
        return {}


@pytest_asyncio.fixture(loop_scope=LOOP_SCOPE)
async def bound_account(api_client, monkeypatch) -> AsyncIterator[BoundAccount]:
    from app.main import app

    # 契约测的是「Decimal/UUID/时间怎么出口」，不是行情源：换掉 `quotes` 免得用例跟着
    # 网络（CI 无外网、盘后停更）飘。
    monkeypatch.setattr(app.state.trading, "market", _NoQuoteMarket())
    temp = await _spawn_bound_account()
    try:
        yield temp
    finally:
        await _drop_bound_account(temp)


@module_loop
async def test_account_money_fields_are_strings(api_client, bound_account) -> None:
    response = await api_client.get("/api/v1/portfolio/account", headers=bound_account.headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    fact = data["fact"]
    for field in (
        "initial_capital",
        "cash",
        "frozen_cash",
        "available_cash",
        "withdrawable_cash",
        "day_start_equity",
        "market_value",
        "equity",
        "total_pnl",
    ):
        _assert_money_str(fact, field)
    assert fact["available_cash"] == "178500.25", fact["available_cash"]
    for field in ("id", "account_id", "principal_id"):
        value = _assert_str(fact, field)
        assert str(UUID(value)) == value
    assert fact["id"] == fact["account_id"] == str(bound_account.account_id)
    assert fact["principal_id"] == str(bound_account.owner_principal_id)
    day = _assert_str(fact, "day_start_date")
    assert DATE_RE.match(day), f"day_start_date 必须是 YYYY-MM-DD，实际 {day!r}"
    _assert_all_times_beijing(data)
    assert _assert_str(data, "as_of").endswith("+08:00")


@module_loop
async def test_position_price_fields_are_strings(api_client, bound_account) -> None:
    response = await api_client.get("/api/v1/portfolio/position", headers=bound_account.headers)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    fact = data["fact"]
    assert fact["account_id"] == str(bound_account.account_id)
    item = _first(fact.get("items"))
    assert item["code"] == "600519"
    for field in ("cost_price", "last_price"):
        _assert_decimal_str(item, field)
    for field in ("market_value", "pnl"):
        _assert_money_str(item, field)
    for field in ("qty_total", "qty_available", "frozen_qty", "sellable_qty"):
        _assert_int(item, field)
    # 价格快照 13.500 × 100 股 = 1350.00；(13.500 − 12.3456) × 100 = 115.44
    assert item["market_value"] == "1350.00", item["market_value"]
    assert item["pnl"] == "115.44", item["pnl"]
    _assert_all_times_beijing(data)
    assert _assert_str(data, "as_of").endswith("+08:00")


# ---------------------------------------------------------------- strategy


@module_loop
@env_data
async def test_role_mandate_ratios_are_unit_floats(api_client) -> None:
    """`mandate` 是 JSON 对象（不是 Numeric 列）：比例字段保持 number，但必须是 ratio。

    前端 `formatRatioPct` 按 0.2 = 20% 渲染；这里挡住「百分数 20 混进 ratio 字段」。
    """
    response = await api_client.get("/api/v1/strategy/roles")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    item = _first((data["fact"] or {}).get("items"))
    mandate = _get(item, "mandate")
    checked = 0
    for key, value in mandate.items():
        if not key.endswith(("_pct", "_rate")):
            continue
        checked += 1
        assert isinstance(value, int | float) and not isinstance(value, bool), (
            f"mandate.{key} 是比例字段，应为 number（前端 formatRatioPct），实际 {value!r}"
        )
        assert 0 <= float(value) <= 1, (
            f"mandate.{key} = {value!r} 超出 [0,1]：ratio 字段存的是 0.2 不是 20"
            "（docs/standards/api-contract.md §5.1）"
        )
    assert checked > 0, "mandate 里没有 *_pct/_rate 字段，契约测试失去意义"
    for field in ("created_at", "updated_at"):
        _assert_str(item, field)
    _assert_all_times_beijing(data)
