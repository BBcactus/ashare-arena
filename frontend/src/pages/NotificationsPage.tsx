import { PageHeader } from "@/components/layout/page-header";
import { useSearchParams } from "react-router-dom";

import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { NotificationRow } from "@/components/notification/notification-row";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Pagination } from "@/components/ui/pagination";
import {
  NOTIFICATION_KINDS,
  type NotificationItem,
} from "@/lib/notification-types";
import {
  useMarkAllNotificationsRead,
  useMarkNotificationRead,
  useNotifications,
  useUnreadCount,
} from "@/lib/notification-queries";
import { cn } from "@/lib/utils";
import { parseNotificationsView, nextViewParams } from "@/lib/view-params";

const PAGE_SIZE = 20;

/** 筛选项：全部 + 四类模板（`docs/notification.md` §6.2）。 */
const KIND_FILTERS = [{ value: null, label: "全部" }, ...NOTIFICATION_KINDS];

export function NotificationsPage() {
  const [searchParams, setSearchParams] = useSearchParams();
  const { page, unreadOnly, kind } = parseNotificationsView(searchParams);

  function patch(next: Record<string, string | null>) {
    const target = nextViewParams(next);
    if (!target) return;
    setSearchParams(target);
  }

  const list = useNotifications({ unreadOnly, kind, page, pageSize: PAGE_SIZE });
  const unread = useUnreadCount();
  const markRead = useMarkNotificationRead();
  const markAll = useMarkAllNotificationsRead();

  const items: NotificationItem[] = list.data?.items ?? [];
  // 「全部已读」看的是全量未读数，不是本页——本页全已读不代表别的页没有
  const totalUnread = unread.data?.total ?? 0;

  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <>
            通知
            {list.data ? (
              <span className="ml-2 text-xs font-normal text-muted-foreground">
                {list.data.total} 条
              </span>
            ) : null}
          </>
        }
        actions={
          <>
            <Button
              variant="outline"
              size="sm"
              disabled={markAll.isPending || totalUnread === 0}
              onClick={() => markAll.mutate()}
            >
              全部已读
            </Button>
          </>
        }
      />

      <div className="flex flex-wrap items-center gap-1">
        <Button
          size="sm"
          variant={unreadOnly ? "secondary" : "ghost"}
          onClick={() => patch({ unread: unreadOnly ? null : "1", page: null })}
        >
          未读
        </Button>
        <span className="mx-1 h-4 w-px bg-border" />
        {KIND_FILTERS.map((filter) => (
          <Button
            key={filter.value ?? "all"}
            size="sm"
            variant={kind === filter.value ? "secondary" : "ghost"}
            className={cn(kind === filter.value && "font-medium")}
            onClick={() => patch({ kind: filter.value, page: null })}
          >
            {filter.label}
          </Button>
        ))}
      </div>

      <Card>
        <CardContent>
          <div className="-mx-4 -mb-4">
            {list.isLoading ? (
              <div className="p-3">
                <TableSkeleton rows={6} />
              </div>
            ) : list.isError ? (
              <ErrorState message="通知加载失败" onRetry={() => void list.refetch()} />
            ) : items.length === 0 ? (
              <EmptyState message={unreadOnly ? "没有未读通知" : "还没有通知"} />
            ) : (
              items.map((item) => (
                <NotificationRow
                  key={item.id}
                  item={item}
                  onRead={(id) => markRead.mutate(id)}
                />
              ))
            )}
          </div>
        </CardContent>
      </Card>

      {list.data && list.data.total > PAGE_SIZE ? (
        <Pagination
          pagination={list.data}
          onChange={(next) => patch({ page: next === 1 ? null : String(next) })}
          unit="条"
        />
      ) : null}
    </div>
  );
}
