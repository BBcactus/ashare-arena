import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, UpdatingNotice } from "@/components/market/data-state";
import { Fragment, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Download, Globe } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Pagination } from "@/components/ui/pagination";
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
  downloadAdminAudit,
  listAdminAudit,
  type AdminAuditExportFormat,
  type AdminAuditQuery,
  type AdminAuditRow,
} from "@/lib/admin-api";
import { saveBlob } from "@/lib/download";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  AUDIT_ACTOR_LABEL,
  AUDIT_RESULT_LABEL,
  AUDIT_SUBJECT_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { activatableRowClass, rowActivationKeyDown } from "@/lib/table-row-activation";
import { cn } from "@/lib/utils";

import { AdminAuditTraceSheet } from "./AdminAuditTraceSheet";

// 选项从 labels.ts 的 Record 派生：漏一个枚举值编译就红，不在这里手抄
const ACTOR_TYPES = [
  { value: "", label: "全部" },
  ...Object.entries(AUDIT_ACTOR_LABEL).map(([value, label]) => ({ value, label })),
];

const RESULTS = [
  { value: "", label: "全部" },
  ...Object.entries(AUDIT_RESULT_LABEL).map(([value, label]) => ({ value, label })),
];

interface Filters {
  action: string;
  actor_type: string;
  result: string;
  since: string;
  until: string;
}

const EMPTY_FILTERS: Filters = {
  action: "",
  actor_type: "",
  result: "",
  since: "",
  until: "",
};

/** `datetime-local` 给的是本地墙上时间，转成后端要的 UTC ISO。 */
function toIso(value: string): string | undefined {
  return value ? new Date(value).toISOString() : undefined;
}

