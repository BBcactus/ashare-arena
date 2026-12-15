import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { toast } from "sonner";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ChevronRight, Wrench } from "lucide-react";
import { SearchInput } from "@/components/ui/search-input";
import { Markdown } from "@/components/ui/markdown";
import { Sheet, SheetContent, SheetHeader, SheetTitle, SheetDescription } from "@/components/ui/sheet";
import { Table, TableHeader, TableHead, TableRow, TableBody, TableCell } from "@/components/ui/table";

import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  getAdminAgentTools,
  updateAdminAgentCapabilities,
  type AdminAgentTool,
} from "@/lib/admin-api";
import { CAP_TRADING_WRITE, canTrade, planTradingOverride } from "@/lib/capabilities";

function toolGroup(name: string): string {
  if (/^(order|position|account|ledger|capital|trade)_/.test(name)) return "交易与账户";
  if (/^(market|stock|quote|kline|sector|index|limit|dragon|news|research|security|fund|flow)_/.test(name)) return "行情与研究";
  if (/^(strategy|role|playbook|mandate)_/.test(name)) return "策略与风控";
  if (/^(contest|arena|leaderboard)_/.test(name)) return "比赛";
  if (/^(agent|wake|note|memory|watch|agenda|schedule|subscription|event|room|chat|message)_/.test(name)) return "协作与记忆";
  return "其它工具";
}

/**
 * 「工具」页：这个 agent 的 MCP 工具可见面 + 交易开关（工具全放开 · S5）。
 *
 * 口径与 MCP `tools/list` 一致：**全部已注册工具都可见**，没有「隐藏 / 待开通」分栏。
 * 「看得见」不等于「放得开」——能不能执行由角色闸门与账户归属判，所以这一页只剩一个
 * 真正的写入口：**交易开关**（写 `capabilities_override` 里的 `trading.write`，
 * 只影响这一个 agent，不动同角色的其它 agent）。
 */
