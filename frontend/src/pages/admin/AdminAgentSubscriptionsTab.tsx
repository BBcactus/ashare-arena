import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { useQuery } from "@tanstack/react-query";

import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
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
  getAdminAgentSubscriptions,
  type AdminAgentSubscriptionItem,
} from "@/lib/admin-api";
import {
  eventTypeDescription,
  eventTypeGroup,
  eventTypeLabel,
} from "@/lib/event-catalog";

const SOURCE_LABEL: Record<AdminAgentSubscriptionItem["source"], string> = {
  role: "角色预设",
  playbook: "打法预设",
  manual: "手动",
};

const BUDGET_LABEL: Record<string, string> = {
  max_wakes_per_day: "每日唤醒上限",
  max_tokens_per_day: "每日 Token 上限",
  quiet_hours: "静默时段",
  coalesce_ms: "事件合并窗口",
};

function budgetValue(key: string, value: unknown): string {
  if (key === "quiet_hours" && Array.isArray(value)) {
    return `${String(value[0]).padStart(2, "0")}:00–${String(value[1]).padStart(2, "0")}:00`;
  }
  if (key === "coalesce_ms" && typeof value === "number") {
    return `${value / 1000} 秒`;
  }
  if (typeof value === "object" && value !== null) return JSON.stringify(value);
  return String(value);
}

/**
 * 「订阅」页：唤醒策略里订阅了哪些事件、每个模式从哪来、以及唤醒预算。
 *
 * 数据与概览页原来的「唤醒订阅」区块同源，单独成页是为了让「工具」与「订阅」
 * 两个可见面各占一个 tab，不再挤在概览里。
 */
export function AdminAgentSubscriptionsTab({ agentId }: { agentId: AgentId }) {
  const subscriptions = useQuery({
    queryKey: ["admin", "agent", agentId, "subscriptions"],
    queryFn: () => getAdminAgentSubscriptions(agentId),
  });

  if (subscriptions.isLoading) return <Skeleton className="h-64 w-full" />;
  if (subscriptions.isError)
    return (
      <ErrorState
        message={adminErrorMessage(subscriptions.error)}
        onRetry={() => void subscriptions.refetch()}
      />
    );
  const data = subscriptions.data;
  if (!data) return <EmptyState message="没有这个 agent 的订阅数据" />;

  const mutedDefaults = data.default_subscriptions.filter(
    (pattern) => !data.on.includes(pattern)
  );
  const budget = Object.entries(data.budget);

  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            订阅事件 <span className="text-muted-foreground">{data.items.length}</span>
          </CardTitle>
        </CardHeader>
        <CardContent>
          {data.items.length ? (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>事件</TableHead>
                  <TableHead>模式</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>默认</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.items.map((item) => (
                  <TableRow key={item.pattern}>
                    <TableCell className="align-top">
                      <div>{eventTypeLabel(item.pattern)}</div>
                      <div className="text-xs text-muted-foreground">
                        {eventTypeGroup(item.pattern)}
                      </div>
                    </TableCell>
                    <TableCell className="align-top font-mono text-xs" title={eventTypeDescription(item.pattern) || item.pattern}>
                      {item.pattern}
                    </TableCell>
                    <TableCell className="align-top">
                      <Badge variant="outline" className="font-normal">
                        {SOURCE_LABEL[item.source]}
                      </Badge>
                    </TableCell>
                    <TableCell className="align-top">
                      {item.default ? (
                        <Badge variant="secondary" className="font-normal">默认</Badge>
                      ) : (
                        <span className="text-muted-foreground">—</span>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          ) : (
            <EmptyState message="这个 agent 没有订阅任何事件" />
          )}
          {mutedDefaults.length ? (
            <p className="mt-3 text-xs text-muted-foreground">
              默认订阅已退订：<span className="font-mono">{mutedDefaults.join("、")}</span>
            </p>
          ) : null}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">唤醒预算</CardTitle>
        </CardHeader>
        <CardContent className="space-y-1.5">
          <div className="flex justify-between gap-4">
            <span className="text-muted-foreground">优先级</span>
            <span className="font-mono tabular-nums">{data.priority ?? "—"}</span>
          </div>
          {budget.map(([key, value]) => (
            <div key={key} className="flex justify-between gap-4">
              <span className="text-muted-foreground">{BUDGET_LABEL[key] ?? key}</span>
              <span className="font-mono tabular-nums">{budgetValue(key, value)}</span>
            </div>
          ))}
        </CardContent>
      </Card>
    </div>
  );
}
