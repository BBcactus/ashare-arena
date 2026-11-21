import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Star } from "lucide-react";

import { ErrorState } from "@/components/market/data-state";
import { AddWatchForm } from "@/components/watchlist/add-watch-form";
import { WatchTable } from "@/components/watchlist/watch-table";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useAgentMe, useWatchQuotes, useWatchlist } from "@/lib/agent-queries";
import type { Quote } from "@/lib/types";

type Scope = "all" | "user" | "agent";

const SCOPES: { value: Scope; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "user", label: "我的" },
  { value: "agent", label: "agent 关注" },
];

export function WatchlistPage() {
  const [scope, setScope] = useState<Scope>("all");
  const me = useAgentMe();
  const watch = useWatchlist();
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
    () => (scope === "all" ? items : items.filter((i) => i.source === scope)),
    [items, scope]
  );

  if (me.isError) {
    return (
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Star className="size-4 text-primary" />
            自选
          </CardTitle>
          <CardDescription>还没有 agent。</CardDescription>
          <Button variant="outline" size="sm" className="mt-2" asChild>
            <Link to="/chat">去「对话」接入</Link>
          </Button>
        </CardHeader>
        <CardContent className="text-sm text-muted-foreground">
          {(me.error as Error).message}
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-col gap-3 space-y-0 sm:flex-row sm:items-start sm:justify-between">
          <div className="space-y-1.5">
            <CardTitle className="flex items-center gap-2">
              <Star className="size-4 text-primary" />
              自选
              <span className="text-xs font-normal text-muted-foreground">
                {items.length} 只
              </span>
            </CardTitle>
          </div>
          <Tabs value={scope} onValueChange={(value) => setScope(value as Scope)}>
            <TabsList>
              {SCOPES.map((item) => (
                <TabsTrigger key={item.value} value={item.value}>
                  {item.label}
                </TabsTrigger>
              ))}
            </TabsList>
          </Tabs>
        </CardHeader>
        <CardContent className="space-y-3">
          <AddWatchForm disabled={me.isPending} />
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
