import { AlertTriangle, Bot, RotateCcw, User } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import type { MessageRole } from "@/lib/agent-types";
import type { TurnStreamState } from "@/lib/agent-queries";
import { cn } from "@/lib/utils";

function formatTime(value: string | null | undefined): string {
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

export interface MessageBubbleProps {
  role: MessageRole;
  content: string;
  createdAt?: string | null;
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
  failed = false,
  error,
  retrying = false,
  onRetry,
}: MessageBubbleProps) {
  if (role === "system") {
    return (
      <div className="flex justify-center">
        <div className="flex max-w-[90%] items-start gap-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          <span className="break-words whitespace-pre-wrap">{content}</span>
        </div>
      </div>
    );
  }

  const isUser = role === "user";
  return (
    <div
      className={cn("flex gap-2", isUser ? "flex-row-reverse" : "flex-row")}
      data-pending={failed ? "failed" : undefined}
    >
      <Avatar role={role} />
      <div
        className={cn(
          "flex max-w-[85%] flex-col gap-1 sm:max-w-[75%]",
          isUser ? "items-end" : "items-start"
        )}
      >
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL[role]}</span>
          {failed ? <span className="text-destructive">发送失败</span> : null}
          <span>{formatTime(createdAt)}</span>
        </div>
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
            <div className="text-sm break-words whitespace-pre-wrap">
              {content}
            </div>
          ) : (
            <Markdown className="markdown">{content}</Markdown>
          )}
        </div>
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

/** 正在输出中的 agent 气泡（事件流 delta 拼接，还没有服务端消息 id）。 */
export function StreamingBubble({ stream }: { stream: TurnStreamState }) {
  const hasText = stream.text.trim().length > 0;
  const failed = stream.status === "error";

  return (
    <div className="flex gap-2">
      <Avatar role="agent" />
      <div className="flex max-w-[85%] flex-col gap-1 sm:max-w-[75%]">
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL.agent}</span>
          {stream.status === "streaming" ? (
            <span className="text-emerald-600">正在输出</span>
          ) : null}
          {failed ? <span className="text-destructive">失败</span> : null}
        </div>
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
            <p className="text-sm text-destructive">
              {stream.error ?? "执行失败"}
            </p>
          ) : (
            <div className="flex items-center gap-1.5 text-sm text-muted-foreground">
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:150ms]" />
              <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:300ms]" />
              <span className="ml-1">
                {stream.progress ?? "思考中…"}
              </span>
            </div>
          )}
        </div>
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