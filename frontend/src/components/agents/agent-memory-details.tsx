import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { Skeleton } from "@/components/ui/skeleton";
import {
  JsonBlock,
  RecordSection,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import type { AgentMemory, AgentMemoryFile } from "@/lib/user-auth";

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

/** 只读元数据；本地数据来源接通前不把服务端快照冒充为本地现状。 */
export function MemoryFilesCard({
  items = [],
  loading,
  error,
  onRetry,
}: {
  items?: AgentMemoryFile[];
  loading?: boolean;
  error?: Error | null;
  onRetry: () => void;
}) {
  return (
    <Card>
      <details>
        <summary className="cursor-pointer px-4 py-3 text-sm font-medium">
          记忆文件（{items.length}）
        </summary>
        <CardContent className="space-y-3">
          <p className="text-xs text-muted-foreground">
            本地文件为准；此处展示已上传的服务端快照。本地实时文件与冲突状态尚未上报。
          </p>
          {loading ? (
            <Skeleton className="h-24 w-full" />
          ) : error ? (
            <ErrorState message={error.message} onRetry={onRetry} />
          ) : items.length === 0 ? (
            <EmptyState
              message="还没有已上传的记忆文件"
              action={
                <Button variant="outline" size="sm" onClick={onRetry}>
                  刷新
                </Button>
              }
            />
          ) : (
            <ul className="space-y-2">
              {items.map((file) => (
                <li
                  key={`${file.source}:${file.path}`}
                  className="space-y-1 rounded-md border p-2 text-sm"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="min-w-0 break-all font-mono text-xs">
                      {file.path}
                    </span>
                    <Badge
                      variant="outline"
                      className="text-[10px] font-normal"
                    >
                      {file.source === "local" ? "本地文件" : "服务端快照"}
                    </Badge>
                    {file.conflict || file.path.endsWith(".server.md") ? (
                      <Badge
                        variant="secondary"
                        className="text-[10px] font-normal"
                      >
                        冲突副本 · 待合并
                      </Badge>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
                    <span>{file.size} 字节</span>
                    <span>版本 {file.version ?? "—"}</span>
                    <span>更新于 {formatRecordTime(file.updated_at)}</span>
                  </div>
                  <p className="break-all font-mono text-[10px] text-muted-foreground">
                    SHA256 {file.sha256 || "—"}
                  </p>
                </li>
              ))}
            </ul>
          )}
        </CardContent>
      </details>
    </Card>
  );
}
