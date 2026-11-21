import { useState } from "react";
import { Bot, ChevronLeft, ChevronRight, Plus, Wallet } from "lucide-react";
import { Link } from "react-router-dom";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import { useCreateAccount, useMyAccounts } from "@/lib/account-queries";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";
import { useMyAgents } from "@/lib/user-queries";

function CreateAccountDialog() {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [capital, setCapital] = useState("1000000");
  const mutation = useCreateAccount();

  const submit = () => {
    const value = Number(capital);
    if (!name.trim() || !Number.isFinite(value) || value <= 0) return;
    mutation.mutate(
      { name: name.trim(), initial_capital: value },
      {
        onSuccess: () => {
          setName("");
          setCapital("1000000");
          setOpen(false);
        },
      },
    );
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm">
          <Plus className="mr-1 size-4" />
          新建账户
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建股票账户</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="account-name">账户名</Label>
            <Input
              id="account-name"
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="比如：打板主仓"
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="account-capital">初始本金（元）</Label>
            <Input
              id="account-capital"
              inputMode="numeric"
              value={capital}
              onChange={(e) => setCapital(e.target.value)}
            />
          </div>
          {mutation.error ? (
            <p className="text-xs text-destructive">
              {(mutation.error as Error).message}
            </p>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button onClick={submit} disabled={mutation.isPending}>
            {mutation.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function AccountsPage() {
  const [includeArchived, setIncludeArchived] = useState(false);
  const accountsQuery = useMyAccounts(includeArchived);
  const agentsQuery = useMyAgents();
  const items = accountsQuery.data?.items ?? [];
  const agentName = (agentId: number | null) =>
    (agentsQuery.data?.items ?? []).find((a) => a.agent_id === agentId)?.name ??
    `agent #${agentId}`;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <Button asChild variant="ghost" size="icon" className="size-8">
            <Link to="/me" aria-label="返回我的">
              <ChevronLeft className="size-4" />
            </Link>
          </Button>
          <div>
            <h1 className="text-base font-semibold">股票账户</h1>
          </div>
        </div>
        <CreateAccountDialog />
      </div>

      <div className="flex items-center gap-2">
        <Button
          type="button"
          size="sm"
          variant={includeArchived ? "secondary" : "outline"}
          className="h-7 px-2.5 text-xs"
          onClick={() => setIncludeArchived((v) => !v)}
        >
          {includeArchived ? "含已归档" : "只看可用"}
        </Button>
        <span className="text-[11px] text-muted-foreground">
          共 {accountsQuery.data?.count ?? 0} 个
        </span>
      </div>

      {accountsQuery.isLoading ? (
        <div className="space-y-2">
          <Skeleton className="h-16 w-full" />
          <Skeleton className="h-16 w-full" />
        </div>
      ) : items.length === 0 ? (
        <Card>
          <CardContent className="flex flex-col items-center gap-3 p-8 text-center">
            <Wallet className="size-6 text-muted-foreground" />
            <p className="text-sm text-muted-foreground">还没有股票账户</p>
            <CreateAccountDialog />
          </CardContent>
        </Card>
      ) : (
        <div className="space-y-2">
          {items.map((account) => (
            <Link
              key={account.account_id}
              to={`/me/accounts/${account.account_id}`}
              className="group block"
            >
              <Card
                className={cn(
                  "transition-colors hover:bg-accent/40",
                  account.archived && "opacity-70",
                )}
              >
                <CardContent className="flex items-center gap-3 p-3 sm:p-4">
                  <span className="rounded-md bg-muted p-2 text-muted-foreground">
                    <Wallet className="size-4" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="truncate text-sm font-medium">
                        {account.name}
                      </span>
                      {account.archived ? (
                        <Badge variant="outline" className="text-[10px] font-normal">
                          已归档
                        </Badge>
                      ) : null}
                      {account.bound_agent_id != null ? (
                        <Badge
                          variant="secondary"
                          className="text-[10px] font-normal"
                        >
                          <Bot className="mr-1 size-3" />
                          {agentName(account.bound_agent_id)}
                        </Badge>
                      ) : (
                        <Badge variant="outline" className="text-[10px] font-normal">
                          未绑定
                        </Badge>
                      )}
                    </div>
                    <div className="mt-1 flex flex-wrap gap-x-3 text-[11px] text-muted-foreground">
                      <span className="tabular-nums">
                        可用 ¥{formatAmount(account.cash)}
                      </span>
                      {account.equity != null ? (
                        <span className="tabular-nums">
                          权益 ¥{formatAmount(account.equity)}
                        </span>
                      ) : null}
                    </div>
                  </div>
                  <ChevronRight className="size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
                </CardContent>
              </Card>
            </Link>
          ))}
        </div>
      )}
    </div>
  );
}
