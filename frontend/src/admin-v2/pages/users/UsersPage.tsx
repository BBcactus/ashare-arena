/**
 * 管理后台 v2 · 用户管理页（T2.5，parity #6 / 旧 `pages/admin/AdminUsersPage.tsx`）。
 *
 * - 列表：客户端关键字（ID 精确 / 用户名 / 显示名）+ 状态筛选，URL 状态（`?q=&status=&page=`）；
 * - 新建：`FormDialog`，密码 `type="password"` + 显示切换；自动生成时成功弹一次性凭据；
 * - 修改密码：自动生成 / 自定义、默认 ∨ 吊销 agent 凭据；成功弹一次性凭据；
 * - 解锁、停用/启用：行内就近内联错误（role=alert），成功 toast 保留旧页语义；
 * - 删除：`ConfirmDialog` 输用户名确认；不可删除的行显示可见原因；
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
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  adminMeQueryOptions,
  listPlatformUsers,
  unlockPlatformUser,
  updatePlatformUser,
  type PlatformUser,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";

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
import { CredentialDialog, DeleteUserDialog, ResetPasswordDialog, CreateUserDialog } from "./UserDialogs";
import {
  USERS_PAGE_SIZE,
  USER_STATUS_OPTIONS,
  deleteBlockedText,
  filterPlatformUsers,
  paginatePlatformUsers,
  planStatusToggle,
  statusToggleErrorText,
  unlockUserErrorText,
  unlockUserSuccessToast,
  userDisplaySubtitle,
  userStatusLabel,
  userStatusTone,
  type StatusTogglePlan,
  type UserCredential,
} from "./users-model";

const USERS_LIST_QUERY_KEY = qk.users.list();

function formatLastLogin(value: string | null | undefined): string {
  if (!value) return "—";
  return formatBeijingTime(value, { date: true, seconds: false });
}

function formatRegisteredAt(value: string | null | undefined): string {
  if (!value) return "—";
  return formatBeijingTime(value, { date: true });
}

interface ToggleStatusVariables {
  readonly user: PlatformUser;
  readonly plan: StatusTogglePlan;
}

interface UnlockVariables {
  readonly user: PlatformUser;
}

export function UsersPage() {
  const {
    page,
    keyword: q,
    filters,
    hasActiveFilters,
    setPage,
    setKeyword,
    setFilter,
    reset,
  } = useUrlListState({ filterKeys: ["status"], keywordParam: "q" });
  const statusFilter = filters.status ?? "";

  const users = useQuery({
    queryKey: USERS_LIST_QUERY_KEY,
    queryFn: () => listPlatformUsers(),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "identity:user:write");

  const [createOpen, setCreateOpen] = React.useState(false);
  const [resetTarget, setResetTarget] = React.useState<PlatformUser | null>(
    null,
  );
  const [deleteTarget, setDeleteTarget] = React.useState<PlatformUser | null>(
    null,
  );
  /** 一次性明文凭据：只活在内存 state，关闭即清空（不进 URL / 缓存 / 日志）。 */
  const [credential, setCredential] = React.useState<UserCredential | null>(
    null,
  );
  /** 行内操作错误（停用/启用、解锁）：就近显示在对应用户行。 */
  const [rowErrors, setRowErrors] = React.useState<Record<string, string>>({});

  const clearRowError = React.useCallback((userId: string) => {
    setRowErrors((current) => {
      if (!(userId in current)) return current;
      const next = { ...current };
      delete next[userId];
      return next;
    });
  }, []);

  const setRowError = React.useCallback((userId: string, message: string) => {
    setRowErrors((current) => ({ ...current, [userId]: message }));
  }, []);

  const toggleStatus = useAdminMutation<PlatformUser, ToggleStatusVariables>({
    mutationFn: ({ user, plan }) =>
      updatePlatformUser(user.id, { status: plan.nextStatus }),
    invalidates: ({ user }) =>
      adminInvalidationKeys("users.update", { userId: user.id }),
    successToast: ({ plan }) => plan.successToast,
    toastOnError: false,
    onSuccess: (_data, vars) => clearRowError(vars.user.id),
    onError: (error, vars) =>
      setRowError(
        vars.user.id,
        statusToggleErrorText(vars.plan.actionLabel, vars.user.username, error),
      ),
  });

  const unlock = useAdminMutation<PlatformUser, UnlockVariables>({
    mutationFn: ({ user }) => unlockPlatformUser(user.id),
    invalidates: ({ user }) =>
      adminInvalidationKeys("users.unlock", { userId: user.id }),
    successToast: ({ user }) => unlockUserSuccessToast(user.username),
    toastOnError: false,
    onSuccess: (_data, vars) => clearRowError(vars.user.id),
    onError: (error, vars) =>
      setRowError(
        vars.user.id,
        unlockUserErrorText(vars.user.username, error),
      ),
  });

  const allUsers = users.data?.items ?? [];
  const filteredUsers = React.useMemo(
    () =>
      filterPlatformUsers(allUsers, {
        keyword: q,
        status: statusFilter,
      }),
    [allUsers, q, statusFilter],
  );
  const slice = React.useMemo(
    () => paginatePlatformUsers(filteredUsers, page, USERS_PAGE_SIZE),
    [filteredUsers, page],
  );

  const hasData = users.data !== undefined;
  const isFirstLoading = users.isLoading && !hasData;
  const isUpdating = users.isFetching && hasData;
  const staleError = users.error && hasData ? users.error : null;
  const isEmpty = slice.items.length === 0;
  const trimmedKeyword = q.trim();
  const emptyMessage = trimmedKeyword
    ? `没有匹配「${trimmedKeyword}」的用户`
    : statusFilter
      ? `没有状态为「${userStatusLabel(statusFilter)}」的用户`
      : "还没有用户";

  const handleToggleStatus = (user: PlatformUser) => {
    if (!canWrite) return;
    clearRowError(user.id);
    toggleStatus.mutate({ user, plan: planStatusToggle(user) });
  };

  const handleUnlock = (user: PlatformUser) => {
    if (!canWrite) return;
    clearRowError(user.id);
    unlock.mutate({ user });
  };

  const columns: DataTableColumn<PlatformUser>[] = [
    {
      id: "user",
      header: "用户",
      cell: (user) => {
        const subtitle = userDisplaySubtitle(user);
        const blocked = deleteBlockedText(user);
        const rowError = rowErrors[user.id];
        return (
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="text-sm font-medium text-foreground">
                {user.username}
              </span>
              <code className="font-mono text-xs text-muted-foreground">
                {user.id}
              </code>
            </div>
            {subtitle ? (
              <div className="text-xs text-muted-foreground">{subtitle}</div>
            ) : null}
            {blocked ? (
              <div
                data-slot="user-delete-blocked"
                className="text-xs text-muted-foreground"
              >
                不能删除：{blocked}
              </div>
            ) : null}
            {rowError ? (
              <p
                role="alert"
                data-slot="user-action-error"
                className="text-xs text-destructive"
              >
                {rowError}
              </p>
            ) : null}
          </div>
        );
      },
    },
    {
      id: "status",
      header: "状态",
      cell: (user) => (
        <StatusBadge tone={userStatusTone(user.status)}>
          {userStatusLabel(user.status)}
        </StatusBadge>
      ),
    },
    {
      id: "agents",
      header: "Agent",
      align: "right",
      cell: (user) => (
        <span className="text-sm tabular-nums">{user.agent_count}</span>
      ),
    },
    {
      id: "accounts",
      header: "账户",
      align: "right",
      cell: (user) => (
        <span className="text-sm tabular-nums">{user.account_count}</span>
      ),
    },
    {
      id: "lastLogin",
      header: "最近登录",
      cell: (user) => (
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatLastLogin(user.last_login_at)}
        </span>
      ),
    },
    {
      id: "created",
      header: "注册",
      cell: (user) => (
        <span className="text-xs tabular-nums text-muted-foreground">
          {formatRegisteredAt(user.created_at)}
        </span>
      ),
    },
  ];

  return (
    <div className="space-y-6" data-slot="users-page">
      <PageHeader
        title="用户管理"
        purpose="平台用户账号、登录状态与一次性凭据。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={users.dataUpdatedAt ?? 0}
            isFetching={users.isFetching}
            onRefresh={() => {
              void users.refetch();
            }}
          />
        }
        actions={
          canWrite ? (
            <Button type="button" onClick={() => setCreateOpen(true)}>
              <Plus aria-hidden="true" />
              新建用户
            </Button>
          ) : null
        }
      />

      {!canWrite && me.data ? (
        <p
          data-slot="users-readonly-notice"
          className="text-sm text-muted-foreground"
        >
          当前管理员缺少写权限（identity:user:write），只能查看用户列表。
        </p>
      ) : null}

      <FilterBar
        keyword={q}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索用户名 / 显示名 / ID"
        searchLabel="搜索用户"
        facets={
          <SegmentedControl
            value={statusFilter}
            onValueChange={(value) =>
              setFilter("status", value === "" ? undefined : value)
            }
            options={USER_STATUS_OPTIONS.map((option) => ({
              value: option.value,
              label: option.label,
            }))}
          />
        }
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
        onRefresh={() => {
          void users.refetch();
        }}
        isRefreshing={users.isFetching}
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            平台用户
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
                void users.refetch();
              }}
            />
          ) : null}
          {isUpdating ? <UpdatingNotice /> : null}
          {staleError ? (
            <StatusBadge tone="warning">非最新</StatusBadge>
          ) : null}
          <DataTable<PlatformUser>
            columns={columns}
            rows={slice.items}
            rowKey={(user) => user.id}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (users.error ?? undefined)}
            isEmpty={isEmpty}
            empty={{
              message: emptyMessage,
              actionLabel: hasActiveFilters ? "清除筛选" : undefined,
              onClear: hasActiveFilters ? reset : undefined,
            }}
            page={slice.page}
            pageSize={USERS_PAGE_SIZE}
            total={slice.total}
            onPageChange={setPage}
            onRetry={() => {
              void users.refetch();
            }}
            rowActions={
              canWrite
                ? (user) => {
                    const plan = planStatusToggle(user);
                    const blocked = deleteBlockedText(user);
                    const isRowPending =
                      (toggleStatus.isPending &&
                        toggleStatus.variables?.user.id === user.id) ||
                      (unlock.isPending &&
                        unlock.variables?.user.id === user.id);
                    return (
                      <DropdownMenu>
                        <DropdownMenuTrigger asChild>
                          <Button
                            type="button"
                            size="icon"
                            variant="ghost"
                            className="size-8"
                            aria-label={`用户 ${user.username} 的操作`}
                            disabled={isRowPending}
                          >
                            <MoreHorizontal
                              className="size-4"
                              aria-hidden="true"
                            />
                          </Button>
                        </DropdownMenuTrigger>
                        <DropdownMenuContent align="end">
                          <DropdownMenuItem
                            onSelect={() => setResetTarget(user)}
                          >
                            修改密码
                          </DropdownMenuItem>
                          <DropdownMenuItem
                            onSelect={() => handleUnlock(user)}
                          >
                            解锁
                          </DropdownMenuItem>
                          <DropdownMenuSeparator />
                          <DropdownMenuItem
                            onSelect={() => handleToggleStatus(user)}
                          >
                            {plan.actionLabel}
                          </DropdownMenuItem>
                          <DropdownMenuItem
                            disabled={!user.deletable}
                            title={blocked}
                            aria-label={
                              blocked ? `删除（${blocked}）` : undefined
                            }
                            className="text-destructive focus:text-destructive"
                            onSelect={() => {
                              if (!user.deletable) return;
                              setDeleteTarget(user);
                            }}
                          >
                            删除
                          </DropdownMenuItem>
                        </DropdownMenuContent>
                      </DropdownMenu>
                    );
                  }
                : undefined
            }
            actionsHeader="操作"
            mobileLayout="cards"
            caption="平台用户列表"
          />
        </CardContent>
      </Card>

      <CreateUserDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        onCredential={(next) => setCredential(next)}
      />
      <ResetPasswordDialog
        target={resetTarget}
        onOpenChange={(open) => {
          if (!open) setResetTarget(null);
        }}
        onCredential={(next) => setCredential(next)}
      />
      <DeleteUserDialog
        target={deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
      />
      <CredentialDialog
        credential={credential}
        onOpenChange={(open) => {
          if (!open) setCredential(null);
        }}
      />
    </div>
  );
}

export default UsersPage;
