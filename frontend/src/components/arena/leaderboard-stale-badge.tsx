import { useState } from "react";
import { Badge } from "@/components/ui/badge";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import type { LeaderboardRow } from "@/lib/competition-types";
import { leaderboardStale } from "@/lib/leaderboard-stale";

const BADGE_CLASS =
  "h-4 border-transparent bg-amber-500/10 px-1 text-[10px] text-amber-700 dark:text-amber-400";

/** 触发器必须有键盘目标；`role="button"` + `tabIndex=0` 让 Tab 焦点能打开浮层。 */
const TRIGGER_CLASS =
  "inline-flex rounded focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";

/** 浮层必须被视口宽度约束并允许断行；代码串用 `break-all` 兜住超长 token。 */
export const STALE_TOOLTIP_CONTENT_CLASS =
  "max-w-[min(90vw,28rem)] whitespace-normal break-words";
export const STALE_TOOLTIP_TEXT_CLASS = "break-all";

/**
 * 排行榜行的「估值降级」徽标。Provider 由榜单外层统一提供（避免每行一个 context）；
 * `defaultOpen` 仅供 SSR/测试显式展开浮层，业务调用点不要传。
 */
export function LeaderboardStaleBadge({
  row,
  defaultOpen = false,
}: {
  row: Pick<LeaderboardRow, "stale" | "stale_codes" | "equity">;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  const stale = leaderboardStale(row);
  if (!stale.show) return null;

  const badge = <Badge className={BADGE_CLASS}>{stale.label}</Badge>;
  if (!stale.detail) return badge;

  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger asChild>
        <span
          role="button"
          tabIndex={0}
          aria-label={stale.detail}
          className={TRIGGER_CLASS}
          onClick={() => setOpen((value) => !value)}
        >
          {badge}
        </span>
      </TooltipTrigger>
      <TooltipContent className={STALE_TOOLTIP_CONTENT_CLASS}>
        <span className={STALE_TOOLTIP_TEXT_CLASS}>{stale.detail}</span>
      </TooltipContent>
    </Tooltip>
  );
}
