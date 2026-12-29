/** 群聊回复规则的人话文案（I28）：群头和群管理共用一套，避免两处说法漂移。 */
export type RoomReplyMode = "mention" | "digest";

const DIGEST_TIERS = [
  { seconds: 600, label: "10 分钟" },
  { seconds: 3600, label: "1 小时" },
] as const;

export function digestTierLabel(seconds: number): string {
  return DIGEST_TIERS.find((tier) => tier.seconds === seconds)?.label ?? `${seconds} 秒`;
}

/** 紧凑标签：手机群头也放得下，同时保留「免 @」和时长两个关键信息。 */
export function replyRuleLabel(mode: RoomReplyMode, digestWindowSeconds: number): string {
  return mode === "digest" ? `免 @ · ${digestTierLabel(digestWindowSeconds)}` : "仅 @";
}

/** 展开说明：只在 Tooltip / 读屏里用，不占群头空间。 */
export function replyRuleDescription(mode: RoomReplyMode, digestWindowSeconds: number): string {
  return mode === "digest"
    ? `免 @：消息按 ${digestTierLabel(digestWindowSeconds)} 合并成一条摘要；显式 @ 仍立即唤醒`
    : "仅显式 @ 到的 agent 会被唤醒";
}
