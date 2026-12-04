import type { AgentId } from "@/lib/identity-ids";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { ChevronRight, Wrench } from "lucide-react";
import { SearchInput } from "@/components/ui/search-input";
import { SegmentedControl } from "@/components/ui/segmented-control";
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

const STRATEGY_CONFIG = "strategy.config";

/** 能力集比较：顺序无所谓，只比成员。 */
function sameSet(left: string[], right: string[]) {
  if (left.length !== right.length) return false;
  const set = new Set(left);
  return right.every((item) => set.has(item));
}

function toolGroup(name: string): string {
  if (/^(order|position|account|ledger|capital|trade)_/.test(name)) return "交易与账户";
  if (/^(market|stock|quote|kline|sector|index|limit|dragon|news|research|security|fund|flow)_/.test(name)) return "行情与研究";
  if (/^(strategy|role|playbook|mandate)_/.test(name)) return "策略与风控";
  if (/^(contest|arena|leaderboard)_/.test(name)) return "比赛";
  if (/^(agent|wake|note|memory|watch|agenda|schedule|subscription|event|room|chat|message)_/.test(name)) return "协作与记忆";
  return "其它工具";
}

/**
 * 「工具」页：这个 agent 的 MCP 工具可见面。
 *
 * 判定口径与 MCP `tools/list` 一致，后台只是把没看见的也列出来：右栏是「只差
 * strategy.config」，开关直接给**这一个 agent** 写能力覆盖（`capabilities_override`），
 * 不动同角色的其它 agent。左栏之外的「其它不可见」是角色配置问题，这里只报数。
 */
export function AdminAgentToolsTab({ agentId }: { agentId: AgentId }) {
  const [keyword, setKeyword] = useState("");
  const [visibility, setVisibility] = useState("visible");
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
      const without = data.capabilities.filter((item) => item !== STRATEGY_CONFIG);
      if (!enabled) {
        // 关掉后若与角色能力一致，就删掉覆盖回到跟随角色，
        // 免得留一份「和角色一样」的覆盖，以后角色变了这里不跟着变。
        return updateAdminAgentCapabilities(
          agentId,
          sameSet(without, data.role_capabilities) ? null : without
        );
      }
      return updateAdminAgentCapabilities(agentId, [
        ...without,
        STRATEGY_CONFIG,
      ]);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
    },
  });

  if (tools.isLoading) return <Skeleton className="h-64 w-full" />;
  if (tools.isError) return <ErrorState message={tools.error.message} onRetry={() => void tools.refetch()} />;
  const data = tools.data;
  if (!data) return null;
  const roleAlreadyHas = data.role_capabilities.includes(STRATEGY_CONFIG);
  const source = visibility === "visible" ? data.visible : visibility === "locked" ? data.locked : data.hidden;
  const groups = Array.from(new Set(source.map((tool) => toolGroup(tool.name))));
  const items = source.filter((tool) => (!group || toolGroup(tool.name) === group) && `${tool.name} ${tool.description} ${tool.capability}`.toLowerCase().includes(keyword.trim().toLowerCase()));

  return (
    <div className="space-y-4 text-sm">
      <Card>
        <CardContent className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-3">
            <Switch
              id="agent-strategy-config"
              checked={data.strategy_config_enabled}
              disabled={save.isPending || roleAlreadyHas}
              onCheckedChange={(checked) => save.mutate(checked)}
            />
            <div className="space-y-1">
              <Label htmlFor="agent-strategy-config">策略配置权限</Label>
              <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                <span className="font-mono">{STRATEGY_CONFIG}</span>
                {roleAlreadyHas ? (
                  <Badge variant="secondary" className="font-normal">角色已开通</Badge>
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
              可见 {data.counts.visible} / {data.counts.registered}
            </span>
          </div>
        </CardContent>
        <Separator />
        <CardContent className="space-y-2 pt-3">
          <div className="flex flex-wrap gap-1.5">
            {data.capabilities.map((capability) => (
              <Badge key={capability} variant="secondary" className="font-mono text-[10px] font-normal">
                {capability}
              </Badge>
            ))}
          </div>
          <p className="text-xs text-muted-foreground">
            {data.trading_enabled ? "可下单" : "不可下单（只读）"}
            {data.counts.hidden
              ? ` · 另有 ${data.counts.hidden} 个工具被角色限制，不在本页开`
              : ""}
          </p>
        </CardContent>
      </Card>

      {save.isError ? (
        <p className="text-sm text-destructive">{(save.error as Error).message}</p>
      ) : null}

      <Card>
        <CardHeaderRow>
          <CardTitle className="text-sm flex items-center gap-2"><Wrench className="size-4 text-muted-foreground" />工具目录 <span className="font-normal text-muted-foreground">{items.length}</span></CardTitle>
          <SearchInput value={keyword} onChange={(event) => setKeyword(event.target.value)} onClear={() => setKeyword("")} placeholder="搜索工具名称 / 描述" aria-label="搜索工具" className="w-full sm:w-64" />
        </CardHeaderRow>
        <CardContent className="space-y-3">
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl value={visibility} onValueChange={(value) => { setVisibility(value); setGroup(""); }} options={[
              { value: "visible", label: `可用 ${data.visible.length}` }, { value: "locked", label: `待开通 ${data.locked.length}` }, { value: "hidden", label: `角色限制 ${data.hidden.length}` },
            ]} />
          </div>
          <div className="flex flex-wrap gap-1">
            {["", ...groups].map((value) => <Button key={value} size="sm" variant={group === value ? "secondary" : "ghost"} onClick={() => setGroup(value)}>{value || "全部分类"}</Button>)}
          </div>
          {items.length ? <Table mobileLayout="cards" className="table-fixed min-w-[600px]">
            <TableHeader><TableRow><TableHead className="w-[32%]">工具</TableHead><TableHead>功能说明</TableHead><TableHead className="w-[100px]">分类</TableHead><TableHead className="w-[64px]">详情</TableHead></TableRow></TableHeader>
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
          <SheetHeader><SheetTitle className="break-all font-mono pr-6">{selected?.name}</SheetTitle><SheetDescription>{selected ? toolGroup(selected.name) : ""} · {selected?.capability}</SheetDescription></SheetHeader>
          <div className="min-h-0 flex-1 overflow-y-auto py-4">{selected ? <Markdown>{selected.description || "暂无说明"}</Markdown> : null}</div>
        </SheetContent>
      </Sheet>
    </div>
  );
}
