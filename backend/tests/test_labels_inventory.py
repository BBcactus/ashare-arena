"""中文标签清单一致性：界面显示的每个 code 都必须有中文名（漏了会红）。

背景：owner 要求「整个项目以中文语境为主」，但 code 散落在事件 / 审计 / 通知 / 权限四处，
同一个概念在不同页面写法不同、有的页面干脆漏英文。收敛成**一份**事实来源后，
用这组测试守住「以后新加一个 code 忘了写中文名」——写测试时不知道，编译/CI 时知道。

四层：
1. 事件类型：`EVENT_LABELS` 与 `EVENT_SEVERITY` 全集相等、名字非空且不重复；
   前端 `event-catalog.ts` 与后端逐条一致（漂了前端会显示旧名字）。
2. 审计动作：扫 `app/**/*.py` 里所有 `action="..."` 字面量，必须在
   `AUDIT_ACTION_LABELS` 里（argparse 的 `action="store_true"` 一律排除）。
3. 权限点：扫 `"域:资源:动作"` 形状的字面量，必须都在 `PERMISSION_LABELS` 里。
4. 通知 kind：`NOTIFICATION_KIND_LABELS` 与 `NotificationKind` 全集相等。

扫描只覆盖 `app/`（不含 `tests/` 与 `alembic/versions/`）：测试里的假 action、
迁移里的历史字面量不该逼着产品也登记中文名。
"""

from __future__ import annotations

import re
from pathlib import Path

from app.identity.domain.permissions import PERMISSION_LABELS
from app.notification.domain.models import (
    NOTIFICATION_KIND_LABELS,
    NotificationKind,
)
from app.shared.audit.actions import AUDIT_ACTION_LABELS
from app.shared.events.domain.catalog import EVENT_LABELS, EVENT_SEVERITY

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
FRONTEND_CATALOG = BACKEND.parent / "frontend" / "src" / "lib" / "event-catalog.ts"

#: `action="..."` 里属于 argparse 关键字的取值，不是审计动作。
ARGPARSE_ACTIONS = frozenset(
    {
        "append",
        "append_const",
        "count",
        "extend",
        "help",
        "store",
        "store_const",
        "store_false",
        "store_true",
        "version",
    }
)

_ACTION_RE = re.compile(r"""action=["']([a-z][a-z0-9_.]*)["']""")
_PERMISSION_RE = re.compile(r"""["']([a-z_]+:[a-z_]+:[a-z_]+)["']""")
#: `{ type: "...", severity: 1, group: "...", label: "...", description: "..." }`
_FRONTEND_ENTRY_RE = re.compile(
    r'\{\s*type:\s*"(?P<type>[a-z0-9_.]+)"'
    r'.*?label:\s*"(?P<label>[^"]*)"'
    r'.*?description:\s*"(?P<description>[^"]*)"\s*\}',
    re.DOTALL,
)


def _app_sources() -> list[Path]:
    """`app/` 下的 Python 源文件（测试与迁移不在其中）。"""
    return sorted(path for path in APP.rglob("*.py") if path.is_file())


def _scanned_actions() -> dict[str, list[str]]:
    """action 字面量 -> 出现的文件（相对 backend/），便于报错时直接定位。"""
    found: dict[str, list[str]] = {}
    for path in _app_sources():
        text = path.read_text(encoding="utf-8")
        for action in _ACTION_RE.findall(text):
            if action in ARGPARSE_ACTIONS:
                continue
            found.setdefault(action, []).append(str(path.relative_to(BACKEND)))
    return found


def _scanned_permissions() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in _app_sources():
        text = path.read_text(encoding="utf-8")
        for code in _PERMISSION_RE.findall(text):
            found.setdefault(code, []).append(str(path.relative_to(BACKEND)))
    return found


# ---------------------------------------------------------------- 事件类型


def test_event_labels_cover_every_type():
    """`EVENT_SEVERITY` 有几个 type，`EVENT_LABELS` 就得有几个（不多不少）。"""
    assert set(EVENT_LABELS) == set(EVENT_SEVERITY), {
        "缺中文名": sorted(set(EVENT_SEVERITY) - set(EVENT_LABELS)),
        "多余（没有对应类型）": sorted(set(EVENT_LABELS) - set(EVENT_SEVERITY)),
    }


def test_event_labels_are_usable():
    """名字与说明都非空，且中文名不重复——两个类型叫同一个名字，界面上就分不清。"""
    for event_type, label in EVENT_LABELS.items():
        assert label.name.strip(), f"{event_type} 缺中文名"
        assert label.description.strip(), f"{event_type} 缺一句话说明"

    seen: dict[str, str] = {}
    for event_type, label in EVENT_LABELS.items():
        assert label.name not in seen, (
            f"中文名重复：{event_type} 与 {seen[label.name]} 都叫「{label.name}」"
        )
        seen[label.name] = event_type


def test_frontend_event_catalog_matches_backend():
    """前端 `event-catalog.ts` 的中文名与说明必须与后端一字不差。"""
    text = FRONTEND_CATALOG.read_text(encoding="utf-8")
    entries = {
        match.group("type"): (
            match.group("label"),
            match.group("description"),
        )
        for match in _FRONTEND_ENTRY_RE.finditer(text)
    }

    assert set(entries) == set(EVENT_LABELS), {
        "前端缺": sorted(set(EVENT_LABELS) - set(entries)),
        "前端多": sorted(set(entries) - set(EVENT_LABELS)),
    }
    for event_type, label in EVENT_LABELS.items():
        rendered = entries[event_type]
        assert rendered == (label.name, label.description), (
            f"{event_type} 前端与后端不一致：前端 {rendered}，后端 "
            f"{(label.name, label.description)}"
        )


# ---------------------------------------------------------------- 审计动作


def test_audit_actions_all_have_labels():
    """扫全仓 `action="..."` 字面量，每个都要在 `AUDIT_ACTION_LABELS` 里。"""
    scanned = _scanned_actions()
    missing = {action: files for action, files in scanned.items() if action not in AUDIT_ACTION_LABELS}
    assert not missing, f"这些 action 还没中文名：{missing}"


def test_audit_labels_are_not_empty():
    empty = [action for action, label in AUDIT_ACTION_LABELS.items() if not label.strip()]
    assert not empty, f"这些 action 的中文名是空的：{empty}"


# ---------------------------------------------------------------- 权限点


def test_permissions_all_have_labels():
    """扫 `域:资源:动作` 形状的字面量，每个都要在 `PERMISSION_LABELS` 里。"""
    scanned = _scanned_permissions()
    missing = {code: files for code, files in scanned.items() if code not in PERMISSION_LABELS}
    assert not missing, f"这些权限点还没中文名：{missing}"


# ---------------------------------------------------------------- 通知 kind


def test_notification_kinds_all_have_labels():
    assert set(NOTIFICATION_KIND_LABELS) == set(NotificationKind), {
        "缺中文名": sorted(kind.value for kind in set(NotificationKind) - set(NOTIFICATION_KIND_LABELS)),
        "多余": sorted(str(kind) for kind in set(NOTIFICATION_KIND_LABELS) - set(NotificationKind)),
    }
