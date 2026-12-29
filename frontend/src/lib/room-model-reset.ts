/**
 * 群聊失败行（历史消息 `sender_id` / 未物化流式占位 `agentId`）共享的
 * 「恢复跟随本地默认」参数收窄（纯函数，`room-model-reset.test.ts` 覆盖）。
 *
 * 模型覆盖是 agent 级：同一群里多个 agent 的失败行各自只绑定自己的 agent id，
 * 清除中的加载态与清除失败错误也只回显给对应 agent 的行，不串到别的成员。
 */
import type { AgentId } from "./identity-ids";

export interface RoomModelResetError {
  agentId: string;
  message: string;
}

export interface RoomModelResetProps {
  onResetModelOverride?: () => void;
  resettingModelOverride: boolean;
  resetModelOverrideError: string | null;
}

export function roomModelResetProps(
  agentId: string | null | undefined,
  onReset: ((agentId: AgentId) => void) | undefined,
  resettingAgentId: string | null | undefined,
  error: RoomModelResetError | null | undefined,
): RoomModelResetProps {
  const id = (agentId ?? "").trim();
  if (!id || !onReset) {
    return { resettingModelOverride: false, resetModelOverrideError: null };
  }
  return {
    onResetModelOverride: () => onReset(id),
    resettingModelOverride: resettingAgentId === id,
    resetModelOverrideError: error?.agentId === id ? error.message : null,
  };
}
