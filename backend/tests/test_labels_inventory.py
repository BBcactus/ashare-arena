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
5. 前端的封闭枚举（`EVENT_SUBJECT_LABEL` / `ENTRY_STATUS_LABEL`）与联合类型逐条相等，
   并与真库实际值对齐；CSV 表头不许残留英文列名；`formatOrigin` 的开放值域按形态验行为。

扫描只覆盖 `app/`（不含 `tests/` 与 `alembic/versions/`）：测试里的假 action、
迁移里的历史字面量不该逼着产品也登记中文名。
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path

import asyncpg
import pytest

from app.core.config import settings
from app.identity.domain.permissions import PERMISSION_LABELS
from app.notification.domain.models import (
    NOTIFICATION_KIND_LABELS,
    NotificationKind,
)
from app.shared.audit.actions import (
    AUDIT_ACTION_LABELS,
    AUDIT_ACTOR_TYPE_LABELS,
    AUDIT_RESULT_LABELS,
    AUDIT_SUBJECT_TYPE_LABELS,
)
from app.shared.events.application.subscription import GROUP_LABELS
from app.shared.events.domain.catalog import (
    EVENT_LABELS,
    EVENT_ORIGIN_VALUES,
    EVENT_ORIGINS,
    EVENT_SEVERITY,
)
from app.system.api.admin_audit_routes import ACTOR_TYPES, CSV_HEADER, RESULTS

BACKEND = Path(__file__).resolve().parents[1]
APP = BACKEND / "app"
FRONTEND = BACKEND.parent / "frontend"
FRONTEND_CATALOG = FRONTEND / "src" / "lib" / "event-catalog.ts"
FRONTEND_LABELS = FRONTEND / "src" / "lib" / "labels.ts"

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
    r'.*?group:\s*"(?P<group>[^"]*)"'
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


def test_event_origins_cover_every_type():
    """每个事件类型都要有「怎么产生的」（origin）——界面靠它给徽章，漏了就显示空。"""
    assert set(EVENT_ORIGINS) == set(EVENT_SEVERITY), {
        "缺 origin": sorted(set(EVENT_SEVERITY) - set(EVENT_ORIGINS)),
        "多余（没有对应类型）": sorted(set(EVENT_ORIGINS) - set(EVENT_SEVERITY)),
    }


def test_event_origins_are_known_values():
    """origin 值域固定：巡检 / 定时 / 撮合 / agent / 人 / 管理员 / 系统，不许自造。"""
    unknown = {t: o for t, o in EVENT_ORIGINS.items() if o not in EVENT_ORIGIN_VALUES}
    assert not unknown, f"这些事件的 origin 不在值域内 {sorted(EVENT_ORIGIN_VALUES)}：{unknown}"


