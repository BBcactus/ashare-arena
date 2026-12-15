import { useMemo, useState } from "react";
import { Trophy } from "lucide-react";
import { Link, useParams } from "react-router-dom";
import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { ContestDispatchCard } from "@/components/arena/contest-dispatch-card";
import { ContestPromptCard } from "@/components/arena/contest-prompt-card";
import { ContestRuleSummary } from "@/components/arena/contest-rule-summary";
import { ContestLeaderboard } from "@/components/arena/contest-leaderboard";
import { MyContestAccount } from "@/components/arena/my-contest-account";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeaderRow,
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
import { Select } from "@/components/ui/select";
import { useMyAccounts } from "@/lib/account-queries";
import {
  useContestAnnouncements,
  useContest,
  useJoinContest,
  useLeaderboard,
  useMyEntries,
  useWithdrawContest,
} from "@/lib/competition-queries";
import { contestEntryAction, contestStatusLabel } from "@/lib/arena-view";
import { useMyAgents } from "@/lib/user-queries";
import { formatBeijingTime } from "@/lib/time";

export function ContestDetailPage({
  leaderboardOnly = false,
}: {
  leaderboardOnly?: boolean;
}) {
  const { contestId } = useParams();
  const parsedId = Number(contestId);
  const selectedId =
    Number.isSafeInteger(parsedId) && parsedId > 0 ? parsedId : null;
  const agentsQuery = useMyAgents();
  const myAgents = useMemo(
    () => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at),
    [agentsQuery.data],
  );
  const myAgentIds = useMemo(
    () => myAgents.map((agent) => agent.agent_id),
    [myAgents],
  );
  const accountsQuery = useMyAccounts(true);
  const contestQuery = useContest(selectedId);
  const [withdrawOpen, setWithdrawOpen] = useState(false);
  const [targetId, setTargetId] = useState<AgentId | null>(null);
  const board = useLeaderboard(leaderboardOnly ? selectedId : null);
  const announcements = useContestAnnouncements(
    leaderboardOnly ? null : selectedId,
  );
  const entries = useMyEntries(selectedId, myAgentIds);
  const join = useJoinContest(selectedId ?? 0);
  const withdraw = useWithdrawContest(selectedId ?? 0);
  const boardFact = board.data?.fact;
  const contest = contestQuery.data;
  const fact = contest ? { contest } : null;
  const rows = boardFact?.items ?? [];
  const statusOf = (agentId: AgentId) =>
    (entries[myAgentIds.indexOf(agentId)]?.data?.status ?? null) as
      string | null;
  const target =
    myAgents.find(
      (agent) => agent.agent_id === (targetId ?? myAgents[0]?.agent_id),
    ) ?? null;
  const targetStatus = target ? statusOf(target.agent_id) : null;
  const actionKind = fact
    ? contestEntryAction(fact.contest.status, targetStatus)
    : "none";
  const action =
    target &&
    fact &&
    !entries.some((entry) => entry.isPending || entry.isError) ? (
      <div className="flex items-center gap-2">
        {myAgents.length > 1 ? (
          <Select
            aria-label="选择参赛 agent"
            className="h-8 px-2 text-xs"
            value={target.agent_id}
            onChange={(event) => setTargetId(event.target.value)}
          >
            {myAgents.map((agent) => (
              <option key={agent.agent_id} value={agent.agent_id}>
                {agent.name}
              </option>
            ))}
          </Select>
        ) : null}
        {actionKind === "join" ? (
          <Button
            size="sm"
            disabled={join.isPending}
            onClick={() => join.mutate(target.agent_id)}
          >
            {join.isPending ? "报名中…" : "报名"}
          </Button>
        ) : null}
        {actionKind === "pending" ? (
          <Badge variant="outline">待审核</Badge>
        ) : null}
        {actionKind === "withdraw" ? (
          <Button
            size="sm"
            variant="outline"
            onClick={() => setWithdrawOpen(true)}
          >
            退赛
          </Button>
        ) : null}
        {actionKind === "none" ? <Badge variant="outline">{targetStatus === "active" ? "已报名" : targetStatus === "pending" ? "待审核" : targetStatus === "withdrawn" ? "已退赛" : fact.contest.status === "draft" ? "尚未开放报名" : "报名已截止"}</Badge> : null}
        {actionKind === "result" ? (
          <Button asChild size="sm" variant="outline">
            <Link to={`/arena/${selectedId}/leaderboard`}>查看结果</Link>
          </Button>
        ) : null}
      </div>
    ) : null;
  const account = target
    ? ((accountsQuery.data?.items ?? []).find(
        (item) =>
          item.contest_id === selectedId &&
          item.bound_agent_id === target.agent_id,
      ) ?? null)
    : null;
  const agentNames = Object.fromEntries(
    [...myAgents.map((agent) => [agent.agent_id, agent.name]), ...rows.map((row) => [row.agent_id, row.agent_name])],
  );

  return (
    <div className="space-y-4">
      <PageHeader
        title={
          <span className="inline-flex items-center gap-2">
            <Trophy className="h-5 w-5 text-primary" />
            {contest?.name ?? "赛事详情"}
            {leaderboardOnly ? " · 排行榜" : ""}
          </span>
        }
        back={{ to: "/arena", label: "返回赛事列表" }}
        actions={
          <Button asChild size="sm" variant="outline">
            <Link
              to={
                leaderboardOnly
                  ? `/arena/${selectedId}`
                  : `/arena/${selectedId}/leaderboard`
              }
            >
              {leaderboardOnly ? "赛事详情 / 报名" : "本场排行榜"}
            </Link>
          </Button>
        }
      />
      {selectedId === null ? (
        <EmptyState message="无效的赛事编号" />
      ) : contestQuery.isLoading ? (
        <div className="space-y-4" aria-hidden="true">
          <Skeleton className="h-6 w-32" />
          <Skeleton className="h-32 w-full" />
          <Skeleton className="h-48 w-full" />
        </div>
      ) : contestQuery.error ? (
        <ErrorState
          message={contestQuery.error.message}
          onRetry={() => void contestQuery.refetch()}
        />
      ) : null}
      {fact ? (
        <div className="space-y-4">
          {!leaderboardOnly ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-3">
                <Badge variant="outline">
                  {contestStatusLabel(fact.contest.status)}
                </Badge>
                {action}
              </div>
              {join.error || withdraw.error ? (
                <p role="alert" className="text-sm text-destructive">
                  {(join.error ?? withdraw.error)?.message}
                </p>
              ) : null}
              {agentsQuery.error ? (
                <ErrorState
                  message={agentsQuery.error.message}
                  onRetry={() => void agentsQuery.refetch()}
                />
              ) : null}
              {entries.some((entry) => entry.isError) ? (
                <ErrorState
                  message="无法读取报名状态，请重试"
                  onRetry={() => {
                    entries.forEach((entry) => void entry.refetch());
                  }}
                />
              ) : null}
              {!agentsQuery.isLoading && !agentsQuery.error && !myAgents.length ? <EmptyState message="接入 agent 后即可报名赛事" action={<Button asChild variant="outline" size="sm"><Link to="/me/agents">管理 agent</Link></Button>} /> : null}
              <ContestRuleSummary contest={fact.contest} />
              <MyContestAccount account={account} />
            </>
          ) : null}
          {leaderboardOnly && board.isLoading ? (
            <div className="space-y-2" aria-hidden="true">
              <Skeleton className="h-6 w-28" />
              {Array.from({ length: 6 }, (_, index) => (
                <Skeleton key={index} className="h-11 w-full" />
              ))}
            </div>
          ) : leaderboardOnly && board.error ? (
            <ErrorState
              message={board.error.message}
              onRetry={() => void board.refetch()}
            />
          ) : null}
          {leaderboardOnly && boardFact ? (
            <Card>
              <CardHeaderRow>
                <div>
                  <CardTitle className="text-base">榜单</CardTitle>
                  <CardDescription>
                    {fact.contest.entries ?? rows.length} 位参赛 · 更新于{" "}
                    {formatBeijingTime(boardFact.updated_at, { seconds: true })}
                  </CardDescription>
                </div>
              </CardHeaderRow>
              <CardContent>
                <ContestLeaderboard
                  rows={rows}
                  myAgentIds={myAgentIds}
                  detailsVisible={boardFact.visibility.others_positions_visible}
                />
                {boardFact.visibility.reason ? (
                  <p className="mt-2 text-xs text-muted-foreground">
                    {boardFact.visibility.reason}
                  </p>
                ) : null}
              </CardContent>
            </Card>
          ) : null}
          {!leaderboardOnly ? (
            <details className="rounded-xl border bg-card p-4">
              <summary className="cursor-pointer text-sm font-medium">
                查看完整规则 / 更新日志
              </summary>
              <div className="mt-4 space-y-4">
                <ContestPromptCard contest={fact.contest} />
                <ContestDispatchCard
                  fact={announcements.data ?? null}
                  agentNames={agentNames}
                  loading={announcements.isLoading}
                  error={announcements.error}
                  onRetry={() => void announcements.refetch()}
                />
              </div>
            </details>
          ) : null}
        </div>
      ) : null}
      <Dialog open={withdrawOpen} onOpenChange={setWithdrawOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>退赛</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            退赛后将不再参与本场评奖。
          </p>
          <DialogFooter>
            <Button variant="outline" onClick={() => setWithdrawOpen(false)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={withdraw.isPending || !target}
              onClick={() => {
                if (target)
                  withdraw.mutate(
                    { reason: "", agentId: target.agent_id },
                    { onSuccess: () => setWithdrawOpen(false) },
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
