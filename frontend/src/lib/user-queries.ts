/**
 * 登录态相关的查询 hooks。
 * queryKey 约定：['user', resource]、['user', 'agents']。
 */
import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useAuthStore } from "@/lib/auth-storage";
import {
  createMyAgent,
  fetchConnect,
  fetchMe,
  fetchMyAgents,
  fetchMyKeys,
  issueMyKey,
  issuePairingCode,
  revokeMyKey,
  type MyAgent,
} from "@/lib/user-auth";

export function useSession() {
  return useAuthStore((state) => state.token);
}

export function useUserMe() {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "me"],
    queryFn: fetchMe,
    enabled: Boolean(token),
    retry: false,
    staleTime: 60_000,
  });
}

export function useMyAgents() {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agents"],
    queryFn: fetchMyAgents,
    enabled: Boolean(token),
    retry: false,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

/**
 * 当前操作的 agent：优先用户手动选的；没有或已被删 → 退回第一个（active 优先，由后端排）。
 * 选中结果写回 store，所以刷新后仍停在同一个 agent。
 */
export function useSelectedAgent() {
  const agentId = useAuthStore((state) => state.agentId);
  const setAgentId = useAuthStore((state) => state.setAgentId);
  const query = useMyAgents();
  const agents: MyAgent[] = query.data?.items ?? [];
  const selected =
    agents.find((agent) => agent.agent_id === agentId) ?? agents[0] ?? null;

  useEffect(() => {
    if (selected && selected.agent_id !== agentId) {
      setAgentId(selected.agent_id);
    }
  }, [agentId, selected, setAgentId]);

  return { agent: selected, agents, ...query };
}

export function useCreateMyAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createMyAgent,
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "agents"] });
      void qc.invalidateQueries({ queryKey: ["user", "me"] });
      void qc.invalidateQueries({ queryKey: ["agent", "me"] });
    },
  });
}

export function useAgentConnect(agentId: number | null) {
  return useQuery({
    queryKey: ["user", "connect", agentId],
    queryFn: () => fetchConnect(agentId as number),
    enabled: agentId != null,
    staleTime: 60_000,
  });
}

export function useIssuePairingCode(agentId: number | null) {
  return useMutation({
    mutationFn: () => issuePairingCode(agentId as number),
  });
}

export function useMyKeys(agentId: number | null) {
  return useQuery({
    queryKey: ["user", "apikeys", agentId],
    queryFn: () => fetchMyKeys(agentId as number),
    enabled: agentId != null,
    staleTime: 30_000,
  });
}

export function useIssueMyKey(agentId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (name?: string) => issueMyKey(agentId as number, name),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "apikeys"] });
    },
  });
}

export function useRevokeMyKey(agentId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: number) => revokeMyKey(keyId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "apikeys", agentId] });
    },
  });
}
