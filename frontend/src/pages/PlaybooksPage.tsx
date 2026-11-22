/**
 * 我的打法（/me/playbooks）：用户看 / 建 / 改 / 删打法模板。
 *
 * 模板是声明式 JSON，按最小结构校验（mode / sizing_pct / stop_loss_pct）。
 * 只有「自己 agent 建的」条目可改可删可分享；预设、以及别人分享出来的条目只读
 * （分享只放宽可见，不放宽可改）。新建时不传 source / agent_id。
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
  createPlaybook,
  deletePlaybook,
  getPlaybook,
  listPlaybooks,
  setPlaybookShared,
  updatePlaybook,
} from "@/lib/strategy-api";
import type {
  StrategyPlaybook,
  StrategyPlaybookCreateBody,
  StrategyPlaybookSummary,
  StrategyPlaybookUpdateBody,
  StrategyStatus,
} from "@/lib/strategy-types";
import { currentAgentId } from "@/lib/user-auth";

const PLAYBOOKS_KEY = ["strategy", "playbooks"] as const;

/** 后端 `PLAYBOOK_KEY_RE`：小写字母开头的字母/数字/下划线，2–64 字符。 */
const KEY_RE = /^[a-z][a-z0-9_]{1,63}$/;
/** 后端 `TEMPLATE_REQUIRED_KEYS`。 */
const TEMPLATE_REQUIRED = ["mode", "sizing_pct", "stop_loss_pct"] as const;

interface PlaybookForm {
  key: string;
  name: string;
  description: string;
  status: StrategyStatus;
  template: string;
}

const EMPTY_FORM: PlaybookForm = {
  key: "",
  name: "",
  description: "",
  status: "active",
  template: '{\n  "mode": "daban",\n  "sizing_pct": 20,\n  "stop_loss_pct": -5\n}',
};

/**
 * 可改可删可分享的只有「自己 agent 建的」条目。
 *
 * 别人的分享条目 `source` 同样是 agent，所以必须再比 `agent_id`。
 */
function isMine(playbook: {
  source: string;
  agent_id: number | null;
}): boolean {
  const agentId = currentAgentId();
  return playbook.source === "agent" && agentId !== null && agentId === playbook.agent_id;
}

/** JSON 文本 → 模板对象；不合法返回错误文案（不做可视化编辑器）。 */
function parseTemplate(text: string): Record<string, unknown> | string {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return "template 不是合法 JSON";
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return "template 必须是 JSON 对象";
  }
  const record = parsed as Record<string, unknown>;
  const missing = TEMPLATE_REQUIRED.filter(
    (key) => record[key] === undefined || record[key] === null,
  );
  if (missing.length > 0) return `template 缺必填键：${missing.join("、")}`;
  return record;
}

