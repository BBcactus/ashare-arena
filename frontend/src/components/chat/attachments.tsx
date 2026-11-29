import type { AgentId } from "@/lib/identity-ids";
/**
 * 房间附件渲染（`docs/chat-ui.md` §4.3）：图片走鉴权 blob 预览，其余按文件卡片下载。
 *
 * 附件接口需要 JWT，`<img src>` / `<a href>` 带不上请求头，所以统一先用
 * `apiGetBlob` 取回二进制再转 objectURL；同一附件走 TanStack Query 缓存，不重复下载。
 *
 * 单聊附件（`/chat/attachments/{id}`）是 **agent 通道**：必须传 `agentId`（这条消息属于哪个
 * agent）。群聊附件走 `/rooms/attachments/{id}`（用户通道），传 `null` 即可。
 */
import { useQuery } from "@tanstack/react-query";
import { Download, FileText, ImageOff, Loader2, X } from "lucide-react";
import { useEffect, useMemo, useState } from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog";
import { Skeleton } from "@/components/ui/skeleton";
import { apiGetBlob } from "@/lib/api";
import type { RoomAttachment, UploadedAttachment } from "@/lib/room-types";
import { cn } from "@/lib/utils";

/** 文件大小：`1.2 MB` / `340 KB` / `812 B`。 */
export function formatBytes(size: number): string {
  if (!Number.isFinite(size) || size <= 0) return "0 B";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(0)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

/** 把带鉴权的附件取成 objectURL（同一 id + agent 复用缓存）。 */
export function useAttachmentUrl(
  item: RoomAttachment | null | undefined,
  agentId: AgentId | null
) {
  const { data, isPending, isError } = useQuery({
    queryKey: ["attachment", item?.id, agentId],
    queryFn: () => apiGetBlob(item!.url, agentId),
    enabled: Boolean(item?.id),
    staleTime: Infinity,
    gcTime: 10 * 60_000,
    retry: 1,
  });
  const url = useMemo(() => (data ? URL.createObjectURL(data) : null), [data]);
  useEffect(() => {
    if (!url) return;
    return () => URL.revokeObjectURL(url);
  }, [url]);
  return { url, isPending, isError };
}

async function saveAttachment(item: RoomAttachment, agentId: AgentId | null) {
  const blob = await apiGetBlob(item.url, agentId);
  const href = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = href;
  link.download = item.name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(href), 1_000);
}

function ImageAttachment({
  item,
  agentId,
}: {
  item: RoomAttachment;
  agentId: AgentId | null;
}) {
  const { url, isPending, isError } = useAttachmentUrl(item, agentId);
  const [open, setOpen] = useState(false);

  if (isPending) {
    return <Skeleton className="h-40 w-56 rounded-lg" />;
  }
  if (isError || !url) {
    return (
      <div className="text-muted-foreground flex h-24 w-40 flex-col items-center justify-center gap-1 rounded-lg border text-xs">
        <ImageOff className="size-4" />
        图片加载失败
      </div>
    );
  }
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        className="group relative overflow-hidden rounded-lg border"
        aria-label={`预览图片 ${item.name}`}
      >
        <img
          src={url}
          alt={item.name}
          className="max-h-56 max-w-64 object-cover transition-transform group-hover:scale-[1.02]"
        />
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="max-w-4xl border-none bg-transparent p-0 shadow-none">
          <DialogTitle className="sr-only">{item.name}</DialogTitle>
          <DialogDescription className="sr-only">
            点击空白处或按 Esc 关闭
          </DialogDescription>
          <img
            src={url}
            alt={item.name}
            className="max-h-[85vh] w-full rounded-lg object-contain"
          />
        </DialogContent>
      </Dialog>
    </>
  );
}

function FileAttachment({
  item,
  agentId,
}: {
  item: RoomAttachment;
  agentId: AgentId | null;
}) {
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  return (
    <div
      className={cn(
        "bg-muted/40 flex w-64 items-center gap-2 rounded-lg border p-2",
        failed && "border-destructive/40",
      )}
    >
      <FileText className="text-muted-foreground size-8 shrink-0" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-xs font-medium">{item.name}</p>
        <p className="text-muted-foreground text-[11px]">
          {failed ? "下载失败，请重试" : formatBytes(item.size_bytes)}
        </p>
      </div>
      <Button
        type="button"
        variant="ghost"
        size="icon"
        className="size-7"
        aria-label={`下载 ${item.name}`}
        disabled={saving}
        onClick={async () => {
          setSaving(true);
          setFailed(false);
          try {
            await saveAttachment(item, agentId);
          } catch {
            setFailed(true);
          } finally {
            setSaving(false);
          }
        }}
      >
        {saving ? (
          <Loader2 className="size-3.5 animate-spin" />
        ) : (
          <Download className="size-3.5" />
        )}
      </Button>
    </div>
  );
}

/** 一条消息上的附件区：图片按列排，文件卡片逐个排。 */
export function AttachmentList({
  items,
  agentId = null,
  className,
}: {
  items: RoomAttachment[];
  /** 单聊附件属于哪个 agent（群聊 / 用户附件传 null） */
  agentId?: AgentId | null;
  className?: string;
}) {
  if (!items.length) return null;
  return (
    <div className={cn("flex flex-wrap gap-2", className)}>
      {items.map((item) =>
        item.kind === "image" ? (
          <ImageAttachment key={item.id} item={item} agentId={agentId} />
        ) : (
          <FileAttachment key={item.id} item={item} agentId={agentId} />
        ),
      )}
    </div>
  );
}

/** 输入栏上方「待发送」的附件 chip（上传中显示转圈，可单个移除）。 */
export function PendingAttachmentList({
  items,
  uploading,
  onRemove,
}: {
  items: UploadedAttachment[];
  uploading: boolean;
  onRemove: (key: string) => void;
}) {
  if (!items.length && !uploading) return null;
  return (
    <div className="flex flex-wrap items-center gap-2 px-1">
      {items.map((item) => (
        <div
          key={item.storage_key}
          className="bg-muted/50 flex max-w-56 items-center gap-1.5 rounded-full border py-1 pr-1 pl-2.5"
        >
          <FileText className="text-muted-foreground size-3.5 shrink-0" />
          <span className="truncate text-[11px]">{item.name}</span>
          <span className="text-muted-foreground text-[11px]">
            {formatBytes(item.size_bytes)}
          </span>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-5 rounded-full"
            aria-label={`移除附件 ${item.name}`}
            onClick={() => onRemove(item.storage_key)}
          >
            <X className="size-3" />
          </Button>
        </div>
      ))}
      {uploading ? (
        <span className="text-muted-foreground flex items-center gap-1 text-[11px]">
          <Loader2 className="size-3 animate-spin" />
          上传中…
        </span>
      ) : null}
    </div>
  );
}
