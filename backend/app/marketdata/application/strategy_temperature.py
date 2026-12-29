"""策略影子观察的温度/微观分适配器（item 640，S2）。

把 item 633 的三个只读快照用例折成策略领域 `compute_features` 需要的
`temperature` 结构，供 `strategy-rule-runner` 在影子评估时注入（设计
`docs/design/intraday-strategy-execution.md` §4.3 / §6.2）：

- ``market_temperature_score``：`GetMarketTemperature` 的 0–100 市场温度分（可为 None）；
- ``stock_microstructure_score``：`GetStockTemperature` 的微观结构结果经 633 纯领域
  `stock_microstructure_score_from_micro` 折成的 0–100 分（按代码映射）；
- ``sector_temperature_score``：`GetSectorTemperature` 的 ``strength.rank_pct``（同 kind
  板块横截面名次，1.0 最强 / 0.0 最弱）× 100（按代码映射，经本地行业成分表映射板块；
  只取 ``sector_meta.kind == 'industry'``，概念板块不进行业口径）。

约定（与 633 一致）：
- 只读、不写库、不产生事件、不发审计；
- 缺数据时对应键为 None 并写入 ``gaps``（``temperature.*_unavailable``），**不补 0、不编造**；
- 市场与板块查询重 DB，做 ``cache_seconds``（默认 15s）TTL 缓存；个股微观读进程内 ring
  （无状态、每拍实时），不缓存，保证与影子评估看到的帧同源。
- 任一子查询异常降级为对应 gap，不让整个快照失败。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.marketdata.domain.market_temperature import (
    MICRO_DEFAULT_WINDOW_SECONDS,
    stock_microstructure_score_from_micro,
)

logger = logging.getLogger(__name__)

STRATEGY_TEMPERATURE_SOURCE = "633"
STRATEGY_TEMPERATURE_CACHE_SECONDS = 15.0
STRATEGY_TEMPERATURE_MEMBERS_CACHE_SECONDS = 300.0

GAP_MARKET_UNAVAILABLE = "temperature.market_unavailable"
GAP_SECTOR_UNAVAILABLE = "temperature.sector_unavailable"
GAP_SECTOR_MEMBER_MISSING = "temperature.sector_member_missing"
GAP_SECTOR_SCORE_UNAVAILABLE = "temperature.sector_score_unavailable"
GAP_STOCK_UNAVAILABLE = "temperature.stock_unavailable"

RepoScope = Callable[[], AbstractAsyncContextManager[Any]]
Clock = Callable[[], float]


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class StrategyTemperatureProvider:
    """按需聚合 633 市场/板块/个股温度，输出策略 `temperature` 映射。"""

    def __init__(
        self,
        *,
        market: Any,
        stock: Any,
        sector: Any,
        repo_scope: RepoScope,
        clock: Clock = time.monotonic,
        cache_seconds: float = STRATEGY_TEMPERATURE_CACHE_SECONDS,
        members_cache_seconds: float = STRATEGY_TEMPERATURE_MEMBERS_CACHE_SECONDS,
    ) -> None:
        self._market = market
        self._stock = stock
        self._sector = sector
        self._repo_scope = repo_scope
        self._clock = clock
        self._cache_seconds = max(0.0, float(cache_seconds))
        self._members_cache_seconds = max(0.0, float(members_cache_seconds))
        self._market_cache: tuple[float, float | None, list[str]] | None = None
        self._sector_cache: dict[str, tuple[float, float | None, list[str]]] = {}
        self._members_cache: tuple[float, dict[str, str], list[str]] | None = None

    def clear_cache(self) -> None:
        self._market_cache = None
        self._sector_cache.clear()
        self._members_cache = None

    async def snapshot(
        self, now: datetime, codes: Sequence[str] = ()
    ) -> dict[str, Any]:
        """返回 `temperature` 映射；`now` 传给 633 用例用于 as_of/未来样本剔除。"""
        normalized = tuple(
            dict.fromkeys(str(code).strip() for code in codes if str(code).strip())
        )
        gaps: set[str] = set()
        market_score, market_gaps = await self._market_score(now)
        gaps.update(market_gaps)
        stock_scores = await self._stock_scores(now, normalized, gaps)
        sector_scores = await self._sector_scores(now, normalized, gaps)
        return {
            "source": STRATEGY_TEMPERATURE_SOURCE,
            "market_temperature_score": market_score,
            "sector_temperature_score": sector_scores,
            "stock_microstructure_score": stock_scores,
            "gaps": sorted(gaps),
        }

    # ------------------------------------------------------------------ market
    async def _market_score(self, now: datetime) -> tuple[float | None, list[str]]:
        mono = self._clock()
        cached = self._market_cache
        if cached is not None and mono - cached[0] < self._cache_seconds:
            return cached[1], list(cached[2])
        score: float | None = None
        gaps: list[str] = []
        try:
            result = await self._market.execute(now=now)
            fact = result.fact if result.ok and isinstance(result.fact, dict) else None
            temperature = (fact or {}).get("temperature")
            if isinstance(temperature, dict) and temperature.get("available"):
                score = _to_float(temperature.get("score"))
            if score is None:
                gaps.append(GAP_MARKET_UNAVAILABLE)
        except Exception:
            logger.warning("strategy_temperature: market 查询失败", exc_info=True)
            gaps.append(GAP_MARKET_UNAVAILABLE)
        self._market_cache = (mono, score, list(gaps))
        return score, gaps

    # ------------------------------------------------------------------- stock
    async def _stock_scores(
        self, now: datetime, codes: tuple[str, ...], gaps: set[str]
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        if not codes:
            return scores
        for code in codes:
            try:
                result = await self._stock.execute(
                    code,
                    window_seconds=MICRO_DEFAULT_WINDOW_SECONDS,
                    include_points=False,
                    include_relative_strength=False,
                    now=now,
                )
                fact = result.fact if result.ok and isinstance(result.fact, dict) else None
                micro = (fact or {}).get("microstructure")
                score = (
                    stock_microstructure_score_from_micro(micro)
                    if isinstance(micro, dict)
                    else None
                )
            except Exception:
                logger.warning(
                    "strategy_temperature: stock 查询失败 code=%s", code, exc_info=True
                )
                score = None
            if score is None:
                gaps.add(GAP_STOCK_UNAVAILABLE)
                continue
            scores[code] = float(score)
        return scores

    # ------------------------------------------------------------------ sector
    async def _industry_members(self) -> tuple[dict[str, str], list[str]]:
        mono = self._clock()
        cached = self._members_cache
        if cached is not None and mono - cached[0] < self._members_cache_seconds:
            return cached[1], list(cached[2])
        mapping: dict[str, str] = {}
        gaps: list[str] = []
        try:
            async with self._repo_scope() as repo:
                by_board = await repo.sector_members_by_board(kind="industry")
            # 同一代码若属多个行业板块，按 board_code 升序取第一个，保证映射确定。
            for board_code in sorted(by_board or {}):
                members = by_board[board_code]
                for member in sorted(members or ()):
                    mapping.setdefault(str(member).strip(), str(board_code).strip())
        except Exception:
            logger.warning("strategy_temperature: 行业成分查询失败", exc_info=True)
            gaps.append(GAP_SECTOR_MEMBER_MISSING)
        self._members_cache = (mono, mapping, gaps)
        return mapping, gaps

    async def _sector_score(
        self, board_code: str, now: datetime
    ) -> tuple[float | None, list[str]]:
        mono = self._clock()
        cached = self._sector_cache.get(board_code)
        if cached is not None and mono - cached[0] < self._cache_seconds:
            return cached[1], list(cached[2])
        score: float | None = None
        gaps: list[str] = []
        try:
            result = await self._sector.execute(board_code, now=now)
            fact = result.fact if result.ok and isinstance(result.fact, dict) else None
            section = (fact or {}).get("sector_temperature")
            if isinstance(section, dict) and section.get("available"):
                strength = section.get("strength")
                rank_pct = _to_float(
                    strength.get("rank_pct") if isinstance(strength, dict) else None
                )
                if rank_pct is not None and 0.0 <= rank_pct <= 1.0:
                    score = round(rank_pct * 100.0, 2)
            if score is None:
                gaps.append(GAP_SECTOR_SCORE_UNAVAILABLE)
        except Exception:
            logger.warning(
                "strategy_temperature: sector 查询失败 board=%s", board_code, exc_info=True
            )
            gaps.append(GAP_SECTOR_UNAVAILABLE)
        self._sector_cache[board_code] = (mono, score, list(gaps))
        return score, gaps

    async def _sector_scores(
        self, now: datetime, codes: tuple[str, ...], gaps: set[str]
    ) -> dict[str, float]:
        scores: dict[str, float] = {}
        if not codes:
            return scores
        members, member_gaps = await self._industry_members()
        gaps.update(member_gaps)
        boards: dict[str, list[str]] = {}
        for code in codes:
            board = members.get(code)
            if board is None:
                if not member_gaps:
                    gaps.add(GAP_SECTOR_MEMBER_MISSING)
                continue
            boards.setdefault(board, []).append(code)
        for board, board_codes in boards.items():
            score, board_gaps = await self._sector_score(board, now)
            gaps.update(board_gaps)
            if score is None:
                continue
            for code in board_codes:
                scores[code] = score
        return scores
