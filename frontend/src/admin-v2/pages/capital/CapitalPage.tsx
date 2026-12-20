/**
 * 管理后台 v2 · 本金池（T2.2，parity #3）。
 *
 * 旧页 `pages/admin/AdminCapitalPage.tsx`（241 行）的 v2 重写，口径对齐：
 * - 列表：用户（显示名 + principal id）/ 总本金 / 池中可用 / 已分配到账户 / 活跃账户；
 * - 筛选：关键字进 URL `?q=`（`useUrlListState`），同时匹配 display_name 与 principal_id；
 * - 发放：`FormDialog` 两字段（金额 > 0、备注必填、默认「管理员发放」），空金额失焦/提交
 *   才提示；错误字段下方 + 底部汇总，服务端错误经 `adminErrorMessage` 留在框内并保留输入；
 * - 不轮询：`refetchOnWindowFocus` + `LastUpdated` 手动刷新，发放成功后按
 *   `adminInvalidationKeys("capital.grant")` 失效并立即取新；
 * - 权限：读 `account:account:read`（路由守卫），发放按钮仅 `account:account:write` 可见。
 *
 * 明确不做：回收/提现（后端无能力）、不改发放接口。
 */
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  adminMeQueryOptions,
  grantAdminCapital,
  listAdminCapital,
  type AdminCapitalRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useUrlListState } from "../../api/use-url-list-state";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { GrantCapitalDialog } from "./GrantCapitalDialog";
import {
  capitalEmptyMessage,
  capitalOwnerFullName,
  capitalOwnerName,
  capitalRefreshFailureMessage,
  filterCapitalRows,
  formatCapitalAmount,
  grantFormErrorSummary,
  grantSuccessToast,
  INITIAL_GRANT_FORM,
  toGrantVariables,
  validateGrantField,
  validateGrantForm,
  type GrantField,
  type GrantFieldErrors,
  type GrantFormValues,
  type GrantVariables,
} from "./capital-model";

const CAPITAL_COLUMNS: readonly DataTableColumn<AdminCapitalRow>[] = [
  {
    id: "owner",
    header: "用户",
    cell: (row) => (
      <div className="min-w-0 space-y-0.5">
        <div className="truncate text-sm font-medium text-foreground">
          {capitalOwnerName(row)}
        </div>
        <div className="break-all font-mono text-xs text-muted-foreground">
          #{row.principal_id}
        </div>
      </div>
    ),
  },
  {
    id: "total",
    header: "总本金",
    align: "right",
    cell: (row) => (
      <span className="whitespace-nowrap tabular-nums">
        {formatCapitalAmount(row.total_capital)}
      </span>
    ),
  },
  {
    id: "available",
    header: "池中可用",
    align: "right",
    cell: (row) => (
      <span className="whitespace-nowrap font-medium tabular-nums">
        {formatCapitalAmount(row.available_capital)}
      </span>
    ),
  },
  {
    id: "allocated",
    header: "已分配到账户",
    align: "right",
    cell: (row) => (
      <span className="whitespace-nowrap tabular-nums text-muted-foreground">
        {formatCapitalAmount(row.allocated_capital)}
      </span>
    ),
  },
  {
    id: "activeAccounts",
    header: "活跃账户",
    align: "right",
    cell: (row) => (
      <span className="whitespace-nowrap tabular-nums">
        {row.active_accounts}
      </span>
    ),
  },
];

