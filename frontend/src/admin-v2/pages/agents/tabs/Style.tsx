import { useQuery } from "@tanstack/react-query";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  getAdminAgentStyleReport,
  type AdminAgentStyleReport,
  type AdminStyleHistoryRow,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { EmptyState, ErrorState, TableSkeleton, UpdatingNotice } from "../../../ui/states";
import {
  styleConfidenceLabel,
  styleDeclaredText,
  styleMentorSimilarityText,
  styleMetricRows,
  styleModeLabel,
  styleRatioText,
  styleScoreText,
  styleStatusLabel,
} from "../style-display";

const STYLE_STALE_MS = 30_000;

function MetricGrid({ report }: { readonly report: AdminAgentStyleReport }) {
  const rows = styleMetricRows(report.metrics);
  if (rows.length === 0) return null;
  return (
    <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-4">
      {rows.map((row) => (
        <div key={row.key} className="rounded-md border px-2 py-1.5">
          <div className="text-[11px] text-muted-foreground">{row.label}</div>
          <div className="text-sm tabular-nums">{row.value}</div>
        </div>
      ))}
    </div>
  );
}

function MentorBlock({ report }: { readonly report: AdminAgentStyleReport }) {
  const mentor = report.mentor;
  const profile = mentor?.profile ?? null;
  return (
    <div className="space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-muted-foreground">导师映射</span>
        <Badge variant={mentor?.status === "computed" ? "default" : "outline"}>
          {styleMentorSimilarityText(mentor)}
        </Badge>
        {report.mode !== "apprentice" ? (
          <span className="text-[11px] text-muted-foreground">
            当前模式不以导师相似度为主指标
          </span>
        ) : null}
      </div>
      {mentor?.alias ? (
        <div>
          导师别名：<span className="font-medium">{mentor.alias}</span>
        </div>
      ) : null}
      {profile ? (
        <div className="text-muted-foreground">
          基准来源：{profile.source || "—"} · 映射置信度{" "}
          {typeof profile.confidence === "number"
            ? profile.confidence.toFixed(2)
            : "—"}
          {profile.seat_name || profile.seat_code
            ? ` · 席位 ${profile.seat_name ?? profile.seat_code}`
            : ""}
          {profile.coverage_start || profile.coverage_end
            ? ` · 覆盖 ${profile.coverage_start ?? "—"} ~ ${profile.coverage_end ?? "—"}`
            : ""}
        </div>
      ) : null}
      {profile?.notes ? (
        <div className="text-[11px] text-muted-foreground">{profile.notes}</div>
      ) : null}
      {mentor?.note ? (
        <div className="text-[11px] text-muted-foreground">{mentor.note}</div>
      ) : null}
    </div>
  );
}

