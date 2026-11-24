import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Bot,
  ChevronDown,
  ChevronRight,
  Loader2,
  RotateCcw,
  Trash2,
  User,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import { AttachmentList } from "@/components/chat/attachments";
import { useChatDisplay } from "@/components/chat/chat-display";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import {
  BlockCards,
  splitBlocks,
  ThinkingBlock,
  ToolCards,
  UnknownEventRows,
  UsageLine,
} from "@/components/chat/message-blocks";
import type { ChatAttachment, MessageBlock, MessageRole } from "@/lib/agent-types";
import type { TurnStreamState } from "@/lib/agent-queries";
import { cn } from "@/lib/utils";
import { formatBeijingTime } from "@/lib/time";

/** 消息时间：北京时间 `HH:mm`（不跟随浏览器时区）。 */
function formatTime(value: string | null | undefined): string {
  return formatBeijingTime(value, { fallback: "" });
}

const ROLE_LABEL: Record<MessageRole, string> = {
  user: "我",
  agent: "agent",
  system: "系统",
};

function Avatar({ role }: { role: MessageRole }) {
  const isUser = role === "user";
  return (
    <span
      className={cn(
        "mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-full",
        isUser
          ? "bg-primary text-primary-foreground"
          : "bg-primary/10 text-primary"
      )}
      aria-hidden
    >
      {isUser ? <User className="size-4" /> : <Bot className="size-4" />}
    </span>
  );
}

interface EventJsonSummary {
  /** 一行摘要：`hook_started · SessionStart:resume` / `system:init` */
  label: string;
  /** 原始 JSON 全文（展开后展示） */
  raw: string;
}

/**
 * 识别 `{"type":"system","subtype":"hook_started",...}` 这类 CLI 事件行。
 *
 * raw 解析器会把整行事件原样塞进消息正文，直接 Markdown 渲染会撑破气泡；
 * 只认带 `type` 且是 system / hook / 带 subtype 的事件，普通 JSON 回复照常渲染。
 */
function parseEventJson(content: string): EventJsonSummary | null {
  const text = content.trim();
  if (!text.startsWith("{") || !text.endsWith("}")) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const record = parsed as Record<string, unknown>;
  const type = typeof record.type === "string" ? record.type : null;
  const subtype = typeof record.subtype === "string" ? record.subtype : null;
  const hookName =
    typeof record.hook_name === "string" ? record.hook_name : null;
  if (!type || (type !== "system" && !subtype && !hookName)) return null;
  const label = hookName
    ? `${subtype ?? type} · ${hookName}`
    : subtype
      ? `${type}:${subtype}`
      : type;
  return { label, raw: text };
}

/** 事件 JSON 默认折叠成一行摘要：点开看全文，再点收起（高度封顶，不撑长对话）。 */
function EventJsonContent({ event }: { event: EventJsonSummary }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="min-w-0 max-w-full">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="h-6 max-w-full justify-start gap-1 px-1.5 text-[11px] font-normal"
        aria-expanded={open}
        onClick={() => setOpen((value) => !value)}
      >
        {open ? (
          <ChevronDown className="size-3 shrink-0" />
        ) : (
          <ChevronRight className="size-3 shrink-0" />
        )}
        <span className="truncate">{event.label}</span>
      </Button>
      {open ? (
        <pre className="mt-1 max-h-32 max-w-full overflow-auto rounded-md bg-muted/60 p-2 text-[11px] whitespace-pre-wrap break-all">
          {event.raw}
        </pre>
      ) : null}
    </div>
  );
}

export interface MessageBubbleProps {
  role: MessageRole;
  content: string;
  createdAt?: string | null;
  /** 结构化块（`meta.blocks`）：思考在气泡上方，卡片在正文下方 */
  blocks?: MessageBlock[];
  /** 单聊附件：正文下方按图片 / 文件卡片渲染 */
  attachments?: ChatAttachment[];
  /** 单聊附件属于哪个 agent（群聊传 null）：附件下载是 agent 通道 */
  agentId?: number | null;
  /** 已撤回：正文换成灰色占位，时间戳照旧（不显示是谁撤的） */
  recalled?: boolean;
  /** 有撤回权限时给入口（2 分钟窗口由调用方判） */
  canRecall?: boolean;
  recalling?: boolean;
  onRecall?: () => void;
  /** 乐观消息：失败可在原地重试 */
  failed?: boolean;
  error?: string;
  retrying?: boolean;
  onRetry?: () => void;
}

