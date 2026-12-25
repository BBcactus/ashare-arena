/**
 * 策略规则详情（/me/strategy-rules/:ruleId）。
 *
 * 七个 tab：概览 / 版本与 JSON / 门槛 / 影子 / 信号 / 统计 / 危险区。
 * 所有状态推进与门槛/影子判定都由后端完成；前端只展示真实结果并约束
 * 明显不满足条件的按钮（失败仍以服务端 409 gop/错误为准）。
 */
import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useParams } from "react-router";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { ApiError } from "@/lib/api-error";
import {
  activationBlocked,
  activationChecks,
  canActivateRule,
  canPauseVersions,
  canRerunGate,
  canResumeRule,
  currentVersionFallback,
  pauseOutcomeNotice,
  pausableVersions,
  retireOutcomeNotice,
  resumeDialogDescription,
  resumeDialogTitle,
  resumeHint,
  resumeOutcomeNotice,
  resolveSpecOnVersionChange,
  signalOffsetForVersion,
  signalPageAt,
  type ActivationCheck,
  type ControlOutcomeFact,
  type ControlOutcomeNotice,
  type ResumeOutcomeFact,
  type SpecEditorState,
} from "@/lib/strategy-rule-actions";
import { listTrialBudgets } from "@/lib/trial-budget-api";
import { formatPrice, formatTradeTime } from "@/lib/format";
import {
  activateStrategyRule,
  createStrategyRuleVersion,
  enterStrategyShadow,
  getStrategyHealth,
  getStrategyReplayGate,
  getStrategyRule,
  getStrategyRuleSignal,
  listStrategyAccountSwitches,
  listStrategyRuleSignals,
  getStrategyRuleStats,
  getStrategyShadow,
  pauseStrategyRule,
  retireStrategyRule,
  resumeStrategyRule,
  runStrategyReplayGate,
  saveStrategyRuleDraft,
  strategyRuleErrorMessage,
  validateStrategyRule,
} from "@/lib/strategy-rule-api";
import {
  autoStopReasonLabel,
  extractValidationErrors,
  gateSummaryEntries,
  gateWarningText,
  moneyText,
  pnlText,
  progressPct,
  ratioText,
  ruleStatusLabel,
  ruleStatusTone,
  signalLegLabel,
  signalModeLabel,
  signalStatusLabel,
  signalStatusTone,
  skipReasonLabel,
  unmetLabel,
  type RuleTone,
} from "@/lib/strategy-rule-format";
import type {
  RuleStatsFact,
  ShadowFact,
  StrategyRuleVersion,
  ValidateError,
} from "@/lib/strategy-rule-types";

type BudgetListFact = NonNullable<
  Awaited<ReturnType<typeof listTrialBudgets>>["fact"]
>;

const TONE_VARIANT: Record<RuleTone, BadgeProps["variant"]> = {
  success: "default",
  info: "secondary",
  warning: "secondary",
  danger: "destructive",
  neutral: "outline",
};

function StatusBadge({ status }: { status: string | null | undefined }) {
  return (
    <Badge variant={TONE_VARIANT[ruleStatusTone(status)]}>
      {ruleStatusLabel(status)}
    </Badge>
  );
}

type DangerAction = "pause" | "resume" | "retire" | null;

const TABS = [
  { value: "overview", label: "概览" },
  { value: "version", label: "版本与 JSON" },
  { value: "gate", label: "门槛" },
  { value: "shadow", label: "影子" },
  { value: "signals", label: "信号" },
  { value: "stats", label: "统计" },
  { value: "danger", label: "危险区" },
] as const;

export function StrategyRuleDetailPage() {
  const params = useParams();
  const ruleId = Number(params.ruleId);
  const validId = Number.isInteger(ruleId) && ruleId >= 1;

  if (!validId) {
    return (
      <div className="space-y-4">
        <PageHeader back={{ to: "/me/strategy-rules", label: "返回策略规则" }} title="策略规则" />
        <EmptyState message="规则 id 不合法" />
      </div>
    );
  }
  return <RuleDetailContent ruleId={ruleId} />;
}

