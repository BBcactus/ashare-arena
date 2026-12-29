import { CopyButton } from "@/components/ui/copy-button";
import type { AgentId } from "@/lib/identity-ids";
import { useId, useState, type FormEvent } from "react";
import {
  ChevronDown,
  ChevronLeft,
  Plus,
  Trash2,
  Download,
  Share2,
} from "lucide-react";
import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Markdown } from "@/components/ui/markdown";
import { Textarea } from "@/components/ui/textarea";
import {
  useAgentOutput,
  useAgentOutputs,
  useCreateAgentOutput,
  useDeleteAgentOutput,
  useSetAgentOutputVisibility,
} from "@/lib/agent-outputs";
import {
  OUTPUT_KINDS,
  OUTPUT_VISIBILITIES,
  outputErrorMessage,
  outputSharingError,
  outputSlugError,
  requiresOutputShareConfirmation,
  sourceFields,
} from "@/lib/agent-output-utils";
import type {
  AgentOutput,
  AgentOutputDetail,
  OutputKind,
  OutputVisibility,
} from "@/lib/agent-types";
import {
  OUTPUT_KIND_LABEL,
  OUTPUT_VISIBILITY_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

function Options<T extends string>({
  label,
  value,
  values,
  labels,
  onChange,
  disabled,
}: {
  label: string;
  value: T;
  values: readonly T[];
  labels: Record<T, string>;
  onChange: (value: T) => void;
  disabled?: boolean;
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled}
          aria-label={label}
          className="max-w-full justify-between"
        >
          <span className="truncate">{labelOf(labels, value)}</span>
          <ChevronDown />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start">
        <DropdownMenuRadioGroup
          value={value}
          onValueChange={(next) => onChange(next as T)}
        >
          {values.map((item) => (
            <DropdownMenuRadioItem key={item} value={item}>
              {labelOf(labels, item)}
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function OutputMeta({ output }: { output: AgentOutput }) {
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      <Badge variant="secondary" title={output.kind}>
        {labelOf(OUTPUT_KIND_LABEL, output.kind)}
      </Badge>
      <Badge variant="outline" title={output.visibility}>
        {labelOf(OUTPUT_VISIBILITY_LABEL, output.visibility)}
      </Badge>
      {output.visibility === "room" && output.room_id != null ? (
        <span>房间 #{output.room_id}</span>
      ) : null}
      <time dateTime={output.as_of}>
        {formatBeijingTime(output.as_of, { date: true })}
      </time>
    </div>
  );
}

function OutputSource({ output }: { output: AgentOutput }) {
  const fields = sourceFields(output);
  if (!fields.length) return null;
  return (
    <div className="min-w-0 space-y-1 text-xs text-muted-foreground">
      <p className="font-medium">来源</p>
      <dl className="space-y-1">
        {fields.map((field) => (
          <div key={field.key} className="flex min-w-0 items-baseline gap-2">
            <dt className="shrink-0">{field.label}</dt>
            <dd className="min-w-0">
              <code className="block truncate font-mono" title={field.path}>
                {field.path}
              </code>
            </dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function SharingFields({
  kind,
  visibility,
  roomId,
  confirmed,
  onVisibility,
  onRoomId,
  onConfirmed,
  disabled,
}: {
  kind: OutputKind;
  visibility: OutputVisibility;
  roomId: string;
  confirmed: boolean;
  onVisibility: (value: OutputVisibility) => void;
  onRoomId: (value: string) => void;
  onConfirmed: (value: boolean) => void;
  disabled: boolean;
}) {
  const id = useId();
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Label>可见性</Label>
        <Options
          label="选择可见性"
          value={visibility}
          values={OUTPUT_VISIBILITIES}
          labels={OUTPUT_VISIBILITY_LABEL}
          onChange={onVisibility}
          disabled={disabled}
        />
      </div>
      {visibility === "room" ? (
        <div className="space-y-1.5">
          <Label htmlFor={`${id}-room`}>房间 ID</Label>
          <Input
            id={`${id}-room`}
            value={roomId}
            onChange={(e) => onRoomId(e.target.value)}
            inputMode="numeric"
            placeholder="房间 ID"
            required
            disabled={disabled}
          />
        </div>
      ) : null}
      {requiresOutputShareConfirmation(kind, visibility) ? (
        <div className="flex items-start gap-2">
          <Checkbox
            id={`${id}-confirm`}
            checked={confirmed}
            onChange={(e) => onConfirmed(e.target.checked)}
            required
            disabled={disabled}
            className="mt-0.5"
          />
          <Label htmlFor={`${id}-confirm`} className="leading-relaxed">
            我已确认深度研究可能含第三方版权内容，并同意此次分享
          </Label>
        </div>
      ) : null}
    </div>
  );
}

function CreateOutput({
  agentId,
  onClose,
  onCreated,
}: {
  agentId: AgentId;
  onClose: () => void;
  onCreated: (slug: string) => void;
}) {
  const id = useId();
  const create = useCreateAgentOutput(agentId);
  const [kind, setKind] = useState<OutputKind>("note");
  const [title, setTitle] = useState("");
  const [slug, setSlug] = useState("");
  const [content, setContent] = useState("");
  const [visibility, setVisibility] = useState<OutputVisibility>("private");
  const [roomId, setRoomId] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const slugError = slug ? outputSlugError(slug.trim()) : null;
  const sharingError = outputSharingError(kind, visibility, roomId, confirmed);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    const invalid =
      outputSlugError(slug.trim()) ||
      (!title.trim() ? "标题必填" : null) ||
      sharingError;
    if (invalid) {
      setError(invalid);
      return;
    }
    setError(null);
    try {
      const result = await create.mutateAsync({
        kind,
        title: title.trim(),
        slug: slug.trim(),
        content,
        visibility,
        room_id: visibility === "room" ? Number(roomId) : null,
        confirm_share:
          requiresOutputShareConfirmation(kind, visibility) && confirmed,
      });
      onCreated(result.fact.slug);
    } catch (cause) {
      setError(outputErrorMessage(cause));
    }
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !create.isPending) onClose();
      }}
    >
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>新建产出</DialogTitle>
          <DialogDescription>同一 agent 的 slug 必须唯一</DialogDescription>
        </DialogHeader>
        <form onSubmit={(event) => void submit(event)} className="space-y-4">
          <fieldset disabled={create.isPending} className="min-w-0 space-y-4">
            <div className="flex flex-wrap items-center gap-2">
              <Label>类型</Label>
              <Options
                label="选择产出类型"
                value={kind}
                values={OUTPUT_KINDS}
                labels={OUTPUT_KIND_LABEL}
                onChange={(value) => {
                  setKind(value);
                  setConfirmed(false);
                }}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={`${id}-title`}>标题</Label>
              <Input
                id={`${id}-title`}
                value={title}
                onChange={(e) => setTitle(e.target.value)}
                required
                maxLength={200}
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={`${id}-slug`}>slug</Label>
              <Input
                id={`${id}-slug`}
                value={slug}
                onChange={(e) => setSlug(e.target.value)}
                required
                maxLength={120}
                placeholder="2026-11-27-盘后笔记"
                aria-invalid={Boolean(slugError)}
                aria-describedby={`${id}-slug-hint`}
              />
              <p
                id={`${id}-slug-hint`}
                className={
                  slugError
                    ? "text-xs text-destructive"
                    : "text-xs text-muted-foreground"
                }
              >
                {slugError ||
                  "字母、数字、中文、下划线、短横线、点；禁止纯数字和 .."}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor={`${id}-content`}>正文（Markdown）</Label>
              <Textarea
                id={`${id}-content`}
                value={content}
                onChange={(e) => setContent(e.target.value)}
                rows={10}
                className="font-mono"
              />
            </div>
            <SharingFields
              kind={kind}
              visibility={visibility}
              roomId={roomId}
              confirmed={confirmed}
              onVisibility={(value) => {
                setVisibility(value);
                setConfirmed(false);
              }}
              onRoomId={(value) => {
                setRoomId(value);
                setConfirmed(false);
              }}
              onConfirmed={setConfirmed}
              disabled={create.isPending}
            />
          </fieldset>
          {error ? (
            <Alert variant="destructive">
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          ) : null}
          <DialogFooter>
            <Button
              type="button"
              variant="outline"
              disabled={create.isPending}
              onClick={onClose}
            >
              取消
            </Button>
            <Button
              type="submit"
              disabled={
                create.isPending || Boolean(sharingError) || Boolean(slugError)
              }
            >
              {create.isPending ? "创建中…" : "创建"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function OutputVisibilityEditor({
  agentId,
  output,
}: {
  agentId: AgentId;
  output: AgentOutputDetail;
}) {
  const update = useSetAgentOutputVisibility(agentId);
  const [visibility, setVisibility] = useState(output.visibility);
  const [roomId, setRoomId] = useState(
    output.room_id == null ? "" : String(output.room_id),
  );
  const [confirmed, setConfirmed] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const changed =
    visibility !== output.visibility ||
    (visibility === "room" && Number(roomId) !== output.room_id);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setError(null);
    setSaved(false);
    try {
      await update.mutateAsync({
        slug: output.slug,
        visibility,
        roomId,
        confirmed,
      });
      setConfirmed(false);
      setSaved(true);
    } catch (cause) {
      setError(outputErrorMessage(cause));
    }
  };
  return (
    <form
      onSubmit={(event) => void submit(event)}
      className="space-y-3 border-t pt-4"
    >
      <SharingFields
        kind={output.kind}
        visibility={visibility}
        roomId={roomId}
        confirmed={confirmed}
        onVisibility={(value) => {
          setVisibility(value);
          setConfirmed(false);
          setSaved(false);
        }}
        onRoomId={(value) => {
          setRoomId(value);
          setConfirmed(false);
          setSaved(false);
        }}
        onConfirmed={setConfirmed}
        disabled={update.isPending}
      />
      {error ? (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          type="submit"
          size="sm"
          disabled={
            !changed ||
            update.isPending ||
            Boolean(
              outputSharingError(output.kind, visibility, roomId, confirmed),
            )
          }
        >
          {update.isPending ? "保存中…" : "保存可见性"}
        </Button>
        {saved ? (
          <span role="status" className="text-xs text-muted-foreground">
            可见性已保存
          </span>
        ) : null}
      </div>
    </form>
  );
}

function OutputDetail({
  agentId,
  slug,
  onBack,
}: {
  agentId: AgentId;
  slug: string;
  onBack: () => void;
}) {
  const query = useAgentOutput(agentId, slug);
  const remove = useDeleteAgentOutput(agentId);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const output = query.data?.fact;
  const deleteOutput = async () => {
    try {
      await remove.mutateAsync(slug);
      onBack();
    } catch {
      /* mutation error is shown in the confirmation */
    }
  };
  return (
    <div className="min-w-0 space-y-3">
      <Button size="sm" variant="ghost" onClick={onBack}>
        <ChevronLeft />
        返回产出列表
      </Button>
      {query.isLoading ? (
        <TableSkeleton rows={6} />
      ) : query.isError ? (
        <ErrorState
          message={outputErrorMessage(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : output ? (
        <Card>
          <CardHeader>
            <div className="space-y-3">
              <div className="flex items-start justify-between gap-3">
                <CardTitle className="min-w-0 break-words text-base">
                  {output.title}
                </CardTitle>
                <Button
                  variant="destructive"
                  size="sm"
                  onClick={() => setConfirmDelete(true)}
                >
                  <Trash2 />
                  删除
                </Button>
              </div>
              <OutputMeta output={output} />
              <OutputSource output={output} />
            </div>
          </CardHeader>
          <CardContent className="min-w-0 space-y-6">
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="outline"
                onClick={() => {
                  const url = URL.createObjectURL(
                    new Blob([output.content_md ?? ""], {
                      type: "text/markdown;charset=utf-8",
                    }),
                  );
                  const a = document.createElement("a");
                  a.href = url;
                  a.download = `${output.title.replace(/[\\/:*?"<>|]/g, "_")}.md`;
                  a.click();
                  setTimeout(() => URL.revokeObjectURL(url), 1000);
                }}
              >
                <Download />
                下载 MD
              </Button>
              <CopyButton value={output.content_md ?? ""} label="复制全文" />
              <Button
                size="sm"
                variant="outline"
                disabled
                title="后续支持分享到群聊 room"
              >
                <Share2 />
                分享（即将支持）
              </Button>
            </div>
            {output.content_md ? (
              <Markdown>{output.content_md}</Markdown>
            ) : (
              <EmptyState
                message="正文为空"
                action={
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => void query.refetch()}
                  >
                    刷新
                  </Button>
                }
              />
            )}
            <OutputVisibilityEditor agentId={agentId} output={output} />
          </CardContent>
        </Card>
      ) : (
        <EmptyState
          message="产出不存在"
          action={
            <Button variant="outline" size="sm" onClick={onBack}>
              返回列表
            </Button>
          }
        />
      )}
      <Dialog
        open={confirmDelete}
        onOpenChange={(open) => {
          if (!remove.isPending) setConfirmDelete(open);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>删除产出「{output?.title}」？</DialogTitle>
            <DialogDescription>
              产出将从列表移除；这是软删除，workdir 文件与盘上正文留档保留。
            </DialogDescription>
          </DialogHeader>
          {remove.isError ? (
            <ErrorState
              inline
              message={outputErrorMessage(remove.error)}
              onRetry={() => void deleteOutput()}
            />
          ) : null}
          <DialogFooter>
            <Button
              variant="outline"
              disabled={remove.isPending}
              onClick={() => setConfirmDelete(false)}
            >
              取消
            </Button>
            <Button
              variant="destructive"
              disabled={remove.isPending}
              onClick={() => void deleteOutput()}
            >
              {remove.isPending ? "删除中…" : "删除"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

export function AgentOutputs({ agentId }: { agentId: AgentId }) {
  const [kind, setKind] = useState<OutputKind | "all">("all");
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [slug, setSlug] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const query = useAgentOutputs(agentId, kind === "all" ? undefined : kind, q);
  const newButton = (
    <Button size="sm" onClick={() => setCreating(true)}>
      <Plus />
      新建产出
    </Button>
  );
  return (
    <div className="min-w-0 space-y-3">
      {slug ? (
        <OutputDetail
          key={slug}
          agentId={agentId}
          slug={slug}
          onBack={() => setSlug(null)}
        />
      ) : (
        <Card>
          <CardHeader>
            <div className="space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <CardTitle className="text-sm">
                  产出
                  {query.data && !query.isError ? (
                    <span className="ml-2 font-normal text-muted-foreground">
                      {query.data.fact.count} 条
                    </span>
                  ) : null}
                </CardTitle>
                {newButton}
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <Options
                  label="按产出类型筛选"
                  value={kind}
                  values={["all", ...OUTPUT_KINDS]}
                  labels={{ all: "全部类型", ...OUTPUT_KIND_LABEL }}
                  onChange={setKind}
                />
                <form
                  className="flex min-w-0 flex-1 gap-2"
                  onSubmit={(event) => {
                    event.preventDefault();
                    setQ(search.trim());
                  }}
                >
                  <Input
                    aria-label="搜索产出"
                    placeholder="搜索标题或行内正文"
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                    className="min-w-0"
                  />
                  <Button size="sm" variant="outline" type="submit">
                    搜索
                  </Button>
                </form>
              </div>
            </div>
          </CardHeader>
          <CardContent>
            {query.isLoading ? (
              <TableSkeleton rows={5} />
            ) : query.isError ? (
              <ErrorState
                message={outputErrorMessage(query.error)}
                onRetry={() => void query.refetch()}
              />
            ) : !query.data?.fact.items.length ? (
              <EmptyState
                message={
                  kind !== "all" || q ? "没有符合条件的产出" : "还没有产出"
                }
                action={
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => setCreating(true)}
                  >
                    新建产出
                  </Button>
                }
              />
            ) : (
              <div className="divide-y">
                {query.data.fact.items.map((item) => (
                  <div
                    key={item.id}
                    className="grid min-w-0 gap-3 py-4 first:pt-0 sm:grid-cols-2"
                  >
                    <div className="min-w-0 space-y-2">
                      <Button
                        variant="link"
                        className="h-auto max-w-full justify-start whitespace-normal p-0 text-left"
                        onClick={() => setSlug(item.slug)}
                      >
                        {item.title}
                      </Button>
                      <OutputMeta output={item} />
                      {item.excerpt ? (
                        <p className="line-clamp-2 break-words text-sm text-muted-foreground">
                          {item.excerpt}
                        </p>
                      ) : null}
                    </div>
                    <OutputSource output={item} />
                  </div>
                ))}
              </div>
            )}
            {q && query.data?.gap ? (
              <p className="mt-3 text-xs text-muted-foreground">
                {query.data.gap}
              </p>
            ) : null}
            {query.data && query.data.fact.count >= query.data.fact.limit ? (
              <p className="mt-3 text-xs text-muted-foreground">
                当前仅显示最近 {query.data.fact.limit}{" "}
                条产出，可按类型或关键词缩小范围
              </p>
            ) : null}
          </CardContent>
        </Card>
      )}
      {creating ? (
        <CreateOutput
          agentId={agentId}
          onClose={() => setCreating(false)}
          onCreated={(next) => {
            setCreating(false);
            setSlug(next);
          }}
        />
      ) : null}
    </div>
  );
}
