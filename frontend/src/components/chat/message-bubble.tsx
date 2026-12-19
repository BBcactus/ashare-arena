import type { AgentId } from "@/lib/identity-ids";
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
import { AgentMessageContent } from "@/components/chat/agent-message-content";
import { PartialMessageMarker } from "@/components/chat/partial-message-marker";
import { useChatDisplay } from "@/components/chat/chat-display";
import { CollapsibleContent } from "@/components/chat/collapsible-content";
import {
  BlockCards,
  splitBlocks,
  UnknownEventRows,
  UsageLine,
} from "@/components/chat/message-blocks";
import { resolveTurnBlocks, TurnLead, TurnTrail } from "@/components/chat/turn-blocks-view";
import type {
  ActiveTurnFact,
  ChatAttachment,
  MessageBlock,
  MessageRole,
} from "@/lib/agent-types";
import type { TurnStreamState } from "@/lib/agent-queries";
import { chatTurnStatus } from "@/lib/chat-turn-status";
import type { LongTextSummary } from "@/lib/long-text";
import { summarizeLongToken } from "@/lib/long-text";
import {
  failureCategoryLabel,
  failureRecoveryNotice,
  isModelOverrideInvalid,
  parseMessageFailure,
  type MessageFailure,
} from "@/lib/chat-failure";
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
          : "bg-primary/10 text-primary",
      )}
      aria-hidden
    >
      {isUser ? <User className="size-4" /> : <Bot className="size-4" />}
    </span>
  );
}

function LongTextContent({ event }: { event: LongTextSummary }) {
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
  /**
   * 这一轮的事件流状态（历史 SSE 回放或当前 active turn）：
   * 有值时工具调用 / 思考 / Token 用量 / 未知事件与群聊走同一份渲染口径。
   */
  turnState?: TurnStreamState | null;
  /** 单聊附件：正文下方按图片 / 文件卡片渲染 */
  attachments?: ChatAttachment[];
  /** 单聊附件属于哪个 agent（群聊传 null）：附件下载是 agent 通道 */
  agentId?: AgentId | null;
  /** 已撤回：正文换成灰色占位，时间戳照旧（不显示是谁撤的） */
  recalled?: boolean;
  /** 有撤回权限时给入口（2 分钟窗口由调用方判） */
  canRecall?: boolean;
  recalling?: boolean;
  onRecall?: () => void;
  /** 覆盖失效时的一键恢复（清除 selected_value，恢复跟随本地默认）。 */
  onResetModelOverride?: () => void;
  resettingModelOverride?: boolean;
  resetModelOverrideError?: string | null;
  /** 乐观消息：失败可在原地重试 */
  failed?: boolean;
  error?: string;
  retrying?: boolean;
  onRetry?: () => void;
  partial?: boolean;
  timedOut?: boolean;
  /** 历史消息的持久失败记录（`meta.failure`）；失败消息不渲染成正常回答 */
  failure?: MessageFailure | null;
  /** 显式恢复入口：父层先弹确认（说明结果不确定），再由用户确认重发 */
  onRetryFailure?: () => void;
  retryingFailure?: boolean;
}

