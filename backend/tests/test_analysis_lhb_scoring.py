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
    CandidateSource,
    GetCandidates,
    RefreshCandidates,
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
from app.main import rescore_candidates_after_lhb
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

    async def load(self, trade_date: date) -> CandidateSource:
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


# ---------------------------------------------------------------- 20:30 守卫


async def test_rescore_guard_skips_and_keeps_1535_rows_when_lhb_not_landed() -> None:
    repo = _FakeRepository()
    refresh = RefreshCandidates(_FakeSource(_source(None, published=True)), repo)
    logs: list[str] = []

    async def landed(_: date) -> bool:
        return False

    result = await rescore_candidates_after_lhb(
        DAY, lhb_landed=landed, refresh=refresh.execute, log_skip=logs.append
    )

    assert result == {
        "trade_date": DAY.isoformat(),
        "skipped": "lhb_not_landed",
        "lhb_landed": False,
    }
    assert repo.replaced == []  # 15:35 行一行都不许被改写
    assert logs and "龙虎榜未落库" in logs[0]


async def test_rescore_guard_refreshes_after_lhb_landed() -> None:
    repo = _FakeRepository()
    refresh = RefreshCandidates(
        _FakeSource(
            _source(_on_board(Decimal("80000.00"), Decimal("1000000.00")), published=True)
        ),
        repo,
    )
    seen: list[date] = []

    async def landed(day: date) -> bool:
        seen.append(day)
        return True

    result = await rescore_candidates_after_lhb(DAY, lhb_landed=landed, refresh=refresh.execute)

    assert seen == [DAY]
    assert result["lhb_landed"] is True
    assert result["scored"] == 1
    assert repo.replaced and repo.replaced[0][0] == DAY


async def test_rescore_guard_skips_when_rollback_switch_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """紧急止血闸关闭时，20:30 任务直接跳过——不重写当日行、不白写「未启用」理由。

    读的是 `app.analysis.domain.scoring` 的模块全局（monkeypatch 同款路径）。
    """
    from app.analysis.domain import scoring as scoring_module

    monkeypatch.setattr(scoring_module, "LHB_BONUS_ENABLED", False)
    repo = _FakeRepository()
    refresh = RefreshCandidates(_FakeSource(_source(None, published=True)), repo)
    calls: list[date] = []
    logs: list[str] = []

    async def landed(day: date) -> bool:
        calls.append(day)
        return True

    result = await rescore_candidates_after_lhb(
        DAY, lhb_landed=landed, refresh=refresh.execute, log_skip=logs.append
    )

    assert result == {"trade_date": DAY.isoformat(), "skipped": "lhb_bonus_disabled"}
    assert repo.replaced == []  # 当日行一行都不许被改写
    assert calls == []  # 开关先于 landed 判定，连查询都不发
    assert logs and "LHB 计分已关闭" in logs[0]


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
