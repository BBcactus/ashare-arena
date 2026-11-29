import type { AccountId } from "@/lib/identity-ids";
/**
 * 用户本金池的查询/变更（TanStack Query）。
 * queryKey 约定：['capital', ...]；任何写操作后同时刷本金池、账户与「我的」汇总。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type { MyAccount } from "@/lib/account-types";
import type {
  CapitalDepositResult,
  CapitalPool,
  CapitalTransferList,
} from "@/lib/capital-types";

const CAPITAL_KEY = ["capital"] as const;

function invalidateAll(queryClient: ReturnType<typeof useQueryClient>) {
  void queryClient.invalidateQueries({ queryKey: CAPITAL_KEY });
  void queryClient.invalidateQueries({ queryKey: ["accounts"] });
  void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
}

/** 我的本金池：首次访问后端会按默认 100 万建池。 */
export function useCapitalPool() {
  return useQuery({
    queryKey: [...CAPITAL_KEY, "pool"],
    queryFn: () => apiGet<CapitalPool>("/my/capital"),
    refetchInterval: 10_000,
  });
}

export function useCapitalTransfers(limit = 50) {
  return useQuery({
    queryKey: [...CAPITAL_KEY, "transfers", limit],
    queryFn: () =>
      apiGet<CapitalTransferList>("/my/capital/transfers", { limit }),
  });
}

export function useOpenCapitalAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { name: string; amount: string }) =>
      apiPost<MyAccount>("/my/accounts", input),
    onSuccess: () => invalidateAll(queryClient),
  });
}

/**
 * owner 自助模拟入账（模拟盘额度，不涉及真实资金）。
 * `requestId` 由调用方在弹窗打开时生成、重试期间保持不变——网络超时重试不会加两次。
 */
export function useDepositCapital() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: {
      amount: string;
      note?: string;
      requestId: string;
    }) =>
      apiPost<CapitalDepositResult>("/my/capital/deposit", {
        amount: input.amount,
        note: input.note ?? "",
        request_id: input.requestId,
      }),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useAllocateCapital() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, amount }: { accountId: AccountId; amount: string }) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/allocate`, { amount }),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useWithdrawCapital() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, amount }: { accountId: AccountId; amount: string }) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/withdraw`, { amount }),
    onSuccess: () => invalidateAll(queryClient),
  });
}
