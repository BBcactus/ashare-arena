import type { AgentId } from "@/lib/identity-ids";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { AgentChannelBindings } from "@/components/agents/agent-channel-bindings";
import { AgentChannelLinkCodeDialog } from "@/components/agents/agent-channel-link-code-dialog";
import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  deleteMyAgentChannelBinding,
  fetchMyAgentChannels,
  updateMyAgentChannelBinding,
} from "@/lib/user-auth";

/**
 * owner 端「渠道」tab（`/me/agents/:id`，S4/S5）。
 *
 * 与 admin 面共用 `AgentChannelBindings` 的列表与交互，差别只有建绑定入口：
 * owner 不填 external_id（填错或填别人的 chat_id 都不该有路径），只生成配对码，
 * 消息从哪个会话发来就绑哪个会话。身份只读展示，信任/解除在 admin 面。
 */
export function AgentChannelsTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const queryKey = ["user", "agent", agentId, "channels"];
  const [linkCode, setLinkCode] = useState<{ provider: string; label: string } | null>(null);
  const [providerChoice, setProviderChoice] = useState("");
  const channels = useQuery({
    queryKey,
    queryFn: () => fetchMyAgentChannels(agentId),
    retry: false,
    staleTime: 15_000,
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey });
  };

  const update = useMutation({
    mutationFn: (input: { bindingId: number; patch: Parameters<typeof updateMyAgentChannelBinding>[2] }) =>
      updateMyAgentChannelBinding(agentId, input.bindingId, input.patch),
    onSuccess: refresh,
  });

  const remove = useMutation({
    mutationFn: (bindingId: number) => deleteMyAgentChannelBinding(agentId, bindingId),
    onSuccess: refresh,
  });

  if (channels.isLoading) return <Skeleton className="h-64 w-full" />;
  if (channels.isError) {
    return <ErrorState message={channels.error.message} onRetry={() => void channels.refetch()} />;
  }
  const data = channels.data;
  if (!data) return null;

  const providerLabel = (provider: string) =>
    data.providers.find((item) => item.provider === provider)?.label ?? provider;
  const busy = update.isPending || remove.isPending;
  const unbound = data.bindings.length === 0;

  return (
    <div className="space-y-4">
      <AgentChannelBindings
        bindings={data.bindings}
        providers={data.providers}
        busy={busy}
        error={
          (update.error as Error | null)?.message ??
          (remove.error as Error | null)?.message ??
          null
        }
        unbindPending={remove.isPending}
        emptyHint="还没绑渠道"
        hideProviderCards
        onPatch={(bindingId, patch) => {
          update.reset();
          update.mutate({ bindingId, patch });
        }}
        onUnbind={(bindingId) => {
          remove.reset();
          remove.mutate(bindingId);
        }}
      />

      {unbound ? (
        <div className="flex items-center gap-2">
          <Select className="h-9 px-3" value={providerChoice}
            onChange={(event) => setProviderChoice(event.target.value)} aria-label="选择绑定渠道">
            <option value="">选择渠道</option>
            {data.providers.filter((provider) => provider.configured).map((provider) => (
              <option key={provider.provider} value={provider.provider}>{provider.label}</option>
            ))}
          </Select>
          <Button variant="outline" disabled={!providerChoice} onClick={() => {
            const provider = data.providers.find((item) => item.provider === providerChoice);
            if (provider) setLinkCode({ provider: provider.provider, label: provider.label });
          }}>添加绑定</Button>
        </div>
      ) : null}

      {data.identities.length ? (
        <Card>
          <CardHeaderRow>
            <CardTitle className="text-sm">我的身份</CardTitle>
          </CardHeaderRow>
          <CardContent className="space-y-2">
            {data.identities.map((identity) => (
              <div
                key={`${identity.provider}-${identity.external_user_id_masked}`}
                className="flex items-center justify-between gap-3"
              >
                <div className="flex min-w-0 items-center gap-2">
                  <span>{providerLabel(identity.provider)}</span>
                  <span className="truncate font-mono text-xs text-muted-foreground">
                    {identity.external_user_id_masked}
                  </span>
                </div>
                <Badge variant={identity.trusted ? "default" : "outline"} className="font-normal">
                  {identity.trusted ? "已信任" : "待确认"}
                </Badge>
              </div>
            ))}
          </CardContent>
        </Card>
      ) : null}

      <AgentChannelLinkCodeDialog
        agentId={agentId}
        provider={linkCode?.provider ?? ""}
        providerLabel={linkCode?.label ?? ""}
        open={linkCode !== null}
        onOpenChange={(open) => {
          if (!open) setLinkCode(null);
        }}
        onClosed={refresh}
      />
    </div>
  );
}
