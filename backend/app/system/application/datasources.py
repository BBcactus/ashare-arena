"""数据接口管理用例（`docs/admin-console.md` §3.5）。

四个用例 + 一个进程内开关：

- `ListDatasources`  端点注册表 + 生效参数（config 覆盖默认）+ 健康快照
- `UpdateDatasource` 改可调参数 → 走 `SetConfig`（自带乐观锁 + `audit_log`）
- `ProbeDatasource`  单端点探活（只读，不落库），成功失败都落审计
- `RunDatasource`    手动触发一次调度任务（复用 `DataScheduler` 里已注册的任务）
- `CollectionSwitch` 把 `collection.*.enabled / interval_seconds` 变成调度器每 tick 读得到的开关

边界：本层不碰 SQLAlchemy（端口由 infrastructure 实现）、不 import 适配器
（探活走 `DatasourceProberPort`）、不重复实现配置读写（复用 `SetConfig`）。
"""
from __future__ import annotations

from datetime import time
from typing import Any, Protocol

from app.marketdata.domain.source_catalog import (
    BuiltinSourceCatalog,
    SourceCatalogPort,
)
from app.marketdata.domain.source_health import SourceHealth, SourceHealthStorePort
from app.shared.audit.records import AuditRecord
from app.shared.kernel.data_capability import DataCapability
from app.shared.kernel.errors import Conflict, InvalidArgument
from app.shared.kernel.time import now_cn, to_beijing_iso
from app.system.application.config import ConfigRepositoryPort, SetConfig
from app.system.domain.config import SCOPE_GLOBAL, infer_value_type, values_equal
from app.system.domain.datasource import (
    AUDIT_PROBE_ACTION,
    AUDIT_RUN_ACTION,
    AUDIT_SUBJECT_TYPE,
    CONFIG_GROUP,
    ENDPOINTS,
    PARAM_AT,
    PARAM_DEGRADATION,
    PARAM_ENABLED,
    PARAM_INTERVAL,
    PARAM_RETRIES,
    PARAM_TIMEOUT,
    SCHEDULE_DAILY,
    SCHEDULE_INTERVAL,
    SCHEDULE_LABELS,
    SCHEDULE_ON_DEMAND,
    SOURCE_LABELS,
    EndpointSpec,
    ProbeOutcome,
    endpoint,
    endpoint_for_job,
    merge_params,
    overrides_from_entries,
    parse_at,
    validate_param,
)

# 健康看板本轮只到「最近一次」级别（成功率/P95/限流命中需全链路打点，属优化阶段）
HEALTH_BASELINE_NOTE = "基础版：只记最近一次结果 / 耗时 / 最近成功，不做成功率与 P95 聚合"
RESULT_SAMPLE_LIMIT = 400

_PARAM_DESCRIPTIONS = {
    PARAM_ENABLED: "采集开关（关掉后调度器跳过该端点）",
    PARAM_INTERVAL: "采集间隔（秒）",
    PARAM_AT: "每日采集时点（只能在铁律窗口内往后调）",
    PARAM_TIMEOUT: "单次请求超时（毫秒）",
    PARAM_RETRIES: "失败重试次数",
    PARAM_DEGRADATION: "降级链（主源失败时的备用源顺序）",
}


class DatasourceProberPort(Protocol):
    """单端点探活（infrastructure 实现：直连适配器、不写库）。"""

    async def probe(self, spec: EndpointSpec, *, timeout_ms: int) -> ProbeOutcome: ...


class SchedulerPort(Protocol):
    """`DataScheduler` 里本层需要的部分（健康记录 / 手动触发 / 只读状态）。"""

    @property
    def force_session(self) -> bool: ...

    def status(self) -> dict[str, Any]: ...

    def health(self) -> dict[str, dict[str, Any]]: ...

    async def run_now(self, name: str) -> dict[str, Any]: ...


def _short(value: Any, limit: int = RESULT_SAMPLE_LIMIT) -> str | None:
    if value is None:
        return None
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else f"{text[:limit]}…"


