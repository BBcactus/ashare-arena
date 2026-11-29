import type { UserId } from "@/lib/identity-ids";
import { ErrorState } from "@/components/market/data-state";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCheck,
  ChevronDown,
  CornerUpLeft,
  Loader2,
  MinusCircle,
  Trash2,
} from "lucide-react";

import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Badge, chipClass } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { AttachmentList } from "@/components/chat/attachments";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import { AgentMessageContent } from "@/components/chat/agent-message-content";
import { PartialMessageMarker } from "@/components/chat/partial-message-marker";
import { canRecallMessage } from "@/lib/chat-recall";
import { formatMessageTime } from "@/lib/conversation-types";
import { formatBeijingTime } from "@/lib/time";
import type { ReplySnapshot, RoomMessageItem } from "@/lib/room-types";
import { ROOM_DIGEST_ACTIVITY, ROOM_NOOP_ACTIVITY } from "@/lib/room-types";
import { cn } from "@/lib/utils";

export interface RoomThreadProps {
  messages: RoomMessageItem[];
  /** agent_id → 名字（渲染作者名与 @ 高亮） */
  names: Map<string, string>;
  /** 进房时的已读游标快照：第一条 id 更大的消息前画「N 条新消息」 */
  lastReadSeq: number;
  /** 自己的 agent id：只有它们的消息带「你的 agent」徽章 */
  ownAgentIds?: Set<string>;
  /** 当前登录用户 id（决定能否撤回自己的消息） */
  userId?: UserId | null;
  loading?: boolean;
  error?: string | null;
  onReply?: (message: RoomMessageItem) => void;
  onRecall?: (message: RoomMessageItem) => void;
  recallingId?: number | null;
  /** 本轮发言被唤醒的 agent（顶部显示「{n} 个 agent 已接收」） */
  woken?: string[];
}

function initials(label: string): string {
  return (label || "?").slice(0, 1);
}

/** 把 `@名字` 渲染成 chip，其余原样（不做 markdown，避免用户消息被格式化）。 */
function MentionText({ text, names }: { text: string; names: Map<string, string> }) {
  const list = useMemo(
    () => [...names.values()].filter(Boolean).sort((a, b) => b.length - a.length),
    [names],
  );
  if (list.length === 0) return <>{text}</>;
  const pattern = new RegExp(
    `(@(?:${[...list, "all", "所有人"].map((n) => n.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")}))`,
    "g",
  );
  const parts = text.split(pattern);
  return (
    <>
      {parts.map((part, index) =>
        part.startsWith("@") ? (
          <span
            key={index}
            className="rounded bg-primary-foreground/25 px-1 py-0.5 text-primary-foreground"
          >
            {part}
          </span>
        ) : (
          <span key={index}>{part}</span>
        ),
      )}
    </>
  );
}

function QuoteBlock({
  reply,
  onClick,
}: {
  reply: ReplySnapshot;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="mb-1.5 flex w-full max-w-md items-stretch gap-2 rounded-md border-l-2 border-primary/40 bg-muted/50 px-2 py-1 text-left"
    >
      <span className="min-w-0 flex-1">
        <span className="block text-[11px] font-medium text-muted-foreground">
          {reply.sender_name || "原消息"}
        </span>
        <span className="block truncate text-xs text-muted-foreground/90">
          {reply.recalled ? "原消息已撤回" : reply.content}
        </span>
      </span>
    </button>
  );
}

/**
 * digest 投递记录：只展示「这一轮聚合了哪几条」（作者 + 时间 + 可跳转），
 * 正文仍在原消息里，这里不复制。折叠态只留一行计数，避免占聊天流。
 */
