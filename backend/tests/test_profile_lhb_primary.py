"""个股详情取龙虎榜记录要优先主榜（P15 T1 / item 49 审计 F1）。

一个 code-day 可以有多条上榜记录（主榜 + 其他上榜原因）。`GetStockProfile._find`
原先按 code 取第一条（`DbSnapshotAdapter.get_lhb_detail` 无 ORDER BY），真库
2026-11-30~12-04 有 18 个 code-day 的详情页展示的是非主榜记录；例 2026-12-02
`002436` 非主榜净买额 −147,558,090.85 与主榜 +470,813,428.62 符号相反。

本文件锁：
- 同 code 多行且存在 `is_primary=True` → 取主榜（旧实现红）；
- 同 code 多行但没有 primary（数据异常）→ 回退首条并在 `notes` 标注（旧实现无标注，红）；
- 单行照返回唯一行，标注与 G-6 口径一致：非 primary 单行点名「非主榜口径」、
  primary 单行不加该标注（C 片第 2 轮 G-6 后的显式断言）；
- payload 没有 `is_primary` 字段的用例（涨停池 / 涨停原因）保持「首条」语义不受影响。
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.marketdata.application.get_profile import GetStockProfile
from app.marketdata.application.get_snapshot import GetLhbDetail
from app.marketdata.domain.models import LhbDetail, LhbSeat, Quote
from app.shared.kernel.result import ok

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 2, 17, 0, tzinfo=CST)
CODE = "002436"
NO_PRIMARY_MARK = "无 primary 记录"


def _quote(code: str) -> Quote:
    return Quote(
        code=code,
        name="兴森科技",
        price=Decimal("10.00"),
        change_pct=Decimal("0.05"),
        prev_close=Decimal("9.52"),
        limit_up=Decimal("10.47"),
        limit_down=Decimal("8.57"),
        volume=1_000_000,
        amount=Decimal(1_000_000_000),
        as_of=NOW,
        ingested_at=NOW,
    )


class _Quotes:
    async def get_quote(self, code: str) -> Quote:
        return _quote(code)


class _LhbRows:
    """假 usecase：仿 `GetLhbDetail.execute` 的 fact（`trade_date` + `stocks`）。"""

    def __init__(self, rows: list[dict], trade_date: str = "2026-12-02") -> None:
        self._rows = rows
        self._trade_date = trade_date

    async def execute(self, *, now=None):
        return ok({"trade_date": self._trade_date, "stocks": self._rows}, evidence="测试")


def _primary_row(**kw) -> dict:
    row = {
        "code": CODE,
        "name": "兴森科技",
        "is_primary": True,
        "trade_id": "PRIMARY",
        "net_buy": "470813428.62",
        "reason": "日涨幅偏离值达到7%的前5只证券",
    }
    row.update(kw)
    return row


def _other_row(**kw) -> dict:
    row = {
        "code": CODE,
        "name": "兴森科技",
        "is_primary": False,
        "trade_id": "OTHER",
        "net_buy": "-147558090.85",
        "reason": "连续三个交易日内，涨幅偏离值累计达到20%",
    }
    row.update(kw)
    return row


def _run(rows: list[dict], code: str = CODE):
    profile = GetStockProfile(_Quotes(), None, None, _LhbRows(rows), None, None)
    return asyncio.run(profile.execute(code, now=NOW))


def test_multi_row_prefers_primary():
    """真库形态：非主榜记录排在前面，详情页仍应取主榜。"""
    result = _run(
        [
            _other_row(),
            _primary_row(),
            _other_row(code="300750", trade_id="X", net_buy="1"),
        ]
    )
    lhb = result.fact["lhb"]
    assert lhb["trade_id"] == "PRIMARY"
    assert lhb["net_buy"] == "470813428.62"
    assert lhb["is_primary"] is True
    assert lhb["trade_date"] == "2026-12-02"
    assert not any(NO_PRIMARY_MARK in note for note in result.fact["notes"])


def test_no_primary_falls_back_to_first_and_notes():
    """多行但没有 primary（异常数据）：回退首条，且必须在 notes 里点名。"""
    result = _run([_other_row(trade_id="A"), _other_row(trade_id="B")])
    lhb = result.fact["lhb"]
    assert lhb["trade_id"] == "A"
    assert any(NO_PRIMARY_MARK in note for note in result.fact["notes"])


@pytest.mark.parametrize("is_primary", [True, False])
def test_single_row_shown_and_note_matches_published_semantics(is_primary: bool):
    """单行照展示唯一行；标注与 G-6 口径一致（第 3 轮评审 P3 显式化）。

    单条 `is_primary=False` 也要点名（「记录非主榜口径……评分/筛选不将其计入
    已发布」），单条 primary 不加该标注——展示与 null 并存必须有解释，不再靠
    旧 docstring 的「单行行为不变/不标注」描述。
    """
    result = _run([_other_row(is_primary=is_primary)])
    assert result.fact["lhb"]["trade_id"] == "OTHER"
    marked = any("非主榜口径" in note for note in result.fact["notes"])
    assert marked is (not is_primary), (
        f"is_primary={is_primary} 的标注口径漂移（撤掉 G-6 note 分支时非 primary 半红）"
    )


def test_rows_without_is_primary_key_keep_first_match():
    """没有 `is_primary` 字段的 payload（涨停池 / 涨停原因）保持「首条」语义。"""
    result = _run(
        [
            {"code": CODE, "name": "甲", "trade_id": "FIRST"},
            {"code": CODE, "name": "乙", "trade_id": "SECOND"},
        ]
    )
    assert result.fact["lhb"]["trade_id"] == "FIRST"
    assert not any(NO_PRIMARY_MARK in note for note in result.fact["notes"])


# ---------------------------------------------------------------------------
# P15 修复轮 F1：命中 usecase 的 fact.notes 要并入 profile notes（带区段前缀）
# ---------------------------------------------------------------------------


class _NotesUsecase:
    """假 usecase：只回一份 fact，用来验证 notes 并入行为（涨停池 / 涨停原因形态）。"""

    def __init__(self, fact: dict) -> None:
        self._fact = fact

    async def execute(self, *, now=None):
        return ok(self._fact, evidence="测试")


class _Port:
    def __init__(self, details: list[LhbDetail]) -> None:
        self._details = details

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        return self._details


class _FailingDecorator:
    async def __call__(self, rows: list[dict]) -> list[dict]:
        raise RuntimeError("画像库不可用")


def _lhb_detail() -> LhbDetail:
    return LhbDetail(
        code=CODE,
        name="兴森科技",
        trade_date=date(2026, 12, 2),
        close_price=Decimal(10),
        change_pct=Decimal("0.05"),
        turnover_rate=Decimal("0.02"),
        accum_amount=Decimal(1000000),
        net_buy=Decimal("470813428.62"),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="日涨幅偏离值达到7%的前5只证券",
        as_of=datetime(2026, 12, 2, 9, 0, tzinfo=CST),
        ingested_at=NOW,
        trade_id="T1",
        seats_buy=(
            LhbSeat(
                name="某游资",
                side="buy",
                buy=Decimal(500),
                sell=Decimal(0),
                net=Decimal(500),
                seat_type="normal",
                seat_code="A1",
            ),
        ),
    )


def test_profile_notes_include_lhb_decoration_failure():
    """注入真实链路（GetLhbDetail 装饰抛错）：画像失败标注必须到个股详情 notes。"""
    lhb = GetLhbDetail(_Port([_lhb_detail()]), decorator=_FailingDecorator())
    profile = GetStockProfile(_Quotes(), None, None, lhb, None, None)
    result = asyncio.run(profile.execute(CODE, now=NOW))
    assert any(
        note.startswith("龙虎榜：")
        and "席位画像装饰失败" in note
        and "画像库不可用" in note
        for note in result.fact["notes"]
    )


def test_profile_notes_merge_matched_usecase_notes_with_prefix():
    """其它 usecase（涨停池）同法：命中时按区段前缀并入自己的 notes。"""
    zt = _NotesUsecase(
        {
            "trade_date": "2026-12-02",
            "stocks": [{"code": CODE, "sector": "半导体"}],
            "notes": ["交易日历不可用，按自然日处理"],
        }
    )
    profile = GetStockProfile(_Quotes(), None, zt, None, None, None)
    result = asyncio.run(profile.execute(CODE, now=NOW))
    assert "涨停池：交易日历不可用，按自然日处理" in result.fact["notes"]


def test_usecase_notes_not_merged_without_match():
    """未命中的 usecase 不得把 notes 混进 profile（只有命中才并）。"""
    lhb = _NotesUsecase(
        {
            "trade_date": "2026-12-02",
            "stocks": [{"code": "300750", "is_primary": True}],
            "notes": ["席位画像装饰失败：别的票"],
        }
    )
    profile = GetStockProfile(_Quotes(), None, None, lhb, None, None)
    result = asyncio.run(profile.execute(CODE, now=NOW))
    assert result.fact["lhb"] is None
    assert not any("席位画像装饰失败" in note for note in result.fact["notes"])


# ---------------------------------------------------------------------------
# P15 修复轮 F4：同 code 多条 primary（异常数据）要确定性取行并标注
# ---------------------------------------------------------------------------


def test_multiple_primaries_pick_deterministic_row_and_note():
    rows = [
        _primary_row(trade_id="T-B", net_buy="2"),
        _primary_row(trade_id="T-A", net_buy="1"),
        _other_row(),
    ]
    result = _run(rows)
    # 补单#4：选主改走共享 select_primary_trade_id——|净额| 降序优先，T-B(2) > T-A(1)。
    assert result.fact["lhb"]["trade_id"] == "T-B"
    assert any("同 code 多条 primary（数据异常）" in note for note in result.fact["notes"])

    # 行序反转结果一致（不再依赖 DB 返回顺序）。
    reversed_result = _run(list(reversed(rows)))
    assert reversed_result.fact["lhb"]["trade_id"] == "T-B"
    assert any("同 code 多条 primary（数据异常）" in note for note in reversed_result.fact["notes"])

    # 等 |净额| tie：并列取 trade_id 升序（T-A），两序一致——与派生/评分/快照同判据。
    tied = [
        _primary_row(trade_id="T-B", net_buy="5"),
        _primary_row(trade_id="T-A", net_buy="-5"),
    ]
    for order in (tied, list(reversed(tied))):
        tied_result = _run(order)
        assert tied_result.fact["lhb"]["trade_id"] == "T-A"