export function AdminAuditPage() {
  const [filters, setFilters] = useState<Filters>(EMPTY_FILTERS);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [traceId, setTraceId] = useState<string | null>(null);
  const [exporting, setExporting] = useState<AdminAuditExportFormat | null>(null);
  const [exportError, setExportError] = useState<string | null>(null);

  const me = useQuery(adminMeQueryOptions);
  const canExport = Boolean(
    me.data &&
      (me.data.permissions.includes("*") ||
        me.data.permissions.includes("audit:log:export"))
  );

  const update = (patch: Partial<Filters>) => {
    setFilters((prev) => ({ ...prev, ...patch }));
    setPage(1);
  };

  const query: AdminAuditQuery = {
    action: filters.action.trim() || undefined,
    actor_type: filters.actor_type || undefined,
    result: filters.result || undefined,
    since: toIso(filters.since),
    until: toIso(filters.until),
    page,
    page_size: pageSize,
  };

  const audit = useQuery({
    queryKey: ["admin", "audit", query],
    queryFn: () => listAdminAudit(query),
    placeholderData: (prev) => prev,
  });

  const exportAudit = async (format: AdminAuditExportFormat) => {
    setExporting(format);
    setExportError(null);
    try {
      const { blob, filename } = await downloadAdminAudit(query, format);
      saveBlob(blob, filename);
    } catch (error) {
      setExportError(adminErrorMessage(error));
    } finally {
      setExporting(null);
    }
  };

  const items = audit.data?.items ?? [];
  const filtered =
    filters.action !== "" ||
    filters.actor_type !== "" ||
    filters.result !== "" ||
    filters.since !== "" ||
    filters.until !== "";
  const resetFilters = () => {
    setFilters(EMPTY_FILTERS);
    setPage(1);
  };

  return (
    <div className="space-y-4">
      <PageHeader title="审计日志" />
      <div className="flex flex-wrap items-center gap-2">
        <Input
          className="h-8 w-44"
          value={filters.action}
          placeholder="动作（如 agent.status_changed）"
          aria-label="动作精确匹配（如 agent.status_changed）"
          onChange={(event) => update({ action: event.target.value })}
        />
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.since}
          aria-label="起始时间"
          onChange={(event) => update({ since: event.target.value })}
        />
        <span className="text-xs text-muted-foreground">—</span>
        <Input
          className="h-8 w-44"
          type="datetime-local"
          value={filters.until}
          aria-label="截止时间"
          onChange={(event) => update({ until: event.target.value })}
        />
        <FilterGroup
          options={ACTOR_TYPES}
          value={filters.actor_type}
          onSelect={(value) => update({ actor_type: value })}
        />
        <FilterGroup
          options={RESULTS}
          value={filters.result}
          onSelect={(value) => update({ result: value })}
        />
        {filtered ? (
          <Button size="sm" variant="ghost" onClick={resetFilters}>
            清除筛选
          </Button>
        ) : null}
        {canExport ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button size="sm" variant="outline" className="ml-auto" disabled={exporting !== null}>
                <Download className="size-3.5" />
                {exporting ? "导出中" : "导出"}
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              <DropdownMenuItem onSelect={() => void exportAudit("csv")}>
                CSV（Excel）
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={() => void exportAudit("jsonl")}>
                JSONL
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : null}
      </div>

      {exportError ? (
        <p role="alert" className="text-xs text-destructive">
          导出失败：{exportError}
        </p>
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            审计流水
            {audit.data ? (
              <span className="ml-1.5 font-normal text-muted-foreground tabular-nums">
                {audit.data.total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {audit.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-40 w-full" />
            </div>
          ) : audit.error && items.length === 0 ? (
            <ErrorState message={adminErrorMessage(audit.error)} onRetry={() => void audit.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState
              message={filtered ? "这组条件下没有记录" : "还没有审计记录"}
              onClear={filtered ? resetFilters : undefined}
            />
          ) : (
            <>
            {audit.error ? (
              <div className="px-4 pt-3">
                <ErrorState
                  inline
                  message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(audit.error)}`}
                  onRetry={() => void audit.refetch()}
                />
              </div>
            ) : audit.isFetching ? (
              <UpdatingNotice className="px-4 pt-2" />
            ) : null}
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>时间</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>动作</TableHead>
                  <TableHead>对象</TableHead>
                  <TableHead>结果</TableHead>
                  <TableHead>trace</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((row) => (
                  <Fragment key={row.id}>
                    <TableRow
                      className={activatableRowClass}
                      tabIndex={0}
                      aria-expanded={expanded === row.id}
                      onClick={() =>
                        setExpanded(expanded === row.id ? null : row.id)
                      }
                      onKeyDown={rowActivationKeyDown(() =>
                        setExpanded(expanded === row.id ? null : row.id)
                      )}
                    >
                      <TableCell className="whitespace-nowrap tabular-nums text-muted-foreground">
                        {formatBeijingTime(row.created_at, {
                          date: true,
                          seconds: true,
                        })}
                      </TableCell>
                      <TableCell className="text-sm" title={row.actor_type}>
                        {labelOf(AUDIT_ACTOR_LABEL, row.actor_type)}
                        <span className="text-muted-foreground">
                          {" "}
                          · {row.actor_id}
                        </span>
                      </TableCell>
                      <TableCell className="text-sm">
                        {row.action_label ?? row.action}
                        {row.action_label ? (
                          <span className="ml-1.5 font-mono text-[11px] text-muted-foreground">
                            {row.action}
                          </span>
                        ) : null}
                      </TableCell>
                      <TableCell
                        className="text-sm text-muted-foreground"
                        title={row.subject_type ?? undefined}
                      >
                        {subjectOf(row)}
                      </TableCell>
                      <TableCell>
                        <ResultBadge result={row.result} />
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {row.trace_id ? (
                          <Button
                            variant="link"
                            size="sm"
                            className="h-auto p-0 font-mono text-xs"
                            title={row.trace_id}
                            onClick={(event) => {
                              event.stopPropagation();
                              setTraceId(row.trace_id);
                            }}
                          >
                            {row.trace_id.slice(0, 12)}
                          </Button>
                        ) : (
                          "—"
                        )}
                      </TableCell>
                    </TableRow>
                    {expanded === row.id ? (
                      <TableRow>
                        <TableCell colSpan={6} className="bg-muted/40">
                          <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                            <Globe className="size-3" />
                            <span className="font-mono">
                              {row.client_ip ?? "—"}
                            </span>
                            <span>·</span>
                            <span
                              className="max-w-[32rem] truncate"
                              title={row.user_agent ?? undefined}
                            >
                              {row.user_agent ?? "—"}
                            </span>
                          </div>
                          <pre className="mt-1 max-h-64 overflow-auto text-[11px] leading-relaxed">
                            {JSON.stringify(row.detail, null, 2)}
                          </pre>
                        </TableCell>
                      </TableRow>
                    ) : null}
                  </Fragment>
                ))}
              </TableBody>
            </Table>
            </>
          )}
          {audit.data ? (
            <div className="px-4 pb-3 pt-1">
              <Pagination
                pagination={{
                  page: audit.data.page,
                  page_size: audit.data.page_size,
                  total: audit.data.total,
                  total_pages: audit.data.total_pages,
                }}
                onChange={setPage}
                onPageSizeChange={(size) => {
                  setPageSize(size);
                  setPage(1);
                }}
              />
            </div>
          ) : null}
        </div></CardContent>
      </Card>

      <AdminAuditTraceSheet
        traceId={traceId}
        onClose={() => setTraceId(null)}
      />
    </div>
  );
}

function subjectOf(row: AdminAuditRow): string {
  if (!row.subject_type) return "—";
  const name = labelOf(AUDIT_SUBJECT_LABEL, row.subject_type);
  return row.subject_id ? `${name} #${row.subject_id}` : name;
}

function ResultBadge({ result }: { result: string }) {
  const ok = result === "success";
  return (
    <Badge
      variant={ok ? "secondary" : "outline"}
      className={cn("text-[10px] font-normal", !ok && "text-destructive")}
    >
      {labelOf(AUDIT_RESULT_LABEL, result)}
    </Badge>
  );
}

function FilterGroup({
  options,
  value,
  onSelect,
}: {
  options: { value: string; label: string }[];
  value: string;
  onSelect: (value: string) => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1">
      {options.map((option) => (
        <Button
          key={option.value || "all"}
          size="sm"
          variant={value === option.value ? "secondary" : "ghost"}
          onClick={() => onSelect(option.value)}
        >
          {option.label}
        </Button>
      ))}
    </div>
  );
}
