import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { toast } from "sonner";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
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
import { SearchInput } from "@/components/ui/search-input";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  grantAdminCapital,
  listAdminCapital,
  type AdminCapitalRow,
} from "@/lib/admin-api";
import { formatAmount } from "@/lib/format";

/** 管理员发放的默认备注：后端要求 note 非空，直接给默认值省一次输入。 */
const DEFAULT_NOTE = "管理员发放";

export function AdminCapitalPage() {
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");
  const [grantTarget, setGrantTarget] = useState<AdminCapitalRow | null>(null);
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState(DEFAULT_NOTE);

  const capital = useQuery({
    queryKey: ["admin", "capital"],
    queryFn: () => listAdminCapital(),
  });

  const items = useMemo(() => {
    const key = keyword.trim().toLowerCase();
    const rows = capital.data?.items ?? [];
    if (!key) return rows;
    return rows.filter((row) =>
      [row.display_name, row.principal_id].some((value) =>
        value.toLowerCase().includes(key)
      )
    );
  }, [capital.data, keyword]);

  const grant = useMutation({
    mutationFn: () =>
      grantAdminCapital({
        principal_id: grantTarget!.principal_id,
        amount: Number(amount),
        note: note.trim(),
      }),
    onSuccess: (result) => {
      toast.success(`已发放，可用本金 ¥${formatAmount(result.available_capital)}`);
      setGrantTarget(null);
      setAmount("");
      setNote(DEFAULT_NOTE);
      void queryClient.invalidateQueries({ queryKey: ["admin", "capital"] });
    },
  });

  const amountValue = Number(amount);
  const canSubmit =
    grantTarget !== null &&
    Number.isFinite(amountValue) &&
    amountValue > 0 &&
    note.trim().length > 0 &&
    !grant.isPending;

  return (
    <div className="space-y-4">
      <PageHeader title="本金池" />
      <div className="flex flex-wrap items-center justify-between gap-2">
        <SearchInput
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
          placeholder="搜索用户 / principal id"
          aria-label="搜索本金池"
        />
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">
            本金池{" "}
            <span className="ml-1 font-normal text-muted-foreground">
              {items.length}
            </span>
          </CardTitle>
        </CardHeader>
        <CardContent>
          <div className="-mx-4 -mb-4">
            {capital.isLoading ? (
              <TableSkeleton rows={6} />
            ) : capital.isError ? (
              <ErrorState
                message={capital.error.message}
                onRetry={() => void capital.refetch()}
              />
            ) : items.length === 0 ? (
              <EmptyState message="没有符合条件的本金池" />
            ) : (
              <Table mobileLayout="cards">
                <TableHeader>
                  <TableRow>
                    <TableHead>用户</TableHead>
                    <TableHead className="text-right">总本金</TableHead>
                    <TableHead className="text-right">池中可用</TableHead>
                    <TableHead className="text-right">已分配到账户</TableHead>
                    <TableHead className="text-right">活跃账户</TableHead>
                    <TableHead className="text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {items.map((row) => (
                    <TableRow key={row.principal_id}>
                      <TableCell label="用户">
                        <div className="flex flex-col">
                          <span className="truncate">
                            {row.display_name || `#${row.principal_id.slice(0, 8)}`}
                          </span>
                          <span className="font-mono text-[11px] text-muted-foreground">
                            #{row.principal_id}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell label="总本金" className="text-right tabular-nums">
                        ¥{formatAmount(row.total_capital)}
                      </TableCell>
                      <TableCell label="池中可用" className="text-right tabular-nums">
                        ¥{formatAmount(row.available_capital)}
                      </TableCell>
                      <TableCell
                        label="已分配到账户"
                        className="text-right tabular-nums text-muted-foreground"
                      >
                        ¥{formatAmount(row.allocated_capital)}
                      </TableCell>
                      <TableCell label="活跃账户" className="text-right tabular-nums">
                        {row.active_accounts}
                      </TableCell>
                      <TableCell className="text-right">
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => {
                            grant.reset();
                            setGrantTarget(row);
                          }}
                        >
                          <Plus />
                          发放
                        </Button>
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
        open={grantTarget !== null}
        onOpenChange={(open) => {
          if (!open) setGrantTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>发放本金</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="flex items-baseline justify-between text-sm">
              <span className="text-muted-foreground">收款本金池</span>
              <span className="truncate">
                {grantTarget?.display_name || `#${grantTarget?.principal_id}`}
              </span>
            </div>
            <div className="flex items-baseline justify-between text-sm">
              <span className="text-muted-foreground">当前可用</span>
              <span className="tabular-nums">
                ¥{formatAmount(grantTarget?.available_capital)}
              </span>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="grant-amount">金额（元）</Label>
              <Input
                id="grant-amount"
                type="number"
                min={0.01}
                step="0.01"
                value={amount}
                placeholder="100000"
                onChange={(event) => setAmount(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="grant-note">备注</Label>
              <Input
                id="grant-note"
                value={note}
                maxLength={200}
                onChange={(event) => setNote(event.target.value)}
              />
            </div>
            {grant.isError ? (
              <p className="text-xs text-destructive">
                {(grant.error as Error).message}
              </p>
            ) : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setGrantTarget(null)}>
              取消
            </Button>
            <Button disabled={!canSubmit} onClick={() => grant.mutate()}>
              {grant.isPending ? "发放中…" : "发放"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
