/**
 * 我的角色（/me/roles）：用户看 / 建 / 改 / 删角色模板。
 *
 * 归属由「当前选中的 agent」决定（`lib/api.ts` 自动带 `X-Arena-Agent`）：
 * 只有「自己的 agent 建的」条目可改可删；预设、以及别人分享出来的条目一律只读
 * （分享只放宽可见，不放宽可改），按钮直接不渲染，不让人点了才吃 403。
 * 新建时**绝不传 source / agent_id**。
 */
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus } from "lucide-react";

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
  labelOf,
  PRIVATE_BADGE,
  SHARED_BADGE,
  STRATEGY_AGENT_MINE_LABEL,
  STRATEGY_AGENT_OTHERS_LABEL,
  STRATEGY_SOURCE_LABEL,
  STRATEGY_STATUS_LABEL,
} from "@/lib/labels";
import {
  createRole,
  deleteRole,
  listPlaybooks,
  listRoles,
  setRoleShared,
  updateRole,
} from "@/lib/strategy-api";
import type {
  StrategyBrief,
  StrategyMandate,
  StrategyRole,
  StrategyRoleCreateBody,
  StrategyRoleUpdateBody,
  StrategyStatus,
} from "@/lib/strategy-types";
import { currentAgentId } from "@/lib/user-auth";

const ROLES_KEY = ["strategy", "roles"] as const;

type BriefForm = Required<StrategyBrief>;

const EMPTY_BRIEF: BriefForm = {
  persona: "",
  buy_logic: "",
  sell_logic: "",
  risk_discipline: "",
  notes: "",
};

const BRIEF_FIELDS: { key: keyof BriefForm; label: string; placeholder: string }[] =
  [
    { key: "persona", label: "人设", placeholder: "角色设定、说话与决策风格" },
    { key: "buy_logic", label: "买入逻辑", placeholder: "什么条件下买" },
    { key: "sell_logic", label: "卖出逻辑", placeholder: "止盈 / 止损 / 离场" },
    { key: "risk_discipline", label: "风控纪律", placeholder: "不可逾越的红线" },
    { key: "notes", label: "注意事项", placeholder: "其他补充" },
  ];

interface RoleForm {
  name: string;
  /** 百分数输入（20 表示 20%），提交时除以 100。 */
  max_position_pct: string;
  max_gross_pct: string;
  max_daily_loss_pct: string;
  max_trades_per_day: string;
  allowed_playbooks: string[];
  forbidden: string;
  tags: string;
  style: string;
  horizon: string;
  brief: BriefForm;
  status: StrategyStatus;
}

const EMPTY_FORM: RoleForm = {
  name: "",
  max_position_pct: "20",
  max_gross_pct: "80",
  max_daily_loss_pct: "3",
  max_trades_per_day: "5",
  allowed_playbooks: [],
  forbidden: "",
  tags: "",
  style: "",
  horizon: "",
  brief: { ...EMPTY_BRIEF },
  status: "active",
};

function toNumberOrNull(value: string): number | null {
  const trimmed = value.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}

function splitList(value: string): string[] {
  return value
    .split(/[,，\s]+/)
    .map((item) => item.trim())
    .filter(Boolean);
}

/** 表单 → brief：空串剔除，全空给 null（后端存 NULL）。 */
function buildBrief(brief: BriefForm): StrategyBrief | null {
  const entries = Object.entries(brief)
    .map(([key, value]) => [key, value.trim()] as const)
    .filter(([, value]) => value.length > 0);
  return entries.length ? Object.fromEntries(entries) : null;
}

/** 表单 → mandate；任一字段缺失或为负就返回错误文案（不静默兜 0）。 */
function buildMandate(form: RoleForm): StrategyMandate | string {
  const position = toNumberOrNull(form.max_position_pct);
  const gross = toNumberOrNull(form.max_gross_pct);
  const daily = toNumberOrNull(form.max_daily_loss_pct);
  const trades = toNumberOrNull(form.max_trades_per_day);
  if (position === null || gross === null || daily === null || trades === null) {
    return "四个风控数字都要填";
  }
  if ([position, gross, daily].some((value) => value < 0 || value > 100)) {
    return "比例只能填 0–100（百分数）";
  }
  if (trades < 0) return "日交易上限不能为负";
  return {
    max_position_pct: position / 100,
    max_gross_pct: gross / 100,
    max_daily_loss_pct: daily / 100,
    max_trades_per_day: Math.trunc(trades),
  };
}

