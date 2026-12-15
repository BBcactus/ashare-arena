import { adminErrorMessage } from "@/lib/admin-errors";
import type { AgentId } from "@/lib/identity-ids";
import { toast } from "sonner";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";

import { AgentChannelBindings } from "@/components/agents/agent-channel-bindings";
import { ErrorState } from "@/components/market/data-state";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Skeleton } from "@/components/ui/skeleton";
import { Switch } from "@/components/ui/switch";
import {
  createAdminAgentChannelBinding,
  deleteAdminAgentChannelBinding,
  fetchAdminAgentChannels,
  updateAdminAgentChannelBinding,
  type ChannelReplyMode,
  type ChannelTargetType,
} from "@/lib/admin-api";

const REPLY_MODE_OPTIONS: { value: ChannelReplyMode; label: string }[] = [
  { value: "mirror", label: "镜像回复" },
  { value: "mention_only", label: "仅被 @ 时" },
  { value: "off", label: "不回复" },
];

const TARGET_HINT: Record<ChannelTargetType, string> = {
  user: "私聊 open_id，如 ou_xxxx",
  group: "群 chat_id，如 oc_xxxx",
};

interface BindingDraft {
  provider: string;
  target_type: ChannelTargetType;
  target_id: string;
  external_name: string;
  reply_mode: ChannelReplyMode;
  enabled: boolean;
}

function emptyDraft(provider: string): BindingDraft {
  return {
    provider,
    target_type: "user",
    target_id: "",
    external_name: "",
    reply_mode: "mirror",
    enabled: true,
  };
}

/**
 * 「渠道」页：这个 agent 绑哪个飞书/企微会话，以及回复口径。
 *
 * 凭据是平台级配置（`/admin/channels`），这里只读它的状态：未配置时不给开绑定，
 * 直接把按钮换成「去配置」。列表与改策略/解绑复用 `AgentChannelBindings`（owner
 * 面同款），**只有管理员能按 external_id 代配**——owner 走配对码（S5）。
 */
export function AdminAgentChannelsTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<BindingDraft | null>(null);
  const channels = useQuery({
    queryKey: ["admin", "agent", agentId, "channels"],
    queryFn: () => fetchAdminAgentChannels(agentId),
  });

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["admin", "agent", agentId, "channels"] });
  };

  const create = useMutation({
    mutationFn: (input: BindingDraft) =>
      createAdminAgentChannelBinding(agentId, {
        provider: input.provider,
        target_type: input.target_type,
        target_id: input.target_id.trim(),
        reply_mode: input.reply_mode,
        enabled: input.enabled,
        external_name: input.external_name.trim() || null,
      }),
    onSuccess: (data) => {
      setDraft(null);
      toast.success(
        data.deactivated_bindings > 0
          ? `已保存通道绑定 #${data.binding.id}，同时停用了 ${data.deactivated_bindings} 个旧绑定`
          : `已保存通道绑定 #${data.binding.id}`
      );
      refresh();
    },
  });

  const update = useMutation({
    mutationFn: (input: {
      bindingId: number;
      reply_mode?: ChannelReplyMode;
      notify?: boolean;
      enabled?: boolean;
    }) =>
      updateAdminAgentChannelBinding(agentId, input.bindingId, {
        ...(input.reply_mode !== undefined ? { reply_mode: input.reply_mode } : {}),
        ...(input.notify !== undefined ? { notify: input.notify } : {}),
        ...(input.enabled !== undefined ? { enabled: input.enabled } : {}),
      }),
    onSuccess: () => {
      toast.success("已更新通道绑定");
      refresh();
    },
  });

  const remove = useMutation({
    mutationFn: (bindingId: number) => deleteAdminAgentChannelBinding(agentId, bindingId),
    onSuccess: (_data, bindingId) => {
      toast.success(`已删除通道绑定 #${bindingId}`);
      refresh();
    },
  });

  if (channels.isLoading) return <Skeleton className="h-64 w-full" />;
  if (channels.isError) {
    return <ErrorState message={adminErrorMessage(channels.error)} onRetry={() => void channels.refetch()} />;
  }
  const data = channels.data;
  if (!data) return null;

  const providerLabel = (provider: string) =>
    data.providers.find((item) => item.provider === provider)?.label ?? provider;
  const busy = create.isPending || update.isPending || remove.isPending;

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
        emptyHint="还没绑渠道；配好凭据后点上方「新增绑定」。"
        renderProviderAction={(provider) =>
          provider.configured ? (
            <Button
              size="sm"
              variant="secondary"
              onClick={() => {
                create.reset();
                setDraft(emptyDraft(provider.provider));
              }}
            >
              新增绑定
            </Button>
          ) : (
            <Button size="sm" variant="outline" asChild>
              <Link to="/admin/channels">去配置</Link>
            </Button>
          )
        }
        onPatch={(bindingId, patch) => {
          update.reset();
          update.mutate({ bindingId, ...patch });
        }}
        onUnbind={(bindingId) => {
          remove.reset();
          remove.mutate(bindingId);
        }}
      />

      <Dialog open={draft !== null} onOpenChange={(open) => !open && setDraft(null)}>
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>新增绑定 · {draft ? providerLabel(draft.provider) : ""}</DialogTitle>
          </DialogHeader>
          {draft ? (
            <div className="space-y-4">
              <div className="space-y-1.5">
                <Label>目标是</Label>
                <SegmentedControl
                  options={[
                    { value: "user", label: "私聊" },
                    { value: "group", label: "群" },
                  ]}
                  value={draft.target_type}
                  onValueChange={(target_type) =>
                    setDraft((current) => (current ? { ...current, target_type } : current))
                  }
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="channel-target-id">
                  {draft.target_type === "user" ? "open_id" : "chat_id"}
                </Label>
                <Input
                  id="channel-target-id"
                  value={draft.target_id}
                  placeholder={TARGET_HINT[draft.target_type]}
                  onChange={(event) =>
                    setDraft((current) =>
                      current ? { ...current, target_id: event.target.value } : current
                    )
                  }
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="channel-target-name">名称</Label>
                <Input
                  id="channel-target-name"
                  value={draft.external_name}
                  placeholder="列表里显示的名字（可留空）"
                  onChange={(event) =>
                    setDraft((current) =>
                      current ? { ...current, external_name: event.target.value } : current
                    )
                  }
                />
              </div>
              <div className="space-y-1.5">
                <Label>回复</Label>
                <SegmentedControl
                  options={REPLY_MODE_OPTIONS}
                  value={draft.reply_mode}
                  onValueChange={(reply_mode) =>
                    setDraft((current) => (current ? { ...current, reply_mode } : current))
                  }
                />
              </div>
              <Separator />
              <div className="flex items-center justify-between gap-4">
                <Label htmlFor="channel-enabled">启用</Label>
                <Switch
                  id="channel-enabled"
                  checked={draft.enabled}
                  onCheckedChange={(enabled) =>
                    setDraft((current) => (current ? { ...current, enabled } : current))
                  }
                />
              </div>
              {create.isError ? (
                <p className="text-sm text-destructive">{`保存失败：${adminErrorMessage(create.error)}`}</p>
              ) : null}
            </div>
          ) : null}
          <DialogFooter>
            <Button variant="ghost" onClick={() => setDraft(null)}>取消</Button>
            <Button
              disabled={!draft?.target_id.trim() || create.isPending}
              onClick={() => draft && create.mutate(draft)}
            >
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
