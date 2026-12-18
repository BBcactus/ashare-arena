import { TableIdentity, TableTime } from "@/components/admin/table-presentation";
import { OptionPicker, type PickerOption } from "@/components/admin/option-picker";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { isIdentityId } from "@/lib/identity-ids";
import type { AgentId } from "@/lib/identity-ids";
import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link2, Power, RefreshCw } from "lucide-react";
import { toast } from "sonner";
import { adminErrorMessage } from "@/lib/admin-errors";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";

import { Badge } from "@/components/ui/badge";
import { Markdown } from "@/components/ui/markdown";
import { AgentRecordSheet, RecordField, RecordSection, formatRecordTime, durationText } from "@/components/agents/agent-record-sheet";
import { AdminAgentAutonomyTab } from "@/pages/admin/AdminAgentAutonomyTab";
import { AdminAgentChannelsTab } from "@/pages/admin/AdminAgentChannelsTab";
import { AdminAgentCommitmentsTab } from "@/pages/admin/AdminAgentCommitmentsTab";
import { AdminAgentOutputsTab } from "@/pages/admin/AdminAgentOutputsTab";
import { AdminAgentMemoryTab } from "@/pages/admin/AdminAgentMemoryTab";
import { AdminAgentSubscriptionsTab } from "@/pages/admin/AdminAgentSubscriptionsTab";
import { AdminAgentRulesTab } from "@/pages/admin/AdminAgentRulesTab";
import { AdminAgentToolsTab } from "@/pages/admin/AdminAgentToolsTab";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardTitle, CardHeaderRow, CardHeader } from "@/components/ui/card";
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
import { Input } from "@/components/ui/input";
import { SearchInput } from "@/components/ui/search-input";
import { Label } from "@/components/ui/label";
import { Pagination } from "@/components/ui/pagination";
import { Separator } from "@/components/ui/separator";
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
import { ContextTab } from "@/pages/admin/AdminContextTab";
import {
  getAdminAgent,
  getAdminAgentCost,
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
  type AdminAgentRun,
  type AdminAgentTokenBreakdown,
  type AdminAgentMandateInput,
  type AdminAgentRow,
  type AdminAgentStatus,
} from "@/lib/admin-api";
import {
  changeClass,
  formatAmount,
  formatAmountShort,
  formatDate,
  formatRatioPct,
  formatSignedAmount,
} from "@/lib/format";
import { formatBeijingTime } from "@/lib/time";
import { cacheHitRate } from "@/lib/agent-usage";
import { eventTypeLabel } from "@/lib/event-catalog";
import {
  ACCESS_LEVEL_LABEL,
  AGENT_DELETED_LABEL,
  AGENT_STATUS_LABEL,
  LIVENESS_LABEL,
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
  active: "text-success",
  paused: "text-warning",
  disabled: "text-destructive",
};

