"""配置中心单测：值类型校验、乐观锁、保留键、审计链历史与回滚。

不连库：`FakeRepo` 完整实现 `ConfigRepositoryPort` 的内存版本（配置表 + 审计链）。
重点是后台最容易出的三类错：值类型静默错配、并发编辑互相覆盖、回滚丢审计。
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import (
    Conflict,
    Forbidden,
    InvalidArgument,
    NotFound,
)
from app.system.application.config import (
    ConfigHistory,
    ListConfig,
    RollbackConfig,
    SetConfig,
)
from app.system.domain.config import (
    AUDIT_ACTION,
    AUDIT_SUBJECT_TYPE,
    ConfigEntry,
    ConfigValueType,
    ConfigVersion,
    validate_key,
    validate_value,
    values_equal,
)

ACTOR_ID = "admin-user-1"
ACTOR_NAME = "admin:alice"


class FakeRepo:
    """内存配置表 + append-only 审计链；版本号 = 全局自增 id。"""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], ConfigEntry] = {}
        self.audits: list[tuple[int, AuditRecord]] = []
        self._seq = 0

    async def list_entries(self, group: str | None) -> list[ConfigEntry]:
        rows = [
            entry
            for entry in self.entries.values()
            if group is None or entry.group == group
        ]
        return sorted(rows, key=lambda entry: (entry.key, entry.scope))

    async def list_groups(self) -> list[str]:
        return sorted({entry.group for entry in self.entries.values()})

    async def get_entry(self, key: str, scope: str) -> ConfigEntry | None:
        return self.entries.get((key, scope))

    async def upsert(
        self, entry: ConfigEntry, *, by: str, now: datetime
    ) -> ConfigEntry:
        saved = replace(entry, updated_by=by, updated_at=now)
        self.entries[(entry.key, entry.scope)] = saved
        return saved

    async def add_audit(self, record: AuditRecord) -> None:
        self._seq += 1
        self.audits.append((self._seq, record))

    async def commit(self) -> None:
        return None

    async def list_history(
        self, key: str, scope: str, *, limit: int
    ) -> list[ConfigVersion]:
        rows = [
            (version, record)
            for version, record in self.audits
            if record.action == AUDIT_ACTION
            and record.subject_type == AUDIT_SUBJECT_TYPE
            and record.subject_id == key
            and record.detail.get("scope") == scope
        ]
        rows.sort(key=lambda item: item[0], reverse=True)
        return [self._version(version, record) for version, record in rows[:limit]]

    async def get_version(self, version_id: int) -> ConfigVersion | None:
        for version, record in self.audits:
            if (
                version == version_id
                and record.action == AUDIT_ACTION
                and record.subject_type == AUDIT_SUBJECT_TYPE
            ):
                return self._version(version, record)
        return None

    @staticmethod
    def _version(version: int, record: AuditRecord) -> ConfigVersion:
        detail = record.detail
        return ConfigVersion(
            version=version,
            key=str(detail.get("key") or record.subject_id or ""),
            scope=str(detail.get("scope") or ""),
            old_value=detail.get("old"),
            new_value=detail.get("new"),
            value_type=detail.get("value_type"),
            description=detail.get("description"),
            reason=detail.get("reason"),
            actor_id=record.actor_id,
            actor_type=record.actor_type,
            created_at=None,
            rollback_from=detail.get("rollback_from"),
        )


async def _set(
    repo: FakeRepo,
    key: str,
    value: Any,
    *,
    value_type: str = "int",
    old_value: Any = None,
    scope: str = "global",
    description: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    return await SetConfig(repo).execute(
        key,
        scope=scope,
        value=value,
        value_type=value_type,
        description=description,
        old_value=old_value,
        reason=reason,
        actor_id=ACTOR_ID,
        actor_name=ACTOR_NAME,
    )


# ---------------------------------------------------------------- 值 / 键校验


@pytest.mark.parametrize(
    "key",
    ["risk.kill_switch", "contest.3.entry_fee", "trading.matcher.interval"],
)
def test_validate_key_accepts_dotted_keys(key: str) -> None:
    assert validate_key(key) == key


@pytest.mark.parametrize(
    "key",
    ["", "nodot", "Risk.Bad", "bad-key", ".leading", "trailing."],
)
def test_validate_key_rejects_bad_keys(key: str) -> None:
    with pytest.raises(InvalidArgument) as exc:
        validate_key(key)
    assert exc.value.code == "config.invalid_key"


@pytest.mark.parametrize(
    ("value", "value_type", "ok"),
    [
        (1, "int", True),
        (True, "int", False),  # bool 不能冒充 int
        (1, "float", True),
        (1.5, "float", True),
        (True, "bool", True),
        (1, "bool", False),
        ("x", "str", True),
        ([], "list", True),
        ({}, "dict", True),
        ({}, "json", True),
        ([], "json", True),
        (None, "json", False),
    ],
)
def test_validate_value_type_rules(value: Any, value_type: str, ok: bool) -> None:
    if ok:
        assert validate_value(value, value_type) == value
    else:
        with pytest.raises(InvalidArgument):
            validate_value(value, value_type)


def test_validate_value_rejects_unknown_type() -> None:
    with pytest.raises(InvalidArgument) as exc:
        validate_value(1, "number")
    assert exc.value.code == "config.invalid_value_type"


def test_values_equal_distinguishes_bool_and_int() -> None:
    """Python 里 `1 == True` 为真；乐观锁必须按 JSON 语义判不等。"""
    assert values_equal(1, 1)
    assert not values_equal(1, True)
    assert values_equal({"a": 1, "b": 2}, {"b": 2, "a": 1})


def test_value_type_enum_values() -> None:
    assert {t.value for t in ConfigValueType} == {
        "int",
        "float",
        "bool",
        "str",
        "list",
        "dict",
        "json",
    }


# ---------------------------------------------------------------- 编辑


@pytest.mark.asyncio
async def test_set_config_creates_entry_and_writes_audit() -> None:
    repo = FakeRepo()

    payload = await _set(
        repo, "trading.matcher.interval", 3, value_type="int", reason="调参"
    )

    assert payload["key"] == "trading.matcher.interval"
    assert payload["group"] == "trading"
    assert payload["value"] == 3
    assert payload["editable"] is True
    [(_version, record)] = repo.audits
    assert record.action == "config.update"
    assert record.subject_type == "config"
    assert record.actor_type == "admin"
    assert record.actor_id == ACTOR_ID
    assert record.detail == {
        "key": "trading.matcher.interval",
        "scope": "global",
        "old": None,
        "new": 3,
        "value_type": "int",
        "description": None,
        "reason": "调参",
        "by": ACTOR_NAME,
    }


@pytest.mark.asyncio
async def test_set_config_optimistic_lock_accepts_matching_old_value() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")

    payload = await _set(
        repo, "risk.limit", 20, value_type="int", old_value=10
    )

    assert payload["value"] == 20
    assert len(repo.audits) == 2


@pytest.mark.asyncio
async def test_set_config_conflicts_on_stale_old_value() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")

    with pytest.raises(Conflict) as exc:
        await _set(repo, "risk.limit", 20, value_type="int", old_value=5)

    assert exc.value.detail["current"] == 10
    assert repo.entries[("risk.limit", "global")].value == 10  # 未被覆盖


@pytest.mark.asyncio
async def test_set_config_conflicts_when_created_concurrently() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")

    with pytest.raises(Conflict):
        await _set(repo, "risk.limit", 20, value_type="int", old_value=None)


@pytest.mark.asyncio
async def test_set_config_rejects_reserved_key() -> None:
    repo = FakeRepo()

    with pytest.raises(Forbidden) as exc:
        await _set(repo, "risk.kill_switch", True, value_type="bool")

    assert exc.value.detail["reason"] == "reserved_key"
    assert repo.audits == []


@pytest.mark.asyncio
async def test_set_config_rejects_empty_value() -> None:
    repo = FakeRepo()

    with pytest.raises(InvalidArgument) as exc:
        await _set(repo, "risk.limit", None, value_type="json")

    assert exc.value.code == "config.value_required"


# ---------------------------------------------------------------- 列表 / 历史


@pytest.mark.asyncio
async def test_list_config_returns_groups_and_hardcoded_notes() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    await _set(repo, "trading.interval", 3, value_type="int")

    data = await ListConfig(repo).execute()

    assert [item["key"] for item in data["items"]] == [
        "risk.limit",
        "trading.interval",
    ]
    assert data["groups"] == ["risk", "trading"]
    assert {item["category"] for item in data["hardcoded"]}  # ②③类只读说明非空


@pytest.mark.asyncio
async def test_list_config_filters_by_group() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    await _set(repo, "trading.interval", 3, value_type="int")

    data = await ListConfig(repo).execute(group="risk")

    assert [item["key"] for item in data["items"]] == ["risk.limit"]
    assert data["groups"] == ["risk", "trading"]  # 分组清单不受过滤影响


@pytest.mark.asyncio
async def test_history_is_newest_first() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    await _set(repo, "risk.limit", 20, value_type="int", old_value=10)
    # 其它 key 的审计不得混入
    await _set(repo, "risk.other", 1, value_type="int")

    data = await ConfigHistory(repo).execute("risk.limit", scope="global")

    assert [item["new_value"] for item in data["items"]] == [20, 10]
    assert data["items"][0]["old_value"] == 10


# ---------------------------------------------------------------- 回滚


@pytest.mark.asyncio
async def test_rollback_restores_version_and_audits() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    first = repo.audits[0][0]
    await _set(repo, "risk.limit", 20, value_type="int", old_value=10)

    payload = await RollbackConfig(repo).execute(
        "risk.limit",
        scope="global",
        version_id=first,
        old_value=20,
        reason="改错了",
        actor_id=ACTOR_ID,
        actor_name=ACTOR_NAME,
    )

    assert payload["value"] == 10
    # 回滚本身也是一条 config.update 审计，带 rollback_from
    _, record = repo.audits[-1]
    assert record.detail["rollback_from"] == first
    assert record.detail["old"] == 20
    assert record.detail["new"] == 10
    assert record.detail["reason"] == "改错了"
    # 历史里现在有三条（含回滚），最新的是回滚
    history = await ConfigHistory(repo).execute("risk.limit", scope="global")
    assert len(history["items"]) == 3
    assert history["items"][0]["rollback_from"] == first


@pytest.mark.asyncio
async def test_rollback_requires_reason() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    first = repo.audits[0][0]

    with pytest.raises(InvalidArgument) as exc:
        await RollbackConfig(repo).execute(
            "risk.limit",
            scope="global",
            version_id=first,
            old_value=10,
            reason="   ",
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
    assert exc.value.code == "config.reason_required"


@pytest.mark.asyncio
async def test_rollback_unknown_version_is_404() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")

    with pytest.raises(NotFound):
        await RollbackConfig(repo).execute(
            "risk.limit",
            scope="global",
            version_id=999,
            old_value=10,
            reason="回滚",
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )


@pytest.mark.asyncio
async def test_rollback_conflicts_on_stale_old_value() -> None:
    repo = FakeRepo()
    await _set(repo, "risk.limit", 10, value_type="int")
    first = repo.audits[0][0]
    await _set(repo, "risk.limit", 20, value_type="int", old_value=10)

    with pytest.raises(Conflict):
        await RollbackConfig(repo).execute(
            "risk.limit",
            scope="global",
            version_id=first,
            old_value=999,
            reason="回滚",
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
