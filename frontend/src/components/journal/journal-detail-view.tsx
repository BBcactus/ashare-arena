/**
 * 交易日志只读详情（用户端与 admin 端共用）：三块严格分开，不混写。
 *
 * 1. 当时记录：决策当天的理由/假设/失效条件/计划仓位/市场特征快照/打法版本；
 * 2. 实际事实：订单/成交/持仓/行情回读（不由 agent 手填）；
 * 3. 事后复盘：verdict/错误类型/教训 + 事后视角（post_hoc）反事实窗口。
 * 缺数据显式 `unknown`/`—`，不当 0；也不出现任何写入口。
 */
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { formatTime } from "@/lib/format";
import {
  actualRows,
  COUNTERFACTUAL_STATUS_LABEL,
  counterfactualRows,
  JOURNAL_DECISION_LABEL,
  JOURNAL_ERROR_TYPE_LABEL,
  JOURNAL_VERDICT_LABEL,
  journalPlaybookLabel,
  marketSnapshotText,
  type JournalRow,
} from "@/lib/journal-model";
import type { JournalDetailFact } from "@/lib/journal-types";

function RowGrid({ rows }: { readonly rows: readonly JournalRow[] }) {
  return (
    <dl className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3">
      {rows.map((row) => (
        <div key={row.label} className="min-w-0">
          <dt className="text-[11px] text-muted-foreground">{row.label}</dt>
          <dd className="break-words text-sm tabular-nums">{row.value}</dd>
        </div>
      ))}
    </dl>
  );
}

function UnknownNotes({
  title,
  items,
}: {
  readonly title: string;
  readonly items: readonly string[];
}) {
  if (items.length === 0) return null;
  return (
    <div className="space-y-0.5">
      <p className="text-[11px] text-muted-foreground">{title}</p>
      <ul className="list-disc space-y-0.5 pl-4 text-xs text-muted-foreground">
        {items.map((item) => (
          <li key={item} className="break-words">
            {item}
          </li>
        ))}
      </ul>
    </div>
  );
}

export function JournalDetailView({
  detail,
}: {
  readonly detail: JournalDetailFact;
}) {
  const { journal, actual, review } = detail;
  const cf = review?.counterfactual ?? null;
  const planPct =
    journal.plan_position_pct === null ||
    journal.plan_position_pct === undefined
      ? "—"
      : `${journal.plan_position_pct}%`;

  return (
    <div className="space-y-3" data-slot="journal-detail">
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="text-sm">当时记录</CardTitle>
            <Badge variant="secondary" className="text-[10px] font-normal">
              决策当时视角
            </Badge>
            <Badge variant="outline" className="text-[10px] font-normal">
              {JOURNAL_DECISION_LABEL[journal.decision] ?? journal.decision}
            </Badge>
            {journal.code ? (
              <span className="font-mono text-xs">
                {journal.code}
                {journal.name ? ` ${journal.name}` : ""}
              </span>
            ) : null}
            <span className="ml-auto text-xs text-muted-foreground tabular-nums">
              {formatTime(journal.decision_at)}
            </span>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <RowGrid
            rows={[
              { label: "打法 / 版本", value: journalPlaybookLabel(journal) },
              { label: "setup", value: journal.setup ?? "—" },
              { label: "板块", value: journal.sector ?? "—" },
              { label: "计划仓位", value: planPct },
              { label: "风险点", value: journal.risk_points ?? "—" },
              { label: "关联订单", value: journal.order_id == null ? "未关联" : `#${journal.order_id}` },
            ]}
          />
          <div className="space-y-0.5">
            <p className="text-[11px] text-muted-foreground">当时理由</p>
            <p className="whitespace-pre-wrap text-sm">{journal.reason}</p>
          </div>
          <RowGrid
            rows={[
              { label: "假设", value: journal.hypothesis ?? "—" },
              { label: "失效条件", value: journal.invalidation ?? "—" },
              { label: "市场特征快照", value: marketSnapshotText(journal.market_snapshot) },
            ]}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="text-sm">实际事实</CardTitle>
            <Badge variant="secondary" className="text-[10px] font-normal">
              订单 / 成交 / 持仓 / 行情回读
            </Badge>
            <Badge
              variant={actual.status === "ok" ? "default" : "outline"}
              className="text-[10px] font-normal"
            >
              {actual.status === "ok" ? "已核对" : "unknown"}
            </Badge>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          <RowGrid rows={actualRows(actual)} />
          <UnknownNotes title="未可算 / 缺口" items={actual.unknown} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle className="text-sm">事后复盘</CardTitle>
            <Badge variant="secondary" className="text-[10px] font-normal">
              事后视角 post_hoc
            </Badge>
            {review ? (
              <Badge variant="outline" className="text-[10px] font-normal">
                {JOURNAL_VERDICT_LABEL[review.verdict] ?? review.verdict}
              </Badge>
            ) : null}
            {review?.error_type ? (
              <Badge variant="outline" className="text-[10px] font-normal">
                {JOURNAL_ERROR_TYPE_LABEL[review.error_type] ?? review.error_type}
              </Badge>
            ) : null}
            {review?.reviewed_at ? (
              <span className="ml-auto text-xs text-muted-foreground tabular-nums">
                {formatTime(review.reviewed_at)}
              </span>
            ) : null}
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {review ? (
            <>
              <div className="space-y-0.5">
                <p className="text-[11px] text-muted-foreground">教训</p>
                <p className="whitespace-pre-wrap text-sm">
                  {review.lessons ?? review.notes ?? "—"}
                </p>
              </div>
              {review.tags.length > 0 ? (
                <div className="flex flex-wrap gap-1">
                  {review.tags.map((tag) => (
                    <Badge key={tag} variant="outline" className="text-[10px] font-normal">
                      {tag}
                    </Badge>
                  ))}
                </div>
              ) : null}
              {cf ? (
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-xs font-medium">反事实（事后视角）</span>
                    <Badge
                      variant={cf.status === "ok" ? "default" : "outline"}
                      className="text-[10px] font-normal"
                    >
                      {COUNTERFACTUAL_STATUS_LABEL[cf.status] ?? cf.status}
                    </Badge>
                    <span className="text-[11px] text-muted-foreground">
                      观察窗口 {cf.horizon_days} 个交易日
                    </span>
                  </div>
                  <RowGrid rows={counterfactualRows(cf)} />
                  <UnknownNotes title="反事实缺口" items={cf.unknown} />
                  {cf.note ? (
                    <p className="text-[11px] text-muted-foreground">{cf.note}</p>
                  ) : null}
                </div>
              ) : null}
            </>
          ) : (
            <p className="text-sm text-muted-foreground">未复盘</p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
