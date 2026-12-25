"""龙虎榜 partial 收口的真库链路（C 路线评审 F1，与 `lhb_landed` / 调度续跑对齐）。

覆盖三段事实：
1. partial 批次落库：行照写，但 `market_data_gap`（data_point=lhb, code=partial）
   写未收口行，fact 带 `skipped="fetch_failed"`（调度器 `_needs_another_round`
   据此在 17:00–20:00 窗口内继续轮询），且 `SqlSyncRepository.lhb_landed` 仍判
   「未完整落库」（注入：退回「有行即 landed」→ 本用例红）；
2. 后续完整批次落库 → 缺口行 resolve、`lhb_landed` 转 True，skip_if_landed 命中
   后不再爬上游；
3. 端口未实现 `get_lhb_batch`（完整性契约缺失）→ 保守按 partial，不声明完整落库；
4. 第 6 轮 P3：**列表读侧**（EastmoneyAdapter.get_dragon_tiger）未取尽同样落
   `(lhb, partial)` 未收口行并翻转 `lhb_landed`（读侧只记不 resolve）；
5. 第 7 轮 P3a：读侧与采集侧**同键**（`source=''`，设计文档 §6.2 日级口径）——
   两个写入方先后 record 必须累加在同一行（attempts 合流、事件 subject 稳定）；
6. 第 7 轮 §3：读侧 record `reopen=False`——已收口的缺口行只留痕不重开；
   采集侧默认 `reopen=True` 保持「resolve 后再采到 partial 重新开」语义。

7. 第 8 轮 C8-P3-3：本文件真库用例带 `ARENA_DISPOSABLE_TEST_DB=1` 一次性库护栏
   （同 `test_server_prompt_snapshot.py` 惯例），且 `_cleanup` 的缺口删除按自产行
   标识（`code="partial"` + `source=""`）收窄，删不到同日期上其他写入方的行。

「库里原有行、下一轮覆盖」只有真库看得见，沿用 `test_lhb_derived_guard.py` 的
2099 年探针日期 + 用例后清理。
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.marketdata.application.sync import SyncLhb
from app.marketdata.domain.gap import LHB_DATA_POINT, PARTIAL_GAP_CODE
from app.marketdata.domain.models import LhbBatch, LhbDetail
from app.marketdata.infrastructure import models as orm
from app.marketdata.infrastructure.gap_recorder import SqlGapRecorder
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope
from app.system.application.scheduler import _needs_another_round

LOOP_SCOPE = "session"

DAY = date(2099, 3, 4)  # 探针日：与真实行情永不撞日
# 读侧探针日必须是**早于当下**的过去日：`snapshot_as_of` 拒未来交易日
# （as_of 不能晚于当下）；2099 探针日只适用于不经 as_of 校验的采集路径。
# 一次性空库（带 `ARENA_DISPOSABLE_TEST_DB=1`，见本文件护栏）里该日无真实行情，不与其他用例撞日。
READ_DAY = date(2025, 3, 4)
READ_DAY2 = date(2025, 3, 5)  # 第 7 轮 P3a：同键合并的反向序用例（读侧先、采集后）用
NOW = datetime(2099, 3, 4, 17, 0, tzinfo=UTC)
CODE = "600999"


def _detail(
    trade_id: str, code: str = CODE, net: int = 1_000_000, trade_date: date = DAY
) -> LhbDetail:
    return LhbDetail(
        code=code,
        name="探针股",
        trade_date=trade_date,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(10_000_000),
        net_buy=Decimal(net),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="探针原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
    )


class _BatchPort:
    def __init__(self, batch: LhbBatch) -> None:
        self.batch = batch
        self.calls = 0

    async def get_lhb_batch(self, trade_date: date) -> LhbBatch:
        self.calls += 1
        return self.batch


class _ListOnlyPort:
    """旧契约端口：只有 `get_lhb_detail`，给不出完整性元数据。"""

    def __init__(self, details: list[LhbDetail]) -> None:
        self.details = details
        self.calls = 0

    async def get_lhb_detail(self, trade_date: date) -> list[LhbDetail]:
        self.calls += 1
        return list(self.details)


async def _require_db() -> None:
    try:
        async with session_scope() as session:
            await session.execute(select(1))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"partial 收口要落到真库才成立：{exc}")


async def _cleanup() -> None:
    for model in (
        orm.LhbRecord,
        orm.LhbSeat,
        orm.LhbStockStat,
        orm.LhbOrg,
        orm.LhbMarketStat,
    ):
        async with session_scope() as session:
            await session.execute(
                delete(model).where(
                    model.trade_date.in_([DAY, READ_DAY, READ_DAY2])
                )
            )
    async with session_scope() as session:
        await session.execute(
            delete(orm.MarketDataGap).where(
                orm.MarketDataGap.data_point == LHB_DATA_POINT,
                # 第 7 轮修：旧写法 `trade_date == DAY` 与 `in_(...)` 是 AND，
                # READ_DAY* 的缺口行从没被清过——同键用例串味（第 6 轮只有 DAY
                # 断言用到缺口、READ_DAY 泄漏未暴露）。日集合以 in_ 为准。
                orm.MarketDataGap.trade_date.in_([DAY, READ_DAY, READ_DAY2]),
                # 第 8 轮 C8-P3-3：再按本文件自产行的标识收窄——本文件所有写入方
                # （SyncLhb `_settle_partial_gap` / 读侧 record）都落
                # `(code="partial", source="")`。不加这两条时，探针实测
                # `_cleanup` 会把同日期上别人写的 `(lhb, partial, source=其他)`
                # 与 `(lhb, code="", ...)` 行一并删掉（共享库上吃别人的缺口行）。
                orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                orm.MarketDataGap.source == "",
            )
        )
        await session.commit()


async def _open_partial_gap(day: date = DAY) -> int:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(orm.MarketDataGap.id).where(
                    orm.MarketDataGap.trade_date == day,
                    orm.MarketDataGap.data_point == LHB_DATA_POINT,
                    orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                    orm.MarketDataGap.resolved_at.is_(None),
                )
            )
        ).all()
    return len(rows)


async def _landed(day: date = DAY) -> bool:
    async with session_scope() as session:
        return await SqlSyncRepository(session).lhb_landed(day)


async def _open_partial_rows(day: date) -> list[tuple[str, int]]:
    """未收口 `(lhb, partial)` 行的 `(source, attempts)` 清单（按 source 升序）。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(orm.MarketDataGap.source, orm.MarketDataGap.attempts).where(
                    orm.MarketDataGap.trade_date == day,
                    orm.MarketDataGap.data_point == LHB_DATA_POINT,
                    orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                    orm.MarketDataGap.resolved_at.is_(None),
                )
            )
        ).all()
    return sorted(rows)


