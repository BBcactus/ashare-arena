/** agent 详情页用的三个操作对话框：编辑 / 绑引擎 / 解绑·删除确认。
 *
 * 拆出来是因为这三个动作原来挤在「我的」页的 MyAgentsCard 里，现在列表页只负责展示，
 * 具体动作放到 `/me/agents/:agentId` 详情页，对话框集中在这里避免两套 UI 漂移。
 */
import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Check, ShieldAlert } from "lucide-react";

import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { CopyButton } from "@/components/ui/copy-button";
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
import { Picker } from "@/components/strategy/picker";
import { PlaybookMultiSelect } from "@/components/strategy/playbook-multi-select";
import {
  PlaybookCreateDialog,
  RoleCreateDialog,
} from "@/components/strategy/create-dialogs";
import { listPlaybooks, listRoles } from "@/lib/strategy-api";
import { mergeSelectedIds, withoutMain } from "@/lib/playbook-selection";
import { strategyOwnershipLabel } from "@/lib/strategy-ownership";
import {
  useAgentDeletePreview,
  useDeleteMyAgent,
  useIssuePairingCode,
  useUnbindMyAgent,
  useUpdateMyAgent,
} from "@/lib/user-queries";
import {
  AGENT_ENGINES,
  type AgentEngine,
  type AgentSubscriptionPreset,
  type MyAgent,
  type PairingCodeResult,
} from "@/lib/user-auth";

function ErrorLine({ error }: { error: unknown }) {
  if (!error) return null;
  return (
    <Alert variant="destructive">
      <ShieldAlert className="size-4" />
      <AlertDescription>{(error as Error).message}</AlertDescription>
    </Alert>
  );
}

