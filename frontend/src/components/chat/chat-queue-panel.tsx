import { useEffect, useId, useRef, useState } from "react";
import {
  ListOrdered,
  MoreHorizontal,
  Paperclip,
  Pencil,
  Send,
  Trash2,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useChatDisplay } from "@/components/chat/chat-display";
import { sliceQueue, type QueueDisplayItem } from "@/lib/chat-outbox";
import type { BudgetBlockedInfo } from "@/hooks/use-chat-outbox";

export interface ChatQueuePanelProps {
  items: QueueDisplayItem[];
  paused: boolean;
  busy?: boolean;
  /** 服务端已投递项等待当前轮；离线时不算「等当前轮」 */
  activeTurn?: boolean;
  offline?: boolean;
  budgetBlocked: BudgetBlockedInfo | null;
  onRetry: (clientMessageId: string) => void;
  onRemove: (id: string) => void | Promise<void>;
  onEdit?: (item: QueueDisplayItem, content: string) => void | Promise<void>;
  onPromote?: (item: QueueDisplayItem) => void | Promise<void>;
  onRefresh?: () => void;
  onResume: () => void;
}

interface PendingAction {
  kind: "edit" | "promote" | "delete";
  id: string;
}

type ConfirmAction = {
  kind: "promote" | "delete";
  item: QueueDisplayItem;
};

function attachmentSummary(item: QueueDisplayItem): string {
  if (item.attachmentNames && item.attachmentNames.length > 0) {
    return item.attachmentNames.join("、");
  }
  return item.attachments.map((file) => file.name).join("、");
}

/** 队列按派发顺序展示：有优先项时默认 3 条优先保留优先项与最新普通项，展开按队列顺序最多 10 条。 */
function sliceQueueForDisplay(items: QueueDisplayItem[], expanded: boolean) {
  const total = items.length;
  if (!items.some((item) => item.isPriority)) {
    return sliceQueue(items, expanded);
  }
  if (expanded) {
    const visible = items.slice(0, 10);
    return { visible, hidden: total - visible.length, total };
  }
  const priority = items.filter((item) => item.isPriority);
  const ordinary = items.filter((item) => !item.isPriority);
  const shownPriority = priority.slice(0, 3);
  const remaining = Math.max(0, 3 - shownPriority.length);
  const shownOrdinary = remaining > 0 ? ordinary.slice(-remaining) : [];
  const visible = [...shownPriority, ...shownOrdinary];
  return { visible, hidden: total - visible.length, total };
}

function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "操作失败，请刷新队列后重试";
}

/**
 * 弹窗关闭后的键盘焦点落点：优先原行，原行被删/换位后落到相邻可操作行；
 * 行不可聚焦（如已 claim）时返回 null，由调用方退到面板按钮或输入框。
 */
export function pickQueueFocusTarget(
  panel: Pick<HTMLElement, "querySelectorAll"> | null,
  options: {
    preferredRowId: string | null;
    preferredIndex?: number;
    excludeRowId?: string | null;
  }
): HTMLElement | null {
  if (!panel) return null;
  const rows = Array.from(
    panel.querySelectorAll<HTMLElement>("[data-queue-item]")
  );
  if (rows.length === 0) return null;
  const exclude = options.excludeRowId ?? null;
  const anchorId = exclude ?? options.preferredRowId;
  let anchor = anchorId
    ? rows.findIndex((row) => row.getAttribute("data-queue-item") === anchorId)
    : -1;
  if (anchor < 0) {
    anchor = Math.max(
      0,
      Math.min(options.preferredIndex ?? 0, rows.length - 1)
    );
  }
  const ordered = [
    ...rows.slice(anchor),
    ...rows.slice(0, anchor).reverse(),
  ];
  return (
    ordered.find(
      (row) =>
        row.getAttribute("tabindex") === "0" &&
        row.getAttribute("data-queue-item") !== exclude
    ) ?? null
  );
}

/**
 * 触发按钮在 DOM 里连接着不代表还能聚焦：键盘关闭弹窗时行失焦，动作区已经
 * display:none，直接 opener.focus() 会把焦点丢到 body。先确认元素确实可见可聚焦。
 */
export function isVisibleFocusTarget(element: HTMLElement | null): boolean {
  if (!element || !element.isConnected) return false;
  if ((element as HTMLButtonElement).disabled === true) return false;
  if (element.closest("[hidden], [inert]")) return false;
  if (element.getClientRects().length === 0) return false;
  const view = element.ownerDocument?.defaultView;
  if (view) {
    const style = view.getComputedStyle(element);
    if (
      style.display === "none" ||
      style.visibility === "hidden" ||
      style.visibility === "collapse"
    ) {
      return false;
    }
  }
  return true;
}

