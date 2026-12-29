"""P17 龙虎榜计分（v6）：三态语义、阈值边界、缺数据 gap、20:30 守卫、健康口径。

能坏才是好测试：每一条都对应一个会改变分数/理由/写库行为的真实故障模式——
把 5% 阈值改成 50%、把缺额当 0、把「未发布」并入「未上榜」、去掉 landed 守卫，
都会让这里的用例变红（故障注入记录见 P17 报告）。
"""
from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.analysis.application.scoring import (
    LHB_BACKFILL_WINDOW_DAYS,
    CandidateSource,
    GetCandidates,
    RefreshCandidates,
    rescore_candidates_after_lhb,
)
from app.analysis.domain import scoring
from app.analysis.domain.scoring import (
    DIM_MAX,
    ENGINE_VERSION,
    LHB_BONUS_MAX,
    LHB_BONUS_MIN,
    LHB_NOT_PUBLISHED_REASON,
    score_lhb,
    score_row,
)
from app.analysis.infrastructure.repository import _lhb_block
from app.shared.kernel.time import to_beijing_iso
from app.system.domain.data_health import TRADE_DATE_TABLES

DAY = date(2026, 12, 4)


def _row(**overrides: Any) -> dict[str, Any]:
    """可打分的完整行（字段口径同 test_analysis_scoring._row）。"""
    base: dict[str, Any] = {
        "code": "600001",
        "name": "测试股",
        "board_count": 3,
        "first_seal": time(9, 31),
        "seal_amount": 2e8,
        "seal_ratio": 0.06,
        "float_cap": 50e8,
        "break_count": 0,
        "turnover_pct": 0.10,
        "sector": "AI",
        "concepts": [{"board_code": "BK1090", "board_name": "机器人概念", "hits": 60}],
        "main_pct": 0.10,
    }
    base.update(overrides)
    return base


def _on_board(net: Any, amount: Any, reason: Any = None) -> dict[str, Any]:
    return {"published": True, "net_buy": net, "accum_amount": amount, "reason": reason}


# ---------------------------------------------------------------- 纯函数边界


@pytest.mark.parametrize(
    ("net", "amount", "expected"),
    [
        (Decimal("50000.00"), Decimal("1000000.00"), LHB_BONUS_MAX),  # 恰好 5.0000%，必须命中
        # 十进制上恰好 5%、二进制浮点不友好（225523.56 × 20 == 4510471.2 精确成立）：
        # 阈值判定必须走 Decimal 精确比较，float 除法会落在 0.05 下侧漏判。
        (Decimal("225523.56"), Decimal("4510471.2"), LHB_BONUS_MAX),
        (Decimal("50000.10"), Decimal("1000000.00"), LHB_BONUS_MAX),  # 5.0001%
        (50001.0, 1_000_000.0, LHB_BONUS_MAX),
        (Decimal("49999.00"), Decimal("1000000.00"), 0.0),  # 4.9999% 不命中
        (Decimal("1000000.00"), Decimal("1000000.00"), LHB_BONUS_MAX),  # 100% 仍是满分上限
        (Decimal("0.01"), Decimal("1000000.00"), 0.0),
    ],
)
def test_score_lhb_ratio_boundary(net: Any, amount: Any, expected: float) -> None:
    score, reasons = score_lhb(_on_board(net, amount))
    assert score == expected
    assert len(reasons) == 1  # 已上榜必有一条比值说明（与「未上榜」的无说明 0 区分）
    assert ("加分 +" in reasons[0]) == (expected > 0)


@pytest.mark.parametrize(
    ("net", "amount", "shown"),
    [
        # 4.999% 向下截断显示 4.99%——四舍五入会显示「5.00%，未达 5%」自相矛盾
        (Decimal("49999.00"), Decimal("1000000.00"), "4.99%"),
        # 真库 000066@2026-12-04 实值：4.9539%，`.1%` 会四舍五入成 5.0%（评审对抗 P2-1 的现场）
        (Decimal("166287885.05"), Decimal("3356695633.00"), "4.95%"),
        (Decimal("-120000.00"), Decimal("1000000.00"), "-12.00%"),
    ],
)
def test_score_lhb_below_threshold_text_never_reads_as_five_percent(
    net: Decimal, amount: Decimal, shown: str
) -> None:
    """低于 5% 的理由文案不得显示成 5.00%——reasons 是 agent 判断的直接输入。"""
    score, reasons = score_lhb(_on_board(net, amount))
    assert score == 0.0
    assert reasons and shown in reasons[0]
    assert "5.00%" not in reasons[0]


def test_score_lhb_hit_reason_shows_ratio_with_two_decimals() -> None:
    score, reasons = score_lhb(_on_board(Decimal("80000.00"), Decimal("1000000.00")))
    assert score == LHB_BONUS_MAX
    assert reasons and "8.00%" in reasons[0] and "加分 +10" in reasons[0]


