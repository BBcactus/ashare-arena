/**
 * 对话待发队列的 React 绑定：本机持久化 + 顺序投递 + 服务端队列对账。
 *
 * 视图启用 `serverQueued` 时，本机 outbox 只是尚未成功 POST 的输入缓冲：
 * 每次投递成功后本机项立刻让位给服务端 `chat_queue_item`（持久、跨标签页/重启）。
 * 是否等待当前轮、合并预算、取消/重试与派发失败都读服务端队列状态，本机不再
 * 自行决定「运行中禁发」或假装能暂停/插话当前模型轮。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { newUuid } from "@/lib/uuid";
import {
  addOutboxItem,
  buildQueueDisplay,
  decideDispatch,
  hasLocalPending,
  markOutboxStatus,
  newOutboxItem,
  outboxStorageKey,
  parseOutbox,
  reconcileOutbox,
  removeOutboxItem,
  retryOutboxItem,
  serializeOutbox,
  type OutboxItem,
  type OutboxScope,
  type QueueDisplayItem,
  type ServerPendingItem,
} from "@/lib/chat-outbox";
import { describeChatSendError, validateChatText } from "@/lib/chat-limits";
import type { QueueMode } from "@/lib/chat-display";
import type { UploadedAttachment } from "@/lib/room-types";

export interface OutboxSendInput {
  content: string;
  clientMessageId: string;
  attachments: UploadedAttachment[];
  replyToId?: number;
  /** 服务端队列模式（逐条 / 单聊合并）；群聊调用方固定 one-by-one。 */
  queueMode?: QueueMode;
}

export interface OutboxSendResult {
  deduped?: boolean;
}

export interface UseChatOutboxOptions {
  scope: OutboxScope;
  conversationId: string | number;
  /** 实际生效的模式：群聊由调用方传 one-by-one（服务端不合并群聊消息）。 */
  mode: QueueMode;
  /** 首屏 `/messages` 已回来：未 ready 前不发，避免把已存在的同 id 消息重复投递。 */
  ready: boolean;
  /** 当前会话有 running turn（DM 看 activeTurn，群聊看任一 turnStates 正在跑）。 */
  activeTurn: boolean;
  maxChars: number;
  serverClientMessageIds: ReadonlySet<string>;
  serverPending: readonly ServerPendingItem[];
  /**
   * 服务端已有持久队列：投递 POST 只是「入队」（保证已持久化），当前轮运行中也可以
   * 立刻提交；有序派发/合并预算交给服务端。成功后本机项直接让位给服务端队列行。
   */
  serverQueued?: boolean;
  send: (input: OutboxSendInput) => Promise<OutboxSendResult | void>;
  onSent?: (item: OutboxItem, result: OutboxSendResult | void) => void;
}

export interface BudgetBlockedInfo {
  pendingChars: number;
  wouldBeChars: number;
  maxChars: number;
}

export type EnqueueResult =
  | { ok: true; id: string }
  | { ok: false; error: string };

export interface UseChatOutboxResult {
  loaded: boolean;
  items: OutboxItem[];
  queue: QueueDisplayItem[];
  paused: boolean;
  busy: boolean;
  budgetBlocked: BudgetBlockedInfo | null;
  enqueue: (
    content: string,
    attachments?: UploadedAttachment[],
    options?: { id?: string; replyToId?: number }
  ) => EnqueueResult;
  retry: (clientMessageId: string) => void;
  remove: (clientMessageId: string) => void;
  /** 视图侧可暂停本机未入队草稿；停止当前轮不再调用它（持久队列不因中断丢弃）。 */
  pause: () => void;
  resume: () => void;
}