/** 一条对话气泡：user / agent（markdown）/ system（提示条）。 */
export function MessageBubble({
  role,
  content,
  createdAt,
  blocks,
  attachments,
  agentId = null,
  recalled = false,
  canRecall = false,
  recalling = false,
  onRecall,
  failed = false,
  error,
  retrying = false,
  onRetry,
}: MessageBubbleProps) {
  if (role === "system") {
    const event = parseEventJson(content);
    return (
      <div className="flex justify-center">
        <div className="flex min-w-0 max-w-[90%] items-start gap-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          {event ? (
            <EventJsonContent event={event} />
          ) : (
            <span className="min-w-0 break-all whitespace-pre-wrap">
              {content}
            </span>
          )}
        </div>
      </div>
    );
  }

  const isUser = role === "user";
  // 已撤回：正文/附件/卡片都不渲染，只留灰色占位与时间戳（原文在库里供审计）
  const { thinking, cards } = splitBlocks(
    isUser || recalled ? [] : (blocks ?? [])
  );
  const files = recalled ? [] : (attachments ?? []);
  // 只发了附件：正文是占位符，不渲染空气泡
  const showText = !(isUser && content.trim() === "[附件]" && files.length > 0);
  // CLI 原始事件 JSON：折叠成一行摘要，别把整段 JSON 铺开
  const event = !isUser && !recalled ? parseEventJson(content) : null;
  return (
    <div
      className={cn(
        "group flex gap-2",
        isUser ? "flex-row-reverse" : "flex-row"
      )}
      data-pending={failed ? "failed" : undefined}
    >
      <Avatar role={role} />
      <div
        className={cn(
          "flex min-w-0 max-w-[85%] flex-col gap-1 sm:max-w-[75%]",
          isUser ? "items-end" : "items-start"
        )}
      >
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL[role]}</span>
          {failed ? <span className="text-destructive">发送失败</span> : null}
          <span>{formatTime(createdAt)}</span>
        </div>
        {thinking ? <ThinkingBlock text={thinking} /> : null}
        {recalled ? (
          <div className="rounded-lg border px-3 py-2 text-xs text-muted-foreground italic">
            已撤回
          </div>
        ) : showText ? (
          <div
            className={cn(
              "rounded-lg border px-3 py-2",
              isUser
                ? "bg-primary text-primary-foreground [&_.markdown]:text-primary-foreground"
                : "bg-card",
              failed && "border-destructive/40"
            )}
          >
            {isUser ? (
              <CollapsibleContent
                fadeClassName="from-primary"
                contentClassName="text-sm break-words whitespace-pre-wrap"
              >
                {content}
              </CollapsibleContent>
            ) : event ? (
              <EventJsonContent event={event} />
            ) : (
              <CollapsibleContent fadeClassName="from-card">
                <Markdown className="markdown">{content}</Markdown>
              </CollapsibleContent>
            )}
          </div>
        ) : null}
        {files.length ? (
          <div className={cn("w-full", isUser ? "flex justify-end" : "")}>
            <AttachmentList
              items={files}
              agentId={agentId}
              className="max-w-full"
            />
          </div>
        ) : null}
        <BlockCards blocks={cards} />
        {canRecall && !recalled ? (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-1.5 text-[11px] text-muted-foreground opacity-0 transition-opacity group-hover:opacity-100 focus-visible:opacity-100 max-sm:opacity-100"
            disabled={recalling}
            onClick={onRecall}
          >
            {recalling ? (
              <Loader2 className="size-3 animate-spin" />
            ) : (
              <Trash2 className="size-3" />
            )}
            撤回
          </Button>
        ) : null}
        {failed && onRetry ? (
          <div className="flex items-center gap-2">
            {error ? (
              <span className="text-[11px] text-destructive">{error}</span>
            ) : null}
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={retrying}
              onClick={onRetry}
            >
              <RotateCcw className="size-3" />
              重试
            </Button>
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** 无新输出多久才提示「可能卡住」：120 秒内只显示「思考中…」+ 一个计时 */
const STALL_HINT_MS = 120_000;

function formatElapsed(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const min = Math.floor(seconds / 60);
  const rest = seconds % 60;
  return rest ? `${min}m${rest}s` : `${min}m`;
}

export interface StreamingBubbleProps {
  stream: TurnStreamState;
}

/** 正在输出中的 agent 气泡（事件流 delta 拼接，还没有服务端消息 id）。 */
export function StreamingBubble({ stream }: StreamingBubbleProps) {
  const { showTools } = useChatDisplay();
  const hasText = stream.text.trim().length > 0;
  const { cards } = splitBlocks(stream.blocks);
  const failed = stream.status === "error";
  const running =
    stream.status === "streaming" || stream.status === "cancelling";
  const hasThinking = stream.thinking.trim().length > 0 || stream.thinkingRedacted;
  // 工具卡被显示开关关掉时按「没有工具」算，否则正文占位会一起消失、留一片空白
  const visibleToolCount = showTools ? stream.tools.length : 0;
  // 正文占位只在「还没有任何东西可看」时出现：工具有卡、未知事件有行，就不再顶一个思考中
  const showBody =
    hasText || failed || (visibleToolCount === 0 && stream.unknown.length === 0);

  // 每秒重绘：等待时长 / 静默提醒都得靠时间流逝触发
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  const elapsed = stream.startedAt
    ? Math.max(0, Math.round((now - stream.startedAt) / 1000))
    : 0;
  const idleMs = stream.lastEventAt
    ? Math.max(0, now - stream.lastEventAt)
    : 0;
  const stalled = running && idleMs >= STALL_HINT_MS;
  const phase =
    stream.status === "cancelling"
      ? "正在中断…"
      : hasText
        ? "正在输出"
        : (stream.progress ?? "思考中…");

  return (
    <div className="flex gap-2">
      <Avatar role="agent" />
      <div className="flex min-w-0 max-w-[85%] flex-col gap-1 sm:max-w-[75%]">
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL.agent}</span>
          {running ? (
            <span
              className={cn(
                stream.status === "cancelling"
                  ? "text-amber-600"
                  : "text-emerald-600"
              )}
            >
              {phase}
            </span>
          ) : null}
          {running && elapsed > 0 ? (
            <span className="tabular-nums">已等待 {formatElapsed(elapsed)}</span>
          ) : null}
          {stalled ? (
            <span className="flex items-center gap-1 text-destructive">
              <AlertTriangle className="size-3" />
              无新输出，可能卡住
            </span>
          ) : null}
          {failed ? (
            <span className="text-destructive">
              {stream.cancelled ? "已中断" : "失败"}
            </span>
          ) : null}
        </div>
        {hasThinking ? (
          <ThinkingBlock
            text={stream.thinking}
            streaming={running}
            redacted={stream.thinkingRedacted}
          />
        ) : null}
        <ToolCards tools={stream.tools} />
        {showBody ? (
          <div
            className={cn(
              "rounded-lg border bg-card px-3 py-2",
              failed && "border-destructive/40"
            )}
          >
            {hasText ? (
              <>
                <Markdown className="markdown">{stream.text}</Markdown>
                {stream.status === "streaming" ? (
                  <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-emerald-500 align-middle" />
                ) : null}
              </>
            ) : failed ? (
              <div className="flex flex-col gap-1.5">
                <p className="text-sm text-destructive">
                  {stream.error ?? "执行失败"}
                </p>
                {stream.cancelled ? (
                  <p className="text-[11px] text-muted-foreground">已中断</p>
                ) : null}
              </div>
            ) : (
              <div className="flex items-center gap-1.5 text-sm text-muted-foreground">
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:150ms]" />
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:300ms]" />
                <span className="ml-1">{stream.progress ?? "思考中…"}</span>
              </div>
            )}
          </div>
        ) : null}
        <BlockCards blocks={cards} />
        <UnknownEventRows events={stream.unknown} />
        <UsageLine usage={stream.usage} />
      </div>
    </div>
  );
}

