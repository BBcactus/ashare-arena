import * as React from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronLeft, Download } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { CopyButton } from "@/components/ui/copy-button";
import { Input } from "@/components/ui/input";
import { AdminMarkdown as Markdown } from "../../../ui/markdown";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { fetchAdminAgentOutput, fetchAdminAgentOutputs } from "@/lib/admin-api";
import { OUTPUT_KINDS } from "@/lib/agent-output-utils";
import type { AgentOutput, AgentOutputDetail, OutputKind } from "@/lib/agent-types";
import { adminErrorMessage } from "@/lib/admin-errors";
import { OUTPUT_KIND_LABEL, OUTPUT_VISIBILITY_LABEL, labelOf } from "@/lib/labels";
import { formatBeijingTime } from "@/lib/time";
import { qk } from "../../../api/query-keys";
import { asyncErrorRequestId } from "../../../ui/async-content";
import { EmptyState, ErrorState, TableSkeleton, UpdatingNotice } from "../../../ui/states";
import { StatusBadge } from "../../../ui/status-badge";
import {
  OUTPUT_KIND_FILTER_ALL,
  outputDownloadFilename,
  outputsEmptyMessage,
} from "../agent-model";

type OutputKindFilter = OutputKind | typeof OUTPUT_KIND_FILTER_ALL;

const KIND_OPTIONS: ReadonlyArray<{ value: OutputKindFilter; label: string }> = [
  { value: OUTPUT_KIND_FILTER_ALL, label: "全部" },
  ...OUTPUT_KINDS.map((kind) => ({
    value: kind as OutputKindFilter,
    label: labelOf(OUTPUT_KIND_LABEL, kind),
  })),
];

function OutputMeta({ output }: { readonly output: AgentOutput }) {
  return (
    <div className="mt-1 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
      <Badge variant="secondary">
        {labelOf(OUTPUT_KIND_LABEL, output.kind)}
      </Badge>
      <Badge variant="outline">
        {labelOf(OUTPUT_VISIBILITY_LABEL, output.visibility)}
      </Badge>
      <time dateTime={output.as_of}>
        {formatBeijingTime(output.as_of, { date: true, fallback: "—" })}
      </time>
    </div>
  );
}

