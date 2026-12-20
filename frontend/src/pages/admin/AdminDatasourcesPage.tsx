import { SourceRoutingCard } from "@/pages/admin/source-routing-card";
import { DatasourceToggleDialog } from "@/components/admin/datasource-toggle-dialog";
import { LiveRefreshStatus, liveRefreshOptions } from "@/components/admin/live-refresh";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useSearchParams } from "react-router";
import { Pause, Pencil, Play, RefreshCw, Wifi, Zap } from "lucide-react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { SearchInput } from "@/components/ui/search-input";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  adminMeQueryOptions,
  getAdminDatasourceHealth,
  listAdminDatasources,
  probeAdminDatasource,
  runAdminDatasource,
  updateAdminDatasource,
  type AdminDatasourceItem,
  type AdminDatasourceList,
  type DatasourceParam,
} from "@/lib/admin-api";
import { filterDatasourceItems } from "@/lib/admin-catalog";
import { planDatasourceToggle } from "@/lib/datasource-toggle";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

const SOURCE_TONE: Record<string, string> = {
  eastmoney: "东财",
  tencent: "腾讯",
  sina: "新浪",
  ths: "同花顺",
  cls: "财联社",
  wscn: "见闻",
};

const PARAM_LABELS: Record<DatasourceParam, string> = {
  enabled: "启用",
  interval_seconds: "间隔（秒）",
  at: "时点",
  timeout_ms: "超时（毫秒）",
  max_retries: "重试次数",
  degradation: "降级链",
};

const HEALTH_LABEL: Record<string, string> = {
  ok: "成功",
  error: "失败",
  running: "运行中",
  never: "未运行",
  on_demand: "按需调用",
  unavailable: "未知",
};

function healthVariant(state: string) {
  if (state === "ok") return "secondary" as const;
  if (state === "error") return "destructive" as const;
  return "outline" as const;
}

