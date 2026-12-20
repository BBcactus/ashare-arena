import { useEffect, useMemo, useState } from "react";
import { Star } from "lucide-react";
import { useSearchParams } from "react-router";
import { PageHeader } from "@/components/layout/page-header";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { Select } from "@/components/ui/select";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { AddWatchForm } from "@/components/watchlist/add-watch-form";
import { WatchTable } from "@/components/watchlist/watch-table";
import { ScreenTab } from "@/components/screen/screen-tab";
import { LiveBreakoutTab } from "@/components/screen/live-breakout-tab";
import { ErrorState } from "@/components/market/data-state";
import { useMyWatchlist, useWatchQuotes } from "@/lib/agent-queries";
import { useMyAgents } from "@/lib/user-queries";
import { watchExpired } from "@/lib/watchlist-expiry";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { parseWatchlistView, nextViewParams } from "@/lib/view-params";
import type { Quote } from "@/lib/types";
export function WatchlistPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const view = parseWatchlistView(searchParams);
  const filter = view.owner;
  const hideExpired = !view.showExpired;
  const [clock, setClock] = useState(Date.now);

  function patch(next: Record<string, string | null>, replace = false) {
    const target = nextViewParams(next);
    if (!target) return;
    setSearchParams(target, { replace });
  }

  useEffect(() => {
    const timer = window.setInterval(() => setClock(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, []);
  const agentsQuery = useMyAgents(1, 100);
  const agents = (agentsQuery.data?.items ?? []).filter((a) => !a.deleted_at);
  const watch = useMyWatchlist(null, view.showExpired);
  const items = watch.data?.fact?.items ?? [];
  const visible = items.filter(
    (item) =>
      (!hideExpired || !watchExpired(item.expires_at, clock)) &&
      (filter === "all" ||
        (filter === "user"
          ? item.agent_id === null
          : item.agent_id === filter)),
  );
  const codes = useMemo(
    () => [...new Set(items.map((item) => item.code))],
    [items],
  );
  const quotesQuery = useWatchQuotes(codes);
  const quotes = new Map<string, Quote>(
    (quotesQuery.data?.fact?.items ?? []).map((item) => [item.code, item]),
  );
  return (
    <div className="space-y-4">
      <PageHeader title="自选" />
      <Tabs
        value={view.tab}
        onValueChange={(next) => patch({ tab: next === "watch" ? null : next })}
        className="space-y-4"
      >
        <TabsList className="grid w-full grid-cols-4">
          <TabsTrigger className="px-2 text-xs sm:px-3 sm:text-sm" value="watch">
            自选
          </TabsTrigger>
          <TabsTrigger className="px-2 text-xs sm:px-3 sm:text-sm" value="ask">
            一句话选股
          </TabsTrigger>
          <TabsTrigger className="px-2 text-xs sm:px-3 sm:text-sm" value="manual">
            指标选股
          </TabsTrigger>
          <TabsTrigger className="px-2 text-xs sm:px-3 sm:text-sm" value="live">
            盘中突破
          </TabsTrigger>
        </TabsList>
        <TabsContent value="watch">
          <Card>
            <CardHeaderRow>
              <CardTitle className="flex items-center gap-2">
                <Star className="size-4" />
                自选
                <span className="text-xs font-normal text-muted-foreground">
                  {visible.length} 只
                </span>
              </CardTitle>
              <Select
                aria-label="筛选自选归属"
                className="h-8 max-w-48 px-2 text-xs"
                value={filter}
                onChange={(event) =>
                  patch({ owner: event.target.value === "all" ? null : event.target.value })
                }
              >
                <option value="all">全部</option>
                <option value="user">我的</option>
                {agents.map((agent) => (
                  <option key={agent.agent_id} value={agent.agent_id}>
                    {agent.name}
                  </option>
                ))}
              </Select>
            </CardHeaderRow>
            <CardContent className="space-y-3">
              <label className="flex items-center justify-end gap-2 text-xs">
                <Switch
                  aria-label="隐藏已过期自选"
                  checked={hideExpired}
                  onCheckedChange={(hide) =>
                    patch({ expired: hide ? null : "1" })
                  }
                />
                隐藏已过期
              </label>
              <AddWatchForm />
              {watch.error && visible.length === 0 ? (
                <ErrorState
                  message={marketLoadErrorMessage("watchlist")}
                  onRetry={() => void watch.refetch()}
                />
              ) : (
                <>
                  {watch.error ? (
                    <ErrorState
                      inline
                      message="自选刷新失败，下面仍是上次的结果"
                      onRetry={() => void watch.refetch()}
                    />
                  ) : null}
                  {/* 行情是另一条请求：它挂了只影响报价列，自选列表和增删照旧可用。 */}
                  {quotesQuery.error ? (
                    <ErrorState
                      inline
                      message={marketLoadErrorMessage("quote")}
                      onRetry={() => void quotesQuery.refetch()}
                    />
                  ) : null}
                  <WatchTable
                    items={visible}
                    quotes={quotes}
                    missing={quotesQuery.data?.fact?.missing ?? []}
                    loading={watch.isPending}
                    agents={agents}
                  />
                </>
              )}
            </CardContent>
          </Card>
        </TabsContent>
        <TabsContent value="ask">
          <ScreenTab mode="ask" agents={agents} />
        </TabsContent>
        <TabsContent value="manual">
          <ScreenTab mode="manual" agents={agents} />
        </TabsContent>
        <TabsContent value="live">
          <LiveBreakoutTab />
        </TabsContent>
      </Tabs>
    </div>
  );
}
export default WatchlistPage;
