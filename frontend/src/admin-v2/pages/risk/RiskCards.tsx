/**
 * 风控与运维页的展示卡片（props 驱动、无数据获取，便于 SSR 覆盖各状态）。
 *
 * 五张卡（设计文档 §2.3 / §5.4）：
 * 紧急停止 `#kill-switch`、熔断 `#circuit-breakers`、初始配额 `#quotas`、自检 `#selftest`、
 * 异常暂停规则 `#anomaly`。
 */
import { AlertTriangle, CheckCircle2, Loader2, XCircle } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatAmount, formatRatioPct } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

import type {
  AdminConfigEntry,
  AdminRiskBreaker,
  AdminRiskCheck,
  AdminRiskChecksReport,
  AdminRiskStatus,
} from "@/lib/admin-api";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { Field } from "../../ui/field";
import { StatusBadge, STATUS_TEXT_CLASS, type StatusTone } from "../../ui/status-badge";
import { ErrorState } from "../../ui/states";
import {
  activeBreakerCount,
  BREAKER_FILTERS,
  breakerAccountSub,
  breakerClock,
  breakerKindLabel,
  breakerReasonNote,
  breakerStateLabel,
  breakerStateTone,
  checkSummary,
  checkTone,
  findQuotaEntry,
  formatMetric,
  killSwitchBadgeText,
  killSwitchSummary,
  dirtyQuotaFields,
  quotaFieldHint,
  quotaInputValue,
  quotaSaveDisabled,
  quotaSaveErrorMessage,
  selfCheckErrorMessage,
  QUOTA_FIELDS,
  type BreakerFilter,
  type QuotaField,
} from "./risk-model";

export interface KillSwitchCardProps {
  readonly killSwitch: AdminRiskStatus["kill_switch"] | null;
  readonly isLoading?: boolean;
  readonly isPending?: boolean;
  readonly onToggleClick: () => void;
}

export function KillSwitchCard({
  killSwitch,
  isLoading = false,
  isPending = false,
  onToggleClick,
}: KillSwitchCardProps) {
  const enabled = killSwitch?.enabled === true;
  const badgeText = killSwitchBadgeText(killSwitch, isLoading);
  const detail = killSwitchSummary(killSwitch, (iso) => formatBeijingTime(iso ?? null));
  const badgeTone: StatusTone = isLoading ? "neutral" : enabled ? "danger" : "neutral";

  return (
    <Card>
      <CardHeaderRow>
        <div className="flex items-center gap-2">
          <CardTitle>紧急停止</CardTitle>
          <StatusBadge tone={badgeTone} data-slot="kill-switch-badge">
            {badgeText}
          </StatusBadge>
        </div>
      </CardHeaderRow>
      <CardContent className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-xs text-muted-foreground" data-slot="kill-switch-detail">
          {detail}
        </div>
        <Button
          type="button"
          size="sm"
          variant={enabled ? "outline" : "destructive"}
          disabled={!killSwitch || isLoading || isPending}
          aria-busy={isPending || undefined}
          onClick={onToggleClick}
        >
          {enabled ? "解除" : "置位"}
        </Button>
      </CardContent>
    </Card>
  );
}

const BREAKER_COLUMNS: readonly DataTableColumn<AdminRiskBreaker>[] = [
  {
    id: "account",
    header: "账户",
    cell: (breaker) => (
      <div>
        <div className="text-sm tabular-nums">#{breaker.account_id}</div>
        <div className="text-xs text-muted-foreground tabular-nums">
          {breakerAccountSub(breaker)}
        </div>
      </div>
    ),
  },
  {
    id: "kind",
    header: "种类",
    cell: (breaker) => (
      <div className="space-y-0.5">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="text-sm">{breakerKindLabel(breaker.kind)}</span>
          <StatusBadge tone={breakerStateTone(breaker)}>
            {breakerStateLabel(breaker)}
          </StatusBadge>
        </div>
        {breaker.kind === "daily_loss" ? (
          <div className="text-xs text-muted-foreground tabular-nums">
            亏损 {formatRatioPct(breaker.loss_pct, 2, false)} / 上限{" "}
            {formatRatioPct(breaker.limit_pct, 2, false)}
          </div>
        ) : null}
      </div>
    ),
  },
  {
    id: "reason",
    header: "原因",
    className: "max-w-[280px]",
    cell: (breaker) => (
      <div className="break-words text-xs text-muted-foreground">
        {breakerReasonNote(breaker)}
      </div>
    ),
  },
  {
    id: "time",
    header: "时间",
    cell: (breaker) => (
      <span className="text-xs tabular-nums text-muted-foreground">
        {formatBeijingTime(breakerClock(breaker))}
      </span>
    ),
  },
];

