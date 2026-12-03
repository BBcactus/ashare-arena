import { AccountLifecycleActions } from "@/components/portfolio/account-lifecycle-actions";
import { accountDisplayName } from "@/lib/account-name";
import { PageHeader } from "@/components/layout/page-header";
import { useState, type ReactNode } from "react";
import {
  ArrowDownToLine,
  ArrowUpFromLine,
  Plus,
  Wallet,
  Info,
} from "lucide-react";
import { Link } from "react-router-dom";

import { ErrorState, EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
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
import { useMyAccounts } from "@/lib/account-queries";
import type { MyAccount } from "@/lib/account-types";
import {
  useAllocateCapital,
  useCapitalPool,
  useCapitalTransfers,
  useOpenCapitalAccount,
  useWithdrawCapital,
} from "@/lib/capital-queries";
import type { CapitalTransfer } from "@/lib/capital-types";
import { formatAmount } from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";

const TRANSFER_LABEL: Record<CapitalTransfer["kind"], string> = {
  allocate: "分配",
  withdraw: "转出",
  refund: "销户回流",
  admin_grant: "管理员充值",
  deposit: "模拟入账",
};

type Action = { kind: "allocate" | "withdraw"; account: MyAccount };

function PoolStat({ label, value }: { label: ReactNode; value: string }) {
  return (
    <div className="space-y-1">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-lg font-semibold tabular-nums">{value}</div>
    </div>
  );
}

export function CapitalPage() {
  const poolQuery = useCapitalPool();
  const accountsQuery = useMyAccounts(false);
  const transfersQuery = useCapitalTransfers();
  const openAccount = useOpenCapitalAccount();
  const allocate = useAllocateCapital();
  const withdraw = useWithdrawCapital();

  const [createOpen, setCreateOpen] = useState(false);
  const [createName, setCreateName] = useState("");
  const [createAmount, setCreateAmount] = useState("");
  const [action, setAction] = useState<Action | null>(null);
  const [actionAmount, setActionAmount] = useState("");
  const [error, setError] = useState("");

  const pool = poolQuery.data;
  const accounts = (accountsQuery.data?.items ?? []).filter(
    (account) => !account.archived,
  );
  const available = pool?.available_capital ?? 0;
  const maxAccountCash = pool?.max_account_cash ?? 0;
  const createMax = Math.min(available, maxAccountCash);
  const createValue = Number(createAmount);
  const createInvalid =
    !Number.isFinite(createValue) ||
    createValue <= 0 ||
    createValue > createMax;
  const actionMax =
    action?.kind === "withdraw"
      ? action.account.available_cash
      : Math.min(available, maxAccountCash - (action?.account.cash ?? 0));
  const actionValue = Number(actionAmount);
  const actionInvalid =
    !Number.isFinite(actionValue) ||
    actionValue <= 0 ||
    actionValue > actionMax;
  const atAccountLimit =
    (pool?.accounts.active ?? 0) >= (pool?.accounts.limit ?? 5);

  function resetCreate() {
    setCreateName("");
    setCreateAmount("");
    setError("");
  }

  function resetAction() {
    setAction(null);
    setActionAmount("");
    setError("");
  }

  async function submitCreate() {
    setError("");
    try {
      await openAccount.mutateAsync({
        name: createName.trim(),
        amount: createAmount,
      });
      setCreateOpen(false);
      resetCreate();
    } catch (exc) {
      setError((exc as Error).message);
    }
  }

  async function submitAction() {
    if (
      !action ||
      action.account.source === "contest" ||
      action.account.is_contest
    )
      return;
    setError("");
    try {
      if (action.kind === "withdraw") {
        await withdraw.mutateAsync({
          accountId: action.account.account_id,
          amount: actionAmount,
        });
      } else {
        await allocate.mutateAsync({
          accountId: action.account.account_id,
          amount: actionAmount,
        });
      }
      resetAction();
    } catch (exc) {
      setError((exc as Error).message);
    }
  }

  if (poolQuery.isLoading) {
    return (
      <div className="space-y-4">
        <PageHeader title="我的本金" />
        <div className="space-y-3">
          <Skeleton className="h-28 w-full" />
          <Skeleton className="h-48 w-full" />
        </div>
      </div>
    );
  }

  if (poolQuery.isError) {
    return (
      <div className="space-y-4">
        <PageHeader title="我的本金" />
        <ErrorState
          message={`读不到本金池：${(poolQuery.error as Error).message}`}
          onRetry={() => void poolQuery.refetch()}
        />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>我的本金</>}
        back={{ to: "/me", label: "返回我的" }}
        actions={
          <Button
            size="sm"
            onClick={() => {
              setError("");
              setCreateOpen(true);
            }}
            disabled={atAccountLimit || createMax <= 0}
          >
            <Plus />
            新建账户
          </Button>
        }
      />

      <Card>
        <CardContent className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <PoolStat
            label="总本金"
            value={`¥${formatAmount(pool?.total_capital ?? 0)}`}
          />
          <PoolStat
            label="池中可用"
            value={`¥${formatAmount(pool?.available_capital ?? 0)}`}
          />
          <PoolStat
            label="已分配"
            value={`¥${formatAmount(pool?.allocated_capital ?? 0)}`}
          />
          <PoolStat
            label={
              <span className="inline-flex items-center gap-1">
                账户
                <Button
                  type="button"
                  size="icon"
                  variant="ghost"
                  className="size-5"
                  aria-label="账户额度说明"
                  title="仅未归档的个人账户占用额度；比赛账户不占用账户数量额度。"
                >
                  <Info className="size-3.5" />
                </Button>
              </span>
            }
            value={`${pool?.accounts.active ?? 0}/${pool?.accounts.limit ?? 5}`}
          />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <div className="flex items-center justify-between">
            <CardTitle className="text-base">账户</CardTitle>
            <Link
              to="/me/accounts"
              className="text-xs text-muted-foreground hover:text-foreground"
            >
              全部账户
            </Link>
          </div>
        </CardHeader>
        <CardContent>
          <div className="-mx-4 -mb-4">
            {accountsQuery.isError ? (
              <ErrorState
                message={`读不到账户：${(accountsQuery.error as Error).message}`}
                onRetry={() => void accountsQuery.refetch()}
              />
            ) : accounts.length === 0 ? (
              <div className="flex flex-col items-center gap-2 p-8 text-center">
                <Wallet className="size-5 text-muted-foreground" />
                <Button
                  size="sm"
                  variant="outline"
                  onClick={() => setCreateOpen(true)}
                >
                  新建账户
                </Button>
              </div>
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>账户</TableHead>
                    <TableHead className="text-right tabular-nums">
                      现金
                    </TableHead>
                    <TableHead className="text-right tabular-nums">
                      可用
                    </TableHead>
                    <TableHead className="text-right tabular-nums">
                      本金
                    </TableHead>
                    <TableHead className="text-right tabular-nums">
                      操作
                    </TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {accounts.map((account) => (
                    <TableRow key={account.account_id}>
                      <TableCell>
                        <div className="flex items-center gap-1.5">
                          <Link
                            to={`/me/accounts/${account.account_id}`}
                            className="text-sm font-medium hover:underline"
                          >
                            {accountDisplayName(account)}
                          </Link>
                          {account.source === "contest" ? (
                            <Badge
                              variant="secondary"
                              className="text-[10px] font-normal"
                            >
                              比赛
                            </Badge>
                          ) : null}
                        </div>
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        ¥{formatAmount(account.cash)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        ¥{formatAmount(account.available_cash)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        ¥{formatAmount(account.initial_capital)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        <div className="flex justify-end gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 px-2 text-xs"
                            disabled={
                              account.source === "contest" || account.is_contest
                            }
                            title={
                              account.source === "contest" || account.is_contest
                                ? "比赛账户只在报名时注资，不支持追加本金"
                                : undefined
                            }
                            onClick={() => {
                              setError("");
                              setAction({ kind: "allocate", account });
                            }}
                          >
                            <ArrowDownToLine className="mr-1 size-3.5" />
                            追加
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="h-7 px-2 text-xs"
                            disabled={
                              account.source === "contest" ||
                              account.is_contest ||
                              account.available_cash <= 0
                            }
                            onClick={() => {
                              setError("");
                              setAction({ kind: "withdraw", account });
                            }}
                          >
                            <ArrowUpFromLine className="mr-1 size-3.5" />
                            转出
                          </Button>
                          <AccountLifecycleActions account={account} compact />
                        </div>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">资金流水</CardTitle>
        </CardHeader>
        <CardContent>
          <div className="-mx-4 -mb-4">
            {transfersQuery.isLoading ? (
              <div className="p-4">
                <Skeleton className="h-24 w-full" />
              </div>
            ) : transfersQuery.isError ? (
              <ErrorState
                message={`读不到资金流水：${(transfersQuery.error as Error).message}`}
                onRetry={() => void transfersQuery.refetch()}
              />
            ) : (transfersQuery.data?.items.length ?? 0) === 0 ? (
              <EmptyState message="还没有流水" />
            ) : (
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>时间</TableHead>
                    <TableHead>类型</TableHead>
                    <TableHead className="text-right tabular-nums">
                      金额
                    </TableHead>
                    <TableHead className="text-right tabular-nums">
                      池余额
                    </TableHead>
                    <TableHead className="text-right tabular-nums">
                      账户
                    </TableHead>
                    <TableHead>备注</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {(transfersQuery.data?.items ?? []).map((item) => (
                    <TableRow key={item.transfer_id}>
                      <TableCell className="whitespace-nowrap text-xs text-muted-foreground">
                        {formatBeijingTime(item.created_at, { date: true })}
                      </TableCell>
                      <TableCell className="text-sm">
                        {TRANSFER_LABEL[item.kind] ?? item.kind}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        ¥{formatAmount(item.amount)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        ¥{formatAmount(item.pool_balance_after)}
                      </TableCell>
                      <TableCell className="text-right tabular-nums text-xs text-muted-foreground">
                        {item.account_id != null ? `#${item.account_id}` : "—"}
                      </TableCell>
                      <TableCell className="max-w-48 truncate text-xs text-muted-foreground">
                        {item.note || "—"}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            )}
          </div>
        </CardContent>
      </Card>

      <Dialog
        open={createOpen}
        onOpenChange={(open) => {
          setCreateOpen(open);
          if (!open) resetCreate();
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>新建账户</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1.5">
              <Label htmlFor="account-name">账户名</Label>
              <Input
                id="account-name"
                value={createName}
                maxLength={32}
                placeholder="留空自动命名"
                onChange={(event) => setCreateName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="account-amount">分配本金</Label>
              <Input
                id="account-amount"
                type="number"
                min={0}
                max={createMax}
                value={createAmount}
                onChange={(event) => setCreateAmount(event.target.value)}
              />
              <p className="text-[11px] text-muted-foreground">
                可分配 ¥{formatAmount(createMax)}
              </p>
            </div>
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button
              onClick={submitCreate}
              disabled={createInvalid || openAccount.isPending}
            >
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={action !== null}
        onOpenChange={(open) => {
          if (!open) resetAction();
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {action?.kind === "withdraw" ? "转出本金" : "追加本金"}
            </DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="flex items-center justify-between text-sm">
              <span className="text-muted-foreground">
                {action?.account.name}
              </span>
              <span className="tabular-nums">
                可{action?.kind === "withdraw" ? "转出" : "分配"} ¥
                {formatAmount(actionMax)}
              </span>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="action-amount">金额</Label>
              <Input
                id="action-amount"
                type="number"
                min={0}
                max={actionMax}
                value={actionAmount}
                onChange={(event) => setActionAmount(event.target.value)}
              />
            </div>
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={resetAction}>
              取消
            </Button>
            <Button
              onClick={submitAction}
              disabled={
                actionInvalid || allocate.isPending || withdraw.isPending
              }
            >
              确认
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
