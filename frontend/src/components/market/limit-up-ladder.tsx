import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { formatRatioPct } from "@/lib/format";
import { useLimitUpLadder } from "@/lib/queries";

import { EmptyState, ErrorState, TableSkeleton } from "./data-state";

interface LimitUpLadderProps {
  onSelect?: (code: string) => void;
}

/** 连板天梯：按连续板数从高到低聚合，点击个股可打开详情。 */
export function LimitUpLadder({ onSelect }: LimitUpLadderProps) {
  const query = useLimitUpLadder();

  if (query.isPending) return <TableSkeleton rows={6} />;
  if (query.isError) {
    return (
      <ErrorState
        message={query.error.message}
        onRetry={() => void query.refetch()}
      />
    );
  }

  const result = query.data;
  const fact = result?.fact;
  if (!fact || fact.ladder.length === 0) {
    return <EmptyState message={result?.gap ?? "暂无涨停池数据"} />;
  }

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
        <span>{fact.trade_date}</span>
        <Badge variant={fact.is_final ? "secondary" : "outline"}>
          {fact.is_final ? "已定格" : "盘中快照"}
        </Badge>
        <span>涨停 {fact.count} 只 · 最高 {fact.max_days} 板</span>
        {fact.notes.map((note) => (
          <span key={note} className="text-amber-600">
            {note}
          </span>
        ))}
      </div>

      {fact.ladder.map((rung) => (
        <Card key={rung.days}>
          <CardContent className="flex flex-col gap-3 p-3 sm:flex-row sm:items-start">
            <div className="flex w-20 shrink-0 items-center gap-2">
              <span className="text-lg font-semibold text-[#e64545]">
                {rung.label}
              </span>
              <span className="text-xs text-muted-foreground">
                {rung.count}
              </span>
            </div>
            <div className="flex flex-wrap gap-2">
              {rung.stocks.map((stock) => (
                <Button
                  key={stock.code}
                  variant="outline"
                  size="sm"
                  className="h-auto flex-col items-start gap-0 px-2 py-1"
                  onClick={() => onSelect?.(stock.code)}
                >
                  <span className="font-medium">{stock.name}</span>
                  <span className="text-[11px] text-muted-foreground">
                    {stock.code}
                    {stock.sector ? ` · ${stock.sector}` : ""}
                    {stock.seal_ratio
                      ? ` · 封单${formatRatioPct(stock.seal_ratio)}`
                      : ""}
                  </span>
                </Button>
              ))}
            </div>
          </CardContent>
        </Card>
      ))}
    </div>
  );
}
