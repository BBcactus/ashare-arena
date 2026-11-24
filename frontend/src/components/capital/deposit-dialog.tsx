import { useRef, useState } from "react";
import { Plus } from "lucide-react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useCapitalPool, useDepositCapital } from "@/lib/capital-queries";
import { formatAmount } from "@/lib/format";

/** 幂等键：弹窗打开时生成一次，重试沿用；关掉再开才是新的一笔。 */
function newRequestId(): string {
  return (
    globalThis.crypto?.randomUUID?.() ??
    `deposit-${Date.now()}-${Math.random().toString(16).slice(2)}`
  );
}

type DepositButtonProps = {
  variant?: React.ComponentProps<typeof Button>["variant"];
  size?: React.ComponentProps<typeof Button>["size"];
  className?: string;
};

/**
 * 本金池「加钱」入口（item 153）：模拟入账，只进池，不自动分配到账户。
 * 单个组件同时给 `/me` 概览卡与 `/capital` 页用，弹窗与幂等键只有一份实现。
 */
export function DepositButton({
  variant = "outline",
  size = "sm",
  className,
}: DepositButtonProps) {
  const poolQuery = useCapitalPool();
  const deposit = useDepositCapital();
  const [open, setOpen] = useState(false);
  const [amount, setAmount] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const requestId = useRef(newRequestId());

  const limits = poolQuery.data?.deposit_limits;
  const maxAmount = Math.min(
    limits?.max_per_request ?? 0,
    limits?.daily_remaining ?? 0,
  );
  const value = Number(amount);
  const invalid =
    !Number.isFinite(value) || value <= 0 || value > maxAmount || maxAmount <= 0;

  function changeOpen(next: boolean) {
    setOpen(next);
    if (!next) {
      setAmount("");
      setNote("");
      setError("");
      // 下一笔是新操作：换幂等键，否则会和刚成功那笔撞成 duplicate
      requestId.current = newRequestId();
    }
  }

  async function submit() {
    setError("");
    try {
      const result = await deposit.mutateAsync({
        amount,
        note: note.trim(),
        requestId: requestId.current,
      });
      if (result.duplicate) {
        toast.info("这笔已入账，没有重复加钱", {
          description: `池中可用 ¥${formatAmount(result.available_capital)}`,
        });
      } else {
        toast.success(`已入账 ¥${formatAmount(result.amount)}`, {
          description: `池中可用 ¥${formatAmount(result.available_capital)}`,
        });
      }
      changeOpen(false);
    } catch (exc) {
      setError((exc as Error).message);
    }
  }

  return (
    <>
      <Button
        variant={variant}
        size={size}
        className={className}
        onClick={() => changeOpen(true)}
      >
        <Plus className="mr-1 size-3.5" />
        加钱
      </Button>
      <Dialog open={open} onOpenChange={changeOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>模拟入账</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="flex items-center justify-between text-sm">
              <span className="text-muted-foreground">池中可用</span>
              <span className="tabular-nums">
                ¥{formatAmount(poolQuery.data?.available_capital ?? 0)}
              </span>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="deposit-amount">金额</Label>
              <Input
                id="deposit-amount"
                type="number"
                min={0}
                max={maxAmount > 0 ? maxAmount : undefined}
                value={amount}
                autoFocus
                placeholder="0.00"
                onChange={(event) => setAmount(event.target.value)}
              />
              <p className="text-[11px] text-muted-foreground">
                {limits
                  ? `单次上限 ¥${formatAmount(limits.max_per_request)} · 今日还可 ¥${formatAmount(limits.daily_remaining)}`
                  : "额度加载中"}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="deposit-note">备注</Label>
              <Input
                id="deposit-note"
                value={note}
                maxLength={64}
                placeholder="可留空"
                onChange={(event) => setNote(event.target.value)}
              />
            </div>
            <p className="text-[11px] text-muted-foreground">
              模拟盘额度，不涉及真实资金；入账只进本金池，分配到账户要另外操作。
            </p>
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => changeOpen(false)}>
              取消
            </Button>
            <Button onClick={submit} disabled={invalid || deposit.isPending}>
              确认入账
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
