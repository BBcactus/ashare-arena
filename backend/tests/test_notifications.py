"""人侧站内信（notification）单测。

不连库：仓储用内存 Fake，事件中枢用最小 FakeStore。守住四条口径：

1. 模板：四类 kind 各有标题前缀且带 agent 名；未知 kind 兜底不崩；
2. 分发：只发白名单、只发有 owner 的 agent；**分发失败不能拖垮事件落库**（savepoint 隔离）；
3. 幂等：同一 `dedupe_key` 只留一条；
4. 归属：别人的通知 id 一律当不存在（404 `notification.not_found`）。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from app.notification.application import dispatch
from app.notification.application.notifications import (
    CountUnread,
    ListNotifications,
    MarkAllNotificationsRead,
    MarkNotificationRead,
)
from app.notification.domain.models import AgentContact, Notification
from app.notification.infrastructure.templates import NOTIFY_EVENT_TYPES, render
from app.shared.events.application.publish import PublishEvent
from app.shared.events.domain.models import EventRecord, NewEvent
from app.shared.kernel.errors import NotFound
from tests.identity_fixtures import account_uuid, agent_uuid, user_uuid

NOW = datetime(2026, 11, 22, 10, 0, tzinfo=UTC)


# -- Fake 仓储 ---------------------------------------------------------------


class FakeNotificationRepo:
    """内存版 `NotificationPort`：行为与 SQL 实现同口径（dedupe / 排序 / 幂等）。"""

    def __init__(self) -> None:
        self.rows: list[Notification] = []
        self.contacts: dict[int, AgentContact] = {
            agent_uuid(1): AgentContact(agent_id=agent_uuid(1), name="alpha", owner_user_id=user_uuid(7)),
            agent_uuid(2): AgentContact(agent_id=agent_uuid(2), name="awu", owner_user_id=None),
        }
        self.account_agents: dict[int, int] = {account_uuid(10): agent_uuid(1)}
        self.active_users: list[int] = [user_uuid(7)]
        self._next_id = 1

    async def add(self, notification: Notification) -> Notification | None:
        if notification.dedupe_key is not None:
            for row in self.rows:
                if (
                    row.recipient_user_id == notification.recipient_user_id
                    and row.dedupe_key == notification.dedupe_key
                ):
                    return None
        row = replace(notification, id=self._next_id, created_at=NOW)
        self._next_id += 1
        self.rows.append(row)
        return row

    async def mark_read(
        self, user_id: int, notification_id: int, *, now: datetime
    ) -> Notification | None:
        for index, row in enumerate(self.rows):
            if row.id == notification_id and row.recipient_user_id == user_id:
                if row.read_at is None:
                    self.rows[index] = replace(row, read_at=now)
                return self.rows[index]
        return None

    async def mark_all_read(self, user_id: int, *, now: datetime) -> int:
        updated = 0
        for index, row in enumerate(self.rows):
            if row.recipient_user_id == user_id and row.read_at is None:
                self.rows[index] = replace(row, read_at=now)
                updated += 1
        return updated

    async def list_for_user(
        self,
        user_id: int,
        *,
        unread_only: bool = False,
        kind: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Notification], int]:
        rows = [
            row
            for row in self.rows
            if row.recipient_user_id == user_id
            and (not unread_only or row.read_at is None)
            and (kind is None or row.kind == kind)
        ]
        rows.sort(key=lambda row: row.id or 0, reverse=True)
        total = len(rows)
        start = (page - 1) * page_size
        return rows[start : start + page_size], total

    async def unread_counts(self, user_id: int) -> dict[int, int]:
        counts: dict[int, int] = {}
        for row in self.rows:
            if row.recipient_user_id == user_id and row.read_at is None:
                counts[row.severity] = counts.get(row.severity, 0) + 1
        return counts

    async def agent_contact(self, agent_id: int) -> AgentContact | None:
        return self.contacts.get(agent_id)

    async def agent_id_for_account(self, account_id: int) -> int | None:
        return self.account_agents.get(account_id)

    async def active_user_ids(self) -> list[int]:
        return list(self.active_users)


class FakeSession:
    """只记录 savepoint 的假 session：`begin_nested()` 就是一次 SAVEPOINT。"""

    def __init__(self) -> None:
        self.savepoints = 0

    @asynccontextmanager
    async def begin_nested(self):
        self.savepoints += 1
        yield self


class FakeStore:
    """最小事件仓储：append / list_policies / commit，足够跑通 `PublishEvent`。"""

    def __init__(self, session: FakeSession | None = None) -> None:
        self.session = session
        self.events: list[EventRecord] = []
        self.committed = False

    async def append(self, event: NewEvent) -> tuple[EventRecord, bool]:
        record = EventRecord(
            id=len(self.events) + 1,
            type=event.type,
            severity=int(event.severity or 0),
            subject_type=event.subject_type,
            subject_id=event.subject_id,
            payload=event.payload,
            dedupe_key=event.dedupe_key,
            origin=event.origin,
            trace_id=event.trace_id,
            as_of=event.as_of or NOW,
            created_at=NOW,
        )
        self.events.append(record)
        return record, True

    async def list_policies(self) -> list:
        return []

    async def commit(self) -> None:
        self.committed = True


def _event(
    event_type: str,
    *,
    subject_type: str = "agent",
    subject_id: str = "1",
    payload: dict[str, Any] | None = None,
    dedupe_key: str = "d:1",
    severity: int = 0,
) -> EventRecord:
    return EventRecord(
        id=11,
        type=event_type,
        severity=severity,
        subject_type=subject_type,
        subject_id=subject_id,
        payload=payload or {},
        dedupe_key=dedupe_key,
        origin="rule",
        trace_id="t-1",
        as_of=NOW,
        created_at=NOW,
    )


def _notification(
    user_id: int = 7,
    *,
    kind: str = "risk_alert",
    severity: int = 0,
    dedupe_key: str | None = None,
    read_at: datetime | None = None,
) -> Notification:
    return Notification(
        recipient_user_id=user_id,
        kind=kind,
        severity=severity,
        title="[风控] alpha 触发 止损线（risk.stop_loss）",
        body="触发值：-10.00%",
        dedupe_key=dedupe_key,
        read_at=read_at,
    )


# -- 模板 ---------------------------------------------------------------------


def test_risk_alert_template_has_prefix_and_agent_name() -> None:
    title, body = render(
        "risk_alert",
        {
            "agent_name": "alpha",
            "event_type": "risk.stop_loss",
            "code": "600519",
            "cost_price": "10.00",
            "price": "9.00",
            "return_pct": "-0.1000",
        },
    )
    assert title == "[风控] alpha 触发 止损线（risk.stop_loss）"
    assert "收益率 -10.00%" in body
    # 载荷里的 `code` 是股票代码，不能顶替标题括号里的事件类型
    assert "（600519）" not in title


def test_risk_alert_template_names_account_and_shows_loss_as_negative() -> None:
    """item 385：账户级熔断横幅要写清是哪个账户，亏损用负号（此前印成 +100.00%）。"""
    account_id = "ea2fe31b-1111-2222-3333-444455556666"
    title, body = render(
        "risk_alert",
        {
            "agent_name": "awu-alpha",
            "account_id": account_id,
            "account_name": "比赛账户 #17",
            "event_type": "risk.daily_loss_limit",
            "loss_pct": "1.000000",
            "limit_pct": "0.200000",
            "equity": "0.00",
            "day_start_equity": "99000.00",
        },
    )
    assert title == "[风控] awu-alpha · 比赛账户 #17（ea2fe31b…） 触发 日亏损熔断（risk.daily_loss_limit）"
    assert "当日亏损 -100.00%，阈值 20.00%" in body
    assert "+100.00%" not in body
    assert "账户" in body and "解除" in body


def test_risk_alert_template_falls_back_to_account_id_without_name() -> None:
    title, _ = render(
        "risk_alert",
        {
            "agent_name": "awu-alpha",
            "account_id": "89e3bc08-aaaa-bbbb-cccc-ddddeeeeffff",
            "event_type": "risk.daily_loss_limit",
            "loss_pct": "1.0",
            "limit_pct": "0.03",
        },
    )
    assert title == "[风控] awu-alpha · 账户 89e3bc08… 触发 日亏损熔断（risk.daily_loss_limit）"


def test_bust_template_has_prefix_and_agent_name() -> None:
    title, body = render(
        "bust",
        {"agent_name": "alpha", "contest_id": 3, "reason": "日亏 12% 触及强平"},
    )
    assert title == "[爆仓] alpha 比赛账户出局"
    assert "出局原因：日亏 12% 触及强平" in body


def test_contest_template_has_prefix() -> None:
    title, body = render(
        "contest",
        {"contest_id": 3, "paid": 5, "eliminated": 2, "prize_pool": "10000"},
    )
    assert title == "[赛况] 比赛 #3 已结算"
    assert "参赛 / 淘汰：5 / 2" in body


def test_anomaly_template_has_prefix() -> None:
    title, body = render(
        "anomaly",
        {"agent_name": "alpha", "rule": "价格偏离", "severity_label": "P0", "count": "9"},
    )
    assert title == "[异常] 风控 P0"
    assert "现象：价格偏离" in body


def test_unknown_kind_falls_back_without_crashing() -> None:
    payload: dict[str, Any] = {"agent_name": "alpha", "weird": 1}
    title, body = render("not_a_kind", payload)
    assert title == "not_a_kind"
    assert '"weird": 1' in body
    assert payload["_unrendered"] is True


def test_whitelist_has_no_prefix_wildcards() -> None:
    assert all("*" not in event_type for event_type in NOTIFY_EVENT_TYPES)
    assert NOTIFY_EVENT_TYPES["contest.eliminated"] == "bust"
    assert "market.limit_up" not in NOTIFY_EVENT_TYPES


# -- 分发 ---------------------------------------------------------------------


async def test_dispatch_notifies_owner_of_agent_event() -> None:
    repo = FakeNotificationRepo()
    event = _event(
        "risk.stop_loss",
        subject_type="position",
        subject_id="600519",
        payload={"account_id": str(account_uuid(10)), "code": "600519", "return_pct": "-0.1"},
    )
    created = await dispatch.notify_owner(None, event, repo=repo)  # type: ignore[arg-type]
    assert created is not None
    assert created.recipient_user_id == user_uuid(7)
    assert created.kind == "risk_alert"
    assert created.event_id == event.id
    assert "alpha" in created.title


async def test_dispatch_skips_agent_without_owner() -> None:
    repo = FakeNotificationRepo()
    event = _event("risk.daily_loss_limit", subject_id=str(agent_uuid(2)), payload={"agent_id": str(agent_uuid(2))})
    assert await dispatch.notify_owner(None, event, repo=repo) is None  # type: ignore[arg-type]
    assert repo.rows == []


async def test_dispatch_skips_non_whitelisted_event() -> None:
    repo = FakeNotificationRepo()
    event = _event("market.limit_up", payload={"agent_id": str(agent_uuid(1))})
    assert await dispatch.notify_owner(None, event, repo=repo) is None  # type: ignore[arg-type]
    assert repo.rows == []


async def test_dispatch_skips_unresolvable_account() -> None:
    repo = FakeNotificationRepo()
    event = _event(
        "risk.stop_loss", subject_type="position", subject_id="600519",
        payload={"account_id": str(account_uuid(999))},
    )
    assert await dispatch.notify_owner(None, event, repo=repo) is None  # type: ignore[arg-type]


async def test_notification_failure_does_not_block_event(monkeypatch: pytest.MonkeyPatch) -> None:
    """通知在 savepoint 里跑：抛异常只回滚它自己，事件照常提交。"""
    session = FakeSession()
    store = FakeStore(session)

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("notification insert failed")

    monkeypatch.setattr(dispatch, "notify_owner", boom)
    receipt = await PublishEvent(store).execute(  # type: ignore[arg-type]
        NewEvent(type="risk.stop_loss", subject_type="agent", subject_id=str(agent_uuid(1)))
    )
    assert receipt.created is True
    assert [event.type for event in store.events] == ["risk.stop_loss"]
    assert store.committed is True
    # agent 侧与运营侧各一个 savepoint；owner 通知失败不影响后一个
    assert session.savepoints == 2


async def test_dedupe_key_keeps_single_notification() -> None:
    repo = FakeNotificationRepo()
    event = _event(
        "risk.daily_loss_limit",
        payload={"agent_id": str(agent_uuid(1)), "loss_pct": "0.08", "limit_pct": "0.05"},
        dedupe_key="dailyloss:1:2026-11-22",
    )
    first = await dispatch.notify_owner(None, event, repo=repo)  # type: ignore[arg-type]
    second = await dispatch.notify_owner(None, event, repo=repo)  # type: ignore[arg-type]
    assert first is not None
    assert second is None
    assert len(repo.rows) == 1


# -- 运营告警（P5.6 日终新鲜度） ------------------------------------------------


def _freshness_event(dedupe_key: str = "freshness:2026-12-01") -> EventRecord:
    return _event(
        "system.data_gap",
        subject_type="system",
        subject_id="data-freshness",
        payload={
            "scope": "freshness",
            "trade_date": "2026-12-01",
            "alert_count": 3,
            "fail_count": 2,
            "tables": ["kline_daily", "zt_pool"],
            "first_alert": {
                "kind": "table",
                "table": "zt_pool",
                "status": "empty",
                "severity": "fail",
                "message": "zt_pool 当天 0 行",
            },
        },
        dedupe_key=dedupe_key,
        severity=2,
    )


async def test_operator_alert_notifies_platform_owners() -> None:
    repo = FakeNotificationRepo()
    repo.active_users = [user_uuid(7), user_uuid(8)]
    event = _freshness_event()

    created = await dispatch.notify_operators(None, event, repo=repo)  # type: ignore[arg-type]

    assert [row.recipient_user_id for row in created] == [user_uuid(7), user_uuid(8)]
    assert {row.kind for row in repo.rows} == {"system_alert"}
    assert all(row.event_id == event.id for row in repo.rows)
    assert "2026-12-01" in repo.rows[0].title
    assert "zt_pool" in repo.rows[0].body
    assert "失败（fail）2 项" in repo.rows[0].body


async def test_operator_alert_dedupes_per_trade_date_and_owner() -> None:
    repo = FakeNotificationRepo()
    repo.active_users = [user_uuid(7), user_uuid(8)]
    event = _freshness_event()

    first = await dispatch.notify_operators(None, event, repo=repo)  # type: ignore[arg-type]
    second = await dispatch.notify_operators(None, event, repo=repo)  # type: ignore[arg-type]

    assert len(first) == 2
    assert second == []
    assert len(repo.rows) == 2


def _daily_health_event(dedupe_key: str = "daily_health:2026-12-04") -> EventRecord:
    return _event(
        "system.data_gap",
        subject_type="system",
        subject_id="data-health-daily",
        payload={
            "scope": "daily_health",
            "trade_date": "2026-12-04",
            "anomaly_count": 2,
            "alert_count": 2,
            "fail_count": 1,
            "tables": ["task_run"],
            "first_alert": {
                "kind": "anomaly",
                "table": "task_run",
                "severity": "fail",
                "message": "后台任务 matcher 近 24h 报错 9 次",
            },
        },
        dedupe_key=dedupe_key,
        severity=2,
    )


async def test_daily_health_alert_also_notifies_platform_owners() -> None:
    repo = FakeNotificationRepo()
    repo.active_users = [user_uuid(7)]
    event = _daily_health_event()

    created = await dispatch.notify_operators(None, event, repo=repo)  # type: ignore[arg-type]

    assert [row.recipient_user_id for row in created] == [user_uuid(7)]
    assert "每日健康巡检未通过" in repo.rows[0].title
    assert "matcher" in repo.rows[0].body


async def test_operator_alert_ignores_plain_gap_events() -> None:
    """缺口记录器的单缺口事件（没有 scope=freshness）不给人发信，避免刷屏。"""
    repo = FakeNotificationRepo()
    event = _event(
        "system.data_gap",
        subject_type="datasource",
        subject_id="index",
        payload={"trade_date": "2026-12-01", "data_point": "index"},
        dedupe_key="gap:2026-12-01:index:sh",
    )

    assert await dispatch.notify_operators(None, event, repo=repo) == []  # type: ignore[arg-type]
    assert repo.rows == []


async def test_freshness_summary_has_no_agent_owner_path() -> None:
    """汇总事件没有 agent/account 语义，不能误走 `notify_owner` 发给某个 agent 的主人。"""
    repo = FakeNotificationRepo()
    event = _freshness_event()

    assert await dispatch.notify_owner(None, event, repo=repo) is None  # type: ignore[arg-type]
    assert repo.rows == []


# -- 用例（分页 / 过滤 / 归属 / 幂等） -----------------------------------------


async def test_list_paginates_and_clamps_out_of_range_page() -> None:
    repo = FakeNotificationRepo()
    for index in range(5):
        await repo.add(_notification(dedupe_key=f"d:{index}"))
    case = ListNotifications(repo)

    fact = await case.execute(7, page=1, page_size=2)
    assert fact["total"] == 5 and fact["total_pages"] == 3
    assert [item["id"] for item in fact["items"]] == [5, 4]

    # 第 9 页收敛到最后一页，而不是返回空列表还说自己在第 3 页
    tail = await case.execute(7, page=9, page_size=2)
    assert tail["page"] == 3
    assert [item["id"] for item in tail["items"]] == [1]


async def test_list_filters_unread_and_kind() -> None:
    repo = FakeNotificationRepo()
    await repo.add(_notification(dedupe_key="a"))
    await repo.add(_notification(kind="bust", dedupe_key="b"))
    await repo.add(_notification(dedupe_key="c", read_at=NOW))
    case = ListNotifications(repo)

    unread = await case.execute(7, unread_only=True)
    assert {item["kind"] for item in unread["items"]} == {"risk_alert", "bust"}

    busts = await case.execute(7, kind="bust")
    assert [item["kind"] for item in busts["items"]] == ["bust"]
    assert busts["total"] == 1


async def test_unread_count_groups_by_severity() -> None:
    repo = FakeNotificationRepo()
    await repo.add(_notification(dedupe_key="p0"))
    await repo.add(_notification(severity=1, dedupe_key="p1"))
    await repo.add(_notification(severity=2, dedupe_key="p2", read_at=NOW))

    fact = await CountUnread(repo).execute(7)
    assert fact == {"total": 2, "by_severity": {"0": 1, "1": 1, "2": 0}}


async def test_read_foreign_notification_is_not_found() -> None:
    repo = FakeNotificationRepo()
    row = await repo.add(_notification(user_id=8, dedupe_key="x"))
    assert row is not None

    with pytest.raises(NotFound) as excinfo:
        await MarkNotificationRead(repo).execute(7, row.id or 0)
    assert excinfo.value.code == "notification.not_found"


async def test_read_is_idempotent() -> None:
    repo = FakeNotificationRepo()
    row = await repo.add(_notification(dedupe_key="x"))
    assert row is not None
    case = MarkNotificationRead(repo)

    first = await case.execute(7, row.id or 0)
    second = await case.execute(7, row.id or 0)
    assert first.read_at is not None
    assert second.read_at == first.read_at


async def test_read_all_only_touches_own_rows() -> None:
    repo = FakeNotificationRepo()
    await repo.add(_notification(dedupe_key="a"))
    await repo.add(_notification(dedupe_key="b"))
    await repo.add(_notification(user_id=8, dedupe_key="c"))

    fact = await MarkAllNotificationsRead(repo).execute(7)
    assert fact == {"updated": 2}
    assert [row.read_at is None for row in repo.rows] == [False, False, True]
