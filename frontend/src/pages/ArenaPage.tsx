import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useEffect, useMemo, useState } from "react";
import { Bot, Trophy } from "lucide-react";
import { Link } from "react-router-dom";

import { ContestDispatchCard } from "@/components/arena/contest-dispatch-card";
import { ContestInfo } from "@/components/arena/contest-info";
import { ContestPromptCard } from "@/components/arena/contest-prompt-card";
import { LeaderboardTable } from "@/components/arena/leaderboard-table";
import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Skeleton } from "@/components/ui/skeleton";
import {
  useCancelEntry,
  useContestAnnouncements,
  useContests,
  useJoinContest,
  useLeaderboard,
  useMyEntries,
  useWithdrawContest,
} from "@/lib/competition-queries";
import { useMyAgents } from "@/lib/user-queries";
import { cn } from "@/lib/utils";
import { ENTRY_STATUS_LABEL, labelOf, type EntryState } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

export function ArenaPage() {
  const agentsQuery = useMyAgents();
  const myAgents = useMemo(
    () => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at),
    [agentsQuery.data]
  );
  const myAgentIds = useMemo(
    () => myAgents.map((agent) => agent.agent_id),
    [myAgents]
  );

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
  const announcements = useContestAnnouncements(selectedId);
  const entries = useMyEntries(selectedId, myAgentIds);
  const join = useJoinContest(selectedId ?? 0);
  const cancel = useCancelEntry(selectedId ?? 0);
  const withdraw = useWithdrawContest(selectedId ?? 0);

  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  // 下发状态里可能有不参赛榜单的 agent（退赛/未结算），名字取不到就退回 `#id`
  const agentNames = useMemo(
    () =>
      Object.fromEntries(
        (fact?.items ?? []).map((row) => [row.agent_id, row.agent_name])
      ),
    [fact]
  );

  // 用户视角：每个 agent 各自的报名状态，报名/退赛都要指定替哪个 agent 操作
  const statusOf = (agentId: AgentId): EntryState => {
    const index = myAgentIds.indexOf(agentId);
    const status = index >= 0 ? entries[index]?.data?.status : null;
    return (status ?? "none") as EntryState;
  };
  const entriesPending = entries.some((entry) => entry.isPending);

  const [targetId, setTargetId] = useState<AgentId | null>(null);
  const enteredId = myAgents.find(
    (agent) => statusOf(agent.agent_id) === "active"
  )?.agent_id;
  const target =
    myAgents.find(
      (agent) => agent.agent_id === (targetId ?? enteredId ?? myAgentIds[0])
    ) ?? null;
  const targetStatus: EntryState = target ? statusOf(target.agent_id) : "none";
  const actionError = join.error ?? cancel.error ?? withdraw.error;

  const action = (() => {
    if (selectedId === null || target === null) return null;
    const button = (() => {
      if (targetStatus === "active") {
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
            onClick={() => cancel.mutate(target.agent_id)}
          >
            {cancel.isPending ? "取消中…" : "取消报名"}
          </Button>
        );
      }
      if (targetStatus === "none") {
        return (
          <Button
            size="sm"
            disabled={join.isPending || entriesPending}
            onClick={() => join.mutate(target.agent_id)}
          >
            {join.isPending ? "报名中…" : "报名参赛"}
          </Button>
        );
      }
      return (
        <Badge variant="outline" title={targetStatus}>
          {labelOf(ENTRY_STATUS_LABEL, targetStatus)}
        </Badge>
      );
    })();

    return (
      <div className="flex items-center gap-2">
        {myAgents.length > 1 ? (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button variant="outline" size="sm" className="gap-2">
                <Bot className="size-4" />
                <span className="max-w-[140px] truncate">{target.name}</span>
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="w-56">
              <DropdownMenuLabel>参赛情况</DropdownMenuLabel>
              <DropdownMenuSeparator />
              <DropdownMenuRadioGroup
                value={String(target.agent_id)}
                onValueChange={(value) => setTargetId(value)}
              >
                {myAgents.map((agent) => (
                  <DropdownMenuRadioItem
                    key={agent.agent_id}
                    value={String(agent.agent_id)}
                    className="gap-2"
                  >
                    <span className="min-w-0 flex-1 truncate">{agent.name}</span>
                    <span className="text-xs text-muted-foreground">
                      {labelOf(ENTRY_STATUS_LABEL, statusOf(agent.agent_id))}
                    </span>
                  </DropdownMenuRadioItem>
                ))}
              </DropdownMenuRadioGroup>
            </DropdownMenuContent>
          </DropdownMenu>
        ) : null}
        {button}
      </div>
    );
  })();

  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <span className="inline-flex items-center gap-2">
            <Trophy className="h-5 w-5 text-primary" />
            大赛
          </span>
        }
        actions={
          <>
            <Button asChild size="sm" variant="outline">
              <Link to="/records">战绩榜</Link>
            </Button>
          </>
        }
      />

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

          <ContestPromptCard contest={fact.contest} />

          <ContestDispatchCard
            fact={announcements.data ?? null}
            agentNames={agentNames}
            loading={announcements.isLoading}
            error={announcements.error}
            onRetry={() => void announcements.refetch()}
          />

          <Card>
            <CardHeaderRow>
              <div>
                <CardTitle className="text-base">排行榜</CardTitle>
                <CardDescription>
                  {fact.contest.entries ?? rows.length} 位参赛 · 更新于{" "}
                  {formatBeijingTime(fact.updated_at, { seconds: true })}
                  {fact.gaps.length > 0 ? ` · ${fact.gaps.length} 项缺数据` : ""}
                </CardDescription>
              </div>
              {action}
            </CardHeaderRow>
            <CardContent className="space-y-2">
              {actionError ? (
                <p className="text-sm text-destructive">
                  {(actionError as Error).message}
                </p>
              ) : null}
              <LeaderboardTable rows={rows} myAgentIds={myAgentIds} />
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
              disabled={withdraw.isPending || target === null}
              onClick={() => {
                if (target === null) return;
                withdraw.mutate(
                  { reason: "", agentId: target.agent_id },
                  { onSuccess: () => setWithdrawOpen(false) }
                );
              }}
            >
              {withdraw.isPending ? "退赛中…" : "确认退赛"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
