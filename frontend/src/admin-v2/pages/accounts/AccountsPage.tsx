/**
 * 账户管理页（`/admin-v2/accounts`，T2.1；旧 `AdminAccountsPage.tsx` 的 v2 对等页）。
 *
 * - 列表：筛选（全部/个人/比赛/已归档 → `?status=`）、搜索（`?q=`）、分页（`?page=`）
 *   全部走 `useUrlListState`，默认值不进 URL，变更筛选/搜索重置页码；
 * - 新建 / 改名 / 绑定 / 解绑：`FormDialog`（归属人 / Agent 可搜索选择，规则校验就地报错，
 *   提交中禁用、失败保留弹窗并显示 `adminErrorMessage`）；
 * - 规则编辑：≥3 字段用 `FormSheet`；
 * - 归档 / 恢复：可恢复但有副作用 → `ConfirmDialog tone="danger" requireReason`；
 * - 删除：不可逆 → `ConfirmDialog tone="danger" requireText={账户名}`；
 * - 交易明细：`DetailSheet(lg)` 内嵌五 tab 只读表（持仓/委托/成交/条件单/流水）；
 * - 比赛账户的规则 / 归档 / 删除与已归档账户的绑定在菜单里禁用并直接露出原因。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Archive,
  ArchiveRestore,
  Link2,
  MoreHorizontal,
  Pencil,
  Plus,
  Settings2,
  Trash2,
  Unlink,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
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
  archiveAdminAccount,
  deleteAdminAccount,
  listAdminAccounts,
  listAdminAgents,
  listAdminPrincipals,
  listPlatformUsers,
  unarchiveAdminAccount,
  type AdminAccount,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { isContestAccount } from "@/lib/account-status";
import { formatAmount } from "@/lib/format";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { useUrlListState } from "../../api/use-url-list-state";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { StatusBadge } from "../../ui/status-badge";
import {
  ACCOUNT_FILTERS,
  ACCOUNT_FILTER_LABEL,
  ACCOUNTS_PAGE_SIZE,
  accountKind,
  accountOwnerMap,
  archiveImpact,
  archiveSuccessToast,
  boardsText,
  boundAgentText,
  canArchiveOrRestore,
  canBindAgent,
  canDeleteAccount,
  canEditRules,
  canUnbindAgent,
  deleteImpact,
  deleteSuccessToast,
  filterAccounts,
  normalizeAccountFilter,
  ownerLabel,
  paginateAccounts,
  restoreImpact,
  restoreSuccessToast,
} from "./account-model";
import { AccountRulesSheet } from "./AccountRulesSheet";
import { AccountTradeSheet } from "./AccountTradeSheet";
import { BindAgentDialog, UnbindAgentDialog } from "./AgentBindingDialogs";
import { CreateAccountDialog } from "./CreateAccountDialog";
import { RenameAccountDialog } from "./RenameAccountDialog";

/* ---------------- 行内菜单项：禁用时直接露出原因 ---------------- */

function MenuActionLabel({
  icon,
  label,
  reason,
}: {
  readonly icon: React.ReactNode;
  readonly label: string;
  readonly reason?: string | null;
}) {
  return (
    <>
      {icon}
      <span className="shrink-0">{label}</span>
      {reason ? (
        <span
          data-slot="account-action-reason"
          className="ml-auto max-w-[170px] text-right text-[11px] leading-tight text-muted-foreground"
        >
          {reason}
        </span>
      ) : null}
    </>
  );
}

/* ---------------- 归档 / 恢复确认框 ---------------- */

interface ArchiveAction {
  readonly account: AdminAccount;
  readonly mode: "archive" | "restore";
}

export function ArchiveAccountDialog({
  action,
  onClose,
}: {
  readonly action: ArchiveAction;
  readonly onClose: () => void;
}) {
  const isArchive = action.mode === "archive";
  const mutation = useAdminMutation<AdminAccount, { accountId: string; reason: string }>({
    // 归档/恢复接口不收 reason（后端契约不变）：原因按设计 §5.3 在前端留痕收集。
    mutationFn: (vars) =>
      isArchive
        ? archiveAdminAccount(vars.accountId)
        : unarchiveAdminAccount(vars.accountId),
    invalidates: (vars) =>
      adminInvalidationKeys(isArchive ? "accounts.archive" : "accounts.unarchive", {
        accountId: vars.accountId,
      }),
    successToast: (_vars, data) => {
      const name =
        (data && typeof data.name === "string" && data.name) || action.account.name;
      return isArchive ? archiveSuccessToast(name) : restoreSuccessToast(name);
    },
    toastOnError: false,
    onSuccess: () => onClose(),
  });

  return (
    <ConfirmDialog
      open
      onOpenChange={(next) => {
        if (!next && !mutation.isPending) onClose();
      }}
      title={
        isArchive
          ? `归档「${action.account.name}」`
          : `恢复「${action.account.name}」`
      }
      impact={isArchive ? archiveImpact(action.account) : restoreImpact(action.account)}
      confirmLabel={isArchive ? "归档" : "恢复"}
      pendingLabel={isArchive ? "归档中…" : "恢复中…"}
      tone="danger"
      requireReason
      reasonLabel={isArchive ? "归档原因" : "恢复原因"}
      reasonMaxLength={200}
      reasonPlaceholder={isArchive ? "为什么归档这个账户" : "为什么恢复这个账户"}
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      onConfirm={({ reason }) => {
        mutation.reset();
        mutation.mutate({ accountId: action.account.account_id, reason });
      }}
    />
  );
}

