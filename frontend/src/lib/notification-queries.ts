/**
 * 通知查询/变更（TanStack Query）：收件箱 / 未读数 / 已读。
 * queryKey 约定：['notification', resource, ...params]。
 *
 * 未读数 30s 轮询一次——铃铛要新鲜，但 5s 那种节奏会把后端打爆；
 * 已读类 mutation 成功后失效 `['notification']` 前缀，列表与铃铛一起刷新。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type { NotificationListFact, UnreadCountFact } from "@/lib/notification-types";
import { useSession } from "@/lib/user-queries";

export const UNREAD_POLL_MS = 30_000;

export function useNotifications(params?: {
  unreadOnly?: boolean;
  kind?: string | null;
  page?: number;
  pageSize?: number;
}) {
  const token = useSession();
  const page = params?.page ?? 1;
  const pageSize = params?.pageSize ?? 20;
  const kind = params?.kind ?? null;
  const unreadOnly = params?.unreadOnly ?? false;
  return useQuery({
    queryKey: ["notification", "list", unreadOnly, kind, page, pageSize],
    queryFn: () =>
      apiGet<NotificationListFact>("/my/notifications", {
        unread_only: unreadOnly,
        kind: kind ?? undefined,
        page,
        page_size: pageSize,
      }),
    enabled: Boolean(token),
    staleTime: 15_000,
  });
}

export function useUnreadCount() {
  const token = useSession();
  return useQuery({
    queryKey: ["notification", "unread-count"],
    queryFn: () => apiGet<UnreadCountFact>("/my/notifications/unread-count"),
    enabled: Boolean(token),
    refetchInterval: UNREAD_POLL_MS,
    staleTime: UNREAD_POLL_MS,
  });
}

export function useMarkNotificationRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: number) =>
      apiPost<{ id: number; read_at: string | null }>(
        `/my/notifications/${id}/read`
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["notification"] });
    },
  });
}

export function useMarkAllNotificationsRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiPost<{ updated: number }>("/my/notifications/read-all"),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["notification"] });
    },
  });
}