/** 产出正文详情（导出供测试直接验证加载/错误/空/正文态；页面内由列表点击进入）。 */
export function OutputDetailView({
  agentId,
  slug,
  onBack,
}: {
  readonly agentId: string;
  readonly slug: string;
  readonly onBack: () => void;
}) {
  const query = useQuery({
    queryKey: qk.agents.output(agentId, slug),
    queryFn: () => fetchAdminAgentOutput(agentId, slug),
    retry: false,
    refetchOnWindowFocus: true,
  });

  const data = query.data;
  const output: AgentOutputDetail | null = data?.fact ?? null;
  const content = output?.content_md ?? "";
  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);

  const handleDownload = () => {
    if (!output) return;
    const blob = new Blob([output.content_md ?? ""], {
      type: "text/markdown;charset=utf-8",
    });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = outputDownloadFilename(output.title);
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  if (query.isLoading && !data) {
    return <TableSkeleton rows={6} />;
  }

  if (!data && query.error) {
    return (
      <Card>
        <CardContent>
          <ErrorState
            message={adminErrorMessage(query.error)}
            requestId={asyncErrorRequestId(query.error)}
            onRetry={() => {
              void query.refetch();
            }}
          />
        </CardContent>
      </Card>
    );
  }

  if (!output) {
    return (
      <Card>
        <CardContent>
          <EmptyState
            message={data?.gap || "产出不存在"}
            action={
              <Button type="button" variant="outline" size="sm" onClick={onBack}>
                返回列表
              </Button>
            }
          />
        </CardContent>
      </Card>
    );
  }

  return (
    <div className="space-y-3" data-slot="agent-output-detail">
      <Button type="button" variant="ghost" size="sm" onClick={onBack}>
        <ChevronLeft aria-hidden="true" />
        返回产出列表
      </Button>
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div className="min-w-0">
              <CardTitle className="break-words text-base">
                {output.title}
              </CardTitle>
              <OutputMeta output={output} />
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={handleDownload}
              >
                <Download aria-hidden="true" />
                下载 MD
              </Button>
              <CopyButton value={content} label="复制全文" />
            </div>
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={() => {
                  void query.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : null}
          {updating ? <UpdatingNotice /> : null}
          {content ? (
            <Markdown>{content}</Markdown>
          ) : (
            <EmptyState message="正文为空" />
          )}
        </CardContent>
      </Card>
    </div>
  );
}

/**
 * 资产 / 产出（旧 `AdminAgentOutputsTab` parity；只读）。
 *
 * - 列表：类型分段筛选 + 关键词搜索（回车或「搜索」提交），元信息含类型 / 可见范围 / 时间；
 * - 详情：卡内切到正文（返回产出列表），支持下载 `.md` 与复制全文；正文为空单独空态；
 * - 列表仅返回最近 limit 条时提示缩小范围；`gap` 与命中条件一并展示，不当成空列表。
 */
export function OutputsTab({ agentId }: { readonly agentId: string }) {
  const [kind, setKind] = React.useState<OutputKindFilter>(OUTPUT_KIND_FILTER_ALL);
  const [search, setSearch] = React.useState("");
  const [q, setQ] = React.useState("");
  const [slug, setSlug] = React.useState<string | null>(null);

  const query = useQuery({
    queryKey: qk.agents.outputs(agentId, {
      kind: kind === OUTPUT_KIND_FILTER_ALL ? undefined : kind,
      q: q || undefined,
    }),
    queryFn: () =>
      fetchAdminAgentOutputs(agentId, {
        kind: kind === OUTPUT_KIND_FILTER_ALL ? undefined : kind,
        q: q || undefined,
      }),
    retry: false,
    refetchOnWindowFocus: true,
  });

  if (slug !== null) {
    return (
      <OutputDetailView
        agentId={agentId}
        slug={slug}
        onBack={() => setSlug(null)}
      />
    );
  }

  const data = query.data;
  const fact = data?.fact ?? null;
  const items = fact?.items ?? [];
  const staleError = query.error && data ? query.error : null;
  const updating = query.isFetching && Boolean(data);
  const firstLoading = query.isLoading && !data;
  const firstError = !data && query.error;

  return (
    <div className="space-y-4" data-slot="agent-outputs-tab">
      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <CardTitle className="flex items-center gap-1.5">
              产出
              {fact && !query.error ? (
                <span className="ml-1.5 text-xs font-normal tabular-nums text-muted-foreground">
                  {fact.count} 条
                </span>
              ) : null}
            </CardTitle>
            <SegmentedControl<OutputKindFilter>
              options={KIND_OPTIONS}
              value={kind}
              onValueChange={setKind}
            />
          </div>
        </CardHeader>
        <CardContent className="space-y-3">
          {staleError ? (
            <>
              <ErrorState
                inline
                message={`刷新失败，下面仍是上次的结果：${adminErrorMessage(staleError)}`}
                requestId={asyncErrorRequestId(staleError)}
                onRetry={() => {
                  void query.refetch();
                }}
              />
              <StatusBadge tone="warning">非最新</StatusBadge>
            </>
          ) : null}
          {updating ? <UpdatingNotice /> : null}
          <form
            className="flex flex-wrap items-center gap-2"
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
              className="w-full sm:w-64"
            />
            <Button type="submit" variant="outline" size="sm">
              搜索
            </Button>
          </form>

          {firstLoading ? (
            <TableSkeleton rows={5} />
          ) : firstError ? (
            <ErrorState
              message={adminErrorMessage(firstError)}
              requestId={asyncErrorRequestId(firstError)}
              onRetry={() => {
                void query.refetch();
              }}
            />
          ) : items.length === 0 ? (
            <EmptyState message={outputsEmptyMessage(kind, q)} />
          ) : (
            <ul className="divide-y">
              {items.map((item) => (
                <li key={item.id} className="py-3 first:pt-0 last:pb-0">
                  <Button
                    type="button"
                    variant="link"
                    className="h-auto max-w-full justify-start whitespace-normal p-0 text-left"
                    onClick={() => setSlug(item.slug)}
                  >
                    {item.title}
                  </Button>
                  <OutputMeta output={item} />
                  <p className="mt-1 line-clamp-2 break-words text-sm text-muted-foreground">
                    {item.excerpt}
                  </p>
                </li>
              ))}
            </ul>
          )}

          {q && data?.gap ? (
            <p className="text-xs text-muted-foreground">{data.gap}</p>
          ) : null}
          {fact && fact.count >= fact.limit ? (
            <p className="text-xs text-muted-foreground">
              仅显示最近 {fact.limit} 条，可按类型或关键词缩小范围
            </p>
          ) : null}
        </CardContent>
      </Card>
    </div>
  );
}