export interface BreakerCardProps {
  readonly filter: BreakerFilter;
  readonly onFilterChange: (next: BreakerFilter) => void;
  readonly breakers: readonly AdminRiskBreaker[];
  readonly isLoading?: boolean;
  readonly error?: unknown;
  readonly onRetry?: () => void;
  readonly onClearClick: (breaker: AdminRiskBreaker) => void;
}

export function BreakerCard({
  filter,
  onFilterChange,
  breakers,
  isLoading = false,
  error,
  onRetry,
  onClearClick,
}: BreakerCardProps) {
  const activeCount = activeBreakerCount(breakers);

  return (
    <Card>
      <CardHeaderRow>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle>熔断</CardTitle>
          {activeCount > 0 ? (
            <span className="text-xs font-normal text-muted-foreground">
              生效 {activeCount}
            </span>
          ) : null}
        </div>
        <div className="flex items-center gap-1" role="group" aria-label="熔断筛选">
          {BREAKER_FILTERS.map((item) => (
            <Button
              key={item.value}
              type="button"
              size="sm"
              variant={filter === item.value ? "secondary" : "ghost"}
              aria-pressed={filter === item.value}
              onClick={() => onFilterChange(item.value)}
            >
              {item.label}
            </Button>
          ))}
        </div>
      </CardHeaderRow>
      <CardContent>
        <DataTable
          columns={BREAKER_COLUMNS}
          rows={breakers}
          rowKey={(breaker) => breaker.id}
          isLoading={isLoading}
          error={error}
          empty={{ message: "没有熔断记录" }}
          onRetry={onRetry}
          rowActions={(breaker) =>
            breaker.active ? (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                onClick={() => onClearClick(breaker)}
              >
                解除
              </Button>
            ) : null
          }
          getRowAriaLabel={(breaker) =>
            `熔断 #${breaker.account_id} ${breakerKindLabel(breaker.kind)} ${breakerStateLabel(breaker)}`
          }
        />
      </CardContent>
    </Card>
  );
}

export interface QuotaCardProps {
  readonly entries: readonly AdminConfigEntry[];
  readonly edits: Readonly<Record<string, string>>;
  readonly onEditChange: (key: string, raw: string) => void;
  readonly onDiscard: () => void;
  readonly onSave: () => void;
  readonly isLoading?: boolean;
  readonly error?: unknown;
  readonly onRetry?: () => void;
  readonly isSaving?: boolean;
  readonly saveError?: unknown;
}

function QuotaInputField({
  field,
  entry,
  edits,
  disabled,
  onEditChange,
}: {
  readonly field: QuotaField;
  readonly entry: AdminConfigEntry | undefined;
  readonly edits: Readonly<Record<string, string>>;
  readonly disabled: boolean;
  readonly onEditChange: (key: string, raw: string) => void;
}) {
  const inputId = `quota-${field.key}`;
  return (
    <Field
      label={field.label}
      htmlFor={inputId}
      hint={quotaFieldHint(field, entry)}
    >
      <Input
        id={inputId}
        type="number"
        inputMode={field.ratio ? "decimal" : "numeric"}
        min={field.ratio ? 1 : 0}
        max={field.ratio ? 100 : 999}
        step={1}
        placeholder={`默认 ${field.fallback}`}
        value={quotaInputValue(field, entry, edits)}
        disabled={disabled}
        onChange={(event) => onEditChange(field.key, event.target.value)}
      />
    </Field>
  );
}

export function QuotaCard({
  entries,
  edits,
  onEditChange,
  onDiscard,
  onSave,
  isLoading = false,
  error,
  onRetry,
  isSaving = false,
  saveError,
}: QuotaCardProps) {
  const dirtyFields = dirtyQuotaFields(entries, edits);
  const dirtyCount = dirtyFields.length;
  const hasSaveError = saveError !== undefined && saveError !== null;

  return (
    <Card>
      <CardHeaderRow>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle>初始配额</CardTitle>
          {dirtyCount > 0 ? (
            <StatusBadge tone="warning" data-slot="quota-dirty-badge">
              已修改未保存
            </StatusBadge>
          ) : null}
        </div>
        <div className="flex items-center gap-1.5">
          {dirtyCount > 0 ? (
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={isSaving}
              onClick={onDiscard}
            >
              放弃修改
            </Button>
          ) : null}
          <Button
            type="button"
            size="sm"
            disabled={quotaSaveDisabled(dirtyCount, isSaving)}
            aria-busy={isSaving || undefined}
            onClick={onSave}
          >
            保存
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {isLoading ? (
          <Skeleton className="h-16 w-full" />
        ) : error !== undefined && error !== null ? (
          <ErrorState
            inline
            message={adminErrorMessage(error)}
            requestId={asyncErrorRequestId(error)}
            onRetry={onRetry}
          />
        ) : (
          <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
            {QUOTA_FIELDS.map((field) => (
              <QuotaInputField
                key={field.key}
                field={field}
                entry={findQuotaEntry(entries, field.key)}
                edits={edits}
                disabled={isSaving}
                onEditChange={onEditChange}
              />
            ))}
          </div>
        )}
        <div className="flex flex-wrap items-center justify-between gap-2 border-t pt-3">
          <p className="text-xs text-muted-foreground">
            平台不做实时限额风控，风控口径由每个 agent 的 mandate 决定；这里只配新建角色时的默认值。
          </p>
          {hasSaveError ? (
            <p
              role="alert"
              data-slot="quota-save-error"
              className="text-xs text-destructive"
            >
              {quotaSaveErrorMessage(saveError)}
            </p>
          ) : null}
        </div>
      </CardContent>
    </Card>
  );
}

