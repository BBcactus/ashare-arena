"""比赛提示词可编辑 + 按赛期时长的预设模板（item 358-A）。

盯三条不可退让的规则：
1. 预设模板按固定顺序（1w→1m→1q）原样下发，key 是前端的选择标识；
2. 提示词只在**未开赛**可改；保存即版本 +1，空文本 422；
3. 建赛传了 `prompt_text` 就落原文、不被模板覆盖；不传时与旧渲染结果逐字一致。

前半段用假仓储测用例口径（不连库）；后半段用真库 + 后台 HTTP 链路验证
「路由 → 用例 → 落库/审计 → 读回」。
"""
from __future__ import annotations

from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import delete

from app.competition.application.contests import (
    AnnounceContest,
    CreateContest,
    GetContestPrompt,
    SetContestPrompt,
    TransitionContest,
    UpdateContest,
)
from app.competition.domain.contest_prompt import (
    CONTEST_PROMPT_PRESETS,
    CONTEST_PROMPT_VERSION,
    preset_list,
    render_contest_prompt,
)
from app.competition.domain.models import (
    DURATION_DAYS,
    Contest,
    ContestEntry,
    ContestStatus,
    Duration,
    Eligibility,
    EntryStatus,
)
from app.competition.domain.ports import ContestAnnouncement
from app.shared.events.domain.models import NewEvent
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import now_cn
from tests.test_competition import FakeTrading

#: 相位判定在用例里走 `now_cn()`，测试基准必须同源（同 test_competition.py）。
TODAY = now_cn().date()
AGENT_ID = UUID("11111111-1111-1111-1111-111111111111")
ACCOUNT_ID = UUID("22222222-2222-2222-2222-222222222222")

pytestmark = pytest.mark.asyncio(loop_scope="session")


def _contest(**overrides: object) -> Contest:
    base: dict[str, object] = {
        "id": 1,
        "name": "秋季赛",
        "start_date": TODAY + timedelta(days=1),
        "end_date": TODAY + timedelta(days=30),
        "duration": Duration.SPRINT_30,
        "status": ContestStatus.APPLYING,
        "eligibility": Eligibility.OPEN,
    }
    base.update(overrides)
    return Contest(**base)  # type: ignore[arg-type]


class FakeRepo:
    """只覆盖提示词用例用到的端口方法。"""

    def __init__(self, contest: Contest | None = None) -> None:
        self.contest = contest
        self.saved = 0
        self.commits = 0
        self.entries: list[ContestEntry] = []
        self.emitted: list[NewEvent] = []
        self.subscriptions: list[str] = []

    async def create_contest(self, contest: Contest) -> Contest:
        contest.id = 1
        self.contest = contest
        return contest

    async def get_contest(self, contest_id: int) -> Contest | None:
        if self.contest is None or self.contest.id != contest_id:
            return None
        return self.contest

    async def get_contest_refreshed(self, contest_id: int) -> Contest | None:
        # Fake 的「库」就是 self.contest：重读等价于读。
        return await self.get_contest(contest_id)

    async def get_contest_for_update(self, contest_id: int) -> Contest | None:
        return await self.get_contest(contest_id)

    async def save_contest(self, contest: Contest) -> None:
        self.saved += 1
        self.contest = contest

    async def list_entries(self, contest_id: int) -> list[ContestEntry]:
        return list(self.entries)

    async def count_entries(self, contest_id: int) -> int:
        return len(self.entries)

    async def ensure_wake_subscription(self, agent_id, event_type: str) -> None:
        self.subscriptions.append(event_type)

    async def emit(self, event: NewEvent) -> bool:
        self.emitted.append(event)
        return True

    async def commit(self) -> None:
        self.commits += 1

    async def list_announcements(self, contest_id: int) -> list[ContestAnnouncement]:
        return []


# ---------------------------------------------------------------- 预设模板