/* ---------------- 删除确认框（输入账户名） ---------------- */

export function DeleteAccountDialog({
  account,
  onClose,
}: {
  readonly account: AdminAccount;
  readonly onClose: () => void;
}) {
  const mutation = useAdminMutation<unknown, { accountId: string }>({
    mutationFn: (vars) => deleteAdminAccount(vars.accountId),
    invalidates: (vars) =>
      adminInvalidationKeys("accounts.delete", { accountId: vars.accountId }),
    successToast: () => deleteSuccessToast(account.name),
    toastOnError: false,
    onSuccess: () => onClose(),
  });

  return (
    <ConfirmDialog
      open
      onOpenChange={(next) => {
        if (!next && !mutation.isPending) onClose();
      }}
      title={`删除「${account.name}」`}
      impact={deleteImpact(account)}
      confirmLabel="确认删除"
      pendingLabel="删除中…"
      tone="danger"
      requireText={account.name}
      isPending={mutation.isPending}
      error={mutation.isError ? adminErrorMessage(mutation.error) : null}
      onConfirm={() => {
        mutation.reset();
        mutation.mutate({ accountId: account.account_id });
      }}
    />
  );
}

/* ---------------- 页面 ---------------- */

export function AccountsPage() {
  const { page, keyword, filters, hasActiveFilters, setPage, setKeyword, setFilter, reset } =
    useUrlListState({
      filterKeys: ["status"],
      defaultFilters: { status: "all" },
    });
  const status = normalizeAccountFilter(filters.status);

  const accounts = useLiveQuery({
    queryKey: qk.accounts.list(),
    queryFn: () => listAdminAccounts(true),
    retry: false,
  });
  const principalsQuery = useQuery({
    queryKey: qk.accounts.principals(),
    queryFn: listAdminPrincipals,
    retry: false,
  });
  const agentsQuery = useQuery({
    queryKey: qk.agents.list(),
    queryFn: listAdminAgents,
    retry: false,
  });
  const usersQuery = useQuery({
    queryKey: qk.users.list(),
    queryFn: () => listPlatformUsers(),
    retry: false,
  });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "account:account:write");

  const accountsData = accounts.data;
  const accountsList = React.useMemo(() => accountsData?.items ?? [], [accountsData]);
  const agentsData = agentsQuery.data;
  const agentsList = React.useMemo(() => agentsData?.items ?? [], [agentsData]);
  const usersData = usersQuery.data;
  const usersList = React.useMemo(() => usersData?.items ?? [], [usersData]);
  const principalsData = principalsQuery.data;
  const principalsList = React.useMemo(
    () => principalsData?.items ?? [],
    [principalsData],
  );

  const owners = React.useMemo(
    () => accountOwnerMap(usersList, agentsList),
    [usersList, agentsList],
  );
  const filtered = React.useMemo(
    () => filterAccounts(accountsList, { keyword, status, owners }),
    [accountsList, keyword, status, owners],
  );
  const paged = React.useMemo(
    () => paginateAccounts(filtered, page, ACCOUNTS_PAGE_SIZE),
    [filtered, page],
  );

  const [createOpen, setCreateOpen] = React.useState(false);
  const [renameTarget, setRenameTarget] = React.useState<AdminAccount | null>(null);
  const [rulesTarget, setRulesTarget] = React.useState<AdminAccount | null>(null);
  const [bindTarget, setBindTarget] = React.useState<AdminAccount | null>(null);
  const [unbindTarget, setUnbindTarget] = React.useState<AdminAccount | null>(null);
  const [tradeTarget, setTradeTarget] = React.useState<AdminAccount | null>(null);
  const [archiveAction, setArchiveAction] = React.useState<ArchiveAction | null>(null);
  const [deleteTarget, setDeleteTarget] = React.useState<AdminAccount | null>(null);

  const columns: DataTableColumn<AdminAccount>[] = [
    {
      id: "account",
      header: "账户",
      cell: (account) => {
        const contest = isContestAccount(account);
        const kindText =
          account.contest_id !== null && account.contest_id !== undefined
            ? `比赛 #${account.contest_id}`
            : accountKind(account);
        return (
          <div className="min-w-0 space-y-0.5">
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="font-medium text-foreground">{account.name}</span>
              <StatusBadge tone={contest ? "info" : "neutral"}>{kindText}</StatusBadge>
              {account.archived ? <StatusBadge tone="warning">已归档</StatusBadge> : null}
            </div>
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
              <span className="font-mono">#{account.account_id}</span>
              <span>{boundAgentText(account, agentsList)}</span>
            </div>
          </div>
        );
      },
    },
    {
      id: "owner",
      header: "归属人",
      cell: (account) => ownerLabel(account.principal_id, owners),
    },
    {
      id: "boards",
      header: "可买板块",
      hideOnMobile: true,
      cell: (account) => boardsText(account.rules.allowed_boards),
    },
    {
      id: "initialCapital",
      header: "初始本金",
      align: "right",
      cell: (account) => `¥${formatAmount(account.initial_capital)}`,
    },
    {
      id: "cash",
      header: "现金",
      align: "right",
      cell: (account) => `¥${formatAmount(account.cash)}`,
    },
    {
      id: "available",
      header: "可用资金",
      align: "right",
      cell: (account) => `¥${formatAmount(account.available_cash)}`,
    },
  ];

  const lastUpdated = (
    <LastUpdated
      dataUpdatedAt={accounts.dataUpdatedAt ?? 0}
      isFetching={accounts.isFetching}
      onRefresh={() => {
        void accounts.refetch();
      }}
    />
  );

  const emptyConfig = hasActiveFilters
    ? {
        message: keyword.trim()
          ? `没有匹配「${keyword.trim()}」的账户`
          : "没有符合条件的账户",
        actionLabel: "清除筛选",
        onClear: reset,
      }
    : {
        message: "还没有账户",
        ...(canWrite
          ? {
              action: (
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  onClick={() => setCreateOpen(true)}
                >
                  <Plus aria-hidden="true" />
                  新建账户
                </Button>
              ),
            }
          : {}),
      };

  return (
    <div className="space-y-6" data-slot="accounts-page">
      <PageHeader
        title="账户管理"
        lastUpdated={lastUpdated}
        actions={
          canWrite ? (
            <Button type="button" onClick={() => setCreateOpen(true)}>
              <Plus aria-hidden="true" />
              新建账户
            </Button>
          ) : undefined
        }
      />

      <FilterBar
        keyword={keyword}
        onKeywordChange={setKeyword}
        keywordPlaceholder="搜索账户名 / 编号 / 归属人"
        searchLabel="搜索账户"
        facets={
          <SegmentedControl
            value={status}
            onValueChange={(value) =>
              setFilter("status", value === "all" ? undefined : value)
            }
            options={ACCOUNT_FILTERS.map((value) => ({
              value,
              label: ACCOUNT_FILTER_LABEL[value],
            }))}
          />
        }
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
      />

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            账户
            {accountsData ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {paged.total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <DataTable<AdminAccount>
            columns={columns}
            rows={paged.items}
            rowKey={(account) => account.account_id}
            isLoading={accounts.isLoading && accountsData === undefined}
            error={accountsData === undefined ? (accounts.error ?? undefined) : undefined}
            empty={emptyConfig}
            page={paged.page}
            pageSize={ACCOUNTS_PAGE_SIZE}
            total={paged.total}
            onPageChange={setPage}
            onRetry={() => {
              void accounts.refetch();
            }}
            rowActions={(account) => {
              const rules = canEditRules(account);
              const archive = canArchiveOrRestore(account);
              const remove = canDeleteAccount(account);
              const bind = canBindAgent(account);
              const unbind = canUnbindAgent(account);
              return (
                <div className="flex items-center justify-end gap-1">
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="h-7 px-2"
                    aria-label={`查看「${account.name}」的交易明细`}
                    onClick={() => setTradeTarget(account)}
                  >
                    明细
                  </Button>
                  {canWrite ? (
                    <DropdownMenu>
                      <DropdownMenuTrigger asChild>
                        <Button
                          type="button"
                          size="icon"
                          variant="ghost"
                          className="size-7"
                          aria-label={`「${account.name}」的更多操作`}
                        >
                          <MoreHorizontal className="size-4" aria-hidden="true" />
                        </Button>
                      </DropdownMenuTrigger>
                      <DropdownMenuContent align="end" className="w-72">
                        <DropdownMenuItem onSelect={() => setRenameTarget(account)}>
                          <MenuActionLabel
                            icon={<Pencil className="size-4" aria-hidden="true" />}
                            label="改名"
                          />
                        </DropdownMenuItem>
                        <DropdownMenuItem
                          disabled={!rules.allowed}
                          onSelect={() => {
                            if (rules.allowed) setRulesTarget(account);
                          }}
                        >
                          <MenuActionLabel
                            icon={<Settings2 className="size-4" aria-hidden="true" />}
                            label="编辑规则"
                            reason={rules.allowed ? null : rules.reason}
                          />
                        </DropdownMenuItem>
                        <DropdownMenuItem
                          disabled={!bind.allowed}
                          onSelect={() => {
                            if (bind.allowed) setBindTarget(account);
                          }}
                        >
                          <MenuActionLabel
                            icon={<Link2 className="size-4" aria-hidden="true" />}
                            label="绑定 Agent"
                            reason={bind.allowed ? null : bind.reason}
                          />
                        </DropdownMenuItem>
                        <DropdownMenuItem
                          disabled={!unbind.allowed}
                          onSelect={() => {
                            if (unbind.allowed) setUnbindTarget(account);
                          }}
                        >
                          <MenuActionLabel
                            icon={<Unlink className="size-4" aria-hidden="true" />}
                            label="解绑 Agent"
                            reason={unbind.allowed ? null : unbind.reason}
                          />
                        </DropdownMenuItem>
                        <DropdownMenuSeparator />
                        {account.archived ? (
                          <DropdownMenuItem
                            disabled={!archive.allowed}
                            onSelect={() => {
                              if (archive.allowed) {
                                setArchiveAction({ account, mode: "restore" });
                              }
                            }}
                          >
                            <MenuActionLabel
                              icon={<ArchiveRestore className="size-4" aria-hidden="true" />}
                              label="恢复账户"
                              reason={archive.allowed ? null : archive.reason}
                            />
                          </DropdownMenuItem>
                        ) : (
                          <DropdownMenuItem
                            disabled={!archive.allowed}
                            onSelect={() => {
                              if (archive.allowed) {
                                setArchiveAction({ account, mode: "archive" });
                              }
                            }}
                          >
                            <MenuActionLabel
                              icon={<Archive className="size-4" aria-hidden="true" />}
                              label="归档账户"
                              reason={archive.allowed ? null : archive.reason}
                            />
                          </DropdownMenuItem>
                        )}
                        <DropdownMenuItem
                          className="text-destructive focus:bg-destructive/10 focus:text-destructive"
                          disabled={!remove.allowed}
                          onSelect={() => {
                            if (remove.allowed) setDeleteTarget(account);
                          }}
                        >
                          <MenuActionLabel
                            icon={<Trash2 className="size-4" aria-hidden="true" />}
                            label="删除账户"
                            reason={remove.allowed ? null : remove.reason}
                          />
                        </DropdownMenuItem>
                      </DropdownMenuContent>
                    </DropdownMenu>
                  ) : null}
                </div>
              );
            }}
            actionsHeader="操作"
            mobileLayout="cards"
            caption="账户列表"
          />
        </CardContent>
      </Card>

      {createOpen ? (
        <CreateAccountDialog
          open
          onOpenChange={(next) => {
            if (!next) setCreateOpen(false);
          }}
          principals={principalsList}
          principalsLoading={principalsQuery.isLoading}
          principalsError={
            principalsQuery.error ? adminErrorMessage(principalsQuery.error) : null
          }
        />
      ) : null}

      {renameTarget ? (
        <RenameAccountDialog
          open
          onOpenChange={(next) => {
            if (!next) setRenameTarget(null);
          }}
          account={renameTarget}
        />
      ) : null}

      {rulesTarget ? (
        <AccountRulesSheet
          open
          onOpenChange={(next) => {
            if (!next) setRulesTarget(null);
          }}
          account={rulesTarget}
        />
      ) : null}

      {bindTarget ? (
        <BindAgentDialog
          open
          onOpenChange={(next) => {
            if (!next) setBindTarget(null);
          }}
          account={bindTarget}
          agents={agentsList}
          agentsLoading={agentsQuery.isLoading}
        />
      ) : null}

      {unbindTarget ? (
        <UnbindAgentDialog
          open
          onOpenChange={(next) => {
            if (!next) setUnbindTarget(null);
          }}
          account={unbindTarget}
          agents={agentsList}
        />
      ) : null}

      {archiveAction ? (
        <ArchiveAccountDialog
          action={archiveAction}
          onClose={() => setArchiveAction(null)}
        />
      ) : null}

      {deleteTarget ? (
        <DeleteAccountDialog
          account={deleteTarget}
          onClose={() => setDeleteTarget(null)}
        />
      ) : null}

      {tradeTarget ? (
        <AccountTradeSheet
          open
          onOpenChange={(next) => {
            if (!next) setTradeTarget(null);
          }}
          account={tradeTarget}
        />
      ) : null}
    </div>
  );
}

export default AccountsPage;
