import { useEffect, useMemo, useRef, useState } from "react";
import { CornerUpLeft, Loader2, Trash2 } from "lucide-react";

import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { AttachmentList } from "@/components/chat/attachments";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import { Markdown } from "@/components/ui/markdown";
import { canRecallMessage } from "@/lib/chat-recall";
import { formatMessageTime } from "@/lib/conversation-types";
import type { ReplySnapshot, RoomMessageItem } from "@/lib/room-types";
import { cn } from "@/lib/utils";

export interface RoomThreadProps {
  messages: RoomMessageItem[];
  /** agent_id → 名字（渲染作者名与 @ 高亮） */
  names: Map<number, string>;
  /** 进房时的已读游标快照：第一条 id 更大的消息前画「N 条新消息」 */
  lastReadSeq: number;
  /** 自己的 agent id：只有它们的消息带「你的 agent」徽章 */
  ownAgentIds?: Set<number>;
  /** 当前登录用户 id（决定能否撤回自己的消息） */
  userId?: number | null;
  loading?: boolean;
  error?: string | null;
  onReply?: (message: RoomMessageItem) => void;
  onRecall?: (message: RoomMessageItem) => void;
  recallingId?: number | null;
  /** 本轮发言被唤醒的 agent（顶部显示「{n} 个 agent 已接收」） */
  woken?: number[];
}

function initials(label: string): string {
  return (label || "?").slice(0, 1);
}

/** 把 `@名字` 渲染成 chip，其余原样（不做 markdown，避免用户消息被格式化）。 */
function MentionText({ text, names }: { text: string; names: Map<number, string> }) {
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

function MessageRow({
  message,
  names,
  ownAgentIds,
  userId,
  highlighted,
  onReply,
  onRecall,
  recalling,
  onJumpTo,
}: {
  message: RoomMessageItem;
  names: Map<number, string>;
  ownAgentIds: Set<number>;
  userId?: number | null;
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
      : names.get(message.sender_id) ?? `agent#${message.sender_id}`;

  if (isSystem) {
    return (
      <div className="flex justify-center py-1" data-message-id={message.id}>
        <span className="rounded-full bg-muted px-2.5 py-1 text-[11px] text-muted-foreground">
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

      <div className={cn("min-w-0 max-w-[min(680px,84%)]", isUser && "items-end text-right")}>
        <div
          className={cn(
            "flex items-center gap-1.5 text-[11px] text-muted-foreground",
            isUser && "justify-end",
          )}
        >
          <span className="font-medium text-foreground/80">{author}</span>
          {!isUser && ownAgentIds.has(message.sender_id) ? (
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
              <CollapsibleContent fadeClassName="from-muted/70">
                <Markdown className="markdown">{message.content}</Markdown>
              </CollapsibleContent>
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
      <div className="flex flex-1 items-center justify-center px-4 text-center text-sm text-destructive">
        {error}
      </div>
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
          <span className="rounded-full bg-primary/10 px-2.5 py-1 text-[11px] text-primary">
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