function DigestActivity({
  message,
  names,
  byId,
  onJumpTo,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
  byId: Map<number, RoomMessageItem>;
  onJumpTo: (messageId: number) => void;
}) {
  const [open, setOpen] = useState(false);
  const rawIds = message.meta.message_ids;
  const messageIds = Array.isArray(rawIds)
    ? rawIds.filter((id): id is number => typeof id === "number")
    : [];
  const rawAgents = message.meta.agent_ids;
  const agentCount = Array.isArray(rawAgents) ? rawAgents.length : 0;

  const senderLabel = (item: RoomMessageItem) =>
    item.sender === "user"
      ? "我"
      : (item.sender_id && names.get(item.sender_id)) ?? `agent#${item.sender_id}`;

  return (
    <div className="py-1" data-message-id={message.id}>
      <div className="flex justify-center">
        <button
          type="button"
          className={cn("flex items-center gap-1.5 rounded-full bg-muted text-muted-foreground transition-colors hover:bg-muted/80", chipClass)}
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
        >
          <CheckCheck className="size-3" />
          <span>已聚合 {messageIds.length} 条</span>
          <span aria-hidden>·</span>
          <span>{agentCount} 个 agent 已收到</span>
          <ChevronDown
            className={cn("size-3 transition-transform", open && "rotate-180")}
          />
        </button>
      </div>
      {open ? (
        <div className="mx-auto mt-1 w-fit max-w-[min(680px,92%)] space-y-0.5 rounded-md border bg-background/60 px-1.5 py-1">
          {messageIds.map((id, index) => {
            const item = byId.get(id);
            return (
              <Button
                key={id}
                type="button"
                variant="link"
                size="sm"
                className="h-5 gap-1.5 px-1 text-[11px] font-normal text-muted-foreground"
                disabled={!item}
                onClick={() => onJumpTo(id)}
              >
                <span className="w-3 text-right tabular-nums opacity-60">
                  {index + 1}
                </span>
                <span className="text-foreground/70">
                  {item ? senderLabel(item) : `#${id}`}
                </span>
                <span className="tabular-nums">
                  {item
                    ? formatBeijingTime(item.created_at, { seconds: true })
                    : "不在当前页"}
                </span>
              </Button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

/** agent 显式 skip：显示「已跳过」而不是让用户以为掉消息了。 */
function NoopActivity({
  message,
  names,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
}) {
  const rawAgentId = message.meta.agent_id;
  const agentId =
    typeof rawAgentId === "string" ? rawAgentId : message.sender_id;
  const reason = typeof message.meta.reason === "string" ? message.meta.reason : "";
  return (
    <div
      id={`msg-${message.id}`}
      className="flex justify-center py-1"
      data-message-id={message.id}
    >
      <span className={cn("flex max-w-[min(680px,92%)] items-center gap-1.5 rounded-full border border-dashed text-muted-foreground", chipClass)}>
        <MinusCircle className="size-3 shrink-0" />
        <span className="shrink-0">{(agentId && names.get(agentId)) ?? `agent#${agentId}`} 已跳过</span>
        {reason ? (
          <span className="truncate opacity-70">· {reason}</span>
        ) : null}
      </span>
    </div>
  );
}

function MessageRow({
  message,
  names,
  byId,
  ownAgentIds,
  userId,
  highlighted,
  onReply,
  onRecall,
  recalling,
  onJumpTo,
}: {
  message: RoomMessageItem;
  names: Map<string, string>;
  byId: Map<number, RoomMessageItem>;
  ownAgentIds: Set<string>;
  userId?: UserId | null;
  highlighted: boolean;
  onReply?: (message: RoomMessageItem) => void;
  onRecall?: (message: RoomMessageItem) => void;
  recalling?: boolean;
  onJumpTo: (messageId: number) => void;
}) {
  const isUser = message.sender === "user";
  const isSystem = message.sender === "system";
  const recalled = Boolean(message.recalled_at);
  // 只发附件时正文是占位符「[附件]」，不必再渲染一个空气泡
  const showText = !(
    message.content.trim() === "[附件]" && (message.attachments?.length ?? 0) > 0
  );
  const author =
    message.sender === "user"
      ? "我"
      : (message.sender_id && names.get(message.sender_id)) ?? `agent#${message.sender_id}`;

  if (isSystem) {
    if (message.meta.kind === ROOM_DIGEST_ACTIVITY) {
      return (
        <DigestActivity
          message={message}
          names={names}
          byId={byId}
          onJumpTo={onJumpTo}
        />
      );
    }
    if (message.meta.kind === ROOM_NOOP_ACTIVITY) {
      return <NoopActivity message={message} names={names} />;
    }
    return (
      <div
        id={`msg-${message.id}`}
        className="flex justify-center py-1"
        data-message-id={message.id}
      >
        <span className={cn("rounded-full bg-muted text-muted-foreground", chipClass)}>
          {message.content}
        </span>
      </div>
    );
  }

  // 撤回只认「自己发的」和「自己名下 agent 发的」；别人和他的 agent 没有入口
  const canRecall = canRecallMessage(
    {
      sender: message.sender,
      senderId: message.sender_id,
      createdAt: message.created_at,
      recalled,
    },
    { userId, ownAgentIds }
  );

  return (
    <div
      id={`msg-${message.id}`}
      data-message-id={message.id}
      className={cn(
        "group flex gap-2.5 rounded-lg px-2 py-1.5 transition-colors",
        isUser && "flex-row-reverse",
        highlighted && "bg-primary/10",
      )}
    >
      <Avatar className="mt-0.5 size-7 shrink-0">
        <AvatarFallback
          className={cn(
            "text-[11px]",
            isUser ? "bg-primary text-primary-foreground" : "bg-muted text-muted-foreground",
          )}
        >
          {initials(author)}
        </AvatarFallback>
      </Avatar>

      <div className={cn("min-w-0 max-w-[min(680px,84%)]", isUser && "items-end text-right tabular-nums")}>
        <div
          className={cn(
            "flex items-center gap-1.5 text-[11px] text-muted-foreground",
            isUser && "justify-end",
          )}
        >
          <span className="font-medium text-foreground/80">{author}</span>
          {message.meta.partial === true ? (
            <PartialMessageMarker timedOut={message.meta.timed_out === true} />
          ) : null}
          {!isUser && message.sender_id != null && ownAgentIds.has(message.sender_id) ? (
            <Badge variant="outline" className="h-4 px-1 text-[10px]">
              你的 agent
            </Badge>
          ) : null}
          <span>{formatMessageTime(message.created_at)}</span>
        </div>

        {message.reply_to ? (
          <div className={cn("mt-1 flex", isUser && "justify-end")}>
            <QuoteBlock
              reply={message.reply_to}
              onClick={() => onJumpTo(message.reply_to!.id)}
            />
          </div>
        ) : null}

        {recalled || showText ? (
          <div
            className={cn(
              "mt-1 rounded-xl px-3 py-2 text-sm leading-relaxed",
              isUser
                ? "bg-primary text-primary-foreground"
                : "bg-muted/70 text-foreground",
              recalled && "italic text-muted-foreground",
            )}
          >
            {recalled ? (
              <span className="text-xs">该消息已撤回</span>
            ) : isUser ? (
              <CollapsibleContent
                fadeClassName="from-primary"
                contentClassName="break-words whitespace-pre-wrap"
              >
                <MentionText text={message.content} names={names} />
              </CollapsibleContent>
            ) : (
              <AgentMessageContent content={message.content} fadeClassName="from-muted/70" />
            )}
          </div>
        ) : null}

        {!recalled ? (
          <AttachmentList
            items={message.attachments ?? []}
            className={cn("mt-1", isUser && "justify-end")}
          />
        ) : null}

        {!recalled ? (
          <div
            className={cn(
              "mt-1 flex items-center gap-1 opacity-0 transition-opacity focus-within:opacity-100 group-hover:opacity-100 max-sm:opacity-100",
              isUser && "justify-end",
            )}
          >
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px] text-muted-foreground"
              onClick={() => onReply?.(message)}
            >
              <CornerUpLeft className="size-3" />
              回复
            </Button>
            {canRecall ? (
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-6 px-1.5 text-[11px] text-muted-foreground"
                disabled={recalling}
                onClick={() => onRecall?.(message)}
              >
                {recalling ? (
                  <Loader2 className="size-3 animate-spin" />
                ) : (
                  <Trash2 className="size-3" />
                )}
                撤回
              </Button>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

/** 群聊消息流（`docs/chat-ui.md` §3.3）：新消息分隔线、引用块、撤回、悬停操作条。 */
export function RoomThread({
  messages,
  names,
  lastReadSeq,
  ownAgentIds = new Set(),
  userId,
  loading = false,
  error = null,
  onReply,
  onRecall,
  recallingId,
  woken = [],
}: RoomThreadProps) {
  const bottomRef = useRef<HTMLDivElement>(null);
  const scrollerRef = useRef<HTMLDivElement>(null);
  const [highlighted, setHighlighted] = useState<number | null>(null);
  // 分隔线位置在进房时定住，后续消息到达不移动
  const dividerId = useMemo(() => {
    const firstNew = messages.find((m) => m.id > lastReadSeq && m.sender !== "user");
    return firstNew?.id ?? null;
  }, [lastReadSeq, messages.length]);
  // digest 活动行按 id 找被聚合的消息（只读作者/时间，不搬正文）
  const byId = useMemo(
    () => new Map(messages.map((message) => [message.id, message])),
    [messages],
  );

  useEffect(() => {
    const el = bottomRef.current;
    if (el) el.scrollIntoView({ block: "end" });
  }, [messages.length]);

  const jumpTo = (messageId: number) => {
    const el = document.getElementById(`msg-${messageId}`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    setHighlighted(messageId);
    window.setTimeout(() => setHighlighted(null), 1500);
  };

  if (loading) {
    return (
      <div className="flex flex-1 items-center justify-center text-muted-foreground">
        <Loader2 className="size-5 animate-spin" />
      </div>
    );
  }

  if (error) {
    return (
      <ErrorState message={error} />
    );
  }

  if (messages.length === 0) {
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-1 px-6 text-center">
        <p className="text-sm font-medium">还没说过话</p>
      </div>
    );
  }

  return (
    <div ref={scrollerRef} className="flex-1 overflow-y-auto px-2 py-3 sm:px-4" data-chat-scroller>
      {woken.length > 0 ? (
        <div className="mb-2 flex justify-center">
          <span className={cn("rounded-full bg-primary/10 text-primary", chipClass)}>
            {woken.length} 个 agent 已接收，正在处理…
          </span>
        </div>
      ) : null}
      <div className="space-y-1">
        {messages.map((message) => (
          <div key={message.id}>
            {message.id === dividerId ? (
              <div className="my-3 flex items-center gap-2 px-2">
                <span className="h-px flex-1 bg-border" />
                <span className="text-[11px] text-primary">以下为新消息</span>
                <span className="h-px flex-1 bg-border" />
              </div>
            ) : null}
            <MessageRow
              message={message}
              names={names}
              byId={byId}
              ownAgentIds={ownAgentIds}
              userId={userId}
              highlighted={highlighted === message.id}
              onReply={onReply}
              onRecall={onRecall}
              recalling={recallingId === message.id}
              onJumpTo={jumpTo}
            />
          </div>
        ))}
      </div>
      <div ref={bottomRef} className="h-1" />
    </div>
  );
}
