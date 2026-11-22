"""strategy 域异常：`code` 是 agent/前端判断的稳定错误码（见 `docs/observability.md`）。"""
from __future__ import annotations

from app.shared.kernel.errors import Conflict, NotFound


class PlaybookNotFound(NotFound):
    code = "strategy.playbook.not_found"


class PlaybookKeyConflict(Conflict):
    code = "strategy.playbook.key_conflict"


class RoleNotFound(NotFound):
    code = "strategy.role.not_found"


class RoleNameConflict(Conflict):
    code = "strategy.role.name_conflict"


__all__ = [
    "PlaybookKeyConflict",
    "PlaybookNotFound",
    "RoleNameConflict",
    "RoleNotFound",
]
