/**
 * 登录态相关的查询 hooks。
 * queryKey 约定：['user', resource]、['user', 'agents']。
 */
import { useEffect } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useAuthStore } from "@/lib/auth-storage";
import {
  createMyAgent,
  deleteMyAgent,
  fetchAgentHistory,
  fetchConnect,
  fetchMe,
  fetchMyAgent,
  fetchMyAgents,
  fetchMyKeys,
  issueMyKey,
  issuePairingCode,
  revokeMyKey,
  unbindMyAgent,
  updateMyAgent,
  type AgentEngine,
  type MyAgent,
  type UpdateMyAgentInput,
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

/** 我的 agent（后端分页）：`page` 从 1 起，切页要重新请求，不做前端假分页。 */
export function useMyAgents(page = 1, pageSize = 20) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agents", page, pageSize],
    queryFn: () => fetchMyAgents(page, pageSize),
    enabled: Boolean(token),
    retry: false,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

/** 单个 agent 的详情（含历史条数/最近时间）；别人的 id 后端返 404。 */
export function useMyAgent(agentId: number | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId],
    queryFn: () => fetchMyAgent(agentId as number),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

/** 历史时间线（运行账 + 事件，后端分页、时间倒序）。 */
export function useAgentHistory(agentId: number | null, page = 1, pageSize = 20) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "history", page, pageSize],
    queryFn: () => fetchAgentHistory(agentId as number, page, pageSize),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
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

function useInvalidateAgents() {
  const qc = useQueryClient();
  return () => {
    void qc.invalidateQueries({ queryKey: ["user", "agents"] });
    void qc.invalidateQueries({ queryKey: ["user", "me"] });
    void qc.invalidateQueries({ queryKey: ["user", "apikeys"] });
  };
}

/** 改名 / 改 mandate：只改传了的字段，记忆与历史不动。 */
export function useUpdateMyAgent() {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: ({
      agentId,
      input,
    }: {
      agentId: number;
      input: UpdateMyAgentInput;
    }) => updateMyAgent(agentId, input),
    onSuccess: invalidate,
  });
}

/** 解绑引擎：吊销旧凭据，之后要重新配对才能接回任何 listener。 */
export function useUnbindMyAgent() {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (agentId: number) => unbindMyAgent(agentId),
    onSuccess: invalidate,
  });
}

/** 删除 agent（软删）：listener 收到 `agent.deleted` 会清本机目录并退出。 */
export function useDeleteMyAgent() {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (agentId: number) => deleteMyAgent(agentId),
    onSuccess: invalidate,
  });
}

export function useIssuePairingCode(agentId: number | null) {
  const invalidate = useInvalidateAgents();
  return useMutation({
    mutationFn: (engine?: AgentEngine) =>
      issuePairingCode(agentId as number, 24, engine),
    onSuccess: invalidate,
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
