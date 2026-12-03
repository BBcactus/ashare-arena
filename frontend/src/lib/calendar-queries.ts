import { fetchCalendarPortfolio } from "@/lib/calendar-api";
import type { AgentId } from "@/lib/identity-ids";
/**
 * 日历查询 hook。queryKey 约定：`['user', 'calendar', from, to, agentId]`——
 * `agentId` 进 key，切「全部 / 某个 agent」各查各的，不共用缓存。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import {
  createOwnerCalendarEntry,
  deleteOwnerCalendarEntry,
  fetchCalendar,
  type OwnerCalendarEntryInput,
} from "@/lib/calendar-api";
import { useAuthStore } from "@/lib/auth-storage";

export function useCalendar(from: string, to: string, agentId: AgentId | null) {
  const token = useAuthStore((state) => state.token);
  return useQuery({
    queryKey: ["user", "calendar", from, to, agentId],
    queryFn: () => fetchCalendar(from, to, agentId),
    enabled: Boolean(token),
    retry: false,
    staleTime: 30_000,
  });
}

/**
 * 在日历上留一件事。成功后把所有日历视图失效：留的这条可能落在别的月份/别的 agent
 * 视图里，只刷当前 key 会留下一格看不到的东西。
 */
export function useCreateOwnerEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      input,
    }: {
      agentId: AgentId;
      input: OwnerCalendarEntryInput;
    }) => createOwnerCalendarEntry(agentId, input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "calendar"] });
    },
  });
}

/** 撤掉我留的一条（只有 `owner:` 来源能删）。 */
export function useDeleteOwnerEntry() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      agentId,
      agendaId,
    }: {
      agentId: AgentId;
      agendaId: number;
    }) => deleteOwnerCalendarEntry(agentId, agendaId),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["user", "calendar"] });
    },
  });
}


export function useCalendarPortfolio(day: string | null, agentId: AgentId | null) {
  const token = useAuthStore((state) => state.token);
  return useQuery({ queryKey: ["user", "calendar", "portfolio", day, agentId], queryFn: () => fetchCalendarPortfolio(day!, agentId), enabled: !!token && !!day, staleTime: 30_000, retry: false });
}
