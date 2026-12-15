import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ChevronLeft, ChevronRight, ExternalLink } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { SearchInput } from "@/components/ui/search-input";
import { Pagination } from "@/components/ui/pagination";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import type { NewsItem } from "@/lib/types";
import { useNewsList, useNewsStats } from "@/lib/queries";
import { formatDate, formatTime } from "@/lib/format";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import {
  beijingToday,
  formatBeijingDate,
  formatBeijingHour,
  formatBeijingMonthDay,
} from "@/lib/time";
import { cn } from "@/lib/utils";

const SOURCES = [
  { value: "", label: "全部" },
  { value: "cls", label: "财联社" },
  { value: "wscn", label: "见闻" },
  { value: "ths", label: "同花顺" },
] as const;

/** 统计条的分源顺序（不含「全部」）。 */
const STAT_SOURCES = SOURCES.filter((item) => item.value);

const SOURCE_META: Record<string, { label: string; tone: string }> = {
  cls: { label: "财联社", tone: "border-transparent bg-up/10 text-up" },
  wscn: { label: "见闻", tone: "border-transparent bg-primary/10 text-primary" },
  ths: { label: "同花顺", tone: "border-transparent bg-secondary text-secondary-foreground" },
};

const DAY_RANGES = [
  { value: 0, label: "全部" },
  { value: 7, label: "近7天" },
  { value: 30, label: "近30天" },
] as const;

const PAGE_SIZE = 20;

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
    const day = formatBeijingMonthDay(item.published_at);
    const hour = formatBeijingHour(item.published_at);
    const key = `${formatBeijingDate(item.published_at)} ${hour}`;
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

/** A/S 是财联社的重要度口径；wscn 的 score、ths 的颜色不套用这套语义。 */
function isImportant(item: NewsItem): boolean {
  return (
    item.source === "cls" &&
    (item.topics?.level === "A" || item.topics?.level === "S")
  );
}

/** 平台分级只渲染 P0/P1；P2 是绝大多数资讯的默认档，渲染出来只是噪音。 */
const NEWS_SEVERITY: Record<number, { label: string; title: string; tone: string }> = {
  0: {
    label: "P0",
    title: "P0 重大资讯（平台分级）",
    tone: "border-transparent bg-destructive/10 text-destructive",
  },
  1: {
    label: "P1",
    title: "P1 重要资讯（平台分级）",
    tone: "border-transparent bg-amber-500/10 text-amber-600",
  },
};

/** 在本地正午做日期加减，避开时区/夏令时导致的前后一天错位。 */
function shiftDay(iso: string, delta: number): string {
  const [year, month, day] = iso.split("-").map(Number);
  const base = new Date(year, month - 1, day, 12, 0, 0);
  base.setDate(base.getDate() + delta);
  const yyyy = base.getFullYear();
  const mm = String(base.getMonth() + 1).padStart(2, "0");
  const dd = String(base.getDate()).padStart(2, "0");
  return `${yyyy}-${mm}-${dd}`;
}