class CollectionSwitch:
    """进程内生效的参数覆盖（默认值来自注册表）。

    启动时 `from_entries` 灌一次 `config` 表；后台 PUT 成功后 `apply` 立刻生效，
    不需要重启。`enabled` 关掉 → 调度器跳过该端点的所有任务；`interval_seconds`
    改小/改大 → 周期任务下一轮就按新间隔算冷却。`at` 只对 daily 端点生效，
    且写入前已经过注册表铁律窗口校验（`at_min` / `at_max`），这里只做读取。
    """

    def __init__(self) -> None:
        self._params: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_entries(cls, entries: list[Any]) -> CollectionSwitch:
        switch = cls()
        for endpoint_id, params in overrides_from_entries(entries).items():
            switch._params[endpoint_id] = params
        return switch

    def apply(self, endpoint_id: str, params: dict[str, Any]) -> None:
        self._params[endpoint_id] = dict(params)

    def params_of(self, endpoint_id: str) -> dict[str, Any]:
        return dict(self._params.get(endpoint_id, {}))

    def job_enabled(self, job_name: str) -> bool:
        spec = endpoint_for_job(job_name)
        if spec is None:
            return True
        # 未配置时回退注册表默认（`auction_process` 等 shadow 端点默认关），
        # 不能写死 True，否则「默认关」在 admin 页上永远开不了也看不出来。
        return bool(self._params.get(spec.id, {}).get(PARAM_ENABLED, spec.enabled))

    def job_interval(self, job_name: str, default: float) -> float:
        spec = endpoint_for_job(job_name)
        value = self._params.get(spec.id, {}).get(PARAM_INTERVAL) if spec else None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return default

    def job_at(self, job_name: str, default: time) -> time:
        """daily 任务生效时点：`collection.<id>.at` 覆盖 > 注册表默认。"""
        spec = endpoint_for_job(job_name)
        value = self._params.get(spec.id, {}).get(PARAM_AT) if spec else None
        return parse_at(value) or default


def _at_label(at: time | None) -> str | None:
    return at.strftime("%H:%M") if at else None


def _latest_health(
    spec: EndpointSpec, health: dict[str, dict[str, Any]], *, scheduler_up: bool
) -> dict[str, Any]:
    if spec.schedule == SCHEDULE_ON_DEMAND:
        return {
            "state": "on_demand",
            "job": None,
            "jobs": [],
            "detail": "读路径端点：被读请求触发，不进调度队列",
        }
    if not scheduler_up:
        return {"state": "unavailable", "job": None, "jobs": [], "detail": "调度器未启动"}
    jobs = [health[name] for name in spec.job_names if name in health]
    if not jobs:
        return {
            "state": "never",
            "job": None,
            "jobs": [],
            "detail": "本轮进程还没跑过该端点",
        }
    jobs.sort(key=lambda item: item.get("finished_at") or item.get("started_at") or "")
    latest = jobs[-1]
    return {
        "state": latest.get("state") or "never",
        "job": latest.get("name"),
        "jobs": jobs,
        "started_at": latest.get("started_at"),
        "finished_at": latest.get("finished_at"),
        "duration_ms": latest.get("duration_ms"),
        "result": _short(latest.get("result")),
        "error": latest.get("error"),
        "last_success_at": latest.get("last_success_at"),
    }


def endpoint_capabilities(spec: EndpointSpec) -> tuple[DataCapability, ...]:
    """端点用到的能力（主能力 + 附加能力）；本地派生端点为空的。"""
    if spec.capability is None:
        return ()
    return (spec.capability, *spec.extra_capabilities)


async def degradation_options(
    spec: EndpointSpec, catalog: SourceCatalogPort
) -> list[str]:
    """按能力反查可选备用源：去重、排除端点主源、保持目录优先级顺序。"""
    options: list[str] = []
    for capability in endpoint_capabilities(spec):
        for source in await catalog.endpoint_options(capability):
            if source != spec.source and source not in options:
                options.append(source)
    return options


