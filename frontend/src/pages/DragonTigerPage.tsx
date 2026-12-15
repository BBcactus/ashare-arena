import { PageHeader } from "@/components/layout/page-header";
import { MarketNav } from "@/components/market/market-nav";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { MobileDataCards } from "@/components/market/mobile-data-cards";
import { useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeaderRow } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import { LhbSeatProfileInline } from "@/components/market/lhb-seat-profile";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { useLhbDates, useLhbDetail, useLhbProfiles, useLhbSeats } from "@/lib/queries";
import type { LhbDateRow, LhbDetailRow } from "@/lib/types";
import { changeClass, formatAmount, formatRatioPct, formatSignedAmount, toNumber } from "@/lib/format";
import { useHorizontalOverflow } from "@/lib/use-horizontal-overflow";
import { marketLoadErrorMessage } from "@/lib/market-messages";
import { cn } from "@/lib/utils";

type TabKey = "stocks" | "seats" | "profiles";
type SortKey = "net_buy" | "change_pct" | "net_ratio";
type FilterKey = "all" | "inst" | "active" | "north";

const TABS: { key: TabKey; label: string }[] = [
  { key: "stocks", label: "上榜个股" },
  { key: "seats", label: "活跃席位" },
  { key: "profiles", label: "资金画像" },
];

const FILTERS: { key: FilterKey; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "inst", label: "机构净买" },
  { key: "active", label: "游资净买" },
  { key: "north", label: "北向净买" },
];

const SORTS: { key: SortKey; label: string }[] = [
  { key: "net_buy", label: "净买额" },
  { key: "change_pct", label: "涨跌幅" },
  { key: "net_ratio", label: "净占比" },
];

const num = (value: string | null | undefined) => {
  const parsed = Number(value ?? 0);
  return Number.isFinite(parsed) ? parsed : 0;
};

function SignedAmount({ value }: { value: string | null | undefined }) {
  const amount = toNumber(value);
  // 0 是合法成交额，正常显示「0.00」；只有 null/缺失才是占位符。
  if (amount === null) {
    return <span className="tabular-nums text-muted-foreground">—</span>;
  }
  return (
    <span className={cn("tabular-nums", changeClass(amount))}>
      {formatSignedAmount(amount)}
    </span>
  );
}

function DatesBar({
  dates,
  active,
  onPick,
  currentNet,
}: {
  dates: LhbDateRow[];
  active: string | undefined;
  onPick: (date: string) => void;
  currentNet?: string | null;
}) {
  if (dates.length === 0) return null;
  return <DateChips dates={dates} active={active} onPick={onPick} currentNet={currentNet} />;
}

function DateChips({
  dates,
  active,
  onPick,
  currentNet,
}: {
  dates: LhbDateRow[];
  active: string | undefined;
  onPick: (date: string) => void;
  currentNet?: string | null;
}) {
  const overflow = useHorizontalOverflow<HTMLDivElement>();
  if (dates.length === 0) return null;
  return (
    <div className="relative">
      <div ref={overflow.ref} className="flex gap-1.5 overflow-x-auto pb-1">
        {dates.map((row) => {
          const on = row.trade_date === active;
          return (
            <button
              key={row.trade_date}
              type="button"
              onClick={() => onPick(row.trade_date)}
              className={cn(
                "flex shrink-0 flex-col items-start rounded-lg border px-2.5 py-1 text-left transition-colors",
                on ? "border-primary bg-primary/5" : "border-border hover:bg-muted/60"
              )}
            >
              <span className="tabular-nums text-[11px] font-medium">{row.trade_date.slice(5)}</span>
              <span className={cn("tabular-nums text-[10px]", changeClass(row.net_amt))}>
                {formatAmount(row.net_amt)}
              </span>
            </button>
          );
        })}
        {currentNet !== undefined ? <span className="hidden">{currentNet}</span> : null}
      </div>
      {overflow.atStart ? null : (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-y-0 left-0 w-6 bg-gradient-to-r from-background to-transparent"
        />
      )}
      {overflow.atEnd ? null : (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-y-0 right-0 w-6 bg-gradient-to-l from-background to-transparent"
        />
      )}
    </div>
  );
}

