"""撮合纯函数：盘口闸门 / 价格校验 / 五档吃单。

规则唯一事实来源：`docs/trading-engine.md` §5、`docs/trading-rules-reference.md` §2–§4。
本模块不碰数据库、不读时钟（`now` 由调用方传入），因此可以精确单测。

关键口径：
- **限价是拦截线**：买单只吃价格 ≤ 限价的卖档，卖单只吃价格 ≥ 限价的买档；
- **单笔成交费按委托累计成交额计**：佣金最低 5 元是「每笔委托」而不是「每档成交」，
  分档成交时 `fee(本次) = fee(累计成交额) − fee(之前累计成交额)`，否则拆成 5 档会被
  收 5 次最低佣金，和冻结的预估费用对不上；
- **资金/可卖数量是硬约束**：买不到就不成交，形成 `risk.cash` gap，绝不透支；
- **贴板排队**（item 209）：涨停/跌停贴板时真实市场是排队，五档快照只能看到封单量，
  看不到队列位置。`plan_order_fills` 按「区间成交量消耗队列 + 撤单让位」推进队列，
  排到队首且区间还有余量才成交（价格固定为涨停/跌停价）。口径见本文件
  `plan_seal_queue` 的注释（唯一事实源）与 `docs/trading-engine.md` §5。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal

from app.shared.kernel.time import trade_date_of
from app.shared.kernel.trading_rules import (
    Fee,
    Side,
    calc_fee,
)
from app.trading.domain.fill_probability import bernoulli_uniform
from app.trading.domain.models import BookView, money
from app.trading.domain.price_band import (
    check_price as check_price_band,
)
from app.trading.domain.price_band import (
    effective_band,
    in_limit_band,
)


@dataclass(frozen=True, slots=True)
class Cage:
    """价格笼子区间（科创/创业），`None` 表示该侧不设限。"""

    lo: Decimal | None = None
    hi: Decimal | None = None


@dataclass(frozen=True, slots=True)
class _BandQuote:
    """旧签名的行情适配器：只填 `PriceBand` 需要的字段。"""

    price: Decimal | None
    prev_close: Decimal | None
    limit_up: Decimal | None
    limit_down: Decimal | None
    as_of: datetime | None = None
    trade_date: date | None = None


@dataclass(frozen=True, slots=True)
class FillPlan:
    price: Decimal
    qty: int
    amount: Decimal
    fee: Fee
    level: int


@dataclass(frozen=True, slots=True)
class MatchPlan:
    fills: tuple[FillPlan, ...] = ()
    gaps: tuple[str, ...] = ()
    benchmark: Decimal | None = None
    avg_price: Decimal | None = None
    slippage: Decimal | None = None


def book_gap(book: BookView, *, now: datetime, max_age_seconds: float) -> str | None:
    """盘口闸门：没时间戳 / 不是今天 / 太旧，一律不撮（缺数据不当 0）。"""
    if book.ts is None:
        return "book.no_trade_date"
    if book.trade_date is None or book.trade_date != trade_date_of(now):
        return "book.not_today"
    if (now - book.ts).total_seconds() > max_age_seconds:
        return "book.stale"
    return None


def price_cage(
    code: str,
    *,
    side: Side,
    book: BookView,
    last_price: Decimal | None = None,
    prev_close: Decimal | None = None,
) -> Cage | None:
    """科创/创业价格笼子（薄适配器，区间计算在 `price_band.effective_band`）。

    保留旧签名供既有调用点/测试使用；新代码直接用 `price_band.effective_band`。
    """
    band = effective_band(
        code,
        side,
        _BandQuote(
            price=last_price,
            prev_close=prev_close,
            limit_up=None,
            limit_down=None,
        ),
        book,
    )
    if band.cage_lo is None and band.cage_hi is None:
        return None
    return Cage(lo=band.cage_lo, hi=band.cage_hi)


def check_price(
    code: str,
    *,
    side: Side,
    price: Decimal,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
    book: BookView,
    last_price: Decimal | None = None,
    prev_close: Decimal | None = None,
) -> list[str]:
    """涨跌停校验 + 价格笼子（薄适配器，判定在 `price_band.check_price`）。

    `limit_up` / `limit_down` 为 `None` 表示当日无涨跌幅（上市初期），
    此时跳过涨跌停校验；价格笼子（科创创业）照旧生效。
    """
    return check_price_band(
        code,
        side,
        price,
        _BandQuote(
            price=last_price,
            prev_close=prev_close,
            limit_up=limit_up,
            limit_down=limit_down,
        ),
        book,
    )


def fee_delta(side: Side, prior_amount: Decimal, added_amount: Decimal) -> Fee:
    """按委托累计成交额计费，返回本次增量（最低佣金只收一次）。

    `prior_amount == 0` 表示这是本委托的第一笔成交——此时不能拿
    `calc_fee(0)`（它也会收最低 5 元）当「已付费用」，否则第一档会漏收佣金。
    """
    if prior_amount <= 0:
        return calc_fee(side, added_amount)
    before = calc_fee(side, prior_amount)
    after = calc_fee(side, prior_amount + added_amount)
    return Fee(
        commission=after.commission - before.commission,
        stamp_tax=after.stamp_tax - before.stamp_tax,
        transfer_fee=after.transfer_fee - before.transfer_fee,
        total=after.total - before.total,
    )


def _max_affordable(
    side: Side, price: Decimal, max_qty: int, cash: Decimal, prior_amount: Decimal
) -> int:
    """在 `cash` 内最多能买多少股（含费，二分；费用随成交额单调递增）。"""
    if max_qty <= 0 or cash <= 0:
        return 0

    def cost(qty: int) -> Decimal:
        amount = money(price * qty)
        return amount + fee_delta(side, prior_amount, amount).total

    lo, hi = 0, max_qty
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if cost(mid) <= cash:
            lo = mid
        else:
            hi = mid - 1
    return lo


def plan_fills(
    *,
    side: Side,
    limit_price: Decimal,
    remaining_qty: int,
    book: BookView,
    prior_amount: Decimal = Decimal(0),
    cash_for_order: Decimal | None = None,
    qty_for_order: int | None = None,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
) -> MatchPlan:
    """五档吃单计划。`cash_for_order`/`qty_for_order` 是**扣除其他委托冻结后**本单可用额度。"""
    gaps: list[str] = []
    levels = book.asks if side is Side.BUY else book.bids

    if not levels:
        gaps.append("book.empty_asks" if side is Side.BUY else "book.empty_bids")
        return MatchPlan(gaps=tuple(gaps))

    # 一侧全贴涨跌停 → 真实市场是排队而不是有量可吃，记 gap 不硬撮（§2）
    if (
        side is Side.BUY
        and limit_up is not None
        and all(level.price >= limit_up for level in levels)
    ):
        gaps.append("book.limit_up")
    elif (
        side is Side.SELL
        and limit_down is not None
        and all(level.price <= limit_down for level in levels)
    ):
        gaps.append("book.limit_down")

    if side is Side.BUY:
        eligible = [level for level in levels if level.price <= limit_price]
    else:
        eligible = [level for level in levels if level.price >= limit_price]
    if not eligible:
        gaps.append("book.no_fill_in_limit")
        return MatchPlan(gaps=tuple(gaps))

    remaining = remaining_qty
    budget_cash = cash_for_order if cash_for_order is not None else Decimal(999999999999)
    budget_qty = qty_for_order if qty_for_order is not None else remaining
    filled_amount = Decimal("0.00")
    fills: list[FillPlan] = []
    cash_short = False
    qty_short = False
    out_of_band = False

    for index, level in enumerate(eligible):
        if remaining <= 0:
            break
        # 撮合兜底：任何一档成交价都必须落在涨跌停区间内。盘口价格永远在板内，
        # 出板说明上游行情或涨跌停算错了（2026-12-04 600459 串号事故：拿错行情
        # 算出的板内价「自洽」，只有外部锚点 / 身份校验能戳穿，这里是最后一道闸）。
        if not in_limit_band(level.price, limit_up=limit_up, limit_down=limit_down):
            out_of_band = True
            continue
        take = min(remaining, level.qty, budget_qty)
        if take <= 0:
            qty_short = True
            break

        price = level.price
        amount = money(price * take)
        fee = fee_delta(side, prior_amount + filled_amount, amount)
        if side is Side.BUY:
            spent = sum((f.amount + f.fee.total for f in fills), Decimal("0.00"))
            affordable = _max_affordable(
                side, price, take, budget_cash - spent, prior_amount + filled_amount
            )
            if affordable <= 0:
                cash_short = True
                break
            if affordable < take:
                take = affordable
                amount = money(price * take)
                fee = fee_delta(side, prior_amount + filled_amount, amount)
                cash_short = True

        fills.append(
            FillPlan(price=price, qty=take, amount=amount, fee=fee, level=index)
        )
        filled_amount += amount
        remaining -= take
        budget_qty -= take
        if cash_short:
            break

    if out_of_band:
        gaps.append("book.out_of_band")

    if not fills:
        if cash_short:
            gaps.append("risk.cash")
        elif qty_short:
            gaps.append("risk.available")
        return MatchPlan(gaps=tuple(gaps))

    # 额度先用完、委托还有剩余 → 明确告诉调用方为什么没吃完
    if remaining > 0:
        if side is Side.BUY and budget_cash <= 0:
            cash_short = True
        if budget_qty <= 0:
            qty_short = True

    total_qty = sum(f.qty for f in fills)
    total_amount = sum((f.amount for f in fills), Decimal("0.00"))
    avg_price = money(total_amount / Decimal(total_qty))
    benchmark = book.mid
    slippage = None
    if benchmark and benchmark > 0:
        raw = (avg_price - benchmark) / benchmark
        slippage = raw if side is Side.BUY else -raw
        if slippage > Decimal("0.002"):
            gaps.append("slippage")
    if cash_short and remaining > 0:
        gaps.append("risk.cash")
    if qty_short and remaining > 0:
        gaps.append("risk.available")

    return MatchPlan(
        fills=tuple(fills),
        gaps=tuple(dict.fromkeys(gaps)),
        benchmark=benchmark,
        avg_price=avg_price,
        slippage=slippage,
    )


# --------------------------------------------------------------------------- 贴板排队


@dataclass(frozen=True, slots=True)
class QueueState:
    """贴板排队状态（持久化在 `oms_order` 上，跨撮合轮次延续）。

    `queue_ahead is None` 表示**不在队列**（未贴板 / 已开板 / 关闸）。
    `ref_volume` / `ref_seal` 是上一轮的累计成交量与封单量基准：本轮用两者与当前值
    的差分推算「区间成交多少股」「撤掉多少封单」，队列据此推进。
    """

    queue_ahead: int | None = None
    ref_volume: int | None = None
    ref_seal: int | None = None
    queued_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.queue_ahead is not None


@dataclass(frozen=True, slots=True)
class QueueMatchPlan:
    """一次撮合尝试的结果：成交计划 + 本轮结束后的队列状态 + 推进量（可观测）。"""

    plan: MatchPlan = MatchPlan()
    state: QueueState = QueueState()
    sealed: bool = False          # 本轮盘口是否贴板
    queued: bool = False          # 是否走了排队路径（含本轮刚入队）
    progressed: int = 0           # 本轮队列前进股数（撤单让位 + 成交消耗）
    volume_delta: int | None = None  # 本轮区间成交股数（拿不到为 None）
    seal_now: int | None = None   # 本轮封单量（拿不到为 None）
    fill_probability: float | None = None  # 本轮队首放行概率（未启用/缺特征为 None）
    fill_draw: float | None = None         # 本轮抽到的均匀数（未抽样为 None）
    fill_gated: bool = False      # 队首可成交但被概率挡下（进度已到、本轮没放行）


def is_sealed(
    book: BookView,
    *,
    side: Side,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
) -> bool:
    """盘口是否贴板（买侧全在涨停价、卖侧全在跌停价）。

    五档快照在贴板时有两种形态，都算贴板：
    - 一字板：ask 全空、bid1 == 涨停价（卖方无挂单，买方封死在涨停）；
    - 有零星卖单：asks 非空且全部 == 涨停价。
    只要存在一档 ask < 涨停价，就是开板——回到普通五档吃单，队列必须清零。
    """
    if side is Side.BUY:
        if limit_up is None:
            return False
        if any(level.price < limit_up for level in book.asks):
            return False
        return bool(book.asks) or book.bid1 == limit_up
    if limit_down is None:
        return False
    if any(level.price > limit_down for level in book.bids):
        return False
    return bool(book.bids) or book.ask1 == limit_down


def seal_volume(
    book: BookView,
    *,
    side: Side,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
) -> int | None:
    """贴板一侧的封单量（股）；拿不到返回 `None`（**不当 0**）。

    买侧封单 = 涨停价那一档的 bid 量（一字板时 ask 全空，只能从 bid1 读）；
    卖侧封单 = 跌停价那一档的 ask 量。档位价格对不上就说明没有封单可读，
    这时候不入队——宁可不成交，也不拿假封单量算假排队。
    """
    if side is Side.BUY:
        if limit_up is None or not book.bids or book.bids[0].price != limit_up:
            return None
        return book.bids[0].qty
    if limit_down is None or not book.asks or book.asks[0].price != limit_down:
        return None
    return book.asks[0].qty


def reaches_limit(
    side: Side,
    limit_price: Decimal,
    *,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
) -> bool:
    """委托限价是否达到贴板价——只有挂在板价上的单才进得了这条队列。

    买单价 ≥ 涨停价（合法委托下即等于），卖单价 ≤ 跌停价（即等于）。
    限价没到板价的单即使在队列位置上也吃不到板价成交，走普通五档逻辑。
    """
    if side is Side.BUY:
        return limit_up is not None and limit_price >= limit_up
    return limit_down is not None and limit_price <= limit_down


def plan_seal_queue(
    *,
    side: Side,
    limit_price: Decimal,
    remaining_qty: int,
    book: BookView,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
    state: QueueState,
    let_ratio: float = 0.0,
    volume_now: int | None = None,
    prior_amount: Decimal = Decimal(0),
    cash_for_order: Decimal | None = None,
    qty_for_order: int | None = None,
    fill_probability: float | None = None,
    order_key: str | None = None,
    now: datetime | None = None,
) -> QueueMatchPlan:
    """贴板排队推进（**队列口径的唯一事实源**，改动必须同步 `docs/trading-engine.md`）。

    规则（按顺序）：

    1. **入队**：第一次贴板时 `queue_ahead = 当前封单量`——我们排在所有封单后面。
       入队这一轮不推进（以此刻累计成交量为基准），只落状态。
       封单量读不到 → 返回 `book.limit_up` / `book.limit_down`，不入队、不成交。
    2. **区间成交**：`V = 累计成交量_now − 累计成交量_prev`。累计量拿不到（`None`）
       或数据源重置（变小）→ 本轮整段保守跳过，只重设基准，**不猜 0**。
    3. **撤单让位**：`yield_qty = max(0, 封单量_prev − 封单量_now) × let_ratio`。
       封单减少一部分是撤单（让出队列位置），一部分是成交（下面用 V 消耗）；
       五档看不到逐笔，只能按比例拆。`let_ratio=0`（默认）只认成交消耗，最保守；
       调大等于假设更多封单减少来自撤单。注意：封单减少本身也含成交造成的消耗，
       因此 `let_ratio>0` 可能把同一批成交算两次，属已知近似（宁可排得略快）。
    4. **先让位再消耗**：`queue_ahead = max(0, queue_ahead − yield_qty)`；
       `eaten = min(queue_ahead, V)`，`queue_ahead −= eaten`，`V −= eaten`。
    5. **成交**：`queue_ahead == 0` 且还剩 `V > 0` → 成交
       `min(remaining_qty, V, 资金/可卖额度)`，价格 = 涨停价（买）/ 跌停价（卖），
       费用走 `fee_delta`（按委托累计成交额，最低佣金只收一次）。
       排到队首但本轮 `V == 0` → 继续等，不成交。
    6. **成交概率**（`fill_probability`，见 `fill_probability.py`）：队首可成交时再
       抽一次骰子（种子 = `order_key | 快照时间`，稳定可复现），抽不中本轮不成交、
       队列位置保持 0、本轮 `V` 作废（那些量被别人吃掉了，不顺延）。传 `None`
       表示不启用概率，按确定性队列成交。
    7. **开板**由调用方处理：`is_sealed` 为假时清空队列状态、回到 `plan_fills`。

    本函数不读写数据库、不读时钟（`now` 由调用方传入），可精确单测。
    """
    is_buy = side is Side.BUY
    board_price = limit_up if is_buy else limit_down
    queued_gap = "book.limit_up_queued" if is_buy else "book.limit_down_queued"
    sealed_gap = "book.limit_up" if is_buy else "book.limit_down"
    seal_now = seal_volume(book, side=side, limit_up=limit_up, limit_down=limit_down)

    # 封单量读不到：不入队，保持旧口径（不成交）。
    if seal_now is None or board_price is None:
        return QueueMatchPlan(
            plan=MatchPlan(gaps=(sealed_gap,)),
            state=QueueState(),
            sealed=True,
            queued=False,
            seal_now=seal_now,
        )

    ratio = min(1.0, max(0.0, float(let_ratio)))

    # 首次贴板：排在当前封单量后面，本轮只入队不推进。
    if not state.active:
        return QueueMatchPlan(
            plan=MatchPlan(gaps=(queued_gap,)),
            state=QueueState(
                queue_ahead=seal_now,
                ref_volume=volume_now,
                ref_seal=seal_now,
                queued_at=now,
            ),
            sealed=True,
            queued=True,
            seal_now=seal_now,
        )

    gaps: list[str] = []
    queue_ahead = max(0, int(state.queue_ahead or 0))
    seal_prev = state.ref_seal if state.ref_seal is not None else seal_now
    delta: int | None = None
    progressed = 0

    if volume_now is None:
        # 累计成交量拿不到：整段保守跳过（基准保持不动，下一轮补齐差额）。
        pass
    elif state.ref_volume is None or volume_now < state.ref_volume:
        # 首次拿到基准 / 数据源重置：只重设基准，不推进。
        pass
    else:
        delta = volume_now - state.ref_volume
        yield_qty = int(max(0, seal_prev - seal_now) * ratio)
        yielded = min(queue_ahead, yield_qty)
        queue_ahead -= yielded
        eaten = min(queue_ahead, delta)
        queue_ahead -= eaten
        delta -= eaten
        progressed = yielded + eaten

    fills: list[FillPlan] = []
    fill_draw: float | None = None
    fill_gated = False
    probability = (
        None
        if fill_probability is None
        else min(1.0, max(0.0, float(fill_probability)))
    )
    if queue_ahead == 0 and delta is not None and delta > 0 and remaining_qty > 0:
        # 队首放行抽样：同一订单 + 同一快照 → 同一结果，重放不翻案。
        if probability is not None and probability < 1.0 and order_key:
            fill_draw = bernoulli_uniform(order_key, book.ts or now)
            fill_gated = fill_draw >= probability
        if not fill_gated:
            take = min(remaining_qty, delta)
            if qty_for_order is not None:
                if qty_for_order < take:
                    gaps.append("risk.available")
                take = min(take, max(0, qty_for_order))
            if is_buy:
                budget = (
                    cash_for_order if cash_for_order is not None else Decimal(999999999999)
                )
                affordable = _max_affordable(side, board_price, take, budget, prior_amount)
                if affordable < take:
                    gaps.append("risk.cash")
                take = affordable
            if take > 0:
                amount = money(board_price * take)
                fills.append(
                    FillPlan(
                        price=board_price,
                        qty=take,
                        amount=amount,
                        fee=fee_delta(side, prior_amount, amount),
                        level=0,
                    )
                )

    gaps.append(queued_gap)
    deduped = tuple(dict.fromkeys(gaps))

    if not fills:
        return QueueMatchPlan(
            plan=MatchPlan(gaps=deduped),
            state=QueueState(
                queue_ahead=queue_ahead,
                ref_volume=volume_now if volume_now is not None else state.ref_volume,
                ref_seal=seal_now,
                queued_at=state.queued_at,
            ),
            sealed=True,
            queued=True,
            progressed=progressed,
            volume_delta=delta,
            seal_now=seal_now,
            fill_probability=probability,
            fill_draw=fill_draw,
            fill_gated=fill_gated,
        )

    total_qty = sum(fill.qty for fill in fills)
    total_amount = sum((fill.amount for fill in fills), Decimal("0.00"))
    avg_price = money(total_amount / Decimal(total_qty))
    benchmark = book.mid
    slippage = None
    if benchmark and benchmark > 0:
        raw = (avg_price - benchmark) / benchmark
        slippage = raw if is_buy else -raw
        if slippage > Decimal("0.002"):
            deduped = tuple(dict.fromkeys((*deduped, "slippage")))
    return QueueMatchPlan(
        plan=MatchPlan(
            fills=tuple(fills),
            gaps=deduped,
            benchmark=benchmark,
            avg_price=avg_price,
            slippage=slippage,
        ),
        state=QueueState(
            queue_ahead=queue_ahead,
            ref_volume=volume_now if volume_now is not None else state.ref_volume,
            ref_seal=seal_now,
            queued_at=state.queued_at,
        ),
        sealed=True,
        queued=True,
        progressed=progressed,
        volume_delta=delta,
        seal_now=seal_now,
        fill_probability=probability,
        fill_draw=fill_draw,
        fill_gated=fill_gated,
    )


def _guard_out_of_band(
    outcome: QueueMatchPlan,
    *,
    side: Side,
    limit_up: Decimal | None,
    limit_down: Decimal | None,
) -> QueueMatchPlan:
    """撮合出口兜底：拟成交价出板就丢弃，并记 `book.out_of_band`。

    五档吃单在 `plan_fills` 里已经逐档校验；贴板排队固定按板价成交。这里再兜一层
    是防未来新增成交来源绕过前面的闸：**宁可漏撮，也不能按板外价成交**。
    兜底只保证价格不错，不为被丢弃的成交补账（正常链路不会走到这里）。
    """
    bad = [
        fill
        for fill in outcome.plan.fills
        if not in_limit_band(fill.price, limit_up=limit_up, limit_down=limit_down)
    ]
    if not bad:
        return outcome

    kept = tuple(
        fill
        for fill in outcome.plan.fills
        if in_limit_band(fill.price, limit_up=limit_up, limit_down=limit_down)
    )
    plan = outcome.plan
    gaps = tuple(dict.fromkeys((*plan.gaps, "book.out_of_band")))
    if not kept:
        return replace(outcome, plan=MatchPlan(gaps=gaps))
    total_qty = sum(fill.qty for fill in kept)
    total_amount = sum((fill.amount for fill in kept), Decimal("0.00"))
    avg_price = money(total_amount / Decimal(total_qty))
    slippage = plan.slippage
    if plan.benchmark and plan.benchmark > 0:
        raw = (avg_price - plan.benchmark) / plan.benchmark
        slippage = raw if side is Side.BUY else -raw
    return replace(
        outcome,
        plan=MatchPlan(
            fills=kept,
            gaps=gaps,
            benchmark=plan.benchmark,
            avg_price=avg_price,
            slippage=slippage,
        ),
    )


def plan_order_fills(
    *,
    side: Side,
    limit_price: Decimal,
    remaining_qty: int,
    book: BookView,
    limit_up: Decimal | None = None,
    limit_down: Decimal | None = None,
    state: QueueState = QueueState(),
    let_ratio: float = 0.0,
    volume_now: int | None = None,
    prior_amount: Decimal = Decimal(0),
    cash_for_order: Decimal | None = None,
    qty_for_order: int | None = None,
    queue_enabled: bool = True,
    fill_probability: float | None = None,
    order_key: str | None = None,
    now: datetime | None = None,
) -> QueueMatchPlan:
    """撮合入口：贴板且限价到板 → 排队推进；其余情况回到普通五档吃单。

    三条回退路径都会**清空队列状态**（开板 / 关闸 / 限价没到板价），避免把上一次
    贴板的队列位置带到下一次贴板里。
    """
    sealed = is_sealed(book, side=side, limit_up=limit_up, limit_down=limit_down)
    use_queue = (
        queue_enabled
        and sealed
        and reaches_limit(
            side, limit_price, limit_up=limit_up, limit_down=limit_down
        )
    )
    if use_queue:
        return _guard_out_of_band(
            plan_seal_queue(
                side=side,
                limit_price=limit_price,
                remaining_qty=remaining_qty,
                book=book,
                limit_up=limit_up,
                limit_down=limit_down,
                state=state,
                let_ratio=let_ratio,
                volume_now=volume_now,
                prior_amount=prior_amount,
                cash_for_order=cash_for_order,
                qty_for_order=qty_for_order,
                fill_probability=fill_probability,
                order_key=order_key,
                now=now,
            ),
            side=side,
            limit_up=limit_up,
            limit_down=limit_down,
        )

    gaps: list[str] = []
    if sealed:
        # 排队关闸 / 限价没到板价：按既定口径「贴板不硬撮」，只记 gap 不成交。
        # 开闸前这里就是旧行为（`book.limit_up` / `book.limit_down`）。
        gaps.append("book.limit_up" if side is Side.BUY else "book.limit_down")
        return QueueMatchPlan(
            plan=MatchPlan(gaps=tuple(gaps)),
            state=QueueState(),
            sealed=True,
            queued=False,
        )

    return _guard_out_of_band(
        QueueMatchPlan(
            plan=plan_fills(
                side=side,
                limit_price=limit_price,
                remaining_qty=remaining_qty,
                book=book,
                prior_amount=prior_amount,
                cash_for_order=cash_for_order,
                qty_for_order=qty_for_order,
                limit_up=limit_up,
                limit_down=limit_down,
            ),
            state=QueueState(),
            sealed=False,
            queued=False,
        ),
        side=side,
        limit_up=limit_up,
        limit_down=limit_down,
    )
