import { AdminContestPromptPresetsDialog } from "./AdminContestPromptPresetsDialog";
import { AdminContestAnnouncementCard } from "./AdminContestAnnouncementCard";
import { TableIdentity, TableTime } from "@/components/admin/table-presentation";
import { Markdown } from "@/components/ui/markdown";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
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
  getAdminContestPrompt,
  listAdminContestPromptPresets,
  updateAdminContestPrompt,
  type AdminContestPromptPreset,
} from "@/lib/admin-contest-api";
import {
  recommendedPromptPresetKey,
  withOptionalPromptText,
} from "@/lib/admin-contest-prompts";
import { beijingToday } from "@/lib/time";
import {
  approveAdminEntry,
  cancelAdminContest,
  createAdminContest,
  getAdminContestAccountRuleOptions,
  listAdminContestEntries,
  listAdminContests,
  rejectAdminEntry,
  settleAdminContest,
  transitionAdminContest,
  updateAdminContest,
  type AdminContestEntry,
  type AdminContestInput,
} from "@/lib/admin-api";
import type {
  Contest,
  ContestDuration,
  ContestEligibility,
  ContestStatus,
} from "@/lib/competition-types";
import type { ContestParams } from "@/lib/competition-types";
import {
  boardSelectionIncludes,
  CONTEST_BOARD_OPTIONS,
  toggleAllContestBoards,
  toggleContestBoard,
  type ContestAllowedBoards,
} from "@/lib/contest-board-rules";
import { formatAmount } from "@/lib/format";
import { CONTEST_STATUS_LABEL, ENTRY_STATUS_LABEL, labelOf } from "@/lib/labels";
import { cn } from "@/lib/utils";

/* 状态中文名统一用 `lib/labels.ts` 的 `CONTEST_STATUS_LABEL`，本页不再复制一份。 */
const STATUS_LABEL = CONTEST_STATUS_LABEL;

interface ParamDraft {
  position: string;
  gross: string;
  loss: string;
  trades: string;
  bust: string;
  forbidden: string;
  allowedBoards: ContestAllowedBoards;
}

const DEFAULT_PARAMS_DRAFT: ParamDraft = {
  position: "20",
  gross: "100",
  loss: "5",
  trades: "5",
  bust: "-90",
  forbidden: "ST, 次新",
  allowedBoards: "all",
};

function draftFromParams(params: ContestParams): ParamDraft {
  const rules = params.account_rules;
  const mandate = rules?.mandate;
  const rawAllowedBoards = rules?.allowed_boards ?? params.allow_boards ?? "all";
  const allowedBoards =
    rawAllowedBoards === "all" ||
    (Array.isArray(rawAllowedBoards) &&
      CONTEST_BOARD_OPTIONS.every(({ value }) => rawAllowedBoards.includes(value)))
      ? "all"
      : rawAllowedBoards;
  return {
    position: String((mandate?.max_position_pct ?? params.max_position_pct ?? 0.2) * 100),
    gross: String((mandate?.max_gross_pct ?? params.max_gross_pct ?? 1) * 100),
    loss: String((mandate?.max_daily_loss_pct ?? params.max_daily_loss_pct ?? 0.05) * 100),
    trades: String(mandate?.max_trades_per_day ?? params.max_trades_per_day ?? 5),
    bust: String((params.bust_threshold ?? -0.9) * 100),
    forbidden: (rules?.forbidden ?? params.forbidden ?? []).join(", "),
    allowedBoards,
  };
}

function payloadFromDraft(draft: ParamDraft): ContestParams {
  return {
    bust_threshold: Number(draft.bust) / 100,
    account_rules: {
      mandate: {
        max_position_pct: Number(draft.position) / 100,
        max_gross_pct: Number(draft.gross) / 100,
        max_daily_loss_pct: Number(draft.loss) / 100,
        max_trades_per_day: Number(draft.trades),
      },
      allowed_boards: draft.allowedBoards,
      allowed_playbooks: [],
      forbidden: draft.forbidden
        .split(/[,，\s]+/)
        .map((item) => item.trim())
        .filter(Boolean),
    },
  };
}

