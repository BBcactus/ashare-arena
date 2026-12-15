import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { useQuery } from "@tanstack/react-query";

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
import { listAdminAgentRules } from "@/lib/admin-api";
import { describeRule } from "@/lib/trade-rule-format";

/**
 * agent 自设交易规则（后台只读）。
 *
 * 后台能冻结 agent、改 mandate，却看不到它给自己立了什么规矩——被拒单 `rule.*` 时
 * 管理员只能干看着。这里只摊开，不给改：纪律是 agent 复盘出来的，改它该由 agent 自己来。
 */
export function AdminAgentRulesTab({ agentId }: { agentId: AgentId }) {
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "rules"],
    queryFn: () => listAdminAgentRules(agentId),
    staleTime: 30_000,
  });
  const rules = query.data?.rules ?? [];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">
          交易规则
          {query.data && query.data.count > 0 ? (
            <span className="ml-2 text-[11px] font-normal text-muted-foreground">
              {query.data.enabled_count}/{query.data.count} 生效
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
        ) : rules.length === 0 ? (
          <EmptyState message="这个 agent 还没给自己立规则" />
        ) : (
          <Table mobileLayout="cards">
            <TableHeader>
              <TableRow>
                <TableHead className="w-[140px]">类型</TableHead>
                <TableHead>规则</TableHead>
                <TableHead className="w-[120px]">备注</TableHead>
                <TableHead className="w-[70px]">状态</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rules.map((rule) => (
                <TableRow key={`${rule.rule_type}-${rule.id ?? 0}`}>
                  <TableCell label="类型">{rule.label}</TableCell>
                  <TableCell label="规则" className="text-muted-foreground">
                    {describeRule(rule)}
                  </TableCell>
                  <TableCell label="备注" className="text-muted-foreground">
                    {rule.note || "—"}
                  </TableCell>
                  <TableCell label="状态">
                    {rule.enabled ? (
                      <Badge variant="secondary" className="text-[10px]">
                        生效
                      </Badge>
                    ) : (
                      <Badge variant="outline" className="text-[10px]">
                        已停用
                      </Badge>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}
