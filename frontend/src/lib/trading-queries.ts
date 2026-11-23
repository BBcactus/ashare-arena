/**
 * trading 查询/变更定义（TanStack Query）。
 * queryKey 约定：['portfolio', resource, ...params]。
 *
 * `accountId` 传了就精确到某个账户（账户详情页用）；不传走后端默认绑定
 * （老「我的」页与 agent 侧的默认账户语义保持不变）。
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
  /** 指定账户；不传由后端按默认绑定解析。 */
  account_id?: number;
}

/**
 * 账户概览（资金三态 + 持仓市值）：3s 刷新。
 *
 * ⚠️ 后端 `GET /portfolio/account` 目前**不接受** `account_id`（忽略该参数，永远返回默认账户）。
 * 非默认账户页面不要依赖它取资金——账户详情页传入自己的 `available_cash` 并设置
 * `enabled=false`，免得请求回来了却是别的账户的钱。
 */
export function useAccount(accountId?: number | null, enabled = true) {
  return useQuery({
    queryKey: ["portfolio", "account", accountId ?? null],
    queryFn: () =>
      apiGet<ToolResult<AccountFact>>("/portfolio/account", {
        account_id: accountId ?? undefined,
      }),
    refetchInterval: 3000,
    enabled,
  });
}

/** 后端统一返回 `{items, count}`，这里摊平成数组供组件直接用。 */
function itemsOf<T>(r: ToolResult<{ items: T[]; count: number }>): ToolResult<T[]> {
  return { ...r, fact: r.fact?.items ?? [] };
}

/** 持仓：3s 刷新。 */
export function usePositions(accountId?: number | null) {
  return useQuery({
    queryKey: ["portfolio", "positions", accountId ?? null],
    queryFn: async () =>
      itemsOf<PositionItem>(
        await apiGet<ToolResult<{ items: PositionItem[]; count: number }>>(
          "/portfolio/position",
          { account_id: accountId ?? undefined },
        ),
      ),
    refetchInterval: 3000,
  });
}

/** 委托：2s 刷新（撮合每 3s 一轮，订单状态变化要跟手）。 */
export function useOrders(limit = 50, accountId?: number | null) {
  return useQuery({
    queryKey: ["portfolio", "orders", limit, accountId ?? null],
    queryFn: async () =>
      itemsOf<OrderItem>(
        await apiGet<ToolResult<{ items: OrderItem[]; count: number }>>(
          "/portfolio/order",
          { limit, account_id: accountId ?? undefined },
        ),
      ),
    refetchInterval: 2000,
  });
}

/** 成交：5s 刷新。 */
export function useTrades(limit = 50, accountId?: number | null) {
  return useQuery({
    queryKey: ["portfolio", "trades", limit, accountId ?? null],
    queryFn: async () =>
      itemsOf<TradeItem>(
        await apiGet<ToolResult<{ items: TradeItem[]; count: number }>>(
          "/portfolio/trade",
          { limit, account_id: accountId ?? undefined },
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
