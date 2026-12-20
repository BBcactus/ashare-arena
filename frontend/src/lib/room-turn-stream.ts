/**
 * 群聊 room 的轮次流订阅（`docs/chat-ui.md` §3.3）。
 *
 * 为什么能纯前端做：`GET /api/v1/turns/{batch_id}/events` 的 `require_agent`
 * 支持「用户 JWT + `X-Arena-Agent` 选一个自己名下的 agent」（`identity/api/deps.py`），
 * 房间里的 agent 又都是房主名下的，所以前端拿着登录态就能按 batch 回放 turn 事件，
 * 不需要为房间另造一个「进行中 turn」聚合端点。
 *
 * 一个房间可能同时有多条流（多个 agent 被 @），这里用一张 `batch_id → 状态` 的表统一
 * 管理：状态归约复用单聊的 `applyTurnEvent`（纯函数），渲染侧按「消息是否已物化」交棒。
 */
import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import type { RoomTurnTarget } from "@/lib/room-turn-targets";
import { invalidateTurnFinishedQueries } from "@/lib/turn-finish-invalidation";
import { streamTurnEvents } from "@/lib/turn-stream";
import { applyTurnEvent, createTurnState } from "@/lib/turn-events";
import type { TurnStreamState } from "@/lib/turn-events";

/**
 * 连上流之后多久没有任何事件，就判定这一轮没跑起来。
 *
 * 被 @ 的 agent 可能离线 / 没认领唤醒，`/turns/{id}/events` 会一直挂着等（只发心跳），
 * 不设上限的话占位气泡会永远转圈。超时后按失败收尾，用户至少知道「没响应」。
 */
export const ROOM_TURN_IDLE_MS = 90_000;

/**
 * 订阅一批房间轮次。
 *
 * @param scopeKey 房间 id：换房时断开旧流、清空状态
 * @param targets  需要回放的 batch（去重后的稳定数组，调用方用 `useMemo`）
 * @returns `batch_id → 轮次状态`（已结束的也留着，供消息行渲染思考/工具/用量）
 */
export function useRoomTurnStreams(
  scopeKey: string | number,
  targets: ReadonlyArray<RoomTurnTarget>,
): ReadonlyMap<string, TurnStreamState> {
  const [states, setStates] = useState<ReadonlyMap<string, TurnStreamState>>(
    () => new Map(),
  );
  const qc = useQueryClient();
  const controllersRef = useRef(new Map<string, AbortController>());
  const finishedRef = useRef(new Set<string>());
  const scopeRef = useRef(scopeKey);

  // 换房：旧流全部断开、状态清空；下一跳 effect 按新房目标重挂
  useEffect(() => {
    if (scopeRef.current === scopeKey) return;
    scopeRef.current = scopeKey;
    for (const controller of controllersRef.current.values()) controller.abort();
    controllersRef.current.clear();
    finishedRef.current.clear();
    setStates(new Map());
  }, [scopeKey]);

  // 目标变化：给还没开过流的 batch 挂一条 SSE（同一 batch 只挂一次）
  useEffect(() => {
    const controllers = controllersRef.current;
    const finished = finishedRef.current;
    for (const target of targets) {
      const { batchId, agentId } = target;
      if (!batchId || !agentId) continue;
      if (finished.has(batchId) || controllers.has(batchId)) continue;

      const controller = new AbortController();
      controllers.set(batchId, controller);
      let lastEventAt = Date.now();
      let idle: number | undefined;
      let settled = false;

      const patch = (next: Partial<TurnStreamState>) => {
        setStates((prev) => {
          const current = prev.get(batchId);
          if (!current) return prev;
          const updated = new Map(prev);
          updated.set(batchId, { ...current, ...next });
          return updated;
        });
      };
      const settle = (next: Partial<TurnStreamState>) => {
        if (settled) return;
        settled = true;
        finished.add(batchId);
        controllers.delete(batchId);
        if (idle !== undefined) window.clearInterval(idle);
        controller.abort();
        patch(next);
        // 流断了/超时也算终态：让消息与模型选择从服务端重新收敛（群聊 item 561 口径）
        invalidateTurnFinishedQueries(qc, agentId);
      };

      // 重新挂流时从空状态开始：`delta` 是增量拼接，残留旧正文会重复
      setStates((prev) => {
        const updated = new Map(prev);
        updated.set(batchId, createTurnState(batchId, Date.now()));
        return updated;
      });

      idle = window.setInterval(() => {
        if (Date.now() - lastEventAt < ROOM_TURN_IDLE_MS) return;
        settle({
          status: "error",
          error: "agent 没有响应（可能已离线）",
          progress: null,
        });
      }, 5_000);

      void streamTurnEvents(batchId, {
        signal: controller.signal,
        agentId,
        onEvent: (event) => {
          lastEventAt = Date.now();
          setStates((prev) => {
            const current = prev.get(batchId);
            if (!current) return prev;
            const updated = new Map(prev);
            updated.set(batchId, applyTurnEvent(current, event, Date.now()));
            return updated;
          });
          if (
            event.kind === "done" ||
            event.kind === "error" ||
            event.kind === "end"
          ) {
            finished.add(batchId);
            controllers.delete(batchId);
            if (idle !== undefined) window.clearInterval(idle);
            controller.abort();
            // 群聊同样在终态刷新消息 / 活跃状态 / 该 agent 的模型选择
            invalidateTurnFinishedQueries(qc, agentId);
          }
        },
      }).catch((error: unknown) => {
        if (controller.signal.aborted) return;
        settle({
          status: "error",
          error: error instanceof Error ? error.message : "思考流连接中断",
          progress: null,
        });
      });
    }
  }, [qc, targets]);

  // 卸载：断掉所有流（已完成集合保留，重挂时不会重复回放终态轮次）
  useEffect(() => {
    const controllers = controllersRef.current;
    return () => {
      for (const controller of controllers.values()) controller.abort();
      controllers.clear();
    };
  }, []);

  return states;
}
