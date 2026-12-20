import { newUuid } from "@/lib/uuid";
import type { MyWatchItem } from "@/lib/agent-types";
import type { AgentId } from "@/lib/identity-ids";
/**
 * agent 查询/变更定义（TanStack Query）：身份 / 对话 / 自选。
 * queryKey 约定：['agent', resource, ...params]、['watch', resource, ...params]。
 *
 * 这些是 **agent 通道**：每个 hook 都要求调用方显式传 `agentId`（这条数据属于哪个 agent），
 * 省略 = 不属于任何 agent，查询直接不发（`enabled: agentId != null`）。
 * 没有「全局选中的 agent」兜底——以前那个兜底会让 `awu-alpha` 的账户读到 `awu-beta` 的持仓（item 154）。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPatch, apiPost, apiPut, apiUpload } from "@/lib/api";
import type { QueueMode } from "@/lib/chat-display";
import type { ServerQueueItemFact } from "@/lib/chat-outbox";
import type { UploadedAttachment } from "@/lib/room-types";
import type { ToolResult } from "@/lib/types";
import type {
  AcpReuseResult,
  AcpSessionListResult,
  ModelSelectionResult,
  SessionPolicyResult,
  ActivityCategory,
  ActivityFact,
  ActiveTurnResult,
  AgentMe,
  ChatCommandResult,
  ChatMessage,
  ChatMessagesResult,
  EventDetailFact,
  MyWatchlistResult,
  QuotesResult,
  SendMessageResult,
  WatchCondition,
  WatchItem,
  WatchOnTrigger,
  WatchSource,
} from "@/lib/agent-types";

import { applyTurnEvent, createTurnState, IDLE_TURN } from "@/lib/turn-events";
import type { TurnStreamState } from "@/lib/turn-events";
import { deriveChatTurns } from "@/lib/chat-turns";
import {
  INITIAL_PAGE_SIZE,
  OLDER_PAGE_SIZE,
  mergeChatHistory,
  oldestMessageId,
} from "@/lib/chat-history";
import { streamTurnEvents } from "@/lib/turn-stream";
import { shouldAbortTurnStreamOnCleanup } from "@/lib/turn-stream-lifecycle";
import { invalidateTurnFinishedQueries } from "@/lib/turn-finish-invalidation";

export type { TurnStreamState } from "@/lib/turn-events";

/** 某个 agent 的身份（dev 模式下后端退化为第一个 agent）。`agentId` 必填：不知道属于谁就别发。 */
export function useAgentMe(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "me", agentId],
    queryFn: () => apiGet<AgentMe>("/agent/me", undefined, { agentId }),
    enabled: agentId != null,
    retry: false,
    staleTime: 30_000,
    // `online` 是 listener 心跳（服务端 TTL 90s）：15s 轮一次，执行端上下线
    // 前端最多晚 15s 知道，不至于一直显示旧状态
    refetchInterval: 15_000,
  });
}

/** 首次接入：创建 agent（dev 模式免 owner key；线上需 `X-ZT-Key`）。走 owner 通道，不需要 agent 作用域。 */
export function useCreateAgent() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { name: string; role?: string }) =>
      apiPost<{ agent_id: AgentId; name: string }>("/agents", input),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "me"] });
    },
  });
}

/**
 * 对话消息：3s 轮询（agent 回复由本地 listener 回灌，前端无推送通道）。
 *
 * `agentId` 显式指定会话属于哪个 agent——queryKey 里也带上它，否则切会话会先看到
 * 上一个 agent 的缓存消息。
 */
export function useChatMessages(limit = INITIAL_PAGE_SIZE, agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "messages", agentId, limit],
    queryFn: () =>
      apiGet<ChatMessagesResult>("/chat/messages", { limit }, { agentId }),
    enabled: agentId != null,
    refetchInterval: 3000,
    // 后台标签页照常轮询：这条查询是「流式气泡 → 落库气泡」交接的落地端
    // （见 `lib/chat-stream-handover.ts`）。正常情况 `done` 会主动 invalidate 一次，
    // 但 SSE 断流、没收到 `done` 的那一轮不会——TanStack 默认又在窗口失焦时停掉
    // refetchInterval，人切去终端看 agent，正文就再没人接住，只能刷新页面才回来。
    refetchIntervalInBackground: true,
  });
}

