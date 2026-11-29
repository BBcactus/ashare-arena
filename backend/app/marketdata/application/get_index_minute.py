"""指数分时：国内指数当天 1 分钟 / 近 21 个交易日 5 分钟。

为什么单独一个用例而不是复用 `GetMinuteBars`：后者的 `code` 是个股代码，走
`secid_for_code`；`sh` 会被当成平安银行 `000001`。指数必须走
`EastmoneyAdapter.get_index_minute_bars`（内部 `secid_for_index`）。

上游能力边界（实测，见 `docs/design/market-indexes.md`）：
- `klt=1` 只返回**最近一个交易日**（沪指 240 根、港股 330 根、A50 期指含夜盘 750 根）；
- `klt=5` 一次约 21 个交易日、最多 1000 根；
- 更早的 1 分钟上游没有，要历史分时得先落表（本片不做，分时不写库）。

外盘/港股/期货请求分时一律 200 + gap「只提供日线」，不返回空数组冒充成功。
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import date, datetime

from app.marketdata.domain import index_catalog
from app.marketdata.domain.ports import KlinePort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult
from app.shared.kernel.time import now_cn

logger = logging.getLogger(__name__)

RepoScope = Callable[[], AbstractAsyncContextManager[object]]

#: 1 分钟只取当天（上游也只有一天）；5 分钟要近 21 个交易日。
TODAY_BARS = 240
MULTI_DAY_BARS = 1000
_EVIDENCE = "东财 push2his kline/get（klt=1 当天 / klt=5 近 21 个交易日，不落库）"


class GetIndexMinuteBars:
    """国内指数分时；外盘返回明确 gap。"""

    def __init__(
        self,
        port: object,
        kline: KlinePort,
        repo_scope: RepoScope | None = None,
        calendar: object | None = None,
    ) -> None:
        self._port = port
        self._kline = kline
        self._repo_scope = repo_scope
        self._calendar = calendar

    async def execute(
        self,
        index: str,
        *,
        trade_date: date | None = None,
        granularity: int = 1,
        count: int | None = None,
        now: datetime | None = None,
    ) -> ToolResult:
        defn = index_catalog.get_index(index)
        moment = now or now_cn()
        if granularity not in (1, 5):
            raise InvalidArgument("granularity 仅支持 1 / 5")
        if defn.series != "index_kline":
            return ToolResult(
                fact={
                    "index": defn.key,
                    "name": defn.name,
                    "granularity": granularity,
                    "trade_date": trade_date.isoformat() if trade_date else None,
                    "bars": [],
                    "count": 0,
                    "prev_close": None,
                },
                gap=f"{defn.name} 是外盘/港股/期货，只提供日线（分时仅国内指数）",
                evidence=_EVIDENCE,
                as_of=moment,
            )
        if trade_date is not None and self._calendar is not None:
            try:
                if not self._calendar.is_trading_day(trade_date, today=moment.date()):  # type: ignore[attr-defined]
                    return ToolResult(
                        fact={
                            "index": defn.key,
                            "name": defn.name,
                            "granularity": granularity,
                            "trade_date": trade_date.isoformat(),
                            "bars": [],
                            "count": 0,
                            "prev_close": None,
                        },
                        gap=f"{trade_date.isoformat()} 不是 A 股交易日",
                        evidence=_EVIDENCE,
                        as_of=moment,
                    )
            except Exception:  # noqa: BLE001 - 日历故障不拦分时，交给上游
                logger.warning("交易日历不可用，跳过 %s 的交易日校验", trade_date)

        klt = 1 if granularity == 1 else 5
        default_count = TODAY_BARS if klt == 1 else MULTI_DAY_BARS
        if count is None:
            count = default_count
        if not 1 <= count <= MULTI_DAY_BARS:
            raise InvalidArgument("count 必须在 1..1000")
        loader = getattr(self._port, "get_index_minute_bars", None)
        if not callable(loader):
            return self._empty(
                defn, granularity, trade_date, moment, "当前行情主源不提供指数分时"
            )
        try:
            bars = await loader(defn.key, klt=klt, count=count)
        except DataUnavailable as exc:
            return self._empty(defn, granularity, trade_date, moment, str(exc))
        except Exception as exc:  # noqa: BLE001 - 上游故障转 gap，不 500
            logger.warning("指数分时失败 key=%s klt=%s: %s", defn.key, klt, exc)
            return self._empty(defn, granularity, trade_date, moment, f"上游读取失败：{exc}")
        if not bars:
            return self._empty(defn, granularity, trade_date, moment, f"{defn.name} 无 {klt} 分钟 K 线")

        target = trade_date
        if target is not None:
            bars = [bar for bar in bars if bar.bar_time.date() == target]
            if not bars:
                return self._empty(
                    defn,
                    granularity,
                    trade_date,
                    moment,
                    f"上游没有 {trade_date.isoformat()} 的 {klt} 分钟数据"
                    + ("（1 分钟只保留最近一个交易日，更早需历史分时落表）" if klt == 1 else ""),
                )
        elif klt == 1:
            # 1 分钟本来就是「最近一个交易日」，用第一根兜底，不让 trade_date 为空。
            target = bars[-1].bar_time.date()

        bars = sorted(bars, key=lambda bar: bar.bar_time)
        prev_close = await self._prev_close(defn.key, target) if target else None
        gaps = [
            "分时只读上游、不落库：1 分钟仅最近一个交易日，5 分钟约 21 个交易日",
        ]
        if target is not None and prev_close is None:
            gaps.append(f"缺 {target.isoformat()} 的前收，涨幅无法计算")
        return ToolResult(
            fact={
                "index": defn.key,
                "name": defn.name,
                "granularity": granularity,
                "klt": klt,
                "trade_date": target.isoformat() if target else None,
                "first_date": bars[0].bar_time.date().isoformat(),
                "last_date": bars[-1].bar_time.date().isoformat(),
                "count": len(bars),
                "prev_close": prev_close,
                "bars": [bar.to_payload() for bar in bars],
            },
            gap="；".join(gaps),
            evidence=_EVIDENCE,
            as_of=bars[-1].bar_time,
        )

    async def _prev_close(self, key: str, target: date) -> float | None:
        """目标交易日之前最近一根日线的收盘（1 分钟分时需要昨收画涨跌幅基线）。"""
        try:
            bars = await self._kline.get_index_kline(key, count=40, adjust="none")
        except Exception:  # noqa: BLE001 - 前收缺失只写 gap
            return None
        previous = [bar for bar in bars if bar.trade_date < target]
        return float(previous[-1].close) if previous else None

    @staticmethod
    def _empty(
        defn: index_catalog.IndexDef,
        granularity: int,
        trade_date: date | None,
        moment: datetime,
        gap: str,
    ) -> ToolResult:
        return ToolResult(
            fact={
                "index": defn.key,
                "name": defn.name,
                "granularity": granularity,
                "trade_date": trade_date.isoformat() if trade_date else None,
                "bars": [],
                "count": 0,
                "prev_close": None,
            },
            gap=gap,
            evidence=_EVIDENCE,
            as_of=moment,
        )