export function CapitalPage() {
  const { keyword: q, hasActiveFilters, setKeyword, reset } = useUrlListState();

  const capital = useQuery({
    queryKey: qk.capital.list(),
    queryFn: () => listAdminCapital(),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "account:account:write");

  const [grantTarget, setGrantTarget] = useState<AdminCapitalRow | null>(null);
  const [grantValues, setGrantValues] =
    useState<GrantFormValues>(INITIAL_GRANT_FORM);
  const [grantErrors, setGrantErrors] = useState<GrantFieldErrors>({});

  const grant = useAdminMutation<
    Awaited<ReturnType<typeof grantAdminCapital>>,
    GrantVariables
  >({
    mutationFn: (vars) =>
      grantAdminCapital({
        principal_id: vars.principal_id,
        amount: vars.amount,
        note: vars.note,
      }),
    invalidates: () => adminInvalidationKeys("capital.grant"),
    successToast: (_vars, result) =>
      grantSuccessToast(result.available_capital),
    toastOnError: false,
    onSuccess: () => {
      closeGrantDialog();
    },
  });

  const rows = useMemo(
    () => filterCapitalRows(capital.data?.items ?? [], q),
    [capital.data?.items, q],
  );

  const hasData = capital.data !== undefined;
  const isEmpty = rows.length === 0;
  const keyword = q.trim();
  const isFirstLoading = capital.isLoading && !hasData;
  const isUpdating = capital.isFetching && hasData;
  const staleError = capital.error && hasData ? capital.error : null;

  const readOnlyBadge = canWrite ? undefined : (
    <StatusBadge tone="neutral">
      {me.isError
        ? "只读 · 管理员权限加载失败"
        : me.isLoading
          ? "只读 · 权限校验中"
          : "只读 · 缺 account:account:write 权限"}
    </StatusBadge>
  );

  function closeGrantDialog() {
    grant.reset();
    setGrantTarget(null);
    setGrantValues(INITIAL_GRANT_FORM);
    setGrantErrors({});
  }

  const openGrantDialog = (row: AdminCapitalRow) => {
    grant.reset();
    setGrantTarget(row);
    setGrantValues(INITIAL_GRANT_FORM);
    setGrantErrors({});
  };

  const handleGrantOpenChange = (open: boolean) => {
    if (!open) closeGrantDialog();
  };

  const handleGrantChange = (field: GrantField, value: string) => {
    const next: GrantFormValues = { ...grantValues, [field]: value };
    setGrantValues(next);
    if (grant.isError) grant.reset();
    if (grantErrors[field] === undefined) return;
    const message = validateGrantField(field, next);
    setGrantErrors((current) => {
      const updated: { amount?: string; note?: string } = { ...current };
      if (message) updated[field] = message;
      else delete updated[field];
      return updated;
    });
  };

  const handleGrantBlur = (field: GrantField) => {
    const message = validateGrantField(field, grantValues);
    setGrantErrors((current) => {
      const updated: { amount?: string; note?: string } = { ...current };
      if (message) updated[field] = message;
      else delete updated[field];
      return updated;
    });
  };

  const handleGrantSubmit = () => {
    if (!grantTarget || grant.isPending) return;
    const errors = validateGrantForm(grantValues);
    setGrantErrors(errors);
    if (errors.amount || errors.note) return;
    const variables = toGrantVariables(grantTarget, grantValues);
    if (!variables) return;
    grant.mutate(variables);
  };

  const serverError = grant.isError ? adminErrorMessage(grant.error) : null;
  const dialogError =
    grantFormErrorSummary(grantErrors) ?? serverError ?? null;

  return (
    <div className="space-y-6" data-slot="capital-page">
      <PageHeader
        title="本金池"
        badges={readOnlyBadge}
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={capital.dataUpdatedAt ?? 0}
            isFetching={capital.isFetching}
            onRefresh={() => {
              void capital.refetch();
            }}
          />
        }
      />

      <FilterBar
        keyword={q}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索用户 / principal id"
        searchLabel="搜索本金池"
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            本金池
            {capital.data ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {rows.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <ErrorState
              inline
              message={capitalRefreshFailureMessage(staleError)}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void capital.refetch();
              }}
            />
          ) : null}
          {isUpdating ? <UpdatingNotice /> : null}
          {staleError ? (
            <StatusBadge tone="warning">非最新</StatusBadge>
          ) : null}
          <DataTable<AdminCapitalRow>
            columns={CAPITAL_COLUMNS}
            rows={rows}
            rowKey={(row) => row.principal_id}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (capital.error ?? undefined)}
            isEmpty={isEmpty}
            empty={{
              message: capitalEmptyMessage(q),
              actionLabel: keyword ? "清除搜索" : undefined,
              onClear: keyword ? () => setKeyword("") : undefined,
            }}
            onRetry={() => {
              void capital.refetch();
            }}
            rowActions={
              canWrite
                ? (row) => (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label={`给「${capitalOwnerFullName(row)}」发放本金`}
                      onClick={() => openGrantDialog(row)}
                    >
                      <Plus />
                      发放
                    </Button>
                  )
                : undefined
            }
            actionsHeader="操作"
            mobileLayout="cards"
            caption="用户本金池"
            unit="个"
          />
        </CardContent>
      </Card>

      <GrantCapitalDialog
        target={grantTarget}
        values={grantValues}
        errors={grantErrors}
        error={dialogError}
        isPending={grant.isPending}
        onOpenChange={handleGrantOpenChange}
        onChange={handleGrantChange}
        onBlur={handleGrantBlur}
        onSubmit={handleGrantSubmit}
      />
    </div>
  );
}

export default CapitalPage;
