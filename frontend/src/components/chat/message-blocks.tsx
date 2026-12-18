import { Link } from "react-router";
/**
 * agent 消息里的结构化块（`meta.blocks` / turn 事件流 `block`）与新事件卡
 * （thinking / tool_call+tool_result / usage / 未知 kind）。
 *
 * 消息正文永远是纯文本兜底，块只是「额外展示」：thinking 折叠在前，
 * trade / quote / 工具卡跟在正文后。区块一律用 shadcn Card + Badge + Button，
 * 涨跌颜色只走 `text-up` / `text-down`。
 *
 * 折叠是默认态：thinking 一行「思考中… / 思考（N 字）」，工具卡一行「工具名 + 参数摘要」，
 * 展开才看全文——流式中不停重排会把正文顶得乱跳（`docs/chat-ui.md` §6）。
 */
import { useState } from "react";
import {
  AlertCircle,
  Brain,
  ChevronDown,
  ChevronRight,
  Gauge,
  Wrench,
} from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { useChatDisplay } from "@/components/chat/chat-display";
import type {
  MessageBlock,
  QuoteBlock as QuoteBlockData,
  TradeBlock as TradeBlockData,
} from "@/lib/agent-types";
import {
  formatTokenCount,
  hasUsage,
  summarizeToolCalls,
  thinkingSummary,
  toolCallSummary,
  toolInputText,
  unknownEventSummary,
} from "@/lib/turn-events";
import type {
  TurnToolCard,
  TurnUsage,
  UnknownTurnEvent,
} from "@/lib/turn-events";
import { changeClass, formatRatioPct, sideClass, toNumber } from "@/lib/format";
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
  return num === null ? "—" : num.toFixed(2);
}

function fmtQty(value: unknown): string {
  const num = toNumber(value as string | number | null | undefined);
  return num === null ? "—" : String(Math.round(num));
}

/**
 * 思考块：**默认折叠**成一行（流式中「思考中…」，结束后「思考（N 字）」），
 * 点开看全文。展开是用户主动动作——自动展开会让正文在流式中被反复顶下去。
 */
export function ThinkingBlock({
  text,
  streaming = false,
  redacted = false,
}: {
  text: string;
  streaming?: boolean;
  /** 服务端隐去了正文（只有长度）：没有可展开的内容 */
  redacted?: boolean;
}) {
  const [open, setOpen] = useState(false);
  // 显示开关关掉「思考过程」时整块不渲染——折叠态那一行也一起去掉
  const { showThinking } = useChatDisplay();

  if (!showThinking) return null;
  if (!text.trim() && !redacted) return null;
  const label = redacted ? "思考内容已隐藏" : thinkingSummary(text, streaming);
  return (
    <div className="rounded-lg border border-dashed bg-muted/30">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-7 w-full justify-start gap-1.5 px-2 text-[11px] font-normal text-muted-foreground"
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
        disabled={redacted}
      >
        {open ? (
          <ChevronDown className="size-3" />
        ) : (
          <ChevronRight className="size-3" />
        )}
        <Brain className="size-3" />
        <span>{label}</span>
      </Button>
      {open && !redacted ? (
        <div className="max-h-64 overflow-y-auto border-t px-2.5 py-2 text-xs leading-relaxed whitespace-pre-wrap text-muted-foreground">
          {text}
        </div>
      ) : null}
    </div>
  );
}

const TOOL_STATUS_LABEL: Record<TurnToolCard["status"], string> = {
  pending: "等待中",
  running: "运行中",
  ok: "完成",
  error: "失败",
};

function cardBlocks(
  blocks: MessageBlock[],
): Array<TradeBlockData | QuoteBlockData> {
  return blocks.filter(
    (block): block is TradeBlockData | QuoteBlockData =>
      block.type !== "thinking",
  );
}

/**
 * 工具卡：`tool_call` 建卡、`tool_result` 填结果（按 `call_id` 配对，见 `turn-events.ts`）。
 *
 * 折叠时一行：`[图标] 工具名 · 关键参数  —— 运行中/完成`；展开看入参、结果、
 * 结果里带的结构化卡片。结果未到时显示「运行中」，不留空白卡。
 */
