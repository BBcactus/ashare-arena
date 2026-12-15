import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { AgentMemoryGraphPanel } from "@/components/agents/agent-memory-graph";
import { AgentRecordSheet, JsonBlock, RecordField, RecordRow, RecordSection, formatRecordTime } from "@/components/agents/agent-record-sheet";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import {
  getAdminAgentMemory,
  type AdminAgentMemory,
} from "@/lib/admin-api";
import { PLAN_STATUS_LABEL, labelOf } from "@/lib/labels";
import { adminMemoryGraphClient } from "@/lib/memory-graph-client";
import { formatRatioPct } from "@/lib/format";

type Selection = { kind: "desk" } | { kind: "note"; item: AdminAgentMemory["notes"][number] }
  | { kind: "agenda"; item: AdminAgentMemory["agenda"][number] }
  | { kind: "plan"; item: AdminAgentMemory["plans"][number] };

function confidence(value: number) { return formatRatioPct(value, 0, false); }

/** 记忆页：上半是记忆图谱（图谱/标签墙/列表），下半是立场与计划的速览。 */
export function AdminAgentMemoryTab({ agentId }: { agentId: AgentId }) {
  const navigate = useNavigate();
  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardHeader>
          <CardTitle className="text-sm">记忆网络</CardTitle>
        </CardHeader>
        <CardContent>
          <AgentMemoryGraphPanel
            agentId={agentId}
            client={adminMemoryGraphClient}
            onOpenTopic={(slug) =>
              navigate(
                `/admin/agents/${agentId}/memory/topic/${encodeURIComponent(slug)}?tab=memory&view=graph`
              )
            }
          />
        </CardContent>
      </Card>
      <DeskMemoryCards agentId={agentId} />
    </div>
  );
}

