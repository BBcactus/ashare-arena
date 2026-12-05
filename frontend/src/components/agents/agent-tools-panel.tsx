import type { AgentId } from "@/lib/identity-ids";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { canTrade } from "@/lib/capabilities";
import { useMyAgentTools } from "@/lib/user-queries";

/**
 * 用户作用域的只读工具清单（工具全放开 · S4）。
 *
 * 所有已注册工具都列出来，没有「隐藏 / 锁定」之分：看得见不等于放得开，能不能执行
 * 由角色闸门（非交易角色不能开仓）与账户归属两道代码检查判，本页不提供写入口。
 */
export function AgentToolsPanel({ agentId }: { agentId: AgentId }) {
  const query = useMyAgentTools(agentId);

  if (query.isLoading) return <TableSkeleton />;
  if (query.isError) {
    return <ErrorState message={query.error.message} onRetry={() => void query.refetch()} />;
  }
  const data = query.data;
  if (!data) return <EmptyState message="暂无工具清单" />;

  return (
    <Card>
      <CardHeader variant="description">
        <CardTitle className="text-sm">工具清单 · 只读</CardTitle>
        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
          <span className="tabular-nums">全部 {data.counts.registered} 个工具可见</span>
          <span>{canTrade(data.trading_enabled, data.capabilities) ? "可交易" : "不可交易"}</span>
        </div>
        <p className="text-xs text-muted-foreground">
          工具全部可见；能不能执行由角色闸门与账户归属判定。
        </p>
      </CardHeader>
      <CardContent>
        {data.tools.length ? (
          <ul className="divide-y">
            {data.tools.map((tool) => (
              <li key={tool.name} className="py-3">
                <div className="break-all font-mono text-xs">{tool.name}</div>
                <p className="mt-1 whitespace-pre-wrap break-words text-xs text-muted-foreground">
                  {tool.description || "暂无描述"}
                </p>
              </li>
            ))}
          </ul>
        ) : (
          <EmptyState message="这个 agent 暂无已注册工具" />
        )}
      </CardContent>
    </Card>
  );
}
