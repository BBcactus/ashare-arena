import { PageHeader } from "@/components/layout/page-header";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, CheckCircle2, Loader2, XCircle } from "lucide-react";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { ErrorState } from "@/components/market/data-state";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  clearAdminRiskBreaker,
  getAdminRiskStatus,
  listAdminConfig,
  runAdminRiskChecks,
  setAdminKillSwitch,
  updateAdminConfig,
  type AdminConfigEntry,
  type AdminRiskBreaker,
  type AdminRiskCheck,
  type AdminRiskChecksReport,
  type AdminRiskStatus,
  type AdminSelfCheckStatus,
} from "@/lib/admin-api";
import { formatAmount, formatRatioPct } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

type Filter = "active" | "cleared" | "all";

const FILTERS: { value: Filter; label: string }[] = [
  { value: "active", label: "生效中" },
  { value: "cleared", label: "已解除" },
  { value: "all", label: "全部" },
];

const KIND_LABEL: Record<string, string> = {
  daily_loss: "日亏损熔断",
  anomaly_pause: "异常暂停",
};

/** 与页内既有状态徽章同一套 token：正常用 success、告警用 warning、失败用 destructive。 */
const CHECK_COLOR: Record<AdminSelfCheckStatus, string> = {
  ok: "text-success",
  warn: "text-warning",
  fail: "text-destructive",
};

const CHECK_ICON: Record<AdminSelfCheckStatus, typeof CheckCircle2> = {
  ok: CheckCircle2,
  warn: AlertTriangle,
  fail: XCircle,
};

/**
 * 新建角色的「初始配额」（配置中心 `risk.default.*`，scope global）。
 * 平台不做实时限额风控，这四个数只决定新建角色没填 mandate 时拿到什么。
 * 兜底值必须与 `backend/app/strategy/domain/models.py` 的 DEFAULT_MANDATE 一致。
 */
const QUOTA_FIELDS = [
  {
    key: "risk.default.max_position_pct",
    label: "单票上限",
    ratio: true,
    fallback: 20,
    hint: "占总资产 %",
  },
  {
    key: "risk.default.max_gross_pct",
    label: "总仓上限",
    ratio: true,
    fallback: 60,
    hint: "占总资产 %",
  },
  {
    key: "risk.default.max_daily_loss_pct",
    label: "日亏上限",
    ratio: true,
    fallback: 3,
    hint: "当日亏损 %",
  },
  {
    key: "risk.default.max_trades_per_day",
    label: "每日笔数",
    ratio: false,
    fallback: 8,
    hint: "笔/日",
  },
] as const;

function entryValue(entries: AdminConfigEntry[], key: string): unknown {
  return entries.find((item) => item.key === key)?.value;
}

/** 0.2 → "20"（比例在页面上按百分数显示）。 */
function ratioToPercent(value: unknown): string {
  const number = Number(value);
  return Number.isFinite(number) ? String(+(number * 100).toFixed(2)) : "";
}

function breakerClock(breaker: AdminRiskBreaker) {
  return breaker.cleared_at ?? breaker.triggered_at;
}