function ParamFields({
  value,
  onChange,
}: {
  value: ParamDraft;
  onChange: (next: ParamDraft) => void;
}) {
  const optionsQuery = useQuery({
    queryKey: ["admin", "contest-account-rule-options"],
    queryFn: getAdminContestAccountRuleOptions,
    staleTime: 5 * 60_000,
  });
  const boardOptions = optionsQuery.data?.boards?.length
    ? optionsQuery.data.boards
    : CONTEST_BOARD_OPTIONS;
  const set = (key: keyof ParamDraft) => (event: React.ChangeEvent<HTMLInputElement>) =>
    onChange({ ...value, [key]: event.target.value });
  return (
    <div className="space-y-3 rounded-md border p-3">
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="param-position">单票上限 %</Label>
          <Input id="param-position" inputMode="decimal" value={value.position} onChange={set("position")} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="param-gross">总仓位 %</Label>
          <Input id="param-gross" inputMode="decimal" value={value.gross} onChange={set("gross")} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="param-loss">日亏上限 %</Label>
          <Input id="param-loss" inputMode="decimal" value={value.loss} onChange={set("loss")} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="param-trades">日交易次数</Label>
          <Input id="param-trades" inputMode="numeric" value={value.trades} onChange={set("trades")} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="param-bust">爆仓线 %</Label>
          <Input id="param-bust" inputMode="decimal" value={value.bust} onChange={set("bust")} />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="param-forbidden">禁买</Label>
          <Input id="param-forbidden" value={value.forbidden} onChange={set("forbidden")} />
        </div>
      </div>
      <section className="space-y-2" aria-labelledby="param-allowed-boards-label">
        <Label id="param-allowed-boards-label">可交易板块</Label>
        {optionsQuery.isPending ? (
          <Skeleton className="h-8 w-full" />
        ) : optionsQuery.isError ? (
          <p className="text-xs text-destructive">板块选项加载失败，可先使用默认全部板块</p>
        ) : boardOptions.length === 0 ? (
          <EmptyState message="暂无可交易板块选项" />
        ) : (
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="可交易板块">
            <Button
              type="button"
              size="sm"
              variant={value.allowedBoards === "all" ? "default" : "outline"}
              aria-pressed={value.allowedBoards === "all"}
              onClick={() => onChange({ ...value, allowedBoards: toggleAllContestBoards(value.allowedBoards) })}
            >
              {value.allowedBoards === "all" ? "✓ " : ""}全部
            </Button>
            {boardOptions.map(({ value: board, label }) => {
              const active = boardSelectionIncludes(value.allowedBoards, board);
              return (
                <Button
                  key={board}
                  type="button"
                  size="sm"
                  variant={active ? "default" : "outline"}
                  aria-pressed={active}
                  aria-label={`可交易板块：${label}`}
                  onClick={() => onChange({ ...value, allowedBoards: toggleContestBoard(value.allowedBoards, board, boardOptions) })}
                >
                  {active ? "✓ " : ""}{label}
                </Button>
              );
            })}
          </div>
        )}
        <p className="text-xs text-muted-foreground">全部表示不限制；取消全部后可单独选择允许买入的板块。</p>
      </section>
    </div>
  );
}

