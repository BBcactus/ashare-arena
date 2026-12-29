"""补扫仓储直连真库：primary 判据 + 窗口取日 + as-of 概念成分快照（真实 SQL）。

这是 ⓑ 与 F1 的 SQL 级证据：
1. `lhb_primary_published_at` 只认 `is_primary=true` 的行——某日只剩非 primary 行时
   必须返回 None（未发布），20:30 才不会「landed=True 却按未发布态重写」记假成功；
2. 窗口取日按**已发布**（存在 primary 行）的 DISTINCT trade_date——只有非 primary 行的
   日期不占窗口位（F4）；
3. `concept_snapshot_as_of` 取「as_of <= 交易日 15:35 计划首评时点」的最近一份**完整**
   概念成分快照（F1 + F9 稳定锚点）：完整性口径同 `marketdata/domain/sector_history.py`
   （同 kind 下所有 batch 行 `expected_boards` 一致且 concept 板块数 = 该值），不完整
   快照不可选；锚点固定为交易日 15:35、不随补扫写库时刻漂移（F9：二次补扫幂等）；
4. 端到端回归（F1 核心）：同一 trade_date 先按当前成分首评，再改当前成分后按 as-of
   快照补扫重算——概念维必须与首评逐行一致；若回退成「用当前成分」（concept_as_of=None）
   同一断言必红（用例内显式验证了这一点）。
5. F9 二次补扫回归：首评用 S0 → 第一次补扫概念维不变 → 插入 as_of 晚于该日 15:35 的
   新完整快照 S1、并把该日 LHB `ingested_at` 前移（模拟顺带日重放）→ 第二次补扫仍必须
   选 S0、概念维与首评逐行一致；回退到「按候选写库时刻选快照」的旧锚点该用例必红。

用 1999 年的探针日期与 `lhbbackfill-test-` / `BK9xxx` 探针编码，避免与任何真实/回补
数据相撞；用例结束按日期段与探针编码清理。
"""
from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import delete, text, update

from app.analysis.application.scoring import (
    RefreshCandidates,
    rescore_candidates_after_lhb,
)
from app.analysis.infrastructure.models import CandidateRow
from app.analysis.infrastructure.repository import (
    SqlCandidateRepository,
    SqlCandidateSource,
    SqlLhbBackfillRepository,
)
from app.marketdata.infrastructure import models as md
from app.shared.infra.db import session_scope
from app.shared.kernel.time import combine_cn, to_beijing_iso

D1, D2, D3, D4, D5 = (date(1999, 1, day) for day in (4, 5, 6, 7, 8))
PROBE_DAYS = (D1, D2, D3, D4, D5)
BEFORE_ALL = date(1999, 1, 11)
TID = "lhbbackfill-test-"

#: F1 成分快照探针日（与 lhb 窗口探针日不重叠）。
S1, S2, S3 = (date(1999, 3, day) for day in (1, 2, 3))
SNAPSHOT_PROBE_DAYS = (S1, S2, S3)
BOARD_A, BOARD_B, BOARD_C, BOARD_INDUSTRY = "BK9101", "BK9102", "BK9103", "BK9200"
SNAPSHOT_BOARDS = (BOARD_A, BOARD_B, BOARD_C, BOARD_INDUSTRY)

#: F1 回归探针：交易日与同日快照。
P = date(1999, 2, 5)
REGRESSION_BOARDS = (BOARD_A,)

#: F9 稳定锚点边界探针（交易日与快照，1999-07；as_of 全部用北京时间表达）。
F9_B = date(1999, 7, 6)          # 被评分的交易日；同日 16:06 快照不可选（晚于 15:35）
F9_B_PREV = date(1999, 7, 5)     # 前一日的 16:00 快照：可选
F9_E = date(1999, 7, 7)          # as_of 恰等于 15:35 的交易日：当天快照可选
F9_F = date(1999, 7, 8)          # 同日 15:36 快照不可选
F9_ANCHOR_DAYS = (F9_B_PREV, F9_B, F9_E, F9_F)

