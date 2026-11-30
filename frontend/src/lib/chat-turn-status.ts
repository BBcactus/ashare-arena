import type { ActiveTurnFact } from "./agent-types.ts";
import type { TurnStreamState } from "./turn-events.ts";
import { elapsedSecondsSince, formatDurationSeconds } from "./time.ts";

/** 已认领后连续多久没有 turn 事件，才提示可能卡住。 */
export const TURN_STALL_THRESHOLD_MS = 60_000;

export interface ChatTurnStatus {
  claimed: boolean;
  stalled: boolean;
  label: string;
  detail: string;
}

/**
 * 流式气泡的三态口径。
 *
 * `/chat/active-turn` 只返回 `run_record.state=running` 的轮次，所以同 batch 命中就是
 * 服务端的「已认领」事实；未命中时不允许仅凭本地计时猜测卡住。
 */
export function chatTurnStatus(
  stream: TurnStreamState,
  activeTurn: ActiveTurnFact | null,
  nowMs: number
): ChatTurnStatus {
  const running = stream.status === "streaming" || stream.status === "cancelling";
  const claimed =
    running &&
    stream.batchId !== null &&
    activeTurn?.batch_id === stream.batchId;

  if (!claimed) {
    return {
      claimed: false,
      stalled: false,
      label: stream.progress ?? "等待 agent 认领",
      detail: stream.progress ?? "等待 agent 认领",
    };
  }

  const elapsedSeconds = elapsedSecondsSince(activeTurn.started_at, nowMs);
  const elapsed =
    elapsedSeconds === null ? "" : `（已跑 ${formatDurationSeconds(elapsedSeconds)}）`;
  const idleMs = stream.lastEventAt
    ? Math.max(0, nowMs - stream.lastEventAt)
    : 0;

  return {
    claimed: true,
    stalled: idleMs >= TURN_STALL_THRESHOLD_MS,
    label:
      stream.status === "cancelling"
        ? "正在中断…"
        : `agent 正在处理${elapsed}`,
    // 发消息时落的 ack 可能比 active-turn 轮询活得更久；同 batch 已认领后必须压掉。
    detail:
      stream.progress?.includes("等待 agent 认领") === true
        ? "思考中…"
        : (stream.progress ?? "思考中…"),
  };
}
