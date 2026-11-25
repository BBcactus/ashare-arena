import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Bot, Check, ChevronsUpDown, Link2, Power, RefreshCw, Search } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from "@/components/ui/command";
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Separator } from "@/components/ui/separator";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Tabs,
  TabsContent,
  TabsList,
  TabsTrigger,
} from "@/components/ui/tabs";
import { PromptTab } from "@/pages/admin/AdminPromptTab";
import {
  getAdminAgent,
  getAdminAgentCost,
  getAdminAgentMemory,
  listAdminAgentApiKeys,
  listAdminAgentAudit,
  listAdminAgentPage,
  listAdminAgentRuns,
  listAdminPlaybooks,
  listAdminRoles,
  revokeAdminAgentApiKey,
  updateAdminAgent,
  updateAdminAgentMandate,
  updateAdminAgentStatus,
  type AdminAgentBindingInput,
  type AdminAgentDetail,
  type AdminAgentMandateInput,
  type AdminAgentRow,
  type AdminAgentStatus,
} from "@/lib/admin-api";
import {
  changeClass,
  formatAmount,
  formatDate,
  formatRatioPct,
  formatSignedAmount,
} from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import {
  ACCESS_LEVEL_LABEL,
  AGENT_DELETED_LABEL,
  AGENT_STATUS_LABEL,
  LIVENESS_LABEL,
  PLAN_STATUS_LABEL,
  RUN_STATE_LABEL,
  WAKE_OUTCOME_LABEL,
  formatOrigin,
  labelOf,
  type AgentStatus,
  type Liveness,
} from "@/lib/labels";

// 颜色/形态是展示细节，留在页面；中文名统一在 @/lib/labels。
const LIVENESS_VARIANT: Record<Liveness, "default" | "secondary" | "outline"> = {
  online: "default",
  idle: "secondary",
  offline: "outline",
};

const LIFECYCLE_CLASS: Record<AgentStatus, string> = {
  active: "text-down",
  paused: "text-amber-600",
  disabled: "text-destructive",
};

function StatusBadge({ value }: { value: string }) {
  return (
    <Badge
      variant="outline"
      className={`font-normal ${LIFECYCLE_CLASS[value as AgentStatus] ?? ""}`}
      title={value}
    >
      {labelOf(AGENT_STATUS_LABEL, value)}
    </Badge>
  );
}

function LivenessBadge({ value }: { value: string }) {
  return (
    <Badge
      variant={LIVENESS_VARIANT[value as Liveness] ?? "outline"}
      className="font-normal"
      title={value}
    >
      {labelOf(LIVENESS_LABEL, value)}
    </Badge>
  );
}

function Field({ label, value }: { label: string; value: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-3 py-1">
      <span className="text-muted-foreground">{label}</span>
      <span className="tabular-nums text-right">{value}</span>
    </div>
  );
}

/** 角色 / 打法选项：列表页与详情抽屉都用同一份缓存，不按行发请求。 */
function useStrategyOptions() {
  const roles = useQuery({
    queryKey: ["strategy", "roles"],
    queryFn: listAdminRoles,
    staleTime: 60_000,
  });
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: listAdminPlaybooks,
    staleTime: 60_000,
  });
  const roleItems = roles.data?.fact?.items ?? [];
  const playbookItems = playbooks.data?.fact?.items ?? [];
  return {
    roleItems,
    playbookItems,
    roleByName: new Map(roleItems.map((role) => [role.name, role])),
    playbookName: new Map(
      playbookItems
        .filter((playbook): playbook is typeof playbook & { id: number } => playbook.id !== null)
        .map((playbook) => [playbook.id, playbook.name])
    ),
  };
}

interface PickerOption {
  value: string;
  label: string;
  /** 分组名（角色按 tags 分）；空串归到「其他」。 */
  group: string;
}

