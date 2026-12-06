import type { AgentId } from "@/lib/identity-ids";
import { EmptyState } from "@/components/market/data-state";
/**
 * agent 详情页的「动态」：一条按时间倒序的流水，一行一轮唤醒。
 *
 * 日记（note）不再单独成 tab，按时间混进来；已被某一轮 run 挂进 outputs 的
 * note 不重复成行（规则在 `lib/agent-dynamic.ts`）。右上角切到月历视图时
 * 直接复用 `/calendar` 页的 CalendarPage（同一批 item 120 组件），不另写日历。
 */
import { useMemo, useState } from "react";
import {
  ArrowUpRight,
  BellOff,
  Bot,
  CalendarDays,
  ChevronDown,
  List,
  NotebookPen,
} from "lucide-react";

import {
  AgentRecordSheet,
  CopyableId,
  RecordBadges,
  RecordField,
  RecordRow,
  RecordSection,
  TimelineRecordDetail,
  durationText,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import { CalendarPage } from "@/pages/CalendarPage";
import { AgentCurrentStateCards } from "@/components/agents/agent-state-cards";
import { Badge, chipSmClass } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import {
  filterDynamicRows,
  groupRowsByDate,
  outputCounts,
  outputSummary,
  runTitle,
  runTriggerTitle,
  type DynamicRow,
  type DynamicRunRow,
} from "@/lib/agent-dynamic";
import { useEventTrace } from "@/lib/agent-queries";
import { useAgentDynamicStream } from "@/lib/agent-dynamic-queries";
import {
  DYNAMIC_FILTERS,
  type DynamicFilter,
  type DynamicView,
} from "@/lib/agent-tabs";
import { formatRatioPct, formatTime } from "@/lib/format";
import {
  AGENT_OUTPUT_KIND_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  labelOf,
} from "@/lib/labels";
import type { AgentActionItem, AgentNoteItem } from "@/lib/user-auth";
import { weekdayLabel } from "@/lib/calendar-month";
import { gateReasonLabel } from "@/lib/wake-labels";
import { cn } from "@/lib/utils";

/** 一次先渲染多少行，点「加载更多」再放一批；200 条都在内存里。 */
const PAGE_STEP = 30;

export function AgentDynamic({
  agentId,
  view,
  filter,
  onViewChange,
  onFilterChange,
}: {
  agentId: AgentId;
  view: DynamicView;
  filter: DynamicFilter;
  onViewChange: (view: DynamicView) => void;
  onFilterChange: (filter: DynamicFilter) => void;
}) {
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        {view === "list" ? (
          <div className="flex flex-wrap gap-1">
            {DYNAMIC_FILTERS.map((item) => (
              <Button
                key={item.value}
                type="button"
                size="sm"
                variant={filter === item.value ? "secondary" : "ghost"}
                className="h-7 gap-1 px-2 text-[11px]"
                aria-pressed={filter === item.value}
                onClick={() => onFilterChange(item.value)}
              >
                {item.label}
              </Button>
            ))}
          </div>
        ) : null}
        <div className="ml-auto flex items-center gap-1">
          <Button
            type="button"
            size="sm"
            variant={view === "list" ? "secondary" : "ghost"}
            className="h-7 gap-1 px-2 text-[11px]"
            aria-pressed={view === "list"}
            onClick={() => onViewChange("list")}
          >
            <List className="size-3.5" />
            列表
          </Button>
          <Button
            type="button"
            size="sm"
            variant={view === "calendar" ? "secondary" : "ghost"}
            className="h-7 gap-1 px-2 text-[11px]"
            aria-pressed={view === "calendar"}
            onClick={() => onViewChange("calendar")}
          >
            <CalendarDays className="size-3.5" />
            月历
          </Button>
        </div>
      </div>

      {view === "calendar" ? (
        <div className="space-y-3">
          <AgentCurrentStateCards
            agentId={agentId}
            compact
            onOpenList={() => onViewChange("list")}
          />
          <CalendarPage agentId={agentId} />
        </div>
      ) : (
        <div className="space-y-3">
          <AgentCurrentStateCards agentId={agentId} />
          {/* filter 变化时重挂，展开状态与已加载条数一起归零。 */}
          <AgentDynamicList key={filter} agentId={agentId} filter={filter} />
        </div>
      )}
    </div>
  );
}

