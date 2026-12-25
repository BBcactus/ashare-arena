/**
 * 声明式盘中策略规则列表（/me/strategy-rules）。
 *
 * 设计见 docs/design/intraday-strategy-execution.md §9.4：健康条 + 账户开关 +
 * 规则列表 + 新建。所有写操作由后端校验权限与状态机，前端只展示真实返回。
 */
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate } from "react-router";
import { Plus } from "lucide-react";

import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeaderRow,
  CardTitle,
} from "@/components/ui/card";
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
import { Switch } from "@/components/ui/switch";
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
import { formatTradeTime } from "@/lib/format";
import {
  createStrategyRule,
  getStrategyHealth,
  listStrategyAccountSwitches,
  listStrategyRules,
  setStrategyAccountSwitch,
  strategyRuleErrorMessage,
} from "@/lib/strategy-rule-api";
import {
  autoStopReasonLabel,
  ruleStatusLabel,
  ruleStatusTone,
  type RuleTone,
} from "@/lib/strategy-rule-format";
import type {
  AccountSwitch,
  StrategyRuleListItem,
} from "@/lib/strategy-rule-types";

const RULES_KEY = ["strategy", "rules"] as const;
const PAGE_SIZE = 20;

const STATUS_FILTERS = [
  { value: "all", label: "全部状态" },
  { value: "draft", label: "草稿" },
  { value: "validated", label: "已校验" },
  { value: "replay_checked", label: "已过门槛" },
  { value: "shadow", label: "影子观察" },
  { value: "active", label: "运行中" },
  { value: "paused", label: "已暂停" },
  { value: "standby", label: "待命" },
  { value: "auto_stopped", label: "已自动停用" },
  { value: "retired", label: "已退役" },
];

const TONE_VARIANT: Record<RuleTone, "default" | "secondary" | "destructive" | "outline"> = {
  success: "default",
  info: "secondary",
  warning: "secondary",
  danger: "destructive",
  neutral: "outline",
};

function RuleBadge({ status }: { status: string }) {
  return (
    <Badge variant={TONE_VARIANT[ruleStatusTone(status)]}>
      {ruleStatusLabel(status)}
    </Badge>
  );
}

const SPEC_TEMPLATE = JSON.stringify(
  {
    schema_version: 1,
    dsl_version: "strategy-dsl.v1",
    feature_catalog_version: "strategy-features.v1",
    universe: { codes: ["600519"] },
    entry: {
      window: { start: "09:35", end: "14:55" },
      when: { all: [{ feature: "ret_30s", op: "gt", value: 0.5 }] },
      sizing_pct: 10,
    },
    exit: { time: "14:50" },
    limits: {
      max_entries_per_day: 1,
      max_entries_per_code_per_day: 1,
      max_orders_per_day: 2,
    },
    binding: { budget_id: 1, playbook_key: "your_playbook", playbook_version: 1 },
  },
  null,
  2,
);

interface CreateState {
  account_id: string;
  name: string;
  rule_key: string;
  specText: string;
}

const EMPTY_CREATE: CreateState = {
  account_id: "",
  name: "",
  rule_key: "",
  specText: "",
};