def test_score_lhb_three_states_are_distinguishable() -> None:
    not_listed_score, not_listed_reasons = score_lhb(None)  # 已发布、未上榜：真 0、无说明
    unpublished_score, unpublished_reasons = score_lhb({"published": False})
    listed_score, listed_reasons = score_lhb(
        _on_board(Decimal("10000.00"), Decimal("1000000.00"))
    )

    assert not_listed_score == unpublished_score == listed_score == 0.0
    assert not_listed_reasons == []
    assert unpublished_reasons == [LHB_NOT_PUBLISHED_REASON]
    assert "未发布" in LHB_NOT_PUBLISHED_REASON
    assert listed_reasons and "未达" in listed_reasons[0]
    # 三态在 reasons 上两两不同——「还没落库」不能被读成「没上榜」
    assert not_listed_reasons != unpublished_reasons != listed_reasons


@pytest.mark.parametrize(
    ("lhb", "needle"),
    [
        (_on_board(Decimal("50000.00"), None), "成交额缺失"),
        (_on_board(Decimal("50000.00"), Decimal(0)), "成交额缺失或为 0"),
        (_on_board(Decimal("50000.00"), Decimal(-1)), "成交额缺失或为 0"),
        (_on_board(None, Decimal("1000000.00")), "净买额缺失"),
    ],
)
def test_score_lhb_missing_fields_are_gap_not_silent_zero(
    lhb: dict[str, Any], needle: str
) -> None:
    """adapter 把缺额写成 0（`_dec(...) or Decimal(0)`）：评分侧必须出 gap 说明，不得无声 0 分。"""
    score, reasons = score_lhb(lhb)
    assert score == 0.0
    assert reasons and needle in reasons[0]


@pytest.mark.parametrize(
    "value",
    [
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-Infinity"),
        "NaN",
        "Infinity",
        float("nan"),
        float("inf"),
    ],
)
def test_score_lhb_non_finite_values_are_gap_not_crash(value: Any) -> None:
    """NaN/±Infinity 脏值按缺失处理，不得抛 InvalidOperation 把整轮评分打挂。

    评审二轮必修：``Decimal('NaN')`` 参与 ``>=`` 比较会抛 decimal.InvalidOperation，
    上游只要落进一条脏值，15:35/20:30 打分整批失败并被调度每 20s 重试。``_dec`` 用
    ``is_finite()`` 兜底后，非有限值走与 None/0 相同的 gap 理由（不按未上榜处理）。
    """
    for lhb, needle in (
        (_on_board(value, Decimal("1000000.00")), "净买额缺失"),
        (_on_board(Decimal("50000.00"), value), "成交额缺失或为 0"),
    ):
        score, reasons = score_lhb(lhb)
        assert score == 0.0
        assert reasons and needle in reasons[0], f"{value!r} 未走 gap 理由：{reasons}"


def test_score_lhb_net_sell_gets_no_penalty_but_a_reason() -> None:
    score, reasons = score_lhb(_on_board(Decimal("-120000.00"), Decimal("1000000.00")))
    assert score == 0.0
    assert reasons and "不扣分" in reasons[0] and "-12.00%" in reasons[0]


def test_score_lhb_zero_net_is_not_a_hit() -> None:
    score, reasons = score_lhb(_on_board(Decimal(0), Decimal("1000000.00")))
    assert score == 0.0
    assert reasons and "净买为 0" in reasons[0]


# ---------------------------------------------------------------- 窗口标注（item 60）


@pytest.mark.parametrize(
    ("reason", "window"),
    [
        # 真库 primary 原因原样（2026-12-09 全量核对）：两类多日榜 + 一类单日榜 + 严重异常累计
        ("连续三个交易日内，涨幅偏离值累计达到20%的证券", "连续榜累计"),
        ("非S证券连续三个交易日内收盘价格涨幅偏离值累计达到20%的证券", "连续榜累计"),
        ("北交所股票连续3个交易日内日收盘价涨跌幅偏离值累计达到+40%(-40%)", "连续榜累计"),
        ("严重异常期间日收盘价格跌幅偏离值累计达到50%的证券", "连续榜累计"),
        ("有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券", "单日榜"),
        ("当日换手率达到20%的前5只股票", "单日榜"),
        ("日振幅值达到15%的前5只证券", "单日榜"),
        # 原因缺失 / 空串：按单日处理并注明（不臆造多日窗口）
        (None, "单日榜·原因缺失，按单日处理"),
        ("", "单日榜·原因缺失，按单日处理"),
        ("   ", "单日榜·原因缺失，按单日处理"),
    ],
)
def test_lhb_window_text_classifies_reason(reason: Any, window: str) -> None:
    assert scoring.lhb_window_text(reason) == window


def test_lhb_missing_reason_label_does_not_nest_parentheses() -> None:
    """原因缺失的标注会被模板包进「龙虎榜（…）」，不得再嵌套一层括号（评审 P3）。"""
    _, reasons = score_lhb(_on_board(Decimal("80000.00"), Decimal("1000000.00")))
    assert reasons
    assert "单日榜·原因缺失" in reasons[0]
    assert "（单日榜（" not in reasons[0]
    assert "（（" not in reasons[0]


