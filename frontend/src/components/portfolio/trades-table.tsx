import { EmptyState } from "@/components/market/data-state";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatPrice, formatTime } from "@/lib/format";
import type { TradeItem } from "@/lib/types";

export function TradesTable({ trades }: { trades: TradeItem[] }) {
  if (trades.length === 0) {
    return (
      <EmptyState message="暂无成交" />
    );
  }

  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>时间</TableHead>
          <TableHead>股票</TableHead>
          <TableHead>方向</TableHead>
          <TableHead className="text-right tabular-nums">成交价</TableHead>
          <TableHead className="text-right tabular-nums">数量</TableHead>
          <TableHead className="hidden text-right tabular-nums sm:table-cell">金额</TableHead>
          <TableHead className="text-right tabular-nums">费用</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {trades.map((trade) => (
          <TableRow key={trade.id}>
            <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
              {formatTime(trade.traded_at)}
            </TableCell>
            <TableCell className="font-medium">{trade.code}</TableCell>
            <TableCell>
              <span className={trade.side === "buy" ? "text-up" : "text-down"}>
                {trade.side === "buy" ? "买入" : "卖出"}
              </span>
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {formatPrice(trade.price)}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {trade.qty}
            </TableCell>
            <TableCell className="hidden text-right tabular-nums sm:table-cell">
              {formatPrice(trade.amount)}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {formatPrice(trade.fee)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
