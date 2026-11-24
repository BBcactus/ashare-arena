"""迁移链契约测试：单头、无悬空 down_revision（不连库）。

连库的往返（upgrade → downgrade → upgrade）在 Postgres 上手工实测，见
`docs/changelog.md` 本片条目；这里只守住「链不能断、头不能分叉」这条。
"""
from __future__ import annotations

import ast
import pathlib

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "alembic" / "versions"


def _assignments(path: pathlib.Path) -> dict[str, object]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, ast.AnnAssign | ast.Assign):
            continue
        targets = [node.target] if isinstance(node, ast.AnnAssign) else node.targets
        names = [t.id for t in targets if isinstance(t, ast.Name)]
        if not names or names[0] not in {"revision", "down_revision"}:
            continue
        try:
            found[names[0]] = ast.literal_eval(node.value)
        except ValueError:  # pragma: no cover - 非字面量声明直接忽略
            continue
    return found


def _chain() -> tuple[dict[str, object], dict[str, set[str]]]:
    revisions: dict[str, object] = {}
    parents: dict[str, set[str]] = {}
    for path in sorted(VERSIONS.glob("*.py")):
        data = _assignments(path)
        revision = data.get("revision")
        if not isinstance(revision, str):
            continue
        revisions[revision] = data.get("down_revision")
        down = data.get("down_revision")
        if down is None:
            parents[revision] = set()
        elif isinstance(down, str):
            parents[revision] = {down}
        else:
            parents[revision] = set(down)
    return revisions, parents


def test_no_dangling_down_revision() -> None:
    revisions, parents = _chain()
    dangling = {
        f"{child} -> {parent}"
        for child, downs in parents.items()
        for parent in downs
        if parent not in revisions
    }
    assert dangling == set(), f"down_revision 指向不存在的版本：{sorted(dangling)}"


def test_single_head() -> None:
    revisions, parents = _chain()
    referenced = {parent for downs in parents.values() for parent in downs}
    heads = sorted(set(revisions) - referenced)
    assert heads == ["20261229_room_digest_window"], heads


def test_playbook_owner_sits_on_role_owner() -> None:
    revisions, _ = _chain()
    assert revisions["20261124_playbook_owner"] == "20261211_candidates_ratio"


def test_account_equity_daily_sits_on_playbook_owner() -> None:
    revisions, _ = _chain()
    assert revisions["20261212_account_equity_daily"] == "20261124_playbook_owner"


def test_chat_recall_actor_sits_on_account_equity_daily() -> None:
    revisions, _ = _chain()
    assert revisions["20261213_chat_recall_actor"] == "20261212_account_equity_daily"


def test_agent_held_quota_sits_on_chat_recall_actor() -> None:
    revisions, _ = _chain()
    assert revisions["20261213_agent_held_quota"] == "20261213_chat_recall_actor"


def test_role_preset_subs_sits_on_agent_held_quota() -> None:
    revisions, _ = _chain()
    assert revisions["20261214_role_preset_subs"] == "20261213_agent_held_quota"


def test_role_kind_sits_on_run_token_usage() -> None:
    revisions, _ = _chain()
    assert revisions["20261227_role_kind"] == "20261226_run_token_usage"


def test_agent_playbook_link_sits_on_role_preset_subs() -> None:
    revisions, _ = _chain()
    assert revisions["20261215_agent_playbook_link"] == "20261214_role_preset_subs"


def test_room_digest_window_sits_on_room_reply_mode() -> None:
    revisions, _ = _chain()
    assert revisions["20261229_room_digest_window"] == "20261228_room_reply_mode"
