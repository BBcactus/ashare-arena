import type { AgentId } from "@/lib/identity-ids";
/**
 * 群聊 / 会话列表的查询 hooks（`docs/chat-ui.md` §5）。
 *
 * 约定：后端房间接口返回 `{fact,gap,evidence,as_of}` 信封，这里统一剥成 `fact`；
 * 服务端状态一律走 TanStack Query，不手写 fetch + useEffect。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiDelete, apiGet, apiPatch, apiPost, apiUpload } from "@/lib/api";
import { useSession } from "@/lib/user-queries";
import type {
  ChatRoom,
  InboxResult,
  RoomListResult,
  RoomMessagesResult,
  RoomReplyMode,
  SendRoomMessageResult,
  UploadedAttachment,
} from "@/lib/room-types";

const ROOM_KEY = ["rooms"] as const;

/** 会话列表（未读数 + 最后一条摘要）；10s 刷新未读，页面切回来即时刷新。 */
export function useRooms() {
  const token = useSession();
  return useQuery({
    queryKey: [...ROOM_KEY, "list"],
    queryFn: async () => {
      const data = await apiGet<{ fact: RoomListResult }>("/rooms?with=preview");
      return data.fact;
    },
    enabled: Boolean(token),
    staleTime: 5_000,
    refetchInterval: 10_000,
    refetchOnWindowFocus: true,
  });
}

/** 房间详情：成员名字 / 引擎 / 在线 / 可达（群头与 @ 选择器）。 */
export function useRoomDetail(roomId: number | null) {
  const token = useSession();
  return useQuery({
    queryKey: [...ROOM_KEY, roomId, "detail"],
    queryFn: async () => {
      const data = await apiGet<{ fact: ChatRoom }>(`/rooms/${roomId}`);
      return data.fact;
    },
    enabled: Boolean(token) && roomId != null,
    staleTime: 10_000,
  });
}

export function useRoomMessages(roomId: number | null) {
  const token = useSession();
  return useQuery({
    queryKey: [...ROOM_KEY, roomId, "messages"],
    queryFn: async () => {
      const data = await apiGet<{ fact: RoomMessagesResult }>(
        `/rooms/${roomId}/messages?limit=50`,
      );
      return data.fact;
    },
    enabled: Boolean(token) && roomId != null,
    // agent 回复走 listener 回灌，没有 WS 推送，只能轻量轮询
    refetchInterval: 3_000,
    refetchOnWindowFocus: true,
  });
}

/** DM 会话摘要（每个 agent 最后一条 + 未读数）。 */
export function useInbox() {
  const token = useSession();
  return useQuery({
    queryKey: ["agent", "inbox"],
    queryFn: async () => {
      const data = await apiGet<{ fact: InboxResult }>("/agent/inbox");
      return data.fact;
    },
    enabled: Boolean(token),
    refetchInterval: 10_000,
    staleTime: 5_000,
  });
}

