import type { AgentId } from "@/lib/identity-ids";
import { useState } from "react";
import { CalendarClock, ChevronRight } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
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
import { Input } from "@/components/ui/input";
import { Skeleton } from "@/components/ui/skeleton";
import type { CommitmentOccurrence, CommitmentView } from "@/lib/commitment-api";
import {
  commitmentCadenceText,
  commitmentRequirementsText,
  commitmentScheduleText,
  commitmentStatusVariant,
  occurrenceClaimText,
  occurrenceEvidenceText,
} from "@/lib/commitment-display";
import {
  useAgentCommitments,
  useCancelCommitment,
  useRescheduleCommitment,
} from "@/lib/commitment-queries";
import { formatDate, formatTime } from "@/lib/format";

function timeText(iso: string | null) {
  if (!iso) return "—";
  return `${formatDate(iso)} ${formatTime(iso)}`;
}

function latestOccurrence(view: CommitmentView): CommitmentOccurrence | null {
  return view.occurrences.length
    ? view.occurrences[view.occurrences.length - 1]
    : null;
}

/** 承诺卡：只看服务端 verdict，不根据 run/工具名自己判完成。 */
export function AgentCommitmentsCard({ agentId }: { agentId: AgentId }) {
  const query = useAgentCommitments(agentId);
  const [selected, setSelected] = useState<CommitmentView | null>(null);
  const [cancelTarget, setCancelTarget] = useState<CommitmentView | null>(null);
  const [rescheduleTarget, setRescheduleTarget] = useState<CommitmentView | null>(
    null
  );
  const [dueInput, setDueInput] = useState("");
  const cancel = useCancelCommitment(agentId);
  const reschedule = useRescheduleCommitment(agentId);

  if (query.isLoading) return <Skeleton className="h-24 w-full md:col-span-2" />;
  if (query.error) {
    return (
      <Card className="md:col-span-2">
        <CardContent className="text-sm text-destructive">
          {(query.error as Error).message}
        </CardContent>
      </Card>
    );
  }

  // 被改期的旧承诺也要留在列表里：用户要能对上方才那条和替代它的新承诺。
  const items = query.data?.items ?? [];

  return (
    <Card className="md:col-span-2">
      <CardHeaderRow>
        <CardTitle className="flex items-center gap-1.5 text-sm">
          <CalendarClock className="size-4 text-muted-foreground" />
          承诺
          <span className="text-[11px] font-normal tabular-nums text-muted-foreground">
            {items.filter((item) => item.commitment.canceled_at === null).length}
          </span>
        </CardTitle>
      </CardHeaderRow>
      <CardContent className="space-y-1.5">
        {items.length === 0 ? (
          <EmptyState message="还没有跨轮承诺" />
        ) : (
          items.map((item) => {
            const latest = latestOccurrence(item);
            return (
              <button
                key={item.commitment.commitment_id}
                type="button"
                className="flex w-full items-start gap-2 rounded-md border p-2 text-left text-sm hover:bg-accent/40"
                onClick={() => setSelected(item)}
              >
                <span className="min-w-0 flex-1">
                  <span className="block truncate">{item.commitment.title}</span>
                  <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[11px] text-muted-foreground">
                    <span>{commitmentCadenceText(item.commitment)}</span>
                    <span>
                      {commitmentScheduleText(item) === "已排程"
                        ? `下次 ${timeText(item.next_trigger_at)}`
                        : commitmentScheduleText(item)}
                    </span>
                  </span>
                </span>
                {latest ? (
                  <Badge
                    variant={commitmentStatusVariant(latest.status)}
                    className="shrink-0 text-[10px] font-normal"
                  >
                    {latest.status_text}
                  </Badge>
                ) : null}
                <ChevronRight className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
              </button>
            );
          })
        )}
      </CardContent>

      <Dialog
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-lg">
          {selected ? (
            <>
              <DialogHeader>
                <DialogTitle className="pr-6 text-sm">
                  {selected.commitment.title}
                </DialogTitle>
              </DialogHeader>
              <div className="space-y-3 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant="outline" className="text-[10px] font-normal">
                    {commitmentCadenceText(selected.commitment)}
                  </Badge>
                  {selected.commitment.superseded_by ? (
                    <Badge variant="outline" className="text-[10px] font-normal">
                      已被改期替代
                    </Badge>
                  ) : selected.commitment.canceled_at ? (
                    <Badge variant="outline" className="text-[10px] font-normal">
                      已取消
                    </Badge>
                  ) : selected.scheduled ? (
                    <Badge variant="secondary" className="text-[10px] font-normal">
                      下次 {timeText(selected.next_trigger_at)}
                    </Badge>
                  ) : (
                    <Badge
                      variant="destructive"
                      className="text-[10px] font-normal"
                    >
                      未排程
                    </Badge>
                  )}
                </div>

                {commitmentRequirementsText(selected) ? (
                  <p className="text-[11px] text-muted-foreground">
                    {commitmentRequirementsText(selected)}
                  </p>
                ) : null}
                {selected.commitment.verification_note ? (
                  <p className="text-[11px] text-muted-foreground">
                    {selected.commitment.verification_note}
                  </p>
                ) : null}
                {!selected.scheduled &&
                !selected.commitment.canceled_at &&
                selected.scheduling_reason_text.length ? (
                  <p className="text-[11px] text-destructive">
                    {selected.scheduling_reason_text.join("；")}
                  </p>
                ) : null}

                {selected.source_message ? (
                  <section className="rounded-md border p-2">
                    <div className="mb-1 text-[11px] text-muted-foreground">
                      {selected.source_message.recalled ? "原话（已撤回）" : "原话"}
                    </div>
                    <p className="whitespace-pre-wrap">
                      {selected.source_message.content}
                    </p>
                  </section>
                ) : null}
                {selected.reply_message ? (
                  <section className="rounded-md border p-2">
                    <div className="mb-1 text-[11px] text-muted-foreground">
                      当时的答复
                    </div>
                    <p className="whitespace-pre-wrap">
                      {selected.reply_message.content}
                    </p>
                  </section>
                ) : null}

                <section>
                  <div className="mb-1 text-[11px] text-muted-foreground">
                    历次
                  </div>
                  {selected.occurrences.length === 0 ? (
                    <p>还没有到过执行时点。</p>
                  ) : (
                    <ul className="space-y-2">
                      {selected.occurrences.map((occurrence) => (
                        <li
                          key={occurrence.agenda_id}
                          className="rounded-md border p-2"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="tabular-nums text-muted-foreground">
                              {timeText(occurrence.occurrence_at)}
                            </span>
                            <Badge
                              variant={commitmentStatusVariant(occurrence.status)}
                              className="text-[10px] font-normal"
                            >
                              {occurrence.status_text}
                            </Badge>
                          </div>
                          {occurrence.reason_text.length ? (
                            <p className="mt-1">{occurrence.reason_text.join("；")}</p>
                          ) : null}
                          {occurrenceClaimText(occurrence) ? (
                            <p className="mt-1 text-muted-foreground">
                              {occurrenceClaimText(occurrence)}
                            </p>
                          ) : null}
                          <p className="mt-1 break-all font-mono text-[10px] text-muted-foreground">
                            {occurrenceEvidenceText(occurrence)}
                          </p>
                          {occurrence.next_occurrence_at ? (
                            <p className="mt-1 text-[11px] text-muted-foreground">
                              下一次 {timeText(occurrence.next_occurrence_at)}
                            </p>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  )}
                </section>
              </div>
              <DialogFooter>
                {selected.commitment.canceled_at === null &&
                selected.commitment.superseded_by === null ? (
                  <>
                    <Button
                      variant="outline"
                      onClick={() => {
                        setDueInput(
                          selected.next_trigger_at
                            ? selected.next_trigger_at.slice(0, 16)
                            : ""
                        );
                        setRescheduleTarget(selected);
                        setSelected(null);
                      }}
                    >
                      改期
                    </Button>
                    <Button
                      variant="destructive"
                      onClick={() => {
                        setCancelTarget(selected);
                        setSelected(null);
                      }}
                    >
                      取消承诺
                    </Button>
                  </>
                ) : null}
              </DialogFooter>
            </>
          ) : null}
        </DialogContent>
      </Dialog>

      <Dialog
        open={rescheduleTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRescheduleTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="pr-6 text-sm">改到什么时候</DialogTitle>
          </DialogHeader>
          <Input
            type="datetime-local"
            value={dueInput}
            onChange={(event) => setDueInput(event.target.value)}
          />
          {reschedule.error ? (
            <p className="text-xs text-destructive">
              {(reschedule.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRescheduleTarget(null)}>
              不改
            </Button>
            <Button
              disabled={!dueInput || reschedule.isPending}
              onClick={() => {
                if (!rescheduleTarget || !dueInput) return;
                reschedule.mutate(
                  {
                    commitmentId: rescheduleTarget.commitment.commitment_id,
                    input: {
                      title: rescheduleTarget.commitment.title,
                      due_at: `${dueInput}:00+08:00`,
                      cadence: rescheduleTarget.commitment.cadence,
                      cadence_weekday:
                        rescheduleTarget.commitment.cadence_weekday ?? null,
                      required_tools: rescheduleTarget.commitment.required_tools,
                      required_artifacts:
                        rescheduleTarget.commitment.required_artifacts,
                      execution_window_seconds:
                        rescheduleTarget.commitment.execution_window_seconds,
                    },
                  },
                  { onSuccess: () => setRescheduleTarget(null) }
                );
              }}
            >
              {reschedule.isPending ? "改期中…" : "改期"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={cancelTarget !== null}
        onOpenChange={(open) => {
          if (!open) setCancelTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="pr-6 text-sm">取消这条承诺？</DialogTitle>
          </DialogHeader>
          <p className="text-xs text-muted-foreground">
            未来还没派发的日程会撤掉；已经发生过、带执行证据的记录会保留。
          </p>
          {cancel.error ? (
            <p className="text-xs text-destructive">
              {(cancel.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setCancelTarget(null)}>
              保留
            </Button>
            <Button
              variant="destructive"
              disabled={cancel.isPending}
              onClick={() => {
                if (!cancelTarget) return;
                cancel.mutate(cancelTarget.commitment.commitment_id, {
                  onSuccess: () => setCancelTarget(null),
                });
              }}
            >
              {cancel.isPending ? "取消中…" : "取消承诺"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
