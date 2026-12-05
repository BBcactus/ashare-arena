import type { AgentId } from "@/lib/identity-ids";
/** 详情页后四个分区：事件 / 行动 / 日记 / 记忆。
 *
 * 和后端的四个只读视角一一对应（`docs/my-agent.md` §8）：
 * 事件 = 它被什么打扰；行动 = 每一轮干了什么；日记 = 它写下的判断；记忆 = 它现在记得什么。
 * 四块共用同一个「卡片 + 时间线 + 后端分页」外壳，避免各写一套分页和空态。
 * 列表里的摘要是截断的，点开走 `AgentRecordSheet` 看完整内容（五个列表同一套交互）。
 */
import { useState, type ReactNode } from "react";
import { Activity, BookOpen, Brain, ChevronDown, Clock, Zap } from "lucide-react";

import {
  AgentRecordSheet,
  CopyableId,
  JsonBlock,
  RecordBadges,
  RecordField,
  RecordRow,
  RecordSection,
  TimelineRecordDetail,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import { TimelineRow } from "@/components/agents/agent-history";
import { MemoryFilesCard, MemoryFilePreviewContent, PlanDetailFields } from "@/components/agents/agent-memory-details";
import { AgentMemoryGraphPanel } from "@/components/agents/agent-memory-graph";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Markdown } from "@/components/ui/markdown";
import { Pagination } from "@/components/ui/pagination";
import { Skeleton } from "@/components/ui/skeleton";
import { Textarea } from "@/components/ui/textarea";
import { formatDate, formatRatioPct, formatTime } from "@/lib/format";
import {
  planHistoryRows,
  planRecentlyChanged,
} from "@/lib/plan-history";
import {
  AGENDA_KIND_LABEL,
  AGENDA_STATUS_LABEL,
  AGENT_OUTPUT_KIND_LABEL,
  PLAN_STATUS_LABEL,
  labelOf,
} from "@/lib/labels";
import {
  useAgentActions,
  useAgentEvents,
  useAgentMemory,
  useAgentMemoryFile,
  useAgentMemoryFiles,
  useAgentNotes,
  useCloseAgentAgenda,
} from "@/lib/user-queries";
import {
  AGENT_EVENT_CATEGORIES,
  fetchAgentMemoryFile,
  fetchAgentMemoryGraph,
  type AgentActionItem,
  type AgentHistoryItem,
  type AgentMemory as AgentMemoryFact,
  type AgentMemoryFile,
  type AgentNoteItem,
} from "@/lib/user-auth";
import type { MemoryGraphClient } from "@/lib/memory-graph";
import type { PaginationMeta } from "@/lib/types";

const PAGE_SIZE = 20;

/** owner 侧取数：JWT 通道，与管理后台只差这一层。 */
const ownerMemoryGraphClient: MemoryGraphClient = {
  loadGraph: (agentId, status) => fetchAgentMemoryGraph(agentId, status),
  loadFile: (agentId, path) => fetchAgentMemoryFile(agentId, path),
};

/** 卡片 + 时间线 + 分页：四块共用（加载 / 错误 / 空态一并收在这里）。 */
function FeedSection<T>({
  title,
  icon,
  items,
  pagination,
  loading,
  error,
  empty,
  renderItem,
  onPage,
}: {
  title: string;
  icon: ReactNode;
  items: T[];
  pagination?: PaginationMeta;
  loading: boolean;
  error: unknown;
  empty: string;
  renderItem: (item: T, index: number) => ReactNode;
  onPage: (next: number) => void;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          {icon}
          {title}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        {loading ? (
          <div className="space-y-2">
            <Skeleton className="h-10 w-full" />
            <Skeleton className="h-10 w-full" />
          </div>
        ) : error ? (
          <p className="py-3 text-sm text-destructive">{(error as Error).message}</p>
        ) : items.length === 0 ? (
          <p className="py-3 text-sm text-muted-foreground">{empty}</p>
        ) : (
          <ol>{items.map((item, index) => renderItem(item, index))}</ol>
        )}
        <Pagination pagination={pagination} onChange={onPage} className="mt-2" />
      </CardContent>
    </Card>
  );
}

/** 事件：关于它的 + 投递给它的，可按分类过滤。 */
export function AgentEvents({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [category, setCategory] = useState<string | null>(null);
  const [selected, setSelected] = useState<AgentHistoryItem | null>(null);
  const query = useAgentEvents(agentId, page, PAGE_SIZE, category);
  const items: AgentHistoryItem[] = query.data?.items ?? [];

  const pick = (next: string | null) => {
    setCategory(next);
    setPage(1);
  };

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-1">
        <Button
          size="sm"
          variant={category === null ? "secondary" : "ghost"}
          className="h-7 px-2 text-[11px]"
          onClick={() => pick(null)}
        >
          全部
        </Button>
        {AGENT_EVENT_CATEGORIES.map((item) => (
          <Button
            key={item.value}
            size="sm"
            variant={category === item.value ? "secondary" : "ghost"}
            className="h-7 px-2 text-[11px]"
            onClick={() => pick(item.value)}
          >
            {item.label}
          </Button>
        ))}
      </div>
      <FeedSection
        title="事件"
        icon={<Zap className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="还没有事件。"
        onPage={setPage}
        renderItem={(item, index) => (
          <TimelineRow
            key={`${item.event_id ?? index}-${item.at}`}
            item={item}
            last={index === items.length - 1}
            onOpen={() => setSelected(item)}
          />
        )}
      />

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.title ?? ""}
        time={selected?.at}
        badges={selected ? <RecordBadges item={selected} /> : null}
      >
        {selected ? <TimelineRecordDetail item={selected} /> : null}
      </AgentRecordSheet>
    </div>
  );
}