/** 编辑展示信息、角色与打法绑定：身份不动，记忆 / 笔记 / 交割单全保留。 */
export function EditAgentDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [name, setName] = useState(agent.name);
  const [role, setRole] = useState(agent.role);
  const [playbookId, setPlaybookId] = useState<number | null>(
    agent.playbook_id ?? null,
  );
  const [additionalIds, setAdditionalIds] = useState<number[]>(
    agent.additional_playbook_ids ?? [],
  );
  const [maxPosition, setMaxPosition] = useState(
    String(agent.mandate.max_position_pct),
  );
  const [maxGross, setMaxGross] = useState(String(agent.mandate.max_gross_pct));
  const [maxDailyLoss, setMaxDailyLoss] = useState(
    String(agent.mandate.max_daily_loss_pct),
  );
  const [maxTrades, setMaxTrades] = useState(
    String(agent.mandate.max_trades_per_day),
  );
  const [roleCreateOpen, setRoleCreateOpen] = useState(false);
  const [playbookCreateOpen, setPlaybookCreateOpen] = useState(false);
  // 换角色时后端可能刚按预设带出订阅：先把回执显示出来再关窗（item 137）。
  const [receipt, setReceipt] = useState<AgentSubscriptionPreset | null>(null);
  const mutation = useUpdateMyAgent();

  // 每次打开都从干净状态开始：上一次的「已订阅 N 条」回执照不应留在这一次。
  useEffect(() => {
    if (open) setReceipt(null);
  }, [open]);

  // key 必须带 "active"：`["strategy","roles"]` / `["strategy","playbooks"]` 是「全部可见」的
  // 缓存（角色表单 / 我的角色 / 我的打法用），同一个 key 挂两种 queryFn 会按谁先挂载返回不同集合。
  const roles = useQuery({
    queryKey: ["strategy", "roles", "active"],
    queryFn: () => listRoles({ status: "active" }),
    staleTime: 30_000,
  });
  // 打法下拉不再写死 `status=active`（item 119）：草稿打法也能绑定，可见性由后端按当前
  // 用户算；`["strategy","playbooks"]` 就是「全部可见」的约定缓存。
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: () => listPlaybooks(),
    staleTime: 60_000,
  });

  const roleOptions = (roles.data?.fact?.items ?? []).map((item) => ({
    value: item.name,
    label: item.name,
    hint: strategyOwnershipLabel(item),
  }));
  const playbookChoices = (playbooks.data?.fact?.items ?? []).flatMap((item) =>
    item.id == null ? [] : [{ id: item.id, name: item.name, hint: item.key }],
  );
  const selectedIds = mergeSelectedIds(additionalIds, playbookId);
  // 单票不能大于总仓：后端也会 422（agent.mandate_inconsistent），这里先挡一次，
  // 免得点了保存才看到红字。非数字（清空再输入）不算越界，交给后端按 min/max 报。
  const positionExceedsGross =
    maxPosition.trim() !== "" &&
    maxGross.trim() !== "" &&
    Number.isFinite(Number(maxPosition)) &&
    Number.isFinite(Number(maxGross)) &&
    Number(maxPosition) > Number(maxGross);

  const submit = () => {
    const num = (value: string) => {
      const parsed = Number(value);
      return Number.isFinite(parsed) ? parsed : undefined;
    };
    mutation.mutate(
      {
        agentId: agent.agent_id,
        input: {
          name: name.trim() || undefined,
          role,
          playbook_id: playbookId,
          additional_playbook_ids: withoutMain(additionalIds, playbookId),
          max_position_pct: num(maxPosition),
          max_gross_pct: num(maxGross),
          max_daily_loss_pct: num(maxDailyLoss),
          max_trades_per_day: num(maxTrades),
        },
      },
      {
        onSuccess: (data) => {
          const preset = data.subscription_preset;
          if (preset && preset.applied.length > 0) {
            setReceipt(preset);
            return;
          }
          onOpenChange(false);
        },
      },
    );
  };

  return (
    <>
      <Dialog open={open} onOpenChange={onOpenChange}>
        <DialogContent className="max-h-[85vh] overflow-auto">
          <DialogHeader>
            <DialogTitle>编辑 {agent.name}</DialogTitle>
          </DialogHeader>
          <div className="space-y-3">
            <div className="space-y-2">
              <Label htmlFor="edit-name">名字</Label>
              <Input
                id="edit-name"
                value={name}
                onChange={(event) => setName(event.target.value)}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>角色</Label>
                <Button
                  type="button"
                  size="sm"
                  variant="link"
                  className="h-auto px-0"
                  onClick={() => setRoleCreateOpen(true)}
                >
                  新建角色
                </Button>
              </div>
              <Picker
                value={role}
                onChange={setRole}
                options={roleOptions}
                placeholder={roles.isPending ? "加载中…" : "选择角色"}
              />
            </div>
            <div className="space-y-1.5">
              <div className="flex items-center justify-between">
                <Label>打法</Label>
                <div className="flex items-center gap-3">
                  <Button
                    type="button"
                    size="sm"
                    variant="link"
                    className="h-auto px-0"
                    onClick={() => {
                      setPlaybookId(null);
                      setAdditionalIds([]);
                    }}
                    disabled={selectedIds.length === 0}
                  >
                    清空
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="link"
                    className="h-auto px-0"
                    onClick={() => setPlaybookCreateOpen(true)}
                  >
                    新建打法
                  </Button>
                </div>
              </div>
              <PlaybookMultiSelect
                choices={playbookChoices}
                mainId={playbookId}
                selectedIds={selectedIds}
                onMainChange={setPlaybookId}
                onSelectedChange={(ids) =>
                  setAdditionalIds(withoutMain(ids, playbookId))
                }
              />
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-2">
                <Label htmlFor="edit-position">单票上限（0–1）</Label>
                <Input
                  id="edit-position"
                  value={maxPosition}
                  onChange={(event) => setMaxPosition(event.target.value)}
                  inputMode="decimal"
                  aria-invalid={positionExceedsGross}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="edit-gross">总仓上限（0–1）</Label>
                <Input
                  id="edit-gross"
                  value={maxGross}
                  onChange={(event) => setMaxGross(event.target.value)}
                  inputMode="decimal"
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="edit-daily-loss">日亏熔断（0–1）</Label>
                <Input
                  id="edit-daily-loss"
                  value={maxDailyLoss}
                  onChange={(event) => setMaxDailyLoss(event.target.value)}
                  inputMode="decimal"
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="edit-trades">每日最大笔数</Label>
                <Input
                  id="edit-trades"
                  value={maxTrades}
                  onChange={(event) => setMaxTrades(event.target.value)}
                  inputMode="numeric"
                />
              </div>
            </div>
            <ErrorLine error={mutation.error} />
            {receipt ? (
              <Alert>
                <Check className="size-4" />
                <AlertDescription>
                  已按「{receipt.role}」订阅 {receipt.applied.length} 条，可在订阅页继续增删。
                </AlertDescription>
              </Alert>
            ) : null}
          </div>
          <DialogFooter>
            <Button
              variant="ghost"
              onClick={() => {
                setName(agent.name);
                setRole(agent.role);
                setPlaybookId(agent.playbook_id ?? null);
                setAdditionalIds(agent.additional_playbook_ids ?? []);
                setMaxPosition(String(agent.mandate.max_position_pct));
                setMaxGross(String(agent.mandate.max_gross_pct));
                setMaxDailyLoss(String(agent.mandate.max_daily_loss_pct));
                setMaxTrades(String(agent.mandate.max_trades_per_day));
                setReceipt(null);
              }}
            >
              重置
            </Button>
            <Button
              onClick={receipt ? () => onOpenChange(false) : submit}
              disabled={mutation.isPending || !name.trim() || positionExceedsGross}
            >
              {mutation.isPending ? "保存中…" : receipt ? "完成" : "保存"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <RoleCreateDialog
        open={roleCreateOpen}
        onOpenChange={setRoleCreateOpen}
        onCreated={async (created) => {
          await roles.refetch();
          setRole(created);
        }}
      />
      <PlaybookCreateDialog
        open={playbookCreateOpen}
        onOpenChange={setPlaybookCreateOpen}
        onCreated={async (created) => {
          await playbooks.refetch();
          const createdId = created.id;
          if (createdId == null) return;
          setAdditionalIds((current) =>
            current.includes(createdId) ? current : [...current, createdId],
          );
        }}
      />
    </>
  );
}