export function useCreateRoom() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: { name: string; agent_ids: AgentId[] }) => {
      const data = await apiPost<{ fact: ChatRoom }>("/rooms", input);
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useRenameRoom(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (name: string) => {
      const data = await apiPatch<{ fact: ChatRoom }>(`/rooms/${roomId}`, { name });
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useSetRoomReplyMode(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: {
      reply_mode: RoomReplyMode;
      digest_window_seconds?: number;
    }) => {
      const data = await apiPatch<{ fact: ChatRoom }>(
        `/rooms/${roomId}/reply_mode`,
        input,
      );
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useDissolveRoom() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (roomId: number) => apiDelete(`/rooms/${roomId}`),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useAddRoomMembers(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (agentIds: AgentId[]) => {
      const data = await apiPost<{ fact: ChatRoom }>(`/rooms/${roomId}/members`, {
        agent_ids: agentIds,
      });
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useRemoveRoomMember(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (agentId: AgentId) => apiDelete(`/rooms/${roomId}/members/${agentId}`),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export interface SendRoomMessageInput {
  content: string;
  client_message_id?: string;
  reply_to_id?: number | null;
  /** 两步式附件的第二步：带上上传回执里的 `storage_key` */
  attachments?: UploadedAttachment[];
}

export function useSendRoomMessage(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (input: SendRoomMessageInput) => {
      const data = await apiPost<{ fact: SendRoomMessageResult }>(
        `/rooms/${roomId}/messages`,
        {
          content: input.content,
          client_message_id: input.client_message_id,
          reply_to_id: input.reply_to_id ?? undefined,
          attachments: input.attachments?.map((item) => ({
            storage_key: item.storage_key,
            name: item.name,
            size_bytes: item.size_bytes,
            mime: item.mime,
          })),
        },
      );
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export interface RoomQueueListFact {
  items: import("./chat-outbox").ServerQueueItemFact[];
  count: number;
}

/** 群聊持久队列（仅房主接口；3s 轮询，逐条等当前轮结束，不是暂停/插话）。 */
export function useRoomQueue(roomId: number | null) {
  const token = useSession();
  return useQuery({
    queryKey: [...ROOM_KEY, roomId, "queue"],
    queryFn: async () => {
      const data = await apiGet<{ fact: RoomQueueListFact }>(
        `/rooms/${roomId}/queue?limit=100`
      );
      return data.fact;
    },
    enabled: Boolean(token) && roomId != null,
    refetchInterval: 3_000,
    refetchIntervalInBackground: true,
  });
}

/** 取消本房间未派发的队列项（queued/failed）。 */
export function useCancelRoomQueueItem(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (itemId: number) =>
      apiPost(`/rooms/${roomId}/queue/${itemId}/cancel`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
  });
}

/** 重试房间 failed 队列项（同一 client_message_id，幂等）。 */
export function useRetryRoomQueueItem(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (itemId: number) =>
      apiPost(`/rooms/${roomId}/queue/${itemId}/retry`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
  });
}

/** 编辑本房间仍在排队的消息（仅 queued，version CAS；附件保留）。 */
export function useEditRoomQueueItem(roomId: number | null) {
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
      apiPost(`/rooms/${roomId}/queue/${itemId}/edit`, {
        content,
        expected_version: expectedVersion,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
    onError: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
  });
}

/** 「立即发送」：设为当前轮结束后的优先下一项（不是 pause/steer/中断）。 */
export function usePromoteRoomQueueItem(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      itemId,
      expectedVersion,
    }: {
      itemId: number;
      expectedVersion?: number;
    }) =>
      apiPost(
        `/rooms/${roomId}/queue/${itemId}/promote`,
        expectedVersion == null ? {} : { expected_version: expectedVersion }
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
    onError: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "queue"] });
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
    },
  });
}

/** 群聊中断某个 agent 的当前轮（按 batch 所属 agent 发 agent 通道）。 */
export function useCancelRoomTurn(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ batchId, agentId }: { batchId: string; agentId: AgentId }) =>
      apiPost<{ fact: { batch_id: string; cancelled: boolean; reason: string } }>(
        `/turns/${encodeURIComponent(batchId)}/cancel`,
        {},
        { agentId },
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "messages"] });
      void qc.invalidateQueries({ queryKey: ["agent", "active-turn"] });
    },
  });
}

/** 进入房间 / 收到新消息后推进已读游标（只前进，后端幂等）。 */
export function useMarkRoomRead() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ roomId, lastReadId }: { roomId: number; lastReadId: number }) => {
      const data = await apiPost<{ fact: { room_id: number; owner_last_read_seq: number } }>(
        `/rooms/${roomId}/read`,
        { last_read_id: lastReadId },
      );
      return data.fact;
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

export function useRecallRoomMessage(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (messageId: number) =>
      apiPost(`/rooms/${roomId}/messages/${messageId}/recall`, {}),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: [...ROOM_KEY, roomId, "messages"] });
      void qc.invalidateQueries({ queryKey: ROOM_KEY });
    },
  });
}

/** 上传一个附件（`POST /rooms/{id}/attachments`）：先落盘拿 `storage_key`，发送时再挂上去。 */
export function useUploadRoomAttachment(roomId: number | null) {
  return useMutation({
    mutationFn: async (file: File) => {
      const form = new FormData();
      form.append("file", file, file.name);
      const data = await apiUpload<{ fact: UploadedAttachment }>(
        `/rooms/${roomId}/attachments`,
        form,
      );
      return data.fact;
    },
  });
}