function NewsRow({
  item,
  topic,
  onSelectTopic,
}: {
  item: NewsItem;
  topic: string;
  onSelectTopic: (name: string) => void;
}) {
  const meta = SOURCE_META[item.source] ?? {
    label: item.source || "其他",
    tone: "border-transparent bg-muted text-muted-foreground",
  };
  const summary = contentSummary(item);
  const stocks = item.topics?.stocks ?? [];
  const sectors = item.topics?.sectors ?? [];
  const severity = item.severity == null ? null : NEWS_SEVERITY[item.severity];

  return (
    <div className="flex gap-3 border-b px-4 py-3 last:border-b-0">
      <span className="tabular-nums w-10 shrink-0 pt-0.5 text-xs text-muted-foreground">
        {formatTime(item.published_at)}
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge className={cn("h-5 px-1.5 text-[10px] font-medium", meta.tone)}>
            {meta.label}
          </Badge>
          {severity ? (
            <Badge
              className={cn("h-5 px-1.5 text-[10px] font-medium", severity.tone)}
              title={severity.title}
            >
              {severity.label}
            </Badge>
          ) : null}
          {isImportant(item) ? (
            <Badge
              variant="outline"
              className="h-5 border-up/40 px-1.5 text-[10px] text-up"
            >
              {item.topics?.level}
            </Badge>
          ) : null}
        </div>
        <h3 className="mt-1 text-sm font-semibold leading-snug">
          {item.url ? (
            <a
              href={item.url}
              target="_blank"
              rel="noopener noreferrer"
              title="打开原文"
              aria-label={`${item.title}（新窗口打开原文）`}
              className="inline-flex items-baseline gap-1 hover:text-primary hover:underline"
            >
              {item.title}
              <ExternalLink className="size-3 shrink-0 text-muted-foreground" aria-hidden />
            </a>
          ) : (
            item.title
          )}
        </h3>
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
 * 资讯页（电报流）：左侧「天 + 小时」分段的资讯流，右侧题材榜 + 按天入口。
 *
 * 搜索 / 来源 / 题材 / 日期范围 / 指定某天 / 分页都走后端（`q`、`source`、`topic`、
 * `days`、`date`、`page`），`page` 在筛选变化时回 1。URL 上没有 `days` / `date`
 * 时默认看当天；点过范围或日期后以 URL 为准（「全部」写 `days=0`，不靠删参数）。
 * 统计条的 total / by_source 是全量口径，题材榜随 `source` 变化。
 */
export function NewsPage() {
  const [params, setParams] = useSearchParams();
  const today = beijingToday();

  const rawSource = (params.get("source") ?? "").trim();
  const source = SOURCES.some((item) => item.value === rawSource)
    ? rawSource
    : "";
  const q = (params.get("q") ?? "").trim();
  const topic = (params.get("topic") ?? "").trim();
  // URL 上既没有 `days` 也没有 `date` 是「入口默认」：定位到当天。
  // 点过范围/日期后 URL 一定带显式参数，不再套这个默认（否则「全部」会和入口撞在一起）。
  const hasDays = params.has("days");
  const rawDays = Number(params.get("days") ?? 0);
  const days = DAY_RANGES.some((item) => item.value === rawDays) ? rawDays : 0;
  const rawDate = (params.get("date") ?? "").trim();
  const dateParam = /^\d{4}-\d{2}-\d{2}$/.test(rawDate) ? rawDate : "";
  const date = dateParam || (hasDays ? "" : today);
  const rawPage = Number(params.get("page") ?? 1);
  const page = Number.isFinite(rawPage) && rawPage >= 1 ? Math.floor(rawPage) : 1;

  const updateParams = useCallback(
    (
      patch: Record<string, string | null>,
      opts: { resetPage?: boolean } = {}
    ) => {
      const { resetPage = true } = opts;
      setParams(
        (prev) => {
          const merged = new URLSearchParams(prev);
          for (const [key, value] of Object.entries(patch)) {
            if (value === null || value === "") merged.delete(key);
            else merged.set(key, value);
          }
          if (resetPage) merged.delete("page");
          return merged;
        },
        { replace: true }
      );
    },
    [setParams]
  );

  // 搜索框：本地即时输入，防抖 300ms 后写 URL；清空即删 `q`。
  const [search, setSearch] = useState(q);
  useEffect(() => {
    if (search.trim() === q) return;
    const timer = setTimeout(() => updateParams({ q: search.trim() }), 300);
    return () => clearTimeout(timer);
  }, [search, q, updateParams]);
  // 外部改 `q`（浏览器前进/后退）时回填输入框，避免显示旧值。
  useEffect(() => {
    setSearch((prev) => (prev.trim() === q ? prev : q));
  }, [q]);

  const news = useNewsList({
    q,
    source,
    topic,
    days,
    date,
    page,
    pageSize: PAGE_SIZE,
  });
  // 统计条的 total / by_source 由后端保持全量口径；`source` 只收窄题材榜
  const stats = useNewsStats({ q, source, days, date });

  const fact = news.data?.fact ?? null;
  const statsFact = stats.data?.fact ?? null;
  const items = fact?.news ?? [];
  const topics = statsFact?.by_topic ?? [];
  const visibleGroups = useMemo(() => groupByHour(items), [items]);
  const byDay = statsFact?.by_day ?? [];

  const pagination = fact
    ? {
        page: fact.page ?? page,
        page_size: fact.page_size ?? PAGE_SIZE,
        total: fact.total ?? items.length,
        total_pages: fact.total_pages ?? 1,
      }
    : undefined;

  const selectSource = (next: string) => {
    updateParams({ source: next || null });
  };
  const selectTopic = (next: string) => {
    updateParams({ topic: next || null });
  };
  const selectDays = (next: number) => {
    // 总是显式写 days：「全部」也写 days=0，才能和「入口默认当天」区分开
    updateParams({ days: String(next), date: null });
  };
  const selectDate = (next: string) => {
    // 清空日期时落到显式的「全部」，否则会退回入口默认的今天
    updateParams({ date: next || null, days: next ? null : "0" });
  };
  const goPage = (next: number) => {
    updateParams(
      { page: next <= 1 ? null : String(next) },
      { resetPage: false }
    );
  };

  const sourceLabel =
    SOURCES.find((item) => item.value === source)?.label ?? "全部";
  const asOf = news.data?.as_of;
  const totalCount = statsFact?.total ?? fact?.total ?? items.length;
  const dateBase = date || today;
  const emptyMessage = q
    ? `没有匹配「${q}」的资讯`
    : topic
      ? "该题材下暂无资讯"
      : date
        ? "该日暂无资讯"
        : "采集还没写入，稍后再取";
  // 只清「搜索 / 题材 / 日期」，不动来源与每页条数：那些是用户的浏览上下文。
  const clearFilters = () => {
    selectTopic("");
    if (q) setSearch("");
    if (date) selectDate("");
  };
  const hasFilters = Boolean(q || topic || date);

  return (
    <div className="space-y-4">
      <PageHeader
        title="资讯"
        back={{ to: "/market" }}
        badges={
          <Badge variant="secondary" className="tabular-nums">
            共 {totalCount} 条
          </Badge>
        }
      />
      <MarketNav />
      <Card>
        <CardHeaderRow>
          <div className="space-y-1">
            <div className="text-xs text-muted-foreground">
              {sourceLabel}
              {asOf ? ` · ${formatDate(asOf)} ${formatTime(asOf)} 更新` : ""}
            </div>
          </div>

        </CardHeaderRow>
        <CardContent className="space-y-3">
          <SearchInput
            className="w-full max-w-sm"
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            placeholder="搜索标题 / 正文"
            aria-label="搜索资讯"
            onClear={() => setSearch("")}
          />

          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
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

            <Separator
              orientation="vertical"
              className="hidden h-5 sm:block"
            />

            <div className="flex flex-wrap items-center gap-1.5">
              {DAY_RANGES.map((item) => (
                <Button
                  key={item.value}
                  size="sm"
                  variant={
                    !date && days === item.value ? "default" : "outline"
                  }
                  className="h-7 px-3 text-xs"
                  disabled={Boolean(dateParam)}
                  onClick={() => selectDays(item.value)}
                >
                  {item.label}
                </Button>
              ))}
            </div>

            <div className="flex items-center gap-1">
              <Button
                variant="outline"
                size="icon"
                className="size-7"
                onClick={() => selectDate(shiftDay(dateBase, -1))}
                aria-label="前一天"
              >
                <ChevronLeft className="size-4" />
              </Button>
              <Input
                type="date"
                value={date}
                max={today}
                onChange={(event) => selectDate(event.target.value)}
                aria-label="指定日期"
                className="h-7 w-36 text-xs"
              />
              <Button
                variant="outline"
                size="icon"
                className="size-7"
                onClick={() => selectDate(shiftDay(dateBase, 1))}
                disabled={dateBase >= today}
                aria-label="后一天"
              >
                <ChevronRight className="size-4" />
              </Button>
              {date ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  onClick={() => selectDate("")}
                >
                  不限
                </Button>
              ) : null}
            </div>
          </div>

          {statsFact ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
              <span>
                共{" "}
                <b className="tabular-nums text-foreground">{statsFact.total}</b> 条
              </span>
              {STAT_SOURCES.map((item) => {
                const count = statsFact.by_source[item.value] ?? 0;
                const active = source === item.value;
                return (
                  <Button
                    key={item.value}
                    variant="link"
                    size="sm"
                    className={cn(
                      "h-auto gap-1 p-0 text-xs font-normal",
                      active
                        ? "text-primary"
                        : "text-muted-foreground hover:text-foreground"
                    )}
                    onClick={() => selectSource(active ? "" : item.value)}
                  >
                    {item.label}
                    <span className="tabular-nums">{count}</span>
                  </Button>
                );
              })}
            </div>
          ) : null}
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_240px]">
        <Card className="order-1 lg:order-1">
          {news.isLoading ? (
            <div className="space-y-3 p-4">
              {Array.from({ length: 6 }).map((_, index) => (
                <Skeleton key={index} className="h-16 w-full" />
              ))}
            </div>
          ) : news.isError && visibleGroups.length === 0 ? (
            <div className="p-4">
              <ErrorState
                message={
                  marketLoadErrorMessage("news")
                }
                onRetry={() => void news.refetch()}
              />
            </div>
          ) : visibleGroups.length === 0 ? (
            <div className="p-4">
              <EmptyState
                message={emptyMessage}
                // 不带筛选的「采集还没写入」不该出现「清除筛选」这个假出口。
                onClear={hasFilters ? clearFilters : undefined}
              />
            </div>
          ) : (
            <div>
              {news.isError ? (
                <div className="px-4 pt-3">
                  <ErrorState
                    inline
                    message={`刷新失败，下面仍是上次的结果：${
                      marketLoadErrorMessage("news")
                    }`}
                    onRetry={() => void news.refetch()}
                  />
                </div>
              ) : null}
              {visibleGroups.map((group) => (
                <section key={group.key}>
                  <div className="sticky top-14 z-10 flex items-baseline gap-2 border-b bg-card px-4 py-2">
                    <span className="tabular-nums text-xs font-semibold">
                      {group.day}
                    </span>
                    <span className="tabular-nums text-xs text-muted-foreground">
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
                        selectTopic(topic === name ? "" : name)
                      }
                    />
                  ))}
                </section>
              ))}
            </div>
          )}
          {pagination ? (
            <Pagination
              pagination={pagination}
              onChange={goPage}
              unit="条"
              className="px-4 py-2"
            />
          ) : null}
        </Card>

        <div className="order-2 h-fit space-y-4 lg:order-2 lg:sticky lg:top-[72px] lg:self-start">
          <Card>
            <CardHeaderRow>
              <CardTitle className="text-sm">题材榜</CardTitle>
              {topic ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  onClick={() => selectTopic("")}
                >
                  清除
                </Button>
              ) : null}
            </CardHeaderRow>
            <CardContent>
              {topics.length === 0 ? (
                <EmptyState message="还没有记录" />
              ) : (
                <div className="flex flex-wrap gap-1.5 lg:flex-col lg:gap-1">
                  {topics.map((item) => (
                    <Button
                      key={item.name}
                      variant="ghost"
                      size="sm"
                      onClick={() =>
                        selectTopic(topic === item.name ? "" : item.name)
                      }
                      className={cn(
                        "h-7 justify-between gap-2 px-2 text-xs font-normal",
                        "lg:w-full",
                        topic === item.name && "bg-primary/10 text-primary"
                      )}
                    >
                      <span className="max-w-[180px] truncate">
                        {item.name}
                      </span>
                      <span className="tabular-nums shrink-0 text-[11px] text-muted-foreground">
                        {item.count}
                      </span>
                    </Button>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeaderRow>
              <CardTitle className="text-sm">按天</CardTitle>
              {date ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 px-2 text-[11px]"
                  onClick={() => selectDate("")}
                >
                  取消
                </Button>
              ) : null}
            </CardHeaderRow>
            <CardContent>
              {byDay.length === 0 ? (
                <EmptyState message="还没有记录" />
              ) : (
                <div className="grid max-h-40 grid-cols-3 gap-1 overflow-y-auto lg:max-h-[60vh] lg:grid-cols-1">
                  {byDay.map((row) => {
                    const active = date === row.date;
                    return (
                      <Button
                        key={row.date}
                        variant="ghost"
                        size="sm"
                        onClick={() => selectDate(active ? "" : row.date)}
                        className={cn(
                          "h-7 justify-between gap-2 px-2 text-xs font-normal",
                          active && "bg-primary/10 text-primary"
                        )}
                      >
                        <span className="tabular-nums">{row.date.slice(5)}</span>
                        <span className="tabular-nums text-[11px] text-muted-foreground">
                          {row.count}
                        </span>
                      </Button>
                    );
                  })}
                </div>
              )}
            </CardContent>
          </Card>
        </div>
      </div>
    </div>
  );
}
