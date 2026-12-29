import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  getAdminAgentSubscriptions,
  type AdminAgentSubscriptionItem,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { eventTypeGroup, eventTypeLabel } from "@/lib/event-catalog";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { KeyValueList, type KeyValueItem } from "../../../ui/key-value-list";
import { ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  SUBSCRIPTION_SOURCE_LABEL,
  mutedDefaultSubscriptions,
  subscriptionBudgetEntries,
} from "../agent-model";

const SUBSCRIPTIONS_EMPTY_MESSAGE = "这个 agent 没有订阅任何事件";

/**
 * 资产 / 订阅（旧 `AdminAgentSubscriptionsTab` parity；只读，不开放订阅写入）。
 *
 * - 订阅事件：事件 label + 分组、模式、来源（角色预设 / 打法预设 / 手动）、是否默认；
 * - 默认订阅曾退订的 pattern 单独列一行，提示与默认集合的差异；
 * - 唤醒预算：优先级 + 已知预算键按人话格式化，未知键原样展示。
 */
export function SubscriptionsTab({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.subscriptions(agentId),
    queryFn: () => getAdminAgentSubscriptions(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const data = query.data;
  const items = React.useMemo(() => data?.items ?? [], [data]);

  const columns = React.useMemo<
    readonly DataTableColumn<AdminAgentSubscriptionItem>[]
  >(
    () => [
      {
        id: "event",
        header: "事件",
        cell: (item) => (
          <div className="min-w-0">
            <div>{eventTypeLabel(item.pattern)}</div>
            <div className="text-[11px] text-muted-foreground">
              {eventTypeGroup(item.pattern)}
            </div>
          </div>
        ),
      },
      {
        id: "pattern",
        header: "模式",
        cell: (item) => (
          <span className="font-mono text-xs break-all">{item.pattern}</span>
        ),
      },
      {
        id: "source",
        header: "来源",
        cell: (item) => (
          <Badge variant="outline">
            {SUBSCRIPTION_SOURCE_LABEL[item.source] ?? item.source}
          </Badge>
        ),
      },
      {
        id: "default",
        header: "默认",
        cell: (item) =>
          item.default ? (
            <Badge variant="secondary">默认</Badge>
          ) : (
            <span className="text-muted-foreground">—</span>
          ),
      },
    ],
    [],
  );

  const mutedDefaults = React.useMemo(
    () =>
      data ? mutedDefaultSubscriptions(data.default_subscriptions, data.on) : [],
    [data],
  );

  const budgetItems = React.useMemo<KeyValueItem[]>(() => {
    if (!data) return [];
    return [
      { label: "优先级", value: data.priority ?? "—", mono: true },
      ...subscriptionBudgetEntries(data.budget).map((entry) => ({
        label: entry.label,
        value: entry.value,
        mono: true,
      })),
    ];
  }, [data]);

  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);

  return (
    <div className="space-y-4" data-slot="agent-subscriptions-tab">
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5">
            订阅事件
            {data ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {items.length}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={() => {
                  void query.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : null}
          {updating ? <UpdatingNotice /> : null}
          <DataTable<AdminAgentSubscriptionItem>
            columns={columns}
            rows={items}
            rowKey={(item, index) => `${item.pattern}:${index}`}
            isLoading={query.isLoading && !data}
            error={data ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(data) && items.length === 0}
            empty={{ message: SUBSCRIPTIONS_EMPTY_MESSAGE }}
            onRetry={() => {
              void query.refetch();
            }}
            caption="订阅事件"
            unit="条"
          />
          {mutedDefaults.length > 0 ? (
            <p className="text-xs text-muted-foreground">
              默认订阅已退订：
              <span className="font-mono break-all">
                {mutedDefaults.join("、")}
              </span>
            </p>
          ) : null}
        </CardContent>
      </Card>

      {data ? (
        <Card>
          <CardHeader>
            <CardTitle>唤醒预算</CardTitle>
          </CardHeader>
          <CardContent>
            <KeyValueList items={budgetItems} emptyMessage="没有唤醒预算" />
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}