function OptionPicker({
  value,
  placeholder,
  searchPlaceholder,
  options,
  onSelect,
}: {
  value: string;
  placeholder: string;
  searchPlaceholder: string;
  options: PickerOption[];
  onSelect: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const groups = new Map<string, PickerOption[]>();
  for (const option of options) {
    const key = option.group || "其他";
    groups.set(key, [...(groups.get(key) ?? []), option]);
  }
  const selected = options.find((option) => option.value === value);
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button
          variant="outline"
          role="combobox"
          aria-expanded={open}
          className="w-full justify-between font-normal"
        >
          <span className="truncate">{selected?.label ?? placeholder}</span>
          <ChevronsUpDown className="ml-2 size-4 shrink-0 opacity-50" />
        </Button>
      </PopoverTrigger>
      <PopoverContent
        className="w-[--radix-popover-trigger-width] p-0"
        align="start"
      >
        <Command>
          <CommandInput placeholder={searchPlaceholder} />
          <CommandList>
            <CommandEmpty>没有匹配项</CommandEmpty>
            {Array.from(groups).map(([group, items]) => (
              <CommandGroup key={group} heading={group}>
                {items.map((option) => (
                  <CommandItem
                    key={option.value}
                    value={`${option.label} ${option.value}`}
                    onSelect={() => {
                      onSelect(option.value);
                      setOpen(false);
                    }}
                  >
                    <Check
                      className={`mr-2 size-4 ${
                        option.value === value ? "opacity-100" : "opacity-0"
                      }`}
                    />
                    <span className="truncate">{option.label}</span>
                  </CommandItem>
                ))}
              </CommandGroup>
            ))}
          </CommandList>
        </Command>
      </PopoverContent>
    </Popover>
  );
}

const PERSONA_LIMIT = 80;

