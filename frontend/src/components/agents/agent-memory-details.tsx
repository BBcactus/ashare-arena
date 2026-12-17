import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import {
  JsonBlock,
  RecordRow,
  RecordSection,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import type { AgentMemory, AgentMemoryFile, AgentMemoryFileDetail } from "@/lib/user-auth";

function parsePlanValue(value: unknown): unknown {
  if (typeof value !== "string") return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}
function hasContent(value: unknown): boolean {
  if (value == null) return false;
  if (typeof value === "string") return value.trim().length > 0;
  if (Array.isArray(value)) return value.some(hasContent);
  if (typeof value === "object") return Object.keys(value).length > 0;
  return true;
}

/** 与计划正文共用详情小节；兼容旧快照缺字段和字符串列表证据。 */
export function PlanDetailFields({
  plan,
}: {
  plan: Pick<
    AgentMemory["plans"][number],
    "evidence" | "sizing" | "stop" | "invalidations"
  >;
}) {
  return (
    <>
      {(
        [
          ["证据", plan.evidence],
          ["仓位测算", plan.sizing],
          ["止损位", plan.stop],
          ["失效条件", plan.invalidations],
        ] as const
      )
        .map(([title, value]) => [title, parsePlanValue(value)] as const)
        .filter(([, value]) => hasContent(value))
        .map(([title, value]) => (
          <RecordSection key={title} title={title}>
            {typeof value === "string" ? (
              <Markdown>{value}</Markdown>
            ) : Array.isArray(value) &&
              value.every((item) => typeof item === "string") ? (
              <ul className="list-disc space-y-1 pl-5">
                {value.map((item, index) => (
                  <li key={index}>
                    <Markdown>{String(item)}</Markdown>
                  </li>
                ))}
              </ul>
            ) : (
              <JsonBlock value={value} />
            )}
          </RecordSection>
        ))}
    </>
  );
}

const WORKSPACE_FILES = ["SOUL.md", "AGENTS.md", "MEMORY.md"];

function memoryFilePurpose(path: string): string {
  if (path === "SOUL.md") return "长期职责";
  if (path === "AGENTS.md") return "协作约定";
  if (path === "MEMORY.md") return "记忆索引";
  if (path.startsWith("memory/disciplines/")) return "纪律与习惯";
  if (path.startsWith("memory/session/")) return "会话摘要";
  if (path.startsWith("memory/archive/")) return "归档";
  return path.startsWith("memory/") ? "主题记忆" : "工作区文件";
}

const MEMORY_BUCKETS = [
  { key: "workspace", title: "工作区契约", match: (path: string) => !path.startsWith("memory/") },
  { key: "core", title: "核心认知与场景习惯", match: (path: string) => path.startsWith("memory/disciplines/") },
  { key: "lesson", title: "主题记忆", match: (path: string) => path.startsWith("memory/") && !path.startsWith("memory/disciplines/") && !path.startsWith("memory/session/") && !path.startsWith("memory/archive/") },
  { key: "session", title: "会话摘要", match: (path: string) => path.startsWith("memory/session/") },
  { key: "archive", title: "归档", match: (path: string) => path.startsWith("memory/archive/") },
] as const;

function MemoryFileListItem({ file, onPreview }: {
  file: AgentMemoryFile;
  onPreview?: (file: AgentMemoryFile) => void;
}) {
  const content = <div className="min-w-0 flex-1 space-y-1">
    <div className="flex flex-wrap items-center gap-2">
      <span className="min-w-0 break-all font-mono text-xs">{file.path}</span>
      <Badge variant="secondary" className="text-[10px] font-normal">{memoryFilePurpose(file.path)}</Badge>
      <Badge variant="outline" className="text-[10px] font-normal">
        {file.source === "local" ? "本地文件" : "服务端快照"}
      </Badge>
      {file.conflict || file.path.endsWith(".server.md") ? (
        <Badge variant="secondary" className="text-[10px] font-normal">冲突副本 · 待合并</Badge>
      ) : null}
    </div>
    <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
      <span>{file.size} 字节</span>
      <span>版本 {file.version ?? "—"}</span>
      <span>更新于 {formatRecordTime(file.updated_at)}</span>
    </div>
  </div>;
  return <li>
    {file.source === "server" && onPreview ? (
      <RecordRow label={file.path} actionLabel="预览服务端快照" onOpen={() => onPreview(file)}
        className="items-center rounded-md border px-3 py-2">
        {content}
        <span className="self-center text-xs text-muted-foreground">预览</span>
      </RecordRow>
    ) : <div className="rounded-md border p-3">{content}</div>}
  </li>;
}

/** 清单只展示已上传的快照；正文点击后按路径读取。 */
export function MemoryFilesCard({ items = [], loading, error, onRetry, onPreview }: {
  items?: AgentMemoryFile[];
  loading?: boolean;
  error?: Error | null;
  onRetry: () => void;
  onPreview?: (file: AgentMemoryFile) => void;
}) {
  const rank = (path: string) => {
    const index = WORKSPACE_FILES.indexOf(path);
    return index < 0 ? WORKSPACE_FILES.length : index;
  };
  const buckets = MEMORY_BUCKETS.map((bucket) => ({
    ...bucket,
    files: items
      .filter((file) => bucket.match(file.path))
      .sort((a, b) =>
        bucket.key === "workspace"
          ? rank(a.path) - rank(b.path) || a.path.localeCompare(b.path)
          : a.path.localeCompare(b.path),
      ),
  }));
  return (
    <Card>
      <details open>
        <summary className="cursor-pointer px-4 py-3 text-sm font-medium">记忆文件（{items.length}）</summary>
        <CardContent className="space-y-3">
          <p className="text-xs text-muted-foreground">
            点击预览最近上传的服务端快照。本地文件为准，未上传的改动与冲突状态尚未上报。
          </p>
          {loading ? <Skeleton className="h-24 w-full" /> : error ? (
            <ErrorState message={error.message} onRetry={onRetry} />
          ) : items.length === 0 ? (
            <EmptyState message="还没有已上传的记忆文件" action={<Button variant="outline" size="sm" onClick={onRetry}>刷新</Button>} />
          ) : (
            <div className="space-y-3">
              {buckets.map(({ key, title, files }) => {
                return files.length || key === "core" ? (
                  <section key={key} className="space-y-2">
                    <h4 className="text-xs font-medium text-muted-foreground">
                      {title}（{files.length}）
                    </h4>
                    {files.length ? (
                      <ul className="space-y-2">{files.map((file) => (
                        <MemoryFileListItem key={`${file.source}:${file.path}`} file={file} onPreview={onPreview} />
                      ))}</ul>
                    ) : (
                      <EmptyState inline message="还没有服务端纪律/习惯快照；确认后才会进入场景准备"
                        action={<Button variant="outline" size="sm" onClick={onRetry}>刷新</Button>} />
                    )}
                  </section>
                ) : null;
              })}
            </div>
          )}
        </CardContent>
      </details>
    </Card>
  );
}

/** React 转义原文；Markdown 复用全站渲染器，不执行文件里的 HTML。 */
export function MemoryFileBody({ content, raw = false }: { content: string; raw?: boolean }) {
  if (content.length === 0) return <EmptyState message="文件内容为空" />;
  return raw ? <pre className="min-w-0 whitespace-pre-wrap break-words rounded-md bg-muted p-3 font-mono text-xs [overflow-wrap:anywhere]">{content}</pre>
    : <Markdown>{content}</Markdown>;
}

export function MemoryFilePreviewContent({ file, loading, error, onRetry }: {
  file?: AgentMemoryFileDetail;
  loading?: boolean;
  error?: Error | null;
  onRetry: () => void;
}) {
  if (loading) return <Skeleton className="h-48 w-full" />;
  if (error) return <ErrorState message={error.message} onRetry={onRetry} />;
  if (!file) return <EmptyState message="尚无该文件的服务端快照" />;
  return <div className="min-w-0 space-y-3">
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      <Badge variant="outline">服务端快照 · 只读</Badge>
      <Badge variant="secondary">{memoryFilePurpose(file.path)}</Badge>
      <span>版本 {file.version ?? "—"}</span><span>{file.size} 字节</span>
    </div>
    <p className="text-xs text-muted-foreground">最近上传于 {formatRecordTime(file.updated_at)}；可能与本地当前内容不同。</p>
    <Tabs key={`${file.path}:${file.version}`} defaultValue="preview" className="min-w-0">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <TabsList aria-label="记忆文件显示方式">
          <TabsTrigger value="preview">预览</TabsTrigger>
          <TabsTrigger value="raw">原文</TabsTrigger>
        </TabsList>
        <CopyButton value={file.content} label="复制全文" />
      </div>
      <TabsContent value="preview" className="min-w-0"><MemoryFileBody content={file.content} /></TabsContent>
      <TabsContent value="raw" className="min-w-0"><MemoryFileBody content={file.content} raw /></TabsContent>
    </Tabs>
    <p className="break-all font-mono text-[10px] text-muted-foreground">SHA256 {file.sha256 || "—"}</p>
  </div>;
}
