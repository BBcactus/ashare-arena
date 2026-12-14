/**
 * trading 查询/变更定义（TanStack Query）。
 * queryKey 约定：['portfolio', resource, accountId, agentId, ...params]。
 *
 * 这些接口都是 **agent 通道**：后端用 `X-Arena-Agent` 定位 agent，再校验该 agent 有没有
 * 绑到这个账户。所以这里一律要求传 `TradeScope`（账户 + 该账户绑定的 agent，见
 * `@/lib/account-scope`）——作用域为 null 时查询不发、写操作不许提交。
 * 别退回「不带 agentId = 用全局选中的 agent」：用户切过 agent 之后，
 * 账户详情的三个列表会变成 404 空白（item 154 的根因）。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import type { TradeScope } from "@/lib/account-scope";
import { apiGet, apiPost } from "@/lib/api";
import type { AgentId } from "@/lib/identity-ids";
import {
  READ_SCOPE_DEFAULT,
  readScopeParams,
  type ReadScope,
} from "@/lib/read-scope";
import type {
  AccountFact,
  ClosedPositionItem,
  OrderFact,
  OrderItem,
  PortfolioAccountItem,
  PositionItem,
  ToolResult,
  TradeItem,
  TriggerItem,
} from "@/lib/types";

export interface PlaceOrderInput {
  code: string;
  side: "buy" | "sell";
  price: string;
  qty: number;
  reason?: string;
}

/** 作用域两段摊进 queryKey，换账户或换 agent 都是不同的缓存条目。 */
function scopeKey(scope: TradeScope | null): [string | null, string | null] {
  return [scope?.accountId ?? null, scope?.agentId ?? null];
}

/**
 * 账户清单（`GET /portfolio/accounts`）：agent 通道，多账户维度（item 159）。
 *
 * `readScope="owner"` 时同 owner 下其他 agent 的账户也会出现（S6 跨 agent 只读），
 * 条目不带归属 agent，要区分来源得自己按 agent 绑定集合做差集。
 */
export function useAccounts(
  agentId: AgentId | null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "accounts", agentId, readScope],
    queryFn: async () =>
      itemsOf<PortfolioAccountItem>(
        await apiGet<ToolResult<{ items: PortfolioAccountItem[]; count: number }>>(
          "/portfolio/accounts",
          readScopeParams(readScope),
          { agentId },
        ),
      ),
    refetchInterval: 5000,
    enabled: agentId !== null,
  });
}

/**
 * 账户概览（资金三态 + 持仓市值）：3s 刷新。
 *
 * `GET /portfolio/account` 接受 `account_id`，但仍是按 agent 绑定解析账户的
 * （`resolve_account`）：agent 与账户不匹配就 404，所以必须成对传作用域。
 * `readScope="owner"` 只对「`account_id` 是同 owner 下**别的** agent 的账户」有影响，
 * 读本 agent 自己的账户时与 `self` 完全一致。
 */
export function useAccount(
  scope: TradeScope | null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "account", ...scopeKey(scope), readScope],
    queryFn: () =>
      apiGet<ToolResult<AccountFact>>(
        "/portfolio/account",
        { account_id: scope?.accountId, ...readScopeParams(readScope) },
        { agentId: scope?.agentId ?? null },
      ),
    refetchInterval: 3000,
    enabled: scope !== null,
  });
}

/** 后端统一返回 `{items, count}`，这里摊平成数组供组件直接用。 */
function itemsOf<T>(r: ToolResult<{ items: T[]; count: number }>): ToolResult<T[]> {
  return { ...r, fact: r.fact?.items ?? [] };
}

/** 持仓响应原始形态：在持仓 + 当日清仓两个列表共用一次请求。 */
interface PositionsFact {
  items: PositionItem[];
  closed_items?: ClosedPositionItem[];
  count: number;
  closed_count?: number;
}

/** 持仓接口的公共 queryFn（两个 hook 共用同一 queryKey，缓存里只存这一份原始响应）。 */
function usePositionsQuery(
  scope: TradeScope | null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "positions", ...scopeKey(scope), readScope],
    queryFn: async () =>
      apiGet<ToolResult<PositionsFact>>(
        "/portfolio/position",
        { account_id: scope?.accountId, ...readScopeParams(readScope) },
        { agentId: scope?.agentId ?? null },
      ),
    refetchInterval: 3000,
    enabled: scope !== null,
  });
}

