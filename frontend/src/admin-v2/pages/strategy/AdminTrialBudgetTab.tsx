/**
 * 管理后台 v2 · 策略管理「试验预算」只读 tab（item 635）。
 *
 * 只读展示全平台账户的策略试验预算、成交重算消耗与事件（自动停用记录）；
 * 写入口在 agent 的 MCP / 用户侧页面，管理端不代改状态、不代下单。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { getAdminTrialBudget, listAdminTrialBudgets } from "@/lib/admin-api";
import { formatAmount, formatRatioPct, formatTradeTime } from "@/lib/format";
import {
  TRIAL_BUDGET_STATUS_LABEL,
  TRIAL_BUDGET_STATUS_TONE,
  type TrialBudget,
  type TrialBudgetStatus,
} from "@/lib/trial-budget-types";
import { qk } from "../../api/query-keys";
import { asyncErrorRequestId } from "../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs } from "../../ui/page-tabs";
import { StatusBadge, type StatusTone } from "../../ui/status-badge";
import { EmptyState, ErrorState, UpdatingNotice } from "../../ui/states";
import { STRATEGY_TABS, strategyRefreshFailureMessage } from "./strategy-model";

const TONE_MAP: Record<TrialBudgetStatus, StatusTone> = {
  active: "success",
  paused: "warning",
  exhausted: "danger",
  expired: "neutral",
  retired: "neutral",
};

function budgetTone(status: TrialBudgetStatus): StatusTone {
  return TONE_MAP[status] ?? TRIAL_BUDGET_STATUS_TONE[status] ?? "neutral";
}

const columns: readonly DataTableColumn<TrialBudget>[] = [
  {
    id: "name",
    header: "预算",
    cell: (item) => (
      <span className="text-xs">
        <span className="font-medium">{item.name}</span>
        <span className="ml-1 text-muted-foreground">#{item.id}</span>
      </span>
    ),
  },
  {
    id: "playbook",
    header: "打法版本",
    cell: (item) => (
      <span className="text-xs text-muted-foreground">
        {item.playbook_key}
        {item.playbook_version != null ? ` v${item.playbook_version}` : ""}
      </span>
    ),
  },
  {
    id: "status",
    header: "状态",
    cell: (item) => (
      <StatusBadge tone={budgetTone(item.status)}>
        {TRIAL_BUDGET_STATUS_LABEL[item.status] ?? item.status}
      </StatusBadge>
    ),
  },
  {
    id: "baseline",
    header: "基线权益",
    hideOnMobile: true,
    cell: (item) => (
      <span className="text-xs tabular-nums">
        ¥{formatAmount(item.baseline_equity)}
      </span>
    ),
  },
  {
    id: "limits",
    header: "额度",
    hideOnMobile: true,
    cell: (item) => (
      <span className="text-xs text-muted-foreground">
        {[
          item.max_loss_per_trade != null
            ? `单次 ¥${formatAmount(item.max_loss_per_trade)}`
            : null,
          item.max_daily_loss != null
            ? `单日 ¥${formatAmount(item.max_daily_loss)}`
            : null,
          item.max_cumulative_loss != null
            ? `累计 ¥${formatAmount(item.max_cumulative_loss)}`
            : null,
        ]
          .filter(Boolean)
          .join(" · ") || "—"}
      </span>
    ),
  },
  {
    id: "updated",
    header: "更新",
    hideOnMobile: true,
    cell: (item) => (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {formatTradeTime(item.updated_at)}
      </span>
    ),
  },
];

const PAGE_SIZE = 50;

export function AdminTrialBudgetTab() {
  const [offset, setOffset] = React.useState(0);
  const budgetsQuery = useQuery({
    queryKey: [...qk.strategy.trialBudgets(), offset],
    queryFn: () => listAdminTrialBudgets({ limit: PAGE_SIZE, offset }),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const [targetId, setTargetId] = React.useState<number | null>(null);

  const rows = budgetsQuery.data?.fact?.items ?? [];
  const total = budgetsQuery.data?.fact?.total ?? rows.length;
  const hasMore = budgetsQuery.data?.fact?.has_more ?? false;
  const hasData = budgetsQuery.data !== undefined;
  const firstLoading = budgetsQuery.isLoading && !hasData;
  const updating = budgetsQuery.isFetching && hasData;
  const staleError = hasData && budgetsQuery.error ? budgetsQuery.error : null;
  const gapMessage =
    hasData && budgetsQuery.data?.fact === null
      ? budgetsQuery.data.gap?.trim() || "试验预算暂不可用"
      : null;

  const refresh = React.useCallback(() => {
    void budgetsQuery.refetch();
  }, [budgetsQuery]);

  return (
    <div className="space-y-6" data-slot="admin-trial-budget-tab">
      <PageHeader
        title="策略管理"
        purpose="角色约束风控（mandate）并限定允许打法，打法定义可复用的交易模板。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={budgetsQuery.dataUpdatedAt ?? 0}
            isFetching={budgetsQuery.isFetching}
            onRefresh={refresh}
          />
        }
        tabs={<PageTabs tabs={STRATEGY_TABS} defaultValue="roles" />}
      />
      <Card>
        <CardHeaderRow>
          <CardTitle as="h2" className="text-sm">
            试验预算
            {hasData ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          {staleError ? (
            <div className="flex flex-wrap items-center gap-2">
              <ErrorState
                inline
                message={strategyRefreshFailureMessage(staleError)}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={refresh}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </div>
          ) : null}
          {updating ? <UpdatingNotice /> : null}
          <DataTable<TrialBudget>
            columns={columns}
            rows={rows}
            rowKey={(item) => String(item.id)}
            isLoading={firstLoading}
            error={hasData ? undefined : (budgetsQuery.error ?? undefined)}
            isEmpty={rows.length === 0}
            empty={{ message: gapMessage ?? "还没有试验预算" }}
            onRetry={refresh}
            actionsHeader="操作"
            mobileLayout="cards"
            rowActions={(item) => (
              <Button
                type="button"
                size="sm"
                variant="ghost"
                aria-label={`查看试验预算「${item.name}」`}
                onClick={() => setTargetId(item.id)}
              >
                查看
              </Button>
            )}
          />
          {hasData && (offset > 0 || hasMore) ? (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-muted-foreground tabular-nums">
                {offset + 1}–{offset + rows.length} / {total}
              </span>
              <div className="flex gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={offset === 0 || budgetsQuery.isFetching}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  上一页
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!hasMore || budgetsQuery.isFetching}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  下一页
                </Button>
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>
      {targetId !== null ? (
        <TrialBudgetDetailDialog
          budgetId={targetId}
          onClose={() => setTargetId(null)}
        />
      ) : null}
    </div>
  );
}

function TrialBudgetDetailDialog({
  budgetId,
  onClose,
}: {
  readonly budgetId: number;
  readonly onClose: () => void;
}) {
  const detailQuery = useQuery({
    queryKey: qk.strategy.trialBudgetDetail(budgetId),
    queryFn: () => getAdminTrialBudget(budgetId),
    retry: false,
    staleTime: 30_000,
  });
  const fact = detailQuery.data?.fact ?? null;
  return (
    <Dialog
      open
      onOpenChange={(next) => {
        if (!next) onClose();
      }}
    >
      <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>试验预算 #{budgetId}</DialogTitle>
          <DialogDescription>额度 · 消耗 · 事件</DialogDescription>
        </DialogHeader>
        {detailQuery.isPending ? (
          <div className="space-y-2">
            <Skeleton className="h-24 w-full" />
            <Skeleton className="h-24 w-full" />
          </div>
        ) : detailQuery.isError ? (
          <ErrorState
            message={detailQuery.error.message}
            onRetry={() => void detailQuery.refetch()}
          />
        ) : fact ? (
          <div className="space-y-4">
            <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
              <div>
                <div className="text-xs text-muted-foreground">状态</div>
                <StatusBadge tone={budgetTone(fact.budget.status)}>
                  {TRIAL_BUDGET_STATUS_LABEL[fact.budget.status] ??
                    fact.budget.status}
                </StatusBadge>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">打法版本</div>
                <div>
                  {fact.budget.playbook_key}
                  {fact.budget.playbook_version != null
                    ? ` v${fact.budget.playbook_version}`
                    : ""}
                </div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">账户</div>
                <div className="font-mono text-xs">{fact.budget.account_id}</div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">基线权益</div>
                <div className="tabular-nums">
                  ¥{formatAmount(fact.budget.baseline_equity)}
                </div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">已实现盈亏</div>
                <div className="tabular-nums">
                  ¥{formatAmount(fact.metrics.realized_pnl)}
                </div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">累计亏损</div>
                <div className="tabular-nums">
                  ¥{formatAmount(fact.metrics.cumulative_loss)}
                </div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">回撤</div>
                <div className="tabular-nums">
                  {formatRatioPct(fact.metrics.drawdown_pct, 2, false)}
                </div>
              </div>
              <div>
                <div className="text-xs text-muted-foreground">成交笔数</div>
                <div className="tabular-nums">{fact.metrics.trade_count}</div>
              </div>
            </div>
            {fact.budget.status_reason ? (
              <p className="text-sm text-muted-foreground">
                停用原因：{fact.budget.status_reason}
              </p>
            ) : null}
            {(fact.gaps ?? []).length > 0 ? (
              <p className="text-xs text-muted-foreground">
                数据缺口：{(fact.gaps ?? []).join("；")}
              </p>
            ) : null}
            {(fact.events ?? []).length > 0 ? (
              <div className="space-y-1">
                <div className="text-sm font-medium">事件</div>
                {(fact.events ?? []).map((event) => (
                  <div
                    key={event.id}
                    className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground"
                  >
                    <span className="tabular-nums">
                      {formatTradeTime(event.as_of)}
                    </span>
                    <BadgeText>{event.event_type}</BadgeText>
                    <span>{event.reason || event.reason_code || "—"}</span>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        ) : (
          <EmptyState
            message={detailQuery.data?.gap ?? "这条试验预算不可见"}
          />
        )}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function BadgeText({ children }: { children: React.ReactNode }) {
  return (
    <span className="rounded border px-1.5 py-0.5 font-mono text-[11px]">
      {children}
    </span>
  );
}
