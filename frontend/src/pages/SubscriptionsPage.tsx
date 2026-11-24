/**
 * 旧订阅入口（/me/subscriptions）已并入 agent 详情页的「订阅」分区。
 *
 * 保留路由只为了旧链接不 404：名下只有一个 agent 时直接跳到它的订阅分区，
 * 有多个就回 agent 列表让用户自己挑——**没有「全局选中的 agent」可跳了**（item 157）。
 */
import { BellRing } from "lucide-react";
import { Link, Navigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useMyAgents } from "@/lib/user-queries";

export function SubscriptionsPage() {
  const agentsQuery = useMyAgents();
  const agents = agentsQuery.data?.items ?? [];

  if (agentsQuery.isPending) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-9 w-56" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (agents.length === 1) {
    return (
      <Navigate to={`/me/agents/${agents[0].agent_id}?tab=subscription`} replace />
    );
  }

  if (agents.length === 0) {
    return (
      <Card>
        <CardContent className="flex flex-col items-center gap-3 py-12">
          <BellRing className="size-6 text-muted-foreground" />
          <p className="text-sm text-muted-foreground">还没有 agent</p>
          <Button asChild size="sm">
            <Link to="/me/agents">创建 agent</Link>
          </Button>
        </CardContent>
      </Card>
    );
  }

  return <Navigate to="/me/agents" replace />;
}
