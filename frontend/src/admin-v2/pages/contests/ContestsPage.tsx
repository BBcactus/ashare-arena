/**
 * 比赛管理页（T2.3，parity #4）：`/admin-v2/contests` 与 `/admin-v2/contests/:contestId`。
 *
 * - 选中赛事进 URL：左侧列表是 `Link`，`:contestId` 合法时刷新仍保留选中；非法 id
 *   判「所选赛事已不在列表中」而不是静默回落第一项（`parseContestIdParam` +
 *   `resolveContestSelection`）；
 * - 新建/编辑用 `FormSheet`，推进/取消/结算/拒绝报名用 `ConfirmDialog`（取消原因可选、
 *   拒绝原因必填，均按旧页现状），提示词模板用 `DetailSheet`；旧的 6 个 Dialog 全部收敛；
 * - 列表 30s 轮询（`useLiveQuery`）；`ConfirmDialog` 绑定打开时的目标快照，轮询刷新发现
 *   目标缺失/状态变化/选中项变化即锁死并显示失效原因（`invalidateContestAction`）；
 * - 切换赛事重置未保存草稿：详情整体以 `contestScopedKey(selected.id)` 为 key 重建；
 * - 列表六态与错误统一：`AsyncContent` + `adminErrorMessage`（旧数据保留 + 琥珀横幅）；
 * - 权限：页面路由要求 `contest:contest:read`；写操作要求 `contest:contest:write`，
 *   结算要求 `contest:settle:write`（无权限按钮置灰并说明原因）。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "react-router";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  adminMeQueryOptions,
  cancelAdminContest,
  listAdminContests,
  settleAdminContest,
  transitionAdminContest,
} from "@/lib/admin-api";
import {
  bindContestActionTarget,
  buildContestAdvanceRequest,
  canSubmitContestAction,
  describeContestActionInvalid,
  EMPTY_CONTESTS,
  invalidateContestAction,
  resolveContestSelection,
  type ContestActionState,
} from "@/lib/admin-contest-actions";
import { adminErrorMessage } from "@/lib/admin-errors";
import { cn } from "@/lib/utils";
import type { Contest, ContestStatus } from "@/lib/competition-types";
import { adminInvalidationKeys } from "../../api/invalidate";
import { can } from "../../api/permissions";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import { useLiveQuery } from "../../api/use-live-query";
import { v2Path } from "../../paths";
import { AsyncContent } from "../../ui/async-content";
import { ConfirmDialog } from "../../ui/confirm-dialog";
import { LastUpdated } from "../../ui/last-updated";
import { PageHeader } from "../../ui/page-header";
import { EmptyState } from "../../ui/states";
import { StatusBadge } from "../../ui/status-badge";
import { ContestDetailPanel } from "./ContestDetail";
import { CreateContestSheet } from "./ContestForms";
import { ContestPromptPresetsButton } from "./ContestPromptPresetsSheet";
import {
  CONTESTS_POLL_INTERVAL_MS,
  contestScopedKey,
  contestStatusLabel,
  contestStatusTone,
  contestTargetSummaryText,
  formatContestListMeta,
  parseContestIdParam,
} from "./contest-model";

type ConfirmActionKind = "advance" | "cancel" | "settle";

interface PendingConfirm {
  readonly kind: ConfirmActionKind;
  readonly state: ContestActionState;
  readonly nextStatus: ContestStatus | null;
}

interface CancelVariables {
  readonly contestId: number;
  readonly reason: string;
}

interface SettleVariables {
  readonly contestId: number;
}

interface AdvanceVariables {
  readonly contestId: number;
  readonly status: ContestStatus;
}

const CONFIRM_COPY: Record<
  ConfirmActionKind,
  {
    readonly confirmLabel: string;
    readonly pendingLabel: string;
    readonly errorPrefix: string;
  }
> = {
  advance: {
    confirmLabel: "确认推进",
    pendingLabel: "推进中…",
    errorPrefix: "推进失败",
  },
  cancel: {
    confirmLabel: "确认取消",
    pendingLabel: "取消中…",
    errorPrefix: "取消失败",
  },
  settle: {
    confirmLabel: "确认结算",
    pendingLabel: "结算中…",
    errorPrefix: "结算失败",
  },
};

export function ContestsPage() {
  const params = useParams<{ readonly contestId?: string }>();
  const navigate = useNavigate();
  const selectedId = parseContestIdParam(params.contestId);

  const [confirm, setConfirm] = React.useState<PendingConfirm | null>(null);
  const [confirmError, setConfirmError] = React.useState<string | null>(null);
  const submitLock = React.useRef(false);

  const list = useLiveQuery({
    queryKey: qk.contests.list(),
    queryFn: () => listAdminContests(),
    intervalMs: CONTESTS_POLL_INTERVAL_MS,
  });
  const items = list.data?.items ?? EMPTY_CONTESTS;
  const selection = resolveContestSelection(items, selectedId);
  const selected = selection.contest;

  const me = useQuery(adminMeQueryOptions);
  const principal = me.data ?? null;
  const canWrite = can(principal, "contest:contest:write");
  const canSettle = can(principal, "contest:settle:write");

  const advance = useAdminMutation<unknown, AdvanceVariables>({
    mutationFn: (vars) =>
      transitionAdminContest(vars.contestId, vars.status),
    invalidates: (vars) =>
      adminInvalidationKeys("contests.advance", { contestId: vars.contestId }),
    toastOnError: false,
    onSuccess: () => {
      setConfirm(null);
      setConfirmError(null);
    },
    onError: (cause) =>
      setConfirmError(`${CONFIRM_COPY.advance.errorPrefix}：${adminErrorMessage(cause)}`),
  });

  const cancel = useAdminMutation<unknown, CancelVariables>({
    mutationFn: (vars) => cancelAdminContest(vars.contestId, vars.reason),
    invalidates: (vars) =>
      adminInvalidationKeys("contests.cancel", { contestId: vars.contestId }),
    toastOnError: false,
    onSuccess: () => {
      setConfirm(null);
      setConfirmError(null);
    },
    onError: (cause) =>
      setConfirmError(`${CONFIRM_COPY.cancel.errorPrefix}：${adminErrorMessage(cause)}`),
  });

  const settle = useAdminMutation<unknown, SettleVariables>({
    mutationFn: (vars) => settleAdminContest(vars.contestId),
    invalidates: (vars) =>
      adminInvalidationKeys("contests.settle", { contestId: vars.contestId }),
    toastOnError: false,
    onSuccess: () => {
      setConfirm(null);
      setConfirmError(null);
    },
    onError: (cause) =>
      setConfirmError(`${CONFIRM_COPY.settle.errorPrefix}：${adminErrorMessage(cause)}`),
  });

  const actionPending = cancel.isPending || settle.isPending || advance.isPending;

  React.useEffect(() => {
    setConfirm((prev) => {
      if (!prev) return prev;
      const nextState = invalidateContestAction(prev.state, items, selectedId);
      return nextState === prev.state ? prev : { ...prev, state: nextState };
    });
  }, [items, selectedId]);

  const openConfirm = (kind: ConfirmActionKind) => {
    if (!selected || actionPending) return;
    const advanceRequest =
      kind === "advance" ? buildContestAdvanceRequest(selected) : null;
    if (kind === "advance" && !advanceRequest) return;
    advance.reset();
    cancel.reset();
    settle.reset();
    setConfirmError(null);
    setConfirm({
      kind,
      state: bindContestActionTarget(
        kind === "settle" ? "settle" : "cancel",
        selected,
      ),
      nextStatus: advanceRequest?.status ?? null,
    });
  };

  const closeConfirm = () => {
    if (actionPending) return;
    setConfirm(null);
    setConfirmError(null);
  };

  const submitConfirm = ({ reason }: { readonly reason: string }) => {
    if (!confirm) return;
    if (!canSubmitContestAction(confirm.state, actionPending)) return;
    if (submitLock.current) return;
    const target = confirm.state.target;
    if (confirm.kind === "cancel") {
      if (!canWrite) return;
      submitLock.current = true;
      setConfirmError(null);
      cancel.mutate(
        { contestId: target.contestId, reason: reason.trim() },
        {
          onSettled: () => {
            submitLock.current = false;
          },
        },
      );
      return;
    }
    if (confirm.kind === "settle") {
      if (!canSettle) return;
      submitLock.current = true;
      setConfirmError(null);
      settle.mutate(
        { contestId: target.contestId },
        {
          onSettled: () => {
            submitLock.current = false;
          },
        },
      );
      return;
    }
    if (!canWrite || !confirm.nextStatus) return;
    submitLock.current = true;
    setConfirmError(null);
    advance.mutate(
      { contestId: target.contestId, status: confirm.nextStatus },
      {
        onSettled: () => {
          submitLock.current = false;
        },
      },
    );
  };

  const handleCreated = (created: Contest) => {
    void list.refetch().then(() => {
      navigate(v2Path("contests", { contestId: String(created.id) }));
    });
  };

  const target = confirm?.state.target ?? null;
  const invalidReason = confirm?.state.invalidReason ?? null;
  const kind = confirm?.kind ?? null;
  const copy = kind ? CONFIRM_COPY[kind] : null;
  const kindAllowed =
    kind === "settle" ? canSettle : kind === null ? false : canWrite;
  const confirmDisabled =
    !confirm ||
    !canSubmitContestAction(confirm.state, actionPending) ||
    !kindAllowed;
  const dialogError = invalidReason
    ? `本次确认已失效：${describeContestActionInvalid(invalidReason)}`
    : confirmError;

  const title = !target || !kind
    ? "确认操作"
    : kind === "advance"
      ? `推进赛事「${target.name}」`
      : kind === "cancel"
        ? `取消赛事「${target.name}」`
        : `结算赛事「${target.name}」`;

  const impact = (() => {
    if (!target || !kind) return null;
    const base =
      kind === "advance"
        ? `将状态从「${contestStatusLabel(target.status)}」推进为「${contestStatusLabel(confirm?.nextStatus ?? target.status)}」。`
        : kind === "cancel"
          ? "取消后所有参赛者报名费原路退回，赛事不可恢复。"
          : "按榜单发奖、写单场战绩并归档比赛账户；重复结算不会重复发奖。";
    return (
      <div className="space-y-1">
        <p>{base}</p>
        <p className="text-xs">
          {target.name} · {contestTargetSummaryText(target)}
        </p>
      </div>
    );
  })();

  return (
    <div data-slot="contests-page" className="space-y-4">
      <PageHeader
        title="比赛管理"
        purpose="管理赛事生命周期、报名审核、公告与提示词。"
        lastUpdated={
          <LastUpdated
            dataUpdatedAt={list.dataUpdatedAt}
            isFetching={list.isFetching}
            onRefresh={() => void list.refetch()}
            intervalMs={CONTESTS_POLL_INTERVAL_MS}
          />
        }
        actions={
          <>
            <ContestPromptPresetsButton canWrite={canWrite} />
            <CreateContestSheet
              canWrite={canWrite}
              onCreated={handleCreated}
            />
          </>
        }
      />

      <AsyncContent
        query={list}
        empty={{
          predicate: (data) => data.items.length === 0,
          message: "还没有赛事",
        }}
        skeleton={<Skeleton className="h-40 w-full" />}
      >
        {(data) => {
          const current = resolveContestSelection(data.items, selectedId);
          const currentSelected = current.contest;
          return (
            <div className="grid gap-4 lg:grid-cols-[240px_minmax(0,1fr)]">
              <Card data-slot="contest-list">
                <CardHeader>
                  <CardTitle className="text-base">赛事列表</CardTitle>
                </CardHeader>
                <CardContent>
                  <nav aria-label="赛事列表">
                    <ul className="space-y-1">
                      {data.items.map((contest) => {
                        const active = currentSelected?.id === contest.id;
                        return (
                          <li key={contest.id}>
                            <Link
                              to={v2Path("contests", {
                                contestId: String(contest.id),
                              })}
                              aria-current={active ? "page" : undefined}
                              className={cn(
                                "block rounded-md border px-3 py-2 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                                active
                                  ? "border-primary/30 bg-primary/5"
                                  : "border-transparent hover:bg-muted/60",
                              )}
                            >
                              <span className="flex items-center justify-between gap-2">
                                <span className="min-w-0 truncate text-sm font-medium">
                                  {contest.name}
                                </span>
                                <StatusBadge
                                  tone={contestStatusTone(contest.status)}
                                >
                                  {contestStatusLabel(contest.status)}
                                </StatusBadge>
                              </span>
                              <span className="mt-1 block text-xs tabular-nums text-muted-foreground">
                                {formatContestListMeta(contest)}
                              </span>
                            </Link>
                          </li>
                        );
                      })}
                    </ul>
                  </nav>
                </CardContent>
              </Card>

              <div className="min-w-0">
                {currentSelected ? (
                  <ContestDetailPanel
                    key={contestScopedKey(currentSelected.id)}
                    contest={currentSelected}
                    canWrite={canWrite}
                    canSettle={canSettle}
                    actionPending={actionPending}
                    onAdvance={() => openConfirm("advance")}
                    onCancel={() => openConfirm("cancel")}
                    onSettle={() => openConfirm("settle")}
                  />
                ) : (
                  <EmptyState message="所选赛事已不在列表中，重新选一场" />
                )}
              </div>
            </div>
          );
        }}
      </AsyncContent>

      <ConfirmDialog
        open={confirm !== null}
        onOpenChange={(next) => {
          if (!next) closeConfirm();
        }}
        title={title}
        impact={impact}
        confirmLabel={copy?.confirmLabel ?? "确认"}
        tone={kind === "cancel" ? "danger" : "default"}
        showReason={kind === "cancel"}
        reasonLabel="取消原因"
        reasonPlaceholder="取消原因"
        isPending={actionPending}
        confirmDisabled={confirmDisabled}
        error={dialogError}
        pendingLabel={copy?.pendingLabel ?? "提交中…"}
        onConfirm={submitConfirm}
      />
    </div>
  );
}

export default ContestsPage;