function playbookToForm(playbook: StrategyPlaybook): PlaybookForm {
  return {
    key: playbook.key,
    name: playbook.name,
    description: playbook.description ?? "",
    status: playbook.status,
    template: JSON.stringify(playbook.template, null, 2),
  };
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

function PlaybookFields({
  form,
  setForm,
  keyEditable,
}: {
  form: PlaybookForm;
  setForm: (updater: (form: PlaybookForm) => PlaybookForm) => void;
  keyEditable: boolean;
}) {
  return (
    <>
      <div className="grid grid-cols-2 gap-3">
        <div className="space-y-1.5">
          <Label htmlFor="playbook-key">Key</Label>
          <Input
            id="playbook-key"
            className="font-mono"
            value={form.key}
            maxLength={64}
            autoComplete="off"
            disabled={!keyEditable}
            placeholder="my_daban"
            onChange={(event) =>
              setForm((current) => ({ ...current, key: event.target.value }))
            }
          />
        </div>
        <div className="space-y-1.5">
          <Label htmlFor="playbook-name">中文名</Label>
          <Input
            id="playbook-name"
            value={form.name}
            maxLength={64}
            onChange={(event) =>
              setForm((current) => ({ ...current, name: event.target.value }))
            }
          />
        </div>
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-description">说明</Label>
        <Input
          id="playbook-description"
          value={form.description}
          maxLength={500}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              description: event.target.value,
            }))
          }
        />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="playbook-template">模板（JSON）</Label>
        <Textarea
          id="playbook-template"
          className="min-h-48 font-mono text-xs"
          spellCheck={false}
          value={form.template}
          onChange={(event) =>
            setForm((current) => ({ ...current, template: event.target.value }))
          }
        />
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
  const [form, setForm] = useState<PlaybookForm>({ ...EMPTY_FORM });
  const [formError, setFormError] = useState<string | null>(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const playbooks = useQuery({
    queryKey: PLAYBOOKS_KEY,
    queryFn: () => listPlaybooks(),
    staleTime: 30_000,
  });

  const items = playbooks.data?.fact?.items ?? [];

  function invalidate() {
    void queryClient.invalidateQueries({ queryKey: ["strategy", "playbooks"] });
  }

  const create = useMutation({
    mutationFn: (body: StrategyPlaybookCreateBody) => createPlaybook(body),
    onSuccess: () => {
      setCreateOpen(false);
      setForm({ ...EMPTY_FORM });
      invalidate();
    },
    onError: (error: Error) => setFormError(error.message),
  });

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

  function submitCreate() {
    setFormError(null);
    const key = form.key.trim();
    if (!KEY_RE.test(key)) {
      setFormError("key 只能是小写字母开头的字母/数字/下划线，2–64 字符");
      return;
    }
    const name = form.name.trim();
    if (!name) {
      setFormError("中文名不能为空");
      return;
    }
    const template = parseTemplate(form.template);
    if (typeof template === "string") {
      setFormError(template);
      return;
    }
    create.mutate({
      key,
      name,
      template,
      description: form.description.trim() || null,
      status: form.status,
    });
  }

  function submitUpdate() {
    if (!editTarget) return;
    setFormError(null);
    const name = form.name.trim();
    if (!name) {
      setFormError("中文名不能为空");
      return;
    }
    const template = parseTemplate(form.template);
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
        status: form.status,
      },
    });
  }

  const pending = create.isPending || update.isPending;

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-2">
        <h1 className="text-base font-semibold">我的打法</h1>
        <Button
          size="sm"
          onClick={() => {
            setFormError(null);
            setForm({ ...EMPTY_FORM });
            setCreateOpen(true);
          }}
        >
          <Plus className="size-4" />
          新建打法
        </Button>
      </div>

      <Card>
        <CardContent className="p-0">
          {playbooks.isPending ? (
            <div className="space-y-2 p-4">
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-full" />
              <Skeleton className="h-8 w-2/3" />
            </div>
          ) : playbooks.isError ? (
            <div className="flex items-center justify-between gap-3 p-4 text-sm">
              <span className="text-destructive">
                {(playbooks.error as Error).message}
              </span>
              <Button
                size="sm"
                variant="outline"
                onClick={() => void playbooks.refetch()}
              >
                重试
              </Button>
            </div>
          ) : items.length === 0 ? (
            <p className="p-4 text-sm text-muted-foreground">
              还没有打法，右上角新建一个。
            </p>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Key</TableHead>
                  <TableHead>名称</TableHead>
                  <TableHead className="text-right">版本</TableHead>
                  <TableHead>来源</TableHead>
                  <TableHead>共享</TableHead>
                  <TableHead>状态</TableHead>
                  <TableHead className="text-right">操作</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {items.map((playbook) => {
                  const mine = isMine(playbook);
                  const sharedByOthers = playbook.source === "agent" && !mine;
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
                          {playbook.source === "agent"
                            ? mine
                              ? STRATEGY_AGENT_MINE_LABEL
                              : STRATEGY_AGENT_OTHERS_LABEL
                            : labelOf(STRATEGY_SOURCE_LABEL, playbook.source)}
                        </Badge>
                      </TableCell>
                      <TableCell>
                        {playbook.source === "agent" ? (
                          <Badge
                            variant={playbook.shared ? "default" : "outline"}
                            className="text-[10px] font-normal"
                          >
                            {playbook.shared ? SHARED_BADGE : PRIVATE_BADGE}
                          </Badge>
                        ) : (
                          <span className="text-xs text-muted-foreground">—</span>
                        )}
                      </TableCell>
                      <TableCell className="text-xs text-muted-foreground">
                        {labelOf(STRATEGY_STATUS_LABEL, playbook.status)}
                      </TableCell>
                      <TableCell className="text-right">
                        {mine ? (
                          <div className="flex justify-end gap-1">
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
                              {playbook.shared ? "取消分享" : "分享"}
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
                          </div>
                        ) : sharedByOthers ? (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={loadingDetail}
                            onClick={() => void openView(playbook)}
                          >
                            查看
                          </Button>
                        ) : (
                          <span
                            className="text-xs text-muted-foreground"
                            title="预设打法由平台维护，不能改也不能删"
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
            <DialogTitle>新建打法</DialogTitle>
            <DialogDescription>
              key 是机器标识，建成后不能改；模板归当前 Agent 私有。
            </DialogDescription>
          </DialogHeader>
          <PlaybookFields form={form} setForm={setForm} keyEditable />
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
              保存后版本号 +1，引用它的角色下一次唤醒即生效。
            </DialogDescription>
          </DialogHeader>
          <PlaybookFields form={form} setForm={setForm} keyEditable={false} />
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
              {shareTarget?.shared ? "取消分享" : "分享"} {shareTarget?.name}
            </DialogTitle>
            <DialogDescription>
              {shareTarget?.shared
                ? "取消后其他 Agent 就看不到这个打法了。"
                : "分享后其他 Agent 可以看到并使用这个打法，但只有你能修改。随时可以取消分享。"}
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
                    shared: !shareTarget.shared,
                  });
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
            <DialogDescription>别人分享的打法，只能看，改不了。</DialogDescription>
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
    </div>
  );
}
