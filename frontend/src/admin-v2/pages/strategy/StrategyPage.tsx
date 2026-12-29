/**
 * 管理后台 v2 · 策略管理（T2.9，parity #15）。
 *
 * - `?tab=roles|playbooks` 进 URL（`PageTabs`）+ 角色/打法两个 `DataTable`（移动端卡片降级）；
 * - 新建/编辑角色与打法走 `FormSheet`（`RoleFormSheet` / `PlaybookFormSheet`），
 *   `?tab=` 与表单校验失败横幅/字段错误由各自 Sheet 负责；
 * - 删除角色走 `ConfirmDialog`（写清后果）；打法无删除（与旧页一致）；
 * - 查询六态：首载骨架、首载错误 `adminErrorMessage` + request_id + 重试、
 *   有旧数据刷新失败保留旧行 + 「非最新」、刷新中 `UpdatingNotice`、gap 不当空 0；
 * - 权限：路由登录即可（后端策略管理未挂 `require_admin`），无页内权限裁剪。
 */
import * as React from "react";
import { useQueries, useQuery } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { useSearchParams } from "react-router";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import {
  deleteAdminRole,
  getAdminPlaybook,
  listAdminPlaybooks,
  listAdminRoles,
  type StrategyPlaybook,
  type StrategyPlaybookSummary,
  type StrategyRole,
  type StrategySource,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { STRATEGY_SOURCE_LABEL, STRATEGY_STATUS_LABEL } from "@/lib/labels";
import { cn } from "@/lib/utils";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs, tabFromSearch } from "../../ui/page-tabs";
import { StatusBadge, type StatusTone } from "../../ui/status-badge";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { AdminJournalTab } from "./AdminJournalTab";
import { AdminTrialBudgetTab } from "./AdminTrialBudgetTab";
import { AdminStrategyRulesTab } from "./AdminStrategyRulesTab";
import { PlaybookFormSheet } from "./PlaybookFormSheet";
import { RoleFormSheet } from "./RoleFormSheet";
import {
  ROLE_DELETE_IMPACT,
  STRATEGY_TABS,
  mandateSummary,
  roleDeletedToast,
  strategyRefreshFailureMessage,
} from "./strategy-model";

type StrategyTab = "roles" | "playbooks";

function statusTone(status: StrategyRole["status"]): StatusTone {
  return status === "active" ? "success" : "neutral";
}

function Attribution({
  source,
  agentId,
}: {
  readonly source: StrategySource;
  readonly agentId: StrategyRole["agent_id"] | undefined;
}) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <Badge variant={source === "preset" ? "secondary" : "outline"}>
        {STRATEGY_SOURCE_LABEL[source] ?? source}
      </Badge>
      <span
        className={cn(
          "text-xs tabular-nums",
          source === "agent"
            ? "font-medium text-up"
            : "text-muted-foreground",
        )}
      >
        {agentId === null || agentId === undefined ? "—" : `#${agentId}`}
      </span>
    </span>
  );
}

function metadataText(role: StrategyRole): string {
  return [role.style, role.horizon].filter(Boolean).join(" · ") || "—";
}

export function StrategyPage() {
  const [searchParams] = useSearchParams();
  const requestedTab = tabFromSearch(searchParams);
  // 交易日志 tab 单独成组件：它有自己的查询与详情弹窗，不拉角色/打法列表。
  if (requestedTab === "journal") return <AdminJournalTab />;
  if (requestedTab === "trial-budgets") return <AdminTrialBudgetTab />;
  if (requestedTab === "rules") return <AdminStrategyRulesTab />;
  return <StrategyContent requestedTab={requestedTab} />;
}

