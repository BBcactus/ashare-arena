import { useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import type { NewsItem } from "@/lib/types";
import { useNews } from "@/lib/queries";
import { formatDate, formatTime } from "@/lib/format";
import { cn } from "@/lib/utils";

const SOURCES = [
  { value: "", label: "全部" },
  { value: "cls", label: "财联社" },
  { value: "wscn", label: "见闻" },
  { value: "ths", label: "同花顺" },
] as const;

const SOURCE_META: Record<string, { label: string; tone: string }> = {
  cls: { label: "财联社", tone: "border-transparent bg-up/10 text-up" },
  wscn: { label: "见闻", tone: "border-transparent bg-primary/10 text-primary" },
  ths: { label: "同花顺", tone: "border-transparent bg-secondary text-secondary-foreground" },
};

const TOPIC_LIMIT = 15;

interface NewsGroup {
  key: string;
  day: string;
  hour: string;
  items: NewsItem[];
}

/** 按「天 + 小时」分段；后端已按时间倒序，这里再排一次保证同段连续。 */
function groupByHour(items: NewsItem[]): NewsGroup[] {
  const groups: NewsGroup[] = [];
  for (const item of [...items].sort((a, b) =>
    a.published_at < b.published_at ? 1 : -1
  )) {
    const day = item.published_at.slice(5, 10);
    const hour = item.published_at.slice(11, 13);
    const key = `${day} ${hour}`;
    const last = groups[groups.length - 1];
    if (last && last.key === key) {
      last.items.push(item);
    } else {
      groups.push({ key, day, hour, items: [item] });
    }
  }
  return groups;
}

/** 正文常以「【标题】」开头，去掉避免与标题重复。 */
function contentSummary(item: NewsItem): string {
  const raw = (item.content ?? "").trim();
  if (!raw || raw === item.title) return "";
  const stripped = raw.replace(/^【[^】]{0,80}】/, "").trim();
  return stripped === item.title ? "" : stripped;
}

/** 前端聚合当前结果里的题材出现次数（后端没有 topics 聚合接口）。 */
function aggregateTopics(items: NewsItem[]): { name: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const item of items) {
    for (const sector of item.topics?.sectors ?? []) {
      const name = sector.name?.trim();
      if (!name) continue;
      counts.set(name, (counts.get(name) ?? 0) + 1);
    }
  }
  return [...counts.entries()]
    .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh"))
    .slice(0, TOPIC_LIMIT)
    .map(([name, count]) => ({ name, count }));
}

/** A/S 是财联社的重要度口径；wscn 的 score、ths 的颜色不套用这套语义。 */
function isImportant(item: NewsItem): boolean {
  return (
    item.source === "cls" &&
    (item.topics?.level === "A" || item.topics?.level === "S")
  );
}