/** 关闭弹窗后的焦点目标：取消/编辑优先还可见的原触发项，否则落回队列回退目标。 */
export function resolveQueueDialogFocus(
  options: {
    outcomeKind: "edit" | "promote" | "delete" | null;
    opener: HTMLElement | null;
    fallback: HTMLElement | null;
  },
  canFocus: (element: HTMLElement | null) => boolean = isVisibleFocusTarget
): HTMLElement | null {
  const { outcomeKind, opener, fallback } = options;
  if (outcomeKind !== "promote" && outcomeKind !== "delete") {
    if (canFocus(opener)) return opener;
  }
  if (fallback) return fallback;
  return canFocus(opener) ? opener : null;
}

/**
 * 服务端 queued 项的交付说明：优先采用列表接口返回的真实闸门原因
 * （Agent 状态 / 监听端心跳 / 活跃轮次），不能只因浏览器 presence 在线就宣称可投递。
 * 旧响应没有 delivery 时才退回 offline/activeTurn 展示。
 */
function serverQueueStatusText(
  item: QueueDisplayItem,
  offline: boolean,
  activeTurn: boolean
): string {
  const blocked = item.delivery?.blocked_reason ?? null;
  switch (blocked) {
    case "agent_paused":
      return "Agent 已暂停，恢复后发送";
    case "listener_offline":
      return "监听端离线，上线后发送";
    case "agent_disabled":
      return "Agent 已停用，不会发送";
    case "agent_deleted":
      return "Agent 已删除，不会发送";
    case "agent_missing":
      return "Agent 不存在，不会发送";
  }
  if (item.isPriority) return "优先 · 当前轮结束后发送";
  if (blocked === "busy") return "等当前轮完成";
  if (item.delivery?.deliverable === true) return "等待发送";
  if (offline) return "上线后处理";
  if (activeTurn) return "等当前轮完成";
  return "等待处理";
}

/**
 * 待发队列面板（DM/群聊共用）。
 *
 * 默认只显示最新 3 条；更多则折叠并给出剩余数，展开最多 10 条、有限高度内滚动。
 * 服务端持久队列（queued/claimed/failed）与本机 outbox 项用文案区分：
 * 「立即发送」只把 queued 项提升为当前轮结束后的优先下一项（多个优先项按提升时间
 * FIFO，全部处理完再回到普通队列），**不是**暂停/中断/抢占当前模型轮，也没有
 * ACP pause/steer/resume 语义。编辑/删除只作用于单条队列项，删除在服务端软取消
 * 留审计，已 claimed/sent 时由服务端 409 拒绝并提示刷新。
 */