@pytest.mark.parametrize(
    ("reason", "window"),
    [
        ("连续三个交易日内，涨幅偏离值累计达到20%的证券", "连续榜累计"),
        ("日涨幅偏离值达到7%的前5只证券", "单日榜"),
        (None, "单日榜·原因缺失，按单日处理"),
    ],
)
def test_score_lhb_reason_annotates_window_without_changing_score(
    reason: Any, window: str
) -> None:
    """命中与未命中的理由都要带窗口标注；同一输入换 reason 只改文案、不改分数。"""
    hit = _on_board(Decimal("80000.00"), Decimal("1000000.00"), reason)
    miss = _on_board(Decimal("40000.00"), Decimal("1000000.00"), reason)

    hit_score, hit_reasons = score_lhb(hit)
    miss_score, miss_reasons = score_lhb(miss)

    assert hit_score == LHB_BONUS_MAX  # 窗口不参与计分
    assert miss_score == 0.0
    assert hit_reasons and f"龙虎榜（{window}）" in hit_reasons[0]
    assert miss_reasons and f"龙虎榜（{window}）" in miss_reasons[0]
    # 分数与窗口无关：三种 reason 下命中/未命中分数完全一致
    assert score_lhb(_on_board(Decimal("80000.00"), Decimal("1000000.00")))[0] == hit_score
    assert score_lhb(_on_board(Decimal("40000.00"), Decimal("1000000.00")))[0] == miss_score


def test_lhb_rollback_switch_zeroes_the_dim(monkeypatch: pytest.MonkeyPatch) -> None:
    """紧急止血闸：LHB_BONUS_ENABLED=False 时命中票、未发布态都不加分。

    关闭态是「分数回到纯 8 维 + 资金流」的应急口径：已上榜/未发布在 reasons 上都收敛为
    「未启用」；真正回滚须整片 revert（版本号/前端刻度/文案不随开关动，见常量注释）。
    """
    monkeypatch.setattr(scoring, "LHB_BONUS_ENABLED", False)
    assert score_lhb(_on_board(Decimal("100000.00"), Decimal("1000000.00"))) == (
        0.0,
        ["龙虎榜修正未启用"],
    )
    assert score_lhb({"published": False}) == (0.0, ["龙虎榜修正未启用"])
    assert score_lhb(None) == (0.0, [])


def test_dim_max_version_and_retained_penalty_constant() -> None:
    assert ENGINE_VERSION == "v6"
    assert DIM_MAX["lhb"] == 10.0
    # 净卖惩罚保留但未启用（本片只加分），常量值不改——后续评估时可直接接线
    assert LHB_BONUS_MIN == -8.0


def test_score_row_adds_lhb_bonus_and_pseudo_dragon_scales_it() -> None:
    base = _row()
    hit = _row(lhb=_on_board(Decimal("80000.00"), Decimal("1000000.00")))
    plain = score_row(base, max_board=3, sector_n={"AI": 5}, concept_max=60)
    scored = score_row(hit, max_board=3, sector_n={"AI": 5}, concept_max=60)
    assert plain is not None and scored is not None
    assert plain["dims"]["lhb"] == 0.0
    assert scored["dims"]["lhb"] == LHB_BONUS_MAX
    assert scored["score"] == pytest.approx(plain["score"] + LHB_BONUS_MAX, abs=0.01)
    assert any("加分" in reason for reason in scored["reasons"])

    # 伪龙头在 sum(dims) 之后整体 ×0.8，所以 LHB 的 +10 也只进 8 分——口径锁死，防止
    # 后续把 LHB 挪到折扣之后再加。
    pseudo = _row(board_count=4, break_count=2)
    pseudo_hit = _row(board_count=4, break_count=2, lhb=_on_board(Decimal("80000.00"), Decimal("1000000.00")))
    pseudo_plain = score_row(pseudo, max_board=5, sector_n={"AI": 5}, concept_max=60)
    pseudo_scored = score_row(pseudo_hit, max_board=5, sector_n={"AI": 5}, concept_max=60)
    assert pseudo_plain is not None and pseudo_scored is not None
    assert pseudo_plain["role"] == "伪龙头"
    assert pseudo_scored["score"] == pytest.approx(
        pseudo_plain["score"] + LHB_BONUS_MAX * 0.8, abs=0.01
    )


# ---------------------------------------------------------------- 仓储装配（三态）


def test_lhb_block_three_states() -> None:
    record = SimpleNamespace(
        net_buy=Decimal("1.00"),
        accum_amount=Decimal("10.00"),
        reason="连续三个交易日内，涨幅偏离值累计达到20%的证券",
    )
    # 派生统计行现在只作「该票确实上过榜」的存在性判据，不再携带四净额
    stat = SimpleNamespace(trade_date=DAY, code="600001")

    assert _lhb_block(None, None, published=False) == {"published": False}
    assert _lhb_block(None, None, published=True) is None

    block = _lhb_block(record, stat, published=True)
    assert block == {
        "published": True,
        "net_buy": Decimal("1.00"),
        "accum_amount": Decimal("10.00"),
        "reason": record.reason,
    }  # 四净额已删（无消费方），块里只有三态标记 + 两个计分量 + 窗口判据

    # 派生统计缺失但 primary 记录在：仍算已上榜，计分字段与窗口判据不丢
    only_record = _lhb_block(record, None, published=True)
    assert only_record is not None and only_record["net_buy"] == Decimal("1.00")
    assert only_record["reason"] == record.reason

    # 只有派生行、没有 primary 记录：已上榜但两量缺失 → 评分为 gap 理由（不是无声 0）
    only_stat = _lhb_block(None, stat, published=True)
    assert only_stat is not None and only_stat["net_buy"] is None
    assert only_stat["reason"] is None  # 原因未知 → 评分侧按单日处理并注明


