import { useState } from "react";
import { Link } from "react-router-dom";

import { EmptyState } from "@/components/market/data-state";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useBindAccountToAgent, useUnbindAccount } from "@/lib/account-queries";
import type { MyAccount } from "@/lib/account-types";
import { useMyAgents } from "@/lib/user-queries";

export function AccountAgentBindingDialog({
  account,
  open,
  onOpenChange,
}: {
  account: Pick<MyAccount, "account_id" | "name" | "bound_agent_id" | "archived">;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const agentsQuery = useMyAgents();
  const agents = agentsQuery.data?.items ?? [];
  const currentAgent = agents.find((agent) => agent.agent_id === account.bound_agent_id);
  const [targetAgentId, setTargetAgentId] = useState<string | null>(null);
  const currentAgentUnbind = useUnbindAccount(account.bound_agent_id ?? "");
  const targetAgent = agents.find((agent) => agent.agent_id === targetAgentId);
  const targetBind = useBindAccountToAgent();
  const busy = currentAgentUnbind.isPending || targetBind.isPending;

  const bindTo = async (agentId: string) => {
    await targetBind.mutateAsync({ agentId, accountId: account.account_id }, {
      onSuccess: () => onOpenChange(false),
    });
    setTargetAgentId(null);
  };

  const confirmRebind = async () => {
    if (account.bound_agent_id == null || targetAgentId == null) return;
    await currentAgentUnbind.mutateAsync(account.account_id);
    await bindTo(targetAgentId);
  };

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{account.bound_agent_id == null ? "绑定 agent" : "改绑 agent"}</DialogTitle>
            <DialogDescription>为“{account.name}”选择一个 agent。</DialogDescription>
          </DialogHeader>
          {agentsQuery.isError ? (
            <p className="text-sm text-destructive">读取 agent 列表失败：{(agentsQuery.error as Error).message}</p>
          ) : agentsQuery.isLoading ? (
            <p className="text-sm text-muted-foreground">正在加载 agent…</p>
          ) : agents.length === 0 ? (
            <EmptyState
              message="还没有 agent"
              action={<Button asChild variant="outline" size="sm"><Link to="/me/agents">前往 Agent 管理</Link></Button>}
            />
          ) : (
            <div className="space-y-2">
              {agents.map((agent) => {
                const isCurrent = agent.agent_id === account.bound_agent_id;
                return (
                  <div key={agent.agent_id} className="flex items-center justify-between gap-3 rounded-md border p-3">
                    <span className="min-w-0 truncate text-sm">{agent.name}{isCurrent ? "（当前绑定）" : ""}</span>
                    {isCurrent ? (
                      <Button size="sm" variant="outline" disabled>当前绑定</Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={busy || account.archived}
                        onClick={() => {
                          targetBind.reset();
                          currentAgentUnbind.reset();
                          if (account.bound_agent_id != null) setTargetAgentId(agent.agent_id);
                          else void bindTo(agent.agent_id);
                        }}
                      >
                        绑定
                      </Button>
                    )}
                  </div>
                );
              })}
              {account.archived ? <p className="text-xs text-muted-foreground">归档账户不能更改绑定。</p> : null}
              {(targetBind.error || currentAgentUnbind.error) ? (
                <p role="alert" className="text-sm text-destructive">
                  {((targetBind.error ?? currentAgentUnbind.error) as Error).message}
                </p>
              ) : null}
              {currentAgent && account.bound_agent_id != null ? (
                <p className="text-xs text-muted-foreground">当前绑定到 {currentAgent.name}。</p>
              ) : null}
            </div>
          )}
          <DialogFooter>
            <Button variant="ghost" onClick={() => onOpenChange(false)}>关闭</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <Dialog open={targetAgentId !== null} onOpenChange={(next) => { if (!next && !busy) setTargetAgentId(null); }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>确认改绑账户</DialogTitle>
            <DialogDescription>
              “{account.name}”当前绑定到 {currentAgent?.name ?? "其他 agent"}。改绑后将先解绑，再绑定到 {targetAgent?.name ?? "所选 agent"}。
            </DialogDescription>
          </DialogHeader>
          {(targetBind.error || currentAgentUnbind.error) ? (
            <p role="alert" className="text-sm text-destructive">{((targetBind.error ?? currentAgentUnbind.error) as Error).message}</p>
          ) : null}
          <DialogFooter>
            <Button variant="ghost" disabled={busy} onClick={() => setTargetAgentId(null)}>取消</Button>
            <Button disabled={busy || !targetAgent} onClick={() => void confirmRebind()}>
              {busy ? "改绑中…" : "解绑并改绑"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