/**
 * 当前正在跑的一轮（服务端事实，不是按消息时间猜的）。
 *
 * 平台规则唤醒没有用户消息，`/chat/messages` 派生不出 batch；这个接口给
 * `run_record.state=running` 对应的 turn batch。轮次结束服务端立刻回 `batch_id=null`，
 * 前端据此退订——已结束的历史轮次不会重放事件流。
 */
export function useActiveTurn(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "active-turn", agentId],
    queryFn: () => apiGet<ActiveTurnResult>("/chat/active-turn", undefined, { agentId }),
    enabled: agentId != null,
    refetchInterval: 3000,
  });
}

export interface ChatQueueListFact {
  items: ServerQueueItemFact[];
  count: number;
}

export interface ChatQueueActionFact {
  item: ServerQueueItemFact;
  cancelled?: boolean;
  queued?: boolean;
  edited?: boolean;
  promoted?: boolean;
  priority_order?: number | null;
  attachments_kept?: number;
  reason?: string;
  dispatched?: boolean;
  dispatch_reason?: string;
  dispatch?: unknown;
}

/**
 * 单聊服务端持久队列（3s 轮询）：只反映真实排队/派发/失败状态。
 * 不是 pause/steer/interrupt 接口；当前轮结束时 listener 的 wake_done 与
 * 后端 3s 调度任务会派发下一项。
 */
export function useChatQueue(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "queue", agentId],
    queryFn: async () => {
      const data = await apiGet<ToolResult<ChatQueueListFact>>(
        "/chat/queue",
        { limit: 100 },
        { agentId }
      );
      return data.fact;
    },
    enabled: agentId != null,
    refetchInterval: 3000,
    refetchIntervalInBackground: true,
  });
}

/** 取消一条未派发的队列项（queued/failed）；claimed/sent 返回 409。 */
export function useCancelChatQueueItem(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (itemId: number) =>
      apiPost<ToolResult<ChatQueueActionFact>>(
        `/chat/queue/${itemId}/cancel`,
        {},
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "active-turn"] });
    },
  });
}

/** 仅 failed 项可重试；复用原 client_message_id，服务端幂等不重复投递。 */
export function useRetryChatQueueItem(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (itemId: number) =>
      apiPost<ToolResult<ChatQueueActionFact>>(
        `/chat/queue/${itemId}/retry`,
        {},
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "active-turn"] });
    },
  });
}

/**
 * 编辑仍在排队的单聊消息：带 `expected_version` 做乐观并发 CAS，
 * 成功后原队列项 id/幂等键/附件保留，不生成第二条消息。
 */
export function useEditChatQueueItem(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      itemId,
      content,
      expectedVersion,
    }: {
      itemId: number;
      content: string;
      expectedVersion: number;
    }) =>
      apiPost<ToolResult<ChatQueueActionFact>>(
        `/chat/queue/${itemId}/edit`,
        { content, expected_version: expectedVersion },
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
    },
    onError: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
    },
  });
}

/**
 * 「立即发送」：仅把 queued 项提升为当前轮结束后的优先下一项，
 * 不中断当前 model/tool turn，也不是 ACP pause/steer/resume。
 */
export function usePromoteChatQueueItem(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      itemId,
      expectedVersion,
    }: {
      itemId: number;
      expectedVersion?: number;
    }) =>
      apiPost<ToolResult<ChatQueueActionFact>>(
        `/chat/queue/${itemId}/promote`,
        expectedVersion == null ? {} : { expected_version: expectedVersion },
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "active-turn"] });
    },
    onError: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "queue", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
    },
  });
}

