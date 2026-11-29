import type { AgentId } from "@/lib/identity-ids";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { useMyAgentTools } from "@/lib/user-queries";

/** 用户作用域的只读工具清单，包含服务端标记为隐藏的工具。 */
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
        <div className="flex flex-wrap items-center gap-x-4 gap-y-2 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-2">
            配置面工具
            <Badge variant={data.strategy_config_granted ? "secondary" : "outline"}>
              {data.strategy_config_granted ? "已授予" : "未授予"}
            </Badge>
          </span>
          <span className="tabular-nums">已注册 {data.counts.registered} · 可见 {data.counts.visible} · 隐藏 {data.counts.hidden}</span>
        </div>
      </CardHeader>
      <CardContent>
        {data.tools.length ? (
          <ul className="divide-y">
            {data.tools.map((tool) => (
              <li key={tool.name} className="flex flex-wrap items-start justify-between gap-3 py-3">
                <div className="min-w-0 flex-1 basis-48">
                  <div className="break-all font-mono text-xs">{tool.name}</div>
                  <p className="mt-1 whitespace-pre-wrap break-words text-xs text-muted-foreground">
                    {tool.description || "暂无描述"}
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <Badge variant="outline" className="break-all font-mono text-[10px] font-normal">
                    {tool.capability || "—"}
                  </Badge>
                  <Badge variant={tool.visible ? "secondary" : "outline"} className="font-normal">
                    {tool.visible ? "可见" : "隐藏"}
                  </Badge>
                </div>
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
