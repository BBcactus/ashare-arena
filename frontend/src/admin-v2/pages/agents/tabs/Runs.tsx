import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { AdminMarkdown as Markdown } from "../../../ui/markdown";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  AgentRecordSheet,
  RecordSection,
  formatRecordTime,
  durationText,
} from "@/components/agents/agent-record-sheet";
import { listAdminAgentRuns, type AdminAgentRun } from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { eventTypeLabel } from "@/lib/event-catalog";
import {
  ACCESS_LEVEL_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  formatOrigin,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { DataTable, type DataTableColumn } from "../../../ui/data-table";
import { ErrorState, UpdatingNotice } from "../../../ui/states";
import { StatusBadge, statusToneOf } from "../../../ui/status-badge";
import { TokenBreakdown } from "./Cost";

const RUNS_PAGE_SIZE = 20;

const BATCH_OUTCOME_LABELS: Readonly<Record<string, string>> = {
  pending: "待确认",
  unconfirmed: "未确认（已终止）",
  expired: "行情已过期",
};

/** 唤醒触发来源：优先原始事件类型（可读名），手动/历史孤儿轮次回落到来源。 */
export function runTriggerLabel(run: Pick<AdminAgentRun, "event_type" | "origin">): string {
  return run.event_type ? eventTypeLabel(run.event_type) : formatOrigin(run.origin);
}

/** 同批事件回执聚合（acted/noop/blocked/partial/expired…）。 */
export function runBatchOutcomesText(
  batch: AdminAgentRun["batch_outcomes"],
): string | null {
  if (!batch) return null;
  const entries = Object.entries(batch).filter(([, count]) => count > 0);
  if (entries.length === 0) return null;
  return entries
    .map(([key, count]) => {
      const label =
        BATCH_OUTCOME_LABELS[key] ??
        (labelOf(WAKE_OUTCOME_LABEL, key as keyof typeof WAKE_OUTCOME_LABEL) || key);
      return `${label} ${count} 条`;
    })
    .join(" · ");
}

function runBatchTotal(batch: AdminAgentRun["batch_outcomes"]): number {
  if (!batch) return 0;
  return Object.values(batch).reduce((sum, count) => sum + count, 0);
}

function runDuration(run: Pick<AdminAgentRun, "started_at" | "ended_at">): string {
  if (!run.started_at || !run.ended_at) return "—";
  const started = Date.parse(run.started_at);
  const ended = Date.parse(run.ended_at);
  if (Number.isNaN(started) || Number.isNaN(ended)) return "—";
  return durationText(ended - started) ?? "—";
}

function RunTokenCell({ run }: { readonly run: AdminAgentRun }) {
  if (run.token_used == null) {
    return <span className="text-muted-foreground">—</span>;
  }
  if (run.token_measured) {
    return <span className="tabular-nums">{run.token_used.toLocaleString("zh-CN")}</span>;
  }
  if (run.token_used <= 0) {
    return <span className="text-muted-foreground">—</span>;
  }
  return (
    <div className="flex flex-col items-end gap-0.5">
      <span className="tabular-nums">{run.token_used.toLocaleString("zh-CN")}</span>
      <span
        className="text-xs text-muted-foreground"
        title="未计量：按预算估算入账（非实测）"
      >
        估算
      </span>
    </div>
  );
}

function formatCount(value: number | null | undefined): string {
  return value == null ? "—" : value.toLocaleString("zh-CN");
}

function RunUsageSection({ run }: { readonly run: AdminAgentRun }) {
  const contextUsage =
    run.context_used != null && run.context_size != null
      ? `${run.context_used.toLocaleString("zh-CN")} / ${run.context_size.toLocaleString("zh-CN")}`
      : "未提供";
  return (
    <RecordSection title="Token 用量">
      <div className="space-y-3">
        <div className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-2">
          <div>
            <div className="text-xs text-muted-foreground">计入预算</div>
            <div className="tabular-nums">
              {formatCount(run.token_billed)}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">计量方式</div>
            <div>
              {run.token_measured ? "实测" : "未计量（预算按估算入账）"}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">用量来源</div>
            <div className="font-mono text-xs">{run.usage_source || "未提供"}</div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">上下文用量</div>
            <div className="tabular-nums">{contextUsage}</div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">上下文来源</div>
            <div className="font-mono text-xs">
              {run.context_source || "未提供"}
            </div>
          </div>
          <div>
            <div className="text-xs text-muted-foreground">上下文时间</div>
            <div className="tabular-nums">
              {run.context_updated_at
                ? formatRecordTime(run.context_updated_at)
                : "未提供"}
            </div>
          </div>
          {run.state === "running" ? (
            <div>
              <div className="text-xs text-muted-foreground">进行中累计</div>
              <div className="tabular-nums">
                {run.token_live == null ? "—" : formatCount(run.token_live)}
              </div>
            </div>
          ) : null}
        </div>
        <TokenBreakdown
          usage={run}
          measuredRuns={run.token_measured ? 1 : 0}
        />
      </div>
    </RecordSection>
  );
}

const RUN_COLUMNS: readonly DataTableColumn<AdminAgentRun>[] = [
  {
    id: "trigger",
    header: "触发 / 开始时间",
    cell: (run) => (
      <div className="space-y-0.5">
        <div className="text-sm">{runTriggerLabel(run)}</div>
        <div className="text-xs tabular-nums text-muted-foreground">
          {formatBeijingTime(run.started_at, { date: true, fallback: "—" })}
        </div>
      </div>
    ),
  },
  {
    id: "state",
    header: "状态",
    cell: (run) => (
      <StatusBadge tone={statusToneOf(run.state)}>
        {labelOf(RUN_STATE_LABEL, run.state) || run.state}
      </StatusBadge>
    ),
  },
  {
    id: "outcome",
    header: "结果",
    cell: (run) => {
      const total = runBatchTotal(run.batch_outcomes);
      return (
        <div className="space-y-0.5">
          <div className="text-sm">
            {run.outcome ? labelOf(WAKE_OUTCOME_LABEL, run.outcome) : "—"}
          </div>
          {total > 0 ? (
            <div className="text-xs tabular-nums text-muted-foreground">
              同批 {total} 条
            </div>
          ) : null}
        </div>
      );
    },
  },
  {
    id: "origin",
    header: "来源",
    cell: (run) => (
      <span className="text-xs" title={run.origin}>
        {formatOrigin(run.origin)}
      </span>
    ),
  },
  {
    id: "access",
    header: "授权",
    cell: (run) => (
      <StatusBadge tone={run.access === "full" ? "info" : "neutral"}>
        {labelOf(ACCESS_LEVEL_LABEL, run.access) || run.access}
      </StatusBadge>
    ),
  },
  {
    id: "tokens",
    header: "耗词",
    align: "right",
    cell: (run) => <RunTokenCell run={run} />,
  },
];

/**
 * 运行账（parity #8）：该 Agent 最近的唤醒运行记录，按页查看；点行打开运行详情抽屉
 * （触发/状态/结果/授权/会话/心跳/静默补看/失败原因/Token 用量与明细）。
 */
export function RunsTab({ agentId }: { readonly agentId: string }) {
  const [page, setPage] = React.useState(1);
  const [selected, setSelected] = React.useState<AdminAgentRun | null>(null);

  const query = useQuery({
    queryKey: qk.agents.runs(agentId, { page, pageSize: RUNS_PAGE_SIZE }),
    queryFn: () => listAdminAgentRuns(agentId, page, RUNS_PAGE_SIZE),
    retry: false,
    refetchOnWindowFocus: true,
    placeholderData: (previous) => previous,
  });

  const payload = query.data;
  const items = payload?.items ?? [];
  const total = payload?.pagination?.total ?? 0;
  const staleError = query.error && payload ? query.error : null;
  const loading = query.isLoading && !payload;
  const backlog = selected?.quiet_backlog;

  return (
    <div className="space-y-4" data-slot="agent-runs-tab">
      <Card>
        <CardHeader>
          <CardTitle>
            唤醒记录
            {payload ? (
              <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                {total}
              </span>
            ) : null}
          </CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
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
          {query.isFetching && payload ? <UpdatingNotice /> : null}
          <DataTable<AdminAgentRun>
            columns={RUN_COLUMNS}
            rows={items}
            rowKey={(run) => run.id}
            isLoading={loading}
            error={payload ? undefined : (query.error ?? undefined)}
            isEmpty={Boolean(payload) && items.length === 0}
            empty={{ message: "还没有唤醒记录" }}
            page={page}
            pageSize={RUNS_PAGE_SIZE}
            total={total}
            onPageChange={setPage}
            onRowClick={(run) => setSelected(run)}
            getRowAriaLabel={(run) => `运行 #${run.id}，查看详情`}
            onRetry={() => {
              void query.refetch();
            }}
            caption="Agent 运行记录"
            unit="条"
          />
        </CardContent>
      </Card>

      <AgentRecordSheet
        open={selected !== null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={`运行 #${selected?.id ?? ""}`}
        time={selected?.started_at}
      >
        {selected ? (
          <>
            <RecordSection title="运行信息">
              <div className="space-y-3">
                <div className="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-2">
                  <div>
                    <div className="text-xs text-muted-foreground">状态</div>
                    <div>{labelOf(RUN_STATE_LABEL, selected.state) || selected.state}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">触发类型</div>
                    <div>
                      {runTriggerLabel(selected)}
                      {selected.event_type ? (
                        <span className="ml-1 font-mono text-xs text-muted-foreground">
                          {selected.event_type}
                        </span>
                      ) : null}
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">结果</div>
                    <div>
                      {selected.outcome
                        ? labelOf(WAKE_OUTCOME_LABEL, selected.outcome)
                        : "—"}
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">本批累计</div>
                    <div>{runBatchOutcomesText(selected.batch_outcomes) ?? "—"}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">来源</div>
                    <div>{formatOrigin(selected.origin)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">授权</div>
                    <div>{labelOf(ACCESS_LEVEL_LABEL, selected.access) || selected.access}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">会话</div>
                    <div className="font-mono text-xs">{selected.session_id || "—"}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">开始</div>
                    <div className="tabular-nums">{formatRecordTime(selected.started_at)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">结束</div>
                    <div className="tabular-nums">{formatRecordTime(selected.ended_at)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">耗时</div>
                    <div className="tabular-nums">{runDuration(selected)}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">最近心跳</div>
                    <div className="tabular-nums">{formatRecordTime(selected.last_heartbeat_at)}</div>
                  </div>
                  {selected.room_id != null ? (
                    <div>
                      <div className="text-xs text-muted-foreground">房间</div>
                      <div>群聊房间 #{selected.room_id}</div>
                    </div>
                  ) : null}
                  {backlog ? (
                    <div className="sm:col-span-2">
                      <div className="text-xs text-muted-foreground">静默补看</div>
                      <div className="space-y-1">
                        <div>
                          附带 {backlog.event_ids?.length ?? 0} 条
                          {backlog.settled_at ? (
                            <>，已标已读 {backlog.marked_count ?? 0} 条（{formatRecordTime(backlog.settled_at)}）</>
                          ) : (
                            <>，未结算（本轮失败或仍在运行）</>
                          )}
                        </div>
                        {backlog.event_ids && backlog.event_ids.length > 0 ? (
                          <div className="font-mono text-xs text-muted-foreground">
                            {backlog.event_ids.map((id) => `#${id}`).join(" ")}
                          </div>
                        ) : null}
                      </div>
                    </div>
                  ) : null}
                </div>
              </div>
            </RecordSection>
            {selected.failure_reason ? (
              <RecordSection title="失败原因">
                <Markdown>{selected.failure_reason}</Markdown>
              </RecordSection>
            ) : null}
            <RunUsageSection run={selected} />
          </>
        ) : null}
      </AgentRecordSheet>
    </div>
  );
}

/** 运行账里用的字段级小工具（导出供测试直接断言文案）。 */
export function runStartTimeLabel(run: Pick<AdminAgentRun, "started_at">): string {
  return formatBeijingTime(run.started_at, { date: true, fallback: "—" });
}
