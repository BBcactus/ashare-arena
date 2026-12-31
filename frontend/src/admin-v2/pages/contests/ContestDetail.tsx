/**
 * 比赛详情面板（T2.3）：右侧详情卡（概览 + 操作）+ 提示词 / 公告 / 报名名单。
 *
 * - 操作按钮按权限置灰并给 title 原因（写 `contest:contest:write`、结算 `contest:settle:write`）；
 * - 推进/取消/结算只回调页面打开 `ConfirmDialog`，不在本组件直接提交；
 * - 编辑表单与三张子卡都以赛事 id 作用域 key 挂载：切换赛事时整体重建，未保存草稿丢弃
 *   （沿用旧页「切赛事重置草稿」行为）。
 */
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { buildContestAdvanceRequest } from "@/lib/admin-contest-actions";
import type { Contest } from "@/lib/competition-types";
import { formatAmount } from "@/lib/format";
import { ContestAnnouncementCard } from "./ContestAnnouncementCard";
import { ContestEcosystemCard } from "./ContestEcosystemCard";
import { ContestEntriesCard } from "./ContestEntriesCard";
import { EditContestButton } from "./ContestForms";
import { ContestPromptCard } from "./ContestPromptCard";
import {
  contestScopedKey,
  contestStatusLabel,
  contestStatusTone,
  durationLabel,
  formatContestDetailMeta,
  formatPrizeSplit,
} from "./contest-model";
import { StatusBadge } from "../../ui/status-badge";

export interface ContestDetailPanelProps {
  readonly contest: Contest;
  readonly canWrite: boolean;
  readonly canSettle: boolean;
  readonly actionPending: boolean;
  readonly onAdvance: () => void;
  readonly onCancel: () => void;
  readonly onSettle: () => void;
}

export function ContestDetailPanel({
  contest,
  canWrite,
  canSettle,
  actionPending,
  onAdvance,
  onCancel,
  onSettle,
}: ContestDetailPanelProps) {
  const advanceRequest = buildContestAdvanceRequest(contest);
  const cancellable =
    contest.status !== "cancelled" && contest.status !== "finished";
  const key = contestScopedKey(contest.id);

  return (
    <div data-slot="contest-detail" className="space-y-4">
      <Card data-slot="contest-detail-card">
        <CardHeader>
          <CardTitle className="flex flex-wrap items-center gap-2 text-lg">
            <span className="min-w-0 break-words">{contest.name}</span>
            <StatusBadge tone={contestStatusTone(contest.status)}>
              {contestStatusLabel(contest.status)}
            </StatusBadge>
          </CardTitle>
          <CardDescription className="tabular-nums">
            {formatContestDetailMeta(contest)}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            {advanceRequest ? (
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={actionPending || !canWrite}
                title={canWrite ? undefined : "当前管理员没有比赛写入权限"}
                onClick={onAdvance}
              >
                进入{contestStatusLabel(advanceRequest.status)}
              </Button>
            ) : null}
            <EditContestButton
              key={`${key}-edit`}
              contest={contest}
              canWrite={canWrite}
            />
            {cancellable ? (
              <Button
                type="button"
                size="sm"
                variant="outline"
                disabled={actionPending || !canWrite}
                title={canWrite ? undefined : "当前管理员没有比赛写入权限"}
                onClick={onCancel}
              >
                取消赛事
              </Button>
            ) : null}
            <Button
              type="button"
              size="sm"
              disabled={
                contest.status === "cancelled" || actionPending || !canSettle
              }
              title={
                !canSettle
                  ? "需要结算权限（contest:settle:write）"
                  : contest.status === "cancelled"
                    ? "已取消的赛事不能结算"
                    : undefined
              }
              onClick={onSettle}
            >
              结算
            </Button>
          </div>

          <dl className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="rounded-md border p-3">
              <dt className="text-xs text-muted-foreground">初始资金</dt>
              <dd className="mt-1 text-sm font-medium tabular-nums">
                ¥{formatAmount(contest.initial_capital)}
              </dd>
            </div>
            <div className="rounded-md border p-3">
              <dt className="text-xs text-muted-foreground">赛期</dt>
              <dd className="mt-1 text-sm font-medium">
                {durationLabel(contest.duration)}
              </dd>
            </div>
            <div className="rounded-md border p-3">
              <dt className="text-xs text-muted-foreground">奖金分配</dt>
              <dd className="mt-1 text-sm font-medium tabular-nums">
                {formatPrizeSplit(contest.prize_split)}
              </dd>
            </div>
          </dl>
        </CardContent>
      </Card>

      <ContestPromptCard
        key={`${key}-prompt`}
        contestId={contest.id}
        canWrite={canWrite}
      />
      <ContestAnnouncementCard
        key={`${key}-announcement`}
        contest={contest}
        canWrite={canWrite}
      />
      <ContestEntriesCard
        key={`${key}-entries`}
        contestId={contest.id}
        canWrite={canWrite}
      />
      <ContestEcosystemCard
        key={`${key}-ecosystem`}
        contestId={contest.id}
      />
    </div>
  );
}
