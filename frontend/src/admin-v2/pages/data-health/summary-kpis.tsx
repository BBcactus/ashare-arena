/**
 * 数据健康摘要 3 数字（正常 / 告警 / 异常）。
 *
 * 口径写在 KpiCard 的 hint 里：按表计数，不是异常条数（旧页只有数字和标签，
 * 看的人容易把「异常 2」当成 2 条异常）。口径定义在 model.ts，SSR 测试直接断言。
 */
import type { AdminDataHealthSeverity } from "@/lib/admin-api";
import { KpiCard } from "../../ui/kpi-card";
import { SUMMARY_KPIS } from "./model";

export function SummaryKpis({
  summary,
}: {
  readonly summary: Record<AdminDataHealthSeverity, number>;
}) {
  return (
    <section
      data-slot="data-health-summary"
      aria-label="检查摘要"
      className="grid gap-4 sm:grid-cols-3"
    >
      {SUMMARY_KPIS.map((item) => (
        <KpiCard
          key={item.key}
          label={item.label}
          value={summary[item.key] ?? 0}
          unit="张表"
          tone={item.tone}
          hint={item.hint}
        />
      ))}
    </section>
  );
}
