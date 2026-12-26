"""用户通道单测：口令哈希、JWT、注册/登录、我的 agent 隔离。

不连库（Fake 仓储）。三条要守住的口径：
1. 口令只存 `pbkdf2_sha256$...`，脏哈希一律校验失败（不能变成「口令正确」）；
2. JWT 过期 / 伪造 / `typ` 不对都抛 `Forbidden`，错误信息不泄露细节；
3. 登录失败不区分「用户不存在」和「口令错」，避免枚举用户名。
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
import pytest

from app.identity.application.admin_users import UnlockUser
from app.identity.application.onboarding import (
    APIKEY_PLACEHOLDER,
    connect_info,
    mcp_config,
    onboarding_prompt,
)
from app.identity.application.users import (
    LoginUser,
    RegisterUser,
    load_user,
    pick_owned_agent,
    token_version_matches,
)
from app.identity.domain import password as password_module
from app.identity.domain.models import (
    Agent,
    AgentStatus,
    AutoLevel,
    Mandate,
    Principal,
    PrincipalKind,
    UserAccount,
)
from app.identity.domain.password import hash_password, verify_password
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
    RateLimited,
)
from app.shared.kernel.jwt import ALGORITHM, TokenError, decode_token, encode_token
from tests.auth_throttle_fakes import InMemoryAuthThrottle, login_policy
from tests.identity_fixtures import agent_uuid, principal_uuid, user_uuid

SECRET = "test-secret-0123456789abcdef0123456789"
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)


def _login(
    repo,
    *,
    throttle: InMemoryAuthThrottle | None = None,
    policy=None,
) -> LoginUser:
    return LoginUser(
        repo,
        jwt_secret=SECRET,
        ttl_hours=1,
        throttle=throttle if throttle is not None else InMemoryAuthThrottle(),
        policy=policy if policy is not None else login_policy(),
    )


class FakeRepo:
    def __init__(self) -> None:
        self.principals: dict[int, Principal] = {}
        self.users: dict[int, UserAccount] = {}
        self.hashes: dict[int, str] = {}
        self.agents: list[Agent] = []
        self.logins: list[tuple[int, datetime]] = []
        self.commits = 0

    async def create_principal(self, *, kind: str, display_name: str) -> Principal:
        principal = Principal(
            id=principal_uuid(len(self.principals) + 1),
            kind=PrincipalKind(kind),
            display_name=display_name,
            created_at=NOW,
        )
        self.principals[principal.id] = principal
        return principal

    async def create_user_account(
        self, *, principal_id: int, username: str, password_hash: str, display_name: str
    ) -> UserAccount:
        user = UserAccount(
            id=user_uuid(len(self.users) + 1),
            principal_id=principal_id,
            username=username,
            display_name=display_name,
        )
        self.users[user.id] = user
        self.hashes[user.id] = password_hash
        return user

    async def get_user_by_username(self, username: str) -> UserAccount | None:
        return next((u for u in self.users.values() if u.username == username), None)

    async def get_user_by_principal(self, principal_id: int) -> UserAccount | None:
        return next((u for u in self.users.values() if u.principal_id == principal_id), None)

    async def get_password_hash(self, user_account_id: int) -> str | None:
        return self.hashes.get(user_account_id)

    async def get_user_by_id(self, user_account_id: int) -> UserAccount | None:
        return self.users.get(user_account_id)

    async def list_user_accounts(self) -> list[UserAccount]:
        return list(self.users.values())

    async def update_user_password(
        self, user_account_id: int, *, password_hash: str
    ) -> None:
        self.hashes[user_account_id] = password_hash

    async def bump_user_token_version(self, user_account_id: int) -> int | None:
        user = self.users.get(user_account_id)
        if user is None:
            return None
        new_version = user.token_version + 1
        self.users[user_account_id] = replace(user, token_version=new_version)
        return new_version

    async def bump_user_credential_version(self, user_account_id: int) -> int | None:
        user = self.users.get(user_account_id)
        if user is None:
            return None
        new_version = user.credential_version + 1
        self.users[user_account_id] = replace(
            user, credential_version=new_version
        )
        return new_version

    async def update_user_status(
        self, user_account_id: int, *, status: str
    ) -> UserAccount | None:
        user = self.users.get(user_account_id)
        if user is None:
            return None
        self.users[user_account_id] = replace(user, status=status)
        return self.users[user_account_id]

    async def update_user_display_name(
        self, user_account_id: int, *, display_name: str
    ) -> UserAccount | None:
        user = self.users.get(user_account_id)
        if user is None:
            return None
        self.users[user_account_id] = replace(user, display_name=display_name)
        return self.users[user_account_id]

    async def touch_user_login(self, user_account_id: int, *, at: datetime) -> None:
        self.logins.append((user_account_id, at))

    async def list_agents_by_owner(
        self, owner_user_id: int, *, include_deleted: bool = False
    ) -> list[Agent]:
        return [
            a
            for a in self.agents
            if a.owner_user_id == owner_user_id
            and (include_deleted or a.deleted_at is None)
        ]

    async def commit(self) -> None:
        self.commits += 1


def _agent(number: int, owner: UUID | None) -> Agent:
    return Agent(
        id=agent_uuid(number),
        principal_id=principal_uuid(100 + number),
        name=f"a{number}",
        role="稳健打板手",
        mandate=Mandate(
            max_position_pct=0.2,  # type: ignore[arg-type]
            max_gross_pct=1.0,  # type: ignore[arg-type]
            max_daily_loss_pct=0.03,  # type: ignore[arg-type]
            max_trades_per_day=5,
        ),
        status=AgentStatus.ACTIVE,
        auto_level=AutoLevel.L2,
        autoexec_enabled=False,
        memory_namespace=f"agent.a{number}",
        owner_user_id=owner,
    )


# ------------------------------------------------------------------ 口令


def test_password_round_trip_and_salt():
    h1, h2 = hash_password("correct horse"), hash_password("correct horse")
    assert h1 != h2  # 每次加盐
    assert verify_password("correct horse", h1)
    assert not verify_password("wrong horse", h1)


@pytest.mark.parametrize("stored", ["", "garbage", "md5$1$aa$bb", "pbkdf2_sha256$x$aa$bb"])
def test_dirty_hash_never_verifies(stored):
    assert verify_password("anything", stored) is False


def test_empty_password_refused():
    with pytest.raises(ValueError):
        hash_password("")


# ------------------------------------------------------------------ JWT


def test_token_round_trip():
    token, expires_at = encode_token(
        subject=principal_uuid(42), claims={"uid": user_uuid(7), "name": "awu"}, secret=SECRET, ttl_hours=1
    )
    payload = decode_token(token, secret=SECRET)
    assert payload["subject"] == principal_uuid(42)
    assert payload["uid"] == user_uuid(7)
    assert expires_at > datetime.now(UTC)


@pytest.mark.parametrize(
    ("subject", "uid"),
    [("42", str(user_uuid(7))), (str(principal_uuid(42)), 7)],
)
def test_numeric_identity_claims_require_a_new_login(subject, uid):
    token = jwt.encode({"sub": subject, "uid": uid, "typ": "user"}, SECRET, algorithm=ALGORITHM)
    with pytest.raises(TokenError) as error:
        decode_token(token, secret=SECRET)
    assert error.value.http_status == 401


def test_expired_token_rejected():
    now = int((datetime.now(UTC) - timedelta(hours=2)).timestamp())
    expired = jwt.encode(
        {"sub": "1", "typ": "user", "iat": now, "exp": now + 60}, SECRET, algorithm="HS256"
    )
    with pytest.raises(TokenError):
        decode_token(expired, secret=SECRET)


def test_wrong_secret_and_wrong_type_rejected():
    token, _ = encode_token(subject=principal_uuid(1), secret=SECRET, ttl_hours=1)
    with pytest.raises(TokenError):
        decode_token(token, secret="other-secret-0123456789abcdef0123456")
    agent_token = jwt.encode(
        {"sub": "1", "typ": "agent", "exp": int(NOW.timestamp()) + 600}, SECRET, algorithm="HS256"
    )
    with pytest.raises(TokenError):
        decode_token(agent_token, secret=SECRET)


# ------------------------------------------------------------------ 注册 / 登录


@pytest.mark.asyncio
async def test_register_normalizes_and_hashes():
    repo = FakeRepo()
    user = await RegisterUser(repo).execute(username="  AWu  ", password="12345678")
    assert user.username == "awu"
    assert user.display_name == "awu"
    assert repo.hashes[user.id].startswith("pbkdf2_sha256$")
    assert "12345678" not in repo.hashes[user.id]
    assert repo.principals[user.principal_id].kind is PrincipalKind.USER
    assert repo.commits == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("username", ["ab", "有中文", "a b", "x" * 33])
async def test_register_rejects_bad_username(username):
    with pytest.raises(InvalidArgument):
        await RegisterUser(FakeRepo()).execute(username=username, password="12345678")


@pytest.mark.asyncio
async def test_register_rejects_weak_password_and_duplicates():
    repo = FakeRepo()
    with pytest.raises(InvalidArgument):
        await RegisterUser(repo).execute(username="awu", password="short")
    await RegisterUser(repo).execute(username="awu", password="12345678")
    with pytest.raises(Conflict) as duplicate:
        await RegisterUser(repo).execute(username="awu", password="12345678")
    # VULN-05：不再回显用户名、不说「已被占用」
    assert duplicate.value.code == "user.registration_failed"
    assert "awu" not in duplicate.value.message
    assert duplicate.value.message == "注册失败，请检查填写信息"


@pytest.mark.asyncio
async def test_register_requires_matching_invite_code_when_configured():
    repo = FakeRepo()
    uc = RegisterUser(repo, required_invite_code="invite-secret-123")
    with pytest.raises(Conflict) as missing:
        await uc.execute(username="awu", password="12345678")
    with pytest.raises(Conflict) as wrong:
        await uc.execute(username="awu", password="12345678", invite_code="nope")
    # 错码与重名必须是同一个响应，不泄露账号是否存在
    assert missing.value.code == wrong.value.code == "user.registration_failed"
    assert missing.value.message == wrong.value.message
    user = await uc.execute(
        username="awu", password="12345678", invite_code="invite-secret-123"
    )
    assert user.username == "awu"


@pytest.mark.asyncio
async def test_register_failure_does_not_echo_username_for_duplicate_with_invite():
    """邀请码正确但用户名已存在：仍走统一文案，不回显用户名（枚举收敛）。"""
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    uc = RegisterUser(repo, required_invite_code="invite-secret-123")
    with pytest.raises(Conflict) as exc:
        await uc.execute(
            username="awu", password="12345678", invite_code="invite-secret-123"
        )
    assert "awu" not in str(exc.value)
    assert exc.value.code == "user.registration_failed"


@pytest.mark.asyncio
async def test_login_issues_token_and_touches_last_login():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    outcome = await _login(repo).execute(username="AWU", password="12345678")
    token, expires_at, user = outcome.token, outcome.expires_at, outcome.user
    payload = decode_token(token, secret=SECRET)
    assert payload["subject"] == user.principal_id
    assert payload["uid"] == user.id
    assert repo.logins and repo.logins[0][0] == user.id
    assert expires_at > datetime.now(UTC)


@pytest.mark.asyncio
async def test_login_token_carries_current_token_version():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    outcome = await _login(repo).execute(username="awu", password="12345678")
    token, user = outcome.token, outcome.user
    payload = decode_token(token, secret=SECRET)
    assert payload["ver"] == 0 == user.token_version


def test_token_version_matches_legacy_tokens_and_bump():
    user = UserAccount(
        id=user_uuid(7),
        principal_id=principal_uuid(7),
        username="awu",
        display_name="awu",
    )
    # 加列前签发的 token 没有 ver：账号没改过口令时按 0 兼容。
    assert token_version_matches({"uid": str(user.id)}, user) is True
    assert token_version_matches({"ver": 0}, user) is True

    bumped = replace(user, token_version=1)
    assert token_version_matches({"ver": 0}, bumped) is False
    assert token_version_matches({}, bumped) is False
    assert token_version_matches({"ver": 1}, bumped) is True
    # 畸形声明不当作 0（bool 是 int 子类，必须单独挡）。
    assert token_version_matches({"ver": "0"}, user) is False
    assert token_version_matches({"ver": True}, user) is False


@pytest.mark.asyncio
async def test_login_failures_are_indistinguishable():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    uc = _login(repo)
    with pytest.raises(Forbidden) as wrong_pwd:
        await uc.execute(username="awu", password="bad-password")
    with pytest.raises(Forbidden) as no_user:
        await uc.execute(username="nobody", password="12345678")
    assert wrong_pwd.value.message == no_user.value.message


def test_verify_password_constant_work_burns_cost_for_missing_user(monkeypatch):
    calls: list[int] = []
    real = password_module.hashlib.pbkdf2_hmac

    def spy(name, password, salt, iterations, *args, **kwargs):
        calls.append(iterations)
        return real(name, password, salt, iterations, *args, **kwargs)

    monkeypatch.setattr(password_module.hashlib, "pbkdf2_hmac", spy)
    assert password_module.verify_password_constant_work("12345678", None) is False
    # 不存在的账号也按默认迭代数跑一次 PBKDF2，而不是直接返回 False
    assert calls == [password_module.DEFAULT_ITERATIONS]


@pytest.mark.asyncio
async def test_login_unknown_user_takes_the_constant_work_path(monkeypatch):
    from app.identity.application import users as users_module

    seen: list[str | None] = []
    real = users_module.verify_password_constant_work

    def spy(password: str, stored: str | None) -> bool:
        seen.append(stored)
        return real(password, stored)

    monkeypatch.setattr(users_module, "verify_password_constant_work", spy)
    with pytest.raises(Forbidden):
        await _login(FakeRepo()).execute(username="nobody", password="12345678")
    assert seen == [None]


@pytest.mark.asyncio
async def test_login_constant_cost_hash_runs_off_event_loop(monkeypatch):
    """PBKDF2 校验必须在线程池：hash 阻塞期间事件循环仍能跑别的协程。"""
    from app.identity.application import users as users_module

    started = threading.Event()
    loop_tick = threading.Event()
    seen: dict[str, bool] = {}

    def slow_verify(password: str, stored: str | None) -> bool:
        started.set()
        seen["loop_ran"] = loop_tick.wait(1.0)
        return False

    async def ticker() -> None:
        while not started.is_set():
            await asyncio.sleep(0.001)
        await asyncio.sleep(0)
        loop_tick.set()

    monkeypatch.setattr(users_module, "verify_password_constant_work", slow_verify)
    tick = asyncio.create_task(ticker())
    login = asyncio.create_task(
        _login(FakeRepo()).execute(username="nobody", password="12345678")
    )
    with pytest.raises(Forbidden):
        await login
    await tick
    assert seen["loop_ran"] is True


@pytest.mark.asyncio
async def test_login_lockout_then_auto_recovery_with_retry_after():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    throttle = InMemoryAuthThrottle()
    uc = _login(
        repo, throttle=throttle, policy=login_policy(account_max=3, ip_max=100)
    )
    for _ in range(3):
        with pytest.raises(Forbidden) as failure:
            await uc.execute(
                username="awu", password="bad-password", ip="10.0.0.1", now=NOW
            )
        assert failure.value.code == "auth.bad_credentials"
    # 锁定期内口令正确也拒，429 + Retry-After
    with pytest.raises(RateLimited) as locked:
        await uc.execute(
            username="awu", password="12345678", ip="10.0.0.1", now=NOW
        )
    assert locked.value.code == "auth.rate_limited"
    assert locked.value.retry_after == 900.0
    assert locked.value.response_headers()["Retry-After"] == "900"
    # 到期自动恢复
    later = NOW + timedelta(minutes=15, seconds=1)
    outcome = await uc.execute(
        username="awu", password="12345678", ip="10.0.0.1", now=later
    )
    token = outcome.token
    assert token


@pytest.mark.asyncio
async def test_admin_unlock_clears_username_lockout():
    """P2-5：账号维度锁定可被恶意触发，管理员解锁是合法用户的恢复通道。"""
    repo = FakeRepo()
    user = await RegisterUser(repo).execute(username="awu", password="12345678")
    throttle = InMemoryAuthThrottle()
    uc = _login(
        repo, throttle=throttle, policy=login_policy(account_max=2, ip_max=100)
    )
    for _ in range(2):
        with pytest.raises(Forbidden):
            await uc.execute(username="awu", password="bad-password", now=NOW)
    with pytest.raises(RateLimited):
        await uc.execute(username="awu", password="12345678", now=NOW)

    unlocked = await UnlockUser(repo, throttle).execute(user.id)
    assert unlocked.id == user.id
    token = (await uc.execute(username="awu", password="12345678", now=NOW)).token
    assert token


@pytest.mark.asyncio
async def test_login_success_clears_account_failure_count():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    throttle = InMemoryAuthThrottle()
    uc = _login(
        repo, throttle=throttle, policy=login_policy(account_max=3, ip_max=100)
    )
    for _ in range(2):
        with pytest.raises(Forbidden):
            await uc.execute(username="awu", password="bad-password", now=NOW)
    await uc.execute(username="awu", password="12345678", now=NOW)
    # 成功登录清零后，再错 2 次仍是普通 403；第 3 次触发锁（本次仍 403）
    for _ in range(2):
        with pytest.raises(Forbidden):
            await uc.execute(username="awu", password="bad-password", now=NOW)
    with pytest.raises(Forbidden):
        await uc.execute(username="awu", password="bad-password", now=NOW)
    with pytest.raises(RateLimited):
        await uc.execute(username="awu", password="12345678", now=NOW)


@pytest.mark.asyncio
async def test_login_success_does_not_clear_ip_failure_counter():
    """安全口径：成功只清账号计数，IP 维度按窗口滚动（文档写明的取舍）。"""
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    throttle = InMemoryAuthThrottle()
    uc = _login(
        repo, throttle=throttle, policy=login_policy(account_max=100, ip_max=2)
    )
    with pytest.raises(Forbidden):
        await uc.execute(
            username="awu", password="bad-password", ip="10.0.0.8", now=NOW
        )
    await uc.execute(
        username="awu", password="12345678", ip="10.0.0.8", now=NOW
    )
    with pytest.raises(Forbidden):
        await uc.execute(
            username="awu", password="bad-password", ip="10.0.0.8", now=NOW
        )
    # IP 计数已到 2：下一次请求在 hash 前就被 429
    with pytest.raises(RateLimited):
        await uc.execute(
            username="awu", password="12345678", ip="10.0.0.8", now=NOW
        )


@pytest.mark.asyncio
async def test_unknown_username_is_rate_limited_by_ip():
    repo = FakeRepo()
    uc = _login(repo, policy=login_policy(account_max=100, ip_max=2))
    for name in ("ghost1", "ghost2"):
        with pytest.raises(Forbidden):
            await uc.execute(username=name, password="12345678", ip="10.0.0.2", now=NOW)
    with pytest.raises(RateLimited) as exc:
        await uc.execute(username="ghost3", password="12345678", ip="10.0.0.2", now=NOW)
    assert exc.value.code == "auth.rate_limited"


@pytest.mark.asyncio
async def test_unknown_username_locks_like_an_existing_account():
    repo = FakeRepo()
    await RegisterUser(repo).execute(username="awu", password="12345678")
    uc = _login(repo, policy=login_policy(account_max=2, ip_max=100))
    for _ in range(2):
        with pytest.raises(Forbidden):
            await uc.execute(
                username="nobody", password="12345678", ip="10.0.0.3", now=NOW
            )
    # 换 IP 仍然被账号维度锁住：未知用户名与存在账号同口径
    with pytest.raises(RateLimited):
        await uc.execute(
            username="nobody", password="12345678", ip="10.0.0.4", now=NOW
        )


@pytest.mark.asyncio
async def test_disabled_user_cannot_login_or_load():
    repo = FakeRepo()
    user = await RegisterUser(repo).execute(username="awu", password="12345678")
    repo.users[user.id] = UserAccount(
        id=user.id,
        principal_id=user.principal_id,
        username=user.username,
        display_name=user.display_name,
        status="disabled",
    )
    with pytest.raises(Forbidden) as login:
        await _login(repo).execute(username="awu", password="12345678")
    # BF2：停用账号口令正确也统一回 bad_credentials（与未知用户/错口令同码同文案）
    assert login.value.code == "auth.bad_credentials"
    assert login.value.message == "用户名或口令不对"
    with pytest.raises(Forbidden):
        await load_user(repo, user.principal_id)


# ------------------------------------------------------------------ 我的 agent


@pytest.mark.asyncio
async def test_my_agents_only_returns_owned():
    repo = FakeRepo()
    user = await RegisterUser(repo).execute(username="awu", password="12345678")
    other = await RegisterUser(repo).execute(username="bwu", password="12345678")
    repo.agents = [_agent(1, user.id), _agent(2, other.id), _agent(3, None)]

    mine = await repo.list_agents_by_owner(user.id)
    assert [a.id for a in mine] == [agent_uuid(1)]  # 别人的、平台的都不出现


@pytest.mark.asyncio
async def test_load_user_missing_principal():
    with pytest.raises(NotFound):
        await load_user(FakeRepo(), 999)


# ------------------------------------------------------------------ 用户 JWT 选 agent


def test_pick_owned_agent_prefers_active_then_first():
    agents = [replace(_agent(1, user_uuid(1)), status=AgentStatus.PAUSED), _agent(2, user_uuid(1)), _agent(3, user_uuid(1))]
    assert pick_owned_agent(agents, None).id == agent_uuid(2)  # 跳过 paused
    assert pick_owned_agent(agents, "").id == agent_uuid(2)
    assert pick_owned_agent(agents, str(agent_uuid(3))).id == agent_uuid(3)
    assert pick_owned_agent(agents, agent_uuid(1)).id == agent_uuid(1)  # 显式指定，paused 也照给（后续下单才拦）


def test_pick_owned_agent_rejects_foreign_and_bad_ids():
    agents = [_agent(2, user_uuid(1))]
    with pytest.raises(NotFound):
        pick_owned_agent(agents, str(agent_uuid(9)))  # 不在「我的」列表里
    with pytest.raises(InvalidArgument):
        pick_owned_agent(agents, "abc")
    with pytest.raises(NotFound):
        pick_owned_agent([], None)  # 账号下没 agent


def test_pick_owned_agent_rejects_disabled_unless_read_only_history():
    """用户 JWT 写路径与 apikey 同闸（F2）：停用/软删是 403（不是 401，前端 401 会登出）；
    只读历史入口（`allow_blocked=True`）仍可选。"""
    disabled = replace(_agent(4, user_uuid(1)), status=AgentStatus.DISABLED)
    deleted = replace(disabled, deleted_at=NOW)

    with pytest.raises(Forbidden) as disabled_exc:
        pick_owned_agent([disabled], None)
    assert disabled_exc.value.code == "agent.disabled"
    assert disabled_exc.value.http_status == 403

    with pytest.raises(Forbidden) as deleted_exc:
        pick_owned_agent([deleted], str(agent_uuid(4)))
    assert deleted_exc.value.code == "agent.deleted"  # 软删优先于停用

    # 只读历史入口例外（`require_read_agent`），否则已删 agent 的聊天历史看不到。
    assert pick_owned_agent([deleted], str(agent_uuid(4)), allow_blocked=True).id == agent_uuid(4)


def test_pick_owned_agent_default_prefers_active_then_paused_never_disabled():
    """默认身份顺序 active > paused；paused 与 disabled 并存时选 paused，绝不选 disabled。"""
    disabled = replace(_agent(5, user_uuid(1)), status=AgentStatus.DISABLED)
    paused = replace(_agent(6, user_uuid(1)), status=AgentStatus.PAUSED)
    active = _agent(7, user_uuid(1))

    assert pick_owned_agent([disabled, paused], None).id == agent_uuid(6)
    assert pick_owned_agent([disabled, paused, active], None).id == agent_uuid(7)
    # 显式指定 disabled 仍报阻断，而不是“看起来选到了”。
    with pytest.raises(Forbidden):
        pick_owned_agent([disabled, paused], str(agent_uuid(5)))


# -- 接入配置（切片 Q） ------------------------------------------------------------


def test_connect_info_points_at_the_documented_endpoints() -> None:
    info = connect_info(_agent(3, user_uuid(1)), "http://127.0.0.1:8700/")

    assert info["base_url"] == "http://127.0.0.1:8700"  # 尾斜杠要去掉，否则拼出 //
    assert info["agent"]["agent_id"] == agent_uuid(3)
    urls = info["urls"]
    assert urls["install_md"] == "http://127.0.0.1:8700/api/v1/install.md"
    assert urls["skill_md"] == "http://127.0.0.1:8700/api/v1/skill.md"
    assert urls["stream"].endswith(f"/agent/events/stream?agent_id={agent_uuid(3)}")

    server = info["mcp_config"]["mcpServers"][f"arena-agent-{agent_uuid(3)}"]  # type: ignore[index]
    assert server["type"] == "http"
    assert server["url"] == "http://127.0.0.1:8700/mcp"
    # 明文 apikey 只会出现在签发响应里，模板里永远是占位符
    assert server["headers"]["Authorization"] == f"Bearer {APIKEY_PLACEHOLDER}"


def test_onboarding_prompt_with_code_carries_the_exchange_command() -> None:
    text = onboarding_prompt(_agent(3, user_uuid(1)), "http://h", code="pair_abc")

    assert "pair_abc" in text
    assert "/api/v1/pairing/exchange" in text
    assert "install.md" in text and "skill.md" in text
    # 带配对码时不该再提「人会把 apikey 给你」
    assert "人会把 apikey 直接给你" not in text


def test_onboarding_prompt_without_code_mentions_manual_key() -> None:
    text = onboarding_prompt(_agent(3, user_uuid(1)), "http://h")

    assert "人会把 apikey 直接给你" in text
    assert "pair_" not in text


def test_onboarding_prompt_points_at_workdir_key_file_not_env_var() -> None:
    # 安装器只把 key 写进 workdir/api-key，listener 用 --api-key-file 读、不读环境变量；
    # prompt 既不该教 agent 设环境变量，也不该替旧版本兜底。
    text = onboarding_prompt(_agent(3, user_uuid(1)), "http://h")

    assert "环境变量名用" not in text
    assert "ARENA_API_KEY" not in text
    assert f"~/.arena-runs/agent-{agent_uuid(3)}/api-key" in text
    assert "--api-key-file" in text
    assert "不接受环境变量" in text
    assert "1.2.0" in text


def test_onboarding_prompt_carries_wake_cycle_and_wake_done_contract() -> None:
    # 循环口径与 docs/agent-cycle-and-arena.md 对齐：三类唤醒来源 + 每轮 wake_done 收尾。
    text = onboarding_prompt(_agent(3, user_uuid(1)), "http://h")

    assert "唤醒 → 看 → 记 → 排 → 等待 → 再被唤醒" in text
    assert "event" in text and "schedule" in text and "agenda" in text
    assert "`wake_done`" in text and "acted" in text and "noop" in text and "next_at" in text


def test_mcp_config_accepts_a_real_key_for_the_paste_ready_case() -> None:
    cfg = mcp_config("http://h", apikey="zt_live")
    server = cfg["mcpServers"]["arena-agent-<agent>"]  # type: ignore[index]
    assert server["headers"]["Authorization"] == "Bearer zt_live"


def test_connect_info_uses_agent_id_not_agent_name_in_server_key() -> None:
    # 服务名必须带 agent id：用 agent 名会让「改名」把别人的配置顶掉，
    # 用同一个共享名则后装的直接覆盖先装的。
    info = connect_info(_agent(7, user_uuid(1)), "http://h")
    assert f"arena-agent-{agent_uuid(7)}" in info["mcp_config"]["mcpServers"]  # type: ignore[index]
    assert all(
        f"arena-agent-{agent_uuid(7)}" in client["mcp_config"]["mcpServers"]  # type: ignore[index]
        for client in info["clients"]  # type: ignore[union-attr]
        if client["kind"] == "mcp"
    )


# --------------------------------------------------------- 管理员代管用户


async def _registered() -> tuple[FakeRepo, UserAccount]:
    repo = FakeRepo()
    user = await RegisterUser(repo).execute(username="awu", password="original-pass")
    return repo, user


async def test_admin_reset_generates_hashed_temporary_password():
    from app.identity.application.admin_users import ResetUserPassword

    repo, user = await _registered()
    result = await ResetUserPassword(repo).execute(user.id)

    assert result.generated is True
    assert result.password != "original-pass"
    # 库里只留哈希，而且新口令能校验通过
    assert repo.hashes[user.id] != result.password
    assert verify_password(result.password, repo.hashes[user.id])
    assert not verify_password("original-pass", repo.hashes[user.id])


async def test_admin_reset_accepts_explicit_password_and_checks_length():
    from app.identity.application.admin_users import ResetUserPassword

    repo, user = await _registered()
    result = await ResetUserPassword(repo).execute(user.id, password="brand-new-pass")
    assert result.generated is False
    assert verify_password("brand-new-pass", repo.hashes[user.id])

    with pytest.raises(InvalidArgument) as exc:
        await ResetUserPassword(repo).execute(user.id, password="short")
    assert exc.value.code == "user.weak_password"


async def test_admin_reset_bumps_token_version_once_per_reset():
    from app.identity.application.admin_users import ResetUserPassword

    repo, user = await _registered()
    assert user.token_version == 0

    await ResetUserPassword(repo).execute(user.id, password="brand-new-pass")
    assert repo.users[user.id].token_version == 1
    assert repo.users[user.id].credential_version == 1  # 默认全量轮换 agent 凭据
    # 旧 token（ver=0）与新账号（ver=1）不匹配 → 视为失效。
    assert token_version_matches({"ver": 0}, repo.users[user.id]) is False

    token = (
        await _login(repo).execute(username="awu", password="brand-new-pass")
    ).token
    assert decode_token(token, secret=SECRET)["ver"] == 1

    # 再重置一次只再 +1，不会一次调用加两级。
    await ResetUserPassword(repo).execute(user.id, password="another-pass")
    assert repo.users[user.id].token_version == 2
    assert repo.users[user.id].credential_version == 2


async def test_admin_reset_can_keep_agent_credentials():
    from app.identity.application.admin_users import ResetUserPassword

    repo, user = await _registered()
    result = await ResetUserPassword(repo).execute(
        user.id, password="brand-new-pass", revoke_agent_credentials=False
    )
    assert result.agent_credentials_revoked is False
    # 会话总是失效，agent 凭据水位不动。
    assert repo.users[user.id].token_version == 1
    assert repo.users[user.id].credential_version == 0


async def test_admin_reset_unknown_user_is_404_not_silent():
    from app.identity.application.admin_users import ResetUserPassword

    repo, _ = await _registered()
    with pytest.raises(NotFound) as exc:
        await ResetUserPassword(repo).execute(999)
    assert exc.value.code == "user.not_found"


async def test_admin_disable_then_login_is_refused():
    from app.identity.application.admin_users import SetUserStatus

    repo, user = await _registered()
    await SetUserStatus(repo).execute(user.id, status="disabled")

    login = _login(repo)
    with pytest.raises(Forbidden) as exc:
        await login.execute(username="awu", password="original-pass")
    # BF2：登录面不再区分「已停用」，与未知用户名/错口令同码
    assert exc.value.code == "auth.bad_credentials"

    with pytest.raises(InvalidArgument) as exc:
        await SetUserStatus(repo).execute(user.id, status="deleted")
    assert exc.value.code == "user.bad_status"


async def test_admin_rename_rejects_blank_display_name():
    from app.identity.application.admin_users import UpdateUserProfile

    repo, user = await _registered()
    updated = await UpdateUserProfile(repo).execute(user.id, display_name="  阿武  ")
    assert updated.display_name == "阿武"

    with pytest.raises(InvalidArgument) as exc:
        await UpdateUserProfile(repo).execute(user.id, display_name="   ")
    assert exc.value.code == "user.bad_display_name"
