"""候选池用例（analysis 域）。

链路：读 marketdata 当日事实 → domain 打分 → 覆盖写 ``candidates``。
**计算时点**：``zt_pool`` 15:05 后才完整（``ZT_POOL_READY``），盘后调用 ``RefreshCandidates``；
盘中调用只会得到半日榜单，且 ``emotion_daily`` 可能还没算出来，此时返回 gap 不写脏数据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from app.analysis.domain.scoring import ENGINE_VERSION, ROLES, score_rows
from app.shared.kernel.errors import InvalidArgument, NotFound
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import ZT_POOL_READY, snapshot_as_of

EVIDENCE = (
    "候选池=涨停池 8 维打分（概念/行业/封单/时间/高度/封板/换手/市值）+ 资金流附加分；"
    "概念取该票当日最强概念、按占当日最强概念的比例计分；"
    "主板(60/00)且非 ST 才纳入；引擎版本 "
    + ENGINE_VERSION
)


@dataclass(frozen=True, slots=True)
class CandidateSource:
    """某交易日打分所需的全部事实，由 infrastructure 一次装配。"""

    max_board: int
    sector_counts: dict[str, int]
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: 概念 board_code → 当日该概念内涨停家数（只含参与打分的概念）。
    concept_counts: dict[str, int] = field(default_factory=dict)


class CandidateSourcePort(Protocol):
    """读 marketdata 事实的 port；实现见 infrastructure/repository.py。"""

    async def load(self, trade_date: date) -> CandidateSource | None:
        """返回 None 表示当日还没有情绪数据（未收盘/未采集），调用方不得写库。"""
        ...


class CandidateRepositoryPort(Protocol):
    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int: ...

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]: ...

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None: ...

    async def latest_trade_date(self) -> date | None: ...

    async def commit(self) -> None: ...


class RefreshCandidates:
    """重算某交易日候选池（覆盖式，可反复执行）。"""

    def __init__(self, source: CandidateSourcePort, repository: CandidateRepositoryPort) -> None:
        self._source = source
        self._repository = repository

    async def execute(self, trade_date: date) -> dict[str, Any]:
        source = await self._source.load(trade_date)
        if source is None:
            return {
                "trade_date": trade_date.isoformat(),
                "scored": 0,
                "saved": 0,
                "engine_version": ENGINE_VERSION,
                "gap": "当日 emotion_daily 未就绪（涨停池/情绪需 15:05 后计算），候选池未生成",
            }

        items = score_rows(
            source.rows, source.max_board, source.sector_counts, source.concept_counts
        )
        saved = await self._repository.replace(trade_date, items)
        await self._repository.commit()
        return {
            "trade_date": trade_date.isoformat(),
            "scored": len(items),
            "saved": saved,
            "engine_version": ENGINE_VERSION,
            "gap": None,
        }


class GetCandidates:
    """候选池列表（只读）；trade_date 缺省取最近一个已打分的交易日。"""

    def __init__(self, repository: CandidateRepositoryPort) -> None:
        self._repository = repository

    async def execute(self, trade_date: date | None = None, role: str | None = None) -> ToolResult:
        if role is not None and role not in ROLES:
            raise InvalidArgument(f"未知龙头身份: {role}，可选：{'/'.join(ROLES)}")

        day = trade_date or await self._repository.latest_trade_date()
        if day is None:
            return missing("候选池尚未生成（需盘后 15:05 执行打分）", evidence=EVIDENCE)

        items = await self._repository.list(day, role)
        scope = f"角色={role}" if role else "全部角色"
        if not items:
            return missing(
                f"{day.isoformat()} 无候选池数据（{scope}）",
                evidence=EVIDENCE,
                as_of=snapshot_as_of(day, ZT_POOL_READY),
            )
        return ok(
            {"trade_date": day.isoformat(), "role": role, "count": len(items), "items": items},
            evidence=EVIDENCE,
            as_of=snapshot_as_of(day, ZT_POOL_READY),
        )


class GetCandidateDetail:
    """单只候选详情；dims/reasons 已由仓储展开。"""

    def __init__(self, repository: CandidateRepositoryPort) -> None:
        self._repository = repository

    async def execute(self, code: str, trade_date: date | None = None) -> ToolResult:
        clean = (code or "").strip()
        if not clean:
            raise InvalidArgument("code 不能为空")

        day = trade_date or await self._repository.latest_trade_date()
        if day is None:
            raise NotFound("候选池尚未生成（需盘后 15:05 执行打分）")

        item = await self._repository.get(day, clean)
        if item is None:
            raise NotFound(f"{day.isoformat()} 候选池中没有 {clean}")
        return ok(item, evidence=EVIDENCE, as_of=snapshot_as_of(day, ZT_POOL_READY))
