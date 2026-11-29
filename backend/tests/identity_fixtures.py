"""Stable typed UUIDs for identity and trading fixtures; each entity uses a separate prefix."""
from uuid import UUID


def agent_uuid(label: int) -> UUID:
    return UUID(f"d51d9b8e-4a3b-4733-9f2c-{label:012x}")


def user_uuid(label: int) -> UUID:
    return UUID(f"807aacda-f22a-4b1d-89c3-{label:012x}")


def principal_uuid(label: int) -> UUID:
    return UUID(f"f0ee8cca-b999-479e-a1a8-{label:012x}")


def account_uuid(label: int) -> UUID:
    return UUID(f"72160cfb-7caa-410a-b234-{label:012x}")
