/**
 * Agent 列表（T2.6，parity #7）。
 *
 * - 存活 / 总资产 / 今日盈亏、状态筛选（在线 / 空闲 / 离线）、分页、搜索全部进 URL
 *   （`useUrlListState`：`?q=&status=&page=`，变更筛选 / 搜索重置 page=1）；
 * - 绑定角色与打法（可搜索、只提交变化字段）、暂停 / 恢复 / 停用（终态，ConfirmDialog）；
 * - 六态：首屏骨架、刷新中 `UpdatingNotice`、刷新失败保留旧数据 + 非最新、
 *   空态区分搜索 / 筛选排空、首载错 `ErrorState`（含 request id 与重试）；
 * - 写操作按 `agent:agent:write` 控制，只读管理员看不到操作列。
 */
import * as React from "react";
import { Link, useNavigate } from "react-router";
import { useQuery } from "@tanstack/react-query";
import { Link2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  adminMeQueryOptions,
  listAdminAgentPage,
  updateAdminAgentStatus,
  type AdminAgentRow,
  type AdminAgentStatus,
  type AdminAgentStatusResult,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import {
  changeClass,
  formatAmount,
  formatSignedAmount,
} from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useUrlListState } from "../../api/use-url-list-state";
import { v2Path } from "../../paths";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { FilterBar } from "../../ui/filter-bar";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import {
  AGENT_LIVENESS_FILTERS,
  AGENT_LIST_PAGE_SIZE,
  AUTO_LEVEL_RETIRED_HINT,
  agentListEmptyMessage,
  agentListPlaybookText,
  agentStatusChangedToast,
  agentStatusFailureMessage,
  agentStatusTransitions,
} from "./agent-model";
import {
  AgentAutoLevelNote,
  AgentLifecycleBadge,
  LivenessBadge,
} from "./agent-badges";
import {
  AgentBindingDialog,
  AgentDisableDialog,
} from "./agent-dialogs";
import { useStrategyOptions } from "./use-strategy-options";

function agentDetailHref(agent: AdminAgentRow): string {
  return v2Path("agent-detail", { agentId: agent.id });
}

