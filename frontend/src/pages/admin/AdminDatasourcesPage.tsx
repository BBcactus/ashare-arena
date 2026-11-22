import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Pause, Play, RefreshCw, Wifi } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  type DatasourceParam,
} from "@/lib/admin-api";
import { formatTime } from "@/lib/format";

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
  timeout_ms: number;
  max_retries: number;
  degradation: string[];
};

function draftOf(item: AdminDatasourceItem): Draft {
  return {
    enabled: Boolean(item.effective.enabled),
    interval_seconds: Number(item.effective.interval_seconds ?? 0),
    timeout_ms: Number(item.effective.timeout_ms ?? 0),
    max_retries: Number(item.effective.max_retries ?? 0),
    degradation: [...((item.effective.degradation ?? []) as string[])],
  };
}

export function AdminDatasourcesPage() {
  const queryClient = useQueryClient();
  const [source, setSource] = useState("");

  const [editing, setEditing] = useState<AdminDatasourceItem | null>(null);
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
    // 健康列是「最近一次」，轮询保持新鲜；暂停/改参数后也靠它回显
    refetchInterval: 30_000,
  });
  const scheduler = useQuery({
    queryKey: ["admin", "datasources", "health"],
    queryFn: getAdminDatasourceHealth,
    refetchInterval: 30_000,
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
    mutationFn: (item: AdminDatasourceItem) =>
      updateAdminDatasource(item.id, {
        params: { enabled: !item.effective.enabled },
        old: { enabled: item.stored.enabled ?? null },
      }),
    onSuccess: invalidate,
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
  const visible = source ? items.filter((item) => item.source === source) : items;
  const sources = endpoints.data?.sources ?? [];
  const running = scheduler.data?.scheduler?.running ?? [];
  const baseline = endpoints.data?.health_baseline ?? "";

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
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1">
          <Button
            size="sm"
            variant={source === "" ? "secondary" : "ghost"}
            onClick={() => setSource("")}
          >
            全部
            <span className="ml-1.5 text-xs text-muted-foreground num">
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
              <span className="ml-1.5 text-xs text-muted-foreground num">
                {items.filter((row) => row.source === item.id).length}
              </span>
            </Button>
          ))}
        </div>
        <div className="flex items-center gap-2">
          {running.length > 0 ? (
            <Badge variant="outline" className="font-normal">
              运行中 {running.join(" · ")}
            </Badge>
          ) : null}
          <Button
            size="sm"
            variant="outline"
            disabled={endpoints.isFetching}
            onClick={() => {
              void endpoints.refetch();
              void scheduler.refetch();
            }}
          >
            <RefreshCw className="mr-1 h-3.5 w-3.5" />
            刷新
          </Button>
        </div>
      </div>

      <Card>
        <CardHeader className="flex-row items-center justify-between space-y-0 pb-2">
          <CardTitle className="text-sm">采集端点</CardTitle>
          <Badge
            variant="outline"
            className="text-[10px] font-normal"
            title={baseline}
          >
            健康·基础版
          </Badge>
        </CardHeader>
        <CardContent className="p-0">
          {endpoints.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-56 w-full" />
            </div>
          ) : endpoints.error ? (
            <p className="p-4 text-sm text-destructive">
              {(endpoints.error as Error).message}
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>端点</TableHead>
                  <TableHead>时点</TableHead>
                  <TableHead className="text-right">间隔</TableHead>
                  <TableHead className="text-right">超时/重试</TableHead>
                  <TableHead>降级链</TableHead>
                  <TableHead>最近一次</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {visible.map((item) => {
                  const enabled = Boolean(item.effective.enabled);
                  const health = item.health;
                  return (
                    <TableRow key={item.id} className={enabled ? "" : "opacity-60"}>
                      <TableCell className="align-top">
                        <div className="flex items-center gap-1.5">
                          <span className="text-sm">{item.description}</span>
                          <Badge
                            variant="outline"
                            className="text-[10px] font-normal"
                          >
                            {item.source_label}
                          </Badge>
                          {enabled ? null : (
                            <Badge
                              variant="secondary"
                              className="text-[10px] font-normal"
                            >
                              已暂停
                            </Badge>
                          )}
                        </div>
                        <div className="mt-0.5 font-mono text-[11px] text-muted-foreground">
                          {item.id}
                        </div>
                      </TableCell>
                      <TableCell className="align-top text-xs text-muted-foreground">
                        <div className="tabular-nums">
                          {item.at ?? item.schedule_label}
                        </div>
                        <div className="font-mono text-[11px]">
                          {item.job_names.join(" · ") || "—"}
                        </div>
                      </TableCell>
                      <TableCell className="text-right align-top text-xs tabular-nums">
                        {item.schedule === "interval"
                          ? formatSeconds(item.effective.interval_seconds)
                          : "—"}
                      </TableCell>
                      <TableCell className="text-right align-top text-xs tabular-nums text-muted-foreground">
                        {Number(item.effective.timeout_ms)}ms /{" "}
                        {Number(item.effective.max_retries)}
                      </TableCell>
                      <TableCell className="align-top text-xs text-muted-foreground">
                        {chainText(item)}
                      </TableCell>
                      <TableCell className="max-w-[260px] align-top text-xs">
                        <div className="flex items-center gap-1.5">
                          <Badge
                            variant={healthVariant(health.state)}
                            className="text-[10px] font-normal"
                          >
                            {HEALTH_LABEL[health.state] ?? health.state}
                          </Badge>
                          {health.duration_ms !== null ? (
                            <span className="tabular-nums text-muted-foreground">
                              {Math.round(health.duration_ms)}ms
                            </span>
                          ) : null}
                        </div>
                        <div className="mt-0.5 text-[11px] text-muted-foreground">
                          {health.last_success_at
                            ? `成功于 ${formatTime(health.last_success_at)}`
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
                      </TableCell>
                      <TableCell className="text-right align-top">
                        <div className="flex flex-wrap justify-end gap-1">
                          {canRun ? (
                            <>
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={probe.isPending}
                                title="探活：调一次上游，不写库"
                                onClick={() => probe.mutate(item)}
                              >
                                <Wifi className="mr-1 h-3.5 w-3.5" />
                                探活
                              </Button>
                              {item.job_names.length > 0 ? (
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  disabled={run.isPending}
                                  onClick={() => run.mutate(item)}
                                >
                                  <Play className="mr-1 h-3.5 w-3.5" />
                                  触发
                                </Button>
                              ) : null}
                            </>
                          ) : null}
                          {canWrite ? (
                            <>
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={toggleEnabled.isPending}
                                onClick={() => toggleEnabled.mutate(item)}
                              >
                                {enabled ? (
                                  <Pause className="mr-1 h-3.5 w-3.5" />
                                ) : (
                                  <Play className="mr-1 h-3.5 w-3.5" />
                                )}
                                {enabled ? "暂停" : "恢复"}
                              </Button>
                              <Button
                                size="sm"
                                variant="outline"
                                onClick={() => openEdit(item)}
                              >
                                编辑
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
        </CardContent>
      </Card>

      {toggleEnabled.isError ? (
        <p className="text-xs text-destructive">
          {(toggleEnabled.error as Error).message}
        </p>
      ) : null}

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
              {result?.latency !== null && result?.latency !== undefined ? (
                <span className="tabular-nums">
                  {result.elapsedLabel} {Math.round(result.latency)}ms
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