async def test_presets_are_ordered_1w_1m_1q() -> None:
    assert list(CONTEST_PROMPT_PRESETS) == ["1w", "1m", "1q"]
    assert [item["key"] for item in preset_list()] == ["1w", "1m", "1q"]
    assert [item["name"] for item in preset_list()] == [
        "一周周赛",
        "月度赛",
        "季度赛",
    ]


async def test_presets_are_markdown_with_nonempty_body() -> None:
    for item in preset_list():
        assert item["text"].startswith("# ")
        assert item["text"].strip()
        assert item["text"].endswith("\n")
        # v4 中性规则卡：只写赛制、排名、约束与收尾协议，不含平台策略处方。
        assert "## 比赛信息" in item["text"]
        assert "## 信息与工具" in item["text"]
        assert "## 托管与收尾" in item["text"]
        assert "wake_done" in item["text"]
        for advisory in ("不熟不做", "落后时必须", "连续空仓", "末周", "冲榜"):
            assert advisory not in item["text"]


# ---------------------------------------------------------------- 建赛


async def test_create_with_custom_prompt_keeps_text_and_skips_template() -> None:
    repo = FakeRepo()
    custom = "# 自定义赛制\n\n只说这一句。\n"
    result = await CreateContest(repo).execute(
        name="自定义赛",
        start_date=TODAY + timedelta(days=1),
        prompt_text=custom,
    )
    stored = repo.contest
    assert stored is not None
    assert stored.prompt_text == custom
    # 版本仍记当前模板版本：这是「第 1 版」，之后每次编辑 +1。
    assert stored.prompt_version == CONTEST_PROMPT_VERSION
    assert stored.prompt_text != render_contest_prompt(stored)
    assert result["name"] == "自定义赛"


async def test_create_without_prompt_renders_template_unchanged() -> None:
    repo = FakeRepo()
    await CreateContest(repo).execute(
        name="模板赛", start_date=TODAY + timedelta(days=1)
    )
    stored = repo.contest
    assert stored is not None
    assert stored.prompt_version == CONTEST_PROMPT_VERSION
    assert stored.prompt_text == render_contest_prompt(stored)


async def test_create_with_blank_prompt_is_422() -> None:
    repo = FakeRepo()
    with pytest.raises(InvalidArgument) as exc:
        await CreateContest(repo).execute(
            name="空提示词赛",
            start_date=TODAY + timedelta(days=1),
            prompt_text="   \n",
        )
    assert exc.value.code == "contest.prompt_empty"
    assert repo.contest is None  # 校验在落库前，不留下半建的行


# ---------------------------------------------------------------- 编辑


async def test_get_prompt_reports_editable_before_start() -> None:
    repo = FakeRepo(_contest(prompt_text="v1 正文", prompt_version=1))
    detail = await GetContestPrompt(repo).execute(contest_id=1)
    assert detail == {
        "prompt_text": "v1 正文",
        "prompt_version": 1,
        "status": "applying",
        "editable": True,
    }


async def test_get_prompt_404_when_missing() -> None:
    with pytest.raises(NotFound):
        await GetContestPrompt(FakeRepo()).execute(contest_id=1)


async def test_set_prompt_bumps_version_and_reads_back() -> None:
    repo = FakeRepo(_contest(prompt_text="v1 正文", prompt_version=1))
    result = await SetContestPrompt(repo).execute(
        contest_id=1, prompt_text="# 新正文\n"
    )
    assert result["prompt_version"] == 2
    assert result["previous_version"] == 1
    assert repo.contest is not None
    assert repo.contest.prompt_text == "# 新正文\n"
    assert repo.commits == 1
    assert (await GetContestPrompt(repo).execute(contest_id=1))["prompt_text"] == "# 新正文\n"


async def test_set_prompt_on_legacy_contest_starts_at_version_1() -> None:
    repo = FakeRepo(_contest(prompt_text=None, prompt_version=None))
    result = await SetContestPrompt(repo).execute(contest_id=1, prompt_text="自定正文")
    assert result["prompt_version"] == 1


