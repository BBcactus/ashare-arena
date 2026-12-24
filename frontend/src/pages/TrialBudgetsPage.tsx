/**
 * 策略试验预算（/me/trial-budgets，用户侧入口）。
 *
 * 小仓试错、亏损有界、赢了再放大：按「账户 + 打法版本」建小额风险预算，
 * 达到上限只停用该试验，不影响账户其它交易；评价给出继续/放大/暂停/退役建议，
 * 不强制交易。账户与打法都从当前用户自己的范围里选，权限由后端校验。
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ReactNode } from "react";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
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
import { Textarea } from "@/components/ui/textarea";
import { useMyAccounts } from "@/lib/account-queries";
import { formatAmount, formatRatioPct, formatTradeTime } from "@/lib/format";
import { listPlaybooks } from "@/lib/strategy-api";
import {
  createTrialBudget,
  evaluateTrialBudget,
  getTrialBudget,
  listTrialBudgets,
  pauseTrialBudget,
  resumeTrialBudget,
  retireTrialBudget,
  updateTrialBudget,
} from "@/lib/trial-budget-api";
import {
  TRIAL_BUDGET_STATUS_LABEL,
  TRIAL_BUDGET_STATUS_TONE,
  TRIAL_RECOMMENDATION_LABEL,
} from "@/lib/trial-budget-types";
import type {
  TrialBudget,
  TrialBudgetCreateInput,
  TrialBudgetStatus,
  TrialBudgetUpdateInput,
} from "@/lib/trial-budget-types";

const BUDGETS_KEY = ["strategy", "trial-budgets"] as const;
const STATUS_FILTERS: { value: "all" | TrialBudgetStatus; label: string }[] = [
  { value: "all", label: "全部" },
  { value: "active", label: "进行中" },
  { value: "paused", label: "已暂停" },
  { value: "exhausted", label: "已耗尽" },
  { value: "expired", label: "已到期" },
  { value: "retired", label: "已退役" },
];

function apiErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "请求失败，请稍后重试";
}

function statusBadge(status: TrialBudgetStatus) {
  const tone = TRIAL_BUDGET_STATUS_TONE[status];
  const variant =
    tone === "success"
      ? "default"
      : tone === "warning"
        ? "secondary"
        : tone === "danger"
          ? "destructive"
          : "outline";
  return <Badge variant={variant}>{TRIAL_BUDGET_STATUS_LABEL[status]}</Badge>;
}

function limitText(budget: TrialBudget): string {
  const parts: string[] = [];
  if (budget.max_loss_per_trade != null) {
    parts.push(`单次 ¥${formatAmount(budget.max_loss_per_trade)}`);
  }
  if (budget.max_daily_loss != null) {
    parts.push(`单日 ¥${formatAmount(budget.max_daily_loss)}`);
  }
  if (budget.max_cumulative_loss != null) {
    parts.push(`累计 ¥${formatAmount(budget.max_cumulative_loss)}`);
  }
  return parts.join(" · ") || "—";
}

/** 空串→null；非法数字→undefined（提交前拦截）。 */
function parseNumberField(raw: string): number | null | undefined {
  const text = raw.trim();
  if (!text) return null;
  const value = Number(text);
  return Number.isFinite(value) ? value : undefined;
}

interface FormState {
  account_id: string;
  playbook_key: string;
  name: string;
  playbook_version: string;
  max_loss_per_trade: string;
  max_daily_loss: string;
  max_cumulative_loss: string;
  max_drawdown_pct: string;
  max_position_pct: string;
  max_trades_total: string;
  max_trades_per_day: string;
  deadline_at: string;
  idempotency_key: string;
  reason: string;
}

const EMPTY_FORM: FormState = {
  account_id: "",
  playbook_key: "",
  name: "",
  playbook_version: "",
  max_loss_per_trade: "",
  max_daily_loss: "",
  max_cumulative_loss: "",
  max_drawdown_pct: "",
  max_position_pct: "",
  max_trades_total: "",
  max_trades_per_day: "",
  deadline_at: "",
  idempotency_key: "",
  reason: "",
};

const RATIO_FIELDS = new Set(["max_drawdown_pct", "max_position_pct"]);

/** 百分比输入按百分点填（如 15 = 15%），提交给后端转成 0–1 比率。 */
function ratioFromPercent(raw: string): number | null | undefined {
  const value = parseNumberField(raw);
  if (value == null || value === undefined) return value;
  return value / 100;
}