function StrategyContent({
  requestedTab,
}: {
  readonly requestedTab: string | null | undefined;
}) {
  const activeTab: StrategyTab =
    requestedTab === "playbooks" ? "playbooks" : "roles";

  const rolesQuery = useQuery({
    queryKey: qk.strategy.roles(),
    queryFn: listAdminRoles,
    retry: false,
    refetchOnWindowFocus: true,
  });
  const playbooksQuery = useQuery({
    queryKey: qk.strategy.playbooks(),
    queryFn: listAdminPlaybooks,
    retry: false,
    refetchOnWindowFocus: true,
  });

  const roleRows = rolesQuery.data?.fact?.items ?? [];
  const playbookRows = playbooksQuery.data?.fact?.items ?? [];

  // 列表接口不带 template/agent_id：打法 tab 按 key 并发拉详情（编辑弹窗复用同一份缓存）。
  const detailQueries = useQueries({
    queries:
      activeTab === "playbooks"
        ? playbookRows.map((playbook) => ({
            queryKey: qk.strategy.playbook(playbook.key),
            queryFn: () => getAdminPlaybook(playbook.key),
            staleTime: 60_000,
          }))
        : [],
  });
  const playbookByKey = new Map<string, StrategyPlaybook>();
  const detailByKey = new Map<string, (typeof detailQueries)[number]>();
  detailQueries.forEach((detail, index) => {
    const playbook = detail.data?.fact?.playbook;
    if (playbook) playbookByKey.set(playbook.key, playbook);
    const summary = playbookRows[index];
    if (summary) detailByKey.set(summary.key, detail);
  });

  const [roleEditor, setRoleEditor] = React.useState<{
    readonly mode: "create" | "edit";
    readonly role: StrategyRole | null;
  } | null>(null);
  const [roleDeleteTarget, setRoleDeleteTarget] =
    React.useState<StrategyRole | null>(null);
  const [notice, setNotice] = React.useState("");
  const [playbookEditor, setPlaybookEditor] = React.useState<{
    readonly key: string | null;
  } | null>(null);

  const deleteRole = useAdminMutation<
    Awaited<ReturnType<typeof deleteAdminRole>>,
    { readonly name: string }
  >({
    mutationFn: ({ name }) => deleteAdminRole(name),
    invalidates: (vars) =>
      adminInvalidationKeys("roles.delete", { roleName: vars.name }),
    successToast: (vars) => roleDeletedToast(vars.name),
    toastOnError: false,
    onSuccess: () => {
      setRoleDeleteTarget(null);
    },
  });

  const refreshRoles = React.useCallback(() => {
    void rolesQuery.refetch();
  }, [rolesQuery]);

  const refreshPlaybooks = React.useCallback(() => {
    void playbooksQuery.refetch();
    for (const detail of detailQueries) void detail.refetch();
  }, [playbooksQuery, detailQueries]);

  const activeQuery = activeTab === "playbooks" ? playbooksQuery : rolesQuery;
  const refreshActive =
    activeTab === "playbooks" ? refreshPlaybooks : refreshRoles;

  /* ---------------- 查询状态（六态口径） ---------------- */

  const rolesHasData = rolesQuery.data !== undefined;
  const rolesFirstLoading = rolesQuery.isLoading && !rolesHasData;
  const rolesUpdating = rolesQuery.isFetching && rolesHasData;
  const rolesStaleError =
    rolesHasData && rolesQuery.error ? rolesQuery.error : null;
  const rolesGapMessage =
    rolesHasData && rolesQuery.data?.fact === null
      ? rolesQuery.data.gap?.trim() || "角色列表暂不可用"
      : null;

  const playbooksHasData = playbooksQuery.data !== undefined;
  const playbooksFirstLoading = playbooksQuery.isLoading && !playbooksHasData;
  const playbooksUpdating = playbooksQuery.isFetching && playbooksHasData;
  const playbooksStaleError =
    playbooksHasData && playbooksQuery.error ? playbooksQuery.error : null;
  const playbooksGapMessage =
    playbooksHasData && playbooksQuery.data?.fact === null
      ? playbooksQuery.data.gap?.trim() || "打法列表暂不可用"
      : null;

  const editPlaybookKey = playbookEditor?.key ?? null;
  const editPlaybook = editPlaybookKey
    ? (playbookByKey.get(editPlaybookKey) ?? null)
    : null;
  const editDetail = editPlaybookKey
    ? detailByKey.get(editPlaybookKey)
    : undefined;
  const editDetailMissing =
    editPlaybookKey !== null &&
    editPlaybook === null &&
    !playbookRows.some((playbook) => playbook.key === editPlaybookKey);
  const editDetailError =
    editPlaybookKey !== null && editPlaybook === null
      ? (editDetail?.error ??
        (editDetailMissing
          ? new Error("找不到该打法，可能已被删除")
          : null))
      : null;

  /* ---------------- 列定义 ---------------- */

  const roleColumns: readonly DataTableColumn<StrategyRole>[] = [
    {
      id: "name",
      header: "名称",
      cell: (role) => <span className="font-medium">{role.name}</span>,
    },
    {
      id: "tags",
      header: "标签",
      hideOnMobile: true,
      cell: (role) =>
        role.tags.length ? (
          <span className="flex flex-wrap gap-1">
            {role.tags.map((tag) => (
              <Badge key={tag} variant="outline" className="whitespace-nowrap">
                {tag}
              </Badge>
            ))}
          </span>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
    {
      id: "mandate",
      header: "mandate",
      cell: (role) => (
        <span className="text-xs text-muted-foreground">
          {mandateSummary(role.mandate)}
        </span>
      ),
    },
    {
      id: "allowed_playbooks",
      header: "允许打法",
      hideOnMobile: true,
      cell: (role) =>
        role.allowed_playbooks.length ? (
          <span className="text-xs">{role.allowed_playbooks.join(" / ")}</span>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
    {
      id: "forbidden",
      header: "禁用项",
      hideOnMobile: true,
      cell: (role) =>
        role.forbidden.length ? (
          <span className="text-xs text-muted-foreground">
            {role.forbidden.join(" / ")}
          </span>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
    {
      id: "style_horizon",
      header: "风格 / 周期",
      hideOnMobile: true,
      cell: (role) => (
        <span className="text-xs text-muted-foreground">
          {metadataText(role)}
        </span>
      ),
    },
    {
      id: "source",
      header: "来源",
      cell: (role) => (
        <Attribution source={role.source} agentId={role.agent_id} />
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (role) => (
        <StatusBadge tone={statusTone(role.status)}>
          {STRATEGY_STATUS_LABEL[role.status] ?? role.status}
        </StatusBadge>
      ),
    },
  ];

  const playbookColumns: readonly DataTableColumn<StrategyPlaybookSummary>[] = [
    {
      id: "key",
      header: "key",
      cell: (playbook) => (
        <span className="font-mono text-xs text-muted-foreground">
          {playbook.key}
        </span>
      ),
    },
    {
      id: "name",
      header: "名称",
      cell: (playbook) => (
        <span className="font-medium">{playbook.name}</span>
      ),
    },
    {
      id: "version",
      header: "版本",
      align: "right",
      cell: (playbook) => (
        <span className="text-xs tabular-nums">v{playbook.version}</span>
      ),
    },
    {
      id: "description",
      header: "说明",
      hideOnMobile: true,
      cell: (playbook) =>
        playbook.description ? (
          <span className="text-xs text-muted-foreground">
            {playbook.description}
          </span>
        ) : (
          <span className="text-muted-foreground">—</span>
        ),
    },
    {
      id: "source",
      header: "来源",
      cell: (playbook) => (
        <Attribution
          source={playbook.source}
          agentId={playbookByKey.get(playbook.key)?.agent_id}
        />
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (playbook) => (
        <StatusBadge tone={statusTone(playbook.status)}>
          {STRATEGY_STATUS_LABEL[playbook.status] ?? playbook.status}
        </StatusBadge>
      ),
    },
  ];

  return (
    <div className="space-y-6" data-slot="strategy-page">
      <PageHeader
        title="策略管理"
        purpose="角色约束风控（mandate）并限定允许打法，打法定义可复用的交易模板。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={activeQuery.dataUpdatedAt ?? 0}
            isFetching={activeQuery.isFetching}
            onRefresh={refreshActive}
          />
        }
        tabs={<PageTabs tabs={STRATEGY_TABS} defaultValue="roles" />}
      />

      {activeTab === "roles" ? (
        <Card>
          <CardHeaderRow>
            <CardTitle as="h2" className="text-sm">
              角色
              {rolesHasData ? (
                <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                  {roleRows.length}
                </span>
              ) : null}
            </CardTitle>
            <Button
              type="button"
              size="sm"
              onClick={() => setRoleEditor({ mode: "create", role: null })}
            >
              <Plus aria-hidden="true" />
              新建角色
            </Button>
          </CardHeaderRow>
          <CardContent className="space-y-3">
            {rolesStaleError ? (
              <div className="flex flex-wrap items-center gap-2">
                <ErrorState
                  inline
                  message={strategyRefreshFailureMessage(rolesStaleError)}
                  requestId={asyncErrorRequestId(rolesStaleError)}
                  onRetry={refreshRoles}
                />
                <StatusBadge tone="warning">非最新</StatusBadge>
              </div>
            ) : null}
            {rolesUpdating ? <UpdatingNotice /> : null}
            <DataTable<StrategyRole>
              columns={roleColumns}
              rows={roleRows}
              rowKey={(role) => role.name}
              isLoading={rolesFirstLoading}
              error={rolesHasData ? undefined : (rolesQuery.error ?? undefined)}
              isEmpty={roleRows.length === 0}
              empty={{ message: rolesGapMessage ?? "还没有角色" }}
              onRetry={refreshRoles}
              actionsHeader="操作"
              mobileLayout="cards"
              rowActions={(role) => (
                <>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    aria-label={`编辑角色「${role.name}」`}
                    onClick={() =>
                      setRoleEditor({ mode: "edit", role })
                    }
                  >
                    编辑
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="text-destructive"
                    aria-label={`删除角色「${role.name}」`}
                    disabled={deleteRole.isPending}
                    onClick={() => {
                      deleteRole.reset();
                      setRoleDeleteTarget(role);
                    }}
                  >
                    删除
                  </Button>
                </>
              )}
            />
            {notice ? (
              <p
                data-slot="strategy-notice"
                role="status"
                className="text-xs text-muted-foreground"
              >
                {notice}
              </p>
            ) : null}
          </CardContent>
        </Card>
      ) : activeTab === "playbooks" ? (
        <Card>
          <CardHeaderRow>
            <CardTitle as="h2" className="text-sm">
              打法
              {playbooksHasData ? (
                <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                  {playbookRows.length}
                </span>
              ) : null}
            </CardTitle>
            <Button
              type="button"
              size="sm"
              onClick={() => setPlaybookEditor({ key: null })}
            >
              <Plus aria-hidden="true" />
              新建打法
            </Button>
          </CardHeaderRow>
          <CardContent className="space-y-3">
            {playbooksStaleError ? (
              <div className="flex flex-wrap items-center gap-2">
                <ErrorState
                  inline
                  message={strategyRefreshFailureMessage(playbooksStaleError)}
                  requestId={asyncErrorRequestId(playbooksStaleError)}
                  onRetry={refreshPlaybooks}
                />
                <StatusBadge tone="warning">非最新</StatusBadge>
              </div>
            ) : null}
            {playbooksUpdating ? <UpdatingNotice /> : null}
            <DataTable<StrategyPlaybookSummary>
              columns={playbookColumns}
              rows={playbookRows}
              rowKey={(playbook) => playbook.key}
              isLoading={playbooksFirstLoading}
              error={
                playbooksHasData
                  ? undefined
                  : (playbooksQuery.error ?? undefined)
              }
              isEmpty={playbookRows.length === 0}
              empty={{ message: playbooksGapMessage ?? "还没有打法" }}
              onRetry={refreshPlaybooks}
              actionsHeader="操作"
              mobileLayout="cards"
              rowActions={(playbook) => (
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  aria-label={`编辑打法「${playbook.key}」`}
                  onClick={() => setPlaybookEditor({ key: playbook.key })}
                >
                  编辑
                </Button>
              )}
            />
          </CardContent>
        </Card>
      ) : null}

      <RoleFormSheet
        open={roleEditor !== null}
        role={roleEditor?.role ?? null}
        playbooks={playbookRows}
        onOpenChange={(next) => {
          if (!next) setRoleEditor(null);
        }}
        onSaved={setNotice}
      />

      <PlaybookFormSheet
        open={playbookEditor !== null}
        editKey={editPlaybookKey}
        playbook={editPlaybook}
        detailError={editDetailError}
        onRetryDetail={() => {
          if (editDetail) void editDetail.refetch();
        }}
        onOpenChange={(next) => {
          if (!next) setPlaybookEditor(null);
        }}
      />

      <ConfirmDialog
        open={roleDeleteTarget !== null}
        onOpenChange={(next) => {
          if (!next) setRoleDeleteTarget(null);
        }}
        title={
          roleDeleteTarget ? `删除 ${roleDeleteTarget.name}` : "删除角色"
        }
        impact={ROLE_DELETE_IMPACT}
        confirmLabel="删除"
        pendingLabel="删除中…"
        tone="danger"
        isPending={deleteRole.isPending}
        error={
          deleteRole.isError ? adminErrorMessage(deleteRole.error) : null
        }
        onConfirm={() => {
          if (roleDeleteTarget && !deleteRole.isPending) {
            deleteRole.mutate({ name: roleDeleteTarget.name });
          }
        }}
      />

    </div>
  );
}

export default StrategyPage;
