import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { listAdminAgentCommitments } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type { CommitmentOccurrence, CommitmentView } from "@/lib/commitment-api";
import {
  commitmentRequirementsText,
  commitmentStatusVariant,
  occurrenceClaimText,
  occurrenceEvidenceText,
} from "@/lib/commitment-display";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { EmptyState, ErrorState, TableSkeleton, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  commitmentMetaLine,
  commitmentSourceLead,
  latestCommitmentOccurrence,
} from "../agent-model";

const COMMITMENTS_EMPTY_MESSAGE = "这个 agent 还没有跨轮承诺";
const COMMITMENTS_STALE_MS = 15_000;

const OCCURRENCE_COLUMNS: readonly DataTableColumn<CommitmentOccurrence>[] = [
  {
    id: "occurrence_at",
    header: "时点",
    cell: (occurrence) => (
      <span className="whitespace-nowrap text-xs tabular-nums">
        {formatBeijingTime(occurrence.occurrence_at, {
          date: true,
          fallback: "—",
        })}
      </span>
    ),
  },
  {
    id: "status",
    header: "结果",
    cell: (occurrence) => (
      <Badge variant={commitmentStatusVariant(occurrence.status)}>
        {occurrence.status_text}
      </Badge>
    ),
  },
  {
    id: "reason",
    header: "原因",
    cell: (occurrence) => {
      const claim = occurrenceClaimText(occurrence);
      return (
        <div className="max-w-64 text-xs">
          <div>{occurrence.reason_text.join("；") || "—"}</div>
          {claim ? (
            <div className="text-[11px] text-muted-foreground">{claim}</div>
          ) : null}
        </div>
      );
    },
  },
  {
    id: "evidence",
    header: "证据",
    cell: (occurrence) => (
      <span className="block max-w-64 font-mono text-[10px] break-all text-muted-foreground">
        {occurrenceEvidenceText(occurrence)}
      </span>
    ),
  },
];

function CommitmentBlock({ view }: { readonly view: CommitmentView }) {
  const latest = latestCommitmentOccurrence(view);
  const requirements = commitmentRequirementsText(view);
  const blockingReasons =
    !view.scheduled &&
    !view.commitment.canceled_at &&
    view.scheduling_reason_text.length > 0
      ? view.scheduling_reason_text.join("；")
      : "";
  const source = view.source_message;
  const reply = view.reply_message;

  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div className="min-w-0 space-y-0.5">
            <CardTitle className="break-words text-sm">
              {view.commitment.title}
            </CardTitle>
            <p className="text-xs text-muted-foreground">
              {commitmentMetaLine(view)}
            </p>
          </div>
          {latest ? (
            <Badge variant={commitmentStatusVariant(latest.status)}>
              {latest.status_text}
            </Badge>
          ) : (
            <Badge variant="outline">尚无执行时点</Badge>
          )}
        </div>
      </CardHeader>
      <CardContent className="space-y-2">
        {source ? (
          <blockquote className="border-l-2 pl-2 text-xs text-muted-foreground">
            {commitmentSourceLead(source.recalled)}
            <span className="line-clamp-3 whitespace-pre-wrap">
              {source.content}
            </span>
          </blockquote>
        ) : null}
        {reply ? (
          <blockquote className="border-l-2 pl-2 text-xs text-muted-foreground">
            当时的答复：
            <span className="line-clamp-3 whitespace-pre-wrap">
              {reply.content}
            </span>
          </blockquote>
        ) : null}
        {requirements ? (
          <p className="text-[11px] text-muted-foreground">{requirements}</p>
        ) : null}
        {view.commitment.verification_note ? (
          <p className="text-[11px] text-muted-foreground">
            {view.commitment.verification_note}
          </p>
        ) : null}
        {blockingReasons ? (
          <p className="text-[11px] text-destructive">{blockingReasons}</p>
        ) : null}
        <DataTable<CommitmentOccurrence>
          columns={OCCURRENCE_COLUMNS}
          rows={view.occurrences}
          rowKey={(occurrence) => occurrence.agenda_id}
          isEmpty={view.occurrences.length === 0}
          empty={{ message: "还没到过执行时点" }}
          caption="承诺到期实例"
          unit="次"
        />
      </CardContent>
    </Card>
  );
}

/**
 * 资产 / 承诺（旧 `AdminAgentCommitmentsTab` parity；只读）。
 *
 * - 每条承诺一张卡：标题 + 节奏 / 排程状态 + 最新一次结果徽章；原话 / 答复 / 执行要求 / 阻塞原因；
 * - 到期实例表：时点、结果、原因（含模型自称）、证据（run / 工具 / 产物 id），缺证据写 `—`；
 * - 没有任何承诺时单独空态，承诺存在但还没到执行时点时卡内空态。
 */
export function CommitmentsTab({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.commitments(agentId),
    queryFn: () => listAdminAgentCommitments(agentId),
    retry: false,
    refetchOnWindowFocus: true,
    staleTime: COMMITMENTS_STALE_MS,
  });

  const data = query.data;
  const items = React.useMemo(() => data?.items ?? [], [data]);
  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);
  const firstLoading = query.isLoading && !data;
  const firstError = !data && query.error;

  return (
    <div className="min-w-0 space-y-3" data-slot="agent-commitments-tab">
      {staleError ? (
        <>
          <ErrorState
            inline
            message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
            requestId={asyncErrorRequestId(staleError)}
            onRetry={() => {
              void query.refetch();
            }}
          />
          <StatusBadge tone="warning">非最新</StatusBadge>
        </>
      ) : null}
      {updating ? <UpdatingNotice /> : null}
      {firstLoading ? (
        <TableSkeleton rows={4} />
      ) : firstError ? (
        <Card>
          <CardContent>
            <ErrorState
              message={adminErrorMessage(firstError)}
              requestId={asyncErrorRequestId(firstError)}
              onRetry={() => {
                void query.refetch();
              }}
            />
          </CardContent>
        </Card>
      ) : items.length === 0 ? (
        <Card>
          <CardContent>
            <EmptyState message={COMMITMENTS_EMPTY_MESSAGE} />
          </CardContent>
        </Card>
      ) : (
        items.map((view) => (
          <CommitmentBlock
            key={view.commitment.commitment_id}
            view={view}
          />
        ))
      )}
    </div>
  );
}