/** 一条对话气泡：user / agent（markdown）/ system（提示条）。 */
export function MessageBubble({
  role,
  content,
  createdAt,
  blocks,
  turnState = null,
  attachments,
  agentId = null,
  recalled = false,
  canRecall = false,
  recalling = false,
  onRecall,
  onResetModelOverride,
  resettingModelOverride = false,
  resetModelOverrideError = null,
  failed = false,
  error,
  retrying = false,
  onRetry,
  partial = false,
  timedOut = false,
  failure = null,
  onRetryFailure,
  retryingFailure = false,
}: MessageBubbleProps) {
  if (role === "system") {
    const event = summarizeLongToken(content);
    return (
      <div className="flex justify-center">
        <div className="flex min-w-0 max-w-[90%] items-start gap-2 rounded-md bg-amber-50 px-3 py-2 text-xs text-amber-900 dark:bg-amber-950/40 dark:text-amber-200">
          <AlertTriangle className="mt-0.5 size-3.5 shrink-0" />
          {event ? (
            <LongTextContent event={event} />
          ) : (
            <span className="min-w-0 break-all whitespace-pre-wrap">
              {content}
            </span>
          )}
        </div>
      </div>
    );
  }

  if (role === "agent" && !recalled && failure) {
    return (
      <TurnFailureRow
        failure={failure}
        stream={turnState}
        blocks={blocks}
        onRetry={onRetryFailure}
        retrying={retryingFailure}
        onResetModelOverride={onResetModelOverride}
        resettingModelOverride={resettingModelOverride}
        resetModelOverrideError={resetModelOverrideError}
      />
    );
  }

  const isUser = role === "user";
  // 已撤回：正文/附件/卡片都不渲染，只留灰色占位与时间戳（原文在库里供审计）
  const activeTurnState = !isUser && !recalled && turnState ? turnState : null;
  const view = resolveTurnBlocks(
    isUser || recalled ? [] : (blocks ?? []),
    activeTurnState,
    isUser || recalled
      ? undefined
      : {
          text: content,
          partial,
          timedOut,
          failure,
        },
  );
  const files = recalled ? [] : (attachments ?? []);
  // 只发了附件：正文是占位符，不渲染空气泡
  const showText = !(isUser && content.trim() === "[附件]" && files.length > 0);
  // 超长无空白串可展开查看原文。
  const event = recalled ? null : summarizeLongToken(content);
  return (
    <div
      className={cn(
        "group flex min-w-0 max-w-full gap-2",
        isUser ? "flex-row-reverse" : "flex-row",
      )}
      data-pending={failed ? "failed" : undefined}
    >
      <Avatar role={role} />
      <div
        className={cn(
          "flex min-w-0 max-w-[85%] flex-col gap-1 sm:max-w-[75%]",
          isUser ? "items-end" : "items-start",
        )}
      >
        <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL[role]}</span>
          {partial ? <PartialMessageMarker timedOut={timedOut} /> : null}
          {failed ? <span className="text-destructive">发送失败</span> : null}
          <span>{formatTime(createdAt)}</span>
        </div>
        <TurnLead view={view} className="flex w-full min-w-0 flex-col gap-1" />
        {recalled ? (
          <div className="rounded-lg border px-3 py-2 text-xs text-muted-foreground italic">
            已撤回
          </div>
        ) : showText ? (
          <div
            className={cn(
              "min-w-0 max-w-full rounded-lg border px-3 py-2",
              isUser
                ? "bg-primary text-primary-foreground [&_.markdown]:text-primary-foreground"
                : "bg-card",
              failed && "border-destructive/40",
            )}
          >
            {event ? (
              <LongTextContent event={event} />
            ) : isUser ? (
              <CollapsibleContent
                fadeClassName="from-primary"
                contentClassName="text-sm break-words whitespace-pre-wrap [overflow-wrap:anywhere]"
              >
                {content}
              </CollapsibleContent>
            ) : (
              <AgentMessageContent content={content} />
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
        <TurnTrail view={view} className="flex w-full min-w-0 flex-col gap-1" />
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

export interface StreamingBubbleProps {
  stream: TurnStreamState;
  activeTurn: ActiveTurnFact | null;
}

/** 正在输出中的 agent 气泡（事件流 delta 拼接，还没有服务端消息 id）。 */
export function StreamingBubble({ stream, activeTurn }: StreamingBubbleProps) {
  const { showTools } = useChatDisplay();
  const hasText = stream.text.trim().length > 0;
  const { cards } = splitBlocks(stream.blocks);
  const failed = stream.status === "error";
  const running =
    stream.status === "streaming" || stream.status === "cancelling";
  // 工具卡被显示开关关掉时按「没有工具」算，否则正文占位会一起消失、留一片空白
  const visibleToolCount = showTools ? stream.tools.length : 0;
  // 运行中且还没有任何可看的内容（无正文、无工具卡、无未知事件）才显示等待占位。
  // 结束态（含 done 空答 / 成功隐藏过程）不再挂「思考中…」占位：空答直接显示过程，
  // 成功完成则由 TurnLead 依据偏好在有最终回答时整块隐藏。
  const showBody =
    hasText ||
    failed ||
    (running && visibleToolCount === 0 && stream.unknown.length === 0);
  const view = resolveTurnBlocks([], stream);

  // 每秒重绘：等待时长 / 静默提醒都得靠时间流逝触发
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  const activity = chatTurnStatus(stream, activeTurn, now);

  return (
    <div className="flex gap-2">
      <Avatar role="agent" />
      <div className="flex min-w-0 max-w-[85%] flex-col gap-1 sm:max-w-[75%]">
        <div className="flex flex-wrap items-center gap-2 text-[11px] text-muted-foreground">
          <span>{ROLE_LABEL.agent}</span>
          {stream.partial ? (
            <PartialMessageMarker timedOut={stream.timedOut} />
          ) : null}
          {running ? (
            <span
              className={cn(
                stream.status === "cancelling"
                  ? "text-amber-600"
                  : "text-emerald-600",
              )}
            >
              {activity.label}
            </span>
          ) : null}
          {activity.stalled ? (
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
        <TurnLead
          view={view}
          className="flex w-full min-w-0 flex-col gap-1"
        />
        {showBody ? (
          <div
            className={cn(
              "rounded-lg border bg-card px-3 py-2",
              failed && "border-destructive/40",
            )}
          >
            {hasText ? (
              <>
                <AgentMessageContent content={stream.text} collapse={false} />
                {stream.status === "streaming" ? (
                  <span className="ml-0.5 inline-block h-4 w-1.5 animate-pulse bg-emerald-500 align-middle" />
                ) : null}
              </>
            ) : failed ? (
              <div className="flex flex-col gap-1.5">
                <p className="text-sm text-destructive">
                  {stream.error ?? "执行失败"}
                </p>
                {stream.failure ? (
                  <p className="text-[11px] text-muted-foreground">
                    错误类别：{failureCategoryLabel(stream.failure.code)}
                  </p>
                ) : null}
                {stream.failure ? (
                  <p className="text-[11px] text-amber-700 dark:text-amber-300">
                    {failureRecoveryNotice(stream.failure)}
                  </p>
                ) : stream.cancelled ? (
                  <p className="text-[11px] text-muted-foreground">已中断</p>
                ) : null}
              </div>
            ) : (
              <div className="flex items-center gap-1.5 text-sm text-muted-foreground">
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500" />
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:150ms]" />
                <span className="size-1.5 animate-pulse rounded-full bg-emerald-500 [animation-delay:300ms]" />
                <span className="ml-1">{activity.detail}</span>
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
export function TurnFailureRow({
  stream,
  failure,
  blocks,
  onRetry,
  retrying = false,
  onResetModelOverride,
  resettingModelOverride = false,
  resetModelOverrideError = null,
  authorName,
}: {
  stream?: TurnStreamState | null;
  failure?: MessageFailure | null;
  /** 持久化消息的 `meta.blocks`：没有 turnState 时失败轮的过程也从这里显示 */
  blocks?: MessageBlock[];
  onRetry?: () => void;
  retrying?: boolean;
  onResetModelOverride?: () => void;
  resettingModelOverride?: boolean;
  resetModelOverrideError?: string | null;
  authorName?: string;
}) {
  const [open, setOpen] = useState(false);
  const resolved =
    failure ??
    stream?.failure ??
    (stream ? parseMessageFailure({ message: stream.error, cancelled: stream.cancelled, timed_out: stream.timedOut }) : null);
  const reason = resolved?.reason || stream?.error?.trim() || "执行失败";
  const cancelled = resolved?.cancelled ?? stream?.cancelled ?? false;
  const timedOut = resolved?.timed_out ?? stream?.timedOut ?? false;
  const label = resolved
    ? cancelled
      ? "已中断"
      : timedOut
        ? "超时已中止"
        : "本轮失败"
    : cancelled
      ? "已中断"
      : timedOut
        ? "超时已中止"
        : "本轮失败";
  const category =
    resolved && resolved.code && resolved.code !== "error"
      ? failureCategoryLabel(resolved.code)
      : null;
  const overrideInvalid = isModelOverrideInvalid(resolved);
  const notice =
    resolved && !overrideInvalid && (resolved.uncertain || resolved.prompt_submitted)
      ? failureRecoveryNotice(resolved)
      : null;
  const partialText =
    stream?.text?.trim() || resolved?.partial_text?.trim() || "";
  // 失败终态（含 cancelled / timed_out / blocked / uncertain）永远显示过程：
  // completed=false 让「完成后隐藏过程」偏好不生效，错误摘要与显式恢复入口保持原样。
  const view = resolveTurnBlocks(blocks ?? [], stream ?? null, {
    text: partialText,
    failure: resolved,
  });

  return (
    <div className="flex gap-2" data-turn-failure={resolved?.code ?? "error"}>
      <Avatar role="agent" />
      <div className="flex min-w-0 flex-col gap-1">
        <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-muted-foreground">
          <span>{authorName || ROLE_LABEL.agent}</span>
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
          {category ? (
            <span className="rounded bg-destructive/10 px-1.5 py-0.5 text-destructive">
              {category}
            </span>
          ) : null}
        </div>
        <p className="max-w-[75%] whitespace-pre-wrap break-words text-xs text-muted-foreground">
          {reason}
        </p>
        {notice ? (
          <p className="max-w-[75%] text-xs text-amber-700 dark:text-amber-300">
            {notice}
          </p>
        ) : null}
        {overrideInvalid ? (
          <div className="flex flex-wrap items-center gap-1.5">
            {onResetModelOverride ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                className="h-6 gap-1 px-2 text-[11px]"
                disabled={resettingModelOverride}
                onClick={onResetModelOverride}
              >
                {resettingModelOverride ? (
                  <Loader2 className="size-3 animate-spin" />
                ) : (
                  <RotateCcw className="size-3" />
                )}
                {resettingModelOverride ? "清除中…" : "恢复跟随本地默认"}
              </Button>
            ) : null}
            {resetModelOverrideError ? (
              <span role="alert" className="text-[11px] text-destructive">
                {resetModelOverrideError}
              </span>
            ) : null}
          </div>
        ) : null}
        {onRetry && !overrideInvalid ? (
          <div>
            <Button
              type="button"
              size="sm"
              variant="outline"
              className="h-6 gap-1 px-2 text-[11px]"
              disabled={retrying}
              onClick={onRetry}
            >
              <RotateCcw className="size-3" />
              重新发送…
            </Button>
          </div>
        ) : null}
        <TurnLead
          view={view}
          className="flex w-full min-w-0 flex-col gap-1"
        />
        {open && stream ? (
          <p className="max-w-[75%] whitespace-pre-wrap break-words text-xs text-muted-foreground">
            {stream.error?.trim() || reason}
          </p>
        ) : null}
        {partialText ? (
          <Markdown className="markdown text-sm text-muted-foreground">
            {partialText}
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