def validate_degradation(
    spec: EndpointSpec, value: Any, *, options: list[str]
) -> list[str]:
    """降级链只能选该能力下真实存在的源：不含主源、不重复。

    校验留在应用层（P1 起领域层不再持有静态源清单），`options` 由能力目录反查。
    """
    if not isinstance(value, (list, tuple)):
        raise InvalidArgument(
            "degradation 必须是数据源 id 数组",
            code="datasource.invalid_param",
            detail={"id": spec.id, "param": PARAM_DEGRADATION, "value": value},
        )
    chain: list[str] = []
    for item in value:
        source = str(item).strip()
        if source not in options:
            available = "、".join(SOURCE_LABELS.get(o, o) for o in options) or "无"
            raise InvalidArgument(
                f"{spec.kind} 没有可用的降级源 {source!r}（可选：{available}）",
                code="datasource.degradation_not_supported",
                detail={"id": spec.id, "source": source, "options": options},
            )
        if source in chain:
            raise InvalidArgument(
                f"降级链重复：{source}",
                code="datasource.invalid_param",
                detail={"id": spec.id, "param": PARAM_DEGRADATION, "value": value},
            )
        chain.append(source)
    return chain


def _source_health_item(
    spec: EndpointSpec, source_health: dict[tuple[str, DataCapability], SourceHealth] | None
) -> dict[str, Any] | None:
    """端点主源的源级健康（P2.5）；能力级路由看 `source_health`，进冷却期就是漂移中。"""
    if source_health is None or spec.capability is None:
        return None
    row = source_health.get((spec.source, spec.capability))
    if row is None:
        return None
    return {
        "source": row.source,
        "capability": row.capability.value,
        "status": row.status,
        "consecutive_failures": row.consecutive_failures,
        "consecutive_successes": row.consecutive_successes,
        "latency_ms_ewma": row.latency_ms_ewma,
        "last_ok_at": to_beijing_iso(row.last_ok_at) if row.last_ok_at else None,
        "last_error_kind": row.last_error_kind,
        "cooldown_until": (
            to_beijing_iso(row.cooldown_until) if row.cooldown_until else None
        ),
        "switches_24h": row.switches_24h,
    }


def build_item(
    spec: EndpointSpec,
    *,
    overrides: dict[str, Any],
    health: dict[str, dict[str, Any]],
    scheduler_up: bool,
    options: list[str] | None = None,
    source_health: dict[tuple[str, DataCapability], SourceHealth] | None = None,
) -> dict[str, Any]:
    effective = merge_params(spec, overrides)
    defaults = spec.defaults()
    limits = spec.limits()
    if options is not None:
        defaults[PARAM_DEGRADATION] = []
        limits[PARAM_DEGRADATION] = {"options": list(options)}
    return {
        "id": spec.id,
        "source": spec.source,
        "source_label": SOURCE_LABELS.get(spec.source, spec.source),
        "kind": spec.kind,
        "description": spec.description,
        "url": spec.url,
        "schedule": spec.schedule,
        "schedule_label": (
            "每周时点" if spec.weekly else SCHEDULE_LABELS.get(spec.schedule, spec.schedule)
        ),
        # 周更任务：本周尚无成功记录时按交易日补跑，成功后本周不再跑
        "weekly": spec.weekly,
        # 展示「生效时点」而不是注册表默认：后台改了就立刻在这里看到
        "at": effective.get(PARAM_AT) or _at_label(spec.at),
        "job_names": list(spec.job_names),
        # stored=config 表里的覆盖值（None=未覆盖），前端做 old_value 乐观锁与「已改」标记
        "stored": {param: overrides.get(param) for param in spec.editable_params},
        "effective": effective,
        "defaults": defaults,
        "editable": list(spec.editable_params),
        "limits": limits,
        "config_keys": {param: spec.config_key(param) for param in spec.editable_params},
        "note": spec.note,
        "capability": spec.capability.value if spec.capability else None,
        "extra_capabilities": [cap.value for cap in spec.extra_capabilities],
        "routing": list(options or ()),
        "health": _latest_health(spec, health, scheduler_up=scheduler_up),
        "source_health": _source_health_item(spec, source_health),
    }