function AgentDynamicList({
  agentId,
  filter,
}: {
  agentId: AgentId;
  filter: DynamicFilter;
}) {
  const { rows, notesById, isLoading, actionsError, notesError, truncated } =
    useAgentDynamicStream(agentId);
  const [visible, setVisible] = useState(PAGE_STEP);
  const [expanded, setExpanded] = useState<string | null>(null);
  const [detailRun, setDetailRun] = useState<DynamicRunRow | null>(null);
  const [detailNote, setDetailNote] = useState<AgentNoteItem | null>(null);
  const [triggerEvent, setTriggerEvent] = useState<TriggerEventTarget | null>(
    null
  );

  const filtered = useMemo(
    () => filterDynamicRows(rows, filter),
    [rows, filter]
  );
  const days = useMemo(
    () => groupRowsByDate(filtered.slice(0, visible)),
    [filtered, visible]
  );

  if (isLoading) {
    return (
      <div className="space-y-2">
        <Skeleton className="h-16 w-full" />
        <Skeleton className="h-16 w-full" />
        <Skeleton className="h-16 w-full" />
      </div>
    );
  }

  if (actionsError) {
    return (
      <Card>
        <CardContent className="text-sm text-destructive">
          {(actionsError as Error).message}
        </CardContent>
      </Card>
    );
  }

  if (filtered.length === 0) {
    return (
      <Card>
        <CardContent><EmptyState message={filter === "all" ? "还没有动态" : "这一档还没有记录"} /></CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-2">
      {notesError ? (
        <p className="text-xs text-destructive">
          日记没加载出来：{(notesError as Error).message}
        </p>
      ) : null}

      <Card>
        <CardContent className="space-y-3">
          {days.map((day) => (
            <section key={day.date}>
              <h3 className="flex items-baseline justify-between border-b pb-1 text-[11px] font-medium text-muted-foreground">
                <span className="tabular-nums">
                  {/^\d{4}-\d{2}-\d{2}$/.test(day.date)
                    ? `${day.date.slice(5)} ${weekdayLabel(day.date)}`
                    : day.date}
                </span>
                <span className="font-normal">{day.rows.length} 条</span>
              </h3>
              <ol>
                {day.rows.map((row) =>
                  row.kind === "run" ? (
                    <RunRow
                      key={rowKey(row)}
                      row={row}
                      notesById={notesById}
                      expanded={expanded === rowKey(row)}
                      onToggle={() =>
                        setExpanded((current) =>
                          current === rowKey(row) ? null : rowKey(row)
                        )
                      }
                      onOpenFull={() => setDetailRun(row)}
                      onOpenTrigger={(eventId) =>
                        setTriggerEvent({
                          id: eventId,
                          title: runTriggerTitle(row.run),
                        })
                      }
                    />
                  ) : row.kind === "skip" ? (
                    <SkipRow key={rowKey(row)} row={row} />
                  ) : (
                    <NoteRow
                      key={`note-${row.note.note_id}`}
                      row={row}
                      onOpen={() => setDetailNote(row.note)}
                    />
                  )
                )}
              </ol>
            </section>
          ))}

          {visible < filtered.length ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="w-full text-xs"
              onClick={() => setVisible((current) => current + PAGE_STEP)}
            >
              加载更多（还有 {filtered.length - visible} 条）
            </Button>
          ) : null}

          {truncated ? (
            <p className="text-[11px] text-muted-foreground">
              这里合流了最近 200 轮唤醒与 200 条日记，更早的用月历看。
            </p>
          ) : null}
        </CardContent>
      </Card>

      <AgentRecordSheet
        open={detailRun !== null}
        onOpenChange={(open) => {
          if (!open) setDetailRun(null);
        }}
        title={detailRun ? runTitle(detailRun.run) : "动态"}
        time={detailRun?.at}
        badges={detailRun ? <RecordBadges item={detailRun.run} /> : null}
      >
        {detailRun ? (
          <TimelineRecordDetail
            item={detailRun.run}
            extra={
              <RecordSection
                title={`产出（${detailRun.run.outputs.length}）`}
              >
                <OutputList
                  run={detailRun.run}
                  notesById={notesById}
                  compact
                />
              </RecordSection>
            }
          />
        ) : null}
      </AgentRecordSheet>

      <AgentRecordSheet
        open={detailNote !== null}
        onOpenChange={(open) => {
          if (!open) setDetailNote(null);
        }}
        title={detailNote?.subject ?? "日记"}
        time={detailNote?.created_at}
        badges={
          detailNote ? (
            <Badge variant="secondary" className="text-[10px] font-normal">
              置信 {formatRatioPct(detailNote.confidence, 0, false)}
            </Badge>
          ) : null
        }
      >
        {detailNote ? (
          <>
            <RecordSection title="正文">
              <Markdown>{detailNote.claim}</Markdown>
            </RecordSection>
            <RecordSection title="证据">
              {detailNote.evidence ? (
                <Markdown>{detailNote.evidence}</Markdown>
              ) : (
                <p className="text-sm text-muted-foreground">—</p>
              )}
            </RecordSection>
            <RecordSection title="基本信息">
              <RecordField label="时间">
                {formatRecordTime(detailNote.created_at)}
              </RecordField>
              <RecordField label="事实时点">
                {formatRecordTime(detailNote.as_of)}
              </RecordField>
              <RecordField label="主体">{detailNote.subject}</RecordField>
              <RecordField label="置信度">
                {formatRatioPct(detailNote.confidence, 0, false)}
              </RecordField>
              <CopyableId label="note_id" value={String(detailNote.note_id)} />
            </RecordSection>
          </>
        ) : null}
      </AgentRecordSheet>

      <TriggerEventSheet
        target={triggerEvent}
        agentId={agentId}
        onClose={() => setTriggerEvent(null)}
      />
    </div>
  );
}