export function StrategyRulesPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [accountFilter, setAccountFilter] = useState("all");
  const [statusFilter, setStatusFilter] = useState("all");
  const [offset, setOffset] = useState(0);
  const [createOpen, setCreateOpen] = useState(false);
  const [createForm, setCreateForm] = useState<CreateState>(EMPTY_CREATE);
  const [createError, setCreateError] = useState<string | null>(null);
  const [switchTarget, setSwitchTarget] = useState<AccountSwitch | null>(null);
  const [switchReason, setSwitchReason] = useState("");
  const [switchError, setSwitchError] = useState<string | null>(null);

  const accountsQuery = useMyAccounts(true);
  const accounts = accountsQuery.data?.items ?? [];
  const accountNameById = useMemo(() => {
    const map = new Map<string, string>();
    for (const acc of accounts) map.set(acc.account_id, acc.name || acc.account_id.slice(0, 8));
    return map;
  }, [accounts]);

  const healthQuery = useQuery({
    queryKey: ["strategy", "rules", "health"],
    queryFn: getStrategyHealth,
    retry: false,
    refetchInterval: 15_000,
  });
  const switchesQuery = useQuery({
    queryKey: ["strategy", "rules", "account-switches"],
    queryFn: listStrategyAccountSwitches,
    retry: false,
    refetchInterval: 15_000,
  });
  const listQuery = useQuery({
    queryKey: [...RULES_KEY, "list", accountFilter, statusFilter, offset],
    queryFn: () =>
      listStrategyRules({
        account_id: accountFilter === "all" ? undefined : accountFilter,
        status: statusFilter === "all" ? undefined : statusFilter,
        limit: PAGE_SIZE,
        offset,
      }),
    retry: false,
    refetchInterval: 15_000,
  });

  const createMutation = useMutation({
    mutationFn: createStrategyRule,
    onSuccess: (result) => {
      void queryClient.invalidateQueries({ queryKey: RULES_KEY });
      const ruleId = result.fact?.rule.id;
      setCreateOpen(false);
      setCreateForm(EMPTY_CREATE);
      setCreateError(null);
      if (ruleId != null) navigate(`/me/strategy-rules/${ruleId}`);
    },
    onError: (error) => setCreateError(strategyRuleErrorMessage(error)),
  });

  const switchMutation = useMutation({
    mutationFn: (vars: { accountId: string; enabled: boolean; reason?: string }) =>
      setStrategyAccountSwitch(vars.accountId, {
        enabled: vars.enabled,
        reason: vars.reason,
      }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["strategy", "rules"] });
      setSwitchTarget(null);
      setSwitchReason("");
      setSwitchError(null);
    },
    onError: (error) => setSwitchError(strategyRuleErrorMessage(error)),
  });

  const health = healthQuery.data?.fact ?? null;
  const switches = switchesQuery.data?.fact?.items ?? [];
  const rows = listQuery.data?.fact?.items ?? [];
  const total = listQuery.data?.fact?.total ?? rows.length;
  const listError = listQuery.error;
  const gapMessage = listQuery.data?.fact === null ? listQuery.data.gap : null;

  function submitCreate() {
    setCreateError(null);
    const name = createForm.name.trim();
    if (!name) {
      setCreateError("请填写规则名称");
      return;
    }
    if (!createForm.account_id) {
      setCreateError("请选择绑定账户");
      return;
    }
    let spec: Record<string, unknown> | undefined;
    const raw = createForm.specText.trim();
    if (raw) {
      try {
        const parsed: unknown = JSON.parse(raw);
        if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
          setCreateError("spec 必须是 JSON 对象");
          return;
        }
        spec = parsed as Record<string, unknown>;
      } catch (err) {
        setCreateError(`spec 不是合法 JSON：${err instanceof Error ? err.message : "解析失败"}`);
        return;
      }
    }
    const ruleKey = createForm.rule_key.trim();
    createMutation.mutate({
      account_id: createForm.account_id,
      name,
      ...(ruleKey ? { rule_key: ruleKey } : {}),
      ...(spec ? { spec } : {}),
    });
  }

  function requestToggleSwitch(item: AccountSwitch, next: boolean) {
    setSwitchError(null);
    setSwitchReason("");
    if (next) {
      // 开启（拦截）需要二次确认；关闭（放行）直接提交，原因留空。
      setSwitchTarget(item);
      return;
    }
    switchMutation.mutate({ accountId: item.account_id, enabled: false });
  }

  return (
    <div className="space-y-4" data-slot="strategy-rules-page">
      <PageHeader
        back={{ to: "/me", label: "返回我的" }}
        title="策略规则"
        actions={
          <Button
            type="button"
            size="sm"
            onClick={() => {
              setCreateError(null);
              setCreateOpen(true);
            }}
          >
            <Plus />
            新建规则
          </Button>
        }
      />

      <HealthStrip
        health={health}
        isLoading={healthQuery.isLoading}
        error={healthQuery.error}
        gap={healthQuery.data?.fact === null ? healthQuery.data.gap : null}
        onRetry={() => void healthQuery.refetch()}
      />

      <Card>
        <CardHeaderRow>
          <CardTitle as="h2" className="text-sm">
            账户策略开关
            <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
              {switches.filter((s) => s.enabled).length}/{switches.length}
            </span>
          </CardTitle>
        </CardHeaderRow>
        <CardContent className="space-y-2">
          {switchesQuery.isLoading ? (
            <Skeleton className="h-12 w-full" />
          ) : switchesQuery.isError ? (
            <ErrorState
              inline
              message={strategyRuleErrorMessage(switchesQuery.error)}
              onRetry={() => void switchesQuery.refetch()}
            />
          ) : switches.length === 0 ? (
            <EmptyState inline message={switchesQuery.data?.gap ?? "还没有账户开关"} />
          ) : (
            <div className="grid gap-2 sm:grid-cols-2">
              {switches.map((item) => (
                <div
                  key={item.account_id}
                  className="flex items-center justify-between gap-2 rounded-md border px-3 py-2"
                >
                  <div className="min-w-0">
                    <div className="truncate text-sm font-medium">
                      {item.account_name ||
                        accountNameById.get(item.account_id) ||
                        item.account_id.slice(0, 8)}
                    </div>
                    <div className="truncate text-xs text-muted-foreground">
                      {item.enabled
                        ? `已开启拦截${item.reason ? `：${item.reason}` : ""}`
                        : "未开启"}
                    </div>
                  </div>
                  <Switch
                    checked={item.enabled}
                    disabled={switchMutation.isPending}
                    aria-label={`账户 ${item.account_name || item.account_id.slice(0, 8)} 策略开关`}
                    onCheckedChange={(next) => requestToggleSwitch(item, next)}
                  />
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      <Card>
        <CardHeaderRow>
          <CardTitle as="h2" className="text-sm">
            规则
            <span className="ml-1.5 text-xs font-normal text-muted-foreground tabular-nums">
              {total}
            </span>
          </CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            <Select
              className="h-8 w-36"
              aria-label="按账户筛选"
              value={accountFilter}
              onChange={(event) => {
                setAccountFilter(event.target.value);
                setOffset(0);
              }}
            >
              <option value="all">全部账户</option>
              {accounts.map((acc) => (
                <option key={acc.account_id} value={acc.account_id}>
                  {acc.name || acc.account_id.slice(0, 8)}
                </option>
              ))}
            </Select>
            <Select
              className="h-8 w-32"
              aria-label="按状态筛选"
              value={statusFilter}
              onChange={(event) => {
                setStatusFilter(event.target.value);
                setOffset(0);
              }}
            >
              {STATUS_FILTERS.map((item) => (
                <option key={item.value} value={item.value}>
                  {item.label}
                </option>
              ))}
            </Select>
          </div>
        </CardHeaderRow>
        <CardContent className="p-0">
          {listQuery.isLoading ? (
            <div className="p-4">
              <TableSkeleton rows={4} />
            </div>
          ) : listError && rows.length === 0 ? (
            <div className="p-4">
              <ErrorState
                message={strategyRuleErrorMessage(listError)}
                onRetry={() => void listQuery.refetch()}
              />
            </div>
          ) : rows.length === 0 ? (
            <div className="p-4">
              <EmptyState
                message={gapMessage ?? "还没有策略规则"}
                action={
                  <Button type="button" size="sm" variant="outline" onClick={() => setCreateOpen(true)}>
                    新建规则
                  </Button>
                }
                actionLabel="新建规则"
              />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <Table>
                <TableHeader>
                  <TableRow>
                    <TableHead>规则</TableHead>
                    <TableHead>状态</TableHead>
                    <TableHead>版本</TableHead>
                    <TableHead>绑定</TableHead>
                    <TableHead>自动停用</TableHead>
                    <TableHead>更新</TableHead>
                    <TableHead className="text-right">操作</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {rows.map((item: StrategyRuleListItem) => (
                    <TableRow key={item.id}>
                      <TableCell>
                        <div className="font-medium">{item.name}</div>
                        <div className="font-mono text-xs text-muted-foreground">
                          {item.rule_key}
                        </div>
                      </TableCell>
                      <TableCell>
                        <RuleBadge status={item.status} />
                      </TableCell>
                      <TableCell className="tabular-nums">v{item.current_version}</TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        <div>
                          {accountNameById.get(item.account_id) ??
                            item.account_id.slice(0, 8)}
                        </div>
                        <div>
                          {[
                            item.trial_budget_id != null
                              ? `预算 #${item.trial_budget_id}`
                              : null,
                            item.playbook_key
                              ? `${item.playbook_key}${item.playbook_version != null ? ` v${item.playbook_version}` : ""}`
                              : null,
                          ]
                            .filter(Boolean)
                            .join(" · ") || "—"}
                        </div>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {item.auto_stop_reason
                          ? autoStopReasonLabel(item.auto_stop_reason)
                          : "—"}
                      </TableCell>
                      <TableCell className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
                        {formatTradeTime(item.updated_at)}
                      </TableCell>
                      <TableCell className="text-right">
                        <Button asChild size="sm" variant="outline">
                          <Link to={`/me/strategy-rules/${item.id}`}>详情</Link>
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </div>
          )}
          {rows.length > 0 && (offset > 0 || offset + rows.length < total) ? (
            <div className="flex items-center justify-between gap-2 border-t px-4 py-2">
              <span className="text-xs text-muted-foreground tabular-nums">
                {offset + 1}–{offset + rows.length} / {total}
              </span>
              <div className="flex gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={offset === 0 || listQuery.isFetching}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  上一页
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={offset + rows.length >= total || listQuery.isFetching}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  下一页
                </Button>
              </div>
            </div>
          ) : null}
        </CardContent>
      </Card>

      <Dialog
        open={createOpen}
        onOpenChange={(open) => {
          if (!createMutation.isPending) setCreateOpen(open);
        }}
      >
        <DialogContent className="max-h-[88vh] overflow-y-auto sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>新建策略规则</DialogTitle>
            <DialogDescription>创建后为 v1 草稿，可再编辑 spec 与校验。</DialogDescription>
          </DialogHeader>
          <form
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              submitCreate();
            }}
          >
            <div className="space-y-1">
              <Label htmlFor="rule-create-name">名称</Label>
              <Input
                id="rule-create-name"
                value={createForm.name}
                maxLength={80}
                placeholder="例如：回撤 30 秒动量"
                onChange={(event) =>
                  setCreateForm({ ...createForm, name: event.target.value })
                }
              />
            </div>
            <div className="space-y-1">
              <Label htmlFor="rule-create-account">绑定账户</Label>
              <Select
                id="rule-create-account"
                value={createForm.account_id}
                onChange={(event) =>
                  setCreateForm({ ...createForm, account_id: event.target.value })
                }
              >
                <option value="">选择账户</option>
                {accounts.map((acc) => (
                  <option key={acc.account_id} value={acc.account_id}>
                    {acc.name || acc.account_id.slice(0, 8)}
                  </option>
                ))}
              </Select>
            </div>
            <div className="space-y-1">
              <Label htmlFor="rule-create-key">rule_key（可选）</Label>
              <Input
                id="rule-create-key"
                value={createForm.rule_key}
                maxLength={40}
                placeholder="留空自动生成；小写字母数字 - _"
                onChange={(event) =>
                  setCreateForm({ ...createForm, rule_key: event.target.value })
                }
              />
            </div>
            <div className="space-y-1">
              <div className="flex items-center justify-between">
                <Label htmlFor="rule-create-spec">初始 spec JSON（可选）</Label>
                <Button
                  type="button"
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    setCreateForm({ ...createForm, specText: SPEC_TEMPLATE })
                  }
                >
                  载入模板
                </Button>
              </div>
              <Textarea
                id="rule-create-spec"
                className="min-h-40 font-mono text-xs"
                value={createForm.specText}
                placeholder="留空则创建空草稿，稍后在详情页填写"
                onChange={(event) =>
                  setCreateForm({ ...createForm, specText: event.target.value })
                }
              />
            </div>
            {createError ? (
              <p role="alert" className="text-sm text-destructive">
                {createError}
              </p>
            ) : null}
            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                disabled={createMutation.isPending}
                onClick={() => setCreateOpen(false)}
              >
                取消
              </Button>
              <Button type="submit" disabled={createMutation.isPending}>
                {createMutation.isPending ? "创建中…" : "创建"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      <Dialog
        open={switchTarget !== null}
        onOpenChange={(open) => {
          if (!switchMutation.isPending && !open) {
            setSwitchTarget(null);
            setSwitchError(null);
          }
        }}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle>开启账户策略开关</DialogTitle>
            <DialogDescription>
              开启后该账户所有策略规则停止发新单，并撤销未成交的策略买单。
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-1">
            <Label htmlFor="switch-reason">原因（可选）</Label>
            <Textarea
              id="switch-reason"
              value={switchReason}
              maxLength={500}
              onChange={(event) => setSwitchReason(event.target.value)}
            />
          </div>
          {switchError ? (
            <p role="alert" className="text-sm text-destructive">
              {switchError}
            </p>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={switchMutation.isPending}
              onClick={() => setSwitchTarget(null)}
            >
              取消
            </Button>
            <Button
              type="button"
              variant="destructive"
              disabled={switchMutation.isPending}
              onClick={() => {
                if (!switchTarget) return;
                switchMutation.mutate({
                  accountId: switchTarget.account_id,
                  enabled: true,
                  reason: switchReason.trim() || undefined,
                });
              }}
            >
              {switchMutation.isPending ? "提交中…" : "确认开启"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function HealthStrip({
  health,
  isLoading,
  error,
  gap,
  onRetry,
}: {
  health: import("@/lib/strategy-rule-types").StrategyHealthFact | null;
  isLoading: boolean;
  error: unknown;
  gap: string | null;
  onRetry: () => void;
}) {
  if (isLoading) return <Skeleton className="h-20 w-full" />;
  if (error && !health) {
    return (
      <Card>
        <CardContent className="p-4">
          <ErrorState inline message={strategyRuleErrorMessage(error)} onRetry={onRetry} />
        </CardContent>
      </Card>
    );
  }
  if (!health) {
    return (
      <Card>
        <CardContent className="p-4">
          <EmptyState inline message={gap ?? "策略执行状态暂不可用"} />
        </CardContent>
      </Card>
    );
  }
  const items: { label: string; value: string; warn?: boolean }[] = [
    { label: "执行功能", value: health.enabled ? "开" : "关", warn: !health.enabled },
    { label: "行情流", value: health.ring_available ? "可用" : "不可用", warn: !health.ring_available },
    { label: "Kill Switch", value: health.kill_switch ? "已熔断" : "正常", warn: health.kill_switch },
    { label: "账户开关", value: `${health.account_switches_on} 个开启`, warn: health.account_switches_on > 0 },
    { label: "运行中版本", value: String(health.active_versions) },
    { label: "影子版本", value: String(health.shadow_versions) },
    { label: "24h 自动停用", value: String(health.auto_stopped_24h), warn: health.auto_stopped_24h > 0 },
    { label: "过期门槛", value: String(health.expired_gates), warn: health.expired_gates > 0 },
    { label: "孤儿持仓", value: String(health.orphan_positions), warn: health.orphan_positions > 0 },
  ];
  return (
    <Card>
      <CardContent className="space-y-2 p-4">
        <div className="grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 lg:grid-cols-5">
          {items.map((item) => (
            <div key={item.label} className="min-w-0">
              <div className="text-xs text-muted-foreground">{item.label}</div>
              <div
                className={`text-sm font-medium tabular-nums ${item.warn ? "text-destructive" : ""}`}
              >
                {item.value}
              </div>
            </div>
          ))}
        </div>
        {health.last_tick_at ? (
          <div className="text-xs text-muted-foreground tabular-nums">
            最近节拍 {formatTradeTime(health.last_tick_at)}
            {health.last_tick_ms != null ? ` · ${health.last_tick_ms} ms` : ""}
          </div>
        ) : null}
        {gap ? <div className="text-xs text-muted-foreground">{gap}</div> : null}
      </CardContent>
    </Card>
  );
}
