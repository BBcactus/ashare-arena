"""S3 读路径：`GET /api/v1/analysis/screen/live`（盘中箱体突破命中）。

两层：
- 用例层用假 store 覆盖「默认日回退 / 显式日 / 过滤 / limit / 空库 / 覆盖率 / 参数校验」，
  不连库、可离线跑；
- 路由层走真库（探针日 1997-12-01、代码 9998xx），核对 `api_ok` 包封与 `hits[]` 的
  字段落 JSON 后的类型（Decimal → 字符串、时间 → ISO）。

真库用例自己插探针行、结束清理，空库（CI `alembic upgrade head` 后）也能跑。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import delete

from app.analysis.application.get_live_screen_hits import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    GetLiveScreenHits,
)
from app.analysis.domain.live_screen import LiveScreenCoverage, LiveScreenHit
from app.shared.kernel.errors import InvalidArgument

CN = timezone(timedelta(hours=8))
DAY = date(2026, 12, 10)
SEEN = datetime(2026, 12, 10, 9, 40, tzinfo=CN)
MOMENT = datetime(2026, 12, 10, 9, 40, 5, tzinfo=CN)
PATTERN = "box_breakout_20"


def _hit(
    code: str = "600000",
    *,
    price: str = "10.5",
    as_of: datetime = MOMENT,
    break_pct: str = "0.05",
    hit_count: int = 1,
) -> LiveScreenHit:
    return LiveScreenHit(
        trade_date=DAY,
        pattern=PATTERN,
        code=code,
        name="浦发银行",
        price=Decimal(price),
        box_high=Decimal("10.000"),
        first_seen_at=SEEN,
        last_seen_at=SEEN,
        as_of=as_of,
        ingested_at=SEEN,
        change_pct=Decimal("0.0350"),
        volume_ratio=Decimal("1.8000"),
        volume=123_400,
        amount=Decimal("1300000.00"),
        box_low=Decimal("9.000"),
        box_amp=Decimal("0.111111"),
        break_pct=Decimal(break_pct),
        is_st=False,
        hit_count=hit_count,
        max_break_pct=Decimal(break_pct),
        max_volume_ratio=Decimal("1.8000"),
    )


class _FakeStore:
    """`LiveScreenReadPort` 的假实现：记录调用参数，返回预置结果。"""

    def __init__(
        self,
        hits: list[LiveScreenHit] | None = None,
        *,
        latest: date | None = DAY,
        coverage: LiveScreenCoverage | None = None,
    ) -> None:
        self._hits = list(hits or [])
        self._latest = latest
        self._coverage = coverage
        self.calls: list[tuple[object, ...]] = []

    async def latest_hit_date(self, pattern: str) -> date | None:
        self.calls.append(("latest_hit_date", pattern))
        return self._latest

    async def list_hits(
        self, trade_date: date, pattern: str, *, limit: int = DEFAULT_LIMIT
    ) -> list[LiveScreenHit]:
        self.calls.append(("list_hits", trade_date, pattern, limit))
        return self._hits[:limit]

    async def scan_coverage(self, trade_date: date) -> LiveScreenCoverage | None:
        self.calls.append(("scan_coverage", trade_date))
        return self._coverage


# ---------------------------------------------------------------------------
# 用例层（假 store）
# ---------------------------------------------------------------------------


async def test_default_date_falls_back_to_latest_scan_day() -> None:
    store = _FakeStore([_hit("600000"), _hit("600001")])
    view = await GetLiveScreenHits(store).execute()

    assert view.trade_date == DAY
    assert [hit.code for hit in view.hits] == ["600000", "600001"]
    assert view.as_of == MOMENT
    # 默认日必须回查最近扫描日，而不是直接拿今日。
    assert ("latest_hit_date", PATTERN) in store.calls


async def test_explicit_date_skips_fallback() -> None:
    store = _FakeStore([_hit()])
    day = date(2026, 12, 9)
    view = await GetLiveScreenHits(store).execute(trade_date=day)

    assert view.trade_date == day
    assert ("list_hits", day, PATTERN, DEFAULT_LIMIT) in store.calls
    assert not [call for call in store.calls if call[0] == "latest_hit_date"]


async def test_empty_store_returns_none_trade_date() -> None:
    view = await GetLiveScreenHits(_FakeStore([], latest=None)).execute()

    assert view.trade_date is None
    assert view.hits == ()
    assert view.as_of is None
    # 空库不查覆盖率（没有交易日可查）。
    assert view.coverage.to_dict() == {
        "requested": None,
        "history_short": None,
        "failed_batches": None,
        "price_missing": None,
    }


async def test_limit_is_passed_and_applied() -> None:
    store = _FakeStore([_hit("600000"), _hit("600001"), _hit("600002")])
    view = await GetLiveScreenHits(store).execute(limit=1)

    assert len(view.hits) == 1
    assert ("list_hits", DAY, PATTERN, 1) in store.calls


async def test_coverage_surfaces_from_task_run() -> None:
    coverage = LiveScreenCoverage(
        requested=5000, history_short=12, failed_batches=1, price_missing=3
    )
    view = await GetLiveScreenHits(_FakeStore([_hit()], coverage=coverage)).execute()

    assert view.coverage.to_dict() == {
        "requested": 5000,
        "history_short": 12,
        "failed_batches": 1,
        "price_missing": 3,
    }


async def test_unknown_pattern_rejected() -> None:
    with pytest.raises(InvalidArgument, match="未注册的盘中形态"):
        await GetLiveScreenHits(_FakeStore()).execute(pattern="nope")


@pytest.mark.parametrize("limit", [0, MAX_LIMIT + 1])
async def test_limit_out_of_range_rejected(limit: int) -> None:
    with pytest.raises(InvalidArgument, match="limit 必须在"):
        await GetLiveScreenHits(_FakeStore()).execute(limit=limit)


async def test_view_payload_shape() -> None:
    view = await GetLiveScreenHits(_FakeStore([_hit()])).execute()
    payload = view.to_dict()

    assert set(payload) == {"trade_date", "pattern", "as_of", "hits", "coverage"}
    assert payload["trade_date"] == "2026-12-10"
    assert payload["pattern"] == PATTERN
    assert payload["as_of"] == MOMENT.isoformat()
    hit = payload["hits"][0]
    # Decimal 落 JSON 字符串（前端按 number 解析），时间落 ISO 字符串。
    assert hit["price"] == "10.5"
    assert hit["box_high"] == "10.000"
    assert hit["break_pct"] == "0.05"
    assert hit["volume_ratio"] == "1.8000"
    assert hit["first_seen_at"] == SEEN.isoformat()
    assert hit["hit_count"] == 1
    assert hit["is_st"] is False


# ---------------------------------------------------------------------------
# 路由层（真库探针）
# ---------------------------------------------------------------------------

PROBE_DAY = date(1997, 12, 1)
PROBE_CODES = ("999801", "999802", "999803")
PROBE_SEEN = datetime(1997, 12, 1, 9, 40, tzinfo=CN)
PROBE_TASK_AT = datetime(1997, 12, 1, 10, 0, tzinfo=CN)


def _instant(value: str) -> datetime:
    """把接口返回的 ISO 时间串还原成带时区的瞬时（PG 统一按 UTC 回读）。"""
    return datetime.fromisoformat(value)


def _probe_row(code: str, *, break_pct: str, hit_count: int) -> dict[str, object]:    return {
        "trade_date": PROBE_DAY,
        "pattern": PATTERN,
        "code": code,
        "name": f"探针{code}",
        "price": Decimal("10.500"),
        "change_pct": Decimal("0.0350"),
        "volume_ratio": Decimal("1.8000"),
        "volume": 123_400,
        "amount": Decimal("1300000.00"),
        "box_high": Decimal("10.000"),
        "box_low": Decimal("9.000"),
        "box_amp": Decimal("0.111111"),
        "break_pct": Decimal(break_pct),
        "is_st": False,
        "first_seen_at": PROBE_SEEN,
        "last_seen_at": PROBE_SEEN,
        "hit_count": hit_count,
        "max_break_pct": Decimal(break_pct),
        "max_volume_ratio": Decimal("1.8000"),
        "as_of": PROBE_SEEN,
        "ingested_at": PROBE_SEEN,
        "event_published_at": None,
    }


async def _seed_probe() -> None:
    from app.analysis.infrastructure.live_screen_store import _SCREEN_LIVE_HIT, _TASK_RUN
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        await session.execute(
            delete(_SCREEN_LIVE_HIT).where(_SCREEN_LIVE_HIT.c.trade_date == PROBE_DAY)
        )
        await session.execute(
            _SCREEN_LIVE_HIT.insert(),
            [
                _probe_row("999801", break_pct="0.0500", hit_count=3),
                _probe_row("999802", break_pct="0.0800", hit_count=1),
                _probe_row("999803", break_pct="0.0200", hit_count=2),
            ],
        )
        await session.execute(
            delete(_TASK_RUN).where(
                _TASK_RUN.c.task_name == "screen-live",
                _TASK_RUN.c.started_at == PROBE_TASK_AT,
            )
        )
        await session.execute(
            _TASK_RUN.insert().values(
                task_name="screen-live",
                status="ok",
                started_at=PROBE_TASK_AT,
                result={
                    "ran": True,
                    "hits": 3,
                    "coverage": {
                        "requested": 5000,
                        "quotes": 4990,
                        "ratio": 0.998,
                        "failed_batches": 1,
                        "price_missing": 3,
                        "volume_ratio_missing": 2,
                        "history_short": 12,
                    },
                    "as_of": PROBE_SEEN.isoformat(),
                },
                trigger="schedule",
            )
        )


async def _clear_probe() -> None:
    from app.analysis.infrastructure.live_screen_store import _SCREEN_LIVE_HIT, _TASK_RUN
    from app.shared.infra.db import session_scope

    async with session_scope() as session:
        await session.execute(
            delete(_SCREEN_LIVE_HIT).where(_SCREEN_LIVE_HIT.c.trade_date == PROBE_DAY)
        )
        await session.execute(
            delete(_TASK_RUN).where(
                _TASK_RUN.c.task_name == "screen-live",
                _TASK_RUN.c.started_at == PROBE_TASK_AT,
            )
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_screen_live_api_contract(api_client) -> None:
    await _seed_probe()
    try:
        resp = await api_client.get(
            "/api/v1/analysis/screen/live",
            params={"trade_date": PROBE_DAY.isoformat(), "pattern": PATTERN},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["code"] == 0
        data = body["data"]
        assert data["trade_date"] == PROBE_DAY.isoformat()
        assert data["pattern"] == PATTERN
        # timestamptz 由 PG 按 UTC 回读，比瞬时而非字符串（+08:00 与 +00:00 是同一刻）。
        assert _instant(data["as_of"]) == PROBE_SEEN
        # 三条探针都在（按 first_seen_at 同值 → code 升序）。
        assert [hit["code"] for hit in data["hits"]] == list(PROBE_CODES)
        first = data["hits"][0]
        assert first["name"] == "探针999801"
        assert first["price"] == "10.500"
        assert first["break_pct"] == "0.0500"
        assert first["volume_ratio"] == "1.8000"
        assert first["box_high"] == "10.000"
        assert first["hit_count"] == 3
        assert _instant(first["first_seen_at"]) == PROBE_SEEN
        # 覆盖率来自 task_run（四个字段，缺数据不当 0）。
        assert data["coverage"] == {
            "requested": 5000,
            "history_short": 12,
            "failed_batches": 1,
            "price_missing": 3,
        }

        # limit 截断。
        limited = await api_client.get(
            "/api/v1/analysis/screen/live",
            params={"trade_date": PROBE_DAY.isoformat(), "pattern": PATTERN, "limit": 1},
        )
        assert limited.status_code == 200, limited.text
        assert len(limited.json()["data"]["hits"]) == 1

        # 未注册形态直接 422（不静默空列表）。
        bad = await api_client.get(
            "/api/v1/analysis/screen/live",
            params={"trade_date": PROBE_DAY.isoformat(), "pattern": "nope"},
        )
        assert bad.status_code == 422, bad.text

        # limit 越界 422。
        too_big = await api_client.get(
            "/api/v1/analysis/screen/live",
            params={"trade_date": PROBE_DAY.isoformat(), "limit": MAX_LIMIT + 1},
        )
        assert too_big.status_code == 422, too_big.text
    finally:
        await _clear_probe()


@pytest.mark.asyncio(loop_scope="session")
async def test_screen_live_default_date_reads_latest_scan(api_client) -> None:
    """不传 trade_date 时，返回的是「该形态最近一个有命中的交易日」。"""
    await _seed_probe()
    try:
        from app.analysis.infrastructure.live_screen_store import SqlLiveScreenStore
        from app.shared.infra.db import session_scope

        async with session_scope() as session:
            latest = await SqlLiveScreenStore(session).latest_hit_date(PATTERN)

        resp = await api_client.get(
            "/api/v1/analysis/screen/live", params={"pattern": PATTERN}
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        # 默认日解析与 store 的 max(trade_date) 同口径（真库里可能还有更近的扫描日）。
        assert data["trade_date"] == latest.isoformat()
        if data["trade_date"] == PROBE_DAY.isoformat():
            assert [hit["code"] for hit in data["hits"]] == list(PROBE_CODES)
    finally:
        await _clear_probe()
