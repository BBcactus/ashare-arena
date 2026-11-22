import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ArrowLeft, ChevronLeft, ChevronRight, Search, X } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Pagination } from "@/components/ui/pagination";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import type { NewsItem } from "@/lib/types";
import { useNewsList, useNewsStats } from "@/lib/queries";
import { formatDate, formatTime } from "@/lib/format";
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

const TOPIC_LIMIT = 15;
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

/** 上海时区的今天（YYYY-MM-DD），避免用浏览器本地时区跨天错位。 */
function todayCN(): string {
  return new Date().toLocaleDateString("en-CA", { timeZone: "Asia/Shanghai" });
}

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
 * 资讯页（电报流）：左侧「天 + 小时」分段的资讯流，右侧题材榜 + 按天入口。
 *
 * 搜索 / 日期范围 / 指定某天 / 分页都走后端（`q`、`days`、`date`、`page`），
 * `page` 在筛选变化时回 1；题材榜仍是当前页内的客户端过滤（「当前页再看某题材」）。
 */
export function NewsPage() {
  const [params, setParams] = useSearchParams();
  const [topic, setTopic] = useState<string | null>(null);

  const rawSource = (params.get("source") ?? "").trim();
  const source = SOURCES.some((item) => item.value === rawSource)
    ? rawSource
    : "";
  const q = (params.get("q") ?? "").trim();
  const rawDays = Number(params.get("days") ?? 0);
  const days = DAY_RANGES.some((item) => item.value === rawDays) ? rawDays : 0;
  const rawDate = (params.get("date") ?? "").trim();
  const date = /^\d{4}-\d{2}-\d{2}$/.test(rawDate) ? rawDate : "";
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

  const news = useNewsList({ q, source, days, date, page, pageSize: PAGE_SIZE });
  const stats = useNewsStats({ q, source, days, date });

  const fact = news.data?.fact ?? null;
  const statsFact = stats.data?.fact ?? null;
  const items = fact?.news ?? [];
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
    setTopic(null);
  };
  const selectDays = (next: number) => {
    updateParams({ days: next ? String(next) : null, date: null });
  };
  const selectDate = (next: string) => {
    updateParams({ date: next || null });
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
  const today = todayCN();
  const dateBase = date || today;
  const emptyMessage = q
    ? `没有匹配「${q}」的资讯`
    : topic
      ? "该题材下暂无资讯"
      : date
        ? "该日暂无资讯"
        : "采集还没写入，稍后再取";

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
          <div className="space-y-1">
            <CardTitle className="flex items-center gap-2">
              资讯
              <Badge variant="secondary" className="num">
                共 {totalCount} 条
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
        <CardContent className="space-y-3">
          <div className="relative max-w-sm">
            <Search className="pointer-events-none absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="搜索标题 / 正文"
              aria-label="搜索资讯"
              className="h-8 pl-8 pr-8 text-sm"
            />
            {search ? (
              <Button
                variant="ghost"
                size="icon"
                className="absolute right-1 top-1/2 size-6 -translate-y-1/2"
                onClick={() => setSearch("")}
                aria-label="清空搜索"
              >
                <X className="size-3.5" />
              </Button>
            ) : null}
          </div>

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
                  disabled={Boolean(date)}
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
                <b className="num text-foreground">{statsFact.total}</b> 条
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
                    <span className="num">{count}</span>
                  </Button>
                );
              })}
            </div>
          ) : null}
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
            <div className="flex flex-col items-center gap-2 py-16 text-xs text-muted-foreground">
              <span>{emptyMessage}</span>
              {q || topic || date ? (
                <Button
                  variant="link"
                  size="sm"
                  className="h-auto p-0 text-xs"
                  onClick={() => {
                    setTopic(null);
                    if (q) setSearch("");
                    if (date) selectDate("");
                  }}
                >
                  清除筛选
                </Button>
              ) : null}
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
          {pagination ? (
            <Pagination
              pagination={pagination}
              onChange={goPage}
              unit="条"
              className="px-4 py-2"
            />
          ) : null}
        </Card>

        <div className="order-1 h-fit space-y-4 lg:order-2 lg:sticky lg:top-[72px] lg:self-start">
          <Card>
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
                      <span className="max-w-[180px] truncate">
                        {item.name}
                      </span>
                      <span className="num shrink-0 text-[11px] text-muted-foreground">
                        {item.count}
                      </span>
                    </Button>
                  ))}
                </div>
              )}
            </CardContent>
          </Card>

          <Card>
            <CardHeader className="flex flex-row items-center justify-between space-y-0 pb-2">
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
            </CardHeader>
            <CardContent>
              {byDay.length === 0 ? (
                <p className="py-6 text-center text-xs text-muted-foreground">
                  —
                </p>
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
                        <span className="num">{row.date.slice(5)}</span>
                        <span className="num text-[11px] text-muted-foreground">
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
