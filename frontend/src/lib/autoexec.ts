/**
 * 自动执行开关的展示口径（与后端 `agent.autoexec_enabled` 同义）。
 *
 * 关着时平台唤醒（held）不代下单，owner 直接指令（full）与撤单不受影响；
 * 文案把这两个例外都写出来，避免用户以为关了就连手动交易也不能做。
 */
export const AUTOEXEC_ON_HELP =
  "平台可在唤醒中按其打法下单（仍受 L1/L2 档位与风控额度约束）";
export const AUTOEXEC_OFF_HELP = "平台只提醒不下单；你手动让它动手仍可执行";

export function autoexecHelpText(enabled: boolean): string {
  return enabled ? AUTOEXEC_ON_HELP : AUTOEXEC_OFF_HELP;
}

export function autoexecBadgeLabel(enabled: boolean): "开" | "关" {
  return enabled ? "开" : "关";
}
