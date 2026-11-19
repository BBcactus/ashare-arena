import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { ArrowLeft } from "lucide-react";

import { FactorPanel, LimitUpBoard } from "@/components/market/limit-up-board";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { LadderStockItem, PoolFact } from "@/lib/types";
import { useBrokenBoardPool, useEmotion, useLimitDownPool, useLimitUpLadder, useSprintPool } from "@/lib/queries";
import { changeClass, formatPrice, formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";

type PoolKey = "zt" | "zb" | "dt" | "sprint";

const POOL_TABS: { key: PoolKey; label: string }[] = [
  { key: "zt", label: "涨停池" },
  { key: "zb", label: "炸板池" },
  { key: "dt", label: "跌停池" },
  { key: "sprint", label: "强势股" },
];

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
  if (isLoading && !data) return <Skeleton className="h-64 w-full" />;
  const rows = data?.stocks ?? [];
  if (rows.length === 0) {
    return <p className="py-10 text-center text-xs text-muted-foreground">{empty}</p>;
  }
  return (
    <div className="min-h-0 flex-1 overflow-auto">
      <Table className="min-w-[640px]">
        <TableHeader className="sticky top-0 z-10 bg-card">
          <TableRow>
            <TableHead className="w-16">代码</TableHead>
            <TableHead>名称</TableHead>
            <TableHead className="text-right">现价</TableHead>
            <TableHead className="text-right">涨跌幅</TableHead>
            <TableHead className="text-right">{extraLabel}</TableHead>
            <TableHead>行业</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((row) => (
            <TableRow
              key={row.code}
              className="cursor-pointer"
              onClick={() => navigate(`/market/stock/${row.code}`)}
            >
              <TableCell className="num text-xs text-muted-foreground">{row.code}</TableCell>
              <TableCell className="text-xs font-medium">{row.name}</TableCell>
              <TableCell className="num text-right text-xs">{formatPrice(row.price)}</TableCell>
              <TableCell className={cn("num text-right text-xs", changeClass(row.change_pct))}>
                {formatRatioPct(row.change_pct, 2)}
              </TableCell>
              <TableCell className="num text-right text-xs">{extraValue(row)}</TableCell>
              <TableCell className="max-w-[140px] truncate text-xs text-muted-foreground">
                {row.sector ?? "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

/**
 * 涨停独立页（照龙头战法 Ladder 页）：
 * 头部情绪 pill → 池子切换 → 左「连板天梯卡片流」+ 右「涨停因素面板」；其他池子走紧凑列表。
 */
export function LimitUpPage() {
  const [pool, setPool] = useState<PoolKey>("zt");
  const [selected, setSelected] = useState<LadderStockItem | null>(null);

  const ladder = useLimitUpLadder();
  const emotion = useEmotion();
  const broken = useBrokenBoardPool();
  const limitDown = useLimitDownPool();
  const sprint = useSprintPool();

  const fact = ladder.data?.fact ?? null;

  // 默认选中梯队最高板的第一只，右侧因素面板不留空白
  useEffect(() => {
    if (selected) return;
    const first = fact?.ladder?.[0]?.stocks?.[0];
    if (first?.code) setSelected(first as unknown as LadderStockItem);
  }, [fact?.ladder, selected]);
  const emotionFact = emotion.data?.fact ?? null;
  const counts: Record<PoolKey, number | null> = {
    zt: emotionFact?.zt_count ?? fact?.count ?? null,
    zb: emotionFact?.zb_count ?? null,
    dt: emotionFact?.dt_count ?? null,
    sprint: sprint.data?.fact?.count ?? null,
  };

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0">
          <div>
            <CardTitle className="flex items-center gap-2">
              涨停全景
              {fact?.is_final ? <Badge variant="secondary">已定格</Badge> : null}
            </CardTitle>
            <CardDescription>
              {fact?.trade_date ?? "-"} · 涨停 {counts.zt ?? "-"} 家 · 炸板{" "}
              {counts.zb ?? "-"} · 跌停 {counts.dt ?? "-"} · 最高 {fact?.max_days ?? "-"} 板
              {emotionFact ? ` · 情绪 ${emotionFact.sentiment}` : ""}
            </CardDescription>
          </div>
          <Button variant="outline" size="sm" asChild>
            <Link to="/market">
              <ArrowLeft /> 返回行情
            </Link>
          </Button>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-1.5">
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
                  <span className="num ml-1 opacity-70">{counts[tab.key]}</span>
                ) : null}
              </Button>
            ))}
          </div>

          {pool === "zt" ? (
            <div className="grid min-h-[520px] gap-3 lg:grid-cols-[minmax(0,1fr)_360px]">
              <LimitUpBoard
                data={fact}
                isLoading={ladder.isLoading}
                selected={selected}
                onSelect={setSelected}
              />
              <FactorPanel stock={selected} />
            </div>
          ) : null}
          {pool === "zb" ? (
            <PoolList
              data={broken.data?.fact ?? null}
              isLoading={broken.isLoading}
              empty="今日暂无炸板"
              extraLabel="炸板次数"
              extraValue={(row) => `${row.open_times ?? row.break_count ?? 0} 次`}
            />
          ) : null}
          {pool === "dt" ? (
            <PoolList
              data={limitDown.data?.fact ?? null}
              isLoading={limitDown.isLoading}
              empty="今日暂无跌停"
              extraLabel="连续跌停"
              extraValue={(row) => `${row.days ?? row.limit_days ?? 1} 天`}
            />
          ) : null}
          {pool === "sprint" ? (
            <PoolList
              data={sprint.data?.fact ?? null}
              isLoading={sprint.isLoading}
              empty="今日暂无强势股"
              extraLabel="换手率"
              extraValue={(row) => formatRatioPct(row.turnover_pct, 2)}
            />
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
