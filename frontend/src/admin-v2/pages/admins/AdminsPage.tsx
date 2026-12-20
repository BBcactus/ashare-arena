/**
 * 管理后台 v2 · 管理员账号页（T3.4，parity #22 / 旧 `pages/admin/AdminAdminsPage.tsx`）。
 *
 * - 只读视角同旧页：管理员（用户名 + 我 + 显示名）、角色、状态（含锁定）、最近登录、创建；
 * - 列表关键字（用户名 / 显示名 / 中文角色名）+ 客户端分页，URL 状态（`?q=&page=`）；
 * - 行操作收进 `⋯` 菜单：编辑为主操作，重置密码 / 强制下线 / 删除进菜单；
 * - 「不能删除自己」「不能删除最后一个启用中的超管」在菜单项内可见并写入 aria-label；
 * - 新建 / 编辑用 `FormDialog`（密码 type=password + 显示切换；最后超管锁定降级/停用 + 原因）；
 * - 重置密码 / 强制下线 / 删除用 `ConfirmDialog`（删除输用户名），错误显示在触发弹窗内；
 * - 一次性凭据只存 React 内存 state，关闭即清空，不进 URL / 缓存 / 日志；
 * - 不轮询：`refetchOnWindowFocus` + `LastUpdated` 手动刷新，写操作后立即失效重取。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { MoreHorizontal, Plus } from "lucide-react";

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
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  adminMeQueryOptions,
  listManagedAdmins,
  type ManagedAdmin,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";

import { qk } from "../../api/query-keys";
import { useUrlListState } from "../../api/use-url-list-state";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  AdminCredentialDialog,
  CreateAdminDialog,
  DeleteAdminDialog,
  EditAdminDialog,
  ForceLogoutAdminDialog,
  ResetAdminPasswordDialog,
} from "./AdminDialogs";
import {
  ADMINS_PAGE_SIZE,
  activeSuperAdminCount,
  adminRoleName,
  adminStatusLabel,
  adminStatusTone,
  adminsEmptyMessage,
  deleteBlockedReason,
  filterManagedAdmins,
  isSelfAdmin,
  paginateManagedAdmins,
  type AdminCredential,
} from "./admins-model";

const ADMINS_LIST_QUERY_KEY = qk.admins.list();

function formatLocal(value: string | null | undefined): string {
  return formatBeijingTime(value, { date: true, seconds: false });
}

export function AdminsPage() {
  const {
    page,
    keyword: q,
    hasActiveFilters,
    setPage,
    setKeyword,
    reset,
  } = useUrlListState({ keywordParam: "q" });

  const admins = useQuery({
    queryKey: ADMINS_LIST_QUERY_KEY,
    queryFn: () => listManagedAdmins(),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const me = useQuery(adminMeQueryOptions);
  const selfAdminId = me.data?.admin.id ?? null;

  const [createOpen, setCreateOpen] = React.useState(false);
  const [editTarget, setEditTarget] = React.useState<ManagedAdmin | null>(null);
  const [resetTarget, setResetTarget] = React.useState<ManagedAdmin | null>(
    null,
  );
  const [forceLogoutTarget, setForceLogoutTarget] =
    React.useState<ManagedAdmin | null>(null);
  const [deleteTarget, setDeleteTarget] = React.useState<ManagedAdmin | null>(
    null,
  );
  /** 一次性明文凭据：只活在内存 state，关闭即清空（不进 URL / 缓存 / 日志）。 */
  const [credential, setCredential] = React.useState<AdminCredential | null>(
    null,
  );

  const allAdmins = React.useMemo(
    () => admins.data?.items ?? [],
    [admins.data],
  );
  const roles = React.useMemo(() => admins.data?.roles ?? [], [admins.data]);
  const filteredAdmins = React.useMemo(
    () => filterManagedAdmins(allAdmins, q),
    [allAdmins, q],
  );
  const slice = React.useMemo(
    () => paginateManagedAdmins(filteredAdmins, page),
    [filteredAdmins, page],
  );
  const activeSuperAdmins = React.useMemo(
    () => activeSuperAdminCount(allAdmins),
    [allAdmins],
  );

  const hasData = admins.data !== undefined;
  const isFirstLoading = admins.isLoading && !hasData;
  const isUpdating = admins.isFetching && hasData;
  const staleError = admins.error && hasData ? admins.error : null;
  const isEmpty = slice.items.length === 0;

  const columns: DataTableColumn<ManagedAdmin>[] = [
    {
      id: "admin",
      header: "管理员",
      cell: (admin) => (
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-sm font-medium text-foreground">
              {admin.username}
            </span>
            {isSelfAdmin(admin, selfAdminId) ? (
              <StatusBadge tone="info">我</StatusBadge>
            ) : null}
          </div>
          {admin.display_name ? (
            <div className="text-xs text-muted-foreground">
              {admin.display_name}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      id: "role",
      header: "角色",
      cell: (admin) => (
        <div className="min-w-0 space-y-1">
          <div className="text-sm text-foreground">
            {adminRoleName(admin.role)}
          </div>
          {admin.role_description ? (
            <div className="text-xs text-muted-foreground">
              {admin.role_description}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (admin) => (
        <div className="space-y-1">
          <StatusBadge tone={adminStatusTone(admin.status)}>
            {adminStatusLabel(admin.status)}
          </StatusBadge>
          {admin.locked_until ? (
            <div className="text-xs tabular-nums text-muted-foreground">
              锁定至 {formatLocal(admin.locked_until)}
            </div>
          ) : null}
        </div>
      ),
    },
    {
      id: "lastLogin",
      header: "最近登录",
      cell: (admin) => (
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatLocal(admin.last_login_at)}
        </span>
      ),
    },
    {
      id: "created",
      header: "创建",
      cell: (admin) => (
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatLocal(admin.created_at)}
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-6" data-slot="admins-page">
      <PageHeader
        title="管理员账号"
        purpose="后台管理员、角色与登录会话。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={admins.dataUpdatedAt ?? 0}
            isFetching={admins.isFetching}
            onRefresh={() => {
              void admins.refetch();
            }}
          />
        }
        actions={
          <Button type="button" onClick={() => setCreateOpen(true)}>
            <Plus aria-hidden="true" />
            新建管理员
          </Button>
        }
      />

      <FilterBar
        keyword={q}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索用户名 / 显示名 / 角色"
        searchLabel="搜索管理员"
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
        onRefresh={() => {
          void admins.refetch();
        }}
        isRefreshing={admins.isFetching}
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            管理员
            {hasData ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {slice.total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <ErrorState
              inline
              message={`刷新失败，当前显示的是上次结果：${adminErrorMessage(staleError)}`}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void admins.refetch();
              }}
            />
          ) : null}
          {isUpdating ? <UpdatingNotice /> : null}
          {staleError ? (
            <StatusBadge tone="warning">非最新</StatusBadge>
          ) : null}
          <DataTable<ManagedAdmin>
            columns={columns}
            rows={slice.items}
            rowKey={(admin) => admin.id}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (admins.error ?? undefined)}
            isEmpty={isEmpty}
            empty={{
              message: adminsEmptyMessage(q),
              actionLabel: hasActiveFilters ? "清除搜索" : undefined,
              onClear: hasActiveFilters ? reset : undefined,
            }}
            page={slice.page}
            pageSize={ADMINS_PAGE_SIZE}
            total={slice.total}
            onPageChange={setPage}
            onRetry={() => {
              void admins.refetch();
            }}
            rowActions={(admin) => {
              const blockedReason = deleteBlockedReason(
                admin,
                selfAdminId,
                activeSuperAdmins,
              );
              return (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      size="icon"
                      variant="ghost"
                      className="size-8"
                      aria-label={`管理员 ${admin.username} 的操作`}
                    >
                      <MoreHorizontal
                        className="size-4"
                        aria-hidden="true"
                      />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent align="end">
                    <DropdownMenuItem
                      aria-label={`编辑 ${admin.username}`}
                      onSelect={() => setEditTarget(admin)}
                    >
                      编辑
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                      aria-label={`重置密码 ${admin.username}`}
                      onSelect={() => setResetTarget(admin)}
                    >
                      重置密码
                    </DropdownMenuItem>
                    <DropdownMenuItem
                      aria-label={`强制下线 ${admin.username}`}
                      onSelect={() => setForceLogoutTarget(admin)}
                    >
                      强制下线
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                      disabled={blockedReason !== undefined}
                      title={blockedReason}
                      aria-label={
                        blockedReason
                          ? `删除 ${admin.username}（${blockedReason}）`
                          : `删除 ${admin.username}`
                      }
                      className="text-destructive focus:text-destructive"
                      onSelect={() => {
                        if (blockedReason) return;
                        setDeleteTarget(admin);
                      }}
                    >
                      <span className="shrink-0">删除</span>
                      {blockedReason ? (
                        <span
                          data-slot="admin-action-reason"
                          className="ml-auto max-w-[170px] text-right text-[11px] leading-tight text-muted-foreground"
                        >
                          {blockedReason}
                        </span>
                      ) : null}
                    </DropdownMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              );
            }}
            actionsHeader="操作"
            mobileLayout="cards"
            caption="管理员账号列表"
          />
        </CardContent>
      </Card>

      <CreateAdminDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        roles={roles}
        onCredential={(next) => setCredential(next)}
      />
      <EditAdminDialog
        target={editTarget}
        roles={roles}
        activeSuperAdmins={activeSuperAdmins}
        onOpenChange={(open) => {
          if (!open) setEditTarget(null);
        }}
      />
      <ResetAdminPasswordDialog
        target={resetTarget}
        onOpenChange={(open) => {
          if (!open) setResetTarget(null);
        }}
        onCredential={(next) => setCredential(next)}
      />
      <ForceLogoutAdminDialog
        target={forceLogoutTarget}
        onOpenChange={(open) => {
          if (!open) setForceLogoutTarget(null);
        }}
      />
      <DeleteAdminDialog
        target={deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
      />
      <AdminCredentialDialog
        credential={credential}
        onOpenChange={(open) => {
          if (!open) setCredential(null);
        }}
      />
    </div>
  );
}

export default AdminsPage;