async def test_set_prompt_after_start_is_409() -> None:
    repo = FakeRepo(
        _contest(
            status=ContestStatus.RUNNING,
            start_date=TODAY - timedelta(days=1),
            prompt_text="v1 正文",
            prompt_version=1,
        )
    )
    with pytest.raises(Conflict) as exc:
        await SetContestPrompt(repo).execute(contest_id=1, prompt_text="想改")
    assert exc.value.http_status == 409
    assert exc.value.message == "已开赛不可改"
    assert repo.contest is not None
    assert repo.contest.prompt_text == "v1 正文"  # 未写库


async def test_set_prompt_blank_is_422() -> None:
    repo = FakeRepo(_contest(prompt_text="v1 正文", prompt_version=1))
    with pytest.raises(InvalidArgument) as exc:
        await SetContestPrompt(repo).execute(contest_id=1, prompt_text=" \n\t")
    assert exc.value.code == "contest.prompt_empty"


async def test_update_contest_accepts_prompt_before_start_only() -> None:
    repo = FakeRepo(_contest(prompt_text="v1 正文", prompt_version=1))
    await UpdateContest(repo).execute(contest_id=1, prompt_text="v2 正文")
    assert repo.contest is not None
    assert repo.contest.prompt_text == "v2 正文"
    assert repo.contest.prompt_version == 2

    running = FakeRepo(
        _contest(
            status=ContestStatus.RUNNING,
            start_date=TODAY - timedelta(days=1),
            prompt_text="v1 正文",
            prompt_version=1,
        )
    )
    with pytest.raises(Conflict):
        await UpdateContest(running).execute(contest_id=1, prompt_text="v2 正文")
    assert running.contest is not None
    assert running.contest.prompt_text == "v1 正文"


# ---------------------------------------------------------------- 开赛下发不覆盖自定义文本


async def test_announce_does_not_overwrite_custom_prompt() -> None:
    repo = FakeRepo(_contest(prompt_text="# 自定义\n", prompt_version=3))
    repo.entries = [
        ContestEntry(
            id=1,
            contest_id=1,
            agent_id=AGENT_ID,
            account_id=ACCOUNT_ID,
            status=EntryStatus.ACTIVE,
        )
    ]
    await AnnounceContest(repo).execute(contest_id=1)
    assert repo.contest is not None
    assert repo.contest.prompt_text == "# 自定义\n"
    assert repo.contest.prompt_version == 3
    assert repo.emitted[0].payload["prompt"] == "# 自定义\n"
    assert repo.emitted[0].payload["prompt_version"] == 3


async def test_announce_binds_legacy_contest_without_prompt() -> None:
    repo = FakeRepo(_contest(prompt_text=None, prompt_version=None))
    repo.entries = [
        ContestEntry(
            id=1,
            contest_id=1,
            agent_id=AGENT_ID,
            account_id=ACCOUNT_ID,
            status=EntryStatus.ACTIVE,
        )
    ]
    await AnnounceContest(repo).execute(contest_id=1)
    assert repo.contest is not None
    assert repo.contest.prompt_version == CONTEST_PROMPT_VERSION
    assert repo.contest.prompt_text == render_contest_prompt(repo.contest)


# ---------------------------------------------------------------- 开赛闸门（item 365）


async def test_transition_to_running_rejects_blank_prompt() -> None:
    """空白提示词开赛被拒：422 且不写状态、不发事件（用例层）。"""
    repo = FakeRepo(_contest(start_date=TODAY, prompt_text="   \n"))
    with pytest.raises(InvalidArgument) as exc:
        await TransitionContest(repo, FakeTrading()).execute(
            contest_id=1, target=ContestStatus.RUNNING
        )
    assert exc.value.code == "contest.prompt_empty"
    assert exc.value.http_status == 422
    assert exc.value.message == "开赛前必须填写比赛提示词"
    assert repo.contest is not None
    assert repo.contest.status is ContestStatus.APPLYING  # 状态未迁移
    assert repo.emitted == []  # 没有 status_changed / announced
    assert repo.commits == 0


