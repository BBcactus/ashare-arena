import { DataTable } from "@/components/ui/data-table";
import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { MobileDataCards } from "@/components/market/mobile-data-cards";
import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { ChevronLeft, ChevronRight } from "lucide-react";

import { FactorPanel, LimitUpBoard } from "@/components/market/limit-up-board";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeaderRow,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { LadderStockItem, LadderLevelItem, PoolFact } from "@/lib/types";
import {
  useBrokenBoardPool,
  useEmotion,
  useLimitDownPool,
  useLimitUpDates,
  useLimitUpLadder,
  useSprintPool,
} from "@/lib/queries";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { beijingToday } from "@/lib/time";
import { cn } from "@/lib/utils";

type PoolKey = "zt" | "zb" | "dt" | "sprint";

const POOL_TABS: { key: PoolKey; label: string }[] = [
  { key: "zt", label: "涨停池" },
  { key: "zb", label: "炸板池" },
  { key: "dt", label: "跌停池" },
  { key: "sprint", label: "强势股" },
];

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

function PoolList({
  data,
  isLoading,
  empty,
  extraLabel,
  extraValue,
}: {
  data: PoolFact | null | undefined;
  isLoading: boolean;
  empty: string;
  extraLabel: string;
  extraValue: (row: PoolFact["stocks"][number]) => string;
}) {
  const navigate = useNavigate();
  const selectStock = (code: string) => navigate(`/market/stock/${code}`);
  if (isLoading && !data) return <TableSkeleton rows={8} />;
  const rows = data?.stocks ?? [];
  if (rows.length === 0) {
    return <EmptyState message={empty} />;
  }
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <MobileDataCards
        onSelect={selectStock}
        rows={rows.map((row) => ({
          code: row.code,
          title: row.name,
          fields: [
            { label: "代码", value: row.code },
            { label: "名称", value: row.name },
            { label: "现价", value: formatPrice(row.price) },
            {
              label: "涨跌幅",
              value: formatRatioPct(row.change_pct, 2),
              className: changeClass(row.change_pct),
            },
            { label: extraLabel, value: extraValue(row) },
            { label: "行业", value: row.sector ?? "—" },
          ],
        }))}
      />
      <div className="hidden sm:block">
        <Table className="min-w-[640px]">
          <TableHeader className="sticky top-0 z-10 bg-card">
            <TableRow>
              <TableHead className="w-16">代码</TableHead>
              <TableHead>名称</TableHead>
              <TableHead className="text-right tabular-nums">现价</TableHead>
              <TableHead className="text-right tabular-nums">涨跌幅</TableHead>
              <TableHead className="text-right tabular-nums">
                {extraLabel}
              </TableHead>
              <TableHead>行业</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {rows.map((row) => (
              <TableRow
                key={row.code}
                className="cursor-pointer"
                onClick={() => selectStock(row.code)}
              >
                <TableCell className="tabular-nums text-xs text-muted-foreground">
                  {row.code}
                </TableCell>
                <TableCell className="text-xs font-medium">
                  {row.name}
                </TableCell>
                <TableCell className="tabular-nums text-right text-xs">
                  {formatPrice(row.price)}
                </TableCell>
                <TableCell
                  className={cn(
                    "tabular-nums text-right text-xs",
                    changeClass(row.change_pct),
                  )}
                >
                  {formatRatioPct(row.change_pct, 2)}
                </TableCell>
                <TableCell className="tabular-nums text-right text-xs">
                  {extraValue(row)}
                </TableCell>
                <TableCell className="max-w-[140px] truncate text-xs text-muted-foreground">
                  {row.sector ?? "—"}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </div>
    </div>
  );
}

/**
 * 涨停独立页（参照 Ladder 页）：
 * 头部情绪 pill + 日期切换 → 池子切换 → 左「连板天梯卡片流」+ 右「涨停因素面板」；其他池子走紧凑列表。
 * 日期走 URL `?date=`（空 = 最新交易日），可选区间由 `/market/limit-up/dates` 给出。
 */
export function LimitUpPage() {
  const [pool, setPool] = useState<PoolKey>(() => {
    const p = new URLSearchParams(window.location.search).get("pool");
    return p === "zb" || p === "dt" || p === "sprint" ? p : "zt";
  });
  const [view, setView] = useState<"ladder" | "list">("ladder");
  const [selected, setSelected] = useState<LadderStockItem | null>(null);
  const [searchParams, setSearchParams] = useSearchParams();

  const dateParam = searchParams.get("date") ?? "";

  function selectDate(next: string) {
    const params = new URLSearchParams(searchParams);
    if (next) params.set("date", next);
    else params.delete("date");
    setSearchParams(params, { replace: true });
  }

  const ladder = useLimitUpLadder(dateParam || undefined);
  const emotion = useEmotion(dateParam || undefined);
  const broken = useBrokenBoardPool(dateParam || undefined);
  const limitDown = useLimitDownPool(dateParam || undefined);
  const sprint = useSprintPool();

  const fact = ladder.data?.fact ?? null;
  const emotionFact = emotion.data?.fact ?? null;

  const datesQuery = useLimitUpDates();
  // 倒序：dates[0] 最新、末位最早。当日 emotion_daily 可能还没落库（盘中），
  // 所以切换器的当前值优先取接口返回的 trade_date，别让控件和页面上的日期对不上。
  const dates = datesQuery.data?.fact?.dates ?? [];
  const storedLatest = dates[0] ?? "";
  const earliest = dates[dates.length - 1] ?? "";
  const activeDate =
    dateParam || fact?.trade_date || storedLatest || beijingToday();
  const upperDate =
    fact?.trade_date && fact.trade_date > storedLatest
      ? fact.trade_date
      : storedLatest;
  const dateIndex = dates.indexOf(activeDate);
  const prevDate =
    dateIndex >= 0 ? (dates[dateIndex + 1] ?? "") : shiftDay(activeDate, -1);
  const nextDate =
    dateIndex >= 0 ? (dates[dateIndex - 1] ?? "") : shiftDay(activeDate, 1);
  const canPrev = Boolean(prevDate) && (!earliest || prevDate >= earliest);
  const canNext = Boolean(nextDate) && (!upperDate || nextDate <= upperDate);

  // 切日期时清空选中，交给下面的 effect 重新挑新一天的最高板
  useEffect(() => {
    setSelected(null);
  }, [dateParam]);

  // 默认选中梯队最高板的第一只，右侧因素面板不留空白
  useEffect(() => {
    if (selected) return;
    const first = fact?.ladder?.[0]?.stocks?.[0];
    if (first?.code) setSelected(first as unknown as LadderStockItem);
  }, [fact?.ladder, selected]);
  if (ladder.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={ladder.error?.message}
          onRetry={() => void ladder.refetch()}
        />
      </div>
    );
  if (emotion.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={emotion.error?.message}
          onRetry={() => void emotion.refetch()}
        />
      </div>
    );
  if (broken.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={broken.error?.message}
          onRetry={() => void broken.refetch()}
        />
      </div>
    );
  if (limitDown.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={limitDown.error?.message}
          onRetry={() => void limitDown.refetch()}
        />
      </div>
    );
  if (sprint.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={sprint.error?.message}
          onRetry={() => void sprint.refetch()}
        />
      </div>
    );
  if (datesQuery.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="涨停全景" back={{ to: "/market" }} />
        <ErrorState
          message={datesQuery.error?.message}
          onRetry={() => void datesQuery.refetch()}
        />
      </div>
    );
  const counts: Record<PoolKey, number | null> = {
    zt: emotionFact?.zt_count ?? fact?.count ?? null,
    zb: emotionFact?.zb_count ?? null,
    dt: emotionFact?.dt_count ?? null,
    // 强势股是盘中实时，看历史日时不给数字，免得和历史口径混在一起
    sprint: dateParam ? null : (sprint.data?.fact?.count ?? null),
  };
  // 历史日一律定格（收盘后即最终）；最新日仍以后端口径为准。无数据的日子不算定格。
  const isFinal =
    Boolean(fact?.is_final) ||
    Boolean(fact && dateParam && upperDate && dateParam < upperDate);
  const noData = Boolean(dateParam) && !ladder.isLoading && !fact;

  return (
    <div className="space-y-4">
      <PageHeader
        title="涨停全景"
        back={{ to: "/market" }}
        badges={isFinal ? <Badge variant="secondary">已定格</Badge> : null}
      />
      <MarketNav />
      <Card>
        <CardHeaderRow>
          <div className="min-w-0 space-y-2">
            <CardDescription>
              {fact?.trade_date ?? "-"} · 涨停 {counts.zt ?? "-"} 家 · 炸板{" "}
              {counts.zb ?? "-"} · 跌停 {counts.dt ?? "-"} · 最高{" "}
              {fact?.max_days ?? "-"} 板
              {emotionFact ? ` · 情绪 ${emotionFact.sentiment}` : ""}
            </CardDescription>
            <div className="flex flex-wrap items-center gap-1">
              <Button
                variant="outline"
                size="icon"
                className="size-7"
                aria-label="前一交易日"
                disabled={!canPrev}
                onClick={() => selectDate(prevDate)}
              >
                <ChevronLeft className="size-4" />
              </Button>
              <Input
                type="date"
                className="h-7 w-36 text-xs"
                aria-label="交易日"
                value={activeDate}
                min={earliest || undefined}
                max={upperDate || undefined}
                onChange={(event) => selectDate(event.target.value)}
              />
              <Button
                variant="outline"
                size="icon"
                className="size-7"
                aria-label="后一交易日"
                disabled={!canNext}
                onClick={() => selectDate(nextDate)}
              >
                <ChevronRight className="size-4" />
              </Button>
              {dateParam ? (
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 text-xs"
                  onClick={() => selectDate("")}
                >
                  最新
                </Button>
              ) : null}
              {datesQuery.isSuccess && dates.length <= 1 ? (
                <span className="text-[10px] text-muted-foreground">
                  暂无更早数据
                </span>
              ) : null}
            </div>
          </div>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-1.5">
            {pool === "zt" ? (
              <div className="ml-auto flex gap-1">
                {(
                  [
                    ["ladder", "天梯"],
                    ["list", "列表"],
                  ] as const
                ).map(([value, label]) => (
                  <Button
                    key={value}
                    size="sm"
                    variant={view === value ? "secondary" : "ghost"}
                    aria-pressed={view === value}
                    onClick={() => setView(value)}
                  >
                    {label}
                  </Button>
                ))}
              </div>
            ) : null}
            {POOL_TABS.map((tab) => (
              <Button
                key={tab.key}
                size="sm"
                variant={pool === tab.key ? "default" : "outline"}
                className="h-7 px-3 text-xs"
                onClick={() => setPool(tab.key)}
              >
                {tab.label}
                {counts[tab.key] != null ? (
                  <span className="tabular-nums ml-1 opacity-70">
                    {counts[tab.key]}
                  </span>
                ) : null}
              </Button>
            ))}
          </div>

          {noData ? (
            <p className="rounded-md border border-dashed px-3 py-2 text-xs text-muted-foreground">
              {dateParam} 无数据（非交易日或未采集），可换其它交易日
            </p>
          ) : null}

          {pool === "zt" ? (
            <div className="grid min-h-[520px] gap-3 lg:grid-cols-[minmax(0,1fr)_360px]">
              {view === "ladder" ? (
                <LimitUpBoard
                  data={fact}
                  isLoading={ladder.isLoading}
                  selected={selected}
                  onSelect={setSelected}
                />
              ) : (
                <DataTable<LadderStockItem & { days: number }>
                  storageKey="ashare.limit-up.table.v1"
                  rows={(
                    (fact?.ladder ?? []) as unknown as LadderLevelItem[]
                  ).flatMap((level) =>
                    level.stocks.map((stock) => ({
                      ...stock,
                      days: level.days,
                    })),
                  )}
                  rowKey={(row) => row.code}
                  onRowClick={(row) => setSelected(row)}
                  columns={[
                    {
                      key: "code",
                      label: "代码",
                      width: 90,
                      value: (r) => r.code,
                    },
                    {
                      key: "name",
                      label: "名称",
                      width: 120,
                      value: (r) => r.name,
                    },
                    {
                      key: "days",
                      label: "连板",
                      width: 80,
                      align: "right",
                      value: (r) => r.days,
                    },
                    {
                      key: "price",
                      label: "现价",
                      align: "right",
                      value: (r) => Number(r.price),
                      render: (r) => formatPrice(r.price),
                    },
                    {
                      key: "change",
                      label: "涨跌幅",
                      align: "right",
                      value: (r) => Number(r.change_pct),
                      render: (r) => formatRatioPct(r.change_pct),
                    },
                    { key: "sector", label: "行业", value: (r) => r.sector },
                    {
                      key: "reason",
                      label: "涨停原因",
                      width: 260,
                      value: (r) => r.reason,
                    },
                  ]}
                />
              )}
              <FactorPanel stock={selected} />
            </div>
          ) : null}
          {pool === "zb" ? (
            <PoolList
              data={broken.data?.fact ?? null}
              isLoading={broken.isLoading}
              empty={dateParam ? "该日无炸板" : "今日暂无炸板"}
              extraLabel="炸板次数"
              extraValue={(row) =>
                `${row.open_times ?? row.break_count ?? 0} 次`
              }
            />
          ) : null}
          {pool === "dt" ? (
            <PoolList
              data={limitDown.data?.fact ?? null}
              isLoading={limitDown.isLoading}
              empty={dateParam ? "该日无跌停" : "今日暂无跌停"}
              extraLabel="连续跌停"
              extraValue={(row) => `${row.days ?? row.limit_days ?? 1} 天`}
            />
          ) : null}
          {pool === "sprint" ? (
            <div className="space-y-2">
              {dateParam ? (
                <p className="text-xs text-muted-foreground">
                  强势股仅展示当日实时，无历史
                </p>
              ) : null}
              <PoolList
                data={sprint.data?.fact ?? null}
                isLoading={sprint.isLoading}
                empty="今日暂无强势股"
                extraLabel="换手率"
                extraValue={(row) => formatRatioPct(row.turnover_pct, 2)}
              />
            </div>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
