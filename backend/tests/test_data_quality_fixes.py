"""数据口径修复回归（`docs/data-audit-2026-11-23.md` S2 / S3 / S4 / M1 / M4）。

分五组，全部纯内存（假 port / 假仓储 / 假库），不连数据库：

- **S2**：板块资金流当日无行时必须是 gap + null，不能是 0；
- **S3**：板块榜同一行只取一个交易日（水位与资金流同日），给不出同日就报 gap；
- **S4**：所有面向前端的**时刻**字段都带 `+08:00`（封装在 `to_beijing_iso`）；
- **M1**：`LockedFirstSnapshot.get_dragon_tiger` 盘后读库、库空回落上游；
- **M4**：`emotion_daily.premium_avg` 历史百分数在读路径归一成 ratio（阈值 0.30）。
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.identity.application.presence import presence_map
from app.marketdata.application.get_snapshot import GetSectorFlow
from app.marketdata.application.sector_view import GetSectorBoard, GetSectorProfile
from app.marketdata.domain.models import (
    DragonTiger,
    DtStock,
    Kline,
    Quote,
    SectorFlow,
    ZbStock,
    ZtStock,
)
from app.marketdata.domain.sentiment import PREMIUM_RATIO_MAX, normalize_premium_ratio
from app.marketdata.infrastructure.db_snapshot import LockedFirstSnapshot
from app.notification.domain.models import Notification
from app.shared.kernel.errors import DataUnavailable, LocalDataMissing
from app.shared.kernel.time import CN_TZ, to_beijing_iso
from scripts.normalize_pct_columns import ALREADY_NORMALIZED_MAX, RATIO_SINCE, _pending

TODAY = date(2026, 11, 23)
FLOW_DAY = date(2026, 11, 20)


# --------------------------------------------------------------------- S2


def _flow(**overrides) -> SectorFlow:
    base = {
        "sector_code": "BK1201",
        "sector_name": "电子",
        "net_inflow": None,
        "level": {"share": 0.0861, "rank_pct": 0.99, "trade_date": "2026-11-23"},
        "as_of": datetime(2026, 11, 23, 15, 0, tzinfo=CN_TZ),
        "source": "db",
        "flow_missing": True,
    }
    base.update(overrides)
    return SectorFlow(**base)


class _FlowPort:
    def __init__(self, flows, error: Exception | None = None) -> None:
        self.flows = flows
        self.error = error

    async def get_sector_flow(self, kind: str = "industry"):
        if self.error:
            raise self.error
        return self.flows


async def test_sector_flow_missing_rows_are_null_not_zero() -> None:
    """当日没有资金流行：金额是 null、flow_missing=true、gap 说明「最新是哪天」。"""
    flows = [
        _flow(sector_code="BK0475", sector_name="银行", level={"trade_date": "2026-11-23"}),
        _flow(
            sector_code="BK1201",
            sector_name="电子",
            net_inflow=Decimal(100),
            flow_missing=False,
            flow_trade_date=FLOW_DAY,
        ),
    ]
    result = await GetSectorFlow(_FlowPort(flows)).execute("industry")

    assert result.fact is not None
    assert result.fact["missing_count"] == 1
    assert result.fact["stale"] is True
    assert result.fact["trade_date"] == "2026-11-20"
    row = next(item for item in result.fact["sectors"] if item["sector_code"] == "BK0475")
    assert row["net_inflow"] is None
    assert row["change_pct"] is None
    assert row["flow_missing"] is True
    assert result.gap is not None and "sector_flow_daily" in result.gap


async def test_sector_flow_reports_stale_when_flow_stops_earlier() -> None:
    """有资金流但停在旧交易日：报 stale + gap，事实仍然是那天的事实。"""
    flows = [
        _flow(
            net_inflow=Decimal(1303493504),
            change_pct=Decimal("-0.0576"),
            flow_missing=False,
            flow_trade_date=FLOW_DAY,
        ),
        _flow(sector_code="BK0475", sector_name="银行", level={"trade_date": "2026-11-23"}),
    ]
    result = await GetSectorFlow(_FlowPort(flows)).execute("industry")

    assert result.fact["trade_date"] == "2026-11-20"
    assert result.fact["level_trade_date"] == "2026-11-23"
    assert result.fact["stale"] is True
    assert result.fact["missing_count"] == 1
    assert result.gap is not None
    assert "2026-11-20" in result.gap and "2026-11-23" in result.gap
    assert any("无资金流行" in note for note in result.fact["notes"])


async def test_sector_flow_all_rows_missing_is_gap_not_zero_page() -> None:
    """整页都没有资金流：直接 gap（事故现场：整页 ¥0 被当成「资金全平」）。"""
    result = await GetSectorFlow(_FlowPort([_flow(), _flow(sector_code="BK0475")])).execute()

    assert result.fact is None
    assert result.gap is not None and "全部缺资金流" in result.gap


async def test_sector_flow_realtime_source_keeps_no_db_markers() -> None:
    """实时源不写库口径字段（trade_date/stale 保持空），避免前端误判。"""
    live = _flow(source="eastmoney", net_inflow=Decimal(100), flow_missing=False)
    result = await GetSectorFlow(_FlowPort([live])).execute()

    assert result.fact["trade_date"] is None
    assert result.fact["stale"] is False
    assert result.gap is None


# --------------------------------------------------------------------- S3


class _BoardRepo:
    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.profile: dict | None = None

    async def sector_board_rows(self, *, kind: str = "industry", days: int = 6) -> dict:
        return self.payload

    async def sector_daily_latest(self, *, kind: str) -> date | None:
        # 这组用例都是历史日：不给今天快照，回退到日频读列（「不混日」行为不变）。
        return None

    async def latest_sector_flow_capture(self, *, trade_date: date) -> None:
        return None

    async def sector_board_live_rows(
        self, *, kind: str = "industry", today: date, captured_at, days: int = 6
    ) -> dict:
        raise AssertionError("历史数据不应走盘中 live 路径")

    async def sector_profile_rows(self, board_code: str, *, days: int = 60) -> dict | None:
        return self.profile

    async def sector_local_history_rows(self, board_code: str, *, days: int = 60) -> list[dict]:
        return []

    async def sector_member_rows(self, board_code: str, *, limit: int = 5000) -> list[dict]:
        return []


def _scope(repo):
    @asynccontextmanager
    async def scope():
        yield repo

    return scope


async def test_board_as_of_is_data_day_not_request_time() -> None:
    """板块榜 as_of 是数据日 15:00，不是 now；旧一天要带 stale。"""
    repo = _BoardRepo(
        {
            "kind": "industry",
            "trade_date": "2026-11-20",
            "boards": [
                {
                    "board_code": "BK1201",
                    "board_name": "电子",
                    "trade_date": "2026-11-20",
                    "share": 0.0861,
                    "change_pct": Decimal("-0.0576"),
                    "main_net": Decimal(-13034935040),
                    "flow_missing": False,
                }
            ],
        }
    )
    result = await GetSectorBoard(_scope(repo)).execute(kind="industry")

    assert result.fact["trade_date"] == "2026-11-20"
    assert result.fact["stale"] is True
    assert result.fact["flow_missing_count"] == 0
    assert result.as_of == datetime(2026, 11, 20, 15, 0, tzinfo=CN_TZ)


async def test_board_reports_flow_missing_without_faking_zero() -> None:
    repo = _BoardRepo(
        {
            "kind": "industry",
            "trade_date": "2026-11-20",
            "boards": [
                {
                    "board_code": "BK1201",
                    "board_name": "电子",
                    "trade_date": "2026-11-20",
                    "share": 0.0861,
                    "change_pct": None,
                    "main_net": None,
                    "flow_missing": True,
                }
            ],
        }
    )
    result = await GetSectorBoard(_scope(repo)).execute(kind="industry")

    assert result.fact["boards"][0]["main_net"] is None
    assert result.fact["flow_missing_count"] == 1
    assert any("flow_missing" in note for note in result.fact["notes"])


async def test_board_without_common_trade_date_is_gap() -> None:
    """两张表凑不出同一天：不拼行，把仓库层的原因原样报成 gap。"""
    reason = "sector_daily 与 sector_flow_daily 没有共同交易日，无法保证同一行同日口径（不拼行）"
    result = await GetSectorBoard(
        _scope(_BoardRepo({"kind": "industry", "trade_date": None, "boards": [], "gap": reason}))
    ).execute(kind="industry")

    assert result.fact is None
    assert result.gap == reason


async def test_profile_as_of_follows_board_day() -> None:
    repo = _BoardRepo({})
    repo.profile = {
        "board": {
            "board_code": "BK1201",
            "board_name": "电子",
            "trade_date": "2026-11-20",
            "change_pct": None,
            "main_net": None,
            "flow_missing": True,
        },
        "history": [],
        "share_window": {"avg": None, "last": None},
        "flow": [],
    }
    result = await GetSectorProfile(_scope(repo)).execute("BK1201")

    assert result.as_of == datetime(2026, 11, 20, 15, 0, tzinfo=CN_TZ)
    assert result.fact["board"]["flow_missing"] is True
    assert any("flow_missing" in note or "无资金流行" in note for note in result.fact["notes"])


# --------------------------------------------------------------------- S4

_ISO_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")


def _assert_beijing_times(payload: dict, *, where: str) -> int:
    """递归断言：payload 里所有 ISO 时刻串都以 `+08:00` 结尾。返回检查到的个数。"""
    checked = 0
    for key, value in payload.items():
        if isinstance(value, str) and _ISO_TIME.match(value):
            assert value.endswith("+08:00"), f"{where}.{key} 不是北京时间：{value}"
            checked += 1
        elif isinstance(value, dict):
            checked += _assert_beijing_times(value, where=f"{where}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    checked += _assert_beijing_times(item, where=f"{where}[{index}]")
    return checked


def test_to_beijing_iso_converts_utc_and_keeps_none() -> None:
    assert to_beijing_iso(datetime(2026, 11, 23, 1, 25, tzinfo=UTC)) == "2026-11-23T09:25:00+08:00"
    assert to_beijing_iso(None) is None


def _seal_times() -> tuple[datetime, datetime]:
    """库里存的 timestamptz（UTC）：01:25 与 06:54 = 北京 09:25 / 14:54。"""
    return (
        datetime(2026, 11, 23, 1, 25, tzinfo=UTC),
        datetime(2026, 11, 23, 6, 54, 33, tzinfo=UTC),
    )


def _payloads() -> list[tuple[str, dict]]:
    first, last = _seal_times()
    at = datetime(2026, 11, 23, 7, 5, tzinfo=UTC)
    zt = ZtStock(
        code="002771",
        name="真视通",
        first_limit_time=first,
        last_limit_time=last,
        break_count=0,
        seal_amount=Decimal(1000000),
        turnover_pct=Decimal("0.08"),
        limit_days=1,
        as_of=at,
        ingested_at=at,
        source="db",
    )
    zb = ZbStock(
        code="000001",
        name="平安银行",
        first_limit_time=first,
        break_count=1,
        turnover_pct=Decimal("0.05"),
        as_of=at,
        ingested_at=at,
        source="db",
    )
    dt = DtStock(
        code="600000",
        name="浦发银行",
        days=1,
        turnover_pct=Decimal("0.02"),
        as_of=at,
        ingested_at=at,
        source="db",
    )
    dragon = DragonTiger(
        code="002771",
        name="真视通",
        trade_date=TODAY,
        net_buy=Decimal(12000000),
        buy_inst=(),
        sell_inst=(),
        reason="日涨幅偏离值达 7%",
        as_of=at,
        ingested_at=at,
        source="db",
    )
    flow = _flow(as_of=at, ingested_at=at)
    quote = Quote(
        code="600000",
        name="浦发银行",
        price=Decimal(11),
        change_pct=Decimal("0.01"),
        prev_close=Decimal("10.89"),
        limit_up=Decimal("11.98"),
        limit_down=Decimal("9.80"),
        volume=1000,
        amount=Decimal(11000),
        as_of=at,
        ingested_at=at,
    )
    kline = Kline(
        code="600000",
        trade_date=TODAY,
        open=Decimal("10.9"),
        high=Decimal("11.1"),
        low=Decimal("10.8"),
        close=Decimal("11.0"),
        volume=1000,
        amount=Decimal(11000),
        as_of=at,
        ingested_at=at,
    )
    return [
        ("zt_pool", zt.to_payload()),
        ("zb_pool", zb.to_payload()),
        ("dt_pool", dt.to_payload()),
        ("dragon_tiger", dragon.to_payload()),
        ("sector_flow", flow.to_payload()),
        ("quote", quote.to_payload()),
        ("kline", kline.to_payload()),
    ]


@pytest.mark.parametrize("kind", ["zt_pool", "zb_pool", "dt_pool", "dragon_tiger", "sector_flow", "quote", "kline"])
def test_domain_payload_times_are_beijing(kind: str) -> None:
    """涨停池 / 炸板池 / 跌停池 / 龙虎榜 / 板块资金流 / 行情 / K 线的时刻字段都是 +08:00。"""
    payload = dict(_payloads())[kind]
    assert _assert_beijing_times(payload, where=kind) >= 1


def test_seal_times_are_wall_clock_beijing() -> None:
    """事故现场：库里 01:25(UTC) 被前端切片显示成 01:25，正确是 09:25。"""
    zt = dict(_payloads())["zt_pool"]
    assert zt["first_limit_time"] == "2026-11-23T09:25:00+08:00"
    assert zt["last_limit_time"] == "2026-11-23T14:54:33+08:00"


class _PresenceRepo:
    def __init__(self, last_seen: datetime | None) -> None:
        self.last_seen = last_seen

    async def list_channels(self, agent_ids, *, kind: str = "cli"):
        from types import SimpleNamespace

        row = SimpleNamespace(
            last_seen_at=self.last_seen, listener_version="0.2.0", capabilities=["trade"]
        )
        return {agent_id: row for agent_id in agent_ids}


async def test_presence_last_seen_is_beijing() -> None:
    """`/my/agents` 的「最近在线」以前早 8 小时（UTC 串被按字符串切片）。"""
    repo = _PresenceRepo(datetime(2026, 11, 23, 8, 36, 59, tzinfo=UTC))
    out = await presence_map(repo, [3], now=datetime(2026, 11, 23, 8, 37, tzinfo=UTC))

    assert out[3]["last_seen_at"] == "2026-11-23T16:36:59+08:00"
    assert out[3]["online"] is True


def test_notification_created_at_is_beijing() -> None:
    note = Notification(
        recipient_user_id=1,
        kind="contest",
        severity=2,
        title="t",
        body="b",
        created_at=datetime(2026, 11, 23, 8, 36, 59, tzinfo=UTC),
    )
    fact = note.to_fact()
    assert fact["created_at"] == "2026-11-23T16:36:59+08:00"
    assert fact["read_at"] is None


# --------------------------------------------------------------------- M1


class _DragonDb:
    def __init__(self, rows: list[DragonTiger], error: Exception | None = None) -> None:
        self.rows = rows
        self.error = error
        self.calls: list[date | None] = []

    async def get_dragon_tiger(self, trade_date: date | None = None) -> list[DragonTiger]:
        self.calls.append(trade_date)
        if self.error:
            raise self.error
        return self.rows


class _DragonLive(_DragonDb):
    """实时源：只记录被调用，返回自己的行。"""


def _dragon(code: str = "002771", source: str = "db") -> DragonTiger:
    at = datetime(2026, 11, 20, 16, 0, tzinfo=CN_TZ)
    return DragonTiger(
        code=code,
        name="真视通",
        trade_date=FLOW_DAY,
        net_buy=Decimal(12000000),
        buy_inst=(),
        sell_inst=(),
        reason="日涨幅偏离值达 7%",
        as_of=at,
        ingested_at=at,
        source=source,
    )


async def test_dragon_tiger_reads_db_after_close() -> None:
    """盘后（交易日 < 今天）：先读库，命中就不打上游。"""
    db_rows = [_dragon()]
    db = _DragonDb(db_rows)
    live = _DragonLive([_dragon("600000", source="eastmoney")])
    port = LockedFirstSnapshot(db, live)  # type: ignore[arg-type]

    rows = await port.get_dragon_tiger(FLOW_DAY)

    assert rows == db_rows
    assert db.calls == [FLOW_DAY]
    assert live.calls == []


async def test_dragon_tiger_reports_gap_when_db_empty() -> None:
    """库空（当日没跑 lhb 同步）：报缺口、不回源（item 117，2026-11-23 owner 口径）。

    16:00 后上游给的也是同一份终值，回源只是把「采集没跑」伪装成「上游可用」，
    且龙虎榜页在轮询下会持续重试。缺的那天等 `lhb` 采集任务补齐。
    """
    db = _DragonDb([], error=DataUnavailable("本地库没有 2026-11-20 龙虎榜"))
    live_rows = [_dragon("600000", source="eastmoney")]
    live = _DragonLive(live_rows)
    port = LockedFirstSnapshot(db, live)  # type: ignore[arg-type]

    with pytest.raises(LocalDataMissing, match="本地库没有 2026-11-20 龙虎榜"):
        await port.get_dragon_tiger(FLOW_DAY)

    assert db.calls == [FLOW_DAY]
    assert live.calls == []


# --------------------------------------------------------------------- M4


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (Decimal("-3.4"), Decimal("-0.034")),      # 历史百分数
        (Decimal("1.412"), Decimal("0.01412")),
        (Decimal("4.91"), Decimal("0.0491")),
        (Decimal("0.0769"), Decimal("0.0769")),    # 新引擎 ratio 原样
        (Decimal("0.30"), Decimal("0.30")),        # 边界：不超过阈值不换算
        (Decimal("-0.30"), Decimal("-0.30")),
        (Decimal("-0.31"), Decimal("-0.0031")),
        (None, None),
    ],
)
def test_normalize_premium_ratio(raw: Decimal | None, expected: Decimal | None) -> None:
    assert normalize_premium_ratio(raw) == expected


def test_premium_threshold_matches_limit_board_ceiling() -> None:
    """阈值 0.30 = 单日涨停板幅度上限（北交 30%），ratio 不可能超过它。"""
    assert PREMIUM_RATIO_MAX == Decimal("0.30")


def test_normalize_script_pending_is_ratio_only_and_idempotent() -> None:
    """脚本只挑「新旧引擎交界之前 + 量级 > 0.05」的行；改完再跑必须是 0 待改。"""
    rows = [
        (date(2026, 11, 20), Decimal("-3.4000")),
        (date(2026, 11, 18), Decimal("1.4120")),
        (date(2026, 11, 22), Decimal("0.0400")),  # 旧引擎但量级 ≤ 地板：保留
        (RATIO_SINCE, Decimal("0.0769")),          # 新引擎：不动
        (date(2026, 11, 21), None),
    ]
    pending = _pending(rows)
    assert [row[0] for row in pending] == [date(2026, 11, 18), date(2026, 11, 20)]
    assert pending[1][2] == Decimal("-0.034")

    after: list[tuple[date, Decimal | None]] = []
    fixed = {day: new for day, _old, new in pending}
    for day, value in rows:
        after.append((day, fixed.get(day, value)))
    assert _pending(after) == []
    assert ALREADY_NORMALIZED_MAX == Decimal("0.05")


class _StubResult:
    def __init__(self, rows) -> None:
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _StubSession:
    """按调用顺序吐预置结果：execute → rows，scalar → day，execute → flow rows。"""

    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.statements: list[object] = []

    async def execute(self, statement):
        self.statements.append(statement)
        return _StubResult(self.script.pop(0))

    async def scalar(self, statement):
        self.statements.append(statement)
        return self.script.pop(0)


def _sector_day(trade_date: date, code: str, *, share: str = "0.05"):
    from types import SimpleNamespace

    return SimpleNamespace(
        trade_date=trade_date,
        board_code=code,
        board_name=f"板块{code}",
        kind="industry",
        amount=Decimal(9000000000),
        share=Decimal(share),
        crowd=None,
        rank_pct=None,
        up_count=10,
        down_count=5,
        zt_count=1,
    )


def _sector_flow_row(trade_date: date, code: str):
    from types import SimpleNamespace

    return SimpleNamespace(
        trade_date=trade_date,
        board_code=code,
        main_net=Decimal(1500000000),
        change_pct=Decimal("0.0212"),
    )


async def test_sector_board_rows_use_one_trade_date_for_whole_row() -> None:
    """水位 11-23、资金流只到 11-20：整行回退到 11-20，不新旧混拼。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    rows = [
        _sector_day(date(2026, 11, 23), "BK1201"),
        _sector_day(date(2026, 11, 20), "BK1201"),
        _sector_day(date(2026, 11, 20), "BK0475"),
    ]
    session = _StubSession(
        [rows, date(2026, 11, 20), [], [_sector_flow_row(date(2026, 11, 20), "BK1201")], False]
    )
    payload = await SqlSyncRepository(session).sector_board_rows(kind="industry")

    assert payload["trade_date"] == "2026-11-20"
    assert {row["board_code"] for row in payload["boards"]} == {"BK1201", "BK0475"}
    assert all(row["trade_date"] == date(2026, 11, 20) for row in payload["boards"])
    by_code = {row["board_code"]: row for row in payload["boards"]}
    assert by_code["BK1201"]["change_pct"] == Decimal("0.0212")
    assert by_code["BK1201"]["flow_missing"] is False
    # 该板块在 11-20 没有资金流行：null + 标记，不退化成 0
    assert by_code["BK0475"]["main_net"] is None
    assert by_code["BK0475"]["change_pct"] is None
    assert by_code["BK0475"]["flow_missing"] is True


