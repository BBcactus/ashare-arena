import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import { ErrorState, EmptyState } from "@/components/market/data-state";
import { ExternalLink } from "lucide-react";
import { Link } from "react-router-dom";

import { Skeleton } from "@/components/ui/skeleton";
import { formatTime } from "@/lib/format";
import { useNews } from "@/lib/queries";
import type { NewsItem } from "@/lib/types";

const SOURCE_LABEL: Record<string, string> = {
  cls: "财联社",
  wscn: "见闻",
  ths: "同花顺",
};

const MINI_ROWS = 6;

/** 单条：有原文就整条打开原文，拿不到 url 时退回资讯页（不渲染空链接）。 */
function MiniNewsRow({ item }: { item: NewsItem }) {
  const body = (
    <>
      <span className="tabular-nums w-8 shrink-0 pt-px text-[11px] text-muted-foreground">
        {formatTime(item.published_at)}
      </span>
      <span className="min-w-0 flex-1">
        <span className="line-clamp-1 text-xs leading-snug">{item.title}</span>
        <span className="mt-0.5 flex flex-wrap items-center gap-1 text-[10px] text-muted-foreground">
          <span>{SOURCE_LABEL[item.source] ?? item.source}</span>
          {(item.topics?.sectors ?? []).slice(0, 2).map((sector) => (
            <span key={`${item.id}-${sector.name}`}>· {sector.name}</span>
          ))}
        </span>
      </span>
    </>
  );
  const className =
    "group flex items-start gap-2 rounded-md px-1 py-1 transition-colors hover:bg-muted/60";

  if (item.url) {
    return (
      <a
        href={item.url}
        target="_blank"
        rel="noopener noreferrer"
        title="打开原文"
        aria-label={`${item.title}（新窗口打开原文）`}
        className={className}
      >
        {body}
        <ExternalLink
          className="mt-0.5 size-3 shrink-0 text-muted-foreground group-hover:text-foreground"
          aria-hidden
        />
      </a>
    );
  }
  return (
    <Link to="/market/news" title="查看资讯" className={className}>
      {body}
    </Link>
  );
}

/** 行情页资讯入口：最近几条电报，有原文的整条打开原文。 */
export function NewsMiniCard() {
  const news = useNews("", MINI_ROWS);
  if (news.isError) return <ErrorState message={news.error?.message} onRetry={() => void news.refetch()} />;
  const items = news.data?.fact?.news ?? [];

  return (
    <Card size="auto">
      <CardHeaderRow>
        <CardTitle className="text-sm">资讯</CardTitle>
        <Link
          to="/market/news"
          className="text-[11px] text-muted-foreground hover:text-foreground"
        >
          电报流 ↗
        </Link>
      </CardHeaderRow>
      <CardContent scroll={false} className="space-y-1">
        {news.isLoading ? (
          Array.from({ length: MINI_ROWS }).map((_, index) => (
            <Skeleton key={index} className="h-7 w-full" />
          ))
        ) : items.length === 0 ? (
          <EmptyState message="还没有资讯" />
        ) : (
          items.map((item) => <MiniNewsRow key={item.id} item={item} />)
        )}
      </CardContent>
    </Card>
  );
}
