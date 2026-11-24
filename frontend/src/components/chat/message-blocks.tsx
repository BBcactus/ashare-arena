/**
 * agent 消息里的结构化块（`meta.blocks` / turn 事件流 `block`）。
 *
 * 消息正文永远是纯文本兜底，块只是「额外展示」：thinking 折叠在前，
 * trade / quote 卡片跟在正文后。区块一律用 shadcn Card + Badge + Button，
 * 涨跌颜色只走 `text-up` / `text-down`。
 */
import { useEffect, useState } from "react";
import { Brain, ChevronDown, ChevronRight } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import type {
  MessageBlock,
  QuoteBlock as QuoteBlockData,
  TradeBlock as TradeBlockData,
} from "@/lib/agent-types";
import { changeClass, formatRatioPct, toNumber } from "@/lib/format";
import { DATA_SOURCE_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { cn } from "@/lib/utils";

/*
 * 块里的数值单位（与 listener `runner.py:603-619` 落库的 payload 对齐，逐字段区分）：
 * - `price` / `prev_close` / `limit_up` / `limit_down` / `avg_fill_price`：元，两位小数；
 * - `change_pct`：**ratio**（0.0999 = +9.99%），展示必须走 `formatRatioPct`；
 * - `qty` / `filled_qty`：股；
 * - `as_of`：ISO 时刻（可能是 `Z` 也可能是 `+08:00`），按北京时间渲染。
 */

function fmtPrice(value: unknown): string {
  const num = toNumber(value as string | number | null | undefined);
  return num === null ? "--" : num.toFixed(2);
}

function fmtQty(value: unknown): string {
  const num = toNumber(value as string | number | null | undefined);
  return num === null ? "--" : String(Math.round(num));
}


/** 思考块：默认收起（流式中自动展开），只给「看过一眼」的入口。 */
export function ThinkingBlock({
  text,
  streaming = false,
}: {
  text: string;
  streaming?: boolean;
}) {
  const [open, setOpen] = useState(streaming);

  useEffect(() => {
    if (streaming) setOpen(true);
  }, [streaming]);

  if (!text.trim()) return null;
  return (
    <div className="rounded-lg border border-dashed bg-muted/30">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-7 w-full justify-start gap-1.5 px-2 text-[11px] font-normal text-muted-foreground"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
      >
        {open ? (
          <ChevronDown className="size-3" />
        ) : (
          <ChevronRight className="size-3" />
        )}
        <Brain className="size-3" />
        <span>思考过程</span>
        <span className="text-[10px]">· {text.length} 字</span>
      </Button>
      {open ? (
        <div className="max-h-64 overflow-y-auto border-t px-2.5 py-2 text-xs leading-relaxed whitespace-pre-wrap text-muted-foreground">
          {text}
        </div>
      ) : null}
    </div>
  );
}

const SIDE_LABEL: Record<string, string> = {
  buy: "买入",
  sell: "卖出",
};

const STATUS_LABEL: Record<string, string> = {
  pending: "待撮合",
  submitted: "已委托",
  partial: "部分成交",
  partially_filled: "部分成交",
  filled: "已成交",
  cancelled: "已撤单",
  canceled: "已撤单",
  expired: "已过期",
  rejected: "已拒绝",
};

/** 委托卡：agent 一次 `order_place` / `order_cancel` 的结果（入队≠成交）。 */
export function TradeBlock({ block }: { block: TradeBlockData }) {
  const side = String(block.side || "").toLowerCase();
  const sideLabel = SIDE_LABEL[side] ?? block.side ?? "委托";
  const status = String(block.status || "").toLowerCase();
  const statusLabel = STATUS_LABEL[status] ?? block.status ?? "";
  const sideClass =
    side === "buy" ? "text-up" : side === "sell" ? "text-down" : "";
  const filledQty = toNumber(block.filled_qty) ?? 0;
  const qty = toNumber(block.qty) ?? 0;
  const avgPrice = toNumber(block.avg_fill_price);

  return (
    <Card className="gap-0 border-l-2 py-0 shadow-none" data-block="trade">
      <CardContent className="space-y-1.5 px-2.5 py-2 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={cn("font-semibold", sideClass)}>{sideLabel}</span>
          <span className="font-medium">{block.code}</span>
          {block.name ? (
            <span className="text-muted-foreground">{block.name}</span>
          ) : null}
          <Badge variant="secondary" className="ml-auto h-5 px-1.5 text-[10px]">
            {statusLabel}
          </Badge>
        </div>
        <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-muted-foreground sm:grid-cols-4">
          <span>
            委托价 <span className="text-foreground">{fmtPrice(block.price)}</span>
          </span>
          <span>
            数量 <span className="text-foreground">{fmtQty(qty)}</span>
          </span>
          <span>
            成交{" "}
            <span className="text-foreground">
              {fmtQty(filledQty)}
            </span>
          </span>
          <span>
            均价 <span className="text-foreground">{fmtPrice(avgPrice)}</span>
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-muted-foreground">
          {block.order_id ? <span>#{block.order_id}</span> : null}
          {block.reason ? <span className="truncate">· {block.reason}</span> : null}
          {block.as_of ? (
            <span className="ml-auto">{formatBeijingTime(block.as_of)}</span>
          ) : null}
        </div>
      </CardContent>
    </Card>
  );
}

/** 行情卡：agent 一次 `quote_get` 的结果（双时间戳口径，展示 as_of）。 */
export function QuoteBlock({ block }: { block: QuoteBlockData }) {
  return (
    <Card className="gap-0 border-l-2 py-0 shadow-none" data-block="quote">
      <CardContent className="space-y-1.5 px-2.5 py-2 text-xs">
        <div className="flex flex-wrap items-baseline gap-1.5">
          <span className="font-medium">{block.code}</span>
          {block.name ? (
            <span className="text-muted-foreground">{block.name}</span>
          ) : null}
          <span
            className={cn(
              "ml-auto text-base font-semibold",
              changeClass(block.change_pct)
            )}
          >
            {fmtPrice(block.price)}
          </span>
          <span className={cn("font-medium", changeClass(block.change_pct))}>
            {formatRatioPct(block.change_pct)}
          </span>
        </div>
        <div className="grid grid-cols-3 gap-x-3 text-[10px] text-muted-foreground">
          <span>昨收 {fmtPrice(block.prev_close)}</span>
          {block.limit_up == null || block.limit_down == null ? (
            <span className="col-span-2">无涨跌幅</span>
          ) : (
            <>
              <span className="text-up">涨停 {fmtPrice(block.limit_up)}</span>
              <span className="text-down">跌停 {fmtPrice(block.limit_down)}</span>
            </>
          )}
        </div>
        <div className="flex items-center gap-2 text-[10px] text-muted-foreground">
          {block.source ? (
            <span>{labelOf(DATA_SOURCE_LABEL, block.source)}</span>
          ) : null}
          {block.as_of ? (
            <span className="ml-auto">{formatBeijingTime(block.as_of)}</span>
          ) : null}
        </div>
      </CardContent>
    </Card>
  );
}

/** 把块分成「思考（取最后一份）」与「卡片（保持顺序）」两段。 */
export function splitBlocks(blocks: MessageBlock[]): {
  thinking: string;
  cards: Array<TradeBlockData | QuoteBlockData>;
} {
  const thought = blocks.find((block) => block.type === "thinking");
  const cards = blocks.filter(
    (block): block is TradeBlockData | QuoteBlockData => block.type !== "thinking"
  );
  return {
    thinking: thought && thought.type === "thinking" ? thought.text : "",
    cards,
  };
}

/** 只渲染卡片（thinking 由调用方决定位置）。 */
export function BlockCards({
  blocks,
}: {
  blocks: Array<TradeBlockData | QuoteBlockData>;
}) {
  if (blocks.length === 0) return null;
  return (
    <div className="flex flex-col gap-1.5">
      {blocks.map((block, index) =>
        block.type === "trade" ? (
          <TradeBlock key={block.tool_use_id ?? `trade-${index}`} block={block} />
        ) : (
          <QuoteBlock key={block.tool_use_id ?? `quote-${index}`} block={block} />
        )
      )}
    </div>
  );
}

/** 一组消息块：thinking 在前，卡片在后；空列表不占位。 */
export function MessageBlocks({
  blocks,
  streaming = false,
}: {
  blocks: MessageBlock[];
  streaming?: boolean;
}) {
  const { thinking, cards } = splitBlocks(blocks);
  if (!thinking && cards.length === 0) return null;
  return (
    <div className="flex flex-col gap-1.5">
      {thinking ? <ThinkingBlock text={thinking} streaming={streaming} /> : null}
      <BlockCards blocks={cards} />
    </div>
  );
}