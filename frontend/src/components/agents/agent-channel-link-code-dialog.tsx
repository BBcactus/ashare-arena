import { useEffect, useMemo, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { ExternalLink } from "lucide-react";

import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { SegmentedControl } from "@/components/ui/segmented-control";
import {
  createMyAgentChannelLinkCode,
  deleteMyAgentChannelLinkCode,
  type MyAgentChannelExternalType,
  type MyAgentChannelLinkCode,
} from "@/lib/user-auth";
import type { AgentId } from "@/lib/identity-ids";

const TYPE_OPTIONS = [
  { value: "user" as const, label: "单聊" },
  { value: "chat" as const, label: "群" },
];

function remainingSeconds(expiresAt: string | null): number {
  if (!expiresAt) return 0;
  const diff = Math.floor((new Date(expiresAt).getTime() - Date.now()) / 1000);
  return Math.max(0, diff);
}

function formatRemaining(seconds: number): string {
  const minutes = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

/**
 * owner 生成配对码（S5）：不知道 open_id 也能把当前会话连到自己的 agent。
 *
 * 码只在创建响应里出现一次——关掉弹窗就再也看不到，只能重新生成。所以这里
 * 不做「列表 + 历史码」，只保留当前这一枚与它的倒计时。
 */
export function AgentChannelLinkCodeDialog({
  agentId,
  provider,
  providerLabel,
  open,
  onOpenChange,
  onClosed,
}: {
  agentId: AgentId;
  provider: string;
  providerLabel: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 关窗后回调（owner 页用它刷新绑定列表：码可能已经在 IM 里配对成功）。 */
  onClosed?: () => void;
}) {
  const [externalType, setExternalType] = useState<MyAgentChannelExternalType>("user");
  const [issued, setIssued] = useState<MyAgentChannelLinkCode | null>(null);
  const [tick, setTick] = useState(0);

  const create = useMutation({
    mutationFn: () => createMyAgentChannelLinkCode(agentId, { provider, external_type: externalType }),
    onSuccess: (data) => {
      setIssued(data.link_code);
      setTick(0);
    },
  });

  const revoke = useMutation({
    mutationFn: (code: string) => deleteMyAgentChannelLinkCode(agentId, code),
  });

  useEffect(() => {
    if (!issued) return;
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000);
    return () => window.clearInterval(timer);
  }, [issued]);

  const remaining = useMemo(() => {
    void tick;
    return remainingSeconds(issued?.expires_at ?? null);
  }, [issued, tick]);

  const close = (next: boolean) => {
    if (!next && issued && remaining > 0) revoke.mutate(issued.code);
    if (!next) {
      setIssued(null);
      create.reset();
      revoke.reset();
      onClosed?.();
    }
    onOpenChange(next);
  };

  return (
    <Dialog open={open} onOpenChange={close}>
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>{issued ? "把配对码发到这个会话" : `连接${providerLabel}`}</DialogTitle>
          {issued ? (
            <DialogDescription>
              {remaining > 0 ? `剩余 ${formatRemaining(remaining)}` : "已过期，重新生成"}
            </DialogDescription>
          ) : null}
        </DialogHeader>

        {issued ? (
          <div className="space-y-4">
            <div className="rounded-md border bg-muted/40 px-4 py-6 text-center">
              <code className="font-mono text-2xl tracking-[0.2em]">{issued.code}</code>
            </div>
            <div className="flex items-center gap-2">
              <CopyButton value={issued.code} className="flex-1" label="复制配对码" />
              {issued.deep_link ? (
                <Button variant="outline" size="sm" asChild>
                  <a href={issued.deep_link} target="_blank" rel="noreferrer">
                    <ExternalLink />
                    打开
                  </a>
                </Button>
              ) : null}
            </div>
          </div>
        ) : (
          <div className="space-y-4">
            <SegmentedControl
              options={TYPE_OPTIONS}
              value={externalType}
              onValueChange={setExternalType}
            />
            {create.error ? (
              <p className="text-sm text-destructive">{(create.error as Error).message}</p>
            ) : null}
          </div>
        )}

        <DialogFooter>
          {issued ? (
            <Button variant="outline" onClick={() => close(false)}>
              完成
            </Button>
          ) : (
            <Button onClick={() => create.mutate()} disabled={create.isPending}>
              生成
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
