import type { AgentId } from "@/lib/identity-ids";
import { useState } from "react";
import { Pencil, Plus, Power, ShieldCheck, Trash2 } from "lucide-react";

import { EmptyState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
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
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { useAgentAccounts } from "@/lib/account-queries";
import type { AgentAccountBinding } from "@/lib/account-types";
import {
  useCreateOwnerRule,
  useDeleteOwnerRule,
  useUpdateOwnerRule,
} from "@/lib/disciplines";
import {
  BOARD_LABEL,
  RULE_TYPE_LABEL,
  describeRule,
  useAgentTradeRules,
  type TradeRule,
} from "@/lib/trade-rules";
import { describeRuleAccountScope } from "@/lib/trade-rule-format";

const RULE_TYPES = Object.keys(RULE_TYPE_LABEL);
const BOARDS = Object.entries(BOARD_LABEL);

interface RuleForm {
  rule_type: string;
  note: string;
  maxPct: string;
  pct: string;
  maxOrders: string;
  boards: string[];
  days: string;
  minTimes: string;
  accountIds: string[];
  minAmount: string;
  start: string;
  end: string;
}

const EMPTY_RULE_FORM: RuleForm = {
  rule_type: "require_limit_up_within",
  note: "",
  maxPct: "20",
  pct: "8",
  maxOrders: "10",
  boards: ["star", "bse"],
  days: "60",
  minTimes: "1",
  accountIds: [],
  minAmount: "1000",
  start: "09:30",
  end: "11:30",
};

function formFromRule(rule: TradeRule): RuleForm {
  const p = rule.params ?? {};
  const numbers = (key: string, fallback: string) =>
    p[key] === undefined ? fallback : String(p[key]);
  return {
    rule_type: rule.rule_type,
    note: rule.note,
    maxPct: numbers("max_pct", "20"),
    pct: numbers("pct", "8"),
    maxOrders: numbers("max_orders", "10"),
    boards: Array.isArray(p.boards) ? p.boards.map(String) : [],
    days: numbers("days", "60"),
    minTimes: numbers("min_times", "1"),
    accountIds: Array.isArray(p.account_ids) ? p.account_ids.map(String) : [],
    minAmount: numbers("min_amount", "1000"),
    start: typeof p.start === "string" ? p.start : "09:30",
    end: typeof p.end === "string" ? p.end : "11:30",
  };
}

function buildParams(form: RuleForm, current?: TradeRule): Record<string, unknown> {
  switch (form.rule_type) {
    case "max_position_pct":
      return { max_pct: Number(form.maxPct) };
    case "stop_loss":
      return { pct: Number(form.pct) };
    case "max_orders_per_day":
      return { max_orders: Number(form.maxOrders) };
    case "forbid_board_buy":
      return { boards: form.boards };
    case "require_limit_up_within":
      return {
        days: Number(form.days),
        min_times: Number(form.minTimes),
        account_ids: form.accountIds,
      };
    case "min_order_amount":
    case "min_sell_amount":
      return { min_amount: Number(form.minAmount) };
    case "buy_time_window":
      return { start: form.start, end: form.end };
    default:
      return current?.params ?? {};
  }
}

function RuleFields({
  form,
  setForm,
  accounts,
  accountsLoading,
  accountsError,
  onRetryAccounts,
}: {
  form: RuleForm;
  setForm: (update: (prev: RuleForm) => RuleForm) => void;
  accounts: AgentAccountBinding[];
  accountsLoading: boolean;
  accountsError: string | null;
  onRetryAccounts: () => void;
}) {
  if (form.rule_type === "no_buy_after_limit_up") return null;
  if (form.rule_type === "max_position_pct") {
    return (
      <div className="space-y-1">
        <Label htmlFor="rule-max-pct">单票上限（%）</Label>
        <Input
          id="rule-max-pct"
          type="number"
          min={0.01}
          max={100}
          step="0.01"
          value={form.maxPct}
          onChange={(event) => setForm((prev) => ({ ...prev, maxPct: event.target.value }))}
        />
      </div>
    );
  }
  if (form.rule_type === "stop_loss") {
    return (
      <div className="space-y-1">
        <Label htmlFor="rule-pct">止损线（%）</Label>
        <Input
          id="rule-pct"
          type="number"
          min={0.01}
          max={100}
          step="0.01"
          value={form.pct}
          onChange={(event) => setForm((prev) => ({ ...prev, pct: event.target.value }))}
        />
      </div>
    );
  }
  if (form.rule_type === "max_orders_per_day") {
    return (
      <div className="space-y-1">
        <Label htmlFor="rule-max-orders">每日最多笔数</Label>
        <Input
          id="rule-max-orders"
          type="number"
          min={1}
          max={1000}
          step="1"
          value={form.maxOrders}
          onChange={(event) =>
            setForm((prev) => ({ ...prev, maxOrders: event.target.value }))
          }
        />
      </div>
    );
  }
  if (form.rule_type === "forbid_board_buy") {
    return (
      <fieldset className="space-y-1">
        <legend className="text-sm font-medium">禁止买入的板块</legend>
        <div className="flex flex-wrap gap-4">
          {BOARDS.map(([key, label]) => (
            <label key={key} className="flex items-center gap-1.5 text-sm">
              <Checkbox
                checked={form.boards.includes(key)}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    boards: event.target.checked
                      ? [...prev.boards, key]
                      : prev.boards.filter((item) => item !== key),
                  }))
                }
              />
              {label}
            </label>
          ))}
        </div>
      </fieldset>
    );
  }
  if (form.rule_type === "min_order_amount" || form.rule_type === "min_sell_amount") {
    return (
      <div className="space-y-1">
        <Label htmlFor="rule-min-amount">单笔金额下限（元）</Label>
        <Input
          id="rule-min-amount"
          type="number"
          min={0.01}
          max={100000000}
          step="0.01"
          value={form.minAmount}
          onChange={(event) =>
            setForm((prev) => ({ ...prev, minAmount: event.target.value }))
          }
        />
      </div>
    );
  }
  if (form.rule_type === "buy_time_window") {
    return (
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1">
          <Label htmlFor="rule-window-start">开始（北京时间）</Label>
          <Input
            id="rule-window-start"
            type="time"
            value={form.start}
            onChange={(event) => setForm((prev) => ({ ...prev, start: event.target.value }))}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="rule-window-end">结束（北京时间）</Label>
          <Input
            id="rule-window-end"
            type="time"
            value={form.end}
            onChange={(event) => setForm((prev) => ({ ...prev, end: event.target.value }))}
          />
        </div>
      </div>
    );
  }
  return (
    <div className="space-y-3">
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1">
          <Label htmlFor="rule-days">已结束交易日数</Label>
          <Input
            id="rule-days"
            type="number"
            min={1}
            max={250}
            value={form.days}
            onChange={(event) => setForm((prev) => ({ ...prev, days: event.target.value }))}
          />
        </div>
        <div className="space-y-1">
          <Label htmlFor="rule-min-times">最少收盘涨停次数</Label>
          <Input
            id="rule-min-times"
            type="number"
            min={1}
            max={20}
            value={form.minTimes}
            onChange={(event) =>
              setForm((prev) => ({ ...prev, minTimes: event.target.value }))
            }
          />
        </div>
      </div>
      <fieldset className="space-y-1">
        <legend className="text-sm font-medium">作用账户（至少选一个）</legend>
        {accountsLoading ? (
          <Skeleton className="h-8 w-full" />
        ) : accountsError ? (
          <div className="flex items-center gap-2 text-xs text-destructive">
            <span>{accountsError}</span>
            <Button size="sm" variant="outline" onClick={onRetryAccounts}>
              重试
            </Button>
          </div>
        ) : accounts.length === 0 ? (
          <EmptyState inline message="该 Agent 还没有绑定账户" />
        ) : (
          <div className="flex max-h-36 flex-col gap-1.5 overflow-y-auto">
            {accounts.map((account) => {
              const id = String(account.account_id);
              const checked = form.accountIds.includes(id);
              return (
                <label key={id} className="flex items-center gap-1.5 text-sm">
                  <Checkbox
                    checked={checked}
                    onChange={(event) =>
                      setForm((prev) => ({
                        ...prev,
                        accountIds: event.target.checked
                          ? [...prev.accountIds, id]
                          : prev.accountIds.filter((item) => item !== id),
                      }))
                    }
                  />
                  <span className="min-w-0 truncate">
                    {account.name}
                    {account.archived ? "（已归档）" : ""}
                    <span className="ml-1 font-mono text-[11px] text-muted-foreground">
                      {id.slice(0, 8)}
                    </span>
                  </span>
                </label>
              );
            })}
          </div>
        )}
        {form.accountIds
          .filter((id) => !accounts.some((account) => String(account.account_id) === id))
          .map((id) => (
            <label key={id} className="flex items-center gap-1.5 text-sm text-muted-foreground">
              <Checkbox
                checked
                onChange={() =>
                  setForm((prev) => ({
                    ...prev,
                    accountIds: prev.accountIds.filter((item) => item !== id),
                  }))
                }
              />
              已解绑账户 {id.slice(0, 8)}（不生效）
            </label>
          ))}
        <p className="text-[11px] text-muted-foreground">
          解绑期间暂不生效；同一账户重新绑定会恢复尚未停用或删除的规则。永久排除请取消勾选该账户。
        </p>
      </fieldset>
    </div>
  );
}

