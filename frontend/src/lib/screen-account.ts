/**
 * 账户级选股约束（`require_limit_up_within`）的证据读数。
 * 纯函数：命中 / 完整无命中 / 资料不足三种结果各自说清窗口与缺失原因。
 */
import type { ScreenAccountLimitUpEvidence } from "./screen-types.ts";

export function accountLimitUpEvidenceText(ev: ScreenAccountLimitUpEvidence): string {
  const days = ev.days ?? 60;
  const minTimes = ev.min_times ?? 1;
  const prefix = `近 ${days} 个已结束交易日收盘涨停 ≥${minTimes} 次`;
  if (ev.passed === true || ev.status === "hit") {
    const hits = (ev.hit_dates ?? []).filter(Boolean);
    return `${prefix}：命中${hits.length ? `（${hits.join("、")}）` : ""}`;
  }
  const window =
    ev.window_start && ev.window_end ? `${ev.window_start}~${ev.window_end}` : "窗口";
  if (ev.failure_reason === "not_met" || ev.status === "complete_no_hit") {
    return `${prefix}：不符合，${window} 内完整无命中`;
  }
  const reason =
    ev.reason ||
    ev.gap ||
    (ev.insufficient_history ? "上市不足窗口长度" : "窗口内存在无法判定的交易日");
  return `${prefix}：待核实，${reason}`;
}
