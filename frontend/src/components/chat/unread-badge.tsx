import { cn } from "@/lib/utils";

/**
 * 未读角标（`docs/chat-ui.md` §2.4：1–99 显示数字，>99 显示 99+）。
 *
 * 全项目唯一实现：身份栏与会话列表都渲染这一个组件，未读口径不会各写一份。
 * 只负责「长什么样」，位置由调用方用 `className` 贴到头像角上。
 */
export function UnreadBadge({
  count,
  className,
}: {
  count: number;
  className?: string;
}) {
  if (count <= 0) return null;
  return (
    <span
      aria-label={`${count} 条未读`}
      className={cn(
        "flex h-4 min-w-4 items-center justify-center rounded-full bg-destructive px-1 text-[10px] font-medium leading-4 text-destructive-foreground",
        className,
      )}
    >
      {count > 99 ? "99+" : count}
    </span>
  );
}
