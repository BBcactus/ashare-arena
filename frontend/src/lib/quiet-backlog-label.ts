/**
 * 静默期事件在订阅详情里的补看说明（纯函数，零依赖，方便 `node --test` 直接跑）。
 *
 * 两个分支是不同的状态，不能合并成一句糊过去：有 `backlog_delivered_at` 说明这条
 * 未读已经被某次普通唤醒带出去过（agent 真看到了），没有则还在等下一次唤醒。
 * 时间格式化由调用方注入，避免这里再引一份时区口径。
 */
export function quietBacklogDeliveryLabel(
  backlogDeliveredAt: string | null | undefined,
  formatTime: (value: string) => string,
): string {
  // 前缀跟着状态走：已送达还写「静默期未读」自相矛盾（用户会以为没补看）。
  return backlogDeliveredAt
    ? `静默期跳过 · 已在 ${formatTime(backlogDeliveredAt)} 随唤醒补看`
    : "静默期未读 · 待静默结束后的下一次普通唤醒补看";
}
