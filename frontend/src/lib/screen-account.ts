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

export interface ScreenMatchSummary {
  metricCount: number;
  accountRuleCount: number;
  accountRulePassed: number;
  label: string;
  mobileMetric: string;
  mobileAccount: string;
}

/**
 * 结果行的「为什么入选」读数：指标条件命中与账户规则通过分开写，
 * 避免只有账户条件过滤时显示「命中 0 条」被误读成不符合。
 */
export function screenMatchSummary(item: {
  matched?: unknown[] | null;
  account_constraints?: { passed?: boolean | null }[] | null;
}): ScreenMatchSummary {
  const metricCount = item.matched?.length ?? 0;
  const rules = item.account_constraints ?? [];
  const accountRuleCount = rules.length;
  const accountRulePassed = rules.filter((rule) => rule.passed !== false).length;
  const allPassed = accountRuleCount > 0 && accountRulePassed === accountRuleCount;
  let label: string;
  if (metricCount > 0 && accountRuleCount > 0) {
    label = allPassed
      ? `指标条件 ${metricCount} 条 · 账户规则已通过`
      : `指标条件 ${metricCount} 条 · 账户规则 ${accountRulePassed}/${accountRuleCount} 通过`;
  } else if (accountRuleCount > 0) {
    label = allPassed
      ? "账户规则已通过"
      : `账户规则 ${accountRulePassed}/${accountRuleCount} 通过`;
  } else if (metricCount > 0) {
    label = `指标条件 ${metricCount} 条`;
  } else {
    label = "无条件（全量）";
  }
  const mobileMetric = `${metricCount} 条`;
  const mobileAccount =
    accountRuleCount === 0
      ? "未套用"
      : allPassed
        ? `已通过 ${accountRulePassed} 条`
        : `${accountRulePassed}/${accountRuleCount} 条通过`;
  return {
    metricCount,
    accountRuleCount,
    accountRulePassed,
    label,
    mobileMetric,
    mobileAccount,
  };
}
