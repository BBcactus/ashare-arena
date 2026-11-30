"""赛制参数 ↔ 账户规则同构（item 360）。

owner 的要求：管理页配置比赛的方式要和账户配置一致——「允许板块」是标签多选，
预分配出去的比赛账户参数才能跟账户参数同构。落地后：

1. `contest.params` 里有一个 `account_rules` 块，字段完全复用 `AccountRules`
   （mandate / allowed_boards / allowed_playbooks / forbidden）；
2. 旧平铺行（`allow_boards: "all"`、`forbidden: [...]`、四档平铺）读的时候自动升级，
   但平铺键仍作为镜像回写，`identity` 的规则摘要与老消费者不受影响；
3. 报名建比赛账户时 `rules` 就是这份 `account_rules`（同一条 `build_account_rules` 路径）；
4. 非法板块值抛 `InvalidArgument`（HTTP 422），不静默补全。

真库两条例外（其余为纯域）：`contest.params` 是 JSONB，仓储 `_contest` 构造实体的
归一化如果不生效，单测用 Fake 看不出来——旧行读回必须真走 SQL。
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete

from app.competition.application.contests import CreateContest, _contest_rules_spec
from app.competition.domain import contest_params
from app.competition.domain.contest_params import (
    ACCOUNT_RULES_KEY,
    contest_account_rules,
    normalize_contest_params,
)
from app.competition.domain.contest_prompt import (
    CONTEST_PROMPT_VERSION,
    render_contest_prompt,
    rules_summary,
)
from app.competition.domain.models import Contest, Duration
from app.competition.infrastructure.models import Contest as ContestRow
from app.competition.infrastructure.sql_repository import SqlContestRepository
from app.shared.infra.db import session_scope
from app.shared.kernel.errors import InvalidArgument
from tests.test_competition import FakeContestRepo
from tests.test_contest_account_isolation import FakeRepo, _adapter

ALL_BOARDS = ["main", "gem", "star", "bse"]

#: 真库用例与共享引擎同 loop；同步用例不挂 asyncio 标记（否则 pytest 报警告）。
_DB_LOOP = pytest.mark.asyncio(loop_scope="session")


def _contest(**params) -> Contest:
    start = date.today() + timedelta(days=3)
    return Contest(
        id=1,
        name="同构用例赛",
        start_date=start,
        end_date=start + timedelta(days=30),
        duration=Duration.SPRINT_30,
        params=params or {},
    )


# ---------------------------------------------------------------- 旧结构兼容映射


def test_legacy_flat_params_map_into_account_rules() -> None:
    contest = _contest(
        allow_boards="all",
        forbidden=["ST"],
        max_position_pct=0.30,
        max_gross_pct=0.80,
        max_daily_loss_pct=0.04,
        max_trades_per_day=3,
    )

    rules = contest.params[ACCOUNT_RULES_KEY]
    assert rules["allowed_boards"] == ALL_BOARDS
    assert rules["forbidden"] == ["ST"]
    assert rules["allowed_playbooks"] == []
    assert rules["mandate"] == {
        "max_position_pct": "0.3",
        "max_gross_pct": "0.8",
        "max_daily_loss_pct": "0.04",
        "max_trades_per_day": "3",
    }
    # 平铺镜像：老消费者（identity 规则摘要 / 通知）继续按原键读
    assert contest.params["allow_boards"] == "all"
    assert contest.params["max_position_pct"] == 0.30
    assert contest.params["max_trades_per_day"] == 3
    # 赛制非规则参数照旧带默认值
    assert contest.params["bust_threshold"] == -0.90


def test_legacy_subset_boards_keep_flat_mirror_as_keys() -> None:
    contest = _contest(allow_boards=["main", "gem"])

    assert contest.params[ACCOUNT_RULES_KEY]["allowed_boards"] == ["main", "gem"]
    assert contest.params["allow_boards"] == ["main", "gem"]


def test_legacy_empty_boards_fail_closed_to_main() -> None:
    """旧结构里空数组 = 没填 → fail-closed 只放行主板（不是「全部放开」）。"""
    contest = _contest(allow_boards=[])

    assert contest.params[ACCOUNT_RULES_KEY]["allowed_boards"] == ["main"]
    assert contest.params["allow_boards"] == ["main"]


def test_new_structure_round_trips_and_is_idempotent() -> None:
    params = {
        ACCOUNT_RULES_KEY: {
            "mandate": {
                "max_position_pct": "0.5",
                "max_gross_pct": "1.0",
                "max_daily_loss_pct": "0.06",
                "max_trades_per_day": "8",
            },
            "allowed_boards": ["star", "bse"],
            "allowed_playbooks": ["seal"],
            "forbidden": ["ST", "次新"],
        },
        "bust_threshold": -0.5,
        "allow_transfer": True,
    }
    contest = _contest(**params)

    rules = contest_account_rules(contest.params)
    assert rules.board_values() == ["star", "bse"]
    assert rules.mandate.max_position_pct == Decimal("0.5")
    assert rules.allowed_playbooks == ("seal",)
    assert rules.forbidden == ("ST", "次新")
    # upsert 后再归一不会漂移
    assert normalize_contest_params(contest.params) == contest.params
    assert contest.params["bust_threshold"] == -0.5


def test_account_rules_block_wins_over_flat_keys() -> None:
    contest = _contest(
        allow_boards="all",
        max_position_pct=0.10,
        account_rules={"allowed_boards": ["main"], "max_position_pct": "0.4"},
    )

    rules = contest.params[ACCOUNT_RULES_KEY]
    assert rules["allowed_boards"] == ["main"]
    assert rules["mandate"]["max_position_pct"] == "0.4"
    assert contest.params["allow_boards"] == ["main"]


# ---------------------------------------------------------------- 校验（422）


def test_unknown_board_is_rejected_as_422() -> None:
    with pytest.raises(InvalidArgument) as caught:
        _contest(allow_boards=["main", "nasdaq"])
    assert caught.value.http_status == 422
    assert caught.value.code == "account.bad_board"


def test_bare_board_string_is_rejected() -> None:
    """旧代码允许 `"all"`，但不接受裸板块名——不猜、不静默补全。"""
    with pytest.raises(InvalidArgument) as caught:
        _contest(allow_boards="main")
    assert caught.value.code == "account.bad_boards"


def test_gross_above_account_limit_is_rejected() -> None:
    """口径收紧：赛制总仓上限与账户规则一致（≤ 100%），不再放到 150%。"""
    with pytest.raises(InvalidArgument) as caught:
        _contest(max_gross_pct=1.5)
    assert caught.value.code == "account.bad_mandate"


@_DB_LOOP
async def test_create_contest_rejects_bad_board() -> None:
    repo = FakeContestRepo()
    with pytest.raises(InvalidArgument):
        await CreateContest(repo).execute(
            name="非法板块赛",
            start_date=date.today() + timedelta(days=5),
            end_date=date.today() + timedelta(days=35),
            params={"allow_boards": ["main", "hk"]},
        )
    assert repo.contests == {}


# ---------------------------------------------------------------- 提示词渲染


def test_prompt_renders_chinese_board_names() -> None:
    contest = _contest(allow_boards=["main", "gem"], forbidden=["ST"])

    prompt = render_contest_prompt(contest)

    assert f"v{CONTEST_PROMPT_VERSION}" in prompt
    assert CONTEST_PROMPT_VERSION >= 2
    assert "板块限制：主板、创业板。" in prompt
    assert "不得交易 ST" in prompt


def test_rules_summary_keeps_contract_keys_and_chinese_boards() -> None:
    summary = rules_summary(_contest(allow_boards=["main", "star"], max_position_pct=0.25))

    assert set(summary) == {
        "max_position_pct",
        "max_gross_pct",
        "max_daily_loss_pct",
        "max_trades_per_day",
        "bust_threshold",
        "allow_boards",
        "forbidden",
        "allow_transfer",
    }
    assert summary["allow_boards"] == "主板、科创板"
    assert summary["max_position_pct"] == "0.25"


# ---------------------------------------------------------------- 账户预分配


@_DB_LOOP
async def test_contest_account_preallocated_with_same_rules(monkeypatch) -> None:
    """报名建户落下的 `rules` 必须与赛制 `account_rules` 完全一致（同一条构造路径）。"""
    repo = FakeRepo()
    adapter = _adapter(repo, monkeypatch)
    contest = _contest(
        allow_boards=["main", "gem"],
        forbidden=["ST"],
        max_position_pct=0.3,
        max_daily_loss_pct=0.05,
    )

    account_id = await adapter.ensure_account(
        1,
        Decimal("100000.00"),
        agent_id=2,
        contest_id=5,
        rules_spec=_contest_rules_spec(contest),
    )

    account = repo.accounts[account_id]
    expected = contest_account_rules(contest.params)
    assert account.rules == expected
    assert account.rules.board_values() == ["main", "gem"]
    assert account.rules.mandate.max_position_pct == Decimal("0.3")


@_DB_LOOP
async def test_created_contest_flat_params_flow_into_account_rules() -> None:
    """创建路径（管理员仍可能按旧平铺键传参）落库前就已升级成新结构。"""
    repo = FakeContestRepo()
    start = date.today() + timedelta(days=5)
    created = await CreateContest(repo).execute(
        name="旧键创建赛",
        start_date=start,
        end_date=start + timedelta(days=30),
        params={"allow_boards": ["gem"], "max_trades_per_day": 2},
    )

    rules = created["params"][ACCOUNT_RULES_KEY]
    assert rules["allowed_boards"] == ["gem"]
    assert rules["mandate"]["max_trades_per_day"] == "2"


# ---------------------------------------------------------------- 真库读回


async def _cleanup(contest_id: int) -> None:
    async with session_scope() as session:
        await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))
        await session.commit()


@_DB_LOOP
async def test_repository_upgrades_legacy_row_on_read() -> None:
    """历史行（只有平铺键）读出来也带 `account_rules`，且镜像自洽。"""
    start = date.today() + timedelta(days=10)
    async with session_scope() as session:
        row = ContestRow(
            name="历史旧结构赛",
            status="applying",
            duration="sprint_30",
            start_date=start,
            end_date=start + timedelta(days=30),
            entry_fee=Decimal("10000.00"),
            eligibility="open",
            initial_capital=Decimal("100000.00"),
            prize_pool=Decimal("0.00"),
            prize_split=[0.5, 0.3, 0.2],
            params={
                "allow_boards": "all",
                "forbidden": ["ST"],
                "max_position_pct": 0.2,
                "max_gross_pct": 1.0,
                "max_daily_loss_pct": 0.05,
                "max_trades_per_day": 5,
                "bust_threshold": -0.9,
            },
        )
        session.add(row)
        await session.flush()
        contest_id = row.id
        await session.commit()

    try:
        async with session_scope() as session:
            read = await SqlContestRepository(session).get_contest(contest_id)
        assert read is not None
        rules = read.params[ACCOUNT_RULES_KEY]
        assert rules["allowed_boards"] == ALL_BOARDS
        assert rules["mandate"]["max_position_pct"] == "0.2"
        assert rules["forbidden"] == ["ST"]
        assert read.params["allow_boards"] == "all"
    finally:
        await _cleanup(contest_id)


@_DB_LOOP
async def test_repository_round_trips_new_structure() -> None:
    start = date.today() + timedelta(days=10)
    contest = _contest(account_rules={"allowed_boards": ["main"], "forbidden": ["ST"]})
    contest.name = "新结构回读赛"
    contest.start_date = start
    contest.end_date = start + timedelta(days=30)

    async with session_scope() as session:
        repo = SqlContestRepository(session)
        created = await repo.create_contest(contest)
        await session.commit()
        contest_id = created.id

    try:
        async with session_scope() as session:
            read = await SqlContestRepository(session).get_contest(contest_id)
        assert read is not None
        assert read.params[ACCOUNT_RULES_KEY] == contest.params[ACCOUNT_RULES_KEY]
        assert read.params == contest.params
    finally:
        await _cleanup(contest_id)


def test_board_options_cover_every_board() -> None:
    options = contest_params.board_options()

    assert [item["value"] for item in options] == ["main", "gem", "star", "bse"]
    assert [item["label"] for item in options] == ["主板", "创业板", "科创板", "北交所"]
