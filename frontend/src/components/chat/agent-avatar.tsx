import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { UnreadBadge } from "@/components/chat/unread-badge";
import { cn } from "@/lib/utils";

export interface AgentAvatarProps {
  /** agent / 群聊名字，没有 `icon` 时取首字当头像 */
  name: string;
  /** 群聊等场景用图标代替首字 */
  icon?: React.ReactNode;
  /** 不传则不画在线点（群聊行不需要） */
  online?: boolean;
  /** 执行端失联（item 204）：画红点，盖掉「在线/离线」的灰绿二选一 */
  lost?: boolean;
  /** 未读数，>0 时右上角画角标 */
  unread?: number;
  /** 头像右下角小角标（群聊人数） */
  cornerBadge?: React.ReactNode;
  cornerBadgeLabel?: string;
  /** md=36px（身份栏）、sm=32px（会话列表） */
  size?: "sm" | "md";
  className?: string;
}

/**
 * 头像 + 在线点 + 未读角标，身份栏与会话列表共用（`docs/chat-ui.md` §2.1/§2.4）。
 *
 * 角标挂在头像**外层的相对定位容器**上，不能放进 `Avatar` 里——Radix Avatar root
 * 带 `overflow-hidden`，会把角标裁掉。
 */
export function AgentAvatar({
  name,
  icon,
  online,
  lost = false,
  unread = 0,
  cornerBadge,
  cornerBadgeLabel,
  size = "sm",
  className,
}: AgentAvatarProps) {
  return (
    <span className={cn("relative inline-flex shrink-0", className)}>
      <Avatar className={size === "md" ? "size-9" : "size-8"}>
        <AvatarFallback
          className={cn(
            "text-xs font-semibold",
            online === false || online === undefined
              ? "bg-muted text-muted-foreground"
              : "bg-primary/10 text-primary",
          )}
        >
          {icon ?? name.slice(0, 1)}
        </AvatarFallback>
      </Avatar>
      {online === undefined && !lost ? null : (
        <span
          aria-label={lost ? "执行端失联" : online ? "在线" : "离线"}
          className={cn(
            "absolute bottom-0 right-0 size-2.5 rounded-full border-2 border-background",
            lost
              ? "bg-destructive"
              : online
                ? "bg-emerald-500"
                : "bg-muted-foreground/40",
          )}
        />
      )}
      <UnreadBadge count={unread} className="absolute -right-1 -top-1" />
      {cornerBadge ? (
        <span
          aria-label={cornerBadgeLabel}
          className="absolute -bottom-1 -right-1 flex min-w-4 items-center justify-center rounded-full border border-background bg-background px-1 text-[9px] font-medium leading-4 text-muted-foreground"
        >
          {cornerBadge}
        </span>
      ) : null}
    </span>
  );
}
