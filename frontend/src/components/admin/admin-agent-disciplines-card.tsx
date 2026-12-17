import type { AgentId } from "@/lib/identity-ids";
import { useQuery } from "@tanstack/react-query";

import { adminErrorMessage } from "@/lib/admin-errors";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import { disciplineStanding, formatDisciplineSummary } from "@/lib/discipline-status";
import { listAdminAgentDisciplines } from "@/lib/admin-api";
import {
  CONFIRMATION_LABEL,
  DISCIPLINE_CATEGORY_LABEL,
  DISCIPLINE_KIND_LABEL,
  SCENE_LABEL,
} from "@/lib/disciplines";
import { describeRule } from "@/lib/trade-rule-format";

const STATUS_LABEL: Record<string, string> = {
  hit: "命中",
  complete_no_hit: "完整无命中",
  unknown: "资料不足",
};

/** 纪律与习惯诊断（后台只读）：不展示聊天转储，只摊作用域、规则引用与最近复核。 */
export function AdminAgentDisciplinesCard({ agentId }: { agentId: AgentId }) {
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "disciplines"],
    queryFn: () => listAdminAgentDisciplines(agentId),
    staleTime: 30_000,
  });
  const items = query.data?.items ?? [];
  const failures = query.data?.preparation_failures ?? [];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">
          纪律与习惯
          {query.data && query.data.count > 0 ? (
            <span className="ml-2 text-[11px] font-normal text-muted-foreground">
              {formatDisciplineSummary(items)}
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent>
        {failures[0] ? (
          <p className="mb-3 text-[11px] text-destructive">
            最近自动准备失败：
            {formatRecordTime(failures[0].prepared_at)} ·{" "}
            {SCENE_LABEL[failures[0].scene ?? ""] ?? failures[0].scene} ·{" "}
            {failures[0].error_type}
            {failures.length > 1 ? ` · 共 ${failures.length} 次` : ""}
          </p>
        ) : null}
        {query.isLoading ? (
          <TableSkeleton rows={3} />
        ) : query.isError ? (
          <ErrorState
            message={adminErrorMessage(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : items.length === 0 ? (
          <EmptyState message="这个 agent 还没有纪律或习惯记录" />
        ) : (
          <Table mobileLayout="cards">
            <TableHeader>
              <TableRow>
                <TableHead className="w-[100px]">类型</TableHead>
                <TableHead>记录</TableHead>
                <TableHead className="w-[150px]">作用范围</TableHead>
                <TableHead className="w-[150px]">引用规则</TableHead>
                <TableHead className="w-[150px]">证据与反例</TableHead>
                <TableHead className="w-[120px]">最近复核</TableHead>
                <TableHead className="w-[90px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((item) => {
                const latest = item.recent_checks[0];
                const latestPreparation = item.recent_preparations?.[0];
                return (
                  <TableRow key={item.id}>
                    <TableCell label="类型">
                      {DISCIPLINE_KIND_LABEL[item.kind] ?? item.kind}
                    </TableCell>
                    <TableCell label="记录">
                      <div className="space-y-0.5">
                        <div className="font-medium">{item.title}</div>
                        <div className="text-[11px] text-muted-foreground">
                          {item.source === "owner"
                            ? "用户设置"
                            : item.source === "review"
                              ? "复盘提出"
                              : "Agent 自设"}
                          {item.source_ref ? ` · ${item.source_ref}` : ""} ·{" "}
                          {DISCIPLINE_CATEGORY_LABEL[item.category] ?? item.category} ·{" "}
                          {CONFIRMATION_LABEL[item.confirmation_level] ??
                            item.confirmation_label}{" "}
                          · 置信度 {Math.round((item.confidence ?? 1) * 100)}% · v{item.version}
                        </div>
                        {item.reason ? (
                          <div className="text-[11px] text-muted-foreground">{item.reason}</div>
                        ) : null}
                      </div>
                    </TableCell>
                    <TableCell label="作用范围" className="text-muted-foreground">
                      {item.scene_labels.length
                        ? item.scene_labels.join("、")
                        : Object.values(SCENE_LABEL).join("、")}
                      {Object.keys(item.scope).length > 0
                        ? ` · ${Object.entries(item.scope)
                            .map(([key, value]) => `${key}=${value}`)
                            .join(" · ")}`
                        : ""}
                      {item.expires_on ? ` · 到期 ${item.expires_on}` : ""}
                      {item.invalid_when ? ` · 失效：${item.invalid_when}` : ""}
                    </TableCell>
                    <TableCell label="引用规则">
                      {item.rule ? (
                        <span className="text-[11px] text-muted-foreground">
                          {[item.rule.label, describeRule(item.rule)]
                            .filter(Boolean)
                            .join(" · ")}
                          {item.rule.enabled ? "" : "（已停用）"}
                        </span>
                      ) : item.rule_missing ? (
                        <span className="text-[11px] text-destructive">规则缺失</span>
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell label="证据与反例">
                      <div className="space-y-0.5 text-[11px] text-muted-foreground">
                        <div>
                          证据 {item.evidence.length} 条
                          {item.evidence_refs.length
                            ? ` · 运行引用 ${item.evidence_refs.length}`
                            : ""}
                        </div>
                        {item.counterexamples.length > 0 ? (
                          <div className="text-destructive">
                            反例 {item.counterexamples.length} 条
                          </div>
                        ) : null}
                        {item.counterexamples[0] ? (
                          <div className="line-clamp-2">{item.counterexamples[0]}</div>
                        ) : null}
                      </div>
                    </TableCell>
                    <TableCell label="最近复核">
                      {latest ? (
                        <span className="text-[11px] tabular-nums text-muted-foreground">
                          {latest.automatic || latest.trigger === "automatic"
                            ? "自动 · "
                            : latest.trigger === "manual"
                              ? "手动 · "
                              : ""}
                          {formatRecordTime(latest.checked_at)} · {latest.code} ·{" "}
                          {STATUS_LABEL[latest.status ?? ""] ?? latest.status}
                          {latest.gap ? `（${latest.gap}）` : ""}
                        </span>
                      ) : null}
                      {latestPreparation ? (
                        <span className="block text-[11px] tabular-nums text-muted-foreground">
                          {latestPreparation.automatic ? "自动注入" : "手动准备"} ·{" "}
                          {formatRecordTime(latestPreparation.prepared_at)} ·{" "}
                          {SCENE_LABEL[latestPreparation.scene ?? ""] ??
                            latestPreparation.scene}
                        </span>
                      ) : null}
                      {!latest && !latestPreparation ? "—" : null}
                    </TableCell>
                    <TableCell label="状态">
                      {(() => {
                        const standing = disciplineStanding(item);
                        return (
                          <Badge variant={standing.variant} className="text-[10px]">
                            {standing.label}
                          </Badge>
                        );
                      })()}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
