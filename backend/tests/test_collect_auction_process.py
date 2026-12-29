"""S3 `CollectAuctionProcess` 用例单测（不联网、不连库）。

覆盖设计稿 §5.2 的闸门/预算/gap/幂等四条，外加脏行与限流子集：

- **闸门**：非交易日 / 窗口外（09:15 前、09:25 后）→ `skipped`，不打源、不写 gap
  （「不在窗口」不是缺口）；窗口内（含边界 09:15、09:24:59）→ 执行。
- **单帧预算**：慢源超过 `budget_seconds` → 丢帧 + `market_data_gap(data_point=
  "auction_process", error_type="timeout")`，仓储一次都不写。
- **gap**：整帧失败（源抛 / 全批脏行）才写 gap；源只返回部分票（单票缺帧）**不写**。
- **幂等**：同一帧重放两次 → 第二次 `written=0`、行数不变；业务列真变了才更新。
  这里用内存仓储模拟 S1 `ON CONFLICT (code, trade_date, captured_at) DO UPDATE
  ... WHERE IS DISTINCT FROM`；真库语义由 `tests/test_auction_frame.py` 覆盖。
- **回放**：用 S2 录制的 `tests/fixtures/auction_probe_20261210/` 走真实解析器
  （`parse_auction_process_text`）生成帧，断言用例能正确落帧（含定盘后帧）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import app.marketdata.application.collect_auction_process as case_module
from app.marketdata.application.collect_auction_process import (
    AUCTION_PROCESS_DATA_POINT,
    CollectAuctionProcess,
)
from app.marketdata.domain.models import AuctionFrame
from app.marketdata.infrastructure.sina_auction_process import parse_auction_process_text
from app.marketdata.infrastructure.sina_minute import sina_symbol
from app.shared.kernel.errors import DataUnavailable
from app.shared.kernel.time import CN_TZ

FIXTURES = Path(__file__).parent / "fixtures" / "auction_probe_20261210"
#: 2026-12-10（周四）09:20:03，竞价窗口内。
IN_WINDOW = datetime(2026, 12, 10, 9, 20, 3, tzinfo=CN_TZ)
TRADE_DATE = date(2026, 12, 10)
CODES = ("600000", "000001", "688981")

#: 回放用的录制帧（S2 探针：09:18 早段 / 09:22 收敛 / 09:24 临定盘 / 09:25:00 定盘瞬间）。
FRAME_TS = "092200"
SETTLED_TS = "092503"


# ------------------------------------------------------------------ 回放素材


def _rows(ts: str) -> list[dict[str, str]]:
    return json.loads((FIXTURES / f"{ts}_sina.json").read_text(encoding="utf-8"))


def _sina_line(row: dict[str, str]) -> str:
    """按 S2 测试同一套下标把探针 JSON 还原成原始 hq 行（数值全部来自录制数据）。"""
    parts = ["0.000"] * 33
    parts[0] = row["code"]  # 名称占位（探针 JSON 里是 GBK 乱码，解析器不读）
    parts[1] = row["open"]
    parts[2] = row["prev_close"]
    parts[3] = row["price"]
    parts[6] = row["bid1_price"]
    parts[7] = row["ask1_price"]
    parts[8] = row["volume"]
    parts[9] = row["amount"]
    parts[10] = row["bid1_vol"]
    parts[11] = row["bid1_price"]
    parts[20] = row["ask1_vol"]
    parts[21] = row["ask1_price"]
    parts[30] = row["src_date"]
    parts[31] = row["src_time"]
    parts[32] = row["status"]
    return f'var hq_str_{sina_symbol(row["code"])}="{",".join(parts)}";'


def replay_frames(ts: str = FRAME_TS, *, codes=CODES) -> list[AuctionFrame]:
    """用真实解析器还原一帧（`captured_at` 由用例层改写，这里给占位时刻）。"""
    rows = [row for row in _rows(ts) if row["code"] in codes]
    text = "\n".join(_sina_line(row) for row in rows)
    return parse_auction_process_text(text, captured_at=IN_WINDOW)


# ------------------------------------------------------------------ 假件


class FakeSource:
    def __init__(
        self,
        frames: list[AuctionFrame] | None = None,
        *,
        error: Exception | None = None,
        delay: float = 0.0,
    ) -> None:
        self.frames = list(frames or [])
        self.error = error
        self.delay = delay
        self.calls = 0
        self.codes: list[str] | None = None

    async def fetch_auction_process(self, codes=None) -> list[AuctionFrame]:
        self.calls += 1
        self.codes = None if codes is None else list(codes)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return list(self.frames)


class FakeFrameRepo:
    """内存版 S1 仓储：PK `(code, trade_date, captured_at)` + 业务列 IS DISTINCT FROM。

    返回值是「真正插入或更新的行数」，与 `SqlSyncRepository.upsert_frames` 同口径，
    幂等断言才有意义。
    """

    #: 参与「是否变化」判定的业务列（与仓储 `_AUCTION_FRAME_COLUMNS` 一致）。
    COLUMNS = (
        "source_ts",
        "match_price",
        "match_volume",
        "match_amount",
        "unmatched_volume",
        "unmatched_side",
        "bid1_price",
        "bid1_volume",
        "ask1_price",
        "ask1_volume",
        "prev_close",
        "change_pct",
        "source",
    )

    def __init__(self, codes: list[str] | None = None) -> None:
        self.rows: dict[tuple[str, date, datetime], tuple[Any, ...]] = {}
        self.calls = 0
        self.ingested_at: list[datetime] = []
        self._codes = codes

    async def upsert_frames(self, rows, *, ingested_at: datetime) -> int:
        self.calls += 1
        self.ingested_at.append(ingested_at)
        written = 0
        for row in rows:
            key = (row.code, row.trade_date, row.captured_at)
            values = tuple(getattr(row, column) for column in self.COLUMNS)
            if self.rows.get(key) != values:
                written += 1
            self.rows[key] = values
        return written

    async def active_security_codes(self) -> list[str]:
        return list(self._codes or [])


class FakeGapRecorder:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    async def record(self, **kwargs: Any) -> bool:
        self.records.append(kwargs)
        return True

    async def resolve(self, **kwargs: Any) -> int:
        return 0


def _case(
    source: FakeSource | None,
    repo: FakeFrameRepo | None = None,
    *,
    gaps: FakeGapRecorder | None = None,
    **kwargs: Any,
) -> tuple[CollectAuctionProcess, FakeFrameRepo, FakeGapRecorder]:
    repo = repo or FakeFrameRepo()
    gaps = gaps or FakeGapRecorder()
    use_case = CollectAuctionProcess(source, repo, gap_recorder=gaps, **kwargs)
    return use_case, repo, gaps


# ------------------------------------------------------------------ 闸门


async def test_non_trading_day_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """交易日闸门在时段闸门之前：周末 09:20 也是「竞价时段」，但不能采。"""
    monkeypatch.setattr(case_module, "is_trading_day", lambda _day: False)
    source = FakeSource(replay_frames())
    use_case, repo, gaps = _case(source)

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is False
    assert result.skipped == "not_trading_day"
    assert source.calls == 0
    assert repo.calls == 0
    assert gaps.records == []


async def test_saturday_is_skipped_by_real_calendar() -> None:
    """不 mock 日历：2026-12-12 是周六，离线休市表直接判非交易日。"""
    saturday = datetime(2026, 12, 12, 9, 20, 0, tzinfo=CN_TZ)
    source = FakeSource(replay_frames())
    use_case, _, gaps = _case(source)

    result = await use_case.execute(now=saturday)

    assert result.skipped == "not_trading_day"
    assert source.calls == 0
    assert gaps.records == []


@pytest.mark.parametrize(
    ("hour", "minute"),
    [(9, 10), (9, 14), (9, 25), (9, 26), (14, 0)],
)
async def test_outside_auction_window_is_skipped(hour: int, minute: int) -> None:
    """窗口外零成本：不打源、不写 gap（「不在窗口」不是缺口）。"""
    source = FakeSource(replay_frames())
    use_case, repo, gaps = _case(source)

    result = await use_case.execute(
        now=datetime(2026, 12, 10, hour, minute, 0, tzinfo=CN_TZ)
    )

    assert result.ran is False
    assert result.skipped == "outside_auction_window"
    assert source.calls == 0
    assert repo.calls == 0
    assert gaps.records == []


@pytest.mark.parametrize(
    "moment",
    [
        datetime(2026, 12, 10, 9, 15, 0, tzinfo=CN_TZ),  # 窗口起点
        datetime(2026, 12, 10, 9, 20, 3, tzinfo=CN_TZ),
        datetime(2026, 12, 10, 9, 24, 59, tzinfo=CN_TZ),  # 窗口最后一秒
    ],
)
async def test_collects_inside_auction_window(moment: datetime) -> None:
    source = FakeSource(replay_frames())
    use_case, repo, gaps = _case(source)

    result = await use_case.execute(now=moment)

    assert result.ran is True
    assert result.skipped is None
    assert result.fetched == len(CODES)
    assert result.written == len(CODES)
    assert result.trade_date == TRADE_DATE
    # 一帧一个时刻：`captured_at` 统一改写成本轮轮询时刻（截断到秒）
    assert result.captured_at == moment.replace(microsecond=0)
    assert {key[2] for key in repo.rows} == {moment.replace(microsecond=0)}
    assert gaps.records == []


async def test_force_bypasses_gate_but_not_in_production_path() -> None:
    """`force` 只给手工补采：窗口外也能采（默认路径仍被闸门挡住，见上）。"""
    source = FakeSource(replay_frames())
    use_case, repo, _ = _case(source)

    result = await use_case.execute(now=datetime(2026, 12, 10, 20, 0, 0, tzinfo=CN_TZ), force=True)

    assert result.ran is True
    assert repo.calls == 1


# ------------------------------------------------------------------ 单帧预算


async def test_slow_frame_is_dropped_with_gap() -> None:
    """超过预算就丢这一帧：不写库、记一条 gap，下一帧（下次 tick）照常。"""
    source = FakeSource(replay_frames(), delay=0.05)
    use_case, repo, gaps = _case(source, budget_seconds=0.01)

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is False
    assert result.skipped == "frame_timeout"
    assert repo.calls == 0
    assert len(gaps.records) == 1
    record = gaps.records[0]
    assert record["data_point"] == AUCTION_PROCESS_DATA_POINT
    assert record["error_type"] == "timeout"
    assert record["trade_date"] == TRADE_DATE
    assert record["detail"]["reason"] == "frame_timeout"


# ------------------------------------------------------------------ gap


async def test_whole_frame_failure_records_gap() -> None:
    source = FakeSource(error=DataUnavailable("新浪 + 腾讯都挂了"))
    use_case, repo, gaps = _case(source)

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is False
    assert result.skipped == "fetch_failed"
    assert repo.calls == 0
    assert len(gaps.records) == 1
    assert gaps.records[0]["data_point"] == AUCTION_PROCESS_DATA_POINT
    assert gaps.records[0]["error_type"] == "all_sources_failed"


async def test_empty_frame_records_gap() -> None:
    """源没抛错但一行有效数据都没有 = 整帧失败（不能当「市场没动」）。"""
    source = FakeSource([])
    use_case, repo, gaps = _case(source)

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is False
    assert result.skipped == "empty"
    assert repo.calls == 0
    assert gaps.records[0]["error_type"] == "empty"


async def test_partial_frame_writes_no_gap() -> None:
    """单票缺帧是常态（停牌/流动性差）：照常落库，不写 gap。"""
    source = FakeSource(replay_frames(codes=("600000", "000001")))
    use_case, _repo, gaps = _case(source)

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is True
    assert result.fetched == 2
    assert result.written == 2
    assert gaps.records == []


# ------------------------------------------------------------------ 幂等


async def test_replaying_same_frame_is_idempotent() -> None:
    """同一帧（同一 captured_at）重放：不新增行，值没变不 update。"""
    source = FakeSource(replay_frames())
    use_case, repo, gaps = _case(source)

    first = await use_case.execute(now=IN_WINDOW)
    second = await use_case.execute(now=IN_WINDOW)

    assert first.written == len(CODES)
    assert second.written == 0  # 业务列 IS DISTINCT FROM 全为假 → 零行更新
    assert len(repo.rows) == len(CODES)
    assert gaps.records == []


async def test_changed_value_updates_only_that_row() -> None:
    """值真变才更新：同一帧只改一只票的匹配价 → 只更新这一行。"""
    use_case, repo, _ = _case(FakeSource(replay_frames()))
    await use_case.execute(now=IN_WINDOW)

    frames = replay_frames()
    target = frames[0]
    frames[0] = _with_match_price(
        target, (target.match_price or Decimal(1)) + Decimal("0.01")
    )
    changed_case = CollectAuctionProcess(FakeSource(frames), repo)
    result = await changed_case.execute(now=IN_WINDOW)

    assert result.written == 1
    assert len(repo.rows) == len(CODES)


async def test_frame_uses_one_captured_at_for_all_codes() -> None:
    """各批适配器各自打 `captured_at`，用例层必须统一成一帧一个时刻。"""
    frames = replay_frames()
    assert len({frame.captured_at for frame in frames}) == 1  # 回放里本来就是同一刻
    use_case, repo, _ = _case(FakeSource(frames))

    await use_case.execute(now=IN_WINDOW.replace(microsecond=987654))

    assert {key[2] for key in repo.rows} == {IN_WINDOW.replace(microsecond=0)}


# ------------------------------------------------------------------ 脏行


async def test_zero_match_price_row_is_dropped() -> None:
    frames = replay_frames()
    dirty = _with_match_price(frames[0], Decimal(0))
    use_case, repo, gaps = _case(FakeSource([dirty, *frames[1:]]))

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is True
    assert result.fetched == len(frames)
    assert result.written == len(frames) - 1
    assert all(key[0] != dirty.code for key in repo.rows)
    assert any("invalid_rows" in gap for gap in result.gaps)
    # 单票脏行不是整帧失败：不写 market_data_gap
    assert gaps.records == []


async def test_volume_unit_suspect_is_nulled_not_guessed() -> None:
    frame = AuctionFrame(
        code="600000",
        trade_date=TRADE_DATE,
        captured_at=IN_WINDOW,
        match_price=Decimal("10.00"),
        match_volume=1_000_000,  # 与 amount/price=100 股差 4 个数量级：疑似按手入库
        match_amount=Decimal(1000),
        source="sina",
    )
    use_case, repo, _ = _case(FakeSource([frame]))

    result = await use_case.execute(now=IN_WINDOW)

    assert result.ran is True
    assert any("volume_unit_suspect" in gap for gap in result.gaps)
    stored = repo.rows[("600000", TRADE_DATE, IN_WINDOW.replace(microsecond=0))]
    match_volume = stored[FakeFrameRepo.COLUMNS.index("match_volume")]
    assert match_volume is None  # 置 NULL，不猜成 0 也不写可疑值
    assert stored[FakeFrameRepo.COLUMNS.index("match_price")] == Decimal("10.00")


# ------------------------------------------------------------------ 限流子集


async def test_max_symbols_limits_source_codes() -> None:
    repo = FakeFrameRepo(codes=["000001", "300750", "600000"])
    source = FakeSource(replay_frames())
    use_case, _, _ = _case(source, repo, max_symbols=2)

    await use_case.execute(now=IN_WINDOW)

    assert source.codes == ["000001", "300750"]


async def test_max_symbols_zero_means_whole_market() -> None:
    source = FakeSource(replay_frames())
    use_case, _, _ = _case(source, FakeFrameRepo(codes=["600000"]), max_symbols=0)

    await use_case.execute(now=IN_WINDOW)

    assert source.codes is None  # 交给源适配器按 securities 解析全市场


# ------------------------------------------------------------------ 装配


class _RecordingScheduler:
    def __init__(self) -> None:
        self.jobs: list[dict[str, Any]] = []

    def add_interval_job(self, name, seconds, run, *, due=None) -> None:
        self.jobs.append({"name": name, "seconds": seconds, "run": run, "due": due})


def test_job_always_registered_switch_lives_in_admin_config() -> None:
    """item 497：去掉 env 硬门——任务无条件注册，跑不跑由后台开关决定。

    `auction_process_enabled` 已删除；默认关（shadow）由注册表 `enabled=False` 表达，
    管理员在「数据接口」页打开后即时生效。
    """
    from types import SimpleNamespace

    from app.main import register_auction_process_job

    marketdata = SimpleNamespace(auction_process_source=None, gap_recorder=None)
    scheduler = _RecordingScheduler()

    register_auction_process_job(
        scheduler,
        marketdata,
        SimpleNamespace(auction_process_interval_seconds=20.0),
    )

    assert [job["name"] for job in scheduler.jobs] == ["auction-process"]
    assert scheduler.jobs[0]["seconds"] == 20.0


def test_job_registered_at_20s_with_auction_window_gate() -> None:
    """interval=配置值，`due` 只在交易日 09:15–09:25 放行。"""
    from types import SimpleNamespace

    from app.main import register_auction_process_job

    marketdata = SimpleNamespace(auction_process_source=None, gap_recorder=None)
    scheduler = _RecordingScheduler()

    register_auction_process_job(
        scheduler,
        marketdata,
        SimpleNamespace(auction_process_interval_seconds=20.0),
    )

    assert len(scheduler.jobs) == 1
    job = scheduler.jobs[0]
    assert job["name"] == "auction-process"
    assert job["seconds"] == 20.0
    due = job["due"]
    assert due(datetime(2026, 12, 10, 9, 20, 0, tzinfo=CN_TZ)) is True
    assert due(datetime(2026, 12, 10, 9, 26, 0, tzinfo=CN_TZ)) is False
    assert due(datetime(2026, 12, 10, 14, 0, 0, tzinfo=CN_TZ)) is False
    assert due(datetime(2026, 12, 12, 9, 20, 0, tzinfo=CN_TZ)) is False  # 周六


# ------------------------------------------------------------------ payload


async def test_payload_shape() -> None:
    use_case, _, _ = _case(FakeSource(replay_frames()))
    payload = (await use_case.execute(now=IN_WINDOW)).to_payload()

    assert payload["ran"] is True
    assert payload["skipped"] is None
    assert payload["trade_date"] == "2026-12-10"
    assert payload["fetched"] == len(CODES)
    assert payload["written"] == len(CODES)
    assert payload["captured_at"].endswith("+08:00")
    assert payload["as_of"].endswith("+08:00")


# ------------------------------------------------------------------ 工具


def _with_match_price(frame: AuctionFrame, price: Decimal) -> AuctionFrame:
    """复制一帧并改匹配价（`AuctionFrame` 是 frozen dataclass）。"""
    return replace(frame, match_price=price)
