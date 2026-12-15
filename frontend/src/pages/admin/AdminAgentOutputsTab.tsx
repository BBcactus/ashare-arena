import { adminErrorMessage } from "@/lib/admin-errors";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, Download } from "lucide-react";

import {
  EmptyState,
  ErrorState,
  TableSkeleton,
} from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { Markdown } from "@/components/ui/markdown";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { fetchAdminAgentOutput, fetchAdminAgentOutputs } from "@/lib/admin-api";
import { OUTPUT_KINDS } from "@/lib/agent-output-utils";
import type { AgentOutput, OutputKind } from "@/lib/agent-types";
import {
  OUTPUT_KIND_LABEL,
  OUTPUT_VISIBILITY_LABEL,
  labelOf,
} from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";

type KindFilter = OutputKind | "all";

const KIND_OPTIONS = [
  { value: "all" as const, label: "全部" },
  ...OUTPUT_KINDS.map((kind) => ({
    value: kind,
    label: labelOf(OUTPUT_KIND_LABEL, kind),
  })),
];

function OutputMeta({ output }: { output: AgentOutput }) {
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
      <Badge variant="secondary">{labelOf(OUTPUT_KIND_LABEL, output.kind)}</Badge>
      <Badge variant="outline">
        {labelOf(OUTPUT_VISIBILITY_LABEL, output.visibility)}
      </Badge>
      <time dateTime={output.as_of}>
        {formatBeijingTime(output.as_of, { date: true })}
      </time>
    </div>
  );
}

function OutputDetail({ agentId, slug, onBack }: {
  agentId: string;
  slug: string;
  onBack: () => void;
}) {
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "output", slug],
    queryFn: () => fetchAdminAgentOutput(agentId, slug),
  });
  const output = query.data?.fact;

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
          message={adminErrorMessage(query.error)}
          onRetry={() => void query.refetch()}
        />
      ) : output ? (
        <Card>
          <CardHeader>
            <div className="min-w-0 space-y-3">
              <CardTitle className="break-words text-base">{output.title}</CardTitle>
              <OutputMeta output={output} />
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
                    })
                  );
                  const anchor = document.createElement("a");
                  anchor.href = url;
                  anchor.download = `${output.title.replace(/[\\/:*?"<>|]/g, "_")}.md`;
                  anchor.click();
                  setTimeout(() => URL.revokeObjectURL(url), 1000);
                }}
              >
                <Download />
                下载 MD
              </Button>
              <CopyButton value={output.content_md ?? ""} label="复制全文" />
            </div>
            {output.content_md ? (
              <Markdown>{output.content_md}</Markdown>
            ) : (
              <EmptyState message="正文为空" />
            )}
          </CardContent>
        </Card>
      ) : (
        <EmptyState
          message={query.data?.gap || "产出不存在"}
          action={
            <Button variant="outline" size="sm" onClick={onBack}>
              返回列表
            </Button>
          }
        />
      )}
    </div>
  );
}

/** 后台看任一 agent 的产出：只读，没有新建/删除/改可见性入口。 */
export function AdminAgentOutputsTab({ agentId }: { agentId: string }) {
  const [kind, setKind] = useState<KindFilter>("all");
  const [search, setSearch] = useState("");
  const [q, setQ] = useState("");
  const [slug, setSlug] = useState<string | null>(null);
  const query = useQuery({
    queryKey: ["admin", "agent", agentId, "outputs", kind, q],
    queryFn: () =>
      fetchAdminAgentOutputs(agentId, {
        kind: kind === "all" ? undefined : kind,
        q: q || undefined,
      }),
  });
  const fact = query.data?.fact;

  if (slug) {
    return (
      <OutputDetail agentId={agentId} slug={slug} onBack={() => setSlug(null)} />
    );
  }

  return (
    <Card>
      <CardHeader>
        <div className="space-y-3">
          <CardTitle className="text-sm">
            产出
            {fact && !query.isError ? (
              <span className="ml-2 font-normal text-muted-foreground">
                {fact.count} 条
              </span>
            ) : null}
          </CardTitle>
          <div className="flex flex-wrap items-center gap-2">
            <SegmentedControl
              options={KIND_OPTIONS}
              value={kind}
              onValueChange={setKind}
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
            message={adminErrorMessage(query.error)}
            onRetry={() => void query.refetch()}
          />
        ) : !fact?.items.length ? (
          <EmptyState message={kind !== "all" || q ? "没有符合条件的产出" : "还没有产出"} />
        ) : (
          <div className="divide-y">
            {fact.items.map((item) => (
              <div key={item.id} className="min-w-0 space-y-2 py-4 first:pt-0">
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
            ))}
          </div>
        )}
        {q && query.data?.gap ? (
          <p className="mt-3 text-xs text-muted-foreground">{query.data.gap}</p>
        ) : null}
        {fact && fact.count >= fact.limit ? (
          <p className="mt-3 text-xs text-muted-foreground">
            仅显示最近 {fact.limit} 条，可按类型或关键词缩小范围
          </p>
        ) : null}
      </CardContent>
    </Card>
  );
}
