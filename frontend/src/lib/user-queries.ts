/**
 * 登录态相关的查询 hooks。
 * queryKey 约定：['user', resource]、['user', 'agents']。
 */
import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useAuthStore } from "@/lib/auth-storage";
import {
  createMyAgent,
  fetchMe,
  fetchMyAgents,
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
    staleTime: 30_000,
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