export function ToolCallCard({ card }: { card: TurnToolCard }) {
  const [open, setOpen] = useState(false);
  const running = card.status === "pending" || card.status === "running";
  // 轮次已结束却仍没有结论：不转圈、不写成功，明确说「没回传」（见 closeOpenToolCards）
  const unreported = card.unreported && !running;
  const title = card.title || card.name || card.mcp?.tool || "工具调用";
  const summary = toolCallSummary(card.input);
  const inputText = toolInputText(card.input);
  const blocks = cardBlocks(card.blocks);

  return (
    <Card
      className="min-w-0 w-full max-w-full gap-0 border-l-2 py-0 shadow-none [overflow-wrap:anywhere]"
      data-block="tool"
    >
      <CardContent className="space-y-1 text-xs">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-6 w-full justify-start gap-1.5 px-1 text-[11px] font-normal"
          onClick={() => setOpen((value) => !value)}
          aria-expanded={open}
        >
          {open ? (
            <ChevronDown className="size-3 shrink-0" />
          ) : (
            <ChevronRight className="size-3 shrink-0" />
          )}
          <Wrench className="size-3 shrink-0" />
          <span className="max-w-[40%] shrink-0 truncate font-medium">
            {title}
          </span>
          {summary ? (
            <span className="min-w-0 truncate text-muted-foreground">
              {summary}
            </span>
          ) : null}
          <span
            className={cn(
              "ml-auto shrink-0 text-[10px]",
              unreported
                ? "text-muted-foreground"
                : card.status === "error"
                  ? "text-destructive"
                  : running
                    ? "text-emerald-600"
                    : "text-muted-foreground",
            )}
          >
            {unreported ? "未回传" : TOOL_STATUS_LABEL[card.status]}
          </span>
        </Button>
        {open ? (
          <div className="space-y-1.5 border-t px-1 pt-1.5">
            {card.mcp ? (
              <p className="text-[10px] text-muted-foreground">
                {card.mcp.server} · {card.mcp.tool}
              </p>
            ) : null}
            {inputText ? (
              <div>
                <p className="text-[10px] text-muted-foreground">入参</p>
                <pre className="max-h-48 max-w-full overflow-auto rounded-md bg-muted/60 p-2 text-[11px] whitespace-pre-wrap break-all">
                  {inputText}
                </pre>
              </div>
            ) : null}
            {unreported ? (
              <p className="text-[11px] text-muted-foreground">
                {card.content ?? "本轮结束时仍未收到这个工具调用的结果"}
              </p>
            ) : card.content ? (
              <div>
                <p className="text-[10px] text-muted-foreground">
                  结果{card.truncated ? "（已截断）" : ""}
                  {card.bytes != null
                    ? ` · ${formatTokenCount(card.bytes)} 字节`
                    : ""}
                </p>
                <pre className="max-h-64 max-w-full overflow-auto rounded-md bg-muted/60 p-2 text-[11px] whitespace-pre-wrap break-all">
                  {card.content}
                </pre>
              </div>
            ) : running ? (
              <p className="text-[11px] text-muted-foreground">运行中…</p>
            ) : (
              <p className="text-[11px] text-muted-foreground">无输出</p>
            )}
            {blocks.length ? <BlockCards blocks={blocks} /> : null}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

/**
 * 同一轮的工具调用默认合并成一组：组头只留「N 个工具调用 · 名字×次数 …」，
 * 点开才铺开逐张卡。十几个工具卡平铺会把正文挤没；正在跑的工具名一定露在组头，
 * 折叠不会让人看不见它还在转。
 */
export function ToolCallGroup({ tools }: { tools: TurnToolCard[] }) {
  const [open, setOpen] = useState(false);
  const group = summarizeToolCalls(tools);

  return (
    <Card
      className="min-w-0 w-full max-w-full gap-0 border-l-2 py-0 shadow-none [overflow-wrap:anywhere]"
      data-block="tool-group"
    >
      <CardContent className="space-y-1 text-xs">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="h-6 w-full justify-start gap-1.5 px-1 text-[11px] font-normal"
          onClick={() => setOpen((value) => !value)}
          aria-expanded={open}
        >
          {open ? (
            <ChevronDown className="size-3 shrink-0" />
          ) : (
            <ChevronRight className="size-3 shrink-0" />
          )}
          <Wrench className="size-3 shrink-0" />
          <span className="shrink-0 font-medium">{group.count} 个工具调用</span>
          {group.names ? (
            <span className="min-w-0 truncate text-muted-foreground">
              · {group.names}
            </span>
          ) : null}
          <span
            className={cn(
              "ml-auto shrink-0 text-[10px]",
              group.status === "running"
                ? "text-emerald-600"
                : group.status === "error"
                  ? "text-destructive"
                  : "text-muted-foreground",
            )}
          >
            {group.runningTool
              ? `${TOOL_STATUS_LABEL[group.status]} · ${group.runningTool}`
              : TOOL_STATUS_LABEL[group.status]}
          </span>
        </Button>
        {open ? (
          <div className="space-y-1.5 border-t px-1 pt-1.5">
            {tools.map((card) => (
              <ToolCallCard key={card.callId} card={card} />
            ))}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

/**
 * 一组工具卡：按到达顺序（同一轮的调用是有序的）。
 * 单个工具沿用原来的卡片；两个以上合并成组（见 `ToolCallGroup`）。
 */
export function ToolCards({ tools }: { tools: TurnToolCard[] }) {
  const { showTools } = useChatDisplay();
  if (!showTools || tools.length === 0) return null;
  if (tools.length === 1) return <ToolCallCard card={tools[0]} />;
  return <ToolCallGroup tools={tools} />;
}

/** 用量小字：输入/输出 token、缓存、上下文额度、花费。不占版面，只给一眼。 */
export function UsageLine({ usage }: { usage: TurnUsage | null }) {
  const { showTokens } = useChatDisplay();
  if (!showTokens || !hasUsage(usage)) return null;
  const parts: string[] = [];
  if (usage.inputTokens != null) {
    parts.push(`输入 ${formatTokenCount(usage.inputTokens)}`);
  }
  if (usage.outputTokens != null) {
    parts.push(`输出 ${formatTokenCount(usage.outputTokens)}`);
  }
  if (usage.cacheReadTokens) {
    parts.push(`缓存读 ${formatTokenCount(usage.cacheReadTokens)}`);
  }
  if (usage.cacheWriteTokens) {
    parts.push(`缓存写 ${formatTokenCount(usage.cacheWriteTokens)}`);
  }
  if (usage.quotaSize != null) {
    parts.push(
      `上下文 ${formatTokenCount(usage.quotaUsed)} / ${formatTokenCount(usage.quotaSize)}`,
    );
  }
  if (usage.costUsd != null) parts.push(`$${usage.costUsd.toFixed(4)}`);

  return (
    <p
      className="flex flex-wrap items-center gap-x-1.5 text-[10px] tabular-nums text-muted-foreground"
      data-block="usage"
      title={usage.model ?? undefined}
    >
      <Gauge className="size-3 shrink-0" />
      {parts.join(" · ")}
      {!usage.measured ? <span>· 未测量</span> : null}
    </p>
  );
}

/** 认不出的 kind：一行原始摘要 + 展开看原文（协议演进时不能白屏）。 */
export function UnknownEventRow({ event }: { event: UnknownTurnEvent }) {
  const [open, setOpen] = useState(false);
  const summary = unknownEventSummary(event.payload);
  const raw = JSON.stringify(event.payload, null, 2) ?? "";

  return (
    <div className="min-w-0 max-w-full" data-block="unknown">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-6 max-w-full justify-start gap-1 px-1.5 text-[11px] font-normal text-muted-foreground"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        {open ? (
          <ChevronDown className="size-3 shrink-0" />
        ) : (
          <ChevronRight className="size-3 shrink-0" />
        )}
        <AlertCircle className="size-3 shrink-0" />
        <span className="shrink-0">{event.kind}</span>
        {summary ? <span className="truncate">{summary}</span> : null}
      </Button>
      {open ? (
        <pre className="mt-1 max-h-32 max-w-full overflow-auto rounded-md bg-muted/60 p-2 text-[11px] whitespace-pre-wrap break-all">
          {raw}
        </pre>
      ) : null}
    </div>
  );
}

/** 一组未知事件（保持到达顺序）。 */
export function UnknownEventRows({ events }: { events: UnknownTurnEvent[] }) {
  if (events.length === 0) return null;
  return (
    <div className="flex flex-col gap-0.5">
      {events.map((event) => (
        <UnknownEventRow
          key={`${event.sequence ?? event.kind}-${event.kind}`}
          event={event}
        />
      ))}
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
  const sideTone = sideClass(side);
  const filledQty = toNumber(block.filled_qty) ?? 0;
  const qty = toNumber(block.qty) ?? 0;
  const avgPrice = toNumber(block.avg_fill_price);

  return (
    <Card
      className="min-w-0 w-full max-w-full gap-0 border-l-2 py-0 shadow-none [overflow-wrap:anywhere]"
      data-block="trade"
    >
      <CardContent className="space-y-1.5 text-xs">
        <div className="flex flex-wrap items-center gap-1.5">
          <span className={cn("font-semibold", sideTone)}>{sideLabel}</span>
          <Link
            to={`/market/stock/${block.code}`}
            className="font-medium hover:underline"
          >
            {block.code} {block.name}
          </Link>

          <Badge variant="secondary" className="ml-auto h-5 px-1.5 text-[10px]">
            {statusLabel}
          </Badge>
        </div>
        <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-muted-foreground">
          <span>
            委托价{" "}
            <span className="text-foreground">{fmtPrice(block.price)}</span>
          </span>
          <span>
            数量 <span className="text-foreground">{fmtQty(qty)}</span>
          </span>
          <span>
            成交 <span className="text-foreground">{fmtQty(filledQty)}</span>
          </span>
          <span>
            均价 <span className="text-foreground">{fmtPrice(avgPrice)}</span>
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-muted-foreground">
          {block.order_id ? <span>#{block.order_id}</span> : null}
          {block.reason ? (
            <span className="min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere]">
              · {block.reason}
            </span>
          ) : null}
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
    <Card
      className="min-w-0 w-full max-w-full gap-0 border-l-2 py-0 shadow-none [overflow-wrap:anywhere]"
      data-block="quote"
    >
      <CardContent className="space-y-1.5 text-xs">
        <div className="flex flex-wrap items-baseline gap-1.5">
          <Link
            to={`/market/stock/${block.code}`}
            className="font-medium hover:underline"
          >
            {block.code} {block.name}
          </Link>

          <span
            className={cn(
              "ml-auto text-base font-semibold",
              changeClass(block.change_pct),
            )}
          >
            {fmtPrice(block.price)}
          </span>
          <span className={cn("font-medium", changeClass(block.change_pct))}>
            {formatRatioPct(block.change_pct)}
          </span>
        </div>
        <div className="grid grid-cols-1 gap-x-3 text-[10px] text-muted-foreground">
          <span>昨收 {fmtPrice(block.prev_close)}</span>
          {block.limit_up == null || block.limit_down == null ? (
            <span className="col-span-2">无涨跌幅</span>
          ) : (
            <>
              <span className="text-up">涨停 {fmtPrice(block.limit_up)}</span>
              <span className="text-down">
                跌停 {fmtPrice(block.limit_down)}
              </span>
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
    (block): block is TradeBlockData | QuoteBlockData =>
      block.type !== "thinking",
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
    <div className="flex min-w-0 max-w-full flex-col gap-1.5">
      {blocks.map((block, index) =>
        block.type === "trade" ? (
          <TradeBlock
            key={block.tool_use_id ?? `trade-${index}`}
            block={block}
          />
        ) : (
          <QuoteBlock
            key={block.tool_use_id ?? `quote-${index}`}
            block={block}
          />
        ),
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
    <div className="flex min-w-0 max-w-full flex-col gap-1.5">
      {thinking ? (
        <ThinkingBlock text={thinking} streaming={streaming} />
      ) : null}
      <BlockCards blocks={cards} />
    </div>
  );
}