class ListDatasources:
    def __init__(
        self,
        repo: ConfigRepositoryPort,
        *,
        scheduler: SchedulerPort | None = None,
        catalog: SourceCatalogPort | None = None,
        source_health: SourceHealthStorePort | None = None,
    ) -> None:
        self._repo = repo
        self._scheduler = scheduler
        self._catalog = catalog or BuiltinSourceCatalog()
        self._source_health = source_health

    async def execute(self) -> dict[str, Any]:
        entries = await self._repo.list_entries(CONFIG_GROUP)
        overrides = overrides_from_entries(entries)
        health = self._scheduler.health() if self._scheduler is not None else {}
        snapshot = (
            {(row.source, row.capability): row for row in self._source_health.snapshot()}
            if self._source_health is not None
            else None
        )
        options = {
            spec.id: await degradation_options(spec, self._catalog) for spec in ENDPOINTS
        }
        items = [
            build_item(
                spec,
                overrides=overrides.get(spec.id, {}),
                health=health,
                scheduler_up=self._scheduler is not None,
                options=options[spec.id],
                source_health=snapshot,
            )
            for spec in ENDPOINTS
        ]
        return {
            "items": items,
            "sources": [
                {"id": source, "label": label} for source, label in SOURCE_LABELS.items()
            ],
            "schedules": [
                {"id": key, "label": label} for key, label in SCHEDULE_LABELS.items()
            ],
            "health_baseline": HEALTH_BASELINE_NOTE,
            "as_of": now_cn().isoformat(),
        }


