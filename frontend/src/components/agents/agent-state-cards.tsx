import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
/**
 * agent 详情页的「当前状态」：立场 / 活着的计划 / 惦记的事。
 *
 * 这三类不是记忆（知识资产），而是「现在想做什么、还欠什么」，随状态机关闭，
 * 所以从记忆页拆出来，放在「动态」列表与「月历」上方常驻。
 * 详情抽屉与「标记完成」对话框沿用记忆页原有交互，迁到这里后不丢能力。
 */
import { useState } from "react";
import { Bell, ChevronDown, Clock, Compass, Target } from "lucide-react";

import {
  AgentRecordSheet,
  CopyableId,
  JsonBlock,
  RecordField,
  RecordRow,
  RecordSection,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import { PlanDetailFields } from "@/components/agents/agent-memory-details";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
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
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { formatDate, formatTime } from "@/lib/format";
import { planHistoryRows, planRecentlyChanged } from "@/lib/plan-history";
import {
  AGENDA_KIND_LABEL,
  AGENDA_STATUS_LABEL,
  PLAN_STATUS_LABEL,
  labelOf,
} from "@/lib/labels";
import { useAgentMemory, useCloseAgentAgenda } from "@/lib/user-queries";
import type { AgentMemory as AgentMemoryFact } from "@/lib/user-auth";

type MemoryPlan = AgentMemoryFact["plans"][number];
type MemoryAgenda = AgentMemoryFact["agenda"][number];
type MemoryDesk = AgentMemoryFact["desk"];

/** 可点开的三个来源：立场整段、计划、议程。 */
type MemoryRecord =
  | { kind: "desk" }
  | { kind: "plan"; plan: MemoryPlan }
  | { kind: "agenda"; agenda: MemoryAgenda };

/** 未结议程排序：到点的（due）在前，其次待办（pending）；同档按到期时间升序。 */
function agendaRank(item: MemoryAgenda): number {
  return item.status === "due" ? 0 : 1;
}

/** 议程状态：先说人话（待办 / 到期 / 已完成），不直接暴露英文 code。 */
function AgendaStatusBadge({ status }: { status: string }) {
  return (
    <Badge
      variant={status === "due" ? "default" : "outline"}
      className="shrink-0 text-[10px] font-normal"
    >
      {labelOf(AGENDA_STATUS_LABEL, status)}
    </Badge>
  );
}

interface AgentCurrentStateCardsProps {
  positionOnly?: boolean;
  agentId: AgentId;
  /** 月历上方用的精简版：每类最多 3 条、隐藏长正文与观察面。 */
  compact?: boolean;
  /** 精简版底部的「查看全部动态」，切回动态列表。 */
  onOpenList?: () => void;
}

/** 当前状态三张卡：立场 / 活着的计划 / 惦记的事。 */
export function AgentCurrentStateCards({
  agentId,
  positionOnly = false,
  compact = false,
  onOpenList,
}: AgentCurrentStateCardsProps) {
  const query = useAgentMemory(agentId);
  const [selected, setSelected] = useState<MemoryRecord | null>(null);
  const [closing, setClosing] = useState<MemoryAgenda | null>(null);
  const [claim, setClaim] = useState("");
  const [showClosed, setShowClosed] = useState(false);
  const closeAgenda = useCloseAgentAgenda(agentId);
  const memory = query.data;

  if (query.isLoading) return <Skeleton className="h-32 w-full" />;
  if (query.error) {
    return (
      <Card>
        <CardContent className="text-sm text-destructive">
          {(query.error as Error).message}
        </CardContent>
      </Card>
    );
  }
  if (!memory) return null;

  const { desk, plans, agenda, agenda_totals: agendaTotals } = memory;
  const openAgenda = agenda
    .filter((item) => item.status === "due" || item.status === "pending")
    .sort(
      (a, b) =>
        agendaRank(a) - agendaRank(b) ||
        (a.due_at ?? "").localeCompare(b.due_at ?? "")
    );
  const closedAgenda = agenda
    .filter((item) => item.status === "done")
    .sort((a, b) =>
      (b.completed_at ?? b.due_at ?? "").localeCompare(
        a.completed_at ?? a.due_at ?? ""
      )
    );
  const empty = positionOnly ? !desk.thesis && desk.watchlist.length === 0 && desk.open_questions.length === 0 && plans.length === 0 :
    !desk.thesis &&
    desk.watchlist.length === 0 &&
    desk.open_questions.length === 0 &&
    plans.length === 0 &&
    openAgenda.length === 0;

  const recordTitle =
    selected === null
      ? ""
      : selected.kind === "desk"
        ? "当前立场"
        : selected.kind === "plan"
          ? selected.plan.thesis
          : selected.agenda.question;
  const recordTime =
    selected === null
      ? null
      : selected.kind === "desk"
        ? desk.updated_at
        : selected.kind === "plan"
          ? selected.plan.expiry
          : selected.agenda.completed_at ?? selected.agenda.due_at;
  const recordTimeLabel =
    selected?.kind === "agenda" && selected.agenda.status === "done"
      ? "完成 "
      : recordTime
        ? "到期 "
        : undefined;

  const submitClose = () => {
    if (!closing) return;
    closeAgenda.mutate(
      { agendaId: closing.agenda_id, resultClaim: claim.trim() || null },
      {
        onSuccess: () => {
          setClosing(null);
          setClaim("");
        },
      }
    );
  };

  return (
    <div className="space-y-2">
      {empty ? (
        <EmptyState message="agent 还没有写下立场或计划" />
      ) : (
        <>
          <DeskCard
            desk={desk}
            compact={compact}
            onOpen={() => setSelected({ kind: "desk" })}
          />
          {plans.length > 0 ? (
            <PlansCard
              plans={plans}
              compact={compact}
              onOpen={(plan) => setSelected({ kind: "plan", plan })}
            />
          ) : null}
          {!positionOnly && (openAgenda.length > 0 || (!compact && closedAgenda.length > 0)) ? (
            <AgendaCard
              openAgenda={openAgenda}
              closedAgenda={closedAgenda}
              openCount={agendaTotals.open}
              closedCount={agendaTotals.closed}
              compact={compact}
              showClosed={showClosed}
              onToggleClosed={() => setShowClosed((value) => !value)}
              onOpen={(item) => setSelected({ kind: "agenda", agenda: item })}
              onComplete={(item) => {
                setClaim("");
                setClosing(item);
              }}
            />
          ) : null}
          {compact && onOpenList ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="w-full justify-center text-[11px]"
              onClick={onOpenList}
            >
              查看全部动态
            </Button>
          ) : null}
        </>
      )}

      <Dialog
        open={closing !== null}
        onOpenChange={(open) => {
          if (!open) {
            setClosing(null);
            setClaim("");
          }
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="pr-6 text-sm">{closing?.question}</DialogTitle>
          </DialogHeader>
          <Textarea
            value={claim}
            onChange={(event) => setClaim(event.target.value)}
            placeholder="结论（可选）：这件事做完了，结果是什么"
            rows={3}
            maxLength={2000}
          />
          {closeAgenda.error ? (
            <p className="text-xs text-destructive">
              {(closeAgenda.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setClosing(null)}>
              取消
            </Button>
            <Button onClick={submitClose} disabled={closeAgenda.isPending}>
              {closeAgenda.isPending ? "收尾中…" : "标记完成"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={recordTitle}
        time={recordTime}
        timeLabel={recordTimeLabel}
        badges={
          selected && selected.kind !== "desk" ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              {selected.kind === "plan"
                ? labelOf(PLAN_STATUS_LABEL, selected.plan.status)
                : labelOf(AGENDA_STATUS_LABEL, selected.agenda.status)}
            </Badge>
          ) : null
        }
      >
        {selected?.kind === "desk" ? (
          <>
            <RecordSection title="立场">
              <Markdown>{desk.thesis || "还没有写下立场。"}</Markdown>
            </RecordSection>
            <RecordField label="最近复盘">{desk.last_review || "—"}</RecordField>
            {desk.watchlist.length ? (
              <RecordSection title="观察列表">
                <JsonBlock value={desk.watchlist} />
              </RecordSection>
            ) : null}
            {desk.open_questions.length ? (
              <RecordSection title="待研究问题">
                <JsonBlock value={desk.open_questions} />
              </RecordSection>
            ) : null}
            {Object.keys(desk.constraints).length ? (
              <RecordSection title="约束">
                <JsonBlock value={desk.constraints} />
              </RecordSection>
            ) : null}
          </>
        ) : null}

        {selected?.kind === "plan" ? (
          <>
            <RecordSection title="计划正文">
              <Markdown>{selected.plan.thesis}</Markdown>
            </RecordSection>
            <PlanDetailFields plan={selected.plan} />
            <RecordSection title="基本信息">
              <RecordField label="状态">
                {labelOf(PLAN_STATUS_LABEL, selected.plan.status)}
              </RecordField>
              <RecordField label="到期">
                {formatRecordTime(selected.plan.expiry)}
              </RecordField>
              <CopyableId label="plan_id" value={selected.plan.plan_id} />
            </RecordSection>
            <RecordSection title="状态变化">
              {selected.plan.history.length === 0 ? (
                "本功能上线前的变更没有记录。"
              ) : (
                <div className="space-y-2">
                  {planHistoryRows(selected.plan.history).map((entry, index) => (
                    <div
                      key={`${entry.at}-${index}`}
                      className="flex items-start gap-3"
                    >
                      <span className="w-24 shrink-0 pt-0.5 text-[11px] tabular-nums text-muted-foreground">
                        {formatRecordTime(entry.at)}
                      </span>
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex flex-wrap items-center gap-1 text-[12px]">
                          {entry.from ? (
                            <>
                              <span className="text-muted-foreground">
                                {labelOf(PLAN_STATUS_LABEL, entry.from)}
                              </span>
                              <span className="text-muted-foreground">→</span>
                            </>
                          ) : null}
                          <span className="font-medium">
                            {labelOf(PLAN_STATUS_LABEL, entry.to)}
                          </span>
                          <span className="text-[11px] text-muted-foreground">
                            {entry.source}
                          </span>
                        </div>
                        {entry.reason ? (
                          <p className="text-[11px] text-muted-foreground">
                            {entry.reason}
                          </p>
                        ) : null}
                      </div>
                    </div>
                  ))}
                </div>
              )}
            </RecordSection>
            {selected.plan.triggers ? (
              <RecordSection title="触发条件">
                <JsonBlock value={selected.plan.triggers} />
              </RecordSection>
            ) : null}
          </>
        ) : null}

        {selected?.kind === "agenda" ? (
          <>
            <RecordSection title="议程正文">
              <Markdown>{selected.agenda.question}</Markdown>
            </RecordSection>
            {selected.agenda.result ? (
              <RecordSection title="结论">
                <Markdown>{selected.agenda.result.claim}</Markdown>
                <div className="flex flex-wrap items-center gap-2 pt-1">
                  <CopyableId
                    label="note_id"
                    value={String(selected.agenda.result.note_id)}
                  />
                  <span className="text-[11px] text-muted-foreground">
                    {formatRecordTime(selected.agenda.result.created_at)}
                  </span>
                </div>
              </RecordSection>
            ) : null}
            <RecordSection title="基本信息">
              <RecordField label="种类">
                {labelOf(AGENDA_KIND_LABEL, selected.agenda.kind)}
              </RecordField>
              <RecordField label="状态">
                {labelOf(AGENDA_STATUS_LABEL, selected.agenda.status)}
              </RecordField>
              <RecordField label="到期">
                {formatRecordTime(selected.agenda.due_at)}
              </RecordField>
              {selected.agenda.status === "done" ? (
                <RecordField label="完成">
                  {formatRecordTime(selected.agenda.completed_at)}
                </RecordField>
              ) : null}
              <CopyableId
                label="agenda_id"
                value={String(selected.agenda.agenda_id)}
              />
            </RecordSection>
          </>
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}

function DeskCard({
  desk,
  compact,
  onOpen,
}: {
  desk: MemoryDesk;
  compact: boolean;
  onOpen: () => void;
}) {
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <Compass className="size-4 text-muted-foreground" />
          当前立场
        </CardTitle>
        <Button size="sm" variant="ghost" onClick={onOpen}>
          查看完整立场
        </Button>
      </CardHeaderRow>
      <CardContent className="space-y-3 text-sm">
        {desk.thesis ? (
          <Markdown className={compact ? "line-clamp-3" : undefined}>
            {desk.thesis}
          </Markdown>
        ) : (
          <EmptyState message="还没有写下立场" />
        )}
        {!compact && desk.watchlist.length > 0 ? (
          <div className="flex flex-wrap gap-1">
            {desk.watchlist.map((code) => (
              <Badge
                key={code}
                variant="secondary"
                className="font-mono text-[10px] font-normal"
              >
                {code}
              </Badge>
            ))}
          </div>
        ) : null}
        {!compact && desk.open_questions.length > 0 ? (
          <ul className="list-disc space-y-0.5 pl-5 text-[13px] text-muted-foreground">
            {desk.open_questions.map((question) => (
              <li key={question}>{question}</li>
            ))}
          </ul>
        ) : null}
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
          <span className="flex items-center gap-1">
            <Clock className="size-3" />
            {desk.updated_at
              ? `更新于 ${formatDate(desk.updated_at)} ${formatTime(desk.updated_at)}`
              : "从未更新"}
          </span>
          <span>上次复盘 {desk.last_review ?? "无"}</span>
        </div>
      </CardContent>
    </Card>
  );
}

function PlansCard({
  plans,
  compact,
  onOpen,
}: {
  plans: MemoryPlan[];
  compact: boolean;
  onOpen: (plan: MemoryPlan) => void;
}) {
  const shown = compact ? plans.slice(0, 3) : plans;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <Target className="size-4 text-muted-foreground" />
          活着的计划
          <span className="text-[11px] font-normal tabular-nums text-muted-foreground">
            {plans.length}
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-1.5">
        {shown.map((plan) => (
          <RecordRow
            key={plan.plan_id}
            onOpen={() => onOpen(plan)}
            label={plan.thesis}
            className="items-baseline rounded-md border p-2 text-sm"
          >
            <span className="min-w-0 flex-1 truncate">{plan.thesis}</span>
            <Badge variant="outline" className="text-[10px] font-normal">
              {labelOf(PLAN_STATUS_LABEL, plan.status)}
            </Badge>
            {planRecentlyChanged(plan.history) ? (
              <span
                className="size-1.5 shrink-0 rounded-full bg-primary"
                title="24 小时内变过"
              />
            ) : null}
            {plan.expiry ? (
              <span className="text-[11px] tabular-nums text-muted-foreground">
                {plan.expiry} 到期
              </span>
            ) : null}
          </RecordRow>
        ))}
      </CardContent>
    </Card>
  );
}

function AgendaCard({
  openAgenda,
  closedAgenda,
  openCount,
  closedCount,
  compact,
  showClosed,
  onToggleClosed,
  onOpen,
  onComplete,
}: {
  openAgenda: MemoryAgenda[];
  closedAgenda: MemoryAgenda[];
  openCount: number;
  closedCount: number;
  compact: boolean;
  showClosed: boolean;
  onToggleClosed: () => void;
  onOpen: (item: MemoryAgenda) => void;
  onComplete: (item: MemoryAgenda) => void;
}) {
  const shown = compact ? openAgenda.slice(0, 3) : openAgenda;
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <Bell className="size-4 text-muted-foreground" />
          惦记着的事
          <span className="text-[11px] font-normal tabular-nums text-muted-foreground">
            {openCount}
          </span>
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-1.5">
        {shown.map((item) => (
          <RecordRow
            key={item.agenda_id}
            onOpen={() => onOpen(item)}
            label={item.question}
            className="items-start rounded-md border p-2 text-sm"
          >
            <AgendaStatusBadge status={item.status} />
            <span className="min-w-0 flex-1">
              <span className="block truncate">{item.question}</span>
              {item.result ? (
                <span className="mt-0.5 block truncate text-[11px] text-muted-foreground">
                  {item.result.claim}
                </span>
              ) : null}
            </span>
            <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
              {item.due_at
                ? `${formatDate(item.due_at)} ${formatTime(item.due_at)}`
                : labelOf(AGENDA_KIND_LABEL, item.kind)}
            </span>
            <Button
              variant="outline"
              size="sm"
              className="h-6 shrink-0 px-2 text-[11px]"
              onClick={() => onComplete(item)}
            >
              标记完成
            </Button>
          </RecordRow>
        ))}
      </CardContent>

      {!compact && closedCount > 0 ? (
        <>
          <CardContent className="pt-0">
            <Button
              variant="ghost"
              size="sm"
              onClick={onToggleClosed}
              aria-expanded={showClosed}
              className="-ml-2 h-7 px-2 font-semibold"
            >
              <ChevronDown
                aria-hidden
                className={`size-4 text-muted-foreground transition-transform ${
                  showClosed ? "" : "-rotate-90"
                }`}
              />
              已收尾
              <span className="text-[11px] font-normal tabular-nums text-muted-foreground">
                {closedCount}
              </span>
            </Button>
          </CardContent>
          {showClosed ? (
            <CardContent className="space-y-1.5">
              {closedAgenda.map((item) => (
                <RecordRow
                  key={item.agenda_id}
                  onOpen={() => onOpen(item)}
                  label={item.question}
                  className="items-start rounded-md border p-2 text-sm"
                >
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-muted-foreground">
                      {item.question}
                    </span>
                    {item.result ? (
                      <span className="mt-0.5 block truncate text-[13px]">
                        {item.result.claim}
                      </span>
                    ) : null}
                  </span>
                  <span className="shrink-0 text-[11px] tabular-nums text-muted-foreground">
                    {item.completed_at
                      ? formatRecordTime(item.completed_at)
                      : labelOf(AGENDA_STATUS_LABEL, item.status)}
                  </span>
                </RecordRow>
              ))}
            </CardContent>
          ) : null}
        </>
      ) : null}
    </Card>
  );
}
