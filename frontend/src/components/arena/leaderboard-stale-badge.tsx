import { Badge } from "@/components/ui/badge";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import type { LeaderboardRow } from "@/lib/competition-types";
import { leaderboardStale } from "@/lib/leaderboard-stale";

const BADGE_CLASS =
  "h-4 border-transparent bg-amber-500/10 px-1 text-[10px] text-amber-700 dark:text-amber-400";

/** 排行榜行的「行情降级」徽标；自带 TooltipProvider，调用点无需再包。 */
export function LeaderboardStaleBadge({
  row,
}: {
  row: Pick<LeaderboardRow, "stale" | "stale_codes">;
}) {
  const stale = leaderboardStale(row);
  if (!stale.show) return null;

  const badge = (
    <Badge className={BADGE_CLASS} aria-label={stale.detail ?? stale.label}>
      {stale.label}
    </Badge>
  );
  if (!stale.detail) return badge;

  return (
    <TooltipProvider delayDuration={200}>
      <Tooltip>
        <TooltipTrigger asChild>
          <span className="inline-flex">{badge}</span>
        </TooltipTrigger>
        <TooltipContent>{stale.detail}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}