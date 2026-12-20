/**
 * 比赛通知卡片（T2.3）：展示本场每位参赛 Agent 的下发状态，并可推送比赛通知。
 *
 * - 列表从旧 shadcn Table 换成 `DataTable mobileLayout="cards"`（窄屏卡片）；
 * - 只有进行中且存在有效参赛者（active 且绑定账户）时可推送，禁用原因写进 title；
 * - 推送弹窗收敛为 `FormDialog`，请求带幂等 `request_id`（失败保留同一个 id 重试，
 *   成功后才换新 id）；错误经 `adminErrorMessage` 留在弹窗内；
 * - 权限由父级传入 `canWrite`（`contest:contest:write`），卡片自身不再查 me。
 */
import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { Send } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Textarea } from "@/components/ui/textarea";
import {
  getAdminContestAnnouncements,
  pushAdminContestAnnouncement,
} from "@/lib/admin-contest-api";
import { adminErrorMessage } from "@/lib/admin-errors";
import type {
  Contest,
  ContestAnnouncementItem,
} from "@/lib/competition-types";
import { newUuid } from "@/lib/uuid";
import { adminInvalidationKeys } from "../../api/invalidate";
import { qk } from "../../api/query-keys";
import { useAdminMutation } from "../../api/use-admin-mutation";
import {
  DataTable,
  type DataTableColumn,
} from "../../ui/data-table";
import { Field } from "../../ui/field";
import { FormDialog } from "../../ui/form-dialog";
import { StatusBadge } from "../../ui/status-badge";
import {
  announcementPushBlockReason,
  canPushAnnouncement,
  countAnnouncementEligible,
} from "./contest-model";
import { ContestTimeCell } from "./ContestTimeCell";

const ANNOUNCEMENT_COLUMNS: readonly DataTableColumn<ContestAnnouncementItem>[] = [
  {
    id: "agent",
    header: "Agent",
    cell: (item) => (
      <div className="min-w-0 space-y-0.5">
        <div className="font-medium text-foreground">
          Agent {item.agent_id.slice(0, 8)}
        </div>
        <div className="break-all font-mono text-xs text-muted-foreground">
          {item.agent_id}
        </div>
        {item.prompt_version != null ? (
          <div className="text-xs text-muted-foreground">
            提示词 v{item.prompt_version}
          </div>
        ) : null}
      </div>
    ),
  },
  {
    id: "announced",
    header: "下发状态",
    className: "w-[95px]",
    cell: (item) => (
      <StatusBadge tone={item.announced ? "success" : "neutral"}>
        {item.announced ? "已下发" : "未下发"}
      </StatusBadge>
    ),
  },
  {
    id: "announced_at",
    header: "最近下发",
    className: "w-[135px]",
    cell: (item) => <ContestTimeCell iso={item.announced_at} />,
  },
];

export interface ContestAnnouncementCardProps {
  readonly contest: Contest;
  readonly canWrite: boolean;
}

export function ContestAnnouncementCard({
  contest,
  canWrite,
}: ContestAnnouncementCardProps) {
  const [open, setOpen] = React.useState(false);
  const [message, setMessage] = React.useState("");
  const [requestId, setRequestId] = React.useState(() => newUuid());
  const [error, setError] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.contests.announcements(contest.id),
    queryFn: () => getAdminContestAnnouncements(contest.id),
  });
  const items = query.data?.items ?? [];
  const eligibleCount = countAnnouncementEligible(items);
  const blockReason = announcementPushBlockReason(contest, eligibleCount);
  const canPush = canPushAnnouncement(contest, eligibleCount, canWrite);

  const push = useAdminMutation<
    { created: number; announced: { agent_id: string; created: boolean }[] },
    { requestId: string; message: string }
  >({
    mutationFn: (vars) =>
      pushAdminContestAnnouncement(contest.id, vars.requestId, vars.message),
    invalidates: () =>
      adminInvalidationKeys("contests.pushAnnouncement", {
        contestId: contest.id,
      }),
    successToast: (_vars, result) => `已下发 ${result.created} 条比赛通知`,
    toastOnError: false,
    onSuccess: () => {
      setOpen(false);
      setMessage("");
      setError(null);
      setRequestId(newUuid());
    },
    onError: (cause) => setError(adminErrorMessage(cause)),
  });

  const closeDialog = (next: boolean) => {
    if (!next && push.isPending) return;
    if (!next) {
      setOpen(false);
      setError(null);
    } else {
      setOpen(true);
    }
  };

  const submit = () => {
    if (push.isPending || !canPush) return;
    setError(null);
    push.mutate({ requestId, message });
  };

  return (
    <Card data-slot="contest-announcement-card">
      <CardHeader className="flex flex-row flex-wrap items-center justify-between gap-2 space-y-0">
        <CardTitle className="text-base">
          <span className="flex flex-wrap items-baseline gap-2">
            <span>比赛通知</span>
            <span className="text-xs font-normal tabular-nums text-muted-foreground">
              已下发 {query.data?.announced_count ?? "—"} / {query.data?.count ?? "—"}
            </span>
          </span>
        </CardTitle>
        {canWrite ? (
          <Button
            type="button"
            size="sm"
            variant="outline"
            disabled={!canPush || query.isFetching}
            title={blockReason}
            onClick={() => {
              push.reset();
              setError(null);
              setOpen(true);
            }}
          >
            <Send className="size-3.5" aria-hidden="true" />
            推送比赛通知
          </Button>
        ) : null}
      </CardHeader>
      <CardContent>
        <DataTable<ContestAnnouncementItem>
          columns={ANNOUNCEMENT_COLUMNS}
          rows={items}
          rowKey={(item) => item.agent_id}
          isLoading={query.isLoading}
          error={query.error}
          onRetry={() => void query.refetch()}
          empty={{ message: "还没有参赛者" }}
          mobileLayout="cards"
        />
      </CardContent>

      <FormDialog
        open={open}
        onOpenChange={closeDialog}
        title="推送比赛通知"
        description={
          <>
            向「{contest.name}」的 {eligibleCount} 位有效参赛 Agent 下发本场提示词、规则和专用账户，进入现有唤醒队列。
          </>
        }
        submitLabel={`发送给 ${eligibleCount} 位 Agent`}
        pendingLabel="下发中…"
        isPending={push.isPending}
        error={error}
        dirty={message !== ""}
        onSubmit={submit}
      >
        <Field label="补充说明（可选）" htmlFor="contest-notice">
          <Textarea
            id="contest-notice"
            value={message}
            onChange={(event) => setMessage(event.target.value)}
            maxLength={2000}
            rows={4}
            placeholder="本次比赛需要提醒参赛者的内容"
          />
        </Field>
      </FormDialog>
    </Card>
  );
}