async def test_transition_to_running_allows_legacy_unbound_prompt() -> None:
    """本功能上线前建的老场次：开赛下发时由 AnnounceContest 按模板补绑，放行。"""
    repo = FakeRepo(_contest(start_date=TODAY, prompt_text=None, prompt_version=None))
    out = await TransitionContest(repo, FakeTrading()).execute(
        contest_id=1, target=ContestStatus.RUNNING
    )
    assert out["status"] == ContestStatus.RUNNING.value


async def test_transition_to_running_with_prompt_succeeds() -> None:
    repo = FakeRepo(_contest(start_date=TODAY, prompt_text="# 本场规则\n"))
    out = await TransitionContest(repo, FakeTrading()).execute(
        contest_id=1, target=ContestStatus.RUNNING
    )
    assert out["status"] == ContestStatus.RUNNING.value
    assert out["previous_status"] == ContestStatus.APPLYING.value


# ---------------------------------------------------------------- 真库 + 后台 HTTP 链路

def _headers() -> dict[str, str]:
    """后台会话 + CSRF 头（写请求必须带 `X-Admin-Request: 1`）。"""
    from app.core.config import settings

    return {"cookie": f"{settings.admin_cookie_name}=tok", "x-admin-request": "1"}


class _FakeAuth:
    """替换 `AuthenticateAdminSession`：跳过登录，直接给一个全权管理员。"""

    def __init__(self, principal) -> None:
        self.principal = principal

    def __call__(self, repo):
        return self

    async def execute(self, token, *, policy=None, slide=None):
        return self.principal


def _admin_principal():
    from app.identity.domain.admin import AdminPrincipal, AdminRole, AdminStatus, AdminUser

    user = AdminUser(
        id="u-180",
        username="prompt-admin",
        display_name=None,
        role="super_admin",
        status=AdminStatus.ACTIVE,
        failed_attempts=0,
        locked_until=None,
        must_change_password=False,
        last_login_at=None,
        password_hash="x",
    )
    return AdminPrincipal(
        user=user,
        role=AdminRole("super_admin", None, ("*",)),
        session_id="s-180",
        permissions=("*",),
    )


@pytest.fixture()
def admin_auth(monkeypatch):
    from app.identity.api import admin_deps

    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth(_admin_principal()))


async def _seed_contest(
    *,
    status: ContestStatus,
    start_offset: int,
    name: str = "提示词用例赛",
    prompt_text: str | None = None,
) -> int:
    from app.competition.infrastructure.sql_repository import SqlContestRepository
    from app.shared.infra.db import session_scope

    start = TODAY + timedelta(days=start_offset)
    async with session_scope() as session:
        created = await SqlContestRepository(session).create_contest(
            Contest(
                id=None,
                name=name,
                start_date=start,
                end_date=start + timedelta(days=DURATION_DAYS[Duration.SPRINT_30]),
                duration=Duration.SPRINT_30,
                status=status,
                eligibility=Eligibility.OPEN,
                prompt_text=prompt_text,
            )
        )
    assert created.id is not None
    return created.id


async def _cleanup(contest_id: int) -> None:
    from app.competition.infrastructure.models import Contest as ContestRow
    from app.competition.infrastructure.models import ContestEntry as EntryRow
    from app.shared.infra.db import session_scope
    from app.shared.infra.models import AuditLog

    async with session_scope() as session:
        await session.execute(delete(EntryRow).where(EntryRow.contest_id == contest_id))
        await session.execute(delete(ContestRow).where(ContestRow.id == contest_id))
        await session.execute(
            delete(AuditLog).where(
                AuditLog.subject_type == "contest",
                AuditLog.subject_id == str(contest_id),
            )
        )


