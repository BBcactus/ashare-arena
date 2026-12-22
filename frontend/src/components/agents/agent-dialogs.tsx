import { accountDisplayName } from "@/lib/account-name";
/** agent 详情页齿轮抽屉使用的编辑、引擎接入和账户管理对话框。 */
import { useEffect, useState } from "react";
import { toast } from "sonner";
import { useQuery } from "@tanstack/react-query";
import { Check, ShieldAlert } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";

import { Alert, AlertDescription } from "@/components/ui/alert";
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
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Picker } from "@/components/strategy/picker";
import {
  RoleCreateDialog,
} from "@/components/strategy/create-dialogs";
import { listRoles } from "@/lib/strategy-api";
import { strategyOwnershipLabel } from "@/lib/strategy-ownership";
import {
  useAgentDeletePreview,
  useDeleteMyAgent,
  useIssuePairingCode,
  useUnbindMyAgent,
  useUpdateMyAgent,
} from "@/lib/user-queries";
import {
  AGENT_ENGINES,
  type AgentEngine,
  type AgentSubscriptionPreset,
  type MyAgent,
  type PairingCodeResult,
} from "@/lib/user-auth";
import {
  useAgentAccounts,
  useBindAccount,
  useMyAccounts,
  useSetDefaultAccount,
  useUnbindAccount,
} from "@/lib/account-queries";
import type { MyAccount } from "@/lib/account-types";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";
import { Link } from "react-router";

function AccountLabel({ account }: { account: MyAccount }) {
  return (
    <div className="min-w-0">
      <div className="break-words text-sm font-medium">{accountDisplayName(account)}</div>
      <div className="text-xs text-muted-foreground">
        可用资金 {formatAmount(account.available_cash)} {account.currency}
      </div>
    </div>
  );
}

