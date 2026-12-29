"""龙虎榜展示口径：把「一条记录 + 前五席位」算成页面要的列。

口径（写进 UI 提示，别让读者以为是全市场口径）：
- 四个净额都是**前五席位口径**，与派生表 `lhb_stock_stat` 同一算法
  （`lhb_stats.seat_type_net`：跨买卖两榜按「完全相同行」去重、net 缺失跳过、
  无该类席位返回 null；严重异常波动榜的投资者分类伪席位整行跳过）。旧实现的
  inst 用 `buy_inst - sell_inst`（`buy_inst`/`sell_inst` 是适配器按买榜 inst.buy /
  卖榜 inst.sell 求和，**不是官方统计**；相减会丢掉单榜席位行上的对侧金额）、
  north/active 把两榜 `seat.net` 直接相加（完全重复行双计）——真库 5 个交易日
  （2026-11-30~12-04）393 条 primary 记录里 inst 135 票、north 100 票与派生表不同；
- 机构 = `seat_type="inst"` 席位的去重净额和，等于该票 **primary 记录**在
  `lhb_stock_stat.inst_net_amt` 的值（非 primary 记录同算法、按记录自身席位计算，
  与同票 primary 行不同）；
- 北向 = `seat_type="north"` 同上，**只是前五席位口径**，等于
  `lhb_stock_stat.north_net_amt`（同样仅 primary 记录）；
- 活跃（游资）= 活跃席位（`lhb_seat_stats` 评级 S/A/B）集合内的同口径去重净额；
  派生表 `lhb_stock_stat.active_net_amt` 列存在但恒为 NULL（活跃子集未落派生）；
- 普通 = 全部 `normal` 席位的去重净额和（**包含**活跃席位），等于
  `lhb_stock_stat.normal_net_amt`（仅 primary 记录）。四列不再构成「机构 + 北向 +
  游资 + 普通 = 净买额」的拆分：普通含游资；另有极少数记录逐行净额之和与记录净买额
  不等——按 P13 剔除投资者分类行后的口径，真库 393 条 primary 里只有 3 条
  （2026-12-01 的 920309 / 920505 / 920807）、合计 ¥29,020,063.80；这 3 条在
  `lhb_seat` 里没有任何席位行（北交无席位数据），差额即记录级净买额本身；剔除前
  含分类行为 4 条 / ¥34,062,992.80（第 4 条 300044 是分类行类别重叠伪影）；
- 投资者分类行（严重异常波动榜的伪席位）不参与四个净额，也不参与
  `top_buy` / `top_sell`——这类记录可能四净额与买一/卖一全为 null；P14 起
  `seats_buy[]` / `seats_sell[]` 也按同一判据（`is_investor_category_seat`）整行
  剔除后再返回，调用方不再需要自行过滤；
- 净占比 = 净额 / 当日成交额，成交额缺失或 ≤0 时留空（不当 0）；
- 每个席位除 `alias` 外带 `grade`（S/A/B/观察池）与 `tags`（打法标签），来自
  `lhb_seat_stats` 最新一版；没有画像的席位是「未知」，给 `grade=null, tags=[]`，
  不推断成「非游资」。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from app.marketdata.application.lhb_stats import (
    is_investor_category_seat,
    seat_type_net,
)
from app.marketdata.domain.models import LhbSeat

ZERO = Decimal(0)


def _dec(value: Any) -> Decimal:
    try:
        return Decimal(str(value)) if value not in (None, "") else ZERO
    except Exception:  # noqa: BLE001 - 脏数据按 0 处理，但不改写原字段
        return ZERO


def _opt_dec(value: Any) -> Decimal | None:
    """payload 金额 → Decimal；缺失 / `"None"`（`str(None)` 的落网值）/ 非法 → None。"""
    if value in (None, "", "None"):
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - 脏数据按缺失处理，不猜 0
        return None


def _seat_from_payload(seat: dict) -> LhbSeat:
    """`LhbSeat.to_payload()` 的逆操作：净额聚合走 domain 口径，展示字段仍用原 dict。"""
    return LhbSeat(
        name=str(seat.get("name") or ""),
        side=str(seat.get("side") or ""),
        buy=_opt_dec(seat.get("buy")),
        sell=_opt_dec(seat.get("sell")),
        net=_opt_dec(seat.get("net")),
        seat_type=str(seat.get("seat_type") or "normal"),
        seat_code=seat.get("seat_code"),
    )


def _seat_profile(profiles: dict[str, dict], code: str | None) -> tuple[str | None, list]:
    """席位画像：未知席位返回 `(None, [])`，语义是「没有画像」，不是「非游资」。"""
    profile = profiles.get(code or "") or {}
    return profile.get("grade"), list(profile.get("tags") or [])


def _profile_fields(profiles: dict[str, dict], seat: dict) -> dict:
    grade, tags = _seat_profile(profiles, seat.get("seat_code"))
    return {"grade": grade, "tags": tags}


def _top_seat(
    seats: list[dict],
    *,
    field: str,
    aliases: dict[str, str],
    profiles: dict[str, dict],
) -> dict | None:
    if not seats:
        return None
    best = max(seats, key=lambda seat: _dec(seat.get(field)))
    code = best.get("seat_code") or ""
    grade, tags = _seat_profile(profiles, code)
    return {
        "name": best.get("name") or "",
        "seat_code": code or None,
        "seat_type": best.get("seat_type") or "normal",
        "alias": aliases.get(code) or None,
        "grade": grade,
        "tags": tags,
        "amount": str(_dec(best.get(field))),
    }


def enrich_lhb_rows(
    rows: list[dict],
    *,
    aliases: dict[str, str] | None = None,
    active: set[str] | None = None,
    profiles: dict[str, dict] | None = None,
) -> list[dict]:
    """给 `/market/lhb/detail` 的每条记录补页面列；`rows` 是 `LhbDetail.to_payload()` 输出。

    `profiles`：席位代码 → `{grade, tags}`（`lhb_seat_stats` 最新一版，调用方批量查）。
    """
    aliases = aliases or {}
    active = active or set()
    profiles = profiles or {}
    result: list[dict] = []
    for row in rows:
        # 投资者分类行不是席位（P14）：与四净额/买一卖一同一条判据，先整行剔出
        # seats 数组（页面 / agent 遍历席位数组不再需要自行过滤），其余席位保持原顺序。
        # 必须剔：否则 300044 会出现「四净额 null、买一=自然人」的自相矛盾。
        buy_seats = [
            seat
            for seat in (row.get("seats_buy") or [])
            if not is_investor_category_seat(seat.get("seat_code"), seat.get("name"))
        ]
        sell_seats = [
            seat
            for seat in (row.get("seats_sell") or [])
            if not is_investor_category_seat(seat.get("seat_code"), seat.get("name"))
        ]
        # 净额聚合用 domain 席位口径（与派生表同一条 `seat_type_net`），
        # 展示列（alias/grade/tags、top_buy/top_sell）仍用原 payload dict。
        domain_buy = [_seat_from_payload(seat) for seat in buy_seats]
        domain_sell = [_seat_from_payload(seat) for seat in sell_seats]
        net = _dec(row.get("net_buy"))
        inst = seat_type_net(domain_buy, domain_sell, "inst")
        north = seat_type_net(domain_buy, domain_sell, "north")
        active_net = seat_type_net(domain_buy, domain_sell, active=active)
        normal = seat_type_net(domain_buy, domain_sell, "normal")
        accum = _dec(row.get("accum_amount"))
        ratio = (net / accum).quantize(Decimal("0.0001")) if accum > 0 else None
        seats_buy = [
            {**seat, "alias": aliases.get(seat.get("seat_code") or ""), **_profile_fields(profiles, seat)}
            for seat in buy_seats
        ]
        seats_sell = [
            {**seat, "alias": aliases.get(seat.get("seat_code") or ""), **_profile_fields(profiles, seat)}
            for seat in sell_seats
        ]
        result.append(
            {
                **row,
                "seats_buy": seats_buy,
                "seats_sell": seats_sell,
                "inst_net": None if inst is None else str(inst),
                "north_net": None if north is None else str(north),
                "active_net": None if active_net is None else str(active_net),
                "normal_net": None if normal is None else str(normal),
                "net_ratio": str(ratio) if ratio is not None else None,
                "top_buy": _top_seat(
                    buy_seats, field="buy", aliases=aliases, profiles=profiles
                ),
                "top_sell": _top_seat(
                    sell_seats, field="sell", aliases=aliases, profiles=profiles
                ),
            }
        )
    return result