/** 绑定 / 换引擎：选一个 CLI → 发配对码 → 本机 listener 用它换 key。 */
export function BindEngineDialog({
  agent,
  open,
  onOpenChange,
}: {
  agent: MyAgent;
  open: boolean;
  onOpenChange: (next: boolean) => void;
}) {
  const [engine, setEngine] = useState<AgentEngine>(
    (agent.engine as AgentEngine | null) ?? "claude",
  );
  const [issued, setIssued] = useState<PairingCodeResult | null>(null);
  const mutation = useIssuePairingCode(agent.agent_id);

  const command = issued
    ? `python -m app.agent.listener --base-url <platform> --pair ${issued.code} --cli ${engine}`
    : "";

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setIssued(null);
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>绑定引擎 · {agent.name}</DialogTitle>
          <DialogDescription>
            旧凭据在配对成功时自动失效
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <div className="space-y-2">
            <Label>执行端</Label>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
              {AGENT_ENGINES.map((item) => (
                <Button
                  key={item.value}
                  type="button"
                  variant={engine === item.value ? "default" : "outline"}
                  size="sm"
                  className="justify-start"
                  onClick={() => setEngine(item.value)}
                  title={item.hint}
                >
                  {item.label}
                </Button>
              ))}
            </div>
          </div>
          {issued ? (
            <div className="space-y-2 rounded-md border bg-muted/40 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-sm">{issued.code}</span>
                <CopyButton value={issued.code} label="复制配对码" />
              </div>
              <p className="text-xs text-muted-foreground">24h 内有效</p>
              <div className="flex items-start gap-2">
                <code className="min-w-0 flex-1 break-all rounded bg-background p-2 font-mono text-[11px]">
                  {command}
                </code>
                <CopyButton value={command} />
              </div>
            </div>
          ) : null}
          <ErrorLine error={mutation.error} />
        </div>
        <DialogFooter>
          <Button
            onClick={() =>
              mutation.mutate({ engine }, { onSuccess: setIssued })
            }
            disabled={mutation.isPending}
          >
            {mutation.isPending
              ? "生成中…"
              : issued
                ? "重新生成"
                : "生成配对码"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** 历史表现：表名 → 人话。没登记的表直接显示表名，不猜。 */
const HISTORY_LABEL: Record<string, string> = {
  agent_record: "复盘",
  run_record: "运行",
  oms_order: "委托",
  contest_entry: "比赛",
  note: "笔记",
  plan: "计划",
  watch_item: "自选",
  agenda_item: "议程",
  desk: "工作台",
  chat_message: "消息",
  chat_room_member: "群成员",
  agent_conversation: "对话",
  risk_breaker: "风控记录",
};

/** 删除后果按预检结果写：有历史 → 说清保留哪些、还能查；没历史 → 说清彻底移除。 */
function DeleteConsequence({
  preview,
}: {
  preview: { has_history: boolean; counts: Record<string, number> } | undefined;
}) {
  if (preview === undefined) {
    return "删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。";
  }
  if (!preview.has_history) {
    return "删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。它还没有任何历史记录，这次会彻底移除，名字可以再用。";
  }
  const parts = Object.entries(preview.counts)
    .map(([table, count]) => `${HISTORY_LABEL[table] ?? table} ${count}`)
    .join(" · ");
  return `删除后该 agent 不可再配对，本地 listener 收到通知会清掉自己的目录并退出。历史会保留、仍可查看：${parts}。`;
}

/** 解绑 / 删除确认：两个动作都不可点错，文案要说清「保留什么、失去什么」。 */
export function ConfirmAgentDialog({
  agent,
  mode,
  open,
  onOpenChange,
  onDone,
}: {
  agent: MyAgent;
  mode: "unbind" | "delete";
  open: boolean;
  onOpenChange: (next: boolean) => void;
  onDone?: () => void;
}) {
  const [typed, setTyped] = useState("");
  const unbind = useUnbindMyAgent();
  const remove = useDeleteMyAgent();
  const pending = unbind.isPending || remove.isPending;
  const isDelete = mode === "delete";
  const preview = useAgentDeletePreview(agent.agent_id, isDelete);

  const run = () => {
    const mutation = isDelete ? remove : unbind;
    mutation.mutate(agent.agent_id, {
      onSuccess: () => {
        onOpenChange(false);
        onDone?.();
      },
    });
  };

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        onOpenChange(next);
        if (!next) setTyped("");
      }}
    >
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {isDelete ? `删除 ${agent.name}` : `解绑 ${agent.name} 的引擎`}
          </DialogTitle>
          <DialogDescription>
            {isDelete ? (
              <DeleteConsequence preview={preview.data} />
            ) : (
              "解绑会吊销本机全部凭据，listener 下一次心跳就会退出。记忆、笔记、计划、对话历史全部保留，换引擎重配对即可。"
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-2">
          <Label htmlFor="confirm-name">
            输入 <span className="font-mono">{agent.name}</span> 确认
          </Label>
          <Input
            id="confirm-name"
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            placeholder={agent.name}
          />
          <ErrorLine error={isDelete ? remove.error : unbind.error} />
        </div>
        <DialogFooter>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            取消
          </Button>
          <Button
            variant="destructive"
            onClick={run}
            disabled={pending || typed.trim() !== agent.name}
          >
            {pending ? "处理中…" : isDelete ? "删除" : "解绑"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