export function useChatOutbox(options: UseChatOutboxOptions): UseChatOutboxResult {
  const {
    scope,
    conversationId,
    mode,
    ready,
    activeTurn,
    maxChars,
    serverClientMessageIds,
    serverPending,
    serverQueued = false,
  } = options;
  const storageKey = outboxStorageKey(scope, conversationId);
  const [loadedKey, setLoadedKey] = useState<string | null>(null);
  const [items, setItems] = useState<OutboxItem[]>([]);
  const [paused, setPaused] = useState(false);
  const [budgetBlocked, setBudgetBlocked] = useState<BudgetBlockedInfo | null>(
    null
  );
  const inFlightRef = useRef(false);
  const aliveRef = useRef(true);
  const sendRef = useRef(options.send);
  const onSentRef = useRef(options.onSent);
  sendRef.current = options.send;
  onSentRef.current = options.onSent;

  // 读本机 outbox（按会话隔离；切换会话时组件会重挂载，这里仍按 key 防竞态）
  useEffect(() => {
    aliveRef.current = true;
    inFlightRef.current = false;
    setLoadedKey(null);
    let raw: string | null = null;
    try {
      raw = window.localStorage.getItem(storageKey);
    } catch {
      raw = null;
    }
    const snapshot = parseOutbox(raw, maxChars);
    setItems(snapshot.items);
    setPaused(snapshot.paused);
    setBudgetBlocked(null);
    setLoadedKey(storageKey);
    return () => {
      aliveRef.current = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在会话 key 变化时重读
  }, [storageKey]);

  const loaded = loadedKey === storageKey;

  // 持久化（写不进只影响下次打开，不打断当前）
  useEffect(() => {
    if (!loaded) return;
    try {
      window.localStorage.setItem(
        storageKey,
        serializeOutbox({ items, paused })
      );
    } catch {
      /* ignore */
    }
  }, [loaded, storageKey, items, paused]);

  // 对账：服务端已出现同 client_message_id 的消息 → 本机项让位
  useEffect(() => {
    if (!loaded) return;
    setItems((prev) => {
      const next = reconcileOutbox(prev, serverClientMessageIds);
      return next.length === prev.length ? prev : next;
    });
  }, [loaded, serverClientMessageIds]);

  // 队列清空后不保留「已暂停」状态，避免下次新消息静默卡住
  useEffect(() => {
    if (loaded && paused && items.length === 0) setPaused(false);
  }, [loaded, paused, items.length]);

  const enqueue = useCallback(
    (
      content: string,
      attachments: UploadedAttachment[] = [],
      enqueueOptions?: { id?: string; replyToId?: number }
    ): EnqueueResult => {
      const trimmed = content.trim();
      if (!trimmed && attachments.length === 0) {
        return { ok: false, error: "消息不能为空" };
      }
      const lengthError = validateChatText(trimmed, maxChars);
      if (lengthError) return { ok: false, error: lengthError };
      const item = newOutboxItem({
        id: enqueueOptions?.id ?? newUuid(),
        content: trimmed,
        attachments,
        createdAt: Date.now(),
        replyToId: enqueueOptions?.replyToId,
      });
      setItems((prev) => addOutboxItem(prev, item));
      return { ok: true, id: item.id };
    },
    [maxChars]
  );

  const retry = useCallback((clientMessageId: string) => {
    setItems((prev) => retryOutboxItem(prev, clientMessageId));
  }, []);

  const remove = useCallback((clientMessageId: string) => {
    setItems((prev) => removeOutboxItem(prev, clientMessageId));
  }, []);

  const pause = useCallback(() => {
    setPaused((prev) => (prev ? prev : true));
  }, []);

  const resume = useCallback(() => {
    setPaused(false);
  }, []);

  // 派发：同一时刻只飞一个 POST；decideDispatch 负责顺序/模式/预算判断
  useEffect(() => {
    if (!loaded || !ready) return;
    if (inFlightRef.current) return;
    const decision = decideDispatch(items, {
      mode,
      paused,
      activeTurn: serverQueued ? false : activeTurn,
      maxChars,
      serverPending: serverQueued ? [] : serverPending,
    });

    if (decision.kind === "budget-blocked") {
      const next = {
        pendingChars: decision.pendingChars,
        wouldBeChars: decision.wouldBeChars,
        maxChars,
      };
      setBudgetBlocked((prev) =>
        prev &&
        prev.pendingChars === next.pendingChars &&
        prev.wouldBeChars === next.wouldBeChars &&
        prev.maxChars === next.maxChars
          ? prev
          : next
      );
      return;
    }
    setBudgetBlocked(null);

    if (decision.kind === "length-error") {
      setItems((prev) =>
        markOutboxStatus(prev, decision.item.id, {
          status: "failed",
          error: decision.message,
        })
      );
      return;
    }
    if (decision.kind !== "dispatch") return;

    const item = decision.item;
    const keyAtStart = storageKey;
    inFlightRef.current = true;
    setItems((prev) =>
      markOutboxStatus(prev, item.id, { status: "sending", error: undefined })
    );
    void (async () => {
      let result: OutboxSendResult | void;
      try {
        result = await sendRef.current({
          content: item.content,
          clientMessageId: item.id,
          attachments: item.attachments,
          replyToId: item.replyToId,
          queueMode: mode,
        });
      } catch (error) {
        if (!aliveRef.current || keyAtStart !== storageKey) return;
        const info = describeChatSendError(error);
        setItems((prev) =>
          markOutboxStatus(prev, item.id, {
            status: "failed",
            error: info.message,
          })
        );
        return;
      } finally {
        if (keyAtStart === storageKey) inFlightRef.current = false;
      }
      if (!aliveRef.current || keyAtStart !== storageKey) return;
      if (serverQueued) {
        // 服务端已落库持久队列（或幂等命中）：本机项让位，面板展示服务端队列真相
        setItems((prev) => prev.filter((existing) => existing.id !== item.id));
      } else {
        setItems((prev) =>
          markOutboxStatus(prev, item.id, { status: "sent", error: undefined })
        );
      }
      // 投递已成功：调用方的后处理（例如群聊挂 live turn 占位）异常不能把消息标失败，
      // 否则重试会用同一 client_message_id 再发一次（虽幂等但界面误导）。
      try {
        onSentRef.current?.(item, result);
      } catch {
        /* ignore post-send hook errors */
      }
    })();
  }, [
    loaded,
    ready,
    items,
    paused,
    mode,
    activeTurn,
    serverQueued,
    maxChars,
    serverPending,
    storageKey,
  ]);

  const queue = useMemo(
    () => buildQueueDisplay(items, serverPending),
    [items, serverPending]
  );

  const busy = items.some((item) => item.status === "sending");

  return {
    loaded,
    items,
    queue,
    paused,
    busy,
    budgetBlocked,
    enqueue,
    retry,
    remove,
    pause,
    resume,
  };
}

/** 供视图只读判断：停止当前轮时是否要把本机队列一并暂停。 */
export function shouldPauseOutbox(items: readonly OutboxItem[]): boolean {
  return hasLocalPending(items);
}
