import type { AgentId } from "@/lib/identity-ids";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { AgentChannelBindings } from "@/components/agents/agent-channel-bindings";
import { ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeaderRow, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  deleteMyAgentChannelBinding,
  fetchMyAgentChannels,
  updateMyAgentChannelBinding,
} from "@/lib/user-auth";

/**
 * owner 端「渠道」tab（`/me/agents/:id`，S4）。
 *
 * 与 admin 面共用 `AgentChannelBindings` 的列表与交互，差别只有建绑定入口：
 * owner 没有「按 external_id 建绑定」——原始 open_id/chat_id 只能由管理员代配，
 * owner 走配对码（S5）。所以 provider 卡片右侧是禁用占位，不给表单。
 * 身份（`channel_identity`）只读展示，写入口同样在 S5。
 */
export function AgentChannelsTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const queryKey = ["user", "agent", agentId, "channels"];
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
        renderProviderAction={(provider) =>
          provider.configured ? (
            <Button size="sm" variant="outline" disabled title="配对码即将上线">
              配对码即将上线
            </Button>
          ) : null
        }
        onPatch={(bindingId, patch) => {
          update.reset();
          update.mutate({ bindingId, patch });
        }}
        onUnbind={(bindingId) => {
          remove.reset();
          remove.mutate(bindingId);
        }}
      />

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
    </div>
  );
}
