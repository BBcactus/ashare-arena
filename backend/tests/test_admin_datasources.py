"""后台数据接口管理单测：注册表 × 配置覆盖 × 探活 × 调度开关。

不连库不联网：`FakeRepo` 是配置表的内存版，`FakeProber` / `FakeScheduler` 只记录调用。
覆盖四类最易回归的口径：
1) 注册表必须覆盖调度器真实任务（少一个端点 = 后台漏管一个采集）；
2) 频率下调保护（低于源限流下限拒绝，且不落配置、不写审计）；
3) 探活不写库（只落审计）；
4) `enabled=false` 真的让调度器停手（不是只改了页面上的一行）。
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings, settings
from app.marketdata.infrastructure.container import MarketDataContainer
from app.shared.audit.records import AuditRecord
from app.shared.kernel.errors import Conflict, InvalidArgument, NotFound
from app.shared.kernel.time import CN_TZ
from app.system.application import datasources as datasource_module
from app.system.application.datasources import (
    CollectionSwitch,
    GetDatasourceHealth,
    ListDatasources,
    ProbeDatasource,
    RunDatasource,
    UpdateDatasource,
    build_item,
)
from app.system.application.scheduler import DataScheduler, Job
from app.system.domain.config import SCOPE_GLOBAL, ConfigEntry, infer_value_type
from app.system.domain.datasource import (
    AUDIT_PROBE_ACTION,
    AUDIT_RUN_ACTION,
    CONFIG_GROUP,
    ENDPOINTS,
    ProbeOutcome,
    endpoint,
    endpoint_for_job,
    validate_param,
)

ACTOR_ID = "admin-user-1"
ACTOR_NAME = "admin:alice"


# -- 测试替身 -------------------------------------------------------------


class FakeRepo:
    """配置表 + 审计链的内存版（只实现数据接口页用到的方法）。"""

    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], ConfigEntry] = {}
        self.audits: list[AuditRecord] = []

    def seed(self, key: str, value: Any) -> None:
        self.entries[(key, SCOPE_GLOBAL)] = ConfigEntry(
            key=key,
            scope=SCOPE_GLOBAL,
            value=value,
            value_type=infer_value_type(value),
            description=None,
            updated_by=ACTOR_NAME,
            updated_at=datetime(2026, 11, 20, 16, 0, tzinfo=CN_TZ),
        )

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

    async def upsert(self, entry: ConfigEntry, *, by: str, now: datetime) -> ConfigEntry:
        saved = replace(entry, updated_by=by, updated_at=now)
        self.entries[(entry.key, entry.scope)] = saved
        return saved

    async def list_history(self, key: str, scope: str, *, limit: int) -> list[Any]:
        return []

    async def get_version(self, version_id: int) -> Any:
        return None

    async def add_audit(self, record: AuditRecord) -> None:
        self.audits.append(record)

    async def commit(self) -> None:
        return None


class FakeProber:
    def __init__(self, outcome: ProbeOutcome) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, int]] = []

    async def probe(self, spec: Any, *, timeout_ms: int) -> ProbeOutcome:
        self.calls.append((spec.id, timeout_ms))
        return self.outcome


class FakeScheduler:
    force_session = False

    def __init__(
        self,
        *,
        jobs: dict[str, str] | None = None,
        intervals: dict[str, float] | None = None,
        health: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._jobs = jobs if jobs is not None else {"pools": "15:05", "seal:10:00": "10:00"}
        self._intervals = intervals if intervals is not None else {"quote-snapshot": 30.0}
        self._health = health or {}
        self.ran: list[str] = []

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "force_session": self.force_session,
            "interval_seconds": 20.0,
            "jobs": [{"name": name, "at": at} for name, at in self._jobs.items()],
            "interval_jobs": [
                {"name": name, "seconds": seconds}
                for name, seconds in self._intervals.items()
            ],
            "done": {},
            "running": [],
            "server_time": "2026-11-20T15:05:00+08:00",
        }

    def health(self) -> dict[str, dict[str, Any]]:
        return dict(self._health)

    async def run_now(self, name: str) -> dict[str, Any]:
        self.ran.append(name)
        return {
            "name": name,
            "ok": True,
            "duration_ms": 1.5,
            "result": {"pools": {"rows": 3}},
            "error": None,
        }


class _Calendar:
    def is_trading_day(self, day: date) -> bool:
        return True


class _CalendarAdapter:
    async def get_calendar(self) -> _Calendar:
        return _Calendar()


class _Market:
    calendar = _CalendarAdapter()


def _at(hour: int, minute: int) -> datetime:
    return datetime(2026, 11, 20, hour, minute, tzinfo=CN_TZ)


# -- 注册表 ---------------------------------------------------------------


def test_registry_covers_every_scheduled_collection() -> None:
    """调度器里注册的采集任务必须都能在注册表里找到（否则后台漏管）。"""
    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduled = {job.name for job in scheduler._jobs}
    # 采集任务在 main.py 按注册表开关注册（不在 `_build_jobs` 里），照样要后台可管
    scheduled |= {
        "quote-snapshot",
        "news-collect",
        "auction-process",
        "pulse",
        "sector-flow-live",
        "sector-flow-recon",
    }

    missing = [name for name in sorted(scheduled) if endpoint_for_job(name) is None]
    assert missing == [], f"注册表缺少调度任务：{missing}"
    for job_name in scheduled:
        assert job_name in endpoint_for_job(job_name).job_names  # type: ignore[union-attr]


def test_registry_ids_unique_and_probe_known() -> None:
    ids = [spec.id for spec in ENDPOINTS]
    assert len(ids) == len(set(ids))
    # 可调参数的 key 落在 collection.* 组内，配置中心同一个组能一起看到
    for spec in ENDPOINTS:
        for param in spec.editable_params:
            assert spec.config_key(param).startswith(f"{CONFIG_GROUP}.")


def test_unknown_endpoint_is_404() -> None:
    with pytest.raises(NotFound):
        endpoint("nope")


# -- 列表与配置覆盖 ---------------------------------------------------------


def test_list_merges_config_over_registry_defaults() -> None:
    repo = FakeRepo()
    repo.seed("collection.quote_snapshot.enabled", False)
    repo.seed("collection.quote_snapshot.interval_seconds", 120)
    scheduler = FakeScheduler(
        health={
            "quote-snapshot": {
                "state": "ok",
                "finished_at": "2026-11-20T15:00:00+08:00",
                "duration_ms": 88.0,
                "result": {"rows": 42},
                "error": None,
                "last_success_at": "2026-11-20T15:00:00+08:00",
            }
        }
    )

    data = asyncio.run(ListDatasources(repo, scheduler=scheduler).execute())
    item = next(row for row in data["items"] if row["id"] == "quote_snapshot")

    assert item["defaults"]["interval_seconds"] == 30.0
    assert item["effective"]["interval_seconds"] == 120
    assert item["effective"]["enabled"] is False
    assert item["stored"]["interval_seconds"] == 120
    assert item["stored"]["timeout_ms"] is None
    assert item["health"]["state"] == "ok"
    assert item["health"]["last_success_at"] == "2026-11-20T15:00:00+08:00"
    assert data["health_baseline"]


def test_list_marks_endpoint_never_collected() -> None:
    scheduler = FakeScheduler()
    data = asyncio.run(ListDatasources(FakeRepo(), scheduler=scheduler).execute())
    item = next(row for row in data["items"] if row["id"] == "pools")
    assert item["health"]["state"] == "never"
    on_demand = next(row for row in data["items"] if row["id"] == "depth")
    assert on_demand["health"]["state"] == "on_demand"

    # 调度器没起来（跨进程读不到 health）时说清楚，别伪装成「从没跑过」
    bare = asyncio.run(ListDatasources(FakeRepo()).execute())
    assert next(row for row in bare["items"] if row["id"] == "pools")["health"][
        "state"
    ] == "unavailable"


# -- 改参数 -----------------------------------------------------------------


def test_update_rejects_interval_below_floor() -> None:
    repo = FakeRepo()
    with pytest.raises(InvalidArgument) as excinfo:
        asyncio.run(
            UpdateDatasource(repo).execute(
                "quote_snapshot",
                params={"interval_seconds": 3},
                old={},
                reason=None,
                actor_id=ACTOR_ID,
                actor_name=ACTOR_NAME,
            )
        )
    assert "限流下限" in excinfo.value.message
    assert repo.entries == {}  # 拒绝就是拒绝：配置表和审计都不该动
    assert repo.audits == []


def test_update_rejects_identity_fields() -> None:
    """端点身份（数据源 / 说明 / 任务名）不是可调参数，改它就报错而不是静默忽略。"""
    repo = FakeRepo()
    with pytest.raises(InvalidArgument):
        asyncio.run(
            UpdateDatasource(repo).execute(
                "pools",
                params={"source": "tencent"},
                old={},
                reason=None,
                actor_id=ACTOR_ID,
                actor_name=ACTOR_NAME,
            )
        )


# -- 时点（at）与铁律窗口 ------------------------------------------------------


def test_validate_at_enforces_iron_law_floor() -> None:
    """涨停池 15:05 前不是最终版：提前一分钟也拒绝，往后随你。"""
    spec = endpoint("pools")
    with pytest.raises(InvalidArgument) as excinfo:
        validate_param(spec, "at", "15:04")
    assert excinfo.value.code == "datasource.at_below_floor"
    assert validate_param(spec, "at", "15:30") == "15:30"
    assert validate_param(spec, "at", time(16, 0)) == "16:00"  # 容忍 time 对象


def test_validate_at_auction_window_is_two_sided() -> None:
    """竞价只有 09:25–09:31 窗口：早于/晚于都拒绝。"""
    spec = endpoint("auction")
    assert validate_param(spec, "at", "09:28") == "09:28"
    with pytest.raises(InvalidArgument) as low:
        validate_param(spec, "at", "09:20")
    assert low.value.code == "datasource.at_below_floor"
    with pytest.raises(InvalidArgument) as high:
        validate_param(spec, "at", "09:35")
    assert high.value.code == "datasource.at_above_ceiling"


def test_validate_at_rejects_garbage() -> None:
    with pytest.raises(InvalidArgument) as excinfo:
        validate_param(endpoint("pools"), "at", "25:99")
    assert excinfo.value.code == "datasource.invalid_param"


def test_seal_has_no_at_param() -> None:
    """seal 一天四个时点，单个 at 表达不了 → 整体不开放时点编辑。"""
    spec = endpoint("seal")
    assert "at" not in spec.editable_params
    assert "at" not in spec.limits()
    assert "at" not in spec.defaults()
    with pytest.raises(InvalidArgument) as excinfo:
        validate_param(spec, "at", "10:30")
    assert excinfo.value.code == "datasource.param_not_editable"


def test_weekly_datasource_items_show_weekly_label() -> None:
    """周更端点的展示文案不能再说「每日时点」：列表/详情按每周一次解释。"""
    for endpoint_id in ("members",):
        item = build_item(
            endpoint(endpoint_id), overrides={}, health={}, scheduler_up=False
        )
        assert item["weekly"] is True
        assert item["schedule_label"] == "每周时点"
        assert item["at"] == "16:00"

    # 选股 S1 起 float-shares 是日更（15:06），不能再说「每周时点」
    float_shares = build_item(
        endpoint("float_shares"), overrides={}, health={}, scheduler_up=False
    )
    assert float_shares["weekly"] is False
    assert float_shares["schedule_label"] != "每周时点"
    assert float_shares["at"] == "15:06"

    daily = build_item(endpoint("pools"), overrides={}, health={}, scheduler_up=False)
    assert daily["weekly"] is False
    assert daily["schedule_label"] != "每周时点"


def test_registry_exposes_upstream_url() -> None:
    """url 是主请求地址（后台只读展示）；派生端点没有独立上游时给 None，不编造。"""
    item = build_item(
        endpoint("quote"), overrides={}, health={}, scheduler_up=False
    )
    assert item["url"] == "https://push2.eastmoney.com/api/qt/ulist.np/get"
    assert item["kind"] and item["source"] and item["description"]
    assert endpoint("emotion").url is None


def test_update_at_writes_config_and_applies_to_switch() -> None:
    repo = FakeRepo()
    switch = CollectionSwitch()
    data = asyncio.run(
        UpdateDatasource(repo, switch=switch).execute(
            "pools",
            params={"at": "15:30"},
            old={"at": None},
            reason="等财联社补齐",
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
    )
    assert repo.entries[("collection.pools.at", SCOPE_GLOBAL)].value == "15:30"
    assert data["changed"] == ["collection.pools.at"]
    assert data["effective"]["at"] == "15:30"
    assert data["at"] == "15:30"
    # 生效时点立刻进开关，调度器下一个 tick 就按它判到点
    assert switch.job_at("pools", time(15, 5)) == time(15, 30)
    assert switch.job_at("reasons", time(15, 6)) == time(15, 6)  # 未覆盖走默认


def test_update_writes_config_audit_and_switch() -> None:
    repo = FakeRepo()
    switch = CollectionSwitch()
    update = UpdateDatasource(repo, switch=switch)

    data = asyncio.run(
        update.execute(
            "pools",
            params={"enabled": False, "timeout_ms": 20000},
            old={"enabled": None, "timeout_ms": None},
            reason="排查东财限流",
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
    )

    assert repo.entries[("collection.pools.enabled", SCOPE_GLOBAL)].value is False
    assert repo.entries[("collection.pools.timeout_ms", SCOPE_GLOBAL)].value == 20000
    assert [record.action for record in repo.audits] == ["config.update", "config.update"]
    assert repo.audits[0].actor_type == "admin"
    assert switch.job_enabled("pools") is False
    assert switch.params_of("pools")["timeout_ms"] == 20000
    assert data["changed"] == ["collection.pools.enabled", "collection.pools.timeout_ms"]
    assert data["effective"]["enabled"] is False


def test_update_is_noop_when_values_unchanged() -> None:
    repo = FakeRepo()
    repo.seed("collection.pools.enabled", False)
    data = asyncio.run(
        UpdateDatasource(repo).execute(
            "pools",
            params={"enabled": False},
            old={"enabled": False},
            reason=None,
            actor_id=ACTOR_ID,
            actor_name=ACTOR_NAME,
        )
    )
    assert data["changed"] == []
    assert repo.audits == []


def test_update_optimistic_lock() -> None:
    repo = FakeRepo()
    repo.seed("collection.pools.timeout_ms", 12000)
    with pytest.raises(Conflict):
        asyncio.run(
            UpdateDatasource(repo).execute(
                "pools",
                params={"timeout_ms": 9000},
                old={"timeout_ms": 15000},  # 页面看到的旧值已被别人改过
                reason=None,
                actor_id=ACTOR_ID,
                actor_name=ACTOR_NAME,
            )
        )
    assert repo.entries[("collection.pools.timeout_ms", SCOPE_GLOBAL)].value == 12000


# -- 探活 -------------------------------------------------------------------


def test_probe_never_persists_config() -> None:
    repo = FakeRepo()
    prober = FakeProber(ProbeOutcome(ok=True, latency_ms=123.4, sample="东财行情 3 只"))
    data = asyncio.run(
        ProbeDatasource(repo, prober).execute(
            "quote", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )

    assert data["ok"] is True
    assert data["persisted"] is False
    assert data["latency_ms"] == pytest.approx(123.4)
    assert repo.entries == {}
    assert [record.action for record in repo.audits] == [AUDIT_PROBE_ACTION]
    assert repo.audits[0].result == "success"
    assert repo.audits[0].subject_id == "quote"


def test_probe_failure_is_recorded_as_failed() -> None:
    repo = FakeRepo()
    prober = FakeProber(
        ProbeOutcome(ok=False, latency_ms=3000.0, error="超时（>15000 ms 未返回）")
    )
    data = asyncio.run(
        ProbeDatasource(repo, prober).execute(
            "lhb", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert data["ok"] is False
    assert "超时" in data["error"]
    assert repo.audits[0].result == "failed"
    assert repo.entries == {}


def test_probe_uses_configured_timeout() -> None:
    repo = FakeRepo()
    repo.seed("collection.lhb.timeout_ms", 30000)
    prober = FakeProber(ProbeOutcome(ok=True, latency_ms=1.0, sample="ok"))
    asyncio.run(
        ProbeDatasource(repo, prober).execute(
            "lhb", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert prober.calls == [("lhb", 30000)]


# -- 手动触发 ---------------------------------------------------------------


def test_run_rejects_endpoint_without_job() -> None:
    scheduler = FakeScheduler()
    with pytest.raises(Conflict) as excinfo:
        asyncio.run(
            RunDatasource(FakeRepo(), scheduler).execute(
                "depth", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        )
    assert excinfo.value.code == "datasource.no_task"


def test_run_rejects_when_job_disabled_by_env() -> None:
    scheduler = FakeScheduler(jobs={}, intervals={})
    with pytest.raises(Conflict) as excinfo:
        asyncio.run(
            RunDatasource(FakeRepo(), scheduler).execute(
                "news", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        )
    assert excinfo.value.code == "datasource.not_registered"


def test_run_rejects_before_due_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        datasource_module,
        "now_cn",
        lambda: datetime(2026, 11, 20, 10, 0, tzinfo=CN_TZ),
    )
    scheduler = FakeScheduler()
    with pytest.raises(Conflict) as excinfo:
        asyncio.run(
            RunDatasource(FakeRepo(), scheduler).execute(
                "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
            )
        )
    assert excinfo.value.code == "datasource.not_due"
    assert "15:05" in excinfo.value.message
    assert scheduler.ran == []


def test_run_triggers_job_and_audits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        datasource_module,
        "now_cn",
        lambda: datetime(2026, 11, 20, 15, 30, tzinfo=CN_TZ),
    )
    repo = FakeRepo()
    scheduler = FakeScheduler()
    data = asyncio.run(
        RunDatasource(repo, scheduler).execute(
            "pools", actor_id=ACTOR_ID, actor_name=ACTOR_NAME
        )
    )
    assert scheduler.ran == ["pools"]
    assert data["ok"] is True
    assert data["result"] == {"pools": {"rows": 3}}
    assert [record.action for record in repo.audits] == [AUDIT_RUN_ACTION]
    assert repo.entries == {}


# -- 调度器真的尊重开关 -------------------------------------------------------


def _run_once(calls: list[str]):
    async def _job() -> dict[str, Any]:
        calls.append("pools")
        return {"pools": 1}

    return _job


def test_scheduler_skips_disabled_endpoint() -> None:
    switch = CollectionSwitch()
    calls: list[str] = []
    scheduler = DataScheduler(settings, _Market(), is_enabled=switch.job_enabled)  # type: ignore[arg-type]
    scheduler._jobs = [Job("pools", time(15, 5), _run_once(calls))]

    async def _scenario() -> None:
        switch.apply("pools", {"enabled": False})
        assert await scheduler.tick(now=_at(15, 5)) == []
        await asyncio.sleep(0.01)
        assert calls == []

        switch.apply("pools", {"enabled": True})
        assert await scheduler.tick(now=_at(15, 5)) == ["pools"]
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls == ["pools"]


def test_auction_process_endpoint_defaults_off_and_bounded() -> None:
    """item 497：竞价过程帧进注册表，默认关（shadow），间隔限 10–300s。

    开关从 env (`auction_process_enabled`) 挪到 `collection.auction_process.enabled`，
    所以「默认关」必须在注册表里，不能靠 env 不注册任务。
    """
    spec = endpoint("auction_process")
    assert spec.job_names == ("auction-process",)
    assert spec.defaults()["enabled"] is False
    assert spec.defaults()["interval_seconds"] == 20.0
    assert (spec.min_interval_seconds, spec.max_interval_seconds) == (10.0, 300.0)
    assert "09:15–09:25" in spec.note

    # 未配置时开关回退注册表默认——写死 True 会让后台的「关」形同虚设
    assert CollectionSwitch().job_enabled("auction-process") is False
    assert CollectionSwitch().job_enabled("quote-snapshot") is True


def test_scheduler_runs_auction_process_only_after_admin_enables_it() -> None:
    """默认关时窗口内也不跑；后台打开后下一个 tick 就按配置间隔跑。"""
    switch = CollectionSwitch()
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        is_enabled=switch.job_enabled,
        interval_of=switch.job_interval,
    )
    scheduler._jobs = []
    calls: list[str] = []

    async def _job() -> dict[str, Any]:
        calls.append("auction-process")
        return {"frames": 1}

    scheduler.add_interval_job(
        "auction-process",
        20.0,
        _job,
        due=lambda moment: time(9, 15) <= moment.time() < time(9, 25),
    )

    async def _scenario() -> None:
        # 09:20 在竞价窗口内，但后台没开 → 不跑
        assert await scheduler.tick(now=_at(9, 20)) == []
        await asyncio.sleep(0.01)
        assert calls == []

        # 管理员在「数据接口」页打开（顺便把间隔调到 60s）
        switch.apply("auction_process", {"enabled": True, "interval_seconds": 60})
        assert scheduler.status()["interval_jobs"][0]["seconds"] == 60
        assert await scheduler.tick(now=_at(9, 20)) == ["auction-process"]
        await asyncio.sleep(0.01)

        # 冷却期（配置 60s）内不重跑
        assert await scheduler.tick(now=_at(9, 21)) == []
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls == ["auction-process"]


def test_auction_process_read_side_uses_admin_interval() -> None:
    """item 498：读侧 `expected_frames` 与采集侧同一份间隔（后台热更，不用重启）。

    采集按 `collection.auction_process.interval_seconds` 跑、读侧按 env 的 20s 算，
    管理员把间隔改成 60s 后「应有 30 帧实际 10 帧」会一直是假的缺帧 gap。
    读用例在 `container.start()` 里装配，所以这里启动一个无网络容器只为拿它。
    """

    async def _scenario() -> None:
        switch = CollectionSwitch()
        switch.apply("auction_process", {"enabled": True, "interval_seconds": 60})
        container = MarketDataContainer(
            Settings(em_edge_enabled=False),
            auction_process_interval=lambda: switch.job_interval(
                "auction-process", settings.auction_process_interval_seconds
            ),
        )
        await container.start()
        try:
            use_case = container.get_auction_process
            assert use_case._current_interval() == 60.0
            # 后台再改一次间隔：同一个用例对象下一次查询就按新值算，不需要重启
            switch.apply("auction_process", {"interval_seconds": 120})
            assert use_case._current_interval() == 120.0
        finally:
            await container.stop()

    asyncio.run(_scenario())


def test_screen_live_endpoint_defaults_on_after_env_gate_removed() -> None:
    """item 498：screen-live 去掉 `settings.screen_live_enabled` 硬门，默认仍开。

    迁 admin 前它靠 env 默认 True 一直在跑；去门那一刻如果注册表默认关，
    选股扫描会被静默迁没。开关真相只在 `collection.screen_live.enabled`。
    """
    spec = endpoint("screen_live")
    assert spec.job_names == ("screen-live",)
    assert spec.defaults()["enabled"] is True
    assert spec.defaults()["interval_seconds"] == 180.0
    assert (spec.min_interval_seconds, spec.max_interval_seconds) == (60.0, 600.0)

    switch = CollectionSwitch()
    assert switch.job_enabled("screen-live") is True
    switch.apply("screen_live", {"enabled": False})
    assert switch.job_enabled("screen-live") is False

    # env 字段已删、main.py 不再读它：谁把门写回去就该红
    assert not hasattr(settings, "screen_live_enabled")
    main_source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    assert "screen_live_enabled" not in main_source


def test_scheduler_runs_screen_live_until_admin_disables_it() -> None:
    """默认开（等价于迁移前的 env True）；管理员关掉后下一个 tick 就停手。"""
    switch = CollectionSwitch()
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        is_enabled=switch.job_enabled,
        interval_of=switch.job_interval,
    )
    scheduler._jobs = []
    calls: list[str] = []

    async def _job() -> dict[str, Any]:
        calls.append("screen-live")
        return {"hits": 0}

    scheduler.add_interval_job("screen-live", 180.0, _job)

    async def _scenario() -> None:
        switch.apply("screen_live", {"enabled": False})
        assert await scheduler.tick(now=_at(9, 59)) == []
        await asyncio.sleep(0.01)
        assert calls == []

        switch.apply("screen_live", {"enabled": True})
        assert await scheduler.tick(now=_at(10, 0)) == ["screen-live"]
        await asyncio.sleep(0.01)

        # 冷却期（180s）早过：10:10 仍然跳过的唯一原因就是后台关了
        switch.apply("screen_live", {"enabled": False})
        assert await scheduler.tick(now=_at(10, 10)) == []
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls == ["screen-live"]


def test_pulse_and_sector_live_endpoints_default_on_after_env_gate_removed() -> None:
    """item 499：pulse / sector-flow-live 去掉 env 硬门，默认仍开。

    迁 admin 前两者靠 env 默认 True 一直在跑；去门那一刻如果注册表默认关，
    盘中巡检与实时资金流会被静默迁没。开关真相只在 `collection.<id>.enabled`。
    """
    pulse = endpoint("pulse")
    assert pulse.job_names == ("pulse",)
    assert pulse.defaults()["enabled"] is True
    assert pulse.defaults()["interval_seconds"] == 300.0
    assert (pulse.min_interval_seconds, pulse.max_interval_seconds) == (60.0, 3_600.0)

    live = endpoint("sector_flow_live")
    assert live.job_names == ("sector-flow-live",)
    assert live.defaults()["enabled"] is True
    assert live.defaults()["interval_seconds"] == 120.0
    assert (live.min_interval_seconds, live.max_interval_seconds) == (30.0, 3_600.0)

    # 未配置时开关回退注册表默认——写死 True 会让后台的「关」形同虚设
    switch = CollectionSwitch()
    assert switch.job_enabled("pulse") is True
    assert switch.job_enabled("sector-flow-live") is True
    switch.apply("pulse", {"enabled": False})
    switch.apply("sector_flow_live", {"enabled": False})
    assert switch.job_enabled("pulse") is False
    assert switch.job_enabled("sector-flow-live") is False

    # env 字段已删、main.py 不再读它们：谁把门写回去就该红
    assert not hasattr(settings, "pulse_enabled")
    assert not hasattr(settings, "sector_live_enabled")
    main_source = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    assert "pulse_enabled" not in main_source
    assert "sector_live_enabled" not in main_source


def test_sector_flow_recon_endpoint_defaults_on_and_after_upstream() -> None:
    """item 499：sector-flow-recon 进注册表，默认开，且不早于上游 15:40。

    它是 daily 任务（没有 interval）；`at_min=15:40` 防止管理员把对拍排到
    `sector_flow_daily` 落库之前，把「上游当天还没落库」误判成对拍缺口。
    """
    spec = endpoint("sector_flow_recon")
    assert spec.job_names == ("sector-flow-recon",)
    assert spec.defaults()["enabled"] is True
    assert spec.at == time(15, 45)
    assert spec.at_min == time(15, 40)
    assert "interval_seconds" not in spec.defaults()

    switch = CollectionSwitch()
    assert switch.job_enabled("sector-flow-recon") is True
    switch.apply("sector_flow_recon", {"enabled": False})
    assert switch.job_enabled("sector-flow-recon") is False


def test_scheduler_gates_pulse_and_sector_live_by_admin_toggle() -> None:
    """默认开（等价于迁移前的 env True）；后台关掉后下一个 tick 就停手，开回来再跑。"""
    switch = CollectionSwitch()
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        is_enabled=switch.job_enabled,
        interval_of=switch.job_interval,
    )
    scheduler._jobs = []
    calls: list[str] = []

    async def _pulse() -> dict[str, Any]:
        calls.append("pulse")
        return {"counts": {}}

    async def _live() -> dict[str, Any]:
        calls.append("sector-flow-live")
        return {"boards": 0}

    # 间隔注册成 0：冷却按 monotonic 计时、测试里永远不会「到点」，所以凡是被跳过
    # 的唯一原因就只能是后台 `collection.<id>.enabled`（真实间隔值由上面两条断言锁）。
    scheduler.add_interval_job("pulse", 0.0, _pulse)
    scheduler.add_interval_job("sector-flow-live", 0.0, _live)

    async def _scenario() -> None:
        # 默认开：一拍两个都跑
        assert await scheduler.tick(now=_at(10, 0)) == ["pulse", "sector-flow-live"]
        await asyncio.sleep(0.01)
        assert sorted(calls) == ["pulse", "sector-flow-live"]

        # 后台把两个都关掉：下一个 tick 立刻停手
        switch.apply("pulse", {"enabled": False})
        switch.apply("sector_flow_live", {"enabled": False})
        assert await scheduler.tick(now=_at(10, 1)) == []
        await asyncio.sleep(0.01)

        # 只开回 pulse：只有 pulse 跑
        switch.apply("pulse", {"enabled": True})
        assert await scheduler.tick(now=_at(10, 2)) == ["pulse"]
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls.count("pulse") == 2
    assert calls.count("sector-flow-live") == 1


def test_scheduler_uses_configured_interval() -> None:
    switch = CollectionSwitch()
    switch.apply("quote_snapshot", {"interval_seconds": 120})
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        is_enabled=switch.job_enabled,
        interval_of=switch.job_interval,
    )
    scheduler._jobs = []
    calls: list[str] = []

    async def _job() -> dict[str, Any]:
        calls.append("tick")
        return {"rows": 1}

    scheduler.add_interval_job("quote-snapshot", settings.snapshot_interval_seconds, _job)
    status = scheduler.status()
    assert status["interval_jobs"][0]["seconds"] == 120

    async def _scenario() -> None:
        await scheduler.tick(now=_at(10, 0))
        await asyncio.sleep(0.01)
        # 冷却期内（配置 120s）不再跑；旧硬编码 30s 会在这里再跑一次
        await scheduler.tick(now=_at(10, 1))
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls == ["tick"]


def test_scheduler_uses_effective_at() -> None:
    """后台改时点后，调度器按生效时点判到点，status 也回显生效值。"""
    calls: list[str] = []
    scheduler = DataScheduler(
        settings,
        _Market(),  # type: ignore[arg-type]
        at_of=lambda name, default: time(16, 0) if name == "pools" else default,
    )
    scheduler._jobs = [Job("pools", time(15, 5), _run_once(calls))]

    async def _scenario() -> None:
        assert await scheduler.tick(now=_at(15, 30)) == []
        await asyncio.sleep(0.01)
        assert calls == []
        assert await scheduler.tick(now=_at(16, 0)) == ["pools"]
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert calls == ["pools"]
    assert scheduler.status()["jobs"][0]["at"] == "16:00"


def test_scheduler_records_health() -> None:
    scheduler = DataScheduler(settings, _Market())  # type: ignore[arg-type]
    scheduler._jobs = []

    async def _job() -> dict[str, Any]:
        return {"rows": 7}

    scheduler.add_interval_job("quote-snapshot", 30.0, _job)

    async def _scenario() -> None:
        await scheduler.tick(now=_at(10, 0))
        await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    health = scheduler.health()["quote-snapshot"]
    assert health["state"] == "ok"
    assert health["result"] == {"rows": 7}
    assert health["last_success_at"]
    assert health["duration_ms"] >= 0

    data = asyncio.run(GetDatasourceHealth(scheduler).execute())
    item = next(row for row in data["items"] if row["id"] == "quote_snapshot")
    assert item["health"]["state"] == "ok"
    assert data["scheduler"]["server_time"]
