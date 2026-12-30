"""落库用例单测（假端口 + 假仓储，不连库）。"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.dialects import postgresql

from app.marketdata.application.sync import SyncSectorFlowHistory, SyncSectorMembers
from app.marketdata.domain.models import (
    SectorFlowPoint,
    SectorMember,
    StockThemeRow,
)
from app.shared.kernel.errors import DataUnavailable


class _Result:
    def __init__(self, rowcount: int = 1) -> None:
        self.rowcount = rowcount


class _SnapPort:
    def __init__(self, *, flow=None, members=None, fail_boards=()):
        self._flow = flow or []
        self._members = members or []
        self._fail = set(fail_boards)

    async def get_sector_flow_history(self, code, days=90):
        if code in self._fail:
            raise DataUnavailable(f"{code} boom")
        return self._flow

    async def get_sector_members(self, code):
        if code in self._fail:
            raise DataUnavailable(f"{code} boom")
        return self._members


class _Repo:
    def __init__(self, codes, latest=None):
        self._codes = codes
        self.latest = latest or {}
        self.flows: dict[str, int] = {}
        self.members: dict[str, list[str]] = {}
        self.commits = 0

    async def list_sector_codes(self, kind=None):
        return list(self._codes)

    async def list_sector_flow_latest(self):
        return dict(self.latest)

    async def upsert_sector_flow(self, board_code, points, *, ingested_at):
        self.flows[board_code] = len(points)
        return len(points)

    async def replace_sector_members(self, board_code, board_name, codes, *, ingested_at, source=None):
        self.members[board_code] = list(codes)
        return len(codes)

    async def commit(self):
        self.commits += 1


def _point(day: date) -> SectorFlowPoint:
    return SectorFlowPoint(
        trade_date=day,
        main_net=1,
        main_pct=0.01,
        small_net=0,
        mid_net=0,
        big_net=0,
        super_net=0,
        close=1,
        change_pct=0.01,
    )


@pytest.mark.asyncio
async def test_sector_flow_history_backfills_listed_boards():
    repo = _Repo(["BK0475", "BK0816"])
    port = _SnapPort(flow=[_point(date(2026, 11, 18)), _point(date(2026, 11, 19))])
    result = await SyncSectorFlowHistory(port, repo).execute()
    assert result.fact["boards"] == 2
    assert result.fact["rows"] == 4
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_sector_flow_history_skips_boards_already_current():
    repo = _Repo(
        ["BK0475", "BK0816"],
        latest={"BK0475": date(2026, 11, 20), "BK0816": date(2026, 11, 19)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 20))
    assert result.fact["skipped"] == 1
    assert list(repo.flows) == ["BK0816"]


@pytest.mark.asyncio
async def test_sector_flow_history_all_current_makes_no_requests():
    repo = _Repo(
        ["BK0475"],
        latest={"BK0475": date(2026, 11, 20)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 20))
    assert result.fact["rows"] == 0
    assert result.fact["skipped"] == 1
    assert repo.flows == {}


@pytest.mark.asyncio
async def test_sector_flow_history_is_stale_against_target_date_not_local_max():
    """全库停在 11-20 时，11-23 必须重新采集——本地最大日期不能当「已最新」的基准。

    回归的是 2026-11-23 线上现象：所有板块本地最新都停在 11-20，旧逻辑取
    `max(latest)` 得到 11-20，把 1050 个板块全判成「已回填到最新」永久跳过，
    任务每天记 ok、页面永远 11-20。
    """
    repo = _Repo(
        ["BK0475", "BK0816"],
        latest={"BK0475": date(2026, 11, 20), "BK0816": date(2026, 11, 20)},
    )
    port = _SnapPort(flow=[_point(date(2026, 11, 20)), _point(date(2026, 11, 23))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 23))
    assert result.fact["skipped"] == 0
    assert result.fact["trade_date"] == "2026-11-23"
    assert sorted(repo.flows) == ["BK0475", "BK0816"]


@pytest.mark.asyncio
async def test_sector_flow_history_weekend_target_falls_back_to_friday():
    """周末手动触发不发请求：目标交易日回退到周五，本地已到周五即全部跳过。"""
    repo = _Repo(["BK0475"], latest={"BK0475": date(2026, 11, 20)})
    port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 21))
    assert result.fact["trade_date"] == "2026-11-20"
    assert result.fact["skipped"] == 1
    assert repo.flows == {}


@pytest.mark.asyncio
async def test_sector_flow_history_partial_failure_is_recognized_as_open_round():
    """F7（C 路线评审）：部分板块失败必须回「调度器可识别」形态，不能静默 ok。

    判据用调度器自己的 `_needs_another_round`（budget 形态：stopped=="budget" 且
    inserted>0），保证用例与调度器两边口径锁死：有落库进展的部分失败 → 续跑；
    全成功/全部已回填 → 当天记 done。
    """
    from app.system.application.scheduler import _needs_another_round

    repo = _Repo(["BK0475", "BK0816"])
    port = _SnapPort(flow=[_point(date(2026, 11, 20))], fail_boards={"BK0816"})
    result = await SyncSectorFlowHistory(port, repo).execute(trade_date=date(2026, 11, 20))
    assert result.fact["gap_count"] == 1
    assert result.fact["inserted"] == 1
    assert result.fact["stopped"] == "budget"
    assert _needs_another_round(result.fact) is True

    ok_repo = _Repo(["BK0475", "BK0816"])
    ok_port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    ok_result = await SyncSectorFlowHistory(ok_port, ok_repo).execute(trade_date=date(2026, 11, 20))
    assert ok_result.fact["stopped"] is None
    assert _needs_another_round(ok_result.fact) is False

    done_repo = _Repo(["BK0475"], latest={"BK0475": date(2026, 11, 20)})
    done_port = _SnapPort(flow=[_point(date(2026, 11, 20))])
    done_result = await SyncSectorFlowHistory(done_port, done_repo).execute(
        trade_date=date(2026, 11, 20)
    )
    assert _needs_another_round(done_result.fact) is False


@pytest.mark.asyncio
async def test_sector_flow_history_reports_gap_when_all_fail():
    """补单#2（P1）：首轮全失败返回 fact+gap 并存的 fetch_failed 形态。

    旧形态 `missing()`（fact=None）让调度器解包后仍判「本轮干完」→ `_done` 照写、
    当天不再补。新形态 fact 带 `skipped="fetch_failed"`（可续跑）与 gap 文案（
    `ToolResult.ok = gap is None` 不变 → sync_runner 零写轮守卫继续记结构化缺口行）。
    收敛由作业时窗（15:40–17:00, every=300）保证，见 test_scheduler 窗口用例。
    """
    from app.system.application.scheduler import _needs_another_round

    repo = _Repo(["BK0475"])
    port = _SnapPort(fail_boards={"BK0475"})
    result = await SyncSectorFlowHistory(port, repo).execute()
    assert not result.ok  # gap 非空仍是不 ok（零写轮缺口行判定依赖）
    assert result.fact is not None
    assert result.fact["skipped"] == "fetch_failed"
    assert result.fact["gap_count"] == 1
    assert "BK0475" in result.gap
    assert repo.commits == 0
    assert _needs_another_round(result.fact) is True


@pytest.mark.asyncio
async def test_sector_flow_history_partial_failure_keeps_written_rows_and_marks_retry():
    repo = _Repo(["BK0001", "BK0002"])
    port = _SnapPort(
        flow=[_point(date(2026, 11, 20))], fail_boards={"BK0002"}
    )
    result = await SyncSectorFlowHistory(port, repo).execute(
        trade_date=date(2026, 11, 20), concurrency=1, pause_seconds=0
    )
    assert result.ok
    assert result.fact["rows"] == 1
    assert "BK0002" in result.fact["gaps"][0]
    assert result.fact["stopped"] == "budget"  # 枚举形续跑态（develop bool 形已合一）
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_sector_flow_history_transient_errors_do_not_abort_whole_run():
    """零星失败夹在成功之间时不算连续失败，整轮应跑完（连续失败才中止）。"""
    repo = _Repo(["BK0001", "BK0002", "BK0003", "BK0004"])
    port = _SnapPort(
        flow=[_point(date(2026, 11, 20))],
        fail_boards={"BK0001", "BK0003"},
    )
    result = await SyncSectorFlowHistory(port, repo).execute(
        trade_date=date(2026, 11, 20),
        concurrency=1,
        pause_seconds=0,
        max_errors=2,
    )
    assert result.ok
    assert result.fact["rows"] == 2
    assert result.fact["gap_count"] == 2
    assert set(repo.flows) == {"BK0002", "BK0004"}
    assert result.fact["stopped"] == "budget"  # 有缺口，调度器下一 tick 续跑


@pytest.mark.asyncio
async def test_sector_flow_history_consecutive_failures_abort_early():
    repo = _Repo(["BK0001", "BK0002", "BK0003", "BK0004"])
    port = _SnapPort(
        flow=[_point(date(2026, 11, 20))],
        fail_boards={"BK0001", "BK0002"},
    )
    result = await SyncSectorFlowHistory(port, repo).execute(
        trade_date=date(2026, 11, 20),
        concurrency=1,
        pause_seconds=0,
        max_errors=2,
    )
    assert not result.ok  # 全失败轮：gap 非空，fact 带 fetch_failed 形态（不再是 missing）
    assert result.fact is not None
    assert result.fact["skipped"] == "fetch_failed"
    assert result.fact["rows"] == 0
    assert repo.flows == {}  # 连续失败达阈值即中止：BK0003/BK0004 没被再取
    assert "BK0001" in result.gap and "BK0002" in result.gap
    assert repo.commits == 0


@pytest.mark.asyncio
async def test_sector_members_replaces_codes():
    repo = _Repo(["BK0475"])
    port = _SnapPort(
        members=[
            SectorMember(
                sector_code="BK0475", code="600000", name="浦发银行", price=10, change_pct=0.01, amount=1, turnover_pct=0.01
            ),
            SectorMember(
                sector_code="BK0475", code="600036", name="招商银行", price=20, change_pct=0.01, amount=1, turnover_pct=0.01
            ),
        ]
    )
    result = await SyncSectorMembers(port, repo).execute()
    assert result.fact["rows"] == 2
    assert repo.members["BK0475"] == ["600000", "600036"]


class _ThemePort:
    async def get_stock_themes(self, codes, concurrency=4):
        return {"600000": StockThemeRow(code="600000", name="浦发银行", themes=("银行",))}


class _ThemeRepo:
    def __init__(self):
        self.rebuilt: list[date] = []
        self.commits = 0

    async def upsert_stock_themes(self, trade_date, rows, *, ingested_at):
        return len(rows)

    async def rebuild_theme_daily(self, trade_date, *, ingested_at):
        self.rebuilt.append(trade_date)
        return 7

    async def rebuild_stock_themes_from_reasons(self, trade_date, *, ingested_at):
        return 0

    async def commit(self):
        self.commits += 1


@pytest.mark.asyncio
async def test_stock_themes_rebuilds_daily_from_zt_pool_only():
    """题材榜必须按当日涨停池重算，不能拿三池并集数家数（曾出现 65 家 vs 实际 6 家）。"""
    from app.marketdata.application.sync_extras import SyncStockThemes

    repo = _ThemeRepo()
    result = await SyncStockThemes(_ThemePort(), repo).execute(
        ["600000"], trade_date=date(2026, 11, 19)
    )
    assert result.gap is None
    assert repo.rebuilt == [date(2026, 11, 19)]
    assert result.fact["themes"] == 7
    assert repo.commits == 1


@pytest.mark.asyncio
async def test_sector_members_fetches_concurrently_but_writes_serially():
    """共享 session 的安全边界：取数可并发，写库必须串行。

    `SqlSyncRepository` 与调用方共享同一个 `AsyncSession`，SQLAlchemy 不允许并发
    使用。实现是「`gather` 只跑网络请求，拿到结果后逐个 `replace_sector_members`」，
    所以断言写路径的最大并发数恒为 1（取数并发 >1 是允许的）。
    """
    import asyncio

    fetch_active = 0
    fetch_max = 0
    write_active = 0
    write_max = 0

    class _Port:
        async def get_sector_members(self, code):
            nonlocal fetch_active, fetch_max
            fetch_active += 1
            fetch_max = max(fetch_max, fetch_active)
            await asyncio.sleep(0.01)
            fetch_active -= 1
            return [SectorMember(
                sector_code=code, code="600000", name="浦发银行",
                price=1, change_pct=0.01, amount=1, turnover_pct=0.01,
            )]

    class _Repo:
        async def list_sector_codes(self, kind=None):
            return ["BK1", "BK2", "BK3"]

        async def replace_sector_members(
            self, board_code, board_name, codes, *, ingested_at, source=None
        ):
            nonlocal write_active, write_max
            write_active += 1
            write_max = max(write_max, write_active)
            await asyncio.sleep(0.01)
            write_active -= 1
            return len(codes)

        async def commit(self):
            return None

    result = await SyncSectorMembers(_Port(), _Repo()).execute(  # type: ignore[arg-type]
        board_codes=["BK1", "BK2", "BK3"]
    )

    assert result.fact["boards"] == 3
    assert write_max == 1, "同一 session 上的写必须串行"
    assert fetch_max > 1, "默认 concurrency=2，取数应并发"


# ---------------------------------------------------------------- 共享 session 的事务生命周期


def test_members_write_failure_stops_before_outer_rollback():
    """生产入口：写库抛错后，外层回滚/关闭之前，不得再有写进入 shared session。

    `SyncSectorMembers` 的写路径是 `gather` 之后的串行循环：BK1 写库抛错即中止循环，
    BK2 根本轮不到写；用例再验证 rollback/close 之后也不会有漏网写入。
    """
    import asyncio

    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    log: list[object] = []

    class _Session:
        def __init__(self) -> None:
            self.finished = False
            self._transaction: object | None = None

        def in_transaction(self) -> bool:
            return not self.finished

        def get_transaction(self):
            return None if self.finished else self._transaction

        async def rollback(self) -> None:
            log.append(("rollback",))
            self.finished = True

        async def close(self) -> None:
            log.append(("close",))
            self.finished = True

        async def execute(self, stmt):
            if not self.finished and self._transaction is None:
                self._transaction = object()  # autobegin
            if not stmt.is_delete:
                rows = stmt.compile(dialect=postgresql.dialect()).params
                board = next((v for k, v in rows.items() if k.startswith("board_code")), "")
                log.append(("write", board, self.in_transaction()))
                if board == "BK1":
                    raise RuntimeError("insert boom")
            return _Result(1)

    class _Port:
        async def get_sector_members(self, code):
            # 让两个协程都先进入取数、在信号量/写路径上排队，而不是同步跑完
            await asyncio.sleep(0)
            return [SectorMember(
                sector_code=code, code="600000", name="浦发银行",
                price=1, change_pct=0.01, amount=1, turnover_pct=0.01,
            )]

    session = _Session()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    async def _scenario() -> None:
        use_case = SyncSectorMembers(_Port(), repo)
        with pytest.raises(RuntimeError, match="insert boom"):
            await use_case.execute(board_codes=["BK1", "BK2"])
        await session.rollback()
        await session.close()
        await asyncio.sleep(0.05)  # 若有漏取消的协程，这里会给它机会去写
        log.append(("settled", session.in_transaction()))

    asyncio.run(_scenario())

    writes = [item for item in log if item[0] == "write"]
    assert writes, "前提：BK1 确实尝试过写库"
    assert all(item[1] == "BK1" for item in writes), f"BK1 失败后仍有其它板块写入：{writes}"
    rollback_at = next(i for i, item in enumerate(log) if item[0] == "rollback")
    assert [item for item in log[rollback_at + 1:] if item[0] == "write"] == [], (
        f"rollback 之后仍有写：{log[rollback_at + 1:]}"
    )
    assert all(item[2] is True for item in writes), "写入必须发生在事务仍开着的时候"
    assert log[-1] == ("settled", False)


def test_members_write_raises_when_transaction_lost_mid_write():
    """写库过程中外层事务被回滚（`in_transaction()` 变 False）：用例必须抛给调度器。

    入口不要求已有事务（新 session 首写会自动开）；守卫只拦「写到一半事务消失」，
    这层错误不能被吞成「部分成功」。
    """
    import asyncio

    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    log: list[str] = []

    class _LostSession:
        def __init__(self) -> None:
            # 调用方共享的 session 已在一个事务里（用例先读板块清单），入口身份要保留。
            self._transaction: object | None = object()

        def get_transaction(self):
            return self._transaction

        async def execute(self, stmt):
            if stmt.is_delete:
                # DELETE 之后、INSERT 之前事务消失（兄弟协程回滚了外层事务）
                self._transaction = None
                return _Result(1)
            self._transaction = object()  # pragma: no cover - 守卫必须在此之前拦下
            log.append("insert")
            raise AssertionError("事务已失效，不得再写")  # pragma: no cover

    session = _LostSession()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    class _Port:
        async def get_sector_members(self, code):
            return [SectorMember(
                sector_code=code, code="600000", name="浦发银行",
                price=1, change_pct=0.01, amount=1, turnover_pct=0.01,
            )]

    async def _scenario() -> None:
        use_case = SyncSectorMembers(_Port(), repo)  # type: ignore[arg-type]
        with pytest.raises(RuntimeError, match="外层事务被回滚"):
            await use_case.execute(board_codes=["BK1"])

    asyncio.run(_scenario())
    assert log == []


# ---------------------------------------------------------------- 共享 session 并发写（sector-flow / minute）
#
# `SyncSectorFlowHistory` / `SyncMinuteBars` 与调用方共用同一个 `AsyncSession`：
# 取数可以并发，但 `execute` 绝不能并发（SQLAlchemy 不支持），失败时兄弟任务必须在
# 外层 rollback/close 之前停下。下面两条生产入口测试各锁这两件事。


def test_sector_flow_write_failure_cancels_siblings_before_outer_rollback():
    """一个板块写库抛错：等 `execute` 抛回时，兄弟协程已取消，rollback 后不再有写。"""
    import asyncio

    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    log: list[object] = []

    class _Session:
        def __init__(self) -> None:
            self.finished = False

        def in_transaction(self) -> bool:
            return not self.finished

        async def rollback(self) -> None:
            log.append(("rollback",))
            self.finished = True

        async def close(self) -> None:
            log.append(("close",))
            self.finished = True

        async def execute(self, stmt):
            if not stmt.is_delete:
                rows = stmt.compile(dialect=postgresql.dialect()).params
                board = next((v for k, v in rows.items() if k.startswith("board_code")), "")
                log.append(("write", board, self.in_transaction()))
                if board == "BK1":
                    raise RuntimeError("insert boom")
            return _Result(1)

    class _Port:
        async def get_sector_flow_history(self, code, days=90):
            # 让两个协程都先进入取数、在写锁上排队，而不是同步跑完
            await asyncio.sleep(0.01)
            return [_point(date(2026, 11, 20))]

    session = _Session()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    async def _scenario() -> None:
        use_case = SyncSectorFlowHistory(_Port(), repo)
        with pytest.raises(RuntimeError, match="insert boom"):
            await use_case.execute(board_codes=["BK1", "BK2"], pause_seconds=0)
        await session.rollback()
        await session.close()
        await asyncio.sleep(0.05)  # 若有漏取消的协程，这里会给它机会去写
        log.append(("settled", session.in_transaction()))

    asyncio.run(_scenario())

    writes = [item for item in log if item[0] == "write"]
    assert writes, "前提：BK1 确实尝试过写库"
    assert all(item[1] == "BK1" for item in writes), f"BK1 失败后仍有其它板块写入：{writes}"
    rollback_at = next(i for i, item in enumerate(log) if item[0] == "rollback")
    assert [item for item in log[rollback_at + 1:] if item[0] == "write"] == [], (
        f"rollback 之后仍有写：{log[rollback_at + 1:]}"
    )
    assert all(item[2] is True for item in writes), "写入必须发生在事务仍开着的时候"
    assert log[-1] == ("settled", False)


@pytest.mark.asyncio
async def test_sector_flow_fetches_concurrently_but_serializes_shared_session_writes():
    """取数保持并发（performance），共享 session 上的写必须串行（安全）。"""
    import asyncio

    active_fetch = 0
    max_fetch = 0
    active_write = 0
    max_write = 0

    class _Port:
        async def get_sector_flow_history(self, code, days=90):
            nonlocal active_fetch, max_fetch
            active_fetch += 1
            max_fetch = max(max_fetch, active_fetch)
            await asyncio.sleep(0.01)
            active_fetch -= 1
            return [_point(date(2026, 11, 20))]

    class _Repo:
        async def upsert_sector_flow(self, board_code, points, *, ingested_at):
            nonlocal active_write, max_write
            active_write += 1
            max_write = max(max_write, active_write)
            await asyncio.sleep(0.01)
            active_write -= 1
            return len(points)

        async def commit(self):
            return None

    result = await SyncSectorFlowHistory(_Port(), _Repo()).execute(  # type: ignore[arg-type]
        board_codes=["BK1", "BK2", "BK3"], pause_seconds=0
    )

    assert result.fact["rows"] == 3
    assert max_fetch == 2, "取数并发上限保持 concurrency=2"
    assert max_write == 1, "同一个 AsyncSession 上不得并发 execute"


def _minute_bar():
    from datetime import datetime
    from decimal import Decimal

    from app.marketdata.domain.models import MinuteBar
    from app.shared.kernel.time import CN_TZ

    return MinuteBar(
        bar_time=datetime(2026, 11, 19, 9, 35, tzinfo=CN_TZ),
        open=Decimal("9.90"),
        high=Decimal("10.20"),
        low=Decimal("9.80"),
        close=Decimal("10.00"),
        volume=10000,
        amount=Decimal(100000),
    )


def test_minute_write_failure_cancels_siblings_before_outer_rollback():
    """分钟线同一套收尾：一只写库抛错，其余代码不得在 rollback 之后再写。"""
    import asyncio

    from app.marketdata.application.sync_extras import SyncMinuteBars
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    log: list[object] = []

    class _Session:
        def __init__(self) -> None:
            self.finished = False

        def in_transaction(self) -> bool:
            return not self.finished

        async def rollback(self) -> None:
            log.append(("rollback",))
            self.finished = True

        async def close(self) -> None:
            log.append(("close",))
            self.finished = True

        async def execute(self, stmt):
            if stmt.is_delete:
                return _Result(1)
            rows = stmt.compile(dialect=postgresql.dialect()).params
            code = next((str(v) for k, v in rows.items() if k.startswith("code")), "")
            log.append(("write", code, self.in_transaction()))
            if code == "600000":
                raise RuntimeError("insert boom")
            return _Result(1)

    class _Port:
        async def get_minute_bars(self, code, *, klt=5, count=120):
            await asyncio.sleep(0.01)
            return [_minute_bar()]

    session = _Session()
    repo = SqlSyncRepository(session)  # type: ignore[arg-type]

    async def _scenario() -> None:
        use_case = SyncMinuteBars(_Port(), repo)
        with pytest.raises(RuntimeError, match="insert boom"):
            await use_case.execute(
                ["600000", "000001", "600519"],
                trade_date=date(2026, 11, 19),
                concurrency=3,
            )
        await session.rollback()
        await session.close()
        await asyncio.sleep(0.05)
        log.append(("settled", session.in_transaction()))

    asyncio.run(_scenario())

    writes = [item for item in log if item[0] == "write"]
    assert writes, "前提：600000 确实尝试过写库"
    assert all(item[1] == "600000" for item in writes), f"失败后仍有其它代码写入：{writes}"
    rollback_at = next(i for i, item in enumerate(log) if item[0] == "rollback")
    assert [item for item in log[rollback_at + 1:] if item[0] == "write"] == [], (
        f"rollback 之后仍有写：{log[rollback_at + 1:]}"
    )
    assert log[-1] == ("settled", False)


@pytest.mark.asyncio
async def test_minute_fetches_concurrently_but_serializes_shared_session_writes():
    import asyncio

    from app.marketdata.application.sync_extras import SyncMinuteBars

    active_fetch = 0
    max_fetch = 0
    active_write = 0
    max_write = 0

    class _Port:
        async def get_minute_bars(self, code, *, klt=5, count=120):
            nonlocal active_fetch, max_fetch
            active_fetch += 1
            max_fetch = max(max_fetch, active_fetch)
            await asyncio.sleep(0.01)
            active_fetch -= 1
            return [_minute_bar()]

    class _Repo:
        async def replace_kline_minute(self, code, trade_date, bars, *, ingested_at):
            nonlocal active_write, max_write
            active_write += 1
            max_write = max(max_write, active_write)
            await asyncio.sleep(0.01)
            active_write -= 1
            return len(bars)

        async def commit(self):
            return None

    codes = ["600000", "600001", "600002", "600003", "600004", "600005"]
    result = await SyncMinuteBars(_Port(), _Repo()).execute(  # type: ignore[arg-type]
        codes, trade_date=date(2026, 11, 19), concurrency=4
    )

    assert result.fact["written"] == 6
    assert max_fetch == 4, "取数并发上限保持 concurrency=4"
    assert max_write == 1, "同一个 AsyncSession 上不得并发 execute"
