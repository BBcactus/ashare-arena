/**
 * agent 查询/变更定义（TanStack Query）：身份 / 对话 / 自选。
 * queryKey 约定：['agent', resource, ...params]、['watch', resource, ...params]。
 *
 * 这些是 **agent 通道**：每个 hook 都要求调用方显式传 `agentId`（这条数据属于哪个 agent），
 * 省略 = 不属于任何 agent，查询直接不发（`enabled: agentId != null`）。
 * 没有「全局选中的 agent」兜底——以前那个兜底会让 `awu-alpha` 的账户读到 `awu-beta` 的持仓（item 154）。
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPost, apiUpload } from "@/lib/api";
import type { UploadedAttachment } from "@/lib/room-types";
import type {
  ActivityCategory,
  ActivityFact,
  AgentMe,
  ChatMessagesResult,
  EventDetailFact,
  MessageBlock,
  MyWatchlistResult,
  QuotesResult,
  SendMessageResult,
  WatchItem,
  WatchSource,
} from "@/lib/agent-types";
import { parseMessageBlocks } from "@/lib/agent-types";

import { streamTurnEvents } from "@/lib/turn-stream";
import type { ToolResult } from "@/lib/types";

/** 某个 agent 的身份（dev 模式下后端退化为第一个 agent）。`agentId` 必填：不知道属于谁就别发。 */
export function useAgentMe(agentId: number | null) {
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
      apiPost<{ agent_id: number; name: string }>("/agents", input),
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
export function useChatMessages(limit = 100, agentId: number | null) {
  return useQuery({
    queryKey: ["agent", "messages", agentId, limit],
    queryFn: () =>
      apiGet<ChatMessagesResult>("/chat/messages", { limit }, { agentId }),
    enabled: agentId != null,
    refetchInterval: 3000,
  });
}

/** 撤回单聊消息：自己发的 / 自己名下 agent 发的，2 分钟内（后端 `chat.recall_expired`）。 */
export function useRecallChatMessage(agentId: number | null) {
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
  content: string;
  /** 随消息一起发出的附件（乐观气泡直接展示文件名） */
  attachments?: UploadedAttachment[];
  status: "sending" | "failed" | "sent";
  error?: string;
}

/** 单聊附件上传（两步式第一步）：落盘拿 `storage_key`，发消息时回传。 */
export function useUploadChatAttachment(agentId?: number | null) {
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

/** 前端幂等键（老浏览器 / 非 https 环境没有 randomUUID）。 */
export function newClientMessageId(): string {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return crypto.randomUUID();
  }
  return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}

/**
 * 对话：服务端历史 + 乐观消息 + 本轮实时事件流。
 *
 * - 乐观消息先以 `pending-{clientMessageId}` 的身份出现在列表里；
 * - 失败保留在列表里可原地重试（同一个 client_message_id，后端幂等）；
 * - 服务端出现同 `client_message_id` 的消息后，乐观气泡自动让位。
 */
export function useAgentChat(limit = 200, agentId: number | null) {
  const qc = useQueryClient();
  const messages = useChatMessages(limit, agentId);
  const [turns, setTurns] = useState<OptimisticTurn[]>([]);

  const send = useMutation({
    mutationFn: (input: { content: string; clientMessageId: string; attachments?: UploadedAttachment[] }) =>
      apiPost<ToolResult<SendMessageResult>>(
        "/messages",
        {
          content: input.content,
          client_message_id: input.clientMessageId,
          attachments: (input.attachments ?? []).map((item) => ({
            storage_key: item.storage_key,
            name: item.name,
            size_bytes: item.size_bytes,
            mime: item.mime,
          })),
        },
        { agentId }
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
    setTurns((prev) => [
      ...prev,
      {
        clientMessageId,
        batchId: `turn-${clientMessageId}`,
        content: trimmed,
        attachments: files,
        status: "sending",
      },
    ]);
    send.mutate({ content: trimmed, clientMessageId, attachments: files });
    return clientMessageId;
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
      attachments: turn.attachments,
    });
  };

  const items = messages.data?.fact?.items ?? [];
  const serverClientIds = new Set(
    items
      .map((item) => item.client_message_id)
      .filter((value): value is string => Boolean(value))
  );
  const pending = turns.filter(
    (turn) => !serverClientIds.has(turn.clientMessageId)
  );

  // 本轮的 batch：刚发出的那轮优先；刷新后若最后一轮还没落 agent 气泡，也接上
  const lastSent = [...turns].reverse().find((turn) => turn.status === "sent");
  const lastUser = [...items]
    .reverse()
    .find((item) => item.role === "user" && item.batch_id);
  const lastUserAnswered = lastUser
    ? items.some(
        (item) => item.role === "agent" && item.batch_id === lastUser.batch_id
      )
    : true;
  const activeBatchId =
    lastSent?.batchId ?? (!lastUserAnswered ? lastUser?.batch_id : null) ?? null;

  return {
    messages,
    items,
    pending,
    activeBatchId,
    submit,
    retry,
    sending: send.isPending,
  };
}

export interface TurnStreamState {
  /** 这份状态属于哪个 batch：换 batch 的瞬间 effect 还没重跑，靠它挡住上一轮的终态 */
  batchId: string | null;
  text: string;
  progress: string | null;
  /** 本轮的结构化消息块：thinking 整段替换，trade/quote 顺次追加 */
  blocks: MessageBlock[];
  status: "idle" | "streaming" | "cancelling" | "done" | "error";
  error: string | null;
  /** 用户已点中断、等 listener 收尾（UI 别让人重复点） */
  cancelRequested: boolean;
  /** 本轮开跑时间戳（ms）：状态条显示已等待多久 */
  startedAt: number | null;
  /** 最近一次收到事件的时刻（ms）：判定「卡住」用 */
  lastEventAt: number | null;
  /** listener 报的中断（cancelled 事件，不一定来自用户操作） */
  cancelled: boolean;
  /** listener 报的「CLI 无输出超时」：与中断分开，文案别混 */
  timedOut: boolean;
}

const IDLE_TURN: TurnStreamState = {
  batchId: null,
  text: "",
  progress: null,
  blocks: [],
  status: "idle",
  error: null,
  cancelRequested: false,
  startedAt: null,
  lastEventAt: null,
  cancelled: false,
  timedOut: false,
};

/** 往流式状态里并一块：thinking 覆盖前一份快照，卡片按 tool_use_id（或业务键）去重。 */
function mergeBlock(blocks: MessageBlock[], block: MessageBlock): MessageBlock[] {
  if (block.type === "thinking") {
    const rest = blocks.filter((item) => item.type !== "thinking");
    const text = String(block.text ?? "").trim();
    return text ? [{ type: "thinking", text: String(block.text) }, ...rest] : rest;
  }
  const key =
    block.tool_use_id ||
    `${block.type}:${"order_id" in block ? block.order_id ?? "" : ""}:${block.code}:${
      block.as_of ?? ""
    }`;
  const exists = blocks.some((item) => {
    if (item.type !== block.type) return false;
    const itemKey =
      item.tool_use_id ||
      `${item.type}:${"order_id" in item ? item.order_id ?? "" : ""}:${item.code}:${
        item.as_of ?? ""
      }`;
    return itemKey === key;
  });
  return exists ? blocks : [...blocks, block];
}

/** 订阅一轮对话的 turn 事件（reset/delta/progress/done/error）。 */
export function useTurnStream(
  batchId: string | null,
  agentId: number | null
): TurnStreamState {
  const qc = useQueryClient();
  const [state, setState] = useState<TurnStreamState>(IDLE_TURN);

  useEffect(() => {
    if (!batchId) {
      setState(IDLE_TURN);
      return;
    }
    const controller = new AbortController();
    const startedAt = Date.now();
    setState({
      ...IDLE_TURN,
      batchId,
      status: "streaming",
      startedAt,
      lastEventAt: startedAt,
    });

    void streamTurnEvents(batchId, {
      signal: controller.signal,
      agentId,
      onEvent: (event) => {
        setState((prev) => {
          const at = Date.now();
          switch (event.kind) {
            case "reset":
              return {
                ...prev,
                text: "",
                progress: null,
                blocks: [],
                status: prev.cancelRequested ? "cancelling" : "streaming",
                lastEventAt: at,
              };
            case "delta":
              return {
                ...prev,
                text: prev.text + String(event.payload.text ?? ""),
                lastEventAt: at,
              };
            case "progress":
              return {
                ...prev,
                progress: String(event.payload.message ?? ""),
                lastEventAt: at,
              };
            case "block": {
              const [block] = parseMessageBlocks(event.payload.block);
              if (!block) return prev;
              return {
                ...prev,
                blocks: mergeBlock(prev.blocks, block),
                lastEventAt: at,
              };
            }
            case "cancel":
              return {
                ...prev,
                progress: "正在中断…",
                status: "cancelling",
                cancelRequested: true,
                lastEventAt: at,
              };
            case "done": {
              const final =
                typeof event.payload.text === "string" && event.payload.text
                  ? event.payload.text
                  : prev.text;
              return {
                ...prev,
                text: final,
                progress: null,
                status: "done",
                lastEventAt: at,
              };
            }
            case "error":
              return {
                ...prev,
                progress: null,
                status: "error",
                error: String(event.payload.message ?? "执行失败"),
                cancelled: Boolean(event.payload.cancelled),
                timedOut: Boolean(event.payload.timed_out),
                lastEventAt: at,
              };
            default:
              return prev;
          }
        });
        if (event.kind === "done" || event.kind === "error") {
          void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
        }
      },
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setState((prev) =>
        prev.status === "done"
          ? prev
          : { ...prev, status: "error", error: (error as Error).message }
      );
    });

    return () => controller.abort();
  }, [agentId, batchId, qc]);

  return state;
}

/** 用户中断当前轮：写一条 cancel 事件，listener 轮询到后杀 CLI 并落终态。 */
export function useCancelTurn(agentId: number | null) {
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
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
    },
  });
}

/** 自选清单（`source` 省略 = 用户 + agent 全部）。用户页看全部 agent 用 `useMyWatchlist`。 */
export function useMyWatchlist(agentId?: number | null) {
  return useQuery({
    queryKey: ["watch", "mine", agentId ?? "all"],
    queryFn: () =>
      apiGet<MyWatchlistResult>("/my/watchlist", { agent_id: agentId ?? undefined }),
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
  /** 写到哪个 agent 名下（用户页面跨 agent 时必须显式指定） */
  agentId: number;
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
      agentId: number;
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
  agentId: number | null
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
export function useEventTrace(eventId: number | null, agentId: number | null) {
  return useQuery({
    queryKey: ["agent", "event", eventId, agentId],
    queryFn: () => apiGet<EventDetailFact>(`/events/${eventId}`, undefined, { agentId }),
    enabled: eventId !== null && agentId != null,
    staleTime: 60_000,
  });
}

