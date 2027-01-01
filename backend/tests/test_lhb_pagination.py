"""东财龙虎榜三报表翻页取尽与完整性元数据（C 路线评审 F1）。

背景（评审定级 P1）：旧 `_lhb_rows` 写死 `pageNumber="1"`、`pageSize="500"`，单日
明细/席位报表行数越界时只落第一页，配合「当天有任一行即 landed」的窗口轮询，
后续页永久缺失；评分侧再把缺失股票当「已发布未上榜」真 0。

修法口径：`_lhb_rows` 按上游 `result.count` 翻页取尽（有界 `LHB_MAX_PAGES`，
触顶仍未取尽 = 未取尽）；`_fetch_lhb_batch` 汇总三报表的未取尽名单到
`LhbBatch.partial_reports`；席位报表整报失败不再连坐明细。这里用桩替掉
`_get_json` 断言四件事：
1. count > 单页容量时按 pageNumber 逐页取到 total 为止（注入退回单页必红）；
2. 首页成功、第 2 页失败 → 已取行保留、该报表记入 partial_reports；
3. 触到翻页上限 → partial_reports 点名、不静默当完整；
4. `get_lhb_detail` 的列表语义与「未公布抛 DataUnavailable」回归不变。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.marketdata.domain.lhb_primary import abs_net
from app.marketdata.domain.models import DragonTiger
from app.marketdata.infrastructure.eastmoney import (
    LHB_PAGE_SIZE,
    EastmoneyAdapter,
    _lhb_fingerprint,
)
from app.shared.kernel.errors import DataUnavailable

TRADE_DATE = date(2026, 11, 25)
DETAIL_REPORT = "RPT_DAILYBILLBOARD_DETAILSNEW"
BUY_REPORT = "RPT_BILLBOARD_DAILYDETAILSBUY"
SELL_REPORT = "RPT_BILLBOARD_DAILYDETAILSSELL"


def _detail_row(seq: int) -> dict[str, Any]:
    return {
        "TRADE_ID": f"T{seq}",
        "TRADE_MARKET": "上交所主板A股",
        "SECURITY_CODE": f"6{seq:05d}",
        "SECURITY_NAME_ABBR": f"股票{seq}",
        "CLOSE_PRICE": 10.0,
        "CHANGE_RATE": 5.0,
        "TURNOVERRATE": 1.2,
        "ACCUM_AMOUNT": 1_000_000,
        "BILLBOARD_NET_AMT": 100_000,
        "BILLBOARD_BUY_AMT": 500_000,
        "BILLBOARD_SELL_AMT": 400_000,
        "EXPLANATION": "日涨幅偏离值达7%",
        "SECURITY_TYPE_CODE": "058001001",
    }


def _seat_row(trade_id: str, name: str) -> dict[str, Any]:
    return {
        "TRADE_ID": trade_id,
        "SECURITY_CODE": "600000",
        "OPERATEDEPT_CODE": f"D{name}",
        "OPERATEDEPT_NAME": name,
        "BUY": 1000,
        "SELL": 0,
        "NET": 1000,
    }


class _FakeGapRecorder:
    """捕获 `record()` 入参的假缺口记录器（第 6 轮评审 P3）。

    读侧「未取尽」的跨进程可见性靠 `(lhb, partial)` 缺口行；真库落行由
    `test_lhb_partial_gap_db.py` 端到端验证，这里只断言信号确实发给了端口。
    """

    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> bool:
        self.records.append(kwargs)
        return True


class _Stub:
    """按 (报表, 页码) 编排返回的 `_get_json` 桩；`None` 页 = 抛 DataUnavailable。"""

    def __init__(self) -> None:
        self.pages: dict[tuple[str, int], list[dict] | None] = {}
        self.counts: dict[str, int] = {}
        self.calls: list[tuple[str, int]] = []
        # 第 3 轮评审 P2：断言请求参数本身（columns 是否带 TRADE_ID）要看 params。
        self.params: dict[tuple[str, int], dict[str, str]] = {}
        # 第 6 轮评审 P3：默认挂假记录器，未取尽的缺口行断言直接读 stub.recorder。
        self.recorder = _FakeGapRecorder()

    def serve(self, report: str, page: int, rows: list[dict] | None) -> None:
        self.pages[(report, page)] = rows

    def total(self, report: str, count: int) -> None:
        self.counts[report] = count

    def adapter(self) -> EastmoneyAdapter:
        adapter = EastmoneyAdapter(
            httpx.AsyncClient(), install_edge=False, lhb_gap_recorder=self.recorder
        )

        async def fake_get_json(
            url: str, params: dict[str, str], *, endpoint: str
        ) -> dict[str, Any]:
            report = params["reportName"]
            page = int(params["pageNumber"])
            self.calls.append((report, page))
            self.params[(report, page)] = dict(params)
            rows = self.pages.get((report, page), [])
            if rows is None:
                raise DataUnavailable(f"stub fail {report} page {page}")
            return {
                "result": {
                    "count": self.counts.get(report, len(rows)),
                    "data": rows,
                }
            }

        adapter._get_json = fake_get_json  # type: ignore[method-assign]
        return adapter


async def test_detail_pages_beyond_one_page_are_all_collected() -> None:
    """count=500+23：明细报表必须翻到第 2 页取满 total（退回单页 → 本用例红）。"""
    stub = _Stub()
    first = [_detail_row(i) for i in range(LHB_PAGE_SIZE)]
    second = [_detail_row(LHB_PAGE_SIZE + i) for i in range(23)]
    stub.serve(DETAIL_REPORT, 1, first)
    stub.serve(DETAIL_REPORT, 2, second)
    stub.total(DETAIL_REPORT, LHB_PAGE_SIZE + 23)
    stub.serve(BUY_REPORT, 1, [_seat_row("T0", "买一席位")])
    stub.total(BUY_REPORT, 1)
    stub.serve(SELL_REPORT, 1, [_seat_row("T0", "卖一席位")])
    stub.total(SELL_REPORT, 1)

    batch = await stub.adapter()._fetch_lhb_batch(TRADE_DATE)

    detail_calls = [page for report, page in stub.calls if report == DETAIL_REPORT]
    assert detail_calls == [1, 2]
    assert len(batch.details) == LHB_PAGE_SIZE + 23
    assert batch.complete, batch.partial_reports


async def test_seat_report_second_page_failure_marks_partial_not_raise() -> None:
    """首页成功、第 2 页失败：明细/其余报表照落，该报表记 partial（不连坐、不静默）。"""
    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_detail_row(1)])
    stub.total(DETAIL_REPORT, 1)
    stub.serve(BUY_REPORT, 1, [_seat_row("T1", f"买{i}席位") for i in range(LHB_PAGE_SIZE)])
    stub.total(BUY_REPORT, LHB_PAGE_SIZE + 10)
    stub.serve(BUY_REPORT, 2, None)  # 第 2 页炸
    stub.serve(SELL_REPORT, 1, [])
    stub.total(SELL_REPORT, 0)

    batch = await stub.adapter()._fetch_lhb_batch(TRADE_DATE)

    assert len(batch.details) == 1
    assert batch.partial_reports == (BUY_REPORT,)
    assert not batch.complete


async def test_page_cap_hit_marks_partial(monkeypatch: pytest.MonkeyPatch) -> None:
    """上游 total 超翻页上限：取满上限页后显式 partial，不死循环。

    上限 monkeypatch 成 3 页只为把测试耗时压住（真实 `_lhb_rows` 页间有 0.2s 限速），
    判据本身与常量取值无关。
    """
    monkeypatch.setattr("app.marketdata.infrastructure.eastmoney.LHB_MAX_PAGES", 3)
    stub = _Stub()
    full = [_detail_row(i) for i in range(LHB_PAGE_SIZE)]
    for page in range(1, 6):
        stub.serve(DETAIL_REPORT, page, full)
    stub.total(DETAIL_REPORT, LHB_PAGE_SIZE * 5)
    stub.serve(BUY_REPORT, 1, [])
    stub.serve(SELL_REPORT, 1, [])

    batch = await stub.adapter()._fetch_lhb_batch(TRADE_DATE)

    assert (DETAIL_REPORT, 3) in stub.calls
    assert (DETAIL_REPORT, 4) not in stub.calls
    assert batch.partial_reports == (DETAIL_REPORT,)


async def test_seat_report_total_failure_is_partial_not_fatal() -> None:
    """席位报表整报失败（首页即炸）：明细照落、席位报缺，两份席位报表记 partial。"""
    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_detail_row(7)])
    stub.total(DETAIL_REPORT, 1)
    stub.serve(BUY_REPORT, 1, None)
    stub.serve(SELL_REPORT, 1, None)

    batch = await stub.adapter()._fetch_lhb_batch(TRADE_DATE)

    assert len(batch.details) == 1
    assert set(batch.partial_reports) == {BUY_REPORT, SELL_REPORT}


async def test_detail_report_second_page_exception_marks_partial() -> None:
    """补单#3（P2）：明细报表第 2 页请求异常 = 未取尽，不再是穿到 SyncLhb 之外的异常。

    旧实现只把 result=null / 触顶转 partial；第 1 页成功、第 2 页网络异常时
    DataUnavailable 抛出：本批一行不落、partial 缺口不记，旧轮留下的「完整」状态
    无人收口。修法在 `_lhb_rows` 页级收口（首页异常仍保持「未公布」语义抛穿）。
    """
    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_detail_row(1)])
    stub.total(DETAIL_REPORT, 2)
    stub.serve(DETAIL_REPORT, 2, None)  # 第 2 页请求异常
    stub.serve(BUY_REPORT, 1, [_seat_row("T1", "买一席位")])
    stub.total(BUY_REPORT, 1)
    stub.serve(SELL_REPORT, 1, [_seat_row("T1", "卖一席位")])
    stub.total(SELL_REPORT, 1)

    batch = await stub.adapter()._fetch_lhb_batch(TRADE_DATE)

    assert len(batch.details) == 1  # 已取到的第 1 页保留
    assert batch.partial_reports == (DETAIL_REPORT,)
    assert not batch.complete


def _dt_row(trade_id: str | None, code: str, net: str, reason: str) -> dict[str, Any]:
    """`get_dragon_tiger` 行桩：`trade_id=None` 模拟上游缺 TRADE_ID 字段。"""
    row: dict[str, Any] = {
        "SECURITY_CODE": code,
        "SECURITY_NAME_ABBR": "探针股",
        "BILLBOARD_NET_AMT": net,
        "EXPLANATION": reason,
    }
    if trade_id is not None:
        row["TRADE_ID"] = trade_id
    return row


async def test_dragon_tiger_entry_paginates_until_count() -> None:
    """第 4 轮评审 P2：`get_dragon_tiger` 复用 count+短页翻页取尽，不再首屏当完整榜。

    旧形态写死 pageNumber=1/pageSize=500：count=500+23 时后 23 行静默消失。
    （退回旧实现注入时本用例红：calls 缺第 2 页、行数 23 缺失。）
    """
    stub = _Stub()
    page1 = [_dt_row(f"D{i:04d}", f"{600000 + i}", str(100 + i), "理由") for i in range(LHB_PAGE_SIZE)]
    page2 = [
        _dt_row(f"D{LHB_PAGE_SIZE + i:04d}", f"{600000 + LHB_PAGE_SIZE + i}", str(i + 1), "理由")
        for i in range(23)
    ]
    stub.serve(DETAIL_REPORT, 1, page1)
    stub.serve(DETAIL_REPORT, 2, page2)
    stub.total(DETAIL_REPORT, LHB_PAGE_SIZE + 23)

    rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)

    assert (DETAIL_REPORT, 1) in stub.calls and (DETAIL_REPORT, 2) in stub.calls
    assert len(rows) == LHB_PAGE_SIZE + 23


async def test_dragon_tiger_truncation_is_visible_not_silent(caplog) -> None:
    """第 4 轮 P2 + 第 6 轮 P3/N9：未取尽双通道点名——唯一钉住本入口 warning + 缺口行。

    列表出口带不了 partial 元数据：日志之外再写 `(lhb, partial)` 缺口行，让
    跨进程的「当天不完整」持久可查（`lhb_landed`/评分已发布判据与管理端都读它）。
    caplog 断言按 `funcName` 唯一锁定 `_fetch_dragon_tiger` 这条——`get_lhb_detail`
    列表入口（R2）与其余链路也会喊「未取尽」，不 pin 就可能被别的 warning 误救。
    摘掉 warning → 第二条断言红；摘掉缺口行写入 → 第三条断言红。
    """
    import logging

    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_dt_row("T-1", "600000", "500", "理由甲")])
    stub.total(DETAIL_REPORT, 600)
    stub.serve(DETAIL_REPORT, 2, None)  # 第 2 页请求异常

    with caplog.at_level(logging.WARNING, logger="app.marketdata.infrastructure.eastmoney"):
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)

    assert len(rows) == 1  # 首屏行保留（不是整报失败）
    pinned = [
        rec
        for rec in caplog.records
        if rec.funcName == "_fetch_dragon_tiger"
        and "未取尽" in rec.getMessage()
        and str(TRADE_DATE) in rec.getMessage()
    ]
    assert pinned, "dragon-tiger 入口未对本条未取尽点名（静默截断复发）"
    gaps = [
        rec
        for rec in stub.recorder.records
        if rec.get("data_point") == "lhb" and rec.get("code") == "partial"
    ]
    assert gaps and gaps[0]["trade_date"] == TRADE_DATE, (
        "未取尽没写 `(lhb, partial)` 缺口行（跨进程完整性判据失守）"
    )
    # 第 7 轮 P3a：读侧必须与采集侧同键落行——设计文档 §6.2 定 `source=''` 为
    # 日级/全源失败口径，读侧带 source 会把同一缺口拆成两行、attempts 分裂。
    assert gaps[0].get("source", "") == "", (
        "读侧 record 携带 source，与采集侧 `source=''` 行不同键（同缺口开两行）"
    )
    assert gaps[0]["detail"]["served_from"] == "dragon_tiger_read", (
        "写入方区分只应落在 detail.served_from"
    )
    # 第 7 轮 §3：读侧证据只说明上游可用性，不得重开收口后的缺口行。
    assert gaps[0].get("reopen") is False, "读侧未声明 reopen=False，可重开已收口缺口"


async def test_dragon_tiger_read_side_records_partial_gap_on_ceiling(
    monkeypatch,
) -> None:
    """第 6 轮 P3：未取尽的第二条路径——触翻页上限同样写 `(lhb, partial)` 缺口行。

    第 2 页异常路径由 `test_dragon_tiger_truncation_is_visible_not_silent` 覆盖；
    本用例把上限压到 2 页、count 远超取满行数：`_lhb_rows` 触顶返回未取尽。
    摘掉缺口行写入 → 本用例红。
    """
    monkeypatch.setattr("app.marketdata.infrastructure.eastmoney.LHB_MAX_PAGES", 2)
    stub = _Stub()
    for page in (1, 2):
        stub.serve(
            DETAIL_REPORT,
            page,
            [
                _dt_row(f"T-{page}-{i}", f"6{page:01d}{i:04d}", "100", "理由")
                for i in range(LHB_PAGE_SIZE)
            ],
        )
    stub.total(DETAIL_REPORT, LHB_PAGE_SIZE * 5)  # 声称还有第 3~5 页

    rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)

    assert len(rows) == LHB_PAGE_SIZE * 2  # 取满的两页保留
    gaps = [
        rec
        for rec in stub.recorder.records
        if rec.get("data_point") == "lhb" and rec.get("code") == "partial"
    ]
    assert gaps and gaps[0]["trade_date"] == TRADE_DATE, (
        "触顶路径没写 `(lhb, partial)` 缺口行"
    )


async def test_dragon_tiger_fallback_key_whitespace_aliases_do_not_collide() -> None:
    """第 7 轮评审 P2：值只差首尾空白不得同指纹——段编码里 `.strip()` 曾让两别名同键。

    长度前缀编码若对每段先 strip，name=`"A"` 与 `" A "`（其余列全同、都缺
    TRADE_ID、净额同缺→等值）编成**同一个键**，tie 时 `next(cid == chosen)`
    退回输入序；而 `parse_dragon_tiger` 取 name 用 `str(... or "")` **不 strip**，
    选中行的原始值仍可分辨——「指纹相同=选中不可分辨」的前提被 strip 打破。
    现编码段值原样入指纹、带类型标签（None 与其余 falsy 值折进空段，与解析侧 `or ""` 一致，
    第 9/11 轮），两键可分：
    `s1:A` < `s3: A ` → 恒选无空白行。注入回 strip 编码时本用例红（两序结果互反）。
    """
    row_a = {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": "A", "EXPLANATION": "B"}
    row_b = {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": " A ", "EXPLANATION": "B"}
    names: list[str] = []
    for order in ([row_a, row_b], [row_b, row_a]):
        stub = _Stub()
        stub.serve(DETAIL_REPORT, 1, [dict(r) for r in order])
        stub.total(DETAIL_REPORT, 2)
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows) == 1
        names.append(rows[0].name)
    # 实测两行键（第 11 轮归一后编码；本例各列皆为真值或 None，键与第 9 轮标签版逐字符同）：
    # "A"=`#dt:s6:600000s1:As1:Bs0:s0:s0:s0:s0:`、
    # " A "=`#dt:s6:600000s3: A s1:Bs0:s0:s0:s0:s0:`；
    # name 段 `s1:A` < `s3: A ` → 恒选 `"A"` 行（断言值即原始 name，证明非偶然同值）。
    assert names == ["A", "A"], f"空白别名同指纹碰撞，折叠退回输入序依赖: {names}"


async def test_dragon_tiger_cache_hit_does_not_relabel_or_rerecord() -> None:
    """第 7 轮评审 P3d（钉住有意口径）：TTL 内缓存命中不重发 warning、不重写缺口行。

    未取尽结果被 TTL 缓存接住后，重复读直接返回缓存（上游请求数不变），
    缺口信号只由**首次 fetch** 写一次；当天不完整由那条保持 open 的行持续承载，
    收口权仍只在 SyncLhb 完整批次。若实现改成每次命中都补写（或命中后让缺口
    提前收口），第三条断言红——钉口径漂移，不是钉某次实现细节。
    """
    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_dt_row("T-1", "600000", "500", "理由甲")])
    stub.total(DETAIL_REPORT, 600)
    stub.serve(DETAIL_REPORT, 2, None)  # 第 2 页异常 → 未取尽
    adapter = stub.adapter()

    first = await adapter.get_dragon_tiger(TRADE_DATE)
    calls_after_first = len(stub.calls)
    gaps_after_first = len(stub.recorder.records)
    second = await adapter.get_dragon_tiger(TRADE_DATE)

    assert len(first) == len(second) == 1
    assert second[0].name == first[0].name and second[0].net_buy == first[0].net_buy
    assert len(stub.calls) == calls_after_first, "TTL 内重复读又发了上游请求（缓存未生效）"
    assert len(stub.recorder.records) == gaps_after_first == 1, (
        "缓存命中重复写缺口行：可见性应由首次 fetch 恰好承载一次"
    )


async def test_dragon_tiger_fallback_key_survives_all_missing_columns() -> None:
    """第 4 轮评审 P2：TRADE_ID/reason/净额同缺时兜底键必须仍按行内容区分。

    第 3 轮键 `#code:reason:net` 在这种行对上完全相同（reason→空串、净额→0），
    tie 又退回输入序。现键取本入口 columns 全部业务列指纹（含 name/close/change），
    两条都在缺 tid 时选同一行——旧键注入 `#code` 时本用例红（两序结果互反）。
    """
    row_a = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": "NAME-A",
        "CLOSE_PRICE": "10.0",
        "CHANGE_RATE": "0.0100",
    }
    row_b = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": "NAME-B",
        "CLOSE_PRICE": "10.5",
        "CHANGE_RATE": "0.0200",
    }
    names: list[str] = []
    for order in ([row_a, row_b], [row_b, row_a]):
        stub = _Stub()
        stub.serve(DETAIL_REPORT, 1, list(order))
        stub.total(DETAIL_REPORT, 2)
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows) == 1
        names.append(rows[0].name)
    # 指纹同为空 reason/净额下的 name/close 段：新编码逐段 `标签+长度:值`（第 9 轮起带类型
    # 标签），实测两行键为
    # `#dt:s6:600000s6:NAME-As0:s0:s0:s0:s4:10.0s6:0.0100` 与
    # `#dt:s6:600000s6:NAME-Bs0:s0:s0:s0:s4:10.5s6:0.0200`
    # ——name 段 NAME-A < NAME-B → 恒选 NAME-A（旧裸冒号键例见第 6 轮 P2 用例注释）。
    assert names[0] == names[1] == "NAME-A", (
        f"全缺列兜底键碰撞退回输入序：{names}"
    )


async def test_dragon_tiger_fallback_key_survives_colon_shifted_values() -> None:
    """第 6 轮 P2：值自带冒号不得挪动段边界——旧裸冒号拼接在此碰撞、退回输入序。

    两行只差冒号位置（name=`"A:"`/reason=`"B"` vs name=`"A"`/reason=`":B"`，
    其余列一致、都缺 TRADE_ID、净额同缺→等值）：旧 `":".join` 把两组编码成
    **同一个键**（`A::B`），tie 时 `next(cid == chosen)` 恒取组内首条=输入序，
    颠倒行序选中行跟着翻。现长度前缀编码段边界自描述，两行键必不同、按候选键
    升序择一。注入回裸冒号拼接时本用例红（两序结果互反）。
    """
    row_x = {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": "A:", "EXPLANATION": "B"}
    row_y = {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": "A", "EXPLANATION": ":B"}
    names: list[str] = []
    for order in ([row_x, row_y], [row_y, row_x]):
        stub = _Stub()
        stub.serve(DETAIL_REPORT, 1, [dict(r) for r in order])
        stub.total(DETAIL_REPORT, 2)
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows) == 1
        names.append(rows[0].name)
    # 实测两行键：X=`#dt:s6:600000s2:A:s1:Bs0:s0:s0:s0:s0:`、Y=`#dt:s6:600000s1:As2::Bs0:s0:s0:s0:s0:`；
    # name 段 `s1:A`（Y）< `s2:A:`（X）→ 恒选 Y 行（name="A"）。旧裸冒号拼接两行同键
    # `#dt:600000:A::B:::::`——那正是本用例注入回裸冒号拼接时要变红的碰撞。
    assert names == ["A", "A"], f"兜底键被冒号挪位碰撞，折叠退回输入序依赖: {names}"


async def test_dragon_tiger_fallback_key_type_aliases_do_not_collide() -> None:
    """第 9 轮评审 P2：`True` 与 `"True"`、`False` 与 `"False"` 不得同指纹——str() 折叠跨类型。

    第 7 轮指纹只做 `str()` 归一，但同一 `str()` 值在不同 Python 类型下解析结果不同：
    `_num` 把 bool 当 int（`True`→1.0、`False`→0.0），而字符串 `"True"` 解析失败→净额
    归 0；name/reason 走 `str(v or "")`，`False`→`""` 而 `"False"`→`"False"`。于是
    「指纹相同=选中不可分辨」在混型输入下不成立，`next(cid == chosen)` 取组内首个，
    选择随输入序翻转。现每段带类型标签（`b`=bool、`s`=其余；None 与其余 falsy 值归 `s` 空段，
    见第 11 轮；None↔`""` 折叠口径不变，见 docs/roadmap.md 三·六 11⑤(b)）。规则是
    「解析可分辨 ⇒ 键必不同」而非「类型不同 ⇒ 键必不同」（`1` 与 `"1"` 解析同值，仍同键），
    且只在**数值出值 `net_buy` 为有限值**的行上成立——第 15 轮评审 C15-1 修此处叠字、
    C15-7 把上一轮「四项出值均为有限值」订正为按数值项表述（`code`/`name`/`reason` 是字符串，
    「有限」只对 `net_buy` 有意义）；非有限值那一类同形别名不收键、只被剔出成立域，
    见 `_lhb_fingerprint` docstring 第 13/14 轮条与本文件
    `test_dragon_tiger_fallback_key_nonfinite_nan_alias` 用例。
    注入回无类型标签的编码时本用例红（两输入序选择互反）。
    """
    # 段一：净额列 bool True vs 字符串 "True"（解析净额 1.0 vs 0，输出可分辨）。
    row_net_b = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": "A",
        "EXPLANATION": "B",
        "BILLBOARD_NET_AMT": True,
    }
    row_net_s = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": "A",
        "EXPLANATION": "B",
        "BILLBOARD_NET_AMT": "True",
    }
    nets: list[Decimal] = []
    for order in ([row_net_b, row_net_s], [row_net_s, row_net_b]):
        stub = _Stub()
        stub.serve(DETAIL_REPORT, 1, [dict(r) for r in order])
        stub.total(DETAIL_REPORT, 2)
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows) == 1
        nets.append(rows[0].net_buy)
    # 两行键必不同（净额段 `b4:True` vs `s4:True`）→ |净额| 降序恒选解析为 1.0 的行；
    # 同键碰撞下 selection 拿到的 (cid, net) 与 next() 实际取回的第一行脱钩，
    # 两序结果会是 [1.0, 0]——断言同时钉「值对」与「序无关」。
    assert nets == [Decimal("1.0"), Decimal("1.0")], (
        f"bool/字符串同 str() 折叠同键，选择随输入序翻转: {nets}"
    )

    # 段二：name 列 bool False vs 字符串 "False"（解析 name "" vs "False"，净额同为 0）。
    row_name_f = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": False,
        "EXPLANATION": "B",
    }
    row_name_s = {
        "SECURITY_CODE": "600000",
        "SECURITY_NAME_ABBR": "False",
        "EXPLANATION": "B",
    }
    names: list[str] = []
    for order in ([row_name_f, row_name_s], [row_name_s, row_name_f]):
        stub = _Stub()
        stub.serve(DETAIL_REPORT, 1, [dict(r) for r in order])
        stub.total(DETAIL_REPORT, 2)
        rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows) == 1
        names.append(rows[0].name)
    # 等 |净额|（同为 0）tie 由候选键升序择一——断言只钉两序一致（不钉哪个键赢，
    # 避免把标签字面量排序当契约）；同键碰撞下两序取回组内首行，names 会翻成 ["", "False"]。
    assert names[0] == names[1], (
        f"bool/字符串同 str() 折叠同键，等净额 tie 退回输入序: {names}"
    )


def test_dragon_tiger_fallback_key_falsy_alias_matrix() -> None:
    """第 11 轮评审 P2：非 bool falsy 值与同形字符串不得同键——不变量按有限值域断言。

    成立域不含非有限值（第 13 轮评审 P3，C-13b）：`nan` 与 `"nan"` 编码成同一个键，而
    `Decimal('NaN') == Decimal('NaN')` 为 False，故「同键 ⇒ 四项出值按 `==` 全等」只在有限
    数值上成立；本用例的矩阵值全是有限值，非有限值的可达性与不改动理由见
    `_lhb_fingerprint` docstring 第 13 轮条。

    第 9 轮类型标签只给 bool 加 `b`、None 归 `s` 空段，其余一律 `s`+`str()`；于是
    `0`/`"0"`、`0.0`/`"0.0"`、`[]`/`"[]"`、`{}`/`"{}"` 在 name 列同键，而解析侧
    `str(v or "")` 把 falsy 折成空串、同形字符串保留原形，两行输出可分辨——
    「指纹相同 ⇒ 这 8 列解析输出全等」当时只在 bool 域内被堵住，falsy 域仍是假的
    （第 9 轮注释里那句「上游 JSON 值域内」是过度声明，见本函数注入说明）。
    现非 bool falsy 先按解析端折叠规则归一成空段再编码（见 `_lhb_fingerprint`）。
    十组同一处逐对断言两个维度，各自独立：键是否相同、name 解析输出是否相同；
    单向不变量「同指纹 ⇒ 同输出」再单独断言一次。注入回第 9 轮编码
    （falsy 走 `s`+`str()`）时首组即红在不变量断言上，键维度断言随后也红；
    注入回「None 另打标签」时 `None`↔`""` 组红在键维度断言（第 14 轮评审 P3 的取证注入）。
    """
    as_of = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    ingested_at = datetime(2026, 11, 25, 16, 30, tzinfo=UTC)

    def _row(value: Any) -> dict[str, Any]:
        return {"SECURITY_CODE": "600000", "SECURITY_NAME_ABBR": value, "EXPLANATION": "B"}

    def _name(value: Any) -> str:
        return EastmoneyAdapter.parse_dragon_tiger(
            _row(value), trade_date=TRADE_DATE, as_of=as_of, ingested_at=ingested_at
        ).name

    # (类型值, 字符串值, 期望同键, 期望同 name 输出)
    # falsy 四组：解析侧空串 vs 原形字符串，输出可分辨 → 键必分（第 11 轮修复点）。
    # `1`/`"1"`：str() 与解析同值 → 同键同输出（`str()` 归一的必然结果，折叠一致，见 roadmap 11⑤(b)）。
    # `True`/`"True"`：name 输出同为 `"True"`，但 bool 带 `b` 标签且净额可分辨 → 键必分（第 9 轮）。
    # 后四组是**有意折叠**类（第 14 轮评审 P3 补，R14-8）：此前只有「异键」组被钉住，把 None 从
    # falsy 空段拆成独立标签、或给真值容器另打标签，都不会让任何用例变红——折叠口径于是没有
    # 证据。现同键 + 同 name 输出两条维度一起钉：`None`↔`""`、falsy↔`""`（解析端 `str(v or "")`
    # 都得空串）、真值容器↔同形字符串 `[1]`↔`"[1]"`（`str()` 一致故同键，见 docstring 例外集）。
    matrix: list[tuple[Any, Any, bool, bool]] = [
        (0, "0", False, False),
        (0.0, "0.0", False, False),
        ([], "[]", False, False),
        ({}, "{}", False, False),
        (1, "1", True, True),
        (True, "True", False, True),
        (None, "", True, True),
        (0, "", True, True),
        ([], "", True, True),
        ([1], "[1]", True, True),
    ]
    for typed, text, want_same_key, want_same_name in matrix:
        fp_typed, fp_text = _lhb_fingerprint(_row(typed)), _lhb_fingerprint(_row(text))
        name_typed, name_text = _name(typed), _name(text)
        # 维度一：同键 ⇒ 同输出（被 falsy 别名违反的那条不变量）。
        if fp_typed == fp_text:
            assert name_typed == name_text, (
                f"{typed!r} vs {text!r} 同指纹却解析可分辨：{fp_typed!r} → "
                f"name {name_typed!r} / {name_text!r}"
            )
        # 维度二：键关系本身。
        assert (fp_typed == fp_text) is want_same_key, (
            f"{typed!r} vs {text!r} 键关系应为{'同' if want_same_key else '异'}键: "
            f"{fp_typed!r} / {fp_text!r}"
        )
        # 维度三：解析输出关系本身。
        assert (name_typed == name_text) is want_same_name, (
            f"{typed!r} vs {text!r} name 解析应为{'同' if want_same_name else '异'}值: "
            f"{name_typed!r} / {name_text!r}"
        )


def test_dragon_tiger_fallback_key_nonfinite_nan_alias() -> None:
    """第 14 轮评审 P3（R14-8）：「NaN 剔出成立域」这条口径要有用例钉住，否则没有牙齿。

    第 13 轮只把 `float("nan")`↔`"nan"` 的同键折叠与「`Decimal('NaN')` 不满足 `==` 自反」写进
    `_lhb_fingerprint` docstring，没有任何用例钉这条关系——给 NaN 单独打一个类型标签（取消
    该折叠）后本文件仍全绿，域限定于是成了不可证的声明。本用例钉四件事（键与出值都现跑取得，
    不手抄字面量）：
      1. `float("nan")` 与 `"nan"` 编成**同一个键**（现行折叠；「NaN 另打标签」的注入在此红）；
      2. 两者解析出的 `net_buy` 都是 `Decimal("NaN")`；
      3. 而 `Decimal("NaN") == Decimal("NaN")` 为 False——「同键 ⇒ 四项出值按 `==` 全等」在这一类
         上**不成立**，故成立域按出值限定为有限值（见 docstring 第 13/14 轮条）；
      4. 其余三项 code/name/reason 逐项相等、且选主侧 `abs_net` 把它归 0——差别只在 `==` 不自反，
         不在解析分叉，也不在选主漂移（派生统计面的 `InvalidOperation` 敞口属 `lhb_stats` 存量
         行为，登记在 docs/roadmap.md 三·六 11⑥，本用例不覆盖）。
    对照 `Infinity`：`float("inf")` 与 `"inf"` 同键**且**自反相等，说明被剔出成立域的是 NaN
    这一类，不是「所有非有限值都同键而不等」。
    """
    as_of = datetime(2026, 11, 25, 16, 0, tzinfo=UTC)
    ingested_at = datetime(2026, 11, 25, 16, 30, tzinfo=UTC)

    def _row(value: Any) -> dict[str, Any]:
        return {
            "SECURITY_CODE": "600000",
            "SECURITY_NAME_ABBR": "N",
            "EXPLANATION": "B",
            "BILLBOARD_NET_AMT": value,
        }

    def _parse(value: Any) -> DragonTiger:
        return EastmoneyAdapter.parse_dragon_tiger(
            _row(value), trade_date=TRADE_DATE, as_of=as_of, ingested_at=ingested_at
        )

    fp_nan, fp_text = _lhb_fingerprint(_row(float("nan"))), _lhb_fingerprint(_row("nan"))
    assert fp_nan == fp_text, (
        "nan 与 \"nan\" 的 str() 同为 'nan'，现行编码必须同键（另打标签即破坏该口径）："
        f"{fp_nan!r} / {fp_text!r}"
    )
    row_nan, row_text = _parse(float("nan")), _parse("nan")
    assert str(row_nan.net_buy) == "NaN" and str(row_text.net_buy) == "NaN", (
        f"_num 对两种形态都给 NaN、`or Decimal(0)` 折不掉："
        f"{row_nan.net_buy!r} / {row_text.net_buy!r}"
    )
    assert (row_nan.net_buy == row_text.net_buy) is False, (
        "本用例的前提：Decimal('NaN') 不自反——「同键 ⇒ 四项出值按 == 全等」因此不含这一类"
    )
    assert (row_nan.code, row_nan.name, row_nan.reason) == (
        row_text.code,
        row_text.name,
        row_text.reason,
    ), "同键两行的其余出值应逐项相等（差异只在 == 不自反）"
    assert abs_net(row_nan.net_buy) == Decimal(0), "选主侧按 is_finite() 把非有限净额归 0"

    fp_inf = _lhb_fingerprint(_row(float("inf")))
    fp_inf_text = _lhb_fingerprint(_row("inf"))
    assert fp_inf == fp_inf_text, f"inf 与 \"inf\" 同为 'inf'，应同键：{fp_inf!r} / {fp_inf_text!r}"
    assert _parse(float("inf")).net_buy == _parse("inf").net_buy, (
        "Decimal('Infinity') 自反相等，仍满足「同键 ⇒ 全等」，不该被算进域外"
    )


async def test_dragon_tiger_requests_trade_id_and_folds_deterministically() -> None:
    """第 3 轮评审 P2：dragon-tiger 读侧 columns 必须带 TRADE_ID；缺字段时兜底键确定。

    旧形态 columns 没有 TRADE_ID，候选键恒为空串——同票多榜、|净额| 相等时共享
    选择器只剩输入序，随上游返回序漂移（补单#4 的确定性在这条出口失效）。
    """
    # (a) 请求带 TRADE_ID；有值时 tie 按 trade_id 升序（T-100 的 -500 行胜）。
    stub = _Stub()
    stub.serve(
        DETAIL_REPORT,
        1,
        [
            _dt_row("T-200", "600000", "500", "理由甲"),
            _dt_row("T-100", "600000", "-500", "理由乙"),
        ],
    )
    rows = await stub.adapter().get_dragon_tiger(TRADE_DATE)
    assert "TRADE_ID" in stub.params[(DETAIL_REPORT, 1)]["columns"], (
        "columns 丢了 TRADE_ID（回退旧 columns 时此断言红）"
    )
    assert len(rows) == 1
    assert rows[0].net_buy == Decimal(-500)

    # (b) TRADE_ID 整体缺失：兜底键 = 本入口 8 业务列的指纹（长度前缀段编码，
    #     第 6 轮 P2；第 7 轮 P2 起段值原样、不再 strip；第 9 轮 P2 起每段带类型标签），
    #     等 |净额| 两输入序结果一致。
    row_a = _dt_row(None, "600000", "500", "理由甲")
    row_b = _dt_row(None, "600000", "-500", "理由乙")
    picks: list[Decimal] = []
    for order in ([row_a, row_b], [row_b, row_a]):
        stub2 = _Stub()
        stub2.serve(DETAIL_REPORT, 1, list(order))
        rows2 = await stub2.adapter().get_dragon_tiger(TRADE_DATE)
        assert len(rows2) == 1
        picks.append(rows2[0].net_buy)
    # 实测两行键（现行编码；本例各列只有真值字符串与 None，第 11 轮 falsy 归一不改这两类段，键与
    # 第 9 轮标签版逐字符相同）：甲=`#dt:s6:600000s3:探针股s3:理由甲s3:500s0:s0:s0:s0:` vs
    # 乙=`#dt:s6:600000s3:探针股s3:理由乙s4:-500s0:s0:s0:s0:`；首个差异在 reason 段，
    # 乙(U+4E59) < 甲(U+7532)，恒选「理由乙」的 -500 行——关键在两输入序一致，
    # 不随上游返回序漂移（第 6 轮裸长度前缀键 `#dt:6:6000003:探针股…` 已随第 9 轮废弃）。
    assert picks[0] == picks[1] == Decimal("-500.0"), (
        f"缺 TRADE_ID 时折叠随输入序漂移：{picks}"
    )


async def test_list_entry_get_lhb_detail_warns_on_partial(caplog) -> None:
    """第 3 轮评审 R2：`get_lhb_detail` 列表入口少行必须点名，不得复发「少行无提示」。

    `GetLhbDetail` 用例与回填脚本消费的是列表出口；partial 元数据只进
    `get_lhb_batch`，出口若沉默，第 2 页异常就又变成「拿到几行算几行」。
    """
    import logging

    stub = _Stub()
    stub.serve(DETAIL_REPORT, 1, [_detail_row(1)])
    stub.total(DETAIL_REPORT, 2)
    stub.serve(DETAIL_REPORT, 2, None)  # 明细第 2 页异常 → partial
    stub.serve(BUY_REPORT, 1, [_seat_row("T1", "买一席位")])
    stub.total(BUY_REPORT, 1)
    stub.serve(SELL_REPORT, 1, [_seat_row("T1", "卖一席位")])
    stub.total(SELL_REPORT, 1)

    with caplog.at_level(logging.WARNING, logger="app.marketdata.infrastructure.eastmoney"):
        details = await stub.adapter().get_lhb_detail(TRADE_DATE)

    assert len(details) == 1  # 少行结果照给（兼容入口不改返回结构）
    assert any(
        "列表入口" in rec.getMessage() and DETAIL_REPORT in rec.getMessage()
        for rec in caplog.records
    ), "partial 未从列表入口点名（撤掉 R2 warning 注入时此断言红）"


async def test_unpublished_day_still_raises_and_list_entry_preserved() -> None:
    """回归：三报表皆空仍抛 DataUnavailable（「未公布」语义不变）；
    `get_lhb_detail` 继续返回 list（读侧形状不破坏）。"""
    stub = _Stub()
    adapter = stub.adapter()
    with pytest.raises(DataUnavailable):
        await adapter.get_lhb_detail(TRADE_DATE)

    stub2 = _Stub()
    stub2.serve(DETAIL_REPORT, 1, [_detail_row(2)])
    stub2.total(DETAIL_REPORT, 1)
    details = await stub2.adapter().get_lhb_detail(TRADE_DATE)
    assert isinstance(details, list) and len(details) == 1


def test_container_wiring_attaches_gap_recorder() -> None:
    """第 6 轮 P3 接线面：container 装配 glue——有 attach 面的适配器注入记录器。

    读侧缺口行只在**生产装配**后才会真落库（假记录器用例证明「会调」，DB 用例
    证明「落得下」，本用例钉中间这段：`_source()`/primary 装配点把 `gap_recorder`
    挂到新实例上）。记录器未装配时保持 None（仅日志旧形态）、无 attach 面的源
    （ths/新浪等）跳过不抛——装配顺序早晚都不炸启动。
    """
    from types import SimpleNamespace

    from app.marketdata.infrastructure.container import MarketDataContainer

    recorder = object()
    shim = SimpleNamespace(gap_recorder=recorder)
    adapter = EastmoneyAdapter(httpx.AsyncClient(), install_edge=False)
    MarketDataContainer._attach_lhb_gap_recorder(shim, adapter)
    assert adapter._lhb_gap_recorder is recorder, "装配点没把记录器挂上（读侧永远静默）"

    late = SimpleNamespace(gap_recorder=None)
    fresh = EastmoneyAdapter(httpx.AsyncClient(), install_edge=False)
    MarketDataContainer._attach_lhb_gap_recorder(late, fresh)
    assert fresh._lhb_gap_recorder is None

    class _NoAttach:
        pass

    MarketDataContainer._attach_lhb_gap_recorder(shim, _NoAttach())