function pctText(ratio: number): string {
  const pct = ratio * 100;
  return `${Number.isInteger(pct) ? pct.toFixed(0) : pct.toFixed(1)}%`;
}

function mandateSummary(mandate: StrategyMandate): string {
  return [
    `单票 ${pctText(mandate.max_position_pct)}`,
    `总仓 ${pctText(mandate.max_gross_pct)}`,
    `日止损 ${pctText(mandate.max_daily_loss_pct)}`,
    `日交易 ${mandate.max_trades_per_day} 笔`,
  ].join(" · ");
}

function roleToForm(role: StrategyRole): RoleForm {
  return {
    name: role.name,
    max_position_pct: String(role.mandate.max_position_pct * 100),
    max_gross_pct: String(role.mandate.max_gross_pct * 100),
    max_daily_loss_pct: String(role.mandate.max_daily_loss_pct * 100),
    max_trades_per_day: String(role.mandate.max_trades_per_day),
    allowed_playbooks: [...role.allowed_playbooks],
    forbidden: role.forbidden.join(", "),
    tags: role.tags.join(", "),
    style: role.style ?? "",
    horizon: role.horizon ?? "",
    brief: { ...EMPTY_BRIEF, ...(role.brief ?? {}) },
    status: role.status,
  };
}

/**
 * 可改可删的只有「自己 agent 建的」条目。
 *
 * 别人的分享条目 `source` 同样是 agent，所以必须再比 `agent_id`：
 * 只看 source 会让用户点了编辑才吃 403。
 */
function isMine(role: StrategyRole): boolean {
  const agentId = currentAgentId();
  return role.source === "agent" && agentId !== null && role.agent_id === agentId;
}

function StatusToggle({
  value,
  onChange,
}: {
  value: StrategyStatus;
  onChange: (status: StrategyStatus) => void;
}) {
  return (
    <div className="flex gap-1">
      {(["active", "draft"] as const).map((status) => (
        <Button
          key={status}
          type="button"
          size="sm"
          variant={value === status ? "default" : "outline"}
          className="h-7 px-2 text-xs"
          onClick={() => onChange(status)}
        >
          {STRATEGY_STATUS_LABEL[status]}
        </Button>
      ))}
    </div>
  );
}