#: F9 二次补扫回归探针（1999-06）：F9_A=首评交易日，F9_S0=首评前周更快照，
#: F9_S1=两次补扫之间到达的新完整快照。
F9_A = date(1999, 6, 1)
F9_S0 = date(1999, 5, 28)
F9_S1 = date(1999, 6, 2)
F9_RUN1 = date(1999, 6, 2)   # 第一次 20:30 任务日（F9_A 在窗口内）
F9_RUN2 = date(1999, 6, 3)   # LHB 顺带日重放后的第二次任务日
F9_FIRST_WRITE = combine_cn(F9_RUN1, time(20, 30))
F9_REPLAY_AT = combine_cn(F9_RUN2, time(9, 0))
F9_SCAN_DAYS = (F9_A, F9_S0, F9_S1, F9_RUN1, F9_RUN2)


def _cn(day: date, hour: int, minute: int = 0) -> datetime:
    return combine_cn(day, time(hour, minute))


def _ts(day: date, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, tzinfo=UTC)


async def _cleanup() -> None:
    async with session_scope() as session:
        await session.execute(
            delete(CandidateRow).where(CandidateRow.trade_date.in_((*PROBE_DAYS, P)))
        )
        await session.execute(
            text("DELETE FROM lhb_record WHERE trade_date = ANY(:days)"),
            {"days": list(PROBE_DAYS)},
        )
        await session.commit()


def _batch_row(
    board: str,
    day: date,
    *,
    kind: str,
    expected: int,
    board_name: str,
    member_count: int = 1,
    hour: int = 7,
    as_of: datetime | None = None,
) -> md.SectorMemberSnapshotBatch:
    stamp = as_of if as_of is not None else _ts(day, hour)
    return md.SectorMemberSnapshotBatch(
        board_code=board,
        snapshot_date=day,
        board_name=board_name,
        kind=kind,
        member_count=member_count,
        expected_boards=expected,
        as_of=stamp,
        ingested_at=stamp,
        source="test",
    )


def _member_row(board: str, day: date, code: str) -> md.SectorMemberSnapshot:
    return md.SectorMemberSnapshot(
        board_code=board,
        snapshot_date=day,
        code=code,
        as_of=_ts(day, 7),
        ingested_at=_ts(day, 7),
    )


async def _cleanup_snapshots() -> None:
    days = SNAPSHOT_PROBE_DAYS + (P,) + F9_ANCHOR_DAYS + F9_SCAN_DAYS
    async with session_scope() as session:
        await session.execute(
            delete(md.SectorMemberSnapshot).where(
                md.SectorMemberSnapshot.snapshot_date.in_(days)
            )
        )
        await session.execute(
            delete(md.SectorMemberSnapshotBatch).where(
                md.SectorMemberSnapshotBatch.snapshot_date.in_(days)
            )
        )
        await session.commit()


async def _cleanup_regression() -> None:
    async with session_scope() as session:
        await session.execute(delete(CandidateRow).where(CandidateRow.trade_date == P))
        await session.execute(delete(md.ZtPool).where(md.ZtPool.trade_date == P))
        await session.execute(delete(md.EmotionDaily).where(md.EmotionDaily.trade_date == P))
        await session.execute(
            delete(md.SectorMember).where(md.SectorMember.board_code.in_(REGRESSION_BOARDS))
        )
        await session.execute(
            delete(md.SectorMeta).where(md.SectorMeta.board_code.in_(REGRESSION_BOARDS))
        )
        await session.commit()
    await _cleanup_snapshots()


