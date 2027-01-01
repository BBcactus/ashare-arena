"""个股详情聚合用例：行情 + 估值/资金 + 概念板块 + 涨停身份 + 龙虎榜身份。

对应同花顺/东财个股页首屏：价格区、关键指标、概念标签、涨停原因、龙虎榜。
行情走 quote 端口（盘后自动读库），附加字段走东财 ulist；涨停/龙虎榜复用已有用例；
概念归属读本地 `sector_member`（名字取 `sector_meta`，热度取 `sector_daily`）。
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.marketdata.application.get_snapshot import GetLhbDetail, GetZtPool, GetZtReasons
from app.marketdata.application.lhb_stats import select_primary_trade_id
from app.marketdata.application.sector_flow_local import is_dynamic_board
from app.marketdata.domain.ports import QuotePort, StockProfilePort, StockSectorPort
from app.shared.kernel.errors import DataUnavailable, InvalidArgument
from app.shared.kernel.result import ToolResult, missing, ok
from app.shared.kernel.time import now_cn
from app.shared.kernel.trading_rules import board_of, is_st, normalize_code


def _row_code(value: object) -> str:
    """payload 行 code 的读侧归一（C 路线评审 F2）；非法值按原样回退，不因脏行抛。"""
    raw = str(value or "")
    try:
        return normalize_code(raw)
    except InvalidArgument:
        return raw


class GetStockProfile:
    def __init__(
        self,
        quotes: QuotePort,
        extras: StockProfilePort | None = None,
        zt_pool: GetZtPool | None = None,
        lhb_detail: GetLhbDetail | None = None,
        reasons: GetZtReasons | None = None,
        sectors: StockSectorPort | None = None,
    ) -> None:
        self._quotes = quotes
        self._extras = extras
        self._zt_pool = zt_pool
        self._lhb_detail = lhb_detail
        self._reasons = reasons
        self._sectors = sectors

    async def execute(self, code: str, *, now: datetime | None = None) -> ToolResult:
        normalized = normalize_code(code)
        try:
            quote = await self._quotes.get_quote(normalized)
        except DataUnavailable as exc:
            return missing(str(exc), evidence="东财/腾讯实时行情 → 盘后本地日线")

        notes: list[str] = []
        extras = None
        if self._extras is not None:
            try:
                extras = await self._extras.get_stock_extras(normalized)
            except Exception as exc:  # noqa: BLE001 - 附加字段缺失不影响主行情
                notes.append(f"估值/资金字段缺失：{exc}")

        zt_info = await self._find(
            self._zt_pool, normalized, label="涨停池", now=now, notes=notes
        )
        lhb_info = await self._find(
            self._lhb_detail, normalized, label="龙虎榜", now=now, notes=notes
        )
        reason_info = await self._find(
            self._reasons, normalized, label="涨停原因", now=now, notes=notes
        )
        concepts = await self._concepts(normalized, notes)

        # 行业口径不变：东财 ulist 为主，缺了才用涨停池的板块名兜底（概念不混进行业）
        industry = extras.industry if extras is not None else None
        if not industry and zt_info:
            industry = zt_info.get("sector")

        fact = {
            "quote": quote.to_payload(),
            "extras": extras.to_payload() if extras is not None else None,
            "traits": {
                "board": str(board_of(normalized)),
                "is_st": is_st(quote.name),
                "industry": industry,
            },
            "concepts": concepts,
            "concept_count": len(concepts),
            "limit_up": zt_info,
            "lhb": lhb_info,
            "zt_reason": reason_info,
            "notes": notes,
        }
        return ok(
            fact,
            evidence="东财行情 + ulist + 涨停池 + 龙虎榜 + 本地概念板块(sector_member/sector_meta/sector_daily)",
            as_of=quote.as_of,
        )

    async def _concepts(self, code: str, notes: list[str]) -> list[dict]:
        """概念归属：非动态板块在前 → 最新成交额降序（热度）→ 名称；缺数据显示空列表。"""
        if self._sectors is None:
            return []
        try:
            boards = await self._sectors.stock_boards(code, kind="concept")
        except Exception as exc:  # noqa: BLE001 - 概念缺失不影响主行情
            notes.append(f"概念板块缺失：{exc}")
            return []

        def _order(row: dict) -> tuple:
            amount = row.get("amount")
            return (
                is_dynamic_board(row["board_name"]),
                amount is None,
                -(amount if amount is not None else Decimal(0)),
                row["board_name"],
            )

        return [
            {
                "board_code": row["board_code"],
                "board_name": row["board_name"],
                "kind": "concept",
                "dynamic": is_dynamic_board(row["board_name"]),
            }
            for row in sorted(boards, key=_order)
        ]


    @staticmethod
    async def _find(
        usecase, code: str, *, label: str, now: datetime | None, notes: list[str]
    ):
        if usecase is None:
            return None
        try:
            result = await usecase.execute(now=now or now_cn())
        except DataUnavailable as exc:
            notes.append(str(exc))
            return None
        fact = result.fact or {}
        rows = fact.get("stocks") or []
        # 两侧都归一再比（C 路线评审 F2）：`code` 是入口归一后的 6 位码，而 payload
        # 行（读库链路回放的 `lhb_record.code` 是 raw 列）可能混写 `sh600000` 形态，
        # 精确比对会让个股详情在混写日静默 miss。
        matches = [row for row in rows if _row_code(row.get("code")) == code]
        if not matches:
            return None
        # 命中才并入该 usecase 自己的 notes（如龙虎榜「席位画像装饰失败」、涨停池的
        # 交易日历提示）：带区段前缀，免得读者不知道是哪块数据的说明；未命中的
        # usecase 不污染 profile 的 notes。resolve_trade_date 的提示自带 label
        # （如「涨停池盘中数据…」），已有前缀就不再叠一层「涨停池：涨停池…」。
        for note in fact.get("notes") or []:
            prefix = "" if str(note).startswith(label) else f"{label}："
            notes.append(f"{prefix}{note}")
        chosen = matches[0]
        # 龙虎榜一个 code-day 可以有多条记录（主榜 + 其他上榜原因），要展示主榜；
        # 涨停池 / 涨停原因的 payload 没有 is_primary 字段，保持「首条」语义不受影响。
        if any("is_primary" in row for row in matches):
            primaries = [row for row in matches if row.get("is_primary")]
            if len(primaries) == 1:
                chosen = primaries[0]
            elif len(primaries) > 1:
                # ≥2 条 primary 是异常数据（上游前提是每票恰好一条）：走与派生/评分
                # 同一个共享选择器（|净额| 降序 + trade_id 升序，C 路线评审 F4），
                # 保证同一份数据三处选到同一条，并点名。
                chosen_id = select_primary_trade_id(
                    (str(row.get("trade_id") or ""), row.get("net_buy"))
                    for row in primaries
                )
                chosen = next(
                    row for row in primaries if str(row.get("trade_id") or "") == chosen_id
                )
                notes.append(
                    f"{code} 同 code 多条 primary（数据异常），按 |净额| 降序、"
                    f"并列 trade_id 升序取 {chosen_id or '（无 trade_id）'}"
                )
            elif len(matches) > 1:
                # 多行但没有 primary 也是异常：回退首条并在 notes 点名，不静默。
                notes.append(f"{code} {label}无 primary 记录，展示首条（数据异常）")
            else:
                # 单条且非 primary：旧版采集残留 / 导入数据会出现。评分与筛选对
                # 非 primary-only 的日子按「未发布/未采集」给 null，这里照展示但
                # 必须点名，否则详情页与派生口径分歧且无提示（C 片第 2 轮 G-6）。
                notes.append(
                    f"{code} {label}记录非主榜口径（is_primary=false），展示首条；"
                    "评分/筛选不将其计入已发布"
                )
        return {**chosen, "trade_date": fact.get("trade_date")}