function formatSeconds(value: unknown): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds <= 0) return "—";
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Number((seconds / 60).toFixed(seconds % 60 ? 1 : 0))}min`;
  return `${Number((seconds / 3600).toFixed(1))}h`;
}

/** 毫秒展示：null / undefined / 非数一律「—」，别把 undefined 算成 NaNms。 */
function formatMilliseconds(value: unknown): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  return `${Math.round(value)}ms`;
}

/** 计数值展示：非数一律「—」，与毫秒列同一口径。 */
function formatCount(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  const count = Number(value);
  return Number.isFinite(count) ? String(count) : "—";
}

/** ISO 时间戳 → 北京时间 `YYYY-MM-DD HH:MM:SS`，供端点详情展示完整时点。 */
function formatStamp(iso: string | null | undefined): string {
  return formatBeijingTime(iso, { date: true, seconds: true });
}

/** 端点参数值展示：布尔/间隔/超时/降级链各自可读，缺值不冒充 0。 */
function formatParamValue(param: string, value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (param === "degradation") {
    const chain = Array.isArray(value) ? value : [];
    return chain.length === 0
      ? "—"
      : chain.map((code) => sourceName(String(code))).join("→");
  }
  if (typeof value === "boolean") return value ? "开" : "关";
  if (param === "interval_seconds") return formatSeconds(value);
  if (param === "timeout_ms") return formatMilliseconds(value);
  return String(value);
}

/** 端点参数全集：生效值 / 默认值任一出现的键都列出来。 */
function paramKeys(item: AdminDatasourceItem): string[] {
  return Array.from(
    new Set([...Object.keys(item.defaults), ...Object.keys(item.effective)])
  );
}

function sourceName(code: string): string {
  return SOURCE_TONE[code] ?? code;
}

function chainText(item: AdminDatasourceItem): string {
  const chain = (item.effective.degradation ?? []) as string[];
  if (chain.length === 0) return item.note ?? "无备用源";
  return [item.source, ...chain].map((code) => sourceName(code)).join("→");
}

function formatResult(value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

type ProbeResult = {
  title: string;
  ok: boolean;
  latency: number | null;
  elapsedLabel: string;
  detail: string;
};

type Draft = {
  enabled: boolean;
  interval_seconds: number;
  at: string;
  timeout_ms: number;
  max_retries: number;
  degradation: string[];
};

function draftOf(item: AdminDatasourceItem): Draft {
  return {
    enabled: Boolean(item.effective.enabled),
    interval_seconds: Number(item.effective.interval_seconds ?? 0),
    at: String(item.effective.at ?? ""),
    timeout_ms: Number(item.effective.timeout_ms ?? 0),
    max_retries: Number(item.effective.max_retries ?? 0),
    degradation: [...((item.effective.degradation ?? []) as string[])],
  };
}

/** 详情弹窗的一行「字段 / 值」。 */
function Field({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div className="grid grid-cols-[6rem_1fr] items-start gap-2">
      <span className="text-xs text-muted-foreground">{label}</span>
      <div className="min-w-0 break-all text-sm">{value}</div>
    </div>
  );
}

export function AdminDatasourcesPage() {
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const q = searchParams.get("q") ?? "";
  const focus = searchParams.get("focus") ?? "";
  const [source, setSource] = useState("");

  const updateQuery = (next: string) => {
    const params = new URLSearchParams(searchParams);
    if (next) params.set("q", next);
    else params.delete("q");
    params.delete("focus");
    setSearchParams(params, { replace: true });
  };

  const [editing, setEditing] = useState<AdminDatasourceItem | null>(null);
  // 详情只存 id，内容从最新列表里取，自动轮询后弹窗里的健康数据跟着刷新
  const [detailId, setDetailId] = useState<string | null>(null);
  const [toggleTarget, setToggleTarget] = useState<AdminDatasourceItem | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [draftReason, setDraftReason] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [result, setResult] = useState<ProbeResult | null>(null);

  const me = useQuery(adminMeQueryOptions);
  const can = (permission: string) =>
    Boolean(
      me.data &&
        (me.data.permissions.includes("*") ||
          me.data.permissions.includes(permission))
    );
  const canWrite = can("datasource:endpoint:write");
  const canRun = can("datasource:task:run");

  const endpoints = useQuery({
    queryKey: ["admin", "datasources"],
    queryFn: listAdminDatasources,
    // 可见时轮询保持开关/健康列为最新；隐藏暂停，切回立即重取
    ...liveRefreshOptions(),
  });
  const scheduler = useQuery({
    queryKey: ["admin", "datasources", "health"],
    queryFn: getAdminDatasourceHealth,
    ...liveRefreshOptions(),
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "datasources"] });
    void queryClient.invalidateQueries({
      queryKey: ["admin", "datasources", "health"],
    });
  };

  const save = useMutation({
    mutationFn: () => {
      if (!editing || !draft) throw new Error("还没有打开端点");
      const before = editing.effective;
      const params: Record<string, unknown> = {};
      const old: Record<string, unknown> = {};
      for (const param of editing.editable) {
        const next = draft[param as keyof Draft];
        const prev = before[param];
        if (JSON.stringify(next) === JSON.stringify(prev)) continue;
        params[param] = next;
        old[param] = editing.stored[param] ?? null;
      }
      if (Object.keys(params).length === 0) throw new Error("没有改动");
      return updateAdminDatasource(editing.id, {
        params,
        old,
        reason: draftReason.trim() || undefined,
      });
    },
    onSuccess: () => {
      setConfirming(false);
      setEditing(null);
      setDraft(null);
      setDraftReason("");
      invalidate();
    },
  });

  const toggleEnabled = useMutation({
    mutationFn: (item: AdminDatasourceItem) => {
      const { request } = planDatasourceToggle(item);
      return updateAdminDatasource(item.id, request);
    },
    onSuccess: (updated, item) => {
      const plan = planDatasourceToggle(item);
      setToggleTarget(null);
      // 立即回显：先用返回值替换该行，再 invalidate 与健康/调度器对账
      queryClient.setQueryData<AdminDatasourceList>(["admin", "datasources"], (prev) =>
        prev
          ? {
              ...prev,
              items: prev.items.map((row) =>
                row.id === updated.id
                  ? {
                      ...row,
                      stored: updated.stored,
                      effective: updated.effective,
                      defaults: updated.defaults,
                      health: updated.health,
                      note: updated.note,
                    }
                  : row
              ),
            }
          : prev
      );
      toast.success(plan.successToast);
      invalidate();
    },
  });

  const probe = useMutation({
    mutationFn: (item: AdminDatasourceItem) => probeAdminDatasource(item.id),
    onSuccess: (data, item) => {
      setResult({
        title: `${item.description} 探活`,
        ok: data.ok,
        latency: data.latency_ms,
        elapsedLabel: "延迟",
        detail: data.ok ? (data.sample ?? "连通") : (data.error ?? "失败"),
      });
    },
    onError: (error, item) => {
      setResult({
        title: `${item.description} 探活`,
        ok: false,
        latency: null,
        elapsedLabel: "延迟",
        detail: (error as Error).message,
      });
      invalidate();
    },
  });

  const run = useMutation({
    mutationFn: (item: AdminDatasourceItem) => runAdminDatasource(item.id),
    onSuccess: (data, item) => {
      setResult({
        title: `${item.description} 手动采集 · ${data.job}`,
        ok: data.ok,
        latency: data.duration_ms,
        elapsedLabel: "耗时",
        detail: data.ok
          ? formatResult(data.result)
          : (data.error ?? "失败"),
      });
      invalidate();
    },
    onError: (error, item) => {
      setResult({
        title: `${item.description} 手动采集`,
        ok: false,
        latency: null,
        elapsedLabel: "耗时",
        detail: (error as Error).message,
      });
      invalidate();
    },
  });

  const items = endpoints.data?.items ?? [];
  const visible = useMemo(() => {
    const bySource = source
      ? items.filter((item) => item.source === source)
      : items;
    return filterDatasourceItems(bySource, q);
  }, [items, source, q]);
  const detail = items.find((item) => item.id === detailId) ?? null;
  const sources = endpoints.data?.sources ?? [];
  const running = scheduler.data?.scheduler?.running ?? [];
  const baseline = endpoints.data?.health_baseline ?? "";

  const focusRowRef = useRef<HTMLTableRowElement | null>(null);
  useEffect(() => {
    if (!focus) return;
    focusRowRef.current?.scrollIntoView?.({ block: "center" });
  }, [focus, visible.length]);

  const changes = useMemo(() => {
    if (!editing || !draft) return [];
    return editing.editable
      .filter(
        (param) =>
          JSON.stringify(draft[param as keyof Draft]) !==
          JSON.stringify(editing.effective[param])
      )
      .map((param) => ({
        param: param as DatasourceParam,
        from: editing.effective[param],
        to: draft[param as keyof Draft],
      }));
  }, [editing, draft]);

  if (me.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="数据接口" />
        <ErrorState message={me.error?.message} onRetry={() => void me.refetch()} />
      </div>
    );
  if (scheduler.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="数据接口" />
        <ErrorState
          message={scheduler.error?.message}
          onRetry={() => void scheduler.refetch()}
        />
      </div>
    );
  const intervalLimit = editing?.limits.interval_seconds;
  const intervalInvalid =
    draft !== null &&
    intervalLimit?.min !== undefined &&
    draft.interval_seconds < intervalLimit.min;
  const timeoutLimit = editing?.limits.timeout_ms;
  const timeoutInvalid =
    draft !== null &&
    ((timeoutLimit?.min !== undefined && draft.timeout_ms < timeoutLimit.min) ||
      (timeoutLimit?.max !== undefined && draft.timeout_ms > timeoutLimit.max));
  const atLimit = editing?.limits.at;
  const atInvalid =
    draft !== null &&
    editing?.editable.includes("at") === true &&
    (!draft.at ||
      (atLimit?.min !== undefined && draft.at < atLimit.min) ||
      (atLimit?.max !== undefined && draft.at > atLimit.max));

  const openEdit = (item: AdminDatasourceItem) => {
    setEditing(item);
    setDraft(draftOf(item));
    setDraftReason("");
    setConfirming(false);
  };

  const toggleChain = (code: string) => {
    if (!draft || !editing) return;
    const options = editing.limits.degradation?.options ?? [];
    const next = draft.degradation.includes(code)
      ? draft.degradation.filter((entry) => entry !== code)
      : [...draft.degradation, code];
    // 降级链的顺序按数据源固定顺序走，勾选只决定「在不在链上」
    setDraft({
      ...draft,
      degradation: options.filter((option) => next.includes(option)),
    });
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title="数据接口"
        description={
          <p className="text-xs text-muted-foreground">
            采集端点开关、频率与健康；默认关闭的端点（如竞价过程帧 auction_process，仅 09:15–09:25 运行）在此打开即时生效、无需重启。改动留痕可在{" "}
            <Link
              to="/admin/config"
              className="font-medium text-foreground underline-offset-2 hover:underline"
            >
              配置中心
            </Link>{" "}
            回滚。
          </p>
        }
      />
      <SourceRoutingCard canWrite={canWrite} />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1">
          <Button
            size="sm"
            variant={source === "" ? "secondary" : "ghost"}
            onClick={() => setSource("")}
          >
            全部
            <span className="ml-1.5 text-xs text-muted-foreground tabular-nums">
              {items.length}
            </span>
          </Button>
          {sources.map((item) => (
            <Button
              key={item.id}
              size="sm"
              variant={source === item.id ? "secondary" : "ghost"}
              onClick={() => setSource(item.id)}
            >
              {item.label}
              <span className="ml-1.5 text-xs text-muted-foreground tabular-nums">
                {items.filter((row) => row.source === item.id).length}
              </span>
            </Button>
          ))}
        </div>
        <div className="flex flex-wrap items-center justify-end gap-2">
          <SearchInput
            value={q}
            onChange={(event) => updateQuery(event.target.value)}
            onClear={() => updateQuery("")}
            placeholder="搜索端点 id / 名称（如 auction_process）"
            aria-label="搜索数据接口"
            className="w-52 sm:w-64"
          />
          {running.length > 0 ? (
            <Badge variant="outline" className="font-normal">
              运行中 {running.join(" · ")}
            </Badge>
          ) : null}
          <LiveRefreshStatus
            updatedAt={Math.max(
              endpoints.dataUpdatedAt ?? 0,
              scheduler.dataUpdatedAt ?? 0
            )}
            isFetching={endpoints.isFetching || scheduler.isFetching}
            isError={Boolean(endpoints.error || scheduler.error)}
          />
          <Button
            size="sm"
            variant="outline"
            disabled={endpoints.isFetching}
            onClick={() => {
              void endpoints.refetch();
              void scheduler.refetch();
            }}
          >
            <RefreshCw />
            刷新
          </Button>
        </div>
      </div>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">采集端点</CardTitle>
          <Badge
            variant="outline"
            className="text-[10px] font-normal"
            title={baseline}
          >
            健康·基础版
          </Badge>
        </CardHeaderRow>
        <CardContent><div className="-mx-4 -mb-4">
          {endpoints.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-56 w-full" />
            </div>
          ) : endpoints.isError ? (<ErrorState message={endpoints.error.message} onRetry={() => void endpoints.refetch()} />) : visible.length === 0 ? (
            <EmptyState
              message={
                q.trim()
                  ? `没有匹配「${q.trim()}」的采集端点`
                  : source
                    ? "该数据源下没有采集端点"
                    : "暂无采集端点"
              }
              onClear={
                q
                  ? () => updateQuery("")
                  : source
                    ? () => setSource("")
                    : undefined
              }
              actionLabel={q ? "清除搜索" : "查看全部数据源"}
            />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>端点</TableHead>
                  <TableHead>功能模块</TableHead>
                  <TableHead>时点</TableHead>
                  <TableHead className="text-right tabular-nums">间隔</TableHead>
                  <TableHead className="text-right tabular-nums">超时/重试</TableHead>
                  <TableHead>降级链</TableHead>
                  <TableHead>最近一次</TableHead>
                  <TableHead className="sticky right-0 border-l bg-card text-right tabular-nums">
                    操作
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {visible.map((item) => {
                  const enabled = Boolean(item.effective.enabled);
                  const defaultEnabled = Boolean(item.defaults.enabled);
                  const focused =
                    focus === item.id ||
                    (!focus && q.trim() !== "" && visible.length === 1);
                  const health = item.health;
                  return (
                    <TableRow
                      key={item.id}
                      ref={focused ? focusRowRef : undefined}
                      className={cn(
                        "group cursor-pointer focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-inset focus-visible:ring-ring",
                        enabled || focused ? "" : "opacity-60",
                        focused && "bg-accent/60 ring-2 ring-inset ring-primary"
                      )}
                      tabIndex={0}
                      onClick={() => setDetailId(item.id)}
                      onKeyDown={(event) => {
                        if (event.key !== "Enter" && event.key !== " ") return;
                        event.preventDefault();
                        setDetailId(item.id);
                      }}
                    >
                      <TableCell className="align-top">
                        <div
                          className="max-w-[280px] truncate text-sm"
                          title={item.description}
                        >
                          {item.description}
                        </div>
                        <div className="mt-0.5 flex flex-wrap items-center gap-1.5">
                          <span
                            className="max-w-[160px] truncate font-mono text-[11px] text-muted-foreground"
                            title={item.id}
                          >
                            {item.id}
                          </span>
                          <Badge
                            variant="outline"
                            className="text-[10px] font-normal"
                          >
                            {item.source_label}
                          </Badge>
                          <Badge
                            variant={enabled ? "secondary" : "outline"}
                            className="text-[10px] font-normal"
                          >
                            {enabled ? "已启用" : "已暂停"}
                          </Badge>
                          <span
                            className="text-[10px] text-muted-foreground"
                            title={`默认值：${
                              defaultEnabled ? "开启" : "关闭"
                            }（未覆盖时生效）`}
                          >
                            {defaultEnabled ? "默认开" : "默认关"}
                          </span>
                          {focused ? (
                            <Badge
                              variant="secondary"
                              className="text-[10px] font-normal"
                            >
                              已定位
                            </Badge>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell className="align-top text-sm text-muted-foreground">
                        <div
                          className="max-w-[160px] truncate"
                          title={item.kind}
                        >
                          {item.kind}
                        </div>
                        {item.note ? (
                          <p
                            className="mt-0.5 line-clamp-2 max-w-[220px] text-[11px]"
                            title={item.note}
                          >
                            {item.note}
                          </p>
                        ) : null}
                      </TableCell>
                      <TableCell className="align-top text-xs text-muted-foreground">
                        <div className="whitespace-nowrap tabular-nums">
                          {item.weekly
                            ? `每周 ${item.at ?? ""}`
                            : (item.at ?? item.schedule_label)}
                        </div>
                        <div
                          className="max-w-[180px] truncate font-mono text-[11px]"
                          title={item.job_names.join(" · ")}
                        >
                          {item.job_names.join(" · ") || "—"}
                        </div>
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-right align-top text-xs tabular-nums">
                        {item.schedule === "interval"
                          ? formatSeconds(item.effective.interval_seconds)
                          : "—"}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-right align-top text-xs tabular-nums text-muted-foreground">
                        {formatMilliseconds(item.effective.timeout_ms)} /{" "}
                        {formatCount(item.effective.max_retries)}
                      </TableCell>
                      <TableCell className="align-top text-xs text-muted-foreground">
                        <div
                          className="max-w-[140px] truncate"
                          title={chainText(item)}
                        >
                          {chainText(item)}
                        </div>
                      </TableCell>
                      <TableCell className="align-top text-xs">
                        <div className="max-w-[240px] space-y-0.5">
                          <div className="flex items-center gap-1.5">
                            <Badge
                              variant={healthVariant(health.state)}
                              className="text-[10px] font-normal"
                            >
                              {HEALTH_LABEL[health.state] ?? health.state}
                            </Badge>
                            <span className="whitespace-nowrap tabular-nums text-muted-foreground">
                              {formatMilliseconds(health.duration_ms)}
                            </span>
                          </div>
                          <div className="truncate text-[11px] text-muted-foreground">
                            {health.last_success_at
                              ? `成功于 ${formatBeijingTime(
                                  health.last_success_at,
                                  { date: true }
                                )}`
                              : "还没有成功记录"}
                          </div>
                          {health.error ? (
                            <div
                              className="mt-0.5 truncate text-[11px] text-destructive"
                              title={health.error}
                            >
                              {health.error}
                            </div>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell
                        className="sticky right-0 border-l bg-card text-right tabular-nums align-top group-hover:bg-muted/50"
                        onClick={(event) => event.stopPropagation()}
                      >
                        <div className="flex items-center justify-end gap-1">
                          {canRun ? (
                            <>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7"
                                disabled={probe.isPending}
                                title="探活：调一次上游，不写库"
                                aria-label="探活"
                                onClick={() => probe.mutate(item)}
                              >
                                <Wifi className="h-4 w-4" />
                              </Button>
                              {item.job_names.length > 0 ? (
                                <Button
                                  size="icon"
                                  variant="ghost"
                                  className="h-7 w-7"
                                  disabled={run.isPending}
                                  title="触发一次采集"
                                  aria-label="触发采集"
                                  onClick={() => run.mutate(item)}
                                >
                                  <Zap className="h-4 w-4" />
                                </Button>
                              ) : null}
                            </>
                          ) : null}
                          {canWrite ? (
                            <>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7"
                                disabled={toggleEnabled.isPending}
                                title={enabled ? "暂停端点" : "恢复端点"}
                                aria-label={enabled ? "暂停" : "恢复"}
                                onClick={() => {
                                  toggleEnabled.reset();
                                  setToggleTarget(item);
                                }}
                              >
                                {enabled ? (
                                  <Pause className="h-4 w-4" />
                                ) : (
                                  <Play className="h-4 w-4" />
                                )}
                              </Button>
                              <Button
                                size="icon"
                                variant="ghost"
                                className="h-7 w-7"
                                title="编辑参数"
                                aria-label="编辑"
                                onClick={() => openEdit(item)}
                              >
                                <Pencil className="h-4 w-4" />
                              </Button>
                            </>
                          ) : null}
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <DatasourceToggleDialog
        target={toggleTarget}
        pending={toggleEnabled.isPending}
        error={toggleEnabled.isError ? toggleEnabled.error : null}
        onCancel={() => {
          setToggleTarget(null);
          toggleEnabled.reset();
        }}
        onConfirm={(item) => toggleEnabled.mutate(item)}
      />

      <Dialog
        open={detail !== null}
        onOpenChange={(open) => {
          if (!open) setDetailId(null);
        }}
      >
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{detail?.description}</DialogTitle>
            <DialogDescription className="font-mono text-xs">
              {detail?.id}
            </DialogDescription>
          </DialogHeader>
          {detail ? (
            <div className="max-h-[65vh] space-y-4 overflow-y-auto pr-1">
              <div className="space-y-1.5">
                <Field label="功能模块" value={detail.kind} />
                <Field label="数据源" value={detail.source_label} />
                {detail.url ? (
                  <Field
                    label="接口 url"
                    value={
                      <a
                        href={detail.url}
                        target="_blank"
                        rel="noreferrer"
                        className="font-mono text-xs underline-offset-2 hover:underline"
                      >
                        {detail.url}
                      </a>
                    }
                  />
                ) : null}
                <Field
                  label="时点"
                  value={`${detail.at ?? "—"} · ${detail.schedule_label}${
                    detail.weekly ? "（本周未成功时按交易日补跑）" : ""
                  }${
                    detail.limits.at?.min
                      ? `（不早于 ${detail.limits.at.min}${
                          detail.limits.at.max
                            ? `，不晚于 ${detail.limits.at.max}`
                            : "，可往后调"
                        }）`
                      : ""
                  }`}
                />
                <Field
                  label="采集任务"
                  value={detail.job_names.join(" · ") || "—"}
                />
                <Field label="降级链" value={chainText(detail)} />
                <Field
                  label="状态"
                  value={
                    detail.effective.enabled === false ? "已暂停" : "运行中"
                  }
                />
                {detail.note ? <Field label="备注" value={detail.note} /> : null}
              </div>

              <div className="space-y-1.5">
                <div className="text-xs text-muted-foreground">参数</div>
                <div className="grid grid-cols-[4.5rem_repeat(3,minmax(0,1fr))] gap-x-2 gap-y-1 text-xs">
                  <span className="text-muted-foreground">参数</span>
                  <span className="text-muted-foreground">生效</span>
                  <span className="text-muted-foreground">覆盖</span>
                  <span className="text-muted-foreground">默认</span>
                  {paramKeys(detail).map((param) => (
                    <div key={param} className="contents">
                      <span>
                        {PARAM_LABELS[param as DatasourceParam] ?? param}
                      </span>
                      <span className="truncate font-mono tabular-nums">
                        {formatParamValue(param, detail.effective[param])}
                      </span>
                      <span className="truncate font-mono tabular-nums text-muted-foreground">
                        {formatParamValue(param, detail.stored[param])}
                      </span>
                      <span className="truncate font-mono tabular-nums text-muted-foreground">
                        {formatParamValue(param, detail.defaults[param])}
                      </span>
                    </div>
                  ))}
                </div>
                {detail.limits.interval_seconds?.min !== undefined ? (
                  <p className="text-[11px] text-muted-foreground">
                    间隔下限{" "}
                    {formatSeconds(detail.limits.interval_seconds.min)}
                    {detail.limits.interval_seconds.reason
                      ? ` · ${detail.limits.interval_seconds.reason}`
                      : ""}
                  </p>
                ) : null}
                {detail.limits.timeout_ms?.min !== undefined ||
                detail.limits.timeout_ms?.max !== undefined ? (
                  <p className="text-[11px] text-muted-foreground">
                    超时区间 {formatMilliseconds(detail.limits.timeout_ms?.min)}
                    {" – "}
                    {formatMilliseconds(detail.limits.timeout_ms?.max)}
                  </p>
                ) : null}
              </div>

              <div className="space-y-1.5">
                <div className="text-xs text-muted-foreground">最近一次</div>
                <Field
                  label="状态"
                  value={
                    <span className="flex items-center gap-1.5">
                      <Badge
                        variant={healthVariant(detail.health.state)}
                        className="text-[10px] font-normal"
                      >
                        {HEALTH_LABEL[detail.health.state] ??
                          detail.health.state}
                      </Badge>
                      <span className="tabular-nums text-muted-foreground">
                        {formatMilliseconds(detail.health.duration_ms)}
                      </span>
                    </span>
                  }
                />
                <Field
                  label="任务"
                  value={
                    detail.health.job ??
                    (detail.health.jobs.join(" · ") || "—")
                  }
                />
                <Field label="开始" value={formatStamp(detail.health.started_at)} />
                <Field
                  label="结束"
                  value={formatStamp(detail.health.finished_at)}
                />
                <Field
                  label="最近成功"
                  value={formatStamp(detail.health.last_success_at)}
                />
                {detail.health.error ? (
                  <Field
                    label="错误"
                    value={
                      <span className="text-destructive">
                        {detail.health.error}
                      </span>
                    }
                  />
                ) : null}
                {detail.health.result !== null &&
                detail.health.result !== undefined ? (
                  <Field
                    label="结果"
                    value={
                      <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded-md bg-muted/50 p-2 font-mono text-[11px]">
                        {formatResult(detail.health.result)}
                      </pre>
                    }
                  />
                ) : null}
              </div>

              <div className="space-y-1.5">
                <div className="text-xs text-muted-foreground">配置键</div>
                {Object.entries(detail.config_keys).map(([param, key]) => (
                  <Field
                    key={param}
                    label={PARAM_LABELS[param as DatasourceParam] ?? param}
                    value={<span className="font-mono text-xs">{key}</span>}
                  />
                ))}
              </div>
            </div>
          ) : null}
        </DialogContent>
      </Dialog>

      <Dialog
        open={editing !== null}
        onOpenChange={(open) => !open && setEditing(null)}
      >
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{editing?.description}</DialogTitle>
            <DialogDescription className="font-mono text-xs">
              {editing?.config_keys.enabled ?? `collection.${editing?.id}`}
            </DialogDescription>
          </DialogHeader>

          {editing && draft ? (
            <div className="space-y-3">
              {editing.editable.includes("enabled") ? (
                <div className="flex items-center justify-between gap-2">
                  <Label>启用</Label>
                  <Button
                    type="button"
                    size="sm"
                    variant={draft.enabled ? "secondary" : "outline"}
                    onClick={() => setDraft({ ...draft, enabled: !draft.enabled })}
                  >
                    {draft.enabled ? "运行中" : "已暂停"}
                  </Button>
                </div>
              ) : null}

              {editing.editable.includes("interval_seconds") ? (
                <div className="grid gap-3 sm:grid-cols-2">
                  <div className="space-y-1.5">
                    <Label>当前间隔</Label>
                    <div className="flex h-9 items-center text-sm tabular-nums">
                      {formatSeconds(editing.effective.interval_seconds)}
                      <span className="ml-2 text-xs text-muted-foreground">
                        下限 {formatSeconds(intervalLimit?.min)}
                      </span>
                    </div>
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="ds-interval">间隔（秒）</Label>
                    <Input
                      id="ds-interval"
                      type="number"
                      value={draft.interval_seconds}
                      onChange={(event) =>
                        setDraft({
                          ...draft,
                          interval_seconds: Number(event.target.value),
                        })
                      }
                    />
                  </div>
                </div>
              ) : null}

              {intervalInvalid ? (
                <p className="text-xs text-destructive">
                  {intervalLimit?.reason ?? "间隔低于数据源限流下限"}
                </p>
              ) : null}

              {editing.editable.includes("at") ? (
                <div className="space-y-1.5">
                  <Label htmlFor="ds-at">时点</Label>
                  <Input
                    id="ds-at"
                    type="time"
                    min={atLimit?.min}
                    max={atLimit?.max}
                    value={draft.at}
                    onChange={(event) =>
                      setDraft({ ...draft, at: event.target.value })
                    }
                  />
                  {atInvalid ? (
                    <p className="text-xs text-destructive">
                      {draft.at
                        ? `时点需在 ${atLimit?.min ?? "—"}–${
                            atLimit?.max ?? "当日收盘后"
                          } 之间`
                        : "请选择时点"}
                    </p>
                  ) : null}
                </div>
              ) : null}

              <div className="grid gap-3 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="ds-timeout">超时（毫秒）</Label>
                  <Input
                    id="ds-timeout"
                    type="number"
                    value={draft.timeout_ms}
                    onChange={(event) =>
                      setDraft({ ...draft, timeout_ms: Number(event.target.value) })
                    }
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="ds-retries">重试次数</Label>
                  <Input
                    id="ds-retries"
                    type="number"
                    value={draft.max_retries}
                    onChange={(event) =>
                      setDraft({
                        ...draft,
                        max_retries: Number(event.target.value),
                      })
                    }
                  />
                </div>
              </div>

              {timeoutInvalid ? (
                <p className="text-xs text-destructive">
                  超时需在 {timeoutLimit?.min}–{timeoutLimit?.max} 毫秒之间
                </p>
              ) : null}

              {(editing.limits.degradation?.options?.length ?? 0) > 0 ? (
                <div className="space-y-1.5">
                  <Label>降级链</Label>
                  <div className="flex flex-wrap items-center gap-1">
                    <Badge variant="outline" className="font-normal">
                      {editing.source_label}
                    </Badge>
                    {editing.limits.degradation?.options?.map((code) => (
                      <Button
                        key={code}
                        type="button"
                        size="sm"
                        variant={
                          draft.degradation.includes(code) ? "secondary" : "ghost"
                        }
                        onClick={() => toggleChain(code)}
                      >
                        {sourceName(code)}
                      </Button>
                    ))}
                  </div>
                </div>
              ) : null}

              <div className="space-y-1.5">
                <Label htmlFor="ds-reason">变更原因</Label>
                <Input
                  id="ds-reason"
                  value={draftReason}
                  maxLength={200}
                  placeholder="可留空"
                  onChange={(event) => setDraftReason(event.target.value)}
                />
              </div>

              {changes.length > 0 ? (
                <div className="rounded-md border p-2 text-xs">
                  {changes.map((change) => (
                    <div
                      key={change.param}
                      className="flex items-center justify-between gap-2 py-0.5"
                    >
                      <span className="text-muted-foreground">
                        {PARAM_LABELS[change.param]}
                      </span>
                      <span className="font-mono">
                        {formatResult(change.from)} → {formatResult(change.to)}
                      </span>
                    </div>
                  ))}
                </div>
              ) : null}

              {save.isError ? (
                <p className="text-xs text-destructive">
                  {(save.error as Error).message}
                </p>
              ) : null}
            </div>
          ) : null}

          <DialogFooter>
            <Button
              size="sm"
              disabled={
                changes.length === 0 ||
                intervalInvalid ||
                timeoutInvalid ||
                atInvalid ||
                save.isPending
              }
              onClick={() => setConfirming(true)}
            >
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={confirming}
        onOpenChange={(open) => !open && setConfirming(false)}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>确认修改 {editing?.description}</DialogTitle>
            <DialogDescription>
              保存后立即生效并写审计，下次调度按新参数执行。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1 text-xs">
            {changes.map((change) => (
              <div
                key={change.param}
                className="flex items-center justify-between gap-2"
              >
                <span className="text-muted-foreground">
                  {PARAM_LABELS[change.param]}
                </span>
                <span className="font-mono">
                  {formatResult(change.from)} → {formatResult(change.to)}
                </span>
              </div>
            ))}
          </div>
          {save.isError ? (
            <p className="text-xs text-destructive">
              {(save.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button
              size="sm"
              disabled={save.isPending}
              onClick={() => save.mutate()}
            >
              {save.isPending ? "保存中…" : "确认保存"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={result !== null} onOpenChange={(open) => !open && setResult(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{result?.title}</DialogTitle>
            <DialogDescription className="flex items-center gap-2">
              <Badge
                variant={result?.ok ? "secondary" : "destructive"}
                className="font-normal"
              >
                {result?.ok ? "连通" : "失败"}
              </Badge>
              {result && Number.isFinite(result.latency) ? (
                <span className="tabular-nums">
                  {result.elapsedLabel} {formatMilliseconds(result.latency)}
                </span>
              ) : null}
            </DialogDescription>
          </DialogHeader>
          <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-md border bg-muted/40 p-2 text-xs">
            {result?.detail}
          </pre>
        </DialogContent>
      </Dialog>
    </div>
  );
}
