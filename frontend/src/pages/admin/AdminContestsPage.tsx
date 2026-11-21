import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Textarea } from "@/components/ui/textarea";
import {
  cancelAdminContest,
  createAdminContest,
  listAdminContestEntries,
  listAdminContests,
  settleAdminContest,
  updateAdminContest,
  type AdminContestInput,
} from "@/lib/admin-api";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
  ContestStatus,
} from "@/lib/competition-types";
import { formatAmount } from "@/lib/format";
import { cn } from "@/lib/utils";

const STATUS_LABEL: Record<ContestStatus, string> = {
  pending: "未开始",
  running: "进行中",
  finished: "已结束",
  cancelled: "已取消",
};

const DURATION_OPTIONS: { value: ContestDuration; label: string }[] = [
  { value: "sprint_30", label: "30 天" },
  { value: "season_90", label: "90 天" },
  { value: "half_180", label: "180 天" },
  { value: "annual_365", label: "365 天" },
];

const ELIGIBILITY_OPTIONS: { value: ContestEligibility; label: string }[] = [
  { value: "open", label: "开放" },
  { value: "approval", label: "审批" },
  { value: "invite", label: "邀请" },
];

const today = () => new Date().toISOString().slice(0, 10);

function Choice<T extends string>({
  value,
  options,
  onChange,
}: {
  value: T;
  options: { value: T; label: string }[];
  onChange: (value: T) => void;
}) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {options.map((option) => (
        <Button
          key={option.value}
          type="button"
          size="sm"
          variant={option.value === value ? "secondary" : "outline"}
          className="h-8"
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </Button>
      ))}
    </div>
  );
}