function rowKey(row: DynamicRow): string {
  if (row.kind === "note") return `note-${row.note.note_id}`;
  if (row.kind === "skip") return `skip-${row.skip.event_id}`;
  const runId = row.run.detail?.run_id;
  return `run-${typeof runId === "string" || typeof runId === "number" ? runId : row.at}`;
}

function RunRow({
  row,
  notesById,
  expanded,
  onToggle,
  onOpenFull,
  onOpenTrigger,
}: {
  row: DynamicRunRow;
  notesById: Map<number, AgentNoteItem>;
  expanded: boolean;
  onToggle: () => void;
  onOpenFull: () => void;
  onOpenTrigger: (eventId: number) => void;
}) {
  const run = row.run;
  const counts = outputCounts(run);
  const state =
    typeof run.detail?.state === "string" ? run.detail.state : null;
  const outcome =
    typeof run.detail?.outcome === "string" ? run.detail.outcome : null;
  const duration = durationText(run.detail?.duration_ms);

  return (
    <li className="border-b border-border/60 last:border-0">
      <RecordRow
        onOpen={onToggle}
        label={runTitle(run)}
        actionLabel={expanded ? "收起明细" : "展开明细"}
        expanded={expanded}
        className="items-start py-2"
        trailing={
          <ChevronDown
            aria-hidden
            className={cn(
              "size-3.5 shrink-0 self-start text-muted-foreground/50 transition-transform",
              expanded && "rotate-180"
            )}
          />
        }
      >
        <span className="w-9 shrink-0 pt-0.5 text-right text-[11px] tabular-nums text-muted-foreground">
          {formatTime(row.at)}
        </span>
        <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-amber-500/15 text-amber-600">
          <Bot className="size-3" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="min-w-0 break-words text-sm leading-5">
              {runTitle(run)}
            </span>
            <span className="text-[11px] text-muted-foreground">
              {outputSummary(counts)}
            </span>
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
            {state ? <span>{labelOf(RUN_STATE_LABEL, state)}</span> : null}
            {outcome ? (
              <span>{labelOf(WAKE_OUTCOME_LABEL, outcome)}</span>
            ) : null}
            {duration ? <span>{duration}</span> : null}
          </div>
        </div>
      </RecordRow>

      {expanded ? (
        <RunExpanded
          run={run}
          notesById={notesById}
          onOpenFull={onOpenFull}
          onOpenTrigger={onOpenTrigger}
        />
      ) : null}
    </li>
  );
}

