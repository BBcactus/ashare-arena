import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  approveConfigRequest,
  fetchConfigRequests,
  rejectConfigRequest,
  type ConfigRequestStatus,
} from "@/lib/config-requests-api";
import { useSession } from "@/lib/user-queries";

export const CONFIG_REQUESTS_KEY = ["user", "config-requests"] as const;

export function useConfigRequests(status: ConfigRequestStatus) {
  const token = useSession();
  return useQuery({
    queryKey: [...CONFIG_REQUESTS_KEY, status],
    queryFn: () => fetchConfigRequests(status),
    staleTime: 15_000,
    refetchInterval: status === "pending" ? 30_000 : false,
    enabled: Boolean(token),
    retry: false,
  });
}

export function useApproveConfigRequest() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: approveConfigRequest,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: CONFIG_REQUESTS_KEY }),
  });
}

export function useRejectConfigRequest() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, note }: { id: string; note: string }) => rejectConfigRequest(id, note),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: CONFIG_REQUESTS_KEY }),
  });
}
