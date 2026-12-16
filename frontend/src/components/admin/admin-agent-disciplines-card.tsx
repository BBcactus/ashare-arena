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
import { listAdminAgentDisciplines } from "@/lib/admin-api";
import { DISCIPLINE_KIND_LABEL, SCENE_LABEL } from "@/lib/disciplines";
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

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">
          纪律与习惯
          {query.data && query.data.count > 0 ? (
            <span className="ml-2 text-[11px] font-normal text-muted-foreground">
              {query.data.active_count}/{query.data.count} 生效
            </span>
          ) : null}
        </CardTitle>
      </CardHeader>
      <CardContent>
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
                <TableHead className="w-[130px]">作用范围</TableHead>
                <TableHead className="w-[150px]">引用规则</TableHead>
                <TableHead className="w-[120px]">最近复核</TableHead>
                <TableHead className="w-[70px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((item) => {
                const latest = item.recent_checks[0];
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
                          {item.source_ref ? ` · ${item.source_ref}` : ""} · v{item.version}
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
                      {item.expires_on ? ` · 到期 ${item.expires_on}` : ""}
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
                      ) : (
                        "—"
                      )}
                    </TableCell>
                    <TableCell label="状态">
                      {item.status === "withdrawn" ? (
                        <Badge variant="outline" className="text-[10px]">
                          已撤销
                        </Badge>
                      ) : item.expired ? (
                        <Badge variant="outline" className="text-[10px]">
                          已过期
                        </Badge>
                      ) : item.effective ? (
                        <Badge variant="secondary" className="text-[10px]">
                          生效
                        </Badge>
                      ) : (
                        <Badge variant="outline" className="text-[10px]">
                          已替代
                        </Badge>
                      )}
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