async def _partial_row_state(day: date) -> list[tuple[str, int, bool, dict]]:
    """`(lhb, partial)` 全部行（含已收口）的 `(source, attempts, resolved, detail)`。"""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(
                    orm.MarketDataGap.source,
                    orm.MarketDataGap.attempts,
                    orm.MarketDataGap.resolved_at,
                    orm.MarketDataGap.detail,
                ).where(
                    orm.MarketDataGap.trade_date == day,
                    orm.MarketDataGap.data_point == LHB_DATA_POINT,
                    orm.MarketDataGap.code == PARTIAL_GAP_CODE,
                )
            )
        ).all()
    return [(r[0], r[1], r[2] is not None, r[3]) for r in rows]


def _partial_read_adapter():
    """未取尽的读侧桩（与第 6 轮 P3 用例同形态）：首页 1 行 + count=600、第 2 页抛。

    挂真 `SqlGapRecorder`，缺口行落真库——第 7 轮 P3a/§3 的同键合并、不重开
    断言都要在库上看，假记录器只看得见调用。
    """
    import httpx

    from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
    from app.shared.kernel.errors import DataUnavailable

    adapter = EastmoneyAdapter(
        httpx.AsyncClient(), install_edge=False, lhb_gap_recorder=SqlGapRecorder()
    )

    async def fake_get_json(url: str, params: dict[str, str], *, endpoint: str):
        if int(params["pageNumber"]) == 1:
            return {
                "result": {
                    "count": 600,
                    "data": [
                        {
                            "TRADE_ID": "R1",
                            "SECURITY_CODE": CODE,
                            "SECURITY_NAME_ABBR": "探针股",
                            "BILLBOARD_NET_AMT": 100,
                            "EXPLANATION": "探针原因",
                            "CLOSE_PRICE": 10.0,
                            "CHANGE_RATE": 0.05,
                        }
                    ],
                }
            }
        raise DataUnavailable("stub: 第 2 页失败")

    adapter._get_json = fake_get_json  # type: ignore[method-assign]
    return adapter