async def test_presets_endpoint_returns_three_in_order(api_client, admin_auth) -> None:
    resp = await api_client.get(
        "/api/v1/admin/contests/prompt-presets", headers=_headers()
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert [item["key"] for item in data] == ["1w", "1m", "1q"]
    assert all(item["name"] and item["text"] for item in data)


async def test_prompt_roundtrip_bumps_version_and_writes_audit(
    api_client, admin_auth
) -> None:
    from sqlalchemy import select

    from app.competition.infrastructure.sql_repository import SqlContestRepository
    from app.shared.infra.db import session_scope
    from app.shared.infra.models import AuditLog

    contest_id = await _seed_contest(status=ContestStatus.APPLYING, start_offset=1)
    try:
        before = await api_client.get(
            f"/api/v1/admin/contests/{contest_id}/prompt", headers=_headers()
        )
        assert before.status_code == 200, before.text
        assert before.json()["data"]["editable"] is True
        assert before.json()["data"]["prompt_version"] is None

        text = "# 十一月赛规则\n\n- 单票不超过 20%\n"
        saved = await api_client.put(
            f"/api/v1/admin/contests/{contest_id}/prompt",
            json={"prompt_text": text},
            headers=_headers(),
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["data"]["prompt_version"] == 1
        assert saved.json()["data"]["prompt_text"] == text

        read_back = await api_client.get(
            f"/api/v1/admin/contests/{contest_id}/prompt", headers=_headers()
        )
        assert read_back.json()["data"]["prompt_text"] == text
        assert read_back.json()["data"]["prompt_version"] == 1

        async with session_scope() as session:
            stored = await SqlContestRepository(session).get_contest(contest_id)
            audit = (
                await session.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "admin.contest.prompt_update",
                        AuditLog.subject_id == str(contest_id),
                    )
                )
            ).all()
        assert stored is not None
        assert stored.prompt_text == text
        assert stored.prompt_version == 1
        assert len(audit) == 1
        assert audit[0].detail["prompt_version"] == 1
    finally:
        await _cleanup(contest_id)


