import { PageHeader } from "@/components/layout/page-header";
import { EmptyState, ErrorState } from "@/components/market/data-state";
/**
 * 我的打法（/me/playbooks）：用户看 / 建 / 改 / 删打法模板。
 *
 * 模板是声明式 JSONB，表单单把常用规则（风格、买卖、仓位、止损止盈、场景、
 * 风控）拆成字段，未知键原样保留。新建/编辑都支持 AI 生成草稿，确认后才落库。
 *
 * 打法与角色同一套口径：**归当前用户私有**（同一用户名下所有 agent 都能选用，
 * 换用户登录看不到）；`visibility=public` 后其他登录用户只读可选。可改可删只看
 * 后端给的 `can_edit`，前端不自己猜归属；预设与别人的公开条目只读。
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
import { Textarea } from "@/components/ui/textarea";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { AiDraftBox } from "@/components/strategy/ai-draft-box";
import { PlaybookCreateDialog } from "@/components/strategy/create-dialogs";
import {
  aiDraftPlaybook,
  deletePlaybook,
  getPlaybook,
  listPlaybookVersions,
  listPlaybooks,
  setPlaybookShared,
  updatePlaybook,
} from "@/lib/strategy-api";
import { formatTime } from "@/lib/format";
import {
  buildPlaybookTemplate,
  draftToPlaybookForm,
  EMPTY_PLAYBOOK_FORM,
  PlaybookFields,
  playbookToForm,
  type PlaybookForm,
} from "@/components/strategy/playbook-form";
import {
  labelOf,
  PRIVATE_BADGE,
  PUBLIC_BADGE,
  STRATEGY_STATUS_LABEL,
} from "@/lib/labels";
import { strategyOwnershipLabel } from "@/lib/strategy-ownership";
import type {
  StrategyPlaybook,
  StrategyPlaybookSummary,
  StrategyPlaybookUpdateBody,
} from "@/lib/strategy-types";
const PLAYBOOKS_KEY = ["strategy", "playbooks"] as const;

/** 可见性列：预设恒公开；自己的与别人的公开条目都显示公开/私有。 */
function visibilityLabel(playbook: StrategyPlaybookSummary): string {
  if (playbook.source === "preset") return PUBLIC_BADGE;
  return playbook.visibility === "public" ? PUBLIC_BADGE : PRIVATE_BADGE;
}

