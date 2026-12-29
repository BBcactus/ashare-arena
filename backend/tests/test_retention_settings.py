"""保留期配置启动期校验（P3-6 / F8）：0 或负数在 `Settings` 加载时即拒绝。

`event_delivery_retention_days` / `sector_member_snapshot_retention_days` 此前只在
purge 作业构造时抛 `ValueError`，每日 04:14 / 04:16 调度反复失败；`Field(ge=1)`
把错误前移到进程启动期（env 非整数本来就是 `ValidationError`）。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings

RETENTION_FIELDS = (
    ("event_delivery_retention_days", "EVENT_DELIVERY_RETENTION_DAYS", 30),
    (
        "sector_member_snapshot_retention_days",
        "SECTOR_MEMBER_SNAPSHOT_RETENTION_DAYS",
        180,
    ),
    ("quote_detail_retention_days", "QUOTE_DETAIL_RETENTION_DAYS", 5),
)


def test_defaults_are_positive() -> None:
    settings = Settings(_env_file=None)
    for field_name, _env, expected in RETENTION_FIELDS:
        assert getattr(settings, field_name) == expected


@pytest.mark.parametrize(("field_name", "env_name", "_default"), RETENTION_FIELDS)
@pytest.mark.parametrize("bad", ["0", "-1", "-30"])
def test_non_positive_retention_rejected_at_load(
    monkeypatch: pytest.MonkeyPatch, field_name: str, env_name: str, _default: int, bad: str
) -> None:
    monkeypatch.setenv(env_name, bad)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert field_name in str(exc.value)


@pytest.mark.parametrize(("field_name", "_env", "_default"), RETENTION_FIELDS)
def test_kwarg_zero_rejected(field_name: str, _env: str, _default: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field_name: 0})


@pytest.mark.parametrize(("field_name", "_env", "_default"), RETENTION_FIELDS)
def test_one_day_is_accepted(field_name: str, _env: str, _default: int) -> None:
    settings = Settings(_env_file=None, **{field_name: 1})
    assert getattr(settings, field_name) == 1


def test_quote_detail_retention_is_off_and_dry_run_by_default() -> None:
    settings = Settings(_env_file=None)
    assert settings.quote_detail_retention_enabled is False
    assert settings.quote_detail_retention_dry_run is True
    assert settings.quote_detail_retention_days == 5