async def test_sector_board_rows_gap_when_no_common_day() -> None:
    """两张表没有共同交易日：返回空 + gap，不拼行。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    session = _StubSession([[_sector_day(date(2026, 11, 23), "BK1201")], None])
    payload = await SqlSyncRepository(session).sector_board_rows(kind="industry")

    assert payload["boards"] == []
    assert payload["trade_date"] is None
    assert "共同交易日" in payload["gap"]


async def test_sector_catalog_is_not_cut_to_daily_snapshot_coverage():
    from types import SimpleNamespace

    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    day = date(2026, 12, 2)
    snapshot = _sector_day(day, "BK0001")
    snapshot.zt_count = None
    catalog = [SimpleNamespace(board_code=code, board_name=code) for code in ("BK0001", "BK0002")]
    session = _StubSession([[snapshot], day, catalog, [], True, [("BK0001", 2), ("BK0002", 0)]])
    payload = await SqlSyncRepository(session).sector_board_rows(kind="concept")
    assert payload["coverage"] == {"total": 2, "quoted": 1, "missing": 1}
    rows = {row["board_code"]: row for row in payload["boards"]}
    assert rows["BK0001"]["zt_count"] == 2
    assert rows["BK0002"]["zt_count"] == 0
    assert rows["BK0002"]["share"] is None and rows["BK0002"]["amount"] is None


async def test_sector_board_rows_read_materialized_columns() -> None:
    """历史已收盘日直接读 `sector_daily.crowd/rank_pct`，不再按 share 现算。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    day = date(2026, 12, 9)
    hi = _sector_day(day, "BK0001", share="0.02")
    hi.crowd = Decimal("3.0")  # 与 share 现算值不同，证明读的是列
    hi.rank_pct = Decimal("1.0")
    lo = _sector_day(day, "BK0002", share="0.01")
    lo.crowd = Decimal("2.5")
    lo.rank_pct = Decimal("0.0")
    session = _StubSession([[hi, lo], day, [], [], False])
    payload = await SqlSyncRepository(session).sector_board_rows(kind="industry")

    rows = {row["board_code"]: row for row in payload["boards"]}
    assert rows["BK0001"]["crowd"] == pytest.approx(3.0)
    assert rows["BK0002"]["crowd"] == pytest.approx(2.5)
    assert rows["BK0001"]["rank_pct"] == pytest.approx(1.0)
    assert rows["BK0002"]["rank_pct"] == pytest.approx(0.0)


async def test_sector_board_rows_compute_when_columns_null() -> None:
    """当天盘中五列尚未刷新（NULL）时，crowd/rank_pct 必须回落现算。"""
    from app.marketdata.infrastructure.sync_repository import SqlSyncRepository

    latest = date(2026, 12, 9)
    days = [latest - timedelta(days=offset) for offset in range(6)]
    rows = []
    for day in days:
        rows.append(_sector_day(day, "BK0001", share="0.02" if day == latest else "0.01"))
        rows.append(_sector_day(day, "BK0002", share="0.01" if day == latest else "0.005"))
    session = _StubSession([rows, latest, [], [], False])
    payload = await SqlSyncRepository(session).sector_board_rows(kind="industry")

    by_code = {row["board_code"]: row for row in payload["boards"]}
    assert by_code["BK0001"]["crowd"] == pytest.approx(2.0)
    assert by_code["BK0002"]["crowd"] == pytest.approx(2.0)
    assert by_code["BK0001"]["rank"] == 1 and by_code["BK0001"]["rank_pct"] == pytest.approx(1.0)
    assert by_code["BK0002"]["rank"] == 2 and by_code["BK0002"]["rank_pct"] == pytest.approx(0.0)
