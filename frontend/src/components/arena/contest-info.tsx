import { Badge, chipClass } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Separator } from "@/components/ui/separator";
import type { Contest } from "@/lib/competition-types";
import { CONTEST_BOARD_OPTIONS, formatContestAllowedBoards } from "@/lib/contest-board-rules";
import { formatAmount, formatRatioPct } from "@/lib/format";
import { cn } from "@/lib/utils";

const STATUS_TEXT: Record<string, string> = {
  pending: "未开赛",
  running: "进行中",
  finished: "已结束",
  cancelled: "已取消",
};

const STATUS_CLASS: Record<string, string> = {
  pending: "border-transparent bg-muted text-muted-foreground",
  running: "border-transparent bg-primary text-primary-foreground",
  finished: "border-transparent bg-secondary text-secondary-foreground",
  cancelled: "border-transparent bg-destructive/10 text-destructive",
};

const DURATION_TEXT: Record<string, string> = {
  week_7: "周赛 7 天",
  sprint_30: "短赛 30 天",
  season_90: "赛季 90 天",
  half_180: "半程 180 天",
  annual_365: "年度 365 天",
};

const ELIGIBILITY_TEXT: Record<string, string> = {
  open: "开放报名",
  approval: "需审批",
  invite: "邀请制",
};

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div>
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="font-medium tabular-nums">{value}</div>
    </div>
  );
}

function Constraint({ label, value }: { label: string; value: string }) {
  return (
    <span className={cn("rounded-md border text-muted-foreground", chipClass)}>
      {label} {value}
    </span>
  );
}

export function ContestInfo({ contest }: { contest: Contest }) {
  const params = contest.params ?? {};
  const rules = params.account_rules;
  const allowedBoards = rules?.allowed_boards ?? params.allow_boards ?? "all";
  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-base">{contest.name}</CardTitle>
          <Badge className={cn(STATUS_CLASS[contest.status])}>
            {STATUS_TEXT[contest.status] ?? contest.status}
          </Badge>
          <Badge variant="outline">
            {DURATION_TEXT[contest.duration] ?? contest.duration}
          </Badge>
          <Badge variant="outline">
            {ELIGIBILITY_TEXT[contest.eligibility] ?? contest.eligibility}
          </Badge>
        </div>
        <p className="text-xs text-muted-foreground">
          {contest.start_date} → {contest.end_date}
          {typeof contest.entries === "number"
            ? ` · ${contest.entries} 位参赛`
            : ""}
        </p>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <Metric label="初始资金" value={formatAmount(contest.initial_capital)} />
          <Metric label="奖金池" value={formatAmount(contest.prize_pool)} />
          <Metric label="报名费" value={formatAmount(contest.entry_fee)} />
          <Metric
            label="奖金分配"
            value={contest.prize_split
              .map((part) => formatRatioPct(part, 0, false))
              .join(" / ")}
          />
        </div>

        <Separator />

        <div className="flex flex-wrap gap-1.5">
          <Constraint
            label="单票上限"
            value={formatRatioPct(params.max_position_pct, 0, false)}
          />
          <Constraint
            label="总仓位"
            value={formatRatioPct(params.max_gross_pct, 0, false)}
          />
          <Constraint
            label="日亏上限"
            value={formatRatioPct(params.max_daily_loss_pct, 0, false)}
          />
          <Constraint
            label="日交易次数"
            value={String(params.max_trades_per_day ?? "-")}
          />
          <Constraint
            label="爆仓线"
            value={formatRatioPct(params.bust_threshold, 0, false)}
          />
          <Constraint
            label="禁买"
            value={(rules?.forbidden ?? params.forbidden ?? []).join("、") || "-"}
          />
          <Constraint
            label="可交易板块"
            value={formatContestAllowedBoards(allowedBoards, CONTEST_BOARD_OPTIONS)}
          />
        </div>
      </CardContent>
    </Card>
  );
}
