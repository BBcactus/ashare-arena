"""纪律与习惯：纯领域模型、场景直取、复盘→确认→撤销闭环与跨 agent 隔离。"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime
from types import SimpleNamespace
from uuid import UUID

import pytest

from app.agent.application.disciplines import (
    CreateDiscipline,
    ListDisciplines,
    PrepareSceneContext,
    PrepareSceneMemory,
    ProposeDiscipline,
    RecordDisciplineFeedback,
    UpdateDiscipline,
    diagnose_disciplines,
)
from app.agent.domain.discipline import (
    CHECK_LIMIT_UP_SEAL_WITHIN,
    KIND_ACTIVE_CONSTRAINT,
    KIND_CHECK_HABIT,
    KIND_CORE_REMINDER,
    KIND_REVIEW_SUGGESTION,
    STATUS_ACTIVE,
    STATUS_WITHDRAWN,
    build_discipline,
    discipline_path,
    effective_disciplines,
    load_discipline_items,
    parse_discipline_file,
    render_discipline_file,
)
from app.agent.domain.memory_files import MemoryFile, sha256_of
from app.analysis.application.limit_up_history_query import (
    LimitUpHistoryFacts,
    trading_days_before,
)
from app.analysis.domain.limit_up_history import (
    STATUS_COMPLETE_NO_HIT,
    STATUS_HIT,
    STATUS_UNKNOWN,
    DayFact,
)
from app.shared.kernel.errors import Conflict, Forbidden, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from app.trading.infrastructure.scene_memory import SqlSceneMemoryReader

AGENT_A = UUID("00000000-0000-0000-0000-00000000000a")
AGENT_B = UUID("00000000-0000-0000-0000-00000000000b")
AS_OF = date(2026, 11, 24)
NOW = datetime(2026, 11, 24, 16, 0, tzinfo=CN_TZ)
DATES = trading_days_before(AS_OF, 60)
LISTED_OLD = date(2020, 1, 2)


class MemRepo:
    """内存版记忆文件仓储：只实现纪律/习惯与记忆文件用例用到的端口方法。"""

    def __init__(self) -> None:
        self.rows: dict[tuple[UUID, str], MemoryFile] = {}
        self.commits = 0

    async def list_memory_files(self, agent_id: UUID) -> list[MemoryFile]:
        return sorted(
            (f for (aid, _), f in self.rows.items() if aid == agent_id),
            key=lambda f: f.path,
        )

    async def get_memory_file(self, agent_id: UUID, path: str) -> MemoryFile | None:
        return self.rows.get((agent_id, path))

    async def memory_files_size(
        self, agent_id: UUID, *, exclude_path: str | None = None
    ) -> int:
        return sum(
            f.size
            for (aid, path), f in self.rows.items()
            if aid == agent_id and path != exclude_path
        )

    async def write_memory_file(
        self,
        *,
        agent_id: UUID,
        path: str,
        content: str,
        sha256: str,
        size: int,
        base_version: int,
    ) -> tuple[MemoryFile | None, str]:
        current = self.rows.get((agent_id, path))
        if current is None:
            if base_version != 0:
                return None, "conflict"
            file = MemoryFile(
                agent_id=agent_id,
                path=path,
                content=content,
                sha256=sha256,
                version=1,
                size=size,
                updated_at=NOW,
            )
            self.rows[(agent_id, path)] = file
            return file, "created"
        if base_version != current.version:
            return current, "conflict"
        if current.content == content:
            return current, "unchanged"
        file = replace(
            current,
            content=content,
            sha256=sha256_of(content),
            version=current.version + 1,
            size=size,
            updated_at=NOW,
        )
        self.rows[(agent_id, path)] = file
        return file, "updated"

    async def delete_memory_file(self, agent_id: UUID, path: str) -> bool:
        return self.rows.pop((agent_id, path), None) is not None

    async def commit(self) -> None:
        self.commits += 1


class StaleSnapshotRepo(MemRepo):
    """list_memory_files 返回快照后模拟一次并发写入，验证写入口会按当前行重读。"""

    def __init__(self, mutate) -> None:
        super().__init__()
        self._mutate = mutate
        self.armed = False

    async def list_memory_files(self, agent_id: UUID) -> list[MemoryFile]:
        rows = await super().list_memory_files(agent_id)
        if self.armed:
            self.armed = False
            for key, row in list(self.rows.items()):
                if key[0] != agent_id or not key[1].startswith("memory/disciplines/"):
                    continue
                item = parse_discipline_file(row.content)
                if item is None:
                    continue
                newer = self._mutate(item)
                content = render_discipline_file(newer)
                self.rows[key] = replace(
                    row,
                    content=content,
                    sha256=sha256_of(content),
                    size=len(content.encode("utf-8")),
                    version=newer.version,
                )
        return rows


class RacingWriteRepo(StaleSnapshotRepo):
    """get_memory_file 返回旧行后立刻模拟并发写入，验证写入口用读到的版本做乐观锁。"""

    async def get_memory_file(self, agent_id: UUID, path: str) -> MemoryFile | None:
        row = await super().get_memory_file(agent_id, path)
        if self.armed and row is not None and path.startswith("memory/disciplines/"):
            self.armed = False
            item = parse_discipline_file(row.content)
            if item is not None:
                newer = self._mutate(item)
                content = render_discipline_file(newer)
                self.rows[(agent_id, path)] = replace(
                    row,
                    content=content,
                    sha256=sha256_of(content),
                    size=len(content.encode("utf-8")),
                    version=newer.version,
                )
        return row


class FakeMarket:
    def __init__(
        self, facts: dict[str, dict[date, DayFact]] | None = None
    ) -> None:
        self.facts = facts or {}
        self.calls: list[tuple[tuple[str, ...], tuple[date, ...]]] = []

    async def load(
        self, codes: tuple[str, ...], dates: tuple[date, ...]
    ) -> LimitUpHistoryFacts:
        self.calls.append((tuple(codes), tuple(dates)))
        allowed = set(dates)
        facts = {
            code: {d: f for d, f in rows.items() if d in allowed}
            for code, rows in self.facts.items()
        }
        return LimitUpHistoryFacts(
            facts=facts, listed_dates={code: LISTED_OLD for code in codes}
        )


def _bars(dates: tuple[date, ...]) -> dict[date, DayFact]:
    return {d: DayFact(trade_date=d, has_bar=True) for d in dates}


def _proposal(**overrides) -> dict:
    base = {
        "id": "d-limit-up-lesson",
        "kind": KIND_CHECK_HABIT,
        "title": "近60日收盘涨停过不追",
        "scenes": ["screen", "buy"],
        "reason": "复盘发现追高后回落",
        "counterexample": "放量突破首板可例外，需用户确认",
        "evidence": ["2026-11-20 600000 收盘涨停次日回落"],
        "check": CHECK_LIMIT_UP_SEAL_WITHIN,
        "check_params": {"days": 60, "min_times": 1},
        "source_ref": "outputs/daily_review/2026-11-20.md",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------- 纯领域


def test_render_parse_roundtrip_and_effective_scene() -> None:
    item = build_discipline(
        item_id="d-root",
        kind=KIND_CORE_REMINDER,
        title="不追连续加速",
        source="owner",
        scenes=["buy"],
        reason="回撤大",
        counterexample="缩量换手健康时例外",
        confirmed_by="alice",
        updated_at="2026-11-24T16:00:00+08:00",
    )
    content = render_discipline_file(item)
    assert "## 结论" in content and "## 来源" in content and "## 反例" in content
    assert "## 修订记录" in content and "```arena-discipline" in content
    parsed = parse_discipline_file(content)
    assert parsed is not None and parsed.id == item.id and parsed.title == item.title
    assert parsed.reason == item.reason and parsed.counterexample == item.counterexample
    files = [{"path": f"memory/disciplines/{item.id}.md", "content": content}]
    assert [it.id for it in effective_disciplines(load_discipline_items(files), scene="buy", today=AS_OF)] == ["d-root"]
    assert effective_disciplines(load_discipline_items(files), scene="review", today=AS_OF) == []


def test_non_canonical_path_or_content_does_not_revive() -> None:
    item = build_discipline(
        item_id="d-a",
        kind=KIND_REVIEW_SUGGESTION,
        title="x",
        source="review",
        scenes=["review"],
    )
    content = render_discipline_file(item)
    # 普通主题笔记里复制一份正文，不是规范目录/路径 → 不参与生效判断
    files = [
        {"path": "memory/notes/d-a.md", "content": content},
        {"path": "memory/disciplines/other.md", "content": content},
        {"path": "memory/disciplines/d-a.md", "content": "纯人读笔记，无机器块"},
    ]
    assert load_discipline_items(files) == []


def test_review_cannot_create_constraint_or_rule_reference() -> None:
    with pytest.raises(InvalidArgument) as exc:
        build_discipline(
            item_id="d-x",
            kind=KIND_ACTIVE_CONSTRAINT,
            title="禁买",
            source="review",
            scenes=["buy"],
            rule_id="12",
        )
    assert exc.value.code == "discipline.review_cannot_constrain"
    with pytest.raises(InvalidArgument) as exc2:
        build_discipline(
            item_id="d-y",
            kind=KIND_CORE_REMINDER,
            title="禁买",
            source="review",
            scenes=["buy"],
        )
    assert exc2.value.code == "discipline.review_cannot_constrain"


def test_constraint_requires_rule_and_only_constraint_can_reference() -> None:
    with pytest.raises(InvalidArgument):
        build_discipline(
            item_id="d-c",
            kind=KIND_ACTIVE_CONSTRAINT,
            title="x",
            source="owner",
            scenes=["buy"],
            confirmed_by="alice",
        )
    with pytest.raises(InvalidArgument):
        build_discipline(
            item_id="d-c2",
            kind=KIND_CORE_REMINDER,
            title="x",
            source="owner",
            scenes=["buy"],
            rule_id="1",
            confirmed_by="alice",
        )


def test_check_params_are_strict_and_only_on_habit_or_suggestion() -> None:
    with pytest.raises(InvalidArgument):
        build_discipline(
            item_id="d-h",
            kind=KIND_CHECK_HABIT,
            title="x",
            source="owner",
            scenes=["buy"],
            check=CHECK_LIMIT_UP_SEAL_WITHIN,
            check_params={"days": 0},
            confirmed_by="owner",
        )
    with pytest.raises(InvalidArgument):
        build_discipline(
            item_id="d-h2",
            kind=KIND_CHECK_HABIT,
            title="x",
            source="owner",
            scenes=["buy"],
            check=CHECK_LIMIT_UP_SEAL_WITHIN,
            check_params={"days": 60, "mode": "touch"},
            confirmed_by="owner",
        )
    with pytest.raises(InvalidArgument):
        build_discipline(
            item_id="d-r",
            kind=KIND_CORE_REMINDER,
            title="x",
            source="owner",
            scenes=["buy"],
            check=CHECK_LIMIT_UP_SEAL_WITHIN,
            confirmed_by="owner",
        )


def test_withdrawn_or_expired_or_superseded_is_not_effective() -> None:
    base = {
        "kind": KIND_CORE_REMINDER,
        "title": "x",
        "source": "owner",
        "scenes": ["buy"],
        "confirmed_by": "owner",
    }
    a = build_discipline(item_id="d-a", **base)
    b = build_discipline(item_id="d-b", supersedes=["d-a"], **base)
    expired = build_discipline(
        item_id="d-e", expires_on=date(2026, 11, 23), **base
    )
    withdrawn = replace(a, id="d-w", status=STATUS_WITHDRAWN)
    items = [a, b, expired, withdrawn]
    assert [it.id for it in effective_disciplines(items, scene="buy", today=AS_OF)] == ["d-b"]

    # 候选 / 被反例暂停的修订不能顶掉现行记录：替代必须由已确认且无反例的记录发起。
    inferred = build_discipline(
        item_id="d-c",
        kind=KIND_REVIEW_SUGGESTION,
        title="candidate",
        source="review",
        scenes=["buy"],
        supersedes=["d-a"],
    )
    suspended = build_discipline(
        item_id="d-d",
        supersedes=["d-a"],
        counterexamples=["2026-12-01 该习惯导致追高"],
        **base,
    )
    assert [it.id for it in effective_disciplines([a, inferred, suspended], scene="buy", today=AS_OF)] == [
        "d-a"
    ]


# ---------------------------------------------------------------- 应用闭环


async def test_review_propose_scene_and_owner_confirm_flow() -> None:
    repo = MemRepo()
    market = FakeMarket(
        facts={
            "600000": {**(_bars(DATES)), DATES[0]: DayFact(trade_date=DATES[0], sealed=True)},
            "600001": _bars(DATES),
            "600002": {**(_bars(DATES)), DATES[-1]: DayFact(trade_date=DATES[-1], missing=True)},
        }
    )
    proposed = await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    assert proposed["kind"] == KIND_CHECK_HABIT
    assert proposed["source"] == "review" and proposed["confirmed_by"] is None
    assert proposed["note"]

    # 复盘建议在 review 场景可见，但还没有 owner 确认
    scene = await PrepareSceneMemory(repo, limit_up_history=market, now=lambda: NOW).execute(
        AGENT_A, scene="screen", codes=["600000", "600001"], as_of=AS_OF
    )
    assert [it["id"] for it in scene["grouped"]["check_habits"]] == ["d-limit-up-lesson"]
    assert scene["grouped"]["active_constraints"] == []
    checks = scene["checks"]
    assert len(checks) == 1
    statuses = {r["code"]: r["status"] for r in checks[0]["results"]}
    assert statuses == {"600000": STATUS_HIT, "600001": STATUS_COMPLETE_NO_HIT}
    # 一次批量
    assert len(market.calls) == 1 and market.calls[0][0] == ("600000", "600001")

    # owner 确认（保持检查习惯）→ 记录来源仍可追溯，confirmed_by 落人
    confirmed = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
    )
    assert confirmed["confirmed_by"] == "alice"
    assert confirmed["version"] == 2

    # 新场景（buy）直接看到，unknown 保留 gap 与原因
    buy_scene = await PrepareSceneMemory(
        repo, limit_up_history=market, now=lambda: NOW
    ).execute(AGENT_A, scene="buy", codes=["600002"], as_of=AS_OF)
    res = buy_scene["checks"][0]["results"][0]
    assert res["status"] == STATUS_UNKNOWN and res["gap"]

    # 撤销 → 更高版本 tombstone，场景不再返回
    withdrawn = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": STATUS_WITHDRAWN}, actor="alice"
    )
    assert withdrawn["status"] == STATUS_WITHDRAWN and withdrawn["version"] == 3
    after = await PrepareSceneMemory(repo, limit_up_history=market, now=lambda: NOW).execute(
        AGENT_A, scene="buy", codes=["600000"], as_of=AS_OF
    )
    assert after["items"] == [] and after["checks"] == []
    # 旧笔记/旧版本文件即便还在别处，也不复活：解析只认规范路径下最高版本
    files = [{"path": "memory/disciplines/d-limit-up-lesson.md", "content": f.content} for f in await repo.list_memory_files(AGENT_A)]
    assert all(it.status == STATUS_WITHDRAWN for it in load_discipline_items(files))
    # 复盘不能复活已撤销记录
    with pytest.raises(Forbidden) as exc:
        await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    assert exc.value.code == "discipline.withdrawn_locked"
    with pytest.raises(Forbidden) as exc_owner:
        await UpdateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
        )
    assert exc_owner.value.code == "discipline.withdrawn_locked"
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    assert listed["count"] == 1 and listed["active_count"] == 0
    assert listed["items"][0]["effective"] is False


async def test_agent_withdraw_rechecks_owner_confirmation_on_fresh_row() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    # owner 在 agent 读到旧快照之后确认了这条候选。
    await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
    )
    with pytest.raises(Forbidden) as exc:
        await UpdateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            "d-limit-up-lesson",
            {"status": STATUS_WITHDRAWN},
            actor=f"agent:{AGENT_A}",
            agent_actor=True,
        )
    assert exc.value.code == "discipline.owner_only"
    current = parse_discipline_file(
        (await repo.get_memory_file(AGENT_A, "memory/disciplines/d-limit-up-lesson.md")).content
    )
    assert current is not None
    assert current.status == STATUS_ACTIVE and current.confirmed_by == "alice"


async def test_propose_rejects_owner_records_and_constraints() -> None:
    repo = MemRepo()
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-owner-reminder",
            "kind": KIND_CORE_REMINDER,
            "title": "别满仓",
            "scenes": ["buy"],
        },
        actor="alice",
    )
    with pytest.raises(Forbidden) as exc:
        await ProposeDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, _proposal(id="d-owner-reminder")
        )
    assert exc.value.code == "discipline.owner_only"
    with pytest.raises(InvalidArgument) as exc2:
        await ProposeDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, _proposal(kind=KIND_ACTIVE_CONSTRAINT, rule_id="1")
        )
    assert exc2.value.code == "discipline.review_cannot_constrain"


async def test_owner_confirms_suggestion_into_constraint_with_rule_check() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, _proposal(kind=KIND_REVIEW_SUGGESTION, check=None, check_params={})
    )
    checked: list[str] = []

    def rule_check(rule_id: str) -> None:
        checked.append(rule_id)
        if rule_id != "42":
            raise InvalidArgument("bad rule", code="discipline.bad_rule_ref")

    promoted = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"kind": KIND_ACTIVE_CONSTRAINT, "rule_id": "42"},
        actor="alice",
        rule_id_check=rule_check,
    )
    assert promoted["kind"] == KIND_ACTIVE_CONSTRAINT
    assert promoted["rule_id"] == "42" and checked == ["42"]
    assert promoted["confirmed_by"] == "alice"
    # agent 提议路径仍不能覆盖已确认升级的 owner 记录
    with pytest.raises(Forbidden):
        await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())


async def test_cross_agent_isolation_and_not_found() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    scene_b = await PrepareSceneMemory(repo, limit_up_history=None, now=lambda: NOW).execute(
        AGENT_B, scene="screen", codes=["600000"], as_of=AS_OF
    )
    assert scene_b["items"] == [] and scene_b["checks"] == []
    with pytest.raises(NotFound):
        await UpdateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_B, "d-limit-up-lesson", {"status": STATUS_WITHDRAWN}, actor="bob"
        )


async def test_scene_without_port_or_codes_reports_gap_not_blocking() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    no_codes = await PrepareSceneMemory(repo, limit_up_history=FakeMarket(), now=lambda: NOW).execute(
        AGENT_A, scene="screen", as_of=AS_OF
    )
    assert no_codes["checks"][0]["gap"] == "codes.empty"
    no_port = await PrepareSceneMemory(repo, limit_up_history=None, now=lambda: NOW).execute(
        AGENT_A, scene="buy", codes=["600000"], as_of=AS_OF
    )
    check = no_port["checks"][0]
    assert check["gap"] == "memory.check_unavailable"
    assert check["results"][0]["status"] == STATUS_UNKNOWN


# ---------------------------------------------------------------- 作用域 / 确认 / 反例


def test_scope_is_a_hard_narrowing_and_missing_context_does_not_match() -> None:
    """声明了账户作用域的习惯只在同一账户命中；通用选股没有账户也不能悄悄套用。"""
    item = build_discipline(
        item_id="d-scope",
        kind=KIND_CORE_REMINDER,
        title="这个账户只做主板",
        source="owner",
        scenes=["screen"],
        scope={"account": "a1"},
        confirmed_by="alice",
    )
    files = [{"path": "memory/disciplines/d-scope.md", "content": render_discipline_file(item)}]
    items = load_discipline_items(files)
    assert [it.id for it in effective_disciplines(items, scene="screen", today=AS_OF, scope={"account": "a1"})] == ["d-scope"]
    assert effective_disciplines(items, scene="screen", today=AS_OF, scope={"account": "a2"}) == []
    assert effective_disciplines(items, scene="screen", today=AS_OF) == []
    assert effective_disciplines(items, scene="screen", today=AS_OF, scope={"agent": str(AGENT_A)}) == []


async def test_scene_context_prepares_account_scope_before_order() -> None:
    """买入首轮可用默认账户上下文：账户级习惯在无 account 时不注入，有 account 时只出该户。"""
    repo = MemRepo()
    for item_id, scope in (("d-account-a", {"account": "a1"}), ("d-account-b", {"account": "a2"})):
        await CreateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            {
                "id": item_id,
                "kind": KIND_CORE_REMINDER,
                "title": f"{item_id} 买前提醒",
                "scenes": ["buy"],
                "scope": scope,
            },
            actor="alice",
        )
    context = PrepareSceneContext(repo, now=lambda: NOW)
    without_account = await context.execute(AGENT_A, scene="buy", as_of=AS_OF)
    assert without_account["item_ids"] == []
    account_a = await context.execute(AGENT_A, scene="buy", as_of=AS_OF, account_id="a1")
    assert account_a["item_ids"] == ["d-account-a"]
    account_b = await context.execute(AGENT_A, scene="buy", as_of=AS_OF, account_id="a2")
    assert account_b["item_ids"] == ["d-account-b"]


async def test_update_with_empty_scope_clears_account_scope() -> None:
    """清空账户作用域必须真的变成通用习惯，而不是保留旧 account。"""
    repo = MemRepo()
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-account-clear",
            "kind": KIND_CORE_REMINDER,
            "title": "这个账户买前先看大盘",
            "scenes": ["buy"],
            "scope": {"account": "a1"},
        },
        actor="alice",
    )
    context = PrepareSceneContext(repo, now=lambda: NOW)
    assert (await context.execute(AGENT_A, scene="buy", as_of=AS_OF))["item_ids"] == []
    updated = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-account-clear", {"scope": {}}, actor="alice"
    )
    assert updated["scope"] == {}
    assert (await context.execute(AGENT_A, scene="buy", as_of=AS_OF))["item_ids"] == [
        "d-account-clear"
    ]


async def test_replacement_scoped_to_other_agent_does_not_cover_unscoped_item() -> None:
    """替代项显式写了别的 agent 时运行链路不会注入它，原记录仍须保持有效。"""
    repo = MemRepo()
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-base-unscoped",
            "kind": KIND_CORE_REMINDER,
            "title": "当前 Agent 的通用习惯",
            "scenes": ["screen"],
        },
        actor="alice",
    )
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-other-agent-repl",
            "kind": KIND_CORE_REMINDER,
            "title": "错写别的 Agent 作用域的修订",
            "scenes": ["screen"],
            "scope": {"agent": str(AGENT_B)},
            "supersedes": ["d-base-unscoped"],
        },
        actor="alice",
    )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-base-unscoped")
    assert base["effective"] is True
    assert base["superseded"] is False
    assert base["partially_superseded"] is False
    assert base["superseded_by"] == []
    prepared = await PrepareSceneContext(repo, now=lambda: NOW).execute(
        AGENT_A, scene="screen", as_of=AS_OF
    )
    assert "d-base-unscoped" in prepared["item_ids"]
    feedback = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-base-unscoped",
        {"outcome": "evidence", "summary": "替代项限别的 Agent，原记录仍生效"},
        actor="alice",
    )
    assert feedback["effective_after"] is True
    foreign = next(it for it in listed["items"] if it["id"] == "d-other-agent-repl")
    assert foreign["effective"] is False
    assert "d-other-agent-repl" not in prepared["item_ids"]
    foreign_feedback = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-other-agent-repl",
        {"outcome": "evidence", "summary": "显式别的 Agent 作用域不会被本 Agent 注入"},
        actor="alice",
    )
    assert foreign_feedback["effective_after"] is False


async def test_scoped_replacement_only_supersedes_where_it_matches() -> None:
    """限定账户/场景的修订只在该作用域替代旧记录；别的账户与场景仍用旧记录。"""
    base = build_discipline(
        item_id="d-base",
        kind=KIND_CORE_REMINDER,
        title="先看大盘再选股",
        source="owner",
        scenes=["screen"],
        confirmed_by="alice",
    )
    account_replacement = build_discipline(
        item_id="d-account",
        kind=KIND_CORE_REMINDER,
        title="这个账户先看主板",
        source="owner",
        scenes=["screen"],
        scope={"account": "a1"},
        supersedes=["d-base"],
        confirmed_by="alice",
    )
    buy_replacement = build_discipline(
        item_id="d-buy",
        kind=KIND_CORE_REMINDER,
        title="买入前先看大盘",
        source="owner",
        scenes=["buy"],
        supersedes=["d-base"],
        confirmed_by="alice",
    )
    items = [base, account_replacement, buy_replacement]

    assert [
        it.id
        for it in effective_disciplines(
            items, scene="screen", today=AS_OF, scope={"account": "a1"}
        )
    ] == ["d-account"]
    # 账户 a2 里 d-account 不匹配，不能把 d-base 一起压掉；d-buy 又不在 screen 场景。
    assert [
        it.id
        for it in effective_disciplines(
            items, scene="screen", today=AS_OF, scope={"account": "a2"}
        )
    ] == ["d-base"]
    # 通用选股没有账户上下文，同样保留 d-base。
    assert [it.id for it in effective_disciplines(items, scene="screen", today=AS_OF)] == [
        "d-base"
    ]
    # 买入场景由 d-buy 替代 d-base（d-base 不在 buy 场景，本来也不生效）。
    assert [it.id for it in effective_disciplines(items, scene="buy", today=AS_OF)] == [
        "d-buy"
    ]


async def test_list_marks_scoped_replacement_as_partial_not_global() -> None:
    """列表没有当前上下文时，只有覆盖原记录全部场景/作用域的修订才算全局替代。"""
    repo = MemRepo()
    for item_id, title, scenes, scope, supersedes in (
        ("d-base", "先看大盘再选股", ["screen", "buy"], {}, []),
        ("d-account", "这个账户先看主板", ["screen"], {"account": "a1"}, ["d-base"]),
    ):
        await CreateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            {
                "id": item_id,
                "kind": KIND_CORE_REMINDER,
                "title": title,
                "scenes": scenes,
                "scope": scope,
                "supersedes": supersedes,
            },
            actor="alice",
        )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-base")
    assert base["effective"] is True
    assert base["superseded"] is False
    assert base["partially_superseded"] is True
    assert base["superseded_by"] == ["d-account"]
    assert base["superseded_contexts"] == [
        {"id": "d-account", "scenes": ["screen"], "scope": {"account": "a1"}}
    ]

    # 覆盖原记录全部 scene 且不限作用域的修订才是全局替代。
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-global",
            "kind": KIND_CORE_REMINDER,
            "title": "所有场景都先看大盘",
            "scenes": ["screen", "buy"],
            "supersedes": ["d-base"],
        },
        actor="alice",
    )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-base")
    assert base["effective"] is False
    assert base["superseded"] is True
    assert base["partially_superseded"] is False
    assert base["superseded_by"] == ["d-account", "d-global"]


async def test_list_treats_same_scope_replacement_as_full_coverage() -> None:
    """原记录与替代项限定同一账户时，替代覆盖原记录的全部上下文。"""
    repo = MemRepo()
    for item_id, scope, supersedes in (
        ("d-base-a1", {"account": "a1"}, []),
        ("d-repl-a1", {"account": "a1"}, ["d-base-a1"]),
    ):
        await CreateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            {
                "id": item_id,
                "kind": KIND_CORE_REMINDER,
                "title": f"账户 a1 习惯 {item_id}",
                "scenes": ["screen"],
                "scope": scope,
                "supersedes": supersedes,
            },
            actor="alice",
        )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-base-a1")
    assert base["effective"] is False
    assert base["superseded"] is True
    assert base["partially_superseded"] is False
    assert base["superseded_by"] == ["d-repl-a1"]


async def test_agent_scope_replacement_covers_implicit_agent_scope() -> None:
    """agent 是隐式作用域：替代项写当前 agent 仍完整覆盖未写 agent 的原记录。"""
    repo = MemRepo()
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-base-implicit",
            "kind": KIND_CORE_REMINDER,
            "title": "通用习惯",
            "scenes": ["screen"],
        },
        actor="alice",
    )
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-repl-agent",
            "kind": KIND_CORE_REMINDER,
            "title": "当前 Agent 修订",
            "scenes": ["screen"],
            "scope": {"agent": str(AGENT_A)},
            "supersedes": ["d-base-implicit"],
        },
        actor="alice",
    )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-base-implicit")
    assert base["effective"] is False
    assert base["superseded"] is True
    assert base["partially_superseded"] is False
    feedback = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-base-implicit",
        {"outcome": "evidence", "summary": "已被当前 Agent 作用域修订覆盖"},
        actor="alice",
    )
    assert feedback["effective_after"] is False


async def test_list_ignores_replacement_without_context_overlap() -> None:
    """替代项与原文 scenes/scope 无交集时，不算部分替代。"""
    repo = MemRepo()
    for item_id, scenes, scope, supersedes in (
        ("d-buy-a1", ["buy"], {"account": "a1"}, []),
        ("d-screen-a2", ["screen"], {"account": "a2"}, ["d-buy-a1"]),
    ):
        await CreateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            {
                "id": item_id,
                "kind": KIND_CORE_REMINDER,
                "title": f"上下文习惯 {item_id}",
                "scenes": scenes,
                "scope": scope,
                "supersedes": supersedes,
            },
            actor="alice",
        )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    base = next(it for it in listed["items"] if it["id"] == "d-buy-a1")
    assert base["effective"] is True
    assert base["superseded"] is False
    assert base["partially_superseded"] is False
    assert base["superseded_by"] == []


async def test_scene_audit_keeps_all_prepared_ids_not_only_reminders_and_checks() -> None:
    """审计 item_ids 必须用准备结果全集，否则只读提示/约束会被误判为从未注入。"""
    from app.trading.application.preparation import scene_audit_detail

    detail = scene_audit_detail(
        {
            "scene": "screen",
            "item_ids": ["d-reminder", "d-suggestion", "d-constraint", "d-check"],
            "reminders_detail": [{"item_id": "d-reminder"}],
            "checks": [
                {
                    "item_id": "d-check",
                    "check": CHECK_LIMIT_UP_SEAL_WITHIN,
                    "params": {"days": 60, "min_times": 1},
                }
            ],
        },
        agent_id=AGENT_A,
        scene="screen",
        automatic=True,
    )
    assert detail["item_ids"] == [
        "d-reminder",
        "d-suggestion",
        "d-constraint",
        "d-check",
    ]


async def test_user_preference_is_effective_immediately_with_traceable_source() -> None:
    """用户明确说的偏好直接成为核心认知，不等 Agent 犯错，也不推导成所有 Agent 的硬条件。"""
    repo = MemRepo()
    created = await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-user-style",
            "kind": KIND_CORE_REMINDER,
            "title": "我喜欢股性好的股票",
            "source": "user",
            "scenes": ["screen"],
            "reason": "用户原话：股性活跃、换手充分",
        },
        actor="alice",
    )
    assert created["confirmation_level"] == "user_explicit"
    assert created["confidence"] == 1.0
    scene_b = await PrepareSceneMemory(repo, now=lambda: NOW).execute(
        AGENT_B, scene="screen", as_of=AS_OF
    )
    assert scene_b["items"] == []
    scene_a = await PrepareSceneMemory(repo, now=lambda: NOW).execute(
        AGENT_A, scene="screen", as_of=AS_OF
    )
    assert [it["id"] for it in scene_a["items"]] == ["d-user-style"]
    # 用户可以在 Agent 归纳的候选上直接纠正/确认；不会把候选当成硬约束
    assert created["kind"] == KIND_CORE_REMINDER and created["rule_id"] is None


async def test_counterexample_blocks_promotion_and_feedback_keeps_process_evidence() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    pending = [it for it in listed["items"] if it["pending"]]
    assert [it["id"] for it in pending] == ["d-limit-up-lesson"]
    assert pending[0]["confirmation_level"] == "agent_inferred"

    # 过程证据：只抬候选置信度，不自动晋级
    after_evidence = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {
            "outcome": "evidence",
            "summary": "复盘发现前一日缩量换手更稳",
            "run_id": "run-001",
            "evidence_refs": ["outputs/daily_review/2026-11-21.md"],
        },
        actor="agent:review",
        actor_type="agent",
    )
    assert after_evidence["effective_after"] is False
    assert after_evidence["confirmation_level"] == "agent_inferred"
    assert 0.4 < after_evidence["confidence"] <= 0.8
    assert "run-001" in after_evidence["evidence_refs"]
    assert "outputs/daily_review/2026-11-21.md" in after_evidence["evidence_refs"]

    # 反例让候选暂停：不进首轮准备，也不执行它的检查
    suspended = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"outcome": "counterexample", "summary": "2026-11-22 缩量也炸板", "run_id": "run-002"},
        actor="alice",
    )
    assert suspended["suspended"] is True
    assert suspended["confidence"] <= 0.2
    scene = await PrepareSceneMemory(repo, limit_up_history=None, now=lambda: NOW).execute(
        AGENT_A, scene="screen", codes=["600000"], as_of=AS_OF
    )
    assert scene["items"] == [] and scene["checks"] == []
    assert [it["id"] for it in scene["suspended"]] == ["d-limit-up-lesson"]

    # 有反例的候选不能直接晋级；清除反例只能由 owner 做
    with pytest.raises(InvalidArgument) as exc:
        await UpdateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
        )
    assert exc.value.code == "discipline.counterexample_blocks"
    with pytest.raises(Forbidden) as exc2:
        await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
            AGENT_A,
            "d-limit-up-lesson",
            {"outcome": "cleared_counterexample", "clear_all": True},
            actor="agent:review",
            actor_type="agent",
        )
    assert exc2.value.code == "discipline.owner_only"
    with pytest.raises(InvalidArgument) as exc3:
        await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
            AGENT_A,
            "d-limit-up-lesson",
            {"outcome": "cleared_counterexample"},
            actor="alice",
        )
    assert exc3.value.code == "discipline.invalid"

    cleared = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"outcome": "cleared_counterexample", "clear_all": True},
        actor="alice",
    )
    assert cleared["suspended"] is False and cleared["counterexamples"] == []
    promoted = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
    )
    assert promoted["confirmation_level"] == "owner_confirmed"
    scene_after = await PrepareSceneMemory(repo, now=lambda: NOW).execute(
        AGENT_A, scene="screen", codes=["600000"], as_of=AS_OF
    )
    assert scene_after["candidate_ids"] == [] and [it["id"] for it in scene_after["items"]] == ["d-limit-up-lesson"]


async def test_rejected_candidate_is_locked_and_can_be_revised_by_owner() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    rejected = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": "rejected"}, actor="alice"
    )
    assert rejected["status"] == "rejected"
    with pytest.raises(Forbidden) as exc:
        await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    assert exc.value.code == "discipline.rejected_locked"
    # 用户更正已确认习惯：直接修订正文并留修订记录，不降级为候选
    await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"status": STATUS_ACTIVE, "title": "主板涨停后不追高"},
        actor="alice",
    )
    corrected = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {
            "outcome": "correction",
            "correction": "涨停后次日竞价不追",
            "patch": {"reason": "用户更正后的口径", "title": "涨停后次日竞价不追"},
        },
        actor="alice",
    )
    assert corrected["confirmation_level"] == "owner_confirmed"
    assert corrected["effective_after"] is True
    assert corrected["reason"] == "用户更正后的口径"
    assert corrected["title"] == "涨停后次日竞价不追"
    assert any("用户纠正" in line for line in corrected["evidence"])


async def test_owner_edit_without_explicit_confirm_does_not_promote_candidate() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    edited = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"title": "近60日收盘涨停过不追（改措辞）"}, actor="alice"
    )
    assert edited["confirmation_level"] == "agent_inferred"
    assert edited["pending"] is True
    # 普通编辑不能写 confirmed_by，否则前端会当成 owner 维护并隐藏确认/打回。
    assert not edited["confirmed_by"]
    scene = await PrepareSceneMemory(repo, limit_up_history=None, now=lambda: NOW).execute(
        AGENT_A, scene="screen", codes=["600000"], as_of=AS_OF
    )
    assert "d-limit-up-lesson" in scene["candidate_ids"]
    assert all(it["pending"] for it in scene["items"])
    # 显式 status=active 才是确认。
    confirmed = await UpdateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, "d-limit-up-lesson", {"status": STATUS_ACTIVE}, actor="alice"
    )
    assert confirmed["confirmation_level"] == "owner_confirmed"
    assert confirmed["pending"] is False
    confirmed_scene = await PrepareSceneMemory(
        repo, limit_up_history=None, now=lambda: NOW
    ).execute(AGENT_A, scene="screen", codes=["600000"], as_of=AS_OF)
    assert "d-limit-up-lesson" not in confirmed_scene["candidate_ids"]
    assert all(it["pending"] is False for it in confirmed_scene["items"])


async def test_agent_reproposal_keeps_counterexamples_and_empty_evidence_does_not_raise_confidence() -> None:
    repo = MemRepo()
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    before = (await ListDisciplines(repo).execute(AGENT_A, today=AS_OF))["items"][0]
    # 空 evidence 反馈不抬置信度，避免重复空调用刷高候选。
    empty = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"outcome": "evidence"},
        actor="agent:review",
        actor_type="agent",
    )
    assert empty["confidence"] == before["confidence"]

    # 有内容的过程证据会累积；重提同一 id 时不能把这些反馈字段清零。
    with_evidence = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {
            "outcome": "evidence",
            "summary": "缩量换手更稳",
            "run_id": "run-777",
            "evidence_refs": ["outputs/daily_review/2026-11-22.md"],
        },
        actor="agent:review",
        actor_type="agent",
    )
    reproposed_evidence = await ProposeDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, _proposal()
    )
    assert reproposed_evidence["confidence"] == with_evidence["confidence"]
    assert "run-777" in reproposed_evidence["evidence_refs"]
    assert "outputs/daily_review/2026-11-22.md" in reproposed_evidence["evidence_refs"]
    assert any("缩量换手更稳" in line for line in reproposed_evidence["evidence"])

    await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"outcome": "counterexample", "summary": "2026-11-22 追高回落"},
        actor="alice",
    )
    # Agent 重提同一 id 不能把 owner 记录的反例洗掉。
    reproposed = await ProposeDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, _proposal()
    )
    assert reproposed["counterexamples"] == ["2026-11-22 追高回落"]
    assert reproposed["suspended"] is True
    scene = await PrepareSceneMemory(repo, limit_up_history=None, now=lambda: NOW).execute(
        AGENT_A, scene="screen", codes=["600000"], as_of=AS_OF
    )
    assert scene["items"] == [] and scene["checks"] == []


async def test_update_reloads_row_when_snapshot_is_stale_during_concurrent_withdraw() -> None:
    repo = RacingWriteRepo(
        lambda item: replace(item, status=STATUS_WITHDRAWN, version=item.version + 1)
    )
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-race",
            "kind": KIND_CORE_REMINDER,
            "title": "并发前标题",
            "scenes": ["screen"],
        },
        actor="alice",
    )
    repo.armed = True
    with pytest.raises(Conflict) as exc:
        await UpdateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, "d-race", {"title": "并发后标题"}, actor="alice"
        )
    assert exc.value.code == "memory.conflict"
    row = await repo.get_memory_file(AGENT_A, "memory/disciplines/d-race.md")
    assert row is not None
    current = parse_discipline_file(row.content)
    assert current is not None
    assert current.status == STATUS_WITHDRAWN and current.version == 2


async def test_feedback_reloads_row_when_snapshot_is_stale() -> None:
    repo = StaleSnapshotRepo(
        lambda item: replace(
            item, counterexamples=("并发写入的反例",), confidence=0.2, version=item.version + 1
        )
    )
    await ProposeDiscipline(repo, now=lambda: NOW).execute(AGENT_A, _proposal())
    repo.armed = True
    result = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-limit-up-lesson",
        {"outcome": "evidence", "summary": "并发期间补充的过程证据"},
        actor="agent:review",
        actor_type="agent",
    )
    assert result["suspended"] is True
    assert "并发写入的反例" in result["counterexamples"]


async def test_feedback_effective_after_follows_runtime_eligibility() -> None:
    repo = MemRepo()
    # 过期：状态仍是 active/confirmed，但运行链路不会注入。
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-expired",
            "kind": KIND_CORE_REMINDER,
            "title": "过期提醒",
            "source": "owner",
            "scenes": ["screen"],
            "expires_on": "2026-11-23",
        },
        actor="alice",
    )
    expired = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-expired",
        {"outcome": "evidence", "summary": "过期后仍收到一次过程证据"},
        actor="alice",
    )
    assert expired["effective_after"] is False

    # 被完整覆盖：替代项覆盖原记录全部 scenes/scope，运行链路同样不会注入原记录。
    for item_id, supersedes in (("d-base", []), ("d-replacement", ["d-base"])):
        await CreateDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A,
            {
                "id": item_id,
                "kind": KIND_CORE_REMINDER,
                "title": item_id,
                "source": "owner",
                "scenes": ["screen"],
                "supersedes": supersedes,
            },
            actor="alice",
        )
    replaced = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-base",
        {"outcome": "evidence", "summary": "已被替代"},
        actor="alice",
    )
    assert replaced["effective_after"] is False

    # 只被部分覆盖（替代项只限一个场景）仍可能在别的场景生效。
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-base-partial",
            "kind": KIND_CORE_REMINDER,
            "title": "d-base-partial",
            "source": "owner",
            "scenes": ["screen", "buy"],
        },
        actor="alice",
    )
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-partial",
            "kind": KIND_CORE_REMINDER,
            "title": "d-partial",
            "source": "owner",
            "scenes": ["screen"],
            "supersedes": ["d-base-partial"],
        },
        actor="alice",
    )
    partial = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-base-partial",
        {"outcome": "evidence", "summary": "只覆盖 screen"},
        actor="alice",
    )
    assert partial["effective_after"] is True


class _SiblingChangesDuringWrite(MemRepo):
    """反馈写入目标记录时模拟并发新增完整替代项，验证 effective_after 按最新全量计算。"""

    def __init__(self, target_id: str) -> None:
        super().__init__()
        self.target_id = target_id
        self.armed = False

    async def write_memory_file(self, **kwargs):  # type: ignore[no-untyped-def]
        saved = await super().write_memory_file(**kwargs)
        if self.armed:
            self.armed = False
            replacement = build_discipline(
                item_id="d-concurrent-replacement",
                kind=KIND_CORE_REMINDER,
                title="并发替代项",
                source="owner",
                scenes=["screen"],
                supersedes=[self.target_id],
                confirmation_level="owner_confirmed",
                confirmed_by="alice",
            )
            content = render_discipline_file(replacement)
            path = f"memory/disciplines/{replacement.id}.md"
            self.rows[(kwargs["agent_id"], path)] = MemoryFile(
                agent_id=kwargs["agent_id"],
                path=path,
                content=content,
                sha256=sha256_of(content),
                version=1,
                size=len(content.encode("utf-8")),
                updated_at=NOW,
            )
        return saved


async def test_feedback_effective_after_refreshes_sibling_replacements() -> None:
    repo = _SiblingChangesDuringWrite("d-target")
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-target",
            "kind": KIND_CORE_REMINDER,
            "title": "原记录",
            "source": "owner",
            "scenes": ["screen"],
        },
        actor="alice",
    )
    repo.armed = True
    result = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-target",
        {"outcome": "evidence", "summary": "过程中新增了完整替代项"},
        actor="alice",
    )
    assert result["effective_after"] is False


async def test_propose_rejects_scope_dimensions_runtime_never_resolves() -> None:
    repo = MemRepo()
    with pytest.raises(InvalidArgument) as exc:
        await ProposeDiscipline(repo, now=lambda: NOW).execute(
            AGENT_A, _proposal(scope={"room": "r1"})
        )
    assert exc.value.code == "discipline.unsupported_scope"
    created = await ProposeDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A, _proposal(id="d-account-scope", scope={"account": "a1"})
    )
    assert created["scope"] == {"account": "a1"}


def test_failed_scene_preparation_is_visible_in_diagnosis() -> None:
    fact = diagnose_disciplines(
        {"agent_id": str(AGENT_A), "items": [], "count": 0},
        rules=[],
        audit_logs=[
            {
                "action": "memory.scene_prepare",
                "result": "failed",
                "created_at": NOW,
                "detail": {
                    "agent_id": str(AGENT_A),
                    "scene": "review",
                    "automatic": True,
                    "trigger": "wake:schedule.trading_review",
                    "error_type": "OperationalError",
                },
            }
        ],
    )
    assert fact["preparation_failures"] == [
        {
            "prepared_at": NOW,
            "scene": "review",
            "automatic": True,
            "trigger": "wake:schedule.trading_review",
            "error_type": "OperationalError",
        }
    ]


class _FakeMemoryResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeMemorySession:
    def __init__(self, rows) -> None:
        self._rows = rows

    async def execute(self, _stmt):
        return _FakeMemoryResult(self._rows)


@pytest.mark.asyncio
async def test_check_habit_without_mechanical_check_surfaces_as_reminder() -> None:
    item = build_discipline(
        item_id="d-habit-text-only",
        kind=KIND_CHECK_HABIT,
        title="先看板块强度再选股",
        source="owner",
        scenes=["screen"],
        reason="习惯但不带机械检查",
        confirmed_by="alice",
    )
    row = SimpleNamespace(
        path=discipline_path(item.id), content=render_discipline_file(item)
    )
    reader = SqlSceneMemoryReader(_FakeMemorySession([row]))
    snapshot = await reader.load_scene(AGENT_A, "screen", today=AS_OF, scope={})
    assert snapshot.reminders == ("先看板块强度再选股",)
    assert [detail["item_id"] for detail in snapshot.reminders_detail] == [
        "d-habit-text-only"
    ]
    assert snapshot.check_habits == ()
    assert snapshot.item_ids == ("d-habit-text-only",)


@pytest.mark.asyncio
async def test_legacy_unsupported_scope_is_not_reported_effective() -> None:
    repo = MemRepo()
    legacy = build_discipline(
        item_id="d-legacy-strategy",
        kind=KIND_CORE_REMINDER,
        title="旧策略作用域习惯",
        source="owner",
        scenes=["screen"],
        scope={"strategy": "s-1"},
        confirmed_by="alice",
    )
    content = render_discipline_file(legacy)
    await repo.write_memory_file(
        agent_id=AGENT_A,
        path=discipline_path(legacy.id),
        content=content,
        sha256=sha256_of(content),
        size=len(content.encode("utf-8")),
        base_version=0,
    )
    listed = await ListDisciplines(repo).execute(AGENT_A, today=AS_OF)
    item = next(it for it in listed["items"] if it["id"] == "d-legacy-strategy")
    assert item["effective"] is False
    prepared = await PrepareSceneContext(repo, now=lambda: NOW).execute(
        AGENT_A, scene="screen", as_of=AS_OF
    )
    assert "d-legacy-strategy" not in prepared["item_ids"]
    feedback = await RecordDisciplineFeedback(repo, now=lambda: NOW).execute(
        AGENT_A,
        "d-legacy-strategy",
        {"outcome": "evidence", "summary": "运行链路没有 strategy 上下文"},
        actor="alice",
    )
    assert feedback["effective_after"] is False

async def test_always_scene_returns_only_all_scene_effective_disciplines() -> None:
    """通用场景只返回 screen/buy/review 都生效的已确认纪律，单场景规则不泄漏到闲聊。"""
    repo = MemRepo()
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-universal",
            "kind": KIND_CHECK_HABIT,
            "title": "每次对话前先跑 wake_brief",
            "scenes": ["review", "buy", "screen"],
        },
        actor="alice",
    )
    await CreateDiscipline(repo, now=lambda: NOW).execute(
        AGENT_A,
        {
            "id": "d-review-only",
            "kind": KIND_CORE_REMINDER,
            "title": "只在复盘看",
            "scenes": ["review"],
        },
        actor="alice",
    )
    context = PrepareSceneContext(repo, now=lambda: NOW)
    prepared = await context.execute(AGENT_A, scene="always", as_of=AS_OF)
    assert prepared["item_ids"] == ["d-universal"]
    assert prepared["scene"] == "always"
    assert prepared["candidate_count"] == 0
    assert prepared["suspended"] == []
