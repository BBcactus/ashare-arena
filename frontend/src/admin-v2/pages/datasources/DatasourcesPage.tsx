import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { Pause, Pencil, Play, Wifi, X, Zap } from "lucide-react";

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import {
  adminMeQueryOptions,
  getAdminDatasourceHealth,
  listAdminDatasources,
  probeAdminDatasource,
  runAdminDatasource,
  updateAdminDatasource,
  type AdminDatasourceHealthBoard,
  type AdminDatasourceItem,
  type AdminDatasourceList,
  type AdminDatasourceProbeResult,
  type AdminDatasourceRunResult,
} from "@/lib/admin-api";
import { filterDatasourceItems } from "@/lib/admin-catalog";
import { planDatasourceToggle } from "@/lib/datasource-toggle";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { v2Path } from "../../paths";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import type { DataTableColumn } from "../../ui/data-table";
import { DataTable } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { KeyValueList } from "../../ui/key-value-list";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { StatusBadge } from "../../ui/status-badge";
import {
  asyncErrorRequestId,
} from "../../ui/async-content";
import { EndpointDetailSheet } from "./EndpointDetailSheet";
import { EndpointEditSheet } from "./EndpointEditSheet";
import { SourceRoutingCard } from "./SourceRoutingCard";
import {
  chainText,
  endpointCounts,
  formatCount,
  formatMilliseconds,
  formatResult,
  formatSeconds,
  formatStamp,
  healthLabel,
  healthTone,
  sourceOptions,
} from "./datasource-model";

interface ActionOutcome {
  readonly kind: "probe" | "run";
  readonly title: string;
  readonly ok: boolean;
  readonly elapsedLabel: "延迟" | "耗时";
  readonly elapsed: string;
  readonly detail: string;
  readonly requestId?: string;
}

function StaleNotice({
  label,
  error,
  onRetry,
}: {
  readonly label: string;
  readonly error: unknown;
  readonly onRetry: () => void;
}) {
  return (
    <Alert data-slot="datasources-stale-error">
      <AlertTitle className="flex flex-wrap items-center gap-2">
        <StatusBadge tone="warning">数据可能不是最新</StatusBadge>
        <span>{label}</span>
      </AlertTitle>
      <AlertDescription className="mt-1 flex flex-wrap items-center gap-2">
        <span>{adminErrorMessage(error)}，下面仍是上次的结果</span>
        <Button type="button" size="sm" variant="outline" onClick={onRetry}>
          重试
        </Button>
      </AlertDescription>
    </Alert>
  );
}

