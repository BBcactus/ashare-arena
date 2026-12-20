/**
 * 风控与运维页（`/admin-v2/risk`，旧 `AdminRiskPage.tsx` 的 v2 对等页，T1.2）。
 *
 * 五张卡：紧急停止 `#kill-switch`、熔断列表 `#circuit-breakers`、初始配额 `#quotas`、
 * 自检 `#selftest`、异常暂停规则 `#anomaly`。数据读取/写入与旧页同一组 API，
 * 轮询（熔断状态 15s，弹窗打开时暂停）、失效映射和成功 toast 走 v2 的 hooks；
 * 展示与纯逻辑在 `RiskCards.tsx` / `RiskDialogs.tsx` / `risk-model.ts`。
 */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";

import {
  clearAdminRiskBreaker,
  getAdminRiskStatus,
  listAdminConfig,
  runAdminRiskChecks,
  setAdminKillSwitch,
  updateAdminConfig,
  type AdminRiskBreaker,
  type AdminRiskChecksReport,
  type AdminRiskStatus,
} from "@/lib/admin-api";

import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import {
  AnomalyCard,
  BreakerCard,
  KillSwitchCard,
  QuotaCard,
  SelfCheckCard,
} from "./RiskCards";
import { ClearBreakerDialog, KillSwitchDialog } from "./RiskDialogs";
import {
  applyQuotaEdit,
  BREAKER_DEFAULT_FILTER,
  clearBreakerDialogError,
  clearBreakerSuccessToast,
  dirtyQuotaFields,
  KILL_SWITCH_POLL_MS,
  killSwitchDialogError,
  killSwitchSuccessToast,
  quotaSaveSuccessToast,
  RISK_CONFIG_GROUP,
  riskPollingPaused,
  saveDirtyQuotaFields,
  selfCheckSuccessToast,
  type BreakerFilter,
} from "./risk-model";