const DURATION_OPTIONS: { value: ContestDuration; label: string }[] = [
  { value: "week_7", label: "7 天" },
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

/** 表单默认起始日按北京时间取「今天」（UTC 切片在北京 00:00–08:00 会取到昨天）。 */
const today = () => beijingToday();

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
  const [params, setParams] = useState<ParamDraft>(DEFAULT_PARAMS_DRAFT);
  const [promptText, setPromptText] = useState("");
  const [selectedPromptPresetKey, setSelectedPromptPresetKey] = useState<string | null>(null);
  const presets = useQuery({
    queryKey: ["admin", "contest-prompt-presets"],
    queryFn: listAdminContestPromptPresets,
    staleTime: 5 * 60_000,
  });
  const mutation = useMutation({ mutationFn: createAdminContest });

  const submit = () => {
    const baseInput: AdminContestInput = {
      name: name.trim(),
      start_date: startDate,
      duration,
      initial_capital: Number(capital),
      entry_fee: Number(fee),
      eligibility,
      params: payloadFromDraft(params),
    };
    const input = withOptionalPromptText(baseInput, promptText);
    mutation.mutate(input, {
      onSuccess: () => {
        setName("");
        setPromptText("");
        setSelectedPromptPresetKey(null);
        setOpen(false);
        onCreated();
      },
      onError: (error) => toast.error(error.message),
    });
  };

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button size="sm">
          <Plus />
          新建赛事
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto">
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
            <Label>赛制条件</Label>
            <ParamFields value={params} onChange={setParams} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="contest-prompt">比赛提示词</Label>
            <PromptPresetButtons
              presets={presets.data ?? []}
              loading={presets.isLoading}
              activeKey={selectedPromptPresetKey ?? recommendedPromptPresetKey(duration)}
              onApply={(preset) => {
                setPromptText(preset.text);
                setSelectedPromptPresetKey(preset.key);
                toast.success(`已套用 ${preset.name} 模板，可继续修改`);
              }}
            />
            <Textarea
              id="contest-prompt"
              rows={10}
              value={promptText}
              onChange={(event) => setPromptText(event.target.value)}
              placeholder="留空时由系统根据赛制条件生成提示词"
              className="max-h-64 resize-y overflow-y-auto font-mono text-xs"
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

function PromptPresetButtons({
  presets,
  loading,
  activeKey,
  onApply,
}: {
  presets: AdminContestPromptPreset[];
  loading: boolean;
  activeKey?: string;
  onApply: (preset: AdminContestPromptPreset) => void;
}) {
  if (loading) return <Skeleton className="h-8 w-full" />;
  return (
    <div className="flex flex-wrap gap-1.5" aria-label="提示词模板">
      {presets.map((preset) => (
        <Button
          key={preset.key}
          type="button"
          size="sm"
          variant={preset.key === activeKey ? "secondary" : "outline"}
          className="h-8"
          aria-pressed={preset.key === activeKey}
          onClick={() => onApply(preset)}
        >
          {preset.name}
        </Button>
      ))}
    </div>
  );
}

function ContestPromptCard({ contestId }: { contestId: number }) {
  const queryClient = useQueryClient();
  const prompt = useQuery({
    queryKey: ["admin", "contest-prompt", contestId],
    queryFn: () => getAdminContestPrompt(contestId),
  });
  const presets = useQuery({
    queryKey: ["admin", "contest-prompt-presets"],
    queryFn: listAdminContestPromptPresets,
    staleTime: 5 * 60_000,
  });
  const [text, setText] = useState<string | null>(null);
  const [selectedPresetKey, setSelectedPresetKey] = useState<string | null>(null);
  const currentText = text ?? prompt.data?.prompt_text ?? "";
  const save = useMutation({
    mutationFn: () => updateAdminContestPrompt(contestId, currentText),
    onSuccess: () => {
      setText(null);
      void queryClient.invalidateQueries({ queryKey: ["admin", "contest-prompt", contestId] });
      toast.success("比赛提示词已保存");
    },
    onError: (error) => toast.error(error.message),
  });

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-base">比赛提示词</CardTitle>
        {prompt.data?.prompt_version != null ? (
          <Badge variant="outline">v{prompt.data.prompt_version}</Badge>
        ) : null}
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {prompt.isLoading ? (
          <div className="space-y-2">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-40 w-full" />
          </div>
        ) : prompt.isError ? (
          <p className="text-sm text-destructive">{prompt.error.message}</p>
        ) : (
          <>
            {!prompt.data?.editable ? (
              <p className="text-xs text-muted-foreground">已开赛不可修改</p>
            ) : (
              <PromptPresetButtons
                presets={presets.data ?? []}
                loading={presets.isLoading}
                activeKey={selectedPresetKey ?? undefined}
                onApply={(preset) => {
                  setText(preset.text);
                  setSelectedPresetKey(preset.key);
                  toast.success(`已套用 ${preset.name} 模板，可继续修改`);
                }}
              />
            )}
            {currentText.trim() && !prompt.data?.editable ? (
              <div className="max-h-80 overflow-y-auto rounded-md border bg-muted/20 p-4"><Markdown>{currentText}</Markdown></div>
            ) : currentText.trim() ? (
              <Textarea
                value={currentText}
                onChange={(event) => setText(event.target.value)}
                readOnly={!prompt.data?.editable}
                rows={10}
                className="max-h-96 resize-y overflow-y-auto font-mono text-xs"
                aria-label="比赛提示词内容"
              />
            ) : (
              <p className="rounded-md border border-dashed p-4 text-sm text-muted-foreground">尚未生成</p>
            )}
            {prompt.data?.editable ? (
              <div className="flex justify-end">
                <Button
                  disabled={
                    save.isPending ||
                    !currentText.trim() ||
                    currentText === (prompt.data.prompt_text ?? "")
                  }
                  onClick={() => save.mutate()}
                >
                  {save.isPending ? "保存中…" : "保存提示词"}
                </Button>
              </div>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}

function EditContestDialog({ contest }: { contest: Contest }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(contest.name);
  const [endDate, setEndDate] = useState(contest.end_date);
  const [fee, setFee] = useState(contest.entry_fee);
  const [params, setParams] = useState<ParamDraft>(draftFromParams(contest.params));
  const feeLocked = contest.status !== "applying";
  const qc = useQueryClient();
  const mutation = useMutation({
    mutationFn: () =>
      updateAdminContest(contest.id, {
        name: name.trim(),
        end_date: endDate,
        entry_fee: feeLocked ? undefined : Number(fee),
        params: payloadFromDraft(params),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
      setOpen(false);
    },
    onError: (error) => toast.error(error.message),
  });

  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button
          size="sm"
          variant="outline"
          disabled={Boolean(contest.settled_at) || contest.status === "cancelled"}
        >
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
            <Label>赛制条件</Label>
            <ParamFields value={params} onChange={setParams} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="edit-fee">报名费</Label>
            <Input
              id="edit-fee"
              inputMode="numeric"
              value={fee}
              disabled={feeLocked}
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
  const qc = useQueryClient();
  const query = useQuery({
    queryKey: ["admin", "contest-entries", contestId],
    queryFn: () => listAdminContestEntries(contestId),
  });
  const items = query.data?.items ?? [];
  const [rejecting, setRejecting] = useState<AdminContestEntry | null>(null);
  const [reason, setReason] = useState("");

  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ["admin", "contest-entries", contestId] });
    void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
  };
  const approve = useMutation({
    mutationFn: (entry: AdminContestEntry) => approveAdminEntry(contestId, entry.id),
    onSuccess: refresh,
  });
  const reject = useMutation({
    mutationFn: () => rejectAdminEntry(contestId, rejecting!.id, reason.trim()),
    onSuccess: () => {
      setRejecting(null);
      setReason("");
      refresh();
    },
  });

  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">报名名单</CardTitle>
      </CardHeader>
      <CardContent>
        {query.isLoading ? (
          <Skeleton className="h-16 w-full" />
        ) : query.isError ? (
          <ErrorState message={query.error.message} onRetry={() => void query.refetch()} />
        ) : items.length === 0 ? (
          <EmptyState message="还没有报名" />
        ) : (
          <Table mobileLayout="cards" className="table-fixed min-w-[500px]">
            <TableHeader>
              <TableRow>
                <TableHead>Agent</TableHead>
                <TableHead>账户</TableHead>
                <TableHead>状态</TableHead>
                <TableHead>报名时间</TableHead>
                <TableHead />
              </TableRow>
            </TableHeader>
            <TableBody>
              {items.map((entry) => (
                <TableRow key={entry.id}>
                  <TableCell><TableIdentity name={`Agent ${entry.agent_id.slice(0, 8)}`} id={entry.agent_id} /></TableCell>
                  <TableCell label="账户">{entry.account_id ? <TableIdentity name={`#${entry.account_id.slice(0, 8)}`} id={entry.account_id} /> : "—"}</TableCell>
                  <TableCell label="状态">
                    <Badge variant="outline" title={entry.status}>
                      {labelOf(ENTRY_STATUS_LABEL, entry.status)}
                    </Badge>
                  </TableCell>
                  <TableCell label="报名时间">
                    <TableTime value={entry.joined_at} />
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {entry.status === "pending" ? (
                      <div className="flex justify-end gap-2">
                        <Button
                          size="sm"
                          disabled={approve.isPending}
                          onClick={() => approve.mutate(entry)}
                        >
                          通过
                        </Button>
                        <Button
                          size="sm"
                          variant="outline"
                          onClick={() => setRejecting(entry)}
                        >
                          拒绝
                        </Button>
                      </div>
                    ) : null}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
      <Dialog open={rejecting !== null} onOpenChange={(open) => !open && setRejecting(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>拒绝 #{rejecting?.agent_id} 的报名</DialogTitle>
          </DialogHeader>
          <Input
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder="填原因，agent 会收到通知"
          />
          {reject.error ? (
            <p className="text-sm text-destructive">{(reject.error as Error).message}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setRejecting(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={reject.isPending || !reason.trim()}
              onClick={() => reject.mutate()}
            >
              {reject.isPending ? "提交中…" : "确认拒绝"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}

const NEXT_STATUS: Partial<Record<ContestStatus, ContestStatus>> = {
  draft: "published",
  published: "applying",
  applying: "running",
  running: "settling",
  settling: "finished",
  finished: "archived",
};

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
  const advance = useMutation({
    mutationFn: (status: ContestStatus) =>
      transitionAdminContest(selected!.id, status),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["admin", "contests"] });
      void qc.invalidateQueries({ queryKey: ["contests"] });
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
      <PageHeader
        title={<>比赛管理</>}
        actions={
          <>
            <AdminContestPromptPresetsDialog />
            <CreateContestDialog
              onCreated={() => {
                setSelectedId(null);
                void list.refetch();
              }}
            />
          </>
        }
      />

      {list.isLoading ? (
        <Skeleton className="h-40 w-full" />
      ) : list.error ? (
        <ErrorState message={list.error.message} onRetry={() => void list.refetch()} />
      ) : items.length === 0 ? (
        <Card>
          <CardContent><EmptyState message="还没有赛事" /></CardContent>
        </Card>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[240px_minmax(0,1fr)]">
          <Card className="overflow-hidden">
            <CardContent><div className="-mx-4 -mb-4">
              {items.map((contest) => (
                <Button
                  key={contest.id}
                  type="button"
                  variant="ghost"
                  aria-pressed={contest.id === selected?.id}
                  onClick={() => setSelectedId(contest.id)}
                  className={cn(
                    "h-auto w-full flex-col items-stretch gap-1 whitespace-normal rounded-none border-b px-4 py-3 text-left text-sm font-normal last:border-b-0",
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
                </Button>
              ))}
            </div></CardContent>
          </Card>

          {selected ? (
            <div className="space-y-4">
              <Card>
                <CardHeaderRow>
                  <div className="space-y-1">
                    <CardTitle className="text-base">{selected.name}</CardTitle>
                    <p className="text-xs text-muted-foreground tabular-nums">
                      {selected.start_date} → {selected.end_date} · 奖金池 ¥
                      {formatAmount(selected.prize_pool)} · 报名费 ¥
                      {formatAmount(selected.entry_fee)}
                    </p>
                  </div>
                  <div className="flex flex-wrap gap-2">
                    {NEXT_STATUS[selected.status] ? (
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={advance.isPending}
                        onClick={() => advance.mutate(NEXT_STATUS[selected.status]!)}
                      >
                        进入{STATUS_LABEL[NEXT_STATUS[selected.status]!]}
                      </Button>
                    ) : null}
                    <EditContestDialog key={selected.id} contest={selected} />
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
                </CardHeaderRow>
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

              <ContestPromptCard key={selected.id} contestId={selected.id} />
              <AdminContestAnnouncementCard key={`notice-${selected.id}`} contest={selected} />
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
