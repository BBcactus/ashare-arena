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
 * 轮次序号文案：`1` → 「第 1 轮」。
 *
 * 老后端没有 `turn_index` 字段（`undefined`）、没有在跑的轮（`null`）或脏值
 * （0 / 负数 / 小数）时返回 `null`，退化为不带轮次——不能把「第 undefined 轮」画给用户。
 */
function turnOrdinal(turnIndex: number | null | undefined): string | null {
  if (
    typeof turnIndex !== "number" ||
    !Number.isInteger(turnIndex) ||
    turnIndex < 1
  ) {
    return null;
  }
  return `第 ${turnIndex} 轮`;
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
    elapsedSeconds === null
      ? null
      : `已跑 ${formatDurationSeconds(elapsedSeconds)}`;
  // 轮次号与耗时都可能缺：拼出来是「（第 3 轮，已跑 12 秒）」「（第 3 轮）」「（已跑 12 秒）」
  const suffixParts = [turnOrdinal(activeTurn.turn_index), elapsed].filter(
    (part): part is string => part !== null
  );
  const suffix = suffixParts.length ? `（${suffixParts.join("，")}）` : "";
  const idleMs = stream.lastEventAt
    ? Math.max(0, nowMs - stream.lastEventAt)
    : 0;

  return {
    claimed: true,
    stalled: idleMs >= TURN_STALL_THRESHOLD_MS,
    label:
      stream.status === "cancelling"
        ? `正在中断…${suffix}`
        : `agent 正在处理${suffix}`,
    // 发消息时落的 ack 可能比 active-turn 轮询活得更久；同 batch 已认领后必须压掉。
    detail:
      stream.progress?.includes("等待 agent 认领") === true
        ? "思考中…"
        : (stream.progress ?? "思考中…"),
  };
}