/** 撤回单聊消息：自己发的 / 自己名下 agent 发的，2 分钟内（后端 `chat.recall_expired`）。 */
export function useRecallChatMessage(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (messageId: number) =>
      apiPost(`/chat/messages/${messageId}/recall`, {}, { agentId }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "inbox"] });
    },
  });
}

export interface OptimisticTurn {
  clientMessageId: string;
  batchId: string;
  /** 本地创建待发项的时刻（毫秒）：用于和后来落库的历史消息按真实时序落位 */
  createdAt?: number;
  /** 这一轮发给了哪个 agent（发起时捕获）：切会话后旧回合不能算到新 agent 头上 */
  agentId: AgentId | null;
  content: string;
  /** 随消息一起发出的附件（乐观气泡直接展示文件名） */
  attachments?: UploadedAttachment[];
  status: "sending" | "failed" | "sent";
  error?: string;
}

/** 单聊附件上传（两步式第一步）：落盘拿 `storage_key`，发消息时回传。 */
export function useUploadChatAttachment(agentId?: AgentId | null) {
  return useMutation({
    mutationFn: async (file: File) => {
      const form = new FormData();
      form.append("file", file);
      const data = await apiUpload<{ fact: UploadedAttachment }>(
        "/chat/attachments",
        form,
        { agentId }
      );
      return data.fact;
    },
  });
}

/** 前端幂等键（老浏览器 / 非 https 环境没有 randomUUID，见 `lib/uuid.ts`）。 */
export function newClientMessageId(): string {
  return newUuid();
}

/**
 * 对话：服务端历史 + 乐观消息 + 本轮实时事件流。
 *
 * - 乐观消息先以 `pending-{clientMessageId}` 的身份出现在列表里；
 * - 失败保留在列表里可原地重试（同一个 client_message_id，后端幂等）；
 * - 服务端出现同 `client_message_id` 的消息后，乐观气泡自动让位。
 * - 乐观回合按 agent 隔离：切会话时清空，派生时再按 `agentId` 过滤一遍
 *   （见 `chat-turns.ts`，两重保险，防止以后别的调用点漏了 key）。
 * - 向上翻页（item 223）：首屏仍只拉最新 `limit` 条；`loadOlder` 用 `before_id`
 *   往前翻 `OLDER_PAGE_SIZE` 条，合并后按 id 去重。翻页请求独立于轮询 query，
 *   失败只影响顶部提示，不会打断正在跑的 turn 事件流。
 */