export function AdminAgentToolsTab({ agentId }: { agentId: AgentId }) {
  const [keyword, setKeyword] = useState("");
  const [group, setGroup] = useState("");
  const [selected, setSelected] = useState<AdminAgentTool | null>(null);
  const queryClient = useQueryClient();
  const tools = useQuery({
    queryKey: ["admin", "agent", agentId, "tools"],
    queryFn: () => getAdminAgentTools(agentId),
  });

  const save = useMutation({
    mutationFn: (enabled: boolean | null) => {
      const data = tools.data;
      if (!data) throw new Error("工具清单还没加载完");
      if (enabled === null) return updateAdminAgentCapabilities(agentId, null);
      return updateAdminAgentCapabilities(
        agentId,
        planTradingOverride(data.capabilities, data.role_capabilities, enabled)
      );
    },
    onSuccess: () => {
      toast.success("已更新可交易开关，下一次下单判定按新值生效");
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
    },
  });

  if (tools.isLoading) return <Skeleton className="h-64 w-full" />;
  if (tools.isError) return <ErrorState message={adminErrorMessage(tools.error)} onRetry={() => void tools.refetch()} />;
  const data = tools.data;
  if (!data) return null;
  // 角色 kind 不是交易角色时，`trading_enabled` 恒假——开关只能读，点了也开不出交易权限。
  const trading = canTrade(data.trading_enabled, data.capabilities);
  const groups = Array.from(new Set(data.tools.map((tool) => toolGroup(tool.name))));
  const items = data.tools.filter((tool) => (!group || toolGroup(tool.name) === group) && `${tool.name} ${tool.description}`.toLowerCase().includes(keyword.trim().toLowerCase()));

  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <Switch
              id="agent-trading"
              checked={trading}
              disabled={save.isPending || !data.trading_enabled}
              onCheckedChange={(checked) => save.mutate(checked)}
            />
            <div className="space-y-1">
              <Label htmlFor="agent-trading">交易开关</Label>
              <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                <span className="font-mono">{CAP_TRADING_WRITE}</span>
                {!data.trading_enabled ? (
                  <Badge variant="outline" className="font-normal">非交易角色</Badge>
                ) : data.capabilities_source === "agent" ? (
                  <Badge variant="outline" className="font-normal">独立配置</Badge>
                ) : (
                  <Badge variant="outline" className="font-normal">跟随角色</Badge>
                )}
              </div>
            </div>
          </div>
          <div className="flex items-center gap-2">
            {data.capabilities_source === "agent" ? (
              <Button
                size="sm"
                variant="ghost"
                disabled={save.isPending}
                onClick={() => save.mutate(null)}
              >
                恢复跟随角色
              </Button>
            ) : null}
            <span className="text-xs text-muted-foreground tabular-nums">
              全部 {data.counts.registered} 个工具可见
            </span>
          </div>
        </CardContent>
        <Separator />
        <CardContent className="space-y-1 text-xs text-muted-foreground">
          <p>所有 MCP 工具对所有 agent 可见；能不能执行由角色闸门与账户归属判定，不在工具维度开权限。</p>
          <p>
            {trading ? "可交易" : "不可交易"}
            {data.trading_enabled
              ? " · 交易角色默认可交易，关掉后这个 agent 不能下单 / 撤单。"
              : " · 角色 kind 不是交易角色，开关只读。"}
          </p>
        </CardContent>
      </Card>

      {save.isError ? (
        <p className="text-sm text-destructive">{`保存失败：${adminErrorMessage(save.error)}`}</p>
      ) : null}

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm flex items-center gap-2"><Wrench className="size-4 text-muted-foreground" />工具目录 <span className="font-normal text-muted-foreground">{items.length}</span></CardTitle>
          <SearchInput value={keyword} onChange={(event) => setKeyword(event.target.value)} onClear={() => setKeyword("")} placeholder="搜索工具名称 / 描述" aria-label="搜索工具" className="w-full sm:w-64" />
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap gap-1">
            {["", ...groups].map((value) => <Button key={value} size="sm" variant={group === value ? "secondary" : "ghost"} onClick={() => setGroup(value)}>{value || "全部分类"}</Button>)}
          </div>
          {items.length ? <Table mobileLayout="cards" className="table-fixed min-w-[600px]">
            <TableHeader><TableRow><TableHead className="w-[32%]">工具</TableHead><TableHead>功能说明</TableHead><TableHead className="w-[100px]">分类</TableHead><TableHead className="w-[64px] text-right">详情</TableHead></TableRow></TableHeader>
            <TableBody>{items.map((tool) => <TableRow key={tool.name} className="cursor-pointer" onClick={() => setSelected(tool)}>
              <TableCell className="font-mono font-medium break-all">{tool.name}</TableCell>
              <TableCell label="功能说明"><p className="line-clamp-2 text-muted-foreground">{tool.description || "—"}</p></TableCell>
              <TableCell label="分类"><Badge variant="outline" className="text-[10px] font-normal">{toolGroup(tool.name)}</Badge></TableCell>
              <TableCell className="text-right"><Button variant="ghost" size="icon" aria-label={`查看 ${tool.name}`} onClick={() => setSelected(tool)}><ChevronRight /></Button></TableCell>
            </TableRow>)}</TableBody>
          </Table> : <EmptyState message="没有符合条件的工具" />}
        </CardContent>
      </Card>
      <Sheet open={selected !== null} onOpenChange={(open) => !open && setSelected(null)}>
        <SheetContent className="flex w-full flex-col sm:max-w-2xl">
          <SheetHeader><SheetTitle className="break-all font-mono pr-6">{selected?.name}</SheetTitle><SheetDescription>{selected ? toolGroup(selected.name) : ""}</SheetDescription></SheetHeader>
          <div className="min-h-0 flex-1 overflow-y-auto py-4">{selected ? <Markdown>{selected.description || "暂无说明"}</Markdown> : null}</div>
        </SheetContent>
      </Sheet>
    </div>
  );
}
