import type { ReactNode } from "react";
import { useState } from "react";
import { MessagesSquare, Trash2 } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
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
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

/** 绑定行的展示视图：admin 与 owner 两个接口返回同构，字段以 `binding_item` 为准。 */
export interface AgentChannelBindingView {
  id: number;
  provider: string;
  target_type: string;
  external_id_masked: string;
  external_name: string | null;
  reply_mode: string;
  notify: boolean;
  enabled: boolean;
}

export interface AgentChannelProviderView {
  provider: string;
  label: string;
  state: string;
  configured: boolean;
}

export type ChannelReplyMode = "mirror" | "mention_only" | "off";

export interface AgentChannelPatch {
  reply_mode?: ChannelReplyMode;
  notify?: boolean;
  enabled?: boolean;
}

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

function stateVariant(state: string): "default" | "secondary" | "outline" {
  if (state === "enabled") return "default";
  if (state === "configured") return "secondary";
  return "outline";
}

interface AgentChannelBindingsProps {
  bindings: AgentChannelBindingView[];
  providers: AgentChannelProviderView[];
  /** 任一写操作进行中：统一禁用控件，避免连点。 */
  busy?: boolean;
  /** 写失败信息（解绑 / 改策略），就地显示，不弹 toast。 */
  error?: string | null;
  unbindPending?: boolean;
  emptyHint?: string;
  /** provider 卡片右侧动作：admin 给「新增绑定 / 去配置」，owner 给配对码占位。 */
  renderProviderAction?: (provider: AgentChannelProviderView) => ReactNode;
  hideProviderCards?: boolean;
  onPatch: (bindingId: number, patch: AgentChannelPatch) => void;
  onUnbind: (bindingId: number) => void;
}

/**
 * 渠道绑定列表（admin 与 owner 共用）。
 *
 * 只做展示与交互，状态与请求在调用方：两个面权限不同（admin 能代配 external_id，
 * owner 只能改已有绑定），共用部分必须窄到「一条绑定能改什么、怎么解绑」。
 * 一个 agent 同时只保留一条启用出站绑定（多 IM 单选），后端开新关旧，列表里旧的
 * 会立刻显示成「停用」。
 */
export function AgentChannelBindings({
  bindings,
  providers,
  busy = false,
  error = null,
  unbindPending = false,
  emptyHint = "还没绑渠道。",
  renderProviderAction,
  hideProviderCards = false,
  onPatch,
  onUnbind,
}: AgentChannelBindingsProps) {
  const [removing, setRemoving] = useState<AgentChannelBindingView | null>(null);

  const providerLabel = (provider: string) =>
    providers.find((item) => item.provider === provider)?.label ?? provider;

  return (
    <div className="space-y-4 text-sm">
      {!hideProviderCards ? <div className="grid gap-3 sm:grid-cols-2">
        {providers.map((provider) => (
          <Card key={provider.provider}>
            <CardContent className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <span className="font-medium">{provider.label}</span>
                <Badge variant={stateVariant(provider.state)} className="font-normal">
                  {STATE_LABEL[provider.state] ?? provider.state}
                </Badge>
              </div>
              {renderProviderAction?.(provider)}
            </CardContent>
          </Card>
        ))}
      </div> : null}

      <Card>
        <CardHeaderRow>
          <CardTitle className="flex items-center gap-2 text-sm">
            <MessagesSquare className="size-4 text-muted-foreground" />
            绑定
            <span className="font-normal text-muted-foreground">{bindings.length}</span>
          </CardTitle>
        </CardHeaderRow>
        <CardContent>
          {bindings.length ? (
            <Table mobileLayout="cards">
              <TableHeader>
                <TableRow>
                  <TableHead>渠道</TableHead>
                  <TableHead>目标</TableHead>
                  <TableHead>类型</TableHead>
                  <TableHead>回复</TableHead>
                  <TableHead className="w-[72px]">通知</TableHead>
                  <TableHead className="w-[72px]">启用</TableHead>
                  <TableHead className="w-[56px]" />
                </TableRow>
              </TableHeader>
              <TableBody>
                {bindings.map((binding) => (
                  <TableRow key={binding.id}>
                    <TableCell label="渠道">{providerLabel(binding.provider)}</TableCell>
                    <TableCell label="目标">
                      <div className="min-w-0">
                        <p className="truncate">
                          {binding.external_name ?? binding.external_id_masked}
                        </p>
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
                          onPatch(binding.id, { reply_mode })
                        }
                      />
                    </TableCell>
                    <TableCell label="通知">
                      <Switch
                        checked={binding.notify}
                        disabled={busy}
                        aria-label={binding.notify ? "关闭通知" : "开启通知"}
                        onCheckedChange={(notify) => onPatch(binding.id, { notify })}
                      />
                    </TableCell>
                    <TableCell label="启用">
                      <Switch
                        checked={binding.enabled}
                        disabled={busy}
                        aria-label={binding.enabled ? "停用绑定" : "启用绑定"}
                        onCheckedChange={(enabled) => onPatch(binding.id, { enabled })}
                      />
                    </TableCell>
                    <TableCell className="text-right">
                      <TooltipProvider delayDuration={200}>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <Button
                              variant="ghost"
                              size="icon"
                              aria-label="解绑"
                              disabled={busy}
                              onClick={() => setRemoving(binding)}
                            >
                              <Trash2 />
                            </Button>
                          </TooltipTrigger>
                          <TooltipContent>解绑</TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          ) : (
            <EmptyState message={emptyHint} />
          )}
        </CardContent>
      </Card>

      {error ? <p className="text-sm text-destructive">{error}</p> : null}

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
            <Button variant="ghost" onClick={() => setRemoving(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={unbindPending}
              onClick={() => {
                if (removing) onUnbind(removing.id);
                setRemoving(null);
              }}
            >
              解绑
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
