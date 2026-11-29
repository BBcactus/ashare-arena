import { CopyButton } from "@/components/ui/copy-button";
import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { useMemo, useState } from "react";
import { Plus } from "lucide-react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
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
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  archiveAdminAccount,
  bindAdminAccount,
  createAdminAccount,
  deleteAdminAccount,
  listAdminAccounts,
  listAdminAgents,
  listAdminPrincipals,
  listPlatformUsers,
  renameAdminAccount,
  unarchiveAdminAccount,
  unbindAdminAccount,
  type AdminAccount,
} from "@/lib/admin-api";
import { formatAmount } from "@/lib/format";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { cn } from "@/lib/utils";

type Filter = "all" | "personal" | "contest" | "archived";

const FILTERS: { value: Filter; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "personal", label: "个人" },
  { value: "contest", label: "比赛" },
  { value: "archived", label: "已归档" },
];

function accountKind(account: AdminAccount) {
  return account.contest_id !== null ? "比赛" : "个人";
}

export function AdminAccountsPage() {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<Filter>("all");
  const [createOpen, setCreateOpen] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<AdminAccount | null>(null);
  const [principalId, setPrincipalId] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [capital, setCapital] = useState("1000000");

  const accounts = useQuery({
    queryKey: ["admin", "accounts"],
    queryFn: () => listAdminAccounts(true),
  });
  const principals = useQuery({
    queryKey: ["admin", "principals"],
    queryFn: listAdminPrincipals,
  });
  const agents = useQuery({
    queryKey: ["admin", "agents"],
    queryFn: () => listAdminAgents(),
  });
  const users = useQuery({
    queryKey: ["admin", "users"],
    queryFn: listPlatformUsers,
  });

  // principal_id → 归属人展示名：个人主体用用户名，agent 主体用「agent 编号 · 名字」。
  // 账户接口只回 principal_id，这里用两份已有列表做客户端 join，不新增后端字段。
  const owners = useMemo(() => {
    const map = new Map<string, string>();
    for (const user of users.data?.items ?? []) {
      map.set(user.principal_id, user.username);
    }
    for (const agent of agents.data?.items ?? []) {
      map.set(agent.principal_id, `agent ${agent.agent_id} · ${agent.name}`);
    }
    return map;
  }, [users.data, agents.data]);

  const refresh = () =>
    queryClient.invalidateQueries({ queryKey: ["admin", "accounts"] });

  const create = useMutation({
    mutationFn: () =>
      createAdminAccount({
        principal_id: principalId!,
        name: name.trim(),
        initial_capital: Number(capital),
      }),
    onSuccess: () => {
      setCreateOpen(false);
      setName("");
      setPrincipalId(null);
      void refresh();
    },
  });
  const rename = useMutation({
    mutationFn: ({ id, value }: { id: string; value: string }) =>
      renameAdminAccount(id, value),
    onSuccess: () => void refresh(),
  });
  const archive = useMutation({
    mutationFn: archiveAdminAccount,
    onSuccess: () => void refresh(),
  });
  const restore = useMutation({
    mutationFn: unarchiveAdminAccount,
    onSuccess: () => void refresh(),
  });
  const remove = useMutation({
    mutationFn: deleteAdminAccount,
    onSuccess: () => {
      setRemoveTarget(null);
      void refresh();
    },
  });
  const bind = useMutation({
    mutationFn: ({ id, agentId }: { id: string; agentId: AgentId }) =>
      bindAdminAccount(id, agentId),
    onSuccess: () => void refresh(),
  });
  const unbind = useMutation({
    mutationFn: ({ id, agentId }: { id: string; agentId: AgentId }) =>
      unbindAdminAccount(id, agentId),
    onSuccess: () => void refresh(),
  });

  const items = (accounts.data?.items ?? []).filter((account) => {
    if (filter === "archived") return account.archived;
    if (account.archived) return false;
    if (filter === "contest") return account.contest_id !== null;
    if (filter === "personal") return account.contest_id === null;
    return true;
  });

  return (
    <div className="space-y-4">
      <PageHeader title="账户管理" />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1">
          {FILTERS.map((item) => (
            <Button
              key={item.value}
              size="sm"
              variant={filter === item.value ? "secondary" : "ghost"}
              onClick={() => setFilter(item.value)}
            >
              {item.label}
            </Button>
          ))}
        </div>
        <Button size="sm" onClick={() => setCreateOpen(true)}>
          <Plus />
          新建账户
        </Button>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">账户</CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {accounts.isLoading ? (
            <div className="p-4">
              <Skeleton className="h-24 w-full" />
            </div>
          ) : items.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">没有账户</p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>账户</TableHead>
                  <TableHead>归属</TableHead>
                  <TableHead className="text-right tabular-nums">初始本金</TableHead>
                  <TableHead className="text-right tabular-nums">现金</TableHead>
                  <TableHead className="text-right tabular-nums">可用</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((account) => (
                  <TableRow key={account.account_id}>
                    <TableCell>
                      <div className="flex items-center gap-1.5">
                        <span className="text-sm">{account.name}</span>
                        {account.archived ? (
                          <Badge
                            variant="outline"
                            className="text-[10px] font-normal"
                          >
                            已归档
                          </Badge>
                        ) : null}
                        {account.contest_id !== null ? (
                          <Badge
                            variant="secondary"
                            className="text-[10px] font-normal"
                          >
                            比赛 #{account.contest_id}
                          </Badge>
                        ) : null}
                      </div>
                      <div className="text-[11px] text-muted-foreground">
                        <CopyButton value={account.account_id} label="复制账户 ID" variant="ghost" className="h-6 px-1 text-xs" />
                        {account.bound_agent_ids.length
                          ? ` · agent ${account.bound_agent_ids.join(", ")}`
                          : ""}
                      </div>
                    </TableCell>
                    <TableCell className="text-sm">
                      <div className="flex items-center gap-1">
                        <span>{accountKind(account)}</span>
                        <span className="text-muted-foreground">·</span>
                        <span
                          className="max-w-[180px] truncate"
                          title={owners.get(account.principal_id)}
                        >
                          {owners.get(account.principal_id) ??
                            `#${account.principal_id}`}
                        </span>
                      </div>
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      ¥{formatAmount(account.initial_capital)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      ¥{formatAmount(account.cash)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      ¥{formatAmount(account.available_cash)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      <div className="flex flex-wrap justify-end gap-1">
                        <BindButton
                          account={account}
                          agents={agents.data?.items ?? []}
                          pending={bind.isPending}
                          onBind={(agentId) =>
                            bind.mutate({ id: account.account_id, agentId })
                          }
                        />
                        {account.bound_agent_ids.map((agentId) => (
                          <Button
                            key={agentId}
                            size="sm"
                            variant="ghost"
                            disabled={unbind.isPending}
                            onClick={() =>
                              unbind.mutate({ id: account.account_id, agentId })
                            }
                          >
                            解绑
                          </Button>
                        ))}
                        <RenameButton
                          account={account}
                          pending={rename.isPending}
                          onRename={(value) =>
                            rename.mutate({ id: account.account_id, value })
                          }
                        />
                        {account.archived ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={restore.isPending}
                            onClick={() => restore.mutate(account.account_id)}
                          >
                            恢复
                          </Button>
                        ) : (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={archive.isPending}
                            onClick={() => archive.mutate(account.account_id)}
                          >
                            归档
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          className="text-destructive"
                          disabled={remove.isPending}
                          onClick={() => {
                            remove.reset();
                            setRemoveTarget(account);
                          }}
                        >
                          删除
                        </Button>
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>新建账户</DialogTitle>
            <DialogDescription>指定归属人，账户由管理员统一开通。</DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label>归属人</Label>
              <div className="max-h-48 space-y-1 overflow-y-auto">
                {(principals.data?.items ?? []).map((principal) => (
                  <Button
                    key={principal.principal_id}
                    type="button"
                    size="sm"
                    variant={
                      principalId === principal.principal_id
                        ? "secondary"
                        : "ghost"
                    }
                    className={cn("w-full justify-start")}
                    onClick={() => setPrincipalId(principal.principal_id)}
                  >
                    {principal.display_name || `#${principal.principal_id}`}
                    <span className="ml-1 text-[11px] text-muted-foreground">
                      #{principal.principal_id}
                    </span>
                  </Button>
                ))}
                {principals.data && principals.data.items.length === 0 ? (
                  <p className="text-sm text-muted-foreground">没有可归属的用户</p>
                ) : null}
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="account-name">账户名</Label>
              <Input
                id="account-name"
                value={name}
                placeholder="留空自动编号"
                maxLength={32}
                onChange={(event) => setName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="account-capital">初始本金（元）</Label>
              <Input
                id="account-capital"
                type="number"
                min={1}
                value={capital}
                onChange={(event) => setCapital(event.target.value)}
              />
            </div>
            {create.error ? (
              <p className="text-xs text-destructive">
                {(create.error as Error).message}
              </p>
            ) : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button
              disabled={principalId === null || create.isPending}
              onClick={() => create.mutate()}
            >
              {create.isPending ? "创建中…" : "创建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={removeTarget !== null}
        onOpenChange={(open) => {
          if (!open) setRemoveTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除账户</DialogTitle>
            <DialogDescription>
              {removeTarget ? `「${removeTarget.name}」删除后不可恢复；有交易记录的账户只能归档。` : ""}
            </DialogDescription>
          </DialogHeader>
          {remove.isError ? (
            <p className="text-xs text-destructive">{(remove.error as Error).message}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRemoveTarget(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={remove.isPending}
              onClick={() => {
                if (removeTarget) remove.mutate(removeTarget.account_id);
              }}
            >
              {remove.isPending ? "删除中…" : "确认删除"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function RenameButton({
  account,
  pending,
  onRename,
}: {
  account: AdminAccount;
  pending: boolean;
  onRename: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState(account.name);

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next);
        if (next) setValue(account.name);
      }}
    >
      <Button size="sm" variant="ghost" onClick={() => setOpen(true)}>
        改名
      </Button>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>改名</DialogTitle>
        </DialogHeader>
        <Input
          value={value}
          maxLength={32}
          onChange={(event) => setValue(event.target.value)}
        />
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            disabled={pending || value.trim().length === 0}
            onClick={() => {
              onRename(value.trim());
              setOpen(false);
            }}
          >
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function BindButton({
  account,
  agents,
  pending,
  onBind,
}: {
  account: AdminAccount;
  agents: { agent_id: AgentId; name: string; status: string }[];
  pending: boolean;
  onBind: (agentId: AgentId) => void;
}) {
  const [open, setOpen] = useState(false);
  const bound = new Set(account.bound_agent_ids);

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <Button
        size="sm"
        variant="ghost"
        disabled={account.archived}
        onClick={() => setOpen(true)}
      >
        绑定
      </Button>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>绑定 agent</DialogTitle>
          <DialogDescription>
            一个账户同时只能绑一个 agent，第一个绑定自动成为默认。
          </DialogDescription>
        </DialogHeader>
        <div className="max-h-64 space-y-1 overflow-y-auto">
          {agents.map((agent) => (
            <Button
              key={agent.agent_id}
              type="button"
              size="sm"
              variant={bound.has(agent.agent_id) ? "secondary" : "ghost"}
              className="w-full justify-start"
              disabled={pending || bound.has(agent.agent_id)}
              onClick={() => {
                onBind(agent.agent_id);
                setOpen(false);
              }}
            >
              {agent.name}
              <span className="ml-1 text-[11px] text-muted-foreground">
                #{agent.agent_id} · {labelOf(AGENT_STATUS_LABEL, agent.status)}
              </span>
            </Button>
          ))}
          {agents.length === 0 ? (
            <p className="text-sm text-muted-foreground">没有 agent</p>
          ) : null}
        </div>
      </DialogContent>
    </Dialog>
  );
}