export function DatasourcesPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const endpointId = searchParams.get("endpoint");
  const list = useUrlListState({ filterKeys: ["source"] });

  const [editing, setEditing] = useState<AdminDatasourceItem | null>(null);
  const [toggleTarget, setToggleTarget] = useState<AdminDatasourceItem | null>(null);
  const [toggleError, setToggleError] = useState<string | null>(null);
  const [actionResult, setActionResult] = useState<ActionOutcome | null>(null);

  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data, "datasource:endpoint:write");
  const canRun = can(me.data, "datasource:task:run");

  // 编辑/确认期间暂停轮询，避免后台刷新把正在编辑的数据顶掉（设计文档 §5.2）。
  const paused = editing !== null || toggleTarget !== null;
  const endpoints = useLiveQuery<AdminDatasourceList>({
    queryKey: qk.datasources.list(),
    queryFn: listAdminDatasources,
    paused,
  });
  const scheduler = useLiveQuery<AdminDatasourceHealthBoard>({
    queryKey: qk.datasources.health(),
    queryFn: getAdminDatasourceHealth,
    paused,
  });

  const setEndpointParam = (id: string | null) => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (id) next.set("endpoint", id);
        else next.delete("endpoint");
        return next;
      },
      { replace: true },
    );
  };

  const refresh = () => {
    void endpoints.refetch();
    void scheduler.refetch();
  };

  const items = useMemo(() => endpoints.data?.items ?? [], [endpoints.data]);
  const sources = useMemo(
    () => sourceOptions(endpoints.data),
    [endpoints.data],
  );
  const counts = useMemo(() => endpointCounts(items), [items]);
  const sourceFilter = list.filters.source;
  const visible = useMemo(() => {
    const bySource = sourceFilter
      ? items.filter((item) => item.source === sourceFilter)
      : items;
    return filterDatasourceItems(bySource, list.keyword);
  }, [items, sourceFilter, list.keyword]);

  const detailItem = useMemo(
    () => (endpointId ? items.find((item) => item.id === endpointId) ?? null : null),
    [items, endpointId],
  );

  const running = scheduler.data?.scheduler?.running ?? [];
  const baseline = endpoints.data?.health_baseline ?? "";

  const probe = useAdminMutation<AdminDatasourceProbeResult, AdminDatasourceItem>({
    mutationFn: (item) => probeAdminDatasource(item.id),
    invalidates: (_vars, data) =>
      adminInvalidationKeys("datasources.probeEndpoint", { datasourceId: data.id }),
    toastOnError: false,
    onSuccess: (data, item) => {
      setActionResult({
        kind: "probe",
        title: `${item.description} 探活`,
        ok: data.ok,
        elapsedLabel: "延迟",
        elapsed: formatMilliseconds(data.latency_ms),
        detail: data.ok ? (data.sample ?? "连通") : (data.error ?? "失败"),
      });
    },
    onError: (error, item) => {
      setActionResult({
        kind: "probe",
        title: `${item.description} 探活`,
        ok: false,
        elapsedLabel: "延迟",
        elapsed: "—",
        detail: adminErrorMessage(error),
        requestId: asyncErrorRequestId(error),
      });
    },
  });

  const run = useAdminMutation<AdminDatasourceRunResult, AdminDatasourceItem>({
    mutationFn: (item) => runAdminDatasource(item.id),
    invalidates: (_vars, data) =>
      adminInvalidationKeys("datasources.runEndpoint", { datasourceId: data.id }),
    toastOnError: false,
    onSuccess: (data, item) => {
      setActionResult({
        kind: "run",
        title: `${item.description} 手动采集 · ${data.job}`,
        ok: data.ok,
        elapsedLabel: "耗时",
        elapsed: formatMilliseconds(data.duration_ms),
        detail: data.ok ? formatResult(data.result) : (data.error ?? "失败"),
      });
    },
    onError: (error, item) => {
      setActionResult({
        kind: "run",
        title: `${item.description} 手动采集`,
        ok: false,
        elapsedLabel: "耗时",
        elapsed: "—",
        detail: adminErrorMessage(error),
        requestId: asyncErrorRequestId(error),
      });
    },
  });

  const toggle = useAdminMutation<
    AdminDatasourceItem & { changed?: string[] },
    AdminDatasourceItem
  >({
    mutationFn: (item) =>
      updateAdminDatasource(item.id, planDatasourceToggle(item).request),
    invalidates: (item) =>
      adminInvalidationKeys("datasources.updateEndpoint", { datasourceId: item.id }),
    successToast: (item) => planDatasourceToggle(item).successToast,
    toastOnError: false,
    onSuccess: () => {
      setToggleTarget(null);
      setToggleError(null);
    },
    onError: (error, item) => {
      const plan = planDatasourceToggle(item);
      setToggleError(`${plan.failurePrefix}：${adminErrorMessage(error)}`);
    },
  });

  const togglePlan = toggleTarget ? planDatasourceToggle(toggleTarget) : null;

  const columns: DataTableColumn<AdminDatasourceItem>[] = [
    {
      id: "endpoint",
      header: "端点",
      cell: (item) => {
        const enabled = item.effective.enabled !== false;
        const defaultEnabled = Boolean(item.defaults.enabled);
        return (
          <div className="max-w-[300px] min-w-[200px]">
            <div className="truncate text-sm font-medium">{item.description}</div>
            <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
              <span className="max-w-[160px] truncate font-mono text-[11px] text-muted-foreground">
                {item.id}
              </span>
              <Badge variant="outline" className="text-[10px] font-normal">
                {item.source_label}
              </Badge>
              <StatusBadge tone={enabled ? "success" : "warning"}>
                {enabled ? "已启用" : "已暂停"}
              </StatusBadge>
              <span className="text-[10px] text-muted-foreground">
                默认{defaultEnabled ? "开" : "关"}
              </span>
              {endpointId === item.id ? (
                <Badge variant="secondary" className="text-[10px] font-normal">
                  详情已打开
                </Badge>
              ) : null}
            </div>
          </div>
        );
      },
    },
    {
      id: "module",
      header: "功能模块",
      hideOnMobile: true,
      cell: (item) => (
        <div className="max-w-[180px]">
          <div className="truncate text-sm text-muted-foreground">{item.kind}</div>
          {item.note ? (
            <p className="mt-0.5 line-clamp-2 max-w-[220px] text-[11px] text-muted-foreground">
              {item.note}
            </p>
          ) : null}
        </div>
      ),
    },
    {
      id: "at",
      header: "时点",
      cell: (item) => (
        <div className="max-w-[180px]">
          <div className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
            {item.weekly
              ? `每周 ${item.at ?? ""}`
              : (item.at ?? item.schedule_label)}
          </div>
          <div className="truncate font-mono text-[11px] text-muted-foreground">
            {item.job_names.join(" · ") || "—"}
          </div>
        </div>
      ),
    },
    {
      id: "interval",
      header: "间隔",
      align: "right",
      hideOnMobile: true,
      cell: (item) => (
        <span className="whitespace-nowrap text-xs tabular-nums">
          {item.schedule === "interval"
            ? formatSeconds(item.effective.interval_seconds)
            : "—"}
        </span>
      ),
    },
    {
      id: "timeout",
      header: "超时/重试",
      align: "right",
      hideOnMobile: true,
      cell: (item) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {formatMilliseconds(item.effective.timeout_ms)} /{" "}
          {formatCount(item.effective.max_retries)}
        </span>
      ),
    },
    {
      id: "chain",
      header: "降级链",
      hideOnMobile: true,
      cell: (item) => (
        <div className="max-w-[150px] truncate text-xs text-muted-foreground">
          {chainText(item)}
        </div>
      ),
    },
    {
      id: "health",
      header: "最近一次",
      cell: (item) => {
        const health = item.health;
        const tooltip = [
          `任务 ${health.job ?? (item.job_names.join(" · ") || "—")}`,
          `开始 ${formatStamp(health.started_at)}`,
          `结束 ${formatStamp(health.finished_at)}`,
          `最近成功 ${
            health.last_success_at ? formatStamp(health.last_success_at) : "还没有成功记录"
          }`,
          health.error ? `错误 ${health.error}` : "",
        ]
          .filter(Boolean)
          .join(" · ");
        return (
          <div className="max-w-[250px] space-y-0.5 text-xs">
            <div className="flex items-center gap-1.5">
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    tabIndex={0}
                    className="inline-flex items-center gap-1.5 rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <StatusBadge tone={healthTone(health.state)}>
                      {healthLabel(health.state)}
                    </StatusBadge>
                    <span className="whitespace-nowrap tabular-nums text-muted-foreground">
                      {formatMilliseconds(health.duration_ms)}
                    </span>
                  </span>
                </TooltipTrigger>
                <TooltipContent>{tooltip}</TooltipContent>
              </Tooltip>
            </div>
            <div className="truncate text-[11px] text-muted-foreground">
              {health.last_success_at
                ? `成功于 ${formatBeijingTime(health.last_success_at, { date: true })}`
                : "还没有成功记录"}
            </div>
            {health.error ? (
              <div className="line-clamp-2 text-[11px] text-destructive">
                {health.error}
              </div>
            ) : null}
          </div>
        );
      },
    },
  ];

  const rowActions = (item: AdminDatasourceItem) => {
    const enabled = item.effective.enabled !== false;
    return (
      <div className="flex items-center justify-end gap-1">
        {canRun ? (
          <>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-7"
                  disabled={probe.isPending}
                  aria-label="探活"
                  onClick={() => probe.mutate(item)}
                >
                  <Wifi className="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>探活：调一次上游，不写库</TooltipContent>
            </Tooltip>
            {item.job_names.length > 0 ? (
              <Tooltip>
                <TooltipTrigger asChild>
                  <Button
                    type="button"
                    size="icon"
                    variant="ghost"
                    className="size-7"
                    disabled={run.isPending}
                    aria-label="触发采集"
                    onClick={() => run.mutate(item)}
                  >
                    <Zap className="size-4" aria-hidden="true" />
                  </Button>
                </TooltipTrigger>
                <TooltipContent>触发一次采集</TooltipContent>
              </Tooltip>
            ) : null}
          </>
        ) : null}
        {canWrite ? (
          <>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-7"
                  disabled={toggle.isPending}
                  aria-label={enabled ? "暂停" : "恢复"}
                  onClick={() => {
                    setToggleError(null);
                    setToggleTarget(item);
                  }}
                >
                  {enabled ? (
                    <Pause className="size-4" aria-hidden="true" />
                  ) : (
                    <Play className="size-4" aria-hidden="true" />
                  )}
                </Button>
              </TooltipTrigger>
              <TooltipContent>{enabled ? "暂停端点" : "恢复端点"}</TooltipContent>
            </Tooltip>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-7"
                  aria-label="编辑"
                  onClick={() => setEditing(item)}
                >
                  <Pencil className="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent>编辑参数</TooltipContent>
            </Tooltip>
          </>
        ) : null}
      </div>
    );
  };

  const trimmedKeyword = list.keyword.trim();
  const emptyMessage = trimmedKeyword
    ? `没有匹配「${trimmedKeyword}」的采集端点`
    : sourceFilter
      ? "该数据源下没有采集端点"
      : "暂无采集端点";
  const emptyOnClear = trimmedKeyword
    ? () => list.setKeyword("")
    : sourceFilter
      ? () => list.setFilter("source", undefined)
      : undefined;
  const emptyActionLabel = trimmedKeyword
    ? "清除搜索"
    : sourceFilter
      ? "查看全部数据源"
      : undefined;

  const endpointsLoading = endpoints.isLoading && !endpoints.data;
  const endpointsError =
    endpoints.isError && !endpoints.data ? endpoints.error : undefined;
  const schedulerErrorBanner =
    scheduler.isError && !scheduler.data ? scheduler.error : undefined;

  return (
    <TooltipProvider delayDuration={200}>
      <div className="space-y-4">
        <PageHeader
          title="数据接口"
          purpose={
            <>
              采集端点开关、频率与健康；默认关闭的端点（如竞价过程帧 auction_process，仅
              09:15–09:25 运行）在此打开即时生效、无需重启。改动留痕可在{" "}
              <Link
                to={v2Path("config")}
                className="font-medium text-foreground underline-offset-2 hover:underline"
              >
                配置中心
              </Link>{" "}
              回滚。
            </>
          }
          badges={
            running.length > 0 ? (
              <StatusBadge tone="running">
                运行中 {running.join(" · ")}
              </StatusBadge>
            ) : null
          }
          lastUpdated={
            <LastUpdated
              dataUpdatedAt={Math.max(
                endpoints.lastUpdatedAt,
                scheduler.lastUpdatedAt,
              )}
              isFetching={endpoints.isFetching || scheduler.isFetching}
              onRefresh={refresh}
            />
          }
        />

        <SourceRoutingCard canWrite={canWrite} />

        {actionResult ? (
          <Alert
            data-slot="datasource-action-result"
            variant={actionResult.ok ? "default" : "destructive"}
          >
            <Button
              type="button"
              size="icon"
              variant="ghost"
              className="absolute right-2 top-2 size-7"
              aria-label="关闭操作结果"
              onClick={() => setActionResult(null)}
            >
              <X className="size-3.5" aria-hidden="true" />
            </Button>
            <AlertTitle className="flex flex-wrap items-center gap-2 pr-8">
              <StatusBadge tone={actionResult.ok ? "success" : "danger"}>
                {actionResult.ok ? "成功" : "失败"}
              </StatusBadge>
              <span>{actionResult.title}</span>
            </AlertTitle>
            <AlertDescription className="mt-2 space-y-1">
              <KeyValueList
                items={[
                  {
                    label: actionResult.elapsedLabel,
                    value: actionResult.elapsed,
                    mono: true,
                  },
                ]}
              />
              <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-md border bg-muted/40 p-2 text-xs">
                {actionResult.detail}
              </pre>
              {actionResult.requestId ? (
                <p className="font-mono text-xs">
                  请求 ID：{actionResult.requestId}
                </p>
              ) : null}
              <p className="text-xs">
                <Link
                  to={v2Path("audit")}
                  className="text-primary underline-offset-2 hover:underline"
                >
                  查看审计记录
                </Link>
              </p>
            </AlertDescription>
          </Alert>
        ) : null}

        <Card>
          <CardHeaderRow>
            <CardTitle as="h2" className="text-sm">
              采集端点
            </CardTitle>
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs tabular-nums text-muted-foreground">
                共 {visible.length} 条
              </span>
              <Tooltip>
                <TooltipTrigger asChild>
                  <span
                    tabIndex={0}
                    className="inline-flex rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <Badge variant="outline" className="text-[10px] font-normal">
                      健康·基础版
                    </Badge>
                  </span>
                </TooltipTrigger>
                <TooltipContent>
                  健康基线：{baseline || "—"}
                </TooltipContent>
              </Tooltip>
            </div>
          </CardHeaderRow>
          <CardContent className="space-y-3">
            {schedulerErrorBanner ? (
              <Alert data-slot="datasources-scheduler-error">
                <AlertTitle>健康数据加载失败</AlertTitle>
                <AlertDescription className="mt-1 flex flex-wrap items-center gap-2">
                  <span>{adminErrorMessage(schedulerErrorBanner)}</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    onClick={() => void scheduler.refetch()}
                  >
                    重试
                  </Button>
                </AlertDescription>
              </Alert>
            ) : null}
            {endpoints.isError && endpoints.data ? (
              <StaleNotice
                label="采集端点"
                error={endpoints.error}
                onRetry={refresh}
              />
            ) : null}
            {scheduler.isError && scheduler.data ? (
              <StaleNotice
                label="健康快照"
                error={scheduler.error}
                onRetry={refresh}
              />
            ) : null}

            <FilterBar
              keyword={list.keyword}
              onKeywordChange={list.setKeyword}
              keywordPlaceholder="搜索端点 id / 名称（如 auction_process）"
              searchLabel="搜索数据接口"
              active={list.hasActiveFilters}
              onReset={list.reset}
              resetLabel="重置"
            >
              <Select
                aria-label="按数据源筛选"
                value={sourceFilter ?? ""}
                onChange={(event) =>
                  list.setFilter("source", event.target.value || undefined)
                }
                className="h-8 w-[180px] text-xs"
              >
                <option value="">全部数据源（{items.length}）</option>
                {sources.map((source) => (
                  <option key={source.id} value={source.id}>
                    {source.label}（{counts[source.id] ?? 0}）
                  </option>
                ))}
              </Select>
            </FilterBar>

            <DataTable
              columns={columns}
              rows={visible}
              rowKey={(item) => item.id}
              isLoading={endpointsLoading}
              error={endpointsError}
              empty={{
                message: emptyMessage,
                actionLabel: emptyActionLabel,
                onClear: emptyOnClear,
              }}
              onRowClick={(item) => setEndpointParam(item.id)}
              getRowAriaLabel={(item) => `查看端点详情 ${item.description}（${item.id}）`}
              rowActions={rowActions}
              actionsHeader="操作"
              mobileLayout="cards"
              caption="采集端点列表"
              unit="个"
              onRetry={refresh}
            />
          </CardContent>
        </Card>

        <EndpointDetailSheet
          open={Boolean(endpointId)}
          onOpenChange={(open) => {
            if (!open) setEndpointParam(null);
          }}
          endpointId={endpointId}
          item={detailItem}
          isLoading={endpointsLoading}
        />

        <EndpointEditSheet
          open={editing !== null}
          item={editing}
          onOpenChange={(open) => {
            if (!open) setEditing(null);
          }}
        />

        <ConfirmDialog
          open={toggleTarget !== null}
          onOpenChange={(open) => {
            if (toggle.isPending) return;
            if (!open) {
              setToggleTarget(null);
              setToggleError(null);
            }
          }}
          title={togglePlan?.title ?? "确认切换端点状态"}
          impact={
            togglePlan ? (
              <div className="space-y-2">
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge
                    tone={togglePlan.enabling ? "warning" : "success"}
                  >
                    {togglePlan.currentLabel}
                  </StatusBadge>
                  <span aria-hidden="true">→</span>
                  <StatusBadge
                    tone={togglePlan.enabling ? "success" : "warning"}
                  >
                    {togglePlan.nextLabel}
                  </StatusBadge>
                  <Badge variant="outline" className="text-[10px] font-normal">
                    {togglePlan.defaultLabel}
                  </Badge>
                </div>
                <p>{togglePlan.consequence}</p>
              </div>
            ) : null
          }
          confirmLabel={togglePlan?.confirmLabel ?? "确认"}
          pendingLabel="处理中…"
          isPending={toggle.isPending}
          error={toggleError}
          onConfirm={() => {
            if (!toggleTarget) return;
            setToggleError(null);
            toggle.mutate(toggleTarget);
          }}
        />
      </div>
    </TooltipProvider>
  );
}

export default DatasourcesPage;