async def test_primary_criterion_and_window_queries_on_real_sql() -> None:
    await _cleanup()
    try:
        async with session_scope() as session:
            rows = [
                # D1：两条 primary，发布时刻取 max(ingested_at)=18:00
                {"d": D1, "tid": TID + "1a", "code": "600001", "p": True, "ts": _ts(D1, 15)},
                {"d": D1, "tid": TID + "1b", "code": "600002", "p": True, "ts": _ts(D1, 18)},
                # D2：只有非 primary 行 → 未发布（ⓑ 场景）
                {"d": D2, "tid": TID + "2a", "code": "600001", "p": False, "ts": _ts(D2, 18)},
                {"d": D3, "tid": TID + "3a", "code": "600001", "p": True, "ts": _ts(D3, 18)},
                {"d": D4, "tid": TID + "4a", "code": "600001", "p": True, "ts": _ts(D4, 18)},
                # D5：只有非 primary 行；F4 起窗口只数已发布日，D5 不占窗口位
                {"d": D5, "tid": TID + "5a", "code": "600001", "p": False, "ts": _ts(D5, 18)},
            ]
            await session.execute(
                text(
                    "INSERT INTO lhb_record"
                    " (trade_date, trade_id, code, name, is_primary, ingested_at)"
                    " VALUES (:d, :tid, :code, '补扫探针', :p, :ts)"
                ),
                rows,
            )
            session.add(
                CandidateRow(
                    trade_date=D1,
                    code="600001",
                    name="补扫探针",
                    role="观察",
                    score=1.0,
                    engine_version="v6",
                    ingested_at=_ts(D1, 15).replace(minute=35),
                )
            )
            await session.commit()

            repo = SqlLhbBackfillRepository(session)

            # F4：窗口只取**已发布**（有 primary 行）的交易日，倒序、严格早于 before。
            # D5 只有非 primary 行，不占窗口位；D2 同理（且 before 边界也会排除它）。
            assert await repo.recent_lhb_dates(before=BEFORE_ALL, limit=3) == [D4, D3, D1]
            assert await repo.recent_lhb_dates(before=BEFORE_ALL, limit=10) == [D4, D3, D1]
            # before 是排他边界：D2 当天不会被当成「历史」。
            assert await repo.recent_lhb_dates(before=D2, limit=10) == [D1]

            # primary 判据：非 primary 行不算发布；发布时刻取 primary 的 max(ingested_at)。
            assert await repo.lhb_primary_published_at(D1) == _ts(D1, 18)
            assert await repo.lhb_primary_published_at(D2) is None
            assert await repo.lhb_primary_published_at(D5) is None

            # 候选评分时刻：该日 candidates 的 max(ingested_at)；没有候选行 → None。
            assert await repo.candidates_scored_at(D1) == datetime(
                1999, 1, 4, 15, 35, tzinfo=UTC
            )
            assert await repo.candidates_scored_at(D3) is None
    finally:
        await _cleanup()


async def test_concept_snapshot_as_of_picks_latest_complete_snapshot_before_anchor() -> None:
    """F1/F9：as-of 快照 = `as_of <= 交易日 15:35 计划首评时点` 的最近一份**完整**概念快照。

    完整性口径（同 `sector_history.local_sector_water`）：同一 snapshot_date、kind=concept
    的 batch 行 `expected_boards` 全部一致，且板块数 = 该值（`expected > 0`）。
    不完整的日期（上游分批刷新中途）不可选，继续往更早找；全都不完整 → None。
    锚点是**交易日 15:35**（计划首评时点），不是候选写库时刻——重复补扫不漂移（F9）。
    """
    await _cleanup_snapshots()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    # S1（03-01）完整：2 个 concept 板块、expected_boards=2（as_of 15:00 北京）
                    _batch_row(BOARD_A, S1, kind="concept", expected=2, board_name="机器人概念"),
                    _batch_row(BOARD_B, S1, kind="concept", expected=2, board_name="算力概念"),
                    # S2（03-02）不完整：expected=2 但只有 1 个板块行
                    _batch_row(BOARD_A, S2, kind="concept", expected=2, board_name="机器人概念"),
                    # S3（03-03）完整：3 个 concept 板块、expected_boards=3
                    _batch_row(BOARD_A, S3, kind="concept", expected=3, board_name="机器人概念"),
                    _batch_row(BOARD_B, S3, kind="concept", expected=3, board_name="算力概念"),
                    _batch_row(BOARD_C, S3, kind="concept", expected=3, board_name="低空经济"),
                    # industry 行不参与 concept 完整性判定
                    _batch_row(
                        BOARD_INDUSTRY, S3, kind="industry", expected=1, board_name="汽车零部件"
                    ),
                ]
            )
            await session.commit()  # 先落 batch（成员明细外键指向它）
            session.add_all(
                [
                    _member_row(BOARD_A, S1, "600001"),
                    _member_row(BOARD_B, S1, "600002"),
                    _member_row(BOARD_A, S2, "600001"),
                    _member_row(BOARD_A, S3, "600001"),
                    _member_row(BOARD_B, S3, "600002"),
                    _member_row(BOARD_C, S3, "600003"),
                ]
            )
            await session.commit()

            repo = SqlLhbBackfillRepository(session)

            # 最近一份完整快照优先：03-03 完整 → 返回 S3。
            assert await repo.concept_snapshot_as_of(trade_date=date(1999, 3, 4)) == S3
            # 跳过不完整的 S2，回落到 S1。
            assert await repo.concept_snapshot_as_of(trade_date=S2) == S1
            # 锚点 15:35 之前没有完整快照（02-28 15:35 早于 S1 的 as_of 03-01 15:00）→ None。
            assert await repo.concept_snapshot_as_of(trade_date=date(1999, 2, 28)) is None
            # 交易日当天 15:00 的快照可用（as_of <= 当日 15:35）。
            assert await repo.concept_snapshot_as_of(trade_date=S1) == S1

            # 把 S3 打成不完整（隔壁板块缺失）：回落到 S1。
            await session.execute(
                delete(md.SectorMemberSnapshotBatch).where(
                    md.SectorMemberSnapshotBatch.snapshot_date == S3,
                    md.SectorMemberSnapshotBatch.board_code == BOARD_C,
                )
            )
            await session.commit()
            assert await repo.concept_snapshot_as_of(trade_date=date(1999, 3, 4)) == S1
    finally:
        await _cleanup_snapshots()


