import { hasAdminPermission } from "@/lib/admin-permissions";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Send } from "lucide-react";
import { toast } from "sonner";
import { TableIdentity, TableTime } from "@/components/admin/table-presentation";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import { adminMeQueryOptions } from "@/lib/admin-api";
import { getAdminContestAnnouncements, pushAdminContestAnnouncement } from "@/lib/admin-contest-api";
import { newUuid } from "@/lib/uuid";
import type { Contest } from "@/lib/competition-types";

export function AdminContestAnnouncementCard({ contest }: { contest: Contest }) {
  const [open, setOpen] = useState(false);
  const [message, setMessage] = useState("");
  const [requestId, setRequestId] = useState(() => newUuid());
  const queryClient = useQueryClient();
  const query = useQuery({ queryKey: ["admin", "contest-announcements", contest.id], queryFn: () => getAdminContestAnnouncements(contest.id) });
  const me = useQuery(adminMeQueryOptions);
  const canWrite = hasAdminPermission(me.data?.permissions, "contest:contest:write");
  const items = query.data?.items ?? [];
  const eligible = items.filter((item) => item.entry_status === "active" && item.account_id);
  const canPush = contest.status === "running" && !contest.settled_at && eligible.length > 0 && canWrite;
  const push = useMutation({
    mutationFn: () => pushAdminContestAnnouncement(contest.id, requestId, message),
    onSuccess: (result) => { toast.success(`已下发 ${result.created} 条比赛通知`); setOpen(false); setMessage(""); setRequestId(newUuid()); void queryClient.invalidateQueries({ queryKey: ["admin", "contest-announcements", contest.id] }); },
  });
  return <Card><CardHeaderRow><CardTitle className="text-sm">比赛通知 <span className="ml-1 text-muted-foreground font-normal">已下发 {query.data?.announced_count ?? "—"} / {query.data?.count ?? "—"}</span></CardTitle>
    {canWrite ? <Button size="sm" variant="outline" disabled={!canPush || query.isFetching} title={contest.status !== "running" ? "仅进行中的赛事可推送" : eligible.length === 0 ? "暂无有效参赛者" : undefined} onClick={() => { push.reset(); setOpen(true); }}><Send />推送比赛通知</Button> : null}
  </CardHeaderRow><CardContent>
    {query.isPending ? <TableSkeleton rows={2} /> : query.isError ? <ErrorState message={query.error.message} onRetry={() => void query.refetch()} /> : items.length === 0 ? <EmptyState message="还没有参赛者" /> : <Table mobileLayout="cards" className="table-fixed min-w-[480px]"><TableHeader><TableRow><TableHead>Agent</TableHead><TableHead className="w-[95px]">下发状态</TableHead><TableHead className="w-[135px]">最近下发</TableHead></TableRow></TableHeader><TableBody>{items.map((item) => <TableRow key={item.agent_id}><TableCell><TableIdentity name={`Agent ${item.agent_id.slice(0, 8)}`} id={item.agent_id} subtitle={item.prompt_version != null ? `提示词 v${item.prompt_version}` : undefined} /></TableCell><TableCell label="下发状态"><Badge variant={item.announced ? "secondary" : "outline"}>{item.announced ? "已下发" : "未下发"}</Badge></TableCell><TableCell label="最近下发"><TableTime value={item.announced_at} /></TableCell></TableRow>)}</TableBody></Table>}
  </CardContent>
    <Dialog open={open} onOpenChange={(value) => !push.isPending && setOpen(value)}><DialogContent><DialogHeader><DialogTitle>推送比赛通知</DialogTitle><DialogDescription>向「{contest.name}」的 {eligible.length} 位有效参赛 Agent 下发本场提示词、规则和专用账户，进入现有唤醒队列。</DialogDescription></DialogHeader>
      <div className="space-y-1.5"><Label htmlFor="contest-notice">补充说明（可选）</Label><Textarea id="contest-notice" value={message} onChange={(event) => setMessage(event.target.value)} maxLength={2000} rows={4} placeholder="本次比赛需要提醒参赛者的内容" /></div>
      {push.isError ? <p className="text-xs text-destructive" role="alert">{push.error.message}</p> : null}
      <DialogFooter><Button variant="outline" disabled={push.isPending} onClick={() => setOpen(false)}>取消</Button><Button disabled={push.isPending || !canPush} onClick={() => push.mutate()}>{push.isPending ? "下发中…" : `发送给 ${eligible.length} 位 Agent`}</Button></DialogFooter>
    </DialogContent></Dialog>
  </Card>;
}