export function AccountBindDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: Pick<MyAgent, "agent_id" | "name">;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const bindings = useAgentAccounts(agent.agent_id);
  const accounts = useMyAccounts();
  const bind = useBindAccount(agent.agent_id);
  const unbind = useUnbindAccount(agent.agent_id);
  const setDefault = useSetDefaultAccount(agent.agent_id);
  const [confirmAccount, setConfirmAccount] = useState<MyAccount | null>(null);
  const busy = bind.isPending || unbind.isPending || setDefault.isPending ||
    bindings.isFetching || accounts.isFetching;
  const bound = bindings.data?.items;
  const accountItems = accounts.data?.items ?? [];
  const boundIds = new Set(bound?.map((row) => row.account_id));
  const candidates = accountItems.filter((account) =>
    !account.archived && account.bound_agent_id !== agent.agent_id && !boundIds.has(account.account_id)
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-h-[85vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle>管理账户绑定 · {agent.name}</DialogTitle>
          <DialogDescription>首个绑定的股票账户会成为默认账户。</DialogDescription>
        </DialogHeader>
        {bindings.isError || accounts.isError ? (
          <ErrorState
            message={(bindings.error ?? accounts.error)?.message}
            onRetry={() => { void bindings.refetch(); void accounts.refetch(); }}
          />
        ) : !bound || !candidates ? (
          <TableSkeleton rows={2} />
        ) : (
          <>
            <section className="space-y-2">
              <h3 className="text-sm font-medium">已绑定账户</h3>
              {bound.length === 0 && <EmptyState message="还没有绑定账户" />}
              {bound.map((account) => (
                <div key={account.account_id} className="flex flex-wrap items-center gap-2 rounded-md border p-3">
                  <AccountLabel account={account} />
                  {account.is_default && <Badge variant="secondary">默认</Badge>}
                  <div className="ml-auto flex gap-2">
                    {!account.is_default && (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => {
                        bind.reset();
                        setDefault.mutate(account.account_id);
                      }}>
                        设为默认
                      </Button>
                    )}
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy}
                      onClick={() => {
                        unbind.reset();
                        setConfirmAccount(account);
                      }}
                    >
                      解绑
                    </Button>
                  </div>
                </div>
              ))}
            </section>
            <section className="space-y-2">
              <h3 className="text-sm font-medium">可绑定账户</h3>
              {candidates.length === 0 && accountItems.filter((account) => !account.archived).length === 0 ? (
                <EmptyState
                  message="还没有账户"
                  action={<Button asChild variant="outline" size="sm"><Link to="/capital">前往资金池创建账户</Link></Button>}
                />
              ) : null}
              {candidates.length === 0 && bound.length === 0 && accountItems.some((account) =>
                !account.archived && account.bound_agent_id != null && account.bound_agent_id !== agent.agent_id
              ) ? (
                <EmptyState
                  message="所有账户已被其他 agent 绑定，可先在账户页解绑或新建账户"
                  action={<Button asChild variant="outline" size="sm"><Link to="/me/accounts">前往账户页</Link></Button>}
                />
              ) : null}
              {candidates.length === 0 && accountItems.some((account) =>
                !account.archived && (account.bound_agent_id == null || account.bound_agent_id === agent.agent_id)
              ) ? <EmptyState message="没有可绑定的账户" /> : null}
              {candidates.map((account) => {
                const occupied = account.bound_agent_id != null && account.bound_agent_id !== agent.agent_id;
                return (
                  <div
                    key={account.account_id}
                    className={cn("flex flex-wrap items-center justify-between gap-2 rounded-md border p-3", occupied && "text-muted-foreground")}
                  >
                    <AccountLabel account={account} />
                    <Button
                      size="sm"
                      variant="outline"
                      disabled={busy || occupied}
                      onClick={() => {
                        setDefault.reset();
                        bind.mutate({ account_id: account.account_id, is_default: bound.length === 0 });
                      }}
                    >
                      {occupied ? "已绑其他 agent" : "绑定"}
                    </Button>
                  </div>
                );
              })}
            </section>
          </>
        )}
        <ErrorLine error={bind.error ?? setDefault.error} />
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>完成</Button>
        </DialogFooter>
        {confirmAccount && (
          <Dialog open onOpenChange={(next) => { if (!next) setConfirmAccount(null); }}>
            <DialogContent>
              <DialogHeader>
                <DialogTitle>解绑账户「{confirmAccount.name}」？</DialogTitle>
                <DialogDescription>
                  解绑后，{agent.name} 将无法再使用这个账户交易。账户的持仓和交易记录会保留。
                </DialogDescription>
              </DialogHeader>
              <ErrorLine error={unbind.error} />
              <DialogFooter>
                <Button variant="ghost" onClick={() => setConfirmAccount(null)}>取消</Button>
                <Button variant="destructive" disabled={busy || !boundIds.has(confirmAccount.account_id)}
                  onClick={() => unbind.mutate(confirmAccount.account_id, {
                    onSuccess: () => setConfirmAccount(null),
                  })}>
                  {unbind.isPending ? "解绑中…" : "确认解绑"}
                </Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        )}
      </DialogContent>
    </Dialog>
  );
}

function ErrorLine({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <Alert variant="destructive">
      <ShieldAlert className="size-4" />
      <AlertDescription>{(error as Error).message}</AlertDescription>
    </Alert>
  );
}