def _payload_by_code(items: list[dict]) -> dict[str, dict]:
    return {item["code"]: item for item in items}


async def test_backfill_rescore_with_asof_snapshot_keeps_concept_dims() -> None:
    """F1 回归：同一交易日先用旧成分首评，再替换当前成分，按 as-of 快照补扫 → 概念维不变。

    这正是评审实测的故障模式：`RefreshCandidates` 整行重算，若补扫沿用当前
    `sector_member`（快照表之外的那份「最新成分」），跨过成分周更后历史日的概念维会被
    静默改写（实测 12-02 重算 45/73 行 concept 变化）。用例先证明「当前成分重算确实会
    改分」（敏感性注入：若有人把 concept_as_of 回退成 None，快照路径的断言必红），
    再断言 as-of 快照路径与首评逐行一致。
    """
    await _cleanup()
    await _cleanup_regression()
    try:
        async with session_scope() as session:
            session.add(
                md.EmotionDaily(trade_date=P, zt_count=2, zb_count=0, dt_count=0, max_board=3)
            )
            for code, name, days in (("600001", "测试股A", 2), ("600002", "测试股B", 1)):
                session.add(
                    md.ZtPool(
                        code=code,
                        trade_date=P,
                        name=name,
                        limit_days=days,
                        first_limit_time=datetime(1999, 2, 5, 1, 31, tzinfo=UTC),
                        seal_amount=Decimal("200000000.00"),
                        seal_ratio=Decimal("0.0600"),
                        float_cap=Decimal("5000000000.00"),
                        break_count=0,
                        turnover_pct=Decimal("0.1000"),
                        sector="AI",
                    )
                )
            session.add(md.SectorMeta(board_code=BOARD_A, board_name="机器人概念", kind="concept"))
            # 首评时刻的「当前成分」：板块只有 600001（与快照一致）。
            session.add(
                md.SectorMember(
                    board_code=BOARD_A, code="600001", board_name="机器人概念",
                    ingested_at=_ts(P, 7),
                )
            )
            # as-of 快照（与首评时的当前成分一致）
            session.add(
                _batch_row(BOARD_A, P, kind="concept", expected=1, board_name="机器人概念")
            )
            await session.commit()  # 先落 batch（成员明细外键指向它）
            session.add(_member_row(BOARD_A, P, "600001"))
            await session.commit()

            # 1) 首评：走当前成分（concept_as_of=None，与 15:35 首评同一路径）。
            await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(P)
            first = _payload_by_code(await SqlCandidateRepository(session).list(P))
            assert first["600001"]["concept"] == "机器人概念"
            assert first["600002"]["concept"] is None
            assert first["600002"]["dims"]["concept"] == 0.0

            # 2) 成分周更：当前成分把 600002 也加进板块（快照保持不变）。
            session.add(
                md.SectorMember(
                    board_code=BOARD_A, code="600002", board_name="机器人概念",
                    ingested_at=_ts(P, 7),
                )
            )
            await session.commit()

            # 3) 补扫重算：用原始评分时刻的 as-of 快照 → 概念维必须与首评逐行一致。
            await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(P, concept_as_of=P)
            with_snapshot = _payload_by_code(await SqlCandidateRepository(session).list(P))
            assert with_snapshot == first, "as-of 快照重算改写了概念维（与首评不一致）"

            # 4) 敏感性注入：若补扫沿用当前成分（修复被回退），概念维确实会变——
            #    证明上面那条断言不是空转（600002 凭空多出 2 家涨停同伙、概念 0→14 分）。
            await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(P)
            current = _payload_by_code(await SqlCandidateRepository(session).list(P))
            assert current["600002"]["concept_zt"] == 2
            assert current["600002"]["dims"]["concept"] > 0.0
            assert current != first
    finally:
        await _cleanup()
        await _cleanup_regression()