function RunExpanded({
  run,
  notesById,
  onOpenFull,
  onOpenTrigger,
}: {
  run: AgentActionItem;
  notesById: Map<number, AgentNoteItem>;
  onOpenFull: () => void;
  onOpenTrigger: (eventId: number) => void;
}) {
  const state =
    typeof run.detail?.state === "string" ? run.detail.state : null;
  const outcome =
    typeof run.detail?.outcome === "string" ? run.detail.outcome : null;
  const duration = durationText(run.detail?.duration_ms);
  const trigger =
    typeof run.detail?.trigger === "string" ? run.detail.trigger : null;
  const triggerTitle = runTriggerTitle(run);
  const triggerEventId = typeof run.event_id === "number" ? run.event_id : null;
  const facts = [
    state ? labelOf(RUN_STATE_LABEL, state) : null,
    outcome ? labelOf(WAKE_OUTCOME_LABEL, outcome) : null,
    duration,
  ].filter(Boolean);

  return (
    <div className="mb-2 ml-10 space-y-2 rounded-md border bg-muted/30 px-2.5 py-2 sm:ml-12">
      {facts.length > 0 ? (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
          {facts.map((fact, index) => (
            <span key={`${fact}-${index}`}>{fact}</span>
          ))}
        </div>
      ) : null}

      {trigger ? (
        <p className="flex flex-wrap items-baseline gap-x-1 text-[11px] text-muted-foreground">
          <span>触发</span>
          {triggerEventId !== null ? (
            <Button
              type="button"
              variant="link"
              className="h-auto gap-0.5 p-0 font-mono text-[11px]"
              onClick={() => onOpenTrigger(triggerEventId)}
            >
              {trigger}
              <ArrowUpRight aria-hidden className="size-3" />
            </Button>
          ) : (
            <span className="font-mono">{trigger}</span>
          )}
          {triggerTitle ? <span>· {triggerTitle}</span> : null}
        </p>
      ) : null}

      <OutputList run={run} notesById={notesById} />

      {run.related.length > 0 ? (
        <div className="flex flex-wrap gap-1">
          {run.related.map((related) => (
            <span
              key={`${related.type}-${related.value}`}
              className={cn("rounded-full border", chipSmClass)}
            >
              <span className="text-muted-foreground">{related.label} </span>
              <span className="font-mono">{related.value}</span>
            </span>
          ))}
        </div>
      ) : null}

      <div className="flex justify-end">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-6 px-1.5 text-[11px]"
          onClick={onOpenFull}
        >
          完整记录
        </Button>
      </div>
    </div>
  );
}

/**
 * 「没叫醒」一行：同一个流水里的另一种状态，不展开、不跳转。
 *
 * 只说明这条事件为什么没叫醒它；订阅侧的四类原因不落表，缺行不代表没被拦。
 */
function SkipRow({ row }: { row: Extract<DynamicRow, { kind: "skip" }> }) {
  const skip = row.skip;
  return (
    <li className="border-b border-border/60 last:border-0">
      <div className="flex gap-2 px-1.5 py-2">
        <span className="w-9 shrink-0 pt-0.5 text-right text-[11px] tabular-nums text-muted-foreground">
          {formatTime(row.at)}
        </span>
        <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground">
          <BellOff className="size-3" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="min-w-0 break-words text-sm leading-5 text-muted-foreground">
              {skip.title}
            </span>
            <Badge variant="outline" className="text-[10px] font-normal">
              未叫醒 · {gateReasonLabel(skip.reason)}
            </Badge>
          </div>
          <span className="font-mono text-[11px] text-muted-foreground">
            {skip.type}
          </span>
        </div>
      </div>
    </li>
  );
}

interface TriggerEventTarget {
  id: number;
  title: string | null;
}

