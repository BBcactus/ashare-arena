import { RowActions, TableIdentity } from "@/components/admin/table-presentation";
import { AdminAccountTradeSheet } from "@/components/admin/admin-account-trade-sheet";
import { AdminAccountRulesDialog } from "@/components/admin/admin-account-rules-dialog";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { SearchInput } from "@/components/ui/search-input";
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
import { adminContestAccountLocked, isContestAccount } from "@/lib/account-status";
import { BOARD_LABEL } from "@/lib/trade-rule-format";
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
  return isContestAccount(account) ? "比赛" : "个人";
}

/** 板块列表压成一行：全开/全禁比列四个更好读，部分放开才逐项列。 */
function boardsText(boards: string[]) {
  if (boards.length === 0) return "禁止买入";
  if (boards.length === 4) return "全部";
  return boards.map((key) => BOARD_LABEL[key] ?? key).join("、");
}

export function AdminAccountsPage() {
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");
  const [filter, setFilter] = useState<Filter>("all");
  const [createOpen, setCreateOpen] = useState(false);
  const [removeTarget, setRemoveTarget] = useState<AdminAccount | null>(null);
  const [tradeTarget, setTradeTarget] = useState<AdminAccount | null>(null);
  const [rulesTarget, setRulesTarget] = useState<AdminAccount | null>(null);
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
      map.set(agent.principal_id, agent.name);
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
    const key = keyword.trim().toLowerCase();
    if (key && ![account.name, account.account_id, owners.get(account.principal_id) ?? "", ...account.bound_agent_ids].some((value) => value.toLowerCase().includes(key))) return false;
    if (filter === "archived") return account.archived;
    if (account.archived) return false;
    if (filter === "contest") return isContestAccount(account);
    if (filter === "personal") return !isContestAccount(account);
    return true;
  });

  return (
    <div className="space-y-4">
      <PageHeader title="账户管理" />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SegmentedControl options={FILTERS} value={filter} onValueChange={setFilter} />
        <div className="flex flex-wrap items-center gap-2">
          <SearchInput value={keyword} onChange={(event) => setKeyword(event.target.value)} placeholder="搜索账户 / 归属 / ID" aria-label="搜索账户" />
        <Button size="sm" onClick={() => setCreateOpen(true)}>
          <Plus />
          新建账户
        </Button>
        </div>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">账户 <span className="ml-1 font-normal text-muted-foreground">{items.length}</span></CardTitle>
        </CardHeader>
        <CardContent><div className="-mx-4 -mb-4">
          {accounts.isLoading ? (
            <TableSkeleton rows={6} />
          ) : accounts.isError ? (
            <ErrorState message={accounts.error.message} onRetry={() => void accounts.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message="没有符合条件的账户" />
          ) : (
            <Table mobileLayout="cards" className="table-fixed min-w-[950px]">
              <TableHeader>
                <TableRow>
                  <TableHead className="w-[32%]">账户</TableHead>
                  <TableHead className="w-[18%]">归属</TableHead>
                  <TableHead className="w-[104px]">可买板块</TableHead>
                  <TableHead className="w-[100px] text-right">初始本金</TableHead>
                  <TableHead className="w-[100px] text-right">现金</TableHead>
                  <TableHead className="w-[100px] text-right">可用</TableHead>
                  <TableHead className="w-[190px] text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((account) => (
                  <TableRow key={account.account_id}>
                    <TableCell>
                      <TableIdentity name={account.name} id={account.account_id} subtitle={
                        <span className="flex items-center gap-1.5">
                          <Badge variant="secondary" className="text-[10px] font-normal">{accountKind(account)}{account.contest_id !== null ? ` #${account.contest_id}` : ""}</Badge>
                          {account.archived ? <Badge variant="outline" className="text-[10px] font-normal">已归档</Badge> : null}
                          <span className="truncate">{account.bound_agent_ids.map((id) => agents.data?.items.find((agent) => agent.agent_id === id)?.name ?? id.slice(0, 8)).join("、") || "未绑定 Agent"}</span>
                        </span>
                      } />
                    </TableCell>
                    <TableCell label="归属" className="truncate" title={account.principal_id}>
                      {owners.get(account.principal_id) ?? `#${account.principal_id.slice(0, 8)}`}
                    </TableCell>
                    <TableCell label="可买板块" className="truncate">
                      {boardsText(account.rules.allowed_boards)}
                    </TableCell>
                    <TableCell label="初始本金" className="whitespace-nowrap text-right tabular-nums">
                      ¥{formatAmount(account.initial_capital)}
                    </TableCell>
                    <TableCell label="现金" className="whitespace-nowrap text-right tabular-nums">
                      ¥{formatAmount(account.cash)}
                    </TableCell>
                    <TableCell label="可用资金" className="whitespace-nowrap text-right tabular-nums">
                      ¥{formatAmount(account.available_cash)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      <div className="flex items-center justify-end gap-0.5">
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => setTradeTarget(account)}
                        >
                          明细
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={adminContestAccountLocked(account)}
                          title={
                            adminContestAccountLocked(account)
                              ? "比赛账户的交易规则由赛制指定"
                              : undefined
                          }
                          onClick={() => setRulesTarget(account)}
                        >
                          规则
                        </Button>
                        <BindButton
                          account={account}
                          agents={agents.data?.items ?? []}
                          pending={bind.isPending}
                          onBind={(agentId) =>
                            bind.mutate({ id: account.account_id, agentId })
                          }
                        />
                        <RenameButton
                          account={account}
                          pending={rename.isPending}
                          onRename={(value) =>
                            rename.mutate({ id: account.account_id, value })
                          }
                        />
                        <RowActions label={account.name} actions={[
                          ...account.bound_agent_ids.map((agentId) => ({ label: `解绑 ${agents.data?.items.find((agent) => agent.agent_id === agentId)?.name ?? agentId.slice(0, 8)}`, disabled: unbind.isPending, onSelect: () => unbind.mutate({ id: account.account_id, agentId }) })),
                          { label: account.archived ? "恢复" : "归档", disabled: archive.isPending || restore.isPending || adminContestAccountLocked(account), onSelect: () => account.archived ? restore.mutate(account.account_id) : archive.mutate(account.account_id) },
                          { label: "删除", destructive: true, disabled: remove.isPending || adminContestAccountLocked(account), onSelect: () => { remove.reset(); setRemoveTarget(account); } },
                        ]} />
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

      <AdminAccountTradeSheet
        account={tradeTarget}
        onClose={() => setTradeTarget(null)}
      />

      <AdminAccountRulesDialog
        account={rulesTarget}
        onClose={() => setRulesTarget(null)}
        onSaved={() => void refresh()}
      />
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