export function StocksTable({
  rows,
  isLoading,
}: {
  rows: LhbDetailRow[];
  isLoading: boolean;
}) {
  const navigate = useNavigate();
  const selectStock = (code: string) => navigate(`/market/stock/${code}`);
  if (isLoading && rows.length === 0) return <TableSkeleton rows={8} />;
  if (rows.length === 0) {
    return <EmptyState message="当日无上榜个股" />;
  }
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <p className="px-1 pb-1 text-[11px] text-muted-foreground">
        普通含活跃席位（游资），四列不可相加
      </p>
      <MobileDataCards
        onSelect={selectStock}
        rows={rows.map((row) => ({
          id: `${row.code}-${row.trade_id ?? row.trade_date}`,
          code: row.code,
          title: <>{row.name}{row.is_primary === false ? <Badge variant="outline">非主榜</Badge> : null}</>,
          fields: [
            { label: "代码", value: row.code },
            { label: "名称", value: row.name },
            { label: "涨跌幅", value: formatRatioPct(row.change_pct, 2), className: changeClass(row.change_pct) },
            { label: "净买额", value: <SignedAmount value={row.net_buy} /> },
            { label: "机构", value: <SignedAmount value={row.inst_net} /> },
            { label: "游资", value: <SignedAmount value={row.active_net} /> },
            { label: "北向", value: <SignedAmount value={row.north_net} /> },
            { label: "普通", value: <SignedAmount value={row.normal_net} /> },
            { label: "净占比", value: row.net_ratio ? formatRatioPct(row.net_ratio, 2) : "—" },
            {
              label: "买一 / 卖一",
              value: (
                <span className="flex min-w-0 flex-col items-end gap-0.5">
                  <span className="flex min-w-0 max-w-full items-center gap-1"><span className="shrink-0">买</span><LhbSeatProfileInline seat={row.top_buy} className="justify-end" /></span>
                  <span className="flex min-w-0 max-w-full items-center gap-1"><span className="shrink-0">卖</span><LhbSeatProfileInline seat={row.top_sell} className="justify-end" /></span>
                </span>
              ),
            },
            { label: "上榜原因", value: row.reason || "—" },
          ],
        }))}
      />
      <div className="hidden sm:block">
      <Table className="min-w-[1080px]">
        <TableHeader className="sticky top-0 z-10 bg-card">
          <TableRow>
            <TableHead className="w-[72px]">代码</TableHead>
            <TableHead className="min-w-[96px] whitespace-nowrap">名称</TableHead>
            <TableHead className="text-right tabular-nums">涨跌幅</TableHead>
            <TableHead className="text-right tabular-nums">净买额</TableHead>
            <TableHead className="text-right tabular-nums">机构</TableHead>
            <TableHead className="text-right tabular-nums">游资</TableHead>
            <TableHead className="text-right tabular-nums">北向</TableHead>
            <TableHead className="text-right tabular-nums">普通</TableHead>
            <TableHead className="text-right tabular-nums">净占比</TableHead>
            <TableHead>买一 / 卖一</TableHead>
            <TableHead>上榜原因</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <TableRow
              key={`${row.code}-${row.trade_id ?? row.trade_date}`}
              className="cursor-pointer focus-visible:bg-muted/70 focus-visible:outline-none"
              tabIndex={0}
              onKeyDown={(event) => {
                if (
                  event.target === event.currentTarget &&
                  (event.key === "Enter" || event.key === " ")
                ) {
                  event.preventDefault();
                  selectStock(row.code);
                }
              }}
              onClick={() => selectStock(row.code)}
            >
              <TableCell className="tabular-nums text-xs text-muted-foreground">{row.code}</TableCell>
              <TableCell className="whitespace-nowrap text-xs font-medium">
                {row.name}
                {row.is_primary === false ? (
                  <Badge variant="outline" className="ml-1 whitespace-nowrap text-[10px]">
                    非主榜
                  </Badge>
                ) : null}
              </TableCell>
              <TableCell className={cn("tabular-nums whitespace-nowrap text-right text-xs", changeClass(row.change_pct))}>
                {formatRatioPct(row.change_pct, 2)}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={row.net_buy} />
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={row.inst_net} />
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={row.active_net} />
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={row.north_net} />
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={row.normal_net} />
              </TableCell>
              <TableCell className="tabular-nums whitespace-nowrap text-right text-xs">
                {row.net_ratio ? formatRatioPct(row.net_ratio, 2) : "—"}
              </TableCell>
              <TableCell className="text-[11px]">
                <div className="flex min-w-0 max-w-[300px] flex-col gap-0.5 text-muted-foreground">
                  <div className="flex min-w-0 items-center gap-1"><span className="shrink-0">买</span><LhbSeatProfileInline seat={row.top_buy} /></div>
                  <div className="flex min-w-0 items-center gap-1"><span className="shrink-0">卖</span><LhbSeatProfileInline seat={row.top_sell} /></div>
                </div>
              </TableCell>
              <TableCell className="max-w-[220px] truncate text-[11px] text-muted-foreground">
                {row.reason || "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      </div>
    </div>
  );
}

