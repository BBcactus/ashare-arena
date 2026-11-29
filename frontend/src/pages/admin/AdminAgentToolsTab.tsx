import type { AgentId } from "@/lib/identity-ids";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Lock } from "lucide-react";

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

function ToolRow({ tool, showCapability }: { tool: AdminAgentTool; showCapability?: boolean }) {
  return (
    <li className="flex items-start justify-between gap-3 py-2">
      <div className="min-w-0">
        <div className="font-mono text-xs">{tool.name}</div>
        <p className="line-clamp-2 text-xs text-muted-foreground" title={tool.description}>
          {tool.description || "—"}
        </p>
      </div>
      {showCapability ? (
        <Badge variant="outline" className="shrink-0 font-mono text-[10px] font-normal">
          {tool.capability}
        </Badge>
      ) : null}
    </li>
  );
}

function ToolColumn({
  title,
  tools,
  showCapability,
  empty,
}: {
  title: string;
  tools: AdminAgentTool[];
  showCapability?: boolean;
  empty: string;
}) {
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">
          {title} <span className="text-muted-foreground">{tools.length}</span>
        </CardTitle>
      </CardHeaderRow>
      <CardContent>
        {tools.length ? (
          <ul className="divide-y">
            {tools.map((tool) => (
              <ToolRow key={tool.name} tool={tool} showCapability={showCapability} />
            ))}
          </ul>
        ) : (
          <EmptyState message={empty} />
        )}
      </CardContent>
    </Card>
  );
}

/**
 * 「工具」页：这个 agent 的 MCP 工具可见面。
 *
 * 判定口径与 MCP `tools/list` 一致，后台只是把没看见的也列出来：右栏是「只差
 * strategy.config」，开关直接给**这一个 agent** 写能力覆盖（`capabilities_override`），
 * 不动同角色的其它 agent。左栏之外的「其它不可见」是角色配置问题，这里只报数。
 */
export function AdminAgentToolsTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const tools = useQuery({
    queryKey: ["admin", "agent", agentId, "tools"],
    queryFn: () => getAdminAgentTools(agentId),
  });

  const save = useMutation({
    mutationFn: (enabled: boolean) => {
      const data = tools.data;
      if (!data) throw new Error("工具清单还没加载完");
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
  if (tools.isError) return <ErrorState message={tools.error.message} />;
  const data = tools.data;
  if (!data) return null;
  const roleAlreadyHas = data.role_capabilities.includes(STRATEGY_CONFIG);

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
              <Label htmlFor="agent-strategy-config">owner 配置面</Label>
              <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                <span className="font-mono">{STRATEGY_CONFIG}</span>
                {roleAlreadyHas ? (
                  <Badge variant="secondary" className="font-normal">角色已开</Badge>
                ) : data.capabilities_source === "agent" ? (
                  <Badge variant="outline" className="font-normal">单 agent 覆盖</Badge>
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
                onClick={() => save.mutate(false)}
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

      <div className="grid gap-4 xl:grid-cols-2">
        <ToolColumn
          title="当前可见"
          tools={data.visible}
          empty="这个角色暂时没有可见工具"
        />
        <ToolColumn
          title="owner 配置面 · 未开通"
          tools={data.locked}
          showCapability
          empty={roleAlreadyHas ? "角色已全部开通" : "已全部开通"}
        />
      </div>

      {data.hidden.length ? (
        <Card>
          <CardContent className="space-y-2 text-xs text-muted-foreground">
            <div className="flex items-center gap-1.5">
              <Lock className="size-3.5" />
              其它不可见 <span className="tabular-nums">{data.hidden.length}</span>
              <span>（角色限制，不在本页开）</span>
            </div>
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              {data.hidden.map((tool) => (
                <span key={tool.name} className="font-mono" title={tool.description}>
                  {tool.name}
                </span>
              ))}
            </div>
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}
