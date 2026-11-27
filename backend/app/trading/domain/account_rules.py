"""账户级交易规则：四档 mandate + 板块 / 打法 / 禁买（item 275）。

`docs/design/account-level-config.md` §2.2：规则从 agent 下沉到证券账户——一个 agent
管多个账户时，每个账户可以有自己的仓位上限、能买的板块、能用的打法。

口径（§7.1）：账户规则 > agent mandate > `Settings` 默认。S1 只落地值对象与持久化，
**读路径与下单门禁仍走 agent mandate**（S2/S3 才切换）。

fail-closed：板块没配（`None`）按「只放行主板」处理，不按「全部板块」——规则缺省
只能收紧，不能放宽。配错板块名直接 `InvalidArgument`，不静默补全、不静默丢弃。
"""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from app.shared.kernel.errors import InvalidArgument
from app.shared.kernel.trading_rules import Board
from app.trading.domain.mandate import MandateLimits

#: 缺省板块：只放行主板（fail-closed）
DEFAULT_BOARDS: frozenset[Board] = frozenset({Board.MAIN})
#: `"all"` 展开成的全集
ALL_BOARDS: frozenset[Board] = frozenset(Board)

CODE_BAD_BOARDS = "account.bad_boards"
CODE_BAD_BOARD = "account.bad_board"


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