/** 自动档位自 item 480 起已退役：仍返回 L0/L1/L2，但只作历史展示，不再约束下单。 */
const AUTO_LEVEL_RETIRED_HINT =
  "自 item 480 起该档位仅展示，不再约束下单；真实闸门是账户 mandate 与自动执行开关";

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
      updateAdminAgent(agent!.id, input),
    onSuccess: () => {
      toast.success(`已更新 ${agent?.name ?? "Agent"} 的策略绑定`);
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
          <p className="text-sm text-destructive">{`保存失败：${adminErrorMessage(save.error)}`}</p>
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
  onSelect: (agentId: AgentId) => void;
  onBind: (agent: AdminAgentRow) => void;
  onStatus: (agent: AdminAgentRow, status: AdminAgentStatus) => void;
  onDisable: (agent: AdminAgentRow) => void;
}) {
  return (
    <Table mobileLayout="cards" className="table-fixed min-w-[900px]">
      <TableHeader>
        <TableRow>
          <TableHead className="w-[23%]">Agent</TableHead>
          <TableHead className="w-[17%]">角色 / 打法</TableHead>
          <TableHead className="w-[110px]">状态</TableHead>
          <TableHead className="w-[110px]">资产 / 今日盈亏</TableHead>
          <TableHead className="w-[125px]">最后唤醒</TableHead>
          <TableHead className="w-[70px]">待处理</TableHead>
          <TableHead className="w-[100px]">在赛</TableHead>
          <TableHead className="w-[80px]">操作</TableHead>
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
              <TableIdentity name={<Link to={`/admin/agents/${agent.id}`} onClick={(event) => event.stopPropagation()} title={agent.name}>{agent.name}</Link>} id={agent.id} subtitle={agent.owner_username ?? "平台"} />
            </TableCell>
            <TableCell label="角色 / 打法">
              <div className="truncate font-medium" title={agent.role}>{agent.role || "—"}</div>
              <div className="mt-1 truncate text-xs text-muted-foreground">{agent.playbook_id != null ? playbookName.get(agent.playbook_id) ?? `#${agent.playbook_id}` : "未绑定打法"}</div>
            </TableCell>
            <TableCell label="状态">
              <div className="flex flex-wrap items-center gap-1">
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
              <div
                className="mt-1 text-xs text-muted-foreground"
                title={AUTO_LEVEL_RETIRED_HINT}
              >
                {agent.auto_level} · 已退役
              </div>
            </TableCell>
            <TableCell label="资产 / 今日盈亏" className="whitespace-nowrap text-right tabular-nums">
              {agent.account ? formatAmount(agent.account.equity) : "—"}
              {agent.account && agent.account.unpriced > 0 ? (
                <span className="ml-1 text-xs text-muted-foreground">
                  {agent.account.unpriced} 只缺价
                </span>
              ) : null}
              <div className={`mt-1 text-xs ${agent.account?.day_pnl != null ? changeClass(agent.account.day_pnl) : "text-muted-foreground"}`}>
              {agent.account?.day_pnl != null
                ? formatSignedAmount(agent.account.day_pnl)
                : "—"}
              </div>
            </TableCell>
            <TableCell label="最后唤醒">
              <TableTime value={agent.last_wake_at} />
            </TableCell>
            <TableCell label="待处理" className="text-right tabular-nums">
              {agent.pending_events}
              {agent.dead_events > 0 ? (
                <span className="mt-1 block whitespace-nowrap text-xs text-destructive">{agent.dead_events} 死信</span>
              ) : null}
            </TableCell>
            <TableCell label="在赛" className="truncate text-muted-foreground" title={agent.contest?.name}>
              {agent.contest ? agent.contest.name : "—"}
            </TableCell>
            <TableCell className="text-right tabular-nums">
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
          <Field
            label="权限档位"
            value={
              detail.permission_mode?.supported
                ? (() => {
                    const option = detail.permission_mode?.options.find(
                      (item) => item.value === detail.permission_mode?.value,
                    );
                    if (!option) return detail.permission_mode?.value ?? "未提供";
                    return detail.permission_mode?.source === "default"
                      ? `${option.label}（默认 full）`
                      : option.label;
                  })()
                : detail.permission_mode?.status === "partial"
                  ? "部分权限（逐请求 allow）"
                  : "不支持权限档位"
            }
          />
          <Field
            label="自动档"
            value={
              <span title={AUTO_LEVEL_RETIRED_HINT}>
                {detail.auto_level}（已退役）
              </span>
            }
          />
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
    </div>
  );
}