function HistoryList({ rows }: { readonly rows: readonly AdminStyleHistoryRow[] }) {
  if (rows.length === 0) return null;
  return (
    <div className="space-y-1">
      <div className="text-xs font-medium">历史窗口</div>
      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead className="text-muted-foreground">
            <tr className="border-b text-left">
              <th className="py-1 pr-3 font-normal">交易日</th>
              <th className="py-1 pr-3 font-normal">窗口</th>
              <th className="py-1 pr-3 font-normal">样本</th>
              <th className="py-1 pr-3 font-normal">置信度</th>
              <th className="py-1 pr-3 font-normal">状态</th>
              <th className="py-1 pr-3 font-normal">自洽</th>
              <th className="py-1 pr-3 font-normal">稳定</th>
              <th className="py-1 pr-3 font-normal">差异</th>
              <th className="py-1 pr-3 font-normal">导师相似度</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr
                key={`${row.trade_date}-${row.window_days}`}
                className="border-b last:border-0"
              >
                <td className="py-1 pr-3 tabular-nums">{row.trade_date}</td>
                <td className="py-1 pr-3 tabular-nums">{row.window_days} 日</td>
                <td className="py-1 pr-3 tabular-nums">{row.sample_size}</td>
                <td className="py-1 pr-3 tabular-nums">
                  {row.confidence.toFixed(2)}
                </td>
                <td className="py-1 pr-3">{styleStatusLabel(row.evaluation_status)}</td>
                <td className="py-1 pr-3 tabular-nums">
                  {styleScoreText(row.self_consistency)}
                </td>
                <td className="py-1 pr-3 tabular-nums">
                  {styleScoreText(row.stability)}
                </td>
                <td className="py-1 pr-3 tabular-nums">
                  {styleScoreText(row.differentiation)}
                </td>
                <td className="py-1 pr-3 tabular-nums">
                  {row.mentor_similarity !== null && row.similarity_status === "computed"
                    ? styleRatioText(row.mentor_similarity)
                    : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function ReportBody({ report }: { readonly report: AdminAgentStyleReport }) {
  const hasSnapshot = report.trade_date !== null;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <Badge variant="secondary">{styleModeLabel(report.mode)}</Badge>
        <Badge variant={report.evaluation_status === "evaluated" ? "default" : "outline"}>
          {styleStatusLabel(report.evaluation_status)}
        </Badge>
        <span className="text-muted-foreground">
          样本 {report.sample_size} 笔 · 置信度 {styleConfidenceLabel(report.confidence)}（
          {report.confidence.toFixed(2)}）
        </span>
        {hasSnapshot ? (
          <span className="text-muted-foreground">
            窗口 {report.window_start} ~ {report.window_end}（{report.window_days} 交易日）
          </span>
        ) : null}
        {report.computed_at ? (
          <span className="text-[11px] text-muted-foreground">
            计算于{" "}
            {formatBeijingTime(report.computed_at, { date: true, fallback: "—" })}
          </span>
        ) : null}
      </div>

      <div className="space-y-1 text-xs">
        <div>
          声明风格：<span className="font-medium">{styleDeclaredText(report.declared_style)}</span>
          {report.declared_style?.source ? (
            <span className="text-muted-foreground">（来源 {report.declared_style.source}）</span>
          ) : null}
        </div>
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
          <span>自洽度 {styleScoreText(report.self_consistency)}</span>
          <span>稳定性 {styleScoreText(report.stability)}</span>
          <span>差异化 {styleScoreText(report.differentiation)}</span>
        </div>
      </div>

      {hasSnapshot && Object.keys(report.metrics ?? {}).length > 0 ? (
        <MetricGrid report={report} />
      ) : (
        <EmptyState message="该 agent 尚无窗口指标快照" />
      )}

      {report.notes.length > 0 ? (
        <ul className="list-disc space-y-0.5 pl-4 text-[11px] text-muted-foreground">
          {report.notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      ) : null}

      <MentorBlock report={report} />
      <HistoryList rows={report.history ?? []} />
    </div>
  );
}

/**
 * 配置 / 资产 · 风格评估（只读）。
 *
 * 展示模式、评估状态、样本量、置信度、窗口指标、声明 vs 实际、导师映射说明；
 * 低置信/未映射只显示说明不给数值，不展示任何投资建议。
 */
export function StyleTab({ agentId }: { readonly agentId: string }) {
  const query = useQuery({
    queryKey: qk.agents.style(agentId),
    queryFn: () => getAdminAgentStyleReport(agentId),
    retry: false,
    refetchOnWindowFocus: true,
    staleTime: STYLE_STALE_MS,
  });

  const report = query.data;
  const staleError = query.error && report ? query.error : null;
  const updating = query.isFetching && Boolean(report);
  const firstLoading = query.isLoading && !report;
  const firstError = !report && query.error;

  return (
    <div className="min-w-0 space-y-3" data-slot="agent-style-tab">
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
          <Badge variant="outline">非最新</Badge>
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
      ) : !report ? (
        <Card>
          <CardContent>
            <EmptyState message="暂无风格评估数据" />
          </CardContent>
        </Card>
      ) : (
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">风格评估（只读事实）</CardTitle>
          </CardHeader>
          <CardContent>
            <ReportBody report={report} />
          </CardContent>
        </Card>
      )}
    </div>
  );
}