# ---------------------------------------------------------------- 用例层（未发布 vs 已发布）


class _FakeSource:
    def __init__(self, source: CandidateSource) -> None:
        self._source = source
        self.load_calls: list[tuple[date, date | None]] = []

    async def load(
        self, trade_date: date, *, concept_as_of: date | None = None
    ) -> CandidateSource:
        self.load_calls.append((trade_date, concept_as_of))
        return self._source


class _FakeRepository:
    def __init__(self, scored_at: datetime | None = None) -> None:
        self.items: list[dict[str, Any]] = []
        self.replaced: list[tuple[date, list[dict[str, Any]]]] = []
        self.committed = 0
        self._scored_at = scored_at

    async def replace(self, trade_date: date, items: list[dict[str, Any]]) -> int:
        self.replaced.append((trade_date, items))
        self.items = items
        return len(items)

    async def list(self, trade_date: date, role: str | None = None) -> list[dict[str, Any]]:
        return self.items

    async def get(self, trade_date: date, code: str) -> dict[str, Any] | None:
        return next((item for item in self.items if item["code"] == code), None)

    async def latest_trade_date(self) -> date | None:
        return DAY if self.items else None

    async def scored_at(self, trade_date: date) -> datetime | None:
        return self._scored_at

    async def commit(self) -> None:
        self.committed += 1


def _source(lhb: dict[str, Any] | None, *, published: bool) -> CandidateSource:
    return CandidateSource(
        max_board=3,
        sector_counts={"AI": 5},
        concept_counts={"BK1090": 60},
        rows=[_row(lhb=lhb)],
        lhb_published=published,
    )


async def test_refresh_unpublished_day_scores_without_lhb_and_says_so() -> None:
    repo = _FakeRepository()
    result = await RefreshCandidates(
        _FakeSource(_source({"published": False}, published=False)), repo
    ).execute(DAY)

    assert result["lhb_published"] is False
    item = repo.replaced[0][1][0]
    assert item["dims"]["lhb"] == 0.0
    assert item["engine_version"] == "v6"
    assert any("未发布" in reason for reason in item["reasons"])


async def test_refresh_published_day_includes_lhb_bonus() -> None:
    repo = _FakeRepository()
    result = await RefreshCandidates(
        _FakeSource(
            _source(
                _on_board(Decimal("80000.00"), Decimal("1000000.00")), published=True
            )
        ),
        repo,
    ).execute(DAY)

    assert result["lhb_published"] is True
    item = repo.replaced[0][1][0]
    assert item["dims"]["lhb"] == LHB_BONUS_MAX
    assert not any("未发布" in reason for reason in item["reasons"])
    assert any("加分 +" in reason for reason in item["reasons"])


# ---------------------------------------------------------------- 20:30 重评分 + 晚到补扫

# 场景锚定 2026-12-01→02（真实晚到案例）：T 日榜 T+1 12:46 才落库，T+1 20:30 的任务补分。
TODAY = date(2026, 12, 2)
LATE_DAY = date(2026, 12, 1)
AT_1535 = datetime(2026, 12, 1, 15, 35)
LATE_INGESTED_AT = datetime(2026, 12, 2, 12, 46)
RUN_AT = datetime(2026, 12, 2, 20, 30)


class _FakeLhbBackfill:
    """`LhbBackfillPort` 假实现：按日回答 primary 发布时刻 / 候选评分时刻 / 窗口取日 / 成分快照。

    `published_at` 的值语义与真仓储一致：None = 该日无 primary 行（未发布，**哪怕还有
    非 primary 行**）。`recent` 按 `before` 过滤并按 `limit` 倒序截断，模拟 SQL 的
    `DISTINCT trade_date ... WHERE is_primary ORDER BY trade_date DESC LIMIT n`（真仓储只
    返回已发布日；「非 primary 日」用例直接构造 recent 验证端口契约的防御分支）。
    `snapshots` 以**交易日期**为键：该交易日 15:35 计划首评时点可用的最近完整概念成分
    快照日（None = 无快照）——稳定锚点语义与真仓储一致，不随补扫写库时刻漂移（F9）。
    """

    def __init__(
        self,
        *,
        published_at: dict[date, datetime | None],
        recent: list[date],
        scored_at: dict[date, datetime] | None = None,
        snapshots: dict[date, date] | None = None,
    ) -> None:
        self.published_at = published_at
        self.recent = sorted(recent, reverse=True)
        self.scored_at: dict[date, datetime] = dict(scored_at or {})
        self.snapshots: dict[date, date] = dict(snapshots or {})
        self.recent_calls: list[tuple[date, int]] = []
        self.published_calls: list[date] = []
        self.snapshot_calls: list[date] = []

    async def recent_lhb_dates(self, *, before: date, limit: int) -> list[date]:
        self.recent_calls.append((before, limit))
        return [day for day in self.recent if day < before][:limit]

    async def lhb_primary_published_at(self, trade_date: date) -> datetime | None:
        self.published_calls.append(trade_date)
        return self.published_at.get(trade_date)

    async def candidates_scored_at(self, trade_date: date) -> datetime | None:
        return self.scored_at.get(trade_date)

    async def concept_snapshot_as_of(self, *, trade_date: date) -> date | None:
        self.snapshot_calls.append(trade_date)
        return self.snapshots.get(trade_date)