async def test_prompt_locked_after_start(api_client, admin_auth) -> None:
    contest_id = await _seed_contest(status=ContestStatus.RUNNING, start_offset=-1)
    try:
        resp = await api_client.put(
            f"/api/v1/admin/contests/{contest_id}/prompt",
            json={"prompt_text": "# 想改\n"},
            headers=_headers(),
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["data"]["message"] == "已开赛不可改"
        assert resp.json()["data"]["code"] == "contest.prompt_locked"
    finally:
        await _cleanup(contest_id)


async def test_prompt_empty_is_422(api_client, admin_auth) -> None:
    contest_id = await _seed_contest(status=ContestStatus.APPLYING, start_offset=1)
    try:
        resp = await api_client.put(
            f"/api/v1/admin/contests/{contest_id}/prompt",
            json={"prompt_text": "   "},
            headers=_headers(),
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["data"]["code"] == "contest.prompt_empty"
    finally:
        await _cleanup(contest_id)


async def test_create_with_prompt_text_is_not_overwritten(api_client, admin_auth) -> None:
    custom = "# 闪电赛自定义\n\n今天只做一件事。\n"
    resp = await api_client.post(
        "/api/v1/admin/contests",
        json={
            "name": "自定义提示词赛",
            "start_date": (TODAY + timedelta(days=2)).isoformat(),
            "prompt_text": custom,
        },
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.text
    contest_id = resp.json()["data"]["id"]
    try:
        prompt = await api_client.get(
            f"/api/v1/admin/contests/{contest_id}/prompt", headers=_headers()
        )
        assert prompt.json()["data"]["prompt_text"] == custom
        assert prompt.json()["data"]["prompt_version"] == CONTEST_PROMPT_VERSION
    finally:
        await _cleanup(contest_id)


async def test_create_week_7_contest_is_accepted(api_client, admin_auth) -> None:
    """item 367：后台可选 7 天周赛，后端按 duration 推导 end_date = start + 7 天。"""
    start = TODAY + timedelta(days=2)
    resp = await api_client.post(
        "/api/v1/admin/contests",
        json={
            "name": "7 天周赛",
            "start_date": start.isoformat(),
            "duration": "week_7",
        },
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    try:
        assert data["duration"] == "week_7"
        assert data["end_date"] == (start + timedelta(days=7)).isoformat()
    finally:
        await _cleanup(data["id"])


@pytest.mark.parametrize("blank", ["", "   \n\t"])
async def test_transition_blank_prompt_blocked_and_status_unchanged(
    api_client, admin_auth, blank: str
) -> None:
    """真库 + 后台链路：空白提示词开赛 422，状态仍落在 applying（item 365）。"""
    from app.competition.infrastructure.sql_repository import SqlContestRepository
    from app.shared.infra.db import session_scope

    contest_id = await _seed_contest(
        status=ContestStatus.APPLYING, start_offset=0, prompt_text=blank
    )
    try:
        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/transition",
            json={"status": "running", "reason": "开赛"},
            headers=_headers(),
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["data"]["code"] == "contest.prompt_empty"
        assert resp.json()["data"]["message"] == "开赛前必须填写比赛提示词"

        async with session_scope() as session:
            stored = await SqlContestRepository(session).get_contest(contest_id)
        assert stored is not None
        assert stored.status is ContestStatus.APPLYING
    finally:
        await _cleanup(contest_id)


async def test_transition_with_prompt_starts_contest(api_client, admin_auth) -> None:
    contest_id = await _seed_contest(
        status=ContestStatus.APPLYING, start_offset=0, prompt_text="# 本场规则\n"
    )
    try:
        resp = await api_client.post(
            f"/api/v1/admin/contests/{contest_id}/transition",
            json={"status": "running"},
            headers=_headers(),
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["status"] == ContestStatus.RUNNING.value
        assert resp.json()["data"]["previous_status"] == ContestStatus.APPLYING.value
    finally:
        await _cleanup(contest_id)


async def test_managed_presets_crud_conflict_and_audit(api_client, admin_auth) -> None:
    # 共享真库里可能残留历史跑的同 key 审计行（按名字生成 key），先记基线，只核对本次新增。
    from sqlalchemy import func as _func
    from sqlalchemy import select

    from app.competition.infrastructure.models import ContestPromptPreset
    from app.shared.infra.db import session_scope
    from app.shared.infra.models import AuditLog

    async with session_scope() as session:
        baseline_id = int((await session.scalar(select(_func.max(AuditLog.id)))) or 0)
    created = await api_client.post("/api/v1/admin/contests/prompt-presets", headers=_headers(), json={
        "name": "模板管理测试", "text": "# 初版规则\n测试正文", "expected_version": 0,
    })
    assert created.status_code == 200, created.text
    data = created.json()["data"]
    key = data["key"]
    path = f"/api/v1/admin/contests/prompt-presets/{key}"
    try:
        assert data["version"] == 1 and data["builtin"] is False
        listed = await api_client.get("/api/v1/admin/contests/prompt-presets", headers=_headers())
        assert any(item["key"] == key and item["text"] == data["text"] for item in listed.json()["data"])
        changed = await api_client.put(path, headers=_headers(), json={
            "name": "模板管理测试改名", "text": "# 新版", "expected_version": 1,
        })
        assert changed.status_code == 200, changed.text
        assert changed.json()["data"]["version"] == 2
        stale = await api_client.put(path, headers=_headers(), json={
            "name": "过期修改", "text": "不能覆盖", "expected_version": 1,
        })
        assert stale.status_code == 409
        stale_delete = await api_client.request("DELETE", path, headers=_headers(), json={"expected_version": 1})
        assert stale_delete.status_code == 409
        empty = await api_client.put(path, headers=_headers(), json={
            "name": " ", "text": "正文", "expected_version": 2,
        })
        assert empty.status_code == 422
        removed = await api_client.request("DELETE", path, headers=_headers(), json={"expected_version": 2})
        assert removed.status_code == 200, removed.text
        listed = await api_client.get("/api/v1/admin/contests/prompt-presets", headers=_headers())
        assert not any(item["key"] == key for item in listed.json()["data"])
        async with session_scope() as session:
            logs = (await session.scalars(select(AuditLog).where(
                AuditLog.subject_type == "contest_prompt_preset", AuditLog.subject_id == key,
                AuditLog.id > baseline_id,
            ).order_by(AuditLog.id))).all()
            assert [row.action for row in logs] == [
                "admin.contest.preset_save", "admin.contest.preset_save", "admin.contest.preset_delete",
            ]
    finally:
        async with session_scope() as session:
            await session.execute(delete(ContestPromptPreset).where(ContestPromptPreset.key == key))
            await session.execute(delete(AuditLog).where(AuditLog.subject_type == "contest_prompt_preset", AuditLog.subject_id == key))


async def test_preset_and_notification_writes_require_write_permission(api_client, monkeypatch) -> None:
    from dataclasses import replace

    from app.identity.api import admin_deps

    principal = replace(_admin_principal(), permissions=("contest:contest:read",))
    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth(principal))
    for method, path, body in [
        ("POST", "/api/v1/admin/contests/prompt-presets", {"name": "未授权", "text": "正文"}),
        ("PUT", "/api/v1/admin/contests/prompt-presets/1w", {"name": "未授权", "text": "正文"}),
        ("DELETE", "/api/v1/admin/contests/prompt-presets/1w", {"expected_version": 1}),
        ("POST", "/api/v1/admin/contests/1/announcements", {"request_id": "33333333-3333-3333-3333-333333333333"}),
    ]:
        response = await api_client.request(method, path, headers=_headers(), json=body)
        assert response.status_code == 403, response.text


async def test_cancel_contest_requires_write_permission(api_client, monkeypatch) -> None:
    """取消赛事会退钱/归档，必须持写权限：只有读权限的管理员 403（审计 P1-09）。"""
    from dataclasses import replace

    from app.identity.api import admin_deps

    principal = replace(_admin_principal(), permissions=("contest:contest:read",))
    monkeypatch.setattr(admin_deps, "SqlAdminRepository", lambda session: object())
    monkeypatch.setattr(admin_deps, "AuthenticateAdminSession", _FakeAuth(principal))

    response = await api_client.request(
        "POST",
        "/api/v1/admin/contests/1/cancel",
        headers=_headers(),
        json={"reason": "未授权取消"},
    )
    assert response.status_code == 403, response.text


async def test_manual_notification_is_transactional_and_gates_phase() -> None:
    from app.competition.application.contests import PushContestAnnouncement

    repo = FakeRepo(_contest(start_date=TODAY, status=ContestStatus.RUNNING, prompt_text="# 自定义赛制", prompt_version=3))
    repo.entries = [ContestEntry(id=1, contest_id=1, agent_id=AGENT_ID, account_id=ACCOUNT_ID, status=EntryStatus.ACTIVE)]
    request_id = UUID("33333333-3333-3333-3333-333333333333")
    result = await PushContestAnnouncement(repo).execute(contest_id=1, request_id=request_id, message="  补充说明  ")
    assert result["created"] == 1
    assert repo.commits == 0  # 路由统一提交事件和审计；用例不能提前提交。
    assert repo.emitted[0].payload["message"] == "补充说明"
    assert repo.emitted[0].payload["prompt"] == "# 自定义赛制"
    assert repo.emitted[0].dedupe_key.endswith(str(request_id))
    repo.contest.status = ContestStatus.CANCELLED
    with pytest.raises(Conflict):
        await PushContestAnnouncement(repo).execute(contest_id=1, request_id=request_id)


async def test_restore_builtin_keeps_version_monotonic() -> None:
    from app.competition.application.prompt_presets import (
        DeletePromptPreset,
        ListPromptPresets,
        SavePromptPreset,
    )

    class PresetRepo:
        def __init__(self):
            self.items = {}

        async def list(self):
            return list(self.items.values())

        async def save(self, preset, expected_version):
            previous = self.items.get(preset.key)
            if (previous.version if previous else 0) != expected_version:
                return False
            self.items[preset.key] = preset
            return True

    repo = PresetRepo()
    await SavePromptPreset(repo).execute(key="1w", name="新版周赛", text="# 新版", expected_version=0)
    await DeletePromptPreset(repo).execute(key="1w", expected_version=1)
    restored = (await ListPromptPresets(repo).execute())[0]
    assert restored["version"] == 2
    assert restored["customized"] is False
    assert restored["text"] == CONTEST_PROMPT_PRESETS["1w"]["text"]
    with pytest.raises(Conflict):
        await SavePromptPreset(repo).execute(key="1w", name="过期页面", text="# 不能覆盖", expected_version=1)


async def test_admin_push_route_records_audit_and_dedupes(api_client, admin_auth) -> None:
    from uuid import uuid4

    from sqlalchemy import select

    from app.shared.infra.db import session_scope
    from app.shared.infra.models import AuditLog
    from tests.test_contest_announcements_api import _cleanup as cleanup_announcements
    from tests.test_contest_announcements_api import _seed

    contest_id = await _seed(started=True)
    request_id = str(uuid4())
    path = f"/api/v1/admin/contests/{contest_id}/announcements"
    try:
        body = {"request_id": request_id, "message": "接口主动推送测试"}
        response = await api_client.post(path, headers=_headers(), json=body)
        assert response.status_code == 200, response.text
        assert response.json()["data"]["created"] == 2
        retry = await api_client.post(path, headers=_headers(), json=body)
        assert retry.status_code == 200
        assert retry.json()["data"]["created"] == 0
        status = await api_client.get(path, headers=_headers())
        assert status.json()["data"]["announced_count"] == 2
        async with session_scope() as session:
            audits = (await session.scalars(select(AuditLog).where(
                AuditLog.action == "admin.contest.announce", AuditLog.subject_id == str(contest_id),
            ))).all()
            assert len(audits) == 2
            assert {row.detail["created"] for row in audits} == {0, 2}
    finally:
        await cleanup_announcements([contest_id])
        async with session_scope() as session:
            await session.execute(delete(AuditLog).where(
                AuditLog.action == "admin.contest.announce", AuditLog.subject_id == str(contest_id),
            ))


async def test_effective_prompt_neutralizes_legacy_running_card_and_preserves_custom() -> None:
    """存量旧版规则卡按新中性规则卡展示；自定义文本不动，库内快照保持原样。"""
    from app.competition.domain.contest_prompt import (
        effective_contest_prompt,
        effective_contest_prompt_version,
        has_legacy_advisory,
    )

    legacy_text = (
        "## 这一周怎么打\n\n"
        "- 不熟不做：没有把握就空仓。\n"
        "- 周五评估周末风险，落后必须冲刺追赶。\n"
    )
    legacy = _contest(prompt_version=3, prompt_text=legacy_text)
    effective = effective_contest_prompt(legacy)
    assert legacy.prompt_text == legacy_text  # 库内原值不被改写
    assert has_legacy_advisory(legacy_text)
    assert effective_contest_prompt_version(legacy) == CONTEST_PROMPT_VERSION
    assert "wake_done" in effective
    for banned in ("不熟不做", "必须冲刺", "连续空仓", "末周不为冲榜"):
        assert banned not in effective

    custom = _contest(prompt_version=3, prompt_text="# 自定义\n\n只做主板首板。\n")
    assert effective_contest_prompt(custom) == "# 自定义\n\n只做主板首板。\n"
    assert effective_contest_prompt_version(custom) == 3

    unbound = _contest(prompt_version=None, prompt_text=None)
    assert effective_contest_prompt(unbound) == ""
    assert effective_contest_prompt_version(unbound) is None