/** 点「触发」打开闭环抽屉：这条事件本身是什么，以及它和同 trace 的上下游。 */
function TriggerEventSheet({
  target,
  agentId,
  onClose,
}: {
  target: TriggerEventTarget | null;
  agentId: AgentId;
  onClose: () => void;
}) {
  const trace = useEventTrace(target?.id ?? null, agentId);
  const event = trace.data?.event;
  const chain = trace.data?.chain ?? [];
  return (
    <AgentRecordSheet
      open={target !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
      title={target?.title ?? event?.type ?? "触发事件"}
      time={event?.as_of}
      timeLabel="事实时点 "
      badges={
        event ? (
          <Badge variant="outline" className="font-mono text-[10px] font-normal">
            {event.type}
          </Badge>
        ) : null
      }
    >
      {trace.isError ? (
        <p className="text-sm text-destructive">
          {(trace.error as Error).message}
        </p>
      ) : !event ? (
        <Skeleton className="h-24 w-full" />
      ) : (
        <>
          <RecordSection title="基本信息">
            <RecordField label="事件" mono>
              #{event.id}
            </RecordField>
            <RecordField label="主体" mono>
              {event.subject_type} · {event.subject_id}
            </RecordField>
            <RecordField label="来源">{event.origin || "—"}</RecordField>
            <RecordField label="发生">
              {formatRecordTime(event.created_at)}
            </RecordField>
            <CopyableId label="trace" value={event.trace_id} />
          </RecordSection>
          <RecordSection title="payload">
            <pre className="max-h-72 overflow-auto rounded-md bg-muted/40 p-2 text-[11px] leading-relaxed">
              {JSON.stringify(event.payload ?? {}, null, 2)}
            </pre>
          </RecordSection>
          {chain.length > 1 ? (
            <RecordSection title={`同 trace 链路（${chain.length}）`}>
              {chain.map((node) => (
                <div
                  key={node.id}
                  className={cn(
                    "flex items-baseline gap-2 text-[11px]",
                    node.id === event.id && "font-medium"
                  )}
                >
                  <span className="w-14 shrink-0 tabular-nums text-muted-foreground">
                    {formatTime(node.created_at)}
                  </span>
                  <span className="shrink-0 font-mono">{node.type}</span>
                  <span className="min-w-0 flex-1 truncate text-muted-foreground">
                    {node.origin}
                  </span>
                </div>
              ))}
            </RecordSection>
          ) : null}
        </>
      )}
    </AgentRecordSheet>
  );
}

function OutputList({
  run,
  notesById,
  compact = false,
}: {
  run: AgentActionItem;
  notesById: Map<number, AgentNoteItem>;
  compact?: boolean;
}) {
  if (run.outputs.length === 0) {
    return (
      <p className="text-[11px] text-muted-foreground">这一轮没有落库产出。</p>
    );
  }
  return (
    <ul className="space-y-1">
      {run.outputs.map((output) => {
        const note =
          output.kind === "note"
            ? notesById.get(Number(output.id))
            : undefined;
        return (
          <li
            key={`${output.kind}-${output.id}`}
            className={cn(
              "rounded-md border bg-background px-2 py-1.5",
              compact && "px-2 py-1"
            )}
          >
            <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
              <Badge
                variant="outline"
                className="text-[10px] font-normal"
              >
                {labelOf(AGENT_OUTPUT_KIND_LABEL, output.kind)}
              </Badge>
              <span className="min-w-0 break-words text-xs leading-5">
                {output.title}
              </span>
              <span className="ml-auto text-[10px] tabular-nums text-muted-foreground">
                {formatTime(output.at)}
              </span>
            </div>
            {note ? (
              <Markdown className="mt-1 line-clamp-3 text-[11px]">
                {note.claim}
              </Markdown>
            ) : null}
            {note?.evidence ? (
              <p className="mt-0.5 line-clamp-2 text-[11px] text-muted-foreground">
                {note.evidence}
              </p>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}

function NoteRow({
  row,
  onOpen,
}: {
  row: Extract<DynamicRow, { kind: "note" }>;
  onOpen: () => void;
}) {
  const note = row.note;
  return (
    <li className="border-b border-border/60 last:border-0">
      <RecordRow
        onOpen={onOpen}
        label={note.subject}
        className="items-start py-2"
      >
        <span className="w-9 shrink-0 pt-0.5 text-right text-[11px] tabular-nums text-muted-foreground">
          {formatTime(row.at)}
        </span>
        <span className="mt-0.5 flex size-5 shrink-0 items-center justify-center rounded-full bg-muted text-muted-foreground">
          <NotebookPen className="size-3" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
            <span className="min-w-0 break-words text-sm leading-5">
              {note.subject}
            </span>
            <Badge variant="secondary" className="text-[10px] font-normal">
              {AGENT_OUTPUT_KIND_LABEL.note}
            </Badge>
            <span className="text-[11px] text-muted-foreground">
              置信 {formatRatioPct(note.confidence, 0, false)}
            </span>
          </div>
          <Markdown className="mt-0.5 line-clamp-2 text-[11px] text-muted-foreground">
            {note.claim}
          </Markdown>
        </div>
      </RecordRow>
    </li>
  );
}
