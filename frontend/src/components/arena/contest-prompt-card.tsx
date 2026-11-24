import { Badge } from "@/components/ui/badge";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Markdown } from "@/components/ui/markdown";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { Contest } from "@/lib/competition-types";
import { promptMeta } from "@/lib/contest-announcements";
import { formatBeijingTime } from "@/lib/time";

/**
 * 本场提示词（item 173）：开赛时下发给 agent 的那一版赛制说明全文。
 *
 * 全文来自 `contest.prompt`（创建时快照，不是最新模板）——版本徽章与生成时点
 * 就是「这份说明是什么时候、按哪版生成的」的答案，不多写一句解释。
 */
export function ContestPromptCard({ contest }: { contest: Contest }) {
  const meta = promptMeta(contest);
  const prompt = contest.prompt?.trim() ?? "";
  const note = meta.createdAt
    ? `创建于 ${formatBeijingTime(meta.createdAt, { date: true })}`
    : "本场绑定的快照";

  return (
    <Card>
      <CardHeader className="flex-row items-center justify-between space-y-0 pb-3">
        <div className="flex flex-wrap items-center gap-2">
          <CardTitle className="text-base">本场提示词</CardTitle>
          {meta.version ? <Badge variant="outline">{meta.version}</Badge> : null}
        </div>
        {meta.version ? (
          <span className="text-xs text-muted-foreground">{note}</span>
        ) : null}
      </CardHeader>
      <CardContent>
        {prompt ? (
          <ScrollArea className="max-h-72">
            <Markdown>{prompt}</Markdown>
          </ScrollArea>
        ) : (
          <p className="text-sm text-muted-foreground">尚未生成，开赛时补绑</p>
        )}
      </CardContent>
    </Card>
  );
}