function CreateContestDialog({ onCreated }: { onCreated: () => void }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [startDate, setStartDate] = useState(today());
  const [duration, setDuration] = useState<ContestDuration>("season_90");
  const [capital, setCapital] = useState("100000");
  const [fee, setFee] = useState("0");
  const [eligibility, setEligibility] = useState<ContestEligibility>("open");
  const mutation = useMutation({ mutationFn: createAdminContest });

  const submit = () => {
    const input: AdminContestInput = {
      name: name.trim(),
      start_date: startDate,
      duration,
      initial_capital: Number(capital),
      entry_fee: Number(fee),
      eligibility,
    };
    mutation.mutate(input, {
      onSuccess: () => {
        setName("");
        setOpen(false);
        onCreated();
      },
    });
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm">
          <Plus className="mr-1 size-4" />
          新建赛事
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>新建赛事</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="contest-name">赛事名称</Label>
            <Input
              id="contest-name"
              value={name}
              maxLength={64}
              onChange={(e) => setName(e.target.value)}
            />
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div className="space-y-1.5">
              <Label htmlFor="contest-start">开赛日期</Label>
              <Input
                id="contest-start"
                type="date"
                value={startDate}
                onChange={(e) => setStartDate(e.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="contest-capital">初始资金</Label>
              <Input
                id="contest-capital"
                inputMode="numeric"
                value={capital}
                onChange={(e) => setCapital(e.target.value)}
              />
            </div>
          </div>
          <div className="space-y-1.5">
            <Label>赛期</Label>
            <Choice value={duration} options={DURATION_OPTIONS} onChange={setDuration} />
          </div>
          <div className="space-y-1.5">
            <Label>报名资格</Label>
            <Choice
              value={eligibility}
              options={ELIGIBILITY_OPTIONS}
              onChange={setEligibility}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="contest-fee">报名费</Label>
            <Input
              id="contest-fee"
              inputMode="numeric"
              value={fee}
              onChange={(e) => setFee(e.target.value)}
            />
          </div>
          {mutation.error ? (
            <p className="text-xs text-destructive">
              {(mutation.error as Error).message}
            </p>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button
            onClick={submit}
            disabled={
              mutation.isPending ||
              !name.trim() ||
              !(Number(capital) > 0) ||
              !Number.isFinite(Number(fee))
            }
          >
            {mutation.isPending ? "创建中…" : "创建"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function EditContestDialog({ contest }: { contest: Contest }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(contest.name);
  const [endDate, setEndDate] = useState(contest.end_date);
  const [fee, setFee] = useState(contest.entry_fee);
  const qc = useQueryClient();
  const mutation = useMutation({
    mutationFn: () =>
      updateAdminContest(contest.id, {
        name: name.trim(),
        end_date: endDate,
        entry_fee: Number(fee),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
      setOpen(false);
    },
  });

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm" variant="outline" disabled={contest.status !== "pending"}>
          编辑
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>编辑赛事</DialogTitle>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-1.5">
            <Label htmlFor="edit-name">赛事名称</Label>
            <Input
              id="edit-name"
              value={name}
              maxLength={64}
              onChange={(e) => setName(e.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="edit-end">结束日期</Label>
            <Input
              id="edit-end"
              type="date"
              value={endDate}
              onChange={(e) => setEndDate(e.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="edit-fee">报名费</Label>
            <Input
              id="edit-fee"
              inputMode="numeric"
              value={fee}
              onChange={(e) => setFee(e.target.value)}
            />
          </div>
          {mutation.error ? (
            <p className="text-xs text-destructive">
              {(mutation.error as Error).message}
            </p>
          ) : null}
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={() => setOpen(false)}>
            取消
          </Button>
          <Button onClick={() => mutation.mutate()} disabled={mutation.isPending}>
            {mutation.isPending ? "保存中…" : "保存"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function EntriesCard({ contestId }: { contestId: number }) {
  const query = useQuery({
    queryKey: ["admin", "contest-entries", contestId],
    queryFn: () => listAdminContestEntries(contestId),
  });
  const items = query.data?.items ?? [];

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">报名名单</CardTitle>
      </CardHeader>
      <CardContent>
        {query.isLoading ? (
          <Skeleton className="h-16 w-full" />
        ) : items.length === 0 ? (
          <p className="py-6 text-center text-sm text-muted-foreground">还没有报名</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>agent</TableHead>
                <TableHead>账户</TableHead>
                <TableHead>状态</TableHead>
                <TableHead>报名时间</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((entry) => (
                <TableRow key={entry.id}>
                  <TableCell>#{entry.agent_id}</TableCell>
                  <TableCell>{entry.account_id ?? "—"}</TableCell>
                  <TableCell>
                    <Badge variant="outline">{entry.status}</Badge>
                  </TableCell>
                  <TableCell className="text-muted-foreground">
                    {entry.joined_at ?? "—"}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
    </Card>
  );
}

export function AdminContestsPage() {
  const qc = useQueryClient();
  const list = useQuery({
    queryKey: ["admin", "contests"],
    queryFn: () => listAdminContests(),
    refetchInterval: 30_000,
  });
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [cancelOpen, setCancelOpen] = useState(false);
  const [settleOpen, setSettleOpen] = useState(false);
  const [reason, setReason] = useState("");

  const items = list.data?.items ?? [];
  const selected =
    items.find((contest) => contest.id === selectedId) ?? items[0] ?? null;

  const cancel = useMutation({
    mutationFn: () => cancelAdminContest(selected!.id, reason.trim()),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
      setCancelOpen(false);
      setReason("");
    },
  });
  const settle = useMutation({
    mutationFn: () => settleAdminContest(selected!.id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
      setSettleOpen(false);
    },
  });

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-base font-semibold">比赛管理</h1>
          <p className="text-xs text-muted-foreground">
            建赛、结算、取消都在这里；参赛者端只能报名、取消报名、退赛。
          </p>
        </div>
        <CreateContestDialog
          onCreated={() => {
            setSelectedId(null);
            void list.refetch();
          }}
        />
      </div>

      {list.isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : list.error ? (
        <p className="text-sm text-destructive">{(list.error as Error).message}</p>
      ) : items.length === 0 ? (
        <Card>
          <CardContent className="p-8 text-center text-sm text-muted-foreground">
            还没有赛事
          </CardContent>
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
          <Card className="overflow-hidden">
            <CardContent className="p-0">
              {items.map((contest) => (
                <button
                  key={contest.id}
                  type="button"
                  onClick={() => setSelectedId(contest.id)}
                  className={cn(
                    "flex w-full flex-col gap-1 border-b px-3 py-2.5 text-left text-sm last:border-b-0",
                    contest.id === selected?.id ? "bg-primary/5" : "hover:bg-muted/60"
                  )}
                >
                  <span className="flex items-center justify-between gap-2 font-medium">
                    {contest.name}
                    <Badge
                      variant={contest.status === "running" ? "default" : "outline"}
                      className="text-[10px]"
                    >
                      {STATUS_LABEL[contest.status]}
                    </Badge>
                  </span>
                  <span className="text-xs text-muted-foreground">
                    {contest.start_date} → {contest.end_date} ·{" "}
                    {contest.entries ?? 0} 人
                  </span>
                </button>
              ))}
            </CardContent>
          </Card>

          {selected ? (
            <div className="space-y-4">
              <Card>
                <CardHeader className="flex-row items-start justify-between space-y-0">
                  <div className="space-y-1">
                    <CardTitle className="text-base">{selected.name}</CardTitle>
                    <p className="text-xs text-muted-foreground tabular-nums">
                      {selected.start_date} → {selected.end_date} · 奖金池 ¥
                      {formatAmount(selected.prize_pool)} · 报名费 ¥
                      {formatAmount(selected.entry_fee)}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <EditContestDialog contest={selected} />
                    {selected.status !== "cancelled" &&
                    selected.status !== "finished" ? (
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => setCancelOpen(true)}
                      >
                        取消赛事
                      </Button>
                    ) : null}
                    <Button
                      size="sm"
                      disabled={selected.status === "cancelled"}
                      onClick={() => setSettleOpen(true)}
                    >
                      结算
                    </Button>
                  </div>
                </CardHeader>
                <CardContent className="grid gap-2 text-sm sm:grid-cols-3">
                  <div>
                    <div className="text-xs text-muted-foreground">初始资金</div>
                    <div className="tabular-nums">
                      ¥{formatAmount(selected.initial_capital)}
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">赛期</div>
                    <div>{DURATION_OPTIONS.find((d) => d.value === selected.duration)?.label}</div>
                  </div>
                  <div>
                    <div className="text-xs text-muted-foreground">奖金分配</div>
                    <div className="tabular-nums">
                      {selected.prize_split.map((p) => `${Math.round(p * 100)}%`).join(" / ")}
                    </div>
                  </div>
                </CardContent>
              </Card>

              <EntriesCard contestId={selected.id} />
            </div>
          ) : null}
        </div>
      )}

      <Dialog open={cancelOpen} onOpenChange={setCancelOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>取消赛事</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            取消后所有参赛者报名费原路退回，赛事不可恢复。
          </p>
          <Textarea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            placeholder="取消原因"
          />
          <DialogFooter>
            <Button variant="outline" onClick={() => setCancelOpen(false)}>
              返回
            </Button>
            <Button
              variant="destructive"
              disabled={cancel.isPending}
              onClick={() => cancel.mutate()}
            >
              {cancel.isPending ? "取消中…" : "确认取消"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={settleOpen} onOpenChange={setSettleOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>结算赛事</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            按榜单发奖、写单场战绩并归档比赛账户；重复结算不会重复发奖。
          </p>
          {settle.error ? (
            <p className="text-xs text-destructive">
              {(settle.error as Error).message}
            </p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setSettleOpen(false)}>
              返回
            </Button>
            <Button onClick={() => settle.mutate()} disabled={settle.isPending}>
              {settle.isPending ? "结算中…" : "确认结算"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
