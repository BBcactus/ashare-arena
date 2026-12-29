import { useMemo, useState } from "react";

import {
  AgentRecordSheet,
  RecordField,
  RecordRow,
  RecordSection,
  formatRecordTime,
} from "@/components/agents/agent-record-sheet";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { SearchInput } from "@/components/ui/search-input";
import { Skeleton } from "@/components/ui/skeleton";
import type { AgentId } from "@/lib/identity-ids";
import {
  useAgentSessionDigest,
  useAgentSessionDigests,
  useAgentSessionSearch,
} from "@/lib/user-queries";
import type { SessionSearchHit } from "@/lib/user-auth";
import {
  DIGEST_STATUS_LABEL,
  RECALL_ROLE_LABEL,
  recallBody,
  recallLineLabel,
} from "@/lib/session-recall-display";

const ROLE_LABEL = RECALL_ROLE_LABEL;
const lineLabel = recallLineLabel;

const DIGEST_STATE_LABEL: Record<string, string> = {
  idle: "已跟上",
  pending: "待摘要",
  running: "生成中",
  failed: "失败",
};

/**
 * 「会话回忆」：按原话检索双方可见消息 + 会话摘要索引。
 *
 * 两块都只读、都走服务端作用域：检索只回本来可见的 user/agent 片段，摘要只列水位与
 * 已落库的 `memory/session/` 文件。已撤回的照常返回并标「已撤回」——它是历史证据，
 * 不是现行指令，页面不替用户做二次判断。
 */
export function AgentSessionRecall({ agentId }: { agentId: AgentId }) {
  return (
    <div className="space-y-4">
      <SessionSearchCard agentId={agentId} />
      <SessionDigestCard agentId={agentId} />
    </div>
  );
}

function SessionSearchCard({ agentId }: { agentId: AgentId }) {
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const [role, setRole] = useState<"all" | "user" | "agent">("all");
  const [selected, setSelected] = useState<SessionSearchHit | null>(null);
  const search = useAgentSessionSearch(agentId, { q: query, scope: "private" });

  const hits = useMemo(() => {
    const items = search.data?.items ?? [];
    return role === "all" ? items : items.filter((item) => item.role === role);
  }, [role, search.data]);

  return (
    <Card>
      <CardHeader className="flex-col items-start gap-2 space-y-0 sm:flex-row sm:items-center sm:justify-between">
        <CardTitle className="whitespace-nowrap text-sm">原话检索</CardTitle>
        <div className="flex w-full flex-wrap items-center gap-2 sm:w-auto">
          <div className="flex items-center gap-1">
            {(["all", "user", "agent"] as const).map((value) => (
              <Button
                key={value}
                type="button"
                size="sm"
                variant={role === value ? "secondary" : "ghost"}
                className="h-7 px-2 text-xs"
                onClick={() => setRole(value)}
              >
                {value === "all" ? "全部" : ROLE_LABEL[value]}
              </Button>
            ))}
          </div>
          <SearchInput
            className="w-full sm:w-48"
            placeholder="关键词，回车检索"
            value={text}
            onChange={(event) => setText(event.target.value)}
            onClear={() => {
              setText("");
              setQuery("");
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter") setQuery(text.trim());
            }}
          />
        </div>
      </CardHeader>
      <CardContent>
        {query === "" ? (
          <p className="py-6 text-center text-sm text-muted-foreground">
            输入关键词，查你与它说过的原话。
          </p>
        ) : search.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : search.isError ? (
          <ErrorState
            message="检索失败"
            onRetry={() => void search.refetch()}
          />
        ) : hits.length === 0 ? (
          <EmptyState message="没有匹配的原话" inline />
        ) : (
          <div className="divide-y">
            {hits.map((hit) => (
              <RecordRow key={hit.message_id} onOpen={() => setSelected(hit)}>
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline justify-between gap-3">
                    <p className="min-w-0 flex-1 truncate text-sm">
                      {recallBody(hit.snippet, hit.recalled)}
                    </p>
                    <span className="shrink-0 text-xs text-muted-foreground">
                      {formatRecordTime(hit.created_at)}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center gap-2 text-xs text-muted-foreground">
                    <Badge variant="outline">{ROLE_LABEL[hit.role]}</Badge>
                    {hit.recalled ? (
                      <Badge variant="destructive">已撤回</Badge>
                    ) : null}
                    <span className="tabular-nums">消息 #{hit.message_id}</span>
                    {hit.context_count > 0 ? (
                      <span>邻近 {hit.context_count} 条</span>
                    ) : null}
                  </div>
                </div>
              </RecordRow>
            ))}
          </div>
        )}
      </CardContent>
      <AgentRecordSheet
        open={selected != null}
        onOpenChange={(open) => {
          if (!open) setSelected(null);
        }}
        title={selected ? `${ROLE_LABEL[selected.role]}原话` : "原话"}
        time={selected?.created_at}
        timeLabel="发送于 "
        badges={
          selected ? (
            <>
              <Badge variant="outline">消息 #{selected.message_id}</Badge>
              {selected.recalled ? (
                <Badge variant="destructive">已撤回</Badge>
              ) : null}
            </>
          ) : null
        }
      >
        {selected ? (
          <div className="space-y-4">
            <RecordSection title="命中片段">
              <p className="whitespace-pre-wrap text-sm">
                {recallBody(selected.snippet, selected.recalled)}
              </p>
            </RecordSection>
            <RecordSection title="邻近上下文">
              {(selected.context ?? []).length === 0 ? (
                <p className="text-sm text-muted-foreground">没有更多上下文</p>
              ) : (
                <div className="space-y-2">
                  {(selected.context ?? []).map((item) => (
                    <p key={item.message_id} className="text-sm">
                      <span className="mr-2 text-xs text-muted-foreground">
                        {ROLE_LABEL[item.role]} 消息 #{item.message_id}
                      </span>
                      {recallBody(item.snippet, item.recalled)}
                      {item.recalled ? (
                        <Badge variant="destructive" className="ml-2">
                          已撤回
                        </Badge>
                      ) : null}
                    </p>
                  ))}
                </div>
              )}
            </RecordSection>
            <RecordSection title="来源">
              <RecordField label="会话">
                {lineLabel(selected.line)}
              </RecordField>
              {selected.room_id != null ? (
                <RecordField label="房间">#{selected.room_id}</RecordField>
              ) : null}
            </RecordSection>
          </div>
        ) : null}
      </AgentRecordSheet>
    </Card>
  );
}

