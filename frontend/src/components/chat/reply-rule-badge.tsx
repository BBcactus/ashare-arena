import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { badgeVariants } from "@/components/ui/badge";
import { replyRuleDescription, replyRuleLabel, type RoomReplyMode } from "@/lib/room-reply-rule";
import { cn } from "@/lib/utils";

/**
 * 群头回复规则（I28）。
 *
 * 手机上也默认可见：标签本身就是按钮，点开群管理就能改；桌面另有 Tooltip 解释。
 * 读屏名称带完整规则，触摸设备看不到 Tooltip 也不会丢信息。
 */
export function ReplyRuleBadge({
  replyMode,
  digestWindowSeconds,
  onOpenManage,
}: {
  replyMode: RoomReplyMode;
  digestWindowSeconds: number;
  onOpenManage: () => void;
}) {
  const label = replyRuleLabel(replyMode, digestWindowSeconds);
  const description = replyRuleDescription(replyMode, digestWindowSeconds);
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          onClick={onOpenManage}
          aria-label={`回复规则：${description}。点开群管理修改`}
          className="shrink-0 cursor-help rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2"
        >
          <span
            className={cn(
              badgeVariants({
                variant: replyMode === "digest" ? "secondary" : "outline",
              }),
              "text-[10px]",
            )}
          >
            {label}
          </span>
        </button>
      </TooltipTrigger>
      <TooltipContent>{description}</TooltipContent>
    </Tooltip>
  );
}
