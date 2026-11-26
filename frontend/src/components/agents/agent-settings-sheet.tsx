/**
 * 页头齿轮抽屉：订阅、接入、边界、危险操作从内容 tab 里搬到这里。
 *
 * 内容 tab 只回答「它现在怎么样」；改设置是低频动作，抽屉里做完就关。
 * 表单仍用原来的 AgentConnectCard / AgentSubscriptionPanel，不复制一份，
 * 避免两个入口写出两套口径。
 */
import {
  Link2,
  Pause,
  Pencil,
  Play,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Unlink,
} from "lucide-react";
import { useEffect, useState } from "react";

import { AgentConnectCard } from "@/components/agents/agent-connect-card";
import { AgentSubscriptionPanel } from "@/components/agents/agent-subscription-panel";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { Switch } from "@/components/ui/switch";
import { autoexecBadgeLabel, autoexecHelpText } from "@/lib/autoexec";
import { useAcpReuse, useSetAcpReuse } from "@/lib/agent-queries";
import { AGENT_STATUS_LABEL, labelOf } from "@/lib/labels";
import { formatRatioPct } from "@/lib/format";
import { useSetAgentStatus, useUpdateMyAgent } from "@/lib/user-queries";
import { engineLabel, type MyAgentDetail } from "@/lib/user-auth";

/** `max_held_orders_per_day` 的区间，与后端 `UpdateMyAgentBody` 一致（0 由 autoexec 开关表达）。 */
const HELD_QUOTA_MIN = 1;
const HELD_QUOTA_MAX = 50;
const HELD_QUOTA_FALLBACK = 10;

/** 总仓上限按百分比编辑（接口传比例）：1%–100%，且不得低于单票上限（后端 422 agent.mandate_inconsistent）。 */
const GROSS_PCT_MIN = 1;
const GROSS_PCT_MAX = 100;

export function AgentSettingsSheet({
  agent,
  open,
  onOpenChange,
  onEdit,
  onBind,
  onUnbind,
  onDelete,
}: {
  agent: MyAgentDetail;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onEdit: () => void;
  onBind: () => void;
  onUnbind: () => void;
  onDelete: () => void;
}) {
  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent
        side="right"
        className="flex w-full flex-col p-0 sm:max-w-lg"
      >
        <SheetHeader className="border-b px-5 py-4 pr-12 text-left">
          <SheetTitle className="break-words text-base">
            {agent.name} · 设置
          </SheetTitle>
          <SheetDescription className="sr-only">
            启停用、边界、订阅、接入与危险操作
          </SheetDescription>
        </SheetHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto px-5 py-4">
          <AgentStatusCard
            agentId={agent.agent_id}
            status={agent.status}
          />

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center gap-1.5 text-sm">
                <ShieldCheck className="size-4 text-muted-foreground" />
                边界
              </CardTitle>
            </CardHeader>
            <CardContent className="space-y-3">
              <div className="grid grid-cols-2 gap-3 text-sm">
                <div>
                  <div className="text-[11px] text-muted-foreground">
                    单票上限
                  </div>
                  <div className="tabular-nums">
                    {formatRatioPct(agent.mandate.max_position_pct, 0, false)}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-muted-foreground">
                    总仓上限
                  </div>
                  <div className="tabular-nums">
                    {formatRatioPct(agent.mandate.max_gross_pct, 0, false)}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-muted-foreground">
                    日亏熔断
                  </div>
                  <div className="tabular-nums">
                    {formatRatioPct(agent.mandate.max_daily_loss_pct, 1, false)}
                  </div>
                </div>
                <div>
                  <div className="text-[11px] text-muted-foreground">
                    每日交易笔数
                  </div>
                  <div className="tabular-nums">
                    {agent.mandate.max_trades_per_day}
                  </div>
                </div>
              </div>
              <Button size="sm" variant="outline" onClick={onEdit}>
                <Pencil className="mr-1 size-4" />
                改名字与边界
              </Button>
              <AutoexecToggle agent={agent} />
              <GrossCapField agent={agent} />
              <HeldQuotaField agent={agent} />
              <AcpReuseToggle agent={agent} />
            </CardContent>
          </Card>

          <AgentSubscriptionPanel agentId={agent.agent_id} />

          <AgentConnectCard
            agentId={agent.agent_id}
            agentName={agent.name}
          />

          <Button
            size="sm"
            variant="outline"
            className="self-start"
            onClick={onBind}
          >
            <Link2 className="mr-1 size-4" />
            {agent.engine ? "换引擎" : "绑定引擎"}
            <span className="ml-1 text-[11px] text-muted-foreground">
              {engineLabel(agent.engine)}
            </span>
          </Button>

          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="flex items-center gap-1.5 text-sm">
                <ShieldAlert className="size-4 text-muted-foreground" />
                危险操作
              </CardTitle>
            </CardHeader>
            <CardContent className="flex flex-wrap gap-2">
              <Button size="sm" variant="outline" onClick={onUnbind}>
                <Unlink className="mr-1 size-4" />
                解绑引擎（保留记忆）
              </Button>
              <Button size="sm" variant="destructive" onClick={onDelete}>
                <Trash2 className="mr-1 size-4" />
                删除 agent
              </Button>
            </CardContent>
          </Card>
        </div>
      </SheetContent>
    </Sheet>
  );
}

