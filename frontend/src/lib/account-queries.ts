import type { AccountId, AgentId } from "@/lib/identity-ids";
/**
 * agent ↔ 股票账户的查询/变更（TanStack Query）。
 * queryKey 约定：['accounts', ...] 一族；任何写操作后同时刷账户、汇总与组合。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "@/lib/api";
import type {
  AccountDetail,
  AccountList,
  AgentBindingList,
  AgentAccountBinding,
  BindAccountResult,
  CreateAccountInput,
  MyAccount,
  MyOverview,
  AccountRulesInput,
  ClearAccountBreakerResult,
} from "@/lib/account-types";

const ACCOUNT_KEY = ["accounts"] as const;

function invalidateAll(queryClient: ReturnType<typeof useQueryClient>) {
  void queryClient.invalidateQueries({ queryKey: ACCOUNT_KEY });
  void queryClient.invalidateQueries({ queryKey: ["capital"] });
  void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
  void queryClient.invalidateQueries({ queryKey: ["agents"] });
}

/** 「我的」页汇总：10s 刷新（权益要看盘，但不必 3s 那么急）。 */
export function useOverview() {
  return useQuery({
    queryKey: [...ACCOUNT_KEY, "overview"],
    queryFn: () => apiGet<MyOverview>("/my/overview"),
    refetchInterval: 10_000,
  });
}

/** 我的账户列表；`includeArchived` 打开后归档账户一起回来。 */
export function useMyAccounts(includeArchived = false) {
  return useQuery({
    queryKey: [...ACCOUNT_KEY, "list", includeArchived],
    queryFn: () =>
      apiGet<AccountList>("/my/accounts", { include_archived: includeArchived }),
    refetchInterval: 10_000,
  });
}

export function useAccountDetail(accountId: AccountId | null) {
  return useQuery({
    queryKey: [...ACCOUNT_KEY, "detail", accountId],
    queryFn: () => apiGet<AccountDetail>(`/my/accounts/${accountId}`),
    enabled: accountId !== null,
    refetchInterval: 5_000,
  });
}

/** 解除本人账户当日生效的日亏损熔断，并刷新列表、详情与组合状态。 */
export function useClearAccountBreaker(accountId: AccountId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: () =>
      apiPost<ClearAccountBreakerResult>(
        `/my/accounts/${accountId}/breaker/clear`,
        {},
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ACCOUNT_KEY });
      void queryClient.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

export function useUpdateAccountRules(accountId: AccountId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: AccountRulesInput) =>
      apiPatch<MyAccount>(`/my/accounts/${accountId}/rules`, input),
    onSuccess: (account) => {
      queryClient.setQueryData<AccountDetail>([...ACCOUNT_KEY, "detail", accountId],
        (detail) => detail && { ...detail, rules: account.rules });
      void queryClient.invalidateQueries({ queryKey: ACCOUNT_KEY });
    },
  });
}

/** 设置账户主打法；`null` 清空并恢复跟随绑定 agent 的主打法。 */
export function useUpdateAccountPlaybook(accountId: AccountId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (playbookId: number | null) =>
      apiPut<MyAccount>(`/my/accounts/${accountId}/playbook`,
        playbookId == null ? { clear: true } : { playbook_id: playbookId }),
    onSuccess: (account) => {
      queryClient.setQueryData<AccountDetail>([...ACCOUNT_KEY, "detail", accountId],
        (detail) => detail ? { ...detail, ...account } : detail);
      void queryClient.invalidateQueries({ queryKey: ACCOUNT_KEY });
      void queryClient.invalidateQueries({ queryKey: ["strategy"] });
    },
  });
}

export function useAgentAccounts(agentId: AgentId | null) {
  return useQuery({
    queryKey: [...ACCOUNT_KEY, "agent", agentId],
    queryFn: () => apiGet<AgentBindingList>(`/my/agents/${agentId}/accounts`),
    enabled: agentId !== null,
    refetchInterval: 10_000,
  });
}

export function useCreateAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: CreateAccountInput) =>
      apiPost<MyAccount>("/my/accounts", input),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useRenameAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ accountId, name }: { accountId: AccountId; name: string }) =>
      apiPatch<MyAccount>(`/my/accounts/${accountId}`, { name }),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useArchiveAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: AccountId) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/archive`),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useUnarchiveAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: AccountId) =>
      apiPost<MyAccount>(`/my/accounts/${accountId}/unarchive`),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useDeleteAccount() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: AccountId) =>
      apiDelete<{ account_id: AccountId; deleted: boolean }>(
        `/my/accounts/${accountId}`,
      ),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useBindAccount(agentId: AgentId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (input: { account_id: AccountId; is_default?: boolean }) =>
      apiPost<BindAccountResult>(`/my/agents/${agentId}/accounts`, input),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useBindAccountToAgent() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, accountId }: { agentId: AgentId; accountId: AccountId }) =>
      apiPost<BindAccountResult>(`/my/agents/${agentId}/accounts`, { account_id: accountId }),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useUnbindAccount(agentId: AgentId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: AccountId) =>
      apiDelete<{ binding: AgentAccountBinding; promoted_default_account_id: AccountId | null }>(
        `/my/agents/${agentId}/accounts/${accountId}`,
      ),
    onSuccess: () => invalidateAll(queryClient),
  });
}

export function useSetDefaultAccount(agentId: AgentId) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (accountId: AccountId) =>
      apiPost<AgentAccountBinding>(
        `/my/agents/${agentId}/accounts/${accountId}/default`,
      ),
    onSuccess: () => invalidateAll(queryClient),
  });
}
