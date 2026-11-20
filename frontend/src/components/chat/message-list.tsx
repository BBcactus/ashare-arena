import { useEffect, useRef } from "react";
import { AlertTriangle, Bot, User } from "lucide-react";

import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import type { ChatMessage, MessageRole } from "@/lib/agent-types";
import { cn } from "@/lib/utils";

function formatTime(value: string | null): string {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
  });
}

const ROLE_LABEL: Record<MessageRole, string> = {
  user: "我",
  agent: "agent",
  system: "系统",
};

function MessageRow({ message }: { message: ChatMessage }) {
  const isUser = message.role === "user";
  const isSystem = message.role === "system";

  if (isSystem) {
    return (
      <div className="flex justify-center">
        <div className="flex max-w-[90%] items-start gap-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          <span className="break-words whitespace-pre-wrap">
            {message.content}
          </span>
        </div>
      </div>
    );
  }

  const streaming = message.role === "agent" && (message.meta as { streaming?: boolean })?.streaming;
  const visible = message.content.replace(/^…/, "").trim();
  const hasText = visible.length > 0;
  return (
    <div className={cn("flex gap-2", isUser ? "flex-row-reverse" : "flex-row")}>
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
      <div
        className={cn(
          "flex max-w-[85%] flex-col gap-1 sm:max-w-[75%]",
          isUser ? "items-end" : "items-start"
        )}
      >
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL[message.role]}</span>
          {streaming ? <span className="text-emerald-600">正在输出</span> : null}
          <span>{formatTime(message.created_at)}</span>
        </div>
        <div
          className={cn(
            "rounded-lg border px-3 py-2",
            isUser
              ? "bg-primary text-primary-foreground [&_.markdown]:text-primary-foreground"
              : "bg-card"
          )}
        >
          {isUser ? (
            <div className="text-sm break-words whitespace-pre-wrap">
              {message.content}
            </div>
          ) : streaming && !hasText ? (
            <div className="flex items-center gap-1.5 text-sm text-muted-foreground">
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:150ms]" />
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:300ms]" />
              <span className="ml-1">思考中…</span>
            </div>
          ) : (
            <>
              <Markdown className="markdown">{visible}</Markdown>
              {streaming ? (
                <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-emerald-500 align-middle" />
              ) : null}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

export function MessageListSkeleton() {
  return (
    <div className="space-y-4 p-4" aria-label="加载中">
      <Skeleton className="h-16 w-2/3" />
      <Skeleton className="ml-auto h-10 w-1/2" />
      <Skeleton className="h-24 w-3/4" />
    </div>
  );
}

/** 消息流：新消息自动滚到底（用户上翻查看历史时不打断）。 */
export function MessageList({
  messages,
  pending = false,
}: {
  messages: ChatMessage[];
  pending?: boolean;
}) {
  const bottomRef = useRef<HTMLDivElement>(null);
  const lastId = messages.length > 0 ? messages[messages.length - 1].id : 0;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, [lastId, pending]);

  if (messages.length === 0 && !pending) {
    return (
      <div className="flex h-full flex-col items-center justify-center gap-2 px-6 text-center text-sm text-muted-foreground">
        <Bot className="size-8 opacity-40" />
        <p>还没有对话。直接说一句，agent 就会被唤醒。</p>
        <p className="text-xs">
          对话只留痕与触发，下单与否由 agent 按 mandate 与风控判断。
        </p>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-4 overflow-y-auto p-4">
      {messages.map((message) => (
        <MessageRow key={message.id} message={message} />
      ))}
      {pending ? (
        <div className="flex items-center gap-2 text-xs text-muted-foreground">
          <span className="flex size-7 items-center justify-center rounded-full bg-primary/10 text-primary">
            <Bot className="size-4" />
          </span>
          已投递指令，等待 agent 唤醒…
        </div>
      ) : null}
      <div ref={bottomRef} />
    </div>
  );
}