export function useAgentChat(limit = INITIAL_PAGE_SIZE, agentId: AgentId | null) {
  const qc = useQueryClient();
  const messages = useChatMessages(limit, agentId);
  const activeTurn = useActiveTurn(agentId);
  const [turns, setTurns] = useState<OptimisticTurn[]>([]);
  // 已加载的更早消息（不含首屏）与「更早的还有没有」；null = 还没翻过页，看首屏 has_more
  const [olderItems, setOlderItems] = useState<ChatMessage[]>([]);
  const [olderHasMore, setOlderHasMore] = useState<boolean | null>(null);

  const olderPage = useMutation({
    mutationFn: (beforeId: number) =>
      apiGet<ChatMessagesResult>(
        "/chat/messages",
        { before_id: beforeId, limit: OLDER_PAGE_SIZE },
        { agentId }
      ),
  });

  // agent 变了就清空：上一个 agent 的乐观回合与历史页不属于这个会话
  useEffect(() => {
    setTurns([]);
    setOlderItems([]);
    setOlderHasMore(null);
    olderPage.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在切 agent 时重置
  }, [agentId]);

  const hasOlder =
    olderHasMore ?? Boolean(messages.data?.fact?.has_more ?? false);

  const send = useMutation({
    mutationFn: (input: {
      content: string;
      clientMessageId: string;
      agentId: AgentId | null;
      attachments?: UploadedAttachment[];
      queueMode?: QueueMode;
    }) =>
      apiPost<ToolResult<SendMessageResult>>(
        "/messages",
        {
          content: input.content,
          client_message_id: input.clientMessageId,
          queue_mode: input.queueMode,
          attachments: (input.attachments ?? []).map((item) => ({
            storage_key: item.storage_key,
            name: item.name,
            size_bytes: item.size_bytes,
            mime: item.mime,
          })),
        },
        { agentId: input.agentId }
      ),
    onSuccess: (data, input) => {
      const batchId =
        data.fact?.batch_id ?? `turn-${input.clientMessageId}`;
      setTurns((prev) =>
        prev.map((turn) =>
          turn.clientMessageId === input.clientMessageId
            ? { ...turn, batchId, status: "sent" as const }
            : turn
        )
      );
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "queue"] });
    },
    onError: (error, input) => {
      setTurns((prev) =>
        prev.map((turn) =>
          turn.clientMessageId === input.clientMessageId
            ? { ...turn, status: "failed" as const, error: (error as Error).message }
            : turn
        )
      );
    },
  });

  const submit = (content: string, attachments?: UploadedAttachment[]): string | null => {
    const trimmed = content.trim();
    const files = attachments ?? [];
    if (!trimmed && files.length === 0) return null;
    const clientMessageId = newClientMessageId();
    const turnAgentId = agentId;
    setTurns((prev) => [
      ...prev,
      {
        clientMessageId,
        batchId: `turn-${clientMessageId}`,
        createdAt: Date.now(),
        agentId: turnAgentId,
        content: trimmed,
        attachments: files,
        status: "sending",
      },
    ]);
    send.mutate({
      content: trimmed,
      clientMessageId,
      agentId: turnAgentId,
      attachments: files,
    });
    return clientMessageId;
  };

  /** 队列投递用：同一 clientMessageId 重试幂等，返回 deduped/batch 供对账。 */
  const sendNow = async (input: {
    content: string;
    clientMessageId: string;
    attachments?: UploadedAttachment[];
    queueMode?: QueueMode;
  }): Promise<{ deduped?: boolean; batchId?: string }> => {
    const data = await send.mutateAsync({
      content: input.content,
      clientMessageId: input.clientMessageId,
      agentId,
      attachments: input.attachments,
      queueMode: input.queueMode,
    });
    return {
      deduped: data.fact?.deduped,
      batchId: data.fact?.batch_id,
    };
  };

  const retry = (clientMessageId: string) => {
    const turn = turns.find((item) => item.clientMessageId === clientMessageId);
    if (!turn || turn.status === "sending") return;
    setTurns((prev) =>
      prev.map((item) =>
        item.clientMessageId === clientMessageId
          ? { ...item, status: "sending" as const, error: undefined }
          : item
      )
    );
    send.mutate({
      content: turn.content,
      clientMessageId,
      agentId: turn.agentId,
      attachments: turn.attachments,
    });
  };

  const liveItems = messages.data?.fact?.items ?? [];
  const items = useMemo(
    () => mergeChatHistory(olderItems, liveItems),
    [olderItems, liveItems]
  );

  /** 滚到顶部时调用：加载上一页。已在飞/没有更早/还没有服务端消息时是空操作。 */
  const loadOlder = () => {
    if (olderPage.isPending || !hasOlder) return;
    const beforeId = oldestMessageId(items);
    if (beforeId === null) return;
    olderPage.mutate(beforeId, {
      onSuccess: (data) => {
        setOlderItems((prev) => mergeChatHistory(prev, data.fact?.items ?? []));
        setOlderHasMore(Boolean(data.fact?.has_more));
      },
    });
  };

  // 只派生当前 agent 的回合：别的 agent 的 pending / batch 既不渲染也不订阅。
  // 第四个参数是服务端「这一轮还在跑」的事实：规则唤醒没有 user 消息，只能靠它订阅。
  const { pending, activeBatchId } = deriveChatTurns(
    turns.map((turn) => ({ agentId: turn.agentId, turn })),
    items,
    agentId,
    activeTurn.data?.fact?.batch_id ?? null
  );

  return {
    messages,
    activeTurn: activeTurn.data?.fact ?? null,
    items,
    pending,
    activeBatchId,
    submit,
    sendNow,
    retry,
    sending: send.isPending,
    loadOlder,
    hasOlder,
    loadingOlder: olderPage.isPending,
    olderError: olderPage.error ? (olderPage.error as Error).message : null,
  };
}

