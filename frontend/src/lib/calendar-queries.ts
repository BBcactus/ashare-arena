/**
 * 日历查询 hook。queryKey 约定：`['user', 'calendar', from, to, agentId]`——
 * `agentId` 进 key，切「全部 / 某个 agent」各查各的，不共用缓存。
 */
import { useQuery } from "@tanstack/react-query";

import { fetchCalendar } from "@/lib/calendar-api";
import { useAuthStore } from "@/lib/auth-storage";

export function useCalendar(from: string, to: string, agentId: number | null) {
  const token = useAuthStore((state) => state.token);
  return useQuery({
    queryKey: ["user", "calendar", from, to, agentId],
    queryFn: () => fetchCalendar(from, to, agentId),
    enabled: Boolean(token),
    retry: false,
    staleTime: 30_000,
  });
}
