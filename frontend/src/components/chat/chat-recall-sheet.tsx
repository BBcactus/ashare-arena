import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Search } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { SearchInput } from "@/components/ui/search-input";
import { Sheet, SheetContent, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { Skeleton } from "@/components/ui/skeleton";
import { formatRecordTime } from "@/components/agents/agent-record-sheet";
import { EmptyState, ErrorState } from "@/components/market/data-state";
import type { SessionSearchResult } from "@/lib/user-auth";
import {
  RECALL_ROLE_LABEL,
  recallBody,
  recallMessageRef,
} from "@/lib/session-recall-display";

const ROLE_LABEL = RECALL_ROLE_LABEL;

/**
 * 聊天页的「找原话」抽屉：只在当前这条会话里查（私聊 / 单个房间），
 * 取数由调用方给（两边的路由和权限不同），这里只负责交互与展示。
 *
 * 结果只给片段 + 上下文，点开才看邻近几条；不提供整段转储。
 */
export function ChatRecallSheet({
  title,
  load,
}: {
  title: string;
  load: (q: string) => Promise<SessionSearchResult>;
}) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [query, setQuery] = useState("");
  const search = useQuery({
    queryKey: ["chat", "recall", title, query],
    queryFn: () => load(query),
    enabled: open && query.length > 0,
    retry: false,
    staleTime: 5_000,
  });

  return (
    <>
      <Button
        type="button"
        size="icon"
        variant="ghost"
        className="size-8 shrink-0"
        aria-label="找原话"
        title="找原话"
        onClick={() => setOpen(true)}
      >
        <Search />
      </Button>
      <Sheet open={open} onOpenChange={setOpen}>
        <SheetContent side="right" className="w-full sm:max-w-md">
          <SheetHeader>
            <SheetTitle>{title}</SheetTitle>
          </SheetHeader>
          <div className="mt-3 flex min-h-0 flex-1 flex-col gap-3">
            <SearchInput
              className="w-full"
              autoFocus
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
            <div className="min-h-0 flex-1 overflow-y-auto">
              {query === "" ? (
                <p className="py-6 text-center text-sm text-muted-foreground">
                  在你说过的话里找。
                </p>
              ) : search.isLoading ? (
                <Skeleton className="h-24 w-full" />
              ) : search.isError ? (
                <ErrorState
                  message="检索失败，请稍后重试"
                  onRetry={() => void search.refetch()}
                />
              ) : (search.data?.items.length ?? 0) === 0 ? (
                <EmptyState message="没有匹配的原话" inline />
              ) : (
                <div className="divide-y">
                  {search.data?.items.map((hit) => (
                    <div key={hit.message_id} className="space-y-1 py-3">
                      <div className="flex items-baseline justify-between gap-2">
                        <Badge variant="outline">{ROLE_LABEL[hit.role]}</Badge>
                        <span className="text-xs text-muted-foreground">
                          {formatRecordTime(hit.created_at)}
                        </span>
                      </div>
                      <p className="text-sm">
                        {recallBody(hit.snippet, hit.recalled)}
                      </p>
                      <div className="flex items-center gap-2 text-xs text-muted-foreground">
                        {hit.recalled ? <Badge variant="destructive">已撤回</Badge> : null}
                        <span className="tabular-nums">{recallMessageRef(hit.message_id)}</span>
                      </div>
                      {(hit.context ?? []).length > 0 ? (
                        <div className="space-y-1 border-l-2 pl-2 text-xs text-muted-foreground">
                          {(hit.context ?? []).map((item) => (
                            <p key={item.message_id}>
                              <span className="tabular-nums">{ROLE_LABEL[item.role]}</span>{" "}
                              {recallBody(item.snippet, item.recalled)}
                            </p>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </SheetContent>
      </Sheet>
    </>
  );
}