function RuleDetailContent({ ruleId }: { ruleId: number }) {
  const queryClient = useQueryClient();
  const [selectedVersion, setSelectedVersion] = useState<number | null>(null);
  const [tab, setTab] = useState<string>("overview");
  const [specEditor, setSpecEditor] = useState<SpecEditorState>({
    versionId: null,
    specHash: null,
    text: "",
    dirty: false,
  });
  const specText = specEditor.text;
  const specDirty = specEditor.dirty;
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [validationErrors, setValidationErrors] = useState<ValidateError[]>([]);
  const [validationWarnings, setValidationWarnings] = useState<string[]>([]);

  const detailQuery = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId],
    queryFn: () => getStrategyRule(ruleId),
    retry: false,
    refetchInterval: 10_000,
  });
  const detail = detailQuery.data?.fact ?? null;
  const rule = detail?.rule ?? null;
  const versionNumber = selectedVersion ?? detail?.current_version ?? null;
  const version: StrategyRuleVersion | null = useMemo(() => {
    if (!detail || versionNumber == null) return null;
    // 后端详情只在 `version` 字段返回当前版本的完整 spec；`versions` 是摘要（无 spec）。
    if (versionNumber === detail.current_version && detail.version) return detail.version;
    return detail.versions.find((v) => v.version === versionNumber) ?? null;
  }, [detail, versionNumber]);
  const versionNo = version?.version ?? null;
  const versionHasSpecDetail =
    detail != null && versionNumber != null && versionNumber === detail.current_version;

  // 同步 spec 编辑器：不静默覆盖未保存的草稿（切版本由 onVersionSelect 拦截 dirty）。
  useEffect(() => {
    if (!version) return;
    const incomingText = version.spec ? JSON.stringify(version.spec, null, 2) : "";
    setSpecEditor((prev) => {
      const base =
        prev.versionId === version.id ? prev : { ...prev, dirty: false };
      return resolveSpecOnVersionChange(base, {
        versionId: version.id,
        specHash: version.spec_hash ?? null,
        text: incomingText,
      });
    });
  }, [version?.id, version?.spec_hash]);

  useEffect(() => {
    setValidationErrors([]);
    setValidationWarnings([]);
  }, [version?.id]);

  const gateQuery = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId, versionNo, "gate"],
    queryFn: () => getStrategyReplayGate(ruleId, versionNo as number),
    enabled: versionNo != null,
    retry: false,
  });
  const shadowQuery = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId, versionNo, "shadow"],
    queryFn: () => getStrategyShadow(ruleId, versionNo as number),
    enabled: versionNo != null,
    retry: false,
  });
  const healthQuery = useQuery({
    queryKey: ["strategy", "rules", "health"],
    queryFn: () => getStrategyHealth(),
    enabled: rule != null,
    retry: false,
    refetchInterval: 15_000,
  });
  const switchesQuery = useQuery({
    queryKey: ["strategy", "rules", "account-switches"],
    queryFn: () => listStrategyAccountSwitches(),
    enabled: rule != null,
    retry: false,
    refetchInterval: 15_000,
  });
  const budgetsQuery = useQuery({
    queryKey: ["strategy", "rules", "trial-budgets", "budget-list"],
    queryFn: () => listTrialBudgets({ limit: 100 }),
    enabled: rule != null,
    retry: false,
    staleTime: 30_000,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: ["strategy", "rules"] });
  };

  const saveDraftMutation = useMutation({
    mutationFn: () => {
      const parsed = parseSpecText(specText);
      if (!parsed.ok) throw new Error(parsed.message);
      if (versionNo == null) throw new Error("未选择版本");
      return saveStrategyRuleDraft(ruleId, versionNo, parsed.value);
    },
    onSuccess: (result) => {
      setSpecEditor((prev) => ({
        ...prev,
        versionId: version?.id ?? prev.versionId,
        specHash: result.fact?.spec_hash ?? prev.specHash,
        dirty: false,
      }));
      setActionError(null);
      setActionNotice("草稿已保存");
      setValidationErrors([]);
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const validateMutation = useMutation({
    mutationFn: () => {
      if (versionNo == null) throw new Error("未选择版本");
      return validateStrategyRule(ruleId, versionNo);
    },
    onSuccess: (result) => {
      setActionError(null);
      setValidationErrors([]);
      const warnings = result.fact?.warnings ?? [];
      setValidationWarnings(warnings);
      setActionNotice(
        warnings.length > 0 ? `校验通过（${warnings.length} 条提示）` : "校验通过",
      );
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      if (error instanceof ApiError) {
        const errors = extractValidationErrors(error.data);
        if (errors.length > 0) {
          setValidationErrors(errors);
          setValidationWarnings([]);
          setActionError(`校验未通过（${errors.length} 项）`);
          return;
        }
      }
      setValidationErrors([]);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const newVersionMutation = useMutation({
    mutationFn: () => createStrategyRuleVersion(ruleId, versionNo ?? undefined),
    onSuccess: (result) => {
      setActionError(null);
      setActionNotice("已创建新版本草稿");
      const next = result.fact?.version.version;
      if (next != null) {
        setSelectedVersion(next);
        setTab("version");
      }
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const gateMutation = useMutation({
    mutationFn: (body: { start_date?: string; end_date?: string }) => {
      if (versionNo == null) throw new Error("未选择版本");
      return runStrategyReplayGate(ruleId, versionNo, body);
    },
    onSuccess: (result) => {
      setActionError(null);
      setActionNotice(
        result.fact?.conclusion_allowed
          ? "回放门槛通过"
          : `回放门槛未通过${result.fact?.reason_code ? `：${result.fact.reason_code}` : ""}`,
      );
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const shadowMutation = useMutation({
    mutationFn: () => {
      if (versionNo == null) throw new Error("未选择版本");
      return enterStrategyShadow(ruleId, versionNo);
    },
    onSuccess: () => {
      setActionError(null);
      setActionNotice("已进入影子观察");
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const activateMutation = useMutation({
    mutationFn: () => {
      if (versionNo == null) throw new Error("未选择版本");
      return activateStrategyRule(ruleId, versionNo);
    },
    onSuccess: () => {
      setActionError(null);
      setActionNotice("已激活");
      invalidate();
    },
    onError: (error) => {
      setActionNotice(null);
      setActionError(strategyRuleErrorMessage(error));
    },
  });

  const [dangerAction, setDangerAction] = useState<DangerAction>(null);
  const [dangerReason, setDangerReason] = useState("");
  const [dangerConfirmText, setDangerConfirmText] = useState("");
  const [cancelOpenBuys, setCancelOpenBuys] = useState(false);
  const [dangerError, setDangerError] = useState<string | null>(null);
  const [dangerOutcome, setDangerOutcome] = useState<ControlOutcomeNotice | null>(null);

  const dangerMutation = useMutation({
    mutationFn: async () => {
      if (!rule || versionNo == null) throw new Error("缺少规则或版本");
      const reason = dangerReason.trim();
      if (!reason) throw new Error("请填写原因");
      if (dangerAction === "pause") {
        // 后端暂停按整条规则生效：选中的版本若不可暂停（如历史 draft），回落到第一个 active/standby 版本。
        const pauseVersion = pausableVersions(detail?.versions ?? []).includes(versionNo)
          ? versionNo
          : pausableVersions(detail?.versions ?? [])[0] ?? versionNo;
        const result = await pauseStrategyRule(ruleId, pauseVersion, {
          cancel_open_buys: cancelOpenBuys,
          reason,
        });
        return { action: "pause" as const, result };
      }
      if (dangerAction === "resume") {
        const result = await resumeStrategyRule(ruleId, versionNo, { reason });
        return { action: "resume" as const, result };
      }
      if (dangerAction === "retire") {
        if (dangerConfirmText.trim() !== rule.rule_key) {
          throw new Error(`请输入 rule_key「${rule.rule_key}」确认`);
        }
        const result = await retireStrategyRule(ruleId, {
          version: versionNo,
          confirm: true,
          reason,
        });
        return { action: "retire" as const, result };
      }
      throw new Error("未知操作");
    },
    onSuccess: ({ action, result }) => {
      const pausedTargets = pausableVersions(detail?.versions ?? []);
      const outcome: ControlOutcomeNotice =
        action === "pause"
          ? pauseOutcomeNotice(result.fact as unknown as ControlOutcomeFact, result.gap, {
              targetVersions: pausedTargets,
              cancelRequested: cancelOpenBuys,
            })
          : action === "resume"
            ? resumeOutcomeNotice(result.fact as unknown as ResumeOutcomeFact, result.gap)
            : retireOutcomeNotice(result.fact as unknown as ControlOutcomeFact, result.gap, {
                targetVersions: versionNo != null ? [versionNo] : [],
              });
      setDangerAction(null);
      setDangerReason("");
      setDangerConfirmText("");
      setCancelOpenBuys(false);
      setDangerError(null);
      setActionError(null);
      setDangerOutcome(outcome);
      invalidate();
    },
    onError: (error) => setDangerError(strategyRuleErrorMessage(error)),
  });

  function openDanger(action: Exclude<DangerAction, null>) {
    setDangerReason("");
    setDangerConfirmText("");
    setCancelOpenBuys(false);
    setDangerError(null);
    setDangerAction(action);
  }

  function selectVersionSafely(next: number) {
    if (next === versionNumber) return;
    if (specEditor.dirty) {
      setActionNotice(null);
      setActionError("当前版本有未保存的草稿，请先保存草稿或还原后再切换版本");
      setTab("version");
      return;
    }
    setSelectedVersion(next);
    setTab("version");
  }

  function revertSpec() {
    setSpecEditor({
      versionId: version?.id ?? null,
      specHash: version?.spec_hash ?? null,
      text: version?.spec ? JSON.stringify(version.spec, null, 2) : "",
      dirty: false,
    });
    setValidationErrors([]);
    setValidationWarnings([]);
  }

  if (detailQuery.isLoading) {
    return (
      <div className="space-y-4">
        <PageHeader back={{ to: "/me/strategy-rules", label: "返回策略规则" }} title="策略规则" />
        <Skeleton className="h-24 w-full" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  if (detailQuery.isError && !detail) {
    return (
      <div className="space-y-4">
        <PageHeader back={{ to: "/me/strategy-rules", label: "返回策略规则" }} title="策略规则" />
        <Card>
          <CardContent className="p-4">
            <ErrorState
              message={strategyRuleErrorMessage(detailQuery.error)}
              onRetry={() => void detailQuery.refetch()}
            />
          </CardContent>
        </Card>
      </div>
    );
  }
  if (!detail || !rule) {
    return (
      <div className="space-y-4">
        <PageHeader back={{ to: "/me/strategy-rules", label: "返回策略规则" }} title="策略规则" />
        <EmptyState message={detailQuery.data?.gap ?? "策略规则不存在或无权访问"} />
      </div>
    );
  }

  const staleDetail = detailQuery.isError;
  const gateFallback = currentVersionFallback(
    versionNumber,
    detail.current_version,
    detail.replay_gate,
  );
  const shadowFallback = currentVersionFallback(
    versionNumber,
    detail.current_version,
    detail.shadow,
  );
  const gateFact = gateQuery.data?.fact ?? null;
  const shadowFact = shadowQuery.data?.fact ?? null;
  const obs = shadowFact?.observation ?? shadowFallback;
  const gateValid = gateFact?.gate_valid ?? gateFallback?.gate_valid ?? false;
  const gateStaleError = gateQuery.error && gateFact ? gateQuery.error : null;
  const shadowStaleError = shadowQuery.error && shadowFact ? shadowQuery.error : null;
  const qualified = obs?.qualified === true;
  const pausable = pausableVersions(detail.versions);
  const canPause = canPauseVersions(detail.versions) && !staleDetail;
  const canResume = canResumeRule(version?.status) && !staleDetail;
  const canRetire = version?.status !== "retired" && rule.status !== "retired" && !staleDetail;
  const isDraft = version?.status === "draft";
  const health = healthQuery.data?.fact ?? null;
  const switchesFact = switchesQuery.data?.fact ?? null;
  const switchItem =
    switchesFact?.items.find((item) => item.account_id === rule.account_id) ?? null;
  const budgetFact: BudgetListFact | null = budgetsQuery.data?.fact ?? null;
  const budgetId = version?.binding?.trial_budget_id ?? null;
  const budget =
    budgetFact && budgetId != null
      ? budgetFact.items.find((item) => item.id === budgetId) ?? null
      : null;
  const activationPreconditions: ActivationCheck[] = activationChecks({
    status: version?.status ?? rule.status,
    gateValid,
    qualified,
    health,
    accountSwitchEnabled: switchesFact ? (switchItem?.enabled ?? false) : null,
    budget: budgetFact ? budget : null,
    budgetId,
    accountId: rule.account_id,
  });
  const activationUnmet: string[] = [];
  if (version?.status !== "shadow") activationUnmet.push(`当前状态为「${ruleStatusLabel(version?.status)}」`);
  if (!gateValid) activationUnmet.push("回放门槛无效或已过期");
  if (!qualified) {
    const unmet = obs?.qualification?.unmet ?? [];
    if (unmet.length > 0) activationUnmet.push(...unmet.map(unmetLabel));
    else activationUnmet.push("影子观察未达标");
  }
  const canActivate =
    canActivateRule(version?.status, gateValid, qualified) &&
    !activationBlocked(activationPreconditions) &&
    !staleDetail;

  return (
    <div className="space-y-4" data-slot="strategy-rule-detail-page">
      <PageHeader
        back={{ to: "/me/strategy-rules", label: "返回策略规则" }}
        title={rule.name}
        badges={
          <>
            <StatusBadge status={version?.status ?? rule.status} />
            <Badge variant="outline" className="font-mono">
              {rule.rule_key}
            </Badge>
          </>
        }
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {detail.versions.length > 1 ? (
              <Select
                className="h-8 w-28"
                aria-label="选择版本"
                value={String(versionNumber ?? "")}
                onChange={(event) => selectVersionSafely(Number(event.target.value))}
              >
                {detail.versions.map((v) => (
                  <option key={v.version} value={v.version}>
                    v{v.version} · {ruleStatusLabel(v.status)}
                  </option>
                ))}
              </Select>
            ) : null}
            {isDraft ? (
              <>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!specDirty || saveDraftMutation.isPending}
                  onClick={() => saveDraftMutation.mutate()}
                >
                  {saveDraftMutation.isPending ? "保存中…" : "保存草稿"}
                </Button>
                <Button
                  type="button"
                  size="sm"
                  disabled={validateMutation.isPending}
                  onClick={() => {
                    if (specDirty) {
                      setActionError("请先保存草稿再校验");
                      return;
                    }
                    validateMutation.mutate();
                  }}
                >
                  {validateMutation.isPending ? "校验中…" : "校验"}
                </Button>
              </>
            ) : null}
            {rule.status !== "retired" ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={newVersionMutation.isPending || specDirty}
                onClick={() => {
                  if (specDirty) {
                    setActionError("当前版本有未保存的草稿，请先保存草稿或还原后再创建新版本");
                    return;
                  }
                  newVersionMutation.mutate();
                }}
              >
                新版本
              </Button>
            ) : null}
          </div>
        }
      />

      {actionError ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive"
        >
          <span>{actionError}</span>
          <Button type="button" size="sm" variant="ghost" onClick={() => setActionError(null)}>
            关闭
          </Button>
        </div>
      ) : null}
      {actionNotice ? (
        <div
          role="status"
          className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm"
        >
          <span>{actionNotice}</span>
          <Button type="button" size="sm" variant="ghost" onClick={() => setActionNotice(null)}>
            关闭
          </Button>
        </div>
      ) : null}
      {staleDetail ? (
        <div className="flex flex-wrap items-center gap-2">
          <ErrorState
            inline
            message={`数据刷新失败，下面仍是上次的结果：${strategyRuleErrorMessage(detailQuery.error)}`}
            onRetry={() => void detailQuery.refetch()}
          />
          <Badge variant="secondary">非最新</Badge>
        </div>
      ) : null}

      <Tabs value={tab} onValueChange={setTab}>
        <div className="overflow-x-auto">
          <TabsList>
            {TABS.map((item) => (
              <TabsTrigger key={item.value} value={item.value}>
                {item.label}
              </TabsTrigger>
            ))}
          </TabsList>
        </div>

        <TabsContent value="overview" className="space-y-4">
          <Card>
            <CardHeaderRow>
              <CardTitle as="h2" className="text-sm">规则信息</CardTitle>
            </CardHeaderRow>
            <CardContent className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-3">
              <InfoCell label="状态">
                <StatusBadge status={version?.status ?? rule.status} />
              </InfoCell>
              <InfoCell label="当前版本" value={`v${detail.current_version}`} />
              <InfoCell label="rule_key" value={rule.rule_key} mono />
              <InfoCell label="规则 id" value={`#${rule.id}`} />
              <InfoCell label="账户" value={rule.account_id.slice(0, 8)} mono />
              <InfoCell label="agent" value={rule.agent_id ? rule.agent_id.slice(0, 8) : "—"} mono />
              <InfoCell label="创建者" value={`${rule.created_by_type} · ${rule.created_by_actor_id}`} />
              <InfoCell label="创建时间" value={formatTradeTime(rule.created_at)} />
              <InfoCell label="更新时间" value={formatTradeTime(rule.updated_at)} />
              {version?.auto_stop_reason ? (
                <InfoCell label="自动停用原因" value={autoStopReasonLabel(version.auto_stop_reason)} />
              ) : null}
              {version?.auto_stopped_at ? (
                <InfoCell label="自动停用时间" value={formatTradeTime(version.auto_stopped_at)} />
              ) : null}
            </CardContent>
          </Card>

          <Card>
            <CardHeaderRow>
              <CardTitle as="h2" className="text-sm">版本时间线</CardTitle>
            </CardHeaderRow>
            <CardContent className="space-y-2">
              {detail.versions.map((v) => (
                <div
                  key={v.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="font-medium tabular-nums">v{v.version}</span>
                    <StatusBadge status={v.status} />
                    {v.auto_stop_reason ? (
                      <span className="text-xs text-destructive">
                        {autoStopReasonLabel(v.auto_stop_reason)}
                      </span>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap gap-3 text-xs text-muted-foreground tabular-nums">
                    {v.validated_at ? <span>校验 {formatTradeTime(v.validated_at)}</span> : null}
                    {v.activated_at ? <span>激活 {formatTradeTime(v.activated_at)}</span> : null}
                    {v.paused_at ? <span>暂停 {formatTradeTime(v.paused_at)}</span> : null}
                    {v.retired_at ? <span>退役 {formatTradeTime(v.retired_at)}</span> : null}
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      aria-label={`查看版本 v${v.version} 的 JSON`}
                      onClick={() => {
                        setSelectedVersion(v.version);
                        setTab("version");
                      }}
                    >
                      查看
                    </Button>
                  </div>
                </div>
              ))}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="version" className="space-y-4">
          <Card>
            <CardHeaderRow>
              <CardTitle as="h2" className="text-sm">
                版本 v{versionNo ?? "—"} · {ruleStatusLabel(version?.status)}
              </CardTitle>
              <div className="flex flex-wrap items-center gap-2">
                {isDraft ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={!specDirty || saveDraftMutation.isPending}
                    onClick={() => saveDraftMutation.mutate()}
                  >
                    保存草稿
                  </Button>
                ) : null}
                {isDraft ? (
                  <Button
                    type="button"
                    size="sm"
                    disabled={validateMutation.isPending}
                    onClick={() => {
                      if (specDirty) {
                        setActionError("请先保存草稿再校验");
                        return;
                      }
                      validateMutation.mutate();
                    }}
                  >
                    校验
                  </Button>
                ) : null}
              </div>
            </CardHeaderRow>
            <CardContent className="space-y-3">
              <div className="text-xs text-muted-foreground">
                spec_hash：<span className="font-mono">{version?.spec_hash ?? "—"}</span>
                {version?.validate_report ? (
                  <span className="ml-3">
                    校验时间 {formatTradeTime(String(version.validate_report.checked_at ?? ""))}
                  </span>
                ) : null}
              </div>
              {isDraft ? (
                <Textarea
                  aria-label="策略 spec JSON"
                  className="min-h-72 font-mono text-xs"
                  value={specText}
                  placeholder="填写策略 spec JSON"
                  onChange={(event) => {
                    const nextText = event.target.value;
                    setSpecEditor((prev) => ({
                      ...prev,
                      versionId: version?.id ?? prev.versionId,
                      specHash: version?.spec_hash ?? prev.specHash,
                      text: nextText,
                      dirty: true,
                    }));
                  }}
                />
              ) : (
                <pre className="max-h-[480px] overflow-auto rounded-md border bg-muted/40 p-3 font-mono text-xs leading-relaxed">
                  {version?.spec
                    ? JSON.stringify(version.spec, null, 2)
                    : versionHasSpecDetail
                      ? "空草稿：尚未填写 spec"
                      : `非当前版本：仅当前版本 v${detail?.current_version ?? "—"} 返回完整 spec`}
                </pre>
              )}
              {specDirty ? (
                <div className="flex flex-wrap items-center gap-2">
                  <p className="text-xs text-muted-foreground">有未保存的修改</p>
                  <Button type="button" size="sm" variant="outline" onClick={revertSpec}>
                    还原
                  </Button>
                </div>
              ) : null}
              {validationErrors.length > 0 ? (
                <div className="space-y-1" role="alert">
                  <div className="text-sm font-medium text-destructive">
                    校验错误（{validationErrors.length}）
                  </div>
                  {validationErrors.map((err, index) => (
                    <div
                      key={`${err.code}-${err.path}-${index}`}
                      className="rounded-md border border-destructive/40 px-3 py-1.5 text-xs"
                    >
                      <span className="font-mono text-destructive">{err.code}</span>
                      <span className="mx-2 font-mono text-muted-foreground">{err.path}</span>
                      <span>{err.message}</span>
                    </div>
                  ))}
                </div>
              ) : null}
              {validationWarnings.length > 0 ? (
                <div className="space-y-1">
                  <div className="text-sm font-medium">提示</div>
                  {validationWarnings.map((w, index) => (
                    <p key={index} className="text-xs text-muted-foreground">
                      {w}
                    </p>
                  ))}
                </div>
              ) : null}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="gate" className="space-y-4">
          <GateTab
            ruleId={ruleId}
            versionNo={versionNo}
            gateFact={gateFact}
            isLoading={gateQuery.isLoading}
            error={gateQuery.error}
            gap={gateQuery.data?.fact === null ? gateQuery.data.gap : null}
            onRetry={() => void gateQuery.refetch()}
            staleError={gateStaleError}
            onRun={(body) => gateMutation.mutate(body)}
            isRunning={gateMutation.isPending}
            canRun={canRerunGate(version?.status)}
          />
        </TabsContent>

        <TabsContent value="shadow" className="space-y-4">
          <ShadowTab
            shadowFact={shadowFact}
            obs={obs}
            isLoading={shadowQuery.isLoading}
            error={shadowQuery.error}
            gap={shadowQuery.data?.fact === null ? shadowQuery.data.gap : null}
            onRetry={() => void shadowQuery.refetch()}
            staleError={shadowStaleError}
            canEnter={version?.status === "replay_checked" && gateValid}
            enterPending={shadowMutation.isPending}
            onEnter={() => shadowMutation.mutate()}
            canActivate={canActivate}
            checks={activationPreconditions}
            activationUnmet={activationUnmet}
            activatePending={activateMutation.isPending}
            onActivate={() => activateMutation.mutate()}
          />
        </TabsContent>

        <TabsContent value="signals" className="space-y-4">
          {versionNo != null ? (
            <SignalsTab ruleId={ruleId} versionNo={versionNo} />
          ) : (
            <EmptyState message="未选择版本" />
          )}
        </TabsContent>

        <TabsContent value="stats" className="space-y-4">
          {versionNo != null ? (
            <StatsTab ruleId={ruleId} versionNo={versionNo} />
          ) : (
            <EmptyState message="未选择版本" />
          )}
        </TabsContent>

        <TabsContent value="danger" className="space-y-4">
          <Card>
            <CardHeaderRow>
              <CardTitle as="h2" className="text-sm">
                危险区
              </CardTitle>
            </CardHeaderRow>
            <CardContent className="space-y-3">
              {dangerOutcome ? (
                <div
                  role={dangerOutcome.tone === "warning" ? "alert" : "status"}
                  className={
                    dangerOutcome.tone === "warning"
                      ? "flex flex-wrap items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive"
                      : "flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-sm"
                  }
                >
                  <span>{dangerOutcome.text}</span>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    onClick={() => setDangerOutcome(null)}
                  >
                    关闭
                  </Button>
                </div>
              ) : null}
              <div className="flex flex-wrap items-center gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  aria-label={
                    pausable.length > 0
                      ? `暂停规则（影响 ${pausable.map((v) => `v${v}`).join("、")}）`
                      : "暂停规则"
                  }
                  disabled={!canPause}
                  onClick={() => openDanger("pause")}
                >
                  暂停规则
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!canResume}
                  onClick={() => openDanger("resume")}
                >
                  恢复运行
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={!canRetire}
                  onClick={() => openDanger("retire")}
                >
                  退役当前版本
                </Button>
              </div>
              {staleDetail ? (
                <p className="text-xs text-destructive">
                  数据刷新失败，危险操作已暂停可用，请先重试刷新。
                </p>
              ) : null}
              {canPause ? (
                <p className="text-xs text-muted-foreground">
                  暂停按整条规则生效：将一并暂停版本 {pausable.map((v) => `v${v}`).join("、")}。
                </p>
              ) : null}
              {!canPause && !canResume ? (
                <p className="text-xs text-muted-foreground">
                  当前状态「{ruleStatusLabel(version?.status)}」无可用的暂停或恢复操作。
                </p>
              ) : null}
              {canResume ? (
                <p className="text-xs text-muted-foreground">{resumeHint(version?.status)}</p>
              ) : null}
              {!canRetire && !staleDetail ? (
                <p className="text-xs text-muted-foreground">
                  {rule.status === "retired"
                    ? "规则已退役，无可用危险操作。"
                    : version?.status === "retired"
                      ? "当前版本已退役，可切换到其它未退役版本操作。"
                      : "当前版本无可用的退役操作。"}
                </p>
              ) : null}
            </CardContent>
          </Card>
        </TabsContent>
      </Tabs>

      <Dialog
        open={dangerAction !== null}
        onOpenChange={(open) => {
          if (!dangerMutation.isPending && !open) setDangerAction(null);
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>
              {dangerAction === "pause"
                ? cancelOpenBuys
                  ? "暂停规则并撤未成交买单"
                  : "暂停规则（不撤在途）"
                : dangerAction === "resume"
                  ? resumeDialogTitle(version?.status)
                  : `退役当前版本 v${versionNo ?? "—"}`}
            </DialogTitle>
            <DialogDescription>
              {dangerAction === "pause"
                ? `暂停按整条规则生效：将一并暂停版本 ${pausable.map((v) => `v${v}`).join("、")}，暂停后不再发新单；${
                    cancelOpenBuys
                      ? "并撤销这些版本未成交的策略买单。"
                      : "在途买单保留（不撤销）。"
                  }`
                : dangerAction === "resume"
                  ? resumeDialogDescription(version?.status)
                  : "退役为不可逆终态：仅该版本停止运行并撤销其未成交买单，规则其它版本不受影响。"}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            {dangerAction === "pause" ? (
              <label className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={cancelOpenBuys}
                  onChange={(event) => setCancelOpenBuys(event.target.checked)}
                />
                同时撤销未成交买单
              </label>
            ) : null}
            {dangerAction === "retire" ? (
              <div className="space-y-1">
                <Label htmlFor="retire-confirm">
                  输入 rule_key 确认：<span className="font-mono">{rule.rule_key}</span>
                </Label>
                <Input
                  id="retire-confirm"
                  value={dangerConfirmText}
                  autoComplete="off"
                  onChange={(event) => setDangerConfirmText(event.target.value)}
                />
              </div>
            ) : null}
            <div className="space-y-1">
              <Label htmlFor="danger-reason">原因（必填）</Label>
              <Textarea
                id="danger-reason"
                value={dangerReason}
                maxLength={500}
                onChange={(event) => setDangerReason(event.target.value)}
              />
            </div>
            {dangerError ? (
              <p role="alert" className="text-sm text-destructive">
                {dangerError}
              </p>
            ) : null}
          </div>
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={dangerMutation.isPending}
              onClick={() => setDangerAction(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              variant={dangerAction === "retire" ? "destructive" : "default"}
              disabled={
                dangerMutation.isPending ||
                dangerReason.trim() === "" ||
                (dangerAction === "retire" && dangerConfirmText.trim() !== rule.rule_key)
              }
              onClick={() => dangerMutation.mutate()}
            >
              {dangerMutation.isPending ? "提交中…" : "确认"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function InfoCell({
  label,
  value,
  mono,
  children,
}: {
  label: string;
  value?: string;
  mono?: boolean;
  children?: React.ReactNode;
}) {
  return (
    <div className="min-w-0">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className={`break-words text-sm ${mono ? "font-mono text-xs" : ""}`}>
        {children ?? value ?? "—"}
      </div>
    </div>
  );
}

function parseSpecText(
  text: string,
): { ok: true; value: Record<string, unknown> } | { ok: false; message: string } {
  const raw = text.trim();
  if (!raw) return { ok: false, message: "spec 不能为空" };
  try {
    const parsed: unknown = JSON.parse(raw);
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { ok: false, message: "spec 必须是 JSON 对象" };
    }
    return { ok: true, value: parsed as Record<string, unknown> };
  } catch (error) {
    return {
      ok: false,
      message: `spec 不是合法 JSON：${error instanceof Error ? error.message : "解析失败"}`,
    };
  }
}

function GateTab({
  versionNo,
  gateFact,
  isLoading,
  error,
  staleError,
  gap,
  onRetry,
  onRun,
  isRunning,
  canRun,
}: {
  ruleId: number;
  versionNo: number | null;
  gateFact: import("@/lib/strategy-rule-types").ReplayGateFact | null;
  isLoading: boolean;
  error: unknown;
  staleError: unknown;
  gap: string | null;
  onRetry: () => void;
  onRun: (body: { start_date?: string; end_date?: string }) => void;
  isRunning: boolean;
  canRun: boolean;
}) {
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  if (isLoading && !gateFact) return <Skeleton className="h-40 w-full" />;
  if (error && !gateFact) {
    return (
      <Card>
        <CardContent className="p-4">
          <ErrorState inline message={strategyRuleErrorMessage(error)} onRetry={onRetry} />
        </CardContent>
      </Card>
    );
  }
  const gate = gateFact?.replay_gate ?? null;
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle as="h2" className="text-sm">回放门槛 v{versionNo ?? "—"}</CardTitle>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={!canRun || isRunning || versionNo == null}
          onClick={() =>
            onRun({
              start_date: startDate.trim() || undefined,
              end_date: endDate.trim() || undefined,
            })
          }
        >
          {isRunning ? "回放中…" : "重跑门槛"}
        </Button>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {staleError ? (
          <div className="flex flex-wrap items-center gap-2">
            <ErrorState
              inline
              message={`刷新门槛失败，下面仍是上次的结果：${strategyRuleErrorMessage(staleError)}`}
              onRetry={onRetry}
            />
            <Badge variant="secondary">非最新</Badge>
          </div>
        ) : null}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          <div className="space-y-1">
            <Label htmlFor="gate-start">开始日期</Label>
            <Input
              id="gate-start"
              type="date"
              value={startDate}
              onChange={(event) => setStartDate(event.target.value)}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="gate-end">结束日期</Label>
            <Input
              id="gate-end"
              type="date"
              value={endDate}
              onChange={(event) => setEndDate(event.target.value)}
            />
          </div>
        </div>
        {gap && !gate ? (
          <EmptyState inline message={gap} />
        ) : gate ? (
          <>
            <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
              <InfoCell label="结论">
                <Badge variant={gate.conclusion_allowed ? "default" : "destructive"}>
                  {gate.conclusion_allowed ? "允许进入影子" : "不允许"}
                </Badge>
              </InfoCell>
              <InfoCell label="有效期">
                <Badge variant={gateFact?.gate_valid ? "secondary" : "destructive"}>
                  {gateFact?.gate_valid ? "有效" : "已过期/无效"}
                </Badge>
              </InfoCell>
              <InfoCell label="到期时间" value={formatTradeTime(gateFact?.gate_expires_at)} />
              <InfoCell label="原因码" value={gate.reason_code ?? "—"} mono />
              <InfoCell label="退出笔数" value={gate.exit_count != null ? String(gate.exit_count) : "—"} />
              <InfoCell label="交易日数" value={gate.trading_days != null ? String(gate.trading_days) : "—"} />
              <InfoCell
                label="缺失数据比例"
                value={gate.missing_data_ratio != null ? ratioText(gate.missing_data_ratio) : "—"}
              />
              <InfoCell label="引擎版本" value={gate.engine_version ?? "—"} mono />
              <InfoCell label="数据指纹" value={gate.data_fingerprint ?? "—"} mono />
              <InfoCell label="生成时间" value={formatTradeTime(gate.as_of ?? gate.created_at)} />
              <InfoCell label="spec_hash" value={gate.spec_hash ?? "—"} mono />
            </div>
            {gateSummaryEntries(gate.summary).length > 0 ? (
              <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
                {gateSummaryEntries(gate.summary).map((entry) => (
                  <InfoCell key={entry.label} label={entry.label} value={entry.value} mono />
                ))}
              </div>
            ) : null}
            {(gate.warnings ?? []).length > 0 ? (
              <div className="space-y-1">
                <div className="text-xs font-medium text-muted-foreground">提示</div>
                {(gate.warnings ?? []).map((w, index) => (
                  <p key={index} className="text-xs text-muted-foreground">{gateWarningText(w)}</p>
                ))}
              </div>
            ) : null}
          </>
        ) : (
          <EmptyState inline message="尚未运行回放门槛" />
        )}
      </CardContent>
    </Card>
  );
}

function ShadowTab({
  shadowFact,
  obs,
  isLoading,
  error,
  staleError,
  gap,
  onRetry,
  canEnter,
  enterPending,
  onEnter,
  canActivate,
  checks,
  activationUnmet,
  activatePending,
  onActivate,
}: {
  shadowFact: ShadowFact | null;
  obs: import("@/lib/strategy-rule-types").ShadowObservation | null;
  isLoading: boolean;
  error: unknown;
  staleError: unknown;
  gap: string | null;
  onRetry: () => void;
  canEnter: boolean;
  enterPending: boolean;
  onEnter: () => void;
  canActivate: boolean;
  checks: ActivationCheck[];
  activationUnmet: string[];
  activatePending: boolean;
  onActivate: () => void;
}) {
  if (isLoading && !shadowFact) return <Skeleton className="h-40 w-full" />;
  if (error && !shadowFact) {
    return (
      <Card>
        <CardContent className="p-4">
          <ErrorState inline message={strategyRuleErrorMessage(error)} onRetry={onRetry} />
        </CardContent>
      </Card>
    );
  }
  const qual = obs?.qualification ?? null;
  const minCovered = qual?.min_covered_seconds ?? shadowFact?.thresholds.min_covered_seconds ?? 0;
  const minEvals = qual?.min_evaluations ?? shadowFact?.thresholds.min_evaluations ?? 0;
  const coverPct = progressPct(obs?.covered_seconds, minCovered);
  const evalPct = progressPct(obs?.evaluations, minEvals);
  return (
    <Card>
      <CardHeaderRow>
        <CardTitle as="h2" className="text-sm">影子观察</CardTitle>
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!canEnter || enterPending}
            onClick={onEnter}
          >
            {enterPending ? "提交中…" : "进入影子观察"}
          </Button>
          <Button
            type="button"
            size="sm"
            disabled={!canActivate || activatePending}
            onClick={onActivate}
          >
            {activatePending ? "激活中…" : "激活"}
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {staleError ? (
          <div className="flex flex-wrap items-center gap-2">
            <ErrorState
              inline
              message={`刷影子状态失败，下面仍是上次的结果：${strategyRuleErrorMessage(staleError)}`}
              onRetry={onRetry}
            />
            <Badge variant="secondary">非最新</Badge>
          </div>
        ) : null}
        {gap && !obs ? (
          <EmptyState inline message={gap} />
        ) : obs ? (
          <>
            <div className="grid grid-cols-2 gap-3 text-sm sm:grid-cols-4">
              <InfoCell label="覆盖时长">
                <span className="tabular-nums">
                  {obs.covered_seconds}s / {minCovered}s
                </span>
                <span className="ml-1 text-xs text-muted-foreground tabular-nums">
                  {coverPct != null ? `(${coverPct.toFixed(0)}%)` : "—"}
                </span>
              </InfoCell>
              <InfoCell label="评估次数">
                <span className="tabular-nums">
                  {obs.evaluations} / {minEvals}
                </span>
                <span className="ml-1 text-xs text-muted-foreground tabular-nums">
                  {evalPct != null ? `(${evalPct.toFixed(0)}%)` : "—"}
                </span>
              </InfoCell>
              <InfoCell label="触发次数" value={`${obs.triggers}（今日 ${obs.triggers_today}）`} />
              <InfoCell label="不变量错误" value={String(obs.invariant_errors)} />
              <InfoCell label="缺口次数" value={String(obs.gaps_count)} />
              <InfoCell label="开始时间" value={formatTradeTime(obs.started_at)} />
              <InfoCell label="最近评估" value={formatTradeTime(obs.last_eval_at)} />
              <InfoCell label="达标时间" value={formatTradeTime(obs.qualified_at)} />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Badge variant={obs.qualified ? "default" : "secondary"}>
                {obs.qualified ? "影子已达标" : "未达标"}
              </Badge>
              {(qual?.unmet ?? []).map((code) => (
                <Badge key={code} variant="outline">
                  {unmetLabel(code)}
                </Badge>
              ))}
            </div>
          </>
        ) : (
          <EmptyState inline message="尚未进入影子观察" />
        )}
        <div className="space-y-1">
          <div className="text-xs font-medium text-muted-foreground">激活前条件</div>
          <ul className="space-y-1 text-xs">
            {checks.map((check) => (
              <li
                key={check.key}
                className={
                  check.state === "blocked"
                    ? "text-destructive"
                    : "text-muted-foreground"
                }
              >
                {check.state === "ok" ? "✓" : check.state === "blocked" ? "✗" : "?"}{" "}
                {check.label}：{check.detail}
              </li>
            ))}
          </ul>
        </div>
        {!canActivate && activationUnmet.length > 0 ? (
          <div className="space-y-1">
            <div className="text-xs text-muted-foreground">激活前还需满足：</div>
            <ul className="list-disc pl-5 text-xs text-muted-foreground">
              {activationUnmet.map((item, index) => (
                <li key={index}>{item}</li>
              ))}
            </ul>
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}

function SignalsTab({ ruleId, versionNo }: { ruleId: number; versionNo: number }) {
  const [status, setStatus] = useState("all");
  const [mode, setMode] = useState("all");
  const [tradeDate, setTradeDate] = useState("");
  const [code, setCode] = useState("");
  const [page, setPage] = useState(() => signalPageAt(versionNo, 0));
  const offset = signalOffsetForVersion(page, versionNo);
  const setOffset = (next: number) => setPage(signalPageAt(versionNo, next));
  const [detailId, setDetailId] = useState<number | null>(null);
  const limit = 20;

  const signalsQuery = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId, versionNo, "signals", status, mode, tradeDate, code, offset],
    queryFn: () =>
      listStrategyRuleSignals(ruleId, versionNo, {
        status: status === "all" ? undefined : status,
        mode: mode === "all" ? undefined : mode,
        trade_date: tradeDate || undefined,
        code: code.trim() || undefined,
        limit,
        offset,
      }),
    retry: false,
    refetchInterval: 10_000,
  });
  const fact = signalsQuery.data?.fact ?? null;
  const rows = fact?.items ?? [];
  const total = fact?.total ?? rows.length;

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle as="h2" className="text-sm">
          信号
          <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
            {total}
          </span>
        </CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          <Select
            className="h-8 w-28"
            aria-label="信号状态筛选"
            value={status}
            onChange={(event) => {
              setStatus(event.target.value);
              setOffset(0);
            }}
          >
            <option value="all">全部状态</option>
            <option value="claimed">已认领</option>
            <option value="shadow">影子触发</option>
            <option value="placed">已发单</option>
            <option value="rejected">已拒单</option>
            <option value="error">异常</option>
          </Select>
          <Select
            className="h-8 w-24"
            aria-label="信号模式筛选"
            value={mode}
            onChange={(event) => {
              setMode(event.target.value);
              setOffset(0);
            }}
          >
            <option value="all">全部模式</option>
            <option value="live">实盘模拟</option>
            <option value="shadow">影子</option>
          </Select>
          <Input
            className="h-8 w-32"
            type="date"
            aria-label="交易日筛选"
            value={tradeDate}
            onChange={(event) => {
              setTradeDate(event.target.value);
              setOffset(0);
            }}
          />
          <Input
            className="h-8 w-28"
            aria-label="代码筛选"
            placeholder="代码"
            value={code}
            onChange={(event) => {
              setCode(event.target.value);
              setOffset(0);
            }}
          />
        </div>
      </CardHeaderRow>
      <CardContent className="p-0">
        {signalsQuery.isLoading ? (
          <div className="p-4">
            <TableSkeleton rows={4} />
          </div>
        ) : signalsQuery.isError && !fact ? (
          <div className="p-4">
            <ErrorState
              inline
              message={strategyRuleErrorMessage(signalsQuery.error)}
              onRetry={() => void signalsQuery.refetch()}
            />
          </div>
        ) : rows.length === 0 ? (
          <div className="p-4">
            <EmptyState
              inline
              message={
                signalsQuery.data?.gap ??
                (signalsQuery.data?.fact === null ? "信号暂不可用" : "暂无信号")
              }
            />
          </div>
        ) : (
          <div className="overflow-x-auto">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>时间</TableHead>
                  <TableHead>代码</TableHead>
                  <TableHead>腿</TableHead>
                  <TableHead>模式</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>拒因</TableHead>
                  <TableHead>参考价</TableHead>
                  <TableHead>订单</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((sig) => (
                  <TableRow key={sig.id}>
                    <TableCell className="whitespace-nowrap text-xs tabular-nums">
                      {formatTradeTime(sig.as_of ?? sig.created_at)}
                    </TableCell>
                    <TableCell className="font-mono text-xs">{sig.code}</TableCell>
                    <TableCell className="text-xs">{signalLegLabel(sig.leg)}</TableCell>
                    <TableCell className="text-xs">{signalModeLabel(sig.mode)}</TableCell>
                    <TableCell>
                      <Badge variant={TONE_VARIANT[signalStatusTone(sig.status)]}>
                        {signalStatusLabel(sig.status)}
                      </Badge>
                    </TableCell>
                    <TableCell className="font-mono text-xs text-muted-foreground">
                      {sig.reject_code ?? "—"}
                    </TableCell>
                    <TableCell className="text-xs tabular-nums">
                      {formatPrice(sig.ref_price)}
                    </TableCell>
                    <TableCell className="text-xs tabular-nums">
                      {sig.order_id != null ? `#${sig.order_id}` : "—"}
                    </TableCell>
                    <TableCell className="text-right">
                      <Button
                        type="button"
                        size="sm"
                        variant="ghost"
                        aria-label={`查看信号 #${sig.id} 详情`}
                        onClick={() => setDetailId(sig.id)}
                      >
                        详情
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </div>
        )}
        {rows.length > 0 && (offset > 0 || offset + rows.length < total) ? (
          <div className="flex items-center justify-between gap-2 border-t px-4 py-2">
            <span className="text-xs text-muted-foreground tabular-nums">
              {offset + 1}–{offset + rows.length} / {total}
            </span>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={offset === 0 || signalsQuery.isFetching}
                onClick={() => setOffset(Math.max(0, offset - limit))}
              >
                上一页
              </Button>
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={offset + rows.length >= total || signalsQuery.isFetching}
                onClick={() => setOffset(offset + limit)}
              >
                下一页
              </Button>
            </div>
          </div>
        ) : null}
      </CardContent>
      {detailId != null ? (
        <SignalDetailDialog
          ruleId={ruleId}
          versionNo={versionNo}
          signalId={detailId}
          onClose={() => setDetailId(null)}
        />
      ) : null}
    </Card>
  );
}

function SignalDetailDialog({
  ruleId,
  versionNo,
  signalId,
  onClose,
}: {
  ruleId: number;
  versionNo: number;
  signalId: number;
  onClose: () => void;
}) {
  const query = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId, versionNo, "signals", "detail", signalId],
    queryFn: () => getStrategyRuleSignal(ruleId, versionNo, signalId),
    retry: false,
    staleTime: 30_000,
  });
  const fact = query.data?.fact ?? null;
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>信号 #{signalId}</DialogTitle>
          <DialogDescription>快照 · 特征 · 拒因</DialogDescription>
        </DialogHeader>
        {query.isPending ? (
          <Skeleton className="h-48 w-full" />
        ) : query.isError ? (
          <ErrorState
            message={strategyRuleErrorMessage(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : fact ? (
          <div className="space-y-3 text-sm">
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <InfoCell label="状态" value={signalStatusLabel(fact.signal.status)} />
              <InfoCell label="代码" value={fact.signal.code} mono />
              <InfoCell label="腿 / 模式" value={`${signalLegLabel(fact.signal.leg)} · ${signalModeLabel(fact.signal.mode)}`} />
              <InfoCell label="时间" value={formatTradeTime(fact.as_of ?? fact.signal.as_of)} />
              <InfoCell label="拒因" value={fact.reject_code ?? "—"} mono />
              <InfoCell label="订单" value={fact.signal.order_id != null ? `#${fact.signal.order_id}` : "—"} />
              <InfoCell label="参考价" value={formatPrice(fact.signal.ref_price)} />
              <InfoCell label="意图价 / 量" value={`${formatPrice(fact.signal.intent_price)} / ${fact.signal.intent_qty ?? "—"}`} />
            </div>
            <div>
              <div className="mb-1 text-sm font-medium">特征 features</div>
              <pre className="max-h-56 overflow-auto rounded-md border bg-muted/40 p-2 font-mono text-xs">
                {JSON.stringify(fact.features ?? fact.signal.features ?? null, null, 2)}
              </pre>
            </div>
            <div>
              <div className="mb-1 text-sm font-medium">快照 snapshot</div>
              <pre className="max-h-64 overflow-auto rounded-md border bg-muted/40 p-2 font-mono text-xs">
                {JSON.stringify(fact.snapshot ?? fact.signal.snapshot ?? null, null, 2)}
              </pre>
            </div>
          </div>
        ) : (
          <EmptyState message={query.data?.gap ?? "信号不存在或无权访问"} />
        )}
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            关闭
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function StatsTab({ ruleId, versionNo }: { ruleId: number; versionNo: number }) {
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [applied, setApplied] = useState<{ start?: string; end?: string }>({});

  const statsQuery = useQuery({
    queryKey: ["strategy", "rules", "detail", ruleId, versionNo, "stats", applied.start ?? "", applied.end ?? ""],
    queryFn: () =>
      getStrategyRuleStats(ruleId, versionNo, {
        start_date: applied.start,
        end_date: applied.end,
      }),
    retry: false,
    refetchInterval: 15_000,
  });
  const fact: RuleStatsFact | null = statsQuery.data?.fact ?? null;

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle as="h2" className="text-sm">按日统计</CardTitle>
        <div className="flex flex-wrap items-end gap-2">
          <div className="space-y-1">
            <Label htmlFor="stats-start">开始</Label>
            <Input
              id="stats-start"
              className="h-8 w-36"
              type="date"
              value={startDate}
              onChange={(event) => setStartDate(event.target.value)}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor="stats-end">结束</Label>
            <Input
              id="stats-end"
              className="h-8 w-36"
              type="date"
              value={endDate}
              onChange={(event) => setEndDate(event.target.value)}
            />
          </div>
          <Button
            type="button"
            size="sm"
            onClick={() =>
              setApplied({
                start: startDate.trim() || undefined,
                end: endDate.trim() || undefined,
              })
            }
          >
            查询
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-4 p-4">
        {statsQuery.isLoading ? (
          <TableSkeleton rows={4} />
        ) : statsQuery.isError && !fact ? (
          <ErrorState
            inline
            message={strategyRuleErrorMessage(statsQuery.error)}
            onRetry={() => void statsQuery.refetch()}
          />
        ) : !fact ? (
          <EmptyState inline message={statsQuery.data?.gap ?? "统计暂不可用"} />
        ) : (
          <>
            {statsQuery.data?.gap ? (
              <p className="text-xs text-muted-foreground">{statsQuery.data.gap}</p>
            ) : null}
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              <StatBox label="评估次数" value={String(fact.totals.stats.evaluations)} />
              <StatBox label="入场次数" value={String(fact.totals.stats.entries)} />
              <StatBox label="发单" value={String(fact.totals.signals.live.placed)} />
              <StatBox label="拒单" value={String(fact.totals.signals.live.rejected)} />
              <StatBox label="影子触发" value={String(fact.totals.signals.shadow.total)} />
              <StatBox label="成交（买/卖）" value={`${fact.totals.fills.buy_count} / ${fact.totals.fills.sell_count}`} />
              <StatBox label="成交额（买）" value={moneyText(fact.totals.fills.buy_amount)} />
              <StatBox label="已实现盈亏" value={pnlText(fact.totals.fills.realized_pnl)} />
            </div>
            {fact.days.length === 0 ? (
              <EmptyState inline message="所选区间内没有数据" />
            ) : (
              <>
                <div className="overflow-x-auto">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>交易日</TableHead>
                        <TableHead>评估</TableHead>
                        <TableHead>入场</TableHead>
                        <TableHead>发单</TableHead>
                        <TableHead>拒单</TableHead>
                        <TableHead>影子触发</TableHead>
                        <TableHead>成交(买/卖)</TableHead>
                        <TableHead>已实现盈亏</TableHead>
                        <TableHead>跳过原因 Top</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {fact.days.map((day) => (
                        <TableRow key={day.trade_date}>
                          <TableCell className="whitespace-nowrap text-xs tabular-nums">
                            {day.trade_date}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.stats ? day.stats.evaluations : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.stats ? day.stats.entries : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.signals ? day.signals.live.placed : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.signals ? day.signals.live.rejected : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.signals ? day.signals.shadow.total : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.fills ? `${day.fills.buy_count} / ${day.fills.sell_count}` : "—"}
                          </TableCell>
                          <TableCell className="text-xs tabular-nums">
                            {day.exits ? pnlText(day.exits.realized_pnl) : "—"}
                          </TableCell>
                          <TableCell className="text-xs text-muted-foreground">
                            {day.skips.length > 0
                              ? day.skips
                                  .slice(0, 3)
                                  .map((s) => `${skipReasonLabel(s.reason)}×${s.count}`)
                                  .join(" · ")
                              : "—"}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
                {fact.totals.signals.reject_codes &&
                Object.keys(fact.totals.signals.reject_codes).length > 0 ? (
                  <div className="space-y-1">
                    <div className="text-xs font-medium text-muted-foreground">拒因分布</div>
                    <div className="flex flex-wrap gap-2">
                      {Object.entries(fact.totals.signals.reject_codes).map(([code, count]) => (
                        <Badge key={code} variant="outline" className="font-mono">
                          {code} × {count}
                        </Badge>
                      ))}
                    </div>
                  </div>
                ) : null}
                <p className="text-xs text-muted-foreground tabular-nums">
                  区间 {fact.start_date ?? "最早"} ~ {fact.end_date ?? "最新"} · {fact.day_count} 天 ·
                  缺口节拍 {fact.totals.stats.gap_ticks} · 拒单上限触发 {fact.totals.stats.rejects_autostop}
                </p>
              </>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}

function StatBox({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-md border px-3 py-2">
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-sm font-medium tabular-nums">{value}</div>
    </div>
  );
}
