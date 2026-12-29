"""mandate 的应用层胶水：`Settings` → `MandateLimits`、当日基准权益的读写。

domain 不认识 identity / Settings，所以两个方向都在这一层转换：
- 下单时 api 层把 `identity.agent.mandate` 映射成 `MandateLimits` 传进来；没传就用 Settings 默认值，
  这样脚本/测试直接调 `place_order` 也躲不掉风控（**没有旁路**）。
- 当日基准权益（`capital_account.day_start_equity` + `day_start_date`）由这里写：
  调度器每交易日 09:20 记一次（`record_day_start_equity`），首次买入再惰性补齐
  （`ensure_day_start_equity`），只在「今天还没记过」时写，绝不覆盖。
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal

from app.core.config import Settings
from app.shared.kernel.time import now_cn, trade_date_of
from app.trading.domain.mandate import MandateLimits, equity_snapshot
from app.trading.domain.models import Account, money
from app.trading.domain.ports import TradingRepository

logger = logging.getLogger(__name__)


def limits_from_settings(settings: Settings) -> MandateLimits:
    """`Settings` 里是 float，转 Decimal 必须走 str（`Decimal(0.2)` 会带二进制尾巴）。"""
    return MandateLimits(
        max_position_pct=Decimal(str(settings.default_max_position_pct)),
        max_gross_pct=Decimal(str(settings.default_max_gross_pct)),
        max_daily_loss_pct=Decimal(str(settings.default_max_daily_loss_pct)),
        max_trades_per_day=int(settings.default_max_trades_per_day),
    )


def _has_baseline(account: Account, today: date) -> bool:
    return account.day_start_date == today and account.day_start_equity is not None


async def ensure_day_start_equity(
    repo: TradingRepository,
    account: Account,
    *,
    equity: Decimal,
    today: date,
) -> bool:
    """今日没有基准就现在补一个（幂等）。返回是否真的写了。

    必须在可能抛 mandate 拒单**之前**调用并落库：`place_order` 的
    `except DomainError` 分支会 commit，这样即使本单被拒，基准也已经落库。

    只写基准两列（`save_day_start_equity`），不整行回写账户：调用方对象里的
    现金/冻结可能已经过时，整行回写会覆盖并发成交/出入金（item 85 P0-2）。
    """
    if _has_baseline(account, today):
        return False
    assert account.id is not None
    account.day_start_equity = money(equity)
    account.day_start_date = today
    await repo.save_day_start_equity(
        account.id, equity=account.day_start_equity, trade_date=today
    )
    return True


async def record_day_start_equity(
    repo: TradingRepository,
    *,
    now: datetime | None = None,
) -> dict:
    """给所有账户记当日基准权益（调度器 09:20 跑）。

    已有基准的账户跳过；持仓缺估值（`last_price <= 0`）的账户记 `gap` 不写，
    等数据修好后由首次买入惰性补齐或人工重跑——缺数据不填 0，是铁律。

    item 385 两条修订：
    - **已归档账户跳过**：归档时余额可能已被清零，再记基准没有意义，也会让旧基准
      看起来「今天有效」；
    - **权益非正时清掉旧基准**：此前只记 gap、保留上一次的 `day_start_equity`，巡检
      随后拿它算出「亏 100%」。现在写 `NULL`，下游一律按「无法计算」处理。
    """
    as_of = now or now_cn()
    today = trade_date_of(as_of)
    accounts = await repo.list_accounts()
    rows: list[dict] = []
    for account in accounts:
        if account.archived:
            rows.append({"account_id": account.id, "status": "skipped", "reason": "archived"})
            continue
        if _has_baseline(account, today):
            rows.append({"account_id": account.id, "status": "skipped"})
            continue
        positions = await repo.list_positions(account.id)
        snapshot = equity_snapshot(account.cash, positions)
        if snapshot.unpriced:
            rows.append(
                {
                    "account_id": account.id,
                    "status": "gap",
                    "gap": "unpriced:" + ",".join(snapshot.unpriced),
                }
            )
            continue
        if snapshot.equity <= 0:
            # 保留旧基准 = 明天巡检拿 0 权益对昨天的基准，必然「亏 100%」
            account.day_start_equity = None
            account.day_start_date = None
            await repo.save_day_start_equity(
                account.id, equity=None, trade_date=None
            )
            rows.append(
                {
                    "account_id": account.id,
                    "status": "gap",
                    "gap": "equity_not_positive",
                    "baseline_cleared": True,
                }
            )
            continue
        account.day_start_equity = snapshot.equity
        account.day_start_date = today
        await repo.save_day_start_equity(
            account.id, equity=account.day_start_equity, trade_date=today
        )
        rows.append(
            {"account_id": account.id, "status": "recorded", "equity": str(snapshot.equity)}
        )
    await repo.commit()
    logger.info(
        "mandate 基准权益：%s 共 %d 个账户，写入 %d 个",
        today,
        len(accounts),
        sum(1 for row in rows if row["status"] == "recorded"),
    )
    return {"date": today.isoformat(), "count": len(accounts), "accounts": rows}
