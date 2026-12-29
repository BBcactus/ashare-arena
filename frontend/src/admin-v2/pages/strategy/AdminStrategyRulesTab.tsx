/**
 * 管理后台 v2 · 策略管理「策略规则」tab（item 642，S4）。
 *
 * - 只读列出全平台声明式盘中策略规则（含 owner / agent）与账户开关状态；
 * - 管理端只做紧急操作：暂停（撤在途）/ 退役（整条规则，需输入 rule_key）/ 账户暂停开关；
 *   其余状态推进（校验、门槛、影子、激活、新建版本）在用户端或 agent 侧完成；
 * - 每次紧急写操作都走确认框（必填原因）并由后端写审计（actor=admin）；
 * - 六态：首载骨架、首载错误带 request_id 重试、旧数据刷新失败保留旧行 + 「非最新」、
 *   刷新中 UpdatingNotice、gap 不伪造、空态。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";

import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
import { Select } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import {
  getAdminStrategyHealth,
  listAdminStrategyAccountSwitches,
  listAdminStrategyRules,
  pauseAdminStrategyRule,
  retireAdminStrategyRule,
  setAdminStrategyAccountSwitch,
  type StrategyEnvelope,
} from "@/lib/admin-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import { formatTradeTime } from "@/lib/format";
import {
  adminPauseCallVersion,
  adminPauseImpact,
  adminPauseTarget,
  adminPauseVersionText,
  clampListOffset,
  shadowProgressText,
  type AdminPauseTarget,
} from "@/lib/strategy-rule-actions";
import {
  autoStopReasonLabel,
  ruleStatusLabel,
  ruleStatusTone,
} from "@/lib/strategy-rule-format";
import type { StrategyRuleListItem } from "@/lib/strategy-rule-types";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { asyncErrorRequestId } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { DataTable, type DataTableColumn } from "../../ui/data-table";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { PageTabs } from "../../ui/page-tabs";
import { StatusBadge, type StatusTone } from "../../ui/status-badge";
import { ErrorState, UpdatingNotice } from "../../ui/states";
import { Skeleton } from "@/components/ui/skeleton";
import { AdminStrategyRuleDetailSheet } from "./AdminStrategyRuleDetailSheet";
import { STRATEGY_TABS, strategyRefreshFailureMessage } from "./strategy-model";

const PAGE_SIZE = 50;

function toStatusTone(status: string): StatusTone {
  const tone = ruleStatusTone(status);
  return tone === "info" ? "info" : tone;
}

const STATUS_OPTIONS = [
  "draft",
  "validated",
  "replay_checked",
  "shadow",
  "active",
  "paused",
  "standby",
  "auto_stopped",
  "retired",
] as const;

type PendingAction =
  | {
      readonly kind: "pause";
      readonly rule: StrategyRuleListItem;
      readonly target: AdminPauseTarget;
    }
  | { readonly kind: "retire"; readonly rule: StrategyRuleListItem }
  | { readonly kind: "switchOn"; readonly accountId: string; readonly accountName: string };

export function AdminStrategyRulesTab() {
  const [offset, setOffset] = React.useState(0);
  const [status, setStatus] = React.useState<string>("all");
  const [targetRuleId, setTargetRuleId] = React.useState<number | null>(null);
  const [pending, setPending] = React.useState<PendingAction | null>(null);
  const [switchTarget, setSwitchTarget] = React.useState<{
    readonly accountId: string;
    readonly enabled: boolean;
  } | null>(null);

  const rulesQuery = useQuery({
    queryKey: [...qk.strategy.rules(), offset, status],
    queryFn: () =>
      listAdminStrategyRules({
        status: status === "all" ? undefined : status,
        limit: PAGE_SIZE,
        offset,
      }),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const switchesQuery = useQuery({
    queryKey: qk.strategy.ruleSwitches(),
    queryFn: () => listAdminStrategyAccountSwitches(),
    retry: false,
    refetchOnWindowFocus: true,
  });
  const healthQuery = useQuery({
    queryKey: qk.strategy.ruleHealth(),
    queryFn: () => getAdminStrategyHealth(),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const rows = rulesQuery.data?.fact?.items ?? [];
  const total = rulesQuery.data?.fact?.total ?? rows.length;
  const hasMore = offset + rows.length < total;
  const hasData = rulesQuery.data !== undefined;
  const firstLoading = rulesQuery.isLoading && !hasData;
  const updating =
    (rulesQuery.isFetching || switchesQuery.isFetching) && hasData;
  const staleError =
    hasData && (rulesQuery.error || switchesQuery.error || healthQuery.error)
      ? (rulesQuery.error ?? switchesQuery.error ?? healthQuery.error)
      : null;
  const gapMessage =
    hasData && rulesQuery.data?.fact === null
      ? rulesQuery.data.gap?.trim() || "策略规则暂不可用"
      : null;

  const switchByAccount = React.useMemo(() => {
    const map = new Map<string, { enabled: boolean; account_name: string | null | undefined }>();
    for (const item of switchesQuery.data?.fact?.items ?? []) {
      map.set(item.account_id, {
        enabled: item.enabled,
        account_name: item.account_name,
      });
    }
    return map;
  }, [switchesQuery.data]);

  const health = healthQuery.data?.fact ?? null;
  const healthFirstLoading = healthQuery.isLoading && healthQuery.data === undefined;
  const healthError = healthQuery.error && !health ? healthQuery.error : null;
  const healthStaleError = healthQuery.error && health ? healthQuery.error : null;
  React.useEffect(() => {
    if (!hasData || rulesQuery.isFetching) return;
    if (rows.length === 0 && offset > 0 && offset >= total) {
      setOffset(clampListOffset(offset, total, PAGE_SIZE));
    }
  }, [hasData, rulesQuery.isFetching, rows.length, offset, total]);

  const pauseRule = pending?.kind === "pause" ? pending.rule : null;
  const pauseTarget = pending?.kind === "pause" ? pending.target : null;
  const pauseVersion = pauseTarget ? adminPauseCallVersion(pauseTarget) : null;
  const retireRule = pending?.kind === "retire" ? pending.rule : null;
  const switchOnPending = pending?.kind === "switchOn" ? pending : null;

  const refresh = React.useCallback(() => {
    void rulesQuery.refetch();
    void switchesQuery.refetch();
    void healthQuery.refetch();
  }, [rulesQuery, switchesQuery, healthQuery]);

  const switchMutation = useAdminMutation<
    StrategyEnvelope<unknown>,
    { accountId: string; enabled: boolean; reason: string }
  >({
    mutationFn: (vars) =>
      setAdminStrategyAccountSwitch(vars.accountId, {
        enabled: vars.enabled,
        reason: vars.reason || undefined,
      }).then((result) => result as StrategyEnvelope<unknown>),
    invalidates: () => adminInvalidationKeys("strategyRules.setAccountSwitch"),
    successToast: (vars) =>
      vars.enabled ? "已暂停该账户的策略规则交易" : "已恢复该账户的策略规则交易",
  });

  const columns: readonly DataTableColumn<StrategyRuleListItem>[] = [
    {
      id: "rule",
      header: "规则",
      cell: (item) => (
        <span className="text-xs">
          <span className="font-medium">{item.name}</span>
          <span className="ml-1 font-mono text-muted-foreground">
            {item.rule_key}#{item.id}
          </span>
        </span>
      ),
    },
    {
      id: "owner",
      header: "归属",
      hideOnMobile: true,
      cell: (item) => (
        <span className="font-mono text-[11px] text-muted-foreground">
          {item.account_id.slice(0, 8)}
          {item.agent_id ? ` · ${item.agent_id.slice(0, 8)}` : ""}
        </span>
      ),
    },
    {
      id: "status",
      header: "状态",
      cell: (item) => (
        <span className="inline-flex flex-wrap items-center gap-1">
          <StatusBadge tone={toStatusTone(item.status)}>
            {ruleStatusLabel(item.status)}
          </StatusBadge>
          {item.auto_stop_reason ? (
            <span className="text-[11px] text-destructive">
              {autoStopReasonLabel(item.auto_stop_reason)}
            </span>
          ) : null}
        </span>
      ),
    },
    {
      id: "version",
      header: "版本",
      cell: (item) => (
        <span className="text-xs tabular-nums">v{item.current_version}</span>
      ),
    },
    {
      id: "binding",
      header: "绑定",
      hideOnMobile: true,
      cell: (item) => (
        <span className="text-xs text-muted-foreground">
          {item.trial_budget_id != null ? `预算 #${item.trial_budget_id}` : "无预算"}
          {item.playbook_key ? ` · ${item.playbook_key}` : ""}
        </span>
      ),
    },
    {
      id: "shadow",
      header: "影子进度",
      hideOnMobile: true,
      cell: (item) => (
        <span className="text-xs tabular-nums text-muted-foreground">
          {shadowProgressText(item.shadow_progress)}
        </span>
      ),
    },
    {
      id: "switch",
      header: "账户开关",
      cell: (item) => {
        if (switchesQuery.isLoading && !switchesQuery.data) {
          return <Skeleton className="h-5 w-24" aria-label="账户开关加载中" />;
        }
        if (switchesQuery.isError && !switchesQuery.data) {
          return (
            <span className="inline-flex items-center gap-1.5 text-[11px] text-muted-foreground">
              <span>未知</span>
              <Button
                type="button"
                size="sm"
                variant="ghost"
                className="h-6 px-1.5 text-[11px]"
                onClick={() => void switchesQuery.refetch()}
              >
                重试
              </Button>
            </span>
          );
        }
        const state = switchByAccount.get(item.account_id);
        const enabled = state?.enabled;
        const label = `账户 ${state?.account_name || item.account_id.slice(0, 8)} 策略执行暂停开关`;
        return (
          <span className="inline-flex items-center gap-2">
            <Switch
              checked={enabled === true}
              aria-label={label}
              disabled={switchMutation.isPending || enabled === undefined}
              onCheckedChange={(next) => {
                if (next) {
                  setPending({
                    kind: "switchOn",
                    accountId: item.account_id,
                    accountName: state?.account_name || item.account_id.slice(0, 8),
                  });
                } else {
                  setSwitchTarget({ accountId: item.account_id, enabled: false });
                }
              }}
            />
            <span className="text-[11px] text-muted-foreground">
              {enabled === undefined ? "未知" : enabled ? "已暂停" : "正常"}
            </span>
          </span>
        );
      },
    },
    {
      id: "updated",
      header: "更新",
      hideOnMobile: true,
      cell: (item) => (
        <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
          {formatTradeTime(item.updated_at)}
        </span>
      ),
    },
  ];

  const pauseMutation = useAdminMutation<
    StrategyEnvelope<unknown>,
    { ruleId: number; version: number; reason: string }
  >({
    mutationFn: (vars) =>
      pauseAdminStrategyRule(vars.ruleId, vars.version, {
        cancel_open_buys: true,
        reason: vars.reason,
      }).then((result) => result as StrategyEnvelope<unknown>),
    invalidates: () => adminInvalidationKeys("strategyRules.pause"),
    successToast: () => "已紧急暂停并撤销未成交买单",
    toastOnError: false,
    onSuccess: () => setPending(null),
  });

  const retireMutation = useAdminMutation<
    StrategyEnvelope<unknown>,
    { ruleId: number; reason: string }
  >({
    mutationFn: (vars) =>
      retireAdminStrategyRule(vars.ruleId, {
        confirm: true,
        reason: vars.reason,
      }).then((result) => result as StrategyEnvelope<unknown>),
    invalidates: () => adminInvalidationKeys("strategyRules.retire"),
    successToast: () => "已紧急退役该规则",
    toastOnError: false,
    onSuccess: () => setPending(null),
  });

  const offSwitchMutation = useAdminMutation<
    StrategyEnvelope<unknown>,
    { accountId: string }
  >({
    mutationFn: (vars) =>
      setAdminStrategyAccountSwitch(vars.accountId, {
        enabled: false,
        reason: "管理端恢复账户策略执行",
      }).then((result) => result as StrategyEnvelope<unknown>),
    invalidates: () => adminInvalidationKeys("strategyRules.setAccountSwitch"),
    successToast: () => "已恢复该账户的策略规则交易",
    onSuccess: () => setSwitchTarget(null),
  });

  return (
    <div className="space-y-6" data-slot="admin-strategy-rules-tab">
      <PageHeader
        title="策略管理"
        purpose="角色约束风控（mandate）并限定允许打法，打法定义可复用的交易模板。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={rulesQuery.dataUpdatedAt ?? 0}
            isFetching={rulesQuery.isFetching}
            onRefresh={refresh}
          />
        }
        tabs={<PageTabs tabs={STRATEGY_TABS} defaultValue="roles" />}
      />

      {healthFirstLoading ? (
        <Card>
          <CardContent className="p-4">
            <Skeleton className="h-20 w-full" />
          </CardContent>
        </Card>
      ) : healthError ? (
        <Card>
          <CardContent className="p-4">
            <ErrorState
              inline
              message={`加载运行健康失败：${adminErrorMessage(healthError)}`}
              requestId={asyncErrorRequestId(healthError)}
              onRetry={() => void healthQuery.refetch()}
            />
          </CardContent>
        </Card>
      ) : health ? (
        <Card>
          <CardHeaderRow>
            <CardTitle as="h2" className="flex items-center gap-1.5 text-sm">
              运行健康
              {healthStaleError ? <StatusBadge tone="warning">非最新</StatusBadge> : null}
            </CardTitle>
            {!health.enabled ? (
              <StatusBadge tone="neutral">功能未启用</StatusBadge>
            ) : health.ring_available ? (
              <StatusBadge tone="success">行情流可用</StatusBadge>
            ) : (
              <StatusBadge tone="warning">行情流不可用</StatusBadge>
            )}
          </CardHeaderRow>
          <CardContent className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
            <div>
              <div className="text-muted-foreground">运行中 / 影子</div>
              <div className="tabular-nums">
                {health.active_versions} / {health.shadow_versions}
              </div>
            </div>
            <div>
              <div className="text-muted-foreground">24h 自动停用</div>
              <div className="tabular-nums">{health.auto_stopped_24h}</div>
            </div>
            <div>
              <div className="text-muted-foreground">账户开关开启</div>
              <div className="tabular-nums">{health.account_switches_on}</div>
            </div>
            <div>
              <div className="text-muted-foreground">过期门槛 / 孤儿持仓</div>
              <div className="tabular-nums">
                {health.expired_gates} / {health.orphan_positions}
              </div>
            </div>
          </CardContent>
          {healthStaleError ? (
            <CardContent className="pt-0">
              <ErrorState
                inline
                message={`刷新运行健康失败，下面仍是上次的结果：${adminErrorMessage(healthStaleError)}`}
                requestId={asyncErrorRequestId(healthStaleError)}
                onRetry={() => void healthQuery.refetch()}
              />
            </CardContent>
          ) : null}
        </Card>
      ) : null}

      <Card>
        <CardHeaderRow>
          <CardTitle as="h2" className="text-sm">
            策略规则
            {hasData ? (
              <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
                {total}
              </span>
            ) : null}
          </CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            <Select
              className="h-8 w-32"
              aria-label="按状态筛选策略规则"
              value={status}
              onChange={(event) => {
                setStatus(event.target.value);
                setOffset(0);
              }}
            >
              <option value="all">全部状态</option>
              {STATUS_OPTIONS.map((value) => (
                <option key={value} value={value}>
                  {ruleStatusLabel(value)}
                </option>
              ))}
            </Select>
          </div>
        </CardHeaderRow>
        <CardContent className="space-y-3">
          {staleError ? (
            <div className="flex flex-wrap items-center gap-2">
              <ErrorState
                inline
                message={strategyRefreshFailureMessage(staleError)}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={refresh}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </div>
          ) : null}
          {updating ? <UpdatingNotice /> : null}
          <DataTable<StrategyRuleListItem>
            columns={columns}
            rows={rows}
            rowKey={(item) => String(item.id)}
            isLoading={firstLoading}
            error={hasData ? undefined : (rulesQuery.error ?? undefined)}
            isEmpty={rows.length === 0}
            empty={{
              message:
                gapMessage ??
                (status === "all" ? "还没有策略规则" : "该状态下没有策略规则"),
            }}
            onRetry={refresh}
            actionsHeader="操作"
            mobileLayout="cards"
            rowActions={(item) => (
              <span className="inline-flex flex-wrap items-center gap-1">
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  aria-label={`查看策略规则「${item.name}」`}
                  onClick={() => setTargetRuleId(item.id)}
                >
                  查看
                </Button>
                {(() => {
                  const target = adminPauseTarget(item);
                  if (target.kind === "none") {
                    return (
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        disabled
                        aria-label={`无可暂停的 active 版本「${item.name}」`}
                        title="当前没有运行中（active）的版本"
                      >
                        紧急暂停
                      </Button>
                    );
                  }
                  return (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      aria-label={`紧急暂停策略规则「${item.name}」${adminPauseVersionText(target)}`}
                      onClick={() => setPending({ kind: "pause", rule: item, target })}
                    >
                      紧急暂停 {adminPauseVersionText(target)}
                    </Button>
                  );
                })()}
                {item.status !== "retired" ? (
                  <Button
                    type="button"
                    size="sm"
                    variant="destructive"
                    aria-label={`紧急退役策略规则「${item.name}」`}
                    onClick={() => setPending({ kind: "retire", rule: item })}
                  >
                    退役
                  </Button>
                ) : null}
              </span>
            )}
          />
          {hasData && total > 0 && (offset > 0 || hasMore || rows.length > 0) ? (
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-xs text-muted-foreground tabular-nums">
                {offset + 1}–{offset + rows.length} / {total}
              </span>
              <div className="flex gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={offset === 0 || rulesQuery.isFetching}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  上一页
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={!hasMore || rulesQuery.isFetching}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  下一页
                </Button>
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>

      {targetRuleId !== null ? (
        <AdminStrategyRuleDetailSheet
          ruleId={targetRuleId}
          onClose={() => setTargetRuleId(null)}
        />
      ) : null}

      <ConfirmDialog
        open={pauseRule !== null}
        onOpenChange={(next) => {
          if (!next && !pauseMutation.isPending) setPending(null);
        }}
        title={
          pauseRule && pauseTarget
            ? `紧急暂停「${pauseRule.name}」${adminPauseVersionText(pauseTarget)}`
            : "紧急暂停"
        }
        impact={pauseTarget ? adminPauseImpact(pauseTarget) : ""}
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
          if (!pauseRule || pauseVersion == null) return;
          pauseMutation.reset();
          pauseMutation.mutate({
            ruleId: pauseRule.id,
            version: pauseVersion,
            reason,
          });
        }}
      />

      <ConfirmDialog
        open={retireRule !== null}
        onOpenChange={(next) => {
          if (!next && !retireMutation.isPending) setPending(null);
        }}
        title={retireRule ? `紧急退役「${retireRule.name}」` : "紧急退役"}
        impact={
          retireRule
            ? `退役整条规则为不可逆终态：所有版本停止运行并撤销未成交买单；已成交持仓保留。输入 rule_key「${retireRule.rule_key}」确认。`
            : ""
        }
        confirmLabel="退役"
        pendingLabel="退役中…"
        tone="danger"
        requireText={retireRule?.rule_key}
        requireReason
        reasonLabel="退役原因"
        reasonMaxLength={500}
        reasonPlaceholder="为什么紧急退役这条规则"
        isPending={retireMutation.isPending}
        error={retireMutation.isError ? adminErrorMessage(retireMutation.error) : null}
        onConfirm={({ reason }) => {
          if (!retireRule) return;
          retireMutation.reset();
          retireMutation.mutate({ ruleId: retireRule.id, reason });
        }}
      />

      <ConfirmDialog
        open={switchOnPending !== null}
        onOpenChange={(next) => {
          if (!next && !switchMutation.isPending) setPending(null);
        }}
        title={
          switchOnPending
            ? `暂停账户「${switchOnPending.accountName}」的策略规则交易`
            : "暂停账户策略规则交易"
        }
        impact="开启后该账户下所有策略规则都不再发新单（fail-closed），已挂未成交买单由后端撤销。"
        confirmLabel="暂停"
        pendingLabel="提交中…"
        tone="danger"
        requireReason
        reasonLabel="暂停原因"
        reasonMaxLength={500}
        isPending={switchMutation.isPending}
        error={switchMutation.isError ? adminErrorMessage(switchMutation.error) : null}
        onConfirm={({ reason }) => {
          if (!switchOnPending) return;
          switchMutation.reset();
          switchMutation.mutate(
            { accountId: switchOnPending.accountId, enabled: true, reason },
            { onSuccess: () => setPending(null) },
          );
        }}
      />

      <ConfirmDialog
        open={switchTarget !== null}
        onOpenChange={(next) => {
          if (!next && !offSwitchMutation.isPending) setSwitchTarget(null);
        }}
        title="恢复该账户的策略规则交易"
        impact="关闭账户暂停开关后，该账户下处于 active 且健康的策略规则可重新发单。"
        confirmLabel="恢复"
        pendingLabel="提交中…"
        isPending={offSwitchMutation.isPending}
        error={
          offSwitchMutation.isError ? adminErrorMessage(offSwitchMutation.error) : null
        }
        onConfirm={() => {
          if (!switchTarget) return;
          offSwitchMutation.reset();
          offSwitchMutation.mutate({ accountId: switchTarget.accountId });
        }}
      />
    </div>
  );
}
