"""换手率口径（item 172）：纯函数 + 东财派生字段解析 + 落库用例。

三个契约点：
1. `turnover_rate` 只在两侧都有值且为正时给数——缺数据返回 None，绝不落 0；
2. 流通股本从 clist 的 `f21`（流通市值）÷ `f2`（最新价）派生，缺价就整条丢掉（不进库、不写 0）；
3. 落库用例只刷已有 `securities` 行，库里没有的代码进 gap（不插半成品主数据）。
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from app.marketdata.application.sync_securities import SyncShareCapital
from app.marketdata.domain.models import ShareCapital
from app.marketdata.domain.turnover import turnover_rate
from app.marketdata.infrastructure.eastmoney import parse_share_capital
from app.shared.kernel.errors import DataUnavailable

AS_OF = datetime(2026, 11, 24, 7, 35, tzinfo=UTC)


# ------------------------------------------------------------------ 纯函数口径
def test_turnover_rate_is_volume_over_float_shares() -> None:
    # 1234.56 万股 / 8.23 亿股 = 1.50%
    assert turnover_rate(12_345_600, 823_040_000) == Decimal("0.0150")


def test_turnover_rate_keeps_four_decimals() -> None:
    # 0.012345 → 0.0123（与 RATIO Numeric(7,4)、上游两位小数百分数同粒度）
    assert turnover_rate(123_450, 10_000_000) == Decimal("0.0123")


def test_turnover_rate_missing_side_is_none_not_zero() -> None:
    assert turnover_rate(None, 823_040_000) is None
    assert turnover_rate(12_345_600, None) is None
    assert turnover_rate(None, None) is None


def test_turnover_rate_rejects_non_positive_denominator() -> None:
    # 股本 0 是坏数据（不是「换手率 0」），停牌成交量 0 也不该显示成 0%
    assert turnover_rate(12_345_600, 0) is None
    assert turnover_rate(12_345_600, -1) is None
    assert turnover_rate(0, 823_040_000) is None


# --------------------------------------------------- 板块成分读库：换手率接线
class _Rows:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def all(self) -> list[tuple]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows
        self.statements: list[object] = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Rows(self._rows)


async def test_sector_member_rows_uses_turnover_rate_on_own_bar() -> None:
    """板块成分行的换手率 = 该股自己最后一根日线的量 ÷ 流通股本；缺股本 → None。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    day = date(2026, 11, 24)
    rows = [
        # code, board_name, name, trade_date, close, change_pct, amount, volume, float_shares
        ("000001", "银行", "平安银行", day, Decimal("12.30"), Decimal("-0.0032"),
         Decimal("2053290902.85"), 12_345_600, 823_040_000),
        ("000002", "银行", "万科A", day, Decimal("8.00"), Decimal("0.0100"),
         Decimal(1000000), 1_000_000, None),
    ]
    repo = SqlSyncRepository(_Session(rows))  # type: ignore[arg-type]

    out = await repo.sector_member_rows("bk0475")

    assert out[0]["turnover_pct"] == Decimal("0.0150")
    assert out[1]["turnover_pct"] is None
    # 行情列仍是该股自己的那根日线
    assert out[0]["trade_date"] == day
    assert out[0]["sector_code"] == "BK0475"


# ------------------------------------------------------- 东财 clist → 流通股本
def test_parse_share_capital_divides_float_cap_by_price() -> None:
    row = {"f12": "000001", "f2": 12.3, "f21": 238_689_925_389.3}
    parsed = parse_share_capital(row, as_of=AS_OF)
    assert parsed is not None
    # 平安银行：与 stock/get 的 f85（19,405,684,991）逐位一致
    assert parsed.float_shares == 19_405_684_991
    assert parsed.code == "000001"
    assert parsed.float_cap == Decimal("238689925389.3")


def test_parse_share_capital_skips_suspended_stock() -> None:
    # 停牌/无价时东财给 "-"：整条丢掉，库里那行保持 NULL
    assert parse_share_capital({"f12": "000001", "f2": "-", "f21": 1}, as_of=AS_OF) is None
    assert parse_share_capital({"f12": "000001", "f2": 0, "f21": 1}, as_of=AS_OF) is None
    assert parse_share_capital({"f12": "000001", "f2": 12.3}, as_of=AS_OF) is None
    assert parse_share_capital({"f2": 12.3, "f21": 1}, as_of=AS_OF) is None


# ------------------------------------------------------------------ 落库用例
class _Port:
    def __init__(self, rows: list[ShareCapital] | Exception) -> None:
        self._rows = rows

    async def get_share_capital(self) -> list[ShareCapital]:
        if isinstance(self._rows, Exception):
            raise self._rows
        return self._rows


class _Repo:
    def __init__(self, *, updated: int, unknown: list[str]) -> None:
        self.updated = updated
        self.unknown = unknown
        self.calls: list[tuple[list[ShareCapital], date, datetime]] = []
        self.commits = 0

    async def update_float_shares(self, rows, *, as_of_date, ingested_at):
        self.calls.append((list(rows), as_of_date, ingested_at))
        return self.updated, self.unknown

    async def commit(self) -> None:
        self.commits += 1


def _shares(code: str, n: int) -> ShareCapital:
    return ShareCapital(code=code, float_shares=n, as_of=AS_OF)


async def test_sync_share_capital_writes_and_commits() -> None:
    rows = [_shares("000001", 19_405_684_991), _shares("600000", 29_352_180_419)]
    repo = _Repo(updated=2, unknown=[])
    result = await SyncShareCapital(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    assert result.ok
    assert result.fact["upstream"] == 2
    assert result.fact["updated"] == 2
    assert result.fact["coverage"] == 1.0
    # 快照日 = 目标交易日，不是「现在」：补跑 11-24 不能把股本标成今天采的
    assert repo.calls[0][1] == date(2026, 11, 24)
    assert repo.commits == 1


async def test_sync_share_capital_reports_unknown_codes_as_gap() -> None:
    rows = [_shares("000001", 1), _shares("999999", 2), _shares("999998", 3)]
    repo = _Repo(updated=1, unknown=["999999", "999998"])
    result = await SyncShareCapital(_Port(rows), repo).execute(trade_date=date(2026, 11, 24))

    assert result.fact["updated"] == 1
    assert result.gap is not None
    assert "999999" in result.gap
    assert "主数据" in result.gap


async def test_sync_share_capital_missing_when_upstream_fails() -> None:
    repo = _Repo(updated=0, unknown=[])
    result = await SyncShareCapital(
        _Port(DataUnavailable("clist 超时")), repo
    ).execute(trade_date=date(2026, 11, 24))

    assert not result.ok
    assert "clist 超时" in (result.gap or "")
    assert repo.calls == [] and repo.commits == 0


async def test_sync_share_capital_missing_on_empty_response() -> None:
    repo = _Repo(updated=0, unknown=[])
    result = await SyncShareCapital(_Port([]), repo).execute(trade_date=date(2026, 11, 24))

    assert not result.ok
    assert repo.calls == []
