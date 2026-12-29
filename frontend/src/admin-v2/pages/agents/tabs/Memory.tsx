import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { AdminMarkdown as Markdown } from "../../../ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { AgentMemoryGraphPanel } from "@/components/agents/agent-memory-graph";
import {
  AgentRecordSheet,
  JsonBlock,
  RecordField,
  RecordRow,
  RecordSection,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import {
  getAdminAgentMemory,
  getAdminAgentSessionDigests,
  retryAdminAgentSessionDigest,
  type AdminAgentMemory,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatRatioPct } from "@/lib/format";
import { PLAN_STATUS_LABEL, labelOf } from "@/lib/labels";
import { adminMemoryGraphClient } from "@/lib/memory-graph-client";
import { recallLineLabel } from "@/lib/session-recall-display";
import { adminInvalidationKeys } from "../../../api/invalidate";
import { qk } from "../../../api/query-keys";
import { useAdminMutation } from "../../../api/use-admin-mutation";
import { AsyncContent } from "../../../ui/async-content";
import { EmptyState } from "../../../ui/states";
import { StatusBadge, type StatusTone } from "../../../ui/status-badge";
import { v2Path } from "../../../paths";

type Selection =
  | { kind: "desk" }
  | { kind: "note"; item: AdminAgentMemory["notes"][number] }
  | { kind: "agenda"; item: AdminAgentMemory["agenda"][number] }
  | { kind: "plan"; item: AdminAgentMemory["plans"][number] };

function confidence(value: number) {
  return formatRatioPct(value, 0, false);
}

const DIGEST_STATE_LABEL: Record<string, string> = {
  idle: "已跟上",
  pending: "待摘要",
  running: "生成中",
  failed: "失败",
};

function digestStateTone(state: string): StatusTone {
  if (state === "failed") return "danger";
  if (state === "running") return "running";
  if (state === "pending") return "warning";
  if (state === "idle") return "success";
  return "neutral";
}

/** 记忆主题详情路由（v2 共用页包装在 T3.5）；详情里的图谱点主题走这里。 */
export function memoryTopicPath(agentId: string, slug: string): string {
  return v2Path("memory-topic", { agentId, slug }, { view: "graph" });
}

/**
 * 记忆 tab（parity #8）：会话摘要健康 + 记忆网络图谱 + 立场 / 待在 / 判断 / 计划速览。
 * 主题详情不在这里重画：点主题走共用 `AgentMemoryTopicPage`（v2 壳在 T3.5，路由
 * `/admin-v2/agents/:agentId/memory/topic/:slug`）。
 * 无 `task:job:run` 时只读：失败摘要不渲染重试并标明原因。
 */
export function MemoryTab({
  agentId,
  canRetry = true,
}: {
  readonly agentId: string;
  readonly canRetry?: boolean;
}) {
  const navigate = useNavigate();
  return (
    <div className="space-y-4 text-sm" data-slot="agent-memory-tab">
      <SessionDigestHealthCard agentId={agentId} canRetry={canRetry} />
      <Card>
        <CardHeader>
          <CardTitle className="text-sm">记忆网络</CardTitle>
        </CardHeader>
        <CardContent>
          <AgentMemoryGraphPanel
            agentId={agentId}
            client={adminMemoryGraphClient}
            onOpenTopic={(slug) => navigate(memoryTopicPath(agentId, slug))}
          />
        </CardContent>
      </Card>
      <DeskMemoryCards agentId={agentId} />
    </div>
  );
}

/** 摘要任务健康：水位、跳过/失败/被替代计数与最近一次失败原因；不展示正文。 */
function SessionDigestHealthCard({
  agentId,
  canRetry,
}: {
  readonly agentId: string;
  readonly canRetry: boolean;
}) {
  const [retryError, setRetryError] = React.useState<string | null>(null);

  const digests = useQuery({
    queryKey: qk.agents.memoryDigests(agentId),
    queryFn: () => getAdminAgentSessionDigests(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const retry = useAdminMutation<unknown, { line: string }>({
    mutationFn: ({ line }) => retryAdminAgentSessionDigest(agentId, line),
    invalidates: () =>
      adminInvalidationKeys("agents.retrySessionDigest", {
        agentId,
        agentTab: "memory",
      }),
    successToast: () => "已触发摘要重试",
    toastOnError: false,
    onSuccess: () => {
      setRetryError(null);
    },
    onError: (error) => {
      setRetryError(adminErrorMessage(error));
    },
  });

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">会话摘要</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <AsyncContent
          query={digests}
          skeleton={<Skeleton className="h-16 w-full" />}
          empty={{
            predicate: (data) => (data.lines ?? []).length === 0,
            message: "切换会话后会在后台生成摘要",
          }}
        >
          {(data) => {
            const lines = data.lines ?? [];
            return (
              <>
                <div className="divide-y">
                  {lines.map((line) => (
                <div
                  key={`${line.line}:${line.room_id ?? ""}`}
                  className="space-y-1 py-2"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="min-w-0 flex-1 truncate text-sm">
                      {recallLineLabel(line.line)}
                    </span>
                    <div className="flex shrink-0 items-center gap-2">
                      <StatusBadge tone={digestStateTone(line.state)}>
                        {DIGEST_STATE_LABEL[line.state] ?? line.state}
                      </StatusBadge>
                      {line.state === "failed" && canRetry ? (
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={retry.isPending}
                          onClick={() => {
                            setRetryError(null);
                            retry.mutate({ line: line.line });
                          }}
                        >
                          重试
                        </Button>
                      ) : null}
                    </div>
                  </div>
                  <p className="text-xs tabular-nums text-muted-foreground">
                    已摘要到消息 {line.last_seq}
                    {line.pending_to_seq != null
                      ? ` · 待处理到 ${line.pending_to_seq}`
                      : ""}
                    {` · 失败 ${line.failure_count} · 空区间 ${line.skipped_count} · 被替代 ${line.superseded_count}`}
                    {line.next_attempt_at
                      ? ` · 下次 ${formatRecordTime(line.next_attempt_at)}`
                      : ""}
                  </p>
                  {line.last_error ? (
                    <p className="text-xs text-destructive">{line.last_error}</p>
                  ) : null}
                </div>
              ))}
                </div>
                {!canRetry && lines.some((line) => line.state === "failed") ? (
                  <p className="pt-2 text-xs text-muted-foreground">
                    只读：缺少 task:job:run 权限，失败摘要不能重试。
                  </p>
                ) : null}
              </>
            );
          }}
        </AsyncContent>
        {retryError ? (
          <p className="mt-2 text-xs text-destructive">{retryError}</p>
        ) : null}
      </CardContent>
    </Card>
  );
}

function DeskMemoryCards({ agentId }: { readonly agentId: string }) {
  const [selected, setSelected] = React.useState<Selection | null>(null);
  const memory = useQuery({
    queryKey: qk.agents.memory(agentId),
    queryFn: () => getAdminAgentMemory(agentId),
    retry: false,
    refetchOnWindowFocus: true,
  });

  return (
    <>
      <AsyncContent
        query={memory}
        skeleton={<Skeleton className="h-40 w-full" />}
      >
        {(data) => {
          const title =
            selected?.kind === "note"
              ? selected.item.subject
              : selected?.kind === "plan"
                ? "计划详情"
                : selected?.kind === "agenda"
                  ? "议程详情"
                  : "当前立场";
          const time =
            selected?.kind === "note" || selected?.kind === "plan"
              ? selected.item.created_at
              : selected?.kind === "agenda"
                ? selected.item.due_at
                : data.desk.updated_at;
          return (
            <div className="space-y-4 text-sm">
              <Card>
                <CardHeaderRow>
                  <CardTitle className="text-sm">当前立场</CardTitle>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setSelected({ kind: "desk" })}
                  >
                    查看完整立场
                  </Button>
                </CardHeaderRow>
                <CardContent>
                  <Markdown className="line-clamp-6">
                    {data.desk.thesis || "还没有写下立场。"}
                  </Markdown>
                  <p className="mt-3 text-xs text-muted-foreground">
                    更新于 {formatRecordTime(data.desk.updated_at)}
                  </p>
                </CardContent>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle className="text-sm">
                    待回答{" "}
                    <span className="tabular-nums text-muted-foreground">
                      {data.agenda.length}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-2">
                  {data.agenda.length ? (
                    data.agenda.map((item) => (
                      <RecordRow
                        key={item.id}
                        label={item.question}
                        onOpen={() => setSelected({ kind: "agenda", item })}
                      >
                        <div className="min-w-0 flex-1 space-y-1">
                          <p className="line-clamp-2">{item.question}</p>
                          <p className="text-xs text-muted-foreground">
                            到期 {formatRecordTime(item.due_at)}
                          </p>
                        </div>
                      </RecordRow>
                    ))
                  ) : (
                    <EmptyState inline message="暂无待回答议程" />
                  )}
                </CardContent>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle className="text-sm">
                    最近判断{" "}
                    <span className="tabular-nums text-muted-foreground">
                      {data.notes.length}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  {data.notes.length ? (
                    data.notes.map((item) => (
                      <RecordRow
                        key={item.id}
                        label={item.subject}
                        onOpen={() => setSelected({ kind: "note", item })}
                      >
                        <div className="min-w-0 flex-1 space-y-1.5">
                          <div className="flex flex-wrap items-center gap-2">
                            <span className="font-medium">{item.subject}</span>
                            <Badge variant="outline" className="font-normal">
                              信心 {confidence(item.confidence)}
                            </Badge>
                          </div>
                          <Markdown className="line-clamp-3 text-muted-foreground">
                            {item.claim}
                          </Markdown>
                          <p className="text-xs text-muted-foreground">
                            {formatRecordTime(item.created_at)}
                          </p>
                        </div>
                      </RecordRow>
                    ))
                  ) : (
                    <EmptyState inline message="还没有笔记" />
                  )}
                </CardContent>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle className="text-sm">
                    未结束的计划{" "}
                    <span className="tabular-nums text-muted-foreground">
                      {data.plans.length}
                    </span>
                  </CardTitle>
                </CardHeader>
                <CardContent className="space-y-3">
                  {data.plans.length ? (
                    data.plans.map((item) => (
                      <RecordRow
                        key={item.plan_id}
                        label={item.plan_id}
                        onOpen={() => setSelected({ kind: "plan", item })}
                      >
                        <div className="min-w-0 flex-1 space-y-1.5">
                          <Badge variant="outline" className="font-normal">
                            {labelOf(PLAN_STATUS_LABEL, item.status)}
                          </Badge>
                          <Markdown className="line-clamp-3">
                            {item.thesis}
                          </Markdown>
                          <p className="text-xs text-muted-foreground">
                            到期 {formatRecordTime(item.expiry)}
                          </p>
                        </div>
                      </RecordRow>
                    ))
                  ) : (
                    <EmptyState inline message="暂无未结束计划" />
                  )}
                </CardContent>
              </Card>
              <AgentRecordSheet
                open={selected !== null}
                onOpenChange={(open) => {
                  if (!open) setSelected(null);
                }}
                title={title}
                time={time}
                timeLabel={selected?.kind === "agenda" ? "到期 " : undefined}
              >
                {selected?.kind === "desk" ? (
                  <>
                    <RecordSection title="立场">
                      <Markdown>
                        {data.desk.thesis || "还没有写下立场。"}
                      </Markdown>
                    </RecordSection>
                    <RecordField label="最近复盘">
                      {data.desk.last_review || "—"}
                    </RecordField>
                    {data.desk.watchlist.length ? (
                      <RecordSection title="观察列表">
                        <JsonBlock value={data.desk.watchlist} />
                      </RecordSection>
                    ) : null}
                    {data.desk.open_questions.length ? (
                      <RecordSection title="待研究问题">
                        <JsonBlock value={data.desk.open_questions} />
                      </RecordSection>
                    ) : null}
                    {Object.keys(data.desk.constraints).length ? (
                      <RecordSection title="约束">
                        <JsonBlock value={data.desk.constraints} />
                      </RecordSection>
                    ) : null}
                  </>
                ) : null}
                {selected?.kind === "note" ? (
                  <>
                    <RecordField label="信心">
                      {confidence(selected.item.confidence)}
                    </RecordField>
                    <RecordField label="数据截至">
                      {formatRecordTime(selected.item.as_of)}
                    </RecordField>
                    <RecordSection title="判断">
                      <Markdown>{selected.item.claim}</Markdown>
                    </RecordSection>
                    <RecordSection title="证据">
                      <Markdown>
                        {selected.item.evidence || "未填写证据。"}
                      </Markdown>
                    </RecordSection>
                  </>
                ) : null}
                {selected?.kind === "agenda" ? (
                  <>
                    <RecordSection title="问题">
                      <Markdown>{selected.item.question}</Markdown>
                    </RecordSection>
                    <RecordField label="优先级">
                      {selected.item.priority}
                    </RecordField>
                    <RecordField label="状态">
                      {selected.item.status === "due" ? "已到期" : "待处理"}
                    </RecordField>
                  </>
                ) : null}
                {selected?.kind === "plan" ? (
                  <>
                    <RecordField label="计划编号" mono>
                      {selected.item.plan_id}
                    </RecordField>
                    <RecordField label="状态">
                      {labelOf(PLAN_STATUS_LABEL, selected.item.status)}
                    </RecordField>
                    <RecordField label="到期">
                      {formatRecordTime(selected.item.expiry)}
                    </RecordField>
                    <RecordSection title="计划">
                      <Markdown>{selected.item.thesis}</Markdown>
                    </RecordSection>
                    <RecordSection title="证据">
                      <Markdown>
                        {selected.item.evidence || "未填写证据。"}
                      </Markdown>
                    </RecordSection>
                    <RecordSection title="触发条件">
                      <JsonBlock value={selected.item.triggers} />
                    </RecordSection>
                    <RecordSection title="仓位">
                      <JsonBlock value={selected.item.sizing} />
                    </RecordSection>
                    <RecordSection title="止损">
                      <JsonBlock value={selected.item.stop} />
                    </RecordSection>
                    <RecordSection title="失效条件">
                      <JsonBlock value={selected.item.invalidations} />
                    </RecordSection>
                  </>
                ) : null}
              </AgentRecordSheet>
            </div>
          );
        }}
      </AsyncContent>
    </>
  );
}