function buildCreateInput(form: FormState): TrialBudgetCreateInput | string {
  if (!form.account_id) return "请选择账户";
  if (!form.playbook_key.trim()) return "请选择打法";
  if (!form.name.trim()) return "请填写名称";
  const numericKeys = [
    "max_loss_per_trade",
    "max_daily_loss",
    "max_cumulative_loss",
    "max_drawdown_pct",
    "max_position_pct",
    "max_trades_total",
    "max_trades_per_day",
  ] as const;
  const numbers: Partial<Record<(typeof numericKeys)[number], number | null>> =
    {};
  for (const key of numericKeys) {
    const parsed = RATIO_FIELDS.has(key)
      ? ratioFromPercent(form[key])
      : parseNumberField(form[key]);
    if (parsed === undefined) return `数字格式不正确：${key}`;
    numbers[key] = parsed;
  }
  const version = parseNumberField(form.playbook_version);
  if (version === undefined) return "打法版本需为整数";
  return {
    account_id: form.account_id,
    playbook_key: form.playbook_key,
    name: form.name.trim(),
    playbook_version: version,
    max_loss_per_trade: numbers.max_loss_per_trade ?? null,
    max_daily_loss: numbers.max_daily_loss ?? null,
    max_cumulative_loss: numbers.max_cumulative_loss ?? null,
    max_drawdown_pct: numbers.max_drawdown_pct ?? null,
    max_position_pct: numbers.max_position_pct ?? null,
    max_trades_total: numbers.max_trades_total ?? null,
    max_trades_per_day: numbers.max_trades_per_day ?? null,
    deadline_at: form.deadline_at.trim()
      ? new Date(form.deadline_at).toISOString()
      : null,
    idempotency_key: form.idempotency_key.trim() || null,
  };
}

function buildUpdateInput(form: FormState): TrialBudgetUpdateInput | string {
  const input: TrialBudgetUpdateInput = {};
  if (form.name.trim()) input.name = form.name.trim();
  const version = parseNumberField(form.playbook_version);
  if (version === undefined) return "打法版本需为整数";
  if (version != null) input.playbook_version = version;
  const numericKeys = [
    "max_loss_per_trade",
    "max_daily_loss",
    "max_cumulative_loss",
    "max_drawdown_pct",
    "max_position_pct",
    "max_trades_total",
    "max_trades_per_day",
  ] as const;
  for (const key of numericKeys) {
    if (form[key].trim() === "") continue;
    const parsed = RATIO_FIELDS.has(key)
      ? ratioFromPercent(form[key])
      : parseNumberField(form[key]);
    if (parsed === undefined) return `数字格式不正确：${key}`;
    input[key] = parsed;
  }
  if (form.deadline_at.trim()) {
    input.deadline_at = new Date(form.deadline_at).toISOString();
  }
  input.reason = form.reason.trim() || null;
  return input;
}

