"""身份接入的仓储端口（domain 层）。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from app.identity.domain.models import (
    Agent,
    ApiKey,
    Mandate,
    PairingCode,
    Principal,
    PrincipalSession,
    UserAccount,
)
from app.shared.events.domain.models import NewEvent


class IdentityRepositoryPort(Protocol):
    # -- principal / agent ------------------------------------------------

    async def create_principal(self, *, kind: str, display_name: str) -> Principal: ...

    async def get_principal(self, principal_id: UUID) -> Principal | None: ...

    async def create_agent(
        self,
        *,
        principal_id: UUID,
        name: str,
        role: str,
        max_position_pct: float,
        max_gross_pct: float,
        max_daily_loss_pct: float,
        max_trades_per_day: int,
        auto_level: str,
        memory_namespace: str,
        playbook_id: int | None = None,
        owner_user_id: UUID | None = None,
    ) -> Agent: ...

    async def get_agent(self, agent_id: UUID) -> Agent | None: ...

    async def get_agent_for_update(self, agent_id: UUID) -> Agent | None:
        """取 agent 并**锁住行**（`SELECT ... FOR UPDATE`），直到本事务提交/回滚。

        删除与「签发凭据」（兑换配对码 / owner 发 apikey）必须持有同一把行锁，才能
        串行化「删除吊销 → 并发兑换又建一把 key」这类交错：先到的先做完，后到的在
        锁释放后读到**已提交**的 `deleted_at`，直接拒绝。

        停启用的「读现状 → 写目标状态」也走这把锁：否则管理员停用与 owner 恢复
        并发时，owner 先读 `paused`、管理员写 `disabled` 提交、owner 再写
        `active`，终态被覆盖成 active（PR #344 复评 P3）。

        调用方必须按同一顺序取锁（先 agent 行、再 pairing_code 行），否则兑换与删除
        会互相等出死锁；`ExchangePairingCode` 因此把 agent 读提到 `claim_pairing_code`
        之前。锁要持有到提交，别在拿到后提前 `commit()` 再写。
        """
        ...

    async def get_agent_by_principal(self, principal_id: UUID) -> Agent | None: ...

    async def is_agent_name_taken(self, name: str) -> bool:
        """全库范围（不限 owner）是否有**活着的** agent 用这个名字。

        只算 `deleted_at IS NULL` 的行：软删让出名字，同名可以重建（与部分唯一索引
        `uq_agent_name_active` 同口径）。这是创建前的预检，不是并发保证——
        预检与 INSERT 之间仍有窗口，唯一索引才是最后一道闸。
        """
        ...

    async def list_agents(self) -> list[Agent]: ...

    async def list_agents_by_owner(
        self, owner_user_id: UUID, *, include_deleted: bool = False
    ) -> list[Agent]:
        """按归属用户列 agent，默认排除软删（与 `/my/agents` 列表口径一致）。

        需要看软删行的调用方（历史/日历等只读聚合）显式传 `include_deleted=True`。
        """
        ...

    async def list_agents_by_owner_page(
        self,
        owner_user_id: UUID,
        *,
        offset: int,
        limit: int,
        include_deleted: bool = False,
        status: str | None = None,
    ) -> tuple[list[Agent], int]:
        """「我的 agent」分页：过滤条件在 SQL 里，返回 (本页, 总数)。

        默认只列活着的；`include_deleted=True` 时连软删的一起返回。
        `status` 是用户端筛选口径：`active|paused|disabled` 只列**未删除**的该状态，
        `deleted` 只列软删的，`all` 连软删一起列（优先级高于 `include_deleted`）。
        """
        ...

    async def get_agent_by_owner(
        self, owner_user_id: UUID, agent_id: UUID, *, include_deleted: bool = False
    ) -> Agent | None:
        """按「归属人 + id」取单个 agent；别人的 id 查不到（调用方转 404）。

        默认排除软删（写路径不得“复活”已删 agent）；`/my/agents/{id}` 等
        「软删后仍可看历史」的只读入口显式传 `include_deleted=True`。
        """
        ...

    async def update_agent_profile(
        self,
        agent_id: UUID,
        *,
        name: str | None = None,
        role: str | None = None,
        mandate: Mandate | None = None,
        playbook_id: int | None = None,
        clear_playbook: bool = False,
        autoexec_enabled: bool | None = None,
    ) -> Agent | None:
        """改展示信息 / mandate / 打法绑定（`None` = 不动该项）。

        `playbook_id=None` 语义是「不动」；要解绑请传 `clear_playbook=True`。
        `autoexec_enabled=None` 也是「不动」（布尔开关没有「清空」语义）。

        写入主打法时，实现方必须顺手删掉同 id 的附加关联（主不能同时是附加）。
        """
        ...

    async def replace_additional_playbooks(
        self, agent_id: UUID, playbook_ids: Sequence[int]
    ) -> None:
        """整组替换附加打法（空列表 = 清空），由调用方负责去重与可见性校验。

        读侧口径：`get_agent` / 列表方法返回的 `Agent.additional_playbook_ids`
        必须已包含当前关联（不是让调用方再查一次）。
        """
        ...

    async def set_agent_engine(
        self, agent_id: UUID, engine: str | None, bound_at: datetime | None
    ) -> Agent | None:
        """绑定 / 解绑执行端（`engine=None` = 解绑）。"""
        ...

    async def set_agent_status(self, agent_id: UUID, status: str) -> Agent | None:
        """改状态（`disabled` = 停用）。"""
        ...

    async def mark_agent_deleted(self, agent_id: UUID, at: datetime) -> Agent | None:
        """软删：置 `deleted_at` 并把状态落到 `disabled`（有历史的 agent 用）。"""
        ...

    # -- 事件派发 ----------------------------------------------------------

    async def emit(self, event: NewEvent) -> bool:
        """落一条事件并**真正派发**（匹配订阅 → 写 `wake_queue` → 跑 hooks）。

        与 `EventStorePort.append` 的区别只有一个：`append` 只 INSERT，不叫醒任何人。
        身份域的 agent 生命周期事件（改配置 / 启停 / 解绑 / 删除）都必须走这里，
        否则 owner 在界面上改了半天，agent 那边永远收不到通知。

        用仓储自己的 session 构造 `PublishEvent`，所以事件与业务写入天然同一个事务；
        **不 commit**，由调用方在业务写完之后统一收口。返回是否新建（去重后重复投递为 False）。
        """
        ...

    # -- 用户账号（前端登录） ----------------------------------------------

    async def create_user_account(
        self,
        *,
        principal_id: UUID,
        username: str,
        password_hash: str,
        display_name: str,
    ) -> UserAccount: ...

    async def get_user_by_username(self, username: str) -> UserAccount | None: ...

    async def get_user_by_principal(self, principal_id: UUID) -> UserAccount | None: ...

    async def get_user_by_id(self, user_account_id: UUID) -> UserAccount | None: ...

    async def list_user_accounts(self) -> list[UserAccount]:
        """管理后台用户列表（按 id 升序，注册顺序）。"""
        ...

    async def update_user_password(self, user_account_id: UUID, *, password_hash: str) -> None: ...

    async def bump_user_token_version(self, user_account_id: UUID) -> int | None:
        """让该用户的旧 JWT / SSE 全部失效：`token_version += 1`（数据库原子自增），返回新值。

        必须与密码更新在同一个事务里调用；用户不存在返回 None。
        """
        ...

    async def bump_user_credential_version(self, user_account_id: UUID) -> int | None:
        """轮换该用户名下的 apikey / 未兑换配对码：`credential_version += 1`，返回新值。

        口令重置默认调用（全量轮换）；显式保留 agent 凭据时不调用。
        """
        ...

    async def update_user_status(self, user_account_id: UUID, *, status: str) -> UserAccount | None:
        """active / disabled；停用后登录与已登录用户都会被拒。"""
        ...

    async def update_user_display_name(
        self, user_account_id: UUID, *, display_name: str
    ) -> UserAccount | None: ...

    async def touch_user_login(self, user_account_id: UUID, *, at: datetime) -> None: ...

    async def get_password_hash(self, user_account_id: UUID) -> str | None:
        """只给登录校验用：哈希不挂在值对象上，避免到处流转。"""
        ...

    # -- apikey -----------------------------------------------------------

    async def create_api_key(
        self,
        *,
        principal_id: UUID,
        key_hash: str,
        name: str,
        expires_at: datetime | None,
        user_credential_version: int = 0,
    ) -> ApiKey: ...

    async def get_api_key_by_hash(self, key_hash: str) -> ApiKey | None: ...

    async def get_api_key_by_id(self, key_id: int) -> ApiKey | None: ...

    async def touch_api_key(self, key_id: int, at: datetime) -> None: ...

    async def revoke_api_key(self, key_id: int, at: datetime) -> None: ...

    async def list_api_keys(self, principal_id: UUID) -> list[ApiKey]: ...

    # -- pairing ----------------------------------------------------------

    async def create_pairing_code(
        self,
        *,
        principal_id: UUID,
        agent_id: UUID | None,
        code_hash: str,
        expires_at: datetime,
        engine: str | None = None,
        user_credential_version: int = 0,
    ) -> PairingCode: ...

    async def get_pairing_by_hash(self, code_hash: str) -> PairingCode | None: ...

    async def claim_pairing_code(self, pairing_id: int, at: datetime) -> bool:
        """原子占用配对码：只有 `used_at IS NULL` 时才置位，返回是否抢到。

        兑换路径必须靠这一个 SQL 闸（`UPDATE ... WHERE used_at IS NULL RETURNING`）
        保证「一次性」在并发下也成立；先查后写会 TOCTOU。
        """
        ...

    async def invalidate_pairing_codes(self, agent_id: UUID, at: datetime) -> int:
        """作废该 agent 所有未兑换的配对码（软删/硬删时调用，返回作废条数）。"""
        ...

    # -- session ----------------------------------------------------------

    async def create_session(
        self,
        *,
        session_id: str,
        principal_id: UUID,
        agent_id: UUID | None,
        kind: str,
        origin: str,
        access: str,
        token_hash: str | None = None,
        run_id: int | None = None,
    ) -> PrincipalSession: ...

    async def get_session(self, session_id: str) -> PrincipalSession | None: ...

    async def revoke_sessions_for_agent(self, agent_id: UUID, at: datetime) -> int: ...

    async def commit(self) -> None: ...


class RolePresetPort(Protocol):
    """读 strategy 域「角色/打法带出的预设事件订阅」，只读。

    与 `RoleCatalogPort` 分开：建 agent / 改 mandate 只关心硬约束，预设订阅是可选的
    软默认值，把两者塞进一个端口会让「没实现预设」的 adapter 也得造假数据。
    """

    async def role_presets(self, name: str) -> list[str]:
        """角色不存在或没配 → `[]`（没预设是合法状态，不代表错误）。"""
        ...

    async def playbook_presets(self, playbook_id: int | None) -> list[str]:
        """打法不存在 / 没绑 / 没配 → `[]`。"""
        ...


@dataclass(frozen=True, slots=True)
class PlaybookRef:
    """identity 眼里的一行打法目录：id + key（对 `allowed_playbooks`）+ name（给人看）。"""

    playbook_id: int
    key: str
    name: str = ""


@dataclass(frozen=True, slots=True)
class RoleGate:
    """角色的权限闸门（strategy `role` 表的只读投影）。

    identity 用它回答「这个 agent 的角色能不能开仓 / 能用哪些工具」，不 import
    strategy 的领域模型：字段口径见 `docs/role-kinds.md`，两边靠这张表对齐。
    """

    name: str
    kind: str
    trading_enabled: bool
    #: `market.read` / `trading.write` …；`*` = 全量。不在这里解释语义——判定在
    #: `app/strategy/domain/role_profile.py` 与 `app/agent/domain/tool_capabilities.py`。
    capabilities: tuple[str, ...]
    budget: dict[str, Any] = field(default_factory=dict)
    run_profile: dict[str, Any] = field(default_factory=dict)
    output_contract: dict[str, Any] = field(default_factory=dict)


class RoleCatalogPort(Protocol):
    """读 strategy 域的角色与打法目录，只读。

    identity 只认「角色名 + 打法 id」，不关心角色的具体字段怎么用；跨域走端口，
    不 import 对方的 ORM（同 `shared/events` 的目录 adapter 口径）。
    """

    async def role_mandate(self, name: str) -> dict[str, Any] | None:
        """角色不存在返回 `None`；存在则返回它的 mandate 原始 dict（可能缺字段）。"""
        ...

    async def role_seed(self, name: str) -> dict[str, str] | None:
        """角色首次绑定要种进工作区的 `seed_files`（路径 → 正文）。

        角色不存在返回 `None`；没有种子返回 `{}`。只读投影，不负责落盘。
        """
        ...

    async def role_gate(self, name: str) -> RoleGate | None:
        """角色不存在返回 `None`（调用方按「没有闸门」处理，保持存量行为）。

        存在则返回 kind/trading_enabled/capabilities + 三份档案原始 dict；
        **不在 adapter 里补默认值**：默认值属于 strategy 域的 role_profile。
        """
        ...

    async def playbook_exists(self, playbook_id: int) -> bool: ...

    async def playbook_keys(self, playbook_ids: Sequence[int]) -> dict[int, str]:
        """id → key（打法目录的主键与白名单键），不按可见性过滤。

        只给「账户打法白名单」做绑定前校验用：主打法历史上只校验存在、不校验可见，
        这里保持同一口径，免得新校验顺手把老数据卡死。不存在的 id 不出现在返回里。
        """
        ...

    async def allowed_playbooks(self, name: str) -> list[str] | None:
        """角色允许的打法 key 列表。

        `None` = 不限制；`[]` = **什么都不允许**。两者不是一回事，调用方不要用
        `or []` 把 `None` 折成空列表。
        """

    async def role_profile(self, name: str) -> dict[str, Any] | None:
        """角色的长文本描述：`brief/style/horizon/forbidden/allowed_playbooks`。

        供 listener 拼 prompt 的「你是谁」段（软指导身份），**不参与权限判定**。
        角色行不存在返回 `None`；缺字段原样缺着，默认值由调用方决定（同 `role_gate`）。
        """
        ...

    async def visible_playbooks(
        self,
        playbook_ids: list[int],
        *,
        viewer_user_id: UUID | None,
        viewer_is_admin: bool = False,
    ) -> dict[int, PlaybookRef]:
        """这批打法里**当前查看者可见**的那些（id → 目录行 id/key/name）。

        不存在与不可见用同一种结果表示（不在返回的 dict 里）：调用方不需要、也不该
        区分「没有这个打法」和「别人的私有打法」，两者都是 403
        `strategy.playbook_not_visible`。
        """
        ...


class WorkspaceSeedPort(Protocol):
    """建 agent 时把角色 `seed_files` 一次性写入工作区快照的写端口。

    identity 用例只依赖这个端口，不 import agent 域的实现；真实适配器在
    `app.agent.application.role_seed.RoleWorkspaceSeeder`，由 API 组装点注入。
    """

    async def seed_workspace(
        self, *, agent_id: UUID, seed_files: dict[str, str]
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class AccountRulesSnapshot:
    """agent 默认账户的交易规则（trading `capital_account` 的只读投影，item 275-S4）。

    identity 侧只读、不解释规则语义：`mandate` 已转成 JSON 数字（与 `/agent/me`
    的老契约一致），`allowed_boards/playbooks/forbidden` 是账户规则归一后的值。
    `allowed_boards` 不会是空——账户未配时是 `("main",)`（fail-closed）。
    """

    account_id: UUID
    mandate: dict[str, Any]
    allowed_boards: tuple[str, ...]
    allowed_playbooks: tuple[str, ...]
    forbidden: tuple[str, ...]
    #: 账户主打法（D2）；`None` = 该账户跟随 agent 主打法。
    playbook_id: int | None = None


class AgentAccountRulesPort(Protocol):
    """按 agent 取账户规则（identity → trading 只读跨域通道）。

    两个口径，别混用：

    - `default_account_rules`：「默认账户」的规则，给 `/agent/me` 这类**单账户**
      展示用。默认账户 = 绑定里 `is_default=true` 的那条；没有默认则按绑定创建
      时间取第一条活跃绑定。**没有任何绑定返回 `None`**，调用方回退
      `agent.mandate` / role profile / settings 默认（设计 §7.1 的二级兜底）。
    - `bound_account_rules`：该 agent 的**全部**活跃绑定账户规则。改 agent 主打法
      时按它逐户校验——多户白名单各不相同，只校验默认户会误放 / 误拒（D3）。
    """

    async def default_account_rules(self, agent_id: UUID) -> AccountRulesSnapshot | None: ...

    async def bound_account_rules(self, agent_id: UUID) -> list[AccountRulesSnapshot]:
        """该 agent 全部活跃绑定账户的规则，默认户排第一（与默认户口径同序）。

        没有任何活跃绑定返回 `[]`。调用方按 `playbook_id is None` 区分「跟随 agent
        主打法」的账户——只有这些账户的规则才该拿去校验 agent 主打法。
        """
        ...
