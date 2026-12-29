"""迁移锁参数配置契约：`ALEMBIC_LOCK_*` 走 Settings（`.env` / 环境变量 / 默认值），非法值报错。

评审 P2-2：以前 `alembic/env.py` 用私有 `_env_ms` 只读 `os.environ`，写在 `backend/.env`
里的 `ALEMBIC_LOCK_TIMEOUT_MS` / `ALEMBIC_LOCK_WAIT_MS` 被静默忽略、回落默认值。
现在两个参数是 `Settings` 字段，三条路径都生效，非整数 / ≤0 加载即 `ValidationError`。
"""
from __future__ import annotations

import pathlib

import pytest
from pydantic import ValidationError

from app.core.config import Settings

BACKEND = pathlib.Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_alembic_lock_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ALEMBIC_LOCK_TIMEOUT_MS", "ALEMBIC_LOCK_WAIT_MS"):
        monkeypatch.delenv(name, raising=False)


def _dotenv(tmp_path: pathlib.Path, body: str) -> pathlib.Path:
    path = tmp_path / ".env"
    path.write_text(body, encoding="utf-8")
    return path


def test_defaults_when_unset(tmp_path: pathlib.Path) -> None:
    env = _dotenv(tmp_path, "")
    settings = Settings(_env_file=env)
    assert settings.alembic_lock_timeout_ms == 5000
    assert settings.alembic_lock_wait_ms == 120000


def test_dotenv_values_are_read(tmp_path: pathlib.Path) -> None:
    env = _dotenv(
        tmp_path,
        "ALEMBIC_LOCK_TIMEOUT_MS=2500\nALEMBIC_LOCK_WAIT_MS=45000\n",
    )
    settings = Settings(_env_file=env)
    assert (settings.alembic_lock_timeout_ms, settings.alembic_lock_wait_ms) == (
        2500,
        45000,
    )


def test_env_vars_override_dotenv(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _dotenv(
        tmp_path,
        "ALEMBIC_LOCK_TIMEOUT_MS=2500\nALEMBIC_LOCK_WAIT_MS=45000\n",
    )
    monkeypatch.setenv("ALEMBIC_LOCK_TIMEOUT_MS", "7000")
    monkeypatch.setenv("ALEMBIC_LOCK_WAIT_MS", "30000")
    settings = Settings(_env_file=env)
    assert (settings.alembic_lock_timeout_ms, settings.alembic_lock_wait_ms) == (
        7000,
        30000,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ALEMBIC_LOCK_TIMEOUT_MS", "abc"),
        ("ALEMBIC_LOCK_TIMEOUT_MS", "0"),
        ("ALEMBIC_LOCK_TIMEOUT_MS", "-5"),
        ("ALEMBIC_LOCK_TIMEOUT_MS", ""),
        ("ALEMBIC_LOCK_WAIT_MS", "abc"),
        ("ALEMBIC_LOCK_WAIT_MS", "0"),
        ("ALEMBIC_LOCK_WAIT_MS", "-1"),
        ("ALEMBIC_LOCK_WAIT_MS", ""),
    ],
)
def test_invalid_dotenv_value_raises(
    tmp_path: pathlib.Path, name: str, value: str
) -> None:
    env = _dotenv(tmp_path, f"{name}={value}\n")
    with pytest.raises(ValidationError):
        Settings(_env_file=env)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ALEMBIC_LOCK_TIMEOUT_MS", "abc"),
        ("ALEMBIC_LOCK_TIMEOUT_MS", "0"),
        ("ALEMBIC_LOCK_WAIT_MS", "-1"),
    ],
)
def test_invalid_env_var_raises(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_alembic_env_reads_settings_not_os_environ() -> None:
    """env.py 必须走 Settings（`.env`/环境变量/默认值同一入口），且下发服务端 keepalive。"""
    src = (BACKEND / "alembic" / "env.py").read_text(encoding="utf-8")
    assert "settings.alembic_lock_wait_ms" in src
    assert "settings.alembic_lock_timeout_ms" in src
    assert "_env_ms" not in src
    assert "os.environ" not in src, (
        "锁参数不得绕过 Settings 直接读 os.environ——`.env` 里的设置会被静默忽略（评审 P2-2）"
    )
    assert "server_settings=dict(LOCK_KEEPALIVE_SERVER_SETTINGS)" in src, (
        "取锁连接必须把服务端 keepalive GUC 随 server_settings 下发（评审 P2-1）"
    )