async def test_concept_snapshot_anchor_is_trade_date_1535_shanghai() -> None:
    """F9：锚点 = 交易日 15:35（Asia/Shanghai 墙上时间），同日 16:06 的周更快照不可选。

    周更 `members` 在 16:00 后才归档当天的成分快照——同一天 15:35 的计划首评在事实上
    观测不到它。锚点固定为 15:35 后：前一日的 16:00 快照可选，同日 16:06 不可选；
    `as_of` 恰等于 15:35 可选（`<=`）、15:36 不可选——比较的是上海墙上时间而不是裸
    UTC 值（15:35+08 == 07:35Z，若实现漏掉时区这条会红）。
    """
    await _cleanup_snapshots()
    try:
        async with session_scope() as session:
            session.add_all(
                [
                    _batch_row(
                        BOARD_A, F9_B_PREV, kind="concept", expected=1,
                        board_name="机器人概念", as_of=_cn(F9_B_PREV, 16, 0),
                    ),
                    _batch_row(
                        BOARD_A, F9_B, kind="concept", expected=1,
                        board_name="机器人概念", as_of=_cn(F9_B, 16, 6),
                    ),
                    _batch_row(
                        BOARD_A, F9_E, kind="concept", expected=1,
                        board_name="机器人概念", as_of=_cn(F9_E, 15, 35),
                    ),
                    _batch_row(
                        BOARD_A, F9_F, kind="concept", expected=1,
                        board_name="机器人概念", as_of=_cn(F9_F, 15, 36),
                    ),
                ]
            )
            await session.commit()  # 先落 batch（成员明细外键指向它）
            session.add_all(
                [
                    _member_row(BOARD_A, F9_B_PREV, "600001"),
                    _member_row(BOARD_A, F9_B, "600001"),
                    _member_row(BOARD_A, F9_E, "600001"),
                    _member_row(BOARD_A, F9_F, "600001"),
                ]
            )
            await session.commit()

            repo = SqlLhbBackfillRepository(session)

            # F9_B 当天 16:06 的快照晚于 15:35 锚点 → 不可选，回落到前一日 16:00 的快照。
            assert await repo.concept_snapshot_as_of(trade_date=F9_B) == F9_B_PREV
            # 边界：as_of 恰等于 15:35 可选；同一天 15:36 不可选（回落到前一天）。
            assert await repo.concept_snapshot_as_of(trade_date=F9_E) == F9_E
            assert await repo.concept_snapshot_as_of(trade_date=F9_F) == F9_E
    finally:
        await _cleanup_snapshots()


def _concept_view(items: list[dict]) -> dict[str, dict]:
    """概念维投影（与 LHB 附加分无关的列）——跨补扫逐行对拍的比较口径。"""
    return {
        item["code"]: {
            "concept": item["concept"],
            "concept_zt": item["concept_zt"],
            "concepts": item["concepts"],
            "concept_dim": item["dims"]["concept"],
        }
        for item in items
    }


async def _set_candidates_ingested_at(session, day: date, stamp: datetime) -> None:
    """把该日候选的写库时刻固定到模拟时刻（`ingested_at` 生产语义 = 重写时刻）。"""
    await session.execute(
        update(CandidateRow).where(CandidateRow.trade_date == day).values(ingested_at=stamp)
    )
    await session.commit()


