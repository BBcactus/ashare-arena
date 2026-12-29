import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { getAdminAgentCapabilityUpgrades } from "@/lib/admin-api";
import type { AgentId } from "@/lib/identity-ids";
import { formatBeijingTime } from "@/lib/time";
import { EmptyState } from "../../../ui/states";

/** 平台能力升级记录：skill / listener 真实版本变化（首次基线不算升级），只读。 */
export function CapabilityUpgradesCard({ agentId }: { readonly agentId: AgentId }) {
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "capability-upgrades"],
    queryFn: () => getAdminAgentCapabilityUpgrades(agentId),
    retry: false,
    staleTime: 30_000,
  });
  const items = query.data?.items ?? [];

  return (
    <Card data-slot="admin-capability-upgrades-card">
      <CardHeader>
        <CardTitle>平台升级记录</CardTitle>
      </CardHeader>
      <CardContent>
        {query.isPending ? (
          <Skeleton className="h-10 w-full" />
        ) : query.error ? (
          <p className="text-sm text-destructive">
            {(query.error as Error).message}
          </p>
        ) : items.length === 0 ? (
          <EmptyState inline message="尚无升级记录" />
        ) : (
          <div className="space-y-1.5">
            {items.map((row, index) => (
              <div
                key={`${row.component}-${row.from_version}-${row.to_version}-${row.observed_at}-${index}`}
                className="flex items-center gap-2 text-sm"
              >
                <Badge variant="outline" className="shrink-0 font-normal">
                  {row.component_label}
                </Badge>
                <span className="font-mono text-xs tabular-nums">
                  {row.from_version} → {row.to_version}
                </span>
                <span className="ml-auto shrink-0 text-xs text-muted-foreground">
                  {formatBeijingTime(row.observed_at, { date: true })}
                </span>
              </div>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