/** 编辑 agent 名称与角色；交易限制和打法授权属于股票账户。 */
export function EditAgentDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [name, setName] = useState(agent.name);
  const [role, setRole] = useState(agent.role);
  const [roleCreateOpen, setRoleCreateOpen] = useState(false);
  // 换角色时后端可能刚按预设带出订阅：先把回执显示出来再关窗（item 137）。
  const [receipt, setReceipt] = useState<AgentSubscriptionPreset | null>(null);
  const mutation = useUpdateMyAgent();

  // 每次打开都从干净状态开始：上一次的「已订阅 N 条」回执照不应留在这一次。
  useEffect(() => {
    if (open) setReceipt(null);
  }, [open]);

  // key 必须带 "active"：`["strategy","roles"]` / `["strategy","playbooks"]` 是「全部可见」的
  // 缓存（角色表单 / 我的角色 / 我的打法用），同一个 key 挂两种 queryFn 会按谁先挂载返回不同集合。
  const roles = useQuery({
    queryKey: ["strategy", "roles", "active"],
    queryFn: () => listRoles({ status: "active" }),
    staleTime: 30_000,
  });
  // 打法下拉不再写死 `status=active`（item 119）：草稿打法也能绑定，可见性由后端按当前
  // 用户算；`["strategy","playbooks"]` 就是「全部可见」的约定缓存。
  const roleOptions = (roles.data?.fact?.items ?? []).map((item) => ({
    value: item.name,
    label: item.name,
    hint: strategyOwnershipLabel(item),
  }));
  const submit = () => {
    mutation.mutate(
      {
        agentId: agent.agent_id,
        input: {
          name: name.trim() || undefined,
          role,
        },
      },
      {
        onSuccess: (data) => {
          const preset = data.subscription_preset;
          if (preset && preset.applied.length > 0) {
            setReceipt(preset);
            return;
          }
          onOpenChange(false);
        },
      },
    );
  };

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="max-h-[85vh] overflow-auto">
          <DialogHeader>
            <DialogTitle>编辑 {agent.name}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-2">
              <Label htmlFor="edit-name">名字</Label>
              <Input
                id="edit-name"
                value={name}
                onChange={(event) => setName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>角色</Label>
                <Button
                  type="button"
                  size="sm"
                  variant="link"
                  className="h-auto px-0"
                  onClick={() => setRoleCreateOpen(true)}
                >
                  新建角色
                </Button>
              </div>
              <Picker
                value={role}
                onChange={setRole}
                options={roleOptions}
                placeholder={roles.isPending ? "加载中…" : "选择角色"}
              />
            </div>
            <ErrorLine error={mutation.error} />
            {receipt ? (
              <Alert>
                <Check className="size-4" />
                <AlertDescription>
                  已按「{receipt.role}」订阅 {receipt.applied.length} 条，可在订阅页继续增删。
                </AlertDescription>
              </Alert>
            ) : null}
          </div>
          <DialogFooter>
            <Button
              variant="ghost"
              onClick={() => {
                setName(agent.name);
                setRole(agent.role);
                setReceipt(null);
              }}
            >
              重置
            </Button>
            <Button
              onClick={receipt ? () => onOpenChange(false) : submit}
              disabled={mutation.isPending || !name.trim()}
            >
              {mutation.isPending ? "保存中…" : receipt ? "完成" : "保存"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <RoleCreateDialog
        open={roleCreateOpen}
        onOpenChange={setRoleCreateOpen}
        onCreated={async (created) => {
          await roles.refetch();
          setRole(created);
        }}
      />
    </>
  );
}

/** 绑定 / 换引擎：选一个 CLI → 发配对码 → 本机 listener 用它换 key。 */
export function BindEngineDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [engine, setEngine] = useState<AgentEngine>(
    (agent.engine as AgentEngine | null) ?? "claude",
  );
  const [issued, setIssued] = useState<PairingCodeResult | null>(null);
  const mutation = useIssuePairingCode(agent.agent_id);

  const command = issued
    ? `python -m app.agent.listener --base-url <platform> --pair ${issued.code} --cli ${engine}`
    : "";

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setIssued(null);
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>绑定引擎 · {agent.name}</DialogTitle>
          <DialogDescription>
            旧凭据在配对成功时自动失效
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-2">
            <Label>执行端</Label>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {AGENT_ENGINES.map((item) => (
                <Button
                  key={item.value}
                  type="button"
                  variant={engine === item.value ? "default" : "outline"}
                  size="sm"
                  className="justify-start"
                  onClick={() => setEngine(item.value)}
                  title={item.hint}
                >
                  {item.label}
                </Button>
              ))}
            </div>
          </div>
          {issued ? (
            <div className="space-y-2 rounded-md border bg-muted/40 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-sm">{issued.code}</span>
                <CopyButton
                  value={issued.code}
                  label="复制配对码"
                  onFailed={() => toast.error("复制配对码失败，请手动选中复制")}
                />
              </div>
              <p className="text-xs text-muted-foreground">24h 内有效</p>
              <div className="flex items-start gap-2">
                <code className="min-w-0 flex-1 break-all rounded bg-background p-2 font-mono text-[11px]">
                  {command}
                </code>
                <CopyButton
                  value={command}
                  onFailed={() => toast.error("复制命令失败，请手动选中复制")}
                />
              </div>
            </div>
          ) : null}
          <ErrorLine error={mutation.error} />
        </div>
        <DialogFooter>
          <Button
            onClick={() =>
              mutation.mutate({ engine }, { onSuccess: setIssued })
            }
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? "生成中…"
              : issued
                ? "重新生成"
                : "生成配对码"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 历史表现：表名 → 人话。没登记的表直接显示表名，不猜。 */