class _RefreshSpy:
    """`refresh` 假实现：走真实 `RefreshCandidates`（假 source/repo），记录
    `(day, concept_as_of)`，并在重写后把 `scored_at` 前移——生产里
    `candidates.ingested_at=now()`，重算后 `scored_at` 自然更新。"""

    def __init__(
        self, repo: _FakeRepository, backfill: _FakeLhbBackfill, *, run_at: datetime
    ) -> None:
        self.repo = repo
        self.backfill = backfill
        self.run_at = run_at
        self.source = _FakeSource(
            _source(_on_board(Decimal("80000.00"), Decimal("1000000.00")), published=True)
        )
        self._refresh = RefreshCandidates(self.source, repo)
        self.calls: list[tuple[date, date | None]] = []

    async def __call__(
        self, day: date, *, concept_as_of: date | None = None
    ) -> dict[str, Any]:
        self.calls.append((day, concept_as_of))
        result = await self._refresh.execute(day, concept_as_of=concept_as_of)
        self.backfill.scored_at[day] = self.run_at
        return result


async def test_rescore_today_landed_refreshes_today() -> None:
    """当日 primary 已发布：保持既有语义，覆盖重评当日。

    今天**不用**历史成分快照（`concept_as_of=None`，沿用当前成分）：今天就是最新观测日，
    as-of 快照只用于历史日补扫；条目记录重算前后的 scored_at。
    """
    repo = _FakeRepository()
    backfill = _FakeLhbBackfill(
        published_at={TODAY: datetime(2026, 12, 2, 19, 20)},
        recent=[],
        scored_at={TODAY: datetime(2026, 12, 2, 15, 35)},
    )
    refresh = _RefreshSpy(repo, backfill, run_at=RUN_AT)

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert [day for day, _ in repo.replaced] == [TODAY]
    assert refresh.calls == [(TODAY, None)]
    today = result["days"][0]
    assert (today["scope"], today["outcome"], today["reason"]) == ("today", "refreshed", "landed")
    assert today["scored_at_before"] == to_beijing_iso(datetime(2026, 12, 2, 15, 35))
    assert today["scored_at_after"] == to_beijing_iso(RUN_AT)
    assert today["scored_at"] == today["scored_at_after"]
    assert result["refreshed"] == [TODAY.isoformat()]
    assert result["partial"] is False


async def test_rescore_backfills_late_day_even_when_today_unpublished() -> None:
    """ⓒ 回归：T 日榜 T+1 12:46 才落库 → T+1 20:30 必须把 T 日补上。

    今天的「未发布」不得挡住补扫（旧实现只判今天、skip 后当天不再重试）。
    T 日候选 scored_at=15:35 < 榜单 ingested_at=12:46（次日），判 stale → 覆盖重算。
    补扫用该交易日 **15:35 计划首评时点**的 as-of 概念成分快照（F1/F9）：不是当前成分。
    """
    repo = _FakeRepository()
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )
    refresh = _RefreshSpy(repo, backfill, run_at=RUN_AT)

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=refresh, log=logs.append
    )

    assert [day for day, _ in repo.replaced] == [LATE_DAY]
    assert backfill.scored_at[LATE_DAY] == RUN_AT  # 重写后 scored_at 前移
    # F9：补扫按交易日 15:35 稳定锚点取快照（端口入参是交易日期），把快照日
    # 作为 concept_as_of 传给重算——不随候选写库时刻漂移。
    assert backfill.snapshot_calls == [LATE_DAY]
    assert refresh.calls == [(LATE_DAY, LATE_DAY)]
    late = result["days"][1]
    assert (late["scope"], late["outcome"], late["reason"]) == ("backfill", "refreshed", "stale")
    assert late["scored"] == 1 and late["saved"] == 1
    assert any(LATE_DAY.isoformat() in line and "补扫" in line for line in logs)
    assert any("未发布" in line and "primary" in line for line in logs)


async def test_rescore_backfill_rerun_after_refresh_is_noop() -> None:
    """幂等：补算后 scored_at 已晚于榜单落库时刻，再跑同一任务不得 delete+insert。"""
    repo = _FakeRepository()
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )
    refresh = _RefreshSpy(repo, backfill, run_at=RUN_AT)

    await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)
    assert [day for day, _ in repo.replaced] == [LATE_DAY]

    repo.replaced.clear()
    second = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert repo.replaced == []
    late = second["days"][1]
    assert (late["outcome"], late["reason"]) == ("skipped", "fresh")