export function PlaybooksPage() {
  const queryClient = useQueryClient();
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState<StrategyPlaybook | null>(null);
  const [deleteTarget, setDeleteTarget] =
    useState<StrategyPlaybookSummary | null>(null);
  const [shareTarget, setShareTarget] =
    useState<StrategyPlaybookSummary | null>(null);
  const [shareError, setShareError] = useState<string | null>(null);
  const [viewTarget, setViewTarget] = useState<StrategyPlaybook | null>(null);
  const [form, setForm] = useState<PlaybookForm>({ ...EMPTY_PLAYBOOK_FORM });
  const [formError, setFormError] = useState<string | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [versionsKey, setVersionsKey] = useState<string | null>(null);
  const [changeReason, setChangeReason] = useState("");

  const playbooks = useQuery({
    queryKey: PLAYBOOKS_KEY,
    queryFn: () => listPlaybooks(),
    staleTime: 30_000,
  });
  const versions = useQuery({
    queryKey: ["strategy", "playbooks", "versions", versionsKey],
    queryFn: () => listPlaybookVersions(versionsKey as string),
    enabled: versionsKey !== null,
    staleTime: 0,
  });

  const items = playbooks.data?.fact?.items ?? [];
  const versionItems = versions.data?.fact?.items ?? [];
  const currentVersion = versions.data?.fact?.current_version ?? null;

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: ["strategy", "playbooks"] });
    void queryClient.invalidateQueries({ queryKey: ["strategy", "playbooks", "versions"] });
    void queryClient.invalidateQueries({ queryKey: ["strategy", "roles"] });
  }

  const update = useMutation({
    mutationFn: ({
      key,
      body,
    }: {
      key: string;
      body: StrategyPlaybookUpdateBody;
    }) => updatePlaybook(key, body),
    onSuccess: () => {
      setEditTarget(null);
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  const share = useMutation({
    mutationFn: ({ key, shared }: { key: string; shared: boolean }) =>
      setPlaybookShared(key, shared),
    onSuccess: () => {
      setShareTarget(null);
      invalidate();
    },
    onError: (error: Error) => setShareError(error.message),
  });

  const remove = useMutation({
    mutationFn: (key: string) => deletePlaybook(key),
    onSuccess: () => {
      setDeleteTarget(null);
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

  async function openEdit(playbook: StrategyPlaybookSummary) {
    setFormError(null);
    setLoadingDetail(true);
    try {
      const result = await getPlaybook(playbook.key);
      const full = result.fact?.playbook;
      if (!full) throw new Error("打法不存在");
      setForm(playbookToForm(full));
      setEditTarget(full);
      setChangeReason("");
    } catch (error) {
      setFormError((error as Error).message);
    } finally {
      setLoadingDetail(false);
    }
  }

  /** 只读详情：别人的分享条目，全量 template 要单独取。 */
  async function openView(playbook: StrategyPlaybookSummary) {
    setFormError(null);
    setLoadingDetail(true);
    try {
      const result = await getPlaybook(playbook.key);
      const full = result.fact?.playbook;
      if (!full) throw new Error("打法不存在");
      setViewTarget(full);
    } catch (error) {
      setFormError((error as Error).message);
    } finally {
      setLoadingDetail(false);
    }
  }

  function submitUpdate() {
    if (!editTarget) return;
    setFormError(null);
    const name = form.name.trim();
    if (!name) {
      setFormError("中文名不能为空");
      return;
    }
    const template = buildPlaybookTemplate(form);
    if (typeof template === "string") {
      setFormError(template);
      return;
    }
    update.mutate({
      key: editTarget.key,
      body: {
        name,
        template,
        description: form.description.trim() || null,
        visibility: form.visibility,
        status: form.status,
        change_reason: changeReason.trim() || null,
      },
    });
  }

  return (
    <div className="space-y-4">
      <PageHeader
        title={<>我的打法</>}
        actions={
          <>
            <Button size="sm" onClick={() => setCreateOpen(true)}>
              <Plus />
              新建打法
            </Button>
          </>
        }
      />

      <Card>
        <CardContent><div className="-mx-4 -mb-4">
          {playbooks.isPending ? (
            <div className="space-y-2 p-4">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-2/3" />
            </div>
          ) : playbooks.isError ? (
            <ErrorState message={playbooks.error.message} onRetry={() => void playbooks.refetch()} />
          ) : items.length === 0 ? (
            <EmptyState message="还没有打法" action={<Button size="sm" variant="outline" onClick={() => setCreateOpen(true)}>新建打法</Button>} />
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Key</TableHead>
                  <TableHead>名称</TableHead>
                  <TableHead className="text-right tabular-nums">版本</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>可见性</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right tabular-nums">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((playbook) => {
                  const mine = playbook.can_edit;
                  const sharedByOthers = !mine && playbook.visibility === "public";
                  return (
                    <TableRow key={playbook.key}>
                      <TableCell className="font-mono text-xs">
                        {playbook.key}
                      </TableCell>
                      <TableCell>
                        <div className="font-medium">{playbook.name}</div>
                        {playbook.description ? (
                          <div className="line-clamp-1 text-xs text-muted-foreground">
                            {playbook.description}
                          </div>
                        ) : null}
                      </TableCell>
                      <TableCell className="text-right tabular-nums text-xs text-muted-foreground">
                        v{playbook.version}
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={mine ? "default" : "secondary"}
                          className="text-[10px] font-normal"
                        >
                          {strategyOwnershipLabel(playbook)}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        <Badge
                          variant={
                            playbook.visibility === "public" ? "default" : "outline"
                          }
                          className="text-[10px] font-normal"
                        >
                          {visibilityLabel(playbook)}
                        </Badge>
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {labelOf(STRATEGY_STATUS_LABEL, playbook.status)}
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-wrap items-center justify-start gap-1">
                          {mine ? (
                            <>
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={loadingDetail}
                                onClick={() => void openEdit(playbook)}
                              >
                                编辑
                              </Button>
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() => {
                                  setShareError(null);
                                  setShareTarget(playbook);
                                }}
                              >
                                {playbook.visibility === "public" ? "设为私有" : "公开"}
                              </Button>
                              <Button
                                size="sm"
                                variant="ghost"
                                className="text-destructive"
                                onClick={() => {
                                  setFormError(null);
                                  setDeleteTarget(playbook);
                                }}
                              >
                                删除
                              </Button>
                            </>
                          ) : sharedByOthers || playbook.source === "preset" ? (
                            <Button
                              size="sm"
                              variant="ghost"
                              disabled={loadingDetail}
                              onClick={() => void openView(playbook)}
                            >
                              查看
                            </Button>
                          ) : (
                            <span className="text-xs text-muted-foreground">只读</span>
                          )}
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`版本历史 ${playbook.key}`}
                            onClick={() => setVersionsKey(playbook.key)}
                          >
                            版本
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </div></CardContent>
      </Card>

      <PlaybookCreateDialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        onCreated={(playbook) => {
          invalidate();
          setForm(playbookToForm(playbook));
          setEditTarget(playbook);
        }}
      />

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
              保存后版本号 +1，引用它的角色下一次唤醒即生效。
            </DialogDescription>
          </DialogHeader>
          <AiDraftBox
            placeholder="一句话描述改成什么样，如「止盈放宽到 10%，回避 ST」"
            onGenerate={async (prompt) => {
              const result = await aiDraftPlaybook(prompt);
              if (!result.fact?.draft) throw new Error("模型没有返回打法草稿");
              setForm(draftToPlaybookForm(result.fact.draft));
              return result.fact.warnings ?? [];
            }}
          />
          <PlaybookFields form={form} setForm={setForm} keyEditable={false} />
          <div className="space-y-1">
            <label
              htmlFor="playbook-change-reason"
              className="text-xs text-muted-foreground"
            >
              变更原因（可选，随版本留档）
            </label>
            <Textarea
              id="playbook-change-reason"
              rows={2}
              maxLength={1000}
              value={changeReason}
              onChange={(event) => setChangeReason(event.target.value)}
              placeholder="为什么改这一版，如「止盈放宽到 10%」"
            />
          </div>
          {formError ? (
            <p className="text-sm text-destructive">{formError}</p>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditTarget(null)}>
              取消
            </Button>
            <Button disabled={update.isPending} onClick={submitUpdate}>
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
              删除后不可恢复；引用它的角色会少一条可选打法。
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
                if (deleteTarget) remove.mutate(deleteTarget.key);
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
              {shareTarget?.visibility === "public" ? "设为私有" : "公开"}{" "}
              {shareTarget?.name}
            </DialogTitle>
            <DialogDescription>
              {shareTarget?.visibility === "public"
                ? "设为私有后其他登录用户看不到这个打法了；你自己的 agent 照常可用。"
                : "公开后其他登录用户可以看到并选用这个打法，但只有你能修改。"}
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
                  share.mutate({
                    key: shareTarget.key,
                    shared: shareTarget.visibility !== "public",
                  });
                }
              }}
            >
              {shareTarget?.visibility === "public" ? "设为私有" : "公开"}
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
                ? "平台内置打法，只能看，改不了。"
                : "别人公开的打法，只能看，改不了。"}
            </DialogDescription>
          </DialogHeader>
          {viewTarget ? (
            <div className="space-y-3">
              <div className="space-y-0.5">
                <p className="text-xs text-muted-foreground">描述</p>
                <p className="whitespace-pre-wrap text-sm">
                  {viewTarget.description ?? "—"}
                </p>
              </div>
              <div className="space-y-0.5">
                <p className="text-xs text-muted-foreground">模板</p>
                <pre className="overflow-auto rounded-md bg-muted p-3 text-xs">
                  {JSON.stringify(viewTarget.template, null, 2)}
                </pre>
              </div>
            </div>
          ) : null}
          <DialogFooter>
            <Button variant="outline" onClick={() => setViewTarget(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Dialog
        open={versionsKey !== null}
        onOpenChange={(open) => {
          if (!open) setVersionsKey(null);
        }}
      >
        <DialogContent className="max-h-[85vh] overflow-auto sm:max-w-xl">
          <DialogHeader>
            <DialogTitle>版本历史 {versionsKey}</DialogTitle>
            <DialogDescription>
              每次保存追加一个版本，旧版保留可追溯。
            </DialogDescription>
          </DialogHeader>
          {versions.isPending ? (
            <div className="space-y-2">
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-16 w-full" />
            </div>
          ) : versions.isError ? (
            <ErrorState
              message={versions.error.message}
              onRetry={() => void versions.refetch()}
            />
          ) : versionItems.length === 0 ? (
            <EmptyState message={versions.data?.gap ?? "还没有版本记录"} />
          ) : (
            <div className="space-y-2">
              {versionItems.map((version) => (
                <div
                  key={`${version.playbook_key}@${version.version}`}
                  className="space-y-1 rounded-md border p-3"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <Badge
                      variant={
                        version.version === currentVersion
                          ? "default"
                          : "outline"
                      }
                      className="text-[10px] font-normal"
                    >
                      v{version.version}
                      {version.version === currentVersion ? " 当前" : ""}
                    </Badge>
                    <span className="text-xs text-muted-foreground">
                      {version.created_by ?? "—"}
                    </span>
                    <span className="ml-auto text-[11px] text-muted-foreground tabular-nums">
                      {formatTime(version.effective_at)}
                    </span>
                  </div>
                  <p className="text-sm">
                    {version.name}
                    {version.description ? ` · ${version.description}` : ""}
                  </p>
                  <p className="text-xs text-muted-foreground">
                    变更原因：{version.change_reason ?? "未填"}
                  </p>
                  <details className="text-xs">
                    <summary className="cursor-pointer text-muted-foreground">
                      模板
                    </summary>
                    <pre className="mt-1 overflow-auto rounded-md bg-muted p-2 text-xs">
                      {JSON.stringify(version.template, null, 2)}
                    </pre>
                  </details>
                </div>
              ))}
            </div>
          )}
          <DialogFooter>
            <Button variant="outline" onClick={() => setVersionsKey(null)}>
              关闭
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