function SeatsTable({ rows, isLoading }: { rows: ReturnType<typeof useLhbSeats>["data"]; isLoading: boolean }) {
  const seats = rows?.fact?.seats ?? [];
  if (isLoading && seats.length === 0) return <Skeleton className="h-72 w-full" />;
  if (seats.length === 0) {
    return <EmptyState message="暂无席位画像" />;
  }
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <Table className="min-w-[860px]">
        <TableHeader className="sticky top-0 z-10 bg-card">
          <TableRow>
            <TableHead className="w-20">评级</TableHead>
            <TableHead>营业部</TableHead>
            <TableHead className="text-right tabular-nums">净买入</TableHead>
            <TableHead className="text-right tabular-nums">次日均涨</TableHead>
            <TableHead className="text-right tabular-nums">3日均涨</TableHead>
            <TableHead className="text-right tabular-nums">次日胜率</TableHead>
            <TableHead className="text-right tabular-nums">连板命中</TableHead>
            <TableHead className="text-right tabular-nums">评分</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {seats.map((seat) => (
            <TableRow key={seat.seat_code} className="align-top">
              <TableCell>
                <Badge variant={seat.grade === "S" ? "default" : "secondary"} className="text-[10px]">
                  {seat.grade ?? "—"}
                </Badge>
              </TableCell>
              <TableCell className="text-xs">
                <p className="max-w-[320px] truncate">{seat.seat_name}</p>
                {seat.tags && seat.tags.length > 0 ? (
                  <p className="text-[10px] text-muted-foreground">{seat.tags.join(" · ")}</p>
                ) : null}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums text-xs">
                <SignedAmount value={seat.net_sum} />
              </TableCell>
              <TableCell className={cn("tabular-nums text-right text-xs", changeClass(seat.ret1_mean))}>
                {formatRatioPct(seat.ret1_mean, 2)}
              </TableCell>
              <TableCell className={cn("tabular-nums text-right text-xs", changeClass(seat.ret3_mean))}>
                {formatRatioPct(seat.ret3_mean, 2)}
              </TableCell>
              <TableCell className="tabular-nums whitespace-nowrap text-right text-xs">{formatRatioPct(seat.win1, 1)}</TableCell>
              <TableCell className="tabular-nums whitespace-nowrap text-right text-xs">{formatRatioPct(seat.lianban_hit, 1)}</TableCell>
              <TableCell className="tabular-nums whitespace-nowrap text-right text-xs">{Number(seat.score ?? 0).toFixed(1)}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

function ProfilesTable({ data, isLoading }: { data: ReturnType<typeof useLhbProfiles>["data"]; isLoading: boolean }) {
  const rows = data?.fact?.profiles ?? [];
  if (isLoading && rows.length === 0) return <Skeleton className="h-72 w-full" />;
  if (rows.length === 0) {
    return <EmptyState message="暂无资金画像" />;
  }
  return (
    <div className="space-y-2 overflow-y-auto">
      {rows.map((row) => (
        <div key={row.alias} className="rounded-lg border p-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="text-sm font-medium">{row.alias}</span>
              <Badge variant="outline" className="text-[10px]">
                {row.alias_type}
              </Badge>
              <Badge variant="secondary" className="text-[10px]">
                {row.grade ?? "—"}
              </Badge>
              <span className="text-[11px] text-muted-foreground">
                {row.seat_count ?? 0} 个席位 · {row.window_days ?? 0} 天窗口
              </span>
            </div>
            <span className="text-xs">
              净买入 <SignedAmount value={row.net_sum} />
            </span>
          </div>
          {row.description ? (
            <p className="mt-1 text-[11px] text-muted-foreground">{row.description}</p>
          ) : null}
          <div className="mt-2 flex flex-wrap gap-3 text-[11px] text-muted-foreground">
            <span>
              次日 <span className={cn("tabular-nums", changeClass(row.ret1_mean))}>{formatRatioPct(row.ret1_mean, 2)}</span>
            </span>
            <span>
              3日 <span className={cn("tabular-nums", changeClass(row.ret3_mean))}>{formatRatioPct(row.ret3_mean, 2)}</span>
            </span>
            <span>胜率 {formatRatioPct(row.win1, 1)}</span>
            <span>命中 {formatRatioPct(row.lianban_hit, 1)}</span>
            {row.tags?.length ? <span>{row.tags.join(" · ")}</span> : null}
          </div>
        </div>
      ))}
    </div>
  );
}

/**
 * 龙虎榜独立页：
 * 日期条（每日净买额）→ 三档（上榜个股 / 活跃席位 / 资金画像）+ 排序 + 搜索。
 */
export function DragonTigerPage() {
  const [tab, setTab] = useState<TabKey>("stocks");
  const [date, setDate] = useState<string | undefined>(undefined);
  const [sort, setSort] = useState<SortKey>("net_buy");
  const [filter, setFilter] = useState<FilterKey>("all");
  const [keyword, setKeyword] = useState("");

  const dates = useLhbDates(12);
  const detail = useLhbDetail(date);
  const seats = useLhbSeats(50);
  const profiles = useLhbProfiles(50);

  const fact = detail.data?.fact ?? null;
  const activeDate = date ?? fact?.trade_date;

  const rows = useMemo(() => {
    const list = [...(fact?.stocks ?? [])];
    const query = keyword.trim();
    const filtered = query
      ? list.filter(
          (row) =>
            row.code.includes(query) ||
            row.name.includes(query) ||
            (row.reason ?? "").includes(query) ||
            [row.top_buy?.alias, row.top_buy?.name, row.top_sell?.alias, row.top_sell?.name]
              .filter(Boolean)
              .some((name) => (name as string).includes(query))
        )
      : list;
    const byType = filtered.filter((row) => {
      if (filter === "inst") return num(row.inst_net) > 0;
      if (filter === "active") return num(row.active_net) > 0;
      if (filter === "north") return num(row.north_net) > 0;
      return true;
    });
    return byType.sort((a, b) => {
      if (sort === "change_pct") return num(b.change_pct) - num(a.change_pct);
      if (sort === "net_ratio") return num(b.net_ratio) - num(a.net_ratio);
      return num(b.net_buy) - num(a.net_buy);
    });
  }, [fact?.stocks, keyword, sort, filter]);

  if (dates.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="龙虎榜" />
        <ErrorState message={dates.error?.message} onRetry={() => void dates.refetch()} />
      </div>
    );
  return (
    <div className="space-y-4">
      <PageHeader title="龙虎榜" back={{ to: "/market" }} />
      <MarketNav />
      <Card className="flex min-h-[calc(100vh-120px)] flex-col">
        <CardHeaderRow>
          <div>
            <CardDescription>
              {activeDate ?? "-"} · 上榜 {fact?.count ?? "-"} 家 · 16:00 后公布
            </CardDescription>
          </div>

        </CardHeaderRow>
        <CardContent className="flex min-h-0 flex-1 flex-col gap-3">
          <DatesBar dates={dates.data?.fact?.dates ?? []} active={activeDate} onPick={setDate} />

          <div className="flex flex-wrap items-center gap-1.5">
            {TABS.map((item) => (
              <Button
                key={item.key}
                size="sm"
                variant={tab === item.key ? "default" : "outline"}
                className="h-7 px-3 text-xs"
                onClick={() => setTab(item.key)}
              >
                {item.label}
              </Button>
            ))}
            {tab === "stocks" ? (
              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                {FILTERS.map((item) => (
                  <Button
                    key={item.key}
                    size="sm"
                    variant={filter === item.key ? "secondary" : "ghost"}
                    className="h-7 px-2 text-[11px]"
                    onClick={() => setFilter(item.key)}
                  >
                    {item.label}
                  </Button>
                ))}
                <span className="mx-1 h-4 w-px bg-border" />
                {SORTS.map((item) => (
                  <Button
                    key={item.key}
                    size="sm"
                    variant={sort === item.key ? "secondary" : "ghost"}
                    className="h-7 px-2 text-[11px]"
                    onClick={() => setSort(item.key)}
                  >
                    {item.label}
                  </Button>
                ))}
                <Input
                  value={keyword}
                  onChange={(event) => setKeyword(event.target.value)}
                  placeholder="代码 / 名称 / 原因 / 席位"
                  className="h-7 w-[200px] text-xs"
                />
              </div>
            ) : null}
          </div>

          {tab === "stocks" && detail.isError ? <ErrorState message={marketLoadErrorMessage("dragon-tiger")} onRetry={() => void detail.refetch()} /> : tab === "stocks" ? <StocksTable rows={rows} isLoading={detail.isLoading} /> : null}
          {tab === "seats" && seats.isError ? <ErrorState message={marketLoadErrorMessage("dragon-tiger")} onRetry={() => void seats.refetch()} /> : tab === "seats" ? <SeatsTable rows={seats.data} isLoading={seats.isLoading} /> : null}
          {tab === "profiles" ? (
            profiles.isError ? <ErrorState message={marketLoadErrorMessage("dragon-tiger")} onRetry={() => void profiles.refetch()} /> : <ProfilesTable data={profiles.data} isLoading={profiles.isLoading} />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