/**
 * 订阅一轮对话的 turn 事件（reset/text/thinking/tool_call/tool_result/usage/progress/done/error）。
 *
 * 状态怎么变全在 `applyTurnEvent`（纯函数，`turn-events.test.ts` 覆盖）；
 * 这里只负责「换 batch 重订 / 卸载中断 / 终态刷新消息列表」。
 *
 * **不要把 `activeBatchId` 变 `null` 当成「可以中断 SSE」**：DSH 轮内会先调
 * MCP `wake_done` 收尾 run，`/chat/active-turn` 轮询会比 SSE 的 `text/done`
 * 早一步回 `null`（item 548）。旧实现只要 effect 依赖变了就先 cleanup
 * `controller.abort()`，新 effect 又因 `batchId === null` 直接 return——既没开新流
 * 也把正在收尾的旧流砍了，状态永久停在 `streaming`（思考一直显示「思考中…」）。
 * 现在只有「换到新的非空 batch / 换 agent / 卸载」才 abort；`batchId → null`
 * 保留在途流，让 `done/error/end` 自己收尾（状态更新按 batchId 认领，避免串轮）。
 */
export function useTurnStream(
  batchId: string | null,
  agentId: AgentId | null
): TurnStreamState {
  const qc = useQueryClient();
  const [state, setState] = useState<TurnStreamState>(IDLE_TURN);
  // 换 agent 必须清屏：下面「batch 变空时保留终态」会把上一轮正文留在状态里，
  // 不清就会画到另一个 agent 的会话上。
  const streamAgentRef = useRef<AgentId | null>(agentId);
  const controllerRef = useRef<AbortController | null>(null);
  const latestBatchRef = useRef<string | null>(batchId);
  const latestAgentRef = useRef<AgentId | null>(agentId);
  latestBatchRef.current = batchId;
  latestAgentRef.current = agentId;
  useEffect(() => {
    if (streamAgentRef.current === agentId) return;
    streamAgentRef.current = agentId;
    controllerRef.current?.abort();
    controllerRef.current = null;
    setState(IDLE_TURN);
  }, [agentId]);

  // 真正卸载（含切会话/切页）才无条件断开：batchId=null 后旧流仍在收尾时也要能停掉
  useEffect(
    () => () => {
      controllerRef.current?.abort();
      controllerRef.current = null;
    },
    []
  );

  useEffect(() => {
    if (!batchId) {
      // 轮次结束（`/chat/active-turn` 回 null，或本地 batch 退场）**不清屏**：
      // 正文可能还只在 `stream.text` 里，落库消息没到时要靠它顶着，
      // 交接口径见 `lib/chat-stream-handover.ts`。
      return;
    }
    // 上一轮流是在 batchId=null 期间保留的（cleanup 没有 abort）：新轮开始前
    // 补一次中断，保证同一时刻只有一条订阅。
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setState(createTurnState(batchId, Date.now()));

    const ownsState = (prev: TurnStreamState) => prev.batchId === batchId;
    void streamTurnEvents(batchId, {
      signal: controller.signal,
      agentId,
      onEvent: (event) => {
        setState((prev) =>
          ownsState(prev) ? applyTurnEvent(prev, event, Date.now()) : prev
        );
        if (event.kind === "done" || event.kind === "error") {
          // 终态刷新消息 / 活跃轮次 / 模型选择：轮内换会话并恢复本地默认模型后，
          // 头部模型按钮要立刻拿到新 observed_current（item 561）
          invalidateTurnFinishedQueries(qc, agentId);
        }
      },
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setState((prev) =>
        !ownsState(prev) || prev.status === "done"
          ? prev
          : { ...prev, status: "error", error: (error as Error).message }
      );
      invalidateTurnFinishedQueries(qc, agentId);
    });

    return () => {
      // cleanup 先于新 effect 执行：此时 latest* 已是本次渲染后的新值。
      // batch 变 null（DSH wake_done 早收尾）不是换轮，保留在途流等它自己 done；
      // 换到另一个非空 batch、换 agent、或组件卸载才中断。
      const shouldAbort = shouldAbortTurnStreamOnCleanup(
        { batchId, agentId },
        { batchId: latestBatchRef.current, agentId: latestAgentRef.current }
      );
      if (!shouldAbort) return;
      if (controllerRef.current === controller) controllerRef.current = null;
      controller.abort();
    };
  }, [agentId, batchId, qc]);

  return state;
}