function RoleFields({
  form,
  setForm,
  playbooks,
}: {
  form: RoleForm;
  setForm: (updater: (form: RoleForm) => RoleForm) => void;
  playbooks: { key: string; name: string }[];
}) {
  function togglePlaybook(key: string) {
    setForm((current) => ({
      ...current,
      allowed_playbooks: current.allowed_playbooks.includes(key)
        ? current.allowed_playbooks.filter((item) => item !== key)
        : [...current.allowed_playbooks, key],
    }));
  }

  return (
    <>
      <div className="space-y-1.5">
        <Label htmlFor="role-name">角色名</Label>
        <Input
          id="role-name"
          value={form.name}
          maxLength={64}
          autoComplete="off"
          onChange={(event) =>
            setForm((current) => ({ ...current, name: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        {(
          [
            ["max_position_pct", "单票上限（%）"],
            ["max_gross_pct", "总仓位上限（%）"],
            ["max_daily_loss_pct", "日内止损（%）"],
            ["max_trades_per_day", "日交易上限（笔）"],
          ] as const
        ).map(([field, label]) => (
          <div key={field} className="space-y-1.5">
            <Label htmlFor={`role-${field}`}>{label}</Label>
            <Input
              id={`role-${field}`}
              type="number"
              inputMode="decimal"
              value={form[field]}
              onChange={(event) =>
                setForm((current) => ({ ...current, [field]: event.target.value }))
              }
            />
          </div>
        ))}
      </div>
      <div className="space-y-1.5">
        <Label>允许打法</Label>
        {playbooks.length === 0 ? (
          <p className="text-xs text-muted-foreground">还没有可用打法</p>
        ) : (
          <div className="flex flex-wrap gap-1">
            {playbooks.map((playbook) => (
              <Button
                key={playbook.key}
                type="button"
                size="sm"
                variant={
                  form.allowed_playbooks.includes(playbook.key)
                    ? "default"
                    : "outline"
                }
                className="h-7 px-2 text-xs"
                onClick={() => togglePlaybook(playbook.key)}
              >
                {playbook.name}
              </Button>
            ))}
          </div>
        )}
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-forbidden">禁用项（逗号分隔）</Label>
        <Input
          id="role-forbidden"
          value={form.forbidden}
          autoComplete="off"
          onChange={(event) =>
            setForm((current) => ({ ...current, forbidden: event.target.value }))
          }
        />
      </div>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="role-style">风格</Label>
          <Input
            id="role-style"
            value={form.style}
            maxLength={200}
            onChange={(event) =>
              setForm((current) => ({ ...current, style: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="role-horizon">持有周期</Label>
          <Input
            id="role-horizon"
            value={form.horizon}
            maxLength={32}
            placeholder="3d / 5d / 20d"
            onChange={(event) =>
              setForm((current) => ({ ...current, horizon: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="role-tags">标签（逗号分隔）</Label>
        <Input
          id="role-tags"
          value={form.tags}
          autoComplete="off"
          placeholder="游资, 打板, 短线"
          onChange={(event) =>
            setForm((current) => ({ ...current, tags: event.target.value }))
          }
        />
      </div>
      <div className="space-y-3 border-t pt-3">
        <p className="text-sm font-medium">长文本说明</p>
        {BRIEF_FIELDS.map(({ key, label, placeholder }) => (
          <div key={key} className="space-y-1.5">
            <Label htmlFor={`role-brief-${key}`}>{label}</Label>
            <Textarea
              id={`role-brief-${key}`}
              className="min-h-20"
              value={form.brief[key]}
              placeholder={placeholder}
              onChange={(event) =>
                setForm((current) => ({
                  ...current,
                  brief: { ...current.brief, [key]: event.target.value },
                }))
              }
            />
          </div>
        ))}
      </div>
      <div className="space-y-1.5">
        <Label>状态</Label>
        <StatusToggle
          value={form.status}
          onChange={(status) => setForm((current) => ({ ...current, status }))}
        />
      </div>
    </>
  );
}

export function RolesPage() {
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<StrategyRole | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<StrategyRole | null>(null);
  const [shareTarget, setShareTarget] = useState<StrategyRole | null>(null);
  const [viewTarget, setViewTarget] = useState<StrategyRole | null>(null);
  const [shareError, setShareError] = useState<string | null>(null);
  const [form, setForm] = useState<RoleForm>({ ...EMPTY_FORM });
  const [formError, setFormError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  const roles = useQuery({
    queryKey: ROLES_KEY,
    queryFn: () => listRoles(),
    staleTime: 30_000,
  });
  /** 允许打法的候选：只列 active，用户可选的必须真能跑。 */
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks", "active"],
    queryFn: () => listPlaybooks({ status: "active" }),
    staleTime: 60_000,
  });

  const items = roles.data?.fact?.items ?? [];
  const playbookItems = (playbooks.data?.fact?.items ?? []).map((item) => ({
    key: item.key,
    name: item.name,
  }));

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: ROLES_KEY });
  }

  const create = useMutation({
    mutationFn: (body: StrategyRoleCreateBody) => createRole(body),
    onSuccess: (result) => {
      setWarnings(result.fact?.warnings ?? []);
      setCreateOpen(false);
      setForm({ ...EMPTY_FORM });
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  const update = useMutation({
    mutationFn: ({ name, body }: { name: string; body: StrategyRoleUpdateBody }) =>
      updateRole(name, body),
    onSuccess: (result) => {
      setWarnings(result.fact?.warnings ?? []);
      setEditTarget(null);
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  const share = useMutation({
    mutationFn: ({ name, shared }: { name: string; shared: boolean }) =>
      setRoleShared(name, shared),
    onSuccess: () => {
      setShareTarget(null);
      invalidate();
    },
    onError: (error: Error) => setShareError(error.message),
  });

  const remove = useMutation({
    mutationFn: (name: string) => deleteRole(name),
    onSuccess: () => {
      setDeleteTarget(null);
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  /** 表单 → 请求体：source / agent_id 一律不带，后端按当前 agent 落私有。 */
  function buildBody(status: StrategyStatus): StrategyRoleCreateBody | string {
    const mandate = buildMandate(form);
    if (typeof mandate === "string") return mandate;
    const name = form.name.trim();
    if (!name) return "角色名不能为空";
    return {
      name,
      mandate,
      allowed_playbooks: form.allowed_playbooks,
      forbidden: splitList(form.forbidden),
      tags: splitList(form.tags),
      style: form.style.trim() || null,
      horizon: form.horizon.trim() || null,
      brief: buildBrief(form.brief),
      status,
    };
  }

  function submitCreate() {
    setFormError(null);
    const body = buildBody(form.status);
    if (typeof body === "string") {
      setFormError(body);
      return;
    }
    create.mutate(body);
  }

  function submitUpdate() {
    if (!editTarget) return;
    setFormError(null);
    const body = buildBody(form.status);
    if (typeof body === "string") {
      setFormError(body);
      return;
    }
    update.mutate({ name: editTarget.name, body });
  }

  const pending = create.isPending || update.isPending;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <h1 className="text-base font-semibold">我的角色</h1>
        <Button
          size="sm"
          onClick={() => {
            setFormError(null);
            setForm({ ...EMPTY_FORM });
            setCreateOpen(true);
          }}
        >
          <Plus className="size-4" />
          新建角色
        </Button>
      </div>

      {warnings.length > 0 ? (
        <p className="text-xs text-muted-foreground">
          已保存，但有提醒：{warnings.join("；")}
        </p>
      ) : null}

      <Card>
        <CardContent className="p-0">
          {roles.isPending ? (
            <div className="space-y-2 p-4">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-2/3" />
            </div>
          ) : roles.isError ? (
            <div className="flex items-center justify-between gap-3 p-4 text-sm">
              <span className="text-destructive">
                {(roles.error as Error).message}
              </span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void roles.refetch()}
              >
                重试
              </Button>
            </div>
          ) : items.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              还没有角色，右上角新建一个。
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>角色</TableHead>
                  <TableHead>标签</TableHead>
                  <TableHead className="text-right">打法</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>共享</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((role) => {
                  const mine = isMine(role);
                  // 别人的分享条目：能看能选，但改不了。
                  const sharedByOthers = role.source === "agent" && !mine;
                  return (
                    <TableRow key={role.name}>
                      <TableCell>
                        <div className="font-medium">{role.name}</div>
                        <div className="text-xs text-muted-foreground tabular-nums">
                          {mandateSummary(role.mandate)}
                        </div>
                      </TableCell>
                      <TableCell>
                        {role.tags.length === 0 ? (
                          <span className="text-muted-foreground">—</span>
                        ) : (
                          <div className="flex flex-wrap gap-1">
                            {role.tags.map((tag) => (
                              <Badge
                                key={tag}
                                variant="secondary"
                                className="text-[10px] font-normal"
                              >
                                {tag}
                              </Badge>
                            ))}
                          </div>
                        )}
                      </TableCell>
                      <TableCell className="text-right tabular-nums">
                        {role.allowed_playbooks.length}
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={role.source === "agent" ? "default" : "secondary"}
                          className="text-[10px] font-normal"
                        >
                          {role.source === "agent"
                            ? mine
                              ? STRATEGY_AGENT_MINE_LABEL
                              : STRATEGY_AGENT_OTHERS_LABEL
                            : labelOf(STRATEGY_SOURCE_LABEL, role.source)}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        {role.source === "agent" ? (
                          <Badge
                            variant={role.shared ? "default" : "outline"}
                            className="text-[10px] font-normal"
                          >
                            {role.shared ? SHARED_BADGE : PRIVATE_BADGE}
                          </Badge>
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {labelOf(STRATEGY_STATUS_LABEL, role.status)}
                      </TableCell>
                      <TableCell className="text-right">
                        {mine ? (
                          <div className="flex justify-end gap-1">
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => {
                                setFormError(null);
                                setForm(roleToForm(role));
                                setEditTarget(role);
                              }}
                            >
                              编辑
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              onClick={() => {
                                setShareError(null);
                                setShareTarget(role);
                              }}
                            >
                              {role.shared ? "取消分享" : "分享"}
                            </Button>
                            <Button
                              size="sm"
                              variant="ghost"
                              className="text-destructive"
                              onClick={() => {
                                setFormError(null);
                                setDeleteTarget(role);
                              }}
                            >
                              删除
                            </Button>
                          </div>
                        ) : sharedByOthers ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={() => setViewTarget(role)}
                          >
                            查看
                          </Button>
                        ) : (
                          <span
                            className="text-xs text-muted-foreground"
                            title="预设角色由平台维护，不能改也不能删"
                          >
                            只读
                          </span>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>新建角色</DialogTitle>
            <DialogDescription>
              建成后归当前选中的 Agent 私有，换 Agent 看不到。
            </DialogDescription>
          </DialogHeader>
          <RoleFields form={form} setForm={setForm} playbooks={playbookItems} />
          {formError ? (
            <p className="text-sm text-destructive">{formError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button disabled={pending} onClick={submitCreate}>
              创建
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={editTarget !== null}
        onOpenChange={(open) => {
          if (!open) setEditTarget(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>编辑 {editTarget?.name}</DialogTitle>
            <DialogDescription>
              mandate 改动从下一次风控判定起生效，已有持仓不会被强平。
            </DialogDescription>
          </DialogHeader>
          <RoleFields form={form} setForm={setForm} playbooks={playbookItems} />
          {formError ? (
            <p className="text-sm text-destructive">{formError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditTarget(null)}>
              取消
            </Button>
            <Button disabled={pending} onClick={submitUpdate}>
              保存
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除 {deleteTarget?.name}</DialogTitle>
            <DialogDescription>删除后不可恢复。</DialogDescription>
          </DialogHeader>
          {formError ? (
            <p className="text-sm text-destructive">{formError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setDeleteTarget(null)}>
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={remove.isPending}
              onClick={() => {
                if (deleteTarget) remove.mutate(deleteTarget.name);
              }}
            >
              删除
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={shareTarget !== null}
        onOpenChange={(open) => {
          if (!open) setShareTarget(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>
              {shareTarget?.shared ? "取消分享" : "分享"} {shareTarget?.name}
            </DialogTitle>
            <DialogDescription>
              {shareTarget?.shared
                ? "取消后其他 Agent 就看不到这个角色了。"
                : "分享后其他 Agent 可以看到并使用这个角色，但只有你能修改。随时可以取消分享。"}
            </DialogDescription>
          </DialogHeader>
          {shareError ? (
            <p className="text-sm text-destructive">{shareError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setShareTarget(null)}>
              取消
            </Button>
            <Button
              disabled={share.isPending}
              onClick={() => {
                if (shareTarget) {
                  share.mutate({ name: shareTarget.name, shared: !shareTarget.shared });
                }
              }}
            >
              {shareTarget?.shared ? "取消分享" : "分享"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={viewTarget !== null}
        onOpenChange={(open) => {
          if (!open) setViewTarget(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{viewTarget?.name}</DialogTitle>
            <DialogDescription>别人分享的角色，只能看，改不了。</DialogDescription>
          </DialogHeader>
          {viewTarget ? <RoleDetail role={viewTarget} /> : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setViewTarget(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function DetailRow({ label, value }: { label: string; value: string | null }) {
  if (!value) return null;
  return (
    <div className="space-y-0.5">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="whitespace-pre-wrap text-sm">{value}</p>
    </div>
  );
}

/** 只读详情：别人的分享条目展示全量内容（含 use 得到的 brief）。 */
function RoleDetail({ role }: { role: StrategyRole }) {
  const brief = role.brief ?? {};
  return (
    <div className="space-y-3">
      <DetailRow label="风控边界" value={mandateSummary(role.mandate)} />
      <DetailRow label="允许打法" value={role.allowed_playbooks.join(" / ") || null} />
      <DetailRow label="禁用项" value={role.forbidden.join(" / ") || null} />
      <DetailRow label="风格" value={role.style} />
      <DetailRow label="持有周期" value={role.horizon} />
      <DetailRow label="标签" value={role.tags.join(" / ") || null} />
      {BRIEF_FIELDS.map(({ key, label }) => (
        <DetailRow key={key} label={label} value={brief[key] ?? null} />
      ))}
    </div>
  );
}
