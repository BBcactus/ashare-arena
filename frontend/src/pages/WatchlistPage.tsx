import { PageHeader } from "@/components/layout/page-header";
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Bot, Star } from "lucide-react";

import { ErrorState } from "@/components/market/data-state";
import { AddWatchForm } from "@/components/watchlist/add-watch-form";
import { WatchTable } from "@/components/watchlist/watch-table";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useMyWatchlist, useWatchQuotes } from "@/lib/agent-queries";
import { useMyAgents } from "@/lib/user-queries";
import type { Quote } from "@/lib/types";

type Scope = "all" | "user" | "agent";
type AgentFilter = "all" | number;

const SCOPES: { value: Scope; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "user", label: "我的" },
  { value: "agent", label: "agent 关注" },
];

/**
 * 自选页（用户视角）：列出名下所有 agent 的自选，两个筛选各管一件事——
 * 「所属 agent」是这行归谁，来源是这行谁加的（user / agent）。
 */
export function WatchlistPage() {
  const [scope, setScope] = useState<Scope>("all");
  const [agentFilter, setAgentFilter] = useState<AgentFilter>("all");
  const [targetId, setTargetId] = useState<number | null>(null);

  const agentsQuery = useMyAgents();
  const agents = useMemo(
    () => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at),
    [agentsQuery.data]
  );
  const watch = useMyWatchlist();
  const items = watch.data?.fact?.items ?? [];

  const codes = useMemo(() => items.map((item) => item.code), [items]);
  const quotesQuery = useWatchQuotes(codes);

  const quotes = useMemo(() => {
    const map = new Map<string, Quote>();
    for (const quote of quotesQuery.data?.fact?.items ?? []) {
      map.set(quote.code, quote);
    }
    return map;
  }, [quotesQuery.data]);

  const missing = quotesQuery.data?.fact?.missing ?? [];

  const visible = useMemo(
    () =>
      items.filter(
        (item) =>
          (scope === "all" || item.source === scope) &&
          (agentFilter === "all" || item.agent_id === agentFilter)
      ),
    [items, scope, agentFilter]
  );

  // 只有一个 agent 时没得选，直接落成它；有多个就必须选，不替用户决定写进谁家。
  const addTargetId =
    agentFilter !== "all"
      ? agentFilter
      : (targetId ?? (agents.length === 1 ? agents[0].agent_id : null));
  const filterName =
    agentFilter === "all"
      ? "全部 agent"
      : (agents.find((agent) => agent.agent_id === agentFilter)?.name ??
        "全部 agent");

  if (!agentsQuery.isPending && agents.length === 0) {
    return (
      <div className="space-y-4">
        <PageHeader title="自选" />
        <Card>
          <CardHeader variant="description">
            <CardTitle className="flex items-center gap-2">
              <Star className="size-4 text-primary" />
              自选
            </CardTitle>
            <CardDescription>还没有 agent。</CardDescription>
            <Button variant="outline" size="sm" className="mt-2" asChild>
              <Link to="/chat">去「对话」接入</Link>
            </Button>
          </CardHeader>
        </Card>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader title="自选" />
      <Card>
        <CardHeaderRow>
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2">
              <Star className="size-4 text-primary" />
              自选
              <span className="text-xs font-normal text-muted-foreground">
                {visible.length} 只
              </span>
            </CardTitle>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {agents.length > 1 ? (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button variant="outline" size="sm" className="gap-2">
                    <Bot className="size-4" />
                    <span className="max-w-[140px] truncate">{filterName}</span>
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="w-48">
                  <DropdownMenuLabel>所属 agent</DropdownMenuLabel>
                  <DropdownMenuSeparator />
                  <DropdownMenuRadioGroup
                    value={agentFilter === "all" ? "all" : String(agentFilter)}
                    onValueChange={(value) =>
                      setAgentFilter(value === "all" ? "all" : Number(value))
                    }
                  >
                    <DropdownMenuRadioItem value="all">
                      全部 agent
                    </DropdownMenuRadioItem>
                    {agents.map((agent) => (
                      <DropdownMenuRadioItem
                        key={agent.agent_id}
                        value={String(agent.agent_id)}
                      >
                        <span className="truncate">{agent.name}</span>
                      </DropdownMenuRadioItem>
                    ))}
                  </DropdownMenuRadioGroup>
                </DropdownMenuContent>
              </DropdownMenu>
            ) : null}
            <Tabs value={scope} onValueChange={(value) => setScope(value as Scope)}>
              <TabsList>
                {SCOPES.map((item) => (
                  <TabsTrigger key={item.value} value={item.value}>
                    {item.label}
                  </TabsTrigger>
                ))}
              </TabsList>
            </Tabs>
          </div>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <AddWatchForm
            agents={agents}
            agentId={addTargetId}
            onAgentIdChange={setTargetId}
            disabled={agentsQuery.isPending}
          />
          {watch.isError ? (
            <ErrorState
              message={(watch.error as Error).message}
              onRetry={() => void watch.refetch()}
            />
          ) : (
            <WatchTable
              items={visible}
              quotes={quotes}
              missing={missing}
              loading={watch.isPending}
            />
          )}
        </CardContent>
      </Card>
    </div>
  );
}

export default WatchlistPage;