/** 用户中断当前轮：写一条 cancel 事件，listener 轮询到后杀 CLI 并落终态。 */
export function useCancelTurn(agentId: AgentId | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (batchId: string) =>
      apiPost<ToolResult<{ batch_id: string; cancelled: boolean; reason: string }>>(
        `/turns/${encodeURIComponent(batchId)}/cancel`,
        {},
        { agentId }
      ),
    onSuccess: () => {
      // 事件流会把 cancel 推回来；顺手刷新一轮确保状态同步
      invalidateTurnFinishedQueries(qc, agentId);
    },
  });
}

/**
 * 自选清单（`source` 省略 = 用户 + agent 全部）。用户页看全部 agent 用 `useMyWatchlist`。
 * 默认只拉未过期项；`includeExpired` 由页面「隐藏已过期」开关关闭时传入，含过期项回看。
 */
export function useMyWatchlist(agentId?: AgentId | null, includeExpired = false) {
  return useQuery({
    queryKey: ["watch", "mine", agentId ?? "all", includeExpired ? "all" : "active"],
    queryFn: () =>
      apiGet<MyWatchlistResult>("/my/watchlist", {
        agent_id: agentId ?? undefined,
        include_expired: includeExpired ? true : undefined,
      }),
    refetchInterval: 15_000,
  });
}

/** 批量补行情（自选表用，最多 50 只）。5s 刷新。 */
export function useWatchQuotes(codes: string[]) {
  return useQuery({
    queryKey: ["watch", "quotes", codes.join(",")],
    queryFn: () =>
      apiGet<QuotesResult>("/market/quotes", { codes: codes.join(",") }),
    enabled: codes.length > 0,
    refetchInterval: 5000,
  });
}

export interface AddWatchInput {
  code: string;
  name?: string;
  source?: WatchSource;
  note?: string;
  /** AND 语义的阈值；不传 = 按涨跌停提醒 */
  conditions?: WatchCondition[];
  /** every（默认）/ once（只报一次） */
  on_trigger?: WatchOnTrigger;
  /** 到期时间（ISO，须晚于当前）；不传后端默认 30 天 */
  expires_at?: string;
  /** 写到哪个 agent 名下（用户页面跨 agent 时必须显式指定） */
  agentId: AgentId;
}

export function useAddWatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ agentId, ...input }: AddWatchInput) =>
      apiPost<ToolResult<WatchItem>>("/watchlist", input, { agentId }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["watch"] });
    },
  });
}

export function useRemoveWatch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      code,
      source,
      agentId,
    }: {
      code: string;
      source?: WatchSource;
      agentId: AgentId;
    }) =>
      apiDelete<ToolResult<{ code: string; removed: number }>>(
        `/watchlist/${code}`,
        { source },
        { agentId }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["watch"] });
    },
  });
}

/**
 * agent 活动流：唤醒 / 笔记 / 计划 / 议程（15s 轮询，比对话松一档）。
 *
 * `/activity` 是 agent 通道，`agentId` 必填；没有打开的会话（`null`）就不查，
 * 面板显示引导文案——不再退化成「后端默认挑一个 agent」。
 */
