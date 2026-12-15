import { StockSearchInput } from "@/components/market/stock-search-input";
import { useEffect, useId, useMemo, useState } from "react";
import { Info } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from "@/components/ui/tooltip";
import { useMarketSession } from "@/lib/market-index-api";
import { useAccount, usePlaceOrder } from "@/lib/trading-queries";
import type { TradeScope } from "@/lib/account-scope";
import type { OrderSide } from "@/lib/types";
import { auctionPhaseOf, type AuctionPhase } from "@/lib/time";
import { cn } from "@/lib/utils";
import { orderSubmitReason } from "./order-submit-reason";

interface OrderPanelProps {
  /** 从持仓表点「卖出」时带入的预填值。 */
  preset: { code: string; price: string; qty: number } | null;
  /**
   * 下单作用域（账户 + 该账户绑定的 agent）。
   * 下单是 agent 通道：后端按 `X-Arena-Agent` 校验账户归属，作用域为 null 就提交不了。
   */
  scope: TradeScope | null;
}

/** 数量输入旁的说明图标。 */
function HintIcon({ label, content }: { label: string; content: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          aria-label={label}
          className="size-4 shrink-0 text-muted-foreground hover:bg-transparent"
        >
          <Info className="size-3" />
        </Button>
      </TooltipTrigger>
      <TooltipContent>{content}</TooltipContent>
    </Tooltip>
  );
}

/** 开盘集合竞价窗口口径：与后端 `order_window` / MCP 竞价说明同一口径。 */
const AUCTION_HINT: Record<AuctionPhase, string> = {
  open: "集合竞价 09:15–09:20：可挂可撤，09:25 按开盘价一次性撮合",
  locked: "集合竞价撤单锁 09:20–09:25：可挂不可撤，09:25 按开盘价一次性撮合",
  settled: "开盘价已定（09:25）；现在可挂可撤，09:30 起参与连续竞价",
};

/** 下单面板：限价单（限价是拦截线，不是成交价）。 */
export function OrderPanel({ preset, scope }: OrderPanelProps) {
  const account = useAccount(scope);
  const place = usePlaceOrder(scope);
  const session = useMarketSession();
  const [now, setNow] = useState(() => new Date());
  const [side, setSide] = useState<OrderSide>("buy");
  const [code, setCode] = useState("");
  const [price, setPrice] = useState("");
  const [qty, setQty] = useState("");
  const [message, setMessage] = useState<string | null>(null);
  const priceId = useId();
  const qtyId = useId();
  const scopeHintId = useId();
  const reasonId = useId();

  // 竞价子时段按墙钟推进；15s 一次，跨 09:20 / 09:25 / 09:30 边界后提示能及时切换。
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), 15_000);
    return () => window.clearInterval(timer);
  }, []);

  // 后端 order_window 只看墙钟，节假日由交易日历闸门拒单；这里同样不提示竞价窗口。
  const auction =
    session.data?.fact?.is_trading_day === false ? null : auctionPhaseOf(now);

  useEffect(() => {
    if (!preset) return;
    setSide("sell");
    setCode(preset.code);
    setPrice(preset.price);
    setQty(String(preset.qty));
    setMessage(null);
  }, [preset]);

  const cash = account.data?.fact?.available_cash ?? null;
  const estimated = useMemo(() => {
    const p = Number(price);
    const q = Number(qty);
    if (!Number.isFinite(p) || !Number.isFinite(q) || p <= 0 || q <= 0) {
      return null;
    }
    return { amount: p * q, fee: Math.max(p * q * 0.00025, 5) };
  }, [price, qty]);

  const submitReason = orderSubmitReason({
    scope,
    code,
    price,
    qty,
    pending: place.isPending,
  });
  const canSubmit = scope !== null && submitReason === null;
  const submitDescribedBy =
    scope === null ? scopeHintId : submitReason ? reasonId : undefined;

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
    <TooltipProvider delayDuration={200}>
      <Card>
        <CardHeader>
          <CardTitle>下单</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          {auction ? (
            <p className="rounded-md bg-muted px-2.5 py-1.5 text-xs text-muted-foreground">
              {AUCTION_HINT[auction]}
            </p>
          ) : null}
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
              <StockSearchInput value={code} onChange={setCode} label="搜索下单股票" />
            </div>
            <div className="space-y-1">
              <div className="flex items-center gap-0.5">
                <Label
                  htmlFor={priceId}
                  className="text-xs font-normal text-muted-foreground"
                >
                  限价
                </Label>
                <HintIcon label="限价说明" content="限价拦截，按盘口成交" />
              </div>
              <Input
                id={priceId}
                value={price}
                inputMode="decimal"
                placeholder="10.00"
                onChange={(event) => setPrice(event.target.value)}
              />
            </div>
            <div className="space-y-1">
              <div className="flex items-center gap-0.5">
                <Label
                  htmlFor={qtyId}
                  className="text-xs font-normal text-muted-foreground"
                >
                  数量（股）
                </Label>
                <HintIcon label="数量说明" content="100 股起，科创 200" />
              </div>
              <Input
                id={qtyId}
                value={qty}
                inputMode="numeric"
                placeholder="100"
                onChange={(event) => setQty(event.target.value)}
              />
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-end gap-2 text-xs text-muted-foreground">
            {scope === null ? (
              <span id={scopeHintId}>这个账户还没绑定 agent，不能下单</span>
            ) : side === "buy" ? (
              <span>
                可用 {cash ?? "-"} 元
                {estimated
                  ? ` · 预计金额 ${estimated.amount.toFixed(2)}（费用约 ${estimated.fee.toFixed(2)}）`
                  : ""}
              </span>
            ) : (
              <span className="flex items-center gap-0.5">
                可卖
                <HintIcon label="可卖说明" content="T+1，今日买入明日可卖" />
              </span>
            )}
          </div>

          <Button
            className="w-full"
            disabled={!canSubmit}
            aria-describedby={submitDescribedBy}
            onClick={submit}
          >
            {place.isPending ? "提交中…" : side === "buy" ? "买入" : "卖出"}
          </Button>

          {submitReason ? (
            <p id={reasonId} className="text-xs text-muted-foreground">
              {submitReason}
            </p>
          ) : null}

          {message ? (
            <p
              role={place.isError ? "alert" : "status"}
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
    </TooltipProvider>
  );
}
