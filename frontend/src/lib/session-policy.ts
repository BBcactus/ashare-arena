/**
 * 会话策略表单的纯校验：组件与 node 测试共用，避免「UI 能选到非法值、服务端静默改回」。
 *
 * 服务端仍会再收口一次（`normalize_policy`）；这里只负责在发请求前给人明确反馈，
 * 尤其是 idle 模式没有窗口时不能假装保存成功。
 */
import type { SessionPolicySettings } from "@/lib/agent-types";

export const MAX_IDLE_MINUTES = 7 * 24 * 60;

export function validateSessionPolicy(
  policy: Pick<SessionPolicySettings, "mode" | "idle_minutes">,
): string | null {
  if (policy.mode !== "continuous" && policy.mode !== "daily" && policy.mode !== "idle") {
    return "会话重建时机无效，请重新选择";
  }
  if (policy.mode !== "idle") return null;
  const minutes = policy.idle_minutes;
  if (!Number.isInteger(minutes) || minutes <= 0) {
    return "空闲窗口必须是大于 0 的整数分钟";
  }
  if (minutes > MAX_IDLE_MINUTES) {
    return `空闲窗口不能超过 7 天（${MAX_IDLE_MINUTES} 分钟）`;
  }
  return null;
}

/** 只比较表单可编辑字段，忽略服务端回填的 effective 等只读字段。 */
export function sameSessionPolicy(
  a: Pick<SessionPolicySettings, "mode" | "idle_minutes" | "rotate_tokens" | "handoff_turns">,
  b: Pick<SessionPolicySettings, "mode" | "idle_minutes" | "rotate_tokens" | "handoff_turns">,
): boolean {
  return (
    a.mode === b.mode &&
    a.idle_minutes === b.idle_minutes &&
    a.rotate_tokens === b.rotate_tokens &&
    a.handoff_turns === b.handoff_turns
  );
}