export function useAgentActivity(
  limit = 50,
  category: ActivityCategory | null | undefined,
  agentId: AgentId | null
) {
  return useQuery({
    queryKey: ["agent", "activity", limit, category ?? "all", agentId],
    queryFn: () =>
      apiGet<ToolResult<ActivityFact>>(
        "/activity",
        {
          limit,
          category: category ?? undefined,
        },
        { agentId }
      ),
    enabled: agentId != null,
    refetchInterval: 15_000,
  });
}

/** 单条事件详情 + 同 trace 的上下游链路（详情面板打开时才拉；事件同样按 agent 作用域读）。 */
export function useEventTrace(eventId: number | null, agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "event", eventId, agentId],
    queryFn: () => apiGet<EventDetailFact>(`/events/${eventId}`, undefined, { agentId }),
    enabled: eventId !== null && agentId != null,
    staleTime: 60_000,
  });
}


/**
 * `/resume` 的历史会话（打开选择器时才拉）。
 *
 * 服务端读的是 `agent_conversation.cli_sessions` 里的 `acp:<cli>:history`，
 * 最多 10 条，最新的在前——所以 `staleTime` 短一点，切完会话回来能看到变化。
 */
export function useAcpSessions(agentId: AgentId | null, enabled = true) {
  return useQuery({
    queryKey: ["agent", "acp-sessions", agentId],
    queryFn: () =>
      apiGet<ToolResult<AcpSessionListResult>>("/chat/acp-sessions", undefined, { agentId }),
    enabled: agentId != null && enabled,
    staleTime: 5_000,
  });
}

/** ACP 会话复用开关（服务端配置；`ARENA_ACP_REUSE` 是 listener 本机覆盖）。 */
export function useAcpReuse(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "acp-reuse", agentId],
    queryFn: () =>
      apiGet<ToolResult<AcpReuseResult>>("/chat/acp-reuse", undefined, { agentId }).then((result) => result.fact!),
    enabled: agentId != null,
    staleTime: 60_000,
  });
}

/** 改开关：只影响下一轮，不清已存会话；重开还能接上。 */
export function useSetAcpReuse(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (enabled: boolean) =>
      apiPut<ToolResult<AcpReuseResult>>("/chat/acp-reuse", { enabled }, { agentId }).then((result) => result.fact!),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "acp-reuse", agentId] });
    },
  });
}

/** 有效会话策略 + 最近一次换会话原因；与 listener 读同一份配置。 */
export function useSessionPolicy(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "session-policy", agentId],
    queryFn: () =>
      apiGet<ToolResult<SessionPolicyResult>>("/agent/session-policy", undefined, { agentId }).then(
        (result) => result.fact!,
      ),
    enabled: agentId != null,
    staleTime: 30_000,
  });
}

/** 改策略只影响下一轮；复用开关在另一份配置里，这里一并刷新有效态。 */
export function useSetSessionPolicy(agentId: AgentId) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (policy: Partial<SessionPolicyResult["policy"]>) =>
      apiPut<ToolResult<SessionPolicyResult>>("/agent/session-policy", policy, { agentId }).then(
        (result) => result.fact!,
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["agent", "session-policy", agentId] });
      void qc.invalidateQueries({ queryKey: ["agent", "acp-reuse", agentId] });
    },
  });
}

/** ACP 自定义模型选择 + 最近一次执行端握手观测到的广告目录（逐 agent，独立于会话）。 */
export function useModelSelection(agentId: AgentId | null) {
  return useQuery({
    queryKey: ["agent", "model-selection", agentId],
    queryFn: () =>
      apiGet<ToolResult<ModelSelectionResult>>("/agent/model-selection", undefined, {
        agentId,
      }).then((result) => result.fact!),
    enabled: agentId != null,
    staleTime: 15_000,
    // 执行端每轮握手会上报目录/当前值：轮询让「下一轮生效」能收敛到实际运行值
    refetchInterval: 30_000,
  });
}

