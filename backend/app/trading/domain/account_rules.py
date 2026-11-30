"""账户级交易规则：四档 mandate + 板块 / 打法 / 禁买（item 275）。

`docs/design/account-level-config.md` §2.2：规则从 agent 下沉到证券账户——一个 agent
管多个账户时，每个账户可以有自己的仓位上限、能买的板块、能用的打法。

口径（§7.1）：账户规则 > agent mandate > `Settings` 默认。S1 落地值对象与持久化，
S2（本片）把板块 / 打法 / 四档 mandate 接进下单路径：`check_account_rules` 是板块与
打法闸门的纯函数，四档由 `mandate.check_mandate` 复用，`limits` 来源改为
`Account.rules.mandate`——agent 的 mandate 列从此只是开户模板，运行时不读。

fail-closed：板块没配（`None`）按「只放行主板」处理，不按「全部板块」——规则缺省
只能收紧，不能放宽。配错板块名直接 `InvalidArgument`，不静默补全、不静默丢弃。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import MARKET_LABELS, Board, Side, board_of
from app.trading.domain.mandate import MandateLimits

#: 缺省板块：只放行主板（fail-closed）
DEFAULT_BOARDS: frozenset[Board] = frozenset({Board.MAIN})
#: `"all"` 展开成的全集
ALL_BOARDS: frozenset[Board] = frozenset(Board)

CODE_BAD_BOARDS = "account.bad_boards"
CODE_BAD_BOARD = "account.bad_board"
CODE_BAD_MANDATE = "account.bad_mandate"
CODE_BAD_RULES = "account.bad_rules"

#: mandate 四档字段名（请求体 / 赛制参数 / 角色模板共用）
MANDATE_FIELDS: tuple[str, ...] = (
    "max_position_pct",
    "max_gross_pct",
    "max_daily_loss_pct",
    "max_trades_per_day",
)

#: 下单闸门拒单码（`docs/risk-control.md` 的 mandate 家族）
CODE_BOARD = "risk.mandate.board"
CODE_PLAYBOOK = "risk.mandate.playbook"
CODE_FORBIDDEN = "risk.mandate.forbidden"


def normalize_allowed_boards(value: Any) -> frozenset[Board]:
    """把库列 / JSON 参数里的 `allowed_boards` 归一成 `Board` 集合。

    接受的形态：`"all"` / `["main", "gem"]` / `None`。`None` 按缺省 `{main}` 兜底；
    空数组是**显式**「一个板块都不许买」，照原样保留，不补成 `{main}`。
    其它形态（裸板块名、未知板块、非字符串元素、别的类型）一律 `InvalidArgument`。
    """
    if value is None:
        return DEFAULT_BOARDS
    if isinstance(value, str):
        token = value.strip().lower()
        if token == "all":
            return ALL_BOARDS
        raise InvalidArgument(
            f"allowed_boards 不接受单个板块名 {value!r}，请用 \"all\" 或板块数组",
            code=CODE_BAD_BOARDS,
        )
    if isinstance(value, Iterable) and not isinstance(value, (bytes, dict)):
        boards: set[Board] = set()
        for item in value:
            if not isinstance(item, str):
                raise InvalidArgument(
                    f"allowed_boards 元素必须是字符串，收到 {item!r}",
                    code=CODE_BAD_BOARD,
                )
            token = item.strip().lower()
            try:
                boards.add(Board(token))
            except ValueError:
                allowed = "、".join(b.value for b in Board)
                raise InvalidArgument(
                    f"未知板块 {item!r}（可选：{allowed}）",
                    code=CODE_BAD_BOARD,
                ) from None
        return frozenset(boards)
    raise InvalidArgument(
        f"allowed_boards 类型不支持：{type(value).__name__}",
        code=CODE_BAD_BOARDS,
    )


def _clean_names(values: Iterable[Any]) -> tuple[str, ...]:
    """玩法名 / 禁买名单：去空白、丢空串，保持顺序（不去重，顺序是配置的一部分）。"""
    cleaned = (str(v).strip() for v in values)
    return tuple(v for v in cleaned if v)


@dataclass(frozen=True, slots=True)
class AccountRules:
    """一个证券账户的交易规则（`docs/design/account-level-config.md` §2.2）。

    - `mandate`：四档硬约束（复用 `MandateLimits`，校验口径不重写）
    - `allowed_boards`：允许买入的板块；**只拦 BUY**，卖出永远放行
    - `allowed_playbooks`：允许使用的打法；空 = 不限
    - `forbidden`：账户级禁买名单（同 `Playbook.forbidden` 口径的补充）
    """

    mandate: MandateLimits = field(default_factory=MandateLimits)
    allowed_boards: frozenset[Board] = DEFAULT_BOARDS
    allowed_playbooks: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # 构造口子也收紧：仓储/参数层传进来的原始形态在值对象里一次归一，
        # 之后任何读 `account.rules` 的地方都拿到同一个不变量。
        object.__setattr__(self, "allowed_boards", normalize_allowed_boards(self.allowed_boards))
        object.__setattr__(self, "allowed_playbooks", _clean_names(self.allowed_playbooks))
        object.__setattr__(self, "forbidden", _clean_names(self.forbidden))

    @classmethod
    def default(cls) -> AccountRules:
        """缺省规则：`Settings` 四档默认 + 只主板 + 不限打法 + 不禁买。"""
        return cls()

    def allows_board(self, board: Board) -> bool:
        return board in self.allowed_boards

    def board_values(self) -> list[str]:
        """板块名列表，按 `Board` 声明顺序（main/gem/star/bse）；payload 与落库共用。"""
        return [b.value for b in Board if b in self.allowed_boards]

    def to_payload(self) -> dict[str, Any]:
        return {
            "mandate": self.mandate.to_payload(),
            "allowed_boards": self.board_values(),
            "allowed_playbooks": list(self.allowed_playbooks),
            "forbidden": list(self.forbidden),
        }


def boards_label(boards: frozenset[Board]) -> str:
    """板块集合的中文说明，按 `Board` 声明顺序；空集合明说「未开通」。"""
    labels = [MARKET_LABELS[b] for b in Board if b in boards]
    return "、".join(labels) if labels else "（未开通任何板块）"


@dataclass(frozen=True, slots=True)
class AccountRuleViolation:
    """一次拒单：`code` 给机器分流，`message` 给人（agent 读得懂就能自己改），
    `detail` 带结构化原因（板块 / 允许列表），进 rejected 事件与审计。"""

    code: str
    message: str
    detail: dict[str, Any]

    def to_detail(self) -> dict[str, Any]:
        return dict(self.detail)


def check_account_rules(
    rules: AccountRules, *, side: Side, code: str, playbook: str | None = None
) -> AccountRuleViolation | None:
    """账户规则闸门：板块权限 + 打法白/黑名单（item 275 / S2）。

    **只拦 BUY**，卖出永远放行：账户规则是「开仓上限」，不是「平仓许可」——
    打法被改、板块权限被收回都不该让已有仓位卖不出去（那会把人锁在裸仓里）。

    打法口径（`forbidden` 与 role / playbook 的 `forbidden` 同口径，都是打法 key）：
    - `allowed_playbooks` 非空 = 白名单，只能在里面选；
    - `forbidden` = 黑名单，即使也在白名单里也拒（显式禁令优先）；
    - 白名单非空但本单没有关联打法（agent 没绑主打法 / 脚本单）→ fail-closed 拒，
      否则白名单形同虚设。
    """
    if side is not Side.BUY:
        return None

    board = board_of(code)
    if not rules.allows_board(board):
        return AccountRuleViolation(
            code=CODE_BOARD,
            message=(
                f"本账户未开通{MARKET_LABELS[board]}（{board.value}）买入权限，"
                f"不能买入 {code}；本账户可买板块：{boards_label(rules.allowed_boards)}"
            ),
            detail={
                "board": board.value,
                "board_label": MARKET_LABELS[board],
                "allowed_boards": rules.board_values(),
            },
        )

    name = (playbook or "").strip()
    if name and name in rules.forbidden:
        return AccountRuleViolation(
            code=CODE_FORBIDDEN,
            message=f"打法 {name} 在本账户的禁买名单里（禁买：{'、'.join(rules.forbidden)}）",
            detail={"playbook": name, "forbidden": list(rules.forbidden)},
        )
    if rules.allowed_playbooks and name not in rules.allowed_playbooks:
        allowed = "、".join(rules.allowed_playbooks)
        if name:
            message = f"打法 {name} 不在账户允许的打法内（允许：{allowed}）"
        else:
            message = (
                f"账户只允许 {allowed}，"
                "但这张单没有关联打法——先给 agent 绑定主打法，或放开账户的打法白名单"
            )
        return AccountRuleViolation(
            code=CODE_PLAYBOOK,
            message=message,
            detail={"playbook": name or None, "allowed_playbooks": list(rules.allowed_playbooks)},
        )
    return None


def _mandate_limits(values: Mapping[str, Any]) -> MandateLimits:
    """把原始四档转成值对象；越界/类型错统一转 `InvalidArgument`（不裸抛 ValueError）。"""
    try:
        return MandateLimits(
            max_position_pct=Decimal(str(values["max_position_pct"])),
            max_gross_pct=Decimal(str(values["max_gross_pct"])),
            max_daily_loss_pct=Decimal(str(values["max_daily_loss_pct"])),
            max_trades_per_day=int(values["max_trades_per_day"]),
        )
    except (InvalidOperation, KeyError, TypeError, ValueError) as exc:
        raise InvalidArgument(f"账户 mandate 非法：{exc}", code=CODE_BAD_MANDATE) from exc


def _names(value: Any, field_name: str) -> tuple[str, ...]:
    """打法 / 禁买名单必须是字符串数组；单个字符串会被 `_clean_names` 拆成字符，明确拒绝。"""
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise InvalidArgument(
            f"{field_name} 必须是字符串数组，不能是单个字符串", code=CODE_BAD_RULES
        )
    try:
        items = tuple(value)
    except TypeError as exc:
        raise InvalidArgument(
            f"{field_name} 必须是字符串数组", code=CODE_BAD_RULES
        ) from exc
    if not all(isinstance(item, str) for item in items):
        raise InvalidArgument(
            f"{field_name} 的每一项都必须是字符串", code=CODE_BAD_RULES
        )
    return items


def build_account_rules(
    *,
    explicit: Mapping[str, Any] | None = None,
    template: Mapping[str, Any] | None = None,
) -> AccountRules:
    """按「显式 > 模板 > 缺省」组装规则（item 275 / S3 写路径的唯一入口）。

    - 四档：`explicit` 的 `mandate` 子对象或顶层同名字段 > `template["mandate"]`
      > `MandateLimits()` 默认；`0` 视为未填（与 identity 建 agent 的口径一致）。
    - 板块：`explicit["allowed_boards"]` 给了就归一；没给一律 `{main}`（fail-closed），
      **不从模板取**——角色模板不提供板块授权。
    - 打法 / 禁买：`explicit` > `template` > 空（空 = 不限）。

    `explicit`/`template` 是原始 dict（请求体 / 角色 mandate / 赛制 params），
    不是 `AccountRules`——构造口子只有这里，归一与校验一次做完。
    """
    explicit = explicit or {}
    template = template or {}

    defaults = MandateLimits()
    merged: dict[str, Any] = {name: getattr(defaults, name) for name in MANDATE_FIELDS}

    template_mandate = template.get("mandate")
    if isinstance(template_mandate, Mapping):
        for name in MANDATE_FIELDS:
            if template_mandate.get(name):
                merged[name] = template_mandate[name]
    explicit_mandate = explicit.get("mandate")
    if isinstance(explicit_mandate, Mapping):
        for name in MANDATE_FIELDS:
            if explicit_mandate.get(name):
                merged[name] = explicit_mandate[name]
    # 赛制 params 的四档是顶层键（`contest.params["max_position_pct"]`），一并接受。
    for name in MANDATE_FIELDS:
        if explicit.get(name):
            merged[name] = explicit[name]

    boards = explicit.get("allowed_boards")
    if boards is None:
        boards = DEFAULT_BOARDS

    playbooks = explicit.get("allowed_playbooks")
    if playbooks is None:
        playbooks = template.get("allowed_playbooks")
    forbidden = explicit.get("forbidden")
    if forbidden is None:
        forbidden = template.get("forbidden")

    return AccountRules(
        mandate=_mandate_limits(merged),
        allowed_boards=boards,
        allowed_playbooks=_names(playbooks, "allowed_playbooks"),
        forbidden=_names(forbidden, "forbidden"),
    )


def update_account_rules(
    current: AccountRules,
    *,
    mandate: Mapping[str, Any] | None = None,
    allowed_boards: Any = None,
    allowed_playbooks: Any = None,
    forbidden: Any = None,
) -> AccountRules:
    """在现有规则上做局部更新：`None` = 不动，`[]` = 显式清空（板块/打法）。

    管理端 PATCH 与存量账户批量放开共用：传了什么改什么，没传的字段保持现状，
    不会把管理员没提的板块 / 打法顺手重置成默认。
    """
    merged: dict[str, Any] = {
        "max_position_pct": current.mandate.max_position_pct,
        "max_gross_pct": current.mandate.max_gross_pct,
        "max_daily_loss_pct": current.mandate.max_daily_loss_pct,
        "max_trades_per_day": current.mandate.max_trades_per_day,
    }
    if mandate:
        for name in MANDATE_FIELDS:
            if mandate.get(name) is not None:
                merged[name] = mandate[name]

    return AccountRules(
        mandate=_mandate_limits(merged),
        allowed_boards=(
            current.allowed_boards if allowed_boards is None else allowed_boards
        ),
        allowed_playbooks=(
            current.allowed_playbooks
            if allowed_playbooks is None
            else _names(allowed_playbooks, "allowed_playbooks")
        ),
        forbidden=(
            current.forbidden if forbidden is None else _names(forbidden, "forbidden")
        ),
    )
