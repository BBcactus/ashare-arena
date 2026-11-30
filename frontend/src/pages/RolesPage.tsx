import { PageHeader } from "@/components/layout/page-header";
import { PendingConfigRequestsSection } from "@/components/config-requests/pending-config-requests-section";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * 我的角色（/me/roles）：用户看 / 建 / 改 / 删角色模板。
 *
 * 角色是**用户私有**资源：同一用户名下所有 agent 都能选用，换用户登录看不到；
 * `visibility=public` 时其他登录用户只读可选。可改可删只看后端给的 `can_edit`
 * （按 user 归属算好），前端不自己比 agent_id。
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
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { AiDraftBox } from "@/components/strategy/ai-draft-box";
import {
  BRIEF_FIELDS,
  buildRoleBody,
  EMPTY_ROLE_FORM,
  RoleFields,
  roleToForm,
  type RoleForm,
} from "@/components/strategy/role-form";
import {
  labelOf,
  PRIVATE_BADGE,
  PUBLIC_BADGE,
  STRATEGY_STATUS_LABEL,
} from "@/lib/labels";
import { strategyOwnershipLabel } from "@/lib/strategy-ownership";
import {
  aiDraftRole,
  createRole,
  deleteRole,
  listPlaybooks,
  listRoles,
  updateRole,
} from "@/lib/strategy-api";
import type {
  StrategyMandate,
  StrategyRole,
  StrategyRoleCreateBody,
  StrategyRoleUpdateBody,
} from "@/lib/strategy-types";

const ROLES_KEY = ["strategy", "roles"] as const;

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

function visibilityLabel(role: StrategyRole): string {
  if (role.source === "preset") return PUBLIC_BADGE;
  return role.visibility === "public" ? PUBLIC_BADGE : PRIVATE_BADGE;
}

