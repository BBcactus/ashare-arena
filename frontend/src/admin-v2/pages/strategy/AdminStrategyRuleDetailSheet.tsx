/**
 * 管理后台 v2 · 策略规则详情抽屉（item 642，S4）。
 *
 * 只读查看某条规则的概览、版本 spec、回放门槛、影子进度、信号与统计；
 * 管理端可做的紧急操作只有暂停（撤未成交买单）与退役（整条规则），均走确认框 + 必填原因。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  getAdminStrategyRule,
  getAdminStrategyRuleGate,
  getAdminStrategyRuleShadow,
  getAdminStrategyRuleSignal,
  getAdminStrategyRuleStats,
  listAdminStrategyRuleSignals,
  pauseAdminStrategyRule,
  retireAdminStrategyRule,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatRatioPct, formatTradeTime } from "@/lib/format";
import {
  activeVersionsForDetail,
  adminPauseCallVersion,
  adminPauseImpact,
  adminPauseTarget,
  adminPauseVersionText,
  currentVersionFallback,
  pickVersionForDisplay,
} from "@/lib/strategy-rule-actions";
import {
  autoStopReasonLabel,
  moneyText,
  pnlText,
  ruleStatusLabel,
  ruleStatusTone,
  signalLegLabel,
  signalModeLabel,
  signalStatusLabel,
  signalStatusTone,
  unmetLabel,
} from "@/lib/strategy-rule-format";
import type {
  SignalDaySummary,
  StrategyRuleDetailFact,
  StrategyRuleVersion,
} from "@/lib/strategy-rule-types";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DetailSheet } from "../../ui/detail-sheet";
import { KeyValueList } from "../../ui/key-value-list";
import { ProgressMeter } from "../../ui/progress-meter";
import { StatusBadge } from "../../ui/status-badge";
import { EmptyState, ErrorState } from "../../ui/states";

const SIGNAL_PREVIEW_LIMIT = 20;

interface JsonBlockProps {
  readonly value: unknown;
  readonly label: string;
}

function JsonBlock({ value, label }: JsonBlockProps) {
  const text = React.useMemo(() => {
    if (value === undefined || value === null) return "—";
    try {
      return JSON.stringify(value, null, 2) ?? "—";
    } catch {
      return String(value);
    }
  }, [value]);
  return (
    <div className="space-y-1">
      <div className="text-xs font-medium text-muted-foreground">{label}</div>
      <pre
        aria-label={label}
        className="max-h-64 overflow-auto rounded-md border bg-muted/40 p-2 font-mono text-[11px] leading-relaxed"
      >
        {text}
      </pre>
    </div>
  );
}

function summaryNumbers(summary: SignalDaySummary | null | undefined) {
  const live = summary?.live ?? {
    claimed: 0,
    placed: 0,
    rejected: 0,
    error: 0,
    total: 0,
  };
  const shadow = summary?.shadow ?? { total: 0 };
  const legs = summary?.placed_legs ?? { b: 0, s: 0, x: 0 };
  return { live, shadow, legs };
}

export interface AdminStrategyRuleDetailSheetProps {
  readonly ruleId: number;
  readonly onClose: () => void;
}

export function AdminStrategyRuleDetailSheet({
  ruleId,
  onClose,
}: AdminStrategyRuleDetailSheetProps) {
  const [selectedVersion, setSelectedVersion] = React.useState<number | null>(null);
  const [selectedSignalId, setSelectedSignalId] = React.useState<number | null>(null);
  const [pending, setPending] = React.useState<"pause" | "retire" | null>(null);

  const detailQuery = useQuery({
    queryKey: qk.strategy.ruleDetail(ruleId),
    queryFn: () => getAdminStrategyRule(ruleId),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const detail: StrategyRuleDetailFact | null = detailQuery.data?.fact ?? null;
  const rule = detail?.rule ?? null;
  const version = pickVersionForDisplay(detail, selectedVersion);
  const versionNumber = version?.version ?? null;
  const isCurrentVersion =
    detail != null && versionNumber != null && versionNumber === detail.current_version;

  const gateQuery = useQuery({
    queryKey: [...qk.strategy.ruleDetail(ruleId), "gate", versionNumber],
    queryFn: () => getAdminStrategyRuleGate(ruleId, versionNumber as number),
    enabled: versionNumber !== null,
    retry: false,
    refetchOnWindowFocus: true,
  });
  const shadowQuery = useQuery({
    queryKey: [...qk.strategy.ruleDetail(ruleId), "shadow", versionNumber],
    queryFn: () => getAdminStrategyRuleShadow(ruleId, versionNumber as number),
    enabled: versionNumber !== null,
    retry: false,
    refetchOnWindowFocus: true,
  });
  const statsQuery = useQuery({
    queryKey: [...qk.strategy.ruleDetail(ruleId), "stats", versionNumber],
    queryFn: () => getAdminStrategyRuleStats(ruleId, versionNumber as number),
    enabled: versionNumber !== null,
    retry: false,
    refetchOnWindowFocus: true,
  });
  const signalsQuery = useQuery({
    queryKey: [...qk.strategy.ruleDetail(ruleId), "signals", versionNumber],
    queryFn: () =>
      listAdminStrategyRuleSignals(ruleId, versionNumber as number, {
        limit: SIGNAL_PREVIEW_LIMIT,
        offset: 0,
      }),
    enabled: versionNumber !== null,
    retry: false,
    refetchOnWindowFocus: true,
  });
  const signalQuery = useQuery({
    queryKey: [...qk.strategy.ruleDetail(ruleId), "signal", versionNumber, selectedSignalId],
    queryFn: () =>
      getAdminStrategyRuleSignal(
        ruleId,
        versionNumber as number,
        selectedSignalId as number,
      ),
    enabled: versionNumber !== null && selectedSignalId !== null,
    retry: false,
  });

  const pauseMutation = useAdminMutation<
    unknown,
    { ruleId: number; version: number; reason: string }
  >({
    mutationFn: (vars) =>
      pauseAdminStrategyRule(vars.ruleId, vars.version, {
        cancel_open_buys: true,
        reason: vars.reason,
      }),
    invalidates: () => [
      qk.strategy.ruleDetail(ruleId),
      qk.strategy.rules(),
      qk.strategy.ruleHealth(),
      qk.audit.all(),
      qk.overview(),
    ],
    successToast: () => "已紧急暂停并撤销未成交买单",
    toastOnError: false,
    onSuccess: () => setPending(null),
  });

  const retireMutation = useAdminMutation<
    unknown,
    { ruleId: number; reason: string }
  >({
    mutationFn: (vars) =>
      retireAdminStrategyRule(vars.ruleId, { confirm: true, reason: vars.reason }),
    invalidates: () => [
      qk.strategy.ruleDetail(ruleId),
      qk.strategy.rules(),
      qk.strategy.ruleHealth(),
      qk.audit.all(),
      qk.overview(),
    ],
    successToast: () => "已紧急退役该规则",
    toastOnError: false,
    onSuccess: () => setPending(null),
  });

  const close = React.useCallback(() => {
    if (pauseMutation.isPending || retireMutation.isPending) return;
    onClose();
  }, [onClose, pauseMutation.isPending, retireMutation.isPending]);

  const gate = gateQuery.data?.fact ?? null;
  const shadow = shadowQuery.data?.fact ?? null;
  const stats = statsQuery.data?.fact ?? null;
  const signals = signalsQuery.data?.fact ?? null;
  const signalDetail = signalQuery.data?.fact ?? null;
  const gateFallback = currentVersionFallback(
    versionNumber,
    detail?.current_version,
    detail?.replay_gate,
  );
  const shadowFallback = currentVersionFallback(
    versionNumber,
    detail?.current_version,
    detail?.shadow,
  );
  const observation = shadow?.observation ?? shadowFallback;
  const qualification = observation?.qualification ?? null;
  const binding = version?.binding ?? null;
  const currentGate = gate?.replay_gate ?? gateFallback;
  const detailStaleError = detailQuery.error && detail ? detailQuery.error : null;
  const gateStaleError = gateQuery.error && gate ? gateQuery.error : null;
  const shadowStaleError = shadowQuery.error && shadow ? shadowQuery.error : null;
  const statsStaleError = statsQuery.error && stats ? statsQuery.error : null;
  const signalsStaleError = signalsQuery.error && signals ? signalsQuery.error : null;
  const activeVersions = detail ? activeVersionsForDetail(detail.versions) : [];
  const pauseTarget = adminPauseTarget({ active_versions: activeVersions });
  const pauseVersion = adminPauseCallVersion(pauseTarget);

  const footer =
    rule && rule.status !== "retired" ? (
      <>
        {pauseTarget.kind !== "none" ? (
          <Button
            type="button"
            variant="outline"
            aria-label={`紧急暂停「${rule.name}」${adminPauseVersionText(pauseTarget)}`}
            onClick={() => setPending("pause")}
          >
            紧急暂停 {adminPauseVersionText(pauseTarget)}
          </Button>
        ) : null}
        <Button
          type="button"
          variant="destructive"
          aria-label={`紧急退役「${rule.name}」`}
          onClick={() => setPending("retire")}
        >
          紧急退役
        </Button>
      </>
    ) : undefined;

  return (
    <>
      <DetailSheet
        open
        onOpenChange={(next) => {
          if (!next) close();
        }}
        title={rule ? `${rule.name}` : "策略规则"}
        description={
          rule ? (
            <span className="font-mono">
              {rule.rule_key}#{rule.id} · v{rule.current_version}
            </span>
          ) : undefined
        }
        width="lg"
        footer={footer}
      >
        <DetailSheet.Body>
          {detailQuery.isLoading ? (
            <p className="text-xs text-muted-foreground">加载中…</p>
          ) : detailQuery.error && !detail ? (
            <ErrorState
              inline
              message={adminErrorMessage(detailQuery.error)}
              requestId={asyncErrorRequestId(detailQuery.error)}
              onRetry={() => void detailQuery.refetch()}
            />
          ) : !detail || !rule ? (
            <EmptyState
              inline
              message={detailQuery.data?.gap?.trim() || "未找到该策略规则"}
            />
          ) : (
            <>
              {detailStaleError ? (
                <div className="flex flex-wrap items-center gap-2">
                  <ErrorState
                    inline
                    message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(detailStaleError)}`}
                    requestId={asyncErrorRequestId(detailStaleError)}
                    onRetry={() => void detailQuery.refetch()}
                  />
                  <StatusBadge tone="warning">非最新</StatusBadge>
                </div>
              ) : null}
              <DetailSheet.Section title="概览">
                <div className="flex flex-wrap items-center gap-2">
                  <StatusBadge tone={ruleStatusTone(rule.status)}>
                    {ruleStatusLabel(rule.status)}
                  </StatusBadge>
                  {detail.auto_stop_reason ? (
                    <StatusBadge tone="danger">
                      {autoStopReasonLabel(detail.auto_stop_reason)}
                    </StatusBadge>
                  ) : null}
                  {detail.versions.length > 1 ? (
                    <Select
                      className="h-8 w-28"
                      aria-label="选择规则版本"
                      value={String(versionNumber ?? "")}
                      onChange={(event) => {
                        const next = Number(event.target.value);
                        setSelectedVersion(Number.isFinite(next) ? next : null);
                        setSelectedSignalId(null);
                      }}
                    >
                      {detail.versions.map((item) => (
                        <option key={item.version} value={item.version}>
                          v{item.version} · {ruleStatusLabel(item.status)}
                        </option>
                      ))}
                    </Select>
                  ) : null}
                </div>
                <KeyValueList
                  items={[
                    { label: "规则 id", value: rule.id, mono: true },
                    { label: "账户", value: rule.account_id, mono: true },
                    { label: "agent", value: rule.agent_id ?? "—", mono: true },
                    {
                      label: "当前版本",
                      value: versionNumber !== null ? `v${versionNumber}` : "—",
                    },
                    {
                      label: "创建",
                      value: `${formatTradeTime(rule.created_at)}（${rule.created_by_type}）`,
                    },
                    {
                      label: "最近更新",
                      value: formatTradeTime(rule.updated_at),
                    },
                    ...(detail.auto_stop_reason
                      ? [
                          {
                            label: "最近自动停用",
                            value: autoStopReasonLabel(detail.auto_stop_reason),
                          },
                        ]
                      : []),
                    ...(rule.retired_at
                      ? [{ label: "退役时间", value: formatTradeTime(rule.retired_at) }]
                      : []),
                  ]}
                />
              </DetailSheet.Section>

              <DetailSheet.Section title="版本与 spec">
                {version ? (
                  <VersionSpecSection
                    version={version}
                    binding={binding}
                    isCurrentVersion={isCurrentVersion}
                    currentVersion={detail.current_version}
                  />
                ) : (
                  <EmptyState inline message="该规则没有版本数据" />
                )}
              </DetailSheet.Section>

              <DetailSheet.Section title="回放门槛">
                {gateStaleError ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <ErrorState
                      inline
                      message={`刷新门槛失败，下面仍是上次的结果：${adminErrorMessage(gateStaleError)}`}
                      requestId={asyncErrorRequestId(gateStaleError)}
                      onRetry={() => void gateQuery.refetch()}
                    />
                    <StatusBadge tone="warning">非最新</StatusBadge>
                  </div>
                ) : null}
                {gateQuery.isLoading && !gate ? (
                  <p className="text-xs text-muted-foreground">加载中…</p>
                ) : gateQuery.error && !gate ? (
                  <ErrorState
                    inline
                    message={adminErrorMessage(gateQuery.error)}
                    requestId={asyncErrorRequestId(gateQuery.error)}
                    onRetry={() => void gateQuery.refetch()}
                  />
                ) : !gate || !gate.replay_gate ? (
                  <EmptyState
                    inline
                    message={gate?.gate_valid ? "尚未运行回放门槛" : (gateQuery.data?.gap?.trim() || "尚未运行回放门槛")}
                  />
                ) : (
                  <>
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <StatusBadge tone={gate.gate_valid ? "success" : "warning"}>
                        {gate.gate_valid ? "门槛有效" : "门槛无效"}
                      </StatusBadge>
                      <StatusBadge
                        tone={currentGate?.conclusion_allowed ? "success" : "warning"}
                      >
                        {currentGate?.conclusion_allowed ? "允许继续" : "未通过"}
                      </StatusBadge>
                      {currentGate?.reason_code ? (
                        <span className="font-mono text-muted-foreground">
                          {currentGate.reason_code}
                        </span>
                      ) : null}
                    </div>
                    <KeyValueList
                      items={[
                        {
                          label: "有效期至",
                          value: gate.gate_expires_at
                            ? formatTradeTime(gate.gate_expires_at)
                            : "—",
                        },
                        {
                          label: "交易日 / 退出笔数",
                          value: `${currentGate?.trading_days ?? "—"} / ${currentGate?.exit_count ?? "—"}`,
                        },
                        {
                          label: "缺失数据比例",
                          value: formatRatioPct(currentGate?.missing_data_ratio ?? null),
                        },
                        {
                          label: "引擎版本",
                          value: currentGate?.engine_version ?? "—",
                          mono: true,
                        },
                        {
                          label: "数据指纹",
                          value: currentGate?.data_fingerprint ?? "—",
                          mono: true,
                        },
                      ]}
                    />
                  </>
                )}
              </DetailSheet.Section>

              <DetailSheet.Section title="影子观察">
                {shadowStaleError ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <ErrorState
                      inline
                      message={`刷新影子状态失败，下面仍是上次的结果：${adminErrorMessage(shadowStaleError)}`}
                      requestId={asyncErrorRequestId(shadowStaleError)}
                      onRetry={() => void shadowQuery.refetch()}
                    />
                    <StatusBadge tone="warning">非最新</StatusBadge>
                  </div>
                ) : null}
                {shadowQuery.isLoading && !shadow ? (
                  <p className="text-xs text-muted-foreground">加载中…</p>
                ) : shadowQuery.error && !shadow ? (
                  <ErrorState
                    inline
                    message={adminErrorMessage(shadowQuery.error)}
                    requestId={asyncErrorRequestId(shadowQuery.error)}
                    onRetry={() => void shadowQuery.refetch()}
                  />
                ) : !observation ? (
                  <EmptyState inline message="尚无影子观察" />
                ) : (
                  <>
                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      <StatusBadge tone={observation.qualified ? "success" : "warning"}>
                        {observation.qualified ? "已达标" : "未达标"}
                      </StatusBadge>
                      {qualification?.unmet.map((code) => (
                        <StatusBadge key={code} tone="neutral">
                          {unmetLabel(code)}
                        </StatusBadge>
                      ))}
                    </div>
                    <div className="grid gap-3 sm:grid-cols-2">
                      <ProgressMeter
                        label={`覆盖 ${Math.round(observation.covered_seconds)}s / ${qualification?.min_covered_seconds ?? shadow?.thresholds.min_covered_seconds ?? 0}s`}
                        value={observation.covered_seconds}
                        max={Math.max(
                          qualification?.min_covered_seconds ??
                            shadow?.thresholds.min_covered_seconds ??
                            1,
                          1,
                        )}
                      />
                      <ProgressMeter
                        label={`评估 ${observation.evaluations} / ${qualification?.min_evaluations ?? shadow?.thresholds.min_evaluations ?? 0}`}
                        value={observation.evaluations}
                        max={Math.max(
                          qualification?.min_evaluations ??
                            shadow?.thresholds.min_evaluations ??
                            1,
                          1,
                        )}
                      />
                    </div>
                    <KeyValueList
                      items={[
                        {
                          label: "影子触发 / 今日",
                          value: `${observation.triggers} / ${observation.triggers_today}`,
                        },
                        {
                          label: "不变量错误",
                          value: observation.invariant_errors,
                        },
                        {
                          label: "最近评估",
                          value: observation.last_eval_at
                            ? formatTradeTime(observation.last_eval_at)
                            : "—",
                        },
                      ]}
                    />
                  </>
                )}
              </DetailSheet.Section>

              <DetailSheet.Section title="统计">
                {statsStaleError ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <ErrorState
                      inline
                      message={`刷新统计失败，下面仍是上次的结果：${adminErrorMessage(statsStaleError)}`}
                      requestId={asyncErrorRequestId(statsStaleError)}
                      onRetry={() => void statsQuery.refetch()}
                    />
                    <StatusBadge tone="warning">非最新</StatusBadge>
                  </div>
                ) : null}
                {statsQuery.isLoading && !stats ? (
                  <p className="text-xs text-muted-foreground">加载中…</p>
                ) : statsQuery.error && !stats ? (
                  <ErrorState
                    inline
                    message={adminErrorMessage(statsQuery.error)}
                    requestId={asyncErrorRequestId(statsQuery.error)}
                    onRetry={() => void statsQuery.refetch()}
                  />
                ) : !stats || stats.day_count === 0 ? (
                  <EmptyState
                    inline
                    message={statsQuery.data?.gap?.trim() || "所选区间内暂无统计"}
                  />
                ) : (
                  <>
                    <KeyValueList
                      items={[
                        {
                          label: "发单 / 拒单 / 影子",
                          value: `${stats.totals.signals.live.placed} / ${stats.totals.signals.live.rejected} / ${stats.totals.signals.shadow.total}`,
                        },
                        {
                          label: "成交（买 / 卖）",
                          value: `${stats.totals.fills.buy_count} / ${stats.totals.fills.sell_count}`,
                        },
                        {
                          label: "已实现盈亏",
                          value: pnlText(stats.totals.fills.realized_pnl),
                        },
                        {
                          label: "费用合计",
                          value: moneyText(stats.totals.fills.fee_total),
                        },
                      ]}
                    />
                    <div className="max-h-56 overflow-auto rounded-md border">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>日期</TableHead>
                            <TableHead className="text-right">评估</TableHead>
                            <TableHead className="text-right">发单</TableHead>
                            <TableHead className="text-right">拒单</TableHead>
                            <TableHead className="text-right">影子</TableHead>
                            <TableHead className="text-right">成交</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {stats.days.map((day) => {
                            const numbers = summaryNumbers(day.signals);
                            return (
                              <TableRow key={day.trade_date}>
                                <TableCell className="whitespace-nowrap tabular-nums">
                                  {day.trade_date}
                                </TableCell>
                                <TableCell className="text-right tabular-nums">
                                  {day.stats?.evaluations ?? "—"}
                                </TableCell>
                                <TableCell className="text-right tabular-nums">
                                  {numbers.live.placed}
                                </TableCell>
                                <TableCell className="text-right tabular-nums">
                                  {numbers.live.rejected}
                                </TableCell>
                                <TableCell className="text-right tabular-nums">
                                  {numbers.shadow.total}
                                </TableCell>
                                <TableCell className="text-right tabular-nums">
                                  {day.fills
                                    ? day.fills.buy_count + day.fills.sell_count
                                    : "—"}
                                </TableCell>
                              </TableRow>
                            );
                          })}
                        </TableBody>
                      </Table>
                    </div>
                  </>
                )}
              </DetailSheet.Section>

              <DetailSheet.Section title="信号">
                {signalsStaleError ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <ErrorState
                      inline
                      message={`刷新信号失败，下面仍是上次的结果：${adminErrorMessage(signalsStaleError)}`}
                      requestId={asyncErrorRequestId(signalsStaleError)}
                      onRetry={() => void signalsQuery.refetch()}
                    />
                    <StatusBadge tone="warning">非最新</StatusBadge>
                  </div>
                ) : null}
                {signalsQuery.isLoading && !signals ? (
                  <p className="text-xs text-muted-foreground">加载中…</p>
                ) : signalsQuery.error && !signals ? (
                  <ErrorState
                    inline
                    message={adminErrorMessage(signalsQuery.error)}
                    requestId={asyncErrorRequestId(signalsQuery.error)}
                    onRetry={() => void signalsQuery.refetch()}
                  />
                ) : !signals || signals.items.length === 0 ? (
                  <EmptyState
                    inline
                    message={signalsQuery.data?.gap?.trim() || "暂无信号"}
                  />
                ) : (
                  <div className="space-y-2">
                    <div className="max-h-64 overflow-auto rounded-md border">
                      <Table>
                        <TableHeader>
                          <TableRow>
                            <TableHead>时间</TableHead>
                            <TableHead>代码</TableHead>
                            <TableHead>腿/模式</TableHead>
                            <TableHead>状态</TableHead>
                            <TableHead className="text-right">参考价</TableHead>
                          </TableRow>
                        </TableHeader>
                        <TableBody>
                          {signals.items.map((item) => {
                            const active = selectedSignalId === item.id;
                            return (
                              <TableRow
                                key={item.id}
                                className={active ? "bg-muted/40" : undefined}
                                onClick={() => setSelectedSignalId(item.id)}
                              >
                                <TableCell className="whitespace-nowrap text-xs tabular-nums">
                                  <Button
                                    type="button"
                                    variant="link"
                                    size="sm"
                                    className="h-auto px-0 text-xs tabular-nums"
                                    aria-label={`查看信号 ${item.id} 详情`}
                                    onClick={(event) => {
                                      event.stopPropagation();
                                      setSelectedSignalId(item.id);
                                    }}
                                  >
                                    {formatTradeTime(item.as_of)}
                                  </Button>
                                </TableCell>
                                <TableCell className="font-mono text-xs">
                                  {item.code}
                                </TableCell>
                                <TableCell className="text-xs">
                                  {signalLegLabel(item.leg)} / {signalModeLabel(item.mode)}
                                </TableCell>
                                <TableCell>
                                  <span className="inline-flex flex-wrap items-center gap-1">
                                    <StatusBadge tone={signalStatusTone(item.status)}>
                                      {signalStatusLabel(item.status)}
                                    </StatusBadge>
                                    {item.reject_code ? (
                                      <span className="font-mono text-[11px] text-destructive">
                                        {item.reject_code}
                                      </span>
                                    ) : null}
                                  </span>
                                </TableCell>
                                <TableCell className="text-right text-xs tabular-nums">
                                  {item.ref_price ?? "—"}
                                </TableCell>
                              </TableRow>
                            );
                          })}
                        </TableBody>
                      </Table>
                    </div>
                    {signals.total > signals.items.length ? (
                      <p className="text-[11px] text-muted-foreground tabular-nums">
                        仅显示前 {signals.items.length} / {signals.total} 条
                      </p>
                    ) : null}
                    {selectedSignalId !== null ? (
                      <Card>
                        <CardContent className="space-y-2 p-3">
                          {signalQuery.isLoading ? (
                            <p className="text-xs text-muted-foreground">加载信号详情…</p>
                          ) : signalQuery.error ? (
                            <ErrorState
                              inline
                              message={adminErrorMessage(signalQuery.error)}
                              requestId={asyncErrorRequestId(signalQuery.error)}
                              onRetry={() => void signalQuery.refetch()}
                            />
                          ) : signalDetail ? (
                            <>
                              <KeyValueList
                                items={[
                                  {
                                    label: "信号",
                                    value: `#${signalDetail.signal.id}`,
                                    mono: true,
                                  },
                                  {
                                    label: "订单",
                                    value: signalDetail.signal.order_id ?? "—",
                                    mono: true,
                                  },
                                  {
                                    label: "拒因",
                                    value: signalDetail.reject_code ?? "—",
                                    mono: true,
                                  },
                                  {
                                    label: "as_of",
                                    value: formatTradeTime(signalDetail.as_of),
                                  },
                                ]}
                              />
                              <JsonBlock label="features" value={signalDetail.features} />
                              <JsonBlock label="snapshot" value={signalDetail.snapshot} />
                            </>
                          ) : (
                            <EmptyState inline message="信号详情不可用" />
                          )}
                        </CardContent>
                      </Card>
                    ) : null}
                  </div>
                )}
              </DetailSheet.Section>
            </>
          )}
        </DetailSheet.Body>
      </DetailSheet>

      <ConfirmDialog
        open={pending === "pause"}
        onOpenChange={(next) => {
          if (!next && !pauseMutation.isPending) setPending(null);
        }}
        title={
          rule && pauseTarget
            ? `紧急暂停「${rule.name}」${adminPauseVersionText(pauseTarget)}`
            : "紧急暂停"
        }
        impact={adminPauseImpact(pauseTarget)}
        confirmLabel="暂停并撤单"
        pendingLabel="暂停中…"
        tone="danger"
        requireReason
        reasonLabel="暂停原因"
        reasonMaxLength={500}
        reasonPlaceholder="为什么紧急暂停这条规则"
        isPending={pauseMutation.isPending}
        error={pauseMutation.isError ? adminErrorMessage(pauseMutation.error) : null}
        onConfirm={({ reason }) => {
          if (!rule || pauseVersion === null) return;
          pauseMutation.reset();
          pauseMutation.mutate({
            ruleId: rule.id,
            version: pauseVersion,
            reason,
          });
        }}
      />

      <ConfirmDialog
        open={pending === "retire"}
        onOpenChange={(next) => {
          if (!next && !retireMutation.isPending) setPending(null);
        }}
        title={rule ? `紧急退役「${rule.name}」` : "紧急退役"}
        impact={
          rule
            ? `退役整条规则为不可逆终态：所有版本停止运行并撤销未成交买单；已成交持仓保留。输入 rule_key「${rule.rule_key}」确认。`
            : ""
        }
        confirmLabel="退役"
        pendingLabel="退役中…"
        tone="danger"
        requireText={rule?.rule_key}
        requireReason
        reasonLabel="退役原因"
        reasonMaxLength={500}
        reasonPlaceholder="为什么紧急退役这条规则"
        isPending={retireMutation.isPending}
        error={retireMutation.isError ? adminErrorMessage(retireMutation.error) : null}
        onConfirm={({ reason }) => {
          if (!rule) return;
          retireMutation.reset();
          retireMutation.mutate({ ruleId: rule.id, reason });
        }}
      />
    </>
  );
}

interface VersionSpecSectionProps {
  readonly version: StrategyRuleVersion;
  readonly binding: {
    readonly trial_budget_id: number | null;
    readonly playbook_key: string | null;
    readonly playbook_version: number | null;
  } | null;
  readonly isCurrentVersion: boolean;
  readonly currentVersion: number;
}

function VersionSpecSection({
  version,
  binding,
  isCurrentVersion,
  currentVersion,
}: VersionSpecSectionProps) {
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 text-xs">
        <StatusBadge tone={ruleStatusTone(version.status)}>
          v{version.version} · {ruleStatusLabel(version.status)}
        </StatusBadge>
        {version.spec_hash ? (
          <span className="font-mono text-muted-foreground">
            {version.spec_hash.slice(0, 12)}
          </span>
        ) : null}
      </div>
      <KeyValueList
        items={[
          {
            label: "预算 / 打法",
            value:
              binding && binding.trial_budget_id != null
                ? `#${binding.trial_budget_id}${binding.playbook_key ? ` · ${binding.playbook_key}@${binding.playbook_version ?? "?"}` : ""}`
                : "未绑定",
          },
          {
            label: "校验",
            value: version.validated_at ? formatTradeTime(version.validated_at) : "未校验",
          },
          {
            label: "激活 / 暂停",
            value: `${version.activated_at ? formatTradeTime(version.activated_at) : "—"} / ${version.paused_at ? formatTradeTime(version.paused_at) : "—"}`,
          },
          ...(version.auto_stop_reason
            ? [
                {
                  label: "自动停用",
                  value: autoStopReasonLabel(version.auto_stop_reason),
                },
              ]
            : []),
        ]}
      />
      {version.spec !== undefined && version.spec !== null ? (
        <JsonBlock label={`v${version.version} spec`} value={version.spec} />
      ) : (
        <p className="text-xs text-muted-foreground">
          {isCurrentVersion
            ? "空草稿：尚未填写 spec"
            : `非当前版本：仅当前版本 v${currentVersion} 返回完整 spec`}
        </p>
      )}
    </div>
  );
}