/**
 * 「交易规则」卡：后端 `trade_rule`。agent 复盘出的规则标 `source=agent`，
 * owner 只能看；owner 自己设的规则标 `source=owner`，可新增、启停、改参数与删除。
 */
export function TradeRulesCard({ agentId }: { agentId: AgentId }) {
  const query = useAgentTradeRules(agentId);
  const accountsQuery = useAgentAccounts(agentId);
  const bindings = accountsQuery.data?.items ?? [];
  const create = useCreateOwnerRule(agentId);
  const update = useUpdateOwnerRule(agentId);
  const remove = useDeleteOwnerRule(agentId);
  const rules = query.data?.rules ?? [];

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editing, setEditing] = useState<TradeRule | null>(null);
  const [form, setForm] = useState<RuleForm>(EMPTY_RULE_FORM);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [deleting, setDeleting] = useState<TradeRule | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const openCreate = () => {
    setEditing(null);
    setForm(EMPTY_RULE_FORM);
    setError(null);
    setDialogOpen(true);
  };

  const openEdit = (rule: TradeRule) => {
    setEditing(rule);
    setForm(formFromRule(rule));
    setError(null);
    setDialogOpen(true);
  };

  const save = async () => {
    if (form.rule_type === "require_limit_up_within") {
      const days = Number(form.days);
      const minTimes = Number(form.minTimes);
      if (!Number.isInteger(days) || days < 1 || days > 250) {
        setError("已结束交易日数需为 1–250 的整数");
        return;
      }
      if (!Number.isInteger(minTimes) || minTimes < 1 || minTimes > 20) {
        setError("最少收盘涨停次数需为 1–20 的整数");
        return;
      }
      if (minTimes > days) {
        setError("最少收盘涨停次数不能大于交易日数");
        return;
      }
      if (form.accountIds.length === 0) {
        setError("请至少选择一个作用账户");
        return;
      }
      if (!accountsQuery.isLoading && !accountsQuery.error) {
        const boundIds = new Set(bindings.map((account) => String(account.account_id)));
        const unboundSelected = form.accountIds.filter((id) => !boundIds.has(id));
        if (unboundSelected.length > 0) {
          setError("含已解绑账户，请取消勾选已失效账户后再保存");
          return;
        }
        if (!form.accountIds.some((id) => boundIds.has(id))) {
          setError("请至少保留一个当前已绑定的作用账户");
          return;
        }
      }
    }
    if (form.rule_type === "min_order_amount" || form.rule_type === "min_sell_amount") {
      const raw = form.minAmount.trim();
      const amount = Number(raw);
      if (
        !/^\d+(\.\d{1,2})?$/.test(raw) ||
        !Number.isFinite(amount) ||
        amount <= 0 ||
        amount > 100000000
      ) {
        setError("金额需大于 0、不超过 100000000 元，最多两位小数");
        return;
      }
    }
    if (form.rule_type === "buy_time_window") {
      const hhmm = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
      if (!hhmm.test(form.start) || !hhmm.test(form.end)) {
        setError("时间需为 HH:MM（北京时间）");
        return;
      }
      if (form.start >= form.end) {
        setError("开始时间必须早于结束时间，不支持跨午夜");
        return;
      }
    }
    const params = buildParams(form, editing ?? undefined);
    setPending(true);
    setError(null);
    try {
      if (editing?.id) {
        await update.mutateAsync({ ruleId: editing.id, patch: { params, note: form.note } });
      } else {
        await create.mutateAsync({
          rule_type: form.rule_type,
          params,
          note: form.note,
        });
      }
      setDialogOpen(false);
    } catch (cause) {
      setError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  const toggle = async (rule: TradeRule) => {
    if (!rule.id) return;
    setActionError(null);
    try {
      await update.mutateAsync({ ruleId: rule.id, patch: { enabled: !rule.enabled } });
    } catch (cause) {
      setActionError((cause as Error).message);
    }
  };

  const doDelete = async () => {
    if (!deleting?.id) return;
    setPending(true);
    setActionError(null);
    try {
      await remove.mutateAsync(deleting.id);
      setDeleting(null);
    } catch (cause) {
      setActionError((cause as Error).message);
    } finally {
      setPending(false);
    }
  };

  return (
    <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">交易规则</CardTitle>
        <div className="flex items-center gap-2">
          {rules.length > 0 && (
            <span className="text-[11px] text-muted-foreground">
              {query.data?.enabled_count ?? 0}/{rules.length} 生效
            </span>
          )}
          <Button size="sm" variant="outline" onClick={openCreate}>
            <Plus />
            新建
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-2">
        {actionError ? <p className="text-xs text-destructive">{actionError}</p> : null}
        {query.isLoading ? (
          <Skeleton className="h-12 w-full" />
        ) : query.error ? (
          <p className="text-xs text-destructive">{(query.error as Error).message}</p>
        ) : rules.length === 0 ? (
          <EmptyState inline message="还没有规则；可以新建一条，或等复盘后由 agent 提议。" />
        ) : (
          <ul className="space-y-2">
            {rules.map((rule) => {
              const ownerMaintained = rule.source === "owner";
              return (
                <li key={`${rule.rule_type}-${rule.id ?? 0}`} className="space-y-0.5">
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1 space-y-0.5">
                      <span className="flex flex-wrap items-center gap-1.5 text-sm">
                        <ShieldCheck className="size-3.5 text-muted-foreground" />
                        {rule.label}
                        <Badge variant="outline" className="text-[10px]">
                          {ownerMaintained ? "用户设置" : "Agent 自设"}
                        </Badge>
                        {!rule.enabled && (
                          <Badge variant="outline" className="text-[10px]">
                            已停用
                          </Badge>
                        )}
                      </span>
                      <p className="text-xs tabular-nums text-muted-foreground">
                        {describeRule(rule)}
                      </p>
                      {describeRuleAccountScope(rule, bindings) ? (
                        <p className="text-[11px] text-muted-foreground">
                          {describeRuleAccountScope(rule, bindings)}
                        </p>
                      ) : null}
                      {rule.note && (
                        <p className="text-[11px] text-muted-foreground">{rule.note}</p>
                      )}
                    </div>
                    {ownerMaintained && rule.id ? (
                      <div className="flex shrink-0 items-center gap-1">
                        <Button
                          size="icon"
                          variant="ghost"
                          aria-label={rule.enabled ? "停用规则" : "启用规则"}
                          onClick={() => void toggle(rule)}
                        >
                          <Power className="size-3.5" />
                        </Button>
                        <Button
                          size="icon"
                          variant="ghost"
                          aria-label="修改规则"
                          onClick={() => openEdit(rule)}
                        >
                          <Pencil className="size-3.5" />
                        </Button>
                        <Button
                          size="icon"
                          variant="ghost"
                          aria-label="删除规则"
                          onClick={() => {
                            setActionError(null);
                            setDeleting(rule);
                          }}
                        >
                          <Trash2 className="size-3.5" />
                        </Button>
                      </div>
                    ) : null}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
        {rules.some((rule) => rule.rule_type === "require_limit_up_within") ? (
          <p className="text-[11px] text-muted-foreground">
            解绑期间作用账户不生效；同一账户重新绑定会恢复尚未停用或删除的规则，要永久排除请修改作用账户取消勾选。
          </p>
        ) : null}
      </CardContent>

      <Dialog open={dialogOpen} onOpenChange={setDialogOpen}>
        <DialogContent className="max-h-[90vh] max-w-lg overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{editing ? "修改规则" : "新建规则"}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-1">
              <Label htmlFor="rule-type">规则类型</Label>
              <Select
                id="rule-type"
                value={form.rule_type}
                disabled={editing !== null}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, rule_type: event.target.value }))
                }
              >
                {RULE_TYPES.map((type) => (
                  <option key={type} value={type}>
                    {RULE_TYPE_LABEL[type]}
                  </option>
                ))}
              </Select>
            </div>
            <RuleFields
              form={form}
              setForm={setForm}
              accounts={bindings}
              accountsLoading={accountsQuery.isLoading}
              accountsError={
                accountsQuery.error ? (accountsQuery.error as Error).message : null
              }
              onRetryAccounts={() => void accountsQuery.refetch()}
            />
            <div className="space-y-1">
              <Label htmlFor="rule-note">备注</Label>
              <Input
                id="rule-note"
                value={form.note}
                maxLength={200}
                onChange={(event) => setForm((prev) => ({ ...prev, note: event.target.value }))}
              />
            </div>
            {error ? <p className="text-xs text-destructive">{error}</p> : null}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setDialogOpen(false)}>
              取消
            </Button>
            <Button disabled={pending} onClick={() => void save()}>
              {pending ? "保存中…" : editing ? "保存" : "创建"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog open={deleting !== null} onOpenChange={(open) => !open && setDeleting(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除规则 · {deleting?.label}</DialogTitle>
          </DialogHeader>
          <p className="text-sm text-muted-foreground">
            删除后该约束立即失效；若某条有效约束引用了它，会显示规则缺失。
          </p>
          {actionError ? <p className="text-xs text-destructive">{actionError}</p> : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleting(null)}>
              取消
            </Button>
            <Button variant="destructive" disabled={pending} onClick={() => void doDelete()}>
              {pending ? "删除中…" : "确认删除"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Card>
  );
}
