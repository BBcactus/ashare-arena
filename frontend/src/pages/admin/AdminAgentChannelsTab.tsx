import type { AgentId } from "@/lib/identity-ids";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { MessagesSquare, Trash2 } from "lucide-react";

import { EmptyState, ErrorState } from "@/components/market/data-state";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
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
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  createAdminAgentChannelBinding,
  deleteAdminAgentChannelBinding,
  fetchAdminAgentChannels,
  updateAdminAgentChannelBinding,
  type AdminAgentChannelBinding,
  type AdminAgentChannelProvider,
  type ChannelReplyMode,
  type ChannelTargetType,
} from "@/lib/admin-api";

const REPLY_MODE_OPTIONS: { value: ChannelReplyMode; label: string }[] = [
  { value: "mirror", label: "镜像回复" },
  { value: "mention_only", label: "仅被 @ 时" },
  { value: "off", label: "不回复" },
];

const TARGET_TYPE_LABEL: Record<string, string> = {
  user: "私聊",
  group: "群",
};

const STATE_LABEL: Record<string, string> = {
  unconfigured: "未配置",
  configured: "已配置",
  enabled: "已启用",
};

const TARGET_HINT: Record<ChannelTargetType, string> = {
  user: "私聊 open_id，如 ou_xxxx",
  group: "群 chat_id，如 oc_xxxx",
};

function stateVariant(state: string): "default" | "secondary" | "outline" {
  if (state === "enabled") return "default";
  if (state === "configured") return "secondary";
  return "outline";
}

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
 * 直接把按钮换成「去配置」。一个 agent 同时只保留一条启用出站绑定（多 IM 单选），
 * 后端开新关旧，列表里旧的会立刻显示成「停用」。
 */
export function AdminAgentChannelsTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const [draft, setDraft] = useState<BindingDraft | null>(null);
  const [removing, setRemoving] = useState<AdminAgentChannelBinding | null>(null);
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
    onSuccess: () => {
      setDraft(null);
      refresh();
    },
  });

  const update = useMutation({
    mutationFn: (input: {
      bindingId: number;
      reply_mode?: ChannelReplyMode;
      enabled?: boolean;
    }) =>
      updateAdminAgentChannelBinding(agentId, input.bindingId, {
        ...(input.reply_mode !== undefined ? { reply_mode: input.reply_mode } : {}),
        ...(input.enabled !== undefined ? { enabled: input.enabled } : {}),
      }),
    onSuccess: refresh,
  });

  const remove = useMutation({
    mutationFn: (bindingId: number) => deleteAdminAgentChannelBinding(agentId, bindingId),
    onSuccess: () => {
      setRemoving(null);
      refresh();
    },
  });

  if (channels.isLoading) return <Skeleton className="h-64 w-full" />;
  if (channels.isError) {
    return <ErrorState message={channels.error.message} onRetry={() => void channels.refetch()} />;
  }
  const data = channels.data;
  if (!data) return null;

  const providerLabel = (provider: string) =>
    data.providers.find((item) => item.provider === provider)?.label ?? provider;
  const busy = create.isPending || update.isPending || remove.isPending;

  return (
    <div className="space-y-4 text-sm">
      <div className="grid gap-3 sm:grid-cols-2">
        {data.providers.map((provider) => (
          <ProviderCard
            key={provider.provider}
            provider={provider}
            onAdd={() => {
              create.reset();
              setDraft(emptyDraft(provider.provider));
            }}
          />
        ))}
      </div>

      <Card>
        <CardHeaderRow>
          <CardTitle className="flex items-center gap-2 text-sm">
            <MessagesSquare className="size-4 text-muted-foreground" />
            绑定
            <span className="font-normal text-muted-foreground">{data.bindings.length}</span>
          </CardTitle>
        </CardHeaderRow>
        <CardContent>
          {data.bindings.length ? (
            <Table mobileLayout="cards">
              <TableHeader>
                <TableRow>
                  <TableHead>渠道</TableHead>
                  <TableHead>目标</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>回复</TableHead>
                  <TableHead className="w-[72px]">启用</TableHead>
                  <TableHead className="w-[56px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {data.bindings.map((binding) => (
                  <TableRow key={binding.id}>
                    <TableCell label="渠道">{providerLabel(binding.provider)}</TableCell>
                    <TableCell label="目标">
                      <div className="min-w-0">
                        <p className="truncate">{binding.external_name ?? binding.external_id_masked}</p>
                        {binding.external_name ? (
                          <p className="truncate font-mono text-xs text-muted-foreground">
                            {binding.external_id_masked}
                          </p>
                        ) : null}
                      </div>
                    </TableCell>
                    <TableCell label="类型">
                      <Badge variant="outline" className="font-normal">
                        {TARGET_TYPE_LABEL[binding.target_type] ?? binding.target_type}
                      </Badge>
                    </TableCell>
                    <TableCell label="回复">
                      <SegmentedControl
                        options={REPLY_MODE_OPTIONS}
                        value={(binding.reply_mode as ChannelReplyMode) ?? "mirror"}
                        onValueChange={(reply_mode) =>
                          update.mutate({ bindingId: binding.id, reply_mode })
                        }
                      />
                    </TableCell>
                    <TableCell label="启用">
                      <Switch
                        checked={binding.enabled}
                        disabled={busy}
                        aria-label={binding.enabled ? "停用绑定" : "启用绑定"}
                        onCheckedChange={(enabled) =>
                          update.mutate({ bindingId: binding.id, enabled })
                        }
                      />
                    </TableCell>
                    <TableCell className="text-right">
                      <Button
                        variant="ghost"
                        size="icon"
                        aria-label="解绑"
                        disabled={busy}
                        onClick={() => {
                          remove.reset();
                          setRemoving(binding);
                        }}
                      >
                        <Trash2 />
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          ) : (
            <EmptyState message="还没绑渠道；配好凭据后点上方「新增绑定」。" />
          )}
        </CardContent>
      </Card>

      {update.isError ? (
        <p className="text-sm text-destructive">{(update.error as Error).message}</p>
      ) : null}
      {remove.isError ? (
        <p className="text-sm text-destructive">{(remove.error as Error).message}</p>
      ) : null}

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
                <p className="text-sm text-destructive">{(create.error as Error).message}</p>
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

      <Dialog open={removing !== null} onOpenChange={(open) => !open && setRemoving(null)}>
        <DialogContent className="sm:max-w-sm">
          <DialogHeader>
            <DialogTitle>解绑这个渠道？</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            {removing
              ? `${providerLabel(removing.provider)} · ${removing.external_name ?? removing.external_id_masked}`
              : ""}
            <br />
            该 agent 不再从这里收发消息；绑定记录保留，可重新添加。
          </p>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setRemoving(null)}>取消</Button>
            <Button
              variant="destructive"
              disabled={remove.isPending}
              onClick={() => removing && remove.mutate(removing.id)}
            >
              解绑
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function ProviderCard({
  provider,
  onAdd,
}: {
  provider: AdminAgentChannelProvider;
  onAdd: () => void;
}) {
  return (
    <Card>
      <CardContent className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span className="font-medium">{provider.label}</span>
          <Badge variant={stateVariant(provider.state)} className="font-normal">
            {STATE_LABEL[provider.state] ?? provider.state}
          </Badge>
        </div>
        {provider.configured ? (
          <Button size="sm" variant="secondary" onClick={onAdd}>
            新增绑定
          </Button>
        ) : (
          <Button size="sm" variant="outline" asChild>
            <Link to="/admin/channels">去配置</Link>
          </Button>
        )}
      </CardContent>
    </Card>
  );
}
