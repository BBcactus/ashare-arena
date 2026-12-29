import type { AgentId } from "@/lib/identity-ids";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatBeijingTime } from "@/lib/time";
import { useAgentCapabilityUpgrades } from "@/lib/user-queries";

/** 平台能力升级记录：只列真实版本变化（首次基线不展示）；只读。 */
export function AgentCapabilityUpgradesCard({ agentId }: { agentId: AgentId }) {
  const query = useAgentCapabilityUpgrades(agentId);
  const items = query.data?.items ?? [];

  return (
    <Card className="md:col-span-2" data-slot="capability-upgrades-card">
      <CardHeaderRow>
        <CardTitle className="text-sm">平台升级记录</CardTitle>
      </CardHeaderRow>
      <CardContent>
        {query.isLoading ? (
          <Skeleton className="h-12 w-full" />
        ) : query.error ? (
          <p className="text-xs text-destructive">
            {(query.error as Error).message}
          </p>
        ) : items.length === 0 ? (
          <EmptyState inline message="尚无升级记录" />
        ) : (
          <div className="space-y-1.5">
            {items.map((row, index) => (
              <div
                key={`${row.component}-${row.from_version}-${row.to_version}-${row.observed_at}-${index}`}
                className="flex items-center gap-2 text-xs"
              >
                <Badge
                  variant="outline"
                  className="shrink-0 text-[10px] font-normal"
                >
                  {row.component_label}
                </Badge>
                <span className="font-mono text-[11px] tabular-nums">
                  {row.from_version} → {row.to_version}
                </span>
                <span className="ml-auto shrink-0 text-[11px] text-muted-foreground">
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