export function AdminRiskPage() {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<Filter>("active");
  const [switchOpen, setSwitchOpen] = useState(false);
  const [clearing, setClearing] = useState<AdminRiskBreaker | null>(null);
  const [reason, setReason] = useState("");
  const [quota, setQuota] = useState<Record<string, string>>({});

  const status = useQuery({
    queryKey: ["admin", "risk", filter],
    queryFn: () => getAdminRiskStatus(filter),
  });
  const config = useQuery({
    queryKey: ["admin", "config", "risk"],
    queryFn: () => listAdminConfig("risk"),
  });
  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "risk"] });

  const toggle = useMutation({
    mutationFn: (enabled: boolean) => setAdminKillSwitch(enabled, reason.trim()),
    onSuccess: (_data, enabled) => {
      setSwitchOpen(false);
      setReason("");
      toast.success(
        enabled
          ? "已置位全局熔断：所有新委托会被拒绝，撤单照常"
          : "已解除全局熔断：新委托恢复；已熔断的角色仍需单独解除"
      );
      void refresh();
    },
  });
  const clear = useMutation({
    mutationFn: ({ id, note }: { id: number; note: string }) =>
      clearAdminRiskBreaker(id, note),
    onSuccess: (_data, { id }) => {
      setClearing(null);
      setReason("");
      toast.success(`已解除熔断 #${id}：该角色当日可以再买入`);
      void refresh();
    },
  });
  const selfCheck = useMutation({
    mutationFn: runAdminRiskChecks,
    onSuccess: (report) => toast.success(`自检完成：${checkSummary(report)}`),
  });

  const entries = config.data?.items ?? [];
  const dirtyQuota = QUOTA_FIELDS.filter((field) => quota[field.key] !== undefined);

  const saveQuota = useMutation({
    mutationFn: async () => {
      let count = 0;
      for (const field of dirtyQuota) {
        const raw = quota[field.key]?.trim() ?? "";
        const number = Number(raw);
        if (raw === "" || !Number.isFinite(number)) {
          throw new Error(`${field.label} 不是合法数字`);
        }
        const entry = entries.find((item) => item.key === field.key);
        await updateAdminConfig(field.key, {
          value: field.ratio ? number / 100 : number,
          value_type: field.ratio ? "float" : "int",
          old_value: entry ? entry.value : null,
          scope: "global",
        });
        count += 1;
      }
      return count;
    },
    onSuccess: (count) => {
      setQuota({});
      toast.success(`已保存 ${count} 项默认限额，新建角色时按新值生效`);
      void queryClient.invalidateQueries({ queryKey: ["admin", "config"] });
    },
  });

  const data: AdminRiskStatus | undefined = status.data;
  const killSwitch = data?.kill_switch;
  const enabled = killSwitch?.enabled ?? false;
  const breakers = data?.breakers ?? [];
  const activeCount = breakers.filter((item) => item.active).length;

  return (
    <div className="space-y-4">
      <PageHeader title="风控与运维" />
      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">紧急停止</CardTitle>
          <Badge
            variant={enabled ? "destructive" : "outline"}
            className="text-[10px] font-normal"
          >
            {status.isLoading ? "…" : enabled ? "已置位" : "未置位"}
          </Badge>
        </CardHeaderRow>
        <CardContent className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-xs text-muted-foreground">
            {enabled
              ? [killSwitch?.by, formatBeijingTime(killSwitch?.since), killSwitch?.reason]
                  .filter(Boolean)
                  .join(" · ")
              : "命中后所有新委托被拒，撤单照常"}
          </div>
          <Button
            size="sm"
            variant={enabled ? "outline" : "destructive"}
            disabled={status.isLoading}
            onClick={() => {
              setReason("");
              setSwitchOpen(true);
            }}
          >
            {enabled ? "解除" : "置位"}
          </Button>
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">
            熔断
            {activeCount ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground">
                生效 {activeCount}
              </span>
            ) : null}
          </CardTitle>
          <div className="flex items-center gap-1">
            {FILTERS.map((item) => (
              <Button
                key={item.value}
                size="sm"
                variant={filter === item.value ? "secondary" : "ghost"}
                onClick={() => setFilter(item.value)}
              >
                {item.label}
              </Button>
            ))}
          </div>
        </CardHeaderRow>
        <CardContent><div className="-mx-4 -mb-4">
          {status.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-24 w-full" />
            </div>
          ) : status.isError ? (
            <div className="p-4">
              <ErrorState
                message={adminErrorMessage(status.error)}
                onRetry={() => void status.refetch()}
              />
            </div>
          ) : breakers.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">没有熔断记录</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>账户</TableHead>
                  <TableHead>种类</TableHead>
                  <TableHead>原因</TableHead>
                  <TableHead>时间</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {breakers.map((breaker) => (
                  <TableRow key={breaker.id}>
                    <TableCell>
                      <div className="text-sm tabular-nums">#{breaker.account_id}</div>
                      <div className="text-[11px] text-muted-foreground tabular-nums">
                        {breaker.agent_id
                          ? `agent ${breaker.agent_id}`
                          : `principal ${breaker.principal_id ?? "-"}`}
                        {" · "}
                        {breaker.day.slice(5)}
                      </div>
                    </TableCell>
                    <TableCell>
                      <div className="flex items-center gap-1.5">
                        <span className="text-sm">
                          {KIND_LABEL[breaker.kind] ?? breaker.kind}
                        </span>
                        <Badge
                          variant={breaker.active ? "destructive" : "outline"}
                          className="text-[10px] font-normal"
                        >
                          {breaker.active ? "生效" : breaker.status === "cleared" ? "已解除" : "过期"}
                        </Badge>
                      </div>
                      {breaker.kind === "daily_loss" ? (
                        <div className="text-[11px] text-muted-foreground tabular-nums">
                          亏损 {formatRatioPct(breaker.loss_pct, 2, false)} / 上限{" "}
                          {formatRatioPct(breaker.limit_pct, 2, false)}
                        </div>
                      ) : null}
                    </TableCell>
                    <TableCell className="max-w-[280px] text-xs text-muted-foreground">
                      {breaker.note || "-"}
                      {breaker.cleared_by ? ` · 解除：${breaker.cleared_by}` : ""}
                    </TableCell>
                    <TableCell className="text-xs tabular-nums text-muted-foreground">
                      {formatBeijingTime(breakerClock(breaker))}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {breaker.active ? (
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            setReason("");
                            setClearing(breaker);
                          }}
                        >
                          解除
                        </Button>
                      ) : null}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">初始配额</CardTitle>
          <Button
            size="sm"
            disabled={dirtyQuota.length === 0 || saveQuota.isPending}
            onClick={() => saveQuota.mutate()}
          >
            保存
          </Button>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          {config.isLoading ? (
            <Skeleton className="h-16 w-full" />
          ) : config.isError ? (
            <ErrorState
              inline
              message={adminErrorMessage(config.error)}
              onRetry={() => void config.refetch()}
            />
          ) : (
            <div className="grid gap-3 sm:grid-cols-4">
              {QUOTA_FIELDS.map((field) => {
                const stored = entryValue(entries, field.key);
                const value =
                  quota[field.key] ??
                  (stored === undefined
                    ? ""
                    : field.ratio
                      ? ratioToPercent(stored)
                      : String(stored));
                return (
                  <div key={field.key} className="space-y-1.5">
                    <Label htmlFor={field.key} className="text-xs text-muted-foreground">
                      {field.label}
                    </Label>
                    <Input
                      id={field.key}
                      type="number"
                      inputMode="decimal"
                      min={field.ratio ? 1 : 0}
                      max={field.ratio ? 100 : 999}
                      step={1}
                      placeholder={`默认 ${field.fallback}`}
                      value={value}
                      onChange={(event) =>
                        setQuota((current) => ({
                          ...current,
                          [field.key]: event.target.value,
                        }))
                      }
                    />
                    <p className="text-[11px] text-muted-foreground">{field.hint}</p>
                  </div>
                );
              })}
            </div>
          )}
          <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3">
            <p className="text-xs text-muted-foreground">
              平台不做实时限额风控，风控口径由每个 agent 的 mandate 决定；这里只配新建角色时的默认值。
            </p>
            {saveQuota.isError ? (
              <p role="alert" className="text-xs text-destructive">
                {`保存失败：${adminErrorMessage(saveQuota.error)}`}
              </p>
            ) : null}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">自检</CardTitle>
          <Button
            size="sm"
            variant="outline"
            className="gap-1.5"
            disabled={selfCheck.isPending}
            onClick={() => selfCheck.mutate()}
          >
            {selfCheck.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
            运行自检
          </Button>
        </CardHeaderRow>
        <CardContent className="space-y-2">
          {selfCheck.isError ? (
            <p role="alert" className="text-sm text-destructive">
              {`自检失败：${adminErrorMessage(selfCheck.error)}`}
            </p>
          ) : null}
          {selfCheck.data ? (
            <>
              <p className={cn("text-xs", CHECK_COLOR[selfCheck.data.status])}>
                {checkSummary(selfCheck.data)}
                <span className="ml-2 text-muted-foreground">
                  {formatBeijingTime(selfCheck.data.checked_at)}
                </span>
              </p>
              <div className="divide-y rounded-md border">
                {selfCheck.data.checks.map((check) => (
                  <CheckRow key={check.name} check={check} />
                ))}
              </div>
            </>
          ) : !selfCheck.isPending && !selfCheck.isError ? (
            <p className="text-sm text-muted-foreground">
              点「运行自检」检查数据库 / 事件流 / 采集链路 / 撮合 / 调度器
            </p>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">异常暂停规则</CardTitle>
          <Badge variant="outline" className="text-[10px] font-normal">
            只读
          </Badge>
        </CardHeaderRow>
        <CardContent className="grid gap-2 text-sm sm:grid-cols-3">
          <Rule
            label="单笔金额"
            value={`¥${formatAmount(data?.anomaly_thresholds.order_notional)}`}
          />
          <Rule
            label="每小时笔数"
            value={`${data?.anomaly_thresholds.orders_per_hour ?? "-"} 笔`}
          />
          <Rule
            label="当日笔数"
            value={`${data?.anomaly_thresholds.orders_per_day ?? "-"} 笔`}
          />
        </CardContent>
      </Card>

      <Dialog open={switchOpen} onOpenChange={setSwitchOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{enabled ? "解除紧急停止" : "置位紧急停止"}</DialogTitle>
            <DialogDescription>
              {enabled
                ? "解除后新委托立即恢复，已有委托不受影响。"
                : "置位后所有新委托被拒（撤单照常），解除前不会自动恢复。"}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="kill-switch-reason">原因</Label>
            <Input
              id="kill-switch-reason"
              value={reason}
              maxLength={200}
              placeholder={enabled ? "解除依据" : "事故说明"}
              onChange={(event) => setReason(event.target.value)}
            />
          </div>
          {toggle.isError ? (
            <p role="alert" className="text-xs text-destructive">
              {`操作失败：${adminErrorMessage(toggle.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <DialogClose asChild>
              <Button size="sm" variant="outline" disabled={toggle.isPending}>
                取消
              </Button>
            </DialogClose>
            <Button
              size="sm"
              variant={enabled ? "default" : "destructive"}
              disabled={toggle.isPending}
              onClick={() => toggle.mutate(!enabled)}
            >
              {enabled ? "解除" : "置位"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={clearing !== null} onOpenChange={(open) => !open && setClearing(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>解除熔断</DialogTitle>
            <DialogDescription>
              {clearing
                ? `#${clearing.account_id} ${KIND_LABEL[clearing.kind] ?? clearing.kind}（${clearing.day}）解除后当日可再买入；卖出一直未被拦。`
                : ""}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor="breaker-note">备注</Label>
            <Input
              id="breaker-note"
              value={reason}
              maxLength={200}
              placeholder="核查结论"
              onChange={(event) => setReason(event.target.value)}
            />
          </div>
          {clear.isError ? (
            <p role="alert" className="text-xs text-destructive">
              {`解除失败：${adminErrorMessage(clear.error)}`}
            </p>
          ) : null}
          <DialogFooter>
            <DialogClose asChild>
              <Button size="sm" variant="outline" disabled={clear.isPending}>
                取消
              </Button>
            </DialogClose>
            <Button
              size="sm"
              disabled={clear.isPending}
              onClick={() =>
                clearing && clear.mutate({ id: clearing.id, note: reason.trim() })
              }
            >
              解除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function Rule({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2 border-b border-dashed pb-1 last:border-0 sm:border-0 sm:pb-0">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className="tabular-nums">{value}</span>
    </div>
  );
}

function checkSummary(report: AdminRiskChecksReport): string {
  if (report.status === "ok") return "全部正常";
  const count = report.checks.filter((check) => check.status === report.status).length;
  return `${count} 项${report.status === "warn" ? "告警" : "失败"}`;
}

function CheckRow({ check }: { check: AdminRiskCheck }) {
  const Icon = CHECK_ICON[check.status];
  const metrics = Object.entries(check.metrics ?? {});
  return (
    <div className="flex items-start justify-between gap-3 px-3 py-2">
      <div className="flex min-w-0 items-start gap-2">
        <Icon className={cn("mt-0.5 size-4 shrink-0", CHECK_COLOR[check.status])} />
        <div className="min-w-0">
          <div className="text-sm">{check.label}</div>
          <div className="text-xs text-muted-foreground">{check.detail}</div>
          {metrics.length > 0 ? (
            <details className="mt-1">
              <summary className="w-fit cursor-pointer text-[11px] text-muted-foreground">
                明细
              </summary>
              <dl className="mt-1 space-y-0.5 text-[11px] text-muted-foreground">
                {metrics.map(([key, value]) => (
                  <div key={key} className="flex gap-2">
                    <dt className="shrink-0">{key}</dt>
                    <dd className="min-w-0 break-all tabular-nums">
                      {formatMetric(value)}
                    </dd>
                  </div>
                ))}
              </dl>
            </details>
          ) : null}
        </div>
      </div>
      {check.latency_ms !== null ? (
        <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
          {check.latency_ms} ms
        </span>
      ) : null}
    </div>
  );
}

function formatMetric(value: unknown): string {
  if (value === null || value === undefined) return "-";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}
