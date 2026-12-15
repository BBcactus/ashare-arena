import { StockLink } from "@/components/market/stock-link";
import { EmptyState } from "@/components/market/data-state";
import { useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatPrice, formatTradeTime, sideClass } from "@/lib/format";
import { useCancelOrder } from "@/lib/trading-queries";
import type { TradeScope } from "@/lib/account-scope";
import type { OrderItem, OrderStatus } from "@/lib/types";

const STATUS_LABEL: Record<OrderStatus, string> = {
  submitted: "未成交",
  partial: "部分成交",
  filled: "已成交",
  cancelled: "已撤单",
  expired: "收盘废单",
};

const STATUS_VARIANT: Record<
  OrderStatus,
  "default" | "secondary" | "outline" | "destructive"
> = {
  submitted: "outline",
  partial: "secondary",
  filled: "default",
  cancelled: "destructive",
  expired: "outline",
};

/** 撤单也走 agent 通道：scope 必须是这批委托所属的账户 + 它的 agent。 */
export function OrdersTable({
  orders,
  scope,
}: {
  orders: OrderItem[];
  scope: TradeScope | null;
}) {
  const cancel = useCancelOrder(scope);
  const [cancellingId, setCancellingId] = useState<number | null>(null);

  if (orders.length === 0) {
    return <EmptyState message="暂无委托" />;
  }

  return (
    <div className="space-y-2">
      {cancel.isError ? (
        <p role="alert" className="text-sm text-destructive">
          撤单失败：{(cancel.error as Error).message}
        </p>
      ) : null}
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>时间</TableHead>
            <TableHead>股票</TableHead>
            <TableHead>方向</TableHead>
            <TableHead className="text-right tabular-nums">价格</TableHead>
            <TableHead className="text-right tabular-nums">委托</TableHead>
            <TableHead className="hidden text-right tabular-nums sm:table-cell">
              成交
            </TableHead>
            <TableHead>状态</TableHead>
            <TableHead className="text-right tabular-nums">操作</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {orders.map((order) => {
            const open =
              order.status === "submitted" || order.status === "partial";
            return (
              <TableRow key={order.id}>
                <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                  {formatTradeTime(order.submitted_at)}
                </TableCell>
                <TableCell className="font-medium">
                  <StockLink code={order.code} name={order.name} />
                </TableCell>
                <TableCell>
                  <span className={sideClass(order.side)}>
                    {order.side === "buy" ? "买入" : "卖出"}
                  </span>
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {formatPrice(order.price)}
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {order.qty}
                </TableCell>
                <TableCell className="hidden text-right tabular-nums sm:table-cell">
                  {order.filled_qty}
                  {order.avg_fill_price ? (
                    <span className="text-xs text-muted-foreground">
                      {" "}
                      @{formatPrice(order.avg_fill_price)}
                    </span>
                  ) : null}
                </TableCell>
                <TableCell>
                  <div className="flex flex-wrap items-center gap-1">
                    <Badge variant={STATUS_VARIANT[order.status]}>
                      {STATUS_LABEL[order.status]}
                    </Badge>
                    {open && order.auction_pending ? (
                      <Badge
                        variant="outline"
                        title="竞价窗口（09:15–09:30）的委托先进竞价池：09:25 按开盘价一次性撮合；09:25–09:30 暂存，09:30 起参与连续竞价"
                      >
                        竞价暂存
                      </Badge>
                    ) : null}
                  </div>
                </TableCell>
                <TableCell className="text-right tabular-nums">
                  {open ? (
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={cancellingId === order.id}
                      onClick={() => {
                        setCancellingId(order.id);
                        cancel.mutate(order.id, {
                          onSettled: () => setCancellingId(null),
                        });
                      }}
                    >
                      撤单
                    </Button>
                  ) : null}
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
    </div>
  );
}