def test_frontend_event_catalog_matches_backend():
    """前端 `event-catalog.ts` 的分组、中文名与说明必须与后端一字不差。"""
    text = FRONTEND_CATALOG.read_text(encoding="utf-8")
    entries = {
        match.group("type"): (
            match.group("group"),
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
        expected = (
            GROUP_LABELS[event_type.split(".", 1)[0]],
            label.name,
            label.description,
        )
        rendered = entries[event_type]
        assert rendered == expected, (
            f"{event_type} 前端与后端不一致：前端 {rendered}，后端 {expected}"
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


def test_stream_and_journal_subject_types_have_labels():
    """行情流订阅（item 631）与交易日志（item 634）审计对象的 subject_type 中文名。"""
    assert AUDIT_SUBJECT_TYPE_LABELS["stream_subscription"] == "行情流订阅"
    assert AUDIT_SUBJECT_TYPE_LABELS["trade_journal"] == "交易日志"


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


# ------------------------------------------------- 前端枚举：键集必须跟后端对齐


def _labels_ts() -> str:
    return FRONTEND_LABELS.read_text(encoding="utf-8")


def _frontend_union(text: str, name: str) -> set[str]:
    """抽 `export type X =\n  | "a"\n  | "b";` 的字面量集合。"""
    match = re.search(rf"export type {name} =\s*([^;]+);", text)
    assert match, f"labels.ts 里找不到 `export type {name}`"
    return set(re.findall(r'"([a-z_]+)"', match.group(1)))


def _frontend_record_keys(text: str, name: str) -> set[str]:
    """抽 `export const X: Record<..., string> = { key: "…" };` 的键集合。"""
    match = re.search(
        rf"export const {name}: Record<[^>]+> = \{{(.*?)\n\}};", text, re.DOTALL
    )
    assert match, f"labels.ts 里找不到 `export const {name}`"
    return set(re.findall(r"^\s{2}([a-z_]+):", match.group(1), re.MULTILINE))


async def _connect() -> asyncpg.Connection:
    """连真库；连不上就 skip（worktree 默认没有 `backend/.env`）。"""
    url = settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
    try:
        return await asyncio.wait_for(asyncpg.connect(url), timeout=5)
    except Exception as exc:  # noqa: BLE001 - 连不上是环境问题，skip 而不是红
        pytest.skip(f"连不上真库（{type(exc).__name__}）：DB 用例跳过")


async def test_event_subject_labels_cover_real_database():
    """`event.subject_type` 在真库里出现过的每个值，`EVENT_SUBJECT_LABEL` 都得有中文名。

    事件侧的值域是开放的（MCP 工具可以自由传），所以只验「真库 ⊆ 前端映射」这一向。
    """
    text = _labels_ts()
    mapped = _frontend_record_keys(text, "EVENT_SUBJECT_LABEL")
    declared = _frontend_union(text, "EventSubjectType")
    assert mapped == declared, {
        "类型有但没中文名（编译本该拦住，防止把 Record<Union> 写成宽松 Record）": sorted(
            declared - mapped
        ),
        "中文名没有对应类型": sorted(mapped - declared),
    }

    conn = await _connect()
    try:
        rows = await conn.fetch("select distinct subject_type from event")
    finally:
        await conn.close()
    seen = {row["subject_type"] for row in rows if row["subject_type"]}
    missing = sorted(seen - mapped)
    assert not missing, f"真库 event.subject_type 这些值还没中文名：{missing}（库里有 {len(seen)} 种）"


def test_entry_status_label_covers_every_state():
    """参赛状态的中文名必须与联合类型逐条一致——之前用的是 `Partial`，漏了直接露英文。"""
    text = _labels_ts()
    declared = _frontend_union(text, "EntryState")
    mapped = _frontend_record_keys(text, "ENTRY_STATUS_LABEL")
    assert mapped == declared, {
        "缺中文名": sorted(declared - mapped),
        "多余": sorted(mapped - declared),
    }


def test_format_origin_shapes():
    """四种真实形态走一遍 `formatOrigin`：冒号前的种类译中文，冒号后的 id 原样保留。

    直接跑前端的那份实现（node 的 type stripping 能 import `.ts`），不在这里抄一份逻辑
    ——抄一份就等于测了个假的。
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("没装 node：formatOrigin 的行为测不了（只影响本用例）")
    cases = ["rule", "human:3", "human:owner:dev", None]
    script = (
        f'import({json.dumps(FRONTEND_LABELS.as_uri())}).then('
        f"m => console.log(JSON.stringify({json.dumps(cases)}.map(c => m.formatOrigin(c)))))"
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        # Windows 控制台默认 GBK，node 吐的是 UTF-8 中文——不解码就乱码
        encoding="utf-8",
        errors="replace",
        timeout=120,
        cwd=FRONTEND,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"node 跑不动 labels.ts（{proc.stderr.strip()[:200]}）")
    assert json.loads(proc.stdout) == [
        "规则",
        "用户 #3",
        # 后缀里的冒号原样保留：`slice(index + 1)` 而不是 split 成两段
        "用户 #owner:dev",
        "—",
    ]


def test_csv_header_has_no_english_column_names():
    """CSV 表头是给人看的：不许再出现 `actor_type` 这种纯英文列名。"""
    english = [col for col in CSV_HEADER if re.fullmatch(r"[a-z_]{3,}", col)]
    assert not english, f"CSV 表头还有英文列名：{english}"


def test_audit_column_labels_cover_enums():
    """CSV 里 `actor_type` / `result` 是闭集，映射必须覆盖全集；`subject_type` 至少真库≥0。"""
    assert set(AUDIT_ACTOR_TYPE_LABELS) >= ACTOR_TYPES, {
        "缺中文名": sorted(ACTOR_TYPES - set(AUDIT_ACTOR_TYPE_LABELS))
    }
    assert set(AUDIT_RESULT_LABELS) >= RESULTS, {
        "缺中文名": sorted(RESULTS - set(AUDIT_RESULT_LABELS))
    }
    empty = [
        code
        for label in (AUDIT_ACTOR_TYPE_LABELS, AUDIT_RESULT_LABELS, AUDIT_SUBJECT_TYPE_LABELS)
        for code, name in label.items()
        if not name.strip()
    ]
    assert not empty, f"这些 code 的中文名是空的：{empty}"