/** 切换模型：只改后续轮次配置，不动会话映射、不改已发出的消息。 */
export function useSetModelSelection(agentId: AgentId) {
  const qc = useQueryClient();
  const key = ["agent", "model-selection", agentId];
  return useMutation({
    mutationFn: (value: string) =>
      apiPut<ToolResult<ModelSelectionResult>>(
        "/agent/model-selection",
        { value },
        { agentId },
      ).then((result) => result.fact!),
    onSuccess: (data) => {
      qc.setQueryData(key, data);
      void qc.invalidateQueries({ queryKey: key });
    },
  });
}

/** 清除模型覆盖，恢复跟随本地默认（幂等）；只清 selected_value，不动观测缓存。 */
export function useClearModelSelection(agentId: AgentId | null) {
  const qc = useQueryClient();
  const key = ["agent", "model-selection", agentId];
  return useMutation({
    mutationFn: () =>
      apiDelete<ToolResult<ModelSelectionResult>>("/agent/model-selection", undefined, {
        agentId,
      }).then((result) => result.fact!),
    onSuccess: (data) => {
      qc.setQueryData(key, data);
      void qc.invalidateQueries({ queryKey: key });
    },
  });
}

/**
 * 群聊失败行等多 agent 场景：按调用参数清除目标 agent 的模型覆盖（幂等；只清 selected_value）。
 * 固定 agent 的私聊头/选择器继续用 `useClearModelSelection(agentId)`。
 */
export function useClearAgentModelSelection() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (agentId: AgentId) =>
      apiDelete<ToolResult<ModelSelectionResult>>("/agent/model-selection", undefined, {
        agentId,
      }).then((result) => result.fact!),
    onSuccess: (data, agentId) => {
      const key = ["agent", "model-selection", agentId];
      qc.setQueryData(key, data);
      void qc.invalidateQueries({ queryKey: key });
    },
  });
}

/** 手动刷新模型目录：登记预检请求，listener 下一拍心跳执行，结果经轮询自动回填。 */
export function useRefreshModelSelection(agentId: AgentId) {
  const qc = useQueryClient();
  const key = ["agent", "model-selection", agentId];
  return useMutation({
    mutationFn: () =>
      apiPost<ToolResult<ModelSelectionResult>>(
        "/agent/model-selection/refresh",
        {},
        { agentId },
      ).then((result) => result.fact!),
    onSuccess: (data) => {
      qc.setQueryData(key, data);
      void qc.invalidateQueries({ queryKey: key });
    },
  });
}

/**
 * 发一条 chat 原生指令（`/new`、`/resume`）。
 *
 * 指令**不落 chat_message**：服务端把它解析成会话操作（清记录 / 写回记录），
 * 返回 `applied` 与一句给人看的话。未知指令服务端会拒（422 `chat.unknown_command`）。
 */
export function useRunChatCommand(agentId: AgentId | null) {
  return useMutation({
    mutationFn: (text: string) =>
      apiPost<ToolResult<ChatCommandResult>>("/chat/commands", { text }, { agentId }),
  });
}


export function useAddPersonalWatch() {
 const qc = useQueryClient(); return useMutation({ mutationFn: (input: Omit<AddWatchInput, "agentId">) => apiPost<ToolResult<MyWatchItem>>("/my/watchlist", input), onSuccess: () => { void qc.invalidateQueries({ queryKey: ["watch"] }); } });
}
export function useUpdateOwnerWatch() {
 const qc = useQueryClient(); return useMutation({ mutationFn: ({ id, ...input }: { id: number; note?: string; agent_id?: AgentId | null }) => apiPatch<ToolResult<MyWatchItem>>(`/my/watchlist/${id}`, input), onSuccess: () => { void qc.invalidateQueries({ queryKey: ["watch"] }); } });
}
export function useDeleteOwnerWatch() {
 const qc = useQueryClient(); return useMutation({ mutationFn: (id: number) => apiDelete(`/my/watchlist/${id}`), onSuccess: () => { void qc.invalidateQueries({ queryKey: ["watch"] }); } });
}