const CHECK_ICON: Record<AdminRiskCheck["status"], typeof CheckCircle2> = {
  ok: CheckCircle2,
  warn: AlertTriangle,
  fail: XCircle,
};

function CheckRow({ check }: { readonly check: AdminRiskCheck }) {
  const Icon = CHECK_ICON[check.status];
  const metrics = Object.entries(check.metrics ?? {});
  return (
    <div className="flex items-start justify-between gap-3 px-3 py-2">
      <div className="flex min-w-0 items-start gap-2">
        <Icon
          className={cn("mt-0.5 size-4 shrink-0", STATUS_TEXT_CLASS[checkTone(check.status)])}
          aria-hidden="true"
        />
        <div className="min-w-0">
          <div className="text-sm">{check.label}</div>
          <div className="text-xs text-muted-foreground">{check.detail}</div>
          {metrics.length > 0 ? (
            <details className="mt-1">
              <summary className="w-fit cursor-pointer text-xs text-muted-foreground">
                明细
              </summary>
              <dl className="mt-1 space-y-0.5 text-xs text-muted-foreground">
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
      {check.latency_ms !== null && check.latency_ms !== undefined ? (
        <span className="shrink-0 text-xs tabular-nums text-muted-foreground">
          {check.latency_ms} ms
        </span>
      ) : null}
    </div>
  );
}

export interface SelfCheckCardProps {
  readonly report: AdminRiskChecksReport | null;
  readonly isPending?: boolean;
  readonly isError?: boolean;
  readonly error?: unknown;
  readonly onRun: () => void;
}

export function SelfCheckCard({
  report,
  isPending = false,
  isError = false,
  error,
  onRun,
}: SelfCheckCardProps) {
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle>自检</CardTitle>
        <Button
          type="button"
          size="sm"
          variant="outline"
          className="gap-1.5"
          disabled={isPending}
          aria-busy={isPending || undefined}
          onClick={onRun}
        >
          {isPending ? <Loader2 className="size-3.5 animate-spin" aria-hidden="true" /> : null}
          运行自检
        </Button>
      </CardHeaderRow>
      <CardContent className="space-y-2">
        {isError ? (
          <p role="alert" data-slot="self-check-error" className="text-sm text-destructive">
            {selfCheckErrorMessage(error)}
          </p>
        ) : null}
        {report ? (
          <>
            <p className={cn("text-xs", STATUS_TEXT_CLASS[checkTone(report.status)])}>
              {checkSummary(report)}
              <span className="ml-2 tabular-nums text-muted-foreground">
                {formatBeijingTime(report.checked_at)}
              </span>
            </p>
            <div className="divide-y rounded-md border">
              {report.checks.map((check) => (
                <CheckRow key={check.name} check={check} />
              ))}
            </div>
          </>
        ) : !isPending && !isError ? (
          <p className="text-sm text-muted-foreground">
            点「运行自检」检查数据库 / 事件流 / 采集链路 / 撮合 / 调度器
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

export interface AnomalyCardProps {
  readonly thresholds: AdminRiskStatus["anomaly_thresholds"] | null;
}

function Rule({ label, value }: { readonly label: string; readonly value: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2 border-b border-dashed pb-1 last:border-0 sm:border-0 sm:pb-0">
      <span className="text-xs text-muted-foreground">{label}</span>
      <span className="tabular-nums">{value}</span>
    </div>
  );
}

export function AnomalyCard({ thresholds }: AnomalyCardProps) {
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle>异常暂停规则</CardTitle>
        <StatusBadge tone="neutral">只读</StatusBadge>
      </CardHeaderRow>
      <CardContent className="grid gap-2 text-sm sm:grid-cols-3">
        <Rule
          label="单笔金额"
          value={`¥${formatAmount(thresholds?.order_notional)}`}
        />
        <Rule
          label="每小时笔数"
          value={`${thresholds?.orders_per_hour ?? "-"} 笔`}
        />
        <Rule
          label="当日笔数"
          value={`${thresholds?.orders_per_day ?? "-"} 笔`}
        />
      </CardContent>
    </Card>
  );
}
