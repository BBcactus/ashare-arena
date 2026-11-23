/**
 * 旧订阅入口（/me/subscriptions）已并入 agent 详情页的「订阅」分区。
 *
 * 保留路由只为了旧链接不 404：有选中 agent 就跳到它的订阅分区，没有就回 agent 列表。
 */
import { BellRing } from "lucide-react";
import { Link, Navigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useSelectedAgent } from "@/lib/user-queries";

export function SubscriptionsPage() {
  const { agent, agents, isLoading } = useSelectedAgent();

  if (isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-9 w-56" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }

  if (agent) {
    return <Navigate to={`/me/agents/${agent.agent_id}?tab=subscription`} replace />;
  }

  if (!agents.length) {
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
