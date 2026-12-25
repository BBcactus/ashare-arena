"""龙虎榜派生统计：个股资金画像、营业部（机构）统计、全市场资金面。

口径（内部研究口径，遵守历史数据的硬规则）：
- **一条 TRADE_ID 一条记录，金额不可跨记录相加**：个股统计只看该股的主记录
  （`is_primary`），多日/多榜原因并存时其余记录只保留原样；
- 机构、北向、普通席位分桶净额各自求和（跨买卖两榜按**完全相同行**去重，同一
  席位两榜同现只计一次 net，见 `seat_type_net`），不互相抵消；
- 拿不到的分桶留 None，不写 0。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.marketdata.domain.models import (
    LhbAliasProfileRow,
    LhbDetail,
    LhbMarketStatRow,
    LhbOrgRow,
    LhbSeat,
    LhbSeatEvent,
    LhbSeatStatsRow,
    LhbStockStatRow,
)
from app.shared.kernel.lhb import (
    INVESTOR_CATEGORY_SEAT_CODES,
    INVESTOR_CATEGORY_SEAT_NAMES,
)
from app.shared.kernel.trading_rules import normalize_code

_RATIO = Decimal("0.0001")
_CENT = Decimal("0.01")

# 席位分档：按 score 的分位切，184 个席位时复现旧版 3 S / 16 A / 38 B。
_GRADE_S = 0.984
_GRADE_A = 0.90
_GRADE_B = 0.69

# 打标阈值（对旧的 184 行完全分离，见 docs/design/concept-sectors.md §2.5/§4 S5）。
#: 活跃席位门槛：旧版 184 行里最小 n_buy 正好是 8（90 天窗口下 n_buy>=8 的席位约 188 个，
#: 与旧表同量级）。低于 8 次上榜的席位没有统计意义，写进去只会把评级池摊薄。
_MIN_ACTIVE_BUY = 8
_TAG_PREMIUM = Decimal("0.016")
#: 高连板：旧版 8% 在 2026-12 的 184 行里命中 69 家（37%），p75 才 10.7%，已经不算「高」。
#: 提到 12% 命中 42 家（23%，接近旧表 48/184=26%），p90=16.7% 才落在头部。
_TAG_LIANBAN = Decimal("0.12")
_TAG_SINGLE_STOCK = Decimal("0.5")

# 别名画像：行为标签与旧画像表一致；其余人工标签刷新时保留。
_BEHAVIOR_TAGS = frozenset({"大资金", "净卖出", "高胜率", "无近期交易"})
_ALIAS_WIN1 = Decimal("0.53")
_ALIAS_BIG_GROSS = Decimal(20000000000)
#: 别名 score 的绝对切分。旧的 70/60/50 在当前 92 个有分画像里 A 段为空
#: （最高 69.8），等于「A 级」不可达；改成 65/55/45 后 A6/B12/C25/D50，
#: 与席位分级（S3/A16/B38）的头部比例同量级。
_ALIAS_GRADE_CUTS = ((Decimal(65), "A"), (Decimal(55), "B"), (Decimal(45), "C"))
_STYLE_TAGS = {
    "短线打板": ("打板", "短线"),
    "量化打板": ("量化", "打板"),
    "多席位/短线": ("多席位", "短线"),
    "量化/趋势": ("量化", "趋势"),
    "活跃游资": (),
}

# 席位 score 的特征权重；缺失特征从分母剔除，不给 0 分。
_SEAT_WEIGHTS = {
    "net_sum": Decimal("0.30"),
    "n_buy": Decimal("0.20"),
    "ret1_mean": Decimal("0.20"),
    "ret3_mean": Decimal("0.10"),
    "win1": Decimal("0.10"),
    "lianban_hit": Decimal("0.10"),
}
_ALIAS_WEIGHTS = {
    "net_sum": Decimal("0.30"),
    "n_buy": Decimal("0.20"),
    "ret1_mean": Decimal("0.20"),
    "ret3_mean": Decimal("0.10"),
    "win1": Decimal("0.10"),
    "lianban_hit": Decimal("0.10"),
}


def _sum(values) -> Decimal | None:
    total = Decimal(0)
    seen = False
    for value in values:
        if value is None:
            continue
        total += value
        seen = True
    return total if seen else None


#: 东财「严重异常波动」榜（上榜原因含「严重异常期间」）不发行营业部席位，而是
#: 投资者分类行：2026-11-30 300044 *ST赛为的 5 类同时出现，且
#: 自然人 = 中小投资者 + 其他自然人（net −5,042,929.00 = 150,575,405.06 +
#: (−155,618,334.06)）——逐行求和会把同一笔钱计两次。这些行不是席位，净额与
#: 席位统计整行跳过。
#: 判据以**稳定标识 seat_code** 为准（常量在 `shared/kernel/lhb.py`，数据健康
#: 巡检用同一份判据发现上游换码——见 `system/domain/data_health.py`）：真实营业部
#: code 在同一记录里从不多名共用，跨记录最多两个改名变体；普通榜的真实席位即使
#: 名字恰好叫「自然人」，只要 code 是正常营业部代码就不会被剔。名称枚举只做
#: **无 code 时的兜底**（上游若丢 `OPERATEDEPT_CODE`）：仅当 seat_code 缺失且名字
#: 精确命中分类名才跳过，不单独决定剔除。见 docs/roadmap.md 三·六。


def is_investor_category_seat(seat_code: str | None, seat_name: str | None) -> bool:
    """是不是「严重异常波动」榜的投资者分类伪席位（判据以 `seat_code` 为准，名称仅兜底）。"""
    if seat_code:
        return seat_code in INVESTOR_CATEGORY_SEAT_CODES
    return (seat_name or "") in INVESTOR_CATEGORY_SEAT_NAMES


def seat_type_net(
    buy_seats: Sequence[LhbSeat],
    sell_seats: Sequence[LhbSeat],
    seat_type: str | None = None,
    active: AbstractSet[str] | None = None,
) -> Decimal | None:
    """某个席位类型在一条明细里的净额：跨买卖两榜按**完全相同行**去重后求和。

    东财同一席位同时进买榜、卖榜时，两榜发的是同一份行（`buy/sell/net` 全同）；
    旧实现把 `seats_buy + seats_sell` 的 `seat.net` 直接相加，这类席位的净额被
    计两次（P12 修复的既有双计，真库 5 个交易日完全重复席位 425 个、双计毛差
    ¥10,181,892,094.10）。去重键含金额：同名同代码但金额不同的行是不同席位
    （「机构专用」全部同名、`seat_code` 恒为 0，只按名字合并会把不同机构并成
    一个），必须都计。只在单榜出现的行带着自己的两列金额，按其自身 `net` 计入，
    不丢对侧列。没有任何该类型席位（或 `net` 全为 None）时返回 None，不写 0。

    去重键不含 `side` / `rank`：同一侧内完全相同的两行也会合并——这是防御性
    行为（现库同侧同额重复 0 例，425 个完全重复三元组每个恰好 1 买 1 卖两行）；
    若上游将来在同一榜发两行同额同席位，会被并成一份，按「同一行重复发布」处理。

    `seat_type` / `active` 是两个可选过滤：`seat_type="inst"` 只看该类型席位；
    `active={seat_code,…}` 只看活跃席位集合内的行（不按 seat_type 过滤——活跃
    席位池是从 normal 席位画像里选出来的）；两者同时给时取交集。投资者分类行
    （`is_investor_category_seat`，严重异常波动榜的伪席位）先于去重被跳过：类别
    相互重叠（自然人 = 中小 + 其他自然人），求和口径对它们不成立。

    真库逐席位手工重建验证（P12，不含投资者分类行）：north 210 / normal 389 条
    primary 记录与该函数的结果 0 差异（互补行合成 买 − 卖、重复行取一份）。
    """
    seen: set[
        tuple[str, str | None, Decimal | None, Decimal | None, Decimal | None]
    ] = set()
    nets: list[Decimal] = []
    for seat in list(buy_seats) + list(sell_seats):
        # 库里 seat_type 大小写不统一（历史行 INST/NORMAL/NORTH，新采集行小写），
        # 按小写判定，否则历史区间的机构/北向净额会被当成「没有该类型席位」。
        if seat_type is not None and (seat.seat_type or "").lower() != seat_type.lower():
            continue
        if active is not None and seat.seat_code not in active:
            continue
        if is_investor_category_seat(seat.seat_code, seat.name):
            continue
        key = (seat.name, seat.seat_code, seat.buy, seat.sell, seat.net)
        if key in seen:
            continue
        seen.add(key)
        if seat.net is not None:
            nets.append(seat.net)
    return sum(nets, Decimal(0)) if nets else None


def _ratio(numerator: Decimal | None, denominator: Decimal | None) -> Decimal | None:
    if numerator is None or denominator is None or denominator == 0:
        return None
    return (numerator / denominator).quantize(_RATIO, rounding=ROUND_HALF_UP)


def _abs_net(value: object) -> Decimal:
    """任意形态的金额（Decimal / int / float / 数字串 / None）→ |Decimal|；不可解析按 0。

    选择器三个消费方的 `net_buy` 形状不同（domain 对象是 Decimal、analysis 投影行是
    Numeric、profile payload 是 `str(Decimal)`），判据必须先归一到同一数域再比大小。
    """
    if value is None:
        return Decimal(0)
    try:
        return abs(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        return Decimal(0)


def select_primary_trade_id(candidates: Iterable[tuple[str, object]]) -> str:
    """同票同日多条 primary 记录时确定性选主记录的 `trade_id`（C 路线评审 F4）。

    判据：|net_buy| 最大者优先；并列按 `trade_id` 升序取最小（空串最小）。派生
    （`_primary_details`）、评分（`analysis.SqlCandidateSource.load`）、展示
    （`GetStockProfile._find`）三处共用本函数——旧实现分别是「批内第一条」「折叠取
    最大 trade_id」「取最小 trade_id」，同一份异常数据在派生/评分/详情页给出不同
    净买额与原因，属确定性缺口。异常本身仍由 `primary_count_anomalies` / profile
    notes 点名，这里不静默。空输入返回空串。
    """
    best_key: tuple[Decimal, str] | None = None
    best_id = ""
    for trade_id, net_buy in candidates:
        key = (-_abs_net(net_buy), str(trade_id))
        if best_key is None or key < best_key:
            best_key = key
            best_id = str(trade_id)
    return best_id


def _primary_details(details: Sequence[LhbDetail]) -> list[LhbDetail]:
    """按**归一 code** 去重的 primary 明细（多条 primary 走共享确定性选择器）。

    一只票恰好一条 `is_primary` 是上游前提（东财按 code 的 |净额| 最大者标记）；
    ≥2 条（含 `sh600000` / `600000` 混写）是异常，三个派生函数统一按归一 code 折叠
    后用 `select_primary_trade_id`（|净额| 降序 + trade_id 升序 tie-break）选定一条：
    与评分/展示三处同一判据（C 路线评审 F4），派生结果不再依赖上游行序。0 条
    primary 的票仍无统计（由 `primary_count_anomalies` 在用例层点名）。
    见 docs/roadmap.md 三·六。

    **入参必须是单日明细**：三个派生函数只在 `derive_lhb` / `derive_lhb_by_day`
    的按日分组上调用；若把跨日的同 code 明细混在一批传入，会被当成同一票折叠
    （旧实现不会折叠跨日）。`SyncLhb` 自 P10 起只传目标日明细。
    """
    groups: dict[str, list[LhbDetail]] = {}
    order: list[str] = []
    for detail in details:
        if not detail.is_primary:
            continue
        code = normalize_code(detail.code)
        if code not in groups:
            order.append(code)
        groups.setdefault(code, []).append(detail)
    primaries: list[LhbDetail] = []
    for code in order:
        group = groups[code]
        chosen = select_primary_trade_id(
            (detail.trade_id, detail.net_buy) for detail in group
        )
        primaries.append(next(d for d in group if str(d.trade_id) == chosen))
    return primaries


def stock_stats(details: list[LhbDetail]) -> list[LhbStockStatRow]:
    """每只上榜股票一行（取主记录，键为 `normalize_code` 后的 6 位码）。

    前提（P8 复审登记）：每只票恰好一条 `is_primary` 记录——东财适配器按 code 的
    |净额| 最大者标记。0 条让该票无个股统计、市场家数少算（只有**整批**都没有 primary
    时 `market_stat` 才返回 None）；≥2 条（含 `sh600000` / `600000` 混写）按归一 code
    折叠、用共享选择器 `select_primary_trade_id`（|净额| 降序 + trade_id 升序）定一条
    （C 路线评审 F4），与 `replace_lhb_derived` 的仓储去重键一致——个股统计不会再以
    同一票两行进入仓储被静默吞掉。异常本身由用例层在调用前用
    `primary_count_anomalies` 点名（P9）。见 docs/roadmap.md 三·六。

    分桶净额口径（P12）：`inst/north/normal` 各自 = 该类型席位跨买、卖两榜按
    「完全相同行」去重后的 `net` 之和（`seat_type_net`）。同一席位两榜同现时
    只计一次；互补行（买榜 sell=0、卖榜 buy=0）相加恰为 买 − 卖；同名同代码但
    金额不同是不同席位、都计。

    `top_buy_seat` / `concentration`（P13 复审）：只统计真实席位，投资者分类行
    （`is_investor_category_seat`）与净额用同一判据跳过——严重异常波动榜的
    「自然人」等分类行不会再成为买一或把集中度算成 100%；没有真实买席时两列
    都留 NULL。
    """
    rows: list[LhbStockStatRow] = []
    for detail in _primary_details(details):
        inst_net = seat_type_net(detail.seats_buy, detail.seats_sell, "inst")
        north_net = seat_type_net(detail.seats_buy, detail.seats_sell, "north")
        normal_net = seat_type_net(detail.seats_buy, detail.seats_sell, "normal")
        buy_seats = [
            seat
            for seat in detail.seats_buy
            if not is_investor_category_seat(seat.seat_code, seat.name)
        ]
        buys = sorted(
            (seat for seat in buy_seats if seat.buy is not None),
            key=lambda seat: seat.buy or Decimal(0),
            reverse=True,
        )
        total_buy = _sum(seat.buy for seat in buy_seats)
        top5_buy = _sum(seat.buy for seat in buys[:5])
        rows.append(
            LhbStockStatRow(
                code=normalize_code(detail.code),
                primary_trade_id=detail.trade_id,
                inst_net_amt=inst_net,
                seat_inst_net_amt=inst_net,
                north_net_amt=north_net,
                active_net_amt=None,
                normal_net_amt=normal_net,
                top_buy_seat=buys[0].name if buys else None,
                concentration=_ratio(top5_buy, total_buy),
            )
        )
    return rows


def market_stat(details: list[LhbDetail], trade_date: date) -> LhbMarketStatRow | None:
    """全市场龙虎榜资金面（上榜家数、净买入、机构净额、资金状态）。

    聚合用按归一 code 去重的 primary（多条走 `select_primary_trade_id`）：`lhb_count` 是上榜**家数**，
    混写（`sh600000` / `600000`）算一家，金额不按重复记录重复计。`record_count` /
    `metrics` 仍是原始输入计数（含非 primary 与重复记录），用于排障对照。
    `inst_net_amt` 与 `stock_stats` 同一口径（`seat_type_net`：跨两榜按完全相同
    行去重后的 net 之和），不是 `buy_inst - sell_inst`（后者是买榜、卖榜毛额之差，
    会丢掉单侧席位行上的对侧金额，见 docs/data-model.md）。
    """
    primaries = _primary_details(details)
    if not primaries:
        return None
    net_total = _sum(detail.net_buy for detail in primaries)
    inst_total = _sum(
        seat_type_net(detail.seats_buy, detail.seats_sell, "inst")
        for detail in primaries
    )
    score = _ratio(inst_total, net_total)
    state = None
    if score is not None:
        if score >= Decimal("0.1"):
            state = "机构主导"
        elif score <= Decimal("-0.1"):
            state = "机构出货"
        else:
            state = "分歧"
    top = sorted(
        (detail for detail in primaries if detail.net_buy is not None),
        key=lambda detail: detail.net_buy or Decimal(0),
        reverse=True,
    )[:10]
    return LhbMarketStatRow(
        trade_date=trade_date,
        lhb_count=len(primaries),
        record_count=len(details),
        net_amt=net_total,
        inst_net_amt=inst_total,
        active_net_amt=None,
        capital_score=score,
        capital_state=state,
        top_net=tuple(
            {
                "code": normalize_code(detail.code),
                "name": detail.name,
                "net_buy": str(detail.net_buy) if detail.net_buy is not None else None,
                "reason": detail.reason,
            }
            for detail in top
        ),
        metrics={
            "primary": sum(1 for detail in details if detail.is_primary),
            "records": len(details),
            "seats": sum(len(detail.seats_buy) + len(detail.seats_sell) for detail in details),
        },
    )


def org_stats(details: list[LhbDetail]) -> list[LhbOrgRow]:
    """机构/北向营业部按归一 `(code, 席位名)` 聚合（买卖次数、净额、占该股成交比留空）。

    金额口径：buy 桶累加买入侧席位的 `seat.buy`，sell 桶累加卖出侧席位的 `seat.sell`
    （P11 修复：旧实现两侧都累加 `seat.buy`，卖出桶装的是买列金额——该列为 0 时表现为
    `sell_amt=0`，非 0 时是错误非零值）；`net_amt = buy_amt - sell_amt`。

    只统计按归一 code 折叠、`select_primary_trade_id` 选定的 primary，桶键与 `replace_lhb_derived`
    的去重键一致：混写 `sh600000` / `600000` 不会出现同一票两桶、后一桶被仓储
    静默吞掉或金额重复计。普通营业部（`normal`）不进本表。

    投资者分类行（`is_investor_category_seat`，P14）：本表是**营业部**维度，分类行
    不是营业部、也没有归属营业部，与净额用同一判据整行跳过——2026-11-30 300044 的
    `深股通投资者`（seat_type=north）不再留下 `(300044, 深股通投资者)` 0/0 桶。
    """
    buckets: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"buy": Decimal(0), "sell": Decimal(0), "buy_times": 0, "sell_times": 0}
    )
    for detail in _primary_details(details):
        code = normalize_code(detail.code)
        for side, seats in (("buy", detail.seats_buy), ("sell", detail.seats_sell)):
            for seat in seats:
                if (seat.seat_type or "").lower() not in ("inst", "north"):
                    continue
                if is_investor_category_seat(seat.seat_code, seat.name):
                    continue
                key = (code, seat.name)
                bucket = buckets[key]
                # sell 桶吃 sell 侧席位的卖出金额：东财席位行买卖两列都有值，
                # 两侧都累加 `seat.buy` 会让卖出桶装进买列金额（常为 0、也可错误非零）。
                amount = seat.buy if side == "buy" else seat.sell
                bucket[side] += amount if amount is not None else Decimal(0)
                bucket[f"{side}_times"] += 1
    rows: list[LhbOrgRow] = []
    for (code, seat_name), bucket in buckets.items():
        net = bucket["buy"] - bucket["sell"]
        rows.append(
            LhbOrgRow(
                code=code,
                explanation=seat_name,
                buy_amt=bucket["buy"],
                sell_amt=bucket["sell"],
                net_amt=net,
                ratio=None,
                buy_times=bucket["buy_times"],
                sell_times=bucket["sell_times"],
            )
        )
    return rows


def derive_lhb(
    details: list[LhbDetail], trade_date: date
) -> tuple[list[LhbStockStatRow], LhbMarketStatRow | None, list[LhbOrgRow]]:
    """向后兼容的入口：整批按目标日派生（调用方保证明细只有目标日）。

    混合交易日请用 `derive_lhb_by_day`：每行必须落在自己的交易日，不能把
    另一天的净额/席位折进目标日。
    """
    return stock_stats(details), market_stat(details, trade_date), org_stats(details)


def primary_count_anomalies(details: Sequence[LhbDetail]) -> dict[str, int]:
    """按**归一化 code** 统计 `is_primary` 条数，返回不为 1 的 `{code: 条数}`（0 与 ≥2 都是异常）。

    计数键必须与 `replace_lhb_derived` 的去重键一致（`normalize_code(code)`）：同一只票
    写成 `sh600000` / `600000` 各一条 primary 时，仓储会按归一 code 丢掉一行，按原始
    写法计数却会数成两只各一条的正常票、漏报异常。本函数为发现「只有非 primary 行」的票，
    对**全部**明细（不只 primary）归一 code：任何非法 code 都会在这里抛 `InvalidArgument`——
    primary 的非法 code 即使没有这道检查也会在派生写入（归一 / 去重）时失败；非 primary
    的非法 code 以前不进派生层，现在会更早失败。别读成「所有脏码都被静默处理」。

    `stock_stats` / `market_stat` / `org_stats` 假设每票恰好一条 primary：0 条让该票
    无个股统计、市场家数少算；≥2 条按归一 code 折叠、`select_primary_trade_id` 定一条
    （三个派生函数统一，见 `_primary_details`），不会重复计家数/金额。本函数不改派生结果，只让用例层在写库前
    把异常点名（warning + 返回 fact），不因此把整批判失败。空输入返回空对象。
    """
    counts = Counter(
        normalize_code(detail.code) for detail in details if detail.is_primary
    )
    codes = {normalize_code(detail.code) for detail in details}
    return {code: counts.get(code, 0) for code in sorted(codes) if counts.get(code, 0) != 1}


def derive_lhb_by_day(
    details: list[LhbDetail],
) -> dict[date, tuple[list[LhbStockStatRow], LhbMarketStatRow | None, list[LhbOrgRow]]]:
    """按明细各自的 `trade_date` 分组派生，只返回本批实际出现的交易日。

    返回 `(个股统计, 市场统计, 营业部统计)` 三元组按日期索引。P9 起目标日没有明细时
    `SyncLhb` 直接跳过派生重写（保留既有行，与 raw 层同一 `no_target_rows` 守卫），
    不再预置目标日空组——空组曾可被误用来「整日删掉目标日派生行」，去掉后键不存在，
    误用会 `KeyError` 而不是静默清空。目标日判据统一由 `target_day_details` 表达。

    `SyncLhb` 自 P10 起只派生目标日（`derive_lhb(target_details, target)`），不再调用
    本函数——顺带日不进入派生计算，其脏 code 不影响本批。本函数当前没有生产调用方，
    保留为逐日派生入口：每行必须落在自己的 `trade_date`（同 code 跨日各成一行，
    不折叠），调用方按需从返回的字典取组。
    """
    groups: dict[date, list[LhbDetail]] = {}
    for detail in details:
        groups.setdefault(detail.trade_date, []).append(detail)
    return {
        day: derive_lhb(day_details, day)
        for day, day_details in sorted(groups.items())
    }


# -- 席位画像 -------------------------------------------------------------


def _avg(values: Sequence[Decimal | None]) -> Decimal | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return (sum(present) / Decimal(len(present))).quantize(_RATIO, rounding=ROUND_HALF_UP)


def _avg_weighted(
    pairs: Sequence[tuple[Decimal | None, Decimal | None]]
) -> Decimal | None:
    """按权重（这里用买入次数）加权平均；缺值不参与，权重为 0 也不参与。"""
    total = Decimal(0)
    weight = Decimal(0)
    for value, w in pairs:
        if value is None or w is None or w <= 0:
            continue
        total += value * w
        weight += w
    if weight == 0:
        return None
    return (total / weight).quantize(_RATIO, rounding=ROUND_HALF_UP)


def _pct_ranks(values: Sequence[Decimal | None]) -> list[Decimal | None]:
    """平均秩分位（0..1）；缺失值返回 None，不当作最差或最好。"""
    present = sorted(
        (value, index) for index, value in enumerate(values) if value is not None
    )
    ranks: list[Decimal | None] = [None] * len(values)
    count = len(present)
    if count == 0:
        return ranks
    if count == 1:
        ranks[present[0][1]] = Decimal(0)
        return ranks
    index = 0
    while index < count:
        end = index
        while end + 1 < count and present[end + 1][0] == present[index][0]:
            end += 1
        rank = Decimal(index + end) / Decimal(2)
        pct = rank / Decimal(count - 1)
        for position in range(index, end + 1):
            ranks[present[position][1]] = pct
        index = end + 1
    return ranks


def _composite_score(
    features: Sequence[Mapping[str, Decimal | None]],
    weights: Mapping[str, Decimal],
) -> list[Decimal | None]:
    ranks = {
        name: _pct_ranks([feature.get(name) for feature in features]) for name in weights
    }
    scores: list[Decimal | None] = []
    for index in range(len(features)):
        total = Decimal(0)
        weight = Decimal(0)
        for name, w in weights.items():
            rank = ranks[name][index]
            if rank is None:
                continue
            total += w * rank
            weight += w
        scores.append(
            (total / weight * 100).quantize(_CENT, rounding=ROUND_HALF_UP)
            if weight
            else None
        )
    return scores


def _grade_by_rank(scores: Sequence[Decimal | None]) -> list[str]:
    ranks = _pct_ranks(scores)
    grades: list[str] = []
    for rank in ranks:
        if rank is None:
            grades.append("观察池")
        elif rank >= Decimal(str(_GRADE_S)):
            grades.append("S")
        elif rank >= Decimal(str(_GRADE_A)):
            grades.append("A")
        elif rank >= Decimal(str(_GRADE_B)):
            grades.append("B")
        else:
            grades.append("观察池")
    return grades


def seat_tags(
    *,
    n_buy: int | None,
    n_sell: int | None,
    ret1_mean: Decimal | None,
    lianban_hit: Decimal | None,
    hhi: Decimal | None,
) -> tuple[str, ...]:
    """席位的规则标签；顺序固定为 高溢价 / 高连板 / 出货型 / 单票型。"""
    tags: list[str] = []
    if ret1_mean is not None and ret1_mean >= _TAG_PREMIUM:
        tags.append("高溢价")
    if lianban_hit is not None and lianban_hit >= _TAG_LIANBAN:
        tags.append("高连板")
    if n_buy is not None and n_sell is not None and n_sell >= n_buy:
        tags.append("出货型")
    if hhi is not None and hhi >= _TAG_SINGLE_STOCK:
        tags.append("单票型")
    return tuple(tags)


def _limit_pct(code: str) -> Decimal:
    """涨跌停幅度：创业/科创 20%，北交 30%，其余 10%（含主板 ST）。"""
    bare = code[-6:]
    if bare.startswith(("30", "68")):
        return Decimal("0.20")
    if bare.startswith(("4", "8", "92")):
        return Decimal("0.30")
    return Decimal("0.10")


def _return_basis(
    base_row: tuple[date, Decimal | None, Decimal | None],
    forward_row: tuple[date, Decimal | None, Decimal | None],
) -> tuple[Decimal, Decimal] | None:
    """取同一口径的 (基准价, 后续价)：两端都有 adj_close 才用复权价，否则都用原价。

    不允许一端 adj、一端 close 地混算：kline_daily 的 adj_close 目前全库 NULL，
    混算时段（回填到一半）会把除权跳空当成真实涨跌。全 NULL 时统一回退 close，
    精度损失只发生在除权除息日。
    """
    base_close, base_adj = base_row[1], base_row[2]
    forward_close, forward_adj = forward_row[1], forward_row[2]
    if base_adj is not None and forward_adj is not None:
        return base_adj, forward_adj
    if base_close is not None and forward_close is not None:
        return base_close, forward_close
    return None


def _pair_return(pair: tuple[Decimal, Decimal] | None) -> Decimal | None:
    if pair is None or pair[0] == 0:
        return None
    ratio = (pair[1] - pair[0]) / pair[0]
    return ratio.quantize(_RATIO, rounding=ROUND_HALF_UP)


def seat_events_with_returns(
    events: Sequence[LhbSeatEvent],
    bars: Mapping[str, Sequence[tuple[date, Decimal | None, Decimal | None]]],
) -> list[LhbSeatEvent]:
    """用日线补每个事件的 T+1 / T+3 收盘收益与「连板」标记。

    `bars[code]` 是按日期升序的 `(trade_date, close, adj_close)`；收益优先用
    adj_close，但要求**基准日与后续日都有** adj_close 才用（详见 `_return_basis`），
    否则两端统一回退 close（不复权，除权除息日会偏）。`next_lianban` = 次日与
    T+2 连续收盘涨停（连板），涨停用未复权 close 对比按板块幅度算出的涨停价；
    旧版 184 行的 `lianban_hit` 均值约 6%~10%，用「次日单日涨停」会高到 20%+，
    用连续两板才与旧口径同量级。
    """
    indexes: dict[str, dict[date, int]] = {}
    for code, series in bars.items():
        indexes[code] = {row[0]: index for index, row in enumerate(series)}

    enriched: list[LhbSeatEvent] = []
    for event in events:
        series = bars.get(event.code) or ()
        position = indexes.get(event.code, {}).get(event.trade_date)
        if position is None:
            enriched.append(event)
            continue
        base_close = series[position][1]
        ret1 = ret3 = None
        if position + 1 < len(series):
            ret1 = _pair_return(_return_basis(series[position], series[position + 1]))
        if position + 3 < len(series):
            ret3 = _pair_return(_return_basis(series[position], series[position + 3]))
        next_lianban = None
        if position + 2 < len(series) and base_close is not None:
            next_close = series[position + 1][1]
            after_close = series[position + 2][1]
            if next_close is not None and after_close is not None:
                pct = _limit_pct(event.code)
                limit1 = (base_close * (1 + pct)).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
                limit2 = (next_close * (1 + pct)).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
                next_lianban = next_close >= limit1 and after_close >= limit2
        enriched.append(
            replace(event, ret1=ret1, ret3=ret3, next_lianban=next_lianban)
        )
    return enriched


def seat_stats(
    events: Sequence[LhbSeatEvent],
    *,
    as_of: date,
    window_days: int = 90,
    min_buy: int = _MIN_ACTIVE_BUY,
) -> list[LhbSeatStatsRow]:
    """按席位聚合窗口内的龙虎榜行为，给 score/grade/tags。

    - 只统计 `seat_type == "normal"` 的席位（机构/北向另有画像，不能混进游资活跃度）；
    - **投资者分类行不算席位**（`is_investor_category_seat`，P14 复审 P2-2）：五类分类行
      共用 `seat_code=10000128629`，按 code 分组会拼出一个不存在的「营业部」（名字来自
      一类、金额来自另一类）；与净额/营业部统计/展示层同一条判据整行跳过。`min_buy=0`
      的别名成员口径（`refresh_seat_stats`）同样生效；
    - `min_buy` 是写入门槛（默认 8，见 `_MIN_ACTIVE_BUY`）；别名画像要拿全量成员，
      传 0 即可，避免活跃度不够的成员被误判成「无近期交易」；
    - 同一 `(trade_date, code)` 视为一次事件：同侧多榜单只取金额最大的一行，
      避免同一只股票因多个上榜原因被重复累加；
    - 收益/连板次数只数买入事件；缺数据的比例留 None。
    """
    window_start = as_of - timedelta(days=window_days)
    # 库里 seat_type 大小写不统一（NORMAL / normal 都有），统一按小写判定。
    usable = [
        event
        for event in events
        if event.seat_code
        and (event.seat_type or "").lower() == "normal"
        and window_start <= event.trade_date <= as_of
        and not is_investor_category_seat(event.seat_code, event.seat_name)
    ]
    inst_keys = {
        (event.trade_date, event.code)
        for event in events
        if (event.seat_type or "").lower() == "inst"
    }

    by_seat: dict[str, list[LhbSeatEvent]] = defaultdict(list)
    for event in usable:
        by_seat[event.seat_code].append(event)

    raw: list[dict] = []
    for seat_code, rows in by_seat.items():
        cells: dict[tuple[date, str], dict] = {}
        for event in rows:
            cell = cells.setdefault(
                (event.trade_date, event.code),
                {"buy": None, "sell": None, "ret1": None, "ret3": None, "next_lianban": None},
            )
            if event.side == "buy":
                if event.buy is not None:
                    cell["buy"] = (
                        event.buy if cell["buy"] is None else max(cell["buy"], event.buy)
                    )
                if cell["ret1"] is None and event.ret1 is not None:
                    cell["ret1"] = event.ret1
                if cell["ret3"] is None and event.ret3 is not None:
                    cell["ret3"] = event.ret3
                if cell["next_lianban"] is None and event.next_lianban is not None:
                    cell["next_lianban"] = event.next_lianban
            elif event.side == "sell" and event.sell is not None:
                cell["sell"] = (
                    event.sell if cell["sell"] is None else max(cell["sell"], event.sell)
                )

        buy_cells = [cell for cell in cells.values() if cell["buy"] is not None]
        sell_cells = [cell for cell in cells.values() if cell["sell"] is not None]
        n_buy = len(buy_cells)
        n_sell = len(sell_cells)
        # 买卖总额只给别名画像算「大资金」，不落 `lhb_seat_stats` 表。
        buy_sum = _sum(cell["buy"] for cell in buy_cells)
        sell_sum = _sum(cell["sell"] for cell in sell_cells)
        net_sum = None
        if buy_cells or sell_cells:
            net_sum = sum(
                (cell["buy"] or Decimal(0)) - (cell["sell"] or Decimal(0))
                for cell in cells.values()
                if cell["buy"] is not None or cell["sell"] is not None
            )
        ret1_mean = _avg([cell["ret1"] for cell in buy_cells])
        ret3_mean = _avg([cell["ret3"] for cell in buy_cells])
        ret1_present = [cell["ret1"] for cell in buy_cells if cell["ret1"] is not None]
        win1 = (
            _ratio(
                Decimal(sum(1 for value in ret1_present if value > 0)),
                Decimal(len(ret1_present)),
            )
            if ret1_present
            else None
        )
        limit_present = [
            cell["next_lianban"] for cell in buy_cells if cell["next_lianban"] is not None
        ]
        lianban_hit = (
            _ratio(
                Decimal(sum(1 for hit in limit_present if hit)),
                Decimal(len(limit_present)),
            )
            if limit_present
            else None
        )
        inst_cooccur = (
            _ratio(
                Decimal(sum(1 for key, _ in _buy_keys(cells) if key in inst_keys)),
                Decimal(n_buy),
            )
            if n_buy
            else None
        )

        per_code: dict[str, Decimal] = defaultdict(lambda: Decimal(0))
        for key, cell in cells.items():
            if cell["buy"] is not None:
                per_code[key[1]] += cell["buy"]
        total_buy = sum(per_code.values(), Decimal(0))
        hhi = None
        if total_buy > 0:
            hhi = sum(
                ((amount / total_buy) ** 2 for amount in per_code.values()),
                Decimal(0),
            ).quantize(_RATIO, rounding=ROUND_HALF_UP)

        if n_buy < min_buy:
            continue
        names = Counter(event.seat_name for event in rows if event.seat_name)
        raw.append(
            {
                "seat_code": seat_code,
                "seat_name": names.most_common(1)[0][0] if names else None,
                "n_buy": n_buy,
                "n_sell": n_sell,
                "net_sum": net_sum,
                "buy_sum": buy_sum,
                "sell_sum": sell_sum,
                "ret1_mean": ret1_mean,
                "ret3_mean": ret3_mean,
                "win1": win1,
                "lianban_hit": lianban_hit,
                "inst_cooccur": inst_cooccur,
                "hhi": hhi,
            }
        )

    scores = _composite_score(raw, _SEAT_WEIGHTS)
    grades = _grade_by_rank(scores)
    rows: list[LhbSeatStatsRow] = []
    for index, values in enumerate(raw):
        rows.append(
            LhbSeatStatsRow(
                **values,
                as_of_date=as_of,
                window_days=window_days,
                score=scores[index],
                grade=grades[index],
                tags=seat_tags(
                    n_buy=values["n_buy"],
                    n_sell=values["n_sell"],
                    ret1_mean=values["ret1_mean"],
                    lianban_hit=values["lianban_hit"],
                    hhi=values["hhi"],
                ),
            )
        )
    rows.sort(
        key=lambda row: (row.score is None, -(row.score or Decimal(0)), row.seat_code)
    )
    return rows


def _buy_keys(cells: Mapping[tuple[date, str], Mapping]):
    return (
        (key, cell) for key, cell in cells.items() if cell["buy"] is not None
    )


def _style_tags(style: str | None) -> list[str]:
    if not style:
        return []
    tags: list[str] = []
    for raw in style.replace("／", "/").split("/"):
        token = raw.strip()
        if not token:
            continue
        for tag in _STYLE_TAGS.get(token, (token,)):
            if tag not in tags:
                tags.append(tag)
    return tags


def alias_profile_tags(
    *,
    style: str | None,
    existing_tags: Sequence[str],
    win1: Decimal | None,
    net_sum: Decimal | None,
    gross: Decimal | None,
    has_stats: bool,
) -> tuple[str, ...]:
    """别名画像的行为标签：风格词 + 人工标签（保留）+ 规则标签。"""
    tags = _style_tags(style)

    def add(tag: str) -> None:
        if tag not in tags:
            tags.append(tag)

    for tag in existing_tags:
        if tag not in _BEHAVIOR_TAGS:
            add(tag)
    if not has_stats:
        add("无近期交易")
        return tuple(tags)
    if win1 is not None and win1 >= _ALIAS_WIN1:
        add("高胜率")
    if gross is not None and gross >= _ALIAS_BIG_GROSS:
        add("大资金")
    if net_sum is not None and net_sum < 0:
        add("净卖出")
    return tuple(tags)


def alias_grade(score: Decimal | None) -> str | None:
    """别名画像的绝对分档（A/B/C/D）；无分（窗口内无成员统计）留 None。"""
    if score is None:
        return None
    for cut, grade in _ALIAS_GRADE_CUTS:
        if score >= cut:
            return grade
    return "D"


def alias_profiles(
    members: Sequence[Mapping],
    stats: Sequence[LhbSeatStatsRow],
    *,
    existing: Mapping[str, Mapping],
    as_of: date,
    window_days: int = 90,
) -> list[LhbAliasProfileRow]:
    """从别名-席位映射聚合画像（只更新 `existing` 里已有的别名）。

    `members` 每行至少含 `alias` / `seat_code` / `style`；`existing` 是
    `alias -> {alias_type, style, tags}`。不自动生成别名，也不更新
    `n_days/n_codes/top_codes/max_net*` 这些需要事件明细的字段。
    """
    stats_by_code = {row.seat_code: row for row in stats}
    codes_by_alias: dict[str, set[str]] = defaultdict(set)
    styles_by_alias: dict[str, list[str]] = defaultdict(list)
    for member in members:
        alias = member.get("alias")
        seat_code = member.get("seat_code")
        if not alias or not seat_code:
            continue
        if alias not in existing:
            continue
        codes_by_alias[alias].add(seat_code)
        style = member.get("style")
        if style:
            styles_by_alias[alias].append(style)

    raw: list[dict] = []
    for alias, seed in existing.items():
        codes = sorted(codes_by_alias.get(alias, ()))
        if not codes:
            continue
        member_stats = [stats_by_code[code] for code in codes if code in stats_by_code]
        styles = styles_by_alias.get(alias, [])
        style = (
            Counter(styles).most_common(1)[0][0] if styles else seed.get("style")
        )
        n_buy_values = [row.n_buy for row in member_stats if row.n_buy is not None]
        n_sell_values = [row.n_sell for row in member_stats if row.n_sell is not None]
        n_buy = sum(n_buy_values) if n_buy_values else None
        n_sell = sum(n_sell_values) if n_sell_values else None
        buy_sum = _sum(row.buy_sum for row in member_stats)
        sell_sum = _sum(row.sell_sum for row in member_stats)
        net_values = [row.net_sum for row in member_stats if row.net_sum is not None]
        net_sum = sum(net_values, Decimal(0)) if net_values else None
        gross = (
            (buy_sum + sell_sum)
            if buy_sum is not None and sell_sum is not None
            else None
        )
        events = (n_buy or 0) + (n_sell or 0)
        avg_net = (
            (net_sum / Decimal(events)).quantize(_CENT, rounding=ROUND_HALF_UP)
            if net_sum is not None and events
            else None
        )
        ret1_mean = _avg_weighted(
            [(row.ret1_mean, row.n_buy) for row in member_stats]
        )
        ret3_mean = _avg_weighted(
            [(row.ret3_mean, row.n_buy) for row in member_stats]
        )
        win1 = _avg_weighted([(row.win1, row.n_buy) for row in member_stats])
        lianban_hit = _avg_weighted(
            [(row.lianban_hit, row.n_buy) for row in member_stats]
        )
        inst_cooccur = _avg_weighted(
            [(row.inst_cooccur, row.n_buy) for row in member_stats]
        )
        top_seats = sorted(
            (
                {
                    "net": None if row.net_sum is None else str(row.net_sum),
                    "code": row.seat_code,
                    "name": row.seat_name,
                }
                for row in member_stats
            ),
            key=lambda item: Decimal(item["net"] or "0"),
            reverse=True,
        )[:5]
        raw.append(
            {
                "alias": alias,
                "alias_type": seed.get("alias_type") or "youzi",
                "style": style,
                "seat_count": len(codes),
                "window_days": window_days,
                "n_buy": n_buy,
                "n_sell": n_sell,
                "buy_sum": buy_sum,
                "sell_sum": sell_sum,
                "net_sum": net_sum,
                "avg_net": avg_net,
                "ret1_mean": ret1_mean,
                "ret3_mean": ret3_mean,
                "win1": win1,
                "lianban_hit": lianban_hit,
                "inst_cooccur": inst_cooccur,
                "top_seats": tuple(top_seats),
                "last_active": as_of,
                "tags": alias_profile_tags(
                    style=style,
                    existing_tags=tuple(seed.get("tags") or ()),
                    win1=win1,
                    net_sum=net_sum,
                    gross=gross,
                    has_stats=bool(member_stats),
                ),
            }
        )

    scores = _composite_score(raw, _ALIAS_WEIGHTS)
    order = sorted(
        range(len(raw)),
        key=lambda index: (
            raw[index]["n_buy"] is None,
            -(raw[index]["n_buy"] or 0),
            raw[index]["alias"],
        ),
    )
    ranks = {index: position + 1 for position, index in enumerate(order)}
    rows: list[LhbAliasProfileRow] = []
    for index, values in enumerate(raw):
        score = scores[index]
        rows.append(
            LhbAliasProfileRow(
                **values,
                activity_rank=ranks[index],
                score=score,
                grade=alias_grade(score),
            )
        )
    return rows
