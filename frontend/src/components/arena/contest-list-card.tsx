import { Link } from "react-router-dom";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import type { Contest } from "@/lib/competition-types";
import { contestStatusLabel } from "@/lib/arena-view";
import { formatAmount } from "@/lib/format";
export function ContestListCard({ contest }: { contest: Contest }) {
  return (
    <Card className="relative transition-colors hover:border-primary/40">
      <CardContent className="space-y-4">
        <Link
          to={`/arena/${contest.id}`}
          className="block space-y-2 hover:underline after:absolute after:inset-0 after:rounded-xl"
        >
          <span className="flex flex-wrap items-center justify-between gap-2 font-semibold">
            {contest.name}
            <Badge variant="outline">
              {contestStatusLabel(contest.status)}
            </Badge>
          </span>
          <span className="block text-xs text-muted-foreground">
            {contest.start_date} → {contest.end_date}
          </span>
        </Link>
        <div className="grid grid-cols-2 gap-3 text-xs">
          <div className="text-muted-foreground">
            奖金池{" "}
            <span className="block text-sm font-medium text-foreground">
              ¥{formatAmount(contest.prize_pool)}
            </span>
          </div>
          <div className="text-muted-foreground">
            已报名{" "}
            <span className="block text-sm font-medium text-foreground">
              {contest.entries ?? "—"} 位
            </span>
          </div>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Button size="sm" variant="outline" asChild>
            <Link className="relative z-10" to={`/arena/${contest.id}`}>详情 / 报名</Link>
          </Button>
          <Link
            to={`/arena/${contest.id}/leaderboard`}
            className="relative z-10 text-xs text-muted-foreground hover:text-foreground hover:underline"
          >
            战绩排行榜 ↗
          </Link>
        </div>
      </CardContent>
    </Card>
  );
}
