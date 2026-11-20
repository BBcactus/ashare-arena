/**
 * trading 查询/变更定义（TanStack Query）。
 * queryKey 约定：['portfolio', resource, ...params]。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  AccountFact,
  OrderFact,
  OrderItem,
  PositionItem,
  ToolResult,
  TradeItem,
} from "@/lib/types";

export interface PlaceOrderInput {
  code: string;
  side: "buy" | "sell";
  price: string;
  qty: number;
  reason?: string;
}

/** 账户概览（资金三态 + 持仓市值）：3s 刷新。 */
export function useAccount() {
  return useQuery({
    queryKey: ["portfolio", "account"],
    queryFn: () => apiGet<ToolResult<AccountFact>>("/portfolio/account"),
    refetchInterval: 3000,
  });
}

/** 后端统一返回 `{items, count}`，这里摊平成数组供组件直接用。 */
function itemsOf<T>(r: ToolResult<{ items: T[]; count: number }>): ToolResult<T[]> {
  return { ...r, fact: r.fact?.items ?? [] };
}

/** 持仓：3s 刷新。 */
export function usePositions() {
  return useQuery({
    queryKey: ["portfolio", "positions"],
    queryFn: async () =>
      itemsOf<PositionItem>(
        await apiGet<ToolResult<{ items: PositionItem[]; count: number }>>(
          "/portfolio/position",
        ),
      ),
    refetchInterval: 3000,
  });
}

/** 委托：2s 刷新（撮合每 3s 一轮，订单状态变化要跟手）。 */
export function useOrders(limit = 50) {
  return useQuery({
    queryKey: ["portfolio", "orders", limit],
    queryFn: async () =>
      itemsOf<OrderItem>(
        await apiGet<ToolResult<{ items: OrderItem[]; count: number }>>(
          "/portfolio/order",
          { limit },
        ),
      ),
    refetchInterval: 2000,
  });
}

/** 成交：5s 刷新。 */
export function useTrades(limit = 50) {
  return useQuery({
    queryKey: ["portfolio", "trades", limit],
    queryFn: async () =>
      itemsOf<TradeItem>(
        await apiGet<ToolResult<{ items: TradeItem[]; count: number }>>(
          "/portfolio/trade",
          { limit },
        ),
      ),
    refetchInterval: 5000,
  });
}

/** 下单：成功后立刻刷新账户/持仓/委托/成交。 */
export function usePlaceOrder() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: PlaceOrderInput) =>
      apiPost<ToolResult<OrderFact>>("/order", input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

/** 撤单。 */
export function useCancelOrder() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (orderId: number) =>
      apiPost<ToolResult<OrderFact>>(`/order/${orderId}/cancel`, {}),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}