async def _collect_partial(day: date) -> None:
    """采集侧 SyncLhb 一个 partial 批次（`_settle_partial_gap` 默认无 source 落行）。"""
    async with session_scope() as session:
        await SyncLhb(
            _BatchPort(
                LhbBatch(
                    details=(_detail("C1", trade_date=day),),
                    partial_reports=("RPT_BILLBOARD_DAILYDETAILSBUY",),
                )
            ),
            SqlSyncRepository(session),
            SqlGapRecorder(),
        ).execute(trade_date=day)
        await session.commit()


async def _collect_full(day: date) -> None:
    """采集侧完整批次：写行并 resolve 该日 `(lhb, partial)` 缺口。"""
    async with session_scope() as session:
        await SyncLhb(
            _BatchPort(LhbBatch(details=(_detail("F1", trade_date=day),))),
            SqlSyncRepository(session),
            SqlGapRecorder(),
        ).execute(trade_date=day)
        await session.commit()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_dragon_tiger_read_side_lands_open_partial_gap_row():
    """第 6 轮评审 P3：列表读侧未取尽 → 真库落未收口 `(lhb, partial)` 行并翻转已发布口径。

    前几条用例验采集侧 SyncLhb 收口；本条验**读侧**（东财适配器直查，REST/MCP
    列表入口同出口）经同一记录器落行：先完整落库（缺口零行、landed=True），
    再来一次未取尽的读——首屏行照还、缺口行落库、`lhb_landed` 翻 False。
    摘掉读侧缺口写入（`_record_dragon_tiger_partial_gap` 调用）时本用例红。
    语义注记：读侧只记**不**自动 resolve——历史日若采集窗口已关，这行会留到
    下一次该日重采收口，或在管理端人工处理；宁可把「读到过不完整」保守挂起，
    也不让一次侥幸取尽替采集侧提前合上缺口。
    """
    await _require_db()
    await _cleanup()
    import httpx

    from app.marketdata.infrastructure.eastmoney import EastmoneyAdapter
    from app.shared.kernel.errors import DataUnavailable

    recorder = SqlGapRecorder()
    try:
        # 底座：一个完整批次已落库——缺口零行、当天判已发布。
        async with session_scope() as session:
            await SyncLhb(
                _BatchPort(LhbBatch(details=(_detail("L1", trade_date=READ_DAY),))),
                SqlSyncRepository(session),
                recorder,
            ).execute(trade_date=READ_DAY)
            await session.commit()
        assert await _open_partial_gap(READ_DAY) == 0
        assert await _landed(READ_DAY) is True

        # 读侧一次未取尽（第 2 页失败）：首屏行仍返回，但缺口行必须落库。
        adapter = EastmoneyAdapter(
            httpx.AsyncClient(), install_edge=False, lhb_gap_recorder=SqlGapRecorder()
        )

        async def fake_get_json(url: str, params: dict[str, str], *, endpoint: str):
            if int(params["pageNumber"]) == 1:
                return {
                    "result": {
                        "count": 600,
                        "data": [
                            {
                                "TRADE_ID": "R1",
                                "SECURITY_CODE": CODE,
                                "SECURITY_NAME_ABBR": "探针股",
                                "BILLBOARD_NET_AMT": 100,
                                "EXPLANATION": "探针原因",
                                "CLOSE_PRICE": 10.0,
                                "CHANGE_RATE": 0.05,
                            }
                        ],
                    }
                }
            raise DataUnavailable("stub: 第 2 页失败")

        adapter._get_json = fake_get_json  # type: ignore[method-assign]
        rows = await adapter.get_dragon_tiger(READ_DAY)

        assert len(rows) == 1  # 首屏行照还（不是整报失败）
        assert await _open_partial_gap(READ_DAY) == 1  # 真库落行（假记录器用例只验调用）
        assert await _landed(READ_DAY) is False  # 「已发布」判据随之翻转
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_partial_batch_lands_rows_but_not_landed():
    await _require_db()
    await _cleanup()
    port = _BatchPort(
        LhbBatch(
            details=(_detail("P1"),),
            partial_reports=("RPT_BILLBOARD_DAILYDETAILSSELL",),
        )
    )
    recorder = SqlGapRecorder()
    async with session_scope() as session:
        result = await SyncLhb(port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY
        )
        await session.commit()

    try:
        assert result.fact is not None
        # 行落了，但回执声明「没跑完」：调度器窗口判据必须续跑（注入：fact 不带
        # skipped / landed 判据不看缺口 → 这两条断言红）。
        assert result.fact["skipped"] == "fetch_failed"
        assert result.fact["partial_reports"] == ["RPT_BILLBOARD_DAILYDETAILSSELL"]
        assert result.fact["records"] == 1
        assert _needs_another_round(result.fact) is True
        assert await _open_partial_gap() == 1
        assert await _landed() is False
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_next_complete_batch_resolves_gap_and_stops_polling():
    await _require_db()
    await _cleanup()
    recorder = SqlGapRecorder()
    partial_port = _BatchPort(
        LhbBatch(details=(_detail("P1"),), partial_reports=("RPT_BILLBOARD_DAILYDETAILSBUY",))
    )
    async with session_scope() as session:
        await SyncLhb(partial_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY
        )
        await session.commit()
    assert await _open_partial_gap() == 1

    # 窗口下一轮：lhb_landed=False → 必须重新爬上游（skip_if_landed 不拦 partial 日）。
    full_port = _BatchPort(LhbBatch(details=(_detail("P2", net=2_000_000),)))
    async with session_scope() as session:
        result = await SyncLhb(full_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY, skip_if_landed=True
        )
        await session.commit()
    assert full_port.calls == 1
    assert result.fact is not None and "skipped" not in result.fact
    assert await _open_partial_gap() == 0
    assert await _landed() is True

    # 再下一轮：已完整落库 → 不再爬上游。
    idle_port = _BatchPort(LhbBatch(details=()))
    async with session_scope() as session:
        result = await SyncLhb(idle_port, SqlSyncRepository(session), recorder).execute(
            trade_date=DAY, skip_if_landed=True
        )
    assert idle_port.calls == 0
    assert result.fact == {"trade_date": DAY.isoformat(), "landed": True}
    await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_port_without_batch_contract_is_conservatively_partial():
    """端口没实现 `get_lhb_batch`：不能把未知当完整——按 partial 落缺口，等补齐契约。"""
    await _require_db()
    await _cleanup()
    port = _ListOnlyPort([_detail("L1")])
    async with session_scope() as session:
        result = await SyncLhb(
            port, SqlSyncRepository(session), SqlGapRecorder()
        ).execute(trade_date=DAY)
        await session.commit()

    try:
        assert result.fact is not None
        assert result.fact["skipped"] == "fetch_failed"
        assert result.fact["partial_reports"] == ["contract_unknown"]
        assert await _open_partial_gap() == 1
        assert await _landed() is False
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_read_and_collect_partial_records_hit_same_gap_row():
    """第 7 轮 P3a：读侧与采集侧必须落**同一行**（`source=''` 同键），attempts 合流。

    设计文档 §6.2 定 `source=''` 为「日级/全源失败」口径，写入方身份在
    `detail.served_from`。第 6 轮读侧却带 `source="eastmoney"` record——
    `uq_market_data_gap` 含 source，同一缺口开两行（`''` 与 `eastmoney` 各
    attempts=1）、attempts 分裂、管理端重复点名，事件 subject_id 也不稳定。
    正/反两序各验一次合并，再验完整批次一次 resolve 收口该日全部缺口行。
    第 6 轮实现下本用例红（两行 `[("", 1), ("eastmoney", 1)]`，非 `[("", 2)]`），第 7 轮同键修复后绿。
    """
    await _require_db()
    await _cleanup()
    try:
        # 序 A（READ_DAY）：先采集侧 partial，再读侧 partial → 同一行 attempts=2。
        await _collect_partial(READ_DAY)
        await _partial_read_adapter().get_dragon_tiger(READ_DAY)
        assert await _open_partial_rows(READ_DAY) == [("", 2)], (
            "读/采不同键：同一缺口开多行（source 或带未声明的非空值）"
        )

        # 序 B（READ_DAY2）：先读侧，再采集侧 → 同键合并，与先后顺序无关。
        await _partial_read_adapter().get_dragon_tiger(READ_DAY2)
        await _collect_partial(READ_DAY2)
        assert await _open_partial_rows(READ_DAY2) == [("", 2)]

        # 完整批次一次 resolve 即收口该日缺口（行只有一条，无残留 source 行）。
        await _collect_full(READ_DAY)
        await _collect_full(READ_DAY2)
        assert await _open_partial_rows(READ_DAY) == []
        assert await _open_partial_rows(READ_DAY2) == []
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_read_side_record_does_not_reopen_resolved_gap():
    """第 7 轮评审 §3：读侧证据不得重开已收口缺口——reopen=False 只留痕。

    旧 `SqlGapRecorder.record` 冲突时无条件 `resolved_at=None`：采集窗口已收口、
    `lhb_landed` 已 True 的历史日，一次读侧未取尽就把缺口行翻回 open——而读侧
    从不 resolve、SyncLhb 关窗后也不会再碰该日，行会永久挂着「假不完整」。
    读侧证据只说明**上游可用性**，不代表本库数据不完整。现读侧传 `reopen=False`：
    已收口行只更新 error_type/last_seen_at/detail 留痕，attempts 不加、不发事件、
    不重开。摘掉 reopen=False（或删掉 where 守卫）时本用例红（open 回到 1 行）。
    """
    await _require_db()
    await _cleanup()
    try:
        await _collect_partial(READ_DAY)  # 采集侧开一行
        await _collect_full(READ_DAY)  # 完整批次收口：landed=True、行 resolved
        assert await _open_partial_rows(READ_DAY) == []
        assert await _landed(READ_DAY) is True

        await _partial_read_adapter().get_dragon_tiger(READ_DAY)  # 读侧一次未取尽

        assert await _open_partial_rows(READ_DAY) == [], (
            "读侧 record 重开了已收口缺口行（§3 危险：无人再能收口）"
        )
        state = await _partial_row_state(READ_DAY)
        assert len(state) == 1
        source, attempts, resolved, detail = state[0]
        assert (source, attempts, resolved) == ("", 1, True), (
            f"已收口行被改状态：{source=}/{attempts=}/{resolved=}"
        )
        assert detail.get("served_from") == "dragon_tiger_read", (
            "留痕更新没带上读侧身份（detail.served_from）"
        )
        assert await _landed(READ_DAY) is True  # 已发布判据不回升
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_collect_record_reopens_resolved_gap():
    """第 7 轮评审 §3（默认口径钉桩）：采集侧 reopen=True，收口后再 partial 必须重开。

    与读侧相反，采集侧 partial 是**本地数据不完整**的直接证据（replace_lhb 覆盖后
    库里真的少了行），`resolve 后再次 record → 重开 + attempts 累加`是窗口轮询
    的既有语义，不能被 reopen 参数顺手改掉。注入 reopen=False 全局化时本用例红。
    """
    await _require_db()
    await _cleanup()
    try:
        await _collect_partial(DAY)
        await _collect_full(DAY)
        assert await _open_partial_rows(DAY) == []

        await _collect_partial(DAY)  # 收口后窗口内又采到 partial

        assert await _open_partial_rows(DAY) == [("", 2)], (
            "采集侧重开语义被改掉：resolve 后再 partial 没有重开累加"
        )
        assert await _landed(DAY) is False
    finally:
        await _cleanup()