async def test_rescore_backfill_skips_fresh_day_without_writes() -> None:
    """未晚到：候选评分晚于榜单入库 → 不重算（no-op，不做无谓 delete+insert）。"""
    repo = _FakeRepository()
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: datetime(2026, 12, 2, 20, 30)},
    )

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=_RefreshSpy(repo, backfill, run_at=RUN_AT)
    )

    assert repo.replaced == []
    assert backfill.snapshot_calls == []  # fresh 不查成分快照
    late = result["days"][1]
    assert (late["outcome"], late["reason"]) == ("skipped", "fresh")
    assert result["refreshed"] == []


async def test_rescore_backfill_non_primary_only_day_is_unpublished_not_rewritten() -> None:
    """ⓑ 回归：该日只有非 primary 行 → 视为未发布，不重写、结果不得记成功。

    旧实现用 `lhb_landed`（任意一行即真）过门禁，会按「未发布态」重写当日候选并把
    任务记成功；新口径统一为「存在 primary 行」。
    """
    repo = _FakeRepository()
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: None},  # 假端口按 primary 判据回答：非 primary 行不算发布
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
    )

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=_RefreshSpy(repo, backfill, run_at=RUN_AT),
        log=logs.append,
    )

    assert repo.replaced == []
    late = result["days"][1]
    assert (late["outcome"], late["reason"]) == ("skipped", "unpublished")
    assert LATE_DAY.isoformat() not in result["refreshed"]
    assert any("未发布" in line and "primary" in line for line in logs)


async def test_rescore_backfill_skips_day_never_scored() -> None:
    """补扫日从未评分（scored_at=None）：skip/never_scored，不补建历史候选。

    为什么保持跳过：F9 稳定锚点后，从未评分的日子技术上可选出「假如 15:35 首评」的
    成分快照，但该日没有首评基线——补建等于新建历史候选行（含非概念维的整体口径），
    超出「晚到兜底」职责；避免无基线补建，历史新建行走 `system.data_repair` / 人工
    `scripts.backfill_candidates_ratio`，不在 20:30 任务里静默补建。
    """
    repo = _FakeRepository()
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT}, recent=[LATE_DAY], scored_at={}
    )

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=_RefreshSpy(repo, backfill, run_at=RUN_AT),
        log=logs.append,
    )

    assert repo.replaced == []  # 不补建历史候选
    late = result["days"][1]
    assert (late["scope"], late["outcome"], late["reason"]) == (
        "backfill",
        "skipped",
        "never_scored",
    )
    assert LATE_DAY.isoformat() not in result["refreshed"]
    assert backfill.snapshot_calls == []  # never_scored 不问快照（无首评基线，保持跳过）
    assert any("never_scored" in line or "从未评分" in line for line in logs)


async def test_rescore_switch_off_skips_today_and_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """紧急止血闸关闭时整体跳过（含补扫）——不查端口、不重写任何一日。"""
    from app.analysis.domain import scoring as scoring_module

    monkeypatch.setattr(scoring_module, "LHB_BONUS_ENABLED", False)
    repo = _FakeRepository()
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
    )
    logs: list[str] = []

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=_RefreshSpy(repo, backfill, run_at=RUN_AT),
        log=logs.append,
    )

    assert result == {
        "trade_date": TODAY.isoformat(),
        "skipped": "lhb_bonus_disabled",
        "days": [],
    }
    assert repo.replaced == []
    assert backfill.recent_calls == [] and backfill.published_calls == []
    assert logs and "LHB 计分已关闭" in logs[0]


async def test_rescore_backfill_window_leaves_older_late_day_untouched() -> None:
    """窗口边界：只补扫最近 N 个已发布 LHB 交易日，更早的晚到日不动。"""
    in_window = [date(2026, 12, 1), date(2026, 11, 28), date(2026, 11, 27)]
    outside = date(2026, 11, 26)
    repo = _FakeRepository()
    backfill = _FakeLhbBackfill(
        published_at={day: LATE_INGESTED_AT for day in [*in_window, outside]},
        recent=[*in_window, outside],
        scored_at={day: AT_1535 for day in [*in_window, outside]},
        snapshots={day: LATE_DAY for day in in_window},
    )

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=_RefreshSpy(repo, backfill, run_at=RUN_AT)
    )

    assert backfill.recent_calls == [(TODAY, LHB_BACKFILL_WINDOW_DAYS)]
    assert outside not in [day for day, _ in repo.replaced]
    scanned = {entry["trade_date"] for entry in result["days"] if entry["scope"] == "backfill"}
    assert scanned == {day.isoformat() for day in in_window}
    assert all(day.isoformat() in scanned for day, _ in repo.replaced)


