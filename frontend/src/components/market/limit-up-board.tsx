import { EmptyState } from "@/components/market/data-state";
import { useEffect, useRef, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { MousePointerClick } from "lucide-react";

import { Badge, chipSmClass } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import type { LadderFact, LadderLevelItem, LadderStockItem } from "@/lib/types";
import { useLimitUpLadder } from "@/lib/queries";
import {
  changeClass,
  formatAmount,
  formatPrice,
  formatRatioPct,
} from "@/lib/format";
import { cn } from "@/lib/utils";
import { formatBeijingTime } from "@/lib/time";

/** 后端时间戳是带时区 ISO（UTC 或 +08:00）→ 统一显示北京时间 HH:MM。 */
function sealClock(value: string | null | undefined): string {
  if (!value) return "—";
  // 非法值退回原始的 `HH:MM` 前缀（后端给的是纯时间串），合法值统一走北京时间
  return formatBeijingTime(value, { fallback: "" }) || value.slice(0, 5);
}

/** 单只涨停卡（名称/代码 → 价/涨幅 → 封单额/封单比 → 行业/首封 → 原因）。 */
function LadderStockCard({
  stock,
  active,
  onPick,
  stretch = false,
  boardDays,
}: {
  stock: LadderStockItem;
  stretch?: boolean;
  boardDays?: number;
  active: boolean;
  onPick: (stock: LadderStockItem) => void;
}) {
  return (
    <button
      type="button"
      onClick={() => onPick(stock)}
      className={cn(
        "flex shrink-0 flex-col gap-1 rounded-lg border p-2 text-left transition-colors",
        stretch ? "w-full" : "w-[150px]",
        active
          ? "border-primary bg-primary/5"
          : "border-border hover:bg-muted/60",
      )}
    >
      <div className="flex items-baseline justify-between gap-1">
        <span className="truncate text-xs font-medium">
          {stock.name}
          {boardDays ? (
            <span className="ml-1 text-[10px] text-muted-foreground">
              {boardDays}板
            </span>
          ) : null}
        </span>
        <span className="tabular-nums shrink-0 text-[10px] text-muted-foreground">
          {stock.code}
        </span>
      </div>
      <div className="flex items-baseline justify-between">
        <span className="tabular-nums text-sm font-semibold">
          {formatPrice(stock.price)}
        </span>
        <span
          className={cn(
            "tabular-nums text-[11px]",
            changeClass(stock.change_pct),
          )}
        >
          {formatRatioPct(stock.change_pct, 2)}
        </span>
      </div>
      <div className="flex items-baseline justify-between text-[10px] text-muted-foreground">
        <span className="tabular-nums">
          封 {formatAmount(stock.seal_amount)}
        </span>
        <span className="tabular-nums">
          {formatRatioPct(stock.seal_ratio, 2)}
        </span>
      </div>
      <div className="flex items-baseline justify-between text-[10px] text-muted-foreground">
        <span className="truncate">{stock.sector ?? "—"}</span>
        <span className="tabular-nums shrink-0">
          {sealClock(stock.first_limit_time)}
        </span>
      </div>
      <p className="line-clamp-1 text-[10px] text-muted-foreground">
        {stock.reason ?? stock.zt_stat ?? "—"}
      </p>
    </button>
  );
}

/** 连板天梯（Ladder 页样式）：左侧 52px 台阶 + 右侧卡片流。 */
export function LimitUpBoard({
  selected,
  onSelect,
  data,
  isLoading,
  compact = false,
}: {
  selected: LadderStockItem | null;
  onSelect: (stock: LadderStockItem) => void;
  data: LadderFact | null | undefined;
  isLoading: boolean;
  /** 首页迷你模式：按板层顺序累计到 N 只即截断，并提示去详情页。 */
  /** 首页紧凑模式：不显示行业筛选、不做卡内滚动。 */
  compact?: boolean;
}) {
  const compactRef = useRef<HTMLDivElement>(null);
  const [capacity, setCapacity] = useState(3);
  useEffect(() => {
    const root = compactRef.current;
    if (!root) return;
    const observer = new ResizeObserver(([entry]) =>
      setCapacity(
        Math.max(1, Math.floor((entry.contentRect.width + 8) / 158)) * 3,
      ),
    );
    observer.observe(root);
    return () => observer.disconnect();
  }, [compact, data, isLoading]);
  const [sector, setSector] = useState<string | null>(null);
  const allStocks = useMemo(
    () =>
      ((data?.ladder ?? []) as unknown as LadderLevelItem[]).flatMap(
        (level) => level.stocks,
      ),
    [data?.ladder],
  );
  const sectors = useMemo(() => {
    const counter = new Map<string, number>();
    for (const stock of allStocks) {
      const key = stock.sector;
      if (!key) continue;
      counter.set(key, (counter.get(key) ?? 0) + 1);
    }
    return [...counter.entries()].sort((a, b) => b[1] - a[1]).slice(0, 8);
  }, [allStocks]);
  if (isLoading && !data) {
    return (
      <div className="space-y-3">
        {[0, 1, 2].map((i) => (
          <Skeleton key={i} className="h-[120px] w-full" />
        ))}
      </div>
    );
  }
  const ladder = (data?.ladder ?? []) as unknown as LadderLevelItem[];
  if (ladder.length === 0) {
    return <EmptyState message="暂无涨停数据" />;
  }
  const filtered = sector
    ? ladder
        .map((level) => ({
          ...level,
          stocks: level.stocks.filter((s) => s.sector === sector),
        }))
        .filter((level) => level.stocks.length > 0)
    : ladder;
  const visible = filtered;
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2">
      {!compact && sectors.length > 0 ? (
        <div className="flex shrink-0 flex-wrap items-center gap-1">
          <button
            type="button"
            onClick={() => setSector(null)}
            className={cn(
              "rounded-full border",
              chipSmClass,
              sector === null
                ? "border-primary text-primary"
                : "border-border text-muted-foreground",
            )}
          >
            全部 {allStocks.length}
          </button>
          {sectors.map(([name, count]) => (
            <button
              key={name}
              type="button"
              onClick={() => setSector(sector === name ? null : name)}
              className={cn(
                "rounded-full border",
                chipSmClass,
                sector === name
                  ? "border-primary text-primary"
                  : "border-border text-muted-foreground",
              )}
            >
              {name} <span className="tabular-nums">{count}</span>
            </button>
          ))}
        </div>
      ) : null}
      {compact ? (
        <div
          ref={compactRef}
          className="grid gap-2"
          style={{
            gridTemplateColumns:
              "repeat(auto-fill, minmax(min(150px, 100%), 1fr))",
          }}
        >
          {visible
            .flatMap((level) =>
              level.stocks.map((stock) => ({ stock, days: level.days })),
            )
            .slice(0, capacity)
            .map(({ stock, days }) => (
              <LadderStockCard
                key={stock.code}
                stock={stock}
                boardDays={days}
                stretch
                active={selected?.code === stock.code}
                onPick={onSelect}
              />
            ))}
        </div>
      ) : (
        <div className="min-h-0 flex-1 space-y-3 overflow-y-auto pr-1">
          {visible.map((level: LadderLevelItem) => (
            <div
              key={level.days}
              className="grid grid-cols-[52px_minmax(0,1fr)] gap-2"
            >
              <div className="flex flex-col items-center justify-start rounded-lg bg-muted/50 py-2">
                <span className="tabular-nums text-sm font-semibold">
                  {level.days}
                </span>
                <span className="text-[10px] text-muted-foreground">板</span>
                <span className="tabular-nums mt-1 text-[10px] text-muted-foreground">
                  {level.count}只
                </span>
              </div>
              <div className="flex flex-wrap gap-2">
                {level.stocks.map((stock) => (
                  <LadderStockCard
                    key={stock.code}
                    stock={stock}
                    active={selected?.code === stock.code}
                    onPick={onSelect}
                  />
                ))}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

/** 右侧涨停因素面板：选中个股的原因/题材/封板质量。 */
export function FactorPanel({ stock }: { stock: LadderStockItem | null }) {
  const navigate = useNavigate();
  if (!stock) {
    return (
      <div className="flex h-full items-center justify-center rounded-lg border border-dashed p-6">
        <MousePointerClick className="size-5 text-muted-foreground" />
      </div>
    );
  }
  return (
    <div className="flex h-full flex-col gap-3">
      <div>
        <div className="flex items-baseline justify-between gap-2">
          <span className="text-sm font-semibold">{stock.name}</span>
          <span className="tabular-nums text-[11px] text-muted-foreground">
            {stock.code}
          </span>
        </div>
        <div className="mt-1 flex items-baseline gap-2">
          <span className="tabular-nums text-lg font-semibold">
            {formatPrice(stock.price)}
          </span>
          <span
            className={cn(
              "tabular-nums text-sm",
              changeClass(stock.change_pct),
            )}
          >
            {formatRatioPct(stock.change_pct, 2)}
          </span>
          {stock.zt_stat ? (
            <Badge variant="secondary">{stock.zt_stat}</Badge>
          ) : null}
        </div>
      </div>

      <div className="grid grid-cols-2 gap-2 text-[11px]">
        {[
          ["封单额", formatAmount(stock.seal_amount)],
          ["封单比", formatRatioPct(stock.seal_ratio, 2)],
          ["首封", sealClock(stock.first_limit_time)],
          ["末封", sealClock(stock.last_limit_time)],
          ["炸板", stock.break_count != null ? `${stock.break_count} 次` : "—"],
          ["行业", stock.sector ?? "—"],
        ].map(([label, value]) => (
          <div
            key={label}
            className="flex items-baseline justify-between rounded-md bg-muted/40 px-2 py-1"
          >
            <span className="text-muted-foreground">{label}</span>
            <span className="tabular-nums">{value}</span>
          </div>
        ))}
      </div>

      <div>
        <p className="mb-1 text-[11px] text-muted-foreground">涨停原因</p>
        <p className="rounded-md border p-2 text-xs leading-relaxed">
          {stock.reason ?? "—"}
        </p>
        {stock.tags && stock.tags.length > 0 ? (
          <div className="mt-2 flex flex-wrap gap-1">
            {stock.tags.map((tag) => (
              <Badge key={tag} variant="outline" className="text-[10px]">
                {tag}
              </Badge>
            ))}
          </div>
        ) : null}
      </div>

      <div className="mt-auto flex gap-2">
        <Button
          size="sm"
          variant="outline"
          className="flex-1"
          onClick={() => navigate(`/market/stock/${stock.code}`)}
        >
          个股详情
        </Button>
        <Button
          size="sm"
          className="flex-1"
          onClick={() => navigate(`/market/stock/${stock.code}`)}
        >
          盘口/下单
        </Button>
      </div>
    </div>
  );
}

/** 连板天梯数据 + 选中态（页面里复用）。 */
export function useLadderSelection() {
  const ladder = useLimitUpLadder();
  const fact = ladder.data?.fact ?? null;
  const levels = useMemo(() => fact?.ladder ?? [], [fact]);
  return { ladder, fact, levels };
}
