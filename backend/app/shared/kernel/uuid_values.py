"""UUID conversion at untyped event, JWT and JSON boundaries."""
from __future__ import annotations

import json
from uuid import UUID

UUID_TEXT_PATTERN = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def optional_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except ValueError:
            pass
    return None


def uuid_strings(value: object) -> object:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {
            str(key) if isinstance(key, UUID) else key: uuid_strings(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [uuid_strings(item) for item in value]
    return value


def json_dumps(value: object) -> str:
    return json.dumps(uuid_strings(value), ensure_ascii=False)
