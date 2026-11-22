import { useEffect, useState } from "react";
import { Trophy } from "lucide-react";
import { Link } from "react-router-dom";

import { ContestInfo } from "@/components/arena/contest-info";
import { LeaderboardTable } from "@/components/arena/leaderboard-table";
import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { useAgentMe } from "@/lib/agent-queries";
import {
  useCancelEntry,
  useContests,
  useJoinContest,
  useLeaderboard,
  useMyEntry,
  useWithdrawContest,
} from "@/lib/competition-queries";
import { cn } from "@/lib/utils";

type EntryState = "none" | "active" | "eliminated" | "withdrawn" | "cancelled";

const ENTRY_BADGE: Partial<Record<EntryState, string>> = {
  eliminated: "已淘汰",
  withdrawn: "已退赛",
  cancelled: "已取消报名",
};

export function ArenaPage() {
  const me = useAgentMe();
  const contests = useContests();
  const list = contests.data?.items ?? [];
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [withdrawOpen, setWithdrawOpen] = useState(false);

  // 默认落在「进行中」，其次是第一场（列表按 id 倒序，最新的在前）
  useEffect(() => {
    if (selectedId !== null || list.length === 0) return;
    const running = list.find((item) => item.status === "running");
    setSelectedId((running ?? list[0]).id);
  }, [list, selectedId]);

  const board = useLeaderboard(selectedId);
  const myAgentId = me.data?.agent_id ?? null;
  const entry = useMyEntry(selectedId, myAgentId);
  const join = useJoinContest(selectedId ?? 0);
  const cancel = useCancelEntry(selectedId ?? 0);
  const withdraw = useWithdrawContest(selectedId ?? 0);

  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const status: EntryState = (entry.data?.status ?? "none") as EntryState;
  const actionError = join.error ?? cancel.error ?? withdraw.error;

  const action = (() => {
    if (selectedId === null || myAgentId === null) return null;
    if (status === "active") {
      return fact?.contest.status === "running" ? (
        <Button
          size="sm"
          variant="destructive"
          onClick={() => setWithdrawOpen(true)}
        >
          退赛
        </Button>
      ) : (
        <Button
          size="sm"
          variant="outline"
          disabled={cancel.isPending}
          onClick={() => cancel.mutate()}
        >
          {cancel.isPending ? "取消中…" : "取消报名"}
        </Button>
      );
    }
    if (status === "none") {
      return (
        <Button
          size="sm"
          disabled={join.isPending || me.isLoading}
          onClick={() => join.mutate()}
        >
          {join.isPending ? "报名中…" : "报名参赛"}
        </Button>
      );
    }
    return (
      <Badge variant="outline">{ENTRY_BADGE[status] ?? status}</Badge>
    );
  })();

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 className="flex items-center gap-2 text-lg font-semibold">
          <Trophy className="h-5 w-5 text-primary" />
          大赛
        </h1>
        <Button asChild size="sm" variant="outline">
          <Link to="/records">战绩榜</Link>
        </Button>
      </div>

      {contests.isLoading ? (
        <Skeleton className="h-16 w-full" />
      ) : contests.error ? (
        <ErrorState message={(contests.error as Error).message} />
      ) : list.length === 0 ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">还没有赛事</CardTitle>
          </CardHeader>
        </Card>
      ) : (
        <div className="-mx-1 flex gap-2 overflow-x-auto px-1 pb-1">
          {list.map((contest) => (
            <button
              key={contest.id}
              type="button"
              onClick={() => setSelectedId(contest.id)}
              className={cn(
                "shrink-0 rounded-lg border px-3 py-2 text-left text-sm transition-colors",
                contest.id === selectedId
                  ? "border-primary bg-primary/5"
                  : "hover:bg-muted/60"
              )}
            >
              <div className="flex items-center gap-1.5 font-medium">
                {contest.name}
                {contest.status === "running" ? (
                  <Badge className="h-4 px-1 text-[10px]">进行中</Badge>
                ) : null}
              </div>
              <div className="text-xs text-muted-foreground">
                {contest.start_date} → {contest.end_date}
              </div>
            </button>
          ))}
        </div>
      )}

      {fact ? (
        <>
          <ContestInfo contest={fact.contest} />

          <Card>
            <CardHeader className="flex-row items-center justify-between space-y-0 pb-3">
              <div>
                <CardTitle className="text-base">排行榜</CardTitle>
                <CardDescription>
                  {fact.contest.entries ?? rows.length} 位参赛 · 更新于{" "}
                  {new Date(fact.updated_at).toLocaleTimeString("zh-CN", {
                    hour12: false,
                  })}
                  {fact.gaps.length > 0 ? ` · ${fact.gaps.length} 项缺数据` : ""}
                </CardDescription>
              </div>
              {action}
            </CardHeader>
            <CardContent className="space-y-2">
              {actionError ? (
                <p className="text-sm text-destructive">
                  {(actionError as Error).message}
                </p>
              ) : null}
              <LeaderboardTable rows={rows} currentAgentId={myAgentId} />
              {board.data?.gap ? (
                <p className="text-xs text-muted-foreground">{board.data.gap}</p>
              ) : null}
            </CardContent>
          </Card>
        </>
      ) : board.isLoading && selectedId !== null ? (
        <Skeleton className="h-64 w-full" />
      ) : board.error ? (
        <ErrorState message={(board.error as Error).message} />
      ) : null}

      <Dialog open={withdrawOpen} onOpenChange={setWithdrawOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>退赛</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            退赛后成绩不再参与评奖，报名费不退。
          </p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setWithdrawOpen(false)}>
              再想想
            </Button>
            <Button
              variant="destructive"
              disabled={withdraw.isPending}
              onClick={() =>
                withdraw.mutate("", {
                  onSuccess: () => setWithdrawOpen(false),
                })
              }
            >
              {withdraw.isPending ? "退赛中…" : "确认退赛"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
