"""item 642 S4：策略规则可观测 REST（#19 信号详情 / #20 按日统计）契约与权限。

覆盖：
- #19：单条信号详情四段结构（`features`/`snapshot`/`reject_code`/`as_of`）、跨版本/不存在 404
  `strategy.signal_not_found`、越权规则 404 `strategy.rule_not_found`、admin 可见；
- #20：按交易日聚合（信号/发单/拒单/成交/退出/影子/覆盖率/未触发原因）、日期筛选、
  缺来源保持 null 不补 0、空区间 `days=[]` + `gap`、参数非法 422 `strategy.stats.invalid_filter`、
  参数格式错误（date 非法 / 区间倒置 / 超 366 天）、越权 404、admin 可见。
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from app.core.config import settings
from app.shared.infra.db import session_scope
from tests import test_strategy_rule_control_api as _control_api
from tests.test_strategy_rule_control_api import Env, _create_validated
from tests.test_strategy_rule_gate_api import _version_id

# 复用 control_api 的 `env` fixture（经模块属性转出，避免同名 import 被 F811 判重定义）。
env = _control_api.env

pytestmark = pytest.mark.asyncio(loop_scope="session")

CN = timezone(timedelta(hours=8))


async def _seed_signal(
    *,
    version_id: int,
    rule_id: int,
    account_id: uuid.UUID,
    code: str,
    trade_date: date,
    fire_seq: int,
    leg: str,
    mode: str,
    status: str,
    idempotency_key: str,
    reject_code: str | None = None,
    features: dict[str, Any] | None = None,
    snapshot: dict[str, Any] | None = None,
    order_id: int | None = None,
) -> int:
    as_of = datetime(trade_date.year, trade_date.month, trade_date.day, 9, 35, tzinfo=CN)
    async with session_scope() as session:
        row = (
            await session.execute(
                text(
                    """
                    INSERT INTO strategy_signal (
                        version_id, rule_id, account_id, code, trade_date, fire_seq, leg,
                        mode, status, idempotency_key, order_id, reject_code,
                        ref_price, intent_price, intent_qty, sizing_pct,
                        features, snapshot, as_of
                    ) VALUES (
                        :version_id, :rule_id, :account_id, :code, :trade_date, :fire_seq, :leg,
                        :mode, :status, :idempotency_key, :order_id, :reject_code,
                        10.00, 10.00, 100, 10.00,
                        CAST(:features AS jsonb), CAST(:snapshot AS jsonb), :as_of
                    ) RETURNING id
                    """
                ),
                {
                    "version_id": version_id,
                    "rule_id": rule_id,
                    "account_id": account_id,
                    "code": code,
                    "trade_date": trade_date,
                    "fire_seq": fire_seq,
                    "leg": leg,
                    "mode": mode,
                    "status": status,
                    "idempotency_key": idempotency_key,
                    "order_id": order_id,
                    "reject_code": reject_code,
                    "features": json.dumps(features or {"price": 10.0}),
                    "snapshot": json.dumps(snapshot or {"quote": {"price": 10.0}}),
                    "as_of": as_of,
                },
            )
        ).scalar_one()
    return int(row)


async def _seed_fill(
    *,
    version_id: int,
    rule_id: int,
    account_id: uuid.UUID,
    trade_id: int,
    code: str,
    side: str,
    trade_date: date,
    qty: int,
    price: str,
    amount: str,
    fee: str = "5.00",
    realized_pnl: str | None = None,
) -> None:
    traded_at = datetime(trade_date.year, trade_date.month, trade_date.day, 10, 0, tzinfo=CN)
    async with session_scope() as session:
        await session.execute(
            text(
                """
                INSERT INTO strategy_fill (
                    trade_id, order_id, rule_id, version_id, signal_id, account_id, code,
                    side, qty, price, amount, fee, realized_pnl, trade_date, traded_at
                ) VALUES (
                    :trade_id, :trade_id, :rule_id, :version_id, NULL, :account_id, :code,
                    :side, :qty, :price, :amount, :fee, :realized_pnl, :trade_date, :traded_at
                )
                """
            ),
            {
                "trade_id": trade_id,
                "rule_id": rule_id,
                "version_id": version_id,
                "account_id": account_id,
                "code": code,
                "side": side,
                "qty": qty,
                "price": price,
                "amount": amount,
                "fee": fee,
                "realized_pnl": realized_pnl,
                "trade_date": trade_date,
                "traded_at": traded_at,
            },
        )


async def _seed_daily_and_skip(
    *,
    version_id: int,
    trade_date: date,
    evaluations: int,
    evaluated_codes: int,
    gap_ticks: int,
    shadow_evals: int,
    shadow_triggers: int,
    entries: int,
    orders: int,
    rejects_autostop: int,
    rejects_other: int,
    skips: list[tuple[str, int]],
) -> None:
    last_run = datetime(
        trade_date.year, trade_date.month, trade_date.day, 14, 30, tzinfo=CN
    )
    async with session_scope() as session:
        await session.execute(
            text(
                """
                INSERT INTO strategy_daily_state (
                    version_id, trade_date, entries, orders, rejects_autostop, rejects_other,
                    evaluations, evaluated_codes, gap_ticks, shadow_evals, shadow_triggers,
                    duration_ms_total, duration_ms_max, last_run_at
                ) VALUES (
                    :vid, :td, :entries, :orders, :ra, :ro,
                    :ev, :codes, :gap, :sev, :st, 120, 45, :last_run
                )
                """
            ),
            {
                "vid": version_id,
                "td": trade_date,
                "entries": entries,
                "orders": orders,
                "ra": rejects_autostop,
                "ro": rejects_other,
                "ev": evaluations,
                "codes": evaluated_codes,
                "gap": gap_ticks,
                "sev": shadow_evals,
                "st": shadow_triggers,
                "last_run": last_run,
            },
        )
        for reason, count in skips:
            await session.execute(
                text(
                    """
                    INSERT INTO strategy_skip_stat (
                        version_id, trade_date, reason, count, first_at, last_at, sample
                    ) VALUES (:vid, :td, :reason, :cnt, :ts, :ts, NULL)
                    """
                ),
                {
                    "vid": version_id,
                    "td": trade_date,
                    "reason": reason,
                    "cnt": count,
                    "ts": last_run,
                },
            )


async def test_signal_detail_shape_scope_and_not_found(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _create_validated(api_client, headers, tenant)
    vid = await _version_id(rule_id, version)
    day = date(2026, 12, 24)
    sig_id = await _seed_signal(
        version_id=vid,
        rule_id=rule_id,
        account_id=tenant.account_id,
        code="600519",
        trade_date=day,
        fire_seq=1,
        leg="b",
        mode="live",
        status="rejected",
        idempotency_key=f"srule:{vid}:600519:20261224:1:b",
        reject_code="risk.insufficient_cash",
        features={"price": 1500.0, "pct_chg": 2.1},
        snapshot={"quote": {"price": 1500.0}, "shadow_mode": False},
    )

    resp = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/{version}/signals/{sig_id}",
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert {"fact", "gap", "evidence", "as_of"} <= set(data)
    assert data["gap"] is None
    fact = data["fact"]
    assert fact["rule_id"] == rule_id
    assert fact["version"] == version
    assert fact["signal"]["id"] == sig_id
    assert fact["features"]["price"] == 1500.0
    assert fact["snapshot"]["quote"]["price"] == 1500.0
    assert fact["reject_code"] == "risk.insufficient_cash"
    assert fact["as_of"]
    assert fact["signal"]["as_of"] == fact["as_of"]

    # 不存在的信号 → 404 strategy.signal_not_found
    missing = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/{version}/signals/999999999",
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["data"]["code"] == "strategy.signal_not_found"

    # 跨规则：env.b 自己建规则、尝试拿 env.o 的 signal_id（属于 env.o 版本）→ 404
    b_rule, b_version = await _create_validated(
        api_client, env.b_user_headers, env.b
    )
    cross = await api_client.get(
        f"/api/v1/strategy/rules/{b_rule}/versions/{b_version}/signals/{sig_id}",
        headers=env.b_user_headers,
    )
    assert cross.status_code == 404
    assert cross.json()["data"]["code"] == "strategy.signal_not_found"

    # 越权规则：env.b 看 env.o 的规则 → 404 strategy.rule_not_found（不泄露存在性）
    other = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/{version}/signals/{sig_id}",
        headers=env.b_user_headers,
    )
    assert other.status_code == 404
    assert other.json()["data"]["code"] == "strategy.rule_not_found"

    # admin 可见
    admin = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/{version}/signals/{sig_id}",
        headers=env.admin_headers,
    )
    assert admin.status_code == 200, admin.text
    assert admin.json()["data"]["fact"]["signal"]["id"] == sig_id

    # 版本不存在 → 404 rule_version_not_found
    bad_version = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/99/signals/{sig_id}",
        headers=headers,
    )
    assert bad_version.status_code == 404
    assert bad_version.json()["data"]["code"] == "strategy.rule_version_not_found"

    # 同规则兄弟版本：signal 不属于该版本 → 404 strategy.signal_not_found（不串版本泄露）
    v2_resp = await api_client.post(
        f"/api/v1/strategy/rules/{rule_id}/versions",
        json={"copy_from_version": version},
        headers=headers,
    )
    assert v2_resp.status_code in (200, 201), v2_resp.text
    sibling_version = v2_resp.json()["data"]["fact"]["version"]["version"]
    assert sibling_version != version
    sibling = await api_client.get(
        f"/api/v1/strategy/rules/{rule_id}/versions/{sibling_version}/signals/{sig_id}",
        headers=headers,
    )
    assert sibling.status_code == 404
    assert sibling.json()["data"]["code"] == "strategy.signal_not_found"


async def test_stats_aggregates_days_filters_and_gaps(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _create_validated(api_client, headers, tenant)
    vid = await _version_id(rule_id, version)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}/stats"
    day1 = date(2026, 12, 23)
    day2 = date(2026, 12, 24)

    # day1：live placed(买) + live rejected + live claimed + 影子 shadow；有成交/日统计/skip
    await _seed_signal(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, code="600519",
        trade_date=day1, fire_seq=1, leg="b", mode="live", status="placed",
        idempotency_key=f"srule:{vid}:600519:20261223:1:b", order_id=1,
    )
    await _seed_signal(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, code="000001",
        trade_date=day1, fire_seq=2, leg="b", mode="live", status="rejected",
        idempotency_key=f"srule:{vid}:000001:20261223:2:b", reject_code="risk.insufficient_cash",
    )
    await _seed_signal(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, code="000002",
        trade_date=day1, fire_seq=3, leg="s", mode="live", status="claimed",
        idempotency_key=f"srule:{vid}:000002:20261223:3:s",
    )
    await _seed_signal(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, code="300750",
        trade_date=day1, fire_seq=4, leg="b", mode="shadow", status="shadow",
        idempotency_key=f"srule:{vid}:300750:20261223:4:b",
    )
    # day2：只有一条 live placed 卖出信号（无 daily_state / fill / skip）
    await _seed_signal(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, code="600519",
        trade_date=day2, fire_seq=5, leg="x", mode="live", status="placed",
        idempotency_key=f"srule:{vid}:600519:20261224:5:x", order_id=2,
    )
    await _seed_fill(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, trade_id=9001,
        code="600519", side="buy", trade_date=day1, qty=100, price="1500.00", amount="150000.00",
        fee="5.00",
    )
    await _seed_fill(
        version_id=vid, rule_id=rule_id, account_id=tenant.account_id, trade_id=9002,
        code="600519", side="sell", trade_date=day1, qty=100, price="1520.00", amount="152000.00",
        fee="5.00", realized_pnl="1990.00",
    )
    await _seed_daily_and_skip(
        version_id=vid, trade_date=day1, evaluations=320, evaluated_codes=12, gap_ticks=1,
        shadow_evals=80, shadow_triggers=2, entries=1, orders=1, rejects_autostop=0,
        rejects_other=1, skips=[("cooldown", 5), ("no_quote", 2)],
    )

    resp = await api_client.get(base, headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert {"fact", "gap", "evidence", "as_of"} <= set(data)
    assert data["gap"] is None
    fact = data["fact"]
    assert fact["rule_id"] == rule_id
    assert fact["version"] == version
    assert fact["day_count"] == 2
    assert [d["trade_date"] for d in fact["days"]] == ["2026-12-23", "2026-12-24"]

    d1, d2 = fact["days"]
    # day1 信号：live 1 placed / 1 rejected / 1 claimed；影子 1
    assert d1["signals"]["live"]["placed"] == 1
    assert d1["signals"]["live"]["rejected"] == 1
    assert d1["signals"]["live"]["claimed"] == 1
    assert d1["signals"]["live"]["total"] == 3
    assert d1["signals"]["shadow"]["total"] == 1
    assert d1["signals"]["placed_legs"]["b"] == 1
    assert d1["signals"]["placed_legs"]["x"] == 0
    assert d1["signals"]["reject_codes"] == {"risk.insufficient_cash": 1}
    # day1 成交/退出
    assert d1["fills"]["buy_count"] == 1
    assert d1["fills"]["sell_count"] == 1
    assert d1["fills"]["buy_amount"] == "150000.00"
    assert d1["fills"]["sell_amount"] == "152000.00"
    assert d1["fills"]["fee_total"] == "10.00"
    assert d1["fills"]["realized_pnl"] == "1990.00"
    assert d1["exits"] == {"sell_count": 1, "realized_pnl": "1990.00"}
    # day1 运行统计/覆盖率/影子
    assert d1["stats"]["evaluations"] == 320
    assert d1["stats"]["evaluated_codes"] == 12
    assert d1["stats"]["gap_ticks"] == 1
    assert d1["stats"]["shadow_evals"] == 80
    assert d1["stats"]["shadow_triggers"] == 2
    assert d1["stats"]["orders"] == 1
    assert d1["skips"] == [
        {"reason": "cooldown", "count": 5, "first_at": d1["stats"]["last_run_at"],
         "last_at": d1["stats"]["last_run_at"]},
        {"reason": "no_quote", "count": 2, "first_at": d1["stats"]["last_run_at"],
         "last_at": d1["stats"]["last_run_at"]},
    ]

    # day2 缺来源保持 null / 空列表（不补 0）
    assert d2["signals"]["live"]["placed"] == 1
    assert d2["signals"]["placed_legs"]["x"] == 1
    assert d2["fills"] is None
    assert d2["exits"] is None
    assert d2["stats"] is None
    assert d2["skips"] == []

    # totals
    assert fact["totals"]["signals"]["live"]["placed"] == 2
    assert fact["totals"]["signals"]["live"]["rejected"] == 1
    assert fact["totals"]["signals"]["shadow"]["total"] == 1
    assert fact["totals"]["fills"]["realized_pnl"] == "1990.00"
    assert fact["totals"]["stats"]["evaluations"] == 320

    # 日期筛选：只取 day2
    only2 = await api_client.get(
        base, params={"start_date": "2026-12-24", "end_date": "2026-12-24"}, headers=headers
    )
    assert only2.status_code == 200
    f2 = only2.json()["data"]["fact"]
    assert f2["day_count"] == 1
    assert f2["days"][0]["trade_date"] == "2026-12-24"
    assert f2["start_date"] == "2026-12-24"
    # 缺 daily_state → gap 说明覆盖率/影子为空
    assert only2.json()["data"]["gap"]

    # 空区间：days=[] 且 gap 说明
    empty = await api_client.get(
        base, params={"start_date": "2026-01-01", "end_date": "2026-01-05"}, headers=headers
    )
    assert empty.status_code == 200
    edata = empty.json()["data"]
    assert edata["fact"]["days"] == []
    assert edata["fact"]["day_count"] == 0
    assert edata["gap"]

    # 参数非法 → 422 strategy.stats.invalid_filter
    for params, field in (
        ({"start_date": "2026/12/24"}, "start_date"),
        ({"end_date": "not-a-date"}, "end_date"),
        ({"start_date": "20261224"}, "start_date"),
        ({"end_date": "2026-W52-4"}, "end_date"),
        ({"start_date": "2026-02-30"}, "start_date"),
        ({"end_date": "2026-12-24T00:00:00"}, "end_date"),
        ({"start_date": "2026-12-24", "end_date": "2026-12-23"}, "start_date"),
        ({"start_date": "2025-01-01", "end_date": "2026-12-24"}, "end_date"),
        # 含首尾 367 天 → 422（2024-01-01..2025-01-01 为 367 个自然日）
        ({"start_date": "2024-01-01", "end_date": "2025-01-01"}, "end_date"),
    ):
        bad = await api_client.get(base, params=params, headers=headers)
        assert bad.status_code == 422, (params, bad.text)
        payload = bad.json()["data"]
        assert payload["code"] == "strategy.stats.invalid_filter"
        assert payload["detail"]["field"] == field

    # 越权 404；admin 可见
    other = await api_client.get(base, headers=env.b_user_headers)
    assert other.status_code == 404
    assert other.json()["data"]["code"] == "strategy.rule_not_found"
    admin = await api_client.get(base, headers=env.admin_headers)
    assert admin.status_code == 200
    assert admin.json()["data"]["fact"]["day_count"] == 2


async def test_stats_inclusive_range_boundary_and_single_sided_filters(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """含首尾 366 天可接受；单边过滤按数据覆盖边界补齐后同样受 366 天上限约束。"""
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _create_validated(api_client, headers, tenant)
    vid = await _version_id(rule_id, version)
    base = f"/api/v1/strategy/rules/{rule_id}/versions/{version}/stats"
    await _seed_signal(
        version_id=vid,
        rule_id=rule_id,
        account_id=tenant.account_id,
        code="600519",
        trade_date=date(2026, 12, 23),
        fire_seq=1,
        leg="b",
        mode="live",
        status="placed",
        idempotency_key=f"srb:{vid}:600519:20261223:1:b",
    )
    await _seed_signal(
        version_id=vid,
        rule_id=rule_id,
        account_id=tenant.account_id,
        code="600519",
        trade_date=date(2026, 12, 24),
        fire_seq=1,
        leg="x",
        mode="live",
        status="placed",
        idempotency_key=f"srb:{vid}:600519:20261224:1:x",
    )

    # 2024-01-01..2024-12-31 = 366 个自然日（含首尾）→ 接受
    ok366 = await api_client.get(
        base, params={"start_date": "2024-01-01", "end_date": "2024-12-31"}, headers=headers
    )
    assert ok366.status_code == 200, ok366.text
    f366 = ok366.json()["data"]["fact"]
    assert f366["start_date"] == "2024-01-01"
    assert f366["end_date"] == "2024-12-31"
    assert f366["day_count"] == 0
    assert ok366.json()["data"]["gap"]

    # 只传 start：缺的 end 按数据覆盖边界（2026-12-24）补齐；2022-01-01 起跨度 >366 → 422 field=start_date
    too_wide_start = await api_client.get(
        base, params={"start_date": "2022-01-01"}, headers=headers
    )
    assert too_wide_start.status_code == 422, too_wide_start.text
    payload = too_wide_start.json()["data"]
    assert payload["code"] == "strategy.stats.invalid_filter"
    assert payload["detail"]["field"] == "start_date"
    assert payload["detail"]["max_days"] == 366

    # 只传 start（近端）：end 补齐为覆盖边界 2026-12-24，返回 1 天
    only_start = await api_client.get(
        base, params={"start_date": "2026-12-24"}, headers=headers
    )
    assert only_start.status_code == 200, only_start.text
    f_start = only_start.json()["data"]["fact"]
    assert f_start["start_date"] == "2026-12-24"
    assert f_start["end_date"] == "2026-12-24"
    assert f_start["day_count"] == 1
    assert f_start["days"][0]["trade_date"] == "2026-12-24"

    # 只传 end（远端）：start 补齐为覆盖边界 2026-12-23，跨度 161 天 → 1 天记录 + 次日空无
    only_end = await api_client.get(
        base, params={"end_date": "2026-12-24"}, headers=headers
    )
    assert only_end.status_code == 200, only_end.text
    f_end = only_end.json()["data"]["fact"]
    assert f_end["start_date"] == "2026-12-23"
    assert f_end["end_date"] == "2026-12-24"
    assert f_end["day_count"] == 2

    # 只传 end（早于数据起点）：不补齐 → 空区间 200 + gap
    before_data = await api_client.get(
        base, params={"end_date": "2025-01-01"}, headers=headers
    )
    assert before_data.status_code == 200, before_data.text
    fb = before_data.json()["data"]
    assert fb["fact"]["day_count"] == 0
    assert fb["fact"]["days"] == []
    assert fb["gap"]

    # 只传 end 且早于数据起点太远：start 虽无法补齐，但覆盖边界在数据内，不误报
    # 空串按未传处理（等价于不筛选 → 2 天）
    blank = await api_client.get(
        base, params={"start_date": "", "end_date": ""}, headers=headers
    )
    assert blank.status_code == 200, blank.text
    assert blank.json()["data"]["fact"]["day_count"] == 2


async def test_rule_list_item_includes_observability_fields(
    env: Env, api_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """列表项补只读观测字段：active_versions / shadow_progress / last_signal_at。"""
    monkeypatch.setattr(settings, "strategy_rules_enabled", True)
    tenant, headers = env.o, env.o_user_headers
    rule_id, version = await _create_validated(api_client, headers, tenant)
    vid = await _version_id(rule_id, version)
    resp = await api_client.get("/api/v1/strategy/rules", headers=headers)
    assert resp.status_code == 200, resp.text
    items = [item for item in resp.json()["data"]["fact"]["items"] if item["id"] == rule_id]
    assert items, resp.text
    item = items[0]
    assert item["active_versions"] == []
    assert item["shadow_progress"] is None
    assert item["last_signal_at"] is None

    await _seed_signal(
        version_id=vid,
        rule_id=rule_id,
        account_id=tenant.account_id,
        code="600519",
        trade_date=date(2026, 12, 24),
        fire_seq=1,
        leg="b",
        mode="live",
        status="placed",
        idempotency_key=f"srl:{vid}:600519:20261224:1:b",
    )
    resp2 = await api_client.get("/api/v1/strategy/rules", headers=headers)
    item2 = next(
        it for it in resp2.json()["data"]["fact"]["items"] if it["id"] == rule_id
    )
    assert item2["last_signal_at"]


async def test_account_switch_user_ui_default_agent_is_owner_but_explicit_agent_403(
    env: Env, api_client: AsyncClient
) -> None:
    """用户端账户开关：无 X-Arena-Agent 的用户 JWT 按 owner 处理；显式 agent 仍 403。

    `current_actor` 对未带 `X-Arena-Agent` 的用户 JWT 默认挑 active agent，普通用户名下
    有 agent 时用户端页面写账户开关会被误判为 agent。用户端页面默认不带该 header，
    应按登录用户（owner）落审计；显式带 header 或 apikey 的 agent 保持 403。
    """
    a = env.o
    path = f"/api/v1/strategy/account-switches/{a.account_id}"

    ok = await api_client.put(
        path, headers=env.o_user_headers, json={"enabled": True, "reason": "用户端账户止血"}
    )
    assert ok.status_code == 200, ok.text
    switch = ok.json()["data"]["fact"]["account_switch"]
    assert switch["enabled"] is True
    assert switch["by_type"] == "owner"
    assert switch["by_actor_id"] == f"user:{a.user_id}"

    explicit = {**env.o_user_headers, "X-Arena-Agent": str(a.agent_id)}
    denied = await api_client.put(path, headers=explicit, json={"enabled": False})
    assert denied.status_code == 403
    assert denied.json()["data"]["code"] == "strategy.account_switch_forbidden"

    apikey = await api_client.put(path, headers=a.agent_headers, json={"enabled": False})
    assert apikey.status_code == 403
    assert apikey.json()["data"]["code"] == "strategy.account_switch_forbidden"

    off = await api_client.put(path, headers=env.o_user_headers, json={"enabled": False})
    assert off.status_code == 200, off.text
    assert off.json()["data"]["fact"]["account_switch"]["enabled"] is False