async def test_rescore_backfill_without_concept_snapshot_skips_day() -> None:
    """F1：补扫日没有 as-of 概念成分快照 → skip/no_snapshot，不重写（不拿当前成分倒填）。

    没有快照就没有「该交易日 15:35 的成分口径」，重算会把概念维按当前成分改写
    （实测 12-02 重算 45/73 行 concept 变化）。宁可跳过并点名，等快照回补或人工处理。
    """
    repo = _FakeRepository()
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={},  # 无该评分时刻的完整快照
    )
    refresh = _RefreshSpy(repo, backfill, run_at=RUN_AT)

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=refresh, log=logs.append
    )

    assert repo.replaced == []
    assert refresh.calls == []
    assert backfill.snapshot_calls == [LATE_DAY]
    late = result["days"][1]
    assert (late["scope"], late["outcome"], late["reason"]) == (
        "backfill",
        "skipped",
        "no_snapshot",
    )
    assert LATE_DAY.isoformat() not in result["refreshed"]
    assert any("no_snapshot" in line or "快照" in line for line in logs)


async def test_rescore_backfill_isolates_day_errors_and_continues() -> None:
    """F2：某补扫日 refresh 抛异常 → 记 error 条目、继续跑后面的日、任务不抛。

    旧实现异常直接冒泡：调度器每 20s 重跑整个任务，反复重写今天、后面的补扫日永远
    轮不到（head-of-line）。隔离后单日失败只损失那一天，整体标 partial。
    """
    bad_day = LATE_DAY
    good_day = date(2026, 11, 28)  # 排在 bad_day 之后处理（倒序）
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={bad_day: LATE_INGESTED_AT, good_day: LATE_INGESTED_AT},
        recent=[bad_day, good_day],
        scored_at={bad_day: AT_1535, good_day: AT_1535},
        snapshots={bad_day: LATE_DAY, good_day: LATE_DAY},
    )
    refreshed: list[date] = []

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        if day == bad_day:
            raise RuntimeError("boom")
        refreshed.append(day)
        backfill.scored_at[day] = RUN_AT
        return {"trade_date": day.isoformat(), "scored": 1, "saved": 1, "gap": None}

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=refresh, log=logs.append
    )

    assert refreshed == [good_day]  # 后面的日照常处理
    bad_entry = next(e for e in result["days"] if e["trade_date"] == bad_day.isoformat())
    assert (bad_entry["scope"], bad_entry["outcome"], bad_entry["reason"]) == (
        "backfill",
        "error",
        "error",
    )
    assert bad_entry["error"] == "RuntimeError: boom"
    good_entry = next(e for e in result["days"] if e["trade_date"] == good_day.isoformat())
    assert (good_entry["outcome"], good_entry["reason"]) == ("refreshed", "stale")
    assert result["refreshed"] == [good_day.isoformat()]
    assert result["partial"] is True
    assert any(bad_day.isoformat() in line and "RuntimeError" in line for line in logs)


async def test_rescore_today_error_does_not_block_backfill() -> None:
    """F2：今天 refresh 抛异常同样隔离——记 error 条目，补扫照常进行。"""
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        if day == TODAY:
            raise RuntimeError("today boom")
        backfill.scored_at[day] = RUN_AT
        return {"trade_date": day.isoformat(), "scored": 1, "saved": 1, "gap": None}

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    today_entry = next(e for e in result["days"] if e["trade_date"] == TODAY.isoformat())
    assert (today_entry["scope"], today_entry["outcome"], today_entry["reason"]) == (
        "today",
        "error",
        "error",
    )
    assert today_entry["error"] == "RuntimeError: today boom"
    assert result["refreshed"] == [LATE_DAY.isoformat()]  # 补扫不被今天的异常拖住
    assert result["partial"] is True


async def test_rescore_gap_results_are_not_reported_as_refreshed() -> None:
    """F3：`RefreshCandidates` 返回 gap（未写库）→ outcome=gap，不进 refreshed。

    gap = 当日 emotion_daily/涨停池未就绪，一行都没写；旧实现仍记 refreshed 并在日志写
    「覆盖重算 0 行」，把「数据未就绪」表达成「已重算」。今天与补扫两支都要如实标注。
    """
    gap = "当日 emotion_daily 未就绪（涨停池/情绪需 15:05 后计算），候选池未生成"
    logs: list[str] = []
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        return {"trade_date": day.isoformat(), "scored": 0, "saved": 0, "gap": gap}

    result = await rescore_candidates_after_lhb(
        TODAY, lhb=backfill, refresh=refresh, log=logs.append
    )

    today_entry = result["days"][0]
    assert (today_entry["outcome"], today_entry["reason"]) == ("gap", "gap")
    assert today_entry["gap"] == gap
    late_entry = result["days"][1]
    assert (late_entry["outcome"], late_entry["reason"]) == ("gap", "gap")
    assert late_entry["gap"] == gap
    assert result["refreshed"] == []
    assert result["partial"] is False  # gap 不是异常
    assert any(gap in line for line in logs)  # 日志点名 gap 文案


# ---------------------------------------------------------------- 全盘失败可见性（F10）


async def test_rescore_all_attempted_days_failing_returns_failure() -> None:
    """F10：今天与补扫日**全部**重算失败 → 结果带 `failure`，调度器记 error。

    按日隔离不能把系统性失败掩盖成任务的 ok：daily 任务的调度器只消费 `failure`
    （`_terminal_failure`），不读 `partial`。全部尝试日都 error 时必须给顶层 failure；
    `_run` 先置 `_done` 再读 failure，因此记 error 且**不会** 20s 重跑（F2 隔离语义不变）。
    """
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        raise RuntimeError("systemic boom")

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert result["partial"] is True
    assert result["refreshed"] == []
    assert result["failure"] == "全部 2 个候选重算日失败（partial 见 days）"
    assert [entry["outcome"] for entry in result["days"]] == ["error", "error"]