class UpdateDatasource:
    """只允许改可调参数；端点身份（source/kind/时点/任务名）是代码事实。

    乐观锁口径与配置中心一致：`old` 是前端看到的 `stored`（未覆盖为 None）。
    先整体校验（含频率下限），再逐键 `SetConfig`：每个键各写一条 `config.update`
    审计；中途被他人抢先改写 → `SetConfig` 抛 409，已写键保留（可读、可追）。
    """

    def __init__(
        self,
        repo: ConfigRepositoryPort,
        *,
        switch: CollectionSwitch | None = None,
        scheduler: SchedulerPort | None = None,
        catalog: SourceCatalogPort | None = None,
    ) -> None:
        self._repo = repo
        self._switch = switch
        self._scheduler = scheduler
        self._catalog = catalog or BuiltinSourceCatalog()

    async def execute(
        self,
        endpoint_id: str,
        *,
        params: dict[str, Any],
        old: dict[str, Any] | None,
        reason: str | None,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        spec = endpoint(endpoint_id)
        if not params:
            raise InvalidArgument("没有要修改的参数", code="datasource.params_required")

        normalized: dict[str, Any] = {}
        options = await degradation_options(spec, self._catalog)
        for param, value in params.items():
            if param == PARAM_DEGRADATION:
                normalized[param] = validate_degradation(spec, value, options=options)
            else:
                normalized[param] = validate_param(spec, param, value)

        # 当前值（config 覆盖或 None=未覆盖），用于乐观锁比对
        current: dict[str, Any] = {}
        for param in spec.editable_params:
            entry = await self._repo.get_entry(spec.config_key(param), SCOPE_GLOBAL)
            current[param] = entry.value if entry is not None else None

        changed: list[str] = []
        for param, value in normalized.items():
            if values_equal(value, current[param]):
                continue
            expected = (old or {}).get(param)
            if not values_equal(expected, current[param]):
                raise Conflict(
                    f"{spec.kind} 的 {param} 已被他人修改，请刷新后重试",
                    detail={
                        "id": spec.id,
                        "param": param,
                        "expected_old": expected,
                        "current": current[param],
                    },
                )
            changed.append(param)

        if not changed:
            item = await self._reload(spec)
            item["changed"] = []
            return item

        set_config = SetConfig(self._repo)
        for param in changed:
            await set_config.execute(
                spec.config_key(param),
                scope=SCOPE_GLOBAL,
                value=normalized[param],
                value_type=infer_value_type(normalized[param]),
                description=_PARAM_DESCRIPTIONS.get(param),
                old_value=current[param],
                reason=reason,
                actor_id=actor_id,
                actor_name=actor_name,
            )

        item = await self._reload(spec)
        if self._switch is not None:
            # 立即生效：调度器下一个 tick / 下一轮周期就用新开关与间隔
            self._switch.apply(spec.id, merge_params(spec, self._overrides_of(item)))
        item["changed"] = [spec.config_key(param) for param in changed]
        return item

    @staticmethod
    def _overrides_of(item: dict[str, Any]) -> dict[str, Any]:
        return {
            param: value
            for param, value in (item.get("stored") or {}).items()
            if value is not None
        }

    async def _reload(self, spec: EndpointSpec) -> dict[str, Any]:
        """重读 config 表（`stored` 必须是库里的真相，不能用内存推断）。"""
        entries = await self._repo.list_entries(CONFIG_GROUP)
        overrides = overrides_from_entries(entries).get(spec.id, {})
        health = self._scheduler.health() if self._scheduler is not None else {}
        options = await degradation_options(spec, self._catalog)
        return build_item(
            spec,
            overrides=overrides,
            health=health,
            scheduler_up=self._scheduler is not None,
            options=options,
        )


class ProbeDatasource:
    """探活：调一次对应适配器，返回延迟 + ok/错误样例。不落库、不推进任何游标。"""

    def __init__(self, repo: ConfigRepositoryPort, prober: DatasourceProberPort) -> None:
        self._repo = repo
        self._prober = prober

    async def execute(
        self,
        endpoint_id: str,
        *,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        spec = endpoint(endpoint_id)
        entry = await self._repo.get_entry(spec.config_key(PARAM_TIMEOUT), SCOPE_GLOBAL)
        timeout_ms = spec.timeout_ms
        if entry is not None and isinstance(entry.value, (int, float)):
            timeout_ms = int(entry.value)

        outcome = await self._prober.probe(spec, timeout_ms=timeout_ms)
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_PROBE_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=spec.id,
                result="success" if outcome.ok else "failed",
                detail={
                    "id": spec.id,
                    "source": spec.source,
                    "timeout_ms": timeout_ms,
                    "latency_ms": round(outcome.latency_ms, 1),
                    "ok": outcome.ok,
                    "sample": _short(outcome.sample),
                    "error": _short(outcome.error),
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return {
            "id": spec.id,
            "kind": spec.kind,
            "source": spec.source,
            "source_label": SOURCE_LABELS.get(spec.source, spec.source),
            "ok": outcome.ok,
            "latency_ms": round(outcome.latency_ms, 1),
            "timeout_ms": timeout_ms,
            "sample": outcome.sample,
            "error": outcome.error,
            "persisted": False,
            "as_of": now_cn().isoformat(),
        }


class RunDatasource:
    """手动触发一次采集：复用调度器里同名任务，不另写采集逻辑。"""

    def __init__(
        self,
        repo: ConfigRepositoryPort,
        scheduler: SchedulerPort,
    ) -> None:
        self._repo = repo
        self._scheduler = scheduler

    async def execute(
        self,
        endpoint_id: str,
        *,
        actor_id: str,
        actor_name: str,
    ) -> dict[str, Any]:
        spec = endpoint(endpoint_id)
        if spec.schedule == SCHEDULE_ON_DEMAND:
            raise Conflict(
                f"{spec.kind} 是读路径端点，没有可手动触发的采集任务",
                code="datasource.no_task",
                detail={"id": spec.id},
            )
        status = self._scheduler.status()
        daily_jobs = status.get("jobs", [])
        registered = {job["name"] for job in daily_jobs}
        registered |= {job["name"] for job in status.get("interval_jobs", [])}
        job_name = next((name for name in spec.job_names if name in registered), None)
        if job_name is None:
            raise Conflict(
                f"{spec.kind} 没有注册的调度任务（可能被环境变量关闭），请先确认调度配置",
                code="datasource.not_registered",
                detail={"id": spec.id, "job_names": list(spec.job_names)},
            )
        if spec.schedule == SCHEDULE_DAILY and not self._scheduler.force_session:
            now = now_cn()
            # 时点可配：以调度器当前生效时点为准（status 已应用 config 覆盖），
            # 没有对应任务时退回注册表默认。status 只到分钟，未覆盖时保留注册表精度（竞价带 5 秒）
            effective_at = spec.at
            row = next((job for job in daily_jobs if job["name"] in spec.job_names), None)
            row_at = parse_at(row.get("at")) if row is not None else None
            if row_at is not None and _at_label(row_at) != _at_label(spec.at):
                effective_at = row_at
            if effective_at is not None and now.time() < effective_at:
                raise Conflict(
                    f"{spec.kind} 定时在 {_at_label(effective_at)}，当前 {now:%H:%M} 未到时点",
                    code="datasource.not_due",
                    detail={
                        "id": spec.id,
                        "at": _at_label(effective_at),
                        "now": now.isoformat(),
                    },
                )

        outcome = await self._scheduler.run_now(job_name)
        await self._repo.add_audit(
            AuditRecord(
                actor_type="admin",
                actor_id=actor_id,
                action=AUDIT_RUN_ACTION,
                subject_type=AUDIT_SUBJECT_TYPE,
                subject_id=spec.id,
                result="success" if outcome.get("ok") else "failed",
                detail={
                    "id": spec.id,
                    "job": job_name,
                    "duration_ms": outcome.get("duration_ms"),
                    "ok": outcome.get("ok"),
                    "error": _short(outcome.get("error")),
                    "result": _short(outcome.get("result")),
                    "by": actor_name,
                },
            )
        )
        await self._repo.commit()
        return {
            "id": spec.id,
            "kind": spec.kind,
            "job": job_name,
            "ok": bool(outcome.get("ok")),
            "duration_ms": outcome.get("duration_ms"),
            "result": outcome.get("result"),
            "error": outcome.get("error"),
            "health": _latest_health(
                spec, self._scheduler.health(), scheduler_up=True
            ),
            "as_of": now_cn().isoformat(),
        }


class GetDatasourceHealth:
    """健康看板：每端点最近结果 / 错误 / 耗时 / 最近成功 + 调度器 running/done。"""

    def __init__(self, scheduler: SchedulerPort | None) -> None:
        self._scheduler = scheduler

    async def execute(self) -> dict[str, Any]:
        if self._scheduler is None:
            return {
                "items": [],
                "scheduler": None,
                "health_baseline": HEALTH_BASELINE_NOTE,
                "as_of": now_cn().isoformat(),
            }
        status = self._scheduler.status()
        health = self._scheduler.health()
        items = [
            {
                "id": spec.id,
                "kind": spec.kind,
                "source": spec.source,
                "source_label": SOURCE_LABELS.get(spec.source, spec.source),
                "schedule": spec.schedule,
                "at": _at_label(spec.at),
                "interval_seconds": status_interval(spec, status),
                "health": _latest_health(spec, health, scheduler_up=True),
            }
            for spec in ENDPOINTS
        ]
        return {
            "items": items,
            "scheduler": {
                "enabled": status.get("enabled"),
                "force_session": status.get("force_session"),
                "interval_seconds": status.get("interval_seconds"),
                "running": status.get("running"),
                "done": status.get("done"),
                "server_time": status.get("server_time"),
            },
            "health_baseline": HEALTH_BASELINE_NOTE,
            "as_of": now_cn().isoformat(),
        }


def status_interval(spec: EndpointSpec, status: dict[str, Any]) -> float | None:
    """周期端点当前生效间隔：取调度器注册值（后台改间隔后下一轮即可见）。"""
    if spec.schedule != SCHEDULE_INTERVAL:
        return None
    for job in status.get("interval_jobs", []):
        if job.get("name") in spec.job_names:
            return job.get("seconds")
    return spec.interval_seconds