/** 行动：一轮唤醒 = 一条；唤起原因、耗时、结果，以及这一轮的产出。 */
export function AgentActions({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AgentActionItem | null>(null);
  const query = useAgentActions(agentId, page, PAGE_SIZE);
  const items: AgentActionItem[] = query.data?.items ?? [];

  return (
    <div className="space-y-2">
      <FeedSection
        title="行动"
        icon={<Activity className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="还没有执行记录。"
        onPage={setPage}
        renderItem={(item, index) => (
          <TimelineRow
            key={`${index}-${item.at}`}
            item={item}
            last={index === items.length - 1}
            onOpen={() => setSelected(item)}
            extra={
              item.outputs.length === 0 ? null : (
                <div className="mt-1 flex flex-wrap gap-1">
                  {item.outputs.map((output) => (
                    <Badge
                      key={`${output.kind}-${output.id}`}
                      variant="outline"
                      className="max-w-full truncate text-[10px] font-normal"
                    >
                      {output.title}
                    </Badge>
                  ))}
                </div>
              )
            }
          />
        )}
      />

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.title ?? ""}
        time={selected?.at}
        badges={selected ? <RecordBadges item={selected} /> : null}
      >
        {selected ? (
          <TimelineRecordDetail
            item={selected}
            extra={
              selected.outputs.length === 0 ? null : (
                <RecordSection title={`产出（${selected.outputs.length}）`}>
                  <div className="flex flex-col gap-1">
                    {selected.outputs.map((output) => (
                      <div
                        key={`${output.kind}-${output.id}`}
                        className="flex flex-wrap items-baseline gap-2 rounded-md border px-2 py-1 text-xs"
                      >
                        <span className="text-muted-foreground">
                          {labelOf(AGENT_OUTPUT_KIND_LABEL, output.kind)}
                        </span>
                        <span className="min-w-0 break-words">
                          {output.title}
                        </span>
                        <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
                          {formatRecordTime(output.at)}
                        </span>
                      </div>
                    ))}
                  </div>
                </RecordSection>
              )
            }
          />
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}

/** 日记：`note` 时间倒序，一条 = 一次判断。 */
export function AgentNotes({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AgentNoteItem | null>(null);
  const query = useAgentNotes(agentId, page, PAGE_SIZE);
  const items: AgentNoteItem[] = query.data?.items ?? [];

  return (
    <div className="space-y-2">
      <FeedSection
        title="日记"
        icon={<BookOpen className="size-4 text-muted-foreground" />}
        items={items}
        pagination={query.data?.pagination}
        loading={query.isLoading}
        error={query.error}
        empty="它还没写下判断。"
        onPage={setPage}
        renderItem={(note, index) => (
          <li
            key={note.note_id}
            className={index === items.length - 1 ? "" : "border-b"}
          >
            <RecordRow
              onOpen={() => setSelected(note)}
              label={note.subject}
              className="py-2"
            >
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span className="text-sm font-medium">{note.subject}</span>
                  <Badge variant="outline" className="text-[10px] font-normal">
                    置信 {formatRatioPct(note.confidence, 0, false)}
                  </Badge>
                  <span className="ml-auto text-[11px] tabular-nums text-muted-foreground">
                    {formatDate(note.created_at)} {formatTime(note.created_at)}
                  </span>
                </div>
                <Markdown className="mt-1 line-clamp-3">{note.claim}</Markdown>
                {note.evidence ? (
                  <p className="mt-1 truncate text-[11px] text-muted-foreground">
                    {note.evidence}
                  </p>
                ) : null}
              </div>
            </RecordRow>
          </li>
        )}
      />

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected?.subject ?? ""}
        time={selected?.created_at}
        badges={
          selected ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              置信 {formatRatioPct(selected.confidence, 0, false)}
            </Badge>
          ) : null
        }
      >
        {selected ? (
          <>
            <RecordSection title="正文">
              <Markdown>{selected.claim}</Markdown>
            </RecordSection>
            {selected.evidence ? (
              <RecordSection title="证据">
                <Markdown>{selected.evidence}</Markdown>
              </RecordSection>
            ) : null}
            <RecordSection title="基本信息">
              <RecordField label="时间">
                {formatRecordTime(selected.created_at)}
              </RecordField>
              <RecordField label="事实时点">
                {formatRecordTime(selected.as_of)}
              </RecordField>
              <RecordField label="主体">{selected.subject || "—"}</RecordField>
              <RecordField label="置信度">
                {formatRatioPct(selected.confidence, 0, false)}
              </RecordField>
              <CopyableId label="note_id" value={String(selected.note_id)} />
            </RecordSection>
          </>
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}

type MemoryPlan = AgentMemoryFact["plans"][number];

function AgentMemoryFiles({ agentId }: { agentId: AgentId }) {
  const query = useAgentMemoryFiles(agentId);
  const [selection, setSelection] = useState<{ agentId: AgentId; file: AgentMemoryFile } | null>(null);
  const selected = selection?.agentId === agentId ? selection.file : null;
  const preview = useAgentMemoryFile(agentId, selected?.path ?? null);
  return <>
    <MemoryFilesCard items={query.data?.items} loading={query.isLoading}
      error={query.error} onRetry={() => { void query.refetch(); }}
      onPreview={(file) => setSelection({ agentId, file })} />
    <AgentRecordSheet open={selected != null} onOpenChange={(open) => { if (!open) setSelection(null); }}
      title={selected?.path ?? "记忆文件"} time={preview.data?.updated_at ?? selected?.updated_at}
      timeLabel="快照更新 " badges={<Badge variant="outline">记忆文件</Badge>}>
      <MemoryFilePreviewContent file={preview.data} loading={preview.isLoading}
        error={preview.error} onRetry={() => { void preview.refetch(); }} />
    </AgentRecordSheet>
  </>;
}
type MemoryAgenda = AgentMemoryFact["agenda"][number];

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

/** 记忆列表里可点开的两种条目（计划 / 议程）；立场与看板是整段正文，直接展示。 */
type MemoryRecord =
  | { kind: "plan"; plan: MemoryPlan }
  | { kind: "agenda"; agenda: MemoryAgenda };

/** 记忆：当前快照。议程分两段——未结的（due / pending）在前，已收尾的折在下面。 */
export function AgentMemory({ agentId }: { agentId: AgentId }) {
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

  const { desk, plans, agenda, notes, agenda_totals: agendaTotals } = memory;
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
  const empty =
    !desk.thesis &&
    desk.watchlist.length === 0 &&
    desk.open_questions.length === 0 &&
    plans.length === 0 &&
    agenda.length === 0 &&
    notes.count === 0;

  const recordTitle =
    selected === null
      ? ""
      : selected.kind === "plan"
        ? selected.plan.thesis
        : selected.agenda.question;
  const recordTime =
    selected === null
      ? null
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
      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-1.5 text-sm">
            <Brain className="size-4 text-muted-foreground" />
            记忆
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          <AgentMemoryGraphPanel agentId={agentId} client={ownerMemoryGraphClient} />
          {empty ? null : (
            <>
              {desk.thesis ? <Markdown>{desk.thesis}</Markdown> : null}
              {desk.watchlist.length > 0 ? (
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
              {desk.open_questions.length > 0 ? (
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
                <span>判断 {notes.count} 条</span>
              </div>
            </>
          )}
        </CardContent>
      </Card>

      {plans.length > 0 ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">活着的计划</CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5">
            {plans.map((plan) => (
              <RecordRow
                key={plan.plan_id}
                onOpen={() => setSelected({ kind: "plan", plan })}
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
      ) : null}

      <AgentMemoryFiles agentId={agentId} />

      {openAgenda.length > 0 ? (
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">
              惦记着的事
              <span className="ml-1.5 text-[11px] font-normal tabular-nums text-muted-foreground">
                {agendaTotals.open}
              </span>
            </CardTitle>
          </CardHeader>
          <CardContent className="space-y-1.5">
            {openAgenda.map((item) => (
              <RecordRow
                key={item.agenda_id}
                onOpen={() => setSelected({ kind: "agenda", agenda: item })}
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
                  onClick={() => {
                    setClaim("");
                    setClosing(item);
                  }}
                >
                  标记完成
                </Button>
              </RecordRow>
            ))}
          </CardContent>
        </Card>
      ) : null}

      {agendaTotals.closed > 0 ? (
        <Card>
          <CardHeader>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setShowClosed((value) => !value)}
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
                {agendaTotals.closed}
              </span>
            </Button>
          </CardHeader>
          {showClosed ? (
            <CardContent className="space-y-1.5">
              {closedAgenda.map((item) => (
                <RecordRow
                  key={item.agenda_id}
                  onOpen={() => setSelected({ kind: "agenda", agenda: item })}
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
        </Card>
      ) : null}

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
          selected ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              {selected.kind === "plan"
                ? labelOf(PLAN_STATUS_LABEL, selected.plan.status)
                : labelOf(AGENDA_STATUS_LABEL, selected.agenda.status)}
            </Badge>
          ) : null
        }
      >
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
                <p className="text-[12px] text-muted-foreground">
                  本功能上线前的变更没有记录。
                </p>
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