const HISTORY_LABEL: Record<string, string> = {
  agent_record: "复盘",
  run_record: "运行",
  oms_order: "委托",
  contest_entry: "比赛",
  note: "笔记",
  plan: "计划",
  watch_item: "自选",
  agenda_item: "议程",
  desk: "工作台",
  chat_message: "消息",
  chat_room_member: "群成员",
  agent_conversation: "对话",
  risk_breaker: "风控记录",
};

/** 删除后果按预检结果写：有历史 → 说清保留哪些、还能查；没历史 → 说清彻底移除。 */
function DeleteConsequence({
  preview,
}: {
  preview: { has_history: boolean; counts: Record<string, number> } | undefined;
}) {
  if (preview === undefined) {
    return "删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。";
  }
  if (!preview.has_history) {
    return "删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。它还没有任何历史记录，这次会彻底移除，名字可以再用。";
  }
  const parts = Object.entries(preview.counts)
    .map(([table, count]) => `${HISTORY_LABEL[table] ?? table} ${count}`)
    .join(" · ");
  return `删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。历史会保留、仍可查看：${parts}。`;
}

/** 解绑 / 删除确认：两个动作都不可点错，文案要说清「保留什么、失去什么」。 */
export function ConfirmAgentDialog({
  agent,
  mode,
  open,
  onOpenChange,
  onDone,
}: {
  agent: MyAgent;
  mode: "unbind" | "delete";
  open: boolean;
  onOpenChange: (next: boolean) => void;
  onDone?: () => void;
}) {
  const [typed, setTyped] = useState("");
  const unbind = useUnbindMyAgent();
  const remove = useDeleteMyAgent();
  const pending = unbind.isPending || remove.isPending;
  const isDelete = mode === "delete";
  const preview = useAgentDeletePreview(agent.agent_id, isDelete);

  const run = () => {
    const mutation = isDelete ? remove : unbind;
    mutation.mutate(agent.agent_id, {
      onSuccess: () => {
        onOpenChange(false);
        onDone?.();
      },
    });
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setTyped("");
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {isDelete ? `删除 ${agent.name}` : `解绑 ${agent.name} 的引擎`}
          </DialogTitle>
          <DialogDescription>
            {isDelete ? (
              <DeleteConsequence preview={preview.data} />
            ) : (
              "解绑会吊销本机全部凭据，listener 下一次心跳就会退出。记忆、笔记、计划、对话历史全部保留，换引擎重配对即可。"
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="confirm-name">
            输入 <span className="font-mono">{agent.name}</span> 确认
          </Label>
          <Input
            id="confirm-name"
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            placeholder={agent.name}
          />
          <ErrorLine error={isDelete ? remove.error : unbind.error} />
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button
            variant="destructive"
            onClick={run}
            disabled={pending || typed.trim() !== agent.name}
          >
            {pending ? "处理中…" : isDelete ? "删除" : "解绑"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
