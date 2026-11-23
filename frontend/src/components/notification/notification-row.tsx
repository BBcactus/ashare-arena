import { Check } from "lucide-react";

import { Button } from "@/components/ui/button";
import { formatTime } from "@/lib/format";
import { kindLabel, severityBorder, type NotificationItem } from "@/lib/notification-types";
import { formatBeijingMonthDay } from "@/lib/time";
import { cn } from "@/lib/utils";

function stamp(iso: string | null): string {
  if (!iso) return "-";
  return `${formatBeijingMonthDay(iso)} ${formatTime(iso)}`;
}

/** 一条通知：左边框 = 严重度，未读加粗，正文按行渲染（后端已排版好）。 */
export function NotificationRow({
  item,
  onRead,
  compact = false,
}: {
  item: NotificationItem;
  onRead?: (id: number) => void;
  compact?: boolean;
}) {
  const unread = item.read_at === null;
  return (
    <div
      className={cn(
        "flex items-start gap-2 border-b px-3 py-2.5 last:border-b-0",
        severityBorder(item.severity)
      )}
    >
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline justify-between gap-2">
          <span className={cn("truncate text-sm", unread && "font-medium")}>
            {item.title}
          </span>
          <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
            {compact ? formatTime(item.created_at) : stamp(item.created_at)}
          </span>
        </div>
        <p className="mt-1 whitespace-pre-line text-xs leading-relaxed text-muted-foreground">
          {item.body}
        </p>
      </div>
      {unread && onRead ? (
        <Button
          variant="ghost"
          size="icon"
          className="size-6 shrink-0 text-muted-foreground"
          aria-label="标为已读"
          title={`${kindLabel(item.kind)} · 标为已读`}
          onClick={() => onRead(item.id)}
        >
          <Check className="size-3.5" />
        </Button>
      ) : null}
    </div>
  );
}