async def _cleanup_second_scan() -> None:
    async with session_scope() as session:
        await session.execute(delete(CandidateRow).where(CandidateRow.trade_date == F9_A))
        await session.execute(
            text("DELETE FROM lhb_record WHERE trade_date = :d"), {"d": F9_A}
        )
        await session.execute(delete(md.ZtPool).where(md.ZtPool.trade_date == F9_A))
        await session.execute(delete(md.EmotionDaily).where(md.EmotionDaily.trade_date == F9_A))
        await session.execute(
            delete(md.SectorMember).where(md.SectorMember.board_code == BOARD_A)
        )
        await session.execute(delete(md.SectorMeta).where(md.SectorMeta.board_code == BOARD_A))
        await session.commit()
    await _cleanup_snapshots()


async def test_second_backfill_keeps_stable_anchor_and_same_concept_dims() -> None:
    """F9 回归：二次补扫仍以交易日 15:35 为锚点选快照，概念维与首评逐行一致。

    复评用真链路复现的漂移：旧锚点 = 候选写库时刻（`max(ingested_at)`）。首评 15:35 →
    第一次补扫写库（模拟 20:30）后锚点前移到 20:30；若期间落了一份 as_of 晚于当日
    15:35 的新完整快照 F9_S1（周更 16:00），且该日 LHB 被顺带日重放（精确 DELETE+INSERT，
    `ingested_at` 前移——F5 残余的真实路径）、再次判 stale，第二次补扫就会用 F9_S1 重算，
    历史日概念维被静默改写（复评实测 600002 concept 0→14）。稳定锚点下两次补扫都选
    F9_S0：`scored_at_before` 只作报告字段，重复补扫幂等。
    """
    await _cleanup_second_scan()
    try:
        async with session_scope() as session:
            # -- 首评日 F9_A 的市场事实：两只涨停票；当前成分只有 600001（与 F9_S0 一致）。
            session.add(
                md.EmotionDaily(trade_date=F9_A, zt_count=2, zb_count=0, dt_count=0, max_board=3)
            )
            for code, name, days in (("600001", "测试股A", 2), ("600002", "测试股B", 1)):
                session.add(
                    md.ZtPool(
                        code=code,
                        trade_date=F9_A,
                        name=name,
                        limit_days=days,
                        first_limit_time=datetime(1999, 6, 1, 1, 31, tzinfo=UTC),
                        seal_amount=Decimal("200000000.00"),
                        seal_ratio=Decimal("0.0600"),
                        float_cap=Decimal("5000000000.00"),
                        break_count=0,
                        turnover_pct=Decimal("0.1000"),
                        sector="AI",
                    )
                )
            session.add(md.SectorMeta(board_code=BOARD_A, board_name="机器人概念", kind="concept"))
            session.add(
                md.SectorMember(
                    board_code=BOARD_A, code="600001", board_name="机器人概念",
                    ingested_at=_ts(F9_A, 7),
                )
            )
            # F9_S0：F9_A 之前的周更快照（as_of 05-28 16:00 +08），成员只有 600001。
            session.add(
                _batch_row(
                    BOARD_A, F9_S0, kind="concept", expected=1, board_name="机器人概念",
                    as_of=_cn(F9_S0, 16, 0),
                )
            )
            await session.commit()  # 先落 batch（成员明细外键指向它）
            session.add(_member_row(BOARD_A, F9_S0, "600001"))
            await session.commit()

            # 1) 首评：15:35 走当前成分（与 F9_S0 一致）。
            await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(F9_A)
            first = _concept_view(await SqlCandidateRepository(session).list(F9_A))
            assert first["600001"]["concept"] == "机器人概念"
            assert first["600002"]["concept"] is None
            assert first["600002"]["concept_dim"] == 0.0
            await _set_candidates_ingested_at(session, F9_A, _cn(F9_A, 15, 35))

            # 2) 榜晚到：F9_A 日的 primary 记录 06-02 12:46 才落库。
            await session.execute(
                text(
                    "INSERT INTO lhb_record"
                    " (trade_date, trade_id, code, name, is_primary, ingested_at)"
                    " VALUES (:d, :tid, '600001', '测试股A', true, :ts)"
                ),
                {"d": F9_A, "tid": TID + "f9a", "ts": _cn(F9_RUN1, 12, 46)},
            )
            await session.commit()

            async def _refresh(target: date, *, concept_as_of: date | None = None):
                return await RefreshCandidates(
                    SqlCandidateSource(session), SqlCandidateRepository(session)
                ).execute(target, concept_as_of=concept_as_of)

            # 3) 第一次 20:30 补扫：F9_A 判 stale → 按锚点 F9_A 15:35 选 F9_S0，概念维不变。
            run1 = await rescore_candidates_after_lhb(
                F9_RUN1, lhb=SqlLhbBackfillRepository(session), refresh=_refresh
            )
            entry1 = next(e for e in run1["days"] if e["trade_date"] == F9_A.isoformat())
            assert (entry1["scope"], entry1["outcome"], entry1["reason"]) == (
                "backfill", "refreshed", "stale",
            )
            assert _concept_view(await SqlCandidateRepository(session).list(F9_A)) == first
            # 模拟第一次补扫的写库时刻（生产的 ingested_at=now()，测试里固定到 20:30）。
            await _set_candidates_ingested_at(session, F9_A, F9_FIRST_WRITE)

            # 4) 两次补扫之间：周更归档新完整快照 F9_S1（as_of 06-02 16:00 +08，晚于 F9_A 的锚点
            #    15:35，但早于第一次补扫的写库时刻 20:30——正是旧锚点会选到它的窗口）。
            session.add(
                _batch_row(
                    BOARD_A, F9_S1, kind="concept", expected=1, board_name="机器人概念",
                    member_count=2, as_of=_cn(F9_S1, 16, 0),
                )
            )
            await session.commit()  # 先落 batch（成员明细外键指向它）
            session.add_all(
                [_member_row(BOARD_A, F9_S1, "600001"), _member_row(BOARD_A, F9_S1, "600002")]
            )
            await session.commit()

            # 5) 顺带日重放：F9_A 日 LHB 精确 DELETE+INSERT，ingested_at 前移到 06-03 09:00
            #    （`replace_lhb` 顺带日路径的真实行为，F5 残余），该日再次判 stale。
            await session.execute(
                text("DELETE FROM lhb_record WHERE trade_date = :d"), {"d": F9_A}
            )
            await session.execute(
                text(
                    "INSERT INTO lhb_record"
                    " (trade_date, trade_id, code, name, is_primary, ingested_at)"
                    " VALUES (:d, :tid, '600001', '测试股A', true, :ts)"
                ),
                {"d": F9_A, "tid": TID + "f9b", "ts": F9_REPLAY_AT},
            )
            await session.commit()

            # 6) 第二次 20:30 补扫：仍 stale，但稳定锚点必须仍选 F9_S0。
            run2 = await rescore_candidates_after_lhb(
                F9_RUN2, lhb=SqlLhbBackfillRepository(session), refresh=_refresh
            )
            entry2 = next(e for e in run2["days"] if e["trade_date"] == F9_A.isoformat())
            assert (entry2["scope"], entry2["outcome"], entry2["reason"]) == (
                "backfill", "refreshed", "stale",
            )
            # 概念维与首评逐行一致——旧锚点（候选写库时刻 20:30 >= F9_S1 的 as_of 16:00）
            # 会选到 F9_S1、把 600002 的概念维从 0 改写出来，这条断言必红。
            assert _concept_view(await SqlCandidateRepository(session).list(F9_A)) == first, (
                "二次补扫锚点漂移：概念维与首评不一致（旧锚点会选到 F9_S1）"
            )
            # `scored_at_before` 保留为报告字段（触发本次重算的候选写库时刻）。
            assert entry2["scored_at_before"] == to_beijing_iso(F9_FIRST_WRITE)
            assert (
                await SqlLhbBackfillRepository(session).concept_snapshot_as_of(trade_date=F9_A)
                == F9_S0
            )

            # 7) 敏感性：若锚点漂移到 F9_S1（旧行为），概念维确实会变——证明上面断言不空转。
            await RefreshCandidates(
                SqlCandidateSource(session), SqlCandidateRepository(session)
            ).execute(F9_A, concept_as_of=F9_S1)
            drifted = _concept_view(await SqlCandidateRepository(session).list(F9_A))
            assert drifted["600002"]["concept_zt"] == 2
            assert drifted["600002"]["concept_dim"] > 0.0
            assert drifted != first
    finally:
        await _cleanup_second_scan()