export function RolesPage() {
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<StrategyRole | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<StrategyRole | null>(null);
  const [viewTarget, setViewTarget] = useState<StrategyRole | null>(null);
  const [form, setForm] = useState<RoleForm>({ ...EMPTY_ROLE_FORM });
  const [formError, setFormError] = useState<string | null>(null);
  const [warnings, setWarnings] = useState<string[]>([]);

  const roles = useQuery({
    queryKey: ROLES_KEY,
    queryFn: () => listRoles(),
    staleTime: 30_000,
  });
  /**
   * 允许打法的候选：当前用户可见的全部打法（预设 + 自己的 + 他人 public），不按
   * status 过滤——自己新建但还没启用的草稿也要能选，列表里标「草稿」。
   */
  const playbooks = useQuery({
    queryKey: ["strategy", "playbooks"],
    queryFn: () => listPlaybooks(),
    staleTime: 60_000,
  });

  const items = roles.data?.fact?.items ?? [];
  const playbookItems = (playbooks.data?.fact?.items ?? []).map((item) => ({
    key: item.key,
    name: item.name,
    source: item.source,
    can_edit: item.can_edit,
    status: item.status,
  }));

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: ROLES_KEY });
  }

  const create = useMutation({
    mutationFn: (body: StrategyRoleCreateBody) => createRole(body),
    onSuccess: (result) => {
      setWarnings(result.fact?.warnings ?? []);
      setCreateOpen(false);
      setForm({ ...EMPTY_ROLE_FORM });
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

  const remove = useMutation({
    mutationFn: (name: string) => deleteRole(name),
    onSuccess: () => {
      setDeleteTarget(null);
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  if (playbooks.isError)
    return (
      <div className="space-y-4">
        <PageHeader title="我的角色" />
        <ErrorState
          message={playbooks.error?.message}
          onRetry={() => void playbooks.refetch()}
        />
      </div>
    );
  function submitCreate() {
    setFormError(null);
    const body = buildRoleBody(form);
    if (typeof body === "string") {
      setFormError(body);
      return;
    }
    create.mutate(body);
  }

  function submitUpdate() {
    if (!editTarget) return;
    setFormError(null);
    const body = buildRoleBody(form);
    if (typeof body === "string") {
      setFormError(body);
      return;
    }
    update.mutate({ name: editTarget.name, body });
  }

  const pending = create.isPending || update.isPending;

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>我的角色</>}
        actions={
          <>
            <Button
              size="sm"
              onClick={() => {
                setFormError(null);
                setForm({ ...EMPTY_ROLE_FORM });
                setCreateOpen(true);
              }}
            >
              <Plus />
              新建角色
            </Button>
          </>
        }
      />

      <PendingConfigRequestsSection hideWhenEmpty />

      {warnings.length > 0 ? (
        <p className="text-xs text-muted-foreground">
          已保存，但有提醒：{warnings.join("；")}
        </p>
      ) : null}

      <Card>
        <CardContent><div className="-mx-4 -mb-4">
          {roles.isPending ? (
            <div className="space-y-2 p-4">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-2/3" />
            </div>
          ) : roles.isError ? (
            <ErrorState message={roles.error.message} onRetry={() => void roles.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message="还没有角色" action={<Button size="sm" variant="outline" onClick={() => setCreateOpen(true)}>新建角色</Button>} />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>角色</TableHead>
                  <TableHead>标签</TableHead>
                  <TableHead className="text-right tabular-nums">打法</TableHead>
                  <TableHead>归属</TableHead>
                  <TableHead>可见性</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((role) => (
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
                        variant={role.can_edit ? "default" : "secondary"}
                        className="text-[10px] font-normal"
                      >
                        {strategyOwnershipLabel(role)}
                      </Badge>
                    </TableCell>
                    <TableCell>
                      <Badge
                        variant={role.visibility === "public" ? "default" : "outline"}
                        className="text-[10px] font-normal"
                      >
                        {visibilityLabel(role)}
                      </Badge>
                    </TableCell>
                    <TableCell className="text-xs text-muted-foreground">
                      {labelOf(STRATEGY_STATUS_LABEL, role.status)}
                    </TableCell>
                    <TableCell className="text-right tabular-nums">
                      {role.can_edit ? (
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
                            className="text-destructive"
                            onClick={() => {
                              setFormError(null);
                              setDeleteTarget(role);
                            }}
                          >
                            删除
                          </Button>
                        </div>
                      ) : (
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={() => setViewTarget(role)}
                        >
                          查看
                        </Button>
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>新建角色</DialogTitle>
            <DialogDescription>
              角色归当前用户私有；同一用户名下所有 agent 都能用，换用户登录看不到。
              公开后其他登录用户只读选用，不能修改。
            </DialogDescription>
          </DialogHeader>
          <AiDraftBox
            placeholder="一句话描述角色，如「稳健低吸，只做主线回踩」"
            onGenerate={async (prompt) => {
              const result = await aiDraftRole(prompt);
              if (!result.fact?.draft) throw new Error("模型没有返回角色草稿");
              setForm(roleToForm(result.fact.draft));
              return result.fact.warnings ?? [];
            }}
          />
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
          <AiDraftBox
            placeholder="一句话描述改成什么样，如「更保守，日亏 1% 熔断」"
            onGenerate={async (prompt) => {
              const result = await aiDraftRole(prompt);
              if (!result.fact?.draft) throw new Error("模型没有返回角色草稿");
              setForm(roleToForm(result.fact.draft));
              return result.fact.warnings ?? [];
            }}
          />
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
            <DialogDescription>
              删除后不可恢复；已选它的 agent 会回到默认风控。
            </DialogDescription>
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
        open={viewTarget !== null}
        onOpenChange={(open) => {
          if (!open) setViewTarget(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{viewTarget?.name}</DialogTitle>
            <DialogDescription>
              {viewTarget?.source === "preset"
                ? "平台内置角色，只能看，改不了。"
                : "公开角色，只能看；选用到自己的 agent 后按原样执行。"}
            </DialogDescription>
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

/** 只读详情：公开 / 内置角色展示全量内容。 */
function RoleDetail({ role }: { role: StrategyRole }) {
  const brief = role.brief ?? {};
  return (
    <div className="space-y-3">
      <DetailRow
        label="可见性"
        value={role.source === "preset" ? "公开" : visibilityLabel(role)}
      />
      <DetailRow label="风控边界" value={mandateSummary(role.mandate)} />
      <DetailRow label="允许打法" value={role.allowed_playbooks.join(" / ") || null} />
      <DetailRow label="禁用项" value={role.forbidden.join(" / ") || null} />
      <DetailRow label="风格" value={role.style} />
      <DetailRow label="持有周期" value={role.horizon} />
      <DetailRow label="标签" value={role.tags.join(" / ") || null} />
      <DetailRow
        label="预设订阅"
        value={(role.preset_subscriptions ?? []).join(" / ") || null}
      />
      {BRIEF_FIELDS.map(({ key, label }) => (
        <DetailRow key={key} label={label} value={brief[key] ?? null} />
      ))}
    </div>
  );
}