export function AgentsPage() {
  const navigate = useNavigate();
  const { keyword: q, filters, page, hasActiveFilters, setKeyword, setPage, setFilter, reset } =
    useUrlListState({ filterKeys: ["status"] });
  const status = filters.status ?? "";

  const list = useQuery({
    queryKey: qk.agents.list({
      keyword: q,
      status,
      page,
      pageSize: AGENT_LIST_PAGE_SIZE,
    }),
    queryFn: () =>
      listAdminAgentPage({ q, status, page, page_size: AGENT_LIST_PAGE_SIZE }),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = can(me.data ?? null, "agent:agent:write");
  const { playbookNameById } = useStrategyOptions();

  const [binding, setBinding] = React.useState<AdminAgentRow | null>(null);
  const [disabling, setDisabling] = React.useState<AdminAgentRow | null>(null);
  const [statusError, setStatusError] = React.useState<string | null>(null);

  const statusMutation = useAdminMutation<
    AdminAgentStatusResult,
    { agent: AdminAgentRow; next: AdminAgentStatus }
  >({
    mutationFn: ({ agent, next }) => updateAdminAgentStatus(agent.id, next),
    invalidates: (vars) =>
      adminInvalidationKeys("agents.updateStatus", { agentId: vars.agent.id }),
    successToast: (vars) => agentStatusChangedToast(vars.agent.name, vars.next),
    toastOnError: false,
    onSuccess: (_data, vars) => {
      setStatusError(null);
      if (vars.next === "disabled") setDisabling(null);
    },
    onError: (error) => {
      setStatusError(agentStatusFailureMessage(error));
    },
  });

  const requestStatus = (agent: AdminAgentRow, next: AdminAgentStatus) => {
    setStatusError(null);
    if (next === "disabled") {
      setDisabling(agent);
      return;
    }
    statusMutation.mutate({ agent, next });
  };

  const items = list.data?.items ?? [];
  const total = list.data?.count ?? 0;
  const hasData = list.data !== undefined;
  const isEmpty = items.length === 0;
  const isFirstLoading = list.isLoading && !hasData;
  const isUpdating = list.isFetching && hasData;
  const staleError = list.error && hasData ? list.error : null;
  const emptyMessage = agentListEmptyMessage(q, status);

  const columns: readonly DataTableColumn<AdminAgentRow>[] = [
    {
      id: "agent",
      header: "Agent",
      className: "w-[180px] max-w-[180px] px-2 xl:w-[240px] xl:max-w-[240px]",
      cell: (agent) => (
        <div className="min-w-0 space-y-0.5">
          <Link
            to={agentDetailHref(agent)}
            title={agent.name}
            onClick={(event) => event.stopPropagation()}
            className="block truncate text-sm font-medium text-foreground underline-offset-2 hover:underline"
          >
            {agent.name}
          </Link>
          <div
            className="truncate font-mono text-[11px] text-muted-foreground"
            title={agent.id}
          >
            {agent.id}
          </div>
          <div className="truncate text-xs text-muted-foreground">
            {agent.owner_username ?? "平台"}
          </div>
        </div>
      ),
    },
    {
      id: "role",
      header: "角色 / 打法",
      className: "w-[105px] max-w-[105px] px-2 xl:w-[140px] xl:max-w-[140px]",
      cell: (agent) => (
        <div className="min-w-0">
          <div className="truncate text-sm font-medium" title={agent.role}>
            {agent.role || "—"}
          </div>
          <div className="mt-1 truncate text-xs text-muted-foreground">
            {agentListPlaybookText(agent.playbook_id, playbookNameById)}
          </div>
        </div>
      ),
    },
    {
      id: "status",
      header: "状态",
      className: "px-2",
      cell: (agent) => (
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-1">
            <LivenessBadge liveness={agent.liveness} />
            <AgentLifecycleBadge status={agent.status} deletedAt={agent.deleted_at} />
          </div>
          <AgentAutoLevelNote
            autoLevel={agent.auto_level}
            hint={AUTO_LEVEL_RETIRED_HINT}
          />
        </div>
      ),
    },
    {
      id: "assets",
      header: "资产 / 今日盈亏",
      align: "right",
      className: "px-2",
      cell: (agent) => (
        <div className="whitespace-nowrap tabular-nums">
          <div>
            {agent.account ? formatAmount(agent.account.equity) : "—"}
            {agent.account && agent.account.unpriced > 0 ? (
              <span className="ml-1 text-xs text-muted-foreground">
                {agent.account.unpriced} 只缺价
              </span>
            ) : null}
          </div>
          <div
            className={`mt-1 text-xs ${
              agent.account?.day_pnl != null
                ? changeClass(agent.account.day_pnl)
                : "text-muted-foreground"
            }`}
          >
            {agent.account?.day_pnl != null
              ? formatSignedAmount(agent.account.day_pnl)
              : "—"}
          </div>
        </div>
      ),
    },
    {
      id: "lastWake",
      header: "最后唤醒",
      className: "hidden min-[1360px]:table-cell px-2",
      cell: (agent) => (
        <span className="whitespace-nowrap text-xs tabular-nums text-muted-foreground">
          {agent.last_wake_at
            ? formatBeijingTime(agent.last_wake_at, { date: true })
            : "—"}
        </span>
      ),
    },
    {
      id: "pending",
      header: "待处理",
      align: "right",
      className: "px-2",
      cell: (agent) => (
        <div className="whitespace-nowrap tabular-nums">
          <div>{agent.pending_events}</div>
          {agent.dead_events > 0 ? (
            <div className="mt-1 text-xs text-destructive">
              {agent.dead_events} 死信
            </div>
          ) : null}
        </div>
      ),
    },
    {
      id: "contest",
      header: "在赛",
      className: "hidden min-[1360px]:table-cell px-2",
      cell: (agent) => (
        <span
          className="block max-w-40 truncate text-xs text-muted-foreground"
          title={agent.contest?.name}
        >
          {agent.contest ? agent.contest.name : "—"}
        </span>
      ),
    },
  ];

  const renderRowActions = (agent: AdminAgentRow) => {
    const transitions = agentStatusTransitions(agent.status);
    const terminal = agent.status === "disabled";
    const pending = statusMutation.isPending;
    return (
      <div className="flex items-center justify-end gap-0.5">
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label="绑定角色与打法"
          title="绑定角色与打法"
          onClick={(event) => {
            event.stopPropagation();
            setBinding(agent);
          }}
        >
          <Link2 className="size-4" />
        </Button>
        {transitions.canResume ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={pending}
            onClick={(event) => {
              event.stopPropagation();
              requestStatus(agent, "active");
            }}
          >
            恢复
          </Button>
        ) : null}
        {transitions.canPause ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            disabled={pending}
            onClick={(event) => {
              event.stopPropagation();
              requestStatus(agent, "paused");
            }}
          >
            暂停
          </Button>
        ) : null}
        {transitions.canDisable ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="text-destructive hover:text-destructive"
            disabled={pending}
            onClick={(event) => {
              event.stopPropagation();
              requestStatus(agent, "disabled");
            }}
          >
            停用
          </Button>
        ) : null}
        {terminal ? (
          <span
            className="px-1 text-xs text-muted-foreground"
            title="已停用（终态）"
          >
            终态
          </span>
        ) : null}
      </div>
    );
  };

  return (
    <div className="space-y-6" data-slot="agents-page">
      <PageHeader
        title="Agent 管理"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={list.dataUpdatedAt ?? 0}
            isFetching={list.isFetching}
            onRefresh={() => {
              void list.refetch();
            }}
          />
        }
      />

      <FilterBar
        keyword={q}
        onKeywordChange={setKeyword}
        keywordPlaceholder="名称 / 角色 / UUID"
        searchLabel="搜索 Agent 名称、角色或 UUID"
        facets={
          <SegmentedControl
            value={status}
            onValueChange={(value) => setFilter("status", value === "" ? undefined : value)}
            options={AGENT_LIVENESS_FILTERS.map((option) => ({
              value: option.value,
              label: option.label,
            }))}
          />
        }
        active={hasActiveFilters}
        onReset={reset}
        resetLabel="重置"
        onRefresh={() => {
          void list.refetch();
        }}
        isRefreshing={list.isFetching}
      />

      {statusError ? (
        <ErrorState
          inline
          message={statusError}
          onRetry={() => {
            statusMutation.reset();
            setStatusError(null);
          }}
        />
      ) : null}

      <Card>
        <CardHeader>
          <CardTitle as="h2">
            Agent
            {list.data ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <ErrorState
              inline
              message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
              requestId={asyncErrorRequestId(staleError)}
              onRetry={() => {
                void list.refetch();
              }}
            />
          ) : null}
          {staleError ? <StatusBadge tone="warning">非最新</StatusBadge> : null}
          {isUpdating ? <UpdatingNotice /> : null}
          <DataTable<AdminAgentRow>
            columns={columns}
            rows={items}
            rowKey={(agent) => agent.id}
            rowClassName={() => "cursor-pointer"}
            isLoading={isFirstLoading}
            error={hasData ? undefined : (list.error ?? undefined)}
            isEmpty={isEmpty}
            empty={{
              message: emptyMessage,
              actionLabel: "清除筛选",
              onClear: hasActiveFilters ? reset : undefined,
            }}
            page={page}
            pageSize={AGENT_LIST_PAGE_SIZE}
            total={total}
            onPageChange={setPage}
            onRetry={() => {
              void list.refetch();
            }}
            onRowClick={(agent) => navigate(agentDetailHref(agent))}
            rowActions={canWrite ? renderRowActions : undefined}
            actionsHeader={canWrite ? "操作" : undefined}
            mobileLayout="cards"
            caption="Agent 列表"
            unit="个"
          />
        </CardContent>
      </Card>

      {binding ? (
        <AgentBindingDialog
          key={binding.id}
          open
          agent={binding}
          onOpenChange={(open) => {
            if (!open) setBinding(null);
          }}
        />
      ) : null}

      <AgentDisableDialog
        open={disabling !== null}
        agent={disabling}
        isPending={statusMutation.isPending}
        error={disabling ? statusError : null}
        onOpenChange={(open) => {
          if (!open) {
            setDisabling(null);
            setStatusError(null);
          }
        }}
        onConfirm={() => {
          if (disabling) statusMutation.mutate({ agent: disabling, next: "disabled" });
        }}
      />
    </div>
  );
}

export default AgentsPage;
