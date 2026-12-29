"""`replace_lhb`（raw 明细层）的删除面：目标日整日替换，顺带日只按主键精确替换。

龙虎榜正常链路一天一同步，「先按日整删、再整批插入」是对的——整日删能带走上游已下榜的旧行。
但当上游订正或重试把**另一个交易日**的明细混进同一批时，同一个 `DELETE ... WHERE trade_date
IN (本批全部日期)` 会连带删掉那个日子**库里既有、不在本批**的其余榜单行：数据静默变少，
要等下一次完整同步才补回来。P8 把 raw 层收窄到与派生层一致（`replace_lhb_derived` 只重写
完整覆盖的目标日，见 `docs/roadmap.md` 三·六、`docs/collection-schedule.md`）。

P8 复审补的守卫：批次里**没有任何目标日（`trade_date` 参数）的明细**时，目标日不能被
整日删空——那不是「本批完整覆盖了目标日」，而是输入异常（上游混源 / 重试 / 调用方传错
日期）。正常生产链路不会触发：东财适配器按 `TRADE_DATE='目标日'` 单日取数、每条明细都按
请求日盖章，所以这是对上游异常与未来调用方的防护，不是既有故障。

「到底删了什么」只有落到真库才看得出来：假 session 记不住「库里原本有、本批没有」的行，
所以这里用真 `AsyncSession` + 2099 年探针日期（与真实行情永不撞日），用例结束清理。

item 82（F5 残余）补的一层：顺带日不再「按主键精确 DELETE + INSERT」，而是记录段纯
upsert、席位段只删「本批没有的 (side, rank)」。同内容重放不得推进 `ingested_at`（它是
`lhb_primary_published_at` 的发布时刻，被重放推后会让已纳入的历史日再次判 stale），
内容真的变化才前进；席位增删只动变化的行。以下四条真库用例锁这组语义。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.marketdata.domain.models import LhbDetail, LhbSeat
from app.marketdata.infrastructure import models as orm
from app.marketdata.infrastructure.sync_repository import SqlSyncRepository
from app.shared.infra.db import session_scope

LOOP_SCOPE = "session"

TARGET = date(2099, 1, 6)  # 本批「完整覆盖」的目标交易日
STRAY = date(2099, 1, 7)  # 上游混进来的顺带交易日
CODE = "600000"
PROBE_DAYS = (TARGET, STRAY)
NOW = datetime(2099, 1, 6, 17, 0, tzinfo=UTC)
LATER = datetime(2099, 1, 7, 9, 0, tzinfo=UTC)  # 重放批次的更晚入库时刻
LATER2 = datetime(2099, 1, 8, 9, 0, tzinfo=UTC)  # 内容变化批次的更晚入库时刻


def _seat(name: str, *, side: str = "buy") -> LhbSeat:
    return LhbSeat(
        name=name, side=side, buy=Decimal(100), sell=Decimal(0), net=Decimal(100)
    )


def _detail(
    trade_id: str,
    *,
    day: date = TARGET,
    name: str = "本批新行",
    seats: str | tuple[str, ...] = "",
    seats_sell: tuple[str, ...] = (),
) -> LhbDetail:
    seat_names = (seats,) if isinstance(seats, str) and seats else tuple(seats)
    return LhbDetail(
        code=CODE,
        name=name,
        trade_date=day,
        close_price=Decimal("10.00"),
        change_pct=Decimal("0.0500"),
        turnover_rate=Decimal("0.0100"),
        accum_amount=Decimal(1000000),
        net_buy=Decimal(0),
        buy_inst=Decimal(0),
        sell_inst=Decimal(0),
        reason="测试原因",
        as_of=NOW,
        ingested_at=NOW,
        trade_id=trade_id,
        seats_buy=tuple(_seat(seat_name) for seat_name in seat_names),
        seats_sell=tuple(_seat(seat_name, side="sell") for seat_name in seats_sell),
    )


def _row(day: date, trade_id: str, name: str) -> orm.LhbRecord:
    """库里预置的一条既有榜单行（`name` 用来区分「本批写的」与「库里原本就有的」）。"""
    return orm.LhbRecord(
        trade_date=day, trade_id=trade_id, code=CODE, name=name, ingested_at=NOW
    )


def _seat_row(day: date, trade_id: str, rank: int, name: str) -> orm.LhbSeat:
    return orm.LhbSeat(
        trade_date=day,
        trade_id=trade_id,
        side="buy",
        rank=rank,
        code=CODE,
        seat_name=name,
        seat_type="normal",
        buy=Decimal(1),
        sell=Decimal(0),
        net=Decimal(1),
        ingested_at=NOW,
    )


async def _require_db() -> None:
    """连不上真库就 skip（与 `test_sector_members_db.py` 同款）。

    必须在用例内探测，不能在模块导入时探测：全局 async engine 把连接池绑在第一次用它
    的事件循环上（见 `tests/conftest.py` 的 LOOP_SCOPE 注释），导入期另起一个 loop 跑
    探测会让后面的 session 级用例拿到「别的循环」的连接。
    """
    try:
        async with session_scope() as session:
            await session.execute(select(1))
    except Exception as exc:  # noqa: BLE001 - 连不上库整个用例 skip
        pytest.skip(f"删除面要落到真库才看得出（backend/.env 的 DATABASE_URL）：{exc}")


async def _seed(*rows) -> None:
    async with session_scope() as session:
        session.add_all(list(rows))
        await session.commit()


async def _cleanup() -> None:
    for model in (orm.LhbRecord, orm.LhbSeat):
        async with session_scope() as session:
            await session.execute(delete(model).where(model.trade_date.in_(PROBE_DAYS)))
            await session.commit()


async def _snapshot() -> tuple[dict, dict]:
    """探针日期在库内的榜单行与席位行快照。

    键都按各自主键：`(trade_date, trade_id) -> name` 与
    `(trade_date, trade_id, side, rank) -> 席位名`（席位主键含 `side`，别漏）。
    """
    async with session_scope() as session:
        records = (
            (
                await session.execute(
                    select(orm.LhbRecord.trade_date, orm.LhbRecord.trade_id, orm.LhbRecord.name).where(
                        orm.LhbRecord.trade_date.in_(PROBE_DAYS)
                    )
                )
            )
            .all()
        )
        seats = (
            (
                await session.execute(
                    select(
                        orm.LhbSeat.trade_date,
                        orm.LhbSeat.trade_id,
                        orm.LhbSeat.side,
                        orm.LhbSeat.rank,
                        orm.LhbSeat.seat_name,
                    ).where(orm.LhbSeat.trade_date.in_(PROBE_DAYS))
                )
            )
            .all()
        )
    return (
        {(day, tid): name for day, tid, name in records},
        {(day, tid, side, rank): name for day, tid, side, rank, name in seats},
    )


async def _replace(
    details, target: date = TARGET, *, ingested_at: datetime = NOW
) -> tuple[int, int]:
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        written = await repo.replace_lhb(target, details, ingested_at=ingested_at)
        await repo.commit()
    return written


async def _replace_with_source(
    details,
    source: str,
    *,
    target: date = TARGET,
    ingested_at: datetime = NOW,
) -> tuple[int, int]:
    async with session_scope() as session:
        repo = SqlSyncRepository(session)
        written = await repo.replace_lhb(
            target, details, ingested_at=ingested_at, source=source
        )
        await repo.commit()
    return written


async def _ingested() -> tuple[dict, dict]:
    """探针日期的 `ingested_at` 快照，键与 `_snapshot` 同各自表主键。"""
    async with session_scope() as session:
        records = (
            await session.execute(
                select(
                    orm.LhbRecord.trade_date,
                    orm.LhbRecord.trade_id,
                    orm.LhbRecord.ingested_at,
                ).where(orm.LhbRecord.trade_date.in_(PROBE_DAYS))
            )
        ).all()
        seats = (
            await session.execute(
                select(
                    orm.LhbSeat.trade_date,
                    orm.LhbSeat.trade_id,
                    orm.LhbSeat.side,
                    orm.LhbSeat.rank,
                    orm.LhbSeat.ingested_at,
                ).where(orm.LhbSeat.trade_date.in_(PROBE_DAYS))
            )
        ).all()
    return (
        {(day, tid): ts for day, tid, ts in records},
        {(day, tid, side, rank): ts for day, tid, side, rank, ts in seats},
    )


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_mixed_batch_keeps_stray_day_rows_outside_the_batch():
    """混合日期批次：顺带日**不在本批**的既有行必须留下（P8 核心断言）。

    故障注入点：`replace_lhb` 原来的 `DELETE ... WHERE trade_date IN (本批全部交易日)`
    把顺带日整日删掉 —— 旧实现在「`(STRAY, "S2")` 仍在库里」这条断言上红，
    并且连带丢掉的 `S2` 的席位行也会让座位断言红。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _row(TARGET, "A1", "目标日旧行"),
            _row(TARGET, "A2", "目标日仅库内"),  # 目标日整日刷新 → 应被删
            _row(STRAY, "S1", "顺带日旧行"),
            _row(STRAY, "S2", "顺带日仅库内"),  # ← 关键：不在本批，必须活下来
            _seat_row(TARGET, "A1", 1, "目标日旧席位"),
            _seat_row(TARGET, "A2", 1, "目标日仅库内席位"),
            _seat_row(STRAY, "S1", 1, "顺带日旧席位"),
            _seat_row(STRAY, "S1", 2, "顺带日旧席位2"),
            _seat_row(STRAY, "S2", 1, "顺带日仅库内席位"),
        )

        await _replace(
            [
                _detail("A1", name="目标日新行", seats="目标日新席位"),
                _detail("S1", day=STRAY, name="顺带日新行", seats="顺带日新席位"),
            ]
        )

        records, seats = await _snapshot()
        assert records == {
            (TARGET, "A1"): "目标日新行",
            (STRAY, "S1"): "顺带日新行",
            (STRAY, "S2"): "顺带日仅库内",
        }
        # 目标日整日替换（A2 及其席位被带走）；顺带日只按本批出现的 (trade_date, trade_id)
        # 精确替换：S1 的两条旧席位收成一条新的，S2 的席位一行都不动。
        assert seats == {
            (TARGET, "A1", "buy", 1): "目标日新席位",
            (STRAY, "S1", "buy", 1): "顺带日新席位",
            (STRAY, "S2", "buy", 1): "顺带日仅库内席位",
        }
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_single_day_batch_still_whole_day_replaces_target():
    """单日正常路径语义不变：目标日仍整日删再插，本批没有的旧行要被删掉。

    防「修过头」的反向断言——若把收窄做成「一律按主键精确删」，`A2`（上游已下榜的旧行）
    会永远留在库里，本断言即红。旧实现同样通过：这条锁的是既有语义，不是新行为。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _row(TARGET, "A1", "目标日旧行"),
            _row(TARGET, "A2", "目标日仅库内"),
            _seat_row(TARGET, "A2", 1, "目标日仅库内席位"),
        )

        written = await _replace([_detail("A1", name="目标日新行")])

        records, seats = await _snapshot()
        assert records == {(TARGET, "A1"): "目标日新行"}
        assert seats == {}
        assert written == (1, 0)
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_all_stray_batch_keeps_target_day_rows_and_logs_no_target_rows(
    caplog: pytest.LogCaptureFixture,
):
    """边界：本批明细全是顺带日期 → 目标日**不**被整日删空（P2 守卫）。

    目标日的行只可能来自调用方声明的「本批完整覆盖」；批次里一条目标日明细都没有，
    说明输入异常（上游混源 / 重试 / 传错日期），整日删会把目标日清空且没有任何一行补
    回来。守卫跳过整日删并记 `no_target_rows`；顺带日仍按本批主键精确替换，本批外的
    `S3` 留下。

    故障注入点：守卫之前（P8 收窄后）的实现无条件整日 DELETE 目标日——`A1` 与其席位
    在本用例上红，且没有 `no_target_rows` 日志。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _row(TARGET, "A1", "目标日旧行"),
            _seat_row(TARGET, "A1", 1, "目标日旧席位"),
            _row(STRAY, "S1", "顺带日旧行"),
            _row(STRAY, "S3", "顺带日仅库内"),
            _seat_row(STRAY, "S3", 1, "顺带日仅库内席位"),
        )

        with caplog.at_level(logging.WARNING):
            await _replace([_detail("S1", day=STRAY, name="顺带日新行")], target=TARGET)

        records, seats = await _snapshot()
        assert records == {
            (TARGET, "A1"): "目标日旧行",  # ← 守卫：目标日既有行必须留下
            (STRAY, "S1"): "顺带日新行",
            (STRAY, "S3"): "顺带日仅库内",
        }
        assert seats == {
            (TARGET, "A1", "buy", 1): "目标日旧席位",
            (STRAY, "S3", "buy", 1): "顺带日仅库内席位",
        }
        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any(
            "no_target_rows" in message and TARGET.isoformat() in message
            for message in messages
        ), f"未找到点名目标日与 no_target_rows 的 warning，实际日志：{messages}"
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_empty_batch_touches_nothing():
    """边界：空批次一句 DELETE 都不发（P2 守卫：没有目标日明细就不整日删）。

    空批次在生产链路不可达（`SyncLhb` 无明细时提前返回 missing）；这里锁的是守卫
    语义——宁可保留旧行，也不凭「空输入」推断「该日应清空」。
    故障注入点：守卫之前的实现会整日删掉目标日的 `A1`（基线红）。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(_row(TARGET, "A1", "目标日旧行"), _row(STRAY, "S1", "顺带日旧行"))

        written = await _replace([])

        records, seats = await _snapshot()
        assert records == {(TARGET, "A1"): "目标日旧行", (STRAY, "S1"): "顺带日旧行"}
        assert seats == {}
        assert written == (0, 0)
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_segment_on_conflict_updates_existing_same_pk_row():
    """顺带日写入段在真库上把同主键旧行更新掉（`ON CONFLICT DO UPDATE` 的真实语义）。

    正常路径先按 `(trade_date, trade_id)` 精确删再写，单线程下永远造不出冲突；冲突
    只在并发写同一主键时出现。这里绕过删除段，直接调用仓储的写入段
    （`_write_lhb_rows`，`replace_lhb` 专用的分块写入口，带事务身份断言）：预置同
    主键旧行后写新值，断言「只有一行、字段被本批覆盖」，而不是报错或留下重复。

    补强型用例：P8 之前的顺带日段是普通 INSERT，同一场景会抛
    `UniqueViolationError`；旧实现没有 `conflict_columns` 参数，无法让这条用例直接
    在旧代码上跑，故不声称「旧实现红」。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(_row(STRAY, "S1", "顺带日旧行"))

        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await session.execute(select(1))  # 先 autobegin，让写入段拿到可比的事务身份
            await repo._write_lhb_rows(
                orm.LhbRecord,
                [
                    {
                        "trade_date": STRAY,
                        "trade_id": "S1",
                        "code": CODE,
                        "name": "顺带日新行",
                        "ingested_at": NOW,
                    }
                ],
                transaction=repo._transaction_token(),
                conflict_columns=("trade_date", "trade_id"),
            )
            await session.commit()

        records, _ = await _snapshot()
        assert records == {(STRAY, "S1"): "顺带日新行"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_on_conflict_does_not_advance_ingested_at_for_identical_content():
    """F5：重放同内容撞主键 → 业务列与 ingested_at 都不动；内容变化才更新并推进。

    「发布时刻」= primary 行的 max(ingested_at)。若重放同批数据把 ingested_at 推进，
    已纳入过的历史日会被 20:30 补扫再次判成 stale、整行重写（P3-3 的放大器）。
    `lhb_record` 与 `lhb_seat` 共用 `_write_lhb_rows`，两表都要成立；冲突只会在并发写
    同一主键（或调用方绕过删除段）时出现，所以这里与上一条用例一样直接打写入段。
    修复前：第二次写入把 ingested_at 覆盖成 SECOND（红）；修复后：条件不成立不更新。
    """
    await _require_db()
    await _cleanup()
    first = datetime(2099, 1, 6, 17, 0, tzinfo=UTC)
    second = datetime(2099, 1, 7, 9, 0, tzinfo=UTC)

    async def write(
        ingested_at: datetime, *, name: str = "同批内容", seat_name: str = "同席位"
    ) -> None:
        async with session_scope() as session:
            repo = SqlSyncRepository(session)
            await session.execute(select(1))  # 先 autobegin，让写入段拿到可比的事务身份
            transaction = repo._transaction_token()
            await repo._write_lhb_rows(
                orm.LhbRecord,
                [
                    {
                        "trade_date": STRAY,
                        "trade_id": "S1",
                        "code": CODE,
                        "name": name,
                        "ingested_at": ingested_at,
                    }
                ],
                transaction=transaction,
                conflict_columns=("trade_date", "trade_id"),
            )
            await repo._write_lhb_rows(
                orm.LhbSeat,
                [
                    {
                        "trade_date": STRAY,
                        "trade_id": "S1",
                        "side": "buy",
                        "rank": 1,
                        "code": CODE,
                        "seat_name": seat_name,
                        "seat_type": "normal",
                        "buy": Decimal(1),
                        "sell": Decimal(0),
                        "net": Decimal(1),
                        "ingested_at": ingested_at,
                    }
                ],
                transaction=transaction,
                conflict_columns=("trade_date", "trade_id", "side", "rank"),
            )
            await session.commit()

    async def ingested() -> tuple[datetime | None, datetime | None]:
        async with session_scope() as session:
            record_ts = await session.scalar(
                select(orm.LhbRecord.ingested_at).where(
                    orm.LhbRecord.trade_date == STRAY, orm.LhbRecord.trade_id == "S1"
                )
            )
            seat_ts = await session.scalar(
                select(orm.LhbSeat.ingested_at).where(
                    orm.LhbSeat.trade_date == STRAY,
                    orm.LhbSeat.trade_id == "S1",
                    orm.LhbSeat.side == "buy",
                    orm.LhbSeat.rank == 1,
                )
            )
        return record_ts, seat_ts

    try:
        await write(first)
        assert await ingested() == (first, first)

        # 重放同内容 + 更晚 ingested_at：发布时刻不得推进（两表都要成立）。
        await write(second)
        assert await ingested() == (first, first), "重放同内容推进了 ingested_at（发布时刻前移）"

        # 改一个业务列再写：更新生效且 ingested_at 推进。
        await write(second, name="内容变了", seat_name="席位变了")
        assert await ingested() == (second, second)
        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "内容变了"}
        assert seats == {(STRAY, "S1", "buy", 1): "席位变了"}
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_mixed_batch_with_duplicate_keys_keeps_stray_outside_rows():
    """目标日 + 顺带日混合且批内**重复主键**：目标日整日替换、顺带日仍只精确替换本批键。

    P8/P9 组合锁：重复键先整体去重（保留第一条）再分「目标日整日删 + 顺带日精确删」，
    两层删除面不因批内重复而扩大。旧实现（P8 前）按本批全部日期整日 DELETE，顺带日
    `S2` 与其席位会被带走 → 红；去重前的实现还会在分块 INSERT 上撞主键。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(
            _row(TARGET, "A1", "目标日旧行"),
            _row(TARGET, "A2", "目标日仅库内"),
            _row(STRAY, "S1", "顺带日旧行"),
            _row(STRAY, "S2", "顺带日仅库内"),
            _seat_row(TARGET, "A2", 1, "目标日仅库内席位"),
            _seat_row(STRAY, "S2", 1, "顺带日仅库内席位"),
        )

        written = await _replace(
            [
                _detail("A1", name="目标日新行"),
                _detail("A1", name="目标日重复行"),  # 同批重复主键：去重保留第一条
                _detail("S1", day=STRAY, name="顺带日新行"),
                _detail("S1", day=STRAY, name="顺带日重复行"),
            ]
        )

        records, seats = await _snapshot()
        assert records == {
            (TARGET, "A1"): "目标日新行",
            (STRAY, "S1"): "顺带日新行",
            (STRAY, "S2"): "顺带日仅库内",
        }
        assert seats == {(STRAY, "S2", "buy", 1): "顺带日仅库内席位"}
        assert written == (2, 0)  # 去重后：目标日 1 条 + 顺带日 1 条、无席位
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_cross_chunk_duplicate_keys_are_deduped_before_chunked_write():
    """>1000 行（跨分块）重复主键：整体去重后再分块写，不撞主键、保留第一条。

    目标日段是普通 INSERT（刚整日删空，无需 ON CONFLICT）；若去重发生在分块之后，
    第 2 块里与第 1 块同键的行会抛 `UniqueViolationError`，整批失败。这里让重复键
    **跨块**（第 0 行与第 1000 行同键）并再补一条同块重复，断言写入 1200 行、值取首条。

    锁行为（非本片回归）：去重早于分块是既有实现（issue #241），P8/P9 之前也绿；
    去重引入前的实现会红。
    """
    await _require_db()
    await _cleanup()
    try:
        unique = 1200  # > _CHUNK(1000)：目标日写入至少跨两块
        details = [_detail(f"T{index:04d}", name="首写") for index in range(unique)]
        details.insert(1000, _detail("T0000", name="跨块重复"))  # 与第 1 块首行同键
        details.append(_detail("T0001", name="同块重复"))

        written = await _replace(details)

        assert written == (unique, 0)  # 去重后 1200 条、无席位
        async with session_scope() as session:
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(orm.LhbRecord)
                    .where(orm.LhbRecord.trade_date == TARGET)
                )
            ).scalar_one()
        assert count == unique
        records, _ = await _snapshot()
        assert records[(TARGET, "T0000")] == "首写"  # 首条胜出，不是「跨块重复」
        assert records[(TARGET, "T0001")] == "首写"
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_trade_date_is_logged_as_warning(caplog: pytest.LogCaptureFixture):
    """顺带日期必须点名（哪一天、多少条），不能静默按新口径处理。

    故障注入点：旧实现根本区分不出「目标日 / 顺带日」，也就没有这条 warning。
    """
    await _require_db()
    await _cleanup()
    try:
        await _seed(_row(STRAY, "S1", "顺带日旧行"), _row(STRAY, "S2", "顺带日旧行2"))

        with caplog.at_level(logging.WARNING):
            await _replace(
                [
                    _detail("A1", name="目标日新行"),
                    _detail("S1", day=STRAY),
                    _detail("S2", day=STRAY),
                ]
            )

        messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
        assert any(
            f"{STRAY.isoformat()}：2 条" in message for message in messages
        ), f"未找到点名顺带日期与行数的 warning，实际日志：{messages}"
    finally:
        await _cleanup()


# --------------------------------------------------------------------------- #
# item 82（F5 残余）：顺带日同内容重放不推进 ingested_at
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_same_content_replay_keeps_ingested_at():
    """顺带日同内容重放：行数 / 内容 / `ingested_at` 全部不变（item 82 真红用例）。

    故障注入点：修复前顺带日走「按主键精确 DELETE + INSERT」，重放同内容也会把
    `lhb_record` / `lhb_seat` 的 `ingested_at` 重写成本批次的 LATER——primary 行的
    `max(ingested_at)`（`lhb_primary_published_at`，发布时刻）被推后，20:30 补扫
    会把已重算过的历史日再次判 stale、白白整行重算。本用例对两表断言 NOW，修复前红。
    """
    await _require_db()
    await _cleanup()
    detail = _detail("S1", day=STRAY, name="顺带日行", seats="顺带日席位")
    try:
        first_written = await _replace([detail], ingested_at=NOW)
        records_first, seats_first = await _snapshot()
        ingested_first = await _ingested()
        assert ingested_first == (
            {(STRAY, "S1"): NOW},
            {(STRAY, "S1", "buy", 1): NOW},
        )

        second_written = await _replace([detail], ingested_at=LATER)

        assert second_written == first_written == (1, 1)
        # 行数与内容都不变。
        assert (await _snapshot()) == (records_first, seats_first)
        # 同内容重放：ingested_at 不得推进（发布时刻不前移）。
        assert await _ingested() == ingested_first, "同内容重放推进了顺带日的 ingested_at"
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_content_change_replay_updates_rows_and_advances_ingested_at():
    """顺带日内容变化重放：行被更新且 `ingested_at` 前进（stale 判定依据）。

    与同内容重放相对：业务列真的变化时发布时刻必须前移，20:30 补扫才会重评。
    修复前的「先删后插」同样满足本断言——这是防「修过头」的锁（若 upsert 的
    `IS DISTINCT FROM` 守卫写反/写成零更新，本用例红）。
    """
    await _require_db()
    await _cleanup()
    try:
        await _replace(
            [_detail("S1", day=STRAY, name="旧行", seats="旧席位")], ingested_at=NOW
        )

        await _replace(
            [_detail("S1", day=STRAY, name="新行", seats="新席位")], ingested_at=LATER
        )

        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "新行"}
        assert seats == {(STRAY, "S1", "buy", 1): "新席位"}
        assert await _ingested() == (
            {(STRAY, "S1"): LATER},
            {(STRAY, "S1", "buy", 1): LATER},
        )
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_new_seat_inserted_without_touching_existing_rows():
    """席位本批新增：新席位以本批时刻插入；既有记录 / 席位内容没变 → 时间戳不前进。

    故障注入点：修复前整键先删后插，既有的 rank1 席位（内容没变）也被重写，
    `ingested_at` 被推到 LATER——本用例在 rank1 时间戳上红。
    """
    await _require_db()
    await _cleanup()
    try:
        await _replace(
            [_detail("S1", day=STRAY, name="顺带日行", seats=("席位一",))],
            ingested_at=NOW,
        )

        written = await _replace(
            [_detail("S1", day=STRAY, name="顺带日行", seats=("席位一", "席位二"))],
            ingested_at=LATER,
        )

        assert written == (1, 2)
        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "顺带日行"}
        assert seats == {
            (STRAY, "S1", "buy", 1): "席位一",
            (STRAY, "S1", "buy", 2): "席位二",
        }
        assert await _ingested() == (
            {(STRAY, "S1"): NOW},
            {(STRAY, "S1", "buy", 1): NOW, (STRAY, "S1", "buy", 2): LATER},
        )
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_removed_seat_deleted_and_kept_rows_untouched():
    """席位本批缺失：库里 rank2 被删；rank1 内容没变 → `ingested_at` 不前进。

    故障注入点：修复前整键先删后插，rank1 也被重写、时间戳推到 LATER——本用例红。
    """
    await _require_db()
    await _cleanup()
    try:
        await _replace(
            [_detail("S1", day=STRAY, name="顺带日行", seats=("席位一", "席位二"))],
            ingested_at=NOW,
        )

        written = await _replace(
            [_detail("S1", day=STRAY, name="顺带日行", seats=("席位一",))],
            ingested_at=LATER,
        )

        assert written == (1, 1)
        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "顺带日行"}
        assert seats == {(STRAY, "S1", "buy", 1): "席位一"}
        assert await _ingested() == (
            {(STRAY, "S1"): NOW},
            {(STRAY, "S1", "buy", 1): NOW},
        )
    finally:
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_large_stray_batch_with_ten_seats_per_key_writes_all_rows():
    """大批量顺带日批次（1000+ keys × 10 席位）必须整批写入成功（评审 P1 回归）。

    修复前（item 82 首版）席位差量 DELETE 用固定 `_CHUNK=1000` 分组、每组一条
    1000×10 的 4 列 `NOT IN`：约 4.4 万绑定槽 + 宽 OR 表达式栈，真库在
    `InterfaceError: the number of query arguments cannot exceed ...` /
    `DBAPIError: stack depth limit exceeded` 上整批失败（基线「按主键删」同负载能过）。
    修复后按「绑定槽 + tuple 数量」动态反推分组大小，本用例断言 1200 条记录、
    12000 条席位跨分块全部落库、首尾行的内容与入库时刻正确。
    """
    await _require_db()
    await _cleanup()
    big_day = date(2099, 1, 8)
    total = 1200
    try:
        details = [
            _detail(
                f"S{index:04d}",
                day=big_day,
                name=f"记录{index:04d}",
                seats=tuple(f"买席位{rank}" for rank in range(1, 6)),
                seats_sell=tuple(f"卖席位{rank}" for rank in range(1, 6)),
            )
            for index in range(total)
        ]
        written = await _replace(details, ingested_at=NOW)

        assert written == (total, total * 10)
        async with session_scope() as session:
            record_count, seat_count = (
                await session.execute(
                    select(func.count()).select_from(orm.LhbRecord).where(
                        orm.LhbRecord.trade_date == big_day
                    )
                )
            ).scalar_one(), (
                await session.execute(
                    select(func.count()).select_from(orm.LhbSeat).where(
                        orm.LhbSeat.trade_date == big_day
                    )
                )
            ).scalar_one()
        assert (record_count, seat_count) == (total, total * 10)
        # 不复用 `_snapshot` / `_ingested`（它们只查 PROBE_DAYS）：直接读大负载探针日，
        # 断言跨分块的首尾行内容与入库时刻都正确。
        async with session_scope() as session:
            record_rows = {
                (tid, name, ts)
                for tid, name, ts in (
                    await session.execute(
                        select(
                            orm.LhbRecord.trade_id,
                            orm.LhbRecord.name,
                            orm.LhbRecord.ingested_at,
                        ).where(orm.LhbRecord.trade_date == big_day)
                    )
                ).all()
            }
            seat_rows = {
                (tid, side, rank, seat_name, ts)
                for tid, side, rank, seat_name, ts in (
                    await session.execute(
                        select(
                            orm.LhbSeat.trade_id,
                            orm.LhbSeat.side,
                            orm.LhbSeat.rank,
                            orm.LhbSeat.seat_name,
                            orm.LhbSeat.ingested_at,
                        ).where(orm.LhbSeat.trade_date == big_day)
                    )
                ).all()
            }
        assert ("S0000", "记录0000", NOW) in record_rows
        assert ("S1199", "记录1199", NOW) in record_rows
        assert ("S0000", "buy", 5, "买席位5", NOW) in seat_rows
        assert ("S1199", "sell", 5, "卖席位5", NOW) in seat_rows
    finally:
        async with session_scope() as session:
            for model in (orm.LhbRecord, orm.LhbSeat):
                await session.execute(
                    delete(model).where(model.trade_date == big_day)
                )
            await session.commit()
        await _cleanup()


@pytest.mark.asyncio(loop_scope=LOOP_SCOPE)
async def test_stray_day_source_change_with_identical_content_keeps_ingested_at():
    """同内容、不同 source 重放不推进 `ingested_at`（评审 P3-1 取舍锁）。

    `source` 是来源标记、不是业务内容：评分只读 primary 记录，不读 source，换源不
    代表数据变了。若让它参与「业务列 `IS DISTINCT FROM`」判等，同内容换源也会推进
    发布时刻、触发一次无意义重算。本用例锁：时间戳不动、内容不动、既有行的
    `source` 保持首次写入值；内容真的变化时 source 仍随整行刷新（后两段断言）。
    """
    await _require_db()
    await _cleanup()
    detail = _detail("S1", day=STRAY, name="顺带日行", seats="顺带日席位")
    try:
        await _replace_with_source([detail], "eastmoney", ingested_at=NOW)
        assert await _ingested() == (
            {(STRAY, "S1"): NOW},
            {(STRAY, "S1", "buy", 1): NOW},
        )

        # 仅换源、内容不变：不更新行、不推进发布时刻。
        await _replace_with_source([detail], "sina", ingested_at=LATER)

        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "顺带日行"}
        assert seats == {(STRAY, "S1", "buy", 1): "顺带日席位"}
        assert await _ingested() == (
            {(STRAY, "S1"): NOW},
            {(STRAY, "S1", "buy", 1): NOW},
        )

        async def sources() -> tuple[str | None, str | None]:
            async with session_scope() as session:
                record_source = await session.scalar(
                    select(orm.LhbRecord.source).where(
                        orm.LhbRecord.trade_date == STRAY,
                        orm.LhbRecord.trade_id == "S1",
                    )
                )
                seat_source = await session.scalar(
                    select(orm.LhbSeat.source).where(
                        orm.LhbSeat.trade_date == STRAY,
                        orm.LhbSeat.trade_id == "S1",
                        orm.LhbSeat.side == "buy",
                        orm.LhbSeat.rank == 1,
                    )
                )
            return record_source, seat_source

        # 既有行的 source 保持首次写入值（来源变更本身不刷新行）。
        assert await sources() == ("eastmoney", "eastmoney")

        # 内容真的变化：整行（含 source）刷新，ingested_at 前进。
        await _replace_with_source(
            [_detail("S1", day=STRAY, name="新行", seats="新席位")],
            "tencent",
            ingested_at=LATER2,
        )
        records, seats = await _snapshot()
        assert records == {(STRAY, "S1"): "新行"}
        assert seats == {(STRAY, "S1", "buy", 1): "新席位"}
        assert await _ingested() == (
            {(STRAY, "S1"): LATER2},
            {(STRAY, "S1", "buy", 1): LATER2},
        )
        assert await sources() == ("tencent", "tencent")
    finally:
        await _cleanup()