export function ChatQueuePanel({
  items,
  paused,
  busy = false,
  activeTurn = false,
  offline = false,
  budgetBlocked,
  onRetry,
  onRemove,
  onEdit,
  onPromote,
  onRefresh,
  onResume,
}: ChatQueuePanelProps) {
  const [expanded, setExpanded] = useState(false);
  const listId = useId();
  const editFieldId = useId();
  const { setQueueMode } = useChatDisplay();
  const [editTarget, setEditTarget] = useState<QueueDisplayItem | null>(null);
  const [editText, setEditText] = useState("");
  const [confirmAction, setConfirmAction] = useState<ConfirmAction | null>(null);
  const [pending, setPending] = useState<PendingAction | null>(null);
  const [actionError, setActionError] = useState<{
    id: string;
    message: string;
  } | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);
  const dialogOpenerRef = useRef<HTMLElement | null>(null);
  const dialogRowRef = useRef<{ id: string; index: number } | null>(null);
  const dialogOutcomeRef = useRef<{
    kind: "edit" | "promote" | "delete";
  } | null>(null);
  const menuOpensDialogRef = useRef(false);

  useEffect(() => {
    if (items.length <= 3) setExpanded(false);
  }, [items.length]);

  // 冲突/竞态后 onRefresh 会拉回新版本或新状态：同步仍可操作的弹窗目标版本，
  // 目标已派发/移除/不再可操作时关掉弹窗，让顶层错误继续可见，避免拿旧版本反复 409。
  useEffect(() => {
    if (editTarget) {
      const fresh = items.find((item) => item.id === editTarget.id);
      if (!fresh || fresh.canEdit !== true) {
        setEditTarget(null);
      } else if (fresh !== editTarget) {
        setEditTarget(fresh);
      }
    }
    if (confirmAction) {
      const fresh = items.find((item) => item.id === confirmAction.item.id);
      const valid =
        fresh &&
        (confirmAction.kind === "promote"
          ? fresh.canPromote === true
          : fresh.canRemove !== false);
      if (!fresh || !valid) {
        setConfirmAction(null);
      } else if (fresh !== confirmAction.item) {
        setConfirmAction({ kind: confirmAction.kind, item: fresh });
      }
    }
  }, [items, editTarget, confirmAction]);

  const rememberDialogOrigin = (item: QueueDisplayItem) => {
    const active = typeof document !== "undefined" ? document.activeElement : null;
    dialogOpenerRef.current =
      active instanceof HTMLElement && active !== document.body ? active : null;
    dialogRowRef.current = {
      id: item.id,
      index: items.findIndex((row) => row.id === item.id),
    };
    dialogOutcomeRef.current = null;
  };

  const openEdit = (item: QueueDisplayItem) => {
    setActionError(null);
    setEditText(item.content);
    rememberDialogOrigin(item);
    setEditTarget(item);
  };

  const openConfirm = (kind: "promote" | "delete", item: QueueDisplayItem) => {
    setActionError(null);
    rememberDialogOrigin(item);
    setConfirmAction({ kind, item });
  };

  const selectMenuDialog = (openDialog: () => void) => {
    menuOpensDialogRef.current = true;
    openDialog();
  };

  const handleDialogCloseAutoFocus = (event: Event) => {
    const outcome = dialogOutcomeRef.current;
    const opener = dialogOpenerRef.current;
    const origin = dialogRowRef.current;
    dialogOutcomeRef.current = null;
    dialogOpenerRef.current = null;
    dialogRowRef.current = null;

    // 取消/Esc/编辑成功优先还回实际仍可见的触发按钮；键盘关闭时动作区已随行
    // 失焦 display:none，opener 虽然 isConnected 也聚焦不了，必须落回可见行。
    // 提升/删除成功会替换或移除按钮/行，不回原触发项。
    const panel = panelRef.current;
    const fresh = origin
      ? items.find((item) => item.id === origin.id)
      : undefined;
    const promoteStillQueued =
      outcome?.kind === "promote" &&
      fresh !== undefined &&
      fresh.canPromote === false;
    const excludeRowId =
      outcome?.kind === "delete" ||
      (outcome?.kind === "promote" && !promoteStillQueued)
        ? origin?.id ?? null
        : null;
    let fallback = pickQueueFocusTarget(panel, {
      preferredRowId: origin?.id ?? null,
      preferredIndex: origin?.index ?? 0,
      excludeRowId,
    });
    if (!fallback && panel) {
      fallback = panel.querySelector<HTMLElement>("button:not([disabled])");
    }
    if (!fallback && typeof document !== "undefined") {
      fallback = document.querySelector<HTMLElement>("textarea:not([disabled])");
    }
    if (!fallback) fallback = panel;
    const target = resolveQueueDialogFocus({
      outcomeKind: outcome?.kind ?? null,
      opener,
      fallback,
    });
    if (target) {
      event.preventDefault();
      target.focus();
      // 极端可见性下浏览器可能仍拒绝 focus()：退回队列/面板目标，别停在 body。
      if (
        typeof document !== "undefined" &&
        document.activeElement !== target &&
        fallback &&
        fallback !== target
      ) {
        fallback.focus();
      }
    }
  };

  const runAction = async (
    action: PendingAction,
    work: () => void | Promise<void>
  ): Promise<boolean> => {
    setPending(action);
    setActionError(null);
    try {
      await work();
      return true;
    } catch (error) {
      setActionError({ id: action.id, message: errorMessage(error) });
      onRefresh?.();
      return false;
    } finally {
      setPending(null);
    }
  };

  const submitEdit = async () => {
    if (!editTarget || !onEdit) return;
    const ok = await runAction({ kind: "edit", id: editTarget.id }, () =>
      onEdit(editTarget, editText)
    );
    if (ok) {
      dialogOutcomeRef.current = { kind: "edit" };
      setEditTarget(null);
    }
  };

  const submitConfirm = async () => {
    if (!confirmAction) return;
    const { kind, item } = confirmAction;
    const ok = await runAction({ kind, id: item.id }, () =>
      kind === "promote"
        ? onPromote?.(item)
        : onRemove(item.source === "local" ? item.clientMessageId : item.id)
    );
    if (ok) {
      dialogOutcomeRef.current = { kind };
      setConfirmAction(null);
    }
  };

  if (items.length === 0 && !actionError) return null;

  const { visible, hidden, total } = sliceQueueForDisplay(items, expanded);
  const editPending = pending?.kind === "edit";
  const confirmPending =
    pending?.kind === "promote" || pending?.kind === "delete";

  return (
    <section
      ref={panelRef}
      tabIndex={-1}
      className="mx-3 mb-2 rounded-lg border bg-background px-2 py-1.5 outline-none focus-visible:ring-2 focus-visible:ring-ring"
      aria-label="待发队列"
      data-chat-queue
    >
      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
        <span className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground">
          <ListOrdered className="size-3.5 shrink-0" />
          待发队列 · 共 {total} 条
        </span>
        <div className="flex min-w-0 items-center gap-1">
          {paused ? (
            <Button
              type="button"
              variant="secondary"
              size="sm"
              className="h-6 px-2 text-[11px]"
              onClick={onResume}
            >
              继续发送
            </Button>
          ) : null}
          {total > 3 ? (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-6 px-1.5 text-[11px]"
              aria-expanded={expanded}
              aria-controls={listId}
              onClick={() => setExpanded((value) => !value)}
            >
              {expanded ? "收起" : `展开 · 另有 ${total - 3} 条`}
            </Button>
          ) : null}
        </div>
      </div>

      {actionError && editTarget === null && confirmAction === null ? (
        <div
          role="alert"
          className="mt-1 flex items-start justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-2 py-1 text-[11px] text-destructive"
        >
          <span className="break-all">{actionError.message}</span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="h-5 shrink-0 px-1 text-[11px] text-destructive hover:text-destructive"
            onClick={() => setActionError(null)}
          >
            关闭
          </Button>
        </div>
      ) : null}

      {paused ? (
        <p role="status" className="mt-1 text-[11px] text-muted-foreground">
          队列已暂停，已排队消息保留
        </p>
      ) : null}

      {expanded && hidden > 0 ? (
        <p role="status" className="mt-1 text-[11px] text-muted-foreground">
          另有 {hidden} 条未显示
        </p>
      ) : null}

      {budgetBlocked ? (
        <div
          role="status"
          className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground"
        >
          <span>
            合并批次 {budgetBlocked.wouldBeChars}/{budgetBlocked.maxChars} 字，下一批延后
          </span>
          <Button
            type="button"
            variant="link"
            size="sm"
            className="h-auto p-0 text-[11px]"
            onClick={() => setQueueMode("one-by-one")}
          >
            切回逐条发送
          </Button>
        </div>
      ) : null}

      {visible.length > 0 ? (
      <ul
        id={listId}
        tabIndex={visible.length > 3 ? 0 : undefined}
        aria-label="队列消息，可滚动"
        className={
          visible.length > 3
            ? "mt-1.5 max-h-44 space-y-1 overflow-y-auto pr-1"
            : "mt-1.5 space-y-1"
        }
      >
        {visible.map((item) => {
          const preview = item.content || `[附件] ${attachmentSummary(item)}`;
          const listenerOfflineForItem =
            item.source === "server" && item.delivery != null
              ? item.delivery.blocked_reason === "listener_offline"
              : offline;
          const label =
            item.source === "server" &&
            listenerOfflineForItem &&
            item.serverState !== "claimed" &&
            item.serverState !== "failed"
              ? "离线待发送"
              : item.label;
          const canEdit = item.source === "server" && item.canEdit === true && !!onEdit;
          const canPromote =
            item.source === "server" && item.canPromote === true && !!onPromote;
          const canDelete = item.canRemove;
          const itemError = actionError?.id === item.id ? actionError.message : null;
          const controlsDisabled = busy || pending !== null;
          const retryEnabled = item.canRetry && !busy;
          const hasMenuAction =
            item.canRetry || canEdit || canPromote || canDelete;
          // 可操作行本身是键盘入口：聚焦后 group-focus-within 才显出动作区，
          // 用 Tab 进入编辑/立即发送/删除；无可用动作的行不留空 tab stop。
          const hasEnabledAction =
            retryEnabled ||
            (!controlsDisabled && (canEdit || canPromote || canDelete));
          return (
            <li
              key={item.id}
              data-queue-item={item.id}
              data-priority={item.isPriority ? "true" : undefined}
              tabIndex={hasEnabledAction ? 0 : undefined}
              aria-label={`待发消息：${preview}`}
              className={
                item.isPriority
                  ? "group flex min-w-0 items-start gap-2 rounded-md border border-primary/50 bg-primary/5 px-2 py-1.5 focus-within:ring-2 focus-within:ring-ring"
                  : "group flex min-w-0 items-start gap-2 rounded-md border bg-muted/30 px-2 py-1.5 focus-within:ring-2 focus-within:ring-ring"
              }
            >
              <div className="min-w-0 flex-1">
                <p
                  className="truncate text-xs text-foreground"
                  title={item.content || undefined}
                >
                  {preview}
                </p>
                <p className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10px] text-muted-foreground">
                  <span
                    className={
                      item.status === "failed"
                        ? "text-destructive"
                        : item.isPriority
                          ? "font-medium text-primary"
                          : undefined
                    }
                  >
                    {label}
                  </span>
                  {(item.attachmentNames?.length ?? item.attachments.length) > 0 ? (
                    <span
                      className="inline-flex items-center gap-0.5"
                      title={`附件：${attachmentSummary(item)}`}
                    >
                      <Paperclip className="size-2.5" />
                      {item.attachmentNames?.length ?? item.attachments.length}
                    </span>
                  ) : null}
                  {item.source === "server" && item.serverState !== "failed" ? (
                    <span>
                      {item.serverState === "claimed"
                        ? "正在投递指令"
                        : serverQueueStatusText(item, offline, activeTurn)}
                    </span>
                  ) : item.source !== "server" &&
                    item.status === "waiting" &&
                    paused ? (
                    <span>已保留</span>
                  ) : item.source !== "server" &&
                    item.status === "waiting" &&
                    activeTurn ? (
                    <span>等当前轮完成</span>
                  ) : null}
                  {item.error ? (
                    <span className="break-all text-destructive">{item.error}</span>
                  ) : null}
                </p>
                {itemError ? (
                  <p role="alert" className="mt-0.5 break-all text-[10px] text-destructive">
                    {itemError}
                  </p>
                ) : null}
              </div>

              <div className="hidden shrink-0 items-center gap-0.5 opacity-0 transition-opacity group-hover:flex group-hover:opacity-100 group-focus-within:flex group-focus-within:opacity-100 [@media(hover:none)]:!hidden">
                {item.canRetry ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px]"
                    disabled={busy}
                    aria-label={`重试排队消息：${preview}`}
                    onClick={() => onRetry(item.clientMessageId)}
                  >
                    重试
                  </Button>
                ) : null}
                {canEdit ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px]"
                    disabled={controlsDisabled}
                    aria-label={`编辑排队消息：${preview}`}
                    onClick={() => openEdit(item)}
                  >
                    <Pencil className="size-3" />
                    编辑
                  </Button>
                ) : null}
                {canPromote ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px]"
                    disabled={controlsDisabled}
                    aria-label={`立即发送排队消息：${preview}`}
                    onClick={() => openConfirm("promote", item)}
                  >
                    <Send className="size-3" />
                    立即发送
                  </Button>
                ) : null}
                {canDelete ? (
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    className="h-6 px-1.5 text-[11px] text-destructive hover:text-destructive"
                    disabled={controlsDisabled}
                    aria-label={`删除排队消息：${preview}`}
                    onClick={() => openConfirm("delete", item)}
                  >
                    <Trash2 className="size-3" />
                    删除
                  </Button>
                ) : null}
              </div>

              {hasMenuAction ? (
                // 非模态：触屏从菜单直接打开确认弹窗时，菜单的 modal 锁与 Dialog 的
                // modal 锁交叠会让 DismissableLayer 恢复 body pointer-events 错序；
                // 弹窗自身是唯一模态层，关闭时由它完整释放锁。
                <DropdownMenu
                  modal={false}
                  onOpenChange={(open) => {
                    if (open) menuOpensDialogRef.current = false;
                  }}
                >
                  <DropdownMenuTrigger asChild>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      className="size-6 shrink-0 [@media(hover:hover)]:hidden"
                      disabled={!hasEnabledAction}
                      aria-label={`更多队列操作：${preview}`}
                    >
                      <MoreHorizontal className="size-3.5" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="end"
                    onCloseAutoFocus={(event) => {
                      // 菜单选中项马上打开 Dialog：别让菜单退场把焦点抢回触发按钮，
                      // 交给 Dialog 的焦点作用域接管；选「重试」等无弹窗项仍正常还原。
                      if (!menuOpensDialogRef.current) return;
                      menuOpensDialogRef.current = false;
                      event.preventDefault();
                    }}
                  >
                    {item.canRetry ? (
                      <DropdownMenuItem
                        disabled={busy}
                        onSelect={() => onRetry(item.clientMessageId)}
                      >
                        重试
                      </DropdownMenuItem>
                    ) : null}
                    {canEdit ? (
                      <DropdownMenuItem
                        disabled={controlsDisabled}
                        onSelect={() => selectMenuDialog(() => openEdit(item))}
                      >
                        编辑
                      </DropdownMenuItem>
                    ) : null}
                    {canPromote ? (
                      <DropdownMenuItem
                        disabled={controlsDisabled}
                        onSelect={() =>
                          selectMenuDialog(() => openConfirm("promote", item))
                        }
                      >
                        立即发送
                      </DropdownMenuItem>
                    ) : null}
                    {canDelete ? (
                      <DropdownMenuItem
                        disabled={controlsDisabled}
                        onSelect={() =>
                          selectMenuDialog(() => openConfirm("delete", item))
                        }
                      >
                        删除
                      </DropdownMenuItem>
                    ) : null}
                  </DropdownMenuContent>
                </DropdownMenu>
              ) : null}
            </li>
          );
        })}
      </ul>
      ) : null}

      <Dialog
        open={editTarget !== null}
        onOpenChange={(open) => {
          if (!open && !editPending) setEditTarget(null);
        }}
      >
        <DialogContent onCloseAutoFocus={handleDialogCloseAutoFocus}>
          <DialogHeader>
            <DialogTitle>编辑排队消息</DialogTitle>
            <DialogDescription>
              仅修改本条排队内容，队列顺序、原消息与附件保持不变；不会生成重复消息。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1.5">
            <Label htmlFor={editFieldId}>消息内容</Label>
            <Textarea
              id={editFieldId}
              value={editText}
              rows={4}
              disabled={editPending}
              onChange={(event) => setEditText(event.target.value)}
            />
            {editTarget && (editTarget.attachmentNames?.length ?? 0) > 0 ? (
              <p className="text-[11px] text-muted-foreground">
                原附件保留：{editTarget.attachmentNames?.join("、")}
              </p>
            ) : null}
            {editTarget && editTarget.isPriority ? (
              <p className="text-[11px] text-muted-foreground">
                该项已设为优先，编辑后仍保持优先顺序。
              </p>
            ) : null}
            {actionError && editTarget?.id === actionError.id ? (
              <p role="alert" className="text-[11px] text-destructive">
                {actionError.message}
              </p>
            ) : null}
          </div>
          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              disabled={editPending}
              onClick={() => setEditTarget(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              disabled={editPending || !editText.trim()}
              onClick={() => void submitEdit()}
            >
              {editPending ? "保存中…" : "保存修改"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={confirmAction !== null}
        onOpenChange={(open) => {
          if (!open && !confirmPending) setConfirmAction(null);
        }}
      >
        <DialogContent onCloseAutoFocus={handleDialogCloseAutoFocus}>
          <DialogHeader>
            <DialogTitle>
              {confirmAction?.kind === "promote" ? "立即发送" : "删除排队消息"}
            </DialogTitle>
            <DialogDescription>
              {confirmAction?.kind === "promote"
                ? "设为优先下一项：当前正在执行的轮次不会被中断，它完成后优先发送这条消息；多个优先项按设置时间先来先发，然后再继续原队列。"
                : "只从队列移除仍未开始派发的消息（服务端保留取消审计）。若正在派发或已发送，将提示无法删除并刷新状态。"}
            </DialogDescription>
          </DialogHeader>
          {confirmAction ? (
            <p className="truncate rounded-md border bg-muted/30 px-2 py-1.5 text-xs">
              {confirmAction.item.content ||
                `[附件] ${attachmentSummary(confirmAction.item)}`}
            </p>
          ) : null}
          {actionError && confirmAction?.item.id === actionError.id ? (
            <p role="alert" className="break-all text-[11px] text-destructive">
              {actionError.message}
            </p>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              disabled={confirmPending}
              onClick={() => setConfirmAction(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              variant={confirmAction?.kind === "delete" ? "destructive" : "default"}
              disabled={confirmPending}
              onClick={() => void submitConfirm()}
            >
              {confirmPending
                ? pending?.kind === "delete"
                  ? "删除中…"
                  : "设置中…"
                : confirmAction?.kind === "promote"
                  ? "设为优先"
                  : "确认删除"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  );
}
