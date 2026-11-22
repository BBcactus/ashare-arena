import { Bell } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";

import { NotificationRow } from "@/components/notification/notification-row";
import { ErrorState, EmptyState, TableSkeleton } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetTrigger,
} from "@/components/ui/sheet";
import {
  useMarkNotificationRead,
  useNotifications,
  useUnreadCount,
} from "@/lib/notification-queries";
import { useSession } from "@/lib/user-queries";
import { cn } from "@/lib/utils";

/**
 * 顶部铃铛：未读数红点 + 最近 20 条抽屉。
 *
 * 红点颜色就是优先级：有 P0 未读用 `destructive`，否则用 `primary`——
 * 不看文案也知道「有没有必须现在处理的事」。
 */
export function NotificationBell() {
  const [open, setOpen] = useState(false);
  const token = useSession();
  const unread = useUnreadCount();
  const list = useNotifications({ pageSize: 20 });
  const markRead = useMarkNotificationRead();

  // 没登录就没有收件人：不渲染，避免空铃铛永远零
  if (!token) return null;

  const total = unread.data?.total ?? 0;
  const urgent = Number(unread.data?.by_severity["0"] ?? 0) > 0;

  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          aria-label={total > 0 ? `通知（${total} 条未读）` : "通知"}
          className="relative"
        >
          <Bell />
          {total > 0 ? (
            <span
              className={cn(
                "absolute right-1.5 top-1.5 size-2 rounded-full",
                urgent ? "bg-destructive" : "bg-primary"
              )}
            />
          ) : null}
        </Button>
      </SheetTrigger>
      <SheetContent side="right" className="flex w-full flex-col p-0 sm:max-w-md">
        <SheetHeader className="border-b px-4 py-3 text-left">
          <SheetTitle className="text-sm">
            通知{total > 0 ? ` · ${total} 未读` : ""}
          </SheetTitle>
        </SheetHeader>

        <ScrollArea className="flex-1">
          {list.isLoading ? (
            <div className="p-3">
              <TableSkeleton rows={4} />
            </div>
          ) : list.isError ? (
            <ErrorState message="通知加载失败" onRetry={() => void list.refetch()} />
          ) : (list.data?.items.length ?? 0) === 0 ? (
            <EmptyState message="还没有通知" />
          ) : (
            list.data?.items.map((item) => (
              <NotificationRow
                key={item.id}
                item={item}
                compact
                onRead={(id) => markRead.mutate(id)}
              />
            ))
          )}
        </ScrollArea>

        <div className="border-t p-2">
          <Button asChild variant="ghost" className="w-full" size="sm">
            <Link to="/notifications" onClick={() => setOpen(false)}>
              查看全部
            </Link>
          </Button>
        </div>
      </SheetContent>
    </Sheet>
  );
}
