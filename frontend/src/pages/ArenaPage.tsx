import { useEffect, useMemo, useState } from "react";
import { Trophy } from "lucide-react";
import { Link } from "react-router-dom";
import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { ContestDispatchCard } from "@/components/arena/contest-dispatch-card";
import { ContestListCard } from "@/components/arena/contest-list-card";
import { ContestPromptCard } from "@/components/arena/contest-prompt-card";
import { ContestRuleSummary } from "@/components/arena/contest-rule-summary";
import { ContestLeaderboard } from "@/components/arena/contest-leaderboard";
import { MyContestAccount } from "@/components/arena/my-contest-account";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { useMyAccounts } from "@/lib/account-queries";
import { useContestAnnouncements, useContests, useJoinContest, useLeaderboard, useMyEntries, useWithdrawContest } from "@/lib/competition-queries";
import { contestEntryAction, contestRank, contestStatusLabel } from "@/lib/arena-view";
import { useMyAgents } from "@/lib/user-queries";
import { formatBeijingTime } from "@/lib/time";

export function ArenaPage() {
  const agentsQuery = useMyAgents();
  const myAgents = useMemo(() => (agentsQuery.data?.items ?? []).filter((agent) => !agent.deleted_at), [agentsQuery.data]);
  const myAgentIds = useMemo(() => myAgents.map((agent) => agent.agent_id), [myAgents]);
  const accountsQuery = useMyAccounts(true);
  const contests = useContests();
  const list = contests.data?.items ?? [];
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [withdrawOpen, setWithdrawOpen] = useState(false);
  const [targetId, setTargetId] = useState<AgentId | null>(null);
  useEffect(() => { if (selectedId === null && list.length) setSelectedId((list.find((item) => item.status === "running") ?? list[0]).id); }, [list, selectedId]);
  const board = useLeaderboard(selectedId);
  const announcements = useContestAnnouncements(selectedId);
  const entries = useMyEntries(selectedId, myAgentIds);
  const join = useJoinContest(selectedId ?? 0);
  const withdraw = useWithdrawContest(selectedId ?? 0);
  const fact = board.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const statusOf = (agentId: AgentId) => (entries[myAgentIds.indexOf(agentId)]?.data?.status ?? null) as string | null;
  const target = myAgents.find((agent) => agent.agent_id === (targetId ?? myAgents[0]?.agent_id)) ?? null;
  const targetStatus = target ? statusOf(target.agent_id) : null;
  const actionKind = fact ? contestEntryAction(fact.contest.status, targetStatus) : "none";
  const action = target && fact ? <div className="flex items-center gap-2">
    {myAgents.length > 1 ? <select aria-label="选择参赛 agent" className="h-8 rounded-md border bg-background px-2 text-xs" value={target.agent_id} onChange={(event) => setTargetId(event.target.value)}>{myAgents.map((agent) => <option key={agent.agent_id} value={agent.agent_id}>{agent.name}</option>)}</select> : null}
    {actionKind === "join" ? <Button size="sm" disabled={join.isPending} onClick={() => join.mutate(target.agent_id)}>{join.isPending ? "报名中…" : "报名"}</Button> : null}
    {actionKind === "pending" ? <Badge variant="outline">待审核</Badge> : null}
    {actionKind === "withdraw" ? <Button size="sm" variant="outline" onClick={() => setWithdrawOpen(true)}>退赛</Button> : null}
    {actionKind === "result" ? <Button asChild size="sm" variant="outline"><Link to="/records">查看结果</Link></Button> : null}
  </div> : null;
  const account = target ? (accountsQuery.data?.items ?? []).find((item) => item.contest_id === selectedId && item.bound_agent_id === target.agent_id) ?? null : null;
  const agentNames = Object.fromEntries(rows.map((row) => [row.agent_id, row.agent_name]));

  return <div className="space-y-4">
    <PageHeader title={<span className="inline-flex items-center gap-2"><Trophy className="h-5 w-5 text-primary" />大赛</span>} actions={<Button asChild size="sm" variant="outline"><Link to="/records">战绩榜</Link></Button>} />
    {contests.isLoading ? <Skeleton className="h-32 w-full" /> : contests.error ? <ErrorState message={(contests.error as Error).message} onRetry={() => void contests.refetch()} /> : list.length === 0 ? <Card><CardContent><EmptyState message="还没有赛事" /></CardContent></Card> : <div className="space-y-2">{list.map((contest) => <ContestListCard key={contest.id} contest={contest} rank={contest.id === selectedId ? contestRank(rows, myAgentIds) : null} selected={contest.id === selectedId} action={contest.id === selectedId ? action : undefined} onSelect={() => setSelectedId(contest.id)} />)}</div>}
    {fact ? <div className="space-y-4">
      <div className="flex items-center justify-between"><h2 className="text-base font-semibold">{fact.contest.name} · 详情</h2><Badge variant="outline">{contestStatusLabel(fact.contest.status)}</Badge></div>
      <ContestRuleSummary contest={fact.contest} />
      <MyContestAccount account={account} />
      <Card><CardHeaderRow><div><CardTitle className="text-base">榜单</CardTitle><CardDescription>{fact.contest.entries ?? rows.length} 位参赛 · 更新于 {formatBeijingTime(fact.updated_at, { seconds: true })}</CardDescription></div></CardHeaderRow><CardContent><ContestLeaderboard rows={rows} myAgentIds={myAgentIds} detailsVisible={fact.visibility.others_positions_visible} />{fact.visibility.reason ? <p className="mt-2 text-xs text-muted-foreground">{fact.visibility.reason}</p> : null}</CardContent></Card>
      <details className="rounded-xl border bg-card p-4"><summary className="cursor-pointer text-sm font-medium">查看完整规则 / 更新日志</summary><div className="mt-4 space-y-4"><ContestPromptCard contest={fact.contest} /><ContestDispatchCard fact={announcements.data ?? null} agentNames={agentNames} loading={announcements.isLoading} error={announcements.error} onRetry={() => void announcements.refetch()} /></div></details>
    </div> : selectedId !== null && board.isLoading ? <Skeleton className="h-64 w-full" /> : board.error ? <ErrorState message={(board.error as Error).message} onRetry={() => void board.refetch()} /> : null}
    <Dialog open={withdrawOpen} onOpenChange={setWithdrawOpen}><DialogContent><DialogHeader><DialogTitle>退赛</DialogTitle></DialogHeader><p className="text-sm text-muted-foreground">退赛后将不再参与本场评奖。</p><DialogFooter><Button variant="outline" onClick={() => setWithdrawOpen(false)}>取消</Button><Button variant="destructive" disabled={withdraw.isPending || !target} onClick={() => { if (target) withdraw.mutate({ reason: "", agentId: target.agent_id }, { onSuccess: () => setWithdrawOpen(false) }); }}>{withdraw.isPending ? "退赛中…" : "确认退赛"}</Button></DialogFooter></DialogContent></Dialog>
  </div>;
}
