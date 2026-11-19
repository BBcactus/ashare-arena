import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { useAccount, usePlaceOrder } from "@/lib/trading-queries";
import type { OrderSide } from "@/lib/types";
import { cn } from "@/lib/utils";

interface OrderPanelProps {
  /** 从持仓表点「卖出」时带入的预填值。 */
  preset: { code: string; price: string; qty: number } | null;
}

const LOT_HINT: Record<string, string> = {
  "6": "主板 100 股起",
  "0": "深市 100 股起",
  "3": "创业板 100 股起",
  "688": "科创板 200 股起（之后 1 股递增）",
};

function hintFor(code: string): string {
  if (code.startsWith("688")) return LOT_HINT["688"];
  if (code.startsWith("8") || code.startsWith("4") || code.startsWith("920")) {
    return "北交所 100 股起（之后 1 股递增）";
  }
  return LOT_HINT["3"];
}

/** 下单面板：限价单（限价是拦截线，不是成交价）。 */
export function OrderPanel({ preset }: OrderPanelProps) {
  const account = useAccount();
  const place = usePlaceOrder();
  const [side, setSide] = useState<OrderSide>("buy");
  const [code, setCode] = useState("");
  const [price, setPrice] = useState("");
  const [qty, setQty] = useState("");
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!preset) return;
    setSide("sell");
    setCode(preset.code);
    setPrice(preset.price);
    setQty(String(preset.qty));
    setMessage(null);
  }, [preset]);

  const availableCash = account.data?.fact?.available_cash ?? null;
  const estimated = useMemo(() => {
    const p = Number(price);
    const q = Number(qty);
    if (!Number.isFinite(p) || !Number.isFinite(q) || p <= 0 || q <= 0) {
      return null;
    }
    return { amount: p * q, fee: Math.max(p * q * 0.00025, 5) };
  }, [price, qty]);

  const canSubmit =
    code.trim().length >= 6 &&
    Number(price) > 0 &&
    Number.isInteger(Number(qty)) &&
    Number(qty) > 0 &&
    !place.isPending;

  const submit = () => {
    setMessage(null);
    place.mutate(
      {
        code: code.trim(),
        side,
        price: Number(price).toFixed(2),
        qty: Number(qty),
      },
      {
        onSuccess: (result) => {
          const fact = result.fact;
          setMessage(
            fact
              ? `${side === "buy" ? "买入" : "卖出"}委托已受理：${fact.code} ${
                  fact.qty
                } 股 @${fact.price}（预估费用 ${fact.est_fee}）`
              : "委托已受理"
          );
          setQty("");
        },
        onError: (error) => setMessage(`下单失败：${(error as Error).message}`),
      }
    );
  };

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle>下单</CardTitle>
        <CardDescription>
          限价是拦截线，成交价取盘口逐档加权；买入资金按限价冻结
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 gap-2">
          <Button
            variant={side === "buy" ? "default" : "outline"}
            onClick={() => setSide("buy")}
          >
            买入
          </Button>
          <Button
            variant={side === "sell" ? "destructive" : "outline"}
            onClick={() => setSide("sell")}
          >
            卖出
          </Button>
        </div>

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">代码</p>
            <Input
              value={code}
              inputMode="numeric"
              maxLength={6}
              placeholder="600000"
              onChange={(event) => setCode(event.target.value)}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">限价</p>
            <Input
              value={price}
              inputMode="decimal"
              placeholder="10.00"
              onChange={(event) => setPrice(event.target.value)}
            />
          </div>
          <div className="space-y-1">
            <p className="text-xs text-muted-foreground">数量（股）</p>
            <Input
              value={qty}
              inputMode="numeric"
              placeholder="100"
              onChange={(event) => setQty(event.target.value)}
            />
          </div>
        </div>

        <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
          <span>{hintFor(code.trim())}</span>
          {side === "buy" ? (
            <span>
              可用 {availableCash ?? "-"} 元
              {estimated
                ? ` · 预计金额 ${estimated.amount.toFixed(2)}（费用约 ${estimated.fee.toFixed(2)}）`
                : ""}
            </span>
          ) : (
            <span>卖出仅可卖数量（T+1：当日买入次日可卖）</span>
          )}
        </div>

        <Button className="w-full" disabled={!canSubmit} onClick={submit}>
          {place.isPending ? "提交中…" : side === "buy" ? "买入" : "卖出"}
        </Button>

        {message ? (
          <p
            className={cn(
              "text-xs",
              place.isError ? "text-destructive" : "text-muted-foreground"
            )}
          >
            {message}
          </p>
        ) : null}
        {place.data?.gap ? (
          <p className="text-xs text-muted-foreground">
            数据缺口：{place.data.gap}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