/**
 * 终态失败 → 折叠成一行小字。
 *
 * 流式气泡只在「真的在跑」时占版面；轮次已经 error 结束后，留一个流式气泡
 * 会永久顶在输入框上方（回放旧事件时每次都重现）。这里只留一行状态 + 可展开
 * 的原始错误，半截输出仍然保留（不丢已流出的内容）。
 *
 * 文案全部来自事件 payload（cancelled / timed_out / message），不在这里
 * 替后端编原因——「用户取消」这种归因只能由后端给。
 */
export function TurnFailureRow({ stream }: { stream: TurnStreamState }) {
  const [open, setOpen] = useState(false);
  const reason = stream.error?.trim() || "执行失败";
  const label = stream.cancelled
    ? "已中断"
    : stream.timedOut
      ? "超时已中止"
      : "本轮失败";

  return (
    <div className="flex gap-2">
      <Avatar role="agent" />
      <div className="flex min-w-0 flex-col gap-1">
        <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL.agent}</span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-5 max-w-full gap-1 px-1 text-[11px] font-normal text-muted-foreground hover:text-foreground"
            title={reason}
            aria-expanded={open}
            onClick={() => setOpen((value) => !value)}
          >
            <AlertTriangle className="size-3" />
            <span className="truncate">{label}</span>
          </Button>
        </div>
        {open ? (
          <p className="max-w-[75%] whitespace-pre-wrap break-words text-xs text-muted-foreground">
            {reason}
          </p>
        ) : null}
        {stream.text.trim() ? (
          <Markdown className="markdown text-sm text-muted-foreground">
            {stream.text}
          </Markdown>
        ) : null}
      </div>
    </div>
  );
}

export function MessageBubbleSkeleton() {
  return (
    <div className="space-y-4 p-4" aria-label="加载中">
      <Skeleton className="h-16 w-2/3" />
      <Skeleton className="ml-auto h-10 w-1/2" />
      <Skeleton className="h-24 w-3/4" />
    </div>
  );
}