/** 暂停 = 不再被唤醒（唤醒事件留在队列，恢复后补送），持仓与比赛照旧。 */
function AgentStatusCard({
  agentId,
  status,
}: {
  agentId: number;
  status: string;
}) {
  const mutation = useSetAgentStatus(agentId);
  const paused = status === "paused";
  const disabled = status === "disabled";

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">启停用</CardTitle>
      </CardHeader>
      <CardContent className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <Badge
            variant={status === "active" ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {labelOf(AGENT_STATUS_LABEL, status)}
          </Badge>
          {paused ? (
            <span className="text-[11px] text-muted-foreground">
              不再被唤醒；唤醒事件留在队列，恢复后补送，持仓与比赛照旧。
            </span>
          ) : null}
          <Button
            size="sm"
            variant={paused ? "default" : "outline"}
            className="ml-auto"
            disabled={disabled || mutation.isPending}
            onClick={() =>
              mutation.mutate({
                agentId,
                status: paused ? "active" : "paused",
              })
            }
          >
            {paused ? (
              <Play className="mr-1 size-4" />
            ) : (
              <Pause className="mr-1 size-4" />
            )}
            {mutation.isPending
              ? "处理中…"
              : paused
                ? "恢复唤醒"
                : "暂停唤醒"}
          </Button>
        </div>
        {disabled ? (
          <p className="text-[11px] text-muted-foreground">
            已停用：不再被唤醒；删除 agent 后历史仍会保留。
          </p>
        ) : null}
        {mutation.error ? (
          <p className="text-[11px] text-destructive">
            {(mutation.error as Error).message}
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}

/**
 * 自动执行总开关（item 136）：关掉后平台唤醒（held）只提醒不下单，
 * owner 直接指令与撤单不受影响。成功才落状态（mutation 成功后 invalidate refetch）。
 */
function AutoexecToggle({ agent }: { agent: MyAgentDetail }) {
  const mutation = useUpdateMyAgent();
  const enabled = agent.autoexec_enabled;

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">自动执行</span>
          <Badge
            variant={enabled ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {autoexecBadgeLabel(enabled)}
          </Badge>
        </div>
        <Switch
          checked={enabled}
          disabled={mutation.isPending}
          aria-label="自动执行"
          onCheckedChange={(next) =>
            mutation.mutate({
              agentId: agent.agent_id,
              input: { autoexec_enabled: next },
            })
          }
        />
      </div>
      <p className="text-[11px] text-muted-foreground">
        {autoexecHelpText(enabled)}
      </p>
      {mutation.error ? (
        <p className="text-[11px] text-destructive">
          {(mutation.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}

/**
 * 会话复用（item 202）：服务端开关，默认开。关掉只影响下一轮（每轮 `session/new`），
 * 已存的会话记录不清——再打开还能接上；`/new`、`/resume` 是它的人工入口。
 */
function AcpReuseToggle({ agent }: { agent: MyAgentDetail }) {
  const query = useAcpReuse(agent.agent_id);
  const mutation = useSetAcpReuse(agent.agent_id);
  // 未绑定执行端 / 执行端不是 claude / codex 时，开关没有意义
  const supported = query.data?.supported ?? false;
  const enabled = query.data?.enabled ?? true;

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span className="text-sm font-medium">会话复用</span>
          <Badge
            variant={supported && enabled ? "secondary" : "outline"}
            className="text-[10px] font-normal"
          >
            {!supported ? "不支持" : enabled ? "开" : "关"}
          </Badge>
        </div>
        <Switch
          checked={supported && enabled}
          disabled={!supported || mutation.isPending}
          aria-label="会话复用"
          onCheckedChange={(next) => mutation.mutate(next)}
        />
      </div>
      {!supported ? (
        <p className="text-[11px] text-muted-foreground">
          当前执行端不支持会话复用
        </p>
      ) : enabled ? null : (
        <p className="text-[11px] text-muted-foreground">
          下一轮从空白上下文开始
        </p>
      )}
      {mutation.error ? (
        <p className="text-[11px] text-destructive">
          {(mutation.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}

/**
 * 总仓上限（item 132）：mandate 里一直有这个字段，但控制台没有编辑位置，
 * 只能让管理员去后台改。这里就地编辑，保存走同一个 `PATCH /my/agents/{id}`。
 *
 * 单票上限是它的下界——单票比总仓还大没有意义，后端会 422（`agent.mandate_inconsistent`），
 * 所以先在前端把「保存」按掉，别让用户点了才看到红字。
 */
function GrossCapField({ agent }: { agent: MyAgentDetail }) {
  const mutation = useUpdateMyAgent();
  const toPercent = (ratio: number) => String(Math.round(ratio * 10_000) / 100);
  const saved = toPercent(agent.mandate.max_gross_pct);
  const floor = agent.mandate.max_position_pct * 100;
  const [draft, setDraft] = useState(saved);

  useEffect(() => setDraft(saved), [saved]);

  const next = Number(draft);
  const inRange =
    draft.trim() !== "" &&
    Number.isFinite(next) &&
    next >= GROSS_PCT_MIN &&
    next <= GROSS_PCT_MAX;
  const belowFloor = inRange && next < floor;
  const dirty = inRange && !belowFloor && next !== Number(saved);
  const save = () =>
    mutation.mutate({
      agentId: agent.agent_id,
      // 接口收比例（0–1），界面上按百分比显示
      input: { max_gross_pct: next / 100 },
    });

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Label htmlFor="gross-cap" className="text-sm font-medium">
            总仓上限
          </Label>
          <Badge variant="outline" className="text-[10px] font-normal">
            单票 {floor.toFixed(0)}%
          </Badge>
        </div>
        <div className="flex items-center gap-1.5">
          <Input
            id="gross-cap"
            type="number"
            min={GROSS_PCT_MIN}
            max={GROSS_PCT_MAX}
            inputMode="decimal"
            className="h-8 w-20 text-right tabular-nums"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && dirty) save();
            }}
          />
          <span className="text-[11px] text-muted-foreground">%</span>
          <Button size="sm" disabled={!dirty || mutation.isPending} onClick={save}>
            {mutation.isPending ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>
      {draft.trim() !== "" && !inRange ? (
        <p className="text-[11px] text-destructive">
          {GROSS_PCT_MIN}%–{GROSS_PCT_MAX}%
        </p>
      ) : null}
      {belowFloor ? (
        <p className="text-[11px] text-destructive">
          不能低于单票上限 {floor.toFixed(0)}%
        </p>
      ) : null}
      {mutation.error ? (
        <p className="text-[11px] text-destructive">
          {(mutation.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}

/**
 * held 会话每日自主下单上限（item 138）：配额只作用于平台唤醒，owner 指令不算；
 * 今日已用的分母是刚保存的值，所以保存后直接用 PATCH 回包的数字，不重新猜。
 */
function HeldQuotaField({ agent }: { agent: MyAgentDetail }) {
  const mutation = useUpdateMyAgent();
  const saved =
    mutation.data?.max_held_orders_per_day ??
    agent.max_held_orders_per_day ??
    HELD_QUOTA_FALLBACK;
  const used = mutation.data?.held_orders_today ?? agent.held_orders_today;
  const [draft, setDraft] = useState(String(saved));

  useEffect(() => setDraft(String(saved)), [saved]);

  const next = Number(draft);
  const inRange =
    Number.isInteger(next) && next >= HELD_QUOTA_MIN && next <= HELD_QUOTA_MAX;
  const dirty = inRange && next !== saved;
  const save = () =>
    mutation.mutate({
      agentId: agent.agent_id,
      input: { max_held_orders_per_day: next },
    });

  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <Label htmlFor="held-quota" className="text-sm font-medium">
            每日自主下单
          </Label>
          {typeof used === "number" ? (
            <Badge variant="outline" className="text-[10px] font-normal">
              今日已用 {used}/{saved}
            </Badge>
          ) : null}
        </div>
        <div className="flex items-center gap-1.5">
          <Input
            id="held-quota"
            type="number"
            min={HELD_QUOTA_MIN}
            max={HELD_QUOTA_MAX}
            inputMode="numeric"
            className="h-8 w-16 text-right tabular-nums"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && dirty) save();
            }}
          />
          <Button
            size="sm"
            disabled={!dirty || mutation.isPending}
            onClick={save}
          >
            {mutation.isPending ? "保存中…" : "保存"}
          </Button>
        </div>
      </div>
      {draft !== "" && !inRange ? (
        <p className="text-[11px] text-destructive">
          {HELD_QUOTA_MIN}–{HELD_QUOTA_MAX} 笔
        </p>
      ) : null}
      {mutation.error ? (
        <p className="text-[11px] text-destructive">
          {(mutation.error as Error).message}
        </p>
      ) : null}
    </div>
  );
}