function DeskMemoryCards({ agentId }: { agentId: AgentId }) {
  const [selected, setSelected] = useState<Selection | null>(null);
  const memory = useQuery({
    queryKey: ["admin", "agent", agentId, "memory"],
    queryFn: () => getAdminAgentMemory(agentId),
  });
  if (memory.isLoading) return <Skeleton className="h-40 w-full" />;
  if (memory.isError) return <p className="text-sm text-destructive">{adminErrorMessage(memory.error)}</p>;
  const data = memory.data;
  if (!data) return null;
  const title = selected?.kind === "note" ? selected.item.subject
    : selected?.kind === "plan" ? "计划详情" : selected?.kind === "agenda" ? "议程详情" : "当前立场";
  const time = selected?.kind === "note" || selected?.kind === "plan" ? selected.item.created_at
    : selected?.kind === "agenda" ? selected.item.due_at : data.desk.updated_at;
  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm">当前立场</CardTitle>
          <Button size="sm" variant="ghost" onClick={() => setSelected({ kind: "desk" })}>查看完整立场</Button>
        </CardHeaderRow>
        <CardContent>
          <Markdown className="line-clamp-6">{data.desk.thesis || "还没有写下立场。"}</Markdown>
          <p className="mt-3 text-xs text-muted-foreground">更新于 {formatRecordTime(data.desk.updated_at)}</p>
        </CardContent>
      </Card>
      <Card>
        <CardHeader><CardTitle className="text-sm">待回答 <span className="text-muted-foreground">{data.agenda.length}</span></CardTitle></CardHeader>
        <CardContent className="space-y-2">
          {data.agenda.length ? data.agenda.map((item) => (
            <RecordRow key={item.id} label={item.question} onOpen={() => setSelected({ kind: "agenda", item })}>
              <div className="min-w-0 flex-1 space-y-1">
                <p className="line-clamp-2">{item.question}</p>
                <p className="text-xs text-muted-foreground">到期 {formatRecordTime(item.due_at)}</p>
              </div>
            </RecordRow>
          )) : <EmptyState message="暂无待回答议程" />}
        </CardContent>
      </Card>
      <Card>
        <CardHeader><CardTitle className="text-sm">最近判断 <span className="text-muted-foreground">{data.notes.length}</span></CardTitle></CardHeader>
        <CardContent className="space-y-3">
          {data.notes.length ? data.notes.map((item) => (
            <RecordRow key={item.id} label={item.subject} onOpen={() => setSelected({ kind: "note", item })}>
              <div className="min-w-0 flex-1 space-y-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{item.subject}</span>
                  <Badge variant="outline" className="font-normal">信心 {confidence(item.confidence)}</Badge>
                </div>
                <Markdown className="line-clamp-3 text-muted-foreground">{item.claim}</Markdown>
                <p className="text-xs text-muted-foreground">{formatRecordTime(item.created_at)}</p>
              </div>
            </RecordRow>
          )) : <EmptyState message="还没有笔记" />}
        </CardContent>
      </Card>
      <Card>
        <CardHeader><CardTitle className="text-sm">未结束的计划 <span className="text-muted-foreground">{data.plans.length}</span></CardTitle></CardHeader>
        <CardContent className="space-y-3">
          {data.plans.length ? data.plans.map((item) => (
            <RecordRow key={item.plan_id} label={item.plan_id} onOpen={() => setSelected({ kind: "plan", item })}>
              <div className="min-w-0 flex-1 space-y-1.5">
                <Badge variant="outline" className="font-normal">{labelOf(PLAN_STATUS_LABEL, item.status)}</Badge>
                <Markdown className="line-clamp-3">{item.thesis}</Markdown>
                <p className="text-xs text-muted-foreground">到期 {formatRecordTime(item.expiry)}</p>
              </div>
            </RecordRow>
          )) : <EmptyState message="暂无未结束计划" />}
        </CardContent>
      </Card>
      <AgentRecordSheet open={selected !== null} onOpenChange={(open) => { if (!open) setSelected(null); }} title={title} time={time} timeLabel={selected?.kind === "agenda" ? "到期 " : undefined}>
        {selected?.kind === "desk" ? <>
          <RecordSection title="立场"><Markdown>{data.desk.thesis || "还没有写下立场。"}</Markdown></RecordSection>
          <RecordField label="最近复盘">{data.desk.last_review || "—"}</RecordField>
          {data.desk.watchlist.length ? <RecordSection title="观察列表"><JsonBlock value={data.desk.watchlist} /></RecordSection> : null}
          {data.desk.open_questions.length ? <RecordSection title="待研究问题"><JsonBlock value={data.desk.open_questions} /></RecordSection> : null}
          {Object.keys(data.desk.constraints).length ? <RecordSection title="约束"><JsonBlock value={data.desk.constraints} /></RecordSection> : null}
        </> : null}
        {selected?.kind === "note" ? <>
          <RecordField label="信心">{confidence(selected.item.confidence)}</RecordField>
          <RecordField label="数据截至">{formatRecordTime(selected.item.as_of)}</RecordField>
          <RecordSection title="判断"><Markdown>{selected.item.claim}</Markdown></RecordSection>
          <RecordSection title="证据"><Markdown>{selected.item.evidence || "未填写证据。"}</Markdown></RecordSection>
        </> : null}
        {selected?.kind === "agenda" ? <>
          <RecordSection title="问题"><Markdown>{selected.item.question}</Markdown></RecordSection>
          <RecordField label="优先级">{selected.item.priority}</RecordField>
          <RecordField label="状态">{selected.item.status === "due" ? "已到期" : "待处理"}</RecordField>
        </> : null}
        {selected?.kind === "plan" ? <>
          <RecordField label="计划编号" mono>{selected.item.plan_id}</RecordField>
          <RecordField label="状态">{labelOf(PLAN_STATUS_LABEL, selected.item.status)}</RecordField>
          <RecordField label="到期">{formatRecordTime(selected.item.expiry)}</RecordField>
          <RecordSection title="计划"><Markdown>{selected.item.thesis}</Markdown></RecordSection>
          <RecordSection title="证据"><Markdown>{selected.item.evidence || "未填写证据。"}</Markdown></RecordSection>
          <RecordSection title="触发条件"><JsonBlock value={selected.item.triggers} /></RecordSection>
          <RecordSection title="仓位"><JsonBlock value={selected.item.sizing} /></RecordSection>
          <RecordSection title="止损"><JsonBlock value={selected.item.stop} /></RecordSection>
          <RecordSection title="失效条件"><JsonBlock value={selected.item.invalidations} /></RecordSection>
        </> : null}
      </AgentRecordSheet>
    </div>
  );
}
