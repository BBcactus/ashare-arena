import { Card, CardContent } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { changeClass, formatRatioPct } from "@/lib/format";
import { useIndexSnapshot } from "@/lib/queries";
import { cn } from "@/lib/utils";

/** 外盘 9 个指数：紧贴指数条下方的紧凑横条（缺数据「—」，绝不换标的）。 */
export function OverseasCard() {
  const query = useIndexSnapshot();
  const rows = query.data?.fact?.overseas ?? [];

  if (query.isPending) {
    return <Skeleton className="h-14 w-full" />;
  }
  if (rows.length === 0) {
    return (
      <p className="text-[11px] text-muted-foreground">
        {query.data?.gap ?? "外盘数据暂不可用"}
      </p>
    );
  }

  return (
    <Card className="py-0">
      <CardContent className="flex flex-col gap-1 px-3 py-2 sm:flex-row sm:items-center sm:gap-3">
        <span className="shrink-0 text-[11px] text-muted-foreground">外盘</span>
        <div className="grid flex-1 grid-cols-3 gap-x-4 gap-y-1 sm:grid-cols-5 xl:grid-cols-9">
          {rows.map((row) => (
            <div
              key={row.name}
              title={row.unavailable ? "这轮上游没给这个指数" : row.us_date ?? undefined}
              className={cn(
                "flex items-baseline justify-between gap-1 text-[11px] tabular-nums",
                row.unavailable && "opacity-50",
              )}
            >
              <span className="truncate text-muted-foreground">{row.name}</span>
              <span className={cn("shrink-0", !row.unavailable && changeClass(row.change_pct))}>
                {row.unavailable ? "—" : formatRatioPct(row.change_pct)}
              </span>
            </div>
          ))}
        </div>
        <span className="hidden shrink-0 text-[10px] text-muted-foreground xl:block">
          {rows[0]?.us_date ?? "上一交易日"}
        </span>
      </CardContent>
    </Card>
  );
}
