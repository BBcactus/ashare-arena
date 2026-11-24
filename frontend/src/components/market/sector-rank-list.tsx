import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { changeClass, formatRatioPct, toNumber } from "@/lib/format";
import type { PaginationMeta, SectorBoardRow } from "@/lib/types";
import { cn } from "@/lib/utils";

interface SectorRankListProps {
  rows: SectorBoardRow[];
  selected?: string | null;
  onSelect: (row: SectorBoardRow) => void;
  pagination?: PaginationMeta;
  onPageChange: (page: number) => void;
  isLoading?: boolean;
}

/** 板块榜（紧凑版）：排名 / 名称 / 占比条 / 涨幅 / 涨停。 */
export function SectorRankList({
  rows,
  selected,
  onSelect,
  pagination,
  onPageChange,
  isLoading,
}: SectorRankListProps) {
  if (isLoading && rows.length === 0) {
    return (
      <div className="space-y-1.5">
        {Array.from({ length: 8 }).map((_, index) => (
          <Skeleton key={index} className="h-[41px] w-full" />
        ))}
      </div>
    );
  }
  if (rows.length === 0) {
    return <p className="py-8 text-center text-xs text-muted-foreground">没有匹配的板块</p>;
  }
  return (
    <TooltipProvider delayDuration={200}>
      <div className="flex min-h-0 flex-col gap-2">
        <div className="max-h-[62vh] min-h-0 flex-1 divide-y overflow-y-auto">
        {rows.map((row) => {
          const active = selected === row.board_code;
          return (
            <button
              key={row.board_code}
              type="button"
              onClick={() => onSelect(row)}
              className={cn(
                "flex h-[41px] w-full items-center gap-2 px-1.5 text-left text-xs transition-colors hover:bg-muted/60",
                active && "bg-primary/5",
              )}
            >
              <span className="w-4 shrink-0 text-[10px] tabular-nums text-muted-foreground">
                {row.rank}
              </span>
              <span className="min-w-0 flex-1 truncate font-medium">{row.board_name}</span>
              <span className="w-10 shrink-0 text-right text-[10px] tabular-nums text-muted-foreground">
                {formatRatioPct(row.share, 2, false)}
              </span>
              <span className={cn("w-12 shrink-0 text-right tabular-nums", changeClass(row.change_pct))}>
                {formatRatioPct(row.change_pct)}
              </span>
              <span className="hidden w-9 shrink-0 text-right text-[10px] tabular-nums text-muted-foreground sm:block">
                {row.zt_count ? `${row.zt_count}停` : "—"}
              </span>
              <span className="hidden w-9 shrink-0 text-right text-[10px] tabular-nums text-muted-foreground sm:block">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="cursor-help">
                      {row.crowd ? `${row.crowd.toFixed(2)}x` : "—"}
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>水位 &gt;1 即放量</TooltipContent>
                </Tooltip>
              </span>
            </button>
          );
        })}
        </div>
        {pagination ? (
          <Pagination pagination={pagination} onChange={onPageChange} unit="个板块" className="pt-1" />
        ) : null}
      </div>
    </TooltipProvider>
  );
}

/** 排序切换（占比 / 涨幅 / 涨停）。 */
export function SortSwitch({
  value,
  onChange,
}: {
  value: string;
  onChange: (next: string) => void;
}) {
  const options: Array<{ key: string; label: string }> = [
    { key: "share", label: "占比" },
    { key: "change", label: "涨幅" },
    { key: "zt", label: "涨停" },
  ];
  return (
    <div className="flex shrink-0 items-center gap-1 rounded-md bg-muted p-0.5">
      {options.map((option) => (
        <button
          key={option.key}
          type="button"
          onClick={() => onChange(option.key)}
          className={cn(
            "rounded px-2 py-0.5 text-[11px] text-muted-foreground",
            value === option.key && "bg-background text-foreground shadow-sm",
          )}
        >
          {option.label}
        </button>
      ))}
    </div>
  );
}

/** 资金池行（净流入/净流出）。 */
export function PoolRows({
  rows,
  onSelect,
  tone,
}: {
  rows: Array<{
    board_code: string;
    board_name: string;
    main_net?: string | null;
    change_pct?: string | null;
    /** 行来源标记：本地口径下没算出来的行标「上游」。 */
    mark?: string | null;
    /** 悬停说明（本地算不出的原因 / 缺数据）。 */
    note?: string | null;
  }>;
  onSelect: (code: string) => void;
  tone: "in" | "out";
}) {
  if (rows.length === 0) {
    return <p className="py-3 text-center text-[11px] text-muted-foreground">暂无数据</p>;
  }
  const max = Math.max(...rows.map((row) => Math.abs(toNumber(row.main_net) ?? 0)), 1);
  return (
    <div className="divide-y">
      {rows.map((row) => {
        // `main_net` 为 null 是「上游没有这一行」，不是 0：显示「—」并且不画条。
        const net = toNumber(row.main_net);
        return (
          <button
            key={row.board_code}
            type="button"
            onClick={() => onSelect(row.board_code)}
            className="flex w-full items-center gap-2 py-1.5 text-left text-xs hover:bg-muted/60"
            title={row.note ?? undefined}
          >
            <span className="min-w-0 flex-1 truncate">
              {row.board_name}
              {row.mark ? (
                <span className="ml-1 rounded bg-muted px-1 text-[9px] font-normal text-muted-foreground">
                  {row.mark}
                </span>
              ) : null}
            </span>
            <span className="h-1.5 w-16 overflow-hidden rounded-full bg-muted">
              {net === null ? null : (
                <span
                  className={cn("block h-full rounded-full", tone === "in" ? "bg-up/70" : "bg-down/70")}
                  style={{ width: `${Math.max(4, (Math.abs(net) / max) * 100)}%` }}
                />
              )}
            </span>
            <span className={cn("w-16 text-right tabular-nums", changeClass(net))}>
              {net === null
                ? "—"
                : `${Math.abs(net) >= 1e8 ? `${(net / 1e8).toFixed(2)}亿` : `${(net / 1e4).toFixed(0)}万`}`}
            </span>
            <span className={cn("hidden w-14 text-right tabular-nums sm:block", changeClass(row.change_pct))}>
              {formatRatioPct(row.change_pct)}
            </span>
          </button>
        );
      })}
    </div>
  );
}
