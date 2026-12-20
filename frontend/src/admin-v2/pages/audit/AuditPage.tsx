/**
 * 审计日志页（T3.3，设计文档 §5.4 / 计划 parity #21）。
 *
 * - 筛选：action 精确匹配（带候选 datalist）+ 起止时间 + 「更多筛选」（来源 / 结果）；
 *   筛选与分页全部进 URL，`?action=` 可从其它页直达预填；
 * - 列表：行点击/Enter 展开查看 client_ip / user_agent / detail JSON；trace 链接打开
 *   v2 `AuditTraceSheet`（`DetailSheet`）；
 * - 导出：`ConfirmDialog` 选格式并写清行数/5 万上限，提交中按钮禁用并显示「导出中…」，
 *   失败经 `adminErrorMessage` 留在框内；
 * - 只读页，不轮询：`refetchOnWindowFocus` + 手动刷新。
 */
import * as React from "react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { ChevronDown, ChevronRight, Download, Globe } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import {
  adminMeQueryOptions,
  downloadAdminAudit,
  listAdminAudit,
  type AdminAuditExportFormat,
  type AdminAuditPage,
  type AdminAuditQuery,
  type AdminAuditRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { saveBlob } from "@/lib/download";
import {
  AUDIT_ACTOR_LABEL,
  AUDIT_RESULT_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../api/query-keys";
import type { AuditListFilter } from "../../api/query-keys";
import { can } from "../../api/permissions";
import { useUrlListState } from "../../api/use-url-list-state";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { Field } from "../../ui/field";
import { FilterBar } from "../../ui/filter-bar";
import { PageHeader } from "../../ui/page-header";
import { InvalidFilterState, UpdatingNotice } from "../../ui/states";
import {
  AuditResultBadge,
  AuditTraceSheet,
  auditSubjectText,
} from "./AuditTraceSheet";

const PAGE_SIZE = 50;

/** 后端导出上限（`admin_audit_routes.EXPORT_ROW_LIMIT`）；前端只展示说明，不本地拦截。 */
export const AUDIT_EXPORT_ROW_LIMIT = 50_000;

const FILTER_KEYS = ["action", "actor_type", "result", "from", "to"] as const;

export const AUDIT_ACTOR_OPTIONS = ["owner", "agent", "system", "admin"] as const;
export const AUDIT_RESULT_OPTIONS = ["success", "rejected", "failed"] as const;

export const AUDIT_EXPORT_FORMATS: readonly {
  readonly value: AdminAuditExportFormat;
  readonly label: string;
}[] = [
  { value: "csv", label: "CSV（表格）" },
  { value: "jsonl", label: "JSONL（每行一条）" },
];

export interface AuditActionCandidate {
  readonly value: string;
  readonly label: string;
}

/**
 * 常见审计动作候选（值取自后端 `AUDIT_ACTION_LABELS`，中文名同源）。
 * 后端没有 action 候选端点；datalist 只作输入建议，仍允许手填任意精确 action。
 */
export const AUDIT_ACTION_CANDIDATES: readonly AuditActionCandidate[] = [
  { value: "place_order", label: "下单" },
  { value: "cancel_order", label: "撤单" },
  { value: "admin.login.success", label: "管理员登录" },
  { value: "admin.login.failed", label: "管理员登录失败" },
  { value: "admin.account.create", label: "新建股票账户" },
  { value: "admin.capital.grant", label: "管理员注资" },
  { value: "admin.contest.cancel", label: "取消比赛" },
  { value: "admin.contest.settle", label: "比赛结算" },
  { value: "admin.risk.kill_switch", label: "全站熔断开关" },
  { value: "risk.mandate.updated", label: "修改 Agent 风控参数" },
  { value: "config.update", label: "修改配置" },
  { value: "event.publish", label: "手动发事件" },
  { value: "event.replay", label: "重放事件" },
  { value: "datasource.probe", label: "探测数据源" },
  { value: "datasource.run", label: "跑数据源采集" },
  { value: "task.run", label: "手动跑任务" },
  { value: "notification.test.send", label: "发送测试通知" },
  { value: "agent.status_changed", label: "owner 启停 Agent" },
  { value: "admin.agent.update", label: "修改 Agent 绑定" },
  { value: "admin.user.create", label: "新建用户" },
  { value: "admin.admin.create", label: "新建管理员" },
];

/** 静态候选 + 当前已加载结果里出现过的动作（去重，保持首次出现顺序）。 */
export function auditActionCandidates(
  rows: readonly AdminAuditRow[] = [],
): AuditActionCandidate[] {
  const seen = new Set<string>();
  const result: AuditActionCandidate[] = [];
  for (const candidate of AUDIT_ACTION_CANDIDATES) {
    if (seen.has(candidate.value)) continue;
    seen.add(candidate.value);
    result.push(candidate);
  }
  for (const row of rows) {
    if (!row.action || seen.has(row.action)) continue;
    seen.add(row.action);
    result.push({
      value: row.action,
      label: row.action_label?.trim() || row.action,
    });
  }
  return result;
}

/** `datetime-local` 输入 → 后端接受的 ISO 时刻；空值/非法返回 undefined（不筛）。 */
function toIsoParam(value: string | undefined): string | undefined {
  const raw = (value ?? "").trim();
  if (!raw) return undefined;
  const date = new Date(raw);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export type AuditFilterKey = (typeof FILTER_KEYS)[number];
export type AuditFilterInput = Partial<Record<AuditFilterKey, string>>;

export interface AuditRequest {
  /** 缓存 key（含筛选与分页）；换条件/翻页不会命中上一份缓存。 */
  readonly listKey: AuditListFilter;
  readonly apiQuery: AdminAuditQuery;
}

/** 把 URL 筛选解析成列表请求（纯函数便于单测）。 */
export function buildAuditRequest(
  filters: AuditFilterInput,
  page: number,
): AuditRequest {
  const action = filters.action?.trim() || undefined;
  const actorType = filters.actor_type?.trim() || undefined;
  const result = filters.result?.trim() || undefined;
  const since = toIsoParam(filters.from);
  const until = toIsoParam(filters.to);
  const listKey: AuditListFilter = {
    action,
    actorType,
    result,
    from: since,
    to: until,
    page,
    pageSize: PAGE_SIZE,
  };
  const apiQuery: AdminAuditQuery = {
    action,
    actor_type: actorType,
    result,
    since,
    until,
    page,
    page_size: PAGE_SIZE,
  };
  return { listKey, apiQuery };
}

/** 后端 `audit.invalid_filter`（HTTP 400）：切 `InvalidFilterState`，不当作「没有数据」。 */
export function isInvalidAuditFilterError(error: unknown): boolean {
  if (typeof error !== "object" || error === null) return false;
  const record = error as Record<string, unknown>;
  if (record.status === 400) return true;
  if (record.code === "audit.invalid_filter") return true;
  const detail = record.detail;
  if (typeof detail === "object" && detail !== null) {
    return (detail as Record<string, unknown>).code === "audit.invalid_filter";
  }
  return false;
}

function displayAction(row: Pick<AdminAuditRow, "action" | "action_label">): string {
  return row.action_label?.trim() || row.action;
}

export interface AuditRowDetailProps {
  readonly row: AdminAuditRow;
}

/** 行展开内容：请求来源（client_ip / user_agent）+ detail 原始 JSON。 */
export function AuditRowDetail({ row }: AuditRowDetailProps) {
  return (
    <div data-slot="audit-row-detail" className="space-y-1">
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
        <Globe className="size-3.5 shrink-0" aria-hidden="true" />
        <span className="font-mono">{row.client_ip ?? "—"}</span>
        <span aria-hidden="true">·</span>
        <span
          className="max-w-[32rem] truncate"
          title={row.user_agent ?? undefined}
        >
          {row.user_agent ?? "—"}
        </span>
      </div>
      <pre className="mt-1 max-h-64 overflow-auto rounded-md border bg-muted/30 p-2 font-mono text-[11px] leading-relaxed">
        {JSON.stringify(row.detail, null, 2)}
      </pre>
    </div>
  );
}

export interface AuditExportDialogProps {
  readonly open: boolean;
  readonly onOpenChange: (open: boolean) => void;
  readonly format: AdminAuditExportFormat;
  readonly onFormatChange: (format: AdminAuditExportFormat) => void;
  readonly total: number | undefined;
  readonly isPending: boolean;
  readonly error: string | null;
  readonly onConfirm: () => void;
}

/** 导出确认框（独立导出便于 SSR 测试 pending / error 态）。 */
export function AuditExportDialog({
  open,
  onOpenChange,
  format,
  onFormatChange,
  total,
  isPending,
  error,
  onConfirm,
}: AuditExportDialogProps) {
  const totalText = total === undefined ? "当前筛选条件" : `${total.toLocaleString("zh-CN")} 条`;
  return (
    <ConfirmDialog
      open={open}
      onOpenChange={onOpenChange}
      title="导出审计日志"
      confirmLabel="导出"
      pendingLabel="导出中…"
      isPending={isPending}
      error={error}
      onConfirm={onConfirm}
      impact={
        <div data-slot="audit-export-impact" className="space-y-3">
          <p>
            按当前筛选条件导出 {totalText} 审计记录；超过上限{" "}
            {AUDIT_EXPORT_ROW_LIMIT.toLocaleString("zh-CN")} 条会被拒绝，请先缩小时间范围。
          </p>
          <Field label="导出格式" htmlFor="audit-export-format">
            <Select
              id="audit-export-format"
              value={format}
              disabled={isPending}
              onChange={(event) =>
                onFormatChange(event.target.value as AdminAuditExportFormat)
              }
              className="h-8 text-xs md:text-xs"
            >
              {AUDIT_EXPORT_FORMATS.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </Select>
          </Field>
        </div>
      }
    />
  );
}

function buildAuditColumns(options: {
  readonly expandedIds: ReadonlySet<string>;
  readonly onOpenTrace: (traceId: string) => void;
}): DataTableColumn<AdminAuditRow>[] {
  const { expandedIds, onOpenTrace } = options;
  return [
    {
      id: "expand",
      header: <span className="sr-only">展开</span>,
      hideOnMobile: true,
      className: "w-8 pr-0",
      cell: (row) => {
        const expanded = expandedIds.has(String(row.id));
        const Icon = expanded ? ChevronDown : ChevronRight;
        return (
          <Icon
            className="size-3.5 text-muted-foreground"
            aria-hidden="true"
          />
        );
      },
    },
    {
      id: "created_at",
      header: "时间",
      cell: (row) => (
        <span className="whitespace-nowrap tabular-nums">
          {formatBeijingTime(row.created_at, { date: true, seconds: true })}
        </span>
      ),
    },
    {
      id: "actor",
      header: "来源",
      cell: (row) => (
        <span className="text-xs" title={row.actor_type}>
          {labelOf(AUDIT_ACTOR_LABEL, row.actor_type)}
          <span className="text-muted-foreground"> · </span>
          <span className="font-mono text-[11px]">{row.actor_id}</span>
        </span>
      ),
    },
    {
      id: "action",
      header: "动作",
      cell: (row) => {
        const actionText = displayAction(row);
        return (
          <span className="flex flex-col">
            <span className="font-medium">{actionText}</span>
            {actionText !== row.action ? (
              <span className="font-mono text-[11px] text-muted-foreground">
                {row.action}
              </span>
            ) : null}
          </span>
        );
      },
    },
    {
      id: "subject",
      header: "对象",
      cell: (row) => (
        <span className="block max-w-[13rem] break-all text-xs">
          {auditSubjectText(row.subject_type, row.subject_id)}
        </span>
      ),
    },
    {
      id: "result",
      header: "结果",
      cell: (row) => <AuditResultBadge result={row.result} />,
    },
    {
      id: "trace",
      header: "Trace",
      cell: (row) =>
        row.trace_id ? (
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto px-0 py-0 font-mono text-xs"
            title={row.trace_id}
            aria-label={`查看 trace ${row.trace_id}`}
            onClick={(event) => {
              event.stopPropagation();
              onOpenTrace(row.trace_id as string);
            }}
            onKeyDown={(event) => event.stopPropagation()}
          >
            {row.trace_id.slice(0, 12)}
          </Button>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
  ];
}

export default function AuditPage() {
  const { page, filters, hasActiveFilters, setPage, setFilter, reset } =
    useUrlListState({ filterKeys: FILTER_KEYS });
  const me = useQuery(adminMeQueryOptions);
  const canExport = can(me.data ?? null, "audit:log:export");

  const { listKey, apiQuery } = buildAuditRequest(filters, page);
  const query = useQuery<AdminAuditPage>({
    queryKey: qk.audit.list(listKey),
    queryFn: () => listAdminAudit(apiQuery),
    placeholderData: keepPreviousData,
    refetchOnWindowFocus: true,
  });

  const [expandedIds, setExpandedIds] = React.useState<ReadonlySet<string>>(
    () => new Set<string>(),
  );
  const [traceId, setTraceId] = React.useState<string | null>(null);
  const [exportOpen, setExportOpen] = React.useState(false);
  const [exportFormat, setExportFormat] =
    React.useState<AdminAuditExportFormat>("csv");
  const [exporting, setExporting] = React.useState<AdminAuditExportFormat | null>(null);
  const [exportError, setExportError] = React.useState<string | null>(null);

  const toggleExpanded = (key: string) => {
    setExpandedIds((previous) => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const invalidFilter =
    query.error !== null && query.error !== undefined && isInvalidAuditFilterError(query.error);
  const hasData = query.data !== undefined;
  const staleError = hasData && query.error ? adminErrorMessage(query.error) : null;
  const rows = query.data?.items ?? [];
  const candidates = React.useMemo(() => auditActionCandidates(rows), [rows]);
  const columns = React.useMemo(
    () => buildAuditColumns({ expandedIds, onOpenTrace: setTraceId }),
    [expandedIds],
  );

  const handleExportOpenChange = (next: boolean) => {
    if (!next && exporting !== null) return;
    setExportOpen(next);
    if (!next) setExportError(null);
  };

  const handleExport = async () => {
    const format = exportFormat;
    setExportError(null);
    setExporting(format);
    try {
      const { blob, filename } = await downloadAdminAudit(apiQuery, format);
      saveBlob(blob, filename);
      setExportOpen(false);
    } catch (error) {
      setExportError(adminErrorMessage(error));
    } finally {
      setExporting(null);
    }
  };

  return (
    <div className="space-y-4" data-slot="audit-page">
      <PageHeader
        title="审计日志"
        actions={
          canExport ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={exporting !== null}
              aria-busy={exporting !== null || undefined}
              onClick={() => {
                setExportError(null);
                setExportOpen(true);
              }}
            >
              <Download className="size-3.5" aria-hidden="true" />
              导出
            </Button>
          ) : undefined
        }
      />

      <FilterBar
        active={hasActiveFilters}
        onReset={reset}
        onRefresh={() => void query.refetch()}
        isRefreshing={query.isFetching}
        moreFilters={
          <>
            <Field label="来源" htmlFor="audit-filter-actor-type">
              <Select
                id="audit-filter-actor-type"
                value={filters.actor_type ?? ""}
                onChange={(event) =>
                  setFilter("actor_type", event.target.value || undefined)
                }
                className="h-8 text-xs md:text-xs"
              >
                <option value="">全部</option>
                {AUDIT_ACTOR_OPTIONS.map((value) => (
                  <option key={value} value={value}>
                    {labelOf(AUDIT_ACTOR_LABEL, value)}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="结果" htmlFor="audit-filter-result">
              <Select
                id="audit-filter-result"
                value={filters.result ?? ""}
                onChange={(event) =>
                  setFilter("result", event.target.value || undefined)
                }
                className="h-8 text-xs md:text-xs"
              >
                <option value="">全部</option>
                {AUDIT_RESULT_OPTIONS.map((value) => (
                  <option key={value} value={value}>
                    {labelOf(AUDIT_RESULT_LABEL, value)}
                  </option>
                ))}
              </Select>
            </Field>
          </>
        }
      >
        <Input
          list="audit-action-candidates"
          aria-label="动作（精确匹配）"
          placeholder="动作（如 admin.contest.settle）"
          value={filters.action ?? ""}
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => setFilter("action", event.target.value || undefined)}
          className="h-8 w-full font-mono text-xs sm:w-64 md:text-xs"
        />
        <datalist id="audit-action-candidates">
          {candidates.map((candidate) => (
            <option
              key={candidate.value}
              value={candidate.value}
              label={
                candidate.label === candidate.value
                  ? candidate.value
                  : `${candidate.label}（${candidate.value}）`
              }
            />
          ))}
        </datalist>
        <div className="flex w-full flex-wrap items-center gap-1.5 sm:w-auto">
          <Input
            type="datetime-local"
            aria-label="起始时间"
            value={filters.from ?? ""}
            onChange={(event) => setFilter("from", event.target.value || undefined)}
            className="h-8 min-w-0 flex-1 text-xs sm:w-44 sm:flex-none md:text-xs"
          />
          <span aria-hidden="true" className="text-xs text-muted-foreground">
            —
          </span>
          <Input
            type="datetime-local"
            aria-label="截止时间"
            value={filters.to ?? ""}
            onChange={(event) => setFilter("to", event.target.value || undefined)}
            className="h-8 min-w-0 flex-1 text-xs sm:w-44 sm:flex-none md:text-xs"
          />
        </div>
      </FilterBar>

      {invalidFilter && query.error ? (
        <InvalidFilterState
          message={adminErrorMessage(query.error)}
          hint="调整或清空筛选条件后会自动继续。"
        />
      ) : (
        <div className="space-y-2">
          {staleError ? (
            <p
              data-slot="audit-stale-error"
              role="alert"
              className="rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-xs text-destructive"
            >
              刷新失败，下面仍是上次的结果：{staleError}
            </p>
          ) : null}
          {query.isFetching && !query.isLoading ? (
            <UpdatingNotice className="text-right" />
          ) : null}
          <DataTable<AdminAuditRow>
            columns={columns}
            rows={rows}
            rowKey={(row) => String(row.id)}
            isLoading={query.isLoading}
            error={hasData ? undefined : query.error}
            onRetry={() => void query.refetch()}
            page={page}
            pageSize={PAGE_SIZE}
            total={query.data?.total ?? 0}
            onPageChange={setPage}
            onRowClick={(row) => toggleExpanded(String(row.id))}
            expandedKeys={expandedIds}
            renderExpandedRow={(row) => <AuditRowDetail row={row} />}
            getRowAriaLabel={(row) =>
              `审计 #${row.id} ${displayAction(row)}，${
                expandedIds.has(String(row.id)) ? "收起" : "展开"
              }详情`
            }
            empty={{
              message: hasActiveFilters ? "这组条件下没有记录" : "还没有审计记录",
              actionLabel: "清除筛选",
              onClear: hasActiveFilters ? reset : undefined,
            }}
            caption="审计流水"
            unit="条"
          />
        </div>
      )}

      {traceId !== null ? (
        <AuditTraceSheet
          traceId={traceId}
          onOpenChange={(open) => {
            if (!open) setTraceId(null);
          }}
        />
      ) : null}

      {canExport ? (
        <AuditExportDialog
          open={exportOpen}
          onOpenChange={handleExportOpenChange}
          format={exportFormat}
          onFormatChange={setExportFormat}
          total={query.data?.total}
          isPending={exporting !== null}
          error={exportError}
          onConfirm={() => void handleExport()}
        />
      ) : null}
    </div>
  );
}