@pytest.mark.skipif(
    os.getenv("ARENA_DISPOSABLE_TEST_DB") != "1",
    reason="needs a disposable migrated database",
)
async def test_read_cache_hit_keeps_gap_open_and_landed_false():
    """第 7 轮 P3d（钉口径，真库）：TTL 命中不重复写缺口行，open 行持续翻转已发布判据。

    一次 fetch 落 `(lhb, partial)` open 行后，同 adapter TTL 内重复读命中缓存
    （captured log 只有一轮 warning）：缺口行仍是这一条、`source=''` 同键，
    `lhb_landed` 持续 False——「当天不完整」的可见性由 open 行承载，与读多少次
    无关。（第 6 轮）实现下本用例红在键上：读侧带 `source="eastmoney"`，
    行清单为 `[("eastmoney", 1)]`；若后续改成命中补写则红在 attempts 虚增。
    提前收口不可能发生——读侧从不 resolve。
    """
    await _require_db()
    await _cleanup()
    try:
        adapter = _partial_read_adapter()
        first = await adapter.get_dragon_tiger(READ_DAY)
        second = await adapter.get_dragon_tiger(READ_DAY)
        third = await adapter.get_dragon_tiger(READ_DAY)

        assert (len(first), len(second), len(third)) == (1, 1, 1)
        assert await _open_partial_rows(READ_DAY) == [("", 1)], (
            "缓存命中重复写缺口行（attempts 虚增，第 7 轮 P3d 口径漂移）"
        )
        assert await _landed(READ_DAY) is False
    finally:
        await _cleanup()