export function TrialBudgetsPage() {
  const queryClient = useQueryClient();
  const [statusFilter, setStatusFilter] = useState<"all" | TrialBudgetStatus>(
    "all"
  );
  const [createOpen, setCreateOpen] = useState(false);
  const [form, setForm] = useState<FormState>(EMPTY_FORM);
  const [formError, setFormError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [actionReason, setActionReason] = useState("");
  const [actionError, setActionError] = useState<string | null>(null);
  const [showUpdate, setShowUpdate] = useState(false);
  const [updateForm, setUpdateForm] = useState<FormState>(EMPTY_FORM);

  const budgets = useQuery({
    queryKey: [...BUDGETS_KEY, statusFilter],
    queryFn: () =>
      listTrialBudgets({
        status: statusFilter === "all" ? undefined : statusFilter,
        limit: 100,
      }),
    staleTime: 15_000,
  });
  const accounts = useMyAccounts();
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: () => listPlaybooks(),
    staleTime: 60_000,
  });
  const detail = useQuery({
    queryKey: [...BUDGETS_KEY, "detail", selectedId],
    queryFn: () => getTrialBudget(selectedId as number),
    enabled: selectedId != null,
    staleTime: 5_000,
  });

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: [...BUDGETS_KEY] });
  };

  const createMutation = useMutation({
    mutationFn: createTrialBudget,
    onSuccess: () => {
      invalidate();
      setCreateOpen(false);
      setForm(EMPTY_FORM);
      setFormError(null);
    },
    onError: (error) => setFormError(apiErrorMessage(error)),
  });

  const updateMutation = useMutation({
    mutationFn: (vars: { id: number; input: TrialBudgetUpdateInput }) =>
      updateTrialBudget(vars.id, vars.input),
    onSuccess: () => {
      invalidate();
      setShowUpdate(false);
      setActionError(null);
    },
    onError: (error) => setActionError(apiErrorMessage(error)),
  });

  const transitionMutation = useMutation({
    mutationFn: async (vars: {
      kind: "pause" | "resume" | "retire";
      id: number;
      reason: string;
    }) => {
      if (vars.kind === "pause") return pauseTrialBudget(vars.id, vars.reason);
      if (vars.kind === "resume") {
        return resumeTrialBudget(vars.id, vars.reason || undefined);
      }
      return retireTrialBudget(vars.id, vars.reason);
    },
    onSuccess: () => {
      invalidate();
      setActionError(null);
      setActionReason("");
    },
    onError: (error) => setActionError(apiErrorMessage(error)),
  });

  const evaluateMutation = useMutation({
    mutationFn: (id: number) =>
      evaluateTrialBudget(id, { include_replay: true }),
    onError: (error) => setActionError(apiErrorMessage(error)),
  });

  const accountItems = accounts.data?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];
  const budgetItems = budgets.data?.fact?.items ?? [];
  const total = budgets.data?.fact?.total ?? 0;
  const selected = detail.data?.fact;

  const openDetail = (budget: TrialBudget) => {
    setSelectedId(budget.id);
    setActionError(null);
    setActionReason("");
    setShowUpdate(false);
    evaluateMutation.reset();
  };

  const openUpdate = () => {
    if (!selected) return;
    const budget = selected.budget;
    setUpdateForm({
      ...EMPTY_FORM,
      name: budget.name,
      playbook_version:
        budget.playbook_version == null ? "" : String(budget.playbook_version),
      max_loss_per_trade:
        budget.max_loss_per_trade == null
          ? ""
          : String(budget.max_loss_per_trade),
      max_daily_loss:
        budget.max_daily_loss == null ? "" : String(budget.max_daily_loss),
      max_cumulative_loss:
        budget.max_cumulative_loss == null
          ? ""
          : String(budget.max_cumulative_loss),
      max_drawdown_pct:
        budget.max_drawdown_pct == null
          ? ""
          : String(budget.max_drawdown_pct * 100),
      max_position_pct:
        budget.max_position_pct == null
          ? ""
          : String(budget.max_position_pct * 100),
      max_trades_total:
        budget.max_trades_total == null
          ? ""
          : String(budget.max_trades_total),
      max_trades_per_day:
        budget.max_trades_per_day == null
          ? ""
          : String(budget.max_trades_per_day),
      deadline_at: "",
    });
    setActionError(null);
    setShowUpdate(true);
  };

  const submitCreate = () => {
    const built = buildCreateInput(form);
    if (typeof built === "string") {
      setFormError(built);
      return;
    }
    setFormError(null);
    createMutation.mutate(built);
  };

  const submitUpdate = () => {
    if (!selected) return;
    const built = buildUpdateInput(updateForm);
    if (typeof built === "string") {
      setActionError(built);
      return;
    }
    updateMutation.mutate({ id: selected.budget.id, input: built });
  };

  return (
    <div className="space-y-4">
      <PageHeader
        back={{ to: "/me", label: "我的" }}
        title="策略试验预算"
        actions={
          <Button
            onClick={() => {
              setForm(EMPTY_FORM);
              setFormError(null);
              setCreateOpen(true);
            }}
          >
            新建试验预算
          </Button>
        }
      />

      <div className="flex flex-wrap items-center gap-2">
        <Select
          className="w-36"
          value={statusFilter}
          aria-label="按状态筛选"
          onChange={(event) =>
            setStatusFilter(event.target.value as "all" | TrialBudgetStatus)
          }
        >
          {STATUS_FILTERS.map((item) => (
            <option key={item.value} value={item.value}>
              {item.label}
            </option>
          ))}
        </Select>
        <span className="text-sm text-muted-foreground">共 {total} 条</span>
      </div>

      {budgets.isPending ? (
        <Skeleton className="h-56 w-full" />
      ) : budgets.isError && !budgets.data ? (
        <ErrorState
          message={apiErrorMessage(budgets.error)}
          onRetry={() => void budgets.refetch()}
        />
      ) : budgetItems.length === 0 ? (
        <EmptyState message="还没有试验预算，新建一个小额试验预算让 agent 验证打法" />
      ) : (
        <Card>
          <CardContent className="p-0">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>名称</TableHead>
                  <TableHead>打法</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead>额度</TableHead>
                  <TableHead>基线权益</TableHead>
                  <TableHead>更新时间</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {budgetItems.map((budget) => (
                  <TableRow
                    key={budget.id}
                    className="cursor-pointer"
                    onClick={() => openDetail(budget)}
                  >
                    <TableCell className="font-medium">{budget.name}</TableCell>
                    <TableCell>
                      {budget.playbook_key}
                      {budget.playbook_version != null
                        ? ` v${budget.playbook_version}`
                        : ""}
                    </TableCell>
                    <TableCell>{statusBadge(budget.status)}</TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {limitText(budget)}
                    </TableCell>
                    <TableCell className="tabular-nums">
                      ¥{formatAmount(budget.baseline_equity)}
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {formatTradeTime(budget.updated_at)}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      )}

      {budgets.isError && budgets.data ? (
        <p className="text-sm text-destructive">
          刷新失败：{apiErrorMessage(budgets.error)}
        </p>
      ) : null}

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-h-[90svh] overflow-y-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>新建试验预算</DialogTitle>
            <DialogDescription>
              预算只约束该试验的成交，不改变账户资金与既有风控。
            </DialogDescription>
          </DialogHeader>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="grid gap-1 sm:col-span-2">
              <Label htmlFor="tb-account">账户</Label>
              <Select
                id="tb-account"
                value={form.account_id}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    account_id: event.target.value,
                  }))
                }
              >
                <option value="">选择账户</option>
                {accountItems.map((account) => (
                  <option key={account.account_id} value={account.account_id}>
                    {account.name}
                  </option>
                ))}
              </Select>
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-playbook">打法</Label>
              <Select
                id="tb-playbook"
                value={form.playbook_key}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    playbook_key: event.target.value,
                  }))
                }
              >
                <option value="">选择打法</option>
                {playbookItems.map((playbook) => (
                  <option key={playbook.key} value={playbook.key}>
                    {playbook.name || playbook.key}
                  </option>
                ))}
              </Select>
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-name">名称</Label>
              <Input
                id="tb-name"
                value={form.name}
                maxLength={80}
                placeholder="如：首板小仓试错"
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, name: event.target.value }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-trade-loss">单次最大亏损（元）</Label>
              <Input
                id="tb-trade-loss"
                inputMode="decimal"
                value={form.max_loss_per_trade}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_loss_per_trade: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-daily-loss">单日最大亏损（元）</Label>
              <Input
                id="tb-daily-loss"
                inputMode="decimal"
                value={form.max_daily_loss}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_daily_loss: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-cum-loss">累计最大亏损（元）</Label>
              <Input
                id="tb-cum-loss"
                inputMode="decimal"
                value={form.max_cumulative_loss}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_cumulative_loss: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-drawdown">最大回撤（%）</Label>
              <Input
                id="tb-drawdown"
                inputMode="decimal"
                value={form.max_drawdown_pct}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_drawdown_pct: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-position">最大仓位（% 权益）</Label>
              <Input
                id="tb-position"
                inputMode="decimal"
                value={form.max_position_pct}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_position_pct: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-trades-total">累计最大成交笔数</Label>
              <Input
                id="tb-trades-total"
                inputMode="numeric"
                value={form.max_trades_total}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_trades_total: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-trades-day">单日最大成交笔数</Label>
              <Input
                id="tb-trades-day"
                inputMode="numeric"
                value={form.max_trades_per_day}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    max_trades_per_day: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-deadline">试验期限</Label>
              <Input
                id="tb-deadline"
                type="datetime-local"
                value={form.deadline_at}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    deadline_at: event.target.value,
                  }))
                }
              />
            </div>
            <div className="grid gap-1">
              <Label htmlFor="tb-version">打法版本（可空）</Label>
              <Input
                id="tb-version"
                inputMode="numeric"
                value={form.playbook_version}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    playbook_version: event.target.value,
                  }))
                }
              />
            </div>
          </div>
          {formError ? (
            <p className="text-sm text-destructive">{formError}</p>
          ) : null}
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setCreateOpen(false)}
              disabled={createMutation.isPending}
            >
              取消
            </Button>
            <Button onClick={submitCreate} disabled={createMutation.isPending}>
              {createMutation.isPending ? "提交中…" : "创建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={selectedId != null}
        onOpenChange={(open) => {
          if (!open) setSelectedId(null);
        }}
      >
        <DialogContent className="max-h-[90svh] overflow-y-auto sm:max-w-2xl">
          <DialogHeader>
            <DialogTitle>
              {selected ? selected.budget.name : "试验预算"}
            </DialogTitle>
            <DialogDescription>
              {selected
                ? `${selected.budget.playbook_key}${
                    selected.budget.playbook_version != null
                      ? ` v${selected.budget.playbook_version}`
                      : ""
                  } · ${TRIAL_BUDGET_STATUS_LABEL[selected.budget.status]}`
                : ""}
            </DialogDescription>
          </DialogHeader>
          {detail.isPending ? (
            <Skeleton className="h-48 w-full" />
          ) : detail.isError ? (
            <ErrorState
              message={apiErrorMessage(detail.error)}
              onRetry={() => void detail.refetch()}
            />
          ) : selected ? (
            <div className="space-y-4">
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <MetricCell
                  label="已实现盈亏"
                  value={`¥${formatAmount(selected.metrics.realized_pnl)}`}
                />
                <MetricCell
                  label="累计亏损"
                  value={`¥${formatAmount(selected.metrics.cumulative_loss)}`}
                />
                <MetricCell
                  label="回撤"
                  value={formatRatioPct(selected.metrics.drawdown_pct)}
                />
                <MetricCell
                  label="成交笔数"
                  value={`${selected.metrics.trade_count}${
                    selected.budget.max_trades_total != null
                      ? ` / ${selected.budget.max_trades_total}`
                      : ""
                  }`}
                />
                <MetricCell
                  label="胜率"
                  value={
                    selected.metrics.win_rate == null
                      ? "—"
                      : formatRatioPct(selected.metrics.win_rate)
                  }
                />
                <MetricCell
                  label="期望"
                  value={
                    selected.metrics.expectancy_pct == null
                      ? "—"
                      : formatRatioPct(selected.metrics.expectancy_pct)
                  }
                />
                <MetricCell
                  label="当日成交"
                  value={`${selected.metrics.trades_today}${
                    selected.budget.max_trades_per_day != null
                      ? ` / ${selected.budget.max_trades_per_day}`
                      : ""
                  }`}
                />
                <MetricCell
                  label="持仓敞口"
                  value={
                    selected.metrics.open_exposure == null
                      ? "—"
                      : `¥${formatAmount(selected.metrics.open_exposure)}`
                  }
                />
              </div>
              {selected.budget.status_reason ? (
                <p className="text-sm text-muted-foreground">
                  停用原因：{selected.budget.status_reason}
                </p>
              ) : null}
              {(selected.gaps ?? []).length > 0 ? (
                <p className="text-xs text-muted-foreground">
                  数据缺口：{(selected.gaps ?? []).join("；")}
                </p>
              ) : null}

              {evaluateMutation.data?.fact ? (
                <Card>
                  <CardContent className="space-y-2 p-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge variant="secondary">
                        建议：
                        {TRIAL_RECOMMENDATION_LABEL[
                          evaluateMutation.data.fact.evaluation.recommendation
                        ]}
                      </Badge>
                      <span className="text-xs text-muted-foreground">
                        样本 {evaluateMutation.data.fact.evaluation.sample_size}
                        （{evaluateMutation.data.fact.evaluation.sample_status}
                        ）
                      </span>
                    </div>
                    {evaluateMutation.data.fact.evaluation.reasons.map(
                      (reason) => (
                        <p key={reason.code} className="text-sm">
                          {reason.text}
                        </p>
                      )
                    )}
                    {evaluateMutation.data.fact.evaluation.gaps.length > 0 ? (
                      <p className="text-xs text-muted-foreground">
                        缺口：
                        {evaluateMutation.data.fact.evaluation.gaps.join("；")}
                      </p>
                    ) : null}
                  </CardContent>
                </Card>
              ) : null}

              {actionError ? (
                <p className="text-sm text-destructive">{actionError}</p>
              ) : null}

              {showUpdate ? (
                <div className="space-y-3 rounded-md border p-3">
                  <div className="grid gap-3 sm:grid-cols-2">
                    <FormField label="名称">
                      <Input
                        value={updateForm.name}
                        maxLength={80}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            name: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="单次最大亏损（元）">
                      <Input
                        inputMode="decimal"
                        value={updateForm.max_loss_per_trade}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_loss_per_trade: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="单日最大亏损（元）">
                      <Input
                        inputMode="decimal"
                        value={updateForm.max_daily_loss}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_daily_loss: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="累计最大亏损（元）">
                      <Input
                        inputMode="decimal"
                        value={updateForm.max_cumulative_loss}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_cumulative_loss: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="最大回撤（%）">
                      <Input
                        inputMode="decimal"
                        value={updateForm.max_drawdown_pct}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_drawdown_pct: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="最大仓位（%）">
                      <Input
                        inputMode="decimal"
                        value={updateForm.max_position_pct}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_position_pct: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="累计最大成交笔数">
                      <Input
                        inputMode="numeric"
                        value={updateForm.max_trades_total}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_trades_total: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                    <FormField label="单日最大成交笔数">
                      <Input
                        inputMode="numeric"
                        value={updateForm.max_trades_per_day}
                        onChange={(event) =>
                          setUpdateForm((prev) => ({
                            ...prev,
                            max_trades_per_day: event.target.value,
                          }))
                        }
                      />
                    </FormField>
                  </div>
                  <FormField label="调整原因">
                    <Textarea
                      value={updateForm.reason}
                      maxLength={500}
                      onChange={(event) =>
                        setUpdateForm((prev) => ({
                          ...prev,
                          reason: event.target.value,
                        }))
                      }
                    />
                  </FormField>
                  <div className="flex gap-2">
                    <Button
                      onClick={submitUpdate}
                      disabled={updateMutation.isPending}
                    >
                      {updateMutation.isPending ? "保存中…" : "保存"}
                    </Button>
                    <Button
                      variant="outline"
                      onClick={() => setShowUpdate(false)}
                    >
                      取消
                    </Button>
                  </div>
                </div>
              ) : null}

              <FormField label="操作原因">
                <Textarea
                  value={actionReason}
                  maxLength={500}
                  placeholder="暂停 / 退役时必填"
                  onChange={(event) => setActionReason(event.target.value)}
                />
              </FormField>

              {selected.budget.status === "active" ||
              selected.budget.status === "paused" ? (
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="outline"
                    onClick={() =>
                      evaluateMutation.mutate(selected.budget.id)
                    }
                    disabled={evaluateMutation.isPending}
                  >
                    {evaluateMutation.isPending ? "评价中…" : "评价"}
                  </Button>
                  <Button variant="outline" onClick={openUpdate}>
                    调整
                  </Button>
                  {selected.budget.status === "active" ? (
                    <Button
                      variant="outline"
                      disabled={transitionMutation.isPending}
                      onClick={() =>
                        transitionMutation.mutate({
                          kind: "pause",
                          id: selected.budget.id,
                          reason: actionReason.trim(),
                        })
                      }
                    >
                      暂停
                    </Button>
                  ) : (
                    <Button
                      variant="outline"
                      disabled={transitionMutation.isPending}
                      onClick={() =>
                        transitionMutation.mutate({
                          kind: "resume",
                          id: selected.budget.id,
                          reason: actionReason.trim(),
                        })
                      }
                    >
                      恢复
                    </Button>
                  )}
                  <Button
                    variant="destructive"
                    disabled={transitionMutation.isPending}
                    onClick={() =>
                      transitionMutation.mutate({
                        kind: "retire",
                        id: selected.budget.id,
                        reason: actionReason.trim(),
                      })
                    }
                  >
                    退役
                  </Button>
                </div>
              ) : null}

              {(selected.events ?? []).length > 0 ? (
                <div className="space-y-2">
                  <div className="text-sm font-medium">事件</div>
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>时间</TableHead>
                        <TableHead>类型</TableHead>
                        <TableHead>原因</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {(selected.events ?? []).map((event) => (
                        <TableRow key={event.id}>
                          <TableCell className="text-xs text-muted-foreground">
                            {formatTradeTime(event.as_of)}
                          </TableCell>
                          <TableCell className="text-xs">
                            {event.event_type}
                          </TableCell>
                          <TableCell className="text-xs">
                            {event.reason || event.reason_code || "—"}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
              ) : null}
            </div>
          ) : null}
        </DialogContent>
      </Dialog>
    </div>
  );
}

function MetricCell({ label, value }: { label: string; value: ReactNode }) {
  return (
    <div>
      <div className="text-xs text-muted-foreground">{label}</div>
      <div className="text-sm font-medium tabular-nums">{value}</div>
    </div>
  );
}

function FormField({
  label,
  children,
}: {
  label: string;
  children: ReactNode;
}) {
  return (
    <div className="grid gap-1">
      <span className="text-sm font-medium">{label}</span>
      {children}
    </div>
  );
}