async def test_rescore_single_attempted_day_failing_returns_failure() -> None:
    """F10：今天未发布、唯一尝试的补扫日失败 → 全部尝试日（1 个）都是 error → failure。"""
    backfill = _FakeLhbBackfill(
        published_at={LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        raise RuntimeError("boom")

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert result["failure"] == "全部 1 个候选重算日失败（partial 见 days）"
    assert [entry["outcome"] for entry in result["days"]] == ["skipped", "error"]


async def test_rescore_mixed_success_keeps_partial_without_failure() -> None:
    """F10：混合成功/失败 → partial=True、**不**加 failure（单日失败不升级为任务级错误）。"""
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        if day == LATE_DAY:
            raise RuntimeError("boom")
        return {"trade_date": day.isoformat(), "scored": 1, "saved": 1, "gap": None}

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert result["partial"] is True
    assert result["refreshed"] == [TODAY.isoformat()]
    assert "failure" not in result


async def test_rescore_today_success_backfill_all_failing_keeps_partial_only() -> None:
    """F10：今天成功 + 补扫全失败 → partial=True、不加 failure（有成功日即非全盘失败）。"""
    backfill = _FakeLhbBackfill(
        published_at={TODAY: RUN_AT, LATE_DAY: LATE_INGESTED_AT},
        recent=[LATE_DAY],
        scored_at={LATE_DAY: AT_1535},
        snapshots={LATE_DAY: LATE_DAY},
    )

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        if day == LATE_DAY:
            raise RuntimeError("boom")
        return {"trade_date": day.isoformat(), "scored": 1, "saved": 1, "gap": None}

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert result["partial"] is True
    assert result["refreshed"] == [TODAY.isoformat()]
    assert "failure" not in result


async def test_rescore_all_skipped_has_no_failure() -> None:
    """F10：「至少尝试了一个日」才判 failure——全部跳过（无重算）不得记失败。"""
    backfill = _FakeLhbBackfill(published_at={}, recent=[], scored_at={})

    async def refresh(day: date, *, concept_as_of: date | None = None) -> dict[str, Any]:
        raise AssertionError("不应重算任何一天")

    result = await rescore_candidates_after_lhb(TODAY, lhb=backfill, refresh=refresh)

    assert result["partial"] is False
    assert result["refreshed"] == []
    assert "failure" not in result
    assert [entry["outcome"] for entry in result["days"]] == ["skipped"]


# ---------------------------------------------------------------- 新鲜度（as_of / scored_at）


async def test_get_candidates_as_of_is_snapshot_and_scored_at_is_write_time() -> None:
    """as_of 是事实时点（涨停池完整时点 15:05），写库时刻走 fact.scored_at。

    评审 F1：不拿 max(ingested_at) 冒充 as_of——历史重算会把它漂移到重算日；
    `docs/standards/api-contract.md` 的时间总则与 `docs/time-semantics.md` 都要求
    as_of 描述数据反映的时刻。
    """
    scored_at = datetime.fromisoformat("2026-12-04T20:31:00+08:00")
    repo = _FakeRepository(scored_at=scored_at)
    await RefreshCandidates(_FakeSource(_source(None, published=True)), repo).execute(DAY)

    result = await GetCandidates(repo).execute(DAY)

    assert result.ok
    assert result.as_of is not None
    assert result.as_of.date() == DAY
    assert (result.as_of.hour, result.as_of.minute) == (15, 5)  # 快照时点，不是 20:31
    assert result.fact["scored_at"] == scored_at.isoformat()  # 写库时刻靠 scored_at 表达


async def test_get_candidates_scored_at_none_serializes_to_null() -> None:
    """端口类型允许 None（生产不可达：candidates.ingested_at NOT NULL + server_default）。

    锁的是序列化健壮性：scored_at 缺失只让该字段为 null，as_of 仍是快照时点。
    """
    repo = _FakeRepository(scored_at=None)
    await RefreshCandidates(_FakeSource(_source(None, published=True)), repo).execute(DAY)

    result = await GetCandidates(repo).execute(DAY)

    assert result.ok
    assert result.fact["scored_at"] is None
    assert result.as_of is not None and result.as_of.date() == DAY


def test_candidates_health_spec_stays_date_based() -> None:
    """20:30 重评分改写同日行（ingested_at 变新）不得引起健康误报。

    数据健康对 `candidates` 按 `trade_date` 判新鲜度、且无发布时点门槛——同日覆盖写
    不改变 trade_date，16:30 新鲜度守卫与看板都不会因此多报。若有人把这张表改成
    ingested_at 口径或加 publish_after，这条会红。
    """
    spec = next(item for item in TRADE_DATE_TABLES if item.table == "candidates")
    assert spec.date_column == "trade_date"
    assert spec.publish_after is None
    assert spec.allowed_lag_days == 0
