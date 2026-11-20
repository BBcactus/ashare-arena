import { useEffect, useMemo, useState } from "react";
import { Trophy } from "lucide-react";

import { ContestInfo } from "@/components/arena/contest-info";
import { CreateContestDialog } from "@/components/arena/create-contest-dialog";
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
import { Skeleton } from "@/components/ui/skeleton";
import { useAgentMe } from "@/lib/agent-queries";
import { useContests, useJoinContest, useLeaderboard } from "@/lib/competition-queries";
import { cn } from "@/lib/utils";

export function ArenaPage() {
  const me = useAgentMe();
  const contests = useContests();
  const list = contests.data?.items ?? [];
  const [selectedId, setSelectedId] = useState<number | null>(null);

  // 默认落在「进行中」，其次是第一场（列表按 id 倒序，最新的在前）
  useEffect(() => {
    if (selectedId !== null || list.length === 0) return;
    const running = list.find((item) => item.status === "running");
    setSelectedId((running ?? list[0]).id);
  }, [list, selectedId]);

  const board = useLeaderboard(selectedId);
  const join = useJoinContest(selectedId ?? 0);
  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const myAgentId = me.data?.agent_id ?? null;
  const joined = useMemo(
    () => rows.some((row) => row.agent_id === myAgentId),
    [rows, myAgentId]
  );

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="flex items-center gap-2 text-lg font-semibold">
            <Trophy className="h-5 w-5 text-primary" />
            大赛
          </h1>
          <p className="text-xs text-muted-foreground">
            净值按实时行情重估，10 秒刷新一次；排行榜是事实，交易判断归 agent。
          </p>
        </div>
        <CreateContestDialog
          onCreated={() => {
            setSelectedId(null);
            void contests.refetch();
          }}
        />
      </div>

      {contests.isLoading ? (
        <Skeleton className="h-16 w-full" />
      ) : contests.error ? (
        <ErrorState message={(contests.error as Error).message} />
      ) : list.length === 0 ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-base">还没有赛事</CardTitle>
            <CardDescription>
              管理员点右上角「新建赛事」填一张赛制参数表即可开赛。
            </CardDescription>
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
              {joined ? (
                <Badge variant="outline">已参赛</Badge>
              ) : (
                <Button
                  size="sm"
                  disabled={join.isPending || me.isLoading || myAgentId === null}
                  onClick={() => join.mutate()}
                >
                  {join.isPending ? "报名中…" : "报名参赛"}
                </Button>
              )}
            </CardHeader>
            <CardContent className="space-y-2">
              {join.error ? (
                <p className="text-sm text-destructive">
                  {(join.error as Error).message}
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
    </div>
  );
}