function BindingDialog({
  agent,
  onClose,
}: {
  agent: AdminAgentRow | null;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const { roleItems, playbookItems, roleByName } = useStrategyOptions();
  const [role, setRole] = useState(agent?.role ?? "");
  const [playbookId, setPlaybookId] = useState(
    agent?.playbook_id != null ? String(agent.playbook_id) : ""
  );

  const save = useMutation({
    mutationFn: (input: AdminAgentBindingInput) =>
      updateAdminAgent(agent?.id as number, input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin", "agents"] });
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
      onClose();
    },
  });

  const roleOptions: PickerOption[] = roleItems.map((item) => ({
    value: item.name,
    label: item.name,
    group: item.tags[0] ?? "",
  }));
  const playbookOptions: PickerOption[] = playbookItems
    .filter((item): item is typeof item & { id: number } => item.id !== null)
    .map((item) => ({
      value: String(item.id),
      label: `${item.key} — ${item.name}`,
      group: "",
    }));

  const persona = roleByName.get(role)?.brief?.persona?.trim() ?? "";

  const submit = () => {
    const input: AdminAgentBindingInput = {};
    if (role && role !== agent?.role) input.role = role;
    const current = agent?.playbook_id != null ? String(agent.playbook_id) : "";
    if (playbookId !== current) {
      input.playbook_id = playbookId ? Number(playbookId) : null;
    }
    if (!Object.keys(input).length) {
      onClose();
      return;
    }
    save.mutate(input);
  };

  return (
    <Dialog
      open={agent !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>绑定 · {agent?.name}</DialogTitle>
        </DialogHeader>
        <div className="space-y-4">
          <div className="space-y-1.5">
            <div className="text-sm text-muted-foreground">角色</div>
            <OptionPicker
              value={role}
              placeholder="选择角色"
              searchPlaceholder="搜索角色"
              options={roleOptions}
              onSelect={setRole}
            />
            {persona ? (
              <p className="line-clamp-2 text-xs text-muted-foreground">
                {persona.slice(0, PERSONA_LIMIT)}
                {persona.length > PERSONA_LIMIT ? "…" : ""}
              </p>
            ) : null}
          </div>
          <div className="space-y-1.5">
            <div className="text-sm text-muted-foreground">打法</div>
            <OptionPicker
              value={playbookId}
              placeholder="不绑定"
              searchPlaceholder="搜索打法"
              options={playbookOptions}
              onSelect={setPlaybookId}
            />
            {playbookId ? (
              <Button
                variant="ghost"
                size="sm"
                className="h-7 px-2 text-xs"
                onClick={() => setPlaybookId("")}
              >
                不绑定
              </Button>
            ) : null}
          </div>
        </div>
        {save.isError ? (
          <p className="text-sm text-destructive">{(save.error as Error).message}</p>
        ) : null}
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button onClick={submit} disabled={save.isPending}>
            保存
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function StatusMenu({
  agent,
  onStatus,
  onDisable,
}: {
  agent: AdminAgentRow;
  onStatus: (agent: AdminAgentRow, status: AdminAgentStatus) => void;
  onDisable: (agent: AdminAgentRow) => void;
}) {
  const terminal = agent.status === "disabled";
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          size="icon"
          aria-label="状态"
          title={terminal ? "已停用（终态）" : "暂停 / 恢复 / 停用"}
          disabled={terminal}
          onClick={(event) => event.stopPropagation()}
        >
          <Power className="size-4" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        {agent.status === "paused" ? (
          <DropdownMenuItem onSelect={() => onStatus(agent, "active")}>
            恢复
          </DropdownMenuItem>
        ) : (
          <DropdownMenuItem
            disabled={agent.status !== "active"}
            onSelect={() => onStatus(agent, "paused")}
          >
            暂停
          </DropdownMenuItem>
        )}
        <DropdownMenuItem
          className="text-destructive"
          onSelect={() => onDisable(agent)}
        >
          停用
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function AgentTable({
  items,
  playbookName,
  onSelect,
  onBind,
  onStatus,
  onDisable,
}: {
  items: AdminAgentRow[];
  playbookName: Map<number, string>;
  onSelect: (agentId: number) => void;
  onBind: (agent: AdminAgentRow) => void;
  onStatus: (agent: AdminAgentRow, status: AdminAgentStatus) => void;
  onDisable: (agent: AdminAgentRow) => void;
}) {
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>Agent</TableHead>
          <TableHead>角色</TableHead>
          <TableHead>打法</TableHead>
          <TableHead>归属</TableHead>
          <TableHead>存活</TableHead>
          <TableHead>自动档</TableHead>
          <TableHead className="text-right">总资产</TableHead>
          <TableHead className="text-right">今日盈亏</TableHead>
          <TableHead>最后唤醒</TableHead>
          <TableHead className="text-right">待处理</TableHead>
          <TableHead>在赛</TableHead>
          <TableHead className="text-right">操作</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {items.map((agent) => (
          <TableRow
            key={agent.id}
            className="cursor-pointer"
            onClick={() => onSelect(agent.id)}
          >
            <TableCell>
              <div className="flex items-center gap-2">
                <Bot className="size-4 text-muted-foreground" />
                <span className="font-medium">{agent.name}</span>
                <span className="text-xs text-muted-foreground">#{agent.id}</span>
              </div>
            </TableCell>
            <TableCell className="whitespace-nowrap text-sm">
              {agent.role || "—"}
            </TableCell>
            <TableCell className="whitespace-nowrap text-sm text-muted-foreground">
              {agent.playbook_id != null
                ? playbookName.get(agent.playbook_id) ?? `#${agent.playbook_id}`
                : "—"}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.owner_username ?? "平台"}
            </TableCell>
            <TableCell>
              <div className="flex items-center gap-1">
                <LivenessBadge value={agent.liveness} />
                {agent.status !== "active" ? (
                  <StatusBadge value={agent.status} />
                ) : null}
                {agent.deleted_at ? (
                  <Badge
                    variant="outline"
                    className="text-xs font-normal text-muted-foreground line-through"
                    title={`删除于 ${formatDate(agent.deleted_at)}`}
                  >
                    {AGENT_DELETED_LABEL}
                  </Badge>
                ) : null}
              </div>
            </TableCell>
            <TableCell className="text-muted-foreground">{agent.auto_level}</TableCell>
            <TableCell className="text-right tabular-nums">
              {agent.account ? formatAmount(agent.account.equity) : "—"}
              {agent.account && agent.account.unpriced > 0 ? (
                <span className="ml-1 text-xs text-muted-foreground">
                  {agent.account.unpriced} 只缺价
                </span>
              ) : null}
            </TableCell>
            <TableCell
              className={`text-right tabular-nums ${
                agent.account?.day_pnl != null ? changeClass(agent.account.day_pnl) : ""
              }`}
            >
              {agent.account?.day_pnl != null
                ? formatSignedAmount(agent.account.day_pnl)
                : "—"}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.last_wake_at ? formatBeijingTime(agent.last_wake_at) : "从未"}
            </TableCell>
            <TableCell className="text-right tabular-nums">
              {agent.pending_events}
              {agent.dead_events > 0 ? (
                <span className="ml-1 text-xs text-down">{agent.dead_events} 死信</span>
              ) : null}
            </TableCell>
            <TableCell className="text-muted-foreground">
              {agent.contest ? agent.contest.name : "—"}
            </TableCell>
            <TableCell className="text-right">
              <div className="flex items-center justify-end">
                <Button
                  variant="ghost"
                  size="icon"
                  aria-label="绑定角色与打法"
                  title="绑定角色与打法"
                  onClick={(event) => {
                    event.stopPropagation();
                    onBind(agent);
                  }}
                >
                  <Link2 className="size-4" />
                </Button>
                <StatusMenu agent={agent} onStatus={onStatus} onDisable={onDisable} />
              </div>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function OverviewTab({
  detail,
  playbookName,
}: {
  detail: AdminAgentDetail;
  playbookName: Map<number, string>;
}) {
  return (
    <div className="space-y-4 text-sm">
      <div className="grid grid-cols-2 gap-x-6">
        <div>
          <Field label="归属" value={detail.owner_username ?? "平台"} />
          <Field label="角色" value={detail.role || "—"} />
          <Field
            label="打法"
            value={
              detail.playbook_id != null
                ? playbookName.get(detail.playbook_id) ?? `#${detail.playbook_id}`
                : "—"
            }
          />
          <Field label="执行端" value={detail.engine ?? "未绑定"} />
          <Field label="自动档" value={detail.auto_level} />
          <Field label="生命周期" value={<StatusBadge value={detail.status} />} />
          <Field label="在赛" value={detail.contest?.name ?? "—"} />
        </div>
        <div>
          <Field
            label="总资产"
            value={detail.account ? formatAmount(detail.account.equity) : "—"}
          />
          <Field
            label="可用现金"
            value={detail.account ? formatAmount(detail.account.cash) : "—"}
          />
          <Field
            label="持仓市值"
            value={detail.account ? formatAmount(detail.account.market_value) : "—"}
          />
          <Field
            label="今日盈亏"
            value={
              detail.account?.day_pnl != null ? (
                <span className={changeClass(detail.account.day_pnl)}>
                  {formatSignedAmount(detail.account.day_pnl)}
                </span>
              ) : (
                "—"
              )
            }
          />
        </div>
      </div>
      <Separator />
      <div>
        <div className="mb-2 font-medium">授权（mandate）</div>
        <div className="grid grid-cols-2 gap-x-6">
          <Field label="单票上限" value={formatRatioPct(detail.mandate.max_position_pct)} />
          <Field label="总仓上限" value={formatRatioPct(detail.mandate.max_gross_pct)} />
          <Field label="单日亏损线" value={formatRatioPct(detail.mandate.max_daily_loss_pct)} />
          <Field label="单日笔数" value={detail.mandate.max_trades_per_day} />
        </div>
      </div>
      <Separator />
      <div>
        <div className="mb-2 font-medium">唤醒订阅</div>
        <div className="flex flex-wrap gap-1">
          {detail.wake_policy.on.length ? (
            detail.wake_policy.on.map((event) => (
              <Badge key={event} variant="secondary" className="font-normal">
                {event}
              </Badge>
            ))
          ) : (
            <span className="text-muted-foreground">未配置</span>
          )}
        </div>
        <div className="mt-2 text-xs text-muted-foreground">
          优先级 {detail.wake_policy.priority ?? "—"} · 预算{" "}
          {Object.keys(detail.wake_policy.budget).length
            ? JSON.stringify(detail.wake_policy.budget)
            : "—"}
        </div>
      </div>
    </div>
  );
}

function RunsTab({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const runs = useQuery({
    queryKey: ["admin", "agent", agentId, "runs", page],
    queryFn: () => listAdminAgentRuns(agentId, page, 20),
  });
  if (runs.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = runs.data?.items ?? [];
  if (!items.length) return <p className="text-sm text-muted-foreground">还没有唤醒记录。</p>;
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>开始</TableHead>
            <TableHead>状态</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>来源</TableHead>
            <TableHead>授权</TableHead>
            <TableHead className="text-right">耗词</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((run) => (
            <TableRow key={run.id}>
              <TableCell className="text-muted-foreground">
                {formatBeijingTime(run.started_at)}
              </TableCell>
              <TableCell title={run.state}>{labelOf(RUN_STATE_LABEL, run.state)}</TableCell>
              <TableCell title={run.outcome ?? undefined}>
                {run.outcome ? labelOf(WAKE_OUTCOME_LABEL, run.outcome) : "—"}
              </TableCell>
              <TableCell className="text-muted-foreground" title={run.origin}>
                {formatOrigin(run.origin)}
              </TableCell>
              <TableCell>
                <Badge
                  variant={run.access === "full" ? "default" : "secondary"}
                  className="font-normal"
                  title={run.access}
                >
                  {labelOf(ACCESS_LEVEL_LABEL, run.access)}
                </Badge>
              </TableCell>
              <TableCell className="text-right tabular-nums">{run.token_used}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Pagination pagination={runs.data?.pagination} onChange={setPage} />
    </div>
  );
}

/** token 数按中文量级缩写：100M 的额度写成 1.0亿 才看得懂。 */
function formatTokens(value: number): string {
  if (value >= 1e8) return `${(value / 1e8).toFixed(2)}亿`;
  if (value >= 1e4) return `${(value / 1e4).toFixed(1)}万`;
  return value.toLocaleString("zh-CN");
}

function CostTab({ agentId }: { agentId: number }) {
  const cost = useQuery({
    queryKey: ["admin", "agent", agentId, "cost"],
    queryFn: () => getAdminAgentCost(agentId),
  });
  if (cost.isLoading) return <Skeleton className="h-40 w-full" />;
  const data = cost.data;
  if (!data) return null;
  const { today, limits, remaining } = data;
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 text-sm">
        <div>
          <div className="text-muted-foreground">今日合计</div>
          <div className="text-lg tabular-nums">{formatTokens(today.total_tokens)}</div>
        </div>
        <div>
          <div className="text-muted-foreground">今日剩余</div>
          <div className="text-lg tabular-nums">{formatTokens(remaining.agent_day)}</div>
        </div>
        <div>
          <div className="text-muted-foreground">实测</div>
          <div className="tabular-nums">
            {formatTokens(today.measured_tokens)}
            <span className="text-muted-foreground"> / {today.measured_runs} 次</span>
          </div>
        </div>
        <div>
          <div className="text-muted-foreground">未计量估算</div>
          <div className="tabular-nums">
            {formatTokens(today.unmeasured_tokens)}
            <span className="text-muted-foreground"> / {today.unmeasured_runs} 次</span>
          </div>
        </div>
      </div>
      {today.unmeasured_runs ? (
        <p className="text-xs text-muted-foreground">
          未计量 = CLI 没报 usage，按每次 {formatTokens(limits.unmeasured_run_tokens)} 估算入账
        </p>
      ) : null}
      <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-muted-foreground">
        <span>
          单日上限 {formatTokens(limits.max_agent_tokens_per_day)}
          {limits.agent_day_source === "policy" ? "（本 agent 自定）" : ""}
        </span>
        <span>单次上限 {formatTokens(limits.max_run_tokens)}</span>
        <span>单房间日上限 {formatTokens(limits.max_room_tokens_per_day)}</span>
        <span>今日被拦 {today.skipped_wakes} 次</span>
      </div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>日期</TableHead>
            <TableHead className="text-right">运行</TableHead>
            <TableHead className="text-right">未计量</TableHead>
            <TableHead className="text-right">合计</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {data.days.map((day) => (
            <TableRow key={day.date}>
              <TableCell className="text-muted-foreground">{day.date}</TableCell>
              <TableCell className="text-right tabular-nums">{day.runs}</TableCell>
              <TableCell className="text-right tabular-nums">
                {day.runs - day.measured_runs}
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {formatTokens(day.total_tokens)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

function MemoryTab({ agentId }: { agentId: number }) {
  const memory = useQuery({
    queryKey: ["admin", "agent", agentId, "memory"],
    queryFn: () => getAdminAgentMemory(agentId),
  });
  if (memory.isLoading) return <Skeleton className="h-40 w-full" />;
  const data = memory.data;
  if (!data) return null;
  return (
    <div className="space-y-4 text-sm">
      <div>
        <div className="mb-1 font-medium">立场</div>
        <p className="whitespace-pre-wrap text-muted-foreground">
          {data.desk.thesis || "还没有写下立场。"}
        </p>
      </div>
      {data.agenda.length ? (
        <div>
          <div className="mb-1 font-medium">待回答</div>
          <ul className="space-y-1">
            {data.agenda.map((item) => (
              <li key={item.id} className="flex items-baseline justify-between gap-3">
                <span>{item.question}</span>
                <span className="shrink-0 text-xs text-muted-foreground">
                  {formatBeijingTime(item.due_at)}
                </span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
      <div>
        <div className="mb-1 font-medium">最近判断</div>
        {data.notes.length ? (
          <ul className="space-y-2">
            {data.notes.map((note) => (
              <li key={note.id} className="rounded-md border p-2">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="font-medium">
                    {note.subject} · {note.claim}
                  </span>
                  <span className="shrink-0 text-xs text-muted-foreground">
                    信心 {formatRatioPct(note.confidence)}
                  </span>
                </div>
                <p className="mt-1 text-xs text-muted-foreground">{note.evidence}</p>
                <div className="mt-1 text-xs text-muted-foreground">
                  {formatBeijingTime(note.created_at)}
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p className="text-muted-foreground">还没有笔记。</p>
        )}
      </div>
      {data.plans.length ? (
        <div>
          <div className="mb-1 font-medium">未结束的计划</div>
          <ul className="space-y-2">
            {data.plans.map((plan) => (
              <li key={plan.plan_id} className="rounded-md border p-2">
                <div className="flex items-baseline justify-between gap-2">
                  <span>{plan.thesis}</span>
                  <Badge variant="outline" className="font-normal" title={plan.status}>
                    {labelOf(PLAN_STATUS_LABEL, plan.status)}
                  </Badge>
                </div>
                <div className="mt-1 text-xs text-muted-foreground">
                  {plan.plan_id} · 到期 {formatBeijingTime(plan.expiry)}
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

function AuditTab({ agentId }: { agentId: number }) {
  const [page, setPage] = useState(1);
  const audit = useQuery({
    queryKey: ["admin", "agent", agentId, "audit", page],
    queryFn: () => listAdminAgentAudit(agentId, page, 20),
  });
  if (audit.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = audit.data?.items ?? [];
  if (!items.length) return <p className="text-sm text-muted-foreground">还没有审计记录。</p>;
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>时间</TableHead>
            <TableHead>动作</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>trace</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((row) => (
            <TableRow key={row.id}>
              <TableCell className="text-muted-foreground">
                {formatBeijingTime(row.created_at)}
              </TableCell>
              <TableCell>{row.action}</TableCell>
              <TableCell>{row.result}</TableCell>
              <TableCell className="text-xs text-muted-foreground">
                {row.trace_id?.slice(0, 12) ?? "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      <Pagination pagination={audit.data?.pagination} onChange={setPage} />
    </div>
  );
}

/** 比例（0.2）→ 百分数输入值（"20"），提交时再除回去。 */
function ratioToPercent(ratio: number) {
  return String(Number((ratio * 100).toFixed(2)));
}

function PercentField({
  id,
  label,
  value,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <div className="relative">
        <Input
          id={id}
          type="number"
          min={0}
          max={100}
          step="0.01"
          required
          className="pr-8 tabular-nums"
          value={value}
          onChange={(event) => onChange(event.target.value)}
        />
        <span className="pointer-events-none absolute right-2 top-1/2 -translate-y-1/2 text-xs text-muted-foreground">
          %
        </span>
      </div>
    </div>
  );
}

function MandateTab({ detail }: { detail: AdminAgentDetail }) {
  const queryClient = useQueryClient();
  const [position, setPosition] = useState(
    ratioToPercent(detail.mandate.max_position_pct)
  );
  const [gross, setGross] = useState(ratioToPercent(detail.mandate.max_gross_pct));
  const [dailyLoss, setDailyLoss] = useState(
    ratioToPercent(detail.mandate.max_daily_loss_pct)
  );
  const [trades, setTrades] = useState(String(detail.mandate.max_trades_per_day));

  const save = useMutation({
    mutationFn: () => {
      const input: AdminAgentMandateInput = {
        max_position_pct: Number(position) / 100,
        max_gross_pct: Number(gross) / 100,
        max_daily_loss_pct: Number(dailyLoss) / 100,
        max_trades_per_day: Number(trades),
      };
      return updateAdminAgentMandate(detail.id, input);
    },
    onSuccess: (data) => {
      setPosition(ratioToPercent(data.max_position_pct));
      setGross(ratioToPercent(data.max_gross_pct));
      setDailyLoss(ratioToPercent(data.max_daily_loss_pct));
      setTrades(String(data.max_trades_per_day));
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
    },
  });

  return (
    <form
      className="space-y-4"
      onSubmit={(event) => {
        event.preventDefault();
        save.mutate();
      }}
    >
      <div className="grid grid-cols-2 gap-3">
        <PercentField
          id="mandate-position"
          label="单票上限"
          value={position}
          onChange={setPosition}
        />
        <PercentField
          id="mandate-gross"
          label="总仓上限"
          value={gross}
          onChange={setGross}
        />
        <PercentField
          id="mandate-daily-loss"
          label="单日亏损线"
          value={dailyLoss}
          onChange={setDailyLoss}
        />
        <div className="space-y-1.5">
          <Label htmlFor="mandate-trades">单日笔数</Label>
          <Input
            id="mandate-trades"
            type="number"
            min={0}
            step={1}
            required
            className="tabular-nums"
            value={trades}
            onChange={(event) => setTrades(event.target.value)}
          />
        </div>
      </div>
      {save.isError ? (
        <p className="text-sm text-destructive">{(save.error as Error).message}</p>
      ) : null}
      <Button type="submit" size="sm" disabled={save.isPending}>
        保存
      </Button>
    </form>
  );
}

function ApiKeysTab({ agentId }: { agentId: number }) {
  const queryClient = useQueryClient();
  const keys = useQuery({
    queryKey: ["admin", "agent", agentId, "apikeys"],
    queryFn: () => listAdminAgentApiKeys(agentId),
  });
  const revoke = useMutation({
    mutationFn: (keyId: number) => revokeAdminAgentApiKey(agentId, keyId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent", agentId] });
    },
  });

  if (keys.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = keys.data?.items ?? [];
  if (!items.length) {
    return <p className="text-sm text-muted-foreground">还没有 API key。</p>;
  }
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>名称</TableHead>
            <TableHead>状态</TableHead>
            <TableHead>最后使用</TableHead>
            <TableHead>创建</TableHead>
            <TableHead className="text-right">操作</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((key) => {
            const revoked = key.status === "revoked";
            return (
              <TableRow key={key.id}>
                <TableCell className="font-medium">{key.name}</TableCell>
                <TableCell>
                  <Badge
                    variant={revoked ? "outline" : "secondary"}
                    className="font-normal"
                  >
                    {revoked ? "已吊销" : "有效"}
                  </Badge>
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {key.last_used_at ? formatBeijingTime(key.last_used_at) : "从未"}
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {key.created_at ? formatBeijingTime(key.created_at) : "—"}
                </TableCell>
                <TableCell className="text-right">
                  <Button
                    variant="ghost"
                    size="sm"
                    disabled={revoked || revoke.isPending}
                    onClick={() => revoke.mutate(key.id)}
                  >
                    吊销
                  </Button>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {revoke.isError ? (
        <p className="text-sm text-destructive">{(revoke.error as Error).message}</p>
      ) : null}
    </div>
  );
}

function DisableDialog({
  agent,
  pending,
  error,
  onConfirm,
  onClose,
}: {
  agent: AdminAgentRow | null;
  pending: boolean;
  error: string | null;
  onConfirm: () => void;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={agent !== null}
      onOpenChange={(open) => {
        if (!open) onClose();
      }}
    >
      <DialogContent className="max-w-sm">
        <DialogHeader>
          <DialogTitle>停用 · {agent?.name}</DialogTitle>
        </DialogHeader>
        <p className="text-sm text-muted-foreground">
          停用后不再唤醒，且不能改回。账户、持仓与记忆保留。
        </p>
        {error ? <p className="text-sm text-destructive">{error}</p> : null}
        <DialogFooter>
          <Button variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button variant="destructive" onClick={onConfirm} disabled={pending}>
            停用
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function AgentSheet({
  agentId,
  onClose,
}: {
  agentId: number | null;
  onClose: () => void;
}) {
  const detail = useQuery({
    queryKey: ["admin", "agent", agentId],
    queryFn: () => getAdminAgent(agentId as number),
    enabled: agentId !== null,
  });
  const { playbookName } = useStrategyOptions();
  return (
    <Sheet open={agentId !== null} onOpenChange={(open) => !open && onClose()}>
      <SheetContent side="right" className="w-full sm:max-w-2xl">
        <SheetHeader>
          <SheetTitle>
            {detail.data ? (
              <span className="flex items-center gap-2">
                {detail.data.name}
                <LivenessBadge value={detail.data.liveness} />
              </span>
            ) : (
              "Agent"
            )}
          </SheetTitle>
        </SheetHeader>
        {detail.isLoading || !detail.data ? (
          <Skeleton className="mt-4 h-64 w-full" />
        ) : (
          <ScrollArea className="mt-4 h-[calc(100vh-8rem)] pr-3">
            <Tabs defaultValue="overview">
              <TabsList>
                <TabsTrigger value="overview">概览</TabsTrigger>
                <TabsTrigger value="mandate">风控</TabsTrigger>
                <TabsTrigger value="apikeys">凭据</TabsTrigger>
                <TabsTrigger value="runs">运行账</TabsTrigger>
                <TabsTrigger value="cost">成本</TabsTrigger>
                <TabsTrigger value="prompts">Prompt</TabsTrigger>
                <TabsTrigger value="memory">记忆</TabsTrigger>
                <TabsTrigger value="audit">审计</TabsTrigger>
              </TabsList>
              <TabsContent value="overview" className="mt-3">
                <OverviewTab detail={detail.data} playbookName={playbookName} />
              </TabsContent>
              <TabsContent value="mandate" className="mt-3">
                <MandateTab key={detail.data.id} detail={detail.data} />
              </TabsContent>
              <TabsContent value="apikeys" className="mt-3">
                <ApiKeysTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="runs" className="mt-3">
                <RunsTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="cost" className="mt-3">
                <CostTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="prompts" className="mt-3">
                <PromptTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="memory" className="mt-3">
                <MemoryTab agentId={detail.data.id} />
              </TabsContent>
              <TabsContent value="audit" className="mt-3">
                <AuditTab agentId={detail.data.id} />
              </TabsContent>
            </Tabs>
          </ScrollArea>
        )}
      </SheetContent>
    </Sheet>
  );
}

export function AdminAgentsPage() {
  const queryClient = useQueryClient();
  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(1);
  const [openId, setOpenId] = useState<number | null>(null);
  const [binding, setBinding] = useState<AdminAgentRow | null>(null);
  const [disabling, setDisabling] = useState<AdminAgentRow | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const { playbookName } = useStrategyOptions();

  const changeStatus = useMutation({
    mutationFn: ({
      agent,
      next,
    }: {
      agent: AdminAgentRow;
      next: AdminAgentStatus;
    }) => updateAdminAgentStatus(agent.id, next),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["admin", "agents"] });
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
      setDisabling(null);
    },
    onError: (error) => setStatusError((error as Error).message),
  });

  const requestStatus = (agent: AdminAgentRow, next: AdminAgentStatus) => {
    setStatusError(null);
    if (next === "disabled") {
      setDisabling(agent);
      return;
    }
    changeStatus.mutate({ agent, next });
  };

  const agents = useQuery({
    queryKey: ["admin", "agents", keyword, status, page],
    queryFn: () =>
      listAdminAgentPage({ q: keyword, status, page, page_size: 20 }),
  });

  const items = agents.data?.items ?? [];

  return (
    <Card>
      <CardHeader className="flex flex-row items-center justify-between gap-3">
        <CardTitle className="text-base">Agent 管理</CardTitle>
        <div className="flex items-center gap-2">
          <div className="relative">
            <Search className="absolute left-2 top-1/2 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <Input
              value={keyword}
              onChange={(event) => {
                setKeyword(event.target.value);
                setPage(1);
              }}
              placeholder="名称 / 角色"
              className="h-8 w-44 pl-7"
            />
          </div>
          <div className="flex items-center gap-1">
            {[
              { value: "", label: "全部" },
              { value: "online", label: "在线" },
              { value: "idle", label: "空闲" },
              { value: "offline", label: "离线" },
            ].map((option) => (
              <Button
                key={option.value}
                size="sm"
                variant={status === option.value ? "secondary" : "ghost"}
                onClick={() => {
                  setStatus(option.value);
                  setPage(1);
                }}
              >
                {option.label}
              </Button>
            ))}
          </div>
          <Button
            size="icon"
            variant="ghost"
            onClick={() => agents.refetch()}
            aria-label="刷新"
          >
            <RefreshCw className="size-4" />
          </Button>
        </div>
      </CardHeader>
      <CardContent className="space-y-3">
        {statusError && !disabling ? (
          <p className="text-sm text-destructive">{statusError}</p>
        ) : null}
        {agents.isLoading ? (
          <Skeleton className="h-48 w-full" />
        ) : items.length ? (
          <AgentTable
            items={items}
            playbookName={playbookName}
            onSelect={setOpenId}
            onBind={setBinding}
            onStatus={requestStatus}
            onDisable={(agent) => requestStatus(agent, "disabled")}
          />
        ) : (
          <p className="py-10 text-center text-sm text-muted-foreground">
            没有匹配的 Agent。
          </p>
        )}
        <Pagination pagination={agents.data?.pagination} onChange={setPage} unit="个" />
      </CardContent>
      <AgentSheet agentId={openId} onClose={() => setOpenId(null)} />
      <BindingDialog
        key={binding?.id ?? "closed"}
        agent={binding}
        onClose={() => setBinding(null)}
      />
      <DisableDialog
        agent={disabling}
        pending={changeStatus.isPending}
        error={disabling ? statusError : null}
        onConfirm={() => {
          if (disabling) changeStatus.mutate({ agent: disabling, next: "disabled" });
        }}
        onClose={() => {
          setDisabling(null);
          setStatusError(null);
        }}
      />
    </Card>
  );
}
