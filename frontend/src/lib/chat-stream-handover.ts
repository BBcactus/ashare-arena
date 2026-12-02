/**
 * 流式气泡 ↔ 落库气泡的交接口径（纯函数，`chat-stream-handover.test.ts` 覆盖）。
 *
 * **现场**（owner 2026-12-02）：「思考，和工具调用结束后，本来显示正文的，突然消失
 * 看不到正文，刷新一下才出现正文。」
 *
 * **为什么**：绝大多数轮次里服务端没有 `text`/`delta` 事件，正文只存在于
 * `done.payload.text`（见 `docs/changelog.md` 的 turn 事件记录与实库核对）。旧的显隐
 * 条件在 `done` 到达那一刻就把整块流式气泡摘掉（只有 `done && partial` 留），而落库
 * 消息要等 `/chat/messages` 下一次轮询才进 `items`——这段时间页面上既没有流式气泡、
 * 也没有落库气泡：正文连同思考块、工具卡一起消失。刷新时首屏直接读 `/chat/messages`，
 * 落库气泡一次到位，所以「刷新一下就有了」。
 *
 * 规则唤醒轮还多一层：`/chat/active-turn` 在轮次结束的下一跳就回 `null`，
 * `activeBatchId` 变空后流式气泡连归属都没有，`done` 已拿到的正文也没机会显示。
 *
 * **口径**：交接看数据，不看状态——只要这一轮的 agent 气泡还没落库，流式气泡就一直
 * 顶着（`done` 也算），落库那一刻才退场；终态 `done` 时允许沿用 stream 自己的
 * `batchId` 收尾，避免 `activeBatchId` 先一步变空。`error` 仍然让位给 `TurnFailureRow`
 * （那里渲染半截正文 + 可展开的原始原因，见 `lib/chat-failed-turn.ts`）。
 */
import type { ChatMessage } from "./agent-types.ts";
import type { TurnStreamStatus } from "./turn-events.ts";

/** 流式气泡该用哪个 batch 的状态、要不要渲染。 */
export interface StreamTail {
  /** 流式气泡归属的 batch；`null` = 这一帧不渲染流式气泡 */
  batchId: string | null;
  /** 这一轮的 agent 气泡已经落库（调用方据此决定不再用流式内容顶上） */
  materialized: boolean;
  /** 要不要渲染流式气泡 */
  visible: boolean;
}

export interface StreamTailInput {
  /** `deriveChatTurns` 派生的当前轮 batch（本地发过 = 那一轮；否则服务端 active-turn） */
  activeBatchId: string | null;
  /** 事件流状态属于哪个 batch（换 batch 的瞬间 effect 还没重跑，靠它挡住上一轮的终态） */
  streamBatchId: string | null;
  streamStatus: TurnStreamStatus;
  /** stream 里还有没有可看的东西（正文 / 思考 / 工具卡 / 未知事件） */
  hasContent: boolean;
  /** 已落库消息，只看 `role` 与 `batch_id` */
  items: ReadonlyArray<Pick<ChatMessage, "role" | "batch_id">>;
}

/** 流式气泡归属：有 activeBatchId 就只认它，否则用已终态的 stream batch 收尾。 */
function pickBatch({
  activeBatchId,
  streamBatchId,
  streamStatus,
}: Pick<StreamTailInput, "activeBatchId" | "streamBatchId" | "streamStatus">): string | null {
  if (activeBatchId !== null) {
    // 新 batch 刚开、事件流还没重订的这一帧，stream 里是上一轮的终态：不能串味
    return streamBatchId === activeBatchId ? activeBatchId : null;
  }
  // 规则唤醒轮结束：active-turn 回 null 比落库消息早一步，终态这一帧靠 stream 自己兜住
  return streamStatus === "done" ? streamBatchId : null;
}

/** 这一轮还有没有内容可看（有正文不该因为状态翻转而消失，见文件头）。 */
export function streamTail(input: StreamTailInput): StreamTail {
  const batchId = pickBatch(input);
  if (batchId === null) return { batchId: null, materialized: false, visible: false };

  const materialized = input.items.some(
    (item) => item.role === "agent" && item.batch_id === batchId
  );
  const live =
    input.streamStatus === "streaming" || input.streamStatus === "cancelling";
  // `error` 交给 TurnFailureRow；`done` 只要还没落库就继续顶着，落库了才交棒
  const visible =
    !materialized &&
    input.streamStatus !== "error" &&
    (live || input.hasContent);
  return { batchId, materialized, visible };
}
