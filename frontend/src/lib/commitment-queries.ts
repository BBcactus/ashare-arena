import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  cancelAgentCommitment,
  fetchAgentCommitments,
  rescheduleAgentCommitment,
  type RescheduleInput,
} from "@/lib/commitment-api";
import type { AgentId } from "@/lib/identity-ids";
import { useSession } from "@/lib/user-queries";

export function useAgentCommitments(agentId: AgentId | null) {
  const token = useSession();
  return useQuery({
    queryKey: ["user", "agent", agentId, "commitments"],
    queryFn: () => fetchAgentCommitments(agentId!),
    enabled: Boolean(token) && agentId != null,
    retry: false,
    staleTime: 15_000,
  });
}

export function useCancelCommitment(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (commitmentId: string) =>
      cancelAgentCommitment(agentId, commitmentId),
    onSuccess: () => {
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId, "commitments"],
      });
    },
  });
}

export function useRescheduleCommitment(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      commitmentId,
      input,
    }: {
      commitmentId: string;
      input: RescheduleInput;
    }) => rescheduleAgentCommitment(agentId, commitmentId, input),
    onSuccess: () => {
      void qc.invalidateQueries({
        queryKey: ["user", "agent", agentId, "commitments"],
      });
    },
  });
}
