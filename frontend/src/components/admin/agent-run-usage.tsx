/**
 * 运行详情里的「Token 用量」区块。
 *
 * 独立成组件是为了能像 `AdminAgentToolsTab` 一样用 node:test + SSR
 * 直接断言展示口径（未计量 / 未提供 vs 实测数字），不用起浏览器或连真库。
 * 这里只做展示：字段全部来自服务端，不补 0、不推断。
 */
import { RecordField, RecordSection, formatRecordTime } from "@/components/agents/agent-record-sheet";
import type { AdminAgentRun, AdminAgentTokenBreakdown } from "@/lib/admin-api";
import { cacheHitRate } from "@/lib/agent-usage";
import { formatAmountShort, formatRatioPct } from "@/lib/format";

export function AdminAgentTokenBreakdownView({ usage, measuredRuns }: { usage: AdminAgentTokenBreakdown; measuredRuns: number }) {
  const hitRate = measuredRuns > 0 ? cacheHitRate(usage) : null;
  return (
    <div className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm">
      {([
        ["token_input", "输入（不含缓存）"], ["token_output", "输出"],
        ["token_cache_read", "缓存读取"], ["token_cache_write", "缓存写入"],
      ] as const).map(([key, label]) => (
        <div key={key}>
          <div className="text-xs text-muted-foreground">{label}</div>
          <div className="tabular-nums" title={usage[key]?.toLocaleString("zh-CN")}>
            {measuredRuns > 0 && usage[key] != null ? formatAmountShort(usage[key]) : "—"}
          </div>
        </div>
      ))}
      <div>
        <div className="text-xs text-muted-foreground">缓存命中率</div>
        <div className="tabular-nums">{hitRate == null ? "—" : formatRatioPct(hitRate, 1, false)}</div>
      </div>
      <p className="col-span-2 text-xs text-muted-foreground">仅统计实测用量；命中率 = 缓存读取 ÷（输入 + 缓存读取 + 缓存写入）。</p>
    </div>
  );
}

/** 运行账列表「耗词」列：未计量但已按预算估算入账时标出「估算」，不把缺失写成 0。 */
export function AdminAgentRunTokenCell({ run }: { run: AdminAgentRun }) {
  const value = run.token_used;
  if (value == null) return <>—</>;
  if (run.token_measured) return <>{value}</>;
  if (value <= 0) return <>—</>;
  return (
    <span title="未计量：按预算估算入账（非实测）">
      {value}
      <span className="ml-1 text-xs text-muted-foreground">估算</span>
    </span>
  );
}

export function AdminAgentRunUsage({ run }: { run: AdminAgentRun }) {
  return (
    <RecordSection title="Token 用量">
      <RecordField label="计入预算">{formatAmountShort(run.token_billed)}</RecordField>
      <RecordField label="计量方式">{run.token_measured ? "实测" : "未计量（预算按估算入账）"}</RecordField>
      <RecordField label="用量来源" mono>{run.usage_source || "未提供"}</RecordField>
      <RecordField label="上下文用量">
        {run.context_used != null && run.context_size != null
          ? `${run.context_used.toLocaleString("zh-CN")} / ${run.context_size.toLocaleString("zh-CN")}`
          : "未提供"}
      </RecordField>
      <RecordField label="上下文来源" mono>{run.context_source || "未提供"}</RecordField>
      <RecordField label="上下文时间">{run.context_updated_at != null ? formatRecordTime(run.context_updated_at) : "未提供"}</RecordField>
      {run.state === "running" ? <RecordField label="进行中累计">{run.token_live == null ? "—" : formatAmountShort(run.token_live)}</RecordField> : null}
      <AdminAgentTokenBreakdownView usage={run} measuredRuns={run.token_measured ? 1 : 0} />
    </RecordSection>
  );
}
