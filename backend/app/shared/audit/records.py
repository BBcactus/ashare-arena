"""审计记录（append-only）。`audit_log.result` 口径：success / rejected / failed。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class AuditRecord:
    actor_type: str                    # owner / agent / system
    actor_id: str
    action: str                        # place_order / cancel_order / match.fill
    result: str                        # success / rejected / failed
    subject_type: str | None = None
    subject_id: str | None = None
    trace_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