/** 持仓：3s 刷新。 */
export function usePositions(
  scope: TradeScope | null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  const query = usePositionsQuery(scope, readScope);
  const data = query.data
    ? { ...query.data, fact: query.data.fact?.items ?? [] }
    : query.data;
  return { ...query, data };
}

/**
 * 当日清仓持仓（已卖光的持仓）：与 `usePositions` 共用同一个 queryKey/queryFn，
 * React Query 去重后只发一次请求，这里只把 `closed_items` 摊出来。
 * 清仓行的当日盈亏与在持仓同一口径，两张表加起来才对得上账户顶部的当日盈亏。
 */
export function useClosedPositions(
  scope: TradeScope | null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  const query = usePositionsQuery(scope, readScope);
  const data = query.data?.fact?.closed_items ?? [];
  return { ...query, data };
}

/** 委托：2s 刷新（撮合每 3s 一轮，订单状态变化要跟手）。 */
export function useOrders(
  limit = 50,
  scope: TradeScope | null = null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "orders", ...scopeKey(scope), limit, readScope],
    queryFn: async () =>
      itemsOf<OrderItem>(
        await apiGet<ToolResult<{ items: OrderItem[]; count: number }>>(
          "/portfolio/order",
          { limit, account_id: scope?.accountId, ...readScopeParams(readScope) },
          { agentId: scope?.agentId ?? null },
        ),
      ),
    refetchInterval: 2000,
    enabled: scope !== null,
  });
}

/** 成交：5s 刷新。 */
export function useTrades(
  limit = 50,
  scope: TradeScope | null = null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "trades", ...scopeKey(scope), limit, readScope],
    queryFn: async () =>
      itemsOf<TradeItem>(
        await apiGet<ToolResult<{ items: TradeItem[]; count: number }>>(
          "/portfolio/trade",
          { limit, account_id: scope?.accountId, ...readScopeParams(readScope) },
          { agentId: scope?.agentId ?? null },
        ),
      ),
    refetchInterval: 5000,
    enabled: scope !== null,
  });
}

/** 触发单（条件单/保护单）：5s 刷新（触发引擎判定快，状态跳变要跟手）。 */
export function useTriggers(
  limit = 100,
  scope: TradeScope | null = null,
  readScope: ReadScope = READ_SCOPE_DEFAULT,
) {
  return useQuery({
    queryKey: ["portfolio", "triggers", ...scopeKey(scope), limit, readScope],
    queryFn: async () =>
      itemsOf<TriggerItem>(
        await apiGet<ToolResult<{ items: TriggerItem[]; count: number }>>(
          "/portfolio/trigger",
          { limit, account_id: scope?.accountId, ...readScopeParams(readScope) },
          { agentId: scope?.agentId ?? null },
        ),
      ),
    refetchInterval: 5000,
    enabled: scope !== null,
  });
}

/**
 * 撤触发单（`POST /trigger/{id}/cancel`）。
 *
 * `oco=true`（默认）连同一 OCO 组的另一条腿一起撤——只撤一条会留下裸腿。
 */
export function useCancelTrigger(scope: TradeScope | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ triggerId, oco = true }: { triggerId: number; oco?: boolean }) =>
      apiPost<ToolResult<{ trigger_ids: number[] }>>(
        `/trigger/${triggerId}/cancel`,
        { oco, account_id: scope?.accountId },
        { agentId: scope?.agentId ?? null },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

/** 下单：成功后立刻刷新账户/持仓/委托/成交。 */
export function usePlaceOrder(scope: TradeScope | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: PlaceOrderInput) =>
      apiPost<ToolResult<OrderFact>>(
        "/order",
        { ...input, account_id: scope?.accountId },
        { agentId: scope?.agentId ?? null },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

/** 撤单。 */
export function useCancelOrder(scope: TradeScope | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (orderId: number) =>
      apiPost<ToolResult<OrderFact>>(
        `/order/${orderId}/cancel`,
        {},
        { agentId: scope?.agentId ?? null },
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}
