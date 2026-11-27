"""唤醒预置行情快照（item 269-A）：三组不变式。

1. **开关关 → 无快照段**：`quote_snapshot` 为空时 prompt 与改造前逐字节一致
   （需求 1）。这是开关能「关」的唯一证据——只要有一个字变了，回滚就不成立。
2. **数据缺失 → 带标记不编造**：某组拿不到就写「缺失 / 陈旧于 HH:MM」，绝不折成 0
   （backend/CLAUDE.md §3 铁律）。
3. **取数失败 → 降级不崩**：port 抛异常时用例返回 `missing`、回执不下发这一段，
   prompt 照常生成（需求 5）。

另外锁死：「快照是动态段」——它不能进静态指纹，否则每 30 秒一次的快照会让
item 243 S1 的前缀缓存每轮作废。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.agent.listener.prompt import (
    QUOTE_SNAPSHOT_MAX_CHARS,
    QUOTE_SNAPSHOT_TITLE,
    WakeContext,
    _quote_snapshot_lines,
    build_prompt,
    build_resume_sections,
    split_prompt,
    static_fingerprint,
)
from app.analysis.application.wake_snapshot import (
    GetWakeQuoteSnapshot,
    payload_or_none,
)
from app.analysis.domain.wake_snapshot import (
    IndexQuote,
    PoolCounts,
    PositionSummary,
    SectorMove,
    WakeSnapshot,
    WatchHit,
)
from app.analysis.infrastructure.wake_snapshot_repository import (
    SqlWakeSnapshotRepository,
)

CN = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 27, 10, 32, 5, tzinfo=CN)
DAY = date(2026, 11, 27)
PREV = date(2026, 11, 26)


# -- 夹具 -------------------------------------------------------------------


def _ctx(**overrides: Any) -> WakeContext:
    base: dict[str, Any] = {
        "agent_id": 3,
        "agent_name": "grunt",
        "session_id": "wake:9001",
        "origin": "rule:limit_up",
        "access": "held",
        "event_type": "market.limit_up_pool",
        "event_payload": {"agent_id": 3},
        "now_text": "2026-11-27 10:32 (Asia/Shanghai)",
        "allowed_playbooks": ["dragon_head"],
    }
    base.update(overrides)
    return WakeContext(**base)


def _snapshot(**overrides: Any) -> WakeSnapshot:
    base: dict[str, Any] = {
        "as_of": NOW,
        "trade_date": DAY,
        "indexes": (
            IndexQuote("sh", "上证指数", Decimal("3421.56"), Decimal("0.0082"), PREV, True),
            IndexQuote("sz", "深证成指", Decimal("11234.10"), Decimal("-0.0015"), PREV, True),
        ),
        "pools": PoolCounts(
            trade_date=DAY,
            captured_at=NOW,
            limit_up_count=62,
            broken_board_count=11,
            limit_down_count=3,
            broken_board_rate=Decimal("0.1507"),
            max_board=5,
            stale=False,
        ),
        "positions": PositionSummary(
            count=3,
            market_value=Decimal("123456.78"),
            unrealized_pnl=Decimal("2340.50"),
            weight=Decimal("0.624"),
            as_of=NOW,
            stale=False,
        ),
        "watch_hits": (
            WatchHit("600519", "贵州茅台", "stock", "custom", Decimal("0.021"), NOW),
        ),
        "sectors": (
            SectorMove("BK0447", "半导体", Decimal("0.0123"), PREV, True),
            SectorMove("BK0477", "白酒", Decimal("-0.0045"), PREV, True),
        ),
    }
    base.update(overrides)
    return WakeSnapshot(**base)


class _FakePort:
    """`WakeSnapshotPort` 的假实现：要么给快照，要么抛。"""

    def __init__(self, snapshot: WakeSnapshot | None = None, error: Exception | None = None):
        self._snapshot = snapshot
        self._error = error
        self.calls: list[tuple[int, datetime]] = []

    async def load(self, *, agent_id: int, now: datetime) -> WakeSnapshot:
        self.calls.append((agent_id, now))
        if self._error is not None:
            raise self._error
        assert self._snapshot is not None
        return self._snapshot


def _payload(snapshot: WakeSnapshot | None = None) -> dict[str, Any]:
    return (snapshot or _snapshot()).to_payload()


# -- 1. 开关关 / 无快照 → 一个字节都不多 ------------------------------------


def test_no_snapshot_means_no_section() -> None:
    """`quote_snapshot=None`（开关关 / 老服务端）→ 渲染器直接返回空。"""
    assert _quote_snapshot_lines(_ctx()) == []
    assert _quote_snapshot_lines(_ctx(quote_snapshot={})) == []


def test_prompt_is_byte_identical_when_snapshot_absent() -> None:
    """开关关时整份 prompt 与「没有这个功能」时逐字节一致（需求 1）。"""
    baseline = build_prompt(_ctx())
    off = build_prompt(_ctx(quote_snapshot=None))

    assert off == baseline
    assert "行情快照" not in off


def test_snapshot_does_not_enter_static_fingerprint() -> None:
    """快照是动态段：不进静态指纹，否则每拍一次快照就作废一次前缀缓存。"""
    without = split_prompt(_ctx())
    with_snapshot = split_prompt(_ctx(quote_snapshot=_payload()))

    assert static_fingerprint(with_snapshot.static) == static_fingerprint(without.static)
    assert with_snapshot.static == without.static
    assert QUOTE_SNAPSHOT_TITLE in with_snapshot.dynamic
    assert QUOTE_SNAPSHOT_TITLE not in without.dynamic


# -- 2. 有快照 → 五个事实都渲染出来，且很小 ---------------------------------


def test_snapshot_renders_all_five_facts() -> None:
    prompt = build_prompt(_ctx(quote_snapshot=_payload()))

    assert QUOTE_SNAPSHOT_TITLE in prompt
    # 指数：点位 + 涨跌幅，且标明是上一交易日收盘（盘中日线本来就到不了今天）
    assert "上证指数 3421.56 +0.82%" in prompt
    assert "（11-26 收盘）" in prompt
    # 三池家数
    assert "涨停 62" in prompt
    assert "炸板 11" in prompt
    assert "跌停 3" in prompt
    assert "最高 5 板" in prompt
    # 持仓
    assert "3 只" in prompt
    assert "12.35万" in prompt
    assert "+2340.50" in prompt
    assert "62.4%" in prompt
    # 自选命中（触发来源翻成中文，不把 event 枚举直接漏给 agent）
    assert "贵州茅台" in prompt
    assert "自定义阈值" in prompt
    # 关注板块
    assert "半导体 +1.23%" in prompt
    assert "白酒 -0.45%" in prompt


def test_snapshot_stays_small() -> None:
    """需求 2：几百 token 量级。真实数据渲染出来必须远低于 1KB 上限。"""
    lines = _quote_snapshot_lines(_ctx(quote_snapshot=_payload()))
    text = "\n".join(lines)

    assert len(text) <= QUOTE_SNAPSHOT_MAX_CHARS
    assert len(text) < 1024


def test_snapshot_rides_into_resume_prompt_too() -> None:
    """续用轮（S1 的 delta 段）同样要带快照——上一轮那份已经过期。"""
    sections = build_resume_sections(_ctx(quote_snapshot=_payload()))
    text = "\n".join(section.text for section in sections)

    assert QUOTE_SNAPSHOT_TITLE in text


# -- 3. 数据缺失 → 带标记，不编造 -------------------------------------------


def test_missing_values_are_marked_not_zeroed() -> None:
    """拿不到的数值渲染成 `—`，绝不写成 0（缺数据不当 0）。"""
    snapshot = _snapshot(
        indexes=(IndexQuote("sh", "上证指数", None, None, None, True),),
        pools=None,
        positions=None,
        watch_hits=(),
        sectors=(),
    )
    text = "\n".join(_quote_snapshot_lines(_ctx(quote_snapshot=snapshot.to_payload())))

    assert "上证指数 — —" in text
    assert "（缺失）" in text
    # 没有的那几组不该凭空出现「涨停 0」「市值 0.00」
    assert "涨停 0" not in text
    assert "市值 0.00" not in text


def test_stale_pool_is_flagged() -> None:
    """三池那一拍过旧 → 明写「陈旧」，不让旧家数看起来像当前家数。"""
    stale_pools = PoolCounts(
        trade_date=PREV,
        captured_at=NOW,
        limit_up_count=40,
        broken_board_count=5,
        limit_down_count=1,
        broken_board_rate=Decimal("0.1111"),
        max_board=3,
        stale=True,
    )
    text = "\n".join(
        _quote_snapshot_lines(_ctx(quote_snapshot=_snapshot(pools=stale_pools).to_payload()))
    )

    assert "**陈旧**" in text


def test_gaps_are_rendered_verbatim() -> None:
    """缺口要原样进 prompt：agent 才知道「不是没异动，是没采到」。"""
    snapshot = _snapshot(gaps=("pools 取数失败（OperationalError）",))
    text = "\n".join(_quote_snapshot_lines(_ctx(quote_snapshot=snapshot.to_payload())))

    assert "缺口：" in text
    assert "pools 取数失败（OperationalError）" in text


def test_empty_positions_render_as_flat_not_missing() -> None:
    """空仓是事实（查询成功、一只都没有），要写出来，不能留白。"""
    flat = PositionSummary(
        count=0,
        market_value=Decimal(0),
        unrealized_pnl=Decimal(0),
        weight=None,
        as_of=None,
        stale=False,
    )
    text = "\n".join(
        _quote_snapshot_lines(_ctx(quote_snapshot=_snapshot(positions=flat).to_payload()))
    )

    assert "- 持仓：空仓" in text


# -- 4. 取数失败 → 降级不崩 -------------------------------------------------


@pytest.mark.asyncio
async def test_port_failure_degrades_to_missing() -> None:
    """port 抛异常 → 用例返回 `missing`（不向上抛），回执不带这一段。"""
    use_case = GetWakeQuoteSnapshot(_FakePort(error=RuntimeError("db down")))

    result = await use_case.execute(agent_id=3, now=NOW)

    assert result.ok is False
    assert result.fact is None
    assert "db down" not in (result.gap or "")  # 只给类型，不把栈信息漏进 prompt
    assert "RuntimeError" in (result.gap or "")
    assert payload_or_none(result) is None


@pytest.mark.asyncio
async def test_empty_snapshot_degrades_to_missing() -> None:
    """五组全空 → 也不下发这一段（回执里连键都没有）。"""
    empty = WakeSnapshot(as_of=NOW, trade_date=DAY, gaps=("库内无当日行情快照",))
    use_case = GetWakeQuoteSnapshot(_FakePort(snapshot=empty))

    result = await use_case.execute(agent_id=3, now=NOW)

    assert result.ok is False
    assert payload_or_none(result) is None


@pytest.mark.asyncio
async def test_prompt_still_builds_when_snapshot_fails() -> None:
    """降级后 prompt 照常生成——快照不能拖垮一次唤醒（需求 5）。"""
    use_case = GetWakeQuoteSnapshot(_FakePort(error=RuntimeError("boom")))
    result = await use_case.execute(agent_id=3, now=NOW)

    prompt = build_prompt(_ctx(quote_snapshot=payload_or_none(result)))

    assert prompt  # 非空
    assert QUOTE_SNAPSHOT_TITLE not in prompt


@pytest.mark.asyncio
async def test_ok_result_carries_payload_and_provenance() -> None:
    """成功时 fact 是五组事实，evidence 说明「只读库、不打上游」。"""
    use_case = GetWakeQuoteSnapshot(_FakePort(snapshot=_snapshot()))

    result = await use_case.execute(agent_id=3, now=NOW)

    assert result.ok is True
    assert result.as_of == NOW
    assert "不打上游" in (result.evidence or "")
    payload = payload_or_none(result)
    assert payload is not None
    assert payload["pools"]["limit_up_count"] == 62
    assert payload["indexes"][0]["key"] == "sh"


@pytest.mark.asyncio
async def test_one_broken_group_does_not_take_down_the_rest() -> None:
    """逐组降级：一组查询炸了，其余组照常返回，失败那组进 `gaps`（savepoint）。"""

    class _Session:
        """只实现 `begin_nested()`；`execute` 由各组自己打桩。"""

        def begin_nested(self) -> Any:
            return _Savepoint()

    class _Savepoint:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: object) -> bool:
            return False  # 不吞异常 → `_group` 的 except 接住

    repo = SqlWakeSnapshotRepository(_Session())  # type: ignore[arg-type]
    gaps: list[str] = []

    async def _boom() -> None:
        raise RuntimeError("index_kline missing")

    async def _fine() -> str:
        return "ok"

    assert await repo._group(gaps, "indexes", _boom) is None
    assert await repo._group(gaps, "pools", _fine) == "ok"
    assert len(gaps) == 1
    assert gaps[0].startswith("indexes 取数失败")