export function RiskPage() {
  const [filter, setFilter] = useState<BreakerFilter>(BREAKER_DEFAULT_FILTER);
  const [switchOpen, setSwitchOpen] = useState(false);
  const [clearing, setClearing] = useState<AdminRiskBreaker | null>(null);
  const [quotaEdits, setQuotaEdits] = useState<Record<string, string>>({});

  const riskStatus = useLiveQuery<AdminRiskStatus>({
    queryKey: qk.risk.status({ status: filter }),
    queryFn: () => getAdminRiskStatus(filter),
    intervalMs: KILL_SWITCH_POLL_MS,
    paused: riskPollingPaused(switchOpen, clearing !== null),
  });
  const config = useQuery({
    queryKey: qk.config.list(RISK_CONFIG_GROUP),
    queryFn: () => listAdminConfig(RISK_CONFIG_GROUP),
  });

  const statusData = riskStatus.data;
  const killSwitch = statusData?.kill_switch ?? null;
  const breakers = statusData?.breakers ?? [];
  const entries = config.data?.items ?? [];
  const dirtyFields = dirtyQuotaFields(entries, quotaEdits);

  const toggle = useAdminMutation<unknown, { enabled: boolean; reason: string }>({
    mutationFn: ({ enabled, reason }) => setAdminKillSwitch(enabled, reason),
    invalidates: () => adminInvalidationKeys("risk.setKillSwitch"),
    toastOnError: false,
    successToast: ({ enabled }) => killSwitchSuccessToast(enabled),
    onSuccess: () => setSwitchOpen(false),
  });

  const clear = useAdminMutation<unknown, { id: number; note: string }>({
    mutationFn: ({ id, note }) => clearAdminRiskBreaker(id, note),
    invalidates: () => adminInvalidationKeys("risk.clearBreaker"),
    toastOnError: false,
    successToast: ({ id }) => clearBreakerSuccessToast(id),
    onSuccess: () => setClearing(null),
  });

  const selfCheck = useAdminMutation<AdminRiskChecksReport, void>({
    mutationFn: () => runAdminRiskChecks(),
    invalidates: () => adminInvalidationKeys("risk.runChecks"),
    toastOnError: false,
    successToast: (_variables, report) => selfCheckSuccessToast(report),
  });

  const saveQuota = useAdminMutation<number, void>({
    mutationFn: () =>
      saveDirtyQuotaFields(dirtyFields, entries, quotaEdits, updateAdminConfig),
    invalidates: () => adminInvalidationKeys("config.update"),
    toastOnError: false,
    successToast: (_variables, count) => quotaSaveSuccessToast(count),
    onSuccess: () => setQuotaEdits({}),
  });

  const handleQuotaEditChange = (key: string, raw: string) => {
    if (saveQuota.isError) saveQuota.reset();
    setQuotaEdits((current) => applyQuotaEdit(current, key, raw));
  };

  const handleQuotaDiscard = () => {
    setQuotaEdits({});
    saveQuota.reset();
  };

  const openKillSwitchDialog = () => {
    toggle.reset();
    setSwitchOpen(true);
  };

  const handleKillSwitchOpenChange = (open: boolean) => {
    if (!open) toggle.reset();
    setSwitchOpen(open);
  };

  const handleKillSwitchConfirm = (reason: string) => {
    if (!killSwitch) return;
    toggle.mutate({ enabled: !killSwitch.enabled, reason });
  };

  const openClearDialog = (breaker: AdminRiskBreaker) => {
    clear.reset();
    setClearing(breaker);
  };

  const handleClearOpenChange = (open: boolean) => {
    if (open) return;
    clear.reset();
    setClearing(null);
  };

  const handleClearConfirm = (breaker: AdminRiskBreaker, note: string) => {
    clear.mutate({ id: breaker.id, note });
  };

  const riskError = riskStatus.isError
    ? (riskStatus.error ?? new Error("加载失败"))
    : undefined;
  const configError = config.isError
    ? (config.error ?? new Error("加载失败"))
    : undefined;

  return (
    <div className="space-y-4">
      <PageHeader
        title="风控与运维"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={riskStatus.dataUpdatedAt ?? 0}
            isFetching={riskStatus.isFetching}
            intervalMs={KILL_SWITCH_POLL_MS}
            onRefresh={() => {
              void riskStatus.refetch();
            }}
          />
        }
      />

      <section id="kill-switch" aria-label="紧急停止" className="scroll-mt-24">
        <KillSwitchCard
          killSwitch={killSwitch}
          isLoading={riskStatus.isLoading}
          isPending={toggle.isPending}
          onToggleClick={openKillSwitchDialog}
        />
      </section>

      <section id="circuit-breakers" aria-label="熔断" className="scroll-mt-24">
        <BreakerCard
          filter={filter}
          onFilterChange={setFilter}
          breakers={breakers}
          isLoading={riskStatus.isLoading}
          error={riskError}
          onRetry={() => {
            void riskStatus.refetch();
          }}
          onClearClick={openClearDialog}
        />
      </section>

      <section id="quotas" aria-label="初始配额" className="scroll-mt-24">
        <QuotaCard
          entries={entries}
          edits={quotaEdits}
          onEditChange={handleQuotaEditChange}
          onDiscard={handleQuotaDiscard}
          onSave={() => saveQuota.mutate()}
          isLoading={config.isLoading}
          error={configError}
          onRetry={() => {
            void config.refetch();
          }}
          isSaving={saveQuota.isPending}
          saveError={saveQuota.isError ? saveQuota.error : undefined}
        />
      </section>

      <section id="selftest" aria-label="自检" className="scroll-mt-24">
        <SelfCheckCard
          report={selfCheck.data ?? null}
          isPending={selfCheck.isPending}
          isError={selfCheck.isError}
          error={selfCheck.error}
          onRun={() => selfCheck.mutate()}
        />
      </section>

      <section id="anomaly" aria-label="异常暂停规则" className="scroll-mt-24">
        <AnomalyCard thresholds={statusData?.anomaly_thresholds ?? null} />
      </section>

      <KillSwitchDialog
        open={switchOpen}
        enabled={killSwitch?.enabled === true}
        isPending={toggle.isPending}
        error={killSwitchDialogError(toggle.isError, toggle.error)}
        onOpenChange={handleKillSwitchOpenChange}
        onConfirm={handleKillSwitchConfirm}
      />

      <ClearBreakerDialog
        breaker={clearing}
        isPending={clear.isPending}
        error={clearBreakerDialogError(clear.isError, clear.error)}
        onOpenChange={handleClearOpenChange}
        onConfirm={handleClearConfirm}
      />
    </div>
  );
}

export default RiskPage;
