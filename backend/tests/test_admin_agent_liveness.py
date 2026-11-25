from datetime import UTC, datetime, timedelta

from app.agent.api.admin_agent_routes import _agent_liveness


def test_agent_liveness_uses_fresh_listener_heartbeat_even_when_idle() -> None:
    now = datetime.now(UTC)
    assert _agent_liveness(
        now - timedelta(hours=2),
        running=False,
        listener_seen_at=now - timedelta(seconds=30),
        has_listener_channel=True,
        now=now,
    ) == "online"


def test_agent_liveness_marks_expired_listener_offline() -> None:
    now = datetime.now(UTC)
    assert _agent_liveness(
        now - timedelta(seconds=30),
        running=True,
        listener_seen_at=now - timedelta(seconds=91),
        has_listener_channel=True,
        now=now,
    ) == "offline"


def test_agent_liveness_falls_back_to_recent_wake_without_listener_record() -> None:
    now = datetime.now(UTC)
    assert _agent_liveness(
        now - timedelta(seconds=30),
        running=False,
        listener_seen_at=None,
        has_listener_channel=False,
        now=now,
    ) == "online"
