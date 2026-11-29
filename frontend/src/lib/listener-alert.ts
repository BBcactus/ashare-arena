import type { AgentId } from "@/lib/identity-ids";
/**
 * 执行端失联的展示口径（item 204）。
 *
 * 只做两件事：把 `listener_state === "lost"` 的 agent 挑出来，以及把「静默多久 / 还能不能
 * 等自愈」翻成人话。判定本身在后端（`presence.classify_listener`），前端不再算一遍阈值——
 * 两处各算一份，线上必然出现「后端说失联、前端说在线」的互相打脸。
 *
 * 为什么不把 `absent`（从没心跳过）也报出来：那是「没装好/没起过」，属于接入流程，
 * 挂在对话页顶上会天天红；这类问题在 agent 详情里看得到（`online: false`）。
 */
import type { MyAgent } from "@/lib/user-auth";
// 相对导入 + 显式 .ts：本模块被 `node --test` 直接跑（没有 vite 别名）
import { formatBeijingTime } from "./time.ts";

export type ListenerState = "online" | "stale" | "lost" | "absent";

export interface ListenerAlert {
  agentId: AgentId;
  name: string;
  /** 「最后心跳 11-25 00:02:55」里的时刻；从没有心跳时是 `null` */
  lastSeenAt: string | null;
  /** 「静默 47 分钟」 */
  silentText: string;
  /** 看门狗还指望得上（false）还是得人上手（true） */
  needManual: boolean;
}

/** 秒 → 「47 分钟」。超过一天不再给分钟数，那种情况人已经不靠这个数字判断了。 */
export function formatSilent(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "未知时长";
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total} 秒`;
  if (total < 3600) return `${Math.floor(total / 60)} 分钟`;
  if (total < 86_400) {
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    return minutes ? `${hours} 小时 ${minutes} 分钟` : `${hours} 小时`;
  }
  return `${Math.floor(total / 86_400)} 天`;
}

export function buildListenerAlerts(agents: MyAgent[]): ListenerAlert[] {
  const alerts: ListenerAlert[] = [];
  for (const agent of agents) {
    if (agent.listener_state !== "lost") continue;
    if (agent.deleted_at) continue;
    alerts.push({
      agentId: agent.agent_id,
      name: agent.name,
      lastSeenAt: agent.last_seen_at ?? null,
      silentText: formatSilent(agent.listener_silent_seconds),
      needManual: Boolean(agent.listener_need_manual),
    });
  }
  // 需要人的排在前面：红条按顺序读，最该动手的那条要先看到
  return alerts.sort((a, b) => Number(b.needManual) - Number(a.needManual));
}

/** 「最后心跳 11-25 00:02:55」——时间给到秒，人对「是刚才还是昨晚」很敏感。 */
export function lastSeenLabel(alert: ListenerAlert): string {
  if (!alert.lastSeenAt) return "从没收到心跳";
  return `最后心跳 ${formatBeijingTime(alert.lastSeenAt, { date: true, seconds: true })}`;
}

/** 红条右侧那半句：说清「平台做过什么」和「现在该不该人动手」。 */
export function recoveryLabel(alert: ListenerAlert): string {
  return alert.needManual ? "需要人工处理" : "已尝试自动恢复";
}

/** 一行标题：一个 agent 用名字，多个用数量（名字多了红条会换行到没地方）。 */
export function alertHeadline(alerts: ListenerAlert[]): string {
  if (alerts.length === 0) return "";
  const names = alerts.map((a) => a.name);
  if (names.length <= 2) return `执行端失联：${names.join("、")}`;
  return `执行端失联：${names[0]} 等 ${names.length} 个 agent`;
}
