import { ErrorState, EmptyState } from "@/components/market/data-state";
import { Link } from "react-router-dom";

import {
  DashboardCard,
  DashboardCardBody,
  DashboardCardHeader,
} from "@/components/market/dashboard-card";
import { CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { formatTime } from "@/lib/format";
import { useNews } from "@/lib/queries";

const SOURCE_LABEL: Record<string, string> = {
  cls: "财联社",
  wscn: "见闻",
  ths: "同花顺",
};

const MINI_ROWS = 6;

/** 行情页资讯入口：最近几条电报，整条点进 /market/news。 */
export function NewsMiniCard() {
  const news = useNews("", MINI_ROWS);
  if (news.isError) return <ErrorState message={news.error?.message} onRetry={() => void news.refetch()} />;
  const items = news.data?.fact?.news ?? [];

  return (
    <DashboardCard size="auto">
      <DashboardCardHeader className="flex flex-row items-center justify-between space-y-0">
        <CardTitle className="text-sm">资讯</CardTitle>
        <Link
          to="/market/news"
          className="text-[11px] text-muted-foreground hover:text-foreground"
        >
          电报流 ↗
        </Link>
      </DashboardCardHeader>
      <DashboardCardBody scroll={false} className="space-y-1">
        {news.isLoading ? (
          Array.from({ length: MINI_ROWS }).map((_, index) => (
            <Skeleton key={index} className="h-7 w-full" />
          ))
        ) : items.length === 0 ? (
          <EmptyState message="还没有资讯" />
        ) : (
          items.map((item) => (
            <Link
              key={item.id}
              to="/market/news"
              className="flex items-start gap-2 rounded-md px-1 py-1 transition-colors hover:bg-muted/60"
            >
              <span className="tabular-nums w-8 shrink-0 pt-px text-[11px] text-muted-foreground">
                {formatTime(item.published_at)}
              </span>
              <span className="min-w-0 flex-1">
                <span className="line-clamp-1 text-xs leading-snug">
                  {item.title}
                </span>
                <span className="mt-0.5 flex flex-wrap items-center gap-1 text-[10px] text-muted-foreground">
                  <span>{SOURCE_LABEL[item.source] ?? item.source}</span>
                  {(item.topics?.sectors ?? []).slice(0, 2).map((sector) => (
                    <span key={`${item.id}-${sector.name}`}>
                      · {sector.name}
                    </span>
                  ))}
                </span>
              </span>
            </Link>
          ))
        )}
      </DashboardCardBody>
    </DashboardCard>
  );
}
