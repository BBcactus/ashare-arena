import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import type { Contest } from "@/lib/competition-types";
import { contestStatusLabel } from "@/lib/arena-view";
import { cn } from "@/lib/utils";
import type { ReactNode } from "react";

export function ContestListCard({ contest, rank, selected, action, onSelect }: {
  contest: Contest;
  rank: number | null;
  selected: boolean;
  action?: ReactNode;
  onSelect: () => void;
}) {
  return <Card className={cn("transition-colors", selected && "border-primary bg-primary/5")}>
    <CardContent className="flex flex-wrap items-center gap-x-4 gap-y-2">
      <button type="button" onClick={onSelect} className="min-w-0 flex-1 text-left">
        <span className="flex flex-wrap items-center gap-2 font-medium">{contest.name}<Badge variant="outline">{contestStatusLabel(contest.status)}</Badge></span>
        <span className="mt-1 block text-xs text-muted-foreground">{contest.start_date} → {contest.end_date}</span>
      </button>
      <div className="min-w-20 text-sm"><span className="text-xs text-muted-foreground">我的名次</span><div className="font-medium tabular-nums">{rank == null ? "未报名" : `第 ${rank} 名`}</div></div>
      {action ? <div className="shrink-0">{action}</div> : <Button type="button" size="sm" variant="outline" onClick={onSelect}>查看详情</Button>}
    </CardContent>
  </Card>;
}