function RunsTab({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const [selected, setSelected] = useState<AdminAgentRun | null>(null);
  const runs = useQuery({
    queryKey: ["admin", "agent", agentId, "runs", page],
    queryFn: () => listAdminAgentRuns(agentId, page, 20),
  });
  if (runs.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = runs.data?.items ?? [];
  if (!items.length) return <EmptyState message="还没有唤醒记录" />;
  return (
    <div className="space-y-2">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>触发 / 开始时间</TableHead>
            <TableHead>状态</TableHead>
            <TableHead>结果</TableHead>
            <TableHead>来源</TableHead>
            <TableHead>授权</TableHead>
            <TableHead className="text-right tabular-nums">耗词</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {items.map((run) => (
            <TableRow key={run.id} className="cursor-pointer" onClick={() => setSelected(run)}>
              <TableCell className="text-muted-foreground">
                <Button variant="link" size="sm" className="h-auto p-0 whitespace-nowrap" aria-label={`查看运行 #${run.id} 详情`}>
                  <span className="flex flex-col items-start">
                    <span className="text-foreground">{run.event_type ? eventTypeLabel(run.event_type) : formatOrigin(run.origin)}</span>
                    <span className="text-xs text-muted-foreground">{formatBeijingTime(run.started_at, { date: true })}</span>
                  </span>
                </Button>
              </TableCell>
              <TableCell title={run.state}>{labelOf(RUN_STATE_LABEL, run.state)}</TableCell>
              <TableCell title={run.outcome ?? undefined}>
                {run.outcome ? labelOf(WAKE_OUTCOME_LABEL, run.outcome) : "—"}
                {run.batch_outcomes && <div className="text-xs text-muted-foreground">同批 {Object.values(run.batch_outcomes).reduce((sum, n) => sum + n, 0)} 条</div>}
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
      <AgentRecordSheet open={selected !== null} onOpenChange={(open) => { if (!open) setSelected(null); }} title={`运行 #${selected?.id ?? ""}`} time={selected?.started_at}>
        {selected ? <>
          <RecordSection title="运行信息">
            <RecordField label="状态">{labelOf(RUN_STATE_LABEL, selected.state)}</RecordField>
            <RecordField label="触发类型">
              {selected.event_type ? eventTypeLabel(selected.event_type) : formatOrigin(selected.origin)}
              {selected.event_type ? <span className="ml-2 font-mono text-xs text-muted-foreground">{selected.event_type}</span> : null}
            </RecordField>
            <RecordField label="结果">{selected.outcome ? labelOf(WAKE_OUTCOME_LABEL, selected.outcome) : "—"}</RecordField>
            {selected.batch_outcomes && <RecordField label="本批累计">{Object.entries(selected.batch_outcomes).map(([k, n]) =>
              `${k === "pending" ? "待确认" : k === "expired" ? "行情已过期" : labelOf(WAKE_OUTCOME_LABEL, k)} ${n} 条`).join(" · ")}</RecordField>}
            <RecordField label="来源">{formatOrigin(selected.origin)}</RecordField>
            <RecordField label="授权">{labelOf(ACCESS_LEVEL_LABEL, selected.access)}</RecordField>
            <RecordField label="会话" mono>{selected.session_id || "—"}</RecordField>
            <RecordField label="开始">{formatRecordTime(selected.started_at)}</RecordField>
            <RecordField label="结束">{formatRecordTime(selected.ended_at)}</RecordField>
            <RecordField label="耗时">{selected.started_at && selected.ended_at ? durationText(Date.parse(selected.ended_at) - Date.parse(selected.started_at)) ?? "—" : "—"}</RecordField>
            <RecordField label="最近心跳">{formatRecordTime(selected.last_heartbeat_at)}</RecordField>
            {selected.room_id != null ? <RecordField label="群聊房间">#{selected.room_id}</RecordField> : null}
            {selected.quiet_backlog ? (
              <RecordField label="静默补看">
                附带 {(selected.quiet_backlog.event_ids ?? []).length} 条
                {selected.quiet_backlog.settled_at
                  ? ` · 已标已读 ${selected.quiet_backlog.marked_count ?? 0} 条（${formatRecordTime(selected.quiet_backlog.settled_at)}）`
                  : " · 未结算（本轮失败或仍在运行）"}
                {(selected.quiet_backlog.event_ids ?? []).length > 0 && (
                  <span className="ml-2 font-mono text-xs text-muted-foreground">
                    #{selected.quiet_backlog.event_ids?.join(" #")}
                  </span>
                )}
              </RecordField>
            ) : null}
          </RecordSection>
          {selected.failure_reason ? <RecordSection title="失败原因"><Markdown>{selected.failure_reason}</Markdown></RecordSection> : null}
          <RecordSection title="Token 用量">
            <RecordField label="计入预算">{formatAmountShort(selected.token_billed)}</RecordField>
            <RecordField label="计量方式">{selected.token_measured ? "实测" : "未计量（预算按估算入账）"}</RecordField>
            <RecordField label="用量来源" mono>{selected.usage_source || "未提供"}</RecordField>
            <RecordField label="上下文用量">
              {selected.context_used != null && selected.context_size != null
                ? `${selected.context_used.toLocaleString("zh-CN")} / ${selected.context_size.toLocaleString("zh-CN")}`
                : "未提供"}
            </RecordField>
            <RecordField label="上下文来源" mono>{selected.context_source || "未提供"}</RecordField>
            <RecordField label="上下文时间">{selected.context_updated_at != null ? formatRecordTime(selected.context_updated_at) : "未提供"}</RecordField>
            {selected.state === "running" ? <RecordField label="进行中累计">{selected.token_live == null ? "—" : formatAmountShort(selected.token_live)}</RecordField> : null}
            <TokenBreakdown usage={selected} measuredRuns={selected.token_measured ? 1 : 0} />
          </RecordSection>
        </> : null}
      </AgentRecordSheet>
    </div>
  );
}

function TokenBreakdown({ usage, measuredRuns }: { usage: AdminAgentTokenBreakdown; measuredRuns: number }) {
  const hitRate = measuredRuns > 0 ? cacheHitRate(usage) : null;
  return (
    <div className="grid grid-cols-2 gap-x-6 gap-y-3 text-sm">
      {([
        ["token_input", "输入（不含缓存）"], ["token_output", "输出"],
        ["token_cache_read", "缓存读取"], ["token_cache_write", "缓存写入"],
      ] as const).map(([key, label]) => (
        <div key={key}>
          <div className="text-xs text-muted-foreground">{label}</div>
          <div className="tabular-nums" title={usage[key]?.toLocaleString("zh-CN")}>
            {measuredRuns > 0 && usage[key] != null ? formatAmountShort(usage[key]) : "—"}
          </div>
        </div>
      ))}
      <div>
        <div className="text-xs text-muted-foreground">缓存命中率</div>
        <div className="tabular-nums">{hitRate == null ? "—" : formatRatioPct(hitRate, 1, false)}</div>
      </div>
      <p className="col-span-2 text-xs text-muted-foreground">仅统计实测用量；命中率 = 缓存读取 ÷（输入 + 缓存读取 + 缓存写入）。</p>
    </div>
  );
}

function CostTab({ agentId }: { agentId: AgentId }) {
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
          <div className="text-lg tabular-nums">{formatAmountShort(today.total_tokens)}</div>
        </div>
        <div>
          <div className="text-muted-foreground">今日剩余</div>
          <div className="text-lg tabular-nums">{formatAmountShort(remaining.agent_day)}</div>
        </div>
        <div>
          <div className="text-muted-foreground">实测</div>
          <div className="tabular-nums">
            {formatAmountShort(today.measured_tokens)}
            <span className="text-muted-foreground"> / {today.measured_runs} 次</span>
          </div>
        </div>
        <div>
          <div className="text-muted-foreground">未计量估算</div>
          <div className="tabular-nums">
            {formatAmountShort(today.unmeasured_tokens)}
            <span className="text-muted-foreground"> / {today.unmeasured_runs} 次</span>
          </div>
        </div>
      </div>
      <Card>
        <CardHeader><CardTitle className="text-sm">今日实测明细</CardTitle></CardHeader>
        <CardContent><TokenBreakdown usage={today} measuredRuns={today.measured_runs} /></CardContent>
      </Card>
      {today.unmeasured_runs ? (
        <p className="text-xs text-muted-foreground">
          未计量 = CLI 没报 usage，按每次 {formatAmountShort(limits.unmeasured_run_tokens)} 估算入账
        </p>
      ) : null}
      <div className="flex flex-wrap gap-x-6 gap-y-1 text-xs text-muted-foreground">
        <span>
          单日上限 {formatAmountShort(limits.max_agent_tokens_per_day)}
          {limits.agent_day_source === "policy" ? "（本 agent 自定）" : ""}
        </span>
        <span>单次上限 {formatAmountShort(limits.max_run_tokens)}</span>
        <span>单房间日上限 {formatAmountShort(limits.max_room_tokens_per_day)}</span>
        <span>今日被拦 {today.skipped_wakes} 次</span>
      </div>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>日期</TableHead>
            <TableHead className="text-right tabular-nums">运行</TableHead>
            <TableHead className="text-right tabular-nums">未计量</TableHead>
            <TableHead className="text-right tabular-nums">合计</TableHead>
            <TableHead className="text-right tabular-nums whitespace-nowrap">输入</TableHead>
            <TableHead className="text-right tabular-nums whitespace-nowrap">输出</TableHead>
            <TableHead className="text-right tabular-nums whitespace-nowrap">缓存读取</TableHead>
            <TableHead className="text-right tabular-nums whitespace-nowrap">缓存写入</TableHead>
            <TableHead className="text-right tabular-nums whitespace-nowrap">命中率</TableHead>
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
                {formatAmountShort(day.total_tokens)}
              </TableCell>
              {(["token_input", "token_output", "token_cache_read", "token_cache_write"] as const).map((key) => (
                <TableCell key={key} className="text-right tabular-nums" title={day[key]?.toLocaleString("zh-CN")}>
                  {day.measured_runs > 0 && day[key] != null ? formatAmountShort(day[key]) : "—"}
                </TableCell>
              ))}
              <TableCell className="text-right tabular-nums">
                {day.measured_runs > 0 && cacheHitRate(day) != null ? formatRatioPct(cacheHitRate(day)!, 1, false) : "—"}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

function MemoryTab({ agentId }: { agentId: AgentId }) {
  return <AdminAgentMemoryTab agentId={agentId} />;
}

function AuditTab({ agentId }: { agentId: AgentId }) {
  const [page, setPage] = useState(1);
  const audit = useQuery({
    queryKey: ["admin", "agent", agentId, "audit", page],
    queryFn: () => listAdminAgentAudit(agentId, page, 20),
  });
  if (audit.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = audit.data?.items ?? [];
  if (!items.length) return <EmptyState message="还没有审计记录" />;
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
                  {formatBeijingTime(row.created_at, { date: true })}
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
      toast.success(`已保存 ${detail.name} 的权限边界，下一次判断按新值生效`);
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
        <p className="text-sm text-destructive">{`保存失败：${adminErrorMessage(save.error)}`}</p>
      ) : null}
      <Button type="submit" size="sm" disabled={save.isPending}>
        保存
      </Button>
    </form>
  );
}

function ApiKeysTab({ agentId }: { agentId: AgentId }) {
  const queryClient = useQueryClient();
  const keys = useQuery({
    queryKey: ["admin", "agent", agentId, "apikeys"],
    queryFn: () => listAdminAgentApiKeys(agentId),
  });
  const revoke = useMutation({
    mutationFn: (keyId: number) => revokeAdminAgentApiKey(agentId, keyId),
    onSuccess: (_data, keyId) => {
      toast.success(`已吊销 API key #${keyId}，使用它的请求会立即失败`);
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent", agentId] });
    },
  });

  if (keys.isLoading) return <Skeleton className="h-40 w-full" />;
  const items = keys.data?.items ?? [];
  if (!items.length) {
    return <EmptyState message="还没有 API key" />;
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
            <TableHead className="text-right tabular-nums">操作</TableHead>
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
                  {key.last_used_at ? formatBeijingTime(key.last_used_at, { date: true }) : "从未"}
                </TableCell>
                <TableCell className="text-muted-foreground">
                  {key.created_at ? formatBeijingTime(key.created_at, { date: true }) : "—"}
                </TableCell>
                <TableCell className="text-right tabular-nums">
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
        <p className="text-sm text-destructive">{`吊销失败：${adminErrorMessage(revoke.error)}`}</p>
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

const AGENT_DETAIL_TABS = [
  "overview",
  "mandate",
  "tools",
  "subscriptions",
  "outputs",
  "rules",
  "channels",
  "commitments",
  "apikeys",
  "runs",
  "cost",
  "context",
  "memory",
  "autonomy",
  "audit",
] as const;

export function AdminAgentDetailPage() {
  const { agentId: rawAgentId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const agentId = isIdentityId(rawAgentId) ? rawAgentId : null;
  // 旧链接 `?tab=prompts` 落到新的「上下文」tab（item 243 S3）：老书签/外链不能 404。
  const requestedTab =
    searchParams.get("tab") === "prompts" ? "context" : searchParams.get("tab");
  const tab = AGENT_DETAIL_TABS.find((item) => item === requestedTab) ?? "overview";
  const detail = useQuery({
    queryKey: ["admin", "agent", agentId],
    queryFn: () => getAdminAgent(agentId!),
    enabled: agentId !== null,
  });
  const { playbookName } = useStrategyOptions();

  const changeTab = (value: string) => {
    if (!AGENT_DETAIL_TABS.some((item) => item === value)) return;
    const next = new URLSearchParams(searchParams);
    if (value === "overview") next.delete("tab");
    else next.set("tab", value);
    setSearchParams(next, { replace: true });
  };

  if (agentId === null) {
    return (
      <div className="space-y-4">
        <PageHeader title="Agent 详情" />
        <p className="text-sm text-destructive">Agent 编号无效。</p>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={detail.data?.name ?? "Agent 详情"}
        back={{ to: "/admin/agents", label: "返回 Agent 管理" }}
        badges={
          detail.data ? (
            <>
              <LivenessBadge value={detail.data.liveness} />
              {detail.data.status !== "active" ? (
                <StatusBadge value={detail.data.status} />
              ) : null}
            </>
          ) : null
        }
      />

      {detail.isLoading ? (
        <Skeleton className="h-64 w-full" />
      ) : detail.isError ? (
        <Card>
          <CardContent>
            <ErrorState
              message={detail.error ? adminErrorMessage(detail.error) : "读不到这个 Agent。"}
              onRetry={() => void detail.refetch()}
            />
          </CardContent>
        </Card>
      ) : !detail.data ? (
        <Card>
          <CardContent>
            <EmptyState message="找不到这个 Agent" />
          </CardContent>
        </Card>
      ) : (
        <Tabs value={tab} onValueChange={changeTab} className="space-y-4">
          <TabsList className="h-auto flex-wrap justify-start">
            <TabsTrigger value="overview">概览</TabsTrigger>
            <TabsTrigger value="mandate">风控</TabsTrigger>
            <TabsTrigger value="tools">工具</TabsTrigger>
            <TabsTrigger value="subscriptions">订阅</TabsTrigger>
            <TabsTrigger value="outputs">产出</TabsTrigger>
            <TabsTrigger value="rules">规则</TabsTrigger>
            <TabsTrigger value="channels">渠道</TabsTrigger>
            <TabsTrigger value="commitments">承诺</TabsTrigger>
            <TabsTrigger value="apikeys">凭据</TabsTrigger>
            <TabsTrigger value="runs">运行账</TabsTrigger>
            <TabsTrigger value="cost">成本</TabsTrigger>
            <TabsTrigger value="context">上下文</TabsTrigger>
            <TabsTrigger value="memory">记忆</TabsTrigger>
            <TabsTrigger value="autonomy">自主活动</TabsTrigger>
            <TabsTrigger value="audit">审计</TabsTrigger>
          </TabsList>
          <div className="min-w-0">
            <TabsContent value="overview" className="mt-0">
              <OverviewTab detail={detail.data} playbookName={playbookName} />
            </TabsContent>
            <TabsContent value="mandate" className="mt-0">
              <MandateTab key={detail.data.id} detail={detail.data} />
            </TabsContent>
            <TabsContent value="tools" className="mt-0">
              <AdminAgentToolsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="subscriptions" className="mt-0">
              <AdminAgentSubscriptionsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="outputs" className="mt-0">
              <AdminAgentOutputsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="rules" className="mt-0">
              <AdminAgentRulesTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="channels" className="mt-0">
              <AdminAgentChannelsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="commitments" className="mt-0">
              <AdminAgentCommitmentsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="apikeys" className="mt-0">
              <ApiKeysTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="runs" className="mt-0">
              <RunsTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="cost" className="mt-0">
              <CostTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="context" className="mt-0">
              <ContextTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="memory" className="mt-0">
              <MemoryTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="autonomy" className="mt-0">
              <AdminAgentAutonomyTab agentId={detail.data.id} />
            </TabsContent>
            <TabsContent value="audit" className="mt-0">
              <AuditTab agentId={detail.data.id} />
            </TabsContent>
          </div>
        </Tabs>
      )}
    </div>
  );
}

export function AdminAgentsPage() {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const [keyword, setKeyword] = useState("");
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(1);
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
    onSuccess: (_data, { agent, next }) => {
      toast.success(
        next === "disabled"
          ? `已停用 ${agent.name}：它不再被唤醒，也不会再下单`
          : `已启用 ${agent.name}：会按订阅重新被唤醒`
      );
      void queryClient.invalidateQueries({ queryKey: ["admin", "agents"] });
      void queryClient.invalidateQueries({ queryKey: ["admin", "agent"] });
      setDisabling(null);
    },
    onError: (error) => setStatusError(`操作失败：${adminErrorMessage(error)}`),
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
    <div className="space-y-4">
      <PageHeader title="Agent 管理" />
      <Card>
      <CardHeaderRow>
        <CardTitle className="text-sm">Agent <span className="ml-1 font-normal text-muted-foreground">{agents.data?.pagination?.total ?? items.length}</span></CardTitle>
        <div className="flex flex-wrap items-center gap-2">
          <SearchInput
            value={keyword}
            onChange={(event) => {
              setKeyword(event.target.value);
              setPage(1);
            }}
            placeholder="名称 / 角色 / UUID"
            aria-label="搜索 agent 名称、角色或 UUID"
          />
          <SegmentedControl value={status} onValueChange={(value) => { setStatus(value); setPage(1); }} options={[
            { value: "", label: "全部" }, { value: "online", label: "在线" }, { value: "idle", label: "空闲" }, { value: "offline", label: "离线" },
          ]} />
          <Button
            size="icon"
            variant="ghost"
            onClick={() => agents.refetch()}
            aria-label="刷新"
          >
            <RefreshCw className="size-4" />
          </Button>
        </div>
      </CardHeaderRow>
      <CardContent className="space-y-3">
        {statusError && !disabling ? (
          <p className="text-sm text-destructive">{statusError}</p>
        ) : null}
        {agents.isLoading ? (
          <Skeleton className="h-48 w-full" />
        ) : agents.isError ? (<ErrorState message={adminErrorMessage(agents.error)} onRetry={() => void agents.refetch()} />) : items.length ? (
          <AgentTable
            items={items}
            playbookName={playbookName}
            onSelect={(agentId) => navigate(`/admin/agents/${agentId}`)}
            onBind={setBinding}
            onStatus={requestStatus}
            onDisable={(agent) => requestStatus(agent, "disabled")}
          />
        ) : (
          <EmptyState message="没有匹配的 Agent" />
        )}
        <Pagination pagination={agents.data?.pagination} onChange={setPage} unit="个" />
      </CardContent>
      </Card>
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
    </div>
  );
}