function NewsRow({
  item,
  topic,
  onSelectTopic,
}: {
  item: NewsItem;
  topic: string | null;
  onSelectTopic: (name: string) => void;
}) {
  const meta = SOURCE_META[item.source] ?? {
    label: item.source || "其他",
    tone: "border-transparent bg-muted text-muted-foreground",
  };
  const summary = contentSummary(item);
  const stocks = item.topics?.stocks ?? [];
  const sectors = item.topics?.sectors ?? [];

  return (
    <div className="flex gap-3 border-b px-4 py-3 last:border-b-0">
      <span className="num w-10 shrink-0 pt-0.5 text-xs text-muted-foreground">
        {formatTime(item.published_at)}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge className={cn("h-5 px-1.5 text-[10px] font-medium", meta.tone)}>
            {meta.label}
          </Badge>
          {isImportant(item) ? (
            <Badge
              variant="outline"
              className="h-5 border-up/40 px-1.5 text-[10px] text-up"
            >
              {item.topics?.level}
            </Badge>
          ) : null}
        </div>
        <h3 className="mt-1 text-sm font-semibold leading-snug">{item.title}</h3>
        {summary ? (
          <p className="mt-1 line-clamp-3 text-xs leading-relaxed text-muted-foreground">
            {summary}
          </p>
        ) : null}
        {sectors.length > 0 || stocks.length > 0 ? (
          <div className="mt-1.5 flex flex-wrap items-center gap-1">
            {sectors.slice(0, 5).map((sector) => (
              <SectorChip
                key={`${item.id}-${sector.name}`}
                name={sector.name}
                active={topic === sector.name}
                onSelect={onSelectTopic}
              />
            ))}
            {stocks.slice(0, 4).map((stock) => (
              <Button
                key={`${item.id}-${stock.code}`}
                asChild
                variant="ghost"
                size="sm"
                className="h-6 gap-1 px-1.5 text-[11px] font-normal text-primary"
              >
                <Link
                  to={`/market/stock/${stock.code}`}
                  title={`${stock.code} ${stock.name ?? ""}`}
                >
                  {stock.name || stock.code}
                </Link>
              </Button>
            ))}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** 题材 chip 需要和右栏选中态联动，单独抽出来接收外部状态。 */
function SectorChip({
  name,
  active,
  onSelect,
}: {
  name: string;
  active: boolean;
  onSelect: (name: string) => void;
}) {
  return (
    <Button
      variant="ghost"
      size="sm"
      onClick={() => onSelect(name)}
      className={cn(
        "h-6 px-1.5 text-[11px] font-normal",
        active ? "bg-primary/10 text-primary" : "bg-muted/60 text-muted-foreground"
      )}
    >
      {name}
    </Button>
  );
}

/**
 * 资讯页（电报流）：左侧「天 + 小时」分段的资讯流，右侧 sticky 题材榜。
 * 后端只有 limit/source 两个参数，日期翻页、搜索、重要度筛选不在前端硬凑；
 * 题材榜是当前结果里的 sectors 计数，点击做客户端过滤。
 */
export function NewsPage() {
  const [params, setParams] = useSearchParams();
  const rawSource = params.get("source") ?? "";
  const source = SOURCES.some((item) => item.value === rawSource)
    ? rawSource
    : "";
  const [topic, setTopic] = useState<string | null>(null);

  const news = useNews(source);
  const items = news.data?.fact?.news ?? [];
  const topics = useMemo(() => aggregateTopics(items), [items]);
  const filtered = useMemo(
    () =>
      topic
        ? items.filter((item) =>
            (item.topics?.sectors ?? []).some(
              (sector) => sector.name === topic
            )
          )
        : items,
    [items, topic]
  );
  const visibleGroups = useMemo(() => groupByHour(filtered), [filtered]);

  const selectSource = (next: string) => {
    const merged = new URLSearchParams(params);
    if (next) merged.set("source", next);
    else merged.delete("source");
    setParams(merged, { replace: true });
    setTopic(null);
  };
  const sourceLabel =
    SOURCES.find((item) => item.value === source)?.label ?? "全部";
  const asOf = news.data?.as_of;

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
          <div className="space-y-1">
            <CardTitle className="flex items-center gap-2">
              资讯
              <Badge variant="secondary" className="num">
                {items.length} 条
              </Badge>
            </CardTitle>
            <div className="text-xs text-muted-foreground">
              {sourceLabel}
              {asOf ? ` · ${formatDate(asOf)} ${formatTime(asOf)} 更新` : ""}
            </div>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
        <CardContent>
          <div className="flex flex-wrap items-center gap-1.5">
            {SOURCES.map((item) => (
              <Button
                key={item.value}
                size="sm"
                variant={source === item.value ? "default" : "outline"}
                className="h-7 px-3 text-xs"
                onClick={() => selectSource(item.value)}
              >
                {item.label}
              </Button>
            ))}
          </div>
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_240px]">
        <Card className="order-2 lg:order-1">
          {news.isLoading ? (
            <div className="space-y-3 p-4">
              {Array.from({ length: 6 }).map((_, index) => (
                <Skeleton key={index} className="h-16 w-full" />
              ))}
            </div>
          ) : news.isError ? (
            <div className="flex flex-col items-center gap-2 py-16 text-xs text-muted-foreground">
              <span>
                {news.error instanceof Error ? news.error.message : "资讯没取到"}
              </span>
              <Button
                variant="outline"
                size="sm"
                onClick={() => void news.refetch()}
              >
                重试
              </Button>
            </div>
          ) : visibleGroups.length === 0 ? (
            <div className="py-16 text-center text-xs text-muted-foreground">
              {topic ? (
                <span className="inline-flex items-center gap-2">
                  该题材下暂无资讯
                  <Button
                    variant="link"
                    size="sm"
                    className="h-auto p-0 text-xs"
                    onClick={() => setTopic(null)}
                  >
                    清除筛选
                  </Button>
                </span>
              ) : (
                "采集还没写入，稍后再取"
              )}
            </div>
          ) : (
            <div>
              {visibleGroups.map((group) => (
                <section key={group.key}>
                  <div className="sticky top-14 z-10 flex items-baseline gap-2 border-b bg-card px-4 py-2">
                    <span className="num text-xs font-semibold">
                      {group.day}
                    </span>
                    <span className="num text-xs text-muted-foreground">
                      {Number(group.hour)} 时
                    </span>
                    <span className="text-[11px] text-muted-foreground">
                      {group.items.length} 条
                    </span>
                  </div>
                  {group.items.map((item) => (
                    <NewsRow
                      key={item.id}
                      item={item}
                      topic={topic}
                      onSelectTopic={(name) =>
                        setTopic((current) =>
                          current === name ? null : name
                        )
                      }
                    />
                  ))}
                </section>
              ))}
            </div>
          )}
        </Card>

        <Card className="order-1 h-fit lg:order-2 lg:sticky lg:top-[72px] lg:self-start">
          <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
            <CardTitle className="text-sm">题材榜</CardTitle>
            {topic ? (
              <Button
                variant="ghost"
                size="sm"
                className="h-6 px-2 text-[11px]"
                onClick={() => setTopic(null)}
              >
                清除
              </Button>
            ) : null}
          </CardHeader>
          <CardContent>
            {topics.length === 0 ? (
              <p className="py-6 text-center text-xs text-muted-foreground">
                —
              </p>
            ) : (
              <div className="flex flex-wrap gap-1.5 lg:flex-col lg:gap-1">
                {topics.map((item) => (
                  <Button
                    key={item.name}
                    variant="ghost"
                    size="sm"
                    onClick={() =>
                      setTopic((current) =>
                        current === item.name ? null : item.name
                      )
                    }
                    className={cn(
                      "h-7 justify-between gap-2 px-2 text-xs font-normal",
                      "lg:w-full",
                      topic === item.name && "bg-primary/10 text-primary"
                    )}
                  >
                    <span className="max-w-[180px] truncate">{item.name}</span>
                    <span className="num shrink-0 text-[11px] text-muted-foreground">
                      {item.count}
                    </span>
                  </Button>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