function SessionDigestCard({ agentId }: { agentId: AgentId }) {
  const digests = useAgentSessionDigests(agentId);
  const [path, setPath] = useState<string | null>(null);
  const preview = useAgentSessionDigest(agentId, path);
  const failed =
    digests.data?.lines.filter((line) => line.state === "failed") ?? [];

  return (
    <Card>
      <CardHeader className="flex-col items-start gap-2 space-y-0 sm:flex-row sm:items-center sm:justify-between">
        <CardTitle className="whitespace-nowrap text-sm">会话摘要</CardTitle>
        {failed.length > 0 ? (
          <Badge variant="destructive">{failed.length} 条失败</Badge>
        ) : null}
      </CardHeader>
      <CardContent>
        {digests.isLoading ? (
          <Skeleton className="h-24 w-full" />
        ) : digests.isError ? (
          <ErrorState
            message="摘要状态读取失败"
            onRetry={() => void digests.refetch()}
          />
        ) : (digests.data?.items.length ?? 0) === 0 ? (
          <EmptyState message="切换会话后会在后台生成摘要" inline />
        ) : (
          <div className="divide-y">
            {digests.data?.items.map((item) => (
              <RecordRow key={item.path} onOpen={() => setPath(item.path)}>
                <div className="min-w-0 flex-1">
                  <div className="flex items-baseline justify-between gap-3">
                    <p className="min-w-0 flex-1 truncate text-sm">
                      {lineLabel(item.line)} · 消息 {item.start_seq}–{item.end_seq}
                    </p>
                    <span className="shrink-0 text-xs text-muted-foreground">
                      {formatRecordTime(item.created_at)}
                    </span>
                  </div>
                  <div className="mt-1 flex items-center gap-2 text-xs text-muted-foreground">
                    <Badge
                      variant={
                        item.status === "active" ? "outline" : "secondary"
                      }
                    >
                      {DIGEST_STATUS_LABEL[item.status] ?? item.status}
                    </Badge>
                    <span>
                      {item.generator === "structural"
                        ? "结构摘要"
                        : item.generator}
                    </span>
                  </div>
                </div>
              </RecordRow>
            ))}
          </div>
        )}
        {(digests.data?.lines.length ?? 0) > 0 ? (
          <div className="mt-3 flex flex-wrap gap-3 border-t pt-3 text-xs text-muted-foreground">
            {digests.data?.lines.map((line) => (
              <span
                key={`${line.line}:${line.room_id ?? ""}`}
                className="tabular-nums"
              >
                {lineLabel(line.line)} ·{" "}
                {DIGEST_STATE_LABEL[line.state] ?? line.state} · 已摘要到消息{" "}
                {line.last_seq}
                {line.failure_count > 0 ? ` · 失败 ${line.failure_count}` : ""}
                {line.skipped_count > 0
                  ? ` · 空区间 ${line.skipped_count}`
                  : ""}
              </span>
            ))}
          </div>
        ) : null}
      </CardContent>
      <AgentRecordSheet
        open={path != null}
        onOpenChange={(open) => {
          if (!open) setPath(null);
        }}
        title="会话摘要"
        time={preview.data?.digest?.created_at ?? preview.data?.updated_at}
        timeLabel="生成于 "
        badges={
          preview.data?.digest ? (
            <Badge variant="outline">
              消息 {preview.data.digest.start_seq}–{preview.data.digest.end_seq}
            </Badge>
          ) : null
        }
      >
        {preview.isLoading ? (
          <Skeleton className="h-32 w-full" />
        ) : preview.isError ? (
          <ErrorState
            message="摘要读取失败"
            onRetry={() => void preview.refetch()}
          />
        ) : preview.data ? (
          <div className="space-y-4">
            <Markdown>{preview.data.content}</Markdown>
            {preview.data.digest ? (
              <RecordSection title="来源">
                <RecordField label="路径" mono>
                  {preview.data.digest.path}
                </RecordField>
                <RecordField label="区间">
                  消息 {preview.data.digest.start_seq}–
                  {preview.data.digest.end_seq}
                </RecordField>
                <RecordField label="状态">
                  {DIGEST_STATUS_LABEL[preview.data.digest.status] ??
                    preview.data.digest.status}
                </RecordField>
              </RecordSection>
            ) : null}
          </div>
        ) : null}
      </AgentRecordSheet>
    </Card>
  );
}
