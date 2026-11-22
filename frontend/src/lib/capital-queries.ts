/**
 * 用户本金池的查询/变更（TanStack Query）。
 * queryKey 约定：['capital', ...]；任何写操作后同时刷本金池、账户与「我的」汇总。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type { MyAccount } from "@/lib/account-types";
import type {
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

export function useAllocateCapital() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, amount }: { accountId: number; amount: string }) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/allocate`, { amount }),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useWithdrawCapital() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, amount }: { accountId: number; amount: string }) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/withdraw`, { amount }),
    onSuccess: () => invalidateAll(queryClient),
  });
}
