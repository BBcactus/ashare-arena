/**
 * 群聊的查询层（TanStack Query）：房间列表 / 房间消息 / 发消息。
 *
 * 消息用轮询而不是 SSE：房间是「多 agent 各写各的」，轮询 3s 足够，
 * 也不会在多个 listener 同时回复时把连接数打爆（`docs/agent-lifecycle.md` §7.5）。
 */
import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";

import { apiGet, apiPost } from "@/lib/api";
import type {
  ChatRoom,
  RoomListResult,
  RoomMessagesResult,
  SendRoomMessageResult,
} from "@/lib/room-types";

const ROOMS_KEY = ["rooms"] as const;

export function useRooms(): UseQueryResult<RoomListResult> {
  return useQuery({
    queryKey: ROOMS_KEY,
    // 后端信封里是 `{fact}`（`docs/architecture.md` 的 fact/gap/evidence）
    queryFn: async () => (await apiGet<{ fact: RoomListResult }>("/rooms")).fact,
    staleTime: 15_000,
  });
}

export function useCreateRoom() {
  const qc = useQueryClient();
  return useMutation<ChatRoom, Error, { name: string; agentIds: number[] }>({
    mutationFn: ({ name, agentIds }) =>
      apiPost<{ fact: ChatRoom }>("/rooms", { name, agent_ids: agentIds }).then(
        (data) => data.fact
      ),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ROOMS_KEY });
    },
  });
}

export function useRoomMessages(roomId: number | null): UseQueryResult<RoomMessagesResult> {
  return useQuery({
    queryKey: ["rooms", roomId, "messages"],
    queryFn: async () =>
      (await apiGet<{ fact: RoomMessagesResult }>(`/rooms/${roomId}/messages`, { limit: 200 }))
        .fact,
    enabled: roomId !== null,
    // agent 的回复由 listener 异步回灌，轮询比 SSE 简单且不会漏
    refetchInterval: 3000,
    staleTime: 0,
  });
}

export function useSendRoomMessage(roomId: number | null) {
  const qc = useQueryClient();
  return useMutation<
    SendRoomMessageResult,
    Error,
    { content: string; clientMessageId: string }
  >({
    mutationFn: ({ content, clientMessageId }) =>
      apiPost<{ fact: SendRoomMessageResult }>(`/rooms/${roomId}/messages`, {
        content,
        client_message_id: clientMessageId,
      }).then((data) => data.fact),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["rooms", roomId, "messages"] });
    },
  });
}
